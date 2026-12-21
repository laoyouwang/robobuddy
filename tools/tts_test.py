#!/usr/bin/env python3
"""豆包 seed-tts-2.0 TTS 测试（M3）

验证：现有方舟 Agent Plan key 能否直连语音端点 → 16000Hz/16bit PCM。
输出: assets/tts_test.pcm（设备可直接播放）+ assets/tts_test.wav（本机试听）。

用法: python3 tools/tts_test.py [音色ID] [文本]
"""

import base64
import json
import sys
import time
import urllib.request
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SECRETS = json.loads((ROOT / "config" / "secrets.local.json").read_text())

URL = "https://openspeech.bytedance.com/api/v3/plan/tts/unidirectional"
API_KEY = SECRETS["llm"]["api_key"]  # 先用方舟 key 直连验证
DEFAULT_SPEAKER = "zh_male_wennuanahu_uranus_bigtts"  # 温暖阿虎 2.0（用户 2026-12-05 选定）
DEFAULT_TEXT = "主人你好呀，我是你的小泰迪！今天也要开开心心的哦。"


def main():
    speaker = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_SPEAKER
    text = sys.argv[2] if len(sys.argv) > 2 else DEFAULT_TEXT

    payload = {
        "user": {"uid": "robobuddy"},
        "req_params": {
            "text": text,
            "speaker": speaker,
            "audio_params": {"format": "pcm", "sample_rate": 16000},
        },
    }
    req = urllib.request.Request(URL, data=json.dumps(payload).encode(), headers={
        "Content-Type": "application/json",
        "X-Api-Key": API_KEY,
        "X-Api-Resource-Id": "seed-tts-2.0",
        "X-Control-Require-Usage-Tokens-Return": "*",
    })
    print(f"POST {URL}")
    print(f"  speaker={speaker}")
    print(f"  text={text}")

    pcm = bytearray()
    t0 = time.time()
    first_chunk = None
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            print(f"  HTTP {r.status}")
            for line in r:
                line = line.strip()
                if not line:
                    continue
                try:
                    evt = json.loads(line)
                except Exception:
                    print(f"  [非JSON行] {line[:100]}")
                    continue
                name = evt.get("event", "?")
                data = evt.get("data")
                if data:
                    if first_chunk is None:
                        first_chunk = time.time() - t0
                    pcm += base64.b64decode(data)
                    print(f"  [{time.time()-t0:5.2f}s] {name} +{len(data)}B")
                else:
                    extra = {k: v for k, v in evt.items() if k not in ("event",)}
                    print(f"  [{time.time()-t0:5.2f}s] {name} {json.dumps(extra, ensure_ascii=False)[:800]}")
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        sys.exit(f"HTTP {e.code}: {body[:1200]}")

    dt = time.time() - t0
    print(f"\n结果: {len(pcm)} bytes PCM ({len(pcm)/32000:.1f}s 音频), 耗时 {dt:.1f}s, 首音频块 {first_chunk}s")
    if not pcm:
        sys.exit("未收到音频数据")

    out_pcm = ROOT / "assets" / "tts_test.pcm"
    out_pcm.write_bytes(pcm)
    out_wav = out_pcm.with_suffix(".wav")
    with wave.open(str(out_wav), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(bytes(pcm))
    print(f"设备素材: {out_pcm}")
    print(f"本机试听: {out_wav}")


if __name__ == "__main__":
    main()
