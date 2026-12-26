"""Device WebSocket server (port 8787): v1 voice protocol + v2 skeleton.

P0 keeps the v1 protocol identical to gateway/server.py:
  hello -> hello_ok(proto:1)
  start -> started
  binary PCM frames
  stop  -> asr / reply / tts_start / PCM / tts_end
  abort -> aborted
  ping  -> pong

Plain-HTTP probes on the same port (no Upgrade header): /health, /stats.
v2 (cfg/pair_code/asset_*/hb/device_clear) lands in P1+ in `proto_v2` handlers.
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

from . import metrics
from .dialog import Session

log = logging.getLogger("gateway.ws")

MAX_PCM_BYTES = int(os.environ.get("GW_MAX_PCM_BYTES", str(2 * 1024 * 1024)))
HISTORY_TURNS = int(os.environ.get("HISTORY_TURNS", "3"))
WS_TOKEN = os.environ.get("GW_TOKEN", "").strip()
SERVICE = "robobuddy-gateway"


# ---------------------------------------------------------------- registry
class DeviceRegistry:
    """In-memory device connections + heartbeat/battery cache (doc/07 §5.1).

    Persistent state (binding/profile/asset) stays in SQLite; only the
    online state lives here.
    """

    def __init__(self, cfg=None, db=None):
        self.cfg = cfg
        self.db = db
        self.conns: dict[str, Any] = {}      # device_id -> DeviceConn
        self.bat: dict[str, tuple] = {}      # device_id -> (bat, vbus, at)
        self.started_at = time.time()

    # -- state -----------------------------------------------------------
    def online(self, device_id: str) -> bool:
        return device_id in self.conns

    @property
    def online_devices(self) -> int:
        return len(self.conns)

    def attach(self, conn) -> None:
        did = conn.device_id
        old = self.conns.get(did)
        self.conns[did] = conn
        if old is not None and old is not conn:
            # one connection per device: newest wins (06 11.10)
            try:
                asyncio.create_task(_close_quietly(old, code=4001))
            except RuntimeError:  # no running loop (tests)
                pass

    def detach(self, conn) -> None:
        if self.conns.get(conn.device_id) is conn:
            self.conns.pop(conn.device_id, None)

    def heartbeat(self, device_id: str, bat=None, vbus=None) -> None:
        self.bat[device_id] = (bat, vbus, time.time())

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
                 db=None, cfg=None):
        self.host = host
        self.port = port
        self.registry = registry
        self.db = db
        self.cfg = cfg
        self._server = None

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
        }

    # -- handler ---------------------------------------------------------
    async def handler(self, conn):
        metrics.STATS["connections"] += 1
        conn.device_id = "unknown"
        sr = 16000
        buf = bytearray()
        t_start = 0.0
        sess: Session | None = None
        try:
            async for msg in conn:
                if isinstance(msg, bytes):
                    if len(buf) + len(msg) > MAX_PCM_BYTES:
                        log.warning("pcm buffer over %d bytes, drop and wait for stop", MAX_PCM_BYTES)
                        buf.clear()
                        continue
                    buf.extend(msg)
                    continue
                try:
                    evt = json.loads(msg)
                except Exception:
                    await conn.send(json.dumps({"type": "error", "code": "bad_json"}))
                    continue
                t = evt.get("type") if isinstance(evt, dict) else None
                if t == "hello":
                    did = str(evt.get("device") or "unknown")[:64]
                    conn.device_id = did
                    sess = Session(conn, did, registry=self.registry,
                                   history_turns=HISTORY_TURNS)
                    self.registry.attach(conn)
                    await sess.send_json({"type": "hello_ok", "session": sess.id, "proto": 1,
                                          "history_turns": HISTORY_TURNS})
                    log.info("HELLO device=%s proto=%s remote=%s", did, evt.get("proto"),
                             conn.remote_address)
                elif t == "start":
                    if sess is None:
                        sess = Session(conn, conn.device_id, registry=self.registry,
                                       history_turns=HISTORY_TURNS)
                    sr = int(evt.get("sr") or 16000)
                    buf.clear()
                    t_start = time.monotonic()
                    await sess.handle_start()
                    await sess.send_json({"type": "started"})
                elif t == "stop":
                    if sess is None:
                        sess = Session(conn, conn.device_id, registry=self.registry,
                                       history_turns=HISTORY_TURNS)
                    pcm = bytes(buf)
                    buf.clear()
                    if not pcm:
                        await sess.send_json({"type": "error", "code": "empty"})
                        continue

                    async def _run(s=sess, p=pcm, ts=t_start, rate=sr):
                        await s.handle_stop(p, ts, rate)

                    if sess.turn_task and not sess.turn_task.done():
                        sess.aborting = True
                        sess.turn_task.cancel()
                        await asyncio.sleep(0)
                    sess.aborting = False
                    sess.turn_task = asyncio.create_task(_run())
                elif t == "abort":
                    if sess:
                        sess.aborting = True
                        if sess.turn_task and not sess.turn_task.done():
                            sess.turn_task.cancel()
                    await conn.send(json.dumps({"type": "aborted"}))
                elif t == "ping":
                    await conn.send(json.dumps({"type": "pong", "ts": int(time.time() * 1000)}))
                else:
                    await conn.send(json.dumps({"type": "error", "code": "unknown_type", "msg": t}))
        except Exception as e:  # noqa: BLE001 - connection errors are normal
            log.info("conn closed: %s", e)
        finally:
            if sess and sess.turn_task and not sess.turn_task.done():
                sess.aborting = True
                sess.turn_task.cancel()
            self.registry.detach(conn)

    # -- lifecycle -------------------------------------------------------
    async def start(self) -> None:
        self._server = await serve(
            self.handler, self.host, self.port,
            process_request=self.process_request,
            ping_interval=20, ping_timeout=20, max_size=1 << 20,
        )
        log.info("ws server listening on %s:%d", self.host, self.port)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
