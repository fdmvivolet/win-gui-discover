"""Unit tests for ConcurrencyCoordinator, CoordinatedBackend, and per-agent clipboard slots."""

from __future__ import annotations

import threading
import time

import pytest

from win_gui_discover.backend import CoordinatedBackend, MockGuiBackend
from win_gui_discover.concurrency import (
    ConcurrencyCoordinator,
    LockTimeoutError,
    classify_operation,
)
from win_gui_discover.discover import win_gui_discover
from win_gui_discover.macro import win_gui_run_macro
from win_gui_discover.mcp_server import DiscoverMcpServer


def test_classify_operation_parallel_vs_exclusive():
    for tool in (
        "win_gui_status",
        "win_gui_ping",
        "win_gui_uia",
        "win_gui_wait_for",
        "win_gui_shot",
        "win_gui_profile_list",
        "win_gui_profile_get",
        "win_gui_profile_query",
        "win_gui_profile_validate",
        "win_gui_concurrency_status",
    ):
        assert classify_operation(tool) == "parallel_safe"
    assert classify_operation("win_gui_discover", {"mode": "passive"}) == "parallel_safe"
    assert classify_operation("win_gui_discover", {"mode": "menus"}) == "exclusive"
    assert classify_operation("win_gui_run_macro", {"dry_run": True}) == "parallel_safe"
    assert classify_operation("win_gui_run_macro", {"dry_run": False}) == "exclusive"
    for tool in ("win_gui_focus", "win_gui_click", "win_gui_key", "win_gui_type", "win_gui_clipboard", "win_gui_drag", "win_gui_scroll", "win_gui_batch"):
        assert classify_operation(tool) == "exclusive"
    assert classify_operation("unknown_custom_tool") == "exclusive"


def test_parallel_readers_run_concurrently():
    coord = ConcurrencyCoordinator()
    barrier = threading.Barrier(4, timeout=3.0)
    errors: list[BaseException] = []
    active = 0
    max_active = 0
    guard = threading.Lock()

    def worker(idx: int) -> None:
        nonlocal active, max_active
        try:
            with coord.parallel_safe(agent_id=f"reader-{idx}", label="win_gui_shot"):
                with guard:
                    active += 1
                    max_active = max(max_active, active)
                # Barrier succeeds ONLY if all 4 readers hold parallel_safe simultaneously!
                barrier.wait()
                time.sleep(0.02)
                with guard:
                    active -= 1
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert not errors
    assert max_active == 4
    metrics = coord.metrics()
    assert metrics["max_concurrent_readers"] == 4
    assert metrics["parallel_calls"] == 4
    assert metrics["active_readers"] == 0


