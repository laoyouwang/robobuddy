#!/usr/bin/env python3
"""Simulated proto v2 device (doc/07 §12 integration test, 06 §8).

Walks the whole P1 config protocol against a live gateway:
  hello(proto 2) -> hello_ok{cfg} / pair_code -> cfg_ack
  -> (optional) hb, receive cfg_update broadcast, ping

Usage:
  python gateway/sim_device.py <ws_url> <device_id> [token]
Examples:
  python gateway/sim_device.py ws://127.0.0.1:8787 esp32-sim            # unbound: expect pair_code
  python gateway/sim_device.py ws://127.0.0.1:8787 esp32-sim <token>    # bound: expect full cfg
  python gateway/sim_device.py wss://robo.bigmacrodata.com/ws esp32-sim
"""
from __future__ import annotations

import asyncio
import json
import sys

from websockets.asyncio.client import connect


async def recv_json(ws, timeout: float = 3.0):
    raw = await asyncio.wait_for(ws.recv(), timeout)
    return json.loads(raw)


async def main() -> int:
    if len(sys.argv) < 3:
        print(__doc__)
        return 2
    url, did = sys.argv[1], sys.argv[2]
    token = sys.argv[3] if len(sys.argv) > 3 else None

    await _run(url, did, token)
    return 0


async def _run(url: str, did: str, token: str | None) -> None:
    hello = {"type": "hello", "device": did, "proto": 2, "fw": "sim-1.0",
             "cfg_ver": 0}
    if token:
        hello["token"] = token

    async with connect(url, max_size=1 << 20, open_timeout=10) as ws:
        await ws.send(json.dumps(hello))
        h = await recv_json(ws)
        if h.get("type") != "hello_ok":
            print("FAIL hello:", h)
            return
        print(f"hello_ok proto={h.get('proto')} cfg_ver={h.get('cfg_ver')} session={h.get('session')}")
        cfg = h.get("cfg")
        if cfg is None:
            print("  cfg: (omitted — device already on the current cfg_ver)")
        elif set(cfg) == {"cfg_ver", "greet"}:
            print(f"  cfg: unbound minimal {cfg}")
        else:
            print(f"  cfg: full ({len(cfg)} fields) cfg_ver={cfg.get('cfg_ver')} "
                  f"greet={'yes' if 'greet' in cfg else 'no'}")

        if h.get("proto") == 2 and not token:
            # unbound flow: gateway sends pair_code right after hello_ok
            pc = await recv_json(ws, 2.0)
            if pc.get("type") == "pair_code":
                print(f"  pair_code k={pc['k']}  (bind page: /pair?did={did}&k={pc['k']})")
            else:
                print("  unexpected:", pc)

        if token:
            await ws.send(json.dumps({"type": "cfg_ack", "cfg_ver": h.get("cfg_ver")}))
            print(f"  -> cfg_ack cfg_ver={h.get('cfg_ver')}")

        await ws.send(json.dumps({"type": "hb", "bat": 87, "vbus": 0}))
        await ws.send(json.dumps({"type": "ping"}))
        print("  -> hb + ping sent; waiting 5s for cfg_update / pong ...")

        loop = asyncio.get_running_loop()
        deadline = loop.time() + 5.0
        while loop.time() < deadline:
            try:
                evt = await recv_json(ws, deadline - loop.time())
            except asyncio.TimeoutError:
                break
            t = evt.get("type")
            if t == "cfg_update":
                print(f"  cfg_update cfg_ver={evt.get('cfg_ver')} patch={sorted((evt.get('patch') or {}).keys())}")
            elif t == "pong":
                print(f"  pong ts={evt.get('ts')}")
            elif t == "pair_code":
                print(f"  pair_code k={evt.get('k')}")
            else:
                print("  event:", json.dumps(evt, ensure_ascii=False)[:160])
    print("done")


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
