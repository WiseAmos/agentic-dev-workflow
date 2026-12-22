import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from workflow.model import (ChatResult, FakeModel, ModelError, NimModel,  # noqa: E402
                            OpenAICompatibleModel, parse_json_content)
from workflow.tools import Jail, JailError  # noqa: E402

MSG = [{"role": "user", "content": "hi"}]
NO_SLEEP = lambda _s: None  # noqa: E731


class TestFakeModel(unittest.TestCase):
    def test_str_dict_callable_and_calls_recorded(self):
        fake = FakeModel(["one", {"content": "two", "usage": {"t": 3}},
                          lambda msgs: "echo:" + msgs[0]["content"]])
        self.assertEqual(fake.chat(MSG).content, "one")
        second = fake.chat(MSG)
        self.assertEqual((second.content, second.usage), ("two", {"t": 3}))
        self.assertEqual(fake.chat(MSG).content, "echo:hi")
        self.assertEqual(len(fake.calls), 3)
        self.assertEqual(fake.calls[0], MSG)
        self.assertEqual(second.model, "fake-scripted")

    def test_exhausted_raises_model_error(self):
        fake = FakeModel([])
        with self.assertRaises(ModelError):
            fake.chat(MSG)

    def test_dict_without_content_serialised(self):
        result = FakeModel([{"plan": ["a"]}]).chat(MSG)
        self.assertEqual(json.loads(result.content), {"plan": ["a"]})

    def test_bad_messages_rejected(self):
        with self.assertRaises(ModelError):
            FakeModel(["x"]).chat([])


class TestParseJson(unittest.TestCase):
    def test_plain_fenced_and_prose(self):
        self.assertEqual(parse_json_content('{"a": 1}'), {"a": 1})
        fenced = "```json\n{\"a\": {\"b\": [1, 2]}}\n```"
        self.assertEqual(parse_json_content(fenced), {"a": {"b": [1, 2]}})
        prose = 'Here is the plan {not json} then {"a": 1} done.'
        self.assertEqual(parse_json_content(prose), {"a": 1})

    def test_no_object_raises(self):
        for bad in ("", "no json here", "[1, 2]", "{broken"):
            with self.assertRaises(ModelError):
                parse_json_content(bad)


def sse(*chunks):
    lines = ["data: " + json.dumps(c) for c in chunks]
    return "\n".join(lines + ["data: [DONE]", ""])


class TestNimModel(unittest.TestCase):
    def test_mocked_sse_payload_and_parse(self):
        seen = {}

        def runner(argv, stdin, timeout):
            seen.update(argv=argv, payload=json.loads(stdin), timeout=timeout)
            body = sse(
                {"model": "m1", "choices": [{"delta": {"content": "hel"}}]},
                {"choices": [{"delta": {"content": "lo"}}],
                 "usage": {"total_tokens": 9}},
                {"choices": [{"message": {"content": "!"}}]})
            return 0, body, "timing noise"

        model = NimModel(model="m1", helper="/x/nim.py", timeout=33,
                         _runner=runner, _sleep=NO_SLEEP)
        result = model.chat(MSG, temperature=0.1, max_tokens=50)
        self.assertEqual(result.content, "hello!")
        self.assertEqual(result.usage, {"total_tokens": 9})
        self.assertEqual(seen["argv"][1:], ["/x/nim.py", "chat-stream"])
        self.assertEqual(seen["timeout"], 33)
        payload = seen["payload"]
        self.assertEqual(payload["chat_template_kwargs"],
                         {"enable_thinking": False})
        self.assertEqual((payload["temperature"], payload["max_tokens"]),
                         (0.1, 50))
        self.assertNotIn("Authorization", json.dumps(payload))

    def test_retry_then_success_on_nonzero(self):
        attempts = []

        def runner(argv, stdin, timeout):
            attempts.append(1)
            if len(attempts) == 1:
                return 1, "", "rate limited"
            return 0, sse({"choices": [{"delta": {"content": "ok"}}]}), ""

        model = NimModel(retries=1, _runner=runner, _sleep=NO_SLEEP)
        self.assertEqual(model.chat(MSG).content, "ok")
        self.assertEqual(len(attempts), 2)

    def test_timeout_retries_then_model_error(self):
        attempts, sleeps = [], []

        def runner(argv, stdin, timeout):
            attempts.append(1)
            raise subprocess.TimeoutExpired(argv, timeout)

        model = NimModel(timeout=5, retries=1, _runner=runner,
                         _sleep=sleeps.append)
        with self.assertRaises(ModelError) as ctx:
            model.chat(MSG)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(len(sleeps), 1)
        self.assertIn("timed out", str(ctx.exception))

    def test_empty_content_is_error_after_retries(self):
        model = NimModel(retries=0, _sleep=NO_SLEEP,
                         _runner=lambda a, s, t: (0, sse({"choices": []}), ""))
        with self.assertRaises(ModelError):
            model.chat(MSG)


