"""Fresh-context adversarial verifier (v3 orchestration).

Exactly one model call. The verifier sees brief + contracts +
changed-file contents (capped) + gate/test summary, never builder
messages, trace or claims: shared context is how cheap reviewers
rubber-stamp. Classification is deterministic and evidence-only,
the fix for cheap-reviewer harm measured in run5/run8: a finding
forces bounded repair only when it cites a verbatim brief/contract
clause AND ships a reproduction probe (test_repro_*) that runs
jailed and fails. Cited-but-unproven, uncited, unsafe-repro and
unparseable findings are Gate 2 advisory; a repro that passes
refutes the claim. Precision stats are recorded either way.
"""
import json
import shutil
import time
from pathlib import Path

from . import quality
from .hybrid import _restore, _snapshot

_SEVERITIES = {"critical", "high", "medium", "low"}


def parse_verifier_reply(text):
    """Reply -> (findings, error). Bad JSON is advisory, never fatal."""
    raw = str(text or "").strip()
    candidates = [raw]
    start, end = raw.find("{"), raw.rfind("}")
    if start >= 0 and end > start:
        candidates.append(raw[start:end + 1])
    start, end = raw.find("["), raw.rfind("]")
    if start >= 0 and end > start:
        candidates.append(raw[start:end + 1])
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except ValueError:
            continue
        rows = data.get("findings") if isinstance(data, dict) \
            else data
        if isinstance(rows, list):
            return [_normalise_finding(r) for r in rows
                    if isinstance(r, dict)], None
    return [], "unparseable verifier reply (no JSON findings)"


def _normalise_finding(row):
    severity = str(row.get("severity", "medium")).lower()
    return {"severity": severity if severity in _SEVERITIES
            else "medium",
            "claim": str(row.get("claim", ""))[:1000],
            "clause": str(row.get("clause") or "")[:500],
            "repro": str(row.get("repro") or "")[:6000]}


