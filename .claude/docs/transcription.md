# Transcription backend

Local `faster-whisper` on the GTX 1080 Ti, run by `backend/worker.py` in its own **on-demand** container. The API (`backend/main.py`) holds no model.

## On-demand worker

- `vesper` (always on, no GPU) saves the upload into the vault and returns. Pending = audio with no `.txt`; the vault is the queue.
- `ops/windows/waker.ps1` (scheduled task "Vesper Waker", started at logon, loops every 5s) polls `GET /api/queue`. If pending > 0 and `vesper-transcriber` isn't running it runs `docker compose --profile worker up -d transcriber`. The host does this on purpose: starting containers from the web container would need `docker.sock` mounted into it.
- `transcriber` loads the model (~8s), transcribes everything pending oldest-first, rescans, and exits after 60s of empty queue (`WORKER_IDLE_EXIT_SECONDS`). `restart: "no"` + the `worker` compose profile keep Docker and `compose up -d` from reviving it; the watchdog deliberately ignores it.
- Race (clip lands as the worker exits): the audio is already on disk, so the waker restarts the worker on its next poll.
- Spoken answers to memoir questions (`<date>/answers/*.webm`) are pending too and get the same treatment; `/api/queue` counts them ([questions.md](questions.md)).
- Worker skips files whose mtime is < 10s old (an upload is copied into the vault in place; a half-written file is visible) and writes `.txt` via tmp + rename.
- API picks results up in `refresh_pending()` (stat per pending entry only), called by `/api/transcripts` and `/api/queue`. Durations come from `probe_duration` there, not from Whisper.
- **Failure back-off:** a recording that fails leaves audio with no `.txt` and the worker exits 3; the waker then won't restart it for 10 min. Without that, one corrupt file would wake the GPU every few seconds.
- **Broken files are given up on after 3 tries.** When the audio can't be decoded (or holds no samples) the worker counts it in `backend/.transcribe-failures.json` (gitignored, keyed by vault path, void if the file's size or mtime changes). At 3 the API drops it from `/api/queue` and returns `failed: true`, and the app says "Couldn't transcribe". The audio is never deleted. To have it tried again, delete the json. Decoding runs before the model loads, so a broken file alone never loads the GPU.
- **Only the file's own fault counts.** A model that won't load, a GPU error mid-transcription or an unreadable vault stays pending and is retried every 10 min without limit: counting those would give up on good recordings during a GPU outage.
- Cost: each burst pays container start + model load (~15-30s). The PWA already shows "Transcribing..." for `transcript: null`.
- Install/refresh the task: elevated `ops\windows\install-tasks.ps1`.

## History: ElevenLabs, then back to local

- 2026-06-23 -- switched from local Whisper to ElevenLabs Scribe v2 (hosted API) to drop the GPU/CUDA dependency and cut upload-to-result latency.
- 2026-08-18 -- switched back to local `faster-whisper`. Root cause: ElevenLabs' free-tier budget (10,000 credits/month, ~330 credits/min => ~30 min/month) couldn't cover daily 15+ min journaling -- a normal recording silently came back `word_count: 0` once the monthly quota ran out mid-month. The driving/check-later workflow never needed ElevenLabs' latency edge, and the idle 1080 Ti made the cloud API pointless. Async upload/polling/offline-queue plumbing added during the ElevenLabs era was kept; only the inference call inside `_run_transcription` changed.

## GPU / compute type -- critical

The GTX 1080 Ti (Pascal) does **not** support `float16`. Always:
```
WHISPER_COMPUTE_TYPE=int8_float32
```
`float16` crashes the model load. See memory: [Vesper deployment host](../../../memory/vesper-deployment-host.md) (machine-level GPU facts).

This rule is tied to the card, not to Vesper. If the GPU is replaced with anything Turing or newer (e.g. an RTX 3090 / 5060 Ti -- a swap was being weighed 2026-09-23), switch to `float16` and update this section and the AGENTS.md invariant in the same edit.

Pascal is also losing software support. CUDA 13 dropped it, and PyTorch's cu128 wheels (2.8+) ship no sm_61 kernels. `faster-whisper` runs on CTranslate2, not PyTorch, so today's setup is unaffected. Any PyTorch-based model on this card needs the cu126 wheels or PyTorch <= 2.7.

## Model choice

`WHISPER_MODEL=large-v3` (not `large-v3-turbo`, not `distil-large-v3`).