class TestOpenAICompatible(unittest.TestCase):
    def _model(self, transport, **kw):
        kw.setdefault("_sleep", NO_SLEEP)
        return OpenAICompatibleModel("https://example.test/v1/", "m2",
                                     _transport=transport, **kw)

    def test_mocked_transport_auth_and_parse(self):
        seen = {}

        def transport(url, headers, body, timeout):
            seen.update(url=url, headers=headers, body=json.loads(body))
            reply = {"model": "m2", "usage": {"total_tokens": 4},
                     "choices": [{"message": {"content": "answer"}}]}
            return 200, json.dumps(reply).encode()

        model = self._model(transport, key_provider=lambda: "test-key-123")
        result = model.chat(MSG, max_tokens=10)
        self.assertIsInstance(result, ChatResult)
        self.assertEqual(result.content, "answer")
        self.assertEqual(result.usage, {"total_tokens": 4})
        self.assertEqual(seen["url"], "https://example.test/v1/chat/completions")
        self.assertEqual(seen["headers"]["Authorization"], "Bearer test-key-123")
        self.assertFalse(hasattr(model, "api_key"))

    def test_no_auth_header_without_provider_key(self):
        seen = {}

        def transport(url, headers, body, timeout):
            seen.update(headers)
            reply = {"choices": [{"message": {"content": "x"}}]}
            return 200, json.dumps(reply).encode()

        self._model(transport).chat(MSG)
        self.assertNotIn("Authorization", seen)

    def test_429_retried_400_not_and_key_scrubbed(self):
        calls = []

        def flaky(url, headers, body, timeout):
            calls.append(1)
            if len(calls) == 1:
                return 429, b"slow down"
            reply = {"choices": [{"message": {"content": "ok"}}]}
            return 200, json.dumps(reply).encode()

        model = self._model(flaky, retries=1)
        self.assertEqual(model.chat(MSG).content, "ok")
        self.assertEqual(len(calls), 2)

        bad = self._model(lambda u, h, b, t: (400, b"bad test-key-123"),
                          retries=3, key_provider=lambda: "test-key-123")
        with self.assertRaises(ModelError) as ctx:
            bad.chat(MSG)
        self.assertNotIn("test-key-123", str(ctx.exception))

    def test_timeout_retried_then_error(self):
        calls = []

        def transport(url, headers, body, timeout):
            calls.append(1)
            raise TimeoutError("timed out")

        with self.assertRaises(ModelError):
            self._model(transport, retries=1).chat(MSG)
        self.assertEqual(len(calls), 2)


