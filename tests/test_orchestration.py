"""V3 orchestration tests: blackboard, verifier, external tools,
mutation, ablation. FakeModel only; no live calls, no spend.
Repair only on cited clause + failing runnable repro."""
import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bench"))

import run_hybrid  # noqa: E402
from workflow import external_tools, mutation  # noqa: E402
from workflow.blackboard import Blackboard, snapshot_hash  # noqa: E402
from workflow.hybrid import HybridConfig  # noqa: E402
from workflow.model import BudgetTracker, FakeModel  # noqa: E402
from workflow.orchestration import OrchestratedRunner  # noqa: E402
from workflow.shell_jail import run_jailed  # noqa: E402
from workflow.verifier import parse_verifier_reply  # noqa: E402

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

WRITE_ABS_BUG = WRITE_OK.replace("return a + b",
                                 "return abs(a) + abs(b)")
FIX = ("```bash\ncat > calc.py <<'EOF'\ndef add(a, b):\n"
       "    return a + b\nEOF\n```")

REPRO = ("def test_repro_negative():\n"
         "    from calc import add\n"
         "    assert add(-2, 3) == 1\n")


def verifier_reply(clause, repro=REPRO, claim="negatives broken"):
    return json.dumps({"findings": [{
        "severity": "high", "claim": claim, "clause": clause,
        "repro": repro}]})


def _run(responses, config=None, model=None):
    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name)
    (root / "calc.py").write_text("def add(a, b):\n    return 0\n")
    runner = OrchestratedRunner(
        root, model=model or FakeModel(responses),
        config=config or HybridConfig(use_verifier=True),
        contracts={"intake.md": "approved"})
    return tmp, root, runner, runner.run(BRIEF)


