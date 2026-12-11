#!/usr/bin/env python3
"""Preflight MCP server — pre-trade safety checks for autonomous Solana
trading agents, exposed as Model Context Protocol tools over stdio.

Protocol: JSON-RPC 2.0, one message per line on stdin/stdout (logs, if
any, go to stderr). Implements the classic MCP handshake:
    initialize -> notifications/initialized -> tools/list -> tools/call
Notifications are never answered. Responses are always valid JSON
(non-finite numbers are sanitized to null; NaN literals never emitted).

Tools:
    preflight_check(mint, side, size_usd, demo=false, snapshot?)
        ALLOW / CAUTION / BLOCK verdict with evidence, caution kinds,
        model size limit (decision-liquidity model) and Jupiter quote check.
        CAUTION-by-size may resize+re-check; CAUTION-by-risk/uncertainty
        must halt for human approval. Appends to the decision journal
        (fail-soft: journal_status reports written/disabled/failed).
    max_safe_size(mint, demo=false, snapshot?)
        Model size limit (legacy tool name) from decision liquidity
        (top pool reserve capped at aggregate total reserve).
    watchlist_status(demo=false)
        Watched mints and their current exit-liquidity verdicts.

Snapshot mode is identity-bound: the mint must match the snapshot's
mint or the call is refused. data_mode in every response states exactly
what the verdict was computed from: live | demo_fixture | saved_snapshot.

Config via environment (see .env.example): COINGECKO_API_KEY,
COINGECKO_PLAN (demo|pro), SOLANA_RPC_URL. Set PREFLIGHT_DEMO=1 to answer
every tool from the labeled fixture (for smoke tests / judges without a
key). Never trades, signs, or moves funds. Stdlib only.
"""

from __future__ import annotations

import json
import math
import os
import sys

from agent import (DEMO_FIXTURE, WATCHLIST_PATH, config, journal_decision,
                   live_check, load_watchlist)
from preflight import (assess_trade, fmt_usd, max_safe_size_usd,
                       validate_mint, validate_trade_inputs)

SERVER_INFO = {"name": "preflight", "version": "1.1.0"}
SUPPORTED_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]
ATTRIBUTION = ("Data powered by CoinGecko (https://www.coingecko.com) · "
               "On-chain data powered by GeckoTerminal "
               "(https://www.geckoterminal.com) · Chain state via Solana "
               "RPC · Route quote via Jupiter")

_VERDICT_SCHEMA = {
    "type": "object",
    "properties": {
        "mint": {"type": "string"},
        "data_mode": {"type": "string",
                      "enum": ["live", "demo_fixture", "saved_snapshot"]},
        "demo_data": {"type": "boolean"},
        "verdict": {"type": "string", "enum": ["ALLOW", "CAUTION", "BLOCK"]},
        "caution_kinds": {"type": "array",
                          "items": {"type": "string",
                                    "enum": ["size", "risk", "uncertainty"]}},
        "clears_by_resize": {"type": "boolean"},
        "side": {"type": "string", "enum": ["buy", "sell"]},
        "size_usd": {"type": "number"},
        "estimated_slippage_pct": {"type": ["number", "null"]},
        "model_size_limit_usd": {"type": ["number", "null"]},
        "max_safe_size_usd": {"type": ["number", "null"]},
        "top_pool_liquidity_usd": {"type": ["number", "null"]},
        "decision_liquidity_usd": {"type": ["number", "null"]},
        "raw_top_pool_reserve_usd": {"type": ["number", "null"]},
        "pool_reserve_ratio": {"type": ["number", "null"]},
        "aggregate_liquidity_usd": {"type": ["number", "null"]},
        "jupiter_quote": {"type": ["object", "null"]},
        "journal_status": {"type": "object"},
        "checks": {"type": "array", "items": {"type": "object"}},
        "reasons": {"type": "array", "items": {"type": "string"}},
        "unknowns": {"type": "array", "items": {"type": "string"}},
        "data_captured_at": {"type": ["string", "null"]},
        "attribution": {"type": "string"},
    },
    "required": ["mint", "data_mode", "verdict", "checks"],
}

