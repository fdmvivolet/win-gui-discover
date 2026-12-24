"""JSON Schema loading, validation, persistence, and profile merging."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable, Iterable

from .models import (
    DEFAULT_ANCHOR_FALLBACK_ORDER,
    PROFILE_SCHEMA_VERSION,
    SUPPORTED_SCHEMA_VERSIONS,
    ProfileMatch,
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
        "app",
        "ui_state_hash",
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
        "dialogs",
        "lessons",
        "macro_stats",
    }
)
_VALID_APP_KEYS = frozenset({"engine", "command_palette", "dismiss_modals", "help_paths"})
_VALID_COMMAND_PALETTE_KEYS = frozenset({"hotkey", "method"})
_VALID_MACRO_STAT_KEYS = frozenset({"success_rate", "avg_exec_ms", "runs"})
_VALID_SET_VALUE_METHODS = frozenset({"value_pattern", "select_all_paste", "virtual_keys"})

MATCH_TIER_NAMES: dict[int, str] = {
    1: "exact",
    2: "prefix",
    3: "word_boundary",
    4: "substring",
}


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _validate_item_extensions(entry: Any, loc: str, errors: list[str], *, recursive_items: bool = False) -> None:
    if not isinstance(entry, dict):
        errors.append(f"{loc} must be an object")
        return
    if "requires_confirm" in entry and not isinstance(entry["requires_confirm"], bool):
        errors.append(f"{loc}.requires_confirm must be a boolean")
    if "enum_values" in entry:
        evs = entry["enum_values"]
        if not isinstance(evs, list) or not all(isinstance(v, str) for v in evs):
            errors.append(f"{loc}.enum_values must be an array of strings")
    if "tab_index" in entry and not _is_int(entry["tab_index"]):
        errors.append(f"{loc}.tab_index must be an integer")
    if recursive_items and isinstance(entry.get("items"), list):
        for idx, sub in enumerate(entry["items"]):
            _validate_item_extensions(sub, f"{loc}.items[{idx}]", errors, recursive_items=True)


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
    if profile.get("schema_version") not in SUPPORTED_SCHEMA_VERSIONS:
        allowed = ", ".join(repr(v) for v in SUPPORTED_SCHEMA_VERSIONS)
        errors.append(f"schema_version must be one of {allowed} (default {PROFILE_SCHEMA_VERSION!r})")
    for sfield in ("process", "version"):
        val = profile.get(sfield)
        if sfield in profile and (not isinstance(val, str) or not val.strip()):
            errors.append(f"'{sfield}' must be a non-empty string")
    if "ui_state_hash" in profile and not isinstance(profile["ui_state_hash"], str):
        errors.append("'ui_state_hash' must be a string")

    extra = set(profile.keys()) - _VALID_TOP_KEYS
    if extra:
        errors.append(f"unexpected top-level fields: {sorted(extra)}")

    if "app" in profile:
        app_obj = profile["app"]
        if not isinstance(app_obj, dict):
            errors.append("'app' must be an object")
        else:
            extra_app = set(app_obj.keys()) - _VALID_APP_KEYS
            if extra_app:
                errors.append(f"unexpected app fields: {sorted(extra_app)}")
            if "engine" in app_obj and not isinstance(app_obj["engine"], str):
                errors.append("'app.engine' must be a string")
            if "command_palette" in app_obj:
                cp = app_obj["command_palette"]
                if not isinstance(cp, dict):
                    errors.append("'app.command_palette' must be an object")
                else:
                    extra_cp = set(cp.keys()) - _VALID_COMMAND_PALETTE_KEYS
                    if extra_cp:
                        errors.append(f"unexpected app.command_palette fields: {sorted(extra_cp)}")
                    for cp_key in _VALID_COMMAND_PALETTE_KEYS:
                        if cp_key in cp and not isinstance(cp[cp_key], str):
                            errors.append(f"'app.command_palette.{cp_key}' must be a string")
            if "dismiss_modals" in app_obj:
                dm = app_obj["dismiss_modals"]
                if not isinstance(dm, list) or not all(isinstance(x, (str, dict)) for x in dm):
                    errors.append("'app.dismiss_modals' must be an array of strings or objects")
            if "help_paths" in app_obj:
                hp = app_obj["help_paths"]
                if not isinstance(hp, list) or not all(isinstance(x, str) for x in hp):
                    errors.append("'app.help_paths' must be an array of strings")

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

    for list_field in ("windows", "menus", "controls", "lessons"):
        if list_field in profile and not isinstance(profile[list_field], list):
            errors.append(f"'{list_field}' must be an array")
    if isinstance(profile.get("menus"), list):
        for idx, entry in enumerate(profile["menus"]):
            _validate_item_extensions(entry, f"menus[{idx}]", errors, recursive_items=True)
    if isinstance(profile.get("controls"), list):
        for idx, entry in enumerate(profile["controls"]):
            _validate_item_extensions(entry, f"controls[{idx}]", errors, recursive_items=False)
    if isinstance(profile.get("lessons"), list):
        for idx, entry in enumerate(profile["lessons"]):
            if not isinstance(entry, dict):
                errors.append(f"lessons[{idx}] must be an object")

    for dict_field in ("hotkeys", "macros", "dialogs", "macro_stats"):
        if dict_field in profile and not isinstance(profile[dict_field], dict):
            errors.append(f"'{dict_field}' must be an object")
    if isinstance(profile.get("dialogs"), dict):
        for dname, drecipe in profile["dialogs"].items():
            if not isinstance(drecipe, dict):
                errors.append(f"dialog '{dname}' must be an object")
    if isinstance(profile.get("macro_stats"), dict):
        for mname, stat in profile["macro_stats"].items():
            if not isinstance(stat, dict):
                errors.append(f"macro_stats['{mname}'] must be an object")
                continue
            extra_stat = set(stat.keys()) - _VALID_MACRO_STAT_KEYS
            if extra_stat:
                errors.append(f"unexpected macro_stats['{mname}'] fields: {sorted(extra_stat)}")
            if "success_rate" in stat:
                sr = stat["success_rate"]
                if not _is_number(sr) or sr < 0.0 or sr > 1.0:
                    errors.append(f"macro_stats['{mname}'].success_rate must be a number in [0, 1]")
            if "avg_exec_ms" in stat:
                avg = stat["avg_exec_ms"]
                if not _is_number(avg) or avg < 0.0:
                    errors.append(f"macro_stats['{mname}'].avg_exec_ms must be a non-negative number")
            if "runs" in stat:
                runs = stat["runs"]
                if not _is_int(runs) or runs < 0:
                    errors.append(f"macro_stats['{mname}'].runs must be a non-negative integer")
    if isinstance(profile.get("macros"), dict):
        for name, macro in profile["macros"].items():
            if not isinstance(macro, dict) or not isinstance(macro.get("steps"), list) or not macro["steps"]:
                errors.append(f"macro '{name}' must be an object with a non-empty 'steps' array")
                continue
            for sidx, step in enumerate(macro["steps"]):
                if not isinstance(step, dict):
                    errors.append(f"macro '{name}'.steps[{sidx}] must be an object")
                    continue
                if "value" in step and not isinstance(step["value"], str):
                    errors.append(f"macro '{name}'.steps[{sidx}].value must be a string")
                if "automation_id" in step and not isinstance(step["automation_id"], str):
                    errors.append(f"macro '{name}'.steps[{sidx}].automation_id must be a string")
                if "readback" in step and not isinstance(step["readback"], bool):
                    errors.append(f"macro '{name}'.steps[{sidx}].readback must be a boolean")
                if "set_value_methods" in step:
                    methods = step["set_value_methods"]
                    if not isinstance(methods, list) or not all(
                        isinstance(m, str) and m in _VALID_SET_VALUE_METHODS for m in methods
                    ):
                        errors.append(
                            f"macro '{name}'.steps[{sidx}].set_value_methods must be an array of "
                            f"{sorted(_VALID_SET_VALUE_METHODS)}"
                        )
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


def _normalize_match_text(text: str) -> str:
    """Normalize a label for deterministic ranking (strip '&', trailing ellipses, casefold)."""
    s = (text or "").replace("&", "").strip()
    s = re.sub(r"[\u2026.]+$", "", s).strip()
    return s.lower()


def _match_sort_key(query: str, candidate: str) -> tuple[int, int, int, str] | None:
    """Return (tier, subtier, len, norm_candidate) or None if no match.

    Tiers:
      1 = exact match
      2 = prefix match
      3 = word-boundary match (subtier 0 = full word, 1 = word-start)
      4 = substring match
    """
    nq = _normalize_match_text(query)
    if not nq:
        return None
    raw_cand = candidate or ""
    variants = [raw_cand]
    if "\t" not in (query or "") and "\t" in raw_cand:
        variants.insert(0, raw_cand.split("\t", 1)[0])

    best: tuple[int, int, int, str] | None = None
    for variant in variants:
        nc = _normalize_match_text(variant)
        if not nc:
            continue
        key: tuple[int, int, int, str] | None = None
        if nc == nq:
            key = (1, 0, len(nc), nc)
        elif nc.startswith(nq):
            key = (2, 0, len(nc), nc)
        elif re.search(rf"(?<![^\W_]){re.escape(nq)}(?![^\W_])", nc):
            key = (3, 0, len(nc), nc)
        elif re.search(rf"(?<![^\W_]){re.escape(nq)}", nc):
            key = (3, 1, len(nc), nc)
        elif nq in nc:
            key = (4, 0, len(nc), nc)
        if key is not None and (best is None or key < best):
            best = key
    return best


def rank_match(query: str, candidate: str) -> int | None:
    """Score query against candidate using strict priority (1=exact, 2=prefix, 3=word_boundary, 4=substring, None=no match)."""
    sk = _match_sort_key(query, candidate)
    return sk[0] if sk is not None else None


def _default_candidate_texts(item: Any) -> list[str]:
    if isinstance(item, str):
        return [item]
    if isinstance(item, dict):
        return [
            str(item.get(field, ""))
            for field in ("clean_name", "name", "automation_id", "id", "description")
            if item.get(field)
        ]
    return [str(item)]


def _best_item_sort_key(query: str, texts: Iterable[str]) -> tuple[int, int, int, int, str] | None:
    best: tuple[int, int, int, int, str] | None = None
    for field_idx, text in enumerate(texts):
        sk = _match_sort_key(query, text)
        if sk is None:
            continue
        # Rank strictly by match tier first; prefer earlier fields only within the same tier.
        cand_key = (sk[0], sk[1], field_idx, sk[2], sk[3])
        if best is None or cand_key < best:
            best = cand_key
    return best


def rank_candidates(
    query: str,
    items: Iterable[Any],
    *,
    key: Callable[[Any], str | Iterable[str]] | None = None,
) -> list[Any]:
    """Filter and deterministically rank candidate items by exact > prefix > word_boundary > substring."""
    ranked: list[tuple[tuple[int, int, int, int, str], int, Any]] = []
    for idx, item in enumerate(items):
        if key is None:
            texts = _default_candidate_texts(item)
        else:
            extracted = key(item)
            texts = [extracted] if isinstance(extracted, str) else [str(x) for x in extracted]
        sk = _best_item_sort_key(query, texts)
        if sk is not None:
            ranked.append((sk, idx, item))
    ranked.sort(key=lambda entry: (entry[0], entry[1]))
    return [entry[2] for entry in ranked]


def _parse_version_info(version: str) -> tuple[tuple[int, ...], bool]:
    """Extract numeric version tuple and wildcard flag (e.g. '3.7.x' -> ((3, 7), True))."""
    raw = (version or "").strip()
    is_wildcard = bool(re.search(r"(?:^|[._-])x$", raw, flags=re.IGNORECASE))
    nums = tuple(int(tok) for tok in re.findall(r"\d+", raw))
    return nums, is_wildcard


def _common_prefix_len(a: tuple[int, ...], b: tuple[int, ...]) -> int:
    count = 0
    for xa, xb in zip(a, b):
        if xa != xb:
            break
        count += 1
    return count


def find_best_profile(
    profiles_dir: Path | str,
    app_name: str,
    version: str | None = None,
) -> ProfileMatch | None:
    """Find the best cached profile for app_name with exact or fuzzy version matching.

    Resolution order:
      1. Exact (app_name, version) match -> fuzzy_version=False, match_reason='exact'
      2. Closest semver/numeric prefix match (e.g. 3.7.x for 3.7.2) -> fuzzy_version=True, match_reason='prefix'
      3. Latest known profile for app_name -> fuzzy_version=True, match_reason='latest'
      4. None if no profile exists for app_name.
    """
    base = Path(profiles_dir)
    if not base.exists():
        return None
    target_app = normalize_process_name(app_name).lower()
    if not target_app:
        return None

    req_ver = version.strip() if isinstance(version, str) and version.strip() else None
    candidates: list[tuple[Path, dict[str, Any], str]] = []
    for p in sorted(base.glob("*.json")):
        try:
            data = load_profile(p, validate=False)
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        proc = normalize_process_name(str(data.get("process", ""))).lower()
        if proc == target_app:
            candidates.append((p, data, str(data.get("version", "")).strip()))

    if not candidates:
        return None

    if req_ver is not None:
        for p, data, cand_ver in candidates:
            if cand_ver.lower() == req_ver.lower():
                return {
                    "path": str(p),
                    "process": str(data.get("process", "")),
                    "version": cand_ver,
                    "requested_version": req_ver,
                    "fuzzy_version": False,
                    "match_reason": "exact",
                    "profile": data,
                }

        req_parts, _ = _parse_version_info(req_ver)
        if req_parts:
            prefix_scored: list[tuple[tuple[int, int, int, tuple[int, ...], str, str], Path, dict[str, Any], str]] = []
            for p, data, cand_ver in candidates:
                cand_parts, is_wild = _parse_version_info(cand_ver)
                common = _common_prefix_len(req_parts, cand_parts)
                if common == 0:
                    continue
                exact_wild = 1 if (is_wild and len(cand_parts) == common) else 0
                if common < len(req_parts) and common < len(cand_parts):
                    diverge_dist = abs(req_parts[common] - cand_parts[common])
                elif exact_wild:
                    diverge_dist = 0
                else:
                    diverge_dist = abs(len(req_parts) - len(cand_parts))
                score = (common, exact_wild, -diverge_dist, cand_parts, str(data.get("updated_at", "")), cand_ver)
                prefix_scored.append((score, p, data, cand_ver))
            if prefix_scored:
                prefix_scored.sort(key=lambda entry: entry[0], reverse=True)
                _, p, data, cand_ver = prefix_scored[0]
                return {
                    "path": str(p),
                    "process": str(data.get("process", "")),
                    "version": cand_ver,
                    "requested_version": req_ver,
                    "fuzzy_version": True,
                    "match_reason": "prefix",
                    "profile": data,
                }

    candidates.sort(
        key=lambda entry: (
            _parse_version_info(entry[2])[0],
            str(entry[1].get("updated_at", "")),
            entry[2],
            entry[0].name,
        ),
        reverse=True,
    )
    p, data, cand_ver = candidates[0]
    return {
        "path": str(p),
        "process": str(data.get("process", "")),
        "version": cand_ver,
        "requested_version": req_ver,
        "fuzzy_version": True,
        "match_reason": "latest",
        "profile": data,
    }


def _flatten_menus_for_diff(menus: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Index menus and nested menu items deterministically by logical path."""
    indexed: dict[str, dict[str, Any]] = {}

    def _walk(items: list[dict[str, Any]], parent_path: tuple[str, ...]) -> None:
        counts: dict[str, int] = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            label = str(item.get("clean_name") or item.get("name") or "").strip()
            norm = _normalize_match_text(label) or label
            base_key = " > ".join((*parent_path, norm)) if parent_path else norm
            counts[base_key] = counts.get(base_key, 0) + 1
            key = base_key if counts[base_key] == 1 else f"{base_key}#{counts[base_key]}"
            snapshot = {k: v for k, v in item.items() if k != "items"}
            indexed[key] = snapshot
            children = item.get("items")
            if isinstance(children, list) and children:
                _walk(children, (*parent_path, norm))

    _walk(menus, ())
    return indexed


