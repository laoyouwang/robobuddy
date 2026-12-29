"""P5 tests: device_clear/clear_ok, file wipe, generation cancel,
turns.jsonl 7-day rotation, log redaction, loopback GW_HOST (doc/07 §5.2 / §10).
"""
from __future__ import annotations

import asyncio
import importlib
import io
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from gateway.app import assets as assetmod  # noqa: E402
from gateway.app import config as cfgmod  # noqa: E402
from gateway.app import db as dbmod  # noqa: E402
from gateway.app import dialog  # noqa: E402
from gateway.app import metrics as metricsmod  # noqa: E402
from gateway.app import pairing  # noqa: E402
from gateway.app import ws as wsmod  # noqa: E402

APP_DIR = ROOT / "gateway" / "app"
TOKEN = "b" * 64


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


def _jpeg_bytes(color=(240, 120, 90), size=(64, 64)) -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "JPEG", quality=90)
    return buf.getvalue()


def _png_bytes() -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (50, 50), (10, 200, 100)).save(buf, "PNG")
    return buf.getvalue()


def _bind(db, did: str, token: str | None = None) -> None:
    """Seed an active binding + bound device (token defaults per device)."""
    token = token or ((did + "_" * 64)[:64])

    def _w(conn):
        dbmod.upsert_device(conn, did)
        conn.execute(
            "INSERT INTO bindings(device_id, token_hash, status, created_at)"
            " VALUES(?,?,'active',?)",
            (did, dbmod.token_hash(token), dbmod.now_utc()),
        )
        conn.execute(
            "UPDATE devices SET state='bound', asset_ver=3, cfg_ver=2 WHERE device_id=?",
            (did,),
        )
        conn.commit()

    db.run_sync(_w)


def _seed_rich(db, did: str, *, tag: str = "x") -> None:
    """Everything a bound device accumulates: profile/memories/crisis/assets/
    upload_logs/usage_daily/web_sessions/pair_codes + files."""
    def _w(conn):
        dbmod.ensure_profile(conn, did)
        conn.execute(
            "UPDATE profiles SET owner_nickname=?, avatar_name=? WHERE device_id=?",
            (f"owner-{tag}", f"name-{tag}", did),
        )
        now = dbmod.now_utc()
        conn.execute(
            "INSERT INTO memories(device_id, owner, category, content, importance,"
            " confidence, count, first_seen, last_seen, status, updated_at)"
            " VALUES(?,?,?,?,3,0.9,1,?,?,'active',?)",
            (did, did, "M1", f"mem-{tag}", now, now, now),
        )
        conn.execute(
            "INSERT INTO crisis_events(device_id, channel, snippet, emotion, created_at)"
            " VALUES(?,?,?,?,?)",
            (did, "lexicon", f"snippet-{tag}", "sad", now),
        )
        conn.execute(
            "INSERT INTO assets(device_id, asset_ver, kind, asset_type, state,"
            " consent_at, created_at) VALUES(?,1,'custom','pet','ready',?,?)",
            (did, now, now),
        )
        conn.execute(
            "INSERT INTO upload_logs(device_id, kind, ok, created_at) VALUES(?,?,1,?)",
            (did, "generate", now),
        )
        conn.execute(
            "INSERT INTO usage_daily(device_id, day, seconds, updated_at)"
            " VALUES(?,?,?,?) ON CONFLICT(device_id, day) DO UPDATE SET seconds=seconds+?",
            (did, dbmod.today_shanghai(), 60, now, 60),
        )
        conn.execute(
            "INSERT INTO web_sessions(sid_hash, device_id, binding_id, expires_at, created_at)"
            " VALUES(?,?,?,?,?)",
            (dbmod.token_hash(f"sid-{tag}"), did, 1,
             "2099-01-01T00:00:00Z", now),
        )
        conn.execute(
            "INSERT OR IGNORE INTO pair_codes(code, device_id, expires_at, used, created_at)"
            " VALUES(?,?,?,0,?)",
            (f"9{abs(hash(tag)) % 100000:05d}", did, "2099-01-01T00:00:00Z", now),
        )
        conn.commit()

    db.run_sync(_w)
    sd = assetmod.safe_did(did)
    for sub in ("src", "frames", "packs"):
        p = assetmod.files_root() / sub / sd
        p.mkdir(parents=True, exist_ok=True)
        (p / f"f-{tag}.bin").write_bytes(b"data")


