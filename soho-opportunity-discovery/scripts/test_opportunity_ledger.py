from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import opportunity_ledger as ol  # noqa: E402


class TestOpportunityLedger(unittest.TestCase):
    def test_init_merge_status_export(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            ledger = td / "exploration-ledger.json"
            self.assertEqual(ol.main(["init", "--ledger", str(ledger), "--owner", "Test SOHO"]), 0)
            data = json.loads(ledger.read_text(encoding="utf-8"))
            self.assertEqual(len(data["sectors"]), 16)

            md = td / "shard.md"
            md.write_text(
                "# Shard\n```json\n"
                + json.dumps(
                    [
                        {
                            "sector_id": "S15",
                            "sku_id": "S15-CH1",
                            "name": "洗地机PU胶条保养包",
                            "tier": "S",
                            "real_trial_cost_rmb": 2530,
                            "est_net_profit_rmb": 33505,
                        },
                        {
                            "sector_id": "S15",
                            "sku_id": "S15-CH1",
                            "name": "洗地机PU胶条保养包",
                            "tier": "S",
                            "real_trial_cost_rmb": 2530,
                            "est_net_profit_rmb": 34000,
                        },
                    ],
                    ensure_ascii=False,
                )
                + "\n```\n",
                encoding="utf-8",
            )
            self.assertEqual(
                ol.main(["merge", "--ledger", str(ledger), "--input", str(md), "--sector-status", "v2_audited"]),
                0,
            )
            updated = json.loads(ledger.read_text(encoding="utf-8"))
            s15 = [s for s in updated["sectors"] if s["sector_id"] == "S15"][0]
            self.assertEqual(len(s15["opportunities"]), 1)
            self.assertEqual(s15["opportunities"][0]["est_net_profit_rmb"], 34000)

            csv_out = td / "out.csv"
            self.assertEqual(ol.main(["export-csv", "--ledger", str(ledger), "--out", str(csv_out), "--tiers", "S"]), 0)
            self.assertIn("S15-CH1", csv_out.read_text(encoding="utf-8-sig"))

    def test_audit_drift_catches_violations_and_ignores_redlines(self) -> None:
        bad = (
            "- 可走 DTC 官网公开卖\n"
            "- Instagram 搜 tattoo studio 发 20 条 DM\n"
            "- We're looking for a supplier for widgets\n"
            "- Happy to send you a sample to test. No commitment.\n"
        )
        findings = ol.audit_markdown_text(bad, "bad.md")
        rules = {f["rule"] for f in findings}
        self.assertIn("self_retail_platform", rules)
        self.assertIn("cold_ig_dm", rules)
        self.assertIn("reversed_supplier_role", rules)
        self.assertIn("free_sample_violation", rules)

        clean = (
            "- 严禁冷发 IG DM，0 新号冷发 IG DM\n"
            "- 绝不自己开 Amazon 店铺，0 处自营零售\n"
            "- 0 主动承诺免费寄样，样品按成本收费\n"
        )
        self.assertEqual(ol.audit_markdown_text(clean, "clean.md"), [])


if __name__ == "__main__":
    unittest.main()
