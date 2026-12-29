"""Device WebSocket server (port 8787): v1 voice protocol + v2 config protocol.

P1 scope (doc/07 §5.1 §5.2, 06 §8):
  * v1 legacy branch is byte-for-byte what P0 shipped: hello(proto 1) ->
    hello_ok{proto:1, history_turns}; start/stop/abort/ping unchanged.
  * v2 branch: hello{proto:2, cfg_ver, token} -> token check (06 11.14)
      - bound  -> hello_ok{proto:2, cfg_ver, cfg?}  (cfg omitted when the
        device already has the current version)
      - unbound -> hello_ok{proto:2, cfg_ver, cfg:{cfg_ver[,greet]}} +
        pair_code{k} (06 8.1/11.14)
    cfg_ack  -> ack log, or idempotent re-push when versions mismatch
    hb       -> in-memory bat/vbus + last hb (no DB write, 07 §5.2)
  * system config bump -> all devices cfg_ver += 1 + cfg_update broadcast
    (07 §4.2), wired from ConfigManager.on_system_change in server.py.

Plain-HTTP probes on the same port (no Upgrade header): /health, /stats.
asset_get/asset_ack + RBA1 binary chunks landed in P4; device_clear/clear_ok
in P5 (07 §5.2).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any

from websockets.datastructures import Headers
from websockets.http11 import Response
from websockets.asyncio.server import serve

from . import assets as assetsmod
from . import db as dbmod
from . import metrics
from .config import build_device_cfg, build_profile_patch, build_system_patch
from .dialog import Session
from .pairing import issue_pair_code
from . import pairing as pairingmod

log = logging.getLogger("gateway.ws")

MAX_PCM_BYTES = int(os.environ.get("GW_MAX_PCM_BYTES", str(2 * 1024 * 1024)))
HISTORY_TURNS = int(os.environ.get("HISTORY_TURNS", "3"))
WS_TOKEN = os.environ.get("GW_TOKEN", "").strip()
SERVICE = "robobuddy-gateway"


# ---------------------------------------------------------------- device conn
class DeviceConn:
    """One WS connection's protocol state (doc/07 §5.1)."""

    def __init__(self, conn):
        self.conn = conn
        self.device_id = "unknown"
        self.proto = 1
        self.bound = False
        self.session: Session | None = None
        self.hb_last = time.time()
        self.quiet = False
        self.bat: tuple | None = None   # (bat, vbus, at)
        self.asset_broken: int | None = None  # pack ver whose delivery was given up


# ---------------------------------------------------------------- registry
class DeviceRegistry:
    """In-memory device connections + heartbeat/battery cache (doc/07 §5.1).

    Persistent state (binding/profile/asset) stays in SQLite; only the
    online state lives here.
    """

    def __init__(self, cfg=None, db=None):
        self.cfg = cfg
        self.db = db
        self.conns: dict[str, DeviceConn] = {}   # device_id -> DeviceConn
        self.runtime: dict[str, dict] = {}       # device_id -> dialog turn state
        self.started_at = time.time()

    # -- state -----------------------------------------------------------
    def online(self, device_id: str) -> bool:
        return device_id in self.conns

    @property
    def online_devices(self) -> int:
        return len(self.conns)

    def attach(self, dc: DeviceConn) -> None:
        did = dc.device_id
        old = self.conns.get(did)
        self.conns[did] = dc
        if old is not None and old is not dc:
            # one connection per device: newest wins (06 11.10)
            try:
                asyncio.create_task(_close_quietly(old.conn, code=4001))
            except RuntimeError:  # no running loop (tests)
                pass

    def detach(self, dc: DeviceConn) -> None:
        if self.conns.get(dc.device_id) is dc:
            self.conns.pop(dc.device_id, None)

    def heartbeat(self, device_id: str, bat=None, vbus=None) -> None:
        dc = self.conns.get(device_id)
        now = time.time()
        if dc is not None:
            dc.hb_last = now
            dc.bat = (bat, vbus, now)

    def bat_of(self, device_id: str) -> tuple | None:
        """(bat, vbus, at) cached from the last hb, for the config page."""
        dc = self.conns.get(device_id)
        return dc.bat if dc is not None else None

    # -- per-device runtime state for dialog (not persisted) --------------
    def runtime_of(self, device_id: str) -> dict:
        """In-memory turn state: emotion streak (PS-02) + Y-04 continuous timer."""
        st = self.runtime.get(device_id)
        if st is None:
            st = self.runtime[device_id] = {}
        return st

    def drop_runtime(self, device_id: str) -> None:
        self.runtime.pop(device_id, None)

    def offline(self, device_id: str, now: float | None = None,
                after_s: float = 90.0) -> bool:
        """True when a v2 connection has gone silent past the heartbeat window."""
        dc = self.conns.get(device_id)
        if dc is None:
            return False
        if dc.proto < 2:
            return False  # v1 firmware has no hb; never sweep it (compat)
        return (now or time.time()) - dc.hb_last > after_s

    # -- metrics ---------------------------------------------------------
    def record_turn(self, rec: dict) -> None:
        metrics.record_turn(rec)

    def bump_error(self) -> None:
        metrics.bump_error()


