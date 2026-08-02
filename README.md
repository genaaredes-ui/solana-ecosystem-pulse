# Solana Ecosystem Pulse

An API-key-free, reproducible observatory for Solana network health, validator status, capital metrics, and recent ecosystem activity.

The collector uses only Python's standard library. It calls Solana JSON-RPC directly and optionally enriches the snapshot with public CoinGecko, DeFiLlama, and stablecoin-chain endpoints. If an enrichment is unavailable, the report says `n/a` and records the source error instead of inventing a zero.

## What it produces

Every run writes three artifacts to `out/`:

- `report.json` — machine-readable snapshot with source health, metrics, history, and anomaly flags.
- `report.md` — human-readable report with caveats and reproduction instructions.
- `index.html` — self-contained dark dashboard with KPI cards, a recent-TPS chart, alerts, and validator/capital details. It has no CDN or frontend dependency.

The dashboard covers:

- network health, current slot, epoch progress, recent TPS, and sampled slot time;
- active and delinquent vote accounts, delinquency ratio, active stake, and top-10 stake share;
- total/circulating SOL supply and USDC supply on Solana;
- SOL price and 24-hour move, Solana TVL, DEX volume, and stablecoin supply when public enrichment endpoints respond;
- transparent anomaly heuristics for TPS deviations, slow slots, validator delinquency, and large SOL moves.

Daily active addresses are deliberately not guessed from a tiny RPC sample. A production deployment can add an indexed source without changing the report schema.

## Quick start

Requires Python 3.10+ and no package installation.

```bash
python pulse.py --out-dir out
```

Open `out/index.html` locally, or serve the folder with any static HTTP server. To refresh every five minutes:

```bash
python pulse.py --watch --interval-seconds 300 --out-dir out
```

Generate deterministic offline artifacts for a demo or CI smoke test:

```bash
python pulse.py --demo --out-dir out/demo
```

Use a private or regional RPC without changing code:

```bash
SOLANA_RPC_URL=https://your-rpc.example python pulse.py
```

On PowerShell:

```powershell
$env:SOLANA_RPC_URL = "https://your-rpc.example"
python pulse.py
```

## Data sources and automation

The primary source is a configurable Solana JSON-RPC endpoint. The collector uses `getHealth`, `getSlot`, `getEpochInfo`, `getBlockTime`, `getRecentPerformanceSamples`, `getVoteAccounts`, `getSupply`, and `getTokenSupply` for the canonical Solana metrics.

Optional enrichments are public, keyless HTTP endpoints:

- CoinGecko for SOL/USD and 24-hour price movement;
- DeFiLlama chains for Solana TVL;
- DeFiLlama DEX overview for 24-hour DEX volume;
- DefiLlama stablecoin chains for Solana stablecoin supply.

The `--watch` loop is intentionally simple and observable: each cycle writes all three artifacts and reports its timestamp. It is easy to run from cron, GitHub Actions, a container, or a small VPS. A failed optional source is isolated; a failed RPC query is recorded by field and never fabricated as successful data.

## Anomaly model

Alerts are deliberately explainable rather than a black-box score:

- `warning` when latest TPS is below 70% of the recent median;
- `info` when latest TPS is above 150% of the recent median;
- `warning` when at least 5% of reported vote accounts are delinquent;
- `warning` when latest sampled slot time is above 1.2 seconds;
- `info` when SOL's 24-hour move is at least 10% in either direction.

The report distinguishes `null`/`n/a` from a real zero. This matters for monitoring: an unavailable endpoint should trigger investigation, not be mistaken for a healthy zero-value metric.

## Tests

Tests use mocked RPC and HTTP responses; they never contact the network:

```bash
python -m unittest discover -s tests -v
python -m py_compile pulse.py tests/test_pulse.py
```

## Design notes

- The output is a snapshot, not a claim that a public endpoint is authoritative forever. Every report carries a timestamp and source status.
- Stake concentration is computed from the current vote-account response and should be read as a current snapshot, not a historical trend.
- `getRecentPerformanceSamples` provides a network-wide sample, so TPS is labeled as sampled TPS rather than a theoretical maximum.
- No wallets, keys, signing, trading, or funds are needed to run the collector.