class TestBlackboard(unittest.TestCase):
    def test_append_retract_supersede_filter_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            board = Blackboard(Path(tmp) / "blackboard.jsonl")
            first = board.append(
                "claim", "builder", "builder", "done",
                snapshot=snapshot_hash({"a.py": b"x"}))
            board.append("verdict", "verifier", "verifier", "ok")
            board.retract(first["id"], "orchestrator", "proof",
                          "superseded by restore")
            entries = board.entries()
            self.assertEqual(len(entries), 3)  # history kept
            self.assertEqual(entries[0]["effective_status"],
                             "retracted")
            view = board.view(exclude_authors={"builder"})
            self.assertEqual([e["author"] for e in view],
                             ["verifier"])
            second = board.supersede(
                view[0]["id"], "verdict", "verifier", "verifier",
                "revised")
            self.assertEqual(second["parents"], [view[0]["id"]])
            summary = board.summary()
            self.assertEqual(summary["total"], 4)
            self.assertEqual(summary["by_status"]["superseded"], 1)
            self.assertEqual(summary["by_kind"]["retraction"], 1)
            with self.assertRaises(ValueError):
                board.append("claim", "x", "y", "z", status="bogus")

    def test_thread_safe_appends_and_reopen_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "blackboard.jsonl"
            board = Blackboard(path)
            threads = [threading.Thread(
                target=lambda i=i: board.append(
                    "evidence", f"tool-{i}", "phase", f"claim {i}"))
                for i in range(20)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            ids = [e["id"] for e in board.entries()]
            self.assertEqual(len(set(ids)), 20)
            reopened = Blackboard(path)
            entry = reopened.append("decision", "o", "p", "next")
            self.assertNotIn(entry["id"], ids)


class TestVerifierFlow(unittest.TestCase):
    def test_cited_failing_repro_forces_repair(self):
        reply = verifier_reply(
            "Negative inputs must work: add(-2, 3) is 1")
        tmp, root, runner, result = _run(
            [WRITE_ABS_BUG, "SUBMIT", reply, FIX, "SUBMIT"])
        self.addCleanup(tmp.cleanup)
        self.assertEqual(result["stage"], "done")
        stats = result["orchestration"]["verifier"]
        self.assertEqual((stats["claims"], stats["verified"],
                          stats["repair_rounds_used"]), (1, 1, 1))
        self.assertEqual(stats["unresolved"], 0)
        self.assertIn("return a + b", (root / "calc.py").read_text())
        # 2 builder + 1 verifier + 2 repair.
        self.assertEqual(result["model_calls"], 5)
        verifier_call = runner.model.calls[2]
        prompt = "\n".join(m["content"] for m in verifier_call)
        self.assertIn("abs(a)", prompt)  # sees changed files
        self.assertNotIn("cat > calc.py", prompt)  # not builder trace

    def test_unresolved_verified_finding_fails_stage(self):
        reply = verifier_reply(
            "Negative inputs must work: add(-2, 3) is 1")
        tmp, _root, _runner, result = _run(
            [WRITE_ABS_BUG, "SUBMIT", reply, "SUBMIT"])
        self.addCleanup(tmp.cleanup)
        stats = result["orchestration"]["verifier"]
        self.assertEqual((stats["verified"], stats["unresolved"]),
                         (1, 1))
        self.assertEqual(result["stage"], "failed")

    def test_uncited_failing_repro_is_advisory_only(self):
        reply = verifier_reply("add must reject negative inputs")
        tmp, _root, _runner, result = _run(
            [WRITE_ABS_BUG, "SUBMIT", reply])
        self.addCleanup(tmp.cleanup)
        self.assertEqual(result["stage"], "done")
        self.assertEqual(result["model_calls"], 3)  # no repair call
        stats = result["orchestration"]["verifier"]
        self.assertEqual((stats["verified"], stats["advisory"]),
                         (0, 1))
        self.assertFalse(stats["findings"][0]["cited"])

    def test_cited_without_repro_is_advisory(self):
        reply = verifier_reply(
            "Negative inputs must work: add(-2, 3) is 1", repro="")
        tmp, _root, _runner, result = _run(
            [WRITE_ABS_BUG, "SUBMIT", reply])
        self.addCleanup(tmp.cleanup)
        stats = result["orchestration"]["verifier"]
        self.assertEqual((stats["verified"], stats["advisory"]),
                         (0, 1))
        self.assertEqual(result["model_calls"], 3)

    def test_passing_repro_refutes_claim(self):
        reply = verifier_reply(
            "Negative inputs must work: add(-2, 3) is 1")
        tmp, _root, _runner, result = _run(
            [WRITE_OK, "SUBMIT", reply])
        self.addCleanup(tmp.cleanup)
        stats = result["orchestration"]["verifier"]
        self.assertEqual((stats["refuted"], stats["verified"]),
                         (1, 0))
        self.assertEqual(result["stage"], "done")

    def test_bad_json_is_advisory_never_fails_build(self):
        tmp, _root, _runner, result = _run(
            [WRITE_OK, "SUBMIT", "looks fine to me, no JSON here"])
        self.addCleanup(tmp.cleanup)
        self.assertEqual(result["stage"], "done")
        stats = result["orchestration"]["verifier"]
        self.assertIn("unparseable", stats["error"])
        self.assertEqual(stats["claims"], 0)
        findings, error = parse_verifier_reply('{"findings": []}')
        self.assertEqual((findings, error), ([], None))

    def test_budget_exhausted_skips_verifier(self):
        model = FakeModel([WRITE_OK, "SUBMIT"])
        model.budget = BudgetTracker(0.01)
        model.budget.spent_usd = 0.01
        tmp, _root, _runner, result = _run(None, model=model)
        self.addCleanup(tmp.cleanup)
        self.assertEqual(result["stage"], "done")
        self.assertEqual(result["model_calls"], 2)
        self.assertIn("budget",
                      result["orchestration"]["verifier"]["skipped"])


class TestExternalTools(unittest.TestCase):
    def _fake_ruff(self, root):
        bindir = root / "bin"
        bindir.mkdir()
        script = bindir / "ruff"
        script.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "print(json.dumps([{'filename': 'calc.py', 'code': "
            "'F401', 'message': 'unused import', 'location': "
            "{'row': 3}}]))\n")
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
        return str(script)

    def test_fake_tool_normalised_missing_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "calc.py").write_text("import os\n")
            ruff = self._fake_ruff(root)
            stats = external_tools.run_external_tools(
                root, which=lambda name: ruff if name == "ruff"
                else None)
            self.assertEqual(stats["ran"], 1)
            finding = stats["findings"][0]
            self.assertEqual(finding["gate"], "ext:ruff")
            self.assertEqual(finding["line"], 3)
            self.assertIn("F401", finding["message"])
            self.assertEqual(stats["tools"]["mypy"]["status"],
                             "skipped")
            self.assertEqual(stats["tools"]["semgrep"]["status"],
                             "skipped")  # no local config
            self.assertIn("no local semgrep config",
                          stats["tools"]["semgrep"]["detail"])

    def test_all_missing_is_recorded_not_silent_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "calc.py").write_text("x = 1\n")
            stats = external_tools.run_external_tools(
                root, which=lambda name: None)
            self.assertEqual(stats["ran"], 0)
            self.assertEqual(stats["findings"], [])
            self.assertTrue(all(
                t["status"] == "skipped"
                for t in stats["tools"].values()))


