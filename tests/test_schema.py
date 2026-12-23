"""Unit tests for profile JSON schema validation and persistence."""

from __future__ import annotations

import pytest

from win_gui_discover.schema import (
    list_profiles,
    load_profile,
    merge_profiles,
    profile_filename,
    record_macro,
    save_profile,
    validate_profile,
)


def _sample_profile() -> dict:
    return {
        "schema_version": "1.0",
        "process": "AnyLogic",
        "version": "8.9.10",
        "display_name": "AnyLogic PLE",
        "framework": "Eclipse/SWT",
        "anchor_fallback_order": ["api_cli", "hotkey", "uia", "relative_coords", "vision"],
        "windows": [
            {
                "id": "main",
                "title": "AnyLogic Personal Learning Edition 8.9.10",
                "rect": [0, 0, 1920, 1020],
                "source": "win_gui_status",
                "confidence": 1.0,
            }
        ],
        "menus": [
            {
                "name": "&File",
                "clean_name": "File",
                "access_key": "Alt+F",
                "role": "MenuItem",
                "items": [
                    {
                        "name": "Open...\tCtrl+O",
                        "clean_name": "Open",
                        "shortcut": "Ctrl+O",
                        "accelerator_key": "Ctrl+O",
                        "source": "uia_direct",
                        "confidence": 0.95,
                    }
                ],
                "source": "menu_walk",
                "confidence": 0.9,
            }
        ],
        "hotkeys": {
            "open_model": "Ctrl+O",
            "build": {
                "combo": "F7",
                "description": "Build model",
                "source": "manual",
                "confidence": 1.0,
            },
        },
        "controls": [
            {
                "id": "editor",
                "name": "Text Editor",
                "role": "Document",
                "rect": [100, 100, 800, 600],
                "relative_rect": [0.05, 0.1, 0.42, 0.59],
                "source": "win_gui_uia",
                "confidence": 0.85,
            }
        ],
        "macros": {
            "open_model": {
                "params": ["path"],
                "steps": [
                    {"action": "focus", "process": "AnyLogic"},
                    {"action": "key", "combo": "Ctrl+O", "expect_window": "Open model"},
                    {"action": "type", "text": "{path}", "press_enter": True, "verify": "window_title_contains:{basename}"},
                ],
            }
        },
    }


def test_valid_full_and_minimal_profile():
    assert validate_profile(_sample_profile()) == []
    assert validate_profile({"schema_version": "1.0", "process": "Notepad", "version": "11.0"}) == []


def test_invalid_schema_version_and_missing_required():
    errs = validate_profile({"schema_version": "2.0", "process": "Notepad"})
    assert any("version" in e for e in errs)
    assert any("schema_version" in e or "1.0" in e for e in errs)


def test_invalid_anchor_fallback_order_and_additional_props():
    p = _sample_profile()
    p["anchor_fallback_order"] = ["hotkey", "hotkey"]
    errs = validate_profile(p)
    assert errs

    p2 = _sample_profile()
    p2["anchor_fallback_order"] = ["magic_ai"]
    assert validate_profile(p2)

    p3 = _sample_profile()
    p3["unknown_root_field"] = 123
    assert validate_profile(p3)


def test_fallback_validator_without_jsonschema():
    assert validate_profile(_sample_profile(), use_jsonschema=False) == []
    bad = {"schema_version": "9.9", "process": "", "extra": True}
    errs = validate_profile(bad, use_jsonschema=False)
    assert len(errs) >= 3


def test_profile_filename_sanitization():
    assert profile_filename("Notepad.exe", "11.2410.21.0") == "notepad_11.2410.21.0.json"
    assert profile_filename("My App!", "1.0 beta/2") == "my_app_1.0_beta_2.json"


def test_save_load_list_and_merge(tmp_path):
    prof = _sample_profile()
    saved = save_profile(prof, profiles_dir=tmp_path)
    assert saved.name == "anylogic_8.9.10.json"
    loaded = load_profile(saved)
    assert loaded["process"] == "AnyLogic"

    listed = list_profiles(tmp_path)
    assert len(listed) == 1
    assert listed[0]["valid"] is True
    assert listed[0]["counts"]["macros"] == 1

    # Re-discovery should preserve manual hotkeys and existing macros.
    discovered = {
        "schema_version": "1.0",
        "process": "AnyLogic",
        "version": "8.9.10",
        "hotkeys": {
            "build": {"combo": "Ctrl+B", "source": "menu_label", "confidence": 0.8},
            "run": {"combo": "F5", "source": "uia_direct", "confidence": 0.95},
        },
        "controls": [{"role": "Button", "name": "Run"}],
        "macros": {},
    }
    merged = merge_profiles(loaded, discovered)
    assert merged["hotkeys"]["build"]["combo"] == "F7"  # manual preserved
    assert merged["hotkeys"]["run"]["combo"] == "F5"  # new added
    assert "open_model" in merged["macros"]  # existing macro preserved
    assert len(merged["controls"]) == 1

    with pytest.raises(ValueError):
        save_profile({"schema_version": "1.0"}, profiles_dir=tmp_path)


def test_schema_accepts_layout_sensitive_and_spa_hints():
    prof = _sample_profile()
    prof["hotkeys"]["go_to_file"] = {
        "combo": "t",
        "layout_sensitive": True,
        "source": "manual",
        "confidence": 1.0,
    }
    prof["macros"]["spa_nav"] = {
        "steps": [
            {"action": "key", "combo": "t", "layout_sensitive": True},
            {"action": "key", "combo": "Alt+Left", "expect_window": "Apartman36/win-ssh-gui", "exclude_title": "Pull requests", "title_regex": "^Apartman36/"},
        ]
    }
    assert validate_profile(prof) == []


def test_record_macro_validates_and_guards_overwrite():
    base = _sample_profile()
    new_macro = {
        "description": "Focus and press Esc",
        "steps": [
            {"action": "focus", "process": "AnyLogic"},
            {"action": "key", "combo": "Esc"},
        ],
    }
    updated = record_macro(base, "dismiss_dialog", new_macro)
    assert "dismiss_dialog" in updated["macros"]
    assert "dismiss_dialog" not in base["macros"]  # original dict untouched
    assert updated.get("updated_at")
    assert validate_profile(updated) == []

    # Existing macro cannot be overwritten unless overwrite=True.
    with pytest.raises(ValueError, match="macro_already_exists"):
        record_macro(updated, "dismiss_dialog", new_macro, overwrite=False)

    replaced = record_macro(
        updated,
        "dismiss_dialog",
        {"description": "Replaced", "steps": [{"action": "key", "combo": "Esc"}]},
        overwrite=True,
    )
    assert replaced["macros"]["dismiss_dialog"]["description"] == "Replaced"

    # Rejects empty name, empty steps, and schema-invalid action.
    with pytest.raises(ValueError):
        record_macro(base, "   ", new_macro)
    with pytest.raises(ValueError):
        record_macro(base, "empty", {"steps": []})
    with pytest.raises(ValueError):
        record_macro(base, "bad", {"steps": [{"action": "teleport"}]})
