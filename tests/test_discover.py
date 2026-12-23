"""Unit tests for win_gui_discover (mode=passive and safe mode=menus)."""

from __future__ import annotations

from win_gui_discover.backend import MockGuiBackend
from win_gui_discover.discover import win_gui_discover
from win_gui_discover.schema import validate_profile


def _notepad_mock() -> MockGuiBackend:
    windows = [
        {"process": "Notepad", "pid": 4242, "title": "Untitled - Notepad", "rect": [100, 100, 1000, 700], "maximized": False, "minimized": False},
        {"process": "WindowsTerminal", "pid": 1111, "title": "pwsh", "rect": [0, 0, 800, 600], "maximized": False, "minimized": False},
    ]
    base_elements = [
        {"index": 1, "role": "MenuItem", "name": "File", "id": "FileMenu", "enabled": True, "rect": [110, 130, 40, 24], "center": [130, 142]},
        {"index": 2, "role": "MenuItem", "name": "Edit", "id": "EditMenu", "enabled": True, "rect": [155, 130, 40, 24], "center": [175, 142]},
        {"index": 3, "role": "MenuItem", "name": "Delete", "id": "DeleteMenu", "enabled": True, "rect": [200, 130, 50, 24], "center": [225, 142]},
        {"index": 4, "role": "Document", "name": "Text editor", "id": "RichEditD2DPT", "enabled": True, "rect": [102, 160, 996, 600], "center": [600, 460]},
    ]
    menu_items = {
        "File": [
            {"index": 10, "role": "MenuItem", "name": "New tab\tCtrl+N", "id": "NewTab", "enabled": True, "rect": [110, 155, 160, 24]},
            {"index": 11, "role": "MenuItem", "name": "Open\tCtrl+O", "id": "Open", "enabled": True, "rect": [110, 179, 160, 24]},
            {"index": 12, "role": "MenuItem", "name": "Exit\tAlt+F4", "id": "Exit", "enabled": True, "rect": [110, 203, 160, 24]},
        ],
        "Edit": [
            {"index": 20, "role": "MenuItem", "name": "Undo", "id": "Undo", "enabled": True, "rect": [155, 155, 160, 24]},
            {"index": 21, "role": "MenuItem", "name": "Find", "id": "Find", "enabled": True, "rect": [155, 179, 160, 24]},
        ],
        "Delete": [
            {"index": 30, "role": "MenuItem", "name": "Delete Everything", "id": "Nuke", "enabled": True, "rect": [200, 155, 160, 24]},
        ],
    }
    return MockGuiBackend(
        windows=windows,
        active_window=windows[0],
        base_elements=base_elements,
        menu_items=menu_items,
    )


def test_discover_passive_with_uia_enrichment():
    backend = _notepad_mock()

    def fake_probe(**kwargs):
        return {
            "ok": True,
            "window": {
                "title": "Untitled - Notepad",
                "class_name": "Notepad",
                "framework_id": "WinUI3",
                "hwnd": 123456,
                "executable": "C:\\Program Files\\WindowsApps\\Microsoft.WindowsNotepad_11.2410.21.0\\Notepad.exe",
                "file_version": "11.2410.21.0",
                "rect": [100, 100, 1000, 700],
            },
            "elements": [
                {
                    "role": "MenuItem",
                    "name": "File",
                    "id": "FileMenu",
                    "parent_role": "MenuBar",
                    "access_key": "Alt, F",
                    "accelerator_key": "",
                    "class_name": "MenuBarItem",
                    "enabled": True,
                    "rect": [110, 130, 40, 24],
                },
                {
                    "role": "Button",
                    "name": "Add new tab",
                    "id": "AddTabButton",
                    "accelerator_key": "Ctrl+T",
                    "access_key": "",
                    "help_text": "Open a new tab",
                    "enabled": True,
                    "rect": [260, 105, 32, 32],
                },
            ],
        }

    res = win_gui_discover(backend, process="Notepad", mode="passive", probe_fn=fake_probe)
    assert res["ok"] is True
    prof = res["profile"]
    assert validate_profile(prof) == []
    assert prof["version"] == "11.2410.21.0"
    assert prof["framework"] == "WinUI3"
    assert prof["windows"][0]["hwnd"] == 123456
    assert prof["hotkeys"]["add_new_tab"]["combo"] == "Ctrl+T"
    assert prof["hotkeys"]["add_new_tab"]["source"] == "uia_direct"

    file_ctrl = next(c for c in prof["controls"] if c.get("automation_id") == "FileMenu")
    assert file_ctrl["access_key"] == "Alt+F"
    assert "relative_rect" in file_ctrl
    # Zero clicks in passive mode!
    assert all(name != "win_gui_click_uia" for name, _ in backend.calls)


