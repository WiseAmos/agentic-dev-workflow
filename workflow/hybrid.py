"""Hybrid builder: jailed shell loop inside contracts/gates/proof.

Diagnosis behind this design (dev 20, run8 vs mini-swe-agent): every
ours-noreviewers miss was a single hidden-test edge case; the blind
whole-file builder stopped after 1-2 rounds once its own tests and the
gates passed, and gate-driven repair rounds added no new behavioural
information. Mini's execution-feedback loop caught 4 of those 5, at
~19 steps/task median, 30-step cap, 600s/task, and 130 gate-blocking
defects (debug/scratch leftovers, swallowed errors).

Hybrid: contract/brief intake up front, then a mini-style loop (one
bash command per model step, bubblewrap-jailed, see shell_jail) with a
far smaller budget, then deterministic gates + auto-discovered tests,
bounded gate-repair rounds, best-so-far checkpoint/restore, and a
proof bundle. Reviewers are off: run5/run8 showed cheap reviewers do
not earn their cost as repair triggers or advisers on this model.

Step budget: 12 builder steps (inspect is mostly free: starter
contents are in the prompt; write impl, write tests+run, 3-4 fix
cycles, edge probing, cleanup+final run, submit) plus up to 2 repair
rounds of 6 steps each. Worst case 24 calls/task, expected ~8-12,
vs mini median 19 / cap 30.
"""
import hashlib
import json
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

from . import gates
from .model import ModelError
from .runner_support import FUNCTION_TEST_RUNNER, _atomic_write, _now
from .shell_jail import run_jailed

_FENCE_RE = re.compile(r"```(?:bash|sh|shell)?[ \t]*\n(.*?)```", re.S)
_SKIP = {".workflow", ".git", "__pycache__", "node_modules", ".venv"}


@dataclass
class HybridConfig:
    max_steps: int = 12
    repair_rounds: int = 2
    repair_steps: int = 6
    cmd_timeout_s: float = 30
    task_deadline_s: float = 420
    tier: str = "app"
    temperature: float = 0.2
    max_tokens: int = 6000
    output_chars: int = 6000
    context_chars: int = 90000
    # Hybrid-v2 quality levers (workflow/hybrid_v2.py). Off by default
    # so v1 behaviour and past bench arms reproduce exactly; each flag
    # ablates independently. Bounds keep spend escalation-only.
    use_probes: bool = False
    use_tournament: bool = False
    max_probes: int = 10
    probe_repair_rounds: int = 1
    probe_repair_steps: int = 4
    tournament_steps: int = 8
    tournament_repair_rounds: int = 1
    tournament_repair_steps: int = 4
    tournament_deadline_s: float = 240
    tournament_min_remaining_usd: float = 0.005
    extra_prompt: str = ""  # tournament strategy addendum
    # Plain-baseline ablation: False removes the gate paragraph from
    # the builder prompt (pair with repair_rounds=0, contracts={}).
    use_gates: bool = True
    # V3 orchestration levers (workflow/orchestration.py). Off by
    # default: plain hybrid stays the default winner until a fresh
    # held-out run earns a change. Each flag ablates independently.
    use_blackboard: bool = False
    use_verifier: bool = False
    use_external_tools: bool = False
    use_mutation: bool = False
    verifier_max_findings: int = 8
    verifier_file_chars: int = 24000
    verifier_repair_rounds: int = 1
    verifier_repair_steps: int = 4
    external_timeout_s: float = 60
    external_max_findings: int = 50
    mutation_max_mutants: int = 12
    mutation_timeout_s: float = 30

    @classmethod
    def v2(cls, **overrides):
        """Hybrid-v2 preset: probes + failure-only tournament."""
        cfg = cls(use_probes=True, use_tournament=True)
        for key, value in overrides.items():
            setattr(cfg, key, value)
        return cfg

    @classmethod
    def orchestration(cls, **overrides):
        """V3 preset: blackboard + evidence-only verifier +
        external tools + mutation. Probes/tournament stay off
        (v2 lost to plain hybrid); enable explicitly to ablate."""
        cfg = cls(use_blackboard=True, use_verifier=True,
                  use_external_tools=True, use_mutation=True)
        for key, value in overrides.items():
            setattr(cfg, key, value)
        return cfg


