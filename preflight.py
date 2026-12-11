"""Preflight decision engine — shared by CLI, MCP server and web demo.

Given measured market/chain metrics, a side (buy/sell) and an intended
trade size in USD, returns ALLOW / CAUTION / BLOCK with an evidence table.
Every check reports its measured value, the explicit threshold applied, its
status (pass / caution / block / unknown) and the source endpoint the value
came from. Missing data is "unknown", never assumed safe: if a critical
input (liquidity or price) is unknown the verdict is BLOCK, because an
autonomous agent must not move funds on data it does not have.

Slippage model (documented approximation): CoinGecko reports total pool
reserve in USD (both sides). We approximate the quote-side reserve as
liquidity/2 and apply constant-product price impact:
    impact = size / (quote_reserve + size)
This is an estimate for concentrated-liquidity and multi-pool routing, and
is labeled as such everywhere it is shown.

Maximum safe size: the largest size whose estimated impact stays at or
below 2%, additionally capped at 5% of 24h volume when volume is known.
"""

from __future__ import annotations

# Explicit thresholds (mirrored in index.html and README.md — keep in sync)
BLOCK_LIQUIDITY_USD = 5_000          # below this, any agent trade is blocked
CAUTION_LIQUIDITY_USD = 50_000
BLOCK_SLIPPAGE_PCT = 10.0
CAUTION_SLIPPAGE_PCT = 2.0
BLOCK_SIZE_LIQ_PCT = 25.0            # size as % of total liquidity
CAUTION_SIZE_LIQ_PCT = 5.0
BLOCK_POOL_AGE_DAYS = 0.05           # ~1.2 hours
CAUTION_POOL_AGE_DAYS = 7.0
CAUTION_FDV_LIQ = 50.0
CAUTION_PRICE_CHANGE_PCT = 50.0
BLOCK_TOP10_PCT = 80.0
CAUTION_TOP10_PCT = 50.0
CAUTION_GT_SCORE = 50.0
BLOCK_DEVIATION_PCT = 5.0            # pool price vs CoinGecko market price
CAUTION_DEVIATION_PCT = 2.0
MAX_SAFE_IMPACT_PCT = 2.0
MAX_SAFE_VOLUME_SHARE = 0.05


def fmt_usd(v):
    if v is None:
        return "unknown"
    if abs(v) >= 1_000_000:
        return f"${v / 1_000_000:.2f}M"
    if abs(v) >= 1_000:
        return f"${v / 1_000:.1f}K"
    return f"${v:.2f}"


def estimate_slippage_pct(size_usd, liquidity_usd):
    """Constant-product impact estimate; quote reserve ~= liquidity/2."""
    if size_usd is None or not liquidity_usd:
        return None
    quote_reserve = liquidity_usd / 2.0
    return 100.0 * size_usd / (quote_reserve + size_usd)


def max_safe_size_usd(liquidity_usd, volume_24h_usd=None):
    """Largest size with estimated impact <= MAX_SAFE_IMPACT_PCT,
    capped at MAX_SAFE_VOLUME_SHARE of 24h volume when known."""
    if not liquidity_usd:
        return None
    quote_reserve = liquidity_usd / 2.0
    p = MAX_SAFE_IMPACT_PCT / 100.0
    size = p / (1.0 - p) * quote_reserve
    if volume_24h_usd:
        size = min(size, MAX_SAFE_VOLUME_SHARE * volume_24h_usd)
    return round(size, 2)


def _check(name, label, value, display, threshold, status, source, reason=None):
    return {"name": name, "label": label, "value": value, "display": display,
            "threshold": threshold, "status": status, "source": source,
            "reason": reason}


