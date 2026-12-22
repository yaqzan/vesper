"""Memoir-questions endpoints against a throwaway vault.

    py -3.11 -m pytest backend/tests -q
"""
import importlib
import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

BACKEND = Path(__file__).resolve().parents[1]


@pytest.fixture()
def vault(tmp_path, monkeypatch):
    monkeypatch.setenv("VAULT_RECORDINGS_DIR", str(tmp_path))
    monkeypatch.setenv("RATE_LIMIT_API_PER_MIN", "0")
    monkeypatch.setenv("RATE_LIMIT_TRANSCRIBE_PER_MIN", "0")
    sys.path.insert(0, str(BACKEND))
    main = importlib.reload(importlib.import_module("main"))
    day = tmp_path / "2026-10-09"
    day.mkdir()
    (day / "questions.json").write_text(json.dumps({
        "date": "2026-10-09", "status": "open",
        "questions": [
            {"id": "q1", "topic": "who", "quote": "sam came by", "question": "Who is Sam?",
             "guess": "Samir", "blocking": True, "answer": None},
            {"id": "q2", "topic": "what", "quote": "the thing", "question": "What thing?",
             "guess": None, "blocking": True, "answer": None},
        ]}), encoding="utf-8")
    (tmp_path / "2026-10-01").mkdir()
    (tmp_path / "2026-10-01" / "questions.json").write_text(
        json.dumps({"date": "2026-10-01", "status": "resolved", "questions": []}), encoding="utf-8")
    return main, tmp_path, TestClient(main.app)


def test_text_and_guess_answers_are_written_to_the_vault(vault):
    _, root, client = vault
    assert client.post("/api/questions/2026-10-09/q1/answer", json={"accept_guess": True}).status_code == 200
    r = client.post("/api/questions/2026-10-09/q2/answer", json={"text": " the new desk "})
    assert r.json()["questions"][1]["answer"]["text"] == "the new desk"
    saved = json.loads((root / "2026-10-09" / "questions.json").read_text(encoding="utf-8"))
    assert saved["questions"][0]["answer"]["via"] == "guess"
    assert saved["questions"][1]["answer"]["text"] == "the new desk"
    assert saved["questions"][0]["question"] == "Who is Sam?"  # questions themselves untouched
    assert client.delete("/api/questions/2026-10-09/q2/answer").json()["questions"][1]["answer"] is None


def test_rejects_bad_ids_and_resolved_days(vault):
    _, _, client = vault
    assert client.post("/api/questions/2026-10-09/..%2Fx/answer", json={"text": "x"}).status_code != 200
    assert client.post("/api/questions/2026-10-09/q.1/answer", json={"text": "x"}).status_code == 400
    assert client.post("/api/questions/not-a-date/q1/answer", json={"text": "x"}).status_code == 400
    assert client.post("/api/questions/2026-10-01/q1/answer", json={"text": "x"}).status_code == 409
    assert client.post("/api/questions/2026-10-09/q1/answer", json={"text": "  "}).status_code == 400
