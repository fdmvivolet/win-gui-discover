"""Error lesson memory for learned GUI failure -> fix rules (Idea #92)."""

from __future__ import annotations

import copy
import hashlib
import re
from typing import Any

from .models import utc_now_iso
from .schema import _normalize_match_text, rank_match

_TOKEN_RE = re.compile(r"[A-Za-z0-9\u0400-\u04FF_]+")


def _lesson_id(symptom: str, fix: str, target: str | None, error_code: str | None, action: str | None) -> str:
    raw = "|".join(
        [
            _normalize_match_text(symptom or ""),
            (fix or "").strip().lower(),
            _normalize_match_text(target or ""),
            (error_code or "").strip().lower(),
            (action or "").strip().lower(),
        ]
    )
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]
    return f"lesson_{digest}"


def _dedupe_key(entry: dict[str, Any]) -> tuple[str, str, str, str, str]:
    return (
        _normalize_match_text(str(entry.get("symptom") or entry.get("pattern") or "")),
        str(entry.get("fix") or "").strip().lower(),
        _normalize_match_text(str(entry.get("target") or "")),
        str(entry.get("error_code") or "").strip().lower(),
        str(entry.get("action") or entry.get("step_action") or "").strip().lower(),
    )


def record_lesson(
    profile: dict[str, Any],
    symptom: str,
    fix: str,
    target: str | None = None,
    error_code: str | None = None,
    action: str | None = None,
) -> dict[str, Any]:
    """Record or deduplicate a learned error/fix rule inside profile['lessons'].

    Mutates profile['lessons'] in place (creating the list if absent) and returns
    the created or updated lesson dict.
    """
    sym = str(symptom or "").strip()
    fx = str(fix or "").strip()
    if not sym:
        raise ValueError("symptom must be a non-empty string")
    if not fx:
        raise ValueError("fix must be a non-empty string")

    lessons = profile.setdefault("lessons", [])
    if not isinstance(lessons, list):
        raise ValueError("profile['lessons'] must be a list")

    now = utc_now_iso()
    probe = {
        "symptom": sym,
        "fix": fx,
        "target": target or "",
        "error_code": error_code or "",
        "action": action or "",
    }
    key = _dedupe_key(probe)

    for existing in lessons:
        if isinstance(existing, dict) and _dedupe_key(existing) == key:
            hits = int(existing.get("hits", 1)) + 1
            existing["hits"] = hits
            existing["confidence"] = min(1.0, round(0.7 + 0.05 * hits, 2))
            existing["updated_at"] = now
            return existing

    entry: dict[str, Any] = {
        "id": _lesson_id(sym, fx, target, error_code, action),
        "symptom": sym,
        "pattern": sym,
        "fix": fx,
        "hits": 1,
        "confidence": 0.75,
        "created_at": now,
        "updated_at": now,
        "source": "lesson_memory",
    }
    if target is not None and str(target).strip():
        entry["target"] = str(target).strip()
        entry["context"] = str(target).strip()
    if error_code is not None and str(error_code).strip():
        entry["error_code"] = str(error_code).strip()
    if action is not None and str(action).strip():
        act = str(action).strip()
        entry["action"] = act
        entry["step_action"] = act

    lessons.append(entry)
    return entry


def query_lessons(
    profile: dict[str, Any],
    target: str | None = None,
    error_code: str | None = None,
    query: str | None = None,
) -> list[dict[str, Any]]:
    """Return lessons ranked by relevance to target, error_code, and free-text query."""
    lessons = [x for x in (profile.get("lessons") or []) if isinstance(x, dict)]
    if not lessons:
        return []

    want_target = (target or "").strip()
    want_code = (error_code or "").strip().lower()
    want_query = (query or "").strip()
    has_filters = bool(want_target or want_code or want_query)

    if not has_filters:
        return sorted(
            lessons,
            key=lambda l: (-int(l.get("hits", 1)), -float(l.get("confidence", 0.0)), str(l.get("id", ""))),
        )

    tier_points = {1: 5.0, 2: 3.5, 3: 2.5, 4: 1.0}
    q_tokens = set(_TOKEN_RE.findall(want_query.lower())) if want_query else set()
    scored: list[tuple[float, int, float, int, dict[str, Any]]] = []
    for idx, lesson in enumerate(lessons):
        score = 0.0
        if want_code and str(lesson.get("error_code", "")).strip().lower() == want_code:
            score += 6.0

        if want_target:
            best_target_pts = 0.0
            for field in ("target", "context", "pattern", "symptom"):
                val = str(lesson.get(field, ""))
                if not val:
                    continue
                tier = rank_match(want_target, val)
                if tier is not None:
                    best_target_pts = max(best_target_pts, tier_points[tier])
            score += best_target_pts

        if want_query:
            best_q_pts = 0.0
            combined = " ".join(
                str(lesson.get(f, ""))
                for f in ("symptom", "pattern", "fix", "target", "error_code", "action", "step_action")
            )
            for field in ("symptom", "fix", "target", "pattern"):
                val = str(lesson.get(field, ""))
                if not val:
                    continue
                tier = rank_match(want_query, val)
                if tier is not None:
                    best_q_pts = max(best_q_pts, tier_points[tier])
            if q_tokens:
                c_tokens = set(_TOKEN_RE.findall(combined.lower()))
                overlap = len(q_tokens & c_tokens)
                if overlap:
                    best_q_pts += min(3.0, overlap * 1.0)
            score += best_q_pts

        if score <= 0.0:
            continue
        scored.append((score, int(lesson.get("hits", 1)), float(lesson.get("confidence", 0.0)), idx, lesson))

    scored.sort(key=lambda entry: (-entry[0], -entry[1], -entry[2], entry[3]))
    return [entry[4] for entry in scored]


