#!/usr/bin/env python3
"""E2E test client for the RoboBuddy voice gateway.

Sends a PCM/WAV file as one turn over WebSocket and prints timings + reply.
Usage: python3 test_client.py <ws_url> <audio.pcm|audio.wav> [out.pcm]
"""
import asyncio
import json
import sys
import time
import wave
from pathlib import Path

from websockets.asyncio.client import connect

CHUNK = 3200  # 100ms of 16k s16le mono


def load_pcm(path: str) -> bytes:
    p = Path(path)
    data = p.read_bytes()
    if data[:4] == b"RIFF":
        with wave.open(str(p), "rb") as w:
            assert w.getnchannels() == 1 and w.getsampwidth() == 2
            return w.readframes(w.getnframes())
    return data


async def main():
    ws_url, audio = sys.argv[1], sys.argv[2]
    out = Path(sys.argv[3]) if len(sys.argv) > 3 else Path("/tmp/gw_reply.pcm")
    pcm = load_pcm(audio)
    dur = len(pcm) / 32000
    print(f"audio {len(pcm)}B ({dur:.1f}s) -> {ws_url}")

    t0 = time.monotonic()
    reply_pcm = bytearray()
    first_audio = None
    marks = {}

    async with connect(ws_url, max_size=None, open_timeout=10) as ws:
        await ws.send(json.dumps({"type": "hello", "device": "mac-test", "proto": 1}))
        m = json.loads(await ws.recv())
        print("hello:", m)

        await ws.send(json.dumps({"type": "start", "sr": 16000, "fmt": "s16le"}))
        print("start:", await ws.recv())
        t_stream = time.monotonic()
        for i in range(0, len(pcm), CHUNK):
            await ws.send(pcm[i:i + CHUNK])
            await asyncio.sleep(0.01)  # simulate real-time-ish streaming
        marks["upload_ms"] = (time.monotonic() - t_stream) * 1000
        t_stop = time.monotonic()
        await ws.send(json.dumps({"type": "stop"}))

        while True:
            try:
                msg = await asyncio.wait_for(ws.recv(), timeout=30)
            except asyncio.TimeoutError:
                print("TIMEOUT waiting for gateway")
                break
            if isinstance(msg, bytes):
                if first_audio is None:
                    first_audio = (time.monotonic() - t_stop) * 1000
                reply_pcm.extend(msg)
                continue
            evt = json.loads(msg)
            t = evt.get("type")
            elapsed = (time.monotonic() - t_stop) * 1000
            if t == "asr":
                marks["asr_ms"] = elapsed
                print(f"[{elapsed:6.0f}ms] asr    : {evt.get('heard')}")
            elif t == "reply":
                marks["reply_ms"] = elapsed
                print(f"[{elapsed:6.0f}ms] reply  : {evt.get('text')}")
            elif t == "tts_start":
                print(f"[{elapsed:6.0f}ms] tts_start {evt}")
            elif t == "tts_end":
                marks["tts_end_ms"] = elapsed
                print(f"[{elapsed:6.0f}ms] tts_end  bytes={evt.get('bytes')}")
                break
            elif t == "error":
                print(f"[{elapsed:6.0f}ms] ERROR {evt}")
                break
            else:
                print(f"[{elapsed:6.0f}ms] {evt}")

    out.write_bytes(bytes(reply_pcm))
    print(f"\nreply pcm: {len(reply_pcm)}B ({len(reply_pcm)/32000:.2f}s) -> {out}")
    print(f"first_audio_ms={first_audio and round(first_audio)} upload_ms={round(marks['upload_ms'])} "
          f"asr_ms={marks.get('asr_ms') and round(marks['asr_ms'])} "
          f"reply_ms={marks.get('reply_ms') and round(marks['reply_ms'])} "
          f"tts_end_ms={marks.get('tts_end_ms') and round(marks['tts_end_ms'])}")
    print(f"TOTAL stop->tts_end: {round((time.monotonic()-t_stop)*1000)} ms")


if __name__ == "__main__":
    asyncio.run(main())