TOOLS = [
    {
        "name": "preflight_check",
        "description": (
            "Pre-trade safety check for an autonomous Solana trading agent. "
            "Given a mint, side (buy/sell) and intended size in USD, returns "
            "ALLOW / CAUTION / BLOCK with per-check evidence (value, explicit "
            "threshold, category, source), caution_kinds, the model size "
            "limit (decision-liquidity model, not a safety guarantee) and a Jupiter "
            "route quote check. Call BEFORE moving funds. Policy: BLOCK = "
            "refuse; CAUTION by size only = resize to the model limit and "
            "re-check; CAUTION by risk/uncertainty = halt for human "
            "approval (resizing does not clear it). Missing data is "
            "unknown, never assumed safe. Appends to a local decision "
            "journal (journal_status in the response)."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "mint": {"type": "string",
                         "description": "Solana token mint address "
                                        "(base58 public key)"},
                "side": {"type": "string", "enum": ["buy", "sell"]},
                "size_usd": {"type": "number", "exclusiveMinimum": 0,
                             "description": "Intended trade size in USD "
                                            "(finite, positive)"},
                "demo": {"type": "boolean", "default": False,
                         "description": "Use labeled fixture data (no API key)"},
                "snapshot": {"type": "string", "enum": ["BONK", "USDC"],
                             "description": "Use saved live CoinGecko "
                             "snapshot captured 2026-12-11 (no key, not "
                             "real-time); mint must match the snapshot"},
            },
            "required": ["mint", "side", "size_usd"],
            "additionalProperties": False,
        },
        "outputSchema": _VERDICT_SCHEMA,
        "annotations": {"readOnlyHint": False, "destructiveHint": False,
                        "idempotentHint": False, "openWorldHint": True},
    },
    {
        "name": "max_safe_size",
        "description": (
            "Model size limit in USD for a Solana mint (legacy tool name "
            "max_safe_size): largest size with estimated price impact "
            "<=2% under a constant-product model against decision "
            "liquidity = min(top pool reserve, aggregate total reserve) "
            "(aggregate only caps, never adds exit depth), capped at 5% "
            "of 24h volume. A model bound, not a guarantee of safe "
            "execution. Use to size positions before preflight_check."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "mint": {"type": "string",
                         "description": "Solana token mint address "
                                        "(base58 public key)"},
                "demo": {"type": "boolean", "default": False},
                "snapshot": {"type": "string", "enum": ["BONK", "USDC"],
                             "description": "Saved live snapshot "
                             "(2026-12-11, no key); mint must match"},
            },
            "required": ["mint"],
            "additionalProperties": False,
        },
        "outputSchema": {
            "type": "object",
            "properties": {
                "mint": {"type": "string"},
                "data_mode": {"type": "string"},
                "model_size_limit_usd": {"type": ["number", "null"]},
                "max_safe_size_usd": {"type": ["number", "null"]},
                "top_pool_liquidity_usd": {"type": ["number", "null"]},
                "aggregate_liquidity_usd": {"type": ["number", "null"]},
            },
            "required": ["mint", "data_mode", "model_size_limit_usd"],
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False,
                        "idempotentHint": True, "openWorldHint": True},
    },
    {
        "name": "watchlist_status",
        "description": (
            "Exit-liquidity status for every mint in watchlist.json "
            "(repo root): current sell-side verdict, top-pool liquidity "
            "and model exit size limit. Use to monitor open positions "
            "for deteriorating exit conditions."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "demo": {"type": "boolean", "default": False},
            },
            "additionalProperties": False,
        },
        "outputSchema": {
            "type": "object",
            "properties": {
                "data_mode": {"type": "string"},
                "watchlist": {"type": "array",
                              "items": {"type": "object"}},
            },
            "required": ["data_mode", "watchlist"],
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False,
                        "idempotentHint": True, "openWorldHint": True},
    },
]


class ToolError(ValueError):
    """Clear, caller-facing argument/identity error."""


