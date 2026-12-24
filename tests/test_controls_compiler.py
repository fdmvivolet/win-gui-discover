"""Unit tests for smart UIA control helpers and batch-to-macro compiler/optimizer."""

from __future__ import annotations

from typing import Any

from win_gui_discover.controls import (
    drag_uia,
    navigate_tree_path,
    scroll_into_view,
    select_file_dialog,
    select_items,
    wait_progress_done,
)
from win_gui_discover.macro_compiler import compile_batch_to_macro, optimize_macro


class _FakeControlBackend:
    def __init__(self, *, uia_seq: list[list[dict[str, Any]]] | None = None, elements: list[dict[str, Any]] | None = None) -> None:
        self.uia_seq = list(uia_seq or [])
        self.elements = list(elements or [])
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._uia_idx = 0

    def call(self, tool_name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        args = dict(arguments or {})
        self.calls.append((tool_name, args))
        if tool_name == "win_gui_status":
            return {
                "ok": True,
                "screen": {"width": 1200, "height": 800, "active_process": "Demo", "active_window": "Demo"},
                "windows": [{"process": "Demo", "title": "Demo", "rect": [0, 0, 1200, 800]}],
            }
        if tool_name == "win_gui_uia":
            if self.uia_seq:
                idx = min(self._uia_idx, len(self.uia_seq) - 1)
                self._uia_idx += 1
                return {"ok": True, "elements": self.uia_seq[idx]}
            return {"ok": True, "elements": self.elements}
        return {"ok": True, "action": tool_name}


def test_scroll_into_view_and_timeout():
    be = _FakeControlBackend(
        uia_seq=[
            [{"name": "Target", "role": "ListItem", "offscreen": True, "rect": [10, 900, 100, 20]}],
            [{"name": "Target", "role": "ListItem", "offscreen": False, "rect": [10, 300, 100, 20]}],
        ]
    )
    res = scroll_into_view(be, "Target", max_scrolls=5)
    assert res["ok"] is True
    assert res["scrolls"] == 1
    assert any(name == "win_gui_scroll" for name, _ in be.calls)

    be_miss = _FakeControlBackend(elements=[])
    r_miss = scroll_into_view(be_miss, "Ghost", max_scrolls=2)
    assert r_miss["ok"] is False and r_miss["error_code"] == "element_not_found"


def test_navigate_tree_path_and_select_file_dialog():
    elems = [
        {"name": "Project", "role": "TreeItem", "rect": [10, 20, 100, 20]},
        {"name": "Models", "role": "TreeItem", "rect": [30, 45, 100, 20]},
        {"name": "Main", "role": "TreeItem", "rect": [50, 70, 100, 20]},
    ]
    be = _FakeControlBackend(elements=elems)
    res = navigate_tree_path(be, "Project/Models/Main")
    assert res["ok"] is True
    assert res["visited"] == ["Project", "Models", "Main"]
    keys = [args["combo"] for name, args in be.calls if name == "win_gui_key"]
    assert keys == ["Right", "Right"]

    fd_elems = [
        {"name": "File name:", "automation_id": "1148", "role": "Edit", "rect": [100, 400, 300, 24]},
        {"name": "Open", "role": "Button", "rect": [420, 440, 80, 28]},
    ]
    be_fd = _FakeControlBackend(elements=fd_elems)
    r_fd = select_file_dialog(be_fd, r"C:\data\sample.wav", dialog_title="Open Audio")
    assert r_fd["ok"] is True
    assert r_fd["confirmed_via"] == "button:Open"
    type_calls = [args for name, args in be_fd.calls if name == "win_gui_type"]
    assert type_calls[0]["text"] == r"C:\data\sample.wav"
    assert type_calls[0]["press_enter"] is False


def test_drag_uia_and_select_items():
    elems = [
        {"name": "Track A", "role": "ListItem", "rect": [10, 10, 100, 30]},
        {"name": "Track B", "role": "ListItem", "rect": [10, 50, 100, 30]},
        {"name": "Track C", "role": "ListItem", "rect": [10, 90, 100, 30]},
    ]
    be = _FakeControlBackend(elements=elems)
    r_drag = drag_uia(be, "Track A", "Track C", offset=(5, -5))
    assert r_drag["ok"] is True
    assert r_drag["coords"] == [60, 25, 65, 100]

    be_ctrl = _FakeControlBackend(elements=elems)
    r_ctrl = select_items(be_ctrl, ["Track A", "Track C"], mode="ctrl")
    assert r_ctrl["ok"] is True
    clicks = [args for name, args in be_ctrl.calls if name == "win_gui_click"]
    assert clicks[0] == {"x": 60, "y": 25}
    assert clicks[1] == {"x": 60, "y": 105, "modifiers": ["ctrl"]}

    be_shift = _FakeControlBackend(elements=elems)
    r_shift = select_items(be_shift, ["Track A", "Track B", "Track C"], mode="shift")
    assert r_shift["ok"] is True
    assert r_shift["clicked"] == ["Track A", "Track C"]


def test_wait_progress_done_completes_and_times_out():
    be = _FakeControlBackend(
        uia_seq=[
            [{"name": "Exporting", "role": "ProgressBar", "value": 40, "maximum": 100}],
            [{"name": "Exporting", "role": "ProgressBar", "value": 100, "maximum": 100}],
        ]
    )
    t = [0.0]

    def clock() -> float:
        return t[0]

    def sleeper(dt: float) -> None:
        t[0] += dt

    res = wait_progress_done(be, timeout_ms=5000, poll_ms=100, clock=clock, sleep_fn=sleeper)
    assert res["ok"] is True
    assert res["saw_progress_bar"] is True
    assert res["polls"] == 2

    be_tmo = _FakeControlBackend(elements=[{"name": "Busy", "role": "ProgressBar", "value": 10, "maximum": 100}])
    t2 = [0.0]
    r_tmo = wait_progress_done(
        be_tmo,
        timeout_ms=200,
        poll_ms=100,
        clock=lambda: t2[0],
        sleep_fn=lambda dt: t2.__setitem__(0, t2[0] + dt),
    )
    assert r_tmo["ok"] is False and r_tmo["error_code"] == "wait_timeout"


def test_compile_batch_to_macro_and_optimize_macro():
    batch = [
        {"action": "click_uia", "query": "File", "expect_process": "Audacity"},
        {"action": "click_uia", "query": "Export Audio", "expect_process": "Audacity"},
        {"action": "set_value", "query": "Frequency", "value": "440"},
        {"action": "type", "text": r"C:\out\tone.wav", "press_enter": True},
        {"action": "click_uia", "query": "Delete Track"},
    ]
    macro = compile_batch_to_macro(batch, "export_tone", "Generate and export")
    assert "output_path" in macro["params"]
    assert "frequency_value" in macro["params"]
    assert macro["param_defaults"]["output_path"] == r"C:\out\tone.wav"
    assert macro["param_defaults"]["frequency_value"] == "440"
    assert macro["steps"][2]["value"] == "{{frequency_value}}"
    assert macro["steps"][3]["text"] == "{{output_path}}"

    profile = {
        "schema_version": "1.1",
        "process": "Audacity",
        "version": "3.7.0",
        "hotkeys": {
            "save_project": {"combo": "Ctrl+S", "menu_path": ["File", "Save"]},
            "delete_track": {"combo": "Shift+Delete", "destructive": True},
        },
        "menus": [
            {
                "name": "File",
                "items": [
                    {"name": "Export Audio...\tCtrl+Shift+E", "clean_name": "Export Audio", "shortcut": "Ctrl+Shift+E"},
                    {"name": "Delete All", "clean_name": "Delete All", "shortcut": "Ctrl+Alt+Delete", "destructive": True},
                ],
            }
        ],
    }
    opt = optimize_macro(macro, profile)
    # [File, Export Audio] replaced by Ctrl+Shift+E hotkey!
    assert opt["steps"][0]["action"] == "key"
    assert opt["steps"][0]["combo"] == "Ctrl+Shift+E"
    # Destructive "Delete Track" MUST NOT be replaced with a dangerous hotkey!
    assert opt["steps"][-1]["action"] == "click_uia"
    assert opt["steps"][-1]["query"] == "Delete Track"

    # Two-step [File, Save] sequence replaced by single Ctrl+S hotkey.
    save_macro = {"steps": [{"action": "click_uia", "query": "File"}, {"action": "click_uia", "query": "Save"}]}
    opt_save = optimize_macro(save_macro, profile)
    assert len(opt_save["steps"]) == 1
    assert opt_save["steps"][0]["combo"] == "Ctrl+S"
