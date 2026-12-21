"""SQLite (stdlib sqlite3) storage for the rider-recruitment workbench demo.

WAL mode, one short-lived connection per operation, explicit transactions.
Quota claim is a single conditional UPDATE ... WHERE taken < capacity inside
BEGIN IMMEDIATE, so concurrent threads cannot oversell a slot.
"""
import json
import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

CANDIDATE_STATUSES = [
    "new", "collecting", "complete", "booked",
    "interviewed", "hired", "rejected", "handoff",
]

# Explicit state machine: legal target statuses per current status.
ALLOWED = {
    "new": {"collecting", "rejected"},
    "collecting": {"complete", "rejected", "handoff"},
    "complete": {"booked", "rejected", "handoff"},
    "booked": {"interviewed", "rejected", "handoff"},
    "interviewed": {"hired", "rejected", "handoff"},
    "hired": {"handoff"},
    "rejected": set(),
    "handoff": set(),
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS candidates (
  id TEXT PRIMARY KEY,
  name_token TEXT NOT NULL,
  phone_token TEXT NOT NULL,
  name_masked TEXT NOT NULL,
  phone_masked TEXT NOT NULL,
  status TEXT NOT NULL,
  reject_reason TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS stations (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  lat REAL NOT NULL,
  lng REAL NOT NULL,
  open_quota INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS slots (
  station_id TEXT NOT NULL,
  slot_start TEXT NOT NULL,
  capacity INTEGER NOT NULL,
  taken INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (station_id, slot_start)
);
CREATE TABLE IF NOT EXISTS bookings (
  id TEXT PRIMARY KEY,
  candidate_id TEXT NOT NULL,
  station_id TEXT NOT NULL,
  slot_start TEXT NOT NULL,
  status TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id TEXT NOT NULL UNIQUE,
  event_type TEXT NOT NULL,
  payload TEXT NOT NULL,
  idempotency_key TEXT NOT NULL UNIQUE,
  status TEXT NOT NULL DEFAULT 'pending',
  attempts INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  created_at TEXT NOT NULL,
  delivered_at TEXT
);
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  actor TEXT NOT NULL,
  action TEXT NOT NULL,
  candidate_id TEXT,
  token TEXT,
  reason TEXT,
  detail TEXT
);
"""


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_id(prefix):
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


class NotFound(Exception):
    pass


class Conflict(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


class QuotaExhausted(Exception):
    pass


class Store:
    def __init__(self, path):
        self.path = path
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
        finally:
            conn.close()

    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000")
        return conn

    @contextmanager
    def _tx(self):
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def _read(self, sql, args=()):
        conn = self._connect()
        try:
            return [dict(r) for r in conn.execute(sql, args).fetchall()]
        finally:
            conn.close()

    # ---- outbox events -------------------------------------------------
    def _add_event(self, conn, event_type, data):
        event_id = "evt-" + uuid.uuid4().hex[:16]
        payload = {
            "event_id": event_id,
            "event_type": event_type,
            "occurred_at": now_iso(),
            "data": data,
        }
        conn.execute(
            "INSERT INTO outbox_events (event_id, event_type, payload, idempotency_key, status, created_at)"
            " VALUES (?,?,?,?, 'pending', ?)",
            (event_id, event_type, json.dumps(payload, ensure_ascii=False, sort_keys=True),
             event_id, payload["occurred_at"]),
        )
        return payload

    def pending_events(self, limit=100):
        return self._read(
            "SELECT * FROM outbox_events WHERE status='pending' ORDER BY id LIMIT ?", (limit,)
        )

    def list_events(self):
        rows = self._read("SELECT * FROM outbox_events ORDER BY id")
        for r in rows:
            r["payload"] = json.loads(r["payload"])
        return rows

    def mark_event(self, row_id, result):
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if result.get("ok"):
                conn.execute(
                    "UPDATE outbox_events SET status='delivered', attempts=attempts+?, delivered_at=?, last_error=NULL WHERE id=?",
                    (result.get("attempts", 1), now_iso(), row_id),
                )
            else:
                conn.execute(
                    "UPDATE outbox_events SET status='failed', attempts=attempts+?, last_error=? WHERE id=?",
                    (result.get("attempts", 1), str(result.get("error") or result.get("status")), row_id),
                )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def reset_event_to_pending(self, event_id):
        """Test helper: simulate a crash after send, before the row was marked delivered."""
        conn = self._connect()
        try:
            conn.execute("UPDATE outbox_events SET status='pending' WHERE event_id=?", (event_id,))
        finally:
            conn.close()

    # ---- candidates ----------------------------------------------------
    def create_candidate(self, name_token, phone_token, name_masked, phone_masked):
        cid = new_id("cand")
        ts = now_iso()
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO candidates (id, name_token, phone_token, name_masked, phone_masked, status, created_at, updated_at)"
                " VALUES (?,?,?,?,?, 'new', ?, ?)",
                (cid, name_token, phone_token, name_masked, phone_masked, ts, ts),
            )
            self._add_event(conn, "candidate.created", {"candidate_id": cid, "status": "new"})
        return self.get_candidate(cid)

    def get_candidate(self, cid):
        rows = self._read("SELECT * FROM candidates WHERE id=?", (cid,))
        if not rows:
            raise NotFound(f"candidate {cid} not found")
        return rows[0]

    def list_candidates(self, status=None):
        if status:
            return self._read("SELECT * FROM candidates WHERE status=? ORDER BY created_at, id", (status,))
        return self._read("SELECT * FROM candidates ORDER BY created_at, id")

    def _apply_status(self, conn, row, to, reason=None, force=False):
        if to not in CANDIDATE_STATUSES:
            raise Conflict("INVALID_STATUS", f"unknown status: {to}")
        if not force and to not in ALLOWED[row["status"]]:
            raise Conflict(
                "ILLEGAL_TRANSITION",
                f"illegal transition {row['status']} -> {to}; allowed: {sorted(ALLOWED[row['status']])}",
            )
        ts = now_iso()
        conn.execute(
            "UPDATE candidates SET status=?, updated_at=?, reject_reason=COALESCE(?, reject_reason) WHERE id=?",
            (to, ts, reason if to == "rejected" else None, row["id"]),
        )
        self._add_event(conn, "candidate.updated", {
            "candidate_id": row["id"], "from": row["status"], "to": to, "reason": reason,
        })
        if to == "complete" and not force:
            self._add_event(conn, "candidate.completed", {"candidate_id": row["id"]})
        if to == "handoff":
            self._add_event(conn, "handoff.requested", {"candidate_id": row["id"], "reason": reason})

    def transition_candidate(self, cid, to, reason=None):
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM candidates WHERE id=?", (cid,)).fetchone()
            if row is None:
                raise NotFound(f"candidate {cid} not found")
            self._apply_status(conn, dict(row), to, reason)
        return self.get_candidate(cid)

    # ---- stations / slots / bookings -----------------------------------
    def create_station(self, station_id, name, lat, lng, open_quota):
        with self._tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO stations (id, name, lat, lng, open_quota) VALUES (?,?,?,?,?)",
                (station_id, name, lat, lng, open_quota),
            )
        return self.get_station(station_id)

    def get_station(self, station_id):
        rows = self._read("SELECT * FROM stations WHERE id=?", (station_id,))
        if not rows:
            raise NotFound(f"station {station_id} not found")
        return rows[0]

    def list_stations(self):
        return self._read("SELECT * FROM stations ORDER BY id")

    def create_slot(self, station_id, slot_start, capacity):
        if capacity < 1:
            raise Conflict("INVALID_CAPACITY", "capacity must be >= 1")
        with self._tx() as conn:
            if conn.execute("SELECT 1 FROM stations WHERE id=?", (station_id,)).fetchone() is None:
                raise NotFound(f"station {station_id} not found")
            conn.execute(
                "INSERT INTO slots (station_id, slot_start, capacity, taken) VALUES (?,?,?,0)"
                " ON CONFLICT(station_id, slot_start) DO UPDATE SET capacity=excluded.capacity",
                (station_id, slot_start, capacity),
            )
        return self.get_slot(station_id, slot_start)

    def get_slot(self, station_id, slot_start):
        rows = self._read("SELECT * FROM slots WHERE station_id=? AND slot_start=?", (station_id, slot_start))
        if not rows:
            raise NotFound(f"slot {station_id} {slot_start} not found")
        return rows[0]

    def list_slots(self, station_id=None):
        if station_id:
            return self._read("SELECT * FROM slots WHERE station_id=? ORDER BY slot_start", (station_id,))
        return self._read("SELECT * FROM slots ORDER BY station_id, slot_start")

    def get_booking(self, bid):
        rows = self._read("SELECT * FROM bookings WHERE id=?", (bid,))
        if not rows:
            raise NotFound(f"booking {bid} not found")
        return rows[0]

    def list_bookings(self):
        return self._read("SELECT * FROM bookings ORDER BY created_at, id")

    def create_booking(self, candidate_id, station_id, slot_start):
        with self._tx() as conn:
            cand = conn.execute("SELECT * FROM candidates WHERE id=?", (candidate_id,)).fetchone()
            if cand is None:
                raise NotFound(f"candidate {candidate_id} not found")
            cand = dict(cand)
            if cand["status"] != "complete":
                raise Conflict(
                    "ILLEGAL_TRANSITION",
                    f"candidate must be complete before booking (current: {cand['status']})",
                )
            if conn.execute("SELECT 1 FROM stations WHERE id=?", (station_id,)).fetchone() is None:
                raise NotFound(f"station {station_id} not found")
            # Atomic quota claim: one conditional UPDATE decides the winner.
            cur = conn.execute(
                "UPDATE slots SET taken = taken + 1 WHERE station_id=? AND slot_start=? AND taken < capacity",
                (station_id, slot_start),
            )
            if cur.rowcount == 0:
                exists = conn.execute(
                    "SELECT 1 FROM slots WHERE station_id=? AND slot_start=?", (station_id, slot_start)
                ).fetchone()
                if exists is None:
                    raise NotFound(f"slot {station_id} {slot_start} not found")
                raise QuotaExhausted(f"slot {station_id} {slot_start} is full")
            cur = conn.execute(
                "UPDATE stations SET open_quota = open_quota - 1 WHERE id=? AND open_quota > 0",
                (station_id,),
            )
            if cur.rowcount == 0:
                raise QuotaExhausted(f"station {station_id} open_quota exhausted")
            bid = new_id("bk")
            ts = now_iso()
            conn.execute(
                "INSERT INTO bookings (id, candidate_id, station_id, slot_start, status, created_at, updated_at)"
                " VALUES (?,?,?,?, 'booked', ?, ?)",
                (bid, candidate_id, station_id, slot_start, ts, ts),
            )
            self._add_event(conn, "booking.created", {
                "booking_id": bid, "candidate_id": candidate_id,
                "station_id": station_id, "slot_start": slot_start,
            })
            self._apply_status(conn, cand, "booked")
        return self.get_booking(bid)

    def cancel_booking(self, bid):
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM bookings WHERE id=?", (bid,)).fetchone()
            if row is None:
                raise NotFound(f"booking {bid} not found")
            row = dict(row)
            if row["status"] != "booked":
                raise Conflict("ILLEGAL_TRANSITION", f"booking {bid} is {row['status']}, cannot cancel")
            ts = now_iso()
            conn.execute("UPDATE bookings SET status='cancelled', updated_at=? WHERE id=?", (ts, bid))
            conn.execute(
                "UPDATE slots SET taken = taken - 1 WHERE station_id=? AND slot_start=? AND taken > 0",
                (row["station_id"], row["slot_start"]),
            )
            conn.execute("UPDATE stations SET open_quota = open_quota + 1 WHERE id=?", (row["station_id"],))
            self._add_event(conn, "booking.cancelled", {
                "booking_id": bid, "candidate_id": row["candidate_id"],
                "station_id": row["station_id"], "slot_start": row["slot_start"],
            })
            cand = conn.execute("SELECT * FROM candidates WHERE id=?", (row["candidate_id"],)).fetchone()
            if cand is not None and cand["status"] == "booked":
                self._apply_status(conn, dict(cand), "complete", force=True)
        return self.get_booking(bid)

    # ---- audit ---------------------------------------------------------
    def add_audit(self, actor, action, candidate_id=None, token=None, reason=None, detail=None):
        conn = self._connect()
        try:
            cur = conn.execute(
                "INSERT INTO audit (ts, actor, action, candidate_id, token, reason, detail) VALUES (?,?,?,?,?,?,?)",
                (now_iso(), actor, action, candidate_id, token, reason, detail),
            )
            return cur.lastrowid
        finally:
            conn.close()

    def list_audit(self):
        return self._read("SELECT * FROM audit ORDER BY id")


_LOCK = threading.Lock()
_DEFAULT = None


def default_store():
    """Process-wide store; path comes from CLAW_DB_PATH (default data/rider.db)."""
    global _DEFAULT
    with _LOCK:
        if _DEFAULT is None:
            _DEFAULT = Store(os.environ.get("CLAW_DB_PATH", "data/rider.db"))
        return _DEFAULT


def reset_default(path=None):
    """Test helper: drop the cached store so the next call re-reads CLAW_DB_PATH."""
    global _DEFAULT
    with _LOCK:
        _DEFAULT = Store(path) if path else None
