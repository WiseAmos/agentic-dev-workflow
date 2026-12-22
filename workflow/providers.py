"""Model provider resolution for dokime. Keys from env only, never logged.

Supported: Claude (Anthropic Messages API), OpenRouter, OpenAI or any
OpenAI-compatible endpoint (incl. local servers), NVIDIA NIM via the
secure helper, and a labelled scripted demo model. If the official
Claude Code CLI is installed we say so; dokime never reads its stored
credentials, and a Claude Pro/Max subscription is not an API key.
"""
import shutil

from .anthropic_model import CLAUDE_MODELS, DEFAULT_CLAUDE_MODEL

MODEL_CHOICES = (
    [f"{m}  (Claude, needs ANTHROPIC_API_KEY)" for m in CLAUDE_MODELS]
    + ["qwen/qwen4-35b-a3b  (OpenRouter cheap default)",
       "gpt-4o-mini  (OpenAI default)"])

SETUP_HINT = (
    "No model configured yet. Pick one (keys stay in your shell "
    "environment; dokime never prints or logs them):\n"
    "  export ANTHROPIC_API_KEY=...     # Claude, key from "
    "console.anthropic.com\n"
    "  export OPENROUTER_API_KEY=...    # OpenRouter\n"
    "  export OPENAI_API_KEY=...        # OpenAI / compatible\n"
    "  export OPENAI_BASE_URL=http://localhost:11434/v1  # local server\n"
    "  export DOKIME_MODEL=<model>      # optional, e.g. "
    "claude-sonnet-4-5\n"
    "Note: a Claude Pro/Max subscription is not an API key. "
    "Then restart dokime, or type /demo for the full flow, no spend.")


def claude_code_cli():
    """Path to the official Claude Code CLI if installed, else None."""
    return shutil.which("claude")


def demo_model():
    """Labelled scripted model: proves the flow, spends nothing."""
    from .model import FakeModel
    write = ("```bash\ncat > dokime_demo.py <<'PY'\n"
             '"""Demo module written by the scripted demo model."""\n\n\n'
             "def greet(name):\n"
             "    if not name:\n"
             '        raise ValueError("name required")\n'
             '    return f"hello, {name}"\nPY\n'
             "mkdir -p tests\ncat > tests/test_dokime_demo.py <<'PY'\n"
             "import unittest\n\nfrom dokime_demo import greet\n\n\n"
             "class GreetTest(unittest.TestCase):\n"
             "    def test_greet(self):\n"
             '        self.assertEqual(greet("dokime"), "hello, dokime")\n\n'
             "    def test_empty_name_rejected(self):\n"
             "        with self.assertRaises(ValueError):\n"
             '            greet("")\n\n\n'
             'if __name__ == "__main__":\n    unittest.main()\nPY\n'
             "python3 -m unittest discover -s tests\n```")
    return FakeModel([write] + ["SUBMIT"] * 12, name="demo-scripted")


def _claude(environ, name, provider, stream, on_token):
    """Claude branch of resolve_model; None means not selected."""
    want = provider in ("anthropic", "claude") or (
        name and name.startswith("claude-"))
    if not want and not (not provider
                         and environ.get("ANTHROPIC_API_KEY") and not name):
        return None
    from .anthropic_model import AnthropicModel
    chosen = name or DEFAULT_CLAUDE_MODEL
    if not environ.get("ANTHROPIC_API_KEY"):
        return None, f"Claude {chosen} selected, no API key", SETUP_HINT
    return (AnthropicModel(chosen,
                           key_provider=lambda: environ.get(
                               "ANTHROPIC_API_KEY"),
                           stream=stream, on_token=on_token),
            f"Claude {chosen} via Anthropic API", None)


def resolve_model(environ, demo=False, model_name=None, stream=False,
                  on_token=None):
    """Return (model, label, setup_hint)."""
    if demo or environ.get("DOKIME_DEMO") == "1":
        return demo_model(), "DEMO scripted model (no spend, flow only)", None
    provider = (environ.get("DOKIME_PROVIDER") or "").lower()
    name = model_name or environ.get("DOKIME_MODEL")
    claude = _claude(environ, name, provider, stream, on_token)
    if claude is not None:
        return claude
    if provider == "nim":
        from .model import DEFAULT_NIM_MODEL, NimModel
        chosen = name or DEFAULT_NIM_MODEL
        return NimModel(model=chosen), f"NVIDIA NIM {chosen} (secure helper)", None
    from .model import OpenAICompatibleModel
    if environ.get("OPENROUTER_API_KEY") and provider != "openai":
        chosen = name or "qwen/qwen4-35b-a3b"
        base = environ.get("OPENAI_BASE_URL", "https://openrouter.ai/api/v1")
        return (OpenAICompatibleModel(
                    base, chosen,
                    key_provider=lambda: environ.get("OPENROUTER_API_KEY")),
                f"OpenRouter {chosen}", None)
    if environ.get("OPENAI_API_KEY"):
        chosen = name or environ.get("OPENAI_MODEL", "gpt-4o-mini")
        base = environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1")
        return (OpenAICompatibleModel(
                    base, chosen,
                    key_provider=lambda: environ.get("OPENAI_API_KEY")),
                f"OpenAI-compatible {chosen} at {base}", None)
    if environ.get("OPENAI_BASE_URL"):
        chosen = name or environ.get("OPENAI_MODEL", "local-model")
        return (OpenAICompatibleModel(environ["OPENAI_BASE_URL"], chosen),
                f"OpenAI-compatible {chosen} at {environ['OPENAI_BASE_URL']}",
                None)
    return None, "no model configured", SETUP_HINT
