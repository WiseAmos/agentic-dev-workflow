"""Typed append-only blackboard for orchestration (v3).

One writer (the builder), many read-only challengers; the blackboard
is how they collaborate without chat handoff: typed entries with
author/phase provenance, parent links and a workspace snapshot hash.
History is never mutated: retraction and supersession are new
entries pointing at the entry they retire, and readers compute the
effective status. Filtered views let a challenger be blinded to
another author's claims (e.g. the verifier never sees builder
claims). Stored as .workflow/blackboard.jsonl, one JSON object per
line; appends are thread-safe within the process.
"""
import hashlib
import json
import threading
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

KINDS = {"contract", "claim", "finding", "probe", "verdict",
         "decision", "evidence", "retraction"}
STATUSES = {"active", "retracted", "superseded"}


def snapshot_hash(files):
    """Deterministic hash of {relpath: bytes|str} workspace state."""
    digest = hashlib.sha256()
    for rel in sorted(files):
        data = files[rel]
        if isinstance(data, str):
            data = data.encode()
        digest.update(rel.encode())
        digest.update(b"\0")
        digest.update(hashlib.sha256(data).digest())
    return digest.hexdigest()[:16]


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Blackboard:
    """Append-only JSONL ledger; safe for concurrent appends."""

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._seq = len(self._read_raw())

    # -- writing ------------------------------------------------------
    def append(self, kind, author, phase, claim, evidence=None,
               parents=None, snapshot=None, status="active"):
        if status not in STATUSES:
            raise ValueError(f"bad blackboard status {status!r}")
        with self._lock:
            self._seq += 1
            entry = {
                "id": f"bb-{self._seq:04d}", "ts": _now(),
                "kind": kind, "status": status, "author": author,
                "phase": phase, "claim": str(claim)[:2000],
                "evidence": evidence, "parents": list(parents or []),
                "snapshot": snapshot}
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, default=str) + "\n")
            return entry

    def retract(self, entry_id, author, phase, reason,
                snapshot=None):
        """Retire an entry by appending a retraction pointing at it."""
        return self.append(
            "retraction", author, phase, reason, parents=[entry_id],
            snapshot=snapshot, status="retracted",
            evidence={"retracts": entry_id})

    def supersede(self, entry_id, kind, author, phase, claim,
                  evidence=None, snapshot=None):
        """Append a replacement; the old entry reads as superseded."""
        merged = dict(evidence or {})
        merged["supersedes"] = entry_id
        return self.append(kind, author, phase, claim,
                           evidence=merged, parents=[entry_id],
                           snapshot=snapshot)

    # -- reading --------------------------------------------------------
    def _read_raw(self):
        if not self.path.exists():
            return []
        entries = []
        for line in self.path.read_text(
                encoding="utf-8", errors="ignore").splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue  # torn/corrupt line: skip, never crash reads
            if isinstance(rec, dict) and rec.get("id"):
                entries.append(rec)
        return entries

    def entries(self):
        """All entries with effective_status computed from later
        retraction/supersession entries. File order preserved."""
        raw = self._read_raw()
        retired = {}
        for entry in raw:
            evidence = entry.get("evidence") or {}
            if entry.get("kind") == "retraction":
                for parent in entry.get("parents") or []:
                    retired[parent] = "retracted"
            if isinstance(evidence, dict) and \
                    evidence.get("supersedes"):
                retired[evidence["supersedes"]] = "superseded"
        for entry in raw:
            entry["effective_status"] = retired.get(
                entry["id"], entry.get("status", "active"))
        return raw

    def view(self, exclude_authors=(), exclude_kinds=(), kinds=None,
             authors=None, active_only=True):
        """Filtered view, e.g. verifier view excludes builder claims."""
        banned_authors = set(exclude_authors)
        banned_kinds = set(exclude_kinds)
        out = []
        for entry in self.entries():
            if active_only and \
                    entry["effective_status"] != "active":
                continue
            if entry.get("author") in banned_authors:
                continue
            if entry.get("kind") in banned_kinds:
                continue
            if kinds is not None and entry.get("kind") not in kinds:
                continue
            if authors is not None and \
                    entry.get("author") not in authors:
                continue
            out.append(entry)
        return out

    def summary(self):
        entries = self.entries()
        return {
            "path": str(self.path), "total": len(entries),
            "active": sum(1 for e in entries
                          if e["effective_status"] == "active"),
            "by_kind": dict(Counter(e.get("kind") for e in entries)),
            "by_author": dict(Counter(
                e.get("author") for e in entries)),
            "by_status": dict(Counter(
                e["effective_status"] for e in entries))}
