"""Pairing primitives (06 11.14 / 11.40, doc/07 §5.2 / §8.1).

  * verify_token: sha256(token) vs an active binding (06 11.14 device auth)
  * issue_pair_code: 6-digit one-time code shown on the unbound device (QR page)
  * claim: pair_codes check -> revoke old active binding -> new binding + token
    (plaintext only returned once for `bind_ok`) + web session (24h cookie)
  * verify_web_session: cookie sid -> web_sessions -> active binding check
  * unbind: binding -> revoked, device -> unbound, cfg_ver += 1 (memory kept)
  * device_clear: full wipe (06 11.20/11.26, 07 §5.2) -- profiles/memories/
    crisis_events/assets/upload_logs/usage_daily/web_sessions deleted,
    bindings -> cleared, device -> unbound/asset_ver=0/cfg_ver += 1
  * legacy_hint: revoked binding history + non-empty memories (06 11.41)
  * PairGuard: in-memory wrong-code counter (5 fails -> lock did 10 min)
"""
from __future__ import annotations

import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from . import db as dbmod

log = logging.getLogger("gateway.pairing")

LEGACY_HINT_TEXT = "此设备含历史数据。请长按设备屏幕 3 秒 → 清除设备，可彻底清除全部数据"
ERR_BAD_CODE = "绑定码错误或已失效，请在设备上重新出码"
ERR_LOCKED = "绑定码错误次数过多，请稍后在设备上重新出码"


