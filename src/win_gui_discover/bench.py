"""Lightweight benchmark runner, percentile stats, and artifact SHA-256 verification (Idea #83)."""

from __future__ import annotations

import hashlib
import math
import time
from pathlib import Path
from typing import Any, Callable, Sequence

from .telemetry import estimate_tokens


def verify_artifact_sha256(
    path: str | Path,
    expected_sha256: str | None = None,
) -> dict[str, Any]:
    """Check artifact existence, size, and SHA-256 digest."""
    p = Path(path)
    if not p.is_file():
        return {
            "path": str(p),
            "exists": False,
            "size_bytes": 0,
            "sha256": "",
            "matches": False if expected_sha256 is not None else None,
        }
    digest = hashlib.sha256()
    size_bytes = 0
    with p.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            digest.update(chunk)
            size_bytes += len(chunk)
    actual = digest.hexdigest().lower()
    matches: bool | None = None
    if expected_sha256 is not None:
        matches = actual == expected_sha256.strip().lower()
    return {
        "path": str(p),
        "exists": True,
        "size_bytes": size_bytes,
        "sha256": actual,
        "matches": matches,
    }


def compute_percentile(values: Sequence[float | int], p: float) -> float:
    """Compute percentile p in [0, 100] using linear interpolation (returns 0.0 when empty)."""
    cleaned = sorted(float(v) for v in values if not math.isnan(float(v)))
    if not cleaned:
        return 0.0
    if len(cleaned) == 1:
        return cleaned[0]
    pct = max(0.0, min(100.0, float(p)))
    pos = (pct / 100.0) * (len(cleaned) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return cleaned[lo]
    frac = pos - lo
    return cleaned[lo] + (cleaned[hi] - cleaned[lo]) * frac


class BenchmarkRunner:
    """Runs named GUI/macro benchmark variants and renders JSON + Markdown A/B summaries."""

    def __init__(self, *, clock: Callable[[], float] = time.perf_counter) -> None:
        self._clock = clock
        self._results: dict[str, dict[str, Any]] = {}

    def run_variant(
        self,
        name: str,
        fn: Callable[[int], Any],
        *,
        runs: int = 3,
        warmup: int = 0,
        artifact_path: str | Path | None = None,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Execute a named variant over `runs` iterations (after `warmup` unrecorded runs)."""
        if runs < 1:
            raise ValueError("runs must be >= 1")
        for w in range(max(0, int(warmup))):
            fn(w)

        samples: list[dict[str, Any]] = []
        exec_times: list[float] = []
        total_calls = 0
        total_shots = 0
        total_tokens = 0
        errors = 0
        last_artifact: dict[str, Any] | None = None

        for i in range(int(runs)):
            t0 = self._clock()
            err_msg = ""
            ok = True
            payload: Any = None
            try:
                payload = fn(i)
            except Exception as exc:
                ok = False
                err_msg = str(exc)
            measured_ms = max(0.0, (self._clock() - t0) * 1000.0)

            if isinstance(payload, dict):
                exec_ms = float(payload.get("exec_ms", measured_ms))
                mcp_calls = int(payload.get("mcp_calls", 0) or 0)
                shots = int(payload.get("shots", 0) or 0)
                est_tokens = int(
                    payload["estimated_tokens"]
                    if payload.get("estimated_tokens") is not None
                    else estimate_tokens(payload)
                )
                if "ok" in payload and not bool(payload["ok"]):
                    ok = False
                    err_msg = err_msg or str(payload.get("error", payload.get("error_code", "error")))
                art_p = payload.get("artifact_path", artifact_path)
                exp_sha = payload.get("expected_sha256", expected_sha256)
            else:
                exec_ms = measured_ms
                mcp_calls = 0
                shots = 0
                est_tokens = estimate_tokens(payload) if payload is not None else 0
                art_p = artifact_path
                exp_sha = expected_sha256

            if art_p is not None:
                last_artifact = verify_artifact_sha256(art_p, exp_sha)
                if exp_sha is not None and not last_artifact["matches"]:
                    ok = False
                    err_msg = err_msg or "artifact_sha256_mismatch"

            if not ok:
                errors += 1
            exec_times.append(exec_ms)
            total_calls += mcp_calls
            total_shots += shots
            total_tokens += est_tokens
            samples.append(
                {
                    "run": i,
                    "ok": ok,
                    "exec_ms": round(exec_ms, 2),
                    "mcp_calls": mcp_calls,
                    "shots": shots,
                    "estimated_tokens": est_tokens,
                    **({"error": err_msg} if err_msg else {}),
                }
            )

        n = float(runs)
        record: dict[str, Any] = {
            "name": name,
            "runs": int(runs),
            "p50_ms": round(compute_percentile(exec_times, 50), 2),
            "p95_ms": round(compute_percentile(exec_times, 95), 2),
            "mean_ms": round(sum(exec_times) / n, 2),
            "total_ms": round(sum(exec_times), 2),
            "avg_mcp_calls": round(total_calls / n, 2),
            "avg_shots": round(total_shots / n, 2),
            "avg_estimated_tokens": round(total_tokens / n, 2),
            "errors": errors,
            "success_rate": round((runs - errors) / n, 4),
            "artifact": last_artifact,
            "samples": samples,
        }
        self._results[name] = record
        return record

    def compare(
        self,
        variants: dict[str, Callable[[int], Any]],
        *,
        runs: int = 3,
        warmup: int = 0,
        baseline_name: str = "baseline",
    ) -> dict[str, Any]:
        """Run a mapping of named variants and return the combined summary."""
        for name, fn in variants.items():
            self.run_variant(name, fn, runs=runs, warmup=warmup)
        return self.summary(baseline_name=baseline_name)

    def summary(self, *, baseline_name: str = "baseline") -> dict[str, Any]:
        """Return JSON-serializable summary with optional speedup/token deltas vs baseline."""
        base = self._results.get(baseline_name)
        comparisons: dict[str, dict[str, Any]] = {}
        if base is not None:
            base_p50 = float(base["p50_ms"])
            base_tok = float(base["avg_estimated_tokens"])
            for name, rec in self._results.items():
                if name == baseline_name:
                    continue
                cur_p50 = float(rec["p50_ms"])
                cur_tok = float(rec["avg_estimated_tokens"])
                comparisons[name] = {
                    "speedup_p50": round(base_p50 / cur_p50, 2) if cur_p50 > 0 else None,
                    "token_ratio": round(cur_tok / base_tok, 2) if base_tok > 0 else None,
                    "call_delta": round(float(rec["avg_mcp_calls"]) - float(base["avg_mcp_calls"]), 2),
                }
        return {
            "ok": all(r["errors"] == 0 for r in self._results.values()),
            "baseline": baseline_name if base is not None else None,
            "variants": dict(self._results),
            "comparisons": comparisons,
        }

    def format_markdown(self, *, baseline_name: str = "baseline") -> str:
        """Render a compact Markdown A/B comparison table."""
        if not self._results:
            return "(no benchmark results)"
        base = self._results.get(baseline_name)
        base_p50 = float(base["p50_ms"]) if base else 0.0
        lines = [
            "| Variant | Runs | p50 (ms) | p95 (ms) | Avg Calls | Avg Shots | Avg Tokens | Errors | Speedup | SHA-256 |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---|",
        ]
        for name, rec in self._results.items():
            cur_p50 = float(rec["p50_ms"])
            if name == baseline_name:
                speedup = "1.00x"
            elif base and cur_p50 > 0:
                speedup = f"{base_p50 / cur_p50:.2f}x"
            else:
                speedup = "-"
            art = rec.get("artifact")
            if isinstance(art, dict) and art.get("sha256"):
                sha = art["sha256"][:12] + (" (ok)" if art.get("matches") is not False else " (MISMATCH)")
            else:
                sha = "-"
            lines.append(
                f"| {name} | {rec['runs']} | {cur_p50:.2f} | {rec['p95_ms']:.2f} | "
                f"{rec['avg_mcp_calls']:.2f} | {rec['avg_shots']:.2f} | {rec['avg_estimated_tokens']:.1f} | "
                f"{rec['errors']} | {speedup} | {sha} |"
            )
        return "\n".join(lines)
