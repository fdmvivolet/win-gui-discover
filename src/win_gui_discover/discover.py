"""win_gui_discover: passive UIA/accelerator extractor and safe top-level menu walker."""

from __future__ import annotations

from contextlib import nullcontext
from typing import Any, Callable, Iterable, Sequence

from .backend import GuiBackend
from .concurrency import ConcurrencyCoordinator
from .menu_parser import deduplicate_hotkeys, parse_menu_label
from .models import (
    DEFAULT_ANCHOR_FALLBACK_ORDER,
    PACKAGE_VERSION,
    PROFILE_SCHEMA_VERSION,
    SUPPORTED_DISCOVER_MODES,
    normalize_process_name,
    slugify_action_name,
    utc_now_iso,
)
from .safety import check_destructive_label, redact_user_path, sanitize_untrusted_text
from .schema import merge_profiles, validate_profile

ProbeFn = Callable[..., dict[str, Any]]

_BROWSER_PROCESSES: frozenset[str] = frozenset(
    {
        "firefox",
        "chrome",
        "msedge",
        "brave",
        "opera",
        "vivaldi",
        "zen",
        "waterfox",
        "chromium",
    }
)

_BROWSER_CONTEXT_MENU_LABELS: frozenset[str] = frozenset(
    {
        "open link in new tab",
        "open link in new window",
        "open link in new private window",
        "open link in incognito window",
        "save link as",
        "copy link",
        "copy link address",
        "bookmark link",
        "save image as",
        "copy image",
        "copy image address",
        "inspect",
        "inspect element",
    }
)


def _is_menu_open(screen: dict[str, Any]) -> bool:
    modal_popup = screen.get("modal_popup") or {}
    popup_host_open = isinstance(modal_popup, dict) and str(modal_popup.get("title", "")) == "PopupHost"
    return bool(screen.get("in_menu_mode", False) or screen.get("in_popup_menu", False) or popup_host_open)


def _is_hidden_context_menu_item(
    raw: dict[str, Any],
    *,
    is_browser: bool = False,
    menu_open: bool = False,
) -> bool:
    """Detect hidden/offscreen browser context-menu items that clutter UIA snapshots.

    Note: win-ssh-gui v2.5.0 may report hidden Firefox context-menu items with a non-zero
    rect and no 'offscreen' field, so when is_browser=True and no popup menu is open we
    also filter well-known browser context-menu labels.
    """
    if raw.get("role") != "MenuItem":
        return False
    rect = raw.get("rect")
    zero_rect = (
        isinstance(rect, list)
        and len(rect) == 4
        and (rect[2] <= 0 or rect[3] <= 0)
    )
    if raw.get("offscreen") and zero_rect and not raw.get("accelerator_key"):
        return True
    name_norm = str(raw.get("name", "")).strip().rstrip(".\u2026").lower()
    if name_norm in _BROWSER_CONTEXT_MENU_LABELS:
        if zero_rect or (is_browser and not menu_open):
            return True
    return False


def _rect_valid(rect: Any) -> bool:
    return (
        isinstance(rect, list)
        and len(rect) == 4
        and all(isinstance(v, (int, float)) for v in rect)
        and rect[2] > 0
        and rect[3] > 0
    )


def _compute_relative_rect(ctrl_rect: Any, win_rect: Any) -> list[float] | None:
    if not (_rect_valid(ctrl_rect) and _rect_valid(win_rect)):
        return None
    wx, wy, ww, wh = win_rect
    cx, cy, cw, ch = ctrl_rect
    rx = max(-1.0, min(2.0, round((cx - wx) / ww, 4)))
    ry = max(-1.0, min(2.0, round((cy - wy) / wh, 4)))
    rw = max(-1.0, min(2.0, round(cw / ww, 4)))
    rh = max(-1.0, min(2.0, round(ch / wh, 4)))
    return [rx, ry, rw, rh]


def _rect_iou(a: Any, b: Any) -> float:
    if not (_rect_valid(a) and _rect_valid(b)):
        return 0.0
    ax1, ay1, aw, ah = a
    bx1, by1, bw, bh = b
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax1 + aw, bx1 + bw), min(ay1 + ah, by1 + bh)
    if ix2 <= ix1 or iy2 <= iy1:
        return 0.0
    inter = (ix2 - ix1) * (iy2 - iy1)
    union = aw * ah + bw * bh - inter
    return inter / union if union > 0 else 0.0


