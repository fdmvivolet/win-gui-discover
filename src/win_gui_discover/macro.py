"""win_gui_run_macro compiler and executor targeting win_gui_batch."""

from __future__ import annotations

import ctypes
import difflib
import ntpath
import os
import re
import time
from contextlib import nullcontext
from copy import deepcopy
from typing import Any, Iterable, Mapping, Sequence

from .backend import GuiBackend
from .concurrency import ConcurrencyCoordinator
from .models import (
    BATCH_ALLOWED_ACTIONS,
    DEFAULT_ANCHOR_FALLBACK_ORDER,
    MAX_BATCH_STEPS,
    MUTATING_ACTIONS,
    NATIVE_EXPECT_PROCESS_ACTIONS,
    normalize_process_name,
)
from .safety import (
    AppPolicy,
    StuckLoopDetector,
    check_dangerous_hotkey,
    check_destructive_label,
    check_observe_only,
    check_window_bounds,
)
from .schema import validate_profile

_PLACEHOLDER_RE = re.compile(r"\{\{([A-Za-z_][A-Za-z0-9_]*)\}\}|\{([A-Za-z_][A-Za-z0-9_]*)\}")

# Advanced control-flow / runtime actions executed by _execute_advanced_macro().
ADVANCED_MACRO_ACTIONS: frozenset[str] = frozenset(
    {
        "if_window",
        "if_element_exists",
        "for_each",
        "repeat_until",
        "capture_text",
        "wait_idle",
        "call_macro",
        "assert_file_created",
    }
)

_DEFAULT_SUPPORTED_ANCHORS: tuple[str, ...] = ("hotkey", "uia", "relative_coords", "vision")
_ANCHOR_AGNOSTIC_ACTIONS: frozenset[str] = frozenset(
    {"focus", "wait_for", "sleep", "status", "ping", "clipboard"}
)
_NON_LATIN_LAYOUT_PREFIXES: tuple[str, ...] = ("ru", "uk", "be", "bg", "sr", "mk", "el", "he", "ar", "fa", "ja", "zh", "ko", "hi", "th")

# Actions executed host-side by the macro runner between win_gui_batch segments.
_HOST_ACTIONS: frozenset[str] = frozenset({"set_value"})
_COMPILE_MUTATING_ACTIONS: frozenset[str] = MUTATING_ACTIONS | _HOST_ACTIONS
SET_VALUE_METHODS: tuple[str, ...] = ("value_pattern", "select_all_paste", "virtual_keys")
# Step keys that describe post-conditions; preserved when self-healing replaces a step.
_POST_CONDITION_KEYS: tuple[str, ...] = (
    "expect_window",
    "expect_active_window",
    "expect_uia_text",
    "verify",
    "exclude_title",
    "title_regex",
    "timeout_ms",
    "poll_ms",
    "description",
)


def _is_layout_sensitive_hotkey(combo: str) -> bool:
    """Return True for bare single-character shortcuts (e.g. 't', 'g', 'Shift+T', '?') that break under non-Latin layouts."""
    raw = (combo or "").strip()
    if not raw:
        return False
    parts = [p.strip() for p in raw.split("+") if p.strip()]
    if not parts:
        return False
    mods = {p.lower() for p in parts[:-1]}
    if mods & {"ctrl", "control", "ctl", "alt", "menu", "win", "windows", "meta", "super"}:
        return False
    key = parts[-1]
    return len(key) == 1 and key.isascii() and not key.isdigit()


def _is_non_latin_layout(layout: str | None) -> bool:
    if not layout:
        return False
    low = layout.strip().lower().split("-")[0].split("_")[0]
    return low in _NON_LATIN_LAYOUT_PREFIXES


