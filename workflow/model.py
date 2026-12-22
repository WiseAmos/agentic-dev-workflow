"""Model adapters: scripted fake, NVIDIA NIM via secure helper, OpenAI-compatible.

Honest labels / limits:
- ``FakeModel`` is a scripted test double. It proves harness plumbing only,
  never model quality.
- ``NimModel`` never sees a credential: it pipes an OpenAI-style payload to
  the secure-vault helper subprocess, which owns auth. No key enters this
  code, argv, environment additions, or error messages.
- ``OpenAICompatibleModel`` gets a key only from a caller-supplied
  ``key_provider`` callable, per request; the value is never stored on the
  instance or included in errors.
- Retries are bounded (``retries`` extra attempts) with short backoff: the
  free NIM tier is slow/variable and quota is shared, so no hammering.
"""
import json
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_NIM_HELPER = str(
    Path.home() / "workspace/custom-connectors/custom.nvidia-nim/bin/nim.py")
DEFAULT_NIM_MODEL = "qwen/qwen4-35b-a3b"
DEFAULT_OR_HELPER = str(
    Path.home() / "workspace/custom-connectors/custom.openrouter/bin/or.py")
# Verified 22 Dec 2026 via OpenRouter /v1/models: USD per token.
OR_PRICING = {"qwen/qwen4-35b-a3b": (0.02e-6, 0.15e-6),
              "anthropic/claude-haiku-5.5": (0.10e-6, 0.50e-6),
              "deepseek/deepseek-v4-flash-0731": (0.06e-6, 0.18e-6)}


class BudgetTracker:
    """Shared spend cap across model instances; hard stop before a call
    once recorded spend reaches the cap. Cost comes from API usage
    (``usage.cost`` when the provider reports it, else tokens x pricing).
    A call already in flight can overshoot by its own cost; callers keep
    max_tokens bounded so overshoot stays cents, never dollars."""

    def __init__(self, cap_usd):
        self._lock = threading.Lock()  # parallel bench workers share it
        self.cap_usd = float(cap_usd)
        self.spent_usd = 0.0
        self.calls = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0

    def check(self):
        with self._lock:
            spent = self.spent_usd
        if spent >= self.cap_usd:
            raise ModelError(
                f"budget cap reached: spent ${spent:.4f} "
                f"of ${self.cap_usd:.2f} cap; stopping before next call")

    def record(self, usage, pricing=None):
        with self._lock:
            return self._record_locked(usage or {}, pricing)

    def _record_locked(self, usage, pricing):
        self.calls += 1
        pin = int(usage.get("prompt_tokens") or 0)
        pout = int(usage.get("completion_tokens") or 0)
        self.prompt_tokens += pin
        self.completion_tokens += pout
        if isinstance(usage.get("cost"), (int, float)):
            cost = float(usage["cost"])
        elif pricing:
            cost = pin * pricing[0] + pout * pricing[1]
        else:
            cost = 0.0
        self.spent_usd += cost
        return cost

    def snapshot(self):
        return {"cap_usd": self.cap_usd, "spent_usd": round(self.spent_usd, 6),
                "calls": self.calls, "prompt_tokens": self.prompt_tokens,
                "completion_tokens": self.completion_tokens}
_TAIL = 500


class ModelError(Exception):
    """Model call failed after bounded retries, or response was unusable."""


@dataclass
class ChatResult:
    content: str
    model: str
    latency_s: float
    usage: dict = field(default_factory=dict)
    raw: dict | None = None


def _validate(messages, temperature, max_tokens):
    if not isinstance(messages, (list, tuple)) or not messages:
        raise ModelError("messages must be a non-empty list")
    for msg in messages:
        if not isinstance(msg, dict) or not isinstance(msg.get("role"), str):
            raise ModelError("each message needs a string role")
        if "content" not in msg:
            raise ModelError("each message needs content")
    if not 0 <= temperature <= 2:
        raise ModelError("temperature must be within [0, 2]")
    if max_tokens is not None and max_tokens <= 0:
        raise ModelError("max_tokens must be positive")


def _payload(model, messages, temperature, max_tokens, extra=None):
    body = {"model": model, "messages": list(messages),
            "temperature": temperature}
    if max_tokens is not None:
        body["max_tokens"] = max_tokens
    if extra:
        body.update(extra)
    return body


def _tail(text):
    return str(text or "").strip()[-_TAIL:]


