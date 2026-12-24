"""Unit tests for win_gui_run_macro compiler and executor."""

from __future__ import annotations

from win_gui_discover.backend import MockGuiBackend
from win_gui_discover.macro import compile_macro, win_gui_run_macro


def _profile_with_macros() -> dict:
    return {
        "schema_version": "1.0",
        "process": "AnyLogic",
        "version": "8.9.10",
        "anchor_fallback_order": ["api_cli", "hotkey", "uia", "relative_coords", "vision"],
        "macros": {
            "open_model": {
                "params": ["path"],
                "steps": [
                    {"action": "focus", "process": "AnyLogic"},
                    {
                        "action": "api_cli",
                        "anchor": "api_cli",
                        "command": ["AnyLogic.exe", "{path}"],
                        "fallbacks": [
                            {
                                "action": "key",
                                "anchor": "hotkey",
                                "combo": "Ctrl+O",
                                "expect_window": "Open model",
                                "timeout_ms": 3000,
                            }
                        ],
                    },
                    {
                        "action": "type",
                        "anchor": "uia",
                        "text": "{path}",
                        "press_enter": True,
                        "verify": "window_title_contains:{basename}",
                    },
                ],
                "post_condition": "active_window:{stem}",
            },
            "click_rel_only": {
                "params": [],
                "steps": [
                    {
                        "action": "click",
                        "anchor": "relative_coords",
                        "relative_coords": [0.5, 0.2],
                    }
                ],
            },
            "click_run_btn": {
                "params": [],
                "steps": [
                    {
                        "action": "click",
                        "anchor": "relative_coords",
                        "relative_coords": [0.5, 0.2],
                        "fallbacks": [
                            {"action": "click_uia", "anchor": "uia", "query": "Run"},
                        ],
                    }
                ],
            },
            "dangerous_exit": {
                "params": [],
                "steps": [{"action": "key", "combo": "Alt+F4"}],
            },
        },
    }


def test_compile_macro_substitutes_guards_and_fallback():
    prof = _profile_with_macros()
    compiled = compile_macro(prof, "open_model", {"path": r"C:\models\Taganka.alp"})
    steps = compiled["payload"]["steps"]

    # 0: focus AnyLogic
    assert steps[0] == {"action": "focus", "query": "AnyLogic"}
    # 1: api_cli skipped -> hotkey Ctrl+O (no duplicate guard since step 0 was focus AnyLogic)
    assert steps[1] == {"action": "key", "combo": "Ctrl+O", "expect_process": "AnyLogic"}
    # 2: expect_window -> wait_for
    assert steps[2]["action"] == "wait_for" and steps[2]["window_title"] == "Open model"
    # 3: strict guard injected before type because step 2 was wait_for(window_title=...)
    assert steps[3]["action"] == "wait_for" and steps[3]["active_window"] == "AnyLogic"
    # 4: type with substituted path and expect_process
    assert steps[4]["action"] == "type"
    assert steps[4]["text"] == r"C:\models\Taganka.alp"
    assert steps[4]["press_enter"] is True
    assert steps[4]["expect_process"] == "AnyLogic"
    # 5: verify -> window_title_contains:{basename}
    assert steps[5]["action"] == "wait_for" and steps[5]["window_title"] == "Taganka.alp"
    # 6: macro post_condition -> active_window:{stem}
    assert steps[6]["action"] == "wait_for" and steps[6]["active_window"] == "Taganka"

    # Anchor audit records skipping api_cli and choosing hotkey.
    assert compiled["anchor_audit"][1]["selected"] == "hotkey"
    assert compiled["anchor_audit"][1]["skipped"][0]["anchor"] == "api_cli"


def test_relative_coords_conversion_and_anchor_preference():
    prof = _profile_with_macros()

    # Without active_window_rect -> relative_coords skipped, falls back to click_uia("Run").
    no_rect = compile_macro(prof, "click_run_btn")
    assert no_rect["payload"]["steps"][0] == {"action": "click_uia", "query": "Run", "expect_process": "AnyLogic"}
    assert no_rect["anchor_audit"][0]["selected"] == "uia"

    # Even with active_window_rect -> anchor_fallback_order prefers uia over relative_coords.
    prefers_uia = compile_macro(prof, "click_run_btn", active_window_rect=[100, 50, 1000, 500])
    assert prefers_uia["payload"]["steps"][0] == {"action": "click_uia", "query": "Run", "expect_process": "AnyLogic"}
    assert prefers_uia["anchor_audit"][0]["selected"] == "uia"

    # When only relative_coords is provided -> computes physical pixels (100+0.5*1000=600, 50+0.2*500=150).
    with_rect = compile_macro(prof, "click_rel_only", active_window_rect=[100, 50, 1000, 500])
    assert with_rect["payload"]["steps"][0] == {
        "action": "click",
        "x": 600,
        "y": 150,
        "expect_process": "AnyLogic",
    }
    assert with_rect["anchor_audit"][0]["selected"] == "relative_coords"

    # Without rect and without fallback -> structured no_usable_anchor error.
    no_anchor = win_gui_run_macro(MockGuiBackend(), prof, "click_rel_only", dry_run=True)
    assert no_anchor["ok"] is False and no_anchor["error_code"] == "no_usable_anchor"


