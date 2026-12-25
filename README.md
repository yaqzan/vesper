# Vesper

Vesper is a voice journal that runs on your own computer. You tap one button on your phone and talk. The recording goes
to your PC, your graphics card turns it into text, and both are kept as plain files in a folder you choose.

- **Talk, then put the phone away.** The recording uploads in the background, and the text appears once it's written.
- **Lose nothing to a bad signal.** A recording is saved on the phone first and uploaded again if it fails.
- **Look back.** A calendar shows the days you recorded, and every entry can be read and corrected.
- **Keep ordinary files.** Each day is a folder with a `.txt` and the audio for every entry. There is no database, and
  an [Obsidian](https://obsidian.md) vault works well as the folder.
- **Keep it private.** Nothing goes to a transcription service, and only devices on your Tailscale network can
  reach the app.

It needs a Windows PC with an NVIDIA graphics card, Docker Desktop, and a free [Tailscale](https://tailscale.com)
account to connect your phone to the PC. There is nothing to pay for. It transcribes English.

## Install

**Have an agent do it.** Give this to Claude Code, or any coding agent that can run commands on your PC:

```text
Install Vesper from https://github.com/yaqzan/vesper on this computer. Clone it, then follow
INSTALL.md from the top. Run the check at the end of each step, and stop to ask me where it says to.
```

**Or do it yourself.** You can look at it first with only Python and Node, in PowerShell:

```powershell
git clone https://github.com/yaqzan/vesper
cd vesper
npm --prefix frontend ci
npm --prefix frontend run build
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install fastapi "uvicorn[standard]" python-multipart python-dotenv aiofiles tzdata
mkdir ..\vesper-sample
$env:VAULT_RECORDINGS_DIR = '..\vesper-sample'
.\.venv\Scripts\python.exe -m uvicorn backend.main:app --host 127.0.0.1 --port 8001
```

http://127.0.0.1:8001 is the app with an empty journal. Recordings made here are saved but stay untranscribed.
[INSTALL.md](INSTALL.md) has the full setup, with transcription and your phone.

## Using it

- **Record**: tap the button to start and again to stop. The bin beside it throws a recording away.
- **Calendar** and **Entries**: read any day, or tap the pencil to correct the text or delete the entry. Deleting
  removes the files, and there is no undo.
- **Questions** and **Lists** stay empty. A separate program of mine that isn't in this repo fills them.

On the PC, the same app is at http://127.0.0.1:8000.

The day starts at 7 in the morning, so a recording made at 1 am belongs to the day before.

If you change the files yourself, in Obsidian for example, Vesper shows the change after a restart, or after:

```powershell
Invoke-RestMethod http://127.0.0.1:8000/api/reindex -Method Post
```

## Your data

| where | what's in it |
|---|---|
| the folder in `VESPER_VAULT_DIR` | your journal: `<date>/NN - H.MMpm.txt` and its audio |
| `.env` | that folder's path and your Tailscale key |
| `backend/.env` | transcription settings, and names it should learn to spell |

Both `.env` files are gitignored, and the journal belongs outside this folder. **Vesper makes no backups.** Back up the
journal folder yourself.

## How it works

```text
phone  -->  tailscale container  -->  vesper container  -->  your journal folder  <--  transcriber container
            (private HTTPS address)   (app and API)          (audio, then text)        (graphics card)
```

- **tailscale** joins your private Tailscale network as a device of its own, called `vesper`. That gives the app an
  HTTPS address, which Safari requires before it lets a page use the microphone.
- **vesper** serves the app and saves recordings. It is always on and doesn't use the graphics card.
- **transcriber** loads the speech model ([faster-whisper](https://github.com/SYSTRAN/faster-whisper)), writes the text
  for everything that is waiting, and stops after a minute with nothing to do. `ops/windows/waker.ps1` starts it when
  there is a recording to transcribe.

The app has no login. Anyone on your Tailscale network can read and delete your journal, so read
[SECURITY.md](SECURITY.md) before you share that network with anybody.

## Settings

Everything is in `.env` and `backend/.env`, with comments in the `.example` files.
[docs/transcription.md](docs/transcription.md) covers models, graphics cards, and names it gets wrong. After a change:

```powershell
docker compose up -d
```

## Layout

```text
frontend/             the phone app (React, Vite)
backend/main.py       the app server and its API
backend/worker.py     the transcriber
docker-compose.yml    the three containers
ops/tailscale/        the private HTTPS address
ops/windows/          scripts that keep it running
docs/                 the API, and transcription settings
```

I build this with coding agents. [AGENTS.md](AGENTS.md) is where they start, and the docs in `.claude/` are the
project's memory.

## License

MIT
