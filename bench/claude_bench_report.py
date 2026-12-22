"""Report, verdict and blind-review packets for Claude bench.

Decision rule is pre-registered in the protocol doc; this module
only applies it to records. Human review minutes are measured via
review.csv, never simulated into a verdict.
"""
import csv
import json
import random
from pathlib import Path

import evaluate as ev

ARMS = ("claude-alone", "dokime-claude", "dokime-orchestration")
TURN_BUDGET = 40


def _atomic_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, default=str) + "\n")
    tmp.replace(path)


def load_records(out):
    records = []
    for path in sorted(Path(out).glob("*/*/run-record.json")):
        try:
            records.append(json.loads(path.read_text()))
        except ValueError:
            continue
    return records


def load_review(out):
    path = Path(out) / "review.csv"
    review = {}
    if not path.exists():
        return review
    with path.open(newline="") as fh:
        for row in csv.DictReader(fh):
            try:
                review[(row["arm"], row["task_id"])] = {
                    "minutes": float(row["minutes"]),
                    "accept": row["accept"].strip().lower()
                    in ("y", "yes", "true", "1")}
            except (KeyError, ValueError, AttributeError):
                continue
    return review


def summarise(records, review):
    summary = {}
    for record in records:
        arm = record["system"]
        row = summary.setdefault(arm, {
            "tasks": 0, "complete": 0, "hidden_passed": 0,
            "hidden_total": 0, "gate_blocking": 0,
            "security_critical": 0, "security_high": 0,
            "dsa_defects": 0, "diff_lines": 0, "turns": 0,
            "regressions": 0,
            "invocations": 0, "cost_usd": 0.0, "wall_minutes": 0.0,
            "human_review_minutes": None, "review_accepts": None})
        row["tasks"] += 1
        row["complete"] += bool(record["completed"])
        row["hidden_passed"] += record["hidden_tests_passed"]
        row["hidden_total"] += record["hidden_tests_total"]
        for key in ("gate_blocking", "security_critical",
                    "security_high", "dsa_defects", "diff_lines",
                    "turns", "invocations", "regressions"):
            row[key] += record.get(key, 0)
        row["cost_usd"] += record.get("cost_usd", 0.0)
        row["wall_minutes"] += record.get("wall_minutes", 0.0)
        entry = review.get((arm, record["task_id"]))
        if entry:
            row["human_review_minutes"] = (
                row["human_review_minutes"] or 0) + entry["minutes"]
            row["review_accepts"] = (
                row["review_accepts"] or 0) + bool(entry["accept"])
    for row in summary.values():
        row["cost_usd"] = round(row["cost_usd"], 6)
        row["wall_minutes"] = round(row["wall_minutes"], 3)
    return summary


def verdict(summary):
    """Pre-registered decision rule; see protocol doc."""
    alone = summary.get("claude-alone")
    dokime = summary.get("dokime-claude")
    if not alone or not dokime or alone["tasks"] != dokime["tasks"] \
            or alone["tasks"] < 8:
        return "INCONCLUSIVE: arms incomplete or unmatched"
    if alone["complete"] == alone["tasks"] and \
            alone["hidden_passed"] == alone["hidden_total"] and \
            alone["gate_blocking"] == 0:
        return ("NO HEADROOM, NOT PROVEN: Claude Code alone was "
                "perfect on this set")
    if not _quality_win(alone, dokime):
        return ("NOT BETTER on this set: no material quality win "
                "over Claude Code alone without regression")
    return _burden_verdict(alone, dokime)


def _quality_win(alone, dokime):
    no_regression = (
        dokime["complete"] >= alone["complete"]
        and dokime["hidden_passed"] >= alone["hidden_passed"]
        and dokime["gate_blocking"] <= alone["gate_blocking"]
        and dokime["security_critical"] == 0
        and dokime["security_critical"]
        <= alone["security_critical"]
        and dokime["security_high"] <= alone["security_high"]
        and dokime["dsa_defects"] <= alone["dsa_defects"]
        and dokime.get("regressions", 0)
        <= alone.get("regressions", 0))
    hidden_gain = dokime["hidden_passed"] - alone["hidden_passed"]
    material = (
        dokime["complete"] >= alone["complete"] + 1
        or (hidden_gain >= 3 and alone["hidden_total"]
            and hidden_gain / alone["hidden_total"] >= 0.02)
        or dokime["gate_blocking"] <= alone["gate_blocking"] - 2
        or (dokime["security_high"] + dokime["dsa_defects"]
            <= alone["security_high"] + alone["dsa_defects"] - 2))
    return no_regression and material


