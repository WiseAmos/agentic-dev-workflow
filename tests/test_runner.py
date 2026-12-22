"""Runner state machine tests with scripted FakeModel (plumbing only).

If workflow.model / workflow.tools have not landed, minimal stubs with the
same interface are injected via sys.modules (never editing their files).
When the real modules exist they are used as-is.
"""
import contextlib
import hashlib
import io
import json
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _model_stub():
    mod = types.ModuleType("workflow.model")

    class ModelError(Exception):
        pass

    class ChatResult:
        def __init__(self, content, model="fake-scripted", latency_s=0.0,
                     usage=None, raw=None):
            self.content, self.model = content, model
            self.latency_s, self.usage, self.raw = latency_s, usage or {}, raw

    class FakeModel:
        def __init__(self, responses, name="fake-scripted"):
            self._responses, self.name, self.calls = list(responses), name, []

        def chat(self, messages, temperature=0.2, max_tokens=None):
            self.calls.append(messages)
            if not self._responses:
                raise ModelError("FakeModel exhausted")
            item = self._responses.pop(0)
            content = item if isinstance(item, str) else json.dumps(item)
            return ChatResult(content, self.name, 0.0)

    def parse_json_content(text):
        data = json.loads(text[text.index("{"):text.rindex("}") + 1])
        if not isinstance(data, dict):
            raise ModelError("not a JSON object")
        return data

    mod.ModelError, mod.ChatResult = ModelError, ChatResult
    mod.FakeModel, mod.parse_json_content = FakeModel, parse_json_content
    mod.NimModel = FakeModel
    return mod


def _tools_stub():
    mod = types.ModuleType("workflow.tools")

    class JailError(Exception):
        pass

    class Jail:
        def __init__(self, root, locked_prefixes=()):
            self.root = Path(root)
            self.root.mkdir(parents=True, exist_ok=True)
            self.locked = tuple(p.strip("/") for p in locked_prefixes)

        def _path(self, rel, write=False):
            rel = str(rel).replace("\\", "/")
            if rel.startswith("/") or ".." in Path(rel).parts:
                raise JailError(f"path escapes jail: {rel}")
            if write and any(rel == p or rel.startswith(p + "/")
                             for p in self.locked):
                raise JailError(f"write to locked prefix denied: {rel}")
            return self.root / rel

        def read(self, rel):
            return self._path(rel).read_text()

        def write(self, rel, content):
            path = self._path(rel, write=True)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
            return path

        def list_files(self):
            return sorted(p.relative_to(self.root).as_posix()
                          for p in self.root.rglob("*") if p.is_file()
                          and ".workflow" not in p.parts
                          and ".git" not in p.parts)

        def snapshot(self):
            return {rel: hashlib.sha1((self.root / rel).read_bytes()).hexdigest()
                    for rel in self.list_files()}

        def changed_files(self, before):
            now = self.snapshot()
            return sorted([r for r, h in now.items() if before.get(r) != h]
                          + [r for r in before if r not in now])

        def run(self, argv, timeout=60):
            proc = subprocess.run(argv, cwd=self.root, capture_output=True,
                                  text=True, timeout=timeout)
            return {"exit_code": proc.returncode,
                    "stdout_tail": proc.stdout[-2000:],
                    "stderr_tail": proc.stderr[-2000:], "timed_out": False}

    mod.Jail, mod.JailError = Jail, JailError
    return mod


def _install_stubs_if_missing():
    import workflow
    if not (ROOT / "workflow" / "model.py").exists():
        workflow.model = sys.modules["workflow.model"] = _model_stub()
    if not (ROOT / "workflow" / "tools.py").exists():
        workflow.tools = sys.modules["workflow.tools"] = _tools_stub()


_install_stubs_if_missing()

from workflow import gates, ledger  # noqa: E402
from workflow.cli import main as cli_main  # noqa: E402
from workflow.model import FakeModel, ModelError  # noqa: E402
from workflow.runner import Runner  # noqa: E402

