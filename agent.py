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
import urllib.request
from datetime import datetime, timezone

from preflight import assess_trade, fmt_usd, max_safe_size_usd

NETWORK = "solana"
CG_HOSTS = {
    "demo": ("https://api.coingecko.com/api/v3", "x-cg-demo-api-key"),
    "pro": ("https://pro-api.coingecko.com/api/v3", "x-cg-pro-api-key"),
}
DEFAULT_RPC = "https://api.mainnet-beta.solana.com"


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

def load_dotenv(path=".env"):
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


def fetch_token(cfg, mint):
    """GET /onchain/networks/solana/tokens/{address}?include=top_pools"""
    return cg_get(cfg, f"/onchain/networks/{NETWORK}/tokens/{mint}?include=top_pools")


def fetch_token_info(cfg, mint):
    """GET /onchain/networks/solana/tokens/{address}/info
    GT Score, holder distribution, mint/freeze flags, honeypot flag."""
    return cg_get(cfg, f"/onchain/networks/{NETWORK}/tokens/{mint}/info")


def fetch_top_holders(cfg, mint):
    """GET /onchain/networks/solana/tokens/{address}/top_holders (Analyst+)."""
    return cg_get(cfg, f"/onchain/networks/{NETWORK}/tokens/{mint}/top_holders")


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
    """getAccountInfo (jsonParsed) on the mint: authorities, supply, decimals."""
    return rpc(cfg, "getAccountInfo", [mint, {"encoding": "jsonParsed"}])


# --------------------------------------------------------------------------
# Parsing CoinGecko / RPC payloads into measured metrics (defensive: any
# missing field stays None = unknown, never guessed)
# --------------------------------------------------------------------------

def _f(value):
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def parse_metrics(token_json, info_json, holders_json, mint_json, now=None):
    now = now or datetime.now(timezone.utc)
    metrics = {}
    facts = {}

    attrs = ((token_json or {}).get("data") or {}).get("attributes") or {}
    facts["name"] = attrs.get("name")
    facts["symbol"] = attrs.get("symbol")
    facts["price_usd"] = _f(attrs.get("price_usd"))
    metrics["price_usd"] = facts["price_usd"]
    metrics["fdv_usd"] = _f(attrs.get("fdv_usd"))
    facts["market_cap_usd"] = _f(attrs.get("market_cap_usd"))
    vol = attrs.get("volume_usd") or {}
    metrics["volume_24h_usd"] = _f(vol.get("h24")) if isinstance(vol, dict) else None

    pool_rows = [p for p in (token_json or {}).get("included") or []
                 if p.get("type") == "pool"]
    pools = [p.get("attributes") or {} for p in pool_rows]
    reserve_sum = sum(_f(p.get("reserve_in_usd")) or 0 for p in pools)
    metrics["liquidity_usd"] = _f(attrs.get("total_reserve_in_usd")) or (
        reserve_sum if pools else None)
    facts["pool_count"] = len(pools) or None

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

    # Price / price change from the most liquid pool, oriented to this
    # token: it may be the pool's quote token (e.g. USDC), in which case
    # base_token_price_usd is the OTHER token's price.
    metrics["price_change_24h_pct"] = None
    metrics["pool_price_usd"] = None
    if pool_rows:
        top_row = max(pool_rows, key=lambda p: _f(
            (p.get("attributes") or {}).get("reserve_in_usd")) or 0)
        top = top_row.get("attributes") or {}
        rels = top_row.get("relationships") or {}
        address = attrs.get("address") or ""

        def _rel_id(name):
            return ((rels.get(name) or {}).get("data") or {}).get("id") or ""

        is_base = bool(address) and _rel_id("base_token").endswith(address)
        is_quote = bool(address) and _rel_id("quote_token").endswith(address)
        facts["top_pool_name"] = top.get("name")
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
        # Fall back to CoinGecko info flags, labeled as such.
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
            metrics[key + "_source"] = "CoinGecko token info (RPC unavailable)"

    return metrics, facts


# --------------------------------------------------------------------------
# Demo fixture — clearly labeled, illustrative numbers only
# --------------------------------------------------------------------------

