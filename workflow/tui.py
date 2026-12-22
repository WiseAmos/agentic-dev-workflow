"""dokime (Greek: test/proof): Claude-Code-easy front door.

Type ``dokime`` anywhere: it inspects the workspace, then a prompt.
Task (@file mentions work) -> contract -> Gate 1 inline -> jailed
builder -> gates/tests -> proof -> Gate 2 inline, never auto-approved.
Sessions persist in .workflow/sessions/ (--continue/--resume//new).
Zero deps, ANSI on tty only. Keys from env only (Claude via
ANTHROPIC_API_KEY, OpenRouter, OpenAI-compatible), never logged.
"""
import argparse
import getpass
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from . import gates, ledger as ledger_mod
from .inspect import format_inspection, inspect_workspace, scaffold
from .providers import resolve_model
from .sessions import SessionStore, context_text
from .tui_commands import CommandsMixin

NAME = "dokime"
TAGLINE = ("proof-carrying diffs: contracts, gates, proof. "
           "Builder never self-approves.")
MENTION_RE = re.compile(r"@([\w./-]+)")


def parse_command(line):
    """'/check production' -> ('/check', 'production'); plain text -> None."""
    text = (line or "").strip()
    if not text.startswith("/"):
        return None
    parts = text.split(None, 1)
    return parts[0].lower(), (parts[1].strip() if len(parts) > 1 else "")


def parse_mentions(text):
    """@path mentions in a task, in order, de-duplicated."""
    seen = []
    for match in MENTION_RE.findall(text or ""):
        if match not in seen:
            seen.append(match)
    return seen


class _Style:
    def __init__(self, enabled):
        self.enabled = enabled

    def _wrap(self, code, text):
        return f"\033[{code}m{text}\033[0m" if self.enabled else text

    def bold(self, text): return self._wrap("1", text)
    def dim(self, text): return self._wrap("2", text)
    def green(self, text): return self._wrap("32", text)
    def red(self, text): return self._wrap("31", text)
    def cyan(self, text): return self._wrap("36", text)


