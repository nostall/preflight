"""Token-2022 extension checks: RPC parsing + policy. Stdlib only.

Synthetic getAccountInfo jsonParsed payloads shaped like mainnet
responses. Policy: permanent delegate = BLOCK buy / risk sell,
transfer hook = risk, transfer fee >5% = risk (fee shown), default
frozen = risk, non-transferable = BLOCK, mint close authority =
context, unrecognized/unparseable = uncertainty, unmeasured program
(e.g. saved snapshot) = uncertainty, never assumed safe.
"""

import unittest

import preflight
from agent import (TOKEN_2022_PROGRAM_ID, TOKEN_PROGRAM_ID,
                   parse_metrics, parse_mint_extensions)
from snapshots import snapshot_metrics
from test_preflight import healthy

DELEGATE = "De1egate1111111111111111111111111111111111"
HOOK_PROGRAM = "HookProgram11111111111111111111111111111111"


def mint_payload(owner=TOKEN_2022_PROGRAM_ID, extensions=None,
                 program="spl-token-2022"):
    info = {"decimals": 6, "freezeAuthority": None, "isInitialized": True,
            "mintAuthority": None, "supply": "1000000"}
    if extensions is not None:
        info["extensions"] = extensions
    return {"context": {"slot": 1},
            "value": {"data": {"parsed": {"info": info, "type": "mint"},
                               "program": program, "space": 82},
                      "executable": False, "lamports": 1461600,
                      "owner": owner, "rentEpoch": 0}}


def ext(name, state):
    return {"extension": name, "state": state}


def check(result, name):
    return next(c for c in result["checks"] if c["name"] == name)


def assess_with_extensions(extensions, side="buy", size=500):
    metrics, _ = parse_mint_extensions(mint_payload(extensions=extensions))
    m = healthy()
    m.update(metrics)
    return preflight.assess_trade(m, side, size), metrics


