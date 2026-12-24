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


def test_get_pe_file_version_real_and_fallback(tmp_path):
    import sys

    from win_gui_discover.discover import get_pe_file_version

    assert get_pe_file_version(None) == "unknown"
    assert get_pe_file_version("") == "unknown"
    assert get_pe_file_version(tmp_path / "does_not_exist.exe") == "unknown"
    fake = tmp_path / "not_a_pe.exe"
    fake.write_bytes(b"not a valid pe binary")
    assert get_pe_file_version(fake) == "unknown"

    if sys.platform == "win32":
        ver = get_pe_file_version(r"C:\Windows\System32\kernel32.dll")
        assert ver != "unknown"
        assert len(ver.split(".")) >= 3


def test_discover_targeted_menus_and_auto_focus():
    backend = _notepad_mock()
    # Start with WindowsTerminal active so mode="menus" must auto-focus Notepad.
    backend.active_window = backend.windows[1]

    res = win_gui_discover(backend, process="Notepad", mode="menus", menus=["&Edit"], uia_enrich=False)
    assert res["ok"] is True
    assert validate_profile(res["profile"]) == []
    assert any(name == "win_gui_focus" for name, _ in backend.calls)

    walk = res["menu_walk"]
    assert walk["opened_menus"] == 1
    assert walk["targeted_menus"] == ["edit"]
    assert "File" in walk["skipped_unselected"]
    assert "Delete" in walk["skipped_unselected"]
    clicked = [args["query"] for name, args in backend.calls if name == "win_gui_click_uia"]
    assert clicked == ["Edit"]

    # mode="passive" remains strictly non-intrusive by default even when target is inactive.
    backend2 = _notepad_mock()
    backend2.active_window = backend2.windows[1]
    res_passive = win_gui_discover(backend2, process="Notepad", mode="passive", uia_enrich=False)
    assert res_passive["ok"] is False and res_passive["error_code"] == "wrong_target"
    assert all(name != "win_gui_focus" for name, _ in backend2.calls)

    # Explicit auto_focus=True overrides passive default when requested.
    res_passive_foc = win_gui_discover(backend2, process="Notepad", mode="passive", auto_focus=True, uia_enrich=False)
    assert res_passive_foc["ok"] is True
    assert any(name == "win_gui_focus" for name, _ in backend2.calls)


