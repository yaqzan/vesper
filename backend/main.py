"""Vesper backend — FastAPI transcription server.

The Obsidian vault is the single source of truth. Every entry is a pair of
files in `<vault>/<date>/`:

    NN - H.MMpm.txt     the transcript   (the data)
    NN - H.MMpm.m4a     the audio        (the data)

There is no database. On startup the vault is scanned into an in-memory index
that the read endpoints answer from; writes go to the vault first and update
the index after. Delete the index and nothing is lost — it is rebuilt from the
files. See .claude/docs/vault.md.

This process only receives uploads and serves reads. Transcription happens in
`backend/worker.py`, a separate GPU container the host starts on demand (see
.claude/docs/transcription.md); the vault is the hand-off between the two.

Also serves the compiled PWA as static files. Single origin: this one server
(port 8000) serves both the API and the app.
"""

import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Literal
from pathlib import Path
from zoneinfo import ZoneInfo

import aiofiles
from dotenv import load_dotenv
from fastapi import (
    Depends,
    FastAPI,
    Form,
    HTTPException,
    Request,
    UploadFile,
)
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

load_dotenv()

# --- Configuration -----------------------------------------------------------

MAX_UPLOAD_MB = float(os.getenv("MAX_UPLOAD_MB", "50"))
RATE_LIMIT_API_PER_MIN = int(os.getenv("RATE_LIMIT_API_PER_MIN", "300"))
RATE_LIMIT_TRANSCRIBE_PER_MIN = int(os.getenv("RATE_LIMIT_TRANSCRIBE_PER_MIN", "20"))
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024 if MAX_UPLOAD_MB > 0 else float("inf")  # 0 = no limit
# A webm header alone is ~500 bytes and the shortest real recording is ~14 KB, so
# nothing under this holds speech. Refusing it makes the phone keep its copy.
MIN_UPLOAD_BYTES = 1024

BACKEND_DIR = Path(__file__).resolve().parent
FRONTEND_DIST = (BACKEND_DIR.parent / "frontend" / "dist").resolve()

# The vault. Everything lives here; without it there is nothing to serve.
VAULT_RECORDINGS_DIR = Path(os.getenv("VAULT_RECORDINGS_DIR", "/vault/recordings"))
# Filenames carry local wall-clock time ("6.58pm") while timestamps are handled
# in UTC, so the vault's timezone has to be explicit.
VAULT_TZ = ZoneInfo(os.getenv("VAULT_TZ", "America/Toronto"))

# Purely derived: audio durations are expensive to probe and never change for a
# given file, so they're memoised across restarts. Safe to delete at any time.
DURATION_CACHE_PATH = BACKEND_DIR / ".duration-cache.json"
# Written by the worker: recordings it couldn't read as audio (see worker.py).
FAILURES_PATH = BACKEND_DIR / ".transcribe-failures.json"

AUDIO_SUFFIXES = {".m4a", ".webm", ".mp3", ".wav", ".mp4", ".ogg"}
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
INDEX_RE = re.compile(r"^(\d{2})\s*-\s*")
CLOCK_RE = re.compile(r"^(\d{1,2})\.(\d{2})\s*(am|pm)\b", re.IGNORECASE)

# A recording made before this hour belongs to the previous journal day (the
# app's own rule — JOURNAL_DAY_START_HOUR in frontend/src/lib/format.js). The
# folder name is already the journal date, so an early-hours clock time means
# the real calendar moment falls on the NEXT day.
JOURNAL_DAY_START_HOUR = 7
# Stems with no clock at all (a few hand-titled files) sit at midday, ordered
# by their index — obviously round rather than faking a precision the filename
# never had.
SYNTHETIC_HOUR = 12


# --- Request models ----------------------------------------------------------

class TranscriptEdit(BaseModel):
    # Generous ceiling: an hour of speech is well under 100k characters, and the
    # cap only exists so a runaway client can't push arbitrary bulk at us.
    transcript: str = Field(max_length=200_000)


class QuestionAnswer(BaseModel):
    """A typed answer, "the parser's guess is right" (accept_guess), "look again
    with more context" (unsure), or "the question is mistaken" (wrong, text =
    optional note the re-read weighs as evidence)."""
    text: str | None = Field(default=None, max_length=5_000)
    accept_guess: bool = False
    unsure: bool = False
    wrong: bool = False


class AdditionDecision(BaseModel):
    """What to do with a proposed Reading List title / Food place: add it (optionally
    renamed or retyped), skip it, or say it is a note that already exists (link)."""
    via: Literal["add", "skip", "link"]
    name: str | None = Field(default=None, max_length=200)
    type: str | None = Field(default=None, max_length=40)
    rating: float | None = Field(default=None, ge=0.5, le=5)


# --- Rate limiting -----------------------------------------------------------

