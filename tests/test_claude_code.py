import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from workflow.claude_code import (ClaudeCodeBuilder, ClaudeCodeError,
                                  build_command, child_env, parse_output)
from workflow.providers import (load_config, resolve_model,
                                validate_provider_model)
from workflow.tui import DokimeSession

FAKE_CLAUDE = '''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
record = os.environ.get("FAKE_CLAUDE_RECORD")
if record:
    with open(record, "a") as fh:
        fh.write(json.dumps({"argv": args,
                             "has_api_key": "ANTHROPIC_API_KEY"
                             in os.environ}) + "\\n")
if args == ["--help"]:
    print("Usage: claude --model <alias|name> e.g. opus, sonnet, "
          "claude-opus-9-9, claude-sonnet-4-5")
    sys.exit(0)
mode = os.environ.get("FAKE_CLAUDE_MODE", "ok")
if mode == "auth":
    print("Error: not logged in. Please run /login", file=sys.stderr)
    sys.exit(1)
if mode == "rate":
    print(json.dumps({"is_error": True, "result": "usage limit "
                      "reached", "session_id": "s1"}))
    sys.exit(1)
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
print(json.dumps({"result": "done", "session_id": "sess-123",
                  "num_turns": 3, "total_cost_usd": 0.0123,
                  "is_error": False,
                  "usage": {"input_tokens": 10,
                            "output_tokens": 5}}))
'''


def make_fake_claude(root):
    bindir = Path(root) / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    fake = bindir / "claude"
    fake.write_text(FAKE_CLAUDE)
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    return bindir


def session_with_fake(root, answers, extra_env=None, **kw):
    bindir = make_fake_claude(root)
    environ = {"PATH": f"{bindir}:{os.environ['PATH']}",
               "HOME": str(Path(root) / "home"),
               "FAKE_CLAUDE_RECORD": str(Path(root) / "record.jsonl"),
               "ANTHROPIC_API_KEY": "test-value-must-not-reach-child"}
    environ.update(extra_env or {})
    out = []
    answers = iter(answers)
    session = DokimeSession(
        Path(root) / "ws", input_fn=lambda prompt="": next(answers),
        output_fn=out.append, environ=environ, is_tty=False,
        approver="tester", **kw)
    (Path(root) / "ws").mkdir(exist_ok=True)
    return session, out, environ


class CommandAndParseTest(unittest.TestCase):
    def test_command_construction(self):
        argv = build_command("/bin/claude", "do it", "ask", "opus")
        self.assertEqual(argv[:3], ["/bin/claude", "-p", "do it"])
        self.assertIn("--output-format", argv)
        self.assertEqual(argv[argv.index("--output-format") + 1], "json")
        self.assertEqual(
            argv[argv.index("--permission-mode") + 1], "acceptEdits")
        self.assertEqual(argv[argv.index("--model") + 1], "opus")
        self.assertNotIn("--bare", argv)  # would skip subscription login
        self.assertNotIn("bypassPermissions", argv)
        auto = build_command("/bin/claude", "x", "auto", "sonnet",
                             resume_session="s9")
        self.assertEqual(auto[auto.index("--permission-mode") + 1],
                         "auto")
        self.assertEqual(auto[auto.index("--resume") + 1], "s9")

    def test_child_env_strips_api_keys(self):
        env = child_env({"ANTHROPIC_API_KEY": "k",
                         "ANTHROPIC_AUTH_TOKEN": "t", "PATH": "/bin"})
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        self.assertNotIn("ANTHROPIC_AUTH_TOKEN", env)
        self.assertEqual(env["PATH"], "/bin")

    def test_parse_success_auth_rate(self):
        parsed = parse_output(json.dumps(
            {"result": "ok", "session_id": "s", "num_turns": 2,
             "total_cost_usd": 0.5}), "", 0)
        self.assertEqual(parsed["session_id"], "s")
        self.assertEqual(parsed["cost_usd"], 0.5)
        with self.assertRaises(ClaudeCodeError) as ctx:
            parse_output("", "not logged in, please run /login", 1)
        self.assertEqual(ctx.exception.kind, "auth")
        with self.assertRaises(ClaudeCodeError) as ctx:
            parse_output(json.dumps(
                {"is_error": True, "result": "rate limit"}), "", 1)
        self.assertEqual(ctx.exception.kind, "rate_limit")


