import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from workflow import gates, ledger, scale  # noqa: E402
from workflow.cli import main  # noqa: E402


class TestFixtureGates(unittest.TestCase):
    def test_sloppy_blocked_with_known_defect_classes(self):
        r = gates.check(ROOT / "fixtures" / "sloppy", tier="production")
        self.assertFalse(r["passed"])
        found = {f["gate"] for f in r["findings"]}
        for expected in ("secrets", "sql-injection", "dangerous", "dsa",
                         "n-plus-1", "unbounded-load", "authz-tests",
                         "swallowed-error", "error-leak", "rate-limit",
                         "input-validation", "pagination"):
            self.assertIn(expected, found)
        self.assertTrue(any(f["severity"] == "critical" for f in r["findings"]))

    def test_clean_passes_production(self):
        r = gates.check(ROOT / "fixtures" / "clean", tier="production")
        self.assertTrue(r["passed"], r["findings"])
        self.assertEqual(r["findings"], [])

    def test_pagination_helper_pattern_not_blocked(self):
        # Regression (bench run4 greenfield): LIMIT appended by a helper,
        # fetchall lines later, SELECT in docstring -> no blocking finding.
        code = (
            'def page(conn, base_query, params, per_page):\n'
            '    """base_query must be a SELECT with created_at."""\n'
            '    sql = base_query + " ORDER BY id DESC LIMIT ? OFFSET ?"\n'
            '    rows = conn.execute(\n'
            '        sql, params + [per_page, 0]\n'
            '    ).fetchall()\n'
            '    return rows\n\n\n'
            'def list_notes(conn, user_id):\n'
            '    q = "SELECT id, title FROM notes WHERE owner_id = ?"\n'
            '    return page(conn, q, [user_id], 20)\n')
        with tempfile.TemporaryDirectory() as d:
            Path(d, "app.py").write_text(code)
            r = gates.check(d, tier="production")
            blocking = [f for f in r["findings"]
                        if f["gate"] in ("pagination", "unbounded-load")
                        and f["severity"] in ("critical", "high", "medium")]
            self.assertEqual(blocking, [], r["findings"])

    def test_tier_landing_only_critical_blocks(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "a.py").write_text(
                "def f():\n    try:\n        g()\n    except Exception:\n        pass\n")
            self.assertTrue(gates.check(d, tier="landing")["passed"])
            self.assertFalse(gates.check(d, tier="app")["passed"])


class TestCli(unittest.TestCase):
    def test_init_scaffolds_contracts_and_prompts(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(main(["init", d]), 0)
            wf = Path(d) / ".workflow"
            for name in ("intake.md", "architecture-contract.md",
                         "acceptance-checklist.md", "refusal-ledger.json",
                         "prompts/planner.md", "prompts/builder.md",
                         "prompts/reviewer.md", "prompts/adversarial.md"):
                self.assertTrue((wf / name).exists(), name)
            arch = (wf / "architecture-contract.md").read_text()
            self.assertIn("DSA budgets", arch)
            self.assertIn("Auth matrix", arch)
            # second init does not clobber
            self.assertEqual(main(["init", d]), 0)

    def test_check_exit_codes(self):
        self.assertEqual(main(["check", str(ROOT / "fixtures" / "clean"),
                               "--tier", "production"]), 0)
        self.assertEqual(main(["check", str(ROOT / "fixtures" / "sloppy"),
                               "--tier", "production"]), 1)

    def test_proof_bundle(self):
        with tempfile.TemporaryDirectory() as d:
            main(["init", d])
            Path(d, "app.py").write_text("def add(a, b):\n    return a + b\n\n"
                                         "print(add(1, 2))\n")
            code = main(["proof", d, "--tier", "app", "--builder", "agent-x",
                         "--test-cmd", f"{sys.executable} -c pass"])
            self.assertEqual(code, 0)
            bundle = json.loads(
                (Path(d) / ".workflow" / "proof" / "proof-bundle.json").read_text())
            self.assertTrue(bundle["contracts"]["intake.md"]["present"])
            self.assertFalse(bundle["contracts"]["intake.md"]["approved"])
            self.assertEqual(bundle["tests"]["exit_code"], 0)
            self.assertFalse(bundle["approval"]["signed"])
            md = (Path(d) / ".workflow" / "proof" / "proof-bundle.md").read_text()
            self.assertIn("must differ from builder", md)

    def test_prompts(self):
        self.assertEqual(main(["prompts"]), 0)
        self.assertEqual(main(["prompts", "adversarial"]), 0)


class TestLedger(unittest.TestCase):
    def test_promotion_at_two_repeats(self):
        with tempfile.TemporaryDirectory() as d:
            path = str(Path(d) / "ledger.json")
            _, s1 = ledger.add(path, "idor", "endpoint w/o ownership check",
                               "user A read user B", "authz-tests")
            self.assertEqual(s1["promote_to_gate"], [])
            _, s2 = ledger.add(path, "idor", "again", "repeat defect", "authz-tests")
            self.assertEqual(s2["promote_to_gate"], ["idor"])
            self.assertEqual(len(ledger.load(path)), 2)

    def test_ledger_cli(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(main(["ledger", "add", "--target", d,
                                   "--category", "n-plus-1", "--rejected", "loop query",
                                   "--why", "scales with rows", "--gate", "n-plus-1"]), 0)
            self.assertEqual(main(["ledger", "list", "--target", d]), 0)


class TestScale(unittest.TestCase):
    def test_exponent_linear_vs_quadratic_synthetic(self):
        ns = [100, 1000, 10000]
        self.assertAlmostEqual(
            scale.estimate_exponent(ns, [0.001, 0.01, 0.1]), 1.0, places=2)
        self.assertAlmostEqual(
            scale.estimate_exponent(ns, [0.001, 0.1, 10.0]), 2.0, places=2)

    def test_real_linear_passes_quadratic_fails_linear_budget(self):
        def linear(n):
            return sum(range(n * 50))

        def quadratic(n):  # linear search inside a loop: the classic O(n^2)
            data = list(range(n))
            return sum(1 for x in data if x in data)

        lin = scale.run_scale([400, 800, 1600], "O(n)", fn=linear, repeats=5)
        self.assertTrue(lin["passed"], lin)
        quad = scale.run_scale([1000, 2000, 4000], "O(n)", fn=quadratic, repeats=5)
        self.assertFalse(quad["passed"], quad)
        quad_ok = scale.run_scale([1000, 2000, 4000], "O(n^2)", fn=quadratic, repeats=5)
        self.assertTrue(quad_ok["passed"], quad_ok)

    def test_budget_parsing(self):
        self.assertEqual(scale.normalise_budget("O(n log n)"), "o(nlogn)")
        with self.assertRaises(ValueError):
            scale.normalise_budget("fast")


if __name__ == "__main__":
    unittest.main()
