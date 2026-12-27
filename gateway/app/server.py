#!/usr/bin/env python3
"""RoboBuddy gateway entry point (doc/07 §2.1).

One Python process, three things:
  1. websockets server on 8787 (device WS; v1 voice protocol today, v2 in P1+)
  2. aiohttp app on 8788 (config-page API; /api/* endpoints arrive in P2)
  3. asyncio background tasks (config mtime watch, housekeeping)

Run:  python -m gateway.app.server   (cwd = repo root)  or  python app/server.py
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import sys
import time
from pathlib import Path

import aiohttp.web as web

# Allow running as a script in both layouts:
#   repo     python gateway/app/server.py   (or python -m gateway.app.server)
#   server   python /opt/robobuddy/app/server.py
if __package__ in (None, ""):
    _pkg = Path(__file__).resolve().parent
    if _pkg.parent.name == "gateway":          # repo layout: gateway/app/
        sys.path.insert(0, str(_pkg.parent.parent))
        __package__ = f"gateway.{_pkg.name}"
    else:                                      # server layout: /opt/robobuddy/app/
        sys.path.insert(0, str(_pkg.parent))
        __package__ = _pkg.name

from . import assets as assetsmod  # noqa: E402
from . import http_api  # noqa: E402
from . import memory  # noqa: E402
from . import metrics  # noqa: E402
from . import pairing  # noqa: E402
from .config import ConfigManager, DEFAULT_CONFIG_PATH  # noqa: E402
from .db import DB  # noqa: E402
from .ws import DeviceRegistry, WsServer  # noqa: E402

log = logging.getLogger("gateway.app")

APP_DIR = Path(os.environ.get("GW_APP_DIR", Path(__file__).resolve().parent))
DATA_DIR = Path(os.environ.get("GW_DATA_DIR", "/opt/robobuddy/data"))
LOG_DIR = Path(os.environ.get("GW_LOG_DIR", "/opt/robobuddy/logs"))
DB_PATH = os.environ.get("DB_PATH", str(DATA_DIR / "robobuddy.db"))
CONFIG_PATH = os.environ.get("CONFIG_PATH") or str(DEFAULT_CONFIG_PATH)
if not Path(CONFIG_PATH).exists() and (APP_DIR / "system_config.json").exists():
    # local/dev run: fall back to the copy shipped inside the package
    CONFIG_PATH = str(APP_DIR / "system_config.json")
# P5 (doc/07 §2.1 / §11.6): wss terminates at Nginx, so the gateway binds
# loopback by default; set GW_HOST=0.0.0.0 explicitly for direct-LAN firmware.
GW_HOST = os.environ.get("GW_HOST", "127.0.0.1")
GW_PORT = int(os.environ.get("GW_PORT", "8787"))
API_HOST = os.environ.get("API_HOST", "127.0.0.1")
API_PORT = int(os.environ.get("API_PORT", "8788"))


# ---------------------------------------------------------------- logging
def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
    except OSError as e:  # local dev: /opt/robobuddy not writable
        log.warning("cannot create log dir %s: %s", LOG_DIR, e)


# ---------------------------------------------------------------- http api
def build_api_app(ctx: dict) -> web.Application:
    """aiohttp app on 8788: /health + /api/* (doc/07 §8.2, P2)."""
    return http_api.build_api_app(ctx)


# ---------------------------------------------------------------- lifetimes
async def _config_watch(cfg: ConfigManager, stop: asyncio.Event) -> None:
    task = asyncio.create_task(cfg.watch(2.0))
    try:
        await stop.wait()
    finally:
        task.cancel()


async def main() -> None:
    setup_logging()
    if not os.environ.get("ARK_API_KEY", "").strip():
        raise SystemExit("ARK_API_KEY missing")

    started = time.time()
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    # 1) DB: connect + migrate (fail = abort start, no half-migrated service)
    db = DB(DB_PATH)
    db.connect()
    try:
        ran = db.migrate()
        log.info("db ready at %s (applied migrations: %s)", DB_PATH, ran or "none")
    except Exception:
        log.exception("db migration failed; aborting")
        db.close()
        raise

    # 2) config: load (bad config keeps previous snapshot; first load failure = exit)
    cfg = ConfigManager(CONFIG_PATH)
    if not cfg.load():
        log.error("initial config load failed: %s", cfg.last_error)
        db.close()
        raise SystemExit(f"config load failed: {cfg.last_error}")
    cfg.install_sighup()

    # 3) wire registry + background tasks
    registry = DeviceRegistry(cfg=cfg, db=db)
    ctx = {"db": db, "cfg": cfg, "registry": registry, "started_at": started}

    stop = asyncio.Event()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass

    ws = WsServer(GW_HOST, GW_PORT, registry=registry, db=db, cfg=cfg)
    await ws.start()

    # 4) asset pipeline (P4): per-device generation queue + pack delivery
    assets = assetsmod.AssetService(db=db, cfg=cfg, ws=ws, registry=registry)
    ws.assets = assets
    await assets.start()
    try:
        (DATA_DIR / "files").mkdir(parents=True, exist_ok=True)
    except OSError as e:  # local dev: /opt/robobuddy not writable
        log.warning("cannot create files dir %s: %s", DATA_DIR / "files", e)
    _bg_tasks: set[asyncio.Task] = set()

    # system config bumped -> cfg_ver += 1 for all devices + cfg_update broadcast
    # (doc/07 §4.2); scheduled on the loop because ConfigManager callbacks are sync.
    def _on_system_change(snap):
        try:
            task = asyncio.create_task(ws.broadcast_system_change(snap))
            _bg_tasks.add(task)
            task.add_done_callback(_bg_tasks.discard)
        except RuntimeError:  # no loop (tests); harmless
            pass

    cfg.on_system_change.append(_on_system_change)

    ctx["ws"] = ws
    ctx["assets"] = assets
    api_app = build_api_app(ctx)
    runner = web.AppRunner(api_app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, API_HOST, API_PORT)
    await site.start()
    log.info("api listening on %s:%d", API_HOST, API_PORT)

    watch_task = asyncio.create_task(_config_watch(cfg, stop))

    async def _housekeeping() -> None:
        """Hourly: drop expired pair codes / web sessions + memory decay (doc/07 §3.3)."""
        while True:
            await asyncio.sleep(3600)
            try:
                n = await db.run(lambda c: pairing.purge_expired(c))
                if n["pair_codes"] or n["web_sessions"]:
                    log.info("housekeeping purged %s", n)
            except Exception:  # noqa: BLE001
                log.exception("housekeeping purge failed")
            try:
                if cfg.loaded():
                    snap_now = cfg.snap()
                    dm = await db.run(lambda c: memory.decay(c, snap_now))
                    if dm["decayed"] or dm["archived"]:
                        log.info("memory decay: %s", dm)
            except Exception:  # noqa: BLE001
                log.exception("memory decay failed")
            try:
                gc = await assetsmod.cleanup_files(db)
                if any(gc.values()):
                    log.info("asset file cleanup: %s", gc)
            except Exception:  # noqa: BLE001
                log.exception("asset file cleanup failed")
            try:
                metrics.rotate_turns()  # P5: turns.jsonl 7-day retention (07 §3.3)
            except Exception:  # noqa: BLE001
                log.exception("turns rotation failed")

    hk_task = asyncio.create_task(_housekeeping())

    log.info("gateway ready: ws=%s:%d api=%s:%d db=%s config=%s",
             GW_HOST, GW_PORT, API_HOST, API_PORT, DB_PATH, CONFIG_PATH)
    snap = cfg.snap()
    log.info("protocol: v1 legacy (proto=1) + v2 cfg (proto=2, cfg_ver=%s, config_version=%s)",
             "devices.cfg_ver", snap.config_version)

    try:
        await stop.wait()
    finally:
        log.info("shutting down")
        watch_task.cancel()
        hk_task.cancel()
        try:
            await memory.wait_idle(timeout=2.0)  # let in-flight extractions finish
        except Exception:  # noqa: BLE001
            pass
        try:
            await asyncio.wait_for(assets.stop(), timeout=2.0)
        except Exception:  # noqa: BLE001
            pass
        await ws.stop()
        await runner.cleanup()
        db.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
