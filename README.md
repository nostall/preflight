# Preflight — a pre-trade safety gate for Solana trading agents

**A safety gate trading agents call before a swap. It does not pick
tokens or trade.** You give it the trade you already planned — mint,
side, size in USD — and it answers **ALLOW, CAUTION, or BLOCK**, with
the evidence stapled to it.

## Try it now — no API key

**Live demo: https://nostall.github.io/preflight/**

Click one of the three examples at the top — **ALLOW** (synthetic
healthy token, labeled), **CAUTION** (real BONK data saved
2026-12-11), **BLOCK** (labeled fixture) — and see all three answers
in under a minute. No key, no signup. To check your own token, paste
a mint and your CoinGecko key into the form below the examples.

## The problem

Autonomous trading agents move funds on long-tail Solana tokens with no
safety layer. They read a signal, size a position, and swap — into
pools with $3K of liquidity, active mint authorities, and prices 8%
away from market. Rug checkers exist for humans; **Preflight is
infrastructure other agents call before moving funds**, over MCP, CLI,
or this web demo. The same decision engine powers all three, so every
interface returns identical verdicts for identical inputs.

## One real result

Real user testing, 2026-12-11: three live tokens checked at $500.
**KRUSTY → BLOCK** ($2.2K liquidity, top-10 holders 83.7% — a dead
microcap). **BIO → BLOCK** (healthy $186K pool, but top-10 holders
80.89% and mint authority still active). **NEURABOOK → CAUTION**,
model size limit **$98.88** — and that one caught a real bug in our
own pool filter, fixed the same day with a regression test. Most
pump.fun microcaps will BLOCK or CAUTION; that is the stance, not a
malfunction. A verdict applies to that size at that time, and ALLOW
never means "this token is safe".

## What it is / isn't

- **Is:** a read-only clearance check — CoinGecko onchain liquidity,
  price, holder and security data, cross-checked against live Solana
  RPC state (authorities **and Token-2022 mint extensions**) and a
  Jupiter route quote.
- **Isn't:** a trading bot, a token picker, or financial advice. It
  never trades, signs, or moves funds. Missing data reads *unknown*,
  and unknown never clears.

Every verdict carries: the published thresholds that fired, an
evidence table with each figure's source endpoint, estimated slippage
for the intended size, a **model size limit** (largest size keeping
*estimated* impact ≤2% against the top pool and ≤5% of 24h volume — a
model bound, not a safety guarantee), and the Jupiter quote as an
official check (route evidence, not an execution guarantee).

**CAUTION is split by kind, and the kind decides the behavior:**

| Verdict | Meaning | Autonomous consumer policy |
| --- | --- | --- |
| **ALLOW** | Every required check measured and passed at this size, incl. a fresh Jupiter quote | Proceed (after stale-quote re-fetch + audit journal write) |
| **CAUTION by size** | Order too big for the pool/route | Resize to the model limit, re-check once; proceed only on ALLOW |
| **CAUTION by risk** | Risk found: active authority, holder concentration, thin pool, extreme move | **Halt for human approval** — resizing does not clear it |
| **CAUTION by uncertainty** | Cannot verify yet: required data unmeasured (sellability, route, holders, …) | **Halt for human approval** — missing data is never assumed safe |
| **BLOCK** | Hard rule fired (honeypot, <$5K top pool, freeze on sell, …) | Cancel; no override path |

FDV/liquidity and similar signals are reported as **risk context** and
never block ALLOW by themselves. If top-pool liquidity or price is
unknown, the verdict is **BLOCK**: an agent must not move funds on data
it does not have.

