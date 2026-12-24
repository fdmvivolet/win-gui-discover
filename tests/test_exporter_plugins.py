"""Wave 3 unit tests for ecosystem exporters and plugin registry."""

from __future__ import annotations

import ast
import json
import math

import pytest

from win_gui_discover.exporter import (
    export_macro_to_powershell,
    export_macro_to_python,
    export_profile_to_mcp_tools,
    export_profile_to_openapi,
    export_profile_to_skill_md,
    generate_replay_html,
)
from win_gui_discover.plugins import AppAdapter, PluginRegistry, get_default_registry


def _sample_profile() -> dict:
    return {
        "schema_version": "1.1",
        "process": "Audacity",
        "version": "3.7.2",
        "display_name": "Audacity",
        "app": {"engine": "wxwidgets"},
        "menus": [
            {
                "name": "&File",
                "clean_name": "File",
                "items": [
                    {"name": "Export Audio...", "clean_name": "Export Audio", "shortcut": "Ctrl+Shift+E"},
                    {"name": "Save", "clean_name": "Save", "shortcut": "Ctrl+S"},
                ],
            }
        ],
        "hotkeys": {
            "export_audio": {"combo": "Ctrl+Shift+E", "description": "Export audio"},
            "undo": "Ctrl+Z",
        },
        "dialogs": {
            "Tone": {
                "fields": [{"name": "Frequency"}, {"name": "Amplitude"}],
                "actions": [{"name": "OK"}],
            }
        },
        "lessons": [
            {"symptom": "type ignored", "fix": "set_value:virtual_keys"},
        ],
        "macros": {
            "apply_effect": {
                "description": "Apply effect and export",
                "params": ["output_path", "format"],
                "param_defaults": {"format": "WAV"},
                "destructive": True,
                "steps": [
                    {"action": "focus", "process": "Audacity"},
                    {"action": "key", "combo": "Ctrl+Shift+E"},
                    {"action": "type", "text": "{{output_path}} ({format})"},
                ],
            }
        },
    }


def test_export_mcp_tools_and_openapi():
    prof = _sample_profile()
    tools = export_profile_to_mcp_tools(prof)
    names = {t["name"] for t in tools}
    assert "audacity_apply_effect" in names
    assert "audacity_export_audio" in names
    assert "audacity_undo" in names

    # No oneOf / anyOf in generated flat MCP schemas.
    for tool in tools:
        raw = json.dumps(tool["inputSchema"])
        assert '"oneOf"' not in raw
        assert '"anyOf"' not in raw

    eff = next(t for t in tools if t["name"] == "audacity_apply_effect")
    assert eff["annotations"]["destructiveHint"] is True
    assert eff["inputSchema"]["required"] == ["output_path"]
    assert eff["inputSchema"]["properties"]["format"]["default"] == "WAV"
    assert eff["inputSchema"]["properties"]["confirm"]["type"] == "boolean"

    oa = export_profile_to_openapi(prof)
    assert oa["openapi"] == "3.1.0"
    assert oa["info"]["version"] == "3.7.2"
    assert "/macros/apply_effect" in oa["paths"]
    assert "/hotkeys/undo" in oa["paths"]
    assert "MacroResult" in oa["components"]["schemas"]


def test_generate_replay_html_escapes_and_summarizes():
    entries = [
        {
            "ts": "2026-12-24T23:50:00Z",
            "tool": "win_gui_discover",
            "exec_ms": 120.5,
            "shot_bytes": 0,
            "estimated_tokens": 80,
            "is_error": False,
            "agent_id": "agent-1",
            "summary": "Found <script>alert(1)</script> menus",
        },
        {
            "ts": "2026-12-24T23:50:01Z",
            "tool": "win_gui_run_macro",
            "exec_ms": 250.0,
            "shot_bytes": 4096,
            "estimated_tokens": 140,
            "is_error": True,
            "agent_id": "agent-1",
            "summary": "element_not_found: 'Tone'",
        },
    ]
    doc = generate_replay_html(entries, title="Test <Replay>")
    assert "<!DOCTYPE html>" in doc
    assert "Test &lt;Replay&gt;" in doc
    assert "<script>alert(1)</script>" not in doc
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in doc
    assert 'class="error"' in doc
    assert "370.5" in doc
    assert "220" in doc
    assert "4096" in doc


