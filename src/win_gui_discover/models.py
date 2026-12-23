"""Shared constants and data helpers."""

from __future__ import annotations

import re
from datetime import datetime, timezone

PACKAGE_VERSION = "0.1.0"
PROFILE_SCHEMA_VERSION = "1.0"

DEFAULT_ANCHOR_FALLBACK_ORDER: tuple[str, ...] = (
    "api_cli",
    "hotkey",
    "uia",
    "relative_coords",
    "vision",
)

SUPPORTED_DISCOVER_MODES: tuple[str, ...] = ("passive", "menus")

BATCH_ALLOWED_ACTIONS: frozenset[str] = frozenset(
    {
        "ping",
        "status",
        "shot",
        "uia",
        "wait_for",
        "focus",
        "click",
        "click_uia",
        "drag",
        "scroll",
        "type",
        "key",
        "clipboard",
        "sleep",
    }
)

MUTATING_ACTIONS: frozenset[str] = frozenset(
    {
        "click",
        "click_uia",
        "drag",
        "scroll",
        "type",
        "key",
        "clipboard",
    }
)

# win-ssh-gui v2.5.0 enforces expect_process natively only on click/click_uia.
NATIVE_EXPECT_PROCESS_ACTIONS: frozenset[str] = frozenset({"click", "click_uia"})

MAX_BATCH_STEPS = 100


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def normalize_process_name(process: str) -> str:
    """Match win-ssh-gui's NormalizeProcessName (strip trailing .exe)."""
    s = (process or "").strip()
    if s.lower().endswith(".exe") and len(s) > 4:
        s = s[:-4]
    return s


def sanitize_filename_token(value: str) -> str:
    """Convert app or version string to a filesystem-safe token."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (value or "").strip())
    cleaned = re.sub(r"_+", "_", cleaned).strip("._-")
    return cleaned or "unknown"


def slugify_action_name(label: str) -> str:
    """Convert a menu/control label into a snake_case action key."""
    text = (label or "").strip().lower()
    text = re.sub(r"[\u2026.]+$", "", text)
    text = text.replace("&", "")
    text = re.sub(r"[^a-z0-9а-яё]+", "_", text, flags=re.IGNORECASE)
    return text.strip("_")
