"""Unit tests for menu label, shortcut, AcceleratorKey, and AccessKey parsing."""

from __future__ import annotations

import pytest

from win_gui_discover.menu_parser import (
    deduplicate_hotkeys,
    extract_mnemonic,
    normalize_access_key,
    normalize_shortcut,
    parse_menu_label,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Ctrl+S", "Ctrl+S"),
        ("control + shift + s", "Ctrl+Shift+S"),
        ("Shift+Ctrl+o", "Ctrl+Shift+O"),
        ("Ctrl+Plus", "Ctrl++"),
        ("Ctrl++", "Ctrl++"),
        ("Ctrl+Minus", "Ctrl+-"),
        ("f7", "F7"),
        ("Alt+F4", "Alt+F4"),
        ("Del", "Delete"),
        ("Page Down", "PageDown"),
        ("Ctrl+PgUp", "Ctrl+PageUp"),
        ("Window Active", ""),
        ("a", ""),
        ("", ""),
    ],
)
def test_normalize_shortcut(raw, expected):
    assert normalize_shortcut(raw) == expected


def test_normalize_access_key_and_mnemonic():
    assert normalize_access_key("Alt, F") == "Alt+F"
    assert normalize_access_key("Alt+E") == "Alt+E"
    assert normalize_access_key("V") == "Alt+V"
    assert normalize_access_key("Alt, H, B") == "Alt, H, B"

    assert extract_mnemonic("&File") == ("File", "Alt+F")
    assert extract_mnemonic("Save &As...") == ("Save As...", "Alt+A")
    assert extract_mnemonic("Search && &Replace") == ("Search & Replace", "Alt+R")


def test_parse_menu_label_variants():
    tab = parse_menu_label("&Save\tCtrl+S")
    assert tab.clean_name == "Save"
    assert tab.access_key == "Alt+S"
    assert tab.shortcut == "Ctrl+S"
    assert tab.shortcut_source == "menu_label"

    paren = parse_menu_label("Open model... (Ctrl+O)")
    assert paren.clean_name == "Open model..."
    assert paren.shortcut == "Ctrl+O"

    bracket = parse_menu_label("Build [F7]")
    assert bracket.clean_name == "Build"
    assert bracket.shortcut == "F7"

    spaces = parse_menu_label("Save All    Shift+Ctrl+S")
    assert spaces.clean_name == "Save All"
    assert spaces.shortcut == "Ctrl+Shift+S"

    # Regular parenthesized text must NOT be misparsed as shortcut.
    non_sc = parse_menu_label("Font Size (px)")
    assert non_sc.clean_name == "Font Size (px)"
    assert non_sc.shortcut == ""

    # UIA AcceleratorKey wins over label shortcut.
    override = parse_menu_label("Zoom In\tCtrl+Plus", accelerator_key="Ctrl+=", access_key="Alt, Z")
    assert override.shortcut == "Ctrl+="
    assert override.accelerator_key == "Ctrl+="
    assert override.access_key == "Alt+Z"
    assert override.shortcut_source == "uia_accelerator_key"


def test_deduplicate_hotkeys_prefers_higher_confidence():
    out = deduplicate_hotkeys(
        [
            ("save", {"combo": "Ctrl+S", "confidence": 0.8}),
            ("save", {"combo": "Ctrl+Shift+S", "confidence": 0.95}),
            ("save", {"combo": "Ctrl+Alt+S", "confidence": 0.7}),
        ]
    )
    assert out["save"]["combo"] == "Ctrl+Shift+S"