Compared all three on real 13-15 min voice journal entries (2026-08-18): time differences were small and irrelevant to the workflow (16s / 21s / 55s on a 13-min clip). `distil-large-v3` was fastest but introduced real semantic errors (e.g. "very long" instead of "very low"). `large-v3` was most accurate; the extra ~35s over `large-v3-turbo` is free given the workflow. Re-ran against 3 ElevenLabs-transcribed entries -- roughly a wash (ElevenLabs slightly better on some proper nouns, local better with the name substitution below) -- not worth re-transcribing old entries for accuracy alone.

Names are still imperfect either way -- Whisper mishears proper nouns regardless of engine (e.g. "Tofino" -> "Toe Feeno"). Inherent model limitation, not a config bug; not worth chasing beyond the substitution list below.

**Re-checked 2026-09-23: staying on `large-v3`.** OpenAI released no Whisper successor. Its hosted models (`whisper-1`, `gpt-4o-transcribe`) are being retired in Feb 2027, which doesn't affect this local setup. Open models now beat `large-v3` on benchmark word error rate (~7.4%): Granite Speech 4.1 (~5.3%), Canary-Qwen 2.5B (5.6%), Voxtral (5.9%), plus the much faster Parakeet. The reasons not to switch:
- None of them fixes the real pain, which is proper names.
- All of them are PyTorch-based, which hits the Pascal wall above.
- Canary-Qwen needs ~10 GB in fp32 on an 11 GB card.
- The LLM-decoder models need chunking for 13-15 min entries, where Whisper handles long-form natively.

Worth revisiting after a GPU upgrade. Settle it with the same kind of bake-off on real entries as 2026-08-18, scored on names and semantic errors, not benchmark WER.

## Repetition loops

Symptom: a phrase repeated 4+ times in a row, covering real speech (one short sentence x15 where the audio says something else), or stock filler over a quiet tail ("Thank you." x8, "Thanks for watching!").

Cause: Whisper decodes 30s windows, each primed with the previous window's text (`condition_on_previous_text`, default on). When audio goes ambiguous -- a pause, mumbling, filler ("we... uh"), a tired late-night voice -- the decoder leans on its own prior output and copies it. Once one window loops, the prompt carries the loop forward. Most loops start right after a pause or trailing-off phrase.

Fix (2026-09-30): `transcribe_file` sets `condition_on_previous_text=False`, `word_timestamps=True`, `hallucination_silence_threshold=2`. Re-running the 17 looped entries with these: 14 came out clean and several recovered speech the loop had hidden; the other 3 were real repetition. Cost: word timestamps add some time (still ~15-20x realtime); output is sometimes lowercase/unpunctuated in places. Don't revert to the defaults.

The 14 were repaired by splicing only the looped span from the re-run into the existing file (keeps formatting and hand edits), not by replacing whole transcripts. Memoir notes quoting a transcript need the same splice.

## Re-transcribing a failed entry

A failed transcription leaves audio in the vault with **no `.txt` beside it** -- identical to a pending entry, so the next worker run picks it up (after the waker's 10 min back-off if it failed). Nothing to run by hand, unless it was given up on as broken (above).

To force a redo of an entry that *did* produce a transcript: delete its `.txt` from the vault day folder, then `POST /api/reindex`; the waker starts the worker, no restart needed. See [vault.md](vault.md).

The two entries stranded at `word_count: 0` by the ElevenLabs quota wall (Aug 17/18) were recovered this way on 2026-08-22 -- 1280 and 1051 words respectively.

## Initial prompt + substitutions

Two optional env vars in `backend/.env`, both consumed in `main.py`:

- `WHISPER_INITIAL_PROMPT` -- primes the model with names/context (e.g. `"My partner Alex and I..."`), passed straight to `model.transcribe()`.
- `WHISPER_SUBSTITUTIONS` -- post-processing find/replace for names Whisper still gets wrong. Format: `Wrong:Right,Also Wrong:Right` (comma-separated, whole-word, case-insensitive, applied in `transcribe_file` after the transcript text is assembled).

Rules for the list (the real values live only in the gitignored `backend/.env`):

- Add an entry only after it appears in a real transcript. Don't pre-guess variants.
- Don't blanket-substitute a name that also belongs to a real, different person: it corrupts every mention of them.
- An exclusion is only safe while the evidence is thin. Re-check exclusions against the whole corpus (one was wrong and became a substitution after the 2026-09 memoir backfill).

The owner's full table is `prompts/mishearings.tsv` (gitignored, local only): source of truth for both this env var and the memoir parser's roster. Its `scope` column marks rows safe as blind whole-word substitutions (`sub`) versus rows that need sentence context and must never go into `WHISPER_SUBSTITUTIONS` (`context`). `.env` is not auto-generated from it; keep them in step by hand.
