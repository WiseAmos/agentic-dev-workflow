"""Evaluate one produced project against a frozen suite task.

Usage:
  python3 bench/evaluate.py --task bugfix-01 --target DIR \
      [--system NAME] [--runs-file runs.json] [--meta '{"model_calls": 12}'] \
      [--timeout SECONDS] [--manifest PATH]

Runs the task's hidden unittest suite in a subprocess with
PYTHONPATH=target, runs workflow.gates.check on the target, counts
diff lines vs the starter, and emits one run-record JSON compatible
with bench/score.py. With --runs-file the record is appended to that
JSON list (every run logged, failures included).

Definitions: completed = every hidden test passed (and no timeout).
regressions/change_regressions count failed hidden tests in classes
whose name contains "Original" or "Regression" (longitudinal task);
0 for other tasks. security_*/dsa_defects count gate findings in the
gate categories below. Honest limit: gate categories are heuristics.
"""
import argparse
import difflib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

BENCH_DIR = Path(__file__).resolve().parent
REPO_ROOT = BENCH_DIR.parent
DEFAULT_MANIFEST = BENCH_DIR / "suite" / "manifest.json"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from workflow import gates  # noqa: E402

SECURITY_GATES = {"secrets", "sql-injection", "dangerous", "authz-tests",
                  "rate-limit", "input-validation", "error-leak",
                  "swallowed-error"}
DSA_GATES = {"dsa", "n-plus-1", "unbounded-load", "pagination", "indexes"}
META_DEFAULTS = {
    "lint_type_errors": 0, "visual_defects": 0, "human_minutes": 0,
    "human_interventions": 0, "wall_minutes": 0, "model_calls": 0,
    "cost_usd": 0, "design_blind_score": None,
    "attack_passed": 0, "attack_total": 0, "load_p95_ms": None,
}
RESULT_RE = re.compile(r"^(test_\w+) \(([\w\.]+)\) \.\.\. "
                       r"(ok|FAIL|ERROR|skipped.*)$", re.M)
RAN_RE = re.compile(r"^Ran (\d+) tests?", re.M)
SKIP_PARTS = {"__pycache__", ".git", ".workflow", "node_modules"}


def load_manifest(manifest_path=None):
    path = Path(manifest_path) if manifest_path else DEFAULT_MANIFEST
    with open(path) as fh:
        manifest = json.load(fh)
    manifest["_dir"] = str(path.resolve().parent)
    return manifest


def find_task(manifest, task_id):
    for task in manifest["tasks"]:
        if task["id"] == task_id:
            return task
    known = ", ".join(t["id"] for t in manifest["tasks"])
    raise ValueError(f"unknown task {task_id!r}; known: {known}")


def _task_path(manifest, task, key):
    return Path(manifest["_dir"]) / task[key]


def parse_unittest_output(text):
    results = [{"test": m.group(1), "class": m.group(2),
                "status": m.group(3)} for m in RESULT_RE.finditer(text)]
    ran = RAN_RE.search(text)
    total = int(ran.group(1)) if ran else len(results)
    passed = sum(1 for r in results if r["status"] == "ok")
    return {"passed": passed, "total": max(total, len(results)),
            "results": results}


def run_hidden_tests(manifest, task, target, timeout=120):
    hidden_dir = _task_path(manifest, task, "hidden")
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(target).resolve())
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    cmd = [sys.executable, "-m", "unittest", "discover",
           "-s", str(hidden_dir), "-p", "test_hidden.py", "-v"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=timeout, env=env)
        parsed = parse_unittest_output(proc.stderr + proc.stdout)
        parsed["timed_out"] = False
        parsed["returncode"] = proc.returncode
        return parsed
    except subprocess.TimeoutExpired as exc:
        text = (exc.stderr or b"")
        if isinstance(text, bytes):
            text = text.decode(errors="ignore")
        parsed = parse_unittest_output(text)
        parsed["timed_out"] = True
        parsed["returncode"] = None
        return parsed


def _text_files(root):
    root = Path(root)
    files = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if SKIP_PARTS & set(rel.parts):
            continue
        try:
            files[str(rel)] = path.read_text()
        except (UnicodeDecodeError, OSError):
            continue
    return files


