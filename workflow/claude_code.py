"""Claude Code provider: the user's own ``claude`` binary as builder.

For Claude Pro/Max subscribers. Dokime invokes the unmodified official
Claude Code CLI in print mode (``claude -p ... --output-format json``)
inside the usual contract -> Gate 1 -> checkpoint -> gates/tests ->
proof -> Gate 2 flow. The user signs in to Claude Code themselves;
dokime never reads, stores, routes or impersonates subscription
credentials, and strips ANTHROPIC_API_KEY from the child environment
so the subscription login (not API billing) is what Claude Code uses.

Permission mapping: dokime ``ask`` -> Claude Code ``acceptEdits``
(Gate 1 already approved the contract; shell stays narrowly
allowlisted), dokime ``auto`` -> Claude Code ``auto``. Gate 2 is a
dokime human decision and is never delegated to Claude Code.
``--bare`` is deliberately not used: it skips the subscription login.
"""
import json
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

from .hybrid import HybridConfig, HybridRunner, _changed, _snapshot
from .model import ModelError
from .runner_support import _atomic_write, _now

SETUP_HINT = (
    "Claude Code provider selected, but the official `claude` CLI "
    "was not found.\n"
    "  1. Install Claude Code: https://code.claude.com/docs\n"
    "  2. Run `claude` once and sign in with your Pro/Max account "
    "(dokime never sees that login).\n"
    "  3. Re-run dokime, or connect another provider: "
    "/connect anthropic, /connect openrouter, or /demo.")
AUTH_HINT = (
    "Claude Code is installed but not signed in (or its login "
    "expired). Run `claude` in a terminal, sign in with your "
    "Pro/Max account yourself, then /resume here. Dokime never "
    "reads or routes subscription credentials. Fallbacks: "
    "/connect anthropic (API key) or /demo.")
ALLOWED_TOOLS = (
    "Read,Glob,Grep,Edit,Write,"
    "Bash(python3 -m unittest *),Bash(python3 -m pytest *),"
    "Bash(pytest *),Bash(npm test *),Bash(npm run test*),"
    "Bash(git diff *),Bash(git status *)")
_AUTH_MARKERS = ("not logged in", "please log in", "please run /login",
                 "authentication", "unauthorized", "invalid api key",
                 "login required", "sign in")
_RATE_MARKERS = ("rate limit", "rate_limit", "usage limit",
                 "too many requests", "overloaded", "429")


class ClaudeCodeError(ModelError):
    """Claude Code run failed; ``kind`` drives the guided message."""

    def __init__(self, message, kind="error"):
        super().__init__(message)
        self.kind = kind


def find_claude(environ=None):
    """Path to the user's claude binary, honouring an explicit override."""
    environ = os.environ if environ is None else environ
    override = environ.get("DOKIME_CLAUDE_BIN")
    if override:
        return override if Path(override).exists() else None
    return shutil.which("claude", path=environ.get("PATH"))


def permission_mode(permissions):
    """Dokime permission mode -> Claude Code permission mode."""
    return "auto" if permissions == "auto" else "acceptEdits"


def build_command(binary, prompt, permissions="ask", model=None,
                  max_turns=40, resume_session=None):
    """Documented print-mode invocation; prompt is one argv, no shell."""
    argv = [binary, "-p", prompt, "--output-format", "json",
            "--permission-mode", permission_mode(permissions),
            "--allowedTools", ALLOWED_TOOLS,
            "--max-turns", str(max_turns)]
    if model and model != "claude-code":
        argv += ["--model", model]
    if resume_session:
        argv += ["--resume", str(resume_session)]
    return argv


def child_env(environ):
    """Child env without API keys, so subscription login is used."""
    env = dict(environ)
    for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        env.pop(key, None)
    return env


def _classify(text):
    lowered = (text or "").lower()
    if any(marker in lowered for marker in _RATE_MARKERS):
        return "rate_limit"
    if any(marker in lowered for marker in _AUTH_MARKERS):
        return "auth"
    return "error"