def test_discover_engine_state_hash_requires_confirm_enum_values_and_starter_macros():
    from win_gui_discover.discover import compute_ui_state_hash, detect_app_engine, synthesize_starter_macros

    assert detect_app_engine(window_class="Qt5QWindowIcon", process="audacity") == "qt"
    assert detect_app_engine(window_class="HwndWrapper[MyApp;;abc]") == "wpf"
    assert detect_app_engine(window_class="WindowsForms10.Window.8.app.0") == "winforms"
    assert detect_app_engine(window_class="Chrome_WidgetWin_1", executable=r"C:\Apps\VSCode\resources\app.asar") == "electron"
    assert detect_app_engine(window_class="SunAwtFrame", process="javaw") == "java_swing"
    assert detect_app_engine(process="AnyLogic", window_class="SWT_Window0") == "eclipse"
    assert detect_app_engine(window_class="Chrome_WidgetWin_1", framework="WebView2") == "webview2"
    assert detect_app_engine(window_class="UnrealWindow", process="game") == "directx"
    assert detect_app_engine(framework="WinUI3") == "uwp"
    assert detect_app_engine(window_class="#32770") == "win32"
    assert detect_app_engine(process="mystery_app") == "unknown"

    els_a = [
        {"role": "Button", "name": "OK", "id": "ok", "enabled": True},
        {"role": "MenuItem", "name": "Hidden", "id": "hid", "enabled": True, "offscreen": True},
    ]
    els_b = [
        {"role": "Button", "name": "OK", "id": "ok", "enabled": True},
    ]
    h_a = compute_ui_state_hash(els_a)
    h_b = compute_ui_state_hash(els_b)
    assert len(h_a) == 16 and h_a == h_b
    h_disabled = compute_ui_state_hash([{"role": "Button", "name": "OK", "id": "ok", "enabled": False}])
    assert h_disabled != h_a

    backend = MockGuiBackend(
        windows=[{"process": "Audacity", "pid": 555, "title": "Audacity", "rect": [0, 0, 1200, 800]}],
        base_elements=[
            {"index": 1, "role": "MenuItem", "name": "File", "id": "FileMenu", "enabled": True, "rect": [10, 30, 40, 24]},
            {
                "index": 2,
                "role": "ComboBox",
                "name": "Sample Rate",
                "id": "SampleRate",
                "enabled": True,
                "rect": [10, 80, 120, 24],
                "enum_values": ["44100", "48000"],
            },
            {
                "index": 3,
                "role": "Button",
                "name": "Export",
                "id": "ExportBtn",
                "tooltip": "Export Audio (Ctrl+Shift+E)",
                "enabled": True,
                "rect": [150, 80, 80, 24],
            },
        ],
        menu_items={
            "File": [
                {"index": 10, "role": "MenuItem", "name": "Export Audio...\tCtrl+Shift+E", "id": "ExportAudio", "enabled": True},
                {"index": 11, "role": "MenuItem", "name": "Quit\tCtrl+Q", "id": "Quit", "enabled": True},
            ]
        },
    )

    def probe_qt(**_kwargs):
        return {
            "ok": True,
            "window": {"class_name": "Qt5QWindowIcon", "file_version": "3.7.1"},
            "elements": [],
        }

    res = win_gui_discover(backend, process="Audacity", mode="menus", probe_fn=probe_qt)
    assert res["ok"] is True
    assert validate_profile(res["profile"]) == []
    assert res["engine"] == "qt"
    assert res["profile"]["app"]["engine"] == "qt"
    assert len(res["ui_state_hash"]) == 16
    assert res["profile"]["ui_state_hash"] == res["ui_state_hash"]
    assert res["summary"]["macros"] > 0

    sr_ctrl = next(c for c in res["profile"]["controls"] if c.get("automation_id") == "SampleRate")
    assert sr_ctrl["enum_values"] == ["44100", "48000"]

    export_ctrl = next(c for c in res["profile"]["controls"] if c.get("automation_id") == "ExportBtn")
    assert export_ctrl["shortcut"] == "Ctrl+Shift+E"

    file_menu = next(m for m in res["profile"]["menus"] if m["clean_name"] == "File")
    assert file_menu["enum_values"] == ["Export Audio...", "Quit"]
    quit_item = next(it for it in file_menu["items"] if it["clean_name"] == "Quit")
    assert quit_item["destructive"] is True and quit_item["requires_confirm"] is True

    macros = res["profile"]["macros"]
    assert "open_file_export_audio" in macros
    assert macros["open_file_export_audio"]["steps"][0]["combo"] == "Ctrl+Shift+E"
    assert "close_no_save" in macros
    assert macros["close_no_save"]["destructive"] is True
    assert macros["close_no_save"]["require_confirm"] is True

    # Existing macros are never overwritten by synthesize_starter_macros.
    custom = {"open_file_export_audio": {"description": "custom", "steps": [{"action": "sleep", "ms": 10}]}}
    res_profile = dict(res["profile"], macros=custom)
    merged_macros = synthesize_starter_macros(res_profile)
    assert merged_macros["open_file_export_audio"]["description"] == "custom"

    # synthesize_macros=False leaves macros empty.
    res_no_macros = win_gui_discover(backend, process="Audacity", mode="passive", probe_fn=probe_qt, synthesize_macros=False)
    assert res_no_macros["ok"] is True
    assert res_no_macros["profile"]["macros"] == {}


def test_discover_dialog_tab_cycle_and_tab_trap():
    # Case 1: Normal 3-control Tab cycle stops on cycle_detected.
    focus_ring = [
        {"role": "Edit", "name": "Host", "id": "host_edit", "rect": [10, 40, 200, 24], "enabled": True},
        {"role": "Edit", "name": "Port", "id": "port_edit", "rect": [10, 70, 200, 24], "enabled": True},
        {"role": "Button", "name": "Connect", "id": "conn_btn", "rect": [10, 110, 90, 28], "enabled": True},
    ]
    backend = MockGuiBackend(
        windows=[{"process": "MyDlg", "pid": 100, "title": "Connect Dialog", "rect": [0, 0, 400, 300]}],
        base_elements=[dict(e) for e in focus_ring],
    )
    idx = {"pos": 0}
    orig_call = backend.call

    def tab_call(tool_name, arguments=None):
        if tool_name == "win_gui_key" and (arguments or {}).get("combo") == "Tab":
            idx["pos"] = (idx["pos"] + 1) % len(focus_ring)
            return {"ok": True, "action": "key"}
        resp = orig_call(tool_name, arguments)
        if tool_name == "win_gui_uia":
            elems = []
            for i, el in enumerate(focus_ring):
                copy_el = dict(el)
                copy_el["has_keyboard_focus"] = (i == idx["pos"])
                elems.append(copy_el)
            resp["elements"] = elems
        return resp

    backend.call = tab_call  # type: ignore[method-assign]
    res = win_gui_discover(backend, process="MyDlg", mode="dialog_tab", max_steps=10, uia_enrich=False)
    assert res["ok"] is True
    assert validate_profile(res["profile"]) == []
    assert res["tab_trap_detected"] is False
    dt = res["dialog_tab"]
    assert dt["stop_reason"] == "cycle_detected"
    assert [e["name"] for e in dt["tab_order"]] == ["Host", "Port", "Connect"]
    port_ctrl = next(c for c in res["profile"]["controls"] if c.get("automation_id") == "port_edit")
    assert port_ctrl["tab_index"] == 1
    assert "dialog_tab_nav" in res["profile"]["macros"]

    # Case 2: Tab trap (focus never leaves element) stops after 2 unchanged focuses.
    trap_backend = MockGuiBackend(
        windows=[{"process": "TrapApp", "pid": 200, "title": "Trap Dialog", "rect": [0, 0, 400, 300]}],
        base_elements=[{"role": "Edit", "name": "Stuck", "id": "stuck_edit", "rect": [10, 40, 200, 24], "has_keyboard_focus": True}],
    )
    trap_res = win_gui_discover(trap_backend, process="TrapApp", mode="dialog_tab", max_steps=20, uia_enrich=False)
    assert trap_res["ok"] is True
    assert trap_res["tab_trap_detected"] is True
    assert trap_res["dialog_tab"]["stop_reason"] == "tab_trap"
    assert trap_res["dialog_tab"]["steps_taken"] == 2