def _demo_mode(args):
    return bool(args.get("demo")) or os.environ.get("PREFLIGHT_DEMO") == "1"


def _require(args, name):
    if name not in args or args[name] is None:
        raise ToolError(f"missing required argument: {name}")
    return args[name]


def _validated_mint(args):
    mint = _require(args, "mint")
    try:
        return validate_mint(mint)
    except ValueError as exc:
        raise ToolError(str(exc)) from None


def _metrics_for(cfg, mint, demo, snapshot=None, side="buy", size_usd=500,
                 quote=True):
    """Return (metrics, facts, notes, data_mode). Snapshot identity-bound."""
    if snapshot:
        from snapshots import CAPTURED_LABEL, SNAPSHOTS, snapshot_metrics
        if snapshot not in SNAPSHOTS:
            raise ToolError(f"unknown snapshot: {snapshot!r} "
                            "(expected BONK or USDC)")
        snap_mint = SNAPSHOTS[snapshot]["mint"]
        if mint != snap_mint:
            raise ToolError(
                f"snapshot {snapshot} is bound to mint {snap_mint}; "
                f"refusing to label it as {mint}")
        metrics, facts, _ = snapshot_metrics(snapshot)
        return metrics, facts, [
            f"SAVED LIVE DATA \u2014 captured {CAPTURED_LABEL}, "
            "not real-time. No API key used."], "saved_snapshot"
    if demo:
        return dict(DEMO_FIXTURE["metrics"]), dict(DEMO_FIXTURE["facts"]), \
            ["DEMO DATA \u2014 fixture, not a live token"], "demo_fixture"
    metrics, facts, notes = live_check(cfg, mint, side=side,
                                       size_usd=size_usd, quote=quote)
    return metrics, facts, notes, "live"


def tool_preflight_check(cfg, args):
    mint = _validated_mint(args)
    side = _require(args, "side")
    if isinstance(side, str):
        side = side.lower()
    try:
        size = validate_trade_inputs(side, _require(args, "size_usd"))
    except ValueError as exc:
        raise ToolError(str(exc)) from None
    demo = _demo_mode(args)
    metrics, facts, notes, data_mode = _metrics_for(
        cfg, mint, demo, args.get("snapshot"), side=side, size_usd=size)
    result = assess_trade(metrics, side, size)
    journal = journal_decision(mint, result,
                               demo=data_mode == "demo_fixture",
                               data_mode=data_mode)
    return {
        "mint": mint,
        "token": {"name": facts.get("name"), "symbol": facts.get("symbol")},
        "data_mode": data_mode,
        "demo_data": data_mode == "demo_fixture",
        "snapshot": ({"name": args.get("snapshot"),
                      "captured_at": metrics.get("data_captured_at")}
                     if data_mode == "saved_snapshot" else None),
        "notes": notes,
        **result,
        "journal_status": journal,
        "attribution": ATTRIBUTION,
    }


def tool_max_safe_size(cfg, args):
    mint = _validated_mint(args)
    demo = _demo_mode(args)
    metrics, facts, notes, data_mode = _metrics_for(
        cfg, mint, demo, args.get("snapshot"), quote=False)
    liq = metrics.get("liquidity_usd")
    limit = max_safe_size_usd(liq, metrics.get("volume_24h_usd"))
    return {
        "mint": mint,
        "token": {"name": facts.get("name"), "symbol": facts.get("symbol")},
        "data_mode": data_mode,
        "demo_data": data_mode == "demo_fixture",
        "notes": notes,
        "top_pool_liquidity_usd": liq,
        "liquidity_usd": liq,
        "liquidity_display": fmt_usd(liq),
        "aggregate_liquidity_usd": metrics.get("aggregate_liquidity_usd"),
        "volume_24h_usd": metrics.get("volume_24h_usd"),
        "max_safe_size_usd": limit,
        "model_size_limit_usd": limit,
        "rule": "model size limit: largest size with estimated impact "
                "<=2% (constant-product approx against decision "
                "liquidity = min(top pool, aggregate), quote reserve "
                "~= decision liquidity/2), capped at 5% of 24h volume; "
                "not a safety guarantee",
        "source": "CoinGecko token top_pools reserve_in_usd (top pool, capped at aggregate)",
        "raw_top_pool_reserve_usd": metrics.get("top_pool_reserve_usd"),
        "pool_reserve_ratio": metrics.get("pool_reserve_ratio"),
        "attribution": ATTRIBUTION,
    }


