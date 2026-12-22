"""CLI: init | check | proof | ledger | scale | prompts |
run | approve | reject | resume | status.

Two human gates: Gate 1 approves contracts before code; Gate 2 approves the
proof bundle. The builder cannot self-approve.
"""
import argparse
import json
import shlex
import subprocess
import sys
from pathlib import Path

from . import gates, ledger as ledger_mod, scale as scale_mod
from .templates import CONTRACTS, PROMPTS


def cmd_init(args):
    root = Path(args.target)
    wf = root / ".workflow"
    (wf / "prompts").mkdir(parents=True, exist_ok=True)
    written, skipped = [], []
    files = dict(CONTRACTS)
    files.update({f"prompts/{k}.md": v for k, v in PROMPTS.items()})
    files["refusal-ledger.json"] = "[]\n"
    for name, content in files.items():
        p = wf / name
        if p.exists() and not args.force:
            skipped.append(str(p))
            continue
        p.write_text(content)
        written.append(str(p))
    print(json.dumps({"written": written, "skipped_existing": skipped,
                      "next": "Fill intake + architecture + acceptance, then "
                              "human Gate 1 approval (Status: APPROVED)."}, indent=2))
    return 0


def _print_check(result):
    for f in result["findings"]:
        print(f"[{f['severity'].upper()}] {f['gate']} {f['file']}:{f['line']} "
              f"{f['message']}\n    why: {f['why']}\n    fix: {f['fix']}")
    print(f"\n{result['files_scanned']} files, {len(result['findings'])} findings, "
          f"{result['blocking']} blocking at tier={result['tier']} -> "
          f"{'PASS' if result['passed'] else 'BLOCKED'}")
    print(result["note"])


def cmd_check(args):
    result = gates.check(args.target, tier=args.tier)
    print(json.dumps(result, indent=2)) if args.json else _print_check(result)
    return 0 if result["passed"] else 1


def cmd_ledger(args):
    path = args.file or str(Path(args.target) / ".workflow" / "refusal-ledger.json")
    if args.action == "add":
        entry, summ = ledger_mod.add(path, args.category, args.rejected,
                                     args.why, args.gate)
        print(json.dumps({"added": entry, "summary": summ}, indent=2))
        if entry["category"] in summ["promote_to_gate"]:
            print(f"PROMOTE TO DETERMINISTIC GATE: '{entry['category']}' "
                  f"rejected >=2 times.")
    else:
        entries = ledger_mod.load(path)
        print(json.dumps({"entries": entries,
                          "summary": ledger_mod.summary(entries)}, indent=2))
    return 0


def cmd_scale(args):
    ns = [int(x) for x in args.ns.split(",")]
    fn = scale_mod.load_callable(args.python) if args.python else None
    result = scale_mod.run_scale(ns, args.budget, fn=fn, cmd=args.cmd,
                                 repeats=args.repeats)
    print(json.dumps(result, indent=2))
    return 0 if result["passed"] else 1


def cmd_prompts(args):
    if args.role:
        print(PROMPTS[args.role])
    else:
        print("\n".join(PROMPTS))
    return 0


# -- runner commands (run/approve/reject/resume/status) ----------------------
def _read_dir_files(dirpath):
    root = Path(dirpath)
    if not root.is_dir():
        raise ValueError(f"not a directory: {dirpath}")
    files = {}
    for p in sorted(root.rglob("*")):
        if p.is_file() and "__pycache__" not in p.parts:
            files[p.relative_to(root).as_posix()] = p.read_text(errors="ignore")
    return files


def _make_model(args):
    """Return (model, label). Fake is labelled scripted, never a real model."""
    from .model import FakeModel, NimModel
    kind = getattr(args, "model", None) or (
        "fake" if getattr(args, "fake_responses", None) else "nim")
    if kind == "fake":
        if not args.fake_responses:
            raise ValueError("--model fake requires --fake-responses FILE "
                             "(JSON list of scripted responses)")
        responses = json.loads(Path(args.fake_responses).read_text())
        if not isinstance(responses, list):
            raise ValueError("--fake-responses must be a JSON list")
        model = FakeModel(responses, name="fake-scripted")
        return model, {"kind": "fake",
                       "label": "FAKE scripted responses (--fake-responses); "
                                "proves harness plumbing only, not model quality"}
    model = NimModel(model=args.nim_model) if args.nim_model else NimModel()
    return model, {"kind": "nim", "label": f"NVIDIA NIM model {model.model}"}


