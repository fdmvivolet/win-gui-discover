"""Dialog form decomposition, recipe persistence, and one-shot form-fill compilation (Idea #94)."""

from __future__ import annotations

import copy
from typing import Any

from .models import utc_now_iso
from .schema import _normalize_match_text, rank_match

_EDITABLE_ROLE_MAP: dict[str, str] = {
    "edit": "edit",
    "textbox": "edit",
    "text": "edit",
    "combobox": "combobox",
    "combo": "combobox",
    "dropdown": "combobox",
    "checkbox": "checkbox",
    "check": "checkbox",
    "spinner": "spinner",
    "numericupdown": "spinner",
    "slider": "slider",
    "radiobutton": "radiobutton",
    "radio": "radiobutton",
}

_STANDARD_ACTION_BUTTONS: frozenset[str] = frozenset(
    {"ok", "cancel", "apply", "export", "save", "open", "yes", "no", "close", "generate", "reset", "preview"}
)


def _extract_enum_values(elem: dict[str, Any], all_elements: list[dict[str, Any]]) -> list[str]:
    for key in ("enum_values", "options", "items"):
        raw = elem.get(key)
        if isinstance(raw, list) and raw:
            out: list[str] = []
            for item in raw:
                if isinstance(item, str) and item.strip():
                    out.append(item.strip())
                elif isinstance(item, dict) and item.get("name"):
                    out.append(str(item["name"]).strip())
            if out:
                return out

    parent_id = str(elem.get("automation_id") or elem.get("id") or "").strip()
    parent_name = str(elem.get("name") or "").strip()
    collected: list[str] = []
    for child in all_elements:
        if not isinstance(child, dict):
            continue
        role_low = str(child.get("role", "")).strip().lower()
        if role_low not in ("listitem", "option", "menuitem"):
            continue
        if (parent_id and str(child.get("parent_id", "")).strip() == parent_id) or (
            parent_name and str(child.get("parent_name", "")).strip() == parent_name
        ):
            name = str(child.get("name", "")).strip()
            if name and name not in collected:
                collected.append(name)
    return collected


def _extract_current_value(elem: dict[str, Any], field_type: str) -> Any:
    if field_type in ("checkbox", "radiobutton"):
        for key in ("checked", "is_checked", "selected", "toggle_state", "value"):
            if key in elem and elem[key] is not None:
                val = elem[key]
                if isinstance(val, bool):
                    return val
                low = str(val).strip().lower()
                if low in ("true", "1", "on", "checked", "yes"):
                    return True
                if low in ("false", "0", "off", "unchecked", "no"):
                    return False
        return None
    for key in ("value", "current_value", "text"):
        if key in elem and elem[key] is not None:
            return elem[key]
    return None


def extract_dialog_form(
    uia_elements: list[dict[str, Any]],
    dialog_title: str,
) -> dict[str, Any]:
    """Decompose dialog UIA elements into a compact form schema of fields and action buttons."""
    elements = [e for e in (uia_elements or []) if isinstance(e, dict)]
    indexed_fields: list[tuple[int, int, int, dict[str, Any]]] = []
    actions: list[dict[str, Any]] = []
    seen_buttons: set[str] = set()

    for idx, elem in enumerate(elements):
        if elem.get("offscreen") is True:
            continue
        role = str(elem.get("role", "")).strip()
        role_low = role.lower()
        name = str(elem.get("name") or "").strip()
        aid = str(elem.get("automation_id") or "").strip()
        label = name or aid

        if role_low in _EDITABLE_ROLE_MAP:
            field_type = _EDITABLE_ROLE_MAP[role_low]
            if not label:
                continue
            tab_raw = elem.get("tab_index")
            tab_index = tab_raw if isinstance(tab_raw, int) and not isinstance(tab_raw, bool) else None
            field: dict[str, Any] = {
                "name": label,
                "role": role,
                "field_type": field_type,
                "enabled": bool(elem.get("enabled", True)),
            }
            if aid:
                field["automation_id"] = aid
            cur_val = _extract_current_value(elem, field_type)
            if cur_val is not None:
                field["value"] = cur_val
            if tab_index is not None:
                field["tab_index"] = tab_index
            enum_vals = _extract_enum_values(elem, elements) if field_type == "combobox" else []
            if enum_vals:
                field["enum_values"] = enum_vals
            indexed_fields.append((0 if tab_index is not None else 1, tab_index or 0, idx, field))
            continue

        if role_low == "button" and label:
            norm = _normalize_match_text(label)
            if norm in seen_buttons:
                continue
            seen_buttons.add(norm)
            btn: dict[str, Any] = {
                "name": label,
                "role": role,
                "enabled": bool(elem.get("enabled", True)),
            }
            if aid:
                btn["automation_id"] = aid
            if norm in _STANDARD_ACTION_BUTTONS:
                btn["is_standard"] = True
            actions.append(btn)

    indexed_fields.sort(key=lambda entry: (entry[0], entry[1], entry[2]))
    fields = [entry[3] for entry in indexed_fields]
    # Keep standard dialog actions (OK/Cancel/Apply/Export) ordered first.
    actions.sort(key=lambda b: (0 if b.get("is_standard") else 1))
    return {
        "dialog_title": str(dialog_title or "").strip(),
        "fields": fields,
        "actions": actions,
    }


