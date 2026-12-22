"""Claude Code alone vs Dokime+Claude benchmark runner.

Pre-registered protocol: goal files/claude-alone-vs-dokime-protocol.md.
This runner spends the user's own Claude Code subscription usage; it
never reads credentials and strips ANTHROPIC_API_KEY /
ANTHROPIC_AUTH_TOKEN from every child environment, so the signed-in
subscription (not API billing) is used. Hidden tests are never copied
into a workspace, named in a prompt, or put in the child environment;
scoring happens afterwards via bench/evaluate.py.

Run on a machine where `claude` is installed and signed in:

  python3 bench/run_claude_bench.py \
      --manifest /path/to/suite-v8/manifest.json \
      --out ~/claude-bench-out --model sonnet

Then send back OUT/REPORT.md, OUT/report.json and OUT/runs.json
(plus OUT/review.csv after blind review). Interrupted? Re-run the
same command with --resume; completed arm/task records are kept,
every attempt (including interrupted ones) stays counted.

Check the plan without invoking Claude or writing anything:

  python3 bench/run_claude_bench.py --manifest ... --out ... --dry-run

Arms (same model alias, same 40-turn / 15-minute budget per task):
  claude-alone          brief only, one print-mode invocation, 40 turns
  dokime-claude         contract + gates/tests + <=2 repair rounds
                        (28 + 6 + 6 turns), proof bundle, Gate 2 human
  dokime-orchestration  dokime-claude (24 + 6) + blackboard, external
                        tools, mutation, fresh-context Claude verifier
                        (4 turns, evidence-only) + verifier repair (6)
"""
import argparse
import hashlib
import json
import os
import random
import shutil
import sys
import time
from pathlib import Path

BENCH_DIR = Path(__file__).resolve().parent
REPO_ROOT = BENCH_DIR.parent
for _p in (str(REPO_ROOT), str(BENCH_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import evaluate as ev  # noqa: E402
from workflow import external_tools, mutation, quality  # noqa: E402
from workflow.blackboard import Blackboard  # noqa: E402
from workflow.claude_code import (ClaudeCodeBuilder, ClaudeCodeError,  # noqa: E402
                                  _run_process, build_command,
                                  find_claude, parse_output)
from workflow.shell_jail import run_jailed  # noqa: E402
from workflow.verifier import parse_verifier_reply  # noqa: E402
from claude_bench_report import (load_records,  # noqa: E402
                                 write_report,
                                 write_review_packets)

ARMS = ("claude-alone", "dokime-claude", "dokime-orchestration")
TURN_BUDGET = 40
WALL_BUDGET_S = 900
ALLOCATIONS = {
    "claude-alone": {"builder": 40, "repair": 0, "verifier": 0},
    "dokime-claude": {"builder": 28, "repair": 6, "verifier": 0},
    "dokime-orchestration": {"builder": 24, "repair": 6,
                             "verifier": 4},
}
CONTRACT = """# Approved contract (benchmark, Gate 1 simulated)

Implement the brief exactly: public API, error behaviour, ordering
and edge cases as written. Ship tests under tests/ and run them.
Backend quality bar: validate inputs, check authorisation/ownership
where relevant, paginate list results, no string-built SQL, no
eval/exec or shell-string execution, no hardcoded secrets, no
swallowed exceptions, no debug leftovers, no accidental O(n^2) on
hot paths, no queries in loops. Smallest change that satisfies the
brief; do not weaken existing tests."""


def allocation(arm):
    return dict(ALLOCATIONS[arm])


def plan(manifest, arms, seed):
    """Deterministic interleaved (arm, task) order for a seed."""
    pairs = [(arm, task) for task in manifest["tasks"]
             for arm in arms]
    rng = random.Random(seed)
    by_task = {}
    for arm, task in pairs:
        by_task.setdefault(task["id"], []).append((arm, task))
    ordered = []
    for task_id in sorted(by_task):
        group = by_task[task_id][:]
        rng.shuffle(group)
        ordered.extend(group)
    return ordered


def freeze_record(manifest_path, manifest, arms, model, seed):
    digest = hashlib.sha256(
        Path(manifest_path).read_bytes()).hexdigest()
    code_hashes = {}
    for rel in ("bench/run_claude_bench.py",
                "bench/claude_bench_report.py", "bench/evaluate.py",
                "workflow/gates.py", "workflow/claude_code.py"):
        path = REPO_ROOT / rel
        if path.exists():
            code_hashes[rel] = hashlib.sha256(
                path.read_bytes()).hexdigest()
    return {"protocol": "claude-alone-vs-dokime v1",
            "manifest_sha256": digest,
            "code_sha256": code_hashes,
            "tasks": [t["id"] for t in manifest["tasks"]],
            "arms": list(arms), "model_alias": model, "seed": seed,
            "turn_budget_per_task": TURN_BUDGET,
            "wall_budget_s_per_task": WALL_BUDGET_S,
            "allocations": {a: allocation(a) for a in arms}}


def _atomic_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, default=str) + "\n")
    tmp.replace(path)


