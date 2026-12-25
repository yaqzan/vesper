# Keeping Vesper running on Windows

| what | what it does | how it runs |
|---|---|---|
| Docker | restarts the `tailscale` and `vesper` containers if they crash | by itself, while Docker Desktop is running |
| `waker.ps1` | starts the transcriber when a recording is waiting | all the time, in the background |
| `watchdog.ps1` | every five minutes, starts Docker Desktop and Vesper if they are down | a scheduled task, optional |

[INSTALL.md](../../INSTALL.md) sets up the first two. That is enough for most people. Docker Desktop runs only while
somebody is signed in to Windows, so turn on "Start Docker Desktop when you sign in" in its settings.

## The watchdog

`install-tasks.ps1` registers two tasks, `Vesper Watchdog` and `Vesper Waker`. The second does the same job as the
Startup shortcut from INSTALL.md, so delete the shortcut if you use the tasks.

**Before you run it, change one path.** The tasks start through a small script that keeps console windows from flashing
up, and `install-tasks.ps1` names a copy that isn't in this repo. Without this step the tasks register and then do
nothing.

1. Save [`hidden_run.vbs`](https://github.com/yaqzan/spice/blob/main/ops/windows/hidden_run.vbs) in this folder.
2. In `install-tasks.ps1`, find the line with `hidden_run.vbs` and replace the folder in front of it with
   `$PSScriptRoot`.

Then, in PowerShell opened as administrator, from the repo folder:

```powershell
powershell -ExecutionPolicy Bypass -File ops\windows\install-tasks.ps1
Start-ScheduledTask "Vesper Watchdog"
Get-Content ops\windows\logs\watchdog.log -Tail 5
```

**Check:** the log has a new `=== watchdog tick ===`, then `Container OK` and `HTTP /health -> 200.`

It also writes `cloudflared service not installed`. That is normal: Vesper doesn't use Cloudflare. If you do have a
`cloudflared` service on this PC for something else, the watchdog starts it when it is stopped.

`ops\windows\uninstall-tasks.ps1`, also as administrator, removes the tasks.

## Day to day

```powershell
powershell -ExecutionPolicy Bypass -File ops\windows\vesper.ps1 status    # also start, stop, restart, logs
Get-Content ops\windows\logs\waker.log -Tail 20                          # when the transcriber was started
docker logs --tail 20 vesper-transcriber                                 # what it transcribed
Get-ScheduledTask "Vesper*" | Get-ScheduledTaskInfo                      # last and next run of the tasks
```

`stop` removes the containers, and the watchdog starts them again within five minutes. Disable its task first if you
want Vesper to stay off.