class RateLimiter:
    """Tiny in-memory sliding-window limiter, keyed per client IP."""

    def __init__(self, max_events: int, window_seconds: float = 60.0):
        self.max = max_events
        self.window = window_seconds
        self._hits: dict[str, deque] = {}
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        if self.max <= 0:
            return True
        now = time.monotonic()
        cutoff = now - self.window
        with self._lock:
            dq = self._hits.get(key)
            if dq is None:
                dq = deque()
                self._hits[key] = dq
            while dq and dq[0] < cutoff:
                dq.popleft()
            if len(dq) >= self.max:
                return False
            dq.append(now)
            return True


api_limiter = RateLimiter(RATE_LIMIT_API_PER_MIN)
transcribe_limiter = RateLimiter(RATE_LIMIT_TRANSCRIBE_PER_MIN)


def get_client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


# --- The index ---------------------------------------------------------------

@dataclass
class Entry:
    """One vault recording, as the API sees it. `transcript is None` means the
    audio is there but the .txt isn't yet — i.e. still transcribing, or given up
    on if `failed`."""

    id: str
    date: str
    stem: str
    created_at: str
    transcript: str | None = None
    word_count: int | None = None
    duration_seconds: float | None = None
    audio_name: str | None = None
    failed: bool = False

    def public(self) -> dict:
        return {
            "id": self.id,
            "date": self.date,
            "created_at": self.created_at,
            "transcript": self.transcript,
            "word_count": self.word_count,
            "duration_seconds": self.duration_seconds,
            "failed": self.failed and self.transcript is None,
        }


@dataclass
class Index:
    entries: dict[str, Entry] = field(default_factory=dict)
    lock: threading.RLock = field(default_factory=threading.RLock)

    def sorted(self) -> list[Entry]:
        with self.lock:
            return sorted(
                self.entries.values(), key=lambda e: e.created_at, reverse=True
            )


index = Index()


def entry_id(date: str, stem: str) -> str:
    """Identity is the file's place in the vault, hashed to something
    URL-safe. Deterministic, so it survives a rebuild — no id needs storing."""
    return hashlib.sha1(f"{date}/{stem}".encode("utf-8")).hexdigest()[:16]


def parse_created_at(date: str, stem: str) -> str:
    """UTC timestamp for a `NN - H.MMpm - Title` stem in a `<date>` folder."""
    index_match = INDEX_RE.match(stem)
    slot = int(index_match.group(1)) if index_match else 0
    rest = stem[index_match.end():] if index_match else stem

    clock = CLOCK_RE.match(rest)
    if clock:
        hour12, minute, meridiem = int(clock.group(1)), int(clock.group(2)), clock.group(3)
        hour = hour12 % 12 + (12 if meridiem.lower() == "pm" else 0)
    else:
        hour, minute = SYNTHETIC_HOUR, slot

    day = datetime.strptime(date, "%Y-%m-%d")
    if hour < JOURNAL_DAY_START_HOUR:
        day += timedelta(days=1)
    return day.replace(hour=hour, minute=minute, tzinfo=VAULT_TZ).astimezone(
        timezone.utc
    ).isoformat()


def is_real_date(text: str) -> bool:
    """A real YYYY-MM-DD day. It becomes a folder name, so `../x` must not pass, nor
    2026-02-30: parse_created_at can't read that back and the next start would fail."""
    try:
        return datetime.strptime(text, "%Y-%m-%d").date().isoformat() == text
    except ValueError:
        return False


# --- Duration cache ----------------------------------------------------------

_duration_cache: dict[str, dict] = {}
_duration_lock = threading.Lock()


def load_duration_cache() -> None:
    global _duration_cache
    try:
        _duration_cache = json.loads(DURATION_CACHE_PATH.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — a missing or corrupt cache just rebuilds
        _duration_cache = {}


def save_duration_cache() -> None:
    try:
        with _duration_lock:
            payload = json.dumps(_duration_cache)
        DURATION_CACHE_PATH.write_text(payload, encoding="utf-8")
    except OSError as exc:
        print(f"[vesper] WARNING: could not write duration cache: {exc}", flush=True)


def cached_duration(key: str, audio: Path) -> float | None:
    """Cached probe, invalidated on mtime/size so a replaced file re-probes."""
    try:
        stat = audio.stat()
    except OSError:
        return None
    with _duration_lock:
        hit = _duration_cache.get(key)
        if hit and hit.get("mtime") == stat.st_mtime and hit.get("size") == stat.st_size:
            return hit.get("duration")
    return None


_FFMPEG_TIME_RE = re.compile(r"time=(\d+):(\d+):(\d+\.\d+)")


def probe_duration(audio: Path) -> float | None:
    """Audio duration, cheaply if possible.

    `MediaRecorder` webm files — everything the PWA records — carry no duration
    in their container header, so the fast metadata read returns nothing for
    them and we fall back to decoding the file and reading the final timestamp.
    That costs ~1.5s for a four-minute recording, so it runs in the background
    backfill and once per finished transcript in `refresh_pending`.
    """
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format",
             str(audio)],
            capture_output=True, text=True, timeout=30, check=True,
        )
        return float(json.loads(out.stdout)["format"]["duration"])
    except Exception:  # noqa: BLE001 — fall through to the decode
        pass

    try:
        out = subprocess.run(
            ["ffmpeg", "-i", str(audio), "-f", "null", "-"],
            capture_output=True, text=True, timeout=300,
        )
        stamps = _FFMPEG_TIME_RE.findall(out.stderr)
        if not stamps:
            return None
        hours, minutes, seconds = stamps[-1]
        return int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    except Exception:  # noqa: BLE001 — a duration is nice to have, not required
        return None


