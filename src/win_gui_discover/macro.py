"""win_gui_run_macro compiler and executor targeting win_gui_batch."""

from __future__ import annotations

import ntpath
import re
from contextlib import nullcontext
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
from .safety import check_dangerous_hotkey, check_destructive_label
from .schema import validate_profile

_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")

_DEFAULT_SUPPORTED_ANCHORS: tuple[str, ...] = ("hotkey", "uia", "relative_coords", "vision")
_ANCHOR_AGNOSTIC_ACTIONS: frozenset[str] = frozenset(
    {"focus", "wait_for", "sleep", "status", "ping", "clipboard"}
)
_NON_LATIN_LAYOUT_PREFIXES: tuple[str, ...] = ("ru", "uk", "be", "bg", "sr", "mk", "el", "he", "ar", "fa", "ja", "zh", "ko", "hi", "th")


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
        name = match.group(1)
        if name not in ctx:
            raise MacroCompileError(
                "missing_param",
                f"Unresolved placeholder '{{{name}}}' in macro step",
                details={"placeholder": name, "available_params": sorted(ctx.keys())},
            )
        return ctx[name]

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

    if strict_process_guard and default_process:
        warnings.append(
            "win-ssh-gui v2.5.0 enforces expect_process natively only on click/click_uia; "
            "compiler injects wait_for(active_window=...) guards before key/type/drag/scroll/clipboard "
            "(note: active_window matches title OR process substring in v2.5.0)."
        )

    for src_idx, orig_step in enumerate(macro["steps"]):
        if not isinstance(orig_step, dict):
            raise MacroCompileError("invalid_argument", f"Macro step {src_idx} must be an object")

        excluded_for_step = frozenset((excluded_step_anchors or {}).get(src_idx, ()))
        chosen_raw, audit = _select_step_candidate(
            orig_step,
            anchor_order=anchor_order,
            available_anchors=avail,
            active_window_rect=active_window_rect,
            keyboard_layout=keyboard_layout,
            excluded_anchors=excluded_for_step,
        )
        subst_step = _substitute_value(chosen_raw, ctx)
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
        audit_entry = {"source_step_index": src_idx, **audit}
        anchor_audit.append(audit_entry)

        # Inject active_window guard before non-native-guarded mutating steps.
        if strict_process_guard and act in MUTATING_ACTIONS and act not in NATIVE_EXPECT_PROCESS_ACTIONS:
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

    return {
        "process": default_process,
        "macro": macro_name,
        "params": dict(params or {}),
        "payload": payload,
        "step_map": step_map,
        "anchor_audit": anchor_audit,
        "injected_guards": emitted_guards,
        "warnings": warnings,
    }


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
    coordinator: ConcurrencyCoordinator | None = None,
    agent_id: str = "default",
) -> dict[str, Any]:
    """Compile and optionally execute a macro from an app profile via win_gui_batch.

    When dry_run=False and a ConcurrencyCoordinator is provided (or exposed by
    backend.coordinator), the entire rect lookup + win_gui_batch execution runs
    under a single exclusive lock so two agents never interleave input.
    """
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
    auto_fallback_history: list[dict[str, Any]] = []
    retry_limit = max(0, int(max_fallback_retries))
    retries_used = 0
    compiled: dict[str, Any] = {}
    resp: dict[str, Any] = {}

    with lease:
        rect = active_window_rect
        detected_layout: str | None = None
        if rect is None or keyboard_layout is None:
            ctx_rect, detected_layout = _inspect_runtime_context(backend, str(profile.get("process", "")))
            if rect is None:
                rect = ctx_rect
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
                src_i = int(last_hist["source_step_index"])
                for aud in compiled["anchor_audit"]:
                    if aud.get("source_step_index") == src_i:
                        last_hist["retried_with_anchor"] = aud.get("selected", "")
                        break

            resp = backend.call("win_gui_batch", compiled["payload"])
            if resp.get("ok") or not auto_fallback or retries_used >= retry_limit:
                break

            failed_idx = resp.get("failed_step_index")
            step_info_retry: dict[str, Any] | None = None
            if isinstance(failed_idx, int) and 0 <= failed_idx < len(compiled["step_map"]):
                step_info_retry = compiled["step_map"][failed_idx]
            err_code_retry = str(resp.get("error_code", "batch_failed"))
            if (
                err_code_retry not in ("element_not_found", "wait_timeout")
                or step_info_retry is None
                or not step_info_retry.get("fallback_candidates")
            ):
                break
            src_idx_retry = int(step_info_retry["source_step_index"])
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
    return fail_out