def _append_jsonl(path, row):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, default=str) + "\n")


def _environ(args):
    env = dict(os.environ)
    if args.claude_bin:
        env["DOKIME_CLAUDE_BIN"] = str(
            Path(args.claude_bin).resolve())
    return env


def _invoke_claude(binary, prompt, workspace, env, model, turns,
                   timeout, allowed=None):
    argv = build_command(binary, prompt, "ask", model, turns)
    if allowed:
        argv[argv.index("--allowedTools") + 1] = allowed
    code, stdout, stderr = _run_process(argv, workspace, env, timeout)
    return parse_output(stdout, stderr, code)


def run_alone(workspace, brief, args, env):
    binary = find_claude(env)
    if not binary:
        raise ClaudeCodeError("claude binary not found", "missing")
    prompt = ("Implement the task below in this workspace. Ship "
              "tests and run them. Stay inside this workspace.\n\n"
              + brief)
    parsed = _invoke_claude(binary, prompt, workspace, env,
                            args.model, TURN_BUDGET,
                            WALL_BUDGET_S)
    return {"invocations": 1, "turns": parsed["num_turns"],
            "cost_usd": parsed["cost_usd"], "error": None,
            "session_id": parsed["session_id"]}


def _builder(workspace, task, args, env, arm):
    alloc = allocation(arm)
    return ClaudeCodeBuilder(
        workspace, environ=env, tier=task.get("tier", "app"),
        model=args.model, permissions="ask",
        timeout=WALL_BUDGET_S, max_turns=alloc["builder"],
        repair_rounds=1 if arm == "dokime-orchestration" else 2,
        repair_max_turns=alloc["repair"],
        total_timeout=WALL_BUDGET_S)


def run_dokime(workspace, brief, task, args, env):
    builder = _builder(workspace, task, args, env, "dokime-claude")
    result = builder.run(brief, CONTRACT)
    return {"invocations": result["model_calls"],
            "turns": result["steps_used"],
            "cost_usd": result["cost_usd"],
            "error": result["error"],
            "session_id": result["claude_code_session_id"],
            "stage": result["stage"]}


def _changed_text(workspace, limit=24000):
    bodies, used = [], 0
    for path in sorted(workspace.rglob("*.py")):
        rel = path.relative_to(workspace)
        if ".workflow" in rel.parts or "__pycache__" in rel.parts:
            continue
        body = path.read_text(errors="ignore")
        bodies.append(f"## {rel}\n{body[:6000]}")
        used += min(len(body), 6000)
        if used > limit:
            break
    return "\n\n".join(bodies) or "(no python files)"


def _verifier_findings(workspace, brief, args, env, deadline):
    """Fresh-context Claude verifier, read-only tools, evidence-only."""
    binary = find_claude(env)
    prompt = (
        "You are an adversarial verifier with fresh context. Judge "
        "only the brief/contract against the code below; do not edit "
        "anything. Hunt boundary, empty/invalid, ordering, "
        "idempotency and authorisation violations. Do not invent "
        "behaviour the brief does not state.\nReply with ONLY JSON: "
        '{"findings": [{"severity": "critical|high|medium|low", '
        '"claim": "...", "clause": "verbatim quote from brief or '
        'contract", "repro": "python code with one function '
        'test_repro_*() importing the implementation inside the '
        'function and asserting correct behaviour"}]}. At most 5; '
        "empty list if none. Stdlib only in repros.\n\nBrief:\n"
        + brief + "\n\nContract:\n" + CONTRACT
        + "\n\nCode:\n" + _changed_text(workspace))
    timeout = max(30, deadline - time.monotonic())
    parsed = _invoke_claude(binary, prompt, workspace, env,
                            args.model, allocation(
                                "dokime-orchestration")["verifier"],
                            timeout, allowed="Read,Glob,Grep")
    findings, error = parse_verifier_reply(parsed["result"])
    return findings, error, parsed