def _lesson_applies_to_step(lesson: dict[str, Any], step: dict[str, Any]) -> bool:
    l_action = str(lesson.get("action") or lesson.get("step_action") or "").strip().lower()
    s_action = str(step.get("action") or "").strip().lower()
    if l_action and s_action and l_action != s_action:
        return False

    l_target = str(lesson.get("target") or "").strip()
    if l_target:
        step_targets = [
            str(step.get(k, "")).strip()
            for k in ("query", "name", "automation_id", "target", "expect_window")
            if step.get(k)
        ]
        if not step_targets:
            return False
        if not any(rank_match(l_target, cand) is not None for cand in step_targets):
            return False
    return True


def _apply_fix_rule(step: dict[str, Any], lesson: dict[str, Any]) -> bool:
    """Apply a single lesson fix to step in place. Returns True if step was modified."""
    changed = False
    before = copy.deepcopy(step)

    if isinstance(lesson.get("patch"), dict):
        for k, v in lesson["patch"].items():
            step[k] = copy.deepcopy(v)
        return step != before

    fix_low = str(lesson.get("fix") or "").strip().lower()
    if not fix_low:
        return False

    if "virtual_keys" in fix_low or "virtual keys" in fix_low:
        if step.get("action") in ("type", "set_value"):
            if step.get("action") == "type":
                if "value" not in step and "text" in step:
                    step["value"] = str(step.pop("text"))
                step["action"] = "set_value"
            step["set_value_methods"] = ["virtual_keys"]
            step.setdefault("readback", True)
            changed = True
    elif "select_all_paste" in fix_low or ("ctrl+a" in fix_low and "paste" in fix_low):
        if step.get("action") in ("type", "set_value"):
            if step.get("action") == "type":
                if "value" not in step and "text" in step:
                    step["value"] = str(step.pop("text"))
                step["action"] = "set_value"
            step["set_value_methods"] = ["select_all_paste", "virtual_keys"]
            step.setdefault("readback", True)
            changed = True
    elif "value_pattern" in fix_low:
        if step.get("action") in ("type", "set_value"):
            if step.get("action") == "type":
                if "value" not in step and "text" in step:
                    step["value"] = str(step.pop("text"))
                step["action"] = "set_value"
            step["set_value_methods"] = ["value_pattern", "select_all_paste", "virtual_keys"]
            step.setdefault("readback", True)
            changed = True
    elif "set_value" in fix_low and step.get("action") == "type":
        if "value" not in step and "text" in step:
            step["value"] = str(step.pop("text"))
        step["action"] = "set_value"
        step.setdefault("readback", True)
        changed = True

    if "exact_match" in fix_low or "exact match" in fix_low:
        step["exact_match"] = True
        changed = True

    if "paste:true" in fix_low or fix_low == "use paste":
        if step.get("action") == "type":
            step["paste"] = True
            changed = True

    if "clear:true" in fix_low or "clear first" in fix_low:
        step["clear"] = True
        changed = True

    wait_m = re.search(r"\bwait_ms\s*[:=]\s*(\d+)", fix_low)
    if wait_m:
        step["wait_ms"] = int(wait_m.group(1))
        changed = True

    timeout_m = re.search(r"\btimeout_ms\s*[:=]\s*(\d+)", fix_low)
    if timeout_m:
        step["timeout_ms"] = int(timeout_m.group(1))
        changed = True

    return changed and (step != before)


def apply_lessons_to_step(
    step: dict[str, Any],
    lessons: list[dict[str, Any]],
) -> tuple[dict[str, Any], list[str]]:
    """Apply matching lessons to a copy of step, returning (patched_step, applied_lesson_ids)."""
    patched = copy.deepcopy(step)
    applied: list[str] = []
    for idx, lesson in enumerate(lessons or []):
        if not isinstance(lesson, dict):
            continue
        if not _lesson_applies_to_step(lesson, patched):
            continue
        if _apply_fix_rule(patched, lesson):
            applied.append(str(lesson.get("id") or f"lesson_{idx}"))
    return patched, applied