CLEAN = "def add(a, b):\n    return a + b\n\n\nRESULT = add(1, 2)\n"
# split so this test file itself does not trip the secrets gate
SLOPPY = "API" + '_KEY = "sk-' + 'live-1234567890abcdef"\n\n\n' + CLEAN
ACCEPTANCE = {"tests/test_app.py": "def test_add():\n    assert True\n"}


def contracts():
    return {"intake.md": "# Intake\nStatus: DRAFT\nBuild add().\n",
            "architecture-contract.md": "# Arch\nStatus: DRAFT\nOne module.\n",
            "acceptance-checklist.md": "# Acceptance\nStatus: DRAFT\n- add works\n"}


def builder(files):
    return {"files": files, "summary": "did the slice"}


def reviewer_ok():
    return {"verdict": "approve", "findings": []}


def clean_round(files=None):
    return [builder(files or {"app.py": CLEAN}), reviewer_ok(), reviewer_ok()]


def sloppy_round(name="app.py"):
    # deterministic gates block -> reviewers skipped this round
    return [builder({name: SLOPPY})]


class FailingModel:
    name = "failing-model"

    def chat(self, messages, temperature=0.2, max_tokens=None):
        raise ModelError("simulated model outage")


class RunnerCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.target = Path(self.tmp.name) / "proj"

    def tearDown(self):
        self.tmp.cleanup()

    def start(self, model, config=None, **kwargs):
        kwargs.setdefault("contracts", contracts())
        runner = Runner(self.target, model, config)
        return runner, runner.start("Build add(a, b).", **kwargs)

    def to_gate2(self, responses, config=None, **kwargs):
        runner, state = self.start(FakeModel(responses), config, **kwargs)
        self.assertEqual(state["stage"], "gate1_pending")
        runner.approve("gate1", "amos")
        return runner, runner.resume()


class TestEndToEnd(RunnerCase):
    def test_full_run_gate_pause_to_done_with_proof(self):
        config = {"test_cmd": ["python3", "-m", "py_compile", "app.py"]}
        runner, state = self.start(FakeModel(clean_round()), config,
                                   acceptance_tests=ACCEPTANCE)
        self.assertEqual(state["stage"], "gate1_pending")
        self.assertTrue((self.target / ".workflow" / "run-state.json").exists())
        self.assertTrue((self.target / "tests" / "test_app.py").exists())
        runner.approve("gate1", "amos")
        state = runner.resume()
        self.assertEqual(state["stage"], "gate2_pending", state["findings"])
        self.assertTrue(state["gates_result"]["passed"])
        self.assertEqual(state["tests_result"]["exit_code"], 0)
        self.assertEqual([r["verdict"] for r in state["reviewers"]],
                         ["approve", "approve"])
        self.assertEqual(state["model_calls"], 3)
        proof = json.loads(Path(state["proof"]["json"]).read_text())
        self.assertTrue(Path(state["proof"]["md"]).exists())
        self.assertEqual(proof["simulated_gates"],
                         {"gate1": False, "gate2": False})
        state = runner.approve("gate2", "amos")
        self.assertEqual(state["stage"], "done")
        proof = json.loads(Path(state["proof"]["json"]).read_text())
        self.assertEqual(proof["approvals"]["gate2"]["approver"], "amos")

    def test_gate_pause_persists_across_instances(self):
        _, state = self.start(FakeModel(clean_round()))
        self.assertEqual(state["stage"], "gate1_pending")
        fresh = Runner(self.target, FakeModel(clean_round()))
        self.assertEqual(fresh.status()["stage"], "gate1_pending")
        self.assertEqual(fresh.approve("gate1", "amos")["stage"], "building")
        another = Runner(self.target, FakeModel(clean_round()))
        self.assertEqual(another.resume()["stage"], "gate2_pending")

    def test_planner_contracts_when_none_supplied(self):
        planner = {"contracts": contracts()}
        runner = Runner(self.target, FakeModel([planner] + clean_round()))
        state = runner.start("Build add(a, b).")
        self.assertEqual(state["stage"], "gate1_pending")
        self.assertEqual(state["model_calls"], 1)
        self.assertIn("intake.md", state["contracts"])
        self.assertTrue((self.target / ".workflow" / "intake.md").exists())

    def test_builder_cannot_self_approve(self):
        runner, _ = self.start(FakeModel(clean_round()))
        with self.assertRaises(ValueError):
            runner.approve("gate1", "builder-agent")
        self.assertEqual(runner.status()["stage"], "gate1_pending")
        runner.approve("gate1", "amos")
        runner.resume()
        with self.assertRaises(ValueError):
            runner.approve("gate2", "builder-agent")
        self.assertEqual(runner.status()["stage"], "gate2_pending")

    def test_simulated_approval_recorded(self):
        runner, _ = self.start(FakeModel(clean_round()))
        state = runner.approve("gate1", "sim-human", simulated=True)
        self.assertTrue(state["approvals"]["gate1"]["simulated"])
        runner.resume()
        state = runner.approve("gate2", "sim-human", simulated=True)
        self.assertEqual(state["stage"], "done")
        proof = json.loads(Path(state["proof"]["json"]).read_text())
        self.assertEqual(proof["simulated_gates"],
                         {"gate1": True, "gate2": True})
        self.assertIn("SIMULATED",
                      (self.target / ".workflow" / "intake.md").read_text())

    def test_reject_gate1_records_ledger(self):
        runner, _ = self.start(FakeModel([]))
        state = runner.reject("gate1", "amos", "architecture is wrong")
        self.assertEqual(state["stage"], "rejected")
        entries = ledger.load(self.target / ".workflow" / "refusal-ledger.json")
        self.assertEqual(entries[-1]["category"], "gate1-rejection")