def remember_duration(key: str, audio: Path, duration: float | None) -> None:
    try:
        stat = audio.stat()
    except OSError:
        return
    with _duration_lock:
        _duration_cache[key] = {
            "mtime": stat.st_mtime, "size": stat.st_size, "duration": duration,
        }


# --- Scanning ----------------------------------------------------------------

def read_entry(date: str, stem: str, txt: Path | None, audio: Path | None) -> Entry:
    text = None
    if txt is not None:
        try:
            text = txt.read_text(encoding="utf-8", errors="replace").strip()
        except OSError as exc:
            print(f"[vesper] WARNING: unreadable {date}/{stem}.txt: {exc}", flush=True)
    key = f"{date}/{stem}"
    return Entry(
        id=entry_id(date, stem),
        date=date,
        stem=stem,
        created_at=parse_created_at(date, stem),
        transcript=text,
        word_count=len(text.split()) if text else (None if text is None else 0),
        duration_seconds=cached_duration(key, audio) if audio else None,
        audio_name=audio.name if audio else None,
    )


def scan_vault() -> dict[str, Entry]:
    """Rebuild the whole index from the vault. ~1s for a few hundred entries;
    only ever run at startup, so it's off the request path."""
    found: dict[str, Entry] = {}
    if not VAULT_RECORDINGS_DIR.is_dir():
        print(f"[vesper] WARNING: vault missing at {VAULT_RECORDINGS_DIR}", flush=True)
        return found

    for day_dir in VAULT_RECORDINGS_DIR.iterdir():
        if not day_dir.is_dir() or not DATE_RE.match(day_dir.name):
            continue
        # Group a day's files by stem. The `<date>.md` memoir notes and any
        # other stray files are simply not audio or transcripts, so they never
        # produce an entry.
        txts: dict[str, Path] = {}
        audios: dict[str, Path] = {}
        try:
            contents = list(day_dir.iterdir())
        except OSError as exc:
            print(f"[vesper] WARNING: unreadable folder {day_dir.name}: {exc}", flush=True)
            continue
        for path in contents:
            suffix = path.suffix.lower()
            if suffix == ".txt":
                txts[path.stem] = path
            elif suffix in AUDIO_SUFFIXES:
                audios[path.stem] = path

        for stem in set(txts) | set(audios):
            entry = read_entry(day_dir.name, stem, txts.get(stem), audios.get(stem))
            found[entry.id] = entry
    return found


def rebuild_index() -> int:
    started = time.monotonic()
    found = scan_vault()
    with index.lock:
        index.entries = found
    elapsed = (time.monotonic() - started) * 1000
    print(f"[vesper] Indexed {len(found)} entries from the vault in {elapsed:.0f}ms",
          flush=True)
    return len(found)


def backfill_durations() -> None:
    """Probe any audio whose duration isn't cached, updating entries in place.

    Runs after the index is already serving: durations are cosmetic, and
    ffprobe over a few hundred files is far too slow to sit in front of the
    first request.
    """
    pending = [e for e in index.sorted() if e.audio_name and e.duration_seconds is None]
    if not pending:
        return
    print(f"[vesper] Probing durations for {len(pending)} recording(s)...", flush=True)
    for entry in pending:
        audio = VAULT_RECORDINGS_DIR / entry.date / entry.audio_name
        duration = probe_duration(audio)
        remember_duration(f"{entry.date}/{entry.stem}", audio, duration)
        with index.lock:
            live = index.entries.get(entry.id)
            if live is not None:
                live.duration_seconds = duration
    save_duration_cache()
    print("[vesper] Duration probing complete.", flush=True)


# --- Writing into the vault --------------------------------------------------

# Slot allocation reads the folder then writes into it; two uploads landing
# together would otherwise both pick the same NN.
_slot_lock = threading.Lock()