class TestParseMintExtensions(unittest.TestCase):
    def test_classic_program_measured_absent(self):
        metrics, present = parse_mint_extensions(
            mint_payload(owner=TOKEN_PROGRAM_ID, program="spl-token"))
        self.assertEqual(metrics["token_program"], "spl-token")
        self.assertEqual(present, [])
        self.assertFalse(metrics["permanent_delegate_active"])
        self.assertEqual(metrics["transfer_fee_bps"], 0.0)
        self.assertFalse(metrics["non_transferable"])

    def test_token2022_no_extensions(self):
        metrics, _ = parse_mint_extensions(mint_payload(extensions=[]))
        self.assertEqual(metrics["token_program"], "token-2022")
        self.assertFalse(metrics["transfer_hook_active"])
        self.assertIsNone(metrics["token_extensions_unknown"])

    def test_unknown_owner_unverified(self):
        metrics, _ = parse_mint_extensions(
            mint_payload(owner="SomeOtherProgram111111111111111111111111",
                         program="unknown", extensions=[]))
        self.assertIsNone(metrics["token_program"])
        self.assertIsNone(metrics["permanent_delegate_active"])

    def test_missing_extensions_field_is_unknown(self):
        metrics, _ = parse_mint_extensions(mint_payload(extensions=None))
        self.assertEqual(metrics["token_program"], "token-2022")
        self.assertTrue(metrics["token_extensions_unknown"])
        self.assertIsNone(metrics["permanent_delegate_active"])

    def test_permanent_delegate_present_and_null(self):
        metrics, _ = parse_mint_extensions(mint_payload(extensions=[
            ext("permanentDelegate", {"delegate": DELEGATE})]))
        self.assertTrue(metrics["permanent_delegate_active"])
        metrics, _ = parse_mint_extensions(mint_payload(extensions=[
            ext("permanentDelegate", {"delegate": None})]))
        self.assertFalse(metrics["permanent_delegate_active"])

    def test_transfer_hook_program_id(self):
        metrics, _ = parse_mint_extensions(mint_payload(extensions=[
            ext("transferHook", {"authority": DELEGATE,
                                 "programId": HOOK_PROGRAM})]))
        self.assertTrue(metrics["transfer_hook_active"])
        metrics, _ = parse_mint_extensions(mint_payload(extensions=[
            ext("transferHook", {"authority": None, "programId": None})]))
        self.assertFalse(metrics["transfer_hook_active"])

    def test_transfer_fee_uses_larger_schedule(self):
        metrics, _ = parse_mint_extensions(mint_payload(extensions=[
            ext("transferFeeConfig", {
                "transferFeeConfigAuthority": DELEGATE,
                "withdrawWithheldAuthority": DELEGATE,
                "withheldAmount": "0",
                "olderTransferFee": {"epoch": 100, "maximumFee": "1000",
                                     "transferFeeBasisPoints": 100},
                "newerTransferFee": {"epoch": 200, "maximumFee": "1000",
                                     "transferFeeBasisPoints": 750}})]))
        self.assertEqual(metrics["transfer_fee_bps"], 750.0)

    def test_default_account_state_frozen(self):
        metrics, _ = parse_mint_extensions(mint_payload(extensions=[
            ext("defaultAccountState", {"accountState": "frozen"})]))
        self.assertTrue(metrics["default_account_frozen"])
        metrics, _ = parse_mint_extensions(mint_payload(extensions=[
            ext("defaultAccountState", {"accountState": "initialized"})]))
        self.assertFalse(metrics["default_account_frozen"])

    def test_mint_close_authority_and_non_transferable(self):
        metrics, present = parse_mint_extensions(mint_payload(extensions=[
            ext("mintCloseAuthority", {"closeAuthority": DELEGATE}),
            ext("nonTransferable", {})]))
        self.assertTrue(metrics["mint_close_authority_active"])
        self.assertTrue(metrics["non_transferable"])
        self.assertEqual(present,
                         ["mintCloseAuthority", "nonTransferable"])

    def test_unrecognized_and_malformed_are_unknown(self):
        metrics, _ = parse_mint_extensions(mint_payload(extensions=[
            ext("pausableConfig", {"authority": DELEGATE}),
            ext("tokenMetadata", {"name": "x"}),   # benign, recognized
            {"extension": "transferHook", "state": "garbage"},
            {"nope": True}]))
        self.assertEqual(metrics["token_extensions_unknown"],
                         ["pausableConfig", "transferHook", "unparseable"])
        self.assertIsNone(metrics["transfer_hook_active"])


