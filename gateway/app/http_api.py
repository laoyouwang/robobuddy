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

Asset / quota endpoints belong to P4 (assets.py) and answer 501 for now.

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
    return web.json_response({
        "ok": True, "service": "robobuddy-gateway", "api": True,
        "uptime_s": round(time.time() - ctx["started_at"]),
        "db_ok": db_ok, "online_devices": ctx["registry"].online_devices,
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
    })


async def get_device(request: web.Request) -> web.Response:
    api = ApiCtx(request)
    did = request.match_info["did"]
    _sess, err = await api.guarded(did)
    if err is not None:
        return err
    snap = api.snap()
    dev, prof = await api.db.run(
        lambda c: (dbmod.get_device(c, did), dbmod.ensure_profile(c, did)))
    st = _device_state(api.registry, did)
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
    })


def _avatar_url(dev: dict, prof: dict, snap) -> str:
    """Preview URL placeholder: the default asset has no HTTP asset in P2."""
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

    # P4 owns assets; explicit 501 placeholders keep the contract visible
    app.router.add_post("/api/device/{did}/asset", not_implemented)
    app.router.add_get("/api/device/{did}/asset/{ver}", not_implemented)
    app.router.add_post("/api/device/{did}/asset/{ver}/regenerate", not_implemented)
    app.router.add_post("/api/device/{did}/asset/{ver}/confirm", not_implemented)
    app.router.add_post("/api/device/{did}/asset/default", not_implemented)
    app.router.add_get("/api/device/{did}/quota", not_implemented)

    app.router.add_route("*", "/{tail:.*}", not_found)
    app["ctx"] = ctx
    return app
