"""Hardening tests: journal fail-soft, watchlist validation, and
JS/Python decision parity (including invalid inputs).

Parity: the decision engine is extracted from index.html and run under
node (skipped if node is unavailable) over a grid of metrics/sides/
sizes; verdict, caution kinds, limit, slippage and per-check
status/category must match preflight.py exactly.
"""

import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest

import agent
import consumer_agent
from preflight import assess_trade

HERE = os.path.dirname(os.path.abspath(__file__))
QUOTE_OK = {"status": "ok", "price_impact_pct": 0.04,
            "out_amount_raw": "1", "swap_usd_value": 499.8,
            "route_labels": ["R"], "age_seconds": 0.0,
            "slippage_bps": 50, "sell_route": True}
HEALTHY = dict(consumer_agent.HEALTHY)


class TestJournalFailSoft(unittest.TestCase):
    def test_journal_failure_returns_status_not_exception(self):
        result = assess_trade(dict(HEALTHY), "buy", 500)
        status = agent.journal_decision(
            consumer_agent.HEALTHY_MINT, result,
            path="/nonexistent-dir-xyz/decisions.jsonl")
        self.assertEqual(status["status"], "failed")

    def test_journal_written_and_mode_labeled(self):
        result = assess_trade(dict(HEALTHY), "buy", 500)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "decisions.jsonl")
            status = agent.journal_decision(
                consumer_agent.HEALTHY_MINT, result, demo=False,
                path=path, data_mode="saved_snapshot")
            self.assertEqual(status["status"], "written")
            entry = json.loads(open(path).readline())
            self.assertEqual(entry["data_mode"], "saved_snapshot")
            self.assertFalse(entry["demo"])