def test_exclusive_batches_never_interleave():
    coord = ConcurrencyCoordinator()
    events: list[str] = []
    ev_lock = threading.Lock()
    active_writers = 0
    max_writers = 0

    class SlowBatchBackend(MockGuiBackend):
        def call(self, tool_name, arguments=None):
            nonlocal active_writers, max_writers
            if tool_name == "win_gui_batch":
                aid = (arguments or {}).get("agent_id", "?")
                with ev_lock:
                    active_writers += 1
                    max_writers = max(max_writers, active_writers)
                    events.append(f"start:{aid}")
                time.sleep(0.04)
                with ev_lock:
                    events.append(f"end:{aid}")
                    active_writers -= 1
            return super().call(tool_name, arguments)

    raw = SlowBatchBackend(windows=[{"process": "Notepad", "title": "Notepad", "rect": [0, 0, 800, 600]}])
    backend = CoordinatedBackend(raw, coord)
    prof = {
        "schema_version": "1.0",
        "process": "Notepad",
        "version": "1.0",
        "macros": {
            "ping_step": {"steps": [{"action": "focus", "process": "Notepad"}, {"action": "key", "combo": "Esc"}]},
        },
    }

    errors: list[BaseException] = []

    def run_agent(aid: str) -> None:
        try:
            res = win_gui_run_macro(backend, prof, "ping_step", agent_id=aid)
            assert res["ok"] is True
        except BaseException as exc:
            errors.append(exc)

    # Also test raw direct CoordinatedBackend batch calls so start/end carry agent_id.
    events.clear()
    threads = [
        threading.Thread(
            target=lambda a=aid: backend.call("win_gui_batch", {"steps": [{"action": "sleep", "ms": 0}], "agent_id": a})
        )
        for aid in ("agent-A", "agent-B", "agent-C")
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert not errors
    assert max_writers == 1
    assert len(events) == 6
    # Strictly paired: start:X must immediately be followed by end:X.
    for i in range(0, 6, 2):
        assert events[i].startswith("start:")
        assert events[i + 1] == "end:" + events[i].split(":", 1)[1]

    # Run macro wrapper re-entrancy check (must not deadlock!).
    t_macro_a = threading.Thread(target=run_agent, args=("macro-A",))
    t_macro_b = threading.Thread(target=run_agent, args=("macro-B",))
    t_macro_a.start()
    t_macro_b.start()
    t_macro_a.join(timeout=5.0)
    t_macro_b.join(timeout=5.0)
    assert not errors
    assert coord.metrics()["max_concurrent_writers"] == 1


def test_per_agent_clipboard_slot_isolated_and_restored():
    coord = ConcurrencyCoordinator()
    raw = MockGuiBackend(
        windows=[{"process": "Notepad", "title": "Untitled - Notepad", "rect": [0, 0, 800, 600]}],
        clipboard_text="USER_ORIGINAL_CLIPBOARD",
    )
    pasted_log: list[tuple[str, str]] = []
    orig_call = raw.call

    def intercept(tool_name, arguments=None):
        resp = orig_call(tool_name, arguments)
        if tool_name == "win_gui_key" and (arguments or {}).get("combo") == "Ctrl+V":
            time.sleep(0.03)
            pasted_log.append(("paste", raw.clipboard_text))
        return resp

    raw.call = intercept  # type: ignore[method-assign]
    backend = CoordinatedBackend(raw, coord)

    results: list[dict] = []
    res_lock = threading.Lock()

    def paste_worker(aid: str, payload: str) -> None:
        r = coord.paste_via_slot(backend, agent_id=aid, text=payload, expect_process="Notepad", paste_delay_ms=50, use_native_paste=False)
        with res_lock:
            results.append(r)

    t1 = threading.Thread(target=paste_worker, args=("agent-1", "TEXT_FROM_AGENT_1"))
    t2 = threading.Thread(target=paste_worker, args=("agent-2", "TEXT_FROM_AGENT_2"))
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert all(r["ok"] and r["clipboard_restored"] for r in results)
    assert sorted(v for _, v in pasted_log) == ["TEXT_FROM_AGENT_1", "TEXT_FROM_AGENT_2"]
    assert raw.clipboard_text == "USER_ORIGINAL_CLIPBOARD"
    assert coord.metrics()["clipboard_ops"] == 2
    assert coord.metrics()["clipboard_restores"] == 2


def test_clipboard_restored_even_on_exception_and_respects_private_clipboard():
    coord = ConcurrencyCoordinator()
    raw = MockGuiBackend(
        windows=[{"process": "Notepad", "title": "Notepad"}],
        clipboard_text="KEEP_ME",
    )
    orig_call = raw.call

    def boom_on_paste(tool_name, arguments=None):
        if tool_name == "win_gui_key" and (arguments or {}).get("combo") == "Ctrl+V":
            raise RuntimeError("SendInput exploded")
        return orig_call(tool_name, arguments)

    raw.call = boom_on_paste  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="SendInput exploded"):
        coord.paste_via_slot(raw, agent_id="a1", text="TEMP_TEXT", use_native_paste=False)
    assert raw.clipboard_text == "KEEP_ME"
    assert coord.metrics()["clipboard_restores"] == 1
    assert coord.metrics()["writer_active"] is False

    # Private clipboard must NOT be clobbered by default in text-only fallback mode.
    priv = MockGuiBackend(windows=[{"process": "Notepad", "title": "Notepad"}], clipboard_private=True)
    res_priv = coord.paste_via_slot(priv, agent_id="a1", text="TEMP", use_native_paste=False)
    assert res_priv["ok"] is False and res_priv["error_code"] == "clipboard_private"
    assert all(args.get("mode") != "set" for name, args in priv.calls if name == "win_gui_clipboard")


