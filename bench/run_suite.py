"""Run frozen suite tasks through harness systems and log every run.

Systems: ours (full: contracts+gates+reviewers+ledger, simulated human
gates labelled) vs floor (same runner/model, all layers disabled =
single-agent ablation floor). Same model, same brief+starter, same
wall-clock budget per task. Agent sees brief + starter only, never hidden/.

Usage:
  python3 bench/run_suite.py --systems ours,floor --tasks dsa-01,bugfix-01 \
      --model nim --nim-model nvidia/nemotron-3.5-lightning-30b-a3b \
      --out /tmp/bench-runs --runs-file /tmp/bench-runs/runs.json
"""
import argparse
import json
import shutil
import sys
import time
from pathlib import Path

BENCH_DIR = Path(__file__).resolve().parent
REPO_ROOT = BENCH_DIR.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(BENCH_DIR))

import evaluate as ev  # noqa: E402
from workflow.model import BudgetTracker, NimModel, OpenRouterModel  # noqa: E402
from workflow.runner import Runner  # noqa: E402

CONTRACTS = {
    "intake.md": "# Intake\nStatus: APPROVED (simulated gate for benchmark)\n"
                 "Backend quality first: maintainable, scalable, secure, "
                 "sound DSA. Style per brief; no house style.\n",
    "architecture-contract.md":
        "# Architecture contract\nStatus: APPROVED (simulated gate)\n"
        "- Follow brief API exactly; validate inputs; generic errors.\n"
        "- Authz: owner-only access, IDOR attempts must fail.\n"
        "- Pagination/bounds on every list; parameterised queries only.\n"
        "- DSA: simplest structure meeting brief complexity budget; no "
        "accidental O(n^2), no N+1, no unbounded loads.\n"
        "- Threats: injection, IDOR, enumeration, rate abuse, leakage.\n",
    "acceptance-checklist.md":
        "# Acceptance\nStatus: APPROVED (simulated gate)\n"
        "- Brief behaviour + edge cases; authz incl IDOR; security; "
        "DSA budget; small diff, no duplication.\n",
}


SYSTEM_LAYERS = {  # contracts, gates, reviewers, ledger
    "ours": (True, True, True, True),
    "floor": (False, False, False, False),
    "ours-nogates": (True, False, True, True),
    "ours-noreviewers": (True, True, False, True),
    "ours-nocontracts": (False, True, True, True),
    "ours-lean": (True, True, False, False),
}
# Simulated human gate effort estimate (labelled, not Amos minutes):
# Gate1 contract approval ~3min, Gate2 proof review ~5min when full.
SIM_HUMAN_MIN = {"ours": 8, "ours-nogates": 8, "ours-noreviewers": 8,
                 "ours-nocontracts": 5, "ours-lean": 8, "floor": 0}


