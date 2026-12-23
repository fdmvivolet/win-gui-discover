# Benchmark: Parsed Profile (`notepad_11.2607.14.0.json`) vs Raw Baseline Loop

Honest, reproducible comparison against **Windows 11 Notepad `11.2607.14.0`** (`Windows 11 Build 26100`, `1920×1080`, `dpi=120`, `session_id=15`, `win-ssh-gui v2.5.0`).

Raw machine-readable dataset: [`benchmarks/notepad_benchmark_results.json`](benchmarks/notepad_benchmark_results.json)  
Reproducible script: [`benchmarks/bench_notepad.py`](benchmarks/bench_notepad.py)

## Methodology

- **Every server metric (`exec_ms`, JSON chars/bytes, JPEG `shot_bytes`, `shot_size`)** comes directly from real `win-ssh-gui v2.5.0` MCP calls (exact `req_id`s preserved in JSON).
- **Text token estimate:** `ceil(chars / 4)` (and `ceil(utf8_bytes / 4)` reported in JSON).
- **Vision token estimates (reported alongside text-only):**
  - *Tile formula (OpenAI high-detail style):* `ceil(w / 512) * ceil(h / 512) * 170 + 85`
  - *Area formula:* `ceil((w * h) / 750)`
- **Conservative baseline:** Mode A **excludes** the real focus-drift `element_not_found` retry (`req_id: 0863705f...`, `+35 ms`) that occurred when clicking `File` across separate turns.
- **Task 2 note (`Find` vs `Go to`):** On an empty `Untitled` tab in Windows 11 Notepad, `Find` (`Ctrl+F`) is `enabled: false`. Our compiled `find_text` macro hit `wait_timeout` on `wait_for(uia_text="Find")` (`3428 ms`, `failed_step_index: 2`, error JSON `796 B`) and **stopped cleanly before typing `"benchmark"`** — preventing corrupted input. Task 2 therefore measures the equivalent enabled dialog `Go to` (`Ctrl+G` → type `"1"` → `Esc`).
- **Local UIA probe note:** Direct `UIAutomationClient` probes (`probe-uia`) execute locally inside `win_gui_discover`; their raw JSON (`116 717 B` total) is **not** sent to the LLM.

## Summary: Mode A (Baseline, No Profile) vs Mode B (Parsed Profile + `win_gui_batch`)

| Task | Metric | Mode A (baseline) | Mode B (parsed) | Saved |
|---|---|---:|---:|---:|
| **1. Open `Open` dialog & `Esc`** | Calls (round-trips) | 7 | **1** | **−85.7%** |
| | `exec_ms` | 1 755 ms | **786 ms**¹ | **−55.2%** |
| | JSON bytes | 13 831 B | **562 B** | **−95.9%** |
| | Screenshots (JPEG) | 2 (`70 112 B`) | **0 (`0 B`)** | **−100%** |
| | Tokens (text-only) | 3 422 | **141** | **−95.9%** |
| | Tokens (text + vision tile) | 5 632 | **141** | **−97.5%** |
| **2. Open `Go to` (`Ctrl+G`), type `"1"`, `Esc`** | Calls (round-trips) | 4 | **1** | **−75.0%** |
| | `exec_ms` | 2 526 ms | **929 ms** | **−63.2%** |
| | JSON bytes | 13 504 B | **504 B** | **−96.3%** |
| | Screenshots (JPEG) | 2 (`115 787 B`) | **0 (`0 B`)** | **−100%** |
| | Tokens (text-only) | 3 354 | **126** | **−96.2%** |
| | Tokens (text + vision tile) | 6 244 | **126** | **−98.0%** |
| **3. Look up `Save as` hotkey (`Ctrl+Shift+S`)** | Calls (round-trips) | 4 | **0**³ | **−100%** |
| | `exec_ms` | 1 682 ms | **0.002 ms** | **−100%** |
| | JSON bytes | 12 569 B | **27 B**³ | **−99.8%** |
| | Screenshots (JPEG)² | 1 (`40 464 B`) | **0 (`0 B`)** | **−100%** |
| | Tokens (text-only) | 3 120 | **7** | **−99.8%** |
| | Tokens (text + vision tile) | 4 225 | **7** | **−99.8%** |
| **TOTAL (Tasks 1–3)** | **Calls (round-trips)** | **15** | **2** | **−86.7%** |
| | **`exec_ms`** | **5 963 ms** | **1 715 ms** | **−71.2%** |
| | **JSON bytes** | **39 904 B** | **1 093 B** | **−97.3%** |
| | **Screenshots (JPEG)** | **5 (`226 363 B`)** | **0 (`0 B`)** | **−100%** |
| | **Total wire bytes** | **266 267 B** | **1 093 B** | **−99.6%** |
| | **Tokens (text-only)** | **9 896** | **274** | **−97.2%** |
| | **Tokens (text + vision tile)** | **16 101** | **274** | **−98.3%** |
| | **Tokens (text + vision area)** | **18 393** | **274** | **−98.5%** |