def test_dry_run_does_not_call_batch():
    backend = MockGuiBackend(windows=[{"process": "AnyLogic", "title": "AnyLogic", "rect": [0, 0, 1000, 800]}])
    res = win_gui_run_macro(
        backend,
        _profile_with_macros(),
        "open_model",
        params={"path": r"C:\m\demo.alp"},
        dry_run=True,
    )
    assert res["ok"] is True
    assert res["dry_run"] is True
    assert all(name != "win_gui_batch" for name, _ in backend.calls)


def test_structured_failure_reporting():
    backend = MockGuiBackend(
        windows=[{"process": "AnyLogic", "title": "AnyLogic", "rect": [0, 0, 1000, 800]}],
        batch_response={
            "ok": False,
            "error_code": "wait_timeout",
            "error": "Timed out waiting for Open model",
            "failed_step_index": 2,
            "completed_steps": 2,
        },
    )
    res = win_gui_run_macro(
        backend,
        _profile_with_macros(),
        "open_model",
        params={"path": r"C:\m\demo.alp"},
        dry_run=False,
    )
    assert res["ok"] is False
    assert res["error_code"] == "wait_timeout"
    assert res["failed_batch_index"] == 2
    assert res["failed_step"]["kind"] == "post_condition"
    assert res["failed_step"]["source_step_index"] == 1
    assert res["anchor_tried"] == "hotkey"
    assert res["hint"]


def test_missing_param_unknown_macro_destructive_gate_and_batch_limit():
    prof = _profile_with_macros()
    backend = MockGuiBackend()

    r_missing = win_gui_run_macro(backend, prof, "open_model", params={}, dry_run=True)
    assert r_missing["ok"] is False and r_missing["error_code"] == "missing_param"

    r_unknown = win_gui_run_macro(backend, prof, "nope", dry_run=True)
    assert r_unknown["ok"] is False and r_unknown["error_code"] == "macro_not_found"

    r_danger = win_gui_run_macro(backend, prof, "dangerous_exit", dry_run=True)
    assert r_danger["ok"] is False and r_danger["error_code"] == "confirmation_required"

    r_confirmed = win_gui_run_macro(backend, prof, "dangerous_exit", dry_run=True, confirm=True)
    assert r_confirmed["ok"] is True

    # >100 compiled steps rejected cleanly (60 key steps * 2 with guards > 100).
    big_prof = {
        "schema_version": "1.0",
        "process": "Notepad",
        "version": "1.0",
        "macros": {
            "huge": {
                "steps": [{"action": "key", "combo": "Tab", "expect_window": "Notepad"} for _ in range(40)],
            }
        },
    }
    r_big = win_gui_run_macro(backend, big_prof, "huge", dry_run=True)
    assert r_big["ok"] is False and r_big["error_code"] == "batch_too_large"


def test_layout_sensitive_hotkey_fallback_and_warning():
    prof = {
        "schema_version": "1.0",
        "process": "firefox",
        "version": "133.0",
        "macros": {
            "open_file_finder": {
                "steps": [
                    {"action": "focus", "process": "firefox"},
                    {
                        "action": "key",
                        "anchor": "hotkey",
                        "combo": "t",
                        "layout_sensitive": True,
                        "fallbacks": [
                            {"action": "click", "anchor": "relative_coords", "relative_coords": [0.492, 0.287]},
                        ],
                    },
                ]
            },
            "bare_only": {
                "steps": [{"action": "key", "combo": "w"}],
            },
        },
    }

    # Under RU layout with rect available -> skips 't' and picks relative_coords fallback.
    ru_res = compile_macro(prof, "open_file_finder", active_window_rect=[0, 0, 1920, 1080], keyboard_layout="RU")
    assert ru_res["payload"]["steps"][1]["action"] == "click"
    assert ru_res["payload"]["steps"][1]["x"] == 945
    assert ru_res["anchor_audit"][1]["selected"] == "relative_coords"
    assert "layout_sensitive_hotkey:RU" in ru_res["anchor_audit"][1]["skipped"][0]["reason"]

    # When layout unknown -> warns loudly about single-letter hotkey.
    unk_res = compile_macro(prof, "bare_only")
    assert any("layout-sensitive" in w for w in unk_res["warnings"])

    # Ctrl+F is layout-independent -> no layout-sensitive warning.
    safe_prof = {
        "schema_version": "1.0",
        "process": "firefox",
        "version": "133.0",
        "macros": {"find": {"steps": [{"action": "key", "combo": "Ctrl+F"}]}},
    }
    safe_res = compile_macro(safe_prof, "find", keyboard_layout="RU")
    assert safe_res["payload"]["steps"][-1]["combo"] == "Ctrl+F"
    assert all("layout-sensitive" not in w for w in safe_res["warnings"])


