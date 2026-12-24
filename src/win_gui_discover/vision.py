"""Hybrid vision, local Windows OCR, Set-of-Mark overlays, frame checks, and secret redaction.

Uses Python stdlib only by default; optional Pillow (`PIL`) unlocks native raster crop/SoM/compression
with deterministic pure-Python fallbacks when Pillow is absent.
"""

from __future__ import annotations

import collections
import io
import json
import math
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Sequence

try:
    from PIL import Image, ImageDraw  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - fallback path exercised explicitly
    Image = None  # type: ignore[assignment]
    ImageDraw = None  # type: ignore[assignment]

CLICKABLE_ROLES: frozenset[str] = frozenset(
    {
        "Button",
        "CheckBox",
        "ComboBox",
        "Edit",
        "Hyperlink",
        "ListItem",
        "MenuItem",
        "RadioButton",
        "Slider",
        "Spinner",
        "SplitButton",
        "TabItem",
        "ToggleButton",
        "TreeItem",
    }
)

_SCREENSHOT_EXTS: frozenset[str] = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp", ".svg"})

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("bearer", re.compile(r"(Bearer\s+)[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE)),
    ("openai", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_\-]{16,}\b")),
    ("github", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("github_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("aws_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("slack", re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}\b")),
    (
        "kv_secret",
        re.compile(
            r"(\b(?:password|passwd|pwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token|client[_-]?secret|token)\s*[:=]\s*['\"]?)([^\s'\",;}{]+)",
            re.IGNORECASE,
        ),
    ),
)

_PS_OCR_SCRIPT = r"""
param([string]$ImgPath, [string]$Lang)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Globalization.Language, Windows.Globalization, ContentType=WindowsRuntime]
function Await($Op, $Type) {
  $m = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
  $t = $m.MakeGenericMethod($Type).Invoke($null, @($Op))
  $t.Wait() | Out-Null
  return $t.Result
}
$file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($ImgPath)) ([Windows.Storage.StorageFile])
$stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
$langObj = New-Object Windows.Globalization.Language($Lang)
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($langObj)
if (-not $engine) { $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages() }
if (-not $engine) { throw 'No Windows OCR language pack available' }
$res = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
$lines = @()
foreach ($ln in $res.Lines) {
  $xs = @(); $ys = @(); $x2s = @(); $y2s = @()
  foreach ($w in $ln.Words) {
    $r = $w.BoundingRect
    $xs += [int][math]::Floor($r.X)
    $ys += [int][math]::Floor($r.Y)
    $x2s += [int][math]::Ceiling($r.X + $r.Width)
    $y2s += [int][math]::Ceiling($r.Y + $r.Height)
  }
  if ($xs.Count -gt 0) {
    $x = ($xs | Measure-Object -Minimum).Minimum
    $y = ($ys | Measure-Object -Minimum).Minimum
    $w = (($x2s | Measure-Object -Maximum).Maximum) - $x
    $h = (($y2s | Measure-Object -Maximum).Maximum) - $y
    $lines += @{ text = $ln.Text; rect = @($x, $y, $w, $h) }
  }
}
@{ ok = $true; lang = $Lang; lines = $lines } | ConvertTo-Json -Depth 5 -Compress
""".strip()


def _valid_rect(rect: Any) -> tuple[int, int, int, int] | None:
    if isinstance(rect, (list, tuple)) and len(rect) == 4 and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in rect):
        x, y, w, h = int(round(rect[0])), int(round(rect[1])), int(round(rect[2])), int(round(rect[3]))
        if w > 0 and h > 0:
            return (x, y, w, h)
    return None


def _pixel_to_rgb(px: Any) -> tuple[int, int, int]:
    if isinstance(px, (int, float)):
        v = max(0, min(255, int(round(px))))
        return (v, v, v)
    if isinstance(px, (list, tuple)):
        if len(px) == 1:
            v = max(0, min(255, int(round(px[0]))))
            return (v, v, v)
        if len(px) >= 3:
            return (
                max(0, min(255, int(round(px[0])))),
                max(0, min(255, int(round(px[1])))),
                max(0, min(255, int(round(px[2])))),
            )
    raise ValueError(f"Unsupported pixel value: {px!r}")


def _luminance(rgb: tuple[int, int, int]) -> float:
    return 0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2]


def _flatten_pixels(pixels: Sequence[Any]) -> list[tuple[int, int, int]]:
    flat: list[tuple[int, int, int]] = []
    for item in pixels:
        if isinstance(item, list) and item and isinstance(item[0], (list, tuple, int, float)):
            # 2D row of pixels (list of ints or RGB tuples/lists)
            if isinstance(item[0], (list, tuple)) or (len(item) != 3 and len(item) != 4):
                for sub in item:
                    flat.append(_pixel_to_rgb(sub))
            else:
                flat.append(_pixel_to_rgb(item))
        else:
            flat.append(_pixel_to_rgb(item))
    return flat


def ocr_image_windows(
    image_path: str | os.PathLike[str],
    *,
    lang: str = "en-US",
    runner: Callable[[list[str]], Any] | None = None,
    timeout_s: float = 20.0,
) -> dict[str, Any]:
    """Run local Windows.Media.Ocr via PowerShell (or an injectable test runner)."""
    path_str = str(image_path or "").strip()
    if not path_str:
        return {"ok": False, "error_code": "invalid_argument", "error": "image_path must be non-empty", "lines": []}
    if runner is None:
        if sys.platform != "win32":
            return {"ok": False, "error_code": "unsupported_platform", "error": "Windows OCR requires win32", "lines": []}
        if not os.path.isfile(path_str):
            return {"ok": False, "error_code": "file_not_found", "error": f"Image not found: {path_str}", "lines": []}

    cmd = [
        "powershell",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-Command",
        _PS_OCR_SCRIPT,
        "-ImgPath",
        path_str,
        "-Lang",
        lang,
    ]
    try:
        if runner is not None:
            proc_res = runner(cmd)
        else:
            proc_res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s, check=False)

        if isinstance(proc_res, dict):
            lines = proc_res.get("lines") or []
            return {"ok": bool(proc_res.get("ok", True)), "lang": lang, "lines": list(lines)}
        if isinstance(proc_res, str):
            stdout, stderr, rc = proc_res, "", 0
        else:
            rc = int(getattr(proc_res, "returncode", 0))
            stdout = str(getattr(proc_res, "stdout", "") or "")
            stderr = str(getattr(proc_res, "stderr", "") or "")

        if rc != 0:
            return {
                "ok": False,
                "error_code": "ocr_failed",
                "error": (stderr or stdout or f"exit code {rc}").strip()[:300],
                "lines": [],
            }
        parsed = json.loads(stdout.strip()) if stdout.strip() else {}
        raw_lines = parsed.get("lines") or []
        if isinstance(raw_lines, dict):
            raw_lines = [raw_lines]
        norm_lines: list[dict[str, Any]] = []
        for ln in raw_lines:
            if not isinstance(ln, dict):
                continue
            rect = _valid_rect(ln.get("rect"))
            norm_lines.append({"text": str(ln.get("text", "")), "rect": list(rect) if rect else [0, 0, 0, 0]})
        return {"ok": True, "lang": lang, "lines": norm_lines}
    except Exception as exc:
        return {"ok": False, "error_code": "ocr_error", "error": str(exc)[:300], "lines": []}