class ProviderModelSplitTest(unittest.TestCase):
    def test_validation(self):
        self.assertIsNone(validate_provider_model("claude-code", "opus"))
        self.assertIsNone(validate_provider_model(
            "claude-code", "claude-sonnet-4-5"))
        self.assertIn("not available", validate_provider_model(
            "anthropic", "sonnet"))
        self.assertIn("provider, not a model",
                      validate_provider_model(None, "claude-code"))
        self.assertIn("unknown provider",
                      validate_provider_model("bogus", "x"))

    def test_resolve_missing_binary_guided(self):
        model, label, hint = resolve_model(
            {"PATH": "/nonexistent"}, provider_name="claude-code",
            model_name="sonnet")
        self.assertIsNone(model)
        self.assertIn("sign in", hint)
        self.assertIn("/connect anthropic", hint)

    def test_connect_then_model_persists(self):
        with tempfile.TemporaryDirectory() as td:
            session, out, environ = session_with_fake(td, [])
            session.dispatch("/connect")
            session.dispatch("/connect claude-code")
            session.dispatch("/model")
            session.dispatch("/model opus")
            session.dispatch("/model list opus")
            session.dispatch("/model claude-opus-9-9")  # custom id
            session.dispatch("/model opus")
            session.dispatch("/doctor")
            text = "\n".join(out)
            self.assertIn("Claude Code (Pro/Max subscription)", text)
            self.assertIn("connected:", text)
            self.assertIn("model opus", text)
            self.assertIn("claude-opus-9-9", text)  # from --help
            self.assertIn("documented aliases", text)
            self.assertIn("any custom model string", text)
            self.assertIn("claude-code=ready", text)
            self.assertEqual(session.provider, "claude-code")
            self.assertEqual(session.model_name, "opus")
            saved = load_config(environ)
            self.assertEqual(saved, {"provider": "claude-code",
                                     "model": "opus"})
            # fresh session loads persisted choice
            again, _out, _env = session_with_fake(td, [])
            self.assertEqual(again.provider, "claude-code")
            self.assertEqual(again.model_name, "opus")

    def test_model_without_connect_guides(self):
        with tempfile.TemporaryDirectory() as td:
            session, out, _env = session_with_fake(td, [])
            session.dispatch("/model sonnet")
            self.assertIn("/connect first", "\n".join(out))


class FakeClaudeEndToEndTest(unittest.TestCase):
    def test_full_flow_gates_proof_gate2(self):
        with tempfile.TemporaryDirectory() as td:
            session, out, _env = session_with_fake(
                td, ["y", "y"], provider="claude-code",
                model_name="haiku")
            session.run_task("add greet")
            text = "\n".join(out)
            self.assertIn("Gate 2 approved", text)
            self.assertEqual(session.session["stage"], "done")
            self.assertEqual(
                session.session["claude_code_session_id"], "sess-123")
            self.assertAlmostEqual(session.cost_usd, 0.0123)
            record = [json.loads(line) for line in
                      (Path(td) / "record.jsonl").read_text().splitlines()]
            argv = record[0]["argv"]
            self.assertEqual(argv[argv.index("--model") + 1], "haiku")
            self.assertFalse(record[0]["has_api_key"])
            proof = json.loads((Path(td) / "ws" / ".workflow" / "proof"
                                / "proof-bundle.json").read_text())
            self.assertEqual(proof["kind"], "claude-code-provider")
            self.assertEqual(proof["claude_code_session_id"], "sess-123")
            self.assertTrue((Path(td) / "ws" / "app.py").exists())

    def test_auth_error_guided_and_gate2_still_asks(self):
        with tempfile.TemporaryDirectory() as td:
            session, out, _env = session_with_fake(
                td, ["y", "n", "auth failed"],
                extra_env={"FAKE_CLAUDE_MODE": "auth"},
                provider="claude-code", model_name="sonnet")
            session.run_task("add greet")
            text = "\n".join(out)
            self.assertIn("not signed in", text)
            self.assertIn("Gate 2", text)
            self.assertEqual(session.session["stage"], "rejected")

    def test_missing_binary_no_build(self):
        with tempfile.TemporaryDirectory() as td:
            out = []
            answers = iter(["y"])
            session = DokimeSession(
                td, input_fn=lambda prompt="": next(answers),
                output_fn=out.append,
                environ={"PATH": "/nonexistent",
                         "HOME": str(Path(td) / "home")},
                is_tty=False, approver="tester",
                provider="claude-code", model_name="sonnet")
            session.run_task("add greet")
            text = "\n".join(out)
            self.assertIn("not found", text)
            self.assertEqual(session.session["stage"], "gate1_pending")

    def test_timeout(self):
        def slow(argv, root, environ, timeout):
            raise ClaudeCodeError("timed out", "timeout")
        with tempfile.TemporaryDirectory() as td:
            bindir = make_fake_claude(td)
            builder = ClaudeCodeBuilder(
                td, environ={"PATH": str(bindir)}, runner=slow)
            result = builder.run("task", "contract")
            self.assertEqual(result["stage"], "failed")
            self.assertIn("timed out", result["error"])


if __name__ == "__main__":
    unittest.main()
