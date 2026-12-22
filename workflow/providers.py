"""Model provider resolution for dokime. Keys from env only, never logged.

Supported: Claude Code provider (the user's own ``claude`` binary,
Pro/Max subscription; see claude_code.py), Claude (Anthropic Messages
API), OpenRouter, OpenAI or any OpenAI-compatible endpoint (incl.
local servers), NVIDIA NIM via the secure helper, and a labelled
scripted demo model. Dokime never reads Claude Code credentials.
"""
import json
from pathlib import Path

from .anthropic_model import DEFAULT_CLAUDE_MODEL
from .model_catalog import FALLBACK_MODELS

# Provider connection (/connect) is separate from model selection
# (/model), OpenCode-style. Claude Code is a provider, not a model.
PROVIDERS = {
    "claude-code": "Claude Code (Pro/Max subscription)",
    "anthropic": "Anthropic API",
    "openrouter": "OpenRouter",
    "openai": "OpenAI-compatible / local",
}
# Offline fallback only; /model fetches the live catalog per provider
# (see model_catalog.py). Claude Code aliases float to latest there.
PROVIDER_MODELS = {k: list(v) for k, v in FALLBACK_MODELS.items()}
DEFAULT_MODELS = {"claude-code": "sonnet",
                  "anthropic": DEFAULT_CLAUDE_MODEL,
                  "openrouter": "qwen/qwen4-35b-a3b",
                  "openai": "gpt-4o-mini"}
MODEL_CHOICES = [f"{m}  ({provider})"
                 for provider, models in PROVIDER_MODELS.items()
                 for m in models]


def normalise_provider(provider):
    provider = (provider or "").strip().lower().replace("_", "-")
    return {"claude": "anthropic", "local": "openai"}.get(
        provider, provider) or None


def infer_provider(model):
    """Provider implied by a bare --model, for CLI convenience."""
    if not model:
        return None
    if model in PROVIDER_MODELS["claude-code"]:
        return None  # opus/sonnet/haiku need explicit --provider
    if model.startswith("claude-"):
        return "anthropic"
    if "/" in model:
        return "openrouter"
    if model.startswith("gpt-"):
        return "openai"
    return None


def validate_provider_model(provider, model):
    """Return error string or None. Combos are checked, never guessed."""
    provider = normalise_provider(provider)
    if model == "claude-code":
        return ("claude-code is a provider, not a model: use "
                "--provider claude-code --model sonnet (or /connect "
                "claude-code, then /model sonnet)")
    if provider and provider not in PROVIDERS and provider != "nim":
        return (f"unknown provider {provider!r}: choose from "
                + ", ".join(PROVIDERS))
    if not provider or not model:
        return None
    known = PROVIDER_MODELS.get(provider, [])
    if model in known:
        return None
    if provider == "claude-code":
        # Any custom model string passes verbatim to claude --model:
        # aliases, full ids, Bedrock/Vertex/Foundry ids, future
        # models. Claude Code itself validates availability.
        if model and not any(c.isspace() for c in model) \
                and len(model) <= 200:
            return None
        return "model name must be one token, e.g. sonnet or claude-opus-4-5"
    if provider == "anthropic" and model.startswith("claude-"):
        return None  # full/custom Claude ids; live list via /model
    if provider == "openrouter" and "/" in model:
        return None  # any namespaced OpenRouter model
    if provider == "openai":
        return None  # any OpenAI-compatible/local model name
    return (f"model {model!r} is not available from provider "
            f"{provider}; choose: {', '.join(known)}")


def provider_status(environ):
    """Connection status per provider; never includes secret values."""
    return {
        "claude-code": bool(claude_code_cli(environ)),
        "anthropic": bool(environ.get("ANTHROPIC_API_KEY")),
        "openrouter": bool(environ.get("OPENROUTER_API_KEY")),
        "openai": bool(environ.get("OPENAI_API_KEY")
                       or environ.get("OPENAI_BASE_URL")),
    }


