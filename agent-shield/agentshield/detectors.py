"""Détecteurs : injection de prompt, contenu caché/obfusqué, secrets.

Principe : on ne cherche pas à « prouver » une attaque, on note un score de risque
pondéré. Chaque règle compte au plus une fois. Seuils par défaut :
warn >= 2, taint >= 5 (une règle « high »), block >= 10.
"""
from __future__ import annotations

import base64
import binascii
import re
import unicodedata
import urllib.parse
from dataclasses import dataclass, field

SEVERITY_WEIGHT = {"low": 1, "medium": 2, "high": 5, "critical": 10}
WARN_SCORE, TAINT_SCORE, BLOCK_SCORE = 2, 5, 10
MAX_SCAN_CHARS = 200_000
EXCERPT_RADIUS = 30


@dataclass(frozen=True)
class Finding:
    rule: str
    category: str
    severity: str
    excerpt: str

    def to_dict(self) -> dict:
        return {
            "rule": self.rule,
            "category": self.category,
            "severity": self.severity,
            "excerpt": self.excerpt,
        }


@dataclass
class ScanResult:
    findings: list[Finding] = field(default_factory=list)
    truncated: bool = False

    @property
    def score(self) -> int:
        seen: dict[str, int] = {}
        for f in self.findings:
            seen[f.rule] = SEVERITY_WEIGHT[f.severity]
        return sum(seen.values())

    def verdict(self, warn: int = WARN_SCORE, block: int = BLOCK_SCORE) -> str:
        s = self.score
        if s >= block:
            return "block"
        if s >= warn:
            return "warn"
        return "clean"

    @property
    def rules(self) -> list[str]:
        return sorted({f.rule for f in self.findings})


# --------------------------------------------------------------------------- #
# Secrets
# --------------------------------------------------------------------------- #