def assess_trade(metrics, side, size_usd):
    """metrics keys (None = unknown): liquidity_usd, fdv_usd, volume_24h_usd,
    pool_age_days, price_change_24h_pct, mint_authority_active,
    freeze_authority_active, top10_holder_pct, gt_score, is_honeypot,
    price_usd, pool_price_usd. Optional '<key>_source' labels.
    side: 'buy' or 'sell'. size_usd: intended trade size in USD (>0)."""
    if side not in ("buy", "sell"):
        raise ValueError("side must be 'buy' or 'sell'")
    if not size_usd or float(size_usd) <= 0:
        raise ValueError("size_usd must be positive")
    size_usd = float(size_usd)

    def src(key, default):
        return metrics.get(key + "_source") or default

    liq = metrics.get("liquidity_usd")
    checks = []

    # --- critical inputs -------------------------------------------------
    if liq is None:
        checks.append(_check(
            "liquidity", "Pool liquidity (total reserve)", None, "unknown",
            f"block if < {fmt_usd(BLOCK_LIQUIDITY_USD)} or unknown", "block",
            src("liquidity_usd", "CoinGecko token top_pools"),
            "Liquidity unknown: an agent must not trade without exit depth data"))
    else:
        status = ("block" if liq < BLOCK_LIQUIDITY_USD
                  else "caution" if liq < CAUTION_LIQUIDITY_USD else "pass")
        reason = (f"Liquidity {fmt_usd(liq)} is below the "
                  f"{fmt_usd(BLOCK_LIQUIDITY_USD)} floor" if status == "block"
                  else f"Thin liquidity: {fmt_usd(liq)} total reserve"
                  if status == "caution" else None)
        checks.append(_check(
            "liquidity", "Pool liquidity (total reserve)", liq, fmt_usd(liq),
            f"block <{fmt_usd(BLOCK_LIQUIDITY_USD)}, caution <{fmt_usd(CAUTION_LIQUIDITY_USD)}",
            status, src("liquidity_usd", "CoinGecko token top_pools"), reason))

    price = metrics.get("price_usd")
    if price is None:
        checks.append(_check(
            "price", "CoinGecko market price", None, "unknown",
            "block if unknown", "block", "CoinGecko token",
            "No market price: cannot sanity-check execution price"))

    # --- size vs liquidity + slippage ------------------------------------
    slip = estimate_slippage_pct(size_usd, liq)
    if slip is None:
        checks.append(_check(
            "slippage", "Estimated price impact", None, "unknown",
            f"block >{BLOCK_SLIPPAGE_PCT:.0f}%, caution >{CAUTION_SLIPPAGE_PCT:.0f}%",
            "unknown", "derived: size vs CoinGecko reserve (constant-product approx)"))
    else:
        status = ("block" if slip > BLOCK_SLIPPAGE_PCT
                  else "caution" if slip > CAUTION_SLIPPAGE_PCT else "pass")
        checks.append(_check(
            "slippage", "Estimated price impact", round(slip, 3), f"{slip:.2f}%",
            f"block >{BLOCK_SLIPPAGE_PCT:.0f}%, caution >{CAUTION_SLIPPAGE_PCT:.0f}%",
            status, "derived: size vs CoinGecko reserve (constant-product approx)",
            f"{fmt_usd(size_usd)} into {fmt_usd(liq)} liquidity moves price "
            f"~{slip:.1f}% against the agent" if status != "pass" else None))

    if liq:
        share = 100.0 * size_usd / liq
        status = ("block" if share > BLOCK_SIZE_LIQ_PCT
                  else "caution" if share > CAUTION_SIZE_LIQ_PCT else "pass")
        checks.append(_check(
            "size_share", "Trade size / liquidity", round(share, 3), f"{share:.2f}%",
            f"block >{BLOCK_SIZE_LIQ_PCT:.0f}%, caution >{CAUTION_SIZE_LIQ_PCT:.0f}%",
            status, "derived: intended size vs CoinGecko reserve",
            f"Trade is {share:.1f}% of all pool liquidity" if status != "pass" else None))

    # --- price deviation: top pool vs market ------------------------------
    pool_price = metrics.get("pool_price_usd")
    if price and pool_price:
        dev = abs(pool_price - price) / price * 100.0
        status = ("block" if dev > BLOCK_DEVIATION_PCT
                  else "caution" if dev > CAUTION_DEVIATION_PCT else "pass")
        checks.append(_check(
            "price_deviation", "Pool price vs market price", round(dev, 3),
            f"{dev:.2f}%", f"block >{BLOCK_DEVIATION_PCT:.0f}%, caution >{CAUTION_DEVIATION_PCT:.0f}%",
            status, "CoinGecko token price_usd vs top pool base_token_price_usd",
            f"Top pool trades {dev:.1f}% away from CoinGecko market price"
            if status != "pass" else None))
    else:
        checks.append(_check(
            "price_deviation", "Pool price vs market price", None, "unknown",
            f"block >{BLOCK_DEVIATION_PCT:.0f}%, caution >{CAUTION_DEVIATION_PCT:.0f}%",
            "unknown", "CoinGecko token price_usd vs top pool base_token_price_usd"))

    # --- authorities (Solana RPC is authority of record) ------------------
    mint_active = metrics.get("mint_authority_active")
    if mint_active is None:
        checks.append(_check("mint_authority", "Mint authority", None, "unknown",
                             "caution if active", "unknown",
                             src("mint_authority_active", "Solana RPC getAccountInfo")))
    else:
        checks.append(_check(
            "mint_authority", "Mint authority", mint_active,
            "ACTIVE" if mint_active else "renounced", "caution if active",
            "caution" if mint_active else "pass",
            src("mint_authority_active", "Solana RPC getAccountInfo"),
            "Mint authority active: supply can be inflated after the agent buys"
            if mint_active else None))

    freeze_active = metrics.get("freeze_authority_active")
    if freeze_active is None:
        checks.append(_check("freeze_authority", "Freeze authority", None, "unknown",
                             "block sell / caution buy if active", "unknown",
                             src("freeze_authority_active", "Solana RPC getAccountInfo")))
    elif freeze_active and side == "sell":
        checks.append(_check(
            "freeze_authority", "Freeze authority", True, "ACTIVE",
            "block sell / caution buy if active", "block",
            src("freeze_authority_active", "Solana RPC getAccountInfo"),
            "Freeze authority active: the position account can be frozen, exit is not guaranteed"))
    else:
        checks.append(_check(
            "freeze_authority", "Freeze authority", freeze_active,
            "ACTIVE" if freeze_active else "renounced",
            "block sell / caution buy if active",
            "caution" if freeze_active else "pass",
            src("freeze_authority_active", "Solana RPC getAccountInfo"),
            "Freeze authority active: holder accounts can be frozen"
            if freeze_active else None))

    # --- honeypot ----------------------------------------------------------
    honeypot = metrics.get("is_honeypot")
    if honeypot is None:
        checks.append(_check("honeypot", "Honeypot flag", None, "unknown",
                             "block if flagged", "unknown", "CoinGecko token info"))
    else:
        checks.append(_check(
            "honeypot", "Honeypot flag", honeypot,
            "FLAGGED" if honeypot else "not flagged", "block if flagged",
            "block" if honeypot else "pass", "CoinGecko token info",
            "CoinGecko flags this token as a honeypot" if honeypot else None))

    # --- context signals (caution-level) -----------------------------------
    age = metrics.get("pool_age_days")
    if age is None:
        checks.append(_check("pool_age", "Oldest top-pool age", None, "unknown",
                             f"block <{BLOCK_POOL_AGE_DAYS}d, caution <{CAUTION_POOL_AGE_DAYS:.0f}d",
                             "unknown", "CoinGecko top_pools pool_created_at"))
    else:
        status = ("block" if age < BLOCK_POOL_AGE_DAYS
                  else "caution" if age < CAUTION_POOL_AGE_DAYS else "pass")
        checks.append(_check(
            "pool_age", "Oldest top-pool age", round(age, 3), f"{age:.2f} days",
            f"block <{BLOCK_POOL_AGE_DAYS}d, caution <{CAUTION_POOL_AGE_DAYS:.0f}d",
            status, "CoinGecko top_pools pool_created_at",
            "Pool is only hours old: no track record, rug window is open"
            if status == "block" else
            "Pool under a week old" if status == "caution" else None))

    fdv = metrics.get("fdv_usd")
    if fdv and liq:
        mult = fdv / liq
        checks.append(_check(
            "fdv_multiple", "FDV / liquidity multiple", round(mult, 2), f"{mult:.1f}x",
            f"caution >{CAUTION_FDV_LIQ:.0f}x",
            "caution" if mult > CAUTION_FDV_LIQ else "pass", "CoinGecko token",
            f"FDV is {mult:.0f}x the liquidity backing it"
            if mult > CAUTION_FDV_LIQ else None))
    else:
        checks.append(_check("fdv_multiple", "FDV / liquidity multiple", None,
                             "unknown", f"caution >{CAUTION_FDV_LIQ:.0f}x",
                             "unknown", "CoinGecko token"))

    vol = metrics.get("volume_24h_usd")
    if vol is not None and size_usd > 0:
        share_vol = 100.0 * size_usd / vol if vol else float("inf")
        status = "caution" if share_vol > 10 else "pass"
        checks.append(_check(
            "size_vs_volume", "Trade size / 24h volume",
            round(share_vol, 3) if vol else None,
            f"{share_vol:.2f}%" if vol else "no volume",
            "caution >10%", status, "CoinGecko token volume_usd.h24",
            "Trade is >10% of a full day's volume" if status == "caution" else None))
    else:
        checks.append(_check("size_vs_volume", "Trade size / 24h volume", None,
                             "unknown", "caution >10%", "unknown",
                             "CoinGecko token volume_usd.h24"))

    change = metrics.get("price_change_24h_pct")
    if change is None:
        checks.append(_check("price_change", "Price change 24h", None, "unknown",
                             f"caution |move| >{CAUTION_PRICE_CHANGE_PCT:.0f}%",
                             "unknown", "CoinGecko top pool"))
    else:
        status = "caution" if abs(change) > CAUTION_PRICE_CHANGE_PCT else "pass"
        checks.append(_check(
            "price_change", "Price change 24h", change, f"{change:+.1f}%",
            f"caution |move| >{CAUTION_PRICE_CHANGE_PCT:.0f}%", status,
            "CoinGecko top pool",
            f"Price moved {change:+.0f}% in 24h: volatility regime, size down"
            if status == "caution" else None))

    top10 = metrics.get("top10_holder_pct")
    if top10 is None:
        checks.append(_check("holder_concentration", "Top-10 holder share", None,
                             "unknown",
                             f"block buy >{BLOCK_TOP10_PCT:.0f}%, caution >{CAUTION_TOP10_PCT:.0f}%",
                             "unknown",
                             src("top10_holder_pct", "CoinGecko token info holders")))
    else:
        if top10 > BLOCK_TOP10_PCT and side == "buy":
            status, reason = "block", f"Top 10 wallets hold {top10:.0f}%: exit depends on insiders not selling"
        elif top10 > CAUTION_TOP10_PCT:
            status, reason = "caution", f"Top 10 wallets hold {top10:.0f}% of supply"
        else:
            status, reason = "pass", None
        checks.append(_check(
            "holder_concentration", "Top-10 holder share", top10, f"{top10:.1f}%",
            f"block buy >{BLOCK_TOP10_PCT:.0f}%, caution >{CAUTION_TOP10_PCT:.0f}%",
            status, src("top10_holder_pct", "CoinGecko token info holders"), reason))

    gt = metrics.get("gt_score")
    if gt is None:
        checks.append(_check("gt_score", "CoinGecko GT Score", None, "unknown",
                             f"caution <{CAUTION_GT_SCORE:.0f}", "unknown",
                             "CoinGecko token info"))
    else:
        checks.append(_check(
            "gt_score", "CoinGecko GT Score", gt, f"{gt:.0f}/100",
            f"caution <{CAUTION_GT_SCORE:.0f}",
            "caution" if gt < CAUTION_GT_SCORE else "pass",
            "CoinGecko token info",
            f"GT Score {gt:.0f}/100" if gt < CAUTION_GT_SCORE else None))

    # --- verdict -------------------------------------------------------------
    statuses = [c["status"] for c in checks]
    if "block" in statuses:
        verdict = "BLOCK"
    elif "caution" in statuses or "unknown" in statuses:
        verdict = "CAUTION"
    else:
        verdict = "ALLOW"

    return {
        "verdict": verdict,
        "side": side,
        "size_usd": size_usd,
        "estimated_slippage_pct": round(slip, 3) if slip is not None else None,
        "max_safe_size_usd": max_safe_size_usd(liq, vol),
        "checks": checks,
        "reasons": [c["reason"] for c in checks if c["reason"]],
        "unknowns": [c["label"] for c in checks if c["status"] == "unknown"],
    }
