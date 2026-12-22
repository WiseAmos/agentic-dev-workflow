"""Persisted state machine for the agentic dev workflow harness.

Stages: intake -> gate1_pending -> building -> gates -> review -> repair
(bounded) -> proof -> gate2_pending -> done | failed | rejected.
Two approval gates; the builder cannot approve its own work. Ablation
flags (contracts/gates/reviewers/ledger off) are recorded in state and
proof so a weakened run can never masquerade as a full one.
"""
import hashlib
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

from . import gates, ledger as ledger_mod
from .model import ModelError, parse_json_content
from .templates import CONTRACTS, PROMPTS
from .runner_support import (RunnerSupport, _atomic_write, _finding,
                             _model_name, _norm_paths, _now, _safe_rel,
                             _signature, _truncate, parse_builder_files)
from .runner_checkpoint import CheckpointMixin
from .tools import Jail, JailError

DEFAULTS = {
    "tier": "production", "max_repair_rounds": 3, "max_diff_lines": 1200,
    "test_cmd": None, "test_timeout_s": 120, "use_contracts": True,
    "use_gates": True, "use_reviewers": True, "use_ledger": True,
    # Run5: reviewer blocking churn degraded code; advisory default.
    "reviewer_blocking": False,
    "builder_name": "builder-agent", "locked_prefixes": None,
}
ALWAYS_LOCKED = (".workflow/", ".git/")
BLOCKING_SEVERITIES = {"critical", "high"}





