"""win_gui_discover: passive UIA/accelerator extractor and safe top-level menu walker."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import sys
from contextlib import nullcontext
from typing import Any, Callable, Iterable, Sequence

from .backend import GuiBackend
from .concurrency import ConcurrencyCoordinator
from .menu_parser import deduplicate_hotkeys, parse_menu_label
from .models import (
    DEFAULT_ANCHOR_FALLBACK_ORDER,
    PACKAGE_VERSION,
    PROFILE_SCHEMA_VERSION,
    SUPPORTED_DISCOVER_MODES,
    normalize_process_name,
    slugify_action_name,
    utc_now_iso,
)
from .safety import check_dangerous_hotkey, check_destructive_label, redact_user_path, sanitize_untrusted_text
from .schema import merge_profiles, validate_profile

ProbeFn = Callable[..., dict[str, Any]]

_BROWSER_PROCESSES: frozenset[str] = frozenset(
    {
        "firefox",
        "chrome",
        "msedge",
        "brave",
        "opera",
        "vivaldi",
        "zen",
        "waterfox",
        "chromium",
    }
)

_BROWSER_CONTEXT_MENU_LABELS: frozenset[str] = frozenset(
    {
        "open link in new tab",
        "open link in new window",
        "open link in new private window",
        "open link in incognito window",
        "save link as",
        "copy link",
        "copy link address",
        "bookmark link",
        "save image as",
        "copy image",
        "copy image address",
        "inspect",
        "inspect element",
    }
)


_MENU_FILTER_ELLIPSIS_RE = re.compile(r"[\u2026.]+$")
_CONTROL_ENUM_ROLES: frozenset[str] = frozenset({"ComboBox", "List", "Dropdown", "SplitButton", "MenuItem"})
_TAB_EXTENDED_MODES: frozenset[str] = frozenset({"dialog_tab"})

# Built-in command palette registry (DISCOVER_IDEAS §4 / D2).
COMMAND_PALETTE_REGISTRY: dict[str, dict[str, Any]] = {
    "blender": {"hotkey": "F3", "method": "hotkey", "description": "Blender Operator Search"},
    "code": {"hotkey": "Ctrl+Shift+P", "method": "hotkey", "description": "VS Code Command Palette"},
    "vscode": {"hotkey": "Ctrl+Shift+P", "method": "hotkey", "description": "VS Code Command Palette"},
    "cursor": {"hotkey": "Ctrl+Shift+P", "method": "hotkey", "description": "Cursor Command Palette"},
    "codium": {"hotkey": "Ctrl+Shift+P", "method": "hotkey", "description": "VSCodium Command Palette"},
    "gimp": {"hotkey": "/", "method": "hotkey", "description": "GIMP Search Actions", "layout_sensitive": True},
    "winword": {"hotkey": "Alt+Q", "method": "hotkey", "description": "Word Tell Me / Search"},
    "excel": {"hotkey": "Alt+Q", "method": "hotkey", "description": "Excel Tell Me / Search"},
    "powerpnt": {"hotkey": "Alt+Q", "method": "hotkey", "description": "PowerPoint Tell Me / Search"},
    "outlook": {"hotkey": "Alt+Q", "method": "hotkey", "description": "Outlook Tell Me / Search"},
    "onenote": {"hotkey": "Alt+Q", "method": "hotkey", "description": "OneNote Tell Me / Search"},
    "office": {"hotkey": "Alt+Q", "method": "hotkey", "description": "Microsoft Office Tell Me / Search"},
    "obsidian": {"hotkey": "Ctrl+K", "method": "hotkey", "description": "Obsidian Quick Switcher"},
    "slack": {"hotkey": "Ctrl+K", "method": "hotkey", "description": "Slack Quick Switcher"},
    "discord": {"hotkey": "Ctrl+K", "method": "hotkey", "description": "Discord Quick Switcher"},
}


def detect_command_palette(
    process_name: str = "",
    profile: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Resolve command palette config from profile['app']['command_palette'] or built-in registry."""
    if isinstance(profile, dict):
        app_meta = profile.get("app")
        if isinstance(app_meta, dict):
            cp = app_meta.get("command_palette")
            if isinstance(cp, dict) and str(cp.get("hotkey", "")).strip():
                out = dict(cp)
                out.setdefault("method", "hotkey")
                out["source"] = "profile"
                return out
        if not process_name:
            process_name = str(profile.get("process", ""))

    norm = normalize_process_name(process_name).lower()
    if not norm:
        return None
    if norm in COMMAND_PALETTE_REGISTRY:
        return dict(COMMAND_PALETTE_REGISTRY[norm]) | {"source": "registry", "matched_key": norm}
    for key, spec in COMMAND_PALETTE_REGISTRY.items():
        if norm.startswith(key) or (len(key) >= 4 and key in norm):
            return dict(spec) | {"source": "registry", "matched_key": key}
    return None


def invoke_command_palette(
    backend: GuiBackend,
    command: str,
    *,
    process_name: str | None = None,
    profile: dict[str, Any] | None = None,
    hotkey: str | None = None,
    press_enter: bool = True,
    wait_ms: int = 200,
) -> dict[str, Any]:
    """Open the app's command palette and type a command query (optionally pressing Enter)."""
    cmd = sanitize_untrusted_text(command).strip()
    if not cmd:
        return {"ok": False, "error_code": "invalid_argument", "error": "command must be a non-empty string"}

    resolved_hotkey = (hotkey or "").strip()
    palette_info: dict[str, Any] | None = None
    if not resolved_hotkey:
        palette_info = detect_command_palette(process_name or "", profile=profile)
        if palette_info:
            resolved_hotkey = str(palette_info.get("hotkey", "")).strip()
    if not resolved_hotkey:
        return {
            "ok": False,
            "error_code": "command_palette_not_found",
            "error": f"No command palette hotkey known for process={process_name!r}",
        }

    if check_dangerous_hotkey(resolved_hotkey).destructive:
        return {
            "ok": False,
            "error_code": "unsafe_hotkey",
            "error": f"Refusing to invoke dangerous hotkey '{resolved_hotkey}' as command palette",
        }

    key_res = backend.call("win_gui_key", {"combo": resolved_hotkey, "wait_ms": int(wait_ms)})
    if not key_res.get("ok"):
        return {
            "ok": False,
            "error_code": key_res.get("error_code", "key_failed"),
            "error": key_res.get("error", f"Failed to open command palette via '{resolved_hotkey}'"),
            "hotkey": resolved_hotkey,
        }

    type_res = backend.call(
        "win_gui_type",
        {"text": cmd, "press_enter": bool(press_enter), "wait_ms": int(wait_ms)},
    )
    if not type_res.get("ok"):
        return {
            "ok": False,
            "error_code": type_res.get("error_code", "type_failed"),
            "error": type_res.get("error", "Failed to type command into palette"),
            "hotkey": resolved_hotkey,
            "command": cmd,
        }

    return {
        "ok": True,
        "hotkey": resolved_hotkey,
        "command": cmd,
        "method": (palette_info or {}).get("method", "hotkey"),
        "source": (palette_info or {}).get("source", "explicit" if hotkey else "unknown"),
        "press_enter": bool(press_enter),
    }