class TestExtensionPolicy(unittest.TestCase):
    def test_permanent_delegate_blocks_buy_risks_sell(self):
        extensions = [ext("permanentDelegate", {"delegate": DELEGATE})]
        r, _ = assess_with_extensions(extensions, "buy")
        self.assertEqual(r["verdict"], "BLOCK")
        self.assertEqual(check(r, "permanent_delegate")["category"],
                         "hard_block")
        r, _ = assess_with_extensions(extensions, "sell")
        self.assertEqual(r["verdict"], "CAUTION")
        self.assertEqual(r["caution_kinds"], ["risk"])
        self.assertFalse(r["clears_by_resize"])

    def test_transfer_hook_is_risk(self):
        r, _ = assess_with_extensions([ext("transferHook", {
            "authority": DELEGATE, "programId": HOOK_PROGRAM})])
        self.assertEqual(r["verdict"], "CAUTION")
        self.assertEqual(r["caution_kinds"], ["risk"])
        self.assertEqual(check(r, "transfer_hook")["status"], "caution")

    def test_transfer_fee_over_5pct_is_risk_with_fee_shown(self):
        r, _ = assess_with_extensions([ext("transferFeeConfig", {
            "olderTransferFee": {"transferFeeBasisPoints": 600},
            "newerTransferFee": {"transferFeeBasisPoints": 600}})])
        c = check(r, "transfer_fee")
        self.assertEqual((c["status"], c["category"]), ("caution", "risk"))
        self.assertIn("6.00%", c["display"])
        self.assertEqual(r["verdict"], "CAUTION")

    def test_transfer_fee_at_5pct_passes(self):
        r, _ = assess_with_extensions([ext("transferFeeConfig", {
            "olderTransferFee": {"transferFeeBasisPoints": 500},
            "newerTransferFee": {"transferFeeBasisPoints": 100}})])
        self.assertEqual(check(r, "transfer_fee")["status"], "pass")
        self.assertEqual(r["verdict"], "ALLOW")

    def test_default_frozen_is_risk(self):
        r, _ = assess_with_extensions([
            ext("defaultAccountState", {"accountState": "frozen"})])
        self.assertEqual(r["verdict"], "CAUTION")
        self.assertEqual(check(r, "default_account_state")["category"],
                         "risk")

    def test_non_transferable_blocks(self):
        for side in ("buy", "sell"):
            r, _ = assess_with_extensions(
                [ext("nonTransferable", {})], side)
            self.assertEqual(r["verdict"], "BLOCK", side)

    def test_mint_close_authority_is_context_only(self):
        r, _ = assess_with_extensions([
            ext("mintCloseAuthority", {"closeAuthority": DELEGATE})])
        self.assertEqual(check(r, "mint_close_authority")["status"],
                         "context")
        self.assertEqual(r["verdict"], "ALLOW")

    def test_unrecognized_extension_is_uncertainty(self):
        r, _ = assess_with_extensions([
            ext("pausableConfig", {"authority": DELEGATE})])
        self.assertEqual(r["verdict"], "CAUTION")
        self.assertEqual(r["caution_kinds"], ["uncertainty"])
        self.assertEqual(
            check(r, "token_extensions_unknown")["status"], "unknown")

    def test_clean_token2022_allows(self):
        r, _ = assess_with_extensions([
            ext("tokenMetadata", {"name": "Clean"}),
            ext("transferFeeConfig", {
                "olderTransferFee": {"transferFeeBasisPoints": 25},
                "newerTransferFee": {"transferFeeBasisPoints": 25}})])
        self.assertEqual(r["verdict"], "ALLOW")
        self.assertEqual(check(r, "token_program")["display"], "Token-2022")

    def test_unmeasured_program_is_uncertainty(self):
        m = healthy(token_program=None, permanent_delegate_active=None,
                    transfer_hook_active=None, transfer_fee_bps=None,
                    default_account_frozen=None,
                    mint_close_authority_active=None,
                    non_transferable=None)
        r = preflight.assess_trade(m, "buy", 500)
        self.assertEqual(r["verdict"], "CAUTION")
        self.assertEqual(r["caution_kinds"], ["uncertainty"])
        self.assertEqual(check(r, "token_extensions")["status"], "unknown")


class TestSnapshotHonesty(unittest.TestCase):
    def test_bonk_snapshot_extensions_unverified_verdict_unchanged(self):
        metrics, _, _ = snapshot_metrics("BONK")
        self.assertIsNone(metrics["token_program"])
        self.assertIn("RPC not captured",
                      metrics["token_extensions_source"])
        r = preflight.assess_trade(metrics, "buy", 500)
        self.assertEqual(r["verdict"], "CAUTION")
        self.assertEqual(r["caution_kinds"], ["uncertainty"])
        self.assertEqual(r["model_size_limit_usd"], 1911.97)
        self.assertEqual(check(r, "token_extensions")["status"], "unknown")

    def test_parse_metrics_wires_extensions(self):
        mint = mint_payload(extensions=[
            ext("permanentDelegate", {"delegate": DELEGATE})])
        metrics, facts = parse_metrics(None, None, None, mint)
        self.assertEqual(metrics["token_program"], "token-2022")
        self.assertTrue(metrics["permanent_delegate_active"])
        self.assertEqual(facts["token_extensions"], ["permanentDelegate"])


if __name__ == "__main__":
    unittest.main()
