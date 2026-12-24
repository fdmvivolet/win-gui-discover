"""Unit tests for bench.py, mock_backend.py, and Wave 3 MCP/CLI wiring."""

from __future__ import annotations

import hashlib
import importlib
import json

from win_gui_discover import (
    BenchmarkRunner,
    ProfileMockBackend,
    cli,
    compute_percentile,
    mcp_server,
    verify_artifact_sha256,
)
from win_gui_discover.schema import save_profile
from win_gui_discover.telemetry import TelemetryLogger


def test_verify_artifact_sha256_and_percentiles(tmp_path):
    art = tmp_path / "out.wav"
    data = b"RIFFfakewavdata"
    art.write_bytes(data)
    expected = hashlib.sha256(data).hexdigest()

    ok = verify_artifact_sha256(art, expected.upper())
    assert ok["exists"] is True
    assert ok["size_bytes"] == len(data)
    assert ok["sha256"] == expected
    assert ok["matches"] is True

    bad = verify_artifact_sha256(art, "0" * 64)
    assert bad["matches"] is False

    miss = verify_artifact_sha256(tmp_path / "missing.wav", expected)
    assert miss["exists"] is False and miss["matches"] is False

    assert compute_percentile([], 50) == 0.0
    assert compute_percentile([42], 95) == 42.0
    assert compute_percentile([10, 20, 30, 40], 50) == 25.0
    assert round(compute_percentile([10, 20, 30, 40], 95), 2) == 38.5


def test_benchmark_runner_compare_and_markdown(tmp_path):
    art = tmp_path / "result.bin"
    art.write_bytes(b"ok-bytes")
    sha = hashlib.sha256(b"ok-bytes").hexdigest()

    runner = BenchmarkRunner()
    summary = runner.compare(
        {
            "baseline": lambda i: {
                "ok": True,
                "exec_ms": 200.0 + i * 10,
                "mcp_calls": 6,
                "shots": 4,
                "estimated_tokens": 1000,
                "artifact_path": art,
                "expected_sha256": sha,
            },
            "warm": lambda i: {
                "ok": True,
                "exec_ms": 50.0 + i * 5,
                "mcp_calls": 2,
                "shots": 1,
                "estimated_tokens": 250,
                "artifact_path": art,
                "expected_sha256": sha,
            },
        },
        runs=3,
        warmup=1,
    )
    assert summary["ok"] is True
    assert summary["comparisons"]["warm"]["speedup_p50"] > 3.0
    assert summary["comparisons"]["warm"]["token_ratio"] == 0.25
    assert summary["comparisons"]["warm"]["call_delta"] == -4.0

    md = runner.format_markdown()
    assert "| baseline |" in md
    assert "| warm |" in md
    assert "(ok)" in md


def test_profile_mock_backend_simulates_gui_loop():
    profile = {
        "schema_version": "1.0",
        "process": "Notepad",
        "version": "11.0",
        "windows": [{"process": "Notepad", "title": "Doc - Notepad", "hwnd": 500, "rect": [0, 0, 1000, 700]}],
        "menus": [
            {
                "name": "&File",
                "clean_name": "File",
                "items": [{"name": "Save As...", "clean_name": "Save As", "shortcut": "Ctrl+Shift+S"}],
            }
        ],
        "controls": [{"id": "Editor", "automation_id": "Editor", "name": "Text Editor", "role": "Edit"}],
    }
    mock = ProfileMockBackend(profile)
    assert mock.call("win_gui_ping")["ok"] is True
    assert mock.call("win_gui_status")["windows"][0]["hwnd"] == 500

    # Initially submenu item is hidden until File menu opens.
    assert mock.call("win_gui_click_uia", {"query": "Save As"})["error_code"] == "element_not_found"
    assert mock.call("win_gui_click_uia", {"query": "File", "expect_process": "Notepad"})["ok"] is True
    assert any(el["name"] == "Save As" for el in mock.call("win_gui_uia")["elements"])
    assert mock.call("win_gui_click_uia", {"query": "Save As"})["ok"] is True
    assert mock.open_menu is None

    # Wrong target fails closed.
    assert mock.call("win_gui_click_uia", {"query": "File", "expect_process": "OtherApp"})["error_code"] == "wrong_target"

    # Focus, key, type, wait_for, shot, clipboard, batch all work deterministically.
    assert mock.call("win_gui_focus", {"process": "Notepad"})["ok"] is True
    h1 = mock.call("win_gui_shot")["frame_hash"]
    assert mock.call("win_gui_type", {"text": "hello", "paste": True})["typed_len"] == 5
    h2 = mock.call("win_gui_shot")["frame_hash"]
    assert h1 != h2
    assert mock.call("win_gui_key", {"combo": "Alt+F"})["ok"] is True
    assert mock.open_menu == "File"
    assert mock.call("win_gui_key", {"combo": "Esc"})["ok"] is True
    assert mock.open_menu is None
    assert mock.call("win_gui_wait_for", {"active_window": "Doc", "element": "Text Editor"})["ok"] is True
    assert mock.call("win_gui_wait_for", {"active_window": "Missing"})["error_code"] == "wait_timeout"
    assert mock.call("win_gui_clipboard", {"mode": "set", "text": "abc"})["ok"] is True
    assert mock.call("win_gui_clipboard", {"mode": "get"})["text"] == "abc"

    b_ok = mock.call(
        "win_gui_batch",
        {"steps": [{"action": "focus", "process": "Notepad"}, {"action": "sleep", "ms": 5}, {"action": "type", "text": "ok"}]},
    )
    assert b_ok["ok"] is True and b_ok["steps_done"] == 3

    b_fail = mock.call(
        "win_gui_batch",
        {"steps": [{"action": "focus", "process": "Notepad"}, {"action": "click_uia", "query": "NoSuchButton"}]},
    )
    assert b_fail["ok"] is False and b_fail["failed_step_index"] == 1