def _counts(db, did: str) -> dict:
    def _q(conn):
        out = {}
        for t in ("profiles", "memories", "crisis_events", "assets",
                  "upload_logs", "usage_daily", "web_sessions"):
            out[t] = conn.execute(
                f"SELECT COUNT(*) FROM {t} WHERE device_id=?", (did,)).fetchone()[0]
        out["bindings"] = [dict(r) for r in conn.execute(
            "SELECT status, cleared_at, revoked_at FROM bindings WHERE device_id=?",
            (did,)).fetchall()]
        out["device"] = dbmod.get_device(conn, did)
        out["unused_codes"] = conn.execute(
            "SELECT COUNT(*) FROM pair_codes WHERE device_id=? AND used=0", (did,)
        ).fetchone()[0]
        return out

    return db.run_sync(_q)


# ---------------------------------------------------------------- pairing tx
def test_pairing_device_clear_tx_wipes_everything_and_marks_cleared(tmp_path, monkeypatch):
    monkeypatch.setenv("GW_DATA_DIR", str(tmp_path / "data"))
    db = _db(tmp_path)
    try:
        did, other = "esp32-clr1", "esp32-keep"
        _bind(db, did)
        _bind(db, other)
        _seed_rich(db, did, tag="a")
        _seed_rich(db, other, tag="b")
        # one revoked historical binding on the cleared device too
        db.run_sync(lambda c: (c.execute(
            "UPDATE bindings SET status='revoked', revoked_at=? WHERE device_id=?",
            (dbmod.now_utc(), did)), c.commit()))
        before = _counts(db, did)
        assert before["device"]["cfg_ver"] == 2 and before["device"]["asset_ver"] == 3
        # legacy_hint before: revoked binding + memories -> True
        hint_before = db.run_sync(lambda c: pairing.legacy_hint(c, did))
        assert hint_before["hint"] is True

        res = db.run_sync(lambda c: pairing.device_clear(c, did))
        assert res["device_id"] == did and res["cfg_ver"] == 3
        cl = res["cleared"]
        assert cl["profiles"] == 1 and cl["memories"] == 1 and cl["crisis_events"] == 1
        assert cl["assets"] == 1 and cl["upload_logs"] == 1 and cl["usage_daily"] == 1
        assert cl["web_sessions"] == 1 and cl["bindings"] == 1 and cl["pair_codes"] >= 1

        after = _counts(db, did)
        for t in ("profiles", "memories", "crisis_events", "assets",
                  "upload_logs", "usage_daily", "web_sessions"):
            assert after[t] == 0, t
        assert all(b["status"] == "cleared" and b["cleared_at"] for b in after["bindings"])
        assert after["device"]["state"] == "unbound"
        assert after["device"]["asset_ver"] == 0
        assert after["device"]["cfg_ver"] == 3
        assert after["unused_codes"] == 0
        # cleared bindings no longer trigger the legacy hint
        assert db.run_sync(lambda c: pairing.legacy_hint(c, did))["hint"] is False
        # another device is untouched
        keep = _counts(db, other)
        for t in ("profiles", "memories", "crisis_events", "assets",
                  "upload_logs", "usage_daily", "web_sessions"):
            assert keep[t] == 1, t
        assert keep["device"]["state"] == "bound" and keep["device"]["asset_ver"] == 3
        assert all(b["status"] == "active" for b in keep["bindings"])
        # old token no longer authenticates
        assert db.run_sync(lambda c: pairing.verify_token(
            c, did, (did + "_" * 64)[:64])) is None
    finally:
        db.close()


def test_delete_device_files_only_removes_that_device(tmp_path, monkeypatch):
    monkeypatch.setenv("GW_DATA_DIR", str(tmp_path / "data"))
    did, other = "esp32-f1", "esp32-f2"
    sd, so = assetmod.safe_did(did), assetmod.safe_did(other)
    for d in (sd, so):
        for sub in ("src", "frames", "packs"):
            p = assetmod.files_root() / sub / d / "1"
            p.mkdir(parents=True, exist_ok=True)
            (p / "x.bin").write_bytes(b"1")
    res = assetmod.delete_device_files(did)
    assert sorted(res["removed"]) == ["frames", "packs", "src"]
    for sub in ("src", "frames", "packs"):
        assert not (assetmod.files_root() / sub / sd).exists()
        assert (assetmod.files_root() / sub / so / "1" / "x.bin").exists()
    # idempotent: nothing left -> empty list, no exception
    assert assetmod.delete_device_files(did)["removed"] == []