def test_spa_window_title_substring_warning_and_exclude_title_hint():
    prof = {
        "schema_version": "1.0",
        "process": "firefox",
        "version": "133.0",
        "macros": {
            "spa_roundtrip": {
                "steps": [
                    {"action": "focus", "process": "firefox"},
                    {"action": "key", "combo": "Ctrl+L", "expect_window": "Pull requests · Apartman36/win-ssh-gui"},
                    {
                        "action": "key",
                        "combo": "Alt+Left",
                        "expect_window": "Apartman36/win-ssh-gui",
                        "exclude_title": "Pull requests",
                        "title_regex": r"^Apartman36/win-ssh-gui",
                    },
                ]
            }
        },
    }
    compiled = compile_macro(prof, "spa_roundtrip")
    assert compiled["payload"]["expect_process"] == "firefox"
    assert any("SPA substring trap" in w for w in compiled["warnings"])
    assert any("forwarded natively to wait_for" in w for w in compiled["warnings"])
    last_wait = compiled["payload"]["steps"][-1]
    assert last_wait["action"] == "wait_for"
    assert last_wait["exclude_title"] == "Pull requests"
    assert last_wait["title_regex"] == r"^Apartman36/win-ssh-gui"
    last_pm = compiled["step_map"][-1]
    assert last_pm["exclude_title"] == "Pull requests"
    assert last_pm["title_regex"] == r"^Apartman36/win-ssh-gui"


def test_macro_post_condition_checked_for_spa_substring_trap():
    prof = {
        "schema_version": "1.0",
        "process": "firefox",
        "version": "133.0",
        "macros": {
            "spa_global_pc": {
                "steps": [
                    {"action": "focus", "process": "firefox"},
                    {"action": "key", "combo": "Ctrl+L", "expect_window": "Pull requests · Apartman36/win-ssh-gui"},
                ],
                "post_condition": "window_title_contains:Apartman36/win-ssh-gui",
            }
        },
    }
    compiled = compile_macro(prof, "spa_global_pc")
    assert any("macro post_condition: SPA substring trap" in w for w in compiled["warnings"])
    assert any("matches title OR process substring" in w for w in compiled["warnings"])


def test_auto_detect_keyboard_layout_from_status_and_multiwindow_rect():
    prof = {
        "schema_version": "1.0",
        "process": "firefox",
        "version": "133.0",
        "macros": {
            "go_to_file": {
                "steps": [
                    {
                        "action": "key",
                        "anchor": "hotkey",
                        "combo": "t",
                        "layout_sensitive": True,
                        "fallbacks": [
                            {"action": "click", "anchor": "relative_coords", "relative_coords": [0.5, 0.5]},
                        ],
                    }
                ]
            }
        },
    }
    windows = [
        {"process": "firefox", "pid": 1, "title": "Old Minimized", "minimized": True, "rect": [0, 0, 400, 300]},
        {"process": "firefox", "pid": 1, "title": "Active Repo — Mozilla Firefox", "minimized": False, "rect": [100, 200, 1000, 800]},
    ]
    backend = MockGuiBackend(windows=windows, active_window=windows[1])
    orig_call = backend.call
    captured_batch: list[dict] = []

    def with_ru_layout(tool_name, arguments=None):
        resp = orig_call(tool_name, arguments)
        if tool_name == "win_gui_status":
            resp["screen"]["keyboard_layout"] = "RU"
        elif tool_name == "win_gui_batch":
            captured_batch.append(dict(arguments or {}))
        return resp

    backend.call = with_ru_layout  # type: ignore[method-assign]
    res = win_gui_run_macro(backend, prof, "go_to_file", dry_run=False)
    assert res["ok"] is True
    assert res["anchor_audit"][0]["selected"] == "relative_coords"
    # Active window [100, 200, 1000, 800] midpoint -> (600, 600), NOT minimized [0, 0, 400, 300] (200, 150)!
    assert captured_batch[0]["steps"][0]["action"] == "click"
    assert captured_batch[0]["steps"][0]["x"] == 600
    assert captured_batch[0]["steps"][0]["y"] == 600

    # Explicit keyboard_layout="EN" overrides detected "RU" and uses hotkey 't'.
    captured_batch.clear()
    res_en = win_gui_run_macro(backend, prof, "go_to_file", dry_run=False, keyboard_layout="EN")
    assert res_en["ok"] is True
    assert res_en["anchor_audit"][0]["selected"] == "hotkey"