def test_scan_tab_controls_restores_original_tab():
    from win_gui_discover.discover import scan_tab_controls

    tabs_spec = [
        {"role": "TabItem", "name": "General", "id": "tab_gen", "selected": False, "enabled": True},
        {"role": "TabItem", "name": "Audio", "id": "tab_aud", "selected": True, "enabled": True},
        {"role": "TabItem", "name": "Disabled", "id": "tab_dis", "selected": False, "enabled": False},
    ]
    per_tab_body = {
        "General": [{"role": "CheckBox", "name": "Auto Start", "id": "cb_auto", "enabled": True}],
        "Audio": [{"role": "ComboBox", "name": "Device", "id": "cb_dev", "enabled": True}],
    }
    state = {"current": "Audio"}
    clicked: list[str] = []

    class FakeTabBackend:
        def call(self, tool_name, arguments=None):
            args = dict(arguments or {})
            if tool_name == "win_gui_click_uia":
                q = args.get("query", "")
                clicked.append(q)
                if q in per_tab_body:
                    state["current"] = q
                    return {"ok": True}
                return {"ok": False, "error_code": "element_not_found"}
            if tool_name == "win_gui_uia":
                cur_tabs = [dict(t, selected=(t["name"] == state["current"])) for t in tabs_spec]
                return {"ok": True, "elements": cur_tabs + per_tab_body[state["current"]]}
            return {"ok": False}

    res = scan_tab_controls(FakeTabBackend(), expect_process="MyApp")
    assert res["ok"] is True
    assert res["original_tab"] == "Audio"
    assert res["restored_tab"] == "Audio"
    assert res["restore_ok"] is True
    assert state["current"] == "Audio"
    assert clicked == ["General", "Audio", "Audio"]
    gen_tab = next(t for t in res["tabs"] if t["name"] == "General")
    assert gen_tab["controls"][0]["name"] == "Auto Start"
    assert gen_tab["controls"][0]["tab_index"] == 0
    dis_tab = next(t for t in res["tabs"] if t["name"] == "Disabled")
    assert dis_tab["skipped_reason"] == "disabled"


def test_detect_and_invoke_command_palette():
    from win_gui_discover.discover import detect_command_palette, invoke_command_palette

    assert detect_command_palette("blender")["hotkey"] == "F3"
    assert detect_command_palette("Code.exe")["hotkey"] == "Ctrl+Shift+P"
    assert detect_command_palette("gimp-2.10")["hotkey"] == "/"
    assert detect_command_palette("WINWORD")["hotkey"] == "Alt+Q"
    assert detect_command_palette("Obsidian")["hotkey"] == "Ctrl+K"
    assert detect_command_palette("Slack")["hotkey"] == "Ctrl+K"
    assert detect_command_palette("Discord")["hotkey"] == "Ctrl+K"
    assert detect_command_palette("unknown_tool_xyz") is None

    custom_profile = {"process": "CustomApp", "app": {"command_palette": {"hotkey": "Ctrl+P", "method": "hotkey"}}}
    assert detect_command_palette("CustomApp", profile=custom_profile)["hotkey"] == "Ctrl+P"

    backend = MockGuiBackend(windows=[{"process": "Code", "title": "main.py - Visual Studio Code"}])
    res = invoke_command_palette(backend, "Format Document", process_name="Code")
    assert res["ok"] is True
    assert res["hotkey"] == "Ctrl+Shift+P"
    assert ("win_gui_key", {"combo": "Ctrl+Shift+P", "wait_ms": 200}) in backend.calls
    assert ("win_gui_type", {"text": "Format Document", "press_enter": True, "wait_ms": 200}) in backend.calls

    miss = invoke_command_palette(backend, "Do Thing", process_name="mystery_xyz")
    assert miss["ok"] is False and miss["error_code"] == "command_palette_not_found"

    unsafe = invoke_command_palette(backend, "Oops", hotkey="Alt+F4")
    assert unsafe["ok"] is False and unsafe["error_code"] == "unsafe_hotkey"