def _print_state(state, ok_stages, label=None):
    out = dict(state)
    if label:
        out["cli_model"] = label
    print(json.dumps(out, indent=2, default=str))
    return 0 if state.get("stage") in ok_stages else 1


def _cli_error(exc):
    print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}), file=sys.stderr)
    return 1


def cmd_run(args):
    from .runner import Runner
    try:
        brief = (Path(args.brief_file).read_text() if args.brief_file
                 else args.brief)
        contracts = (_read_dir_files(args.contracts_dir)
                     if args.contracts_dir else None)
        acceptance = (_read_dir_files(args.acceptance_dir)
                      if args.acceptance_dir else None)
        model, label = _make_model(args)
        config = {"tier": args.tier,
                  "test_cmd": shlex.split(args.test_cmd) if args.test_cmd else None,
                  "use_contracts": not args.no_contracts,
                  "use_gates": not args.no_gates,
                  "use_reviewers": not args.no_reviewers,
                  "use_ledger": not args.no_ledger,
                  "max_repair_rounds": args.max_repair_rounds,
                  "max_diff_lines": args.max_diff_lines,
                  "builder_name": args.builder_name}
        runner = Runner(args.target, model, config)
        state = runner.start(brief, contracts=contracts,
                             acceptance_tests=acceptance)
        if state["stage"] == "building":  # gate1 skipped by ablation: no pause
            state = runner.resume()
        return _print_state(state, {"gate1_pending", "gate2_pending", "done"},
                            label)
    except Exception as exc:  # CLI boundary: report, exit nonzero
        return _cli_error(exc)


def cmd_approve(args):
    from .runner import Runner
    try:
        model, label = _make_model(args) if args.resume else (None, None)
        runner = Runner(args.target, model)
        state = runner.approve(args.gate, args.approver,
                               simulated=args.simulated)
        if args.resume and state["stage"] == "building":
            state = runner.resume()
        return _print_state(state, {"building", "gate2_pending", "done"}, label)
    except Exception as exc:
        return _cli_error(exc)


def cmd_reject(args):
    from .runner import Runner
    try:
        state = Runner(args.target).reject(args.gate, args.approver, args.reason)
        return _print_state(state, {"rejected"})
    except Exception as exc:
        return _cli_error(exc)


def cmd_resume(args):
    from .runner import Runner
    try:
        model, label = _make_model(args)
        state = Runner(args.target, model).resume()
        return _print_state(state, {"gate2_pending", "done"}, label)
    except Exception as exc:
        return _cli_error(exc)


def cmd_status(args):
    from .runner import Runner
    try:
        return _print_state(Runner(args.target).status(),
                            {"intake", "gate1_pending", "building", "gates",
                             "review", "repair", "proof", "gate2_pending",
                             "done", "failed", "rejected"})
    except Exception as exc:
        return _cli_error(exc)


def _add_model_args(p):
    p.add_argument("--model", choices=["fake", "nim"],
                   help="fake = scripted --fake-responses (labelled); "
                        "nim = NVIDIA NIM via secure helper (default)")
    p.add_argument("--fake-responses",
                   help="JSON list file of scripted fake responses")
    p.add_argument("--nim-model", help="NIM model name override")