class FakeModel:
    """Scripted fake for tests/offline runs. Not a real model."""

    def __init__(self, responses, name="fake-scripted"):
        self._responses = list(responses)
        self.name = name
        self.calls = []

    def chat(self, messages, temperature=0.2, max_tokens=None):
        _validate(messages, temperature, max_tokens)
        self.calls.append([dict(m) for m in messages])
        if not self._responses:
            raise ModelError(
                f"FakeModel ({self.name}) exhausted after {len(self.calls)} calls")
        item = self._responses.pop(0)
        if callable(item):
            item = item(messages)
        return self._result(item)

    def _result(self, item):
        if isinstance(item, dict):
            content = item.get("content")
            if not isinstance(content, str):
                content = json.dumps(item)
            return ChatResult(content, self.name, 0.0,
                              dict(item.get("usage") or {}), item)
        if not isinstance(item, str):
            raise ModelError(f"FakeModel response must be str/dict, got {type(item)}")
        return ChatResult(item, self.name, 0.0)


def _sse_delta(chunk):
    """Return (content_piece, usage_or_None, model_or_None) for one SSE chunk."""
    usage = chunk.get("usage") if isinstance(chunk.get("usage"), dict) else None
    choices = chunk.get("choices") or []
    if not choices:
        return "", usage, chunk.get("model")
    first = choices[0] or {}
    piece = ""
    for key in ("delta", "message"):
        part = first.get(key) or {}
        if isinstance(part.get("content"), str):
            piece = part["content"]
            break
    return piece, usage, chunk.get("model")


def _parse_sse(text):
    pieces, usage, model = [], {}, None
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            break
        try:
            chunk = json.loads(data)
        except ValueError:
            continue
        piece, chunk_usage, chunk_model = _sse_delta(chunk)
        pieces.append(piece)
        usage = chunk_usage or usage
        model = chunk_model or model
    return "".join(pieces), usage, model


def _default_runner(argv, stdin_bytes, timeout):
    proc = subprocess.run(argv, input=stdin_bytes, capture_output=True,
                          timeout=timeout, check=False)
    return (proc.returncode,
            proc.stdout.decode("utf-8", "replace"),
            proc.stderr.decode("utf-8", "replace"))


def _normalise_runner_out(out):
    if isinstance(out, tuple):
        code, stdout, stderr = (list(out) + ["", ""])[:3]
        return code, stdout or "", stderr or ""
    return (out.returncode,
            _as_text(out.stdout), _as_text(out.stderr))


def _as_text(value):
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value or ""


class NimModel:
    """NVIDIA NIM through the secure helper; thinking off for speed."""

    label = "NIM"
    extra_payload = {"chat_template_kwargs": {"enable_thinking": False}}
    pricing = None

    def __init__(self, model=DEFAULT_NIM_MODEL, helper=DEFAULT_NIM_HELPER,
                 timeout=120, retries=1, _runner=None, _sleep=time.sleep,
                 budget=None):
        self.model = model
        self.helper = str(helper)
        self.timeout = timeout
        self.retries = max(0, retries)
        self._runner = _runner or _default_runner
        self._sleep = _sleep
        self.budget = budget

    def chat(self, messages, temperature=0.2, max_tokens=None):
        _validate(messages, temperature, max_tokens)
        if self.budget is not None:
            self.budget.check()
        body = _payload(self.model, messages, temperature, max_tokens,
                        dict(self.extra_payload))
        stdin = json.dumps(body).encode("utf-8")
        last = "no attempt made"
        for attempt in range(self.retries + 1):
            result, last = self._attempt(stdin)
            if result is not None:
                return result
            if attempt < self.retries:
                self._sleep(min(0.5 * (2 ** attempt), 4.0))
        raise ModelError(f"{self.label} model {self.model} failed: {last}")

    def _attempt(self, stdin):
        argv = [sys.executable, self.helper, "chat-stream"]
        start = time.monotonic()
        try:
            out = self._runner(argv, stdin, self.timeout)
        except (subprocess.TimeoutExpired, TimeoutError):
            return None, f"timed out after {self.timeout}s"
        except OSError as exc:
            return None, f"helper spawn failed: {exc}"
        code, stdout, stderr = _normalise_runner_out(out)
        if code != 0:
            return None, f"helper exited {code}: {_tail(stderr)}"
        content, usage, model = _parse_sse(stdout)
        if not content.strip():
            return None, f"empty content (stderr: {_tail(stderr)})"
        if self.budget is not None:
            cost = self.budget.record(usage, self.pricing)
            usage = dict(usage, cost_usd=cost)
        return ChatResult(content, model or self.model,
                          time.monotonic() - start, usage), ""


