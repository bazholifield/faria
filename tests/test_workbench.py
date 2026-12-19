"""The persona workbench (tutor/workbench.py), without calling the API.

What matters most: an unsaved draft replaces only the persona block, so a reply to a draft
differs from a real session in character alone, never in method or learner profile.
"""
import io
import json

from faria.config import Settings
from faria.db.connection import connect
from faria.db.migrate import apply_migrations
from faria.tutor import workbench
from faria.tutor.prompts import personas


def _settings_on_a_fresh_db(tmp_path, monkeypatch):
    c = connect(tmp_path / "faria.db")
    apply_migrations(c)
    c.close()
    monkeypatch.setattr(workbench, "load_settings", lambda: Settings(data_dir=tmp_path))


def test_a_draft_replaces_only_the_persona_block(tmp_path, monkeypatch):
    _settings_on_a_fresh_db(tmp_path, monkeypatch)
    assert "gruff" in personas()

    saved = workbench._system({"language": "es", "persona": "gruff"})
    draft = workbench._system({"language": "es", "persona": "gruff", "persona_text": "  You are a test persona.  "})

    assert saved.startswith(personas()["gruff"].strip()[:60])
    assert draft.startswith("You are a test persona.\n\n")
    assert saved.endswith(draft[len("You are a test persona."):])  # everything after the persona is the same


def test_an_empty_draft_means_the_saved_persona(tmp_path, monkeypatch):
    _settings_on_a_fresh_db(tmp_path, monkeypatch)
    saved = workbench._system({"language": "es", "persona": "gruff"})
    assert workbench._system({"language": "es", "persona": "gruff", "persona_text": None}) == saved
    assert workbench._system({"language": "es", "persona": "gruff", "persona_text": "   "}) == saved


def test_a_bad_request_answers_with_an_error_not_a_crash(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO('{"op": "nope"}'))
    assert workbench.main() == 0
    assert "unknown op" in json.loads(capsys.readouterr().out)["error"]

    monkeypatch.setattr("sys.stdin", io.StringIO('{"op": "revise", "persona": "gruff", "persona_text": "x", "feedback": []}'))
    workbench.main()
    assert "rate a few replies first" in json.loads(capsys.readouterr().out)["error"]