def test_final_exclude_title_and_title_regex_enforcement():
    prof = {
        "schema_version": "1.0",
        "process": "firefox",
        "version": "133.0",
        "macros": {
            "back_to_root": {
                "steps": [
                    {
                        "action": "key",
                        "combo": "Alt+Left",
                        "expect_window": "Apartman36/win-ssh-gui",
                        "exclude_title": "Pull requests",
                        "title_regex": r"^Apartman36/win-ssh-gui\b",
                    }
                ]
            },
            "bad_regex": {
                "steps": [
                    {"action": "key", "combo": "Alt+Left", "expect_window": "Repo", "title_regex": "[unclosed"}
                ]
            },
        },
    }

    # Invalid regex fails fast at compile time.
    r_bad = win_gui_run_macro(MockGuiBackend(), prof, "bad_regex", dry_run=True)
    assert r_bad["ok"] is False and r_bad["error_code"] == "invalid_argument"

    # Stuck on "Pull requests · Apartman36/win-ssh-gui" -> post_condition_mismatch (exclude_title).
    stuck = MockGuiBackend(
        windows=[{"process": "firefox", "title": "Pull requests · Apartman36/win-ssh-gui", "rect": [0, 0, 1920, 1020]}]
    )
    r_excl = win_gui_run_macro(stuck, prof, "back_to_root", dry_run=False)
    assert r_excl["ok"] is False
    assert r_excl["error_code"] == "post_condition_mismatch"
    assert "Pull requests" in r_excl["actual_active_window"]

    # Wrong title that avoids exclude_title but violates title_regex -> post_condition_mismatch.
    wrong_re = MockGuiBackend(
        windows=[{"process": "firefox", "title": "Issues · Apartman36/win-ssh-gui", "rect": [0, 0, 1920, 1020]}]
    )
    r_re = win_gui_run_macro(wrong_re, prof, "back_to_root", dry_run=False)
    assert r_re["ok"] is False and r_re["error_code"] == "post_condition_mismatch"

    # Exact root title satisfies both exclude_title and title_regex -> ok=True.
    ok_back = MockGuiBackend(
        windows=[{"process": "firefox", "title": "Apartman36/win-ssh-gui - GitHub", "rect": [0, 0, 1920, 1020]}]
    )
    r_ok = win_gui_run_macro(ok_back, prof, "back_to_root", dry_run=False)
    assert r_ok["ok"] is True


def test_anchor_agnostic_actions_compile_without_uia_anchor():
    """UIA-blind apps (e.g. Blender/OpenGL) compile control actions without 'uia' in available_anchors."""
    prof = {
        "schema_version": "1.0",
        "process": "blender",
        "version": "4.3.0",
        "anchor_fallback_order": ["api_cli", "hotkey", "relative_coords", "vision"],
        "macros": {
            "build_scene": {
                "steps": [
                    {"action": "ping"},
                    {"action": "status"},
                    {"action": "focus", "process": "blender"},
                    {"action": "wait_for", "active_window": "Blender"},
                    {"action": "sleep", "ms": 50},
                    {"action": "clipboard", "mode": "get"},
                    {"action": "key", "combo": "Shift+A"},
                    {"action": "type", "text": "0.2", "press_enter": True},
                ]
            },
            "explicit_uia_focus": {
                "steps": [{"action": "focus", "anchor": "uia", "process": "blender"}],
            },
            "uia_click": {
                "steps": [{"action": "click_uia", "query": "Mesh"}],
            },
            "vision_type": {
                "steps": [{"action": "type", "uia_index": 3, "text": "0.2"}],
            },
        },
    }
    no_uia = ("hotkey", "relative_coords", "vision")
    compiled = compile_macro(prof, "build_scene", available_anchors=no_uia)
    assert [a["selected"] for a in compiled["anchor_audit"]] == [
        "control",
        "control",
        "control",
        "control",
        "control",
        "control",
        "hotkey",
        "control",
    ]
    assert compiled["payload"]["expect_process"] == "blender"

    # Explicit anchor="uia" and click_uia still fail cleanly when 'uia' is unavailable.
    r_exp = win_gui_run_macro(MockGuiBackend(), prof, "explicit_uia_focus", dry_run=True, available_anchors=no_uia)
    assert r_exp["ok"] is False and r_exp["error_code"] == "no_usable_anchor"

    r_click = win_gui_run_macro(MockGuiBackend(), prof, "uia_click", dry_run=True, available_anchors=no_uia)
    assert r_click["ok"] is False and r_click["error_code"] == "no_usable_anchor"

    # type with uia_index still requires 'vision'.
    r_vis = win_gui_run_macro(MockGuiBackend(), prof, "vision_type", dry_run=True, available_anchors=("hotkey",))
    assert r_vis["ok"] is False and r_vis["error_code"] == "no_usable_anchor"
    r_vis_ok = win_gui_run_macro(MockGuiBackend(), prof, "vision_type", dry_run=True, available_anchors=("vision",))
    assert r_vis_ok["ok"] is True


