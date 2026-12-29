"""System configuration: load / validate / hot-reload (doc/07 §4).

`system_config.json` is a single global JSON file (not in the DB).
Reload is triggered by mtime polling (2s) and optionally SIGHUP.
On any validation error the old snapshot is kept, an ERROR is logged and
`ConfigManager.last_error` is set (surfaced in /health).
"""
from __future__ import annotations

import json
import logging
import os
import signal
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("gateway.config")

DEFAULT_CONFIG_PATH = "/opt/robobuddy/config/system_config.json"
AUDIENCES = ("primary", "middle", "college", "adult")
PERSONAS = ("温柔治愈", "活泼元气", "安静沉稳", "幽默搞怪")
ASSET_TYPES = ("pet", "human", "cartoon")
EMOTIONS = ("happy", "neutral", "sad", "anxious", "angry", "crisis")
FRAME_COUNT = 11


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class ConfigSnapshot:
    raw: dict
    config_version: int
    audience_policies: dict
    quiet_hours: dict
    greet: dict
    voices: list
    persona_template: dict
    crisis: dict
    generation: dict
    security: dict
    memory: dict
    frame_map: dict
    default_asset: dict
    mtime_ns: int
    loaded_at: float

    # -- typed-ish helpers ------------------------------------------------
    def audience_policy(self, audience: str) -> dict:
        return self.audience_policies.get(audience) or self.audience_policies["adult"]

    def quiet_hours_for(self, audience: str) -> dict:
        return self.quiet_hours.get(audience) or self.quiet_hours["adult"]

    def voice_by_id(self, voice_id: str | None) -> dict | None:
        for v in self.voices:
            if v.get("id") == voice_id:
                return v
        return None

    def default_voice(self) -> str:
        return self.voices[0]["id"] if self.voices else ""


# ---------------------------------------------------------------- validation
def _need(cond: bool, msg: str) -> None:
    if not cond:
        raise ConfigError(msg)


def _check_hhmm(s: Any) -> bool:
    if not isinstance(s, str) or len(s) != 5 or s[2] != ":":
        return False
    try:
        h, m = int(s[:2]), int(s[3:])
    except ValueError:
        return False
    return 0 <= h <= 23 and 0 <= m <= 59


def _hm_to_min(s: str) -> int:
    return int(s[:2]) * 60 + int(s[3:])


# ---------------------------------------------------------------- quiet hours
def quiet_state(quiet_hours: dict | None, now_dt) -> tuple[str | None, dict]:
    """Evaluate a quiet_hours tier at `now_dt` (already Asia/Shanghai, 06 11.30).

    Segments are [start, end) and may wrap midnight (start > end). Returns
    ("hard" | "remind" | None, quiet_hours_tier); hard wins over remind.
    """
    if not quiet_hours:
        return None, {}
    mins = now_dt.hour * 60 + now_dt.minute
    mode: str | None = None
    for seg in quiet_hours.get("segments") or []:
        start, end = _hm_to_min(seg["start"]), _hm_to_min(seg["end"])
        inside = (start <= mins < end) if start < end else (mins >= start or mins < end)
        if not inside:
            continue
        if seg.get("mode") == "hard":
            return "hard", quiet_hours
        mode = "remind"
    return mode, quiet_hours


