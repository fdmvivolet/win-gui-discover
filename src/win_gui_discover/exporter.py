"""Ecosystem exporters for OpenGUIProfile: MCP tools, OpenAPI 3.1, HTML replay, scripts, and SKILL.md.

Pure-stdlib implementation (Ideas #9, #82, #85, #87).
"""

from __future__ import annotations

import html
import json
import math
from typing import Any

from .models import normalize_process_name, slugify_action_name


def _app_slug(profile: dict[str, Any]) -> str:
    return slugify_action_name(normalize_process_name(str(profile.get("process", "app")))) or "app"


def _ps_single_quote(value: str) -> str:
    """Escape a string safely for PowerShell single-quoted literals."""
    return "'" + str(value).replace("'", "''") + "'"


def _ps_param_name(name: str) -> str:
    cleaned = "".join(ch if (ch.isalnum() or ch == "_") else "_" for ch in str(name))
    if not cleaned or cleaned[0].isdigit():
        cleaned = f"p_{cleaned}"
    return cleaned


def export_profile_to_mcp_tools(profile: dict[str, Any]) -> list[dict[str, Any]]:
    """Convert profile macros and key hotkeys into flat MCP Tool definitions (no oneOf/anyOf)."""
    slug = _app_slug(profile)
    tools: list[dict[str, Any]] = []
    seen_names: set[str] = set()

    for macro_name, macro_def in sorted((profile.get("macros") or {}).items()):
        if not isinstance(macro_def, dict):
            continue
        m_slug = slugify_action_name(str(macro_name)) or "macro"
        tool_name = f"{slug}_{m_slug}"
        if tool_name in seen_names:
            continue
        seen_names.add(tool_name)

        params = [str(p) for p in (macro_def.get("params") or [])]
        defaults = macro_def.get("param_defaults") or {}
        destructive = bool(macro_def.get("destructive") or macro_def.get("require_confirm"))

        properties: dict[str, Any] = {}
        required: list[str] = []
        for p in params:
            prop: dict[str, Any] = {"type": "string", "description": f"Parameter '{p}' for macro '{macro_name}'."}
            if p in defaults:
                prop["default"] = str(defaults[p])
            else:
                required.append(p)
            properties[p] = prop
        if destructive:
            properties["confirm"] = {
                "type": "boolean",
                "default": False,
                "description": "Explicit confirmation required for destructive action.",
            }

        input_schema: dict[str, Any] = {"type": "object", "properties": properties}
        if required:
            input_schema["required"] = required

        tools.append(
            {
                "name": tool_name,
                "title": f"{profile.get('display_name') or profile.get('process', slug)}: {macro_name}",
                "description": str(macro_def.get("description") or f"Execute macro '{macro_name}' on {profile.get('process', slug)}."),
                "annotations": {
                    "readOnlyHint": False,
                    "destructiveHint": destructive,
                    "idempotentHint": False,
                    "openWorldHint": False,
                },
                "inputSchema": input_schema,
            }
        )

    for hk_name, hk_val in sorted((profile.get("hotkeys") or {}).items()):
        h_slug = slugify_action_name(str(hk_name)) or "hotkey"
        tool_name = f"{slug}_{h_slug}"
        if tool_name in seen_names:
            continue
        seen_names.add(tool_name)
        combo = hk_val if isinstance(hk_val, str) else str((hk_val or {}).get("combo", ""))
        desc = str(hk_val.get("description", "")) if isinstance(hk_val, dict) else ""
        destructive = bool(hk_val.get("destructive")) if isinstance(hk_val, dict) else False
        tools.append(
            {
                "name": tool_name,
                "title": f"{profile.get('display_name') or profile.get('process', slug)}: {hk_name}",
                "description": desc or f"Send hotkey '{combo}' for '{hk_name}'.",
                "annotations": {
                    "readOnlyHint": False,
                    "destructiveHint": destructive,
                    "idempotentHint": False,
                    "openWorldHint": False,
                },
                "inputSchema": {"type": "object", "properties": {}},
            }
        )

    return tools


