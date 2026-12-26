"""P2 tests: pairing claim / web session / unbind / legacy_hint + /api/* (doc/07 §8)."""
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
from gateway.app import http_api  # noqa: E402
from gateway.app import pairing  # noqa: E402
from gateway.app import ws as wsmod  # noqa: E402

APP_DIR = ROOT / "gateway" / "app"


def _run(coro):
    return asyncio.run(coro)


def _mgr() -> cfgmod.ConfigManager:
    m = cfgmod.ConfigManager(APP_DIR / "system_config.json")
    assert m.load() is True
    return m


def _db(tmp_path) -> dbmod.DB:
    d = dbmod.DB(tmp_path / "t.db")
    d.connect()
    d.migrate()
    return d


def _code(db, did: str) -> str:
    def _w(conn):
        k = pairing.issue_pair_code(conn, did, ttl_s=300)
        conn.commit()
        return k

    return db.run_sync(_w)


async def _recv(ws, timeout=2):
    return json.loads(await asyncio.wait_for(ws.recv(), timeout))


# ---------------------------------------------------------------- pure pairing
def test_claim_success_creates_binding_and_session(tmp_path):
    db = _db(tmp_path)
    try:
        mgr = _mgr()
        guard = pairing.PairGuard()
        did = "esp32-c1"
        k = _code(db, did)

        def _c(conn):
            r = pairing.claim(conn, did, k, guard=guard, security=mgr.snap().security)
            row = {
                "bindings": [dict(x) for x in conn.execute(
                    "SELECT * FROM bindings WHERE device_id=?", (did,)).fetchall()],
                "sessions": conn.execute(
                    "SELECT COUNT(*) FROM web_sessions WHERE device_id=?", (did,)).fetchone()[0],
                "dev": dbmod.get_device(conn, did),
                "code_used": conn.execute(
                    "SELECT used FROM pair_codes WHERE code=?", (k,)).fetchone()[0],
            }
            return r, row

        r, row = db.run_sync(_c)
        assert r["ok"] is True and len(r["token"]) == 64
        assert row["dev"]["state"] == "bound" and row["dev"]["cfg_ver"] == 1
        assert row["code_used"] == 1 and row["sessions"] == 1
        b = row["bindings"][0]
        assert b["status"] == "active"
        assert b["token_hash"] == dbmod.token_hash(r["token"])
        assert r["token"] not in json.dumps(row["bindings"], default=str)  # no plaintext token
        # session cookie resolves back to the same binding
        s = db.run_sync(lambda c: pairing.verify_web_session(c, r["sid"]))
        assert s["device_id"] == did and s["binding_id"] == b["id"]
        # claiming the same code twice fails
        r2 = db.run_sync(lambda c: pairing.claim(
            c, did, k, guard=guard, security=mgr.snap().security))
        assert r2["ok"] is False and r2["status"] == 401
    finally:
        db.close()


def test_claim_wrong_device_and_lock_after_five_failures(tmp_path):
    db = _db(tmp_path)
    try:
        mgr = _mgr()
        guard = pairing.PairGuard()
        did = "esp32-c2"
        k = _code(db, did)

        def _bad(conn):
            return pairing.claim(conn, "esp32-other", k, guard=guard,
                                 security=mgr.snap().security)

        # code belongs to another device -> failure counted for that device
        assert db.run_sync(_bad)["ok"] is False
        assert guard.locked("esp32-other") is False and guard.locked(did) is False
        for _ in range(5):
            db.run_sync(lambda c: pairing.claim(c, did, "000000", guard=guard,
                                                security=mgr.snap().security))
        assert guard.locked(did) is True
        # even the right code is refused while locked
        r = db.run_sync(lambda c: pairing.claim(c, did, k, guard=guard,
                                                security=mgr.snap().security))
        assert r["ok"] is False and r["status"] == 401
        assert "次数" in r["text"]
        # lock expires -> right code works again
        guard._state[did][1] = 0
        r = db.run_sync(lambda c: pairing.claim(c, did, k, guard=guard,
                                                security=mgr.snap().security))
        assert r["ok"] is True
    finally:
        db.close()


def test_claim_expired_code_fails(tmp_path):
    from datetime import datetime, timedelta, timezone

    db = _db(tmp_path)
    try:
        mgr = _mgr()
        guard = pairing.PairGuard()

        def _w(conn):
            k = pairing.issue_pair_code(conn, "esp32-c3", ttl_s=1)
            conn.commit()
            later = datetime.now(timezone.utc) + timedelta(seconds=5)
            return pairing.claim(conn, "esp32-c3", k, guard=guard,
                                 security=mgr.snap().security, now_dt=later)

        r = db.run_sync(_w)
        assert r["ok"] is False and r["status"] == 401
    finally:
        db.close()


