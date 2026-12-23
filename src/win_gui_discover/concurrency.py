"""Concurrency coordinator: parallel-safe reads, exclusive intrusive locks, and per-agent clipboard slots."""

from __future__ import annotations

import math
import sys
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator

from .models import normalize_process_name

DEFAULT_CROSS_PROCESS_MUTEX = r"Local\win_gui_discover_exclusive"

_WAIT_OBJECT_0 = 0x00000000
_WAIT_ABANDONED = 0x00000080
_WAIT_TIMEOUT = 0x00000102
_WAIT_FAILED = 0xFFFFFFFF

PARALLEL_SAFE_TOOLS: frozenset[str] = frozenset(
    {
        "win_gui_ping",
        "win_gui_status",
        "win_gui_shot",
        "win_gui_uia",
        "win_gui_wait_for",
        "win_gui_profile_list",
        "win_gui_profile_get",
        "win_gui_profile_query",
        "win_gui_profile_validate",
        "win_gui_concurrency_status",
        "uia_pattern",
        "post_message",
    }
)

EXCLUSIVE_TOOLS: frozenset[str] = frozenset(
    {
        "win_gui_focus",
        "win_gui_click",
        "win_gui_click_uia",
        "win_gui_drag",
        "win_gui_scroll",
        "win_gui_type",
        "win_gui_key",
        "win_gui_clipboard",
        "win_gui_batch",
        "win_gui_profile_record_macro",
    }
)


class LockTimeoutError(TimeoutError):
    """Raised when acquiring a parallel-safe or exclusive GUI lock exceeds timeout_s."""


class _WindowsNamedMutex:
    """Stdlib-only cross-process Windows Named Mutex via ctypes (no-op on non-Windows)."""

    def __init__(self, name: str) -> None:
        self.name = str(name)
        self._is_win32 = sys.platform == "win32"
        self._handles_lock = threading.Lock()
        self._handles_by_tid: dict[int, list[int]] = {}
        self._last_abandoned = False
        self._kernel32: Any = None
        if self._is_win32:
            import ctypes
            from ctypes import wintypes

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
            k32.CreateMutexW.restype = wintypes.HANDLE
            k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            k32.WaitForSingleObject.restype = wintypes.DWORD
            k32.ReleaseMutex.argtypes = [wintypes.HANDLE]
            k32.ReleaseMutex.restype = wintypes.BOOL
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL
            self._kernel32 = k32

    def acquire(self, timeout_s: float = 30.0) -> bool:
        """Acquire the named mutex. Returns True if acquired via WAIT_ABANDONED."""
        if not self._is_win32:
            return False
        import ctypes

        k32 = self._kernel32
        handle = k32.CreateMutexW(None, False, self.name)
        if not handle:
            err = ctypes.get_last_error()
            raise OSError(err, f"CreateMutexW({self.name!r}) failed with WinError {err}")

        timeout_ms = max(0, int(math.ceil(max(0.0, float(timeout_s)) * 1000.0)))
        rc = int(k32.WaitForSingleObject(handle, timeout_ms))
        if rc in (_WAIT_OBJECT_0, _WAIT_ABANDONED):
            abandoned = rc == _WAIT_ABANDONED
            tid = threading.get_ident()
            with self._handles_lock:
                self._handles_by_tid.setdefault(tid, []).append(handle)
                self._last_abandoned = abandoned
            return abandoned

        k32.CloseHandle(handle)
        if rc == _WAIT_TIMEOUT:
            raise LockTimeoutError(
                f"Timed out acquiring cross-process mutex {self.name!r} after {timeout_s:.2f}s"
            )
        err = ctypes.get_last_error()
        raise OSError(err, f"WaitForSingleObject({self.name!r}) failed: rc=0x{rc:08x}, WinError {err}")

    def release(self) -> None:
        """Release the most recent mutex handle acquired on the calling thread."""
        if not self._is_win32:
            return
        tid = threading.get_ident()
        with self._handles_lock:
            stack = self._handles_by_tid.get(tid)
            if not stack:
                return
            handle = stack.pop()
            if not stack:
                self._handles_by_tid.pop(tid, None)
        k32 = self._kernel32
        try:
            k32.ReleaseMutex(handle)
        finally:
            k32.CloseHandle(handle)

    def __enter__(self) -> "_WindowsNamedMutex":
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


