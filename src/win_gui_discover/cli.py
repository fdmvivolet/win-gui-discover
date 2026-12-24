"""CLI entrypoint for win-gui-discover."""

from __future__ import annotations

import argparse
import importlib
import json
import os
import shlex
import sys
import time
from pathlib import Path
from typing import Any

from .backend import StdioMcpBackend
from .discover import win_gui_discover
from .launcher import launch_detached
from .macro import win_gui_run_macro
from .mcp_server import DiscoverMcpServer, serve_stdio
from .schema import (
    DEFAULT_PROFILES_DIR,
    list_profiles,
    load_profile,
    merge_profiles,
    profile_path_for,
    save_profile,
    validate_profile,
)
from .telemetry import DEFAULT_METRICS_LOG_ENV, TelemetryLogger, load_audit_entries, resolve_metrics_log_path


def _parse_params(items: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for item in items:
        if "=" not in item:
            raise ValueError(f"Invalid --param {item!r}; expected KEY=VALUE")
        k, v = item.split("=", 1)
        out[k.strip()] = v
    return out


def _print_json(data: dict[str, Any]) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="win-gui-discover", description="App Capability Map MVP CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_val = sub.add_parser("validate-profile", help="Validate a profile JSON against the schema")
    p_val.add_argument("path", help="Path to profile JSON file")

    p_list = sub.add_parser("list-profiles", help="List profiles in profiles directory")
    p_list.add_argument("--profiles-dir", default=str(DEFAULT_PROFILES_DIR))

    p_disc = sub.add_parser("discover", help="Run win_gui_discover via an upstream win-ssh-gui >= 2.6.0 MCP command")
    p_disc.add_argument("--upstream-cmd", default=os.environ.get("WIN_SSH_GUI_MCP_CMD", ""), required=False)
    p_disc.add_argument("--process", default="")
    p_disc.add_argument("--hwnd", type=int, default=None)
    p_disc.add_argument("--mode", choices=["passive", "menus"], default="passive")
    p_disc.add_argument("--depth", type=int, default=8)
    p_disc.add_argument("--max-elements", type=int, default=150)
    p_disc.add_argument("--version", default=None)
    p_disc.add_argument("--save", action="store_true")
    p_disc.add_argument("--profiles-dir", default=str(DEFAULT_PROFILES_DIR))
    p_disc.add_argument("--metrics-log", default=os.environ.get(DEFAULT_METRICS_LOG_ENV, ""))

    p_run = sub.add_parser("run-macro", help="Compile or run a macro from a profile JSON")
    p_run.add_argument("profile", help="Path to profile JSON file")
    p_run.add_argument("macro", help="Macro name")
    p_run.add_argument("--param", action="append", default=[], help="Macro parameter KEY=VALUE")
    p_run.add_argument("--dry-run", action="store_true")
    p_run.add_argument("--confirm", action="store_true")
    p_run.add_argument("--upstream-cmd", default=os.environ.get("WIN_SSH_GUI_MCP_CMD", ""))
    p_run.add_argument("--rect", default="", help="Optional active window rect x,y,w,h for relative_coords in dry-run")
    p_run.add_argument("--metrics-log", default=os.environ.get(DEFAULT_METRICS_LOG_ENV, ""))

    p_launch = sub.add_parser("launch", help="Launch an executable detached from parent Job Objects")
    p_launch.add_argument("exe", help="Executable path or command name")
    p_launch.add_argument("--arg", action="append", default=[], dest="launch_args", help="Command-line argument (repeatable)")
    p_launch.add_argument("--cwd", default=None, help="Optional working directory")
    p_launch.add_argument("--wait-window-process", default="", help="Optional process name to wait for via win_gui_status")
    p_launch.add_argument("--wait-timeout-ms", type=int, default=10000)
    p_launch.add_argument("--upstream-cmd", default=os.environ.get("WIN_SSH_GUI_MCP_CMD", ""))
    p_launch.add_argument("--metrics-log", default=os.environ.get(DEFAULT_METRICS_LOG_ENV, ""))

    p_diff = sub.add_parser("profile-diff", help="Compare two app profile JSON files")
    p_diff.add_argument("old_profile", help="Path to baseline profile JSON")
    p_diff.add_argument("new_profile", help="Path to updated profile JSON")

    p_help = sub.add_parser("help-search", help="Search local HTML/Markdown/text help docs via BM25")
    p_help.add_argument("query", help="Search query")
    p_help.add_argument("--path", action="append", required=True, dest="help_paths", help="Doc file or directory (repeatable)")
    p_help.add_argument("--top-k", type=int, default=5)

    p_exp_skill = sub.add_parser("export-skill", help="Export a profile JSON to compact SKILL.md")
    p_exp_skill.add_argument("profile", help="Path to profile JSON")
    p_exp_skill.add_argument("--max-tokens", type=int, default=500)
    p_exp_skill.add_argument("--output", default="", help="Optional output Markdown path")

    p_exp_macro = sub.add_parser("export-macro", help="Export a macro to standalone Python or PowerShell")
    p_exp_macro.add_argument("profile", help="Path to profile JSON")
    p_exp_macro.add_argument("macro", help="Macro name")
    p_exp_macro.add_argument("--lang", choices=["python", "powershell"], default="python")
    p_exp_macro.add_argument("--output", default="", help="Optional output script path")

    p_replay = sub.add_parser("replay-report", help="Generate self-contained HTML replay report from JSONL metrics log")
    p_replay.add_argument("metrics_log", help="Path to JSONL metrics/audit log")
    p_replay.add_argument("--title", default="GUI Replay Report")
    p_replay.add_argument("--output", default="", help="Optional output HTML path")

    p_mcp = sub.add_parser("mcp", help="Run thin stdio MCP server")
    p_mcp.add_argument("--upstream-cmd", default=os.environ.get("WIN_SSH_GUI_MCP_CMD", ""))
    p_mcp.add_argument("--profiles-dir", default=str(DEFAULT_PROFILES_DIR))
    p_mcp.add_argument(
        "--metrics-log",
        default=os.environ.get(DEFAULT_METRICS_LOG_ENV, ""),
        help=f"Optional JSONL telemetry/audit log path (or env {DEFAULT_METRICS_LOG_ENV}).",
    )

    args = parser.parse_args(argv)

    if args.command == "validate-profile":
        data = load_profile(args.path, validate=False)
        errs = validate_profile(data)
        _print_json({"ok": len(errs) == 0, "path": args.path, "errors": errs})
        return 0 if not errs else 1

    if args.command == "list-profiles":
        _print_json({"ok": True, "profiles": list_profiles(args.profiles_dir)})
        return 0

    if args.command == "run-macro":
        profile = load_profile(args.profile, validate=False)
        params = _parse_params(args.param)
        rect = None
        if args.rect:
            parts = [int(x.strip()) for x in args.rect.split(",")]
            if len(parts) != 4:
                raise ValueError("--rect must be x,y,w,h")
            rect = parts
        backend = None
        telemetry = TelemetryLogger(resolve_metrics_log_path(args.metrics_log or None))
        t0 = time.perf_counter()
        try:
            if not args.dry_run:
                if not args.upstream_cmd.strip():
                    res = {"ok": False, "error_code": "missing_backend", "error": "Provide --upstream-cmd or use --dry-run"}
                    telemetry.record_payload(tool="win_gui_run_macro", payload=res, exec_ms=(time.perf_counter() - t0) * 1000.0)
                    _print_json(res)
                    return 2
                backend = StdioMcpBackend(shlex.split(args.upstream_cmd, posix=(os.name != "nt")))
            res = win_gui_run_macro(
                backend,  # type: ignore[arg-type]
                profile,
                args.macro,
                params=params,
                dry_run=args.dry_run,
                confirm=args.confirm,
                active_window_rect=rect,
            )
            telemetry.record_payload(tool="win_gui_run_macro", payload=res, exec_ms=(time.perf_counter() - t0) * 1000.0)
            _print_json(res)
            return 0 if res.get("ok") else 1
        finally:
            if backend is not None:
                backend.close()

    if args.command == "launch":
        backend = None
        telemetry = TelemetryLogger(resolve_metrics_log_path(args.metrics_log or None))
        t0 = time.perf_counter()
        try:
            wait_proc = args.wait_window_process.strip() or None
            if wait_proc and args.upstream_cmd.strip():
                backend = StdioMcpBackend(shlex.split(args.upstream_cmd, posix=(os.name != "nt")))
            res = launch_detached(
                args.exe,
                args=args.launch_args or None,
                cwd=args.cwd,
                wait_window_process=wait_proc,
                wait_timeout_ms=args.wait_timeout_ms,
                backend=backend,
            )
            telemetry.record_payload(tool="win_gui_launch", payload=res, exec_ms=(time.perf_counter() - t0) * 1000.0)
            _print_json(res)
            return 0 if res.get("ok") else 1
        finally:
            if backend is not None:
                backend.close()

    if args.command == "discover":
        telemetry = TelemetryLogger(resolve_metrics_log_path(args.metrics_log or None))
        t0 = time.perf_counter()
        if not args.upstream_cmd.strip():
            res = {"ok": False, "error_code": "missing_backend", "error": "Provide --upstream-cmd"}
            telemetry.record_payload(tool="win_gui_discover", payload=res, exec_ms=(time.perf_counter() - t0) * 1000.0)
            _print_json(res)
            return 2
        backend = StdioMcpBackend(shlex.split(args.upstream_cmd, posix=(os.name != "nt")))
        try:
            res = win_gui_discover(
                backend,
                process=args.process,
                hwnd=args.hwnd,
                mode=args.mode,
                depth=args.depth,
                max_elements=args.max_elements,
                version=args.version,
            )
            if res.get("ok") and args.save:
                prof = res["profile"]
                dest = profile_path_for(prof["process"], prof["version"], args.profiles_dir)
                if dest.is_file():
                    prof = merge_profiles(load_profile(dest, validate=False), prof)
                    res["profile"] = prof
                res["saved_path"] = str(save_profile(prof, dest))
            telemetry.record_payload(tool="win_gui_discover", payload=res, exec_ms=(time.perf_counter() - t0) * 1000.0)
            _print_json(res)
            return 0 if res.get("ok") else 1
        finally:
            backend.close()

    if args.command == "profile-diff":
        try:
            schema_mod = importlib.import_module(".schema", package=__package__)
            diff_fn = getattr(schema_mod, "profile_diff", None)
        except ImportError:
            diff_fn = None
        if not callable(diff_fn):
            _print_json({"ok": False, "error_code": "not_available", "error": "schema.profile_diff is not available"})
            return 2
        old_data = load_profile(args.old_profile, validate=False)
        new_data = load_profile(args.new_profile, validate=False)
        out = diff_fn(old_data, new_data)
        res = dict(out) if isinstance(out, dict) else {"diff": out}
        res.setdefault("ok", True)
        _print_json(res)
        return 0

    if args.command == "help-search":
        try:
            hs_mod = importlib.import_module(".help_search", package=__package__)
            search_fn = getattr(hs_mod, "search_help", None)
        except ImportError:
            search_fn = None
        if not callable(search_fn):
            _print_json({"ok": False, "error_code": "not_available", "error": "help_search.search_help is not available"})
            return 2
        out = search_fn(args.help_paths, args.query, top_k=max(1, args.top_k))
        res = dict(out) if isinstance(out, dict) else {"results": out}
        res.setdefault("ok", True)
        _print_json(res)
        return 0

    if args.command == "export-skill":
        try:
            exp_mod = importlib.import_module(".exporter", package=__package__)
            export_fn = getattr(exp_mod, "export_profile_to_skill_md", None)
        except ImportError:
            export_fn = None
        if not callable(export_fn):
            _print_json({"ok": False, "error_code": "not_available", "error": "exporter.export_profile_to_skill_md is not available"})
            return 2
        data = load_profile(args.profile, validate=False)
        md = export_fn(data, max_tokens=max(50, int(args.max_tokens)))
        if args.output:
            out_path = Path(args.output)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(md, encoding="utf-8")
            _print_json({"ok": True, "output": str(out_path), "bytes": len(md.encode("utf-8"))})
        else:
            print(md)
        return 0

    if args.command == "export-macro":
        fn_name = "export_macro_to_python" if args.lang == "python" else "export_macro_to_powershell"
        try:
            exp_mod = importlib.import_module(".exporter", package=__package__)
            export_fn = getattr(exp_mod, fn_name, None)
        except ImportError:
            export_fn = None
        if not callable(export_fn):
            _print_json({"ok": False, "error_code": "not_available", "error": f"exporter.{fn_name} is not available"})
            return 2
        data = load_profile(args.profile, validate=False)
        script = export_fn(data, args.macro)
        if args.output:
            out_path = Path(args.output)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(script, encoding="utf-8")
            _print_json({"ok": True, "output": str(out_path), "language": args.lang, "bytes": len(script.encode("utf-8"))})
        else:
            print(script)
        return 0

    if args.command == "replay-report":
        try:
            exp_mod = importlib.import_module(".exporter", package=__package__)
            report_fn = getattr(exp_mod, "generate_replay_html", None)
        except ImportError:
            report_fn = None
        if not callable(report_fn):
            _print_json({"ok": False, "error_code": "not_available", "error": "exporter.generate_replay_html is not available"})
            return 2
        entries = load_audit_entries(args.metrics_log)
        html = report_fn(entries, title=args.title)
        if args.output:
            out_path = Path(args.output)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(html, encoding="utf-8")
            _print_json({"ok": True, "output": str(out_path), "entries": len(entries), "bytes": len(html.encode("utf-8"))})
        else:
            print(html)
        return 0

    if args.command == "mcp":
        backend = None
        if args.upstream_cmd.strip():
            backend = StdioMcpBackend(shlex.split(args.upstream_cmd, posix=(os.name != "nt")))
        server = DiscoverMcpServer(
            backend=backend,
            profiles_dir=args.profiles_dir,
            metrics_log=args.metrics_log or None,
        )
        try:
            return serve_stdio(server)
        finally:
            if backend is not None:
                backend.close()

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
