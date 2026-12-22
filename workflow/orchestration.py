"""V3 orchestration: one writer, many read-only challengers.

Composes the hybrid builder (sole writer) with ablatable challenger
phases, all default OFF so plain hybrid behaviour is unchanged:
builder -> gate repair -> [probes/tournament if flagged] ->
fresh-context verifier -> external tools -> mutation -> proof.
Challengers collaborate through the typed blackboard (when on):
contract, gate findings, verifier claims/verdicts, tool evidence,
mutation evidence and decisions are appended with provenance;
checkpoint restores and tournament wins retract the superseded
gate-finding entry instead of mutating history. Repair happens
only on mechanically verified evidence (see verifier.py); external
high/critical findings block, mutation survivors advise.
"""
import json
import time
from pathlib import Path

from . import external_tools, mutation
from .blackboard import Blackboard, snapshot_hash
from .hybrid import HybridConfig, _changed, _snapshot
from .hybrid_v2 import HybridV2Runner
from .runner_support import _atomic_write
from .verifier import VerifierMixin


class OrchestratedRunner(VerifierMixin, HybridV2Runner):
    def __init__(self, target, model, config=None, contracts=None,
                 shell_runner=None, model_factory=None):
        super().__init__(
            target, model=model,
            config=config or HybridConfig.orchestration(),
            contracts=contracts, shell_runner=shell_runner,
            model_factory=model_factory)
        self.blackboard = None
        self.verifier_stats = {"claims": 0, "verified": 0,
                               "advisory": 0, "refuted": 0,
                               "unresolved": 0,
                               "repair_rounds_used": 0,
                               "error": None, "skipped": None,
                               "findings": []}
        self.external_stats = {"findings": [], "findings_total": 0,
                               "tools": {}, "ran": 0, "skipped": 0,
                               "skip_reason": None}
        self.mutation_stats = {"attempted": 0, "killed": 0,
                               "survived": 0, "inconclusive": 0,
                               "score": None, "mutants": [],
                               "skipped": None}
        self._ext_active = False
        self._ext_cache = {}
        self._gate_entry_id = None

    # -- blackboard -----------------------------------------------------
    def _bb(self, kind, author, phase, claim, evidence=None,
            parents=None):
        if self.blackboard is None:
            return None
        return self.blackboard.append(
            kind, author, phase, claim, evidence=evidence,
            parents=parents,
            snapshot=snapshot_hash(_snapshot(self.target)))

    def _bb_gate_findings(self, phase, findings, tests):
        entry = self._bb(
            "finding", "gates", phase,
            f"{len(findings)} blocking finding(s); tests "
            f"executed={tests.get('executed')} "
            f"exit={tests.get('exit_code')}",
            evidence={"findings": [
                {k: f.get(k) for k in ("gate", "severity", "file",
                                       "line", "message")}
                for f in findings[:20]]})
        if entry:
            self._gate_entry_id = entry["id"]
        return entry

    def _bb_retract_gate_entry(self, phase, reason):
        if self.blackboard is not None and self._gate_entry_id:
            self.blackboard.retract(
                self._gate_entry_id, "orchestrator", phase, reason,
                snapshot=snapshot_hash(_snapshot(self.target)))
            self._gate_entry_id = None

    # -- external tools merged into evaluate ----------------------------
    def _evaluate(self):
        gate_summary, tests, findings = super()._evaluate()
        if not (self.config.use_external_tools and self._ext_active):
            return gate_summary, tests, findings
        key = snapshot_hash(_snapshot(self.target))
        if key not in self._ext_cache:
            self._ext_cache[key] = external_tools.run_external_tools(
                self.target,
                timeout_s=self.config.external_timeout_s,
                max_findings=self.config.external_max_findings)
        self.external_stats = self._ext_cache[key]
        blocking = [f for f in self.external_stats["findings"]
                    if f["severity"] in ("critical", "high")]
        known = {(f["gate"], f["file"], f["line"], f["message"])
                 for f in findings}
        findings = findings + [
            f for f in blocking
            if (f["gate"], f["file"], f["line"], f["message"])
            not in known]
        return gate_summary, tests, findings

    def _external_phase(self, gate_summary, tests, findings):
        if time.monotonic() > self._deadline:
            self.external_stats = {
                **self.external_stats,
                "skip_reason": "task deadline exceeded"}
            self._bb("decision", "orchestrator", "external-tools",
                     "skipped: task deadline exceeded")
            return gate_summary, tests, findings
        started = time.monotonic()
        self._ext_active = True
        try:
            gate_summary, tests, findings = self._evaluate()
        finally:
            self._ext_active = False
        self.wall_s["external_tools"] = time.monotonic() - started
        for tool, status in sorted(
                self.external_stats["tools"].items()):
            self._bb("evidence", f"ext:{tool}", "external-tools",
                     f"{tool}: {status['status']}",
                     evidence=status)
        for finding in self.external_stats["findings"]:
            if finding["severity"] in ("medium", "low"):
                self.advisory.append({
                    "kind": "external-tool", **finding,
                    "note": "advisory: below blocking severity"})
        self._bb("evidence", "orchestrator", "external-tools",
                 f"{self.external_stats['findings_total']} external "
                 f"finding(s), {self.external_stats['ran']} tool(s) "
                 f"ran, {self.external_stats['skipped']} skipped")
        return gate_summary, tests, findings

    # -- mutation ---------------------------------------------------------
    def _mutation_phase(self):
        started = time.monotonic()
        self.mutation_stats = mutation.run_mutation(
            self.target, self._test_command(), self.shell,
            max_mutants=self.config.mutation_max_mutants,
            timeout_s=self.config.mutation_timeout_s,
            deadline=self._deadline)
        self.wall_s["mutation"] = time.monotonic() - started
        for mutant in self.mutation_stats["mutants"]:
            if mutant["status"] == "survived":
                self.advisory.append({
                    "kind": "mutation-survivor", **mutant,
                    "note": "advisory: own tests would not catch "
                            "this change (equivalent mutants exist)"})
        stats = self.mutation_stats
        self._bb("evidence", "mutation", "mutation",
                 f"killed {stats['killed']}/{stats['attempted']} "
                 f"mutants, survived {stats['survived']}, "
                 f"skipped={stats['skipped']}",
                 evidence={"score": stats["score"],
                           "mutants": stats["mutants"]})

    # -- main ---------------------------------------------------------------
    def _orchestration_flags(self):
        cfg = self.config
        return {"use_blackboard": cfg.use_blackboard,
                "use_verifier": cfg.use_verifier,
                "use_external_tools": cfg.use_external_tools,
                "use_mutation": cfg.use_mutation}

    def _intake(self, brief):
        self._brief = brief
        self.target.mkdir(parents=True, exist_ok=True)
        (self.target / ".workflow").mkdir(exist_ok=True)
        self._deadline = time.monotonic() + \
            self.config.task_deadline_s
        self._initial = _snapshot(self.target)
        if self.config.use_blackboard:
            self.blackboard = Blackboard(
                self.target / ".workflow" / "blackboard.jsonl")
            self._bb("contract", "human-gate1", "intake",
                     brief[:1000],
                     evidence={"contracts": sorted(self.contracts)})
            self._bb("decision", "orchestrator", "intake",
                     "orchestration flags: "
                     + json.dumps(self._orchestration_flags()))

    def _builder_and_gate_repair(self, brief):
        messages = self._initial_messages(brief, self._initial)
        messages = self._loop(messages, self.config.max_steps,
                              "builder")
        gate_summary, tests, findings = self._evaluate()
        self._bb_gate_findings("builder", findings, tests)
        trace_len = len(self.trace)
        gate_summary, tests, findings, messages = self._gate_repair(
            messages, gate_summary, tests, findings)
        if any(t.get("kind") == "restored_best"
               for t in self.trace[trace_len:]):
            self._bb_retract_gate_entry(
                "gate-repair",
                "checkpoint restored best-so-far; pre-repair gate "
                "findings no longer describe the workspace")
            self._bb_gate_findings("gate-repair", findings, tests)
        return messages, gate_summary, tests, findings

    def _probe_tournament_phases(self, messages, gate_summary,
                                 tests, findings):
        if self.config.use_probes and not self.error:
            messages = self._probe_phase(messages, tests)
            self._bb("verdict", "probe-adversary", "probe",
                     f"cited={len(self._cited())} "
                     f"advisory={len(self.probes) - len(self._cited())}"
                     f" error={self.probe_error}")
            gate_summary, tests, findings, messages = \
                self._probe_repair(messages, gate_summary, tests,
                                   findings)
        findings, tests, new_gates = self._tournament(findings, tests)
        if new_gates is not None:
            gate_summary = new_gates
            self._bb_retract_gate_entry(
                "tournament",
                f"tournament winner {self.tournament.get('winner')} "
                "replaced the incumbent workspace")
            self._bb_gate_findings("tournament", findings, tests)
        elif self.tournament.get("triggered"):
            self._bb("decision", "orchestrator", "tournament",
                     "incumbent kept: "
                     f"{self.tournament.get('winner')}")
        shipped, gate_summary, tests, findings = \
            self._ship_and_verify(gate_summary, tests, findings)
        return messages, gate_summary, tests, findings, shipped

    def _challenger_phases(self, messages, gate_summary, tests,
                           findings):
        if self.config.use_verifier and not self.error:
            changed = _changed(self._initial,
                               _snapshot(self.target))
            messages, gate_summary, tests, findings = \
                self._verifier_phase(messages, gate_summary, tests,
                                     findings, changed)
        if self.config.use_external_tools and not self.error:
            gate_summary, tests, findings = self._external_phase(
                gate_summary, tests, findings)
        if self.config.use_mutation and not self.error:
            self._mutation_phase()
        return messages, gate_summary, tests, findings

    def run(self, brief):
        started = time.monotonic()
        self._intake(brief)
        messages, gate_summary, tests, findings = \
            self._builder_and_gate_repair(brief)
        messages, gate_summary, tests, findings, shipped = \
            self._probe_tournament_phases(
                messages, gate_summary, tests, findings)
        messages, gate_summary, tests, findings = \
            self._challenger_phases(messages, gate_summary, tests,
                                    findings)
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
        if self.verifier_stats["unresolved"]:
            result["stage"] = "failed"
        result["orchestration"] = {
            "flags": self._orchestration_flags(),
            "blackboard": self.blackboard.summary()
            if self.blackboard else None,
            "verifier": self.verifier_stats,
            "external_tools": self.external_stats,
            "mutation": self.mutation_stats}
        self._bb("decision", "orchestrator", "proof",
                 f"stage={result['stage']} calls={self.calls} "
                 f"verifier_unresolved="
                 f"{self.verifier_stats['unresolved']}")
        if self.blackboard:
            result["orchestration"]["blackboard"] = \
                self.blackboard.summary()
        self._write_v2_state("final")
        result["proof"] = self._write_proof(brief, result)
        return result

    def _write_proof(self, brief, result):
        proof_paths = HybridV2Runner._write_proof(self, brief, result)
        orch = result.get("orchestration")
        if not orch or not any(orch["flags"].values()):
            return proof_paths
        proof_file = Path(proof_paths["json"])
        proof = json.loads(proof_file.read_text())
        proof["kind"] = "hybrid-orchestration"
        proof["orchestration"] = orch
        _atomic_write(proof_file,
                      json.dumps(proof, indent=2, default=str) + "\n")
        md_file = Path(proof_paths["md"])
        verifier = orch["verifier"]
        lines = [md_file.read_text().rstrip(), "",
                 "## Orchestration (v3, challengers read-only)",
                 f"- Flags: {orch['flags']}",
                 f"- Blackboard: {json.dumps(orch['blackboard'], default=str)[:600]}",
                 f"- Verifier: claims={verifier['claims']} "
                 f"verified={verifier['verified']} "
                 f"advisory={verifier['advisory']} "
                 f"refuted={verifier['refuted']} "
                 f"unresolved={verifier['unresolved']} "
                 f"error={verifier['error']} "
                 f"skipped={verifier['skipped']}",
                 f"- External tools: ran={orch['external_tools']['ran']} "
                 f"skipped={orch['external_tools']['skipped']} "
                 f"findings={orch['external_tools']['findings_total']}",
                 f"- Mutation: killed={orch['mutation']['killed']}/"
                 f"{orch['mutation']['attempted']} "
                 f"survived={orch['mutation']['survived']} "
                 f"score={orch['mutation']['score']} "
                 f"skipped={orch['mutation']['skipped']}"]
        _atomic_write(md_file, "\n".join(lines) + "\n")
        return proof_paths