def test_clipboard_restore_failure_reported_and_wrong_target_skips_clipboard():
    coord = ConcurrencyCoordinator()
    raw = MockGuiBackend(
        windows=[{"process": "WindowsTerminal", "title": "pwsh"}],
        clipboard_text="KEEP_ME",
    )
    res_wrong = coord.paste_via_slot(raw, agent_id="a1", text="SECRET", expect_process="Notepad")
    assert res_wrong["ok"] is False and res_wrong["error_code"] == "wrong_target"
    assert raw.clipboard_text == "KEEP_ME"
    assert all(name != "win_gui_clipboard" for name, _ in raw.calls)

    # Restore failure sets clipboard_restored=False accurately.
    raw2 = MockGuiBackend(windows=[{"process": "Notepad", "title": "Notepad"}], clipboard_text="ORIG")
    orig_call = raw2.call
    set_count = 0

    def fail_second_set(tool_name, arguments=None):
        nonlocal set_count
        if tool_name == "win_gui_clipboard" and (arguments or {}).get("mode") == "set":
            set_count += 1
            if set_count == 2:
                return {"ok": False, "error_code": "locked", "error": "Desktop locked during restore"}
        return orig_call(tool_name, arguments)

    raw2.call = fail_second_set  # type: ignore[method-assign]
    res_rf = coord.paste_via_slot(raw2, agent_id="a1", text="NEW", use_native_paste=False)
    assert res_rf["ok"] is True
    assert res_rf["clipboard_restored"] is False
    assert "Desktop locked" in res_rf["restore_error"]
    assert coord.metrics()["clipboard_restore_failures"] == 1


def test_lock_timeout_and_upgrade_guard():
    coord = ConcurrencyCoordinator(default_timeout_s=0.1)
    held = threading.Event()
    release = threading.Event()

    def holder() -> None:
        with coord.exclusive(agent_id="holder"):
            held.set()
            release.wait(timeout=2.0)

    t = threading.Thread(target=holder)
    t.start()
    held.wait(timeout=1.0)
    with pytest.raises(LockTimeoutError):
        with coord.exclusive(agent_id="contender", timeout_s=0.05):
            pass
    release.set()
    t.join(timeout=2.0)

    with pytest.raises(RuntimeError, match="upgrade"):
        with coord.parallel_safe():
            with coord.exclusive():
                pass


def test_discover_and_mcp_use_coordinator(tmp_path):
    raw = MockGuiBackend(
        windows=[{"process": "Notepad", "title": "Untitled - Notepad", "rect": [0, 0, 800, 600]}],
        base_elements=[{"index": 1, "role": "MenuItem", "name": "File", "rect": [10, 30, 40, 20]}],
        menu_items={"File": [{"index": 2, "role": "MenuItem", "name": "Open\tCtrl+O"}]},
        clipboard_text="USER_CLIP",
    )
    server = DiscoverMcpServer(backend=raw, profiles_dir=tmp_path)
    disc = win_gui_discover(raw, process="Notepad", mode="menus", uia_enrich=False, coordinator=server._coordinator, agent_id="d1")
    assert disc["ok"] is True

    paste = server.call_tool("win_gui_paste_slot", {"agent_id": "mcp-1", "text": "hello", "expect_process": "Notepad"})
    assert paste["structuredContent"]["ok"] is True
    assert paste["structuredContent"]["clipboard_restored"] is True
    assert raw.clipboard_text == "USER_CLIP"

    st = server.call_tool("win_gui_concurrency_status")
    assert st["structuredContent"]["ok"] is True
    m = st["structuredContent"]["metrics"]
    assert m["exclusive_calls"] >= 2
    assert m["clipboard_ops"] == 1
    assert m["clipboard_restores"] == 1


