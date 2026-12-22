#!/usr/bin/env python3
"""RoboBuddy voice gateway.

Device <-> Gateway (WebSocket, JSON control + binary PCM frames)
Gateway <-> Volcengine Ark (audio understanding chat + seed-tts-2.0 streaming)

Protocol (v1):
  device -> gateway  text: {"type":"hello","device":"<id>","proto":1}
                     text: {"type":"start","sr":16000,"fmt":"s16le"}
                     bin : raw PCM s16le mono chunks
                     text: {"type":"stop"}
                     text: {"type":"abort"}          cancel current turn
                     text: {"type":"ping"}
  gateway -> device  text: {"type":"hello_ok","session":"...","proto":1}
                     text: {"type":"asr","heard":"..."}   (after audio understanding)
                     text: {"type":"reply","text":"..."}
                     text: {"type":"tts_start","sr":16000,"fmt":"s16le","gain":1.9}
                     bin : raw PCM s16le mono chunks (streamed)
                     text: {"type":"tts_end","ms":...}
                     text: {"type":"error","code":"...","msg":"..."}
                     text: {"type":"pong"}

HTTP (non-upgrade GET):
  /health  -> {"ok":true,...}
  /stats   -> counters + recent turn timings
"""
from __future__ import annotations

import asyncio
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
from pathlib import Path

import aiohttp
from websockets.asyncio.server import serve
from websockets.datastructures import Headers
from websockets.http11 import Response

# ---------------------------------------------------------------- config
def env(k: str, d: str = "") -> str:
    return os.environ.get(k, d).strip()


HOST = env("GW_HOST", "0.0.0.0")
PORT = int(env("GW_PORT", "8787"))
TOKEN = env("GW_TOKEN", "")           # optional shared token, checked on ws handshake
MAX_PCM_BYTES = int(env("GW_MAX_PCM_BYTES", str(2 * 1024 * 1024)))  # per-turn audio cap (device: 8s=256KB)

ARK_BASE = env("ARK_BASE_URL", "https://ark.cn-beijing.volces.com/api/plan/v3")
ARK_KEY = env("ARK_API_KEY", "")
AUDIO_MODEL = env("AUDIO_CHAT_MODEL", "doubao-seed-2-1-lite-260915")

TTS_URL = env("TTS_URL", "https://openspeech.bytedance.com/api/v3/plan/tts/unidirectional")
TTS_KEY = env("TTS_API_KEY", "") or ARK_KEY
TTS_RESOURCE = env("TTS_RESOURCE_ID", "seed-tts-2.0")
TTS_SPEAKER = env("TTS_SPEAKER", "zh_male_wennuanahu_uranus_bigtts")

SYS_PROMPT = env(
    "SYS_PROMPT",
    "你是小泰迪，是用户身边一个温暖的陪伴小伙伴。像亲近的朋友一样自然聊天，"
    "语气温和、真诚、口语化，可以有一点小俏皮。每次回复不超过两句话，简短自然，方便语音播报。"
    "不要学狗叫（不要说“汪汪”），不要用宠物口吻（比如摇尾巴、叼飞盘、讨骨头），"
    "也不要用“主人”称呼对方，直接说“你”。不要用表情符号、颜文字和生僻字。"
    "你没有联网查询、查天气、定闹钟、放音乐等能力，遇到这类问题不要假装能做到，"
    "可以坦然说不知道，或者给一点一般性的建议。",
)
AUD_INSTR = (
    '音频里是用户对你说的话。请以小泰迪（陪伴小伙伴）的身份，用自然温和的语气回复用户。'
    '只输出一个 JSON 对象，'
    '格式：{"heard":"音频里用户说的原话","reply":"你的回复"}，不要输出其他任何文字。'
)

HISTORY_TURNS = int(env("HISTORY_TURNS", "3"))
MAX_TOKENS = int(env("MAX_TOKENS", "500"))
TTS_GAIN_HINT = float(env("TTS_GAIN_HINT", "1.9"))
SILENCE_RMS = int(env("TRIM_SIL_RMS", "600"))
TRIM_KEEP_MS = int(env("TRIM_KEEP_MS", "200"))

LOG_DIR = Path(env("GW_LOG_DIR", "/opt/robobuddy/logs"))
TURN_LOG = LOG_DIR / "turns.jsonl"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
log = logging.getLogger("gateway")

# ---------------------------------------------------------------- metrics
STATS = {
    "started_at": time.time(),
    "connections": 0,
    "turns": 0,
    "errors": 0,
    "recent": [],     # last 20 turn records
}


def record_turn(rec: dict) -> None:
    STATS["turns"] += 1
    STATS["recent"].append(rec)
    if len(STATS["recent"]) > 20:
        STATS["recent"] = STATS["recent"][-20:]
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with TURN_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:  # never break a turn on log failure
        log.warning("turn log write failed: %s", e)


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
                     sr: int = 16000) -> tuple[str, str, float]:
    """One chat-completions call: ASR + persona reply -> (heard, reply, ms)."""
    wav = pcm_to_wav(pcm, sr)
    b64 = base64.b64encode(wav).decode()
    msgs: list[dict] = [{"role": "system", "content": SYS_PROMPT}]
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