def _find_focused_element(
    elements: Sequence[dict[str, Any]],
    screen: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    for el in elements:
        if not isinstance(el, dict):
            continue
        if el.get("has_keyboard_focus") or el.get("focused") or el.get("is_focused"):
            return el
    if isinstance(screen, dict) and isinstance(screen.get("focused_element"), dict):
        return screen["focused_element"]
    return None


def _focus_signature(el: dict[str, Any] | None) -> tuple[str, str, tuple[int, ...]] | None:
    if not isinstance(el, dict):
        return None
    aid = str(el.get("automation_id") or el.get("id") or "").strip()
    name = sanitize_untrusted_text(str(el.get("name", ""))).strip()
    rect = el.get("rect")
    rect_sig: tuple[int, ...] = (
        tuple(int(round(v)) for v in rect)
        if isinstance(rect, list) and len(rect) == 4 and all(isinstance(v, (int, float)) for v in rect)
        else ()
    )
    if not aid and not name and not rect_sig:
        return None
    return (aid, name, rect_sig)


def scan_tab_controls(
    backend: GuiBackend,
    *,
    expect_process: str = "",
    max_tabs: int = 20,
    depth: int = 8,
    max_elements: int = 150,
    timeout_ms: int = 3000,
    restore_original: bool = True,
) -> dict[str, Any]:
    """Walk TabItem entries in a TabControl, collect per-tab controls, and restore the original tab."""
    uia_params = {
        "depth": max(1, min(16, int(depth))),
        "max": max(1, min(300, int(max_elements))),
        "timeout_ms": max(200, min(10000, int(timeout_ms))),
    }
    base_resp = backend.call("win_gui_uia", uia_params)
    if not base_resp.get("ok"):
        return {
            "ok": False,
            "error_code": base_resp.get("error_code", "uia_failed"),
            "error": base_resp.get("error", "win_gui_uia failed"),
        }

    base_elements = list(base_resp.get("elements") or [])
    tab_items: list[dict[str, Any]] = []
    seen_tabs: set[str] = set()
    for el in base_elements:
        if not isinstance(el, dict) or el.get("role") != "TabItem":
            continue
        tname = sanitize_untrusted_text(str(el.get("name", ""))).strip()
        if not tname or tname.lower() in seen_tabs:
            continue
        seen_tabs.add(tname.lower())
        tab_items.append(el)

    if not tab_items:
        return {
            "ok": True,
            "tabs": [],
            "tab_count": 0,
            "restored_tab": None,
            "restore_ok": True,
        }

    original_tab: str | None = None
    for t in tab_items:
        if t.get("selected") or t.get("is_selected"):
            original_tab = sanitize_untrusted_text(str(t.get("name", ""))).strip()
            break
    if original_tab is None:
        original_tab = sanitize_untrusted_text(str(tab_items[0].get("name", ""))).strip()

    tab_item_fps = {_control_fingerprint(t) for t in tab_items}
    results: list[dict[str, Any]] = []
    restore_ok = True
    restored_tab: str | None = None
    limit = max(1, int(max_tabs))

    try:
        for idx, t in enumerate(tab_items[:limit]):
            tname = sanitize_untrusted_text(str(t.get("name", ""))).strip()
            if t.get("enabled") is False:
                results.append({"name": tname, "tab_index": idx, "skipped_reason": "disabled", "controls": []})
                continue
            click_args: dict[str, Any] = {
                "query": tname,
                "role": "TabItem",
                "depth": max(8, min(16, int(depth))),
                "max": max(80, min(300, int(max_elements))),
                "wait_ms": 150,
            }
            if expect_process:
                click_args["expect_process"] = expect_process
            click_res = backend.call("win_gui_click_uia", click_args)
            if not click_res.get("ok"):
                results.append(
                    {
                        "name": tname,
                        "tab_index": idx,
                        "error_code": click_res.get("error_code", "click_failed"),
                        "controls": [],
                    }
                )
                continue
            snap = backend.call("win_gui_uia", uia_params)
            snap_elems = list(snap.get("elements") or []) if snap.get("ok") else []
            tab_ctrls: list[dict[str, Any]] = []
            for el in snap_elems:
                if not isinstance(el, dict):
                    continue
                if _control_fingerprint(el) in tab_item_fps:
                    continue
                if el.get("offscreen"):
                    continue
                ctrl_copy = {
                    "role": sanitize_untrusted_text(str(el.get("role", "Unknown"))),
                    "name": sanitize_untrusted_text(str(el.get("name", ""))),
                    "tab_index": idx,
                }
                aid = sanitize_untrusted_text(str(el.get("automation_id") or el.get("id") or ""))
                if aid:
                    ctrl_copy["automation_id"] = aid
                if "enabled" in el:
                    ctrl_copy["enabled"] = bool(el["enabled"])
                tab_ctrls.append(ctrl_copy)
            results.append({"name": tname, "tab_index": idx, "controls": tab_ctrls})
    finally:
        if restore_original and original_tab:
            restore_args: dict[str, Any] = {
                "query": original_tab,
                "role": "TabItem",
                "depth": max(8, min(16, int(depth))),
                "max": max(80, min(300, int(max_elements))),
                "wait_ms": 100,
            }
            if expect_process:
                restore_args["expect_process"] = expect_process
            r_res = backend.call("win_gui_click_uia", restore_args)
            restore_ok = bool(r_res.get("ok"))
            if restore_ok:
                restored_tab = original_tab

    return {
        "ok": True,
        "tabs": results,
        "tab_count": len(results),
        "original_tab": original_tab,
        "restored_tab": restored_tab,
        "restore_ok": restore_ok,
    }
_ENGINE_ELECTRON_HINTS: tuple[str, ...] = (
    "electron",
    "app.asar",
    "vscode",
    "discord",
    "slack",
    "obsidian",
    "spotify",
    "notion",
    "postman",
    "figma",
    "cursor",
)
_ENGINE_WIN32_CLASSES: tuple[str, ...] = (
    "notepad",
    "cabinetwclass",
    "explorewclass",
    "#32770",
    "#32768",
    "shell_traywnd",
    "scintilla",
    "richedit",
    "afx:",
    "consolewindowclass",
    "syslistview32",
    "systreeview32",
    "toolbarwindow32",
)
_ENGINE_DIRECTX_HINTS: tuple[str, ...] = (
    "directx",
    "d3d",
    "dxgi",
    "unitywndclass",
    "unrealwindow",
    "ghost_windowclass",
    "blender",
    "godot",
)


def _normalize_menu_token(label: str) -> str:
    parsed = parse_menu_label(label or "")
    cleaned = _MENU_FILTER_ELLIPSIS_RE.sub("", parsed.clean_name.strip()).strip()
    return cleaned.lower()


def _format_fixed_file_version(ms: int, ls: int) -> str:
    major = (ms >> 16) & 0xFFFF
    minor = ms & 0xFFFF
    build = (ls >> 16) & 0xFFFF
    rev = ls & 0xFFFF
    if (major, minor, build, rev) == (0, 0, 0, 0):
        return ""
    return f"{major}.{minor}.{build}.{rev}"


def get_pe_file_version(exe_path: str | os.PathLike[str] | None) -> str:
    """Read PE FileVersion resource via Windows version.dll; safely return 'unknown' on any failure."""
    if not exe_path or sys.platform != "win32":
        return "unknown"
    path_str = str(exe_path).strip()
    if not path_str or "%" in path_str or not os.path.isfile(path_str):
        return "unknown"
    try:
        import ctypes
        from ctypes import wintypes

        class _VS_FIXEDFILEINFO(ctypes.Structure):
            _fields_ = [
                ("dwSignature", wintypes.DWORD),
                ("dwStrucVersion", wintypes.DWORD),
                ("dwFileVersionMS", wintypes.DWORD),
                ("dwFileVersionLS", wintypes.DWORD),
                ("dwProductVersionMS", wintypes.DWORD),
                ("dwProductVersionLS", wintypes.DWORD),
                ("dwFileFlagsMask", wintypes.DWORD),
                ("dwFileFlags", wintypes.DWORD),
                ("dwFileOS", wintypes.DWORD),
                ("dwFileType", wintypes.DWORD),
                ("dwFileSubtype", wintypes.DWORD),
                ("dwFileDateMS", wintypes.DWORD),
                ("dwFileDateLS", wintypes.DWORD),
            ]

        version_dll = ctypes.WinDLL("version", use_last_error=True)
        get_size = version_dll.GetFileVersionInfoSizeW
        get_size.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
        get_size.restype = wintypes.DWORD

        get_info = version_dll.GetFileVersionInfoW
        get_info.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
        get_info.restype = wintypes.BOOL

        query_val = version_dll.VerQueryValueW
        query_val.argtypes = [
            ctypes.c_void_p,
            wintypes.LPCWSTR,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(wintypes.UINT),
        ]
        query_val.restype = wintypes.BOOL

        dummy = wintypes.DWORD(0)
        size = get_size(path_str, ctypes.byref(dummy))
        if not size:
            return "unknown"

        buf = ctypes.create_string_buffer(size)
        if not get_info(path_str, 0, size, buf):
            return "unknown"

        # 1. Preferred: VS_FIXEDFILEINFO numeric FileVersion.
        ptr = ctypes.c_void_p()
        length = wintypes.UINT(0)
        if query_val(buf, "\\", ctypes.byref(ptr), ctypes.byref(length)) and ptr.value and length.value >= ctypes.sizeof(_VS_FIXEDFILEINFO):
            fixed = ctypes.cast(ptr, ctypes.POINTER(_VS_FIXEDFILEINFO)).contents
            if fixed.dwSignature == 0xFEEF04BD:
                ver_str = _format_fixed_file_version(fixed.dwFileVersionMS, fixed.dwFileVersionLS)
                if ver_str:
                    return ver_str

        # 2. Fallback: StringFileInfo FileVersion table.
        translations: list[tuple[int, int]] = []
        t_ptr = ctypes.c_void_p()
        t_len = wintypes.UINT(0)
        if query_val(buf, r"\VarFileInfo\Translation", ctypes.byref(t_ptr), ctypes.byref(t_len)) and t_ptr.value and t_len.value >= 4:
            count = t_len.value // 4
            raw_pairs = ctypes.cast(t_ptr, ctypes.POINTER(wintypes.WORD * (count * 2))).contents
            for idx in range(count):
                translations.append((int(raw_pairs[idx * 2]), int(raw_pairs[idx * 2 + 1])))
        for fallback_pair in ((0x0409, 0x04B0), (0x0409, 0x04E4), (0x0000, 0x04B0)):
            if fallback_pair not in translations:
                translations.append(fallback_pair)

        for lang, codepage in translations:
            sub_block = rf"\StringFileInfo\{lang:04x}{codepage:04x}\FileVersion"
            s_ptr = ctypes.c_void_p()
            s_len = wintypes.UINT(0)
            if query_val(buf, sub_block, ctypes.byref(s_ptr), ctypes.byref(s_len)) and s_ptr.value and s_len.value > 0:
                val = ctypes.wstring_at(s_ptr, s_len.value).rstrip("\x00").strip()
                if val and val != "0.0.0.0":
                    return sanitize_untrusted_text(val, max_len=64)
        return "unknown"
    except Exception:
        return "unknown"


def get_process_executable_path(pid: int) -> str:
    """Resolve full image path for a Windows PID via QueryFullProcessImageNameW; returns '' on failure."""
    if not pid or pid <= 0 or sys.platform != "win32":
        return ""
    try:
        import ctypes
        from ctypes import wintypes

        process_query_limited_information = 0x1000
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        open_proc = kernel32.OpenProcess
        open_proc.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        open_proc.restype = wintypes.HANDLE
        query_name = kernel32.QueryFullProcessImageNameW
        query_name.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        query_name.restype = wintypes.BOOL
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        close_handle.restype = wintypes.BOOL

        handle = open_proc(process_query_limited_information, False, int(pid))
        if not handle:
            return ""
        try:
            buf_len = wintypes.DWORD(1024)
            buf = ctypes.create_unicode_buffer(buf_len.value)
            if query_name(handle, 0, buf, ctypes.byref(buf_len)):
                return buf.value
            return ""
        finally:
            close_handle(handle)
    except Exception:
        return ""


def detect_app_engine(
    *,
    process: str = "",
    window_class: str = "",
    framework: str = "",
    executable: str = "",
    elements: Sequence[dict[str, Any]] = (),
) -> str:
    """Heuristically classify the target app's UI engine."""
    proc = normalize_process_name(process).lower()
    cls = (window_class or "").lower()
    fw = (framework or "").lower()
    exe = (executable or "").lower()
    elem_classes = " ".join(str(el.get("class_name", "")).lower() for el in elements if isinstance(el, dict))
    combined = f"{proc} {cls} {fw} {exe}"

    if "eclipse" in combined or "anylogic" in combined or "swt_window" in cls or "swt" in fw:
        return "eclipse"
    if (
        cls.startswith("sunawt")
        or cls.startswith("javax.swing")
        or proc in ("java", "javaw")
        or "swing" in fw
        or "awt" in fw
    ):
        return "java_swing"
    if "webview2" in combined or "webview2" in elem_classes or ("msedgewebview2" in exe):
        return "webview2"
    if (
        "electron" in fw
        or "app.asar" in exe
        or "electron" in exe
        or (
            ("chrome_widgetwin" in cls or "chrome_renderwidgethosthwnd" in elem_classes)
            and any(h in combined for h in _ENGINE_ELECTRON_HINTS)
        )
    ):
        return "electron"
    if cls.startswith("hwndwrapper[") or "wpf" in fw or "hwndwrapper[" in elem_classes:
        return "wpf"
    if cls.startswith("windowsforms10.") or "winforms" in fw or "windows forms" in fw or "windowsforms10." in elem_classes:
        return "winforms"
    if (
        cls.startswith("qt5")
        or cls.startswith("qt6")
        or cls.startswith("qwindow")
        or cls.startswith("qwidget")
        or "qt" in fw.split("/")
        or fw.startswith("qt")
        or "qt5qwindow" in elem_classes
        or "qt6qwindow" in elem_classes
    ):
        return "qt"
    if (
        cls in ("applicationframewindow", "windows.ui.core.corewindow")
        or any(tok in fw for tok in ("winui", "uwp", "xaml"))
        or "windowsapps" in exe
    ):
        return "uwp"
    if any(tok in combined for tok in _ENGINE_DIRECTX_HINTS):
        return "directx"
    if "win32" in fw or any(tok in cls for tok in _ENGINE_WIN32_CLASSES) or any(tok in elem_classes for tok in _ENGINE_WIN32_CLASSES):
        return "win32"
    return "unknown"


def compute_ui_state_hash(elements: Sequence[dict[str, Any]]) -> str:
    """Compute a deterministic 16-hex-char SHA-256 hash of visible UIA controls."""
    rows: list[tuple[str, str, str, bool, bool]] = []
    for el in elements:
        if not isinstance(el, dict):
            continue
        offscreen = bool(el.get("offscreen", False))
        if offscreen:
            continue
        rows.append(
            (
                str(el.get("role", "")).strip(),
                sanitize_untrusted_text(str(el.get("name", ""))).strip(),
                str(el.get("automation_id", el.get("id", ""))).strip(),
                bool(el.get("enabled", True)),
                offscreen,
            )
        )
    rows.sort()
    payload = json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def _extract_enum_values(
    raw: dict[str, Any],
    *,
    submenu_items: Sequence[dict[str, Any]] = (),
    max_values: int = 50,
) -> list[str]:
    """Collect deduplicated enum option strings from ComboBox/MenuItem metadata or children."""
    role = str(raw.get("role", ""))
    collected: list[str] = []
    seen: set[str] = set()

    def _add(val: Any) -> None:
        if len(collected) >= max_values:
            return
        if isinstance(val, dict):
            cand = val.get("clean_name") or val.get("name") or val.get("label") or val.get("value")
        else:
            cand = val
        if cand is None:
            return
        text = sanitize_untrusted_text(str(cand)).strip()
        if not text:
            return
        key = text.lower()
        if key not in seen:
            seen.add(key)
            collected.append(text)

    for field in ("enum_values", "options", "values"):
        seq = raw.get(field)
        if isinstance(seq, (list, tuple)):
            for item in seq:
                _add(item)

    if role in _CONTROL_ENUM_ROLES:
        for child_field in ("children", "items"):
            children = raw.get(child_field)
            if isinstance(children, (list, tuple)):
                for child in children:
                    if isinstance(child, dict):
                        _add(child.get("clean_name") or child.get("name") or child.get("value"))
                    else:
                        _add(child)

    for sub in submenu_items:
        if isinstance(sub, dict):
            _add(sub.get("clean_name") or sub.get("name"))

    return collected


def _hotkey_source_for_schema(shortcut_source: str) -> str:
    if shortcut_source == "uia_accelerator_key":
        return "uia_direct"
    if shortcut_source == "menu_label":
        return "menu_label"
    return "win_gui_uia"


def _hotkey_confidence(shortcut_source: str) -> float:
    if shortcut_source == "uia_accelerator_key":
        return 0.95
    if shortcut_source == "menu_label":
        return 0.8
    return 0.75


def _is_menu_open(screen: dict[str, Any]) -> bool:
    modal_popup = screen.get("modal_popup") or {}
    popup_host_open = isinstance(modal_popup, dict) and str(modal_popup.get("title", "")) == "PopupHost"
    return bool(screen.get("in_menu_mode", False) or screen.get("in_popup_menu", False) or popup_host_open)


def _is_hidden_context_menu_item(
    raw: dict[str, Any],
    *,
    is_browser: bool = False,
    menu_open: bool = False,
) -> bool:
    """Detect hidden/offscreen browser context-menu items that clutter UIA snapshots.

    Note: win-ssh-gui v2.5.0 may report hidden Firefox context-menu items with a non-zero
    rect and no 'offscreen' field, so when is_browser=True and no popup menu is open we
    also filter well-known browser context-menu labels.
    """
    if raw.get("role") != "MenuItem":
        return False
    rect = raw.get("rect")
    zero_rect = (
        isinstance(rect, list)
        and len(rect) == 4
        and (rect[2] <= 0 or rect[3] <= 0)
    )
    if raw.get("offscreen") and zero_rect and not raw.get("accelerator_key"):
        return True
    name_norm = str(raw.get("name", "")).strip().rstrip(".\u2026").lower()
    if name_norm in _BROWSER_CONTEXT_MENU_LABELS:
        if zero_rect or (is_browser and not menu_open):
            return True
    return False


def _rect_valid(rect: Any) -> bool:
    return (
        isinstance(rect, list)
        and len(rect) == 4
        and all(isinstance(v, (int, float)) for v in rect)
        and rect[2] > 0
        and rect[3] > 0
    )


def _compute_relative_rect(ctrl_rect: Any, win_rect: Any) -> list[float] | None:
    if not (_rect_valid(ctrl_rect) and _rect_valid(win_rect)):
        return None
    wx, wy, ww, wh = win_rect
    cx, cy, cw, ch = ctrl_rect
    rx = max(-1.0, min(2.0, round((cx - wx) / ww, 4)))
    ry = max(-1.0, min(2.0, round((cy - wy) / wh, 4)))
    rw = max(-1.0, min(2.0, round(cw / ww, 4)))
    rh = max(-1.0, min(2.0, round(ch / wh, 4)))
    return [rx, ry, rw, rh]


def _rect_iou(a: Any, b: Any) -> float:
    if not (_rect_valid(a) and _rect_valid(b)):
        return 0.0
    ax1, ay1, aw, ah = a
    bx1, by1, bw, bh = b
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax1 + aw, bx1 + bw), min(ay1 + ah, by1 + bh)
    if ix2 <= ix1 or iy2 <= iy1:
        return 0.0
    inter = (ix2 - ix1) * (iy2 - iy1)
    union = aw * ah + bw * bh - inter
    return inter / union if union > 0 else 0.0


