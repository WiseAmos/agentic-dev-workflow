"""Hybrid-v2 quality levers: edge probes + tournament selection.

Cost discipline (quality priority, expenses reasonable):
- Probes cost exactly ONE adversary model call per task. The adversary
  sees the brief/contracts and the starter API surface only, never the
  implementation, so probes test the contract, not the code's habits.
- Wrong-spec guard is deterministic, not model-graded: a probe may
  force repair only if it cites a verbatim clause from the brief or
  contracts. Uncited, misquoted, unsafe or assert-free probes are
  advisory (Gate 2 list) and never trigger repair or get shipped.
- Tournament escalation is failure-only: it runs only when there is a
  measurable deficit (blocking findings, unexecuted tests, or cited
  probe failures) that a winner-selection signal can actually judge.
  A clean first pass never pays for a tournament.
- Winner selection is deterministic (tests, cited-probe passes,
  findings, calls); no model grades its own or a rival's work.

Nothing here calls a model; orchestration lives in hybrid_v2.py.
"""
import ast
import json
import re

CATEGORIES = {"boundary", "empty", "duplicate", "authz", "pagination",
              "overflow", "idempotency", "error-shape", "ordering",
              "other"}
MIN_CLAUSE_CHARS = 12
MAX_PER_CATEGORY = 3
# Probes run jailed, but shipped probes become permanent tests, so
# anything unsafe or gate-tripping is advisory-only and never runs.
_BANNED = [
    (re.compile(r"\bprint\s*\("), "print"),
    (re.compile(r"\b(eval|exec|compile|__import__|open|input)\s*\("),
     "unsafe-call"),
    (re.compile(r"\b(subprocess|socket|urllib|requests|os\.|sys\.|"
                r"shutil|pathlib|sleep\s*\(|breakpoint)"), "unsafe-ref"),
    (re.compile(r"except[^:\n]*:\s*\n\s*pass\b"), "swallowed-error"),
]
_STDLIB_OK = {"unittest", "math", "decimal", "datetime", "collections",
              "itertools", "json", "re", "string", "fractions"}
STDLIB_OK = _STDLIB_OK  # public alias for verifier repro checks
_FENCE_RE = re.compile(r"```(?:python|py)?[ \t]*\n(.*?)```", re.S)
_CLAUSE_RE = re.compile(r"#\s*CLAUSE:\s*(.+?)\s*$")
_CATEGORY_RE = re.compile(r"#\s*CATEGORY:\s*([a-z-]+)\s*$")


def _normalise(text):
    return re.sub(r"\s+", " ", str(text).lower()).strip(" \"'`")


def _clause_cited(clause, source_norm):
    norm = _normalise(clause)
    return len(norm) >= MIN_CLAUSE_CHARS and norm in source_norm


def clause_cited(clause, brief, contracts=None):
    """Public clause check for the verifier: normalised verbatim
    quote of >= MIN_CLAUSE_CHARS from brief/contracts."""
    source = _normalise(
        brief + "\n" + "\n".join((contracts or {}).values()))
    return bool(clause) and _clause_cited(clause, source)


def _imports_of(node):
    names = []
    for sub in ast.walk(node):
        if isinstance(sub, ast.Import):
            names += [a.name.split(".")[0] for a in sub.names]
        elif isinstance(sub, ast.ImportFrom) and sub.module:
            names.append(sub.module.split(".")[0])
    return names


def _has_assert(node):
    for sub in ast.walk(node):
        if isinstance(sub, ast.Assert):
            return True
        if isinstance(sub, ast.Call) and isinstance(
                sub.func, ast.Attribute) and \
                sub.func.attr.startswith("assert"):
            return True
        if isinstance(sub, ast.With) and any(
                "raises" in ast.dump(item.context_expr)
                for item in sub.items):
            return True
    return False


def parse_probes(text, brief, contracts=None, workspace_modules=(),
                 max_probes=10):
    """Adversary reply -> probe records with deterministic verdicts.

    Each record: name, clause, category, code, cited (bool),
    advisory_reason (None when the probe may force repair / ship).
    A reply with no python fence or a syntax error yields one
    advisory record describing the failure, never an exception.
    """
    match = _FENCE_RE.search(text or "")
    if not match:
        return [_advisory("unparseable", "no python fence in reply")]
    code = match.group(1)
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return [_advisory("unparseable", f"syntax error: {exc}")]
    lines = code.splitlines()
    source_norm = _normalise(
        brief + "\n" + "\n".join((contracts or {}).values()))
    allowed = _STDLIB_OK | set(workspace_modules)
    header_imports = [n for node in tree.body
                      if isinstance(node, (ast.Import, ast.ImportFrom))
                      for n in _imports_of(node)]
    probes = _classify(tree, code, lines, source_norm, allowed,
                       max_probes)
    if not probes:
        return [_advisory("unparseable", "no test_ functions in reply")]
    for probe in probes:
        probe["header_imports"] = header_imports
    return probes


def _classify(tree, code, lines, source_norm, allowed, max_probes):
    probes, seen, per_category, cited_count = [], set(), {}, 0
    for node in tree.body:
        if not (isinstance(node, ast.FunctionDef)
                and node.name.startswith("test_")):
            continue
        clause, category = _annotations(lines, node.lineno)
        segment = ast.get_source_segment(code, node) or ""
        reason = _filter_reason(node, segment, clause, source_norm,
                                allowed, seen)
        if reason is None and cited_count >= max_probes:
            reason = "over-cap"
        if reason is None:
            per_category[category] = per_category.get(category, 0) + 1
            if per_category[category] > MAX_PER_CATEGORY:
                reason = "category-cap"
            else:
                cited_count += 1
        seen.add(node.name)
        probes.append({
            "name": node.name, "clause": clause, "category": category,
            "code": segment,
            "cited": bool(clause) and _clause_cited(clause, source_norm),
            "advisory_reason": reason})
    return probes