def test_discover_menus_skips_destructive_and_cleans_up_with_esc():
    backend = _notepad_mock()

    def fake_probe(**kwargs):
        if backend.open_menu == "Edit":
            return {
                "ok": True,
                "window": {"file_version": "11.0", "framework_id": "WinUI3"},
                "elements": [
                    {"role": "MenuItem", "name": "Undo", "id": "Undo", "accelerator_key": "Ctrl+Z", "enabled": True},
                    {"role": "MenuItem", "name": "Find", "id": "Find", "accelerator_key": "Ctrl+F", "enabled": True},
                ],
            }
        return {"ok": True, "window": {"file_version": "11.0", "framework_id": "WinUI3"}, "elements": []}

    res = win_gui_discover(backend, process="Notepad", mode="menus", probe_fn=fake_probe)
    assert res["ok"] is True
    assert validate_profile(res["profile"]) == []

    walk = res["menu_walk"]
    assert walk["opened_menus"] == 2  # File and Edit only
    assert walk["skipped_destructive"] == ["Delete"]
    assert walk["cleanup_ok"] is True
    assert walk["esc_sent"] >= 2
    assert backend.open_menu is None

    # Destructive top-level "Delete" must NEVER have been clicked.
    clicked = [args["query"] for name, args in backend.calls if name == "win_gui_click_uia"]
    assert "File" in clicked and "Edit" in clicked
    assert "Delete" not in clicked

    # Submenu items captured, destructive submenu item flagged.
    file_menu = next(m for m in res["profile"]["menus"] if m["clean_name"] == "File")
    exit_item = next(it for it in file_menu["items"] if it["clean_name"] == "Exit")
    assert exit_item["destructive"] is True
    assert exit_item["shortcut"] == "Alt+F4"
    assert res["profile"]["hotkeys"]["open"]["combo"] == "Ctrl+O"
    assert res["profile"]["hotkeys"]["undo"]["combo"] == "Ctrl+Z"
    assert res["profile"]["hotkeys"]["find"]["combo"] == "Ctrl+F"


def test_discover_menus_cleans_up_even_if_uia_raises():
    backend = _notepad_mock()
    orig_call = backend.call
    uia_count = 0

    def flaky_call(tool_name, arguments=None):
        nonlocal uia_count
        if tool_name == "win_gui_uia":
            uia_count += 1
            if uia_count == 2:
                raise RuntimeError("boom during submenu uia")
        return orig_call(tool_name, arguments)

    backend.call = flaky_call  # type: ignore[method-assign]
    try:
        win_gui_discover(backend, process="Notepad", mode="menus", uia_enrich=False)
    except RuntimeError:
        pass
    assert backend.open_menu is None
    assert any(name == "win_gui_key" and args.get("combo") == "Esc" for name, args in backend.calls)


def test_discover_menus_stops_on_focus_steal():
    backend = _notepad_mock()
    orig_call = backend.call
    status_calls = 0

    def steal_focus(tool_name, arguments=None):
        nonlocal status_calls
        if tool_name == "win_gui_status":
            status_calls += 1
            if status_calls == 3:
                backend.active_window = backend.windows[1]  # WindowsTerminal stole focus right before menu click
        return orig_call(tool_name, arguments)

    backend.call = steal_focus  # type: ignore[method-assign]
    res = win_gui_discover(backend, process="Notepad", mode="menus", uia_enrich=False)
    assert res["ok"] is True
    assert res["menu_walk"]["opened_menus"] == 0
    assert res["menu_walk"]["failed_menus"][0]["error_code"] == "wrong_target"


def test_discover_error_modes():
    locked = MockGuiBackend(locked=True, windows=[{"process": "Notepad", "title": "Notepad"}])
    res_locked = win_gui_discover(locked, process="Notepad", uia_enrich=False)
    assert res_locked["ok"] is False and res_locked["error_code"] == "locked"

    backend = _notepad_mock()
    res_deep = win_gui_discover(backend, process="Notepad", mode="deep", uia_enrich=False)
    assert res_deep["ok"] is False and res_deep["error_code"] == "not_implemented"

    res_missing = win_gui_discover(backend, process="NonExistentApp", uia_enrich=False)
    assert res_missing["ok"] is False and res_missing["error_code"] == "window_not_found"