class VerifierMixin:
    """Host runner provides _call/_loop/_evaluate/_score/shell."""

    def _verifier_prompt(self, changed, gate_summary, tests,
                         findings):
        contracts = "\n\n".join(
            f"## {n}\n{t}" for n, t in sorted(self.contracts.items())
        ) or "(none supplied)"
        blocking = "\n".join(
            f"- [{f['severity']}] {f['gate']} {f['file']}: "
            f"{f['message']}" for f in findings[:10]) or "(none)"
        return [
            {"role": "system", "content":
             "You are an adversarial verifier with fresh context. "
             "You have not seen how this code was written; judge "
             "only the brief/contracts against the changed files. "
             "Hunt for contract violations: boundary values, "
             "empty/invalid inputs, ordering, idempotency, "
             "authorisation, error shapes. Do not invent behaviour "
             "the brief does not state.\n"
             "Reply with ONLY JSON: {\"findings\": [{\"severity\": "
             "\"critical|high|medium|low\", \"claim\": \"what is "
             "wrong\", \"clause\": \"verbatim quote copied from the "
             "brief or contracts\", \"repro\": \"python code with "
             "one function test_repro_*() importing the "
             "implementation inside the function and asserting the "
             "correct behaviour\"}]}. At most "
             f"{self.config.verifier_max_findings} findings; "
             "empty list if none. A finding without a verbatim "
             "clause and a runnable failing repro is advisory "
             "only, so make repros exact and self-contained "
             "(stdlib only, no print/files/network)."},
            {"role": "user", "content":
             f"Brief:\n{self._brief}\n\nContracts:\n{contracts}\n\n"
             f"Changed files:\n{self._changed_text(changed)}\n\n"
             f"Gates: blocking={gate_summary.get('blocking')} "
             f"tier={gate_summary.get('tier')}\n{blocking}\n"
             f"Tests: executed={tests.get('executed')} "
             f"exit_code={tests.get('exit_code')}\n"
             f"{str(tests.get('output_tail', ''))[-1000:]}\n\n"
             "Verify:"}]

    def _changed_text(self, changed):
        bodies, budget = [], self.config.verifier_file_chars
        for rel in changed:
            if budget <= 0:
                bodies.append(f"## {rel}\n(omitted: context cap)")
                continue
            path = self.target / rel
            if not path.is_file():
                bodies.append(f"## {rel}\n(deleted)")
                continue
            try:
                body = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                bodies.append(f"## {rel}\n(binary/unreadable)")
                continue
            bodies.append(f"## {rel}\n{body[:6000]}")
            budget -= min(len(body), 6000)
        return "\n\n".join(bodies) or "(no changed files)"

    # -- reproduction probes -------------------------------------------
    def _repro_record(self, finding):
        """Reuse quality probe parsing/safety for the repro code."""
        if not finding["repro"].strip():
            return None, "no-repro"
        clause = finding["clause"].replace('"', "'")
        text = ("```python\n"
                f'# CLAUSE: "{clause}"\n# CATEGORY: other\n'
                f"{finding['repro']}\n```")
        modules = {Path(r).stem for r in _snapshot(self.target)
                   if r.endswith(".py")}
        probes = quality.parse_probes(
            text, self._brief, self.contracts, modules, max_probes=1)
        runnable = quality.runnable(probes)
        if not runnable:
            return None, probes[0]["advisory_reason"]
        record = runnable[0]
        if record["advisory_reason"] == "no-assert":
            return None, "no-assert"
        if not record["name"].startswith("test_repro_"):
            return None, "repro-not-test_repro_*"
        header = set(record.get("header_imports") or [])
        if header - quality.STDLIB_OK:
            # Header imports of the implementation are dropped by
            # probe_file_source; that failure would be probe-side.
            return None, "header-import"
        return record, None

    def _run_repro(self, record):
        probe_dir = self.target / "_probes"
        probe_dir.mkdir(parents=True, exist_ok=True)
        try:
            (probe_dir / "test_probes.py").write_text(
                quality.probe_file_source(
                    [record], record.get("header_imports", ())))
            result = self.shell(
                self.target,
                "python3 - <<'PYEOF'\n" + quality.PROBE_RUNNER
                + "\nPYEOF", timeout=60)
        finally:
            shutil.rmtree(probe_dir, ignore_errors=True)
        results, import_error = quality.parse_probe_output(
            result["output"])
        if import_error:
            return None, import_error[-800:]
        outcome = results.get(record["name"])
        if outcome is None:
            return None, "repro produced no result"
        return outcome["passed"], outcome["error"][-800:]

    def _classify(self, finding):
        finding["cited"] = quality.clause_cited(
            finding["clause"], self._brief, self.contracts)
        record, reason = self._repro_record(finding)
        finding["repro_name"] = record["name"] if record else None
        finding["_record"] = record
        if record is None:
            finding.update(repro_status=reason or "not-run",
                           classification="advisory", error="")
            return finding
        passed, error = self._run_repro(record)
        finding["error"] = error
        if passed is None:
            finding.update(repro_status="error",
                           classification="advisory")
        elif passed:
            finding.update(repro_status="passed",
                           classification="refuted")
        elif finding["cited"]:
            finding.update(repro_status="failed",
                           classification="verified")
        else:
            finding.update(repro_status="failed",
                           classification="advisory")
        return finding

    # -- phase ------------------------------------------------------------
    def _verifier_skip(self):
        remaining = self._budget_remaining()
        if remaining is not None and remaining <= 0:
            return "skipped: budget exhausted"
        if self._deadline is not None and \
                time.monotonic() > self._deadline:
            return "skipped: task deadline exceeded"
        return None

    def _verifier_phase(self, messages, gate_summary, tests,
                        findings, changed):
        started = time.monotonic()
        stats = {"claims": 0, "verified": 0, "advisory": 0,
                 "refuted": 0, "unresolved": 0,
                 "repair_rounds_used": 0, "error": None,
                 "skipped": None, "findings": []}
        self.verifier_stats = stats
        skip = self._verifier_skip()
        if skip:
            stats["skipped"] = skip
            self._bb("decision", "orchestrator", "verifier", skip)
            return messages, gate_summary, tests, findings
        try:
            text = self._call(self._verifier_prompt(
                changed, gate_summary, tests, findings))
        except Exception as exc:  # verifier never fails the build
            stats["error"] = f"{type(exc).__name__}: {exc}"
            self.advisory.append({"kind": "verifier-error",
                                  "detail": stats["error"]})
            return messages, gate_summary, tests, findings
        found, error = parse_verifier_reply(text)
        if error:
            stats["error"] = error
            self.advisory.append({"kind": "verifier-error",
                                  "detail": error})
            self._bb("verdict", "verifier", "verifier", error)
            return messages, gate_summary, tests, findings
        classified = [self._classify(f) for f in
                      found[:self.config.verifier_max_findings]]
        self._record_verifier(stats, classified)
        messages, gate_summary, tests, findings = \
            self._verifier_repair(messages, gate_summary, tests,
                                  findings, classified)
        stats["unresolved"] = sum(
            1 for f in classified
            if f["classification"] == "verified"
            and f["repro_status"] == "failed")
        self.wall_s["verifier"] = time.monotonic() - started
        return messages, gate_summary, tests, findings

    def _record_verifier(self, stats, classified):
        stats["claims"] = len(classified)
        for finding in classified:
            stats[finding["classification"]] += 1
            stats["findings"].append({
                k: finding.get(k) for k in (
                    "severity", "claim", "clause", "cited",
                    "repro_name", "repro_status", "classification")})
            self._bb("claim", "verifier", "verifier",
                     finding["claim"],
                     evidence={"severity": finding["severity"],
                               "clause": finding["clause"],
                               "repro": finding["repro_name"]})
            self._bb("verdict", "orchestrator", "verifier",
                     f"{finding['classification']}: "
                     f"{finding['claim'][:200]}",
                     evidence={"cited": finding["cited"],
                               "repro_status":
                               finding["repro_status"]})
            if finding["classification"] != "verified":
                self.advisory.append({
                    "kind": "verifier",
                    "severity": finding["severity"],
                    "claim": finding["claim"],
                    "clause": finding["clause"],
                    "classification": finding["classification"],
                    "note": "advisory only: repair requires cited "
                            "clause + failing runnable repro"})

    def _verifier_repair_prompt(self, failures):
        blocks = []
        for finding in failures:
            blocks.append(
                f"Claim [{finding['severity']}]: {finding['claim']}\n"
                f"Cited clause: \"{finding['clause']}\"\n"
                f"Reproduction:\n{finding['repro']}\n"
                f"Failure:\n{finding['error'][-800:]}")
        return ("A fresh-context verifier proved contract "
                "violations with failing reproductions. The brief "
                "is the source of truth: fix the implementation "
                "minimally, preserving passing behaviour; do not "
                "edit/delete tests or special-case repro inputs. "
                "Re-run your tests, clean scratch files, then "
                "SUBMIT.\n\n" + "\n\n".join(blocks)
                + f"\n\nRepair budget: "
                  f"{self.config.verifier_repair_steps} steps.")

    def _verifier_repair(self, messages, gate_summary, tests,
                         findings, classified):
        stats = self.verifier_stats
        while not self.error and stats["repair_rounds_used"] < \
                self.config.verifier_repair_rounds:
            failures = [f for f in classified
                        if f["classification"] == "verified"
                        and f["repro_status"] == "failed"]
            if not failures:
                break
            before_files = _snapshot(self.target)
            before_key = (len(classified) - len(failures),
                          self._score(gate_summary, tests, findings))
            stats["repair_rounds_used"] += 1
            self.submitted = False
            messages.append({"role": "user", "content":
                             self._verifier_repair_prompt(failures)})
            messages = self._loop(
                messages, self.config.verifier_repair_steps,
                f"verifier-repair-{stats['repair_rounds_used']}")
            new_gates, new_tests, new_findings = self._evaluate()
            for finding in failures:
                passed, error = self._run_repro(finding["_record"])
                finding["error"] = error
                finding["repro_status"] = (
                    "passed" if passed else
                    "failed" if passed is False else "error")
            still = sum(1 for f in failures
                        if f["repro_status"] == "failed")
            after_key = (len(classified) - still,
                         self._score(new_gates, new_tests,
                                     new_findings))
            if after_key < before_key:
                _restore(self.target, before_files)
                gate_summary, tests, findings = self._evaluate()
                for finding in failures:
                    finding["repro_status"] = "failed"
                self.trace.append({"phase": "verifier-repair",
                                   "kind": "restored_best"})
                self._write_trace()
                self._bb("decision", "orchestrator",
                         "verifier-repair",
                         "repair degraded state; restored "
                         "best-so-far checkpoint")
                break
            gate_summary, tests, findings = \
                new_gates, new_tests, new_findings
        return messages, gate_summary, tests, findings
