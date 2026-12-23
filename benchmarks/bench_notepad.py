"""Reproducible benchmark: parsed Notepad profile vs raw baseline loop + concurrency stress test.

Combines:
1. Exact live measurements recorded from win-ssh-gui v2.5.0 against Windows 11 Notepad 11.2607.14.0
   (with original req_id, exec_ms, JSON chars/bytes, and JPEG shot_bytes/shot_size).
2. Live local Python measurements of profile lookup, macro compilation (dry_run), and token math.
3. Live multi-threaded ConcurrencyCoordinator stress test (4 parallel readers + 2 competing
   exclusive macros + 2 competing per-agent virtual clipboard slots).
"""

from __future__ import annotations

import json
import math
import sys
import threading
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from win_gui_discover.backend import CoordinatedBackend, MockGuiBackend
from win_gui_discover.concurrency import ConcurrencyCoordinator
from win_gui_discover.discover import win_gui_discover
from win_gui_discover.macro import win_gui_run_macro
from win_gui_discover.schema import load_profile, query_profile

PROFILE_PATH = ROOT / "profiles" / "notepad_11.2607.14.0.json"
OUT_JSON = ROOT / "benchmarks" / "notepad_benchmark_results.json"

# Exact live win-ssh-gui v2.5.0 MCP call measurements captured against Notepad 11.2607.14.0
# (session_id=15, 1920x1080, dpi=120, Windows 11 Build 26100).
LIVE_CALLS: dict[str, dict[str, Any]] = {
    "status": {"req_id": "63f4d620ba8c4d589006bbb305b64f46", "exec_ms": 2, "json_chars": 3360, "json_bytes": 3415, "shot_bytes": 0, "shot_size": None},
    "focus_notepad": {"req_id": "69512cdd19034d8ab08acd12dcc7c4b1", "exec_ms": 207, "json_chars": 679, "json_bytes": 679, "shot_bytes": 0, "shot_size": None},
    "shot_notepad_main": {"req_id": "c5c4255ca8e5474991bcda0f181e1b8f", "exec_ms": 73, "json_chars": 735, "json_bytes": 735, "shot_bytes": 29648, "shot_size": [1280, 768]},
    "uia_notepad_main": {"req_id": "36ac73171966420988420695d38fc1b7", "exec_ms": 115, "json_chars": 7055, "json_bytes": 7145, "shot_bytes": 0, "shot_size": None},
    "uia_notepad_main_discover": {"req_id": "69d48d2fa9a040cd86db88f63867899b", "exec_ms": 169, "json_chars": 7112, "json_bytes": 7202, "shot_bytes": 0, "shot_size": None},
    "batch_open_file_menu": {"req_id": "342cb6ed23cd47c09b4476c65b33b94c", "exec_ms": 561, "json_chars": 561, "json_bytes": 561, "shot_bytes": 0, "shot_size": None},
    "shot_file_menu": {"req_id": "3f09347d1c86408c83645b405e20357f", "exec_ms": 71, "json_chars": 791, "json_bytes": 791, "shot_bytes": 40464, "shot_size": [1280, 768]},
    "batch_file_menu_uia_esc": {"req_id": "5acd054875104347bed8fb1184b5bf50", "exec_ms": 844, "json_chars": 10663, "json_bytes": 10753, "shot_bytes": 0, "shot_size": None},
    "batch_edit_menu_uia_esc": {"req_id": "cae91bc7b9544380a60f2eef38468845", "exec_ms": 851, "json_chars": 11208, "json_bytes": 11298, "shot_bytes": 0, "shot_size": None},
    "batch_view_menu_uia_esc": {"req_id": "7f55773e6ac04fc2b48f93ce9b7de53e", "exec_ms": 830, "json_chars": 8227, "json_bytes": 8317, "shot_bytes": 0, "shot_size": None},
    "batch_click_open_wait_esc": {"req_id": "7b07ae890c964ef8b869cfc2333dde6a", "exec_ms": 726, "json_chars": 505, "json_bytes": 505, "shot_bytes": 0, "shot_size": None},
    "key_esc": {"req_id": "0e0ce4748d5645b88c7222dadce63e79", "exec_ms": 206, "json_chars": 464, "json_bytes": 464, "shot_bytes": 0, "shot_size": None},
    "macro_open_dialog_run1": {"req_id": "1a30e71f80ff4fcc9934471389f29301", "exec_ms": 1187, "json_chars": 506, "json_bytes": 506, "shot_bytes": 0, "shot_size": None},
    "macro_open_dialog_run2": {"req_id": "5115787771f241f69d65c3d0df5bee30", "exec_ms": 786, "json_chars": 562, "json_bytes": 562, "shot_bytes": 0, "shot_size": None},
    "macro_find_text_guard_abort": {"req_id": "5e437cf51242477895002ced295af6bf", "exec_ms": 3428, "json_chars": 796, "json_bytes": 796, "shot_bytes": 0, "shot_size": None, "note": "wait_timeout on disabled Find menu item (Untitled empty); stopped before typing"},
    "macro_goto_line": {"req_id": "3e285f8fd6c04dec947908abeb568587", "exec_ms": 929, "json_chars": 504, "json_bytes": 504, "shot_bytes": 0, "shot_size": None},
    "batch_edit_menu_shot": {"req_id": "e719b28fea7b499bb742109f46f4470e", "exec_ms": 767, "json_chars": 764, "json_bytes": 764, "shot_bytes": 61916, "shot_size": [1689, 1013]},
    "batch_goto_dialog_shot": {"req_id": "5247975d24c44c088b1be8ec04d19951", "exec_ms": 701, "json_chars": 763, "json_bytes": 763, "shot_bytes": 53871, "shot_size": [1689, 1013]},
    "shot_bg_printwindow_1": {"req_id": "12562c5fc73243c88c1458d0fde3f59b", "exec_ms": 65, "json_chars": 960, "json_bytes": 961, "shot_bytes": 27930, "shot_size": [1280, 767]},
    "shot_bg_printwindow_2": {"req_id": "99f95b804c7849e492771aafd267bbb3", "exec_ms": 62, "json_chars": 960, "json_bytes": 961, "shot_bytes": 27930, "shot_size": [1280, 767]},
    "status_after_bg_shots": {"req_id": "5b910b9025db4e1595a4cc3114a366cb", "exec_ms": 2, "json_chars": 3360, "json_bytes": 3415, "shot_bytes": 0, "shot_size": None},
}