# ---------------------------------------------------------------- asset cancel
def test_asset_cancel_device_stops_running_job_and_drains_queue(tmp_path, monkeypatch):
    async def _go():
        monkeypatch.setenv("GW_DATA_DIR", str(tmp_path / "data"))
        db = _db(tmp_path)
        mgr = _mgr()
        svc = assetmod.AssetService(db=db, cfg=mgr)
        started = asyncio.Event()
        release = asyncio.Event()
        ready: list = []

        async def review_ok(http, snap, data, mime="image/jpeg"):
            return True, None

        async def slow_cartoon(http, snap, data, asset_type, tags=None):
            started.set()
            await release.wait()  # blocks until cancelled
            return _png_bytes()

        async def frame(http, snap, base_image, name, tags=None):
            return _jpeg_bytes()

        svc.review_fn = review_ok
        svc.cartoonize_fn = slow_cartoon
        svc.frame_fn = frame

        class _WS:
            async def notify_asset_ready(self, *a, **k):
                ready.append(a)
                return True

        svc.ws = _WS()
        await svc.start()
        did = "esp32-q1"
        try:
            res = await svc.handle_upload(did, snap=mgr.snap(), data=_jpeg_bytes(),
                                          asset_type="pet", consent=True,
                                          mime="image/jpeg")
            assert res["ok"] is True
            # queue a second job behind the running one
            svc.submit(did, {"device_id": did, "asset_ver": 2, "asset_type": "pet",
                             "src_path": res["asset"]["src_path"], "style_tags": []})
            await asyncio.wait_for(started.wait(), 2)
            assert svc.pending(did) == 1 and did in svc._queues and did in svc._workers
            dropped = await svc.cancel_device(did)
            assert dropped == 1
            assert did not in svc._queues and did not in svc._workers
            assert did not in svc._locks
            assert svc.pending(did) == 0
            # cancelled mid-flight: no asset_ready pushed, worker gone
            await asyncio.sleep(0.05)
            assert ready == []
            row = db.run_sync(lambda c: assetmod.get_asset_tx(c, did, 1))
            assert row["state"] != "ready"
        finally:
            await svc.stop()
            db.close()

    _run(_go())


# ---------------------------------------------------------------- WS device_clear
async def _ws_start(tmp_path, monkeypatch, *, slow_cartoon: bool = False):
    monkeypatch.setenv("GW_DATA_DIR", str(tmp_path / "data"))
    db = _db(tmp_path)
    mgr = _mgr()
    registry = wsmod.DeviceRegistry(cfg=mgr, db=db)
    svc = assetmod.AssetService(db=db, cfg=mgr, registry=registry)
    ready: list = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def review_ok(http, snap, data, mime="image/jpeg"):
        return True, None

    async def cartoon(http, snap, data, asset_type, tags=None):
        if slow_cartoon:
            started.set()
            await release.wait()
        return _png_bytes()

    async def frame(http, snap, base_image, name, tags=None):
        return _jpeg_bytes()

    svc.review_fn = review_ok
    svc.cartoonize_fn = cartoon
    svc.frame_fn = frame
    ws = wsmod.WsServer("127.0.0.1", 0, registry=registry, db=db, cfg=mgr, assets=svc)
    svc.ws = ws

    async def _notify_asset_ready(did, ver, size, sha):
        ready.append((did, ver))
        return True

    ws.notify_asset_ready = _notify_asset_ready
    await ws.start()
    await svc.start()
    port = ws._server.sockets[0].getsockname()[1]
    return db, mgr, registry, ws, svc, port, ready, started, release


async def _ws_close(db, ws, svc):
    await svc.stop()
    await ws.stop()
    db.close()


async def _recv(ws, timeout=2):
    return json.loads(await asyncio.wait_for(ws.recv(), timeout))


def test_ws_device_clear_unbound_and_v1_return_not_bound(tmp_path, monkeypatch):
    async def _go():
        import websockets

        db, mgr, registry, ws, svc, port, ready, _, _ = await _ws_start(tmp_path, monkeypatch)
        try:
            # v2 unbound: device_clear -> not_bound, connection stays open
            async with websockets.connect(f"ws://127.0.0.1:{port}") as c:
                await c.send(json.dumps({"type": "hello", "device": "esp32-u1",
                                         "proto": 2, "cfg_ver": 0}))
                await _recv(c)  # hello_ok
                await _recv(c)  # pair_code
                await c.send(json.dumps({"type": "device_clear"}))
                e = await _recv(c)
                assert e["type"] == "error" and e["code"] == "not_bound"
                await c.send(json.dumps({"type": "ping"}))
                assert (await _recv(c))["type"] == "pong"
            # v1 legacy (no binding concept): also refused, connection stays open
            async with websockets.connect(f"ws://127.0.0.1:{port}") as c:
                await c.send(json.dumps({"type": "hello", "device": "esp32-v1old",
                                         "proto": 1}))
                assert (await _recv(c))["type"] == "hello_ok"
                await c.send(json.dumps({"type": "device_clear"}))
                e = await _recv(c)
                assert e["type"] == "error" and e["code"] == "not_bound"
                await c.send(json.dumps({"type": "ping"}))
                assert (await _recv(c))["type"] == "pong"
        finally:
            await _ws_close(db, ws, svc)

    _run(_go())