async def _close_quietly(conn, code: int = 4001) -> None:
    try:
        await conn.close(code=code)
    except Exception:  # pragma: no cover
        pass


# ---------------------------------------------------------------- HTTP probes
def _json_response(payload: dict, status: int = 200, reason: str = "OK") -> Response:
    body = json.dumps(payload, ensure_ascii=False, default=str).encode()
    return Response(status, reason, Headers({
        "Content-Type": "application/json",
        "Content-Length": str(len(body)),
    }), body)


class WsServer:
    """Owns the websockets server on 8787."""

    def __init__(self, host: str, port: int, *, registry: DeviceRegistry,
                 db=None, cfg=None, assets=None):
        self.host = host
        self.port = port
        self.registry = registry
        self.db = db
        self.cfg = cfg
        self.assets = assets
        self._server = None
        self._sweep_task: asyncio.Task | None = None

    # -- probes ----------------------------------------------------------
    async def process_request(self, conn, request):
        """Answer plain HTTP probes before the WS handshake."""
        upgrade = (request.headers.get("Upgrade") or "").lower()
        if upgrade == "websocket":
            if WS_TOKEN:
                from urllib.parse import urlparse, parse_qs

                q = parse_qs(urlparse(request.path).query)
                if (q.get("token") or [""])[0] != WS_TOKEN:
                    return _json_response({"ok": False, "error": "unauthorized"},
                                          401, "Unauthorized")
            return None
        path = request.path.split("?")[0]
        if path == "/health":
            return _json_response(await self._health_payload())
        if path == "/stats":
            return _json_response(metrics.STATS)
        return _json_response({"ok": False, "error": "not found"}, 404, "Not Found")

    async def _health_payload(self) -> dict:
        db_ok = False
        if self.db is not None:
            try:
                db_ok = await self.db.run(lambda c: c.execute("SELECT 1").fetchone()[0] == 1)
            except Exception:  # noqa: BLE001
                db_ok = False
        snap = self.cfg.snap() if (self.cfg is not None and self.cfg.loaded()) else None
        return {
            "ok": True,
            "service": SERVICE,
            "uptime_s": round(time.time() - metrics.STATS["started_at"]),
            "connections": metrics.STATS["connections"],
            "online_devices": self.registry.online_devices,
            "turns": metrics.STATS["turns"],
            "errors": metrics.STATS["errors"],
            "db_ok": db_ok,
            "cfg_version": snap.config_version if snap else None,
            "config_error": getattr(self.cfg, "last_error", None) if self.cfg else None,
            "review_provider": ((snap.generation or {}).get("review_provider")
                                if snap else None),
        }

    # -- send helpers ----------------------------------------------------
    async def _send(self, conn, obj: dict) -> None:
        await conn.send(json.dumps(obj, ensure_ascii=False))

    def _snap(self):
        if self.cfg is None or not self.cfg.loaded():
            return None
        return self.cfg.snap()

    # -- session ---------------------------------------------------------
    def _new_session(self, conn, did: str) -> Session:
        return Session(conn, did, registry=self.registry, cfg=self.cfg,
                       db=self.db, history_turns=HISTORY_TURNS)

    # -- hello -----------------------------------------------------------
    def _hello_tx(self, conn, did: str, fw: str | None, proto: int,
                  token: str | None, today: str) -> dict:
        """All hello DB work in one DB-thread call. Returns state for the reply."""
        dbmod.upsert_device(conn, did, fw=fw)
        if proto < 2:
            conn.commit()
            dev = dbmod.get_device(conn, did)
            return {"one": 1, "dev": dev, "bound": None, "prof": None, "greet": False}
        binding = dbmod.verify_token(conn, did, token) if token else None
        bound = binding is not None
        dbmod.set_device_bound(conn, did, bound)
        # P5: an unbound device must not materialise a profiles row again
        # (device_clear wipes profiles; minimal cfg only needs cfg_ver+greet).
        prof = dbmod.ensure_profile(conn, did) if bound else dbmod.get_profile(conn, did)
        snap = self._snap()
        # 06 11.22: greet at most once per device per natural day
        greet = dbmod.mark_greet_if_new_day(conn, did, today) if (snap and bound) else False
        conn.commit()
        dev = dbmod.get_device(conn, did)
        return {"one": 1, "dev": dev, "bound": bound, "prof": prof, "greet": greet}

    async def _on_hello(self, dc: DeviceConn, evt: dict) -> None:
        conn = dc.conn
        did = str(evt.get("device") or "unknown")[:64]
        fw = str(evt.get("fw") or "")[:32] or None
        proto = int(evt.get("proto") or 1)
        token = evt.get("token")
        if dc.device_id != did:
            self.registry.detach(dc)  # re-hello on the same conn with a new id
        dc.device_id = did
        dc.proto = 2 if proto >= 2 else 1
        dc.hb_last = time.time()

        if self.db is None:
            raise RuntimeError("db not wired")
        snap = self._snap()
        today = dbmod.today_shanghai()
        st = await self.db.run(
            lambda c: self._hello_tx(c, did, fw, proto, token, today)
        )
        dev = st["dev"]
        sess = self._new_session(conn, did)
        dc.session = sess
        self.registry.attach(dc)

        if proto < 2:
            # ---- v1 legacy branch: identical to P0 / gateway/server.py ----
            dc.bound = None  # unknown for v1; voice path stays open (compat)
            await sess.send_json({"type": "hello_ok", "session": sess.id, "proto": 1,
                                  "history_turns": HISTORY_TURNS})
            log.info("HELLO device=%s proto=%s remote=%s", did, evt.get("proto"),
                     conn.remote_address)
            return

        # ---- v2 ----
        dc.bound = bool(st["bound"])
        prof = st["prof"]
        greet_new = bool(st["greet"])
        want = evt.get("cfg_ver")
        cur_ver = int(dev["cfg_ver"])

        cfg_wanted = True
        try:
            if want is not None and int(want) == cur_ver and not greet_new:
                cfg_wanted = False
        except (TypeError, ValueError):
            cfg_wanted = True  # malformed cfg_ver -> full cfg (11.40)
        if not dc.bound:
            cfg_wanted = True  # unbound always gets the minimal cfg (doc 07 §5.2)

        reply: dict[str, Any] = {
            "type": "hello_ok", "session": sess.id, "proto": 2, "cfg_ver": cur_ver,
        }
        if cfg_wanted and snap is not None:
            reply["cfg"] = build_device_cfg(snap, dev, prof, dc.bound,
                                            include_greet=greet_new)
        await sess.send_json(reply)

        if not dc.bound:
            ttl = int((snap.security if snap else {}).get("pair_code_ttl_s", 300))
            k = await self.db.run(lambda c: self._issue_code_tx(c, did, ttl))
            await sess.send_json({"type": "pair_code", "k": k})
        else:
            await self._push_pending_asset(dc, did)
        log.info("HELLO device=%s proto=2 bound=%s cfg_ver=%d cfg=%s greet=%s remote=%s",
                 did, dc.bound, cur_ver, cfg_wanted, greet_new, conn.remote_address)

    def _issue_code_tx(self, conn, did: str, ttl: int) -> str:
        k = issue_pair_code(conn, did, ttl)
        conn.commit()
        return k

    # -- cfg_ack ---------------------------------------------------------
    def _cfg_state_tx(self, conn, did: str) -> dict:
        return {"dev": dbmod.get_device(conn, did),
                "prof": dbmod.ensure_profile(conn, did)}

    async def _on_cfg_ack(self, dc: DeviceConn, evt: dict) -> None:
        if not dc.bound:
            await self._send(dc.conn, {"type": "error", "code": "not_bound"})
            return
        st = await self.db.run(lambda c: self._cfg_state_tx(c, dc.device_id))
        dev = st["dev"]
        if dev is None:
            return
        cur = int(dev["cfg_ver"])
        try:
            acked = int(evt.get("cfg_ver"))
        except (TypeError, ValueError):
            acked = -1
        if acked == cur:
            log.info("cfg_ack device=%s cfg_ver=%d", dc.device_id, cur)
            return
        # mismatch -> idempotent re-push of the full cfg as a patch (07 §5.2)
        await self._push_cfg_update(dc, cur, st["prof"])

    # -- hb --------------------------------------------------------------
    async def _on_hb(self, dc: DeviceConn, evt: dict) -> None:
        bat = evt.get("bat")
        vbus = evt.get("vbus")
        self.registry.heartbeat(dc.device_id, bat, vbus)

    # -- asset_get / asset_ack (07 §7.2) ----------------------------------
    @staticmethod
    def _asset_int(evt: dict, key: str) -> int | None:
        v = evt.get(key)
        if isinstance(v, bool):
            return None
        try:
            return int(v)
        except (TypeError, ValueError):
            return None

    async def _on_asset_get(self, dc: DeviceConn, evt: dict) -> None:
        ver = self._asset_int(evt, "asset_ver")
        if ver is None:
            await self._send(dc.conn, {"type": "error", "code": "bad_request"})
            return
        if dc.proto >= 2 and not dc.bound:
            await self._send(dc.conn, {"type": "error", "code": "not_bound"})
            return
        off = self._asset_int(evt, "offset")
        if off is None:
            off = 0
        if self.assets is None:
            await self._send(dc.conn, {"type": "error", "code": "not_implemented"})
            return
        await self.assets.on_asset_get(dc, ver, max(0, off))

    async def _on_asset_ack(self, dc: DeviceConn, evt: dict) -> None:
        ver = self._asset_int(evt, "asset_ver")
        if ver is None:
            await self._send(dc.conn, {"type": "error", "code": "bad_request"})
            return
        if dc.proto >= 2 and not dc.bound:
            await self._send(dc.conn, {"type": "error", "code": "not_bound"})
            return
        if self.assets is None:
            return
        ok = evt.get("ok")
        await self.assets.on_asset_ack(dc, ver, bool(ok) if ok is not None else False)

    # -- device_clear (06 11.20/11.26, 07 §5.2) ---------------------------
    async def _on_device_clear(self, dc: DeviceConn, evt: dict) -> bool:
        """Full wipe from the device maintenance menu. Returns True when the
        connection was closed (clear_ok sent) and the handler must stop."""
        if dc.bound is not True:
            await self._send(dc.conn, {"type": "error", "code": "not_bound"})
            return False
        did = dc.device_id
        if not did or did == "unknown" or self.db is None:
            await self._send(dc.conn, {"type": "error", "code": "not_bound"})
            return False
        # 1) stop in-flight work first: current turn + queued generation jobs
        if dc.session is not None and dc.session.turn_task and not dc.session.turn_task.done():
            dc.session.aborting = True
            dc.session.turn_task.cancel()
        if self.assets is not None:
            try:
                await self.assets.cancel_device(did)
            except Exception:  # noqa: BLE001 - clearing must still proceed
                log.exception("device_clear: asset cancel failed dev=%s", did)
        # 2) DB transaction: wipe profiles/memories/crisis_events/assets/...,
        #    bindings -> cleared, device -> unbound/asset_ver=0/cfg_ver+1
        try:
            res = await self.db.run(lambda c: pairingmod.device_clear(c, did))
        except Exception:  # noqa: BLE001
            log.exception("device_clear failed dev=%s", did)
            await self._send(dc.conn, {"type": "error", "code": "clear_failed"})
            return False
        # 3) files: files/src|frames|packs/<did> (best-effort, never raises)
        files = assetsmod.delete_device_files(did)
        # 4) in-memory state: runtime + connection registry
        self.registry.drop_runtime(did)
        dc.bound = False
        self.registry.detach(dc)
        # 5) clear_ok then close; device wipes NVS and re-enters pairing
        try:
            await self._send(dc.conn, {"type": "clear_ok"})
        except Exception:  # noqa: BLE001 - conn may have dropped already
            pass
        await _close_quietly(dc.conn, code=1000)
        log.info("device_clear ok dev=%s cfg_ver=%s files=%s cleared=%s",
                 did, res.get("cfg_ver"), files, res.get("cleared"))
        return True

    # -- cfg push --------------------------------------------------------
    def _patch_for(self, snap, prof: dict) -> dict:
        """Full cfg_update patch (user block + system block) for a re-push."""
        patch = build_profile_patch(snap, prof)
        patch.update(build_system_patch(snap, prof.get("audience", "adult")))
        return patch

    async def _push_cfg_update(self, dc: DeviceConn, cfg_ver: int, prof: dict,
                               *, system_only: bool = False) -> None:
        snap = self._snap()
        if snap is None:
            return
        patch = (build_system_patch(snap, prof.get("audience", "adult"))
                 if system_only else self._patch_for(snap, prof))
        try:
            await self._send(dc.conn, {
                "type": "cfg_update", "cfg_ver": int(cfg_ver), "patch": patch,
            })
        except Exception:  # noqa: BLE001 - conn may have just dropped
            log.debug("cfg_update push failed dev=%s", dc.device_id)

    # -- config-page notifications (P2, doc/07 §8.1) ----------------------
    def _cb_state_tx(self, conn, did: str) -> dict:
        return {"dev": dbmod.get_device(conn, did),
                "prof": dbmod.ensure_profile(conn, did)}

    async def push_cfg_full(self, device_id: str) -> bool:
        """Push the full cfg as a cfg_update patch to a bound online v2 device."""
        dc = self.registry.conns.get(device_id)
        if dc is None or dc.proto < 2 or dc.bound is not True or self.db is None:
            return False
        st = await self.db.run(lambda c: self._cb_state_tx(c, device_id))
        if st["dev"] is None:
            return False
        await self._push_cfg_update(dc, st["dev"]["cfg_ver"], st["prof"])
        return True

    async def notify_bound(self, device_id: str, token: str) -> bool:
        """Pairing claim succeeded (07 §8.1): bind_ok{token} + full cfg_update.

        The device just proved it is the screen holder via the pair code, so
        the live connection is promoted to bound (token is now in its NVS).
        """
        dc = self.registry.conns.get(device_id)
        if dc is None or dc.proto < 2:
            return False
        try:
            await self._send(dc.conn, {"type": "bind_ok", "token": token})
        except Exception:  # noqa: BLE001 - conn may have just dropped
            log.debug("bind_ok push failed dev=%s", device_id)
            return False
        dc.bound = True
        await self.push_cfg_full(device_id)
        log.info("bind_ok pushed dev=%s", device_id)
        return True

    async def notify_unbind(self, device_id: str) -> bool:
        """Config-page unbind: tell the device to wipe its NVS token (06 11.25)."""
        dc = self.registry.conns.get(device_id)
        if dc is None or dc.proto < 2:
            return False
        dc.bound = False
        try:
            await self._send(dc.conn, {"type": "unbind"})
        except Exception:  # noqa: BLE001
            return False
        log.info("unbind pushed dev=%s", device_id)
        return True

    async def notify_show_qr(self, device_id: str, k: str) -> bool:
        """Config-page 're-show QR': show_qr + fresh pair_code (06 11.21)."""
        dc = self.registry.conns.get(device_id)
        if dc is None or dc.proto < 2:
            return False
        try:
            await self._send(dc.conn, {"type": "show_qr"})
            await self._send(dc.conn, {"type": "pair_code", "k": k})
        except Exception:  # noqa: BLE001
            return False
        log.info("show_qr pushed dev=%s", device_id)
        return True

    async def notify_asset_ready(self, device_id: str, asset_ver: int,
                                 size: int, sha: str) -> bool:
        """Asset finished generating (07 §7.1 step 5e): tell an online bound device."""
        dc = self.registry.conns.get(device_id)
        if dc is None or dc.proto < 2 or dc.bound is not True:
            return False
        try:
            await self._send(dc.conn, {"type": "asset_ready", "asset_ver": int(asset_ver),
                                       "size": int(size), "sha": str(sha or "")})
        except Exception:  # noqa: BLE001
            return False
        log.info("asset_ready pushed dev=%s ver=%s", device_id, asset_ver)
        return True

    async def _push_pending_asset(self, dc: DeviceConn, did: str) -> None:
        """On hello: re-announce the newest ready asset until the device acks it."""
        if self.db is None:
            return
        try:
            row = await self.db.run(lambda c: assetsmod.get_asset_tx(c, did))
        except Exception:  # noqa: BLE001
            return
        if not row or row.get("state") != "ready" or row.get("delivered_at"):
            return
        if int(row.get("deliver_fails") or 0) >= assetsmod.REVIEW_FAIL_LIMIT:
            return
        await self.notify_asset_ready(did, int(row["asset_ver"]),
                                      int(row.get("pack_size") or 0),
                                      row.get("pack_sha") or "")

    async def broadcast_system_change(self, snap=None) -> int:
        """System config changed (07 §4.2): cfg_ver += 1 for all, push to bound v2s.

        The patch carries only the system-owned items (quiet_hours/greet/voices/
        frame_map/default_asset_ver) -- device cfg_ver has already moved, so on
        the next hello the device won't ask for a full cfg.
        """
        if self.db is None:
            return 0
        snap = snap or self._snap()
        if snap is None:
            return 0

        def _bump(conn):
            n = dbmod.bump_all_cfg_ver(conn)
            conn.commit()
            return n

        affected = await self.db.run(_bump)
        pushed = 0
        for dc in list(self.registry.conns.values()):
            if dc.proto < 2 or dc.bound is not True:
                continue
            st = await self.db.run(lambda c, d=dc.device_id: self._cfg_state_tx(c, d))
            if st["dev"] is None:
                continue
            await self._push_cfg_update(dc, st["dev"]["cfg_ver"], st["prof"], system_only=True)
            pushed += 1
        log.info("system config change: cfg_ver+1 on %d devices, cfg_update pushed to %d online",
                 affected, pushed)
        return pushed

    # -- handler ---------------------------------------------------------
    async def handler(self, conn):
        metrics.STATS["connections"] += 1
        dc = DeviceConn(conn)
        sr = 16000
        buf = bytearray()
        t_start = 0.0
        try:
            async for msg in conn:
                if isinstance(msg, bytes):
                    if len(msg) >= 8 and msg[:4] == assetsmod.RBA_MAGIC:
                        # binary asset frame from the device (07 §5.2 on_chunk):
                        # the gateway is the sender; anything inbound is ignored
                        log.debug("ignored inbound RBA1 frame dev=%s len=%d",
                                  dc.device_id, len(msg))
                        continue
                    if len(buf) + len(msg) > MAX_PCM_BYTES:
                        log.warning("pcm buffer over %d bytes, drop and wait for stop", MAX_PCM_BYTES)
                        buf.clear()
                        continue
                    buf.extend(msg)
                    continue
                try:
                    evt = json.loads(msg)
                except Exception:
                    await self._send(conn, {"type": "error", "code": "bad_json"})
                    continue
                if not isinstance(evt, dict):
                    await self._send(conn, {"type": "error", "code": "bad_json"})
                    continue
                t = evt.get("type")
                if t == "hello":
                    await self._on_hello(dc, evt)
                elif t == "cfg_ack":
                    await self._on_cfg_ack(dc, evt)
                elif t == "hb":
                    await self._on_hb(dc, evt)
                elif t == "asset_get":
                    await self._on_asset_get(dc, evt)
                elif t == "asset_ack":
                    await self._on_asset_ack(dc, evt)
                elif t == "device_clear":
                    if await self._on_device_clear(dc, evt):
                        break
                elif t == "ping":
                    await self._send(conn, {"type": "pong", "ts": int(time.time() * 1000)})
                elif t == "start":
                    if dc.proto >= 2 and not dc.bound:
                        await self._send(conn, {"type": "error", "code": "not_bound"})
                        continue
                    if dc.session is None:
                        dc.session = self._new_session(conn, dc.device_id)
                    sr = int(evt.get("sr") or 16000)
                    buf.clear()
                    t_start = time.monotonic()
                    await dc.session.handle_start()
                    await dc.session.send_json({"type": "started"})
                elif t == "stop":
                    if dc.proto >= 2 and not dc.bound:
                        await self._send(conn, {"type": "error", "code": "not_bound"})
                        continue
                    if dc.session is None:
                        dc.session = self._new_session(conn, dc.device_id)
                    pcm = bytes(buf)
                    buf.clear()
                    if not pcm:
                        await dc.session.send_json({"type": "error", "code": "empty"})
                        continue
                    sess = dc.session

                    async def _run(s=sess, p=pcm, ts=t_start, rate=sr):
                        await s.handle_stop(p, ts, rate)

                    if sess.turn_task and not sess.turn_task.done():
                        sess.aborting = True
                        sess.turn_task.cancel()
                        await asyncio.sleep(0)
                    sess.aborting = False
                    sess.turn_task = asyncio.create_task(_run())
                elif t == "abort":
                    if dc.session:
                        dc.session.aborting = True
                        if dc.session.turn_task and not dc.session.turn_task.done():
                            dc.session.turn_task.cancel()
                    await self._send(conn, {"type": "aborted"})
                else:
                    log.debug("unknown message type dev=%s type=%s", dc.device_id, t)
                    await self._send(conn, {"type": "error", "code": "unknown_type", "msg": t})
        except Exception as e:  # noqa: BLE001 - connection errors are normal
            log.info("conn closed: %s", e)
        finally:
            if dc.session and dc.session.turn_task and not dc.session.turn_task.done():
                dc.session.aborting = True
                dc.session.turn_task.cancel()
            self.registry.detach(dc)

    # -- heartbeat sweeper ------------------------------------------------
    def _offline_after(self) -> float:
        snap = self._snap()
        return float((snap.security if snap else {}).get("offline_after_s", 90))

    async def sweep_once(self, now: float | None = None) -> int:
        """Close v2 connections silent past offline_after_s; returns count."""
        after = self._offline_after()
        now = now if now is not None else time.time()
        closed = 0
        for dc in list(self.registry.conns.values()):
            if dc.proto < 2:
                continue
            if now - dc.hb_last > after:
                log.info("hb timeout dev=%s silent=%.0fs", dc.device_id, now - dc.hb_last)
                self.registry.detach(dc)
                await _close_quietly(dc.conn, code=4002)
                closed += 1
        return closed

    async def _sweeper(self) -> None:
        while True:
            await asyncio.sleep(10)
            try:
                await self.sweep_once()
            except Exception:  # noqa: BLE001
                log.exception("heartbeat sweeper failed")

    # -- lifecycle -------------------------------------------------------
    async def start(self) -> None:
        self._server = await serve(
            self.handler, self.host, self.port,
            process_request=self.process_request,
            ping_interval=20, ping_timeout=20, max_size=1 << 20,
        )
        self._sweep_task = asyncio.create_task(self._sweeper())
        log.info("ws server listening on %s:%d", self.host, self.port)

    async def stop(self) -> None:
        if self._sweep_task is not None:
            self._sweep_task.cancel()
            self._sweep_task = None
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
