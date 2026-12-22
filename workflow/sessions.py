"""Persisted dokime sessions: resume, new chats, history, checkpoints.

Sessions live in ``.workflow/sessions/<id>.json`` inside the workspace,
so they travel with the project and survive Ctrl-C, crashes and
restarts. A pre-build checkpoint snapshot per session powers /undo.
"""
import json
import re
import shutil
import time
import uuid
from pathlib import Path

SKIP_DIRS = {".git", ".workflow", "__pycache__", "node_modules", ".venv"}
MAX_CHECKPOINT_BYTES = 20 * 1024 * 1024


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def new_session_id(name=""):
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "chat").lower()).strip("-")
    return (f"{time.strftime('%Y%m%d-%H%M%S')}-"
            f"{slug[:24] or 'chat'}-{uuid.uuid4().hex[:4]}")


class SessionStore:
    def __init__(self, root):
        self.root = Path(root)
        self.dir = self.root / ".workflow" / "sessions"

    def _path(self, session_id):
        safe = re.sub(r"[^A-Za-z0-9_.-]", "", session_id)
        return self.dir / f"{safe}.json"

    def create(self, name=""):
        session = {"id": new_session_id(name), "name": name or "untitled",
                   "created_at": _now(), "updated_at": _now(),
                   "stage": "idle", "task": None, "history": [],
                   "summary": "", "calls": 0, "cost_usd": 0.0,
                   "permissions": "ask", "plan_mode": False}
        self.save(session)
        self.set_current(session["id"])
        return session

    def save(self, session):
        self.dir.mkdir(parents=True, exist_ok=True)
        session["updated_at"] = _now()
        self._path(session["id"]).write_text(
            json.dumps(session, indent=2, default=str) + "\n")
        return session

    def load(self, session_id):
        path = self._path(session_id)
        if not path.exists():
            # allow unique prefix / name match, like --resume auth
            matches = [s for s in self.list()
                       if s["id"].startswith(session_id)
                       or session_id.lower() in s.get("name", "").lower()]
            if len(matches) == 1:
                return matches[0]
            return None
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            return None

    def list(self):
        if not self.dir.is_dir():
            return []
        sessions = []
        for path in self.dir.glob("*.json"):
            if path.name == "current.json":
                continue
            try:
                sessions.append(json.loads(path.read_text()))
            except (OSError, ValueError):
                continue
        return sorted(sessions, key=lambda s: s.get("updated_at", ""),
                      reverse=True)

    def latest(self):
        sessions = self.list()
        return sessions[0] if sessions else None

    def set_current(self, session_id):
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "current.json").write_text(
            json.dumps({"id": session_id}) + "\n")

    def current(self):
        path = self.dir / "current.json"
        if path.exists():
            try:
                found = self.load(json.loads(path.read_text())["id"])
                if found:
                    return found
            except (OSError, ValueError, KeyError):
                return self.latest()  # corrupt pointer: fall back
        return self.latest()

    # -- checkpoint / undo ---------------------------------------------------
    def _checkpoint_dir(self, session_id):
        return self.dir / f"{session_id}-checkpoint"

    def _workspace_files(self):
        files = []
        for path in sorted(self.root.rglob("*")):
            rel = path.relative_to(self.root)
            if SKIP_DIRS & set(rel.parts) or not path.is_file():
                continue
            files.append(rel)
        return files

    def checkpoint(self, session_id):
        """Snapshot workspace files before a build. Returns file count."""
        dest = self._checkpoint_dir(session_id)
        if dest.exists():
            shutil.rmtree(dest)
        total, count = 0, 0
        for rel in self._workspace_files():
            src = self.root / rel
            total += src.stat().st_size
            if total > MAX_CHECKPOINT_BYTES:
                break
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, target)
            count += 1
        return count

    def has_checkpoint(self, session_id):
        return self._checkpoint_dir(session_id).is_dir()

    def restore_checkpoint(self, session_id):
        """Restore snapshot: remove files added since, copy back originals."""
        dest = self._checkpoint_dir(session_id)
        if not dest.is_dir():
            return None
        saved = {p.relative_to(dest) for p in dest.rglob("*") if p.is_file()}
        removed = 0
        for rel in self._workspace_files():
            if rel not in saved:
                (self.root / rel).unlink(missing_ok=True)
                removed += 1
        for rel in saved:
            target = self.root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dest / rel, target)
        return {"restored": len(saved), "removed": removed}


def compact_history(session, keep=6):
    """Deterministic context summary: no model call, no spend."""
    history = session.get("history", [])
    if len(history) <= keep:
        return session.get("summary", "")
    old, recent = history[:-keep], history[-keep:]
    lines = [f"- {h.get('role')}: {str(h.get('text', ''))[:160]}"
             for h in old]
    summary = ("Earlier in this session:\n" + "\n".join(lines))[:4000]
    session["summary"] = summary
    session["history"] = recent
    return summary


def context_text(session, limit=3000):
    """History carried into the next task contract."""
    parts = []
    if session.get("summary"):
        parts.append(session["summary"])
    for item in session.get("history", [])[-8:]:
        parts.append(f"{item.get('role')}: {str(item.get('text', ''))[:300]}")
    return "\n".join(parts)[-limit:]
