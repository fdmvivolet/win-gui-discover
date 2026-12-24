"""End-to-end JSONL telemetry, token estimation, and audit timeline helpers.

Implements lightweight, zero-dependency observability (DISCOVER_IDEAS §3.9, Ideas #57 & #69).
"""

from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path
from typing import Any, Iterable

from .models import utc_now_iso

DEFAULT_METRICS_LOG_ENV = "WIN_GUI_METRICS_LOG"

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_BASE64_TOKEN_DIVISOR = 750
_MIN_IMAGE_TOKENS = 85
_MAX_SUMMARY_CHARS = 180


def resolve_metrics_log_path(explicit: str | Path | None = None) -> Path | None:
    """Resolve metrics log path from explicit argument or WIN_GUI_METRICS_LOG env var."""
    if explicit is not None:
        raw = str(explicit).strip()
        return Path(raw) if raw else None
    env_val = os.environ.get(DEFAULT_METRICS_LOG_ENV, "").strip()
    return Path(env_val) if env_val else None


def _approx_b64_bytes(data_b64: str) -> int:
    cleaned = data_b64.strip()
    if not cleaned:
        return 0
    # Strip trailing padding and ignore whitespace if any.
    pad = 2 if cleaned.endswith("==") else (1 if cleaned.endswith("=") else 0)
    compact_len = len(cleaned) - cleaned.count("\n") - cleaned.count("\r")
    return max(0, (compact_len * 3) // 4 - pad)


def _as_nonneg_int(val: Any) -> int:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return 0
    return max(0, int(val))


def extract_shot_bytes(payload: Any) -> int:
    """Recursively extract screenshot byte count from an MCP/backend payload without double-counting."""
    if isinstance(payload, dict):
        total = 0
        has_top_shot_bytes = False
        if "shot_bytes" in payload:
            sb = _as_nonneg_int(payload.get("shot_bytes"))
            if sb > 0:
                total += sb
                has_top_shot_bytes = True

        img = payload.get("image")
        counted_image = False
        if isinstance(img, dict):
            counted_image = True
            if not has_top_shot_bytes:
                img_bytes = _as_nonneg_int(img.get("bytes"))
                if img_bytes > 0:
                    total += img_bytes
                elif isinstance(img.get("data_b64"), str):
                    total += _approx_b64_bytes(img["data_b64"])

        if not has_top_shot_bytes and not counted_image and isinstance(payload.get("data_b64"), str):
            total += _approx_b64_bytes(payload["data_b64"])

        for k, v in payload.items():
            if k in ("shot_bytes", "data_b64"):
                continue
            if k == "image" and isinstance(v, dict):
                continue
            total += extract_shot_bytes(v)
        return total

    if isinstance(payload, (list, tuple)):
        return sum(extract_shot_bytes(item) for item in payload)

    return 0


def _strip_binary_blobs(payload: Any) -> Any:
    """Replace base64 image blobs with empty strings so text token estimation avoids double-counting."""
    if isinstance(payload, dict):
        out: dict[str, Any] = {}
        for k, v in payload.items():
            if k == "estimated_tokens":
                continue
            if k == "data_b64" and isinstance(v, str):
                out[k] = ""
            else:
                out[k] = _strip_binary_blobs(v)
        return out
    if isinstance(payload, (list, tuple)):
        return [_strip_binary_blobs(item) for item in payload]
    return payload


def estimate_tokens(payload: Any) -> int:
    """Estimate token count using fast char/4 text heuristic plus screenshot byte heuristic."""
    if payload is None:
        return 0
    if isinstance(payload, str):
        text_chars = len(payload)
        return (text_chars + 3) // 4 if text_chars > 0 else 0

    shot_bytes = extract_shot_bytes(payload)
    stripped = _strip_binary_blobs(payload)
    try:
        serialized = json.dumps(stripped, ensure_ascii=False, separators=(",", ":"), default=str)
    except TypeError:
        serialized = str(stripped)
    text_chars = len(serialized)
    text_tokens = (text_chars + 3) // 4 if text_chars > 0 else 0
    image_tokens = (
        max(_MIN_IMAGE_TOKENS, (shot_bytes + _BASE64_TOKEN_DIVISOR - 1) // _BASE64_TOKEN_DIVISOR)
        if shot_bytes > 0
        else 0
    )
    return int(text_tokens + image_tokens)


def summarize_payload(tool: str, payload: dict[str, Any] | None) -> str:
    """Build a short single-line audit summary without leaking raw base64 blobs."""
    if not isinstance(payload, dict):
        return ""
    ok = bool(payload.get("ok", True))
    parts: list[str] = []
    if not ok:
        code = str(payload.get("error_code", "error"))
        err = _CONTROL_RE.sub(" ", str(payload.get("error", ""))).strip()
        parts.append(f"{code}: {err}" if err else code)
    else:
        for key in ("process", "macro", "method", "saved_path", "path", "profile"):
            val = payload.get(key)
            if val:
                parts.append(f"{key}={val}")
        if "pid" in payload and payload.get("pid") is not None:
            parts.append(f"pid={payload['pid']}")
        if "dry_run" in payload:
            parts.append(f"dry_run={bool(payload['dry_run'])}")
        if "profiles" in payload and isinstance(payload["profiles"], list):
            parts.append(f"profiles={len(payload['profiles'])}")
        if "found" in payload:
            parts.append(f"found={bool(payload['found'])}")
        if "step_count" in payload:
            parts.append(f"steps={payload['step_count']}")
        if not parts:
            parts.append("ok")
    text = _CONTROL_RE.sub(" ", ", ".join(parts)).strip()
    if len(text) > _MAX_SUMMARY_CHARS:
        return text[: _MAX_SUMMARY_CHARS - 3] + "..."
    return text


class TelemetryLogger:
    """Thread-safe JSONL writer for MCP/CLI tool telemetry and audit entries."""

    def __init__(self, log_path: str | Path | None = None) -> None:
        self.path: Path | None = Path(log_path) if log_path is not None and str(log_path).strip() else None
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return self.path is not None

    def record(
        self,
        *,
        tool: str,
        exec_ms: float,
        shot_bytes: int = 0,
        estimated_tokens: int = 0,
        is_error: bool = False,
        agent_id: str = "default",
        summary: str = "",
        ts: str | None = None,
    ) -> dict[str, Any]:
        """Append one structured JSONL telemetry line (if configured) and return the record."""
        entry: dict[str, Any] = {
            "ts": ts or utc_now_iso(),
            "tool": str(tool),
            "exec_ms": round(max(0.0, float(exec_ms)), 2),
            "shot_bytes": max(0, int(shot_bytes)),
            "estimated_tokens": max(0, int(estimated_tokens)),
            "is_error": bool(is_error),
            "agent_id": str(agent_id or "default"),
            "summary": _CONTROL_RE.sub(" ", str(summary or "")).strip()[:_MAX_SUMMARY_CHARS],
        }
        if self.path is not None:
            line = json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as fh:
                    fh.write(line)
        return entry

    def record_payload(
        self,
        *,
        tool: str,
        payload: dict[str, Any],
        exec_ms: float,
        is_error: bool | None = None,
        agent_id: str = "default",
        summary: str | None = None,
    ) -> dict[str, Any]:
        """Convenience wrapper deriving shot_bytes, estimated_tokens, and summary from payload."""
        err = (not bool(payload.get("ok", True))) if is_error is None else bool(is_error)
        shot_bytes = extract_shot_bytes(payload)
        est_tokens = estimate_tokens(payload)
        summ = summarize_payload(tool, payload) if summary is None else summary
        return self.record(
            tool=tool,
            exec_ms=exec_ms,
            shot_bytes=shot_bytes,
            estimated_tokens=est_tokens,
            is_error=err,
            agent_id=agent_id,
            summary=summ,
        )


def load_audit_entries(path: str | Path) -> list[dict[str, Any]]:
    """Load JSONL telemetry records from disk, skipping empty or malformed lines."""
    p = Path(path)
    if not p.is_file():
        return []
    entries: list[dict[str, Any]] = []
    with p.open("r", encoding="utf-8") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                entries.append(obj)
    return entries


def format_audit_timeline(source: str | Path | Iterable[dict[str, Any]]) -> str:
    """Format telemetry entries (or a JSONL file path) into a human-readable timeline."""
    if isinstance(source, (str, Path)):
        entries = load_audit_entries(source)
    else:
        entries = list(source)

    if not entries:
        return "(no telemetry entries)"

    lines: list[str] = []
    total_ms = 0.0
    total_tokens = 0
    total_bytes = 0
    errors = 0

    for item in entries:
        ts = str(item.get("ts", "-"))
        tool = str(item.get("tool", "unknown"))
        agent = str(item.get("agent_id", "default"))
        exec_ms = float(item.get("exec_ms", 0.0) or 0.0)
        shot_bytes = int(item.get("shot_bytes", 0) or 0)
        est_tokens = int(item.get("estimated_tokens", 0) or 0)
        is_err = bool(item.get("is_error", False))
        summary = str(item.get("summary", "")).strip()

        total_ms += exec_ms
        total_tokens += est_tokens
        total_bytes += shot_bytes
        if is_err:
            errors += 1

        status = "ERR" if is_err else "OK "
        shot_part = f" | {shot_bytes} B" if shot_bytes > 0 else ""
        summary_part = f" | {summary}" if summary else ""
        lines.append(
            f"[{ts}] {status} {tool} (agent={agent}) {exec_ms:.1f} ms | ~{est_tokens} tok{shot_part}{summary_part}"
        )

    lines.append(
        f"--- Total: {len(entries)} calls, {errors} errors, {total_ms:.1f} ms, ~{total_tokens} tok, {total_bytes} B"
    )
    return "\n".join(lines)