class MacroCompileError(Exception):
    """Structured error raised during macro validation or compilation."""

    def __init__(self, error_code: str, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message
        self.details = dict(details or {})


def _build_param_context(
    macro: dict[str, Any],
    params: Mapping[str, Any] | None,
) -> dict[str, str]:
    provided = {str(k): str(v) for k, v in (params or {}).items()}
    defaults = {str(k): str(v) for k, v in (macro.get("param_defaults") or {}).items()}
    declared = list(macro.get("params") or [])

    ctx: dict[str, str] = {}
    ctx.update(defaults)
    ctx.update(provided)

    missing = [p for p in declared if p not in ctx]
    if missing:
        raise MacroCompileError(
            "missing_param",
            f"Missing required macro parameter(s): {', '.join(missing)}",
            details={"missing_params": missing, "declared_params": declared},
        )

    # Derive convenient path helpers ({basename}, {stem}, {dirname}, and {<name>_basename}, etc.).
    derived: dict[str, str] = {}
    for key, val in ctx.items():
        if "\\" in val or "/" in val or key in ("path", "file", "filepath", "model_path"):
            base = ntpath.basename(val)
            stem, _ext = ntpath.splitext(base)
            dirname = ntpath.dirname(val)
            derived[f"{key}_basename"] = base
            derived[f"{key}_stem"] = stem
            derived[f"{key}_dirname"] = dirname
            if key in ("path", "file", "filepath", "model_path"):
                derived.setdefault("basename", base)
                derived.setdefault("stem", stem)
                derived.setdefault("dirname", dirname)
    ctx.update(derived)
    return ctx


def _substitute_str(template: str, ctx: Mapping[str, str]) -> str:
    def _repl(match: re.Match[str]) -> str:
        name = match.group(1) or match.group(2)
        if name not in ctx:
            raise MacroCompileError(
                "missing_param",
                f"Unresolved placeholder '{{{name}}}' in macro step",
                details={"placeholder": name, "available_params": sorted(ctx.keys())},
            )
        return str(ctx[name])

    return _PLACEHOLDER_RE.sub(_repl, template)


def _substitute_value(val: Any, ctx: Mapping[str, str]) -> Any:
    if isinstance(val, str):
        return _substitute_str(val, ctx)
    if isinstance(val, list):
        return [_substitute_value(v, ctx) for v in val]
    if isinstance(val, dict):
        return {k: _substitute_value(v, ctx) for k, v in val.items()}
    return val


def _infer_anchor(step: dict[str, Any]) -> str:
    if step.get("anchor"):
        return str(step["anchor"])
    act = step.get("action", "")
    if act == "api_cli":
        return "api_cli"
    if act == "key":
        return "hotkey"
    if act == "click_uia":
        return "uia"
    if act == "set_value":
        return "uia" if (step.get("query") or step.get("automation_id")) else "control"
    if act in ("click", "scroll", "drag") and "relative_coords" in step:
        return "relative_coords"
    if act in ("click", "type") and step.get("uia_index", 0):
        return "vision"
    if act in _ANCHOR_AGNOSTIC_ACTIONS or (act == "type" and not step.get("uia_index", 0)):
        return "control"
    return "uia"


def _parse_verify_clause(clause: str, *, timeout_ms: int = 5000, poll_ms: int = 200) -> dict[str, Any]:
    raw = (clause or "").strip()
    if not raw:
        raise MacroCompileError("invalid_argument", "Empty verify clause")
    if ":" not in raw:
        if raw.lower() == "frame_change":
            return {"action": "wait_for", "frame_change": True, "timeout_ms": timeout_ms, "poll_ms": poll_ms}
        return {"action": "wait_for", "window_title": raw, "timeout_ms": timeout_ms, "poll_ms": poll_ms}

    kind, arg = raw.split(":", 1)
    kind_l = kind.strip().lower()
    arg_s = arg.strip()
    if kind_l in ("window_title_contains", "window_title", "expect_window", "window"):
        return {"action": "wait_for", "window_title": arg_s, "timeout_ms": timeout_ms, "poll_ms": poll_ms}
    if kind_l in ("active_window", "active_window_contains", "expect_active_window"):
        return {"action": "wait_for", "active_window": arg_s, "timeout_ms": timeout_ms, "poll_ms": poll_ms}
    if kind_l in ("uia_text", "uia_contains", "expect_uia_text"):
        return {"action": "wait_for", "uia_text": arg_s, "timeout_ms": timeout_ms, "poll_ms": poll_ms}
    if kind_l == "frame_change":
        return {"action": "wait_for", "frame_change": True, "timeout_ms": timeout_ms, "poll_ms": poll_ms}
    raise MacroCompileError(
        "invalid_argument",
        f"Unsupported verify condition kind {kind!r}; expected window_title_contains, active_window, uia_text, or frame_change",
    )


def _select_step_candidate(
    step: dict[str, Any],
    *,
    anchor_order: Sequence[str],
    available_anchors: frozenset[str],
    active_window_rect: Sequence[int] | None,
    keyboard_layout: str | None = None,
    excluded_anchors: frozenset[str] = frozenset(),
) -> tuple[dict[str, Any], dict[str, Any]]:
    candidates = [step] + list(step.get("fallbacks") or [])
    order_rank = {a: idx for idx, a in enumerate(anchor_order)}
    non_latin = _is_non_latin_layout(keyboard_layout)
    # Sort only if caller has multiple fallbacks; keep original order as tie-breaker.
    ranked = sorted(
        enumerate(candidates),
        key=lambda pair: (
            0 if _infer_anchor(pair[1]) == "control" else order_rank.get(_infer_anchor(pair[1]), len(order_rank)),
            pair[0],
        ),
    )
    skipped: list[dict[str, str]] = []
    for _orig_idx, cand in ranked:
        anchor = _infer_anchor(cand)
        if anchor in excluded_anchors:
            skipped.append({"anchor": anchor, "reason": "anchor_excluded_after_failure"})
            continue
        if anchor != "control" and anchor not in available_anchors:
            skipped.append({"anchor": anchor, "reason": "anchor_unavailable"})
            continue
        if cand.get("action") == "api_cli":
            skipped.append({"anchor": anchor, "reason": "api_cli_not_runnable_in_win_gui_batch"})
            continue
        if non_latin and cand.get("action") == "key" and (
            bool(cand.get("layout_sensitive")) or _is_layout_sensitive_hotkey(str(cand.get("combo", "")))
        ):
            skipped.append({"anchor": anchor, "reason": f"layout_sensitive_hotkey:{keyboard_layout}"})
            continue
        if "relative_coords" in cand and not (
            isinstance(active_window_rect, (list, tuple))
            and len(active_window_rect) == 4
            and active_window_rect[2] > 0
            and active_window_rect[3] > 0
        ):
            skipped.append({"anchor": anchor, "reason": "missing_window_rect"})
            continue
        audit = {
            "selected": anchor,
            "skipped": skipped,
            "fallback_candidates": [
                _infer_anchor(c)
                for _, c in ranked
                if _infer_anchor(c) != anchor and _infer_anchor(c) not in excluded_anchors
            ],
        }
        return cand, audit

    raise MacroCompileError(
        "no_usable_anchor",
        f"No usable anchor found for step action={step.get('action')!r}",
        details={"skipped": skipped, "available_anchors": sorted(available_anchors)},
    )


def _check_step_safety(
    step: dict[str, Any],
    *,
    allow_destructive: bool,
    confirm: bool,
) -> None:
    if allow_destructive or confirm:
        return
    if step.get("destructive"):
        raise MacroCompileError(
            "confirmation_required",
            "Step is marked destructive; pass confirm=True or allow_destructive=True to execute.",
        )
    act = step.get("action", "")
    if act == "key":
        verdict = check_dangerous_hotkey(str(step.get("combo", "")))
        if verdict.destructive:
            raise MacroCompileError(
                "confirmation_required",
                f"{verdict.reason}; pass confirm=True or allow_destructive=True.",
                details={"matched_rule": verdict.matched_rule},
            )
    if act == "click_uia":
        verdict = check_destructive_label(str(step.get("query", "")))
        if verdict.destructive:
            raise MacroCompileError(
                "confirmation_required",
                f"click_uia target '{step.get('query')}' {verdict.reason}; pass confirm=True or allow_destructive=True.",
                details={"matched_rule": verdict.matched_rule},
            )
    if act == "focus" and step.get("state") == "close":
        raise MacroCompileError(
            "confirmation_required",
            "Closing a window (state='close') requires confirm=True or allow_destructive=True.",
        )


def _to_batch_step(
    raw_step: dict[str, Any],
    *,
    default_process: str,
    active_window_rect: Sequence[int] | None,
) -> dict[str, Any]:
    act = str(raw_step.get("action", "")).strip()
    if act == "set_value":
        return _to_set_value_step(raw_step, default_process=default_process, active_window_rect=active_window_rect)
    if act not in BATCH_ALLOWED_ACTIONS:
        raise MacroCompileError(
            "invalid_argument",
            f"Action {act!r} is not allowed inside win_gui_batch",
        )

    out: dict[str, Any] = {"action": act}

    # Resolve focus shorthand: allow either 'process' or 'query'.
    if act == "focus":
        query = raw_step.get("query") or raw_step.get("process") or default_process
        if not query:
            raise MacroCompileError("invalid_argument", "focus step requires 'query' or 'process'")
        out["query"] = query
        if raw_step.get("state"):
            out["state"] = raw_step["state"]
        return out

    # Resolve relative_coords into physical screen pixels.
    if "relative_coords" in raw_step:
        assert active_window_rect is not None
        wx, wy, ww, wh = active_window_rect
        rx, ry = raw_step["relative_coords"]
        out["x"] = int(round(wx + float(rx) * ww))
        out["y"] = int(round(wy + float(ry) * wh))

    copy_fields = (
        "query",
        "role",
        "combo",
        "text",
        "mode",
        "clear",
        "paste",
        "paste_delay_ms",
        "press_enter",
        "right",
        "double",
        "middle",
        "x",
        "y",
        "x1",
        "y1",
        "x2",
        "y2",
        "delta",
        "delta_x",
        "uia_index",
        "annotation_id",
        "ms",
        "wait_ms",
        "window_title",
        "active_window",
        "uia_text",
        "frame_change",
    )
    for field in copy_fields:
        if field in raw_step and field not in out:
            out[field] = raw_step[field]

    if act in ("wait_for", "uia"):
        for timing_field in ("timeout_ms", "poll_ms"):
            if timing_field in raw_step and timing_field not in out:
                out[timing_field] = raw_step[timing_field]

    if act in MUTATING_ACTIONS:
        exp_proc = normalize_process_name(str(raw_step.get("expect_process") or default_process))
        if exp_proc:
            out["expect_process"] = exp_proc

    if act == "wait_for" and not any(
        out.get(k) for k in ("window_title", "active_window", "uia_text", "frame_change")
    ):
        raise MacroCompileError(
            "invalid_argument",
            "wait_for step requires window_title, active_window, uia_text, or frame_change",
        )
    return out


def _hint_for_error(error_code: str, source_step: dict[str, Any] | None, audit: dict[str, Any] | None) -> str:
    base_hints = {
        "wrong_target": "Foreground process did not match expect_process. Refocus target window and retry.",
        "wait_timeout": "Expected window/control did not appear in time. Capture a shot or inspect win_gui_status.",
        "element_not_found": "Cached UIA selector no longer matched. Re-run win_gui_discover or fall back to hotkey/vision.",
        "stale_layout": "Monitor or DPI layout changed. Refresh layout_hash via win_gui_status.",
        "locked": "Desktop is locked or on UAC secure desktop; stop and ask the user.",
        "target_elevated": "Target window is elevated (UIPI); stop and ask the user.",
    }
    hint = base_hints.get(error_code, "Inspect raw_response and re-run win_gui_discover if the app UI changed.")
    fallbacks = (audit or {}).get("fallback_candidates") or []
    if fallbacks:
        hint += f" Available fallback anchor(s): {', '.join(fallbacks)}."
    if source_step and source_step.get("anchor") == "uia":
        hint += " Consider switching this step to a hotkey or re-caching its AutomationId."
    return hint


def _to_set_value_step(
    raw_step: dict[str, Any],
    *,
    default_process: str,
    active_window_rect: Sequence[int] | None,
) -> dict[str, Any]:
    val = raw_step.get("value", raw_step.get("text"))
    if val is None:
        raise MacroCompileError("invalid_argument", "set_value step requires 'value' (or 'text')")
    out: dict[str, Any] = {"action": "set_value", "value": str(val)}
    if "relative_coords" in raw_step and active_window_rect is not None:
        wx, wy, ww, wh = active_window_rect
        rx, ry = raw_step["relative_coords"]
        out["x"] = int(round(wx + float(rx) * ww))
        out["y"] = int(round(wy + float(ry) * wh))
    for field in ("query", "automation_id", "role", "uia_index", "x", "y", "timeout_ms", "poll_ms"):
        if field in raw_step and field not in out:
            out[field] = raw_step[field]
    out["readback"] = bool(raw_step.get("readback", True))
    methods = raw_step.get("set_value_methods")
    if methods is not None:
        bad = [m for m in methods if m not in SET_VALUE_METHODS]
        if bad or not methods:
            raise MacroCompileError(
                "invalid_argument",
                f"Invalid set_value_methods {methods!r}; allowed: {list(SET_VALUE_METHODS)}",
            )
        out["set_value_methods"] = list(methods)
    else:
        out["set_value_methods"] = list(SET_VALUE_METHODS)
    exp_proc = normalize_process_name(str(raw_step.get("expect_process") or default_process))
    if exp_proc:
        out["expect_process"] = exp_proc
    return out


def _normalize_label_for_match(text: str) -> str:
    s = (text or "").replace("&", "").strip().lower()
    s = re.sub(r"[\u2026.]+$", "", s).strip()
    return s


def _similarity_score(query: str, candidate: str) -> tuple[int, float]:
    """Return (tier_rank, ratio) where higher tier_rank is better: 4=exact, 3=prefix, 2=word, 1=substr, 0=fuzzy."""
    q = _normalize_label_for_match(query)
    c = _normalize_label_for_match(candidate)
    if not q or not c:
        return (0, 0.0)
    if q == c:
        return (4, 1.0)
    if c.startswith(q):
        return (3, len(q) / max(len(c), 1))
    if re.search(rf"(?<![\w]){re.escape(q)}(?![\w])", c):
        return (2, len(q) / max(len(c), 1))
    if q in c:
        return (1, len(q) / max(len(c), 1))
    return (0, difflib.SequenceMatcher(None, q, c).ratio())


def _iter_profile_candidates(profile: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(profile, Mapping):
        return []
    out: list[dict[str, Any]] = []
    for ctrl in profile.get("controls") or ():
        if isinstance(ctrl, Mapping):
            out.append(dict(ctrl))
    stack = list(profile.get("menus") or ())
    while stack:
        item = stack.pop(0)
        if not isinstance(item, Mapping):
            continue
        out.append(
            {
                "name": item.get("clean_name") or item.get("name", ""),
                "role": item.get("role", "MenuItem"),
                "automation_id": item.get("automation_id", ""),
            }
        )
        stack.extend(item.get("items") or ())
    return out


def _find_nearest_candidates(
    query: str,
    uia_elements: Sequence[Mapping[str, Any]] | None = None,
    profile: Mapping[str, Any] | None = None,
    *,
    role: str | None = None,
    limit: int = 3,
) -> list[dict[str, Any]]:
    """Return top-N closest matching UIA elements by exact/prefix/word/substring/fuzzy similarity."""
    if not query:
        return []
    pool: list[tuple[str, Mapping[str, Any]]] = []
    for el in uia_elements or ():
        if isinstance(el, Mapping):
            pool.append(("uia", el))
    if not pool:
        for el in _iter_profile_candidates(profile):
            pool.append(("profile", el))

    scored: list[tuple[tuple[int, int, float], dict[str, Any]]] = []
    seen: set[tuple[str, str, str]] = set()
    want_role = (role or "").strip().lower()
    for source, el in pool:
        name = str(el.get("name") or el.get("clean_name") or "")
        aid = str(el.get("automation_id") or "")
        el_role = str(el.get("role") or "")
        if not name and not aid:
            continue
        dedupe = (name.lower(), aid.lower(), el_role.lower())
        if dedupe in seen:
            continue
        tier_n, ratio_n = _similarity_score(query, name)
        tier_a, ratio_a = _similarity_score(query, aid)
        tier, ratio = max((tier_n, ratio_n), (tier_a, ratio_a))
        if tier == 0 and ratio < 0.35:
            continue
        seen.add(dedupe)
        role_bonus = 1 if (want_role and el_role.lower() == want_role) else 0
        entry: dict[str, Any] = {
            "name": name,
            "role": el_role,
            "automation_id": aid,
            "score": round(ratio, 3),
            "match_kind": {4: "exact", 3: "prefix", 2: "word", 1: "substring", 0: "fuzzy"}[tier],
            "source": source,
        }
        if el.get("rect"):
            entry["rect"] = list(el["rect"])
        scored.append(((tier, role_bonus, ratio), entry))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [entry for _, entry in scored[: max(1, int(limit))]]


def _detect_blocking_modal(
    status_response: Mapping[str, Any] | None,
    target_process: str,
) -> dict[str, Any] | None:
    """Detect a child/modal dialog blocking the target main window (Idea #46)."""
    if not isinstance(status_response, Mapping):
        return None
    screen = status_response.get("screen") or {}
    windows = [w for w in (status_response.get("windows") or ()) if isinstance(w, Mapping)]
    want = normalize_process_name(target_process).lower()
    active_proc = normalize_process_name(str(screen.get("active_process") or "")).lower()
    active_title = str(screen.get("active_window") or "")
    active_hwnd = screen.get("active_hwnd")

    main_win: Mapping[str, Any] | None = None
    for w in windows:
        if want and normalize_process_name(str(w.get("process") or "")).lower() == want and not w.get("is_modal"):
            main_win = w
            break
    main_hwnd = main_win.get("hwnd") if main_win else None

    for w in windows:
        w_proc = normalize_process_name(str(w.get("process") or "")).lower()
        w_title = str(w.get("title") or "")
        w_class = str(w.get("class_name") or "")
        w_hwnd = w.get("hwnd")
        owner = w.get("owner_hwnd")
        if w.get("is_modal") and (not want or w_proc == want or owner == main_hwnd):
            return {"title": w_title, "process": w.get("process", ""), "hwnd": w_hwnd, "reason": "is_modal_flag"}
        if main_hwnd and owner == main_hwnd and w_hwnd != main_hwnd:
            return {"title": w_title, "process": w.get("process", ""), "hwnd": w_hwnd, "reason": "owned_child_window"}
        if w_class == "#32770" and (not want or w_proc == want):
            return {"title": w_title, "process": w.get("process", ""), "hwnd": w_hwnd, "reason": "win32_dialog_class"}

    # Active window is a different dialog belonging to target process or focused away from main window.
    if main_win and active_proc == want and active_hwnd and main_hwnd and active_hwnd != main_hwnd:
        return {"title": active_title, "process": screen.get("active_process", ""), "hwnd": active_hwnd, "reason": "child_window_active"}
    if main_win and want and active_proc and active_proc != want:
        return {"title": active_title, "process": screen.get("active_process", ""), "hwnd": active_hwnd, "reason": "unfocused_by_other_window"}
    return None


def explain_failure(
    failure: Mapping[str, Any],
    *,
    profile: Mapping[str, Any] | None = None,
    step_params: Mapping[str, Any] | None = None,
    backend: GuiBackend | None = None,
    status_response: Mapping[str, Any] | None = None,
    uia_elements: Sequence[Mapping[str, Any]] | None = None,
    total_steps: int | None = None,
    completed_steps: int | None = None,
    failed_step_index: int | None = None,
    macro_name: str | None = None,
    process: str | None = None,
) -> dict[str, Any]:
    """Build a structured Failure Diagnostic Packet (Idea #88) for a failed macro/batch step."""
    raw = failure.get("raw_response") if isinstance(failure.get("raw_response"), Mapping) else {}
    step_info = failure.get("failed_step") if isinstance(failure.get("failed_step"), Mapping) else {}

    eff_process = normalize_process_name(
        str(process or failure.get("process") or (profile or {}).get("process") or "")
    )
    eff_macro = str(macro_name or failure.get("macro") or "")
    eff_error_code = str(failure.get("error_code") or raw.get("error_code") or "batch_failed")
    eff_error = str(failure.get("error") or raw.get("error") or "Macro step failed")

    batch_idx = failure.get("failed_batch_index")
    if batch_idx is None:
        batch_idx = raw.get("failed_step_index")
    if failed_step_index is None:
        failed_step_index = step_info.get("source_step_index")
    if failed_step_index is None:
        failed_step_index = failure.get("failed_step_index")
    if failed_step_index is None:
        failed_step_index = batch_idx

    if total_steps is None:
        if profile and eff_macro and eff_macro in (profile.get("macros") or {}):
            total_steps = len(profile["macros"][eff_macro].get("steps") or [])
        else:
            total_steps = int(failure.get("total_steps") or 0)
    if completed_steps is None:
        completed_steps = int(failure.get("completed_steps", raw.get("completed_steps", 0)) or 0)

    params_dict = dict(step_params or {})
    if not params_dict and profile and eff_macro and isinstance(failed_step_index, int):
        steps_list = (profile.get("macros") or {}).get(eff_macro, {}).get("steps") or []
        if 0 <= failed_step_index < len(steps_list) and isinstance(steps_list[failed_step_index], Mapping):
            params_dict = dict(steps_list[failed_step_index])
    action = str(step_info.get("action") or params_dict.get("action") or failure.get("action") or "")

    st_resp = status_response
    if st_resp is None and backend is not None:
        try:
            cand_st = backend.call("win_gui_status", {})
            if isinstance(cand_st, Mapping) and cand_st.get("ok"):
                st_resp = cand_st
        except Exception:
            st_resp = None

    scr = (st_resp.get("screen") if isinstance(st_resp, Mapping) else None) or raw.get("screen") or {}
    active_window: dict[str, Any] = {}
    if isinstance(scr, Mapping) and scr:
        active_window = {
            k: scr[k]
            for k in ("active_window", "active_process", "active_pid", "active_hwnd")
            if k in scr
        }

    blocking_modal = _detect_blocking_modal(st_resp, eff_process)

    elems = list(uia_elements) if uia_elements is not None else None
    query = str(params_dict.get("query") or params_dict.get("uia_text") or params_dict.get("automation_id") or "")
    if elems is None and backend is not None and eff_error_code in ("element_not_found", "wait_timeout", "value_not_changed") and query:
        try:
            uia_resp = backend.call("win_gui_uia", {"max": 120, "depth": 8})
            if isinstance(uia_resp, Mapping) and uia_resp.get("ok"):
                elems = list(uia_resp.get("elements") or [])
        except Exception:
            elems = None

    nearest_candidates = _find_nearest_candidates(
        query,
        elems,
        profile,
        role=str(params_dict.get("role") or "") or None,
        limit=3,
    )

    resume_idx = int(failed_step_index) if isinstance(failed_step_index, int) and failed_step_index >= 0 else 0
    if eff_macro:
        resume_hint = (
            f"win_gui_run_macro(backend, profile, {eff_macro!r}, ..., "
            f"resume_from_step={resume_idx}, step_overrides={{{resume_idx}: {{...}}}})"
        )
    else:
        resume_hint = f"Re-run from resume_from_step={resume_idx} with step_overrides={{{resume_idx}: {{...}}}}"

    parts = [f"Step {failed_step_index}/{total_steps} ({action or 'unknown'}) failed with {eff_error_code}: {eff_error}"]
    if blocking_modal:
        parts.append(f"Blocking modal detected: {blocking_modal.get('title')!r} ({blocking_modal.get('reason')}).")
    if nearest_candidates:
        cand_names = ", ".join(repr(c["name"] or c["automation_id"]) for c in nearest_candidates)
        parts.append(f"Nearest candidates: {cand_names}.")
    return {
        "failed_step_index": failed_step_index,
        "failed_batch_index": batch_idx,
        "total_steps": int(total_steps),
        "completed_steps": int(completed_steps),
        "error_code": eff_error_code,
        "error": eff_error,
        "action": action,
        "step_params": params_dict,
        "active_window": active_window,
        "blocking_modal": blocking_modal,
        "nearest_candidates": nearest_candidates,
        "resume_hint": resume_hint,
        "summary": " ".join(parts),
    }


def _find_uia_target(
    elements: Sequence[Mapping[str, Any]],
    *,
    query: str = "",
    automation_id: str = "",
    role: str = "",
) -> dict[str, Any] | None:
    want_role = role.strip().lower()
    want_aid = automation_id.strip().lower()
    best: tuple[tuple[int, int, float], dict[str, Any]] | None = None
    for el in elements:
        if not isinstance(el, Mapping):
            continue
        el_role = str(el.get("role") or "").lower()
        el_aid = str(el.get("automation_id") or "")
        el_name = str(el.get("name") or "")
        if want_aid and el_aid.lower() == want_aid:
            if not want_role or el_role == want_role:
                return dict(el)
        if not query:
            continue
        tier, ratio = _similarity_score(query, el_name)
        if tier == 0 and el_aid:
            tier, ratio = _similarity_score(query, el_aid)
        if tier == 0:
            continue
        role_match = 1 if (want_role and el_role == want_role) else 0
        key = (tier, role_match, ratio)
        if best is None or key > best[0]:
            best = (key, dict(el))
    return best[1] if best else None


def _element_value(el: Mapping[str, Any] | None) -> str | None:
    if not isinstance(el, Mapping):
        return None
    if "value" in el and el["value"] is not None:
        return str(el["value"])
    return None


def _focus_target_for_input(backend: GuiBackend, step: Mapping[str, Any], target_el: Mapping[str, Any] | None, expect_process: str) -> None:
    if "x" in step and "y" in step:
        args: dict[str, Any] = {"x": int(step["x"]), "y": int(step["y"])}
        if expect_process:
            args["expect_process"] = expect_process
        backend.call("win_gui_click", args)
        return
    if target_el and isinstance(target_el.get("rect"), (list, tuple)) and len(target_el["rect"]) == 4:
        rx, ry, rw, rh = target_el["rect"]
        args = {"x": int(round(rx + rw / 2)), "y": int(round(ry + rh / 2))}
        if expect_process:
            args["expect_process"] = expect_process
        backend.call("win_gui_click", args)
        return
    if step.get("query") or step.get("automation_id"):
        args = {"query": str(step.get("query") or step.get("automation_id"))}
        if step.get("role"):
            args["role"] = step["role"]
        if expect_process:
            args["expect_process"] = expect_process
        backend.call("win_gui_click_uia", args)


def _execute_set_value(backend: GuiBackend, step: Mapping[str, Any]) -> dict[str, Any]:
    """Execute smart set_value cascade: value_pattern -> select_all_paste -> virtual_keys + readback."""
    target_val = str(step.get("value", ""))
    query = str(step.get("query") or "")
    automation_id = str(step.get("automation_id") or "")
    role = str(step.get("role") or "")
    expect_process = str(step.get("expect_process") or "")
    readback = bool(step.get("readback", True))
    methods = list(step.get("set_value_methods") or SET_VALUE_METHODS)

    def _read_el() -> dict[str, Any] | None:
        resp = backend.call("win_gui_uia", {"max": 200, "depth": 10})
        if not isinstance(resp, Mapping) or not resp.get("ok"):
            return None
        return _find_uia_target(resp.get("elements") or (), query=query, automation_id=automation_id, role=role)

    target_el = _read_el() if (query or automation_id) else None
    before_val = _element_value(target_el)
    after_val = before_val
    methods_tried: list[dict[str, Any]] = []

    def _verify_after(resp: Mapping[str, Any]) -> tuple[bool, str | None]:
        if not readback:
            return (bool(resp.get("ok")), None)
        if resp.get("value") is not None:
            observed = str(resp["value"])
            if observed.strip() == target_val.strip():
                return (True, observed)
            return (False, observed)
        if query or automation_id:
            el_after = _read_el()
            obs = _element_value(el_after)
            if obs is not None:
                return (obs.strip() == target_val.strip(), obs)
        # No readable value property exposed by backend/control -> rely on call ok status.
        return (bool(resp.get("ok")), None)

    for method in methods:
        if method == "value_pattern":
            args: dict[str, Any] = {"value": target_val}
            if query:
                args["query"] = query
            if automation_id:
                args["automation_id"] = automation_id
            if role:
                args["role"] = role
            if expect_process:
                args["expect_process"] = expect_process
            resp = backend.call("win_gui_set_value", args)
            if not resp.get("ok"):
                methods_tried.append({"method": method, "ok": False, "error_code": resp.get("error_code", "unsupported")})
                continue
            verified, obs = _verify_after(resp)
            if obs is not None:
                after_val = obs
            methods_tried.append({"method": method, "ok": verified, "observed_value": obs})
            if verified:
                return {
                    "ok": True,
                    "action": "set_value",
                    "method_used": method,
                    "before_value": before_val,
                    "after_value": after_val if after_val is not None else target_val,
                    "verified": readback,
                    "methods_tried": methods_tried,
                }
        elif method == "select_all_paste":
            _focus_target_for_input(backend, step, target_el, expect_process)
            key_args: dict[str, Any] = {"combo": "Ctrl+A"}
            type_args: dict[str, Any] = {"text": target_val, "paste": True, "clear": True}
            if expect_process:
                key_args["expect_process"] = expect_process
                type_args["expect_process"] = expect_process
            backend.call("win_gui_key", key_args)
            resp = backend.call("win_gui_type", type_args)
            if not resp.get("ok"):
                methods_tried.append({"method": method, "ok": False, "error_code": resp.get("error_code", "type_failed")})
                continue
            verified, obs = _verify_after(resp)
            if obs is not None:
                after_val = obs
            methods_tried.append({"method": method, "ok": verified, "observed_value": obs})
            if verified:
                return {
                    "ok": True,
                    "action": "set_value",
                    "method_used": method,
                    "before_value": before_val,
                    "after_value": after_val if after_val is not None else target_val,
                    "verified": readback,
                    "methods_tried": methods_tried,
                }
        elif method == "virtual_keys":
            _focus_target_for_input(backend, step, target_el, expect_process)
            sel_args: dict[str, Any] = {"combo": "Ctrl+A"}
            del_args: dict[str, Any] = {"combo": "Delete"}
            type_args = {"text": target_val, "paste": False}
            if expect_process:
                sel_args["expect_process"] = expect_process
                del_args["expect_process"] = expect_process
                type_args["expect_process"] = expect_process
            backend.call("win_gui_key", sel_args)
            backend.call("win_gui_key", del_args)
            resp = backend.call("win_gui_type", type_args)
            if not resp.get("ok"):
                methods_tried.append({"method": method, "ok": False, "error_code": resp.get("error_code", "type_failed")})
                continue
            verified, obs = _verify_after(resp)
            if obs is not None:
                after_val = obs
            methods_tried.append({"method": method, "ok": verified, "observed_value": obs})
            if verified:
                return {
                    "ok": True,
                    "action": "set_value",
                    "method_used": method,
                    "before_value": before_val,
                    "after_value": after_val if after_val is not None else target_val,
                    "verified": readback,
                    "methods_tried": methods_tried,
                }

    return {
        "ok": False,
        "action": "set_value",
        "error_code": "value_not_changed",
        "error": (
            f"set_value failed to change target '{query or automation_id}' "
            f"to {target_val!r} (before={before_val!r}, after={after_val!r})"
        ),
        "before_value": before_val,
        "after_value": after_val,
        "expected_value": target_val,
        "methods_tried": methods_tried,
    }


def _apply_step_override(orig_step: dict[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    ov = deepcopy(dict(override))
    if "action" in ov and ov["action"] != orig_step.get("action"):
        merged = dict(ov)
        for key in _POST_CONDITION_KEYS:
            if key in orig_step and key not in merged:
                merged[key] = deepcopy(orig_step[key])
        return merged
    merged = deepcopy(orig_step)
    merged.update(ov)
    return merged


def _normalize_step_overrides(
    step_overrides: Mapping[Any, Mapping[str, Any]] | None,
    total_steps: int,
) -> dict[int, dict[str, Any]]:
    if not step_overrides:
        return {}
    out: dict[int, dict[str, Any]] = {}
    for raw_k, raw_v in step_overrides.items():
        try:
            idx = int(raw_k)
        except (TypeError, ValueError) as exc:
            raise MacroCompileError("invalid_argument", f"step_overrides key {raw_k!r} must be an integer step index") from exc
        if idx < 0 or idx >= total_steps:
            raise MacroCompileError(
                "invalid_argument",
                f"step_overrides index {idx} out of range [0, {total_steps - 1}]",
                details={"index": idx, "total_steps": total_steps},
            )
        if not isinstance(raw_v, Mapping):
            raise MacroCompileError("invalid_argument", f"step_overrides[{idx}] must be an object")
        out[idx] = deepcopy(dict(raw_v))
    return out


def _attempt_self_heal_step(
    backend: GuiBackend,
    profile: Mapping[str, Any],
    orig_step: Mapping[str, Any],
    failed_batch_step: Mapping[str, Any],
    active_window_rect: Sequence[int] | None,
    tried_modes: set[str],
) -> tuple[str, dict[str, Any]] | None:
    """Self-healing fallback (DISCOVER_IDEAS §3.5): AutomationId -> role -> relative position."""
    query = str(orig_step.get("query") or failed_batch_step.get("query") or "")
    aid = str(orig_step.get("automation_id") or "")
    role = str(orig_step.get("role") or failed_batch_step.get("role") or "")
    if orig_step.get("action") not in ("click_uia", "set_value") and failed_batch_step.get("action") not in ("click_uia", "set_value"):
        return None

    profile_match: Mapping[str, Any] | None = None
    for cand in _iter_profile_candidates(profile):
        c_name = str(cand.get("name") or "")
        c_aid = str(cand.get("automation_id") or "")
        if (aid and c_aid.lower() == aid.lower()) or (query and _normalize_label_for_match(c_name) == _normalize_label_for_match(query)):
            profile_match = cand
            break
    if not aid and profile_match and profile_match.get("automation_id"):
        aid = str(profile_match["automation_id"])
    if not role and profile_match and profile_match.get("role"):
        role = str(profile_match["role"])

    uia_elements: list[dict[str, Any]] = []
    if ("automation_id" not in tried_modes and aid) or ("role" not in tried_modes and role):
        try:
            u_resp = backend.call("win_gui_uia", {"max": 200, "depth": 10})
            if isinstance(u_resp, Mapping) and u_resp.get("ok"):
                uia_elements = [dict(e) for e in (u_resp.get("elements") or ()) if isinstance(e, Mapping)]
        except Exception:
            uia_elements = []

    # 1. AutomationId match in live UIA tree.
    if "automation_id" not in tried_modes and aid:
        for el in uia_elements:
            if str(el.get("automation_id") or "").lower() == aid.lower():
                patch = {"automation_id": aid, "query": str(el.get("name") or aid)}
                if el.get("role"):
                    patch["role"] = str(el["role"])
                return ("automation_id", patch)

    # 2. Control role match in live UIA tree (exact/best name or unique element of role).
    if "role" not in tried_modes and role and uia_elements:
        same_role = [el for el in uia_elements if str(el.get("role") or "").lower() == role.lower()]
        best_el: dict[str, Any] | None = None
        if len(same_role) == 1:
            best_el = same_role[0]
        elif query:
            scored = [(_similarity_score(query, str(el.get("name") or "")), el) for el in same_role]
            scored.sort(key=lambda pair: pair[0], reverse=True)
            if scored and (scored[0][0][0] > 0 or scored[0][0][1] >= 0.4):
                best_el = scored[0][1]
        if best_el and (best_el.get("name") or best_el.get("automation_id")):
            return (
                "role",
                {"role": str(best_el.get("role") or role), "query": str(best_el.get("name") or best_el.get("automation_id"))},
            )

    # 3. Relative position from profile control metadata.
    if "relative_position" not in tried_modes and profile_match and active_window_rect is not None:
        rel = profile_match.get("relative_rect")
        if isinstance(rel, (list, tuple)) and len(rel) == 4:
            rx = float(rel[0]) + float(rel[2]) / 2.0
            ry = float(rel[1]) + float(rel[3]) / 2.0
            wx, wy, ww, wh = active_window_rect
            cx, cy = int(round(wx + rx * ww)), int(round(wy + ry * wh))
            if check_window_bounds(cx, cy, active_window_rect).inside:
                return ("relative_position", {"action": "click", "anchor": "relative_coords", "relative_coords": [rx, ry]})
    return None


def _dismiss_known_modals(
    backend: GuiBackend,
    profile: Mapping[str, Any],
    status_response: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    """Pre-flight splash/welcome modal dismissal using profile['app']['dismiss_modals'] or profile['dismiss_modals']."""
    rules: list[Any] = []
    app_meta = profile.get("app")
    if isinstance(app_meta, Mapping) and app_meta.get("dismiss_modals"):
        rules.extend(app_meta["dismiss_modals"])
    if profile.get("dismiss_modals"):
        rules.extend(profile["dismiss_modals"])
    if not rules or not isinstance(status_response, Mapping):
        return []
    windows = [w for w in (status_response.get("windows") or ()) if isinstance(w, Mapping)]
    dismissed: list[dict[str, Any]] = []
    for rule in rules:
        if isinstance(rule, str):
            title_pat, combo, button = rule, "Esc", ""
        elif isinstance(rule, Mapping):
            title_pat = str(rule.get("title") or rule.get("window_title") or "")
            combo = str(rule.get("combo") or rule.get("key") or "Esc")
            button = str(rule.get("button") or rule.get("query") or "")
        else:
            continue
        if not title_pat:
            continue
        for w in windows:
            w_title = str(w.get("title") or "")
            if title_pat.lower() not in w_title.lower():
                continue
            backend.call("win_gui_focus", {"query": w_title})
            if button:
                resp = backend.call("win_gui_click_uia", {"query": button})
                method = f"click_uia:{button}"
            else:
                resp = backend.call("win_gui_key", {"combo": combo})
                method = f"key:{combo}"
            dismissed.append({"title": w_title, "rule": title_pat, "method": method, "ok": bool(resp.get("ok"))})
            break
    return dismissed


def _run_compiled_payload(
    backend: GuiBackend,
    compiled: dict[str, Any],
    *,
    stuck_detector: StuckLoopDetector | None = None,
) -> dict[str, Any]:
    """Execute compiled payload via win_gui_batch, splitting out host-side set_value steps if any."""
    steps = list(compiled["payload"]["steps"])
    if not any(s.get("action") == "set_value" for s in steps):
        resp = backend.call("win_gui_batch", compiled["payload"])
        if stuck_detector is not None and resp.get("ok"):
            uhash = (resp.get("screen") or {}).get("ui_state_hash") or resp.get("layout_hash")
            stuck = stuck_detector.record(f"macro:{compiled['macro']}", {"steps": len(steps)}, uhash)
            if stuck:
                return {"ok": False, **stuck, "completed_steps": resp.get("completed_steps", len(steps)), "raw_response": resp}
        return resp

    base_meta = {k: v for k, v in compiled["payload"].items() if k != "steps"}
    completed = 0
    last_resp: dict[str, Any] = {"ok": True}
    set_value_results: list[dict[str, Any]] = []
    idx = 0
    while idx < len(steps):
        if steps[idx].get("action") == "set_value":
            sv_step = steps[idx]
            sv_resp = _execute_set_value(backend, sv_step)
            set_value_results.append({"batch_index": idx, **sv_resp})
            if not sv_resp.get("ok"):
                sv_resp["failed_step_index"] = idx
                sv_resp["completed_steps"] = completed
                sv_resp["set_value_results"] = set_value_results
                return sv_resp
            completed += 1
            idx += 1
            continue
        seg_start = idx
        while idx < len(steps) and steps[idx].get("action") != "set_value":
            idx += 1
        seg_payload = {**base_meta, "steps": steps[seg_start:idx]}
        seg_resp = backend.call("win_gui_batch", seg_payload)
        last_resp = seg_resp
        if not seg_resp.get("ok"):
            seg_failed = seg_resp.get("failed_step_index")
            out = dict(seg_resp)
            if isinstance(seg_failed, int):
                out["failed_step_index"] = seg_start + seg_failed
            out["completed_steps"] = completed + int(seg_resp.get("completed_steps", 0) or 0)
            out["set_value_results"] = set_value_results
            return out
        completed += int(seg_resp.get("completed_steps", idx - seg_start) or (idx - seg_start))

    out = dict(last_resp)
    out.update({"ok": True, "steps_done": completed, "completed_steps": completed, "set_value_results": set_value_results})
    return out


def update_macro_stats(
    profile: dict[str, Any],
    macro_name: str,
    ok: bool,
    exec_ms: float,
) -> dict[str, Any]:
    """Update profile['macro_stats'][macro_name] with runs, success_rate, avg_exec_ms (#17)."""
    stats_map = profile.setdefault("macro_stats", {})
    prev = stats_map.get(macro_name) if isinstance(stats_map.get(macro_name), Mapping) else {}
    prev_runs = int(prev.get("runs", 0) or 0)
    prev_rate = float(prev.get("success_rate", 0.0) or 0.0)
    prev_avg = float(prev.get("avg_exec_ms", 0.0) or 0.0)
    runs = prev_runs + 1
    successes = round(prev_rate * prev_runs) + (1 if ok else 0)
    entry = {
        "runs": runs,
        "success_rate": round(successes / runs, 4),
        "avg_exec_ms": round(((prev_avg * prev_runs) + max(0.0, float(exec_ms))) / runs, 2),
    }
    stats_map[macro_name] = entry
    return entry


def _has_advanced_features(macro: Mapping[str, Any]) -> bool:
    if macro.get("on_error") or macro.get("rollback"):
        return True
    stack = list(macro.get("steps") or ())
    while stack:
        s = stack.pop()
        if not isinstance(s, Mapping):
            continue
        if s.get("action") in ADVANCED_MACRO_ACTIONS or s.get("on_error") or s.get("rollback"):
            return True
        for sub_key in ("then_steps", "else_steps", "steps", "on_error", "rollback"):
            if isinstance(s.get(sub_key), list):
                stack.extend(s[sub_key])
    return False


def _match_window_condition(status: Mapping[str, Any] | None, cond: Mapping[str, Any]) -> bool:
    if not isinstance(status, Mapping):
        return False
    scr = status.get("screen") or {}
    windows = [w for w in (status.get("windows") or ()) if isinstance(w, Mapping)]
    wt = str(cond.get("window_title") or "").lower()
    aw = str(cond.get("active_window") or "").lower()
    proc = normalize_process_name(str(cond.get("process") or "")).lower()
    if aw:
        act_t = str(scr.get("active_window") or "").lower()
        act_p = normalize_process_name(str(scr.get("active_process") or "")).lower()
        if aw not in act_t and aw not in act_p:
            return False
    if wt:
        if not any(wt in str(w.get("title") or "").lower() for w in windows):
            return False
    if proc and not wt and not aw:
        if not any(proc == normalize_process_name(str(w.get("process") or "")).lower() for w in windows):
            return False
    return bool(wt or aw or proc)


def _check_assert_file_created(path: str, *, min_bytes: int = 1) -> dict[str, Any]:
    """Verify output file exists, size >= min_bytes, and is readable / unlocked (#59)."""
    if not path or not os.path.exists(path):
        return {"ok": False, "action": "assert_file_created", "error_code": "file_missing", "error": f"File does not exist: {path}"}
    if not os.path.isfile(path):
        return {"ok": False, "action": "assert_file_created", "error_code": "file_missing", "error": f"Path is not a file: {path}"}
    try:
        size = os.path.getsize(path)
    except OSError as exc:
        return {"ok": False, "action": "assert_file_created", "error_code": "file_locked", "error": f"Cannot stat file {path}: {exc}"}
    if size < max(1, int(min_bytes)):
        return {
            "ok": False,
            "action": "assert_file_created",
            "error_code": "file_empty",
            "error": f"File {path} is too small ({size} bytes < {max(1, int(min_bytes))})",
            "size": size,
        }
    try:
        with open(path, "rb") as fh:
            fh.read(1)
    except OSError as exc:
        return {"ok": False, "action": "assert_file_created", "error_code": "file_locked", "error": f"File {path} is unreadable/locked: {exc}"}
    return {"ok": True, "action": "assert_file_created", "path": path, "size": size}


def _wait_input_idle(backend: GuiBackend, *, pid: int | None = None, timeout_ms: int = 3000, poll_ms: int = 100) -> dict[str, Any]:
    """Wait until target process/UI is idle via WaitForInputIdle or stability polling (#15)."""
    start = time.monotonic()
    tmo_ms = max(50, int(timeout_ms))
    # Try native WaitForInputIdle on Windows when a real pid is supplied.
    if os.name == "nt" and pid and int(pid) > 0:
        try:
            k32 = ctypes.windll.kernel32
            u32 = ctypes.windll.user32
            handle = k32.OpenProcess(0x0400 | 0x00100000, False, int(pid))
            if handle:
                try:
                    rc = u32.WaitForInputIdle(handle, tmo_ms)
                    if rc == 0:
                        return {
                            "ok": True,
                            "action": "wait_idle",
                            "method": "WaitForInputIdle",
                            "elapsed_ms": int(round((time.monotonic() - start) * 1000.0)),
                        }
                finally:
                    k32.CloseHandle(handle)
        except Exception:
            pass
    # Fallback: poll status + UIA snapshot until two consecutive reads match.
    deadline = start + tmo_ms / 1000.0
    prev_sig: Any = None
    polls = 0
    while True:
        polls += 1
        st = backend.call("win_gui_status", {})
        uia = backend.call("win_gui_uia", {"max": 80, "depth": 6})
        sig = (
            (st.get("screen") or {}).get("active_window") if isinstance(st, Mapping) else "",
            tuple(
                (str(e.get("role") or ""), str(e.get("name") or ""), e.get("value"))
                for e in (uia.get("elements") or ())
                if isinstance(e, Mapping)
            )
            if isinstance(uia, Mapping)
            else (),
        )
        if prev_sig is not None and sig == prev_sig:
            return {
                "ok": True,
                "action": "wait_idle",
                "method": "stability_poll",
                "polls": polls,
                "elapsed_ms": int(round((time.monotonic() - start) * 1000.0)),
            }
        prev_sig = sig
        if time.monotonic() >= deadline:
            return {
                "ok": True,
                "action": "wait_idle",
                "method": "stability_poll_timeout",
                "polls": polls,
                "elapsed_ms": int(round((time.monotonic() - start) * 1000.0)),
            }
        time.sleep(max(0.01, min(int(poll_ms), 250) / 1000.0))


def _eval_repeat_condition(backend: GuiBackend, cond: Mapping[str, Any], runtime_vars: Mapping[str, Any]) -> bool:
    if cond.get("var_equals") and isinstance(cond["var_equals"], Mapping):
        for k, v in cond["var_equals"].items():
            if str(runtime_vars.get(k, "")) != str(v):
                return False
        return True
    if cond.get("file_exists"):
        return os.path.exists(str(cond["file_exists"]))
    if any(cond.get(k) for k in ("window_title", "active_window", "process")):
        st = backend.call("win_gui_status", {})
        return _match_window_condition(st, cond)
    if any(cond.get(k) for k in ("uia_text", "element_exists", "query")):
        q = str(cond.get("element_exists") or cond.get("uia_text") or cond.get("query"))
        uia = backend.call("win_gui_uia", {"max": 200, "depth": 10})
        return _find_uia_target(uia.get("elements") or (), query=q, role=str(cond.get("role") or "")) is not None
    return False


def _execute_advanced_macro(
    backend: GuiBackend,
    profile: dict[str, Any],
    macro_name: str,
    params: Mapping[str, Any] | None,
    *,
    dry_run: bool = False,
    allow_destructive: bool = False,
    confirm: bool = False,
    _call_stack: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Execute macros using control-flow steps (#11-#16, #59) with rollback support."""
    macros = profile.get("macros") or {}
    if macro_name not in macros:
        return {"ok": False, "error_code": "macro_not_found", "error": f"Macro {macro_name!r} not found"}
    if macro_name in _call_stack:
        return {
            "ok": False,
            "error_code": "macro_recursion",
            "error": f"Recursive call_macro cycle detected for {macro_name!r}",
            "call_stack": sorted(_call_stack),
        }
    macro = macros[macro_name]
    try:
        base_ctx = _build_param_context(macro, params)
    except MacroCompileError as exc:
        return {"ok": False, "error_code": exc.error_code, "error": exc.message, "details": exc.details}

    runtime_vars: dict[str, Any] = dict(base_ctx)
    # Preserve raw list values for for_each iteration.
    for k, v in (params or {}).items():
        if isinstance(v, (list, tuple)):
            runtime_vars[str(k)] = list(v)
    default_proc = normalize_process_name(str(profile.get("process", "")))
    next_stack = _call_stack | {macro_name}
    trace: list[dict[str, Any]] = []

    def _subst_any(obj: Any) -> Any:
        str_ctx = {k: (v if isinstance(v, str) else str(v)) for k, v in runtime_vars.items()}
        if isinstance(obj, str):
            # If the string is strictly a single {{var}} and var holds a list, substitute string lazily per field.
            return _substitute_str(obj, str_ctx)
        if isinstance(obj, list):
            return [_subst_any(x) for x in obj]
        if isinstance(obj, dict):
            return {k: _subst_any(v) for k, v in obj.items()}
        return obj

    def _run_step_list(steps: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        for idx, raw_step in enumerate(steps):
            if not isinstance(raw_step, Mapping):
                return {"ok": False, "error_code": "invalid_argument", "error": f"Step {idx} must be an object"}
            act = str(raw_step.get("action") or "").strip()
            res: dict[str, Any]
            if act == "if_window":
                cond = _subst_any({k: raw_step[k] for k in ("window_title", "active_window", "process") if k in raw_step})
                st = backend.call("win_gui_status", {}) if not dry_run else {"ok": False}
                branch = raw_step.get("then_steps") if _match_window_condition(st, cond) else raw_step.get("else_steps")
                trace.append({"action": act, "branch": "then" if branch is raw_step.get("then_steps") else "else"})
                res = _run_step_list(branch or ())
            elif act == "if_element_exists":
                q = str(_subst_any(raw_step.get("query") or raw_step.get("automation_id") or ""))
                aid = str(_subst_any(raw_step.get("automation_id") or ""))
                role = str(raw_step.get("role") or "")
                found = False
                if not dry_run:
                    uia = backend.call("win_gui_uia", {"max": 200, "depth": 10})
                    found = _find_uia_target(uia.get("elements") or (), query=q, automation_id=aid, role=role) is not None
                branch = raw_step.get("then_steps") if found else raw_step.get("else_steps")
                trace.append({"action": act, "found": found})
                res = _run_step_list(branch or ())
            elif act == "for_each":
                raw_items = raw_step.get("items")
                if isinstance(raw_items, str):
                    # Variable name or placeholder.
                    var_match = _PLACEHOLDER_RE.fullmatch(raw_items.strip())
                    key_name = (var_match.group(1) or var_match.group(2)) if var_match else raw_items.strip()
                    val = runtime_vars.get(key_name, [])
                    seq = list(val) if isinstance(val, (list, tuple)) else [s.strip() for s in str(val).split(",") if s.strip()]
                elif isinstance(raw_items, (list, tuple)):
                    seq = list(raw_items)
                else:
                    seq = []
                item_var = str(raw_step.get("item_var") or "item")
                index_var = str(raw_step.get("index_var") or "index")
                cap = max(1, int(raw_step.get("max_iterations", 50)))
                res = {"ok": True}
                for i_pos, item in enumerate(seq[:cap]):
                    runtime_vars[item_var] = item
                    runtime_vars[index_var] = str(i_pos)
                    res = _run_step_list(raw_step.get("steps") or ())
                    if not res.get("ok"):
                        break
                trace.append({"action": act, "iterations": min(len(seq), cap)})
            elif act == "repeat_until":
                cap = max(1, int(raw_step.get("max_iterations", 20)))
                cond_raw = raw_step.get("condition") if isinstance(raw_step.get("condition"), Mapping) else {}
                done = False
                iters = 0
                res = {"ok": True}
                while iters < cap:
                    iters += 1
                    res = _run_step_list(raw_step.get("steps") or ())
                    if not res.get("ok"):
                        break
                    cond_sub = _subst_any(dict(cond_raw))
                    if dry_run or _eval_repeat_condition(backend, cond_sub, runtime_vars):
                        done = True
                        break
                if res.get("ok") and not done and not raw_step.get("optional"):
                    res = {
                        "ok": False,
                        "error_code": "max_iterations_exceeded",
                        "error": f"repeat_until condition not met within {cap} iteration(s)",
                    }
                trace.append({"action": act, "iterations": iters, "satisfied": done})
            elif act == "capture_text":
                save_as = str(raw_step.get("save_as") or "captured")
                captured = ""
                if not dry_run:
                    if str(raw_step.get("source") or "").lower() == "clipboard":
                        cb = backend.call("win_gui_clipboard", {"mode": "get"})
                        captured = str(cb.get("text") or "") if cb.get("ok") else ""
                    else:
                        q = str(_subst_any(raw_step.get("query") or raw_step.get("automation_id") or ""))
                        aid = str(_subst_any(raw_step.get("automation_id") or ""))
                        role = str(raw_step.get("role") or "")
                        uia = backend.call("win_gui_uia", {"max": 200, "depth": 10})
                        el = _find_uia_target(uia.get("elements") or (), query=q, automation_id=aid, role=role)
                        if el is None:
                            res = {"ok": False, "error_code": "element_not_found", "error": f"capture_text target {q or aid!r} not found"}
                            trace.append({"action": act, "ok": False})
                            if not raw_step.get("optional"):
                                return res
                        else:
                            captured = str(el["value"] if el.get("value") is not None else (el.get("name") or ""))
                pat = raw_step.get("pattern")
                if pat and captured:
                    m = re.search(str(pat), captured)
                    captured = m.group(1) if (m and m.groups()) else (m.group(0) if m else "")
                runtime_vars[save_as] = captured
                trace.append({"action": act, "save_as": save_as, "value": captured})
                res = {"ok": True, "action": act, "value": captured}
            elif act == "wait_idle":
                pid_val = int(raw_step["pid"]) if raw_step.get("pid") else None
                res = {"ok": True, "dry_run": True} if dry_run else _wait_input_idle(
                    backend, pid=pid_val, timeout_ms=int(raw_step.get("timeout_ms", 3000)), poll_ms=int(raw_step.get("poll_ms", 100))
                )
                trace.append({"action": act, "method": res.get("method", "dry_run")})
            elif act == "call_macro":
                sub_name = str(_subst_any(raw_step.get("macro") or raw_step.get("macro_name") or ""))
                sub_params = _subst_any(dict(raw_step.get("params") or {}))
                res = _execute_advanced_macro(
                    backend,
                    profile,
                    sub_name,
                    sub_params,
                    dry_run=dry_run,
                    allow_destructive=allow_destructive,
                    confirm=confirm,
                    _call_stack=next_stack,
                )
                trace.append({"action": act, "macro": sub_name, "ok": bool(res.get("ok"))})
            elif act == "assert_file_created":
                fpath = str(_subst_any(raw_step.get("path") or raw_step.get("file_path") or ""))
                min_b = int(raw_step.get("min_bytes", 1))
                res = {"ok": True, "dry_run": True, "path": fpath} if dry_run else _check_assert_file_created(fpath, min_bytes=min_b)
                trace.append({"action": act, "path": fpath, "ok": bool(res.get("ok"))})
            elif act == "set_value":
                subst = _subst_any(dict(raw_step))
                sv = _to_set_value_step(subst, default_process=default_proc, active_window_rect=None)
                res = {"ok": True, "dry_run": True} if dry_run else _execute_set_value(backend, sv)
                trace.append({"action": act, "ok": bool(res.get("ok"))})
            else:
                try:
                    subst = _subst_any(dict(raw_step))
                    _check_step_safety(subst, allow_destructive=allow_destructive, confirm=confirm)
                    bstep = _to_batch_step(subst, default_process=default_proc, active_window_rect=None)
                except MacroCompileError as exc:
                    res = {"ok": False, "error_code": exc.error_code, "error": exc.message}
                else:
                    if dry_run:
                        res = {"ok": True, "dry_run": True, "step": bstep}
                    else:
                        res = backend.call("win_gui_batch", {"steps": [bstep], **({"expect_process": default_proc} if default_proc else {})})
                trace.append({"action": act, "ok": bool(res.get("ok"))})

            if not res.get("ok"):
                step_rb = raw_step.get("on_error") or raw_step.get("rollback")
                if isinstance(step_rb, list) and step_rb and not dry_run:
                    _run_step_list(step_rb)
                if raw_step.get("optional"):
                    continue
                res.setdefault("failed_step_index", idx)
                return res
        return {"ok": True}

    outcome = _run_step_list(macro.get("steps") or ())
    if outcome.get("ok"):
        return {
            "ok": True,
            "dry_run": dry_run,
            "process": default_proc,
            "macro": macro_name,
            "vars": runtime_vars,
            "trace": trace,
        }

    rollback_steps = macro.get("on_error") or macro.get("rollback") or []
    rollback_results: list[dict[str, Any]] = []
    if rollback_steps and not dry_run:
        for rb in rollback_steps:
            try:
                rb_sub = _subst_any(dict(rb))
                rb_batch = _to_batch_step(rb_sub, default_process=default_proc, active_window_rect=None)
                rb_resp = backend.call("win_gui_batch", {"steps": [rb_batch]})
                rollback_results.append({"step": rb_batch, "ok": bool(rb_resp.get("ok"))})
            except Exception as exc:
                rollback_results.append({"step": rb, "ok": False, "error": str(exc)})
    fail_out: dict[str, Any] = {
        **outcome,
        "ok": False,
        "dry_run": dry_run,
        "process": default_proc,
        "macro": macro_name,
        "vars": runtime_vars,
        "trace": trace,
    }
    if rollback_steps:
        fail_out["rollback_executed"] = bool(not dry_run)
        fail_out["rollback_results"] = rollback_results
    return fail_out


def compile_macro(
    profile: dict[str, Any],
    macro_name: str,
    params: Mapping[str, Any] | None = None,
    *,
    active_window_rect: Sequence[int] | None = None,
    available_anchors: Iterable[str] | None = None,
    strict_process_guard: bool = True,
    allow_destructive: bool = False,
    confirm: bool = False,
    keyboard_layout: str | None = None,
    expected_layout_hash: str | None = None,
    want_shot: bool = False,
    excluded_step_anchors: Mapping[int, Iterable[str]] | None = None,
    resume_from_step: int = 0,
    step_overrides: Mapping[Any, Mapping[str, Any]] | None = None,
    policy: AppPolicy | Mapping[str, Any] | None = None,
    observe_only: bool = False,
    strict_window_bounds: bool = False,
) -> dict[str, Any]:
    """Compile a named macro from an app profile into a guarded win_gui_batch payload."""
    schema_errors = validate_profile(profile)
    if schema_errors:
        raise MacroCompileError(
            "invalid_profile",
            "App profile failed schema validation",
            details={"validation_errors": schema_errors[:10]},
        )

    macros = profile.get("macros") or {}
    if macro_name not in macros:
        raise MacroCompileError(
            "macro_not_found",
            f"Macro {macro_name!r} not found in profile '{profile.get('process')}'",
            details={"available_macros": sorted(macros.keys())},
        )

    macro = macros[macro_name]
    if (macro.get("destructive") or macro.get("require_confirm")) and not (allow_destructive or confirm):
        raise MacroCompileError(
            "confirmation_required",
            f"Macro {macro_name!r} is marked destructive/require_confirm; pass confirm=True to run.",
        )

    ctx = _build_param_context(macro, params)
    default_process = normalize_process_name(str(profile.get("process", "")))
    anchor_order = list(
        macro.get("anchor_fallback_order")
        or profile.get("anchor_fallback_order")
        or DEFAULT_ANCHOR_FALLBACK_ORDER
    )
    avail = frozenset(available_anchors if available_anchors is not None else _DEFAULT_SUPPORTED_ANCHORS)

    batch_steps: list[dict[str, Any]] = []
    step_map: list[dict[str, Any]] = []
    anchor_audit: list[dict[str, Any]] = []
    warnings: list[str] = []
    emitted_guards: list[dict[str, Any]] = []
    seen_title_waits: list[str] = []

    all_steps = list(macro["steps"])
    if not isinstance(resume_from_step, int) or isinstance(resume_from_step, bool) or resume_from_step < 0 or resume_from_step >= len(all_steps):
        raise MacroCompileError(
            "invalid_argument",
            f"resume_from_step {resume_from_step!r} out of range [0, {len(all_steps) - 1}]",
            details={"resume_from_step": resume_from_step, "total_steps": len(all_steps)},
        )
    applied_overrides = _normalize_step_overrides(step_overrides, len(all_steps))
    app_policy: AppPolicy | None = None
    if isinstance(policy, AppPolicy):
        app_policy = policy
    elif isinstance(policy, Mapping):
        app_policy = AppPolicy.from_dict(policy)

    if strict_process_guard and default_process:
        warnings.append(
            "win-ssh-gui v2.5.0 enforces expect_process natively only on click/click_uia; "
            "compiler injects wait_for(active_window=...) guards before key/type/drag/scroll/clipboard "
            "(note: active_window matches title OR process substring in v2.5.0)."
        )

    for src_idx, orig_step in enumerate(all_steps):
        if src_idx < resume_from_step:
            continue
        if not isinstance(orig_step, dict):
            raise MacroCompileError("invalid_argument", f"Macro step {src_idx} must be an object")

        effective_step = _apply_step_override(orig_step, applied_overrides[src_idx]) if src_idx in applied_overrides else orig_step
        excluded_for_step = frozenset((excluded_step_anchors or {}).get(src_idx, ()))
        chosen_raw, audit = _select_step_candidate(
            effective_step,
            anchor_order=anchor_order,
            available_anchors=avail,
            active_window_rect=active_window_rect,
            keyboard_layout=keyboard_layout,
            excluded_anchors=excluded_for_step,
        )
        subst_step = _substitute_value(chosen_raw, ctx)
        if observe_only:
            ro_verdict = check_observe_only(str(subst_step.get("action", "")), subst_step, observe_only=True)
            if not ro_verdict.allowed:
                raise MacroCompileError(ro_verdict.error_code, ro_verdict.reason, details=ro_verdict.to_dict())
        if app_policy is not None:
            pol_verdict = app_policy.check(default_process, str(subst_step.get("action", "")), subst_step)
            if not pol_verdict.allowed:
                raise MacroCompileError(pol_verdict.error_code, pol_verdict.reason, details=pol_verdict.to_dict())
        _check_step_safety(subst_step, allow_destructive=allow_destructive, confirm=confirm)

        if subst_step.get("action") == "key" and (
            bool(subst_step.get("layout_sensitive"))
            or _is_layout_sensitive_hotkey(str(subst_step.get("combo", "")))
        ):
            warnings.append(
                f"step {src_idx}: hotkey '{subst_step.get('combo')}' is layout-sensitive "
                "(may fail under non-Latin layouts such as RU); prefer Ctrl/Alt combos or relative_coords fallback."
            )

        batch_step = _to_batch_step(
            subst_step,
            default_process=default_process,
            active_window_rect=active_window_rect,
        )
        act = batch_step["action"]
        if strict_window_bounds and act in ("click", "scroll") and "x" in batch_step and "y" in batch_step:
            b_verdict = check_window_bounds(batch_step["x"], batch_step["y"], active_window_rect)
            if not b_verdict.inside:
                raise MacroCompileError(b_verdict.error_code, b_verdict.reason, details=b_verdict.to_dict())
        audit_entry = {"source_step_index": src_idx, **audit}
        anchor_audit.append(audit_entry)

        # Inject active_window guard before non-native-guarded mutating steps.
        if strict_process_guard and act in _COMPILE_MUTATING_ACTIONS and act not in NATIVE_EXPECT_PROCESS_ACTIONS:
            exp_proc = batch_step.get("expect_process", "")
            if exp_proc:
                already_guarded = False
                if batch_steps:
                    prev = batch_steps[-1]
                    if prev.get("action") == "focus" and normalize_process_name(str(prev.get("query", ""))).lower() == exp_proc.lower():
                        already_guarded = True
                    elif prev.get("action") == "wait_for" and str(prev.get("active_window", "")).lower() == exp_proc.lower():
                        already_guarded = True
                if not already_guarded:
                    guard_step = {
                        "action": "wait_for",
                        "active_window": exp_proc,
                        "timeout_ms": int(subst_step.get("timeout_ms", 2000)),
                        "poll_ms": int(subst_step.get("poll_ms", 100)),
                    }
                    batch_steps.append(guard_step)
                    step_map.append(
                        {
                            "batch_index": len(batch_steps) - 1,
                            "source_step_index": src_idx,
                            "kind": "process_guard",
                            "anchor_tried": audit["selected"],
                            "fallback_candidates": audit["fallback_candidates"],
                            "expected_process": exp_proc,
                        }
                    )
                    emitted_guards.append({"before_batch_index": len(batch_steps), "expect_process": exp_proc, "via": "wait_for"})

        batch_steps.append(batch_step)
        step_map.append(
            {
                "batch_index": len(batch_steps) - 1,
                "source_step_index": src_idx,
                "kind": "action",
                "action": act,
                "anchor_tried": audit["selected"],
                "fallback_candidates": audit["fallback_candidates"],
                "description": subst_step.get("description", ""),
            }
        )

        # Compile post-step conditional waits.
        tmo = int(subst_step.get("timeout_ms", 5000))
        poll = int(subst_step.get("poll_ms", 200))
        exclude_title = str(subst_step.get("exclude_title") or "").strip()
        title_regex = str(subst_step.get("title_regex") or "").strip()
        if title_regex:
            try:
                re.compile(title_regex)
            except re.error as exc:
                raise MacroCompileError(
                    "invalid_argument",
                    f"step {src_idx}: invalid title_regex {title_regex!r}: {exc}",
                    details={"source_step_index": src_idx, "title_regex": title_regex},
                ) from exc
        if exclude_title or title_regex:
            warnings.append(
                f"step {src_idx}: exclude_title/title_regex forwarded natively to wait_for "
                "(supported in win-ssh-gui >= 2.6.0) and preserved in step_map for defense-in-depth checks."
            )
        post_waits: list[dict[str, Any]] = []
        if subst_step.get("expect_window"):
            post_waits.append({"action": "wait_for", "window_title": subst_step["expect_window"], "timeout_ms": tmo, "poll_ms": poll})
        if subst_step.get("expect_active_window"):
            post_waits.append({"action": "wait_for", "active_window": subst_step["expect_active_window"], "timeout_ms": tmo, "poll_ms": poll})
        if subst_step.get("expect_uia_text"):
            post_waits.append({"action": "wait_for", "uia_text": subst_step["expect_uia_text"], "timeout_ms": tmo, "poll_ms": poll})
        if subst_step.get("verify"):
            post_waits.append(_parse_verify_clause(str(subst_step["verify"]), timeout_ms=tmo, poll_ms=poll))

        for pw in post_waits:
            if exclude_title:
                pw["exclude_title"] = exclude_title
            if title_regex:
                pw["title_regex"] = title_regex
            wt_val = str(pw.get("window_title") or pw.get("active_window") or "").strip()
            if wt_val:
                wt_low = wt_val.lower()
                for prev_t in seen_title_waits:
                    prev_low = prev_t.lower()
                    if wt_low != prev_low and (wt_low in prev_low or prev_low in wt_low):
                        warnings.append(
                            f"step {src_idx}: SPA substring trap risk — wait title '{wt_val}' overlaps "
                            f"earlier wait '{prev_t}'; use a unique substring or exclude_title/title_regex hint."
                        )
                        break
                seen_title_waits.append(wt_val)
            batch_steps.append(pw)
            sm_entry: dict[str, Any] = {
                "batch_index": len(batch_steps) - 1,
                "source_step_index": src_idx,
                "kind": "post_condition",
                "anchor_tried": audit["selected"],
                "fallback_candidates": audit["fallback_candidates"],
                "wait_condition": {k: v for k, v in pw.items() if k != "action"},
            }
            if exclude_title:
                sm_entry["exclude_title"] = exclude_title
            if title_regex:
                sm_entry["title_regex"] = title_regex
            step_map.append(sm_entry)

    if macro.get("post_condition"):
        macro_pc = _substitute_str(str(macro["post_condition"]), ctx)
        pc_step = _parse_verify_clause(macro_pc)
        pc_wt = str(pc_step.get("window_title") or pc_step.get("active_window") or "").strip()
        if pc_wt:
            pc_low = pc_wt.lower()
            for prev_t in seen_title_waits:
                prev_low = prev_t.lower()
                if pc_low != prev_low and (pc_low in prev_low or prev_low in pc_low):
                    warnings.append(
                        f"macro post_condition: SPA substring trap risk — wait title '{pc_wt}' overlaps "
                        f"earlier wait '{prev_t}'; use a unique substring or exclude_title/title_regex hint."
                    )
                    break
            seen_title_waits.append(pc_wt)
        batch_steps.append(pc_step)
        step_map.append(
            {
                "batch_index": len(batch_steps) - 1,
                "source_step_index": len(macro["steps"]) - 1,
                "kind": "macro_post_condition",
                "anchor_tried": anchor_audit[-1]["selected"] if anchor_audit else "",
                "fallback_candidates": anchor_audit[-1]["fallback_candidates"] if anchor_audit else [],
                "wait_condition": {k: v for k, v in pc_step.items() if k != "action"},
            }
        )

    if len(batch_steps) > MAX_BATCH_STEPS:
        raise MacroCompileError(
            "batch_too_large",
            f"Compiled macro expanded to {len(batch_steps)} steps, exceeding win_gui_batch limit ({MAX_BATCH_STEPS})",
            details={"compiled_steps": len(batch_steps), "limit": MAX_BATCH_STEPS},
        )

    payload: dict[str, Any] = {"steps": batch_steps}
    if strict_process_guard and default_process:
        payload["expect_process"] = default_process
    if expected_layout_hash:
        payload["expected_layout_hash"] = expected_layout_hash
    if want_shot:
        payload["want_shot"] = True

    compiled_out: dict[str, Any] = {
        "process": default_process,
        "macro": macro_name,
        "params": dict(params or {}),
        "payload": payload,
        "step_map": step_map,
        "anchor_audit": anchor_audit,
        "injected_guards": emitted_guards,
        "warnings": warnings,
    }
    if resume_from_step:
        compiled_out["resume_from_step"] = resume_from_step
    if applied_overrides:
        compiled_out["applied_overrides"] = applied_overrides
    return compiled_out


def _valid_rect(rect: Any) -> list[int] | None:
    if isinstance(rect, list) and len(rect) == 4 and rect[2] > 0 and rect[3] > 0:
        return [int(v) for v in rect]
    return None


def _inspect_runtime_context(backend: GuiBackend, process: str) -> tuple[list[int] | None, str | None]:
    """Single win_gui_status call returning (best_window_rect, detected_keyboard_layout).

    Window priority matches discover.py:
    1. Active foreground window matching process + title with valid rect.
    2. First non-minimized window of process with valid rect.
    3. First window of process with valid rect.
    """
    st = backend.call("win_gui_status", {})
    if not st.get("ok"):
        return None, None

    screen = st.get("screen") or {}
    detected_layout_raw = (
        screen.get("keyboard_layout")
        or st.get("keyboard_layout")
        or screen.get("input_lang")
        or ""
    )
    detected_layout = str(detected_layout_raw).strip() or None

    want = normalize_process_name(process).lower()
    if not want:
        return None, detected_layout

    active_proc = normalize_process_name(str(screen.get("active_process", ""))).lower()
    active_title = str(screen.get("active_window", ""))
    candidates = [
        w for w in (st.get("windows") or [])
        if normalize_process_name(str(w.get("process", ""))).lower() == want
    ]

    # 1. Active foreground window match.
    if active_proc == want:
        for w in candidates:
            if str(w.get("title", "")) == active_title:
                r = _valid_rect(w.get("rect"))
                if r is not None:
                    return r, detected_layout

    # 2. First non-minimized window match.
    for w in candidates:
        if not w.get("minimized", False):
            r = _valid_rect(w.get("rect"))
            if r is not None:
                return r, detected_layout

    # 3. Any matching window with valid rect.
    for w in candidates:
        r = _valid_rect(w.get("rect"))
        if r is not None:
            return r, detected_layout

    return None, detected_layout


def _find_window_rect(backend: GuiBackend, process: str) -> list[int] | None:
    rect, _layout = _inspect_runtime_context(backend, process)
    return rect


def win_gui_run_macro(
    backend: GuiBackend,
    profile: dict[str, Any],
    macro_name: str,
    params: Mapping[str, Any] | None = None,
    *,
    dry_run: bool = False,
    strict_process_guard: bool = True,
    allow_destructive: bool = False,
    confirm: bool = False,
    available_anchors: Iterable[str] | None = None,
    active_window_rect: Sequence[int] | None = None,
    keyboard_layout: str | None = None,
    expected_layout_hash: str | None = None,
    want_shot: bool = False,
    auto_fallback: bool = False,
    max_fallback_retries: int = 2,
    resume_from_step: int = 0,
    step_overrides: Mapping[Any, Mapping[str, Any]] | None = None,
    auto_focus: bool = False,
    dismiss_modals: bool = False,
    policy: AppPolicy | Mapping[str, Any] | None = None,
    observe_only: bool = False,
    strict_window_bounds: bool = False,
    stuck_detector: StuckLoopDetector | None = None,
    coordinator: ConcurrencyCoordinator | None = None,
    agent_id: str = "default",
) -> dict[str, Any]:
    """Compile and optionally execute a macro from an app profile via win_gui_batch.

    When dry_run=False and a ConcurrencyCoordinator is provided (or exposed by
    backend.coordinator), the entire rect lookup + win_gui_batch execution runs
    under a single exclusive lock so two agents never interleave input.
    """
    macros_map = profile.get("macros") or {}
    if macro_name in macros_map and _has_advanced_features(macros_map[macro_name]):
        return _execute_advanced_macro(
            backend,
            profile,
            macro_name,
            params,
            dry_run=dry_run,
            allow_destructive=allow_destructive,
            confirm=confirm,
        )

    coord = coordinator if coordinator is not None else getattr(backend, "coordinator", None)
    if dry_run:
        lease = coord.parallel_safe(agent_id=agent_id, label="win_gui_run_macro:dry_run") if coord is not None else nullcontext()
        with lease:
            try:
                compiled = compile_macro(
                    profile,
                    macro_name,
                    params,
                    active_window_rect=active_window_rect,
                    available_anchors=available_anchors,
                    strict_process_guard=strict_process_guard,
                    allow_destructive=allow_destructive,
                    confirm=confirm,
                    keyboard_layout=keyboard_layout,
                    expected_layout_hash=expected_layout_hash,
                    want_shot=want_shot,
                    resume_from_step=resume_from_step,
                    step_overrides=step_overrides,
                    policy=policy,
                    observe_only=observe_only,
                    strict_window_bounds=strict_window_bounds,
                )
            except MacroCompileError as exc:
                return {
                    "ok": False,
                    "dry_run": True,
                    "error_code": exc.error_code,
                    "error": exc.message,
                    "details": exc.details,
                }
            return {
                "ok": True,
                "dry_run": True,
                "agent_id": agent_id,
                **compiled,
            }

    lease = coord.exclusive(agent_id=agent_id, label=f"macro:{macro_name}") if coord is not None else nullcontext()
    excluded_step_anchors: dict[int, set[str]] = {}
    runtime_overrides: dict[int, dict[str, Any]] = dict(
        {int(k): deepcopy(dict(v)) for k, v in (step_overrides or {}).items()}
    ) if step_overrides else {}
    tried_self_heal_modes: dict[int, set[str]] = {}
    auto_fallback_history: list[dict[str, Any]] = []
    dismissed_modals: list[dict[str, Any]] = []
    retry_limit = max(0, int(max_fallback_retries))
    retries_used = 0
    compiled: dict[str, Any] = {}
    resp: dict[str, Any] = {}
    last_status: dict[str, Any] | None = None

    def _build_patch_suggestion() -> dict[str, Any] | None:
        if not step_overrides:
            return None
        macro_steps = list(profile.get("macros", {}).get(macro_name, {}).get("steps", []))
        norm_ov = _normalize_step_overrides(step_overrides, len(macro_steps))
        patched = [
            _apply_step_override(s, norm_ov[i]) if i in norm_ov else deepcopy(s)
            for i, s in enumerate(macro_steps)
        ]
        idxs = ", ".join(str(i) for i in sorted(norm_ov))
        return {
            "process": compiled["process"],
            "macro": macro_name,
            "step_overrides": {str(k): v for k, v in norm_ov.items()},
            "patched_steps": patched,
            "hint": (
                f"Macro '{macro_name}' succeeded with override(s) on step(s) {idxs}; "
                f"save via record_macro(profile, '{macro_name}', ..., overwrite=True)."
            ),
        }

    with lease:
        rect = active_window_rect
        detected_layout: str | None = None
        target_proc = normalize_process_name(str(profile.get("process", "")))
        if rect is None or keyboard_layout is None or auto_focus or dismiss_modals:
            st_cand = backend.call("win_gui_status", {})
            if isinstance(st_cand, dict) and st_cand.get("ok"):
                last_status = st_cand
                if dismiss_modals:
                    dismissed_modals = _dismiss_known_modals(backend, profile, last_status)
                if auto_focus and target_proc:
                    cur_proc = normalize_process_name(str((last_status.get("screen") or {}).get("active_process", ""))).lower()
                    if cur_proc != target_proc.lower():
                        backend.call("win_gui_focus", {"query": target_proc})
                        refreshed = backend.call("win_gui_status", {})
                        if isinstance(refreshed, dict) and refreshed.get("ok"):
                            last_status = refreshed
                screen = last_status.get("screen") or {}
                detected_layout = str(
                    screen.get("keyboard_layout") or last_status.get("keyboard_layout") or screen.get("input_lang") or ""
                ).strip() or None
                if rect is None and target_proc:
                    want = target_proc.lower()
                    active_proc = normalize_process_name(str(screen.get("active_process", ""))).lower()
                    active_title = str(screen.get("active_window", ""))
                    cands = [
                        w for w in (last_status.get("windows") or [])
                        if normalize_process_name(str(w.get("process", ""))).lower() == want
                    ]
                    chosen_r: list[int] | None = None
                    if active_proc == want:
                        for w in cands:
                            if str(w.get("title", "")) == active_title:
                                chosen_r = _valid_rect(w.get("rect"))
                                if chosen_r is not None:
                                    break
                    if chosen_r is None:
                        for w in cands:
                            if not w.get("minimized", False):
                                chosen_r = _valid_rect(w.get("rect"))
                                if chosen_r is not None:
                                    break
                    if chosen_r is None:
                        for w in cands:
                            chosen_r = _valid_rect(w.get("rect"))
                            if chosen_r is not None:
                                break
                    rect = chosen_r
        effective_layout = keyboard_layout if keyboard_layout is not None else detected_layout

        while True:
            try:
                compiled = compile_macro(
                    profile,
                    macro_name,
                    params,
                    active_window_rect=rect,
                    available_anchors=available_anchors,
                    strict_process_guard=strict_process_guard,
                    allow_destructive=allow_destructive,
                    confirm=confirm,
                    keyboard_layout=effective_layout,
                    expected_layout_hash=expected_layout_hash,
                    want_shot=want_shot,
                    excluded_step_anchors=excluded_step_anchors,
                    resume_from_step=resume_from_step,
                    step_overrides=runtime_overrides or None,
                    policy=policy,
                    observe_only=observe_only,
                    strict_window_bounds=strict_window_bounds,
                )
            except MacroCompileError as exc:
                err_out: dict[str, Any] = {
                    "ok": False,
                    "dry_run": False,
                    "agent_id": agent_id,
                    "error_code": exc.error_code,
                    "error": exc.message,
                    "details": exc.details,
                }
                if auto_fallback_history:
                    err_out["auto_fallback_used"] = True
                    err_out["auto_fallback_history"] = auto_fallback_history
                return err_out

            if auto_fallback_history:
                last_hist = auto_fallback_history[-1]
                if "retried_with_anchor" not in last_hist:
                    src_i = int(last_hist["source_step_index"])
                    for aud in compiled["anchor_audit"]:
                        if aud.get("source_step_index") == src_i:
                            last_hist["retried_with_anchor"] = aud.get("selected", "")
                            break

            resp = _run_compiled_payload(backend, compiled, stuck_detector=stuck_detector)
            if resp.get("ok") or not auto_fallback or retries_used >= retry_limit:
                break

            failed_idx = resp.get("failed_step_index")
            step_info_retry: dict[str, Any] | None = None
            if isinstance(failed_idx, int) and 0 <= failed_idx < len(compiled["step_map"]):
                step_info_retry = compiled["step_map"][failed_idx]
            err_code_retry = str(resp.get("error_code", "batch_failed"))
            if err_code_retry not in ("element_not_found", "wait_timeout") or step_info_retry is None:
                break
            src_idx_retry = int(step_info_retry["source_step_index"])
            if step_info_retry.get("fallback_candidates"):
                failed_anchor = str(step_info_retry.get("anchor_tried") or "")
                if not failed_anchor:
                    break
                excluded_step_anchors.setdefault(src_idx_retry, set()).add(failed_anchor)
                auto_fallback_history.append(
                    {
                        "attempt": retries_used + 1,
                        "source_step_index": src_idx_retry,
                        "failed_batch_index": failed_idx,
                        "error_code": err_code_retry,
                        "failed_anchor": failed_anchor,
                        "remaining_fallbacks": list(step_info_retry["fallback_candidates"]),
                    }
                )
                retries_used += 1
                continue

            # Self-healing fallback when explicit anchor fallbacks are absent/exhausted.
            steps_list_r = profile.get("macros", {}).get(macro_name, {}).get("steps", [])
            orig_s = steps_list_r[src_idx_retry] if 0 <= src_idx_retry < len(steps_list_r) else {}
            batch_s = compiled["payload"]["steps"][failed_idx] if isinstance(failed_idx, int) and 0 <= failed_idx < len(compiled["payload"]["steps"]) else {}
            tried_modes = tried_self_heal_modes.setdefault(src_idx_retry, set())
            heal = _attempt_self_heal_step(backend, profile, orig_s, batch_s, rect, tried_modes)
            if heal is None:
                break
            heal_mode, heal_patch = heal
            tried_modes.add(heal_mode)
            base_ov = runtime_overrides.get(src_idx_retry, orig_s)
            runtime_overrides[src_idx_retry] = _apply_step_override(base_ov, heal_patch)
            auto_fallback_history.append(
                {
                    "attempt": retries_used + 1,
                    "source_step_index": src_idx_retry,
                    "failed_batch_index": failed_idx,
                    "error_code": err_code_retry,
                    "self_heal_mode": heal_mode,
                    "retried_with_anchor": str(heal_patch.get("anchor") or heal_mode),
                }
            )
            retries_used += 1

    if resp.get("ok"):
        # Enforce final SPA exclude_title / title_regex post-condition against resp["screen"].
        last_step = compiled["step_map"][-1] if compiled["step_map"] else None
        if last_step and last_step.get("kind") in ("post_condition", "macro_post_condition"):
            excl = str(last_step.get("exclude_title") or "").strip()
            treg = str(last_step.get("title_regex") or "").strip()
            if excl or treg:
                actual_title = str((resp.get("screen") or {}).get("active_window", ""))
                mismatch_reason = ""
                if excl and excl.lower() in actual_title.lower():
                    mismatch_reason = f"active_window {actual_title!r} still contains excluded substring {excl!r}"
                elif treg and not re.search(treg, actual_title):
                    mismatch_reason = f"active_window {actual_title!r} did not match title_regex {treg!r}"
                if mismatch_reason:
                    pc_fail: dict[str, Any] = {
                        "ok": False,
                        "dry_run": False,
                        "process": compiled["process"],
                        "macro": macro_name,
                        "error_code": "post_condition_mismatch",
                        "error": f"Final post-condition failed: {mismatch_reason}",
                        "actual_active_window": actual_title,
                        "failed_batch_index": last_step["batch_index"],
                        "failed_step": last_step,
                        "completed_steps": resp.get("completed_steps", len(compiled["payload"]["steps"])),
                        "anchor_tried": last_step.get("anchor_tried", ""),
                        "fallback_candidates": last_step.get("fallback_candidates", []),
                        "hint": "Final active_window failed SPA exclude_title/title_regex check; inspect screen and re-plan.",
                        "warnings": compiled["warnings"],
                        "raw_response": resp,
                    }
                    if auto_fallback_history:
                        pc_fail["auto_fallback_used"] = True
                        pc_fail["auto_fallback_history"] = auto_fallback_history
                    pc_fail["diagnostic_packet"] = explain_failure(
                        pc_fail,
                        profile=profile,
                        status_response=last_status,
                        macro_name=macro_name,
                        process=compiled["process"],
                    )
                    return pc_fail

        ok_out: dict[str, Any] = {
            "ok": True,
            "dry_run": False,
            "process": compiled["process"],
            "macro": macro_name,
            "steps_done": resp.get("steps_done", len(compiled["payload"]["steps"])),
            "completed_steps": resp.get("completed_steps", len(compiled["payload"]["steps"])),
            "anchor_audit": compiled["anchor_audit"],
            "warnings": compiled["warnings"],
            "screen": resp.get("screen"),
            "layout_hash": resp.get("layout_hash"),
            "raw_response": resp,
        }
        if resume_from_step:
            ok_out["resume_from_step"] = resume_from_step
        if dismissed_modals:
            ok_out["dismissed_modals"] = dismissed_modals
        patch_suggestion = _build_patch_suggestion()
        if patch_suggestion is not None:
            ok_out["patch_macro_suggestion"] = patch_suggestion
        if auto_fallback_history:
            ok_out["auto_fallback_used"] = True
            ok_out["auto_fallback_history"] = auto_fallback_history
        return ok_out

    failed_idx = resp.get("failed_step_index")
    step_info: dict[str, Any] | None = None
    if isinstance(failed_idx, int) and 0 <= failed_idx < len(compiled["step_map"]):
        step_info = compiled["step_map"][failed_idx]
    error_code = str(resp.get("error_code", "batch_failed"))
    src_step = None
    if step_info is not None:
        src_idx = step_info["source_step_index"]
        steps_list = profile.get("macros", {}).get(macro_name, {}).get("steps", [])
        if 0 <= src_idx < len(steps_list):
            src_step = steps_list[src_idx]

    fail_out: dict[str, Any] = {
        "ok": False,
        "dry_run": False,
        "process": compiled["process"],
        "macro": macro_name,
        "error_code": error_code,
        "error": resp.get("error", "win_gui_batch failed"),
        "failed_batch_index": failed_idx,
        "failed_step": step_info,
        "completed_steps": resp.get("completed_steps", 0),
        "anchor_tried": step_info.get("anchor_tried", "") if step_info else "",
        "fallback_candidates": step_info.get("fallback_candidates", []) if step_info else [],
        "hint": resp.get("hint") or _hint_for_error(error_code, src_step, step_info),
        "warnings": compiled["warnings"],
        "raw_response": resp,
    }
    if auto_fallback_history:
        fail_out["auto_fallback_used"] = True
        fail_out["auto_fallback_history"] = auto_fallback_history
    if dismissed_modals:
        fail_out["dismissed_modals"] = dismissed_modals
    fail_out["diagnostic_packet"] = explain_failure(
        fail_out,
        profile=profile,
        step_params=src_step,
        backend=backend,
        status_response=last_status,
        macro_name=macro_name,
        process=compiled["process"],
    )
    return fail_out