def _classify(workspace, brief, finding):
    """Verified only: verbatim clause + jailed repro that fails."""
    cited = quality.clause_cited(finding["clause"], brief,
                                 {"contract": CONTRACT})
    clause = finding["clause"].replace('"', "'")
    text = ("```python\n"
            f'# CLAUSE: "{clause}"\n# CATEGORY: other\n'
            f"{finding['repro']}\n```")
    modules = {p.stem for p in workspace.rglob("*.py")}
    probes = quality.parse_probes(text, brief,
                                  {"contract": CONTRACT}, modules,
                                  max_probes=1)
    runnable = quality.runnable(probes)
    if not runnable or not runnable[0]["name"].startswith(
            "test_repro_"):
        return "advisory"
    probe_dir = workspace / "_probes"
    probe_dir.mkdir(exist_ok=True)
    try:
        (probe_dir / "test_probes.py").write_text(
            quality.probe_file_source(
                runnable, runnable[0].get("header_imports", ())))
        result = run_jailed(
            workspace,
            "python3 - <<'PYEOF'\n" + quality.PROBE_RUNNER
            + "\nPYEOF", timeout=60)
    finally:
        shutil.rmtree(probe_dir, ignore_errors=True)
    results, import_error = quality.parse_probe_output(
        result["output"])
    outcome = results.get(runnable[0]["name"])
    if import_error or outcome is None:
        return "advisory"
    if outcome["passed"]:
        return "refuted"
    return "verified" if cited else "advisory"


def run_orchestration(workspace, brief, task, args, env):
    started = time.monotonic()
    deadline = started + WALL_BUDGET_S
    board = Blackboard(workspace / ".workflow" / "blackboard.jsonl")
    board.append("contract", "orchestrator", "gate1",
                 "benchmark contract approved (Gate 1 simulated)")
    builder = _builder(workspace, task, args, env,
                       "dokime-orchestration")
    result = builder.run(brief, CONTRACT)
    stats = {"external": external_tools.run_external_tools(workspace),
             "mutation": mutation.run_mutation(
                 workspace,
                 "python3 -m unittest discover -s tests -v"
                 if (workspace / "tests").is_dir() else None,
                 run_jailed, deadline=deadline),
             "verifier": {"claims": 0, "verified": 0,
                          "advisory": 0, "refuted": 0,
                          "error": None}}
    board.append("evidence", "orchestrator", "challengers",
                 "external tools + mutation recorded",
                 evidence={"external_ran": stats["external"]["ran"],
                           "mutation": stats["mutation"]["score"]})
    invocations = result["model_calls"]
    turns = result["steps_used"]
    cost = result["cost_usd"]
    try:
        findings, error, parsed = _verifier_findings(
            workspace, brief, args, env, deadline)
        invocations += 1
        turns += parsed["num_turns"]
        cost += parsed["cost_usd"]
        stats["verifier"]["error"] = error
        verified = []
        for finding in findings[:5]:
            verdict = _classify(workspace, brief, finding)
            stats["verifier"]["claims"] += 1
            stats["verifier"][verdict] += 1
            board.append("finding", "verifier", "verify",
                         finding["claim"],
                         evidence={"verdict": verdict})
            if verdict == "verified":
                verified.append(finding)
        if verified:
            prompt = ("A fresh-context verifier proved these "
                      "contract violations with failing "
                      "reproductions. Fix ONLY these, minimally, "
                      "and re-run tests:\n" + "\n".join(
                          f"- {f['claim']} (clause: {f['clause']})"
                          for f in verified))
            builder.repair_with(prompt)
            invocations = builder.calls + 1
            turns = sum(t["num_turns"] for t in builder.trace) \
                + parsed["num_turns"]
            cost = builder.cost_usd + parsed["cost_usd"]
    except ClaudeCodeError as exc:
        stats["verifier"]["error"] = str(exc)
    return {"invocations": invocations, "turns": turns,
            "cost_usd": round(cost, 6), "error": result["error"],
            "session_id": result["claude_code_session_id"],
            "stage": result["stage"], "orchestration": stats}


RUNNERS = {"claude-alone": lambda w, b, t, a, e: run_alone(w, b, a, e),
           "dokime-claude": run_dokime,
           "dokime-orchestration": run_orchestration}


