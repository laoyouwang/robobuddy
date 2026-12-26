"""P1 tests: proto v2 hello/cfg token/cfg_ver flow, cfg_ack, hb + sweep,
system-change broadcast, pairing pair_code (doc/07 §4.2 §5.1 §5.2, 06 §8)."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from gateway.app import config as cfgmod  # noqa: E402
from gateway.app import db as dbmod  # noqa: E402
from gateway.app import pairing  # noqa: E402
from gateway.app import ws as wsmod  # noqa: E402

APP_DIR = ROOT / "gateway" / "app"
TOKEN = "a" * 64


def _run(coro):
    return asyncio.run(coro)


def _seed_binding(db, did: str, token: str = TOKEN) -> int:
    def _w(conn):
        dbmod.upsert_device(conn, did)
        cur = conn.execute(
            "INSERT INTO bindings(device_id, token_hash, status, created_at)"
            " VALUES(?,?,'active',?)",
            (did, dbmod.token_hash(token), dbmod.now_utc()),
        )
        conn.execute("UPDATE devices SET state='bound' WHERE device_id=?", (did,))
        conn.commit()
        return cur.lastrowid

    return db.run_sync(_w)


async def _start(tmp_path):
    db = dbmod.DB(tmp_path / "t.db")
    db.connect()
    db.migrate()
    mgr = cfgmod.ConfigManager(APP_DIR / "system_config.json")
    assert mgr.load() is True
    registry = wsmod.DeviceRegistry(cfg=mgr, db=db)
    srv = wsmod.WsServer("127.0.0.1", 0, registry=registry, db=db, cfg=mgr)
    await srv.start()
    port = srv._server.sockets[0].getsockname()[1]
    return db, mgr, registry, srv, port


async def _recv(ws, timeout=2):
    return json.loads(await asyncio.wait_for(ws.recv(), timeout))


# ---------------------------------------------------------------- hello v1
def test_v1_hello_is_unchanged(tmp_path):
    async def _go():
        db, mgr, registry, srv, port = await _start(tmp_path)
        try:
            import websockets

            async with websockets.connect(f"ws://127.0.0.1:{port}") as c:
                await c.send(json.dumps({"type": "hello", "device": "esp32-v1", "proto": 1}))
                h = await _recv(c)
                assert h["type"] == "hello_ok" and h["proto"] == 1
                assert "cfg" not in h and "pair_code" not in h
                # v1 keeps the voice path open without a token (backward compat)
                await c.send(json.dumps({"type": "start", "sr": 16000}))
                assert (await _recv(c))["type"] == "started"
                await c.send(b"\x00\x00" * 100)
                await c.send(json.dumps({"type": "stop"}))
                assert (await _recv(c, 3))["code"] == "too_short"
                await c.send(json.dumps({"type": "ping"}))
                assert (await _recv(c))["type"] == "pong"
        finally:
            await srv.stop()
            db.close()

    _run(_go())


# ---------------------------------------------------------------- hello v2
def test_v2_unbound_gets_minimal_cfg_and_pair_code(tmp_path):
    async def _go():
        db, mgr, registry, srv, port = await _start(tmp_path)
        try:
            import websockets

            async with websockets.connect(f"ws://127.0.0.1:{port}") as c:
                await c.send(json.dumps({"type": "hello", "device": "esp32-new",
                                         "proto": 2, "cfg_ver": 0, "fw": "1.3.0"}))
                h = await _recv(c)
                assert h["type"] == "hello_ok" and h["proto"] == 2
                assert h["cfg_ver"] == 0
                cfg = h["cfg"]
                assert set(cfg) == {"cfg_ver", "greet"}  # no user fields (06 11.14)
                assert cfg["greet"] == mgr.snap().greet["text"]
                pc = await _recv(c)
                assert pc["type"] == "pair_code" and len(pc["k"]) == 6 and pc["k"].isdigit()
                # unbound v2 device must not enter the voice path
                await c.send(json.dumps({"type": "start", "sr": 16000}))
                assert (await _recv(c))["code"] == "not_bound"
        finally:
            await srv.stop()
            db.close()

    _run(_go())


def test_v2_wrong_token_falls_to_unbound(tmp_path):
    async def _go():
        db, mgr, registry, srv, port = await _start(tmp_path)
        _seed_binding(db, "esp32-x")
        try:
            import websockets

            async with websockets.connect(f"ws://127.0.0.1:{port}") as c:
                await c.send(json.dumps({"type": "hello", "device": "esp32-x", "proto": 2,
                                         "cfg_ver": 0, "token": "wrong"}))
                h = await _recv(c)
                assert set(h["cfg"]) == {"cfg_ver", "greet"}
                assert (await _recv(c))["type"] == "pair_code"
            dev = db.run_sync(lambda cn: dbmod.get_device(cn, "esp32-x"))
            assert dev["state"] == "unbound"
        finally:
            await srv.stop()
            db.close()

    _run(_go())


def test_v2_bound_full_cfg_and_greet_once_per_day(tmp_path):
    async def _go():
        db, mgr, registry, srv, port = await _start(tmp_path)
        _seed_binding(db, "esp32-b")
        try:
            import websockets

            async with websockets.connect(f"ws://127.0.0.1:{port}") as c1:
                await c1.send(json.dumps({"type": "hello", "device": "esp32-b", "proto": 2,
                                          "cfg_ver": 0, "token": TOKEN}))
                h = await _recv(c1)
                cfg = h["cfg"]
                # user config (three blocks) + system block present
                for k in ("avatar_name", "persona", "catchphrase", "voice", "asset_type",
                          "asset_ver", "owner_nickname", "owner_gender", "audience",
                          "volume", "quiet_hours", "voices", "frame_map",
                          "default_asset_ver"):
                    assert k in cfg, k
                assert cfg["cfg_ver"] == h["cfg_ver"]
                assert cfg["greet"] == mgr.snap().greet["text"]
                # bound -> no pair_code
                with pytest.raises(asyncio.TimeoutError):
                    await _recv(c1, 0.3)
                dev = db.run_sync(lambda cn: dbmod.get_device(cn, "esp32-b"))
                assert dev["state"] == "bound"
                assert dev["greet_day"] == dbmod.today_shanghai()
            # same day, second hello with current cfg_ver -> no cfg, no greet
            async with websockets.connect(f"ws://127.0.0.1:{port}") as c2:
                cur = db.run_sync(lambda cn: dbmod.get_device(cn, "esp32-b"))["cfg_ver"]
                await c2.send(json.dumps({"type": "hello", "device": "esp32-b", "proto": 2,
                                          "cfg_ver": cur, "token": TOKEN}))
                h2 = await _recv(c2)
                assert h2["cfg_ver"] == cur
                assert "cfg" not in h2 and "greet" not in json.dumps(h2)
        finally:
            await srv.stop()
            db.close()

    _run(_go())


def test_v2_cfg_ver_mismatch_forces_full_cfg(tmp_path):
    async def _go():
        db, mgr, registry, srv, port = await _start(tmp_path)
        _seed_binding(db, "esp32-m")
        try:
            import websockets

            async with websockets.connect(f"ws://127.0.0.1:{port}") as c:
                # device cfg_ver ahead of the gateway (11.40: no history -> full cfg)
                await c.send(json.dumps({"type": "hello", "device": "esp32-m", "proto": 2,
                                          "cfg_ver": 99, "token": TOKEN}))
                h = await _recv(c)
                assert "cfg" in h and h["cfg"]["avatar_name"]
                # cfg_ver missing -> full cfg as well
                await c.send(json.dumps({"type": "hello", "device": "esp32-m", "proto": 2,
                                          "token": TOKEN}))
                # second hello on same connection: full cfg again (no greet, already daily)
                h2 = await _recv(c)
                assert "cfg" in h2 and "greet" not in h2["cfg"]
        finally:
            await srv.stop()
            db.close()

    _run(_go())


# ---------------------------------------------------------------- cfg_ack
def test_cfg_ack_matching_is_silent_and_mismatch_repushes(tmp_path):
    async def _go():
        db, mgr, registry, srv, port = await _start(tmp_path)
        _seed_binding(db, "esp32-a")
        try:
            import websockets

            async with websockets.connect(f"ws://127.0.0.1:{port}") as c:
                await c.send(json.dumps({"type": "hello", "device": "esp32-a", "proto": 2,
                                          "cfg_ver": 0, "token": TOKEN}))
                h = await _recv(c)
                cur = h["cfg_ver"]
                # matching ack -> nothing sent back
                await c.send(json.dumps({"type": "cfg_ack", "cfg_ver": cur}))
                with pytest.raises(asyncio.TimeoutError):
                    await _recv(c, 0.3)
                # mismatched ack -> idempotent cfg_update re-push
                await c.send(json.dumps({"type": "cfg_ack", "cfg_ver": cur - 1}))
                u = await _recv(c)
                assert u["type"] == "cfg_update" and u["cfg_ver"] == cur
                assert "avatar_name" in u["patch"] and "quiet_hours" in u["patch"]
                # unbound must not cfg_ack
                await c.send(json.dumps({"type": "hello", "device": "esp32-zz", "proto": 2,
                                          "cfg_ver": 0}))
                await _recv(c)  # hello_ok
                await _recv(c)  # pair_code
                await c.send(json.dumps({"type": "cfg_ack", "cfg_ver": 1}))
                assert (await _recv(c))["code"] == "not_bound"
        finally:
            await srv.stop()
            db.close()

    _run(_go())


# ---------------------------------------------------------------- hb
def test_hb_caches_battery_in_memory(tmp_path):
    async def _go():
        db, mgr, registry, srv, port = await _start(tmp_path)
        try:
            import websockets

            async with websockets.connect(f"ws://127.0.0.1:{port}") as c:
                await c.send(json.dumps({"type": "hello", "device": "esp32-h", "proto": 2}))
                await _recv(c)
                await _recv(c)
                await c.send(json.dumps({"type": "hb", "bat": 87, "vbus": 1}))
                await asyncio.sleep(0.05)
                bat, vbus, at = registry.bat_of("esp32-h")
                assert (bat, vbus) == (87, 1) and at > 0
        finally:
            await srv.stop()
            db.close()

    _run(_go())


def test_sweep_closes_stale_v2_but_keeps_v1(tmp_path):
    async def _go():
        db, mgr, registry, srv, port = await _start(tmp_path)
        try:
            import websockets

            async with websockets.connect(f"ws://127.0.0.1:{port}") as c2:
                await c2.send(json.dumps({"type": "hello", "device": "esp32-s2", "proto": 2}))
                await _recv(c2)
                await _recv(c2)
                async with websockets.connect(f"ws://127.0.0.1:{port}") as c1:
                    await c1.send(json.dumps({"type": "hello", "device": "esp32-s1", "proto": 1}))
                    await _recv(c1)
                    assert registry.online_devices == 2
                    import time as _time

                    n = await srv.sweep_once(now=_time.time() + 1000)
                    assert n == 1
                    assert not registry.online("esp32-s2")
                    assert registry.online("esp32-s1")  # v1 never swept
                    assert registry.offline("esp32-s1") is False
        finally:
            await srv.stop()
            db.close()

    _run(_go())


# ---------------------------------------------------------------- cfg_update broadcast
def test_system_change_bumps_all_and_broadcasts(tmp_path):
    async def _go():
        db, mgr, registry, srv, port = await _start(tmp_path)
        _seed_binding(db, "esp32-on")
        db.run_sync(lambda cn: dbmod.upsert_device(cn, "esp32-off"))
        try:
            import websockets

            async with websockets.connect(f"ws://127.0.0.1:{port}") as c:
                await c.send(json.dumps({"type": "hello", "device": "esp32-on", "proto": 2,
                                          "cfg_ver": 0, "token": TOKEN}))
                h = await _recv(c)
                v0 = h["cfg_ver"]
                pushed = await srv.broadcast_system_change()
                assert pushed == 1
                u = await _recv(c)
                assert u["type"] == "cfg_update" and u["cfg_ver"] == v0 + 1
                # system-only patch (07 §4.2): no user fields
                assert set(u["patch"]) == {"quiet_hours", "greet", "voices",
                                           "frame_map", "default_asset_ver"}
                v_on = db.run_sync(lambda cn: dbmod.get_device(cn, "esp32-on"))["cfg_ver"]
                v_off = db.run_sync(lambda cn: dbmod.get_device(cn, "esp32-off"))["cfg_ver"]
                assert v_on == v_off == v0 + 1
        finally:
            await srv.stop()
            db.close()

    _run(_go())


def test_on_system_change_callback_fires_only_on_version_bump(tmp_path):
    src = json.loads((APP_DIR / "system_config.json").read_text(encoding="utf-8"))
    p = tmp_path / "system_config.json"
    p.write_text(json.dumps(src), encoding="utf-8")
    for name in ("lexicon_crisis.json", "lexicon_crisis_teen.json", "lexicon_highrisk.json"):
        (tmp_path / name).write_text((APP_DIR / name).read_text(encoding="utf-8"), encoding="utf-8")
    mgr = cfgmod.ConfigManager(p)
    assert mgr.load() is True
    fired = []
    mgr.on_system_change.append(lambda snap: fired.append(snap.config_version))
    # same version edit -> no system-change callback
    p.write_text(json.dumps(src), encoding="utf-8")
    assert mgr.load() is True
    assert fired == []
    # version bump -> fires once
    src["config_version"] = 2
    p.write_text(json.dumps(src), encoding="utf-8")
    assert mgr.load() is True
    assert fired == [2]
    # bad config -> no callback
    p.write_text("{ bad", encoding="utf-8")
    assert mgr.load() is False
    assert fired == [2]


# ---------------------------------------------------------------- pairing
def test_pair_code_issue_invalidates_previous(tmp_path):
    db = dbmod.DB(tmp_path / "t.db")
    db.connect()
    db.migrate()
    try:
        def _w(conn):
            k1 = pairing.issue_pair_code(conn, "esp32-p", ttl_s=300)
            k2 = pairing.issue_pair_code(conn, "esp32-p", ttl_s=300)
            conn.commit()
            rows = conn.execute(
                "SELECT code, used FROM pair_codes WHERE device_id='esp32-p' ORDER BY created_at"
            ).fetchall()
            return k1, k2, [tuple(r) for r in rows]

        k1, k2, rows = db.run_sync(_w)
        assert len(k1) == 6 and k1.isdigit() and k2.isdigit() and k1 != k2
        by_code = dict(rows)
        assert by_code[k1] == 1 and by_code[k2] == 0
        # verify_token helper: active binding hash matches only
        from gateway.app.db import token_hash  # noqa: F401
    finally:
        db.close()