def test_claim_supersedes_previous_active_binding(tmp_path):
    db = _db(tmp_path)
    try:
        mgr = _mgr()
        guard = pairing.PairGuard()
        did = "esp32-c4"
        k1 = _code(db, did)
        r1 = db.run_sync(lambda c: pairing.claim(c, did, k1, guard=guard,
                                                 security=mgr.snap().security))
        k2 = _code(db, did)
        r2 = db.run_sync(lambda c: pairing.claim(c, did, k2, guard=guard,
                                                 security=mgr.snap().security))
        assert r1["ok"] and r2["ok"]

        def _rows(conn):
            return [dict(x) for x in conn.execute(
                "SELECT id, status, token_hash FROM bindings WHERE device_id=?"
                " ORDER BY id", (did,)).fetchall()]

        rows = db.run_sync(_rows)
        assert len(rows) == 2
        assert rows[0]["status"] == "revoked" and rows[1]["status"] == "active"
        # old token no longer verifies, new one does
        assert db.run_sync(lambda c: dbmod.verify_token(c, did, r1["token"])) is None
        assert db.run_sync(lambda c: dbmod.verify_token(c, did, r2["token"])) is not None
        # old web session is dead (binding revoked)
        assert db.run_sync(lambda c: pairing.verify_web_session(c, r1["sid"])) is None
        assert db.run_sync(lambda c: pairing.verify_web_session(c, r2["sid"])) is not None
    finally:
        db.close()


def test_web_session_expiry_and_purge(tmp_path):
    from datetime import datetime, timedelta, timezone

    db = _db(tmp_path)
    try:
        mgr = _mgr()
        k = _code(db, "esp32-c5")
        r = db.run_sync(lambda c: pairing.claim(
            c, "esp32-c5", k, guard=pairing.PairGuard(), security=mgr.snap().security))
        sid = r["sid"]
        future = datetime.now(timezone.utc) + timedelta(hours=25)
        assert db.run_sync(lambda c: pairing.verify_web_session(c, sid)) is not None
        assert db.run_sync(lambda c: pairing.verify_web_session(c, sid, now_dt=future)) is None
        # expiry deletes the row on sight
        n = db.run_sync(lambda c: c.execute("SELECT COUNT(*) FROM web_sessions").fetchone()[0])
        assert n == 0
        # purge drops old pair codes (expired or used >1 day ago)
        old = datetime.now(timezone.utc) + timedelta(days=2)
        db.run_sync(lambda c: pairing.issue_pair_code(c, "esp32-c6"))
        out = db.run_sync(lambda c: pairing.purge_expired(c, now_dt=old))
        assert out["pair_codes"] >= 1
    finally:
        db.close()


def test_unbind_keeps_memory_and_profile(tmp_path):
    db = _db(tmp_path)
    try:
        mgr = _mgr()
        did = "esp32-u1"
        k = _code(db, did)
        r = db.run_sync(lambda c: pairing.claim(
            c, did, k, guard=pairing.PairGuard(), security=mgr.snap().security))

        def _work(conn):
            conn.execute(
                "INSERT INTO memories(device_id, owner, category, content, first_seen,"
                " last_seen, updated_at) VALUES(?,?,'M1','喜欢恐龙',?,?,?)",
                (did, did, dbmod.now_utc(), dbmod.now_utc(), dbmod.now_utc()))
            conn.commit()
            pairing.unbind(conn, did)
            conn.commit()
            return (dbmod.get_device(conn, did),
                    dbmod.active_binding(conn, did),
                    conn.execute("SELECT COUNT(*) FROM memories WHERE device_id=?",
                                 (did,)).fetchone()[0],
                    dbmod.get_profile(conn, did),
                    dbmod.verify_token(conn, did, r["token"]))

        dev, active, nmem, prof, tok = db.run_sync(_work)
        assert dev["state"] == "unbound" and dev["cfg_ver"] == 2
        assert active is None and tok is None
        assert nmem == 1 and prof is not None
        # web session survives (binding revoked -> verify fails, row still there)
        assert db.run_sync(lambda c: pairing.verify_web_session(c, r["sid"])) is None
    finally:
        db.close()


