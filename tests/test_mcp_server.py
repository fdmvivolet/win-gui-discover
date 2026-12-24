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


def test_mcp_telemetry_metrics_log_and_estimated_tokens(tmp_path):
    from win_gui_discover.telemetry import format_audit_timeline, load_audit_entries

    metrics_path = tmp_path / "logs" / "metrics.jsonl"
    server = DiscoverMcpServer(backend=MockGuiBackend(), profiles_dir=tmp_path, metrics_log=metrics_path)

    r_ok = server.call_tool("win_gui_profile_list", {"agent_id": "agent-a"})
    assert r_ok["isError"] is False
    assert isinstance(r_ok["structuredContent"]["estimated_tokens"], int)
    assert r_ok["structuredContent"]["estimated_tokens"] > 0

    r_err = server.call_tool("win_gui_profile_get", {"profile": "does_not_exist.json", "agent_id": "agent-b"})
    assert r_err["isError"] is True
    assert isinstance(r_err["structuredContent"]["estimated_tokens"], int)

    entries = load_audit_entries(metrics_path)
    assert len(entries) == 2
    required_keys = {"ts", "tool", "exec_ms", "shot_bytes", "estimated_tokens", "is_error", "agent_id", "summary"}
    for entry in entries:
        assert required_keys <= set(entry.keys())
    assert entries[0]["tool"] == "win_gui_profile_list"
    assert entries[0]["is_error"] is False
    assert entries[0]["agent_id"] == "agent-a"
    assert entries[1]["tool"] == "win_gui_profile_get"
    assert entries[1]["is_error"] is True
    assert entries[1]["agent_id"] == "agent-b"

    timeline = format_audit_timeline(metrics_path)
    assert "win_gui_profile_list" in timeline
    assert "ERR win_gui_profile_get" in timeline


def test_mcp_forgiving_arg_aliases_preserve_security(tmp_path):
    backend = MockGuiBackend(
        windows=[{"process": "Notepad", "pid": 7, "title": "Untitled - Notepad", "rect": [0, 0, 800, 600]}],
        base_elements=[{"index": 1, "role": "MenuItem", "name": "File", "rect": [10, 30, 40, 20]}],
    )
    server = DiscoverMcpServer(backend=backend, profiles_dir=tmp_path)

    # app -> process in win_gui_discover
    disc = server.call_tool(
        "win_gui_discover",
        {"app": "Notepad", "mode": "passive", "uia_enrich": False, "version": "11.0", "save": True},
    )
    assert disc["isError"] is False
    assert "app->process" in disc["structuredContent"]["normalized_args"]

    # profile_name, macro_name, steps[*].keys -> combo in record_macro
    rec = server.call_tool(
        "win_gui_profile_record_macro",
        {
            "profile_name": "notepad_11.0.json",
            "macro_name": "open_it",
            "steps": [{"action": "focus", "app": "Notepad"}, {"action": "key", "keys": "Ctrl+O"}],
        },
    )
    assert rec["isError"] is False, rec
    assert "profile_name->profile" in rec["structuredContent"]["normalized_args"]
    assert "macro_name->macro" in rec["structuredContent"]["normalized_args"]
    assert "steps[0].app->process" in rec["structuredContent"]["normalized_args"]
    assert "steps[1].keys->combo" in rec["structuredContent"]["normalized_args"]

    # profile_name + query -> menu_item in profile_query
    prof = disc["structuredContent"]["profile"]
    prof["menus"] = [{"name": "File", "clean_name": "File", "items": [{"name": "Save", "clean_name": "Save"}]}]
    prof["macros"]["danger"] = {"destructive": True, "steps": [{"action": "key", "combo": "Alt+F4"}]}
    save_profile(prof, profiles_dir=tmp_path)

    q = server.call_tool("win_gui_profile_query", {"profile_name": "notepad_11.0.json", "query": "save"})
    assert q["isError"] is False
    assert q["structuredContent"]["found"] is True
    assert "query->menu_item" in q["structuredContent"]["normalized_args"]

    # Security NOT weakened: confirm="false" still fails closed and path traversal still blocked.
    r_false = server.call_tool(
        "win_gui_run_macro",
        {"profile_name": "notepad_11.0.json", "macro_name": "danger", "parameters": {}, "confirm": "false"},
    )
    assert r_false["isError"] is True
    assert r_false["structuredContent"]["error_code"] == "confirmation_required"

    r_trav = server.call_tool(
        "win_gui_profile_get",
        {"profile_name": "../outside.json"},
    )
    assert r_trav["isError"] is True
    assert r_trav["structuredContent"]["error_code"] == "invalid_path"


