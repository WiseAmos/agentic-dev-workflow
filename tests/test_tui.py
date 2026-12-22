import json
import tempfile
import unittest
from pathlib import Path

from workflow.inspect import inspect_workspace
from workflow.tui import DokimeSession, parse_command, resolve_model


def scripted_session(root, answers, **kw):
    out = []
    answers = iter(answers)
    session = DokimeSession(
        root, input_fn=lambda prompt="": next(answers),
        output_fn=out.append, environ={}, is_tty=False,
        approver="tester", **kw)
    return session, out


def fake_result(task, contract, session):
    session.calls += 2
    proof = Path(session.root) / ".workflow" / "proof"
    proof.mkdir(parents=True, exist_ok=True)
    (proof / "proof-bundle.md").write_text("# Proof bundle\n- ok\n")
    return {"stage": "done", "model_calls": 2, "cost_usd": 0.001,
            "gates": {"blocking": 0, "tier": "app"},
            "tests": {"exit_code": 0}, "changed_files": ["app.py"],
            "proof": {"md": str(proof / "proof-bundle.md")}, "error": None}


class InspectTest(unittest.TestCase):
    def test_empty_workspace(self):
        with tempfile.TemporaryDirectory() as td:
            info = inspect_workspace(td)
            self.assertTrue(info["empty"])
            self.assertEqual(info["file_count"], 0)

    def test_existing_workspace_detects_stack_tests_contracts(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "app.py").write_text("def f():\n    return 1\n")
            (root / "pyproject.toml").write_text("[project]\nname='x'\n")
            (root / "tests").mkdir()
            (root / "tests" / "test_app.py").write_text(
                "import unittest\n")
            info = inspect_workspace(td)
            self.assertFalse(info["empty"])
            self.assertIn("Python", [x["name"] for x in info["languages"]])
            self.assertEqual(info["tests"]["guessed_cmd"],
                             "python3 -m unittest discover -s tests")
            self.assertFalse(info["contracts"]["present"])
            self.assertIsNotNone(info["gates"])
            # inspection is read-only
            self.assertFalse((root / ".workflow").exists())


class ParseCommandTest(unittest.TestCase):
    def test_slash_and_plain(self):
        self.assertEqual(parse_command("/check production"),
                         ("/check", "production"))
        self.assertEqual(parse_command("/HELP"), ("/help", ""))
        self.assertIsNone(parse_command("fix the login bug"))
        self.assertIsNone(parse_command(""))


class SessionFlowTest(unittest.TestCase):
    def test_gate_flow_approve_both(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "app.py").write_text("x = 1\n")
            session, out = scripted_session(
                td, ["y", "y"], builder_fn=fake_result)
            session.run_task("add a health endpoint")
            text = "\n".join(out)
            self.assertIn("Gate 1", text)
            self.assertIn("Gate 2", text)
            self.assertIn("Gate 2 approved", text)
            state = json.loads((Path(td) / ".workflow"
                                / "dokime-session.json").read_text())
            self.assertEqual(state["stage"], "done")
            self.assertEqual(state["gate2_approved_by"], "tester")
            contract = (Path(td) / ".workflow"
                        / "task-contract.md").read_text()
            self.assertIn("Status: APPROVED by tester", contract)

    def test_gate1_rejection_writes_ledger_no_build(self):
        with tempfile.TemporaryDirectory() as td:
            built = []
            session, out = scripted_session(
                td, ["n", "scope too big"],
                builder_fn=lambda *a: built.append(1))
            session.run_task("rewrite everything")
            self.assertEqual(built, [])
            ledger = json.loads((Path(td) / ".workflow"
                                 / "refusal-ledger.json").read_text())
            self.assertEqual(ledger[0]["category"], "gate1-rejection")

    def test_empty_startup_offers_scaffold(self):
        with tempfile.TemporaryDirectory() as td:
            session, out = scripted_session(td, ["y", "/exit"])
            self.assertEqual(session.repl(), 0)
            self.assertTrue((Path(td) / ".workflow").is_dir())
            self.assertIn("is empty", "\n".join(out))

    def test_non_tty_repl_slash_commands_and_eof(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "app.py").write_text("x = 1\n")
            session, out = scripted_session(
                td, ["/help", "/status", "/check", "/cost", "/model",
                     "/bogus", "/exit"])
            self.assertEqual(session.repl(), 0)
            text = "\n".join(out)
            self.assertIn("/check", text)
            self.assertIn("unknown command /bogus", text)
            self.assertNotIn("\033[", text)  # no ANSI when not a tty

    def test_ctrl_c_during_build_saves_resume_state(self):
        def interrupting(task, contract, session):
            raise KeyboardInterrupt
        with tempfile.TemporaryDirectory() as td:
            session, out = scripted_session(td, ["y"],
                                            builder_fn=interrupting)
            session.run_task("long task")
            state = json.loads((Path(td) / ".workflow"
                                / "dokime-session.json").read_text())
            self.assertEqual(state["stage"], "interrupted")
            self.assertIn("/resume", "\n".join(out))

    def test_model_resolution_never_exposes_key(self):
        model, label, hint = resolve_model(
            {"OPENAI_API_KEY": "sk-secret-value"})
        self.assertIsNotNone(model)
        self.assertNotIn("sk-secret-value", label)
        model, label, hint = resolve_model({})
        self.assertIsNone(model)
        self.assertIn("OPENAI_API_KEY", hint)
        model, label, _ = resolve_model({}, demo=True)
        self.assertIn("DEMO", label)