def next_stem(day_dir: Path, when: datetime) -> str:
    """`NN - H.MMpm`, continuing the day folder's existing numbering. No title:
    Vesper has no titling step, and inventing one would need an AI pass that
    can't run at upload time."""
    highest = 0
    if day_dir.is_dir():
        for existing in day_dir.iterdir():
            match = INDEX_RE.match(existing.name)
            if match:
                highest = max(highest, int(match.group(1)))
    local = when.astimezone(VAULT_TZ)
    clock = f"{local.hour % 12 or 12}.{local.minute:02d}{'am' if local.hour < 12 else 'pm'}"
    return f"{highest + 1:02d} - {clock}"


def load_failures() -> dict:
    try:
        return json.loads(FAILURES_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def gave_up_on(failures: dict, audio: Path) -> bool:
    """Has the worker stopped trying this file? A replaced file (other size or
    mtime) starts afresh. Same rule as `matching_failure` in worker.py."""
    record = failures.get(audio.relative_to(VAULT_RECORDINGS_DIR).as_posix())
    if not record or not record["gave_up"]:
        return False
    try:
        stat = audio.stat()
    except OSError:
        return False
    return record["size"] == stat.st_size and record["mtime"] == stat.st_mtime


def refresh_pending() -> int:
    """Pick up transcripts the worker has written since the index last looked.

    The worker is another process, so the index can't learn of its writes
    directly; instead each still-pending entry is checked against the vault
    (one stat each, and only pending ones). Returns how many are still waiting,
    not counting recordings the worker has given up on.
    """
    with index.lock:
        waiting = [e for e in index.entries.values()
                   if e.audio_name and e.transcript is None]
    still = 0
    finished = False
    failures = load_failures() if waiting else {}
    for entry in waiting:
        day_dir = VAULT_RECORDINGS_DIR / entry.date
        txt = day_dir / f"{entry.stem}.txt"
        if not txt.is_file():
            entry.failed = gave_up_on(failures, day_dir / entry.audio_name)
            still += not entry.failed
            continue
        try:
            text = txt.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            still += 1
            continue
        audio = day_dir / entry.audio_name
        duration = probe_duration(audio)
        remember_duration(f"{entry.date}/{entry.stem}", audio, duration)
        with index.lock:
            live = index.entries.get(entry.id)
            if live is not None and live.transcript is None:
                live.transcript = text
                live.word_count = len(text.split())
                live.duration_seconds = duration
        finished = True
    if finished:
        save_duration_cache()
    return still


# --- App / lifecycle ---------------------------------------------------------

app = FastAPI(title="Vesper")

# There is no login: only this PC and its tailnet may reach the app. Anything that forwards
# another name here (a tunnel, a reverse proxy) is refused. A proxy that rewrites
# Host to localhost still gets in, so this is a safety net, not a lock.
app.add_middleware(TrustedHostMiddleware,
                   allowed_hosts=["127.0.0.1", "localhost", "*.ts.net"])


@app.on_event("startup")
async def on_startup() -> None:
    load_duration_cache()
    rebuild_index()
    asyncio.create_task(run_in_threadpool(backfill_durations))


@app.middleware("http")
async def global_api_rate_limit(request: Request, call_next):
    if request.url.path.startswith("/api/"):
        if not api_limiter.allow(get_client_ip(request)):
            return JSONResponse(
                {"detail": "Too many requests — slow down a moment."},
                status_code=429,
            )
    return await call_next(request)


# The Host check says which address a request was sent to, not which website sent it. Browsers
# name that site in `Origin` on every write and a page can't alter it; scripts send none.
# Comparing with Host is safe only because Host is limited to our own names above.
@app.middleware("http")
async def refuse_other_websites(request: Request, call_next):
    origin = request.headers.get("origin")
    host = request.headers.get("host")
    if (request.method not in ("GET", "HEAD", "OPTIONS") and origin is not None
            and origin not in (f"http://{host}", f"https://{host}")):
        return JSONResponse(
            {"detail": "Refused: this change came from a page on another website."},
            status_code=403,
        )
    return await call_next(request)


def transcribe_rate_limit(request: Request) -> None:
    if not transcribe_limiter.allow(get_client_ip(request)):
        raise HTTPException(
            status_code=429,
            detail="Transcription rate limit reached — try again shortly.",
        )


def refuse_if_empty(size: int) -> None:
    if size < MIN_UPLOAD_BYTES:
        raise HTTPException(status_code=400, detail="The recording is empty: no audio in it.")


# --- Endpoints ---------------------------------------------------------------

@app.get("/health")
def health():
    with index.lock:
        count = len(index.entries)
    return {
        "status": "ok",
        "entries": count,
        "vault": VAULT_RECORDINGS_DIR.is_dir(),
    }


@app.get("/api/queue")
def queue():
    """How many recordings are waiting for a transcript. The host-side waker
    polls this to decide whether the GPU worker needs to be running. Spoken
    answers to memoir questions count too: the same worker transcribes them."""
    return {"pending": refresh_pending() + pending_voice_answers()}


@app.post("/api/reindex")
def reindex():
    """Re-read the vault. The index only refreshes at startup, so this is the
    way to pick up transcripts edited directly in Obsidian without a restart."""
    return {"entries": rebuild_index()}


@app.post(
    "/api/transcribe",
    dependencies=[Depends(transcribe_rate_limit)],
)
async def transcribe(
    audio: UploadFile,
    local_date: str | None = Form(default=None),
):
    if not VAULT_RECORDINGS_DIR.is_dir():
        raise HTTPException(
            status_code=503,
            detail="Vault unavailable — recordings have nowhere to go.",
        )

    if local_date and not is_real_date(local_date):
        raise HTTPException(status_code=400, detail="local_date must be YYYY-MM-DD")

    suffix = Path(audio.filename or "audio").suffix or ".bin"
    now = datetime.now(timezone.utc)
    date = local_date or now.astimezone(VAULT_TZ).strftime("%Y-%m-%d")

    # Stage outside the vault so a rejected upload never leaves a partial file
    # where the memoir pipeline (or the next scan) would see it.
    fd, tmp_name = tempfile.mkstemp(suffix=suffix)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        total = 0
        async with aiofiles.open(tmp_path, "wb") as out:
            while chunk := await audio.read(1024 * 1024):
                total += len(chunk)
                if total > MAX_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=f"Recording exceeds the {MAX_UPLOAD_MB:g} MB limit.",
                    )
                await out.write(chunk)
        refuse_if_empty(total)

        day_dir = VAULT_RECORDINGS_DIR / date
        with _slot_lock:
            day_dir.mkdir(parents=True, exist_ok=True)
            stem = next_stem(day_dir, now)
            shutil.move(str(tmp_path), day_dir / f"{stem}{suffix}")
    except HTTPException:
        tmp_path.unlink(missing_ok=True)
        raise
    except OSError as exc:
        tmp_path.unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail=f"Could not save recording: {exc}")

    entry = Entry(
        id=entry_id(date, stem),
        date=date,
        stem=stem,
        created_at=parse_created_at(date, stem),
        audio_name=f"{stem}{suffix}",
    )
    with index.lock:
        index.entries[entry.id] = entry

    return entry.public()


