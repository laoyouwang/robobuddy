"""crisis_notifier placeholder (06 11.13 / PS-06, doc/07 §2.2).

Interface only: MVP never actually notifies anyone. `enqueue` logs the intent
and returns False; `crisis_events.notified / notify_channel / notify_at` stay
0 / NULL. The rules agreed in 11.13 are recorded here so the real channel
(WeChat template message or SMS) can slot in later:

  * one notification per crisis event; a repeat hit inside a 10-minute window
    is not re-sent;
  * content never includes user utterances or emotion labels -- only a fixed
    neutral line such as "设备主人可能需要您的关心";
  * recipient defaults to the binding owner (for teens that is the guardian who
    scanned the code); the opt-in switch lives in the config page, default off.
"""
from __future__ import annotations

import logging

log = logging.getLogger("gateway.notifier")


def enqueue(device_id: str, event_id: int | None = None, channel: str = "") -> bool:
    """Placeholder for the crisis notification queue. Always a no-op."""
    log.info("crisis notify (placeholder, not sent) dev=%s event=%s channel=%s",
             device_id, event_id, channel)
    return False