Data powered by [CoinGecko](https://www.coingecko.com) · On-chain data
powered by [GeckoTerminal](https://www.geckoterminal.com) · Chain state
via Solana RPC · Route quote via Jupiter.

**No API key?** Besides the web examples above, the CLI and MCP server
replay **saved live CoinGecko snapshots** (BONK / USDC, captured
2026-12-11 10:12 WIB) through the full verdict flow — labeled
everywhere, never presented as real-time. And `consumer_agent.py`
proves the other half: a separate trading agent that obeys the verdict
by policy in code, including refusing a bypass attempt.

![Preflight verdict — live CAUTION check](docs/screenshot-1.png)
![Pre-flight checklist and runway gauge — demo fixture](docs/screenshot-2.png)

*First screenshot: a real live check (MOONCAT, buy $500 → CAUTION by
risk/uncertainty, 2026-12-11). Second: the clearly-labeled demo fixture.*

## How it works

```
consumer agent ──intent──▶ policy (code) ──MCP──▶ Preflight
                                     ├─ CoinGecko onchain API (top-pool liquidity,
                                     │   price, holders, GT Score, honeypot)
                                     ├─ Solana JSON-RPC (mint/freeze authority,
                                     │   token program, Token-2022 extensions)
                                     ├─ Jupiter quote (route, impact, age)
                                     └─ decision engine (preflight.py)
                                          → ALLOW / CAUTION(kind) / BLOCK + evidence
                                          → decisions.jsonl journal (audit trail,
                                            fail-soft with journal_status)
```

The same decision engine (`preflight.py`, mirrored in `index.html`) powers
all interfaces, so an agent, a human in a terminal, and a human in a
browser get identical verdicts for identical inputs. Verdicts carry their
data-capture timestamp: a verdict is only as fresh as its data.

## Quickstart

### 0. Consumer agent — proof the verdict changes behavior (no key)

```sh
python3 consumer_agent.py demo
```

Seven scripted cases, execution always simulated and labeled: a trade
**allowed** (full evidence incl. quote), a trade **blocked** (via the
real MCP protocol), **CAUTION-by-size resized** to the model limit and
re-checked to ALLOW, **CAUTION-by-risk halted** (active mint authority —
resizing must not clear it), **CAUTION-by-uncertainty halted** (saved
live BONK snapshot: sellability/route unverified at capture), a
**data-failure halt**, and a **bypass attempt** refused. The policy is
deterministic code in `consumer_agent.py`; the instruction text is
never consulted by the decision, and there is no override path. Failing
open is not an option.

### 1. MCP server (for other agents)

Stdlib-only Python, JSON-RPC 2.0 over stdio, classic MCP handshake
(`initialize` → `notifications/initialized` → `tools/list` → `tools/call`).

Tools:

| Tool | Arguments | Returns |
| --- | --- | --- |
| `preflight_check` | `mint`, `side` (`buy`/`sell`), `size_usd`, `demo?`, `snapshot?` | verdict, caution_kinds, evidence checks, slippage estimate, model size limit, Jupiter quote, journal_status, data_mode, data timestamp |
| `max_safe_size` | `mint`, `demo?`, `snapshot?` | model size limit (legacy tool name) + top-pool/aggregate liquidity it was derived from |
| `watchlist_status` | `demo?` | exit verdict, liquidity, model exit size limit per watched mint |

Claude Code / generic MCP client config:

```json
{
  "mcpServers": {
    "preflight": {
      "command": "python3",
      "args": ["/path/to/long-tail-preflight/mcp_server.py"],
      "env": {
        "COINGECKO_API_KEY": "your-key-here",
        "COINGECKO_PLAN": "pro"
      }
    }
  }
}
```

Smoke test without a key (labeled fixture):

```sh
sh examples/mcp-smoke.sh
```

### 2. CLI

```sh
cp .env.example .env        # fill in your CoinGecko key (never commit .env)
python3 agent.py check <mint> --side buy --size 500
python3 agent.py check --demo <mint> --side buy --size 500   # fixture, no key
python3 agent.py check --snapshot BONK --side buy --size 500 # saved live data, no key
python3 agent.py check <mint> --side buy --size 500   # Jupiter quote included in verdict
python3 agent.py check <mint> --side buy --size 500 --no-quote  # quote uncertainty, cannot ALLOW

cp watchlist.example.json watchlist.json   # add position mints
python3 agent.py watch --interval 300      # alert on exit-liquidity changes
```

Every verdict is appended to `decisions.jsonl` in the repo root
(gitignored; path resolves relative to the repo, never the caller's cwd)
with timestamp, inputs, data_mode, verdict and evidence — an audit
journal for agent operators. Journaling is fail-soft: a write failure
returns `journal_status: failed` with the verdict intact, and the
consumer policy halts execution when the audit trail cannot be written.
Set `PREFLIGHT_JOURNAL=0` to disable, `PREFLIGHT_JOURNAL_PATH` to move
it. Optional Telegram alerts via `TELEGRAM_BOT_TOKEN` /
`TELEGRAM_CHAT_ID` in `.env`.

### 3. Web demo

Open `index.html` (or serve the folder / GitHub Pages — no build step).
**No key needed to judge it:** the **Saved BONK / USDC snapshot** buttons
replay real CoinGecko responses captured 2026-12-11 10:12 WIB through the
full verdict flow, banner-labeled **SAVED LIVE DATA — not real-time**. The
**DEMO DATA** fixture is also there, labeled as illustrative. For live
checks, enter mint + side + size, pick your CoinGecko plan, paste your key
(stored only in your browser's localStorage, sent only to CoinGecko).

### Tests

```sh
python3 -m unittest discover -v   # 104 tests: engine, policy taxonomy, parsers,
                                  # Token-2022 extensions, MCP hardening,
                                  # consumer policy, snapshots, journal/watchlist,
                                  # JS/Python parity grid
```

## Configuration

See `.env.example`:

| Variable | Meaning |
| --- | --- |
| `COINGECKO_API_KEY` | Your CoinGecko API key. Never commit it. |
| `COINGECKO_PLAN` | `demo` (api.coingecko.com, `x-cg-demo-api-key`) or `pro` (pro-api.coingecko.com, `x-cg-pro-api-key`; Analyst/Lite/Pro keys) |
| `SOLANA_RPC_URL` | Default `https://api.mainnet-beta.solana.com`; use your own RPC if rate-limited |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | Optional monitor alerts |
| `PREFLIGHT_DEMO` | `1` makes the MCP server answer from the labeled fixture |
| `PREFLIGHT_JOURNAL` | `0` disables the decision journal |
| `PREFLIGHT_JOURNAL_PATH` | Override journal path (default: `decisions.jsonl` in repo root) |

## How CoinGecko API is used

CoinGecko onchain data is the core of every verdict (network `solana`):

| Endpoint | Used for | Plan |
| --- | --- | --- |
| `GET /onchain/networks/solana/tokens/{address}?include=top_pools` | market price, FDV, market cap, total reserve (liquidity), 24h volume; top pools: reserve, `pool_created_at`, 24h price change, `base_token_price_usd` | Demo + paid |
| `GET /onchain/networks/solana/tokens/{address}/info` | GT Score, holder count + top-10 distribution, mint/freeze flags, honeypot flag | Demo + paid |
| `GET /onchain/networks/solana/tokens/{address}/top_holders` | exact top-holder percentages, refining holder concentration | Analyst+ (called only when plan = `pro`; 401/403 handled gracefully) |

Auth: demo keys use header `x-cg-demo-api-key` on `api.coingecko.com`;
Analyst/Lite/Pro keys use `x-cg-pro-api-key` on `pro-api.coingecko.com`.
401/403/404/429 responses produce explicit, actionable error messages.
Data powered by [CoinGecko](https://www.coingecko.com) · On-chain data
powered by [GeckoTerminal](https://www.geckoterminal.com).

## How Solana is used

Solana JSON-RPC is the authority of record for chain state:

- **`getAccountInfo` (jsonParsed) on the mint** — `mintAuthority` and
  `freezeAuthority` (active vs renounced), supply, decimals, the **token
  program** (classic SPL Token vs Token-2022, detected from the account
  owner) and **Token-2022 mint extensions**: permanent delegate,
  transfer hook, transfer-fee config, default account state, mint close
  authority, non-transferable. Unrecognized extensions (e.g. pausable)
  are reported as uncertainty, never assumed safe. If RPC is
  unreachable, authority flags fall back to CoinGecko token info and are
  labeled as such; program/extensions stay unverified (uncertainty),
  because CoinGecko does not report them.
- The monitor mode tracks exit conditions for open positions: exit verdict,
  pool liquidity and model exit size limit over time.
- **Jupiter route quote** (public lite endpoint, no key) is an official
  verdict check in live CLI/MCP/web flows: route, price impact,
  estimated output, slippage tolerance (50 bps) and quote age (stale
  >30s = uncertainty; the consumer re-fetches before proceeding). On a
  buy, a sell-route probe provides sellability evidence when CoinGecko's
  honeypot flag is unknown — supporting evidence of a route, not proof
  a sell will execute. Quote failure/no-route is labeled uncertainty,
  never assumed safe. Snapshot mode shows the quote as
  unavailable-at-capture, honestly.

## Decision rules (methodology)

Any **hard block** blocks the trade. **CAUTION-by-size** (slippage, size
share, size/volume, quote impact) can clear by resizing to the model
limit and re-checking. **CAUTION-by-risk** and **CAUTION-by-uncertainty**
(unknown required data) halt an autonomous consumer for human approval.
**Context** signals are reported but never block ALLOW. Only
all-required-pass is ALLOW.

| Check | BLOCK | CAUTION (kind) | Source |
| --- | --- | --- | --- |
| Decision liquidity (top pool capped at aggregate) | < $5,000 or unknown | < $50,000 (risk) | CoinGecko top_pools reserve |
| Market price | unknown | — | CoinGecko token |
| Estimated price impact | > 10% | > 2% (size) | derived vs top pool |
| Trade size / decision liquidity | > 25% | > 5% (size) | derived |
| Jupiter quote impact | > 10% | > 2% (size); stale/no-route/failure = uncertainty | Jupiter lite-api |
| Pool price vs market price | > 5% deviation | > 2% (risk); unknown = uncertainty | CoinGecko token vs top pool |
| Honeypot flag | flagged | unknown + no sell route = uncertainty; unknown + sell route quoted = context | CoinGecko token info + Jupiter |
| Freeze authority | active on a **sell** | active on a buy (risk); unknown = uncertainty | Solana RPC |
| Mint authority | — | active on a **buy** (risk); active on sell = context; unknown = uncertainty | Solana RPC |
| Permanent delegate (Token-2022) | present on a **buy** | present on a sell (risk); unmeasured = uncertainty | Solana RPC extensions |
| Non-transferable (Token-2022) | present | unmeasured = uncertainty | Solana RPC extensions |
| Transfer hook (Token-2022) | — | present (risk: custom logic can reject sells); unmeasured = uncertainty | Solana RPC extensions |
| Transfer fee (Token-2022) | — | > 5% (500 bps, risk, fee shown); unmeasured = uncertainty | Solana RPC extensions |
| Default account state (Token-2022) | — | frozen by default (risk); unmeasured = uncertainty | Solana RPC extensions |
| Mint close authority (Token-2022) | — | context if present (closable only at zero supply) | Solana RPC extensions |
| Unrecognized mint extensions | — | uncertainty (restrictions unmodeled, never assumed safe) | Solana RPC extensions |
| Oldest top-pool age | < 0.05 days (~1.2h) | < 7 days (risk); unknown = uncertainty | CoinGecko pool_created_at |
| Top-10 holder share | > 80% on a **buy** | > 50% (risk); unknown = uncertainty | CoinGecko holders / top_holders |
| Trade size / 24h volume | — | > 10% (size); unknown = uncertainty | CoinGecko volume_usd.h24 |
| Price change 24h | — | \|move\| > 50% (risk); unmeasured = context | CoinGecko top pool |
| GT Score | — | < 50 (risk); unknown = uncertainty | CoinGecko token info |
| FDV / aggregate liquidity | — | context > 50x (never blocks ALLOW) | CoinGecko token |
| Pool reserve consistency | — | top pool > 150% of aggregate = uncertainty; > 10x = risk; liquidity capped at aggregate either way | CoinGecko top_pools vs total reserve |

**Why BONK snapshot is CAUTION, not ALLOW:** at capture, CoinGecko's
honeypot flag was `unknown`, no Jupiter quote was captured, and no RPC
mint data was captured (token program/extensions unverified), so
sellability/route/extensions are unverified (uncertainty → human
approval). Its
FDV multiple (125x) is context. With a fresh live Jupiter sell-route
quote and the same other checks, BONK $500 has a defensible ALLOW path —
the snapshot alone does not claim it. **Why USDC snapshot is CAUTION:**
its captured top pools report reserves ($802M-$5.9B) far above the
token's total reserve ($287M, up to 20.5x). Pools are not deleted for
inconsistency alone — decision liquidity is capped at the $287M
aggregate and the extreme inconsistency is risk evidence — but info,
holders, RPC and quote were not captured, so the verdict is CAUTION
by risk/uncertainty, never ALLOW on unverified data.

**Slippage model (approximation, labeled as such):** based on
**decision liquidity** = min(top pool reserve, aggregate total
reserve) when aggregate is known — aggregate across pools is not exit
depth at one price, so it only caps the bound, never raises it.
Quote-side reserve ≈ decision liquidity/2; constant-product impact
`size / (quote_reserve + size)`. A top pool reserving more than 150%
of the token's total reserve is kept and capped (CoinGecko's
aggregate can lag a new pool — live case: legit top pool at 172% of
aggregate) with the inconsistency reported as uncertainty evidence;
beyond 10x it is risk evidence. Price deviation and pool age use the
actual top pool by reserve.

**Model size limit:** largest size with estimated impact ≤ 2% against
decision liquidity, capped at 5% of 24h volume when known (BONK: $187K top
pool → ~$1.9K limit). The API field/tool keep the legacy name
`max_safe_size_usd` / `max_safe_size` for stability, with
`model_size_limit_usd` as the honest alias. Read it as a bound from a
model, never as "this size is safe".

## Evaluation

[`docs/evaluation.md`](docs/evaluation.md) — 28 snapshot cases (saved live
BONK/USDC, labeled fixture, labeled synthetic edge cases incl. caution
kinds and consumer policy action) with verdicts produced by the engine,
regenerated by
`python3 examples/run_evaluation.py --write`. It is explicitly **not a
backtest**: no historical data, no outcome labels, no claim of avoided
losses.

## Limitations & honesty

- Slippage is an estimate against the top pool. Concentrated-liquidity
  pools, multi-pool routing and MEV make real execution differ; the
  Jupiter quote cross-checks the model but is still not an execution
  guarantee.
- Top-pool reserve is not guaranteed exit depth at your price, and
  aggregate reserve is shown only as context.
- Token-2022 coverage is the six mint extensions listed in the policy
  table, parsed from jsonParsed RPC state. Not covered: account-level
  extensions (CPI guard, memo-required, immutable owner), confidential
  transfers, interest-bearing/scaled-UI amount semantics, and what a
  transfer-hook program actually does (presence is flagged; its logic
  is not audited). Unrecognized mint extensions surface as uncertainty
  rather than passing silently. Transfer-fee reading takes the larger
  of the older/newer configured schedules (conservative without the
  current epoch) and does not model the maximum-fee cap per transfer.
  Treat ALLOW as covering the checks listed, not every transfer
  restriction a mint could carry.
- Holder data can lag and may include LP/program accounts; concentration is
  a signal, not proof of insider control.
- A verdict is only as fresh as the last check. Re-check immediately before
  executing; the monitor exists because exit conditions deteriorate.
- ALLOW means "every required check was measured and passed at this
  size", not "safe". This is a risk tool, not financial advice.
- Demo mode uses a fixed fixture and is always labeled **DEMO DATA**. No
  fixture number is ever presented as live market data.
- Saved snapshots are real responses from 2026-12-11 10:12 WIB, labeled
  **SAVED LIVE DATA** with capture time in every verdict. They prove the
  flow without a key; they do not describe today's market.
- Thresholds are policy choices, not measured optima. Freeze authority
  shows freeze *capability*, not a frozen account; holder concentration
  can include pool/vault/custodian accounts; oldest top-pool age is not
  token age. On a sell, a BLOCK can also delay an exit — that tradeoff is
  deliberate (exit into a frozen/thin pool is its own loss), and the
  evidence table shows exactly which check fired so an operator can judge.

## Built during the hackathon

Built 11–15 Dec 2026 for the Long Tail hackathon (CoinGecko API ×
Superteam), AI Agents track. Original code; no starter/template recipe used.

## License

MIT — see `LICENSE`.
