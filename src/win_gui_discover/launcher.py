"""Job-object-safe detached process launcher and lifecycle helpers.

Implements DISCOVER_IDEAS §3.4 & §7.1, Ideas #49 (process tree tracking) and #50 (graceful close -> force kill).
Uses only Python stdlib (subprocess + ctypes on Windows).
"""

from __future__ import annotations

import os
import shlex
import signal
import subprocess
import sys
import time
from typing import Any, Callable, Sequence

from .backend import GuiBackend
from .models import normalize_process_name

# Windows process creation flags (WinBase.h)
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200

DEFAULT_LAUNCH_FLAGS = CREATE_BREAKAWAY_FROM_JOB | DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
FALLBACK_LAUNCH_FLAGS = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP

# Windows ShellExecute / Toolhelp / Process / Window constants
_SW_SHOWNORMAL = 1
_TH32CS_SNAPPROCESS = 0x00000002
_INVALID_HANDLE_VALUE = -1
_PROCESS_TERMINATE = 0x0001
_SYNCHRONIZE = 0x00100000
_WAIT_OBJECT_0 = 0x00000000
_WAIT_TIMEOUT = 0x00000102
_WM_CLOSE = 0x0010


def _snapshot_processes_win32() -> list[tuple[int, int, str]]:
    """Return list of (pid, parent_pid, exe_name) via Toolhelp32 on Windows."""
    if sys.platform != "win32":
        return []
    import ctypes
    from ctypes import wintypes

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    k32.Process32FirstW.restype = wintypes.BOOL
    k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    k32.Process32NextW.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL

    snap = k32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snap or snap == ctypes.c_void_p(_INVALID_HANDLE_VALUE).value:
        return []
    rows: list[tuple[int, int, str]] = []
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = k32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            rows.append((int(entry.th32ProcessID), int(entry.th32ParentProcessID), str(entry.szExeFile)))
            ok = k32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        k32.CloseHandle(snap)
    return rows


def find_child_pids(
    parent_pid: int,
    *,
    snapshot_rows: Sequence[tuple[int, int]] | Sequence[tuple[int, int, str]] | None = None,
    recursive: bool = True,
) -> list[int]:
    """Return sorted descendant PIDs spawned by parent_pid (Idea #49 process_tree_watch helper).

    Cycle-safe; accepts optional snapshot_rows of (pid, ppid[, exe_name]) for deterministic testing.
    """
    if isinstance(parent_pid, bool) or not isinstance(parent_pid, int) or parent_pid <= 0:
        return []

    rows = list(snapshot_rows) if snapshot_rows is not None else _snapshot_processes_win32()
    children_by_parent: dict[int, list[int]] = {}
    for row in rows:
        pid, ppid = int(row[0]), int(row[1])
        if pid <= 0 or pid == ppid:
            continue
        children_by_parent.setdefault(ppid, []).append(pid)

    found: list[int] = []
    visited: set[int] = {parent_pid}
    frontier: list[int] = list(children_by_parent.get(parent_pid, ()))

    while frontier:
        cur = frontier.pop(0)
        if cur in visited:
            continue
        visited.add(cur)
        found.append(cur)
        if recursive:
            frontier.extend(children_by_parent.get(cur, ()))

    return sorted(found)


def _list_pids_by_name_win32(process_name: str) -> list[int]:
    target = normalize_process_name(process_name).lower()
    if not target:
        return []
    pids: list[int] = []
    for pid, _ppid, exe_name in _snapshot_processes_win32():
        if pid > 0 and normalize_process_name(exe_name).lower() == target:
            pids.append(pid)
    return sorted(set(pids))


def _shell_execute_win32(exe: str, param_str: str, cwd: str | None) -> int:
    import ctypes

    rc = ctypes.windll.shell32.ShellExecuteW(None, "open", exe, param_str or None, cwd or None, _SW_SHOWNORMAL)
    return int(rc)


