"""Wave 2 unit tests for help_search, lessons, and dialog_forms."""

from __future__ import annotations

import pytest

from win_gui_discover.dialog_forms import compile_form_fill, extract_dialog_form, save_dialog_recipe
from win_gui_discover.help_search import HelpIndex, route_command, search_help, strip_html
from win_gui_discover.lessons import apply_lessons_to_step, query_lessons, record_lesson
from win_gui_discover.schema import validate_profile


def test_strip_html_and_bm25_search_help(tmp_path):
    html_doc = tmp_path / "export.html"
    html_doc.write_text(
        """
        <html>
          <head><style>.hidden { color: red; }</style><script>alert('ignore_me_script');</script></head>
          <body>
            <h1>Export Audio</h1>
            <p>Use File &gt; Export &gt; Export Audio or press Ctrl+Shift+E to save WAV or FLAC files.</p>
          </body>
        </html>
        """,
        encoding="utf-8",
    )
    md_doc = tmp_path / "tone.md"
    md_doc.write_text(
        "# Generate Tone\n\nOpen **Generate -> Tone** to synthesize a sine wave.\n\nPress F3 for quick search.\n",
        encoding="utf-8",
    )
    plain = strip_html(html_doc.read_text(encoding="utf-8"))
    assert "ignore_me_script" not in plain
    assert "color: red" not in plain
    assert "File > Export > Export Audio" in plain

    results = search_help(tmp_path, "export audio wav", top_k=3)
    assert len(results) >= 1
    top = results[0]
    assert top["source"].endswith("export.html")
    assert "File > Export > Export Audio" in top["menu_paths"]
    assert any(h.lower() == "ctrl+shift+e" for h in top["hotkeys"])
    assert len(top["snippet"]) <= 126

    # HelpIndex also supports Russian text queries.
    idx = HelpIndex([{"source": "ru.txt", "text": "Откройте Файл > Экспорт для сохранения аудио (Ctrl+E)."}])
    ru_hits = idx.search("экспорт", top_k=2)
    assert len(ru_hits) == 1
    assert "Файл > Экспорт" in ru_hits[0]["menu_paths"]


def test_route_command_en_ru_and_exact_priority():
    prof = {
        "schema_version": "1.1",
        "process": "Audacity",
        "version": "3.7.2",
        "menus": [
            {
                "name": "&Generate",
                "clean_name": "Generate",
                "items": [
                    {"name": "DTMF Tones...", "clean_name": "DTMF Tones"},
                    {"name": "Tone...", "clean_name": "Tone"},
                ],
            },
            {
                "name": "&File",
                "clean_name": "File",
                "items": [
                    {"name": "Export Audio...", "clean_name": "Export Audio", "shortcut": "Ctrl+Shift+E"},
                ],
            },
        ],
        "hotkeys": {
            "save_project": {"combo": "Ctrl+S", "description": "Save project"},
            "undo": "Ctrl+Z",
        },
        "macros": {
            "export_wav": {"description": "Export current project as WAV", "steps": [{"action": "key", "combo": "Ctrl+Shift+E"}]},
        },
        "controls": [
            {"name": "Amplify", "automation_id": "AmplifyBtn", "role": "Button"},
        ],
    }

    # Exact match beats word-boundary match.
    tone_routes = route_command(prof, "Tone", top_k=3)
    assert tone_routes[0]["name"] == "Tone"
    assert tone_routes[0]["match_tier"] == "exact"

    # EN/RU synonym routing.
    exp_routes = route_command(prof, "экспорт", top_k=3)
    assert any("export" in r["name"].lower() for r in exp_routes)

    save_routes = route_command(prof, "сохранить", top_k=2)
    assert save_routes[0]["kind"] == "hotkey"
    assert save_routes[0]["name"] == "save_project"

    amp_routes = route_command(prof, "усилить", top_k=2)
    assert amp_routes[0]["kind"] == "control"
    assert amp_routes[0]["name"] == "Amplify"

    assert route_command(prof, "", top_k=3) == []