def test_paste_via_slot_native_paste_preserves_formats_and_guards_target():
    coord = ConcurrencyCoordinator()
    raw = MockGuiBackend(windows=[{"process": "Notepad", "title": "Notepad"}], clipboard_text="IMAGE_PLACEHOLDER")
    res = coord.paste_via_slot(
        raw,
        agent_id="native-1",
        text="hello native",
        expect_process="Notepad",
        press_enter=True,
    )
    assert res["ok"] is True
    assert res["paste_mode"] == "native"
    assert res["clipboard_restored"] is True
    # Must delegate to win_gui_type(paste=True), never touching win_gui_clipboard directly.
    assert all(name != "win_gui_clipboard" for name, _ in raw.calls)
    type_calls = [args for name, args in raw.calls if name == "win_gui_type"]
    assert len(type_calls) == 1
    assert type_calls[0]["paste"] is True
    assert type_calls[0]["text"] == "hello native"
    assert type_calls[0]["press_enter"] is True

    wrong = MockGuiBackend(windows=[{"process": "WindowsTerminal", "title": "pwsh"}])
    r_wrong = coord.paste_via_slot(wrong, agent_id="native-1", text="nope", expect_process="Notepad", use_native_paste=True)
    assert r_wrong["ok"] is False and r_wrong["error_code"] == "wrong_target"
    assert all(name != "win_gui_type" for name, _ in wrong.calls)


def test_stdio_mcp_backend_multiplexes_out_of_order_responses():
    import sys
    from win_gui_discover.backend import StdioMcpBackend

    # Fake MCP stdio server that intentionally holds request id=2 until id=3 arrives,
    # then replies to id=3 BEFORE id=2. A single-lock client would deadlock until timeout!
    fake_server = r"""
import json, sys
held = None
for line in sys.stdin:
    msg = json.loads(line)
    m = msg.get("method")
    rid = msg.get("id")
    if rid is None:
        continue
    if m == "initialize":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": "2025-03-26", "capabilities": {}}}) + "\n")
        sys.stdout.flush()
    elif m == "tools/call":
        tag = msg["params"]["arguments"].get("tag")
        if tag == "first":
            held = (rid, tag)
        else:
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"structuredContent": {"ok": True, "tag": tag}}}) + "\n")
            sys.stdout.flush()
            if held is not None:
                h_id, h_tag = held
                sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": h_id, "result": {"structuredContent": {"ok": True, "tag": h_tag}}}) + "\n")
                sys.stdout.flush()
                held = None
"""
    backend = StdioMcpBackend([sys.executable, "-u", "-c", fake_server], timeout_s=5.0)
    results: dict[str, dict] = {}
    errors: list[BaseException] = []

    def run_call(key: str) -> None:
        try:
            results[key] = backend.call("win_gui_status", {"tag": key})
        except BaseException as exc:
            errors.append(exc)

    try:
        # Warm initialize first so both worker threads enter tools/call concurrently.
        backend._ensure_started()
        t1 = threading.Thread(target=run_call, args=("first",))
        t2 = threading.Thread(target=run_call, args=("second",))
        t1.start()
        time.sleep(0.05)
        t2.start()
        t1.join(timeout=4.0)
        t2.join(timeout=4.0)
    finally:
        backend.close()

    assert not errors
    assert results["first"] == {"ok": True, "tag": "first"}
    assert results["second"] == {"ok": True, "tag": "second"}


def test_paste_via_slot_fails_closed_on_any_clipboard_get_error():
    coord = ConcurrencyCoordinator()
    raw = MockGuiBackend(
        windows=[{"process": "Notepad", "title": "Notepad"}],
        clipboard_text="USER_DATA",
        fail_on={"win_gui_clipboard": {"ok": False, "error_code": "target_hung", "error": "Clipboard locked by another app"}},
    )
    res = coord.paste_via_slot(raw, agent_id="a1", text="NEW_DATA", use_native_paste=False)
    assert res["ok"] is False
    assert res["error_code"] == "target_hung"
    assert raw.clipboard_text == "USER_DATA"
    assert all(args.get("mode") != "set" for name, args in raw.calls if name == "win_gui_clipboard")


def test_stdio_mcp_backend_terminates_process_on_init_error():
    import sys
    from win_gui_discover.backend import StdioMcpBackend

    bad_init = r"""
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    if msg.get("id") is not None:
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32000, "message": "init boom"}}) + "\n")
        sys.stdout.flush()
"""
    backend = StdioMcpBackend([sys.executable, "-u", "-c", bad_init], timeout_s=3.0)
    with pytest.raises(RuntimeError, match="initialize failed"):
        backend.call("win_gui_ping", {})
    assert backend._proc is None


