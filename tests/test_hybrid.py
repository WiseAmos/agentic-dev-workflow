"""Hybrid shell-loop tests: parsing, jail, budget, repair, checkpoint.

FakeModel proves plumbing only. Jail tests run real bubblewrap when
available and are skipped (labelled) otherwise.
"""
import json
import tempfile
import time
import unittest
from pathlib import Path

from workflow.hybrid import (HybridConfig, HybridRunner,
                             _findings_signature, parse_step)
from workflow.model import FakeModel, ModelError
from workflow.shell_jail import build_bwrap_argv, bwrap_available, run_jailed

WRITE_IMPL = """```bash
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


class TestParseStep(unittest.TestCase):
    def test_bash_fence(self):
        self.assertEqual(parse_step("```bash\nls -la\n```"),
                         ("command", "ls -la"))

    def test_plain_fence_and_prose_around(self):
        kind, cmd = parse_step("doing it\n```\necho hi\n```\ndone")
        self.assertEqual((kind, cmd), ("command", "echo hi"))

    def test_submit_variants(self):
        self.assertEqual(parse_step("SUBMIT")[0], "submit")
        self.assertEqual(parse_step("all done\nSUBMIT")[0], "submit")
        self.assertEqual(parse_step("```bash\nSUBMIT\n```")[0], "submit")

    def test_invalid(self):
        self.assertEqual(parse_step("just prose, no command")[0],
                         "invalid")
        self.assertEqual(parse_step("")[0], "invalid")
        self.assertEqual(parse_step("```bash\n\n```")[0], "invalid")


class TestFindingsSignature(unittest.TestCase):
    def test_test_output_distinguishes_rounds(self):
        findings = [{"gate": "tests", "file": ".",
                     "message": "tests failed exit=1"}]
        sig_a = _findings_signature(findings,
                                    {"output_tail": "FAIL test_a"})
        sig_b = _findings_signature(findings,
                                    {"output_tail": "FAIL test_b"})
        self.assertNotEqual(sig_a, sig_b)
        self.assertEqual(sig_a, _findings_signature(
            findings, {"output_tail": "FAIL test_a"}))


class TestJailArgv(unittest.TestCase):
    def test_argv_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            argv = build_bwrap_argv(tmp, "ls")
            joined = " ".join(argv)
            self.assertIn("--unshare-net", argv)
            self.assertIn("--clearenv", argv)
            self.assertIn("--tmpfs /work/.workflow", joined)
            self.assertIn(f"--bind {Path(tmp).resolve()} /work", joined)
            self.assertNotIn(str(Path.home()), joined)
            self.assertEqual(argv[-3:], ["/bin/bash", "-c",
                                         argv[-1]])
            self.assertTrue(argv[-1].endswith("ls"))

    def test_fallback_rejects_shell_syntax(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_jailed(tmp, "ls; cat /etc/passwd",
                                _which=lambda name: None)
            self.assertEqual(result["exit_code"], 126)
            self.assertEqual(result["jail"], "allowlist-fallback")

    def test_empty_and_bad_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(run_jailed(tmp, "  ")["exit_code"], 126)
            with self.assertRaises(ValueError):
                run_jailed(tmp, "ls", timeout=0)


@unittest.skipUnless(bwrap_available(), "bubblewrap not available")
class TestJailReal(unittest.TestCase):
    def test_workspace_write_and_host_hidden(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".workflow").mkdir()
            (root / ".workflow" / "secret.txt").write_text("hidden")
            result = run_jailed(
                root, "echo hi > out.txt; ls .workflow; "
                      "cat .workflow/secret.txt; ls /home")
            self.assertEqual((root / "out.txt").read_text().strip(), "hi")
            self.assertNotIn("hidden", result["output"])
            self.assertNotEqual(result["exit_code"], 0)

    def test_no_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_jailed(
                tmp, "python3 -c \"import socket; "
                     "socket.create_connection(('1.1.1.1', 80), "
                     "timeout=2)\"", timeout=10)
            self.assertNotEqual(result["exit_code"], 0)

    def test_timeout_kills_process_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            started = time.monotonic()
            result = run_jailed(
                tmp, "(sleep 2; echo late > late.txt) & sleep 30",
                timeout=0.5)
            self.assertTrue(result["timed_out"])
            self.assertLess(time.monotonic() - started, 5)
            time.sleep(2.5)
            self.assertFalse((Path(tmp) / "late.txt").exists())

    def test_output_capped(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_jailed(
                tmp, "python3 -c \"print('x' * 200000)\"",
                max_output=4000)
            self.assertTrue(result["truncated"])
            self.assertLess(len(result["output"]), 5000)


class TestHybridLoop(unittest.TestCase):
    def _run(self, responses, config=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "calc.py").write_text("def add(a, b):\n    return 0\n")
        runner = HybridRunner(root, model=FakeModel(responses),
                              config=config or HybridConfig(),
                              contracts={"intake.md": "approved"})
        return root, runner.run("Implement add(a, b).")

    def test_happy_path_proof_and_trace(self):
        root, result = self._run([WRITE_IMPL, "SUBMIT"])
        self.assertEqual(result["stage"], "done")
        self.assertEqual(result["model_calls"], 2)
        self.assertTrue(result["tests"]["executed"])
        self.assertTrue(Path(result["proof"]["json"]).exists())
        trace = json.loads(
            (root / ".workflow" / "hybrid-trace.json").read_text())
        self.assertEqual([t["kind"] for t in trace],
                         ["command", "submit"])

    def test_step_budget_exhausted_still_gated(self):
        config = HybridConfig(max_steps=2, repair_rounds=0)
        _root, result = self._run(
            ["```bash\necho one\n```", "```bash\necho two\n```",
             "SUBMIT"], config)
        self.assertEqual(result["model_calls"], 2)
        self.assertFalse(result["submitted"])
        self.assertEqual(result["stage"], "failed")  # missing tests

    def test_invalid_reply_counts_as_step(self):
        config = HybridConfig(max_steps=1, repair_rounds=0)
        _root, result = self._run(["no command here", "SUBMIT"], config)
        self.assertEqual(result["model_calls"], 1)
        self.assertEqual(result["steps_used"], 1)

    def test_repair_round_fixes_gate_finding(self):
        bad = WRITE_IMPL.replace("return a + b",
                                 "try:\n        return a + b\n"
                                 "    except Exception:\n        pass")
        fix = ("```bash\ncat > calc.py <<'EOF'\ndef add(a, b):\n"
               "    return a + b\nEOF\n"
               "python3 -m unittest discover -s tests\n```")
        _root, result = self._run([bad, "SUBMIT", fix, "SUBMIT"])
        self.assertEqual(result["repair_rounds_used"], 1)
        self.assertEqual(result["stage"], "done")
        self.assertEqual(result["findings"], [])

    def test_best_checkpoint_restored_when_repair_degrades(self):
        # Round 1: tests pass but swallowed-error blocks. Repair
        # breaks the tests; best (test-passing) round must return.
        bad = WRITE_IMPL.replace("return a + b",
                                 "try:\n        return a + b\n"
                                 "    except Exception:\n        pass")
        break_it = ("```bash\ncat > calc.py <<'EOF'\ndef add(a, b):\n"
                    "    return 999\nEOF\n```")
        config = HybridConfig(repair_rounds=1)
        root, result = self._run([bad, "SUBMIT", break_it, "SUBMIT"],
                                 config)
        self.assertIn("except Exception",
                      (root / "calc.py").read_text())
        self.assertEqual(result["tests"]["exit_code"], 0)

    def test_model_error_recorded_not_raised(self):
        class Boom:
            name = "boom"

            def chat(self, messages, temperature=0.2, max_tokens=None):
                raise ModelError("budget cap reached")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "calc.py").write_text("x = 1\n")
            result = HybridRunner(root, model=Boom()).run("brief")
            self.assertEqual(result["stage"], "failed")
            self.assertIn("budget cap", result["error"])
            self.assertTrue(Path(result["proof"]["md"]).exists())


if __name__ == "__main__":
    unittest.main()
