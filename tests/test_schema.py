"""Unit tests for profile JSON schema validation and persistence."""

from __future__ import annotations

import pytest

from win_gui_discover.schema import (
    find_best_profile,
    list_profiles,
    load_profile,
    merge_profiles,
    profile_diff,
    profile_filename,
    query_profile,
    rank_candidates,
    rank_match,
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


def test_rank_match_and_rank_candidates_priority():
    assert rank_match("Tone", "Tone...") == 1
    assert rank_match("Tone", "&Tone…") == 1
    assert rank_match("Tone", "Tone Generator") == 2
    assert rank_match("Tone", "DTMF Tone") == 3
    assert rank_match("Tone", "DTMF Tones...") == 3
    assert rank_match("Tone", "Keystone") == 4
    assert rank_match("Tone", "Export") is None
    assert rank_match("", "Tone") is None

    assert rank_match("Open", "Open...\tCtrl+O") == 1
    assert rank_match("Tone", "Tone...") < rank_match("Tone", "DTMF Tones...")

    candidates = [
        "Keystone",
        "DTMF Tones...",
        "Tone Generator",
        "DTMF Tone",
        "Unrelated",
        "Tone...",
    ]
    assert rank_candidates("Tone", candidates) == [
        "Tone...",
        "Tone Generator",
        "DTMF Tone",
        "DTMF Tones...",
        "Keystone",
    ]


def test_query_profile_exact_match_priority():
    prof = {
        "schema_version": "1.1",
        "process": "Audacity",
        "version": "3.7.2",
        "menus": [
            {
                "name": "&Generate",
                "clean_name": "Generate",
                "items": [
                    {"name": "DTMF Tones...", "clean_name": "DTMF Tones"},
                    {"name": "Tone Generator...", "clean_name": "Tone Generator"},
                    {"name": "Tone...", "clean_name": "Tone"},
                ],
            }
        ],
        "controls": [
            {"name": "Keystone", "role": "Button"},
            {"name": "DTMF Tones", "role": "Button"},
            {"name": "Tone", "role": "Button"},
        ],
        "hotkeys": {
            "apply_tone_preset": {"combo": "Ctrl+1", "description": "tone"},
            "tone_generator": "Ctrl+2",
            "tone": "Ctrl+3",
        },
        "macros": {
            "insert_dtmf_tone": {"description": "Insert tone", "steps": [{"action": "key", "combo": "Esc"}]},
            "tone_gen": {"steps": [{"action": "key", "combo": "Esc"}]},
            "tone": {"steps": [{"action": "key", "combo": "Esc"}]},
        },
    }
    res = query_profile(prof, menu_item="Tone", control="Tone", hotkey="Tone", macro="Tone")
    assert res["found"] is True

    menu_names = [m["name"] for m in res["matches"]["menu_item"]]
    assert menu_names == ["Tone...", "Tone Generator...", "DTMF Tones..."]
    assert [m["match_tier"] for m in res["matches"]["menu_item"]] == ["exact", "prefix", "word_boundary"]

    ctrl_names = [c["name"] for c in res["matches"]["control"]]
    assert ctrl_names == ["Tone", "DTMF Tones", "Keystone"]
    assert res["match_tiers"]["control"] == ["exact", "word_boundary", "substring"]

    assert list(res["matches"]["hotkey"].keys()) == ["tone", "tone_generator", "apply_tone_preset"]
    assert res["match_tiers"]["hotkey"]["tone"] == "exact"

    assert list(res["matches"]["macro"].keys()) == ["tone", "tone_gen", "insert_dtmf_tone"]
    assert res["match_tiers"]["macro"]["tone"] == "exact"

    # Original profile entries were not mutated with match_tier.
    assert "match_tier" not in prof["menus"][0]["items"][2]
    assert "match_tier" not in prof["controls"][2]


def test_find_best_profile_exact_prefix_latest_and_none(tmp_path):
    assert find_best_profile(tmp_path, "Audacity", "3.7.2") is None

    for ver in ("2.4.2", "3.7.x", "3.7.5", "3.8.0"):
        save_profile(
            {"schema_version": "1.1", "process": "Audacity", "version": ver},
            profiles_dir=tmp_path,
        )

    # Exact match
    save_profile({"schema_version": "1.1", "process": "Audacity", "version": "3.7.2"}, profiles_dir=tmp_path)
    exact = find_best_profile(tmp_path, "audacity.exe", "3.7.2")
    assert exact is not None
    assert exact["version"] == "3.7.2"
    assert exact["fuzzy_version"] is False
    assert exact["match_reason"] == "exact"

    # Remove exact -> closest semver/prefix match (3.7.x beats 3.7.5 and 3.8.0)
    (tmp_path / "audacity_3.7.2.json").unlink()
    pref = find_best_profile(tmp_path, "Audacity", "3.7.2")
    assert pref is not None
    assert pref["version"] == "3.7.x"
    assert pref["fuzzy_version"] is True
    assert pref["match_reason"] == "prefix"

    # Unrelated major version -> fallback to latest known profile
    latest = find_best_profile(tmp_path, "Audacity", "9.0.0")
    assert latest is not None
    assert latest["version"] == "3.8.0"
    assert latest["fuzzy_version"] is True
    assert latest["match_reason"] == "latest"

    # Omitted version -> latest known profile with fuzzy_version=True
    no_ver = find_best_profile(tmp_path, "Audacity")
    assert no_ver is not None
    assert no_ver["version"] == "3.8.0"
    assert no_ver["fuzzy_version"] is True

    # Unknown app -> None
    assert find_best_profile(tmp_path, "NoSuchApp", "1.0") is None


def test_schema_v1_1_extensions_and_fallback_validator():
    prof = _sample_profile()
    prof["schema_version"] = "1.1"
    prof["app"] = {
        "engine": "wxwidgets",
        "command_palette": {"hotkey": "Ctrl+Shift+P", "method": "hotkey"},
        "dismiss_modals": ["Welcome", {"title": "Tip of the Day", "action": "Esc"}],
        "help_paths": ["https://manual.audacityteam.org/"],
    }
    prof["ui_state_hash"] = "0123456789abcdef"
    prof["menus"][0]["items"][0]["requires_confirm"] = True
    prof["menus"][0]["items"][0]["enum_values"] = ["WAV", "FLAC", "MP3"]
    prof["menus"][0]["items"][0]["tab_index"] = 0
    prof["controls"][0]["requires_confirm"] = False
    prof["controls"][0]["enum_values"] = ["Mono", "Stereo"]
    prof["controls"][0]["tab_index"] = 2
    prof["dialogs"] = {"export_audio": {"title": "Export Audio", "confirm": "Enter"}}
    prof["lessons"] = [{"error_code": "value_not_changed", "fix": "use Ctrl+A + paste", "confidence": 0.9, "hits": 3}]
    prof["macro_stats"] = {"open_model": {"success_rate": 0.95, "avg_exec_ms": 420.5, "runs": 20}}

    assert validate_profile(prof) == []
    assert validate_profile(prof, use_jsonschema=False) == []

    # Verify v1.1 invalid field types fail both jsonschema and fallback validators.
    bad = dict(prof)
    bad["app"] = {"engine": 123, "unexpected": True}
    assert validate_profile(bad)
    assert validate_profile(bad, use_jsonschema=False)

    bad_stat = dict(prof)
    bad_stat["macro_stats"] = {"open_model": {"success_rate": 1.5, "runs": -1}}
    assert validate_profile(bad_stat)
    assert validate_profile(bad_stat, use_jsonschema=False)

    # Top-level unknown fields remain rejected on v1.1 too.
    bad_root = dict(prof)
    bad_root["unknown_root_field"] = True
    assert validate_profile(bad_root)
    assert validate_profile(bad_root, use_jsonschema=False)

    # set_value macro step extension requested by macro-engine.
    prof["macros"]["set_freq"] = {
        "steps": [
            {
                "action": "set_value",
                "automation_id": "FrequencyEdit",
                "value": "440",
                "readback": True,
                "set_value_methods": ["value_pattern", "select_all_paste", "virtual_keys"],
            }
        ]
    }
    assert validate_profile(prof) == []
    assert validate_profile(prof, use_jsonschema=False) == []

    bad_sv = dict(prof)
    bad_sv["macros"] = {
        "bad_set": {
            "steps": [
                {
                    "action": "set_value",
                    "value": "440",
                    "set_value_methods": ["magic_paste"],
                }
            ]
        }
    }
    assert validate_profile(bad_sv)
    assert validate_profile(bad_sv, use_jsonschema=False)


def test_profile_diff_menus_hotkeys_controls_macros():
    old_prof = _sample_profile()
    new_prof = _sample_profile()
    new_prof["version"] = "8.9.11"
    new_prof["menus"][0]["items"].append({"name": "Export...", "clean_name": "Export"})
    new_prof["menus"][0]["items"][0]["shortcut"] = "Ctrl+Shift+O"
    new_prof["hotkeys"]["open_model"] = "Ctrl+Shift+O"
    new_prof["hotkeys"]["export"] = "Ctrl+E"
    del new_prof["hotkeys"]["build"]
    new_prof["controls"].append({"id": "run_btn", "name": "Run", "role": "Button"})
    new_prof["macros"]["close_all"] = {"steps": [{"action": "key", "combo": "Alt+F4"}]}

    diff = profile_diff(old_prof, new_prof)
    assert diff["ok"] is True
    assert diff["has_changes"] is True
    assert diff["old_version"] == "8.9.10"
    assert diff["new_version"] == "8.9.11"

    assert diff["counts"]["menus"] == {"added": 1, "removed": 0, "changed": 1}
    assert diff["counts"]["hotkeys"] == {"added": 1, "removed": 1, "changed": 1}
    assert diff["counts"]["controls"] == {"added": 1, "removed": 0, "changed": 0}
    assert diff["counts"]["macros"] == {"added": 1, "removed": 0, "changed": 0}
    assert "menus +1/-0/~1" in diff["summary"]
    assert "hotkeys +1/-1/~1" in diff["summary"]

    same = profile_diff(old_prof, old_prof)
    assert same["has_changes"] is False
    assert same["summary"] == "No changes."
