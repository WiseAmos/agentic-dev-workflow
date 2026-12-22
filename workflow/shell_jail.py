"""Bubblewrap-jailed shell execution for the hybrid builder loop.

The model emits one bash command per step; it runs with only the task
workspace writable (bound at /work), system dirs read-only, no host
home, no network namespace route, a cleared environment, and the
harness state dir (.workflow: checkpoints/proof/trace) masked by a
tmpfs so the agent can neither read nor forge it. Hidden tests live
outside the workspace and are therefore unreadable.

Honest limits: bubblewrap namespaces, not a VM. If bwrap is missing we
fall back to the allowlisted Jail runner (no shell metacharacters, no
python -c) rather than running an unjailed shell. Commands are bounded
by a timeout with process-group kill and capped captured output.
"""
import os
import shlex
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path

from .tools import Jail, JailError

_META = set(";&|<>`$\n\\")
_PRELUDE = "ulimit -f 20480 2>/dev/null; ulimit -u 512 2>/dev/null; "


def bwrap_available():
    return shutil.which("bwrap") is not None


def build_bwrap_argv(root, command):
    """argv for one jailed bash command; pure, unit-tested."""
    root = str(Path(root).resolve())
    argv = ["bwrap", "--ro-bind", "/usr", "/usr",
            "--symlink", "usr/bin", "/bin"]
    for path in ("/lib", "/lib64", "/etc"):
        if Path(path).exists():
            argv += ["--ro-bind", path, path]
    argv += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
             "--bind", root, "/work", "--tmpfs", "/work/.workflow",
             "--chdir", "/work",
             # --unshare-user is required here for --unshare-net to set
             # up loopback; --unshare-pid breaks proc mounting in this
             # environment, host-side process-group kill covers it.
             "--unshare-user", "--unshare-net", "--unshare-ipc",
             "--unshare-uts", "--die-with-parent", "--clearenv",
             "--setenv", "PATH", "/usr/bin:/bin",
             "--setenv", "HOME", "/tmp",
             "--setenv", "LANG", "C.UTF-8",
             "--setenv", "TERM", "dumb",
             "--setenv", "PYTHONPATH", "/work",
             "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
             "--setenv", "PYTHONNOUSERSITE", "1",
             "/bin/bash", "-c", _PRELUDE + command]
    return argv


def _capped_reader(stream, cap, sink):
    """Read all output, keeping head+tail within cap bytes."""
    head_cap = cap // 2
    tail = bytearray()
    total = 0
    while True:
        chunk = stream.read1(65536) if hasattr(stream, "read1") \
            else stream.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if len(sink["head"]) < head_cap:
            sink["head"] += chunk[:head_cap - len(sink["head"])]
        tail += chunk
        if len(tail) > cap - head_cap:
            del tail[:len(tail) - (cap - head_cap)]
    sink["tail"] = bytes(tail)
    sink["total"] = total


def _assemble(sink, cap):
    head, tail, total = sink["head"], sink["tail"], sink["total"]
    if total <= cap:
        return head.decode("utf-8", "replace"), False
    text = (head.decode("utf-8", "replace")
            + f"\n...[output truncated: {total} bytes total]...\n"
            + tail.decode("utf-8", "replace"))
    return text, True


def _run_argv(argv, timeout, max_output):
    sink = {"head": b"", "tail": b"", "total": 0}
    proc = subprocess.Popen(
        argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, start_new_session=True,
        env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"})
    reader = threading.Thread(
        target=_capped_reader, args=(proc.stdout, max_output, sink),
        daemon=True)
    reader.start()
    timed_out = False
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            proc.kill()
        proc.wait()
    reader.join(timeout=5)
    proc.stdout.close()
    output, truncated = _assemble(sink, max_output)
    return {"exit_code": None if timed_out else proc.returncode,
            "output": output, "timed_out": timed_out,
            "truncated": truncated}


def _fallback(root, command, timeout, max_output):
    """No bwrap: allowlisted argv only, shell syntax rejected."""
    if any(c in command for c in _META):
        return {"exit_code": 126, "timed_out": False, "truncated": False,
                "output": "shell syntax rejected: bubblewrap unavailable, "
                          "only allowlisted single commands may run"}
    try:
        argv = shlex.split(command)
        result = Jail(root).run(argv, timeout=max(1, int(timeout)))
    except (JailError, ValueError) as exc:
        return {"exit_code": 126, "timed_out": False,
                "truncated": False, "output": f"jail rejected: {exc}"}
    output = (result["stdout_tail"] + result["stderr_tail"])
    return {"exit_code": result["exit_code"],
            "output": output[-max_output:],
            "timed_out": result["timed_out"],
            "truncated": len(output) > max_output}


def run_jailed(root, command, timeout=30, max_output=12000,
               _which=shutil.which):
    """Run one bash command jailed to root. Returns result dict."""
    if not isinstance(command, str) or not command.strip():
        return {"exit_code": 126, "output": "empty command",
                "timed_out": False, "truncated": False}
    if timeout <= 0 or timeout > 600:
        raise ValueError("timeout must be within (0, 600] seconds")
    Path(root).mkdir(parents=True, exist_ok=True)
    (Path(root) / ".workflow").mkdir(exist_ok=True)
    started = time.monotonic()
    if _which("bwrap"):
        result = _run_argv(build_bwrap_argv(root, command),
                           timeout, max_output)
        result["jail"] = "bubblewrap"
    else:
        result = _fallback(root, command, timeout, max_output)
        result["jail"] = "allowlist-fallback"
    result["duration_s"] = round(time.monotonic() - started, 3)
    return result
