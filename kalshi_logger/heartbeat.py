"""Discord heartbeat and stale-data alert (monitoring only; it reads the database and never changes it).

* daily: rows logged in the last 24 hours, the last write, disk space left and how long until it fills.
* check (every 15 minutes): if nothing has been written for 2 hours, send an alert; repeat it every 6
  hours while it lasts, and say when writing resumes.

Runs from its own systemd timers on the server, separately from the logger, so it still alerts if the
logger has stopped. The Discord webhook URL goes in .env as DISCORD_WEBHOOK_URL (never in code). A
webhook can only post messages to the one channel it was made for.
"""
import json
import logging
import os
import shutil
import time
from datetime import datetime

import requests

from . import config, db
from .runner import SingleInstanceLock

log = logging.getLogger(__name__)

STALE_SEC = 2 * 3600
REPEAT_ALERT_SEC = 6 * 3600
STATE_FILE = config.DATA_DIR / "heartbeat_state.json"
DISK_HISTORY_DAYS = 8

# Live-logging tables: (label, how to count rows since t). Each uses an index or a small table.
COUNTS = [
    ("market snapshots", "SELECT COUNT(*) FROM scan_snapshots WHERE scan_id >= "
                         "(SELECT COALESCE(MIN(scan_id), 1e18) FROM scans WHERE started_ts >= ?)"),
    ("crypto fair values", "SELECT COUNT(*) FROM crypto_fv WHERE ts >= ?"),
    ("order-book snapshots", "SELECT COUNT(*) FROM book_snapshots WHERE ts >= ?"),
    ("in-game snapshots", "SELECT COUNT(*) FROM game_snapshots WHERE ts >= ?"),
    ("far-strike crypto", "SELECT COUNT(*) FROM crypto_far WHERE ts >= ?"),
    ("paper orders", "SELECT COUNT(*) FROM paper_orders WHERE placed_ts >= ?"),
    ("paper fills", "SELECT COUNT(*) FROM paper_fills WHERE ts >= ?"),
]


def last_write(conn):
    """Most recent time the logger wrote data (cheap: indexed or tiny lookups)."""
    q = [
        "SELECT MAX(ts) FROM crypto_fv",
        "SELECT MAX(ts) FROM scan_snapshots WHERE scan_id = (SELECT MAX(scan_id) FROM scans)",
        "SELECT MAX(placed_ts) FROM paper_orders",
        "SELECT MAX(ts) FROM paper_fills WHERE rowid > (SELECT COALESCE(MAX(rowid), 0) - 1000 FROM paper_fills)",
    ]
    vals = []
    for sql in q:
        try:
            vals.append(conn.execute(sql).fetchone()[0])
        except Exception:
            pass
    vals = [v for v in vals if v]
    return max(vals) if vals else None


def _load_state():
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_state(state):
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    os.replace(tmp, STATE_FILE)


def _ago(sec):
    if sec is None:
        return "never"
    if sec < 3600:
        return f"{sec / 60:.0f} min ago"
    if sec < 2 * 86400:
        return f"{sec / 3600:.1f} h ago"
    return f"{sec / 86400:.1f} days ago"


def _when(ts):
    return datetime.fromtimestamp(ts).strftime("%a %b %d %H:%M %Z").strip() if ts else "never"


def disk_forecast(history, used, total, now):
    """Days until the disk is full and until the 70% warning, from the growth in `history` (list of
    [ts, used_bytes], oldest first). None if there isn't enough history or the disk isn't growing."""
    pts = [p for p in history if now - p[0] <= DISK_HISTORY_DAYS * 86400]
    if len(pts) < 2 or pts[-1][0] - pts[0][0] < 12 * 3600:
        return None, None
    rate = (pts[-1][1] - pts[0][1]) / (pts[-1][0] - pts[0][0])   # bytes per second
    if rate <= 0:
        return None, None
    full = (total - used) / rate / 86400
    warn_at = total * config.DISK_WARN_FRACTION
    warn = max(0.0, (warn_at - used) / rate / 86400)
    return full, warn


def logger_running():
    lock = SingleInstanceLock(config.PID_FILE)
    running = not lock.acquire()
    if lock.handle:
        lock.handle.close()
    return running


