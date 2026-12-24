"""Unit tests for telemetry.py, launcher.py, and CLI --metrics-log / launch integration."""

from __future__ import annotations

import json
import threading
from types import SimpleNamespace

from win_gui_discover import cli
from win_gui_discover.backend import MockGuiBackend
from win_gui_discover.launcher import (
    CREATE_BREAKAWAY_FROM_JOB,
    CREATE_NEW_PROCESS_GROUP,
    DETACHED_PROCESS,
    find_child_pids,
    graceful_close_or_kill,
    launch_detached,
)
from win_gui_discover.schema import save_profile
from win_gui_discover.telemetry import (
    DEFAULT_METRICS_LOG_ENV,
    TelemetryLogger,
    estimate_tokens,
    extract_shot_bytes,
    format_audit_timeline,
    load_audit_entries,
    resolve_metrics_log_path,
)


def test_estimate_tokens_and_extract_shot_bytes_no_double_count():
    assert estimate_tokens(None) == 0
    assert estimate_tokens("") == 0
    assert estimate_tokens("abcdefgh") == 2

    small = {"ok": True, "msg": "hi"}
    big = {"ok": True, "msg": "x" * 400}
    assert estimate_tokens(big) > estimate_tokens(small)

    fake_b64 = "A" * 4000  # ~3000 decoded bytes
    # When both shot_bytes and image.data_b64 are present, do not double-count.
    with_both = {"ok": True, "shot_bytes": 3000, "image": {"bytes": 3000, "data_b64": fake_b64}}
    assert extract_shot_bytes(with_both) == 3000
    assert estimate_tokens(with_both) > estimate_tokens({"ok": True})
    # Stripping data_b64 ensures huge base64 doesn't inflate text tokens (17 text + 85 image = 102 vs >1000 raw).
    assert estimate_tokens(with_both) < 150

    with_only_b64 = {"ok": True, "image": {"data_b64": fake_b64}}
    assert extract_shot_bytes(with_only_b64) == 3000


def test_telemetry_logger_thread_safe_and_timeline(tmp_path, monkeypatch):
    env_log = tmp_path / "env_metrics.jsonl"
    monkeypatch.setenv(DEFAULT_METRICS_LOG_ENV, str(env_log))
    assert resolve_metrics_log_path() == env_log
    explicit = tmp_path / "explicit.jsonl"
    assert resolve_metrics_log_path(explicit) == explicit

    # Disabled logger is a safe no-op.
    noop = TelemetryLogger(None)
    assert noop.enabled is False
    rec = noop.record(tool="t", exec_ms=1.5, estimated_tokens=10)
    assert rec["tool"] == "t"

    log_path = tmp_path / "nested" / "audit.jsonl"
    logger = TelemetryLogger(log_path)
    assert logger.enabled is True

    def worker(idx: int) -> None:
        logger.record(
            tool=f"tool_{idx}",
            exec_ms=idx + 0.5,
            shot_bytes=1024 if idx == 0 else 0,
            estimated_tokens=50 + idx,
            is_error=(idx == 2),
            agent_id=f"ag{idx}",
            summary=f"call {idx}",
        )

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    entries = load_audit_entries(log_path)
    assert len(entries) == 5
    # Append malformed line and confirm load_audit_entries skips it cleanly.
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write("{not-valid-json\n\n")
    assert len(load_audit_entries(log_path)) == 5

    timeline = format_audit_timeline(log_path)
    assert "ERR tool_2" in timeline
    assert "1024 B" in timeline
    assert "Total: 5 calls, 1 errors" in timeline
    assert format_audit_timeline([]) == "(no telemetry entries)"