def _match_enriched_element(base_el: dict[str, Any], enriched: list[dict[str, Any]]) -> dict[str, Any] | None:
    b_id = str(base_el.get("id", "")).strip()
    b_name = str(base_el.get("name", "")).strip()
    b_role = str(base_el.get("role", "")).strip()
    b_rect = base_el.get("rect")

    if b_id:
        for cand in enriched:
            if str(cand.get("id", "")).strip() == b_id and (not b_role or cand.get("role") == b_role):
                return cand
    if b_name:
        for cand in enriched:
            if str(cand.get("name", "")).strip() == b_name and cand.get("role") == b_role:
                if not _rect_valid(b_rect) or not _rect_valid(cand.get("rect")) or _rect_iou(b_rect, cand.get("rect")) > 0.2:
                    return cand
    if _rect_valid(b_rect):
        best: dict[str, Any] | None = None
        best_iou = 0.5
        for cand in enriched:
            if cand.get("role") == b_role:
                iou = _rect_iou(b_rect, cand.get("rect"))
                if iou > best_iou:
                    best_iou = iou
                    best = cand
        return best
    return None


def _select_target_window(
    status_resp: dict[str, Any],
    *,
    process: str = "",
    hwnd: int | None = None,
) -> dict[str, Any] | None:
    windows = list(status_resp.get("windows") or [])
    screen = status_resp.get("screen") or {}
    norm_proc = normalize_process_name(process).lower()

    if hwnd is not None and int(hwnd) != 0:
        for w in windows:
            if int(w.get("hwnd", 0) or 0) == int(hwnd):
                return dict(w)
        if int(screen.get("active_hwnd", 0) or 0) == int(hwnd):
            return {
                "process": screen.get("active_process", ""),
                "pid": screen.get("active_pid", 0),
                "title": screen.get("active_window", ""),
                "hwnd": int(hwnd),
            }
        return None

    if norm_proc:
        # Prefer active window if it matches, otherwise first non-minimized match.
        act_proc = normalize_process_name(str(screen.get("active_process", ""))).lower()
        if act_proc == norm_proc or (norm_proc in act_proc):
            for w in windows:
                if (
                    normalize_process_name(str(w.get("process", ""))).lower() == act_proc
                    and w.get("title", "") == screen.get("active_window", "")
                ):
                    return dict(w)
            return {
                "process": screen.get("active_process", ""),
                "pid": screen.get("active_pid", 0),
                "title": screen.get("active_window", ""),
            }
        matches = [
            w for w in windows
            if norm_proc in normalize_process_name(str(w.get("process", ""))).lower()
        ]
        for w in matches:
            if not w.get("minimized", False):
                return dict(w)
        return dict(matches[0]) if matches else None

    if screen.get("active_process") or screen.get("active_window"):
        for w in windows:
            if (
                w.get("process", "") == screen.get("active_process", "")
                and w.get("title", "") == screen.get("active_window", "")
            ):
                return dict(w)
        return {
            "process": screen.get("active_process", ""),
            "pid": screen.get("active_pid", 0),
            "title": screen.get("active_window", ""),
        }
    return dict(windows[0]) if windows else None


