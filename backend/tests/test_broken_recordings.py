"""A recording with no audio in it (2026-09-20: a 5-byte file counted as uploaded, so the phone
deleted its copy, and the GPU was then woken for it every 10 minutes)."""
import importlib

import pytest

from test_questions import AUDIO, vault  # noqa: F401 -- fixture


@pytest.fixture()
def both(vault, tmp_path_factory, monkeypatch):  # noqa: F811
    """The API and the worker on one throwaway vault, the worker's decoder and model faked."""
    main, root, client = vault
    worker = importlib.reload(importlib.import_module("worker"))
    record = tmp_path_factory.mktemp("state") / "failures.json"
    monkeypatch.setattr(main, "FAILURES_PATH", record)
    monkeypatch.setattr(worker, "FAILURES_PATH", record)
    monkeypatch.setattr(worker, "IDLE_EXIT_SECONDS", 0)
    monkeypatch.setattr(worker, "POLL_SECONDS", 0)
    monkeypatch.setattr(worker, "SETTLE_SECONDS", -1)
    monkeypatch.setattr(worker, "load_model", lambda: setattr(worker, "model", object()))
    monkeypatch.setattr(worker, "transcribe_file", lambda samples: "hello")

    def read_audio(path):
        if path.read_bytes().startswith(b"bad"):
            raise worker.BrokenRecording("invalid data")
        return [0.0]
    monkeypatch.setattr(worker, "read_audio", read_audio)
    return main, worker, root, client


def test_an_empty_upload_is_refused_and_replaces_nothing(vault):  # noqa: F811
    """The phone deletes its copy after any accepted upload, so an empty one must be refused."""
    _, root, client = vault
    voice = "/api/questions/2026-10-09/q1/voice"
    assert client.post(voice, files={"audio": ("a.webm", AUDIO)}).status_code == 200
    before = sorted(root.rglob("*"))
    for path in ("/api/transcribe", voice):
        assert client.post(path, files={"audio": ("a.webm", b"\x1aE\xdf\xa3\x01")}).status_code == 400
    assert sorted(root.rglob("*")) == before


def test_an_unreadable_recording_stops_waking_the_gpu_and_says_so(both):
    """After three tries it leaves the queue and shows as failed; the audio is never deleted."""
    _, worker, root, client = both
    bad = b"bad" + AUDIO
    client.post("/api/transcribe", data={"local_date": "2026-10-09"}, files={"audio": ("a.webm", bad)})
    client.post("/api/questions/2026-10-09/q1/voice", files={"audio": ("a.webm", bad)})
    for _ in range(3):
        assert client.get("/api/queue").json() == {"pending": 2}
        assert client.get("/api/transcripts").json()[0]["failed"] is False
        assert worker.main() == 3
    assert client.get("/api/queue").json() == {"pending": 0}
    assert worker.main() == 0
    entry = client.get("/api/transcripts").json()[0]
    assert entry["failed"] is True and entry["transcript"] is None
    answer = client.get("/api/questions").json()[0]["questions"][0]["answer"]
    assert answer["failed"] is True and answer["pending"] is False
    assert len(list(root.rglob("*.webm"))) == 2

    # Answering again reuses the file name and must be transcribed like any other.
    client.post("/api/questions/2026-10-09/q1/voice", files={"audio": ("a.webm", AUDIO)})
    assert client.get("/api/queue").json() == {"pending": 1}
    assert worker.main() == 0
    assert client.get("/api/questions").json()[0]["questions"][0]["answer"]["text"] == "hello"


def test_a_gpu_or_model_problem_never_gives_up_on_a_recording(both, monkeypatch):
    """A good recording must still be transcribed once the GPU works again."""
    _, worker, _, client = both
    client.post("/api/transcribe", data={"local_date": "2026-10-09"}, files={"audio": ("a.webm", AUDIO)})

    def broken(*_):
        raise RuntimeError("CUDA out of memory")
    for name in ("load_model", "transcribe_file"):
        with monkeypatch.context() as m:
            m.setattr(worker, name, broken)
            for _ in range(4):
                assert worker.main() == 3
        assert client.get("/api/queue").json() == {"pending": 1}
    assert worker.main() == 0
    assert client.get("/api/transcripts").json()[0]["transcript"] == "hello"
