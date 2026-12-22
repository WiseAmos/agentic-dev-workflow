"""Hybrid-v2: hybrid shell loop + edge probes + tournament escalation.

Flow (cost-bounded, escalation-only):
1. Builder loop, gates/tests, bounded gate repair (v1, unchanged).
2. Edge-probe phase (1 adversary call): probes written from the
   brief/contracts + starter API surface only, run jailed from a
   separate _probes/ dir. Only clause-cited probes may force repair
   (<= probe_repair_rounds x probe_repair_steps); advisory probes go
   to the Gate 2 list. Passing cited probes ship as tests.
3. Tournament (failure-only): if blocking findings, unexecuted tests
   or cited probe failures remain, two attempts run in parallel in
   separate workspaces (minimal-diff from the incumbent vs
   rewrite-from-contract from the starter), scored deterministically
   against the incumbent; losers are discarded, all calls/cost count.

Ablation: config.use_probes / use_tournament toggle each lever; with
both off this is exactly v1. Budget: every model call goes through
the same model/budget tracker as the builder; tournament is skipped
when remaining budget or deadline headroom is too small. State is
checkpointed to .workflow/hybrid-v2-state.json after each phase.
"""
import json
import re
import shutil
import time
from pathlib import Path

from . import quality
from .hybrid import HybridConfig, HybridRunner, _changed, _restore, \
    _snapshot, _findings_signature
from .runner_support import _atomic_write, _now
from .tournament import TournamentMixin


