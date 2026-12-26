-- RoboBuddy gateway schema v1 (doc/07-系统设计文档.md v1.5 §3.2)
-- 时间字段统一 TEXT ISO8601 UTC（YYYY-MM-DDTHH:MM:SSZ）；
-- 业务判定（自然日/月、禁止时段、生成护栏）一律转 Asia/Shanghai 再判断。

-- 设备（一设备一行；在线态在内存，不落库）
CREATE TABLE devices (
  device_id    TEXT PRIMARY KEY,          -- "esp32-<MAC12>"
  state        TEXT NOT NULL DEFAULT 'unbound',  -- unbound / bound
  fw           TEXT,                      -- 固件版本（hello 上报）
  cfg_ver      INTEGER NOT NULL DEFAULT 0,-- 网关侧权威 cfg 版本（单调递增）
  asset_ver    INTEGER NOT NULL DEFAULT 0,-- 当前生效帧集版本
  greet_day    TEXT,                      -- 最近一次播报 greet 的自然日（Asia/Shanghai，YYYY-MM-DD；11.22）
  created_at   TEXT NOT NULL,
  last_seen_at TEXT
);

-- 绑定记录（保留历史：解绑不物理删，status=revoked；清除后=cleared。06 11.41）
CREATE TABLE bindings (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  device_id    TEXT NOT NULL,
  token_hash   TEXT NOT NULL UNIQUE,      -- sha256(token)，不存明文
  status       TEXT NOT NULL DEFAULT 'active',  -- active / revoked / cleared
  client_info  TEXT,                      -- UA 摘要（可选）
  created_at   TEXT NOT NULL,
  revoked_at   TEXT,
  cleared_at   TEXT
);
CREATE INDEX idx_bindings_device ON bindings(device_id, status);

-- 用户配置三块（按设备，一设备一行。06 6.1~6.3 / 8.1）
CREATE TABLE profiles (
  device_id       TEXT PRIMARY KEY,
  -- ① 关于形象的
  avatar_name     TEXT NOT NULL DEFAULT '小泰迪',
  persona         TEXT NOT NULL DEFAULT '温柔治愈',   -- 温柔治愈/活泼元气/安静沉稳/幽默搞怪
  catchphrase     TEXT DEFAULT '',
  voice           TEXT,                                -- 音色 id（系统配置 S-04 清单内）
  asset_type      TEXT,                                -- pet / human / cartoon（AV-01）
  asset_ver       INTEGER NOT NULL DEFAULT 0,          -- 当前形象帧集版本（0=默认形象）
  -- ② 关于自己的
  owner_nickname  TEXT NOT NULL DEFAULT '',
  owner_gender    TEXT NOT NULL DEFAULT 'undisclosed', -- male / female / undisclosed
  audience        TEXT NOT NULL DEFAULT 'adult',       -- primary / middle / college / adult（USR-03）
  -- ③ 关于设备的
  volume          INTEGER NOT NULL DEFAULT 60,         -- 0~100
  updated_at      TEXT NOT NULL,
  rev             INTEGER NOT NULL DEFAULT 1           -- 本行修订号（用于 cfg 增量判断）
);

-- 长期记忆（06 4.3）
CREATE TABLE memories (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  device_id     TEXT NOT NULL,
  owner         TEXT NOT NULL,            -- MVP = device_id
  category      TEXT NOT NULL,            -- M1..M8
  content       TEXT NOT NULL,            -- ≤60 字
  source_snip   TEXT,                     -- ≤80 字
  importance    INTEGER NOT NULL DEFAULT 3,-- 1~5
  confidence    REAL NOT NULL DEFAULT 0.8,-- 0~1
  count         INTEGER NOT NULL DEFAULT 1,
  first_seen    TEXT NOT NULL,
  last_seen     TEXT NOT NULL,
  status        TEXT NOT NULL DEFAULT 'active',  -- active / archived / deleted
  last_decay_at TEXT,                     -- 上次 importance 衰减时间（每 30 天最多降 1 级）
  updated_at    TEXT NOT NULL
);
CREATE INDEX idx_memories_dev ON memories(device_id, status);

-- 形象资产与帧集（06 5.2 / 11.27）
CREATE TABLE assets (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  device_id   TEXT NOT NULL,
  asset_ver   INTEGER NOT NULL,           -- 设备内单调递增（每设备从 1 开始）
  kind        TEXT NOT NULL DEFAULT 'custom',   -- custom / default
  asset_type  TEXT,                       -- pet / human / cartoon
  state       TEXT NOT NULL,              -- uploaded / reviewing / generating / ready / failed / superseded
  src_path    TEXT,                       -- 原图路径
  pack_path   TEXT,                       -- 帧集包路径
  pack_sha    TEXT,
  pack_size   INTEGER,
  frames      TEXT,                       -- JSON：11 帧名 → 文件路径
  err         TEXT,
  consent_at  TEXT NOT NULL,              -- 同意书勾选时间戳（AV-03 / 11.9：只记时间戳）
  created_at  TEXT NOT NULL,
  ready_at    TEXT,
  UNIQUE(device_id, asset_ver)
);
CREATE INDEX idx_assets_dev ON assets(device_id, state);

-- 生成流水（生成护栏计数来源。06 11.35）
CREATE TABLE upload_logs (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  device_id   TEXT NOT NULL,
  kind        TEXT NOT NULL,              -- generate / reselect / regen
  asset_type  TEXT,
  provider    TEXT,
  cost        REAL,
  ok          INTEGER NOT NULL DEFAULT 0,
  created_at  TEXT NOT NULL
);
CREATE INDEX idx_upload_logs_cnt ON upload_logs(device_id, created_at);

-- 每日使用时长（青少年保护 Y-04：连续 ≥30 分钟软提醒 / 每日累计 ≥2 小时收窄回应，11.5）
CREATE TABLE usage_daily (
  device_id  TEXT NOT NULL,
  day        TEXT NOT NULL,               -- 自然日 YYYY-MM-DD（Asia/Shanghai）
  seconds    INTEGER NOT NULL DEFAULT 0,  -- 当日累计互动秒数（按对话轮次累加）
  updated_at TEXT NOT NULL,
  PRIMARY KEY (device_id, day)
);

-- 危机支持记录（仅服务端留档，不对用户展示。06 11.29；预留通知字段 11.13）
CREATE TABLE crisis_events (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  device_id      TEXT NOT NULL,
  channel        TEXT NOT NULL,           -- lexicon（强制）/ llm_tag（兜底）
  snippet        TEXT,                    -- 触发片段（截断）
  emotion        TEXT,
  notified       INTEGER NOT NULL DEFAULT 0,
  notify_channel TEXT,
  notify_at      TEXT,
  created_at     TEXT NOT NULL
);
CREATE INDEX idx_crisis_dev ON crisis_events(device_id, created_at);

-- 一次性绑定码（落库便于重启后 5 分钟内仍可用）
CREATE TABLE pair_codes (
  code       TEXT PRIMARY KEY,            -- 6 位数字
  device_id  TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  used       INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);

-- 配置页会话（扫码即得的 cookie token，24h）
CREATE TABLE web_sessions (
  sid_hash   TEXT PRIMARY KEY,            -- sha256(session token)
  device_id  TEXT NOT NULL,
  binding_id INTEGER NOT NULL,
  expires_at TEXT NOT NULL,
  created_at TEXT NOT NULL
);