def _add_runner_subparsers(sub):
    p = sub.add_parser("run", help="start a persisted run (pauses at Gate 1)")
    p.add_argument("target")
    brief = p.add_mutually_exclusive_group(required=True)
    brief.add_argument("--brief-file")
    brief.add_argument("--brief")
    p.add_argument("--tier", choices=sorted(gates.TIER_BLOCKS),
                   default="production")
    p.add_argument("--test-cmd", help="allowlisted argv, e.g. "
                   "'python3 -m unittest discover -s tests'")
    p.add_argument("--no-contracts", action="store_true",
                   help="ablation: skip planner + Gate 1 (recorded)")
    p.add_argument("--no-gates", action="store_true", help="ablation (recorded)")
    p.add_argument("--no-reviewers", action="store_true",
                   help="ablation (recorded)")
    p.add_argument("--no-ledger", action="store_true", help="ablation (recorded)")
    p.add_argument("--contracts-dir",
                   help="dir of contract files (paths mirror .workflow/)")
    p.add_argument("--acceptance-dir",
                   help="dir of locked acceptance tests (paths mirror target)")
    p.add_argument("--max-repair-rounds", type=int, default=3)
    p.add_argument("--max-diff-lines", type=int, default=1200)
    p.add_argument("--builder-name", default="builder-agent")
    _add_model_args(p)
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("approve", help="approve gate1|gate2 (not the builder)")
    p.add_argument("target"); p.add_argument("gate", choices=["gate1", "gate2"])
    p.add_argument("--approver", required=True)
    p.add_argument("--simulated", action="store_true",
                   help="label this approval simulated, not human sign-off")
    p.add_argument("--resume", action="store_true",
                   help="after gate1, immediately run the build loop")
    _add_model_args(p)
    p.set_defaults(func=cmd_approve)

    p = sub.add_parser("reject", help="reject gate1|gate2 with a reason")
    p.add_argument("target"); p.add_argument("gate", choices=["gate1", "gate2"])
    p.add_argument("--approver", required=True)
    p.add_argument("--reason", required=True)
    p.set_defaults(func=cmd_reject)

    p = sub.add_parser("resume", help="run build/repair loop to Gate 2 or failed")
    p.add_argument("target")
    _add_model_args(p)
    p.set_defaults(func=cmd_resume)

    p = sub.add_parser("status", help="show persisted run state")
    p.add_argument("target")
    p.set_defaults(func=cmd_status)


def _git(root, *argv):
    try:
        r = subprocess.run(["git", "-C", str(root), *argv],
                           capture_output=True, text=True, timeout=30)
        return r.stdout.strip() if r.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def cmd_proof(args):
    root = Path(args.target)
    wf = root / ".workflow"
    contracts = {}
    for name in CONTRACTS:
        p = wf / name
        contracts[name] = {"present": p.exists(),
                           "approved": p.exists() and "Status: APPROVED" in p.read_text()}
    result = gates.check(root, tier=args.tier)
    test = None
    if args.test_cmd:
        r = subprocess.run(shlex.split(args.test_cmd), cwd=root,
                           capture_output=True, text=True, timeout=900)
        test = {"cmd": args.test_cmd, "exit_code": r.returncode,
                "tail": (r.stdout + r.stderr)[-2000:]}
    scale_result = json.loads(Path(args.scale_json).read_text()) if args.scale_json else None
    bundle = {
        "target": str(root), "tier": args.tier, "contracts": contracts,
        "gates": {"passed": result["passed"], "blocking": result["blocking"],
                  "findings": result["findings"]},
        "tests": test, "scale": scale_result,
        "git_diff_stat": _git(root, "diff", "--stat") or "(not a git repo / no diff)",
        "git_status": _git(root, "status", "--short") or "",
        "approval": {"builder": args.builder or "", "approver": "",
                     "rule": "Approver must be human/independent and differ from builder. "
                             "Builder cannot self-approve (Gate 2).",
                     "signed": False},
    }
    out = Path(args.out) if args.out else wf / "proof"
    out.mkdir(parents=True, exist_ok=True)
    (out / "proof-bundle.json").write_text(json.dumps(bundle, indent=2) + "\n")
    md = [f"# Proof bundle — {root} (tier: {args.tier})", "",
          "## Contracts (Gate 1)"]
    md += [f"- {k}: present={v['present']} approved={v['approved']}"
           for k, v in contracts.items()]
    md += ["", f"## Gates: {'PASS' if result['passed'] else 'BLOCKED'} "
           f"({result['blocking']} blocking, {len(result['findings'])} findings)"]
    md += [f"- [{f['severity']}] {f['gate']} {f['file']}:{f['line']} {f['message']}"
           for f in result["findings"]] or ["- none"]
    md += ["", "## Tests",
           f"- {test['cmd']}: exit {test['exit_code']}" if test else "- not run (provide --test-cmd)",
           "", "## DSA scaling",
           f"- budget {scale_result['budget']}, measured exponent "
           f"{scale_result['measured_exponent']}, passed={scale_result['passed']}"
           if scale_result else "- not provided (provide --scale-json from `scale`)",
           "", "## Git diff stat", "```", bundle["git_diff_stat"], "```",
           "", "## Gate 2 approval",
           f"- Builder: {bundle['approval']['builder'] or '(fill in)'}",
           "- Approver (human/independent, must differ from builder): ",
           "- Signed: [ ]"]
    (out / "proof-bundle.md").write_text("\n".join(md) + "\n")
    print(json.dumps({"proof_md": str(out / "proof-bundle.md"),
                      "proof_json": str(out / "proof-bundle.json"),
                      "gates_passed": result["passed"],
                      "tests_exit": test["exit_code"] if test else None}, indent=2))
    ok = result["passed"] and (test is None or test["exit_code"] == 0)
    return 0 if ok else 1