DEMO_FIXTURE = {
    "metrics": {
        "liquidity_usd": 18400,
        "fdv_usd": 920000,
        "volume_24h_usd": 61000,
        "pool_age_days": 3.2,
        "price_change_24h_pct": 87.0,
        "mint_authority_active": True,
        "freeze_authority_active": False,
        "top10_holder_pct": 64.0,
        "gt_score": 38,
        "is_honeypot": False,
        "price_usd": 0.00092,
        "pool_price_usd": 0.00097,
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
# Report rendering
# --------------------------------------------------------------------------

def render_report(mint, metrics, facts, side="buy", size_usd=500, demo=False):
    result = assess_trade(metrics, side, size_usd)
    lines = []
    banner = "DEMO DATA \u2014 fixture, not a live token" if demo else "LIVE DATA"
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
    lines.append(f"Maximum safe size (<=2% impact, <=5% of 24h volume): "
                 f"{fmt_usd(result['max_safe_size_usd'])}")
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
    lines.append("Data by CoinGecko (onchain API) + Solana RPC. "
                 "Pre-trade risk check only \u2014 not financial advice.")
    return "\n".join(lines), result


def journal_decision(mint, result, demo=False, path="decisions.jsonl"):
    """Append the verdict + evidence to the decision journal (gitignored)."""
    if os.environ.get("PREFLIGHT_JOURNAL", "1") == "0":
        return None
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "mint": mint,
        "demo": demo,
        "verdict": result["verdict"],
        "side": result["side"],
        "size_usd": result["size_usd"],
        "estimated_slippage_pct": result["estimated_slippage_pct"],
        "max_safe_size_usd": result["max_safe_size_usd"],
        "reasons": result["reasons"],
        "unknowns": result["unknowns"],
        "checks": [{k: c[k] for k in ("name", "display", "status", "source")}
                   for c in result["checks"]],
    }
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")
    return path


# --------------------------------------------------------------------------
# Live check orchestration
# --------------------------------------------------------------------------

def live_check(cfg, mint):
    if not cfg["api_key"]:
        raise SystemExit(
            "No COINGECKO_API_KEY set. Put it in .env (see .env.example) "
            "or run with --demo.")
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
    try:
        mint_json = fetch_mint_account(cfg, mint)
    except (ApiError, urllib.error.URLError) as exc:
        notes.append(f"Solana RPC unavailable ({exc}); authority flags "
                     "fall back to CoinGecko info where present")
    metrics, facts = parse_metrics(token_json, info_json, holders_json, mint_json)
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

def cmd_check(args):
    cfg = config()
    if args.demo:
        metrics = dict(DEMO_FIXTURE["metrics"])
        facts = dict(DEMO_FIXTURE["facts"])
        report, result = render_report(args.mint, metrics, facts, args.side, args.size, demo=True)
        journal_decision(args.mint, result, demo=True)
        print(report)
        return 0
    try:
        metrics, facts, notes = live_check(cfg, args.mint)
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
    report, result = render_report(args.mint, metrics, facts, args.side, args.size)
    journal_decision(args.mint, result)
    print(report)
    for note in notes:
        print(f"note: {note}")
    return 0


def snapshot(cfg, mint):
    metrics, facts, _ = live_check(cfg, mint)
    result = assess_trade(metrics, "sell", 100)  # exit-liquidity probe
    return {
        "verdict": result["verdict"],
        "liquidity_usd": metrics.get("liquidity_usd"),
        "max_safe_size_usd": result["max_safe_size_usd"],
        "mint_authority_active": metrics.get("mint_authority_active"),
        "freeze_authority_active": metrics.get("freeze_authority_active"),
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
        alerts.append(f"{mint}: max safe exit size halved {fmt_usd(old_safe)} -> "
                      f"{fmt_usd(new_safe)}")
    for key in ("mint_authority_active", "freeze_authority_active"):
        if old.get(key) is not None and new.get(key) is not None \
                and old[key] != new[key]:
            alerts.append(f"{mint}: {key} changed {old[key]} -> {new[key]}")
    return alerts


def cmd_watch(args):
    cfg = config()
    try:
        with open(args.watchlist, encoding="utf-8") as fh:
            watchlist = json.load(fh)
    except FileNotFoundError:
        print(f"{args.watchlist} not found. Copy watchlist.example.json to "
              "watchlist.json and add mint addresses.", file=sys.stderr)
        return 1
    mints = [m.strip() for m in watchlist.get("mints", []) if m.strip()]
    if not mints:
        print("Watchlist is empty.", file=sys.stderr)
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
                      f"max-safe {fmt_usd(snap['max_safe_size_usd'])}")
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
    p_check.add_argument("mint", help="Solana mint address")
    p_check.add_argument("--side", choices=["buy", "sell"], default="buy")
    p_check.add_argument("--size", type=float, default=500,
                         help="intended trade size in USD (default 500)")
    p_check.add_argument("--demo", action="store_true",
                         help="use labeled fixture data (no API key needed)")
    p_check.set_defaults(func=cmd_check)

    p_watch = sub.add_parser("watch", help="monitor a watchlist for changes")
    p_watch.add_argument("--interval", type=int, default=300,
                         help="seconds between rounds (default 300)")
    p_watch.add_argument("--watchlist", default="watchlist.json")
    p_watch.add_argument("--once", action="store_true",
                         help="run one round and exit")
    p_watch.set_defaults(func=cmd_watch)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
