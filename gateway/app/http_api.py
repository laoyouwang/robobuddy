"""Config-page HTTP API on 8788 (doc/07 §8.2, 06 §6 / §7).

Routes (P2):
  POST /api/pair/claim                  pair code -> binding + token + session cookie
  GET  /api/session                     current session + device summary
  GET  /api/device/{did}                device home: online/bat/vbus/fw/cfg_ver/profile
  GET  /api/device/{did}/profile        user config (three blocks)
  PUT  /api/device/{did}/profile        update user config -> cfg_ver+1 -> cfg_update
  GET  /api/voices                      voice list (S-04)
  POST /api/device/{did}/show_qr        remote re-issue pair code (online only, 06 11.21)
  POST /api/device/{did}/unbind         revoke binding, keep memory (06 11.25)
  GET  /api/device/{did}/legacy_hint    revoked history + memories hint (06 11.41)
  GET  /api/device/{did}/state          light poll: online + battery (5s)
  GET  /health                          (kept from P0)

Asset / quota endpoints (P4): POST /asset, GET /asset/{ver}, /preview,
/regenerate, /confirm, /default, /quota (assets.py).

Auth: cookie `rb_sid` -> web_sessions -> active binding for the same device.
Errors: {"error":"<code>","text":"<中文>"} (07 §8.2). Auth is checked in each
handler (not middleware) so 401 and 403 (a session for another device) can be
told apart; the session row is resolved once per request in `_ctx`.
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any

import aiohttp.web as web

from . import assets as assetmod
from . import db as dbmod
from . import pairing
from .config import ASSET_TYPES, AUDIENCES, PERSONAS
from .pairing import PairGuard

log = logging.getLogger("gateway.http_api")

COOKIE = "rb_sid"

OK_TEXT = {
    "bad_request": "请求有误，请检查后重试",
    "unauthorized": "请重新扫码绑定",
    "forbidden": "会话与设备不匹配，请重新扫码",
    "not_found": "设备不存在",
    "offline": "设备离线，请长按设备屏幕 → 重新出码",
    "not_implemented": "该功能尚未开放",
    "rate_limited": "操作太频繁，请稍后再试",
    "quota_exceeded": "今天的生成次数用完了，明天再来吧",
    "review_rejected": "这张图片没有通过内容审核，请换一张试试",
    "review_error": "图片审核服务暂时不可用，请稍后再试",
    "busy": "形象正在生成中，请稍候",
    "not_ready": "形象还在生成中",
    "asset_failed": "形象下发失败",
}

# ---- profile validation (06 6.1~6.3) ---------------------------------------
PROFILE_FIELDS = (
    "avatar_name", "persona", "catchphrase", "voice", "asset_type",
    "owner_nickname", "owner_gender", "audience", "volume",
)
GENDERS = ("male", "female", "undisclosed")


def _err(code: str, status: int, text: str | None = None) -> web.Response:
    return web.json_response(
        {"error": code, "text": text or OK_TEXT.get(code, "")},
        status=status,
    )


def _clean_str(v: Any) -> str:
    return str(v).strip() if v is not None else ""


def validate_profile(patch: dict, snap) -> tuple[dict, list[str]]:
    """Validate a partial profile update against 06 6.1~6.3.

    Returns (cleaned_values, field_errors). Unknown keys are ignored; a
    missing key means "keep the stored value" (PUT here is a patch).
    """
    out: dict[str, Any] = {}
    errs: list[str] = []

    def _text_len(s: str) -> int:
        return len(s)

    if "avatar_name" in patch:
        v = _clean_str(patch["avatar_name"])
        if not v:
            errs.append("形象名不能为空")
        elif _text_len(v) > 8:
            errs.append("形象名最多 8 个字")
        out["avatar_name"] = v

    if "persona" in patch:
        v = _clean_str(patch["persona"])
        if v not in PERSONAS:
            errs.append("性格只能从 4 种中选择")
        out["persona"] = v

    if "catchphrase" in patch:
        v = _clean_str(patch["catchphrase"])
        if _text_len(v) > 10:
            errs.append("口头禅最多 10 个字")
        out["catchphrase"] = v

    if "voice" in patch:
        v = _clean_str(patch["voice"])
        if v and v not in {x.get("id") for x in snap.voices}:
            errs.append("音色不在可选清单内")
        out["voice"] = v or None

    if "asset_type" in patch:
        v = _clean_str(patch["asset_type"])
        if v == "" or v is None:
            out["asset_type"] = None
        elif v not in ASSET_TYPES:
            errs.append("素材类型只能选 宠物/真人/卡通")
        else:
            out["asset_type"] = v

    if "owner_nickname" in patch:
        v = _clean_str(patch["owner_nickname"])
        if not v:
            errs.append("昵称不能为空")
        elif _text_len(v) > 12:
            errs.append("昵称最多 12 个字")
        out["owner_nickname"] = v

    if "owner_gender" in patch:
        v = _clean_str(patch["owner_gender"])
        if v not in GENDERS:
            errs.append("性别只能是 男/女/不告知")
        out["owner_gender"] = v

    if "audience" in patch:
        v = _clean_str(patch["audience"])
        if v not in AUDIENCES:
            errs.append("人群类型不在可选范围内")
        out["audience"] = v

    if "volume" in patch:
        v = patch["volume"]
        try:
            if isinstance(v, bool) or isinstance(v, float) or not str(v).strip().lstrip("-").isdigit():
                raise ValueError
            iv = int(v)
            if not (0 <= iv <= 100):
                raise ValueError
        except (TypeError, ValueError):
            errs.append("音量需为 0~100 的整数")
        else:
            out["volume"] = iv

    return out, errs


# ---------------------------------------------------------------- ctx helpers
class ApiCtx:
    """Resolves the cookie session + device row once per request."""

    def __init__(self, request: web.Request):
        self.request = request
        self.app_ctx = request.app["ctx"]
        self.db = self.app_ctx["db"]
        self.cfg = self.app_ctx["cfg"]
        self.registry = self.app_ctx["registry"]
        self.ws = self.app_ctx.get("ws")
        self.assets = self.app_ctx.get("assets")
        self.guard: PairGuard = self.app_ctx.get("pair_guard") or PairGuard()
        self.sid = request.cookies.get(COOKIE)

    def snap(self):
        return self.cfg.snap() if self.cfg.loaded() else None

    async def session(self) -> dict | None:
        if not self.sid:
            return None
        return await self.db.run(lambda c: pairing.verify_web_session(c, self.sid))

    async def device(self, did: str) -> dict | None:
        return await self.db.run(lambda c: dbmod.get_device(c, did))

    async def guarded(self, did: str) -> tuple[dict | None, web.Response | None]:
        """Session + device ownership. Returns (session, error_response)."""
        sess = await self.session()
        if sess is None:
            return None, _err("unauthorized", 401)
        if sess["device_id"] != did:
            return None, _err("forbidden", 403)
        dev = await self.device(did)
        if dev is None:
            return None, _err("not_found", 404)
        return sess, None


def _device_state(registry, did: str) -> dict:
    online = registry.online(did)
    bat = registry.bat_of(did) if online else None
    return {
        "online": online,
        "bat": bat[0] if bat else None,
        "vbus": bat[1] if bat else None,
        "bat_at": int(bat[2]) if bat else None,
    }


def _profile_view(prof: dict, snap) -> dict:
    return {
        "avatar_name": prof["avatar_name"],
        "persona": prof["persona"],
        "catchphrase": prof["catchphrase"] or "",
        "voice": prof.get("voice") or snap.default_voice(),
        "asset_type": prof.get("asset_type"),
        "asset_ver": prof["asset_ver"],
        "owner_nickname": prof["owner_nickname"],
        "owner_gender": prof["owner_gender"],
        "audience": prof["audience"],
        "volume": prof["volume"],
        "updated_at": prof.get("updated_at"),
        "rev": prof.get("rev", 1),
        "setup_done": bool((prof.get("owner_nickname") or "").strip()),
    }


# ---------------------------------------------------------------- handlers
async def health(request: web.Request) -> web.Response:
    ctx = request.app["ctx"]
    db: dbmod.DB = ctx["db"]
    db_ok = False
    try:
        db_ok = await db.run(lambda c: c.execute("SELECT 1").fetchone()[0] == 1)
    except Exception:  # noqa: BLE001
        db_ok = False
    cfg = ctx.get("cfg")
    snap = cfg.snap() if (cfg is not None and cfg.loaded()) else None
    return web.json_response({
        "ok": True, "service": "robobuddy-gateway", "api": True,
        "uptime_s": round(time.time() - ctx["started_at"]),
        "db_ok": db_ok, "online_devices": ctx["registry"].online_devices,
        "review_provider": ((snap.generation or {}).get("review_provider")
                            if snap else None),
    })


async def pair_claim(request: web.Request) -> web.Response:
    """POST /api/pair/claim {did, k} -> binding + token + session cookie."""
    api = ApiCtx(request)
    try:
        body = await request.json()
    except (json.JSONDecodeError, ValueError):
        return _err("bad_request", 400)
    if not isinstance(body, dict):
        return _err("bad_request", 400)
    did = _clean_str(body.get("did"))[:64]
    k = _clean_str(body.get("k"))[:16]
    if not did or not k:
        return _err("bad_request", 400, "缺少设备号或绑定码")
    snap = api.snap()
    sec = snap.security if snap else {}
    client_info = (request.headers.get("User-Agent") or "")[:200] or None

    res = await api.db.run(lambda c: pairing.claim(
        c, did, k, guard=api.guard, security=sec, client_info=client_info))

    if not res.get("ok"):
        return _err(res.get("error", "unauthorized"), int(res.get("status", 401)),
                    res.get("text"))

    # device online -> bind_ok{token} + full cfg_update (doc/07 §8.1)
    if api.ws is not None:
        try:
            await api.ws.notify_bound(did, res["token"])
        except Exception:  # noqa: BLE001 - device push must not fail the claim
            log.exception("notify_bound failed dev=%s", did)

    resp = web.json_response({
        "device_id": did,
        "ok": True,
        "setup_done": res["setup_done"],
        "cfg_ver": res["cfg_ver"],
    })
    max_age = int(sec.get("web_session_ttl_h", 24)) * 3600
    resp.set_cookie(COOKIE, res["sid"], max_age=max_age, path="/",
                    httponly=True, samesite="Lax", secure=_is_https(request))
    return resp


def _is_https(request: web.Request) -> bool:
    """Secure flag: direct TLS or behind Nginx (X-Forwarded-Proto: https)."""
    proto = (request.headers.get("X-Forwarded-Proto") or "").lower()
    return proto == "https" or request.scheme == "https"


async def session_info(request: web.Request) -> web.Response:
    api = ApiCtx(request)
    sess = await api.session()
    if sess is None:
        return _err("unauthorized", 401)
    did = sess["device_id"]
    snap = api.snap()

    def _tx(conn):
        dev = dbmod.get_device(conn, did)
        prof = dbmod.ensure_profile(conn, did)
        hint = pairing.legacy_hint(conn, did)
        return dev, prof, hint

    dev, prof, hint = await api.db.run(_tx)
    if dev is None:
        return _err("not_found", 404)
    st = _device_state(api.registry, did)
    return web.json_response({
        "device_id": did,
        "expires_at": sess["expires_at"],
        "setup_done": bool((prof.get("owner_nickname") or "").strip()),
        "legacy_hint": hint,
        "profile": _profile_view(prof, snap),
        "device": {"online": st["online"], "bat": st["bat"], "vbus": st["vbus"],
                   "fw": dev.get("fw"), "cfg_ver": dev["cfg_ver"]},
        "avatar_preview_url": _avatar_url(dev, prof, snap),
    })


async def get_device(request: web.Request) -> web.Response:
    api = ApiCtx(request)
    did = request.match_info["did"]
    _sess, err = await api.guarded(did)
    if err is not None:
        return err
    snap = api.snap()
    dev, prof, latest = await api.db.run(lambda c: (
        dbmod.get_device(c, did), dbmod.ensure_profile(c, did),
        assetmod.get_asset_tx(c, did)))
    st = _device_state(api.registry, did)
    svc = api.assets
    latest_view = None
    if latest is not None:
        if svc is None:
            svc = assetmod.AssetService(db=api.db, cfg=api.cfg)
        latest_view = svc.view(latest, snap)
        latest_view["is_current"] = int(prof.get("asset_ver") or 0) == int(
            latest["asset_ver"])
    return web.json_response({
        "device_id": did,
        "online": st["online"],
        "bat": st["bat"],
        "vbus": st["vbus"],
        "bat_at": st["bat_at"],
        "fw": dev.get("fw"),
        "cfg_ver": dev["cfg_ver"],
        "state": dev["state"],
        "profile": _profile_view(prof, snap),
        "avatar_preview_url": _avatar_url(dev, prof, snap),
        "default_asset_ver": snap.default_asset["asset_ver"] if snap else None,
        "asset_url": f"/api/device/{did}/asset/{prof['asset_ver']}/preview"
        if prof["asset_ver"] else None,
        "asset": latest_view,
    })


def _avatar_url(dev: dict, prof: dict, snap) -> str:
    """Current avatar preview: the confirmed custom asset (P4) or the default svg."""
    ver = prof.get("asset_ver") or 0
    if ver:
        return f"/api/device/{dev['device_id']}/asset/{ver}/preview"
    return "/static/default-avatar.svg"


async def get_profile(request: web.Request) -> web.Response:
    api = ApiCtx(request)
    did = request.match_info["did"]
    _sess, err = await api.guarded(did)
    if err is not None:
        return err
    prof = await api.db.run(lambda c: dbmod.ensure_profile(c, did))
    return web.json_response(_profile_view(prof, api.snap()))


async def put_profile(request: web.Request) -> web.Response:
    api = ApiCtx(request)
    did = request.match_info["did"]
    _sess, err = await api.guarded(did)
    if err is not None:
        return err
    snap = api.snap()
    if snap is None:
        return _err("bad_request", 503, "系统配置不可用")
    try:
        body = await request.json()
    except (json.JSONDecodeError, ValueError):
        return _err("bad_request", 400)
    if not isinstance(body, dict):
        return _err("bad_request", 400)

    patch = {k: body[k] for k in PROFILE_FIELDS if k in body}
    if not patch:
        return _err("bad_request", 400, "没有可更新的字段")
    vals, errs = validate_profile(patch, snap)
    if errs:
        return web.json_response(
            {"error": "bad_request", "text": "；".join(errs), "fields": errs},
            status=400,
        )

    def _tx(conn):
        prof = dbmod.ensure_profile(conn, did)
        cols = ", ".join(f"{k}=?" for k in vals)
        conn.execute(
            f"UPDATE profiles SET {cols}, rev=rev+1, updated_at=? WHERE device_id=?",
            (*vals.values(), dbmod.now_utc(), did),
        )
        cfg_ver = dbmod.bump_cfg_ver(conn, did)
        conn.commit()
        return dbmod.ensure_profile(conn, did), cfg_ver

    prof, cfg_ver = await api.db.run(_tx)
    if api.ws is not None:
        try:
            await api.ws.push_cfg_full(did)
        except Exception:  # noqa: BLE001
            log.exception("cfg_update push failed dev=%s", did)
    log.info("profile updated dev=%s cfg_ver=%s fields=%s", did, cfg_ver, sorted(vals))
    out = _profile_view(prof, snap)
    out["cfg_ver"] = cfg_ver
    return web.json_response(out)


async def get_voices(request: web.Request) -> web.Response:
    api = ApiCtx(request)
    if await api.session() is None:
        return _err("unauthorized", 401)
    snap = api.snap()
    return web.json_response({"voices": snap.voices if snap else []})


async def show_qr(request: web.Request) -> web.Response:
    """POST /api/device/{did}/show_qr (06 11.21): online only, else 409."""
    api = ApiCtx(request)
    did = request.match_info["did"]
    _sess, err = await api.guarded(did)
    if err is not None:
        return err
    dc = api.registry.conns.get(did)
    if dc is None or dc.proto < 2:
        return _err("offline", 409)
    snap = api.snap()
    ttl = int((snap.security if snap else {}).get("pair_code_ttl_s", 300))
    k = await api.db.run(lambda c: _issue_code(c, did, ttl))
    pushed = False
    if api.ws is not None:
        pushed = await api.ws.notify_show_qr(did, k)
    if not pushed:
        return _err("offline", 409)
    return web.json_response({"ok": True, "k": k})


def _issue_code(conn, did: str, ttl: int) -> str:
    k = pairing.issue_pair_code(conn, did, ttl)
    conn.commit()
    return k


async def unbind(request: web.Request) -> web.Response:
    """POST /api/device/{did}/unbind (06 11.25): revoke token, keep memory."""
    api = ApiCtx(request)
    did = request.match_info["did"]
    _sess, err = await api.guarded(did)
    if err is not None:
        return err

    def _tx(conn):
        out = pairing.unbind(conn, did)
        conn.commit()
        return out

    res = await api.db.run(_tx)
    pushed = False
    if api.ws is not None:
        pushed = await api.ws.notify_unbind(did)
    return web.json_response({"ok": True, "device_id": did, "online_notified": pushed,
                              "cfg_ver": res["cfg_ver"]})


async def legacy_hint(request: web.Request) -> web.Response:
    api = ApiCtx(request)
    did = request.match_info["did"]
    _sess, err = await api.guarded(did)
    if err is not None:
        return err
    return web.json_response(await api.db.run(lambda c: pairing.legacy_hint(c, did)))


async def device_state(request: web.Request) -> web.Response:
    api = ApiCtx(request)
    did = request.match_info["did"]
    _sess, err = await api.guarded(did)
    if err is not None:
        return err
    st = _device_state(api.registry, did)
    return web.json_response({
        "online": st["online"], "bat": st["bat"], "vbus": st["vbus"],
        "bat_at": st["bat_at"],
    })


# ---------------------------------------------------------------- assets (P4)
ASSET_FILE_MAX = 12 * 1024 * 1024


async def _read_upload(request: web.Request) -> tuple[bytes | None, str | None, dict]:
    """Parse a multipart upload. Returns (image_bytes, mime, fields)."""
    if request.content_type not in ("multipart/form-data",):
        return None, None, {}
    fields: dict[str, str] = {}
    data: bytes | None = None
    mime: str | None = None
    try:
        reader = await request.multipart()
    except Exception:  # noqa: BLE001
        return None, None, fields
    while True:
        try:
            part = await reader.next()
        except Exception:  # noqa: BLE001
            break
        if part is None:
            break
        name = part.name or ""
        if name == "image":
            mime = part.headers.get("Content-Type") or (
                getattr(part, "content_type", None))
            chunks = bytearray()
            while True:
                b = await part.read_chunk(65536)
                if not b:
                    break
                chunks += b
                if len(chunks) > ASSET_FILE_MAX:
                    break
            data = bytes(chunks)
        else:
            try:
                fields[name] = (await part.text()).strip()
            except Exception:  # noqa: BLE001
                fields[name] = ""
    return data, mime, fields


def _asset_error(res: dict) -> web.Response:
    code = res.get("code") or "bad_request"
    status = int(res.get("status") or 400)
    text = res.get("text") or OK_TEXT.get(code) or "操作失败，请稍后重试"
    return web.json_response({"error": code, "text": text}, status=status)


def _asset_service(api: ApiCtx, *, need_queue: bool = False) -> assetmod.AssetService:
    if api.assets is not None:
        return api.assets
    if need_queue:
        raise web.HTTPServiceUnavailable(
            text=json.dumps({"error": "not_implemented", "text": OK_TEXT["not_implemented"]},
                            ensure_ascii=False),
            content_type="application/json")
    return assetmod.AssetService(db=api.db, cfg=api.cfg)


async def post_asset(request: web.Request) -> web.Response:
    """POST /api/device/{did}/asset: multipart image + asset_type + consent."""
    api = ApiCtx(request)
    did = request.match_info["did"]
    _sess, err = await api.guarded(did)
    if err is not None:
        return err
    svc = _asset_service(api, need_queue=True)
    snap = api.snap()
    data, mime, fields = await _read_upload(request)
    res = await svc.handle_upload(
        did, snap=snap, data=data, asset_type=(fields.get("asset_type") or "").strip(),
        consent=fields.get("consent"), mime=mime,
        style_tags=_parse_tags(fields.get("style_tags")),
    )
    if not res.get("ok"):
        return _asset_error(res)
    row = res["asset"]
    return web.json_response({"ok": True, "asset": svc.view(row, snap),
                              "asset_ver": res["asset_ver"], "state": row["state"]},
                             status=202)


def _parse_tags(raw: Any) -> list[str] | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, list):
        return [str(x).strip() for x in raw][:3]
    s = str(raw).strip()
    if not s:
        return None
    if s.startswith("["):
        try:
            return [str(x).strip() for x in json.loads(s)][:3]
        except Exception:  # noqa: BLE001
            return None
    return [p.strip() for p in s.replace("，", ",").split(",") if p.strip()][:3]


async def get_asset(request: web.Request) -> web.Response:
    """GET /api/device/{did}/asset/{ver}: generation state + preview URL."""
    api = ApiCtx(request)
    did = request.match_info["did"]
    _sess, err = await api.guarded(did)
    if err is not None:
        return err
    try:
        ver = int(request.match_info["ver"])
    except (TypeError, ValueError):
        return _err("bad_request", 400)
    svc = _asset_service(api)
    snap = api.snap()
    row = await api.db.run(lambda c: assetmod.get_asset_tx(c, did, ver))
    if row is None:
        return _err("not_found", 404, "形象版本不存在")
    prof = await api.db.run(lambda c: dbmod.ensure_profile(c, did))
    out = svc.view(row, snap)
    out["is_current"] = int(prof.get("asset_ver") or 0) == ver
    return web.json_response(out)


async def asset_preview(request: web.Request) -> web.Response:
    """GET /api/device/{did}/asset/{ver}/preview: base frame JPEG of a ready asset."""
    api = ApiCtx(request)
    did = request.match_info["did"]
    _sess, err = await api.guarded(did)
    if err is not None:
        return err
    try:
        ver = int(request.match_info["ver"])
    except (TypeError, ValueError):
        return _err("bad_request", 400)
    row = await api.db.run(lambda c: assetmod.get_asset_tx(c, did, ver))
    if row is None or row.get("state") != "ready":
        return _err("not_found", 404, "形象版本不存在")
    fp = assetmod.frames_dir(assetmod.safe_did(did), ver) / "base.jpg"
    if not fp.exists():
        return _err("not_found", 404, "形象预览不存在")
    return web.Response(body=fp.read_bytes(), content_type="image/jpeg",
                        headers={"Cache-Control": "private, max-age=300"})


async def regenerate_asset(request: web.Request) -> web.Response:
    """POST /api/device/{did}/asset/{ver}/regenerate {asset_type?, style_tags?}."""
    api = ApiCtx(request)
    did = request.match_info["did"]
    _sess, err = await api.guarded(did)
    if err is not None:
        return err
    try:
        ver = int(request.match_info["ver"])
    except (TypeError, ValueError):
        return _err("bad_request", 400)
    try:
        body = await request.json()
    except (json.JSONDecodeError, ValueError):
        body = {}
    if not isinstance(body, dict):
        body = {}
    at = body.get("asset_type")
    at = str(at).strip() if at is not None else None
    if at == "":
        at = None
    tags = None
    if "style_tags" in body and body["style_tags"] is not None:
        tags = _parse_tags(body["style_tags"])
        if tags is None and body["style_tags"] not in ("", []):
            return _err("bad_request", 400, "风格标签不合法")
    svc = _asset_service(api, need_queue=True)
    res = await svc.handle_regenerate(did, ver, snap=api.snap(),
                                      asset_type=at, style_tags=tags)
    if not res.get("ok"):
        return _asset_error(res)
    return web.json_response({"ok": True, "asset": svc.view(res["asset"], api.snap()),
                              "asset_ver": res["asset_ver"], "state": res["state"]},
                             status=202)


async def confirm_asset(request: web.Request) -> web.Response:
    """POST /api/device/{did}/asset/{ver}/confirm: finalize + push cfg_update."""
    api = ApiCtx(request)
    did = request.match_info["did"]
    _sess, err = await api.guarded(did)
    if err is not None:
        return err
    try:
        ver = int(request.match_info["ver"])
    except (TypeError, ValueError):
        return _err("bad_request", 400)
    svc = _asset_service(api, need_queue=True)
    res = await svc.confirm(did, ver)
    if not res.get("ok"):
        return _asset_error(res)
    return web.json_response({"ok": True, "asset_ver": res["asset_ver"],
                              "asset_type": res.get("asset_type"),
                              "cfg_ver": res["cfg_ver"], "sha": res.get("sha"),
                              "size": res.get("size")})


async def asset_default(request: web.Request) -> web.Response:
    """POST /api/device/{did}/asset/default: switch back to the built-in asset."""
    api = ApiCtx(request)
    did = request.match_info["did"]
    _sess, err = await api.guarded(did)
    if err is not None:
        return err
    svc = _asset_service(api, need_queue=True)
    res = await svc.use_default(did)
    return web.json_response({"ok": True, "asset_ver": 0, "cfg_ver": res["cfg_ver"],
                              "asset_type": None})


async def get_quota(request: web.Request) -> web.Response:
    """GET /api/device/{did}/quota: remaining generation quota (day/month)."""
    api = ApiCtx(request)
    did = request.match_info["did"]
    _sess, err = await api.guarded(did)
    if err is not None:
        return err
    snap = api.snap()
    counts = await api.db.run(lambda c: assetmod.quota_counts_tx(c, did))
    return web.json_response(assetmod.quota_view(snap, counts))


async def not_implemented(request: web.Request) -> web.Response:
    """P4 placeholders: still require a valid session (no anonymous probing)."""
    api = ApiCtx(request)
    _sess, err = await api.guarded(request.match_info["did"])
    if err is not None:
        return err
    return _err("not_implemented", 501)


async def not_found(request: web.Request) -> web.Response:
    return web.json_response({"error": "not_found", "text": "接口不存在"}, status=404)


# ---------------------------------------------------------------- app
def build_api_app(ctx: dict) -> web.Application:
    app = web.Application()
    ctx.setdefault("pair_guard", PairGuard())
    app.router.add_get("/health", health)

    app.router.add_post("/api/pair/claim", pair_claim)
    app.router.add_get("/api/session", session_info)
    app.router.add_get("/api/voices", get_voices)
    app.router.add_get("/api/device/{did}", get_device)
    app.router.add_get("/api/device/{did}/profile", get_profile)
    app.router.add_put("/api/device/{did}/profile", put_profile)
    app.router.add_post("/api/device/{did}/show_qr", show_qr)
    app.router.add_post("/api/device/{did}/unbind", unbind)
    app.router.add_get("/api/device/{did}/legacy_hint", legacy_hint)
    app.router.add_get("/api/device/{did}/state", device_state)

    # P4 assets: upload / status / preview / regenerate / confirm / default / quota
    app.router.add_post("/api/device/{did}/asset", post_asset)
    app.router.add_get("/api/device/{did}/asset/{ver}", get_asset)
    app.router.add_get("/api/device/{did}/asset/{ver}/preview", asset_preview)
    app.router.add_post("/api/device/{did}/asset/{ver}/regenerate", regenerate_asset)
    app.router.add_post("/api/device/{did}/asset/{ver}/confirm", confirm_asset)
    app.router.add_post("/api/device/{did}/asset/default", asset_default)
    app.router.add_get("/api/device/{did}/quota", get_quota)

    app.router.add_route("*", "/{tail:.*}", not_found)
    app["ctx"] = ctx
    return app
