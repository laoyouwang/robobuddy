"""Pairing primitives (06 11.14 / 11.40, doc/07 §5.2 / §8.1).

P1 only needs what `hello` v2 requires:
  * verify_token: sha256(token) vs an active binding (06 11.14 device auth)
  * issue_pair_code: 6-digit one-time code shown on the unbound device (QR page)

P2 adds claim / bind_ok token issue / web sessions / unbind.
"""
from __future__ import annotations

import logging
import secrets
from datetime import datetime, timedelta, timezone

from . import db as dbmod

log = logging.getLogger("gateway.pairing")


def _iso_utc(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def issue_pair_code(conn, device_id: str, ttl_s: int = 300) -> str:
    """Create a fresh 6-digit pair code (doc/07 §5.2 collision rule).

    `code` is the table PK, so concurrent issue may collide: INSERT OR IGNORE
    and retry, falling back to 8 digits after 5 collisions.
    """
    now = datetime.now(timezone.utc)
    expires = _iso_utc(now + timedelta(seconds=int(ttl_s)))
    created = _iso_utc(now)
    # invalidate the device's previous unused codes (one live code per device)
    conn.execute(
        "UPDATE pair_codes SET used=1 WHERE device_id=? AND used=0", (device_id,)
    )
    for _ in range(5):
        code = f"{secrets.randbelow(900000) + 100000}"
        cur = conn.execute(
            "INSERT OR IGNORE INTO pair_codes(code, device_id, expires_at, used, created_at)"
            " VALUES(?,?,?,0,?)",
            (code, device_id, expires, created),
        )
        if cur.rowcount == 1:
            return code
    # 5 collisions is astronomically unlikely; degrade to 8 digits (doc/07 §5.2)
    for _ in range(5):
        code = f"{secrets.randbelow(90000000) + 10000000}"
        cur = conn.execute(
            "INSERT OR IGNORE INTO pair_codes(code, device_id, expires_at, used, created_at)"
            " VALUES(?,?,?,0,?)",
            (code, device_id, expires, created),
        )
        if cur.rowcount == 1:
            log.warning("pair code fell back to 8 digits for %s", device_id)
            return code
    raise RuntimeError("pair code allocation failed after retries")


def verify_token(conn, device_id: str, token: str | None) -> dict | None:
    """Return the active binding row when `token` matches, else None."""
    return dbmod.verify_token(conn, device_id, token)
