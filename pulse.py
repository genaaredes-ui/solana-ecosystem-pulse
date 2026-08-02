#!/usr/bin/env python3
"""Generate an API-key-free Solana ecosystem pulse report.

The collector intentionally uses only Python's standard library.  Solana RPC
is the primary source; CoinGecko, DeFiLlama, and the DefiLlama stablecoin
endpoint are optional enrichments.  A failed enrichment never turns a missing
value into a made-up zero.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import time
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


DEFAULT_RPC_URL = os.environ.get("SOLANA_RPC_URL", "https://api.mainnet-beta.solana.com")
DEFAULT_TIMEOUT = float(os.environ.get("SOLANA_PULSE_TIMEOUT", "15"))
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
USER_AGENT = "solana-ecosystem-pulse/0.1 (+https://github.com/genaaredes-ui/solana-ecosystem-pulse)"

Json = dict[str, Any]
FetchJson = Callable[[str], Any]
RpcCall = Callable[[str, list[Any]], Any]


class DataFetchError(RuntimeError):
    """Raised when a public data source cannot provide valid JSON."""


def utc_now() -> str:
    """Return an ISO-8601 UTC timestamp with a stable ``Z`` suffix."""

    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def safe_float(value: Any) -> float | None:
    """Convert a value to float without turning missing data into zero."""

    try:
        if value is None or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def safe_int(value: Any) -> int | None:
    """Convert a value to int without raising on malformed upstream data."""

    try:
        if value is None or value == "":
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def fetch_json(url: str, timeout: float = DEFAULT_TIMEOUT) -> Any:
    """Fetch one public JSON URL with a bounded timeout and clear errors."""

    request = Request(url, headers={"Accept": "application/json", "User-Agent": USER_AGENT})
    try:
        with urlopen(request, timeout=timeout) as response:  # nosec B310 - URL is configured/public input
            raw = response.read()
    except (HTTPError, URLError, TimeoutError, OSError) as exc:
        raise DataFetchError(f"request failed for {url}: {exc}") from exc
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DataFetchError(f"invalid JSON from {url}") from exc


def rpc_request(rpc_url: str, method: str, params: list[Any], timeout: float = DEFAULT_TIMEOUT) -> Any:
    """Call a Solana JSON-RPC method and validate the response envelope."""

    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode("utf-8")
    request = Request(
        rpc_url,
        data=payload,
        headers={"Accept": "application/json", "Content-Type": "application/json", "User-Agent": USER_AGENT},
        method="POST",
    )
    try:
        with urlopen(request, timeout=timeout) as response:  # nosec B310 - URL is configured/public input
            raw = response.read()
    except (HTTPError, URLError, TimeoutError, OSError) as exc:
        raise DataFetchError(f"RPC request failed for {method}: {exc}") from exc
    try:
        envelope = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DataFetchError(f"RPC returned invalid JSON for {method}") from exc
    if envelope.get("error"):
        raise DataFetchError(f"RPC {method} returned an error: {envelope['error']}")
    return envelope.get("result")


def rpc_client(rpc_url: str, timeout: float = DEFAULT_TIMEOUT) -> RpcCall:
    """Create a small injectable RPC function for collection and tests."""

    return lambda method, params: rpc_request(rpc_url, method, params, timeout)


def percentile(values: Iterable[float], fraction: float) -> float | None:
    """Return a simple linear percentile, or ``None`` for empty input."""

    ordered = sorted(values)
    if not ordered:
        return None
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * fraction
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    weight = position - lower
    return ordered[lower] + (ordered[upper] - ordered[lower]) * weight


def performance_metrics(samples: list[Any]) -> Json:
    """Derive TPS and slot-time series from ``getRecentPerformanceSamples``."""

    points: list[Json] = []
    for sample in samples:
        if not isinstance(sample, dict):
            continue
        transactions = safe_float(sample.get("numTransactions"))
        period = safe_float(sample.get("samplePeriodSecs"))
        slots = safe_float(sample.get("numSlots"))
        if transactions is None or period is None or period <= 0:
            continue
        tps = transactions / period
        slot_time = period / slots if slots and slots > 0 else None
        points.append(
            {
                "slot": safe_int(sample.get("slot")),
                "tps": round(tps, 2),
                "slot_time_seconds": round(slot_time, 4) if slot_time is not None else None,
                "transactions": int(transactions),
                "sample_period_seconds": period,
            }
        )
    tps_values = [point["tps"] for point in points if point.get("tps") is not None]
    slot_times = [point["slot_time_seconds"] for point in points if point.get("slot_time_seconds") is not None]
    latest = points[-1] if points else {}
    median_tps = statistics.median(tps_values) if tps_values else None
    return {
        "latest_tps": latest.get("tps"),
        "median_tps": round(median_tps, 2) if median_tps is not None else None,
        "p95_tps": round(percentile(tps_values, 0.95), 2) if tps_values else None,
        "latest_slot_time_seconds": latest.get("slot_time_seconds"),
        "median_slot_time_seconds": round(statistics.median(slot_times), 4) if slot_times else None,
        "history": points[-120:],
        "sample_count": len(points),
    }


def validator_metrics(vote_accounts: Any) -> Json:
    """Summarize active/delinquent validators and stake concentration."""

    if not isinstance(vote_accounts, dict):
        return {"active_count": None, "delinquent_count": None, "delinquent_ratio": None, "active_stake": None}
    current = vote_accounts.get("current") if isinstance(vote_accounts.get("current"), list) else []
    delinquent = vote_accounts.get("delinquent") if isinstance(vote_accounts.get("delinquent"), list) else []
    active_stakes = [safe_int(item.get("activatedStake")) or 0 for item in current if isinstance(item, dict)]
    active_stake = sum(active_stakes) if active_stakes else None
    total_count = len(current) + len(delinquent)
    top = sorted(active_stakes, reverse=True)[:10]
    concentration = (sum(top) / active_stake) if active_stake else None
    return {
        "active_count": len(current),
        "delinquent_count": len(delinquent),
        "delinquent_ratio": round(len(delinquent) / total_count, 4) if total_count else None,
        "active_stake_lamports": active_stake,
        "top_10_active_stake_share": round(concentration, 4) if concentration is not None else None,
        "top_validators": [
            {
                "vote_pubkey": item.get("votePubkey"),
                "activated_stake_lamports": item.get("activatedStake"),
                "commission": item.get("commission"),
            }
            for item in sorted(current, key=lambda item: safe_int(item.get("activatedStake")) or 0, reverse=True)[:10]
            if isinstance(item, dict)
        ],
    }


def anomaly_flags(metrics: Json) -> list[Json]:
    """Return transparent heuristic alerts; absence of data yields no alert."""

    alerts: list[Json] = []
    tps = metrics.get("performance", {})
    latest_tps = safe_float(tps.get("latest_tps"))
    median_tps = safe_float(tps.get("median_tps"))
    if latest_tps is not None and median_tps and median_tps > 0:
        ratio = latest_tps / median_tps
        if ratio < 0.7:
            alerts.append({"severity": "warning", "metric": "tps", "message": "Latest TPS is more than 30% below the recent median."})
        elif ratio > 1.5:
            alerts.append({"severity": "info", "metric": "tps", "message": "Latest TPS is more than 50% above the recent median."})
    validators = metrics.get("validators", {})
    delinquent_ratio = safe_float(validators.get("delinquent_ratio"))
    if delinquent_ratio is not None and delinquent_ratio >= 0.05:
        alerts.append({"severity": "warning", "metric": "validators", "message": "At least 5% of reported vote accounts are delinquent."})
    slot_time = safe_float(tps.get("latest_slot_time_seconds"))
    if slot_time is not None and slot_time > 1.2:
        alerts.append({"severity": "warning", "metric": "slot_time", "message": "Latest sampled slot time is above 1.2 seconds."})
    price_change = safe_float(metrics.get("market", {}).get("sol_24h_change_pct"))
    if price_change is not None and abs(price_change) >= 10:
        direction = "up" if price_change > 0 else "down"
        alerts.append({"severity": "info", "metric": "sol_price", "message": f"SOL is {direction} {abs(price_change):.1f}% over 24 hours."})
    return alerts


def _optional(fetch: FetchJson, url: str) -> tuple[Any | None, str | None]:
    """Fetch optional enrichment and retain a human-readable failure reason."""

    try:
        return fetch(url), None
    except DataFetchError as exc:
        return None, str(exc)


def market_metrics(fetch: FetchJson) -> Json:
    """Collect optional SOL, DEX-volume, and stablecoin metrics."""

    price_url = "https://api.coingecko.com/api/v3/simple/price?" + urlencode(
        {"ids": "solana", "vs_currencies": "usd", "include_24hr_change": "true"}
    )
    price_data, price_error = _optional(fetch, price_url)
    sol = price_data.get("solana", {}) if isinstance(price_data, dict) else {}

    chains_data, chains_error = _optional(fetch, "https://api.llama.fi/v2/chains")
    solana_chain = next(
        (item for item in chains_data if isinstance(item, dict) and str(item.get("name", "")).lower() == "solana"),
        {},
    ) if isinstance(chains_data, list) else {}

    dex_data, dex_error = _optional(fetch, "https://api.llama.fi/overview/dexs/solana")
    dex_volume = None
    if isinstance(dex_data, dict):
        dex_volume = safe_float(dex_data.get("total24h"))
        if dex_volume is None:
            dex_volume = safe_float(dex_data.get("total24hVolume"))

    stable_data, stable_error = _optional(fetch, "https://stablecoins.llama.fi/stablecoinchains")
    solana_stable = next(
        (item for item in stable_data if isinstance(item, dict) and str(item.get("name", "")).lower() == "solana"),
        {},
    ) if isinstance(stable_data, list) else {}
    stable_supply = safe_float(
        solana_stable.get("totalCirculatingUSD", solana_stable.get("totalCirculating", {}).get("peggedUSD"))
        if isinstance(solana_stable, dict)
        else None
    )
    return {
        "sol_price_usd": safe_float(sol.get("usd")),
        "sol_24h_change_pct": safe_float(sol.get("usd_24h_change")),
        "solana_tvl_usd": safe_float(solana_chain.get("tvl")) if isinstance(solana_chain, dict) else None,
        "dex_volume_24h_usd": dex_volume,
        "stablecoin_supply_usd": stable_supply,
        "sources": {
            "coingecko": {"ok": price_error is None, "error": price_error},
            "defillama_chains": {"ok": chains_error is None, "error": chains_error},
            "defillama_dex": {"ok": dex_error is None, "error": dex_error},
            "defillama_stablecoins": {"ok": stable_error is None, "error": stable_error},
        },
    }


def collect_snapshot(
    rpc_url: str = DEFAULT_RPC_URL,
    *,
    rpc: RpcCall | None = None,
    fetch: FetchJson = fetch_json,
    generated_at: str | None = None,
) -> Json:
    """Collect one snapshot from RPC and optional public enrichments."""

    rpc_call_fn = rpc or rpc_client(rpc_url)
    rpc_results: dict[str, Any] = {}
    rpc_errors: dict[str, str] = {}
    rpc_queries = {
        "health": ("getHealth", []),
        "slot": ("getSlot", []),
        "epoch_info": ("getEpochInfo", []),
        "block_time": ("getBlockTime", [None]),
        "performance": ("getRecentPerformanceSamples", [120]),
        "vote_accounts": ("getVoteAccounts", []),
        "supply": ("getSupply", []),
        "usdc_supply": ("getTokenSupply", [USDC_MINT]),
    }
    for key, (method, params) in rpc_queries.items():
        try:
            if key == "block_time":
                slot = rpc_results.get("slot")
                if slot is None:
                    continue
                params = [slot]
            rpc_results[key] = rpc_call_fn(method, params)
        except (DataFetchError, KeyError, TypeError, ValueError) as exc:
            rpc_errors[key] = str(exc)

    epoch = rpc_results.get("epoch_info") if isinstance(rpc_results.get("epoch_info"), dict) else {}
    performance = performance_metrics(rpc_results.get("performance") or [])
    validators = validator_metrics(rpc_results.get("vote_accounts"))
    supply_value = rpc_results.get("supply", {}).get("value", {}) if isinstance(rpc_results.get("supply"), dict) else {}
    usdc_value = rpc_results.get("usdc_supply", {}).get("value", {}) if isinstance(rpc_results.get("usdc_supply"), dict) else {}
    market = market_metrics(fetch)
    metrics = {
        "network_health": rpc_results.get("health"),
        "slot": rpc_results.get("slot"),
        "block_time_unix": rpc_results.get("block_time"),
        "epoch": {
            "epoch": epoch.get("epoch"),
            "slot_index": epoch.get("slotIndex"),
            "slots_in_epoch": epoch.get("slotsInEpoch"),
            "absolute_slot": epoch.get("absoluteSlot"),
            "progress_pct": round((epoch.get("slotIndex", 0) / epoch.get("slotsInEpoch")) * 100, 2)
            if safe_float(epoch.get("slotsInEpoch"))
            else None,
        },
        "performance": performance,
        "validators": validators,
        "supply": {
            "total_sol": (safe_float(supply_value.get("total")) / 1_000_000_000) if supply_value.get("total") is not None else None,
            "circulating_sol": (safe_float(supply_value.get("circulating")) / 1_000_000_000)
            if supply_value.get("circulating") is not None
            else None,
            "non_circulating_sol": (safe_float(supply_value.get("nonCirculating")) / 1_000_000_000)
            if supply_value.get("nonCirculating") is not None
            else None,
            "usdc_supply": usdc_value.get("amount"),
            "usdc_decimals": usdc_value.get("decimals"),
        },
        "market": market,
        "daily_active_addresses": None,
    }
    snapshot = {
        "schema_version": 1,
        "generated_at": generated_at or utc_now(),
        "rpc_url": rpc_url,
        "metrics": metrics,
        "anomalies": anomaly_flags(metrics),
        "sources": {
            "solana_rpc": {"ok": not rpc_errors, "url": rpc_url, "errors": rpc_errors},
            **market.get("sources", {}),
        },
        "coverage_notes": [
            "Daily active addresses are intentionally not inferred from a small RPC sample; use an indexed source if that metric is required.",
            "DEX volume, TVL, SOL price, and stablecoin supply are optional enrichments and may be null when public endpoints rate-limit or fail.",
            "Validator stake concentration is calculated from the current vote-account response, not a historical time series.",
        ],
    }
    return snapshot


def demo_snapshot(generated_at: str | None = None) -> Json:
    """Return deterministic offline data for demos and smoke tests."""

    metrics: Json = {
        "network_health": "ok",
        "slot": 250000000,
        "block_time_unix": 1780000000,
        "epoch": {"epoch": 700, "slot_index": 100000, "slots_in_epoch": 432000, "absolute_slot": 250000000, "progress_pct": 23.15},
        "performance": {
            "latest_tps": 2900.0,
            "median_tps": 2750.0,
            "p95_tps": 3400.0,
            "latest_slot_time_seconds": 0.41,
            "median_slot_time_seconds": 0.4,
            "sample_count": 3,
            "history": [
                {"slot": 249999600, "tps": 2600.0, "slot_time_seconds": 0.4, "transactions": 1040, "sample_period_seconds": 0.4},
                {"slot": 249999800, "tps": 2750.0, "slot_time_seconds": 0.4, "transactions": 1100, "sample_period_seconds": 0.4},
                {"slot": 250000000, "tps": 2900.0, "slot_time_seconds": 0.41, "transactions": 1189, "sample_period_seconds": 0.41},
            ],
        },
        "validators": {"active_count": 1400, "delinquent_count": 12, "delinquent_ratio": 0.0085, "active_stake_lamports": 350000000000000000, "top_10_active_stake_share": 0.23, "top_validators": []},
        "supply": {"total_sol": 600000000, "circulating_sol": 500000000, "non_circulating_sol": 100000000, "usdc_supply": "750000000000000", "usdc_decimals": 6},
        "market": {"sol_price_usd": 165.2, "sol_24h_change_pct": 2.4, "solana_tvl_usd": 8500000000, "dex_volume_24h_usd": 1200000000, "stablecoin_supply_usd": 4500000000, "sources": {}},
        "daily_active_addresses": None,
    }
    return {"schema_version": 1, "generated_at": generated_at or utc_now(), "rpc_url": "demo://offline", "metrics": metrics, "anomalies": anomaly_flags(metrics), "sources": {"solana_rpc": {"ok": True, "url": "demo://offline", "errors": {}}}, "coverage_notes": ["Offline demo data; run pulse.py without --demo for live data."]}


def format_number(value: Any, suffix: str = "") -> str:
    """Format nullable numbers for human-readable output."""

    number = safe_float(value)
    if number is None:
        return "n/a"
    if abs(number) >= 1_000_000_000:
        return f"{number / 1_000_000_000:.2f}B{suffix}"
    if abs(number) >= 1_000_000:
        return f"{number / 1_000_000:.2f}M{suffix}"
    if abs(number) >= 1_000:
        return f"{number / 1_000:.2f}K{suffix}"
    return f"{number:,.2f}{suffix}"


def render_markdown(snapshot: Json) -> str:
    """Render the snapshot as an auditable Markdown report."""

    m = snapshot["metrics"]
    p = m["performance"]
    v = m["validators"]
    market = m["market"]
    alerts = snapshot.get("anomalies", [])
    alert_lines = "\n".join(f"- **{a['severity'].upper()}** `{a['metric']}` — {a['message']}" for a in alerts) or "- No heuristic alerts in this snapshot."
    return f"""# Solana Ecosystem Pulse