def test_ws_device_clear_bound_full_flow(tmp_path, monkeypatch):
    async def _go():
        import websockets

        db, mgr, registry, ws, svc, port, ready, _, _ = await _ws_start(tmp_path, monkeypatch)
        did = "esp32-clr2"
        try:
            _bind(db, did, TOKEN)
            _seed_rich(db, did, tag="c")
            async with websockets.connect(f"ws://127.0.0.1:{port}") as c:
                await c.send(json.dumps({"type": "hello", "device": did, "proto": 2,
                                         "cfg_ver": 0, "token": TOKEN}))
                h = await _recv(c)
                assert h["type"] == "hello_ok" and "cfg" in h
                # in-memory runtime state set by dialog before clearing
                registry.runtime_of(did)["emotion_streak"] = 2
                assert registry.online(did) is True
                await c.send(json.dumps({"type": "device_clear"}))
                ok = await _recv(c)
                assert ok == {"type": "clear_ok"}
                # gateway closes the connection right after clear_ok
                with pytest.raises(websockets.exceptions.ConnectionClosed):
                    await asyncio.wait_for(c.recv(), 2)
            # give the handler a tick to finish its finally block
            await asyncio.sleep(0.05)
            assert registry.online(did) is False
            assert did not in registry.runtime
            st = _counts(db, did)
            for t in ("profiles", "memories", "crisis_events", "assets",
                      "upload_logs", "usage_daily", "web_sessions"):
                assert st[t] == 0, t
            assert all(b["status"] == "cleared" and b["cleared_at"] for b in st["bindings"])
            assert st["device"]["state"] == "unbound"
            assert st["device"]["asset_ver"] == 0
            assert st["device"]["cfg_ver"] == 3  # was 2 before clear
            sd = assetmod.safe_did(did)
            for sub in ("src", "frames", "packs"):
                assert not (assetmod.files_root() / sub / sd).exists()
            assert db.run_sync(lambda cn: pairing.legacy_hint(cn, did))["hint"] is False
            # reconnect with the old token -> unbound branch (minimal cfg + pair_code)
            async with websockets.connect(f"ws://127.0.0.1:{port}") as c2:
                await c2.send(json.dumps({"type": "hello", "device": did, "proto": 2,
                                          "cfg_ver": 0, "token": TOKEN}))
                h2 = await _recv(c2)
                assert h2["type"] == "hello_ok"
                assert set(h2["cfg"]) == {"cfg_ver", "greet"}
                pc = await _recv(c2)
                assert pc["type"] == "pair_code" and pc["k"].isdigit()
            # P5 fix: the unbound hello branch must NOT re-create a profiles row
            assert _counts(db, did)["profiles"] == 0
        finally:
            await _ws_close(db, ws, svc)

    _run(_go())


def test_ws_device_clear_cancels_pending_generation(tmp_path, monkeypatch):
    async def _go():
        import websockets

        db, mgr, registry, ws, svc, port, ready, started, release = await _ws_start(
            tmp_path, monkeypatch, slow_cartoon=True)
        did = "esp32-clr3"
        try:
            _bind(db, did, TOKEN)
            res = await svc.handle_upload(did, snap=mgr.snap(), data=_jpeg_bytes(),
                                          asset_type="pet", consent=True,
                                          mime="image/jpeg")
            assert res["ok"] is True
            await asyncio.wait_for(started.wait(), 2)
            async with websockets.connect(f"ws://127.0.0.1:{port}") as c:
                await c.send(json.dumps({"type": "hello", "device": did, "proto": 2,
                                         "cfg_ver": 0, "token": TOKEN}))
                await _recv(c)  # hello_ok
                await c.send(json.dumps({"type": "device_clear"}))
                ok = await _recv(c)
                assert ok == {"type": "clear_ok"}
                with pytest.raises(websockets.exceptions.ConnectionClosed):
                    await asyncio.wait_for(c.recv(), 2)
            await asyncio.sleep(0.05)
            assert did not in svc._queues and did not in svc._workers
            assert svc.pending(did) == 0
            release.set()  # if the worker were still alive it would finish + push
            await asyncio.sleep(0.05)
            assert ready == []  # no asset_ready for a cleared device
            st = _counts(db, did)
            assert st["assets"] == 0 and st["upload_logs"] == 0
        finally:
            await _ws_close(db, ws, svc)

    _run(_go())


# ---------------------------------------------------------------- turns rotation
def _turn_line(ts: datetime, device: str = "esp32-r") -> str:
    return json.dumps({"ts": ts.strftime("%Y-%m-%dT%H:%M:%S+0000"), "device": device,
                       "turn": 1, "heard": "hi", "reply": "hello"}, ensure_ascii=False)


