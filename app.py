"""gdrive-sync: one-way copy of one Google Drive folder to the NAS, with a small status page.

- rclone does the copying, signed in as a Google service account. The Drive folder is shared with the
  service account as Viewer, so it can read that folder and nothing else.
- The NAS folder mirrors the Drive folder. Files removed or replaced on Drive are moved to
  "_Removed from Drive/<run time>/" inside it (excluded from the sync), never deleted.
- The page shows the latest runs and has a "Sync now" button. /healthz is for Uptime Kuma.

Standard library only. Config comes from environment variables (see compose.yaml).
"""
import html
import json
import os
import signal
import subprocess
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CONFIG_DIR = os.environ.get("CONFIG_DIR", "/config")
DATA_DIR = os.environ.get("DATA_DIR", "/data")
RCLONE_CONF = os.path.join(CONFIG_DIR, "rclone.conf")
STATE_FILE = os.path.join(CONFIG_DIR, "state.json")
KEY_FILE = os.environ.get("SERVICE_ACCOUNT_FILE", os.path.join(CONFIG_DIR, "service-account.json"))
REMOVED_NAME = "_Removed from Drive"
REMOVED_DIR = os.path.join(DATA_DIR, REMOVED_NAME)

FOLDER_ID = os.environ.get("DRIVE_FOLDER_ID", "").strip()
FOLDER_LABEL = os.environ.get("DRIVE_FOLDER_LABEL", "My Drive/Photos")
DEST_LABEL = os.environ.get("DEST_LABEL", "NAS Photos/Google Drive")
# Standard 5-field cron (minute hour day-of-month month day-of-week), in the container's TZ.
SCHEDULE = " ".join(os.environ.get("SYNC_SCHEDULE", "0 3 * * *").split())
RCLONE_EXTRA = os.environ.get("RCLONE_EXTRA_ARGS", "").split()
HISTORY_KEEP = 30
PROGRESS_KEYS = ("bytes", "totalBytes", "transfers", "totalTransfers", "checks", "totalChecks",
                 "errors", "speed", "eta", "elapsedTime", "deletes", "renames")
LOG_KEEP = 150
# Errors that mean Drive access itself is broken (key revoked/deleted, folder unshared), not a one-off.
ACCESS_ERROR_HINTS = ("invalid_grant", "couldn't fetch token", "cannot fetch token", "invalid_client",
                      "error 401", "error 403", "error 404", "file not found", "directory not found",
                      "notfound", "insufficientfilepermissions", "service account")

lock = threading.Lock()          # guards STATE
run_lock = threading.Lock()      # only one rclone run at a time
manual_event = threading.Event()
current_proc = None              # the running rclone, so a container stop can end it cleanly


# ---------- state ----------

def now():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return {"runs": [], "access_problem": False, "next_run": None}


STATE = load_state()


def save_state():
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(STATE, f, indent=1)
    os.replace(tmp, STATE_FILE)


def service_account_email():
    try:
        with open(KEY_FILE) as f:
            return json.load(f).get("client_email", "")
    except (OSError, ValueError):
        return ""


