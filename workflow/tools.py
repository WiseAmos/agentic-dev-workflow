"""Filesystem jail + allowlisted command runner for the harness.

Honest limits: this is a *path/command allowlist*, not a sandbox. A Python
script inside the jail, once run, has the user's OS privileges; the jail
stops accidental/hostile path escapes and destructive shell commands by the
builder, it does not isolate code execution. Commands get a minimal
environment (PATH/LANG + fixed safe vars) so secrets in the parent
environment are not passed through. Symlink checks are resolve-then-check;
a local attacker racing symlink swaps (TOCTOU) is out of scope.
"""
import hashlib
import os
import shutil
import subprocess
from pathlib import Path, PurePosixPath

SKIP_DIRS = {".git", "__pycache__", "node_modules", ".workflow", ".venv"}
GIT_SUBCOMMANDS = {"diff", "status", "log", "show"}
PY_MODULES = {"unittest", "pytest", "compileall", "py_compile"}
PY_FLAGS = {"-B", "-u", "-s", "-E", "-O", "-OO", "-q", "-v"}
GIT_BLOCKED = ("--output", "--ext-diff", "--textconv", "--git-dir",
               "--work-tree", "--config")
_TAIL = 4000


class JailError(Exception):
    """Path escape, locked write, or disallowed command."""


def _check_rel(rel):
    text = str(rel)
    if not text or "\x00" in text:
        raise JailError(f"invalid path: {rel!r}")
    if Path(text).is_absolute() or PurePosixPath(text).is_absolute():
        raise JailError(f"absolute path not allowed in jail: {text}")
    if len(text) >= 2 and text[1] == ":":
        raise JailError(f"absolute path not allowed in jail: {text}")
    parts = text.replace("\\", "/").split("/")
    if ".." in parts:
        raise JailError(f"parent traversal not allowed in jail: {text}")
    return "/".join(p for p in parts if p not in ("", "."))