def test_export_macro_scripts_and_escaping():
    prof = _sample_profile()
    prof["macros"]["quote_test"] = {
        "params": ["label"],
        "param_defaults": {"label": "it's a \"test\""},
        "steps": [{"action": "type", "text": "say '{{label}}'"}],
    }

    py_src = export_macro_to_python(prof, "quote_test")
    ast.parse(py_src)  # Must be syntactically valid Python.
    assert "MACRO_NAME = 'quote_test'" in py_src

    ps_src = export_macro_to_powershell(prof, "quote_test")
    assert "$MacroName = 'quote_test'" in ps_src
    assert "'it''s a \"test\"'" in ps_src  # single quotes properly doubled for PowerShell
    assert "[switch]$DryRun" in ps_src
    assert "[string]$label =" in ps_src

    with pytest.raises(KeyError):
        export_macro_to_python(prof, "nonexistent")
    with pytest.raises(KeyError):
        export_macro_to_powershell(prof, "nonexistent")


def test_export_profile_to_skill_md_respects_token_budget():
    prof = _sample_profile()
    md = export_profile_to_skill_md(prof, max_tokens=500)
    assert "Audacity (3.7.2)" in md
    assert "## Hotkeys" in md
    assert "## Macros" in md
    assert "## Lessons" in md
    assert math.ceil(len(md) / 4) <= 500

    # Strict small budget truncates cleanly under max_tokens.
    tiny = export_profile_to_skill_md(prof, max_tokens=40)
    assert math.ceil(len(tiny) / 4) <= 40


class _DummyAudacityAdapter(AppAdapter):
    name = "audacity_helper"
    process_patterns = ("audacity*",)

    def enhance_profile(self, profile: dict) -> dict:
        profile.setdefault("app", {})["command_palette"] = {"hotkey": "Ctrl+Shift+P", "method": "hotkey"}
        return profile

    def resolve_action(self, action: str, params: dict | None = None) -> dict | None:
        if action == "export_wav":
            return {"action": "key", "combo": "Ctrl+Shift+E", "params": dict(params or {})}
        return None

    def extra_macros(self) -> dict[str, dict]:
        return {
            "quick_export": {"steps": [{"action": "key", "combo": "Ctrl+Shift+E"}]},
            "apply_effect": {"steps": [{"action": "key", "combo": "Esc"}]},  # should NOT clobber existing
        }


def test_plugin_registry_lifecycle_and_apply():
    reg = PluginRegistry()
    adapter = _DummyAudacityAdapter()
    reg.register(adapter)
    assert reg.get("audacity_helper") is adapter
    assert len(reg.list_adapters()) == 1
    assert reg.match_process("Audacity.exe") == [adapter]
    assert reg.match_process("Notepad.exe") == []
    assert adapter.resolve_action("export_wav", {"sr": 48000})["combo"] == "Ctrl+Shift+E"
    assert adapter.resolve_action("unknown") is None

    prof = _sample_profile()
    updated = reg.apply_adapters_to_profile(prof)
    # Original profile untouched.
    assert "command_palette" not in prof["app"]
    assert "quick_export" not in prof["macros"]

    assert updated["app"]["command_palette"]["hotkey"] == "Ctrl+Shift+P"
    assert "quick_export" in updated["macros"]
    # Existing macro preserved (not clobbered by adapter's extra_macros).
    assert updated["macros"]["apply_effect"]["destructive"] is True

    with pytest.raises(ValueError):
        reg.register(adapter, overwrite=False)
    assert reg.unregister("audacity_helper") is True
    assert reg.unregister("audacity_helper") is False
    assert isinstance(get_default_registry(), PluginRegistry)
