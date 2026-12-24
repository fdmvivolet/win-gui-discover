"""Deterministic profile-driven mock GUI backend for CI testing (Idea #84)."""

from __future__ import annotations

import copy
import hashlib
import re
import threading
from typing import Any

from .models import normalize_process_name


def _clean_label(text: str) -> str:
    return re.sub(r"[\u2026.]+$", "", (text or "").replace("&", "")).strip()


class ProfileMockBackend:
    """In-memory GuiBackend simulator backed by an app_profile.json dict (zero Windows GUI required)."""

    def __init__(
        self,
        profile: dict[str, Any],
        *,
        locked: bool = False,
        clipboard_text: str = "",
        layout_hash: str = "mock-layout-0001",
    ) -> None:
        self._lock = threading.Lock()
        self.profile = copy.deepcopy(profile)
        self.process = str(profile.get("process") or "MockApp")
        self.version = str(profile.get("version") or "1.0")
        self.locked = bool(locked)
        self.clipboard_text = str(clipboard_text)
        self.layout_hash = str(layout_hash)

        raw_windows = profile.get("windows") or []
        self.windows: list[dict[str, Any]] = []
        for i, win in enumerate(raw_windows):
            if not isinstance(win, dict):
                continue
            self.windows.append(
                {
                    "process": str(win.get("process") or self.process),
                    "pid": int(win.get("pid") or (1000 + i)),
                    "hwnd": int(win.get("hwnd") or (10001 + i)),
                    "title": str(win.get("title") or win.get("title_pattern") or f"{self.process} - Mock"),
                    "rect": list(win.get("rect") or [0, 0, 1280, 720]),
                    "maximized": bool(win.get("maximized", False)),
                }
            )
        if not self.windows:
            self.windows.append(
                {
                    "process": self.process,
                    "pid": 1000,
                    "hwnd": 10001,
                    "title": f"{self.process} - Mock",
                    "rect": [0, 0, 1280, 720],
                    "maximized": False,
                }
            )

        self.active_window: dict[str, Any] = dict(self.windows[0])
        self.open_menu: str | None = None
        self.last_typed: str = ""
        self.last_key: str = ""
        self.values: dict[str, str] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._mutation_seq = 0

    def _screen(self) -> dict[str, Any]:
        return {
            "width": 1920,
            "height": 1080,
            "active_window": self.active_window.get("title", ""),
            "active_process": self.active_window.get("process", ""),
            "active_pid": self.active_window.get("pid", 0),
            "active_hwnd": self.active_window.get("hwnd", 0),
            "active_maximized": bool(self.active_window.get("maximized", False)),
            "in_menu_mode": self.open_menu is not None,
            "in_popup_menu": self.open_menu is not None,
        }

    def _build_elements(self) -> list[dict[str, Any]]:
        elements: list[dict[str, Any]] = []
        idx = 1
        for menu in self.profile.get("menus") or []:
            if not isinstance(menu, dict):
                continue
            m_name = str(menu.get("clean_name") or _clean_label(str(menu.get("name", ""))))
            elements.append(
                {
                    "index": idx,
                    "role": "MenuItem",
                    "name": m_name,
                    "automation_id": str(menu.get("automation_id") or f"menu_{m_name.lower()}"),
                    "rect": list(menu.get("rect") or [idx * 48, 28, 44, 22]),
                    "enabled": True,
                }
            )
            idx += 1
            if self.open_menu and m_name.lower() == self.open_menu.lower():
                for item in menu.get("items") or []:
                    if not isinstance(item, dict):
                        continue
                    iname = str(item.get("clean_name") or _clean_label(str(item.get("name", ""))))
                    elements.append(
                        {
                            "index": idx,
                            "role": str(item.get("role") or "MenuItem"),
                            "name": iname,
                            "automation_id": str(item.get("automation_id") or ""),
                            "accelerator_key": str(item.get("accelerator_key") or item.get("shortcut") or ""),
                            "rect": list(item.get("rect") or [48, 50 + idx * 20, 180, 20]),
                            "enabled": bool(item.get("enabled", True)),
                        }
                    )
                    idx += 1

        for ctrl in self.profile.get("controls") or []:
            if not isinstance(ctrl, dict):
                continue
            cname = str(ctrl.get("name") or ctrl.get("id") or "")
            aid = str(ctrl.get("automation_id") or ctrl.get("id") or "")
            el: dict[str, Any] = {
                "index": idx,
                "role": str(ctrl.get("role") or "Button"),
                "name": cname,
                "automation_id": aid,
                "rect": list(ctrl.get("rect") or [20, 80 + idx * 24, 120, 24]),
                "enabled": bool(ctrl.get("enabled", True)),
            }
            if aid in self.values:
                el["value"] = self.values[aid]
            elif cname in self.values:
                el["value"] = self.values[cname]
            elif "value" in ctrl:
                el["value"] = ctrl["value"]
            elements.append(el)
            idx += 1
        return elements

    def _find_top_menu_name(self, query: str) -> str | None:
        q = _clean_label(query).lower()
        for menu in self.profile.get("menus") or []:
            if not isinstance(menu, dict):
                continue
            m_name = str(menu.get("clean_name") or _clean_label(str(menu.get("name", ""))))
            if q and q == m_name.lower():
                return m_name
        return None

    def _frame_hash(self) -> str:
        raw = f"{self.active_window.get('hwnd')}|{self.active_window.get('title')}|{self.open_menu}|{self.last_typed}|{self._mutation_seq}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def _dispatch_locked(self, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        if tool_name == "win_gui_ping":
            return {"ok": True, "action": "ping", "version": self.version, "locked": self.locked}

        if tool_name == "win_gui_status":
            return {
                "ok": True,
                "action": "status",
                "version": self.version,
                "locked": self.locked,
                "layout_hash": self.layout_hash,
                "screen": self._screen(),
                "windows": [dict(w) for w in self.windows],
            }

        if tool_name == "win_gui_shot":
            return {
                "ok": True,
                "action": "shot",
                "shot_rect": list(self.active_window.get("rect") or [0, 0, 1280, 720]),
                "shot_size": [1280, 720],
                "frame_hash": self._frame_hash(),
                "layout_hash": self.layout_hash,
                "screen": self._screen(),
            }

        if tool_name == "win_gui_uia":
            return {
                "ok": True,
                "action": "uia",
                "elements": self._build_elements(),
                "truncated": False,
                "timed_out": False,
                "uia_backend": "profile_mock",
                "screen": self._screen(),
            }

        if tool_name == "win_gui_focus":
            hwnd = args.get("hwnd")
            proc_q = normalize_process_name(str(args.get("process") or "")).lower()
            query = str(args.get("query") or "").lower()
            title_re = str(args.get("title_regex") or "")
            for w in self.windows:
                if hwnd is not None and int(w.get("hwnd", -1)) == int(hwnd):
                    self.active_window = dict(w)
                    self._mutation_seq += 1
                    return {"ok": True, "action": "focus", "focused": dict(w), "focused_verified": True, "screen": self._screen()}
                if proc_q and normalize_process_name(str(w.get("process", ""))).lower() == proc_q:
                    self.active_window = dict(w)
                    self._mutation_seq += 1
                    return {"ok": True, "action": "focus", "focused": dict(w), "focused_verified": True, "screen": self._screen()}
                if title_re and re.search(title_re, str(w.get("title", "")), flags=re.IGNORECASE):
                    self.active_window = dict(w)
                    self._mutation_seq += 1
                    return {"ok": True, "action": "focus", "focused": dict(w), "focused_verified": True, "screen": self._screen()}
                if query and (query in str(w.get("process", "")).lower() or query in str(w.get("title", "")).lower()):
                    self.active_window = dict(w)
                    self._mutation_seq += 1
                    return {"ok": True, "action": "focus", "focused": dict(w), "focused_verified": True, "screen": self._screen()}
            return {"ok": False, "error_code": "window_not_found", "error": f"No window matched {args}"}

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
            query = str(args.get("query") or args.get("name") or args.get("automation_id") or "").strip()
            q_clean = _clean_label(query).lower()
            elements = self._build_elements()
            match = None
            for el in elements:
                if q_clean and (
                    el["name"].lower() == q_clean
                    or el["automation_id"].lower() == query.lower()
                ):
                    match = el
                    break
            if match is None and q_clean:
                for el in elements:
                    if q_clean in el["name"].lower() or q_clean in el["automation_id"].lower():
                        match = el
                        break
            if match is None:
                return {"ok": False, "error_code": "element_not_found", "error": f"Element not found: {query}"}
            top_menu = self._find_top_menu_name(match["name"])
            if top_menu is not None and match["role"] == "MenuItem":
                self.open_menu = top_menu
            elif self.open_menu is not None and match["role"] == "MenuItem":
                self.open_menu = None
            self._mutation_seq += 1
            return {"ok": True, "action": "click_uia", "matched": dict(match), "screen": self._screen()}

        if tool_name == "win_gui_click":
            expect = normalize_process_name(str(args.get("expect_process", "")))
            cur = normalize_process_name(str(self.active_window.get("process", "")))
            if expect and expect.lower() != cur.lower():
                return {"ok": False, "error_code": "wrong_target", "error": f"Expected '{expect}', got '{cur}'"}
            self._mutation_seq += 1
            return {"ok": True, "action": "click", "x": args.get("x", 0), "y": args.get("y", 0), "screen": self._screen()}

        if tool_name == "win_gui_key":
            combo = str(args.get("combo", "")).strip()
            low = combo.lower()
            self.last_key = combo
            if low in ("esc", "escape"):
                self.open_menu = None
            elif low.startswith("alt+") and len(low) == 5:
                key_ch = low[-1]
                for menu in self.profile.get("menus") or []:
                    if not isinstance(menu, dict):
                        continue
                    m_name = str(menu.get("clean_name") or _clean_label(str(menu.get("name", ""))))
                    if m_name.lower().startswith(key_ch):
                        self.open_menu = m_name
                        break
            self._mutation_seq += 1
            return {"ok": True, "action": "key", "combo": combo, "screen": self._screen()}

        if tool_name == "win_gui_type":
            text = str(args.get("text", ""))
            self.last_typed = text
            self._mutation_seq += 1
            return {"ok": True, "action": "type", "typed_len": len(text), "paste": bool(args.get("paste", False)), "screen": self._screen()}

        if tool_name == "win_gui_clipboard":
            mode = str(args.get("mode", "get")).lower()
            if mode == "get":
                return {"ok": True, "action": "clipboard", "mode": "get", "text": self.clipboard_text}
            if mode == "set":
                self.clipboard_text = str(args.get("text", ""))
                self._mutation_seq += 1
                return {"ok": True, "action": "clipboard", "mode": "set", "text": ""}
            return {"ok": False, "error_code": "invalid_argument", "error": f"Unknown clipboard mode: {mode}"}

        if tool_name == "win_gui_wait_for":
            active_q = str(args.get("active_window") or "").strip().lower()
            if active_q:
                cur_title = str(self.active_window.get("title", "")).lower()
                cur_proc = str(self.active_window.get("process", "")).lower()
                if active_q not in cur_title and active_q not in cur_proc:
                    return {
                        "ok": False,
                        "error_code": "wait_timeout",
                        "error": f"active_window {active_q!r} did not match {self.active_window.get('title', '')!r}",
                        "matched": False,
                    }
            elem_q = str(args.get("element") or "").strip().lower()
            if elem_q:
                if not any(elem_q in el["name"].lower() or elem_q in el["automation_id"].lower() for el in self._build_elements()):
                    return {
                        "ok": False,
                        "error_code": "wait_timeout",
                        "error": f"element {elem_q!r} not found",
                        "matched": False,
                    }
            return {"ok": True, "action": "wait_for", "matched": True, "elapsed_ms": 1, "screen": self._screen()}

        if tool_name == "win_gui_batch":
            steps = args.get("steps")
            if not isinstance(steps, list):
                return {"ok": False, "error_code": "invalid_argument", "error": "steps must be a list"}
            results: list[dict[str, Any]] = []
            for idx, step in enumerate(steps):
                if not isinstance(step, dict):
                    return {"ok": False, "error_code": "invalid_argument", "error": f"step {idx} must be an object"}
                action = str(step.get("action", "")).strip().lower()
                if action == "sleep":
                    results.append({"ok": True, "action": "sleep", "ms": int(step.get("ms", 0) or 0)})
                    continue
                if action in ("scroll", "drag"):
                    self._mutation_seq += 1
                    results.append({"ok": True, "action": action})
                    continue
                sub_res = self._dispatch_locked(f"win_gui_{action}", step)
                results.append(sub_res)
                if not sub_res.get("ok"):
                    return {
                        "ok": False,
                        "action": "batch",
                        "error_code": sub_res.get("error_code", "step_failed"),
                        "error": sub_res.get("error", f"step {idx} failed"),
                        "failed_step_index": idx,
                        "completed_steps": idx,
                        "steps_done": idx,
                        "results": results,
                        "screen": self._screen(),
                    }
            return {
                "ok": True,
                "action": "batch",
                "steps_done": len(steps),
                "completed_steps": len(steps),
                "results": results,
                "screen": self._screen(),
            }

        return {"ok": False, "error_code": "invalid_argument", "error": f"Unsupported mock tool: {tool_name}"}

    def call(self, tool_name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        args = dict(arguments or {})
        with self._lock:
            self.calls.append((tool_name, args))
            return self._dispatch_locked(tool_name, args)