def _burden_verdict(alone, dokime):
    if dokime["human_review_minutes"] is None or \
            alone["human_review_minutes"] is None:
        return ("QUALITY WIN, BURDEN UNPROVEN: blind human review "
                "missing, verdict inconclusive until review.csv "
                "is complete")
    if dokime.get("review_accepts") is not None and \
            alone.get("review_accepts") is not None and \
            dokime["review_accepts"] < alone["review_accepts"]:
        return ("INCONCLUSIVE: quality win but lower blind-review "
                "accept count")
    burden = []
    for key in ("wall_minutes", "cost_usd"):
        if alone[key] <= 0:
            return (f"INCONCLUSIVE: Claude-alone {key} "
                    "zero/unreported")
        if dokime[key] > 1.5 * alone[key]:
            burden.append(f"{key} {dokime[key]} vs {alone[key]} "
                          "(>1.5x)")
    human_alone = alone["human_review_minutes"] + alone["tasks"]
    human_dokime = dokime["human_review_minutes"] \
        + 3 * dokime["tasks"]
    if human_dokime > 2.0 * human_alone or \
            (human_dokime - human_alone) / dokime["tasks"] > 5.0:
        burden.append(
            f"human minutes {human_dokime} vs {human_alone} "
            "(simulated prompt/Gate 1 + measured review)")
    if burden:
        return ("BETTER QUALITY, UNREASONABLE BURDEN: "
                + "; ".join(burden))
    return ("BETTER HELPER on this set: material quality win "
            "without unreasonable wall/cost/human burden "
            "(n=8 descriptive only, see protocol limits)")


def write_report(out, records, freeze):
    review = load_review(out)
    summary = summarise(records, review)
    attempts = 0
    attempts_path = Path(out) / "attempts.jsonl"
    if attempts_path.exists():
        attempts = len([ln for ln in
                        attempts_path.read_text().splitlines()
                        if ln.strip()])
    report = {"freeze": freeze, "attempts_started": attempts,
              "summary": summary, "verdict": verdict(summary),
              "records": records}
    _atomic_json(Path(out) / "report.json", report)
    _atomic_json(Path(out) / "runs.json", records)
    lines = ["# Claude Code alone vs Dokime+Claude", "",
             f"Model alias: {freeze['model_alias']} | tasks: "
             f"{len(freeze['tasks'])} | attempts started: "
             f"{attempts} | turn budget/task: {TURN_BUDGET}", "",
             "| arm | complete | hidden | gateblk | sec crit/high "
             "| DSA | diff | turns | reported cost | wall-min | "
             "human review-min |",
             "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for arm in ARMS:
        if arm not in summary:
            continue
        r = summary[arm]
        human = r["human_review_minutes"]
        lines.append(
            f"| {arm} | {r['complete']}/{r['tasks']} | "
            f"{r['hidden_passed']}/{r['hidden_total']} | "
            f"{r['gate_blocking']} | {r['security_critical']}/"
            f"{r['security_high']} | {r['dsa_defects']} | "
            f"{r['diff_lines']} | {r['turns']} | "
            f"${r['cost_usd']:.4f} | {r['wall_minutes']} | "
            f"{human if human is not None else 'not measured'} |")
    lines += ["", f"## Verdict (pre-registered rule)", "",
              report["verdict"], "",
              "Reported cost is Claude Code print-mode "
              "total_cost_usd under subscription sign-in, not API "
              "billing. Human review minutes come from blind "
              "review.csv; simulated gate minutes are not counted "
              "as measured. Small n: evidence, not proof."]
    (Path(out) / "REPORT.md").write_text("\n".join(lines) + "\n")
    return report


def write_review_packets(out, records, manifest, seed):
    """Anonymised diff packets + review.csv template for blind review."""
    packets = Path(out) / "review-packets"
    packets.mkdir(parents=True, exist_ok=True)
    rows = []
    shuffled = records[:]
    random.Random(seed + 1).shuffle(shuffled)
    for index, record in enumerate(shuffled, 1):
        workspace = (Path(out) / record["system"]
                     / record["task_id"] / "workspace")
        task = ev.find_task(manifest, record["task_id"])
        starter = Path(manifest["_dir"]) / task["starter"]
        lines = [f"# Review packet {index}",
                 f"Task class: {record['task_class']}", "",
                 "Time your review. Accept = you would merge this "
                 "as-is. Record minutes/accept in review.csv "
                 "against this packet number's arm/task (mapping "
                 "is in review-key.json; do not open it until "
                 "review is done).", ""]
        starter_files = ev._text_files(starter)
        for name, body in ev._text_files(workspace).items():
            before = starter_files.get(name, "")
            if body != before:
                lines += [f"## {name}", "```", body[:8000], "```", ""]
        (packets / f"packet-{index:02d}.md").write_text(
            "\n".join(lines))
        rows.append({"packet": index, "arm": record["system"],
                     "task_id": record["task_id"]})
    _atomic_json(Path(out) / "review-key.json", rows)
    template = Path(out) / "review.csv"
    if not template.exists():
        with template.open("w", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(["arm", "task_id", "minutes", "accept"])
            for row in rows:
                writer.writerow([row["arm"], row["task_id"], "", ""])
    return rows


