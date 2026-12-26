"""Process metrics + turn log (turns.jsonl)."""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

log = logging.getLogger("gateway.metrics")

LOG_DIR = Path(os.environ.get("GW_LOG_DIR", "/opt/robobuddy/logs"))
TURN_LOG = LOG_DIR / "turns.jsonl"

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


def bump_error() -> None:
    STATS["errors"] += 1