def test_target_bound_clipboard_slots_expect_title_and_expect_hwnd():
    coord = ConcurrencyCoordinator()
    win_a = {"process": "WindowsTerminal", "title": "AGENT_A", "hwnd": 1001}
    win_b = {"process": "WindowsTerminal", "title": "AGENT_B", "hwnd": 2002}
    raw = MockGuiBackend(windows=[win_a, win_b], active_window=win_b, clipboard_text="USER_CLIP")

    # Bound to AGENT_A (same process WindowsTerminal as active AGENT_B) -> MUST block without touching clipboard!
    coord.set_clipboard_slot("a1", "SECRET_FOR_A", target_process="WindowsTerminal", target_title="AGENT_A")
    assert coord.get_clipboard_slot("a1") == "SECRET_FOR_A"
    r_wrong_title = coord.paste_via_slot(raw, agent_id="a1")
    assert r_wrong_title["ok"] is False
    assert r_wrong_title["error_code"] == "wrong_target"
    assert r_wrong_title["clipboard_restored"] is True
    assert raw.clipboard_text == "USER_CLIP"
    assert all(name != "win_gui_clipboard" and name != "win_gui_key" for name, _ in raw.calls)

    # Also test native paste path is blocked BEFORE win_gui_type on title mismatch.
    r_native_block = coord.paste_via_slot(raw, agent_id="a1", use_native_paste=True)
    assert r_native_block["ok"] is False and r_native_block["error_code"] == "wrong_target"
    assert all(name != "win_gui_type" for name, _ in raw.calls)

    # expect_hwnd mismatch fails closed even when process and title match.
    raw.active_window = dict(win_a)
    r_wrong_hwnd = coord.paste_via_slot(raw, agent_id="a1", expect_hwnd=9999)
    assert r_wrong_hwnd["ok"] is False and r_wrong_hwnd["error_code"] == "wrong_target"
    assert raw.clipboard_text == "USER_CLIP"

    # Exact matching process + title + hwnd succeeds and restores clipboard (text-only fallback).
    r_ok = coord.paste_via_slot(raw, agent_id="a1", expect_hwnd=1001, expect_title="AGENT_A", use_native_paste=False)
    assert r_ok["ok"] is True
    assert r_ok["clipboard_restored"] is True
    assert raw.clipboard_text == "USER_CLIP"

    # Missing active_hwnd in status fails closed when expect_hwnd is requested.
    win_no_hwnd = {"process": "WindowsTerminal", "title": "AGENT_A"}
    raw_no_hwnd = MockGuiBackend(windows=[win_no_hwnd], active_window=win_no_hwnd, clipboard_text="KEEP")
    r_missing_hwnd = coord.paste_via_slot(raw_no_hwnd, agent_id="a2", text="DATA", expect_hwnd=1001)
    assert r_missing_hwnd["ok"] is False and r_missing_hwnd["error_code"] == "wrong_target"
    assert raw_no_hwnd.clipboard_text == "KEEP"

    # clear_clipboard_slot clears metadata too.
    coord.clear_clipboard_slot("a1")
    assert coord.get_clipboard_slot("a1") is None
    assert coord.get_clipboard_slot_meta("a1") == {}


def test_mcp_paste_slot_accepts_expect_title_and_hwnd(tmp_path):
    from win_gui_discover.mcp_server import TOOLS

    paste_tool = next(t for t in TOOLS if t["name"] == "win_gui_paste_slot")
    assert "expect_title" in paste_tool["inputSchema"]["properties"]
    assert "expect_hwnd" in paste_tool["inputSchema"]["properties"]
    assert '"oneOf"' not in str(paste_tool["inputSchema"])
    assert '"anyOf"' not in str(paste_tool["inputSchema"])

    raw = MockGuiBackend(
        windows=[{"process": "WindowsTerminal", "title": "OTHER_TAB", "hwnd": 555}],
        clipboard_text="KEEP_ORIG",
    )
    server = DiscoverMcpServer(backend=raw, profiles_dir=tmp_path)
    res = server.call_tool(
        "win_gui_paste_slot",
        {"agent_id": "m1", "text": "PAYLOAD", "expect_process": "WindowsTerminal", "expect_title": "MY_TAB", "expect_hwnd": 555},
    )
    assert res["isError"] is True
    assert res["structuredContent"]["error_code"] == "wrong_target"
    assert raw.clipboard_text == "KEEP_ORIG"

    res_bad_hwnd = server.call_tool("win_gui_paste_slot", {"agent_id": "m1", "text": "PAYLOAD", "expect_hwnd": True})
    assert res_bad_hwnd["isError"] is True
    assert res_bad_hwnd["structuredContent"]["error_code"] == "invalid_argument"