def parse_step(text):
    """Model reply -> (kind, payload): submit | command | invalid."""
    if not isinstance(text, str) or not text.strip():
        return "invalid", "empty reply"
    stripped = text.strip()
    if stripped == "SUBMIT" or stripped.endswith("\nSUBMIT"):
        if "```" not in stripped:
            return "submit", None
    match = _FENCE_RE.search(text)
    if match and match.group(1).strip():
        command = match.group(1).strip("\n")
        if command.strip() == "SUBMIT":
            return "submit", None
        return "command", command
    return "invalid", ("reply with exactly one ```bash block containing "
                       "one command, or the single word SUBMIT")


def _snapshot(root):
    files = {}
    for path in sorted(Path(root).rglob("*")):
        rel = path.relative_to(root)
        if _SKIP & set(rel.parts) or not path.is_file():
            continue
        try:
            files[str(rel)] = path.read_bytes()
        except OSError:
            continue
    return files


def _restore(root, files):
    current = _snapshot(root)
    for rel in current:
        if rel not in files:
            (Path(root) / rel).unlink(missing_ok=True)
    for rel, data in files.items():
        dest = Path(root) / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)


def _findings_signature(findings, tests=None):
    parts = [f"{f['gate']}|{f['file']}|{f['message']}" for f in findings]
    if tests and any(f["gate"] == "tests" for f in findings):
        # "tests failed exit=1" is identical even when the failing
        # tests change; without the output, round 2 repair is wrongly
        # suppressed as stuck (dev run9 longitudinal-02).
        parts.append("tests-output:" + hashlib.sha256(
            str(tests.get("output_tail", "")).encode()).hexdigest())
    parts.sort()
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def _changed(before, after):
    names = set(before) | set(after)
    return sorted(n for n in names
                  if hashlib.sha1(before.get(n, b"")).hexdigest()
                  != hashlib.sha1(after.get(n, b"")).hexdigest())