def test_legacy_hint_rules(tmp_path):
    db = _db(tmp_path)
    try:
        mgr = _mgr()
        did = "esp32-h1"
        k1 = _code(db, did)
        r1 = db.run_sync(lambda c: pairing.claim(
            c, did, k1, guard=pairing.PairGuard(), security=mgr.snap().security))

        def _add_mem(conn, content="喜欢恐龙"):
            conn.execute(
                "INSERT INTO memories(device_id, owner, category, content, first_seen,"
                " last_seen, updated_at) VALUES(?,?,'M1',?,?,?,?)",
                (did, did, content, dbmod.now_utc(), dbmod.now_utc(), dbmod.now_utc()))
            conn.commit()

        # fresh device, no revoked binding -> no hint
        assert db.run_sync(lambda c: pairing.legacy_hint(c, did))["hint"] is False
        # unbind (revoked) but no memories -> no hint
        db.run_sync(lambda c: pairing.unbind(c, did))
        assert db.run_sync(lambda c: pairing.legacy_hint(c, did))["hint"] is False
        # revoked + memories -> hint with the agreed text
        db.run_sync(_add_mem)
        h = db.run_sync(lambda c: pairing.legacy_hint(c, did))
        assert h["hint"] is True and "长按设备屏幕 3 秒" in h["text"]
        # 清除设备 marks bindings cleared -> hint off
        db.run_sync(lambda c: (c.execute(
            "UPDATE bindings SET status='cleared', cleared_at=? WHERE device_id=?",
            (dbmod.now_utc(), did)), c.commit()))
        assert db.run_sync(lambda c: pairing.legacy_hint(c, did))["hint"] is False
        assert r1["ok"] is True
    finally:
        db.close()


def test_validate_profile_rules():
    snap = _mgr().snap()
    good = {
        "avatar_name": "小泰迪", "persona": "温柔治愈", "catchphrase": "",
        "voice": snap.default_voice(), "asset_type": "pet",
        "owner_nickname": "小明", "owner_gender": "male", "audience": "middle",
        "volume": 60,
    }
    vals, errs = http_api.validate_profile(good, snap)
    assert errs == [] and vals == good
    # required fields cannot be blank
    _, errs = http_api.validate_profile(
        {"avatar_name": "  ", "owner_nickname": ""}, snap)
    assert len(errs) == 2
    # lengths / enums
    _, errs = http_api.validate_profile(
        {"avatar_name": "一二三四五六七八九", "catchphrase": "一二三四五六七八九十一",
         "persona": "未知", "owner_nickname": "一二三四五六七八九十一二三",
         "owner_gender": "x", "audience": "kid", "volume": 101,
         "voice": "nope", "asset_type": "robot"}, snap)
    assert len(errs) == 9
    # volume accepts 0..100 and numeric strings
    vals, errs = http_api.validate_profile({"volume": "0"}, snap)
    assert errs == [] and vals["volume"] == 0
    # empty voice falls back to default (None stored)
    vals, errs = http_api.validate_profile({"voice": ""}, snap)
    assert errs == [] and vals["voice"] is None
    # unknown keys ignored
    vals, errs = http_api.validate_profile({"bogus": 1}, snap)
    assert vals == {} and errs == []


# ---------------------------------------------------------------- HTTP API
async def _api(tmp_path):
    """Start ws + api on ephemeral ports against a temp DB."""
    import aiohttp.web as web

    db = _db(tmp_path)
    mgr = _mgr()
    registry = wsmod.DeviceRegistry(cfg=mgr, db=db)
    ws = wsmod.WsServer("127.0.0.1", 0, registry=registry, db=db, cfg=mgr)
    await ws.start()
    ws_port = ws._server.sockets[0].getsockname()[1]
    ctx = {"db": db, "cfg": mgr, "registry": registry, "started_at": 0.0, "ws": ws}
    app = http_api.build_api_app(ctx)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    api_port = site._server.sockets[0].getsockname()[1]
    return db, mgr, registry, ws, ws_port, api_port, runner


async def _close(db, ws, runner):
    await ws.stop()
    await runner.cleanup()
    db.close()


