"""DDL for the old / new library databases.

The two libraries always share the identical schema.  PostgreSQL is used
inside Docker Compose; the SQLite flavour is used by the local verification
harness (two separate files == two independent storage volumes).
"""

PG_DDL = """
CREATE TABLE IF NOT EXISTS fixtures (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS checkouts (
    checkout_no TEXT PRIMARY KEY,
    fixture_id  TEXT NOT NULL REFERENCES fixtures(id),
    instrument_id TEXT NOT NULL,
    status      TEXT NOT NULL CHECK (status IN ('OPEN','RETURNED')),
    taken_at    TIMESTAMPTZ NOT NULL,
    returned_at TIMESTAMPTZ
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_checkout_open_fixture
    ON checkouts(fixture_id) WHERE status = 'OPEN';

CREATE TABLE IF NOT EXISTS readings (
    id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    checkout_no TEXT NOT NULL REFERENCES checkouts(checkout_no),
    seq         INTEGER NOT NULL,
    pressure_kpa NUMERIC(10,3) NOT NULL CHECK (pressure_kpa BETWEEN 0 AND 2000),
    received_at TIMESTAMPTZ NOT NULL,
    UNIQUE (checkout_no, seq)
);

CREATE TABLE IF NOT EXISTS meta (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL
);
"""

SQLITE_DDL = """
CREATE TABLE IF NOT EXISTS fixtures (
    id   TEXT PRIMARY KEY,
    name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS checkouts (
    checkout_no TEXT PRIMARY KEY,
    fixture_id  TEXT NOT NULL REFERENCES fixtures(id),
    instrument_id TEXT NOT NULL,
    status      TEXT NOT NULL CHECK (status IN ('OPEN','RETURNED')),
    taken_at    TEXT NOT NULL,
    returned_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_checkout_open_fixture
    ON checkouts(fixture_id) WHERE status = 'OPEN';

CREATE TABLE IF NOT EXISTS readings (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    checkout_no TEXT NOT NULL REFERENCES checkouts(checkout_no),
    seq         INTEGER NOT NULL,
    pressure_kpa REAL NOT NULL CHECK (pressure_kpa BETWEEN 0 AND 2000),
    received_at TEXT NOT NULL,
    UNIQUE (checkout_no, seq)
);

CREATE TABLE IF NOT EXISTS meta (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL
);
"""

FIXTURES = [
    ("F1", "密封法兰夹具一号"),
    ("F2", "密封法兰夹具二号"),
    ("F3", "环形抱箍夹具三号"),
    ("F4", "快速接头夹具四号"),
]
