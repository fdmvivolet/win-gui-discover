"""Unit tests for destructive deny-list and untrusted text sanitization."""

from __future__ import annotations

import pytest

from win_gui_discover.safety import (
    AppPolicy,
    StuckLoopDetector,
    check_dangerous_hotkey,
    check_destructive_label,
    check_observe_only,
    check_window_bounds,
    redact_user_path,
    sanitize_untrusted_text,
)


@pytest.mark.parametrize(
    "label",
    [
        "Delete",
        "&Delete...",
        "Delete File\tDel",
        "Remove Account",
        "Format",
        "Format Disk...",
        "Send",
        "Pay Now",
        "Discard changes",
        "Don't Save",
        "Exit\tAlt+F4",
        "Quit",
        "Sign out",
        "Shut down",
        "Factory Reset",
        "Удалить",
        "Удаление элемента...",
        "Форматировать",
        "Отправить",
        "Оплатить",
        "Выход\tAlt+F4",
        "Не сохранять",
    ],
)
def test_destructive_labels_blocked(label):
    verdict = check_destructive_label(label)
    assert verdict.destructive is True
    assert verdict.reason
    assert verdict.matched_rule


@pytest.mark.parametrize(
    "label",
    [
        "File",
        "&File",
        "Edit",
        "View",
        "Help",
        "Open...\tCtrl+O",
        "Save As...\tCtrl+Shift+S",
        "Find Next\tF3",
        "Replace...\tCtrl+H",
        "Word Wrap",
        "Zoom In\tCtrl++",
        "Status Bar",
        "Файл",
        "Правка",
        "Вид",
        "Открыть...\tCtrl+O",
        "Найти далее",
    ],
)
def test_safe_labels_allowed(label):
    assert check_destructive_label(label).destructive is False


def test_allow_labels_and_extra_deny_patterns():
    # Classic Notepad has a top-level "Format" menu (Word Wrap / Font).
    assert check_destructive_label("Format").destructive is True
    assert check_destructive_label("Format", allow_labels=["Format"]).destructive is False

    custom = check_destructive_label("Archive All", extra_deny_patterns=[r"archive\s+all"])
    assert custom.destructive is True
    assert custom.matched_rule == "custom_0"


@pytest.mark.parametrize("combo", ["Alt+F4", "alt + f4", "Shift+Delete", "Shift+Del", "Ctrl+Alt+Delete", "Ctrl+Q"])
def test_dangerous_hotkeys_detected(combo):
    assert check_dangerous_hotkey(combo).destructive is True


@pytest.mark.parametrize("combo", ["Ctrl+O", "Ctrl+S", "F5", "F7", "Ctrl+Shift+S", "Esc"])
def test_safe_hotkeys_allowed(combo):
    assert check_dangerous_hotkey(combo).destructive is False


def test_sanitize_untrusted_text():
    raw = "Hello\x00\x1bWorld\x07\tTab"
    assert sanitize_untrusted_text(raw) == "HelloWorld\tTab"
    assert len(sanitize_untrusted_text("x" * 1000, max_len=50)) == 50


def test_redact_user_path():
    assert redact_user_path(r"C:\Users\alice\AppData\Local\Programs\Code.exe") == r"%USERPROFILE%\AppData\Local\Programs\Code.exe"
    assert redact_user_path("D:/Users/bob/bin/app.exe") == "%USERPROFILE%/bin/app.exe"
    assert redact_user_path("/Users/carol/Applications/App") == "~/Applications/App"
    assert redact_user_path("/home/dave/.local/bin/tool") == "~/.local/bin/tool"
    assert redact_user_path(r"C:\Program Files\WindowsApps\Notepad.exe") == r"C:\Program Files\WindowsApps\Notepad.exe"
    assert redact_user_path("") == ""


def test_app_policy_allow_and_deny():
    pol = AppPolicy.from_dict(
        {
            "allow_processes": ["note*", "audacity"],
            "deny_processes": ["notepad"],
            "deny_actions": ["api_cli"],
            "deny_actions_by_process": {"audacity": ["drag"]},
        }
    )
    # Deny wins over allow.
    assert pol.check("Notepad.exe", "click").allowed is False
    assert pol.check("Notepad.exe", "click").error_code == "policy_denied"
    # Non-allowlisted process blocked.
    assert pol.check("cmd.exe", "click").allowed is False
    # Allowlisted process + safe action allowed; denied action blocked.
    assert pol.check("Audacity.exe", "click_uia").allowed is True
    assert pol.check("Audacity.exe", "win_gui_drag").allowed is False
    assert pol.check("Audacity.exe", "api_cli").allowed is False


def test_observe_only_guard():
    assert check_observe_only("ping").allowed is True
    assert check_observe_only("win_gui_status").allowed is True
    assert check_observe_only("shot").allowed is True
    assert check_observe_only("uia").allowed is True
    assert check_observe_only("wait_for").allowed is True
    assert check_observe_only("clipboard", {"mode": "get"}).allowed is True

    for act, step in [
        ("click", None),
        ("win_gui_type", None),
        ("key", None),
        ("set_value", None),
        ("clipboard", {"mode": "set"}),
    ]:
        verdict = check_observe_only(act, step, observe_only=True)
        assert verdict.allowed is False and verdict.error_code == "observe_only"

    pol = AppPolicy(observe_only=True)
    assert pol.check("Audacity", "click").error_code == "observe_only"
    assert pol.check("Audacity", "uia").allowed is True


def test_check_window_bounds():
    rect = [100, 50, 800, 600]
    assert check_window_bounds(100, 50, rect).inside is True
    assert check_window_bounds(899, 649, rect).inside is True
    out = check_window_bounds(900, 650, rect)
    assert out.inside is False and out.error_code == "out_of_window_bounds"
    assert check_window_bounds(105, 55, rect, margin=10).inside is False
    assert check_window_bounds(110, 60, rect, margin=10).inside is True
    assert check_window_bounds(10, 10, None).error_code == "missing_window_rect"


def test_stuck_loop_detector():
    det = StuckLoopDetector(threshold=3)
    assert det.record("click", {"x": 10, "y": 20}, "hash_a") is None
    assert det.record("click", {"x": 10, "y": 20}, "hash_a") is None
    hit = det.record("click", {"x": 10, "y": 20}, "hash_a")
    assert hit is not None
    assert hit["stuck_detected"] is True
    assert hit["error_code"] == "stuck_detected"
    assert hit["repeat_count"] == 3

    # Changed hash resets streak.
    assert det.record("click", {"x": 10, "y": 20}, "hash_b") is None
    assert det.streak == 1
    # Missing hash never flags.
    assert det.record("click", {"x": 10, "y": 20}, None) is None
    assert det.streak == 0
