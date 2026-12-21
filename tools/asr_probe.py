#!/usr/bin/env python3
"""方舟「音频理解」探针：验证 chat completions 直接吃音频 → 文本（M4 ASR 备选方案）

链路：/api/plan/v3/chat/completions + input_audio(base64 wav)，与 llm_test 同链路。
若成功，设备端一次调用即完成 ASR+LLM（可要求返回 {heard, reply} JSON）。

用法: python3 tools/asr_probe.py
"""

import base64
import json
import struct
import sys
import urllib.request
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SECRETS = json.loads((ROOT / "config" / "secrets.local.json").read_text())

BASE = "https://ark.cn-beijing.volces.com/api/plan/v3"
KEY = SECRETS["llm"]["api_key"]
PCM = ROOT / "assets" / "tts_test.pcm"  # 温暖阿虎 4.2s "主人你好呀，我是你的小泰迪…"


def api(path: str, payload: dict | None = None):
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(payload).encode() if payload else None,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {KEY}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode(errors="replace"))


def pcm_to_wav(pcm: bytes) -> bytes:
    import io
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(pcm)
    return buf.getvalue()


def main():
    # 阶段 1：模型列表，找音频理解模型
    st, models = api("/models")
    print(f"[1] GET /models → {st}")
    ids = [m.get("id") for m in models.get("data", [])] if st == 200 else []
    print(f"    共 {len(ids)} 个模型")
    audio_ids = [i for i in ids if any(k in i.lower() for k in ("audio", "omni", "voice"))]
    print(f"    音频相关: {audio_ids}")

    candidates = audio_ids or []
    if "doubao-seed-2-1-lite-260915" in ids:
        candidates.insert(0, "doubao-seed-2-1-lite-260915")
    candidates += ["doubao-seed-2-1-lite-260915"]  # 文档示例兜底
    # 去重保序
    seen = set()
    candidates = [c for c in candidates if not (c in seen or seen.add(c))]
    if not candidates:
        sys.exit("无候选模型，请把 /models 列表贴回来")

    # 阶段 2：chat completions + input_audio(base64)
    pcm = PCM.read_bytes()
    wav = pcm_to_wav(pcm)
    b64 = base64.b64encode(wav).decode()
    print(f"[2] 测试音频: {len(pcm)}B PCM → {len(wav)}B WAV → base64 {len(b64)}B")

    for model in candidates:
        print(f"\n--- 尝试 model={model} ---")
        st, resp = api("/chat/completions", {
            "model": model,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "input_audio", "input_audio": {"data": b64, "format": "wav"}},
                    {"type": "text", "text": "请识别这段音频里说的内容，只输出转写文字。"},
                ],
            }],
            "max_tokens": 200,
        })
        if st != 200:
            print(f"    HTTP {st}: {json.dumps(resp, ensure_ascii=False)[:300]}")
            continue
        ch = resp["choices"][0]
        content = ch["message"].get("content") or ""
        print(f"    finish={ch.get('finish_reason')} content={content[:200]}")
        print(f"    usage={json.dumps(resp.get('usage', {}))[:200]}")
        print(">>> 音频理解链路打通 ✅")
        return

    sys.exit("所有候选模型均失败，贴回上面错误信息")


if __name__ == "__main__":
    main()