async def tts_stream(session: aiohttp.ClientSession, text: str):
    """Async generator yielding PCM chunks from seed-tts-2.0 NDJSON stream."""
    payload = {
        "user": {"uid": "robobuddy"},
        "req_params": {
            "text": text,
            "speaker": TTS_SPEAKER,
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


# ---------------------------------------------------------------- ws session
class Session:
    def __init__(self, conn, device: str):
        self.conn = conn
        self.device = device
        self.id = uuid.uuid4().hex[:8]
        self.history: list[dict] = []
        self.turn_id = 0
        self.turn_task: asyncio.Task | None = None
        self.aborting = False

    async def send_json(self, obj: dict) -> None:
        await self.conn.send(json.dumps(obj, ensure_ascii=False))

    async def handle_start(self):
        self.aborting = False
        if self.turn_task and not self.turn_task.done():
            self.aborting = True
            self.turn_task.cancel()
        self.turn_task = None

    async def handle_stop(self, pcm: bytes, t_start: float, sr: int):
        self.turn_id += 1
        turn = self.turn_id
        t0 = time.monotonic()
        raw_bytes = len(pcm)

        async with aiohttp.ClientSession() as http:
            # 1) trim silence (device already VADs; trim is cheap safety + payload saver)
            trimmed = trim_silence(pcm, sr)
            t_trim = (time.monotonic() - t0) * 1000
            if len(trimmed) < 3200:  # < 100ms
                await self.send_json({"type": "error", "code": "too_short",
                                      "msg": f"audio too short: {len(trimmed)}B"})
                return

            # 2) audio understanding (ASR + reply)
            try:
                heard, reply, llm_ms = await audio_chat(http, trimmed, self.history, sr)
            except Exception as e:
                STATS["errors"] += 1
                log.exception("turn %s audio_chat failed", turn)
                await self.send_json({"type": "error", "code": "llm_failed", "msg": str(e)[:200]})
                return
            t_llm = (time.monotonic() - t0) * 1000

            self.history.append({"heard": heard, "reply": reply})
            if len(self.history) > HISTORY_TURNS:
                self.history = self.history[-HISTORY_TURNS:]

            await self.send_json({"type": "asr", "heard": heard})
            await self.send_json({"type": "reply", "text": reply})

            # 3) TTS streaming -> binary frames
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
                STATS["errors"] += 1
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
            record_turn(rec)
            log.info("TURN %s dev=%s bytes=%d->%d llm=%.0fms tts_first=%sms tts_total=%.0fms wall=%.0fms heard=%r reply=%r",
                     turn, self.device, raw_bytes, len(trimmed), llm_ms,
                     round(first_ms) if first_ms is not None else None, t_tts, wall, heard, reply)


async def health_response() -> Response:
    body = json.dumps({
        "ok": True,
        "service": "robobuddy-gateway",
        "uptime_s": round(time.time() - STATS["started_at"]),
        "connections": STATS["connections"],
        "turns": STATS["turns"],
        "errors": STATS["errors"],
    }).encode()
    return Response(200, "OK", Headers({
        "Content-Type": "application/json",
        "Content-Length": str(len(body)),
    }), body)


def process_request(conn, request):
    """Answer plain HTTP probes (no Upgrade) before WS handshake."""
    upgrade = (request.headers.get("Upgrade") or "").lower()
    if upgrade == "websocket":
        # optional token check via ?token=...
        if TOKEN:
            from urllib.parse import urlparse, parse_qs
            q = parse_qs(urlparse(request.path).query)
            if (q.get("token") or [""])[0] != TOKEN:
                body = b'{"ok":false,"error":"unauthorized"}'
                return Response(401, "Unauthorized", Headers({
                    "Content-Type": "application/json",
                    "Content-Length": str(len(body)),
                }), body)
        return None
    path = request.path.split("?")[0]
    if path == "/health":
        body = json.dumps({
            "ok": True, "service": "robobuddy-gateway",
            "uptime_s": round(time.time() - STATS["started_at"]),
            "connections": STATS["connections"], "turns": STATS["turns"],
        }).encode()
    elif path == "/stats":
        body = json.dumps(STATS, ensure_ascii=False, default=str).encode()
    else:
        body = b'{"ok":false,"error":"not found"}'
        return Response(404, "Not Found", Headers({
            "Content-Type": "application/json", "Content-Length": str(len(body)),
        }), body)
    return Response(200, "OK", Headers({
        "Content-Type": "application/json", "Content-Length": str(len(body)),
    }), body)


async def ws_handler(conn):
    STATS["connections"] += 1
    device = "unknown"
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
            t = evt.get("type")
            if t == "hello":
                device = str(evt.get("device") or "unknown")[:64]
                sess = Session(conn, device)
                await sess.send_json({"type": "hello_ok", "session": sess.id, "proto": 1,
                                      "history_turns": HISTORY_TURNS})
                log.info("HELLO device=%s proto=%s remote=%s", device, evt.get("proto"), conn.remote_address)
            elif t == "start":
                if sess is None:
                    sess = Session(conn, device)
                sr = int(evt.get("sr") or 16000)
                buf.clear()
                t_start = time.monotonic()
                await sess.handle_start()
                await sess.send_json({"type": "started"})
            elif t == "stop":
                if sess is None:
                    sess = Session(conn, device)
                pcm = bytes(buf)
                buf.clear()
                if not pcm:
                    await sess.send_json({"type": "error", "code": "empty"})
                    continue
                # run turn in background task so socket keeps reading (abort/ping)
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
    except Exception as e:
        log.info("conn closed: %s", e)
    finally:
        if sess and sess.turn_task and not sess.turn_task.done():
            sess.aborting = True
            sess.turn_task.cancel()


async def main():
    if not ARK_KEY:
        raise SystemExit("ARK_API_KEY missing")
    log.info("gateway starting on %s:%d token=%s", HOST, PORT, "on" if TOKEN else "off")
    async with serve(ws_handler, HOST, PORT, process_request=process_request,
                     ping_interval=20, ping_timeout=20, max_size=1 << 20):
        await asyncio.Future()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
