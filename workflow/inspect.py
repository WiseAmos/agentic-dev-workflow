"""Workspace auto-inspection for the dokime terminal UI.

Read-only: typing ``dokime`` in a directory should immediately show what
is there (stack, git, tests, contracts, gate summary) without writing
anything. Scaffolding only happens on an explicit yes / first task.
"""
import json
import subprocess
from collections import Counter
from pathlib import Path

from . import gates
from .templates import CONTRACTS, PROMPTS

SKIP_DIRS = {".git", ".workflow", "__pycache__", "node_modules", ".venv",
             "venv", ".tox", "dist", "build", ".next", "target"}
MAX_FILES = 5000

LANGUAGES = {
    ".py": "Python", ".js": "JavaScript", ".ts": "TypeScript",
    ".tsx": "TypeScript/React", ".jsx": "JavaScript/React",
    ".go": "Go", ".rs": "Rust", ".java": "Java", ".rb": "Ruby",
    ".php": "PHP", ".c": "C", ".h": "C", ".cpp": "C++", ".cs": "C#",
    ".swift": "Swift", ".kt": "Kotlin", ".sh": "Shell", ".sql": "SQL",
    ".html": "HTML", ".css": "CSS",
}

STACK_MARKERS = {
    "pyproject.toml": "Python (pyproject)", "setup.py": "Python (setup.py)",
    "requirements.txt": "Python (requirements.txt)",
    "package.json": "Node.js", "Cargo.toml": "Rust (Cargo)",
    "go.mod": "Go modules", "pom.xml": "Java (Maven)",
    "build.gradle": "Java (Gradle)", "Gemfile": "Ruby (Bundler)",
    "composer.json": "PHP (Composer)", "Dockerfile": "Docker",
    "docker-compose.yml": "Docker Compose",
    "docker-compose.yaml": "Docker Compose",
}


def _walk(root):
    files = []
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if SKIP_DIRS & set(rel.parts):
            continue
        if path.is_file():
            files.append(rel)
            if len(files) >= MAX_FILES:
                break
    return files


def _git(root, *argv):
    try:
        r = subprocess.run(["git", "-C", str(root), *argv],
                           capture_output=True, text=True, timeout=15)
        return r.stdout.strip() if r.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def _git_info(root):
    if not (root / ".git").exists() and _git(root, "rev-parse",
                                             "--git-dir") is None:
        return None
    branch = _git(root, "rev-parse", "--abbrev-ref", "HEAD")
    status = _git(root, "status", "--porcelain") or ""
    dirty = [line for line in status.splitlines() if line.strip()]
    return {"branch": branch or "(detached/unknown)",
            "dirty_files": len(dirty),
            "dirty_sample": dirty[:8]}


def _test_info(root, files):
    names = [f.as_posix() for f in files]
    test_files = [n for n in names
                  if "/test" in f"/{n}" or n.startswith("tests/")
                  or "_test." in n or ".test." in n or ".spec." in n]
    cmd = None
    if any(n.startswith("tests/") and n.endswith(".py") for n in names):
        cmd = "python3 -m unittest discover -s tests"
    elif (root / "package.json").exists():
        try:
            pkg = json.loads((root / "package.json").read_text())
            if (pkg.get("scripts") or {}).get("test"):
                cmd = "npm test"
        except (OSError, ValueError):
            cmd = None  # unreadable package.json: no guessed test command
    elif (root / "Cargo.toml").exists():
        cmd = "cargo test"
    elif (root / "go.mod").exists():
        cmd = "go test ./..."
    return {"test_files": len(test_files), "sample": test_files[:5],
            "guessed_cmd": cmd}


def _contracts_info(root):
    wf = root / ".workflow"
    if not wf.is_dir():
        return {"present": False, "files": [], "approved": [],
                "run_stage": None, "session_stage": None}
    files = sorted(p.name for p in wf.glob("*.md"))
    approved = []
    for name in files:
        try:
            if "Status: APPROVED" in (wf / name).read_text(errors="ignore"):
                approved.append(name)
        except OSError:
            continue
    run_stage = session_stage = None
    for fname, attr in (("run-state.json", "run"),
                        ("dokime-session.json", "session")):
        path = wf / fname
        if path.exists():
            try:
                stage = json.loads(path.read_text()).get("stage")
            except (OSError, ValueError):
                stage = "(unreadable)"
            if attr == "run":
                run_stage = stage
            else:
                session_stage = stage
    return {"present": True, "files": files, "approved": approved,
            "run_stage": run_stage, "session_stage": session_stage}


