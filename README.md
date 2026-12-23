# win-gui-discover

Standalone **App Capability Map** layer (`win_gui_discover` + versioned app profiles + `win_gui_run_macro` + concurrency coordinator) built on top of [`win-ssh-gui`](https://github.com/Apartman36/win-ssh-gui) **`>= 2.6.0`**.

Origin: RFC [#16](https://github.com/Apartman36/win-ssh-gui/issues/16) and field feedback [#15](https://github.com/Apartman36/win-ssh-gui/issues/15). Zero mandatory runtime dependencies (Python 3.9+ stdlib only).

## Why `win-gui-discover` + `win-ssh-gui >= 2.6.0`

`win-ssh-gui v2.6.0` keeps its C# bridge minimal (`< 100 KB`) and provides native OS-bridge primitives:
- global `expect_process` / `expect_pid` / `expect_hwnd` across all mutating actions and top-level `win_gui_batch`;
- deadlock-free `wait_for` inside `win_gui_batch`;
- structured window selectors (`process`, `title_regex` with 200 ms ReDoS timeout, `exclude_title`, `hwnd`);
- verified `clipboard set` (`clipboard_len`, `verified: true`) and format-preserving `win_gui_type(paste=true)`;
- native `accelerator_key` and `access_key` directly from `CUIAutomation8` (`win_gui_uia`).

`win-gui-discover` builds the higher-level workflow layer on top — **no temp PowerShell scripts, no extra binaries**:
- **`schemas/app_profile.schema.json`** — Draft 2020-12 schema for `profiles/<app>_<version>.json` (`windows`, `menus`, `hotkeys`, `controls`, `macros`, `anchor_fallback_order`).
- **`discover.py`** — `mode="passive"` (strictly non-intrusive: zero clicks, zero focus changes) and `mode="menus"` (safe top-level menu walk with EN/RU destructive-label deny-list, foreground guard, `System` menu skip, `PopupHost` + `Esc` cleanup), plus browser UIA truncation warnings and hidden context-menu filtering.
- **`macro.py`** — compiles parameterized macros into guarded `win_gui_batch` payloads with top-level `expect_process`, `{param}`/`{basename}`/`{stem}`/`{dirname}` substitution, `anchor_fallback_order` resolution (`api_cli -> hotkey -> uia -> relative_coords -> vision`), auto-detected non-Latin `keyboard_layout` fallback for `layout_sensitive` hotkeys, multi-window active-rect selection, native `exclude_title`/`title_regex` forwarding to `wait_for` (plus defense-in-depth `post_condition_mismatch` checking), `dry_run=true`, confirmation gates, and structured failure reporting.
- **`concurrency.py` & `backend.py`** — in-process writer-preferring, thread-reentrant RWLock separating `parallel_safe` reads (`status`, `ping`, `shot`, `uia`, `wait_for`, `discover(mode="passive")`, `win_gui_profile_query`, `win_gui_concurrency_status`) from `exclusive` intrusive operations, target-bound per-agent clipboard slots (`use_native_paste=true` default via `win_gui_type(paste=true)` to preserve all clipboard formats and avoid polluting `Win+V` history), and a multiplexed `StdioMcpBackend`.
- **`safety.py`** — EN/RU destructive-label deny-list, dangerous hotkey checks (`Alt+F4`, `Shift+Delete`, `Ctrl+Alt+Delete`, `Ctrl+Q`), untrusted UIA text sanitization, and per-user home-path redaction (`redact_user_path`).
- **`schema.py`** — validation (`jsonschema` if installed + zero-dep fallback), `merge_profiles`, and compact `query_profile` (`~251 B` / `~63` tokens for a single hotkey vs `~31 KB` / `~7 800` tokens for the full profile).
- **`mcp_server.py` & `cli.py`** — zero-dependency stdio MCP wrapper (with strict `_parse_bool`, `profiles_dir` path-traversal confinement, UTF-8 BOM safety, and flat schemas free of `oneOf`/`anyOf`) and CLI.

## Install

```bash
pip install git+https://github.com/fdmvivolet/win-gui-discover.git
```

Or editable from a clone:

```bash
python -m pip install --no-build-isolation --no-deps -e .
```

Optional JSON Schema validation extra: `pip install ".[schema]"`.

## Usage

### Run tests

```bash
python -m pytest -v
```

### Validate & inspect profiles

```bash
python -m win_gui_discover.cli validate-profile profiles/notepad_11.2607.14.0.json
python -m win_gui_discover.cli list-profiles
```

### Preview a compiled macro (`dry_run`)

```bash
python -m win_gui_discover.cli run-macro profiles/notepad_11.2607.14.0.json open_model_file --param path="C:\demo\sample.txt" --dry-run
```

### Run against `win-ssh-gui >= 2.6.0` MCP server

```bash
export WIN_SSH_GUI_MCP_CMD="win-ssh-gui-mcp --local"
python -m win_gui_discover.cli discover --process Notepad --mode menus --save
python -m win_gui_discover.cli run-macro profiles/notepad_11.2607.14.0.json open_file_dialog
```

### Thin stdio MCP server

```bash
win-gui-discover-mcp --upstream-cmd "win-ssh-gui-mcp --local" --profiles-dir profiles
```

Exposed MCP tools:
- `win_gui_discover(process?, hwnd?, mode="passive"|"menus", depth?, max_elements?, max_menus?, timeout_ms?, version?, allow_labels?, save?, compact?, output_path?, agent_id?)`
- `win_gui_run_macro(profile, macro, params?, dry_run?, strict_process_guard?, confirm?, expected_layout_hash?, keyboard_layout?, want_shot?, agent_id?)`
- `win_gui_paste_slot(agent_id?, text?, expect_process?, expect_title?, expect_hwnd?, paste_delay_ms?, press_enter?, force_overwrite?, use_native_paste?)` *(defaults to `use_native_paste=true`)*
- `win_gui_concurrency_status()`
- `win_gui_profile_list()`
- `win_gui_profile_get(profile)`
- `win_gui_profile_query(profile, hotkey?, macro?, menu_item?, control?)`
- `win_gui_profile_validate(profile_path? | profile_data?)`

## Concurrency & Windows Isolation Matrix

`ConcurrencyCoordinator` guards threads **inside a single `mcp_server.py` process** (`StdioMcpBackend` pipelines client RPC by JSON-RPC `id`; upstream `win_ssh_gui_mcp.py` handles stdin sequentially). For separate OS processes on one desktop, use locking inside the C# listener or a Windows named mutex / file lock.

| Mechanism | Focus / Active Window | Cursor / `SendInput` | System Clipboard | Recommended Use |
|---|---|---|---|---|
| **Virtual Desktops (`Win+Tab`)** | Shared | Shared | Shared | Visual organization only — **does NOT isolate agents** |
| **Win32 `CreateDesktop`** | Separate desktop handle | Shared input queue caveats | **Shared** | Insufficient for concurrent `SendInput`/clipboard |
| **Hybrid (`ConcurrencyCoordinator`)** | Serialized for intrusive ops | Serialized per `win_gui_batch` | Isolated via `win_gui_type(paste=true)` / target-bound slot | Single-session parallel reads + atomic batches |
| **Separate RDP Sessions / Hyper-V VM** | **Fully isolated** | **Fully isolated** | **Fully isolated** | True parallel multi-agent GUI automation |

## Benchmarks (Captured on `win-ssh-gui v2.5.0`)

### 1. Windows 11 Notepad `11.2607.14.0`

See [`BENCHMARK.md`](BENCHMARK.md) and [`benchmarks/notepad_benchmark_results.json`](benchmarks/notepad_benchmark_results.json) (re-run with `python benchmarks/bench_notepad.py`):
- **Round-trips:** `15 → 2` (**−86.7%**)
- **Server `exec_ms`:** `5 963 ms → 1 715 ms` (**−71.2%**)
- **Screenshots:** `5 (226 363 B) → 0` (**−100%**)
- **Total wire bytes:** `266 267 B → 1 093 B` (**−99.6%**)
- **Tokens (text-only):** `9 896 → 274` (**−97.2%**); **with vision (tile formula):** `16 101 → 274` (**−98.3%**)
- **Amortization (`mode="menus"`):** breaks even in **1 run** (round-trips / wire bytes / vision+text) or **2 runs** (text-only).

### 2. Firefox + GitHub SPA (`Apartman36/win-ssh-gui`, active layout `RU`)

See [`BENCHMARK_BROWSER.md`](BENCHMARK_BROWSER.md) and [`benchmarks/firefox_github_benchmark_results.json`](benchmarks/firefox_github_benchmark_results.json):
- **Round-trips:** `15 → 4` (**−73.3%**)
- **Server `exec_ms`:** `8 289 ms → 4 855 ms` (**−41.4%**)
- **Screenshots (`1280×720`):** `9 (1 162 809 B) → 0` (**−100%**)
- **Total wire bytes:** `1 195 540 B → 2 758 B` (**−99.8%**)
- **Tokens (text-only):** `8 183 → 690` (**−91.6%**); **with vision (tile formula):** `18 128 → 690` (**−96.2%**)
- **Amortization:** **1 run** across every metric.

## License

MIT — see [`LICENSE`](LICENSE).