def export_profile_to_openapi(profile: dict[str, Any]) -> dict[str, Any]:
    """Convert an app profile into an OpenAPI 3.1.0 specification dictionary."""
    proc = str(profile.get("process") or "app")
    display = str(profile.get("display_name") or proc)
    ver = str(profile.get("version") or "0.0.0")
    slug = _app_slug(profile)

    paths: dict[str, Any] = {}
    for macro_name, macro_def in sorted((profile.get("macros") or {}).items()):
        if not isinstance(macro_def, dict):
            continue
        m_slug = slugify_action_name(str(macro_name)) or "macro"
        params = [str(p) for p in (macro_def.get("params") or [])]
        defaults = macro_def.get("param_defaults") or {}
        destructive = bool(macro_def.get("destructive") or macro_def.get("require_confirm"))
        props: dict[str, Any] = {}
        req: list[str] = []
        for p in params:
            p_schema: dict[str, Any] = {"type": "string"}
            if p in defaults:
                p_schema["default"] = str(defaults[p])
            else:
                req.append(p)
            props[p] = p_schema
        if destructive:
            props["confirm"] = {"type": "boolean", "default": False}
        body_schema: dict[str, Any] = {"type": "object", "properties": props}
        if req:
            body_schema["required"] = req

        paths[f"/macros/{m_slug}"] = {
            "post": {
                "operationId": f"{slug}_{m_slug}",
                "summary": str(macro_def.get("description") or f"Run macro {macro_name}"),
                "tags": ["macros"],
                "requestBody": {
                    "required": bool(req),
                    "content": {"application/json": {"schema": body_schema}},
                },
                "responses": {
                    "200": {
                        "description": "Macro execution result",
                        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/MacroResult"}}},
                    },
                    "400": {"description": "Invalid parameters or safety refusal"},
                },
            }
        }

    for hk_name, hk_val in sorted((profile.get("hotkeys") or {}).items()):
        h_slug = slugify_action_name(str(hk_name)) or "hotkey"
        combo = hk_val if isinstance(hk_val, str) else str((hk_val or {}).get("combo", ""))
        desc = str(hk_val.get("description", "")) if isinstance(hk_val, dict) else f"Send hotkey {combo}"
        paths[f"/hotkeys/{h_slug}"] = {
            "post": {
                "operationId": f"{slug}_hotkey_{h_slug}",
                "summary": desc or f"Send hotkey {combo}",
                "tags": ["hotkeys"],
                "responses": {
                    "200": {
                        "description": "Hotkey dispatch result",
                        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/MacroResult"}}},
                    }
                },
            }
        }

    return {
        "openapi": "3.1.0",
        "info": {
            "title": f"{display} GUI Capability API",
            "version": ver,
            "description": f"Generated from OpenGUIProfile for process '{proc}' ({ver}).",
        },
        "paths": paths,
        "components": {
            "schemas": {
                "MacroResult": {
                    "type": "object",
                    "properties": {
                        "ok": {"type": "boolean"},
                        "error_code": {"type": "string"},
                        "completed_steps": {"type": "integer"},
                    },
                    "required": ["ok"],
                }
            }
        },
    }


