"""Unit tests for destructive deny-list and untrusted text sanitization."""

from __future__ import annotations

import pytest

from win_gui_discover.safety import (
    check_dangerous_hotkey,
    check_destructive_label,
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
