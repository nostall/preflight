#!/usr/bin/env python3
"""Preflight MCP server — pre-trade safety checks for autonomous Solana
trading agents, exposed as Model Context Protocol tools over stdio.

Protocol: JSON-RPC 2.0, one message per line on stdin/stdout (logs, if any,
go to stderr). Implements the classic MCP handshake:
    initialize -> notifications/initialized -> tools/list -> tools/call
Supported protocol versions are echoed back when the client requests one of
them; otherwise the newest supported version is returned.

Tools:
    preflight_check(mint, side, size_usd, demo=false)
        ALLOW / CAUTION / BLOCK verdict with evidence + max safe size.
    max_safe_size(mint, demo=false)
        Largest trade size keeping estimated impact <=2% (and <=5% of
        24h volume), with the liquidity figure it was derived from.
    watchlist_status(demo=false)
        Watched mints and their current exit-liquidity verdicts.

Config via environment (see .env.example): COINGECKO_API_KEY,
COINGECKO_PLAN (demo|pro), SOLANA_RPC_URL. Set PREFLIGHT_DEMO=1 to answer
every tool from the labeled fixture (for smoke tests / judges without a key).
Read-only: never trades, signs, or moves funds. Stdlib only.
"""

from __future__ import annotations

import json
import os
import sys

from agent import DEMO_FIXTURE, config, journal_decision, live_check
from preflight import assess_trade, fmt_usd, max_safe_size_usd

SERVER_INFO = {"name": "preflight", "version": "1.0.0"}
SUPPORTED_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]

TOOLS = [
    {
        "name": "preflight_check",
        "description": (
            "Pre-trade safety check for an autonomous Solana trading agent. "
            "Given a mint, side (buy/sell) and intended size in USD, returns "
            "ALLOW / CAUTION / BLOCK with per-check evidence (value, explicit "
            "threshold, source endpoint), estimated slippage and the maximum "
            "safe trade size. Call this BEFORE moving funds. Missing data is "
            "reported as unknown, never assumed safe; unknown liquidity or "
            "price blocks the trade."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "mint": {"type": "string",
                         "description": "Solana token mint address"},
                "side": {"type": "string", "enum": ["buy", "sell"]},
                "size_usd": {"type": "number",
                             "description": "Intended trade size in USD"},
                "demo": {"type": "boolean", "default": False,
                         "description": "Use labeled fixture data (no API key)"},
            },
            "required": ["mint", "side", "size_usd"],
        },
    },
    {
        "name": "max_safe_size",
        "description": (
            "Maximum safe trade size in USD for a Solana mint: largest size "
            "with estimated price impact <=2% against CoinGecko pool "
            "liquidity, capped at 5% of 24h volume. Use to size positions "
            "before calling preflight_check."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "mint": {"type": "string",
                         "description": "Solana token mint address"},
                "demo": {"type": "boolean", "default": False},
            },
            "required": ["mint"],
        },
    },
    {
        "name": "watchlist_status",
        "description": (
            "Exit-liquidity status for every mint in watchlist.json: current "
            "sell-side verdict, pool liquidity and maximum safe exit size. "
            "Use to monitor open positions for deteriorating exit conditions."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "demo": {"type": "boolean", "default": False},
            },
        },
    },
]


def _demo_mode(args):
    return bool(args.get("demo")) or os.environ.get("PREFLIGHT_DEMO") == "1"


def _metrics_for(cfg, mint, demo):
    if demo:
        return dict(DEMO_FIXTURE["metrics"]), dict(DEMO_FIXTURE["facts"]), \
            ["DEMO DATA — fixture, not a live token"]
    return live_check(cfg, mint)


def tool_preflight_check(cfg, args):
    mint = str(args["mint"])
    side = str(args["side"]).lower()
    size = float(args["size_usd"])
    demo = _demo_mode(args)
    metrics, facts, notes = _metrics_for(cfg, mint, demo)
    result = assess_trade(metrics, side, size)
    journal_decision(mint, result, demo=demo)
    return {
        "mint": mint,
        "token": {"name": facts.get("name"), "symbol": facts.get("symbol")},
        "demo_data": demo,
        "notes": notes,
        **result,
        "attribution": "Data by CoinGecko (onchain API) + Solana RPC",
    }