def _iso_utc(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------- pair code
def issue_pair_code(conn, device_id: str, ttl_s: int = 300) -> str:
    """Create a fresh 6-digit pair code (doc/07 §5.2 collision rule).

    `code` is the table PK, so concurrent issue may collide: INSERT OR IGNORE
    and retry, falling back to 8 digits after 5 collisions.
    """
    now = _now()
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


# ---------------------------------------------------------------- tokens
def verify_token(conn, device_id: str, token: str | None) -> dict | None:
    """Return the active binding row when `token` matches, else None."""
    return dbmod.verify_token(conn, device_id, token)


# ---------------------------------------------------------------- guard
class PairGuard:
    """In-memory wrong-code counter per device_id (doc/07 §8.1).

    5 consecutive failures lock the device for `pair_lock_s` (default 600s);
    a successful claim resets the counter. Single-process gateway -> memory ok.
    """

    def __init__(self) -> None:
        self._state: dict[str, list[float]] = {}  # did -> [fails, locked_until]

    def locked(self, device_id: str, now: float | None = None) -> bool:
        now = now if now is not None else _now().timestamp()
        st = self._state.get(device_id)
        if not st or not st[1]:
            return False
        if now >= st[1]:
            self._state.pop(device_id, None)
            return False
        return True

    def fail(self, device_id: str, max_fail: int, lock_s: int,
             now: float | None = None) -> bool:
        """Record a wrong code. Returns True when this failure triggers a lock."""
        now = now if now is not None else _now().timestamp()
        st = self._state.setdefault(device_id, [0.0, 0.0])
        st[0] += 1
        if st[0] >= max_fail:
            st[1] = now + lock_s
            st[0] = 0
            log.warning("pair guard locked device=%s for %ss", device_id, lock_s)
            return True
        return False

    def reset(self, device_id: str) -> None:
        self._state.pop(device_id, None)


# ---------------------------------------------------------------- claim
def claim(conn, device_id: str, code: str, *, guard: PairGuard,
          security: dict | None = None, client_info: str | None = None,
          now_dt: datetime | None = None) -> dict[str, Any]:
    """Redeem a pair code (doc/07 §8.1, 06 7.1 / 11.10 / 11.14).

    On success: code used, previous active binding revoked, new binding with
    a fresh token (hash stored), devices.state='bound', cfg_ver += 1, a new
    24h web session created. Caller commits nothing; this function does.
    Returns {"ok": True, device_id, token, sid, binding_id, expires_at,
             cfg_ver, profile, setup_done} or {"ok": False, error, status, text}.
    """
    sec = security or {}
    max_fail = int(sec.get("pair_max_fail", 5))
    lock_s = int(sec.get("pair_lock_s", 600))
    token_bytes = int(sec.get("token_bytes", 32))
    ttl_h = int(sec.get("web_session_ttl_h", 24))
    now_dt = now_dt or _now()
    now_ts = now_dt.timestamp()
    now_s = _iso_utc(now_dt)
    did = str(device_id or "")
    code = str(code or "").strip()

    if guard.locked(did, now_ts):
        return {"ok": False, "error": "unauthorized", "status": 401, "text": ERR_LOCKED}

    row = conn.execute("SELECT * FROM pair_codes WHERE code=?", (code,)).fetchone() if code else None
    valid = (
        row is not None
        and row["device_id"] == did
        and int(row["used"]) == 0
        and row["expires_at"] > now_s
    )
    if not valid:
        guard.fail(did, max_fail, lock_s, now_ts)
        return {"ok": False, "error": "unauthorized", "status": 401, "text": ERR_BAD_CODE}

    cur = conn.execute("UPDATE pair_codes SET used=1 WHERE code=? AND used=0", (code,))
    if cur.rowcount != 1:  # lost the race (single writer, but be strict)
        conn.rollback()
        guard.fail(did, max_fail, lock_s, now_ts)
        return {"ok": False, "error": "unauthorized", "status": 401, "text": ERR_BAD_CODE}

    try:
        if dbmod.get_device(conn, did) is None:
            dbmod.upsert_device(conn, did)
        # 06 11.10: one active binding per device; rescan supersedes the old one
        conn.execute(
            "UPDATE bindings SET status='revoked', revoked_at=?"
            " WHERE device_id=? AND status='active'",
            (now_s, did),
        )
        token = secrets.token_hex(token_bytes)
        cur_b = conn.execute(
            "INSERT INTO bindings(device_id, token_hash, status, client_info, created_at)"
            " VALUES(?,?,'active',?,?)",
            (did, dbmod.token_hash(token), client_info, now_s),
        )
        binding_id = int(cur_b.lastrowid)
        conn.execute("UPDATE devices SET state='bound' WHERE device_id=?", (did,))
        cfg_ver = dbmod.bump_cfg_ver(conn, did)
        prof = dbmod.ensure_profile(conn, did)
        sid = secrets.token_urlsafe(32)
        expires = _iso_utc(now_dt + timedelta(hours=ttl_h))
        conn.execute(
            "INSERT INTO web_sessions(sid_hash, device_id, binding_id, expires_at, created_at)"
            " VALUES(?,?,?,?,?)",
            (dbmod.token_hash(sid), did, binding_id, expires, now_s),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    guard.reset(did)
    log.info("claim ok device=%s binding=%s cfg_ver=%s", did, binding_id, cfg_ver)
    return {
        "ok": True,
        "device_id": did,
        "token": token,
        "sid": sid,
        "binding_id": binding_id,
        "expires_at": expires,
        "cfg_ver": cfg_ver,
        "profile": prof,
        "setup_done": bool((prof.get("owner_nickname") or "").strip()),
    }


# ---------------------------------------------------------------- web session
def verify_web_session(conn, sid: str | None,
                       now_dt: datetime | None = None) -> dict | None:
    """Resolve cookie sid -> active session + active binding (doc/07 §8.2).

    Expired sessions are deleted on sight; revoked/cleared bindings fail.
    """
    if not sid:
        return None
    h = dbmod.token_hash(sid)
    row = conn.execute(
        "SELECT s.device_id, s.binding_id, s.expires_at,"
        "       b.device_id AS b_did, b.status AS b_status"
        " FROM web_sessions s JOIN bindings b ON b.id = s.binding_id"
        " WHERE s.sid_hash=?",
        (h,),
    ).fetchone()
    if row is None:
        return None
    now_s = _iso_utc(now_dt or _now())
    if row["expires_at"] <= now_s:
        conn.execute("DELETE FROM web_sessions WHERE sid_hash=?", (h,))
        conn.commit()
        return None
    if row["b_status"] != "active" or row["b_did"] != row["device_id"]:
        return None
    return {
        "device_id": row["device_id"],
        "binding_id": int(row["binding_id"]),
        "expires_at": row["expires_at"],
    }


# ---------------------------------------------------------------- unbind / hint
def unbind(conn, device_id: str, now_dt: datetime | None = None) -> dict:
    """Config-page unbind (06 11.25 / 11.41): revoke binding + drop device state.

    Memory / profiles / crisis_events are kept (only '清除设备' wipes them).
    The caller commits.
    """
    now_s = _iso_utc(now_dt or _now())
    conn.execute(
        "UPDATE bindings SET status='revoked', revoked_at=?"
        " WHERE device_id=? AND status='active'",
        (now_s, device_id),
    )
    conn.execute("UPDATE devices SET state='unbound' WHERE device_id=?", (device_id,))
    cfg_ver = dbmod.bump_cfg_ver(conn, device_id)
    log.info("unbind device=%s cfg_ver=%s (memory kept)", device_id, cfg_ver)
    return {"device_id": device_id, "cfg_ver": cfg_ver}


def device_clear(conn, device_id: str, now_dt: datetime | None = None) -> dict:
    """Device-side '清除设备' (06 11.20/11.26, doc/07 §5.2): full wipe, commits.

    One transaction:
      * DELETE profiles / memories / crisis_events (device_id)
      * DELETE assets / upload_logs / usage_daily / web_sessions (device_id)
        -- everything tied to the device except the binding audit trail
      * bindings -> status='cleared', cleared_at=now (active/revoked rows kept
        so the audit trail survives; legacy_hint ignores 'cleared')
      * devices -> state='unbound', asset_ver=0, cfg_ver += 1
      * unused pair_codes for the device are invalidated (used=1)
    File directories (files/src|frames|packs/<did>) are removed by the caller
    via `assets.delete_device_files`; the generated queues are cancelled by
    `AssetService.cancel_device`.
    Returns {"device_id", "cfg_ver", "cleared": {...counts...}}.
    """
    now_s = _iso_utc(now_dt or _now())
    try:
        counts: dict[str, int] = {}
        for table in ("profiles", "memories", "crisis_events", "assets",
                      "upload_logs", "usage_daily", "web_sessions"):
            counts[table] = conn.execute(
                f"DELETE FROM {table} WHERE device_id=?", (device_id,)
            ).rowcount
        counts["bindings"] = conn.execute(
            "UPDATE bindings SET status='cleared', cleared_at=?"
            " WHERE device_id=? AND status IN ('active','revoked')",
            (now_s, device_id),
        ).rowcount
        counts["pair_codes"] = conn.execute(
            "UPDATE pair_codes SET used=1 WHERE device_id=? AND used=0", (device_id,)
        ).rowcount
        if dbmod.get_device(conn, device_id) is None:
            dbmod.upsert_device(conn, device_id)
        conn.execute(
            "UPDATE devices SET state='unbound', asset_ver=0, cfg_ver=cfg_ver+1"
            " WHERE device_id=?",
            (device_id,),
        )
        dev = dbmod.get_device(conn, device_id)
        cfg_ver = int(dev["cfg_ver"]) if dev else 0
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    log.info("device_clear device=%s cfg_ver=%s cleared=%s", device_id, cfg_ver, counts)
    return {"device_id": device_id, "cfg_ver": cfg_ver, "cleared": counts}


def legacy_hint(conn, device_id: str) -> dict:
    """06 11.41 / 11.26: revoked binding history + non-empty memories hint."""
    has_revoked = conn.execute(
        "SELECT 1 FROM bindings WHERE device_id=? AND status='revoked' LIMIT 1",
        (device_id,),
    ).fetchone() is not None
    if not has_revoked:
        return {"hint": False, "text": ""}
    n = conn.execute(
        "SELECT COUNT(*) FROM memories WHERE device_id=? AND status != 'deleted'",
        (device_id,),
    ).fetchone()[0]
    if not n:
        return {"hint": False, "text": ""}
    return {"hint": True, "text": LEGACY_HINT_TEXT}


# ---------------------------------------------------------------- housekeeping
def purge_expired(conn, now_dt: datetime | None = None) -> dict:
    """Drop used/expired pair codes and expired web sessions (hourly task)."""
    now = now_dt or _now()
    now_s = _iso_utc(now)
    old_s = _iso_utc(now - timedelta(days=1))
    n1 = conn.execute(
        "DELETE FROM pair_codes WHERE expires_at < ? OR (used=1 AND created_at < ?)",
        (now_s, old_s),
    ).rowcount
    n2 = conn.execute(
        "DELETE FROM web_sessions WHERE expires_at < ?", (now_s,)
    ).rowcount
    conn.commit()
    return {"pair_codes": n1, "web_sessions": n2}