def run_one(task, system, model, out_root, runs_file, reviewer_model=None,
            manifest_path=None, skip_existing=False, budget=None):
    target_pre = Path(out_root) / system / task["id"]
    record_path = target_pre / "run-record.json"
    if skip_existing and record_path.exists():
        rec = json.loads(record_path.read_text())
        print(json.dumps({"skipped_existing": True, "system": system,
                          "task_id": task["id"]}), flush=True)
        return rec
    manifest_dir = Path(ev.load_manifest(manifest_path)["_dir"])
    brief = (manifest_dir / task["brief"]).read_text()
    starter = manifest_dir / task["starter"]
    target = Path(out_root) / system / task["id"]
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(starter, target)
    layers = SYSTEM_LAYERS[system]
    full = system == "ours"
    config = {"tier": task.get("tier", "app"), "max_repair_rounds": 3,
              "use_contracts": layers[0], "use_gates": layers[1],
              "use_reviewers": layers[2], "use_ledger": layers[3],
              "builder_name": f"{system}-builder"}
    runner = Runner(target, model=model, config=config,
                    reviewer_model=reviewer_model)
    spent0 = budget.spent_usd if budget else 0.0
    calls0 = budget.calls if budget else 0
    t0 = time.monotonic()
    error = None
    try:
        state = runner.start(brief, contracts=CONTRACTS if layers[0] else None)
        if state["stage"] == "gate1_pending":
            runner.approve("gate1", "simulated-human", simulated=True)
        state = runner.resume()
        if state["stage"] == "gate2_pending":
            state = runner.approve("gate2", "simulated-human", simulated=True)
    except Exception as exc:  # logged, never hidden
        error = f"{type(exc).__name__}: {exc}"
        try:
            state = runner.status()
        except Exception:
            state = {"stage": "failed", "model_calls": 0}
    wall = (time.monotonic() - t0) / 60.0
    meta = {"model_calls": state.get("model_calls", 0),
            "wall_minutes": round(wall, 3), "human_minutes": 0,
            "human_interventions": 2 if layers[0] else 0,
            "simulated_human_minutes_est": SIM_HUMAN_MIN.get(system, 0),
            "cost_usd": round((budget.spent_usd - spent0) if budget else 0, 6),
            "api_calls": (budget.calls - calls0) if budget else None,
            "simulated_gates": full,
            "harness_stage": state.get("stage"), "harness_error": error,
            "rounds": state.get("rounds")}
    record = ev.evaluate_task(task["id"], target, system=system, meta=meta,
                              manifest_path=manifest_path)
    record.update({k: meta[k] for k in
                   ("simulated_gates", "harness_stage", "harness_error",
                    "rounds", "simulated_human_minutes_est")})
    if runs_file:
        ev.append_run(runs_file, record)
    (target / "run-record.json").write_text(json.dumps(record, indent=2))
    return record


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--systems", default="ours,floor")
    ap.add_argument("--tasks", default="")
    ap.add_argument("--model", choices=["nim", "openrouter"], default="nim")
    ap.add_argument("--or-model", default="qwen/qwen4-35b-a3b")
    ap.add_argument("--budget-usd", type=float, default=2.0)
    ap.add_argument("--nim-model",
                    default="nvidia/nemotron-3.5-lightning-30b-a3b")
    ap.add_argument("--timeout", type=int, default=180)
    ap.add_argument("--reviewer-model", default="")
    ap.add_argument("--out", required=True)
    ap.add_argument("--runs-file")
    ap.add_argument("--manifest")
    ap.add_argument("--skip-existing", action="store_true")
    args = ap.parse_args(argv)
    manifest = ev.load_manifest(args.manifest)
    tasks = manifest["tasks"]
    if args.tasks:
        wanted = set(args.tasks.split(","))
        tasks = [t for t in tasks if t["id"] in wanted]
    budget = BudgetTracker(args.budget_usd) \
        if args.model == "openrouter" else None
    for system in args.systems.split(","):
        for task in tasks:
            if args.model == "openrouter":
                model = OpenRouterModel(model=args.or_model,
                                        timeout=args.timeout, retries=1,
                                        budget=budget)
                reviewer = OpenRouterModel(model=args.reviewer_model,
                                           timeout=args.timeout, retries=1,
                                           budget=budget) \
                    if args.reviewer_model else None
            else:
                model = NimModel(model=args.nim_model, timeout=args.timeout,
                                 retries=1)
                reviewer = NimModel(model=args.reviewer_model,
                                    timeout=args.timeout, retries=1) \
                    if args.reviewer_model else None
            rec = run_one(task, system, model, args.out, args.runs_file,
                          reviewer_model=reviewer,
                          manifest_path=args.manifest,
                          skip_existing=args.skip_existing, budget=budget)
            if budget:
                print(json.dumps({"budget": budget.snapshot()}), flush=True)
            print(json.dumps({k: rec.get(k) for k in (
                "system", "task_id", "completed", "hidden_tests_passed",
                "hidden_tests_total", "model_calls", "wall_minutes",
                "harness_stage", "harness_error")}), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