def validate(raw: dict) -> ConfigSnapshot:  # noqa: C901 - explicit schema checks are clearer
    _need(isinstance(raw, dict), "root must be a JSON object")
    required = (
        "config_version", "audience_policies", "quiet_hours", "greet", "voices",
        "persona_template", "crisis", "generation", "security", "memory",
        "frame_map", "default_asset",
    )
    for k in required:
        _need(k in raw, f"missing required key: {k}")

    _need(isinstance(raw["config_version"], int) and raw["config_version"] >= 1,
          "config_version must be int >= 1")

    # S-01 audience policies — all four tiers present
    ap = raw["audience_policies"]
    _need(isinstance(ap, dict), "audience_policies must be object")
    for a in AUDIENCES:
        _need(a in ap and isinstance(ap[a], dict), f"audience_policies missing tier: {a}")
        _need(isinstance(ap[a].get("prompt_layer", ""), str),
              f"audience_policies.{a}.prompt_layer must be string")
        _need(isinstance(ap[a].get("teen"), bool),
              f"audience_policies.{a}.teen must be bool")
        if ap[a].get("y_02_style") is not None:
            _need(isinstance(ap[a]["y_02_style"], str),
                  f"audience_policies.{a}.y_02_style must be string")
        if ap[a].get("y_06_privacy") is not None:
            _need(isinstance(ap[a]["y_06_privacy"], bool),
                  f"audience_policies.{a}.y_06_privacy must be bool")
        if ap[a].get("teen"):
            _need(isinstance(ap[a].get("y_04_minutes"), int) and ap[a]["y_04_minutes"] > 0,
                  f"audience_policies.{a}.y_04_minutes must be int > 0")
            _need(isinstance(ap[a].get("y_04_daily_minutes"), int)
                  and ap[a]["y_04_daily_minutes"] > 0,
                  f"audience_policies.{a}.y_04_daily_minutes must be int > 0")

    # S-02 quiet hours
    qh = raw["quiet_hours"]
    _need(isinstance(qh, dict), "quiet_hours must be object")
    for a in AUDIENCES:
        _need(a in qh and isinstance(qh[a], dict), f"quiet_hours missing tier: {a}")
        segs = qh[a].get("segments")
        _need(isinstance(segs, list), f"quiet_hours.{a}.segments must be list")
        for i, seg in enumerate(segs):
            _need(isinstance(seg, dict), f"quiet_hours.{a}.segments[{i}] must be object")
            _need(seg.get("mode") in ("hard", "remind"),
                  f"quiet_hours.{a}.segments[{i}].mode must be hard|remind")
            _need(_check_hhmm(seg.get("start")) and _check_hhmm(seg.get("end")),
                  f"quiet_hours.{a}.segments[{i}] needs HH:MM start/end")
            _need(seg["start"] != seg["end"],
                  f"quiet_hours.{a}.segments[{i}] start must differ from end")

    # S-03 greet
    _need(isinstance(raw["greet"], dict) and isinstance(raw["greet"].get("text"), str),
          "greet.text must be string")
    _need(isinstance(raw["greet"].get("per_day"), int) and raw["greet"]["per_day"] >= 0,
          "greet.per_day must be int >= 0")

    # S-04 voices
    voices = raw["voices"]
    _need(isinstance(voices, list) and len(voices) >= 1, "voices must be non-empty list")
    for i, v in enumerate(voices):
        _need(isinstance(v, dict) and isinstance(v.get("id"), str) and v["id"],
              f"voices[{i}].id required")
        _need(isinstance(v.get("name"), str), f"voices[{i}].name required")

    # S-05 persona template
    pt = raw["persona_template"]
    _need(isinstance(pt, dict), "persona_template must be object")
    _need(isinstance(pt.get("fixed"), str) and pt["fixed"], "persona_template.fixed required")
    _need(isinstance(pt.get("style"), dict), "persona_template.style required")
    for t in ASSET_TYPES:
        _need(t in pt["style"], f"persona_template.style missing: {t}")
    _need(isinstance(pt.get("persona_lines"), dict), "persona_template.persona_lines required")
    for p in PERSONAS:
        _need(p in pt["persona_lines"], f"persona_template.persona_lines missing: {p}")

    # S-06 crisis
    cr = raw["crisis"]
    _need(isinstance(cr, dict), "crisis must be object")
    _need(isinstance(cr.get("lexicon_file"), str) and cr["lexicon_file"],
          "crisis.lexicon_file required")
    _need(isinstance(cr.get("scripts"), dict), "crisis.scripts required")
    for k in ("teen", "default"):
        _need(isinstance(cr["scripts"].get(k), str) and cr["scripts"][k],
              f"crisis.scripts.{k} required")

    # S-07 generation
    gen = raw["generation"]
    _need(isinstance(gen, dict), "generation must be object")
    _need(isinstance(gen.get("daily_limit"), int) and gen["daily_limit"] >= 0,
          "generation.daily_limit must be int >= 0")
    _need(isinstance(gen.get("monthly_limit"), int) and gen["monthly_limit"] >= 0,
          "generation.monthly_limit must be int >= 0")
    if gen.get("limit_text") is not None:
        _need(isinstance(gen["limit_text"], str) and gen["limit_text"],
              "generation.limit_text must be non-empty string")
    if gen.get("style_tags") is not None:
        st = gen["style_tags"]
        _need(isinstance(st, list) and 1 <= len(st) <= 8,
              "generation.style_tags must be a list of 1..8 strings")
        for i, t in enumerate(st):
            _need(isinstance(t, str) and t.strip() and len(t) <= 8,
                  f"generation.style_tags[{i}] must be a non-empty string <= 8 chars")
        _need(len(set(st)) == len(st), "generation.style_tags contains duplicates")
    rp = gen.get("review_provider")
    if rp is not None:
        _need(isinstance(rp, str) and rp in ("volc_content_safety", "mock"),
              "generation.review_provider must be 'volc_content_safety' or 'mock'")
    rmk = gen.get("review_mock_block_marker")
    if rmk is not None:
        _need(isinstance(rmk, str) and 1 <= len(rmk) <= 32,
              "generation.review_mock_block_marker must be a 1..32 char string")

    # S-08 security
    sec = raw["security"]
    _need(isinstance(sec, dict), "security must be object")
    for k in ("pair_code_ttl_s", "pair_max_fail", "pair_lock_s", "token_bytes",
              "web_session_ttl_h", "hb_interval_s", "offline_after_s"):
        _need(isinstance(sec.get(k), int) and sec[k] > 0, f"security.{k} must be int > 0")

    # S-09 memory
    mem = raw["memory"]
    _need(isinstance(mem, dict), "memory must be object")
    for k in ("active_limit", "decay_days", "archive_days"):
        _need(isinstance(mem.get(k), int) and mem[k] > 0, f"memory.{k} must be int > 0")
    _need(isinstance(mem.get("extract_model"), str) and mem["extract_model"],
          "memory.extract_model must be non-empty string")
    _need(isinstance(mem.get("dedupe_threshold"), (int, float))
          and 0 < mem["dedupe_threshold"] <= 1,
          "memory.dedupe_threshold must be number in (0, 1]")
    rec = mem.get("recall") or {}
    _need(isinstance(rec, dict), "memory.recall must be object")
    for k in ("keyword", "category", "importance"):
        _need(isinstance(rec.get(k), (int, float)), f"memory.recall.{k} must be number")
    for k in ("top_k", "inject_max"):
        _need(isinstance(rec.get(k), int) and rec[k] > 0, f"memory.recall.{k} must be int > 0")
    if rec.get("m1_always") is not None:
        _need(isinstance(rec["m1_always"], bool), "memory.recall.m1_always must be bool")
    cw = rec.get("category_weight") or {}
    _need(isinstance(cw, dict), "memory.recall.category_weight must be object")

    # S-10 frame_map — exactly 11 frames, actions reference known frames
    fm = raw["frame_map"]
    _need(isinstance(fm, dict), "frame_map must be object")
    frames = fm.get("frames")
    _need(isinstance(frames, list) and len(frames) == FRAME_COUNT,
          f"frame_map.frames must have exactly {FRAME_COUNT} entries")
    _need(len(set(frames)) == FRAME_COUNT, "frame_map.frames contains duplicates")
    for i, act in enumerate(fm.get("actions") or []):
        _need(isinstance(act, dict) and isinstance(act.get("name"), str),
              f"frame_map.actions[{i}].name required")
        _need(isinstance(act.get("steps"), list) and act["steps"],
              f"frame_map.actions[{i}].steps must be non-empty list")
        for j, st in enumerate(act["steps"]):
            _need(st.get("frame") in frames,
                  f"frame_map.actions[{i}].steps[{j}].frame not in frames: {st.get('frame')}")
            _need(isinstance(st.get("ms"), int) and st["ms"] > 0,
                  f"frame_map.actions[{i}].steps[{j}].ms must be int > 0")

    # S-11 default asset
    da = raw["default_asset"]
    _need(isinstance(da, dict) and isinstance(da.get("asset_ver"), int),
          "default_asset.asset_ver must be int")

    return ConfigSnapshot(
        raw=raw,
        config_version=raw["config_version"],
        audience_policies=ap,
        quiet_hours=qh,
        greet=raw["greet"],
        voices=voices,
        persona_template=pt,
        crisis=cr,
        generation=gen,
        security=sec,
        memory=mem,
        frame_map=fm,
        default_asset=da,
        mtime_ns=0,
        loaded_at=time.time(),
    )


