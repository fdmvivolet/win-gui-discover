"""Compact UIA inspection, diffing, filtering, pagination, and world-state summaries."""

from __future__ import annotations

import json
import re
from typing import Any, Iterable, Sequence

from .safety import sanitize_untrusted_text

INTERACTIVE_ROLES: frozenset[str] = frozenset(
    {
        "Button",
        "CheckBox",
        "ComboBox",
        "Edit",
        "Hyperlink",
        "ListItem",
        "MenuItem",
        "RadioButton",
        "ScrollBar",
        "Slider",
        "Spinner",
        "SplitButton",
        "TabItem",
        "ToggleButton",
        "ToolBar",
        "TreeItem",
    }
)

LIST_COLLAPSE_ROLES: frozenset[str] = frozenset({"ListItem", "DataItem"})

_PROGRESS_ROLES: frozenset[str] = frozenset({"ProgressBar"})
_MODAL_ROLES: frozenset[str] = frozenset({"Dialog", "Window"})
_DOC_ROLES: frozenset[str] = frozenset({"Document", "TitleBar", "Text"})
_UNSAVED_TITLE_RE = re.compile(r"(^\s*\*\s*\S|\S\s*\*\s*($|[-—–|])|\bunsaved\b|\bmodified\b)", re.IGNORECASE)
_DIFF_TRACKED_FIELDS: tuple[str, ...] = ("name", "role", "value", "enabled", "offscreen", "rect", "checked", "selected")


def _element_key(el: dict[str, Any], fallback_idx: int = 0) -> tuple[str, str, str]:
    aid = str(el.get("automation_id") or el.get("id") or "").strip()
    role = str(el.get("role", "")).strip()
    name = sanitize_untrusted_text(str(el.get("name", ""))).strip()
    if aid:
        return (role, aid, "")
    if name:
        return (role, "", name)
    rect = el.get("rect")
    rect_tok = json.dumps(rect) if isinstance(rect, list) else f"#{fallback_idx}"
    return (role, "", rect_tok)


