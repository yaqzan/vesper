# Transcription settings

Vesper transcribes with [faster-whisper](https://github.com/SYSTRAN/faster-whisper) on your own computer. The settings
are in `backend/.env`. The transcriber reads them each time it starts, so a change applies to the next recording.

## The model

`WHISPER_MODEL` is `large-v3` unless you change it. I compared three on my own 13 to 15 minute recordings: `large-v3`
made the fewest mistakes, `large-v3-turbo` was more than twice as fast, and `distil-large-v3` was faster still but
changed the meaning in places. Smaller ones (`medium`, `small`, `base`, `tiny`) use less memory and make more mistakes.

A new model downloads on first use and is kept in the `whisper-cache` Docker volume.

The language is English. It is set in `transcribe_file` in `backend/worker.py` (`language="en"`).

## The graphics card

`WHISPER_COMPUTE_TYPE` has to be one your card supports:

| card | value |
|---|---|
| RTX 20 series and newer | `float16` |
| GTX 10 series | `int8_float32` |
| none, on the processor | `int8` |

`large-v3` needs about 3 GB of the card's memory with the `int8` types and 5 GB with `float16`. If it runs out, use
`medium`.

With the wrong value, `docker logs vesper-transcriber` says `Model failed to load` and
`do not support efficient float16 computation`. To list what your card supports:

```powershell
docker compose run --rm transcriber python -c "import ctranslate2 as c; print(c.get_supported_compute_types('cuda'))"
```

## Without an NVIDIA card

It works on the processor, slowly. In `backend/.env`:

```text
WHISPER_MODEL=small
WHISPER_DEVICE=cpu
WHISPER_COMPUTE_TYPE=int8
```

Then delete the `deploy:` block from the `transcriber` service in `docker-compose.yml`, down to `capabilities: [gpu]`.
Without that change Docker refuses to start the container, because it reserves an NVIDIA card.

## Names it gets wrong

- **`WHISPER_INITIAL_PROMPT`** is a sentence that mentions the names, such as `My partner Alex and I went to Tofino.`
  It makes the model more likely to pick those spellings.
- **`WHISPER_SUBSTITUTIONS`** replaces words afterwards: `Alec:Alex,Toe Feeno:Tofino`. It matches whole words in any
  case. Add a name after you have seen it go wrong. Never replace a name that also belongs to somebody else you talk
  about.

## When an entry has no text

A recording with no `.txt` beside it is waiting to be transcribed. If it stays that way:

- **Nothing is transcribed:** the waker isn't running. See step 6 of [INSTALL.md](../INSTALL.md).
- **One recording never finishes:** its audio is probably damaged. `docker logs vesper-transcriber` has a `FAILED` line
  with the reason. It is tried again every ten minutes until you delete the entry.

To transcribe an entry again, delete its `.txt` from the day's folder and tell Vesper to look:

```powershell
Invoke-RestMethod http://127.0.0.1:8000/api/reindex -Method Post
```
