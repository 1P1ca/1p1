"""CLI : hooks (pre/post), scan, audit, taint, policy."""
from __future__ import annotations

import argparse
import json
import sys
import time

from . import audit, hook, state
from .detectors import SEVERITY_WEIGHT, scan_text
from .policy import load_policy

EXIT_CODES = {"clean": 0, "warn": 1, "block": 2}


def _scan(args) -> int:
    policy = load_policy()
    worst = 0
    sources = args.files or ["-"]
    out_json = []
    for src in sources:
        text = sys.stdin.read() if src == "-" else open(src, encoding="utf-8", errors="replace").read()
        res = scan_text(text, include_secrets=args.secrets)
        verdict = res.verdict(policy["warn_score"], policy["block_score"])
        worst = max(worst, EXIT_CODES[verdict])
        if args.json:
            out_json.append({"source": src, "verdict": verdict, "score": res.score,
                             "findings": [f.to_dict() for f in res.findings]})
            continue
        print(f"== {src if src != '-' else '<stdin>'} : {verdict.upper()} (score {res.score})")
        for f in sorted(res.findings, key=lambda f: -SEVERITY_WEIGHT[f.severity]):
            print(f"  [{f.severity:<8}] {f.rule:<34} {f.excerpt}")
    if args.json:
        print(json.dumps(out_json, ensure_ascii=False, indent=2))
    return worst


def _audit(args) -> int:
    if args.action == "verify":
        ok, msg = audit.verify()
        print(("OK  " if ok else "ÉCHEC ") + msg)
        return 0 if ok else 1
    if args.action == "tail":
        for e in audit.read_all()[-args.n:]:
            print(json.dumps({k: v for k, v in e.items() if k not in ("prev", "hash")}, ensure_ascii=False))
        return 0
    print(json.dumps(audit.report(), ensure_ascii=False, indent=2))
    return 0


def _taint(args) -> int:
    if args.action == "status":
        items = state.taint_list()
        if not items:
            print("Aucune session contaminée.")
        for sid, info in items.items():
            age = int((time.time() - info["since"]) / 60)
            print(f"{sid}: score {info['score']} via {info['tool']} il y a {age} min — {', '.join(info['rules'][:4])}")
        return 0
    if args.all:
        n = sum(state.taint_clear(sid) for sid in list(state.taint_list()))
        print(f"{n} session(s) décontaminée(s).")
    else:
        if not args.session:
            print("Préciser --session <id> ou --all.", file=sys.stderr)
            return 2
        cleared = state.taint_clear(args.session)
        audit.append({"kind": "taint_clear", "session": state.safe_id(args.session), "by": "human-cli"})
        print("Décontaminée." if cleared else "Cette session n'était pas contaminée.")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in ("pre", "post", "prompt"):  # chemin rapide des hooks
        return hook.main(argv[0])

    p = argparse.ArgumentParser(prog="shield", description="Agent-Shield — défense des agents IA")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan", help="analyser des fichiers/stdin (code de sortie 0 clean, 1 warn, 2 block)")
    s.add_argument("files", nargs="*")
    s.add_argument("--json", action="store_true")
    s.add_argument("--secrets", action="store_true", help="inclure la détection de secrets")
    s.set_defaults(fn=_scan)
    a = sub.add_parser("audit", help="journal d'audit")
    a.add_argument("action", choices=["verify", "tail", "report"])
    a.add_argument("-n", type=int, default=20)
    a.set_defaults(fn=_audit)
    t = sub.add_parser("taint", help="sessions contaminées")
    t.add_argument("action", choices=["status", "clear"])
    t.add_argument("--session")
    t.add_argument("--all", action="store_true")
    t.set_defaults(fn=_taint)
    pol = sub.add_parser("policy", help="afficher la politique effective")
    pol.set_defaults(fn=lambda _a: print(json.dumps(load_policy(), ensure_ascii=False, indent=2)) or 0)
    args = p.parse_args(argv)
    return args.fn(args)
