"""Process metrics + turn log (turns.jsonl).

Turn log retention (doc/07 §2.3 / §3.3 / §10, P5):
  * `rotate_turns()` keeps the last `TURN_KEEP_DAYS` (7) days of records and
    drops older lines / old rotated files; called hourly from
    `server._housekeeping` and is safe to call when the file is absent.
  * records never carry audio bytes; `dialog.py` truncates heard/reply to 80
    chars and writes `[crisis-script]` without the utterance on crisis turns.
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger("gateway.metrics")

LOG_DIR = Path(os.environ.get("GW_LOG_DIR", "/opt/robobuddy/logs"))
TURN_LOG = LOG_DIR / "turns.jsonl"
TURN_KEEP_DAYS = int(os.environ.get("GW_TURNS_KEEP_DAYS", "7"))

STATS = {
    "started_at": time.time(),
    "connections": 0,
    "turns": 0,
    "errors": 0,
    "recent": [],     # last 20 turn records
    "memory_extract_fail": 0,
    "asset_jobs": 0,
    "asset_sent": 0,
    "quota_hits": 0,
}


def record_turn(rec: dict) -> None:
    STATS["turns"] += 1
    STATS["recent"].append(rec)
    if len(STATS["recent"]) > 20:
        STATS["recent"] = STATS["recent"][-20:]
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with TURN_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:  # never break a turn on log failure
        log.warning("turn log write failed: %s", e)


def _rec_ts(line: str) -> datetime | None:
    """Parse the record timestamp (`%Y-%m-%dT%H:%M:%S%z`); None when unreadable."""
    try:
        ts = json.loads(line).get("ts")
    except Exception:  # noqa: BLE001
        return None
    if not ts:
        return None
    try:
        dt = datetime.strptime(str(ts)[:19], "%Y-%m-%dT%H:%M:%S")
        return dt.replace(tzinfo=timezone.utc)
    except Exception:  # noqa: BLE001
        return None


def rotate_turns(now: datetime | None = None, keep_days: int | None = None,
                 path: Path | None = None) -> dict:
    """7-day rotation for turns.jsonl (doc/07 §3.3 / §10).

    Rewrites the log keeping only records newer than `now - keep_days` and
    deletes rotated siblings (`turns-*.jsonl`) whose mtime is older than the
    cutoff. Unparseable lines are dropped (they cannot be aged). Atomic via
    `.tmp` + replace; never raises on a missing file.
    Returns {"kept": n, "dropped": m, "files_removed": k}.
    """
    now = now or datetime.now(timezone.utc)
    keep_days = TURN_KEEP_DAYS if keep_days is None else int(keep_days)
    cutoff = now - timedelta(days=keep_days)
    p = path or TURN_LOG
    out = {"kept": 0, "dropped": 0, "files_removed": 0}
    try:
        if p.exists():
            kept: list[str] = []
            for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line.strip():
                    continue
                dt = _rec_ts(line)
                if dt is not None and dt >= cutoff:
                    kept.append(line)
                else:
                    out["dropped"] += 1
            out["kept"] = len(kept)
            if out["dropped"]:
                tmp = p.with_suffix(".jsonl.tmp")
                tmp.write_text("\n".join(kept) + ("\n" if kept else ""),
                               encoding="utf-8")
                tmp.replace(p)
    except Exception as e:  # noqa: BLE001 - log rotation must never break housekeeping
        log.warning("turn log rotation failed: %s", e)
    try:
        for sib in p.parent.glob("turns-*.jsonl"):
            try:
                mt = datetime.fromtimestamp(sib.stat().st_mtime, tz=timezone.utc)
                if mt < cutoff:
                    sib.unlink()
                    out["files_removed"] += 1
            except OSError:
                pass
    except Exception:  # noqa: BLE001
        pass
    if out["dropped"] or out["files_removed"]:
        log.info("turns rotated: %s", out)
    return out


def bump_error() -> None:
    STATS["errors"] += 1