def test_rotate_turns_keeps_last_7_days_and_removes_old_files(tmp_path):
    now = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
    p = tmp_path / "turns.jsonl"
    lines = [
        _turn_line(now - timedelta(days=8)),                # too old
        _turn_line(now - timedelta(days=7, hours=1)),       # too old
        "not json at all",                                  # unparseable -> dropped
        _turn_line(now - timedelta(days=6, hours=23)),      # kept
        _turn_line(now - timedelta(minutes=5)),             # kept
    ]
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    old_sib = tmp_path / "turns-20261201.jsonl"
    old_sib.write_text("x\n", encoding="utf-8")
    import os
    os.utime(old_sib, (now.timestamp() - 8 * 86400, now.timestamp() - 8 * 86400))
    new_sib = tmp_path / "turns-20261226.jsonl"
    new_sib.write_text("y\n", encoding="utf-8")
    os.utime(new_sib, (now.timestamp() - 2 * 86400, now.timestamp() - 2 * 86400))

    res = metricsmod.rotate_turns(now=now, keep_days=7, path=p)
    assert res == {"kept": 2, "dropped": 3, "files_removed": 1}
    kept = [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()]
    assert len(kept) == 2 and all(k["device"] == "esp32-r" for k in kept)
    assert not old_sib.exists() and new_sib.exists()
    # no rewrite when everything is fresh (file unchanged, still valid jsonl)
    res2 = metricsmod.rotate_turns(now=now, keep_days=7, path=p)
    assert res2["kept"] == 2 and res2["dropped"] == 0


def test_rotate_turns_missing_file_and_all_old(tmp_path):
    p = tmp_path / "missing.jsonl"
    assert metricsmod.rotate_turns(now=datetime.now(timezone.utc), path=p) == {
        "kept": 0, "dropped": 0, "files_removed": 0}
    assert not p.exists()
    now = datetime(2026, 12, 27, tzinfo=timezone.utc)
    p.write_text(_turn_line(now - timedelta(days=30)) + "\n", encoding="utf-8")
    res = metricsmod.rotate_turns(now=now, keep_days=7, path=p)
    assert res["kept"] == 0 and res["dropped"] == 1
    assert p.read_text(encoding="utf-8") == ""


# ---------------------------------------------------------------- log redaction
class _FakeConn:
    def __init__(self):
        self.sent: list = []

    async def send(self, data):
        if not isinstance(data, bytes):
            self.sent.append(json.loads(data))


