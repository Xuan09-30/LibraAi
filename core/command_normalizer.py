import re
from typing import Mapping, Any, Optional

WAKE_PREFIXES = ("hey libra", "ok libra", "okay libra", "libra")
POLITE_PREFIXES = (
    "please",
    "can you",
    "could you",
    "would you",
    "will you",
    "i want you to",
    "go ahead and",
    "just",
)
POLITE_SUFFIXES = ("please", "for me", "thanks", "thank you")

OPEN_VERBS = ("open", "launch", "start", "run", "play")
MAX_TARGET_WORDS = 4

COMPOUND_SIGNALS = (
    " and ",
    " then ",
    " but ",
    " because ",
    " so ",
    " that ",
    " when ",
    " while ",
    " if ",
)

PRONOUN_FILLERS = frozenset({"it", "this", "that", "something", "anything"})

_LEADING_PHRASES = tuple(sorted(WAKE_PREFIXES + POLITE_PREFIXES, key=len, reverse=True))
_TRAILING_PHRASES = tuple(sorted(POLITE_SUFFIXES, key=len, reverse=True))
_PUNCT_CHARS = " \t\r\n, .!?"


def strip_command_prefixes(text: str) -> str:
    """
    Lowercases, trims whitespace and leading/trailing punctuation (', . ! ?'),
    then repeatedly strips leading wake and polite phrases until none remain.
    Strips trailing polite suffixes the same way and collapses internal whitespace.
    Idempotent: strip_command_prefixes(strip_command_prefixes(x)) == strip_command_prefixes(x).
    """
    if not text:
        return ""

    s = text.lower().strip(_PUNCT_CHARS)

    changed = True
    while changed:
        changed = False
        s = s.strip(_PUNCT_CHARS)
        if not s:
            break

        # Check leading wake and polite prefixes
        for p in _LEADING_PHRASES:
            if s == p:
                s = ""
                changed = True
                break
            elif s.startswith(p) and len(s) > len(p) and s[len(p)] in _PUNCT_CHARS:
                s = s[len(p):].strip(_PUNCT_CHARS)
                changed = True
                break

        # Check trailing polite suffixes
        for suf in _TRAILING_PHRASES:
            if s == suf:
                s = ""
                changed = True
                break
            elif s.endswith(suf) and len(s) > len(suf) and s[-len(suf) - 1] in _PUNCT_CHARS:
                s = s[:-len(suf)].strip(_PUNCT_CHARS)
                changed = True
                break

    # Collapse internal whitespace and do a final trim of punctuation
    s = re.sub(r"\s+", " ", s).strip(_PUNCT_CHARS)
    return s


def match_open_app_command(text: str) -> Optional[str]:
    """
    Returns the cleaned target phrase, or None if the utterance is not a pure open/play command.
    Anchored to start of normalized utterance with OPEN_VERBS.
    """
    if not text:
        return None

    # Fall through if original utterance contains question mark
    if "?" in text:
        return None

    normalized = strip_command_prefixes(text)
    if not normalized:
        return None

    verbs_pattern = "|".join(re.escape(v) for v in OPEN_VERBS)
    pattern = rf"^(?:{verbs_pattern})\s+(?P<target>.+)$"
    m = re.match(pattern, normalized)
    if not m:
        return None

    target = m.group("target").strip()
    if not target:
        return None

    # Strip leading article or possessive ('the', 'a', 'my')
    target = re.sub(r"^(?:the|a|my)(?:\s+|$)", "", target).strip()
    if not target:
        return None

    # Fall through if target contains question mark or compound signals
    if "?" in target:
        return None

    for sig in COMPOUND_SIGNALS:
        if sig in target:
            return None

    words = target.split()
    if not words or len(words) > MAX_TARGET_WORDS:
        return None

    # Fall through if target begins with a pronoun or filler
    if words[0] in PRONOUN_FILLERS:
        return None

    return target


def _normalize_name(name: str) -> str:
    s = name.lower().strip()
    if s.endswith(".exe"):
        s = s[:-4].strip()
    return s


def resolve_app_target(target: str, known_apps: Mapping[str, Any]) -> Optional[str]:
    """
    Returns the matching key from known_apps, or None.
    Matches in order:
      1. Exact match on app key or alias in known_apps.
      2. Unique prefix match (target is a prefix of exactly one app key).
    Never matches as a mid-word substring.
    """
    if not target or not known_apps:
        return None

    norm_target = _normalize_name(target)
    if not norm_target:
        return None

    # 1. Exact match on app key or alias
    for key, val in known_apps.items():
        if _normalize_name(key) == norm_target:
            return key

        # Check aliases if val is dict or sequence
        if isinstance(val, dict):
            aliases = val.get("aliases") or val.get("alias") or []
            if isinstance(aliases, (list, tuple, set)):
                for a in aliases:
                    if _normalize_name(str(a)) == norm_target:
                        return key
        elif isinstance(val, (list, tuple, set)):
            for a in val:
                if _normalize_name(str(a)) == norm_target:
                    return key

    # 2. Unique prefix match on app keys
    prefix_matches = [
        key for key in known_apps.keys()
        if _normalize_name(key).startswith(norm_target)
    ]
    if len(prefix_matches) == 1:
        return prefix_matches[0]

    return None
