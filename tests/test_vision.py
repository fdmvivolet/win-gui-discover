"""Unit tests for vision.py (OCR, crop/diff, SoM, template match, frame health, redaction, cleanup)."""

from __future__ import annotations

import json
import os
import time

from win_gui_discover.vision import (
    FrameRingBuffer,
    build_som_annotations,
    cleanup_temp_screenshots,
    compress_screenshot,
    compute_diff_bbox,
    crop_image_rect,
    detect_blank_or_black_frame,
    find_icon,
    find_password_rects,
    ocr_image_windows,
    redact_secret_text,
    redact_secrets_in_grid,
    render_annotated_shot,
    sample_color,
    visual_assert,
    wait_visual_stable,
)


def _make_ppm(w: int, h: int, color_fn) -> bytes:
    header = f"P6\n{w} {h}\n255\n".encode("ascii")
    body = bytearray()
    for y in range(h):
        for x in range(w):
            r, g, b = color_fn(x, y)
            body.extend((r, g, b))
    return header + bytes(body)


def test_ocr_image_windows_with_injectable_runner():
    payload = json.dumps({"ok": True, "lines": [{"text": "Export Audio", "rect": [12, 34, 120, 20]}]})

    class FakeProc:
        returncode = 0
        stdout = payload
        stderr = ""

    captured = {}

    def runner(cmd):
        captured["cmd"] = cmd
        return FakeProc()

    res = ocr_image_windows("shot.png", lang="en-US", runner=runner)
    assert res["ok"] is True
    assert res["lines"] == [{"text": "Export Audio", "rect": [12, 34, 120, 20]}]
    assert "OcrEngine" in " ".join(captured["cmd"])

    def fail_runner(_cmd):
        class ErrProc:
            returncode = 1
            stdout = ""
            stderr = "language pack missing"
        return ErrProc()

    err = ocr_image_windows("shot.png", runner=fail_runner)
    assert err["ok"] is False and err["error_code"] == "ocr_failed"


def test_crop_image_rect_and_compute_diff_bbox():
    ppm = _make_ppm(4, 4, lambda x, y: (x * 50, y * 50, 100))
    cropped = crop_image_rect(ppm, [1, 1, 2, 2])
    assert cropped.startswith(b"P6\n2 2\n255\n") or cropped.startswith(b"\x89PNG")

    before = [[(10, 10, 10) for _ in range(5)] for _ in range(5)]
    after = [[(10, 10, 10) for _ in range(5)] for _ in range(5)]
    assert compute_diff_bbox(before, after) is None
    after[2][1] = (200, 10, 10)
    after[3][4] = (200, 10, 10)
    assert compute_diff_bbox(before, after) == [1, 2, 4, 2]


def test_som_annotations_and_render_annotated_shot():
    elems = [
        {"role": "Button", "name": "OK", "automation_id": "ok_btn", "rect": [10, 20, 60, 24], "enabled": True},
        {"role": "Text", "name": "Label", "rect": [10, 50, 60, 20], "enabled": True},
        {"role": "Edit", "name": "Input", "rect": [10, 80, 120, 24], "enabled": True, "offscreen": True},
        {"role": "MenuItem", "name": "File", "rect": [5, 5, 40, 20], "enabled": True},
    ]
    marks = build_som_annotations(elems)
    assert len(marks) == 2
    assert marks[0]["label"] == "[1]" and marks[0]["name"] == "OK"
    assert marks[1]["label"] == "[2]" and marks[1]["name"] == "File"

    rendered = render_annotated_shot(b"", elems)
    assert len(rendered["marks"]) == 2
    assert rendered["format"] == "svg"
    svg_text = rendered["image_bytes"].decode("utf-8")
    assert "[1]" in svg_text and "[2]" in svg_text


def test_find_icon_and_sample_color():
    hay = [[(0, 0, 0) for _ in range(6)] for _ in range(6)]
    icon = [[(255, 0, 0), (0, 255, 0)], [(0, 0, 255), (255, 255, 0)]]
    for dy in range(2):
        for dx in range(2):
            hay[2 + dy][3 + dx] = icon[dy][dx]

    match = find_icon(hay, icon, threshold=0.95)
    assert match == {"found": True, "x": 3, "y": 2, "score": 1.0}

    miss = find_icon(hay, [[(123, 123, 123), (123, 123, 123)]], threshold=0.95)
    assert miss["found"] is False

    c = sample_color(hay, 3, 2)
    assert c == {"rgb": [255, 0, 0], "hex": "#FF0000"}
    avg = sample_color([[(0, 0, 0), (100, 200, 50)]], 0, 0, radius=1)
    assert avg["rgb"] == [50, 100, 25]