def parse_output(stdout, stderr, returncode):
    """Print-mode JSON envelope -> dict; raises ClaudeCodeError."""
    data = None
    text = (stdout or "").strip()
    if text:
        try:
            data = json.loads(text)
        except ValueError:
            data = None  # plain-text output from older/other builds
    if isinstance(data, dict):
        result = str(data.get("result") or "")
        if data.get("is_error") or returncode != 0:
            detail = result or str(stderr or "").strip()[-500:]
            kind = _classify(detail + " " + str(data.get("subtype", "")))
            raise ClaudeCodeError(
                f"Claude Code failed: {detail or 'no detail'}", kind)
        usage = data.get("usage") if isinstance(
            data.get("usage"), dict) else {}
        cost = data.get("total_cost_usd")
        return {"result": result,
                "session_id": data.get("session_id"),
                "num_turns": data.get("num_turns") or 1,
                "cost_usd": float(cost) if isinstance(
                    cost, (int, float)) else 0.0,
                "usage": usage,
                "permission_denials": data.get("permission_denials") or []}
    if returncode != 0:
        detail = (stderr or stdout or "").strip()[-500:]
        raise ClaudeCodeError(
            f"Claude Code exited {returncode}: {detail}",
            _classify(detail))
    return {"result": text, "session_id": None, "num_turns": 1,
            "cost_usd": 0.0, "usage": {}, "permission_denials": []}


def _run_process(argv, root, environ, timeout):
    """Run with process-group kill on timeout/Ctrl-C; no shell."""
    proc = subprocess.Popen(
        argv, cwd=str(root), env=child_env(environ),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        start_new_session=True)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        raise ClaudeCodeError(
            f"Claude Code timed out after {timeout:.0f}s; state saved, "
            "/undo restores the checkpoint, /resume retries",
            "timeout") from None
    except KeyboardInterrupt:
        _kill_group(proc)
        raise
    return proc.returncode, stdout, stderr


def _kill_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError) as exc:
        proc.kill()
        proc.wait(timeout=10)
        if proc.returncode is None:
            raise ClaudeCodeError(
                f"could not stop Claude Code process: {exc}") from exc
        return
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)


