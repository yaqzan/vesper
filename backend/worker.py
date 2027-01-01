"""Vesper transcription worker -- the GPU half, started on demand.

Runs as its own container (`transcriber` in docker-compose.yml). The host-side
waker (ops/windows/waker.ps1) starts it when the API reports recordings
waiting; it loads the model, transcribes everything pending, and exits once the
queue has stayed empty for IDLE_EXIT_SECONDS, freeing the GPU and its RAM.

The vault is the queue: pending means audio with no `.txt` beside it. The API
process picks the finished transcripts up from the vault (`refresh_pending`).

Exit codes: 0 clean, 3 if any recording failed (the waker backs off on non-zero
so a poisoned file can't spin the container up every few seconds). A file that
can't be read as audio MAX_ATTEMPTS times is given up on: see FAILURES_PATH.
"""

import json
import os
import re
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

WHISPER_MODEL = os.getenv("WHISPER_MODEL", "large-v3")
WHISPER_DEVICE = os.getenv("WHISPER_DEVICE", "cuda")
WHISPER_COMPUTE_TYPE = os.getenv("WHISPER_COMPUTE_TYPE", "int8_float32")
WHISPER_INITIAL_PROMPT = os.getenv("WHISPER_INITIAL_PROMPT") or None

VAULT_RECORDINGS_DIR = Path(os.getenv("VAULT_RECORDINGS_DIR", "/vault/recordings"))
AUDIO_SUFFIXES = {".m4a", ".webm", ".mp3", ".wav", ".mp4", ".ogg"}
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

IDLE_EXIT_SECONDS = float(os.getenv("WORKER_IDLE_EXIT_SECONDS", "60"))
POLL_SECONDS = 5
# An upload is copied into the vault in place, so a file still being written is
# visible. Its mtime keeps moving while bytes land; wait until it has settled.
SETTLE_SECONDS = 10

# Recordings that can't be read as audio, so the API can say "couldn't transcribe"
# and stop waking the GPU for them. Keyed by path in the vault; a record only
# counts while the file keeps its size and mtime. Safe to delete: everything in
# it is then tried again. Read by main.py (`load_failures`, `gave_up_on`).
FAILURES_PATH = Path(__file__).resolve().parent / ".transcribe-failures.json"
MAX_ATTEMPTS = 3


def log(msg: str) -> None:
    print(f"[worker] {msg}", flush=True)


def _parse_substitutions(raw: str) -> list[tuple[re.Pattern, str]]:
    """Parse 'Wrong:Right,Also Wrong:Right' into compiled whole-word,
    case-insensitive regexes. Misheard names are the main use case."""
    pairs = []
    for chunk in raw.split(","):
        chunk = chunk.strip()
        if not chunk or ":" not in chunk:
            continue
        wrong, right = chunk.split(":", 1)
        wrong, right = wrong.strip(), right.strip()
        if wrong and right:
            pairs.append((re.compile(rf"\b{re.escape(wrong)}\b", re.IGNORECASE), right))
    return pairs


WHISPER_SUBSTITUTIONS = _parse_substitutions(os.getenv("WHISPER_SUBSTITUTIONS", ""))


class BrokenRecording(Exception):
    """The file itself holds no readable audio; no model or GPU would help."""