def test_mcp_launch_tool_and_schema(tmp_path, monkeypatch):
    from win_gui_discover import mcp_server

    launch_tool = next(t for t in mcp_server.TOOLS if t["name"] == "win_gui_launch")
    raw_schema = json.dumps(launch_tool["inputSchema"])
    assert '"oneOf"' not in raw_schema and '"anyOf"' not in raw_schema

    captured = {}

    def fake_launch(**kwargs):
        captured.update(kwargs)
        return {"ok": True, "launched": True, "exe": kwargs["exe"], "pid": 999, "method": "breakaway_detached"}

    monkeypatch.setattr(mcp_server, "launch_detached", fake_launch)
    server = DiscoverMcpServer(backend=MockGuiBackend(), profiles_dir=tmp_path)

    res = server.call_tool(
        "win_gui_launch",
        {"executable": "notepad.exe", "args": ["foo.txt"], "cwd": str(tmp_path), "wait_window_process": "Notepad", "wait_timeout_ms": 2500},
    )
    assert res["isError"] is False
    assert res["structuredContent"]["pid"] == 999
    assert captured["exe"] == "notepad.exe"
    assert captured["args"] == ["foo.txt"]
    assert captured["cwd"] == str(tmp_path)
    assert captured["wait_window_process"] == "Notepad"
    assert captured["wait_timeout_ms"] == 2500
    assert captured["backend"] is not None


def test_mcp_profile_diff_safe_coupling(tmp_path, monkeypatch):
    from win_gui_discover import schema as schema_mod

    p1 = {"schema_version": "1.0", "process": "Notepad", "version": "1.0"}
    p2 = {"schema_version": "1.0", "process": "Notepad", "version": "2.0"}
    save_profile(p1, profiles_dir=tmp_path)
    save_profile(p2, profiles_dir=tmp_path)
    server = DiscoverMcpServer(backend=MockGuiBackend(), profiles_dir=tmp_path)

    # Without profile_diff: fail cleanly, no crash.
    monkeypatch.delattr(schema_mod, "profile_diff", raising=False)
    r_missing = server.call_tool("win_gui_profile_diff", {"old_profile": "notepad_1.0.json", "new_profile": "notepad_2.0.json"})
    assert r_missing["isError"] is True
    assert r_missing["structuredContent"]["error_code"] == "not_available"

    # With profile_diff: runs cleanly and still enforces path confinement.
    monkeypatch.setattr(
        schema_mod,
        "profile_diff",
        lambda old_d, new_d: {"summary": f"{old_d['version']}->{new_d['version']}", "added": {}},
        raising=False,
    )
    r_ok = server.call_tool("win_gui_profile_diff", {"old": "notepad_1.0.json", "new": "notepad_2.0.json"})
    assert r_ok["isError"] is False
    assert r_ok["structuredContent"]["summary"] == "1.0->2.0"

    r_bad = server.call_tool("win_gui_profile_diff", {"old_profile": "../bad.json", "new_profile": "notepad_2.0.json"})
    assert r_bad["isError"] is True
    assert r_bad["structuredContent"]["error_code"] == "invalid_path"


def test_mcp_progress_streaming_notifications(tmp_path):
    events = []
    server = DiscoverMcpServer(
        backend=MockGuiBackend(),
        profiles_dir=tmp_path,
        progress_callback=events.append,
    )
    resp = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 99,
            "method": "tools/call",
            "params": {
                "name": "win_gui_profile_list",
                "arguments": {},
                "_meta": {"progressToken": "tok-1"},
            },
        }
    )
    assert resp is not None and resp["result"]["isError"] is False
    assert len(events) == 2
    assert events[0]["method"] == "notifications/progress"
    assert events[0]["params"]["progressToken"] == "tok-1"
    assert events[0]["params"]["progress"] == 0.0
    assert events[1]["params"]["progress"] == 1.0

    # No token -> no notifications emitted.
    events.clear()
    server.handle_request({"jsonrpc": "2.0", "id": 100, "method": "tools/call", "params": {"name": "win_gui_profile_list", "arguments": {}}})
    assert events == []