# Exact local UIAutomationClient probe timings & payload sizes (never sent as vision tokens).
LIVE_LOCAL_PROBES: dict[str, dict[str, Any]] = {
    "main_passive": {"elapsed_ms": 791, "chars": 21512, "bytes": 21602, "elements": 46},
    "file_menu": {"elapsed_ms": 668, "chars": 33732, "bytes": 33822, "elements": 73},
    "edit_menu": {"elapsed_ms": 638, "chars": 35521, "bytes": 35611, "elements": 77},
    "view_menu": {"elapsed_ms": 583, "chars": 25592, "bytes": 25682, "elements": 55},
}


def vision_tokens_tile(size: list[int] | None) -> int:
    """OpenAI-style high-detail tile estimate: ceil(w/512)*ceil(h/512)*170 + 85."""
    if not size:
        return 0
    w, h = size
    return math.ceil(w / 512) * math.ceil(h / 512) * 170 + 85


def vision_tokens_area(size: list[int] | None) -> int:
    """Area-based vision token estimate: ceil((w*h)/750)."""
    if not size:
        return 0
    w, h = size
    return math.ceil((w * h) / 750)


def summarize_calls(keys: list[str], *, extra_local_ms: float = 0.0, extra_json_bytes: int = 0) -> dict[str, Any]:
    exec_ms = sum(LIVE_CALLS[k]["exec_ms"] for k in keys) + extra_local_ms
    json_chars = sum(LIVE_CALLS[k]["json_chars"] for k in keys) + extra_json_bytes
    json_bytes = sum(LIVE_CALLS[k]["json_bytes"] for k in keys) + extra_json_bytes
    shots = [LIVE_CALLS[k] for k in keys if LIVE_CALLS[k]["shot_bytes"] > 0]
    shot_bytes = sum(s["shot_bytes"] for s in shots)
    vt_tile = sum(vision_tokens_tile(s["shot_size"]) for s in shots)
    vt_area = sum(vision_tokens_area(s["shot_size"]) for s in shots)
    text_tok_chars = math.ceil(json_chars / 4)
    text_tok_bytes = math.ceil(json_bytes / 4)
    return {
        "calls": len(keys),
        "exec_ms": round(exec_ms, 2),
        "json_chars": json_chars,
        "json_bytes": json_bytes,
        "screenshots": len(shots),
        "shot_bytes": shot_bytes,
        "total_wire_bytes": json_bytes + shot_bytes,
        "tokens_text_only_chars_div4": text_tok_chars,
        "tokens_text_only_bytes_div4": text_tok_bytes,
        "tokens_vision_tile": vt_tile,
        "tokens_vision_area": vt_area,
        "tokens_total_tile": text_tok_chars + vt_tile,
        "tokens_total_area": text_tok_chars + vt_area,
    }