def classify_operation(tool_name: str, arguments: dict[str, Any] | None = None) -> str:
    """Classify a tool call as 'parallel_safe' (non-intrusive) or 'exclusive' (intrusive)."""
    args = arguments or {}
    if tool_name == "win_gui_discover":
        mode = str(args.get("mode", "passive")).strip().lower()
        return "parallel_safe" if mode == "passive" else "exclusive"
    if tool_name == "win_gui_run_macro":
        return "parallel_safe" if bool(args.get("dry_run", False)) else "exclusive"
    if tool_name in PARALLEL_SAFE_TOOLS:
        return "parallel_safe"
    if tool_name in EXCLUSIVE_TOOLS:
        return "exclusive"
    # Fail closed: unknown tools are serialized exclusively.
    return "exclusive"


class ConcurrencyCoordinator:
    """In-process writer-preferring, thread-reentrant RWLock + per-agent virtual clipboard slots.

    Scope: coordinates threads INSIDE a single mcp_server.py / Python process.
    For multiple separate OS processes/agents sharing one Windows desktop, enforce locking
    inside the win-ssh-gui C# listener or use an external Windows named mutex / file lock.

    - Multiple non-intrusive ('parallel_safe') calls execute concurrently.
    - Intrusive ('exclusive') calls (SendInput, focus, clipboard, mode='menus',
      win_gui_batch) are strictly serialized so two agents never interleave input
      or clobber each other's clipboard paste.
    - Re-entrant for the thread holding the exclusive lock, so outer scopes
      (e.g. a full win_gui_discover(mode='menus') walk or win_gui_run_macro)
      can call inner backend operations without self-deadlocking.
    """

    def __init__(
        self,
        *,
        default_timeout_s: float = 30.0,
        cross_process_mutex: str | None = None,
    ) -> None:
        self._cond = threading.Condition(threading.Lock())
        self._default_timeout_s = float(default_timeout_s)
        self._os_mutex: _WindowsNamedMutex | None = (
            _WindowsNamedMutex(cross_process_mutex) if cross_process_mutex else None
        )
        self._active_readers = 0
        self._reader_threads: dict[int, int] = {}
        self._writer_thread: int | None = None
        self._writer_depth = 0
        self._writer_agent: str = ""
        self._waiting_writers = 0

        self._clipboard_slots: dict[str, str] = {}
        self._clipboard_slot_meta: dict[str, dict[str, Any]] = {}
        self._stats: dict[str, Any] = {
            "parallel_calls": 0,
            "exclusive_calls": 0,
            "max_concurrent_readers": 0,
            "max_concurrent_writers": 0,
            "contention_waits": 0,
            "total_wait_ms": 0.0,
            "clipboard_ops": 0,
            "clipboard_restores": 0,
            "clipboard_restore_failures": 0,
            "cross_process_acquires": 0,
        }
        self._active_writers_observed = 0

    def metrics(self) -> dict[str, Any]:
        """Return a snapshot of concurrency metrics."""
        with self._cond:
            return {
                **self._stats,
                "active_readers": self._active_readers,
                "writer_active": self._writer_thread is not None,
                "writer_agent": self._writer_agent,
                "waiting_writers": self._waiting_writers,
                "clipboard_slot_count": len(self._clipboard_slots),
                "total_wait_ms": round(float(self._stats["total_wait_ms"]), 3),
                "cross_process_mutex": self._os_mutex.name if self._os_mutex is not None else None,
            }

    @contextmanager
    def parallel_safe(
        self,
        *,
        agent_id: str = "default",
        label: str = "",
        timeout_s: float | None = None,
    ) -> Iterator[None]:
        """Acquire a shared non-intrusive lease."""
        tid = threading.get_ident()
        tmo = self._default_timeout_s if timeout_s is None else float(timeout_s)
        deadline = time.monotonic() + tmo
        acquired = False
        reentrant_under_writer = False
        reentrant_reader = False
        waited = False
        t0 = time.monotonic()

        with self._cond:
            if self._writer_thread == tid:
                reentrant_under_writer = True
                self._stats["parallel_calls"] += 1
            elif self._reader_threads.get(tid, 0) > 0:
                reentrant_reader = True
                self._reader_threads[tid] += 1
                self._stats["parallel_calls"] += 1
            else:
                while self._writer_thread is not None or self._waiting_writers > 0:
                    waited = True
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        raise LockTimeoutError(
                            f"Timed out acquiring parallel_safe lock after {tmo:.2f}s (agent={agent_id}, op={label})"
                        )
                    self._cond.wait(timeout=rem)
                self._active_readers += 1
                self._reader_threads[tid] = 1
                self._stats["parallel_calls"] += 1
                if self._active_readers > self._stats["max_concurrent_readers"]:
                    self._stats["max_concurrent_readers"] = self._active_readers
                if waited:
                    self._stats["contention_waits"] += 1
                    self._stats["total_wait_ms"] += (time.monotonic() - t0) * 1000.0
                acquired = True

        try:
            yield
        finally:
            if not reentrant_under_writer:
                with self._cond:
                    if reentrant_reader:
                        self._reader_threads[tid] -= 1
                    elif acquired:
                        self._reader_threads.pop(tid, None)
                        self._active_readers -= 1
                        if self._active_readers == 0:
                            self._cond.notify_all()

    @contextmanager
    def exclusive(
        self,
        *,
        agent_id: str = "default",
        label: str = "",
        timeout_s: float | None = None,
    ) -> Iterator[None]:
        """Acquire an exclusive intrusive lease (serialized across all agents/batches)."""
        tid = threading.get_ident()
        tmo = self._default_timeout_s if timeout_s is None else float(timeout_s)
        deadline = time.monotonic() + tmo
        reentrant = False
        waited = False
        t0 = time.monotonic()

        with self._cond:
            if self._writer_thread == tid:
                reentrant = True
                self._writer_depth += 1
                self._stats["exclusive_calls"] += 1
            else:
                if self._reader_threads.get(tid, 0) > 0:
                    raise RuntimeError(
                        "Cannot upgrade parallel_safe lease to exclusive on the same thread (deadlock guard)"
                    )
                self._waiting_writers += 1
                try:
                    while self._writer_thread is not None or self._active_readers > 0:
                        waited = True
                        rem = deadline - time.monotonic()
                        if rem <= 0:
                            raise LockTimeoutError(
                                f"Timed out acquiring exclusive lock after {tmo:.2f}s (agent={agent_id}, op={label})"
                            )
                        self._cond.wait(timeout=rem)
                finally:
                    self._waiting_writers -= 1

                self._writer_thread = tid
                self._writer_depth = 1
                self._writer_agent = agent_id
                self._active_writers_observed += 1
                self._stats["exclusive_calls"] += 1
                if self._active_writers_observed > self._stats["max_concurrent_writers"]:
                    self._stats["max_concurrent_writers"] = self._active_writers_observed
                if waited:
                    self._stats["contention_waits"] += 1
                    self._stats["total_wait_ms"] += (time.monotonic() - t0) * 1000.0

        acquired_os_mutex = False
        if not reentrant and self._os_mutex is not None:
            try:
                rem_os = max(0.0, deadline - time.monotonic())
                t_os = time.monotonic()
                self._os_mutex.acquire(timeout_s=rem_os)
                acquired_os_mutex = True
                os_wait_ms = (time.monotonic() - t_os) * 1000.0
                with self._cond:
                    self._stats["cross_process_acquires"] += 1
                    if os_wait_ms >= 1.0 and not waited:
                        self._stats["contention_waits"] += 1
                        self._stats["total_wait_ms"] += os_wait_ms
            except BaseException:
                with self._cond:
                    self._writer_depth = 0
                    self._writer_thread = None
                    self._writer_agent = ""
                    self._active_writers_observed -= 1
                    self._cond.notify_all()
                raise

        try:
            yield
        finally:
            try:
                if acquired_os_mutex and self._os_mutex is not None:
                    self._os_mutex.release()
            finally:
                with self._cond:
                    if reentrant:
                        self._writer_depth -= 1
                    else:
                        self._writer_depth = 0
                        self._writer_thread = None
                        self._writer_agent = ""
                        self._active_writers_observed -= 1
                        self._cond.notify_all()

    @contextmanager
    def acquire(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        agent_id: str = "default",
        timeout_s: float | None = None,
    ) -> Iterator[str]:
        """Acquire parallel_safe or exclusive lease automatically based on operation class."""
        op_class = classify_operation(tool_name, arguments)
        cm = (
            self.parallel_safe(agent_id=agent_id, label=tool_name, timeout_s=timeout_s)
            if op_class == "parallel_safe"
            else self.exclusive(agent_id=agent_id, label=tool_name, timeout_s=timeout_s)
        )
        with cm:
            yield op_class

    # --- Per-agent virtual clipboard slots ---

    def set_clipboard_slot(
        self,
        agent_id: str,
        text: str,
        *,
        target_process: str = "",
        target_title: str = "",
        target_hwnd: int | None = None,
    ) -> None:
        """Store isolated clipboard text (plus optional target binding) for a specific agent."""
        aid = str(agent_id)
        with self._cond:
            self._clipboard_slots[aid] = str(text)
            if target_process or target_title or target_hwnd is not None:
                self._clipboard_slot_meta[aid] = {
                    "target_process": normalize_process_name(target_process),
                    "target_title": str(target_title).strip(),
                    "target_hwnd": int(target_hwnd) if target_hwnd is not None else None,
                }

    def get_clipboard_slot(self, agent_id: str) -> str | None:
        """Read an agent's virtual clipboard slot text."""
        with self._cond:
            return self._clipboard_slots.get(str(agent_id))

    def get_clipboard_slot_meta(self, agent_id: str) -> dict[str, Any]:
        """Return target binding metadata stored for an agent's clipboard slot."""
        with self._cond:
            return dict(self._clipboard_slot_meta.get(str(agent_id), {}))

    def clear_clipboard_slot(self, agent_id: str) -> None:
        """Remove an agent's virtual clipboard slot and its target binding."""
        aid = str(agent_id)
        with self._cond:
            self._clipboard_slots.pop(aid, None)
            self._clipboard_slot_meta.pop(aid, None)

    def paste_via_slot(
        self,
        backend: Any,
        *,
        agent_id: str = "default",
        text: str | None = None,
        expect_process: str = "",
        expect_title: str = "",
        expect_hwnd: int | None = None,
        paste_delay_ms: int = 150,
        press_enter: bool = False,
        force_overwrite: bool = False,
        use_native_paste: bool = True,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """Atomically save system clipboard -> write agent slot -> Ctrl+V -> restore clipboard.

        Clipboard format notes:
        - When use_native_paste=True (default, recommended for win-ssh-gui >= 2.6.0),
          delegates to win_gui_type(paste=True) after checking expect_process / expect_title /
          expect_hwnd, preserving ALL clipboard formats (images, RTF, file drops, etc.) and
          avoiding Win+V clipboard-history pollution.
        - When use_native_paste=False (opt-in text-only fallback), uses win_gui_clipboard
          get/set + Ctrl+V (Unicode text-only: non-text formats would be overwritten on
          restore, and writes appear in Win+V history). Fails closed on any get error unless
          force_overwrite=True.
        Always attempts to restore the original system clipboard inside finally:,
        even if setting text or sending Ctrl+V raises an exception or fails.
        """
        aid = str(agent_id)
        if text is not None:
            self.set_clipboard_slot(
                aid,
                text,
                target_process=expect_process,
                target_title=expect_title,
                target_hwnd=expect_hwnd,
            )
        slot_text = self.get_clipboard_slot(aid)
        if slot_text is None:
            return {
                "ok": False,
                "agent_id": aid,
                "error_code": "empty_clipboard_slot",
                "error": f"No text in virtual clipboard slot for agent '{aid}'",
            }
        slot_meta = self.get_clipboard_slot_meta(aid)
        norm_exp = normalize_process_name(expect_process or str(slot_meta.get("target_process", "")))
        exp_title = (expect_title if expect_title != "" else str(slot_meta.get("target_title", ""))).strip()
        exp_hwnd = expect_hwnd if expect_hwnd is not None else slot_meta.get("target_hwnd")

        with self.exclusive(agent_id=aid, label="paste_via_slot", timeout_s=timeout_s):
            with self._cond:
                self._stats["clipboard_ops"] += 1

            # Optional target guards BEFORE touching the system clipboard or pressing Ctrl+V.
            if norm_exp or exp_title or exp_hwnd is not None:
                st = backend.call("win_gui_status", {})
                if not st.get("ok"):
                    return {
                        "ok": False,
                        "agent_id": aid,
                        "error_code": st.get("error_code", "status_failed"),
                        "error": st.get("error", "win_gui_status failed"),
                        "clipboard_restored": True,
                    }
                screen = st.get("screen") or {}
                cur_proc = normalize_process_name(str(screen.get("active_process", "")))
                cur_title = str(screen.get("active_window", ""))
                cur_hwnd_raw = screen.get("active_hwnd")
                cur_hwnd = int(cur_hwnd_raw) if isinstance(cur_hwnd_raw, int) and not isinstance(cur_hwnd_raw, bool) else None
                hit_info = {"process": cur_proc, "title": cur_title, "hwnd": cur_hwnd}

                if norm_exp and cur_proc.lower() != norm_exp.lower():
                    return {
                        "ok": False,
                        "agent_id": aid,
                        "error_code": "wrong_target",
                        "error": f"Active process is '{cur_proc}', expected '{norm_exp}'",
                        "expected_process": norm_exp,
                        "hit": hit_info,
                        "clipboard_restored": True,
                    }
                if exp_title and exp_title.lower() not in cur_title.lower():
                    return {
                        "ok": False,
                        "agent_id": aid,
                        "error_code": "wrong_target",
                        "error": f"Active window title '{cur_title}' does not contain expected '{exp_title}'",
                        "expected_title": exp_title,
                        "hit": hit_info,
                        "clipboard_restored": True,
                    }
                if exp_hwnd is not None and cur_hwnd != int(exp_hwnd):
                    return {
                        "ok": False,
                        "agent_id": aid,
                        "error_code": "wrong_target",
                        "error": f"Active window hwnd is {cur_hwnd!r}, expected {int(exp_hwnd)}",
                        "expected_hwnd": int(exp_hwnd),
                        "hit": hit_info,
                        "clipboard_restored": True,
                    }

            if use_native_paste:
                type_resp = backend.call(
                    "win_gui_type",
                    {
                        "text": slot_text,
                        "paste": True,
                        "paste_delay_ms": max(50, min(1000, int(paste_delay_ms))),
                        "press_enter": bool(press_enter),
                    },
                )
                if not type_resp.get("ok"):
                    return {
                        "ok": False,
                        "agent_id": aid,
                        "paste_mode": "native",
                        "error_code": type_resp.get("error_code", "paste_failed"),
                        "error": type_resp.get("error", "win_gui_type(paste=true) failed"),
                    }
                with self._cond:
                    self._stats["clipboard_restores"] += 1
                return {
                    "ok": True,
                    "agent_id": aid,
                    "slot_len": len(slot_text),
                    "paste_mode": "native",
                    "clipboard_restored": True,
                }

            saved_prev: str | None = None
            get_resp = backend.call("win_gui_clipboard", {"mode": "get"})
            if get_resp.get("ok"):
                saved_prev = str(get_resp.get("text", ""))
            elif not force_overwrite:
                err_code = str(get_resp.get("error_code", "clipboard_get_failed"))
                err_msg = (
                    "Refusing to overwrite private/protected clipboard content without force_overwrite=True"
                    if err_code == "clipboard_private"
                    else f"Failed to back up system clipboard ({err_code}): {get_resp.get('error', '')}; "
                    "pass force_overwrite=True to proceed anyway."
                )
                return {
                    "ok": False,
                    "agent_id": aid,
                    "error_code": err_code,
                    "error": err_msg,
                    "clipboard_restored": True,
                }

            clipboard_written = False
            restored = saved_prev is None
            restore_error = ""
            result: dict[str, Any] = {}
            try:
                set_resp = backend.call("win_gui_clipboard", {"mode": "set", "text": slot_text})
                if not set_resp.get("ok"):
                    result = {
                        "ok": False,
                        "agent_id": aid,
                        "error_code": set_resp.get("error_code", "clipboard_set_failed"),
                        "error": set_resp.get("error", "Failed to write agent clipboard slot"),
                        "clipboard_restored": saved_prev is None,
                    }
                    return result
                clipboard_written = True

                paste_resp = backend.call(
                    "win_gui_key",
                    {"combo": "Ctrl+V", "wait_ms": max(50, min(1000, int(paste_delay_ms)))},
                )
                if not paste_resp.get("ok"):
                    result = {
                        "ok": False,
                        "agent_id": aid,
                        "error_code": paste_resp.get("error_code", "paste_failed"),
                        "error": paste_resp.get("error", "Ctrl+V failed"),
                    }
                    return result

                if press_enter:
                    ent_resp = backend.call("win_gui_key", {"combo": "Enter", "wait_ms": 150})
                    if not ent_resp.get("ok"):
                        result = {
                            "ok": False,
                            "agent_id": aid,
                            "error_code": ent_resp.get("error_code", "enter_failed"),
                            "error": ent_resp.get("error", "Enter after paste failed"),
                        }
                        return result

                result = {
                    "ok": True,
                    "agent_id": aid,
                    "slot_len": len(slot_text),
                    "clipboard_restored": True,
                }
                return result
            finally:
                if clipboard_written and saved_prev is not None:
                    try:
                        r_resp = backend.call("win_gui_clipboard", {"mode": "set", "text": saved_prev})
                        restored = bool(r_resp.get("ok"))
                        if restored:
                            with self._cond:
                                self._stats["clipboard_restores"] += 1
                        else:
                            restore_error = str(r_resp.get("error", "clipboard restore returned ok=false"))
                            with self._cond:
                                self._stats["clipboard_restore_failures"] += 1
                    except Exception as exc:
                        restored = False
                        restore_error = str(exc)
                        with self._cond:
                            self._stats["clipboard_restore_failures"] += 1
                    if result:
                        result["clipboard_restored"] = restored
                        if restore_error:
                            result["restore_error"] = restore_error