def test_api_requires_session_and_hides_other_devices(tmp_path):
    async def _go():
        import aiohttp

        db, mgr, registry, ws, ws_port, api_port, runner = await _api(tmp_path)
        base = f"http://127.0.0.1:{api_port}"
        try:
            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as s:
                r = await s.get(f"{base}/api/session")
                assert r.status == 401
                j = await r.json()
                assert j["error"] == "unauthorized" and j["text"]
                r = await s.get(f"{base}/api/device/esp32-x/profile")
                assert r.status == 401
                r = await s.get(f"{base}/api/voices")
                assert r.status == 401
                # claim another device -> then access to a foreign device is 403
                did = "esp32-a1"
                k = await db.run(lambda c: _issue(c, did))
                async with s.post(f"{base}/api/pair/claim", json={"did": did, "k": k}) as r:
                    assert r.status == 200
                    j = await r.json()
                    assert j["ok"] is True and r.cookies.get("rb_sid")
                async with s.get(f"{base}/api/device/esp32-other/profile") as r:
                    assert r.status == 403
                # asset endpoints (P4): 401 anonymous, real handlers with a session
                async with aiohttp.ClientSession() as anon:
                    async with anon.get(f"{base}/api/device/{did}/quota") as r:
                        assert r.status == 401
                async with s.get(f"{base}/api/device/{did}/quota") as r:
                    assert r.status == 200
                    j = await r.json()
                    assert j["daily_limit"] >= 0 and j["today_left"] >= 0
                    assert j["month_left"] >= 0 and j["limit_text"]
                async with s.get(f"{base}/api/device/{did}/asset/99") as r:
                    assert r.status == 404
                    assert (await r.json())["error"] == "not_found"
                async with s.get(f"{base}/nope") as r:
                    assert r.status == 404
        finally:
            await _close(db, ws, runner)

    _run(_go())


def _issue(conn, did):
    k = pairing.issue_pair_code(conn, did, ttl_s=300)
    conn.commit()
    return k


def test_api_claim_bind_ok_and_cfg_update_on_device(tmp_path):
    async def _go():
        import aiohttp
        import websockets

        db, mgr, registry, ws, ws_port, api_port, runner = await _api(tmp_path)
        base = f"http://127.0.0.1:{api_port}"
        did = "esp32-a2"
        try:
            async with websockets.connect(f"ws://127.0.0.1:{ws_port}") as c:
                await c.send(json.dumps({"type": "hello", "device": did, "proto": 2,
                                         "cfg_ver": 0, "fw": "1.3.0"}))
                h = await _recv(c)
                assert set(h["cfg"]) == {"cfg_ver", "greet"}
                pc = await _recv(c)
                k = pc["k"]
                async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as s:
                    async with s.post(f"{base}/api/pair/claim",
                                      json={"did": did, "k": k}) as r:
                        assert r.status == 200
                        j = await r.json()
                        assert j["ok"] is True and j["device_id"] == did
                        sc = r.headers.get("Set-Cookie") or ""
                        assert "rb_sid=" in sc and "HttpOnly" in sc and "SameSite=Lax" in sc
                        sid = r.cookies.get("rb_sid").value
                # device gets bind_ok{token} then the full cfg_update
                evt = await _recv(c)
                assert evt["type"] == "bind_ok" and len(evt["token"]) == 64
                token = evt["token"]
                upd = await _recv(c)
                assert upd["type"] == "cfg_update" and upd["cfg_ver"] == 1
                assert "avatar_name" in upd["patch"] and "quiet_hours" in upd["patch"]
                # ack with the new cfg_ver is silent
                await c.send(json.dumps({"type": "cfg_ack", "cfg_ver": 1}))
                # the token works on a fresh hello
                async with websockets.connect(f"ws://127.0.0.1:{ws_port}") as c2:
                    await c2.send(json.dumps({"type": "hello", "device": did, "proto": 2,
                                              "cfg_ver": 0, "token": token}))
                    h2 = await _recv(c2)
                    assert h2["type"] == "hello_ok" and "cfg" in h2
                    assert h2["cfg"]["cfg_ver"] == 1 and "owner_nickname" in h2["cfg"]
                    # web session gives the device summary while c2 is online
                    async with aiohttp.ClientSession(cookies={"rb_sid": sid}) as s:
                        async with s.get(f"{base}/api/session") as r:
                            j = await r.json()
                            assert j["device_id"] == did and j["setup_done"] is False
                            assert j["device"]["online"] is True
                        async with s.get(f"{base}/api/device/{did}") as r:
                            j = await r.json()
                            assert j["online"] is True and j["cfg_ver"] == 1
                            assert j["fw"] == "1.3.0"
                            assert j["avatar_preview_url"].startswith("/static/")
        finally:
            await _close(db, ws, runner)

    _run(_go())