class TestWatchlistValidation(unittest.TestCase):
    def _write(self, tmp, text):
        path = os.path.join(tmp, "watchlist.json")
        with open(path, "w") as fh:
            fh.write(text)
        return path

    def test_valid_watchlist(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(tmp, json.dumps({"mints": [
                "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"]}))
            self.assertEqual(len(agent.load_watchlist(path)), 1)

    def test_string_mints_not_iterated_per_char(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(tmp, json.dumps(
                {"mints": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"}))
            with self.assertRaises(ValueError):
                agent.load_watchlist(path)

    def test_bad_shapes_clear_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            for text in ("not json", "[]", '{"mints": []}',
                         '{"mints": [123]}', '{"mints": ["../x"]}'):
                path = self._write(tmp, text)
                with self.assertRaises(ValueError, msg=text):
                    agent.load_watchlist(path)
            with self.assertRaises(ValueError):
                agent.load_watchlist(os.path.join(tmp, "missing.json"))


def _grid():
    cases = []

    def add(metrics, side, size):
        cases.append({"metrics": metrics, "side": side, "size": size})

    for side in ("buy", "sell"):
        for size in (10, 500, 5000, 100000):
            add(dict(HEALTHY), side, size)
    variants = [
        {"liquidity_usd": None}, {"liquidity_usd": 3000},
        {"liquidity_usd": 30000}, {"price_usd": None},
        {"mint_authority_active": True}, {"mint_authority_active": None},
        {"freeze_authority_active": True},
        {"freeze_authority_active": None},
        {"is_honeypot": True}, {"is_honeypot": None},
        {"is_honeypot": None,
         "jupiter_quote": dict(QUOTE_OK, sell_route=False)},
        {"top10_holder_pct": 85}, {"top10_holder_pct": 64},
        {"top10_holder_pct": None}, {"gt_score": 38}, {"gt_score": None},
        {"pool_age_days": 0.01}, {"pool_age_days": 3.2},
        {"pool_age_days": None}, {"pool_price_usd": 1.08},
        {"pool_price_usd": None}, {"fdv_usd": 900_000_000},
        {"fdv_usd": None}, {"price_change_24h_pct": 87},
        {"price_change_24h_pct": None}, {"volume_24h_usd": None},
        {"volume_24h_usd": 0}, {"liquidity_usd": 9690, "top_pool_reserve_usd": 16639,
         "aggregate_liquidity_usd": 9690},
        {"liquidity_usd": 287476323, "top_pool_reserve_usd": 5903936474,
         "aggregate_liquidity_usd": 287476323},
        {"jupiter_quote": dict(QUOTE_OK, age_seconds=45)},
        {"jupiter_quote": dict(QUOTE_OK, price_impact_pct=4.8)},
        {"jupiter_quote": dict(QUOTE_OK, price_impact_pct=12)},
        {"jupiter_quote": {"status": "no_route", "sell_route": False}},
        {"jupiter_quote": {"status": "unavailable_at_capture",
                           "sell_route": False}},
        {"token_program": "token-2022",
         "permanent_delegate_active": True},
        {"token_program": "token-2022", "transfer_hook_active": True},
        {"token_program": "token-2022", "transfer_fee_bps": 750},
        {"token_program": "token-2022", "transfer_fee_bps": 500},
        {"token_program": "token-2022", "default_account_frozen": True},
        {"token_program": "token-2022",
         "mint_close_authority_active": True},
        {"token_program": "token-2022", "non_transferable": True},
        {"token_program": "token-2022",
         "token_extensions_unknown": ["pausableConfig"]},
        {"token_program": None, "permanent_delegate_active": None,
         "transfer_hook_active": None, "transfer_fee_bps": None,
         "default_account_frozen": None,
         "mint_close_authority_active": None, "non_transferable": None},
        {},
    ]
    for variant in variants:
        m = dict(HEALTHY)
        m.update(variant)
        if variant == {}:
            m = {}
        for side in ("buy", "sell"):
            add(m, side, 500)
    return cases


@unittest.skipUnless(shutil.which("node"), "node not available")
class TestJsPythonParity(unittest.TestCase):
    def test_parity_grid(self):
        html = open(os.path.join(HERE, "index.html")).read()
        engine = re.search(
            r"/\* ---------- decision engine.*?\n(?=/\* ---------- data fetching)",
            html, re.S).group(0)
        cases = _grid()
        runner = engine + """
const cases=JSON.parse(require("fs").readFileSync(0,"utf8"));
const out=cases.map(c=>{
  try{
    const r=assessTrade(c.metrics,c.side,c.size);
    return {verdict:r.verdict,caution_kinds:r.caution_kinds,
      clears_by_resize:r.clears_by_resize,
      limit:r.model_size_limit_usd,slip:r.estimated_slippage_pct,
      checks:r.checks.map(x=>[x.name,x.status,x.category])};
  }catch(e){ return {error:String(e.message||e)}; }
});
process.stdout.write(JSON.stringify(out));
"""
        with tempfile.NamedTemporaryFile(
                "w", suffix=".js", delete=False) as fh:
            fh.write(runner)
            script = fh.name
        try:
            proc = subprocess.run(
                ["node", script], input=json.dumps(cases),
                capture_output=True, text=True, timeout=60)
        finally:
            os.unlink(script)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        js_results = json.loads(proc.stdout)
        self.assertEqual(len(js_results), len(cases))
        for case, js in zip(cases, js_results):
            py = assess_trade(dict(case["metrics"]), case["side"],
                              case["size"])
            label = f"{case['side']} {case['size']} {case['metrics']}"
            self.assertEqual(js["verdict"], py["verdict"], label)
            self.assertEqual(js["caution_kinds"], py["caution_kinds"],
                             label)
            self.assertEqual(js["clears_by_resize"],
                             py["clears_by_resize"], label)
            if py["model_size_limit_usd"] is None:
                self.assertIsNone(js["limit"], label)
            else:
                self.assertAlmostEqual(js["limit"],
                                       py["model_size_limit_usd"],
                                       places=2, msg=label)
            self.assertEqual(
                js["checks"],
                [[c["name"], c["status"], c["category"]]
                 for c in py["checks"]], label)

    def test_parity_invalid_inputs(self):
        html = open(os.path.join(HERE, "index.html")).read()
        engine = re.search(
            r"/\* ---------- decision engine.*?\n(?=/\* ---------- data fetching)",
            html, re.S).group(0)
        runner = engine + """
const bad=[["hold",100],["buy",0],["buy",-5],["buy",NaN],
           ["buy",Infinity],["buy",null],["buy",true],["buy","abc"]];
const out=bad.map(([side,size])=>{
  try{ assessTrade({},side,size); return "no-throw"; }
  catch(e){ return "threw"; }
});
const mints=["../etc/passwd","short","EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"];
out.push(...mints.map(m=>{ try{ validateMint(m); return "ok"; }
                           catch(e){ return "threw"; } }));
process.stdout.write(JSON.stringify(out));
"""
        with tempfile.NamedTemporaryFile(
                "w", suffix=".js", delete=False) as fh:
            fh.write(runner)
            script = fh.name
        try:
            proc = subprocess.run(["node", script], capture_output=True,
                                  text=True, timeout=60)
        finally:
            os.unlink(script)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout),
                         ["threw"] * 8 + ["threw", "threw", "ok"])


if __name__ == "__main__":
    unittest.main()