@app.get("/api/transcripts")
def list_transcripts(date: str | None = None):
    refresh_pending()
    entries = index.sorted()
    if date:
        entries = [e for e in entries if e.date == date]
    return [e.public() for e in entries]


@app.get("/api/calendar")
def calendar():
    counts: dict[str, int] = {}
    for entry in index.sorted():
        counts[entry.date] = counts.get(entry.date, 0) + 1
    return [
        {"date": date, "count": count}
        for date, count in sorted(counts.items(), reverse=True)
    ]


@app.patch("/api/transcripts/{key}")
def update_transcript(key: str, payload: TranscriptEdit):
    """Replace an entry's transcript — hand corrections to what Whisper heard.
    Writes straight to the vault file, which is the entry."""
    with index.lock:
        entry = index.entries.get(key)
        if entry is None:
            raise HTTPException(status_code=404, detail="Not found")
        date, stem = entry.date, entry.stem

    text = payload.transcript.strip()
    try:
        (VAULT_RECORDINGS_DIR / date / f"{stem}.txt").write_text(text, encoding="utf-8")
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Could not save to vault: {exc}")

    with index.lock:
        live = index.entries.get(key)
        if live is not None:
            live.transcript = text
            live.word_count = len(text.split()) if text else 0
    return {"id": key, "transcript": text, "word_count": len(text.split()) if text else 0}


@app.delete("/api/transcripts/{key}")
def delete_transcript(key: str):
    """Delete the entry's files from the vault.

    The vault is the only copy now, so this really does destroy the recording
    and its transcript — there is no second store to fall back on. The client
    confirms before calling.
    """
    with index.lock:
        entry = index.entries.get(key)
        if entry is None:
            raise HTTPException(status_code=404, detail="Not found")
        date, stem = entry.date, entry.stem

    day_dir = VAULT_RECORDINGS_DIR / date
    removed = []
    if day_dir.is_dir():
        for path in day_dir.iterdir():
            if path.stem == stem and (
                path.suffix.lower() == ".txt" or path.suffix.lower() in AUDIO_SUFFIXES
            ):
                try:
                    path.unlink()
                    removed.append(path.name)
                except OSError as exc:
                    raise HTTPException(
                        status_code=500, detail=f"Could not delete {path.name}: {exc}"
                    )

    with index.lock:
        index.entries.pop(key, None)
    print(f"[vesper] Deleted {date}/{stem} ({len(removed)} file(s))", flush=True)
    return JSONResponse({"deleted": key, "files": removed})


