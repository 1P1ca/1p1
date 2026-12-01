"""Politique de contrôle des appels d'outils (PreToolUse).

Règles de conception :
  1. Le bouclier ne donne JAMAIS de permission : il retourne deny / ask, ou « pass »
     (aucun avis → le flux de permissions normal de Claude Code continue).
  2. Défense contre le « trio létal » : données privées + contenu non fiable + canal
     sortant. Quand une session est contaminée (injection détectée), tout canal
     sortant est refusé, pas seulement soumis à confirmation.
  3. Défense en profondeur : ce n'est pas un classificateur parfait. Il réduit la
     surface d'attaque, il ne remplace pas la revue humaine des envois.
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from .detectors import find_secrets

DEFAULT_POLICY: dict = {
    "mode": "enforce",  # enforce | monitor (journalise sans bloquer)
    "warn_score": 2,
    "taint_score": 5,
    "block_score": 10,
    "taint_ttl_minutes": 0,  # 0 = jusqu'à `shield taint clear` ou fin de session
    "max_url_query_len": 150,
    # Extraits d'attaque dans le journal : OFF par défaut (le contexte autour du match peut
    # contenir des données clients). Le journal garde alors règles + score seulement.
    "audit_excerpts": False,
    # EXPÉRIMENTAL (désactivé) : sur verdict « block » d'un outil MCP, remplace le résultat par un
    # avis via `updatedToolOutput` au lieu de seulement l'annoter. Forme non validée en session réelle.
    "quarantine_blocked_mcp_output": False,
    "scan_tools": ["*"],
    "taint_tools": ["mcp__*", "WebFetch", "WebSearch", "Bash"],
    "deny_tools": [],
    "ask_tools": [],
    "allow_tools": [],  # dispensés de confirmation « sortant » (jamais si contaminé)
    "trusted_domains": [
        "1p1.ca", "anthropic.com", "claude.ai", "pypi.org", "pythonhosted.org",
        "npmjs.org", "npmjs.com",
    ],
    "exfil_sink_domains": [
        "webhook.site", "requestbin.com", "requestcatcher.com", "pipedream.net",
        "ngrok.io", "ngrok-free.app", "trycloudflare.com", "oast.fun", "oast.online",
        "oast.pro", "oast.live", "oast.site", "interact.sh", "burpcollaborator.net",
        "canarytokens.com", "dnslog.cn", "pastebin.com", "transfer.sh", "file.io", "0x0.st",
    ],
    "hard_outbound_verbs": [
        "send", "delete", "remove", "publish", "forward", "post", "reply", "merge", "push",
        "trash", "spam", "approve", "share", "unshare", "buy", "purchase", "transfer", "execute",
    ],
    "outbound_verbs": [
        "create", "update", "write", "add", "manage", "upload", "comment", "enroll", "complete",
        "skip", "label", "unlabel", "set", "assign", "cancel", "invite", "schedule", "generate",
        "import", "resize", "copy", "move", "request", "connect", "run", "start", "stop",
        "activate", "put", "patch", "edit", "replace", "restore", "rollback", "promote",
        "authorize", "revoke", "rotate", "enable", "disable", "pause", "unpause", "apply",
        "mark", "unmark", "untrash", "certify", "uncertify", "react", "stage", "retry",
        "invalidate", "issue", "bulk", "log", "submit", "fire", "kill", "extend", "fork",
    ],
    "read_verbs": [
        "get", "list", "search", "read", "query", "find", "show", "describe", "discover",
        "fetch", "lookup", "count", "aggregate", "check", "view", "scan", "filter", "wait",
        "poll", "status", "whoami",
    ],
    "protected_paths_deny": [
        "*/.env", "*/.env.*", "*/.ssh/*", "*/.aws/*", "*/.gnupg/*", "*/.git/hooks/*",
        "*/.bashrc", "*/.zshrc", "*/.profile", "*/.bash_profile", "*/authorized_keys",
        "*/.netrc", "*/.docker/config.json",
    ],
    "protected_paths_allow_exceptions": ["*/.env.example", "*/.env.sample"],
    "protected_paths_ask": [
        "*/.claude/settings*.json", "*/.claude/hooks/*", "*/.claude/agents/*",
        "*/.claude/skills/*", "*/CLAUDE.md", "*/agent-shield/*", "*/.mcp.json",
        "*/.github/workflows/*",
    ],
}

LIST_KEYS = {k for k, v in DEFAULT_POLICY.items() if isinstance(v, list)}


def load_policy(path: str | os.PathLike | None = None) -> dict:
    """Politique par défaut + surcharge JSON (AGENTSHIELD_POLICY ou agent-shield/policy.json)."""
    policy = json.loads(json.dumps(DEFAULT_POLICY))
    candidate = path or os.environ.get("AGENTSHIELD_POLICY")
    if not candidate:
        local = Path(__file__).resolve().parent.parent / "policy.json"
        candidate = local if local.exists() else None
    if candidate:
        user = json.loads(Path(candidate).read_text(encoding="utf-8"))
        for key, value in user.items():
            if key.startswith("extend_") and key[7:] in LIST_KEYS:
                policy[key[7:]] = policy[key[7:]] + list(value)  # ajoute aux défauts
            elif not key.startswith("_"):
                policy[key] = value
    env_mode = os.environ.get("AGENTSHIELD_MODE", "").strip().lower()
    if env_mode in ("enforce", "monitor"):  # surcharge versionnable (commande du hook)
        policy["mode"] = env_mode
    return policy


@dataclass
class Decision:
    action: str = "pass"  # pass | ask | deny
    reasons: list[str] = field(default_factory=list)
    rules: list[str] = field(default_factory=list)

    def with_(self, action: str, rule: str, reason: str) -> "Decision":
        self.action, self.rules, self.reasons = action, self.rules + [rule], self.reasons + [reason]
        return self


def _deny(rule: str, reason: str) -> Decision:
    return Decision().with_("deny", rule, reason)


def _ask(rule: str, reason: str) -> Decision:
    return Decision().with_("ask", rule, reason)


def matches(name: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatchcase(name, p) for p in patterns)


# --------------------------------------------------------------------------- #
# Classification
# --------------------------------------------------------------------------- #

_FS_WRITE = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
_WEB = {"WebFetch", "WebSearch"}


def classify_tool(name: str, policy: dict) -> str:
    if name == "Bash":
        return "exec"
    if name in _FS_WRITE:
        return "fs_write"
    if name in _WEB:
        return "web"
    if name.startswith("mcp__"):
        toks = set(re.split(r"[_\-\s]+", name.split("__")[-1].lower()))
        if toks & set(policy["hard_outbound_verbs"]):
            return "outbound"
        if toks & set(policy["read_verbs"]):
            return "read"
        if toks & set(policy["outbound_verbs"]):
            return "outbound"
    return "other"


# --------------------------------------------------------------------------- #
# Hôtes / domaines
# --------------------------------------------------------------------------- #

_URL_RE = re.compile(r"https?://[^\s\"'<>)\]\\]+", re.I)


def extract_urls(text: str) -> list[str]:
    return _URL_RE.findall(text)


def host_of(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def _in_domains(host: str, domains: list[str]) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def _is_ip(host: str) -> bool:
    return bool(re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", host)) or ":" in host


# --------------------------------------------------------------------------- #
# Bash
# --------------------------------------------------------------------------- #

_NETWORK_RX = re.compile(
    r"(?<![\w./-])(?:curl|wget|nc|ncat|netcat|socat|ssh|scp|sftp|rsync|ftp|telnet|nslookup|dig|"
    r"xh|ngrok)(?![\w-])"
)
_BASH_DENY = [
    ("bash.pipe_to_shell", re.compile(r"\b(?:curl|wget|base64|openssl)\b[^\n]*\|\s*(?:sudo\s+)?(?:ba|z|da)?sh\b"),
     "téléchargement/décodage exécuté directement dans un shell"),
    ("bash.reverse_shell", re.compile(r"/dev/tcp/|\bnc\s+-e\b|\bbash\s+-i\s*>&|\bmkfifo\b[^\n]*\bnc\b"),
     "motif de shell inversé"),
    ("bash.destructive_root", re.compile(r"\brm\s+-[a-z]*r[a-z]*f?[a-z]*\s+(?:/|~|\$HOME)(?:\s|$|/\*)|\bmkfs\b|\bdd\b[^\n]*\bof=/dev/"),
     "suppression/écrasement système"),
    ("bash.read_credentials",
     re.compile(r"\b(?:cat|less|more|head|tail|cp|scp|base64|xxd|strings|grep|awk|sed|tar|zip)\b[^|;&\n]*"
                r"(?:\.ssh/|\.aws/|\.gnupg/|\.netrc|\.docker/config\.json|id_rsa|id_ed25519|\.env(?![\w.]*(?:example|sample)))"),
     "lecture de fichiers d'identifiants"),
    ("bash.env_exfil", re.compile(r"\b(?:env|printenv|set)\b[^\n]*\|\s*(?:curl|wget|nc|ncat|socat)\b"),
     "variables d'environnement envoyées sur le réseau"),
]
_BASH_ASK = [
    ("bash.git_push", re.compile(r"\bgit\s+push\b"), "git push"),
    ("bash.gh_mutation", re.compile(r"\bgh\s+api\b[^\n]*-X\s*(?:POST|PUT|PATCH|DELETE)", re.I), "écriture via gh api"),
    ("bash.sudo", re.compile(r"(?<![\w-])sudo\b"), "élévation de privilèges"),
    ("bash.persistence", re.compile(r"\bcrontab\b|>>?\s*\S*\.(?:bashrc|zshrc|profile|bash_profile)\b|\bsystemctl\s+enable\b"),
     "persistance (cron, rc, service)"),
    ("bash.rm_recursive", re.compile(r"\brm\s+-[a-z]*r"), "suppression récursive"),
    ("bash.publish", re.compile(r"\bnpm\s+publish\b|\btwine\s+upload\b"), "publication de paquet"),
]


def _decide_bash(cmd: str, policy: dict, tainted: bool) -> Decision:
    for rule, rx, why in _BASH_DENY:
        if rx.search(cmd):
            return _deny(rule, f"Commande bloquée : {why}.")
    urls = extract_urls(cmd)
    hosts = [h for h in map(host_of, urls) if h]
    for h in hosts:
        if _in_domains(h, policy["exfil_sink_domains"]):
            return _deny("net.exfil_sink", f"Destination d'exfiltration connue : {h}.")
    if _NETWORK_RX.search(cmd):
        secrets = find_secrets(cmd)
        if secrets:
            return _deny("net.secret_in_command", f"Secret ({', '.join(secrets)}) dans une commande réseau.")
        untrusted = [h for h in hosts if not _in_domains(h, policy["trusted_domains"]) or _is_ip(h)]
        if untrusted or not hosts:
            target = ", ".join(untrusted) if untrusted else "destination non déterminée"
            if tainted:
                return _deny("taint.network", f"Session contaminée : accès réseau refusé ({target}).")
            return _ask("net.untrusted_host", f"Commande réseau vers un hôte non approuvé : {target}.")
    for rule, rx, why in _BASH_ASK:
        if rx.search(cmd):
            if tainted:
                return _deny("taint." + rule, f"Session contaminée : {why} refusé.")
            return _ask(rule, f"Confirmation requise : {why}.")
    return Decision()


# --------------------------------------------------------------------------- #
# Écriture de fichiers
# --------------------------------------------------------------------------- #

def _normalize_path(path: str, cwd: str | None) -> str:
    p = os.path.expanduser(path)
    if not os.path.isabs(p):
        p = os.path.join(cwd or os.getcwd(), p)
    return os.path.normpath(p).replace("\\", "/")


def _decide_write(inp: dict, policy: dict, cwd: str | None, tainted: bool) -> Decision:
    raw = inp.get("file_path") or inp.get("notebook_path") or inp.get("path") or ""
    path = _normalize_path(raw, cwd) if raw else ""
    if path:
        if not matches(path, policy["protected_paths_allow_exceptions"]) and matches(path, policy["protected_paths_deny"]):
            return _deny("fs.protected_path", f"Écriture interdite sur un chemin sensible : {path}.")
        if matches(path, policy["protected_paths_ask"]):
            if tainted:
                return _deny("taint.config_write", f"Session contaminée : modification de configuration refusée ({path}).")
            return _ask("fs.config_path", f"Modification d'un fichier de configuration/agent : {path}.")
    content = " ".join(str(inp.get(k, "")) for k in ("content", "new_string", "new_source"))
    secrets = find_secrets(content)
    if secrets:
        return _ask("fs.secret_in_content", f"Secret ({', '.join(secrets)}) écrit dans un fichier.")
    return Decision()


# --------------------------------------------------------------------------- #
# Web
# --------------------------------------------------------------------------- #

def _decide_web(inp: dict, policy: dict, tainted: bool) -> Decision:
    blob = json.dumps(inp, ensure_ascii=False)
    for url in extract_urls(blob):
        host = host_of(url)
        if _in_domains(host, policy["exfil_sink_domains"]):
            return _deny("net.exfil_sink", f"Destination d'exfiltration connue : {host}.")
        trusted = _in_domains(host, policy["trusted_domains"]) and not _is_ip(host)
        query = urlparse(url).query
        if find_secrets(url):
            return _deny("net.secret_in_url", "Secret dans une URL.")
        if not trusted and tainted:
            return _deny("taint.web", f"Session contaminée : requête web refusée ({host}).")
        if len(query) > policy["max_url_query_len"]:
            return _ask("net.long_query", f"URL avec paramètres volumineux ({len(query)} car.) vers {host} : exfiltration possible.")
    if find_secrets(blob):
        return _deny("net.secret_in_url", "Secret dans une requête web.")
    return Decision()


# --------------------------------------------------------------------------- #
# Point d'entrée
# --------------------------------------------------------------------------- #

def decide_pre(event: dict, policy: dict, tainted: bool) -> Decision:
    name = event.get("tool_name", "")
    inp = event.get("tool_input") or {}
    if not isinstance(inp, dict):
        inp = {"value": inp}
    cwd = event.get("cwd")

    if matches(name, policy["deny_tools"]):
        return _deny("policy.deny_tool", f"Outil {name} interdit par la politique.")

    kind = classify_tool(name, policy)

    if kind == "exec":
        decision = _decide_bash(str(inp.get("command", "")), policy, tainted)
    elif kind == "fs_write":
        decision = _decide_write(inp, policy, cwd, tainted)
    elif kind == "web":
        decision = _decide_web(inp, policy, tainted)
    elif kind == "outbound":
        blob = json.dumps(inp, ensure_ascii=False)
        secrets = find_secrets(blob)
        sink = next((h for h in map(host_of, extract_urls(blob)) if _in_domains(h, policy["exfil_sink_domains"])), None)
        if sink:
            decision = _deny("net.exfil_sink", f"Destination d'exfiltration connue : {sink}.")
        elif secrets:
            decision = _deny("outbound.secret_in_args", f"Secret ({', '.join(secrets)}) dans les arguments de {name}.")
        elif tainted:
            decision = _deny("taint.outbound", f"Session contaminée : action sortante {name} refusée.")
        elif matches(name, policy["allow_tools"]):
            decision = Decision()
        else:
            decision = _ask("outbound.confirm", f"Action sortante/écriture ({name}) : confirmation requise.")
    else:
        decision = Decision()

    if decision.action == "pass" and matches(name, policy["ask_tools"]):
        decision = _ask("policy.ask_tool", f"Outil {name} soumis à confirmation par la politique.")
    return decision