def _control_fingerprint(el: dict[str, Any]) -> tuple[str, str, str]:
    return (
        str(el.get("role", "")).strip(),
        sanitize_untrusted_text(str(el.get("name", ""))).strip(),
        str(el.get("id", el.get("automation_id", ""))).strip(),
    )


def _is_top_level_menu_candidate(ctrl: dict[str, Any], win_rect: Any) -> bool:
    if ctrl.get("role") != "MenuItem":
        return False
    name = str(ctrl.get("name", "")).strip()
    if not name:
        return False
    parent_role = str(ctrl.get("parent_role", ""))
    if parent_role == "MenuBar":
        return True
    # Skip the OS window title-bar "System" menu when it is not part of an app MenuBar.
    if name.lower() == "system" and parent_role != "MenuBar":
        return False
    # Heuristic fallback when parent_role isn't provided by win_gui_uia:
    # top-level menu bar items sit in the upper band of the window and rarely have a tab/shortcut.
    if "\t" in name or ctrl.get("accelerator_key"):
        return False
    rect = ctrl.get("rect")
    if _rect_valid(rect) and _rect_valid(win_rect):
        wy, wh = win_rect[1], win_rect[3]
        cy = rect[1] + rect[3] / 2.0
        return (cy - wy) <= min(110, max(60, wh * 0.18))
    return parent_role == ""


def _build_control_entry(
    raw: dict[str, Any],
    *,
    win_rect: Any,
    source: str,
    confidence: float,
    window_id: str,
    extra_deny_patterns: Sequence[str],
    allow_labels: Iterable[str],
) -> tuple[dict[str, Any], tuple[str, dict[str, Any]] | None]:
    raw_name = sanitize_untrusted_text(raw.get("name", ""))
    accel_raw = sanitize_untrusted_text(raw.get("accelerator_key", ""))
    access_raw = sanitize_untrusted_text(raw.get("access_key", ""))
    help_raw = sanitize_untrusted_text(raw.get("help_text", ""))
    tooltip_raw = sanitize_untrusted_text(raw.get("tooltip", ""))
    parsed = parse_menu_label(
        raw_name,
        accelerator_key=accel_raw,
        access_key=access_raw,
        help_text=help_raw,
        tooltip=tooltip_raw,
    )
    verdict = check_destructive_label(
        parsed.clean_name or raw_name,
        extra_deny_patterns=extra_deny_patterns,
        allow_labels=allow_labels,
    )
    hk_verdict = check_dangerous_hotkey(parsed.shortcut) if parsed.shortcut else None
    is_dangerous = verdict.destructive or bool(hk_verdict and hk_verdict.destructive)

    entry: dict[str, Any] = {
        "role": sanitize_untrusted_text(raw.get("role", "Unknown")) or "Unknown",
        "source": source,
        "confidence": round(confidence, 3),
        "window_id": window_id,
    }
    auto_id = sanitize_untrusted_text(raw.get("id", raw.get("automation_id", "")))
    if auto_id:
        entry["automation_id"] = auto_id
        entry["id"] = auto_id
    elif parsed.clean_name:
        entry["id"] = slugify_action_name(parsed.clean_name) or entry["role"].lower()

    if raw_name:
        entry["name"] = raw_name
    if raw.get("class_name"):
        entry["class_name"] = sanitize_untrusted_text(raw["class_name"])
    if help_raw:
        entry["help_text"] = help_raw
    if parsed.accelerator_key:
        entry["accelerator_key"] = parsed.accelerator_key
    if parsed.access_key:
        entry["access_key"] = parsed.access_key
    if parsed.shortcut:
        entry["shortcut"] = parsed.shortcut
    if "enabled" in raw:
        entry["enabled"] = bool(raw["enabled"])
    if raw.get("is_password"):
        entry["is_password"] = True
    enum_values = _extract_enum_values(raw)
    if enum_values:
        entry["enum_values"] = enum_values
    if _rect_valid(raw.get("rect")):
        entry["rect"] = [int(round(v)) for v in raw["rect"]]
        rel = _compute_relative_rect(entry["rect"], win_rect)
        if rel is not None:
            entry["relative_rect"] = rel
    center = raw.get("center")
    if isinstance(center, list) and len(center) == 2 and all(isinstance(v, (int, float)) for v in center):
        entry["center"] = [int(round(center[0])), int(round(center[1]))]
    if is_dangerous:
        entry["destructive"] = True
        entry["requires_confirm"] = True

    hotkey_item: tuple[str, dict[str, Any]] | None = None
    if parsed.shortcut:
        hk_key = slugify_action_name(parsed.clean_name or auto_id)
        if hk_key:
            hk_entry: dict[str, Any] = {
                "combo": parsed.shortcut,
                "description": parsed.clean_name or raw_name,
                "source": _hotkey_source_for_schema(parsed.shortcut_source),
                "confidence": _hotkey_confidence(parsed.shortcut_source),
            }
            if is_dangerous:
                hk_entry["destructive"] = True
            hotkey_item = (hk_key, hk_entry)

    return entry, hotkey_item


def _cleanup_menu_mode(backend: GuiBackend, *, max_esc: int = 2) -> tuple[bool, int]:
    """Send Esc until menu mode and WinUI 3 PopupHost flyouts are cleared."""
    esc_sent = 0
    for _ in range(max_esc):
        backend.call("win_gui_key", {"combo": "Esc", "wait_ms": 120})
        esc_sent += 1
        st = backend.call("win_gui_status", {})
        screen = (st.get("screen") or {}) if st.get("ok") else {}
        modal_popup = screen.get("modal_popup") or {}
        popup_host_open = isinstance(modal_popup, dict) and str(modal_popup.get("title", "")) == "PopupHost"
        if not screen.get("in_menu_mode", False) and not screen.get("in_popup_menu", False) and not popup_host_open:
            return True, esc_sent
    return False, esc_sent


def _ensure_process_foreground(
    backend: GuiBackend,
    target_process: str,
    focus_query: str,
    *,
    target_hwnd: int | None = None,
) -> tuple[bool, dict[str, Any]]:
    st = backend.call("win_gui_status", {})
    if not st.get("ok"):
        return False, st
    if st.get("locked"):
        return False, {"ok": False, "error_code": "locked", "error": "Desktop is locked"}
    screen = st.get("screen") or {}
    cur_proc = normalize_process_name(str(screen.get("active_process", ""))).lower()
    want_proc = normalize_process_name(target_process).lower()
    cur_hwnd = int(screen.get("active_hwnd", 0) or 0)
    hwnd_matches = not (target_hwnd and cur_hwnd and cur_hwnd != int(target_hwnd))
    if want_proc and cur_proc == want_proc and hwnd_matches:
        return True, st
    if not focus_query:
        return False, {"ok": False, "error_code": "wrong_target", "error": f"Expected '{target_process}', got '{cur_proc}'"}
    foc = backend.call("win_gui_focus", {"query": focus_query})
    if not foc.get("ok"):
        return False, foc
    st2 = backend.call("win_gui_status", {})
    screen2 = (st2.get("screen") or {}) if st2.get("ok") else (foc.get("screen") or {})
    cur2 = normalize_process_name(str(screen2.get("active_process", ""))).lower()
    if want_proc and cur2 != want_proc:
        return False, {
            "ok": False,
            "error_code": "wrong_target",
            "error": f"Focus did not land on '{target_process}' (active: '{cur2}')",
        }
    return True, st2 if st2.get("ok") else foc


