"""Upstream calls + voice turn pipeline (doc/07 §5.3, 06 §3 / §4 / §11.30 / §11.5).

Turn pipeline in `Session.handle_stop`:
  1. quiet_hours re-check (gateway fallback, 06 11.30): inside a hard segment
     -> error{code:"quiet_hard"} and return (no LLM, no memory, no crisis row)
  2. trim_silence + audio_chat: ASR + persona reply + emotion in one call
     (prompt assembled by persona.py; JSON parse failure degrades to plain text)
  3. crisis double channel (06 11.17):
       a) lexicon hit (teen list for primary/middle) -> forced script
       b) else llm_tag_fallback and emotion == 'crisis' -> fixed script too
     hit -> crisis_events row + notifier placeholder; no memory extraction
  4. emotion -> sad/anxious streak >= 2 -> care mode next turn (PS-02)
  4.5 Y-04 usage (teen only): continuous >= y_04_minutes soft reminder;
      daily usage >= y_04_daily_minutes -> shorter replies instruction
  5. TTS stream with the profile's voice (fallback: default voice)
  6. post-turn: if not crisis -> memory.schedule_extract (fire-and-forget, 11.34)
     remind segment -> remind_line appended to reply

v1 voice protocol stays byte-for-byte compatible (asr/reply/tts_start/tts_end).
"""
from __future__ import annotations

import array
import base64
import io
import json
import logging
import math
import os
import time
import uuid
import wave

import aiohttp

from . import db as dbmod
from . import lexicon as lexmod
from . import memory as memmod
from . import metrics
from . import notifier
from . import persona as personamod
from .config import EMOTIONS, quiet_state

log = logging.getLogger("gateway.dialog")


def env(k: str, d: str = "") -> str:
    return os.environ.get(k, d).strip()


# ---------------------------------------------------------------- upstream cfg
ARK_BASE = env("ARK_BASE_URL", "https://ark.cn-beijing.volces.com/api/plan/v3")
ARK_KEY = env("ARK_API_KEY", "")
AUDIO_MODEL = env("AUDIO_CHAT_MODEL", "doubao-seed-2-1-lite-260915")

TTS_URL = env("TTS_URL", "https://openspeech.bytedance.com/api/v3/plan/tts/unidirectional")
TTS_KEY = env("TTS_API_KEY", "") or ARK_KEY
TTS_RESOURCE = env("TTS_RESOURCE_ID", "seed-tts-2.0")
TTS_SPEAKER = env("TTS_SPEAKER", "zh_male_wennuanahu_uranus_bigtts")

MAX_TOKENS = int(env("MAX_TOKENS", "500"))
TTS_GAIN_HINT = float(env("TTS_GAIN_HINT", "1.9"))
SILENCE_RMS = int(env("TRIM_SIL_RMS", "600"))
TRIM_KEEP_MS = int(env("TRIM_KEEP_MS", "200"))

# v1 default prompt (fallback when persona/config is unavailable, e.g. tests)
SYS_PROMPT_DEFAULT = (
    "你是小泰迪，是用户身边一个温暖的陪伴小伙伴。像亲近的朋友一样自然聊天，"
    "语气温和、真诚、口语化，可以有一点小俏皮。每次回复不超过两句话，简短自然，方便语音播报。"
    "不要学狗叫（不要说“汪汪”），不要用宠物口吻（比如摇尾巴、叼飞盘、讨骨头），"
    "也不要用“主人”称呼对方，直接说“你”。不要用表情符号、颜文字和生僻字。"
    "你没有联网查询、查天气、定闹钟、放音乐等能力，遇到这类问题不要假装能做到，"
    "可以坦然说不知道，或者给一点一般性的建议。"
)
AUD_INSTR = personamod.REPLY_JSON_INSTR

# Y-04 soft reminder text (06 11.5)
SOFT_REMIND_TEXT = "已经聊了一会儿啦，休息一下眼睛吧。"


# ---------------------------------------------------------------- audio utils
def pcm_to_wav(pcm: bytes, sr: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm)
    return buf.getvalue()


def _rms(samples: array.array, start: int, end: int) -> float:
    n = end - start
    if n <= 0:
        return 0.0
    s = 0
    for i in range(start, end):
        v = samples[i]
        s += v * v
    return math.sqrt(s / n)