class TestJailPaths(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "proj"
        self.jail = Jail(self.root, locked_prefixes=("tests", "contract.md"))

    def test_write_read_exists_list_snapshot_diff(self):
        self.jail.write("src/app.py", "x = 1\ny = 2\n")
        self.assertEqual(self.jail.read("src/app.py"), "x = 1\ny = 2\n")
        self.assertTrue(self.jail.exists("src/app.py"))
        self.assertFalse(self.jail.exists("src/missing.py"))
        self.assertEqual(self.jail.list_files(), ["src/app.py"])
        self.assertEqual(self.jail.count_lines("src/app.py"), 2)
        before = self.jail.snapshot()
        self.jail.write("src/app.py", "x = 1\ny = 2\nz = 3\n")
        self.jail.write("new.py", "a = 1\n")
        self.assertEqual(self.jail.changed_files(before),
                         ["new.py", "src/app.py"])
        self.assertEqual(self.jail.diff_lines(before), 4)

    def test_escape_attempts_denied(self):
        for rel in ("../evil.py", "a/../../evil.py", "/etc/passwd",
                    "..\\evil.py"):
            with self.assertRaises(JailError, msg=rel):
                self.jail.write(rel, "x")
            with self.assertRaises(JailError, msg=rel):
                self.jail.read(rel)

    def test_symlink_escape_denied(self):
        outside = Path(self.tmp.name) / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("s")
        (self.root / "link").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(JailError):
            self.jail.read("link/secret.txt")
        with self.assertRaises(JailError):
            self.jail.write("link/new.txt", "x")
        self.assertNotIn("link/secret.txt", self.jail.list_files())

    def test_locked_prefix_write_denied_read_allowed(self):
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_a.py").write_text("t = 1\n")
        self.assertEqual(self.jail.read("tests/test_a.py"), "t = 1\n")
        for rel in ("tests/test_a.py", "tests/new.py", "contract.md"):
            with self.assertRaises(JailError, msg=rel):
                self.jail.write(rel, "x")
        self.jail.write("tests2/ok.py", "x = 1\n")  # prefix, not substring


class TestJailRun(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.jail = Jail(Path(self.tmp.name) / "proj")

    def test_allowlist_denials(self):
        for argv in (["rm", "-rf", "."], ["python3", "-c", "x=1"],
                     ["python3", "-Bc", "x=1"], ["git", "push"],
                     ["git", "diff", "--output=/tmp/x"], ["sh", "-c", "ls"],
                     "python3 -m unittest", ["python3", "-m", "pip", "list"],
                     ["pytest", "-p", "evil_plugin"]):
            with self.assertRaises(JailError, msg=str(argv)):
                self.jail.run(argv)

    def test_unittest_allowed(self):
        self.jail.write("test_ok.py",
                        "import unittest\n\n\n"
                        "class T(unittest.TestCase):\n"
                        "    def test_ok(self):\n"
                        "        self.assertEqual(1, 1)\n")
        result = self.jail.run(["python3", "-m", "unittest", "-v"])
        self.assertEqual(result["exit_code"], 0, result)
        self.assertFalse(result["timed_out"])

    def test_script_run_and_env_secret_not_passed(self):
        script = ("import os\n"
                  "print('SECRET=' + os.environ.get('FAKE_SECRET', 'absent'))\n"
                  "print('PATHSET=' + str(bool(os.environ.get('PATH'))))\n")
        self.jail.write("check_env.py", script)
        with mock.patch.dict(os.environ, {"FAKE_SECRET": "should-not-pass"}):
            result = self.jail.run(["python3", "check_env.py"])
        self.assertEqual(result["exit_code"], 0, result)
        self.assertIn("SECRET=absent", result["stdout_tail"])
        self.assertNotIn("should-not-pass", result["stdout_tail"])
        self.assertIn("PATHSET=True", result["stdout_tail"])

    def test_timeout_returns_dict_not_raise(self):
        self.jail.write("slow.py", "import time\ntime.sleep(5)\n")
        result = self.jail.run(["python3", "slow.py"], timeout=1)
        self.assertTrue(result["timed_out"])
        self.assertIsNone(result["exit_code"])

    def test_git_status_allowed_in_repo(self):
        result = self.jail.run(["git", "status", "--porcelain"])
        self.assertIn("exit_code", result)  # not a repo: nonzero is fine
        self.assertFalse(result["timed_out"])


if __name__ == "__main__":
    unittest.main()


class TestOpenRouterModel(unittest.TestCase):
    def test_cost_from_usage_and_budget_stop(self):
        from workflow.model import BudgetTracker, OpenRouterModel
        budget = BudgetTracker(cap_usd=0.001)
        def runner(argv, stdin, timeout):
            payload = json.loads(stdin)
            assert payload["stream_options"] == {"include_usage": True}
            body = sse({"model": "qwen/qwen4-35b-a3b",
                        "choices": [{"delta": {"content": "ok"}}]},
                       {"choices": [], "usage": {"prompt_tokens": 1000,
                        "completion_tokens": 500, "cost": 0.0002}})
            return 0, body, ""
        m = OpenRouterModel(_runner=runner, _sleep=NO_SLEEP, budget=budget)
        r = m.chat(MSG)
        self.assertEqual(r.content, "ok")
        self.assertAlmostEqual(budget.spent_usd, 0.0002)
        self.assertEqual(budget.calls, 1)
        budget.spent_usd = 0.001
        with self.assertRaises(ModelError):
            m.chat(MSG)

    def test_cost_from_pricing_when_no_cost_field(self):
        from workflow.model import BudgetTracker, OpenRouterModel
        budget = BudgetTracker(cap_usd=2.0)
        def runner(argv, stdin, timeout):
            body = sse({"choices": [{"delta": {"content": "x"}}]},
                       {"choices": [], "usage": {"prompt_tokens": 1000000,
                        "completion_tokens": 1000000}})
            return 0, body, ""
        m = OpenRouterModel(_runner=runner, _sleep=NO_SLEEP, budget=budget)
        m.chat(MSG)
        self.assertAlmostEqual(budget.spent_usd, 0.17, places=6)