# --- Memoir questions --------------------------------------------------------
#
# The memoir pipeline (outside this repo) writes `<date>/questions.json` when it
# isn't sure about something in a day and holds that day back. The app shows the
# open questions; the answers go into the same file (typed) or into
# `<date>/answers/<qid>.<audio>` (spoken, transcribed by the worker into
# `<qid>.txt`). The pipeline's next run picks the answered days up. Vesper never
# changes a question, only its `answer`. See .claude/docs/questions.md.

QUESTIONS_NAME = "questions.json"
ANSWERS_DIR = "answers"
QID_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
_questions_lock = threading.Lock()


def _questions_file(date: str) -> Path:
    if not DATE_RE.match(date):
        raise HTTPException(status_code=400, detail="Bad date")
    return VAULT_RECORDINGS_DIR / date / QUESTIONS_NAME


def _read_questions(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_questions(path: Path, data: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def _voice_text(day_dir: Path, answer: dict) -> str | None:
    """The transcript of a spoken answer, or None while it's still transcribing."""
    audio = answer.get("audio")
    if not audio:
        return None
    txt = (day_dir / audio).with_suffix(".txt")
    try:
        return txt.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


def _public_day(date: str, data: dict) -> dict:
    day_dir = VAULT_RECORDINGS_DIR / date
    failures = load_failures()
    out = []
    for q in data.get("questions", []):
        answer = q.get("answer")
        shown = None
        if answer:
            text = answer.get("text")
            if answer.get("via") == "voice" and not text:
                text = _voice_text(day_dir, answer)
            waiting = answer.get("via") == "voice" and text is None
            failed = bool(waiting and answer.get("audio")
                          and gave_up_on(failures, day_dir / answer["audio"]))
            shown = {"via": answer.get("via"), "text": text,
                     "pending": waiting and not failed, "failed": failed}
        out.append({
            "id": q.get("id"), "topic": q.get("topic"), "quote": q.get("quote"),
            "question": q.get("question"), "guess": q.get("guess"),
            "why": q.get("why"), "round": q.get("round", 1),
            "blocking": bool(q.get("blocking", True)), "answer": shown,
        })
    return {"date": date, "status": data.get("status", "open"), "questions": out}


def pending_voice_answers() -> int:
    """Spoken answers with no transcript yet (wakes the worker via /api/queue),
    leaving out the ones the worker has given up on."""
    if not VAULT_RECORDINGS_DIR.is_dir():
        return 0
    count = 0
    failures = load_failures()
    for folder in VAULT_RECORDINGS_DIR.glob(f"*/{ANSWERS_DIR}"):
        try:
            names = {p.name for p in folder.iterdir()}
        except OSError:
            continue
        for name in names:
            stem, dot, ext = name.rpartition(".")
            if dot and f".{ext.lower()}" in AUDIO_SUFFIXES and f"{stem}.txt" not in names:
                count += not gave_up_on(failures, folder / name)
    return count


@app.get("/api/questions")
def list_questions():
    """Every day the memoir pipeline is still holding back, newest first."""
    days = []
    if VAULT_RECORDINGS_DIR.is_dir():
        for path in VAULT_RECORDINGS_DIR.glob(f"*/{QUESTIONS_NAME}"):
            date = path.parent.name
            data = _read_questions(path) if DATE_RE.match(date) else None
            if data and data.get("status", "open") != "resolved":
                days.append(_public_day(date, data))
    return sorted(days, key=lambda d: d["date"], reverse=True)


QUOTE_SPLIT_RE = re.compile(r"\.{2,}|…|—")
CONTEXT_WINDOW_CHARS = 700


def _day_recordings(day_dir: Path) -> list[dict]:
    """The day's entries in order: transcript text plus when the audio was written."""
    out = []
    try:
        txts = sorted(day_dir.glob("*.txt"))
    except OSError:
        return out
    for txt in txts:
        try:
            text = txt.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        stamp = next((txt.with_suffix(s) for s in sorted(AUDIO_SUFFIXES)
                      if txt.with_suffix(s).is_file()), txt)
        try:
            recorded = datetime.fromtimestamp(stamp.stat().st_mtime, timezone.utc).isoformat()
        except OSError:
            recorded = None
        out.append({"name": txt.stem, "text": text, "recorded": recorded})
    return out


def _find_quote(text: str, quote: str) -> tuple[int, int] | None:
    """Where a question's quote sits in a transcript, or None.

    The quote is the parser's wording, not always verbatim (it can join passages
    with "..."), so match word sequences ignoring case and punctuation: each
    fragment whole, then its first and last six words.
    """
    fragments = sorted(
        (re.findall(r"\w+", f) for f in QUOTE_SPLIT_RE.split(quote)),
        key=len, reverse=True)
    for words in fragments:
        if len(words) < 3:
            continue
        for part in (words, words[:6], words[-6:]):
            if len(part) < 3:
                continue
            pattern = r"\W+".join(re.escape(w) for w in part)
            hit = re.search(pattern, text, re.IGNORECASE)
            if hit:
                return hit.start(), hit.end()
    return None


def _trim_edge(chunk: str, at_start: bool) -> str:
    """Cut a window to a word boundary and mark the cut with an ellipsis."""
    parts = chunk.split(None, 1) if at_start else chunk.rsplit(None, 1)
    if len(parts) < 2:
        return chunk
    return "…" + parts[1] if at_start else parts[0] + "…"


@app.get("/api/questions/{date}/{qid}/context")
def question_context(date: str, qid: str):
    """The passage around a question's quote, and when that recording was made."""
    if not QID_RE.match(qid):
        raise HTTPException(status_code=400, detail="Bad question id")
    path = _questions_file(date)
    data = _read_questions(path)
    if data is None:
        raise HTTPException(status_code=404, detail="No questions for that day")
    question = next((q for q in data.get("questions", []) if q.get("id") == qid), None)
    if question is None:
        raise HTTPException(status_code=404, detail="No such question")

    recordings = _day_recordings(path.parent)
    quote = question.get("quote") or ""
    for rec in recordings:
        span = _find_quote(rec["text"], quote)
        if span:
            text, (start, end) = rec["text"], span
            lo, hi = max(0, start - CONTEXT_WINDOW_CHARS), min(len(text), end + CONTEXT_WINDOW_CHARS)
            before = text[lo:start]
            after = text[end:hi]
            return {
                "date": date, "found": True, "name": rec["name"], "recorded": rec["recorded"],
                "before": _trim_edge(before, True) if lo > 0 else before,
                "match": text[start:end],
                "after": _trim_edge(after, False) if hi < len(text) else after,
                "recordings": len(recordings),
            }
    first = recordings[0] if recordings else None
    return {
        "date": date, "found": False, "name": first and first["name"],
        "recorded": first and first["recorded"], "before": "", "match": "",
        "after": first["text"][:CONTEXT_WINDOW_CHARS * 2] if first else "",
        "recordings": len(recordings),
    }


def _update_answer(date: str, qid: str, answer: dict | None) -> dict:
    if not QID_RE.match(qid):
        raise HTTPException(status_code=400, detail="Bad question id")
    path = _questions_file(date)
    with _questions_lock:
        data = _read_questions(path)
        if data is None:
            raise HTTPException(status_code=404, detail="No questions for that day")
        if data.get("status") == "resolved":
            raise HTTPException(status_code=409, detail="That day is already written up")
        question = next((q for q in data.get("questions", []) if q.get("id") == qid), None)
        if question is None:
            raise HTTPException(status_code=404, detail="No such question")
        question["answer"] = answer
        try:
            _write_questions(path, data)
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"Could not save to vault: {exc}")
    return _public_day(date, data)


@app.post("/api/questions/{date}/{qid}/answer")
def answer_question(date: str, qid: str, payload: QuestionAnswer):
    now = datetime.now(timezone.utc).isoformat()
    if payload.accept_guess:
        return _update_answer(date, qid, {"via": "guess", "text": None, "at": now})
    if payload.unsure:
        return _update_answer(date, qid, {"via": "unsure", "text": None, "at": now})
    if payload.wrong:
        note = (payload.text or "").strip() or None
        return _update_answer(date, qid, {"via": "wrong", "text": note, "at": now})
    text = (payload.text or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Empty answer")
    return _update_answer(date, qid, {"via": "text", "text": text, "at": now})


@app.delete("/api/questions/{date}/{qid}/answer")
def clear_answer(date: str, qid: str):
    return _update_answer(date, qid, None)


@app.post("/api/questions/{date}/{qid}/voice",
          dependencies=[Depends(transcribe_rate_limit)])
async def answer_by_voice(date: str, qid: str, audio: UploadFile):
    """A spoken answer: saved under `<date>/answers/`, transcribed by the worker."""
    if not QID_RE.match(qid):
        raise HTTPException(status_code=400, detail="Bad question id")
    if not _questions_file(date).is_file():
        raise HTTPException(status_code=404, detail="No questions for that day")
    suffix = Path(audio.filename or "audio").suffix.lower() or ".webm"
    if suffix not in AUDIO_SUFFIXES:
        suffix = ".webm"
    answers = VAULT_RECORDINGS_DIR / date / ANSWERS_DIR
    fd, tmp_name = tempfile.mkstemp(suffix=suffix)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        total = 0
        async with aiofiles.open(tmp_path, "wb") as out:
            while chunk := await audio.read(1024 * 1024):
                total += len(chunk)
                if total > MAX_UPLOAD_BYTES:
                    raise HTTPException(status_code=413, detail="Answer too long")
                await out.write(chunk)
        refuse_if_empty(total)
        answers.mkdir(parents=True, exist_ok=True)
        # A re-recorded answer replaces the old audio and its transcript.
        for old in answers.glob(f"{qid}.*"):
            old.unlink(missing_ok=True)
        shutil.move(str(tmp_path), answers / f"{qid}{suffix}")
    except HTTPException:
        tmp_path.unlink(missing_ok=True)
        raise
    except OSError as exc:
        tmp_path.unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail=f"Could not save answer: {exc}")
    now = datetime.now(timezone.utc).isoformat()
    return await run_in_threadpool(
        _update_answer, date, qid,
        {"via": "voice", "text": None, "audio": f"{ANSWERS_DIR}/{qid}{suffix}", "at": now})


# --- Lists additions ---------------------------------------------------------
#
# After a day installs, the memoir pipeline writes `<date>/additions.json`: new
# Reading List titles and Food places the parser heard. The app only records the
# owner's `decision` per item; the pipeline (host side, it can see the Reading
# List and Food folders) writes the notes on its next run. See .claude/docs/lists.md.

ADDITIONS_NAME = "additions.json"
ADDITION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,60}$")