def test_dialog_turn_log_truncates_heard_reply_and_crisis_hides_heard(tmp_path, monkeypatch, caplog):
    async def _go():
        from gateway.app import memory as memmod
        from gateway.app.tests.test_p3_memory_dialog import _Fakes, _pcm
        from datetime import datetime as dt

        long_heard = "我" * 200
        long_reply = "好" * 200
        fakes = _Fakes(monkeypatch, heard=long_heard, reply=long_reply, emotion="happy")
        monkeypatch.setattr(memmod, "schedule_extract", lambda **kw: None)
        db = _db(tmp_path)
        mgr = _mgr()
        registry = wsmod.DeviceRegistry(cfg=mgr, db=db)
        conn = _FakeConn()
        fixed = dt(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
        sess = dialog.Session(conn, "esp32-log", registry=registry, history_turns=3,
                              now_fn=lambda: fixed)
        turn_log = tmp_path / "turns.jsonl"
        monkeypatch.setattr(metricsmod, "LOG_DIR", tmp_path)
        monkeypatch.setattr(metricsmod, "TURN_LOG", turn_log)
        try:
            caplog.clear()
            await sess.handle_stop(_pcm(), 0.0, 16000)
            rec = json.loads(turn_log.read_text(encoding="utf-8").splitlines()[-1])
            assert len(rec["heard"]) == 80 and len(rec["reply"]) == 80
            assert "audio" not in rec and "pcm" not in rec
            # INFO log line is truncated too: the 200-char tail never appears
            joined = "\n".join(r.getMessage() for r in caplog.records)
            assert ("我" * 100) not in joined and ("好" * 100) not in joined
            assert fakes.calls  # a real LLM turn happened
        finally:
            db.close()

    _run(_go())


def test_dialog_crisis_turn_never_logs_heard_text(tmp_path, monkeypatch, caplog):
    async def _go():
        from gateway.app import memory as memmod
        from gateway.app.tests.test_p3_memory_dialog import _Fakes, _pcm
        from datetime import datetime as dt

        secret = "我真的不想活了这是隐私原话"
        fakes = _Fakes(monkeypatch, heard=secret, reply="自由生成", emotion="sad")
        monkeypatch.setattr(memmod, "schedule_extract", lambda **kw: None)
        db = _db(tmp_path)
        mgr = _mgr()
        registry = wsmod.DeviceRegistry(cfg=mgr, db=db)
        conn = _FakeConn()
        fixed = dt(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
        sess = dialog.Session(conn, "esp32-log2", registry=registry, history_turns=3,
                              now_fn=lambda: fixed)
        turn_log = tmp_path / "turns.jsonl"
        monkeypatch.setattr(metricsmod, "LOG_DIR", tmp_path)
        monkeypatch.setattr(metricsmod, "TURN_LOG", turn_log)
        try:
            caplog.clear()
            await sess.handle_stop(_pcm(), 0.0, 16000)
            rec = json.loads(turn_log.read_text(encoding="utf-8").splitlines()[-1])
            assert rec["crisis"] is True
            assert "heard" not in rec
            assert rec["reply"] == "[crisis-script]"
            assert secret not in turn_log.read_text(encoding="utf-8")
            assert secret not in "\n".join(r.getMessage() for r in caplog.records)
            assert fakes.calls
        finally:
            db.close()

    _run(_go())


# ---------------------------------------------------------------- GW_HOST
def test_server_default_gw_host_is_loopback(monkeypatch):
    from gateway.app import server as servermod
    monkeypatch.delenv("GW_HOST", raising=False)
    try:
        reloaded = importlib.reload(servermod)
        assert reloaded.GW_HOST == "127.0.0.1"
        monkeypatch.setenv("GW_HOST", "0.0.0.0")
        reloaded = importlib.reload(servermod)
        assert reloaded.GW_HOST == "0.0.0.0"
    finally:
        monkeypatch.delenv("GW_HOST", raising=False)
        importlib.reload(servermod)


# ---------------------------------------------------------------- P5.1 mock review
def _mock_snap():
    snap = _mgr().snap()
    assert snap.generation.get("review_provider") == "mock"
    return snap


def test_mock_review_provider_passes_normal_and_blocks_marker(monkeypatch):
    async def _go():
        snap = _mock_snap()
        jpg = _jpeg_bytes()
        assert await assetmod.review_image(None, snap, jpg) == (True, None)
        bad = jpg + b"RBBLOCK"
        ok, reason = await assetmod.review_image(None, snap, bad)
        assert ok is False and reason == "mock_block"
        # marker placement inside the bytes also blocks (substring rule)
        assert (await assetmod.review_image(None, snap, b"xxRBBLOCKyy"))[0] is False
        # custom marker via config
        from gateway.app.config import ConfigSnapshot  # noqa: F401
        fake = type("S", (), {"generation": {"review_provider": "mock",
                                             "review_mock_block_marker": "NOPE"}})()
        assert await assetmod.review_image(None, fake, b"xxRBBLOCKyy") == (True, None)
        assert (await assetmod.review_image(None, fake, b"xxNOPEyy"))[0] is False

    _run(_go())


def test_volc_provider_still_fails_closed_without_credentials(monkeypatch):
    async def _go():
        monkeypatch.delenv("VOLC_CONTENT_SAFETY_URL", raising=False)
        monkeypatch.delenv("VOLC_ACCESS_KEY", raising=False)
        monkeypatch.delenv("VOLC_SECRET_KEY", raising=False)
        fake = type("S", (), {"generation": {"review_provider": "volc_content_safety"}})()
        with pytest.raises(RuntimeError, match="review_unconfigured"):
            await assetmod.review_image(None, fake, _jpeg_bytes())
        # swarm: unknown provider keeps the old no-op behaviour (not used by config)
        fake2 = type("S", (), {"generation": {"review_provider": "none"}})()
        assert await assetmod.review_image(None, fake2, _jpeg_bytes()) == (True, None)

    _run(_go())


def test_config_validates_review_provider_and_marker():
    mgr = _mgr()
    raw = json.loads((APP_DIR / "system_config.json").read_text(encoding="utf-8"))
    for bad in ("volc", "", 123):
        raw["generation"]["review_provider"] = bad
        with pytest.raises(cfgmod.ConfigError, match="review_provider"):
            cfgmod.validate(raw)
    raw["generation"]["review_provider"] = "mock"
    raw["generation"]["review_mock_block_marker"] = "x" * 33
    with pytest.raises(cfgmod.ConfigError, match="review_mock_block_marker"):
        cfgmod.validate(raw)
    raw["generation"]["review_mock_block_marker"] = ""
    with pytest.raises(cfgmod.ConfigError, match="review_mock_block_marker"):
        cfgmod.validate(raw)
    del raw["generation"]["review_provider"]
    del raw["generation"]["review_mock_block_marker"]
    snap = cfgmod.validate(raw)
    assert snap.generation.get("review_provider") is None  # legacy configs still load


def test_upload_flow_with_mock_review_blocks_marker_and_keeps_state_clean(tmp_path, monkeypatch):
    async def _go():
        monkeypatch.setenv("GW_DATA_DIR", str(tmp_path / "data"))
        db = _db(tmp_path)
        mgr = _mgr()
        svc = assetmod.AssetService(db=db, cfg=mgr)
        # keep only the review adapter real; stub the generation calls
        async def cartoon(http, snap, data, asset_type, tags=None):
            return _png_bytes()

        async def frame(http, snap, base_image, name, tags=None):
            return _jpeg_bytes()

        svc.cartoonize_fn = cartoon
        svc.frame_fn = frame
        try:
            did = "esp32-mockrev"
            jpg = _jpeg_bytes()
            # blocked upload: 422 review_rejected, no rows, no files, no quota
            res = await svc.handle_upload(did, snap=mgr.snap(), data=jpg + b"RBBLOCK",
                                          asset_type="pet", consent=True, mime="image/jpeg")
            assert res["ok"] is False
            assert res["code"] == "review_rejected" and res["status"] == 422
            assert "审核" in res["text"]
            st = _counts(db, did)
            assert st["assets"] == 0 and st["upload_logs"] == 0
            assert not (assetmod.files_root() / "src" / assetmod.safe_did(did)).exists()
            assert svc.pending(did) == 0
            # normal upload passes mock review and completes the full pipeline
            res2 = await svc.handle_upload(did, snap=mgr.snap(), data=jpg,
                                           asset_type="pet", consent=True, mime="image/jpeg")
            assert res2["ok"] is True and res2["asset_ver"] == 1
            await svc._queues[did].join()
            row = db.run_sync(lambda c: assetmod.get_asset_tx(c, did, 1))
            assert row["state"] == "ready" and row["pack_sha"]
            assert (assetmod.files_root() / "packs" / assetmod.safe_did(did) / "1.pack").exists()
        finally:
            await svc.stop()
            db.close()

    _run(_go())


def test_health_reports_review_provider(tmp_path, monkeypatch):
    async def _go():
        import aiohttp
        import aiohttp.web as web
        from gateway.app import http_api as http_api_mod

        monkeypatch.setenv("GW_DATA_DIR", str(tmp_path / "data"))
        db = _db(tmp_path)
        mgr = _mgr()
        registry = wsmod.DeviceRegistry(cfg=mgr, db=db)
        ws = wsmod.WsServer("127.0.0.1", 0, registry=registry, db=db, cfg=mgr, assets=None)
        ws.assets = None
        try:
            ctx = {"db": db, "cfg": mgr, "registry": registry, "started_at": 0.0}
            app = http_api_mod.build_api_app(ctx)
            runner = web.AppRunner(app)
            await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            port = site._server.sockets[0].getsockname()[1]
            async with aiohttp.ClientSession() as s:
                async with s.get(f"http://127.0.0.1:{port}/health") as r:
                    j = await r.json()
                assert r.status == 200 and j["review_provider"] == "mock", j
            await runner.cleanup()
        finally:
            db.close()

    _run(_go())


# ---------------------------------------------------------------- P5.1 mock review
def _mock_snap():
    snap = _mgr().snap()
    assert snap.generation.get("review_provider") == "mock"
    return snap


def test_mock_review_provider_passes_normal_and_blocks_marker(monkeypatch):
    async def _go():
        snap = _mock_snap()
        jpg = _jpeg_bytes()
        assert await assetmod.review_image(None, snap, jpg) == (True, None)
        bad = jpg + b"RBBLOCK"
        ok, reason = await assetmod.review_image(None, snap, bad)
        assert ok is False and reason == "mock_block"
        # marker placement inside the bytes also blocks (substring rule)
        assert (await assetmod.review_image(None, snap, b"xxRBBLOCKyy"))[0] is False
        # custom marker via config
        from gateway.app.config import ConfigSnapshot  # noqa: F401
        fake = type("S", (), {"generation": {"review_provider": "mock",
                                             "review_mock_block_marker": "NOPE"}})()
        assert await assetmod.review_image(None, fake, b"xxRBBLOCKyy") == (True, None)
        assert (await assetmod.review_image(None, fake, b"xxNOPEyy"))[0] is False

    _run(_go())


def test_volc_provider_still_fails_closed_without_credentials(monkeypatch):
    async def _go():
        monkeypatch.delenv("VOLC_CONTENT_SAFETY_URL", raising=False)
        monkeypatch.delenv("VOLC_ACCESS_KEY", raising=False)
        monkeypatch.delenv("VOLC_SECRET_KEY", raising=False)
        fake = type("S", (), {"generation": {"review_provider": "volc_content_safety"}})()
        with pytest.raises(RuntimeError, match="review_unconfigured"):
            await assetmod.review_image(None, fake, _jpeg_bytes())
        # swarm: unknown provider keeps the old no-op behaviour (not used by config)
        fake2 = type("S", (), {"generation": {"review_provider": "none"}})()
        assert await assetmod.review_image(None, fake2, _jpeg_bytes()) == (True, None)

    _run(_go())


def test_config_validates_review_provider_and_marker():
    mgr = _mgr()
    raw = json.loads((APP_DIR / "system_config.json").read_text(encoding="utf-8"))
    for bad in ("volc", "", 123):
        raw["generation"]["review_provider"] = bad
        with pytest.raises(cfgmod.ConfigError, match="review_provider"):
            cfgmod.validate(raw)
    raw["generation"]["review_provider"] = "mock"
    raw["generation"]["review_mock_block_marker"] = "x" * 33
    with pytest.raises(cfgmod.ConfigError, match="review_mock_block_marker"):
        cfgmod.validate(raw)
    raw["generation"]["review_mock_block_marker"] = ""
    with pytest.raises(cfgmod.ConfigError, match="review_mock_block_marker"):
        cfgmod.validate(raw)
    del raw["generation"]["review_provider"]
    del raw["generation"]["review_mock_block_marker"]
    snap = cfgmod.validate(raw)
    assert snap.generation.get("review_provider") is None  # legacy configs still load


def test_upload_flow_with_mock_review_blocks_marker_and_keeps_state_clean(tmp_path, monkeypatch):
    async def _go():
        monkeypatch.setenv("GW_DATA_DIR", str(tmp_path / "data"))
        db = _db(tmp_path)
        mgr = _mgr()
        svc = assetmod.AssetService(db=db, cfg=mgr)
        # keep only the review adapter real; stub the generation calls
        async def cartoon(http, snap, data, asset_type, tags=None):
            return _png_bytes()

        async def frame(http, snap, base_image, name, tags=None):
            return _jpeg_bytes()

        svc.cartoonize_fn = cartoon
        svc.frame_fn = frame
        try:
            did = "esp32-mockrev"
            jpg = _jpeg_bytes()
            # blocked upload: 422 review_rejected, no rows, no files, no quota
            res = await svc.handle_upload(did, snap=mgr.snap(), data=jpg + b"RBBLOCK",
                                          asset_type="pet", consent=True, mime="image/jpeg")
            assert res["ok"] is False
            assert res["code"] == "review_rejected" and res["status"] == 422
            assert "审核" in res["text"]
            st = _counts(db, did)
            assert st["assets"] == 0 and st["upload_logs"] == 0
            assert not (assetmod.files_root() / "src" / assetmod.safe_did(did)).exists()
            assert svc.pending(did) == 0
            # normal upload passes mock review and completes the full pipeline
            res2 = await svc.handle_upload(did, snap=mgr.snap(), data=jpg,
                                           asset_type="pet", consent=True, mime="image/jpeg")
            assert res2["ok"] is True and res2["asset_ver"] == 1
            await svc._queues[did].join()
            row = db.run_sync(lambda c: assetmod.get_asset_tx(c, did, 1))
            assert row["state"] == "ready" and row["pack_sha"]
            assert (assetmod.files_root() / "packs" / assetmod.safe_did(did) / "1.pack").exists()
        finally:
            await svc.stop()
            db.close()

    _run(_go())


def test_health_reports_review_provider(tmp_path, monkeypatch):
    async def _go():
        import aiohttp
        import aiohttp.web as web
        from gateway.app import http_api as http_api_mod

        monkeypatch.setenv("GW_DATA_DIR", str(tmp_path / "data"))
        db = _db(tmp_path)
        mgr = _mgr()
        registry = wsmod.DeviceRegistry(cfg=mgr, db=db)
        ws = wsmod.WsServer("127.0.0.1", 0, registry=registry, db=db, cfg=mgr, assets=None)
        ws.assets = None
        try:
            ctx = {"db": db, "cfg": mgr, "registry": registry, "started_at": 0.0}
            app = http_api_mod.build_api_app(ctx)
            runner = web.AppRunner(app)
            await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            port = site._server.sockets[0].getsockname()[1]
            async with aiohttp.ClientSession() as s:
                async with s.get(f"http://127.0.0.1:{port}/health") as r:
                    j = await r.json()
                assert r.status == 200 and j["review_provider"] == "mock", j
            await runner.cleanup()
        finally:
            db.close()

    _run(_go())