def test_auto_fallback_retries_inside_single_exclusive_lease():
    from win_gui_discover.concurrency import ConcurrencyCoordinator

    prof = {
        "schema_version": "1.0",
        "process": "Notepad",
        "version": "11.0",
        "anchor_fallback_order": ["uia", "hotkey", "relative_coords"],
        "macros": {
            "open_dialog": {
                "steps": [
                    {
                        "action": "click_uia",
                        "anchor": "uia",
                        "query": "Open",
                        "fallbacks": [
                            {"action": "key", "anchor": "hotkey", "combo": "Ctrl+O"},
                            {"action": "click", "anchor": "relative_coords", "relative_coords": [0.1, 0.1]},
                        ],
                    }
                ]
            }
        },
    }

    def _make_flaky_backend(first_err: str = "element_not_found", fail_all: bool = False):
        be = MockGuiBackend(windows=[{"process": "Notepad", "title": "Untitled - Notepad", "rect": [0, 0, 1000, 800]}])
        seen: list[dict] = []
        orig_call = be.call

        def intercept(tool_name, arguments=None):
            if tool_name == "win_gui_batch":
                seen.append(dict(arguments or {}))
                if fail_all or len(seen) == 1:
                    return {
                        "ok": False,
                        "error_code": first_err,
                        "error": f"Simulated {first_err}",
                        "failed_step_index": 0,
                        "completed_steps": 0,
                    }
            return orig_call(tool_name, arguments)

        be.call = intercept  # type: ignore[method-assign]
        return be, seen

    # Default auto_fallback=False preserves single-attempt failure behavior.
    be_off, seen_off = _make_flaky_backend("element_not_found")
    r_off = win_gui_run_macro(be_off, prof, "open_dialog", auto_fallback=False)
    assert r_off["ok"] is False and r_off["error_code"] == "element_not_found"
    assert len(seen_off) == 1
    assert "auto_fallback_used" not in r_off

    # auto_fallback=True retries with hotkey inside a single exclusive() lease and succeeds.
    be_on, seen_on = _make_flaky_backend("element_not_found")
    coord = ConcurrencyCoordinator()
    r_on = win_gui_run_macro(be_on, prof, "open_dialog", auto_fallback=True, coordinator=coord)
    assert r_on["ok"] is True
    assert len(seen_on) == 2
    assert seen_on[0]["steps"][0]["action"] == "click_uia"
    assert seen_on[1]["steps"][-1]["action"] == "key"
    assert seen_on[1]["steps"][-1]["combo"] == "Ctrl+O"
    assert r_on["auto_fallback_used"] is True
    assert r_on["auto_fallback_history"][0]["failed_anchor"] == "uia"
    assert r_on["auto_fallback_history"][0]["retried_with_anchor"] == "hotkey"
    assert coord.metrics()["exclusive_calls"] == 1

    # wait_timeout also retries cleanly; non-retryable wrong_target stops immediately.
    be_wt, seen_wt = _make_flaky_backend("wait_timeout")
    r_wt = win_gui_run_macro(be_wt, prof, "open_dialog", auto_fallback=True)
    assert r_wt["ok"] is True and len(seen_wt) == 2

    be_wrong, seen_wrong = _make_flaky_backend("wrong_target")
    r_wrong = win_gui_run_macro(be_wrong, prof, "open_dialog", auto_fallback=True)
    assert r_wrong["ok"] is False and r_wrong["error_code"] == "wrong_target"
    assert len(seen_wrong) == 1

    # Exhausting retries keeps auto_fallback_used=True and history on final failure.
    be_all, seen_all = _make_flaky_backend("element_not_found", fail_all=True)
    r_all = win_gui_run_macro(be_all, prof, "open_dialog", auto_fallback=True, max_fallback_retries=2)
    assert r_all["ok"] is False
    assert r_all["auto_fallback_used"] is True
    assert len(r_all["auto_fallback_history"]) == 2
    assert len(seen_all) == 3


def test_diagnostic_packet_blocking_modal_and_explain_failure():
    from win_gui_discover.macro import explain_failure

    prof = {
        "schema_version": "1.0",
        "process": "Audacity",
        "version": "3.7.0",
        "controls": [
            {"name": "Tone...", "role": "MenuItem", "automation_id": "tone_item"},
            {"name": "DTMF Tones...", "role": "MenuItem", "automation_id": "dtmf_item"},
            {"name": "Chirp...", "role": "MenuItem", "automation_id": "chirp_item"},
            {"name": "Amplify...", "role": "MenuItem", "automation_id": "amp_item"},
        ],
        "macros": {
            "apply_tone": {
                "steps": [
                    {"action": "focus", "process": "Audacity"},
                    {"action": "click_uia", "query": "Tone"},
                ]
            }
        },
    }
    main_win = {"process": "Audacity", "title": "Audacity", "hwnd": 100, "rect": [0, 0, 1280, 720]}
    modal_win = {
        "process": "Audacity",
        "title": "Overwrite file?",
        "hwnd": 200,
        "owner_hwnd": 100,
        "is_modal": True,
        "rect": [400, 250, 400, 200],
    }
    backend = MockGuiBackend(
        windows=[main_win, modal_win],
        active_window=modal_win,
        batch_response={
            "ok": False,
            "error_code": "element_not_found",
            "error": "Element not found: Tone",
            "failed_step_index": 1,
            "completed_steps": 1,
        },
    )
    res = win_gui_run_macro(backend, prof, "apply_tone")
    assert res["ok"] is False
    pkt = res["diagnostic_packet"]
    assert pkt["failed_step_index"] == 1
    assert pkt["total_steps"] == 2
    assert pkt["completed_steps"] == 1
    assert pkt["error_code"] == "element_not_found"
    assert pkt["action"] == "click_uia"
    assert pkt["step_params"]["query"] == "Tone"
    assert pkt["active_window"]["active_window"] == "Overwrite file?"
    assert pkt["blocking_modal"] is not None
    assert pkt["blocking_modal"]["title"] == "Overwrite file?"
    assert [c["name"] for c in pkt["nearest_candidates"][:2]] == ["Tone...", "DTMF Tones..."]
    assert "resume_from_step=1" in pkt["resume_hint"]

    # Standalone explain_failure works on a raw win_gui_batch error dict.
    standalone = explain_failure(
        {"error_code": "element_not_found", "error": "missing Tone", "failed_step_index": 1, "completed_steps": 1},
        profile=prof,
        macro_name="apply_tone",
        uia_elements=[{"name": "Tone...", "role": "MenuItem"}, {"name": "Tone Generator", "role": "Button"}],
        status_response={"ok": True, "screen": {"active_process": "Audacity", "active_window": "Audacity", "active_hwnd": 100}, "windows": [main_win]},
    )
    assert standalone["blocking_modal"] is None
    assert standalone["nearest_candidates"][0]["name"] == "Tone..."
    assert standalone["nearest_candidates"][0]["match_kind"] == "exact"


