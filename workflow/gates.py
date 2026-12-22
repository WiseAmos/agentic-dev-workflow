"""Deterministic quality gates. Static heuristics + required evidence.

Honest limits: these are pattern/AST heuristics, not a pentest, type checker
or load test. They catch known defect classes cheaply and demand proof
(tests, scaling benchmarks, adversarial review) for the rest.
"""
import ast
import hashlib
import re
from pathlib import Path

EXTS = {".py", ".js", ".ts", ".tsx", ".jsx", ".sql"}
SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", ".workflow"}
TIER_BLOCKS = {
    "landing": {"critical"},
    "app": {"critical", "high"},
    "production": {"critical", "high", "medium"},
}
SEV_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3}

SECRET_RE = re.compile(
    r"""(?i)(api[_-]?key|secret|password|passwd|access[_-]?token)\s*[:=]\s*['"][^'"]{8,}['"]""")
PLACEHOLDER = re.compile(r"(?i)example|changeme|placeholder|your[-_]|xxxx|test[-_]?key|fake")
TODO_RE = re.compile(r"\b(TODO|FIXME|XXX)\b")
ISSUE_REF = re.compile(r"(#\d+|[A-Z]{2,}-\d+|issue\s*\d+)", re.I)
SQL_STR_RE = re.compile(
    r"""(?i)(execute|executemany|query)\s*\(\s*(f['"]|['"][^'"]*['"]\s*[%+]|['"][^'"]*\{)""")
ENDPOINT_RE = re.compile(
    r"(@\w+\.(get|post|put|patch|delete|route)\b|app\.(get|post|put|patch|delete)\s*\()")
AUTH_ENDPOINT_RE = re.compile(r"(?i)(login|signin|sign-in|/auth|register|password)")
QUERY_CALLS = {"execute", "executemany", "query", "fetchone", "fetchall"}


def _f(findings, gate, sev, path, line, msg, why, fix, heuristic=True):
    findings.append({"gate": gate, "severity": sev, "file": str(path),
                     "line": line, "message": msg, "why": why, "fix": fix,
                     "heuristic": heuristic})


def iter_files(root):
    root = Path(root)
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.suffix not in EXTS:
            continue
        parts = set(p.relative_to(root).parts[:-1])
        if parts & SKIP_DIRS:
            continue
        # Don't flag bundled fixtures when scanning a parent repo; scanning a
        # fixture dir directly still works (its own name isn't in parts).
        if "fixtures" in parts:
            continue
        # Benchmark task data: starters carry intentional defects and
        # hidden tests are scoring material, not shipped code. Same
        # rationale as fixtures; scanning a task dir directly still works.
        if "bench" in parts and parts & {"starter", "hidden"}:
            continue
        yield p


def _is_pattern_line(line):
    return ("re.search" in line or "re.compile" in line
            or "re.match" in line or "re.finditer" in line
            or " in line" in line)


def _check_secret(findings, rel, i, line):
    if SECRET_RE.search(line) and not PLACEHOLDER.search(line) \
            and "environ" not in line and "getenv" not in line:
        _f(findings, "secrets", "critical", rel, i, "hardcoded secret",
           "Secrets in code leak via git/history and cannot rotate per-env.",
           "Load from environment/secret manager; rotate this value.")


def _check_code_exec(findings, rel, i, line, pattern_line):
    if re.search(r"\b(eval|exec)\s*\(", line) and "def " not in line and not pattern_line:
        _f(findings, "dangerous", "critical", rel, i, "eval/exec",
           "Arbitrary code execution if input reaches it.",
           "Parse data explicitly; never eval input.")
    if ("pickle.loads" in line or "pickle.load(" in line
            or "marshal.loads" in line) and not pattern_line:
        _f(findings, "dangerous", "critical", rel, i, "unsafe deserialisation",
           "Pickle/marshal on untrusted data is remote code execution.",
           "Use JSON/schema-validated formats.")


