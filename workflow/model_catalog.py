"""Dynamic model catalogs per provider, with cache and fallback.

API providers (Anthropic, OpenRouter, OpenAI-compatible) expose a
models endpoint; dokime fetches it, caches it with a TTL, and falls
back to a small built-in list offline. Keys come from the environment,
are sent only to that provider's endpoint, and are never logged,
cached or printed.

Claude Code has no documented "list models" CLI command (checked
against the official model-config and CLI docs, Dec 2026): the
interactive `/model` picker is account-aware, but there is no
headless equivalent to call. The legitimate discovery route used
here, in order:
  1. documented aliases (default/best/fable/sonnet/opus/haiku/
     sonnet[1m]/opus[1m]/opusplan) -- these float to the latest
     version inside Claude Code itself, so they stay current;
  2. model names parsed from the installed binary's own
     `claude --help` output;
  3. model names the user/org already configured in Claude Code
     settings files (`model`, `availableModels`, `modelOverrides`,
     custom model option) -- settings only, never credentials, and
     never `~/.claude.json` (account state);
  4. any custom model string, passed verbatim to `claude --model`
     (full ids, Bedrock/Vertex/Foundry ids, future models).
Dokime never reads, stores, routes or impersonates subscription
credentials, and never presents itself as Claude Code.
"""
import json
import re
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

CLAUDE_CODE_ALIASES = ["default", "best", "fable", "sonnet", "opus",
                       "haiku", "sonnet[1m]", "opus[1m]", "opusplan"]
FALLBACK_MODELS = {
    "claude-code": list(CLAUDE_CODE_ALIASES),
    "anthropic": ["claude-opus-4-5", "claude-sonnet-4-5",
                  "claude-haiku-4-5"],
    "openrouter": ["qwen/qwen4-35b-a3b",
                   "deepseek/deepseek-v4-flash-0731"],
    "openai": ["gpt-4o-mini", "gpt-4o"],
}
DEFAULT_TTL = 6 * 3600
_MODEL_ID_RE = re.compile(
    r"\b(?:claude-[a-z0-9][a-z0-9._-]*|"
    r"(?:us|eu|apac)\.anthropic\.[a-z0-9._-]+)\b")


def _dedupe(models):
    seen, out = set(), []
    for model in models:
        if isinstance(model, str) and model and model not in seen:
            seen.add(model)
            out.append(model)
    return out


def cache_path(environ, provider):
    base = environ.get("XDG_CACHE_HOME") or str(
        Path(environ.get("HOME") or Path.home()) / ".cache")
    return Path(base) / "dokime" / f"models-{provider}.json"


