"""État local : répertoire de données et marquage « contaminé » (taint) par session.

Le répertoire est hors dépôt (~/.agentshield par défaut) : les extraits d'audit
peuvent contenir des fragments de données clients, qui ne doivent pas se retrouver dans git.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path


def home() -> Path:
    p = Path(os.environ.get("AGENTSHIELD_HOME") or Path.home() / ".agentshield")
    p.mkdir(parents=True, exist_ok=True)
    try:
        p.chmod(0o700)
    except OSError:
        pass
    return p


def safe_id(session: str | None) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", session or "unknown")[:80]


def _taint_path(session: str | None) -> Path:
    d = home() / "taint"
    d.mkdir(exist_ok=True)
    return d / f"{safe_id(session)}.json"


def taint_set(session: str | None, *, tool: str, score: int, rules: list[str]) -> dict:
    info = {"since": time.time(), "tool": tool, "score": score, "rules": rules}
    existing = taint_get(session, ttl_minutes=0)
    if existing:  # on conserve la plus ancienne origine, on cumule le score max
        info["since"] = existing["since"]
        info["score"] = max(score, existing.get("score", 0))
        info["rules"] = sorted(set(rules) | set(existing.get("rules", [])))
    _taint_path(session).write_text(json.dumps(info), encoding="utf-8")
    return info


def taint_get(session: str | None, ttl_minutes: int = 0) -> dict | None:
    p = _taint_path(session)
    try:
        info = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if ttl_minutes and time.time() - info.get("since", 0) > ttl_minutes * 60:
        p.unlink(missing_ok=True)
        return None
    return info


def taint_clear(session: str | None) -> bool:
    p = _taint_path(session)
    existed = p.exists()
    p.unlink(missing_ok=True)
    return existed


def taint_list() -> dict[str, dict]:
    out: dict[str, dict] = {}
    d = home() / "taint"
    if d.exists():
        for p in sorted(d.glob("*.json")):
            try:
                out[p.stem] = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
    return out