def test_launch_detached_cascade_fallbacks():
    # 1. Primary breakaway success
    seen_flags = []

    def popen_ok(cmd, **kwargs):
        seen_flags.append(kwargs["creationflags"])
        return SimpleNamespace(pid=1234)

    res1 = launch_detached("notepad.exe", args='hello "my file.txt"', popen_fn=popen_ok)
    assert res1["ok"] is True
    assert res1["pid"] == 1234
    assert res1["method"] == "breakaway_detached"
    assert res1["args"] == ["hello", "my file.txt"]
    assert seen_flags == [CREATE_BREAKAWAY_FROM_JOB | DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP]

    # 2. Breakaway AccessDenied -> fallback without CREATE_BREAKAWAY_FROM_JOB
    seen_flags.clear()

    def popen_fallback(cmd, **kwargs):
        flags = kwargs["creationflags"]
        seen_flags.append(flags)
        if flags & CREATE_BREAKAWAY_FROM_JOB:
            exc = PermissionError(5, "Access is denied")
            exc.winerror = 5
            raise exc
        return SimpleNamespace(pid=5678)

    res2 = launch_detached("calc.exe", popen_fn=popen_fallback)
    assert res2["ok"] is True
    assert res2["pid"] == 5678
    assert res2["method"] == "detached_no_breakaway"
    assert seen_flags == [
        CREATE_BREAKAWAY_FROM_JOB | DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
        DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
    ]

    # 3. Both Popen attempts fail -> ShellExecuteW fallback
    shell_calls = []

    def popen_fail(cmd, **kwargs):
        raise OSError("job forbids detached spawn")

    def shell_ok(exe, params, cwd):
        shell_calls.append((exe, params, cwd))
        return 42

    res3 = launch_detached("app.exe", args=["--flag", "a b"], cwd="C:\\tmp", popen_fn=popen_fail, shell_execute_fn=shell_ok)
    assert res3["ok"] is True
    assert res3["pid"] is None
    assert res3["method"] == "shell_execute"
    assert shell_calls == [("app.exe", '--flag "a b"', "C:\\tmp")]

    # 4. All strategies fail
    res4 = launch_detached("bad.exe", popen_fn=popen_fail, shell_execute_fn=lambda *a: 2)
    assert res4["ok"] is False
    assert res4["launched"] is False
    assert res4["error_code"] == "launch_failed"
    assert len(res4["attempts"]) == 3

    # 5. Invalid exe
    res5 = launch_detached("")
    assert res5["ok"] is False and res5["error_code"] == "invalid_argument"


def test_launch_detached_wait_window_process():
    backend = MockGuiBackend(
        windows=[{"process": "Notepad", "pid": 42, "title": "Untitled - Notepad", "rect": [0, 0, 800, 600]}]
    )
    res_ok = launch_detached(
        "notepad.exe",
        wait_window_process="notepad.exe",
        wait_timeout_ms=500,
        backend=backend,
        popen_fn=lambda cmd, **kw: SimpleNamespace(pid=42),
    )
    assert res_ok["ok"] is True
    assert res_ok["window_found"] is True
    assert res_ok["window"]["process"] == "Notepad"

    clock = [0.0]

    def fake_mono():
        return clock[0]

    def fake_sleep(dt):
        clock[0] += max(dt, 0.2)

    res_tmo = launch_detached(
        "missing.exe",
        wait_window_process="NeverAppears",
        wait_timeout_ms=300,
        backend=backend,
        popen_fn=lambda cmd, **kw: SimpleNamespace(pid=77),
        monotonic_fn=fake_mono,
        sleep_fn=fake_sleep,
    )
    assert res_tmo["ok"] is False
    assert res_tmo["launched"] is True
    assert res_tmo["window_found"] is False
    assert res_tmo["error_code"] == "wait_timeout"

    res_nobackend = launch_detached(
        "notepad.exe",
        wait_window_process="Notepad",
        backend=None,
        popen_fn=lambda cmd, **kw: SimpleNamespace(pid=42),
    )
    assert res_nobackend["ok"] is True
    assert res_nobackend["window_found"] is None
    assert "warning" in res_nobackend


def test_find_child_pids_tree_and_cycle_safety():
    rows = [
        (100, 1, "root.exe"),
        (101, 100, "child1.exe"),
        (102, 100, "child2.exe"),
        (201, 101, "grandchild.exe"),
        (300, 301, "cycle_a.exe"),
        (301, 300, "cycle_b.exe"),
        (400, 400, "selfloop.exe"),
    ]
    assert find_child_pids(100, snapshot_rows=rows) == [101, 102, 201]
    assert find_child_pids(100, snapshot_rows=rows, recursive=False) == [101, 102]
    assert find_child_pids(300, snapshot_rows=rows) == [301]
    assert find_child_pids(400, snapshot_rows=rows) == []
    assert find_child_pids(0, snapshot_rows=rows) == []
    assert find_child_pids(True, snapshot_rows=rows) == []  # type: ignore[arg-type]