def tool_watchlist_status(cfg, args):
    demo = _demo_mode(args)
    if demo:
        mints = ["DemoMint1111111111111111111111111111111"]
        data_mode = "demo_fixture"
    else:
        try:
            mints = load_watchlist(WATCHLIST_PATH)
        except ValueError as exc:
            raise ToolError(str(exc)) from None
        data_mode = "live"
    rows = []
    for mint in mints:
        try:
            metrics, facts, _, _ = _metrics_for(cfg, mint, demo,
                                                quote=False)
            result = assess_trade(metrics, "sell", 100)
            rows.append({
                "mint": mint,
                "symbol": facts.get("symbol"),
                "exit_verdict": result["verdict"],
                "caution_kinds": result["caution_kinds"],
                "top_pool_liquidity_usd": metrics.get("liquidity_usd"),
                "liquidity_usd": metrics.get("liquidity_usd"),
                "max_safe_exit_usd": result["max_safe_size_usd"],
                "model_exit_limit_usd": result["model_size_limit_usd"],
                "reasons": result["reasons"],
            })
        except Exception as exc:  # one bad mint must not kill the tool
            rows.append({"mint": mint, "error": str(exc)})
    return {"data_mode": data_mode,
            "demo_data": data_mode == "demo_fixture",
            "watchlist": rows, "attribution": ATTRIBUTION}


TOOL_FUNCS = {
    "preflight_check": tool_preflight_check,
    "max_safe_size": tool_max_safe_size,
    "watchlist_status": tool_watchlist_status,
}


def _sanitize(value):
    """Recursively replace non-finite floats with None (valid JSON)."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _sanitize(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize(v) for v in value]
    return value


def handle(cfg, message):
    """Return a JSON-RPC response dict, or None for notifications."""
    if not isinstance(message, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {
            "code": -32600, "message": "Invalid Request: not an object"}}
    method = message.get("method")
    msg_id = message.get("id")
    params = message.get("params") or {}

    # Notifications (no id, or notifications/*) are never answered.
    if msg_id is None or (isinstance(method, str)
                          and method.startswith("notifications/")):
        return None
    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if requested in SUPPORTED_VERSIONS \
            else SUPPORTED_VERSIONS[1]
        return {"jsonrpc": "2.0", "id": msg_id, "result": {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO,
        }}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            return {"jsonrpc": "2.0", "id": msg_id, "result": {
                "content": [{"type": "text",
                             "text": "Error: arguments must be an object"}],
                "isError": True}}
        func = TOOL_FUNCS.get(name)
        if func is None:
            return {"jsonrpc": "2.0", "id": msg_id, "error": {
                "code": -32602, "message": f"Unknown tool: {name}"}}
        try:
            payload = _sanitize(func(cfg, args))
            return {"jsonrpc": "2.0", "id": msg_id, "result": {
                "content": [{"type": "text",
                             "text": json.dumps(payload, indent=2,
                                                allow_nan=False)}],
                "structuredContent": payload,
                "isError": False,
            }}
        except Exception as exc:
            return {"jsonrpc": "2.0", "id": msg_id, "result": {
                "content": [{"type": "text", "text": f"Error: {exc}"}],
                "isError": True,
            }}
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
        except json.JSONDecodeError as exc:
            response = {"jsonrpc": "2.0", "id": None, "error": {
                "code": -32700, "message": f"Parse error: {exc}"}}
            out.write(json.dumps(response, allow_nan=False) + "\n")
            out.flush()
            continue
        response = handle(cfg, message)
        if response is not None:
            out.write(json.dumps(_sanitize(response),
                                 allow_nan=False) + "\n")
            out.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
