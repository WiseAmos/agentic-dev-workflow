"""Refusal ledger: every rejection becomes a structured negative example.
A category seen >=2 times is flagged: promote it to a deterministic gate."""
import json
from collections import Counter
from datetime import date
from pathlib import Path


def load(path):
    p = Path(path)
    if not p.exists():
        return []
    return json.loads(p.read_text() or "[]")


def add(path, category, rejected, why, gate):
    entries = load(path)
    entry = {"date": date.today().isoformat(), "category": category,
             "rejected": rejected, "why": why, "gate": gate}
    entries.append(entry)
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(entries, indent=2) + "\n")
    return entry, summary(entries)


def summary(entries):
    counts = Counter(e["category"] for e in entries)
    return {"total": len(entries), "by_category": dict(counts),
            "promote_to_gate": sorted(c for c, n in counts.items() if n >= 2)}