def test_resume_from_step_overrides_and_patch_macro_suggestion():
    prof = {
        "schema_version": "1.0",
        "process": "Notepad",
        "version": "11.0",
        "macros": {
            "edit_and_save": {
                "steps": [
                    {"action": "focus", "process": "Notepad"},
                    {"action": "click_uia", "query": "BrokenLabel"},
                    {"action": "key", "combo": "Ctrl+S"},
                ]
            }
        },
    }
    captured: list[dict] = []
    be = MockGuiBackend(windows=[{"process": "Notepad", "title": "Untitled - Notepad", "rect": [0, 0, 1000, 800]}])
    orig_call = be.call

    def intercept(tool_name, arguments=None):
        if tool_name == "win_gui_batch":
            captured.append(dict(arguments or {}))
        return orig_call(tool_name, arguments)

    be.call = intercept  # type: ignore[method-assign]
    res = win_gui_run_macro(
        be,
        prof,
        "edit_and_save",
        resume_from_step=1,
        step_overrides={1: {"query": "Save"}},
    )
    assert res["ok"] is True
    assert res["resume_from_step"] == 1
    assert captured[0]["steps"][0] == {"action": "click_uia", "query": "Save", "expect_process": "Notepad"}
    assert captured[0]["steps"][-1]["action"] == "key"
    sug = res["patch_macro_suggestion"]
    assert sug["macro"] == "edit_and_save"
    assert sug["patched_steps"][1]["query"] == "Save"
    assert sug["patched_steps"][0]["action"] == "focus"

    # Out-of-range resume_from_step fails cleanly.
    bad = win_gui_run_macro(be, prof, "edit_and_save", resume_from_step=99, dry_run=True)
    assert bad["ok"] is False and bad["error_code"] == "invalid_argument"


def test_smart_set_value_cascade_and_value_not_changed():
    prof = {
        "schema_version": "1.1",
        "process": "Audacity",
        "version": "3.7.0",
        "macros": {
            "set_duration": {
                "steps": [
                    {
                        "action": "set_value",
                        "query": "Duration",
                        "automation_id": "dur_box",
                        "value": "5.0",
                    }
                ]
            }
        },
    }

    # Case 1: ValuePattern unsupported -> falls back to select_all_paste -> readback matches "5.0".
    state = {"value": "1.0"}
    be = MockGuiBackend(windows=[{"process": "Audacity", "title": "Audacity", "rect": [0, 0, 1000, 800]}])
    orig_call = be.call

    def cascade_call(tool_name, arguments=None):
        args = dict(arguments or {})
        if tool_name == "win_gui_set_value":
            return {"ok": False, "error_code": "unsupported"}
        if tool_name == "win_gui_uia":
            return {
                "ok": True,
                "elements": [{"name": "Duration", "automation_id": "dur_box", "role": "Edit", "value": state["value"], "rect": [100, 100, 80, 24]}],
            }
        if tool_name == "win_gui_type" and args.get("paste"):
            state["value"] = str(args["text"])
            return {"ok": True}
        return orig_call(tool_name, arguments)

    be.call = cascade_call  # type: ignore[method-assign]
    r_ok = win_gui_run_macro(be, prof, "set_duration")
    assert r_ok["ok"] is True
    sv = r_ok["raw_response"]["set_value_results"][0]
    assert sv["method_used"] == "select_all_paste"
    assert sv["before_value"] == "1.0"
    assert sv["after_value"] == "5.0"

    # Case 2: Value never changes across all 3 methods -> value_not_changed + diagnostic_packet.
    be_stuck = MockGuiBackend(windows=[{"process": "Audacity", "title": "Audacity", "rect": [0, 0, 1000, 800]}])
    orig_stuck = be_stuck.call

    def stuck_call(tool_name, arguments=None):
        if tool_name == "win_gui_set_value":
            return {"ok": False, "error_code": "unsupported"}
        if tool_name == "win_gui_uia":
            return {
                "ok": True,
                "elements": [{"name": "Duration", "automation_id": "dur_box", "role": "Edit", "value": "1.0", "rect": [100, 100, 80, 24]}],
            }
        return orig_stuck(tool_name, arguments)

    be_stuck.call = stuck_call  # type: ignore[method-assign]
    r_fail = win_gui_run_macro(be_stuck, prof, "set_duration")
    assert r_fail["ok"] is False
    assert r_fail["error_code"] == "value_not_changed"
    assert r_fail["diagnostic_packet"]["error_code"] == "value_not_changed"
    assert len(r_fail["raw_response"]["methods_tried"]) == 3