class ClaudeCodeBuilder:
    """Contract in, Claude Code builds, dokime gates/tests/proof out."""

    def __init__(self, root, environ=None, tier="app", model=None,
                 permissions="ask", timeout=900, max_turns=40,
                 repair_rounds=2, runner=None, repair_max_turns=None,
                 total_timeout=None):
        self.root = Path(root)
        self.environ = os.environ if environ is None else environ
        self.tier = tier
        self.model = model
        self.permissions = permissions
        self.timeout = timeout
        self.max_turns = max_turns
        self.repair_max_turns = repair_max_turns
        self.total_timeout = total_timeout
        self._deadline = None
        self.repair_rounds = repair_rounds
        self._runner = runner or _run_process
        self.calls = 0
        self.cost_usd = 0.0
        self.session_id = None
        self.trace = []

    def _prompt(self, task, contract):
        return (
            "You are the builder in a contract-first workflow. A human "
            "approved the contract below at Gate 1. Implement it in "
            "this workspace, ship and run tests, probe boundary/empty/"
            "invalid inputs, and clean up scratch files. Quality gates "
            "run after you: no hardcoded secrets, no eval/exec or "
            "shell-string execution, no string-built SQL, no swallowed "
            "exceptions, no debug leftovers, no accidental O(n^2), no "
            "queries in loops, paginate list queries, validate inputs, "
            "check authorisation/ownership where relevant. Do not edit "
            ".workflow/ contracts or proof files; a human approves the "
            "proof at Gate 2, you cannot self-approve.\n\n"
            f"Task: {task}\n\nApproved contract:\n{contract}")

    def _invoke(self, prompt, phase):
        binary = find_claude(self.environ)
        if not binary:
            raise ClaudeCodeError(SETUP_HINT, "missing")
        turns = self.max_turns
        if phase != "builder" and self.repair_max_turns:
            turns = self.repair_max_turns
        argv = build_command(binary, prompt, self.permissions,
                             self.model, turns,
                             resume_session=self.session_id)
        timeout = self.timeout
        if self._deadline is not None:
            timeout = min(timeout, self._deadline - time.monotonic())
            if timeout <= 0:
                raise ClaudeCodeError(
                    "Claude Code total time budget exhausted",
                    "timeout")
        self.calls += 1
        start = time.monotonic()
        code, stdout, stderr = self._runner(
            argv, self.root, self.environ, timeout)
        parsed = parse_output(stdout, stderr, code)
        self.session_id = parsed["session_id"] or self.session_id
        self.cost_usd += parsed["cost_usd"]
        self.trace.append({
            "phase": phase, "session_id": self.session_id,
            "num_turns": parsed["num_turns"],
            "cost_usd": parsed["cost_usd"],
            "latency_s": round(time.monotonic() - start, 3),
            "permission_denials": parsed["permission_denials"],
            "result_tail": parsed["result"][-1000:]})
        return parsed

    def _evaluate(self):
        evaluator = HybridRunner(self.root, model=None,
                                 config=HybridConfig(tier=self.tier))
        return evaluator._evaluate()

    def _repair_prompt(self, findings, tests):
        lines = [f"- [{f['severity']}] {f['gate']} {f['file']}:"
                 f"{f.get('line', 1)} {f['message']} "
                 f"Fix: {f.get('fix', '')}" for f in findings[:20]]
        return ("Dokime deterministic gates/tests found blocking "
                "problems in your build. Fix ONLY these, minimally, "
                "preserving working behaviour; do not weaken tests to "
                "pass. Re-run tests and clean scratch files.\n"
                + "\n".join(lines)
                + f"\n\nTest output tail:\n"
                  f"{tests.get('output_tail', '')[-2000:]}")

    def _write_proof(self, task, result):
        proof = {
            "kind": "claude-code-provider", "time": _now(),
            "target": str(self.root), "brief": task,
            "stage": result["stage"],
            "builder": "Claude Code CLI (user's own binary, "
                       "Pro/Max subscription sign-in by the user)",
            "claude_code_session_id": self.session_id,
            "model_calls": self.calls,
            "cost_usd": round(self.cost_usd, 6),
            "cost_note": "total_cost_usd as reported by Claude Code "
                         "print mode; subscription usage, not API "
                         "billing (API keys stripped from child env)",
            "permissions": self.permissions,
            "gates": result["gates"], "tests": result["tests"],
            "blocking_findings": result["findings"],
            "changed_files": result["changed_files"],
            "error": result["error"], "trace": self.trace,
            "approval_rule": "builder cannot self-approve; Gate 2 is "
                             "a human decision on this bundle"}
        out = self.root / ".workflow" / "proof"
        out.mkdir(parents=True, exist_ok=True)
        _atomic_write(out / "proof-bundle.json",
                      json.dumps(proof, indent=2, default=str) + "\n")
        md = [f"# Proof bundle (Claude Code provider) — {self.root}", "",
              f"- Stage: {result['stage']}",
              "- Builder: Claude Code CLI, user's own binary and "
              "subscription sign-in; dokime never saw credentials",
              f"- Claude Code session: {self.session_id}",
              f"- Invocations: {self.calls}; reported cost "
              f"${self.cost_usd:.4f}",
              f"- Changed files: {result['changed_files']}",
              f"- Gates: blocking={result['gates']['blocking']} "
              f"tier={result['gates']['tier']}",
              f"- Tests: {json.dumps(result['tests'], default=str)[:800]}",
              f"- Error: {result['error']}",
              "- Gate 2: pending human approval"]
        _atomic_write(out / "proof-bundle.md", "\n".join(md) + "\n")
        return {"json": str(out / "proof-bundle.json"),
                "md": str(out / "proof-bundle.md")}

    def repair_with(self, prompt):
        """One bounded repair invocation (orchestration verifier)."""
        self._invoke(prompt, "verifier-repair")
        return self._evaluate()

    def run(self, task, contract):
        if self.total_timeout:
            self._deadline = time.monotonic() + self.total_timeout
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / ".workflow").mkdir(exist_ok=True)
        initial = _snapshot(self.root)
        error = None
        try:
            self._invoke(self._prompt(task, contract), "builder")
            gate_summary, tests, findings = self._evaluate()
            rounds = 0
            while findings and rounds < self.repair_rounds:
                rounds += 1
                self._invoke(self._repair_prompt(findings, tests),
                             f"repair-{rounds}")
                gate_summary, tests, findings = self._evaluate()
        except ClaudeCodeError as exc:
            if exc.kind == "missing":
                raise
            error = str(exc)
            if exc.kind == "auth":
                error = f"{error}\n{AUTH_HINT}"
            elif exc.kind == "rate_limit":
                error = (f"{error}\nClaude Code hit a usage/rate "
                         "limit. Wait for the window to reset, then "
                         "/resume; or fall back with /connect "
                         "anthropic (API key) or /demo.")
            gate_summary, tests, findings = self._evaluate()
        result = {"stage": "done" if not findings and not error
                  else "failed",
                  "model_calls": self.calls,
                  "cost_usd": round(self.cost_usd, 6),
                  "steps_used": sum(t["num_turns"] for t in self.trace),
                  "submitted": error is None, "error": error,
                  "provider": "claude-code",
                  "claude_code_session_id": self.session_id,
                  "gates": gate_summary, "tests": tests,
                  "findings": findings,
                  "changed_files": _changed(initial,
                                            _snapshot(self.root))}
        result["proof"] = self._write_proof(task, result)
        return result
