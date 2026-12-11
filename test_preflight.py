"""Unit tests for Preflight decision engine + MCP shape. Stdlib only.

Run: python3 -m unittest test_preflight -v
"""

import unittest
from datetime import datetime, timezone

import preflight
from agent import DEMO_FIXTURE, parse_metrics, diff_snapshots
import mcp_server


QUOTE_OK = {"status": "ok", "price_impact_pct": 0.04,
            "out_amount_raw": "499800000", "swap_usd_value": 499.8,
            "route_labels": ["SyntheticRoute"], "age_seconds": 0.0,
            "slippage_bps": 50, "sell_route": True}


def healthy(**overrides):
    m = {
        "liquidity_usd": 2_000_000, "aggregate_liquidity_usd": 6_500_000,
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
    m.update(overrides)
    return m


class TestSlippageMath(unittest.TestCase):
    def test_zero_size_zero_impact(self):
        self.assertEqual(preflight.estimate_slippage_pct(0, 100_000), 0.0)

    def test_impact_formula(self):
        # quote reserve = 50k; 500/(50500) = 0.990%
        self.assertAlmostEqual(
            preflight.estimate_slippage_pct(500, 100_000), 0.990, places=3)

    def test_impact_grows_with_size(self):
        small = preflight.estimate_slippage_pct(100, 100_000)
        big = preflight.estimate_slippage_pct(10_000, 100_000)
        self.assertLess(small, big)
        self.assertAlmostEqual(big, 16.667, places=3)

    def test_unknown_liquidity(self):
        self.assertIsNone(preflight.estimate_slippage_pct(500, None))
        self.assertIsNone(preflight.estimate_slippage_pct(500, 0))


class TestMaxSafeSize(unittest.TestCase):
    def test_impact_bound(self):
        # liquidity 100k -> quote 50k -> 2% impact size = 0.02/0.98*50k
        self.assertAlmostEqual(
            preflight.max_safe_size_usd(100_000), 1020.41, places=2)

    def test_volume_cap_binds(self):
        # 5% of 10k volume = 500 < impact bound
        self.assertEqual(preflight.max_safe_size_usd(100_000, 10_000), 500.0)

    def test_max_safe_actually_yields_2pct(self):
        size = preflight.max_safe_size_usd(18400, 61000)
        self.assertAlmostEqual(
            preflight.estimate_slippage_pct(size, 18400), 2.0, places=2)

    def test_unknown(self):
        self.assertIsNone(preflight.max_safe_size_usd(None))
        self.assertIsNone(preflight.max_safe_size_usd(0))


class TestVerdicts(unittest.TestCase):
    def test_healthy_small_trade_allows(self):
        r = preflight.assess_trade(healthy(), "buy", 500)
        self.assertEqual(r["verdict"], "ALLOW")
        self.assertEqual(r["reasons"], [])
        self.assertEqual(r["unknowns"], [])

    def test_huge_trade_into_thin_pool_blocks(self):
        r = preflight.assess_trade(healthy(liquidity_usd=20_000), "buy", 10_000)
        self.assertEqual(r["verdict"], "BLOCK")

    def test_tiny_liquidity_blocks_any_size(self):
        r = preflight.assess_trade(healthy(liquidity_usd=3_000), "buy", 10)
        self.assertEqual(r["verdict"], "BLOCK")

    def test_thin_but_tradeable_is_caution_by_risk(self):
        r = preflight.assess_trade(healthy(liquidity_usd=30_000), "buy", 100)
        self.assertEqual(r["verdict"], "CAUTION")
        self.assertEqual(r["caution_kinds"], ["risk"])
        self.assertFalse(r["clears_by_resize"])

    def test_honeypot_blocks(self):
        r = preflight.assess_trade(healthy(is_honeypot=True), "buy", 100)
        self.assertEqual(r["verdict"], "BLOCK")

    def test_freeze_blocks_sell_cautions_buy(self):
        m = healthy(freeze_authority_active=True)
        self.assertEqual(preflight.assess_trade(m, "sell", 100)["verdict"], "BLOCK")
        self.assertEqual(preflight.assess_trade(m, "buy", 100)["verdict"], "CAUTION")

    def test_mint_active_cautions_by_risk_on_buy_context_on_sell(self):
        r = preflight.assess_trade(healthy(mint_authority_active=True), "buy", 100)
        self.assertEqual(r["verdict"], "CAUTION")
        self.assertEqual(r["caution_kinds"], ["risk"])
        r2 = preflight.assess_trade(healthy(mint_authority_active=True),
                                    "sell", 100)
        self.assertEqual(r2["verdict"], "ALLOW")  # context, not a blocker

    def test_holder_concentration_blocks_buy(self):
        r = preflight.assess_trade(healthy(top10_holder_pct=85), "buy", 100)
        self.assertEqual(r["verdict"], "BLOCK")
        r2 = preflight.assess_trade(healthy(top10_holder_pct=85), "sell", 100)
        self.assertEqual(r2["verdict"], "CAUTION")

    def test_new_pool_blocks(self):
        r = preflight.assess_trade(healthy(pool_age_days=0.01), "buy", 100)
        self.assertEqual(r["verdict"], "BLOCK")

    def test_price_deviation_blocks(self):
        r = preflight.assess_trade(healthy(pool_price_usd=1.08), "buy", 100)
        self.assertEqual(r["verdict"], "BLOCK")

    def test_demo_fixture_blocks_at_500(self):
        r = preflight.assess_trade(DEMO_FIXTURE["metrics"], "buy", 500)
        self.assertEqual(r["verdict"], "BLOCK")
        self.assertAlmostEqual(r["max_safe_size_usd"], 187.76, places=2)


class TestMissingData(unittest.TestCase):
    def test_unknown_liquidity_blocks(self):
        r = preflight.assess_trade(healthy(liquidity_usd=None), "buy", 100)
        self.assertEqual(r["verdict"], "BLOCK")

    def test_unknown_price_blocks(self):
        r = preflight.assess_trade(healthy(price_usd=None), "buy", 100)
        self.assertEqual(r["verdict"], "BLOCK")

    def test_unknown_context_is_caution_not_allow(self):
        r = preflight.assess_trade(healthy(gt_score=None, top10_holder_pct=None),
                                   "buy", 100)
        self.assertEqual(r["verdict"], "CAUTION")
        self.assertIn("CoinGecko GT Score", r["unknowns"])

    def test_everything_unknown_blocks(self):
        r = preflight.assess_trade({}, "buy", 100)
        self.assertEqual(r["verdict"], "BLOCK")
        self.assertIsNone(r["max_safe_size_usd"])

    def test_invalid_inputs_raise(self):
        for side, size in [("hold", 100), ("BUY", 100), ("buy", 0),
                           ("buy", -5), ("buy", float("nan")),
                           ("buy", float("inf")), ("buy", None),
                           ("buy", True), ("buy", "abc")]:
            with self.assertRaises(ValueError, msg=f"{side} {size}"):
                preflight.assess_trade(healthy(), side, size)


class TestParsing(unittest.TestCase):
    def test_parse_payloads(self):
        now = datetime(2026, 12, 11, tzinfo=timezone.utc)
        token = {
            "data": {"attributes": {
                "name": "Example", "symbol": "EX", "price_usd": "0.5",
                "fdv_usd": "5000000", "market_cap_usd": "2000000",
                "total_reserve_in_usd": "250000",
                "volume_usd": {"h24": "80000"}}},
            "included": [{"type": "pool", "attributes": {
                "name": "EX / SOL", "reserve_in_usd": "250000",
                "base_token_price_usd": "0.51",
                "pool_created_at": "2026-11-11T00:00:00Z",
                "price_change_percentage": {"h24": "12.5"}}}],
        }
        info = {"data": {"attributes": {
            "gt_score": 64, "is_honeypot": False,
            "holders": {"count": 1200,
                        "distribution_percentage": {"top_10": "33.3"}}}}}
        mint = {"value": {"data": {"parsed": {"info": {
            "mintAuthority": None, "freezeAuthority": "SomeKey111",
            "decimals": 6, "supply": "1000000000"}}}}}
        metrics, facts = parse_metrics(token, info, None, mint, now=now)
        self.assertEqual(metrics["liquidity_usd"], 250000)
        self.assertEqual(metrics["price_usd"], 0.5)
        self.assertEqual(metrics["pool_price_usd"], 0.51)
        self.assertFalse(metrics["mint_authority_active"])
        self.assertTrue(metrics["freeze_authority_active"])
        self.assertEqual(facts["holder_count"], 1200)

    def test_parse_empty_all_unknown(self):
        metrics, _ = parse_metrics(None, None, None, None)
        r = preflight.assess_trade(metrics, "buy", 100)
        self.assertEqual(r["verdict"], "BLOCK")

    def test_parse_live_top_holders_shape(self):
        # Live Analyst shape: data is a dict, rows under
        # data.attributes.holders with flat string percentages.
        info = {"data": {"attributes": {
            "holders": {"count": 100,
                        "distribution_percentage": {"top_10": "40.4103"}}}}}
        holders = {"data": {"id": "solana_X", "type": "top_holder",
                            "attributes": {
                                "last_updated_at": "2026-12-11T03:03:25.049Z",
                                "holders": [
                                    {"rank": 1, "address": "A", "label": None,
                                     "amount": "10", "percentage": "10.6207",
                                     "value": "100"},
                                    {"rank": 2, "address": "B", "label": "Wallet 3",
                                     "amount": "9", "percentage": "9.4858",
                                     "value": "90"}]}}}
        metrics, _ = parse_metrics(None, info, holders, None)
        self.assertAlmostEqual(metrics["top10_holder_pct"], 20.1065)
        self.assertEqual(metrics["top10_holder_pct_source"],
                         "CoinGecko top_holders (Analyst+)")

    def test_parse_old_top_holders_shape_still_works(self):
        holders = {"data": [
            {"attributes": {"percentage": "12.5"}},
            {"attributes": {"percent": 7.5}}]}
        metrics, _ = parse_metrics(None, None, holders, None)
        self.assertEqual(metrics["top10_holder_pct"], 20.0)

    def test_parse_authority_yes_no_strings_fallback(self):
        # Live info flags are "yes"/"no" strings; honeypot may be "unknown".
        info = {"data": {"attributes": {
            "is_honeypot": "unknown", "mint_authority": "no",
            "freeze_authority": "yes", "gt_score": 58.879701298701306}}}
        metrics, _ = parse_metrics(None, info, None, None,
                                   rpc_status="unavailable")
        self.assertFalse(metrics["mint_authority_active"])
        self.assertTrue(metrics["freeze_authority_active"])
        self.assertEqual(metrics["mint_authority_active_source"],
                         "CoinGecko token info (RPC unavailable)")
        # Snapshot provenance must not invent an RPC failure.
        metrics2, _ = parse_metrics(None, info, None, None,
                                    rpc_status="not_attempted")
        self.assertIn("RPC not captured",
                      metrics2["mint_authority_active_source"])
        self.assertIsNone(metrics["is_honeypot"])
        self.assertAlmostEqual(metrics["gt_score"], 58.8797, places=3)

    def test_parse_quote_token_pool_orientation(self):
        # Token is the pool's quote token (USDC-style): pool price must come
        # from quote_token_price_usd, not the base token's price.
        token = {
            "data": {"attributes": {
                "name": "USD Coin", "symbol": "USDC",
                "address": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
                "price_usd": "1.0015", "total_reserve_in_usd": "1000000",
                "volume_usd": {"h24": "500000"}}},
            "included": [{"type": "pool", "attributes": {
                "name": "MONERO / USDC", "reserve_in_usd": "800000",
                "base_token_price_usd": "297.34",
                "quote_token_price_usd": "1.0015",
                "price_change_percentage": {"h24": "5.0"}},
                "relationships": {
                    "base_token": {"data": {"id": "solana_FsxctzyfiFoHLjGkmew1is5grrBexeY5NHMnSFbL78UV"}},
                    "quote_token": {"data": {"id": "solana_EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"}}}}],
        }
        metrics, _ = parse_metrics(token, None, None, None)
        self.assertEqual(metrics["pool_price_usd"], 1.0015)
        self.assertIsNone(metrics["price_change_24h_pct"])

    def test_parse_authority_unrecognized_stays_unknown(self):
        info = {"data": {"attributes": {
            "mint_authority": "unknown", "freeze_authority": None}}}
        metrics, _ = parse_metrics(None, info, None, None)
        self.assertIsNone(metrics["mint_authority_active"])
        self.assertIsNone(metrics["freeze_authority_active"])


class TestMonitorDiff(unittest.TestCase):
    def base(self, **kw):
        snap = {"verdict": "ALLOW", "liquidity_usd": 100_000,
                "max_safe_size_usd": 1000, "mint_authority_active": False,
                "freeze_authority_active": False, "symbol": "EX"}
        snap.update(kw)
        return snap

    def test_stable_no_alert(self):
        self.assertEqual(diff_snapshots("M", self.base(), self.base()), [])

    def test_verdict_change_alerts(self):
        alerts = diff_snapshots("M", self.base(), self.base(verdict="BLOCK"))
        self.assertTrue(any("ALLOW -> BLOCK" in a for a in alerts))

    def test_liquidity_drain_alerts(self):
        alerts = diff_snapshots("M", self.base(),
                                self.base(liquidity_usd=40_000))
        self.assertTrue(any("exit liquidity dropped" in a for a in alerts))


class TestMcpShape(unittest.TestCase):
    CFG = {"api_key": "", "plan": "demo",
           "rpc_url": "https://api.mainnet-beta.solana.com",
           "telegram_token": "", "telegram_chat": ""}

    def test_initialize_echoes_supported_version(self):
        resp = mcp_server.handle(self.CFG, {
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "t", "version": "1"}}})
        self.assertEqual(resp["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(resp["result"]["serverInfo"]["name"], "preflight")

    def test_notification_gets_no_response(self):
        self.assertIsNone(mcp_server.handle(self.CFG, {
            "jsonrpc": "2.0", "method": "notifications/initialized"}))

    def test_tools_list_shape(self):
        resp = mcp_server.handle(self.CFG, {
            "jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = resp["result"]["tools"]
        self.assertEqual([t["name"] for t in tools],
                         ["preflight_check", "max_safe_size", "watchlist_status"])
        for tool in tools:
            self.assertEqual(tool["inputSchema"]["type"], "object")
            self.assertTrue(tool["description"])

    def test_tools_call_demo(self):
        resp = mcp_server.handle(self.CFG, {
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "preflight_check", "arguments": {
                "mint": "DemoMint1111111111111111111111111111111", "side": "buy", "size_usd": 500,
                "demo": True}}})
        result = resp["result"]
        self.assertFalse(result["isError"])
        self.assertEqual(result["structuredContent"]["verdict"], "BLOCK")
        self.assertTrue(result["structuredContent"]["demo_data"])

    def test_unknown_tool_errors(self):
        resp = mcp_server.handle(self.CFG, {
            "jsonrpc": "2.0", "id": 4, "method": "tools/call",
            "params": {"name": "nope", "arguments": {}}})
        self.assertIn("error", resp)


class TestPolicyTaxonomy(unittest.TestCase):
    def test_fdv_multiple_is_context_not_allow_blocker(self):
        r = preflight.assess_trade(
            healthy(fdv_usd=900_000_000), "buy", 500)  # 138x aggregate
        self.assertEqual(r["verdict"], "ALLOW")
        fdv = [c for c in r["checks"] if c["name"] == "fdv_multiple"][0]
        self.assertEqual(fdv["status"], "context")

    def test_honeypot_unknown_needs_sell_route_evidence(self):
        r = preflight.assess_trade(
            healthy(is_honeypot=None,
                    jupiter_quote=dict(QUOTE_OK, sell_route=False)),
            "buy", 500)
        self.assertEqual(r["verdict"], "CAUTION")
        self.assertEqual(r["caution_kinds"], ["uncertainty"])
        r2 = preflight.assess_trade(healthy(is_honeypot=None), "buy", 500)
        self.assertEqual(r2["verdict"], "ALLOW")  # sell route quoted

    def test_caution_by_size_clears_by_resize_flag(self):
        r = preflight.assess_trade(
            healthy(jupiter_quote=dict(QUOTE_OK, price_impact_pct=4.8)),
            "buy", 100_000)
        self.assertEqual(r["verdict"], "CAUTION")
        self.assertEqual(r["caution_kinds"], ["size"])
        self.assertTrue(r["clears_by_resize"])

    def test_quote_stale_and_no_route_are_uncertainty(self):
        for quote in (dict(QUOTE_OK, age_seconds=45),
                      {"status": "no_route", "sell_route": False},
                      {"status": "error", "detail": "down",
                       "sell_route": False},
                      {"status": "unavailable_at_capture",
                       "sell_route": False}):
            r = preflight.assess_trade(healthy(jupiter_quote=quote),
                                       "buy", 500)
            self.assertEqual(r["verdict"], "CAUTION", quote)
            self.assertEqual(r["caution_kinds"], ["uncertainty"], quote)

    def test_quote_impact_blocks(self):
        r = preflight.assess_trade(
            healthy(jupiter_quote=dict(QUOTE_OK, price_impact_pct=12.0)),
            "buy", 500)
        self.assertEqual(r["verdict"], "BLOCK")

    def test_validate_mint(self):
        self.assertTrue(preflight.validate_mint(
            "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"))
        for bad in ("../etc/passwd", "abc/def", "short", "0OIl" * 10,
                    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v?x=1",
                    "", None, 123):
            with self.assertRaises(ValueError, msg=str(bad)):
                preflight.validate_mint(bad)


class TestTopPoolLiquidity(unittest.TestCase):
    def test_limit_uses_top_pool_not_aggregate(self):
        # BONK-shaped: aggregate $1.30M, top pool $187K -> limit ~$1.9K.
        r = preflight.assess_trade(
            healthy(liquidity_usd=187_373.3726,
                    aggregate_liquidity_usd=1_304_749.16,
                    volume_24h_usd=416_700.28),
            "buy", 500)
        self.assertAlmostEqual(r["model_size_limit_usd"], 1911.97,
                               places=2)
        self.assertIn("min(top pool", r["size_limit_basis"])

    def test_inconsistent_pool_capped_not_filtered(self):
        # USDC-shaped: fake pool reserve >> aggregate. Pool is kept,
        # decision liquidity capped at aggregate, extreme inconsistency
        # (>10x) is risk evidence — not a liquidity BLOCK.
        token = {
            "data": {"attributes": {
                "name": "USD Coin", "symbol": "USDC",
                "address": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
                "price_usd": "1.0015",
                "total_reserve_in_usd": "287476323",
                "volume_usd": {"h24": "524825737"}}},
            "included": [{"type": "pool", "attributes": {
                "name": "FAKE / USDC", "reserve_in_usd": "5903936474",
                "quote_token_price_usd": "1.0002"},
                "relationships": {
                    "base_token": {"data": {"id": "solana_X"}},
                    "quote_token": {"data": {
                        "id": "solana_EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"}}}}],
        }
        metrics, _ = parse_metrics(token, None, None, None,
                                   rpc_status="not_attempted")
        self.assertEqual(metrics["pools_inconsistent"], 1)
        self.assertEqual(metrics["top_pool_reserve_usd"], 5903936474.0)
        self.assertEqual(metrics["liquidity_usd"], 287476323.0)
        r = preflight.assess_trade(metrics, "buy", 500)
        self.assertEqual(r["verdict"], "CAUTION")
        pc = [c for c in r["checks"] if c["name"] == "pool_consistency"][0]
        self.assertEqual((pc["status"], pc["category"]), ("caution", "risk"))
        self.assertIn("liquidity capped at aggregate", pc["reason"])

    def test_neurabook_aggregate_lag_regression(self):
        # Synthetic replay of live NEURABOOK numbers (2026-12-11):
        # aggregate $9,690 lags legit top pool $16,639 (172%). Old
        # filter deleted the top pool -> BLOCK, limit $18.59. Now:
        # capped at $9,690, CAUTION, limit $98.88.
        token = {
            "data": {"attributes": {
                "name": "NEURABOOK", "symbol": "NEURABOOK",
                "address": "EqFSGHMqYmgzMzNMJbWsjH3qzXMW2KzhT4HuviAZpump",
                "price_usd": "0.000059", "fdv_usd": "59000",
                "total_reserve_in_usd": "9690",
                "volume_usd": {"h24": "1450000"}}},
            "included": [
                {"type": "pool", "attributes": {
                    "name": "NEURABOOK / SOL", "reserve_in_usd": "16639",
                    "base_token_price_usd": "0.000059"},
                 "relationships": {
                     "base_token": {"data": {"id": "solana_EqFSGHMqYmgzMzNMJbWsjH3qzXMW2KzhT4HuviAZpump"}},
                     "quote_token": {"data": {"id": "solana_So11111111111111111111111111111111111111112"}}}},
                {"type": "pool", "attributes": {
                    "name": "NEURABOOK / SOL", "reserve_in_usd": "1821",
                    "base_token_price_usd": "0.000059"},
                 "relationships": {
                     "base_token": {"data": {"id": "solana_EqFSGHMqYmgzMzNMJbWsjH3qzXMW2KzhT4HuviAZpump"}},
                     "quote_token": {"data": {"id": "solana_So11111111111111111111111111111111111111112"}}}}],
        }
        info = {"data": {"attributes": {
            "gt_score": 60, "is_honeypot": "unknown",
            "mint_authority": "no", "freeze_authority": "no",
            "holders": {"distribution_percentage": {"top_10": "34.7"}}}}}
        metrics, facts = parse_metrics(token, info, None, None,
                                       rpc_status="not_attempted")
        self.assertEqual(metrics["liquidity_usd"], 9690.0)
        self.assertEqual(facts["top_pool_reserve_usd"], 16639.0)
        r500 = preflight.assess_trade(metrics, "buy", 500)
        self.assertEqual(r500["verdict"], "CAUTION")
        self.assertEqual(r500["caution_kinds"],
                         ["risk", "size", "uncertainty"])
        self.assertAlmostEqual(r500["model_size_limit_usd"], 98.88, places=2)
        pc = [c for c in r500["checks"]
              if c["name"] == "pool_consistency"][0]
        self.assertEqual((pc["status"], pc["category"]),
                         ("unknown", "uncertainty"))
        self.assertFalse(pc["clears_by_resize"])
        r50 = preflight.assess_trade(metrics, "buy", 50)
        self.assertEqual(r50["verdict"], "CAUTION")
        self.assertNotIn("size", r50["caution_kinds"])

    def test_bio_krusty_still_block(self):
        # Synthetic replay of live BIO / KRUSTY numbers (2026-12-11).
        bio = preflight.assess_trade(
            healthy(liquidity_usd=186_000, fdv_usd=2_560_000,
                    top10_holder_pct=80.89, mint_authority_active=True),
            "buy", 500)
        self.assertEqual(bio["verdict"], "BLOCK")  # top-10 >80% buy
        krusty = preflight.assess_trade(
            healthy(liquidity_usd=2_200, top10_holder_pct=83.7),
            "buy", 500)
        self.assertEqual(krusty["verdict"], "BLOCK")  # micro pool + top-10


class TestMcpHardening(unittest.TestCase):
    CFG = TestMcpShape.CFG
    BONK = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"

    def call(self, name, args, msg_id=9):
        return mcp_server.handle(self.CFG, {
            "jsonrpc": "2.0", "id": msg_id, "method": "tools/call",
            "params": {"name": name, "arguments": args}})

    def test_tools_have_output_schema_and_annotations(self):
        resp = mcp_server.handle(self.CFG, {
            "jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        for tool in resp["result"]["tools"]:
            self.assertIn("outputSchema", tool)
            self.assertIn("readOnlyHint", tool["annotations"])

    def test_missing_args_clear_error(self):
        resp = self.call("preflight_check", {"mint": self.BONK})
        self.assertTrue(resp["result"]["isError"])
        self.assertIn("missing required argument",
                      resp["result"]["content"][0]["text"])

    def test_invalid_mint_and_size_rejected(self):
        for args in ({"mint": "../x", "side": "buy", "size_usd": 5},
                     {"mint": self.BONK, "side": "buy",
                      "size_usd": float("nan")},
                     {"mint": self.BONK, "side": "hold", "size_usd": 5}):
            resp = self.call("preflight_check", args)
            self.assertTrue(resp["result"]["isError"], args)

    def test_snapshot_identity_binding(self):
        resp = self.call("preflight_check", {
            "mint": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
            "side": "buy", "size_usd": 500, "snapshot": "BONK"})
        self.assertTrue(resp["result"]["isError"])
        self.assertIn("bound to mint",
                      resp["result"]["content"][0]["text"])

    def test_snapshot_check_and_max_safe(self):
        resp = self.call("preflight_check", {
            "mint": self.BONK, "side": "buy", "size_usd": 500,
            "snapshot": "BONK"})
        payload = resp["result"]["structuredContent"]
        self.assertEqual(payload["verdict"], "CAUTION")
        self.assertEqual(payload["caution_kinds"], ["uncertainty"])
        self.assertEqual(payload["data_mode"], "saved_snapshot")
        self.assertFalse(payload["demo_data"])
        self.assertIn("journal_status", payload)
        resp2 = self.call("max_safe_size", {
            "mint": self.BONK, "snapshot": "BONK"})
        payload2 = resp2["result"]["structuredContent"]
        self.assertAlmostEqual(payload2["model_size_limit_usd"], 1911.97,
                               places=2)

    def test_notification_with_id_not_answered(self):
        self.assertIsNone(mcp_server.handle(self.CFG, {
            "jsonrpc": "2.0", "id": 5,
            "method": "notifications/cancelled"}))

    def test_response_is_valid_json_no_nan(self):
        import json as _json
        resp = self.call("preflight_check", {
            "mint": self.BONK, "side": "buy", "size_usd": 500,
            "snapshot": "BONK"})
        text = _json.dumps(resp, allow_nan=False)
        self.assertNotIn("NaN", text)


if __name__ == "__main__":
    unittest.main()