def write_rclone_conf():
    fd = os.open(RCLONE_CONF + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("[gdrive]\ntype = drive\nscope = drive.readonly\n"
                f"service_account_file = {KEY_FILE}\nroot_folder_id = {FOLDER_ID}\n")
    os.replace(RCLONE_CONF + ".tmp", RCLONE_CONF)


# ---------- sync ----------

def count_files(path):
    return sum(len(files) for _r, _d, files in os.walk(path))


def run_sync(trigger):
    if not run_lock.acquire(blocking=False):
        return
    started = now()
    backup = os.path.join(REMOVED_DIR, started.astimezone().strftime("%Y-%m-%d %H%M"))
    run = {"started": iso(started), "trigger": trigger, "status": "running", "log": []}
    with lock:
        STATE["runs"].insert(0, run)
        del STATE["runs"][HISTORY_KEEP:]
        save_state()
    log_lines, stats, errors, copied_msgs = run["log"], {}, [], 0  # log is shown live on the page
    try:
        if not FOLDER_ID:
            raise RuntimeError("DRIVE_FOLDER_ID is not set")
        if not service_account_email():
            raise RuntimeError(f"Service account key missing or unreadable: {KEY_FILE}")
        write_rclone_conf()
        cmd = ["rclone", "--config", RCLONE_CONF, "sync", "gdrive:", DATA_DIR,
               "--backup-dir", backup, "--exclude", f"/{REMOVED_NAME}/**",
               "--fast-list", "--drive-skip-shortcuts",
               "--use-json-log", "-v", "--stats", "10s", "--stats-log-level", "INFO",
               "--retries", "3", "--low-level-retries", "10", *RCLONE_EXTRA]
        global current_proc
        proc = current_proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        for line in proc.stdout:
            line = line.rstrip("\n")
            try:
                entry = json.loads(line)
            except ValueError:
                entry = {"level": "info", "msg": line}
            if "stats" in entry:
                stats = entry["stats"]
                with lock:
                    run["progress"] = {k: stats.get(k) for k in PROGRESS_KEYS}
                    run["progress"]["transferring"] = [
                        {k: t.get(k) for k in ("name", "size", "percentage", "speed")}
                        for t in (stats.get("transferring") or [])[:8]]
                continue
            level = entry.get("level", "info")
            obj = entry.get("object", "")
            msg = (f"{obj}: " if obj else "") + entry.get("msg", "").strip()
            with lock:
                log_lines.append(f"{entry.get('time', '')[:19]} {level.upper():7} {msg}")
                del log_lines[:-LOG_KEEP]
            if entry.get("msg", "").startswith("Copied"):
                copied_msgs += 1
            if level in ("error", "critical"):
                errors.append(msg)
        rc = proc.wait()
        run.update({
            "status": "ok" if rc == 0 else "failed",
            "exit_code": rc,
            "copied": stats.get("transfers", copied_msgs),
            "bytes": stats.get("bytes", 0),
            "checked": stats.get("checks", 0),
            "errors": stats.get("errors", len(errors)),
            "removed": count_files(backup) if os.path.isdir(backup) else 0,
        })
        if rc != 0:
            run["error"] = (errors[-1] if errors else f"rclone exited with code {rc}")[:500]
        text = " ".join(errors + log_lines[-20:]).lower()
        with lock:
            STATE["access_problem"] = bool(rc != 0 and any(h in text for h in ACCESS_ERROR_HINTS))
    except Exception as e:  # noqa: BLE001 - show any failure on the page
        run.update({"status": "failed", "error": str(e)[:500]})
        log_lines.append(str(e))
    finally:
        with lock:
            run["finished"] = iso(now())
            run.pop("progress", None)
            save_state()
        run_lock.release()


def parse_iso(ts):
    return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


# ---------- cron ----------

MACROS = {"@hourly": "0 * * * *", "@daily": "0 0 * * *", "@midnight": "0 0 * * *",
          "@weekly": "0 0 * * 0", "@monthly": "0 0 1 * *", "@yearly": "0 0 1 1 *", "@annually": "0 0 1 1 *"}
MONTHS = {m: i + 1 for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split())}
DAYS = {d: i for i, d in enumerate("sun mon tue wed thu fri sat".split())}


class Cron:
    """Minimal standard cron: *, a-b, lists, /step, month and day names, 7 = Sunday, @macros.
    If both day-of-month and day-of-week are restricted, either may match (as in cron)."""

    def __init__(self, expr):
        expr = MACROS.get(expr.strip().lower(), expr)
        f = expr.split()
        if len(f) != 5:
            raise ValueError("needs 5 fields: minute hour day-of-month month day-of-week")
        self.minutes = self._field(f[0], 0, 59)
        self.hours = self._field(f[1], 0, 23)
        self.doms = self._field(f[2], 1, 31)
        self.months = self._field(f[3], 1, 12, MONTHS)
        self.dows = {d % 7 for d in self._field(f[4], 0, 7, DAYS)}
        self.dom_any, self.dow_any = f[2] == "*", f[4] == "*"

    @staticmethod
    def _field(text, lo, hi, names=None):
        def num(t):
            t = t.lower()
            v = names[t] if names and t in names else int(t)
            if not lo <= v <= hi:
                raise ValueError(f"{t} is outside {lo}-{hi}")
            return v
        out = set()
        for part in text.split(","):
            base, _, step = part.partition("/")
            step = int(step) if step else 1
            if step < 1:
                raise ValueError("step must be 1 or more")
            if base == "*":
                a, b = lo, hi
            elif "-" in base:
                a, b = (num(x) for x in base.split("-", 1))
            else:
                a = num(base)
                b = hi if step > 1 else a
            if a > b:
                raise ValueError(f"bad range {base}")
            out.update(range(a, b + 1, step))
        return out

    def _day_ok(self, d):
        dom_ok = d.day in self.doms
        dow_ok = (d.isoweekday() % 7) in self.dows
        if self.dom_any or self.dow_any:
            return dom_ok and dow_ok
        return dom_ok or dow_ok

    def next_after(self, t):
        """Next matching time strictly after aware datetime t, as an aware datetime in local time."""
        d = t.astimezone().replace(tzinfo=None, second=0, microsecond=0) + timedelta(minutes=1)
        limit = d + timedelta(days=366 * 5)
        while d < limit:
            if d.month not in self.months:
                d = (d.replace(day=1, hour=0, minute=0) + timedelta(days=32)).replace(day=1)
            elif not self._day_ok(d):
                d = d.replace(hour=0, minute=0) + timedelta(days=1)
            elif d.hour not in self.hours:
                d = d.replace(minute=0) + timedelta(hours=1)
            elif d.minute not in self.minutes:
                d += timedelta(minutes=1)
            else:
                return d.astimezone()
        raise ValueError("schedule never matches")