def test_auto_focus_and_dismiss_modals_preflight():
    prof = {
        "schema_version": "1.1",
        "process": "Audacity",
        "version": "3.7.0",
        "app": {"dismiss_modals": [{"title": "Welcome to Audacity", "button": "OK"}]},
        "macros": {
            "noop_key": {"steps": [{"action": "key", "combo": "Ctrl+O"}]},
        },
    }
    term = {"process": "WindowsTerminal", "title": "Terminal", "rect": [0, 0, 800, 600]}
    splash = {"process": "Audacity", "title": "Welcome to Audacity!", "rect": [200, 200, 400, 300]}
    main_w = {"process": "Audacity", "title": "Audacity", "rect": [0, 0, 1200, 800]}
    be = MockGuiBackend(
        windows=[term, splash, main_w],
        active_window=term,
        menu_items={"OK": []},
    )
    res = win_gui_run_macro(be, prof, "noop_key", auto_focus=True, dismiss_modals=True)
    assert res["ok"] is True
    assert len(res["dismissed_modals"]) == 1
    assert res["dismissed_modals"][0]["method"] == "click_uia:OK"
    call_names = [n for n, _ in be.calls]
    assert "win_gui_focus" in call_names
    assert be.active_window["process"] == "Audacity"


def test_self_healing_fallback_by_automation_id_and_relative_position():
    # AutomationId heal when control Name changed.
    prof_aid = {
        "schema_version": "1.0",
        "process": "Demo",
        "version": "1.0",
        "controls": [{"name": "Old Export", "role": "Button", "automation_id": "btn_export"}],
        "macros": {"export": {"steps": [{"action": "click_uia", "query": "Old Export"}]}},
    }
    be = MockGuiBackend(
        windows=[{"process": "Demo", "title": "Demo", "rect": [0, 0, 1000, 800]}],
        base_elements=[{"name": "Export Audio", "role": "Button", "automation_id": "btn_export"}],
    )
    seen_batches: list[dict] = []
    orig = be.call

    def intercept(tool_name, arguments=None):
        if tool_name == "win_gui_batch":
            seen_batches.append(dict(arguments or {}))
            if len(seen_batches) == 1:
                return {"ok": False, "error_code": "element_not_found", "failed_step_index": 0, "completed_steps": 0}
            return {"ok": True, "steps_done": 1, "completed_steps": 1}
        return orig(tool_name, arguments)

    be.call = intercept  # type: ignore[method-assign]
    r_aid = win_gui_run_macro(be, prof_aid, "export", auto_fallback=True)
    assert r_aid["ok"] is True
    assert r_aid["auto_fallback_used"] is True
    assert r_aid["auto_fallback_history"][0]["self_heal_mode"] == "automation_id"
    assert seen_batches[1]["steps"][0]["query"] == "Export Audio"

    # Relative position heal when live UIA is empty.
    prof_rel = {
        "schema_version": "1.0",
        "process": "Demo",
        "version": "1.0",
        "controls": [{"name": "Old Export", "role": "Button", "relative_rect": [0.2, 0.3, 0.1, 0.1]}],
        "macros": {"export": {"steps": [{"action": "click_uia", "query": "Old Export"}]}},
    }
    be2 = MockGuiBackend(windows=[{"process": "Demo", "title": "Demo", "rect": [100, 100, 1000, 500]}])
    seen2: list[dict] = []
    orig2 = be2.call

    def intercept2(tool_name, arguments=None):
        if tool_name == "win_gui_batch":
            seen2.append(dict(arguments or {}))
            if len(seen2) == 1:
                return {"ok": False, "error_code": "element_not_found", "failed_step_index": 0, "completed_steps": 0}
            return {"ok": True, "steps_done": 1, "completed_steps": 1}
        return orig2(tool_name, arguments)

    be2.call = intercept2  # type: ignore[method-assign]
    r_rel = win_gui_run_macro(be2, prof_rel, "export", auto_fallback=True)
    assert r_rel["ok"] is True
    assert r_rel["auto_fallback_history"][0]["self_heal_mode"] == "relative_position"
    assert seen2[1]["steps"][0]["action"] == "click"
    assert seen2[1]["steps"][0]["x"] == 350
    assert seen2[1]["steps"][0]["y"] == 275