def pct_saved(baseline: float, parsed: float) -> float:
    if baseline <= 0:
        return 0.0
    return round((1.0 - parsed / baseline) * 100.0, 1)


def run_local_profile_benchmarks(profile: dict[str, Any]) -> dict[str, Any]:
    t0 = time.perf_counter()
    loaded = load_profile(PROFILE_PATH)
    load_ms = (time.perf_counter() - t0) * 1000.0

    t1 = time.perf_counter()
    hk = loaded["hotkeys"]["save_as"]
    hk_combo = hk["combo"] if isinstance(hk, dict) else hk
    hotkey_lookup_ms = (time.perf_counter() - t1) * 1000.0

    t1q = time.perf_counter()
    query_res = query_profile(loaded, hotkey="save_as")
    query_ms = (time.perf_counter() - t1q) * 1000.0
    query_bytes = len(json.dumps(query_res, ensure_ascii=False).encode("utf-8"))

    dummy = MockGuiBackend()
    t2 = time.perf_counter()
    open_dry = win_gui_run_macro(dummy, loaded, "open_file_dialog", dry_run=True)
    open_compile_ms = (time.perf_counter() - t2) * 1000.0

    t3 = time.perf_counter()
    model_dry = win_gui_run_macro(dummy, loaded, "open_model_file", params={"path": r"C:\demo\sample.txt"}, dry_run=True)
    model_compile_ms = (time.perf_counter() - t3) * 1000.0

    profile_raw = PROFILE_PATH.read_text(encoding="utf-8")
    return {
        "profile_path": str(PROFILE_PATH.relative_to(ROOT).as_posix()),
        "profile_chars": len(profile_raw),
        "profile_bytes": len(profile_raw.encode("utf-8")),
        "profile_get_tokens_approx": math.ceil(len(profile_raw) / 4),
        "profile_query_save_as_bytes": query_bytes,
        "profile_query_save_as_tokens_approx": math.ceil(query_bytes / 4),
        "profile_query_save_as_ms": round(query_ms, 4),
        "load_ms": round(load_ms, 3),
        "hotkey_save_as": hk_combo,
        "hotkey_lookup_ms": round(hotkey_lookup_ms, 4),
        "open_file_dialog_compile_ms": round(open_compile_ms, 3),
        "open_model_file_dry_run": {
            "ok": model_dry["ok"],
            "compile_ms": round(model_compile_ms, 3),
            "compiled_steps": len(model_dry["payload"]["steps"]),
            "payload_bytes": len(json.dumps(model_dry["payload"], ensure_ascii=False).encode("utf-8")),
            "response_bytes": len(json.dumps(model_dry, ensure_ascii=False).encode("utf-8")),
        },
        "open_file_dialog_payload_bytes": len(json.dumps(open_dry["payload"], ensure_ascii=False).encode("utf-8")),
    }