def _match_enriched_element(base_el: dict[str, Any], enriched: list[dict[str, Any]]) -> dict[str, Any] | None:
    b_id = str(base_el.get("id", "")).strip()
    b_name = str(base_el.get("name", "")).strip()
    b_role = str(base_el.get("role", "")).strip()
    b_rect = base_el.get("rect")

    if b_id:
        for cand in enriched:
            if str(cand.get("id", "")).strip() == b_id and (not b_role or cand.get("role") == b_role):
                return cand
    if b_name:
        for cand in enriched:
            if str(cand.get("name", "")).strip() == b_name and cand.get("role") == b_role:
                if not _rect_valid(b_rect) or not _rect_valid(cand.get("rect")) or _rect_iou(b_rect, cand.get("rect")) > 0.2:
                    return cand
    if _rect_valid(b_rect):
        best: dict[str, Any] | None = None
        best_iou = 0.5
        for cand in enriched:
            if cand.get("role") == b_role:
                iou = _rect_iou(b_rect, cand.get("rect"))
                if iou > best_iou:
                    best_iou = iou
                    best = cand
        return best
    return None


def _select_target_window(
    status_resp: dict[str, Any],
    *,
    process: str = "",
    hwnd: int | None = None,
) -> dict[str, Any] | None:
    windows = list(status_resp.get("windows") or [])
    screen = status_resp.get("screen") or {}
    norm_proc = normalize_process_name(process).lower()

    if hwnd is not None and int(hwnd) != 0:
        for w in windows:
            if int(w.get("hwnd", 0) or 0) == int(hwnd):
                return dict(w)
        if int(screen.get("active_hwnd", 0) or 0) == int(hwnd):
            return {
                "process": screen.get("active_process", ""),
                "pid": screen.get("active_pid", 0),
                "title": screen.get("active_window", ""),
                "hwnd": int(hwnd),
            }
        return None

    if norm_proc:
        # Prefer active window if it matches, otherwise first non-minimized match.
        act_proc = normalize_process_name(str(screen.get("active_process", ""))).lower()
        if act_proc == norm_proc or (norm_proc in act_proc):
            for w in windows:
                if (
                    normalize_process_name(str(w.get("process", ""))).lower() == act_proc
                    and w.get("title", "") == screen.get("active_window", "")
                ):
                    return dict(w)
            return {
                "process": screen.get("active_process", ""),
                "pid": screen.get("active_pid", 0),
                "title": screen.get("active_window", ""),
            }
        matches = [
            w for w in windows
            if norm_proc in normalize_process_name(str(w.get("process", ""))).lower()
        ]
        for w in matches:
            if not w.get("minimized", False):
                return dict(w)
        return dict(matches[0]) if matches else None

    if screen.get("active_process") or screen.get("active_window"):
        for w in windows:
            if (
                w.get("process", "") == screen.get("active_process", "")
                and w.get("title", "") == screen.get("active_window", "")
            ):
                return dict(w)
        return {
            "process": screen.get("active_process", ""),
            "pid": screen.get("active_pid", 0),
            "title": screen.get("active_window", ""),
        }
    return dict(windows[0]) if windows else None


def _control_fingerprint(el: dict[str, Any]) -> tuple[str, str, str]:
    return (
        str(el.get("role", "")).strip(),
        sanitize_untrusted_text(str(el.get("name", ""))).strip(),
        str(el.get("id", el.get("automation_id", ""))).strip(),
    )


def _is_top_level_menu_candidate(ctrl: dict[str, Any], win_rect: Any) -> bool:
    if ctrl.get("role") != "MenuItem":
        return False
    name = str(ctrl.get("name", "")).strip()
    if not name:
        return False
    parent_role = str(ctrl.get("parent_role", ""))
    if parent_role == "MenuBar":
        return True
    # Skip the OS window title-bar "System" menu when it is not part of an app MenuBar.
    if name.lower() == "system" and parent_role != "MenuBar":
        return False
    # Heuristic fallback when parent_role isn't provided by win_gui_uia:
    # top-level menu bar items sit in the upper band of the window and rarely have a tab/shortcut.
    if "\t" in name or ctrl.get("accelerator_key"):
        return False
    rect = ctrl.get("rect")
    if _rect_valid(rect) and _rect_valid(win_rect):
        wy, wh = win_rect[1], win_rect[3]
        cy = rect[1] + rect[3] / 2.0
        return (cy - wy) <= min(110, max(60, wh * 0.18))
    return parent_role == ""