def test_graceful_close_or_kill_paths():
    # Graceful exit on first check after close signal.
    alive = {10: True}
    sent = []
    killed = []

    def send_close(pid):
        sent.append(pid)
        alive[pid] = False

    r_grace = graceful_close_or_kill(
        10,
        "notepad",
        timeout_ms=500,
        _send_close_fn=send_close,
        _is_alive_fn=lambda p: alive.get(p, False),
        _force_kill_fn=lambda p: killed.append(p) or True,
    )
    assert r_grace["ok"] is True
    assert r_grace["method"] == "graceful"
    assert r_grace["closed_gracefully"] == [10]
    assert sent == [10] and killed == []

    # Stuck process -> force kill after timeout (including child PID).
    alive2 = {20: True, 21: True}
    killed2 = []
    clock = [0.0]

    def force_kill2(pid):
        killed2.append(pid)
        alive2[pid] = False
        return True

    r_kill = graceful_close_or_kill(
        None,
        "stubborn",
        timeout_ms=200,
        include_children=True,
        _list_pids_by_name_fn=lambda name: [20],
        _find_children_fn=lambda p: [21] if p == 20 else [],
        _send_close_fn=lambda p: None,
        _is_alive_fn=lambda p: alive2.get(p, False),
        _force_kill_fn=force_kill2,
        _monotonic_fn=lambda: clock[0],
        _sleep_fn=lambda dt: clock.__setitem__(0, clock[0] + max(dt, 0.25)),
    )
    assert r_kill["ok"] is True
    assert r_kill["method"] == "force_kill"
    assert r_kill["force_killed"] == [20, 21]
    assert killed2 == [20, 21]

    # Force kill fails -> ok=False
    r_fail = graceful_close_or_kill(
        30,
        "immortal",
        timeout_ms=10,
        _send_close_fn=lambda p: None,
        _is_alive_fn=lambda p: True,
        _force_kill_fn=lambda p: False,
        _monotonic_fn=lambda: clock[0],
        _sleep_fn=lambda dt: clock.__setitem__(0, clock[0] + 0.05),
    )
    assert r_fail["ok"] is False
    assert r_fail["error_code"] == "process_kill_failed"
    assert r_fail["remaining_pids"] == [30]

    # Not found / already exited / invalid pid
    assert graceful_close_or_kill(None, "gone", _list_pids_by_name_fn=lambda _: [])["method"] == "not_found"
    assert graceful_close_or_kill(99, "done", _is_alive_fn=lambda _: False)["method"] == "already_exited"
    assert graceful_close_or_kill(0, "")["error_code"] == "invalid_argument"


def test_cli_launch_and_metrics_log(tmp_path, monkeypatch, capsys):
    metrics = tmp_path / "cli_metrics.jsonl"
    monkeypatch.setattr(
        cli,
        "launch_detached",
        lambda exe, **kw: {"ok": True, "launched": True, "exe": exe, "pid": 4242, "method": "breakaway_detached"},
    )
    rc = cli.main(["launch", "notepad.exe", "--arg", "demo.txt", "--metrics-log", str(metrics)])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["pid"] == 4242

    prof = {
        "schema_version": "1.0",
        "process": "Notepad",
        "version": "11.0",
        "macros": {"hi": {"steps": [{"action": "focus", "process": "Notepad"}]}},
    }
    pfile = save_profile(prof, profiles_dir=tmp_path)
    rc2 = cli.main(["run-macro", str(pfile), "hi", "--dry-run", "--metrics-log", str(metrics)])
    assert rc2 == 0
    entries = load_audit_entries(metrics)
    assert [e["tool"] for e in entries] == ["win_gui_launch", "win_gui_run_macro"]