def test_wave3_mcp_export_and_cleanup_tools_and_cli(tmp_path, monkeypatch, capsys):
    expected_tools = {
        "win_gui_export_skill",
        "win_gui_export_macro",
        "win_gui_export_mcp_tools",
        "win_gui_cleanup_screenshots",
    }
    tool_map = {t["name"]: t for t in mcp_server.TOOLS}
    assert expected_tools <= set(tool_map.keys())
    for name in expected_tools:
        raw_schema = json.dumps(tool_map[name]["inputSchema"])
        assert '"oneOf"' not in raw_schema and '"anyOf"' not in raw_schema

    prof = {
        "schema_version": "1.0",
        "process": "Notepad",
        "version": "11.0",
        "macros": {"open": {"steps": [{"action": "key", "combo": "Ctrl+O"}]}},
    }
    pfile = save_profile(prof, profiles_dir=tmp_path)
    server = mcp_server.DiscoverMcpServer(backend=ProfileMockBackend(prof), profiles_dir=tmp_path)

    # Path traversal blocked on export tools.
    for tname, extra in (
        ("win_gui_export_skill", {}),
        ("win_gui_export_macro", {"macro": "open"}),
        ("win_gui_export_mcp_tools", {}),
    ):
        r_bad = server.call_tool(tname, {"profile_name": "../bad.json", **extra})
        assert r_bad["isError"] is True and r_bad["structuredContent"]["error_code"] == "invalid_path"

    # Graceful lazy execution via monkeypatch (independent of sibling finish order).
    def fake_lazy(mod_name, attr_name):
        if mod_name == "exporter" and attr_name == "export_profile_to_skill_md":
            return lambda d, max_tokens=500: f"# {d['process']}"
        if mod_name == "exporter" and attr_name == "export_macro_to_python":
            return lambda d, m: f"# py {m}"
        if mod_name == "exporter" and attr_name == "export_macro_to_powershell":
            return lambda d, m: f"# ps {m}"
        if mod_name == "exporter" and attr_name == "export_profile_to_mcp_tools":
            return lambda d: [{"name": f"{d['process'].lower()}_open"}]
        if mod_name == "vision" and attr_name == "cleanup_temp_screenshots":
            return lambda directory, max_age_sec=3600, max_total_bytes=50000000: {"deleted": 2}
        return None

    monkeypatch.setattr(mcp_server, "_lazy_import_attr", fake_lazy)
    assert server.call_tool("win_gui_export_skill", {"profile": "notepad_11.0.json"})["structuredContent"]["markdown"] == "# Notepad"
    assert server.call_tool("win_gui_export_macro", {"profile_name": "notepad_11.0.json", "macro_name": "open", "language": "powershell"})["structuredContent"]["script"] == "# ps open"
    assert server.call_tool("win_gui_export_macro", {"profile": "notepad_11.0.json", "macro": "open", "language": "ruby"})["structuredContent"]["error_code"] == "invalid_argument"
    assert server.call_tool("win_gui_export_mcp_tools", {"profile": "notepad_11.0.json"})["structuredContent"]["tools"][0]["name"] == "notepad_open"
    assert server.call_tool("win_gui_cleanup_screenshots", {"directory": str(tmp_path)})["structuredContent"]["deleted"] == 2

    # CLI subcommands: export-skill, export-macro, replay-report.
    log_path = tmp_path / "m.jsonl"
    TelemetryLogger(log_path).record(tool="win_gui_ping", exec_ms=12.0, estimated_tokens=10)
    orig_import = importlib.import_module

    class _FakeExp:
        @staticmethod
        def export_profile_to_skill_md(d, max_tokens=500):
            return f"# SKILL {d['process']}"

        @staticmethod
        def export_macro_to_python(d, m):
            return f"print('{m}')"

        @staticmethod
        def generate_replay_html(entries, title="GUI Replay Report"):
            return f"<html><title>{title}</title><body>{len(entries)}</body></html>"

    monkeypatch.setattr(cli.importlib, "import_module", lambda name, package=None: _FakeExp if name == ".exporter" else orig_import(name, package=package))

    skill_out = tmp_path / "SKILL.md"
    assert cli.main(["export-skill", str(pfile), "--output", str(skill_out)]) == 0
    assert skill_out.read_text(encoding="utf-8") == "# SKILL Notepad"

    macro_out = tmp_path / "open.py"
    assert cli.main(["export-macro", str(pfile), "open", "--lang", "python", "--output", str(macro_out)]) == 0
    assert macro_out.read_text(encoding="utf-8") == "print('open')"

    rep_out = tmp_path / "replay.html"
    assert cli.main(["replay-report", str(log_path), "--title", "MyReport", "--output", str(rep_out)]) == 0
    assert "MyReport" in rep_out.read_text(encoding="utf-8")
    capsys.readouterr()
