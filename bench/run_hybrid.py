"""Run the hybrid shell-loop system on frozen suite task(s).

Same brief+starter, same model, same evaluate.py scoring as the
floor/ours/Aider/mini arms. Agent sees brief + starter only; hidden
tests stay outside the jailed workspace. Every attempt is counted and
checkpointed (runs file append + per-task run-record.json) as it
lands, so a stall loses at most the task in flight.

Usage (held-out suite, after freezing):
  python3 bench/run_hybrid.py \
      --manifest bench/suite-v5/manifest.json \
      --out /tmp/hybrid-heldout --runs-file /tmp/hybrid-heldout/runs.json \
      --budget-usd 0.70 --prior-spend-usd 0.834 --workers 4

Dev set (suite-1 + suite-v2, 20 tasks):
  python3 bench/run_hybrid.py \
      --manifest bench/suite/manifest.json,bench/suite-v2/manifest.json \
      --out OUT --runs-file OUT/runs.json --budget-usd 0.70
"""
import argparse
import json
import shutil
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

BENCH_DIR = Path(__file__).resolve().parent
REPO_ROOT = BENCH_DIR.parent
for _p in (str(REPO_ROOT), str(BENCH_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import evaluate as ev  # noqa: E402
from run_suite import CONTRACTS  # noqa: E402
from workflow.hybrid import HybridConfig, HybridRunner  # noqa: E402
from workflow.hybrid_v2 import HybridV2Runner  # noqa: E402
from workflow.model import BudgetTracker, FakeModel, OpenRouterModel  # noqa: E402

APPEND_LOCK = threading.Lock()
PROJECT_CAP_USD = 2.00


def run_one(manifest_path, task, args, budget):
    target = Path(args.out) / "hybrid" / task["id"]
    record_path = target / "run-record.json"
    if args.skip_existing and record_path.exists():
        rec = json.loads(record_path.read_text())
        print(json.dumps({"skipped_existing": True,
                          "task_id": task["id"]}), flush=True)
        return rec
    manifest_dir = Path(ev.load_manifest(manifest_path)["_dir"])
    brief = (manifest_dir / task["brief"]).read_text()
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(manifest_dir / task["starter"], target)
    if args.model == "fake":
        model = FakeModel(["SUBMIT"] * 30)
    else:
        model = OpenRouterModel(model=args.or_model,
                                timeout=args.timeout, retries=1,
                                budget=budget)
    v2 = args.hybrid_v2 or args.probes or args.tournament
    config = HybridConfig(
        max_steps=args.max_steps, repair_rounds=args.repair_rounds,
        repair_steps=args.repair_steps, tier=task.get("tier", "app"),
        use_probes=args.hybrid_v2 or args.probes,
        use_tournament=args.hybrid_v2 or args.tournament,
        max_probes=args.max_probes,
        probe_repair_rounds=args.probe_repair_rounds,
        tournament_steps=args.tournament_steps)
    if args.no_probes:
        config.use_probes = False
    if args.no_tournament:
        config.use_tournament = False
    factory = None
    if v2 and args.model != "fake":
        factory = lambda name: OpenRouterModel(  # noqa: E731
            model=args.or_model, timeout=args.timeout, retries=1,
            budget=budget)
    runner_cls = HybridV2Runner if v2 else HybridRunner
    runner = runner_cls(target, model=model, config=config,
                        contracts=CONTRACTS,
                        **({"model_factory": factory} if v2 else {}))
    t0 = time.monotonic()
    error = None
    try:
        result = runner.run(brief)
    except Exception as exc:  # logged, never hidden; still scored
        error = f"{type(exc).__name__}: {exc}"
        result = {"stage": "failed", "model_calls": runner.calls,
                  "cost_usd": round(runner.cost_usd, 6),
                  "steps_used": runner.steps_used,
                  "repair_rounds_used": runner.repair_rounds_used,
                  "submitted": runner.submitted,
                  "error": runner.error or error}
    wall = (time.monotonic() - t0) / 60.0
    return _record(manifest_path, task, target, result, error, wall, args)


def _record(manifest_path, task, target, result, error, wall, args):
    meta = {"model_calls": result["model_calls"],
            "wall_minutes": round(wall, 3), "human_minutes": 0,
            "human_interventions": 2,
            "simulated_human_minutes_est": 8,
            "cost_usd": result["cost_usd"],
            "simulated_gates": True,
            "harness_stage": result["stage"],
            "harness_error": error or result.get("error"),
            "rounds": 1 + result["repair_rounds_used"],
            "hybrid_steps": result["steps_used"],
            "hybrid_submitted": result["submitted"],
            "hybrid_v2": result.get("hybrid_v2")}
    system = "hybrid-v2" if meta["hybrid_v2"] else "hybrid"
    record = ev.evaluate_task(task["id"], target, system=system,
                              meta=meta, manifest_path=manifest_path)
    record.update({k: meta[k] for k in
                   ("simulated_gates", "harness_stage", "harness_error",
                    "rounds", "simulated_human_minutes_est",
                    "hybrid_steps", "hybrid_submitted", "hybrid_v2")})
    if args.runs_file:
        with APPEND_LOCK:
            ev.append_run(args.runs_file, record)
    (target / "run-record.json").write_text(
        json.dumps(record, indent=2))
    print(json.dumps({k: record.get(k) for k in (
        "task_id", "completed", "hidden_tests_passed",
        "hidden_tests_total", "model_calls", "cost_usd",
        "wall_minutes", "gate_blocking", "dsa_defects",
        "harness_stage", "harness_error")}), flush=True)
    return record


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--manifest", required=True,
                    help="manifest path, or comma-separated list")
    ap.add_argument("--tasks", default="")
    ap.add_argument("--model", choices=["openrouter", "fake"],
                    default="openrouter")
    ap.add_argument("--or-model", default="qwen/qwen4-35b-a3b")
    ap.add_argument("--budget-usd", type=float, default=0.70,
                    help="arm budget hard cap (tracker stops before a "
                         "call once reached; in-flight overshoot is "
                         "bounded by workers x per-call cost)")
    ap.add_argument("--prior-spend-usd", type=float, default=0.834)
    ap.add_argument("--timeout", type=int, default=180)
    ap.add_argument("--max-steps", type=int, default=12)
    ap.add_argument("--repair-rounds", type=int, default=2)
    ap.add_argument("--repair-steps", type=int, default=6)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--hybrid-v2", action="store_true",
                    help="edge probes + failure-only tournament")
    ap.add_argument("--probes", action="store_true",
                    help="ablation: probes only")
    ap.add_argument("--tournament", action="store_true",
                    help="ablation: tournament only")
    ap.add_argument("--no-probes", action="store_true",
                    help="ablation: disable probes (with --hybrid-v2)")
    ap.add_argument("--no-tournament", action="store_true",
                    help="ablation: disable tournament (with --hybrid-v2)")
    ap.add_argument("--max-probes", type=int, default=10)
    ap.add_argument("--probe-repair-rounds", type=int, default=1)
    ap.add_argument("--tournament-steps", type=int, default=8)
    ap.add_argument("--out", required=True)
    ap.add_argument("--runs-file")
    ap.add_argument("--skip-existing", action="store_true")
    args = ap.parse_args(argv)
    if args.prior_spend_usd + args.budget_usd > PROJECT_CAP_USD:
        ap.error(f"prior spend ${args.prior_spend_usd} + arm budget "
                 f"${args.budget_usd} exceeds project cap "
                 f"${PROJECT_CAP_USD:.2f}")
    jobs = []
    for manifest_path in args.manifest.split(","):
        manifest = ev.load_manifest(manifest_path.strip())
        for task in manifest["tasks"]:
            if args.tasks and task["id"] not in args.tasks.split(","):
                continue
            jobs.append((manifest_path.strip(), task))
    # Tracker cap leaves headroom for in-flight parallel calls so the
    # arm total stays under the stated budget.
    budget = BudgetTracker(max(0.01, args.budget_usd - 0.01)) \
        if args.model == "openrouter" else None
    t0 = time.monotonic()
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        records = list(pool.map(
            lambda job: run_one(job[0], job[1], args, budget), jobs))
    summary = _summary(records, budget, args, t0)
    print(json.dumps({"hybrid_summary": summary}), flush=True)
    return 0


