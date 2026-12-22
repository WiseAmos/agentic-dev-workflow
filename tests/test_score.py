import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bench"))
from score import aggregate, publish_gate  # noqa: E402


def run(system, **kw):
    base = {"system": system, "completed": True, "hidden_tests_passed": 10,
            "hidden_tests_total": 10, "regressions": 0, "lint_type_errors": 0,
            "visual_defects": 0, "human_minutes": 10, "wall_minutes": 20,
            "cost_usd": 1.0, "diff_lines": 100}
    base.update(kw)
    return base


class TestScore(unittest.TestCase):
    def test_failed_runs_count(self):
        agg = aggregate([run("ours"), run("ours", completed=False,
                                          hidden_tests_passed=0)])
        self.assertEqual(agg["ours"]["completion_rate"], 0.5)
        self.assertEqual(agg["ours"]["hidden_test_pass_rate"], 0.5)

    def test_gate_blocks_small_sample(self):
        agg = aggregate([run("ours"), run("base", hidden_tests_passed=5)])
        verdict = publish_gate(agg, "ours")
        self.assertFalse(verdict["publish"])

    def test_gate_blocks_worse_visual_defects(self):
        runs = [run("ours", visual_defects=2) for _ in range(20)]
        runs += [run("base", hidden_tests_passed=5) for _ in range(20)]
        verdict = publish_gate(aggregate(runs), "ours")
        self.assertFalse(verdict["publish"])
        self.assertTrue(any("visual" in r for r in verdict["reasons"]))

    def test_gate_blocks_critical_security_and_worse_dsa(self):
        runs = [run("ours", security_critical=1) for _ in range(20)]
        runs += [run("base", hidden_tests_passed=5) for _ in range(20)]
        verdict = publish_gate(aggregate(runs), "ours")
        self.assertFalse(verdict["publish"])
        self.assertTrue(any("critical security" in r for r in verdict["reasons"]))
        runs = [run("ours", dsa_defects=2, attack_passed=8, attack_total=10,
                    load_p95_ms=300) for _ in range(20)]
        runs += [run("base", hidden_tests_passed=5) for _ in range(20)]
        agg = aggregate(runs)
        self.assertEqual(agg["ours"]["attack_pass_rate"], 0.8)
        self.assertEqual(agg["ours"]["load_p95_ms_mean"], 300)
        self.assertFalse(publish_gate(agg, "ours")["publish"])

    def test_gate_passes_when_better_and_enough_runs(self):
        runs = [run("ours") for _ in range(20)]
        runs += [run("base", hidden_tests_passed=5, regressions=1)
                 for _ in range(20)]
        self.assertTrue(publish_gate(aggregate(runs), "ours")["publish"])


if __name__ == "__main__":
    unittest.main()