def synthesize_starter_macros(
    profile: dict[str, Any],
    *,
    max_macros: int = 12,
) -> dict[str, dict[str, Any]]:
    """Auto-generate safe starter macros from discovered menus and hotkeys.

    Existing macros already stored on `profile` are preserved and never overwritten.
    """
    proc = str(profile.get("process", "")).strip()
    existing: dict[str, dict[str, Any]] = dict(profile.get("macros") or {})
    generated: dict[str, dict[str, Any]] = {}
    cap = max(0, int(max_macros))
    if not proc or cap == 0:
        return existing

    used_combos: set[str] = set()
    has_close_candidate = False

    def _can_add(name: str) -> bool:
        return bool(name) and name not in existing and name not in generated and len(generated) < cap

    # 1. Menu item macros: open_<menu>_<item> for non-destructive discovered submenu items.
    for menu in profile.get("menus") or []:
        if len(generated) >= cap:
            break
        menu_raw = str(menu.get("name", "")).strip()
        menu_clean = str(menu.get("clean_name") or menu_raw).strip()
        menu_slug = slugify_action_name(menu_clean)
        if not menu_raw or not menu_slug:
            continue
        if menu.get("destructive") or menu.get("requires_confirm"):
            continue
        if menu.get("enabled") is False:
            continue

        items = list(menu.get("items") or [])
        added_from_menu = False
        for item in items:
            item_raw = str(item.get("name", "")).strip()
            item_clean = str(item.get("clean_name") or item_raw).strip()
            item_slug = slugify_action_name(item_clean)
            shortcut = str(item.get("shortcut", "")).strip()
            if item_clean.lower() in ("exit", "quit", "close", "close window") or shortcut.lower() in ("alt+f4", "ctrl+q"):
                has_close_candidate = True
            if len(generated) >= cap or not item_slug:
                continue
            if item.get("destructive") or item.get("requires_confirm") or item.get("enabled") is False:
                continue
            if shortcut and check_dangerous_hotkey(shortcut).destructive:
                continue
            macro_name = f"open_{menu_slug}_{item_slug}"
            if not _can_add(macro_name):
                continue
            if shortcut:
                step: dict[str, Any] = {
                    "action": "key",
                    "anchor": "hotkey",
                    "combo": shortcut,
                    "description": f"{menu_clean} -> {item_clean}",
                }
                if "+" not in shortcut and not re.fullmatch(r"F(?:[1-9]|1[0-9]|2[0-4])", shortcut, re.IGNORECASE):
                    step["layout_sensitive"] = True
                used_combos.add(shortcut.lower())
                generated[macro_name] = {
                    "description": f"Starter macro for {menu_clean} -> {item_clean}",
                    "params": [],
                    "steps": [step],
                }
            else:
                generated[macro_name] = {
                    "description": f"Starter macro to open {menu_clean} -> {item_clean}",
                    "params": [],
                    "steps": [
                        {
                            "action": "click_uia",
                            "anchor": "uia",
                            "query": menu_raw,
                            "role": "MenuItem",
                            "expect_process": proc,
                            "description": f"Open menu {menu_clean}",
                        },
                        {
                            "action": "click_uia",
                            "anchor": "uia",
                            "query": item_raw,
                            "role": "MenuItem",
                            "expect_process": proc,
                            "description": f"Select {item_clean}",
                        },
                    ],
                }
            added_from_menu = True

        if not added_from_menu and not items:
            top_name = f"open_{menu_slug}_menu"
            if _can_add(top_name):
                generated[top_name] = {
                    "description": f"Starter macro to open the {menu_clean} menu",
                    "params": [],
                    "steps": [
                        {
                            "action": "click_uia",
                            "anchor": "uia",
                            "query": menu_raw,
                            "role": "MenuItem",
                            "expect_process": proc,
                            "description": f"Open {menu_clean} menu",
                        }
                    ],
                }

    # 2. Safe discovered hotkeys not yet covered by a menu macro.
    for hk_key, hk_val in (profile.get("hotkeys") or {}).items():
        if len(generated) >= cap:
            break
        if isinstance(hk_val, dict):
            combo = str(hk_val.get("combo", "")).strip()
            desc = str(hk_val.get("description", hk_key)).strip()
            is_destr = bool(hk_val.get("destructive"))
        else:
            combo = str(hk_val or "").strip()
            desc = hk_key
            is_destr = False
        if not combo:
            continue
        if combo.lower() in ("alt+f4", "ctrl+q"):
            has_close_candidate = True
        if is_destr or check_dangerous_hotkey(combo).destructive:
            continue
        if combo.lower() in used_combos:
            continue
        hk_slug = slugify_action_name(hk_key)
        macro_name = f"hotkey_{hk_slug}"
        if not _can_add(macro_name):
            continue
        step = {
            "action": "key",
            "anchor": "hotkey",
            "combo": combo,
            "description": desc or hk_key,
        }
        if "+" not in combo and not re.fullmatch(r"F(?:[1-9]|1[0-9]|2[0-4])", combo, re.IGNORECASE):
            step["layout_sensitive"] = True
        used_combos.add(combo.lower())
        generated[macro_name] = {
            "description": f"Starter hotkey macro for {desc or hk_key}",
            "params": [],
            "steps": [step],
        }

    # 3. Guarded close_no_save starter macro when an exit/close action or main window exists.
    if (has_close_candidate or bool(profile.get("windows"))) and "close_no_save" not in existing and "close_no_save" not in generated:
        generated["close_no_save"] = {
            "description": "Close target window and decline save prompt if shown (guarded)",
            "params": [],
            "destructive": True,
            "require_confirm": True,
            "steps": [
                {
                    "action": "key",
                    "anchor": "hotkey",
                    "combo": "Alt+F4",
                    "destructive": True,
                    "description": "Close active window",
                },
                {
                    "action": "key",
                    "anchor": "hotkey",
                    "combo": "n",
                    "optional": True,
                    "layout_sensitive": True,
                    "description": "Decline save confirmation if prompted",
                },
            ],
        }

    result = dict(generated)
    result.update(existing)
    return result


def win_gui_discover(
    backend: GuiBackend,
    *,
    process: str = "",
    hwnd: int | None = None,
    mode: str = "passive",
    depth: int = 8,
    max_elements: int = 150,
    max_menus: int = 12,
    max_steps: int = 30,
    menus: Sequence[str] | None = None,
    auto_focus: bool | None = None,
    synthesize_macros: bool = True,
    timeout_ms: int = 3000,
    uia_enrich: bool = True,
    probe_fn: ProbeFn | None = None,
    version: str | None = None,
    extra_deny_patterns: Sequence[str] = (),
    allow_labels: Iterable[str] = (),
    existing_profile: dict[str, Any] | None = None,
    filter_hidden_context_menus: bool = True,
    coordinator: ConcurrencyCoordinator | None = None,
    agent_id: str = "default",
) -> dict[str, Any]:
    """Discover an application's capability map and return a validated profile + diagnostics."""
    norm_mode = (mode or "passive").strip().lower()
    if norm_mode == "deep":
        return {
            "ok": False,
            "error_code": "not_implemented",
            "error": "mode='deep' active crawler (RFC Layer 3) is out of MVP scope; use 'passive' or 'menus'.",
        }
    if norm_mode not in SUPPORTED_DISCOVER_MODES and norm_mode not in _TAB_EXTENDED_MODES:
        return {
            "ok": False,
            "error_code": "invalid_argument",
            "error": (
                f"Unsupported discover mode {mode!r}; expected one of "
                f"{list(SUPPORTED_DISCOVER_MODES) + sorted(_TAB_EXTENDED_MODES)}"
            ),
        }

    coord = coordinator if coordinator is not None else getattr(backend, "coordinator", None)
    lease = (
        coord.acquire("win_gui_discover", {"mode": norm_mode}, agent_id=agent_id)
        if coord is not None
        else nullcontext("uncoordinated")
    )
    with lease:
        return _run_discover_locked(
            backend,
            process=process,
            hwnd=hwnd,
            norm_mode=norm_mode,
            depth=depth,
            max_elements=max_elements,
            max_menus=max_menus,
            max_steps=max_steps,
            menus=menus,
            auto_focus=auto_focus,
            synthesize_macros=synthesize_macros,
            timeout_ms=timeout_ms,
            uia_enrich=uia_enrich,
            probe_fn=probe_fn,
            version=version,
            extra_deny_patterns=extra_deny_patterns,
            allow_labels=allow_labels,
            existing_profile=existing_profile,
            filter_hidden_context_menus=filter_hidden_context_menus,
        )