def test_windows_named_mutex_reentrancy_timeout_and_abandoned():
    import os
    import sys
    from win_gui_discover.concurrency import _WAIT_ABANDONED, _WindowsNamedMutex

    assert classify_operation("win_gui_profile_record_macro") == "exclusive"

    # Simulated WAIT_ABANDONED must be treated as acquired without deadlocking.
    m_fake = _WindowsNamedMutex("Local\\win_gui_discover_fake_abandoned")
    m_fake._is_win32 = True
    closed: list[int] = []
    released: list[int] = []

    class _FakeKernel32:
        def CreateMutexW(self, _sec, _own, _name):
            return 1234

        def WaitForSingleObject(self, _h, _ms):
            return _WAIT_ABANDONED

        def ReleaseMutex(self, h):
            released.append(h)
            return 1

        def CloseHandle(self, h):
            closed.append(h)
            return 1

    m_fake._kernel32 = _FakeKernel32()
    assert m_fake.acquire(timeout_s=0.1) is True
    m_fake.release()
    assert released == [1234] and closed == [1234]

    if sys.platform != "win32":
        return

    mutex_name = f"Local\\win_gui_discover_test_{os.getpid()}_{time.monotonic_ns()}"
    coord = ConcurrencyCoordinator(cross_process_mutex=mutex_name)

    # Outer exclusive acquires OS mutex; nested re-entrant exclusive does NOT re-acquire.
    with coord.exclusive(agent_id="outer"):
        with coord.exclusive(agent_id="inner"):
            m = coord.metrics()
            assert m["cross_process_mutex"] == mutex_name
            assert m["cross_process_acquires"] == 1

        # Contending thread hits OS mutex timeout while outer thread holds it.
        contender_err: list[BaseException] = []

        def contender() -> None:
            other = _WindowsNamedMutex(mutex_name)
            try:
                other.acquire(timeout_s=0.1)
                other.release()
            except BaseException as exc:
                contender_err.append(exc)

        t = threading.Thread(target=contender)
        t.start()
        t.join(timeout=2.0)
        assert len(contender_err) == 1
        assert isinstance(contender_err[0], LockTimeoutError)

    # After release, another thread acquires cleanly.
    reacquired: list[bool] = []

    def after_release() -> None:
        other = _WindowsNamedMutex(mutex_name)
        with other:
            reacquired.append(True)

    t2 = threading.Thread(target=after_release)
    t2.start()
    t2.join(timeout=2.0)
    assert reacquired == [True]


def test_uia_ttl_cache_hit_invalidation_and_deepcopy():
    raw = MockGuiBackend(
        windows=[{"process": "Notepad", "title": "Notepad", "rect": [0, 0, 800, 600]}],
        base_elements=[{"index": 1, "role": "Button", "name": "OK"}],
    )
    # Opt-in 500ms TTL on CoordinatedBackend wrapping MockGuiBackend (default for MockGuiBackend is 0ms).
    backend = CoordinatedBackend(raw, ConcurrencyCoordinator(), uia_cache_ttl_ms=500.0)

    r1 = backend.call("win_gui_uia", {"depth": 4, "agent_id": "a1"})
    r1["elements"][0]["name"] = "MUTATED_BY_CALLER"
    r2 = backend.call("win_gui_uia", {"depth": 4, "agent_id": "a2"})
    assert r2["elements"][0]["name"] == "OK"
    assert sum(1 for n, _ in raw.calls if n == "win_gui_uia") == 1
    assert backend.uia_cache_stats()["hits"] == 1
    assert backend.uia_cache_stats()["misses"] == 1

    # Different query args bypass hit and read again.
    backend.call("win_gui_uia", {"depth": 8})
    assert sum(1 for n, _ in raw.calls if n == "win_gui_uia") == 2

    # Non-mutating reads (status / clipboard get) do NOT invalidate cache.
    backend.call("win_gui_status", {})
    backend.call("win_gui_clipboard", {"mode": "get"})
    backend.call("win_gui_uia", {"depth": 4})
    assert sum(1 for n, _ in raw.calls if n == "win_gui_uia") == 2

    # Mutating call invalidates cache immediately.
    backend.call("win_gui_clipboard", {"mode": "set", "text": "x"})
    backend.call("win_gui_uia", {"depth": 4})
    assert sum(1 for n, _ in raw.calls if n == "win_gui_uia") == 3

    # TTL expiry forces fresh read.
    short_backend = CoordinatedBackend(raw, ConcurrencyCoordinator(), uia_cache_ttl_ms=25.0)
    short_backend.call("win_gui_uia", {"depth": 2})
    time.sleep(0.05)
    short_backend.call("win_gui_uia", {"depth": 2})
    assert sum(1 for n, _ in raw.calls if n == "win_gui_uia") == 5

    # MockGuiBackend direct default stays uncached (0ms).
    direct = MockGuiBackend(base_elements=[{"index": 1, "role": "Button", "name": "A"}])
    direct.call("win_gui_uia", {})
    direct.base_elements[0]["name"] = "B"
    assert direct.call("win_gui_uia", {})["elements"][0]["name"] == "B"