class TestRepairLoop(RunnerCase):
    def test_repair_fixes_sloppy_and_records_ledger(self):
        responses = sloppy_round() + clean_round()
        _, state = self.to_gate2(responses)
        self.assertEqual(state["stage"], "gate2_pending", state["findings"])
        self.assertEqual(state["rounds"], 2)
        entries = ledger.load(self.target / ".workflow" / "refusal-ledger.json")
        self.assertIn("secrets", [e["category"] for e in entries])
        self.assertNotIn("sk-live", (self.target / "app.py").read_text())

    def test_stuck_builder_fails_bounded(self):
        responses = sloppy_round() + sloppy_round()
        runner, state = self.to_gate2(responses)
        self.assertEqual(state["stage"], "failed")
        self.assertEqual(state["failure"]["kind"], "stuck")
        self.assertEqual(state["rounds"], 2)
        self.assertEqual(runner.resume()["stage"], "failed")  # no infinite loop

    def test_max_repair_rounds_fails(self):
        responses = sloppy_round("app.py") + sloppy_round("other.py")
        _, state = self.to_gate2(responses, {"max_repair_rounds": 1})
        self.assertEqual(state["stage"], "failed")
        self.assertEqual(state["failure"]["kind"], "max_repair")
        self.assertEqual(state["rounds"], 2)

    def test_reviewer_critical_blocks_then_repair(self):
        critical = {"verdict": "reject", "findings": [
            {"severity": "critical", "category": "idor",
             "file": "app.py", "message": "user A reads user B"}]}
        responses = [builder({"app.py": CLEAN}), critical, reviewer_ok()]
        responses += clean_round()
        _, state = self.to_gate2(responses,
                                 config={"reviewer_blocking": True})
        self.assertEqual(state["stage"], "gate2_pending")
        self.assertEqual(state["rounds"], 2)
        entries = ledger.load(self.target / ".workflow" / "refusal-ledger.json")
        self.assertIn("idor", [e["category"] for e in entries])

    def test_reviewer_critical_advisory_by_default(self):
        critical = {"verdict": "reject", "findings": [
            {"severity": "critical", "category": "idor",
             "file": "app.py", "message": "user A reads user B"}]}
        responses = [builder({"app.py": CLEAN}), critical, critical]
        _, state = self.to_gate2(responses)
        self.assertEqual(state["stage"], "gate2_pending")
        self.assertEqual(state["rounds"], 1)
        self.assertEqual(state["model_calls"], 3)
        self.assertTrue(all(r["advisory"] for r in state["reviewers"]))

    def test_reviewer_bare_reject_is_advisory_not_repair(self):
        reject = {"verdict": "reject", "findings": [
            {"severity": "medium", "category": "style",
             "file": "app.py", "message": "could be nicer"}]}
        responses = [builder({"app.py": CLEAN}), reject, reject]
        _, state = self.to_gate2(responses)
        self.assertEqual(state["stage"], "gate2_pending")
        self.assertEqual(state["rounds"], 1)
        self.assertEqual(state["model_calls"], 3)
        self.assertTrue(all(r["advisory"] for r in state["reviewers"]))

    def test_unparseable_reviewer_is_advisory_not_repair(self):
        responses = [builder({"app.py": CLEAN}), "not json at all",
                     reviewer_ok()]
        _, state = self.to_gate2(responses)
        self.assertEqual(state["stage"], "gate2_pending")
        self.assertEqual(state["rounds"], 1)
        self.assertEqual(state["reviewers"][0]["verdict"], "reject")
        self.assertTrue(state["reviewers"][0]["advisory"])

    def test_locked_acceptance_and_escape_blocked(self):
        evil = builder({"app.py": CLEAN,
                        "tests/test_app.py": "def test_add():\n    assert False\n",
                        "../evil.py": CLEAN})
        responses = [evil] + clean_round()  # jail findings block round 1
        _, state = self.to_gate2(responses, acceptance_tests=ACCEPTANCE)
        self.assertEqual(state["stage"], "gate2_pending", state["findings"])
        self.assertEqual(state["rounds"], 2)  # jail findings forced a repair
        self.assertEqual((self.target / "tests" / "test_app.py").read_text(),
                         ACCEPTANCE["tests/test_app.py"])
        self.assertFalse((Path(self.tmp.name) / "evil.py").exists())
        entries = ledger.load(self.target / ".workflow" / "refusal-ledger.json")
        self.assertIn("locked-or-escape", [e["category"] for e in entries])

    def test_diff_size_cap_blocks(self):
        big = [builder({"app.py": CLEAN + "\n".join(
            f"VALUE_{i} = {i}" for i in range(20)) + "\n"})]
        _, state = self.to_gate2(big + clean_round(), {"max_diff_lines": 10})
        self.assertEqual(state["stage"], "gate2_pending")
        self.assertEqual(state["rounds"], 2)

    def test_model_error_is_honest_and_resumable(self):
        runner, _ = self.start(FailingModel())
        runner.approve("gate1", "amos")
        state = runner.resume()
        self.assertEqual(state["stage"], "building")
        self.assertEqual(state["failure"]["kind"], "model_error")
        self.assertTrue(state["failure"]["resumable"])
        self.assertGreaterEqual(state["attempts"], 1)
        self.assertIn("outage", state["failure"]["error"])
        fresh = Runner(self.target, FakeModel(clean_round()))
        state = fresh.resume()
        self.assertEqual(state["stage"], "gate2_pending")
        self.assertIsNone(state["failure"])


