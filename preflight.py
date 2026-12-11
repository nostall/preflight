"""Preflight decision engine — shared by CLI, MCP server and web demo.

Given measured market/chain metrics, a side (buy/sell) and an intended
trade size in USD, returns ALLOW / CAUTION / BLOCK with an evidence table.
Every check reports its measured value, the explicit threshold applied, its
status, its policy category and the source endpoint the value came from.

Policy taxonomy (the contract the consumer agent enforces):

    hard block   status=block. The trade is refused. Resizing cannot clear it.
    size         status=caution, category=size. The order as sized may not
                 proceed; resizing to the model size limit and re-checking
                 can clear it (CAUTION-by-size -> ALLOW).
    risk         status=caution, category=risk (active freeze/mint authority
                 on a buy, high holder concentration, extreme 24h move,
                 thin pool, low GT Score). Resizing does NOT clear it: an
                 autonomous consumer halts for human approval.
    uncertainty  status=unknown, category=uncertainty (a required input was
                 not measured: authority, holders, honeypot, quote, ...).
                 Missing data is never assumed safe and resizing does not
                 create the missing evidence: halt for human approval.
                 Critical unknowns (liquidity, price) are hard blocks.
    context      status=context or pass, category=context (FDV/liquidity
                 multiple, 24h move when unmeasured).
                 Reported for the operator; never blocks ALLOW by itself.

ALLOW therefore means: every required check was measured and passed at
this size, including a fresh Jupiter route quote when the caller supplies
one (live/MCP/CLI/web flows always do; snapshot mode supplies an explicit
"unavailable at capture" quote, which is uncertainty, not a pass).
ALLOW does not mean "safe".

Size model (documented approximation): the model size limit and the
slippage estimate are based on decision liquidity =
min(top pool reserve, aggregate total reserve) when aggregate is known
(top pool alone when it is not). Aggregate across pools is not exit
depth at one price, so it never raises the limit above the top pool;
it only caps it. CoinGecko's aggregate can lag a new pool's reserve
(real case 2026-12-11: legit top pool at 172% of aggregate), so pools
are never deleted for reserve inconsistency alone — instead the cap
applies and the inconsistency is reported as evidence: >150% of
aggregate is uncertainty, >10x is risk (data that far off is not mere
lag; resizing clears neither). Price deviation and pool age still use
the actual top pool by reserve. Quote-side reserve is approximated
as decision_liquidity/2 and constant-product impact applied:
    impact = size / (quote_reserve + size)
The model size limit is the largest size whose estimated impact stays at
or below 2%, additionally capped at 5% of 24h volume when volume is
known. It is a model-and-policy bound, NOT a guarantee of safe execution:
concentrated liquidity, routing, fees and MEV can make real impact
larger. The Jupiter quote check exists to cross-check the model against a
real route; a quote is evidence of a route, not proof of execution.
The legacy field name ``max_safe_size_usd`` is kept for API stability;
read it as this limit.
"""

from __future__ import annotations

import math
import re

# Explicit thresholds (mirrored in index.html and README.md — keep in sync)
BLOCK_LIQUIDITY_USD = 5_000          # top-pool reserve floor
CAUTION_LIQUIDITY_USD = 50_000
BLOCK_SLIPPAGE_PCT = 10.0
CAUTION_SLIPPAGE_PCT = 2.0
BLOCK_SIZE_LIQ_PCT = 25.0            # size as % of top-pool liquidity
CAUTION_SIZE_LIQ_PCT = 5.0
BLOCK_POOL_AGE_DAYS = 0.05           # ~1.2 hours
CAUTION_POOL_AGE_DAYS = 7.0
CONTEXT_FDV_LIQ = 50.0               # context only, never blocks ALLOW
CAUTION_PRICE_CHANGE_PCT = 50.0
BLOCK_TOP10_PCT = 80.0
CAUTION_TOP10_PCT = 50.0
CAUTION_GT_SCORE = 50.0
BLOCK_DEVIATION_PCT = 5.0            # pool price vs CoinGecko market price
CAUTION_DEVIATION_PCT = 2.0
MAX_SAFE_IMPACT_PCT = 2.0
MAX_SAFE_VOLUME_SHARE = 0.05
QUOTE_MAX_AGE_SECONDS = 30           # older quote = stale, re-fetch
CAUTION_TRANSFER_FEE_BPS = 500       # Token-2022 transfer fee >5% = risk
POOL_INCONSISTENCY_RATIO = 1.5       # top pool >150% of aggregate = uncertainty
POOL_EXTREME_INCONSISTENCY_RATIO = 10.0  # >10x = risk, not mere aggregate lag
_EPS = 1e-9

_BASE58_MINT = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")


def validate_mint(mint):
    """Return the mint if it is a plausible Solana public key, else raise.

    Base58 alphabet (no 0/O/I/l), 32-44 chars. This rejects path
    injection ('../', '/', '?') before the mint reaches any URL.
    """
    if not isinstance(mint, str) or not _BASE58_MINT.match(mint):
        raise ValueError(
            "mint must be a base58 Solana public key (32-44 chars, "
            "base58 alphabet)")
    return mint