def _additions_file(date: str) -> Path:
    if not DATE_RE.match(date):
        raise HTTPException(status_code=400, detail="Bad date")
    return VAULT_RECORDINGS_DIR / date / ADDITIONS_NAME


def _public_additions(date: str, data: dict) -> dict:
    items = [{k: it.get(k) for k in ("id", "kind", "name", "media_kind", "status", "type",
                                     "note", "match", "decision", "applied",
                                     "rating_hint", "current_status")}
             for it in data.get("items", [])]
    return {"date": date, "types": data.get("types") or [], "items": items}


@app.get("/api/additions")
def list_additions():
    """Days with proposed additions that aren't settled and applied yet, newest first."""
    days = []
    if VAULT_RECORDINGS_DIR.is_dir():
        for path in VAULT_RECORDINGS_DIR.glob(f"*/{ADDITIONS_NAME}"):
            date = path.parent.name
            data = _read_questions(path) if DATE_RE.match(date) else None
            if not data:
                continue
            day = _public_additions(date, data)
            if any(not it["applied"] for it in day["items"]):
                days.append(day)
    return sorted(days, key=lambda d: d["date"], reverse=True)


def _update_addition(date: str, item_id: str, decision: dict | None) -> dict:
    if not ADDITION_ID_RE.match(item_id):
        raise HTTPException(status_code=400, detail="Bad item id")
    path = _additions_file(date)
    with _questions_lock:
        data = _read_questions(path)
        if data is None:
            raise HTTPException(status_code=404, detail="No additions for that day")
        item = next((i for i in data.get("items", []) if i.get("id") == item_id), None)
        if item is None:
            raise HTTPException(status_code=404, detail="No such item")
        if item.get("applied"):
            raise HTTPException(status_code=409, detail="Already written to the vault")
        item["decision"] = decision
        try:
            _write_questions(path, data)
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"Could not save to vault: {exc}")
    return _public_additions(date, data)