def run_one(arm, task, manifest, manifest_path, args, env):
    manifest_dir = Path(manifest["_dir"])
    brief = (manifest_dir / task["brief"]).read_text()
    root = Path(args.out) / arm / task["id"]
    workspace = root / "workspace"
    if workspace.exists():
        shutil.rmtree(workspace)
    shutil.copytree(manifest_dir / task["starter"], workspace)
    _append_jsonl(Path(args.out) / "attempts.jsonl",
                  {"arm": arm, "task_id": task["id"],
                   "started": time.time()})
    started = time.monotonic()
    error = None
    try:
        outcome = RUNNERS[arm](workspace, brief, task, args, env)
    except Exception as exc:  # counted and scored, never hidden
        error = f"{type(exc).__name__}: {exc}"
        outcome = {"invocations": 0, "turns": 0, "cost_usd": 0.0,
                   "error": error}
    wall_min = (time.monotonic() - started) / 60.0
    meta = {"model_calls": outcome["invocations"],
            "wall_minutes": round(wall_min, 3),
            "cost_usd": outcome["cost_usd"],
            "human_minutes": 0, "human_interventions": 0}
    record = ev.evaluate_task(task["id"], workspace, system=arm,
                              meta=meta,
                              manifest_path=manifest_path)
    record.update({"turns": outcome["turns"],
                   "invocations": outcome["invocations"],
                   "model_alias": args.model,
                   "error": outcome.get("error") or error,
                   "human_review_minutes": None,
                   "simulated_gate_minutes_est":
                       8 if arm != "claude-alone" else 0})
    if "orchestration" in outcome:
        record["orchestration"] = outcome["orchestration"]
    _atomic_json(root / "run-record.json", record)
    return record


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--model", default="sonnet")
    parser.add_argument("--arms", default="claude-alone,dokime-claude")
    parser.add_argument("--seed", type=int, default=20261222)
    parser.add_argument("--claude-bin", default=None,
                        help="path to claude binary (fake in tests)")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--report-only", action="store_true",
                        help="regenerate report/review packets only")
    args = parser.parse_args(argv)
    arms = [a.strip() for a in args.arms.split(",") if a.strip()]
    unknown = [a for a in arms if a not in ARMS]
    if unknown:
        parser.error(f"unknown arms: {unknown}; known: {ARMS}")
    manifest = ev.load_manifest(args.manifest)
    freeze = freeze_record(args.manifest, manifest, arms,
                           args.model, args.seed)
    ordered = plan(manifest, arms, args.seed)
    if args.dry_run:
        print(json.dumps({"dry_run": True, "freeze": freeze,
                          "order": [[a, t["id"]]
                                    for a, t in ordered]},
                         indent=2))
        return 0
    out = Path(args.out)
    freeze_path = out / "freeze.json"
    if freeze_path.exists():
        existing = json.loads(freeze_path.read_text())
        if existing != freeze and not args.report_only:
            raise SystemExit(
                "freeze mismatch: this out dir belongs to a "
                "different frozen run; use a new --out")
    else:
        _atomic_json(freeze_path, freeze)
    if not args.report_only:
        _run_arms(args, manifest, ordered, out, freeze)
    records = load_records(out)
    write_review_packets(out, records, manifest, args.seed)
    report = write_report(out, records, freeze)
    print(report["verdict"])
    print(f"Report: {out / 'REPORT.md'}")
    return 0


def _run_arms(args, manifest, ordered, out, freeze):
    env = _environ(args)
    if not find_claude(env):
        raise SystemExit(
            "claude binary not found. Install Claude Code, "
            "run `claude` once and sign in yourself, then "
            "re-run. This runner never reads credentials.")
    for arm, task in ordered:
        record_path = out / arm / task["id"] / "run-record.json"
        if args.resume and record_path.exists():
            print(json.dumps({"skipped_existing": True,
                              "arm": arm,
                              "task_id": task["id"]}),
                  flush=True)
            continue
        record = run_one(arm, task, manifest, args.manifest,
                         args, env)
        print(json.dumps(
            {"arm": arm, "task_id": task["id"],
             "completed": record["completed"],
             "hidden": f"{record['hidden_tests_passed']}/"
                       f"{record['hidden_tests_total']}"}),
            flush=True)
        write_report(out, load_records(out), freeze)


if __name__ == "__main__":
    raise SystemExit(main())