def diff_lines(starter_dir, target_dir):
    starter = _text_files(starter_dir)
    target = _text_files(target_dir)
    total = 0
    for name in sorted(set(starter) | set(target)):
        before = starter.get(name, "").splitlines()
        after = target.get(name, "").splitlines()
        for line in difflib.unified_diff(before, after, lineterm=""):
            if line.startswith(("+", "-")) and \
                    not line.startswith(("+++", "---")):
                total += 1
    return total


def gate_counts(findings):
    def count(gate_set, severity=None):
        return sum(1 for f in findings if f["gate"] in gate_set
                   and (severity is None or f["severity"] == severity))
    return {
        "security_critical": count(SECURITY_GATES, "critical"),
        "security_high": count(SECURITY_GATES, "high"),
        "dsa_defects": count(DSA_GATES),
    }


def regression_count(task, results):
    if task["class"] != "longitudinal-change":
        return 0
    return sum(1 for r in results if r["status"] != "ok"
               and ("Original" in r["class"] or "Regression" in r["class"]))


def build_record(task, system, hidden, gate_report, lines_changed, meta):
    completed = bool(hidden["total"]) and not hidden["timed_out"] \
        and hidden["passed"] == hidden["total"]
    regressions = regression_count(task, hidden["results"])
    longitudinal = task["class"] == "longitudinal-change"
    record = {
        "system": system,
        "task_id": task["id"],
        "task_class": task["class"],
        "completed": completed,
        "hidden_tests_passed": hidden["passed"],
        "hidden_tests_total": hidden["total"],
        "hidden_timed_out": hidden["timed_out"],
        "regressions": regressions,
        "diff_lines": lines_changed,
        "change_regressions": regressions if longitudinal else 0,
        "change_diff_lines": lines_changed if longitudinal else 0,
        "gate_tier": gate_report["tier"],
        "gate_passed": gate_report["passed"],
        "gate_blocking": gate_report["blocking"],
        "gate_findings": len(gate_report["findings"]),
    }
    record.update(gate_counts(gate_report["findings"]))
    for key, default in META_DEFAULTS.items():
        record[key] = (meta or {}).get(key, default)
    return record


def evaluate_task(task_id, target, system="unknown", meta=None,
                  timeout=120, manifest_path=None):
    target = Path(target)
    if not target.is_dir():
        raise ValueError(f"target is not a directory: {target}")
    manifest = load_manifest(manifest_path)
    task = find_task(manifest, task_id)
    hidden = run_hidden_tests(manifest, task, target, timeout=timeout)
    gate_report = gates.check(target, tier=task.get("tier", "app"))
    lines_changed = diff_lines(_task_path(manifest, task, "starter"), target)
    return build_record(task, system, hidden, gate_report,
                        lines_changed, meta)


def append_run(runs_file, record):
    path = Path(runs_file)
    runs = []
    if path.exists() and path.read_text().strip():
        with open(path) as fh:
            runs = json.load(fh)
        if not isinstance(runs, list):
            raise ValueError(f"runs file is not a JSON list: {path}")
    runs.append(record)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as fh:
        json.dump(runs, fh, indent=2)
        fh.write("\n")
    return runs


def parse_meta(value):
    if not value:
        return {}
    if value.lstrip().startswith("{"):
        return json.loads(value)
    with open(value) as fh:
        return json.load(fh)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--task", required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--system", default="unknown")
    parser.add_argument("--runs-file")
    parser.add_argument("--meta", help="JSON object or path to JSON file")
    parser.add_argument("--timeout", type=float, default=120)
    parser.add_argument("--manifest")
    args = parser.parse_args(argv)
    try:
        record = evaluate_task(args.task, args.target, system=args.system,
                               meta=parse_meta(args.meta),
                               timeout=args.timeout,
                               manifest_path=args.manifest)
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        sys.stderr.write(f"evaluate: {exc}\n")
        return 2
    if args.runs_file:
        append_run(args.runs_file, record)
    sys.stdout.write(json.dumps(record, indent=2) + "\n")
    return 0 if record["completed"] else 1


if __name__ == "__main__":
    sys.exit(main())
