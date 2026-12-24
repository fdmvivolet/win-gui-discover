"""Pluggable GUI backends wrapping win-ssh-gui tools."""

from __future__ import annotations

import copy
import json
import os
import subprocess
import threading
import time
from typing import Any, Callable, Protocol

from .concurrency import ConcurrencyCoordinator
from .models import normalize_process_name

DEFAULT_UIA_CACHE_TTL_MS = 350.0

_MUTATING_TOOLS_ALWAYS = frozenset(
    {
        "win_gui_click",
        "win_gui_click_uia",
        "win_gui_type",
        "win_gui_key",
        "win_gui_drag",
        "win_gui_scroll",
        "win_gui_focus",
        "win_gui_batch",
        "click",
        "click_uia",
        "type",
        "key",
        "drag",
        "scroll",
        "focus",
        "batch",
    }
)

_RESTART_ERROR_MARKERS = (
    "comexception",
    "rpc_e_disconnected",
    "0x80010108",
    "closed stdout unexpectedly",
    "broken pipe",
    "brokenpipeerror",
    "unexpected eof",
    "eof",
    "server_exited",
    "disconnected",
)


def _is_mutating_tool_call(tool_name: str, args: dict[str, Any] | None = None) -> bool:
    name = (tool_name or "").strip().lower()
    if name in _MUTATING_TOOLS_ALWAYS:
        return True
    if name in ("win_gui_clipboard", "clipboard"):
        return str((args or {}).get("mode", "get")).strip().lower() != "get"
    return False


def _is_restartable_error(obj: BaseException | dict[str, Any]) -> bool:
    if isinstance(obj, (BrokenPipeError, EOFError)):
        return True
    if isinstance(obj, OSError):
        msg = str(obj).lower()
        return any(m in msg for m in _RESTART_ERROR_MARKERS) or getattr(obj, "errno", None) in (32, 104, 109)
    if isinstance(obj, BaseException):
        msg = f"{type(obj).__name__}: {obj}".lower()
        return any(m in msg for m in _RESTART_ERROR_MARKERS)
    if isinstance(obj, dict) and not obj.get("ok", True):
        code = str(obj.get("error_code", "")).lower()
        err = str(obj.get("error", "")).lower()
        blob = f"{code} {err}"
        return any(m in blob for m in _RESTART_ERROR_MARKERS)
    return False


def _uia_cache_key(args: dict[str, Any] | None) -> str:
    filtered = {k: v for k, v in (args or {}).items() if k != "agent_id"}
    return json.dumps(filtered, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)


class _UiaTtlCache:
    """Thread-safe short-TTL cache for win_gui_uia read responses (Idea #63)."""

    def __init__(self, ttl_ms: float = 0.0) -> None:
        self._ttl_s = max(0.0, float(ttl_ms)) / 1000.0
        self._lock = threading.Lock()
        self._entries: dict[str, tuple[float, dict[str, Any]]] = {}
        self._hits = 0
        self._misses = 0
        self._invalidations = 0

    @property
    def enabled(self) -> bool:
        return self._ttl_s > 0.0

    def get(self, args: dict[str, Any] | None) -> dict[str, Any] | None:
        if not self.enabled:
            return None
        key = _uia_cache_key(args)
        now = time.monotonic()
        with self._lock:
            item = self._entries.get(key)
            if item is None:
                self._misses += 1
                return None
            expires_at, val = item
            if now >= expires_at:
                self._entries.pop(key, None)
                self._misses += 1
                return None
            self._hits += 1
            return copy.deepcopy(val)

    def put(self, args: dict[str, Any] | None, resp: dict[str, Any]) -> None:
        if not self.enabled or not isinstance(resp, dict) or resp.get("ok") is not True:
            return
        key = _uia_cache_key(args)
        with self._lock:
            self._entries[key] = (time.monotonic() + self._ttl_s, copy.deepcopy(resp))

    def invalidate(self) -> None:
        with self._lock:
            if self._entries:
                self._entries.clear()
            self._invalidations += 1

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": self.enabled,
                "ttl_ms": round(self._ttl_s * 1000.0, 2),
                "hits": self._hits,
                "misses": self._misses,
                "invalidations": self._invalidations,
                "entries": len(self._entries),
            }