@app.post("/api/additions/{date}/{item_id}")
def decide_addition(date: str, item_id: str, payload: AdditionDecision):
    decision: dict = {"via": payload.via, "at": datetime.now(timezone.utc).isoformat()}
    if payload.via == "add":
        if payload.name and payload.name.strip():
            decision["name"] = payload.name.strip()
        if payload.type and payload.type.strip():
            decision["type"] = payload.type.strip()
        if payload.rating:
            decision["rating"] = payload.rating
    return _update_addition(date, item_id, decision)


@app.delete("/api/additions/{date}/{item_id}")
def clear_addition(date: str, item_id: str):
    return _update_addition(date, item_id, None)


# --- Static files (MUST be mounted after all API routes) ---------------------

# StaticFiles sends ETag/Last-Modified but no Cache-Control, so browsers fall
# back to heuristic caching. That's wrong for the shell: index.html names Vite's
# content-hashed bundles, so a stale copy pins the device to an old build and no
# deploy can reach it. Hashed assets are the opposite case — the filename
# changes every build, so they're safe to cache hard.
SHELL_PATHS = frozenset({"/", "/index.html", "/sw.js", "/manifest.json"})


@app.middleware("http")
async def static_cache_headers(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path in SHELL_PATHS:
        # "no-cache" = may store, but must revalidate — a cheap 304 via ETag.
        response.headers["Cache-Control"] = "no-cache"
    elif path.startswith("/assets/"):
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return response


if FRONTEND_DIST.is_dir():
    app.mount("/", StaticFiles(directory=str(FRONTEND_DIST), html=True), name="app")
else:
    print(
        f"[vesper] NOTE: {FRONTEND_DIST} not found — build the frontend "
        f"(cd frontend && npm run build) to serve the PWA.",
        flush=True,
    )
