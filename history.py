#!/usr/bin/env python3
"""Long-term metric history for the cluster aggregator.

Persists the values the dashboard checks to a local SQLite file so they can
be charted over months, not just the live 5-minute rolling window. Two
resolutions:

  - raw samples: one row per scrape per metric, kept HISTORY_RAW_S seconds
    (default 1h) — spike-level detail for short zoom-ins;
  - 1-minute rollups (min/avg/max): kept HISTORY_RETENTION_DAYS
    (default 90) — the 3-month trend line, ~130k rows per node.

Imported only by aggregate.py — never by collector.py, which is piped to
remote nodes as plain source and must stay self-contained.

Config via environment:
  HISTORY_DB              sqlite file path       (default: history.db next to this file)
  HISTORY_RAW_S           raw-sample retention   (default 3600)
  HISTORY_RETENTION_DAYS  rollup retention       (default 90)
  HISTORY_ENABLED         set to 0 to disable    (default on)
"""
import os
import sqlite3
import sys
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("HISTORY_DB", os.path.join(HERE, "history.db"))
RAW_TTL_S = float(os.environ.get("HISTORY_RAW_S", "3600"))
RETENTION_DAYS = float(os.environ.get("HISTORY_RETENTION_DAYS", "90"))
RETENTION_S = RETENTION_DAYS * 86400.0
ENABLED = os.environ.get("HISTORY_ENABLED", "1") != "0"

FLUSH_S = 2.0      # buffered rows are written at most this often
ROLLUP_S = 60      # rollup bucket size in seconds
MAX_POINTS = 800   # cap on series length returned by query()

# The values the dashboard checks, keyed the same way the UI names them.
# Mirrors the client-side math in web/index.html (sysMemUsed subtracts the
# model's VRAM reservation from used system memory — GB10 unified memory).
# GB10 nodes have a single GPU, so GPU 0 is the node's story; gpu.proc mem
# is folded into `mem` the same way the dashboard does it.
METRICS = ("gpu", "cpu", "mem", "temp", "power", "power_total", "model",
           "uptime")

_buf = []                          # (ts, node, key, value) rows waiting to be written
_buf_lock = threading.Lock()
_db_lock = threading.Lock()        # serializes all access to _conn
_conn = None

_SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
  ts   REAL NOT NULL,
  node TEXT NOT NULL,
  key  TEXT NOT NULL,
  value REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_samples_key_ts ON samples(key, node, ts);
CREATE INDEX IF NOT EXISTS idx_samples_ts ON samples(ts);
CREATE TABLE IF NOT EXISTS rollups (
  ts   INTEGER NOT NULL,             -- bucket start, floor(ts / 60) * 60
  node TEXT NOT NULL,
  key  TEXT NOT NULL,
  lo   REAL NOT NULL,
  avg  REAL NOT NULL,
  hi   REAL NOT NULL,
  n    INTEGER NOT NULL,
  PRIMARY KEY (ts, node, key)
);
"""


def extract(doc):
    """A scraped node doc -> [(key, value), ...], None values dropped."""
    out = []
    g = (doc.get("gpus") or [{}])[0]
    if g.get("util_pct") is not None:
        out.append(("gpu", float(g["util_pct"])))
    if g.get("temp_c") is not None:
        out.append(("temp", float(g["temp_c"])))
    if doc.get("cpu_util_pct") is not None:
        out.append(("cpu", float(doc["cpu_util_pct"])))
    if doc.get("power_w") is not None:
        out.append(("power", float(doc["power_w"])))
    total, avail = doc.get("mem_total_gib"), doc.get("mem_available_gib")
    if total and avail is not None:
        vram = (g.get("mem_used_mib") or 0) / 1024.0
        out.append(("mem", max(0.0, total - avail - vram) / total * 100.0))
    m = doc.get("model") or {}
    out.append(("model", 1.0 if m.get("healthy") else 0.0))
    if doc.get("uptime_s") is not None:
        out.append(("uptime", float(doc["uptime_s"])))
    # Full-board power from the SPBM controller when its driver is loaded
    # (dc_input = full DC input, sys_total = whole board) — distinct from the
    # nvidia-smi GPU-only `power` metric above, so both are chartable.
    rails = doc.get("power_rails") or {}
    total = rails.get("dc_input", rails.get("sys_total"))
    if total is not None:
        out.append(("power_total", float(total)))
    return out


def record(node, doc, ts=None):
    """Queue one scraped doc's metrics. Never raises, never blocks on I/O."""
    if not ENABLED:
        return
    rows = [((ts or time.time()), node, k, v) for k, v in extract(doc)]
    with _buf_lock:
        _buf.extend(rows)


def start():
    """Open the database and launch the flush/rollup/prune thread."""
    global _conn
    if not ENABLED:
        return None
    _conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    _conn.execute("PRAGMA journal_mode=WAL")
    _conn.execute("PRAGMA synchronous=NORMAL")
    with _db_lock:
        _conn.executescript(_SCHEMA)
        _conn.commit()
    threading.Thread(target=_loop, daemon=True).start()
    return _conn


