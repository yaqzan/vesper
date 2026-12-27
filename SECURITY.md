# Security

Vesper has no login. What protects your journal is that only devices on your own Tailscale network can reach it.
**Anyone on that network can read, change and delete every entry.**

## What to do

- **Never forward a port to it on your router**, and never turn on Tailscale Funnel for it. Both put your journal on
  the public internet with no password.
- **Look at your device list** in the Tailscale admin console, under **Machines**, now and then. That list is your
  access control. When a phone is lost or sold, remove it there and it loses access at once.
- **Be careful whom you invite.** If other people use your Tailscale network, write an [access
  rule](https://tailscale.com/kb/1018/acls) that lets only your own devices reach the machine `vesper`.
- **Back up your journal folder.** Vesper makes no copies, and deleting an entry in the app deletes the files.
- **Turn on disk encryption**, such as BitLocker. The journal is stored as plain text and audio.
- **Keep Windows, Docker Desktop and Tailscale updated**, and leave Microsoft Defender and its firewall on. Vesper
  needs no inbound firewall rule.

## How it is reached

| from | address | who |
|---|---|---|
| your Tailscale devices | `https://vesper.<tailnet>.ts.net` | the `tailscale` container is a device of its own on your network |
| the PC itself | `http://127.0.0.1:8000` | every program and user on that PC |
| your home network, the internet | none | nothing listens there |

Vesper refuses requests made to any other address, so a tunnel that passes its public name along gets an error instead
of your journal. This is a safety net, not a lock: it can't stop a proxy that changes the name to `localhost` or
`127.0.0.1` (nginx sends the address it forwards to unless told otherwise), or Tailscale Funnel, which uses the same
`ts.net` address.

A device can also be another person's, if you shared the `vesper` machine with them in Tailscale.

## What is built in

| measure | where |
|---|---|
| The port is published on `127.0.0.1` only | `docker-compose.yml` |
| Only `127.0.0.1`, `localhost` and `*.ts.net` addresses are answered | `backend/main.py` |
| A change sent by another website's page is refused | `backend/main.py` |
| Uploads stop at 50 MB (`MAX_UPLOAD_MB`) | `backend/main.py` |
| 300 requests and 20 recordings a minute for each address (`RATE_LIMIT_*`) | `backend/main.py` |
| The app and transcriber containers can't gain privileges, and have limits on memory and processes | `docker-compose.yml` |
| The containers see your journal folder and none of the vault around it | `docker-compose.yml` |
| Their logs are rotated, so they can't fill the disk | `docker-compose.yml` |
| Both `.env` files are gitignored, and the journal is outside the repo | `.gitignore` |

The limits are there to stop a runaway client from filling the disk or keeping the graphics card busy. They don't stop
an attacker, because the address they count comes from a header that the client can set. To change them, edit
`backend/.env` and run `docker compose up -d`. A limit of `0` turns that one off.

## Optional: drop container capabilities

Uncomment `cap_drop: [ALL]` for `vesper` in `docker-compose.yml`, run `docker compose up -d`, and check that a
recording still uploads.
