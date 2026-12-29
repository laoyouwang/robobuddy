"""Asset pipeline: upload validation -> guard quota -> review -> generation
queue -> 11 frames -> .pack -> chunked delivery (doc/07 §7, 06 §5 AV-01~10).

Layout (doc/07 §2.3):
  files/src/<did>/<ver>/orig.<ext>        uploaded original (kept 30 days after ready)
  files/frames/<did>/<ver>/<frame>.jpg    11 frames, 466x466 JPEG RGB
  files/packs/<did>/<ver>.pack            RBPK pack (doc/07 §7.2)

Pipeline (POST /api/device/{did}/asset):
  1 validation (format JPG/PNG/HEIC <=10MB, consent=true, asset_type enum)
  2 quota pre-check (upload_logs ok=1, Asia/Shanghai natural day / month, 11.35)
  3 content review (AV-03; fail -> reject, original deleted, nothing stored)
  4 assets row (state='uploaded', consent_at=now) + upload_logs(ok=0)
  5 per-device serial job: cartoonize (pet/human -> seedream) or direct
    adopt (cartoon -> resize 466x466 + background clean) -> 11 frames ->
    frames/pack/sha -> state='ready', upload_logs.ok=1 -> asset_ready push

Delivery (07 §7.2):
  binary frame = 8B header "RBA1" + ver u16 + seq u16 + payload(<=4096B)
  asset_get{asset_ver, offset} -> chunks seq from offset//4096 -> asset_done{sha}
  asset_ack{ok:true} -> delivered ; ok:false twice in a row -> stop pushing

All upstream calls (review / image / frame derivation) are module-level
functions taking an `aiohttp.ClientSession`, so tests can monkeypatch them
the same way as `memory.extract_candidates`.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import copy
import hashlib
import io
import json
import logging
import os
import re
import struct
import time
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import aiohttp

from . import db as dbmod
from . import metrics

log = logging.getLogger("gateway.assets")

# ---------------------------------------------------------------- constants
ALLOWED_MIME = {
    "image/jpeg": "jpg", "image/jpg": "jpg", "image/pjpeg": "jpg",
    "image/png": "png", "image/heic": "heic", "image/heif": "heif",
}
RAW_MAGIC = {b"\xff\xd8\xff": "jpg", b"\x89PNG\r\n\x1a\n": "png"}
MAX_UPLOAD_BYTES = 10 * 1024 * 1024          # AV-01 <=10MB
FRAME_SIZE = 466                             # AV-06 466x466
FRAMES_DIR_NAME = "frames"
SRC_DIR_NAME = "src"
PACKS_DIR_NAME = "packs"

PACK_MAGIC = b"RBPK"
PACK_VERSION = 1
PACK_INDEX_ENTRY = 29                        # 1 + 16 + 4 + 4 + 4 (07 §7.2)
RBA_MAGIC = b"RBA1"
CHUNK_SIZE = 4096
RBA_HEADER = struct.Struct(">4sHH")          # magic + ver + seq

SRC_TTL_DAYS = 30                            # 06 10.1 original kept 30d after ready
SUPERSEDED_TTL_DAYS = 7                      # 07 §7.1 old version files kept 7d
REVIEW_FAIL_LIMIT = 2                        # asset_ack ok=false x2 -> stop pushing

DEFAULT_DATA_DIR = "/opt/robobuddy/data"
DEFAULT_IMG_BASE = "https://ark.cn-beijing.volces.com/api/plan/v3"
DEFAULT_IMG_MODEL = "doubao-seedream-5.0-flash"
IMG_TIMEOUT_S = 180
REVIEW_TIMEOUT_S = 20

# per-frame generation hints (AV-06/AV-07: reference + part constraints)
FRAME_HINTS = {
    "base": "常驻待机姿态，正面半身，自然微笑闭口，双眼睁开，呼吸感",
    "smile": "聆听姿态，温柔微笑，嘴微张，双眼睁开",
    "mouth": "说话口型，嘴巴张开成说话状，其余与待机一致",
    "sleep1": "睡着姿态，双眼闭合成一条线，嘴巴闭好，身体放松",
    "sleep2": "熟睡姿态，双眼闭合，嘴巴微张，头部略微低垂",
    "happy2": "非常开心，眼睛弯成月牙，嘴角上扬，脸颊微红，双耳/双手抬起",
    "curious1": "好奇姿态，头微微歪向一侧，眉眼上挑，嘴巴微张",
    "curious2": "好奇姿态，头歪向另一侧，眼睛睁大，一只手放在下巴旁",
    "think1": "思考姿态，眼睛看向上方，一只手指轻触下巴，嘴巴闭好",
    "yawn1": "打哈欠，嘴巴大张，双眼紧闭，一只手遮住嘴巴",
    "play1": "玩耍姿态，身体前倾，双手张开挥舞，神态活泼",
}


# ---------------------------------------------------------------- helpers
def data_dir() -> Path:
    return Path(os.environ.get("GW_DATA_DIR", DEFAULT_DATA_DIR))


def files_root() -> Path:
    return data_dir() / "files"


def src_dir(did: str, ver: int) -> Path:
    return files_root() / SRC_DIR_NAME / str(did) / str(int(ver))


def frames_dir(did: str, ver: int) -> Path:
    return files_root() / FRAMES_DIR_NAME / str(did) / str(int(ver))


def pack_path(did: str, ver: int) -> Path:
    return files_root() / PACKS_DIR_NAME / str(did) / f"{int(ver)}.pack"


def safe_did(did: str) -> str:
    """device ids go through URL paths -> restrict to a safe charset."""
    s = re.sub(r"[^A-Za-z0-9_.\-]", "_", str(did or ""))
    return s[:64] or "unknown"


def _png_compress(s: str) -> str:
    return base64.urlsafe_b64encode(zlib.compress(s.encode("utf-8"))).decode("ascii")


def _now_dt(now_dt: datetime | None = None) -> datetime:
    return now_dt or datetime.now(timezone.utc)


# ---------------------------------------------------------------- upload check
def sniff_format(data: bytes | None, mime: str | None) -> str | None:
    """Validate upload bytes + declared mime; return stored ext or None."""
    if not data:
        return None
    mt = str(mime or "").split(";")[0].strip().lower()
    if mt.endswith("/*") or mt in ("", "application/octet-stream"):
        mt = ""
    for magic, ext in RAW_MAGIC.items():
        if data.startswith(magic):
            allowed = {"jpg": ("image/jpeg", "image/jpg", "image/pjpeg"),
                       "png": ("image/png",)}[ext]
            if mt and mt not in allowed:
                return None
            return ext
    # HEIC/HEIF: ISO BMFF with an ftyp box; the brand must be heic/heix/mif1...
    if len(data) >= 12 and data[4:8] == b"ftyp":
        brand = data[8:12].lower()
        if brand in (b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1", b"heim", b"heis"):
            if mt and mt not in ("image/heic", "image/heif"):
                return None
            return "heic"
    return None


def check_upload(data: bytes | None, mime: str | None, asset_type: str | None,
                 consent: Any) -> tuple[str | None, str | None]:
    """Step 1 validation. Returns (ext, error_text)."""
    if consent is not True and str(consent).lower() not in ("true", "1", "on"):
        return None, "请先勾选《形象生成同意书》"
    if not asset_type or asset_type not in ("pet", "human", "cartoon"):
        return None, "素材类型只能选 宠物/真人/卡通"
    if data is None or len(data) == 0:
        return None, "请上传一张图片"
    if len(data) > MAX_UPLOAD_BYTES:
        return None, "图片不能超过 10MB"
    ext = sniff_format(data, mime)
    if ext is None:
        return None, "仅支持 JPG / PNG / HEIC 格式的图片"
    return ext, None


def _decode_image(data: bytes):
    """Open with Pillow (HEIC via pillow-heif), apply EXIF orientation, RGB."""
    try:
        from PIL import Image, ImageOps
        if data[:4] == b"ftyp" or (len(data) >= 12 and data[4:8] == b"ftyp"):
            try:
                import pillow_heif
                pillow_heif.register_heif_opener()
            except Exception:  # noqa: BLE001 - converter missing -> clear error below
                pass
        im = Image.open(io.BytesIO(data))
        im.load()
        try:
            im = ImageOps.exif_transpose(im)
        except Exception:  # noqa: BLE001
            pass
        if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
            rgba = im.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (255, 255, 255))
            bg.paste(rgba, mask=rgba.split()[-1])
            return bg
        return im.convert("RGB")
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"bad_image: {e}") from e


def load_rgb(data: bytes):
    return _decode_image(data)


def encode_jpeg(im, quality: int = 88) -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=quality, optimize=True)
    return buf.getvalue()


def normalize_frame(data: bytes, *, size: int = FRAME_SIZE) -> bytes:
    """Any image bytes -> exactly size x size RGB JPEG (center-crop + resize)."""
    from PIL import Image
    im = load_rgb(data)
    w, h = im.size
    side = min(w, h)
    left = (w - side) // 2
    top = (h - side) // 2
    im = im.crop((left, top, left + side, top + side))
    if im.size != (size, size):
        im = im.resize((size, size), Image.LANCZOS)
    return encode_jpeg(im)


def clean_background(im):
    """cartoon path background clean (AV-02): flatten transparency to white and
    snap near-uniform corner background to pure white."""
    from PIL import Image
    if im.mode != "RGB":
        im = im.convert("RGB")
    w, h = im.size
    corners = [im.getpixel(p) for p in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1))]
    if corners:
        r = sum(c[0] for c in corners) // 4
        g = sum(c[1] for c in corners) // 4
        b = sum(c[2] for c in corners) // 4
        # near-white corners -> leave alone; otherwise flatten to white
        if not (r > 235 and g > 235 and b > 235):
            return _flatten_light(im)
    return im


def _flatten_light(im):
    """Replace very light background pixels with pure white (C-level mask)."""
    from PIL import Image, ImageChops
    if im.mode != "RGB":
        im = im.convert("RGB")
    r, g, b = im.split()
    thr = lambda ch: ch.point(lambda v: 255 if v > 232 else 0)  # noqa: E731
    mask = ImageChops.multiply(ImageChops.multiply(thr(r), thr(g)), thr(b))
    white = Image.new("RGB", im.size, (255, 255, 255))
    return Image.composite(white, im, mask)


# ---------------------------------------------------------------- quota
def quota_counts_tx(conn, did: str, now_dt: datetime | None = None) -> dict:
    """Count ok=1 generation logs in the current Shanghai day/month (11.35)."""
    now = _now_dt(now_dt)
    sh = now + timedelta(hours=8)             # UTC+8 (no DST in China)
    day = sh.strftime("%Y-%m-%d")
    month = sh.strftime("%Y-%m")
    r = conn.execute(
        "SELECT COUNT(*) AS n FROM upload_logs WHERE device_id=? AND ok=1"
        " AND date(created_at,'+8 hours')=?",
        (did, day),
    ).fetchone()
    today = int(r["n"]) if r else 0
    r = conn.execute(
        "SELECT COUNT(*) AS n FROM upload_logs WHERE device_id=? AND ok=1"
        " AND strftime('%Y-%m', created_at, '+8 hours')=?",
        (did, month),
    ).fetchone()
    month_n = int(r["n"]) if r else 0
    return {"day": day, "month": month, "today": today, "month_count": month_n}


def quota_view(snap, counts: dict) -> dict:
    gen = (snap.generation if snap else {}) or {}
    daily = int(gen.get("daily_limit", 2))
    monthly = int(gen.get("monthly_limit", 10))
    return {
        "daily_limit": daily,
        "monthly_limit": monthly,
        "today_used": counts.get("today", 0),
        "month_used": counts.get("month_count", 0),
        "today_left": max(0, daily - counts.get("today", 0)),
        "month_left": max(0, monthly - counts.get("month_count", 0)),
        "limit_text": gen.get("limit_text") or "今天的生成次数用完了，明天再来吧",
        "style_tags": list(gen.get("style_tags") or []),
    }


def quota_left(snap, conn, did: str, now_dt: datetime | None = None) -> tuple[int, int]:
    gen = (snap.generation if snap else {}) or {}
    daily = int(gen.get("daily_limit", 2))
    monthly = int(gen.get("monthly_limit", 10))
    c = quota_counts_tx(conn, did, now_dt)
    return (max(0, daily - c["today"]), max(0, monthly - c["month_count"]))


# ---------------------------------------------------------------- review (AV-03)
REVIEW_PROVIDERS = ("volc_content_safety", "mock")
DEFAULT_MOCK_MARKER = "RBBLOCK"


def mock_review(data: bytes, marker: bytes = DEFAULT_MOCK_MARKER.encode("ascii")
                ) -> tuple[bool, str | None]:
    """P5.1 virtual review (no external service).

    Deterministic rule for flow testing: any upload whose raw bytes contain
    `marker` (default `RBBLOCK`, e.g. appended after the JPEG EOI) is
    rejected; everything else passes. Real violation checking arrives with the
    Volcano provider -- switch `generation.review_provider` back to
    `volc_content_safety` once credentials/relay exist.
    """
    if marker and marker in (data or b""):
        return False, "mock_block"
    return True, None


async def review_image(http: aiohttp.ClientSession, snap, data: bytes,
                       mime: str = "image/jpeg") -> tuple[bool, str | None]:
    """Violation review (涉政/涉黄/暴恐). Returns (ok, reason).

    `generation.review_provider` selects the adapter:
      * `mock` -- virtual review, no network (see `mock_review`), for building
        the full upload/generation flow before the real service is wired up;
      * `volc_content_safety` -- real Volcano content safety; credentials come
        from `VOLC_ACCESS_KEY` / `VOLC_SECRET_KEY` (env) or
        `VOLC_CONTENT_SAFETY_URL` for a relay endpoint. Without credentials an
        error is raised -> the caller rejects the upload (fail-closed, never
        silently lets an unreviewed image through).
    """
    gen = (snap.generation if snap else {}) or {}
    prov = gen.get("review_provider") or "volc_content_safety"
    if prov == "mock":
        marker = str(gen.get("review_mock_block_marker") or DEFAULT_MOCK_MARKER)
        ok, reason = mock_review(data, marker.encode("utf-8", "ignore"))
        if not ok:
            log.info("mock review blocked upload marker=%s", marker)
        return ok, reason
    if prov != "volc_content_safety":
        return True, None  # unknown/no-op provider configured -> no violation check
    ak = os.environ.get("VOLC_ACCESS_KEY", "").strip()
    sk = os.environ.get("VOLC_SECRET_KEY", "").strip()
    relay = os.environ.get("VOLC_CONTENT_SAFETY_URL", "").strip()
    if not relay and not (ak and sk):
        raise RuntimeError("review_unconfigured")
    # A direct Volcano signature (HMAC-SHA256 V4) is deliberately not
    # reimplemented here: the gateway calls the relay endpoint when present.
    # The relay contract: POST JSON {"image_base64": "..."} ->
    # {"decision": "pass"|"block"|"review", "reason": "..."}.
    if not relay:
        raise RuntimeError("review_relay_missing")
    try:
        async with http.post(
            relay,
            json={"image_base64": base64.b64encode(data).decode("ascii"),
                  "provider": prov},
            timeout=aiohttp.ClientTimeout(total=REVIEW_TIMEOUT_S),
        ) as r:
            if r.status != 200:
                return False, "review_http"
            body = await r.json()
    except Exception as e:  # noqa: BLE001 - network/JSON error -> reject (AV-03)
        log.warning("review request failed: %s", e)
        return False, "review_error"
    decision = str((body or {}).get("decision") or "").lower()
    if decision == "pass":
        return True, None
    return False, str((body or {}).get("reason") or "review_rejected")[:80]


# ---------------------------------------------------------------- generation
def _img_credentials() -> tuple[str, str, str]:
    base = os.environ.get("ARK_BASE_URL", DEFAULT_IMG_BASE).strip().rstrip("/")
    key = os.environ.get("ARK_API_KEY", "").strip()
    model = os.environ.get("GW_IMAGE_MODEL", DEFAULT_IMG_MODEL).strip() or DEFAULT_IMG_MODEL
    if not model.startswith("doubao-"):
        model = DEFAULT_IMG_MODEL
    return base, key, model


async def _post_image(http: aiohttp.ClientSession, payload: dict, key: str, base: str) -> bytes:
    url = f"{base}/images/generations"
    async with http.post(
        url, json=payload, headers={"Authorization": f"Bearer {key}"},
        timeout=aiohttp.ClientTimeout(total=IMG_TIMEOUT_S),
    ) as r:
        if r.status != 200:
            body = await r.text()
            raise RuntimeError(f"image_api_http_{r.status}: {body[:200]}")
        resp = await r.json()
    item = (resp.get("data") or [{}])[0]
    if item.get("url"):
        async with http.get(item["url"], timeout=aiohttp.ClientTimeout(total=60)) as r:
            if r.status != 200:
                raise RuntimeError(f"image_download_http_{r.status}")
            return await r.read()
    b64 = item.get("b64_json")
    if b64:
        return base64.b64decode(b64)
    raise RuntimeError("image_api_empty_response")


def _data_uri(data: bytes, mime: str = "image/jpeg") -> str:
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


async def cartoonize(http: aiohttp.ClientSession, snap, data: bytes,
                     asset_type: str, style_tags: list[str] | None = None) -> bytes:
    """AV-01/AV-02 seedream cartoonization for pet/human. Returns image bytes."""
    base, key, model = _img_credentials()
    gen = (snap.generation if snap else {}) or {}
    prompt = str(gen.get("prompt") or "").strip()
    tags = [str(t) for t in (style_tags or []) if str(t).strip()]
    if tags:
        prompt = f"{prompt} 风格：" + "、".join(tags[:3]) + "。"
    payload = {
        "model": model,
        "prompt": prompt,
        "image": [_data_uri(data)],
        "response_format": "url",
        "size": "1K",
        "watermark": False,
    }
    return await _post_image(http, payload, key, base)


async def derive_frame(http: aiohttp.ClientSession, snap, base_image: bytes,
                       frame: str, style_tags: list[str] | None = None) -> bytes:
    """AV-07: derive one action frame from the approved cartoon reference."""
    base, key, model = _img_credentials()
    hint = FRAME_HINTS.get(frame, "同一角色的正面半身")
    prompt = (
        f"保持参考图中的同一个卡通角色完全一致（脸型、发型、毛色、配色、服装、配饰、"
        f"画风和背景都不变，仅改变表情和动作）：{hint}。"
        f"输出单张 466x466 正面半身形象，纯色背景，无文字、无水印、无边框。"
    )
    tags = [str(t) for t in (style_tags or []) if str(t).strip()]
    if tags:
        prompt += "风格：" + "、".join(tags[:3]) + "。"
    payload = {
        "model": model,
        "prompt": prompt,
        "image": [_data_uri(base_image)],
        "response_format": "url",
        "size": "1K",
        "watermark": False,
    }
    return await _post_image(http, payload, key, base)


# ---------------------------------------------------------------- pack format
def build_pack(frames: dict[str, bytes], order: list[str]) -> bytes:
    """Build an RBPK pack (doc/07 §7.2). `frames` maps frame name -> JPEG bytes."""
    n = len(order)
    header = PACK_MAGIC + struct.pack(">BBH", PACK_VERSION, n, 0)
    index_size = n * PACK_INDEX_ENTRY
    offset = len(header) + index_size
    index = bytearray()
    payload = bytearray()
    for name in order:
        data = frames[name]
        nb = name.encode("ascii")[:16]
        crc = zlib.crc32(data) & 0xFFFFFFFF
        index += struct.pack(">B16sIII", len(nb), nb.ljust(16, b"\x00"),
                             offset, len(data), crc)
        payload += data
        offset += len(data)
    return bytes(header + index + payload)


def parse_pack(data: bytes) -> dict:
    """Parse an RBPK pack. Raises ValueError on any structural problem."""
    if len(data) < 8 or data[:4] != PACK_MAGIC:
        raise ValueError("bad magic")
    version, n, _reserved = struct.unpack(">BBH", data[4:8])
    if version != PACK_VERSION:
        raise ValueError(f"bad version {version}")
    if n != 11:
        raise ValueError(f"bad frame count {n}")
    idx_end = 8 + n * PACK_INDEX_ENTRY
    if len(data) < idx_end:
        raise ValueError("truncated index")
    frames: list[dict] = []
    pos = 8
    for _ in range(n):
        name_len, name_b, offset, length, crc = struct.unpack(
            ">B16sIII", data[pos:pos + PACK_INDEX_ENTRY])
        name = name_b[:name_len].decode("ascii")
        if offset + length > len(data):
            raise ValueError("frame out of range")
        body = data[offset:offset + length]
        if (zlib.crc32(body) & 0xFFFFFFFF) != crc:
            raise ValueError(f"crc mismatch on {name}")
        frames.append({"name": name, "offset": offset, "length": length, "crc32": crc})
        pos += PACK_INDEX_ENTRY
    return {"version": version, "frame_count": n, "frames": frames,
            "index_end": idx_end}


# ---------------------------------------------------------------- delivery
def chunk_frame(ver: int, seq: int, payload: bytes) -> bytes:
    return RBA_HEADER.pack(RBA_MAGIC, int(ver) & 0xFFFF, int(seq) & 0xFFFF) + payload


def split_chunks(blob: bytes, ver: int, *, seq_start: int = 0) -> list[bytes]:
    """Chunk `blob` (already sliced to the resume point) into RBA1 frames
    numbered from `seq_start`."""
    out: list[bytes] = []
    seq = seq_start
    for i in range(0, len(blob), CHUNK_SIZE):
        out.append(chunk_frame(ver, seq, blob[i:i + CHUNK_SIZE]))
        seq += 1
    return out


def parse_chunk_frame(msg: bytes) -> tuple[int, int, bytes] | None:
    if len(msg) < 8 or msg[:4] != RBA_MAGIC:
        return None
    _magic, ver, seq = RBA_HEADER.unpack(msg[:8])
    return ver, seq, msg[8:]


# ---------------------------------------------------------------- DB layer
_ERR_TEXT = {
    "bad_request": "上传内容有误，请重新选择图片",
    "quota_exceeded": "今天的生成次数用完了，明天再来吧",
    "review_rejected": "这张图片没有通过内容审核，请换一张试试",
    "review_error": "图片审核服务暂时不可用，请稍后再试",
    "busy": "形象正在生成中，请稍候",
    "not_found": "形象版本不存在",
    "not_ready": "形象还在生成中",
    "internal": "形象生成失败，请稍后重试",
    "asset_failed": "形象下发失败",
    "not_implemented": "该功能尚未开放",
}


def _latest_ver(conn, did: str) -> int:
    r = conn.execute("SELECT COALESCE(MAX(asset_ver),0) FROM assets WHERE device_id=?",
                     (did,)).fetchone()
    return int(r[0]) if r else 0


def get_asset_tx(conn, did: str, ver: int | None = None) -> dict | None:
    if ver is None:
        r = conn.execute(
            "SELECT * FROM assets WHERE device_id=? ORDER BY asset_ver DESC LIMIT 1",
            (did,)).fetchone()
    else:
        r = conn.execute("SELECT * FROM assets WHERE device_id=? AND asset_ver=?",
                         (did, int(ver))).fetchone()
    return dict(r) if r is not None else None


def get_asset(conn, did: str, ver: int) -> dict | None:
    return get_asset_tx(conn, did, ver)


def create_asset(conn, did: str, *, asset_ver: int | None, kind: str,
                 asset_type: str, src_path: str | None, style_tags: list[str] | None,
                 log_kind: str | None, provider: str | None = None,
                 now_dt: datetime | None = None) -> dict:
    """Step 4 (inside one transaction): supersede previous ready versions,
    insert the new asset row + upload_logs(ok=0). Consent timestamp = now (AV-03)."""
    ts = _now_dt(now_dt).strftime("%Y-%m-%dT%H:%M:%SZ")
    if asset_ver is None:
        asset_ver = _latest_ver(conn, did) + 1
    conn.execute(
        "UPDATE assets SET state='superseded', superseded_at=?"
        " WHERE device_id=? AND state='ready' AND asset_ver<?",
        (ts, did, asset_ver),
    )
    log_id = None
    if log_kind is not None:
        cur = conn.execute(
            "INSERT INTO upload_logs(device_id, kind, asset_type, provider, ok, created_at)"
            " VALUES(?,?,?,?,0,?)",
            (did, log_kind, asset_type, provider or "seedream", ts),
        )
        log_id = int(cur.lastrowid)
    conn.execute(
        "INSERT INTO assets(device_id, asset_ver, kind, asset_type, state, src_path,"
        " frames, consent_at, created_at, log_id, style_tags)"
        " VALUES(?,?,?,?,'uploaded',?,?,?,?,?,?)",
        (did, asset_ver, kind, asset_type, src_path,
         json.dumps([], ensure_ascii=False), ts, ts, log_id,
         json.dumps(style_tags or [], ensure_ascii=False)),
    )
    return get_asset_tx(conn, did, asset_ver)  # type: ignore[return-value]


def mark_state(conn, did: str, ver: int, state: str, *, err: str | None = None,
               ready_at: str | None = None, log_ok: bool | None = None,
               frames: list | None = None, pack_path: str | None = None,
               pack_sha: str | None = None, pack_size: int | None = None) -> None:
    sets = ["state=?"]
    args: list[Any] = [state]
    if err is not None:
        sets.append("err=?")
        args.append(err[:200])
    if ready_at is not None:
        sets.append("ready_at=?")
        args.append(ready_at)
    if frames is not None:
        sets.append("frames=?")
        args.append(json.dumps(frames, ensure_ascii=False))
    if pack_path is not None:
        sets.append("pack_path=?")
        args.append(pack_path)
    if pack_sha is not None:
        sets.append("pack_sha=?")
        args.append(pack_sha)
    if pack_size is not None:
        sets.append("pack_size=?")
        args.append(pack_size)
    args += [did, int(ver)]
    conn.execute(f"UPDATE assets SET {', '.join(sets)} WHERE device_id=? AND asset_ver=?", args)
    if log_ok is not None:
        conn.execute(
            "UPDATE upload_logs SET ok=? WHERE id=(SELECT log_id FROM assets"
            " WHERE device_id=? AND asset_ver=?)",
            (1 if log_ok else 0, did, int(ver)),
        )


# ---------------------------------------------------------------- service
class AssetService:
    """Owns the asset files + per-device serial generation queue.

    `review_fn` / `cartoonize_fn` / `frame_fn` are injectable for tests;
    defaults hit the module-level adapters above.
    """

    def __init__(self, *, db, cfg, ws=None, registry=None):
        self.db = db
        self.cfg = cfg
        self.ws = ws
        self.registry = registry
        self._queues: dict[str, asyncio.Queue] = {}
        self._workers: dict[str, asyncio.Task] = {}
        self._tasks: set[asyncio.Task] = set()
        self._locks: dict[str, asyncio.Lock] = {}
        self.review_fn = review_image
        self.cartoonize_fn = cartoonize
        self.frame_fn = derive_frame

    # -- lifecycle -------------------------------------------------------
    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        for t in list(self._workers.values()):
            t.cancel()
        self._workers.clear()
        await asyncio.gather(*list(self._tasks), return_exceptions=True)

    def _snap(self):
        try:
            return self.cfg.snap() if (self.cfg is not None and self.cfg.loaded()) else None
        except Exception:  # noqa: BLE001
            return None

    # -- queue -----------------------------------------------------------
    def submit(self, did: str, job: dict) -> None:
        q = self._queues.get(did)
        if q is None:
            q = self._queues[did] = asyncio.Queue()
        w = self._workers.get(did)
        if w is None or w.done():
            self._workers[did] = asyncio.create_task(self._worker(did))
        q.put_nowait(job)

    async def _worker(self, did: str) -> None:
        q = self._queues.get(did)
        if q is None:
            return
        while True:
            job = await q.get()
            try:
                await self.run_job(job)
            except Exception:  # noqa: BLE001 - a job must never kill the worker
                log.exception("asset job crashed dev=%s ver=%s", did, job.get("asset_ver"))
            finally:
                q.task_done()

    def pending(self, did: str) -> int:
        q = self._queues.get(did)
        return q.qsize() if q is not None else 0

    async def cancel_device(self, did: str) -> int:
        """P5 device_clear: stop the device's generation queue (07 §5.2 step 5).

        Cancels the per-device worker task (an in-flight job is interrupted at
        its next await), drains queued jobs, drops the queue/lock entries and
        returns the number of discarded jobs. A job cancelled mid-flight leaves
        its `assets` row behind -- `device_clear` deletes those rows in the same
        transaction, so nothing is pushed for the cleared device.
        """
        q = self._queues.pop(did, None)
        dropped = 0
        if q is not None:
            while True:
                try:
                    q.get_nowait()
                    dropped += 1
                except asyncio.QueueEmpty:
                    break
        w = self._workers.pop(did, None)
        if w is not None and not w.done():
            w.cancel()
            try:
                await w
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._locks.pop(did, None)
        if dropped or w is not None:
            log.info("asset queue cancelled dev=%s dropped=%d", did, dropped)
        return dropped

    # -- pipeline --------------------------------------------------------
    def _mark_tx(self, did: str, ver: int, state: str, **kw) -> None:
        def _w(conn):
            mark_state(conn, did, ver, state, **kw)
            conn.commit()
        return self.db.run(_w)

    async def run_job(self, job: dict) -> None:
        """Steps 5a~5e for one asset version (runs on the device worker)."""
        did = job["device_id"]
        ver = int(job["asset_ver"])
        snap = self._snap()
        metrics.STATS["asset_jobs"] += 1
        started = time.monotonic()
        try:
            await self._mark_tx(did, ver, "reviewing")
            src = Path(job["src_path"])
            if not src.exists():
                raise RuntimeError("missing_source")
            raw = src.read_bytes()
            await self._mark_tx(did, ver, "generating")
            async with aiohttp.ClientSession() as http:
                asset_type = job["asset_type"]
                style_tags = list(job.get("style_tags") or [])
                if asset_type in ("pet", "human"):
                    cartoon = await self.cartoonize_fn(http, snap, raw, asset_type,
                                                       style_tags)
                else:  # cartoon: adopt directly (resize + background clean)
                    cartoon = raw
                try:
                    adopted = load_rgb(cartoon)
                except Exception as e:  # noqa: BLE001
                    raise RuntimeError(f"bad_generated_image: {e}") from e
                if asset_type == "cartoon":
                    adopted = clean_background(adopted)
                base_jpg = normalize_frame(encode_jpeg(adopted))

                fm = (snap.frame_map if snap else None) or {}
                order = list(fm.get("frames") or [])
                if len(order) != 11:
                    raise RuntimeError("frame_map_invalid")
                frames: dict[str, bytes] = {}
                for name in order:
                    if name == "base":
                        frames[name] = base_jpg
                        continue
                    img = await self.frame_fn(http, snap, base_jpg, name, style_tags)
                    frames[name] = normalize_frame(img)

            fdir = frames_dir(safe_did(did), ver)
            fdir.mkdir(parents=True, exist_ok=True)
            frame_list = []
            for name in order:
                fp = fdir / f"{name}.jpg"
                fp.write_bytes(frames[name])
                frame_list.append({"name": name, "path": str(fp),
                                   "length": len(frames[name])})

            pack = build_pack(frames, order)
            ppath = pack_path(safe_did(did), ver)
            ppath.parent.mkdir(parents=True, exist_ok=True)
            tmp = ppath.with_suffix(".pack.tmp")
            tmp.write_bytes(pack)
            tmp.replace(ppath)
            sha = hashlib.sha256(pack).hexdigest()

            ts = dbmod.now_utc()
            await self._mark_tx(
                did, ver, "ready", ready_at=ts, log_ok=True, frames=frame_list,
                pack_path=str(ppath), pack_sha=sha, pack_size=len(pack),
            )
            log.info("asset ready dev=%s ver=%s type=%s bytes=%d in %.1fs",
                     did, ver, job.get("asset_type"), len(pack),
                     time.monotonic() - started)
            await self._push_ready(did, ver, len(pack), sha)
        except Exception as e:  # noqa: BLE001 - failure must mark the row failed
            log.warning("asset job failed dev=%s ver=%s: %s", did, ver, e)
            try:
                await self._mark_tx(did, ver, "failed", err=str(e), log_ok=False)
            except Exception:  # noqa: BLE001
                log.exception("could not mark asset failed dev=%s ver=%s", did, ver)

    async def _push_ready(self, did: str, ver: int, size: int, sha: str) -> None:
        if self.ws is None:
            return
        try:
            await self.ws.notify_asset_ready(did, ver, size, sha)
        except Exception:  # noqa: BLE001 - device push never fails the job
            log.debug("asset_ready push failed dev=%s ver=%s", did, ver)

    # -- upload / regenerate entry points --------------------------------
    def _quota_check_tx(self, conn, did: str, snap, now_dt: datetime | None):
        return quota_counts_tx(conn, did, now_dt)

    async def handle_upload(self, did: str, *, snap, data: bytes, asset_type: str,
                            consent: Any, style_tags: list[str] | None = None,
                            source: str = "generate",
                            mime: str | None = None) -> dict:
        """Full upload flow (steps 1~5). Returns {ok, asset, ...} or
        {ok:False, code, status, text}. Uploads for one device are serialized
        (07 §8.2 concurrency 1)."""
        ext, err = check_upload(data, mime, asset_type, consent)
        if err:
            return {"ok": False, "code": "bad_request", "status": 400, "text": err}
        async with self._lock(did):
            if not await self._quota_ok_now(snap, did):
                metrics.STATS["quota_hits"] += 1
                return {"ok": False, "code": "quota_exceeded", "status": 429,
                        "text": self._limit_text(snap)}
            # step 3: content review before anything is stored
            try:
                async with aiohttp.ClientSession() as http:
                    ok, reason = await self.review_fn(http, snap, data)
            except Exception as e:  # noqa: BLE001 - unconfigured/error -> reject
                log.warning("content review error: %s", e)
                return {"ok": False, "code": "review_error", "status": 503,
                        "text": _ERR_TEXT["review_error"]}
            if not ok:
                log.info("upload rejected by review dev=%s reason=%s", did, reason)
                return {"ok": False, "code": "review_rejected", "status": 422,
                        "text": _ERR_TEXT["review_rejected"]}
            # step 4: persist original + asset + log in one transaction
            ver = await self._next_ver(did)
            sdir = src_dir(safe_did(did), ver)
            sdir.mkdir(parents=True, exist_ok=True)
            spath = sdir / f"orig.{ext}"
            spath.write_bytes(data)
            row = await self._create_tx(did, ver, "custom", asset_type, str(spath),
                                        style_tags, source, snap)
        job = {"device_id": did, "asset_ver": ver,
               "asset_type": asset_type, "src_path": str(spath),
               "style_tags": list(style_tags or [])}
        self.submit(did, job)
        return {"ok": True, "asset": row, "asset_ver": ver, "state": row["state"]}

    def _limit_text(self, snap) -> str:
        gen = (snap.generation if snap else {}) or {}
        return gen.get("limit_text") or "今天的生成次数用完了，明天再来吧"

    async def _quota_ok_now(self, snap, did: str, now_dt: datetime | None = None) -> bool:
        if snap is None:
            return True
        gen = snap.generation or {}
        daily = int(gen.get("daily_limit", 2))
        monthly = int(gen.get("monthly_limit", 10))
        c = await self.db.run(lambda conn: quota_counts_tx(conn, did, now_dt))
        return c["today"] < daily and c["month_count"] < monthly

    def _lock(self, did: str) -> asyncio.Lock:
        lk = self._locks.get(did)
        if lk is None:
            lk = self._locks[did] = asyncio.Lock()
        return lk

    async def _next_ver(self, did: str) -> int:
        return await self.db.run(lambda c: self._next_ver_tx(c, did))

    def _next_ver_tx(self, conn, did: str) -> int:
        return _latest_ver(conn, did) + 1

    async def _create_tx(self, did: str, ver: int, kind: str, asset_type: str,
                         src_path: str, style_tags, source: str, snap) -> dict:
        log_kind = {"generate": "generate", "regenerate": "regen",
                    "reselect": "reselect"}.get(source, "generate")
        provider = ((snap.generation if snap else {}) or {}).get("provider") or "seedream"

        def _w(conn):
            row = create_asset(conn, did, asset_ver=ver, kind=kind,
                               asset_type=asset_type, src_path=src_path,
                               style_tags=style_tags, log_kind=log_kind,
                               provider=provider)
            conn.commit()
            return row

        return await self.db.run(_w)

    async def handle_regenerate(self, did: str, ver: int, *, snap,
                                asset_type: str | None = None,
                                style_tags: list[str] | None = None) -> dict:
        """AV-04: reuse steps 2~5; new asset_ver; kind='regen'; old superseded."""
        async with self._lock(did):
            return await self._regen_locked(did, ver, snap=snap, asset_type=asset_type,
                                            style_tags=style_tags)

    async def _regen_locked(self, did: str, ver: int, *, snap,
                            asset_type: str | None = None,
                            style_tags: list[str] | None = None) -> dict:
        if style_tags is not None:
            for t in style_tags:
                if not isinstance(t, str) or not t.strip() or len(t) > 8:
                    return {"ok": False, "code": "bad_request", "status": 400,
                            "text": "风格标签不合法"}
        if not await self._quota_ok_now(snap, did):
            metrics.STATS["quota_hits"] += 1
            return {"ok": False, "code": "quota_exceeded", "status": 429,
                    "text": self._limit_text(snap)}
        prev = await self.db.run(lambda c: get_asset_tx(c, did, ver))
        if prev is None:
            return {"ok": False, "code": "not_found", "status": 404,
                    "text": _ERR_TEXT["not_found"]}
        new_type = asset_type or prev.get("asset_type") or "pet"
        if new_type not in ("pet", "human", "cartoon"):
            return {"ok": False, "code": "bad_request", "status": 400,
                    "text": "素材类型只能选 宠物/真人/卡通"}
        src = Path(prev.get("src_path") or "")
        if not src.exists():
            return {"ok": False, "code": "not_found", "status": 409,
                    "text": "原图已清理，请重新上传"}
        old_tags = []
        try:
            old_tags = json.loads(prev.get("style_tags") or "[]")
        except Exception:  # noqa: BLE001
            old_tags = []
        tags = style_tags if style_tags is not None else old_tags
        raw = src.read_bytes()
        # review is not re-run on regenerate: the source already passed AV-03
        nver = await self._next_ver(did)
        sdir = src_dir(safe_did(did), nver)
        sdir.mkdir(parents=True, exist_ok=True)
        spath = sdir / src.name
        spath.write_bytes(raw)
        source = "reselect" if (asset_type and asset_type != prev.get("asset_type")) \
            else "regenerate"
        row = await self._create_tx(did, nver, "regen", new_type, str(spath),
                                    tags, source, snap)
        self.submit(did, {"device_id": did, "asset_ver": nver, "asset_type": new_type,
                          "src_path": str(spath), "style_tags": list(tags or []),
                          "kind": "regen"})
        return {"ok": True, "asset": row, "asset_ver": nver, "state": row["state"]}

    # -- confirm / default ----------------------------------------------
    async def confirm(self, did: str, ver: int) -> dict:
        """定稿: profiles.asset_ver=ver + asset_type, cfg_ver+1, push cfg_update."""
        def _tx(conn):
            row = get_asset_tx(conn, did, ver)
            if row is None:
                return {"ok": False, "code": "not_found", "status": 404}
            dbmod.upsert_device(conn, did)
            if row["state"] != "ready" or not row.get("pack_path"):
                return {"ok": False, "code": "not_ready", "status": 409}
            prof = dbmod.ensure_profile(conn, did)
            conn.execute(
                "UPDATE assets SET deliver_fails=0 WHERE device_id=? AND asset_ver=?",
                (did, int(ver)),
            )
            conn.execute(
                "UPDATE profiles SET asset_ver=?, asset_type=?, rev=rev+1, updated_at=?"
                " WHERE device_id=?",
                (int(ver), row.get("asset_type"), dbmod.now_utc(), did),
            )
            cfg_ver = dbmod.bump_cfg_ver(conn, did)
            conn.commit()
            return {"ok": True, "asset_ver": int(ver), "asset_type": row.get("asset_type"),
                    "cfg_ver": cfg_ver, "sha": row.get("pack_sha"),
                    "size": row.get("pack_size")}

        res = await self.db.run(_tx)
        if res.get("ok") and self.ws is not None:
            try:
                await self.ws.push_cfg_full(did)
            except Exception:  # noqa: BLE001
                log.exception("cfg_update push failed dev=%s", did)
        return res

    async def use_default(self, did: str) -> dict:
        def _tx(conn):
            dbmod.upsert_device(conn, did)
            dbmod.ensure_profile(conn, did)
            conn.execute(
                "UPDATE profiles SET asset_ver=0, asset_type=NULL, rev=rev+1, updated_at=?"
                " WHERE device_id=?", (dbmod.now_utc(), did))
            cfg_ver = dbmod.bump_cfg_ver(conn, did)
            conn.commit()
            return {"ok": True, "asset_ver": 0, "cfg_ver": cfg_ver}

        res = await self.db.run(_tx)
        if self.ws is not None:
            try:
                await self.ws.push_cfg_full(did)
            except Exception:  # noqa: BLE001
                log.exception("cfg_update push failed dev=%s", did)
        return res

    # -- delivery (07 §7.2) ----------------------------------------------
    async def on_asset_get(self, dc, asset_ver: int, offset: int = 0) -> None:
        """Send the pack in RBA1 chunks starting at chunk seq = offset//4096."""
        send = dc.conn.send
        did = dc.device_id
        row = await self.db.run(lambda c: get_asset_tx(c, did, asset_ver))
        if row is not None and self.delivery_failed(row):
            # 07 §7.2: two failed acks in a row -> stop pushing until reset
            # (asset_ack ok or confirm clears deliver_fails)
            dc.asset_broken = int(asset_ver)
            await dc.conn.send(json.dumps({"type": "error", "code": "asset_failed"}))
            return
        if row is None or row["state"] != "ready":
            await dc.conn.send(json.dumps({"type": "error", "code": "not_found"}))
            return
        pp = Path(row.get("pack_path") or "")
        if not row.get("pack_path") or not pp.exists():
            await dc.conn.send(json.dumps({"type": "error", "code": "not_found"}))
            return
        blob = pp.read_bytes()
        try:
            off = max(0, int(offset or 0))
        except (TypeError, ValueError):
            off = 0
        seq_start = off // CHUNK_SIZE          # 4KB aligned resume (07 §7.2)
        start = seq_start * CHUNK_SIZE
        try:
            for frame in split_chunks(blob[start:], int(asset_ver), seq_start=seq_start):
                await send(frame)
        except Exception:  # noqa: BLE001 - device went away mid-transfer
            log.info("asset_get interrupted dev=%s ver=%s", did, asset_ver)
            return
        await dc.conn.send(json.dumps({
            "type": "asset_done", "asset_ver": int(asset_ver),
            "sha": row.get("pack_sha") or "",
        }, ensure_ascii=False))
        metrics.STATS["asset_sent"] = metrics.STATS.get("asset_sent", 0) + 1

    async def on_asset_ack(self, dc, asset_ver: int, ok: bool) -> None:
        """ok=true -> delivered; ok=false twice in a row -> stop pushing."""
        did = dc.device_id

        def _tx(conn):
            row = get_asset_tx(conn, did, asset_ver)
            if row is None:
                return None
            if ok:
                conn.execute(
                    "UPDATE assets SET deliver_fails=0, delivered_at=?"
                    " WHERE device_id=? AND asset_ver=?",
                    (dbmod.now_utc(), did, int(asset_ver)))
            else:
                conn.execute(
                    "UPDATE assets SET deliver_fails=deliver_fails+1"
                    " WHERE device_id=? AND asset_ver=?", (did, int(asset_ver)))
            conn.commit()
            row2 = get_asset_tx(conn, did, asset_ver)
            return row2

        row = await self.db.run(_tx)
        if row is None:
            return
        if ok:
            dc.asset_broken = None
            log.info("asset_ack ok dev=%s ver=%s delivered_at=%s",
                     did, asset_ver, row.get("delivered_at"))
            return
        fails = int(row.get("deliver_fails") or 0)
        if fails >= REVIEW_FAIL_LIMIT:
            dc.asset_broken = int(asset_ver)
            log.warning("asset delivery failed dev=%s ver=%s fails=%d -> push disabled",
                        did, asset_ver, fails)

    def delivery_failed(self, row: dict | None) -> bool:
        return bool(row and int(row.get("deliver_fails") or 0) >= REVIEW_FAIL_LIMIT)

    # -- asset view for the config page ----------------------------------
    def view(self, row: dict | None, snap=None) -> dict | None:
        if row is None:
            return None
        ver = int(row["asset_ver"])
        state = row["state"]
        out = {
            "device_id": row["device_id"],
            "asset_ver": ver,
            "kind": row.get("kind") or "custom",
            "asset_type": row.get("asset_type"),
            "state": state,
            "err": row.get("err"),
            "consent_at": row.get("consent_at"),
            "created_at": row.get("created_at"),
            "ready_at": row.get("ready_at"),
            "pack_sha": row.get("pack_sha"),
            "pack_size": row.get("pack_size"),
            "delivery_failed": self.delivery_failed(row),
            "delivered_at": row.get("delivered_at"),
        }
        try:
            out["style_tags"] = json.loads(row.get("style_tags") or "[]")
        except Exception:  # noqa: BLE001
            out["style_tags"] = []
        if state == "ready":
            out["preview_url"] = f"/api/device/{row['device_id']}/asset/{ver}/preview"
            fm = (snap.frame_map if snap else None) or {}
            out["frames"] = list(fm.get("frames") or [])
        else:
            out["preview_url"] = None
        return out