if __name__ == "__main__":
    unittest.main()


class SessionsAndClaudeTest(unittest.TestCase):
    def test_sessions_new_resume_rename_history(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "app.py").write_text("x = 1\n")
            session, out = scripted_session(
                td, ["/rename auth-work", "/new second", "/sessions",
                     "/resume auth-work", "/history", "/exit"],
                builder_fn=fake_result)
            self.assertEqual(session.repl(), 0)
            text = "\n".join(out)
            self.assertIn("auth-work", text)
            self.assertIn("resumed session", text)
            self.assertEqual(len(session.store.list()), 2)
            # --continue equivalent: fresh object loads latest/current
            again, _ = scripted_session(td, [], continue_session=True)
            self.assertEqual(again.session["name"], "auth-work")

    def test_undo_restores_checkpoint(self):
        def destructive(task, contract, session):
            (Path(session.root) / "app.py").write_text("broken = True\n")
            (Path(session.root) / "junk.py").write_text("junk = 1\n")
            return fake_result(task, contract, session)
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "app.py").write_text("x = 1\n")
            session, out = scripted_session(
                td, ["y", "y", "y"], builder_fn=destructive)
            session.run_task("change app")
            session.dispatch("/undo")  # consumes the y answer
            self.assertEqual((Path(td) / "app.py").read_text(), "x = 1\n")
            self.assertFalse((Path(td) / "junk.py").exists())

    def test_plan_mode_and_auto_permissions_never_skip_gate2(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "app.py").write_text("x = 1\n")
            built = []
            session, out = scripted_session(
                td, ["y"], builder_fn=lambda *a: built.append(1))
            session.dispatch("/plan")
            session.run_task("plan only please")
            self.assertEqual(built, [])
            self.assertEqual(session.session["stage"], "planned")
            session.dispatch("/plan")
            session.dispatch("/permissions auto")
            session2_answers = iter(["n", "not good enough"])
            session.input = lambda prompt="": next(session2_answers)
            session.builder_fn = fake_result
            session.run_task("build it")  # Gate1 auto, Gate2 asks -> n
            self.assertEqual(session.session["stage"], "rejected")

    def test_mentions_included_in_contract(self):
        from workflow.tui import parse_mentions
        self.assertEqual(parse_mentions("fix @app.py and @tests/t.py"),
                         ["app.py", "tests/t.py"])
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "app.py").write_text("SECRET_MARKER = 1\n")
            session, out = scripted_session(
                td, ["y", "y"], builder_fn=fake_result)
            session.run_task("explain @app.py")
            contract = (Path(td) / ".workflow"
                        / "task-contract.md").read_text()
            self.assertIn("SECRET_MARKER", contract)

    def test_anthropic_adapter_mocked_and_streaming(self):
        import json as _json
        from workflow.anthropic_model import AnthropicModel
        seen = {}

        def transport(url, headers, body, timeout):
            seen.update(url=url, headers=headers,
                        body=_json.loads(body))
            return 200, _json.dumps({
                "model": "claude-sonnet-4-5",
                "content": [{"type": "text", "text": "hello"}],
                "usage": {"input_tokens": 1000,
                          "output_tokens": 500}}).encode()

        model = AnthropicModel(key_provider=lambda: "sk-ant-test",
                               _transport=transport)
        result = model.chat([{"role": "system", "content": "be terse"},
                             {"role": "user", "content": "hi"}])
        self.assertEqual(result.content, "hello")
        self.assertEqual(seen["headers"]["x-api-key"], "sk-ant-test")
        self.assertEqual(seen["body"]["system"], "be terse")
        self.assertAlmostEqual(result.usage["cost_usd"], 0.0105)

        def stream_transport(url, headers, body, timeout):
            events = [
                {"type": "message_start",
                 "message": {"model": "claude-sonnet-4-5",
                             "usage": {"input_tokens": 10}}},
                {"type": "content_block_delta",
                 "delta": {"type": "text_delta", "text": "he"}},
                {"type": "content_block_delta",
                 "delta": {"type": "text_delta", "text": "llo"}},
                {"type": "message_delta",
                 "usage": {"output_tokens": 5}}]
            raw = "".join(f"data: {_json.dumps(e)}\n\n" for e in events)
            return 200, raw.encode()

        tokens = []
        model = AnthropicModel(key_provider=lambda: "k",
                               _transport=stream_transport,
                               stream=True, on_token=tokens.append)
        result = model.chat([{"role": "user", "content": "hi"}])
        self.assertEqual(result.content, "hello")
        self.assertEqual(tokens, ["he", "llo"])

    def test_claude_resolution_and_no_key_leak(self):
        from workflow.providers import resolve_model
        model, label, hint = resolve_model(
            {"ANTHROPIC_API_KEY": "sk-ant-secret"})
        self.assertIn("Claude claude-sonnet-4-5", label)
        self.assertNotIn("sk-ant-secret", label)
        model, label, hint = resolve_model(
            {}, model_name="claude-haiku-4-5")
        self.assertIsNone(model)
        self.assertIn("console.anthropic.com", hint)