# ---------------------------------------------------------------- lexicon
def load_lexicon(path: Path) -> list[str]:
    """Lexicon JSON: {"version":1,"terms":["..."]}. Bad file -> raise."""
    with path.open(encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict) or not isinstance(data.get("terms"), list):
        raise ConfigError(f"lexicon {path.name}: need {{'terms': [...]}}")
    if not isinstance(data.get("version", 1), int):
        raise ConfigError(f"lexicon {path.name}: version must be int")
    return [str(t).strip() for t in data["terms"] if str(t).strip()]


# ---------------------------------------------------------------- manager
class ConfigManager:
    def __init__(self, path: str | Path = DEFAULT_CONFIG_PATH):
        self.path = Path(path)
        self.base_dir = self.path.parent
        self._snap: ConfigSnapshot | None = None
        self._sig: tuple[int, int] | None = None
        self._lexicon: dict[str, list[str]] = {}
        self._lex_sig: dict[str, tuple[int, int]] = {}
        self.last_error: str | None = None
        self.on_change: list[Callable[[ConfigSnapshot], Any]] = []
        self.on_system_change: list[Callable[[ConfigSnapshot], Any]] = []
        self._task = None
        self._sighup_installed = False

    # -- state -----------------------------------------------------------
    def snap(self) -> ConfigSnapshot:
        if self._snap is None:
            raise RuntimeError("config not loaded; call load() first")
        return self._snap

    def loaded(self) -> bool:
        return self._snap is not None

    def lexicon(self, name: str) -> list[str]:
        """Return terms for a lexicon file (name relative to config dir)."""
        return self._lexicon.get(name, [])

    # -- load ------------------------------------------------------------
    def _read(self) -> tuple[ConfigSnapshot, dict[str, list[str]], dict[str, tuple[int, int]]]:
        st = os.stat(self.path)
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        snap = validate(raw)
        object.__setattr__(snap, "mtime_ns", st.st_mtime_ns)
        # lexicons: validate every file referenced by config (all-or-nothing)
        files = {snap.crisis.get("lexicon_file")}
        for k in ("lexicon_teen_file", "lexicon_highrisk_file"):
            if snap.crisis.get(k):
                files.add(snap.crisis[k])
        lex: dict[str, list[str]] = {}
        sigs: dict[str, tuple[int, int]] = {}
        for name in files:
            p = self.base_dir / name
            terms = load_lexicon(p)  # raises on bad JSON
            lex[name] = terms
            lst = os.stat(p)
            sigs[name] = (lst.st_mtime_ns, lst.st_size)
        return snap, lex, sigs

    def load(self) -> bool:
        """Load config; on failure keep the previous snapshot and record error."""
        try:
            snap, lex, sigs = self._read()
        except Exception as e:  # noqa: BLE001 - any bad config must not kill the process
            msg = f"{type(e).__name__}: {e}"
            if msg != self.last_error:  # don't spam logs while the file stays broken
                log.error("config load failed, keeping previous snapshot: %s", msg)
            self.last_error = msg
            return False
        first = self._snap is None
        prev = self._snap
        self._snap = snap
        self._lexicon = lex
        self._lex_sig = sigs
        self._sig = (snap.mtime_ns, self.path.stat().st_size)
        self.last_error = None
        log.info("config loaded v%s (%d voices, %d actions)",
                 snap.config_version, len(snap.voices), len(snap.frame_map.get("actions") or []))
        if not first:
            for cb in list(self.on_change):
                try:
                    cb(snap)
                except Exception:  # noqa: BLE001
                    log.exception("on_change callback failed")
            # system config bumped -> cfg_ver += 1 for all devices + broadcast (07 §4.2)
            if prev is not None and snap.config_version > prev.config_version:
                for cb in list(self.on_system_change):
                    try:
                        cb(snap)
                    except Exception:  # noqa: BLE001
                        log.exception("on_system_change callback failed")
        return True

    def reload(self) -> bool:
        return self.load()

    # -- watch -----------------------------------------------------------
    async def watch(self, interval: float = 2.0) -> None:
        import asyncio

        while True:
            await asyncio.sleep(interval)
            try:
                st = os.stat(self.path)
                cur = (st.st_mtime_ns, st.st_size)
                lex_changed = any(
                    (s := os.stat(self.base_dir / n)) and (s.st_mtime_ns, s.st_size) != sig
                    for n, sig in self._lex_sig.items()
                )
                # While the config is broken (last_error set) retry every tick:
                # a fix that restores the same mtime/size (cp -p, git checkout)
                # would otherwise never be noticed.
                if cur != self._sig or lex_changed or self.last_error:
                    self.load()
            except FileNotFoundError:
                if self.last_error is None:
                    self.last_error = "config file missing"
                    log.error("config file missing: %s", self.path)
                self._sig = None
                continue
            except Exception:  # noqa: BLE001
                log.exception("config watch iteration failed")

    def install_sighup(self) -> None:
        if self._sighup_installed:
            return
        try:
            import asyncio

            loop = asyncio.get_running_loop()
            loop.add_signal_handler(signal.SIGHUP, self.reload)
            self._sighup_installed = True
            log.info("SIGHUP handler installed (reload config)")
        except (NotImplementedError, RuntimeError):  # pragma: no cover - non-main thread
            pass


