"""Upstream calls + voice turn pipeline (ported from gateway/server.py v1).

P0: keeps the v1 voice path byte-for-byte compatible:
  trim_silence -> audio_chat (ASR + reply) -> tts_stream -> binary PCM frames.
P1+ will add emotion parsing / quiet hours / crisis channels / memory hooks
(see doc/07 §5.3), wired in via `dialog.on_stop` hooks.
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

# v1 default prompt (kept for the v1 path until persona.build_prompt replaces it)
SYS_PROMPT_DEFAULT = (
    "你是小泰迪，是用户身边一个温暖的陪伴小伙伴。像亲近的朋友一样自然聊天，"
    "语气温和、真诚、口语化，可以有一点小俏皮。每次回复不超过两句话，简短自然，方便语音播报。"
    "不要学狗叫（不要说“汪汪”），不要用宠物口吻（比如摇尾巴、叼飞盘、讨骨头），"
    "也不要用“主人”称呼对方，直接说“你”。不要用表情符号、颜文字和生僻字。"
    "你没有联网查询、查天气、定闹钟、放音乐等能力，遇到这类问题不要假装能做到，"
    "可以坦然说不知道，或者给一点一般性的建议。"
)
AUD_INSTR = (
    '音频里是用户对你说的话。请以小泰迪（陪伴小伙伴）的身份，用自然温和的语气回复用户。'
    '只输出一个 JSON 对象，'
    '格式：{"heard":"音频里用户说的原话","reply":"你的回复"}，不要输出其他任何文字。'
)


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
async def audio_chat(session: aiohttp.ClientSession, pcm: bytes, history: list[dict],
                     sr: int = 16000, system_prompt: str | None = None) -> tuple[str, str, float]:
    """One chat-completions call: ASR + persona reply -> (heard, reply, ms)."""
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
    content = content.replace("```json", "").replace("```", "").strip()
    s = content.find("{")
    e = content.rfind("}")
    if s < 0 or e <= s:
        raise RuntimeError(f"ark content not json: {content[:200]}")
    obj = json.loads(content[s:e + 1])
    heard = str(obj.get("heard") or "?").strip()
    reply = str(obj.get("reply") or "").strip()
    if not reply:
        raise RuntimeError(f"ark empty reply: {content[:200]}")
    return heard, reply, ms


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
    """Per-connection voice session (v1 history/turn_task, extended in P1+)."""

    def __init__(self, conn, device: str, *, registry=None, dialog_ctx=None,
                 history_turns: int = 3):
        self.conn = conn
        self.device = device
        self.id = uuid.uuid4().hex[:8]
        self.history: list[dict] = []
        self.turn_id = 0
        self.turn_task = None
        self.aborting = False
        self.history_turns = history_turns
        self.registry = registry
        self.dialog_ctx = dialog_ctx  # P1+: persona/memory hooks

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
            from .metrics import record_turn

            record_turn(rec)

    async def handle_stop(self, pcm: bytes, t_start: float, sr: int):
        self.turn_id += 1
        turn = self.turn_id
        t0 = time.monotonic()
        raw_bytes = len(pcm)

        async with aiohttp.ClientSession() as http:
            trimmed = trim_silence(pcm, sr)
            t_trim = (time.monotonic() - t0) * 1000
            if len(trimmed) < 3200:  # < 100ms
                await self.send_json({"type": "error", "code": "too_short",
                                      "msg": f"audio too short: {len(trimmed)}B"})
                return

            try:
                heard, reply, llm_ms = await audio_chat(http, trimmed, self.history, sr)
            except Exception as e:
                self._error("llm_failed", e)
                log.exception("turn %s audio_chat failed", turn)
                await self.send_json({"type": "error", "code": "llm_failed", "msg": str(e)[:200]})
                return
            t_llm = (time.monotonic() - t0) * 1000

            self.history.append({"heard": heard, "reply": reply})
            if len(self.history) > self.history_turns:
                self.history = self.history[-self.history_turns:]

            await self.send_json({"type": "asr", "heard": heard})
            await self.send_json({"type": "reply", "text": reply})

            t_tts0 = time.monotonic()
            first_ms = None
            total = 0
            try:
                await self.send_json({
                    "type": "tts_start", "sr": sr, "fmt": "s16le",
                    "gain": TTS_GAIN_HINT, "turn": turn,
                })
                async for chunk in tts_stream(http, reply):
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

            wall = (time.monotonic() - t0) * 1000
            t_tts = (time.monotonic() - t_tts0) * 1000
            rec = {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "device": self.device, "turn": turn,
                "recv_ms": round((t0 - t_start) * 1000),
                "recv_bytes": raw_bytes,
                "trim_bytes": len(trimmed),
                "trim_ms": round(t_trim),
                "llm_ms": round(llm_ms),
                "tts_first_ms": round(first_ms) if first_ms is not None else None,
                "tts_total_ms": round(t_tts),
                "tts_bytes": total,
                "wall_ms": round(wall),
                "heard": heard, "reply": reply,
            }
            self._record_turn(rec)
            log.info(
                "TURN %s dev=%s bytes=%d->%d llm=%.0fms tts_first=%sms tts_total=%.0fms wall=%.0fms heard=%r reply=%r",
                turn, self.device, raw_bytes, len(trimmed), llm_ms,
                round(first_ms) if first_ms is not None else None, t_tts, wall, heard, reply)

    def _error(self, code: str, exc: Exception) -> None:
        if self.registry is not None:
            self.registry.bump_error()
        else:
            from .metrics import bump_error

            bump_error()
