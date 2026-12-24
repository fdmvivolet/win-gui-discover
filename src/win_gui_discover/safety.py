"""Safety guards: destructive-label deny-list, dangerous hotkeys, and untrusted text cleanup."""

from __future__ import annotations

import fnmatch
import json
import re
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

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


# ---------------------------------------------------------------------------
# Guardrails: app policy (#51), observe-only mode (#52), window bounds (#55),
# stuck-loop detection (#58).
# ---------------------------------------------------------------------------

# Actions that never send input or change window state.
READ_ONLY_ACTIONS: frozenset[str] = frozenset({"ping", "status", "shot", "uia", "wait_for", "sleep"})

# Actions that send input, change focus/window state, or write the clipboard.
INPUT_ACTIONS: frozenset[str] = frozenset(
    {"focus", "click", "click_uia", "drag", "scroll", "type", "key", "clipboard", "set_value", "api_cli", "launch"}
)


@dataclass(frozen=True)
class PolicyVerdict:
    """Result of checking an action against an AppPolicy / observe-only guard."""

    allowed: bool
    error_code: str = ""
    reason: str = ""
    matched_rule: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "error_code": self.error_code,
            "reason": self.reason,
            "matched_rule": self.matched_rule,
        }


def _norm_process(value: str | None) -> str:
    s = (value or "").strip().lower()
    if s.endswith(".exe") and len(s) > 4:
        s = s[:-4]
    return s


def _short_action(action: str | None) -> str:
    s = (action or "").strip().lower()
    return s[len("win_gui_") :] if s.startswith("win_gui_") else s


def is_read_only_action(action: str, step: Mapping[str, Any] | None = None) -> bool:
    """Return True when an action (bare 'click' or tool name 'win_gui_click') cannot mutate the UI."""
    act = _short_action(action)
    if act in READ_ONLY_ACTIONS:
        return True
    if act == "clipboard":
        mode = str((step or {}).get("mode", "get")).strip().lower()
        return mode == "get"
    return False


def check_observe_only(
    action: str,
    step: Mapping[str, Any] | None = None,
    *,
    observe_only: bool = True,
) -> PolicyVerdict:
    """Read-only guard (#52): in observe_only mode only ping/status/shot/uia/wait_for/sleep/clipboard-get pass."""
    if not observe_only or is_read_only_action(action, step):
        return PolicyVerdict(allowed=True)
    act = _short_action(action)
    return PolicyVerdict(
        allowed=False,
        error_code="observe_only",
        reason=f"action '{act}' mutates the UI and is blocked in observe_only (read-only) mode",
        matched_rule="observe_only",
    )


def _match_any(value: str, patterns: Iterable[str]) -> str:
    for pat in patterns:
        p = (pat or "").strip().lower()
        if not p:
            continue
        if p == value or fnmatch.fnmatchcase(value, p):
            return pat
    return ""


@dataclass(frozen=True)
class AppPolicy:
    """Per-process / per-action allowlist + denylist (#51) with optional observe_only (#52).

    Process patterns are case-insensitive, '.exe'-insensitive and support fnmatch wildcards
    ('note*'). Deny rules always win over allow rules; empty allow lists mean "allow all".
    Rules in ``deny_actions_by_process`` / ``allow_actions_by_process`` scope action lists to
    one process pattern (e.g. ``{"powershell": ["type", "key"]}``).
    """

    allow_processes: tuple[str, ...] = ()
    deny_processes: tuple[str, ...] = ()
    allow_actions: tuple[str, ...] = ()
    deny_actions: tuple[str, ...] = ()
    deny_actions_by_process: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    allow_actions_by_process: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    observe_only: bool = False

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> "AppPolicy":
        d = dict(data or {})

        def _tup(key: str) -> tuple[str, ...]:
            return tuple(str(v) for v in (d.get(key) or ()))

        def _scoped(key: str) -> dict[str, tuple[str, ...]]:
            raw = d.get(key) or {}
            return {str(k): tuple(str(v) for v in (vals or ())) for k, vals in dict(raw).items()}

        return cls(
            allow_processes=_tup("allow_processes"),
            deny_processes=_tup("deny_processes"),
            allow_actions=_tup("allow_actions"),
            deny_actions=_tup("deny_actions"),
            deny_actions_by_process=_scoped("deny_actions_by_process"),
            allow_actions_by_process=_scoped("allow_actions_by_process"),
            observe_only=bool(d.get("observe_only", False)),
        )

    def check(self, process: str | None, action: str, step: Mapping[str, Any] | None = None) -> PolicyVerdict:
        """Return a PolicyVerdict for running ``action`` against ``process``."""
        proc = _norm_process(process)
        act = _short_action(action)

        if self.observe_only:
            ro = check_observe_only(act, step, observe_only=True)
            if not ro.allowed:
                return ro

        if proc:
            denied = _match_any(proc, (_norm_process(p) for p in self.deny_processes))
            if denied:
                return PolicyVerdict(False, "policy_denied", f"process '{proc}' is on the deny-list", f"deny_process:{denied}")
            if self.allow_processes and not _match_any(proc, (_norm_process(p) for p in self.allow_processes)):
                return PolicyVerdict(False, "policy_denied", f"process '{proc}' is not on the allow-list", "allow_processes")

        denied_act = _match_any(act, (_short_action(a) for a in self.deny_actions))
        if denied_act:
            return PolicyVerdict(False, "policy_denied", f"action '{act}' is on the deny-list", f"deny_action:{denied_act}")
        if self.allow_actions and not _match_any(act, (_short_action(a) for a in self.allow_actions)):
            return PolicyVerdict(False, "policy_denied", f"action '{act}' is not on the allow-list", "allow_actions")

        if proc:
            for proc_pat, acts in self.deny_actions_by_process.items():
                if _match_any(proc, [_norm_process(proc_pat)]):
                    hit = _match_any(act, (_short_action(a) for a in acts))
                    if hit:
                        return PolicyVerdict(
                            False,
                            "policy_denied",
                            f"action '{act}' is denied for process '{proc}'",
                            f"deny_action_for:{proc_pat}:{hit}",
                        )
            for proc_pat, acts in self.allow_actions_by_process.items():
                if _match_any(proc, [_norm_process(proc_pat)]) and acts:
                    if not _match_any(act, (_short_action(a) for a in acts)):
                        return PolicyVerdict(
                            False,
                            "policy_denied",
                            f"action '{act}' is not allowed for process '{proc}'",
                            f"allow_actions_for:{proc_pat}",
                        )
        return PolicyVerdict(allowed=True)