def test_lesson_memory_record_dedupe_query_and_apply():
    prof = {"schema_version": "1.1", "process": "Audacity", "version": "3.7.2"}

    l1 = record_lesson(
        prof,
        symptom="type ignored in numeric field",
        fix="set_value:virtual_keys",
        target="Frequency",
        error_code="value_not_changed",
        action="type",
    )
    l2 = record_lesson(
        prof,
        symptom="type ignored in numeric field",
        fix="set_value:virtual_keys",
        target="Frequency",
        error_code="value_not_changed",
        action="type",
    )
    assert l1["id"] == l2["id"]
    assert len(prof["lessons"]) == 1
    assert prof["lessons"][0]["hits"] == 2
    assert validate_profile(prof) == []

    record_lesson(
        prof,
        symptom="fuzzy click hit DTMF Tones instead of Tone",
        fix="exact_match",
        target="Tone",
        action="click_uia",
    )

    q_freq = query_lessons(prof, target="Frequency", error_code="value_not_changed")
    assert len(q_freq) == 1
    assert q_freq[0]["id"] == l1["id"]

    orig_step = {"action": "type", "query": "Frequency", "text": "440"}
    patched, applied_ids = apply_lessons_to_step(orig_step, prof["lessons"])
    assert orig_step["action"] == "type"  # original untouched
    assert patched["action"] == "set_value"
    assert patched["value"] == "440"
    assert patched["set_value_methods"] == ["virtual_keys"]
    assert patched["readback"] is True
    assert applied_ids == [l1["id"]]

    tone_step = {"action": "click_uia", "query": "Tone"}
    patched_tone, tone_ids = apply_lessons_to_step(tone_step, prof["lessons"])
    assert patched_tone["exact_match"] is True
    assert len(tone_ids) == 1


def test_dialog_forms_extract_save_and_compile():
    uia_elements = [
        {"role": "Edit", "name": "Amplitude", "automation_id": "AmpEdit", "value": "0.8", "tab_index": 2},
        {"role": "Edit", "name": "Frequency", "automation_id": "FreqEdit", "value": "440", "tab_index": 1},
        {"role": "ComboBox", "name": "Waveform", "automation_id": "WaveCombo", "enum_values": ["Sine", "Square"], "tab_index": 0},
        {"role": "CheckBox", "name": "Normalize", "automation_id": "NormChk", "checked": False, "tab_index": 3},
        {"role": "CheckBox", "name": "Auto Close", "automation_id": "AutoChk", "checked": True, "tab_index": 4},
        {"role": "Button", "name": "Cancel", "automation_id": "CancelBtn"},
        {"role": "Button", "name": "OK", "automation_id": "OkBtn"},
        {"role": "Edit", "name": "Hidden", "offscreen": True},
    ]

    form = extract_dialog_form(uia_elements, "Tone Generator")
    assert form["dialog_title"] == "Tone Generator"
    assert [f["name"] for f in form["fields"]] == ["Waveform", "Frequency", "Amplitude", "Normalize", "Auto Close"]
    assert form["fields"][0]["enum_values"] == ["Sine", "Square"]
    assert form["fields"][3]["value"] is False
    assert [a["name"] for a in form["actions"]] == ["Cancel", "OK"]

    prof = {"schema_version": "1.1", "process": "Audacity", "version": "3.7.2"}
    save_dialog_recipe(prof, "Tone Generator", form)
    assert "Tone Generator" in prof["dialogs"]
    assert validate_profile(prof) == []

    steps = compile_form_fill(
        form,
        {
            "Frequency": 880,
            "Amplitude": 0.5,
            "Waveform": "sine",
            "Normalize": True,
            "Auto Close": True,  # already checked -> skipped
            "action": "OK",
        },
    )
    assert [s["query"] for s in steps] == ["Waveform", "Frequency", "Amplitude", "Normalize", "OK"]
    assert steps[0]["action"] == "set_value" and steps[0]["value"] == "Sine"
    assert steps[1]["action"] == "set_value" and steps[1]["value"] == "880" and steps[1]["automation_id"] == "FreqEdit"
    assert steps[2]["action"] == "set_value" and steps[2]["value"] == "0.5"
    assert steps[3] == {"action": "click_uia", "query": "Normalize", "role": "CheckBox", "automation_id": "NormChk"}
    assert steps[4] == {"action": "click_uia", "query": "OK", "role": "Button", "automation_id": "OkBtn"}

    with pytest.raises(ValueError, match="Unknown dialog field"):
        compile_form_fill(form, {"NoSuchField": 1})
    with pytest.raises(ValueError, match="Invalid option"):
        compile_form_fill(form, {"Waveform": "Triangle"})
    with pytest.raises(ValueError, match="Unknown dialog action button"):
        compile_form_fill(form, {"action": "Explode"})
