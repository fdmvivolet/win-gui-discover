"""Batch-to-macro compiler (D4) and hotkey-based macro optimizer (#20)."""

from __future__ import annotations

import re
from copy import deepcopy
from typing import Any, Mapping, Sequence

from .safety import check_dangerous_hotkey, check_destructive_label

_PATH_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\|/(?:Users|home|tmp|var|opt|etc)/).+\.[A-Za-z0-9]{1,8}$")
_NUMBER_RE = re.compile(r"^-?\d+(?:\.\d+)?$")
_OUTPUT_HINT_RE = re.compile(r"\b(?:save|export|output|write|render|dump)\b", re.IGNORECASE)

_ALLOWED_MACRO_STEP_KEYS: frozenset[str] = frozenset(
    {
        "action",
        "anchor",
        "description",
        "process",
        "query",
        "role",
        "state",
        "combo",
        "text",
        "value",
        "automation_id",
        "readback",
        "set_value_methods",
        "mode",
        "command",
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
        "relative_coords",
        "delta",
        "delta_x",
        "uia_index",
        "annotation_id",
        "ms",
        "wait_ms",
        "timeout_ms",
        "poll_ms",
        "expect_process",
        "expect_window",
        "expect_active_window",
        "expect_uia_text",
        "exclude_title",
        "title_regex",
        "layout_sensitive",
        "verify",
        "window_title",
        "active_window",
        "uia_text",
        "frame_change",
        "optional",
        "destructive",
        "fallbacks",
    }
)

_POST_KEYS: tuple[str, ...] = (
    "expect_window",
    "expect_active_window",
    "expect_uia_text",
    "verify",
    "exclude_title",
    "title_regex",
    "timeout_ms",
    "poll_ms",
    "wait_ms",
)


def _norm_label(text: str | None) -> str:
    s = (text or "").replace("&", "").strip().lower()
    return re.sub(r"[\u2026.]+$", "", s).strip()


def _unique_param(base: str, used: dict[str, str], value: str) -> str:
    # Reuse the exact same param name if identical value already extracted.
    for existing_name, existing_val in used.items():
        if existing_val == value:
            return existing_name
    if base not in used:
        used[base] = value
        return base
    i = 2
    while f"{base}_{i}" in used:
        i += 1
    name = f"{base}_{i}"
    used[name] = value
    return name


def compile_batch_to_macro(
    batch_steps: Sequence[Mapping[str, Any]],
    macro_name: str,
    description: str = "",
    *,
    extract_paths: bool = True,
    extract_numbers: bool = True,
) -> dict[str, Any]:
    """Turn a successful win_gui_batch step list into a parameterized macro entry (D4)."""
    if not batch_steps:
        raise ValueError("batch_steps must be non-empty")
    out_steps: list[dict[str, Any]] = []
    param_defaults: dict[str, str] = {}
    params: list[str] = []
    last_context = ""

    for raw in batch_steps:
        if not isinstance(raw, Mapping) or not raw.get("action"):
            continue
        act = str(raw["action"]).strip()
        step: dict[str, Any] = {k: deepcopy(v) for k, v in raw.items() if k in _ALLOWED_MACRO_STEP_KEYS}
        if act == "click_uia" and step.get("query"):
            last_context = str(step["query"])
        elif act == "wait_for" and (step.get("window_title") or step.get("active_window")):
            last_context = str(step.get("window_title") or step.get("active_window"))
        elif act == "set_value" and step.get("query"):
            last_context = str(step["query"])

        for field in ("text", "value"):
            if field not in step or not isinstance(step[field], str):
                continue
            val = step[field].strip()
            if extract_paths and _PATH_RE.match(val):
                ctx = f"{last_context} {macro_name} {description}"
                base = "output_path" if _OUTPUT_HINT_RE.search(ctx) else "file_path"
                pname = _unique_param(base, param_defaults, val)
                if pname not in params:
                    params.append(pname)
                step[field] = f"{{{{{pname}}}}}"
            elif extract_numbers and _NUMBER_RE.match(val):
                slug = re.sub(r"[^a-z0-9]+", "_", _norm_label(str(step.get("query") or ""))).strip("_")
                base = f"{slug}_value" if slug else "value"
                pname = _unique_param(base, param_defaults, val)
                if pname not in params:
                    params.append(pname)
                step[field] = f"{{{{{pname}}}}}"
        out_steps.append(step)

    if not out_steps:
        raise ValueError("No valid batch steps found to compile")

    entry: dict[str, Any] = {
        "params": params,
        "param_defaults": param_defaults,
        "steps": out_steps,
    }
    if description:
        entry["description"] = description
    else:
        entry["description"] = f"Compiled from batch for macro '{macro_name}'"
    return entry