# --------------------------------------------------------------------------
# Background flush / rollup / prune
# --------------------------------------------------------------------------

def _flush():
    with _buf_lock:
        if not _buf:
            return
        rows, _buf[:] = _buf[:], []
    with _db_lock:
        _conn.executemany(
            "INSERT INTO samples(ts, node, key, value) VALUES (?, ?, ?, ?)", rows)
        _conn.commit()


def _rollup(bucket_start):
    """Min/avg/max of one completed minute bucket, straight from raw rows."""
    with _db_lock:
        _conn.execute(
            """INSERT OR REPLACE INTO rollups(ts, node, key, lo, avg, hi, n)
               SELECT ?, node, key, MIN(value), AVG(value), MAX(value), COUNT(*)
               FROM samples WHERE ts >= ? AND ts < ? GROUP BY node, key""",
            (bucket_start, bucket_start, bucket_start + ROLLUP_S))
        _conn.commit()


def _prune(table, ttl_s, now):
    with _db_lock:
        _conn.execute(f"DELETE FROM {table} WHERE ts < ?", (now - ttl_s,))
        _conn.commit()


def _loop():
    last_minute = int(time.time() // ROLLUP_S)
    last_raw_prune = last_keep_prune = time.time()
    while True:
        time.sleep(FLUSH_S)
        try:
            _flush()
            now = time.time()
            minute = int(now // ROLLUP_S)
            if minute != last_minute:
                # The bucket that just completed; raw rows live ~1h, so they
                # are still on disk for this aggregation.
                _rollup(minute * ROLLUP_S - ROLLUP_S)
                last_minute = minute
            if now - last_raw_prune >= 3600:
                _prune("samples", RAW_TTL_S, now)
                last_raw_prune = now
            if now - last_keep_prune >= 86400:
                _prune("rollups", RETENTION_S, now)
                last_keep_prune = now
        except Exception:
            # History must never take the dashboard down; say something, then
            # keep going with the next tick.
            traceback.print_exc(file=sys.stderr)


# --------------------------------------------------------------------------
# Queries
# --------------------------------------------------------------------------

def query(metric="gpu", node=None, hours=6.0, now=None):
    """Downsampled series for one metric: {node: {ts, lo, avg, hi}} lists.

    Windows inside the raw-retention horizon come from the samples table
    (lo/hi equal the single value there); anything longer is served from
    1-minute rollups, further downsampled to at most ~MAX_POINTS buckets so
    a 90-day request stays a small JSON reply.
    """
    empty = {"metric": metric, "hours": hours, "step_s": 0, "nodes": {}}
    if _conn is None:
        empty["error"] = "history is disabled"
        return empty
    if metric not in METRICS:
        empty["error"] = f"unknown metric {metric!r}"
        return empty
    now = now or time.time()
    hours = max(0.02, min(float(hours), RETENTION_DAYS * 24))
    since = now - hours * 3600.0
    per_node = {}
    with _db_lock:
        if since >= now - RAW_TTL_S:
            sql = "SELECT ts, node, value FROM samples WHERE key = ? AND ts >= ?"
            args = [metric, since]
            if node:
                sql += " AND node = ?"
                args.append(node)
            for ts, n, v in _conn.execute(sql + " ORDER BY ts", args):
                s = per_node.setdefault(n, ([], [], [], []))
                s[0].append(ts); s[1].append(v); s[2].append(v); s[3].append(v)
            return {"metric": metric, "hours": hours, "step_s": 1,
                    "nodes": _pack(per_node)}
        sql = "SELECT ts, node, lo, avg, hi, n FROM rollups WHERE key = ? AND ts >= ?"
        args = [metric, since]
        if node:
            sql += " AND node = ?"
            args.append(node)
        # Keep the reply bounded: whole-minute buckets, ~600 max.
        step = ROLLUP_S * max(1, int(hours * 3600 / (ROLLUP_S * 600)))
        acc = {}   # (node, bucket) -> [min lo, weighted avg sum, weight, max hi]
        for ts, n, lo, avg, hi, n_s in _conn.execute(sql + " ORDER BY ts", args):
            b = int(ts // step) * step
            a = acc.setdefault((n, b), [lo, 0.0, 0, hi])
            a[0] = min(a[0], lo)
            a[1] += avg * n_s
            a[2] += n_s
            a[3] = max(a[3], hi)
        for (n, b) in sorted(acc):
            lo, wsum, wtot, hi = acc[(n, b)]
            s = per_node.setdefault(n, ([], [], [], []))
            s[0].append(b); s[1].append(lo); s[2].append(wsum / wtot); s[3].append(hi)
    return {"metric": metric, "hours": hours, "step_s": step,
            "nodes": _pack(per_node)}


def _pack(per_node):
    return {n: {"ts": s[0], "lo": s[1], "avg": s[2], "hi": s[3]}
            for n, s in per_node.items()}
