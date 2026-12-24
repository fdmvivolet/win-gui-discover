"""Unit tests for window_ops (focus/layout/pin/DPI/kill-switch) and UIA patterns/tables."""

from __future__ import annotations

from typing import Any

import pytest

from win_gui_discover.controls import invoke_uia_pattern, read_table_grid
from win_gui_discover.window_ops import (
    HardwareKillSwitch,
    KillSwitchTriggeredError,
    VK_CONTROL,
    VK_MENU,
    VK_PAUSE,
    ensure_keyboard_layout,
    get_window_dpi_scale,
    logical_to_physical,
    physical_to_logical,
    pin_window,
    preserve_user_focus,
    scale_rect,
)


def test_preserve_user_focus_restores_on_normal_and_error():
    events: list[tuple[str, int]] = []
    with preserve_user_focus(get_fg=lambda: 1234, set_fg=lambda h: events.append(("set", h))):
        events.append(("work", 0))
    assert events == [("work", 0), ("set", 1234)]

    # Restore still runs if body raises and ignores restore failures.
    restored: list[int] = []

    def boom_set(h: int) -> None:
        restored.append(h)
        raise OSError("denied")

    with pytest.raises(RuntimeError, match="inner"):
        with preserve_user_focus(get_fg=lambda: 5678, set_fg=boom_set):
            raise RuntimeError("inner")
    assert restored == [5678]


def test_ensure_keyboard_layout_switches_and_restores():
    loaded: list[str] = []
    posted: list[tuple[int, int]] = []

    def fake_load(layout_id: str) -> int:
        loaded.append(layout_id)
        return 0x04090409 if layout_id == "00000409" else 0x04190419

    with ensure_keyboard_layout(
        "00000409",
        target_hwnd=42,
        get_layout=lambda: 0x04190419,
        load_layout=fake_load,
        post_msg=lambda hwnd, hkl: posted.append((hwnd, hkl)),
    ) as info:
        assert info["original_hkl"] == 0x04190419
        assert info["active_hkl"] == 0x04090409
    assert loaded == ["00000409", "00000419"]
    assert posted == [(42, 0x04090409), (42, 0x04190419)]


def test_pin_window_and_dpi_scaling():
    calls: list[tuple] = []
    res = pin_window(99, 10, 20, 1280, 720, move_fn=lambda *a: (calls.append(a), True)[1])
    assert res == {"ok": True, "hwnd": 99, "rect": [10, 20, 1280, 720]}
    assert calls == [(99, 10, 20, 1280, 720, True)]

    assert pin_window(99, 0, 0, 0, 100)["ok"] is False

    scale = get_window_dpi_scale(99, dpi_fn=lambda _h: 144)
    assert scale == 1.5
    assert get_window_dpi_scale(99, dpi_fn=lambda _h: 0) == 1.0
    assert logical_to_physical(100, 200, 1.5) == (150, 300)
    assert physical_to_logical(150, 300, 1.5) == (100.0, 200.0)
    assert scale_rect([10, 20, 100, 50], 1.5) == [15, 30, 150, 75]


def test_hardware_kill_switch_hotkey_and_mouse_jump():
    pressed: set[int] = set()
    pos = [(100, 100)]
    ks = HardwareKillSwitch(
        mouse_jump_px=150,
        key_state_fn=lambda vk: vk in pressed,
        cursor_pos_fn=lambda: pos[0],
    )
    ks.arm()
    assert ks.check() is None
    # Small move allowed.
    pos[0] = (150, 140)
    assert ks.check() is None
    # Large user mouse jump triggers kill switch.
    pos[0] = (400, 400)
    hit = ks.check()
    assert hit is not None and hit["error_code"] == "kill_switch_triggered"
    # Reset baseline clears jump.
    ks.reset_baseline()
    assert ks.check() is None
    # Ctrl+Alt+Pause raises via assert_clear().
    pressed.update({VK_CONTROL, VK_MENU, VK_PAUSE})
    with pytest.raises(KillSwitchTriggeredError) as exc_info:
        ks.assert_clear()
    assert exc_info.value.error_code == "kill_switch_triggered"


class _PatternBackend:
    def __init__(self, elements: list[dict[str, Any]], *, native_ok: bool = False) -> None:
        self.elements = elements
        self.native_ok = native_ok
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def call(self, tool_name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        args = dict(arguments or {})
        self.calls.append((tool_name, args))
        if tool_name == "win_gui_invoke_pattern":
            return {"ok": self.native_ok, "value": args.get("value")}
        if tool_name == "win_gui_set_value":
            return {"ok": False, "error_code": "unsupported"}
        if tool_name == "win_gui_uia":
            return {"ok": True, "elements": self.elements}
        return {"ok": True}


def test_invoke_uia_pattern_and_read_table_grid():
    elems = [
        {"name": "Apply", "role": "Button", "rect": [10, 10, 60, 24]},
        {"name": "Volume", "role": "Slider", "rect": [10, 50, 120, 24]},
        {"name": "NodeA", "role": "TreeItem", "rect": [10, 90, 80, 20]},
    ]
    be_nat = _PatternBackend(elems, native_ok=True)
    assert invoke_uia_pattern(be_nat, "Apply", "Invoke")["method"] == "native"

    be_fb = _PatternBackend(elems, native_ok=False)
    r_tog = invoke_uia_pattern(be_fb, "Apply", "Toggle")
    assert r_tog["ok"] is True and r_tog["method"] == "fallback_click"
    r_rng = invoke_uia_pattern(be_fb, "Volume", "RangeValue", value=75)
    assert r_rng["ok"] is True and r_rng["method"] == "fallback_type"
    r_exp = invoke_uia_pattern(be_fb, "NodeA", "ExpandCollapse", value="expand")
    assert r_exp["ok"] is True and r_exp["value"] == "expand"
    assert invoke_uia_pattern(be_fb, "Apply", "Bogus")["error_code"] == "invalid_argument"

    table_elems = [
        {"name": "Tracks", "role": "Table", "automation_id": "tbl1", "rect": [0, 0, 500, 300]},
        {"name": "Name", "role": "HeaderItem", "rect": [10, 10, 100, 20]},
        {"name": "Duration", "role": "HeaderItem", "rect": [120, 10, 100, 20]},
        {"name": "Vocal", "role": "Cell", "parent_id": "r1", "rect": [10, 40, 100, 20]},
        {"name": "12.5s", "role": "Cell", "parent_id": "r1", "rect": [120, 40, 100, 20]},
        {"name": "Drums", "role": "Cell", "parent_id": "r2", "rect": [10, 70, 100, 20]},
        {"name": "08.0s", "role": "Cell", "parent_id": "r2", "rect": [120, 70, 100, 20]},
    ]
    grid = read_table_grid(_PatternBackend(table_elems), table_selector="Tracks")
    assert grid["ok"] is True
    assert grid["headers"] == ["Name", "Duration"]
    assert grid["row_count"] == 2
    assert grid["rows"] == [
        {"Name": "Vocal", "Duration": "12.5s"},
        {"Name": "Drums", "Duration": "08.0s"},
    ]