class GuiBackend(Protocol):
    """Minimal subset of win-ssh-gui MCP tools required by discover and macro runner."""

    def call(self, tool_name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        ...


class CallbackBackend:
    """Adapter over an arbitrary callable (tool_name, args) -> dict."""

    def __init__(self, fn: Callable[[str, dict[str, Any]], dict[str, Any]]) -> None:
        self._fn = fn

    def call(self, tool_name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._fn(tool_name, dict(arguments or {}))


class StdioMcpBackend:
    """Zero-dependency multiplexed JSON-RPC 2.0 stdio client for an upstream win-ssh-gui MCP server.

    Uses a dedicated write lock (stdin only) and a single background reader thread routing
    responses by JSON-RPC id, so concurrent parallel_safe calls never block on one client lock.
    Note: upstream win_ssh_gui_mcp.py currently dispatches its stdin loop sequentially, so true
    wire-level parallel execution requires separate upstream instances or direct C# TCP access.
    """

    def __init__(
        self,
        command: list[str],
        *,
        env: dict[str, str] | None = None,
        timeout_s: float = 30.0,
        max_restarts: int = 3,
        uia_cache_ttl_ms: float = DEFAULT_UIA_CACHE_TTL_MS,
    ) -> None:
        self._command = list(command)
        self._env = dict(os.environ if env is None else env)
        self._timeout_s = timeout_s
        self._max_restarts = max(0, int(max_restarts))
        self._restart_count = 0
        self._uia_cache = _UiaTtlCache(uia_cache_ttl_ms)
        self._proc: subprocess.Popen[str] | None = None
        self._reader_thread: threading.Thread | None = None
        self._state_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._init_lock = threading.Lock()
        self._pending: dict[int, tuple[subprocess.Popen[str], threading.Event, list[Any]]] = {}
        self._next_id = 1
        self._initialized = False

    @property
    def restart_count(self) -> int:
        return self._restart_count

    def invalidate_uia_cache(self) -> None:
        self._uia_cache.invalidate()

    def uia_cache_stats(self) -> dict[str, Any]:
        return self._uia_cache.stats()

    def _wake_pending_for_proc(self, proc: subprocess.Popen[str] | None, exc: BaseException) -> None:
        if proc is None:
            return
        with self._state_lock:
            to_wake = [
                (rid, ev, box)
                for rid, (owner_proc, ev, box) in self._pending.items()
                if owner_proc is proc
            ]
            for rid, _ev, _box in to_wake:
                self._pending.pop(rid, None)
        for _rid, ev, box in to_wake:
            box.append(exc)
            ev.set()

    def _reader_loop(self, proc: subprocess.Popen[str]) -> None:
        try:
            assert proc.stdout is not None
            while True:
                line = proc.stdout.readline()
                if not line:
                    self._wake_pending_for_proc(proc, RuntimeError("Upstream MCP server closed stdout unexpectedly"))
                    return
                cleaned = line.lstrip("\ufeff").strip()
                if not cleaned:
                    continue
                try:
                    msg = json.loads(cleaned)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict) or "id" not in msg:
                    continue
                req_id = msg.get("id")
                with self._state_lock:
                    waiter = self._pending.get(req_id)
                    if waiter is not None and waiter[0] is proc:
                        self._pending.pop(req_id, None)
                    else:
                        waiter = None
                if waiter is not None:
                    _owner, ev, box = waiter
                    box.append(msg)
                    ev.set()
        except Exception as exc:  # pragma: no cover - defensive transport path
            self._wake_pending_for_proc(proc, exc)

    def _ensure_started(self) -> None:
        with self._init_lock:
            if self._proc is not None and self._proc.poll() is None and self._initialized:
                return
            proc = subprocess.Popen(
                self._command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                env=self._env,
                bufsize=1,
            )
            self._proc = proc
            self._initialized = False
            self._reader_thread = threading.Thread(target=self._reader_loop, args=(proc,), daemon=True)
            self._reader_thread.start()
            try:
                self._initialize(proc)
            except BaseException:
                self._proc = None
                self._initialized = False
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                self._wake_pending_for_proc(proc, RuntimeError("Upstream MCP initialize failed"))
                raise

    def _send(self, proc: subprocess.Popen[str], payload: dict[str, Any]) -> None:
        assert proc.stdin is not None
        line = json.dumps(payload, ensure_ascii=False)
        with self._write_lock:
            proc.stdin.write(line + "\n")
            proc.stdin.flush()

    def _rpc(self, proc: subprocess.Popen[str], method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        ev = threading.Event()
        box: list[Any] = []
        with self._state_lock:
            req_id = self._next_id
            self._next_id += 1
            self._pending[req_id] = (proc, ev, box)
        try:
            self._send(proc, {"jsonrpc": "2.0", "id": req_id, "method": method, "params": dict(params or {})})
        except BaseException:
            with self._state_lock:
                self._pending.pop(req_id, None)
            raise
        if not ev.wait(timeout=self._timeout_s):
            with self._state_lock:
                self._pending.pop(req_id, None)
            raise TimeoutError(f"Timed out waiting for MCP response id={req_id} after {self._timeout_s}s")
        outcome = box[0]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def _initialize(self, proc: subprocess.Popen[str]) -> None:
        resp = self._rpc(
            proc,
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "win-gui-discover", "version": "0.1.0"},
            },
        )
        if "error" in resp:
            raise RuntimeError(f"Upstream MCP initialize failed: {resp['error']}")
        self._send(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        self._initialized = True

    def _parse_rpc_result(self, resp: dict[str, Any]) -> dict[str, Any]:
        if "error" in resp:
            return {
                "ok": False,
                "error_code": "mcp_rpc_error",
                "error": str(resp["error"]),
            }
        result = resp.get("result", {})
        if isinstance(result.get("structuredContent"), dict):
            return dict(result["structuredContent"])
        content = result.get("content", [])
        for item in content:
            if item.get("type") == "text" and isinstance(item.get("text"), str):
                try:
                    parsed = json.loads(item["text"])
                    if isinstance(parsed, dict):
                        return parsed
                except json.JSONDecodeError:
                    return {"ok": not result.get("isError", False), "text": item["text"]}
        return {"ok": not result.get("isError", False), "raw": result}

    def _restart_upstream(self) -> None:
        self.close()
        self._uia_cache.invalidate()
        self._restart_count += 1
        self._ensure_started()

    def call(self, tool_name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        args = dict(arguments or {})
        is_uia = tool_name == "win_gui_uia"
        is_mutating = _is_mutating_tool_call(tool_name, args)

        if is_uia:
            cached = self._uia_cache.get(args)
            if cached is not None:
                return cached
        elif is_mutating:
            self._uia_cache.invalidate()

        # Initial start errors (e.g. initialize failure) propagate directly without restart loop.
        self._ensure_started()

        parsed: dict[str, Any] | None = None
        for attempt in range(2):
            proc = self._proc
            if proc is None:
                self._ensure_started()
                proc = self._proc
            assert proc is not None
            try:
                resp = self._rpc(proc, "tools/call", {"name": tool_name, "arguments": args})
                parsed = self._parse_rpc_result(resp)
            except BaseException as exc:
                if attempt == 0 and self._restart_count < self._max_restarts and _is_restartable_error(exc):
                    self._restart_upstream()
                    continue
                raise
            if attempt == 0 and self._restart_count < self._max_restarts and _is_restartable_error(parsed):
                self._restart_upstream()
                continue
            break

        assert parsed is not None
        if is_uia and parsed.get("ok") is True:
            self._uia_cache.put(args, parsed)
        elif is_mutating:
            self._uia_cache.invalidate()
        return parsed

    def close(self) -> None:
        with self._init_lock:
            proc = self._proc
            self._proc = None
            self._initialized = False
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
        self._wake_pending_for_proc(proc, RuntimeError("StdioMcpBackend closed"))


class CoordinatedBackend:
    """Thread-safe GuiBackend wrapper enforcing ConcurrencyCoordinator leases per tool call."""

    def __init__(
        self,
        inner: GuiBackend,
        coordinator: ConcurrencyCoordinator | None = None,
        *,
        agent_id: str = "default",
        timeout_s: float | None = None,
        uia_cache_ttl_ms: float | None = None,
    ) -> None:
        self._inner = inner
        self.coordinator = coordinator or ConcurrencyCoordinator()
        self.agent_id = agent_id
        self._timeout_s = timeout_s
        if uia_cache_ttl_ms is None:
            effective_ttl = 0.0 if isinstance(inner, MockGuiBackend) else DEFAULT_UIA_CACHE_TTL_MS
        else:
            effective_ttl = float(uia_cache_ttl_ms)
        self._uia_cache = _UiaTtlCache(effective_ttl)

    def invalidate_uia_cache(self) -> None:
        self._uia_cache.invalidate()
        inner_inv = getattr(self._inner, "invalidate_uia_cache", None)
        if callable(inner_inv):
            inner_inv()

    def uia_cache_stats(self) -> dict[str, Any]:
        return self._uia_cache.stats()

    def call(self, tool_name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        args = dict(arguments or {})
        aid = str(args.get("agent_id", self.agent_id))
        is_uia = tool_name == "win_gui_uia"
        is_mutating = _is_mutating_tool_call(tool_name, args)
        with self.coordinator.acquire(tool_name, args, agent_id=aid, timeout_s=self._timeout_s):
            if is_uia:
                cached = self._uia_cache.get(args)
                if cached is not None:
                    return cached
            elif is_mutating:
                self._uia_cache.invalidate()
            resp = self._inner.call(tool_name, args)
            if is_uia and isinstance(resp, dict) and resp.get("ok") is True:
                self._uia_cache.put(args, resp)
            elif is_mutating:
                self._uia_cache.invalidate()
            return resp


class MockGuiBackend:
    """In-memory fake win-ssh-gui backend for deterministic unit tests."""

    def __init__(
        self,
        *,
        windows: list[dict[str, Any]] | None = None,
        active_window: dict[str, Any] | None = None,
        base_elements: list[dict[str, Any]] | None = None,
        menu_items: dict[str, list[dict[str, Any]]] | None = None,
        batch_response: dict[str, Any] | None = None,
        locked: bool = False,
        fail_on: dict[str, dict[str, Any]] | None = None,
        clipboard_text: str = "",
        clipboard_private: bool = False,
        uia_cache_ttl_ms: float = 0.0,
    ) -> None:
        self._state_lock = threading.Lock()
        self._uia_cache = _UiaTtlCache(uia_cache_ttl_ms)
        self.windows = list(windows or [])
        self.active_window = dict(active_window or (self.windows[0] if self.windows else {}))
        self.base_elements = list(base_elements or [])
        self.menu_items = dict(menu_items or {})
        self.batch_response = batch_response
        self.locked = locked
        self.fail_on = dict(fail_on or {})
        self.clipboard_text = str(clipboard_text)
        self.clipboard_private = bool(clipboard_private)
        self.open_menu: str | None = None
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def _screen(self) -> dict[str, Any]:
        scr: dict[str, Any] = {
            "width": 1920,
            "height": 1080,
            "active_window": self.active_window.get("title", ""),
            "active_process": self.active_window.get("process", ""),
            "active_pid": self.active_window.get("pid", 0),
            "active_maximized": self.active_window.get("maximized", False),
            "in_menu_mode": self.open_menu is not None,
            "in_popup_menu": self.open_menu is not None,
        }
        if self.active_window.get("hwnd") is not None:
            scr["active_hwnd"] = self.active_window["hwnd"]
        return scr

    def call(self, tool_name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        args = dict(arguments or {})
        if tool_name == "win_gui_uia" and tool_name not in self.fail_on:
            cached = self._uia_cache.get(args)
            if cached is not None:
                return cached
        elif _is_mutating_tool_call(tool_name, args):
            self._uia_cache.invalidate()
        with self._state_lock:
            self.calls.append((tool_name, args))

            if tool_name in self.fail_on:
                return dict(self.fail_on[tool_name])

            if tool_name == "win_gui_ping":
                return {"ok": True, "action": "ping", "version": "2.5.0", "locked": self.locked}

            if tool_name == "win_gui_status":
                return {
                    "ok": True,
                    "action": "status",
                    "locked": self.locked,
                    "version": "2.5.0",
                    "layout_hash": "a1b2c3d4e5f6",
                    "screen": self._screen(),
                    "windows": list(self.windows),
                }

            if tool_name == "win_gui_shot":
                return {
                    "ok": True,
                    "action": "shot",
                    "shot_rect": [0, 0, 1920, 1080],
                    "shot_size": [1280, 720],
                    "frame_hash": "0123456789abcdef",
                    "layout_hash": "a1b2c3d4e5f6",
                    "screen": self._screen(),
                }

            if tool_name == "win_gui_clipboard":
                mode = str(args.get("mode", "get")).lower()
                if mode == "get":
                    if self.clipboard_private:
                        return {
                            "ok": False,
                            "error_code": "clipboard_private",
                            "error": "Clipboard contains private password-manager format",
                        }
                    return {"ok": True, "action": "clipboard", "mode": "get", "text": self.clipboard_text}
                if mode == "set":
                    self.clipboard_text = str(args.get("text", ""))
                    return {"ok": True, "action": "clipboard", "mode": "set", "text": ""}
                return {"ok": False, "error_code": "invalid_argument", "error": f"Unknown clipboard mode: {mode}"}

            if tool_name == "win_gui_focus":
                query = str(args.get("query", "")).lower()
                for w in self.windows:
                    if query in w.get("process", "").lower() or query in w.get("title", "").lower():
                        self.active_window = dict(w)
                        return {
                            "ok": True,
                            "action": "focus",
                            "focused": dict(w),
                            "focused_verified": True,
                            "screen": self._screen(),
                        }
                return {"ok": False, "error_code": "window_not_found", "error": f"No match: {query}"}

            if tool_name == "win_gui_uia":
                elems = list(self.base_elements)
                if self.open_menu is not None:
                    elems = elems + list(self.menu_items.get(self.open_menu, []))
                resp = {
                    "ok": True,
                    "action": "uia",
                    "elements": elems,
                    "truncated": False,
                    "timed_out": False,
                    "uia_backend": "mock",
                    "screen": self._screen(),
                }
                self._uia_cache.put(args, resp)
                return resp

            if tool_name == "win_gui_click_uia":
                expect = normalize_process_name(str(args.get("expect_process", "")))
                cur = normalize_process_name(str(self.active_window.get("process", "")))
                if expect and expect.lower() != cur.lower():
                    return {
                        "ok": False,
                        "error_code": "wrong_target",
                        "error": f"Expected '{expect}', got '{cur}'",
                        "expected_process": expect,
                        "hit": {"process": cur, "title": self.active_window.get("title", "")},
                    }
                q = str(args.get("query", ""))
                for menu_name in self.menu_items:
                    if q.lower() == menu_name.lower() or q.lower() in menu_name.lower():
                        self.open_menu = menu_name
                        return {"ok": True, "action": "click_uia", "matched": {"name": menu_name}, "screen": self._screen()}
                return {"ok": False, "error_code": "element_not_found", "error": f"Element not found: {q}"}

            if tool_name == "win_gui_key":
                combo = str(args.get("combo", "")).lower()
                if combo in ("esc", "escape"):
                    self.open_menu = None
                elif combo.startswith("alt+") and len(combo) == 5:
                    key_ch = combo[-1]
                    for el in self.base_elements:
                        if el.get("role") == "MenuItem" and el.get("name", "").lower().startswith(key_ch):
                            if el.get("name") in self.menu_items:
                                self.open_menu = el["name"]
                                break
                return {"ok": True, "action": "key", "screen": self._screen()}

            if tool_name == "win_gui_type":
                return {
                    "ok": True,
                    "action": "type",
                    "typed_len": len(str(args.get("text", ""))),
                    "paste": bool(args.get("paste", False)),
                    "screen": self._screen(),
                }

            if tool_name == "win_gui_wait_for":
                return {"ok": True, "action": "wait_for", "matched": True, "elapsed_ms": 50, "screen": self._screen()}

            if tool_name == "win_gui_batch":
                if self.batch_response is not None:
                    return dict(self.batch_response)
                steps = args.get("steps", [])
                return {
                    "ok": True,
                    "action": "batch",
                    "steps_done": len(steps),
                    "completed_steps": len(steps),
                    "screen": self._screen(),
                }

            return {"ok": False, "error_code": "invalid_argument", "error": f"Unsupported mock tool: {tool_name}"}