def _check_shell_yaml(findings, rel, i, line, pattern_line):
    if re.search(r"yaml\.load\s*\((?!.*SafeLoader)", line):
        _f(findings, "dangerous", "high", rel, i, "yaml.load without SafeLoader",
           "Unsafe YAML loading can construct arbitrary objects.",
           "yaml.safe_load.")
    if ("shell=True" in line or "os.system(" in line) and not pattern_line:
        _f(findings, "dangerous", "high", rel, i, "shell execution",
           "Shell string building invites command injection.",
           "subprocess with argument list, shell=False.")


def _check_sql_todo(findings, rel, i, line):
    if SQL_STR_RE.search(line):
        _f(findings, "sql-injection", "critical", rel, i,
           "string-built SQL passed to execute/query",
           "Interpolated SQL is the classic injection hole.",
           "Parameterised queries (%s / ? placeholders + params).")
    if TODO_RE.search(line) and not ISSUE_REF.search(line):
        _f(findings, "maintainability", "low", rel, i,
           "TODO/FIXME without issue reference",
           "Untracked TODOs rot into permanent defects.",
           "Link an issue (#123) or delete it.")


def _check_debug(findings, rel, i, line, pattern_line):
    if re.search(r"^\s*print\(", line):
        _f(findings, "debug-leftover", "low", rel, i, "print() in code (heuristic)",
           "Ad-hoc prints leak data and bypass log controls; CLI entrypoints excepted.",
           "Use structured logging (or confine prints to CLI layer).")
    if re.search(r"(pdb\.set_trace|breakpoint\(\)|console\.log\(|debugger;)", line) and not pattern_line:
        _f(findings, "debug-leftover", "medium", rel, i, "debug leftover",
           "Debug hooks/logs leak internals and slow hot paths.",
           "Remove; use structured logging.")


def _check_error_leak(findings, rel, i, line):
    if re.search(r"return.*(str\(e\)|repr\(e\)|traceback\.format_exc|str\(exc\))", line):
        _f(findings, "error-leak", "high", rel, i,
           "error response leaks internals",
           "Stack/SQL/exception text aids attackers and leaks other users' data existence.",
           "Return a generic error shape; log details server-side.")


def _check_fetchall(findings, rel, i, line, lines):
    # LIMIT may be appended lines earlier in the same function
    # (pagination-helper pattern); scan back to the def boundary.
    start = i - 1
    while start > 0 and not re.match(r"\s*(def |class )", lines[start - 1]):
        start -= 1
        if i - start > 60:
            break
    if ".fetchall()" in line and "LIMIT" not in \
            " ".join(lines[start:i]).upper():
        _f(findings, "unbounded-load", "high", rel, i,
           "fetchall() loads unbounded rows into memory",
           "Memory/latency blow up as data grows (accidental O(n) memory, no cap).",
           "Paginate with LIMIT/OFFSET or stream; declare a bound.")


def _check_one_line(findings, rel, i, line, lines):
    pattern_line = _is_pattern_line(line)
    _check_secret(findings, rel, i, line)
    _check_code_exec(findings, rel, i, line, pattern_line)
    _check_shell_yaml(findings, rel, i, line, pattern_line)
    _check_sql_todo(findings, rel, i, line)
    _check_debug(findings, rel, i, line, pattern_line)
    _check_error_leak(findings, rel, i, line)
    _check_fetchall(findings, rel, i, line, lines)


def _check_sql_limits(findings, rel, text):
    # SQL without LIMIT in query strings
    lines = text.splitlines()
    doc_spans = [(m.start(), m.end()) for m in
                 re.finditer(r'\"\"\".*?\"\"\"|\'\'\'.*?\'\'\'', text, re.S)]
    for m in re.finditer(r"(?is)SELECT\b", text):
        if any(a <= m.start() < b for a, b in doc_spans):
            continue  # SELECT mentioned in a docstring is not a query
        line_no = text[:m.start()].count("\n")
        if line_no < len(lines) and _is_pattern_line(lines[line_no]):
            continue
        q = text[m.start():m.start() + 600].split(";")[0]
        single_row = bool(re.search(
            r"(?is)WHERE[^;]*\b(id|username|token_hash)\s*=", q))
        if not single_row and "LIMIT" not in q.upper() \
                and "COUNT(" not in q.upper():
            line = text[:m.start()].count("\n") + 1
            # Heuristic confidence is low (LIMIT may be appended by a
            # pagination helper the static scan cannot follow), so this
            # is advisory; unbounded fetchall stays high/blocking.
            _f(findings, "pagination", "low", rel, line,
               "SELECT without LIMIT (heuristic)",
               "List queries without bounds degrade as tables grow.",
               "Add LIMIT/pagination, or document why the set is bounded.")


