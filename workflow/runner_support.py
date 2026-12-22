"""Runner support mixin: contracts, gates/tests, reviewers, prompts, proof.

Split from runner.py so the harness passes its own file-size gate.
Methods assume Runner attributes (target, config, _call_model, _parse,
_event, _jail_list). Builder cannot self-approve; simulated gates labelled.
"""
import hashlib
import json
from datetime import datetime, timezone

from . import gates, ledger as ledger_mod
from .model import ModelError
from .templates import CONTRACTS, PROMPTS
from .parse_files import parse_builder_files  # noqa: F401  (re-export)
from .tools import JailError

BLOCKING_SEVERITIES = {"critical", "high"}


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _finding(gate, severity, file, message, category=None, why="", fix=""):
    return {"gate": gate, "severity": severity, "file": str(file), "line": 1,
            "message": message, "category": category or gate,
            "why": why, "fix": fix}


def _signature(findings):
    parts = sorted(f"{f['gate']}|{f['file']}|{f['message']}" for f in findings)
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()


def _truncate(text, limit):
    text = str(text)
    return text if len(text) <= limit else text[:limit] + "\n...[truncated]"


def _model_name(model):
    if model is None:
        return None
    for attr in ("name", "model"):
        value = getattr(model, attr, None)
        if isinstance(value, str) and value:
            return value
    return type(model).__name__


def _norm_paths(entries):
    paths = [str(e).replace(chr(92), "/").strip("/") for e in entries or []]
    return sorted({p for p in paths
                   if p and not p.startswith((".workflow/", ".git/"))})


def _atomic_write(path, text):
    import os
    from pathlib import Path
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    tmp.write_text(text)
    os.replace(tmp, path)


def _safe_rel(name):
    from pathlib import Path
    rel = str(name).replace("\\", "/").strip("/")
    if not rel or rel.startswith("/") or ".." in Path(rel).parts:
        raise ValueError(f"unsafe relative path: {name!r}")
    return rel



FUNCTION_TEST_RUNNER = """import importlib.util, inspect, pathlib, sys, traceback
sys.path.insert(0, ".")
passed = failed = skipped = 0
for path in sorted(pathlib.Path("tests").glob("test_*.py")):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except Exception:
        failed += 1; traceback.print_exc(); continue
    cases = [(n, getattr(mod, n)) for n in dir(mod)
             if n.startswith("test_") and callable(getattr(mod, n))]
    for name in dir(mod):
        obj = getattr(mod, name)
        if inspect.isclass(obj) and name.startswith("Test"):
            inst = obj()
            cases += [(f"{name}.{m}", getattr(inst, m)) for m in dir(inst)
                      if m.startswith("test_")]
    for name, fn in cases:
        if inspect.signature(fn).parameters:
            skipped += 1; continue
        try:
            fn(); passed += 1
        except Exception:
            failed += 1; print("FAIL", path, name); traceback.print_exc()
print(f"function tests: {passed} passed, {failed} failed, {skipped} skipped")
sys.exit(1 if failed or passed == 0 else 0)
"""

