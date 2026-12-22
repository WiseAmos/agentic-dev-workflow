"""Best-so-far checkpoint mixin for Runner.

Split from runner.py so the harness passes its own file-size gate.
Repair rewrites can degrade code; the best round is kept and restored
on failure. Test-passing rounds outrank test-failing ones (run7).
"""
import json

from . import ledger as ledger_mod
from .runner_support import _atomic_write, _finding, _now, _signature
from .tools import JailError


class CheckpointMixin:
    def _checkpoint_best(self, state, jail, blocking_count):
        """Keep best-so-far round; repair rewrites can degrade code."""
        tests_passed = (state.get("tests_result") or {}).get(
            "exit_code") == 0
        best = state.get("best_checkpoint")
        # Run7 security-01: checkpoint chosen by blocking count alone
        # restored a round scoring 0/12 hidden. Test-passing rounds
        # always outrank test-failing ones.
        if best is not None:
            if best.get("tests_passed") and not tests_passed:
                return
            if best.get("tests_passed") == tests_passed and \
                    blocking_count >= best["blocking"]:
                return
        root = self.target / ".workflow" / "checkpoint-best"
        files = {}
        for rel in self._jail_list(jail):
            try:
                files[rel] = jail.read(rel)
            except (JailError, OSError, ValueError):
                continue
        root.mkdir(parents=True, exist_ok=True)
        (root / "files.json").write_text(json.dumps(files))
        state["best_checkpoint"] = {"blocking": blocking_count,
                                    "tests_passed": tests_passed,
                                    "round": state["rounds"],
                                    "files": sorted(files)}
        self._event(state, "checkpoint_best", blocking=blocking_count,
                    round=state["rounds"])

    def _restore_best(self, state, jail):
        best = state.get("best_checkpoint")
        if not best:
            return
        path = self.target / ".workflow" / "checkpoint-best" / "files.json"
        if not path.exists():
            return
        files = json.loads(path.read_text())
        for rel, content in files.items():
            dest = self.target / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content)
        state["restored_best_round"] = best["round"]
        self._event(state, "restored_best", round=best["round"],
                    blocking=best["blocking"])

    def _record_blocking(self, state, blocking, repair_round):
        state["findings"] = blocking
        if self.config["use_ledger"]:
            for f in blocking:
                ledger_mod.add(self._ledger_path(), f["category"],
                               f"{f['file']}: {f['message']}",
                               f.get("why") or f["message"], f["gate"])
        signature = _signature(blocking)
        stuck = signature in state.get("blocking_signatures", [])
        state.setdefault("blocking_signatures", []).append(signature)
        self._event(state, "blocking_findings", count=len(blocking),
                    repair_round=repair_round, stuck=stuck)
        if stuck or repair_round >= self.config["max_repair_rounds"]:
            state["stage"] = "failed"
            reason = ("stuck: same blocking signature twice" if stuck else
                      "max repair rounds exceeded")
            state["failure"] = {"kind": "stuck" if stuck else "max_repair",
                                "reason": reason, "resumable": False,
                                "time": _now()}
            self._event(state, "failed", reason=reason)
            return self._save(state)
        state["stage"] = "repair"
        self._event(state, "stage", stage="repair", round=repair_round + 1)
        self._save(state)
        return None