def _line_patterns(findings, rel, lines, text):
    for i, line in enumerate(lines, 1):
        _check_one_line(findings, rel, i, line, lines)
    _check_sql_limits(findings, rel, text)


def _is_list_assign(node):
    if isinstance(node.value, (ast.List, ast.ListComp)):
        return True
    return (isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Name)
            and node.value.func.id == "list")


def _record_list_vars(node, list_vars):
    if isinstance(node, ast.Assign) and _is_list_assign(node):
        for t in node.targets:
            if isinstance(t, ast.Name):
                list_vars.add(t.id)


def _branch_count(node):
    kinds = (ast.If, ast.For, ast.While, ast.BoolOp,
             ast.ExceptHandler, ast.comprehension)
    return sum(isinstance(n, kinds) for n in ast.walk(node))


def _check_function_size(findings, rel, node):
    length = (node.end_lineno or node.lineno) - node.lineno + 1
    if length > 60:
        _f(findings, "maintainability", "medium", rel, node.lineno,
           f"function '{node.name}' is {length} lines (>60)",
           "Oversized functions hide defects and resist change.",
           "Split by responsibility; keep slices small.")
    branches = _branch_count(node)
    if branches > 15:
        _f(findings, "maintainability", "medium", rel, node.lineno,
           f"function '{node.name}' complexity estimate {branches} branches (>15)",
           "Branch-heavy code is where untested paths breed.",
           "Extract helpers / table-driven logic; add branch tests.")


def _check_recursion(findings, rel, node):
    # recursion without an obvious base-case guard
    calls_self = any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                     and n.func.id == node.name for n in ast.walk(node))
    has_if = any(isinstance(n, ast.If) for n in ast.walk(node))
    if calls_self and not has_if:
        _f(findings, "dsa", "medium", rel, node.lineno,
           f"recursive '{node.name}' with no visible base case",
           "Unbounded recursion risks stack overflow at scale.",
           "Add base case + depth bound, or iterate.")


def _check_swallowed(findings, rel, node):
    if isinstance(node, ast.ExceptHandler):
        body = node.body
        if len(body) == 1 and isinstance(body[0], ast.Pass):
            _f(findings, "swallowed-error", "high", rel, node.lineno,
               "exception swallowed (except: pass)",
               "Silent failure corrupts state and hides attacks/outages.",
               "Handle, log with context, or re-raise.")


def _walk_nodes(findings, rel, tree):
    list_vars, funcs = set(), []
    for node in ast.walk(tree):
        _record_list_vars(node, list_vars)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            funcs.append(node)
            _check_function_size(findings, rel, node)
            _check_recursion(findings, rel, node)
        _check_swallowed(findings, rel, node)
    return list_vars, funcs


def _check_nested_same(findings, rel, node, loop_depth, loop_iters):
    it = ast.dump(node.iter) if isinstance(node, ast.For) else ""
    if loop_depth >= 1 and it and it in loop_iters:
        _f(findings, "dsa", "high", rel, node.lineno,
           "nested loop over the same collection — likely accidental O(n²)",
           "n grows, runtime grows quadratically; fine in demo, dead in production.",
           "Use a set/map for lookup, sort+two-pointer, or an index. "
           "Prove with `scale` benchmark vs declared budget.")
    return it


def _is_list_like(comp, list_vars):
    return isinstance(comp, ast.List) or (
        isinstance(comp, ast.Name) and comp.id in list_vars)


def _check_membership(findings, rel, node, list_vars):
    if not isinstance(node, ast.Compare):
        return
    if not any(isinstance(o, ast.In) for o in node.ops):
        return
    for comp in node.comparators:
        if _is_list_like(comp, list_vars):
            _f(findings, "dsa", "high", rel, node.lineno,
               "linear `in list` search inside a loop — likely O(n²)",
               "Each membership test scans the list; inside a loop that is quadratic.",
               "Convert to set/dict once before the loop (O(1) lookup). "
               "Prove with `scale` benchmark.")