def test_macro_respects_safety_guards():
    from win_gui_discover.safety import AppPolicy, StuckLoopDetector

    prof = {
        "schema_version": "1.0",
        "process": "PowerShell",
        "version": "5.1",
        "macros": {
            "send_key": {"steps": [{"action": "key", "combo": "Ctrl+L"}]},
            "click_outside": {"steps": [{"action": "click", "x": 1500, "y": 500}]},
        },
    }
    r_ro = win_gui_run_macro(MockGuiBackend(), prof, "send_key", dry_run=True, observe_only=True)
    assert r_ro["ok"] is False and r_ro["error_code"] == "observe_only"

    pol = AppPolicy(deny_processes=("powershell",))
    r_pol = win_gui_run_macro(MockGuiBackend(), prof, "send_key", dry_run=True, policy=pol)
    assert r_pol["ok"] is False and r_pol["error_code"] == "policy_denied"

    r_bnd = win_gui_run_macro(
        MockGuiBackend(),
        prof,
        "click_outside",
        dry_run=True,
        active_window_rect=[0, 0, 800, 600],
        strict_window_bounds=True,
    )
    assert r_bnd["ok"] is False and r_bnd["error_code"] == "out_of_window_bounds"

    det = StuckLoopDetector(threshold=2)
    be = MockGuiBackend(
        windows=[{"process": "PowerShell", "title": "PS", "rect": [0, 0, 800, 600]}],
        batch_response={"ok": True, "steps_done": 2, "completed_steps": 2, "screen": {"ui_state_hash": "deadbeef12345678"}},
    )
    assert win_gui_run_macro(be, prof, "send_key", stuck_detector=det)["ok"] is True
    r_stuck = win_gui_run_macro(be, prof, "send_key", stuck_detector=det)
    assert r_stuck["ok"] is False and r_stuck["error_code"] == "stuck_detected"


def test_advanced_macro_conditionals_loops_capture_and_rollback(tmp_path):
    from win_gui_discover.macro import update_macro_stats

    out_file = tmp_path / "export.wav"
    out_file.write_bytes(b"RIFF")

    prof = {
        "schema_version": "1.1",
        "process": "Audacity",
        "version": "3.7.0",
        "macros": {
            "sub_ping": {
                "steps": [{"action": "capture_text", "query": "TrackTitle", "save_as": "title"}],
            },
            "workflow": {
                "params": ["items", "out_path"],
                "steps": [
                    {
                        "action": "if_window",
                        "active_window": "Audacity",
                        "then_steps": [{"action": "call_macro", "macro": "sub_ping"}],
                        "else_steps": [{"action": "focus", "process": "Audacity"}],
                    },
                    {
                        "action": "if_element_exists",
                        "query": "TrackTitle",
                        "then_steps": [{"action": "capture_text", "query": "TrackTitle", "save_as": "cap"}],
                    },
                    {
                        "action": "for_each",
                        "items": "{{items}}",
                        "item_var": "fx",
                        "steps": [{"action": "wait_idle", "timeout_ms": 200, "poll_ms": 10}],
                    },
                    {
                        "action": "repeat_until",
                        "max_iterations": 3,
                        "condition": {"var_equals": {"done_flag": "yes"}},
                        "steps": [{"action": "capture_text", "source": "clipboard", "save_as": "done_flag"}],
                    },
                    {"action": "assert_file_created", "path": "{{out_path}}"},
                ],
                "on_error": [{"action": "key", "combo": "Esc"}],
            },
            "cycle_a": {"steps": [{"action": "call_macro", "macro": "cycle_b"}]},
            "cycle_b": {"steps": [{"action": "call_macro", "macro": "cycle_a"}]},
            "fail_with_rb": {
                "steps": [{"action": "assert_file_created", "path": str(tmp_path / "missing.wav")}],
                "rollback": [{"action": "key", "combo": "Esc"}],
            },
        },
    }
    be = MockGuiBackend(
        windows=[{"process": "Audacity", "title": "Audacity", "rect": [0, 0, 1000, 800]}],
        base_elements=[{"name": "TrackTitle", "role": "Text", "value": "Vocal"}],
        clipboard_text="yes",
    )
    res = win_gui_run_macro(be, prof, "workflow", params={"items": ["amp", "norm"], "out_path": str(out_file)})
    assert res["ok"] is True
    assert res["vars"]["cap"] == "Vocal"
    assert any(t["action"] == "for_each" and t["iterations"] == 2 for t in res["trace"])
    assert any(t["action"] == "repeat_until" and t["satisfied"] is True for t in res["trace"])

    # Recursion detection on call_macro.
    r_cyc = win_gui_run_macro(be, prof, "cycle_a")
    assert r_cyc["ok"] is False and r_cyc["error_code"] == "macro_recursion"

    # Rollback executes on failure.
    r_rb = win_gui_run_macro(be, prof, "fail_with_rb")
    assert r_rb["ok"] is False and r_rb["error_code"] == "file_missing"
    assert r_rb["rollback_executed"] is True
    assert r_rb["rollback_results"][0]["step"]["combo"] == "Esc"

    # assert_file_created rejects empty file.
    empty = tmp_path / "empty.wav"
    empty.write_bytes(b"")
    prof["macros"]["check_empty"] = {"steps": [{"action": "assert_file_created", "path": str(empty)}]}
    r_empty = win_gui_run_macro(be, prof, "check_empty")
    assert r_empty["ok"] is False and r_empty["error_code"] == "file_empty"

    # update_macro_stats tracks runs, success_rate, avg_exec_ms.
    s1 = update_macro_stats(prof, "workflow", True, 100.0)
    assert s1 == {"runs": 1, "success_rate": 1.0, "avg_exec_ms": 100.0}
    s2 = update_macro_stats(prof, "workflow", False, 200.0)
    assert s2 == {"runs": 2, "success_rate": 0.5, "avg_exec_ms": 150.0}