class TestAblation(RunnerCase):
    def test_ablation_completes_sloppy_but_records_it(self):
        config = {"use_contracts": False, "use_gates": False,
                  "use_reviewers": False, "use_ledger": False}
        runner = Runner(self.target, FakeModel([builder({"app.py": SLOPPY})]),
                        config)
        state = runner.start("Build add(a, b).")
        self.assertEqual(state["stage"], "building")
        self.assertEqual(state["approvals"]["gate1"]["status"],
                         "skipped-ablation")
        state = runner.resume()
        self.assertEqual(state["stage"], "gate2_pending")
        self.assertTrue(state["gates_result"]["skipped"])
        self.assertTrue(all(r["skipped"] for r in state["reviewers"]))
        # the floor really differs: full gates block this exact code
        self.assertFalse(gates.check(self.target, tier="production")["passed"])
        proof = json.loads(Path(state["proof"]["json"]).read_text())
        self.assertTrue(all(proof["ablation"].values()))
        state = runner.approve("gate2", "sim-human", simulated=True)
        self.assertEqual(state["stage"], "done")


class TestCli(RunnerCase):
    def run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli_main(argv)
        return code, out.getvalue(), err.getvalue()

    def write_json(self, name, data):
        path = Path(self.tmp.name) / name
        path.write_text(json.dumps(data))
        return str(path)

    def test_cli_run_approve_resume_status_approve(self):
        brief = Path(self.tmp.name) / "brief.md"
        brief.write_text("Build add(a, b).\n")
        contracts_dir = Path(self.tmp.name) / "contracts"
        contracts_dir.mkdir()
        for name, content in contracts().items():
            (contracts_dir / name).write_text(content)
        acceptance_dir = Path(self.tmp.name) / "acceptance"
        (acceptance_dir / "tests").mkdir(parents=True)
        (acceptance_dir / "tests" / "test_app.py").write_text(
            ACCEPTANCE["tests/test_app.py"])
        empty = self.write_json("empty.json", [])
        code, out, _ = self.run_cli(
            ["run", str(self.target), "--brief-file", str(brief),
             "--contracts-dir", str(contracts_dir),
             "--acceptance-dir", str(acceptance_dir),
             "--model", "fake", "--fake-responses", empty])
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(out)["stage"], "gate1_pending")
        self.assertEqual(json.loads(out)["cli_model"]["kind"], "fake")
        code, _, _ = self.run_cli(["approve", str(self.target), "gate1",
                                   "--approver", "amos"])
        self.assertEqual(code, 0)
        responses = self.write_json("responses.json", clean_round())
        code, out, _ = self.run_cli(
            ["resume", str(self.target), "--model", "fake",
             "--fake-responses", responses])
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(out)["stage"], "gate2_pending")
        code, out, _ = self.run_cli(["status", str(self.target)])
        self.assertEqual((code, json.loads(out)["stage"]), (0, "gate2_pending"))
        code, out, _ = self.run_cli(["approve", str(self.target), "gate2",
                                     "--approver", "amos"])
        self.assertEqual((code, json.loads(out)["stage"]), (0, "done"))
        code, _, err = self.run_cli(["approve", str(self.target), "gate2",
                                     "--approver", "builder-agent"])
        self.assertEqual(code, 1)
        self.assertIn("error", err)

    def test_cli_ablation_run_auto_resumes_to_gate2(self):
        responses = self.write_json("responses.json",
                                    [builder({"app.py": SLOPPY})])
        code, out, _ = self.run_cli(
            ["run", str(self.target), "--brief", "Build add(a, b).",
             "--no-contracts", "--no-gates", "--no-reviewers", "--no-ledger",
             "--model", "fake", "--fake-responses", responses])
        self.assertEqual(code, 0, out)
        state = json.loads(out)
        self.assertEqual(state["stage"], "gate2_pending")
        self.assertFalse(state["config"]["use_gates"])
        code, out, _ = self.run_cli(
            ["approve", str(self.target), "gate2", "--approver", "sim-human",
             "--simulated"])
        self.assertEqual((code, json.loads(out)["stage"]), (0, "done"))


if __name__ == "__main__":
    unittest.main()


class TestMissingTestsGate(RunnerCase):
    def test_substantial_change_without_tests_blocks(self):
        big = {"app.py": CLEAN + "\n".join(
            f"def f{i}(x):\n    return x + {i}\n" for i in range(30))}
        responses = [builder(big)] + clean_round(
            {**big, "tests/test_app.py":
             "import unittest\n\n\nclass T(unittest.TestCase):\n"
             "    def test_add(self):\n        self.assertEqual(1, 1)\n"})
        _, state = self.to_gate2(responses)
        self.assertEqual(state["stage"], "gate2_pending", state["findings"])
        self.assertEqual(state["rounds"], 2)
