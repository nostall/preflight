# Preflight — a pre-trade safety agent for autonomous Solana trading agents

Autonomous trading agents move funds on long-tail Solana tokens with no safety
layer. They read a signal, size a position, and swap — into pools with $3K of
liquidity, active mint authorities, and prices 8% away from market. Rug
checkers exist for humans; **Preflight is infrastructure other agents call
before moving funds.**

Give Preflight a mint, a side, and an intended trade size. It cross-checks
CoinGecko onchain liquidity, price, holder and security data against live
Solana RPC state and returns:

- **ALLOW / CAUTION / BLOCK** — with explicit, published thresholds
- **Evidence table** — every figure labeled with its source endpoint
- **Estimated slippage** for the intended size, from pool depth
- **Maximum safe trade size** — the largest size that keeps estimated
  impact ≤2% (and ≤5% of 24h volume)

Missing data is reported as `unknown`, never assumed safe. If liquidity or
price is unknown, the verdict is **BLOCK**: an agent must not move funds on
data it does not have. Preflight never trades, signs, or moves funds.

![Preflight verdict — demo fixture](docs/screenshot-1.png)
![Evidence table](docs/screenshot-2.png)

*Screenshots show the clearly-labeled demo fixture, not a live token.*

## How it works

```
trading agent ──MCP / CLI / web──▶ Preflight
                                     ├─ CoinGecko onchain API (liquidity, price,
                                     │   pools, holders, GT Score, honeypot)
                                     ├─ Solana JSON-RPC (mint/freeze authority,
                                     │   supply, decimals)
                                     └─ decision engine (preflight.py)
                                          → ALLOW / CAUTION / BLOCK + evidence
                                          → decisions.jsonl journal (audit trail)
```

The same decision engine (`preflight.py`, mirrored in `index.html`) powers
all three interfaces, so an agent, a human in a terminal, and a human in a
browser get identical verdicts for identical inputs.

## Quickstart

### 1. MCP server (for other agents)

Stdlib-only Python, JSON-RPC 2.0 over stdio, classic MCP handshake
(`initialize` → `notifications/initialized` → `tools/list` → `tools/call`).

Tools:

| Tool | Arguments | Returns |
| --- | --- | --- |
| `preflight_check` | `mint`, `side` (`buy`/`sell`), `size_usd`, `demo?` | verdict, evidence checks, slippage estimate, max safe size, reasons, unknowns |
| `max_safe_size` | `mint`, `demo?` | max safe size + the liquidity/volume it was derived from |
| `watchlist_status` | `demo?` | exit verdict, liquidity, max safe exit per watched mint |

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
python3 agent.py check --demo <mint> --side buy --size 500   # no key needed

cp watchlist.example.json watchlist.json   # add position mints
python3 agent.py watch --interval 300      # alert on exit-liquidity changes
```

Every verdict is appended to `decisions.jsonl` (gitignored) with timestamp,
inputs, verdict and evidence — an audit journal for agent operators. Set
`PREFLIGHT_JOURNAL=0` to disable. Optional Telegram alerts via
`TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` in `.env`.

### 3. Web demo

Open `index.html` (or serve the folder / GitHub Pages — no build step).
Enter mint + side + size, pick your CoinGecko plan, paste your key (stored
only in your browser's localStorage, sent only to CoinGecko). No key? The
**DEMO DATA** fixture button shows the full flow, clearly labeled.

### Tests

```sh
python3 -m unittest test_preflight -v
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
Data by [CoinGecko](https://www.coingecko.com/en/api).

## How Solana is used

Solana JSON-RPC is the authority of record for chain state:

- **`getAccountInfo` (jsonParsed) on the mint** — `mintAuthority` and
  `freezeAuthority` (active vs renounced), supply, decimals. If RPC is
  unreachable, authority flags fall back to CoinGecko token info and are
  labeled as such in the evidence table.
- The monitor mode tracks exit conditions for open positions: exit verdict,
  pool liquidity and maximum safe exit size over time.

## Decision rules (methodology)

Any **BLOCK** check blocks the trade. Any **CAUTION** or **unknown** check
makes the verdict CAUTION. Only all-pass is ALLOW.

| Check | BLOCK | CAUTION | Source |
| --- | --- | --- | --- |
| Pool liquidity | < $5,000 or unknown | < $50,000 | CoinGecko top_pools reserve |
| Market price | unknown | — | CoinGecko token |
| Estimated price impact | > 10% | > 2% | derived (see below) |
| Trade size / liquidity | > 25% | > 5% | derived |
| Pool price vs market price | > 5% deviation | > 2% | CoinGecko token vs top pool |
| Honeypot flag | flagged | — | CoinGecko token info |
| Freeze authority | active on a **sell** | active on a buy | Solana RPC |
| Mint authority | — | active | Solana RPC |
| Oldest top-pool age | < 0.05 days (~1.2h) | < 7 days | CoinGecko pool_created_at |
| Top-10 holder share | > 80% on a **buy** | > 50% | CoinGecko holders / top_holders |
| FDV / liquidity | — | > 50x | CoinGecko token |
| Trade size / 24h volume | — | > 10% | CoinGecko volume_usd.h24 |
| Price change 24h | — | \|move\| > 50% | CoinGecko top pool |
| GT Score | — | < 50 | CoinGecko token info |

**Slippage model (approximation, labeled as such):** CoinGecko reports total
pool reserve in USD (both sides). We approximate the quote-side reserve as
liquidity/2 and apply constant-product price impact:
`impact = size / (quote_reserve + size)`.

**Maximum safe size:** largest size with estimated impact ≤ 2%, additionally
capped at 5% of 24h volume when volume is known.

## Limitations & honesty

- Slippage is an estimate. Concentrated-liquidity pools, multi-pool routing
  and MEV make real execution differ; Preflight is a guardrail, not a quote.
- Liquidity is total reserve across top pools, not guaranteed exit depth at
  your price.
- Holder data can lag and may include LP/program accounts; concentration is
  a signal, not proof of insider control.
- A verdict is only as fresh as the last check. Re-check immediately before
  executing; the monitor exists because exit conditions deteriorate.
- ALLOW means "no measured check failed", not "safe". This is a risk tool,
  not financial advice.
- Demo mode uses a fixed fixture and is always labeled **DEMO DATA**. No
  fixture number is ever presented as live market data.

## Built during the hackathon

Built 11–15 Dec 2026 for the Long Tail hackathon (CoinGecko API ×
Superteam), AI Agents track. Original code; no starter/template recipe used.

## License

MIT — see `LICENSE`.
