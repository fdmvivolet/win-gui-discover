"""CLI entrypoint for win-gui-discover."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import sys
from pathlib import Path
from typing import Any

from .backend import StdioMcpBackend
from .discover import win_gui_discover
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

    p_run = sub.add_parser("run-macro", help="Compile or run a macro from a profile JSON")
    p_run.add_argument("profile", help="Path to profile JSON file")
    p_run.add_argument("macro", help="Macro name")
    p_run.add_argument("--param", action="append", default=[], help="Macro parameter KEY=VALUE")
    p_run.add_argument("--dry-run", action="store_true")
    p_run.add_argument("--confirm", action="store_true")
    p_run.add_argument("--upstream-cmd", default=os.environ.get("WIN_SSH_GUI_MCP_CMD", ""))
    p_run.add_argument("--rect", default="", help="Optional active window rect x,y,w,h for relative_coords in dry-run")

    p_mcp = sub.add_parser("mcp", help="Run thin stdio MCP server")
    p_mcp.add_argument("--upstream-cmd", default=os.environ.get("WIN_SSH_GUI_MCP_CMD", ""))
    p_mcp.add_argument("--profiles-dir", default=str(DEFAULT_PROFILES_DIR))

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
        try:
            if not args.dry_run:
                if not args.upstream_cmd.strip():
                    _print_json({"ok": False, "error_code": "missing_backend", "error": "Provide --upstream-cmd or use --dry-run"})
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
            _print_json(res)
            return 0 if res.get("ok") else 1
        finally:
            if backend is not None:
                backend.close()

    if args.command == "discover":
        if not args.upstream_cmd.strip():
            _print_json({"ok": False, "error_code": "missing_backend", "error": "Provide --upstream-cmd"})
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
            _print_json(res)
            return 0 if res.get("ok") else 1
        finally:
            backend.close()

    if args.command == "mcp":
        backend = None
        if args.upstream_cmd.strip():
            backend = StdioMcpBackend(shlex.split(args.upstream_cmd, posix=(os.name != "nt")))
        server = DiscoverMcpServer(backend=backend, profiles_dir=args.profiles_dir)
        try:
            return serve_stdio(server)
        finally:
            if backend is not None:
                backend.close()

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
