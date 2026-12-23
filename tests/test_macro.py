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