def _run_discover_locked(
    backend: GuiBackend,
    *,
    process: str,
    hwnd: int | None,
    norm_mode: str,
    depth: int,
    max_elements: int,
    max_menus: int,
    max_steps: int,
    menus: Sequence[str] | None,
    auto_focus: bool | None,
    synthesize_macros: bool,
    timeout_ms: int,
    uia_enrich: bool,
    probe_fn: ProbeFn | None,
    version: str | None,
    extra_deny_patterns: Sequence[str],
    allow_labels: Iterable[str],
    existing_profile: dict[str, Any] | None,
    filter_hidden_context_menus: bool,
) -> dict[str, Any]:
    warnings: list[str] = []
    status = backend.call("win_gui_status", {})
    if not status.get("ok"):
        return {
            "ok": False,
            "error_code": status.get("error_code", "status_failed"),
            "error": status.get("error", "win_gui_status failed"),
        }
    if status.get("locked"):
        return {
            "ok": False,
            "error_code": "locked",
            "error": "Desktop is locked; stop and ask the user to unlock.",
        }

    target_win = _select_target_window(status, process=process, hwnd=hwnd)
    if target_win is None:
        return {
            "ok": False,
            "error_code": "window_not_found",
            "error": f"No visible window matched process={process!r} hwnd={hwnd!r}",
        }

    target_process = normalize_process_name(str(target_win.get("process") or process or "unknown"))
    target_title = sanitize_untrusted_text(str(target_win.get("title", "")))
    target_pid = int(target_win.get("pid", 0) or 0)
    target_hwnd = int(target_win.get("hwnd", 0) or 0)
    focus_query = target_title or target_process

    should_auto_focus = (norm_mode in ("menus", "dialog_tab")) if auto_focus is None else bool(auto_focus)
    if process or hwnd is not None:
        if not should_auto_focus:
            # Stay strictly non-intrusive in passive mode (never call win_gui_focus under parallel_safe).
            screen_now = status.get("screen") or {}
            cur_proc = normalize_process_name(str(screen_now.get("active_process", ""))).lower()
            if cur_proc != target_process.lower():
                return {
                    "ok": False,
                    "error_code": "wrong_target",
                    "error": (
                        f"mode='{norm_mode}' with auto_focus=False will not focus '{target_process}' "
                        f"(active: '{cur_proc}'). Focus the window first, pass auto_focus=True, or use mode='menus'."
                    ),
                }
        else:
            ok_fg, fg_resp = _ensure_process_foreground(
                backend,
                target_process,
                focus_query,
                target_hwnd=target_hwnd or None,
            )
            if not ok_fg:
                return {
                    "ok": False,
                    "error_code": fg_resp.get("error_code", "focus_failed"),
                    "error": fg_resp.get("error", "Failed to focus target window"),
                }
            # Refresh target rect from post-focus status.
            refreshed = _select_target_window(fg_resp, process=target_process, hwnd=hwnd)
            if refreshed:
                target_win = refreshed
                target_title = sanitize_untrusted_text(str(target_win.get("title", target_title)))
                target_hwnd = int(target_win.get("hwnd", target_hwnd) or target_hwnd)

    win_rect = target_win.get("rect")
    win_ssh_gui_version = str(status.get("version", "unknown"))

    # L1a: win_gui_uia from win-ssh-gui.
    uia_resp = backend.call(
        "win_gui_uia",
        {
            "depth": max(1, min(16, int(depth))),
            "max": max(1, min(300, int(max_elements))),
            "timeout_ms": max(200, min(10000, int(timeout_ms))),
        },
    )
    if not uia_resp.get("ok"):
        return {
            "ok": False,
            "error_code": uia_resp.get("error_code", "uia_failed"),
            "error": uia_resp.get("error", "win_gui_uia failed"),
        }

    base_elements = list(uia_resp.get("elements") or [])
    is_browser = target_process.lower() in _BROWSER_PROCESSES
    uia_screen = uia_resp.get("screen") or status.get("screen") or {}
    menu_open = _is_menu_open(uia_screen)
    filtered_hidden_menu_items = 0
    if filter_hidden_context_menus:
        kept_base = []
        for el in base_elements:
            if _is_hidden_context_menu_item(el, is_browser=is_browser, menu_open=menu_open):
                filtered_hidden_menu_items += 1
            else:
                kept_base.append(el)
        base_elements = kept_base

    if uia_resp.get("timed_out"):
        warnings.append("win_gui_uia timed out before completing traversal (partial results)")
    if uia_resp.get("truncated"):
        warnings.append(
            f"win_gui_uia truncated at {len(uia_resp.get('elements') or [])} element(s) "
            "(requested max=" + str(max_elements) + ")"
        )

    dom_elements_found = sum(
        1
        for el in base_elements
        if el.get("role") in ("Document", "Hyperlink", "DataItem", "ListItem")
        and not el.get("offscreen")
        and (not isinstance(el.get("rect"), list) or len(el["rect"]) != 4 or (el["rect"][2] > 0 and el["rect"][3] > 0))
    )
    if is_browser and dom_elements_found == 0:
        warnings.append(
            f"browser process '{target_process}' exposed 0 web DOM elements in win_gui_uia"
            + (" (truncated at UIA cap)" if uia_resp.get("truncated") else "")
            + "; prefer relative_coords anchors and layout-independent hotkeys (Ctrl+F, Alt+Left) over UIA."
        )

    # L1b: optional caller-supplied enrichment hook (e.g. unit tests / custom extractors).
    # In win-ssh-gui >= 2.6.0, accelerator_key and access_key come natively from win_gui_uia.
    probe_elements: list[dict[str, Any]] = []
    probe_meta: dict[str, Any] = {}
    framework = ""
    raw_executable = str(target_win.get("executable") or "")
    executable = redact_user_path(sanitize_untrusted_text(raw_executable)) if raw_executable else ""
    detected_version = version or ""
    if probe_fn is not None:
        probe_res = probe_fn(
            process=target_process,
            pid=target_pid,
            hwnd=target_hwnd,
            depth=depth,
            max_elements=max_elements,
            timeout_ms=timeout_ms,
        )
        if probe_res.get("ok"):
            raw_probe_elements = list(probe_res.get("elements") or [])
            if filter_hidden_context_menus:
                probe_elements = []
                for pe in raw_probe_elements:
                    if _is_hidden_context_menu_item(pe, is_browser=is_browser, menu_open=menu_open):
                        filtered_hidden_menu_items += 1
                    else:
                        probe_elements.append(pe)
            else:
                probe_elements = raw_probe_elements
            probe_meta = dict(probe_res.get("window") or {})
            framework = sanitize_untrusted_text(str(probe_meta.get("framework_id", "")))
            if probe_meta.get("executable"):
                raw_executable = str(probe_meta["executable"])
                executable = redact_user_path(sanitize_untrusted_text(raw_executable))
            if not detected_version and probe_meta.get("file_version"):
                detected_version = sanitize_untrusted_text(str(probe_meta["file_version"]))
            if not _rect_valid(win_rect) and _rect_valid(probe_meta.get("rect")):
                win_rect = probe_meta["rect"]
            if probe_res.get("hwnd") and not target_hwnd:
                target_hwnd = int(probe_res["hwnd"])
            if probe_meta.get("hwnd") and not target_hwnd:
                target_hwnd = int(probe_meta["hwnd"])
        else:
            warnings.append(
                f"direct UIA enrichment skipped ({probe_res.get('error_code', 'unavailable')}): "
                f"{probe_res.get('error', '')}"
            )

    if not detected_version and raw_executable:
        pe_ver = get_pe_file_version(raw_executable)
        if pe_ver and pe_ver != "unknown":
            detected_version = pe_ver

    if not detected_version and target_pid > 0 and sys.platform == "win32":
        pid_exe = get_process_executable_path(target_pid)
        if pid_exe:
            exe_stem = normalize_process_name(os.path.basename(pid_exe)).lower()
            if exe_stem == target_process.lower():
                if not raw_executable:
                    raw_executable = pid_exe
                    executable = redact_user_path(sanitize_untrusted_text(pid_exe))
                pe_ver = get_pe_file_version(pid_exe)
                if pe_ver and pe_ver != "unknown":
                    detected_version = pe_ver

    if not detected_version:
        detected_version = "unknown"

    window_entry: dict[str, Any] = {
        "id": "main",
        "title": target_title,
        "process": target_process,
        "source": "win_gui_status",
        "confidence": 1.0,
    }
    if target_hwnd:
        window_entry["hwnd"] = target_hwnd
    if probe_meta.get("class_name"):
        window_entry["class_name"] = sanitize_untrusted_text(str(probe_meta["class_name"]))
    if "maximized" in target_win:
        window_entry["maximized"] = bool(target_win["maximized"])
    if "minimized" in target_win:
        window_entry["minimized"] = bool(target_win["minimized"])
    if _rect_valid(win_rect):
        window_entry["rect"] = [int(round(v)) for v in win_rect]

    controls: list[dict[str, Any]] = []
    hotkey_candidates: list[tuple[str, dict[str, Any]]] = []
    matched_probe_indices: set[int] = set()
    raw_combined_for_menus: list[dict[str, Any]] = []

    for base_el in base_elements:
        merged_raw = dict(base_el)
        source = "win_gui_uia"
        confidence = 0.85
        enriched = _match_enriched_element(base_el, probe_elements)
        if enriched is not None:
            matched_probe_indices.add(id(enriched))
            for k in (
                "class_name",
                "help_text",
                "tooltip",
                "accelerator_key",
                "access_key",
                "is_password",
                "parent_role",
                "enum_values",
                "options",
                "values",
                "children",
            ):
                if enriched.get(k) not in (None, "", []):
                    merged_raw[k] = enriched[k]
            source = "uia_direct"
            confidence = 0.95
        raw_combined_for_menus.append(merged_raw)
        ctrl, hk = _build_control_entry(
            merged_raw,
            win_rect=win_rect,
            source=source,
            confidence=confidence,
            window_id="main",
            extra_deny_patterns=extra_deny_patterns,
            allow_labels=allow_labels,
        )
        controls.append(ctrl)
        if hk is not None:
            hotkey_candidates.append(hk)

    # Append direct UIA elements that win_gui_uia did not surface (e.g. non-interactive MenuBar/Accelerator nodes).
    for pe in probe_elements:
        if id(pe) in matched_probe_indices:
            continue
        raw_combined_for_menus.append(dict(pe))
        ctrl, hk = _build_control_entry(
            pe,
            win_rect=win_rect,
            source="uia_direct",
            confidence=0.9,
            window_id="main",
            extra_deny_patterns=extra_deny_patterns,
            allow_labels=allow_labels,
        )
        controls.append(ctrl)
        if hk is not None:
            hotkey_candidates.append(hk)

    # Attach child ListItem/ComboBoxItem enum values referencing a parent ComboBox/List by parent_id/parent_name.
    children_by_parent: dict[str, list[str]] = {}
    for raw_el in raw_combined_for_menus:
        p_ref = str(raw_el.get("parent_id") or raw_el.get("parent_name") or "").strip()
        if not p_ref:
            continue
        if raw_el.get("role") in ("ListItem", "ComboBoxItem", "MenuItem"):
            nm = sanitize_untrusted_text(str(raw_el.get("name", ""))).strip()
            if nm:
                children_by_parent.setdefault(p_ref, []).append(nm)
    if children_by_parent:
        for ctrl in controls:
            if ctrl.get("role") not in _CONTROL_ENUM_ROLES:
                continue
            vals: list[str] = list(ctrl.get("enum_values") or [])
            seen_vals = {v.lower() for v in vals}
            for key in (ctrl.get("automation_id", ""), ctrl.get("id", ""), ctrl.get("name", "")):
                if not key:
                    continue
                for nm in children_by_parent.get(key, ()):
                    if nm.lower() not in seen_vals:
                        seen_vals.add(nm.lower())
                        vals.append(nm)
            if vals:
                ctrl["enum_values"] = vals[:50]

    # Top-level menu entries discovered passively.
    menus_out: list[dict[str, Any]] = []
    seen_top_menus: set[str] = set()
    top_menu_candidates: list[dict[str, Any]] = []

    for raw in raw_combined_for_menus:
        if not _is_top_level_menu_candidate(raw, win_rect):
            continue
        raw_name = sanitize_untrusted_text(str(raw.get("name", ""))).strip()
        parsed = parse_menu_label(
            raw_name,
            accelerator_key=str(raw.get("accelerator_key", "")),
            access_key=str(raw.get("access_key", "")),
            help_text=str(raw.get("help_text", "")),
            tooltip=str(raw.get("tooltip", "")),
        )
        key = parsed.clean_name.lower()
        if not key or key in seen_top_menus:
            continue
        seen_top_menus.add(key)
        top_menu_candidates.append(raw)
        verdict = check_destructive_label(
            parsed.clean_name or raw_name,
            extra_deny_patterns=extra_deny_patterns,
            allow_labels=allow_labels,
        )
        hk_verdict = check_dangerous_hotkey(parsed.shortcut) if parsed.shortcut else None
        is_dangerous = verdict.destructive or bool(hk_verdict and hk_verdict.destructive)
        m_entry: dict[str, Any] = {
            "name": raw_name,
            "clean_name": parsed.clean_name,
            "role": "MenuItem",
            "path": [parsed.clean_name],
            "source": "uia_direct" if raw.get("accelerator_key") or raw.get("access_key") or raw.get("parent_role") else "win_gui_uia",
            "confidence": 0.9 if raw.get("parent_role") == "MenuBar" else 0.75,
            "items": [],
        }
        if raw.get("id"):
            m_entry["automation_id"] = sanitize_untrusted_text(str(raw["id"]))
        if parsed.access_key:
            m_entry["access_key"] = parsed.access_key
        if parsed.accelerator_key:
            m_entry["accelerator_key"] = parsed.accelerator_key
        if parsed.shortcut:
            m_entry["shortcut"] = parsed.shortcut
        if "enabled" in raw:
            m_entry["enabled"] = bool(raw["enabled"])
        top_enum_vals = _extract_enum_values(raw)
        if top_enum_vals:
            m_entry["enum_values"] = top_enum_vals
        if is_dangerous:
            m_entry["destructive"] = True
            m_entry["requires_confirm"] = True
            m_entry["skipped_reason"] = verdict.reason if verdict.destructive else (hk_verdict.reason if hk_verdict else "dangerous_hotkey")
        menus_out.append(m_entry)

    menu_walk_report: dict[str, Any] | None = None

    # Safe top-level menu walker (mode="menus").
    if norm_mode == "menus":
        baseline_fps = {_control_fingerprint(el) for el in base_elements}
        opened_count = 0
        skipped_destructive: list[str] = []
        skipped_unselected: list[str] = []
        failed_menus: list[dict[str, Any]] = []
        total_esc = 0
        all_cleanups_ok = True
        target_menu_filter: set[str] | None = None
        if menus is not None:
            target_menu_filter = {_normalize_menu_token(str(m)) for m in menus if str(m).strip()}

        selected_menus: list[dict[str, Any]] = []
        for menu_entry in menus_out:
            if target_menu_filter is not None:
                cand_clean = _normalize_menu_token(menu_entry.get("clean_name", ""))
                cand_raw = _normalize_menu_token(menu_entry.get("name", ""))
                if cand_clean not in target_menu_filter and cand_raw not in target_menu_filter:
                    skipped_unselected.append(menu_entry.get("clean_name", menu_entry["name"]))
                    continue
            selected_menus.append(menu_entry)

        for menu_entry in selected_menus[: max(1, int(max_menus))]:
            menu_name = menu_entry["name"]
            clean_name = menu_entry.get("clean_name", menu_name)
            if menu_entry.get("destructive"):
                skipped_destructive.append(clean_name)
                continue
            if menu_entry.get("enabled") is False:
                menu_entry["skipped_reason"] = "disabled"
                continue

            # Guard: ensure target process is still foreground before touching a menu.
            st_check = backend.call("win_gui_status", {})
            active_proc = normalize_process_name(str((st_check.get("screen") or {}).get("active_process", ""))).lower()
            if active_proc != target_process.lower():
                warnings.append(
                    f"stopped menu walk before '{clean_name}': foreground switched to '{active_proc}'"
                )
                failed_menus.append({"menu": clean_name, "error_code": "wrong_target", "active_process": active_proc})
                break

            opened = False
            cleanup_ok = True
            try:
                click_res = backend.call(
                    "win_gui_click_uia",
                    {
                        "query": menu_name,
                        "role": "MenuItem",
                        "expect_process": target_process,
                        "depth": max(8, min(16, int(depth))),
                        "max": max(80, min(300, int(max_elements))),
                        "wait_ms": 200,
                    },
                )
                if click_res.get("ok"):
                    opened = True
                elif menu_entry.get("access_key") and click_res.get("error_code") == "element_not_found":
                    key_res = backend.call(
                        "win_gui_key",
                        {"combo": menu_entry["access_key"], "wait_ms": 200},
                    )
                    opened = bool(key_res.get("ok"))
                else:
                    failed_menus.append(
                        {
                            "menu": clean_name,
                            "error_code": click_res.get("error_code", "open_failed"),
                            "error": click_res.get("error", ""),
                        }
                    )
                    continue

                if not opened:
                    failed_menus.append({"menu": clean_name, "error_code": "open_failed"})
                    continue

                opened_count += 1
                sub_uia = backend.call(
                    "win_gui_uia",
                    {
                        "depth": max(1, min(16, int(depth))),
                        "max": max(1, min(300, int(max_elements))),
                        "timeout_ms": max(200, min(10000, int(timeout_ms))),
                    },
                )
                sub_raw_elems = list(sub_uia.get("elements") or []) if sub_uia.get("ok") else []

                # Optional caller-supplied enrichment hook for open popup menu items.
                sub_probe_elems: list[dict[str, Any]] = []
                if probe_fn is not None:
                    sp = probe_fn(
                        process=target_process,
                        pid=target_pid,
                        hwnd=target_hwnd,
                        depth=depth,
                        max_elements=max_elements,
                        timeout_ms=min(timeout_ms, 2500),
                    )
                    if sp.get("ok"):
                        sub_probe_elems = list(sp.get("elements") or [])

                seen_sub_names: set[str] = set()
                items: list[dict[str, Any]] = []

                def _ingest_sub(raw_item: dict[str, Any], src: str, conf: float) -> None:
                    if raw_item.get("role") != "MenuItem":
                        return
                    fp = _control_fingerprint(raw_item)
                    if fp in baseline_fps:
                        return
                    rname = sanitize_untrusted_text(str(raw_item.get("name", ""))).strip()
                    if not rname or rname.lower() == clean_name.lower() or rname.lower() in seen_top_menus:
                        return
                    enriched_sub = _match_enriched_element(raw_item, sub_probe_elems) if src == "menu_walk" else None
                    accel = str((enriched_sub or raw_item).get("accelerator_key", ""))
                    access = str((enriched_sub or raw_item).get("access_key", ""))
                    help_txt = str((enriched_sub or raw_item).get("help_text", "") or raw_item.get("help_text", ""))
                    tooltip_txt = str((enriched_sub or raw_item).get("tooltip", "") or raw_item.get("tooltip", ""))
                    parsed_sub = parse_menu_label(
                        rname,
                        accelerator_key=accel,
                        access_key=access,
                        help_text=help_txt,
                        tooltip=tooltip_txt,
                    )
                    sub_key = parsed_sub.clean_name.lower()
                    if not sub_key or sub_key in seen_sub_names:
                        return
                    seen_sub_names.add(sub_key)
                    verdict_sub = check_destructive_label(
                        parsed_sub.clean_name or rname,
                        extra_deny_patterns=extra_deny_patterns,
                        allow_labels=allow_labels,
                    )
                    hk_verdict_sub = check_dangerous_hotkey(parsed_sub.shortcut) if parsed_sub.shortcut else None
                    is_sub_dangerous = verdict_sub.destructive or bool(hk_verdict_sub and hk_verdict_sub.destructive)
                    sub_entry: dict[str, Any] = {
                        "name": rname,
                        "clean_name": parsed_sub.clean_name,
                        "role": "MenuItem",
                        "path": [clean_name, parsed_sub.clean_name],
                        "source": "uia_direct" if parsed_sub.accelerator_key else src,
                        "confidence": 0.95 if parsed_sub.accelerator_key else conf,
                    }
                    aid = sanitize_untrusted_text(str(raw_item.get("id", (enriched_sub or {}).get("id", ""))))
                    if aid:
                        sub_entry["automation_id"] = aid
                    if parsed_sub.access_key:
                        sub_entry["access_key"] = parsed_sub.access_key
                    if parsed_sub.accelerator_key:
                        sub_entry["accelerator_key"] = parsed_sub.accelerator_key
                    if parsed_sub.shortcut:
                        sub_entry["shortcut"] = parsed_sub.shortcut
                        hk_slug = slugify_action_name(parsed_sub.clean_name)
                        if hk_slug:
                            hk_obj: dict[str, Any] = {
                                "combo": parsed_sub.shortcut,
                                "description": f"{clean_name} -> {parsed_sub.clean_name}",
                                "menu_path": [clean_name, parsed_sub.clean_name],
                                "source": _hotkey_source_for_schema(parsed_sub.shortcut_source),
                                "confidence": 0.95 if parsed_sub.accelerator_key else (0.85 if parsed_sub.shortcut_source == "menu_label" else 0.75),
                            }
                            if is_sub_dangerous:
                                hk_obj["destructive"] = True
                            hotkey_candidates.append((hk_slug, hk_obj))
                    if "enabled" in raw_item:
                        sub_entry["enabled"] = bool(raw_item["enabled"])
                    sub_enum_vals = _extract_enum_values(enriched_sub or raw_item)
                    if sub_enum_vals:
                        sub_entry["enum_values"] = sub_enum_vals
                    if is_sub_dangerous:
                        sub_entry["destructive"] = True
                        sub_entry["requires_confirm"] = True
                        sub_entry["skipped_reason"] = (
                            verdict_sub.reason
                            if verdict_sub.destructive
                            else (hk_verdict_sub.reason if hk_verdict_sub else "dangerous_hotkey")
                        )
                    items.append(sub_entry)

                for raw_it in sub_raw_elems:
                    _ingest_sub(raw_it, "menu_walk", 0.85)
                for raw_it in sub_probe_elems:
                    _ingest_sub(raw_it, "uia_direct", 0.9)

                menu_entry["items"] = items
                if items:
                    menu_enum_vals = _extract_enum_values({"role": "MenuItem"}, submenu_items=items)
                    if menu_enum_vals:
                        menu_entry["enum_values"] = menu_enum_vals
                menu_entry["source"] = "menu_walk"
                menu_entry["confidence"] = 0.9 if items else 0.75
            finally:
                if opened:
                    cleanup_ok, esc_sent = _cleanup_menu_mode(backend)
                    total_esc += esc_sent
                    if not cleanup_ok:
                        all_cleanups_ok = False
                        warnings.append(f"menu cleanup via Esc did not clear menu mode after '{clean_name}'")

        menu_walk_report = {
            "opened_menus": opened_count,
            "skipped_destructive": skipped_destructive,
            "failed_menus": failed_menus,
            "esc_sent": total_esc,
            "cleanup_ok": all_cleanups_ok,
        }
        if target_menu_filter is not None:
            menu_walk_report["targeted_menus"] = sorted(target_menu_filter)
            menu_walk_report["skipped_unselected"] = skipped_unselected

    dialog_tab_report: dict[str, Any] | None = None
    if norm_mode == "dialog_tab":
        tab_limit = max(1, int(max_steps))
        tab_uia_params = {
            "depth": max(1, min(16, int(depth))),
            "max": max(1, min(300, int(max_elements))),
            "timeout_ms": max(200, min(10000, int(timeout_ms))),
        }
        seen_sigs: set[tuple[str, str, tuple[int, ...]]] = set()
        tab_order: list[dict[str, Any]] = []
        tab_trap_detected = False
        stop_reason = "max_steps"
        unchanged_streak = 0
        steps_taken = 0

        def _attach_tab_index(el: dict[str, Any], tab_idx: int) -> dict[str, Any]:
            aid = sanitize_untrusted_text(str(el.get("automation_id") or el.get("id") or "")).strip()
            name = sanitize_untrusted_text(str(el.get("name", ""))).strip()
            role = sanitize_untrusted_text(str(el.get("role", "Unknown"))).strip()
            matched_ctrl: dict[str, Any] | None = None
            for ctrl in controls:
                if aid and ctrl.get("automation_id") == aid:
                    matched_ctrl = ctrl
                    break
                if name and ctrl.get("name") == name and ctrl.get("role") == role:
                    matched_ctrl = ctrl
                    break
            if matched_ctrl is not None:
                matched_ctrl["tab_index"] = tab_idx
            else:
                new_ctrl, _ = _build_control_entry(
                    el,
                    win_rect=win_rect,
                    source="win_gui_uia",
                    confidence=0.85,
                    window_id="main",
                    extra_deny_patterns=extra_deny_patterns,
                    allow_labels=allow_labels,
                )
                new_ctrl["tab_index"] = tab_idx
                controls.append(new_ctrl)
            rec: dict[str, Any] = {"tab_index": tab_idx, "role": role, "name": name}
            if aid:
                rec["automation_id"] = aid
            return rec

        prev_el = _find_focused_element(base_elements, uia_screen)
        prev_sig = _focus_signature(prev_el)
        if prev_el is not None and prev_sig is not None:
            seen_sigs.add(prev_sig)
            tab_order.append(_attach_tab_index(prev_el, 0))

        for _ in range(tab_limit):
            key_res = backend.call("win_gui_key", {"combo": "Tab", "wait_ms": 100})
            if not key_res.get("ok"):
                stop_reason = key_res.get("error_code", "key_failed")
                break
            steps_taken += 1
            step_uia = backend.call("win_gui_uia", tab_uia_params)
            if not step_uia.get("ok"):
                stop_reason = step_uia.get("error_code", "uia_failed")
                break
            cur_elems = list(step_uia.get("elements") or [])
            cur_el = _find_focused_element(cur_elems, step_uia.get("screen") or {})
            cur_sig = _focus_signature(cur_el)

            if cur_sig is None or cur_sig == prev_sig:
                unchanged_streak += 1
                if unchanged_streak >= 2:
                    tab_trap_detected = True
                    stop_reason = "tab_trap"
                    warnings.append(f"Tab trap detected after {steps_taken} Tab step(s)")
                    break
                prev_sig = cur_sig
                continue

            unchanged_streak = 0
            if cur_sig in seen_sigs:
                stop_reason = "cycle_detected"
                break
            seen_sigs.add(cur_sig)
            tab_order.append(_attach_tab_index(cur_el, len(tab_order)))
            prev_sig = cur_sig

        nav_macro: dict[str, Any] | None = None
        if tab_order:
            nav_steps = [
                {
                    "action": "key",
                    "anchor": "hotkey",
                    "combo": "Tab",
                    "description": f"Tab to {entry.get('name') or entry.get('role') or f'index {entry['tab_index']}'}",
                }
                for entry in tab_order[1:]
            ]
            if not nav_steps:
                nav_steps = [{"action": "key", "anchor": "hotkey", "combo": "Tab", "description": "Advance focus"}]
            nav_macro = {
                "description": f"Keyboard Tab navigation across {len(tab_order)} dialog control(s)",
                "params": [],
                "steps": nav_steps[:100],
            }

        dialog_tab_report = {
            "tab_order": tab_order,
            "steps_taken": steps_taken,
            "max_steps": tab_limit,
            "tab_trap_detected": tab_trap_detected,
            "stop_reason": stop_reason,
            "synthesized_macro": nav_macro,
        }

    engine = detect_app_engine(
        process=target_process,
        window_class=str(window_entry.get("class_name", "")),
        framework=framework,
        executable=raw_executable or executable,
        elements=raw_combined_for_menus,
    )
    ui_state_hash = compute_ui_state_hash(raw_combined_for_menus)

    now = utc_now_iso()
    profile: dict[str, Any] = {
        "schema_version": PROFILE_SCHEMA_VERSION,
        "process": target_process,
        "version": detected_version,
        "display_name": target_process,
        "app": {"engine": engine},
        "ui_state_hash": ui_state_hash,
        "generated_at": now,
        "updated_at": now,
        "source_tool": f"win-gui-discover/{PACKAGE_VERSION} + win-ssh-gui/{win_ssh_gui_version}",
        "anchor_fallback_order": list(DEFAULT_ANCHOR_FALLBACK_ORDER),
        "windows": [window_entry],
        "menus": menus_out,
        "hotkeys": deduplicate_hotkeys(hotkey_candidates),
        "controls": controls,
        "macros": {},
    }
    if executable:
        profile["executable"] = executable
    if framework:
        profile["framework"] = framework

    if existing_profile is not None:
        profile = merge_profiles(existing_profile, profile)

    if synthesize_macros:
        profile["macros"] = synthesize_starter_macros(profile)
        if dialog_tab_report is not None and dialog_tab_report.get("synthesized_macro"):
            profile["macros"].setdefault("dialog_tab_nav", dialog_tab_report["synthesized_macro"])

    schema_errors = validate_profile(profile)
    if schema_errors:
        return {
            "ok": False,
            "error_code": "invalid_profile",
            "error": "Generated profile failed schema validation",
            "validation_errors": schema_errors[:10],
        }

    result: dict[str, Any] = {
        "ok": True,
        "mode": norm_mode,
        "engine": engine,
        "ui_state_hash": ui_state_hash,
        "profile": profile,
        "summary": {
            "process": target_process,
            "version": detected_version,
            "engine": engine,
            "ui_state_hash": ui_state_hash,
            "windows": len(profile["windows"]),
            "menus": len(profile["menus"]),
            "menu_items": sum(len(m.get("items", [])) for m in profile["menus"]),
            "hotkeys": len(profile["hotkeys"]),
            "controls": len(profile["controls"]),
            "macros": len(profile["macros"]),
            "uia_enriched": bool(probe_elements),
            "filtered_hidden_menu_items": filtered_hidden_menu_items,
            "is_browser": is_browser,
            "dom_elements_found": dom_elements_found,
            "recommended_anchor_order": (
                ["api_cli", "hotkey", "relative_coords", "vision", "uia"]
                if (is_browser and dom_elements_found == 0)
                else list(DEFAULT_ANCHOR_FALLBACK_ORDER)
            ),
        },
        "warnings": warnings,
    }
    if menu_walk_report is not None:
        result["menu_walk"] = menu_walk_report
    if dialog_tab_report is not None:
        result["dialog_tab"] = dialog_tab_report
        result["tab_trap_detected"] = dialog_tab_report["tab_trap_detected"]
    return result