class Jail:
    """Confines file access to ``root``; locked prefixes are read-only."""

    def __init__(self, root, locked_prefixes=()):
        root = Path(root)
        if root.exists() and not root.is_dir():
            raise JailError(f"jail root is not a directory: {root}")
        root.mkdir(parents=True, exist_ok=True)
        self.root = root.resolve()
        self.locked_prefixes = tuple(
            _check_rel(p) for p in locked_prefixes if _check_rel(p))

    def resolve(self, rel):
        clean = _check_rel(rel)
        candidate = (self.root / clean).resolve() if clean else self.root
        if candidate != self.root and self.root not in candidate.parents:
            raise JailError(f"path escapes jail (symlink?): {rel}")
        return candidate

    def _rel_posix(self, path):
        return path.relative_to(self.root).as_posix()

    def _check_locked(self, path):
        rel = self._rel_posix(path)
        for prefix in self.locked_prefixes:
            if rel == prefix or rel.startswith(prefix + "/"):
                raise JailError(f"write to locked prefix denied: {rel}")

    def read(self, rel):
        path = self.resolve(rel)
        if not path.is_file():
            raise JailError(f"not a file in jail: {rel}")
        try:
            return path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise JailError(f"cannot read {rel}: {exc}") from exc

    def write(self, rel, content):
        path = self.resolve(rel)
        if path == self.root:
            raise JailError("cannot write to jail root itself")
        self._check_locked(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path = self.resolve(rel)  # re-check after mkdir (symlink race guard)
        self._check_locked(path)
        try:
            path.write_text(content, encoding="utf-8")
        except OSError as exc:
            raise JailError(f"cannot write {rel}: {exc}") from exc
        return path

    def exists(self, rel):
        return self.resolve(rel).exists()

    def list_files(self, max_files=500):
        found = []
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = [d for d in dirnames
                           if d not in SKIP_DIRS
                           and not (Path(dirpath) / d).is_symlink()]
            for name in filenames:
                rel = self._safe_rel(Path(dirpath) / name)
                if rel is not None:
                    found.append(rel)
        found.sort()  # one O(n log n) sort, not one per directory
        return found[:max_files]

    def _safe_rel(self, path):
        resolved = path.resolve()
        if self.root not in resolved.parents:
            return None
        return self._rel_posix(path)

    def snapshot(self, max_files=5000):
        snap = {}
        for rel in self.list_files(max_files=max_files):
            try:
                data = (self.root / rel).read_bytes()
            except OSError:
                continue
            snap[rel] = hashlib.sha1(data).hexdigest()
        return snap

    def changed_files(self, before):
        now = self.snapshot()
        changed = [rel for rel, digest in now.items()
                   if before.get(rel) != digest]
        changed += [rel for rel in before if rel not in now]
        return sorted(changed)

    def count_lines(self, rel):
        data = self.resolve(rel).read_bytes()
        if not data:
            return 0
        return data.count(b"\n") + (0 if data.endswith(b"\n") else 1)

    def diff_lines(self, before):
        """Approx changed lines: current lines of added/modified files.

        Deletions count 0 (a sha1 snapshot cannot recover their length),
        so this is a floor, not an exact diffstat.
        """
        now = self.snapshot()
        total = 0
        for rel, digest in now.items():
            if before.get(rel) != digest:
                total += self.count_lines(rel)
        return total

    def run(self, argv, timeout=60):
        args = _validate_argv(argv, timeout)
        _validate_command(self, args)
        exe = shutil.which(args[0])
        if exe is None:
            return _result(127, "", f"executable not found: {args[0]}", False)
        try:
            proc = subprocess.run(
                [exe] + args[1:], cwd=self.root, env=self._env(),
                capture_output=True, text=True, timeout=timeout,
                stdin=subprocess.DEVNULL, check=False)
        except subprocess.TimeoutExpired as exc:
            return _result(None, _as_text(exc.stdout), _as_text(exc.stderr),
                           True)
        return _result(proc.returncode, proc.stdout, proc.stderr, False)

    def _env(self):
        return {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "LANG": os.environ.get("LANG", "C.UTF-8"),
            "PYTHONPATH": str(self.root),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_SYSTEM": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0",
        }


def _result(exit_code, stdout, stderr, timed_out):
    return {"exit_code": exit_code,
            "stdout_tail": (stdout or "")[-_TAIL:],
            "stderr_tail": (stderr or "")[-_TAIL:],
            "timed_out": timed_out}


def _as_text(value):
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value or ""


def _validate_argv(argv, timeout):
    if isinstance(argv, (str, bytes)) or not isinstance(argv, (list, tuple)):
        raise JailError("argv must be a list of strings, not a shell string")
    if not argv or not all(isinstance(a, str) and a for a in argv):
        raise JailError("argv must be non-empty strings")
    if timeout <= 0 or timeout > 600:
        raise JailError("timeout must be within (0, 600] seconds")
    return list(argv)


def _validate_command(jail, args):
    prog = Path(args[0]).name
    if prog in ("python3", "python"):
        _validate_python(jail, args[1:])
    elif prog == "pytest":
        _validate_pytest(jail, args[1:])
    elif prog == "git":
        _validate_git(args[1:])
    else:
        raise JailError(f"command not allowlisted: {args[0]}")


def _validate_python(jail, args):
    if args in (["--version"], ["-V"]):
        return
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "-m":
            _validate_module(jail, args, index)
            return
        if arg in PY_FLAGS:
            index += 1
            continue
        if arg.startswith("-"):
            raise JailError(f"python flag not allowlisted: {arg} "
                            "(-c/-i blocked: write a file instead)")
        jail.resolve(arg)  # script path must stay inside the jail
        return
    raise JailError("python needs a script inside the jail or -m module")


def _validate_module(jail, args, index):
    if index + 1 >= len(args) or args[index + 1] not in PY_MODULES:
        raise JailError(f"python -m module not allowlisted: {args[index + 1:]}")
    module, rest = args[index + 1], args[index + 2:]
    if module == "pytest":
        _validate_pytest(jail, rest)
    elif module in ("compileall", "py_compile"):
        for arg in rest:
            if not arg.startswith("-"):
                jail.resolve(arg)


def _validate_pytest(jail, args):
    for arg in args:
        if arg == "-p" or arg.startswith("-p"):
            raise JailError("pytest -p (plugin load) not allowlisted")
        if "/" in arg and not arg.startswith("-"):
            jail.resolve(arg.split("::")[0])


def _validate_git(args):
    if not args or args[0] not in GIT_SUBCOMMANDS:
        raise JailError(f"git subcommand not allowlisted: {args[:1]} "
                        f"(allowed: {sorted(GIT_SUBCOMMANDS)})")
    for arg in args[1:]:
        if any(arg == b or arg.startswith(b + "=") for b in GIT_BLOCKED):
            raise JailError(f"git flag not allowlisted: {arg}")