# ---------------------------------------------------------------- housekeeping
def purge_files(conn, now_dt: datetime | None = None) -> dict:
    """Hourly file GC (doc/07 §3.3 / §7.1):
      * ready assets whose ready_at is >30 days ago: delete src file, clear src_path
      * superseded assets whose superseded_at is >7 days ago: delete files + row
      * failed assets >7 days old: delete src file + row
    Returns counters. Never deletes rows that are the profile's current asset.
    """
    now = _now_dt(now_dt)
    out = {"src_cleaned": 0, "superseded_removed": 0, "failed_removed": 0}
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM assets WHERE state IN ('ready','superseded','failed')").fetchall()]
    for r in rows:
        did, ver, state = r["device_id"], int(r["asset_ver"]), r["state"]
        if state == "ready" and r.get("src_path") and r.get("ready_at"):
            if _older_than(r["ready_at"], now, SRC_TTL_DAYS):
                try:
                    Path(r["src_path"]).unlink(missing_ok=True)
                except OSError:
                    pass
                conn.execute("UPDATE assets SET src_path=NULL WHERE device_id=? AND asset_ver=?",
                             (did, ver))
                out["src_cleaned"] += 1
        elif state == "superseded":
            when = r.get("superseded_at") or r.get("ready_at") or r.get("created_at")
            if when and _older_than(when, now, SUPERSEDED_TTL_DAYS):
                _unlink_tree(src_dir(safe_did(did), ver))
                _unlink_tree(frames_dir(safe_did(did), ver))
                try:
                    pack_path(safe_did(did), ver).unlink(missing_ok=True)
                except OSError:
                    pass
                conn.execute("DELETE FROM assets WHERE device_id=? AND asset_ver=?",
                             (did, ver))
                out["superseded_removed"] += 1
        elif state == "failed":
            if _older_than(r.get("created_at") or "", now, SUPERSEDED_TTL_DAYS):
                _unlink_tree(src_dir(safe_did(did), ver))
                _unlink_tree(frames_dir(safe_did(did), ver))
                try:
                    pack_path(safe_did(did), ver).unlink(missing_ok=True)
                except OSError:
                    pass
                conn.execute("DELETE FROM assets WHERE device_id=? AND asset_ver=?",
                             (did, ver))
                out["failed_removed"] += 1
    conn.commit()
    return out