def inspect_workspace(target=".", tier="app", run_gates=True):
    """Return a JSON-able summary dict. Never writes to the workspace."""
    root = Path(target).expanduser()
    if not root.exists():
        return {"root": str(root), "exists": False, "empty": True}
    root = root.resolve()
    files = _walk(root)
    langs = Counter(LANGUAGES[f.suffix.lower()] for f in files
                    if f.suffix.lower() in LANGUAGES)
    stack = [label for marker, label in STACK_MARKERS.items()
             if (root / marker).exists()]
    info = {
        "root": str(root), "exists": True, "empty": not files,
        "file_count": len(files),
        "truncated": len(files) >= MAX_FILES,
        "languages": [{"name": n, "files": c}
                      for n, c in langs.most_common(5)],
        "stack": stack,
        "git": _git_info(root),
        "tests": _test_info(root, files),
        "contracts": _contracts_info(root),
        "gates": None,
    }
    if run_gates and files:
        try:
            result = gates.check(root, tier=tier)
            info["gates"] = {
                "tier": tier, "passed": result["passed"],
                "blocking": result["blocking"],
                "findings": len(result["findings"]),
                "files_scanned": result["files_scanned"],
                "top": result["findings"][:5],
            }
        except Exception as exc:  # inspection must never crash startup
            info["gates"] = {"tier": tier, "error": str(exc)}
    return info


def format_inspection(info):
    """Human summary lines shown on startup / /status."""
    if not info.get("exists"):
        return [f"{info['root']} does not exist yet."]
    if info["empty"]:
        return [f"{info['root']} is empty. Nothing to inspect yet."]
    lines = [f"{info['root']}  ({info['file_count']} files"
             + (", truncated scan" if info.get("truncated") else "") + ")"]
    if info["languages"]:
        lines.append("  stack: " + ", ".join(
            f"{lang['name']} ({lang['files']})"
            for lang in info["languages"])
            + (f"  |  {', '.join(info['stack'])}" if info["stack"] else ""))
    elif info["stack"]:
        lines.append("  stack: " + ", ".join(info["stack"]))
    git = info["git"]
    if git:
        lines.append(f"  git: branch {git['branch']}, "
                     f"{git['dirty_files']} changed/untracked file(s)")
    else:
        lines.append("  git: not a git repo (diff summary will use "
                     "changed-file lists)")
    tests = info["tests"]
    lines.append(f"  tests: {tests['test_files']} test file(s)"
                 + (f", run with: {tests['guessed_cmd']}"
                    if tests["guessed_cmd"] else ", no test command guessed"))
    contracts = info["contracts"]
    if contracts["present"]:
        lines.append(f"  contracts: {len(contracts['files'])} in "
                     f".workflow/, {len(contracts['approved'])} approved"
                     + (f", run stage: {contracts['run_stage']}"
                        if contracts["run_stage"] else "")
                     + (f", dokime session: {contracts['session_stage']}"
                        if contracts["session_stage"] else ""))
    else:
        lines.append("  contracts: none yet (.workflow/ is created on "
                     "your first task, or with /init)")
    gates_info = info.get("gates")
    if gates_info and "error" not in gates_info:
        verdict = "PASS" if gates_info["passed"] else "BLOCKED"
        lines.append(f"  gates ({gates_info['tier']}): {verdict}, "
                     f"{gates_info['blocking']} blocking / "
                     f"{gates_info['findings']} findings "
                     f"({gates_info['files_scanned']} files scanned)")
        for finding in gates_info["top"]:
            if finding["severity"] in ("critical", "high"):
                lines.append(f"    [{finding['severity']}] "
                             f"{finding['gate']} {finding['file']}:"
                             f"{finding['line']} {finding['message']}")
    return lines


def scaffold(root):
    """Create .workflow/ contracts (never overwrites). Returns written."""
    wf = Path(root) / ".workflow"
    (wf / "prompts").mkdir(parents=True, exist_ok=True)
    files = dict(CONTRACTS)
    files.update({f"prompts/{k}.md": v for k, v in PROMPTS.items()})
    files["refusal-ledger.json"] = "[]\n"
    written = []
    for name, content in files.items():
        path = wf / name
        if not path.exists():
            path.write_text(content)
            written.append(name)
    return written