def test_discover_skips_system_menu_and_clears_winui_popup_host():
    backend = _notepad_mock()
    backend.base_elements.insert(
        0,
        {"index": 0, "role": "MenuItem", "name": "System", "id": "", "enabled": True, "rect": [105, 105, 24, 24]},
    )
    orig_call = backend.call
    esc_count = 0

    def with_popup_host(tool_name, arguments=None):
        nonlocal esc_count
        if tool_name == "win_gui_key" and (arguments or {}).get("combo") == "Esc":
            esc_count += 1
        resp = orig_call(tool_name, arguments)
        if tool_name == "win_gui_status" and backend.open_menu is not None:
            resp["screen"]["in_menu_mode"] = False
            resp["screen"]["in_popup_menu"] = False
            resp["screen"]["modal_popup"] = {"title": "PopupHost", "hwnd": 1}
        elif tool_name == "win_gui_status" and esc_count == 1:
            # Simulate PopupHost still lingering after first Esc -> triggers second Esc.
            resp["screen"]["modal_popup"] = {"title": "PopupHost", "hwnd": 1}
        return resp

    backend.call = with_popup_host  # type: ignore[method-assign]
    res = win_gui_discover(backend, process="Notepad", mode="menus", uia_enrich=False)
    assert res["ok"] is True
    top_names = [m["clean_name"] for m in res["profile"]["menus"]]
    assert "System" not in top_names
    assert res["menu_walk"]["esc_sent"] >= 3  # first menu needed 2 Esc presses to clear PopupHost


def test_discover_browser_truncation_and_hidden_context_menu_filter():
    backend = MockGuiBackend(
        windows=[{"process": "firefox", "pid": 900, "title": "Apartman36/win-ssh-gui — Mozilla Firefox", "rect": [0, 0, 1920, 1020]}],
        base_elements=[
            {"index": 1, "role": "Button", "name": "Back", "enabled": True, "rect": [10, 50, 32, 32]},
            {"index": 2, "role": "MenuItem", "name": "Open Link in New Tab", "enabled": True, "rect": [0, 0, 0, 0]},
            {"index": 3, "role": "MenuItem", "name": "Save Link As…", "enabled": True, "rect": [0, 0, 0, 0]},
            {"index": 4, "role": "MenuItem", "name": "Custom Hidden", "offscreen": True, "enabled": True, "rect": [0, 0, 0, 0]},
        ],
    )
    orig_call = backend.call

    def truncated_uia(tool_name, arguments=None):
        resp = orig_call(tool_name, arguments)
        if tool_name == "win_gui_uia":
            resp["truncated"] = True
        return resp

    backend.call = truncated_uia  # type: ignore[method-assign]
    res = win_gui_discover(backend, process="firefox", mode="passive", uia_enrich=False)
    assert res["ok"] is True
    assert res["summary"]["is_browser"] is True
    assert res["summary"]["dom_elements_found"] == 0
    assert res["summary"]["filtered_hidden_menu_items"] == 3
    assert res["summary"]["recommended_anchor_order"][2] == "relative_coords"
    assert any("0 web DOM elements" in w for w in res["warnings"])
    assert any("truncated" in w for w in res["warnings"])
    assert all(c.get("name") != "Open Link in New Tab" for c in res["profile"]["controls"])


def test_discover_filters_nonzero_rect_firefox_context_menus_and_offscreen_dom():
    backend = MockGuiBackend(
        windows=[{"process": "firefox", "pid": 900, "title": "Repo — Mozilla Firefox", "rect": [0, 0, 1920, 1020]}],
        base_elements=[
            {"index": 1, "role": "MenuItem", "name": "Open Link in New Tab", "enabled": True, "rect": [215, 409, 280, 38]},
            {"index": 2, "role": "MenuItem", "name": "Save Link As…", "enabled": True, "rect": [215, 643, 280, 37]},
            {"index": 3, "role": "MenuItem", "name": "Copy Link", "enabled": True, "rect": [215, 680, 280, 38]},
            {"index": 4, "role": "ListItem", "name": "Hidden Tab", "offscreen": True, "enabled": True, "rect": [0, 0, 100, 30]},
            {"index": 5, "role": "Hyperlink", "name": "Zero Rect Link", "enabled": True, "rect": [10, 10, 0, 0]},
        ],
    )
    res = win_gui_discover(backend, process="firefox", mode="passive", uia_enrich=False)
    assert res["ok"] is True
    assert res["summary"]["filtered_hidden_menu_items"] == 3
    assert res["summary"]["dom_elements_found"] == 0
    assert all(c.get("name") != "Copy Link" for c in res["profile"]["controls"])

    # When a menu IS open, those MenuItems must NOT be filtered out.
    orig_call = backend.call

    def menu_open_uia(tool_name, arguments=None):
        resp = orig_call(tool_name, arguments)
        if tool_name == "win_gui_uia":
            resp["screen"]["in_popup_menu"] = True
        return resp

    backend.call = menu_open_uia  # type: ignore[method-assign]
    res_open = win_gui_discover(backend, process="firefox", mode="passive", uia_enrich=False)
    assert res_open["summary"]["filtered_hidden_menu_items"] == 0
    assert any(c.get("name") == "Copy Link" for c in res_open["profile"]["controls"])