def _call_name(node):
    fn = node.func
    if isinstance(fn, ast.Attribute):
        return fn.attr
    return fn.id if isinstance(fn, ast.Name) else ""


def _check_loop_call(findings, rel, node):
    if not isinstance(node, ast.Call):
        return
    name = _call_name(node)
    if name in ("sort", "sorted"):
        _f(findings, "dsa", "medium", rel, node.lineno,
           "sort inside a loop — likely O(n² log n)",
           "Re-sorting per iteration wastes the structure you already had.",
           "Sort once outside, or use heapq for top-k streaming.")
    if name in QUERY_CALLS and isinstance(node.func, ast.Attribute):
        _f(findings, "n-plus-1", "high", rel, node.lineno,
           f"query-like call '.{name}()' inside a loop — likely N+1",
           "One query per row: latency and DB load scale with n, not with requests.",
           "Batch with JOIN / IN (...) / eager loading; measure queries/request.")


def _visit_children(findings, rel, node, loop_depth, loop_iters, list_vars):
    if isinstance(node, ast.For):
        # iter/target evaluate once, not per iteration
        _visit(findings, rel, node.iter, loop_depth - 1, loop_iters[:-1], list_vars)
        _visit(findings, rel, node.target, loop_depth - 1, loop_iters[:-1], list_vars)
        children = node.body + node.orelse
    elif isinstance(node, ast.While):
        _visit(findings, rel, node.test, loop_depth, loop_iters, list_vars)
        children = node.body + node.orelse
    else:
        children = list(ast.iter_child_nodes(node))
    for child in children:
        _visit(findings, rel, child, loop_depth, loop_iters, list_vars)


def _visit(findings, rel, node, loop_depth, loop_iters, list_vars):
    if isinstance(node, (ast.For, ast.While)):
        it = _check_nested_same(findings, rel, node, loop_depth, loop_iters)
        loop_depth += 1
        loop_iters = loop_iters + ([it] if it else [])
    if loop_depth >= 1:
        _check_membership(findings, rel, node, list_vars)
        _check_loop_call(findings, rel, node)
    _visit_children(findings, rel, node, loop_depth, loop_iters, list_vars)


def _py_ast(findings, rel, text):
    try:
        tree = ast.parse(text)
    except SyntaxError as e:
        _f(findings, "syntax", "high", rel, e.lineno or 1,
           f"python syntax error: {e.msg}", "Unparseable code cannot be gated.",
           "Fix syntax.", heuristic=False)
        return [], []
    list_vars, funcs = _walk_nodes(findings, rel, tree)
    _visit(findings, rel, tree, 0, [], list_vars)
    return funcs, [n.name for n in funcs]


def _check_file_size(findings, rel, lines):
    if len(lines) > 1000:
        _f(findings, "maintainability", "high", rel, 1,
           f"file is {len(lines)} lines (>1000)",
           "God-files resist review and change.", "Split by module boundary.")
    elif len(lines) > 500:
        _f(findings, "maintainability", "medium", rel, 1,
           f"file is {len(lines)} lines (>500)",
           "Large files resist review and change.", "Split by module boundary.")


def _scan_files(root, findings):
    texts, all_text, py_funcs = {}, "", {}
    for p in iter_files(root):
        rel = p.relative_to(root)
        text = p.read_text(errors="ignore")
        texts[rel] = text
        all_text += "\n" + text
        lines = text.splitlines()
        _check_file_size(findings, rel, lines)
        _line_patterns(findings, rel, lines, text)
        if p.suffix == ".py":
            funcs, _ = _py_ast(findings, rel, text)
            for fn in funcs:
                py_funcs.setdefault(fn.name, (rel, fn.lineno))
    return texts, all_text, py_funcs


def _normalised_lines(text):
    norm = [re.sub(r"\s+", " ", ln.strip()) for ln in text.splitlines()]
    return [ln for ln in norm
            if ln and not ln.startswith(("#", "import ", "from "))]


