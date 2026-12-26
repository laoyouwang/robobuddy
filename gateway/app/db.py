"""SQLite layer: single writer thread, migrations, tiny query helpers.

All DB access goes through `DB.run(fn)` which executes `fn(conn)` on a
single-thread executor, so writes are serialised and the event loop is
never blocked (doc/07 §3.1).
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("gateway.db")

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


# ---------------------------------------------------------------- time utils
def now_utc() -> str:
    """DB timestamp: ISO8601 UTC with Z suffix (doc/07 §3.1)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def now_shanghai():
    """Timezone-aware current datetime in Asia/Shanghai (business judgement)."""
    from zoneinfo import ZoneInfo

    return datetime.now(ZoneInfo("Asia/Shanghai"))


def today_shanghai() -> str:
    return now_shanghai().strftime("%Y-%m-%d")


# ---------------------------------------------------------------- DB
class DB:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn: sqlite3.Connection | None = None
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="db")

    # -- lifecycle -------------------------------------------------------
    def connect(self) -> None:
        conn = sqlite3.connect(str(self.path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        self._conn = conn

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            finally:
                self._conn = None
        self._executor.shutdown(wait=False, cancel_futures=True)

    # -- sync access (only from the single-thread executor) --------------
    def run(self, fn):
        """Execute `fn(conn)` on the DB thread and await the result."""
        loop = asyncio.get_running_loop()
        return loop.run_in_executor(self._executor, fn, self._conn)

    def run_sync(self, fn):
        """Blocking variant for use at startup (before the loop runs)."""
        return fn(self._conn)

    # -- migrations -------------------------------------------------------
    def migrate(self) -> list[int]:
        """Apply pending migrations in version order. Fail = raise (no half state)."""
        conn = self._conn
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            " version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        applied = {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}
        files = sorted(MIGRATIONS_DIR.glob("*.sql"))
        ran: list[int] = []
        for f in files:
            try:
                ver = int(f.name.split("_", 1)[0])
            except ValueError:
                log.warning("skip migration with bad name: %s", f.name)
                continue
            if ver in applied:
                continue
            sql = f.read_text(encoding="utf-8")
            try:
                conn.executescript(sql)
                conn.execute(
                    "INSERT INTO schema_migrations(version, applied_at) VALUES(?,?)",
                    (ver, now_utc()),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                log.error("migration %s failed; aborting start", f.name)
                raise
            ran.append(ver)
            log.info("migration %s applied", f.name)
        return ran

    # -- helpers ----------------------------------------------------------
    def ping(self) -> bool:
        try:
            r = self._conn.execute("SELECT 1").fetchone()
            return bool(r and r[0] == 1)
        except Exception:
            return False


# ---------------------------------------------------------------- row helpers
def row_to_dict(row) -> dict | None:
    return dict(row) if row is not None else None


def rows_to_dicts(rows) -> list[dict]:
    return [dict(r) for r in rows]


def upsert_device(conn: sqlite3.Connection, device_id: str, fw: str | None = None) -> None:
    """Ensure a devices row exists; refresh last_seen_at. Never flips state."""
    ts = now_utc()
    cur = conn.execute("SELECT 1 FROM devices WHERE device_id=?", (device_id,))
    if cur.fetchone() is None:
        conn.execute(
            "INSERT INTO devices(device_id, state, fw, cfg_ver, asset_ver, created_at, last_seen_at)"
            " VALUES(?, 'unbound', ?, 0, 0, ?, ?)",
            (device_id, fw, ts, ts),
        )
    else:
        conn.execute(
            "UPDATE devices SET last_seen_at=?, fw=COALESCE(?, fw) WHERE device_id=?",
            (ts, fw, device_id),
        )


def get_device(conn: sqlite3.Connection, device_id: str) -> dict | None:
    r = conn.execute("SELECT * FROM devices WHERE device_id=?", (device_id,)).fetchone()
    return row_to_dict(r)


def get_profile(conn: sqlite3.Connection, device_id: str) -> dict | None:
    r = conn.execute("SELECT * FROM profiles WHERE device_id=?", (device_id,)).fetchone()
    return row_to_dict(r)


def ensure_profile(conn: sqlite3.Connection, device_id: str) -> dict:
    """Return the device profile, creating defaults on first access."""
    prof = get_profile(conn, device_id)
    if prof is not None:
        return prof
    conn.execute(
        "INSERT INTO profiles(device_id, updated_at) VALUES(?, ?)",
        (device_id, now_utc()),
    )
    return get_profile(conn, device_id)  # type: ignore[return-value]


def active_binding(conn: sqlite3.Connection, device_id: str) -> dict | None:
    r = conn.execute(
        "SELECT * FROM bindings WHERE device_id=? AND status='active'"
        " ORDER BY id DESC LIMIT 1",
        (device_id,),
    ).fetchone()
    return row_to_dict(r)


def bump_cfg_ver(conn: sqlite3.Connection, device_id: str) -> int:
    """Increment devices.cfg_ver and return the new value."""
    conn.execute("UPDATE devices SET cfg_ver=cfg_ver+1 WHERE device_id=?", (device_id,))
    r = conn.execute("SELECT cfg_ver FROM devices WHERE device_id=?", (device_id,)).fetchone()
    return int(r[0]) if r else 0


def bump_all_cfg_ver(conn: sqlite3.Connection) -> int:
    """System config changed -> cfg_ver += 1 for every device. Returns affected rows."""
    cur = conn.execute("UPDATE devices SET cfg_ver=cfg_ver+1")
    return cur.rowcount


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def verify_token(conn: sqlite3.Connection, device_id: str, token: str | None) -> dict | None:
    """Return the active binding if `token` matches its hash, else None (06 11.14)."""
    if not token:
        return None
    r = conn.execute(
        "SELECT * FROM bindings WHERE device_id=? AND status='active' AND token_hash=?",
        (device_id, token_hash(token)),
    ).fetchone()
    return row_to_dict(r)


def set_device_bound(conn: sqlite3.Connection, device_id: str, bound: bool) -> None:
    """Flip devices.state per the token check (only token-proven devices are 'bound')."""
    conn.execute(
        "UPDATE devices SET state=? WHERE device_id=?",
        ("bound" if bound else "unbound", device_id),
    )


def mark_greet_if_new_day(conn: sqlite3.Connection, device_id: str, day: str) -> bool:
    """Claim today's greet slot. True = caller should speak the greet (once per day)."""
    cur = conn.execute(
        "UPDATE devices SET greet_day=? WHERE device_id=? AND (greet_day IS NULL OR greet_day != ?)",
        (day, device_id, day),
    )
    return cur.rowcount > 0


# ---------------------------------------------------------------- usage_daily (Y-04)
def get_usage(conn: sqlite3.Connection, device_id: str, day: str) -> int:
    r = conn.execute(
        "SELECT seconds FROM usage_daily WHERE device_id=? AND day=?", (device_id, day)
    ).fetchone()
    return int(r[0]) if r else 0


def add_usage(conn: sqlite3.Connection, device_id: str, day: str, seconds: int) -> int:
    """Accumulate today's interaction seconds and return the new total (Y-04)."""
    seconds = max(0, int(seconds))
    conn.execute(
        "INSERT INTO usage_daily(device_id, day, seconds, updated_at) VALUES(?,?,?,?)"
        " ON CONFLICT(device_id, day) DO UPDATE SET"
        " seconds = seconds + excluded.seconds, updated_at = excluded.updated_at",
        (device_id, day, seconds, now_utc()),
    )
    conn.commit()
    return get_usage(conn, device_id, day)
