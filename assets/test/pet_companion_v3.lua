-- pet_companion.lua v3 -- 对话宠物
-- v2 基础（待机眨眼 / 嘴动 / pcall 容错 / KEEP_ALIVE）；v3.2 去掉定时播报
-- + 触摸发起对话：VAD 录音 -> 音频理解 LLM（ASR+回复一体）-> TTS 播报
-- 部署：经 Mac 8077 下载到 /nand/pet_companion_v3.lua，由 bootstrap load 后运行
-- 注意：API Key 不入库，部署前请把下方 YOUR_ARK_API_KEY 替换为本地密钥（见 config/secrets.local.json / 网关 .env）
local storage    = require("storage")
local json       = require("json")
local display    = require("display")
local image      = require("image")
local audio      = require("audio")
local delay      = require("delay")
local system     = require("system")
local capability = require("capability")

local PET_DIR   = "/nand/pet"
local BASE_IMG  = PET_DIR .. "/cartoon_teddy_v2.jpg"
local SMILE_IMG = PET_DIR .. "/cartoon_teddy_smile.jpg"
local MOUTH_IMG = PET_DIR .. "/cartoon_teddy_mouth_open.jpg"
local SAY_JSON  = PET_DIR .. "/say.jsonl"

local TTS_URL = "https://openspeech.bytedance.com/api/v3/plan/tts/unidirectional"
local TTS_HEADERS = {
    ["Content-Type"] = "application/json",
    ["X-Api-Key"] = "YOUR_ARK_API_KEY",
    ["X-Api-Resource-Id"] = "seed-tts-2.0",
}
local TTS_SPEAKER = "zh_male_wennuanahu_uranus_bigtts"

local LLM_URL = "https://ark.cn-beijing.volces.com/api/plan/v3/chat/completions"
local LLM_HEADERS = {
    ["Authorization"] = "Bearer YOUR_ARK_API_KEY",
    ["Content-Type"]  = "application/json",
}
local LLM_MODEL  = "doubao-seed-2-1-lite-260915"
local SYS_PROMPT = "你是小泰迪，一只可爱的机器宠物，说话简短活泼，每次回复不超过两句话。"
local AUD_INSTR  = '音频里是主人说的话。请以小泰迪的身份回复主人。只输出一个 JSON 对象，格式：{"heard":"音频里主人说的原话","reply":"小泰迪的回复"}，不要输出其他任何文字。'

-- VAD 参数
local VAD_CHUNK       = 3200   -- 100ms @16kHz/16bit/mono
local VAD_POP_SKIP    = 4      -- 触摸后跳过前 4 块（400ms），避开拍击爆音及其衰减尾
local VAD_FLOOR_CHUNKS = 8     -- 底噪校准块数（取最小值，抗残留噪声）
local VAD_START_RMS   = 900    -- 开口阈值下限（自适应按底噪 3 倍抬高）
local VAD_SIL_RMS     = 600    -- 静音阈值下限（自适应按底噪 2 倍抬高）
local VAD_PREROLL     = 3      -- 预滚 3 块 = 0.3s
local VAD_WAIT_MS     = 6000   -- 触摸后等待开口的最长时间（含跳爆音+校准约 1.2s）
local VAD_TRAIL_MS    = 1200   -- 结束静音时长
local VAD_MAX_MS      = 8000   -- 最长录音
local VAD_MIN_BYTES   = 16000  -- 有效语音下限 0.5s

math.randomseed(system.millis() % 2147483647)
print("COMPANION_START v3.3 vad=adaptive trim=on")

-- ---------- assets ----------
for _, p in ipairs({ BASE_IMG, SMILE_IMG, MOUTH_IMG }) do
    assert(storage.exists(p), "missing asset " .. p)
end
print("ASSET_OK base/smile/mouth")

-- ---------- base64 ----------
local A64 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
local D64, E64 = {}, {}
for i = 1, #A64 do D64[A64:byte(i)] = i - 1 end
for i = 0, 63 do E64[i] = A64:sub(i + 1, i + 1) end

