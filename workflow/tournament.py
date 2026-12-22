"""Tournament escalation for hybrid-v2 (failure-only, parallel).

Two attempts (minimal-diff from incumbent, rewrite-from-contract
from starter) run in separate temp workspaces; the incumbent is a
candidate too, so a tournament that cannot beat the first pass keeps
it. Winner selection is deterministic (workflow/quality.py); losers
are discarded but their calls/cost are counted by the caller.
"""
import shutil
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

from . import quality
from .hybrid import HybridRunner, _restore, _snapshot


class TournamentMixin:
    # -- tournament -------------------------------------------------------
    def _failure_context(self, findings):
        lines = [f"- [{f['severity']}] {f['gate']} {f['file']}: "
                 f"{f['message']}" for f in findings[:10]]
        for probe in self._cited_failures()[:6]:
            lines.append(f"- cited probe {probe['name']} "
                         f"[{probe['category']}] clause: "
                         f"\"{probe['clause']}\"\n{probe['code']}")
        return "\n".join(lines) or "(no specific failures recorded)"

    def _attempt(self, name, start_files, strategy, findings):
        root = Path(tempfile.mkdtemp(prefix=f"hybrid-v2-{name}-"))
        try:
            _restore(root, start_files)
            cfg = replace(
                self.config, use_probes=False, use_tournament=False,
                max_steps=self.config.tournament_steps,
                repair_rounds=self.config.tournament_repair_rounds,
                repair_steps=self.config.tournament_repair_steps,
                task_deadline_s=self.config.tournament_deadline_s,
                extra_prompt=strategy)
            model = self.model_factory(name) if self.model_factory \
                else self.model
            runner = HybridRunner(root, model=model, config=cfg,
                                  contracts=self.contracts,
                                  shell_runner=self.shell)
            started = time.monotonic()
            result = runner.run(self._brief)
            wall = time.monotonic() - started
            probe_results, import_error = ({}, None)
            if self._cited():
                probe_results, import_error = self._run_probes(root)
            probe_passed = sum(
                1 for p in self._cited()
                if probe_results.get(p["name"], {}).get("passed"))
            candidate = {
                "name": name,
                "tests_passed": bool(result["tests"].get("executed")
                                     and result["tests"]
                                     .get("exit_code") == 0),
                "probe_passed": probe_passed,
                "probe_total": len(self._cited()),
                "blocking_findings": len(result["findings"]),
                "gate_findings": len(result["gates"]["findings"]),
                "calls": runner.calls,
                "cost_usd": round(runner.cost_usd, 6),
                "wall_s": round(wall, 3),
                "stage": result["stage"], "error": runner.error,
                "files": _snapshot(root)}
            return candidate
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def _incumbent(self, findings, tests, files):
        return {"name": "incumbent",
                "tests_passed": bool(tests.get("executed")
                                     and tests.get("exit_code") == 0),
                "probe_passed": len(self._cited())
                                - len(self._cited_failures()),
                "probe_total": len(self._cited()),
                "blocking_findings": len(findings),
                "gate_findings": 0, "calls": 0,  # sunk: tie-break only
                "cost_usd": 0.0, "wall_s": 0.0, "stage": "incumbent",
                "error": None, "files": files}

    def _strategies(self, findings):
        context = self._failure_context(findings)
        return {
            "minimal-diff": (
                "The workspace already contains a first attempt. Make "
                "the SMALLEST change that fixes the failures below; "
                "preserve all passing behaviour and existing tests.\n"
                f"Failures:\n{context}"),
            "rewrite-from-contract": (
                "Implement from the brief/contracts afresh; do not "
                "assume any prior attempt was right. A previous "
                "attempt failed these checks, so handle them by "
                f"design, not by special-casing:\n{context}")}

    def _run_attempts(self, findings, incumbent_files):
        starts = {"minimal-diff": incumbent_files,
                  "rewrite-from-contract": self._initial}
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = {name: pool.submit(self._attempt, name,
                                         starts[name], strategy,
                                         findings)
                       for name, strategy in
                       self._strategies(findings).items()}
            attempts = []
            for name, future in futures.items():
                try:
                    attempts.append(future.result())
                except Exception as exc:  # recorded, incumbent survives
                    attempts.append({
                        "name": name, "tests_passed": False,
                        "probe_passed": 0,
                        "probe_total": len(self._cited()),
                        "blocking_findings": 999, "gate_findings": 999,
                        "calls": 0, "cost_usd": 0.0, "wall_s": 0.0,
                        "stage": "failed",
                        "error": f"{type(exc).__name__}: {exc}",
                        "files": None})
        for attempt in attempts:  # loser counted too
            self.calls += attempt["calls"]
            self.cost_usd += attempt["cost_usd"]
        return attempts

    def _tournament_skip(self, reasons):
        if not self.config.use_tournament or not reasons:
            return "not-triggered"
        remaining = self._budget_remaining()
        if remaining is not None and remaining < \
                self.config.tournament_min_remaining_usd:
            return f"budget remaining ${remaining:.4f} below floor"
        if time.monotonic() > self._deadline:
            return "task deadline exceeded"
        return None

    def _tournament(self, findings, tests):
        reasons = quality.escalation_reasons(
            findings, tests, len(self._cited_failures()), self.error)
        self.tournament = {"triggered": False, "reasons": reasons}
        skip = self._tournament_skip(reasons)
        if skip:
            if skip != "not-triggered":
                self.tournament["skipped"] = skip
            return findings, tests, None
        started = time.monotonic()
        incumbent_files = _snapshot(self.target)
        incumbent = self._incumbent(findings, tests, incumbent_files)
        attempts = self._run_attempts(findings, incumbent_files)
        winner = quality.select_winner([incumbent] + attempts)
        self.wall_s["tournament"] = time.monotonic() - started
        self.tournament = {
            "triggered": True, "reasons": reasons,
            "winner": winner["name"],
            "candidates": [{k: v for k, v in c.items() if k != "files"}
                           for c in [incumbent] + attempts],
            "calls": sum(a["calls"] for a in attempts),
            "cost_usd": round(sum(a["cost_usd"] for a in attempts), 6),
            "wall_s": round(self.wall_s["tournament"], 3)}
        self.trace.append({"phase": "tournament", "kind": "winner",
                           "winner": winner["name"], "reasons": reasons})
        self._write_trace()
        if winner["name"] == "incumbent" or not winner["files"]:
            self._write_v2_state("tournament")
            return findings, tests, None
        _restore(self.target, winner["files"])
        gate_summary, tests, findings = self._evaluate()
        if self._cited():
            self.probe_results, self.probe_import_error = \
                self._run_probes()
        self._write_v2_state("tournament")
        return findings, tests, gate_summary
