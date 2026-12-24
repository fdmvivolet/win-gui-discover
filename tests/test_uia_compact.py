"""Unit tests for uia_compact (diff, compact formatting, filter, batch props, pagination, summary)."""

from __future__ import annotations

import json

import pytest

from win_gui_discover.uia_compact import (
    app_state_summary,
    batch_get_properties,
    deduplicate_list_items,
    filter_uia_elements,
    format_uia_compact,
    uia_diff,
)


def test_uia_diff_added_removed_changed_unchanged():
    before = [
        {"role": "Button", "name": "OK", "automation_id": "ok_btn", "enabled": True},
        {"role": "Edit", "name": "Frequency", "automation_id": "freq", "value": "440", "enabled": True},
        {"role": "Button", "name": "Old", "automation_id": "old_btn", "enabled": True},
    ]
    after = [
        {"role": "Button", "name": "OK", "automation_id": "ok_btn", "enabled": True},
        {"role": "Edit", "name": "Frequency", "automation_id": "freq", "value": "880", "enabled": True},
        {"role": "Button", "name": "Apply", "automation_id": "apply_btn", "enabled": True},
    ]
    diff = uia_diff(before, after)
    assert diff["unchanged_count"] == 1
    assert len(diff["added"]) == 1 and diff["added"][0]["name"] == "Apply"
    assert len(diff["removed"]) == 1 and diff["removed"][0]["name"] == "Old"
    assert len(diff["changed"]) == 1
    assert diff["changed"][0]["changes"]["value"] == {"before": "440", "after": "880"}


def test_format_uia_compact_tsv_and_yaml_lite_smaller_than_json():
    elems = [
        {
            "index": i,
            "role": "Button",
            "name": f"Action {i}",
            "automation_id": f"btn_{i}",
            "rect": [10 * i, 20, 80, 24],
            "enabled": i % 2 == 0,
            "value": f"v{i}",
            "class_name": "Qt5Button",
            "help_text": f"Perform action {i} on selection",
        }
        for i in range(15)
    ]
    verbose_len = len(json.dumps(elems, indent=2))
    tsv = format_uia_compact(elems, fmt="tsv")
    yaml_lite = format_uia_compact(elems, fmt="yaml_lite")

    assert tsv.startswith("idx\trole\tname\tid\trect\ten\tval\n")
    assert len(tsv.splitlines()) == 16
    assert len(tsv) * 3 < verbose_len
    assert len(yaml_lite) * 2.5 < verbose_len
    assert '- [0] Button "Action 0" #btn_0 @0,20,80,24 val=v0' in yaml_lite
    assert "disabled" in yaml_lite

    with pytest.raises(ValueError):
        format_uia_compact(elems, fmt="xml")


def test_filter_uia_elements():
    elems = [
        {"role": "Button", "name": "Export Audio", "depth": 2, "offscreen": False},
        {"role": "Text", "name": "Export Hint", "depth": 2, "offscreen": False},
        {"role": "Edit", "name": "Export Path", "depth": 5, "offscreen": False},
        {"role": "Button", "name": "Hidden Export", "depth": 2, "offscreen": True},
    ]
    res = filter_uia_elements(elems, only_interactive=True, max_depth=3, exclude_offscreen=True, name_contains="export")
    assert [e["name"] for e in res] == ["Export Audio"]

    res_inc_off = filter_uia_elements(elems, only_interactive=True, exclude_offscreen=False, name_contains="export")
    assert len(res_inc_off) == 3


def test_batch_get_properties():
    elems = [
        {"role": "Edit", "name": "Title", "automation_id": "title_edit", "value": "Song", "enabled": True},
        {"role": "CheckBox", "name": "Normalize", "id": "norm_cb", "value": "checked", "enabled": False},
    ]
    out = batch_get_properties(
        elems,
        ["title_edit", {"role": "CheckBox", "name": "Norm"}, "missing_ctrl"],
        props=("name", "value", "enabled"),
    )
    assert out[0] == {"selector": "title_edit", "found": True, "properties": {"name": "Title", "value": "Song", "enabled": True}}
    assert out[1]["found"] is True and out[1]["properties"]["enabled"] is False
    assert out[2] == {"selector": "missing_ctrl", "found": False, "properties": {}}


def test_deduplicate_list_items_pagination():
    elems = [{"role": "Button", "name": "Header"}] + [
        {"role": "ListItem", "name": f"Row {i}", "id": f"r{i}"} for i in range(1, 56)
    ] + [{"role": "Button", "name": "Footer"}]

    small = deduplicate_list_items(elems[:5], max_items=20)
    assert small["collapsed"] is False
    assert small["total_list_items"] == 4

    p1 = deduplicate_list_items(elems, max_items=20, page=1)
    assert p1["collapsed"] is True
    assert p1["total_list_items"] == 55
    assert p1["returned_list_items"] == 20
    assert p1["total_pages"] == 3
    assert p1["page"] == 1
    assert p1["elements"][0]["name"] == "Header"
    assert p1["elements"][1]["name"] == "Row 1"
    assert p1["elements"][-1]["name"] == "Footer"
    assert "Collapsed 55 list items" in p1["summary"]

    p3 = deduplicate_list_items(elems, max_items=20, page=3)
    assert p3["returned_list_items"] == 15
    assert p3["page"] == 3
    assert p3["elements"][1]["name"] == "Row 41"


def test_app_state_summary_compact_and_informative():
    status = {
        "screen": {
            "active_process": "Notepad",
            "active_window": "*report.txt - Notepad",
            "modal_popup": {"title": "Save As"},
        }
    }
    elements = [
        {"role": "ProgressBar", "name": "Exporting", "value": "64%", "offscreen": False},
    ]
    summary = app_state_summary(status, elements)
    lines = summary.splitlines()
    assert len(lines) <= 5
    assert "Notepad" in summary
    assert "[UNSAVED]" in summary
    assert "Modal: Save As" in summary
    assert "Progress: Exporting (64%)" in summary