def crop_image_rect(
    image_bytes: bytes,
    rect: Sequence[int | float],
    *,
    fmt: str = "PNG",
) -> bytes:
    """Crop an image to [x, y, w, h]. Uses Pillow when available; supports P6 PPM purely in stdlib."""
    valid = _valid_rect(rect)
    if valid is None:
        raise ValueError(f"Invalid crop rect {rect!r}; expected [x, y, w, h] with w>0, h>0")
    x, y, w, h = valid

    if Image is not None:
        with Image.open(io.BytesIO(image_bytes)) as img:
            ix, iy = max(0, x), max(0, y)
            ix2, iy2 = min(img.width, x + w), min(img.height, y + h)
            if ix2 <= ix or iy2 <= iy:
                raise ValueError(f"Crop rect {rect!r} is outside image bounds ({img.width}x{img.height})")
            cropped = img.crop((ix, iy, ix2, iy2))
            buf = io.BytesIO()
            cropped.save(buf, format=fmt.upper())
            return buf.getvalue()

    # Pure-stdlib P6 binary PPM fallback.
    if image_bytes.startswith(b"P6"):
        tokens: list[bytes] = []
        pos = 0
        n = len(image_bytes)
        while len(tokens) < 4 and pos < n:
            while pos < n and image_bytes[pos] in b" \t\r\n":
                pos += 1
            if pos < n and image_bytes[pos] == ord("#"):
                while pos < n and image_bytes[pos] != ord("\n"):
                    pos += 1
                continue
            start = pos
            while pos < n and image_bytes[pos] not in b" \t\r\n":
                pos += 1
            if pos > start:
                tokens.append(image_bytes[start:pos])
        if len(tokens) == 4 and pos < n:
            img_w, img_h, maxval = int(tokens[1]), int(tokens[2]), int(tokens[3])
            if maxval == 255:
                pixel_start = pos + 1
                ix, iy = max(0, x), max(0, y)
                ix2, iy2 = min(img_w, x + w), min(img_h, y + h)
                if ix2 <= ix or iy2 <= iy:
                    raise ValueError(f"Crop rect {rect!r} is outside PPM bounds ({img_w}x{img_h})")
                out = bytearray(f"P6\n{ix2 - ix} {iy2 - iy}\n255\n".encode("ascii"))
                stride = img_w * 3
                for row in range(iy, iy2):
                    row_off = pixel_start + row * stride
                    out.extend(image_bytes[row_off + ix * 3 : row_off + ix2 * 3])
                return bytes(out)

    raise RuntimeError("Pillow is required to crop non-PPM raster image bytes")


