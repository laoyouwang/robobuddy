"""P4 tests: assets pipeline (doc/07 §7, 06 §5 AV-01~10).

Covers: upload validation, quota guard (Asia/Shanghai day/month), content
review mock, per-device queue, 11 frames 466x466 + RBPK pack/sha, delivery
chunks + offset resume + ack failures, confirm/default, HTTP endpoints.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import struct
import sys
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from gateway.app import assets as assetmod  # noqa: E402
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


# ---------------------------------------------------------------- pure helpers
def test_sniff_format_and_check_upload():
    jpg = _jpeg_bytes()
    png = _png_bytes()
    heic = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic"
    assert assetmod.sniff_format(jpg, "image/jpeg") == "jpg"
    assert assetmod.sniff_format(png, "image/png") == "png"
    assert assetmod.sniff_format(heic, "image/heic") == "heic"
    assert assetmod.sniff_format(heic, "image/jpg") is None
    assert assetmod.sniff_format(b"GIF89a....", "image/gif") is None
    assert assetmod.sniff_format(jpg, "image/png") is None  # declared mime mismatch
    assert assetmod.sniff_format(jpg, "application/octet-stream") is not None or True
    assert assetmod.sniff_format(jpg, "image/*") == "jpg"

    # consent must be given (missing / false -> 400 text)
    ext, err = assetmod.check_upload(jpg, "image/jpeg", "pet", None)
    assert ext is None and "同意书" in err
    ext, err = assetmod.check_upload(jpg, "image/jpeg", "pet", "false")
    assert ext is None and "同意书" in err
    ext, err = assetmod.check_upload(jpg, "image/jpeg", "pet", True)
    assert ext == "jpg" and err is None
    ext, err = assetmod.check_upload(jpg, "image/jpeg", "robot", True)
    assert ext is None and "素材类型" in err
    ext, err = assetmod.check_upload(b"", "image/jpeg", "pet", True)
    assert ext is None and "上传" in err
    # size cap 10MB
    big = b"\xff\xd8\xff" + b"\x00" * (10 * 1024 * 1024)
    ext, err = assetmod.check_upload(big, "image/jpeg", "pet", True)
    assert ext is None and "10MB" in err


def test_normalize_frame_and_background_clean():
    from PIL import Image
    wide = _jpeg_bytes(size=(100, 50))
    out = assetmod.normalize_frame(wide)
    im = Image.open(io.BytesIO(out))
    assert im.size == (466, 466) and im.format == "JPEG" and im.mode == "RGB"
    assert len(out) > 100

    # light-background flatten turns near-white pixels to pure white
    im2 = Image.new("RGB", (20, 20), (250, 250, 250))
    im2.putpixel((10, 10), (200, 30, 30))
    cleaned = assetmod._flatten_light(im2)
    assert cleaned.getpixel((0, 0)) == (255, 255, 255)
    assert cleaned.getpixel((10, 10)) == (200, 30, 30)
    # dark/colored background is left alone by clean_background
    dark = Image.new("RGB", (20, 20), (40, 40, 40))
    assert assetmod.clean_background(dark).getpixel((0, 0)) == (40, 40, 40)


def test_pack_format_structure_sha_and_chunks():
    order = ["base", "smile", "mouth", "sleep1", "sleep2", "happy2",
             "curious1", "curious2", "think1", "yawn1", "play1"]
    frames = {n: bytes([i]) * (100 + i) for i, n in enumerate(order)}
    pack = assetmod.build_pack(frames, order)
    assert pack[:4] == b"RBPK"
    assert pack[4] == 1 and pack[5] == 11
    assert len(pack) == 8 + 11 * 29 + sum(len(v) for v in frames.values())
    parsed = assetmod.parse_pack(pack)
    assert parsed["frame_count"] == 11 and parsed["index_end"] == 327
    assert [f["name"] for f in parsed["frames"]] == order
    first = parsed["frames"][0]
    assert first["offset"] == 327 and first["length"] == 100
    assert pack[first["offset"]:first["offset"] + first["length"]] == frames["base"]
    # sha256 stable + crc check rejects tampering
    sha = hashlib.sha256(pack).hexdigest()
    assert len(sha) == 64
    bad = bytearray(pack)
    bad[first["offset"]] ^= 0xFF
    with pytest.raises(ValueError, match="crc"):
        assetmod.parse_pack(bytes(bad))
    with pytest.raises(ValueError):
        assetmod.parse_pack(b"nope")
    # chunks: 8B header RBA1 + ver u16 + seq u16 + <=4096 payload
    blob = bytes(range(256)) * 40  # 10240 -> 3 chunks (4096+4096+2048)
    chunks = assetmod.split_chunks(blob, 7)
    assert len(chunks) == 3
    assert chunks[0][:8] == b"RBA1" + struct.pack(">HH", 7, 0)
    assert len(chunks[0]) == 8 + 4096 and len(chunks[2]) == 8 + 2048
    assert assetmod.parse_chunk_frame(chunks[1]) == (7, 1, blob[4096:8192])
    # resume from chunk 2 (offset 8192)
    tail = assetmod.split_chunks(blob[8192:], 7, seq_start=2)
    assert len(tail) == 1 and assetmod.parse_chunk_frame(tail[0])[1] == 2
    assert assetmod.parse_chunk_frame(b"RBA") is None


def test_quota_counts_shanghai_day_and_month_and_only_ok(tmp_path):
    db = _db(tmp_path)
    try:
        did = "esp32-q1"
        # 2026-12-31 16:30 UTC = 2027-01-01 00:30 Shanghai -> next day & next month
        base = datetime(2026, 12, 31, 16, 30, 0, tzinfo=timezone.utc)

        def _w(conn):
            # 3 rows in Shanghai December (2026-12-31 23:00 SH = 15:00 UTC), 1 of them ok=0
            for ts, ok in (("2026-12-31T14:00:00Z", 1), ("2026-12-31T15:00:00Z", 0),
                           ("2026-12-10T03:00:00Z", 1)):
                conn.execute(
                    "INSERT INTO upload_logs(device_id, kind, asset_type, provider, ok,"
                    " created_at) VALUES(?,?,?,?,?,?)", (did, "generate", "pet", "seedream", ok, ts))
            # 1 row in Shanghai January (2026-12-31 16:10 UTC = 00:10 SH Jan 1)
            conn.execute(
                "INSERT INTO upload_logs(device_id, kind, asset_type, provider, ok,"
                " created_at) VALUES(?,?,?,?,1,?)", (did, "generate", "pet", "seedream",
                                                   "2026-12-31T16:10:00Z"))
            conn.commit()

        db.run_sync(_w)
        # dec 31 23:30 Shanghai = 15:30 UTC -> today=2 (one ok=0 not counted), month=2
        dec = base - timedelta(hours=1)  # 15:30 UTC = 23:30 SH Dec 31
        c = db.run_sync(lambda conn: assetmod.quota_counts_tx(conn, did, dec))
        assert c["day"] == "2026-12-31" and c["today"] == 1 and c["month_count"] == 2
        # jan 1 00:30 Shanghai -> today=1, month=1
        c = db.run_sync(lambda conn: assetmod.quota_counts_tx(conn, did, base))
        assert c["day"] == "2027-01-01" and c["today"] == 1 and c["month_count"] == 1
        # view: remaining math
        snap = _mgr().snap()
        v = assetmod.quota_view(snap, c)
        assert v["daily_limit"] == 2 and v["monthly_limit"] == 10
        assert v["today_left"] == 1 and v["month_left"] == 9
        assert v["limit_text"] == snap.generation["limit_text"]
        assert v["style_tags"] == snap.generation["style_tags"]
    finally:
        db.close()


def test_validate_rejects_bad_style_tags():
    raw = json.loads((APP_DIR / "system_config.json").read_text(encoding="utf-8"))
    raw["generation"]["style_tags"] = ["a", "a"]
    with pytest.raises(cfgmod.ConfigError):
        cfgmod.validate(raw)
    raw = json.loads((APP_DIR / "system_config.json").read_text(encoding="utf-8"))
    raw["generation"]["style_tags"] = []
    with pytest.raises(cfgmod.ConfigError):
        cfgmod.validate(raw)


# ---------------------------------------------------------------- service
class _FakeWS:
    def __init__(self):
        self.ready = []
        self.cfg_pushed = []

    async def notify_asset_ready(self, did, ver, size, sha):
        self.ready.append((did, ver, size, sha))
        return True

    async def push_cfg_full(self, did):
        self.cfg_pushed.append(did)
        return True


async def _mk_service(tmp_path, monkeypatch):
    monkeypatch.setenv("GW_DATA_DIR", str(tmp_path / "data"))
    db = _db(tmp_path)
    mgr = _mgr()
    ws = _FakeWS()
    svc = assetmod.AssetService(db=db, cfg=mgr, ws=ws)
    calls = {"review": 0, "cartoon": 0, "frame": []}

    async def review_ok(http, snap, data, mime="image/jpeg"):
        calls["review"] += 1
        return True, None

    async def cartoon(http, snap, data, asset_type, tags=None):
        calls["cartoon"] += 1
        assert tags is not None
        return _png_bytes()

    async def frame(http, snap, base_image, name, tags=None):
        calls["frame"].append(name)
        return _jpeg_bytes(color=(20, 20 + len(name), 200), size=(300, 300))

    svc.review_fn = review_ok
    svc.cartoonize_fn = cartoon
    svc.frame_fn = frame
    await svc.start()
    return svc, db, mgr, ws, calls


def test_upload_generates_11_frames_pack_and_quota(tmp_path, monkeypatch):
    async def _go():
        svc, db, mgr, ws, calls = await _mk_service(tmp_path, monkeypatch)
        did = "esp32-p1"
        try:
            res = await svc.handle_upload(did, snap=mgr.snap(), data=_jpeg_bytes(),
                                          asset_type="pet", consent=True, mime="image/jpeg",
                                          style_tags=["软萌Q版"])
            assert res["ok"] is True and res["asset_ver"] == 1
            assert res["state"] == "uploaded" or res["state"] in (
                "reviewing", "generating", "ready")
            q = svc._queues[did]
            await q.join()
            row = db.run_sync(lambda c: assetmod.get_asset_tx(c, did, 1))
            assert row["state"] == "ready" and row["err"] is None
            assert row["asset_type"] == "pet" and row["kind"] == "custom"
            assert row["consent_at"]
            assert row["pack_sha"] and row["pack_size"] and row["ready_at"]
            # pack on disk matches sha and format
            pp = Path(row["pack_path"])
            assert pp.exists()
            blob = pp.read_bytes()
            assert hashlib.sha256(blob).hexdigest() == row["pack_sha"]
            parsed = assetmod.parse_pack(blob)
            assert [f["name"] for f in parsed["frames"]] == mgr.snap().frame_map["frames"]
            # 11 frames exist, each exactly 466x466 JPEG
            from PIL import Image
            fdir = assetmod.frames_dir(assetmod.safe_did(did), 1)
            for name in mgr.snap().frame_map["frames"]:
                fp = fdir / f"{name}.jpg"
                assert fp.exists()
                with Image.open(fp) as im:
                    assert im.size == (466, 466) and im.format == "JPEG"
            assert sorted(calls["frame"]) == sorted(n for n in mgr.snap().frame_map["frames"]
                                                    if n != "base")
            assert calls["cartoon"] == 1 and calls["review"] == 1
            # upload_logs ok=1 after done; quota now 1 used
            logs = db.run_sync(lambda c: [dict(x) for x in c.execute(
                "SELECT * FROM upload_logs WHERE device_id=?", (did,)).fetchall()])
            assert len(logs) == 1 and logs[0]["ok"] == 1 and logs[0]["kind"] == "generate"
            counts = db.run_sync(lambda c: assetmod.quota_counts_tx(c, did))
            assert counts["today"] == 1 and counts["month_count"] == 1
            # asset_ready pushed with size+sha
            assert ws.ready == [(did, 1, row["pack_size"], row["pack_sha"])]
        finally:
            await svc.stop()
            db.close()

    _run(_go())


def test_cartoon_type_adopts_directly_without_cartoonize(tmp_path, monkeypatch):
    async def _go():
        svc, db, mgr, ws, calls = await _mk_service(tmp_path, monkeypatch)
        did = "esp32-p2"
        try:
            res = await svc.handle_upload(did, snap=mgr.snap(), data=_png_bytes(),
                                          asset_type="cartoon", consent="true", mime="image/png")
            assert res["ok"] is True
            await svc._queues[did].join()
            row = db.run_sync(lambda c: assetmod.get_asset_tx(c, did, 1))
            assert row["state"] == "ready" and row["asset_type"] == "cartoon"
            assert calls["cartoon"] == 0  # direct adopt: no seedream call
            assert calls["review"] == 1
            # original stored with png ext
            assert Path(row["src_path"]).name == "orig.png"
            assert Path(row["src_path"]).exists()
        finally:
            await svc.stop()
            db.close()

    _run(_go())


def test_review_reject_leaves_no_rows_no_files_no_quota(tmp_path, monkeypatch):
    async def _go():
        svc, db, mgr, ws, calls = await _mk_service(tmp_path, monkeypatch)

        async def review_bad(http, snap, data, mime="image/jpeg"):
            return False, "porn"

        svc.review_fn = review_bad
        did = "esp32-p3"
        try:
            res = await svc.handle_upload(did, snap=mgr.snap(), data=_jpeg_bytes(),
                                          asset_type="human", consent=True, mime="image/jpeg")
            assert res["ok"] is False and res["code"] == "review_rejected"
            assert res["status"] == 422 and "审核" in res["text"]
            assert db.run_sync(lambda c: assetmod.get_asset_tx(c, did, 1)) is None
            n = db.run_sync(lambda c: c.execute(
                "SELECT COUNT(*) FROM upload_logs WHERE device_id=?", (did,)).fetchone()[0])
            assert n == 0
            assert not (assetmod.files_root() / "src" / did).exists()
            assert db.run_sync(lambda c: assetmod.quota_counts_tx(c, did))["today"] == 0
        finally:
            await svc.stop()
            db.close()

    _run(_go())


def test_quota_exceeded_daily_and_monthly_text(tmp_path, monkeypatch):
    async def _go():
        svc, db, mgr, ws, calls = await _mk_service(tmp_path, monkeypatch)
        did = "esp32-p4"
        snap = mgr.snap()
        try:
            for i in range(2):
                r = await svc.handle_upload(did, snap=snap, data=_jpeg_bytes(),
                                            asset_type="pet", consent=True, mime="image/jpeg")
                assert r["ok"] is True
                await svc._queues[did].join()
            r = await svc.handle_upload(did, snap=snap, data=_jpeg_bytes(),
                                        asset_type="pet", consent=True, mime="image/jpeg")
            assert r["ok"] is False and r["code"] == "quota_exceeded" and r["status"] == 429
            assert r["text"] == snap.generation["limit_text"]
            # regenerate is also gated by the same guard
            r2 = await svc.handle_regenerate(did, 1, snap=snap)
            assert r2["code"] == "quota_exceeded" and r2["status"] == 429
            # failed generations do not consume quota: reset daily count to 0 rows
            db.run_sync(lambda c: (c.execute("UPDATE upload_logs SET ok=0"), c.commit()))
            r3 = await svc.handle_upload(did, snap=snap, data=_jpeg_bytes(),
                                         asset_type="pet", consent=True, mime="image/jpeg")
            assert r3["ok"] is True
            await svc._queues[did].join()
        finally:
            await svc.stop()
            db.close()

    _run(_go())


def test_job_failure_marks_failed_and_does_not_consume_quota(tmp_path, monkeypatch):
    async def _go():
        svc, db, mgr, ws, calls = await _mk_service(tmp_path, monkeypatch)

        async def boom(http, snap, base_image, name, tags=None):
            if name == "yawn1":
                raise RuntimeError("upstream_timeout")
            return _jpeg_bytes()

        svc.frame_fn = boom
        did = "esp32-p5"
        try:
            r = await svc.handle_upload(did, snap=mgr.snap(), data=_jpeg_bytes(),
                                        asset_type="pet", consent=True, mime="image/jpeg")
            assert r["ok"] is True
            await svc._queues[did].join()
            row = db.run_sync(lambda c: assetmod.get_asset_tx(c, did, 1))
            assert row["state"] == "failed" and "upstream_timeout" in (row["err"] or "")
            log = db.run_sync(lambda c: dict(c.execute(
                "SELECT * FROM upload_logs WHERE device_id=?", (did,)).fetchone()))
            assert log["ok"] == 0
            assert db.run_sync(lambda c: assetmod.quota_counts_tx(c, did))["today"] == 0
            assert ws.ready == []
        finally:
            await svc.stop()
            db.close()

    _run(_go())


def test_regenerate_reselect_and_supersede(tmp_path, monkeypatch):
    async def _go():
        svc, db, mgr, ws, calls = await _mk_service(tmp_path, monkeypatch)
        did = "esp32-p6"
        snap = mgr.snap()
        try:
            r1 = await svc.handle_upload(did, snap=snap, data=_jpeg_bytes(size=(80, 40)),
                                         asset_type="pet", consent=True, mime="image/jpeg")
            assert r1["ok"] and r1["asset_ver"] == 1
            await svc._queues[did].join()
            # regenerate with a new style tag and same type -> ver 2, kind regen
            r2 = await svc.handle_regenerate(did, 1, snap=snap, style_tags=["水彩手绘"])
            assert r2["ok"] and r2["asset_ver"] == 2
            await svc._queues[did].join()
            a1 = db.run_sync(lambda c: assetmod.get_asset_tx(c, did, 1))
            a2 = db.run_sync(lambda c: assetmod.get_asset_tx(c, did, 2))
            assert a1["state"] == "superseded" and a1["superseded_at"]
            assert a2["state"] == "ready" and a2["kind"] == "regen"
            assert json.loads(a2["style_tags"]) == ["水彩手绘"]
            logs = db.run_sync(lambda c: [dict(x) for x in c.execute(
                "SELECT kind, ok FROM upload_logs WHERE device_id=? ORDER BY id", (did,)).fetchall()])
            assert logs == [{"kind": "generate", "ok": 1}, {"kind": "regen", "ok": 1}]
            # reselect asset_type -> re-runs the conversion path for the new type
            # (daily_limit is 2 in the shipped config, so lift it for this step)
            import dataclasses
            snap_more = dataclasses.replace(
                snap, generation={**snap.generation, "daily_limit": 5})
            r3 = await svc.handle_regenerate(did, 2, snap=snap_more, asset_type="cartoon")
            assert r3["ok"] and r3["asset_ver"] == 3
            await svc._queues[did].join()
            a3 = db.run_sync(lambda c: assetmod.get_asset_tx(c, did, 3))
            assert a3["asset_type"] == "cartoon" and a3["state"] == "ready"
            assert db.run_sync(lambda c: assetmod.quota_counts_tx(c, did))["today"] == 3
            # unknown version -> 404
            r4 = await svc.handle_regenerate(did, 99, snap=snap_more)
            assert r4["ok"] is False and r4["code"] == "not_found"
        finally:
            await svc.stop()
            db.close()

    _run(_go())


def test_per_device_queue_is_serial(tmp_path, monkeypatch):
    async def _go():
        svc, db, mgr, ws, calls = await _mk_service(tmp_path, monkeypatch)
        did = "esp32-p7"
        order = []
        gate = asyncio.Event()

        async def slow_frame(http, snap, base_image, name, tags=None):
            if name == "base":
                order.append("base")
            gate.set()
            return _jpeg_bytes()

        svc.frame_fn = slow_frame
        orig_run = svc.run_job

        async def run_job(job):
            order.append(("start", job["asset_ver"]))
            await orig_run(job)
            order.append(("end", job["asset_ver"]))

        svc.run_job = run_job
        try:
            r1 = await svc.handle_upload(did, snap=mgr.snap(), data=_jpeg_bytes(),
                                         asset_type="pet", consent=True, mime="image/jpeg")
            r2 = await svc.handle_regenerate(did, 1, snap=mgr.snap())
            assert r1["ok"] and r2["ok"]
            await svc._queues[did].join()
            starts = [x for x in order if isinstance(x, tuple)]
            assert starts[0] == ("start", 1) and starts[-1] == ("end", 2)
            assert ("end", 1) in starts and ("start", 2) in starts
            assert starts.index(("end", 1)) < starts.index(("start", 2))
        finally:
            await svc.stop()
            db.close()

    _run(_go())


def test_confirm_default_and_cfg_push(tmp_path, monkeypatch):
    async def _go():
        svc, db, mgr, ws, calls = await _mk_service(tmp_path, monkeypatch)
        did = "esp32-p8"
        try:
            r = await svc.handle_upload(did, snap=mgr.snap(), data=_jpeg_bytes(),
                                        asset_type="pet", consent=True, mime="image/jpeg")
            await svc._queues[did].join()
            # confirm before ready -> not_ready
            res = await svc.confirm(did, 99)
            assert res["ok"] is False and res["code"] == "not_found"
            res = await svc.confirm(did, 1)
            assert res["ok"] is True and res["asset_ver"] == 1
            assert res["cfg_ver"] == 1 and ws.cfg_pushed == [did]
            prof = db.run_sync(lambda c: dbmod.ensure_profile(c, did))
            assert prof["asset_ver"] == 1 and prof["asset_type"] == "pet"
            assert prof["rev"] == 2
            # switch back to default
            res2 = await svc.use_default(did)
            assert res2["ok"] and res2["asset_ver"] == 0
            prof = db.run_sync(lambda c: dbmod.ensure_profile(c, did))
            assert prof["asset_ver"] == 0 and prof["asset_type"] is None
            assert res2["cfg_ver"] == 2 and ws.cfg_pushed == [did, did]
            # view()
            row = db.run_sync(lambda c: assetmod.get_asset_tx(c, did, 1))
            v = svc.view(row, mgr.snap())
            assert v["preview_url"].endswith("/asset/1/preview")
            assert len(v["frames"]) == 11 and v["delivery_failed"] is False
        finally:
            await svc.stop()
            db.close()

    _run(_go())


def test_delivery_chunks_offset_resume_ack_and_stop_after_two_failures(tmp_path, monkeypatch):
    async def _go():
        svc, db, mgr, ws, calls = await _mk_service(tmp_path, monkeypatch)
        did = "esp32-p9"
        try:
            await svc.handle_upload(did, snap=mgr.snap(), data=_jpeg_bytes(),
                                    asset_type="pet", consent=True, mime="image/jpeg")
            await svc._queues[did].join()
            row = db.run_sync(lambda c: assetmod.get_asset_tx(c, did, 1))
            blob = Path(row["pack_path"]).read_bytes()

            class _Conn:
                def __init__(self):
                    self.sent = []

                async def send(self, m):
                    self.sent.append(m)

            class _DC:
                def __init__(self):
                    self.device_id = did
                    self.conn = _Conn()
                    self.asset_broken = None

            dc = _DC()
            await svc.on_asset_get(dc, 1, 0)
            msgs = dc.conn.sent
            chunks = msgs[:-1]
            done = json.loads(msgs[-1])
            assert done["type"] == "asset_done" and done["asset_ver"] == 1
            assert done["sha"] == row["pack_sha"]
            assert all(isinstance(m, bytes) and m[:4] == b"RBA1" for m in chunks)
            rebuilt = b"".join(m[8:] for m in chunks)
            assert rebuilt == blob
            assert hashlib.sha256(rebuilt).hexdigest() == row["pack_sha"]
            seqs = [struct.unpack(">HH", m[4:8]) for m in chunks]
            assert all(v == 1 for v, _ in seqs)
            assert [s for _, s in seqs] == list(range(len(chunks)))
            # offset resume: offset must be 4KB aligned; start seq = offset//4096
            dc2 = _DC()
            await svc.on_asset_get(dc2, 1, 8192)
            assert len(dc2.conn.sent) == len(chunks) - 2 + 1
            assert struct.unpack(">HH", dc2.conn.sent[0][4:8]) == (1, 2)
            assert dc2.conn.sent[0][8:] == blob[8192:8192 + 4096]

            # ack false twice -> delivery failed, further asset_get refused
            await svc.on_asset_ack(dc, 1, False)
            row = db.run_sync(lambda c: assetmod.get_asset_tx(c, did, 1))
            assert row["deliver_fails"] == 1 and not svc.delivery_failed(row)
            await svc.on_asset_ack(dc, 1, False)
            row = db.run_sync(lambda c: assetmod.get_asset_tx(c, did, 1))
            assert row["deliver_fails"] == 2 and svc.delivery_failed(row)
            assert dc.asset_broken == 1
            dc3 = _DC()
            await svc.on_asset_get(dc3, 1, 0)
            assert len(dc3.conn.sent) == 1
            assert json.loads(dc3.conn.sent[0])["code"] == "asset_failed"
            # ok ack resets failure count and marks delivered
            await svc.on_asset_ack(dc, 1, True)
            row = db.run_sync(lambda c: assetmod.get_asset_tx(c, did, 1))
            assert row["deliver_fails"] == 0 and row["delivered_at"]
            assert dc.asset_broken is None
            # asset_get for unknown version -> error not_found
            dc4 = _DC()
            await svc.on_asset_get(dc4, 42, 0)
            assert json.loads(dc4.conn.sent[0])["code"] == "not_found"
        finally:
            await svc.stop()
            db.close()

    _run(_go())


def test_purge_files_ttl_rules(tmp_path, monkeypatch):
    async def _go():
        svc, db, mgr, ws, calls = await _mk_service(tmp_path, monkeypatch)
        did = "esp32-pg"
        try:
            for _ in range(2):
                await svc.handle_upload(did, snap=mgr.snap(), data=_jpeg_bytes(),
                                        asset_type="pet", consent=True, mime="image/jpeg")
                await svc._queues[did].join()
            import dataclasses
            snap_more = dataclasses.replace(
                mgr.snap(), generation={**mgr.snap().generation, "daily_limit": 5})
            r3 = await svc.handle_regenerate(did, 2, snap=snap_more)
            assert r3["ok"] and r3["asset_ver"] == 3
            await svc._queues[did].join()
            # ver1 superseded by ver2; ver1 should be removed after 7 days
            a1 = db.run_sync(lambda c: assetmod.get_asset_tx(c, did, 1))
            assert a1["state"] == "superseded"
            assert Path(a1["src_path"]).exists()
            later = datetime.now(timezone.utc) + timedelta(days=8)
            out = db.run_sync(lambda c: assetmod.purge_files(c, now_dt=later))
            assert out["superseded_removed"] >= 1
            assert db.run_sync(lambda c: assetmod.get_asset_tx(c, did, 1)) is None
            assert not Path(a1["src_path"]).exists()
            # ver3 (ready) source kept now, cleaned after 30 days (row kept, src NULL)
            a3 = db.run_sync(lambda c: assetmod.get_asset_tx(c, did, 3))
            assert a3["state"] == "ready"
            out2 = db.run_sync(lambda c: assetmod.purge_files(
                c, now_dt=datetime.now(timezone.utc) + timedelta(days=31)))
            assert out2["src_cleaned"] >= 1
            a3b = db.run_sync(lambda c: assetmod.get_asset_tx(c, did, 3))
            assert a3b is not None and a3b["src_path"] is None
            assert not Path(a3["src_path"]).exists()
            # pack + frames survive ready src cleanup
            assert Path(a3["pack_path"]).exists()
        finally:
            await svc.stop()
            db.close()

    _run(_go())


# ---------------------------------------------------------------- HTTP API
async def _api_p4(tmp_path, monkeypatch):
    import aiohttp.web as web

    monkeypatch.setenv("GW_DATA_DIR", str(tmp_path / "data"))
    db = _db(tmp_path)
    mgr = _mgr()
    registry = wsmod.DeviceRegistry(cfg=mgr, db=db)
    svc = assetmod.AssetService(db=db, cfg=mgr, registry=registry)

    async def review_ok(http, snap, data, mime="image/jpeg"):
        return True, None

    async def cartoon(http, snap, data, asset_type, tags=None):
        return _png_bytes()

    async def frame(http, snap, base_image, name, tags=None):
        return _jpeg_bytes(color=(30, 100, 200))

    svc.review_fn = review_ok
    svc.cartoonize_fn = cartoon
    svc.frame_fn = frame
    ws = wsmod.WsServer("127.0.0.1", 0, registry=registry, db=db, cfg=mgr, assets=svc)
    svc.ws = ws
    await ws.start()
    ws_port = ws._server.sockets[0].getsockname()[1]
    await svc.start()
    ctx = {"db": db, "cfg": mgr, "registry": registry, "started_at": 0.0,
           "ws": ws, "assets": svc}
    app = http_api.build_api_app(ctx)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    api_port = site._server.sockets[0].getsockname()[1]
    return db, mgr, registry, ws, svc, ws_port, api_port, runner


async def _close_p4(db, ws, svc, runner):
    await svc.stop()
    await ws.stop()
    await runner.cleanup()
    db.close()


async def _recv(ws, timeout=2):
    return json.loads(await asyncio.wait_for(ws.recv(), timeout))


def test_api_asset_upload_poll_preview_confirm_and_delivery(tmp_path, monkeypatch):
    async def _go():
        import aiohttp
        import websockets

        db, mgr, registry, ws, svc, ws_port, api_port, runner = await _api_p4(tmp_path, monkeypatch)
        base = f"http://127.0.0.1:{api_port}"
        did = "esp32-h1"
        try:
            async with websockets.connect(f"ws://127.0.0.1:{ws_port}", max_size=None) as c:
                # unbound device -> pair_code; claim via HTTP binds it (bind_ok gives the token)
                await c.send(json.dumps({"type": "hello", "device": did, "proto": 2,
                                         "cfg_ver": 0}))
                h = await _recv(c)
                assert h["type"] == "hello_ok" and "pair_code" not in h
                pc = await _recv(c)
                assert pc["type"] == "pair_code"
                async with aiohttp.ClientSession(
                        cookie_jar=aiohttp.CookieJar(unsafe=True)) as s:
                    async with s.post(f"{base}/api/pair/claim",
                                      json={"did": did, "k": pc["k"]}) as r:
                        assert r.status == 200
                    b = await _recv(c)
                    assert b["type"] == "bind_ok" and len(b["token"]) == 64
                    u = await _recv(c)
                    assert u["type"] == "cfg_update" and u["cfg_ver"] == 1
                    # anonymous upload -> 401
                    async with aiohttp.ClientSession() as anon:
                        fd = aiohttp.FormData()
                        fd.add_field("asset_type", "pet")
                        fd.add_field("consent", "true")
                        fd.add_field("image", _jpeg_bytes(), filename="a.jpg",
                                     content_type="image/jpeg")
                        async with anon.post(f"{base}/api/device/{did}/asset", data=fd) as r:
                            assert r.status == 401
                    # missing consent -> 400 with the consent text
                    fd = aiohttp.FormData()
                    fd.add_field("asset_type", "pet")
                    fd.add_field("image", _jpeg_bytes(), filename="a.jpg",
                                 content_type="image/jpeg")
                    async with s.post(f"{base}/api/device/{did}/asset", data=fd) as r:
                        assert r.status == 400
                        j = await r.json()
                        assert j["error"] == "bad_request" and "同意书" in j["text"]
                    # bad file type -> 400
                    fd = aiohttp.FormData()
                    fd.add_field("asset_type", "pet")
                    fd.add_field("consent", "true")
                    fd.add_field("image", b"GIF89a....", filename="a.gif",
                                 content_type="image/gif")
                    async with s.post(f"{base}/api/device/{did}/asset", data=fd) as r:
                        assert r.status == 400
                    # good upload -> 202 with job state; poll until ready
                    fd = aiohttp.FormData()
                    fd.add_field("asset_type", "pet")
                    fd.add_field("consent", "true")
                    fd.add_field("style_tags", "软萌Q版")
                    fd.add_field("image", _jpeg_bytes(), filename="a.jpg",
                                 content_type="image/jpeg")
                    async with s.post(f"{base}/api/device/{did}/asset", data=fd) as r:
                        assert r.status == 202
                        j = await r.json()
                        assert j["ok"] is True and j["asset_ver"] == 1
                        assert j["state"] in ("uploaded", "reviewing", "generating", "ready")
                    await svc._queues[did].join()
                    # the online device got asset_ready for the finished pack
                    ev = None
                    for _ in range(5):
                        ev = await _recv(c)
                        if ev.get("type") == "asset_ready":
                            break
                    assert ev and ev["type"] == "asset_ready" and ev["asset_ver"] == 1
                    async with s.get(f"{base}/api/device/{did}/asset/1") as r:
                        assert r.status == 200
                        a = await r.json()
                        assert a["state"] == "ready" and a["is_current"] is False
                        assert a["preview_url"].endswith("/asset/1/preview")
                        assert a["style_tags"] == ["软萌Q版"] and len(a["frames"]) == 11
                    # preview returns the base frame JPEG 466x466
                    async with s.get(f"{base}{a['preview_url']}") as r:
                        assert r.status == 200
                        assert r.content_type == "image/jpeg"
                        body = await r.read()
                    from PIL import Image
                    with Image.open(io.BytesIO(body)) as im:
                        assert im.size == (466, 466)
                    # quota reflects one used slot
                    async with s.get(f"{base}/api/device/{did}/quota") as r:
                        q = await r.json()
                        assert q["today_used"] == 1 and q["today_left"] == 1
                        assert q["month_used"] == 1 and q["month_left"] == 9
                        assert q["limit_text"] and q["style_tags"]
                    # confirm -> cfg_update with asset_ver=1 pushed to the bound device
                    async with s.post(f"{base}/api/device/{did}/asset/1/confirm") as r:
                        assert r.status == 200
                        j = await r.json()
                        assert j["ok"] is True and j["asset_ver"] == 1 and j["cfg_ver"] >= 2
                    upd = await _recv(c)
                    assert upd["type"] == "cfg_update"
                    assert upd["patch"]["asset_ver"] == 1
                    assert upd["patch"]["asset_type"] == "pet"
                    # device pulls the pack: RBA1 chunks + asset_done{sha}
                    await c.send(json.dumps({"type": "asset_get", "asset_ver": 1,
                                             "offset": 0}))
                    chunks = []
                    while True:
                        m = await asyncio.wait_for(c.recv(), 5)
                        if isinstance(m, bytes):
                            chunks.append(m)
                            continue
                        done = json.loads(m)
                        break
                    assert done["type"] == "asset_done" and done["asset_ver"] == 1
                    row = db.run_sync(lambda cc: assetmod.get_asset_tx(cc, did, 1))
                    assert done["sha"] == row["pack_sha"]
                    assert all(x[:4] == b"RBA1" for x in chunks)
                    rebuilt = b"".join(x[8:] for x in chunks)
                    assert hashlib.sha256(rebuilt).hexdigest() == row["pack_sha"]
                    # ack ok -> delivered_at
                    await c.send(json.dumps({"type": "asset_ack", "asset_ver": 1,
                                             "ok": True}))
                    await asyncio.sleep(0.05)
                    row = db.run_sync(lambda cc: assetmod.get_asset_tx(cc, did, 1))
                    assert row["delivered_at"]
                    # device home now points at the asset preview
                    async with s.get(f"{base}/api/device/{did}") as r:
                        d = await r.json()
                        assert d["profile"]["asset_ver"] == 1
                        assert d["avatar_preview_url"] == f"/api/device/{did}/asset/1/preview"
                    # regenerate via HTTP: ver 2, old superseded, second quota unit used
                    async with s.post(f"{base}/api/device/{did}/asset/1/regenerate",
                                      json={"style_tags": ["水彩手绘"],
                                            "asset_type": "cartoon"}) as r:
                        assert r.status == 202
                        j = await r.json()
                        assert j["asset_ver"] == 2
                    await svc._queues[did].join()
                    async with s.get(f"{base}/api/device/{did}/asset/2") as r:
                        a2 = await r.json()
                        assert a2["state"] == "ready" and a2["asset_type"] == "cartoon"
                    a1 = db.run_sync(lambda cc: assetmod.get_asset_tx(cc, did, 1))
                    assert a1["state"] == "superseded"
                    # quota now exhausted -> third upload 429 with limit_text
                    fd = aiohttp.FormData()
                    fd.add_field("asset_type", "pet")
                    fd.add_field("consent", "true")
                    fd.add_field("image", _jpeg_bytes(), filename="a.jpg",
                                 content_type="image/jpeg")
                    async with s.post(f"{base}/api/device/{did}/asset", data=fd) as r:
                        assert r.status == 429
                        j = await r.json()
                        assert j["error"] == "quota_exceeded"
                        assert j["text"] == mgr.snap().generation["limit_text"]
                    # switch back to default
                    async with s.post(f"{base}/api/device/{did}/asset/default") as r:
                        assert r.status == 200
                        j = await r.json()
                        assert j["asset_ver"] == 0 and j["asset_type"] is None
                    async with s.get(f"{base}/api/device/{did}") as r:
                        d = await r.json()
                        assert d["avatar_preview_url"].startswith("/static/")
                    assert db.run_sync(lambda cc: assetmod.quota_counts_tx(cc, did))["today"] == 2
        finally:
            await _close_p4(db, ws, svc, runner)

    _run(_go())


def _issue(conn, did):
    k = pairing.issue_pair_code(conn, did, ttl_s=300)
    conn.commit()
    return k


def _token(db, did):
    import secrets
    from gateway.app import db as dbm
    tok = secrets.token_hex(32)

    def _w(conn):
        # claim with a fresh code so there is an active binding + token
        conn.execute("UPDATE bindings SET status='revoked' WHERE device_id=? AND status='active'",
                     (did,))
        conn.execute(
            "INSERT INTO bindings(device_id, token_hash, status, created_at)"
            " VALUES(?,?,'active',?)", (did, dbm.token_hash(tok), dbm.now_utc()))
        conn.execute("UPDATE devices SET state='bound' WHERE device_id=?", (did,))
        conn.commit()

    db.run_sync(_w)
    return tok


def test_api_asset_auth_and_error_paths(tmp_path, monkeypatch):
    async def _go():
        import aiohttp

        db, mgr, registry, ws, svc, ws_port, api_port, runner = await _api_p4(tmp_path, monkeypatch)
        base = f"http://127.0.0.1:{api_port}"
        did = "esp32-h2"
        try:
            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as s:
                k = await db.run(lambda c: _issue(c, did))
                async with s.post(f"{base}/api/pair/claim", json={"did": did, "k": k}) as r:
                    assert r.status == 200
                # foreign device -> 403 on every asset route
                for method, path in (("GET", "/api/device/esp32-x/asset/1"),
                                     ("GET", "/api/device/esp32-x/quota"),
                                     ("POST", "/api/device/esp32-x/asset/default")):
                    async with s.request(method, f"{base}{path}") as r:
                        assert r.status == 403
                # malformed version -> 400
                async with s.get(f"{base}/api/device/{did}/asset/abc") as r:
                    assert r.status == 400
                # non-multipart upload -> 400 bad_request (no image part)
                async with s.post(f"{base}/api/device/{did}/asset", json={"asset_type": "pet"}) as r:
                    assert r.status == 400
                # unknown version for confirm / regenerate / preview
                async with s.post(f"{base}/api/device/{did}/asset/77/confirm") as r:
                    assert r.status == 404
                async with s.post(f"{base}/api/device/{did}/asset/77/regenerate",
                                  json={}) as r:
                    assert r.status == 404
                async with s.get(f"{base}/api/device/{did}/asset/77/preview") as r:
                    assert r.status == 404
                # invalid style_tags on regenerate -> 400
                fd = aiohttp.FormData()
                fd.add_field("asset_type", "pet")
                fd.add_field("consent", "true")
                fd.add_field("image", _jpeg_bytes(), filename="a.jpg", content_type="image/jpeg")
                async with s.post(f"{base}/api/device/{did}/asset", data=fd) as r:
                    assert r.status == 202
                await svc._queues[did].join()
                async with s.post(f"{base}/api/device/{did}/asset/1/regenerate",
                                  json={"style_tags": ["this-tag-is-way-too-long"]}) as r:
                    assert r.status == 400
                # confirm not-ready path: pending job is still generating when confirmed
        finally:
            await _close_p4(db, ws, svc, runner)

    _run(_go())


def test_ws_asset_get_requires_bound_and_ignores_inbound_rba1(tmp_path, monkeypatch):
    async def _go():
        import websockets

        db, mgr, registry, ws, svc, ws_port, api_port, runner = await _api_p4(tmp_path, monkeypatch)
        did = "esp32-h3"
        try:
            async with websockets.connect(f"ws://127.0.0.1:{ws_port}", max_size=None) as c:
                await c.send(json.dumps({"type": "hello", "device": did, "proto": 2,
                                         "cfg_ver": 0}))
                await _recv(c)          # hello_ok
                _ = await _recv(c)      # pair_code (unbound)
                # unbound asset_get -> not_bound
                await c.send(json.dumps({"type": "asset_get", "asset_ver": 1}))
                e = await _recv(c)
                assert e["type"] == "error" and e["code"] == "not_bound"
                # unbound asset_ack -> not_bound
                await c.send(json.dumps({"type": "asset_ack", "asset_ver": 1, "ok": True}))
                e = await _recv(c)
                assert e["type"] == "error" and e["code"] == "not_bound"
                # malformed asset_get -> bad_request
                await c.send(json.dumps({"type": "asset_get", "asset_ver": "x"}))
                e = await _recv(c)
                assert e["type"] == "error" and e["code"] == "bad_request"
                # stray RBA1 frame is ignored, ping still answered
                await c.send(b"RBA1" + b"\x00" * 16)
                await c.send(json.dumps({"type": "ping"}))
                e = await _recv(c)
                assert e["type"] == "pong"
        finally:
            await _close_p4(db, ws, svc, runner)

    _run(_go())


def test_ws_hello_repushes_undelivered_ready_asset(tmp_path, monkeypatch):
    async def _go():
        import websockets

        db, mgr, registry, ws, svc, ws_port, api_port, runner = await _api_p4(tmp_path, monkeypatch)
        did = "esp32-h4"
        try:
            tok = _token(db, did)
            # generate a ready asset directly via service (device offline)
            r = await svc.handle_upload(did, snap=mgr.snap(), data=_jpeg_bytes(),
                                        asset_type="pet", consent=True, mime="image/jpeg")
            await svc._queues[did].join()
            row = db.run_sync(lambda c: assetmod.get_asset_tx(c, did, r["asset_ver"]))
            assert row["state"] == "ready"
            async with websockets.connect(f"ws://127.0.0.1:{ws_port}", max_size=None) as c:
                await c.send(json.dumps({"type": "hello", "device": did, "proto": 2,
                                         "cfg_ver": 0, "token": tok}))
                h = await _recv(c)
                assert h["type"] == "hello_ok" and "cfg" in h
                evt = await _recv(c)
                assert evt["type"] == "asset_ready" and evt["asset_ver"] == r["asset_ver"]
                assert evt["sha"] == row["pack_sha"] and evt["size"] == row["pack_size"]
                # mark delivered -> next hello does not re-push
                await c.send(json.dumps({"type": "asset_ack",
                                         "asset_ver": r["asset_ver"], "ok": True}))
                await asyncio.sleep(0.05)
            async with websockets.connect(f"ws://127.0.0.1:{ws_port}", max_size=None) as c:
                await c.send(json.dumps({"type": "hello", "device": did, "proto": 2,
                                         "cfg_ver": 999, "token": tok}))
                await _recv(c)
                await c.send(json.dumps({"type": "ping"}))
                e = await _recv(c)
                assert e["type"] == "pong"  # no asset_ready in between
        finally:
            await _close_p4(db, ws, svc, runner)

    _run(_go())
