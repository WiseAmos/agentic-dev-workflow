import json
import tempfile
import unittest
from pathlib import Path

from workflow.model_catalog import (discover_claude_code_models,
                                    filter_models, list_models,
                                    parse_help_models)
from workflow.providers import validate_provider_model


def transport_returning(payload, calls=None, status=200):
    def transport(url, headers, timeout):
        if calls is not None:
            calls.append((url, dict(headers)))
        return status, json.dumps(payload).encode()
    return transport


class ApiCatalogTest(unittest.TestCase):
    def test_anthropic_live_pagination_and_cache(self):
        calls = []
        pages = [
            {"data": [{"id": "claude-a"}, {"id": "claude-b"}],
             "has_more": True, "last_id": "claude-b"},
            {"data": [{"id": "claude-c"}], "has_more": False},
        ]

        def transport(url, headers, timeout):
            calls.append((url, dict(headers)))
            return 200, json.dumps(pages[len(calls) - 1]).encode()

        with tempfile.TemporaryDirectory() as td:
            env = {"HOME": td, "ANTHROPIC_API_KEY": "secret-key"}
            models, source = list_models(
                "anthropic", env, transport=transport, now=1000)
            self.assertEqual(models, ["claude-a", "claude-b", "claude-c"])
            self.assertEqual(source, "live from provider")
            self.assertIn("after_id=claude-b", calls[1][0])
            self.assertEqual(calls[0][1]["x-api-key"], "secret-key")
            # cache hit: no more network, key never in cache file
            models, source = list_models(
                "anthropic", env, transport=transport, now=2000)
            self.assertEqual(source, "cache")
            self.assertEqual(len(calls), 2)
            cache = next(Path(td).rglob("models-anthropic.json"))
            self.assertNotIn("secret-key", cache.read_text())
            # expired cache + offline -> stale cache, labelled
            env["DOKIME_MODEL_CATALOG_OFFLINE"] = "1"
            models, source = list_models(
                "anthropic", env, transport=transport, now=10 ** 9)
            self.assertEqual(models[0], "claude-a")
            self.assertIn("stale cache", source)

    def test_openrouter_and_openai_endpoints(self):
        calls = []
        payload = {"data": [{"id": "vendor/model-1"},
                            {"id": "vendor/model-2"}]}
        with tempfile.TemporaryDirectory() as td:
            env = {"HOME": td, "OPENROUTER_API_KEY": "or-key"}
            models, _ = list_models(
                "openrouter", env,
                transport=transport_returning(payload, calls), now=1)
            self.assertEqual(models, ["vendor/model-1", "vendor/model-2"])
            self.assertTrue(calls[0][0].endswith("/models"))
            self.assertIn("openrouter.ai", calls[0][0])
            env = {"HOME": td, "OPENAI_BASE_URL": "http://localhost:9/v1"}
            models, _ = list_models(
                "openai", env,
                transport=transport_returning(payload, calls), now=1)
            self.assertEqual(calls[1][0], "http://localhost:9/v1/models")
            self.assertNotIn("Authorization", calls[1][1])

    def test_offline_fallback_and_failure_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            env = {"HOME": td, "DOKIME_MODEL_CATALOG_OFFLINE": "1"}
            models, source = list_models("openrouter", env, now=1)
            self.assertEqual(source, "offline fallback")
            self.assertTrue(models)
            env = {"HOME": td}
            models, source = list_models(
                "anthropic", env,
                transport=transport_returning({}, status=500), now=1)
            self.assertEqual(source, "offline fallback")
            self.assertIn("claude-sonnet-4-5", models)

    def test_filter(self):
        shown, total = filter_models(
            [f"vendor/model-{i}" for i in range(100)], "model-9")
        self.assertEqual(total, 11)
        shown, total = filter_models(["a", "b"], "", limit=1)
        self.assertEqual((shown, total), (["a"], 2))


class ClaudeCodeDiscoveryTest(unittest.TestCase):
    def test_help_parse(self):
        text = ("--model <alias> e.g. claude-opus-9-9, "
                "us.anthropic.claude-sonnet-4-5-v1:0, done.")
        self.assertEqual(
            parse_help_models(text),
            ["claude-opus-9-9", "us.anthropic.claude-sonnet-4-5-v1"])

    def test_discovery_aliases_help_settings_no_credentials(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            (home / ".claude").mkdir(parents=True)
            (home / ".claude" / "settings.json").write_text(json.dumps({
                "model": "claude-custom-1",
                "availableModels": ["sonnet", "claude-team-2"],
                "modelOverrides": {"opus": "claude-pinned-3"},
            }))
            # account state file must never be read for models
            (home / ".claude.json").write_text(json.dumps(
                {"model": "claude-secret-account-model"}))
            bindir = Path(td) / "bin"
            bindir.mkdir()
            fake = bindir / "claude"
            fake.write_text("#!/bin/sh\necho 'claude --model "
                            "claude-from-help-1'\n")
            fake.chmod(0o755)
            env = {"HOME": str(home), "PATH": str(bindir),
                   "ANTHROPIC_API_KEY": "must-not-reach-child"}
            seen = {}

            class Result:
                stdout = "claude --model claude-from-help-1"
                stderr = ""

            def runner(argv, child):
                seen["argv"] = argv
                seen["env"] = child
                return Result()

            models, source = discover_claude_code_models(
                env, root=td, runner=runner)
            for expected in ("default", "best", "fable", "opusplan",
                             "claude-from-help-1", "claude-custom-1",
                             "claude-team-2", "claude-pinned-3"):
                self.assertIn(expected, models)
            self.assertNotIn("claude-secret-account-model", models)
            self.assertEqual(seen["argv"][1], "--help")
            self.assertNotIn("ANTHROPIC_API_KEY", seen["env"])
            self.assertIn("documented aliases", source)
            self.assertIn("claude --help", source)
            self.assertIn("Claude Code settings", source)

    def test_custom_model_any_string(self):
        self.assertIsNone(validate_provider_model(
            "claude-code", "claude-future-99"))
        self.assertIsNone(validate_provider_model(
            "claude-code", "us.anthropic.claude-x-v1:0"))
        self.assertIsNone(validate_provider_model(
            "claude-code", "my-gateway-model"))
        self.assertIsNotNone(validate_provider_model(
            "claude-code", "two words"))


if __name__ == "__main__":
    unittest.main()