def _build_hotkey_lookup(profile: Mapping[str, Any]) -> tuple[dict[str, str], dict[tuple[str, ...], str]]:
    """Build (normalized_label -> combo, normalized_menu_path_tuple -> combo) for safe shortcuts."""
    by_label: dict[str, str] = {}
    by_path: dict[tuple[str, ...], str] = {}

    def _safe_combo(label: str, combo: str, destructive_flag: bool = False) -> bool:
        if not combo or destructive_flag:
            return False
        if check_dangerous_hotkey(combo).destructive:
            return False
        if label and check_destructive_label(label).destructive:
            return False
        return True

    for key, val in (profile.get("hotkeys") or {}).items():
        if isinstance(val, str):
            combo, mpath, destr = val, (), False
        elif isinstance(val, Mapping):
            combo = str(val.get("combo") or "")
            mpath = tuple(_norm_label(p) for p in (val.get("menu_path") or ()) if p)
            destr = bool(val.get("destructive"))
        else:
            continue
        label_norm = _norm_label(str(key).replace("_", " "))
        if _safe_combo(label_norm, combo, destr):
            if label_norm:
                by_label.setdefault(label_norm, combo)
            if mpath:
                by_path.setdefault(mpath, combo)
                by_label.setdefault(mpath[-1], combo)

    def _walk_menus(items: Sequence[Any], prefix: tuple[str, ...]) -> None:
        for item in items:
            if not isinstance(item, Mapping):
                continue
            label = _norm_label(str(item.get("clean_name") or item.get("name") or ""))
            cur_path = prefix + ((label,) if label else ())
            combo = str(item.get("shortcut") or item.get("accelerator_key") or "").strip()
            destr = bool(item.get("destructive") or item.get("requires_confirm"))
            if combo and label and _safe_combo(label, combo, destr):
                by_label.setdefault(label, combo)
                if cur_path:
                    by_path.setdefault(cur_path, combo)
            if item.get("items"):
                _walk_menus(item["items"], cur_path)

    _walk_menus(profile.get("menus") or (), ())
    return by_label, by_path


def optimize_macro(macro_def: Mapping[str, Any], profile: Mapping[str, Any]) -> dict[str, Any]:
    """Replace non-destructive menu-click sequences with equivalent profile hotkeys (#20)."""
    out = deepcopy(dict(macro_def))
    steps = list(out.get("steps") or [])
    if not steps:
        return out
    by_label, by_path = _build_hotkey_lookup(profile)
    if not by_label and not by_path:
        return out

    optimized: list[dict[str, Any]] = []
    i = 0
    while i < len(steps):
        cur = steps[i]
        # 1. Try matching a 2-step menu click sequence: [click_uia("File"), click_uia("Save")].
        if i + 1 < len(steps):
            nxt = steps[i + 1]
            if (
                isinstance(cur, Mapping)
                and isinstance(nxt, Mapping)
                and cur.get("action") == "click_uia"
                and nxt.get("action") == "click_uia"
            ):
                p1 = _norm_label(str(cur.get("query") or ""))
                p2 = _norm_label(str(nxt.get("query") or ""))
                combo = by_path.get((p1, p2))
                if combo and not cur.get("destructive") and not nxt.get("destructive"):
                    new_step: dict[str, Any] = {
                        "action": "key",
                        "anchor": "hotkey",
                        "combo": combo,
                        "description": f"Hotkey replacement for menu {cur.get('query')} -> {nxt.get('query')}",
                    }
                    for pk in _POST_KEYS:
                        if pk in nxt:
                            new_step[pk] = deepcopy(nxt[pk])
                    optimized.append(new_step)
                    i += 2
                    continue

        # 2. Try matching a single menu/action click_uia.
        if isinstance(cur, Mapping) and cur.get("action") == "click_uia" and not cur.get("destructive"):
            q = _norm_label(str(cur.get("query") or ""))
            combo = by_label.get(q)
            if combo:
                new_step = {
                    "action": "key",
                    "anchor": "hotkey",
                    "combo": combo,
                    "description": f"Hotkey replacement for click_uia '{cur.get('query')}'",
                }
                for pk in _POST_KEYS:
                    if pk in cur:
                        new_step[pk] = deepcopy(cur[pk])
                optimized.append(new_step)
                i += 1
                continue

        optimized.append(cur)
        i += 1

    out["steps"] = optimized
    return out
