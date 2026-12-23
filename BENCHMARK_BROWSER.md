# Complex Browser Benchmark: Firefox + GitHub (`Apartman36/win-ssh-gui`)

Live, read-only comparison on a real heavy SPA page (`https://github.com/Apartman36/win-ssh-gui`) in **Mozilla Firefox** (`Windows 11 Build 26100`, `1920×1080`, `dpi=120`, active keyboard layout **`RU`**, `win-ssh-gui v2.5.0`).

Raw dataset: [`benchmarks/firefox_github_benchmark_results.json`](benchmarks/firefox_github_benchmark_results.json)

## Why This Benchmark Is Much Harder Than Notepad

1. **UIA blindness on web DOM:** `win_gui_uia(max_elements=150)` returned **60 elements (`truncated: true`, `10 357 B`, `256 ms`)** — Firefox chrome and hidden context menus only, **0 GitHub DOM elements**.
2. **SoM blindness under default cap:** `win_gui_shot(annotate=true)` returned **60 elements (`10 716 B` JSON + `160 947 B` JPEG, `390 ms`)** — still **0 GitHub DOM elements**.
3. **Heavy full-color screenshots:** `1280×720` JPEGs averaged **`~129 KB`** each (vs `~45 KB` in Notepad).
4. **Layout-dependent single-letter hotkeys:** With **`RU`** layout active, GitHub's single-letter shortcuts (`t`, `g i`, `?`) map to Cyrillic and silently no-op, whereas **cached `relative_coords` anchors** + layout-independent `Ctrl+F` / `Alt+Left` / `KEYEVENTF_UNICODE` `type()` work reliably.
5. **Focus drift & SPA substring trap:**
   - `WindowsTerminal` stole focus once mid-benchmark (`click_uia` scanned only `9` elements); `focus` + `expect_process` prevented misdirected input.
   - `wait_for(window_title="Apartman36/win-ssh-gui")` matches **both** the repo root **and** `"Pull requests · Apartman36/win-ssh-gui"` — confirming the need for negative selectors (`exclude_title`) or unique substrings.

## 4 Live Tasks Measured

1. **Page Find:** `Ctrl+F` → type `"CUIAutomation8"` (`1 of 18 matches`) → `Esc`
2. **File Finder:** `Go to file` anchor `[0.492, 0.287]` (`945, 310`) → type `"mcp"` → `Esc`
3. **SPA Navigation:** `Pull requests` anchor `[0.216, 0.137]` (`415, 148`) → verify title (`Pull requests`) → `Alt+Left` → verify back
4. **Branch/Tag Switcher:** `main` dropdown anchor `[0.151, 0.287]` (`290, 310`) → type `"v2.5"` → `Esc`

## Summary: Mode A (Baseline, No Profile) vs Mode B (Profiled Anchors + Guarded `win_gui_batch`)

| Metric (Tasks 1–4 total) | Mode A (baseline) | Mode B (profiled) | Saved |
|---|---:|---:|---:|
| Calls (round-trips) | 15 | **4** | **−73.3%** |
| Server `exec_ms` | 8 289 ms | **4 855 ms** | **−41.4%** |
| JSON bytes | 32 731 B | **2 758 B** | **−91.6%** |
| Screenshots (JPEG `1280×720`) | 9 (`1 162 809 B`) | **0 (`0 B`)** | **−100%** |
| **Total wire bytes** | **1 195 540 B** | **2 758 B** | **−99.8%** |
| Tokens (text-only, `ceil(B/4)`) | 8 183 | **690** | **−91.6%** |
| Tokens (text + vision tile) | 18 128 | **690** | **−96.2%** |
| Tokens (text + vision area) | 19 244 | **690** | **−96.4%** |

*Baseline is conservative: it excludes the accidental link click, the `RU`-layout single-letter shortcut miss, and the mid-benchmark `WindowsTerminal` focus steal.*

## Amortization (1-Time Discovery / Calibration)

- Cost (`status` + `uia(max_elements=150)` + `shot(annotate=true)`): **3 calls**, `649 ms`, `24 633 B` JSON + `160 947 B` JPEG (`7 264` text+vision tile tokens / `6 159` text-only tokens).
- **Break-even run count:** **1 run** across **every** metric (round-trips, JSON bytes, total wire bytes, text-only tokens, and text+vision tokens).

## Mode B `req_id` Audit Trail

- Task 1 (`Ctrl+F` → `"CUIAutomation8"` → `Esc`): `ff7b0b7d9e92401295bf3a41ce7bed31` (`949 ms`, `6/6`)
- Task 2 (`Go to file` → `"mcp"` → `Esc`): `daeec9e2fb1c49188d4fced316f6383e` (`1145 ms`, `5/5`)
- Task 3 (`Pull requests` → `wait_for` → `Alt+Left` → `wait_for`): `6b4d8cbe68124fb6b993d5a497c83f3b` (`1676 ms`, `6/6`)
- Task 4 (`Branch/Tag` → `"v2.5"` → `Esc`): `a8ceff206c8b444ba20f0077fe11be86` (`1085 ms`, `5/5`)
