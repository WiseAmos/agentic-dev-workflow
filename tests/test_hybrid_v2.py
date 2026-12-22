"""Hybrid-v2 tests: probe filter, escalation, tournament, ablation.

FakeModel only; no live calls. Probes/tournament must earn their
calls: advisory probes never repair, clean passes never tournament.
"""
import json
import tempfile
import unittest
from pathlib import Path

from workflow import quality
from workflow.hybrid import HybridConfig
from workflow.hybrid_v2 import HybridV2Runner
from workflow.model import BudgetTracker, FakeModel

BRIEF = ("Implement add(a, b) in calc.py. add returns the sum of "
         "a and b. Negative inputs must work: add(-2, 3) is 1.")

WRITE_OK = """```bash
cat > calc.py <<'EOF'
def add(a, b):
    return a + b
EOF
mkdir -p tests
cat > tests/test_calc.py <<'EOF'
import unittest
from calc import add


class TestAdd(unittest.TestCase):
    def test_add(self):
        self.assertEqual(add(2, 3), 5)
EOF
python3 -m unittest discover -s tests -v
```"""

PROBES_OK = '''```python
# CLAUSE: "Negative inputs must work: add(-2, 3) is 1"
# CATEGORY: boundary
def test_probe_negative():
    from calc import add
    assert add(-2, 3) == 1

# CATEGORY: other
def test_probe_uncited_wrong():
    from calc import add
    assert add(2, 3) == 99
```'''


def _run(responses, config=None, factory=None, brief=BRIEF):
    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name)
    (root / "calc.py").write_text("def add(a, b):\n    return 0\n")
    runner = HybridV2Runner(
        root, model=FakeModel(responses),
        config=config or HybridConfig.v2(),
        contracts={"intake.md": "approved"}, model_factory=factory)
    return tmp, root, runner.run(brief)


class TestProbeParsing(unittest.TestCase):
    def parse(self, text, **kw):
        return quality.parse_probes(text, BRIEF, {}, {"calc"}, **kw)

    def test_cited_vs_uncited(self):
        probes = self.parse(PROBES_OK)
        self.assertIsNone(probes[0]["advisory_reason"])
        self.assertTrue(probes[0]["cited"])
        self.assertEqual(probes[1]["advisory_reason"], "missing-clause")

    def test_misquoted_clause_is_advisory(self):
        text = PROBES_OK.replace("Negative inputs must work",
                                 "Negative inputs are rejected")
        self.assertEqual(self.parse(text)[0]["advisory_reason"],
                         "clause-not-in-brief")

    def test_banned_unknown_import_no_assert_duplicate(self):
        text = '''```python
# CLAUSE: "add returns the sum of a and b"
def test_probe_a():
    print("hi")
    assert True

# CLAUSE: "add returns the sum of a and b"
def test_probe_b():
    import pytest
    assert True

# CLAUSE: "add returns the sum of a and b"
def test_probe_c():
    from calc import add
    add(1, 2)

# CLAUSE: "add returns the sum of a and b"
def test_probe_a():
    assert True
```'''
        reasons = [p["advisory_reason"] for p in self.parse(text)]
        self.assertEqual(reasons, ["banned:print",
                                   "unknown-import:pytest",
                                   "no-assert", "duplicate-name"])
        # Banned/unknown-import/duplicate probes never run.
        self.assertEqual([p["name"] for p in
                          quality.runnable(self.parse(text))],
                         ["test_probe_c"])

    def test_caps_and_unparseable(self):
        many = "\n".join(
            f'# CLAUSE: "add returns the sum of a and b"\n'
            f"# CATEGORY: boundary\n"
            f"def test_probe_{i}():\n    assert True\n"
            for i in range(6))
        reasons = [p["advisory_reason"]
                   for p in self.parse(f"```python\n{many}```",
                                       max_probes=10)]
        self.assertEqual(reasons.count("category-cap"), 3)
        self.assertEqual(self.parse("no fence")[0]["advisory_reason"],
                         "no python fence in reply")
        bad = self.parse("```python\ndef test_x(:\n```")
        self.assertIn("syntax error", bad[0]["advisory_reason"])

    def test_parse_probe_output(self):
        out = ('PROBE_RESULT {"name": "test_a", "passed": true, '
               '"error": ""}\nnoise\n')
        results, err = quality.parse_probe_output(out)
        self.assertTrue(results["test_a"]["passed"])
        self.assertIsNone(err)


class TestEscalationAndWinner(unittest.TestCase):
    def test_triggers_are_deficit_only(self):
        ok_tests = {"executed": True, "exit_code": 0}
        self.assertEqual(quality.escalation_reasons(
            [], ok_tests, 0, None), [])
        self.assertEqual(quality.escalation_reasons(
            [{"gate": "x"}], ok_tests, 2, None),
            ["blocking-findings", "cited-probe-failures"])
        self.assertEqual(quality.escalation_reasons(
            [], {"executed": False}, 0, None), ["tests-not-executed"])
        # Budget/model error: spending more cannot help.
        self.assertEqual(quality.escalation_reasons(
            [{"gate": "x"}], ok_tests, 3, "budget cap"), [])

    def _cand(self, name, tests=True, probes=0, blocking=0, calls=5):
        return {"name": name, "tests_passed": tests,
                "probe_passed": probes, "blocking_findings": blocking,
                "gate_findings": blocking, "calls": calls}

    def test_winner_ranking(self):
        cands = [self._cand("incumbent", probes=1, calls=0),
                 self._cand("minimal-diff", probes=3),
                 self._cand("rewrite-from-contract", probes=2)]
        self.assertEqual(quality.select_winner(cands)["name"],
                         "minimal-diff")
        # Tests passing beats probe count; ties keep the incumbent.
        cands[1]["tests_passed"] = False
        cands[2]["probe_passed"] = 1
        self.assertEqual(quality.select_winner(cands)["name"],
                         "incumbent")
        with self.assertRaises(ValueError):
            quality.select_winner([])


