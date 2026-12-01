"""Journal d'audit JSONL à chaîne de hachage (détection d'altération).

On journalise des métadonnées (outil, décision, règles, score), jamais les arguments
complets ni les réponses des outils. Les extraits sont courts et expurgés des secrets.
"""
from __future__ import annotations

import hashlib
import json
import time
from collections import Counter
from pathlib import Path

from .state import home

try:  # verrou inter-processus : les hooks s'exécutent en parallèle
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]

GENESIS = "0" * 64


def log_path() -> Path:
    return home() / "audit.jsonl"


def _digest(prev: str, record: dict) -> str:
    body = json.dumps(record, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256((prev + body).encode("utf-8")).hexdigest()


def append(event: dict) -> dict:
    path = log_path()
    record = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **event}
    with open(path, "a+", encoding="utf-8") as fh:
        if fcntl:
            fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            fh.seek(0)
            prev = GENESIS
            for line in fh:
                line = line.strip()
                if line:
                    prev = json.loads(line)["hash"]
            entry = {**record, "prev": prev}
            entry["hash"] = _digest(prev, record)
            fh.write(json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n")
            fh.flush()
        finally:
            if fcntl:
                fcntl.flock(fh, fcntl.LOCK_UN)
    return entry


def read_all(path: Path | None = None) -> list[dict]:
    path = path or log_path()
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            out.append(json.loads(line))
    return out


def verify(path: Path | None = None) -> tuple[bool, str]:
    """Retourne (ok, message). Détecte modification, suppression ou réordonnancement."""
    entries = read_all(path)
    prev = GENESIS
    for i, e in enumerate(entries, 1):
        stored_hash, stored_prev = e.get("hash"), e.get("prev")
        body = {k: v for k, v in e.items() if k not in ("hash", "prev")}
        if stored_prev != prev:
            return False, f"ligne {i} : chaîne rompue (prev inattendu)"
        if _digest(prev, body) != stored_hash:
            return False, f"ligne {i} : contenu altéré"
        prev = stored_hash
    return True, f"{len(entries)} entrées, chaîne intacte"


def report(path: Path | None = None) -> dict:
    entries = read_all(path)
    actions = Counter(e.get("action") for e in entries if e["kind"] == "pre")
    verdicts = Counter(e.get("verdict") for e in entries if e["kind"] == "post")
    rules = Counter(r for e in entries for r in e.get("rules", []))
    tools = Counter(e.get("tool") for e in entries if e.get("action") in ("deny", "ask") or e.get("verdict"))
    sessions_tainted = sorted({e.get("session") for e in entries if e["kind"] == "taint_set"})
    return {
        "entries": len(entries),
        "pre_actions": dict(actions),
        "post_verdicts": dict(verdicts),
        "top_rules": rules.most_common(10),
        "top_flagged_tools": tools.most_common(10),
        "tainted_sessions": sessions_tainted,
    }