def _index_controls_for_diff(controls: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Index controls by id, automation_id, or role:name (with collision suffixes)."""
    indexed: dict[str, dict[str, Any]] = {}
    counts: dict[str, int] = {}
    for ctrl in controls:
        if not isinstance(ctrl, dict):
            continue
        if ctrl.get("id"):
            base_key = f"id:{ctrl['id']}"
        elif ctrl.get("automation_id"):
            base_key = f"aid:{ctrl['automation_id']}"
        else:
            role = str(ctrl.get("role", "")).strip()
            name = _normalize_match_text(str(ctrl.get("name", "")))
            base_key = f"{role}:{name}"
        counts[base_key] = counts.get(base_key, 0) + 1
        key = base_key if counts[base_key] == 1 else f"{base_key}#{counts[base_key]}"
        indexed[key] = dict(ctrl)
    return indexed


def _changed_field_names(old_obj: Any, new_obj: Any) -> list[str]:
    if not isinstance(old_obj, dict) or not isinstance(new_obj, dict):
        return []
    keys = sorted(set(old_obj.keys()) | set(new_obj.keys()))
    return [k for k in keys if old_obj.get(k) != new_obj.get(k)]


def profile_diff(old_profile: dict[str, Any], new_profile: dict[str, Any]) -> dict[str, Any]:
    """Compute structured added/removed/changed diff across menus, hotkeys, controls, and macros."""
    old_menus = _flatten_menus_for_diff(list(old_profile.get("menus") or []))
    new_menus = _flatten_menus_for_diff(list(new_profile.get("menus") or []))
    menu_added = [{"key": k, "entry": new_menus[k]} for k in sorted(set(new_menus) - set(old_menus))]
    menu_removed = [{"key": k, "entry": old_menus[k]} for k in sorted(set(old_menus) - set(new_menus))]
    menu_changed = [
        {
            "key": k,
            "changed_fields": _changed_field_names(old_menus[k], new_menus[k]),
            "old": old_menus[k],
            "new": new_menus[k],
        }
        for k in sorted(set(old_menus) & set(new_menus))
        if old_menus[k] != new_menus[k]
    ]

    old_hk = dict(old_profile.get("hotkeys") or {})
    new_hk = dict(new_profile.get("hotkeys") or {})
    hk_added = {k: new_hk[k] for k in sorted(set(new_hk) - set(old_hk))}
    hk_removed = {k: old_hk[k] for k in sorted(set(old_hk) - set(new_hk))}
    hk_changed = {
        k: {"old": old_hk[k], "new": new_hk[k]}
        for k in sorted(set(old_hk) & set(new_hk))
        if old_hk[k] != new_hk[k]
    }

    old_ctrl = _index_controls_for_diff(list(old_profile.get("controls") or []))
    new_ctrl = _index_controls_for_diff(list(new_profile.get("controls") or []))
    ctrl_added = [{"key": k, "entry": new_ctrl[k]} for k in sorted(set(new_ctrl) - set(old_ctrl))]
    ctrl_removed = [{"key": k, "entry": old_ctrl[k]} for k in sorted(set(old_ctrl) - set(new_ctrl))]
    ctrl_changed = [
        {
            "key": k,
            "changed_fields": _changed_field_names(old_ctrl[k], new_ctrl[k]),
            "old": old_ctrl[k],
            "new": new_ctrl[k],
        }
        for k in sorted(set(old_ctrl) & set(new_ctrl))
        if old_ctrl[k] != new_ctrl[k]
    ]

    old_macros = dict(old_profile.get("macros") or {})
    new_macros = dict(new_profile.get("macros") or {})
    macro_added = {k: new_macros[k] for k in sorted(set(new_macros) - set(old_macros))}
    macro_removed = {k: old_macros[k] for k in sorted(set(old_macros) - set(new_macros))}
    macro_changed = {
        k: {"old": old_macros[k], "new": new_macros[k]}
        for k in sorted(set(old_macros) & set(new_macros))
        if old_macros[k] != new_macros[k]
    }

    counts = {
        "menus": {"added": len(menu_added), "removed": len(menu_removed), "changed": len(menu_changed)},
        "hotkeys": {"added": len(hk_added), "removed": len(hk_removed), "changed": len(hk_changed)},
        "controls": {"added": len(ctrl_added), "removed": len(ctrl_removed), "changed": len(ctrl_changed)},
        "macros": {"added": len(macro_added), "removed": len(macro_removed), "changed": len(macro_changed)},
    }
    has_changes = any(
        c["added"] or c["removed"] or c["changed"]
        for c in counts.values()
    )
    if not has_changes:
        summary = "No changes."
    else:
        parts = [
            f"{section} +{c['added']}/-{c['removed']}/~{c['changed']}"
            for section, c in counts.items()
            if c["added"] or c["removed"] or c["changed"]
        ]
        summary = "; ".join(parts)

    return {
        "ok": True,
        "old_process": old_profile.get("process", ""),
        "new_process": new_profile.get("process", ""),
        "old_version": old_profile.get("version", ""),
        "new_version": new_profile.get("version", ""),
        "has_changes": has_changes,
        "menus": {"added": menu_added, "removed": menu_removed, "changed": menu_changed},
        "hotkeys": {"added": hk_added, "removed": hk_removed, "changed": hk_changed},
        "controls": {"added": ctrl_added, "removed": ctrl_removed, "changed": ctrl_changed},
        "macros": {"added": macro_added, "removed": macro_removed, "changed": macro_changed},
        "counts": counts,
        "summary": summary,
    }


def merge_profiles(existing: dict[str, Any], discovered: dict[str, Any]) -> dict[str, Any]:
    """Merge newly discovered capabilities into an existing profile without losing manual macros."""
    merged = dict(existing)
    for key in ("schema_version", "process", "version", "display_name", "executable", "framework", "locale", "source_tool", "ui_state_hash"):
        if discovered.get(key):
            merged[key] = discovered[key]
    if isinstance(discovered.get("app"), dict):
        merged["app"] = {**(existing.get("app") if isinstance(existing.get("app"), dict) else {}), **discovered["app"]}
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

    match_tiers: dict[str, Any] = {}

    if wanted["hotkey"]:
        q = wanted["hotkey"]
        hotkeys = profile.get("hotkeys") or {}
        scored_hk: list[tuple[tuple[int, int, int, int, str], int, str, Any, int]] = []
        for idx, (k, v) in enumerate(hotkeys.items()):
            key_sk = _match_sort_key(q, k)
            if key_sk is not None:
                sk = (0, key_sk[0], key_sk[1], key_sk[2], key_sk[3])
                tier = key_sk[0]
            elif isinstance(v, dict) and v.get("description"):
                desc_sk = _match_sort_key(q, str(v["description"]))
                if desc_sk is None:
                    continue
                sk = (1, desc_sk[0], desc_sk[1], desc_sk[2], desc_sk[3])
                tier = desc_sk[0]
            else:
                continue
            scored_hk.append((sk, idx, k, v, tier))
        scored_hk.sort(key=lambda entry: (entry[0], entry[1]))
        res["matches"]["hotkey"] = {k: v for _, _, k, v, _ in scored_hk}
        match_tiers["hotkey"] = {k: MATCH_TIER_NAMES[tier] for _, _, k, _, tier in scored_hk}

    if wanted["macro"]:
        q = wanted["macro"]
        macros = profile.get("macros") or {}
        scored_macros: list[tuple[tuple[int, int, int, int, str], int, str, Any, int]] = []
        for idx, (k, v) in enumerate(macros.items()):
            key_sk = _match_sort_key(q, k)
            if key_sk is not None:
                sk = (0, key_sk[0], key_sk[1], key_sk[2], key_sk[3])
                tier = key_sk[0]
            elif isinstance(v, dict) and v.get("description"):
                desc_sk = _match_sort_key(q, str(v["description"]))
                if desc_sk is None:
                    continue
                sk = (1, desc_sk[0], desc_sk[1], desc_sk[2], desc_sk[3])
                tier = desc_sk[0]
            else:
                continue
            scored_macros.append((sk, idx, k, v, tier))
        scored_macros.sort(key=lambda entry: (entry[0], entry[1]))
        res["matches"]["macro"] = {k: v for _, _, k, v, _ in scored_macros}
        match_tiers["macro"] = {k: MATCH_TIER_NAMES[tier] for _, _, k, _, tier in scored_macros}

    if wanted["menu_item"]:
        q = wanted["menu_item"]
        scored_menus: list[tuple[tuple[int, int, int, int, str], int, dict[str, Any]]] = []
        idx = 0
        for menu in profile.get("menus") or []:
            top_texts = [str(menu.get("clean_name", "")), str(menu.get("name", ""))]
            sk = _best_item_sort_key(q, top_texts)
            if sk is not None:
                entry = {k: v for k, v in menu.items() if k != "items"} | {
                    "item_count": len(menu.get("items", [])),
                    "match_tier": MATCH_TIER_NAMES[sk[0]],
                }
                scored_menus.append((sk, idx, entry))
                idx += 1
            for sub in menu.get("items") or []:
                sub_texts = [
                    str(sub.get("clean_name", "")),
                    str(sub.get("name", "")),
                    str(sub.get("automation_id", "")),
                ]
                sub_sk = _best_item_sort_key(q, sub_texts)
                if sub_sk is not None:
                    entry = dict(sub) | {"match_tier": MATCH_TIER_NAMES[sub_sk[0]]}
                    scored_menus.append((sub_sk, idx, entry))
                    idx += 1
        scored_menus.sort(key=lambda entry: (entry[0], entry[1]))
        res["matches"]["menu_item"] = [entry for _, _, entry in scored_menus]
        match_tiers["menu_item"] = [MATCH_TIER_NAMES[sk[0]] for sk, _, _ in scored_menus]

    if wanted["control"]:
        q = wanted["control"]
        scored_ctrls: list[tuple[tuple[int, int, int, int, str], int, dict[str, Any]]] = []
        for idx, c in enumerate(profile.get("controls") or []):
            ctrl_texts = [str(c.get("name", "")), str(c.get("automation_id", "")), str(c.get("id", ""))]
            sk = _best_item_sort_key(q, ctrl_texts)
            if sk is not None:
                entry = dict(c) | {"match_tier": MATCH_TIER_NAMES[sk[0]]}
                scored_ctrls.append((sk, idx, entry))
        scored_ctrls.sort(key=lambda entry: (entry[0], entry[1]))
        res["matches"]["control"] = [entry for _, _, entry in scored_ctrls]
        match_tiers["control"] = [MATCH_TIER_NAMES[sk[0]] for sk, _, _ in scored_ctrls]

    res["match_tiers"] = match_tiers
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