def _send_wm_close_win32(pid: int) -> int:
    """Post WM_CLOSE to all top-level windows owned by pid. Returns count of posted messages."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    enum_proc_t = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [enum_proc_t, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL

    posted = 0

    @enum_proc_t
    def _cb(hwnd: int, _lparam: int) -> bool:
        nonlocal posted
        owner = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if int(owner.value) == pid:
            if user32.PostMessageW(hwnd, _WM_CLOSE, 0, 0):
                posted += 1
        return True

    user32.EnumWindows(_cb, 0)
    return posted


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.WaitForSingleObject.restype = wintypes.DWORD
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL

        handle = k32.OpenProcess(_SYNCHRONIZE, False, pid)
        if not handle:
            return False
        try:
            rc = int(k32.WaitForSingleObject(handle, 0))
            return rc == _WAIT_TIMEOUT
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _force_kill_pid(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        k32.TerminateProcess.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL

        handle = k32.OpenProcess(_PROCESS_TERMINATE, False, pid)
        if not handle:
            return not _is_pid_alive(pid)
        try:
            return bool(k32.TerminateProcess(handle, 1))
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, signal.SIGKILL)
        return True
    except ProcessLookupError:
        return True
    except OSError:
        return False


def _normalize_args(args: list[str] | str | None) -> list[str]:
    if args is None:
        return []
    if isinstance(args, str):
        stripped = args.strip()
        if not stripped:
            return []
        tokens = shlex.split(stripped, posix=(os.name != "nt"))
        if os.name == "nt":
            cleaned: list[str] = []
            for tok in tokens:
                if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'"):
                    tok = tok[1:-1]
                cleaned.append(tok)
            return cleaned
        return tokens
    if isinstance(args, (list, tuple)):
        return [str(a) for a in args]
    raise ValueError(f"args must be a list of strings, string, or null; got {type(args).__name__}")


def _wait_for_window(
    backend: GuiBackend,
    process_name: str,
    timeout_ms: int,
    *,
    poll_interval_ms: int = 200,
    monotonic_fn: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[bool, dict[str, Any] | None, int]:
    target = normalize_process_name(process_name).lower()
    t0 = monotonic_fn()
    deadline = t0 + max(0, timeout_ms) / 1000.0
    poll_s = max(0.01, poll_interval_ms / 1000.0)

    while True:
        status = backend.call("win_gui_status", {})
        if isinstance(status, dict) and status.get("ok"):
            for win in status.get("windows") or []:
                if not isinstance(win, dict):
                    continue
                if normalize_process_name(str(win.get("process", ""))).lower() == target:
                    elapsed = int(round((monotonic_fn() - t0) * 1000.0))
                    return True, dict(win), max(0, elapsed)
        now = monotonic_fn()
        if now >= deadline:
            elapsed = int(round((now - t0) * 1000.0))
            return False, None, max(0, elapsed)
        sleep_fn(min(poll_s, max(0.0, deadline - now)))


def launch_detached(
    exe: str,
    args: list[str] | str | None = None,
    cwd: str | None = None,
    wait_window_process: str | None = None,
    wait_timeout_ms: int = 10000,
    backend: GuiBackend | None = None,
    *,
    env: dict[str, str] | None = None,
    poll_interval_ms: int = 200,
    popen_fn: Callable[..., Any] | None = None,
    shell_execute_fn: Callable[[str, str, str | None], int] | None = None,
    monotonic_fn: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Launch an executable detached from any parent Job Object so it survives MCP exit.

    Windows cascade:
    1. Popen with CREATE_BREAKAWAY_FROM_JOB | DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    2. Popen with DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP (if breakaway denied)
    3. ShellExecuteW fallback
    """
    exe_str = str(exe or "").strip()
    if not exe_str or "\x00" in exe_str:
        return {"ok": False, "error_code": "invalid_argument", "error": "exe must be a non-empty string"}
    if cwd is not None:
        cwd = str(cwd).strip() or None
        if cwd and "\x00" in cwd:
            return {"ok": False, "error_code": "invalid_argument", "error": "cwd contains invalid null byte"}

    arg_list = _normalize_args(args)
    cmd = [exe_str, *arg_list]
    popen = popen_fn or subprocess.Popen
    use_win_cascade = sys.platform == "win32" or popen_fn is not None or shell_execute_fn is not None
    attempts: list[dict[str, Any]] = []
    method = ""
    pid: int | None = None
    launched = False

    if use_win_cascade:
        for attempt_method, flags in (
            ("breakaway_detached", DEFAULT_LAUNCH_FLAGS),
            ("detached_no_breakaway", FALLBACK_LAUNCH_FLAGS),
        ):
            try:
                proc = popen(
                    cmd,
                    cwd=cwd,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    close_fds=True,
                    creationflags=flags,
                )
                pid = getattr(proc, "pid", None)
                method = attempt_method
                launched = True
                attempts.append({"method": attempt_method, "ok": True, "creationflags": flags})
                break
            except OSError as exc:
                attempts.append(
                    {
                        "method": attempt_method,
                        "ok": False,
                        "creationflags": flags,
                        "error": str(exc),
                        "winerror": getattr(exc, "winerror", None),
                    }
                )

        if not launched:
            sh_exec = shell_execute_fn or (_shell_execute_win32 if sys.platform == "win32" else None)
            if sh_exec is not None:
                param_str = subprocess.list2cmdline(arg_list) if arg_list else ""
                try:
                    rc = int(sh_exec(exe_str, param_str, cwd))
                    if rc > 32:
                        method = "shell_execute"
                        launched = True
                        attempts.append({"method": "shell_execute", "ok": True, "rc": rc})
                    else:
                        attempts.append({"method": "shell_execute", "ok": False, "rc": rc})
                except Exception as exc:
                    attempts.append({"method": "shell_execute", "ok": False, "error": str(exc)})
    else:
        try:
            proc = popen(
                cmd,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                start_new_session=True,
            )
            pid = getattr(proc, "pid", None)
            method = "posix_detached"
            launched = True
            attempts.append({"method": method, "ok": True})
        except OSError as exc:
            attempts.append({"method": "posix_detached", "ok": False, "error": str(exc)})

    if not launched:
        return {
            "ok": False,
            "launched": False,
            "error_code": "launch_failed",
            "error": f"Failed to launch {exe_str!r} across all detached strategies",
            "exe": exe_str,
            "attempts": attempts,
        }

    result: dict[str, Any] = {
        "ok": True,
        "launched": True,
        "exe": exe_str,
        "args": arg_list,
        "pid": pid,
        "method": method,
        "attempts": attempts,
    }
    if pid is not None and popen_fn is None:
        result["child_pids"] = find_child_pids(pid)

    wait_proc = (wait_window_process or "").strip()
    if wait_proc:
        if backend is None:
            result["window_found"] = None
            result["warning"] = "wait_window_process ignored because no backend was configured"
        else:
            found, win, wait_ms = _wait_for_window(
                backend,
                wait_proc,
                max(0, int(wait_timeout_ms)),
                poll_interval_ms=poll_interval_ms,
                monotonic_fn=monotonic_fn,
                sleep_fn=sleep_fn,
            )
            result["wait_window_process"] = wait_proc
            result["window_found"] = found
            result["wait_ms"] = wait_ms
            if win is not None:
                result["window"] = win
            if not found:
                result["ok"] = False
                result["error_code"] = "wait_timeout"
                result["error"] = f"Timed out waiting for window process {wait_proc!r} after {wait_ms}ms"

    return result


