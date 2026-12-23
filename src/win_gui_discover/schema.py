"""JSON Schema loading, validation, persistence, and profile merging."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .models import (
    DEFAULT_ANCHOR_FALLBACK_ORDER,
    PROFILE_SCHEMA_VERSION,
    normalize_process_name,
    sanitize_filename_token,
    utc_now_iso,
)

try:
    from jsonschema import Draft202012Validator  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - fallback path tested explicitly
    Draft202012Validator = None  # type: ignore[assignment]

DEFAULT_SCHEMA_PATH = Path(__file__).resolve().parent.parent.parent / "schemas" / "app_profile.schema.json"
DEFAULT_PROFILES_DIR = Path(__file__).resolve().parent.parent.parent / "profiles"

_VALID_ANCHORS = frozenset(DEFAULT_ANCHOR_FALLBACK_ORDER)
_VALID_TOP_KEYS = frozenset(
    {
        "schema_version",
        "process",
        "version",
        "display_name",
        "executable",
        "framework",
        "locale",
        "generated_at",
        "updated_at",
        "source_tool",
        "notes",
        "anchor_fallback_order",
        "windows",
        "menus",
        "hotkeys",
        "controls",
        "macros",
    }
)


def load_schema(schema_path: Path | str | None = None) -> dict[str, Any]:
    """Load the app profile JSON Schema."""
    path = Path(schema_path) if schema_path else DEFAULT_SCHEMA_PATH
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def _fallback_validate(profile: Any) -> list[str]:
    """Minimal zero-dependency validation used when jsonschema is unavailable."""
    errors: list[str] = []
    if not isinstance(profile, dict):
        return ["profile must be a JSON object"]

    for req in ("schema_version", "process", "version"):
        if req not in profile:
            errors.append(f"missing required field '{req}'")
    if profile.get("schema_version") != PROFILE_SCHEMA_VERSION:
        errors.append(f"schema_version must be '{PROFILE_SCHEMA_VERSION}'")
    for sfield in ("process", "version"):
        val = profile.get(sfield)
        if sfield in profile and (not isinstance(val, str) or not val.strip()):
            errors.append(f"'{sfield}' must be a non-empty string")

    extra = set(profile.keys()) - _VALID_TOP_KEYS
    if extra:
        errors.append(f"unexpected top-level fields: {sorted(extra)}")

    anchors = profile.get("anchor_fallback_order")
    if anchors is not None:
        if not isinstance(anchors, list) or not anchors:
            errors.append("'anchor_fallback_order' must be a non-empty array")
        else:
            seen: set[str] = set()
            for a in anchors:
                if a not in _VALID_ANCHORS:
                    errors.append(f"invalid anchor type: {a!r}")
                elif a in seen:
                    errors.append(f"duplicate anchor type: {a!r}")
                seen.add(a)

    for list_field in ("windows", "menus", "controls"):
        if list_field in profile and not isinstance(profile[list_field], list):
            errors.append(f"'{list_field}' must be an array")
    for dict_field in ("hotkeys", "macros"):
        if dict_field in profile and not isinstance(profile[dict_field], dict):
            errors.append(f"'{dict_field}' must be an object")
    if isinstance(profile.get("macros"), dict):
        for name, macro in profile["macros"].items():
            if not isinstance(macro, dict) or not isinstance(macro.get("steps"), list) or not macro["steps"]:
                errors.append(f"macro '{name}' must be an object with a non-empty 'steps' array")
    return errors


def validate_profile(
    profile: dict[str, Any],
    *,
    schema_path: Path | str | None = None,
    use_jsonschema: bool = True,
) -> list[str]:
    """Validate a profile dict against app_profile.schema.json. Returns list of error messages."""
    if use_jsonschema and Draft202012Validator is not None:
        schema = load_schema(schema_path)
        validator = Draft202012Validator(schema)
        errs = sorted(validator.iter_errors(profile), key=lambda e: list(e.path))
        formatted: list[str] = []
        for err in errs:
            loc = ".".join(str(p) for p in err.path) or "$"
            formatted.append(f"{loc}: {err.message}")
        return formatted
    return _fallback_validate(profile)


def profile_filename(process: str, version: str) -> str:
    """Build profiles/<app>_<version>.json filename."""
    app_tok = sanitize_filename_token(normalize_process_name(process).lower())
    ver_tok = sanitize_filename_token(version)
    return f"{app_tok}_{ver_tok}.json"


def profile_path_for(
    process: str,
    version: str,
    profiles_dir: Path | str | None = None,
) -> Path:
    """Resolve full path for a profile under profiles_dir."""
    base = Path(profiles_dir) if profiles_dir else DEFAULT_PROFILES_DIR
    return base / profile_filename(process, version)


def load_profile(path: Path | str, *, validate: bool = True) -> dict[str, Any]:
    """Load and optionally validate a profile JSON file."""
    p = Path(path)
    with p.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if validate:
        errors = validate_profile(data)
        if errors:
            raise ValueError(f"Invalid profile {p}: " + "; ".join(errors[:5]))
    return data


def save_profile(
    profile: dict[str, Any],
    path: Path | str | None = None,
    *,
    profiles_dir: Path | str | None = None,
    validate: bool = True,
) -> Path:
    """Validate and save a profile JSON file with UTF-8 encoding."""
    if validate:
        errors = validate_profile(profile)
        if errors:
            raise ValueError("Refusing to save invalid profile: " + "; ".join(errors[:5]))
    dest = Path(path) if path else profile_path_for(profile["process"], profile["version"], profiles_dir)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open("w", encoding="utf-8") as fh:
        json.dump(profile, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    return dest


def list_profiles(profiles_dir: Path | str | None = None) -> list[dict[str, Any]]:
    """List saved profile JSON files with basic metadata."""
    base = Path(profiles_dir) if profiles_dir else DEFAULT_PROFILES_DIR
    if not base.exists():
        return []
    entries: list[dict[str, Any]] = []
    for p in sorted(base.glob("*.json")):
        try:
            data = load_profile(p, validate=False)
            errs = validate_profile(data)
            entries.append(
                {
                    "path": str(p),
                    "filename": p.name,
                    "process": data.get("process", ""),
                    "version": data.get("version", ""),
                    "framework": data.get("framework", ""),
                    "valid": len(errs) == 0,
                    "errors": errs[:3],
                    "counts": {
                        "windows": len(data.get("windows", [])),
                        "menus": len(data.get("menus", [])),
                        "hotkeys": len(data.get("hotkeys", {})),
                        "controls": len(data.get("controls", [])),
                        "macros": len(data.get("macros", {})),
                    },
                }
            )
        except Exception as exc:
            entries.append({"path": str(p), "filename": p.name, "valid": False, "errors": [str(exc)]})
    return entries


def _hotkey_combo(val: Any) -> str:
    if isinstance(val, str):
        return val
    if isinstance(val, dict):
        return str(val.get("combo", ""))
    return ""


def merge_profiles(existing: dict[str, Any], discovered: dict[str, Any]) -> dict[str, Any]:
    """Merge newly discovered capabilities into an existing profile without losing manual macros."""
    merged = dict(existing)
    for key in ("schema_version", "process", "version", "display_name", "executable", "framework", "locale", "source_tool"):
        if discovered.get(key):
            merged[key] = discovered[key]
    merged["generated_at"] = existing.get("generated_at") or discovered.get("generated_at") or utc_now_iso()
    merged["updated_at"] = utc_now_iso()
    if not merged.get("anchor_fallback_order"):
        merged["anchor_fallback_order"] = list(discovered.get("anchor_fallback_order") or DEFAULT_ANCHOR_FALLBACK_ORDER)

    if discovered.get("windows"):
        merged["windows"] = list(discovered["windows"])
    if discovered.get("menus"):
        merged["menus"] = list(discovered["menus"])
    if discovered.get("controls"):
        merged["controls"] = list(discovered["controls"])

    # Keep manual/verified hotkeys unless newly discovered entry has higher confidence.
    hotkeys = dict(existing.get("hotkeys", {}))
    for k, new_val in (discovered.get("hotkeys") or {}).items():
        old_val = hotkeys.get(k)
        if old_val is None:
            hotkeys[k] = new_val
            continue
        old_src = old_val.get("source", "") if isinstance(old_val, dict) else "manual"
        if old_src in ("manual", "macro_verified"):
            continue
        old_conf = float(old_val.get("confidence", 0.5)) if isinstance(old_val, dict) else 1.0
        new_conf = float(new_val.get("confidence", 0.5)) if isinstance(new_val, dict) else 1.0
        if new_conf >= old_conf or not _hotkey_combo(old_val):
            hotkeys[k] = new_val
    merged["hotkeys"] = hotkeys

    # Always preserve existing macros (and add any new ones from discovered).
    macros = dict(discovered.get("macros", {}))
    macros.update(existing.get("macros", {}))
    merged["macros"] = macros
    return merged


def query_profile(
    profile: dict[str, Any],
    *,
    hotkey: str = "",
    macro: str = "",
    menu_item: str = "",
    control: str = "",
) -> dict[str, Any]:
    """Return a compact subset of a cached profile to avoid loading the full JSON into LLM context."""
    res: dict[str, Any] = {
        "ok": True,
        "process": profile.get("process", ""),
        "version": profile.get("version", ""),
        "matches": {},
    }
    wanted = {
        "hotkey": (hotkey or "").strip(),
        "macro": (macro or "").strip(),
        "menu_item": (menu_item or "").strip(),
        "control": (control or "").strip(),
    }
    if not any(wanted.values()):
        res["summary"] = {
            "windows": len(profile.get("windows", [])),
            "menus": [m.get("clean_name") or m.get("name", "") for m in profile.get("menus", [])],
            "hotkey_keys": sorted((profile.get("hotkeys") or {}).keys()),
            "macro_keys": sorted((profile.get("macros") or {}).keys()),
            "controls": len(profile.get("controls", [])),
        }
        return res

    if wanted["hotkey"]:
        q = wanted["hotkey"].lower()
        hotkeys = profile.get("hotkeys") or {}
        if wanted["hotkey"] in hotkeys:
            res["matches"]["hotkey"] = {wanted["hotkey"]: hotkeys[wanted["hotkey"]]}
        else:
            res["matches"]["hotkey"] = {
                k: v
                for k, v in hotkeys.items()
                if q in k.lower() or (isinstance(v, dict) and q in str(v.get("description", "")).lower())
            }

    if wanted["macro"]:
        q = wanted["macro"].lower()
        macros = profile.get("macros") or {}
        if wanted["macro"] in macros:
            res["matches"]["macro"] = {wanted["macro"]: macros[wanted["macro"]]}
        else:
            res["matches"]["macro"] = {
                k: v
                for k, v in macros.items()
                if q in k.lower() or q in str((v or {}).get("description", "")).lower()
            }

    if wanted["menu_item"]:
        q = wanted["menu_item"].lower()
        found_items: list[dict[str, Any]] = []
        for menu in profile.get("menus") or []:
            mname = str(menu.get("clean_name") or menu.get("name", ""))
            if q in mname.lower() or q in str(menu.get("name", "")).lower():
                found_items.append({k: v for k, v in menu.items() if k != "items"} | {"item_count": len(menu.get("items", []))})
            for sub in menu.get("items") or []:
                if (
                    q in str(sub.get("clean_name", "")).lower()
                    or q in str(sub.get("name", "")).lower()
                    or q in str(sub.get("automation_id", "")).lower()
                ):
                    found_items.append(sub)
        res["matches"]["menu_item"] = found_items

    if wanted["control"]:
        q = wanted["control"].lower()
        res["matches"]["control"] = [
            c
            for c in (profile.get("controls") or [])
            if q in str(c.get("name", "")).lower()
            or q in str(c.get("automation_id", "")).lower()
            or q in str(c.get("id", "")).lower()
        ]

    res["found"] = any(bool(v) for v in res["matches"].values())
    return res


def record_macro(
    profile: dict[str, Any],
    macro_name: str,
    macro_def: dict[str, Any],
    *,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Add (or overwrite) a schema-validated macro inside a copy of profile."""
    name = str(macro_name or "").strip()
    if not name:
        raise ValueError("macro_name must be a non-empty string")
    if not isinstance(macro_def, dict) or not isinstance(macro_def.get("steps"), list) or not macro_def["steps"]:
        raise ValueError("macro_def must be an object with a non-empty 'steps' array")

    existing_macros = dict(profile.get("macros") or {})
    if name in existing_macros and not overwrite:
        raise ValueError(f"macro_already_exists: Macro '{name}' already exists; pass overwrite=True to replace it.")

    updated = dict(profile)
    existing_macros[name] = dict(macro_def)
    updated["macros"] = existing_macros
    updated["updated_at"] = utc_now_iso()

    errors = validate_profile(updated)
    if errors:
        raise ValueError("Refusing to record invalid macro: " + "; ".join(errors[:5]))
    return updated