# ---------------------------------------------------------------- cfg build
def build_device_cfg(snap: ConfigSnapshot, dev: dict, prof: dict, bound: bool,
                     *, include_greet: bool = False) -> dict:
    """Compose the device-facing cfg (doc/07 §4.3, 06 8.1).

    Unbound devices only get cfg_ver + greet (the pair page renders greet; no
    user config fields at all, 06 11.14). For bound devices `include_greet` is
    True only on the first connection of a natural day (06 11.22 / 07 §5.2).
    """
    if not bound:
        return {"cfg_ver": dev["cfg_ver"], "greet": snap.greet.get("text", "")}
    audience = prof.get("audience", "adult")
    out = {
        "cfg_ver": dev["cfg_ver"],
        # 一、用户配置（三块）
        "avatar_name": prof["avatar_name"],
        "persona": prof["persona"],
        "catchphrase": prof["catchphrase"] or "",
        "voice": prof.get("voice") or snap.default_voice(),
        "asset_type": prof.get("asset_type"),
        "asset_ver": prof["asset_ver"],
        "owner_nickname": prof["owner_nickname"],
        "owner_gender": prof["owner_gender"],
        "audience": audience,
        "volume": prof["volume"],
        # 二、系统配置中需下发设备的项（按 audience 解析）
        "quiet_hours": snap.quiet_hours_for(audience),
        "voices": snap.voices,
        "frame_map": snap.frame_map,
        "default_asset_ver": snap.default_asset["asset_ver"],
    }
    if include_greet:
        out["greet"] = snap.greet.get("text", "")
    return out


def build_profile_patch(snap: ConfigSnapshot, prof: dict) -> dict:
    """User-config side of a cfg_update (changed by the config page, 06 8.2)."""
    audience = prof.get("audience", "adult")
    return {
        "avatar_name": prof["avatar_name"],
        "persona": prof["persona"],
        "catchphrase": prof["catchphrase"] or "",
        "voice": prof.get("voice") or snap.default_voice(),
        "asset_type": prof.get("asset_type"),
        "asset_ver": prof["asset_ver"],
        "owner_nickname": prof["owner_nickname"],
        "owner_gender": prof["owner_gender"],
        "audience": audience,
        "volume": prof["volume"],
        # quiet_hours depends on audience, so a user-side change carries it too
        "quiet_hours": snap.quiet_hours_for(audience),
    }


def build_system_patch(snap: ConfigSnapshot, audience: str) -> dict:
    """System-config side of a cfg_update / cfg_update broadcast (07 §4.2)."""
    return {
        "quiet_hours": snap.quiet_hours_for(audience),
        "greet": snap.greet.get("text", ""),
        "voices": snap.voices,
        "frame_map": snap.frame_map,
        "default_asset_ver": snap.default_asset["asset_ver"],
    }