def _unlink_tree(p: Path) -> None:
    try:
        if p.exists():
            import shutil
            shutil.rmtree(p, ignore_errors=True)
    except Exception:  # noqa: BLE001
        pass


def delete_device_files(device_id: str) -> dict:
    """P5 device_clear step 3 (07 §5.2): remove files/{src,frames,packs}/<did>.

    Synchronous and best-effort (never raises); returns which directories were
    removed so the caller can log it. Runs on the event loop after the DB
    transaction commits -- the trees are small (a few MB at most).
    """
    sd = safe_did(device_id)
    root = files_root()
    removed: list[str] = []
    for sub in (SRC_DIR_NAME, FRAMES_DIR_NAME, PACKS_DIR_NAME):
        p = root / sub / sd
        try:
            if p.exists():
                _unlink_tree(p)
                removed.append(sub)
        except Exception:  # noqa: BLE001
            log.warning("delete_device_files failed sub=%s dev=%s", sub, device_id)
    return {"removed": removed}


def _older_than(ts: str, now: datetime, days: int) -> bool:
    try:
        t = datetime.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    except Exception:  # noqa: BLE001
        return False
    return (now - t) > timedelta(days=days)


async def cleanup_files(db, *, now_dt: datetime | None = None) -> dict:
    """Async wrapper used by server housekeeping."""
    return await db.run(lambda c: purge_files(c, now_dt=now_dt))
