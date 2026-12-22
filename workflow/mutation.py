"""Stdlib AST mutation testing (v3), advisory evidence only.

Surviving mutants mean the shipped tests would not catch that
behaviour change; equivalent mutants exist, so survivors are Gate 2
evidence, never blocking. Mutators: comparison flip, constant +-1,
boolean-operator swap, arithmetic-operator swap, return-None. Each
mutant runs the workspace's own tests jailed in a temp copy with a
timeout; no model calls. Capped (default 12 mutants) because every
mutant is a full test run.
"""
import ast
import copy
import shutil
import tempfile
import time
from pathlib import Path

_SKIP = {".workflow", ".git", "__pycache__", "node_modules", ".venv"}
_COMPARE_FLIP = {ast.Eq: ast.NotEq, ast.NotEq: ast.Eq,
                 ast.Lt: ast.LtE, ast.LtE: ast.Lt, ast.Gt: ast.GtE,
                 ast.GtE: ast.Gt, ast.In: ast.NotIn,
                 ast.NotIn: ast.In}
_BINOP_SWAP = {ast.Add: ast.Sub, ast.Sub: ast.Add,
               ast.Mult: ast.Div, ast.Div: ast.Mult,
               ast.Mod: ast.Mult}


def _site_kind(node):
    if isinstance(node, ast.Compare) and \
            type(node.ops[0]) in _COMPARE_FLIP:
        return "compare-flip"
    if isinstance(node, ast.Constant) and \
            isinstance(node.value, (int, float)) and \
            not isinstance(node.value, bool):
        return "constant-plus-one"
    if isinstance(node, ast.BoolOp):
        return "bool-swap"
    if isinstance(node, ast.BinOp) and \
            type(node.op) in _BINOP_SWAP:
        return "operator-swap"
    if isinstance(node, ast.Return) and node.value is not None and \
            not (isinstance(node.value, ast.Constant)
                 and node.value.value is None):
        return "return-none"
    return None


def _apply(node, kind):
    if kind == "compare-flip":
        node.ops[0] = _COMPARE_FLIP[type(node.ops[0])]()
    elif kind == "constant-plus-one":
        node.value = node.value + 1
    elif kind == "bool-swap":
        node.op = ast.Or() if isinstance(node.op, ast.And) \
            else ast.And()
    elif kind == "operator-swap":
        node.op = _BINOP_SWAP[type(node.op)]()
    elif kind == "return-none":
        node.value = ast.Constant(value=None)


def generate_mutants(source, max_mutants=12):
    """One mutation per mutant, deterministic order (line, kind)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    sites = []
    for index, node in enumerate(ast.walk(tree)):
        kind = _site_kind(node)
        if kind:
            sites.append((getattr(node, "lineno", 0), kind, index))
    sites.sort()
    mutants, seen = [], {source}
    for line, kind, index in sites:
        if len(mutants) >= max_mutants:
            break
        mutated_tree = copy.deepcopy(tree)
        node = list(ast.walk(mutated_tree))[index]
        _apply(node, kind)
        ast.fix_missing_locations(mutated_tree)
        mutated = ast.unparse(mutated_tree) + "\n"
        if mutated in seen:
            continue
        seen.add(mutated)
        mutants.append({"kind": kind, "line": line,
                        "description": f"{kind} at line {line}",
                        "source": mutated})
    return mutants


def _impl_files(root):
    files = []
    for path in sorted(Path(root).rglob("*.py")):
        rel = path.relative_to(root)
        if _SKIP & set(rel.parts) or "tests" in rel.parts:
            continue
        if path.name.startswith("test_"):
            continue
        files.append(rel)
    return files


def _collect(root, max_mutants):
    planned = []
    for rel in _impl_files(root):
        if len(planned) >= max_mutants:
            break
        source = (root / rel).read_text(errors="ignore")
        room = max_mutants - len(planned)
        for mutant in generate_mutants(source, room):
            planned.append({**mutant, "file": str(rel)})
    return planned


def _run_mutant(root, mutant, test_command, shell_runner, timeout_s):
    tmp = Path(tempfile.mkdtemp(prefix="dokime-mutant-"))
    try:
        shutil.copytree(
            root, tmp, dirs_exist_ok=True,
            ignore=shutil.ignore_patterns(*_SKIP))
        (tmp / mutant["file"]).write_text(mutant["source"])
        result = shell_runner(tmp, test_command, timeout=timeout_s)
    except OSError as exc:
        return "inconclusive", f"{type(exc).__name__}: {exc}"[:300]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if result.get("timed_out"):
        return "inconclusive", "test run timed out"
    if result.get("exit_code") == 0:
        return "survived", "own tests still pass"
    return "killed", f"tests failed exit={result.get('exit_code')}"


def run_mutation(root, test_command, shell_runner, max_mutants=12,
                 timeout_s=30, deadline=None):
    """Run capped mutants against own tests; advisory stats dict."""
    root = Path(root)
    stats = {"attempted": 0, "killed": 0, "survived": 0,
             "inconclusive": 0, "score": None, "mutants": [],
             "skipped": None}
    if not test_command:
        stats["skipped"] = "no tests discovered"
        return stats
    planned = _collect(root, max_mutants)
    if not planned:
        stats["skipped"] = "no mutable implementation code"
        return stats
    for mutant in planned:
        if deadline is not None and time.monotonic() > deadline:
            stats["skipped"] = "task deadline exceeded"
            break
        status, detail = _run_mutant(
            root, mutant, test_command, shell_runner, timeout_s)
        stats["attempted"] += 1
        stats[status] += 1
        stats["mutants"].append({
            "file": mutant["file"], "line": mutant["line"],
            "kind": mutant["kind"], "status": status,
            "detail": detail})
    decided = stats["killed"] + stats["survived"]
    if decided:
        stats["score"] = round(stats["killed"] / decided, 3)
    return stats