try:
    CRON, SCHEDULE_ERROR = Cron(SCHEDULE), None
except ValueError as e:
    CRON, SCHEDULE_ERROR = None, f"Invalid SYNC_SCHEDULE {SCHEDULE!r}: {e}"


def scheduler():
    """Run at the times given by SYNC_SCHEDULE (cron, container TZ).

    - The next due time is saved in state.json with the schedule it came from, so a restart keeps it.
      A run that was due while the container was down runs about a minute after it starts.
    - The very first start (no runs yet) syncs after a minute, to make the initial copy.
    - Runs never overlap. If a run is still going at the next scheduled time (or a manual run is in
      progress), that slot is skipped; the next run is the first scheduled time after it finishes.
    """
    if CRON is None:
        print(SCHEDULE_ERROR, flush=True)
        return
    time.sleep(60)  # let the container (and NAS mount) settle
    while True:
        with lock:
            saved = STATE.get("next_run") if STATE.get("schedule") == SCHEDULE else None
            first_ever = not STATE["runs"]
        due = now() if first_ever else (parse_iso(saved) if saved else CRON.next_after(now()))
        with lock:
            STATE["next_run"], STATE["schedule"] = iso(due), SCHEDULE
            save_state()
        while now() < due:  # short sleeps so clock changes and suspends don't skew the wait
            time.sleep(min(60, max(1, (due - now()).total_seconds())))
        run_sync("scheduled")
        with lock:
            STATE["next_run"] = iso(CRON.next_after(now()))
            save_state()


def schedule_text():
    return f"schedule “{SCHEDULE}”" if CRON else "schedule invalid"


def manual_runner():
    while True:
        manual_event.wait()
        manual_event.clear()
        run_sync("manual")


# ---------- web ----------