def _build_control_entry(
    raw: dict[str, Any],
    *,
    win_rect: Any,
    source: str,
    confidence: float,
    window_id: str,
    extra_deny_patterns: Sequence[str],
    allow_labels: Iterable[str],
) -> tuple[dict[str, Any], tuple[str, dict[str, Any]] | None]:
    raw_name = sanitize_untrusted_text(raw.get("name", ""))
    accel_raw = sanitize_untrusted_text(raw.get("accelerator_key", ""))
    access_raw = sanitize_untrusted_text(raw.get("access_key", ""))
    parsed = parse_menu_label(raw_name, accelerator_key=accel_raw, access_key=access_raw)
    verdict = check_destructive_label(
        parsed.clean_name or raw_name,
        extra_deny_patterns=extra_deny_patterns,
        allow_labels=allow_labels,
    )

    entry: dict[str, Any] = {
        "role": sanitize_untrusted_text(raw.get("role", "Unknown")) or "Unknown",
        "source": source,
        "confidence": round(confidence, 3),
        "window_id": window_id,
    }
    auto_id = sanitize_untrusted_text(raw.get("id", raw.get("automation_id", "")))
    if auto_id:
        entry["automation_id"] = auto_id
        entry["id"] = auto_id
    elif parsed.clean_name:
        entry["id"] = slugify_action_name(parsed.clean_name) or entry["role"].lower()

    if raw_name:
        entry["name"] = raw_name
    if raw.get("class_name"):
        entry["class_name"] = sanitize_untrusted_text(raw["class_name"])
    if raw.get("help_text"):
        entry["help_text"] = sanitize_untrusted_text(raw["help_text"])
    if parsed.accelerator_key:
        entry["accelerator_key"] = parsed.accelerator_key
    if parsed.access_key:
        entry["access_key"] = parsed.access_key
    if parsed.shortcut:
        entry["shortcut"] = parsed.shortcut
    if "enabled" in raw:
        entry["enabled"] = bool(raw["enabled"])
    if raw.get("is_password"):
        entry["is_password"] = True
    if _rect_valid(raw.get("rect")):
        entry["rect"] = [int(round(v)) for v in raw["rect"]]
        rel = _compute_relative_rect(entry["rect"], win_rect)
        if rel is not None:
            entry["relative_rect"] = rel
    center = raw.get("center")
    if isinstance(center, list) and len(center) == 2 and all(isinstance(v, (int, float)) for v in center):
        entry["center"] = [int(round(center[0])), int(round(center[1]))]
    if verdict.destructive:
        entry["destructive"] = True

    hotkey_item: tuple[str, dict[str, Any]] | None = None
    if parsed.shortcut:
        hk_key = slugify_action_name(parsed.clean_name or auto_id)
        if hk_key:
            hk_entry: dict[str, Any] = {
                "combo": parsed.shortcut,
                "description": parsed.clean_name or raw_name,
                "source": "uia_direct" if parsed.shortcut_source == "uia_accelerator_key" else "menu_label",
                "confidence": 0.95 if parsed.shortcut_source == "uia_accelerator_key" else 0.8,
            }
            if verdict.destructive:
                hk_entry["destructive"] = True
            hotkey_item = (hk_key, hk_entry)

    return entry, hotkey_item


def _cleanup_menu_mode(backend: GuiBackend, *, max_esc: int = 2) -> tuple[bool, int]:
    """Send Esc until menu mode and WinUI 3 PopupHost flyouts are cleared."""
    esc_sent = 0
    for _ in range(max_esc):
        backend.call("win_gui_key", {"combo": "Esc", "wait_ms": 120})
        esc_sent += 1
        st = backend.call("win_gui_status", {})
        screen = (st.get("screen") or {}) if st.get("ok") else {}
        modal_popup = screen.get("modal_popup") or {}
        popup_host_open = isinstance(modal_popup, dict) and str(modal_popup.get("title", "")) == "PopupHost"
        if not screen.get("in_menu_mode", False) and not screen.get("in_popup_menu", False) and not popup_host_open:
            return True, esc_sent
    return False, esc_sent


def _ensure_process_foreground(
    backend: GuiBackend,
    target_process: str,
    focus_query: str,
) -> tuple[bool, dict[str, Any]]:
    st = backend.call("win_gui_status", {})
    if not st.get("ok"):
        return False, st
    if st.get("locked"):
        return False, {"ok": False, "error_code": "locked", "error": "Desktop is locked"}
    screen = st.get("screen") or {}
    cur_proc = normalize_process_name(str(screen.get("active_process", ""))).lower()
    want_proc = normalize_process_name(target_process).lower()
    if want_proc and cur_proc == want_proc:
        return True, st
    if not focus_query:
        return False, {"ok": False, "error_code": "wrong_target", "error": f"Expected '{target_process}', got '{cur_proc}'"}
    foc = backend.call("win_gui_focus", {"query": focus_query})
    if not foc.get("ok"):
        return False, foc
    st2 = backend.call("win_gui_status", {})
    screen2 = (st2.get("screen") or {}) if st2.get("ok") else (foc.get("screen") or {})
    cur2 = normalize_process_name(str(screen2.get("active_process", ""))).lower()
    if want_proc and cur2 != want_proc:
        return False, {
            "ok": False,
            "error_code": "wrong_target",
            "error": f"Focus did not land on '{target_process}' (active: '{cur2}')",
        }
    return True, st2 if st2.get("ok") else foc


