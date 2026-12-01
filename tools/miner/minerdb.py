#!/usr/bin/env python3
"""minerdb.py — sqlite state layer for the beautification miner harness.

All state lives in build/miner/miner.db (gitignored). The database is the
single coordination point between concurrent devin-worker threads and the
serial integration loop, so every claim/verdict transition happens inside a
BEGIN IMMEDIATE transaction.
"""
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS units(
  id INTEGER PRIMARY KEY,
  image TEXT NOT NULL,
  file TEXT NOT NULL,           -- repo-relative path of the function file
  func_name TEXT NOT NULL,      -- c name inside the file
  addr INTEGER NOT NULL,        -- analysis-space address
  lines INTEGER NOT NULL,
  score REAL NOT NULL,          -- ugliness score; higher mined first
  status TEXT NOT NULL DEFAULT 'queued',
    -- queued -> claimed -> worker_done/failed/deferred -> integrating -> done/failed
    -- noop: file already clean, miner legitimately changed nothing
  attempts INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  UNIQUE(image, file)
);
CREATE INDEX IF NOT EXISTS units_status_score ON units(status, score DESC);

CREATE TABLE IF NOT EXISTS sessions(
  id INTEGER PRIMARY KEY,
  unit_id INTEGER NOT NULL,
  worker TEXT NOT NULL,
  attempt INTEGER NOT NULL,
  started_at REAL NOT NULL,
  ended_at REAL,
  exit_code INTEGER,
  wall_sec REAL,
  prompt_tokens INTEGER,
  completion_tokens INTEGER,
  cached_tokens INTEGER,
  export_path TEXT,
  verdict TEXT,                 -- accepted/noop/gate_fail/devin_fail/timeout
  gate_failures TEXT            -- json list of failed gate names
);

CREATE TABLE IF NOT EXISTS integrations(
  id INTEGER PRIMARY KEY,
  unit_id INTEGER NOT NULL,
  at REAL NOT NULL,
  commit_hash TEXT,
  probe_ok INTEGER,
  probe_json TEXT,
  detail TEXT
);

CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY,
  at REAL NOT NULL,
  worker TEXT,
  kind TEXT NOT NULL,           -- claim/verdict/integrate/backoff/error/breaker
  msg TEXT
);

CREATE TABLE IF NOT EXISTS kv(
  key TEXT PRIMARY KEY,
  value TEXT
);
"""


class MinerDB:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._path = path
        self._local = threading.local()
        # schema init on this thread's connection
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=30000")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    @property
    def conn(self):
        # one connection per thread: the sqlite3 module connection object is
        # not safe for concurrent use even with check_same_thread=False, and
        # WAL mode handles cross-connection concurrency natively.
        c = getattr(self._local, "conn", None)
        if c is None:
            c = sqlite3.connect(str(self._path), timeout=60, check_same_thread=False)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA busy_timeout=30000")
            self._local.conn = c
        return c

    def close(self):
        c = getattr(self._local, "conn", None)
        if c is not None:
            c.close()
            self._local.conn = None

    def event(self, kind: str, msg: str, worker: str | None = None):
        with self.conn:
            self.conn.execute(
                "INSERT INTO events(at, worker, kind, msg) VALUES(?,?,?,?)",
                (time.time(), worker, kind, msg[:2000]),
            )

    def upsert_unit(self, image, file, func_name, addr, lines, score):
        now = time.time()
        with self.conn:
            self.conn.execute(
                """INSERT INTO units(image,file,func_name,addr,lines,score,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?)
                   ON CONFLICT(image,file) DO UPDATE SET
                     lines=excluded.lines, score=excluded.score,
                     func_name=excluded.func_name, addr=excluded.addr, updated_at=excluded.updated_at""",
                (image, file, func_name, addr, lines, score, now, now),
            )

    def claim_unit(self, worker: str):
        """Atomically claim the highest-score queued unit. Returns row or None."""
        now = time.time()
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            row = self.conn.execute(
                "SELECT * FROM units WHERE status='queued' ORDER BY score DESC, id LIMIT 1"
            ).fetchone()
            if row is None:
                self.conn.execute("COMMIT")
                return None
            self.conn.execute(
                "UPDATE units SET status='claimed', attempts=attempts+1, updated_at=? WHERE id=?",
                (now, row["id"]),
            )
            self.conn.execute("COMMIT")
            return dict(row)

    def set_unit_status(self, unit_id: int, status: str, last_error: str | None = None):
        with self.conn:
            self.conn.execute(
                "UPDATE units SET status=?, last_error=?, updated_at=? WHERE id=?",
                (status, last_error, time.time(), unit_id),
            )

    def record_session(self, unit_id, worker, attempt, started_at, **kw):
        cols = ["unit_id", "worker", "attempt", "started_at"]
        vals = [unit_id, worker, attempt, started_at]
        for k in ("ended_at", "exit_code", "wall_sec", "prompt_tokens", "completion_tokens",
                  "cached_tokens", "export_path", "verdict", "gate_failures"):
            if k in kw:
                cols.append(k)
                vals.append(kw[k])
        q = f"INSERT INTO sessions({','.join(cols)}) VALUES({','.join('?' * len(cols))})"
        with self.conn:
            cur = self.conn.execute(q, vals)
            return cur.lastrowid

    def record_integration(self, unit_id, commit_hash, probe_ok, probe_json, detail):
        with self.conn:
            self.conn.execute(
                "INSERT INTO integrations(unit_id,at,commit_hash,probe_ok,probe_json,detail) VALUES(?,?,?,?,?,?)",
                (unit_id, time.time(), commit_hash, int(probe_ok), probe_json, (detail or "")[:4000]),
            )

    def counts(self):
        out = {}
        for row in self.conn.execute("SELECT status, COUNT(*) c FROM units GROUP BY status"):
            out[row["status"]] = row["c"]
        return out

    def token_totals(self):
        row = self.conn.execute(
            "SELECT COALESCE(SUM(prompt_tokens),0) p, COALESCE(SUM(completion_tokens),0) c,"
            " COALESCE(SUM(cached_tokens),0) ca, COUNT(*) n FROM sessions"
        ).fetchone()
        return dict(row)

    def recent_events(self, limit=30):
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))]

    def spooled_units(self):
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM units WHERE status='worker_done' ORDER BY updated_at, id")]

    def kv_get(self, key, default=None):
        row = self.conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def kv_set(self, key, value):
        with self.conn:
            self.conn.execute(
                "INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)),
            )