def test_api_profile_put_validates_bumps_and_pushes(tmp_path):
    async def _go():
        import aiohttp

        db, mgr, registry, ws, ws_port, api_port, runner = await _api(tmp_path)
        base = f"http://127.0.0.1:{api_port}"
        did = "esp32-a3"
        try:
            k = await db.run(lambda c: _issue(c, did))
            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as s:
                async with s.post(f"{base}/api/pair/claim",
                                  json={"did": did, "k": k}) as r:
                    assert r.status == 200
                # invalid -> 400, text lists the field problems, no cfg bump
                async with s.put(f"{base}/api/device/{did}/profile",
                                 json={"avatar_name": "", "volume": 999}) as r:
                    assert r.status == 400
                    j = await r.json()
                    assert j["error"] == "bad_request" and "形象名" in j["text"]
                async with s.get(f"{base}/api/device/{did}/profile") as r:
                    assert (await r.json())["avatar_name"] == "小泰迪"
                # unknown-only body -> 400
                async with s.put(f"{base}/api/device/{did}/profile",
                                 json={"bogus": 1}) as r:
                    assert r.status == 400
                # malformed JSON -> 400
                async with s.put(f"{base}/api/device/{did}/profile",
                                 data="not json") as r:
                    assert r.status == 400
                # device is offline -> DB still updated, cfg_ver bumped
                async with s.put(f"{base}/api/device/{did}/profile",
                                 json={"owner_nickname": "小红", "audience": "primary"}) as r:
                    assert r.status == 200
                    j = await r.json()
                    assert j["owner_nickname"] == "小红" and j["cfg_ver"] == 2
                dev = db.run_sync(lambda c: dbmod.get_device(c, did))
                assert dev["cfg_ver"] == 2
        finally:
            await _close(db, ws, runner)

    _run(_go())


def test_api_profile_put_pushes_cfg_update_to_online_device(tmp_path):
    async def _go():
        import aiohttp
        import websockets

        db, mgr, registry, ws, ws_port, api_port, runner = await _api(tmp_path)
        base = f"http://127.0.0.1:{api_port}"
        did = "esp32-a4"
        snap = mgr.snap()
        try:
            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as s:
                # bind and stay connected (the connection is promoted to bound)
                async with websockets.connect(f"ws://127.0.0.1:{ws_port}") as c:
                    await c.send(json.dumps({"type": "hello", "device": did, "proto": 2,
                                             "cfg_ver": 0}))
                    await _recv(c)
                    pc = await _recv(c)
                    async with s.post(f"{base}/api/pair/claim",
                                      json={"did": did, "k": pc["k"]}) as r:
                        assert r.status == 200
                    _ = await _recv(c)  # bind_ok
                    u1 = await _recv(c)  # cfg_update (cfg_ver 1)
                    assert u1["type"] == "cfg_update" and u1["cfg_ver"] == 1

                    body = {"owner_nickname": "小明", "owner_gender": "male",
                            "audience": "middle", "avatar_name": "小团子",
                            "persona": "活泼元气", "catchphrase": "冲鸭",
                            "voice": snap.default_voice(), "volume": 80}
                    async with s.put(f"{base}/api/device/{did}/profile", json=body) as r:
                        assert r.status == 200
                        j = await r.json()
                        assert j["owner_nickname"] == "小明" and j["setup_done"] is True
                        assert j["cfg_ver"] == 2
                    u2 = await _recv(c)
                    assert u2["type"] == "cfg_update" and u2["cfg_ver"] == 2
                    p = u2["patch"]
                    assert p["owner_nickname"] == "小明" and p["avatar_name"] == "小团子"
                    assert p["audience"] == "middle"
                    # quiet_hours follows the audience tier
                    assert p["quiet_hours"] == snap.quiet_hours_for("middle")
                    # GET reflects the stored values
                    async with s.get(f"{base}/api/device/{did}/profile") as r:
                        j2 = await r.json()
                        assert j2["volume"] == 80 and j2["persona"] == "活泼元气"
                    # voices endpoint returns the S-04 list
                    async with s.get(f"{base}/api/voices") as r:
                        v = await r.json()
                        assert v["voices"][0]["id"] == snap.default_voice()
        finally:
            await _close(db, ws, runner)

    _run(_go())