def compute_diff_bbox(
    before_rgb: Sequence[Sequence[Any]],
    after_rgb: Sequence[Sequence[Any]],
    *,
    tolerance: int = 0,
) -> list[int] | None:
    """Compute bounding box [x, y, w, h] of changed pixels between two 2D RGB/grayscale grids."""
    if not before_rgb or not after_rgb:
        return None
    height = min(len(before_rgb), len(after_rgb))
    min_x: int | None = None
    min_y: int | None = None
    max_x = -1
    max_y = -1
    tol = max(0, int(tolerance))

    for y in range(height):
        row_b = before_rgb[y]
        row_a = after_rgb[y]
        width = min(len(row_b), len(row_a))
        for x in range(width):
            pb = _pixel_to_rgb(row_b[x])
            pa = _pixel_to_rgb(row_a[x])
            if (
                abs(pb[0] - pa[0]) > tol
                or abs(pb[1] - pa[1]) > tol
                or abs(pb[2] - pa[2]) > tol
            ):
                if min_x is None or x < min_x:
                    min_x = x
                if min_y is None or y < min_y:
                    min_y = y
                if x > max_x:
                    max_x = x
                if y > max_y:
                    max_y = y

    if min_x is None or min_y is None:
        return None
    return [min_x, min_y, max_x - min_x + 1, max_y - min_y + 1]