def load_failures() -> dict:
    try:
        return json.loads(FAILURES_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def matching_failure(failures: dict, audio: Path) -> dict | None:
    """This file's record, unless the file was replaced since (a re-recorded
    spoken answer keeps its name)."""
    record = failures.get(audio.relative_to(VAULT_RECORDINGS_DIR).as_posix())
    stat = audio.stat()
    if record and record["size"] == stat.st_size and record["mtime"] == stat.st_mtime:
        return record
    return None


def record_failure(audio: Path) -> None:
    failures = load_failures()
    previous = matching_failure(failures, audio)
    attempts = (previous["attempts"] if previous else 0) + 1
    stat = audio.stat()
    failures = {k: v for k, v in failures.items() if (VAULT_RECORDINGS_DIR / k).exists()}
    failures[audio.relative_to(VAULT_RECORDINGS_DIR).as_posix()] = {
        "size": stat.st_size, "mtime": stat.st_mtime, "attempts": attempts,
        "gave_up": attempts >= MAX_ATTEMPTS,
    }
    tmp = FAILURES_PATH.with_name(FAILURES_PATH.name + ".tmp")
    tmp.write_text(json.dumps(failures, indent=2), encoding="utf-8")
    tmp.replace(FAILURES_PATH)


def find_pending() -> list[Path]:
    """Audio files with no transcript beside them, oldest first. Covers each
    day folder and its `answers/` subfolder (spoken answers to the memoir
    parser's questions -- see .claude/docs/questions.md). Leaves out the ones
    already given up on."""
    found: list[tuple[float, Path]] = []
    if not VAULT_RECORDINGS_DIR.is_dir():
        return []
    now = time.time()
    failures = load_failures()
    for day_dir in VAULT_RECORDINGS_DIR.iterdir():
        if not day_dir.is_dir() or not DATE_RE.match(day_dir.name):
            continue
        for folder in (day_dir, day_dir / "answers"):
            if not folder.is_dir():
                continue
            try:
                contents = list(folder.iterdir())
            except OSError:
                continue
            txts = {p.stem for p in contents if p.suffix.lower() == ".txt"}
            for path in contents:
                if path.suffix.lower() not in AUDIO_SUFFIXES or path.stem in txts:
                    continue
                try:
                    mtime = path.stat().st_mtime
                    failure = matching_failure(failures, path)
                except OSError:
                    continue
                if now - mtime < SETTLE_SECONDS:
                    continue
                if failure and failure["gave_up"]:
                    continue
                found.append((mtime, path))
    return [p for _, p in sorted(found)]


model = None


def load_model() -> None:
    global model
    from faster_whisper import WhisperModel

    log(f"Loading '{WHISPER_MODEL}' on {WHISPER_DEVICE} ({WHISPER_COMPUTE_TYPE})...")
    started = time.monotonic()
    model = WhisperModel(
        WHISPER_MODEL, device=WHISPER_DEVICE, compute_type=WHISPER_COMPUTE_TYPE
    )
    log(f"Model loaded in {time.monotonic() - started:.0f}s.")


def read_audio(path: Path):
    """Decode a recording to samples. Raises BrokenRecording only when the file is
    at fault; a vault that can't be read just now is an OSError and is retried."""
    from faster_whisper import decode_audio

    try:
        samples = decode_audio(str(path))
    except (OSError, MemoryError):
        raise
    except Exception as exc:  # noqa: BLE001 -- PyAV raises many types
        raise BrokenRecording(str(exc)) from exc
    if not samples.size:
        raise BrokenRecording("no audio in the file")
    return samples


def transcribe_file(samples) -> str:
    segments, _info = model.transcribe(
        samples,
        vad_filter=True,
        language="en",
        beam_size=5,
        initial_prompt=WHISPER_INITIAL_PROMPT,
        # Stop repetition loops ("I'm sorry, I'm sorry, ..."). Feeding each
        # window's text into the next let one stuck window poison the rest,
        # and the silence threshold drops text invented over long pauses.
        # See .claude/docs/transcription.md "Repetition loops".
        condition_on_previous_text=False,
        word_timestamps=True,
        hallucination_silence_threshold=2,
    )
    text = " ".join(segment.text.strip() for segment in segments).strip()
    for pattern, replacement in WHISPER_SUBSTITUTIONS:
        text = pattern.sub(replacement, text)
    return text


def write_transcript(audio: Path, text: str) -> bool:
    """Write the .txt beside the audio, atomically (the API reads it the moment
    it exists). False if the recording was deleted while we worked on it."""
    if not audio.exists():
        log(f"{audio.name} was deleted mid-transcription; dropping result.")
        return False
    final = audio.with_suffix(".txt")
    tmp = audio.with_name(audio.stem + ".txt.tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(final)
    return True


def main() -> int:
    failed: set[Path] = set()
    idle_since: float | None = None

    while True:
        pending = [p for p in find_pending() if p not in failed]
        if pending:
            idle_since = None
            for audio in pending:
                try:
                    started = time.monotonic()
                    samples = read_audio(audio)
                    if model is None:
                        try:
                            load_model()
                        except Exception as exc:  # noqa: BLE001
                            log(f"Model failed to load: {exc}")
                            return 3
                    text = transcribe_file(samples)
                    if write_transcript(audio, text):
                        log(f"{audio.parent.name}/{audio.stem}: {len(text.split())} words "
                            f"in {time.monotonic() - started:.0f}s")
                except BrokenRecording as exc:
                    log(f"UNREADABLE {audio.parent.name}/{audio.stem}: {exc}")
                    failed.add(audio)
                    try:
                        record_failure(audio)
                    except OSError as err:  # deleted meanwhile, or the json is locked
                        log(f"Could not note the failure: {err}")
                except Exception as exc:  # noqa: BLE001
                    # Not the file's fault as far as we know (GPU, vault): leave it
                    # pending (audio is safe) but don't retry it this run.
                    log(f"FAILED {audio.parent.name}/{audio.stem}: {exc}")
                    failed.add(audio)
            continue  # rescan straight away: more may have arrived meanwhile

        if idle_since is None:
            idle_since = time.monotonic()
        elif time.monotonic() - idle_since >= IDLE_EXIT_SECONDS:
            log("Queue empty; exiting to free the GPU.")
            return 3 if failed else 0
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    sys.exit(main())