def test_discover_passive_with_coordinated_backend_never_upgrades_to_focus():
    from win_gui_discover.backend import CoordinatedBackend

    windows = [
        {"process": "WindowsTerminal", "pid": 1111, "title": "pwsh", "rect": [0, 0, 800, 600]},
        {"process": "Notepad", "pid": 4242, "title": "Untitled - Notepad", "rect": [100, 100, 1000, 700]},
    ]
    raw = MockGuiBackend(windows=windows, active_window=windows[0])
    coord_backend = CoordinatedBackend(raw)
    res = win_gui_discover(coord_backend, process="Notepad", mode="passive", uia_enrich=False)
    assert res["ok"] is False
    assert res["error_code"] == "wrong_target"
    assert all(name != "win_gui_focus" for name, _ in raw.calls)


def test_discover_redacts_user_home_executable_path():
    backend = _notepad_mock()

    def probe_per_user(**_kwargs):
        return {
            "ok": True,
            "window": {
                "title": "Untitled - Notepad",
                "framework_id": "WinUI3",
                "executable": r"C:\Users\alice\AppData\Local\Programs\CustomApp\app.exe",
                "file_version": "2.0.0",
            },
            "elements": [],
        }

    res = win_gui_discover(backend, process="Notepad", mode="passive", probe_fn=probe_per_user)
    assert res["ok"] is True
    assert res["profile"]["executable"] == r"%USERPROFILE%\AppData\Local\Programs\CustomApp\app.exe"


def test_top_level_menu_candidate_rejects_mid_window_menuitem_without_parent_role():
    from win_gui_discover.discover import _is_top_level_menu_candidate

    win_rect = [0, 0, 1200, 900]
    # Mid-window MenuItem (y=500) without parent_role must NOT be treated as top-level menu bar item.
    mid = {"role": "MenuItem", "name": "Copy Link", "rect": [200, 485, 160, 30]}
    assert _is_top_level_menu_candidate(mid, win_rect) is False
    # Top-band MenuItem (y=40) without parent_role IS accepted.
    top = {"role": "MenuItem", "name": "File", "rect": [20, 30, 50, 24]}
    assert _is_top_level_menu_candidate(top, win_rect) is True
    # Without geometry, parent_role == "" fallback remains allowed.
    no_geom = {"role": "MenuItem", "name": "File"}
    assert _is_top_level_menu_candidate(no_geom, None) is True


def test_discover_reads_native_v26_accelerator_and_access_keys():
    backend = MockGuiBackend(
        windows=[{"process": "Notepad", "pid": 4242, "hwnd": 777, "title": "Untitled - Notepad", "rect": [0, 0, 1000, 700]}],
        base_elements=[
            {"index": 1, "role": "MenuItem", "name": "File", "id": "File", "access_key": "Alt, F", "enabled": True, "rect": [10, 40, 40, 24]},
            {"index": 2, "role": "Button", "name": "Open", "id": "OpenBtn", "accelerator_key": "CTRL+O", "enabled": True, "rect": [60, 40, 40, 24]},
        ],
    )
    res = win_gui_discover(backend, process="Notepad", mode="passive")
    assert res["ok"] is True
    assert res["profile"]["windows"][0]["hwnd"] == 777
    assert res["profile"]["hotkeys"]["open"]["combo"] == "Ctrl+O"
    file_ctrl = next(c for c in res["profile"]["controls"] if c.get("automation_id") == "File")
    assert file_ctrl["access_key"] == "Alt+F"
