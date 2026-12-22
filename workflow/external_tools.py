"""Host-side orchestration of installed deterministic tools (v3).

Detect-and-skip, never silent pass: ruff/mypy/semgrep/bandit/eslint/
tsc run only when installed (shutil.which) and applicable to the
workspace; every tool's outcome (ran/skipped/error/timeout) is
recorded. argv subprocess, no shell, per-tool timeout, capped
output. Findings normalise to the gate shape. No model calls, no
network: semgrep runs only with a local rules config, never
--config auto. On a host with none installed this phase is dormant
and says so in its stats.
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

_OUTPUT_CAP = 200_000
_SEMGREP_CONFIGS = (".semgrep.yml", ".semgrep.yaml", "semgrep.yml",
                    "semgrep.yaml")
_WHY = {
    "ruff": "Lint defects drift into bugs; fix at source.",
    "mypy": "Type errors are contract violations caught early.",
    "semgrep": "Pattern-matched defect/security rule fired.",
    "bandit": "Known-insecure Python pattern.",
    "eslint": "Lint defects drift into bugs; fix at source.",
    "tsc": "Type errors are contract violations caught early.",
}
_SEVERITY = {"error": "high", "warning": "medium", "warn": "medium",
             "info": "low", "note": "low", "high": "high",
             "medium": "medium", "low": "low", "critical": "critical"}


def _finding(tool, severity, file, line, message):
    return {"gate": f"ext:{tool}", "category": f"ext:{tool}",
            "severity": _SEVERITY.get(str(severity).lower(), "medium"),
            "file": str(file), "line": int(line or 1),
            "message": str(message)[:500], "why": _WHY[tool],
            "fix": f"Fix the {tool} finding; do not suppress it "
                   "without a recorded reason."}


def _rel(root, file):
    try:
        return str(Path(file).resolve().relative_to(
            Path(root).resolve()))
    except (ValueError, OSError):
        return str(file)


def _json(text):
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


def _parse_ruff(root, out):
    rows = _json(out)
    if not isinstance(rows, list):
        return _parse_lines("ruff", root, out)
    return [_finding("ruff", "medium", _rel(root, r.get("filename")),
                     (r.get("location") or {}).get("row"),
                     f"{r.get('code', '')} {r.get('message', '')}")
            for r in rows if isinstance(r, dict)]


def _parse_mypy(root, out):
    findings = []
    for line in out.splitlines():
        rec = _json(line)
        if isinstance(rec, dict) and rec.get("message"):
            findings.append(_finding(
                "mypy", rec.get("severity", "error"),
                _rel(root, rec.get("file")), rec.get("line"),
                rec["message"]))
    return findings or _parse_lines("mypy", root, out)


def _parse_semgrep(root, out):
    data = _json(out)
    rows = (data or {}).get("results") if isinstance(data, dict) \
        else None
    if not isinstance(rows, list):
        return _parse_lines("semgrep", root, out)
    findings = []
    for row in rows:
        extra = row.get("extra") or {}
        findings.append(_finding(
            "semgrep", extra.get("severity", "warning"),
            _rel(root, row.get("path")),
            (row.get("start") or {}).get("line"),
            f"{row.get('check_id', '')} {extra.get('message', '')}"))
    return findings


def _parse_bandit(root, out):
    data = _json(out)
    rows = (data or {}).get("results") if isinstance(data, dict) \
        else None
    if not isinstance(rows, list):
        return _parse_lines("bandit", root, out)
    return [_finding("bandit", r.get("issue_severity", "medium"),
                     _rel(root, r.get("filename")),
                     r.get("line_number"),
                     f"{r.get('test_id', '')} {r.get('issue_text', '')}")
            for r in rows if isinstance(r, dict)]


def _parse_eslint(root, out):
    rows = _json(out)
    if not isinstance(rows, list):
        return _parse_lines("eslint", root, out)
    findings = []
    for row in rows:
        for msg in row.get("messages") or []:
            sev = "error" if msg.get("severity") == 2 else "warning"
            findings.append(_finding(
                "eslint", sev, _rel(root, row.get("filePath")),
                msg.get("line"),
                f"{msg.get('ruleId', '')} {msg.get('message', '')}"))
    return findings


_TSC_RE = re.compile(r"^(.+?)\((\d+),\d+\): (error|warning) "
                     r"(TS\d+): (.*)$")
_LINE_RE = re.compile(r"^(.+?):(\d+)(?::\d+)?: (?:(error|warning|"
                      r"note): )?(.*)$")


def _parse_lines(tool, root, out):
    findings = []
    for line in out.splitlines():
        hit = _TSC_RE.match(line.strip()) or \
            _LINE_RE.match(line.strip())
        if hit:
            groups = hit.groups()
            findings.append(_finding(
                tool, groups[2] or "error", _rel(root, groups[0]),
                groups[1], " ".join(g for g in groups[3:] if g)))
    return findings


_PARSERS = {"ruff": _parse_ruff, "mypy": _parse_mypy,
            "semgrep": _parse_semgrep, "bandit": _parse_bandit,
            "eslint": _parse_eslint,
            "tsc": lambda root, out: _parse_lines("tsc", root, out)}
TOOLS = tuple(_PARSERS)


def _applicable(tool, root, has_py, has_js):
    """(argv_tail, skip_reason). Applicability before availability
    of rules: no local semgrep config / no tsconfig means skip."""
    if tool == "ruff":
        return (["check", "--output-format=json", "."],
                None if has_py else "no python files")
    if tool == "mypy":
        return (["--output=json", "--no-error-summary", "."],
                None if has_py else "no python files")
    if tool == "bandit":
        return (["-r", ".", "-f", "json", "-q",
                 "-x", "./tests,./.workflow"],
                None if has_py else "no python files")
    if tool == "semgrep":
        config = next((c for c in _SEMGREP_CONFIGS
                       if (root / c).exists()), None)
        if config is None:
            return None, "no local semgrep config (network rules " \
                         "are not fetched)"
        return ["--json", "--metrics=off", "--config", config, "."], \
            None
    if tool == "eslint":
        return ([".", "--format", "json"],
                None if has_js else "no js/ts files")
    if not (root / "tsconfig.json").exists():
        return None, "no tsconfig.json"
    return ["--noEmit", "--pretty", "false"], None


def _run_one(tool, root, timeout_s, which, runner):
    has_py = any(root.rglob("*.py"))
    has_js = any(root.rglob("*.js")) or any(root.rglob("*.ts"))
    argv_tail, skip = _applicable(tool, root, has_py, has_js)
    if skip:
        return [], {"status": "skipped", "detail": skip,
                    "findings": 0}
    binary = which(tool)
    if not binary:
        return [], {"status": "skipped",
                    "detail": "not installed on host", "findings": 0}
    try:
        proc = runner([binary] + argv_tail, cwd=str(root),
                      capture_output=True, text=True,
                      timeout=timeout_s)
    except subprocess.TimeoutExpired:
        return [], {"status": "timeout",
                    "detail": f"exceeded {timeout_s}s", "findings": 0}
    except OSError as exc:
        return [], {"status": "error",
                    "detail": "could not run tool "
                              f"({type(exc).__name__})",
                    "findings": 0}
    out = (proc.stdout or "")[:_OUTPUT_CAP]
    findings = _PARSERS[tool](root, out)
    return findings, {"status": "ran", "exit_code": proc.returncode,
                      "findings": len(findings)}


def run_external_tools(root, timeout_s=60, max_findings=50,
                       which=shutil.which, runner=subprocess.run):
    """Run every applicable installed tool; record every skip."""
    root = Path(root)
    findings, tools = [], {}
    for tool in TOOLS:
        found, status = _run_one(tool, root, timeout_s, which, runner)
        tools[tool] = status
        findings.extend(found)
    order = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    findings.sort(key=lambda f: (order[f["severity"]], f["gate"],
                                 f["file"], f["line"]))
    return {"findings": findings[:max_findings],
            "findings_total": len(findings), "tools": tools,
            "ran": sum(1 for t in tools.values()
                       if t["status"] == "ran"),
            "skipped": sum(1 for t in tools.values()
                           if t["status"] == "skipped")}