def trim_silence(pcm: bytes, sr: int = 16000, block_ms: int = 100,
                 sil_rms: int = SILENCE_RMS, keep_ms: int = TRIM_KEEP_MS) -> bytes:
    """Trim leading/trailing silence in 100ms blocks, keeping `keep_ms` margin."""
    n = len(pcm) // 2
    samples = array.array("h")
    samples.frombytes(pcm[: n * 2])
    bs = sr * block_ms // 1000
    blocks = n // bs
    if blocks < 3:
        return pcm[: n * 2]
    voiced = [_rms(samples, i * bs, (i + 1) * bs) >= sil_rms for i in range(blocks)]
    if not any(voiced):
        return pcm[: n * 2]
    first = voiced.index(True)
    last = blocks - 1 - voiced[::-1].index(True)
    keep = max(1, keep_ms // block_ms)
    a = max(0, first - keep)
    b = min(blocks, last + 1 + keep)
    return pcm[a * bs * 2: b * bs * 2]


# ---------------------------------------------------------------- upstream calls
def _parse_chat_content(content: str) -> tuple[str, str, str]:
    """Extract (heard, reply, emotion) from the LLM content.

    Non-JSON / missing fields -> plain-text fallback with emotion='neutral'
    (doc/07 §5.3 step 2, never breaks the turn).
    """
    text = (content or "").replace("```json", "").replace("```", "").strip()
    obj = None
    s, e = text.find("{"), text.rfind("}")
    if s >= 0 and e > s:
        try:
            parsed = json.loads(text[s:e + 1])
            if isinstance(parsed, dict):
                obj = parsed
        except json.JSONDecodeError:
            obj = None
    if obj is not None and str(obj.get("reply") or "").strip():
        heard = str(obj.get("heard") or "?").strip() or "?"
        reply = str(obj.get("reply") or "").strip()
        emo = str(obj.get("emotion") or "neutral").strip().lower()
        if emo not in EMOTIONS:
            emo = "neutral"
        return heard, reply, emo
    if text and obj is None:
        # plain text fallback: use the whole content as the reply
        return "?", text[:500], "neutral"
    raise RuntimeError(f"ark content has no reply: {text[:200]}")


async def audio_chat(session: aiohttp.ClientSession, pcm: bytes, history: list[dict],
                     sr: int = 16000, system_prompt: str | None = None) -> tuple[str, str, str, float]:
    """One chat-completions call: ASR + persona reply + emotion -> (heard, reply, emotion, ms)."""
    wav = pcm_to_wav(pcm, sr)
    b64 = base64.b64encode(wav).decode()
    msgs: list[dict] = [{"role": "system", "content": system_prompt or SYS_PROMPT_DEFAULT}]
    for h in history:
        msgs.append({"role": "user", "content": h["heard"]})
        msgs.append({"role": "assistant", "content": h["reply"]})
    msgs.append({
        "role": "user",
        "content": [
            {"type": "input_audio", "input_audio": {"data": b64, "format": "wav"}},
            {"type": "text", "text": AUD_INSTR},
        ],
    })
    payload = {
        "model": AUDIO_MODEL,
        "messages": msgs,
        "max_tokens": MAX_TOKENS,
        "thinking": {"type": "disabled"},
    }
    headers = {"Authorization": f"Bearer {ARK_KEY}", "Content-Type": "application/json"}
    t0 = time.monotonic()
    async with session.post(f"{ARK_BASE}/chat/completions", json=payload,
                            headers=headers, timeout=aiohttp.ClientTimeout(total=60)) as r:
        body = await r.text()
        status = r.status
    ms = (time.monotonic() - t0) * 1000
    if status != 200:
        raise RuntimeError(f"ark http {status}: {body[:300]}")
    resp = json.loads(body)
    content = (resp.get("choices") or [{}])[0].get("message", {}).get("content") or ""
    heard, reply, emotion = _parse_chat_content(content)
    if not reply:
        raise RuntimeError(f"ark empty reply: {content[:200]}")
    return heard, reply, emotion, ms


async def tts_stream(session: aiohttp.ClientSession, text: str, speaker: str | None = None):
    """Async generator yielding PCM chunks from seed-tts-2.0 NDJSON stream."""
    payload = {
        "user": {"uid": "robobuddy"},
        "req_params": {
            "text": text,
            "speaker": speaker or TTS_SPEAKER,
            "audio_params": {"format": "pcm", "sample_rate": 16000},
        },
    }
    headers = {
        "Content-Type": "application/json",
        "X-Api-Key": TTS_KEY,
        "X-Api-Resource-Id": TTS_RESOURCE,
        "X-Control-Require-Usage-Tokens-Return": "*",
    }
    async with session.post(TTS_URL, json=payload, headers=headers,
                            timeout=aiohttp.ClientTimeout(total=60)) as r:
        if r.status != 200:
            body = await r.text()
            raise RuntimeError(f"tts http {r.status}: {body[:300]}")
        async for raw in r.content:
            line = raw.strip()
            if not line:
                continue
            try:
                evt = json.loads(line)
            except Exception:
                continue
            data = evt.get("data")
            if data:
                yield base64.b64decode(data)
            else:
                code = evt.get("code")
                if code is not None and int(code) != 20000000 and evt.get("message"):
                    log.warning("tts event: %s", json.dumps(evt, ensure_ascii=False)[:300])


# ---------------------------------------------------------------- turn session
class Session:
    """Per-connection voice session (v1 history/turn_task + P3 dialog pipeline)."""

    def __init__(self, conn, device: str, *, registry=None, cfg=None, db=None,
                 history_turns: int = 3, now_fn=None):
        self.conn = conn
        self.device = device
        self.id = uuid.uuid4().hex[:8]
        self.history: list[dict] = []
        self.turn_id = 0
        self.turn_task = None
        self.aborting = False
        self.history_turns = history_turns
        self.registry = registry
        self.dialog_ctx = None
        self._cfg = cfg if cfg is not None else getattr(registry, "cfg", None)
        self._db = db if db is not None else getattr(registry, "db", None)
        self._now_fn = now_fn  # tests override the Shanghai clock

    # -- wiring helpers ---------------------------------------------------
    @property
    def cfg(self):
        return self._cfg

    @property
    def db(self):
        return self._db

    def _snap(self):
        cfg = self.cfg
        if cfg is None or not cfg.loaded():
            return None
        return cfg.snap()

    def _now(self):
        if self._now_fn is not None:
            return self._now_fn()
        return dbmod.now_shanghai()

    def _runtime(self) -> dict:
        """Per-device in-memory turn state (streaks / Y-04 continuous timer)."""
        reg = self.registry
        if reg is not None and hasattr(reg, "runtime_of"):
            return reg.runtime_of(self.device)
        return _fallback_runtime(self.device)

    async def send_json(self, obj: dict) -> None:
        await self.conn.send(json.dumps(obj, ensure_ascii=False))

    async def handle_start(self):
        self.aborting = False
        if self.turn_task and not self.turn_task.done():
            self.aborting = True
            self.turn_task.cancel()
        self.turn_task = None

    def _record_turn(self, rec: dict) -> None:
        if self.registry is not None:
            self.registry.record_turn(rec)
        else:
            metrics.record_turn(rec)

    # -- DB helpers (run on the single DB thread) -------------------------
    def _load_turn_ctx(self, conn, did: str, day: str) -> dict:
        dev = dbmod.get_device(conn, did)
        prof = dbmod.ensure_profile(conn, did)
        rows = memmod.active_rows(conn, did)
        usage = dbmod.get_usage(conn, did, day)
        return {"dev": dev, "prof": prof, "rows": rows, "usage": usage}

    def _add_usage(self, conn, did: str, day: str, seconds: int) -> int:
        return dbmod.add_usage(conn, did, day, seconds)

    def _save_crisis(self, conn, did: str, channel: str, snippet: str, emotion: str) -> int:
        cur = conn.execute(
            "INSERT INTO crisis_events(device_id, channel, snippet, emotion, created_at)"
            " VALUES(?,?,?,?,?)",
            (did, channel, snippet[:80], emotion, dbmod.now_utc()),
        )
        conn.commit()
        return int(cur.lastrowid)

    # -- turn -----------------------------------------------------------------
    async def handle_stop(self, pcm: bytes, t_start: float, sr: int):
        self.turn_id += 1
        turn = self.turn_id
        t0 = time.monotonic()
        raw_bytes = len(pcm)
        snap = self._snap()
        db = self.db
        did = self.device

        # ---- 1) quiet hours re-check (gateway fallback, 06 11.30) ----------
        prof = None
        rows: list[dict] = []
        usage_today = 0
        if snap is not None and db is not None:
            now_sh = self._now()
            day = now_sh.strftime("%Y-%m-%d")
            ctx = await db.run(lambda c: self._load_turn_ctx(c, did, day))
            prof = ctx["prof"]
            rows = ctx["rows"]
            usage_today = ctx["usage"]
            audience = str(prof.get("audience") or "adult")
            seg_mode, qh = quiet_state(snap.quiet_hours_for(audience), now_sh)
            if seg_mode == "hard":
                hint = qh.get("hint") or "该睡觉啦"
                log.info("turn quiet_hard dev=%s audience=%s", did, audience)
                await self.send_json({"type": "error", "code": "quiet_hard",
                                      "msg": hint, "text": hint})
                return
        else:
            audience = "adult"
            seg_mode = None
            qh = {}

        policy = (snap.audience_policy(audience) if snap is not None else {}) or {}
        teen = bool(policy.get("teen"))
        rt = self._runtime()

        async with aiohttp.ClientSession() as http:
            trimmed = trim_silence(pcm, sr)
            t_trim = (time.monotonic() - t0) * 1000
            if len(trimmed) < 3200:  # < 100ms
                await self.send_json({"type": "error", "code": "too_short",
                                      "msg": f"audio too short: {len(trimmed)}B"})
                return

            # ---- prompt: persona layers + recalled memory + care/short -----
            care_mode = int(rt.get("stress", 0)) >= 2
            short_mode = False
            if teen:
                daily_cap = int(policy.get("y_04_daily_minutes", 120)) * 60
                short_mode = usage_today >= daily_cap
            query = self.history[-1]["heard"] if self.history else ""
            mems = memmod.recall(rows, snap, query=query) if snap is not None else []
            system_prompt = None
            if snap is not None and prof is not None:
                system_prompt = personamod.assemble_prompt(
                    snap, prof, mems, care_mode=care_mode, short_mode=short_mode,
                    audience=audience,
                )

            try:
                heard, reply, emotion, llm_ms = await audio_chat(
                    http, trimmed, self.history, sr, system_prompt=system_prompt)
            except Exception as e:
                self._error("llm_failed", e)
                log.exception("turn %s audio_chat failed", turn)
                await self.send_json({"type": "error", "code": "llm_failed", "msg": str(e)[:200]})
                return
            t_llm = (time.monotonic() - t0) * 1000

            # ---- 2) crisis double channel (06 11.17) -----------------------
            crisis = False
            crisis_channel = ""
            if snap is not None:
                scripts = (snap.crisis or {}).get("scripts") or {}
                term = lexmod.first_hit(heard, lexmod.crisis_terms(self.cfg, snap, audience))
                if term is not None:
                    crisis, crisis_channel = True, "lexicon"
                elif (snap.crisis or {}).get("llm_tag_fallback", True) and emotion == "crisis":
                    crisis, crisis_channel = True, "llm_tag"
                if crisis:
                    reply = scripts.get("teen" if teen else "default") or scripts.get("default") or reply

            # ---- 3) emotion -> care streak (PS-02) -------------------------
            if emotion in ("sad", "anxious"):
                rt["stress"] = int(rt.get("stress", 0)) + 1
            else:
                rt["stress"] = 0

            # ---- 4) Y-04 usage & soft reminder (teen only) -----------------
            now_mono = time.monotonic()
            soft_remind = False
            if teen and not crisis:
                cont_start = rt.get("cont_start")
                last_turn = rt.get("last_turn")
                if cont_start is None or last_turn is None or now_mono - last_turn > 600:
                    cont_start = now_mono
                    rt["cont_reminded"] = False
                cont = now_mono - cont_start
                cont_limit = int(policy.get("y_04_minutes", 30)) * 60
                if cont >= cont_limit and not rt.get("cont_reminded"):
                    rt["cont_reminded"] = True
                    soft_remind = True
                rt["cont_start"] = cont_start
                rt["last_turn"] = now_mono

            # ---- reply decorations (remind segment / soft reminder) --------
            if not crisis:
                if seg_mode == "remind":
                    rl = (qh.get("remind_line") or "").strip()
                    if rl:
                        reply = f"{reply} {rl}"
                if soft_remind:
                    reply = f"{reply} {SOFT_REMIND_TEXT}"

            self.history.append({"heard": heard, "reply": reply})
            if len(self.history) > self.history_turns:
                self.history = self.history[-self.history_turns:]

            await self.send_json({"type": "asr", "heard": heard})
            await self.send_json({"type": "reply", "text": reply, "emotion": emotion})

            # ---- 5) TTS with the profile voice ------------------------------
            speaker = None
            if snap is not None and prof is not None:
                v = prof.get("voice")
                if v and snap.voice_by_id(v):
                    speaker = v
            t_tts0 = time.monotonic()
            first_ms = None
            total = 0
            try:
                await self.send_json({
                    "type": "tts_start", "sr": sr, "fmt": "s16le",
                    "gain": TTS_GAIN_HINT, "turn": turn,
                })
                async for chunk in tts_stream(http, reply, speaker=speaker):
                    if self.aborting:
                        break
                    if first_ms is None:
                        first_ms = (time.monotonic() - t_tts0) * 1000
                    total += len(chunk)
                    await self.conn.send(chunk)
                await self.send_json({"type": "tts_end", "bytes": total, "turn": turn})
            except Exception as e:
                self._error("tts_failed", e)
                log.exception("turn %s tts failed", turn)
                await self.send_json({"type": "error", "code": "tts_failed", "msg": str(e)[:200]})
                return

            # ---- 6) post-turn bookkeeping (DB + memory extraction) ----------
            if db is not None:
                try:
                    if crisis:
                        eid = await db.run(lambda c: self._save_crisis(
                            c, did, crisis_channel, heard, emotion))
                        notifier.enqueue(did, eid, crisis_channel)
                    if teen and not crisis:
                        dur = int(max(0.0, min(300.0, now_mono - t_start))) if t_start > 0 else 0
                        await db.run(lambda c: self._add_usage(
                            c, did, self._now().strftime("%Y-%m-%d"), dur))
                    if not crisis:
                        memmod.schedule_extract(
                            db=db, cfg=self.cfg, device_id=did, heard=heard,
                            reply=reply, emotion=emotion, audience=audience,
                        )
                except Exception:  # noqa: BLE001 - bookkeeping must never fail a turn
                    log.exception("turn %s post-turn bookkeeping failed", turn)

            wall = (time.monotonic() - t0) * 1000
            t_tts = (time.monotonic() - t_tts0) * 1000
            rec = {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "device": did, "turn": turn,
                "recv_ms": round((t0 - t_start) * 1000),
                "recv_bytes": raw_bytes,
                "trim_bytes": len(trimmed),
                "trim_ms": round(t_trim),
                "llm_ms": round(llm_ms),
                "tts_first_ms": round(first_ms) if first_ms is not None else None,
                "tts_total_ms": round(t_tts),
                "tts_bytes": total,
                "wall_ms": round(wall),
                "emotion": emotion,
                "crisis": crisis,
            }
            if crisis:
                # 06 §10 / 07 §10: crisis turns never log the utterance text
                rec["reply"] = "[crisis-script]"
            else:
                rec["heard"] = heard[:80]
                rec["reply"] = reply[:80]
            self._record_turn(rec)
            if crisis:
                log.info("TURN %s dev=%s CRISIS channel=%s emotion=%s wall=%.0fms",
                         turn, did, crisis_channel, emotion, wall)
            else:
                log.info(
                    "TURN %s dev=%s bytes=%d->%d llm=%.0fms tts_first=%sms tts_total=%.0fms "
                    "wall=%.0fms emotion=%s heard=%r reply=%r",
                    turn, did, raw_bytes, len(trimmed), llm_ms,
                    round(first_ms) if first_ms is not None else None, t_tts, wall,
                    emotion, heard[:80], reply[:80])

    def _error(self, code: str, exc: Exception) -> None:
        if self.registry is not None:
            self.registry.bump_error()
        else:
            metrics.bump_error()


# fallback runtime state for sessions without a registry (direct unit use)
_RT_FALLBACK: dict[str, dict] = {}


def _fallback_runtime(device_id: str) -> dict:
    st = _RT_FALLBACK.get(device_id)
    if st is None:
        st = _RT_FALLBACK[device_id] = {}
    return st