def _read_cache(environ, provider, now, ttl):
    try:
        data = json.loads(cache_path(environ, provider).read_text())
        age = now - float(data["fetched_at"])
        models = _dedupe(data["models"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return models if models and 0 <= age <= ttl else None


def _write_cache(environ, provider, models, now):
    try:
        path = cache_path(environ, provider)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(
            {"fetched_at": now, "models": models}) + "\n")
    except OSError:
        return False  # cache is an optimisation, never a failure mode
    return True


def _default_transport(url, headers, timeout):
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def _endpoint(provider, environ):
    """(url, headers) for a provider's models endpoint, or None."""
    if provider == "anthropic":
        headers = {"anthropic-version": "2023-06-01"}
        if environ.get("ANTHROPIC_API_KEY"):
            headers["x-api-key"] = environ["ANTHROPIC_API_KEY"]
        base = environ.get("ANTHROPIC_BASE_URL",
                           "https://api.anthropic.com")
        return base.rstrip("/") + "/v1/models", headers
    if provider == "openrouter":
        base = environ.get("OPENROUTER_BASE_URL") or environ.get(
            "OPENAI_BASE_URL", "https://openrouter.ai/api/v1")
        headers = {}
        if environ.get("OPENROUTER_API_KEY"):
            headers["Authorization"] = (
                "Bearer " + environ["OPENROUTER_API_KEY"])
        return base.rstrip("/") + "/models", headers
    if provider == "openai":
        base = environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1")
        headers = {}
        if environ.get("OPENAI_API_KEY"):
            headers["Authorization"] = "Bearer " + environ["OPENAI_API_KEY"]
        return base.rstrip("/") + "/models", headers
    return None


def _fetch_api_models(provider, environ, transport, timeout=5):
    """Live model ids from the provider endpoint; [] on any failure."""
    endpoint = _endpoint(provider, environ)
    if not endpoint:
        return []
    url, headers = endpoint
    models = []
    for _page in range(5):  # Anthropic paginates; others return all
        try:
            status, raw = transport(url, headers, timeout)
            data = json.loads(raw.decode("utf-8", "replace"))
        except Exception:  # network/parse boundary: fall back quietly
            return []
        if status != 200 or not isinstance(data, dict):
            return []
        rows = data.get("data")
        if not isinstance(rows, list):
            return []
        models += [row.get("id") for row in rows
                   if isinstance(row, dict)]
        if not data.get("has_more") or not data.get("last_id"):
            break
        sep = "&" if "?" in url else "?"
        url = f"{url.split('?')[0]}{sep}after_id={data['last_id']}"
    return _dedupe(models)


def parse_help_models(help_text):
    """Model ids/aliases mentioned in `claude --help` output."""
    found = _MODEL_ID_RE.findall(help_text or "")
    found = [m.rstrip(".,)") for m in found]
    return _dedupe(found)


def _settings_models(data):
    """Model names from one Claude Code settings dict (no secrets)."""
    out = []
    if not isinstance(data, dict):
        return out
    if isinstance(data.get("model"), str):
        out.append(data["model"])
    available = data.get("availableModels")
    if isinstance(available, list):
        out += [m for m in available if isinstance(m, str)]
    overrides = data.get("modelOverrides")
    if isinstance(overrides, dict):
        out += [v for v in overrides.values() if isinstance(v, str)]
        out += [k for k in overrides if isinstance(k, str)]
    for key in ("customModelOption", "custom_model_option"):
        if isinstance(data.get(key), str):
            out.append(data[key])
    picker = data.get("modelPicker")
    if isinstance(picker, list):
        for row in picker:
            if isinstance(row, dict) and isinstance(
                    row.get("model"), str):
                out.append(row["model"])
    return out


def claude_settings_paths(environ, root=None):
    """Documented Claude Code settings files (never ~/.claude.json)."""
    home = Path(environ.get("HOME") or Path.home())
    paths = [home / ".claude" / "settings.json",
             Path("/etc/claude-code/managed-settings.json")]
    if root:
        paths += [Path(root) / ".claude" / "settings.json",
                  Path(root) / ".claude" / "settings.local.json"]
    return paths


def discover_claude_code_models(environ, root=None, runner=None):
    """Aliases + `claude --help` ids + configured settings models.

    Returns (models, source_label). No credential files are read;
    API keys are stripped from the help subprocess environment.
    """
    models = list(CLAUDE_CODE_ALIASES)
    sources = ["documented aliases"]
    from .claude_code import child_env, find_claude
    binary = find_claude(environ)
    if binary:
        run = runner or (lambda argv, env: subprocess.run(
            argv, capture_output=True, text=True, timeout=5, env=env))
        try:
            result = run([binary, "--help"], child_env(environ))
            help_models = parse_help_models(
                (result.stdout or "") + "\n" + (result.stderr or ""))
        except Exception:  # help is best-effort discovery
            help_models = []
        if help_models:
            models += help_models
            sources.append("claude --help")
    configured = []
    for path in claude_settings_paths(environ, root):
        try:
            configured += _settings_models(
                json.loads(path.read_text()))
        except (OSError, ValueError):
            continue
    if configured:
        models += configured
        sources.append("Claude Code settings")
    return _dedupe(models), " + ".join(sources)


def list_models(provider, environ, root=None, transport=None,
                runner=None, now=None, refresh=False):
    """(models, source) for a provider; never raises, never logs keys.

    Source is one of: live endpoint, cache, offline fallback, or the
    Claude Code discovery label. Set DOKIME_MODEL_CATALOG_OFFLINE=1
    to skip the network entirely.
    """
    now = time.time() if now is None else now
    if provider == "claude-code":
        return discover_claude_code_models(environ, root, runner)
    if provider not in FALLBACK_MODELS:
        return [], "unknown provider"
    try:
        ttl = float(environ.get("DOKIME_MODEL_CACHE_TTL", DEFAULT_TTL))
    except ValueError:
        ttl = DEFAULT_TTL
    if not refresh:
        cached = _read_cache(environ, provider, now, ttl)
        if cached:
            return cached, "cache"
    if environ.get("DOKIME_MODEL_CATALOG_OFFLINE") != "1":
        models = _fetch_api_models(
            provider, environ, transport or _default_transport)
        if models:
            _write_cache(environ, provider, models, now)
            return models, "live from provider"
    cached = _read_cache(environ, provider, now, float("inf"))
    if cached:
        return cached, "stale cache (provider unreachable)"
    return list(FALLBACK_MODELS[provider]), "offline fallback"


def filter_models(models, query, limit=50):
    """Substring filter for large catalogs; returns (shown, total)."""
    if query:
        needle = query.lower()
        models = [m for m in models if needle in m.lower()]
    return models[:limit], len(models)
