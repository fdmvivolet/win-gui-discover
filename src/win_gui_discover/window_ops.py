"""Window focus/layout preservation, deterministic pinning, Per-Monitor DPI, and hardware kill-switch."""

from __future__ import annotations

import ctypes
import math
import os
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Sequence

# Windows virtual-key / message constants.
VK_CONTROL = 0x11
VK_MENU = 0x12  # Alt
VK_PAUSE = 0x13
KLF_ACTIVATE = 0x00000001
WM_INPUTLANGCHANGEREQUEST = 0x0050


class KillSwitchTriggeredError(RuntimeError):
    """Raised when HardwareKillSwitch detects Ctrl+Alt+Pause or a large user mouse jump."""

    def __init__(self, reason: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(reason)
        self.error_code = "kill_switch_triggered"
        self.reason = reason
        self.details = dict(details or {})


def _default_get_fg() -> int:
    if os.name != "nt":
        return 0
    try:
        return int(ctypes.windll.user32.GetForegroundWindow() or 0)
    except Exception:
        return 0


def _default_set_fg(hwnd: int) -> bool:
    if os.name != "nt" or not hwnd:
        return False
    try:
        return bool(ctypes.windll.user32.SetForegroundWindow(int(hwnd)))
    except Exception:
        return False


@contextmanager
def preserve_user_focus(
    get_fg: Callable[[], int] | None = None,
    set_fg: Callable[[int], Any] | None = None,
) -> Iterator[int]:
    """Save the user's current foreground HWND and restore it in finally (#43)."""
    getter = get_fg or _default_get_fg
    setter = set_fg or _default_set_fg
    try:
        saved_hwnd = int(getter() or 0)
    except Exception:
        saved_hwnd = 0
    try:
        yield saved_hwnd
    finally:
        if saved_hwnd:
            try:
                setter(saved_hwnd)
            except Exception:
                pass


def _default_get_layout() -> int:
    if os.name != "nt":
        return 0
    try:
        return int(ctypes.windll.user32.GetKeyboardLayout(0) or 0)
    except Exception:
        return 0


def _default_load_layout(layout_id: str) -> int:
    if os.name != "nt":
        return 0
    try:
        return int(ctypes.windll.user32.LoadKeyboardLayoutW(str(layout_id), KLF_ACTIVATE) or 0)
    except Exception:
        return 0


def _default_post_input_lang(hwnd: int, hkl: int) -> bool:
    if os.name != "nt" or not hwnd or not hkl:
        return False
    try:
        return bool(ctypes.windll.user32.PostMessageW(int(hwnd), WM_INPUTLANGCHANGEREQUEST, 0, int(hkl)))
    except Exception:
        return False


@contextmanager
def ensure_keyboard_layout(
    layout: str = "00000409",
    *,
    target_hwnd: int | None = None,
    get_layout: Callable[[], int] | None = None,
    load_layout: Callable[[str], int] | None = None,
    post_msg: Callable[[int, int], Any] | None = None,
    get_fg: Callable[[], int] | None = None,
) -> Iterator[dict[str, Any]]:
    """Temporarily switch active keyboard layout (default en-US 00000409) and restore in finally (#44)."""
    getter = get_layout or _default_get_layout
    loader = load_layout or _default_load_layout
    poster = post_msg or _default_post_input_lang
    fg_fn = get_fg or _default_get_fg

    try:
        original_hkl = int(getter() or 0)
    except Exception:
        original_hkl = 0
    hwnd = int(target_hwnd) if target_hwnd is not None else int(fg_fn() or 0)
    try:
        new_hkl = int(loader(layout) or 0)
    except Exception:
        new_hkl = 0
    if hwnd and new_hkl:
        try:
            poster(hwnd, new_hkl)
        except Exception:
            pass
    info: dict[str, Any] = {
        "requested_layout": str(layout),
        "original_hkl": original_hkl,
        "active_hkl": new_hkl,
        "hwnd": hwnd,
    }
    try:
        yield info
    finally:
        if original_hkl:
            restore_id = f"{original_hkl & 0xFFFF:08X}"
            try:
                loader(restore_id)
            except Exception:
                pass
            if hwnd:
                try:
                    poster(hwnd, original_hkl)
                except Exception:
                    pass


def _default_move_window(hwnd: int, left: int, top: int, width: int, height: int, repaint: bool) -> bool:
    if os.name != "nt" or not hwnd:
        return False
    try:
        return bool(ctypes.windll.user32.MoveWindow(int(hwnd), int(left), int(top), int(width), int(height), bool(repaint)))
    except Exception:
        return False


def pin_window(
    hwnd: int,
    left: int,
    top: int,
    width: int,
    height: int,
    *,
    move_fn: Callable[[int, int, int, int, int, bool], bool] | None = None,
    repaint: bool = True,
) -> dict[str, Any]:
    """Deterministically position and resize a window via MoveWindow (#45)."""
    w, h = int(width), int(height)
    if w <= 0 or h <= 0:
        return {"ok": False, "error_code": "invalid_argument", "error": "width and height must be positive"}
    if not hwnd:
        return {"ok": False, "error_code": "invalid_argument", "error": "hwnd must be non-zero"}
    mover = move_fn or _default_move_window
    ok = bool(mover(int(hwnd), int(left), int(top), w, h, bool(repaint)))
    return {
        "ok": ok,
        "hwnd": int(hwnd),
        "rect": [int(left), int(top), w, h],
        **({} if ok else {"error_code": "move_window_failed", "error": f"MoveWindow failed for hwnd={hwnd}"}),
    }


def get_window_dpi_scale(
    hwnd: int,
    *,
    dpi_fn: Callable[[int], int] | None = None,
) -> float:
    """Return Per-Monitor DPI scale factor for hwnd (GetDpiForWindow / 96.0; fallback 1.0) (#48)."""
    try:
        if dpi_fn is not None:
            dpi = int(dpi_fn(int(hwnd)) or 0)
        elif os.name == "nt" and hwnd:
            dpi = int(ctypes.windll.user32.GetDpiForWindow(int(hwnd)) or 0)
        else:
            dpi = 0
    except Exception:
        return 1.0
    if dpi <= 0:
        return 1.0
    return round(dpi / 96.0, 4)


def logical_to_physical(x: float, y: float, scale: float) -> tuple[int, int]:
    """Convert logical DIP coordinates to physical pixels using DPI scale (#48)."""
    s = float(scale)
    if s <= 0:
        raise ValueError("scale must be > 0")
    return (int(round(float(x) * s)), int(round(float(y) * s)))


def physical_to_logical(x: float, y: float, scale: float) -> tuple[float, float]:
    """Convert physical pixels to logical DIP coordinates using DPI scale (#48)."""
    s = float(scale)
    if s <= 0:
        raise ValueError("scale must be > 0")
    return (float(x) / s, float(y) / s)


def scale_rect(rect: Sequence[float], scale: float) -> list[int]:
    """Scale a 4-element [x, y, width, height] rectangle by DPI factor (#48)."""
    if len(rect) != 4:
        raise ValueError("rect must have 4 elements [x, y, width, height]")
    s = float(scale)
    if s <= 0:
        raise ValueError("scale must be > 0")
    return [int(round(float(v) * s)) for v in rect]


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def _default_key_pressed(vk: int) -> bool:
    if os.name != "nt":
        return False
    try:
        return bool(ctypes.windll.user32.GetAsyncKeyState(int(vk)) & 0x8000)
    except Exception:
        return False


def _default_cursor_pos() -> tuple[int, int] | None:
    if os.name != "nt":
        return None
    try:
        pt = _POINT()
        if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
            return (int(pt.x), int(pt.y))
    except Exception:
        pass
    return None


class HardwareKillSwitch:
    """Detect Ctrl+Alt+Pause or sudden user mouse jump (> mouse_jump_px) (#53)."""

    def __init__(
        self,
        mouse_jump_px: float = 150.0,
        *,
        key_state_fn: Callable[[int], bool] | None = None,
        cursor_pos_fn: Callable[[], tuple[int, int] | None] | None = None,
    ) -> None:
        self.mouse_jump_px = max(1.0, float(mouse_jump_px))
        self._key_state_fn = key_state_fn or _default_key_pressed
        self._cursor_pos_fn = cursor_pos_fn or _default_cursor_pos
        self._last_pos: tuple[int, int] | None = None

    def arm(self, pos: tuple[int, int] | None = None) -> tuple[int, int] | None:
        """Record the baseline cursor position before automation begins."""
        self._last_pos = pos if pos is not None else self._cursor_pos_fn()
        return self._last_pos

    def reset_baseline(self, pos: tuple[int, int] | None = None) -> None:
        """Update baseline cursor position after an intentional scripted move."""
        self._last_pos = pos if pos is not None else self._cursor_pos_fn()

    def check(self) -> dict[str, Any] | None:
        """Return None if clear, or a structured kill_switch_triggered dict."""
        try:
            hotkey_down = (
                bool(self._key_state_fn(VK_CONTROL))
                and bool(self._key_state_fn(VK_MENU))
                and bool(self._key_state_fn(VK_PAUSE))
            )
        except Exception:
            hotkey_down = False
        if hotkey_down:
            return {
                "triggered": True,
                "error_code": "kill_switch_triggered",
                "reason": "Ctrl+Alt+Pause kill-switch hotkey pressed",
            }

        try:
            cur = self._cursor_pos_fn()
        except Exception:
            cur = None
        if cur is not None:
            if self._last_pos is not None:
                dx = cur[0] - self._last_pos[0]
                dy = cur[1] - self._last_pos[1]
                dist = math.hypot(dx, dy)
                if dist > self.mouse_jump_px:
                    return {
                        "triggered": True,
                        "error_code": "kill_switch_triggered",
                        "reason": f"User mouse jumped {dist:.1f}px (> {self.mouse_jump_px:.1f}px)",
                        "distance_px": round(dist, 2),
                        "from_pos": list(self._last_pos),
                        "to_pos": list(cur),
                    }
            self._last_pos = cur
        return None

    def assert_clear(self) -> None:
        """Raise KillSwitchTriggeredError if the kill-switch has fired."""
        hit = self.check()
        if hit is not None:
            raise KillSwitchTriggeredError(hit["reason"], details=hit)