class OpenRouterModel(NimModel):
    """OpenRouter through the secure helper (same surrogate pattern as
    NIM; key never enters this process). Paid cheap models; usage/cost
    requested in-stream and recorded against the shared BudgetTracker."""

    label = "OpenRouter"
    extra_payload = {"stream_options": {"include_usage": True},
                     "reasoning": {"enabled": False}}

    def __init__(self, model="qwen/qwen4-35b-a3b", helper=DEFAULT_OR_HELPER,
                 timeout=180, retries=1, _runner=None, _sleep=time.sleep,
                 budget=None, pricing=None):
        super().__init__(model=model, helper=helper, timeout=timeout,
                         retries=retries, _runner=_runner, _sleep=_sleep,
                         budget=budget)
        self.pricing = pricing or OR_PRICING.get(model)


def _default_transport(url, headers, body_bytes, timeout):
    request = urllib.request.Request(url, data=body_bytes, headers=headers,
                                     method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def _scrub(text, headers):
    auth = headers.get("Authorization", "")
    token = auth[7:] if auth.startswith("Bearer ") else ""
    return text.replace(token, "[redacted]") if token else text


def _is_timeout(exc):
    if isinstance(exc, (TimeoutError,)):
        return True
    reason = getattr(exc, "reason", None)
    message = str(exc).lower()
    return isinstance(reason, (TimeoutError,)) or "timed out" in message


class OpenAICompatibleModel:
    """Non-streaming POST {base_url}/chat/completions (stdlib urllib)."""

    def __init__(self, base_url, model, key_provider=None, timeout=120,
                 retries=1, _transport=None, _sleep=time.sleep):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self._key_provider = key_provider
        self.timeout = timeout
        self.retries = max(0, retries)
        self._transport = _transport or _default_transport
        self._sleep = _sleep

    def _headers(self):
        headers = {"Content-Type": "application/json"}
        if self._key_provider is not None:
            if not callable(self._key_provider):
                raise ModelError("key_provider must be a callable")
            key = self._key_provider()
            if key:
                headers["Authorization"] = f"Bearer {key}"
        return headers

    def chat(self, messages, temperature=0.2, max_tokens=None):
        _validate(messages, temperature, max_tokens)
        body = _payload(self.model, messages, temperature, max_tokens,
                        {"stream": False})
        encoded = json.dumps(body).encode("utf-8")
        last = "no attempt made"
        for attempt in range(self.retries + 1):
            result, last, retryable = self._attempt(encoded)
            if result is not None:
                return result
            if not retryable:
                break
            if attempt < self.retries:
                self._sleep(min(0.5 * (2 ** attempt), 4.0))
        raise ModelError(f"model {self.model} at {self.base_url} failed: {last}")

    def _attempt(self, encoded):
        url = f"{self.base_url}/chat/completions"
        start = time.monotonic()
        headers = self._headers()
        try:
            status, raw = self._transport(url, headers, encoded, self.timeout)
        except Exception as exc:  # transport boundary: classify, never leak key
            detail = _scrub(_tail(exc), headers)
            return None, f"transport error: {detail}", _is_timeout(exc)
        if status != 200:
            retryable = status == 429 or status >= 500
            detail = _scrub(_tail(raw.decode("utf-8", "replace")), headers)
            return None, f"HTTP {status}: {detail}", retryable
        return self._parse(raw, time.monotonic() - start)

    def _parse(self, raw, latency):
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
            content = data["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            return None, f"unparseable response: {exc}", False
        if not isinstance(content, str) or not content.strip():
            return None, "empty content", False
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        result = ChatResult(content, data.get("model") or self.model,
                            latency, usage, data)
        return result, "", False


def parse_json_content(text):
    """Extract the first JSON object from model text (fences/prose tolerated)."""
    if not isinstance(text, str) or not text.strip():
        raise ModelError("no JSON object in empty model content")
    decoder = json.JSONDecoder()
    for index, char in enumerate(text):
        if char != "{":
            continue
        try:
            value, _end = decoder.raw_decode(text[index:])
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    raise ModelError(f"no JSON object found in model content: {_tail(text)}")