def send(text):
    url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not url:
        print("No DISCORD_WEBHOOK_URL in .env; message not sent:\n" + text)
        return False
    payload = {"content": text[:1990], "allowed_mentions": {"parse": []}}
    for attempt in range(3):
        r = requests.post(url, json=payload, timeout=20, headers={"User-Agent": config.USER_AGENT})
        if r.status_code in (200, 204):
            return True
        if r.status_code == 429:
            time.sleep(min(float((r.json() or {}).get("retry_after", 2)), 30))
            continue
        log.warning("Discord webhook returned HTTP %s: %s", r.status_code, r.text[:200])
        return False
    return False


def daily_text(conn, now=None, state=None):
    now = int(now or time.time())
    state = state if state is not None else {}
    since = now - 86400
    counts = []
    for label, sql in COUNTS:
        try:
            counts.append((label, conn.execute(sql, (since,)).fetchone()[0] or 0))
        except Exception:
            counts.append((label, None))
    total_rows = sum(c for _, c in counts if c)
    lw = last_write(conn)
    disk = shutil.disk_usage(config.DB_PATH.parent if config.DB_PATH.parent.exists() else config.ROOT)
    hist = state.setdefault("disk", [])
    hist.append([now, disk.used])
    del hist[:-DISK_HISTORY_DAYS * 2]
    full, warn = disk_forecast(hist, disk.used, disk.total, now)
    gaps = conn.execute("SELECT job, start_ts, end_ts, reason FROM gaps WHERE end_ts >= ? ORDER BY start_ts",
                        (since,)).fetchall()
    stale = lw is None or now - lw > STALE_SEC
    lines = [("⚠️ " if stale or not logger_running() else "✅ ") + f"**Kalshi logger daily heartbeat** ({_when(now)})",
             f"Logger: {'running' if logger_running() else '**NOT running**'}. "
             f"Last write: {_when(lw)} ({_ago(now - lw if lw else None)}).",
             f"Rows logged in the last 24 h: **{total_rows:,}** — "
             + ", ".join(f"{label} {c:,}" if c is not None else f"{label} n/a" for label, c in counts if c != 0),
             f"Disk: {disk.free / 1e9:.1f} GB free of {disk.total / 1e9:.1f} GB "
             f"({disk.used / disk.total * 100:.0f}% used). "
             + (f"At the current rate: full in ~{full:.0f} days, 70% warning in ~{warn:.0f} days."
                if full is not None else "Fill-up estimate needs another day of history.")]
    if disk.used / disk.total >= config.DISK_WARN_FRACTION:
        lines.append("⚠️ Disk over 70%: time to resize to the $12 plan (SERVER.md).")
    if gaps:
        lines.append(f"Data gaps in the last 24 h: {len(gaps)} — " + "; ".join(
            f"{g['job']} {(g['end_ts'] - g['start_ts']) / 60:.0f} min ({g['reason'][:60]})" for g in gaps[:5]))
    if config.LAST_BACKUP_FILE.exists():
        lines.append("Last backup: " + config.LAST_BACKUP_FILE.read_text(encoding="utf-8").strip())
    return "\n".join(lines)


def run_daily():
    conn = db.connect()
    state = _load_state()
    text = daily_text(conn, state=state)
    _save_state(state)
    send(text)
    print(text)
    return 0


def run_check(now=None):
    """Alert if nothing has been written for 2 hours; repeat every 6 hours; say when it's back."""
    now = int(now or time.time())
    conn = db.connect()
    state = _load_state()
    lw = last_write(conn)
    stale = lw is None or now - lw > STALE_SEC
    if stale:
        since = state.get("alert_since")
        if not since or now - state.get("alert_sent", 0) >= REPEAT_ALERT_SEC:
            running = logger_running()
            text = (f"🚨 **Kalshi logger: no data written for {_ago(now - lw if lw else None).replace(' ago', '')}** "
                    f"(last write {_when(lw)}). Logger process: {'running' if running else 'NOT running'}. "
                    "Check with server_status.bat.")
            if send(text):
                state["alert_sent"] = now
            state.setdefault("alert_since", now)
    elif state.get("alert_since"):
        down = now - state["alert_since"]
        send(f"✅ Kalshi logger is writing again (last write {_when(lw)}); the alert started {_ago(down)}.")
        state.pop("alert_since", None)
        state.pop("alert_sent", None)
    _save_state(state)
    return 0