def graceful_close_or_kill(
    pid: int | None = None,
    process_name: str = "",
    timeout_ms: int = 3000,
    *,
    include_children: bool = False,
    poll_interval_ms: int = 100,
    _send_close_fn: Callable[[int], Any] | None = None,
    _is_alive_fn: Callable[[int], bool] | None = None,
    _force_kill_fn: Callable[[int], bool] | None = None,
    _list_pids_by_name_fn: Callable[[str], list[int]] | None = None,
    _find_children_fn: Callable[[int], list[int]] | None = None,
    _monotonic_fn: Callable[[], float] = time.monotonic,
    _sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Attempt graceful close (WM_CLOSE / SIGTERM), wait timeout_ms, then force kill (Idea #50)."""
    t0 = _monotonic_fn()
    send_close = _send_close_fn or (
        _send_wm_close_win32
        if sys.platform == "win32"
        else (lambda p: _posix_sigterm(p))
    )
    is_alive = _is_alive_fn or _is_pid_alive
    force_kill = _force_kill_fn or _force_kill_pid
    list_by_name = _list_pids_by_name_fn or _list_pids_by_name_win32
    find_children = _find_children_fn or find_child_pids

    targets: list[int] = []
    if pid is not None:
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            return {"ok": False, "error_code": "invalid_argument", "error": f"Invalid pid: {pid!r}"}
        targets.append(pid)
    elif process_name:
        targets.extend(list_by_name(process_name))
    else:
        return {"ok": False, "error_code": "invalid_argument", "error": "Provide pid or process_name"}

    if include_children:
        extras: list[int] = []
        for tpid in list(targets):
            extras.extend(find_children(tpid))
        targets = sorted(set(targets) | set(extras))
    else:
        targets = sorted(set(targets))

    if not targets:
        return {
            "ok": True,
            "pid": pid,
            "process_name": process_name,
            "target_pids": [],
            "closed_gracefully": [],
            "force_killed": [],
            "remaining_pids": [],
            "method": "not_found",
            "elapsed_ms": int(round((_monotonic_fn() - t0) * 1000.0)),
        }

    alive = [t for t in targets if is_alive(t)]
    if not alive:
        return {
            "ok": True,
            "pid": pid,
            "process_name": process_name,
            "target_pids": targets,
            "closed_gracefully": [],
            "force_killed": [],
            "remaining_pids": [],
            "method": "already_exited",
            "elapsed_ms": int(round((_monotonic_fn() - t0) * 1000.0)),
        }

    for t in alive:
        try:
            send_close(t)
        except Exception:
            pass

    deadline = t0 + max(0, int(timeout_ms)) / 1000.0
    poll_s = max(0.01, poll_interval_ms / 1000.0)
    still_alive = list(alive)
    while still_alive:
        still_alive = [t for t in still_alive if is_alive(t)]
        if not still_alive:
            break
        now = _monotonic_fn()
        if now >= deadline:
            break
        _sleep_fn(min(poll_s, max(0.0, deadline - now)))

    closed_gracefully = sorted(t for t in alive if t not in still_alive)
    force_killed: list[int] = []
    remaining: list[int] = []

    if still_alive:
        for t in still_alive:
            try:
                force_kill(t)
            except Exception:
                pass
            if is_alive(t):
                remaining.append(t)
            else:
                force_killed.append(t)

    method = "graceful" if not force_killed and not remaining else ("force_kill" if not remaining else "incomplete")
    return {
        "ok": len(remaining) == 0,
        "pid": pid,
        "process_name": process_name,
        "target_pids": targets,
        "closed_gracefully": closed_gracefully,
        "force_killed": sorted(force_killed),
        "remaining_pids": sorted(remaining),
        "method": method,
        "elapsed_ms": max(0, int(round((_monotonic_fn() - t0) * 1000.0))),
        **({"error_code": "process_kill_failed", "error": f"Processes still alive: {sorted(remaining)}"} if remaining else {}),
    }


def _posix_sigterm(pid: int) -> bool:
    try:
        os.kill(pid, signal.SIGTERM)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return False
