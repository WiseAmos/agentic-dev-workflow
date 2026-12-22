import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                       / "bench"))
import run_claude_bench as bench  # noqa: E402
from claude_bench_report import verdict  # noqa: E402

FAKE = '''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
record = os.environ.get("FAKE_RECORD")
if record:
    with open(record, "a") as fh:
        fh.write(json.dumps({
            "argv": args, "cwd": os.getcwd(),
            "has_api_key": "ANTHROPIC_API_KEY" in os.environ,
            "files": sorted(os.listdir("."))}) + "\\n")
prompt = args[1] if len(args) > 1 else ""
if "adversarial verifier" in prompt:
    print(json.dumps({"result": "{\\"findings\\": []}",
                      "session_id": "v1", "num_turns": 1,
                      "total_cost_usd": 0.01, "is_error": False}))
    sys.exit(0)
with open("app.py", "w") as fh:
    fh.write('"""App."""\\n\\n\\ndef greet(name):\\n'
             '    if not name:\\n        raise ValueError("name")\\n'
             '    return "hello, " + name\\n')
os.makedirs("tests", exist_ok=True)
with open("tests/test_app.py", "w") as fh:
    fh.write("import unittest\\nfrom app import greet\\n\\n\\n"
             "class T(unittest.TestCase):\\n"
             "    def test_greet(self):\\n"
             "        self.assertEqual(greet('x'), 'hello, x')\\n")
print(json.dumps({"result": "done", "session_id": "s1",
                  "num_turns": 3, "total_cost_usd": 0.02,
                  "is_error": False}))
'''


def make_suite(root):
    task = Path(root) / "suite" / "tasks" / "cc-01"
    (task / "starter").mkdir(parents=True)
    (task / "hidden").mkdir(parents=True)
    (task / "brief.md").write_text(
        "# Greet\n\n`greet(name)` in app.py returns "
        "'hello, ' + name and raises ValueError on empty name.\n")
    (task / "starter" / "app.py").write_text(
        '"""App."""\n\n\ndef greet(name):\n    return "hi"\n')
    (task / "hidden" / "test_hidden.py").write_text(
        "import unittest\nfrom app import greet\n\n\n"
        "class Hidden(unittest.TestCase):\n"
        "    def test_greet(self):\n"
        "        self.assertEqual(greet('x'), 'hello, x')\n"
        "    def test_empty(self):\n"
        "        with self.assertRaises(ValueError):\n"
        "            greet('')\n")
    manifest = {"version": "test", "tasks": [{
        "id": "cc-01", "class": "bugfix-existing-repo",
        "tier": "app", "brief": "tasks/cc-01/brief.md",
        "starter": "tasks/cc-01/starter",
        "hidden": "tasks/cc-01/hidden",
        "budgets": {"model_calls": 40, "wall_minutes": 15},
        "metrics": ["hidden_tests"]}]}
    path = Path(root) / "suite" / "manifest.json"
    path.write_text(json.dumps(manifest))
    return path


def make_fake(root):
    fake = Path(root) / "claude"
    fake.write_text(FAKE)
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    return fake


class AllocationTest(unittest.TestCase):
    def test_turn_budgets_equal(self):
        for arm in bench.ARMS:
            alloc = bench.allocation(arm)
            total = alloc["builder"] + alloc["verifier"]
            if arm != "claude-alone":
                total += 2 * alloc["repair"] \
                    if arm == "dokime-claude" else alloc["repair"] + 6
            self.assertEqual(total, bench.TURN_BUDGET, arm)


class VerdictTest(unittest.TestCase):
    def _summary(self, **over):
        base = {"tasks": 8, "complete": 6, "hidden_passed": 90,
                "hidden_total": 100, "gate_blocking": 2,
                "security_critical": 0, "security_high": 1,
                "dsa_defects": 2, "regressions": 0,
                "wall_minutes": 40.0, "cost_usd": 1.0,
                "human_review_minutes": 40.0,
                "review_accepts": 6}
        alone = dict(base)
        dokime = dict(base, hidden_passed=95, gate_blocking=0,
                      dsa_defects=0)
        dokime.update(over)
        return {"claude-alone": alone, "dokime-claude": dokime}

    def test_better_helper(self):
        self.assertIn("BETTER HELPER",
                      verdict(self._summary()))

    def test_no_quality_win(self):
        self.assertIn("NOT BETTER", verdict(
            self._summary(hidden_passed=90, gate_blocking=2,
                          dsa_defects=2)))

    def test_missing_review_inconclusive(self):
        self.assertIn("BURDEN UNPROVEN", verdict(
            self._summary(human_review_minutes=None)))

    def test_unreasonable_wall(self):
        self.assertIn("UNREASONABLE BURDEN", verdict(
            self._summary(wall_minutes=100.0)))


class RunnerFakeClaudeTest(unittest.TestCase):
    def test_dry_run_writes_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            manifest = make_suite(td)
            out = Path(td) / "out"
            rc = bench.main(["--manifest", str(manifest),
                             "--out", str(out), "--dry-run"])
            self.assertEqual(rc, 0)
            self.assertFalse(out.exists())

    def test_arms_resume_and_isolation(self):
        with tempfile.TemporaryDirectory() as td:
            manifest = make_suite(td)
            fake = make_fake(td)
            out = Path(td) / "out"
            record = Path(td) / "record.jsonl"
            old = dict(os.environ)
            os.environ["FAKE_RECORD"] = str(record)
            os.environ["ANTHROPIC_API_KEY"] = "must-not-reach-child"
            try:
                rc = bench.main([
                    "--manifest", str(manifest), "--out", str(out),
                    "--arms",
                    "claude-alone,dokime-claude,dokime-orchestration",
                    "--claude-bin", str(fake)])
            finally:
                os.environ.clear()
                os.environ.update(old)
            self.assertEqual(rc, 0)
            report = json.loads((out / "report.json").read_text())
            self.assertEqual(report["attempts_started"], 3)
            for arm in bench.ARMS:
                row = report["summary"][arm]
                self.assertEqual(row["complete"], 1, arm)
                self.assertEqual(row["hidden_passed"], 2, arm)
            self.assertTrue((out / "REPORT.md").exists())
            self.assertTrue((out / "review.csv").exists())
            self.assertTrue(list((out / "review-packets").glob(
                "packet-*.md")))
            calls = [json.loads(ln) for ln in
                     record.read_text().splitlines()]
            self.assertTrue(calls)
            for call in calls:
                self.assertFalse(call["has_api_key"])
                self.assertNotIn("hidden", call["files"])
                self.assertNotIn("test_hidden.py",
                                 " ".join(call["argv"]))
            # Resume: no new attempts, records kept.
            rc = bench.main([
                "--manifest", str(manifest), "--out", str(out),
                "--arms",
                "claude-alone,dokime-claude,dokime-orchestration",
                "--claude-bin", str(fake), "--resume"])
            self.assertEqual(rc, 0)
            report = json.loads((out / "report.json").read_text())
            self.assertEqual(report["attempts_started"], 3)

    def test_freeze_mismatch_refused(self):
        with tempfile.TemporaryDirectory() as td:
            manifest = make_suite(td)
            fake = make_fake(td)
            out = Path(td) / "out"
            bench.main(["--manifest", str(manifest),
                        "--out", str(out),
                        "--arms", "claude-alone",
                        "--claude-bin", str(fake)])
            with self.assertRaises(SystemExit):
                bench.main(["--manifest", str(manifest),
                            "--out", str(out),
                            "--arms", "claude-alone",
                            "--model", "opus",
                            "--claude-bin", str(fake)])


if __name__ == "__main__":
    unittest.main()