def test_blank_black_frame_visual_stable_and_visual_assert():
    black = [[(0, 0, 0) for _ in range(4)] for _ in range(4)]
    res_black = detect_blank_or_black_frame(black)
    assert res_black["is_black"] is True and res_black["is_blank"] is True and res_black["entropy"] == 0.0

    white = [[(255, 255, 255) for _ in range(4)] for _ in range(4)]
    res_white = detect_blank_or_black_frame(white)
    assert res_white["is_black"] is False and res_white["is_blank"] is True

    varied = [[(i * 40, j * 50, (i + j) * 30) for i in range(4)] for j in range(4)]
    res_varied = detect_blank_or_black_frame(varied)
    assert res_varied["is_blank"] is False and res_varied["entropy"] > 1.0

    assert visual_assert(black, black, min_change_ratio=0.01)["passed"] is False
    va = visual_assert(black, white, min_change_ratio=0.5)
    assert va["passed"] is True and va["change_ratio"] == 1.0

    seq = iter([{"frame_hash": "a"}, {"frame_hash": "b"}, {"frame_hash": "b"}])
    t = {"now": 0.0}
    stable = wait_visual_stable(
        lambda: next(seq),
        stable_frames=2,
        timeout_ms=1000,
        poll_ms=50,
        clock=lambda: t["now"],
        sleep_fn=lambda dt: t.__setitem__("now", t["now"] + dt),
    )
    assert stable["ok"] is True and stable["frame_hash"] == "b" and stable["polls"] == 3


def test_compress_ring_buffer_redaction_and_cleanup(tmp_path):
    comp = compress_screenshot(b"raw-bytes-placeholder", fmt="webp", grayscale=True, quality=70)
    assert comp["ok"] is True and comp["original_bytes"] == len(b"raw-bytes-placeholder")

    rb = FrameRingBuffer(maxlen=3)
    for i in range(5):
        rb.push(f"frame-{i}".encode(), {"idx": i, "ext": "png"})
    assert len(rb) == 3
    dumped = rb.dump_to_dir(tmp_path / "dump")
    assert len(dumped) == 4  # 3 frames + manifest.json
    manifest = json.loads((tmp_path / "dump" / "manifest.json").read_text(encoding="utf-8"))
    assert [m["meta"]["idx"] for m in manifest] == [2, 3, 4]

    masked = redact_secret_text("Authorization: Bearer abcDEF123456 token=supersecret sk-proj-1234567890abcdef1234")
    assert "abcDEF123456" not in masked
    assert "supersecret" not in masked
    assert "sk-proj-" not in masked
    assert "[REDACTED]" in masked

    pw_rects = find_password_rects(
        [
            {"role": "Edit", "name": "Password", "is_password": True, "rect": [1, 1, 2, 1]},
            {"role": "Edit", "name": "User", "rect": [0, 0, 2, 1]},
        ]
    )
    assert pw_rects == [[1, 1, 2, 1]]
    grid = [[(200, 200, 200) for _ in range(4)] for _ in range(3)]
    redacted_grid = redact_secrets_in_grid(grid, pw_rects)
    assert redacted_grid[1][1] == (0, 0, 0) and redacted_grid[1][2] == (0, 0, 0)
    assert grid[1][1] == (200, 200, 200)  # original untouched

    shots_dir = tmp_path / "shots"
    shots_dir.mkdir()
    now = time.time()
    old_f = shots_dir / "old.png"
    new_1 = shots_dir / "new1.png"
    new_2 = shots_dir / "new2.png"
    keep_txt = shots_dir / "notes.txt"
    old_f.write_bytes(b"x" * 100)
    new_1.write_bytes(b"y" * 60)
    new_2.write_bytes(b"z" * 60)
    keep_txt.write_text("do not delete")
    os.utime(old_f, (now - 7200, now - 7200))
    os.utime(new_1, (now - 20, now - 20))
    os.utime(new_2, (now - 5, now - 5))

    clean = cleanup_temp_screenshots(shots_dir, max_age_sec=3600, max_total_bytes=80, now=now)
    assert clean["ok"] is True
    assert not old_f.exists()
    assert not new_1.exists()
    assert new_2.exists()
    assert keep_txt.exists()
    assert clean["remaining_bytes"] == 60
