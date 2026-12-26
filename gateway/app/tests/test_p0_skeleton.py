"""P0 skeleton tests: config validate/hot-reload, migrations, cfg build,
WS v1 protocol, /health probes."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]  # repo root
sys.path.insert(0, str(ROOT))

from gateway.app import config as cfgmod  # noqa: E402
from gateway.app import db as dbmod  # noqa: E402
from gateway.app import ws as wsmod  # noqa: E402

APP_DIR = ROOT / "gateway" / "app"


# ---------------------------------------------------------------- config
def test_config_loads_and_validates():
    mgr = cfgmod.ConfigManager(APP_DIR / "system_config.json")
    assert mgr.load() is True
    s = mgr.snap()
    assert s.config_version >= 1
    assert len(s.frame_map["frames"]) == 11
    assert set(s.audience_policies) == {"primary", "middle", "college", "adult"}
    assert mgr.lexicon("lexicon_crisis.json")  # terms loaded (list[str])
    assert s.default_voice() == "zh_male_wennuanahu_uranus_bigtts"


def test_config_rejects_bad_and_keeps_old(tmp_path):
    p = tmp_path / "cfg.json"
    p.write_text(json.dumps({"config_version": 1}), encoding="utf-8")
    mgr = cfgmod.ConfigManager(p)
    assert mgr.load() is False
    assert mgr.last_error and not mgr.loaded()


def test_validate_rejects_wrong_frame_count():
    raw = json.loads((APP_DIR / "system_config.json").read_text(encoding="utf-8"))
    raw["frame_map"]["frames"] = raw["frame_map"]["frames"][:10]
    with pytest.raises(cfgmod.ConfigError):
        cfgmod.validate(raw)


def test_validate_rejects_bad_hhmm_and_action_frame():
    raw = json.loads((APP_DIR / "system_config.json").read_text(encoding="utf-8"))
    raw["quiet_hours"]["primary"]["segments"][0]["start"] = "25:00"
    with pytest.raises(cfgmod.ConfigError):
        cfgmod.validate(raw)
    raw = json.loads((APP_DIR / "system_config.json").read_text(encoding="utf-8"))
    raw["frame_map"]["actions"][0]["steps"][0]["frame"] = "nope"
    with pytest.raises(cfgmod.ConfigError):
        cfgmod.validate(raw)


def test_config_hot_reload_updates_and_callback(tmp_path):
    src = json.loads((APP_DIR / "system_config.json").read_text(encoding="utf-8"))
    p = tmp_path / "system_config.json"
    p.write_text(json.dumps(src), encoding="utf-8")
    for name in ("lexicon_crisis.json", "lexicon_crisis_teen.json", "lexicon_highrisk.json"):
        (tmp_path / name).write_text((APP_DIR / name).read_text(encoding="utf-8"), encoding="utf-8")

    mgr = cfgmod.ConfigManager(p)
    assert mgr.load() is True
    seen = []
    mgr.on_change.append(lambda snap: seen.append(snap.config_version))

    src["config_version"] = 2
    p.write_text(json.dumps(src), encoding="utf-8")
    assert mgr.load() is True
    assert mgr.snap().config_version == 2
    assert seen == [2]

    # bad file -> keep old snapshot, record error
    p.write_text("{ not json", encoding="utf-8")
    assert mgr.load() is False
    assert mgr.snap().config_version == 2
    assert mgr.last_error

    # restoring a valid file clears the error (even with the same mtime/size)
    p.write_text(json.dumps(src), encoding="utf-8")
    assert mgr.load() is True
    assert mgr.last_error is None


def test_watch_recovers_from_same_mtime_restore(tmp_path):
    """Bad config then restore that keeps mtime+size: watcher must still recover."""
    import os
    import time

    src = json.loads((APP_DIR / "system_config.json").read_text(encoding="utf-8"))
    p = tmp_path / "system_config.json"
    p.write_text(json.dumps(src), encoding="utf-8")
    for name in ("lexicon_crisis.json", "lexicon_crisis_teen.json", "lexicon_highrisk.json"):
        (tmp_path / name).write_text((APP_DIR / name).read_text(encoding="utf-8"), encoding="utf-8")

    mgr = cfgmod.ConfigManager(p)
    assert mgr.load() is True

    saved = p.read_bytes()
    st = os.stat(p)
    p.write_text('{"config_version": 9}', encoding="utf-8")  # broken
    assert mgr.load() is False and mgr.last_error
    # restore original content AND original mtime/size (like cp -p / git checkout)
    p.write_bytes(saved)
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))

    async def _go():
        t = asyncio.create_task(mgr.watch(0.05))
        try:
            for _ in range(40):
                await asyncio.sleep(0.05)
                if mgr.last_error is None:
                    break
        finally:
            t.cancel()

    asyncio.run(_go())
    assert mgr.last_error is None
    assert mgr.snap().config_version == src["config_version"]


def test_build_device_cfg_bound_vs_unbound():
    mgr = cfgmod.ConfigManager(APP_DIR / "system_config.json")
    mgr.load()
    snap = mgr.snap()
    dev = {"cfg_ver": 7, "device_id": "dev1"}
    prof = {
        "device_id": "dev1", "avatar_name": "小泰迪", "persona": "温柔治愈",
        "catchphrase": "", "voice": None, "asset_type": None, "asset_ver": 0,
        "owner_nickname": "", "owner_gender": "undisclosed", "audience": "middle",
        "volume": 60,
    }
    unbound = cfgmod.build_device_cfg(snap, dev, prof, bound=False)
    assert unbound == {"cfg_ver": 7, "greet": snap.greet["text"]}

    cfg = cfgmod.build_device_cfg(snap, dev, prof, bound=True)
    assert cfg["cfg_ver"] == 7
    assert cfg["voice"] == snap.default_voice()
    assert cfg["quiet_hours"] == snap.quiet_hours_for("middle")
    assert "owner_nickname" in cfg and "frame_map" in cfg


# ---------------------------------------------------------------- db
def test_migrate_creates_all_tables(tmp_path):
    db = dbmod.DB(tmp_path / "t.db")
    db.connect()
    try:
        ran = db.migrate()
        assert ran == [1, 2]  # 001_init + 002_assets_delivery (P4)
        tables = {r[0] for r in db.run_sync(
            lambda c: c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall())}
        expected = {
            "schema_migrations", "devices", "bindings", "profiles", "memories",
            "assets", "upload_logs", "usage_daily", "crisis_events", "pair_codes",
            "web_sessions",
        }
        assert expected <= tables
        # idempotent
        assert db.migrate() == []
        assert db.ping() is True
    finally:
        db.close()


def test_db_helpers_device_and_profile(tmp_path):
    db = dbmod.DB(tmp_path / "t.db")
    db.connect()
    db.migrate()

    def _work(conn):
        dbmod.upsert_device(conn, "esp32-a", fw="1.0.0")
        dbmod.upsert_device(conn, "esp32-a", fw=None)  # idempotent, keeps fw
        dev = dbmod.get_device(conn, "esp32-a")
        assert dev["state"] == "unbound"
        assert dev["fw"] == "1.0.0"
        assert dbmod.active_binding(conn, "esp32-a") is None
        prof = dbmod.ensure_profile(conn, "esp32-a")
        assert prof["avatar_name"] == "小泰迪" and prof["audience"] == "adult"
        assert dbmod.ensure_profile(conn, "esp32-a")["device_id"] == "esp32-a"
        assert dbmod.bump_cfg_ver(conn, "esp32-a") == 1
        conn.commit()

    db.run_sync(_work)
    db.close()


def test_time_helpers_utc_and_shanghai():
    ts = dbmod.now_utc()
    assert ts.endswith("Z") and "T" in ts
    assert len(dbmod.today_shanghai()) == 10


# ---------------------------------------------------------------- ws / health
def _run(coro):
    return asyncio.run(coro)


def test_ws_v1_hello_ping_and_health(tmp_path):
    async def _go():
        db = dbmod.DB(tmp_path / "t.db")
        db.connect()
        db.migrate()
        mgr = cfgmod.ConfigManager(APP_DIR / "system_config.json")
        mgr.load()
        registry = wsmod.DeviceRegistry(cfg=mgr, db=db)
        srv = wsmod.WsServer("127.0.0.1", 0, registry=registry, db=db, cfg=mgr)
        await srv.start()
        port = srv._server.sockets[0].getsockname()[1]
        try:
            import aiohttp

            async with aiohttp.ClientSession() as s:
                async with s.get(f"http://127.0.0.1:{port}/health") as r:
                    data = await r.json()
                    assert r.status == 200
                    assert data["ok"] is True and data["db_ok"] is True
                    assert data["cfg_version"] >= 1
                    assert data["online_devices"] == 0

            import websockets

            async with websockets.connect(f"ws://127.0.0.1:{port}") as c:
                await c.send(json.dumps({"type": "hello", "device": "esp32-test", "proto": 1}))
                hello = json.loads(await asyncio.wait_for(c.recv(), 2))
                assert hello["type"] == "hello_ok" and hello["proto"] == 1
                assert hello["history_turns"] == 3
                assert registry.online("esp32-test")

                await c.send(json.dumps({"type": "ping"}))
                pong = json.loads(await asyncio.wait_for(c.recv(), 2))
                assert pong["type"] == "pong" and "ts" in pong
                assert srv.registry.online_devices == 1
            # after disconnect the registry is cleaned
            await asyncio.sleep(0.1)
            assert srv.registry.online_devices == 0
        finally:
            await srv.stop()
            db.close()

    _run(_go())


def test_ws_unknown_type_and_bad_json(tmp_path):
    async def _go():
        db = dbmod.DB(tmp_path / "t.db")
        db.connect()
        db.migrate()
        mgr = cfgmod.ConfigManager(APP_DIR / "system_config.json")
        mgr.load()
        registry = wsmod.DeviceRegistry(cfg=mgr, db=db)
        srv = wsmod.WsServer("127.0.0.1", 0, registry=registry, db=db, cfg=mgr)
        await srv.start()
        port = srv._server.sockets[0].getsockname()[1]
        try:
            import websockets

            async with websockets.connect(f"ws://127.0.0.1:{port}") as c:
                await c.send("not json")
                r1 = json.loads(await asyncio.wait_for(c.recv(), 2))
                assert r1["code"] == "bad_json"
                await c.send(json.dumps({"type": "nope"}))
                r2 = json.loads(await asyncio.wait_for(c.recv(), 2))
                assert r2["code"] == "unknown_type"
        finally:
            await srv.stop()
            db.close()

    _run(_go())


def test_ws_start_stop_too_short(tmp_path):
    """start + tiny pcm + stop -> error too_short (no upstream call)."""
    async def _go():
        db = dbmod.DB(tmp_path / "t.db")
        db.connect()
        db.migrate()
        mgr = cfgmod.ConfigManager(APP_DIR / "system_config.json")
        mgr.load()
        registry = wsmod.DeviceRegistry(cfg=mgr, db=db)
        srv = wsmod.WsServer("127.0.0.1", 0, registry=registry, db=db, cfg=mgr)
        await srv.start()
        port = srv._server.sockets[0].getsockname()[1]
        try:
            import websockets

            async with websockets.connect(f"ws://127.0.0.1:{port}") as c:
                await c.send(json.dumps({"type": "hello", "device": "esp32-t", "proto": 1}))
                await asyncio.wait_for(c.recv(), 2)
                await c.send(json.dumps({"type": "start", "sr": 16000}))
                r = json.loads(await asyncio.wait_for(c.recv(), 2))
                assert r["type"] == "started"
                await c.send(b"\x00\x00" * 100)  # 200 bytes < 100ms
                await c.send(json.dumps({"type": "stop"}))
                r2 = json.loads(await asyncio.wait_for(c.recv(), 3))
                assert r2["type"] == "error" and r2["code"] == "too_short"
        finally:
            await srv.stop()
            db.close()

    _run(_go())
