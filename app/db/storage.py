"""Library storage wrapper.

One instance per library (old / new).  Two interchangeable drivers:

* PostgreSQL (psycopg) when running under Docker Compose;
* SQLite (stdlib) for the local verification harness.

Each library keeps its own connection / file / volume, so the two
libraries are fully isolated containers with independent data volumes.
"""
from __future__ import annotations

import os
import sqlite3
import threading
from datetime import datetime, timezone

from .schema import FIXTURES, PG_DDL, SQLITE_DDL


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class DomainError(Exception):
    """Base class for expected business-level rejections."""

    status = 400


class NotFound(DomainError):
    status = 404


class Conflict(DomainError):
    status = 409


class LibraryStopped(DomainError):
    status = 503


class _Base:
    def __init__(self, name: str):
        self.name = name
        self._lock = threading.RLock()
        self.stopped = False
        self._conn = None

    # ---- lifecycle -------------------------------------------------------
    def _connect(self):  # pragma: no cover - overridden
        raise NotImplementedError

    def conn(self):
        if self.stopped:
            raise LibraryStopped(f"{self.name} 库已停止接收")
        if self._conn is None:
            self._connect()
        return self._conn

    def init_schema(self):
        with self._lock:
            cur = self.conn().cursor()
            cur.execute("SELECT COUNT(*) FROM fixtures")
            if cur.fetchone()[0] == 0:
                cur.executemany(
                    "INSERT INTO fixtures(id, name) VALUES (%s, %s)",
                    FIXTURES,
                )
                self.conn().commit()

    def stop(self):
        with self._lock:
            self.stopped = True
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None

    def start(self):
        with self._lock:
            self.stopped = False

    # ---- small helpers ---------------------------------------------------
    def _now(self) -> str:
        return utcnow_iso()

    # ---- meta counter (global checkout sequence) -------------------------
    def next_checkout_no(self) -> str:
        with self._lock:
            cur = self.conn().cursor()
            cur.execute("SELECT v FROM meta WHERE k = 'checkout_seq'")
            row = cur.fetchone()
            seq = (int(row[0]) if row else 0) + 1
            if row:
                cur.execute(
                    "UPDATE meta SET v = %s WHERE k = 'checkout_seq'", (str(seq),)
                )
            else:
                cur.execute(
                    "INSERT INTO meta(k, v) VALUES ('checkout_seq', %s)", (str(seq),)
                )
            self.conn().commit()
            return f"CO-{seq:08d}"

    def get_meta_seq(self) -> int:
        with self._lock:
            cur = self.conn().cursor()
            cur.execute("SELECT v FROM meta WHERE k = 'checkout_seq'")
            row = cur.fetchone()
            return int(row[0]) if row else 0

    def set_meta_seq(self, seq: int):
        with self._lock:
            cur = self.conn().cursor()
            cur.execute("DELETE FROM meta WHERE k = 'checkout_seq'")
            cur.execute(
                "INSERT INTO meta(k, v) VALUES ('checkout_seq', %s)", (str(seq),)
            )
            self.conn().commit()

    # ---- checkouts -------------------------------------------------------
    def create_checkout(self, fixture_id: str, instrument_id: str) -> dict:
        with self._lock:
            cur = self.conn().cursor()
            cur.execute("SELECT 1 FROM fixtures WHERE id = %s", (fixture_id,))
            if cur.fetchone() is None:
                raise NotFound(f"夹具 {fixture_id} 不存在")
            cur.execute(
                "SELECT checkout_no FROM checkouts WHERE fixture_id = %s AND status = 'OPEN'",
                (fixture_id,),
            )
            row = cur.fetchone()
            if row is not None:
                raise Conflict(
                    f"夹具 {fixture_id} 尚有未归还的领用单 {row[0]}"
                )
            no = self.next_checkout_no()
            cur.execute(
                "INSERT INTO checkouts(checkout_no, fixture_id, instrument_id, "
                "status, taken_at) VALUES (%s, %s, %s, 'OPEN', %s)",
                (no, fixture_id, instrument_id, self._now()),
            )
            self.conn().commit()
            return self.get_checkout(no)

    def get_checkout(self, checkout_no: str) -> dict:
        with self._lock:
            cur = self.conn().cursor()
            cur.execute(
                "SELECT checkout_no, fixture_id, instrument_id, status, "
                "taken_at, returned_at FROM checkouts WHERE checkout_no = %s",
                (checkout_no,),
            )
            row = cur.fetchone()
            if row is None:
                raise NotFound(f"领用号 {checkout_no} 不存在")
            return {
                "checkout_no": row[0],
                "fixture_id": row[1],
                "instrument_id": row[2],
                "status": row[3],
                "taken_at": str(row[4]),
                "returned_at": str(row[5]) if row[5] else None,
            }

    def return_checkout(self, checkout_no: str) -> dict:
        with self._lock:
            cur = self.conn().cursor()
            cur.execute(
                "SELECT status FROM checkouts WHERE checkout_no = %s",
                (checkout_no,),
            )
            row = cur.fetchone()
            if row is None:
                raise NotFound(f"领用号 {checkout_no} 不存在")
            if row[0] == "RETURNED":
                raise Conflict(f"领用号 {checkout_no} 已归还，重复归还被拒绝")
            cur.execute(
                "UPDATE checkouts SET status = 'RETURNED', returned_at = %s "
                "WHERE checkout_no = %s",
                (self._now(), checkout_no),
            )
            self.conn().commit()
            return self.get_checkout(checkout_no)

    def list_checkouts(self) -> list[dict]:
        with self._lock:
            cur = self.conn().cursor()
            cur.execute(
                "SELECT checkout_no, fixture_id, instrument_id, status, "
                "taken_at, returned_at FROM checkouts ORDER BY checkout_no"
            )
            return [
                {
                    "checkout_no": r[0],
                    "fixture_id": r[1],
                    "instrument_id": r[2],
                    "status": r[3],
                    "taken_at": str(r[4]),
                    "returned_at": str(r[5]) if r[5] else None,
                }
                for r in cur.fetchall()
            ]

    # ---- readings --------------------------------------------------------
    def insert_reading(self, checkout_no: str, seq: int, pressure: float) -> dict:
        with self._lock:
            cur = self.conn().cursor()
            cur.execute(
                "SELECT status FROM checkouts WHERE checkout_no = %s",
                (checkout_no,),
            )
            row = cur.fetchone()
            if row is None:
                raise NotFound(f"领用号 {checkout_no} 不存在")
            if row[0] == "RETURNED":
                raise Conflict(f"领用号 {checkout_no} 已归还，迟到上报被拒绝")
            if not (0 <= float(pressure) <= 2000):
                raise Conflict("读数越界：合法压力范围 0~2000 kPa")
            try:
                cur.execute(
                    "INSERT INTO readings(checkout_no, seq, pressure_kpa, received_at) "
                    "VALUES (%s, %s, %s, %s)",
                    (checkout_no, seq, float(pressure), self._now()),
                )
                self.conn().commit()
            except Exception as exc:  # unique violation -> idempotent ack
                if self._is_unique_violation(exc):
                    self.conn().rollback()
                    existing = self.get_reading(checkout_no, seq)
                    return {"duplicate": True, **existing}
                raise
            return {"duplicate": False, **self.get_reading(checkout_no, seq)}

    def get_reading(self, checkout_no: str, seq: int) -> dict:
        with self._lock:
            cur = self.conn().cursor()
            cur.execute(
                "SELECT id, checkout_no, seq, pressure_kpa, received_at "
                "FROM readings WHERE checkout_no = %s AND seq = %s",
                (checkout_no, seq),
            )
            r = cur.fetchone()
            if r is None:
                raise NotFound("读数不存在")
            return {
                "id": r[0],
                "checkout_no": r[1],
                "seq": r[2],
                "pressure_kpa": float(r[3]),
                "received_at": str(r[4]),
            }

    def list_readings(self, checkout_no: str) -> list[dict]:
        with self._lock:
            self.get_checkout(checkout_no)
            cur = self.conn().cursor()
            cur.execute(
                "SELECT id, seq, pressure_kpa, received_at FROM readings "
                "WHERE checkout_no = %s ORDER BY seq",
                (checkout_no,),
            )
            return [
                {
                    "id": r[0],
                    "checkout_no": checkout_no,
                    "seq": r[1],
                    "pressure_kpa": float(r[2]),
                    "received_at": str(r[3]),
                }
                for r in cur.fetchall()
            ]

    def count_readings(self) -> int:
        with self._lock:
            cur = self.conn().cursor()
            cur.execute("SELECT COUNT(*) FROM readings")
            return int(cur.fetchone()[0])

    # ---- migration primitives (old -> new) --------------------------------
    def dump_all(self) -> dict:
        with self._lock:
            # Single critical section: checkouts, readings and the sequence
            # counter form one self-consistent snapshot even under writes.
            cur = self.conn().cursor()
            cur.execute(
                "SELECT checkout_no, fixture_id, instrument_id, status, "
                "taken_at, returned_at FROM checkouts ORDER BY checkout_no"
            )
            checkouts = [list(r) for r in cur.fetchall()]
            cur.execute(
                "SELECT checkout_no, seq, pressure_kpa, received_at "
                "FROM readings ORDER BY id"
            )
            readings = [list(r) for r in cur.fetchall()]
            cur.execute("SELECT v FROM meta WHERE k = 'checkout_seq'")
            row = cur.fetchone()
            return {
                "checkouts": checkouts,
                "readings": readings,
                "seq": int(row[0]) if row else 0,
                "reading_count": len(readings),
            }

    def merge_checkout(self, row: list):
        with self._lock:
            cur = self.conn().cursor()
            cur.execute(
                "INSERT INTO checkouts(checkout_no, fixture_id, instrument_id, "
                "status, taken_at, returned_at) VALUES (%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT(checkout_no) DO NOTHING",
                tuple(row),
            )
            self.conn().commit()

    def merge_reading(self, row: list):
        with self._lock:
            cur = self.conn().cursor()
            cur.execute(
                "INSERT INTO readings(checkout_no, seq, pressure_kpa, received_at) "
                "VALUES (%s,%s,%s,%s) ON CONFLICT(checkout_no, seq) DO NOTHING",
                tuple(row),
            )
            self.conn().commit()

    # ---- driver-specific --------------------------------------------------
    def _is_unique_violation(self, exc) -> bool:  # pragma: no cover
        return False


