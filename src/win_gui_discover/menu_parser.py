"""Menu label, UIA AccessKey, and AcceleratorKey parser/normalizer."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

_MODIFIER_ALIASES = {
    "ctrl": "Ctrl",
    "control": "Ctrl",
    "ctl": "Ctrl",
    "strg": "Ctrl",
    "alt": "Alt",
    "menu": "Alt",
    "shift": "Shift",
    "shft": "Shift",
    "win": "Win",
    "windows": "Win",
    "meta": "Win",
    "super": "Win",
}

_KEY_ALIASES = {
    "esc": "Esc",
    "escape": "Esc",
    "enter": "Enter",
    "return": "Enter",
    "ret": "Enter",
    "tab": "Tab",
    "space": "Space",
    "spacebar": "Space",
    "backspace": "Backspace",
    "bksp": "Backspace",
    "bs": "Backspace",
    "del": "Delete",
    "delete": "Delete",
    "ins": "Insert",
    "insert": "Insert",
    "pgup": "PageUp",
    "pageup": "PageUp",
    "page up": "PageUp",
    "pgdn": "PageDown",
    "pagedown": "PageDown",
    "page down": "PageDown",
    "home": "Home",
    "end": "End",
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
    "plus": "+",
    "add": "+",
    "minus": "-",
    "subtract": "-",
    "hyphen": "-",
    "equal": "=",
    "equals": "=",
    "comma": ",",
    "period": ".",
    "slash": "/",
    "backslash": "\\",
    "semicolon": ";",
    "quote": "'",
    "prtsc": "PrintScreen",
    "printscreen": "PrintScreen",
}

_VALID_SINGLE_KEYS = frozenset(
    {
        "Esc",
        "Enter",
        "Tab",
        "Space",
        "Backspace",
        "Delete",
        "Insert",
        "PageUp",
        "PageDown",
        "Home",
        "End",
        "Up",
        "Down",
        "Left",
        "Right",
        "PrintScreen",
        "+",
        "-",
        "=",
        ",",
        ".",
        "/",
        "\\",
        ";",
        "'",
        "`",
        "[",
        "]",
    }
)

_MOD_ORDER = {"Ctrl": 0, "Alt": 1, "Shift": 2, "Win": 3}

# Regex fragments for detecting trailing shortcuts inside menu labels.
_MOD_TOKEN = r"(?:Ctrl|Control|Ctl|Strg|Alt|Shift|Win|Meta|Super)"
_KEY_TOKEN = (
    r"(?:F(?:[1-9]|1[0-9]|2[0-4])|Plus|Minus|Add|Subtract|Equal(?:s)?|"
    r"Page\s?(?:Up|Down)|PgUp|PgDn|Delete|Del|Insert|Ins|Escape|Esc|"
    r"Enter|Return|Space(?:bar)?|Backspace|Bksp|Home|End|Tab|Up|Down|Left|Right|"
    r"PrintScreen|PrtSc|[A-Za-z0-9+\-=,./\\;'`\[\]])"
)
_SHORTCUT_EXPR = rf"(?:(?:{_MOD_TOKEN}\s*\+\s*)+{_KEY_TOKEN}|F(?:[1-9]|1[0-9]|2[0-4])|(?:Delete|Del|Insert|Ins))"

# Free-text shortcut detection (tooltips, help_text): require a modifier chord or an F-key so
# phrases like "Delete the selected item" are never misread as the bare Delete key.
_FREE_TEXT_SHORTCUT_RE = re.compile(
    rf"(?<![A-Za-z0-9])((?:{_MOD_TOKEN}\s*\+\s*)+{_KEY_TOKEN}|F(?:1[0-9]|2[0-4]|[1-9]))(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_HYPHEN_MOD_SEP_RE = re.compile(r"(?<![A-Za-z])(Ctrl|Control|Ctl|Strg|Alt|Shift|Win)\s*-\s*(?=[A-Za-z0-9])", re.IGNORECASE)
_BRACKETED_SHORTCUT_RE = re.compile(rf"\s*[\(\[]\s*({_SHORTCUT_EXPR})\s*[\)\]]\s*$", re.IGNORECASE)
_MULTI_SPACE_SHORTCUT_RE = re.compile(rf"^(.*?)\s{{2,}}({_SHORTCUT_EXPR})\s*$", re.IGNORECASE)
_COMMA_ACCESS_KEY_RE = re.compile(r"^\s*Alt\s*[,+\-]\s*([A-Za-z0-9])\s*$", re.IGNORECASE)
_MNEMONIC_RE = re.compile(r"(?<!&)&([A-Za-z0-9А-Яа-яЁё])")


@dataclass(frozen=True)
class ParsedMenuItem:
    """Structured result from parsing a menu item label and UIA key metadata."""

    raw_name: str
    clean_name: str
    access_key: str = ""
    accelerator_key: str = ""
    shortcut: str = ""
    shortcut_source: str = ""


def extract_shortcut_from_text(text: str | None) -> str:
    """Find and normalize the first keyboard shortcut embedded in free text.

    Handles tooltips / help_text such as "Open a new tab (Ctrl+T)", "Undo - Ctrl-Z",
    "Shortcut: control + shift + e" or multi-binding strings like "Ctrl+Y, Ctrl+Shift+Z"
    (first binding wins). Bare keys ("Delete", "a") are ignored; F-keys are accepted.
    Returns '' when nothing shortcut-like is present.
    """
    if not text:
        return ""
    candidate_text = _HYPHEN_MOD_SEP_RE.sub(lambda m: m.group(1) + "+", str(text))
    for m in _FREE_TEXT_SHORTCUT_RE.finditer(candidate_text):
        norm = normalize_shortcut(m.group(1))
        if norm:
            return norm
    return ""


def normalize_shortcut_lenient(raw: str | None) -> str:
    """normalize_shortcut() with a free-text fallback (e.g. 'Ctrl+Y, Ctrl+Shift+Z' -> 'Ctrl+Y')."""
    strict = normalize_shortcut(raw)
    if strict:
        return strict
    return extract_shortcut_from_text(raw)


def normalize_shortcut(raw: str | None) -> str:
    """Normalize a hotkey string (e.g. 'control + shift + s', 'Ctrl+Plus') to canonical form.

    Returns '' if the input does not look like a valid keyboard shortcut.
    """
    if not raw:
        return ""
    text = raw.strip()
    if not text:
        return ""

    # Preserve literal trailing '+' in combos like 'Ctrl++' or 'Ctrl+Shift++'.
    trailing_plus = False
    if text.endswith("++"):
        trailing_plus = True
        text = text[:-1]
    elif text == "+":
        return "+"

    # Handle 'Ctrl + +' or 'Ctrl+ +'.
    text_for_split = re.sub(r"\+\s*\+$", "+PLUS_TOKEN", text)
    raw_parts = [p.strip() for p in text_for_split.split("+")]
    if trailing_plus:
        raw_parts.append("+")

    modifiers: list[str] = []
    keys: list[str] = []
    for part in raw_parts:
        if not part:
            continue
        if part == "PLUS_TOKEN":
            keys.append("+")
            continue
        low = part.lower()
        if low in _MODIFIER_ALIASES:
            canon_mod = _MODIFIER_ALIASES[low]
            if canon_mod not in modifiers:
                modifiers.append(canon_mod)
            continue
        if low in _KEY_ALIASES:
            keys.append(_KEY_ALIASES[low])
            continue
        if re.fullmatch(r"f([1-9]|1[0-9]|2[0-4])", low):
            keys.append(low.upper())
            continue
        if len(part) == 1 and part.isascii() and (part.isalnum() or part in _VALID_SINGLE_KEYS):
            keys.append(part.upper() if part.isalpha() else part)
            continue
        # Reject arbitrary phrases like 'Window Active'.
        return ""

    if len(keys) != 1:
        return ""

    key = keys[0]
    if not modifiers and key not in _VALID_SINGLE_KEYS and not re.fullmatch(r"F([1-9]|1[0-9]|2[0-4])", key):
        # Plain single letter/digit without modifiers is not a global shortcut.
        return ""

    modifiers.sort(key=lambda m: _MOD_ORDER[m])
    return "+".join(modifiers + [key])


def normalize_access_key(raw: str | None) -> str:
    """Normalize a UIA AccessKey (e.g. 'Alt, F', 'Alt+F', 'F') to 'Alt+F' format."""
    if not raw:
        return ""
    text = raw.strip()
    if not text:
        return ""
    m = _COMMA_ACCESS_KEY_RE.match(text)
    if m:
        return f"Alt+{m.group(1).upper()}"
    # Multi-step keytip sequences like "Alt, H, B" -> preserve comma form cleanly.
    if "," in text:
        tokens = [t.strip() for t in text.split(",") if t.strip()]
        if tokens and all(len(t) <= 6 for t in tokens):
            canon = [t.capitalize() if t.lower() in ("alt", "ctrl", "shift") else t.upper() for t in tokens]
            return ", ".join(canon)
    norm = normalize_shortcut(text)
    if norm:
        return norm
    if len(text) == 1 and text.isalnum():
        return f"Alt+{text.upper()}"
    return ""


def extract_mnemonic(label: str) -> tuple[str, str]:
    """Extract Win32 '&' mnemonic access key and return (clean_label, access_key)."""
    if not label:
        return "", ""
    access_key = ""
    # Replace escaped '&&' temporarily so we only capture single '&X'.
    sentinel = "\x00AMP\x00"
    temp = label.replace("&&", sentinel)
    m = _MNEMONIC_RE.search(temp)
    if m:
        access_key = f"Alt+{m.group(1).upper()}"
    cleaned = temp.replace("&", "").replace(sentinel, "&")
    return cleaned, access_key


def parse_menu_label(
    raw_name: str,
    *,
    accelerator_key: str = "",
    access_key: str = "",
    help_text: str = "",
    tooltip: str = "",
) -> ParsedMenuItem:
    """Parse a menu item's label plus optional UIA AcceleratorKey, AccessKey, help text and tooltip.

    Shortcut priority: native UIA AcceleratorKey > label (tab / brackets / spacing) > tooltip > help_text.
    """
    original = raw_name or ""
    label_shortcut = ""
    body = original

    # 1. Tab-separated shortcut (classic Win32 / WPF / Qt / Eclipse): "Save\tCtrl+S"
    if "\t" in body:
        left, right = body.split("\t", 1)
        cand = normalize_shortcut_lenient(right.strip())
        if cand:
            label_shortcut = cand
            body = left
        else:
            # Some frameworks append non-shortcut hint text after tab; still keep left clean.
            body = left

    # 2. Trailing parenthesized or bracketed shortcut: "Open... (Ctrl+O)" or "Build [F7]"
    if not label_shortcut:
        m = _BRACKETED_SHORTCUT_RE.search(body)
        if m:
            cand = normalize_shortcut(m.group(1))
            if cand:
                label_shortcut = cand
                body = body[: m.start()]

    # 3. Multiple spaces before trailing shortcut: "Save All   Ctrl+Shift+S"
    if not label_shortcut:
        m = _MULTI_SPACE_SHORTCUT_RE.match(body)
        if m and m.group(1).strip():
            cand = normalize_shortcut(m.group(2))
            if cand:
                label_shortcut = cand
                body = m.group(1)

    clean_name, mnemonic_key = extract_mnemonic(body.strip())
    clean_name = re.sub(r"\s+", " ", clean_name).strip()

    norm_accel = normalize_shortcut_lenient(accelerator_key)
    norm_access = normalize_access_key(access_key) or mnemonic_key

    shortcut = ""
    shortcut_source = ""
    if norm_accel:
        shortcut = norm_accel
        shortcut_source = "uia_accelerator_key"
    elif label_shortcut:
        shortcut = label_shortcut
        shortcut_source = "menu_label"
    else:
        tip_sc = extract_shortcut_from_text(tooltip)
        if tip_sc:
            shortcut = tip_sc
            shortcut_source = "tooltip"
        else:
            help_sc = extract_shortcut_from_text(help_text)
            if help_sc:
                shortcut = help_sc
                shortcut_source = "help_text"

    return ParsedMenuItem(
        raw_name=original,
        clean_name=clean_name or original.strip(),
        access_key=norm_access,
        accelerator_key=norm_accel,
        shortcut=shortcut,
        shortcut_source=shortcut_source,
    )


def extract_hotkey(
    *,
    name: str = "",
    accelerator_key: str = "",
    help_text: str = "",
    tooltip: str = "",
) -> tuple[str, str]:
    """Return (normalized_shortcut, source) from any available UIA/menu text source."""
    parsed = parse_menu_label(name or "", accelerator_key=accelerator_key, help_text=help_text, tooltip=tooltip)
    return parsed.shortcut, parsed.shortcut_source


def deduplicate_hotkeys(entries: list[tuple[str, dict]]) -> dict[str, dict]:
    """Keep the highest-confidence hotkey entry per semantic action key."""
    result: dict[str, dict] = {}
    for key, entry in entries:
        if not key:
            continue
        existing = result.get(key)
        if existing is None or float(entry.get("confidence", 0.0)) > float(existing.get("confidence", 0.0)):
            result[key] = entry
    return result