class DokimeSession(CommandsMixin):
    """Interactive session; input/output/model/builder are injectable."""

    def __init__(self, root=".", input_fn=None, output_fn=None,
                 environ=None, demo=False, model_name=None, tier="app",
                 is_tty=None, builder_fn=None, approver=None,
                 resume=None, continue_session=False, new_session=False,
                 stream=False):
        self.root = Path(root).expanduser()
        self.input = input_fn or (lambda prompt: input(prompt))
        self.out = output_fn or print
        self.environ = os.environ if environ is None else environ
        self.demo = demo
        self.model_name = model_name
        self.tier = tier
        self.stream = stream
        tty = sys.stdout.isatty() if is_tty is None else is_tty
        self.style = _Style(bool(tty) and "NO_COLOR" not in self.environ)
        self.builder_fn = builder_fn
        self.approver = approver or self.environ.get("DOKIME_USER") \
            or getpass.getuser()
        self._model = None
        self._model_label = None
        self._model_hint = None
        self.store = SessionStore(self.root)
        self.session = self._initial_session(resume, continue_session,
                                             new_session)

    def _initial_session(self, resume, continue_session, new_session):
        if new_session:
            return self.store.create()
        if resume:
            found = self.store.load(resume) if resume != "latest" \
                else self.store.latest()
            if found:
                self.store.set_current(found["id"])
                return found
        if continue_session or resume:
            found = self.store.current()
            if found:
                return found
        return self.store.create()

    def say(self, text=""):
        self.out(text)

    def ask(self, prompt):
        return self.input(prompt).strip()

    def ask_yes(self, prompt, default=True):
        suffix = "[Y/n]" if default else "[y/N]"
        try:
            answer = self.ask(f"{prompt} {suffix} ").lower()
        except EOFError:
            return False
        return default if not answer else answer in ("y", "yes")

    @property
    def calls(self):
        return self.session.get("calls", 0)

    @calls.setter
    def calls(self, value):
        self.session["calls"] = value

    @property
    def cost_usd(self):
        return self.session.get("cost_usd", 0.0)

    @cost_usd.setter
    def cost_usd(self, value):
        self.session["cost_usd"] = value

    def persist(self, **fields):
        self.session.update(fields)
        self.store.save(self.session)
        self.store.set_current(self.session["id"])
        # Legacy single-file state for older tooling/inspection.
        legacy = self.root / ".workflow" / "dokime-session.json"
        legacy.parent.mkdir(parents=True, exist_ok=True)
        legacy.write_text(json.dumps(
            {k: self.session.get(k) for k in
             ("id", "name", "stage", "task", "calls", "cost_usd",
              "changed_files", "gate1_approved_by", "gate2_approved_by")}, indent=2, default=str) + "\n")
        return self.session

    def switch_session(self, session):
        self.session = session
        self.store.set_current(session["id"])
        self.persist()

    def add_history(self, role, text):
        self.session.setdefault("history", []).append(
            {"role": role, "text": str(text)[:2000]})
        self.persist()

    def model(self):
        if self._model is None:
            on_token = (lambda tok: self.out(tok)) if self.stream else None
            self._model, self._model_label, self._model_hint = resolve_model(
                self.environ, demo=self.demo, model_name=self.model_name,
                stream=self.stream, on_token=on_token)
        return self._model, self._model_label, self._model_hint

    def startup(self):
        s = self.style
        self.say(s.bold(NAME) + s.dim("  (Greek: test, proof, trial)"))
        self.say(s.dim(TAGLINE))
        self.say()
        if not self.root.exists():
            if self.ask_yes(f"{self.root} does not exist. Create it?"):
                self.root.mkdir(parents=True)
            else:
                return False
        info = inspect_workspace(self.root, tier=self.tier)
        for line in format_inspection(info):
            self.say(line)
        self.say(f"  session: {self.session['id']} "
                 f"({self.session.get('name')}), "
                 f"{len(self.session.get('history', []))} history item(s), "
                 f"{self.calls} call(s), ${self.cost_usd:.4f}")
        if self.session.get("stage") in ("interrupted", "gate2_pending",
                                         "gate1_pending", "planned"):
            self.say(s.cyan(f"  unfinished task ({self.session['stage']}): "
                            f"{str(self.session.get('task') or '')[:80]}"
                            "  -> /resume"))
        if info["empty"]:
            auto = self.session.get("permissions") == "auto"
            if auto or self.ask_yes("Empty workspace. Scaffold contracts "
                                    "and start fresh?"):
                written = scaffold(self.root)
                self.say(f"  scaffolded .workflow/ ({len(written)} files). "
                         "Describe what to build below.")
            else:
                self.say("  ok, nothing written. Describe a task or /help.")
        self.say()
        self.say(s.dim("Describe a task (@file mentions work), /help for "
                       "commands, /new for a fresh chat. Ctrl-C is safe: "
                       "dokime --continue resumes."))
        return True

    def dispatch(self, line):
        parsed = parse_command(line)
        if parsed is None:
            if line.strip():
                self.run_task(line.strip())
            return True
        name, arg = parsed
        if name in ("/exit", "/quit"):
            self.persist()
            self.say("bye. Resume with dokime --continue.")
            return False
        if name == "/demo":
            self.demo, self._model = True, None
            self.say("demo mode on: scripted model, no spend, flow only.")
            return True
        if name == "/clear":
            self.say("\033[2J\033[H" if self.style.enabled else "")
            return True
        if name == "/resume":
            self.cmd_resume(arg)
            return True
        handler = {"/help": self.cmd_help, "/new": self.cmd_new,
                   "/sessions": self.cmd_sessions,
                   "/rename": self.cmd_rename, "/history": self.cmd_history,
                   "/compact": self.cmd_compact, "/status": self.cmd_status,
                   "/check": self.cmd_check, "/diff": self.cmd_diff,
                   "/undo": self.cmd_undo, "/plan": self.cmd_plan,
                   "/permissions": self.cmd_permissions,
                   "/init": self.cmd_init, "/proof": self.cmd_proof,
                   "/ledger": self.cmd_ledger, "/model": self.cmd_model,
                   "/config": self.cmd_config, "/doctor": self.cmd_doctor,
                   "/cost": self.cmd_cost}.get(name)
        if handler is None:
            self.say(f"unknown command {name}. /help lists commands; "
                     "anything without a slash is a task.")
            return True
        handler(arg)
        return True

    def cmd_resume(self, arg):
        if arg:  # switch session by id/prefix/name
            found = self.store.load(arg)
            if not found:
                self.say(f"no session matching {arg!r}. /sessions lists them.")
                return
            self.switch_session(found)
            self.say(f"resumed session {found['id']} ({found.get('name')}), "
                     f"stage={found.get('stage')}, "
                     f"{len(found.get('history', []))} history item(s).")
            if found.get("stage") not in ("gate2_pending", "interrupted",
                                          "gate1_pending", "planned"):
                return
            arg = ""
        stage, task = self.session.get("stage"), self.session.get("task")
        if stage == "gate2_pending" and task:
            self._gate2(task, self.session.get("result") or {})
        elif task and stage in ("interrupted", "gate1_pending", "planned"):
            self.say(f"Resuming task: {task}")
            self.run_task(task)
        else:
            self.say("Nothing unfinished in this session. "
                     "/sessions lists other chats.")

    def _mention_context(self, task):
        blocks = []
        for mention in parse_mentions(task):
            path = (self.root / mention).resolve()
            try:
                path.relative_to(self.root.resolve())
            except ValueError:
                blocks.append(f"@{mention}: outside workspace, skipped")
                continue
            if path.is_file():
                body = path.read_text(errors="ignore")[:6000]
                blocks.append(f"## @{mention}\n{body}")
            else:
                blocks.append(f"@{mention}: not found")
        return "\n\n".join(blocks)

    def _contract_text(self, task, info):
        stack = ", ".join(x["name"] for x in info.get("languages", [])) \
            or "to be chosen at Gate 1"
        history = context_text(self.session)
        mentions = self._mention_context(task)
        return (f"# Task contract\nStatus: DRAFT — human approval "
                f"required (Gate 1)\n\n## Task\n{task}\n\n"
                f"## Workspace\n- Root: {info['root']}\n- Stack seen: {stack}\n"
                f"- Tests: {info['tests']['guessed_cmd'] or 'builder must add tests'}\n\n"
                + (f"## Session context\n{history}\n\n" if history else "")
                + (f"## Mentioned files\n{mentions}\n\n" if mentions else "")
                + "## Acceptance checklist (locked at Gate 1)\n"
                "- [ ] Task behaviour works, including boundary/empty/"
                "invalid inputs\n- [ ] Tests shipped and executed\n"
                "- [ ] Deterministic gates pass at the chosen tier\n"
                "- [ ] No secrets, no swallowed errors, no accidental "
                "O(n^2), authz/ownership checked where relevant\n"
                "- [ ] Proof bundle generated for Gate 2\n")

    def _build(self, task, contract):
        if self.builder_fn is not None:
            return self.builder_fn(task, contract, self)
        model, label, hint = self.model()
        if model is None:
            self.say(hint)
            if not self.ask_yes("Run this task in demo mode instead?",
                                default=False):
                return None
            self.demo, self._model = True, None
            model, label, _ = self.model()
        self.say(self.style.dim(f"building with {label} "
                                "(jailed shell loop, gates after)..."))
        from .hybrid import HybridConfig, HybridRunner
        runner = HybridRunner(self.root, model,
                              HybridConfig(tier=self.tier),
                              contracts={"task-contract.md": contract})
        result = runner.run(task)
        self.session["calls"] = self.calls + result.get("model_calls", 0)
        self.session["cost_usd"] = round(
            self.cost_usd + result.get("cost_usd", 0.0), 6)
        return result

    def _diff_summary(self, result):
        changed = result.get("changed_files") or []
        self.say(f"changed files ({len(changed)}): "
                 + (", ".join(changed[:12]) or "none"))
        try:
            r = subprocess.run(["git", "-C", str(self.root), "diff",
                                "--stat"], capture_output=True, text=True,
                               timeout=15)
            if r.returncode == 0 and r.stdout.strip():
                self.say(r.stdout.strip()[-800:])
        except (OSError, subprocess.TimeoutExpired) as exc:
            self.say(self.style.dim(f"(git diff unavailable: {exc})"))

    def _reject(self, gate, task):
        reason = self.ask("Reason for rejection (goes to ledger): ") \
            or f"rejected at {gate}"
        scaffold(self.root)
        ledger_mod.add(self.root / ".workflow" / "refusal-ledger.json",
                       f"{gate}-rejection", reason, reason, gate)
        self.persist(stage="rejected", task=task, reason=reason)
        self.add_history("assistant", f"{gate} rejected: {reason}")

    def _gate2(self, task, result):
        gates_info = result.get("gates") or {}
        self.say()
        self.say(self.style.bold("Gate 2: approve the proof?"))
        self.say(f"  stage: {result.get('stage')}  calls: "
                 f"{result.get('model_calls', self.calls)}  cost: "
                 f"${result.get('cost_usd', self.cost_usd):.4f}")
        self.say(f"  gates: blocking={gates_info.get('blocking')} "
                 f"tier={gates_info.get('tier', self.tier)}; tests: "
                 f"{json.dumps(result.get('tests') or {}, default=str)[:200]}")
        self._diff_summary(result)
        proof = (result.get("proof") or {}).get("md")
        if proof:
            self.say(f"  proof bundle: {proof}")
        if result.get("error"):
            self.say(self.style.red(f"  error: {result['error']}"))
        self.persist(stage="gate2_pending", task=task, result=result,
                     changed_files=result.get("changed_files") or [])
        # Gate 2 is never auto-approved, in any permission mode.
        if self.ask_yes(f"Approve as {self.approver}? (builder cannot "
                        "self-approve)"):
            self.persist(stage="done", task=task,
                         gate2_approved_by=self.approver)
            self.add_history("assistant", f"done: {task}")
            self.say(self.style.green(
                "Gate 2 approved. Done. /diff, /undo, /new, or describe "
                "the next task."))
        else:
            self._reject("gate2", task)
            self.say("Rejected and recorded in the refusal ledger. "
                     "Describe the fix as a new task.")

    def run_task(self, task):
        info = inspect_workspace(self.root, tier=self.tier, run_gates=False)
        scaffold(self.root)
        contract = self._contract_text(task, info)
        contract_path = self.root / ".workflow" / "task-contract.md"
        contract_path.write_text(contract)
        self.add_history("user", task)
        self.say()
        self.say(self.style.bold("Gate 1: approve this contract before code?"))
        for line in contract.splitlines()[3:12]:
            self.say("  " + line)
        self.say(self.style.dim(f"  full contract: {contract_path} "
                                "(edit it, then approve)"))
        self.persist(stage="gate1_pending", task=task)
        auto = self.session.get("permissions") == "auto"
        if auto:
            self.say(self.style.dim("permissions=auto: Gate 1 auto-approved "
                                    "(Gate 2 will still ask)."))
        elif not self.ask_yes(f"Approve as {self.approver}?"):
            self._reject("gate1", task)
            self.say("Rejected before any code was written. "
                     "Rephrase the task and try again.")
            return
        contract = contract_path.read_text()  # honour Gate 1 edits
        contract_path.write_text(contract.replace(
            "Status: DRAFT — human approval required (Gate 1)",
            f"Status: APPROVED by {self.approver} (Gate 1, inline)"))
        if self.session.get("plan_mode"):
            self.persist(stage="planned", task=task,
                         gate1_approved_by=self.approver)
            self.say("plan mode: contract approved and saved, no code "
                     "built. /plan to toggle off, then /resume to build.")
            return
        self.persist(stage="building", task=task,
                     gate1_approved_by=self.approver)
        count = self.store.checkpoint(self.session["id"])
        self.say(self.style.dim(f"checkpoint saved ({count} files); "
                                "/undo restores it."))
        try:
            result = self._build(task, contract)
        except KeyboardInterrupt:
            self.persist(stage="interrupted", task=task)
            self.say("\nInterrupted. State saved; /resume continues, or "
                     "dokime --continue later.")
            return
        except Exception as exc:  # clear error, session survives
            self.persist(stage="interrupted", task=task,
                         error=f"{type(exc).__name__}: {exc}")
            self.say(self.style.red(f"build failed: {exc}"))
            self.say("State saved. Fix the cause (/model, /doctor), "
                     "then /resume.")
            return
        if result is None:
            self.persist(stage="gate1_pending", task=task)
            self.say("No model, nothing built. /model shows setup; "
                     "/demo tries the flow free.")
            return
        self._gate2(task, result)

    def repl(self, first_task=None):
        if not self.startup():
            return 1
        if first_task:
            self.run_task(first_task)
        while True:
            try:
                line = self.input(f"{NAME} › " if self.style.enabled
                                  else f"{NAME}> ")
            except EOFError:
                self.persist()
                self.say()
                return 0
            except KeyboardInterrupt:
                self.persist()
                self.say("\nbye. Resume with dokime --continue.")
                return 0
            try:
                if not self.dispatch(line):
                    return 0
            except KeyboardInterrupt:
                self.persist(stage="interrupted")
                self.say("\ninterrupted; state saved. /resume or /exit.")
            except Exception as exc:  # one bad command must not kill the UI
                self.say(self.style.red(f"error: {type(exc).__name__}: {exc}"))


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog=NAME,
        description="dokime: inspect this workspace, then describe a task. "
                    "Contract -> Gate 1 -> build -> gates/tests -> proof "
                    "-> Gate 2. Sessions persist; --continue resumes.")
    ap.add_argument("target", nargs="?", default=".",
                    help="workspace directory (default: current). If it is "
                         "not an existing directory, it is a task here.")
    ap.add_argument("task", nargs="*", help="optional task, run immediately")
    ap.add_argument("--demo", action="store_true",
                    help="scripted model, full flow, no spend")
    ap.add_argument("--model", help="model name, e.g. claude-sonnet-4-5 "
                                    "(key from environment)")
    ap.add_argument("--tier", choices=sorted(gates.TIER_BLOCKS),
                    default="app")
    ap.add_argument("--continue", dest="continue_session",
                    action="store_true", help="resume the latest session")
    ap.add_argument("--resume", nargs="?", const="latest",
                    help="resume a session by id/name (latest if omitted)")
    ap.add_argument("--new", action="store_true", help="start a new session")
    ap.add_argument("--stream", action="store_true",
                    help="stream model output where the adapter supports it")
    args = ap.parse_args(argv)
    target, task = args.target, " ".join(args.task) or None
    if target != "." and not Path(target).exists() and task is None:
        target, task = ".", target  # `dokime "fix the bug"` like Claude Code
    session = DokimeSession(target, demo=args.demo, model_name=args.model,
                            tier=args.tier, resume=args.resume,
                            continue_session=args.continue_session,
                            new_session=args.new, stream=args.stream)
    return session.repl(first_task=task)


if __name__ == "__main__":
    sys.exit(main())
