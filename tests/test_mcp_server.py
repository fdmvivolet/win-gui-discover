"""Unit tests for the thin stdio MCP server wrapper."""

from __future__ import annotations

import json

from win_gui_discover.backend import MockGuiBackend
from win_gui_discover.mcp_server import DiscoverMcpServer
from win_gui_discover.schema import save_profile


def test_mcp_initialize_list_and_notification(tmp_path):
    server = DiscoverMcpServer(backend=MockGuiBackend(), profiles_dir=tmp_path)
    init = server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
    assert init is not None
    assert init["result"]["protocolVersion"] == "2025-03-26"
    assert init["result"]["serverInfo"]["name"] == "win-gui-discover"

    assert server.handle_request({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert server.handle_request({"jsonrpc": "2.0", "id": 2, "method": "ping"})["result"] == {}

    listed = server.handle_request({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
    tool_names = {t["name"] for t in listed["result"]["tools"]}
    assert {"win_gui_discover", "win_gui_run_macro", "win_gui_profile_list", "win_gui_profile_get", "win_gui_profile_validate"} <= tool_names

    bad_method = server.handle_request({"jsonrpc": "2.0", "id": 4, "method": "nope"})
    assert bad_method["error"]["code"] == -32601


def test_mcp_discover_save_get_validate_and_dry_run_macro(tmp_path):
    backend = MockGuiBackend(
        windows=[{"process": "Notepad", "pid": 42, "title": "Untitled - Notepad", "rect": [0, 0, 800, 600]}],
        base_elements=[{"index": 1, "role": "MenuItem", "name": "File", "rect": [10, 30, 40, 20]}],
    )
    server = DiscoverMcpServer(backend=backend, profiles_dir=tmp_path)

    disc = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {
                "name": "win_gui_discover",
                "arguments": {"process": "Notepad", "mode": "passive", "uia_enrich": False, "version": "11.0", "save": True},
            },
        }
    )
    payload = disc["result"]["structuredContent"]
    assert payload["ok"] is True
    assert payload["saved_path"].endswith("notepad_11.0.json")
    assert json.loads(disc["result"]["content"][0]["text"])["ok"] is True

    # Attach a macro and test win_gui_run_macro dry_run via MCP.
    prof = payload["profile"]
    prof["macros"]["open_dialog"] = {
        "params": [],
        "steps": [
            {"action": "focus", "process": "Notepad"},
            {"action": "key", "combo": "Ctrl+O", "expect_window": "Open"},
        ],
    }
    save_profile(prof, profiles_dir=tmp_path)

    plist = server.call_tool("win_gui_profile_list")
    assert len(plist["structuredContent"]["profiles"]) == 1

    pget = server.call_tool("win_gui_profile_get", {"profile": "notepad_11.0.json"})
    assert pget["structuredContent"]["ok"] is True

    pval = server.call_tool("win_gui_profile_validate", {"profile_path": "notepad_11.0.json"})
    assert pval["structuredContent"]["ok"] is True

    dry = server.call_tool("win_gui_run_macro", {"profile": "notepad_11.0.json", "macro": "open_dialog", "dry_run": True})
    assert dry["structuredContent"]["ok"] is True
    assert dry["structuredContent"]["dry_run"] is True
    assert len(dry["structuredContent"]["payload"]["steps"]) == 3

    miss = server.call_tool("win_gui_profile_get", {"profile": "missing.json"})
    assert miss["isError"] is True
    assert miss["structuredContent"]["error_code"] == "profile_not_found"

    unk = server.call_tool("nonexistent_tool")
    assert unk["isError"] is True
    assert unk["structuredContent"]["error_code"] == "unknown_tool"


def test_mcp_profile_query_and_no_oneof_anyof(tmp_path):
    from win_gui_discover.mcp_server import TOOLS

    # Upstream MCP tool-schema rule: avoid oneOf/anyOf in inputSchema.
    for tool in TOOLS:
        raw_schema = json.dumps(tool["inputSchema"])
        assert '"oneOf"' not in raw_schema
        assert '"anyOf"' not in raw_schema

    prof = {
        "schema_version": "1.0",
        "process": "Notepad",
        "version": "11.0",
        "menus": [
            {
                "name": "File",
                "clean_name": "File",
                "items": [
                    {"name": "Save as", "clean_name": "Save as", "accelerator_key": "Ctrl+Shift+S", "shortcut": "Ctrl+Shift+S"}
                ],
            }
        ],
        "hotkeys": {
            "save_as": {"combo": "Ctrl+Shift+S", "description": "Save file as"},
            "open": "Ctrl+O",
        },
        "controls": [
            {"id": "SettingsButton", "automation_id": "SettingsButton", "name": "Settings", "role": "Button"}
        ],
        "macros": {
            "open_file": {"description": "Open dialog", "steps": [{"action": "focus", "process": "Notepad"}]}
        },
    }
    save_profile(prof, profiles_dir=tmp_path)
    server = DiscoverMcpServer(backend=MockGuiBackend(), profiles_dir=tmp_path)

    q_hk = server.call_tool("win_gui_profile_query", {"profile": "notepad_11.0.json", "hotkey": "save_as"})
    assert q_hk["isError"] is False
    assert q_hk["structuredContent"]["found"] is True
    assert q_hk["structuredContent"]["matches"]["hotkey"]["save_as"]["combo"] == "Ctrl+Shift+S"

    q_menu = server.call_tool("win_gui_profile_query", {"profile": "notepad_11.0.json", "menu_item": "save"})
    assert q_menu["structuredContent"]["matches"]["menu_item"][0]["shortcut"] == "Ctrl+Shift+S"

    q_ctrl = server.call_tool("win_gui_profile_query", {"profile": "notepad_11.0.json", "control": "settings"})
    assert q_ctrl["structuredContent"]["matches"]["control"][0]["automation_id"] == "SettingsButton"

    q_macro = server.call_tool("win_gui_profile_query", {"profile": "notepad_11.0.json", "macro": "open"})
    assert "open_file" in q_macro["structuredContent"]["matches"]["macro"]

    q_summary = server.call_tool("win_gui_profile_query", {"profile": "notepad_11.0.json"})
    assert q_summary["structuredContent"]["summary"]["hotkey_keys"] == ["open", "save_as"]

    q_miss = server.call_tool("win_gui_profile_query", {"profile": "missing.json", "hotkey": "save_as"})
    assert q_miss["isError"] is True
    assert q_miss["structuredContent"]["error_code"] == "profile_not_found"


def test_mcp_discover_compact_mode_omits_full_profile(tmp_path):
    backend = MockGuiBackend(
        windows=[{"process": "Notepad", "pid": 42, "title": "Untitled - Notepad", "rect": [0, 0, 800, 600]}],
        base_elements=[{"index": 1, "role": "MenuItem", "name": "File", "rect": [10, 30, 40, 20]}],
    )
    server = DiscoverMcpServer(backend=backend, profiles_dir=tmp_path)
    res = server.call_tool(
        "win_gui_discover",
        {"process": "Notepad", "mode": "passive", "uia_enrich": False, "version": "11.0", "save": True, "compact": True},
    )
    assert res["isError"] is False
    sc = res["structuredContent"]
    assert sc["ok"] is True
    assert "profile" not in sc
    assert sc["saved_path"].endswith("notepad_11.0.json")
    assert sc["profile_summary"]["process"] == "Notepad"
    assert sc["profile_summary"]["counts"]["menus"] == 1
    assert sc["profile_summary"]["menus"] == ["File"]


def test_mcp_path_traversal_blocked_across_tools(tmp_path):
    outside = tmp_path.parent / "outside_secret.json"
    outside.write_text('{"schema_version":"1.0","process":"Secret","version":"1.0"}', encoding="utf-8")
    pdir = tmp_path / "profiles"
    pdir.mkdir()
    backend = MockGuiBackend(windows=[{"process": "Notepad", "title": "Untitled - Notepad", "rect": [0, 0, 800, 600]}])
    server = DiscoverMcpServer(backend=backend, profiles_dir=pdir)

    for bad_ref in ("../outside_secret.json", r"C:\Windows\win.ini", str(outside), "sub/../../outside_secret.json", ""):
        for tool, arg_key in (
            ("win_gui_profile_get", "profile"),
            ("win_gui_profile_query", "profile"),
            ("win_gui_profile_validate", "profile_path"),
            ("win_gui_run_macro", "profile"),
        ):
            payload = {arg_key: bad_ref}
            if tool == "win_gui_run_macro":
                payload["macro"] = "open"
                payload["dry_run"] = True
            res = server.call_tool(tool, payload)
            assert res["isError"] is True, (tool, bad_ref, res)
            expected_codes = ("invalid_path", "invalid_argument") if (tool == "win_gui_profile_validate" and bad_ref == "") else ("invalid_path",)
            assert res["structuredContent"]["error_code"] in expected_codes, (tool, bad_ref, res)

    bad_out = server.call_tool(
        "win_gui_discover",
        {"process": "Notepad", "mode": "passive", "uia_enrich": False, "save": True, "output_path": "../pwn.json"},
    )
    assert bad_out["isError"] is True
    assert bad_out["structuredContent"]["error_code"] == "invalid_path"
    assert not (tmp_path / "pwn.json").exists()

    bad_abs_out = server.call_tool(
        "win_gui_discover",
        {"process": "Notepad", "mode": "passive", "uia_enrich": False, "save": True, "output_path": r"C:\Windows\Temp\pwn.json"},
    )
    assert bad_abs_out["isError"] is True
    assert bad_abs_out["structuredContent"]["error_code"] == "invalid_path"


def test_mcp_strict_bool_blocks_confirm_false_string(tmp_path):
    prof = {
        "schema_version": "1.0",
        "process": "Notepad",
        "version": "11.0",
        "macros": {
            "nuke": {
                "destructive": True,
                "steps": [{"action": "key", "combo": "Alt+F4"}],
            }
        },
    }
    save_profile(prof, profiles_dir=tmp_path)
    backend = MockGuiBackend(windows=[{"process": "Notepad", "title": "Notepad", "rect": [0, 0, 800, 600]}])
    server = DiscoverMcpServer(backend=backend, profiles_dir=tmp_path)

    # String "false" MUST parse as False and NOT bypass destructive confirmation!
    r_false = server.call_tool("win_gui_run_macro", {"profile": "notepad_11.0.json", "macro": "nuke", "confirm": "false"})
    assert r_false["isError"] is True
    assert r_false["structuredContent"]["error_code"] == "confirmation_required"
    assert all(name != "win_gui_batch" for name, _ in backend.calls)

    # Invalid string or int for bool arg fails closed with invalid_argument.
    r_bad = server.call_tool("win_gui_run_macro", {"profile": "notepad_11.0.json", "macro": "nuke", "confirm": "maybe"})
    assert r_bad["isError"] is True
    assert r_bad["structuredContent"]["error_code"] == "invalid_argument"

    r_int = server.call_tool("win_gui_run_macro", {"profile": "notepad_11.0.json", "macro": "nuke", "dry_run": 1})
    assert r_int["isError"] is True
    assert r_int["structuredContent"]["error_code"] == "invalid_argument"

    # String "true" with dry_run="true" parses cleanly as True.
    r_true = server.call_tool(
        "win_gui_run_macro",
        {"profile": "notepad_11.0.json", "macro": "nuke", "confirm": "true", "dry_run": "true"},
    )
    assert r_true["isError"] is False
    assert r_true["structuredContent"]["ok"] is True
    assert r_true["structuredContent"]["dry_run"] is True


def test_mcp_profile_record_macro_and_auto_fallback_wiring(tmp_path):
    from win_gui_discover.mcp_server import TOOLS

    rec_tool = next(t for t in TOOLS if t["name"] == "win_gui_profile_record_macro")
    raw_schema = json.dumps(rec_tool["inputSchema"])
    assert '"oneOf"' not in raw_schema and '"anyOf"' not in raw_schema

    prof = {"schema_version": "1.0", "process": "Notepad", "version": "11.0"}
    save_profile(prof, profiles_dir=tmp_path)
    backend = MockGuiBackend(windows=[{"process": "Notepad", "title": "Notepad", "rect": [0, 0, 800, 600]}])
    server = DiscoverMcpServer(backend=backend, profiles_dir=tmp_path)

    # Path traversal blocked.
    bad_path = server.call_tool(
        "win_gui_profile_record_macro",
        {"profile": "../escape.json", "macro": "m1", "steps": [{"action": "key", "combo": "Esc"}]},
    )
    assert bad_path["isError"] is True
    assert bad_path["structuredContent"]["error_code"] == "invalid_path"

    # Record valid macro cleanly.
    ok_rec = server.call_tool(
        "win_gui_profile_record_macro",
        {
            "profile": "notepad_11.0.json",
            "macro": "safe_open",
            "description": "Open with hotkey fallback",
            "steps": [
                {"action": "focus", "process": "Notepad"},
                {"action": "key", "anchor": "hotkey", "combo": "Ctrl+O"},
            ],
            "post_condition": "active_window:Notepad",
        },
    )
    assert ok_rec["isError"] is False
    assert ok_rec["structuredContent"]["ok"] is True
    assert ok_rec["structuredContent"]["step_count"] == 2
    assert ok_rec["structuredContent"]["saved_path"].endswith("notepad_11.0.json")

    # Overwrite="false" must fail closed.
    no_ov = server.call_tool(
        "win_gui_profile_record_macro",
        {"profile": "notepad_11.0.json", "macro": "safe_open", "steps": [{"action": "key", "combo": "Esc"}], "overwrite": "false"},
    )
    assert no_ov["isError"] is True
    assert no_ov["structuredContent"]["error_code"] == "macro_already_exists"

    # Invalid bool rejected strictly.
    bad_bool = server.call_tool(
        "win_gui_profile_record_macro",
        {"profile": "notepad_11.0.json", "macro": "safe_open", "steps": [{"action": "key", "combo": "Esc"}], "overwrite": "maybe"},
    )
    assert bad_bool["isError"] is True
    assert bad_bool["structuredContent"]["error_code"] == "invalid_argument"

    # Overwrite="true" succeeds and persists.
    yes_ov = server.call_tool(
        "win_gui_profile_record_macro",
        {"profile": "notepad_11.0.json", "macro": "safe_open", "steps": [{"action": "key", "combo": "Esc"}], "overwrite": "true"},
    )
    assert yes_ov["isError"] is False

    # Schema-invalid step rejected without corrupting saved profile.
    bad_step = server.call_tool(
        "win_gui_profile_record_macro",
        {"profile": "notepad_11.0.json", "macro": "bad_m", "steps": [{"action": "magic"}]},
    )
    assert bad_step["isError"] is True
    assert bad_step["structuredContent"]["error_code"] == "invalid_argument"

    # Query and run recorded macro via MCP (including auto_fallback strict bool parsing).
    q = server.call_tool("win_gui_profile_query", {"profile": "notepad_11.0.json", "macro": "safe_open"})
    assert q["structuredContent"]["found"] is True

    r_bad_fb = server.call_tool(
        "win_gui_run_macro",
        {"profile": "notepad_11.0.json", "macro": "safe_open", "dry_run": True, "auto_fallback": "maybe"},
    )
    assert r_bad_fb["isError"] is True and r_bad_fb["structuredContent"]["error_code"] == "invalid_argument"

    r_ok_fb = server.call_tool(
        "win_gui_run_macro",
        {"profile": "notepad_11.0.json", "macro": "safe_open", "dry_run": True, "auto_fallback": "true"},
    )
    assert r_ok_fb["isError"] is False and r_ok_fb["structuredContent"]["ok"] is True