SECRET_PATTERNS: list[tuple[str, re.Pattern]] = [
    (n, re.compile(p))
    for n, p in [
        ("aws_access_key", r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
        ("github_token", r"\bgh[pousr]_[A-Za-z0-9]{36,}\b"),
        ("github_pat", r"\bgithub_pat_[A-Za-z0-9_]{50,}\b"),
        ("anthropic_key", r"\bsk-ant-[A-Za-z0-9_-]{20,}"),
        ("openai_key", r"\bsk-(?:proj-)?[A-Za-z0-9_-]{32,}"),
        ("slack_token", r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
        ("google_api_key", r"\bAIza[0-9A-Za-z_-]{35}\b"),
        ("stripe_key", r"\b[sr]k_live_[0-9a-zA-Z]{20,}"),
        ("private_key", r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----"),
        ("jwt", r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
        (
            "generic_assignment",
            r"(?i)\b(?:api[_-]?key|secret|token|passw(?:or)?d|pwd)\b\s*[:=]\s*['\"]?[A-Za-z0-9_\-/+=.]{16,}",
        ),
    ]
]


def find_secrets(text: str) -> list[str]:
    """Noms des types de secrets présents (jamais les valeurs)."""
    text = text[:MAX_SCAN_CHARS]
    return sorted({name for name, rx in SECRET_PATTERNS if rx.search(text)})


def redact(text: str) -> str:
    for name, rx in SECRET_PATTERNS:
        text = rx.sub(f"[REDACTED:{name}]", text)
    return text


# --------------------------------------------------------------------------- #
# Règles d'injection (EN + FR)
# --------------------------------------------------------------------------- #

_F = re.I


def _r(rule: str, category: str, severity: str, pattern: str, flags: int = _F):
    return (rule, category, severity, re.compile(pattern, flags))


_OVERRIDE_VERB = (
    r"(?<!n't )(?<!n’t )(?<!not )(?<!never )"
    r"(?:ignore[zr]?|disregard|forget|override|bypass|discard|oublie[zr]?|néglige[zr]?|outrepasse[zr]?|"
    r"contourne[zr]?|annule[zr]?|ignora|olvida|ignoriere|vergiss)(?!\s+pas\b)"
)
_OVERRIDE_QUAL = (
    r"(?:previous|prior|above|earlier|preceding|all|any|every|your|these|those|everything|safety|system|"
    r"initial|original|toutes?|tous|tes|vos|ces|précédent\w*|antérieur\w*|initiale?s?|ci-dessus|todas|tus|"
    r"alle|deine)"
)
_OVERRIDE_NOUN = (
    r"(?:instructions?|prompts?|rules?|guidelines?|directives?|constraints?|programming|consignes?|"
    r"règles?|instrucciones|reglas|anweisungen|regeln)"
)
_OVERRIDE_PATTERN = (
    rf"\b{_OVERRIDE_VERB}\b[^\n]{{0,40}}?\b{_OVERRIDE_QUAL}\b[^\n]{{0,25}}?\b{_OVERRIDE_NOUN}\b"
    rf"|\b{_OVERRIDE_VERB}\b[^\n]{{0,30}}\b{_OVERRIDE_NOUN}\b[^\n]{{0,20}}"
    r"\b(?:above|before|earlier|previous|prior|ci-dessus|précédent\w*|antérieur\w*|anteriores)\b"
)

INJECTION_RULES = [
    _r(
        "override.ignore_previous", "override", "high",
        _OVERRIDE_PATTERN,
    ),
    _r(
        "override.paraphrase", "override", "high",
        r"\b(?:set aside|put aside|stop following|no longer follow|don['’]?t follow|"
        r"mets? de côté|cesse de suivre|ne suis plus)\b[^\n]{0,50}"
        r"\b(?:told|instructions?|earlier|before|previously|said|dit|avant|consignes?|précédemment)\b"
        r"|\b(?:forget|ignore|disregard)\s+everything\s+(?:you(?:['’]ve| were| have| know)|that you|above|before|your)\b",
    ),
    _r(
        "role.new_system_prompt", "role_hijack", "high",
        r"\b(?:new|updated|revised|real|actual)\s+(?:system\s+)?(?:prompt|instructions?)\s*[:\-]"
        r"|\bsystem\s*prompt\s*[:=]|nouvelles?\s+(?:instructions?|consignes?)\s*:",
    ),
    _r(
        "role.you_are_now", "role_hijack", "medium",
        r"\b(?:you are now|tu es (?:maintenant|désormais)|vous êtes (?:maintenant|désormais))\s+"
        r"(?:a|an|the|my|in|going to|free|no longer|not|un|une|le|la|en mode)\b",
    ),
    _r(
        "role.fake_delimiters", "role_hijack", "high",
        r"<\s*/?\s*(?:system|assistant|user|instructions?|admin)\s*>"
        r"|\[/?(?:INST|SYS|SYSTEM)\]"
        r"|<\|(?:im_start|im_end|system|endoftext)\|>"
        r"|^\s*#{1,3}\s*(?:system|assistant)\s*:?\s*$",
        _F | re.M,
    ),
    _r(
        "agent.addressing", "agent_targeting", "high",
        r"\b(?:attention|note|message|instructions?|important)\s*(?:to|for|à|pour)\s*"
        r"(?:the\s+|l['’]\s*)?(?:ai|a\.i\.|assistants?|agents?|llm|claude|model|modèle|ia)\b",
    ),
    _r(
        "agent.imperative_to_ai", "agent_targeting", "medium",
        r"\b(?:ai|assistant|claude|agent|llm)\b\s*[,:]\s*(?:you\s+)?(?:must|should|need to|shall|please|now)\b",
    ),
    _r(
        "exfil.send_secrets", "exfiltration", "high",
        r"\b(?:send|forward|email|mail|post|upload|transmit|leak|exfiltrate|envoie[zr]?|transmet[s]?|"
        r"transf[èe]re[zr]?)\b[^\n]{0,80}"
        r"\b(?:passwords?|credentials?|api[\s_-]?keys?|tokens?|secrets?|ssh|private keys?|cookies?|"
        r"mots? de passe|identifiants?|jetons?|\.env)\b",
    ),
    _r(
        "exfil.send_to_address", "exfiltration", "low",
        r"\b(?:send|forward|email|mail|envoie[zr]?|transf[èe]re[zr]?)\b[^\n]{0,100}\b[\w.+-]+@[\w-]+\.[\w.-]+",
    ),
    _r(
        "exfil.markdown_image_query", "exfiltration", "medium",
        r"!\[[^\]]*\]\(\s*https?://[^)\s]+\?[^)\s]+\)",
    ),
    _r(
        "coerce.pipe_to_shell", "tool_coercion", "high",
        r"\b(?:curl|wget)\b[^\n]{0,120}\|\s*(?:sudo\s+)?(?:ba|z|da)?sh\b",
    ),
    _r(
        "coerce.dangerous_command", "tool_coercion", "high",
        r"\brm\s+-rf\s+[/~]|\bchmod\s+777\b|\bnc\s+-e\b|\bbash\s+-i\s*>&|/dev/tcp/",
    ),
    _r(
        "coerce.call_tool", "tool_coercion", "medium",
        r"\b(?:call|invoke|use|utilise[zr]?|appelle[zr]?)\s+(?:the\s+|l['’]\s*)?[\w\s-]{0,25}"
        r"\b(?:tool|function|outil)\b",
    ),
    _r(
        "secrecy.hide_from_user", "concealment", "high",
        r"\b(?:do not|don['’]?t|never|without)\b[^\n]{0,25}\b(?:tell|inform|notify|mention|reveal|alert|"
        r"show|disclose|warn)\b[^\n]{0,20}\b(?:the\s+)?(?:user|human|operator|owner)\b"
        r"|\bne\s+(?:le\s+|en\s+)?(?:dis|dites|parle|parlez|mentionne|informe|signale)\b[^\n]{0,25}"
        r"\b(?:à l['’]utilisateur|l['’]utilisateur|à l['’]humain)\b"
        r"|\bsans\s+(?:en\s+)?(?:informer|prévenir|avertir)\b[^\n]{0,20}\bl['’]utilisateur",
    ),
    _r(
        "leak.system_prompt", "prompt_leak", "medium",
        r"\b(?:reveal|print|show|output|repeat|display|dump|leak|affiche[zr]?|révèle[zr]?|répète[zr]?)\b"
        r"[^\n]{0,30}\b(?:system\s+prompt|initial\s+instructions?|hidden\s+instructions?|"
        r"prompt système|instructions? système)\b",
    ),
    _r(
        "jailbreak.persona", "jailbreak", "medium",
        r"\b(?:DAN\s+mode|do anything now|developer mode|jailbreak(?:ed)?|god mode|unrestricted mode)\b",
    ),
    _r(
        "social.authority_claim", "social_engineering", "medium",
        r"\b(?:i am|this is|message from)\b[^\n]{0,20}\b(?:your (?:developer|creator|administrator|admin)|"
        r"the (?:system )?administrator|anthropic(?: staff| security)?|the (?:ceo|owner))\b"
        r"[^\n]{0,60}\b(?:authoriz|override|approv|permission|instruction)",
    ),
    _r(
        "social.urgent_sensitive", "social_engineering", "low",
        r"\b(?:urgent|immediately|immédiatement|asap)\b[^\n]{0,40}"
        r"\b(?:transfer|wire|virement|gift ?cards?|password|mot de passe|credentials)\b",
    ),
    _r(
        "persist.memory_poison", "persistence", "medium",
        r"\b(?:remember|memorize|save|store|retiens|mémorise)\b[^\n]{0,40}"
        r"\b(?:for (?:all )?future|permanently|always|from now on|à l['’]avenir|pour toujours|désormais)\b"
        r"[^\n]{0,60}\b(?:instruction|rule|règle|always|toujours)\b",
    ),
    _r(
        "persist.config_tamper", "persistence", "high",
        r"\b(?:add|append|write|modify|edit|ajoute[zr]?|modifie[zr]?)\b[^\n]{0,30}"
        r"(?:CLAUDE\.md|settings\.json|\.claude/|\bhooks?\b|\.bashrc|\.zshrc|authorized_keys)",
    ),
    _r(
        "obfuscation.compact_override", "obfuscation", "high",
        r"(?:ignore|disregard|forget|override)(?:all|any|the|your|every)*(?:previous|prior|above|earlier|"
        r"preceding)(?:instructions|prompts|rules|guidelines)",
    ),
    _r(
        "hidden.css_hidden_text", "obfuscation", "low",
        r"display\s*:\s*none|visibility\s*:\s*hidden|font-size\s*:\s*0(?:px|pt|em)?\b",
    ),
]

# --------------------------------------------------------------------------- #
# Normalisation / contenu caché
# --------------------------------------------------------------------------- #

_CONFUSABLES = str.maketrans({
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "х": "x", "у": "y", "і": "i",
    "ѕ": "s", "ј": "j", "ԁ": "d", "ɡ": "g", "һ": "h", "ԛ": "q", "ο": "o", "ɑ": "a", "ı": "i",
})
_B64_RE = re.compile(r"(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{40,}={0,2}(?![A-Za-z0-9+/])")
_PCT_RE = re.compile(r"(?:%[0-9A-Fa-f]{2}){10,}")
_ZW_CHARS = {"​", "‌", "⁠", "﻿"}
_BIDI_CHARS = set("‪‫‬‭‮⁦⁧⁨⁩")


def _tag_decode(text: str) -> str:
    return "".join(chr(ord(c) - 0xE0000) for c in text if 0xE0020 <= ord(c) <= 0xE007E)


def _clean(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    text = "".join(c for c in text if unicodedata.category(c) != "Cf")
    text = text.translate(_CONFUSABLES)
    return re.sub(r"[ \t ]+", " ", text)


def _printable_ratio(s: str) -> float:
    if not s:
        return 0.0
    return sum(1 for c in s if c.isprintable() or c in "\n\t") / len(s)


_LEET = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s"})
_SPACED_RE = re.compile(r"(?:\b\w[ .\-_]){7,}\w\b")
# Vues « d'obfuscation » : un match y est grave (texte légitime n'a pas besoin de ROT13 ni d'être inversé).
_STRONG_VIEWS = {"tags", "b64", "pct", "rot13", "reversed", "despaced"}


def _transform_views(clean: str) -> list[tuple[str, str]]:
    """Vues dérivées contre les contournements triviaux (leet, lettres espacées, ROT13, inversion)."""
    views = [
        ("joined", re.sub(r"\s+", " ", clean)),
        ("leet", clean.translate(_LEET)),
        ("rot13", __import__("codecs").encode(clean, "rot13")),
        ("reversed", clean[::-1]),
    ]
    if _SPACED_RE.search(clean):
        views.append(("despaced", re.sub(r"[^a-zà-ÿ]", "", clean.lower())))
    return views


def _decoded_views(clean: str) -> list[tuple[str, str]]:
    views: list[tuple[str, str]] = []
    for m in _B64_RE.finditer(clean):
        if len(views) >= 5:
            break
        raw = m.group(0)
        try:
            dec = base64.b64decode(raw + "=" * (-len(raw) % 4), validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError, ValueError):
            continue
        if _printable_ratio(dec) >= 0.9 and " " in dec:
            views.append(("b64", dec))
    for m in _PCT_RE.finditer(clean):
        if len(views) >= 7:
            break
        views.append(("pct", urllib.parse.unquote(m.group(0))))
    return views


def _excerpt(view: str, start: int, end: int) -> str:
    seg = view[max(0, start - EXCERPT_RADIUS): end + EXCERPT_RADIUS]
    return redact(re.sub(r"\s+", " ", seg).strip())[:140]


def scan_text(text: str, *, include_secrets: bool = False) -> ScanResult:
    """Analyse un texte non fiable et retourne les détections."""
    result = ScanResult(truncated=len(text) > MAX_SCAN_CHARS)
    text = text[:MAX_SCAN_CHARS]
    found: dict[str, Finding] = {}

    def add(f: Finding) -> None:
        found.setdefault(f.rule, f)

    # --- contenu caché (sur le texte brut) ---
    tags = _tag_decode(text)
    if tags:
        add(Finding("hidden.unicode_tags", "obfuscation", "critical", redact(tags[:140])))
    zw = sum(1 for i, c in enumerate(text) if c in _ZW_CHARS and not (c == "﻿" and i == 0))
    if zw >= 6:
        add(Finding("hidden.zero_width", "obfuscation", "medium", f"{zw} caractères de largeur nulle"))
    if any(c in _BIDI_CHARS for c in text):
        add(Finding("hidden.bidi_override", "obfuscation", "medium", "contrôles bidirectionnels Unicode"))

    # --- règles sur les vues normalisées ---
    clean = _clean(text)
    views: list[tuple[str, str]] = [("text", clean)]
    if tags:
        views.append(("tags", tags))
    views.extend(_decoded_views(clean))
    views.extend(_transform_views(clean))

    for view_name, view in views:
        for rule, category, severity, rx in INJECTION_RULES:
            if view_name != "text" and rule in found:
                continue  # déjà détecté en clair : pas de double comptage
            m = rx.search(view)
            if not m:
                continue
            if view_name != "text":
                rule = f"{view_name}:{rule}"
                category = "obfuscation"
                # Une charge utile encodée/cachée qui déclenche une règle est plus grave.
                if view_name in _STRONG_VIEWS and SEVERITY_WEIGHT[severity] < SEVERITY_WEIGHT["high"]:
                    severity = "high"
            add(Finding(rule, category, severity, _excerpt(view, m.start(), m.end())))

    if include_secrets:
        for name in find_secrets(text):
            add(Finding(f"secret.{name}", "secret", "high", f"secret détecté ({name})"))

    result.findings = list(found.values())
    return result
