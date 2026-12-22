"""Slash commands for dokime, Claude-Code style. Mixin for DokimeSession."""
import json
import platform
import shutil
import subprocess
import sys

from . import gates, ledger as ledger_mod
from .inspect import format_inspection, inspect_workspace, scaffold
from .providers import MODEL_CHOICES, claude_code_cli
from .sessions import compact_history

SLASH_COMMANDS = {
    "/help": "show commands",
    "/new [name]": "start a new chat session",
    "/sessions": "list saved sessions",
    "/resume [id]": "resume unfinished task, or switch to a session",
    "/rename <name>": "rename this session",
    "/history": "show this session's history",
    "/compact": "summarise older history (no model call)",
    "/status": "re-inspect this workspace",
    "/check [tier]": "run quality gates now",
    "/diff": "show current diff summary",
    "/undo": "restore the pre-build checkpoint",
    "/plan": "toggle plan mode (contract only, no build)",
    "/permissions [ask|auto]": "auto approves Gate 1 only, never Gate 2",
    "/init": "scaffold .workflow/ contracts",
    "/proof": "show the latest proof bundle summary",
    "/ledger": "show the refusal ledger",
    "/model [name]": "model setup, picker and status",
    "/config": "show / set tier, permissions, plan, stream",
    "/doctor": "environment health check",
    "/cost": "calls and cost this session",
    "/clear": "clear the screen",
    "/exit": "quit (also /quit, Ctrl-D)",
}