Generated: `{snapshot['generated_at']}`  
RPC: `{snapshot['rpc_url']}`

This report is generated by a standard-library Python collector. Missing upstream data is shown as `n/a`; it is never silently converted to zero.

## Executive snapshot

| Metric | Value |
|---|---:|
| Network health | `{m.get('network_health') or 'n/a'}` |
| Slot / block height | {m.get('slot') or 'n/a'} |
| Epoch progress | {format_number(m.get('epoch', {}).get('progress_pct'), '%')} |
| Latest TPS | {format_number(p.get('latest_tps'))} |
| Recent median TPS | {format_number(p.get('median_tps'))} |
| Latest slot time | {format_number(p.get('latest_slot_time_seconds'), ' s')} |
| Active validators | {m.get('validators', {}).get('active_count') or 'n/a'} |
| Delinquent validators | {m.get('validators', {}).get('delinquent_count') or 'n/a'} |
| Delinquent ratio | {format_number(v.get('delinquent_ratio'), '%')} |
| SOL price | {format_number(market.get('sol_price_usd'), ' USD')} |
| SOL 24h move | {format_number(market.get('sol_24h_change_pct'), '%')} |
| Solana TVL | {format_number(market.get('solana_tvl_usd'), ' USD')} |
| DEX volume (24h) | {format_number(market.get('dex_volume_24h_usd'), ' USD')} |
| Stablecoin supply | {format_number(market.get('stablecoin_supply_usd'), ' USD')} |

