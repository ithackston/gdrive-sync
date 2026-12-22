# gdrive-sync

Keeps a local copy (for example on a NAS) of **one Google Drive folder**, with a small status page.

- [rclone](https://rclone.org) does the copying, signed in as a **Google service account**. You share
  the folder with the service account as Viewer, so it can read that folder and nothing else. There is
  no OAuth consent screen and no sign-in that expires.
- One-way: Drive → local. Nothing is ever changed on Drive.
- The local folder mirrors the Drive folder. Files deleted or replaced on Drive are **moved** to
  `_Removed from Drive/<run time>/` inside the local folder, never deleted. That folder is excluded
  from the sync.
- Runs on a cron schedule, `SYNC_SCHEDULE` (default `0 3 * * *`, daily at 3:00 in the container's
  `TZ`), plus a **Sync now** button. The next due time is saved, so restarting the container doesn't
  start an extra sync, and a run missed while the container was down happens a minute after it starts.
  The very first start syncs after a minute to make the initial copy. Runs never overlap: if one is
  still going at the next scheduled time, that slot is skipped.
- While a sync runs, the page shows live progress from rclone: files and data copied out of the
  total, speed, time left, files being copied right now, and the log as it happens.
- The status page shows whether the last sync worked, the last 30 runs (files copied, size, files moved
  aside, errors) and the latest run's log.
- `GET /healthz` returns 200 when healthy and 503 when the last sync failed or Drive access is lost,
  for Uptime Kuma or similar. `GET /api/status` always returns the same JSON with 200.

The page has no login. Keep it on your LAN (for example behind a reverse proxy with an IP allowlist),
or reach it through an SSH tunnel.

## Setup

### 1. Service account (Google Cloud console)

1. Create a project (any name).
2. APIs & Services → Library → **Google Drive API** → Enable.
3. IAM & Admin → Service accounts → **Create service account**. No roles are needed.
4. Open it → Keys → Add key → Create new key → **JSON**. Keep this file private.
5. Copy the service account's email (`…@….iam.gserviceaccount.com`).

### 2. Share the folder

In Google Drive, share the folder with the service account's email as **Viewer** (untick "Notify").
The folder ID is the last part of the folder's URL: `drive.google.com/drive/folders/<ID>`.

### 3. Run it

Put the key at `config/service-account.json`, readable only by the container's user:

```sh
install -d -m 700 -o 1001 -g 1001 config
install -m 600 -o 1001 -g 1001 /path/to/key.json config/service-account.json
```

Then adapt [`compose.example.yaml`](compose.example.yaml) and run `docker compose up -d --build`.
The first sync starts about a minute after the container starts.

## Configuration

| Variable | Default | |
|---|---|---|
| `DRIVE_FOLDER_ID` | (required) | Drive folder to copy |
| `SYNC_SCHEDULE` | `0 3 * * *` | Cron schedule (minute hour day-of-month month day-of-week) in `TZ`. Ranges, lists, `/steps`, names (`mon`, `jan`) and `@daily` / `@weekly` work. Weekly on Sunday at 3:00: `0 3 * * 0` |
| `SERVICE_ACCOUNT_FILE` | `/config/service-account.json` | Key file |
| `DRIVE_FOLDER_LABEL` | `My Drive/Photos` | Display only |
| `DEST_LABEL` | `NAS Photos/Google Drive` | Display only |
| `RCLONE_EXTRA_ARGS` | | Extra rclone flags, space-separated (for example `--bwlimit 20M`) |
| `TZ` | | Time zone for the page and the `_Removed from Drive` folder names |

Volumes: `/config` (key, generated `rclone.conf`, `state.json`) and `/data` (the local copy).

## Revoking access

Stop sharing the folder with the service account, or delete its key in Google Cloud. The status page
will show that it can't read the folder.

## Notes

- Google Docs, Sheets and Slides in the folder are exported as Office files (rclone's default).
  Drive shortcuts are skipped.
- Only the standard library is used for the page; the image is `python:3.13-alpine` plus the rclone
  binary from `rclone/rclone`.