def _check_duplication(findings, texts):
    # duplicated blocks (normalised 6-line windows)
    seen = {}
    for rel, text in texts.items():
        norm = _normalised_lines(text)
        for i in range(len(norm) - 5):
            h = hashlib.sha1("\n".join(norm[i:i + 6]).encode()).hexdigest()
            if h in seen and seen[h] != rel:
                _f(findings, "duplication", "low", rel, 1,
                   f"duplicated 6+ line block also in {seen[h]} (heuristic)",
                   "Duplicated logic drifts; fixes land in one copy only.",
                   "Extract shared helper.")
                break
            seen.setdefault(h, rel)


def _check_dead_code(findings, py_funcs, all_text):
    for name, (rel, line) in py_funcs.items():
        if name.startswith(("test_", "_")) or name in ("main",):
            continue
        if len(re.findall(rf"\b{re.escape(name)}\b", all_text)) <= 1:
            _f(findings, "dead-code", "low", rel, line,
               f"function '{name}' never referenced (heuristic)",
               "Dead code misleads maintainers and reviewers.",
               "Delete it, or wire/export it explicitly.")


def _check_authz_tests(findings, texts):
    test_text = "\n".join(t for r, t in texts.items()
                          if "test" in str(r).lower())
    if not re.search(r"(?i)authz|idor|403|other[_ ]user|permission|forbidden",
                     test_text):
        _f(findings, "authz-tests", "high", ".", 1,
           "endpoints exist but no authz/IDOR tests found",
           "Without role x resource tests, user A reading user B's data ships silently.",
           "Add authz matrix tests incl. IDOR attempts (see architecture contract).")


def _check_rate_limit(findings, all_text):
    if AUTH_ENDPOINT_RE.search(all_text) and not re.search(
            r"(?i)rate[_ -]?limit|throttle|slowapi|limiter", all_text):
        _f(findings, "rate-limit", "medium", ".", 1,
           "auth endpoint without visible rate limiting (heuristic)",
           "Unthrottled login/register invites credential stuffing.",
           "Add rate limiting + lockout/backoff on auth endpoints.")


def _check_input_validation(findings, all_text):
    if re.search(r"request\.(json|get_json|form|args)", all_text) and not re.search(
            r"(?i)validat|schema|pydantic|marshmallow|wtforms", all_text):
        _f(findings, "input-validation", "medium", ".", 1,
           "request input used without visible validation (heuristic)",
           "Unvalidated input is the root of injection/DoS/data corruption.",
           "Validate at the boundary against a schema.")


def _check_endpoints(findings, texts, all_text):
    if not ENDPOINT_RE.search(all_text):
        return
    _check_authz_tests(findings, texts)
    _check_rate_limit(findings, all_text)
    _check_input_validation(findings, all_text)


def _check_schemas(findings, texts):
    for rel, text in texts.items():
        if rel.suffix == ".sql" and re.search(r"(?i)CREATE TABLE", text) \
                and not re.search(r"(?i)CREATE (UNIQUE )?INDEX|PRIMARY KEY", text):
            _f(findings, "indexes", "medium", rel, 1,
               "schema with no indexes/primary key visible (heuristic)",
               "Unindexed filters/sorts become full scans at scale.",
               "Index filtered/sorted/joined columns; check query plans.")


def check(root, tier="app"):
    root = Path(root)
    findings = []
    texts, all_text, py_funcs = _scan_files(root, findings)
    _check_duplication(findings, texts)
    _check_dead_code(findings, py_funcs, all_text)
    _check_endpoints(findings, texts, all_text)
    _check_schemas(findings, texts)
    findings.sort(key=lambda f: (SEV_ORDER[f["severity"]], f["file"], f["line"]))
    blocks = TIER_BLOCKS[tier]
    blocking = [f for f in findings if f["severity"] in blocks]
    return {"root": str(root), "tier": tier, "files_scanned": len(texts),
            "findings": findings, "blocking": len(blocking),
            "passed": not blocking,
            "note": "Static heuristics + evidence checks; not a pentest/load test."}