def tool_max_safe_size(cfg, args):
    mint = str(args["mint"])
    demo = _demo_mode(args)
    metrics, facts, notes = _metrics_for(cfg, mint, demo)
    liq = metrics.get("liquidity_usd")
    return {
        "mint": mint,
        "token": {"name": facts.get("name"), "symbol": facts.get("symbol")},
        "demo_data": demo,
        "notes": notes,
        "liquidity_usd": liq,
        "liquidity_display": fmt_usd(liq),
        "volume_24h_usd": metrics.get("volume_24h_usd"),
        "max_safe_size_usd": max_safe_size_usd(liq, metrics.get("volume_24h_usd")),
        "rule": "largest size with estimated impact <=2% "
                "(constant-product approx, quote reserve ~= liquidity/2), "
                "capped at 5% of 24h volume",
        "source": "CoinGecko token top_pools reserve_in_usd",
        "attribution": "Data by CoinGecko (onchain API) + Solana RPC",
    }


def tool_watchlist_status(cfg, args):
    demo = _demo_mode(args)
    mints = []
    if os.path.exists("watchlist.json"):
        with open("watchlist.json", encoding="utf-8") as fh:
            mints = [m.strip() for m in json.load(fh).get("mints", []) if m.strip()]
    if demo and not mints:
        mints = ["DemoMint1111111111111111111111111111111"]
    rows = []
    for mint in mints:
        try:
            metrics, facts, _ = _metrics_for(cfg, mint, demo)
            result = assess_trade(metrics, "sell", 100)
            rows.append({
                "mint": mint,
                "symbol": facts.get("symbol"),
                "exit_verdict": result["verdict"],
                "liquidity_usd": metrics.get("liquidity_usd"),
                "max_safe_exit_usd": result["max_safe_size_usd"],
                "reasons": result["reasons"],
            })
        except Exception as exc:  # one bad mint must not kill the tool
            rows.append({"mint": mint, "error": str(exc)})
    return {"demo_data": demo, "watchlist": rows,
            "attribution": "Data by CoinGecko (onchain API) + Solana RPC"}


TOOL_FUNCS = {
    "preflight_check": tool_preflight_check,
    "max_safe_size": tool_max_safe_size,
    "watchlist_status": tool_watchlist_status,
}


def handle(cfg, message):
    """Return a JSON-RPC response dict, or None for notifications."""
    method = message.get("method")
    msg_id = message.get("id")
    params = message.get("params") or {}

    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if requested in SUPPORTED_VERSIONS \
            else SUPPORTED_VERSIONS[1]
        return {"jsonrpc": "2.0", "id": msg_id, "result": {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO,
        }}
    if method in ("notifications/initialized", "notifications/cancelled"):
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        func = TOOL_FUNCS.get(name)
        if func is None:
            return {"jsonrpc": "2.0", "id": msg_id, "error": {
                "code": -32602, "message": f"Unknown tool: {name}"}}
        try:
            payload = func(cfg, args)
            return {"jsonrpc": "2.0", "id": msg_id, "result": {
                "content": [{"type": "text",
                             "text": json.dumps(payload, indent=2)}],
                "structuredContent": payload,
                "isError": False,
            }}
        except Exception as exc:
            return {"jsonrpc": "2.0", "id": msg_id, "result": {
                "content": [{"type": "text", "text": f"Error: {exc}"}],
                "isError": True,
            }}
    if msg_id is None:
        return None
    return {"jsonrpc": "2.0", "id": msg_id, "error": {
        "code": -32601, "message": f"Method not found: {method}"}}


def main():
    cfg = config()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        response = handle(cfg, message)
        if response is not None:
            out.write(json.dumps(response) + "\n")
            out.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