def _advisory(name, reason):
    return {"name": name, "clause": None, "category": "other",
            "code": "", "cited": False, "advisory_reason": reason,
            "header_imports": []}


def _annotations(lines, lineno):
    clause = category = None
    for idx in range(max(0, lineno - 4), lineno - 1):
        hit = _CLAUSE_RE.search(lines[idx])
        if hit:
            clause = hit.group(1).strip(" \"'")
        hit = _CATEGORY_RE.search(lines[idx])
        if hit and hit.group(1) in CATEGORIES:
            category = hit.group(1)
    return clause, category or "other"


def _filter_reason(node, segment, clause, source_norm, allowed, seen):
    if node.name in seen:
        return "duplicate-name"
    if not clause:
        return "missing-clause"
    if len(_normalise(clause)) < MIN_CLAUSE_CHARS:
        return "clause-too-short"
    if not _clause_cited(clause, source_norm):
        return "clause-not-in-brief"
    for pattern, label in _BANNED:
        if pattern.search(segment):
            return f"banned:{label}"
    unknown = [n for n in _imports_of(node) if n not in allowed]
    if unknown:
        return f"unknown-import:{unknown[0]}"
    if not _has_assert(node):
        return "no-assert"
    return None


def runnable(probes):
    """Probes safe to execute: cited ones plus advisory probes whose
    only flaw is citation (run for Gate 2 information, never repair).
    Banned/unparseable/over-cap probes do not run at all."""
    out = []
    for probe in probes:
        reason = probe["advisory_reason"]
        if reason is None or reason in (
                "missing-clause", "clause-too-short",
                "clause-not-in-brief", "no-assert"):
            if probe["code"]:
                out.append(probe)
    return out


def probe_file_source(probes, header_imports=()):
    """Materialise probes as one importable test module."""
    imports = sorted({n for n in header_imports if n in _STDLIB_OK})
    head = ['"""Adversarial edge probes (hybrid-v2).',
            "Each probe cites the brief/contract clause it tests; the",
            'brief is the source of truth if a probe disagrees."""']
    head += [f"import {name}" for name in imports]
    body = []
    for probe in probes:
        body.append(f"# CLAUSE: {probe['clause']}")
        body.append(f"# CATEGORY: {probe['category']}")
        body.append(probe["code"])
        body.append("")
    return "\n".join(head + ["", ""] + body)


PROBE_RUNNER = '''import importlib.util, json, sys, traceback
sys.path.insert(0, ".")
spec = importlib.util.spec_from_file_location(
    "probe_mod", "_probes/test_probes.py")
mod = importlib.util.module_from_spec(spec)
try:
    spec.loader.exec_module(mod)
except BaseException:
    print("PROBE_IMPORT_ERROR " + json.dumps(
        traceback.format_exc()[-800:]))
    sys.exit(0)
for name in sorted(n for n in dir(mod) if n.startswith("test_")):
    try:
        getattr(mod, name)()
        print("PROBE_RESULT " + json.dumps(
            {"name": name, "passed": True, "error": ""}))
    except BaseException:
        print("PROBE_RESULT " + json.dumps(
            {"name": name, "passed": False,
             "error": traceback.format_exc()[-1200:]}))
'''


def parse_probe_output(output):
    """Jailed runner stdout -> ({name: result}, import_error|None)."""
    results, import_error = {}, None
    for line in str(output or "").splitlines():
        if line.startswith("PROBE_RESULT "):
            try:
                rec = json.loads(line[len("PROBE_RESULT "):])
            except ValueError:
                continue
            results[rec["name"]] = {"passed": bool(rec["passed"]),
                                    "error": rec.get("error", "")}
        elif line.startswith("PROBE_IMPORT_ERROR "):
            try:
                import_error = json.loads(
                    line[len("PROBE_IMPORT_ERROR "):])
            except ValueError:
                import_error = line
    return results, import_error


def escalation_reasons(findings, tests, cited_probe_failures, error):
    """Tournament triggers: measurable deficits only.

    Deliberately NOT triggers: builder not submitting while gates,
    tests and cited probes all pass (no selection signal; a tournament
    could only tie the incumbent and burn calls), and model/budget
    errors (spending more cannot fix a cap or a dead model).
    """
    if error:
        return []
    reasons = []
    if findings:
        reasons.append("blocking-findings")
    if not tests.get("executed"):
        reasons.append("tests-not-executed")
    if cited_probe_failures:
        reasons.append("cited-probe-failures")
    return reasons


_PREFERENCE = {"incumbent": 2, "minimal-diff": 1,
               "rewrite-from-contract": 0}


def candidate_key(candidate):
    """Deterministic winner ranking; higher is better. Never graded
    by a model: own tests, cited-probe passes, findings, then cost."""
    return (1 if candidate["tests_passed"] else 0,
            candidate["probe_passed"],
            -candidate["blocking_findings"],
            -candidate["gate_findings"],
            -candidate["calls"],
            _PREFERENCE.get(candidate["name"], 0))


def select_winner(candidates):
    """Best candidate dict by candidate_key (incumbent included by the
    caller, so a tournament that cannot beat the first pass keeps it
    and discards both attempts)."""
    if not candidates:
        raise ValueError("no tournament candidates")
    return max(candidates, key=candidate_key)
