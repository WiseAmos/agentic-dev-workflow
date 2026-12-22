"""Parse builder model output into {path: content} files.

Split from runner_support.py so the harness passes its own file-size gate.
"""
import json


def _files_from_json(data):
    if not isinstance(data, dict):
        return None
    files = data.get("files")
    if isinstance(files, dict) and files:
        return files, str(data.get("summary", ""))
    if isinstance(files, list) and files:
        out = {str(i["path"]): str(i.get("content", ""))
               for i in files if isinstance(i, dict) and "path" in i}
        if out:
            return out, str(data.get("summary", ""))
    cand = {k: v for k, v in data.items()
            if isinstance(v, str) and "." in k}
    exts = ("py", "js", "ts", "tsx", "sql", "md", "json")
    if cand and all(k.rsplit(".", 1)[-1] in exts for k in cand):
        return cand, ""
    return None


def _files_from_fences(text, existing_files):
    import re
    blocks = re.findall(r"```([\w./-]*)\n(.*?)```", text, re.S)
    labelled = {}
    for info, body in blocks:
        if not info.endswith((".py", ".js", ".ts", ".sql")):
            continue
        # Models write ```python/auth_tokens.py (language/path); the
        # language prefix is not a directory (bench run4 security-01:
        # code landed in python/ and the starter was never touched).
        head, _, rest = info.partition("/")
        if rest and head in ("python", "py", "javascript", "js",
                             "typescript", "ts", "sql"):
            info = rest
        # Unique basename match to an existing file wins over an
        # invented directory prefix.
        if info not in existing_files:
            matches = [f for f in existing_files
                       if f.rsplit("/", 1)[-1] == info.rsplit("/", 1)[-1]]
            if len(matches) == 1:
                info = matches[0]
        labelled[info] = body
    if labelled:
        return labelled, "fenced-code builder output"
    unlabelled = [body for info, body in blocks if info not in labelled]
    sources = [f for f in existing_files
               if f.rsplit(".", 1)[-1] in ("py", "js", "ts", "sql")]
    if len(unlabelled) == 1 and len(sources) == 1:
        return {sources[0]: unlabelled[0]}, "single fenced block"
    stripped = text.strip()
    if len(sources) == 1 and stripped.startswith(
            ("import ", "from ", "def ", "class ", '"""', "#")):
        return {sources[0]: text}, "raw source builder output"
    return None


def parse_builder_files(text, existing_files):
    """Robust builder-output parsing. Returns (files dict, summary).

    Labelled code fences preferred; JSON {"files": {...}} also accepted.
    Cheap models truncate/escape large JSON; fences survive better.
    Gates still judge the code — parsing leniency is not quality leniency.
    """
    from .model import ModelError, parse_json_content
    try:
        data = parse_json_content(text)
    except ModelError:
        data = None
    result = _files_from_json(data) or _files_from_fences(
        text, existing_files)
    if result is None:
        raise ValueError("builder output has no usable files "
                         "(labelled code fences or JSON files object)")
    return result
