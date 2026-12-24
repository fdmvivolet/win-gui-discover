"""Smart UIA control helpers: scroll, tree navigation, file dialogs, drag, multi-select, progress wait."""

from __future__ import annotations

import re
import time
from typing import Any, Callable, Mapping, Sequence

from .backend import GuiBackend


def _norm(text: str | None) -> str:
    s = (text or "").replace("&", "").strip().lower()
    return re.sub(r"[\u2026.]+$", "", s).strip()


def _match_score(query: str, candidate: str) -> tuple[int, float]:
    q = _norm(query)
    c = _norm(candidate)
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
    return (0, 0.0)


def _uia_elements(backend: GuiBackend, *, max_elements: int = 250, depth: int = 12) -> list[dict[str, Any]]:
    resp = backend.call("win_gui_uia", {"max": max_elements, "depth": depth})
    if not isinstance(resp, Mapping) or not resp.get("ok"):
        return []
    return [dict(el) for el in (resp.get("elements") or ()) if isinstance(el, Mapping)]


def _find_element(
    elements: Sequence[Mapping[str, Any]],
    target: str,
    *,
    role: str | None = None,
    include_offscreen: bool = False,
) -> dict[str, Any] | None:
    want_role = (role or "").strip().lower()
    best: tuple[tuple[int, int, float], dict[str, Any]] | None = None
    for el in elements:
        if not include_offscreen and el.get("offscreen"):
            continue
        el_role = str(el.get("role") or "").lower()
        name = str(el.get("name") or "")
        aid = str(el.get("automation_id") or "")
        t_n = _match_score(target, name)
        t_a = _match_score(target, aid)
        tier, ratio = max(t_n, t_a)
        if tier == 0:
            continue
        role_ok = 1 if (want_role and el_role == want_role) else 0
        key = (tier, role_ok, ratio)
        if best is None or key > best[0]:
            best = (key, dict(el))
    return best[1] if best else None


def _element_center(el: Mapping[str, Any]) -> tuple[int, int] | None:
    center = el.get("center")
    if isinstance(center, (list, tuple)) and len(center) == 2:
        return (int(round(center[0])), int(round(center[1])))
    rect = el.get("rect")
    if isinstance(rect, (list, tuple)) and len(rect) == 4 and rect[2] > 0 and rect[3] > 0:
        return (int(round(rect[0] + rect[2] / 2.0)), int(round(rect[1] + rect[3] / 2.0)))
    return None


