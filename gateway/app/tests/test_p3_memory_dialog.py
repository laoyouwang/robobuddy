"""P3 tests: memory pipeline, persona prompt, dialog orchestration.

Covers doc/07 §5.3 §6 and 06 §4 / §3 / 11.17 / 11.30 / 11.5 (Y-04):
  * similarity / dedupe / merge / supersede / capacity archive
  * rule filter (length, category, high-risk, crisis, Y-06 privacy)
  * recall scoring (keyword + category + importance, M1 + timeline fixed)
  * decay + archive (30/90 days, last_decay_at guard)
  * persona prompt layers + budget shrink
  * quiet_hours evaluation (wrap midnight, hard over remind)
  * dialog: quiet_hard, crisis lexicon / llm_tag channels, emotion streak,
    Y-04 soft reminder + short mode, TTS voice, memory extraction hook,
    remind_line, JSON reply fallback
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from gateway.app import config as cfgmod  # noqa: E402
from gateway.app import db as dbmod  # noqa: E402
from gateway.app import dialog  # noqa: E402
from gateway.app import lexicon as lexmod  # noqa: E402
from gateway.app import memory as memmod  # noqa: E402
from gateway.app import persona  # noqa: E402
from gateway.app import ws as wsmod  # noqa: E402

APP_DIR = ROOT / "gateway" / "app"
SH = ZoneInfo("Asia/Shanghai")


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


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _seed_mem(conn, did: str, cat: str, content: str, *, imp: int = 3,
              count: int = 1, last_seen: str | None = None, status: str = "active",
              last_decay_at: str | None = None) -> int:
    now = last_seen or dbmod.now_utc()
    cur = conn.execute(
        "INSERT INTO memories(device_id, owner, category, content, source_snip, importance,"
        " confidence, count, first_seen, last_seen, status, last_decay_at, updated_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (did, did, cat, content, "snip", imp, 0.8, count, now, now, status,
         last_decay_at, now),
    )
    return int(cur.lastrowid)


def _profile(conn, did: str, **kw) -> None:
    dbmod.upsert_device(conn, did)
    dbmod.ensure_profile(conn, did)
    if kw:
        cols = ", ".join(f"{k}=?" for k in kw)
        conn.execute(f"UPDATE profiles SET {cols} WHERE device_id=?", (*kw.values(), did))
    conn.commit()


# ---------------------------------------------------------------- text utils
def test_bigrams_and_similarity():
    assert "喜欢" in memmod.bigrams("我喜欢吃香菜")
    assert memmod.bigrams("") == set()
    # identical -> 1.0 (same category boost capped)
    assert memmod.similarity("用户不吃香菜", "用户不吃香菜") == 1.0
    # near duplicate above the 0.85 default threshold? check ordering
    hi = memmod.similarity("用户养了一只叫年糕的猫", "用户养了一只叫年糕的猫咪")
    lo = memmod.similarity("用户养了一只叫年糕的猫", "用户是程序员")
    assert hi > lo
    assert lo == 0.0 or lo < 0.2
    # cross-category multiplier is lower than same-category
    a, b = "用户喜欢周末睡懒觉", "用户喜欢周末睡懒觉"
    assert memmod.similarity(a, b, same_category=False) <= 0.85


# ---------------------------------------------------------------- filter
def test_filter_candidates_rules():
    mgr = _mgr()
    snap = mgr.snap()
    raw = [
        {"category": "M3", "content": "用户不吃香菜", "importance": 4, "confidence": 0.9},
        {"category": "M9", "content": "bad category"},                 # bad cat
        {"category": "M3", "content": "长" * 61},                       # too long
        {"category": "M1", "content": "用户的手机号是13800138000"},      # PII pattern
        {"category": "M1", "content": "用户的身份证号 110101199001011234"},  # highrisk term
        {"category": "M5", "content": "用户最近不想活了"},               # crisis term
        {"category": "M4", "content": "用户12月25日考研", "importance": 9, "confidence": 2},
        "not a dict",
    ]
    kept = memmod.filter_candidates(raw, cfg=mgr, snap=snap, audience="adult")
    contents = [c["content"] for c in kept]
    assert "用户不吃香菜" in contents
    assert "用户12月25日考研" in contents
    assert len(contents) == 2
    k = [c for c in kept if c["content"] == "用户12月25日考研"][0]
    assert k["importance"] == 5 and k["confidence"] == 1.0
    # max 3 candidates per turn
    many = [{"category": "M3", "content": f"用户喜欢第{i}种食物"} for i in range(5)]
    assert len(memmod.filter_candidates(many, cfg=mgr, snap=snap, audience="adult")) == 3


def test_filter_candidates_y06_privacy():
    mgr = _mgr()
    snap = mgr.snap()
    raw = [
        {"category": "M1", "content": "用户是程序员"},
        {"category": "M1", "content": "用户上小学三年级"},
        {"category": "M1", "content": "用户希望被叫罗老师"},
        {"category": "M3", "content": "用户喜欢吃草莓"},
    ]
    adult = [c["content"] for c in memmod.filter_candidates(raw, cfg=mgr, snap=snap, audience="adult")]
    teen = [c["content"] for c in memmod.filter_candidates(raw, cfg=mgr, snap=snap, audience="primary")]
    assert "用户是程序员" in adult and "用户是程序员" not in teen
    assert "用户上小学三年级" not in teen
    assert "用户希望被叫罗老师" in teen  # nickname preference kept
    assert "用户喜欢吃草莓" in teen


# ---------------------------------------------------------------- merge/supersede/cap
def test_apply_candidates_insert_merge_supersede_capacity(tmp_path):
    db = _db(tmp_path)
    mgr = _mgr()
    snap = mgr.snap()
    did = "esp32-m1"
    try:
        def _w1(conn):
            _profile(conn, did)
            return memmod.apply_candidates(conn, snap=snap, device_id=did, cands=[
                {"category": "M3", "content": "用户不吃香菜", "source_snip": "s1",
                 "importance": 3, "confidence": 0.7, "supersede_id": None},
                {"category": "M2", "content": "用户养了一只叫年糕的猫", "source_snip": "s1",
                 "importance": 4, "confidence": 0.8, "supersede_id": None},
            ])
        r = db.run_sync(_w1)
        assert r == {"inserted": 2, "merged": 0, "superseded": 0, "archived": 0}

        # identical content -> merged (count+1, confidence max, last_seen bumped)
        def _w2(conn):
            return memmod.apply_candidates(conn, snap=snap, device_id=did, cands=[
                {"category": "M3", "content": "用户不吃香菜", "source_snip": "s2",
                 "importance": 5, "confidence": 0.95, "supersede_id": None},
            ])
        r = db.run_sync(_w2)
        assert r["inserted"] == 0 and r["merged"] == 1
        rows = db.run_sync(lambda c: memmod.active_rows(c, did))
        m = [x for x in rows if x["category"] == "M3"][0]
        assert m["count"] == 2 and m["importance"] == 5 and m["confidence"] == 0.95

        # supersede: old "养猫" archived, new row inserted
        cat_id = [x for x in rows if x["category"] == "M2"][0]["id"]
        def _w3(conn):
            return memmod.apply_candidates(conn, snap=snap, device_id=did, cands=[
                {"category": "M2", "content": "用户的猫送人了", "source_snip": "s3",
                 "importance": 3, "confidence": 0.8, "supersede_id": cat_id},
            ])
        r = db.run_sync(_w3)
        assert r["inserted"] == 1 and r["superseded"] == 1
        allrows = db.run_sync(lambda c: [dict(x) for x in c.execute(
            "SELECT * FROM memories WHERE device_id=?", (did,)).fetchall()])
        old = [x for x in allrows if x["id"] == cat_id][0]
        assert old["status"] == "archived" and old["source_snip"] == "s1"

        # capacity: active_limit shrinks the lowest importance first
        small = dict(snap.memory)
        small["active_limit"] = 2
        snap2 = cfgmod.validate({**mgr.snap().raw, "memory": small})
        def _w4(conn):
            return memmod.apply_candidates(conn, snap=snap2, device_id=did, cands=[
                {"category": "M6", "content": "用户在准备驾照科目三", "source_snip": "s4",
                 "importance": 5, "confidence": 0.9, "supersede_id": None},
            ])
        r = db.run_sync(_w4)
        assert r["archived"] >= 1
        act = db.run_sync(lambda c: memmod.active_rows(c, did))
        assert len(act) == 2
        assert any(x["content"].startswith("用户在准备驾照") for x in act)
    finally:
        db.close()


# ---------------------------------------------------------------- recall
def test_recall_fixed_and_keyword_scoring(tmp_path):
    db = _db(tmp_path)
    mgr = _mgr()
    snap = mgr.snap()
    did = "esp32-r1"
    try:
        def _w(conn):
            _seed_mem(conn, did, "M1", "用户叫小明，是初中生", imp=5)
            _seed_mem(conn, did, "M3", "用户不吃香菜", imp=3)
            _seed_mem(conn, did, "M3", "用户喜欢打篮球", imp=3)
            _seed_mem(conn, did, "M4", "用户12月25日考研", imp=4)
            _seed_mem(conn, did, "M5", "用户最近因项目上线压力大", imp=3)
            _seed_mem(conn, did, "M2", "用户的朋友叫小李", imp=2)
            _seed_mem(conn, did, "M3", "用户已归档的旧偏好", imp=5, status="archived")
            conn.commit()
        db.run_sync(_w)
        rows = db.run_sync(lambda c: memmod.active_rows(c, did))
        # empty query -> fixed rows only (M1 + timeline), never the archived one
        fixed = memmod.recall(rows, snap, query="")
        cats = [m["category"] for m in fixed]
        assert "M1" in cats and "M4" in cats and "M5" in cats
        assert all("已归档" not in m["content"] for m in fixed)
        assert all(m["score"] == 0.0 for m in fixed)
        # keyword query picks the relevant row
        got = memmod.recall(rows, snap, query="我不吃香菜怎么办")
        assert any("香菜" in m["content"] for m in got)
        assert len(got) <= 6
        # inject_max caps the result
        got3 = memmod.recall(rows, snap, query="我不吃香菜怎么办", inject_max=2)
        assert len(got3) == 2
        block = memmod.format_memory_block(got)
        assert block.startswith("【关于用户的长期记忆】") and "(M3)" in block
    finally:
        db.close()


# ---------------------------------------------------------------- decay
def test_decay_and_archive(tmp_path):
    db = _db(tmp_path)
    snap = _mgr().snap()
    did = "esp32-d1"
    now = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
    try:
        def _w(conn):
            # stale importance 4 -> decays to 3
            _seed_mem(conn, did, "M3", "三十天没提过的偏好", imp=4,
                      last_seen=_iso(now - timedelta(days=31)))
            # already decayed within 30 days -> untouched
            _seed_mem(conn, did, "M3", "刚降过级的偏好", imp=4,
                      last_seen=_iso(now - timedelta(days=40)),
                      last_decay_at=_iso(now - timedelta(days=10)))
            # importance 1 and 90 days old -> archived
            _seed_mem(conn, did, "M3", "九十天没提且不重要", imp=1,
                      last_seen=_iso(now - timedelta(days=91)))
            # fresh -> untouched
            _seed_mem(conn, did, "M3", "新鲜偏好", imp=3, last_seen=_iso(now))
            conn.commit()
        db.run_sync(_w)
        res = db.run_sync(lambda c: memmod.decay(c, snap, now_dt=now))
        assert res == {"decayed": 1, "archived": 1}
        rows = db.run_sync(lambda c: [dict(r) for r in c.execute(
            "SELECT content, importance, status, last_decay_at FROM memories WHERE device_id=?",
            (did,)).fetchall()])
        by = {r["content"]: r for r in rows}
        assert by["三十天没提过的偏好"]["importance"] == 3
        assert by["三十天没提过的偏好"]["last_decay_at"] is not None
        assert by["刚降过级的偏好"]["importance"] == 4
        assert by["九十天没提且不重要"]["status"] == "archived"
        assert by["新鲜偏好"]["importance"] == 3 and by["新鲜偏好"]["status"] == "active"
        # second run same day -> nothing more decays
        assert db.run_sync(lambda c: memmod.decay(c, snap, now_dt=now))["decayed"] == 0
    finally:
        db.close()


# ---------------------------------------------------------------- extract parsing / prompt
def test_parse_candidates_and_extract_prompt():
    assert memmod.parse_candidates("[]") == []
    got = memmod.parse_candidates('```json\n[{"category":"M3","content":"用户不吃香菜"}]\n```')
    assert got[0]["content"] == "用户不吃香菜"
    got2 = memmod.parse_candidates('{"memories":[{"category":"M1","content":"用户叫小明"}]}')
    assert got2[0]["category"] == "M1"
    with pytest.raises(ValueError):
        memmod.parse_candidates("not json at all")
    prompt = memmod.build_extract_prompt(
        heard="我叫小明", reply="你好小明", emotion="happy",
        existing=[{"id": 7, "category": "M3", "content": "用户不吃香菜"}], y06=True)
    assert "7 / M3 / 用户不吃香菜" in prompt
    assert "未成年人" in prompt
    assert "用户说：我叫小明" in prompt


# ---------------------------------------------------------------- persona
def test_persona_prompt_layers_and_budget(tmp_path):
    mgr = _mgr()
    snap = mgr.snap()
    prof = {"avatar_name": "小团子", "persona": "活泼元气", "catchphrase": "冲鸭",
            "asset_type": "pet", "owner_nickname": "小明", "owner_gender": "male",
            "audience": "primary"}
    mems = [{"category": "M3", "content": "用户不吃香菜", "score": 0.9},
            {"category": "M1", "content": "用户叫小明", "score": 0.0}]
    p = persona.assemble_prompt(snap, prof, mems)
    assert "小团子" in p
    assert "拟宠" in p
    assert "冲鸭" in p and "小明" in p and "男性" in p
    assert "小学生" in p
    assert "未成年人" in p
    assert "用户不吃香菜" in p
    assert '"emotion"' in p
    assert "小泰迪" not in p
    # care mode + short mode instructions
    p2 = persona.assemble_prompt(snap, prof, [], care_mode=True, short_mode=True)
    assert "关怀模式" in p2 and "不超过 30 字" in p2
    # budget shrink: many long memories -> memory block shrinks to scored rows or is dropped
    big = [{"category": "M3", "content": "用户喜欢" + "各种好吃的东西" * 8, "score": 0.5}
           for _ in range(6)]
    p3 = persona.assemble_prompt(snap, prof, big, max_tokens=520)
    assert persona.est_tokens(p3) <= 560
    assert "小团子" in p3 and '"emotion"' in p3  # fixed layer + JSON instruction kept
    assert p3.count("用户喜欢") <= 3
    # default asset type style fallback when asset_type is None
    p4 = persona.assemble_prompt(snap, {**prof, "asset_type": None}, [])
    assert "拟宠" in p4


# ---------------------------------------------------------------- quiet hours
def test_quiet_state_wrap_and_priority():
    qh = {
        "segments": [{"mode": "remind", "start": "22:00", "end": "23:00"},
                     {"mode": "hard", "start": "23:00", "end": "07:00"}],
        "hint": "该睡觉啦", "remind_line": "时间不早了哦",
    }
    assert cfgmod.quiet_state(qh, datetime(2026, 12, 26, 22, 30, tzinfo=SH))[0] == "remind"
    assert cfgmod.quiet_state(qh, datetime(2026, 12, 26, 23, 30, tzinfo=SH))[0] == "hard"
    assert cfgmod.quiet_state(qh, datetime(2026, 12, 27, 6, 59, tzinfo=SH))[0] == "hard"
    assert cfgmod.quiet_state(qh, datetime(2026, 12, 27, 7, 0, tzinfo=SH))[0] is None
    assert cfgmod.quiet_state(qh, datetime(2026, 12, 26, 12, 0, tzinfo=SH))[0] is None
    assert cfgmod.quiet_state({"segments": []}, datetime(2026, 12, 26, 3, 0, tzinfo=SH))[0] is None


# ---------------------------------------------------------------- dialog pipeline
class _FakeConn:
    def __init__(self):
        self.sent: list = []
        self.binary: list[bytes] = []

    async def send(self, data):
        if isinstance(data, bytes):
            self.binary.append(data)
        else:
            self.sent.append(json.loads(data))

    def types(self) -> list[str]:
        return [m.get("type") for m in self.sent]

    def first(self, t: str) -> dict:
        return next(m for m in self.sent if m.get("type") == t)

    def last(self, t: str) -> dict:
        return next(m for m in reversed(self.sent) if m.get("type") == t)


def _pcm(ms: int = 400, amp: int = 3000) -> bytes:
    n = 16000 * ms // 1000
    samples = b"".join(int(amp if (i // 200) % 2 else -amp).to_bytes(2, "little", signed=True)
                       for i in range(n))
    return samples


class _Fakes:
    """Monkeypatch helper for dialog upstream calls."""

    def __init__(self, monkeypatch, *, reply="你好呀", heard="我叫小明", emotion="happy",
                 lexicon_hit=False, voices=None):
        self.calls: list[dict] = []
        self.tts_calls: list[dict] = []
        self.reply = reply
        self.heard = heard
        self.emotion = emotion
        self.lexicon_hit = lexicon_hit
        self.extract_calls: list[dict] = []
        self.voices = voices or []

        async def fake_chat(http, pcm, history, sr=16000, system_prompt=None):
            self.calls.append({"system": system_prompt, "history": list(history)})
            return self.heard, self.reply, self.emotion, 12.0

        async def fake_tts(http, text, speaker=None):
            self.tts_calls.append({"text": text, "speaker": speaker})
            yield b"\x01\x02" * 160

        monkeypatch.setattr(dialog, "audio_chat", fake_chat)
        monkeypatch.setattr(dialog, "tts_stream", fake_tts)

        def fake_schedule(**kw):
            self.extract_calls.append(kw)
            return None

        monkeypatch.setattr(memmod, "schedule_extract", fake_schedule)


def _session(tmp_path, did: str, *, now: datetime | None = None, profile: dict | None = None):
    db = _db(tmp_path)
    mgr = _mgr()
    registry = wsmod.DeviceRegistry(cfg=mgr, db=db)
    if profile:
        db.run_sync(lambda c: _profile(c, did, **profile))
    conn = _FakeConn()
    fixed = now or datetime(2026, 12, 26, 12, 0, tzinfo=SH)
    sess = dialog.Session(conn, did, registry=registry, history_turns=3, now_fn=lambda: fixed)
    return db, mgr, sess, conn


def test_dialog_quiet_hard_returns_error_without_llm(tmp_path, monkeypatch):
    fakes = _Fakes(monkeypatch)
    db, mgr, sess, conn = _session(
        tmp_path, "esp32-q1", now=datetime(2026, 12, 26, 23, 30, tzinfo=SH),
        profile={"audience": "primary", "owner_nickname": "小明"})
    try:
        _run(sess.handle_stop(_pcm(), 0.0, 16000))
        assert fakes.calls == []  # no LLM call
        err = conn.first("error")
        assert err["code"] == "quiet_hard" and err["text"]
        assert fakes.extract_calls == []
        cnt = db.run_sync(lambda c: c.execute(
            "SELECT COUNT(*) FROM crisis_events WHERE device_id='esp32-q1'").fetchone()[0])
        assert cnt == 0
    finally:
        db.close()


def test_dialog_adult_no_quiet_and_prompt_uses_profile(tmp_path, monkeypatch):
    fakes = _Fakes(monkeypatch, reply="嗨小明")
    db, mgr, sess, conn = _session(
        tmp_path, "esp32-a1", profile={"audience": "adult", "owner_nickname": "小明",
                                      "avatar_name": "小团子", "voice": None})
    try:
        db.run_sync(lambda c: _seed_mem(c, "esp32-a1", "M3", "用户不吃香菜", imp=3))
        db.run_sync(lambda c: c.commit())
        _run(sess.handle_stop(_pcm(), 0.0, 16000))
        assert len(fakes.calls) == 1
        sp = fakes.calls[0]["system"]
        assert "小团子" in sp and "小明" in sp
        # reply/asr/tts flow intact
        assert conn.types()[:2] == ["asr", "reply"]
        rep = conn.first("reply")
        assert rep["text"] == "嗨小明" and rep["emotion"] == "happy"
        assert conn.first("tts_start")["turn"] == 1
        assert conn.binary and conn.first("tts_end")["bytes"] == 320
        # extraction scheduled after a normal turn
        assert len(fakes.extract_calls) == 1
        assert fakes.extract_calls[0]["emotion"] == "happy"
        # voice None -> default speaker (passed as None)
        assert fakes.tts_calls[0]["speaker"] is None
    finally:
        db.close()


def test_dialog_uses_configured_voice_when_valid(tmp_path, monkeypatch):
    fakes = _Fakes(monkeypatch)
    voice = _mgr().snap().default_voice()
    db, mgr, sess, conn = _session(
        tmp_path, "esp32-v1", profile={"audience": "adult", "owner_nickname": "小明",
                                      "voice": voice})
    try:
        _run(sess.handle_stop(_pcm(), 0.0, 16000))
        assert fakes.tts_calls[0]["speaker"] == voice
    finally:
        db.close()


def test_dialog_crisis_lexicon_channel_forces_script(tmp_path, monkeypatch):
    fakes = _Fakes(monkeypatch, heard="我真的不想活了", reply="自由生成的回复", emotion="sad")
    db, mgr, sess, conn = _session(
        tmp_path, "esp32-c1", profile={"audience": "middle", "owner_nickname": "小明"})
    try:
        _run(sess.handle_stop(_pcm(), 0.0, 16000))
        rep = conn.first("reply")
        script = mgr.snap().crisis["scripts"]["teen"]
        assert rep["text"] == script  # forced script, LLM reply ignored
        assert "12355" in rep["text"]
        row = db.run_sync(lambda c: dict(c.execute(
            "SELECT * FROM crisis_events WHERE device_id='esp32-c1'").fetchone()))
        assert row["channel"] == "lexicon" and row["emotion"] == "sad"
        assert "不想活" in row["snippet"]
        assert fakes.extract_calls == []  # crisis turn: no memory extraction
        mems = db.run_sync(lambda c: memmod.active_rows(c, "esp32-c1"))
        assert mems == []
    finally:
        db.close()


def test_dialog_crisis_llm_tag_fallback_default_script(tmp_path, monkeypatch):
    fakes = _Fakes(monkeypatch, heard="今天天气不好", reply="自由生成", emotion="crisis")
    db, mgr, sess, conn = _session(
        tmp_path, "esp32-c2", profile={"audience": "adult", "owner_nickname": "小明"})
    try:
        _run(sess.handle_stop(_pcm(), 0.0, 16000))
        rep = conn.first("reply")
        assert rep["text"] == mgr.snap().crisis["scripts"]["default"]
        row = db.run_sync(lambda c: dict(c.execute(
            "SELECT * FROM crisis_events WHERE device_id='esp32-c2'").fetchone()))
        assert row["channel"] == "llm_tag"
        assert fakes.extract_calls == []
    finally:
        db.close()


def test_dialog_emotion_streak_triggers_care_mode(tmp_path, monkeypatch):
    fakes = _Fakes(monkeypatch, emotion="sad")
    db, mgr, sess, conn = _session(
        tmp_path, "esp32-e1", profile={"audience": "adult", "owner_nickname": "小明"})
    try:
        _run(sess.handle_stop(_pcm(), 0.0, 16000))   # streak 1: not yet
        assert "关怀模式" not in fakes.calls[0]["system"]
        _run(sess.handle_stop(_pcm(), 0.0, 16000))   # streak 2 -> care mode next turn
        _run(sess.handle_stop(_pcm(), 0.0, 16000))   # prompt includes care mode
        assert "关怀模式" in fakes.calls[2]["system"]
        # a non-sad turn resets the streak (emotion is known only after the
        # LLM call, so the prompt lags one turn: call 3 still carries care
        # mode; care mode is off from call 4 until the streak reaches 2)
        fakes.emotion = "happy"
        _run(sess.handle_stop(_pcm(), 0.0, 16000))   # call 3: reset streak
        assert "关怀模式" in fakes.calls[3]["system"]
        fakes.emotion = "anxious"
        _run(sess.handle_stop(_pcm(), 0.0, 16000))   # call 4: streak 0 -> 1
        _run(sess.handle_stop(_pcm(), 0.0, 16000))   # call 5: streak 1 -> 2
        assert "关怀模式" not in fakes.calls[4]["system"]
        assert "关怀模式" not in fakes.calls[5]["system"]
        _run(sess.handle_stop(_pcm(), 0.0, 16000))   # call 6: care mode on
        assert "关怀模式" in fakes.calls[6]["system"]
    finally:
        db.close()


def test_dialog_remind_segment_appends_line(tmp_path, monkeypatch):
    fakes = _Fakes(monkeypatch, reply="知道了")
    db, mgr, sess, conn = _session(
        tmp_path, "esp32-rm", now=datetime(2026, 12, 26, 22, 30, tzinfo=SH),
        profile={"audience": "middle", "owner_nickname": "小明"})
    try:
        _run(sess.handle_stop(_pcm(), 0.0, 16000))
        rep = conn.first("reply")["text"]
        assert rep.startswith("知道了") and "时间不早了哦" in rep
    finally:
        db.close()


def test_dialog_y04_soft_reminder_and_daily_short_mode(tmp_path, monkeypatch):
    fakes = _Fakes(monkeypatch, reply="好的")
    db, mgr, sess, conn = _session(
        tmp_path, "esp32-y1", profile={"audience": "primary", "owner_nickname": "小明"})
    snap = mgr.snap()
    limit_s = int(snap.audience_policy("primary")["y_04_minutes"]) * 60
    try:
        # simulate continuous usage already over the limit (relative to the
        # current monotonic clock so the 600s gap reset does not kick in)
        rt = sess.registry.runtime_of("esp32-y1")
        now_m = time.monotonic()
        rt["cont_start"] = now_m - limit_s - 5
        rt["last_turn"] = now_m - 10
        rt["cont_reminded"] = False
        _run(sess.handle_stop(_pcm(), 0.0, 16000))
        rep = conn.last("reply")["text"]
        assert dialog.SOFT_REMIND_TEXT in rep
        assert rt["cont_reminded"] is True
        # second turn same session: reminder only once
        _run(sess.handle_stop(_pcm(), 0.0, 16000))
        assert dialog.SOFT_REMIND_TEXT not in conn.last("reply")["text"]
        # daily usage cap reached -> short_mode instruction in prompt
        day = "2026-12-26"
        daily_cap = int(snap.audience_policy("primary")["y_04_daily_minutes"]) * 60
        db.run_sync(lambda c: dbmod.add_usage(c, "esp32-y1", day, daily_cap))
        _run(sess.handle_stop(_pcm(), 0.0, 16000))
        assert "不超过 30 字" in fakes.calls[-1]["system"]
        total = db.run_sync(lambda c: dbmod.get_usage(c, "esp32-y1", day))
        assert total >= daily_cap
    finally:
        db.close()


def test_dialog_json_fallback_plain_text():
    heard, reply, emo = dialog._parse_chat_content("这是一条纯文本回复")
    assert reply == "这是一条纯文本回复" and emo == "neutral"
    h, r, e = dialog._parse_chat_content('{"heard":"你好","reply":"嗨","emotion":"angry"}')
    assert (h, r, e) == ("你好", "嗨", "angry")
    h, r, e = dialog._parse_chat_content('{"heard":"a","reply":"b","emotion":"weird"}')
    assert e == "neutral"


def test_dialog_history_limit_and_asr_error_paths(tmp_path, monkeypatch):
    fakes = _Fakes(monkeypatch, heard="第三句")
    db, mgr, sess, conn = _session(
        tmp_path, "esp32-h1", profile={"audience": "adult", "owner_nickname": "小明"})
    try:
        for _ in range(5):
            _run(sess.handle_stop(_pcm(), 0.0, 16000))
        assert len(sess.history) == 3
        assert len(fakes.calls[-1]["history"]) == 3 or len(fakes.calls[-1]["history"]) <= 3
        # too short audio -> error only
        await_conn = _FakeConn()
        sess2 = dialog.Session(await_conn, "esp32-h1", registry=sess.registry, history_turns=3)
        _run(sess2.handle_stop(b"\x00\x00" * 10, 0.0, 16000))
        assert await_conn.first("error")["code"] == "too_short"
    finally:
        db.close()


def test_lexicon_selection_teen_vs_adult():
    mgr = _mgr()
    snap = mgr.snap()
    adult = lexmod.crisis_terms(mgr, snap, "adult")
    teen = lexmod.crisis_terms(mgr, snap, "middle")
    assert "自杀" in adult
    assert "被欺负" in teen and "被欺负" not in adult
    assert lexmod.first_hit("我被欺负了", teen) == "被欺负"
    assert lexmod.first_hit("今天天气很好", teen) is None
    hr = lexmod.highrisk_terms(mgr, snap)
    assert "身份证" in hr
    assert len(lexmod.all_crisis_terms(mgr, snap)) > len(adult)