## Anomaly detection

{alert_lines}

Heuristics compare the latest performance sample with its recent median, flag delinquency above 5%, slot times above 1.2 seconds, and SOL moves of at least 10% in 24 hours.

## Validator and supply details

- Active stake: `{format_number(v.get('active_stake_lamports'))}` lamports
- Top-10 active stake share: `{format_number(v.get('top_10_active_stake_share'), '%')}`
- Total supply: `{format_number(m.get('supply', {}).get('total_sol'))}` SOL
- Circulating supply: `{format_number(m.get('supply', {}).get('circulating_sol'))}` SOL
- USDC supply on Solana: `{m.get('supply', {}).get('usdc_supply') or 'n/a'}` base units

## Data coverage and caveats

{chr(10).join(f'- {note}' for note in snapshot.get('coverage_notes', []))}

## Reproduce

```bash
python pulse.py --out-dir out
python pulse.py --demo --out-dir out/demo
python -m unittest discover -s tests -v
```

The output directory contains `report.json`, `report.md`, and `index.html`. Use `--watch --interval-seconds 300` for periodic refresh.
"""


def render_html(snapshot: Json) -> str:
    """Render a self-contained dark dashboard with an inline TPS chart."""

    data = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Solana Ecosystem Pulse</title>
<style>
:root {{ color-scheme: dark; --bg:#080b13; --panel:#111827; --panel2:#182235; --text:#edf2f7; --muted:#96a3b8; --accent:#62d8ff; --good:#60e6a7; --warn:#ffca72; --bad:#ff7d91; }}
* {{ box-sizing:border-box; }} body {{ margin:0; background:radial-gradient(circle at top,#17233b 0,#080b13 42rem); color:var(--text); font:15px/1.5 system-ui,-apple-system,Segoe UI,sans-serif; }}
main {{ max-width:1200px; margin:auto; padding:32px 20px 60px; }} h1 {{ font-size:clamp(2rem,4vw,4rem); line-height:1; margin:0 0 10px; letter-spacing:-.05em; }} h2 {{ margin:0 0 14px; }} p,.muted {{ color:var(--muted); }} .meta {{ color:var(--muted); font-family:ui-monospace,monospace; font-size:.8rem; }}
.grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(180px,1fr)); gap:12px; margin:24px 0; }} .card,.panel {{ background:linear-gradient(145deg,var(--panel2),var(--panel)); border:1px solid #26354d; border-radius:16px; padding:17px; box-shadow:0 12px 30px #0003; }} .label {{ color:var(--muted); font-size:.78rem; text-transform:uppercase; letter-spacing:.08em; }} .value {{ font-size:1.65rem; font-weight:700; margin-top:5px; }}
.layout {{ display:grid; grid-template-columns:1.5fr 1fr; gap:14px; }} @media(max-width:800px){{.layout{{grid-template-columns:1fr;}}}} .bar-chart {{ height:210px; display:flex; align-items:end; gap:3px; padding-top:20px; }} .bar {{ flex:1; min-width:2px; background:linear-gradient(180deg,var(--accent),#4163ff); border-radius:4px 4px 0 0; opacity:.86; }} .bar:hover {{ opacity:1; }} table {{ width:100%; border-collapse:collapse; }} th,td {{ text-align:left; padding:8px 5px; border-bottom:1px solid #26354d; font-size:.86rem; }} th {{ color:var(--muted); font-weight:500; }} .alert {{ border-left:3px solid var(--warn); padding:9px 12px; background:#3b2b1833; margin:8px 0; }} .alert.info {{ border-color:var(--accent); }} .status {{ color:var(--good); }} .status.down {{ color:var(--bad); }} footer {{ color:var(--muted); margin-top:24px; font-size:.8rem; }}
</style></head><body><main>
<div class="meta">SOLANA ECOSYSTEM PULSE / API-KEY-FREE OBSERVATORY</div><h1>Network, capital, and validator health.</h1>
<p>One reproducible snapshot from Solana RPC with optional public market enrichments. Generated <span id="generated"></span>.</p>
<section class="grid" id="cards"></section>
<div class="layout"><section class="panel"><h2>Recent throughput</h2><div class="bar-chart" id="chart" aria-label="Recent TPS chart"></div><div class="muted" id="chart-caption"></div></section>
<section class="panel"><h2>Alerts</h2><div id="alerts"></div></section></div>
<section class="panel" style="margin-top:14px"><h2>Validators and supply</h2><div id="details"></div></section>
<footer>Missing data is rendered as n/a. Daily active addresses are not inferred from a small RPC sample. Re-run <code>python pulse.py</code> to refresh.</footer>
<script>const snapshot={data};
const m=snapshot.metrics,p=m.performance||{{}},v=m.validators||{{}},market=m.market||{{}};
const fmt=(x,s='')=>x===null||x===undefined||Number.isNaN(Number(x))?'n/a':(Number(x).toLocaleString(undefined,{{maximumFractionDigits:2}})+s);
document.getElementById('generated').textContent=snapshot.generated_at;
const cards=[['Health',m.network_health||'n/a'],['Latest TPS',fmt(p.latest_tps)],['Median TPS',fmt(p.median_tps)],['SOL price',fmt(market.sol_price_usd,' USD')],['24h SOL move',fmt(market.sol_24h_change_pct,'%')],['Delinquent validators',fmt(v.delinquent_count)]];
document.getElementById('cards').innerHTML=cards.map(([l,x])=>`<div class="card"><div class="label">${{l}}</div><div class="value">${{x}}</div></div>`).join('');
const history=p.history||[], max=Math.max(...history.map(x=>Number(x.tps)||0),1);
document.getElementById('chart').innerHTML=history.map(x=>`<div class="bar" title="Slot ${{x.slot||'n/a'}} — ${{fmt(x.tps)}} TPS" style="height:${{Math.max(3,(Number(x.tps)||0)/max*100)}}%"></div>`).join('');
document.getElementById('chart-caption').textContent=`${{history.length}} samples · latest ${{fmt(p.latest_tps)}} TPS · median ${{fmt(p.median_tps)}} TPS`;
const alerts=snapshot.anomalies||[]; document.getElementById('alerts').innerHTML=alerts.length?alerts.map(a=>`<div class="alert ${{a.severity==='info'?'info':''}}"><strong>${{a.severity.toUpperCase()}}</strong> · ${{a.metric}}<br>${{a.message}}</div>`).join(''):'<p class="status">No heuristic alerts in this snapshot.</p>';
document.getElementById('details').innerHTML=`<table><tr><th>Metric</th><th>Value</th></tr><tr><td>Epoch progress</td><td>${{fmt(m.epoch?.progress_pct,'%')}}</td></tr><tr><td>Slot time</td><td>${{fmt(p.latest_slot_time_seconds,' s')}}</td></tr><tr><td>Active validators</td><td>${{fmt(v.active_count)}}</td></tr><tr><td>Delinquent ratio</td><td>${{fmt(v.delinquent_ratio,'%')}}</td></tr><tr><td>Top-10 active stake share</td><td>${{fmt(v.top_10_active_stake_share,'%')}}</td></tr><tr><td>Solana TVL</td><td>${{fmt(market.solana_tvl_usd,' USD')}}</td></tr><tr><td>DEX volume 24h</td><td>${{fmt(market.dex_volume_24h_usd,' USD')}}</td></tr><tr><td>Stablecoin supply</td><td>${{fmt(market.stablecoin_supply_usd,' USD')}}</td></tr></table>`;
</script></main></body></html>"""


