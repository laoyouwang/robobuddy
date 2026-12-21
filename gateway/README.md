# RoboBuddy 语音网关

设备 ↔ 网关（WebSocket）↔ 火山方舟（音频理解 chat + seed-tts-2.0 流式）

## 部署位置

- 服务器：`root@150.158.106.241`（上海，CVM，2C 1.7G）
- 代码：`/opt/robobuddy/app/server.py`
- 密钥：`/opt/robobuddy/.env`（chmod 600，不进 git）
- 启动：`/opt/robobuddy/run.sh`（supervisor：`/etc/supervisord.d/robobuddy.ini`）
- 日志：`/opt/robobuddy/logs/gateway.out.log`（supervisor 重定向）、`/opt/robobuddy/logs/turns.jsonl`（逐轮指标）
- 端口：`8787/TCP`（腾讯云防火墙入站已放行，来源 `114.86.79.0/24`）

## 服务管理

```bash
ssh root@150.158.106.241
supervisorctl status robobuddy-gateway
supervisorctl restart robobuddy-gateway
tail -f /opt/robobuddy/logs/gateway.out.log
```

## HTTP 接口（同一端口）

- `GET http://150.158.106.241:8787/health` → `{"ok":true,...}`
- `GET http://150.158.106.241:8787/stats` → 计数器 + 最近 20 轮指标

## WebSocket 协议 v1

连接：`ws://150.158.106.241:8787`

设备 → 网关（文本帧 JSON）：

| type | 载荷 | 说明 |
|---|---|---|
| `hello` | `{"type":"hello","device":"<id>","proto":1}` | 握手，返回 `hello_ok` |
| `start` | `{"type":"start","sr":16000,"fmt":"s16le"}` | 开始一轮录音，清空缓冲 |
| 二进制帧 | 原始 PCM s16le mono 分片（建议 100ms=3200B/帧） | 上行音频 |
| `stop` | `{"type":"stop"}` | 结束录音，触发识别+回复+TTS |
| `abort` | `{"type":"abort"}` | 取消当前轮（打断），返回 `aborted` |
| `ping` | `{"type":"ping"}` | 返回 `pong` |

网关 → 设备：

| type | 载荷 | 说明 |
|---|---|---|
| `hello_ok` | `{"type":"hello_ok","session":"<id>","proto":1,"history_turns":3}` | 握手成功 |
| `started` | `{"type":"started"}` | 已开始收音 |
| `asr` | `{"type":"asr","heard":"主人说的原话"}` | 识别结果 |
| `reply` | `{"type":"reply","text":"小泰迪的回复"}` | 回复文本 |
| `tts_start` | `{"type":"tts_start","sr":16000,"fmt":"s16le","gain":1.6,"turn":N}` | 下面开始是音频帧 |
| 二进制帧 | 原始 PCM s16le mono 分片 | TTS 音频流，设备可直接写功放 |
| `tts_end` | `{"type":"tts_end","bytes":N,"turn":N}` | 本轮音频结束 |
| `error` | `{"type":"error","code":"...","msg":"..."}` | 错误（`too_short`/`llm_failed`/`tts_failed` 等） |
| `pong` | `{"type":"pong","ts":...}` | 心跳应答 |

说明：
- 设备端保留 VAD 断句（省流量）；服务端再做一次 100ms 块级首尾静音裁剪兜底（`TRIM_SIL_RMS=600`，两端保留 200ms）。
- 服务端维护每连接最近 3 轮 `{heard, reply}` 上下文（`HISTORY_TURNS=3`）。
- `tts_start.gain=1.6` 只是提示值：TTS 输出峰值约 57% 满幅，设备播放前建议按 `31000/peak` 归一化（上限 4.0），与旧 Lua 逻辑一致。
- 密钥只在服务端 `.env`，设备不持有任何 API key。

## 测试

```bash
# Mac 上（需 pip install websockets）
python3 gateway/test_client.py ws://150.158.106.241:8787 assets/tts_test.pcm /tmp/reply.pcm
# 输出里带每阶段毫秒：asr / reply / tts_start / tts_end / TOTAL stop->tts_end
```

## 实测性能（2026-12-19，Mac 经公网 16ms RTT；服务器→火山 ark TTFB≈48ms）

| 指标 | 值 |
|---|---|
| 音频理解（ASR+回复） | 1.2–2.9s（首轮偏慢约 2.5–3.4s，后续 1.2–2.0s） |
| TTS 首包 | 0.39–0.46s |
| TTS 整包（含传输） | 0.68–1.37s |
| stop→tts_end 总计 | 1.9–3.4s（多数 ~2.0–2.9s） |
| 单句回复音频 | 2.2–3.2s |

## 已知限制 / 待办

- 当前为 `ws://` 明文（防火墙已限来源 `114.86.79.0/24`）；接入外网多设备前应加 nginx 443 + `https://`/`wss://` 子域。
- 服务端不做流式 ASR（当前音频理解是一次性返回），延迟大头在音频理解（1.2–2.9s）；后续可评估流式方案。
- 无 `GW_TOKEN` 鉴权（默认关闭）；对外暴露前建议在 `.env` 设置 `GW_TOKEN`，设备连接带 `?token=...`。
- 进程为单 worker（asyncio），足够评测阶段；多设备高并发需评估。
