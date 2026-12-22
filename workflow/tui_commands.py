"""Slash commands + builder dispatch for dokime. Mixin for DokimeSession."""
import json
import platform
import shutil
import subprocess
import sys

from . import gates, ledger as ledger_mod
from .inspect import format_inspection, inspect_workspace, scaffold
from .model_catalog import filter_models, list_models
from .providers import (DEFAULT_MODELS, PROVIDERS, claude_code_cli,
                        normalise_provider, provider_status,
                        save_config, validate_provider_model)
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
    "/orchestration [on|off]": "v3 challengers: blackboard+verifier+tools+mutation (default off)",
    "/permissions [ask|auto]": "auto approves Gate 1 only, never Gate 2",
    "/init": "scaffold .workflow/ contracts",
    "/proof": "show the latest proof bundle summary",
    "/ledger": "show the refusal ledger",
    "/connect [provider]": "connect a provider (claude-code, anthropic, openrouter, openai)",
    "/model [name|list [filter]|refresh]": "live models in provider",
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

    def cmd_orchestration(self, arg):
        if arg in ("on", "off"):
            self.session["orchestration"] = arg == "on"
            self.persist()
        state = "ON" if self.session.get("orchestration") else "OFF"
        self.say(f"orchestration {state}: builder stays sole writer; "
                 "verifier/external-tools/mutation challenge via "
                 "the blackboard, repair only on verified evidence. "
                 "Default off until held-out evidence earns it. "
                 "Usage: /orchestration on|off")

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

    def _save_choice(self):
        self.session["provider"] = self.provider
        self.session["model"] = self.model_name
        self.persist()
        try:
            save_config(self.environ, self.provider, self.model_name)
        except OSError as exc:
            self.say(self.style.dim(f"(config not saved: {exc})"))

    def cmd_connect(self, arg):
        status = provider_status(self.environ)
        if not arg or arg == "list":
            self.say("providers (/connect <provider>):")
            for name, label in PROVIDERS.items():
                mark = "*" if name == self.provider else " "
                state = "ready" if status[name] else "setup needed"
                self.say(f" {mark} {name:<12} {label} [{state}]")
            self.say("Then /model picks a model within the provider.")
            return
        provider = normalise_provider(arg)
        if provider not in PROVIDERS:
            self.say(f"unknown provider {arg!r}. Choose: "
                     + ", ".join(PROVIDERS))
            return
        if not status[provider]:
            hints = {
                "claude-code": (
                    "Claude Code CLI not found. Install it from "
                    "https://code.claude.com/docs, run `claude` once "
                    "and sign in with your Pro/Max account yourself "
                    "(dokime never sees that login), then "
                    "/connect claude-code again."),
                "anthropic": (
                    "No ANTHROPIC_API_KEY in the environment. Get a "
                    "key from console.anthropic.com, export "
                    "ANTHROPIC_API_KEY in your shell, restart dokime, "
                    "then /connect anthropic. Keys are never stored "
                    "or printed by dokime."),
                "openrouter": (
                    "No OPENROUTER_API_KEY in the environment. Export "
                    "it in your shell, restart dokime, then "
                    "/connect openrouter."),
                "openai": (
                    "No OPENAI_API_KEY or OPENAI_BASE_URL in the "
                    "environment. Export one (BASE_URL for local "
                    "servers, e.g. http://localhost:11434/v1), "
                    "restart dokime, then /connect openai."),
            }
            self.say(hints[provider])
            return
        self.provider = provider
        if validate_provider_model(provider, self.model_name):
            self.model_name = DEFAULT_MODELS[provider]
        self._model = None
        self._save_choice()
        _model, label, _hint = self.model()
        self.say(f"connected: {label}")
        models, source = list_models(provider, self.environ,
                                     root=self.root)
        shown, total = filter_models(models, "", limit=12)
        self.say(f"models here ({source}, {total}): "
                 + ", ".join(shown)
                 + (" ..." if total > len(shown) else "")
                 + "  (/model list [filter], /model <name>)")

    def cmd_model(self, arg):
        parts = arg.split(None, 1) if arg else []
        verb = parts[0].lower() if parts else ""
        if verb in ("list", "search", "refresh"):
            query = parts[1] if len(parts) > 1 else ""
            self._show_models(query, refresh=verb == "refresh")
            return
        if arg:
            if not self.provider:
                self.say("No provider connected yet. /connect first "
                         "(claude-code, anthropic, openrouter, "
                         "openai), then /model <name>.")
                return
            error = validate_provider_model(self.provider, arg)
            if error:
                self.say(error)
                return
            self.model_name = arg
            self._model = None
            self._save_choice()
        self._show_models("")

    def _show_models(self, query, refresh=False):
        _model, label, hint = self.model()
        self.say(f"provider: {self.provider or '(none; /connect)'}")
        self.say(f"model: {label}")
        if self.provider in PROVIDERS:
            models, source = list_models(
                self.provider, self.environ, root=self.root,
                refresh=refresh)
            shown, total = filter_models(models, query)
            self.say(f"models in {self.provider} ({source}, "
                     f"{total} shown of {len(models)}; "
                     "/model <name> to switch, "
                     "/model list <filter> to search):")
            for choice in shown:
                mark = "*" if choice == self.model_name else " "
                self.say(f" {mark} {choice}")
            if total > len(shown):
                self.say(f"  ... {total - len(shown)} more; "
                         "narrow with /model list <filter>")
            if self.provider == "claude-code":
                self.say("  any custom model string also works: "
                         "/model <full-id> passes to claude --model")
        else:
            self.say("Connect a provider first: /connect claude-code "
                     "(Pro/Max), /connect anthropic, "
                     "/connect openrouter, /connect openai.")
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
            "provider": self.provider or self.session.get("provider"),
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
            ("provider", f"{self.provider or '(none)'} "
             f"[{', '.join(f'{k}=' + ('ready' if v else 'setup') for k, v in provider_status(self.environ).items())}]"),
            ("model", label),
            ("claude code cli", (claude_code_cli(self.environ)
                                 or "not installed") +
             " (/connect claude-code = Pro/Max provider)"),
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

    def _build(self, task, contract):
        if self.builder_fn is not None:
            return self.builder_fn(task, contract, self)
        model, label, hint = self.model()
        if model is None:
            self.say(hint)
            if self.provider:
                return None  # guided setup above; /connect to switch
            if not self.ask_yes("Run this task in demo mode instead?",
                                default=False):
                return None
            self.demo, self._model = True, None
            model, label, _ = self.model()
        if getattr(model, "is_claude_code_builder", False):
            return self._build_claude_code(task, contract, label)
        self.say(self.style.dim(f"building with {label} "
                                "(jailed shell loop, gates after)..."))
        from .hybrid import HybridConfig, HybridRunner
        if self.session.get("orchestration"):
            from .orchestration import OrchestratedRunner
            runner = OrchestratedRunner(
                self.root, model,
                HybridConfig.orchestration(tier=self.tier),
                contracts={"task-contract.md": contract})
        else:
            runner = HybridRunner(
                self.root, model, HybridConfig(tier=self.tier),
                contracts={"task-contract.md": contract})
        result = runner.run(task)
        self.session["calls"] = self.calls + result.get("model_calls", 0)
        self.session["cost_usd"] = round(
            self.cost_usd + result.get("cost_usd", 0.0), 6)
        return result

    def _build_claude_code(self, task, contract, label):
        from .claude_code import ClaudeCodeBuilder, ClaudeCodeError
        self.say(self.style.dim(
            f"building with {label}: your claude binary builds, "
            "dokime gates/tests/proof after..."))
        try:
            timeout = float(self.environ.get(
                "DOKIME_CLAUDE_TIMEOUT_S", "900"))
        except ValueError:
            timeout = 900.0
        builder = ClaudeCodeBuilder(
            self.root, environ=self.environ, tier=self.tier,
            model=self.model_name or "sonnet",
            permissions=self.session.get("permissions", "ask"),
            timeout=timeout)
        try:
            result = builder.run(task, contract)
        except ClaudeCodeError as exc:  # missing binary: guided setup
            self.say(str(exc))
            return None
        self.session["calls"] = self.calls + result.get("model_calls", 0)
        self.session["cost_usd"] = round(
            self.cost_usd + result.get("cost_usd", 0.0), 6)
        if result.get("claude_code_session_id"):
            self.session["claude_code_session_id"] = \
                result["claude_code_session_id"]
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

    def cmd_cost(self, _arg):
        self.say(f"session {self.session['id']}: "
                 f"{self.session.get('calls', 0)} model call(s), "
                 f"${self.session.get('cost_usd', 0):.4f} known/estimated "
                 f"cost, stage={self.session.get('stage')}")