def test_stdio_mcp_backend_auto_restart_on_disconnect_and_com_error(tmp_path):
    import sys
    from win_gui_discover.backend import StdioMcpBackend

    counter_file = tmp_path / "spawn_count.txt"
    crash_once_server = f"""
import json, pathlib, sys
cf = pathlib.Path({str(counter_file)!r})
n = int(cf.read_text()) + 1 if cf.exists() else 1
cf.write_text(str(n))
for line in sys.stdin:
    msg = json.loads(line)
    rid = msg.get("id")
    if rid is None:
        continue
    if msg.get("method") == "initialize":
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": rid, "result": {{"protocolVersion": "2025-03-26", "capabilities": {{}}}}}}) + "\\n")
        sys.stdout.flush()
    elif msg.get("method") == "tools/call":
        if n == 1:
            sys.exit(1)
        if n == 2:
            sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": rid, "result": {{"structuredContent": {{"ok": False, "error_code": "COMException", "error": "RPC_E_DISCONNECTED 0x80010108"}}}}}}) + "\\n")
            sys.stdout.flush()
        else:
            sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": rid, "result": {{"structuredContent": {{"ok": True, "spawn": n}}}}}}) + "\\n")
            sys.stdout.flush()
"""
    backend = StdioMcpBackend([sys.executable, "-u", "-c", crash_once_server], timeout_s=5.0, max_restarts=2)
    try:
        r1 = backend.call("win_gui_status", {})
        # Spawn 1 exited with EOF -> restart 1 -> Spawn 2 returned COMException!
        # Single transparent retry per call, so r1 returns the COMException response.
        assert r1["ok"] is False and r1["error_code"] == "COMException"
        assert backend.restart_count == 1

        # Next call hits COMException on spawn 2 -> restart 2 -> Spawn 3 succeeds!
        r2 = backend.call("win_gui_status", {})
        assert r2 == {"ok": True, "spawn": 3}
        assert backend.restart_count == 2
    finally:
        backend.close()

    # max_restarts=0 prevents restart on crash.
    counter2 = tmp_path / "spawn_count_zero.txt"
    eof_server = f"""
import json, pathlib, sys
cf = pathlib.Path({str(counter2)!r})
n = int(cf.read_text()) + 1 if cf.exists() else 1
cf.write_text(str(n))
for line in sys.stdin:
    msg = json.loads(line)
    rid = msg.get("id")
    if rid is None:
        continue
    if msg.get("method") == "initialize":
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": rid, "result": {{"protocolVersion": "2025-03-26", "capabilities": {{}}}}}}) + "\\n")
        sys.stdout.flush()
    elif msg.get("method") == "tools/call":
        sys.exit(1)
"""
    no_restart = StdioMcpBackend([sys.executable, "-u", "-c", eof_server], timeout_s=5.0, max_restarts=0)
    try:
        with pytest.raises(RuntimeError, match="closed stdout unexpectedly"):
            no_restart.call("win_gui_status", {})
        assert no_restart.restart_count == 0
    finally:
        no_restart.close()
