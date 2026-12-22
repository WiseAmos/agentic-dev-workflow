"""Anthropic Messages API adapter: use dokime with a Claude account.

Route: an Anthropic API key from console.anthropic.com in the
``ANTHROPIC_API_KEY`` environment variable. A Claude Pro/Max
subscription is not an API key; dokime never reads Claude Code's
stored credentials. The key is fetched per request from a caller
callable, never stored, printed or logged, and scrubbed from errors.

Supports streaming (SSE) with an optional ``on_token`` callback and
usage/cost tracking (prices are published list prices, labelled
estimates; the API does not return a cost field).
"""
import json
import time
import urllib.error
import urllib.request

from .model import ChatResult, ModelError, _scrub, _tail, _validate

API_URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2023-06-01"
DEFAULT_CLAUDE_MODEL = "claude-sonnet-4-5"
# USD per token, Anthropic list prices (estimate for /cost display).
CLAUDE_PRICING = {
    "claude-opus-4-5": (5e-6, 25e-6),
    "claude-sonnet-4-5": (3e-6, 15e-6),
    "claude-haiku-4-5": (1e-6, 5e-6),
}
CLAUDE_MODELS = list(CLAUDE_PRICING)


def _default_transport(url, headers, body_bytes, timeout):
    request = urllib.request.Request(url, data=body_bytes, headers=headers,
                                     method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


class AnthropicModel:
    """Messages API: system prompt is a top-level field, not a message."""

    def __init__(self, model=DEFAULT_CLAUDE_MODEL, key_provider=None,
                 timeout=180, retries=1, _transport=None,
                 _sleep=time.sleep, stream=False, on_token=None,
                 budget=None):
        self.model = model
        self._key_provider = key_provider
        self.timeout = timeout
        self.retries = max(0, retries)
        self._transport = _transport or _default_transport
        self._sleep = _sleep
        self.stream = stream
        self.on_token = on_token
        self.budget = budget

    def _headers(self):
        headers = {"Content-Type": "application/json",
                   "anthropic-version": API_VERSION}
        if self._key_provider is not None:
            key = self._key_provider()
            if key:
                headers["x-api-key"] = key
        return headers

    def _body(self, messages, temperature, max_tokens):
        system = "\n\n".join(m["content"] for m in messages
                              if m["role"] == "system")
        turns = [{"role": m["role"], "content": m["content"]}
                 for m in messages if m["role"] in ("user", "assistant")]
        body = {"model": self.model, "messages": turns,
                "max_tokens": max_tokens or 4096,
                "temperature": temperature, "stream": bool(self.stream)}
        if system:
            body["system"] = system
        return body

    def chat(self, messages, temperature=0.2, max_tokens=None):
        _validate(messages, temperature, max_tokens)
        if self.budget is not None:
            self.budget.check()
        encoded = json.dumps(
            self._body(messages, temperature, max_tokens)).encode()
        last = "no attempt made"
        for attempt in range(self.retries + 1):
            result, last, retryable = self._attempt(encoded)
            if result is not None:
                return result
            if not retryable:
                break
            if attempt < self.retries:
                self._sleep(min(0.5 * (2 ** attempt), 4.0))
        raise ModelError(f"Claude model {self.model} failed: {last}")

    def _attempt(self, encoded):
        start = time.monotonic()
        headers = self._headers()
        # _scrub expects Authorization; adapt so the key never leaks.
        scrub_headers = {"Authorization": f"Bearer {headers.get('x-api-key', '')}"}
        try:
            status, raw = self._transport(API_URL, headers, encoded,
                                          self.timeout)
        except Exception as exc:  # transport boundary
            return None, f"transport error: {_scrub(_tail(exc), scrub_headers)}", False
        if status != 200:
            retryable = status in (429, 529) or status >= 500
            detail = _scrub(_tail(raw.decode("utf-8", "replace")),
                            scrub_headers)
            hint = (" (check ANTHROPIC_API_KEY; a Claude subscription "
                    "is not an API key)" if status in (401, 403) else "")
            return None, f"HTTP {status}: {detail}{hint}", retryable
        if self.stream:
            return self._parse_stream(raw, time.monotonic() - start)
        return self._parse(raw, time.monotonic() - start)

    def _finish(self, content, usage, model, latency):
        if not content.strip():
            return None, "empty content", False
        usage = dict(usage or {})
        usage.setdefault("prompt_tokens", usage.get("input_tokens", 0))
        usage.setdefault("completion_tokens", usage.get("output_tokens", 0))
        pricing = CLAUDE_PRICING.get(self.model)
        if pricing:
            usage["cost_usd"] = round(
                usage["prompt_tokens"] * pricing[0]
                + usage["completion_tokens"] * pricing[1], 6)
        if self.budget is not None:
            self.budget.record(usage, pricing)
        return ChatResult(content, model or self.model, latency, usage), "", False

    def _parse(self, raw, latency):
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
            content = "".join(block.get("text", "")
                              for block in data.get("content", [])
                              if block.get("type") == "text")
        except (ValueError, AttributeError) as exc:
            return None, f"unparseable response: {exc}", False
        return self._finish(content, data.get("usage"), data.get("model"),
                            latency)

    def _parse_stream(self, raw, latency):
        pieces, usage, model = [], {}, None
        for line in raw.decode("utf-8", "replace").splitlines():
            if not line.startswith("data:"):
                continue
            try:
                event = json.loads(line[5:].strip())
            except ValueError:
                continue
            kind = event.get("type")
            if kind == "message_start":
                msg = event.get("message") or {}
                model = msg.get("model")
                usage.update(msg.get("usage") or {})
            elif kind == "content_block_delta":
                text = (event.get("delta") or {}).get("text", "")
                if text:
                    pieces.append(text)
                    if self.on_token:
                        self.on_token(text)
            elif kind == "message_delta":
                usage.update(event.get("usage") or {})
        return self._finish("".join(pieces), usage, model, latency)