class PgLibrary(_Base):
    def __init__(self, name: str, dsn: str):
        super().__init__(name)
        self.dsn = dsn

    def _connect(self):
        import psycopg  # imported lazily; only needed inside the image

        self._conn = psycopg.connect(self.dsn, autocommit=False)
        self._conn.execute("SET statement_timeout = 2000")
        with self._conn.cursor() as cur:
            cur.execute(PG_DDL)
        self._conn.commit()

    def _is_unique_violation(self, exc) -> bool:
        import psycopg

        return isinstance(exc, psycopg.errors.UniqueViolation)


class _PhCursor:
    """Forwarding cursor that rewrites psycopg-style "%s" to SQLite "?"."""

    def __init__(self, raw):
        self._raw = raw

    def execute(self, sql, params=None):
        sql = sql.replace("%s", "?")
        if params is None:
            return self._raw.execute(sql)
        return self._raw.execute(sql, params)

    def executemany(self, sql, seq):
        return self._raw.executemany(sql.replace("%s", "?"), seq)

    def fetchone(self):
        return self._raw.fetchone()

    def fetchall(self):
        return self._raw.fetchall()

    def __iter__(self):
        return iter(self._raw)


class _PhConnection:
    def __init__(self, raw):
        self._raw = raw

    def cursor(self):
        return _PhCursor(self._raw.cursor())

    def execute(self, sql, params=()):
        return self._raw.execute(sql.replace("%s", "?"), params)

    def executemany(self, sql, seq):
        return self._raw.executemany(sql.replace("%s", "?"), seq)

    def executescript(self, sql):
        return self._raw.executescript(sql)

    def commit(self):
        return self._raw.commit()

    def rollback(self):
        return self._raw.rollback()

    def close(self):
        return self._raw.close()


class SqliteLibrary(_Base):
    def __init__(self, name: str, path: str):
        super().__init__(name)
        self.path = path

    def _connect(self):
        is_new = not os.path.exists(self.path)
        raw = sqlite3.connect(self.path, check_same_thread=False)
        raw.execute("PRAGMA journal_mode=WAL")
        raw.execute("PRAGMA foreign_keys=ON")
        raw.execute("PRAGMA busy_timeout=2000")
        raw.executescript(SQLITE_DDL)
        raw.commit()
        if is_new:
            raw.executemany("INSERT INTO fixtures(id, name) VALUES (?, ?)", FIXTURES)
            raw.commit()
        self._conn = _PhConnection(raw)

    def init_schema(self):
        # SQLite initialises + seeds at connect time; keep API parity with PG.
        with self._lock:
            self.conn()

    def _is_unique_violation(self, exc) -> bool:
        return isinstance(exc, sqlite3.IntegrityError)