def write_reports(snapshot: Json, output_dir: Path) -> None:
    """Write JSON, Markdown, and HTML artifacts atomically enough for polling readers."""

    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "report.json").write_text(json.dumps(snapshot, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (output_dir / "report.md").write_text(render_markdown(snapshot), encoding="utf-8")
    (output_dir / "index.html").write_text(render_html(snapshot), encoding="utf-8")


def parse_args() -> argparse.Namespace:
    """Parse the CLI arguments."""

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", default="out", help="directory for report.json, report.md, and index.html")
    parser.add_argument("--rpc-url", default=DEFAULT_RPC_URL, help="Solana JSON-RPC endpoint")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="HTTP timeout in seconds")
    parser.add_argument("--demo", action="store_true", help="generate deterministic offline demo data")
    parser.add_argument("--watch", action="store_true", help="refresh repeatedly")
    parser.add_argument("--interval-seconds", type=int, default=300, help="refresh interval used with --watch")
    return parser.parse_args()


def main() -> int:
    """Run one collection or a periodic collection loop."""

    args = parse_args()
    if args.interval_seconds < 1:
        raise SystemExit("--interval-seconds must be at least 1")
    fetch = lambda url: fetch_json(url, args.timeout)
    rpc = rpc_client(args.rpc_url, args.timeout)
    while True:
        try:
            snapshot = demo_snapshot() if args.demo else collect_snapshot(args.rpc_url, rpc=rpc, fetch=fetch)
            write_reports(snapshot, Path(args.out_dir))
            print(f"Wrote {args.out_dir}/report.json, report.md, and index.html at {snapshot['generated_at']}")
        except DataFetchError as exc:
            print(f"collection failed: {exc}")
            return 1
        if not args.watch:
            return 0
        time.sleep(args.interval_seconds)


if __name__ == "__main__":
    raise SystemExit(main())