class Runner(CheckpointMixin, RunnerSupport):
    """One persisted run against a target directory.

    Reconstructing Runner(target, model) reloads config/state from
    .workflow/run-state.json, so gates pause across processes.
    """

    def __init__(self, target, model=None, config=None, reviewer_model=None):
        self.target = Path(target)
        self.model = model
        # Cheap-first routing: strong builder, cheaper reviewers.
        self.reviewer_model = reviewer_model
        self._explicit = dict(config or {})
        self.config = self._merged_config(self._persisted_config())

    # -- config / persistence ------------------------------------------------
    def _merged_config(self, base):
        cfg = dict(DEFAULTS)
        cfg.update({k: v for k, v in (base or {}).items() if k in DEFAULTS})
        cfg.update(self._explicit)
        if cfg["tier"] not in gates.TIER_BLOCKS:
            raise ValueError(f"unknown tier: {cfg['tier']!r}")
        if cfg["test_cmd"] is not None:
            cfg["test_cmd"] = [str(a) for a in cfg["test_cmd"]]
        return cfg

    def _state_path(self):
        return self.target / ".workflow" / "run-state.json"

    def _persisted_config(self):
        if not self._state_path().exists():
            return {}
        try:
            return json.loads(self._state_path().read_text()).get("config", {})
        except (OSError, ValueError):
            return {}

    def _load(self):
        if not self._state_path().exists():
            raise FileNotFoundError(
                f"no run state at {self._state_path()}; call start() first")
        state = json.loads(self._state_path().read_text())
        self.config = self._merged_config(state.get("config", {}))
        return state

    def _save(self, state):
        state["updated_at"] = _now()
        state["config"] = {k: (list(v) if isinstance(v, tuple) else v)
                           for k, v in self.config.items()}
        _atomic_write(self._state_path(),
                      json.dumps(state, indent=2, default=str) + "\n")
        return state

    def _event(self, state, event, **detail):
        state.setdefault("events", []).append(
            {"time": _now(), "event": event, **detail})

    def status(self):
        return self._load()

    def _jail(self, locked):
        return Jail(self.target, locked_prefixes=tuple(locked))

    def _jail_list(self, jail):
        return _norm_paths(jail.list_files())

    # -- model calls -----------------------------------------------------------
    def _call_model(self, state, role, messages, temperature, max_tokens):
        model = self.reviewer_model if (
            role in ("reviewer", "adversarial")
            and self.reviewer_model is not None) else self.model
        if model is None:
            raise ModelError(f"{role}: no model configured")
        state["model"] = _model_name(self.model)
        state["model_calls"] = state.get("model_calls", 0) + 1
        started = time.monotonic()
        try:
            result = model.chat(messages, temperature=temperature,
                                     max_tokens=max_tokens)
        except Exception as exc:  # recorded, never swallowed
            state.setdefault("model_call_log", []).append(
                {"role": role, "model": state["model"], "time": _now(),
                 "latency_s": round(time.monotonic() - started, 3),
                 "error": f"{type(exc).__name__}: {exc}"})
            self._event(state, "model_error", role=role, error=str(exc))
            self._save(state)
            if isinstance(exc, ModelError):
                raise
            raise ModelError(f"{role} model call failed: {exc}") from exc
        latency = getattr(result, "latency_s", None)
        state.setdefault("model_call_log", []).append(
            {"role": role, "model": _model_name(model), "time": _now(),
             "latency_s": latency if latency is not None
             else round(time.monotonic() - started, 3),
             "usage": getattr(result, "usage", None)})
        self._save(state)
        return str(getattr(result, "content", result))

    def _parse(self, text):
        data = parse_json_content(text)
        if not isinstance(data, dict):
            raise ValueError("model JSON is not an object")
        return data

    # -- start / contracts -----------------------------------------------------
    def start(self, brief, contracts=None, acceptance_tests=None):
        if not brief or not str(brief).strip():
            raise ValueError("brief must be non-empty")
        self.config = self._merged_config({})  # fresh run: defaults+explicit
        acceptance = {_safe_rel(k): v for k, v in (acceptance_tests or {}).items()}
        locked = self._locked_prefixes(acceptance)
        self.config["locked_prefixes"] = list(locked)
        state = self._initial_state(str(brief), acceptance)
        self._scaffold(state)
        self._write_acceptance(state, acceptance)
        try:
            names = self._prepare_contracts(state, contracts)
        except (ModelError, ValueError) as exc:
            state["stage"] = "intake"
            state["failure"] = {"kind": "contracts", "error": str(exc),
                                "resumable": False, "time": _now()}
            self._event(state, "contracts_failed", error=str(exc))
            self._save(state)
            raise
        state["contracts"] = names
        if self.config["use_contracts"]:
            state["stage"] = "gate1_pending"
        else:
            state["approvals"]["gate1"] = {"status": "skipped-ablation",
                                           "simulated": False, "time": _now()}
            state["stage"] = "building"
            self._event(state, "gate1_skipped_ablation")
        self._event(state, "stage", stage=state["stage"])
        return self._save(state)

    def _locked_prefixes(self, acceptance):
        configured = self.config.get("locked_prefixes")
        locked = list(configured) if configured else (
            ["tests/"] if acceptance else [])
        for rel in acceptance:  # acceptance tests are always locked
            locked += [rel, rel.split("/")[0] + "/" if "/" in rel else rel]
        return tuple(dict.fromkeys([*locked, *ALWAYS_LOCKED]))

    def _initial_state(self, brief, acceptance):
        return {"version": 1, "target": str(self.target), "stage": "intake",
                "brief": brief, "builder": self.config["builder_name"],
                "model": _model_name(self.model), "contracts": [],
                "acceptance_tests": sorted(acceptance),
                "approvals": {}, "events": [], "model_calls": 0,
                "model_call_log": [], "rounds": 0, "attempts": 0,
                "findings": [], "gates_result": None, "tests_result": None,
                "reviewers": [], "changed_files": [], "diff_lines": 0,
                "blocking_signatures": [], "proof": None, "failure": None,
                "rejection": None, "created_at": _now(), "updated_at": _now()}

    def _scaffold(self, state):
        wf = self.target / ".workflow"
        (wf / "prompts").mkdir(parents=True, exist_ok=True)
        for role, text in PROMPTS.items():
            _atomic_write(wf / "prompts" / f"{role}.md", text)
        _atomic_write(wf / "brief.md", state["brief"].rstrip() + "\n")
        ledger_path = wf / "refusal-ledger.json"
        if self.config["use_ledger"] and not ledger_path.exists():
            _atomic_write(ledger_path, "[]\n")
        self._event(state, "intake", contracts_enabled=self.config["use_contracts"],
                    ledger_enabled=self.config["use_ledger"])
        self._save(state)

    def _write_acceptance(self, state, acceptance):
        if not acceptance:
            return
        jail = self._jail(ALWAYS_LOCKED)  # written first, locked afterwards
        for rel, content in sorted(acceptance.items()):
            if not isinstance(content, str):
                raise ValueError(f"acceptance test {rel} content must be str")
            jail.write(rel, content)
        self._event(state, "acceptance_tests_locked",
                    files=sorted(acceptance),
                    locked_prefixes=list(self.config["locked_prefixes"]))
        self._save(state)

    def approve(self, gate, approver, simulated=False):
        state = self._load()
        self._check_approver(state, approver)
        expected = {"gate1": "gate1_pending", "gate2": "gate2_pending"}
        if gate not in expected:
            raise ValueError(f"unknown gate: {gate!r}")
        if state["stage"] != expected[gate]:
            raise ValueError(f"{gate} approval requires stage "
                             f"{expected[gate]}, currently {state['stage']}")
        if gate == "gate2":
            self._check_gate2_ready(state)
        state["approvals"][gate] = {"status": "approved", "approver": approver,
                                    "simulated": bool(simulated),
                                    "time": _now()}
        if gate == "gate1":
            self._mark_contracts_approved(state, approver, simulated)
            state["stage"] = "building"
        else:
            state["stage"] = "done"
        self._event(state, f"{gate}_approved", approver=approver,
                    simulated=bool(simulated), stage=state["stage"])
        self._save(state)
        if gate == "gate2":  # refresh proof with the signed approval
            self._write_proof(state)
            self._save(state)
        return state

    def _check_approver(self, state, approver):
        if not approver or not str(approver).strip():
            raise ValueError("approver must be named")
        if str(approver) == state.get("builder", self.config["builder_name"]):
            raise ValueError("builder cannot approve its own work")

    def _check_gate2_ready(self, state):
        proof = state.get("proof") or {}
        if not proof.get("json") or not Path(proof["json"]).exists():
            raise ValueError("gate2 requires an existing proof bundle")
        result = state.get("gates_result") or {}
        if self.config["use_gates"] and not result.get("passed"):
            raise ValueError("gate2 requires passing gates (or ablation)")
        tests = state.get("tests_result") or {}
        if self.config["test_cmd"] and tests.get("exit_code") != 0:
            raise ValueError("gate2 requires passing tests")

    def _mark_contracts_approved(self, state, approver, simulated):
        label = " (SIMULATED)" if simulated else ""
        stamp = f"Status: APPROVED{label} by {approver} at {_now()}"
        for name in state.get("contracts", []):
            path = self.target / ".workflow" / name
            if not path.exists():
                continue
            text = path.read_text()
            if re.search(r"Status: DRAFT[^\n]*", text):
                text = re.sub(r"Status: DRAFT[^\n]*", stamp, text, count=1)
            else:
                text = text.rstrip() + f"\n\n{stamp}\n"
            _atomic_write(path, text)

    def reject(self, gate, approver, reason):
        state = self._load()
        if gate not in ("gate1", "gate2"):
            raise ValueError(f"unknown gate: {gate!r}")
        if not approver or not reason:
            raise ValueError("reject requires approver and reason")
        expected = "gate1_pending" if gate == "gate1" else "gate2_pending"
        if state["stage"] != expected:
            raise ValueError(f"{gate} rejection requires stage {expected}, "
                             f"currently {state['stage']}")
        state["stage"] = "rejected"
        state["rejection"] = {"gate": gate, "approver": approver,
                              "reason": reason, "time": _now()}
        state["approvals"][gate] = {"status": "rejected", "approver": approver,
                                    "reason": reason, "time": _now()}
        if self.config["use_ledger"]:
            ledger_mod.add(self._ledger_path(), f"{gate}-rejection",
                           reason, reason, gate)
        self._event(state, f"{gate}_rejected", approver=approver, reason=reason)
        return self._save(state)

    # -- build / repair loop -----------------------------------------------------
    def resume(self):
        state = self._load()
        if state["stage"] not in ("building", "gates", "review", "repair",
                                  "proof"):
            return state  # paused at a gate, done, rejected or failed
        state["attempts"] = state.get("attempts", 0) + 1
        state["failure"] = None
        self._event(state, "resume", attempt=state["attempts"])
        self._save(state)
        try:
            return self._build_loop(state)
        except ModelError as exc:
            state = self._load()
            # Best-so-far code on disk, not a half-repaired round.
            try:
                self._restore_best(state, self._jail(
                    self.config["locked_prefixes"] or ALWAYS_LOCKED))
            except Exception as restore_exc:  # recorded, not swallowed
                self._event(state, "restore_best_failed",
                            error=str(restore_exc))
            state["stage"] = "building"  # resumable, error kept honest
            state["failure"] = {"kind": "model_error", "error": str(exc),
                                "resumable": True, "attempts": state["attempts"],
                                "time": _now()}
            self._event(state, "failed_model_error", error=str(exc),
                        attempts=state["attempts"])
            return self._save(state)

    def _build_loop(self, state):
        jail = self._jail(self.config["locked_prefixes"] or ALWAYS_LOCKED)
        repair = list(state.get("findings") or []) \
            if state["stage"] == "repair" else []
        for repair_round in range(self.config["max_repair_rounds"] + 1):
            blocking = self._one_round(state, jail, repair)
            self._checkpoint_best(state, jail, len(blocking))
            if not blocking:
                state["stage"] = "proof"
                self._event(state, "stage", stage="proof")
                self._save(state)
                self._write_proof(state)
                state["stage"] = "gate2_pending"
                self._event(state, "stage", stage="gate2_pending",
                            rounds=state["rounds"])
                return self._save(state)
            verdict = self._record_blocking(state, blocking, repair_round)
            if verdict is not None:
                self._restore_best(state, jail)
                # Run7: heuristic gate findings (missing-tests etc.)
                # failed 19/20 ours runs whose code passed hidden
                # tests. If the best checkpoint's own tests passed,
                # remaining findings go to the human gate as advisory
                # instead of failing the run outright.
                best = state.get("best_checkpoint") or {}
                if best.get("tests_passed"):
                    state["stage"] = "proof"
                    state["advisory_findings"] = blocking
                    self._event(state, "gate2_with_advisory_findings",
                                count=len(blocking))
                    self._write_proof(state)
                    state["stage"] = "gate2_pending"
                    return self._save(state)
                return self._save(state)
            repair = blocking
        raise AssertionError("repair loop must terminate")  # unreachable

    def _one_round(self, state, jail, repair):
        state["stage"] = "building"
        state["rounds"] = state.get("rounds", 0) + 1
        self._event(state, "build_round", round=state["rounds"],
                    repair_findings=len(repair))
        self._save(state)
        snap = jail.snapshot()
        findings, written = self._builder_step(state, jail, repair)
        changed = _norm_paths(jail.changed_files(snap)) or _norm_paths(written)
        state["changed_files"] = changed
        state["diff_lines"] = self._diff_lines(jail, changed, written)
        if state["diff_lines"] > self.config["max_diff_lines"]:
            findings.append(_finding(
                "diff-size", "high", ".",
                f"diff approx {state['diff_lines']} lines exceeds "
                f"max_diff_lines={self.config['max_diff_lines']}",
                why="Oversized diffs hide defects and resist review.",
                fix="Ship a smaller slice."))
        state["stage"] = "gates"
        self._save(state)
        findings += self._gates_and_tests(state, jail)
        state["stage"] = "review"
        self._save(state)
        findings += self._reviewers(state, jail, changed, findings)
        state["findings"] = findings
        self._event(state, "round_checked", round=state["rounds"],
                    blocking=len(findings), changed_files=changed,
                    diff_lines=state["diff_lines"])
        self._save(state)
        return findings

    def _builder_step(self, state, jail, repair):
        messages = self._builder_messages(state, jail, repair)
        text = self._call_model(state, "builder", messages, 0.2, 8000)
        state["builder_raw_tail"] = text[-1500:]
        try:
            files, summary = parse_builder_files(
                text, self._jail_list(jail))
            data = {"summary": summary}
        except (ValueError, ModelError) as err:
            return [_finding("builder-output", "high", ".", str(err),
                             why="Unparseable builder output cannot be applied.",
                             fix='Return {"files": {path: content}, "summary": str}.')], {}
        findings, written = [], {}
        for rel, content in sorted(files.items()):
            if not isinstance(content, str):
                findings.append(_finding("builder-output", "high", rel,
                                         "file content is not a string"))
                continue
            try:
                jail.write(str(rel), content)
                written[str(rel)] = content
            except (JailError, OSError, ValueError) as exc:
                findings.append(_finding(
                    "jail", "critical", rel, str(exc),
                    category="locked-or-escape",
                    why="Locked acceptance tests and paths outside the "
                        "target must never be modified by the builder.",
                    fix="Write only unlocked paths inside the target."))
        state["builder_summary"] = str(data.get("summary", ""))[:500]
        return findings, written

    def _diff_lines(self, jail, changed, written):
        total = 0
        for rel in changed:
            if rel in written:
                total += len(written[rel].splitlines())
                continue
            try:
                total += len(jail.read(rel).splitlines())
            except (JailError, OSError, ValueError):
                continue
        return total