def test_api_show_qr_online_vs_offline(tmp_path):
    async def _go():
        import aiohttp
        import websockets

        db, mgr, registry, ws, ws_port, api_port, runner = await _api(tmp_path)
        base = f"http://127.0.0.1:{api_port}"
        did = "esp32-a5"
        try:
            k = await db.run(lambda c: _issue(c, did))
            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as s:
                async with s.post(f"{base}/api/pair/claim",
                                  json={"did": did, "k": k}) as r:
                    assert r.status == 200
                # device offline -> 409 offline with the 11.21 text
                async with s.post(f"{base}/api/device/{did}/show_qr") as r:
                    assert r.status == 409
                    j = await r.json()
                    assert j["error"] == "offline" and "长按设备屏幕" in j["text"]
                # device online (bound) -> show_qr + pair_code
                async with websockets.connect(f"ws://127.0.0.1:{ws_port}") as c:
                    await c.send(json.dumps({"type": "hello", "device": did, "proto": 2,
                                             "cfg_ver": 0}))
                    await _recv(c)
                    _ = await _recv(c)
                    async with s.post(f"{base}/api/device/{did}/show_qr") as r:
                        assert r.status == 200
                        j = await r.json()
                        assert j["ok"] is True and j["k"].isdigit()
                    evt = await _recv(c)
                    assert evt["type"] == "show_qr" or evt["type"] == "pair_code"
                    evt2 = await _recv(c)
                    types = {evt["type"], evt2["type"]}
                    assert types == {"show_qr", "pair_code"}
        finally:
            await _close(db, ws, runner)

    _run(_go())


def test_api_unbind_state_and_legacy_hint_over_http(tmp_path):
    async def _go():
        import aiohttp
        import websockets

        db, mgr, registry, ws, ws_port, api_port, runner = await _api(tmp_path)
        base = f"http://127.0.0.1:{api_port}"
        did = "esp32-a6"
        try:
            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as s:
                async with websockets.connect(f"ws://127.0.0.1:{ws_port}") as c:
                    await c.send(json.dumps({"type": "hello", "device": did, "proto": 2,
                                             "cfg_ver": 0}))
                    await _recv(c)
                    pc = await _recv(c)
                    async with s.post(f"{base}/api/pair/claim",
                                      json={"did": did, "k": pc["k"]}) as r:
                        sid = r.cookies.get("rb_sid").value
                    _ = await _recv(c)  # bind_ok
                    _ = await _recv(c)  # cfg_update
                    await c.send(json.dumps({"type": "hb", "bat": 66, "vbus": 1}))
                    # state poll + device home expose the battery cache
                    async with aiohttp.ClientSession(cookies={"rb_sid": sid}) as s2:
                        async with s2.get(f"{base}/api/device/{did}/state") as r:
                            j = await r.json()
                            assert j["online"] is True and j["bat"] == 66 and j["vbus"] == 1
                        # add a memory + unbind -> device gets 'unbind'
                        db.run_sync(lambda cn: (cn.execute(
                            "INSERT INTO memories(device_id, owner, category, content,"
                            " first_seen, last_seen, updated_at) VALUES(?,?,'M1','喜欢恐龙',?,?,?)",
                            (did, did, dbmod.now_utc(), dbmod.now_utc(), dbmod.now_utc())),
                            cn.commit()))
                        async with s2.post(f"{base}/api/device/{did}/unbind") as r:
                            assert r.status == 200
                            j = await r.json()
                            assert j["ok"] is True and j["online_notified"] is True
                        ub = await _recv(c)
                        assert ub["type"] == "unbind"
                        # the old cookie is dead once the binding is revoked (07 §8.2)
                        async with s2.get(f"{base}/api/session") as r:
                            assert r.status == 401
                    # the device is still online (unbound now); a rescan uses a new code.
                    async with websockets.connect(f"ws://127.0.0.1:{ws_port}") as c2:
                        await c2.send(json.dumps({"type": "hello", "device": did, "proto": 2,
                                                  "cfg_ver": 0}))
                        await _recv(c2)
                        pc2 = await _recv(c2)
                        assert pc2["type"] == "pair_code"
                        async with aiohttp.ClientSession(
                                cookie_jar=aiohttp.CookieJar(unsafe=True)) as s4:
                            async with s4.post(f"{base}/api/pair/claim",
                                               json={"did": did, "k": pc2["k"]}) as r:
                                assert r.status == 200
                            # revoked history + memories -> legacy hint on
                            async with s4.get(f"{base}/api/device/{did}/legacy_hint") as r:
                                assert r.status == 200
                                j = await r.json()
                                assert j["hint"] is True and "清除设备" in j["text"]
        finally:
            await _close(db, ws, runner)

    _run(_go())