class RunnerSupport:
    """Contracts/gates/review/proof behaviour for Runner."""

    def _builder_messages(self, state, jail, repair):
        schema = ('Return files as labelled code fences: ```path/to/file.py '
                  'then full content then ```. One fence per file. '
                  "Full contents, not diffs, never truncated. "
                  "Include tests/test_*.py (stdlib unittest TestCase style, "
                  "no pytest) exercising the brief's main "
                  "paths; unexecuted code is not done. "
                  "On repair: minimal change, preserve working code, "
                  "fix ONLY listed findings. "
                  "Never modify locked prefixes: "
                  + ", ".join(self.config["locked_prefixes"] or []))
        repair_text = (json.dumps(repair, indent=2) if repair
                       else "(none; first build)")
        bodies, budget = [], 24000
        for rel in self._jail_list(jail)[:50]:
            if budget <= 0:
                break
            try:
                body = _truncate(jail.read(rel), min(6000, budget))
            except (JailError, OSError, ValueError):
                continue
            bodies.append(f"## {rel}\n{body}")
            budget -= len(body)
        user = (f"Brief:\n{state['brief']}\n\nContracts:\n"
                f"{self._contracts_text(state)}\n\nRefusal ledger:\n"
                f"{json.dumps(self._ledger_summary(), default=str)[:2000]}\n\n"
                f"Existing files: {self._jail_list(jail)[:200]}\n"
                f"Existing file contents:\n" + "\n\n".join(bodies) + "\n"
                f"Tier: {self.config['tier']}; max diff lines: "
                f"{self.config['max_diff_lines']}; test_cmd: "
                f"{self.config['test_cmd']}\n\n"
                f"Repair these blocking findings:\n{repair_text}")
        return [{"role": "system",
                 "content": PROMPTS["builder"] + "\n" + schema},
                {"role": "user", "content": user}]

    def _reviewer_messages(self, state, jail, changed, role):
        schema = ('Severity calibration: critical/high ONLY for security, '
                  'data loss, or brief-contract correctness violations you '
                  'can cite; style/complexity/DSA-style concerns are '
                  'medium at most. Do not invent requirements not in brief. '
                  'Return ONLY JSON {"verdict": "approve"|"reject", '
                  '"findings": [{"severity": "critical|high|medium|low", '
                  '"category": str, "file": str, "message": str}]}.')
        bodies = []
        for rel in changed[:10]:
            try:
                bodies.append(f"## {rel}\n{_truncate(jail.read(rel), 4000)}")
            except (JailError, OSError, ValueError):
                bodies.append(f"## {rel}\n(unreadable)")
        user = (f"Brief:\n{state['brief']}\n\nContracts:\n"
                f"{self._contracts_text(state)}\n\nChanged files: {changed}\n\n"
                + "\n\n".join(bodies)
                + f"\n\nGates: {json.dumps(state.get('gates_result'), default=str)[:1500]}"
                + f"\nTests: {json.dumps(state.get('tests_result'), default=str)[:1000]}")
        return [{"role": "system",
                 "content": PROMPTS[role] + "\n" + schema},
                {"role": "user", "content": user}]

    # -- proof bundle ------------------------------------------------------------
    def _ablation(self):
        cfg = self.config
        return {"contracts_disabled": not cfg["use_contracts"],
                "gates_disabled": not cfg["use_gates"],
                "reviewers_disabled": not cfg["use_reviewers"],
                "ledger_disabled": not cfg["use_ledger"]}

    def _proof_dict(self, state):
        approvals = state.get("approvals", {})
        return {
            "target": str(self.target), "stage": state["stage"],
            "brief": state["brief"], "builder": state["builder"],
            "model": state.get("model"), "model_calls": state["model_calls"],
            "model_call_log": state.get("model_call_log", []),
            "rounds": state["rounds"], "attempts": state["attempts"],
            "config": {k: v for k, v in self.config.items()},
            "ablation": self._ablation(),
            "contracts": state.get("contracts", []),
            "acceptance_tests": state.get("acceptance_tests", []),
            "locked_prefixes": self.config["locked_prefixes"],
            "approvals": approvals,
            "simulated_gates": {g: bool((approvals.get(g) or {}).get("simulated"))
                                for g in ("gate1", "gate2")},
            "gates": state.get("gates_result"),
            "tests": state.get("tests_result"),
            "reviewers": state.get("reviewers", []),
            "changed_files": state.get("changed_files", []),
            "diff_lines": state.get("diff_lines", 0),
            "findings": state.get("findings", []),
            "ledger_summary": self._ledger_summary(),
            "approval_rule": "Approver must differ from builder; builder "
                             "cannot self-approve either gate. Simulated "
                             "approvals are labelled and are not human sign-off.",
            "generated_at": _now(),
        }

    def _proof_md(self, proof):
        lines = [f"# Proof bundle — {proof['target']}", "",
                 f"- Stage: {proof['stage']}; builder: {proof['builder']}; "
                 f"model: {proof['model']} ({proof['model_calls']} calls); "
                 f"rounds: {proof['rounds']}",
                 f"- Ablation: {proof['ablation']}",
                 f"- Simulated gates: {proof['simulated_gates']} "
                 "(simulated is not human sign-off)",
                 f"- Changed files: {proof['changed_files']} "
                 f"(approx {proof['diff_lines']} lines)", "",
                 "## Contracts (Gate 1)",
                 f"- Contracts: {proof['contracts']}",
                 f"- Acceptance tests (locked): {proof['acceptance_tests']}",
                 f"- Gate 1: {proof['approvals'].get('gate1')}", "",
                 "## Gates", f"- {json.dumps(proof['gates'], default=str)[:2000]}",
                 "", "## Tests",
                 f"- {json.dumps(proof['tests'], default=str)[:1000]}", "",
                 "## Reviewers"]
        lines += [f"- {r.get('role')}: {r.get('verdict', 'skipped')} "
                  f"({len(r.get('findings', []))} findings)"
                  for r in proof["reviewers"]] or ["- none"]
        lines += ["", "## Ledger",
                  f"- {json.dumps(proof['ledger_summary'], default=str)[:1000]}",
                  "", "## Gate 2 approval",
                  f"- Rule: {proof['approval_rule']}",
                  f"- Gate 2: {proof['approvals'].get('gate2', 'pending')}"]
        return "\n".join(lines) + "\n"

    def _write_proof(self, state):
        proof = self._proof_dict(state)
        out = self.target / ".workflow" / "proof"
        _atomic_write(out / "proof-bundle.json",
                      json.dumps(proof, indent=2, default=str) + "\n")
        _atomic_write(out / "proof-bundle.md", self._proof_md(proof))
        state["proof"] = {"md": str(out / "proof-bundle.md"),
                          "json": str(out / "proof-bundle.json")}
        self._event(state, "proof_written", **state["proof"])
        return state["proof"]
    def _prepare_contracts(self, state, contracts):
        if not self.config["use_contracts"]:
            return []
        supplied = contracts or None
        if supplied is None:
            supplied = self._planner_contracts(state)
        if not isinstance(supplied, dict) or not supplied:
            raise ValueError("contracts must be a non-empty dict name->content")
        names = []
        for name, content in sorted(supplied.items()):
            rel = _safe_rel(name)
            if not isinstance(content, str) or not content.strip():
                raise ValueError(f"contract {rel} content must be non-empty str")
            _atomic_write(self.target / ".workflow" / rel, content)
            names.append(rel)
        self._event(state, "contracts_written", contracts=names)
        self._save(state)
        return names

    def _planner_contracts(self, state):
        schema = ('Return ONLY JSON {"contracts": {"intake.md": "...", '
                  '"architecture-contract.md": "...", '
                  '"acceptance-checklist.md": "..."}} with full markdown '
                  "content for each, Status: DRAFT lines included.")
        guidance = "\n\n".join(f"## Template {k}\n{_truncate(v, 1200)}"
                               for k, v in CONTRACTS.items())
        messages = [
            {"role": "system", "content": PROMPTS["planner"] + "\n" + schema},
            {"role": "user", "content": f"Brief:\n{state['brief']}\n\n{guidance}"}]
        data = self._parse(self._call_model(state, "planner", messages, 0.2, 6000))
        contracts = data.get("contracts")
        if not isinstance(contracts, dict) or not contracts:
            raise ValueError("planner returned no contracts object")
        return contracts

    def _contracts_text(self, state):
        if not self.config["use_contracts"]:
            return "(contracts disabled by ablation)"
        parts = []
        for name in state.get("contracts", []):
            path = self.target / ".workflow" / name
            if path.exists():
                parts.append(f"## {name}\n{_truncate(path.read_text(), 3000)}")
        return "\n\n".join(parts) or "(no contracts on disk)"

    def _ledger_summary(self):
        if not self.config["use_ledger"]:
            return {"skipped": True, "ablation": True}
        entries = ledger_mod.load(self._ledger_path())
        return {**ledger_mod.summary(entries), "recent": entries[-5:]}

    def _ledger_path(self):
        return str(self.target / ".workflow" / "refusal-ledger.json")

    # -- gates (human approval) ------------------------------------------------
    def _gates_and_tests(self, state, jail):
        findings = []
        if self.config["use_gates"]:
            result = gates.check(self.target, tier=self.config["tier"])
            blocks = gates.TIER_BLOCKS[self.config["tier"]]
            state["gates_result"] = {
                "passed": result["passed"], "blocking": result["blocking"],
                "tier": result["tier"], "files_scanned": result["files_scanned"],
                "findings": result["findings"]}
            findings += [{**f, "category": f["gate"]}
                         for f in result["findings"]
                         if f["severity"] in blocks]
        else:
            state["gates_result"] = {"passed": None, "skipped": True,
                                     "ablation": True}
        findings += self._run_tests(state, jail)
        return findings


    def _function_test_argv(self):
        runner = self.target / ".workflow" / "function_test_runner.py"
        runner.parent.mkdir(parents=True, exist_ok=True)
        runner.write_text(FUNCTION_TEST_RUNNER)
        return ["python3", ".workflow/function_test_runner.py"]

    def _run_tests(self, state, jail):
        argv = self.config["test_cmd"]
        if not argv and (self.target / "tests").is_dir():
            texts = [f.read_text(errors="ignore") for f in
                     (self.target / "tests").glob("test_*.py")]
            if any("TestCase" in t for t in texts):
                argv = ["python3", "-m", "unittest", "discover", "-s", "tests"]
            elif any("def test_" in t for t in texts):
                # Bench run7: builders write pytest-style function tests;
                # pytest is not installed, so missing-tests blocked 46
                # rounds. Run them with a stdlib function-test runner.
                argv = self._function_test_argv()
        if not argv:
            state["tests_result"] = {"skipped": True,
                                     "reason": "no test_cmd configured"}
            # Bench run6: 270-line greenfield shipped unexecuted and
            # scored 0/19 on a str/bytes bug. Substantial change with
            # no tests executed blocks; small slices are exempt.
            if self.config["use_gates"] and \
                    state.get("diff_lines", 0) >= 80:
                return [_finding(
                    "missing-tests", "high", ".",
                    "substantial change but no tests were executed",
                    why="Unexecuted code fails on first contact "
                        "(type/API drift static gates cannot see).",
                    fix="Add tests/test_*.py covering the brief's main "
                        "paths and edge cases; they will be auto-run.")]
            return []
        try:
            result = jail.run(argv, timeout=self.config["test_timeout_s"])
        except (JailError, OSError, ValueError) as exc:
            result = {"exit_code": None, "stdout_tail": "",
                      "stderr_tail": str(exc), "timed_out": False}
        state["tests_result"] = {"cmd": argv, **result}
        if result["exit_code"] == 0 and not result["timed_out"]:
            return []
        tail = _truncate(result.get("stderr_tail") or
                         result.get("stdout_tail") or "", 500)
        return [_finding("tests", "high", ".",
                         f"test command failed exit={result['exit_code']} "
                         f"timed_out={result['timed_out']}: {tail}",
                         why="Acceptance tests are the locked contract.",
                         fix="Fix code, not the locked tests.")]

    def _reviewers(self, state, jail, changed, prior_findings=()):
        if prior_findings:
            # Gates/tests already block this round; reviewer calls now
            # would review code about to be repaired. Run reviewers
            # once, on the round that passes deterministic checks.
            state["reviewers"] = [
                {"role": r, "skipped": True,
                 "reason": "deterministic findings block this round"}
                for r in ("reviewer", "adversarial")]
            return []
        if not self.config["use_reviewers"]:
            state["reviewers"] = [{"role": "reviewer", "skipped": True,
                                   "ablation": True},
                                  {"role": "adversarial", "skipped": True,
                                   "ablation": True}]
            return []
        verdicts, findings = [], []
        for role in ("reviewer", "adversarial"):  # fresh call each, no history
            verdict, found = self._one_reviewer(state, jail, changed, role)
            verdicts.append(verdict)
            findings += found
        state["reviewers"] = verdicts
        return findings

    def _one_reviewer(self, state, jail, changed, role):
        messages = self._reviewer_messages(state, jail, changed, role)
        text = self._call_model(state, role, messages, 0.0, 2000)
        try:
            data = self._parse(text)
            verdict = str(data.get("verdict", "")).lower()
            verdict = {"approved": "approve", "pass": "approve",
                       "rejected": "reject", "fail": "reject"}.get(
                           verdict, verdict)
            raw = data.get("findings")
            if raw is None:
                raw = []
            if isinstance(raw, dict):
                raw = [raw]
            if verdict not in ("approve", "reject") or not isinstance(raw, list):
                raise ValueError("reviewer JSON needs verdict approve|reject "
                                 "and findings list")
        except (ValueError, ModelError) as err:
            found = [_finding(f"reviewer:{role}", "high", ".", str(err),
                              category="reviewer-output",
                              why="Unparseable review is not an approval; "
                                  "recorded for the human gate. Builder "
                                  "repair cannot fix reviewer formatting, "
                                  "so it does not block (bench run3 churn).",
                              fix="Return the reviewer JSON schema.")]
            return {"role": role, "verdict": "reject", "findings": found,
                    "advisory": True}, []
        found = [self._reviewer_finding(role, f) for f in raw
                 if isinstance(f, dict)]
        # Data-driven (bench run3): cheap reviewers invent high-severity
        # correctness claims on code passing all hidden tests, and repair
        # churn degrades it. Reviewer findings block only when critical,
        # or high in a security/data-loss category; the rest are advisory
        # in the proof bundle for the human gate.
        sec_cats = ("security", "authz", "idor", "injection", "secret",
                    "data-loss", "auth", "xss", "ssrf", "leak")
        blocking = [f for f in found if f["severity"] == "critical" or
                    (f["severity"] == "high" and any(
                        c in f["category"].lower() for c in sec_cats))]
        # A bare "reject" with no critical/security-high finding is
        # advisory for the human gate, not a repair trigger: cheap
        # reviewers reject correct code (run3: 33/33 hidden, never
        # approved) and repair churn degrades it.
        advisory = not self.config.get("reviewer_blocking")
        return {"role": role, "verdict": verdict, "findings": found,
                "advisory": advisory}, ([] if advisory else blocking)

    def _reviewer_finding(self, role, raw):
        severity = str(raw.get("severity", "medium")).lower()
        if severity not in gates.SEV_ORDER:
            severity = "medium"
        return _finding(f"reviewer:{role}", severity,
                        raw.get("file", "."), str(raw.get("message", "")),
                        category=str(raw.get("category", "review")),
                        why=str(raw.get("why", "")), fix=str(raw.get("fix", "")))