@dataclass(frozen=True)
class BoundsVerdict:
    """Result of strict_window_bounds (#55) checks."""

    inside: bool
    error_code: str = ""
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"inside": self.inside, "error_code": self.error_code, "reason": self.reason}


def check_window_bounds(
    click_x: float,
    click_y: float,
    window_rect: Sequence[float] | None,
    *,
    margin: int = 0,
) -> BoundsVerdict:
    """strict_window_bounds (#55): verify (x, y) lies inside window_rect [x, y, w, h] (minus ``margin`` px)."""
    if not (isinstance(window_rect, (list, tuple)) and len(window_rect) == 4):
        return BoundsVerdict(False, "missing_window_rect", "window_rect must be [x, y, width, height]")
    try:
        wx, wy, ww, wh = (float(v) for v in window_rect)
        cx, cy = float(click_x), float(click_y)
    except (TypeError, ValueError):
        return BoundsVerdict(False, "invalid_argument", "click coordinates and window_rect must be numeric")
    if ww <= 0 or wh <= 0:
        return BoundsVerdict(False, "missing_window_rect", "window_rect width/height must be positive")
    m = max(0, int(margin))
    left, top = wx + m, wy + m
    right, bottom = wx + ww - m, wy + wh - m
    if left <= cx < right and top <= cy < bottom:
        return BoundsVerdict(True)
    return BoundsVerdict(
        False,
        "out_of_window_bounds",
        f"click ({int(cx)}, {int(cy)}) is outside target window rect "
        f"[{int(wx)}, {int(wy)}, {int(ww)}, {int(wh)}] (margin {m}px)",
    )


class StuckLoopDetector:
    """Detect N repeated identical actions with an unchanged ui_state_hash (#58).

    ``record()`` returns None while progress is plausible, or a structured
    ``{"stuck_detected": True, ...}`` dict once ``threshold`` consecutive identical
    (action, params, ui_state_hash) observations are seen. A changed hash or a different
    action resets the streak.
    """

    def __init__(self, threshold: int = 3, *, history: int = 50) -> None:
        if int(threshold) < 2:
            raise ValueError("threshold must be >= 2")
        self.threshold = int(threshold)
        self._history: deque[dict[str, Any]] = deque(maxlen=max(int(history), self.threshold))
        self._streak = 0
        self._last_key: tuple[str, str, str] | None = None

    @staticmethod
    def _params_key(params: Mapping[str, Any] | None) -> str:
        try:
            return json.dumps(dict(params or {}), sort_keys=True, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            return repr(sorted((params or {}).items(), key=lambda kv: str(kv[0])))

    @property
    def streak(self) -> int:
        return self._streak

    def reset(self) -> None:
        self._history.clear()
        self._streak = 0
        self._last_key = None

    def record(
        self,
        action: str,
        params: Mapping[str, Any] | None = None,
        ui_state_hash: str | None = None,
    ) -> dict[str, Any] | None:
        act = _short_action(action)
        key = (act, self._params_key(params), str(ui_state_hash or ""))
        self._history.append({"action": act, "params": dict(params or {}), "ui_state_hash": ui_state_hash})
        # Without a state hash we cannot prove the UI did not change; never flag.
        if not ui_state_hash:
            self._streak = 0
            self._last_key = None
            return None
        if key == self._last_key:
            self._streak += 1
        else:
            self._streak = 1
            self._last_key = key
        if self._streak >= self.threshold:
            return {
                "stuck_detected": True,
                "error_code": "stuck_detected",
                "action": act,
                "params": dict(params or {}),
                "ui_state_hash": ui_state_hash,
                "repeat_count": self._streak,
                "threshold": self.threshold,
                "hint": (
                    f"Action '{act}' repeated {self._streak}x with unchanged ui_state_hash; "
                    "stop retrying, inspect win_gui_status/win_gui_uia for a blocking modal, or change strategy."
                ),
            }
        return None