def test_mcp_predictive_profile_prefetch_on_launch(tmp_path, monkeypatch):
    import time
    from win_gui_discover import mcp_server

    prof = {"schema_version": "1.0", "process": "Notepad", "version": "11.0"}
    pfile = save_profile(prof, profiles_dir=tmp_path)

    monkeypatch.setattr(
        mcp_server,
        "launch_detached",
        lambda **kw: {"ok": True, "launched": True, "exe": kw["exe"], "pid": 321, "method": "breakaway_detached"},
    )
    server = DiscoverMcpServer(backend=MockGuiBackend(), profiles_dir=tmp_path)
    res = server.call_tool("win_gui_launch", {"exe": "C:\\Windows\\notepad.exe"})
    assert res["isError"] is False

    # Wait briefly for daemon prefetch thread.
    deadline = time.monotonic() + 2.0
    key = str(pfile.resolve())
    while time.monotonic() < deadline and key not in server._prefetched_profiles:
        time.sleep(0.02)
    assert key in server._prefetched_profiles
    assert server._prefetched_by_app.get("notepad") == key

    # Recording a macro invalidates cached profile cleanly.
    rec = server.call_tool(
        "win_gui_profile_record_macro",
        {"profile": "notepad_11.0.json", "macro": "m1", "steps": [{"action": "key", "combo": "Esc"}]},
    )
    assert rec["isError"] is False
    assert key not in server._prefetched_profiles


def test_mcp_wave2_lazy_tools_and_flat_schemas(tmp_path, monkeypatch):
    from win_gui_discover import mcp_server

    expected = {
        "win_gui_help_search",
        "win_gui_route_command",
        "win_gui_uia_diff",
        "win_gui_app_state",
        "win_gui_record_lesson",
        "win_gui_dialog_form",
    }
    tool_map = {t["name"]: t for t in mcp_server.TOOLS}
    assert expected <= set(tool_map.keys())
    for tname in expected:
        raw_schema = json.dumps(tool_map[tname]["inputSchema"])
        assert '"oneOf"' not in raw_schema and '"anyOf"' not in raw_schema

    prof = {"schema_version": "1.0", "process": "Notepad", "version": "11.0"}
    save_profile(prof, profiles_dir=tmp_path)
    server = DiscoverMcpServer(backend=MockGuiBackend(), profiles_dir=tmp_path)

    # Path traversal blocked on profile-taking Wave 2 tools.
    monkeypatch.setattr(mcp_server, "_lazy_import_attr", lambda mod, attr: (lambda *a, **kw: {"ok": True}))
    for tname, extra in (
        ("win_gui_route_command", {"query": "save"}),
        ("win_gui_record_lesson", {"symptom": "s", "fix": "f"}),
        ("win_gui_dialog_form", {"dialog_title": "Save As", "uia_elements": []}),
    ):
        r_bad = server.call_tool(tname, {"profile_name": "../evil.json", **extra})
        assert r_bad["isError"] is True, (tname, r_bad)
        assert r_bad["structuredContent"]["error_code"] == "invalid_path", (tname, r_bad)

    # Missing module degrades gracefully with not_available.
    monkeypatch.setattr(mcp_server, "_lazy_import_attr", lambda mod, attr: None)
    r_na = server.call_tool("win_gui_help_search", {"paths": [str(tmp_path)], "query": "export"})
    assert r_na["isError"] is True
    assert r_na["structuredContent"]["error_code"] == "not_available"


def test_cli_profile_diff_and_help_search_lazy(tmp_path, monkeypatch, capsys):
    import importlib
    from win_gui_discover import cli

    p1 = save_profile({"schema_version": "1.0", "process": "Notepad", "version": "1.0"}, profiles_dir=tmp_path)
    p2 = save_profile({"schema_version": "1.0", "process": "Notepad", "version": "2.0"}, profiles_dir=tmp_path)
    rc_diff = cli.main(["profile-diff", str(p1), str(p2)])
    assert rc_diff == 0
    out_diff = json.loads(capsys.readouterr().out)
    assert out_diff["ok"] is True

    # Simulate missing help_search module -> clean rc=2 JSON error.
    orig_import = importlib.import_module

    def fake_import(name, package=None):
        if name == ".help_search":
            raise ImportError("missing help_search")
        return orig_import(name, package=package)

    monkeypatch.setattr(cli.importlib, "import_module", fake_import)
    rc_hs = cli.main(["help-search", "export", "--path", str(tmp_path)])
    assert rc_hs == 2
    out_hs = json.loads(capsys.readouterr().out)
    assert out_hs["error_code"] == "not_available"
