#!/usr/bin/env python3
"""Generate docs/evaluation.md — an honest snapshot evaluation.

NOT a backtest: no historical decision-time data, no claim that Preflight
would have avoided past losses. Cases are (a) saved live CoinGecko
snapshots captured 2026-12-11, (b) the labeled demo fixture, and
(c) clearly-labeled synthetic edge cases. Every verdict below is produced
by the actual decision engine when this script runs.

Usage:
    python3 examples/run_evaluation.py           # print markdown
    python3 examples/run_evaluation.py --write   # write docs/evaluation.md
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from agent import DEMO_FIXTURE          # noqa: E402
from preflight import assess_trade, fmt_usd  # noqa: E402
from snapshots import CAPTURED_LABEL, snapshot_metrics  # noqa: E402

QUOTE_OK = {"status": "ok", "price_impact_pct": 0.04,
            "out_amount_raw": "499800000", "swap_usd_value": 499.8,
            "route_labels": ["SyntheticRoute"], "context_slot": None,
            "fetched_at": None, "age_seconds": 0.0, "slippage_bps": 50,
            "sell_route": True,
            "detail": "synthetic quote for labeled evaluation case"}

HEALTHY = {
    "liquidity_usd": 2_000_000,            # top-pool reserve
    "aggregate_liquidity_usd": 6_500_000,  # context only
    "fdv_usd": 20_000_000,
    "volume_24h_usd": 800_000, "pool_age_days": 180,
    "price_change_24h_pct": 4.0, "mint_authority_active": False,
    "freeze_authority_active": False, "top10_holder_pct": 18.0,
    "token_program": "spl-token", "permanent_delegate_active": False,
    "transfer_hook_active": False, "transfer_fee_bps": 0.0,
    "default_account_frozen": False,
    "mint_close_authority_active": False, "non_transferable": False,
    "gt_score": 88, "is_honeypot": False,
    "price_usd": 1.00, "pool_price_usd": 1.005,
    "jupiter_quote": dict(QUOTE_OK),
}


def synthetic(**overrides):
    m = dict(HEALTHY)
    m.update(overrides)
    return m


def cases():
    bonk, _, _ = snapshot_metrics("BONK")
    usdc, _, _ = snapshot_metrics("USDC")
    return [
        # label, source, metrics, side, size
        ("BONK buy $500", "saved live snapshot", bonk, "buy", 500),
        ("BONK sell $500", "saved live snapshot", bonk, "sell", 500),
        ("BONK buy $50,000 (oversize)", "saved live snapshot", bonk, "buy", 50_000),
        ("USDC buy $500 (inconsistent pools capped)", "saved live snapshot", usdc, "buy", 500),
        ("NEURABOOK-shaped aggregate lag, buy $500 (top pool 172% of "
         "aggregate, capped)", "synthetic replay of live numbers",
         synthetic(liquidity_usd=9_690, top_pool_reserve_usd=16_639,
                   aggregate_liquidity_usd=9_690, fdv_usd=59_000,
                   volume_24h_usd=1_450_000, top10_holder_pct=34.7,
                   is_honeypot=None,
                   jupiter_quote=dict(QUOTE_OK, sell_route=False)),
         "buy", 500),
        ("Demo fixture buy $500", "labeled fixture",
         dict(DEMO_FIXTURE["metrics"]), "buy", 500),
        ("Liquid token, small trade, full evidence + quote", "synthetic", synthetic(), "buy", 500),
        ("Oversize by size only, buy $100K", "synthetic",
         synthetic(jupiter_quote=dict(QUOTE_OK, price_impact_pct=4.8)),
         "buy", 100_000),
        ("Mint authority active, buy $100 (risk)", "synthetic",
         synthetic(mint_authority_active=True), "buy", 100),
        ("Honeypot unknown, no sell route (uncertainty)", "synthetic",
         synthetic(is_honeypot=None,
                   jupiter_quote=dict(QUOTE_OK, sell_route=False)),
         "buy", 500),
        ("Honeypot unknown, sell route quoted", "synthetic",
         synthetic(is_honeypot=None), "buy", 500),
        ("Jupiter quote stale (45s)", "synthetic",
         synthetic(jupiter_quote=dict(QUOTE_OK, age_seconds=45)),
         "buy", 500),
        ("Jupiter no route", "synthetic",
         synthetic(jupiter_quote={"status": "no_route",
                                  "sell_route": False}),
         "buy", 500),
        ("Thin pool $30K, buy $100", "synthetic",
         synthetic(liquidity_usd=30_000), "buy", 100),
        ("Micro pool $3K, buy $10", "synthetic",
         synthetic(liquidity_usd=3_000), "buy", 10),
        ("Oversize into healthy pool, buy $200K", "synthetic",
         synthetic(), "buy", 200_000),
        ("Liquidity data missing", "synthetic",
         synthetic(liquidity_usd=None), "buy", 100),
        ("Price data missing", "synthetic",
         synthetic(price_usd=None), "buy", 100),
        ("Context data missing (GT/holders)", "synthetic",
         synthetic(gt_score=None, top10_holder_pct=None), "buy", 100),
        ("Freeze authority active, sell", "synthetic",
         synthetic(freeze_authority_active=True), "sell", 100),
        ("Freeze authority active, buy", "synthetic",
         synthetic(freeze_authority_active=True), "buy", 100),
        ("Honeypot flagged", "synthetic",
         synthetic(is_honeypot=True), "buy", 100),
        ("Top-10 holders 85%, buy", "synthetic",
         synthetic(top10_holder_pct=85), "buy", 100),
        ("Pool 15 minutes old", "synthetic",
         synthetic(pool_age_days=0.01), "buy", 100),
        ("Pool price 8% from market", "synthetic",
         synthetic(pool_price_usd=1.08), "buy", 100),
        ("Token-2022 permanent delegate, buy", "synthetic",
         synthetic(token_program="token-2022",
                   permanent_delegate_active=True), "buy", 100),
        ("Token-2022 transfer hook, buy", "synthetic",
         synthetic(token_program="token-2022",
                   transfer_hook_active=True), "buy", 100),
        ("Token-2022 transfer fee 7.5%, buy", "synthetic",
         synthetic(token_program="token-2022",
                   transfer_fee_bps=750), "buy", 100),
    ]


def render():
    lines = [
        "# Evaluation — snapshot cases, not a backtest",
        "",
        "Generated by `python3 examples/run_evaluation.py --write`. Every "
        "verdict below was produced by the decision engine in "
        "`preflight.py` at generation time; re-running the script "
        "reproduces the table.",
        "",
        f"Saved live snapshots were captured {CAPTURED_LABEL} with the "
        "hackathon Analyst key and trimmed to parser fields "
        "(`snapshots.py`). Synthetic cases are labeled as such and use "
        "hand-set metrics to probe one threshold at a time. The demo "
        "fixture is illustrative data, always labeled DEMO DATA in the "
        "product.",
        "",
        "| Case | Source | Verdict | Caution kind | Consumer policy | "
        "Est. slippage | Model size limit (decision liquidity) | Non-pass checks |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for label, source, metrics, side, size in cases():
        r = assess_trade(metrics, side, size)
        non_pass = ", ".join(
            f"{c['name']}={c['status']}" for c in r["checks"]
            if c["status"] not in ("pass", "context")) or "none"
        kinds = "/".join(r["caution_kinds"]) or "—"
        policy = {"ALLOW": "proceed (simulated)",
                  "BLOCK": "cancel"} .get(r["verdict"]) or (
            "resize + re-check" if r["clears_by_resize"]
            else "halt for human approval")
        slip = (f"{r['estimated_slippage_pct']:.2f}%"
                if r["estimated_slippage_pct"] is not None else "unknown")
        lines.append(
            f"| {label} | {source} | **{r['verdict']}** | {kinds} | "
            f"{policy} | {slip} | {fmt_usd(r['model_size_limit_usd'])} | "
            f"{non_pass} |")
    lines += [
        "",
        "## What this does and does not show",
        "",
        "- It shows the policy behaves as published on these inputs: "
        "liquid small trades clear, oversize/thin/missing-data trades "
        "are cautioned or blocked, and unknowns never silently pass.",
        "- It does **not** show predictive accuracy. There is no "
        "historical dataset here, no outcome labels, and no claim that "
        "following these verdicts would have made or saved money. "
        "Calling this a backtest would be hindsight.",
        "- BONK landing on CAUTION-by-uncertainty is informative, not "
        "a bug to hide: in the saved snapshot its sellability flag is "
        "unknown and no Jupiter quote was captured, so route/sellability "
        "are unverified and the consumer halts for human approval. Its "
        "FDV/liquidity multiple (125x) is reported as risk context and "
        "no longer blocks ALLOW by itself; with a fresh live Jupiter "
        "sell-route quote and the same other checks, BONK at $500 has "
        "a defensible ALLOW path. The snapshot alone does not claim it.",
        "- The USDC snapshot is CAUTION: its captured top pools report "
        "reserves ($802M-$5.9B) far above the token total reserve "
        "($287M, up to 20.5x). Pools are kept, decision liquidity is "
        "capped at the $287M aggregate, and the extreme inconsistency "
        "is risk evidence; missing info/holders/RPC/quote at capture "
        "add uncertainty. Never ALLOW on unverified data, and never a "
        "fabricated huge liquidity number either. The NEURABOOK-shaped "
        "case is the calibration counterpart: a legit top pool at 172% "
        "of a lagging aggregate is capped and cautioned, not deleted "
        "into a false BLOCK.",
        "- Token-2022 mint extensions are inspected from the same RPC "
        "payload (permanent delegate, transfer hook, transfer fee, "
        "default account state, mint close authority, "
        "non-transferable; unrecognized extensions are uncertainty). "
        "The saved snapshots captured no RPC mint data, so their token "
        "program/extensions are labeled unverified — one more reason "
        "the BONK snapshot is CAUTION-by-uncertainty, not ALLOW.",
        "- CAUTION is split by kind. By size only: resize to the model "
        "limit and re-check. By risk (active authority, concentration) "
        "or uncertainty (unmeasured sellability/route/data): halt for "
        "human approval — resizing does not clear it.",
        "- The model size limit is a constant-product estimate against "
        "decision liquidity = min(top pool, aggregate) (BONK: $187K "
        "top pool -> ~$1.9K "
        "limit, not the $13.3K an aggregate-reserve model claimed). "
        "Concentrated liquidity, routing, fees and MEV can make real "
        "impact larger; the Jupiter quote is now an official verdict "
        "check that cross-checks the model, and a quote is still not "
        "an execution guarantee.",
        "- Thresholds are policy choices, not measured optima. Freeze "
        "authority shows freeze *capability*, not that an account is "
        "frozen; holder concentration can include pool/vault/custodian "
        "accounts; oldest top-pool age is not token age. The evidence "
        "table keeps those distinctions visible instead of collapsing "
        "them into a score.",
    ]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    text = render()
    if "--write" in sys.argv:
        path = os.path.join(os.path.dirname(__file__), "..",
                            "docs", "evaluation.md")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        print(f"wrote {path} ({len(text)} bytes)")
    else:
        print(text)