def _compact_snapshot(el: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k in ("role", "name", "automation_id", "id", "value", "enabled", "offscreen", "rect", "checked", "selected"):
        if k in el and el[k] not in (None, ""):
            out[k] = sanitize_untrusted_text(str(el[k])) if isinstance(el[k], str) else el[k]
    return out


def uia_diff(
    before_elements: Sequence[dict[str, Any]],
    after_elements: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """Compute structural diff between two UIA element snapshots.

    Returns {"added": [...], "removed": [...], "changed": [...], "unchanged_count": int}.
    Duplicate keys are disambiguated by occurrence index so repeated rows diff deterministically.
    """

    def _index(seq: Sequence[dict[str, Any]]) -> dict[tuple[str, str, str, int], dict[str, Any]]:
        counts: dict[tuple[str, str, str], int] = {}
        indexed: dict[tuple[str, str, str, int], dict[str, Any]] = {}
        for i, raw in enumerate(seq):
            if not isinstance(raw, dict):
                continue
            base = _element_key(raw, fallback_idx=i)
            occ = counts.get(base, 0)
            counts[base] = occ + 1
            indexed[(base[0], base[1], base[2], occ)] = raw
        return indexed

    before_idx = _index(before_elements)
    after_idx = _index(after_elements)

    added: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    changed: list[dict[str, Any]] = []
    unchanged_count = 0

    for k, aft in after_idx.items():
        if k not in before_idx:
            added.append(_compact_snapshot(aft))
            continue
        bef = before_idx[k]
        diffs: dict[str, dict[str, Any]] = {}
        for field in _DIFF_TRACKED_FIELDS:
            bv = bef.get(field)
            av = aft.get(field)
            if bv != av:
                diffs[field] = {"before": bv, "after": av}
        if diffs:
            changed.append(
                {
                    "key": {"role": k[0], "id": k[1] or k[2]},
                    "changes": diffs,
                    "after": _compact_snapshot(aft),
                }
            )
        else:
            unchanged_count += 1

    for k, bef in before_idx.items():
        if k not in after_idx:
            removed.append(_compact_snapshot(bef))

    return {
        "added": added,
        "removed": removed,
        "changed": changed,
        "unchanged_count": unchanged_count,
    }


def _clean_cell(value: Any, *, max_len: int = 80) -> str:
    if value is None:
        return ""
    s = sanitize_untrusted_text(str(value), max_len=max_len)
    return s.replace("\t", " ").replace("\r", " ").replace("\n", " ").strip()


def _format_rect_compact(rect: Any) -> str:
    if isinstance(rect, list) and len(rect) == 4 and all(isinstance(v, (int, float)) for v in rect):
        return ",".join(str(int(round(v))) for v in rect)
    return ""


def format_uia_compact(
    elements: Sequence[dict[str, Any]],
    *,
    fmt: str = "tsv",
) -> str:
    """Format UIA elements into a token-lean 'tsv' or 'yaml_lite' string."""
    norm_fmt = (fmt or "tsv").strip().lower()
    if norm_fmt not in ("tsv", "yaml_lite"):
        raise ValueError(f"Unsupported compact format {fmt!r}; expected 'tsv' or 'yaml_lite'")

    if norm_fmt == "tsv":
        lines = ["idx\trole\tname\tid\trect\ten\tval"]
        for i, el in enumerate(elements):
            if not isinstance(el, dict):
                continue
            idx = el.get("index", i)
            role = _clean_cell(el.get("role", ""), max_len=32)
            name = _clean_cell(el.get("name", ""), max_len=80)
            aid = _clean_cell(el.get("automation_id") or el.get("id") or "", max_len=48)
            rect = _format_rect_compact(el.get("rect"))
            en = "0" if el.get("enabled") is False else "1"
            val = _clean_cell(el.get("value", ""), max_len=48)
            lines.append(f"{idx}\t{role}\t{name}\t{aid}\t{rect}\t{en}\t{val}")
        return "\n".join(lines)

    # yaml_lite
    lines = []
    for i, el in enumerate(elements):
        if not isinstance(el, dict):
            continue
        idx = el.get("index", i)
        role = _clean_cell(el.get("role", "Unknown"), max_len=32)
        name = _clean_cell(el.get("name", ""), max_len=80)
        parts = [f"- [{idx}] {role}"]
        if name:
            parts.append(f'"{name}"')
        aid = _clean_cell(el.get("automation_id") or el.get("id") or "", max_len=48)
        if aid:
            parts.append(f"#{aid}")
        rect = _format_rect_compact(el.get("rect"))
        if rect:
            parts.append(f"@{rect}")
        if el.get("enabled") is False:
            parts.append("disabled")
        if el.get("offscreen"):
            parts.append("offscreen")
        val = _clean_cell(el.get("value", ""), max_len=48)
        if val:
            parts.append(f"val={val}")
        sc = _clean_cell(el.get("shortcut") or el.get("accelerator_key") or "", max_len=24)
        if sc:
            parts.append(f"key={sc}")
        lines.append(" ".join(parts))
    return "\n".join(lines)


def filter_uia_elements(
    elements: Sequence[dict[str, Any]],
    *,
    only_interactive: bool = False,
    max_depth: int | None = None,
    exclude_offscreen: bool = True,
    name_contains: str | None = None,
) -> list[dict[str, Any]]:
    """Filter UIA element list by interactivity, depth, visibility, and substring match."""
    needle = (name_contains or "").strip().lower()
    out: list[dict[str, Any]] = []
    for el in elements:
        if not isinstance(el, dict):
            continue
        if exclude_offscreen and bool(el.get("offscreen", False)):
            continue
        if only_interactive and str(el.get("role", "")) not in INTERACTIVE_ROLES:
            continue
        if max_depth is not None:
            depth_val = el.get("depth")
            if isinstance(depth_val, (int, float)) and not isinstance(depth_val, bool):
                if int(depth_val) > int(max_depth):
                    continue
        if needle:
            hay = " ".join(
                str(el.get(k, "")).lower()
                for k in ("name", "automation_id", "id", "help_text", "value")
            )
            if needle not in hay:
                continue
        out.append(el)
    return out


def _matches_selector(el: dict[str, Any], selector: str | dict[str, Any]) -> bool:
    if isinstance(selector, str):
        q = selector.strip().lower()
        if not q:
            return False
        return (
            q == str(el.get("automation_id", "")).strip().lower()
            or q == str(el.get("id", "")).strip().lower()
            or q == str(el.get("name", "")).strip().lower()
            or q in str(el.get("name", "")).strip().lower()
        )
    if isinstance(selector, dict):
        aid = str(selector.get("automation_id") or selector.get("id") or "").strip().lower()
        role = str(selector.get("role", "")).strip().lower()
        name = str(selector.get("name") or selector.get("query") or "").strip().lower()
        if aid and str(el.get("automation_id") or el.get("id") or "").strip().lower() != aid:
            return False
        if role and str(el.get("role", "")).strip().lower() != role:
            return False
        if name:
            el_name = str(el.get("name", "")).strip().lower()
            if name != el_name and name not in el_name:
                return False
        return bool(aid or role or name)
    return False


def batch_get_properties(
    elements: Sequence[dict[str, Any]],
    selectors: Sequence[str | dict[str, Any]],
    *,
    props: Iterable[str] = ("name", "value", "enabled"),
) -> list[dict[str, Any]]:
    """Fetch selected properties for each selector in a single pass over UIA elements."""
    prop_list = tuple(str(p) for p in props)
    results: list[dict[str, Any]] = []
    for sel in selectors:
        matched: dict[str, Any] | None = None
        for el in elements:
            if isinstance(el, dict) and _matches_selector(el, sel):
                matched = el
                break
        if matched is None:
            results.append({"selector": sel, "found": False, "properties": {}})
            continue
        picked: dict[str, Any] = {}
        for p in prop_list:
            if p in matched:
                picked[p] = matched[p]
            elif p == "automation_id" and "id" in matched:
                picked[p] = matched["id"]
            else:
                picked[p] = None
        results.append({"selector": sel, "found": True, "properties": picked})
    return results


def deduplicate_list_items(
    elements: Sequence[dict[str, Any]],
    *,
    max_items: int = 20,
    page: int = 1,
) -> dict[str, Any]:
    """Collapse long repetitive ListItem/DataItem runs into a paginated slice + summary."""
    limit = max(1, int(max_items))
    page_num = max(1, int(page))

    list_items: list[dict[str, Any]] = []
    non_list: list[dict[str, Any]] = []
    for el in elements:
        if not isinstance(el, dict):
            continue
        if str(el.get("role", "")) in LIST_COLLAPSE_ROLES:
            list_items.append(el)
        else:
            non_list.append(el)

    total_list = len(list_items)
    if total_list <= limit:
        return {
            "elements": list(elements),
            "collapsed": False,
            "total_list_items": total_list,
            "returned_list_items": total_list,
            "page": 1,
            "total_pages": 1,
            "summary": "",
        }

    total_pages = (total_list + limit - 1) // limit
    clamped_page = min(page_num, total_pages)
    start = (clamped_page - 1) * limit
    end = min(start + limit, total_list)
    page_slice = list_items[start:end]

    # Preserve non-list controls, insert the paginated slice once where list items first began,
    # and append a compact synthetic summary record.
    first_list_pos = next(
        (i for i, el in enumerate(elements) if isinstance(el, dict) and str(el.get("role", "")) in LIST_COLLAPSE_ROLES),
        len(non_list),
    )
    prefix = [el for el in elements[:first_list_pos] if isinstance(el, dict) and str(el.get("role", "")) not in LIST_COLLAPSE_ROLES]
    suffix = [el for el in elements[first_list_pos:] if isinstance(el, dict) and str(el.get("role", "")) not in LIST_COLLAPSE_ROLES]
    omitted = total_list - len(page_slice)
    summary_text = (
        f"Collapsed {total_list} list items (showing {start + 1}-{end}, page {clamped_page}/{total_pages}, {omitted} omitted)"
    )
    summary_node = {
        "role": "Group",
        "name": summary_text,
        "id": "_list_summary",
        "synthetic": True,
        "total_items": total_list,
        "page": clamped_page,
        "total_pages": total_pages,
    }
    return {
        "elements": prefix + page_slice + [summary_node] + suffix,
        "collapsed": True,
        "total_list_items": total_list,
        "returned_list_items": len(page_slice),
        "page": clamped_page,
        "total_pages": total_pages,
        "omitted_count": omitted,
        "summary": summary_text,
    }


def app_state_summary(
    status: dict[str, Any] | None,
    elements: Sequence[dict[str, Any]] = (),
) -> str:
    """Return a concise <=5-line world-state summary for LLM context injection."""
    st = status or {}
    screen = st.get("screen") or {}
    title = sanitize_untrusted_text(str(screen.get("active_window") or st.get("active_window") or "")).strip()
    process = sanitize_untrusted_text(str(screen.get("active_process") or st.get("active_process") or "")).strip()

    if not title and not process:
        wins = st.get("windows") or []
        if wins and isinstance(wins[0], dict):
            title = sanitize_untrusted_text(str(wins[0].get("title", ""))).strip()
            process = sanitize_untrusted_text(str(wins[0].get("process", ""))).strip()

    lines: list[str] = []
    if st.get("locked"):
        lines.append("State: LOCKED")
    win_label = f"{process} — {title}" if (process and title) else (process or title or "unknown")
    lines.append(f"Window: {win_label}")

    # Document / file hint.
    doc_name = ""
    if title and " - " in title:
        doc_name = title.split(" - ", 1)[0].strip()
    elif title and " — " in title:
        doc_name = title.split(" — ", 1)[0].strip()
    if not doc_name:
        for el in elements:
            if isinstance(el, dict) and str(el.get("role", "")) in _DOC_ROLES:
                cand = sanitize_untrusted_text(str(el.get("value") or el.get("name") or "")).strip()
                if cand:
                    doc_name = cand[:80]
                    break
    unsaved = bool(_UNSAVED_TITLE_RE.search(title))
    if doc_name or unsaved:
        flag = " [UNSAVED]" if unsaved else ""
        lines.append(f"Document: {doc_name or title}{flag}")

    # Open modal / dialog detection.
    modal_info = ""
    modal_popup = screen.get("modal_popup")
    if isinstance(modal_popup, dict) and modal_popup.get("title"):
        modal_info = sanitize_untrusted_text(str(modal_popup["title"]))
    if not modal_info:
        for el in elements:
            if isinstance(el, dict) and (
                el.get("is_modal")
                or str(el.get("role", "")) in _MODAL_ROLES and str(el.get("class_name", "")) == "#32770"
                or str(el.get("role", "")) == "Dialog"
            ):
                if not el.get("offscreen"):
                    modal_info = sanitize_untrusted_text(str(el.get("name") or el.get("class_name") or "Dialog"))
                    break
    if modal_info:
        lines.append(f"Modal: {modal_info}")
    elif screen.get("in_menu_mode") or screen.get("in_popup_menu"):
        lines.append("Menu: open")

    # Active progress bar detection.
    for el in elements:
        if isinstance(el, dict) and str(el.get("role", "")) in _PROGRESS_ROLES and not el.get("offscreen"):
            p_name = sanitize_untrusted_text(str(el.get("name") or "Progress")).strip()
            p_val = sanitize_untrusted_text(str(el.get("value") or "")).strip()
            lines.append(f"Progress: {p_name} ({p_val})" if p_val else f"Progress: {p_name}")
            break

    return "\n".join(lines[:5])