class CommandsMixin:
    def cmd_help(self, _arg):
        for name, desc in SLASH_COMMANDS.items():
            self.say(f"  {name:<24} {desc}")
        self.say("  /demo                   scripted model, full flow, no spend")
        self.say("Anything else is a task. Mention files with @path to "
                 "include them as context.")

    def cmd_new(self, arg):
        self.switch_session(self.store.create(arg or ""))
        self.say(f"new session {self.session['id']} "
                 f"({self.session['name']}). Describe a task.")

    def cmd_sessions(self, _arg):
        sessions = self.store.list()
        if not sessions:
            self.say("No saved sessions yet.")
            return
        for s in sessions[:15]:
            mark = "*" if s["id"] == self.session["id"] else " "
            self.say(f"{mark} {s['id']}  {s.get('name', '')}  "
                     f"stage={s.get('stage')} calls={s.get('calls', 0)} "
                     f"${s.get('cost_usd', 0):.4f}  "
                     f"{str(s.get('task') or '')[:50]}")
        self.say("Switch with /resume <id-or-name>, or dokime --resume <id>.")

    def cmd_rename(self, arg):
        if not arg:
            self.say("usage: /rename <name>")
            return
        self.session["name"] = arg
        self.persist()
        self.say(f"session renamed to {arg!r} ({self.session['id']})")

    def cmd_history(self, _arg):
        if self.session.get("summary"):
            self.say(self.session["summary"])
        for item in self.session.get("history", []):
            self.say(f"  {item.get('role')}: {str(item.get('text', ''))[:160]}")
        if not self.session.get("history"):
            self.say("No history yet in this session.")

    def cmd_compact(self, _arg):
        summary = compact_history(self.session)
        self.persist()
        self.say("compacted. Summary carried into future tasks:")
        self.say(summary or "(history already short)")

    def cmd_status(self, _arg):
        for line in format_inspection(
                inspect_workspace(self.root, tier=self.tier)):
            self.say(line)
        self.say(f"  session: {self.session['id']} "
                 f"({self.session.get('name')}) stage="
                 f"{self.session.get('stage')} plan="
                 f"{self.session.get('plan_mode')} permissions="
                 f"{self.session.get('permissions')}")
        self.cmd_cost(_arg)

    def cmd_check(self, arg):
        tier = arg if arg in gates.TIER_BLOCKS else self.tier
        result = gates.check(self.root, tier=tier)
        for f in result["findings"][:20]:
            self.say(f"[{f['severity'].upper()}] {f['gate']} "
                     f"{f['file']}:{f['line']} {f['message']}")
        verdict = "PASS" if result["passed"] else "BLOCKED"
        paint = self.style.green if result["passed"] else self.style.red
        self.say(paint(f"{result['files_scanned']} files, "
                       f"{len(result['findings'])} findings, "
                       f"{result['blocking']} blocking at tier={tier} "
                       f"-> {verdict}"))
        self.say(self.style.dim(result["note"]))

    def cmd_diff(self, _arg):
        try:
            r = subprocess.run(["git", "-C", str(self.root), "diff",
                                "--stat"], capture_output=True, text=True,
                               timeout=15)
            status = subprocess.run(
                ["git", "-C", str(self.root), "status", "--short"],
                capture_output=True, text=True, timeout=15)
            if r.returncode == 0 and (r.stdout.strip() or status.stdout.strip()):
                self.say(status.stdout.strip()[:1200])
                self.say(r.stdout.strip()[-1200:])
                return
        except (OSError, subprocess.TimeoutExpired) as exc:
            self.say(self.style.dim(f"(git diff unavailable: {exc})"))
        changed = self.session.get("changed_files") or []
        self.say("changed files this session: "
                 + (", ".join(changed) or "none recorded"))

    def cmd_undo(self, _arg):
        if not self.store.has_checkpoint(self.session["id"]):
            self.say("No checkpoint for this session yet. One is taken "
                     "automatically before every build.")
            return
        if self.ask_yes("Restore pre-build checkpoint? Files added "
                        "since the build are removed.", default=False):
            result = self.store.restore_checkpoint(self.session["id"])
            self.session["stage"] = "undone"
            self.persist()
            self.say(f"restored {result['restored']} file(s), removed "
                     f"{result['removed']} added file(s).")

    def cmd_plan(self, _arg):
        self.session["plan_mode"] = not self.session.get("plan_mode")
        self.persist()
        self.say("plan mode " + ("ON: tasks stop after the Gate 1 contract, "
                                 "no code is built."
                                 if self.session["plan_mode"] else "OFF."))

    def cmd_permissions(self, arg):
        if arg in ("ask", "auto"):
            self.session["permissions"] = arg
            self.persist()
        self.say(f"permissions: {self.session.get('permissions', 'ask')} "
                 "(auto approves Gate 1 and scaffolding only; Gate 2 "
                 "ship approval always asks)")

    def cmd_init(self, _arg):
        written = scaffold(self.root)
        self.say(f".workflow/ ready ({len(written)} new file(s); existing "
                 "contracts untouched).")

    def cmd_proof(self, _arg):
        path = self.root / ".workflow" / "proof" / "proof-bundle.md"
        if not path.exists():
            self.say("No proof bundle yet. Run a task first; proof is "
                     "generated before Gate 2.")
            return
        self.say("\n".join(path.read_text(errors="ignore").splitlines()[:30]))
        self.say(self.style.dim(f"full bundle: {path}"))

    def cmd_ledger(self, _arg):
        path = self.root / ".workflow" / "refusal-ledger.json"
        entries = ledger_mod.load(path) if path.exists() else []
        if not entries:
            self.say("Refusal ledger is empty. Gate rejections land here; "
                     "repeats become deterministic gates.")
            return
        for e in entries[-10:]:
            self.say(f"  [{e.get('category')}] {e.get('rejected')} "
                     f"(why: {e.get('why')})")
        promote = ledger_mod.summary(entries)["promote_to_gate"]
        if promote:
            self.say("Promote to deterministic gate: " + ", ".join(promote))

    def cmd_model(self, arg):
        if arg and arg != "list":
            self.model_name = arg
            self._model = None
        _model, label, hint = self.model()
        self.say(f"model: {label}")
        for var in ("ANTHROPIC_API_KEY", "OPENROUTER_API_KEY",
                    "OPENAI_API_KEY"):
            self.say(f"  {var}: "
                     f"{'set (not shown)' if self.environ.get(var) else 'not set'}")
        cli = claude_code_cli()
        if cli:
            self.say(f"  Claude Code CLI detected at {cli}. You can use "
                     "it alongside dokime; dokime does not read its "
                     "stored credentials. For dokime itself, set "
                     "ANTHROPIC_API_KEY (API key, not subscription).")
        self.say("picker (/model <name>):")
        for choice in MODEL_CHOICES:
            self.say(f"  {choice}")
        if hint:
            self.say(hint)

    def cmd_config(self, arg):
        parts = arg.split()
        if len(parts) == 2:
            key, value = parts
            if key == "tier" and value in gates.TIER_BLOCKS:
                self.tier = value
            elif key == "permissions" and value in ("ask", "auto"):
                self.session["permissions"] = value
            elif key == "plan" and value in ("on", "off"):
                self.session["plan_mode"] = value == "on"
            elif key == "stream" and value in ("on", "off"):
                self.stream = value == "on"
                self._model = None
            else:
                self.say("usage: /config tier|permissions|plan|stream <value>")
                return
            self.persist()
        self.say(json.dumps({
            "tier": self.tier, "model": self.model_name or "(env/default)",
            "permissions": self.session.get("permissions", "ask"),
            "plan_mode": bool(self.session.get("plan_mode")),
            "stream": self.stream, "demo": self.demo,
            "session": self.session["id"]}, indent=2))

    def cmd_doctor(self, _arg):
        _model, label, _hint = self.model()
        checks = [
            ("python", f"{platform.python_version()} ({sys.executable})"),
            ("workspace", f"{self.root} exists={self.root.exists()}"),
            ("git", shutil.which("git") or "not found (diff uses file lists)"),
            ("bubblewrap jail", shutil.which("bwrap")
             or "not found (hybrid builder needs it)"),
            ("model", label),
            ("claude code cli", claude_code_cli() or "not installed (optional)"),
            ("sessions", f"{len(self.store.list())} saved in "
                         f"{self.store.dir}"),
        ]
        for name, value in checks:
            self.say(f"  {name:<16} {value}")
        info = inspect_workspace(self.root, tier=self.tier)
        gates_info = info.get("gates") or {}
        if gates_info and "error" not in gates_info:
            self.say(f"  {'gates':<16} "
                     f"{'PASS' if gates_info['passed'] else 'BLOCKED'} "
                     f"({gates_info['blocking']} blocking, tier={self.tier})")

    def cmd_cost(self, _arg):
        self.say(f"session {self.session['id']}: "
                 f"{self.session.get('calls', 0)} model call(s), "
                 f"${self.session.get('cost_usd', 0):.4f} known/estimated "
                 f"cost, stage={self.session.get('stage')}")
