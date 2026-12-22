"""Builder-output parsing + function-test discovery tests (split for size)."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


class TestBuilderPathParsing(unittest.TestCase):
    def test_language_prefix_fence_maps_to_existing_file(self):
        from workflow.runner_support import parse_builder_files
        text = "```python/auth_tokens.py\nX = 1\n```"
        files, _ = parse_builder_files(text, ["auth_tokens.py"])
        self.assertEqual(list(files), ["auth_tokens.py"])

    def test_invented_dir_remapped_by_unique_basename(self):
        from workflow.runner_support import parse_builder_files
        text = "```src/app.py\nX = 1\n```"
        files, _ = parse_builder_files(text, ["app.py", "util.py"])
        self.assertEqual(list(files), ["app.py"])


class TestFunctionTestDiscovery(unittest.TestCase):
    def test_pytest_style_tests_are_executed(self):
        # Run7 regression: pytest-style tests, no pytest installed,
        # must execute via stdlib function runner, not missing-tests.
        import tempfile
        from pathlib import Path
        from workflow.model import FakeModel
        from workflow.runner import Runner
        with tempfile.TemporaryDirectory() as td:
            target = Path(td)
            (target / "tests").mkdir()
            (target / "mod.py").write_text("def add(a, b):\n    return a + b\n")
            (target / "tests" / "test_mod.py").write_text(
                "from mod import add\n\ndef test_add():\n    assert add(1, 2) == 3\n")
            runner = Runner(target, model=FakeModel([]),
                            config={"use_gates": True})
            state = {"diff_lines": 200}
            findings = runner._run_tests(state, runner._jail((".workflow/",)))
            self.assertEqual(findings, [])
            self.assertEqual(state["tests_result"]["exit_code"], 0)
