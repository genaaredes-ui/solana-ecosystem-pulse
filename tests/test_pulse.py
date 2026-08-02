import json
import tempfile
import unittest
from pathlib import Path

from pulse import (
    anomaly_flags,
    collect_snapshot,
    demo_snapshot,
    performance_metrics,
    render_html,
    render_markdown,
    write_reports,
)


class PulseTests(unittest.TestCase):
    def test_performance_metrics_derives_tps_and_slot_time(self):
        result = performance_metrics(
            [
                {"slot": 1, "numTransactions": 100, "numSlots": 50, "samplePeriodSecs": 10},
                {"slot": 2, "numTransactions": 200, "numSlots": 100, "samplePeriodSecs": 10},
            ]
        )
        self.assertEqual(result["latest_tps"], 20.0)
        self.assertEqual(result["latest_slot_time_seconds"], 0.1)
        self.assertEqual(result["median_tps"], 15.0)

    def test_anomaly_flags_tps_and_delinquency(self):
        metrics = {
            "performance": {"latest_tps": 50, "median_tps": 100, "latest_slot_time_seconds": 1.4},
            "validators": {"delinquent_ratio": 0.08},
            "market": {"sol_24h_change_pct": 2},
        }
        alerts = anomaly_flags(metrics)
        self.assertEqual({item["metric"] for item in alerts}, {"tps", "validators", "slot_time"})

    def test_collect_snapshot_uses_rpc_and_optional_sources_without_network(self):
        rpc_results = {
            "getHealth": "ok",
            "getSlot": 123,
            "getEpochInfo": {"epoch": 4, "slotIndex": 25, "slotsInEpoch": 100, "absoluteSlot": 123},
            "getBlockTime": 1700000000,
            "getRecentPerformanceSamples": [{"slot": 123, "numTransactions": 1000, "numSlots": 100, "samplePeriodSecs": 10}],
            "getVoteAccounts": {"current": [{"votePubkey": "A", "activatedStake": 900, "commission": 5}], "delinquent": []},
            "getSupply": {"value": {"total": 2000000000, "circulating": 1500000000, "nonCirculating": 500000000}},
            "getTokenSupply": {"value": {"amount": "1000000", "decimals": 6}},
        }

        def fake_rpc(method, params):
            return rpc_results[method]

        def fake_fetch(url):
            if "coingecko" in url:
                return {"solana": {"usd": 100, "usd_24h_change": 1.5}}
            if url.endswith("/v2/chains"):
                return [{"name": "Solana", "tvl": 42}]
            if "overview/dexs" in url:
                return {"total24h": 7}
            if "stablecoinchains" in url:
                return [{"name": "Solana", "totalCirculatingUSD": 9}]
            raise AssertionError(url)

        snapshot = collect_snapshot("https://rpc.example", rpc=fake_rpc, fetch=fake_fetch, generated_at="2026-01-01T00:00:00Z")
        self.assertEqual(snapshot["metrics"]["slot"], 123)
        self.assertEqual(snapshot["metrics"]["epoch"]["progress_pct"], 25.0)
        self.assertEqual(snapshot["metrics"]["market"]["sol_price_usd"], 100.0)
        self.assertEqual(snapshot["metrics"]["validators"]["active_count"], 1)
        self.assertIsNone(snapshot["metrics"]["daily_active_addresses"])

    def test_reports_are_reproducible_artifacts(self):
        snapshot = demo_snapshot(generated_at="2026-01-01T00:00:00Z")
        self.assertIn("Solana Ecosystem Pulse", render_markdown(snapshot))
        self.assertIn("<title>Solana Ecosystem Pulse</title>", render_html(snapshot))
        with tempfile.TemporaryDirectory() as temp:
            write_reports(snapshot, Path(temp))
            self.assertEqual(set(path.name for path in Path(temp).iterdir()), {"report.json", "report.md", "index.html"})
            parsed = json.loads((Path(temp) / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(parsed["generated_at"], "2026-01-01T00:00:00Z")


if __name__ == "__main__":
    unittest.main()