local function b64decode(s)
    s = s:gsub("[^%w%+%/]", "")
    local n = #s
    local out = {}
    local i = 1
    while i + 3 <= n do
        local a, b, c, d = D64[s:byte(i)], D64[s:byte(i+1)], D64[s:byte(i+2)], D64[s:byte(i+3)]
        if not (a and b and c and d) then error("b64 invalid at " .. i) end
        local v = a * 262144 + b * 4096 + c * 64 + d
        out[#out + 1] = string.char((v >> 16) & 0xFF, (v >> 8) & 0xFF, v & 0xFF)
        i = i + 4
    end
    local r = n - i + 1
    if r == 2 then
        local a, b = D64[s:byte(i)], D64[s:byte(i+1)]
        if not (a and b) then error("b64 tail invalid") end
        out[#out + 1] = string.char(((a * 64 + b) >> 4) & 0xFF)
    elseif r == 3 then
        local a, b, c = D64[s:byte(i)], D64[s:byte(i+1)], D64[s:byte(i+2)]
        if not (a and b and c) then error("b64 tail invalid") end
        local v = a * 4096 + b * 64 + c
        out[#out + 1] = string.char((v >> 10) & 0xFF, (v >> 2) & 0xFF)
    end
    return table.concat(out)
end

local function b64encode(s)
    local out = {}
    local i = 1
    local n = #s
    while i + 3 <= n do
        local b1, b2, b3 = s:byte(i, i + 2)
        local v = b1 * 65536 + b2 * 256 + b3
        out[#out + 1] = E64[(v >> 18) & 63] .. E64[(v >> 12) & 63] .. E64[(v >> 6) & 63] .. E64[v & 63]
        i = i + 3
    end
    local r = n - i + 1
    if r == 1 then
        local b1 = s:byte(i)
        out[#out + 1] = E64[(b1 >> 2) & 63] .. E64[(b1 * 16) & 63] .. "=="
    elseif r == 2 then
        local b1, b2 = s:byte(i, i + 1)
        local v = b1 * 256 + b2
        out[#out + 1] = E64[(v >> 10) & 63] .. E64[(v >> 4) & 63] .. E64[(v * 4) & 63] .. "="
    end
    return table.concat(out)
end

-- ---------- WAV 打包（44 字节标准头） ----------
local function wav_wrap(pcm, rate, ch, bits)
    local data_len  = #pcm
    local align     = ch * bits // 8
    local byte_rate = rate * align
    local hdr = "RIFF" .. string.pack("<I4", 36 + data_len) .. "WAVE"
        .. "fmt " .. string.pack("<I4", 16)
        .. string.pack("<HHIIHH", 1, ch, rate, byte_rate, align, bits)
        .. "data" .. string.pack("<I4", data_len)
    return hdr .. pcm
end

-- ---------- 文件删除（尽力而为） ----------
local function remove_file(p)
    local names = { "remove", "remove_file", "unlink", "delete" }
    for _, n in ipairs(names) do
        if type(storage[n]) == "function" then
            local ok = pcall(storage[n], p)
            if ok and not storage.exists(p) then return true, n end
        end
    end
    return false, "no_rm_api"
end

-- ---------- TTS 合成：文本 -> PCM（复用 v2 已验证链路） ----------
local function json_escape(s)
    return (s:gsub("\\", "\\\\"):gsub('"', '\\"'))
end

local function synthesize(text)
    local body = '{"user":{"uid":"robobuddy"},"req_params":{"text":"' .. json_escape(text) ..
        '","speaker":"' .. TTS_SPEAKER ..
        '","audio_params":{"format":"pcm","sample_rate":16000}}}'
    local t0 = system.millis()
    -- 注意：capability.call 返回 (rok, result, err)，pcall 再前置一个 ok，共四值
    local okc, rok, out, err = pcall(capability.call, "http_request", {
        url = TTS_URL,
        method = "POST",
        headers = TTS_HEADERS,
        body = body,
        timeout_ms = 30000,
        save_path = SAY_JSON,
        max_file_bytes = 4194304,
    }, { source_cap = "pet_companion_v3", max_output_bytes = 8192 })
    if not okc then print("TTS_FAIL pcall_error=" .. tostring(rok)) return nil end
    if not rok then print("TTS_FAIL http_call=" .. tostring(out) .. " detail=" .. tostring(err)) return nil end
    local status = tostring(out):match("HTTP%s+(%d+)") or "?"
    print("TTS_STATUS " .. status)
    print(string.format("TTS_MS %d", system.millis() - t0)) -- 定位 TTS 是延迟大头还是传输
    if status ~= "200" then return nil end
    if not storage.exists(SAY_JSON) then print("TTS_FAIL no_response_file") return nil end

    local raw = assert(storage.read_file(SAY_JSON))
    local chunks, last_code = {}, nil
    for line in raw:gmatch("[^\r\n]+") do
        local okj, obj = pcall(json.decode, line)
        if okj and type(obj) == "table" then
            if obj.code ~= nil then last_code = obj.code end
            if type(obj.data) == "string" and #obj.data > 0 then
                local okd, bin = pcall(b64decode, obj.data)
                if okd and #bin > 0 then chunks[#chunks + 1] = bin end
            end
        end
    end
    raw = nil
    collectgarbage("collect")

    local nblocks = #chunks
    local code_num = tonumber(last_code)
    local code_ok = (code_num ~= nil and math.floor(code_num) == 20000000)
    local pcm = table.concat(chunks)
    chunks = nil
    collectgarbage("collect")

    if #pcm == 0 or not code_ok then
        print(string.format("TTS_FAIL parse blocks=%d bytes=%d last_code=%s", nblocks, #pcm, tostring(last_code)))
        return nil
    end
    return pcm
end

-- ---------- 音量归一化（复用 v2 已验证逻辑） ----------
local function normalize(pcm)
    local peak = 0
    for i = 1, #pcm - 1, 2 do
        local v = string.unpack("<i2", pcm, i)
        local a = v < 0 and -v or v
        if a > peak then peak = a end
    end
    local gain = 4.0
    if peak > 0 then
        local g = 31000 / peak
        if g < 4.0 then gain = g end
    end
    if gain ~= 1.0 then
        local scaled = {}
        local i = 1
        while i < #pcm do
            local v = string.unpack("<i2", pcm, i)
            local sv = math.floor(v * gain + 0.5)
            if sv > 32000 then sv = 32000 elseif sv < -32000 then sv = -32000 end
            scaled[#scaled + 1] = string.pack("<i2", sv)
            i = i + 2
        end
        pcm = table.concat(scaled)
        scaled = nil
        collectgarbage("collect")
    end
    return pcm, gain, peak
end

-- ---------- 图片与屏幕 ----------
local base_f  = assert(image.load_file(BASE_IMG))
local smile_f = assert(image.load_file(SMILE_IMG))
local mouth_f = assert(image.load_file(MOUTH_IMG))
local base  = assert(image.convert(base_f,  image.RGB565))
local smile = assert(image.convert(smile_f, image.RGB565))
local mouth = assert(image.convert(mouth_f, image.RGB565))
base_f, smile_f, mouth_f = nil, nil, nil
collectgarbage("collect")
print("IMAGES_LOADED 480x480")

local screen = assert(display.open())
local has_touch = screen:info().touch_available
print("TOUCH_AVAILABLE " .. tostring(has_touch))

local function draw(frame)
    screen:begin({ clear = 0xFF000000 })
    screen:image(0, 0, frame, { mode = "contain", width = 480, height = 480 })
    screen:present()
end
draw(base)
print("BASE_PRESENTED")

-- ---------- 播放：分块 + 嘴动（复用 v2） ----------
local speaking = false
local function play_pcm(pcm)
    local out = assert(audio.open_output())
    local fi = out:info()
    assert(out:set_volume(100))
    local bytes_per_ms = fi.sample_rate * fi.bytes_per_frame / 1000
    local CHUNK = 8000 -- ~0.25s
    local t0 = system.millis()
    local pos, flip = 1, 0
    while pos <= #pcm do
        local chunk = pcm:sub(pos, pos + CHUNK - 1)
        local w = out:write(chunk)
        if not w then print("WRITE_ERR chunk " .. flip + 1) break end
        flip = flip + 1
        local last = (pos + CHUNK > #pcm)
        if last then
            draw(base)
        else
            draw(flip % 2 == 1 and mouth or base)
        end
        pos = pos + CHUNK
        local target = (pos - 1) / bytes_per_ms - 50
        local wait = target - (system.millis() - t0)
        if wait > 0 then delay.delay_ms(math.floor(wait)) end
    end
    local el = system.millis() - t0
    out:close()
    return el, flip
end

-- ---------- VAD 录音 ----------
-- 修正版：跳过触摸爆音 -> 自适应底噪校准（取最小值）-> 连续 2 块超阈值才算开口
local function record_with_vad()
    local input, ierr = audio.open_input({ sample_rate = 16000, channels = 1, bits = 16 })
    if not input then
        print("OPEN_INPUT_FAIL " .. tostring(ierr))
        return nil, "open_fail"
    end
    local pre, parts = {}, nil
    local speech_rms = {} -- 逐块 RMS（用于结束后头尾裁剪）
    local started, calibrated = false, false
    local sil_ms, total_ms = 0, 0
    local peak_all, nan_cnt = 0, 0
    local skip_left = VAD_POP_SKIP
    local floor_min, floor_n = nil, 0
    local floor = 300
    local start_thr, sil_thr = VAD_START_RMS, VAD_SIL_RMS
    local start_hits = 0

    while true do
        local chunk, rerr = input:read(VAD_CHUNK)
        if not chunk then
            print("READ_FAIL " .. tostring(rerr))
            break
        end
        local sum2, n = 0, 0
        for i = 1, #chunk - 1, 2 do
            local v = string.unpack("<i2", chunk, i)
            sum2 = sum2 + v * v
            n = n + 1
            local a = v < 0 and -v or v
            if a > peak_all then peak_all = a end
        end
        local rms = (n > 0) and math.sqrt(sum2 / n) or 0
        local nan_flag = rms ~= rms
        if nan_flag then rms = 0; nan_cnt = nan_cnt + 1 end -- NaN 防御（该块不参与底噪采样）
        total_ms = total_ms + 100

        if not started then
            pre[#pre + 1] = chunk
            if #pre > VAD_PREROLL then table.remove(pre, 1) end
        end

        if skip_left > 0 then
            skip_left = skip_left - 1 -- 爆音期：不计底噪、不判开口
        elseif not calibrated then
            if not nan_flag then -- NaN 块 rms=0 会把底噪拉成 0，必须排除
                floor_min = (floor_min == nil or rms < floor_min) and rms or floor_min
            end
            floor_n = floor_n + 1
            if rms > VAD_START_RMS then
                start_hits = start_hits + 1
            else
                start_hits = 0
            end
            if start_hits >= 2 then
                -- 校准期间就开口：用保底阈值直接开始
                floor = floor_min or 300
                calibrated = true
                started = true
                parts = { table.concat(pre) }
                print(string.format("VAD_SPEECH early rms=%.0f at_ms=%d thr=%.0f", rms, total_ms, start_thr))
            elseif floor_n >= VAD_FLOOR_CHUNKS then
                floor = floor_min or 300
                start_thr = math.max(VAD_START_RMS, floor * 3)
                sil_thr = math.max(VAD_SIL_RMS, floor * 2)
                calibrated = true
                print(string.format("VAD_CAL floor=%.0f start=%.0f sil=%.0f", floor, start_thr, sil_thr))
            end
        elseif not started then
            if rms > start_thr then
                start_hits = start_hits + 1
                if start_hits >= 2 then
                    started = true
                    parts = { table.concat(pre) }
                    print(string.format("VAD_SPEECH rms=%.0f at_ms=%d", rms, total_ms))
                end
            else
                start_hits = 0
            end
            if not started and total_ms >= VAD_WAIT_MS then
                input:close()
                print(string.format("VAD_TIMEOUT silence %dms floor=%.0f peak=%d", VAD_WAIT_MS, floor, peak_all))
                return nil, "silence"
            end
        else
            parts[#parts + 1] = chunk
            speech_rms[#speech_rms + 1] = rms
            if not nan_flag and rms < start_thr then
                -- 说话间隙继续校准（early-start 路径兜底）：动态抬高静音阈值
                floor_min = (floor_min == nil or rms < floor_min) and rms or floor_min
                floor = floor_min
                start_thr = math.max(VAD_START_RMS, floor * 3)
                sil_thr = math.max(VAD_SIL_RMS, math.min(floor * 2, 1200))
            end
            if rms < sil_thr then
                sil_ms = sil_ms + 100
                if sil_ms >= VAD_TRAIL_MS then break end
            else
                sil_ms = 0
            end
            if total_ms >= VAD_MAX_MS then break end
        end
    end
    input:close()
    if nan_cnt > 0 then print("RMS_NAN_GUARD " .. nan_cnt) end
    if not started then return nil, "silence" end

    -- 头尾静音裁剪（块级）：停顿判定失效顶满上限时，避免上传大段静音
    local trim_thr = sil_thr
    local nsp = #speech_rms
    local head_keep, tail_keep = 1, nsp
    while head_keep <= nsp and speech_rms[head_keep] < trim_thr do head_keep = head_keep + 1 end
    while tail_keep >= head_keep and speech_rms[tail_keep] < trim_thr do tail_keep = tail_keep - 1 end
    if tail_keep - head_keep + 1 < 8 then head_keep, tail_keep = 1, nsp end -- 防全裁（保留原始）
    local keep_head = math.max(1, head_keep - 2) -- 两端各留 2 块缓冲，防误裁弱音节
    local keep_tail = math.min(nsp, tail_keep + 2)
    local trimmed = { parts[1] } -- pre-roll 300ms 保留
    for i = keep_head, keep_tail do trimmed[#trimmed + 1] = parts[i + 1] end
    parts = nil
    collectgarbage("collect")
    print(string.format("TRIM speech=%dms keep=%dms head_cut=%dms tail_cut=%dms thr=%.0f",
        nsp * 100, (keep_tail - keep_head + 1) * 100 + 300, (keep_head - 1) * 100, (nsp - keep_tail) * 100, trim_thr))

    local pcm = table.concat(trimmed)
    trimmed = nil
    collectgarbage("collect")
    if #pcm < VAD_MIN_BYTES then
        print("VAD_TOO_SHORT bytes=" .. #pcm)
        return nil, "too_short"
    end
    return pcm, string.format("ms=%d peak=%d floor=%.0f", total_ms, peak_all, floor)
end

-- ---------- 音频理解 LLM（ASR + 回复一体） ----------
local history = {} -- 最近 3 轮 {heard=, reply=}

local function llm_chat(pcm)
    local wav = wav_wrap(pcm, 16000, 1, 16)
    pcm = nil
    collectgarbage("collect")
    local b64 = b64encode(wav)
    wav = nil
    collectgarbage("collect")

    local msgs = { { role = "system", content = SYS_PROMPT } }
    for _, h in ipairs(history) do
        msgs[#msgs + 1] = { role = "user", content = h.heard }
        msgs[#msgs + 1] = { role = "assistant", content = h.reply }
    end
    msgs[#msgs + 1] = { role = "user", content = {
        { type = "input_audio", input_audio = { data = b64, format = "wav" } },
        { type = "text", text = AUD_INSTR },
    } }
    b64 = nil
    collectgarbage("collect")

    local body = json.encode({
        model = LLM_MODEL,
        messages = msgs,
        max_tokens = 500,
        thinking = { type = "disabled" },
    })
    msgs = nil
    collectgarbage("collect")

    local t0 = system.millis()
    local okc, rok, out, err = pcall(capability.call, "http_request", {
        url = LLM_URL,
        method = "POST",
        headers = LLM_HEADERS,
        body = body,
        timeout_ms = 60000,
        max_body_bytes = 65535,
    }, { source_cap = "pet_companion_v3", max_output_bytes = 65536 })
    body = nil
    collectgarbage("collect")

    if not okc then print("LLM_FAIL pcall_error=" .. tostring(rok)) return nil end
    if not rok then print("LLM_FAIL call=" .. tostring(out) .. " detail=" .. tostring(err)) return nil end
    out = tostring(out)
    local status = out:match("HTTP%s+(%d+)") or "?"
    print(string.format("LLM_STATUS %s resp_bytes=%d ms=%d", status, #out, system.millis() - t0))
    if status ~= "200" then return nil end

    local brace = out:find("{", 1, true) or 1
    local okj, resp = pcall(json.decode, out:sub(brace))
    out = nil
    collectgarbage("collect")
    if not okj or type(resp) ~= "table" then print("LLM_FAIL parse_resp") return nil end
    if resp.error then
        print("LLM_FAIL api=" .. tostring(resp.error.message or resp.error.code or "unknown"))
        return nil
    end
    local msg = resp.choices and resp.choices[1] and resp.choices[1].message
    local content = msg and msg.content
    if type(content) ~= "string" or #content == 0 then
        print("LLM_FAIL empty_content finish=" .. tostring(resp.choices and resp.choices[1] and resp.choices[1].finish_reason))
        return nil
    end

    content = content:gsub("```json", ""):gsub("```", "")
    local s = content:find("{", 1, true)
    if not s then print("LLM_FAIL no_json content=" .. content:sub(1, 120)) return nil end
    local rpos = content:reverse():find("}", 1, true)
    local e = #content - rpos + 1
    if not rpos or e <= s then print("LLM_FAIL bad_span") return nil end
    local oki, obj = pcall(json.decode, content:sub(s, e))
    if not oki or type(obj) ~= "table" or type(obj.reply) ~= "string" or #obj.reply == 0 then
        print("LLM_FAIL inner_json content=" .. content:sub(1, 120))
        return nil
    end
    return tostring(obj.heard or "?"), obj.reply
end

-- ---------- 一轮对话 ----------
local function conversation_round()
    draw(smile) -- 聆听指示
    print("ROUND_START listening")
    local t0 = system.millis()

    local pcm, info = record_with_vad()
    if not pcm then
        print("ROUND_SKIP " .. tostring(info))
        return
    end
    print(string.format("RECORD bytes=%d %s", #pcm, tostring(info)))

    draw(smile) -- 思考指示
    local heard, reply = llm_chat(pcm)
    pcm = nil
    collectgarbage("collect")
    if not heard then return end
    print("HEARD " .. heard)
    print("REPLY " .. reply)

    history[#history + 1] = { heard = heard, reply = reply }
    if #history > 3 then table.remove(history, 1) end

    local okt, tpcm = pcall(synthesize, reply)
    if not okt or not tpcm then print("ROUND_FAIL tts=" .. tostring(tpcm)) return end
    print("REPLY_PCM " .. #tpcm)

    local okn, npcm, gain = pcall(normalize, tpcm)
    tpcm = nil
    collectgarbage("collect")
    if not okn or not npcm then print("ROUND_FAIL normalize=" .. tostring(npcm)) return end
    print(string.format("GAIN %.3f", gain))

    speaking = true
    local okp, ms, flips = pcall(play_pcm, npcm)
    speaking = false
    npcm = nil
    collectgarbage("collect")
    if not okp then print("ROUND_FAIL play=" .. tostring(ms)) end
    remove_file(SAY_JSON)
    print(string.format("ROUND_DONE wall_ms=%d playback_ms=%s flips=%s",
        system.millis() - t0, tostring(ms), tostring(flips)))
end

-- ---------- 主循环 ----------
local busy = false
local touch_was_active = false
local touch_cooldown_until = 0
local next_blink = system.millis() + math.random(3000, 6000)
print("COMPANION_READY v3.3 blink=3-6s touch=talk history=3")

while true do
    local now = system.millis()

    -- 触摸 -> 发起一轮对话（边沿触发；忙时忽略）
    if not busy and has_touch then
        local ok, t = pcall(screen.touch, screen)
        local active = ok and t ~= nil and #t.points > 0
        if active and not touch_was_active and now >= touch_cooldown_until then
            busy = true
            print("TOUCH talk pts=" .. #t.points)
            local okr, err = pcall(conversation_round)
            busy = false
            if not okr then print("ROUND_ERR " .. tostring(err)) end
            draw(base)
            touch_cooldown_until = system.millis() + 1500
            next_blink = system.millis() + math.random(3000, 6000)
        end
        touch_was_active = active
    end

    -- 眨眼
    if not busy and now >= next_blink then
        draw(smile)
        delay.delay_ms(200)
        draw(base)
        next_blink = system.millis() + math.random(3000, 6000)
        print("BLINK")
    end

    delay.delay_ms(20)
end
