import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bench"))

import evaluate  # noqa: E402
from score import aggregate  # noqa: E402

# Minimal correct solution for dsa-01, written to a temp dir by the test
# (the benchmark runner only ever shows an agent brief + starter).
MINI_TOPK = '''
import heapq
from collections import Counter


def dedup_preserve_order(items, key=None):
    seen, seen_slow, out = set(), [], []
    for item in items:
        marker = key(item) if key is not None else item
        try:
            if marker in seen:
                continue
            seen.add(marker)
        except TypeError:
            if any(marker == old for old in seen_slow):
                continue
            seen_slow.append(marker)
        out.append(item)
    return out


def top_k_frequent(items, k):
    if k <= 0:
        return []
    counts = Counter(items)
    first = {}
    for index, item in enumerate(items):
        first.setdefault(item, index)
    return heapq.nlargest(k, counts.items(),
                          key=lambda pair: (pair[1], -first[pair[0]]))


def first_unique(items):
    counts = {}
    for item in items:
        counts[item] = counts.get(item, 0) + 1
    singles = [item for item in items if counts[item] == 1]
    return singles[0] if singles else None
'''


def write_target(tmp, filename, text):
    target = Path(tmp) / "target"
    target.mkdir()
    (target / filename).write_text(text)
    return target


class TestManifest(unittest.TestCase):
    def test_eight_tasks_with_files(self):
        manifest = evaluate.load_manifest()
        self.assertEqual(len(manifest["tasks"]), 8)
        base = Path(manifest["_dir"])
        for task in manifest["tasks"]:
            for key in ("brief", "starter", "hidden"):
                self.assertTrue((base / task[key]).exists(),
                                f"{task['id']} {key}")
            self.assertIn("model_calls", task["budgets"])
            self.assertIn("wall_minutes", task["budgets"])


class TestEvaluateTask(unittest.TestCase):
    def test_correct_mini_solution_passes_hidden(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = write_target(tmp, "topk.py", MINI_TOPK)
            record = evaluate.evaluate_task(
                "dsa-01", target, system="mini",
                meta={"model_calls": 7, "wall_minutes": 3,
                      "human_minutes": 1})
            self.assertTrue(record["completed"], record)
            self.assertEqual(record["hidden_tests_passed"],
                             record["hidden_tests_total"])
            self.assertGreater(record["hidden_tests_total"], 0)
            self.assertGreater(record["diff_lines"], 0)
            self.assertEqual(record["model_calls"], 7)
            self.assertEqual(record["wall_minutes"], 3)
            self.assertEqual(record["regressions"], 0)

    def test_record_shape_score_compatible(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = write_target(tmp, "topk.py", MINI_TOPK)
            record = evaluate.evaluate_task("dsa-01", target, system="mini")
            for key in ("system", "task_id", "task_class", "completed",
                        "hidden_tests_passed", "hidden_tests_total",
                        "regressions", "security_critical", "security_high",
                        "dsa_defects", "diff_lines", "model_calls",
                        "wall_minutes", "human_minutes", "cost_usd"):
                self.assertIn(key, record)
            agg = aggregate([record])
            self.assertEqual(agg["mini"]["completion_rate"], 1.0)
            self.assertEqual(agg["mini"]["hidden_test_pass_rate"], 1.0)

    def test_starter_fails_hidden(self):
        manifest = evaluate.load_manifest()
        task = evaluate.find_task(manifest, "dsa-01")
        starter = Path(manifest["_dir"]) / task["starter"]
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            shutil.copytree(starter, target)
            record = evaluate.evaluate_task("dsa-01", target, system="starter")
            self.assertFalse(record["completed"])
            self.assertLess(record["hidden_tests_passed"],
                            record["hidden_tests_total"])
            self.assertEqual(record["diff_lines"], 0)

    def test_gates_integration_counts_security(self):
        dangerous = "def run(x):\n    return " + "ev" + "al(x)\n"
        with tempfile.TemporaryDirectory() as tmp:
            target = write_target(tmp, "topk.py", MINI_TOPK + dangerous)
            record = evaluate.evaluate_task("dsa-01", target, system="mini")
            self.assertGreaterEqual(record["security_critical"], 1)
            self.assertFalse(record["gate_passed"])
            self.assertGreaterEqual(record["gate_blocking"], 1)

    def test_unknown_task_and_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                evaluate.evaluate_task("nope-99", tmp)
            with self.assertRaises(ValueError):
                evaluate.evaluate_task("dsa-01", Path(tmp) / "missing")


class TestRunsFileAndParsing(unittest.TestCase):
    def test_append_run_logs_every_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_file = Path(tmp) / "nested" / "runs.json"
            evaluate.append_run(runs_file, {"system": "a", "completed": True})
            runs = evaluate.append_run(
                runs_file, {"system": "a", "completed": False})
            self.assertEqual(len(runs), 2)
            on_disk = json.loads(runs_file.read_text())
            self.assertEqual([r["completed"] for r in on_disk], [True, False])

    def test_parse_unittest_output(self):
        text = ("test_a (test_hidden.TestX) ... ok\n"
                "test_b (test_hidden.TestOriginalBehaviour) ... FAIL\n"
                "Ran 2 tests in 0.01s\n")
        parsed = evaluate.parse_unittest_output(text)
        self.assertEqual((parsed["passed"], parsed["total"]), (1, 2))
        task = {"class": "longitudinal-change"}
        self.assertEqual(
            evaluate.regression_count(task, parsed["results"]), 1)
        other = {"class": "bugfix-existing-repo"}
        self.assertEqual(
            evaluate.regression_count(other, parsed["results"]), 0)

    def test_diff_lines_counts_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            before = Path(tmp) / "before"
            after = Path(tmp) / "after"
            before.mkdir()
            after.mkdir()
            (before / "a.py").write_text("x = 1\ny = 2\n")
            (after / "a.py").write_text("x = 1\ny = 3\nz = 4\n")
            self.assertEqual(evaluate.diff_lines(before, after), 3)
            self.assertEqual(evaluate.diff_lines(before, before), 0)


if __name__ == "__main__":
    unittest.main()