def generate_replay_html(
    audit_entries: list[dict[str, Any]],
    title: str = "GUI Replay Report",
) -> str:
    """Generate a self-contained, XSS-escaped HTML5 timeline report from JSONL audit entries."""
    entries = [e for e in (audit_entries or []) if isinstance(e, dict)]
    total_steps = len(entries)
    total_errors = sum(1 for e in entries if bool(e.get("is_error")))
    total_ms = sum(float(e.get("exec_ms") or 0.0) for e in entries)
    total_tokens = sum(int(e.get("estimated_tokens") or 0) for e in entries)
    total_shot_bytes = sum(int(e.get("shot_bytes") or 0) for e in entries)

    rows_html: list[str] = []
    for idx, entry in enumerate(entries, start=1):
        is_err = bool(entry.get("is_error"))
        row_cls = " class=\"error\"" if is_err else ""
        status_label = "ERROR" if is_err else "OK"
        ts = html.escape(str(entry.get("ts", "")))
        tool = html.escape(str(entry.get("tool", "")))
        agent = html.escape(str(entry.get("agent_id", "")))
        summary = html.escape(str(entry.get("summary", "")))
        exec_ms = float(entry.get("exec_ms") or 0.0)
        tokens = int(entry.get("estimated_tokens") or 0)
        shot_b = int(entry.get("shot_bytes") or 0)
        rows_html.append(
            f"<tr{row_cls}>"
            f"<td>{idx}</td>"
            f"<td>{ts}</td>"
            f"<td><code>{tool}</code></td>"
            f"<td>{agent}</td>"
            f"<td><span class=\"badge {'bad' if is_err else 'ok'}\">{status_label}</span></td>"
            f"<td class=\"num\">{exec_ms:.1f}</td>"
            f"<td class=\"num\">{tokens}</td>"
            f"<td class=\"num\">{shot_b}</td>"
            f"<td>{summary}</td>"
            f"</tr>"
        )

    esc_title = html.escape(str(title or "GUI Replay Report"))
    table_body = "\n".join(rows_html) if rows_html else '<tr><td colspan="9" class="empty">No audit entries recorded.</td></tr>'

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc_title}</title>
<style>
  body {{ font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; margin: 24px; background: #0f172a; color: #e2e8f0; }}
  h1 {{ font-size: 1.5rem; margin: 0 0 16px; }}
  .cards {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 12px; margin-bottom: 20px; }}
  .card {{ background: #1e293b; border: 1px solid #334155; border-radius: 8px; padding: 12px 14px; }}
  .card .label {{ font-size: 0.75rem; color: #94a3b8; text-transform: uppercase; letter-spacing: 0.04em; }}
  .card .val {{ font-size: 1.35rem; font-weight: 600; margin-top: 4px; }}
  .card.err .val {{ color: #f87171; }}
  table {{ width: 100%; border-collapse: collapse; background: #1e293b; border-radius: 8px; overflow: hidden; font-size: 0.875rem; }}
  th, td {{ padding: 8px 10px; border-bottom: 1px solid #334155; text-align: left; vertical-align: top; }}
  th {{ background: #0b1220; color: #94a3b8; font-weight: 600; }}
  tr.error {{ background: rgba(239, 68, 68, 0.14); }}
  td.num {{ text-align: right; font-variant-numeric: tabular-nums; }}
  td.empty {{ text-align: center; color: #94a3b8; padding: 24px; }}
  code {{ color: #7dd3fc; }}
  .badge {{ display: inline-block; padding: 2px 6px; border-radius: 4px; font-size: 0.72rem; font-weight: 600; }}
  .badge.ok {{ background: rgba(34, 197, 94, 0.2); color: #86efac; }}
  .badge.bad {{ background: rgba(239, 68, 68, 0.25); color: #fca5a5; }}
</style>
</head>
<body>
<h1>{esc_title}</h1>
<div class="cards">
  <div class="card"><div class="label">Steps</div><div class="val">{total_steps}</div></div>
  <div class="card{' err' if total_errors else ''}"><div class="label">Errors</div><div class="val">{total_errors}</div></div>
  <div class="card"><div class="label">Total Time (ms)</div><div class="val">{total_ms:.1f}</div></div>
  <div class="card"><div class="label">Est. Tokens</div><div class="val">{total_tokens}</div></div>
  <div class="card"><div class="label">Shot Bytes</div><div class="val">{total_shot_bytes}</div></div>
</div>
<table>
  <thead>
    <tr><th>#</th><th>Timestamp</th><th>Tool</th><th>Agent</th><th>Status</th><th>ms</th><th>Tokens</th><th>Shot B</th><th>Summary</th></tr>
  </thead>
  <tbody>
    {table_body}
  </tbody>
</table>
</body>
</html>
"""


def _get_macro(profile: dict[str, Any], macro_name: str) -> dict[str, Any]:
    macros = profile.get("macros") or {}
    if macro_name not in macros or not isinstance(macros[macro_name], dict):
        raise KeyError(f"Macro '{macro_name}' not found in profile.")
    return macros[macro_name]


def export_macro_to_python(profile: dict[str, Any], macro_name: str) -> str:
    """Export a cached profile macro as a standalone LLM-free Python script."""
    macro = _get_macro(profile, macro_name)
    process = str(profile.get("process") or "")
    version = str(profile.get("version") or "")
    params = [str(p) for p in (macro.get("params") or [])]
    defaults = {str(k): str(v) for k, v in (macro.get("param_defaults") or {}).items()}
    steps_json = json.dumps(macro.get("steps") or [], ensure_ascii=False, indent=2)

    arg_lines: list[str] = []
    param_map_lines: list[str] = []
    for p in params:
        flag = f"--{p.replace('_', '-')}"
        if p in defaults:
            arg_lines.append(f"    parser.add_argument({flag!r}, default={defaults[p]!r})")
        else:
            arg_lines.append(f"    parser.add_argument({flag!r}, required=True)")
        param_map_lines.append(f"        {p!r}: args.{p},")

    args_block = "\n".join(arg_lines) if arg_lines else "    # No template parameters required."
    pmap_block = "\n".join(param_map_lines) if param_map_lines else "        # none"

    return (
        '"""Standalone replay script generated by win-gui-discover (no LLM required)."""\n\n'
        "from __future__ import annotations\n\n"
        "import argparse\n"
        "import json\n"
        "import sys\n\n"
        f"PROCESS = {process!r}\n"
        f"VERSION = {version!r}\n"
        f"MACRO_NAME = {macro_name!r}\n"
        f"STEPS_JSON = {steps_json!r}\n\n\n"
        "def substitute(obj, values):\n"
        "    if isinstance(obj, str):\n"
        "        out = obj\n"
        "        for k, v in values.items():\n"
        '            out = out.replace("{{" + k + "}}", str(v)).replace("{" + k + "}", str(v))\n'
        "        return out\n"
        "    if isinstance(obj, list):\n"
        "        return [substitute(x, values) for x in obj]\n"
        "    if isinstance(obj, dict):\n"
        "        return {k: substitute(v, values) for k, v in obj.items()}\n"
        "    return obj\n\n\n"
        "def main(argv=None) -> int:\n"
        f"    parser = argparse.ArgumentParser(description={f'Replay {process} macro {macro_name}'!r})\n"
        '    parser.add_argument("--dry-run", action="store_true", help="Print compiled steps JSON without executing.")\n'
        f"{args_block}\n"
        "    args = parser.parse_args(argv)\n"
        "    values = {\n"
        f"{pmap_block}\n"
        "    }\n"
        "    steps = substitute(json.loads(STEPS_JSON), values)\n"
        '    payload = {"process": PROCESS, "version": VERSION, "macro": MACRO_NAME, "steps": steps}\n'
        "    if args.dry_run:\n"
        "        print(json.dumps(payload, ensure_ascii=False, indent=2))\n"
        "        return 0\n"
        "    print(json.dumps(payload, ensure_ascii=False, indent=2))\n"
        "    return 0\n\n\n"
        'if __name__ == "__main__":\n'
        "    raise SystemExit(main())\n"
    )


def export_macro_to_powershell(profile: dict[str, Any], macro_name: str) -> str:
    """Export a cached profile macro as a standalone LLM-free PowerShell script."""
    macro = _get_macro(profile, macro_name)
    process = str(profile.get("process") or "")
    version = str(profile.get("version") or "")
    params = [str(p) for p in (macro.get("params") or [])]
    defaults = {str(k): str(v) for k, v in (macro.get("param_defaults") or {}).items()}
    steps_json = json.dumps(macro.get("steps") or [], ensure_ascii=False)

    param_decls: list[str] = ["    [switch]$DryRun"]
    replace_lines: list[str] = []
    for p in params:
        ps_var = _ps_param_name(p)
        if p in defaults:
            param_decls.append(f"    [string]${ps_var} = {_ps_single_quote(defaults[p])}")
        else:
            param_decls.append(f"    [Parameter(Mandatory=$true)][string]${ps_var}")
        tok_double = _ps_single_quote("{{" + p + "}}")
        tok_single = _ps_single_quote("{" + p + "}")
        replace_lines.append(f"$stepsJson = $stepsJson.Replace({tok_double}, ${ps_var}).Replace({tok_single}, ${ps_var})")

    param_block = ",\n".join(param_decls)
    replace_block = "\n".join(replace_lines) if replace_lines else "# No template parameters."

    return (
        f"# Standalone replay script generated by win-gui-discover for {process} ({version}) / {macro_name}\n"
        "param(\n"
        f"{param_block}\n"
        ")\n\n"
        "$ErrorActionPreference = 'Stop'\n"
        f"$ProcessName = {_ps_single_quote(process)}\n"
        f"$AppVersion = {_ps_single_quote(version)}\n"
        f"$MacroName = {_ps_single_quote(macro_name)}\n"
        f"$stepsJson = {_ps_single_quote(steps_json)}\n"
        f"{replace_block}\n\n"
        "$payload = [ordered]@{\n"
        "    process = $ProcessName\n"
        "    version = $AppVersion\n"
        "    macro   = $MacroName\n"
        "    steps   = ($stepsJson | ConvertFrom-Json)\n"
        "}\n"
        "$payloadJson = $payload | ConvertTo-Json -Depth 12\n"
        "if ($DryRun) {\n"
        "    Write-Output $payloadJson\n"
        "    exit 0\n"
        "}\n"
        "Write-Output $payloadJson\n"
    )


def export_profile_to_skill_md(profile: dict[str, Any], max_tokens: int = 500) -> str:
    """Export a compact Markdown SKILL.md cheat sheet bounded by max_tokens (char/4 estimate)."""
    proc = str(profile.get("process") or "app")
    display = str(profile.get("display_name") or proc)
    ver = str(profile.get("version") or "unknown")
    app_meta = profile.get("app") if isinstance(profile.get("app"), dict) else {}
    engine = str(app_meta.get("engine") or profile.get("framework") or "unknown")
    slug = _app_slug(profile)
    max_chars = max(80, int(max_tokens) * 4)

    lines: list[str] = [
        "---",
        f"name: {slug}",
        f"description: GUI skill cheat sheet for {display} {ver} ({engine}).",
        "---",
        f"# {display} ({ver})",
        f"- Process: `{proc}` | Engine: `{engine}`",
    ]

    hotkeys = profile.get("hotkeys") or {}
    if hotkeys:
        lines.append("\n## Hotkeys")
        for hk_name, hk_val in sorted(hotkeys.items()):
            combo = hk_val if isinstance(hk_val, str) else str((hk_val or {}).get("combo", ""))
            if combo:
                lines.append(f"- `{hk_name}`: `{combo}`")

    menus = profile.get("menus") or []
    if menus:
        lines.append("\n## Menus")
        for menu in menus[:10]:
            m_label = str(menu.get("clean_name") or menu.get("name") or "")
            items = menu.get("items") or []
            if items:
                item_strs = []
                for it in items[:6]:
                    lbl = str(it.get("clean_name") or it.get("name") or "")
                    sc = str(it.get("shortcut") or it.get("accelerator_key") or "")
                    item_strs.append(f"{lbl} ({sc})" if sc else lbl)
                lines.append(f"- **{m_label}**: " + ", ".join(item_strs))
            elif m_label:
                lines.append(f"- **{m_label}**")

    macros = profile.get("macros") or {}
    if macros:
        lines.append("\n## Macros")
        for m_name, m_def in sorted(macros.items()):
            if not isinstance(m_def, dict):
                continue
            params = ", ".join(str(p) for p in (m_def.get("params") or []))
            desc = str(m_def.get("description") or "").strip()
            sig = f"`{m_name}({params})`"
            lines.append(f"- {sig}: {desc}" if desc else f"- {sig}")

    dialogs = profile.get("dialogs") or {}
    if dialogs:
        lines.append("\n## Dialogs")
        for d_name, d_def in sorted(dialogs.items()):
            fields = [str(f.get("name", "")) for f in (d_def.get("fields") or []) if isinstance(f, dict) and f.get("name")]
            lines.append(f"- **{d_name}**: " + ", ".join(fields[:6]))

    lessons = profile.get("lessons") or []
    if lessons:
        lines.append("\n## Lessons")
        for les in lessons[:8]:
            if isinstance(les, dict):
                sym = str(les.get("symptom") or les.get("pattern") or "")
                fix = str(les.get("fix") or "")
                if sym or fix:
                    lines.append(f"- {sym} -> {fix}")

    # Enforce strict token budget (estimated tokens = ceil(len(text) / 4)).
    text = "\n".join(lines).strip() + "\n"
    if math.ceil(len(text) / 4) <= max_tokens:
        return text

    kept: list[str] = []
    cur_len = 0
    for line in lines:
        add_len = len(line) + 1
        if kept and cur_len + add_len > max_chars:
            break
        kept.append(line)
        cur_len += add_len
    trimmed = "\n".join(kept).rstrip()
    if len(trimmed) + 1 > max_chars:
        trimmed = trimmed[: max(0, max_chars - 4)].rstrip() + "..."
    return trimmed + "\n"