def fmt_bytes(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def local(ts):
    if not ts:
        return "—"
    dt = parse_iso(ts).astimezone()
    return dt.strftime("%a %b %-d, %-I:%M %p")


def overall():
    with lock:
        runs = list(STATE["runs"])
        access_problem = STATE.get("access_problem")
    if not service_account_email():
        return "no_key"
    if SCHEDULE_ERROR:
        return "bad_schedule"
    if runs and runs[0]["status"] == "running":
        return "running"
    if access_problem:
        return "no_access"
    if not runs:
        return "waiting"
    return runs[0]["status"]


def status_text(st):
    sa = service_account_email()
    return {
        "ok": ("ok", "Last sync succeeded"),
        "failed": ("bad", "Last sync failed: see the error below"),
        "running": ("busy", "Syncing now"),
        "waiting": ("busy", "First sync starts about a minute after the container starts"),
        "no_access": ("bad", f"Can't read the Drive folder. Check it is still shared (Viewer) with {sa} "
                             "and that the service account key hasn't been deleted in Google Cloud."),
        "no_key": ("bad", f"Service account key not found at {KEY_FILE}"),
        "bad_schedule": ("bad", f"{SCHEDULE_ERROR}. Only “Sync now” works until it is fixed."),
    }.get(st, ("bad", st))


def fmt_dur(sec):
    if sec is None:
        return "—"
    sec = int(sec)
    h, m = divmod(sec // 60, 60)
    return f"{h} h {m} min" if h else f"{m} min" if m else f"{sec} s"


def progress_html(run):
    """Live detail for a running sync, from rclone's periodic stats (every 10 s)."""
    p = run.get("progress")
    started = parse_iso(run["started"])
    elapsed = fmt_dur((now() - started).total_seconds())
    if not p:
        return (f"<div class='prog'><b>Listing the Drive folder…</b> ({elapsed} so far). rclone lists every "
                "file first, then compares with the NAS and copies what's new or changed.</div>")
    tb, b = p.get("totalBytes") or 0, p.get("bytes") or 0
    tt, t = p.get("totalTransfers") or 0, p.get("transfers") or 0
    tc, c = p.get("totalChecks") or 0, p.get("checks") or 0
    pct = (100 * b / tb) if tb else (100 if tt == t else 0)
    eta = p.get("eta")
    parts = [
        f"<b>{t:,} of {tt:,} files copied</b> · {fmt_bytes(b)} of {fmt_bytes(tb)}" if tt else
        "<b>Nothing to copy so far</b>",
        f"{fmt_bytes(p.get('speed') or 0)}/s" if t < tt else "",
        f"about {fmt_dur(eta)} left" if eta and t < tt else "",
    ]
    lines = [" · ".join(x for x in parts if x),
             f"Checked against the NAS: {c:,} of {tc:,} files" if tc else "",
             f"Errors so far: {p.get('errors')}" if p.get("errors") else "",
             f"Running for {elapsed}"]
    cur = "".join(
        "<li>{} <span class='sub'>{}% of {}</span></li>".format(
            html.escape(x.get("name") or ""), x.get("percentage") or 0, fmt_bytes(x.get("size") or 0))
        for x in p.get("transferring") or [])
    return (f"<div class='prog'><div class='bar'><div style='width:{pct:.1f}%'></div></div>"
            + "<br>".join(x for x in lines if x)
            + (f"<div style='margin-top:.6em'>Copying now:</div><ul>{cur}</ul>" if cur else "")
            + "<div class='sub' style='margin-top:.4em'>Totals grow while rclone is still finding files. "
              "Updates every 15 s.</div></div>")


def page():
    st = overall()
    cls, text = status_text(st)
    with lock:
        runs = json.loads(json.dumps(STATE["runs"]))
        nxt = STATE.get("next_run")
    rows = []
    for r in runs:
        rows.append(
            "<tr><td>{}</td><td class='{}'>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>".format(
                html.escape(local(r.get("started"))),
                {"ok": "ok", "running": "busy"}.get(r.get("status"), "bad"),
                html.escape(r.get("status", "")),
                html.escape(r.get("trigger", "")),
                r.get("copied", "—"),
                html.escape(fmt_bytes(r.get("bytes", 0))) if "bytes" in r else "—",
                r.get("removed", "—"),
                html.escape(r.get("error", "")),
            ))
    last_log = html.escape("\n".join(runs[0].get("log", []))) if runs else ""
    refresh = "<meta http-equiv='refresh' content='15'>" if st in ("running", "waiting") else ""
    sa = service_account_email() or "—"
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>Google Drive → NAS</title>
<meta name="viewport" content="width=device-width, initial-scale=1">{refresh}
<style>
body{{font:15px/1.45 -apple-system,system-ui,sans-serif;max-width:980px;margin:2em auto;padding:0 1em;color:#222}}
h1{{font-size:1.4em;margin-bottom:.2em}} .sub{{color:#666;margin-top:0}}
.banner{{padding:.8em 1em;border-radius:8px;font-weight:600;margin:1em 0}}
.banner.ok{{background:#e5f6e8;color:#14642a}} .banner.bad{{background:#fde8e8;color:#8a1c1c}} .banner.busy{{background:#e8f0fd;color:#1c3f8a}}
td.ok{{color:#14642a}} td.bad{{color:#8a1c1c}} td.busy{{color:#1c3f8a}}
form{{display:inline}} button{{font:inherit;padding:.45em 1em;border-radius:6px;border:1px solid #888;background:#fff;cursor:pointer;color:#222}}
table{{border-collapse:collapse;width:100%;margin-top:1em;font-size:.92em}} th,td{{text-align:left;padding:.35em .5em;border-bottom:1px solid #eee;vertical-align:top}}
.prog{{margin:-.4em 0 1em;padding:.8em 1em;border:1px solid #cfdcf5;border-radius:8px}} .prog ul{{margin:.2em 0;padding-left:1.2em}}
.bar{{height:8px;background:#e6e6e6;border-radius:4px;margin-bottom:.6em;overflow:hidden}} .bar div{{height:100%;background:#3b6fd6}}
pre{{background:#f6f6f6;padding:1em;overflow:auto;max-height:420px;font-size:.82em}}
@media (prefers-color-scheme:dark){{body{{background:#161616;color:#ddd}} pre{{background:#222}} button{{background:#222;color:#ddd}} th,td{{border-color:#333}} .sub{{color:#999}}}}
</style></head><body>
<h1>Google Drive → NAS</h1>
<p class="sub">{html.escape(FOLDER_LABEL)} → {html.escape(DEST_LABEL)} · {html.escape(schedule_text())} · read-only, as {html.escape(sa)}</p>
<div class="banner {cls}">{html.escape(text)}</div>
{progress_html(runs[0]) if st == "running" and runs else ""}
<p><form method="post" action="/sync"><button>Sync now</button></form></p>
<p class="sub">Next scheduled run: {html.escape(local(nxt))}<br>
Files removed or changed on Drive are kept on the NAS in “{REMOVED_NAME}/&lt;run time&gt;”.</p>
<table><tr><th>Started</th><th>Result</th><th>Trigger</th><th>Copied</th><th>Size</th><th>Moved aside</th><th>Error</th></tr>
{''.join(rows) or '<tr><td colspan=7>No runs yet</td></tr>'}</table>
<h2 style="font-size:1.1em;margin-top:2em">Latest run log</h2><pre>{last_log or 'No runs yet'}</pre>
</body></html>"""


class Handler(BaseHTTPRequestHandler):
    server_version = "gdrive-sync"

    def log_message(self, fmt, *args):
        pass

    def send(self, code, body, ctype="text/html; charset=utf-8", headers=None):
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.partition("?")[0]
        if path == "/":
            return self.send(200, page())
        if path in ("/api/status", "/healthz"):
            st = overall()
            with lock:
                last = dict(STATE["runs"][0]) if STATE["runs"] else None
                nxt = STATE.get("next_run")
            if last:
                last.pop("log", None)
            body = json.dumps({"status": st, "last_run": last, "next_run": nxt})
            healthy = st in ("ok", "running", "waiting")
            return self.send(200 if path == "/api/status" or healthy else 503, body, "application/json")
        self.send(404, "Not found", "text/plain")

    def do_POST(self):
        if self.path != "/sync":
            return self.send(404, "Not found", "text/plain")
        origin = self.headers.get("Origin")
        if origin and urllib.parse.urlparse(origin).netloc.lower() != (self.headers.get("Host") or "").lower():
            return self.send(403, "Cross-site request refused", "text/plain")
        manual_event.set()
        time.sleep(0.5)
        self.send(303, "", headers={"Location": "/"})


def on_stop(signum, _frame):
    """docker stop sends SIGTERM to PID 1 (this process). Pass it to rclone so it finishes the file
    it is writing and exits, record the run as interrupted, then exit."""
    proc = current_proc
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
    with lock:
        for r in STATE["runs"]:
            if r.get("status") == "running":
                r.update({"status": "failed", "error": "Interrupted (container stopped)", "finished": iso(now())})
                r.pop("progress", None)
        save_state()
    os._exit(0)


def main():
    signal.signal(signal.SIGTERM, on_stop)
    signal.signal(signal.SIGINT, on_stop)
    os.makedirs(CONFIG_DIR, exist_ok=True)
    for r in STATE["runs"]:
        if r.get("status") == "running":
            r.update({"status": "failed", "error": "Interrupted (container restarted)"})
    save_state()
    threading.Thread(target=scheduler, daemon=True).start()
    threading.Thread(target=manual_runner, daemon=True).start()
    print(f"gdrive-sync on :8080, {schedule_text()}, folder {FOLDER_ID}, as {service_account_email() or '(no key)'}",
          flush=True)
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()


if __name__ == "__main__":
    main()