¹ A second live run of `open_file_dialog` took `1 187 ms` (`req_id: 1a30e71f...`); `786 ms` (`req_id: 51157877...`) is the warm run recorded here.  
² In `win-ssh-gui v2.5.0`, `win_gui_uia` does **not** expose `AcceleratorKey`, so the baseline agent must read a screenshot of the `File` menu (`1280×768`, `40 464 B`) to learn `Ctrl+Shift+S`.  
³ Assumes the profile is already loaded in memory. Fetching the **entire** profile over MCP via `win_gui_profile_get` costs **`31 187 B` (`~7 797` tokens)** once per session; fetching just the hotkey via **`win_gui_profile_query(profile, hotkey="save_as")`** costs only **`251 B` (`~63` tokens)**.

### Task 4: Parameterized Macro Compilation (`open_model_file`, `dry_run=true`)

- `compile_ms`: **`11.36 ms`** (local Python, `0` GUI calls, `0` screenshots)
- Compiled `win_gui_batch` payload: **`483 B`** (`6` guarded steps with `{path}` + `{basename}` substitution and `wait_for(active_window="Notepad")`)
- Full `dry_run` response (with `step_map`, `anchor_audit`, `injected_guards`, `warnings`): **`2 228 B`**
- Profile file on disk (`profiles/notepad_11.2607.14.0.json`): **`31 187 B`**, loads in **`11.927 ms`**.

## Amortization (1-Time `win_gui_discover(mode="menus")`)

| One-time discovery component | Measured value |
|---|---:|
| LLM round-trips (`status` + `uia` + 3 menu batches) | **5 calls** |
| Server `exec_ms` | **2 696 ms** |
| Local `probe-uia` time (4 probes: main + File + Edit + View) | **2 680 ms** |
| Total wall discovery time | **5 376 ms** |
| LLM JSON response bytes | **40 985 B** |
| Local probe bytes (not sent to LLM) | **116 717 B** |
| Screenshots | **0** |
| Estimated text tokens (`ceil(chars / 4)`) | **10 143** |
| Session fetch overhead (`win_gui_profile_get`, full JSON) | **31 187 B (`~7 797` tokens)** |
| Targeted fetch (`win_gui_profile_query`, `hotkey="save_as"`) | **251 B (`~63` tokens)** |

**Break-even run count `N`** (for repeating Tasks 1–3):

| Metric | Saved per run | Break-even `N` |
|---|---:|---:|
| Round-trips | 13 calls | **1 run** |
| Total wire bytes (incl. JPEG) | 265 174 B | **1 run** |
| Tokens (text + vision, tile) | 15 827 tokens | **1 run** |
| JSON bytes (text-only) | 38 811 B | **2 runs** |
| Tokens (text-only) | 9 622 tokens | **2 runs** |

## Non-Intrusive Parallel `PrintWindow` Check (Live `win-ssh-gui v2.5.0`)

With `WindowsTerminal` focused (`Notepad` occluded behind it), two parallel `win_gui_shot(window="Notepad")` calls and one `win_gui_status` call executed cleanly:

- Shot 1: `exec_ms: 65`, `background: true`, `shot_bytes: 27 930`, `1280×767`, `frame_hash: e8c41e440c206be5`
- Shot 2: `exec_ms: 62`, `background: true`, `shot_bytes: 27 930`, `1280×767`, `frame_hash: e8c41e440c206be5`
- Focus remained on `WindowsTerminal` (`focus_stolen: false`).

## Concurrency & Clipboard Isolation Stress Test (`benchmarks/bench_notepad.py`)

Executed via `ConcurrencyCoordinator` + `CoordinatedBackend` (`MockGuiBackend`, **in-process** single-process RWLock):

> **Scope note:** `ConcurrencyCoordinator` serializes threads **within a single `mcp_server.py` process**. On the transport side, `StdioMcpBackend` multiplexes requests by JSON-RPC `id` with a background reader thread, while upstream `win_ssh_gui_mcp.py` currently dispatches its stdin loop sequentially; cross-process multi-agent locking requires a lock inside the `win-ssh-gui` C# listener or an external Windows named mutex / file lock.

- **Phase 1 — 4 parallel non-intrusive readers** (`status`, `shot(window="Notepad")`, `uia`, `discover(mode="passive")`):
  - Completed in **`31.43 ms`** (with `25 ms` simulated I/O each + `threading.Barrier(4)`)
  - **`max_concurrent_readers: 4`** (true parallelism, zero blocking between readers)
- **Phase 2 — 2 competing exclusive macros (`agent-A`, `agent-B`) + 2 competing `paste_via_slot` calls (`clip-1`, `clip-2`)**:
  - Completed in **`105.93 ms`**, `0` errors
  - **`max_concurrent_writers: 1`**
  - Batch sequence strictly paired: `["batch_start", "batch_end", "batch_start", "batch_end"]`
  - Per-agent clipboard payloads isolated: `["SLOT_PAYLOAD_1", "SLOT_PAYLOAD_2"]`
  - System clipboard preserved: **`"USER_ORIGINAL_CLIPBOARD"`** (`clipboard_ops: 2`, `clipboard_restores: 2`, `clipboard_restore_failures: 0`)
  - Contention metrics: `contention_waits: 3`, `total_wait_ms: 178.091 ms`.

## Re-run

```powershell
python benchmarks\bench_notepad.py
```
