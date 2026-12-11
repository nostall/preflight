#!/usr/bin/env python3
"""Preflight — pre-trade safety agent for autonomous Solana trading agents (CLI).

Usage:
    python3 agent.py check <mint> --side buy --size 500
    python3 agent.py check --demo <mint>     # labeled fixture, no key needed
    python3 agent.py watch --interval 300    # monitor watchlist.json, alert on change

Environment (.env supported, see .env.example):
    COINGECKO_API_KEY   CoinGecko API key (never commit it)
    COINGECKO_PLAN      demo (api.coingecko.com, x-cg-demo-api-key)
                        or pro (pro-api.coingecko.com, x-cg-pro-api-key;
                        Analyst/Lite/Pro keys)
    SOLANA_RPC_URL      default https://api.mainnet-beta.solana.com
    TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID   optional alert delivery

Read-only by design: no trading, no signing, no fund movement.
Python 3 standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from preflight import (assess_trade, fmt_usd, max_safe_size_usd,
                       validate_mint, validate_trade_inputs)

# All repo-local state resolves relative to this file, never the caller's
# cwd (MCP clients launch the server from arbitrary directories).
HERE = os.path.dirname(os.path.abspath(__file__))
ENV_PATH = os.path.join(HERE, ".env")
WATCHLIST_PATH = os.path.join(HERE, "watchlist.json")
JOURNAL_PATH = os.path.join(HERE, "decisions.jsonl")

NETWORK = "solana"
CG_HOSTS = {
    "demo": ("https://api.coingecko.com/api/v3", "x-cg-demo-api-key"),
    "pro": ("https://pro-api.coingecko.com/api/v3", "x-cg-pro-api-key"),
}
DEFAULT_RPC = "https://api.mainnet-beta.solana.com"


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

def load_dotenv(path=None):
    path = path or ENV_PATH
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def config():
    load_dotenv()
    plan = os.environ.get("COINGECKO_PLAN", "demo").lower()
    if plan not in CG_HOSTS:
        plan = "demo"
    return {
        "api_key": os.environ.get("COINGECKO_API_KEY", "").strip(),
        "plan": plan,
        "rpc_url": os.environ.get("SOLANA_RPC_URL", DEFAULT_RPC).strip() or DEFAULT_RPC,
        "telegram_token": os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
        "telegram_chat": os.environ.get("TELEGRAM_CHAT_ID", "").strip(),
    }


# --------------------------------------------------------------------------
# HTTP helpers
# --------------------------------------------------------------------------

class ApiError(Exception):
    def __init__(self, status, url, body=""):
        self.status = status
        self.url = url
        super().__init__(f"HTTP {status} from {url}: {body[:200]}")


def http_get_json(url, headers=None, timeout=20):
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise ApiError(exc.code, url, exc.read().decode("utf-8", "replace")) from exc


def http_post_json(url, payload, timeout=20):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise ApiError(exc.code, url, exc.read().decode("utf-8", "replace")) from exc


# --------------------------------------------------------------------------
# CoinGecko fetchers (endpoints verified against docs.coingecko.com)
# --------------------------------------------------------------------------

def cg_get(cfg, path):
    base, header = CG_HOSTS[cfg["plan"]]
    headers = {header: cfg["api_key"]} if cfg["api_key"] else {}
    return http_get_json(base + path, headers=headers)


def _mint_path(mint):
    return urllib.parse.quote(validate_mint(mint), safe="")


def fetch_token(cfg, mint):
    """GET /onchain/networks/solana/tokens/{address}?include=top_pools"""
    return cg_get(cfg, f"/onchain/networks/{NETWORK}/tokens/"
                       f"{_mint_path(mint)}?include=top_pools")


def fetch_token_info(cfg, mint):
    """GET /onchain/networks/solana/tokens/{address}/info
    GT Score, holder distribution, mint/freeze flags, honeypot flag."""
    return cg_get(cfg, f"/onchain/networks/{NETWORK}/tokens/"
                       f"{_mint_path(mint)}/info")


def fetch_top_holders(cfg, mint):
    """GET /onchain/networks/solana/tokens/{address}/top_holders (Analyst+)."""
    return cg_get(cfg, f"/onchain/networks/{NETWORK}/tokens/"
                       f"{_mint_path(mint)}/top_holders")


# --------------------------------------------------------------------------
# Solana RPC
# --------------------------------------------------------------------------

def rpc(cfg, method, params):
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    resp = http_post_json(cfg["rpc_url"], payload)
    if "error" in resp:
        raise ApiError(0, cfg["rpc_url"], json.dumps(resp["error"])[:200])
    return resp.get("result")


def fetch_mint_account(cfg, mint):
    """getAccountInfo (jsonParsed) on the mint: authorities, supply,
    decimals, token program and Token-2022 mint extensions."""
    return rpc(cfg, "getAccountInfo",
               [validate_mint(mint), {"encoding": "jsonParsed"}])


TOKEN_PROGRAM_ID = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022_PROGRAM_ID = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
_SYSTEM_PROGRAM_ID = "11111111111111111111111111111111"
# Extensions Preflight models in policy (see preflight._extension_checks)
_MODELED_EXTENSIONS = {"permanentDelegate", "transferHook",
                       "transferFeeConfig", "defaultAccountState",
                       "mintCloseAuthority", "nonTransferable"}
# Extensions with no transfer restriction: recognized, context only.
_BENIGN_EXTENSIONS = {"metadataPointer", "tokenMetadata", "groupPointer",
                      "tokenGroup", "groupMemberPointer", "tokenGroupMember"}


def _authority_present(value):
    """Optional pubkey in jsonParsed state: True/False, None if malformed."""
    if value is None or value == _SYSTEM_PROGRAM_ID:
        return False
    if isinstance(value, str) and value:
        return True
    return None


def parse_mint_extensions(mint_json):
    """Parse token program + Token-2022 extensions from getAccountInfo.

    Returns (metrics, present_names). Program is detected from the
    account owner (authority of record), falling back to the parsed
    program label. Anything unmeasured/malformed stays None / lands in
    token_extensions_unknown — never assumed absent. On a classic SPL
    Token mint extensions cannot exist, so fields are measured-absent.
    """
    metrics = {"token_program": None, "permanent_delegate_active": None,
               "transfer_hook_active": None, "transfer_fee_bps": None,
               "default_account_frozen": None,
               "mint_close_authority_active": None,
               "non_transferable": None,
               "token_extensions_unknown": None}
    value = (mint_json or {}).get("value") or {}
    if not isinstance(value, dict) or not value:
        return metrics, []
    data = value.get("data") or {}
    owner = value.get("owner")
    program_label = data.get("program") if isinstance(data, dict) else None
    if owner == TOKEN_PROGRAM_ID or program_label == "spl-token":
        program = "spl-token"
    elif owner == TOKEN_2022_PROGRAM_ID or \
            program_label in ("spl-token-2022", "token-2022"):
        program = "token-2022"
    else:
        return metrics, []          # unknown owner: unverified, not safe
    metrics["token_program"] = program
    if program == "spl-token":
        metrics.update(permanent_delegate_active=False,
                       transfer_hook_active=False, transfer_fee_bps=0.0,
                       default_account_frozen=False,
                       mint_close_authority_active=False,
                       non_transferable=False)
        return metrics, []

    parsed = (data.get("parsed") or {}) if isinstance(data, dict) else {}
    info = parsed.get("info") or {}
    extensions = info.get("extensions") if isinstance(info, dict) else None
    if not isinstance(extensions, list):
        metrics["token_extensions_unknown"] = True
        return metrics, []
    # Extension list parsed: absence of a modeled extension is measured.
    metrics.update(permanent_delegate_active=False,
                   transfer_hook_active=False, transfer_fee_bps=0.0,
                   default_account_frozen=False,
                   mint_close_authority_active=False,
                   non_transferable=False)
    present, unrecognized = [], []
    for entry in extensions:
        if not isinstance(entry, dict) or \
                not isinstance(entry.get("extension"), str):
            unrecognized.append("unparseable")
            continue
        name = entry["extension"]
        present.append(name)
        state = entry.get("state")
        if name in _BENIGN_EXTENSIONS:
            continue
        if name not in _MODELED_EXTENSIONS:
            unrecognized.append(name)
            continue
        if not isinstance(state, dict):
            unrecognized.append(name)
            _null_extension_field(metrics, name)
            continue
        if name == "permanentDelegate":
            metrics["permanent_delegate_active"] = \
                _authority_present(state.get("delegate"))
            if metrics["permanent_delegate_active"] is None:
                unrecognized.append(name)
        elif name == "transferHook":
            metrics["transfer_hook_active"] = \
                _authority_present(state.get("programId"))
            if metrics["transfer_hook_active"] is None:
                unrecognized.append(name)
        elif name == "mintCloseAuthority":
            metrics["mint_close_authority_active"] = \
                _authority_present(state.get("closeAuthority"))
            if metrics["mint_close_authority_active"] is None:
                unrecognized.append(name)
        elif name == "nonTransferable":
            metrics["non_transferable"] = True
        elif name == "defaultAccountState":
            account_state = state.get("accountState")
            if account_state in ("frozen", "initialized", "uninitialized"):
                metrics["default_account_frozen"] = \
                    account_state == "frozen"
            else:
                metrics["default_account_frozen"] = None
                unrecognized.append(name)
        elif name == "transferFeeConfig":
            # Older/newer fee schedules: without the current epoch the
            # conservative read is the larger configured fee.
            bps_values = []
            for key in ("olderTransferFee", "newerTransferFee"):
                fee = state.get(key)
                if isinstance(fee, dict):
                    bps = _f(fee.get("transferFeeBasisPoints"))
                    if bps is not None:
                        bps_values.append(bps)
            if bps_values:
                metrics["transfer_fee_bps"] = max(bps_values)
            else:
                metrics["transfer_fee_bps"] = None
                unrecognized.append(name)
    if unrecognized:
        metrics["token_extensions_unknown"] = unrecognized
    return metrics, present


def _null_extension_field(metrics, name):
    field = {"permanentDelegate": "permanent_delegate_active",
             "transferHook": "transfer_hook_active",
             "transferFeeConfig": "transfer_fee_bps",
             "defaultAccountState": "default_account_frozen",
             "mintCloseAuthority": "mint_close_authority_active",
             "nonTransferable": "non_transferable"}.get(name)
    if field:
        metrics[field] = None


# --------------------------------------------------------------------------
# Parsing CoinGecko / RPC payloads into measured metrics (defensive: any
# missing field stays None = unknown, never guessed)
# --------------------------------------------------------------------------

def _f(value):
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def parse_metrics(token_json, info_json, holders_json, mint_json, now=None,
                  rpc_status="ok"):
    """Parse CoinGecko/RPC payloads into metrics. Missing stays unknown.

    rpc_status: "ok" (RPC answered), "unavailable" (RPC tried and
    failed), "not_attempted" (saved snapshot: RPC was never captured).
    The authority source label states exactly which case applies; it
    never claims an RPC failure that did not happen.

    Liquidity: metrics["liquidity_usd"] is decision liquidity =
    min(top pool reserve, aggregate total reserve) when aggregate is
    known (top pool alone otherwise). Pools are never deleted for
    reserve inconsistency alone: CoinGecko's aggregate can lag a new
    pool (real case: legit top pool at 172% of aggregate), so the cap
    applies and assess_trade reports the inconsistency as evidence.
    Price deviation / pool age use the actual top pool by reserve.
    """
    now = now or datetime.now(timezone.utc)
    metrics = {}
    facts = {}

    attrs = ((token_json or {}).get("data") or {}).get("attributes") or {}
    facts["name"] = attrs.get("name")
    facts["symbol"] = attrs.get("symbol")
    if attrs.get("decimals") is not None:
        facts["decimals"] = attrs.get("decimals")
    facts["price_usd"] = _f(attrs.get("price_usd"))
    metrics["price_usd"] = facts["price_usd"]
    metrics["fdv_usd"] = _f(attrs.get("fdv_usd"))
    facts["market_cap_usd"] = _f(attrs.get("market_cap_usd"))
    vol = attrs.get("volume_usd") or {}
    metrics["volume_24h_usd"] = _f(vol.get("h24")) if isinstance(vol, dict) else None
    aggregate = _f(attrs.get("total_reserve_in_usd"))
    metrics["aggregate_liquidity_usd"] = aggregate

    pool_rows = [p for p in (token_json or {}).get("included") or []
                 if p.get("type") == "pool"]
    kept = pool_rows
    pools = [p.get("attributes") or {} for p in kept]
    reserves = [_f(p.get("reserve_in_usd")) for p in pools]
    reserves = [r for r in reserves if r is not None]
    raw_top = max(reserves) if reserves else None
    metrics["top_pool_reserve_usd"] = raw_top
    metrics["liquidity_usd"] = (min(raw_top, aggregate)
                                if raw_top is not None and aggregate is not None
                                else raw_top)
    metrics["pool_reserve_ratio"] = (raw_top / aggregate
                                     if raw_top is not None and aggregate
                                     else None)
    metrics["pools_inconsistent"] = sum(
        1 for r in reserves if aggregate and r > 1.5 * aggregate)
    facts["pools_inconsistent"] = metrics["pools_inconsistent"]
    facts["pool_count"] = len(kept) or None
    metrics["liquidity_usd_source"] = "CoinGecko token top_pools reserve_in_usd"

    ages = []
    for p in pools:
        created = p.get("pool_created_at")
        if created:
            try:
                dt = datetime.fromisoformat(created.replace("Z", "+00:00"))
                ages.append((now - dt).total_seconds() / 86400)
            except ValueError:
                pass
    metrics["pool_age_days"] = max(ages) if ages else None

    # Price / price change from the most liquid kept pool, oriented to
    # this token: it may be the pool's quote token (e.g. USDC), in which
    # case base_token_price_usd is the OTHER token's price.
    metrics["price_change_24h_pct"] = None
    metrics["pool_price_usd"] = None
    if kept:
        top_row = max(kept, key=lambda p: _f(
            (p.get("attributes") or {}).get("reserve_in_usd")) or 0)
        top = top_row.get("attributes") or {}
        rels = top_row.get("relationships") or {}
        address = attrs.get("address") or ""

        def _rel_id(name):
            return ((rels.get(name) or {}).get("data") or {}).get("id") or ""

        is_base = bool(address) and _rel_id("base_token").endswith(address)
        is_quote = bool(address) and _rel_id("quote_token").endswith(address)
        facts["top_pool_name"] = top.get("name")
        facts["top_pool_reserve_usd"] = _f(top.get("reserve_in_usd"))
        if is_quote and not is_base:
            metrics["pool_price_usd"] = _f(top.get("quote_token_price_usd"))
            # price_change_percentage tracks the base token; unknown here.
        else:
            metrics["pool_price_usd"] = _f(top.get("base_token_price_usd"))
            change = top.get("price_change_percentage") or {}
            if isinstance(change, dict):
                metrics["price_change_24h_pct"] = _f(change.get("h24"))

    info = ((info_json or {}).get("data") or {}).get("attributes") or {}
    metrics["gt_score"] = _f(info.get("gt_score"))
    honeypot = info.get("is_honeypot")
    metrics["is_honeypot"] = honeypot if isinstance(honeypot, bool) else None
    holders = info.get("holders") or {}
    if isinstance(holders, dict):
        facts["holder_count"] = holders.get("count")
        dist = holders.get("distribution_percentage") or {}
        if isinstance(dist, dict):
            metrics["top10_holder_pct"] = _f(dist.get("top_10"))
    metrics.setdefault("top10_holder_pct", None)

    # Analyst+ top_holders refines holder concentration when available.
    # Live shape: data is a dict, rows at data.attributes.holders with a flat
    # string "percentage" per row. Older shape: data is a list of rows with
    # attributes.percentage. Accept both.
    if holders_json:
        data = holders_json.get("data")
        if isinstance(data, dict):
            rows = (data.get("attributes") or {}).get("holders") or []
        elif isinstance(data, list):
            rows = data
        else:
            rows = []
        pcts = []
        for row in rows[:10]:
            if not isinstance(row, dict):
                continue
            a = row.get("attributes") or {}
            pct = _f(row.get("percentage"))
            if pct is None:
                pct = _f(a.get("percentage"))
            if pct is None:
                pct = _f(row.get("percent"))
            if pct is None:
                pct = _f(a.get("percent"))
            if pct is not None:
                pcts.append(pct)
        if pcts:
            metrics["top10_holder_pct"] = sum(pcts)
            metrics["top10_holder_pct_source"] = \
                "CoinGecko top_holders (Analyst+)"

    # Solana RPC is the authority of record for mint/freeze.
    metrics["mint_authority_active"] = None
    metrics["freeze_authority_active"] = None
    value = ((mint_json or {}).get("value") or {})
    parsed = ((value.get("data") or {}).get("parsed") or {}).get("info") or {}
    if parsed:
        if "mintAuthority" in parsed:
            metrics["mint_authority_active"] = parsed["mintAuthority"] is not None
        if "freezeAuthority" in parsed:
            metrics["freeze_authority_active"] = parsed["freezeAuthority"] is not None
        facts["decimals"] = parsed.get("decimals")
        facts["supply_raw"] = parsed.get("supply")
    else:
        # Fall back to CoinGecko info flags, labeled with what actually
        # happened to the RPC call.
        if rpc_status == "unavailable":
            label = "CoinGecko token info (RPC unavailable)"
        elif rpc_status == "not_attempted":
            label = ("CoinGecko token info (saved snapshot; "
                     "RPC not captured)")
        else:
            label = ("CoinGecko token info (RPC returned no parsed "
                     "mint data)")
        for key, field in (("mint_authority_active", "mint_authority"),
                           ("freeze_authority_active", "freeze_authority")):
            # Live info flags are "yes"/"no" strings; bools also accepted.
            # Anything else stays None = unknown.
            flag = info.get(field)
            if isinstance(flag, bool):
                metrics[key] = flag
            elif isinstance(flag, str) and flag.strip().lower() in ("yes", "no"):
                metrics[key] = flag.strip().lower() == "yes"
            else:
                continue
            metrics[key + "_source"] = label

    # Token program + Token-2022 extensions from the same RPC payload.
    ext_metrics, ext_present = parse_mint_extensions(mint_json)
    metrics.update(ext_metrics)
    facts["token_program"] = ext_metrics["token_program"]
    facts["token_extensions"] = ext_present
    if ext_metrics["token_program"] is None:
        if rpc_status == "unavailable":
            metrics["token_extensions_source"] = \
                "Solana RPC unavailable — token program/extensions " \
                "unverified"
        elif rpc_status == "not_attempted":
            metrics["token_extensions_source"] = \
                "saved snapshot; RPC not captured — token " \
                "program/extensions unverified"
        else:
            metrics["token_extensions_source"] = \
                "Solana RPC returned no recognizable mint account — " \
                "token program/extensions unverified"

    return metrics, facts


# --------------------------------------------------------------------------
# Demo fixture — clearly labeled, illustrative numbers only
# --------------------------------------------------------------------------

DEMO_FIXTURE = {
    "metrics": {
        # liquidity_usd is decision liquidity (top pool capped at aggregate).
        "liquidity_usd": 18400,
        "top_pool_reserve_usd": 18400,
        "aggregate_liquidity_usd": 26100,
        "fdv_usd": 920000,
        "volume_24h_usd": 61000,
        "pool_age_days": 3.2,
        "price_change_24h_pct": 87.0,
        "mint_authority_active": True,
        "freeze_authority_active": False,
        "token_program": "spl-token",
        "permanent_delegate_active": False,
        "transfer_hook_active": False,
        "transfer_fee_bps": 0.0,
        "default_account_frozen": False,
        "mint_close_authority_active": False,
        "non_transferable": False,
        "top10_holder_pct": 64.0,
        "gt_score": 38,
        "is_honeypot": False,
        "price_usd": 0.00092,
        "pool_price_usd": 0.00097,
        "jupiter_quote": {"status": "error",
                          "detail": "fixture data has no live route",
                          "sell_route": False},
    },
    "facts": {
        "name": "Demo Token (fixture)",
        "symbol": "DEMO",
        "price_usd": 0.00092,
        "market_cap_usd": 410000,
        "pool_count": 2,
        "holder_count": 312,
        "top_pool_name": "DEMO / SOL",
        "decimals": 6,
    },
}


# --------------------------------------------------------------------------
# Jupiter swap quote (official verdict check — a quote is route
# evidence, not an execution guarantee)
# Public lite endpoint, no API key. Verified live 2026-12-11.
# --------------------------------------------------------------------------

JUPITER_QUOTE_URL = "https://lite-api.jup.ag/swap/v1/quote"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"


def fetch_jupiter_quote(input_mint, output_mint, amount_raw, slippage_bps=50):
    url = (f"{JUPITER_QUOTE_URL}?inputMint={input_mint}"
           f"&outputMint={output_mint}&amount={int(amount_raw)}"
           f"&slippageBps={int(slippage_bps)}")
    return http_get_json(url)


def parse_jupiter_quote(quote_json):
    """Extract the advisory fields from a Jupiter quote response."""
    if not quote_json or "outAmount" not in quote_json:
        return None
    route = quote_json.get("routePlan") or []
    labels = [((r.get("swapInfo") or {}).get("label")) for r in route]
    return {
        "out_amount_raw": quote_json.get("outAmount"),
        "price_impact_pct": _f(quote_json.get("priceImpactPct")),
        "swap_usd_value": _f(quote_json.get("swapUsdValue")),
        "route_labels": [x for x in labels if x],
        "context_slot": quote_json.get("contextSlot"),
    }


def fetch_jupiter_evidence(mint, side, size_usd, metrics, facts,
                           slippage_bps=50):
    """Fetch a Jupiter route quote as verdict evidence (official check).

    Buy: quote USDC -> mint for size_usd, plus a sell-route probe
    (mint -> USDC, same USD value) so sellability has route evidence.
    Sell: quote mint -> USDC for size_usd worth at the CoinGecko price.
    Returns a dict consumed by preflight.assess_trade. Failure or no
    route is labeled uncertainty there, never assumed safe. A quote is
    evidence of a route, not proof of execution.
    """
    validate_mint(mint)
    size_usd = validate_trade_inputs(side, size_usd)
    price = metrics.get("price_usd")
    decimals = facts.get("decimals")
    fetched_at = datetime.now(timezone.utc)
    base = {"fetched_at": fetched_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "age_seconds": 0.0, "slippage_bps": int(slippage_bps),
            "sell_route": False}
    try:
        if side == "buy":
            quote = fetch_jupiter_quote(USDC_MINT, mint,
                                        size_usd * 1_000_000, slippage_bps)
        else:
            if not price or decimals is None:
                return {**base, "status": "error",
                        "detail": "cannot size sell quote without price/"
                                  "decimals"}
            amount_raw = (size_usd / price) * (10 ** int(decimals))
            quote = fetch_jupiter_quote(mint, USDC_MINT, amount_raw,
                                        slippage_bps)
    except Exception as exc:
        return {**base, "status": "error", "detail": str(exc)[:160]}
    parsed = parse_jupiter_quote(quote)
    if not parsed:
        return {**base, "status": "no_route",
                "detail": "Jupiter returned no route for this pair/size"}
    evidence = {**base, "status": "ok", **parsed,
                "sell_route": side == "sell"}
    if side == "buy" and price and decimals is not None:
        # Sellability probe: is there a quoted route back to USDC?
        try:
            probe_raw = (size_usd / price) * (10 ** int(decimals))
            probe = parse_jupiter_quote(fetch_jupiter_quote(
                mint, USDC_MINT, probe_raw, slippage_bps))
            evidence["sell_route"] = probe is not None
        except Exception:
            evidence["sell_route"] = False
    evidence["age_seconds"] = round(
        (datetime.now(timezone.utc) - fetched_at).total_seconds(), 1)
    return evidence


def jupiter_advisory(mint, side, size_usd, metrics, facts):
    """Printable one-liner from quote evidence (kept for CLI compat)."""
    ev = fetch_jupiter_evidence(mint, side, size_usd, metrics, facts)
    if ev["status"] != "ok":
        return (f"Jupiter quote {ev['status']} "
                f"({ev.get('detail') or 'no detail'}); counted as "
                "uncertainty in the verdict, never assumed safe.")
    impact = ev["price_impact_pct"]
    return (f"Jupiter quote (official check, not an execution guarantee): "
            f"price impact {f'{impact:.4f}%' if impact is not None else 'unknown'}, "
            f"swap USD value {fmt_usd(ev['swap_usd_value'])}, "
            f"route {'+'.join(ev['route_labels']) or 'unknown'}, "
            f"slot {ev['context_slot']}, slippage tolerance "
            f"{ev['slippage_bps']} bps, fetched {ev['fetched_at']}.")


# --------------------------------------------------------------------------
# Report rendering
# --------------------------------------------------------------------------

def render_report(mint, metrics, facts, side="buy", size_usd=500, demo=False,
                  banner=None):
    result = assess_trade(metrics, side, size_usd)
    lines = []
    banner = banner or ("DEMO DATA \u2014 fixture, not a live token"
                        if demo else "LIVE DATA")
    name = facts.get("name") or "Unknown token"
    symbol = facts.get("symbol") or "?"
    lines.append(f"Preflight verdict [{banner}]")
    lines.append(f"Token : {name} ({symbol})")
    lines.append(f"Mint  : {mint}")
    lines.append(f"Trade : {side.upper()} {fmt_usd(size_usd)}")
    if facts.get("price_usd") is not None:
        lines.append(f"Price : ${facts['price_usd']:.8g}   "
                     f"Market cap: {fmt_usd(facts.get('market_cap_usd'))}   "
                     f"FDV: {fmt_usd(metrics.get('fdv_usd'))}")
    slip = result["estimated_slippage_pct"]
    lines.append(f"VERDICT: {result['verdict']}   "
                 f"Estimated slippage: {slip:.2f}%   " if slip is not None
                 else f"VERDICT: {result['verdict']}   Estimated slippage: unknown   ")
    lines.append(f"Model size limit (decision-liquidity model: est. <=2% impact, "
                 f"<=5% of 24h volume; model bound, not a safety "
                 f"guarantee): {fmt_usd(result['model_size_limit_usd'])}")
    if result["verdict"] == "CAUTION":
        kinds = ", ".join(result["caution_kinds"])
        action = ("resize to the model limit and re-check"
                  if result["clears_by_resize"]
                  else "halt for human approval; resizing does not clear "
                       "risk/uncertainty")
        lines.append(f"CAUTION kind(s): {kinds} -> policy: {action}")
    quote = result.get("jupiter_quote")
    if quote:
        if quote["status"] == "ok":
            lines.append(
                f"Jupiter quote: impact {quote['price_impact_pct']}% via "
                f"{'+'.join(quote['route_labels']) or 'unknown route'}, "
                f"out {quote['out_amount_raw']} raw, tolerance "
                f"{quote['slippage_bps']} bps, fetched "
                f"{quote['fetched_at']} (age {quote['age_seconds']}s; "
                "re-fetch if >30s before proceeding)")
        else:
            lines.append(f"Jupiter quote: {quote['status']} "
                         f"({quote.get('detail') or 'no detail'}) — "
                         "counted as uncertainty")
    if result.get("data_captured_at"):
        lines.append(f"Data captured: {result['data_captured_at']} "
                     "(verdict is only as fresh as this data)")
    lines.append("")
    lines.append(f"{'Check':<34}{'Value':<14}{'Status':<10}Source")
    lines.append("-" * 104)
    for c in result["checks"]:
        lines.append(f"{c['label']:<34}{c['display']:<14}{c['status'].upper():<10}{c['source']}")
        lines.append(f"{'':<34}thresholds: {c['threshold']}")
    if result["reasons"]:
        lines.append("")
        lines.append("Reasons:")
        for reason in result["reasons"]:
            lines.append(f"  ! {reason}")
    if result["unknowns"]:
        lines.append("")
        lines.append("Unknown (not assumed safe): " + ", ".join(result["unknowns"]))
    lines.append("")
    lines.append("Data powered by CoinGecko (https://www.coingecko.com) "
                 "\u00b7 On-chain data powered by GeckoTerminal "
                 "(https://www.geckoterminal.com) \u00b7 Chain state via "
                 "Solana RPC \u00b7 Route quote via Jupiter. "
                 "Pre-trade risk check only \u2014 not financial advice.")
    return "\n".join(lines), result


def journal_decision(mint, result, demo=False, path=None,
                     data_mode=None):
    """Append verdict + evidence to the decision journal (gitignored).

    Fail-soft: a journal failure never swallows the verdict. Returns a
    status dict {"status": written|disabled|failed, ...}; callers surface
    it as journal_status and consumer policy decides whether a failed
    audit trail halts execution. Path resolves relative to the repo
    (or PREFLIGHT_JOURNAL_PATH), never the caller's cwd.
    """
    if os.environ.get("PREFLIGHT_JOURNAL", "1") == "0":
        return {"status": "disabled"}
    path = path or os.environ.get("PREFLIGHT_JOURNAL_PATH") or JOURNAL_PATH
    if data_mode is None:
        data_mode = "demo_fixture" if demo else "live"
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "mint": mint,
        "demo": demo,
        "data_mode": data_mode,
        "verdict": result["verdict"],
        "caution_kinds": result.get("caution_kinds"),
        "side": result["side"],
        "size_usd": result["size_usd"],
        "estimated_slippage_pct": result["estimated_slippage_pct"],
        "max_safe_size_usd": result["max_safe_size_usd"],
        "model_size_limit_usd": result.get("model_size_limit_usd"),
        "jupiter_quote": result.get("jupiter_quote"),
        "reasons": result["reasons"],
        "unknowns": result["unknowns"],
        "checks": [{k: c[k] for k in
                    ("name", "display", "status", "category", "source")}
                   for c in result["checks"]],
    }
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, allow_nan=False) + chr(10))
    except Exception as exc:
        return {"status": "failed", "path": path, "error": str(exc)}
    return {"status": "written", "path": path}


# --------------------------------------------------------------------------
# Live check orchestration
# --------------------------------------------------------------------------

def live_check(cfg, mint, side="buy", size_usd=500, quote=True):
    """Fetch live metrics (+ Jupiter quote evidence) for one mint.

    The quote is part of the verdict, so it is fetched here for the
    exact side/size being assessed. quote=False is for monitor probes
    where no specific trade is being cleared.
    """
    validate_mint(mint)
    if quote:
        validate_trade_inputs(side, size_usd)
    if not cfg["api_key"]:
        raise SystemExit(
            "No COINGECKO_API_KEY set. Put it in .env (see .env.example) "
            "or run with --demo / --snapshot.")
    notes = []
    token_json = fetch_token(cfg, mint)
    info_json = None
    try:
        info_json = fetch_token_info(cfg, mint)
    except ApiError as exc:
        notes.append(f"token info unavailable (HTTP {exc.status}); "
                     "GT Score / holders / honeypot marked unknown")
    holders_json = None
    if cfg["plan"] == "pro":
        try:
            holders_json = fetch_top_holders(cfg, mint)
        except ApiError as exc:
            notes.append(f"top_holders unavailable (HTTP {exc.status}); "
                         "falling back to holder distribution from token info")
    mint_json = None
    rpc_status = "ok"
    try:
        mint_json = fetch_mint_account(cfg, mint)
    except Exception as exc:
        rpc_status = "unavailable"
        notes.append(f"Solana RPC unavailable ({exc}); authority flags "
                     "fall back to CoinGecko info where present")
    metrics, facts = parse_metrics(token_json, info_json, holders_json,
                                   mint_json, rpc_status=rpc_status)
    ratio = metrics.get("pool_reserve_ratio")
    if ratio and ratio > 1.5:
        notes.append(f"top pool reserve is {ratio:.2f}x the aggregate "
                     "total reserve; decision liquidity capped at "
                     "aggregate (pool kept, inconsistency in evidence)")
    metrics["data_captured_at"] = datetime.now(timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    if quote:
        metrics["jupiter_quote"] = fetch_jupiter_evidence(
            mint, side, size_usd, metrics, facts)
    return metrics, facts, notes


def telegram_alert(cfg, text):
    if not cfg["telegram_token"] or not cfg["telegram_chat"]:
        return False
    url = f"https://api.telegram.org/bot{cfg['telegram_token']}/sendMessage"
    try:
        http_post_json(url, {"chat_id": cfg["telegram_chat"], "text": text})
        return True
    except Exception:
        return False


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def load_watchlist(path=None):
    """Load + validate watchlist.json. Raises ValueError with a clear
    message on any shape problem (never iterates a string per-char,
    never leaks a raw traceback to the operator)."""
    path = path or WATCHLIST_PATH
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        raise ValueError(
            f"{path} not found. Copy watchlist.example.json to "
            "watchlist.json (repo root) and add mint addresses.") from None
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path} is not valid JSON: {exc}") from None
    if not isinstance(data, dict) or not isinstance(data.get("mints"), list):
        raise ValueError(
            f'{path} must be a JSON object like {{"mints": ["<mint>", ...]}}')
    mints = []
    for entry in data["mints"]:
        if not isinstance(entry, str) or not entry.strip():
            raise ValueError(
                f"{path}: every mint must be a non-empty string, "
                f"got {entry!r}")
        mints.append(validate_mint(entry.strip()))
    if not mints:
        raise ValueError(f"{path}: watchlist is empty")
    return mints


def _journal_note(status):
    if status["status"] == "failed":
        print(f"note: decision journal write failed ({status['error']}); "
              "verdict above is unaffected, audit trail has a gap",
              file=sys.stderr)


def cmd_check(args):
    cfg = config()
    try:
        size = validate_trade_inputs(args.side, args.size)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.snapshot:
        from snapshots import CAPTURED_LABEL, SNAPSHOTS, snapshot_metrics
        snap_mint = SNAPSHOTS[args.snapshot]["mint"]
        if args.mint and args.mint != snap_mint:
            print(f"error: --snapshot {args.snapshot} is bound to mint "
                  f"{snap_mint}; refusing to label it as {args.mint}",
                  file=sys.stderr)
            return 2
        metrics, facts, mint = snapshot_metrics(args.snapshot)
        report, result = render_report(
            mint, metrics, facts, args.side, size,
            banner=f"SAVED LIVE DATA \u2014 captured {CAPTURED_LABEL}, "
                   "not real-time")
        _journal_note(journal_decision(mint, result, demo=False,
                                       data_mode="saved_snapshot"))
        print(f"SAVED LIVE DATA \u2014 captured {CAPTURED_LABEL}, "
              "not real-time. No API key used.")
        print(report)
        return 0
    try:
        mint = validate_mint(args.mint)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.demo:
        metrics = dict(DEMO_FIXTURE["metrics"])
        facts = dict(DEMO_FIXTURE["facts"])
        report, result = render_report(mint, metrics, facts, args.side,
                                       size, demo=True)
        _journal_note(journal_decision(mint, result, demo=True,
                                       data_mode="demo_fixture"))
        print(report)
        return 0
    try:
        metrics, facts, notes = live_check(cfg, mint, side=args.side,
                                           size_usd=size,
                                           quote=not args.no_quote)
    except ApiError as exc:
        if exc.status in (401, 403):
            print(f"CoinGecko rejected the key (HTTP {exc.status}). Check "
                  f"COINGECKO_PLAN={cfg['plan']} matches your key type: "
                  "demo keys use plan=demo, Analyst/Lite/Pro keys use plan=pro.",
                  file=sys.stderr)
        elif exc.status == 404:
            print("Token not found on CoinGecko onchain for network 'solana'. "
                  "Check the mint address; very new tokens may not be indexed yet.",
                  file=sys.stderr)
        elif exc.status == 429:
            print("CoinGecko rate limit hit (HTTP 429). Wait and retry.",
                  file=sys.stderr)
        else:
            print(str(exc), file=sys.stderr)
        return 1
    if args.no_quote:
        metrics["jupiter_quote"] = {"status": "error",
                                    "detail": "quote skipped by --no-quote",
                                    "sell_route": False}
    report, result = render_report(mint, metrics, facts, args.side, size)
    _journal_note(journal_decision(mint, result, data_mode="live"))
    print(report)
    for note in notes:
        print(f"note: {note}")
    return 0


def snapshot(cfg, mint):
    metrics, facts, _ = live_check(cfg, mint, quote=False)
    result = assess_trade(metrics, "sell", 100)  # exit-liquidity probe
    return {
        "verdict": result["verdict"],
        "liquidity_usd": metrics.get("liquidity_usd"),
        "max_safe_size_usd": result["max_safe_size_usd"],
        "mint_authority_active": metrics.get("mint_authority_active"),
        "freeze_authority_active": metrics.get("freeze_authority_active"),
        "permanent_delegate_active":
            metrics.get("permanent_delegate_active"),
        "token_program": metrics.get("token_program"),
        "symbol": facts.get("symbol"),
    }


def diff_snapshots(mint, old, new):
    alerts = []
    if old is None:
        return alerts
    if old["verdict"] != new["verdict"]:
        alerts.append(f"{mint}: exit verdict {old['verdict']} -> {new['verdict']}")
    old_liq, new_liq = old.get("liquidity_usd"), new.get("liquidity_usd")
    if old_liq and new_liq is not None and new_liq < old_liq * 0.7:
        alerts.append(f"{mint}: exit liquidity dropped {fmt_usd(old_liq)} -> "
                      f"{fmt_usd(new_liq)} (>30% in one interval)")
    old_safe, new_safe = old.get("max_safe_size_usd"), new.get("max_safe_size_usd")
    if old_safe and new_safe is not None and new_safe < old_safe * 0.5:
        alerts.append(f"{mint}: model exit size limit halved {fmt_usd(old_safe)} -> "
                      f"{fmt_usd(new_safe)}")
    for key in ("mint_authority_active", "freeze_authority_active",
                "permanent_delegate_active", "token_program"):
        if old.get(key) is not None and new.get(key) is not None \
                and old[key] != new[key]:
            alerts.append(f"{mint}: {key} changed {old[key]} -> {new[key]}")
    return alerts


def cmd_watch(args):
    cfg = config()
    try:
        mints = load_watchlist(args.watchlist)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"Preflight monitor: {len(mints)} mint(s), every {args.interval}s. "
          "Ctrl+C to stop.")
    previous = {}
    try:
        while True:
            for mint in mints:
                stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
                try:
                    snap = snapshot(cfg, mint)
                except Exception as exc:  # keep monitoring other mints
                    print(f"[{stamp}] {mint}: check failed: {exc}")
                    continue
                print(f"[{stamp}] {snap['symbol'] or mint} exit {snap['verdict']} "
                      f"liquidity {fmt_usd(snap['liquidity_usd'])} "
                      f"model-limit {fmt_usd(snap['max_safe_size_usd'])}")
                for alert in diff_snapshots(mint, previous.get(mint), snap):
                    print(f"ALERT: {alert}")
                    telegram_alert(cfg, f"Preflight alert\n{alert}")
                previous[mint] = snap
            if args.once:
                break
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("Monitor stopped.")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="agent.py", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser("check", help="due-diligence report for one mint")
    p_check.add_argument("mint", nargs="?", default="",
                         help="Solana mint address (not needed with --snapshot)")
    p_check.add_argument("--side", choices=["buy", "sell"], default="buy")
    p_check.add_argument("--size", type=float, default=500,
                         help="intended trade size in USD (default 500)")
    p_check.add_argument("--demo", action="store_true",
                         help="use labeled fixture data (no API key needed)")
    p_check.add_argument("--snapshot", choices=["BONK", "USDC"],
                         help="use saved live CoinGecko snapshot (no key; "
                              "captured 2026-12-11, not real-time)")
    p_check.add_argument("--quote", action="store_true",
                         help="(default) Jupiter route quote is an official "
                              "verdict check; flag kept for compatibility")
    p_check.add_argument("--no-quote", action="store_true",
                         help="skip the Jupiter quote; verdict then carries "
                              "quote uncertainty and cannot ALLOW")
    p_check.set_defaults(func=cmd_check)

    p_watch = sub.add_parser("watch", help="monitor a watchlist for changes")
    p_watch.add_argument("--interval", type=int, default=300,
                         help="seconds between rounds (default 300)")
    p_watch.add_argument("--watchlist", default=None,
                         help="default: watchlist.json in repo root")
    p_watch.add_argument("--once", action="store_true",
                         help="run one round and exit")
    p_watch.set_defaults(func=cmd_watch)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