def validate_trade_inputs(side, size_usd):
    """Validate side/size; return size as float. Raises ValueError."""
    if side not in ("buy", "sell"):
        raise ValueError("side must be 'buy' or 'sell'")
    if isinstance(size_usd, bool) or size_usd is None:
        raise ValueError("size_usd must be a finite positive number")
    try:
        size = float(size_usd)
    except (TypeError, ValueError):
        raise ValueError("size_usd must be a finite positive number") from None
    if not math.isfinite(size) or size <= 0:
        raise ValueError("size_usd must be a finite positive number")
    return size


def fmt_usd(v):
    if v is None:
        return "unknown"
    if abs(v) >= 1_000_000:
        return f"${v / 1_000_000:.2f}M"
    if abs(v) >= 1_000:
        return f"${v / 1_000:.1f}K"
    return f"${v:.2f}"


def estimate_slippage_pct(size_usd, liquidity_usd):
    """Constant-product impact estimate against the top pool.

    Quote reserve ~= decision liquidity/2, where decision liquidity is
    min(top pool reserve, aggregate total reserve) when known.
    """
    if size_usd is None or not liquidity_usd:
        return None
    quote_reserve = liquidity_usd / 2.0
    return 100.0 * size_usd / (quote_reserve + size_usd)


def max_safe_size_usd(liquidity_usd, volume_24h_usd=None):
    """Model size limit (legacy name kept for API stability).

    Largest size with estimated impact <= MAX_SAFE_IMPACT_PCT against
    decision liquidity (top pool capped at aggregate), capped at
    MAX_SAFE_VOLUME_SHARE of 24h volume when
    known. A bound from a model, not a safety guarantee.
    """
    if not liquidity_usd:
        return None
    quote_reserve = liquidity_usd / 2.0
    p = MAX_SAFE_IMPACT_PCT / 100.0
    size = p / (1.0 - p) * quote_reserve
    if volume_24h_usd:
        size = min(size, MAX_SAFE_VOLUME_SHARE * volume_24h_usd)
    return round(size, 2)