class HybridRunner:
    """One task: shell-loop builder + gates/tests + repair + proof."""

    def __init__(self, target, model, config=None, contracts=None,
                 shell_runner=run_jailed):
        self.target = Path(target)
        self.model = model
        self.config = config or HybridConfig()
        self.contracts = contracts or {}
        self.shell = shell_runner
        self.calls = 0
        self.cost_usd = 0.0
        self.trace = []
        self.error = None
        self.submitted = False
        self.steps_used = 0
        self.repair_rounds_used = 0
        self._deadline = None
        self._last_command = None

    # -- prompts ------------------------------------------------------
    def _starter_text(self, files):
        bodies, budget = [], 24000
        for rel in sorted(files)[:50]:
            if budget <= 0:
                break
            try:
                body = files[rel].decode("utf-8")
            except UnicodeDecodeError:
                continue
            bodies.append(f"## {rel}\n{body[:6000]}")
            budget -= min(len(body), 6000)
        return "\n\n".join(bodies) or "(empty workspace)"

    def _system_prompt(self):
        cfg = self.config
        gates_line = ("- Backend quality gates run after you "
                      "submit: no hardcoded " if cfg.use_gates
                      else "- Quality: no hardcoded ")
        return (
            "You are the builder in a contract-first workflow. Work in "
            "/work (current directory). Python 3 standard library only "
            "unless the brief says otherwise. No network access.\n"
            "Protocol: each reply is exactly ONE ```bash block with one "
            "command (heredocs and && chains count as one command), or "
            "the single word SUBMIT when finished. You will see the "
            "command output and exit code after each step.\n"
            f"Budget: {cfg.max_steps} builder steps. Starter file "
            "contents are given below; do not waste steps re-reading "
            "them. Efficient plan: write the implementation, write "
            "tests and run them, fix failures, probe edge cases, clean "
            "up, final test run, SUBMIT.\n"
            "Requirements:\n"
            "- Follow the brief API exactly; re-read it line by line "
            "before submitting and test every stated behaviour, "
            "including boundary values, empty/invalid inputs, "
            "ordering, idempotency and authorisation where relevant. "
            "Where the brief is ambiguous, choose the literal reading.\n"
            "- Ship tests/test_*.py (stdlib unittest TestCase style) "
            "covering main paths and edge cases; run them and make "
            "them pass. Unexecuted code is not done.\n"
            f"{gates_line}"
            "secrets, no eval/exec or shell-string execution, no "
            "string-built SQL, no swallowed exceptions (except: pass), "
            "no debug prints or breakpoint leftovers in shipped code, "
            "no accidental O(n^2) (nested loops over one collection, "
            "linear membership in a loop, sort in a loop), no "
            "database query/execute/fetch calls inside loops (batch "
            "with IN/JOIN; structure unique-key retries to avoid a "
            "query loop), paginate list queries, validate inputs, "
            "generic errors.\n"
            "- Delete scratch/probe/demo files before submitting; only "
            "the implementation and tests/ should remain. Do not leave "
            "test files at the workspace root.\n"
            "- Minimal, maintainable change; preserve existing public "
            "behaviour the brief does not ask to change."
            + (f"\nStrategy for this attempt:\n{cfg.extra_prompt}"
               if cfg.extra_prompt else ""))

    def _initial_messages(self, brief, files):
        contracts = "\n\n".join(
            f"## {name}\n{text}" for name, text in
            sorted(self.contracts.items())) or "(none supplied)"
        user = (f"Brief:\n{brief}\n\nContracts (approved at Gate 1, "
                f"simulated for benchmark runs):\n{contracts}\n\n"
                f"Existing files:\n{self._starter_text(files)}\n\n"
                "Begin. First command:")
        return [{"role": "system", "content": self._system_prompt()},
                {"role": "user", "content": user}]

    # -- loop -----------------------------------------------------------
    def _prune(self, messages):
        total = sum(len(m["content"]) for m in messages)
        if total <= self.config.context_chars or len(messages) <= 8:
            return messages
        keep_head, keep_tail = messages[:2], messages[-6:]
        note = {"role": "user",
                "content": "[earlier steps pruned for context; current "
                           "files on disk are the source of truth]"}
        return keep_head + [note] + keep_tail

    def _call(self, messages):
        if time.monotonic() > self._deadline:
            raise ModelError("hybrid task deadline exceeded")
        self.calls += 1
        result = self.model.chat(
            self._prune(messages), temperature=self.config.temperature,
            max_tokens=self.config.max_tokens)
        usage = getattr(result, "usage", None) or {}
        cost = usage.get("cost_usd", usage.get("cost"))
        if isinstance(cost, (int, float)):
            self.cost_usd += float(cost)
        return str(getattr(result, "content", result))

    def _feedback(self, result, steps_left):
        output = result["output"] or "(no output)"
        output = output[-self.config.output_chars:]
        return (f"exit_code={result['exit_code']} "
                f"timed_out={result['timed_out']} "
                f"steps_left_in_phase={steps_left}\n"
                f"Output:\n{output}\n"
                "Next command, or SUBMIT if tests pass and the "
                "workspace is clean:")

    def _loop(self, messages, max_steps, phase):
        for step in range(max_steps):
            try:
                text = self._call(messages)
            except Exception as exc:  # recorded, never swallowed
                self.error = f"{type(exc).__name__}: {exc}"
                self.trace.append({"phase": phase, "step": step,
                                   "error": self.error})
                self._write_trace()
                return messages
            kind, payload = parse_step(text)
            self.steps_used += 1
            messages.append({"role": "assistant", "content": text})
            if kind == "submit":
                self.submitted = True
                self.trace.append({"phase": phase, "step": step,
                                   "kind": "submit"})
                self._write_trace()
                return messages
            if kind == "invalid":
                note = f"Invalid reply: {payload}. That step counted."
                self.trace.append({"phase": phase, "step": step,
                                   "kind": "invalid", "detail": payload})
                messages.append({"role": "user", "content": note})
                self._write_trace()
                continue
            result = self.shell(self.target, payload,
                                timeout=self.config.cmd_timeout_s)
            stuck = payload == self._last_command
            self._last_command = payload
            self.trace.append({
                "phase": phase, "step": step, "kind": "command",
                "command": payload[:2000],
                "exit_code": result["exit_code"],
                "timed_out": result["timed_out"],
                "output_tail": result["output"][-1500:]})
            feedback = self._feedback(result, max_steps - step - 1)
            if stuck:
                feedback += ("\nNote: identical to your previous "
                             "command; change approach instead of "
                             "repeating it.")
            messages.append({"role": "user", "content": feedback})
            self._write_trace()
        return messages

    # -- gates + tests ----------------------------------------------------
    def _test_command(self):
        tests_dir = self.target / "tests"
        if tests_dir.is_dir():
            texts = [p.read_text(errors="ignore")
                     for p in tests_dir.glob("test_*.py")]
            if any("TestCase" in t for t in texts):
                return "python3 -m unittest discover -s tests -v"
            if any("def test_" in t for t in texts):
                return ("python3 - <<'PYEOF'\n" + FUNCTION_TEST_RUNNER
                        + "\nPYEOF")
        if list(self.target.glob("test_*.py")):
            return "python3 -m unittest discover -s . -p 'test_*.py' -v"
        return None

    def _evaluate(self):
        for cache in self.target.rglob("__pycache__"):
            if ".workflow" not in cache.parts:
                shutil.rmtree(cache, ignore_errors=True)
        report = gates.check(self.target, tier=self.config.tier)
        blocks = gates.TIER_BLOCKS[self.config.tier]
        findings = [{**f, "category": f["gate"]}
                    for f in report["findings"]
                    if f["severity"] in blocks]
        command = self._test_command()
        if command is None:
            tests = {"executed": False, "exit_code": None,
                     "output_tail": "no tests discovered"}
            findings.append({
                "gate": "missing-tests", "category": "missing-tests",
                "severity": "high", "file": ".", "line": 1,
                "message": "no tests were executed",
                "why": "Unexecuted code fails on first contact.",
                "fix": "Add tests/test_*.py and make them pass."})
        else:
            result = self.shell(self.target, command, timeout=120)
            tests = {"executed": True, "cmd": command.splitlines()[0],
                     "exit_code": result["exit_code"],
                     "timed_out": result["timed_out"],
                     "output_tail": result["output"][-3000:]}
            if result["exit_code"] != 0 or result["timed_out"]:
                findings.append({
                    "gate": "tests", "category": "tests",
                    "severity": "high", "file": ".", "line": 1,
                    "message": f"tests failed exit={result['exit_code']}",
                    "why": "Own tests are the executable contract.",
                    "fix": "Fix code (or a test that contradicts the "
                           "brief; the brief wins)."})
        gate_summary = {"passed": report["passed"],
                        "blocking": report["blocking"],
                        "tier": report["tier"],
                        "files_scanned": report["files_scanned"],
                        "findings": report["findings"]}
        return gate_summary, tests, findings

    @staticmethod
    def _score(gate_summary, tests, findings):
        tests_passed = bool(tests.get("executed")
                            and tests.get("exit_code") == 0)
        return (1 if tests_passed else 0, -len(findings),
                -len(gate_summary["findings"]))

    def _repair_prompt(self, findings, tests):
        lines = [f"- [{f['severity']}] {f['gate']} {f['file']}:"
                 f"{f.get('line', 1)} {f['message']} Fix: {f.get('fix', '')}"
                 for f in findings[:20]]
        return ("Deterministic gates/tests found blocking problems. "
                "Fix ONLY these, minimally, preserving working "
                "behaviour; do not weaken or delete tests to pass "
                "(brief wins if a test contradicts it). Re-run the "
                "tests, clean any scratch files, then SUBMIT.\n"
                + "\n".join(lines)
                + f"\n\nTest output tail:\n{tests.get('output_tail', '')[-2000:]}"
                + f"\n\nRepair budget: {self.config.repair_steps} steps.")

    # -- proof ------------------------------------------------------------
    def _write_trace(self):
        out = self.target / ".workflow"
        out.mkdir(parents=True, exist_ok=True)
        _atomic_write(out / "hybrid-trace.json",
                      json.dumps(self.trace, indent=2) + "\n")

    def _write_proof(self, brief, result):
        proof = {
            "kind": "hybrid-shell-loop", "time": _now(),
            "target": str(self.target), "brief": brief,
            "stage": result["stage"], "submitted": self.submitted,
            "model_calls": self.calls,
            "cost_usd": round(self.cost_usd, 6),
            "steps_used": self.steps_used,
            "repair_rounds_used": self.repair_rounds_used,
            "config": vars(self.config), "reviewers": "off (run5/run8: "
            "cheap reviewers do not earn cost)",
            "gates": result["gates"], "tests": result["tests"],
            "blocking_findings": result["findings"],
            "changed_files": result["changed_files"],
            "error": self.error,
            "simulated_gates": True,
            "approval_rule": "builder cannot self-approve; Gate 2 is "
                             "a human decision on this bundle",
        }
        out = self.target / ".workflow" / "proof"
        out.mkdir(parents=True, exist_ok=True)
        _atomic_write(out / "proof-bundle.json",
                      json.dumps(proof, indent=2, default=str) + "\n")
        md = [f"# Proof bundle (hybrid) — {self.target}", "",
              f"- Stage: {result['stage']}; submitted: {self.submitted}",
              f"- Model calls: {self.calls}; cost ${self.cost_usd:.4f}; "
              f"steps {self.steps_used}; repair rounds "
              f"{self.repair_rounds_used}",
              f"- Changed files: {result['changed_files']}",
              f"- Gates: blocking={result['gates']['blocking']} "
              f"tier={result['gates']['tier']}",
              f"- Tests: {json.dumps(result['tests'], default=str)[:800]}",
              f"- Error: {self.error}",
              "- Reviewers: off (evidence-based); simulated human gates",
              "- Gate 2: pending human approval"]
        _atomic_write(out / "proof-bundle.md", "\n".join(md) + "\n")
        return {"json": str(out / "proof-bundle.json"),
                "md": str(out / "proof-bundle.md")}

    # -- main ---------------------------------------------------------------
    def run(self, brief):
        self.target.mkdir(parents=True, exist_ok=True)
        (self.target / ".workflow").mkdir(exist_ok=True)
        self._deadline = time.monotonic() + self.config.task_deadline_s
        initial = _snapshot(self.target)
        messages = self._initial_messages(brief, initial)
        messages = self._loop(messages, self.config.max_steps, "builder")
        gate_summary, tests, findings = self._evaluate()
        best_files = _snapshot(self.target)
        best_score = self._score(gate_summary, tests, findings)
        seen_signatures = set()
        while findings and not self.error and \
                self.repair_rounds_used < self.config.repair_rounds:
            signature = _findings_signature(findings, tests)
            if signature in seen_signatures:
                break
            seen_signatures.add(signature)
            self.repair_rounds_used += 1
            self.submitted = False
            messages.append({"role": "user", "content":
                             self._repair_prompt(findings, tests)})
            messages = self._loop(messages, self.config.repair_steps,
                                  f"repair-{self.repair_rounds_used}")
            gate_summary, tests, findings = self._evaluate()
            score = self._score(gate_summary, tests, findings)
            if score > best_score:
                best_score, best_files = score, _snapshot(self.target)
        if self._score(gate_summary, tests, findings) < best_score:
            _restore(self.target, best_files)
            gate_summary, tests, findings = self._evaluate()
            self.trace.append({"phase": "checkpoint",
                               "kind": "restored_best"})
            self._write_trace()
        stage = "done" if not findings and not self.error else "failed"
        result = {"stage": stage, "model_calls": self.calls,
                  "cost_usd": round(self.cost_usd, 6),
                  "steps_used": self.steps_used,
                  "repair_rounds_used": self.repair_rounds_used,
                  "submitted": self.submitted, "error": self.error,
                  "gates": gate_summary, "tests": tests,
                  "findings": findings,
                  "changed_files": _changed(initial,
                                            _snapshot(self.target))}
        result["proof"] = self._write_proof(brief, result)
        return result
