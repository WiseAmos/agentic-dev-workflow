"""Scorer for agentic-dev-workflow benchmark runs (skeleton).

Input: JSON list of run records, one per started run (failures included):
{
  "system": "ours-v1", "task_id": "bugfix-01", "task_class": "bugfix-existing-repo",
  "completed": true, "hidden_tests_passed": 9, "hidden_tests_total": 10,
  "regressions": 0, "lint_type_errors": 0, "visual_defects": 0,
  "human_minutes": 12, "human_interventions": 3, "wall_minutes": 25,
  "model_calls": 40, "cost_usd": 1.25, "diff_lines": 180,
  "design_blind_score": null,
  "security_critical": 0, "security_high": 0, "dsa_defects": 0,
  "attack_passed": 9, "attack_total": 10,
  "change_regressions": 0, "change_diff_lines": 120, "load_p95_ms": 180
}
Backend/DSA/security/longitudinal fields default to 0/None for old records.
Output: per-system aggregates + draft publish-gate verdict vs the best baseline.
The gate is deliberately hard: beat the best baseline on quality first;
speed/cost wins do not compensate for more defects.
"""
import json
import sys
from collections import defaultdict

# (aggregate key, run-record key) pairs averaged per run, defaulting to 0.
MEAN_FIELDS = (
    ("regressions_per_run", "regressions"),
    ("lint_type_errors_per_run", "lint_type_errors"),
    ("visual_defects_per_run", "visual_defects"),
    ("human_minutes_per_run", "human_minutes"),
    ("wall_minutes_per_run", "wall_minutes"),
    ("cost_usd_per_run", "cost_usd"),
    ("diff_lines_per_run", "diff_lines"),
    ("security_critical_per_run", "security_critical"),
    ("security_high_per_run", "security_high"),
    ("dsa_defects_per_run", "dsa_defects"),
    ("change_regressions_per_run", "change_regressions"),
    ("change_diff_lines_per_run", "change_diff_lines"),
)
# Aggregate keys in output order (means/rates interleaved as before).
OUTPUT_ORDER = (
    "runs", "completion_rate", "hidden_test_pass_rate",
    "regressions_per_run", "lint_type_errors_per_run",
    "visual_defects_per_run", "human_minutes_per_run",
    "wall_minutes_per_run", "cost_usd_per_run", "diff_lines_per_run",
    "design_blind_score_mean", "security_critical_per_run",
    "security_high_per_run", "dsa_defects_per_run", "attack_pass_rate",
    "change_regressions_per_run", "change_diff_lines_per_run",
    "load_p95_ms_mean",
)
# Metrics where ours must not be worse than the best (lowest) baseline.
LOWER_IS_BETTER = (
    "regressions_per_run", "visual_defects_per_run",
    "lint_type_errors_per_run", "security_high_per_run",
    "dsa_defects_per_run", "change_regressions_per_run",
)


def _mean(rs, key):
    return sum(r.get(key, 0) for r in rs) / len(rs)


def _ratio(rs, passed_key, total_key):
    passed = sum(r.get(passed_key, 0) for r in rs)
    total = sum(r.get(total_key, 0) for r in rs)
    return (passed / total) if total else None


def _optional_mean(rs, key):
    values = [r[key] for r in rs if r.get(key) is not None]
    return (sum(values) / len(values)) if values else None


def _aggregate_system(rs):
    values = {out: _mean(rs, key) for out, key in MEAN_FIELDS}
    values.update({
        "runs": len(rs),
        "completion_rate": sum(1 for r in rs if r.get("completed")) / len(rs),
        "hidden_test_pass_rate": _ratio(
            rs, "hidden_tests_passed", "hidden_tests_total"),
        "design_blind_score_mean": _optional_mean(rs, "design_blind_score"),
        "attack_pass_rate": _ratio(rs, "attack_passed", "attack_total"),
        "load_p95_ms_mean": _optional_mean(rs, "load_p95_ms"),
    })
    return {key: values[key] for key in OUTPUT_ORDER}


def aggregate(runs):
    by_system = defaultdict(list)
    for r in runs:
        by_system[r["system"]].append(r)
    return {system: _aggregate_system(rs) for system, rs in by_system.items()}


def _completion_reasons(o, baselines, min_runs):
    reasons = []
    if o["runs"] < min_runs:
        reasons.append(f"only {o['runs']} runs (< {min_runs} minimum)")
    best_completion = max(v["completion_rate"] for v in baselines.values())
    if o["completion_rate"] < best_completion:
        reasons.append("completion rate below best baseline")
    return reasons


def _hidden_test_reasons(o, baselines):
    if o["hidden_test_pass_rate"] is None:
        return []
    best_ht = max(
        (v["hidden_test_pass_rate"] for v in baselines.values()
         if v["hidden_test_pass_rate"] is not None), default=None)
    if best_ht is not None and o["hidden_test_pass_rate"] <= best_ht:
        return ["hidden-test pass rate does not beat best baseline"]
    return []


def _defect_reasons(o, baselines):
    reasons = []
    if o.get("security_critical_per_run", 0) > 0:
        reasons.append("unresolved critical security findings (pass/fail, not averaged)")
    for metric in LOWER_IS_BETTER:
        best = min(v[metric] for v in baselines.values())
        if o[metric] > best:
            reasons.append(f"{metric} worse than best baseline")
    return reasons


def publish_gate(agg, ours, min_runs=20):
    """Draft gate: ours must beat the best baseline on quality, not just speed."""
    if ours not in agg:
        return {"publish": False, "reasons": [f"no runs recorded for {ours}"]}
    baselines = {k: v for k, v in agg.items() if k != ours}
    if not baselines:
        return {"publish": False, "reasons": ["no baseline runs recorded"]}
    o = agg[ours]
    reasons = (_completion_reasons(o, baselines, min_runs)
               + _hidden_test_reasons(o, baselines)
               + _defect_reasons(o, baselines))
    return {"publish": not reasons, "reasons": reasons or ["all draft gate checks passed"]}


def main(argv):
    with open(argv[1]) as f:
        runs = json.load(f)
    agg = aggregate(runs)
    print(json.dumps(agg, indent=2))
    ours = argv[2] if len(argv) > 2 else "ours"
    print(json.dumps({"publish_gate": publish_gate(agg, ours)}, indent=2))


if __name__ == "__main__":
    main(sys.argv)