class TestMutation(unittest.TestCase):
    def _fixture(self, root, test_body):
        (root / "calc.py").write_text(
            "def add(a, b):\n    if a > 100:\n        return 100\n"
            "    return a + b\n")
        (root / "tests").mkdir()
        (root / "tests" / "test_calc.py").write_text(test_body)

    def test_mutant_generation_kinds_and_cap(self):
        source = ("def f(a, b):\n    if a > 1 and b:\n"
                  "        return a + 2\n    return 0\n")
        mutants = mutation.generate_mutants(source, max_mutants=12)
        kinds = {m["kind"] for m in mutants}
        self.assertTrue({"compare-flip", "constant-plus-one",
                         "bool-swap", "operator-swap",
                         "return-none"} <= kinds)
        self.assertEqual(
            len(mutation.generate_mutants(source, max_mutants=2)), 2)
        self.assertEqual(mutation.generate_mutants("def broken(:"),
                         [])

    def test_killed_and_surviving_mutants(self):
        strong = ("import unittest\nfrom calc import add\n\n\n"
                  "class T(unittest.TestCase):\n"
                  "    def test_add(self):\n"
                  "        self.assertEqual(add(2, 3), 5)\n"
                  "        self.assertEqual(add(200, 1), 100)\n")
        weak = strong.replace(
            "        self.assertEqual(add(2, 3), 5)\n"
            "        self.assertEqual(add(200, 1), 100)\n",
            "        self.assertEqual(add(0, 0), 0)\n")
        cmd = "python3 -m unittest discover -s tests -v"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._fixture(root, strong)
            stats = mutation.run_mutation(
                root, cmd, run_jailed, max_mutants=6, timeout_s=30)
            self.assertGreaterEqual(stats["killed"], 1)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._fixture(root, weak)
            stats = mutation.run_mutation(
                root, cmd, run_jailed, max_mutants=6, timeout_s=30)
            self.assertGreaterEqual(stats["survived"], 1)

    def test_deadline_and_no_tests_skip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._fixture(root, "import unittest\n")
            stats = mutation.run_mutation(
                root, "python3 -m unittest discover -s tests",
                run_jailed, deadline=time.monotonic() - 1)
            self.assertEqual(stats["attempted"], 0)
            self.assertIn("deadline", stats["skipped"])
            stats = mutation.run_mutation(root, None, run_jailed)
            self.assertIn("no tests", stats["skipped"])


class TestAblationAndPreset(unittest.TestCase):
    def test_flags_off_is_plain_hybrid(self):
        tmp, root, _runner, result = _run(
            [WRITE_OK, "SUBMIT"], config=HybridConfig())
        self.addCleanup(tmp.cleanup)
        self.assertEqual(result["stage"], "done")
        self.assertEqual(result["model_calls"], 2)
        self.assertFalse(
            (root / ".workflow" / "blackboard.jsonl").exists())
        orch = result["orchestration"]
        self.assertFalse(any(orch["flags"].values()))
        self.assertIsNone(orch["blackboard"])
        self.assertEqual(orch["verifier"]["claims"], 0)
        self.assertEqual(orch["mutation"]["attempted"], 0)

    def test_orchestration_preset_end_to_end(self):
        config = HybridConfig.orchestration(mutation_max_mutants=2)
        reply = json.dumps({"findings": []})
        tmp, root, _runner, result = _run(
            [WRITE_OK, "SUBMIT", reply], config=config)
        self.addCleanup(tmp.cleanup)
        self.assertEqual(result["stage"], "done")
        orch = result["orchestration"]
        self.assertTrue(all(orch["flags"].values()))
        self.assertGreater(orch["blackboard"]["total"], 3)
        self.assertIn("contract", orch["blackboard"]["by_kind"])
        self.assertEqual(set(orch["external_tools"]["tools"]),
                         set(external_tools.TOOLS))
        self.assertGreaterEqual(orch["mutation"]["attempted"], 1)
        proof = json.loads(Path(result["proof"]["json"]).read_text())
        self.assertEqual(proof["kind"], "hybrid-orchestration")
        self.assertIn("orchestration", proof)

    def test_bench_system_names_not_conflated(self):
        self.assertEqual(run_hybrid.system_name(HybridConfig()),
                         "hybrid")
        self.assertEqual(
            run_hybrid.system_name(HybridConfig.v2()), "hybrid-v2")
        self.assertEqual(
            run_hybrid.system_name(HybridConfig.orchestration()),
            "hybrid-orchestration")
        self.assertEqual(
            run_hybrid.system_name(HybridConfig(use_verifier=True)),
            "hybrid-verifier")
        self.assertEqual(
            run_hybrid.system_name(HybridConfig(
                use_blackboard=True, use_mutation=True)),
            "hybrid-blackboard-mutation")
        self.assertEqual(
            run_hybrid.system_name(HybridConfig(use_gates=False)),
            "plain-shell-loop")


if __name__ == "__main__":
    unittest.main()