def _default_scroll_point(backend: GuiBackend) -> tuple[int, int]:
    st = backend.call("win_gui_status", {})
    if isinstance(st, Mapping) and st.get("ok"):
        scr = st.get("screen") or {}
        active_proc = str(scr.get("active_process") or "").lower()
        for w in st.get("windows") or ():
            if isinstance(w, Mapping) and (not active_proc or str(w.get("process") or "").lower() == active_proc):
                r = w.get("rect")
                if isinstance(r, (list, tuple)) and len(r) == 4 and r[2] > 0 and r[3] > 0:
                    return (int(round(r[0] + r[2] / 2.0)), int(round(r[1] + r[3] / 2.0)))
        w = int(scr.get("width") or 1000)
        h = int(scr.get("height") or 800)
        return (w // 2, h // 2)
    return (500, 400)


def scroll_into_view(
    backend: GuiBackend,
    target: str,
    max_scrolls: int = 10,
    *,
    role: str | None = None,
    delta: int = -360,
    x: int | None = None,
    y: int | None = None,
) -> dict[str, Any]:
    """Scroll until ``target`` is visible (not offscreen) in the UIA tree (#22)."""
    limit = max(0, int(max_scrolls))
    sx, sy = (x, y) if (x is not None and y is not None) else _default_scroll_point(backend)
    for attempt in range(limit + 1):
        elems = _uia_elements(backend)
        el = _find_element(elems, target, role=role, include_offscreen=False)
        if el is not None:
            return {"ok": True, "action": "scroll_into_view", "element": el, "scrolls": attempt}
        if attempt < limit:
            backend.call("win_gui_scroll", {"x": int(sx), "y": int(sy), "delta": int(delta)})
    return {
        "ok": False,
        "action": "scroll_into_view",
        "error_code": "element_not_found",
        "error": f"Element {target!r} not visible after {limit} scroll(s)",
        "scrolls": limit,
    }


def navigate_tree_path(
    backend: GuiBackend,
    path: str,
    separator: str = "/",
    *,
    expand_key: str = "Right",
    max_scrolls: int = 5,
) -> dict[str, Any]:
    """Expand and select a hierarchical TreeView path segment by segment (#24)."""
    segments = [seg.strip() for seg in str(path or "").split(separator) if seg.strip()]
    if not segments:
        return {"ok": False, "action": "navigate_tree_path", "error_code": "invalid_argument", "error": "Empty tree path"}
    visited: list[str] = []
    for idx, seg in enumerate(segments):
        found = scroll_into_view(backend, seg, max_scrolls=max_scrolls, role="TreeItem")
        if not found.get("ok"):
            found = scroll_into_view(backend, seg, max_scrolls=0)
        if not found.get("ok"):
            return {
                "ok": False,
                "action": "navigate_tree_path",
                "error_code": "element_not_found",
                "error": f"Tree segment {seg!r} not found",
                "failed_segment": seg,
                "visited": visited,
            }
        el = found["element"]
        center = _element_center(el)
        if center is not None:
            click_resp = backend.call("win_gui_click", {"x": center[0], "y": center[1]})
        else:
            click_args: dict[str, Any] = {"query": seg}
            if el.get("role"):
                click_args["role"] = el["role"]
            click_resp = backend.call("win_gui_click_uia", click_args)
        if not click_resp.get("ok"):
            return {
                "ok": False,
                "action": "navigate_tree_path",
                "error_code": click_resp.get("error_code", "click_failed"),
                "error": click_resp.get("error", f"Failed selecting tree segment {seg!r}"),
                "failed_segment": seg,
                "visited": visited,
            }
        visited.append(seg)
        if idx < len(segments) - 1:
            backend.call("win_gui_key", {"combo": expand_key})
    return {"ok": True, "action": "navigate_tree_path", "path": segments, "visited": visited}


def select_file_dialog(
    backend: GuiBackend,
    file_path: str,
    dialog_title: str | None = None,
    *,
    timeout_ms: int = 5000,
    confirm_button: str = "Open",
) -> dict[str, Any]:
    """Fill a Windows Open/Save file dialog reliably (#26)."""
    if not file_path:
        return {"ok": False, "action": "select_file_dialog", "error_code": "invalid_argument", "error": "file_path is required"}
    if dialog_title:
        wait_resp = backend.call("win_gui_wait_for", {"window_title": dialog_title, "timeout_ms": int(timeout_ms)})
        if not wait_resp.get("ok"):
            return {
                "ok": False,
                "action": "select_file_dialog",
                "error_code": wait_resp.get("error_code", "wait_timeout"),
                "error": f"File dialog {dialog_title!r} did not appear",
            }
    elems = _uia_elements(backend)
    fname_el = None
    for probe in ("1148", "File name", "Имя файла"):
        fname_el = _find_element(elems, probe, role="Edit")
        if fname_el is not None:
            break
    if fname_el is not None:
        center = _element_center(fname_el)
        if center is not None:
            backend.call("win_gui_click", {"x": center[0], "y": center[1]})
        else:
            backend.call("win_gui_click_uia", {"query": str(fname_el.get("name") or fname_el.get("automation_id"))})
    else:
        backend.call("win_gui_key", {"combo": "Alt+N"})

    confirm_el = _find_element(elems, confirm_button, role="Button") if confirm_button else None
    type_resp = backend.call(
        "win_gui_type",
        {
            "text": str(file_path),
            "clear": True,
            "paste": True,
            "press_enter": confirm_el is None,
        },
    )
    if not type_resp.get("ok"):
        return {
            "ok": False,
            "action": "select_file_dialog",
            "error_code": type_resp.get("error_code", "type_failed"),
            "error": type_resp.get("error", "Failed typing path into file dialog"),
        }
    confirmed_via = "enter"
    if confirm_el is not None:
        btn_label = str(confirm_el.get("name") or confirm_button)
        btn_resp = backend.call("win_gui_click_uia", {"query": btn_label, "role": "Button"})
        if btn_resp.get("ok"):
            confirmed_via = f"button:{btn_label}"
        else:
            backend.call("win_gui_key", {"combo": "Enter"})
    return {
        "ok": True,
        "action": "select_file_dialog",
        "file_path": str(file_path),
        "dialog_title": dialog_title,
        "confirmed_via": confirmed_via,
    }


def drag_uia(
    backend: GuiBackend,
    from_name: str,
    to_name: str,
    offset: tuple[int, int] = (0, 0),
    *,
    from_role: str | None = None,
    to_role: str | None = None,
    steps: int = 15,
) -> dict[str, Any]:
    """Drag from the center of one UIA element to another (+ optional pixel offset) (#27)."""
    elems = _uia_elements(backend)
    src = _find_element(elems, from_name, role=from_role)
    if src is None:
        return {"ok": False, "action": "drag_uia", "error_code": "element_not_found", "error": f"Source element {from_name!r} not found"}
    dst = _find_element(elems, to_name, role=to_role)
    if dst is None:
        return {"ok": False, "action": "drag_uia", "error_code": "element_not_found", "error": f"Target element {to_name!r} not found"}
    c1 = _element_center(src)
    c2 = _element_center(dst)
    if c1 is None or c2 is None:
        return {"ok": False, "action": "drag_uia", "error_code": "missing_rect", "error": "Source or target element has no clickable rect"}
    x2 = int(c2[0] + offset[0])
    y2 = int(c2[1] + offset[1])
    resp = backend.call("win_gui_drag", {"x1": c1[0], "y1": c1[1], "x2": x2, "y2": y2, "steps": int(steps)})
    if not resp.get("ok"):
        return {"ok": False, "action": "drag_uia", "error_code": resp.get("error_code", "drag_failed"), "error": resp.get("error", "drag failed")}
    return {"ok": True, "action": "drag_uia", "from": from_name, "to": to_name, "coords": [c1[0], c1[1], x2, y2]}


def select_items(
    backend: GuiBackend,
    items: Sequence[str],
    mode: str = "ctrl",
    *,
    role: str | None = None,
) -> dict[str, Any]:
    """Multi-select UIA items using Ctrl-click (arbitrary set) or Shift-click (range) (#28)."""
    mode_l = str(mode or "ctrl").strip().lower()
    if mode_l not in ("ctrl", "shift"):
        return {"ok": False, "action": "select_items", "error_code": "invalid_argument", "error": f"Unsupported mode {mode!r}; use 'ctrl' or 'shift'"}
    names = [str(x) for x in (items or ()) if str(x)]
    if not names:
        return {"ok": False, "action": "select_items", "error_code": "invalid_argument", "error": "items must be non-empty"}

    elems = _uia_elements(backend)
    resolved: list[tuple[str, tuple[int, int]]] = []
    for name in names:
        el = _find_element(elems, name, role=role)
        if el is None:
            return {"ok": False, "action": "select_items", "error_code": "element_not_found", "error": f"Item {name!r} not found"}
        center = _element_center(el)
        if center is None:
            return {"ok": False, "action": "select_items", "error_code": "missing_rect", "error": f"Item {name!r} has no clickable rect"}
        resolved.append((name, center))

    # First item clicked normally; subsequent items clicked with modifier (Shift clicks endpoints only).
    first_name, (fx, fy) = resolved[0]
    r0 = backend.call("win_gui_click", {"x": fx, "y": fy})
    if not r0.get("ok"):
        return {"ok": False, "action": "select_items", "error_code": r0.get("error_code", "click_failed"), "error": r0.get("error", "click failed")}
    clicked = [first_name]
    targets = resolved[1:] if mode_l == "ctrl" else (resolved[-1:] if len(resolved) > 1 else [])
    for item_name, (cx, cy) in targets:
        rc = backend.call("win_gui_click", {"x": cx, "y": cy, "modifiers": [mode_l]})
        if not rc.get("ok"):
            return {"ok": False, "action": "select_items", "error_code": rc.get("error_code", "click_failed"), "error": rc.get("error", "modifier click failed")}
        clicked.append(item_name)
    return {"ok": True, "action": "select_items", "mode": mode_l, "selected": names, "clicked": clicked}


def wait_progress_done(
    backend: GuiBackend,
    timeout_ms: int = 30000,
    poll_ms: int = 250,
    *,
    clock: Callable[[], float] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> dict[str, Any]:
    """Poll UIA until any visible ProgressBar completes (value >= max/100) or disappears (#97)."""
    now = clock or time.monotonic
    sleeper = sleep_fn or time.sleep
    start = now()
    deadline = start + max(0, int(timeout_ms)) / 1000.0
    poll_s = max(0.01, int(poll_ms) / 1000.0)
    polls = 0
    last_val: float | None = None
    saw_progress = False

    while True:
        polls += 1
        elems = _uia_elements(backend)
        active_bars: list[dict[str, Any]] = []
        for el in elems:
            if el.get("offscreen"):
                continue
            if str(el.get("role") or "").lower() != "progressbar":
                continue
            raw_val = el.get("value")
            raw_max = el.get("maximum", el.get("max", 100.0))
            if raw_val is not None:
                try:
                    num = float(str(raw_val).rstrip("%").strip())
                    lim = float(raw_max) if raw_max is not None else 100.0
                    last_val = num
                    if lim > 0 and num >= lim:
                        continue
                except (TypeError, ValueError):
                    pass
            active_bars.append(el)

        if active_bars:
            saw_progress = True
        else:
            elapsed_ms = int(round((now() - start) * 1000.0))
            return {
                "ok": True,
                "action": "wait_progress_done",
                "saw_progress_bar": saw_progress,
                "polls": polls,
                "elapsed_ms": elapsed_ms,
                "last_value": last_val,
            }

        if now() >= deadline:
            elapsed_ms = int(round((now() - start) * 1000.0))
            return {
                "ok": False,
                "action": "wait_progress_done",
                "error_code": "wait_timeout",
                "error": f"ProgressBar still active after {elapsed_ms} ms",
                "polls": polls,
                "elapsed_ms": elapsed_ms,
                "last_value": last_val,
            }
        sleeper(poll_s)


_SUPPORTED_UIA_PATTERNS: dict[str, str] = {
    "invoke": "Invoke",
    "toggle": "Toggle",
    "selectionitem": "SelectionItem",
    "rangevalue": "RangeValue",
    "expandcollapse": "ExpandCollapse",
}


def invoke_uia_pattern(
    backend: GuiBackend,
    target: str,
    pattern: str,
    value: Any = None,
    *,
    role: str | None = None,
) -> dict[str, Any]:
    """Invoke a semantic UIA pattern (Invoke/Toggle/SelectionItem/RangeValue/ExpandCollapse) with fallback (#21)."""
    canon = _SUPPORTED_UIA_PATTERNS.get(str(pattern or "").strip().lower())
    if canon is None:
        return {
            "ok": False,
            "action": "invoke_uia_pattern",
            "error_code": "invalid_argument",
            "error": f"Unsupported UIA pattern {pattern!r}; expected one of {sorted(_SUPPORTED_UIA_PATTERNS.values())}",
        }
    if not target:
        return {"ok": False, "action": "invoke_uia_pattern", "error_code": "invalid_argument", "error": "target is required"}

    # Try native pattern hook first if backend implements it.
    native_args: dict[str, Any] = {"query": str(target), "pattern": canon}
    if role:
        native_args["role"] = role
    if value is not None:
        native_args["value"] = value
    native_resp = backend.call("win_gui_invoke_pattern", native_args)
    if isinstance(native_resp, Mapping) and native_resp.get("ok"):
        return {
            "ok": True,
            "action": "invoke_uia_pattern",
            "pattern": canon,
            "target": str(target),
            "method": "native",
            "value": native_resp.get("value", value),
        }

    # Fallback via UIA lookup + click_uia / key / set_value.
    elems = _uia_elements(backend)
    el = _find_element(elems, str(target), role=role)
    if canon in ("Invoke", "Toggle", "SelectionItem"):
        click_args: dict[str, Any] = {"query": str(el.get("name") or target) if el else str(target)}
        if role or (el and el.get("role")):
            click_args["role"] = role or str(el["role"])  # type: ignore[index]
        resp = backend.call("win_gui_click_uia", click_args)
        if not resp.get("ok") and el is not None:
            center = _element_center(el)
            if center is not None:
                resp = backend.call("win_gui_click", {"x": center[0], "y": center[1]})
        return {
            "ok": bool(resp.get("ok")),
            "action": "invoke_uia_pattern",
            "pattern": canon,
            "target": str(target),
            "method": "fallback_click",
            **({} if resp.get("ok") else {"error_code": resp.get("error_code", "pattern_failed"), "error": resp.get("error", "")}),
        }

    if canon == "ExpandCollapse":
        expand = str(value).strip().lower() not in ("false", "0", "collapse", "close") if value is not None else True
        if el is not None and _element_center(el) is not None:
            cx, cy = _element_center(el)  # type: ignore[misc]
            backend.call("win_gui_click", {"x": cx, "y": cy})
        else:
            backend.call("win_gui_click_uia", {"query": str(target), **({"role": role} if role else {})})
        kresp = backend.call("win_gui_key", {"combo": "Right" if expand else "Left"})
        return {
            "ok": bool(kresp.get("ok")),
            "action": "invoke_uia_pattern",
            "pattern": canon,
            "target": str(target),
            "value": "expand" if expand else "collapse",
            "method": "fallback_key",
        }

    # RangeValue
    if value is None:
        return {"ok": False, "action": "invoke_uia_pattern", "error_code": "invalid_argument", "error": "RangeValue requires value"}
    sv_resp = backend.call("win_gui_set_value", {"query": str(target), "value": str(value), **({"role": role} if role else {})})
    if isinstance(sv_resp, Mapping) and sv_resp.get("ok"):
        return {"ok": True, "action": "invoke_uia_pattern", "pattern": canon, "target": str(target), "value": value, "method": "fallback_set_value"}
    if el is not None and _element_center(el) is not None:
        cx, cy = _element_center(el)  # type: ignore[misc]
        backend.call("win_gui_click", {"x": cx, "y": cy})
    tresp = backend.call("win_gui_type", {"text": str(value), "clear": True, "paste": True, "press_enter": True})
    return {
        "ok": bool(tresp.get("ok")),
        "action": "invoke_uia_pattern",
        "pattern": canon,
        "target": str(target),
        "value": value,
        "method": "fallback_type",
    }


def _rect_contains(outer: Sequence[float] | None, inner: Sequence[float] | None) -> bool:
    if not (isinstance(outer, (list, tuple)) and len(outer) == 4 and isinstance(inner, (list, tuple)) and len(inner) == 4):
        return False
    ox, oy, ow, oh = outer
    ix, iy, iw, ih = inner
    cx, cy = ix + iw / 2.0, iy + ih / 2.0
    return ox <= cx <= ox + ow and oy <= cy <= oy + oh


def read_table_grid(
    backend: GuiBackend,
    table_selector: str | None = None,
) -> dict[str, Any]:
    """Read a UIA Table/DataGrid (HeaderItem + DataItem/Row + Cell) into structured JSON rows (#23)."""
    elems = _uia_elements(backend, max_elements=300, depth=14)
    table_el: dict[str, Any] | None = None
    if table_selector:
        table_el = _find_element(elems, str(table_selector), role="Table") or _find_element(elems, str(table_selector), role="DataGrid")
        if table_el is None:
            return {"ok": False, "action": "read_table_grid", "error_code": "element_not_found", "error": f"Table {table_selector!r} not found"}
    else:
        for el in elems:
            if str(el.get("role") or "").lower() in ("table", "datagrid"):
                table_el = el
                break

    if table_el is not None:
        t_id = str(table_el.get("automation_id") or "")
        t_rect = table_el.get("rect")
        scoped = [
            el for el in elems
            if el is not table_el
            and (
                (t_id and str(el.get("table_id") or el.get("parent_id") or "") == t_id)
                or _rect_contains(t_rect, el.get("rect"))
                or str(el.get("role") or "").lower() in ("headeritem", "dataitem", "row", "cell")
            )
        ]
    else:
        scoped = elems

    header_els = [el for el in scoped if str(el.get("role") or "").lower() == "headeritem"]
    header_els.sort(key=lambda e: (e["rect"][0] if isinstance(e.get("rect"), (list, tuple)) and len(e["rect"]) == 4 else 0))
    headers = [str(h.get("name") or f"col_{i}") for i, h in enumerate(header_els)]

    cell_els = [el for el in scoped if str(el.get("role") or "").lower() == "cell"]
    row_els = [el for el in scoped if str(el.get("role") or "").lower() in ("dataitem", "row")]

    rows: list[dict[str, Any]] = []
    if cell_els:
        # Group cells by parent_id/row_id when supplied, else by Y-coordinate band.
        groups: dict[Any, list[dict[str, Any]]] = {}
        for c in cell_els:
            gid: Any = c.get("parent_id") or c.get("row_id")
            if gid is None:
                ry = c["rect"][1] if isinstance(c.get("rect"), (list, tuple)) and len(c["rect"]) == 4 else 0
                gid = round(ry / 10.0)
            groups.setdefault(gid, []).append(c)
        ordered_groups = sorted(
            groups.values(),
            key=lambda g: min((x["rect"][1] if isinstance(x.get("rect"), (list, tuple)) and len(x["rect"]) == 4 else 0) for x in g),
        )
        for g in ordered_groups:
            g.sort(key=lambda x: (x["rect"][0] if isinstance(x.get("rect"), (list, tuple)) and len(x["rect"]) == 4 else 0))
            vals = [str(x["value"] if x.get("value") is not None else (x.get("name") or "")) for x in g]
            col_names = headers if len(headers) >= len(vals) else [headers[i] if i < len(headers) else f"col_{i}" for i in range(len(vals))]
            rows.append({col_names[i]: vals[i] for i in range(len(vals))})
    elif row_els:
        for r in row_els:
            raw_cells = r.get("cells") or r.get("values")
            if isinstance(raw_cells, list):
                col_names = headers if len(headers) >= len(raw_cells) else [headers[i] if i < len(headers) else f"col_{i}" for i in range(len(raw_cells))]
                rows.append({col_names[i]: raw_cells[i] for i in range(len(raw_cells))})
            else:
                text = str(r.get("value") if r.get("value") is not None else (r.get("name") or ""))
                parts = [p.strip() for p in re.split(r"[\t|]", text)] if ("\t" in text or "|" in text) else [text]
                col_names = headers if len(headers) >= len(parts) else [headers[i] if i < len(headers) else f"col_{i}" for i in range(len(parts))]
                rows.append({col_names[i]: parts[i] for i in range(len(parts))})

    return {
        "ok": True,
        "action": "read_table_grid",
        "headers": headers,
        "rows": rows,
        "row_count": len(rows),
    }