def save_dialog_recipe(
    profile: dict[str, Any],
    dialog_title: str,
    form_schema: dict[str, Any],
) -> dict[str, Any]:
    """Persist a dialog form recipe inside profile['dialogs'] and return the saved recipe."""
    title = str(dialog_title or "").strip()
    if not title:
        raise ValueError("dialog_title must be a non-empty string")
    if not isinstance(form_schema, dict):
        raise ValueError("form_schema must be an object")

    dialogs = profile.setdefault("dialogs", {})
    if not isinstance(dialogs, dict):
        raise ValueError("profile['dialogs'] must be an object")

    recipe = copy.deepcopy(form_schema)
    recipe.setdefault("dialog_title", title)
    recipe["updated_at"] = utc_now_iso()
    dialogs[title] = recipe
    return recipe


def _match_best_entry(query: str, entries: list[dict[str, Any]]) -> tuple[int, dict[str, Any]] | None:
    best: tuple[int, int, dict[str, Any]] | None = None
    for idx, entry in enumerate(entries):
        tiers = [
            rank_match(query, str(entry.get(k, "")))
            for k in ("name", "automation_id")
            if entry.get(k)
        ]
        valid = [t for t in tiers if t is not None]
        if not valid:
            continue
        tier = min(valid)
        cand = (tier, idx, entry)
        if best is None or cand[:2] < best[:2]:
            best = cand
    return (best[1], best[2]) if best is not None else None


def _to_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    low = str(val).strip().lower()
    if low in ("true", "1", "yes", "on", "checked"):
        return True
    if low in ("false", "0", "no", "off", "unchecked", ""):
        return False
    raise ValueError(f"Invalid boolean field value: {val!r}")


def compile_form_fill(
    form_schema: dict[str, Any],
    values_dict: dict[str, Any],
) -> list[dict[str, Any]]:
    """Compile a single JSON dict of field values (plus optional 'action') into ordered macro steps."""
    if not isinstance(form_schema, dict):
        raise ValueError("form_schema must be an object")
    if not isinstance(values_dict, dict):
        raise ValueError("values_dict must be an object")

    fields = [f for f in (form_schema.get("fields") or []) if isinstance(f, dict)]
    actions = [a for a in (form_schema.get("actions") or []) if isinstance(a, dict)]

    requested_action: str | None = None
    matched_updates: list[tuple[int, dict[str, Any], Any]] = []
    for key, val in values_dict.items():
        if key == "action":
            requested_action = str(val).strip() if val is not None else None
            continue
        match = _match_best_entry(str(key), fields)
        if match is None:
            raise ValueError(f"Unknown dialog field: {key!r}")
        field_idx, field = match
        matched_updates.append((field_idx, field, val))

    matched_updates.sort(key=lambda item: item[0])
    steps: list[dict[str, Any]] = []
    for _, field, val in matched_updates:
        name = str(field.get("name", ""))
        role = str(field.get("role", ""))
        aid = str(field.get("automation_id", "")).strip()
        ftype = str(field.get("field_type") or _EDITABLE_ROLE_MAP.get(role.lower(), "edit"))

        if ftype in ("edit", "spinner", "slider"):
            step: dict[str, Any] = {
                "action": "set_value",
                "query": name,
                "role": role,
                "value": str(val),
                "readback": True,
            }
            if aid:
                step["automation_id"] = aid
            steps.append(step)
        elif ftype == "combobox":
            desired = str(val)
            enum_vals = list(field.get("enum_values") or [])
            if enum_vals:
                chosen = None
                for opt in enum_vals:
                    if str(opt).strip().lower() == desired.strip().lower():
                        chosen = str(opt)
                        break
                if chosen is None:
                    raise ValueError(f"Invalid option {desired!r} for ComboBox '{name}'; expected one of {enum_vals}")
                desired = chosen
            step = {
                "action": "set_value",
                "query": name,
                "role": role,
                "value": desired,
                "readback": True,
            }
            if aid:
                step["automation_id"] = aid
            steps.append(step)
        elif ftype == "checkbox":
            want = _to_bool(val)
            cur = field.get("value")
            if isinstance(cur, bool) and cur == want:
                continue
            step = {"action": "click_uia", "query": name, "role": role}
            if aid:
                step["automation_id"] = aid
            steps.append(step)
        elif ftype == "radiobutton":
            if not _to_bool(val):
                continue
            step = {"action": "click_uia", "query": name, "role": role}
            if aid:
                step["automation_id"] = aid
            steps.append(step)

    if requested_action:
        if actions:
            btn_match = _match_best_entry(requested_action, actions)
            if btn_match is None:
                raise ValueError(f"Unknown dialog action button: {requested_action!r}")
            btn = btn_match[1]
            btn_step: dict[str, Any] = {"action": "click_uia", "query": btn["name"], "role": btn.get("role", "Button")}
            if btn.get("automation_id"):
                btn_step["automation_id"] = btn["automation_id"]
            steps.append(btn_step)
        else:
            steps.append({"action": "click_uia", "query": requested_action, "role": "Button"})

    return steps