def win_gui_discover(
    backend: GuiBackend,
    *,
    process: str = "",
    hwnd: int | None = None,
    mode: str = "passive",
    depth: int = 8,
    max_elements: int = 150,
    max_menus: int = 12,
    timeout_ms: int = 3000,
    uia_enrich: bool = True,
    probe_fn: ProbeFn | None = None,
    version: str | None = None,
    extra_deny_patterns: Sequence[str] = (),
    allow_labels: Iterable[str] = (),
    existing_profile: dict[str, Any] | None = None,
    filter_hidden_context_menus: bool = True,
    coordinator: ConcurrencyCoordinator | None = None,
    agent_id: str = "default",
) -> dict[str, Any]:
    """Discover an application's capability map and return a validated profile + diagnostics."""
    norm_mode = (mode or "passive").strip().lower()
    if norm_mode == "deep":
        return {
            "ok": False,
            "error_code": "not_implemented",
            "error": "mode='deep' active crawler (RFC Layer 3) is out of MVP scope; use 'passive' or 'menus'.",
        }
    if norm_mode not in SUPPORTED_DISCOVER_MODES:
        return {
            "ok": False,
            "error_code": "invalid_argument",
            "error": f"Unsupported discover mode {mode!r}; expected one of {list(SUPPORTED_DISCOVER_MODES)}",
        }

    coord = coordinator if coordinator is not None else getattr(backend, "coordinator", None)
    lease = (
        coord.acquire("win_gui_discover", {"mode": norm_mode}, agent_id=agent_id)
        if coord is not None
        else nullcontext("uncoordinated")
    )
    with lease:
        return _run_discover_locked(
            backend,
            process=process,
            hwnd=hwnd,
            norm_mode=norm_mode,
            depth=depth,
            max_elements=max_elements,
            max_menus=max_menus,
            timeout_ms=timeout_ms,
            uia_enrich=uia_enrich,
            probe_fn=probe_fn,
            version=version,
            extra_deny_patterns=extra_deny_patterns,
            allow_labels=allow_labels,
            existing_profile=existing_profile,
            filter_hidden_context_menus=filter_hidden_context_menus,
        )


