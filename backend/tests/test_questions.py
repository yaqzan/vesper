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
AUDIO = b"x" * 2048  # big enough not to be refused as empty


@pytest.fixture()
def vault(tmp_path, monkeypatch):
    monkeypatch.setenv("VAULT_RECORDINGS_DIR", str(tmp_path))
    monkeypatch.setenv("RATE_LIMIT_API_PER_MIN", "0")
    monkeypatch.setenv("RATE_LIMIT_TRANSCRIBE_PER_MIN", "0")
    sys.path.insert(0, str(BACKEND))
    main = importlib.reload(importlib.import_module("main"))
    # Finishing a transcript saves this file; never the live one.
    monkeypatch.setattr(main, "DURATION_CACHE_PATH", tmp_path / ".durations.json")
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
    return main, tmp_path, TestClient(main.app, base_url="http://127.0.0.1:8000")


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


def test_an_upload_cannot_leave_the_journal(vault):
    """`local_date` becomes a folder name: `../escape` made a folder outside the journal, and an
    impossible day would stop the next start. Neither may write anything."""
    _, root, client = vault
    before = sorted(root.parent.rglob("*"))
    for bad in ("../escape", "..", "2026-10-09/../../escape", "2026-02-30", "2026-1-5", "20261009"):
        r = client.post("/api/transcribe", data={"local_date": bad}, files={"audio": ("a.webm", AUDIO)})
        assert r.status_code == 400, bad
    assert sorted(root.parent.rglob("*")) == before
    r = client.post("/api/transcribe", data={"local_date": "2026-10-09"}, files={"audio": ("a.webm", AUDIO)})
    assert r.status_code == 200 and len(list((root / "2026-10-09").glob("*.webm"))) == 1


def test_a_public_address_gets_nothing(vault):
    """The app has no login, so only this PC and the tailnet may reach it: a stray tunnel or
    proxy route must not publish the journal."""
    _, _, client = vault
    for host in ("vesper.example.com", "ts.net.example.com"):
        for path in ("/api/transcripts", "/health", "/"):
            assert client.get(path, headers={"Host": host}).status_code == 400, (host, path)
        assert client.post("/api/reindex", headers={"Host": host}).status_code == 400
    for host in ("127.0.0.1:8000", "localhost:8000", "vesper.tail0.ts.net"):
        assert client.get("/api/transcripts", headers={"Host": host}).status_code == 200, host


def test_another_website_cannot_change_the_journal(vault):
    """Security, 2026-12-27: any page open on this PC or a tailnet device could post a recording."""
    _, root, client = vault

    def upload(origin, host="vesper.tail0.ts.net"):
        headers = {"Host": host, **({"Origin": origin} if origin else {})}
        return client.post("/api/transcribe", files={"audio": ("a.webm", AUDIO, "audio/webm")},
                           headers=headers).status_code

    for origin in ("https://evil.example", "null", "https://evil.tail1.ts.net", "http://localhost:3000"):
        assert upload(origin) == 403, origin
    assert not list(root.rglob("*.webm"))
    for origin, host in ((None, "127.0.0.1:8000"), ("http://127.0.0.1:8000", "127.0.0.1:8000"),
                         ("http://localhost:8000", "localhost:8000"),
                         ("https://vesper.tail0.ts.net", "vesper.tail0.ts.net")):
        assert upload(origin, host) == 200, origin