def _finite(value):
    """Measured metric or None: non-finite numbers are not measurements."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _check(name, label, value, display, threshold, status, category,
           source, reason=None):
    return {"name": name, "label": label, "value": value, "display": display,
            "threshold": threshold, "status": status, "category": category,
            "clears_by_resize": category == "size",
            "source": source, "reason": reason}


def _extension_checks(checks, metrics, side):
    """Token program + Token-2022 mint extension policy.

    Metrics (None = unmeasured, never assumed safe): token_program
    ("spl-token" | "token-2022" | None), permanent_delegate_active,
    transfer_hook_active, transfer_fee_bps, default_account_frozen,
    mint_close_authority_active, non_transferable,
    token_extensions_unknown (True or list of unrecognized extension
    names). Classic SPL Token mints cannot carry extensions, so absent
    fields on a classic mint are measured-absent, not unknown. When the
    program itself is unmeasured (e.g. saved snapshot: RPC was not
    captured) and no extension field was measured either, one combined
    uncertainty check is reported instead of seven.
    """
    src = metrics.get("token_extensions_source") or \
        "Solana RPC getAccountInfo (jsonParsed mint extensions)"
    program = metrics.get("token_program")
    if isinstance(program, str):
        program = program.strip().lower() or None
    else:
        program = None
    fields = {
        "permanent_delegate_active":
            metrics.get("permanent_delegate_active"),
        "transfer_hook_active": metrics.get("transfer_hook_active"),
        "transfer_fee_bps": _finite(metrics.get("transfer_fee_bps")),
        "default_account_frozen": metrics.get("default_account_frozen"),
        "mint_close_authority_active":
            metrics.get("mint_close_authority_active"),
        "non_transferable": metrics.get("non_transferable"),
    }
    if fields["default_account_frozen"] is None:
        state = metrics.get("default_account_state")
        if isinstance(state, str) and state.strip():
            fields["default_account_frozen"] = \
                state.strip().lower() == "frozen"
    unknown_ext = metrics.get("token_extensions_unknown")
    if program == "spl-token":
        # Extensions cannot exist on a classic mint: absent = measured.
        for key, absent in (("permanent_delegate_active", False),
                            ("transfer_hook_active", False),
                            ("transfer_fee_bps", 0.0),
                            ("default_account_frozen", False),
                            ("mint_close_authority_active", False),
                            ("non_transferable", False)):
            if fields[key] is None:
                fields[key] = absent

    if program == "spl-token":
        checks.append(_check(
            "token_program", "Token program", program, "SPL Token",
            "extensions n/a on classic SPL Token", "pass", "context", src))
    elif program == "token-2022":
        checks.append(_check(
            "token_program", "Token program", program, "Token-2022",
            "mint extensions inspected (see below)", "pass", "context",
            src))
    else:
        checks.append(_check(
            "token_program", "Token program", None, "unknown",
            "unknown program = uncertainty", "unknown", "uncertainty",
            src,
            "Token program unmeasured: cannot tell classic SPL Token "
            "from Token-2022, so mint extensions are unverified"))
        if all(v is None for v in fields.values()) and not unknown_ext:
            checks.append(_check(
                "token_extensions", "Token-2022 extensions", None,
                "unknown",
                "permanent delegate / transfer hook / transfer fee / "
                "default state / close authority / non-transferable "
                "unverified", "unknown", "uncertainty", src,
                "Mint extensions unmeasured (no RPC mint data); "
                "never assumed absent"))
            return

    def bool_check(name, label, value, threshold, on_true):
        """on_true: (status, category, display, reason) when value True."""
        if value is None:
            checks.append(_check(name, label, None, "unknown", threshold,
                                 "unknown", "uncertainty", src))
        elif value:
            status, category, display, reason = on_true
            checks.append(_check(name, label, True, display, threshold,
                                 status, category, src, reason))
        else:
            checks.append(_check(name, label, False, "absent", threshold,
                                 "pass", "context", src))

    bool_check(
        "permanent_delegate", "Permanent delegate",
        fields["permanent_delegate_active"],
        "block buy / caution (risk) sell if present",
        ("block", "hard_block", "PRESENT",
         "Permanent delegate present: a third party can transfer or "
         "burn tokens from any holder account — a standing rug vector; "
         "resizing cannot clear this")
        if side == "buy" else
        ("caution", "risk", "PRESENT",
         "Permanent delegate present: a third party can transfer or "
         "burn tokens from holder accounts, including before an exit "
         "settles; resizing does not clear this"))
    bool_check(
        "transfer_hook", "Transfer hook", fields["transfer_hook_active"],
        "caution (risk) if present",
        ("caution", "risk", "PRESENT",
         "Transfer hook present: custom program logic runs on every "
         "transfer and can reject sells; resizing does not clear this"))
    fee_bps = fields["transfer_fee_bps"]
    if fee_bps is None:
        checks.append(_check(
            "transfer_fee", "Transfer fee (Token-2022)", None, "unknown",
            f"caution (risk) >{CAUTION_TRANSFER_FEE_BPS} bps (5%)",
            "unknown", "uncertainty", src))
    else:
        status = "caution" if fee_bps > CAUTION_TRANSFER_FEE_BPS else "pass"
        checks.append(_check(
            "transfer_fee", "Transfer fee (Token-2022)", fee_bps,
            f"{fee_bps / 100:.2f}% ({fee_bps:.0f} bps)",
            f"caution (risk) >{CAUTION_TRANSFER_FEE_BPS} bps (5%)",
            status, "risk" if status == "caution" else "context", src,
            f"Transfer fee {fee_bps / 100:.2f}% is withheld on every "
            "transfer (buy and sell); resizing does not clear this"
            if status == "caution" else None))
    bool_check(
        "default_account_state", "Default account state",
        fields["default_account_frozen"],
        "caution (risk) if frozen by default",
        ("caution", "risk", "FROZEN by default",
         "New token accounts start frozen and need the freeze "
         "authority to thaw; receiving/exiting can be gated; "
         "resizing does not clear this"))
    # Close authority can only close a mint at zero supply: context.
    bool_check(
        "mint_close_authority", "Mint close authority",
        fields["mint_close_authority_active"],
        "context if present (closable only at zero supply)",
        ("context", "context", "PRESENT",
         "Mint close authority present (context: a mint can only be "
         "closed at zero supply)"))
    bool_check(
        "non_transferable", "Non-transferable extension",
        fields["non_transferable"],
        "block if present (tokens cannot move)",
        ("block", "hard_block", "PRESENT",
         "Non-transferable mint: tokens cannot be transferred, so a "
         "swap position cannot be entered or exited normally"))
    if unknown_ext:
        names = (", ".join(str(n) for n in unknown_ext)
                 if isinstance(unknown_ext, (list, tuple)) else
                 "unparseable extension data")
        checks.append(_check(
            "token_extensions_unknown", "Unrecognized mint extensions",
            names, names, "unknown extensions = uncertainty",
            "unknown", "uncertainty", src,
            f"Mint carries extension(s) Preflight does not model "
            f"({names}); their transfer restrictions are unverified, "
            "never assumed safe"))


def assess_trade(metrics, side, size_usd):
    """Assess one intended trade.

    metrics keys (None = unknown): liquidity_usd (decision liquidity:
    top pool reserve capped at aggregate), top_pool_reserve_usd (raw
    top pool reserve), aggregate_liquidity_usd, fdv_usd,
    volume_24h_usd, pool_age_days, price_change_24h_pct,
    mint_authority_active, freeze_authority_active, top10_holder_pct,
    gt_score, is_honeypot, price_usd, pool_price_usd, token_program and
    Token-2022 extension fields (see _extension_checks), and optionally
    jupiter_quote (dict; see agent.fetch_jupiter_evidence). Optional
    '<key>_source' labels. side: 'buy'/'sell'. size_usd: finite, > 0.
    """
    size_usd = validate_trade_inputs(side, size_usd)
    metrics = metrics or {}

    def src(key, default):
        return metrics.get(key + "_source") or default

    aggregate = _finite(metrics.get("aggregate_liquidity_usd"))
    raw_top = _finite(metrics.get("top_pool_reserve_usd"))
    if raw_top is None:
        raw_top = _finite(metrics.get("liquidity_usd"))
    # Decision liquidity: cap the top pool at the aggregate total. The
    # aggregate only ever lowers the bound; it never adds exit depth.
    liq = raw_top
    if liq is not None and aggregate is not None:
        liq = min(liq, aggregate)
    pool_ratio = (raw_top / aggregate
                  if raw_top is not None and aggregate else None)
    checks = []

    # --- critical inputs -------------------------------------------------
    if liq is None:
        checks.append(_check(
            "liquidity", "Top pool liquidity (reserve)", None, "unknown",
            f"block if < {fmt_usd(BLOCK_LIQUIDITY_USD)} or unknown",
            "block", "hard_block",
            src("liquidity_usd", "CoinGecko token top_pools"),
            "Top-pool liquidity unknown: an agent must not trade without "
            "verified exit depth"))
    else:
        status = ("block" if liq < BLOCK_LIQUIDITY_USD
                  else "caution" if liq < CAUTION_LIQUIDITY_USD else "pass")
        category = {"block": "hard_block", "caution": "risk",
                    "pass": "context"}[status]
        reason = (f"Decision liquidity {fmt_usd(liq)} is below the "
                  f"{fmt_usd(BLOCK_LIQUIDITY_USD)} floor" if status == "block"
                  else f"Thin decision liquidity: {fmt_usd(liq)} "
                       "(top pool capped at aggregate total reserve)"
                  if status == "caution" else None)
        source = src("liquidity_usd", "CoinGecko token top_pools")
        if aggregate is not None and raw_top is not None:
            source += (f" (decision liquidity = min(top pool "
                       f"{fmt_usd(raw_top)}, aggregate total reserve "
                       f"{fmt_usd(aggregate)}))")
        checks.append(_check(
            "liquidity", "Top pool liquidity (reserve)", liq, fmt_usd(liq),
            f"block <{fmt_usd(BLOCK_LIQUIDITY_USD)}, "
            f"caution <{fmt_usd(CAUTION_LIQUIDITY_USD)}",
            status, category, source, reason))

    if pool_ratio is not None and pool_ratio > POOL_INCONSISTENCY_RATIO:
        extreme = pool_ratio > POOL_EXTREME_INCONSISTENCY_RATIO
        checks.append(_check(
            "pool_consistency", "Pool data consistency",
            round(pool_ratio, 3), f"{pool_ratio:.2f}x total reserve",
            f"uncertainty >{POOL_INCONSISTENCY_RATIO:.1f}x, "
            f"risk >{POOL_EXTREME_INCONSISTENCY_RATIO:.0f}x",
            "caution" if extreme else "unknown",
            "risk" if extreme else "uncertainty",
            "CoinGecko token top_pools vs total_reserve_in_usd",
            f"Pool reserve inconsistent with token total reserve: top "
            f"pool {fmt_usd(raw_top)} is {pool_ratio:.2f}x the aggregate "
            f"total reserve {fmt_usd(aggregate)}; liquidity capped at "
            f"aggregate ({fmt_usd(liq)}). "
            + ("An inconsistency this large is not aggregate lag; the "
               "pool data itself is untrustworthy and resizing does "
               "not clear this."
               if extreme else
               "CoinGecko aggregate can lag new pools, so the pool is "
               "kept and capped rather than deleted; resizing does "
               "not clear this uncertainty.")))

    price = _finite(metrics.get("price_usd"))
    if price is None:
        checks.append(_check(
            "price", "CoinGecko market price", None, "unknown",
            "block if unknown", "block", "hard_block", "CoinGecko token",
            "No market price: cannot sanity-check execution price"))

    # --- size vs top-pool liquidity + slippage (category: size) ----------
    slip = estimate_slippage_pct(size_usd, liq)
    if slip is None:
        checks.append(_check(
            "slippage", "Estimated price impact", None, "unknown",
            f"block >{BLOCK_SLIPPAGE_PCT:.0f}%, caution >{CAUTION_SLIPPAGE_PCT:.0f}%",
            "unknown", "uncertainty",
            "derived: size vs decision liquidity (constant-product approx)"))
    else:
        status = ("block" if slip > BLOCK_SLIPPAGE_PCT + _EPS
                  else "caution" if slip > CAUTION_SLIPPAGE_PCT + _EPS
                  else "pass")
        category = {"block": "hard_block", "caution": "size",
                    "pass": "context"}[status]
        checks.append(_check(
            "slippage", "Estimated price impact", round(slip, 3),
            f"{slip:.2f}%",
            f"block >{BLOCK_SLIPPAGE_PCT:.0f}%, caution >{CAUTION_SLIPPAGE_PCT:.0f}%",
            status, category,
            "derived: size vs decision liquidity (constant-product approx)",
            f"{fmt_usd(size_usd)} into {fmt_usd(liq)} decision liquidity moves "
            f"price ~{slip:.1f}% against the agent (model estimate)"
            if status != "pass" else None))

    if liq:
        share = 100.0 * size_usd / liq
        status = ("block" if share > BLOCK_SIZE_LIQ_PCT + _EPS
                  else "caution" if share > CAUTION_SIZE_LIQ_PCT + _EPS
                  else "pass")
        category = {"block": "hard_block", "caution": "size",
                    "pass": "context"}[status]
        checks.append(_check(
            "size_share", "Trade size / top-pool liquidity",
            round(share, 3), f"{share:.2f}%",
            f"block >{BLOCK_SIZE_LIQ_PCT:.0f}%, caution >{CAUTION_SIZE_LIQ_PCT:.0f}%",
            status, category,
            "derived: intended size vs decision liquidity",
            f"Trade is {share:.1f}% of decision liquidity"
            if status != "pass" else None))

    # --- Jupiter route quote (official check when supplied) --------------
    quote = metrics.get("jupiter_quote")
    quote_summary = None
    if quote is not None:
        quote_summary = _quote_check(checks, quote, side)

    # --- price deviation: top pool vs market ------------------------------
    pool_price = _finite(metrics.get("pool_price_usd"))
    if price and pool_price:
        dev = abs(pool_price - price) / price * 100.0
        status = ("block" if dev > BLOCK_DEVIATION_PCT + _EPS
                  else "caution" if dev > CAUTION_DEVIATION_PCT + _EPS
                  else "pass")
        category = {"block": "hard_block", "caution": "risk",
                    "pass": "context"}[status]
        checks.append(_check(
            "price_deviation", "Pool price vs market price", round(dev, 3),
            f"{dev:.2f}%",
            f"block >{BLOCK_DEVIATION_PCT:.0f}%, caution >{CAUTION_DEVIATION_PCT:.0f}%",
            status, category,
            "CoinGecko token price_usd vs top pool price (oriented)",
            f"Top pool trades {dev:.1f}% away from CoinGecko market price"
            if status != "pass" else None))
    else:
        checks.append(_check(
            "price_deviation", "Pool price vs market price", None, "unknown",
            f"block >{BLOCK_DEVIATION_PCT:.0f}%, caution >{CAUTION_DEVIATION_PCT:.0f}%",
            "unknown", "uncertainty",
            "CoinGecko token price_usd vs top pool price (oriented)"))

    # --- authorities (Solana RPC is authority of record) ------------------
    # Mint rule (explicit): active mint authority is CAUTION-by-risk on a
    # buy (supply can be inflated after entry; resizing does not clear
    # it) and context on a sell (inflation does not block the exit
    # itself). Unknown is uncertainty on both sides.
    mint_active = metrics.get("mint_authority_active")
    mint_src = src("mint_authority_active", "Solana RPC getAccountInfo")
    if mint_active is None:
        checks.append(_check(
            "mint_authority", "Mint authority", None, "unknown",
            "caution (risk) on buy if active; context on sell",
            "unknown", "uncertainty", mint_src))
    elif mint_active and side == "buy":
        checks.append(_check(
            "mint_authority", "Mint authority", True, "ACTIVE",
            "caution (risk) on buy if active; context on sell",
            "caution", "risk", mint_src,
            "Mint authority active: supply can be inflated after the "
            "agent buys; resizing does not clear this"))
    elif mint_active:
        checks.append(_check(
            "mint_authority", "Mint authority", True, "ACTIVE",
            "caution (risk) on buy if active; context on sell",
            "context", "context", mint_src,
            "Mint authority active (context on a sell: inflation does "
            "not itself block exit)"))
    else:
        checks.append(_check(
            "mint_authority", "Mint authority", False, "renounced",
            "caution (risk) on buy if active; context on sell",
            "pass", "context", mint_src))

    freeze_active = metrics.get("freeze_authority_active")
    freeze_src = src("freeze_authority_active", "Solana RPC getAccountInfo")
    if freeze_active is None:
        checks.append(_check(
            "freeze_authority", "Freeze authority", None, "unknown",
            "block sell / caution (risk) buy if active",
            "unknown", "uncertainty", freeze_src))
    elif freeze_active and side == "sell":
        checks.append(_check(
            "freeze_authority", "Freeze authority", True, "ACTIVE",
            "block sell / caution (risk) buy if active",
            "block", "hard_block", freeze_src,
            "Freeze authority active: the position account can be frozen, "
            "exit is not guaranteed"))
    elif freeze_active:
        checks.append(_check(
            "freeze_authority", "Freeze authority", True, "ACTIVE",
            "block sell / caution (risk) buy if active",
            "caution", "risk", freeze_src,
            "Freeze authority active: holder accounts can be frozen "
            "after entry; resizing does not clear this"))
    else:
        checks.append(_check(
            "freeze_authority", "Freeze authority", False, "renounced",
            "block sell / caution (risk) buy if active",
            "pass", "context", freeze_src))

    # --- token program + Token-2022 extensions (Solana RPC) ----------------
    _extension_checks(checks, metrics, side)

    # --- honeypot / sellability -------------------------------------------
    honeypot = metrics.get("is_honeypot")
    sell_route = bool(quote and quote.get("status") == "ok"
                      and quote.get("sell_route"))
    if honeypot is True:
        checks.append(_check(
            "honeypot", "Honeypot flag", True, "FLAGGED", "block if flagged",
            "block", "hard_block", "CoinGecko token info",
            "CoinGecko flags this token as a honeypot"))
    elif honeypot is False:
        checks.append(_check(
            "honeypot", "Honeypot flag", False, "not flagged",
            "block if flagged", "pass", "context", "CoinGecko token info"))
    elif sell_route:
        checks.append(_check(
            "honeypot", "Honeypot flag", None, "unverified",
            "block if flagged; unknown = uncertainty unless a sell "
            "route is quoted", "context", "context",
            "CoinGecko token info + Jupiter sell quote",
            "Sellability unverified by CoinGecko (flag unknown); a "
            "Jupiter sell route is quoted, which is supporting evidence "
            "of a route, not proof a sell will execute"))
    else:
        checks.append(_check(
            "honeypot", "Honeypot flag", None, "unknown",
            "block if flagged; unknown = uncertainty unless a sell "
            "route is quoted", "unknown", "uncertainty",
            "CoinGecko token info",
            "Sellability unverified: CoinGecko honeypot flag is unknown "
            "and no Jupiter sell route was quoted"))

    # --- pool age -----------------------------------------------------------
    age = _finite(metrics.get("pool_age_days"))
    if age is None:
        checks.append(_check(
            "pool_age", "Oldest top-pool age", None, "unknown",
            f"block <{BLOCK_POOL_AGE_DAYS}d, caution <{CAUTION_POOL_AGE_DAYS:.0f}d",
            "unknown", "uncertainty", "CoinGecko top_pools pool_created_at"))
    else:
        status = ("block" if age < BLOCK_POOL_AGE_DAYS
                  else "caution" if age < CAUTION_POOL_AGE_DAYS else "pass")
        category = {"block": "hard_block", "caution": "risk",
                    "pass": "context"}[status]
        checks.append(_check(
            "pool_age", "Oldest top-pool age", round(age, 3),
            f"{age:.2f} days",
            f"block <{BLOCK_POOL_AGE_DAYS}d, caution <{CAUTION_POOL_AGE_DAYS:.0f}d",
            status, category, "CoinGecko top_pools pool_created_at",
            "Pool is only hours old: no track record, rug window is open"
            if status == "block" else
            "Pool under a week old (oldest top pool, not token age)"
            if status == "caution" else None))

    # --- FDV multiple: risk context, never an ALLOW blocker ----------------
    fdv = _finite(metrics.get("fdv_usd"))
    fdv_base = aggregate if aggregate else liq
    if fdv and fdv_base:
        mult = fdv / fdv_base
        checks.append(_check(
            "fdv_multiple", "FDV / liquidity multiple", round(mult, 2),
            f"{mult:.1f}x", f"context >{CONTEXT_FDV_LIQ:.0f}x",
            "context" if mult > CONTEXT_FDV_LIQ else "pass", "context",
            "CoinGecko token",
            f"FDV is {mult:.0f}x the aggregate liquidity backing it "
            "(risk context; does not block ALLOW by itself)"
            if mult > CONTEXT_FDV_LIQ else None))
    else:
        checks.append(_check(
            "fdv_multiple", "FDV / liquidity multiple", None, "unknown",
            f"context >{CONTEXT_FDV_LIQ:.0f}x", "context", "context",
            "CoinGecko token"))

    # --- size vs volume (category: size) ------------------------------------
    vol = _finite(metrics.get("volume_24h_usd"))
    if vol is not None:
        share_vol = 100.0 * size_usd / vol if vol else float("inf")
        status = "caution" if share_vol > 10 + _EPS else "pass"
        checks.append(_check(
            "size_vs_volume", "Trade size / 24h volume",
            round(share_vol, 3) if vol else None,
            f"{share_vol:.2f}%" if vol else "no volume",
            "caution >10%", status,
            "size" if status == "caution" else "context",
            "CoinGecko token volume_usd.h24",
            "Trade is >10% of a full day's volume"
            if status == "caution" else None))
    else:
        checks.append(_check(
            "size_vs_volume", "Trade size / 24h volume", None, "unknown",
            "caution >10%", "unknown", "uncertainty",
            "CoinGecko token volume_usd.h24"))

    # --- 24h move: extreme = risk; unmeasured = context ---------------------
    change = _finite(metrics.get("price_change_24h_pct"))
    if change is None:
        checks.append(_check(
            "price_change", "Price change 24h", None, "unknown",
            f"caution (risk) |move| >{CAUTION_PRICE_CHANGE_PCT:.0f}%",
            "context", "context", "CoinGecko top pool"))
    else:
        status = ("caution" if abs(change) > CAUTION_PRICE_CHANGE_PCT + _EPS
                  else "pass")
        checks.append(_check(
            "price_change", "Price change 24h", change, f"{change:+.1f}%",
            f"caution (risk) |move| >{CAUTION_PRICE_CHANGE_PCT:.0f}%",
            status, "risk" if status == "caution" else "context",
            "CoinGecko top pool",
            f"Price moved {change:+.0f}% in 24h: volatility regime; "
            "resizing alone does not clear this"
            if status == "caution" else None))

    # --- holder concentration ------------------------------------------------
    top10 = _finite(metrics.get("top10_holder_pct"))
    holder_src = src("top10_holder_pct", "CoinGecko token info holders")
    holder_note = (" (top-10 share can include pool/vault/custodian/burn "
                   "accounts; it is a concentration signal, not proof of "
                   "insider control)")
    if top10 is None:
        checks.append(_check(
            "holder_concentration", "Top-10 holder share", None, "unknown",
            f"block buy >{BLOCK_TOP10_PCT:.0f}%, caution (risk) "
            f">{CAUTION_TOP10_PCT:.0f}%",
            "unknown", "uncertainty", holder_src))
    elif top10 > BLOCK_TOP10_PCT and side == "buy":
        checks.append(_check(
            "holder_concentration", "Top-10 holder share", top10,
            f"{top10:.1f}%",
            f"block buy >{BLOCK_TOP10_PCT:.0f}%, caution (risk) "
            f">{CAUTION_TOP10_PCT:.0f}%",
            "block", "hard_block", holder_src,
            f"Top 10 wallets hold {top10:.0f}%: exit depends on insiders "
            "not selling" + holder_note))
    elif top10 > CAUTION_TOP10_PCT:
        checks.append(_check(
            "holder_concentration", "Top-10 holder share", top10,
            f"{top10:.1f}%",
            f"block buy >{BLOCK_TOP10_PCT:.0f}%, caution (risk) "
            f">{CAUTION_TOP10_PCT:.0f}%",
            "caution", "risk", holder_src,
            f"Top 10 wallets hold {top10:.0f}% of supply; resizing does "
            "not clear this" + holder_note))
    else:
        checks.append(_check(
            "holder_concentration", "Top-10 holder share", top10,
            f"{top10:.1f}%",
            f"block buy >{BLOCK_TOP10_PCT:.0f}%, caution (risk) "
            f">{CAUTION_TOP10_PCT:.0f}%",
            "pass", "context", holder_src))

    # --- GT Score -------------------------------------------------------------
    gt = _finite(metrics.get("gt_score"))
    if gt is None:
        checks.append(_check(
            "gt_score", "CoinGecko GT Score", None, "unknown",
            f"caution (risk) <{CAUTION_GT_SCORE:.0f}",
            "unknown", "uncertainty", "CoinGecko token info"))
    else:
        status = "caution" if gt < CAUTION_GT_SCORE else "pass"
        checks.append(_check(
            "gt_score", "CoinGecko GT Score", gt, f"{gt:.0f}/100",
            f"caution (risk) <{CAUTION_GT_SCORE:.0f}", status,
            "risk" if status == "caution" else "context",
            "CoinGecko token info",
            f"GT Score {gt:.0f}/100; resizing does not clear this"
            if status == "caution" else None))

    # --- verdict ---------------------------------------------------------------
    statuses = [c["status"] for c in checks]
    if "block" in statuses:
        verdict = "BLOCK"
    elif "caution" in statuses or "unknown" in statuses:
        verdict = "CAUTION"
    else:
        verdict = "ALLOW"

    caution_kinds = (sorted({c["category"] for c in checks
                             if c["status"] in ("caution", "unknown")})
                     if verdict == "CAUTION" else [])
    limit = max_safe_size_usd(liq, vol)
    return {
        "verdict": verdict,
        "side": side,
        "size_usd": size_usd,
        "caution_kinds": caution_kinds,
        "clears_by_resize": verdict == "CAUTION"
        and caution_kinds == ["size"],
        "estimated_slippage_pct": round(slip, 3) if slip is not None else None,
        # Legacy field name; value is a model size limit, not a guarantee.
        "max_safe_size_usd": limit,
        "model_size_limit_usd": limit,
        "size_limit_basis": (
            "model estimate against decision liquidity = min(top pool "
            "reserve, aggregate total reserve) when aggregate is known "
            "(aggregate never adds exit depth, it only caps): "
            "constant-product impact <=2% with quote reserve ~= "
            "decision liquidity/2, capped "
            "at 5% of 24h volume; not a guarantee of safe execution"),
        "top_pool_liquidity_usd": liq,
        "decision_liquidity_usd": liq,
        "raw_top_pool_reserve_usd": raw_top,
        "pool_reserve_ratio": (round(pool_ratio, 3)
                               if pool_ratio is not None else None),
        "aggregate_liquidity_usd": aggregate,
        "jupiter_quote": quote_summary,
        "token_program": metrics.get("token_program"),
        "data_captured_at": metrics.get("data_captured_at"),
        "checks": checks,
        "reasons": [c["reason"] for c in checks if c["reason"]],
        "unknowns": [c["label"] for c in checks if c["status"] == "unknown"],
    }


def _quote_check(checks, quote, side):
    """Append the Jupiter quote check; return a JSON-safe quote summary.

    quote dict fields: status (ok|no_route|error|unavailable_at_capture),
    price_impact_pct, out_amount_raw, swap_usd_value, route_labels,
    context_slot, fetched_at, age_seconds, slippage_bps, sell_route,
    detail. Failure/staleness is uncertainty, never assumed safe.
    """
    status_in = quote.get("status")
    age = _finite(quote.get("age_seconds"))
    summary = {
        "status": status_in,
        "price_impact_pct": _finite(quote.get("price_impact_pct")),
        "out_amount_raw": quote.get("out_amount_raw"),
        "swap_usd_value": _finite(quote.get("swap_usd_value")),
        "route_labels": quote.get("route_labels") or [],
        "context_slot": quote.get("context_slot"),
        "fetched_at": quote.get("fetched_at"),
        "age_seconds": age,
        "slippage_bps": quote.get("slippage_bps"),
        "sell_route_quoted": bool(quote.get("sell_route")),
        "detail": quote.get("detail"),
        "source": "Jupiter lite-api swap quote (public, no key)",
    }
    threshold = (f"block >{BLOCK_SLIPPAGE_PCT:.0f}% impact, caution (size) "
                 f">{CAUTION_SLIPPAGE_PCT:.0f}%, stale >{QUOTE_MAX_AGE_SECONDS}s "
                 "= uncertainty")
    if status_in == "ok" and age is not None and age > QUOTE_MAX_AGE_SECONDS:
        checks.append(_check(
            "jupiter_quote", "Jupiter route quote", summary["price_impact_pct"],
            f"stale ({age:.0f}s old)", threshold, "unknown", "uncertainty",
            summary["source"],
            f"Jupiter quote is {age:.0f}s old (limit "
            f"{QUOTE_MAX_AGE_SECONDS}s): re-fetch before proceeding"))
    elif status_in == "ok":
        impact = summary["price_impact_pct"]
        if impact is None:
            checks.append(_check(
                "jupiter_quote", "Jupiter route quote", None,
                "route, impact unknown", threshold, "unknown",
                "uncertainty", summary["source"],
                "Jupiter quoted a route but reported no price impact"))
        else:
            status = ("block" if impact > BLOCK_SLIPPAGE_PCT + _EPS
                      else "caution" if impact > CAUTION_SLIPPAGE_PCT + _EPS
                      else "pass")
            category = {"block": "hard_block", "caution": "size",
                        "pass": "context"}[status]
            route = "+".join(summary["route_labels"]) or "route unknown"
            checks.append(_check(
                "jupiter_quote", "Jupiter route quote", round(impact, 4),
                f"impact {impact:.3f}%", threshold, status, category,
                summary["source"],
                f"Jupiter route ({route}) price impact {impact:.2f}% at "
                "this size; a quote is not an execution guarantee"
                if status != "pass" else None))
    elif status_in == "unavailable_at_capture":
        checks.append(_check(
            "jupiter_quote", "Jupiter route quote", None,
            "unavailable at capture", threshold, "unknown", "uncertainty",
            summary["source"],
            "No Jupiter quote was captured with this saved snapshot; "
            "route/impact at capture time is unverified"))
    elif status_in == "no_route":
        checks.append(_check(
            "jupiter_quote", "Jupiter route quote", None, "no route",
            threshold, "unknown", "uncertainty", summary["source"],
            "Jupiter returned no route for this pair/size; execution "
            "route is unverified (other venues may exist)"))
    else:
        detail = quote.get("detail") or "quote fetch failed"
        checks.append(_check(
            "jupiter_quote", "Jupiter route quote", None, "unavailable",
            threshold, "unknown", "uncertainty", summary["source"],
            f"Jupiter quote unavailable ({detail}); route/impact "
            "unverified, never assumed safe"))
    return summary