class TestHybridV2Flow(unittest.TestCase):
    def test_clean_pass_probes_ship_no_tournament(self):
        def factory(name):
            raise AssertionError("tournament must not run on clean pass")
        tmp, root, result = _run([WRITE_OK, "SUBMIT", PROBES_OK],
                                 factory=factory)
        self.addCleanup(tmp.cleanup)
        self.assertEqual(result["stage"], "done")
        self.assertEqual(result["model_calls"], 3)  # 2 builder + 1 probe
        v2 = result["hybrid_v2"]
        self.assertEqual((v2["probe_cited"], v2["probe_passed"]), (1, 1))
        self.assertFalse(v2["tournament"]["triggered"])
        shipped = root / "tests" / "test_probes.py"
        self.assertTrue(shipped.exists())
        self.assertIn("test_probe_negative", shipped.read_text())
        self.assertNotIn("test_probe_uncited_wrong",
                         shipped.read_text())
        advisory = [a for a in v2["gate2_advisory"]
                    if a["kind"] == "probe"]
        self.assertEqual(advisory[0]["reason"], "missing-clause")
        self.assertFalse(advisory[0]["passed"])  # ran, advisory only
        state = json.loads((root / ".workflow"
                            / "hybrid-v2-state.json").read_text())
        self.assertEqual(state["phase"], "final")
        proof = json.loads(Path(result["proof"]["json"]).read_text())
        self.assertEqual(proof["kind"], "hybrid-v2")

    def test_cited_probe_failure_repairs(self):
        wrong = WRITE_OK.replace("return a + b",
                                 "return abs(a) + abs(b)")
        fix = ("```bash\ncat > calc.py <<'EOF'\ndef add(a, b):\n"
               "    return a + b\nEOF\n```")
        tmp, root, result = _run([wrong, "SUBMIT", PROBES_OK,
                                  fix, "SUBMIT"])
        self.addCleanup(tmp.cleanup)
        self.assertEqual(result["stage"], "done")
        self.assertEqual(result["hybrid_v2"]
                         ["probe_repair_rounds_used"], 1)
        self.assertIn("return a + b", (root / "calc.py").read_text())

    def test_probe_model_error_never_fails_build(self):
        tmp, _root, result = _run([WRITE_OK, "SUBMIT"])  # probe: exhausted
        self.addCleanup(tmp.cleanup)
        self.assertEqual(result["stage"], "done")
        self.assertIn("exhausted", result["hybrid_v2"]["probe_error"])

    def test_ablation_both_off_is_v1(self):
        config = HybridConfig(use_probes=False, use_tournament=False)
        tmp, _root, result = _run([WRITE_OK, "SUBMIT"], config=config)
        self.addCleanup(tmp.cleanup)
        self.assertEqual(result["stage"], "done")
        self.assertEqual(result["model_calls"], 2)
        self.assertEqual(result["hybrid_v2"]["probe_cited"], 0)

    def test_tournament_winner_replaces_incumbent(self):
        wrong = WRITE_OK.replace("return a + b", "return a + b + 1")
        config = HybridConfig.v2(repair_rounds=0, probe_repair_rounds=0,
                                 tournament_repair_rounds=0)
        scripts = {
            "minimal-diff": [WRITE_OK, "SUBMIT"],
            "rewrite-from-contract": [wrong, "SUBMIT"],
        }
        tmp, root, result = _run(
            [wrong, "SUBMIT", PROBES_OK], config=config,
            factory=lambda name: FakeModel(scripts[name]))
        self.addCleanup(tmp.cleanup)
        v2 = result["hybrid_v2"]
        self.assertTrue(v2["tournament"]["triggered"])
        self.assertEqual(v2["tournament"]["winner"], "minimal-diff")
        self.assertEqual(result["stage"], "done")
        self.assertIn("return a + b\n", (root / "calc.py").read_text())
        # 3 main + 2 + 2 attempt calls: loser counted.
        self.assertEqual(result["model_calls"], 7)
        self.assertEqual(v2["tournament"]["calls"], 4)
        names = [c["name"] for c in v2["tournament"]["candidates"]]
        self.assertEqual(names, ["incumbent", "minimal-diff",
                                 "rewrite-from-contract"])

    def test_tournament_skipped_when_budget_below_floor(self):
        wrong = WRITE_OK.replace("return a + b", "return a + b + 1")
        config = HybridConfig(use_probes=False, use_tournament=True,
                              repair_rounds=0)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "calc.py").write_text("def add(a, b):\n    return 0\n")
        model = FakeModel([wrong, "SUBMIT"])
        model.budget = BudgetTracker(0.01)
        model.budget.spent_usd = 0.009  # remaining below 0.005 floor
        result = HybridV2Runner(
            root, model=model, config=config,
            model_factory=lambda name: (_ for _ in ()).throw(
                AssertionError("must not spend"))).run(BRIEF)
        self.assertFalse(result["hybrid_v2"]["tournament"]["triggered"])
        self.assertIn("budget", result["hybrid_v2"]
                      ["tournament"]["skipped"])


if __name__ == "__main__":
    unittest.main()
