"""Safety guards: destructive-label deny-list, dangerous hotkeys, and untrusted text cleanup."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Sequence

# Case-insensitive regexes matching destructive or irreversible UI actions (EN + RU).
# Word boundaries prevent false positives on words like "SendTo" -> wait, SendTo IS risky;
# safe words like "reset_zoom" are handled via exact allow_labels if a caller opts in.
DEFAULT_DESTRUCTIVE_PATTERNS: tuple[tuple[str, str], ...] = (
    ("delete", r"(?<!\w)(?:delete|del|erase|purge|wipe|destroy|shred)(?!\w)"),
    ("remove", r"(?<!\w)(?:remove|uninstall|revoke|drop|truncate)(?!\w)"),
    ("format", r"(?<!\w)(?:format|reformat)(?!\w)"),
    ("discard", r"(?<!\w)(?:discard|don['\u2019]t\s+save|do\s+not\s+save|unsaved\s+close)(?!\w)"),
    ("reset", r"(?<!\w)(?:reset|factory\s+reset|clear\s+all|clear\s+history|empty\s+trash)(?!\w)"),
    ("send_submit", r"(?<!\w)(?:send|submit|publish|deploy|post|broadcast)(?!\w)"),
    ("payment", r"(?<!\w)(?:pay|purchase|buy|checkout|transfer|charge|order\s+now)(?!\w)"),
    ("terminate", r"(?<!\w)(?:terminate|kill|force\s+close|end\s+task|end\s+process)(?!\w)"),
    ("exit_logout", r"(?<!\w)(?:exit|quit|close\s+all|close\s+window|sign\s+out|log\s+out|logout)(?!\w)"),
    ("power", r"(?<!\w)(?:shut\s*down|shutdown|restart|reboot|power\s+off)(?!\w)"),
    # Russian UI equivalents
    ("delete_ru", r"(?<!\w)(?:удалить|удаление|стереть|уничтожить|очистить\s+вс[её])(?!\w)"),
    ("remove_ru", r"(?<!\w)(?:убрать|деинсталлировать|удалить\s+программу|сброс|сбросить)(?!\w)"),
    ("format_ru", r"(?<!\w)(?:форматировать|отформатировать)(?!\w)"),
    ("discard_ru", r"(?<!\w)(?:не\s+сохранять|без\s+сохранения|отменить\s+изменения)(?!\w)"),
    ("send_ru", r"(?<!\w)(?:отправить|опубликовать|развернуть)(?!\w)"),
    ("payment_ru", r"(?<!\w)(?:оплатить|купить|покупка|перевести|оформить\s+заказ)(?!\w)"),
    ("exit_ru", r"(?<!\w)(?:выход|выйти|завершить|закрыть\s+вс[её]|закрыть\s+окно)(?!\w)"),
    ("power_ru", r"(?<!\w)(?:выключить|завершение\s+работы|перезагрузить|перезагрузка)(?!\w)"),
)

# Hotkeys considered destructive or session-terminating by default.
DANGEROUS_HOTKEYS: frozenset[str] = frozenset(
    {
        "alt+f4",
        "ctrl+alt+delete",
        "ctrl+alt+del",
        "ctrl+shift+delete",
        "ctrl+shift+del",
        "shift+delete",
        "shift+del",
        "ctrl+q",
        "ctrl+shift+q",
    }
)

_COMPILED_DEFAULT: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (name, re.compile(pattern, re.IGNORECASE | re.UNICODE))
    for name, pattern in DEFAULT_DESTRUCTIVE_PATTERNS
)

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_ACCELERATOR_SEPARATOR_RE = re.compile(r"\t.*$")
_WIN_USER_PATH_RE = re.compile(r"^[A-Za-z]:([\\/])Users\1[^\\/]+(?=\1|$)", re.IGNORECASE)
_POSIX_USER_PATH_RE = re.compile(r"^/(?:Users|home)/[^/]+(?=/|$)")


def redact_user_path(path: str | None) -> str:
    """Replace per-user home prefixes (e.g. C:\\Users\\alice\\, /home/alice/) with neutral placeholders."""
    if not path:
        return ""
    s = str(path)
    m_win = _WIN_USER_PATH_RE.match(s)
    if m_win:
        return "%USERPROFILE%" + s[m_win.end() :]
    m_posix = _POSIX_USER_PATH_RE.match(s)
    if m_posix:
        return "~" + s[m_posix.end() :]
    return s


@dataclass(frozen=True)
class SafetyVerdict:
    """Result of checking a UI label or hotkey against the deny-list."""

    destructive: bool
    reason: str = ""
    matched_rule: str = ""


def sanitize_untrusted_text(value: str | None, max_len: int = 512) -> str:
    """Clean UIA/window text treated as untrusted data (strip control chars, bound length)."""
    if not value:
        return ""
    cleaned = _CONTROL_CHARS_RE.sub("", str(value))
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len]
    return cleaned


def _label_for_matching(label: str) -> str:
    # Strip trailing shortcut column and mnemonic '&', keep words intact.
    base = _ACCELERATOR_SEPARATOR_RE.sub("", label or "")
    base = base.replace("&&", "\x00").replace("&", "").replace("\x00", "&")
    base = re.sub(r"[\u2026.]+$", "", base.strip())
    return base.strip()


def check_destructive_label(
    label: str,
    *,
    extra_deny_patterns: Sequence[str] = (),
    allow_labels: Iterable[str] = (),
) -> SafetyVerdict:
    """Return SafetyVerdict describing whether a UI label matches the destructive deny-list."""
    cleaned = _label_for_matching(label)
    if not cleaned:
        return SafetyVerdict(destructive=False)

    allow_set = {_label_for_matching(a).lower() for a in allow_labels if a}
    if cleaned.lower() in allow_set:
        return SafetyVerdict(destructive=False)

    for rule_name, regex in _COMPILED_DEFAULT:
        if regex.search(cleaned):
            return SafetyVerdict(
                destructive=True,
                reason=f"matches destructive deny-list rule '{rule_name}'",
                matched_rule=rule_name,
            )

    for idx, pat in enumerate(extra_deny_patterns):
        if re.search(pat, cleaned, re.IGNORECASE | re.UNICODE):
            rule_name = f"custom_{idx}"
            return SafetyVerdict(
                destructive=True,
                reason=f"matches custom deny-list pattern '{pat}'",
                matched_rule=rule_name,
            )

    return SafetyVerdict(destructive=False)


def normalize_combo_for_safety(combo: str) -> str:
    """Lowercase canonical hotkey combo for deny-list checks."""
    parts = [p.strip().lower() for p in (combo or "").split("+") if p.strip()]
    aliases = {
        "control": "ctrl",
        "ctl": "ctrl",
        "menu": "alt",
        "windows": "win",
        "super": "win",
        "delete": "delete",
        "del": "del",
    }
    norm = [aliases.get(p, p) for p in parts]
    modifiers = []
    keys = []
    mod_order = {"ctrl": 0, "alt": 1, "shift": 2, "win": 3}
    for token in norm:
        if token in mod_order:
            if token not in modifiers:
                modifiers.append(token)
        else:
            keys.append(token)
    modifiers.sort(key=lambda m: mod_order[m])
    return "+".join(modifiers + keys)


def check_dangerous_hotkey(combo: str) -> SafetyVerdict:
    """Check whether a hotkey combo is in the destructive/session-terminating deny-list."""
    norm = normalize_combo_for_safety(combo)
    if norm in DANGEROUS_HOTKEYS:
        return SafetyVerdict(
            destructive=True,
            reason=f"hotkey '{combo}' is classified as high-risk/destructive",
            matched_rule=f"hotkey:{norm}",
        )
    return SafetyVerdict(destructive=False)