class HybridV2Runner(TournamentMixin, HybridRunner):
    def __init__(self, target, model, config=None, contracts=None,
                 shell_runner=None, model_factory=None):
        kwargs = {}
        if shell_runner is not None:
            kwargs["shell_runner"] = shell_runner
        super().__init__(target, model=model,
                         config=config or HybridConfig.v2(),
                         contracts=contracts, **kwargs)
        # Tournament attempts run in parallel threads; a factory gives
        # each its own model instance sharing one budget tracker.
        # Default reuses self.model (real adapters are stateless apart
        # from the locked budget tracker; FakeModel is not).
        self.model_factory = model_factory
        self.probes = []
        self.probe_results = {}
        self.probe_import_error = None
        self.probe_error = None
        self.probe_repair_rounds_used = 0
        self.tournament = {"triggered": False, "reasons": []}
        self.advisory = []
        self.wall_s = {}
        self._brief = ""
        self._initial = {}

    # -- helpers ------------------------------------------------------
    def _budget_remaining(self):
        budget = getattr(self.model, "budget", None)
        if budget is None:
            return None
        snap = budget.snapshot()
        return snap["cap_usd"] - snap["spent_usd"]

    def _cited(self):
        return [p for p in self.probes
                if p["advisory_reason"] is None]

    def _cited_failures(self):
        return [p for p in self._cited()
                if not self.probe_results.get(p["name"], {})
                .get("passed")]

    def _write_v2_state(self, phase):
        state = {
            "kind": "hybrid-v2", "phase": phase, "time": _now(),
            "config": {k: getattr(self.config, k) for k in (
                "use_probes", "use_tournament", "max_probes",
                "probe_repair_rounds", "probe_repair_steps",
                "tournament_steps", "tournament_repair_rounds")},
            "model_calls": self.calls,
            "cost_usd": round(self.cost_usd, 6),
            "wall_s": {k: round(v, 3) for k, v in self.wall_s.items()},
            "probes": [{k: p[k] for k in (
                "name", "clause", "category", "cited",
                "advisory_reason")} for p in self.probes],
            "probe_results": {k: v["passed"] for k, v in
                              self.probe_results.items()},
            "probe_error": self.probe_error,
            "probe_import_error": bool(self.probe_import_error),
            "probe_repair_rounds_used": self.probe_repair_rounds_used,
            "tournament": self.tournament,
            "gate2_advisory": self.advisory,
        }
        out = self.target / ".workflow"
        out.mkdir(parents=True, exist_ok=True)
        _atomic_write(out / "hybrid-v2-state.json",
                      json.dumps(state, indent=2, default=str) + "\n")
        return state

    # -- probe phase ----------------------------------------------------
    def _api_surface(self):
        lines = []
        for rel, data in sorted(self._initial.items()):
            if not rel.endswith(".py"):
                continue
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                continue
            sigs = [ln.rstrip() for ln in text.splitlines()
                    if re.match(r"(class|def|    def) \w+", ln)]
            if sigs:
                lines.append(f"## {rel}\n" + "\n".join(sigs[:60]))
        return "\n\n".join(lines) or "(no starter API; brief defines it)"

    def _probe_prompt(self):
        contracts = "\n\n".join(
            f"## {n}\n{t}" for n, t in sorted(self.contracts.items())
        ) or "(none supplied)"
        return [
            {"role": "system", "content":
             "You are an adversarial test writer. You have NOT seen the "
             "implementation; the brief and contracts are the only "
             "source of truth. Write edge-case probes that a correct "
             "implementation must pass and a sloppy one would fail: "
             "boundaries, empty/duplicate inputs, authorisation/IDOR, "
             "pagination edges, overflow/large values, idempotency, "
             "error shapes, ordering. Do not invent behaviour the "
             "brief does not state; where it is ambiguous, skip it.\n"
             f"Reply with exactly ONE ```python fence containing at "
             f"most {self.config.max_probes} module-level functions "
             "named test_probe_*. Rules:\n"
             "- Immediately above each function, two comment lines:\n"
             "  # CLAUSE: \"<verbatim quote copied from the brief or "
             "contracts>\"\n"
             "  # CATEGORY: boundary|empty|duplicate|authz|pagination|"
             "overflow|idempotency|error-shape|ordering|other\n"
             "- Import the implementation INSIDE each function; header "
             "imports stdlib only. No pytest, no print, no files, no "
             "network, no sleep, no randomness.\n"
             "- Every probe must assert exact expected behaviour "
             "(assert / assertRaises-style try). Probes without a "
             "verbatim clause are discarded as advisory."},
            {"role": "user", "content":
             f"Brief:\n{self._brief}\n\nContracts:\n{contracts}\n\n"
             f"Starter API surface (signatures only):\n"
             f"{self._api_surface()}\n\nWrite the probes:"}]

    def _run_probes(self, root=None):
        """Materialise runnable probes in _probes/, run jailed, clean
        up. Returns (results, import_error). No model calls."""
        root = Path(root or self.target)
        probes = quality.runnable(self.probes)
        if not probes:
            return {}, None
        probe_dir = root / "_probes"
        probe_dir.mkdir(parents=True, exist_ok=True)
        try:
            (probe_dir / "test_probes.py").write_text(
                quality.probe_file_source(
                    probes, probes[0].get("header_imports", ())))
            result = self.shell(
                root, "python3 - <<'PYEOF'\n" + quality.PROBE_RUNNER
                + "\nPYEOF", timeout=60)
            return quality.parse_probe_output(result["output"])
        finally:
            shutil.rmtree(probe_dir, ignore_errors=True)

    def _probe_phase(self, messages, tests):
        started = time.monotonic()
        remaining = self._budget_remaining()
        if remaining is not None and remaining <= 0:
            self.probe_error = "skipped: budget exhausted"
        elif not tests.get("executed"):
            # Code may not even import; probe failures would be noise.
            # Tournament (if on) gets the gate findings instead.
            self.probe_error = "skipped: own tests not executed"
        else:
            try:
                text = self._call(self._probe_prompt())
            except Exception as exc:  # probe failure never fails build
                self.probe_error = f"{type(exc).__name__}: {exc}"
            else:
                modules = {Path(r).stem for r in _snapshot(self.target)
                           if r.endswith(".py")}
                self.probes = quality.parse_probes(
                    text, self._brief, self.contracts, modules,
                    max_probes=self.config.max_probes)
                self.probe_results, self.probe_import_error = \
                    self._run_probes()
                if self.probe_import_error:
                    # Header import broke: probe-side fault, advisory.
                    self.advisory.append({
                        "kind": "probe-import-error",
                        "detail": self.probe_import_error[-500:]})
                    self.probe_results = {}
        self._collect_advisory()
        self.wall_s["probe"] = time.monotonic() - started
        self.trace.append({"phase": "probe", "kind": "probes",
                           "cited": len(self._cited()),
                           "advisory": len(self.probes) - len(self._cited()),
                           "error": self.probe_error})
        self._write_trace()
        self._write_v2_state("probe")
        return messages

    def _collect_advisory(self):
        self.advisory = [a for a in self.advisory
                         if a["kind"] != "probe"]
        for probe in self.probes:
            if probe["advisory_reason"] is None:
                continue
            result = self.probe_results.get(probe["name"])
            self.advisory.append({
                "kind": "probe", "name": probe["name"],
                "category": probe["category"],
                "clause": probe["clause"],
                "reason": probe["advisory_reason"],
                "ran": result is not None,
                "passed": result["passed"] if result else None,
                "note": "advisory only: not repair-forcing, not shipped"})

    def _probe_repair_prompt(self, failures):
        blocks = []
        for probe in failures:
            error = self.probe_results.get(probe["name"], {}) \
                .get("error", "")
            blocks.append(
                f"Probe {probe['name']} [{probe['category']}] cites: "
                f"\"{probe['clause']}\"\n{probe['code']}\n"
                f"Failure:\n{error[-800:]}")
        return ("Adversarial edge probes derived from the brief failed. "
                "The brief is the source of truth: fix the "
                "implementation so each cited clause holds, minimally, "
                "preserving passing behaviour. Do not edit or delete "
                "tests, do not special-case probe inputs. Re-run your "
                "tests, clean scratch files, then SUBMIT.\n\n"
                + "\n\n".join(blocks)
                + f"\n\nRepair budget: "
                  f"{self.config.probe_repair_steps} steps.")

    # -- shipping probes --------------------------------------------------
    def _ship_probes(self):
        passing = [p for p in self._cited()
                   if self.probe_results.get(p["name"], {})
                   .get("passed")]
        if not passing:
            return None
        tests_dir = self.target / "tests"
        tests_dir.mkdir(parents=True, exist_ok=True)
        dest = tests_dir / "test_probes.py"
        if dest.exists() and "Adversarial edge probes" not in \
                dest.read_text(errors="ignore"):
            dest = tests_dir / "test_probes_v2.py"
        dest.write_text(quality.probe_file_source(
            passing, passing[0].get("header_imports", ())))
        return str(dest.relative_to(self.target))

    # -- main ---------------------------------------------------------------
    def run(self, brief):
        self._brief = brief
        self.target.mkdir(parents=True, exist_ok=True)
        (self.target / ".workflow").mkdir(exist_ok=True)
        self._deadline = time.monotonic() + self.config.task_deadline_s
        started = time.monotonic()
        self._initial = _snapshot(self.target)
        messages = self._initial_messages(brief, self._initial)
        messages = self._loop(messages, self.config.max_steps, "builder")
        gate_summary, tests, findings = self._evaluate()
        gate_summary, tests, findings, messages = self._gate_repair(
            messages, gate_summary, tests, findings)
        if self.config.use_probes and not self.error:
            messages = self._probe_phase(messages, tests)
            gate_summary, tests, findings, messages = \
                self._probe_repair(messages, gate_summary, tests,
                                   findings)
        findings, tests, new_gates = self._tournament(findings, tests)
        if new_gates is not None:
            gate_summary = new_gates
        shipped, gate_summary, tests, findings = \
            self._ship_and_verify(gate_summary, tests, findings)
        cited_failures = self._cited_failures() \
            if self.config.use_probes else []
        for probe in cited_failures:
            self.advisory.append({
                "kind": "cited-probe-failure", "name": probe["name"],
                "category": probe["category"],
                "clause": probe["clause"],
                "note": "cited probe still failing after bounded "
                        "repair/tournament; Gate 2 decision"})
        self.wall_s["total"] = time.monotonic() - started
        result = self._result(gate_summary, tests, findings,
                              shipped, cited_failures)
        self._write_v2_state("final")
        result["proof"] = self._write_proof(brief, result)
        return result

    def _ship_and_verify(self, gate_summary, tests, findings):
        shipped = self._ship_probes() if self.config.use_probes else None
        if not shipped:
            return None, gate_summary, tests, findings
        gate_summary, tests, findings = self._evaluate()
        if any(shipped in str(f.get("file", "")) for f in findings):
            # Shipped probes must never block the build they guard.
            (self.target / shipped).unlink(missing_ok=True)
            self.advisory.append({
                "kind": "probe-ship-reverted", "file": shipped,
                "note": "shipped probes tripped gates; removed"})
            shipped = None
            gate_summary, tests, findings = self._evaluate()
        return shipped, gate_summary, tests, findings

    def _result(self, gate_summary, tests, findings, shipped,
                cited_failures):
        stage = "done" if not findings and not self.error \
            and not cited_failures else "failed"
        result = {
            "stage": stage, "model_calls": self.calls,
            "cost_usd": round(self.cost_usd, 6),
            "steps_used": self.steps_used,
            "repair_rounds_used": self.repair_rounds_used,
            "submitted": self.submitted, "error": self.error,
            "gates": gate_summary, "tests": tests,
            "findings": findings,
            "changed_files": _changed(self._initial,
                                      _snapshot(self.target)),
            "hybrid_v2": {
                "use_probes": self.config.use_probes,
                "use_tournament": self.config.use_tournament,
                "probe_cited": len(self._cited()),
                "probe_advisory": len(self.probes) - len(self._cited()),
                "probe_passed": len(self._cited()) - len(cited_failures),
                "probe_error": self.probe_error,
                "probe_repair_rounds_used":
                    self.probe_repair_rounds_used,
                "shipped_probes_file": shipped,
                "tournament": self.tournament,
                "gate2_advisory": self.advisory,
                "wall_s": {k: round(v, 3)
                           for k, v in self.wall_s.items()},
            }}
        return result

    def _gate_repair(self, messages, gate_summary, tests, findings):
        best_files = _snapshot(self.target)
        best_score = self._score(gate_summary, tests, findings)
        seen = set()
        while findings and not self.error and \
                self.repair_rounds_used < self.config.repair_rounds:
            signature = _findings_signature(findings, tests)
            if signature in seen:
                break
            seen.add(signature)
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
        return gate_summary, tests, findings, messages

    def _probe_repair(self, messages, gate_summary, tests, findings):
        while self._cited_failures() and not self.error and \
                self.probe_repair_rounds_used < \
                self.config.probe_repair_rounds:
            failures = self._cited_failures()
            before_files = _snapshot(self.target)
            before_key = (len(self._cited()) - len(failures),
                          self._score(gate_summary, tests, findings))
            self.probe_repair_rounds_used += 1
            self.submitted = False
            messages.append({"role": "user", "content":
                             self._probe_repair_prompt(failures)})
            messages = self._loop(
                messages, self.config.probe_repair_steps,
                f"probe-repair-{self.probe_repair_rounds_used}")
            new_gates, new_tests, new_findings = self._evaluate()
            self.probe_results, self.probe_import_error = \
                self._run_probes()
            after_key = (len(self._cited())
                         - len(self._cited_failures()),
                         self._score(new_gates, new_tests, new_findings))
            if after_key < before_key:
                # Repair degraded probe/test state: restore best-so-far
                # and stop spending on this lever.
                _restore(self.target, before_files)
                gate_summary, tests, findings = self._evaluate()
                self.probe_results, _err = self._run_probes()
                self.trace.append({"phase": "probe-repair",
                                   "kind": "restored_best"})
                self._write_trace()
                break
            gate_summary, tests, findings = \
                new_gates, new_tests, new_findings
        self._collect_advisory()
        self._write_v2_state("probe-repair")
        return gate_summary, tests, findings, messages

    def _write_proof(self, brief, result):
        proof_paths = super()._write_proof(brief, result)
        v2 = result.get("hybrid_v2", {})
        proof_file = Path(proof_paths["json"])
        proof = json.loads(proof_file.read_text())
        proof["kind"] = "hybrid-v2"
        proof["hybrid_v2"] = v2
        _atomic_write(proof_file,
                      json.dumps(proof, indent=2, default=str) + "\n")
        md_file = Path(proof_paths["md"])
        lines = [md_file.read_text().rstrip(), "",
                 "## Hybrid-v2 quality levers",
                 f"- Probes: cited={v2.get('probe_cited')} "
                 f"passed={v2.get('probe_passed')} "
                 f"advisory={v2.get('probe_advisory')} "
                 f"error={v2.get('probe_error')} "
                 f"repair_rounds={v2.get('probe_repair_rounds_used')} "
                 f"shipped={v2.get('shipped_probes_file')}",
                 f"- Tournament: {json.dumps(v2.get('tournament'), default=str)[:900]}",
                 f"- Gate 2 advisory: "
                 f"{json.dumps(v2.get('gate2_advisory'), default=str)[:1200]}",
                 f"- Wall seconds by phase: {v2.get('wall_s')}"]
        _atomic_write(md_file, "\n".join(lines) + "\n")
        return proof_paths