def _run_discover_locked(
    backend: GuiBackend,
    *,
    process: str,
    hwnd: int | None,
    norm_mode: str,
    depth: int,
    max_elements: int,
    max_menus: int,
    timeout_ms: int,
    uia_enrich: bool,
    probe_fn: ProbeFn | None,
    version: str | None,
    extra_deny_patterns: Sequence[str],
    allow_labels: Iterable[str],
    existing_profile: dict[str, Any] | None,
    filter_hidden_context_menus: bool,
) -> dict[str, Any]:
    warnings: list[str] = []
    status = backend.call("win_gui_status", {})
    if not status.get("ok"):
        return {
            "ok": False,
            "error_code": status.get("error_code", "status_failed"),
            "error": status.get("error", "win_gui_status failed"),
        }
    if status.get("locked"):
        return {
            "ok": False,
            "error_code": "locked",
            "error": "Desktop is locked; stop and ask the user to unlock.",
        }

    target_win = _select_target_window(status, process=process, hwnd=hwnd)
    if target_win is None:
        return {
            "ok": False,
            "error_code": "window_not_found",
            "error": f"No visible window matched process={process!r} hwnd={hwnd!r}",
        }

    target_process = normalize_process_name(str(target_win.get("process") or process or "unknown"))
    target_title = sanitize_untrusted_text(str(target_win.get("title", "")))
    target_pid = int(target_win.get("pid", 0) or 0)
    target_hwnd = int(target_win.get("hwnd", 0) or 0)
    focus_query = target_title or target_process

    if process or hwnd is not None:
        if norm_mode == "passive":
            # Stay strictly non-intrusive in passive mode (never call win_gui_focus under parallel_safe).
            screen_now = status.get("screen") or {}
            cur_proc = normalize_process_name(str(screen_now.get("active_process", ""))).lower()
            if cur_proc != target_process.lower():
                return {
                    "ok": False,
                    "error_code": "wrong_target",
                    "error": (
                        f"mode='passive' is strictly non-intrusive and will not focus '{target_process}' "
                        f"(active: '{cur_proc}'). Focus the window first or use mode='menus'."
                    ),
                }
        else:
            ok_fg, fg_resp = _ensure_process_foreground(backend, target_process, focus_query)
            if not ok_fg:
                return {
                    "ok": False,
                    "error_code": fg_resp.get("error_code", "focus_failed"),
                    "error": fg_resp.get("error", "Failed to focus target window"),
                }
            # Refresh target rect from post-focus status.
            refreshed = _select_target_window(fg_resp, process=target_process, hwnd=hwnd)
            if refreshed:
                target_win = refreshed
                target_title = sanitize_untrusted_text(str(target_win.get("title", target_title)))

    win_rect = target_win.get("rect")
    win_ssh_gui_version = str(status.get("version", "unknown"))

    # L1a: win_gui_uia from win-ssh-gui.
    uia_resp = backend.call(
        "win_gui_uia",
        {
            "depth": max(1, min(16, int(depth))),
            "max": max(1, min(300, int(max_elements))),
            "timeout_ms": max(200, min(10000, int(timeout_ms))),
        },
    )
    if not uia_resp.get("ok"):
        return {
            "ok": False,
            "error_code": uia_resp.get("error_code", "uia_failed"),
            "error": uia_resp.get("error", "win_gui_uia failed"),
        }

    base_elements = list(uia_resp.get("elements") or [])
    is_browser = target_process.lower() in _BROWSER_PROCESSES
    uia_screen = uia_resp.get("screen") or status.get("screen") or {}
    menu_open = _is_menu_open(uia_screen)
    filtered_hidden_menu_items = 0
    if filter_hidden_context_menus:
        kept_base = []
        for el in base_elements:
            if _is_hidden_context_menu_item(el, is_browser=is_browser, menu_open=menu_open):
                filtered_hidden_menu_items += 1
            else:
                kept_base.append(el)
        base_elements = kept_base

    if uia_resp.get("timed_out"):
        warnings.append("win_gui_uia timed out before completing traversal (partial results)")
    if uia_resp.get("truncated"):
        warnings.append(
            f"win_gui_uia truncated at {len(uia_resp.get('elements') or [])} element(s) "
            "(requested max=" + str(max_elements) + ")"
        )

    dom_elements_found = sum(
        1
        for el in base_elements
        if el.get("role") in ("Document", "Hyperlink", "DataItem", "ListItem")
        and not el.get("offscreen")
        and (not isinstance(el.get("rect"), list) or len(el["rect"]) != 4 or (el["rect"][2] > 0 and el["rect"][3] > 0))
    )
    if is_browser and dom_elements_found == 0:
        warnings.append(
            f"browser process '{target_process}' exposed 0 web DOM elements in win_gui_uia"
            + (" (truncated at UIA cap)" if uia_resp.get("truncated") else "")
            + "; prefer relative_coords anchors and layout-independent hotkeys (Ctrl+F, Alt+Left) over UIA."
        )

    # L1b: optional caller-supplied enrichment hook (e.g. unit tests / custom extractors).
    # In win-ssh-gui >= 2.6.0, accelerator_key and access_key come natively from win_gui_uia.
    probe_elements: list[dict[str, Any]] = []
    probe_meta: dict[str, Any] = {}
    framework = ""
    executable = ""
    detected_version = version or ""
    if probe_fn is not None:
        probe_res = probe_fn(
            process=target_process,
            pid=target_pid,
            hwnd=target_hwnd,
            depth=depth,
            max_elements=max_elements,
            timeout_ms=timeout_ms,
        )
        if probe_res.get("ok"):
            raw_probe_elements = list(probe_res.get("elements") or [])
            if filter_hidden_context_menus:
                probe_elements = []
                for pe in raw_probe_elements:
                    if _is_hidden_context_menu_item(pe, is_browser=is_browser, menu_open=menu_open):
                        filtered_hidden_menu_items += 1
                    else:
                        probe_elements.append(pe)
            else:
                probe_elements = raw_probe_elements
            probe_meta = dict(probe_res.get("window") or {})
            framework = sanitize_untrusted_text(str(probe_meta.get("framework_id", "")))
            executable = redact_user_path(sanitize_untrusted_text(str(probe_meta.get("executable", ""))))
            if not detected_version and probe_meta.get("file_version"):
                detected_version = sanitize_untrusted_text(str(probe_meta["file_version"]))
            if not _rect_valid(win_rect) and _rect_valid(probe_meta.get("rect")):
                win_rect = probe_meta["rect"]
            if probe_res.get("hwnd") and not target_hwnd:
                target_hwnd = int(probe_res["hwnd"])
            if probe_meta.get("hwnd") and not target_hwnd:
                target_hwnd = int(probe_meta["hwnd"])
        else:
            warnings.append(
                f"direct UIA enrichment skipped ({probe_res.get('error_code', 'unavailable')}): "
                f"{probe_res.get('error', '')}"
            )

    if not detected_version:
        detected_version = "unknown"

    window_entry: dict[str, Any] = {
        "id": "main",
        "title": target_title,
        "process": target_process,
        "source": "win_gui_status",
        "confidence": 1.0,
    }
    if target_hwnd:
        window_entry["hwnd"] = target_hwnd
    if probe_meta.get("class_name"):
        window_entry["class_name"] = sanitize_untrusted_text(str(probe_meta["class_name"]))
    if "maximized" in target_win:
        window_entry["maximized"] = bool(target_win["maximized"])
    if "minimized" in target_win:
        window_entry["minimized"] = bool(target_win["minimized"])
    if _rect_valid(win_rect):
        window_entry["rect"] = [int(round(v)) for v in win_rect]

    controls: list[dict[str, Any]] = []
    hotkey_candidates: list[tuple[str, dict[str, Any]]] = []
    matched_probe_indices: set[int] = set()
    raw_combined_for_menus: list[dict[str, Any]] = []

    for base_el in base_elements:
        merged_raw = dict(base_el)
        source = "win_gui_uia"
        confidence = 0.85
        enriched = _match_enriched_element(base_el, probe_elements)
        if enriched is not None:
            matched_probe_indices.add(id(enriched))
            for k in ("class_name", "help_text", "accelerator_key", "access_key", "is_password", "parent_role"):
                if enriched.get(k) not in (None, ""):
                    merged_raw[k] = enriched[k]
            source = "uia_direct"
            confidence = 0.95
        raw_combined_for_menus.append(merged_raw)
        ctrl, hk = _build_control_entry(
            merged_raw,
            win_rect=win_rect,
            source=source,
            confidence=confidence,
            window_id="main",
            extra_deny_patterns=extra_deny_patterns,
            allow_labels=allow_labels,
        )
        controls.append(ctrl)
        if hk is not None:
            hotkey_candidates.append(hk)

    # Append direct UIA elements that win_gui_uia did not surface (e.g. non-interactive MenuBar/Accelerator nodes).
    for pe in probe_elements:
        if id(pe) in matched_probe_indices:
            continue
        raw_combined_for_menus.append(dict(pe))
        ctrl, hk = _build_control_entry(
            pe,
            win_rect=win_rect,
            source="uia_direct",
            confidence=0.9,
            window_id="main",
            extra_deny_patterns=extra_deny_patterns,
            allow_labels=allow_labels,
        )
        controls.append(ctrl)
        if hk is not None:
            hotkey_candidates.append(hk)

    # Top-level menu entries discovered passively.
    menus_out: list[dict[str, Any]] = []
    seen_top_menus: set[str] = set()
    top_menu_candidates: list[dict[str, Any]] = []

    for raw in raw_combined_for_menus:
        if not _is_top_level_menu_candidate(raw, win_rect):
            continue
        raw_name = sanitize_untrusted_text(str(raw.get("name", ""))).strip()
        parsed = parse_menu_label(
            raw_name,
            accelerator_key=str(raw.get("accelerator_key", "")),
            access_key=str(raw.get("access_key", "")),
        )
        key = parsed.clean_name.lower()
        if not key or key in seen_top_menus:
            continue
        seen_top_menus.add(key)
        top_menu_candidates.append(raw)
        verdict = check_destructive_label(
            parsed.clean_name or raw_name,
            extra_deny_patterns=extra_deny_patterns,
            allow_labels=allow_labels,
        )
        m_entry: dict[str, Any] = {
            "name": raw_name,
            "clean_name": parsed.clean_name,
            "role": "MenuItem",
            "path": [parsed.clean_name],
            "source": "uia_direct" if raw.get("accelerator_key") or raw.get("access_key") or raw.get("parent_role") else "win_gui_uia",
            "confidence": 0.9 if raw.get("parent_role") == "MenuBar" else 0.75,
            "items": [],
        }
        if raw.get("id"):
            m_entry["automation_id"] = sanitize_untrusted_text(str(raw["id"]))
        if parsed.access_key:
            m_entry["access_key"] = parsed.access_key
        if parsed.accelerator_key:
            m_entry["accelerator_key"] = parsed.accelerator_key
        if parsed.shortcut:
            m_entry["shortcut"] = parsed.shortcut
        if "enabled" in raw:
            m_entry["enabled"] = bool(raw["enabled"])
        if verdict.destructive:
            m_entry["destructive"] = True
            m_entry["skipped_reason"] = verdict.reason
        menus_out.append(m_entry)

    menu_walk_report: dict[str, Any] | None = None

    # Safe top-level menu walker (mode="menus").
    if norm_mode == "menus":
        baseline_fps = {_control_fingerprint(el) for el in base_elements}
        opened_count = 0
        skipped_destructive: list[str] = []
        failed_menus: list[dict[str, Any]] = []
        total_esc = 0
        all_cleanups_ok = True

        for menu_entry in menus_out[: max(1, int(max_menus))]:
            menu_name = menu_entry["name"]
            clean_name = menu_entry.get("clean_name", menu_name)
            if menu_entry.get("destructive"):
                skipped_destructive.append(clean_name)
                continue
            if menu_entry.get("enabled") is False:
                menu_entry["skipped_reason"] = "disabled"
                continue

            # Guard: ensure target process is still foreground before touching a menu.
            st_check = backend.call("win_gui_status", {})
            active_proc = normalize_process_name(str((st_check.get("screen") or {}).get("active_process", ""))).lower()
            if active_proc != target_process.lower():
                warnings.append(
                    f"stopped menu walk before '{clean_name}': foreground switched to '{active_proc}'"
                )
                failed_menus.append({"menu": clean_name, "error_code": "wrong_target", "active_process": active_proc})
                break

            opened = False
            cleanup_ok = True
            try:
                click_res = backend.call(
                    "win_gui_click_uia",
                    {
                        "query": menu_name,
                        "role": "MenuItem",
                        "expect_process": target_process,
                        "depth": max(8, min(16, int(depth))),
                        "max": max(80, min(300, int(max_elements))),
                        "wait_ms": 200,
                    },
                )
                if click_res.get("ok"):
                    opened = True
                elif menu_entry.get("access_key") and click_res.get("error_code") == "element_not_found":
                    key_res = backend.call(
                        "win_gui_key",
                        {"combo": menu_entry["access_key"], "wait_ms": 200},
                    )
                    opened = bool(key_res.get("ok"))
                else:
                    failed_menus.append(
                        {
                            "menu": clean_name,
                            "error_code": click_res.get("error_code", "open_failed"),
                            "error": click_res.get("error", ""),
                        }
                    )
                    continue

                if not opened:
                    failed_menus.append({"menu": clean_name, "error_code": "open_failed"})
                    continue

                opened_count += 1
                sub_uia = backend.call(
                    "win_gui_uia",
                    {
                        "depth": max(1, min(16, int(depth))),
                        "max": max(1, min(300, int(max_elements))),
                        "timeout_ms": max(200, min(10000, int(timeout_ms))),
                    },
                )
                sub_raw_elems = list(sub_uia.get("elements") or []) if sub_uia.get("ok") else []

                # Optional caller-supplied enrichment hook for open popup menu items.
                sub_probe_elems: list[dict[str, Any]] = []
                if probe_fn is not None:
                    sp = probe_fn(
                        process=target_process,
                        pid=target_pid,
                        hwnd=target_hwnd,
                        depth=depth,
                        max_elements=max_elements,
                        timeout_ms=min(timeout_ms, 2500),
                    )
                    if sp.get("ok"):
                        sub_probe_elems = list(sp.get("elements") or [])

                seen_sub_names: set[str] = set()
                items: list[dict[str, Any]] = []

                def _ingest_sub(raw_item: dict[str, Any], src: str, conf: float) -> None:
                    if raw_item.get("role") != "MenuItem":
                        return
                    fp = _control_fingerprint(raw_item)
                    if fp in baseline_fps:
                        return
                    rname = sanitize_untrusted_text(str(raw_item.get("name", ""))).strip()
                    if not rname or rname.lower() == clean_name.lower() or rname.lower() in seen_top_menus:
                        return
                    enriched_sub = _match_enriched_element(raw_item, sub_probe_elems) if src == "menu_walk" else None
                    accel = str((enriched_sub or raw_item).get("accelerator_key", ""))
                    access = str((enriched_sub or raw_item).get("access_key", ""))
                    parsed_sub = parse_menu_label(rname, accelerator_key=accel, access_key=access)
                    sub_key = parsed_sub.clean_name.lower()
                    if not sub_key or sub_key in seen_sub_names:
                        return
                    seen_sub_names.add(sub_key)
                    verdict_sub = check_destructive_label(
                        parsed_sub.clean_name or rname,
                        extra_deny_patterns=extra_deny_patterns,
                        allow_labels=allow_labels,
                    )
                    sub_entry: dict[str, Any] = {
                        "name": rname,
                        "clean_name": parsed_sub.clean_name,
                        "role": "MenuItem",
                        "path": [clean_name, parsed_sub.clean_name],
                        "source": "uia_direct" if parsed_sub.accelerator_key else src,
                        "confidence": 0.95 if parsed_sub.accelerator_key else conf,
                    }
                    aid = sanitize_untrusted_text(str(raw_item.get("id", (enriched_sub or {}).get("id", ""))))
                    if aid:
                        sub_entry["automation_id"] = aid
                    if parsed_sub.access_key:
                        sub_entry["access_key"] = parsed_sub.access_key
                    if parsed_sub.accelerator_key:
                        sub_entry["accelerator_key"] = parsed_sub.accelerator_key
                    if parsed_sub.shortcut:
                        sub_entry["shortcut"] = parsed_sub.shortcut
                        hk_slug = slugify_action_name(parsed_sub.clean_name)
                        if hk_slug:
                            hk_obj: dict[str, Any] = {
                                "combo": parsed_sub.shortcut,
                                "description": f"{clean_name} -> {parsed_sub.clean_name}",
                                "menu_path": [clean_name, parsed_sub.clean_name],
                                "source": "uia_direct" if parsed_sub.accelerator_key else "menu_label",
                                "confidence": 0.95 if parsed_sub.accelerator_key else 0.85,
                            }
                            if verdict_sub.destructive:
                                hk_obj["destructive"] = True
                            hotkey_candidates.append((hk_slug, hk_obj))
                    if "enabled" in raw_item:
                        sub_entry["enabled"] = bool(raw_item["enabled"])
                    if verdict_sub.destructive:
                        sub_entry["destructive"] = True
                        sub_entry["skipped_reason"] = verdict_sub.reason
                    items.append(sub_entry)

                for raw_it in sub_raw_elems:
                    _ingest_sub(raw_it, "menu_walk", 0.85)
                for raw_it in sub_probe_elems:
                    _ingest_sub(raw_it, "uia_direct", 0.9)

                menu_entry["items"] = items
                menu_entry["source"] = "menu_walk"
                menu_entry["confidence"] = 0.9 if items else 0.75
            finally:
                if opened:
                    cleanup_ok, esc_sent = _cleanup_menu_mode(backend)
                    total_esc += esc_sent
                    if not cleanup_ok:
                        all_cleanups_ok = False
                        warnings.append(f"menu cleanup via Esc did not clear menu mode after '{clean_name}'")

        menu_walk_report = {
            "opened_menus": opened_count,
            "skipped_destructive": skipped_destructive,
            "failed_menus": failed_menus,
            "esc_sent": total_esc,
            "cleanup_ok": all_cleanups_ok,
        }

    now = utc_now_iso()
    profile: dict[str, Any] = {
        "schema_version": PROFILE_SCHEMA_VERSION,
        "process": target_process,
        "version": detected_version,
        "display_name": target_process,
        "generated_at": now,
        "updated_at": now,
        "source_tool": f"win-gui-discover/{PACKAGE_VERSION} + win-ssh-gui/{win_ssh_gui_version}",
        "anchor_fallback_order": list(DEFAULT_ANCHOR_FALLBACK_ORDER),
        "windows": [window_entry],
        "menus": menus_out,
        "hotkeys": deduplicate_hotkeys(hotkey_candidates),
        "controls": controls,
        "macros": {},
    }
    if executable:
        profile["executable"] = executable
    if framework:
        profile["framework"] = framework

    if existing_profile is not None:
        profile = merge_profiles(existing_profile, profile)

    schema_errors = validate_profile(profile)
    if schema_errors:
        return {
            "ok": False,
            "error_code": "invalid_profile",
            "error": "Generated profile failed schema validation",
            "validation_errors": schema_errors[:10],
        }

    result: dict[str, Any] = {
        "ok": True,
        "mode": norm_mode,
        "profile": profile,
        "summary": {
            "process": target_process,
            "version": detected_version,
            "windows": len(profile["windows"]),
            "menus": len(profile["menus"]),
            "menu_items": sum(len(m.get("items", [])) for m in profile["menus"]),
            "hotkeys": len(profile["hotkeys"]),
            "controls": len(profile["controls"]),
            "macros": len(profile["macros"]),
            "uia_enriched": bool(probe_elements),
            "filtered_hidden_menu_items": filtered_hidden_menu_items,
            "is_browser": is_browser,
            "dom_elements_found": dom_elements_found,
            "recommended_anchor_order": (
                ["api_cli", "hotkey", "relative_coords", "vision", "uia"]
                if (is_browser and dom_elements_found == 0)
                else list(DEFAULT_ANCHOR_FALLBACK_ORDER)
            ),
        },
        "warnings": warnings,
    }
    if menu_walk_report is not None:
        result["menu_walk"] = menu_walk_report
    return result