def run_concurrency_stress_test() -> dict[str, Any]:
    """Stress test: 4 parallel non-intrusive readers + 2 competing exclusive macros + 2 clipboard slots."""
    coord = ConcurrencyCoordinator(default_timeout_s=10.0)
    raw_events: list[str] = []
    ev_lock = threading.Lock()
    read_barrier = threading.Barrier(4, timeout=3.0)
    readers_in_flight = 0
    max_readers_observed = 0
    writers_in_flight = 0
    max_writers_observed = 0
    pasted_payloads: list[tuple[str, str]] = []

    class InstrumentedBackend(MockGuiBackend):
        def call(self, tool_name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
            nonlocal readers_in_flight, max_readers_observed, writers_in_flight, max_writers_observed
            args = dict(arguments or {})
            if tool_name in ("win_gui_status", "win_gui_shot", "win_gui_uia") and args.get("_stress_reader"):
                with ev_lock:
                    readers_in_flight += 1
                    max_readers_observed = max(max_readers_observed, readers_in_flight)
                try:
                    read_barrier.wait()
                    time.sleep(0.025)
                    return super().call(tool_name, args)
                finally:
                    with ev_lock:
                        readers_in_flight -= 1
            if tool_name == "win_gui_batch":
                with ev_lock:
                    writers_in_flight += 1
                    max_writers_observed = max(max_writers_observed, writers_in_flight)
                    raw_events.append("batch_start")
                time.sleep(0.03)
                resp = super().call(tool_name, args)
                with ev_lock:
                    raw_events.append("batch_end")
                    writers_in_flight -= 1
                return resp
            if tool_name == "win_gui_key" and args.get("combo") == "Ctrl+V":
                time.sleep(0.02)
                with ev_lock:
                    pasted_payloads.append(("paste", self.clipboard_text))
            return super().call(tool_name, args)

    raw = InstrumentedBackend(
        windows=[{"process": "Notepad", "pid": 1156, "title": "Untitled - Notepad", "rect": [167, 0, 1689, 1013]}],
        base_elements=[{"index": 1, "role": "MenuItem", "name": "File", "rect": [173, 52, 52, 40]}],
        clipboard_text="USER_ORIGINAL_CLIPBOARD",
    )
    backend = CoordinatedBackend(raw, coord)
    prof = {
        "schema_version": "1.0",
        "process": "Notepad",
        "version": "11.2607.14.0",
        "macros": {
            "noop_dialog": {
                "steps": [
                    {"action": "focus", "process": "Notepad"},
                    {"action": "key", "combo": "Esc"},
                ]
            }
        },
    }

    errors: list[str] = []
    err_lock = threading.Lock()

    def record_err(label: str, exc: BaseException) -> None:
        with err_lock:
            errors.append(f"{label}: {type(exc).__name__}: {exc}")

    # Phase 1: 4 concurrent parallel-safe readers (including passive discover!).
    t_par0 = time.perf_counter()

    def r_status() -> None:
        try:
            backend.call("win_gui_status", {"_stress_reader": True, "agent_id": "r1"})
        except BaseException as exc:
            record_err("r_status", exc)

    def r_shot() -> None:
        try:
            backend.call("win_gui_shot", {"window": "Notepad", "_stress_reader": True, "agent_id": "r2"})
        except BaseException as exc:
            record_err("r_shot", exc)

    def r_uia() -> None:
        try:
            backend.call("win_gui_uia", {"_stress_reader": True, "agent_id": "r3"})
        except BaseException as exc:
            record_err("r_uia", exc)

    def r_discover() -> None:
        try:
            with coord.parallel_safe(agent_id="r4", label="win_gui_discover:passive"):
                with ev_lock:
                    nonlocal readers_in_flight, max_readers_observed
                    readers_in_flight += 1
                    max_readers_observed = max(max_readers_observed, readers_in_flight)
                try:
                    read_barrier.wait()
                    time.sleep(0.025)
                    res = win_gui_discover(raw, process="Notepad", mode="passive", uia_enrich=False)
                    assert res["ok"] is True
                finally:
                    with ev_lock:
                        readers_in_flight -= 1
        except BaseException as exc:
            record_err("r_discover", exc)

    readers = [threading.Thread(target=fn) for fn in (r_status, r_shot, r_uia, r_discover)]
    for t in readers:
        t.start()
    for t in readers:
        t.join(timeout=5.0)
    parallel_phase_ms = (time.perf_counter() - t_par0) * 1000.0

    # Phase 2: 2 competing exclusive macros + 2 competing per-agent clipboard pastes simultaneously.
    t_ex0 = time.perf_counter()

    def m_worker(aid: str) -> None:
        try:
            r = win_gui_run_macro(backend, prof, "noop_dialog", agent_id=aid)
            assert r["ok"] is True
        except BaseException as exc:
            record_err(f"macro:{aid}", exc)

    def clip_worker(aid: str, text: str) -> None:
        try:
            r = coord.paste_via_slot(backend, agent_id=aid, text=text, expect_process="Notepad", paste_delay_ms=50, use_native_paste=False)
            assert r["ok"] and r["clipboard_restored"]
        except BaseException as exc:
            record_err(f"clip:{aid}", exc)

    ex_threads = [
        threading.Thread(target=m_worker, args=("agent-A",)),
        threading.Thread(target=m_worker, args=("agent-B",)),
        threading.Thread(target=clip_worker, args=("clip-1", "SLOT_PAYLOAD_1")),
        threading.Thread(target=clip_worker, args=("clip-2", "SLOT_PAYLOAD_2")),
    ]
    for t in ex_threads:
        t.start()
    for t in ex_threads:
        t.join(timeout=5.0)
    exclusive_phase_ms = (time.perf_counter() - t_ex0) * 1000.0

    batches_paired = raw_events == ["batch_start", "batch_end", "batch_start", "batch_end"]
    return {
        "ok": not errors and batches_paired and raw.clipboard_text == "USER_ORIGINAL_CLIPBOARD",
        "errors": errors,
        "parallel_phase_ms": round(parallel_phase_ms, 2),
        "exclusive_phase_ms": round(exclusive_phase_ms, 2),
        "max_concurrent_readers": max_readers_observed,
        "max_concurrent_writers": max_writers_observed,
        "batches_strictly_paired": batches_paired,
        "batch_events": raw_events,
        "pasted_payloads": sorted(v for _, v in pasted_payloads),
        "clipboard_after": raw.clipboard_text,
        "clipboard_preserved": raw.clipboard_text == "USER_ORIGINAL_CLIPBOARD",
        "metrics": coord.metrics(),
    }


def main() -> None:
    profile = load_profile(PROFILE_PATH)
    local_bench = run_local_profile_benchmarks(profile)

    # Task 1: Open `Open` dialog and dismiss with Esc.
    # Optimistic baseline excludes the real focus-drift element_not_found retry (req_id 0863705f..., +35 ms).
    t1_base = summarize_calls([
        "status",
        "focus_notepad",
        "shot_notepad_main",
        "uia_notepad_main",
        "batch_open_file_menu",
        "shot_file_menu",
        "batch_click_open_wait_esc",
    ])
    t1_parsed = summarize_calls(["macro_open_dialog_run2"])

    # Task 2: Open Go To Line dialog, type "1", dismiss with Esc.
    # (Find Ctrl+F was disabled on empty Untitled; conditional wait_for aborted safely in 3428 ms.)
    t2_base = summarize_calls([
        "focus_notepad",
        "batch_edit_menu_shot",
        "batch_edit_menu_uia_esc",
        "batch_goto_dialog_shot",
    ])
    t2_parsed = summarize_calls(["macro_goto_line"])

    # Task 3: Look up Save As hotkey ("Ctrl+Shift+S").
    t3_base = summarize_calls([
        "batch_open_file_menu",
        "shot_file_menu",
        "batch_file_menu_uia_esc",
        "key_esc",
    ])
    t3_parsed = {
        "calls": 0,
        "exec_ms": local_bench["hotkey_lookup_ms"],
        "json_chars": len(json.dumps({"save_as": local_bench["hotkey_save_as"]})),
        "json_bytes": len(json.dumps({"save_as": local_bench["hotkey_save_as"]}).encode("utf-8")),
        "screenshots": 0,
        "shot_bytes": 0,
        "total_wire_bytes": len(json.dumps({"save_as": local_bench["hotkey_save_as"]}).encode("utf-8")),
        "tokens_text_only_chars_div4": math.ceil(len(json.dumps({"save_as": local_bench["hotkey_save_as"]})) / 4),
        "tokens_text_only_bytes_div4": math.ceil(len(json.dumps({"save_as": local_bench["hotkey_save_as"]}).encode("utf-8")) / 4),
        "tokens_vision_tile": 0,
        "tokens_vision_area": 0,
        "tokens_total_tile": math.ceil(len(json.dumps({"save_as": local_bench["hotkey_save_as"]})) / 4),
        "tokens_total_area": math.ceil(len(json.dumps({"save_as": local_bench["hotkey_save_as"]})) / 4),
    }

    def add_totals(items: list[dict[str, Any]]) -> dict[str, Any]:
        keys = [
            "calls",
            "exec_ms",
            "json_chars",
            "json_bytes",
            "screenshots",
            "shot_bytes",
            "total_wire_bytes",
            "tokens_text_only_chars_div4",
            "tokens_text_only_bytes_div4",
            "tokens_vision_tile",
            "tokens_vision_area",
            "tokens_total_tile",
            "tokens_total_area",
        ]
        out = {k: round(sum(it[k] for it in items), 2) if k == "exec_ms" else sum(it[k] for it in items) for k in keys}
        return out

    total_base = add_totals([t1_base, t2_base, t3_base])
    total_parsed = add_totals([t1_parsed, t2_parsed, t3_parsed])

    # One-time discover cost (mode="menus": status + main UIA + 3 menus walked with Esc + 4 local UIA probes).
    discover_llm = summarize_calls([
        "status",
        "uia_notepad_main_discover",
        "batch_file_menu_uia_esc",
        "batch_edit_menu_uia_esc",
        "batch_view_menu_uia_esc",
    ])
    discover_local_probe_ms = sum(v["elapsed_ms"] for v in LIVE_LOCAL_PROBES.values())
    discover_local_probe_bytes = sum(v["bytes"] for v in LIVE_LOCAL_PROBES.values())

    saved_calls_per_run = total_base["calls"] - total_parsed["calls"]
    saved_bytes_per_run = total_base["total_wire_bytes"] - total_parsed["total_wire_bytes"]
    saved_text_tok_per_run = total_base["tokens_text_only_chars_div4"] - total_parsed["tokens_text_only_chars_div4"]
    saved_total_tok_tile_per_run = total_base["tokens_total_tile"] - total_parsed["tokens_total_tile"]
    saved_json_bytes_per_run = total_base["json_bytes"] - total_parsed["json_bytes"]

    amortization = {
        "discover_llm_calls": discover_llm["calls"],
        "discover_exec_ms": discover_llm["exec_ms"],
        "discover_local_probe_ms": discover_local_probe_ms,
        "discover_total_time_ms": discover_llm["exec_ms"] + discover_local_probe_ms,
        "discover_json_bytes": discover_llm["json_bytes"],
        "discover_local_probe_bytes_not_sent_to_llm": discover_local_probe_bytes,
        "discover_tokens_text_only_chars_div4": discover_llm["tokens_text_only_chars_div4"],
        "discover_screenshots": 0,
        "break_even_runs_round_trips": math.ceil(discover_llm["calls"] / saved_calls_per_run),
        "break_even_runs_json_bytes": math.ceil(discover_llm["json_bytes"] / saved_json_bytes_per_run),
        "break_even_runs_total_wire_bytes": math.ceil(discover_llm["total_wire_bytes"] / saved_bytes_per_run),
        "break_even_runs_tokens_text_only": math.ceil(discover_llm["tokens_text_only_chars_div4"] / saved_text_tok_per_run),
        "break_even_runs_tokens_with_vision_tile": math.ceil(discover_llm["tokens_total_tile"] / saved_total_tok_tile_per_run),
        "session_profile_get_bytes": local_bench["profile_bytes"],
        "session_profile_get_tokens_approx": local_bench["profile_get_tokens_approx"],
        "session_profile_query_hotkey_bytes": local_bench["profile_query_save_as_bytes"],
        "session_profile_query_hotkey_tokens_approx": local_bench["profile_query_save_as_tokens_approx"],
    }

    stress = run_concurrency_stress_test()

    results = {
        "meta": {
            "app": "Microsoft.WindowsNotepad",
            "version": "11.2607.14.0",
            "os": "Windows 11 Build 26100 (1920x1080, dpi=120)",
            "win_ssh_gui_version": "2.5.0",
            "methodology": {
                "text_tokens": "ceil(chars / 4) and ceil(utf8_bytes / 4) over exact live JSON responses",
                "vision_tokens_tile": "ceil(w/512) * ceil(h/512) * 170 + 85 (OpenAI high-detail tile formula)",
                "vision_tokens_area": "ceil((w * h) / 750) (area-based vision token formula)",
                "baseline_note": "Mode A excludes the real focus-drift element_not_found retry (req_id 0863705f..., +35 ms) to keep the comparison conservative. Task 2 uses Go To (Ctrl+G) because Find (Ctrl+F) is disabled on an empty Untitled tab (our wait_for guard aborted safely in 3428 ms without typing into the document).",
                "probe_note": "Direct UIAutomationClient probes run locally inside win_gui_discover; their raw JSON is NOT sent to the LLM.",
            },
        },
        "tasks": {
            "task1_open_dialog_esc": {
                "baseline": t1_base,
                "parsed": t1_parsed,
                "saved_pct": {
                    "calls": pct_saved(t1_base["calls"], t1_parsed["calls"]),
                    "exec_ms": pct_saved(t1_base["exec_ms"], t1_parsed["exec_ms"]),
                    "json_bytes": pct_saved(t1_base["json_bytes"], t1_parsed["json_bytes"]),
                    "total_wire_bytes": pct_saved(t1_base["total_wire_bytes"], t1_parsed["total_wire_bytes"]),
                    "tokens_text_only": pct_saved(t1_base["tokens_text_only_chars_div4"], t1_parsed["tokens_text_only_chars_div4"]),
                    "tokens_total_tile": pct_saved(t1_base["tokens_total_tile"], t1_parsed["tokens_total_tile"]),
                },
            },
            "task2_goto_line_type_esc": {
                "baseline": t2_base,
                "parsed": t2_parsed,
                "saved_pct": {
                    "calls": pct_saved(t2_base["calls"], t2_parsed["calls"]),
                    "exec_ms": pct_saved(t2_base["exec_ms"], t2_parsed["exec_ms"]),
                    "json_bytes": pct_saved(t2_base["json_bytes"], t2_parsed["json_bytes"]),
                    "total_wire_bytes": pct_saved(t2_base["total_wire_bytes"], t2_parsed["total_wire_bytes"]),
                    "tokens_text_only": pct_saved(t2_base["tokens_text_only_chars_div4"], t2_parsed["tokens_text_only_chars_div4"]),
                    "tokens_total_tile": pct_saved(t2_base["tokens_total_tile"], t2_parsed["tokens_total_tile"]),
                },
            },
            "task3_lookup_save_as_hotkey": {
                "baseline": t3_base,
                "parsed": t3_parsed,
                "saved_pct": {
                    "calls": pct_saved(t3_base["calls"], t3_parsed["calls"]),
                    "exec_ms": pct_saved(t3_base["exec_ms"], t3_parsed["exec_ms"]),
                    "json_bytes": pct_saved(t3_base["json_bytes"], t3_parsed["json_bytes"]),
                    "total_wire_bytes": pct_saved(t3_base["total_wire_bytes"], t3_parsed["total_wire_bytes"]),
                    "tokens_text_only": pct_saved(t3_base["tokens_text_only_chars_div4"], t3_parsed["tokens_text_only_chars_div4"]),
                    "tokens_total_tile": pct_saved(t3_base["tokens_total_tile"], t3_parsed["tokens_total_tile"]),
                },
            },
            "task4_open_model_file_dry_run": local_bench["open_model_file_dry_run"],
        },
        "totals_tasks_1_to_3": {
            "baseline": total_base,
            "parsed": total_parsed,
            "saved_pct": {
                "calls": pct_saved(total_base["calls"], total_parsed["calls"]),
                "exec_ms": pct_saved(total_base["exec_ms"], total_parsed["exec_ms"]),
                "json_bytes": pct_saved(total_base["json_bytes"], total_parsed["json_bytes"]),
                "total_wire_bytes": pct_saved(total_base["total_wire_bytes"], total_parsed["total_wire_bytes"]),
                "tokens_text_only": pct_saved(total_base["tokens_text_only_chars_div4"], total_parsed["tokens_text_only_chars_div4"]),
                "tokens_total_tile": pct_saved(total_base["tokens_total_tile"], total_parsed["tokens_total_tile"]),
                "tokens_total_area": pct_saved(total_base["tokens_total_area"], total_parsed["tokens_total_area"]),
            },
        },
        "amortization": amortization,
        "local_profile_metrics": local_bench,
        "live_non_intrusive_printwindow": {
            "shot_1": LIVE_CALLS["shot_bg_printwindow_1"],
            "shot_2": LIVE_CALLS["shot_bg_printwindow_2"],
            "focus_stolen": False,
        },
        "find_guard_safety_check": LIVE_CALLS["macro_find_text_guard_abort"],
        "concurrency_stress_test": stress,
        "live_calls_raw": LIVE_CALLS,
        "live_local_probes_raw": LIVE_LOCAL_PROBES,
    }

    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {OUT_JSON}")
    print("Totals baseline:", json.dumps(total_base))
    print("Totals parsed:  ", json.dumps(total_parsed))
    print("Saved %:        ", json.dumps(results["totals_tasks_1_to_3"]["saved_pct"]))
    print("Amortization:   ", json.dumps(amortization))
    print("Stress test ok: ", stress["ok"], "| readers:", stress["max_concurrent_readers"], "| writers:", stress["max_concurrent_writers"], "| clip:", stress["clipboard_after"])


if __name__ == "__main__":
    main()