def _add_existing_subparsers(sub):
    p = sub.add_parser("init", help="scaffold contracts into a target repo")
    p.add_argument("target"); p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("check", help="deterministic quality gates")
    p.add_argument("target")
    p.add_argument("--tier", choices=sorted(gates.TIER_BLOCKS), default="app")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("proof", help="generate proof bundle for Gate 2")
    p.add_argument("target")
    p.add_argument("--tier", choices=sorted(gates.TIER_BLOCKS), default="app")
    p.add_argument("--test-cmd"); p.add_argument("--scale-json")
    p.add_argument("--builder"); p.add_argument("--out")
    p.set_defaults(func=cmd_proof)

    p = sub.add_parser("ledger", help="refusal ledger add/list")
    p.add_argument("action", choices=["add", "list"])
    p.add_argument("--target", default=".")
    p.add_argument("--file")
    p.add_argument("--category"); p.add_argument("--rejected")
    p.add_argument("--why"); p.add_argument("--gate", default="")
    p.set_defaults(func=cmd_ledger)

    p = sub.add_parser("scale", help="DSA scaling benchmark vs declared budget")
    p.add_argument("--ns", default="1000,10000,100000")
    p.add_argument("--budget", required=True, help="e.g. 'O(n)', 'O(n log n)', 'O(n^2)'")
    p.add_argument("--python", help="module:function taking n")
    p.add_argument("--cmd", help="command template with {n} placeholder (no shell)")
    p.add_argument("--repeats", type=int, default=3)
    p.set_defaults(func=cmd_scale)

    p = sub.add_parser("prompts", help="list/show agent role contracts")
    p.add_argument("role", nargs="?", choices=sorted(PROMPTS))
    p.set_defaults(func=cmd_prompts)


KNOWN_COMMANDS = {"init", "check", "proof", "ledger", "scale", "prompts",
                  "run", "approve", "reject", "resume", "status"}


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    # No args, `dokime ...`, or a plain-language task: the easy front door.
    if not argv or argv[0] == "dokime" or (
            argv[0] not in KNOWN_COMMANDS
            and argv[0] not in ("-h", "--help")):
        from .tui import main as dokime_main
        return dokime_main(argv[1:] if argv[:1] == ["dokime"] else argv)
    ap = argparse.ArgumentParser(prog="workflow",
                                 description="Backend-first agentic dev workflow pack")
    sub = ap.add_subparsers(dest="cmd", required=True)
    _add_existing_subparsers(sub)
    _add_runner_subparsers(sub)
    args = ap.parse_args(argv)
    if args.cmd == "ledger" and args.action == "add" and not (
            args.category and args.rejected and args.why):
        ap.error("ledger add requires --category, --rejected, --why")
    if args.cmd == "scale" and bool(args.python) == bool(args.cmd):
        ap.error("scale requires exactly one of --python / --cmd")
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
