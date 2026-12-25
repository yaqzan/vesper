# Installing Vesper

Written so that a coding agent can follow it from top to bottom, and a person can too. Each step ends with a check.
Don't go on until it passes.

**If you are an agent, first:**

- Work in the folder you cloned. Settings and keys go in `.env` and `backend/.env`, which are gitignored. The journal
  goes in a folder outside the repo. Don't put the user's details in tracked files.
- `AGENTS.md` is for changing the code. It describes the author's own computer, so don't run its commands here.
- **Ask user** marks a step that needs their login, their choice or their hands. Do the rest without asking.
- Never forward a port, listen on `0.0.0.0`, or turn on Tailscale Funnel. The app has no login, so whoever reaches it
  can read and delete the whole journal.
- `docker compose config` prints the Tailscale key. Always add `--quiet`.
- Commands are for PowerShell, run from the repo folder. I have only run Vesper on Windows.

Step 2 is a working copy on sample data, with no graphics card or accounts. Steps 3 to 7 are the real thing.

## 1. Check what's there

| need | check | if it's missing |
|---|---|---|
| Windows 10 or 11 | | The containers should run on Linux, but the script that starts the transcriber is PowerShell |
| Git | `git --version` | https://git-scm.com/download/win |
| Node 18 or newer | `node --version` | https://nodejs.org |
| Python 3.10 or newer, for step 2 | `python --version` | https://www.python.org/downloads/ |
| Docker Desktop, running | `docker version` shows a `Server` part | https://www.docker.com/products/docker-desktop/. **Ask user** to install it and accept its terms |
| An NVIDIA card with 6 GB or more | `nvidia-smi` prints a table with its name | [Run it without one](docs/transcription.md#without-an-nvidia-card), more slowly |
| 15 GB of free disk space | `Get-PSDrive C` | The image is about 5.5 GB and the speech model about 3 GB |
| A Tailscale account | **Ask user** | https://login.tailscale.com/start, free for personal use |

## 2. Try it on sample data

Build the app, and install the server in a virtual environment inside the folder:

```powershell
git clone https://github.com/yaqzan/vesper
cd vesper
npm --prefix frontend ci
npm --prefix frontend run build
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install fastapi "uvicorn[standard]" faster-whisper python-multipart python-dotenv aiofiles tzdata
```

Make a sample journal next to the repo, and settings that use a small speech model on the processor:

```powershell
New-Item -ItemType Directory -Force '..\vesper-sample\2026-01-05' | Out-Null
Set-Content '..\vesper-sample\2026-01-05\01 - 6.58pm.txt' 'A sample entry. It was a quiet Monday, and I walked home.'
@'
# Settings for trying it out. Step 4 replaces this file.
VAULT_RECORDINGS_DIR=../vesper-sample
VAULT_TZ=America/New_York
WHISPER_MODEL=tiny
WHISPER_DEVICE=cpu
WHISPER_COMPUTE_TYPE=int8
'@ | Set-Content backend\.env
.\.venv\Scripts\python.exe -m uvicorn backend.main:app --host 127.0.0.1 --port 8001
```

The last command keeps running: that is the server. Leave it open, or start it in the background.

**Check:** in a second window, `curl.exe -s http://127.0.0.1:8001/health` answers
`{"status":"ok","entries":1,"vault":true}`, and http://127.0.0.1:8001 shows the sample under Entries.

Now transcribe something. Windows can speak a test recording:

```powershell
powershell -NoProfile -Command "Add-Type -AssemblyName System.Speech; `$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; `$s.SetOutputToWaveFile('$PWD\..\vesper-test.wav'); `$s.Speak('This is a test recording for my journal.'); `$s.Dispose()"
curl.exe -s -F "audio=@../vesper-test.wav" http://127.0.0.1:8001/api/transcribe
.\.venv\Scripts\python.exe -m backend.worker
```

The first run downloads the small model, about 75 MB. The worker stops by itself after a minute with nothing to do.
Warnings about symlinks and `HF_TOKEN` are harmless.

**Check:** the worker prints a line ending like `8 words in 1s`, then `Queue empty; exiting to free the GPU.`
`curl.exe -s http://127.0.0.1:8001/api/transcripts` has the sentence as text.

Stop the server.

## 3. Prepare Tailscale

[Tailscale](https://tailscale.com) connects the user's own devices privately. Vesper joins as a device of its own, so
this PC doesn't need Tailscale installed. **Ask user** to:

1. Open https://login.tailscale.com/admin/dns and turn on MagicDNS and **HTTPS Certificates**. Without them there is no
   secure address, and the phone refuses to use the microphone.
2. Open https://login.tailscale.com/admin/settings/keys and generate an auth key. Turn on **Reusable**,
   because Vesper can need the key again when it restarts. Keep the page open for the next step.

**Check:** the user says that both are on and that they have a key starting `tskey-auth-`.

## 4. Fill in the settings

```powershell
Copy-Item .env.example .env
Copy-Item backend\.env.example backend\.env -Force
```

**Ask user** where the journal should live. Any folder works, new or existing, and one in an Obsidian vault is a good
choice. Create it if it isn't there. In `.env`:

- `VESPER_VAULT_DIR` is that folder, written with forward slashes: `C:/Users/me/Documents/Journal`.
- `TS_AUTHKEY` is the key. **Ask user** to paste it into the file themselves, so that it never passes through the chat.

In `backend/.env`:

- `VAULT_TZ` is the user's time zone, as a name like `Europe/London`. A wrong one files entries under the wrong day.
- `WHISPER_COMPUTE_TYPE` depends on the card: `float16` for an RTX 20 series or newer, and `int8_float32` for a GTX 10
  series.
- `WHISPER_INITIAL_PROMPT` is a sentence with the names of people and places that come up often. **Ask user** for them,
  or leave it empty.
- `WHISPER_SUBSTITUTIONS` must be emptied. The example changes every "Alec" and "Alexa" to "Alex".
- Leave `VAULT_RECORDINGS_DIR` as it is. It is the path inside the container.

**Check:** `docker compose config --quiet` prints nothing, and `Test-Path` with the journal folder says `True`.

## 5. Start it

```powershell
docker compose build
docker compose up -d
```

The first build downloads several gigabytes. After this, Docker starts Vesper again by itself whenever Docker is
running.

**Check:** within a minute or two, `docker compose ps` lists `tailscale` as `Up` and `vesper` as `Up (healthy)`, and
`curl.exe -s http://127.0.0.1:8000/health` answers with `"status":"ok"` and `"vault":true`.

If `tailscale` keeps restarting, `docker compose logs tailscale` says why. It is usually the key: put a new one in
`.env` and run `docker compose up -d --force-recreate`.

## 6. Start the transcriber when it's needed

The transcriber uses the graphics card, so it runs only while there is something to transcribe. A small script watches
for recordings and starts it. It must be running for any text to appear.

```powershell
$waker = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$PWD\ops\windows\waker.ps1`""
Start-Process powershell.exe -ArgumentList $waker -WindowStyle Hidden
```

Put a shortcut in the Startup folder, so that it starts whenever the user signs in:

```powershell
$link = (New-Object -ComObject WScript.Shell).CreateShortcut("$([Environment]::GetFolderPath('Startup'))\Vesper waker.lnk")
$link.TargetPath = 'powershell.exe'
$link.Arguments = $waker
$link.WindowStyle = 7
$link.Save()
```

**Ask user** to turn on "Start Docker Desktop when you sign in" in Docker Desktop, under Settings, then General.

**Check:** send the test recording from step 2, and wait:

```powershell
curl.exe -s -F "audio=@../vesper-test.wav" http://127.0.0.1:8000/api/transcribe
curl.exe -s http://127.0.0.1:8000/api/queue          # {"pending":1}, then {"pending":0} when the text is ready
curl.exe -s http://127.0.0.1:8000/api/transcripts
```

The first one takes several minutes, because the full model is about 3 GB. Later ones take under a minute.
`docker logs vesper-transcriber` shows its progress, and `ops\windows\logs\waker.log` shows when it was started. If it
says `Model failed to load`, look at `WHISPER_COMPUTE_TYPE`. After a failure the script waits ten minutes before it
tries again.

Then delete the test entry. The `id` is in the last answer:

```powershell
curl.exe -s -X DELETE http://127.0.0.1:8000/api/transcripts/<id>
```

## 7. Put it on the phone

Get the address:

```powershell
docker compose exec tailscale tailscale serve status
```

**Ask user** to:

1. Install Tailscale on the phone, sign in with the same account and turn it on.
2. Open the `https://vesper.<tailnet>.ts.net` address on the phone. On an iPhone, use Safari. The first visit can take
   half a minute, while the certificate is made.
3. Tap Share, then Add to Home Screen, and open Vesper from there.
4. Record a few words and allow the microphone.
5. In the Tailscale admin console, under **Machines**, open the menu beside `vesper` and choose **Disable key expiry**.
   Otherwise the phone loses the app after about six months.

**Check:** the user's words appear in the app, and as a `.txt` in today's folder in the journal.

If the app says it can't reach Vesper, Tailscale is off on the phone or Docker isn't running on the PC.

## 8. Optional: a watchdog

The steps above already survive a restart of the PC. [ops/windows/README.md](ops/windows/README.md) adds a task that
checks every five minutes and repairs Vesper if it has stopped.

## Updating

```powershell
git pull
npm --prefix frontend ci
npm --prefix frontend run build
docker compose up -d --build
docker compose restart vesper
```

**Check:** `/health` answers as in step 5. If the phone still shows the old app, close it fully and open it again.

## Removing it

**Ask user** first. The journal folder is separate, and none of this deletes it.

1. `docker compose --profile worker down --volumes --rmi all` removes the containers, the speech model and the
   Tailscale identity.
2. Delete `Vesper waker` from the Startup folder, and end its `powershell.exe` process or sign out. If you installed
   the watchdog, run `ops\windows\uninstall-tasks.ps1` as administrator.
3. Remove `vesper` under Machines in the Tailscale admin console.
4. Delete the repo folder, `vesper-sample` and `vesper-test.wav`. Step 2 also left its small speech model in
   `~\.cache\huggingface\hub\models--Systran--faster-whisper-tiny`.