def build_som_annotations(uia_elements: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build Set-of-Mark numbered annotations [1..N] over visible clickable UIA controls."""
    marks: list[dict[str, Any]] = []
    idx = 1
    for el in uia_elements:
        if not isinstance(el, dict):
            continue
        if el.get("offscreen") or el.get("enabled") is False:
            continue
        role = str(el.get("role", "")).strip()
        if role not in CLICKABLE_ROLES:
            continue
        rect = _valid_rect(el.get("rect"))
        if rect is None:
            continue
        x, y, w, h = rect
        mark: dict[str, Any] = {
            "mark_id": idx,
            "label": f"[{idx}]",
            "role": role,
            "name": str(el.get("name", "")),
            "rect": [x, y, w, h],
            "center": [x + w // 2, y + h // 2],
        }
        aid = el.get("automation_id") or el.get("id")
        if aid:
            mark["automation_id"] = str(aid)
        marks.append(mark)
        idx += 1
    return marks


def _escape_xml(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def render_annotated_shot(
    image_bytes: bytes,
    uia_elements: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """Render numbered Set-of-Mark overlays onto a screenshot (Pillow PNG or pure-Python SVG)."""
    marks = build_som_annotations(uia_elements)

    if Image is not None and ImageDraw is not None and image_bytes:
        try:
            with Image.open(io.BytesIO(image_bytes)) as base_img:
                canvas = base_img.convert("RGB")
                draw = ImageDraw.Draw(canvas)
                for m in marks:
                    x, y, w, h = m["rect"]
                    draw.rectangle([x, y, x + w, y + h], outline=(255, 64, 64), width=2)
                    tag = m["label"]
                    tw = max(20, 7 * len(tag) + 6)
                    draw.rectangle([x, max(0, y - 16), x + tw, max(16, y)], fill=(255, 64, 64))
                    draw.text((x + 3, max(0, y - 14)), tag, fill=(255, 255, 255))
                out_buf = io.BytesIO()
                canvas.save(out_buf, format="PNG")
                return {"marks": marks, "image_bytes": out_buf.getvalue(), "format": "png"}
        except Exception:
            pass

    # Pure-Python SVG overlay fallback (works without Pillow or with arbitrary test bytes).
    max_w = max((m["rect"][0] + m["rect"][2] for m in marks), default=1280) + 16
    max_h = max((m["rect"][1] + m["rect"][3] for m in marks), default=720) + 16
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{max_w}" height="{max_h}" viewBox="0 0 {max_w} {max_h}">'
    ]
    for m in marks:
        x, y, w, h = m["rect"]
        lbl = _escape_xml(m["label"])
        parts.append(
            f'<rect x="{x}" y="{y}" width="{w}" height="{h}" fill="none" stroke="#ff4040" stroke-width="2"/>'
        )
        badge_y = max(0, y - 16)
        badge_w = max(22, 8 * len(m["label"]) + 6)
        parts.append(f'<rect x="{x}" y="{badge_y}" width="{badge_w}" height="16" fill="#ff4040"/>')
        parts.append(
            f'<text x="{x + 3}" y="{badge_y + 12}" fill="#ffffff" font-family="monospace" font-size="11">{lbl}</text>'
        )
    parts.append("</svg>")
    return {
        "marks": marks,
        "image_bytes": "".join(parts).encode("utf-8"),
        "format": "svg",
    }


def find_icon(
    haystack_grid: Sequence[Sequence[Any]],
    needle_grid: Sequence[Sequence[Any]],
    *,
    threshold: float = 0.85,
) -> dict[str, Any]:
    """Pure-Python normalized SAD template matcher over 2D RGB or grayscale grids."""
    if not haystack_grid or not needle_grid or not haystack_grid[0] or not needle_grid[0]:
        return {"found": False, "x": -1, "y": -1, "score": 0.0}

    hh, hw = len(haystack_grid), len(haystack_grid[0])
    nh, nw = len(needle_grid), len(needle_grid[0])
    if nh > hh or nw > hw:
        return {"found": False, "x": -1, "y": -1, "score": 0.0}

    hay_rgb = [[_pixel_to_rgb(c) for c in row] for row in haystack_grid]
    nee_rgb = [[_pixel_to_rgb(c) for c in row] for row in needle_grid]
    denom = float(nh * nw * 3 * 255)

    best_score = -1.0
    best_x = -1
    best_y = -1

    for y in range(hh - nh + 1):
        for x in range(hw - nw + 1):
            sad = 0
            for dy in range(nh):
                h_row = hay_rgb[y + dy]
                n_row = nee_rgb[dy]
                for dx in range(nw):
                    hp = h_row[x + dx]
                    np_ = n_row[dx]
                    sad += abs(hp[0] - np_[0]) + abs(hp[1] - np_[1]) + abs(hp[2] - np_[2])
            score = 1.0 - (sad / denom)
            if score > best_score:
                best_score = score
                best_x = x
                best_y = y
                if score == 1.0:
                    return {"found": True, "x": best_x, "y": best_y, "score": 1.0}

    best_score = round(max(0.0, best_score), 6)
    found = best_score >= float(threshold)
    return {
        "found": found,
        "x": best_x if found else -1,
        "y": best_y if found else -1,
        "score": best_score,
    }


def detect_blank_or_black_frame(
    pixels: Sequence[Any],
    *,
    blank_entropy_threshold: float = 0.2,
    black_luma_threshold: float = 10.0,
) -> dict[str, Any]:
    """Compute Shannon entropy and luminance bounds to detect blank or black frames."""
    flat = _flatten_pixels(pixels)
    if not flat:
        return {
            "is_blank": True,
            "is_black": True,
            "entropy": 0.0,
            "min_luma": 0.0,
            "max_luma": 0.0,
        }

    counts: dict[int, int] = {}
    min_l = 255.0
    max_l = 0.0
    for rgb in flat:
        lum = _luminance(rgb)
        if lum < min_l:
            min_l = lum
        if lum > max_l:
            max_l = lum
        bucket = int(round(lum))
        counts[bucket] = counts.get(bucket, 0) + 1

    total = float(len(flat))
    entropy = 0.0
    for cnt in counts.values():
        p = cnt / total
        if p > 0.0:
            entropy -= p * math.log2(p)
    entropy = round(entropy, 6)

    is_black = max_l <= float(black_luma_threshold)
    is_blank = entropy <= float(blank_entropy_threshold) or (max_l - min_l) <= 1.0
    return {
        "is_blank": bool(is_blank),
        "is_black": bool(is_black),
        "entropy": entropy,
        "min_luma": round(min_l, 3),
        "max_luma": round(max_l, 3),
    }


def _extract_frame_hash(shot_result: Any) -> str:
    import hashlib

    if isinstance(shot_result, dict):
        if shot_result.get("frame_hash"):
            return str(shot_result["frame_hash"])
        if isinstance(shot_result.get("image_bytes"), (bytes, bytearray)):
            return hashlib.sha256(shot_result["image_bytes"]).hexdigest()[:16]
        return hashlib.sha256(json.dumps(shot_result, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:16]
    if isinstance(shot_result, (bytes, bytearray)):
        return hashlib.sha256(shot_result).hexdigest()[:16]
    return hashlib.sha256(str(shot_result).encode("utf-8")).hexdigest()[:16]


def wait_visual_stable(
    shot_fn: Callable[[], Any],
    *,
    stable_frames: int = 2,
    timeout_ms: int = 5000,
    poll_ms: int = 100,
    clock: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Poll `shot_fn()` until `stable_frames` consecutive frames share the same `frame_hash`."""
    needed = max(1, int(stable_frames))
    start = clock()
    deadline = start + max(0.0, float(timeout_ms) / 1000.0)
    prev_hash = ""
    streak = 0
    polls = 0

    while True:
        shot = shot_fn()
        polls += 1
        cur_hash = _extract_frame_hash(shot)
        if cur_hash == prev_hash:
            streak += 1
        else:
            prev_hash = cur_hash
            streak = 1

        if streak >= needed:
            return {
                "ok": True,
                "stable": True,
                "frame_hash": cur_hash,
                "consecutive_frames": streak,
                "polls": polls,
                "elapsed_ms": int(round((clock() - start) * 1000)),
            }

        if clock() >= deadline:
            return {
                "ok": False,
                "stable": False,
                "error_code": "visual_unstable_timeout",
                "frame_hash": cur_hash,
                "consecutive_frames": streak,
                "polls": polls,
                "elapsed_ms": int(round((clock() - start) * 1000)),
            }

        sleep_fn(max(0.0, float(poll_ms) / 1000.0))


def sample_color(
    grid: Sequence[Sequence[Any]],
    x: int,
    y: int,
    *,
    radius: int = 0,
) -> dict[str, Any]:
    """Sample RGB and hex color at (x, y) (or averaged across square radius)."""
    if not grid or not grid[0]:
        raise ValueError("grid must be non-empty")
    h = len(grid)
    w = len(grid[0])
    cx = max(0, min(w - 1, int(x)))
    cy = max(0, min(h - 1, int(y)))
    r = max(0, int(radius))

    rs = gs = bs = count = 0
    for yy in range(max(0, cy - r), min(h, cy + r + 1)):
        row = grid[yy]
        for xx in range(max(0, cx - r), min(len(row), cx + r + 1)):
            pr, pg, pb = _pixel_to_rgb(row[xx])
            rs += pr
            gs += pg
            bs += pb
            count += 1

    rgb = [int(round(rs / count)), int(round(gs / count)), int(round(bs / count))]
    return {"rgb": rgb, "hex": f"#{rgb[0]:02X}{rgb[1]:02X}{rgb[2]:02X}"}


def visual_assert(
    before_pixels: Sequence[Any],
    after_pixels: Sequence[Any],
    *,
    min_change_ratio: float = 0.01,
    tolerance: int = 0,
) -> dict[str, Any]:
    """Verify that the visual change ratio between two frames meets `min_change_ratio`."""
    flat_b = _flatten_pixels(before_pixels)
    flat_a = _flatten_pixels(after_pixels)
    total = min(len(flat_b), len(flat_a))
    if total == 0:
        return {
            "ok": False,
            "passed": False,
            "change_ratio": 0.0,
            "changed_pixels": 0,
            "total_pixels": 0,
            "min_change_ratio": float(min_change_ratio),
        }

    tol = max(0, int(tolerance))
    changed = 0
    for pb, pa in zip(flat_b[:total], flat_a[:total]):
        if (
            abs(pb[0] - pa[0]) > tol
            or abs(pb[1] - pa[1]) > tol
            or abs(pb[2] - pa[2]) > tol
        ):
            changed += 1
    ratio = changed / float(total)
    passed = ratio >= float(min_change_ratio)
    return {
        "ok": passed,
        "passed": passed,
        "change_ratio": round(ratio, 6),
        "changed_pixels": changed,
        "total_pixels": total,
        "min_change_ratio": float(min_change_ratio),
    }


def compress_screenshot(
    image_bytes: bytes,
    *,
    fmt: str = "webp",
    grayscale: bool = False,
    quality: int = 75,
) -> dict[str, Any]:
    """Compress screenshot bytes via Pillow when installed, or return graceful passthrough metadata."""
    orig_len = len(image_bytes)
    norm_fmt = (fmt or "webp").strip().lower()
    pil_fmt = "JPEG" if norm_fmt in ("jpg", "jpeg") else norm_fmt.upper()

    if Image is not None and orig_len > 0:
        try:
            with Image.open(io.BytesIO(image_bytes)) as img:
                work = img.convert("L") if grayscale else img.convert("RGB")
                buf = io.BytesIO()
                save_kwargs: dict[str, Any] = {}
                if pil_fmt in ("WEBP", "JPEG"):
                    save_kwargs["quality"] = max(1, min(100, int(quality)))
                if pil_fmt == "PNG":
                    save_kwargs["optimize"] = True
                work.save(buf, format=pil_fmt, **save_kwargs)
                out = buf.getvalue()
                return {
                    "ok": True,
                    "compressed": True,
                    "format": norm_fmt,
                    "grayscale": bool(grayscale),
                    "quality": int(quality),
                    "image_bytes": out,
                    "original_bytes": orig_len,
                    "output_bytes": len(out),
                    "ratio": round(len(out) / float(orig_len), 4),
                }
        except Exception:
            pass

    return {
        "ok": True,
        "compressed": False,
        "format": norm_fmt,
        "grayscale": bool(grayscale),
        "quality": int(quality),
        "image_bytes": image_bytes,
        "original_bytes": orig_len,
        "output_bytes": orig_len,
        "ratio": 1.0 if orig_len else 0.0,
        "reason": "pillow_unavailable" if Image is None else "decode_skipped",
    }


class FrameRingBuffer:
    """Bounded in-RAM ring buffer retaining the most recent N screenshots for crash dumps."""

    def __init__(self, maxlen: int = 5) -> None:
        self.maxlen = max(1, int(maxlen))
        self._buf: collections.deque[tuple[bytes, dict[str, Any]]] = collections.deque(maxlen=self.maxlen)

    def __len__(self) -> int:
        return len(self._buf)

    def push(self, frame_bytes: bytes, meta: dict[str, Any] | None = None) -> None:
        entry_meta = dict(meta or {})
        entry_meta.setdefault("ts", time.time())
        entry_meta.setdefault("size_bytes", len(frame_bytes))
        self._buf.append((bytes(frame_bytes), entry_meta))

    def frames(self) -> list[tuple[bytes, dict[str, Any]]]:
        return list(self._buf)

    def dump_to_dir(self, out_dir: str | os.PathLike[str]) -> list[str]:
        dest = Path(out_dir)
        dest.mkdir(parents=True, exist_ok=True)
        written: list[str] = []
        manifest: list[dict[str, Any]] = []
        for idx, (data, meta) in enumerate(self._buf):
            ext = str(meta.get("ext", "png")).lstrip(".").lower() or "png"
            if f".{ext}" not in _SCREENSHOT_EXTS:
                ext = "bin"
            fpath = dest / f"frame_{idx:02d}.{ext}"
            fpath.write_bytes(data)
            written.append(str(fpath))
            manifest.append({"file": fpath.name, "meta": meta})
        manifest_path = dest / "manifest.json"
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        written.append(str(manifest_path))
        return written


def redact_secret_text(text: str | None) -> str:
    """Mask API keys, Bearer tokens, and inline passwords in logs/snippets."""
    if not text:
        return ""
    out = str(text)
    for name, regex in _SECRET_PATTERNS:
        if name in ("bearer", "kv_secret"):
            out = regex.sub(lambda m: f"{m.group(1)}[REDACTED]", out)
        else:
            out = regex.sub("[REDACTED]", out)
    return out


def find_password_rects(uia_elements: Sequence[dict[str, Any]]) -> list[list[int]]:
    """Return physical [x, y, w, h] rects for UIA elements marked IsPassword=True."""
    rects: list[list[int]] = []
    for el in uia_elements:
        if not isinstance(el, dict):
            continue
        if el.get("is_password") or el.get("IsPassword"):
            rect = _valid_rect(el.get("rect"))
            if rect is not None:
                rects.append(list(rect))
    return rects


def redact_secrets_in_grid(
    grid: Sequence[Sequence[Any]],
    rects: Sequence[Sequence[int | float]],
    *,
    fill: tuple[int, int, int] = (0, 0, 0),
) -> list[list[Any]]:
    """Return a copy of a 2D pixel grid with all secret/password rectangles masked out."""
    out: list[list[Any]] = [list(row) for row in grid]
    h = len(out)
    if h == 0:
        return out
    for raw_rect in rects:
        rect = _valid_rect(raw_rect)
        if rect is None:
            continue
        rx, ry, rw, rh = rect
        y1, y2 = max(0, ry), min(h, ry + rh)
        for yy in range(y1, y2):
            row = out[yy]
            x1, x2 = max(0, rx), min(len(row), rx + rw)
            for xx in range(x1, x2):
                row[xx] = fill
    return out


def cleanup_temp_screenshots(
    directory: str | os.PathLike[str],
    *,
    max_age_sec: float = 3600.0,
    max_total_bytes: int = 50_000_000,
    now: float | None = None,
) -> dict[str, Any]:
    """Delete expired and excess oldest screenshot files inside `directory`."""
    base = Path(directory)
    if not base.is_dir():
        return {"ok": True, "deleted": [], "deleted_count": 0, "remaining_bytes": 0}

    cur_ts = time.time() if now is None else float(now)
    files: list[tuple[Path, float, int]] = []
    for entry in base.iterdir():
        if not entry.is_file():
            continue
        if entry.suffix.lower() not in _SCREENSHOT_EXTS:
            continue
        st = entry.stat()
        files.append((entry, st.st_mtime, st.st_size))

    deleted: list[str] = []
    survivors: list[tuple[Path, float, int]] = []

    # 1. Remove expired files.
    for path, mtime, size in files:
        if max_age_sec >= 0 and (cur_ts - mtime) > float(max_age_sec):
            path.unlink(missing_ok=True)
            deleted.append(str(path))
        else:
            survivors.append((path, mtime, size))

    # 2. Enforce max_total_bytes by deleting oldest survivors first.
    survivors.sort(key=lambda item: item[1])  # oldest first
    total_bytes = sum(item[2] for item in survivors)
    limit = max(0, int(max_total_bytes))
    kept_bytes = total_bytes
    for path, _mtime, size in survivors:
        if kept_bytes <= limit:
            break
        path.unlink(missing_ok=True)
        deleted.append(str(path))
        kept_bytes -= size

    return {
        "ok": True,
        "deleted": deleted,
        "deleted_count": len(deleted),
        "remaining_bytes": max(0, kept_bytes),
    }