def config_path(environ):
    base = environ.get("XDG_CONFIG_HOME") or str(
        Path(environ.get("HOME") or Path.home()) / ".config")
    return Path(base) / "dokime" / "config.json"


def load_config(environ):
    try:
        data = json.loads(config_path(environ).read_text())
    except (OSError, ValueError):
        return {}
    return {k: data[k] for k in ("provider", "model")
            if isinstance(data.get(k), str)} if isinstance(
                data, dict) else {}


def save_config(environ, provider, model):
    """Persist provider/model choice only. Never secrets."""
    path = config_path(environ)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(
        {"provider": provider, "model": model}, indent=2) + "\n")
    return path

SETUP_HINT = (
    "No provider connected yet. Use /connect <provider>, then "
    "/model <name> (keys stay in your shell "
    "environment; dokime never prints or logs them):\n"
    "  dokime --provider claude-code    # Claude Code, Pro/Max "
    "subscription (install claude, sign in yourself)\n"
    "  export ANTHROPIC_API_KEY=...     # Claude, key from "
    "console.anthropic.com\n"
    "  export OPENROUTER_API_KEY=...    # OpenRouter\n"
    "  export OPENAI_API_KEY=...        # OpenAI / compatible\n"
    "  export OPENAI_BASE_URL=http://localhost:11434/v1  # local server\n"
    "  export DOKIME_MODEL=<model>      # optional, e.g. "
    "claude-sonnet-4-5\n"
    "A Pro/Max subscription works via the Claude Code provider, "
    "not as an API key. Then restart dokime, or type /demo for the "
    "full flow, no spend.")


def claude_code_cli(environ=None):
    """Path to the official Claude Code CLI if installed, else None."""
    from .claude_code import find_claude
    return find_claude(environ)


class ClaudeCodeProvider:
    """Sentinel: building is delegated to the claude binary, not chat."""

    is_claude_code_builder = True
    name = "claude-code"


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


def _openai_compatible(environ, provider, name):
    """OpenRouter / OpenAI-compatible branch; None if not selected."""
    from .model import OpenAICompatibleModel
    if provider == "openrouter" or (
            not provider and environ.get("OPENROUTER_API_KEY")):
        chosen = name or "qwen/qwen4-35b-a3b"
        base = environ.get("OPENAI_BASE_URL", "https://openrouter.ai/api/v1")
        if not environ.get("OPENROUTER_API_KEY"):
            return None, f"OpenRouter {chosen} selected, no API key", SETUP_HINT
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
    return None


def resolve_model(environ, demo=False, model_name=None, stream=False,
                  on_token=None, provider_name=None):
    """Return (model, label, setup_hint)."""
    if demo or environ.get("DOKIME_DEMO") == "1":
        return demo_model(), "DEMO scripted model (no spend, flow only)", None
    provider = normalise_provider(
        provider_name or environ.get("DOKIME_PROVIDER"))
    name = model_name or environ.get("DOKIME_MODEL")
    error = validate_provider_model(provider, name)
    if error:
        return None, "invalid provider/model", error
    if provider == "claude-code":
        from .claude_code import SETUP_HINT as CC_HINT
        if not claude_code_cli(environ):
            return (None,
                    "Claude Code (Pro/Max subscription), claude CLI "
                    "not found", CC_HINT)
        return (ClaudeCodeProvider(),
                "Claude Code (Pro/Max subscription), model "
                f"{name or DEFAULT_MODELS['claude-code']}", None)
    claude = _claude(environ, name, provider, stream, on_token)
    if claude is not None:
        return claude
    if provider == "nim":
        from .model import DEFAULT_NIM_MODEL, NimModel
        chosen = name or DEFAULT_NIM_MODEL
        return NimModel(model=chosen), f"NVIDIA NIM {chosen} (secure helper)", None
    compatible = _openai_compatible(environ, provider, name)
    if compatible is not None:
        return compatible
    return None, "no model configured", SETUP_HINT