def _cost_metrics(records):
    cost = sum(r["cost_usd"] or 0 for r in records)
    complete = sum(1 for r in records if r["completed"])
    hidden = sum(r["hidden_tests_passed"] for r in records)
    v2 = [(r.get("hybrid_v2") or {}) for r in records]
    return {
        "calls_per_task": round(
            sum(r["model_calls"] for r in records)
            / max(1, len(records)), 2),
        "cost_per_completed_usd": round(cost / max(1, complete), 6),
        "cost_per_hidden_test_usd": round(cost / max(1, hidden), 6),
        "tournament_triggered": sum(
            1 for v in v2 if v.get("tournament", {}).get("triggered")),
        "probe_cited": sum(v.get("probe_cited", 0) for v in v2),
        "probe_passed": sum(v.get("probe_passed", 0) for v in v2)}


def _summary(records, budget, args, t0):
    total = lambda key: sum(r[key] for r in records)  # noqa: E731
    cost = sum(r["cost_usd"] or 0 for r in records)
    return {
        "n": len(records), "complete": sum(
            1 for r in records if r["completed"]),
        "hidden_passed": total("hidden_tests_passed"),
        "hidden_total": total("hidden_tests_total"),
        "model_calls": total("model_calls"),
        "cost_usd": round(cost, 6),
        "wall_minutes_sum": round(total("wall_minutes"), 2),
        "elapsed_minutes": round((time.monotonic() - t0) / 60, 2),
        "gate_blocking": total("gate_blocking"),
        "dsa_defects": total("dsa_defects"),
        "security_critical": total("security_critical"),
        "security_high": total("security_high"),
        **_cost_metrics(records),
        "budget": budget.snapshot() if budget else None,
        "project_total_usd": round(args.prior_spend_usd + cost, 6)}

if __name__ == "__main__":
    sys.exit(main())
