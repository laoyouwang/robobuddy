"""Lexicon matching for crisis / high-risk terms (06 11.39, doc/07 §2.2).

Term lists live in JSON files next to `system_config.json`; `ConfigManager`
watches them (same mtime loop as the config) so edits take effect without a
restart. This module only resolves which list applies to an audience and does
plain substring matching.

Selection rules:
  * crisis强制通道: teen audiences (primary/middle) use `lexicon_teen_file`
    (the strengthened list, 11.5 Y-03 / 11.17), others use `lexicon_file`.
  * high-risk list: memory extraction filter only (11.39).
  * memory filtering must drop both crisis lists: memory never stores crisis
    content (11.17).
"""
from __future__ import annotations


def first_hit(text: str | None, terms) -> str | None:
    """Return the first term contained in `text`, or None."""
    if not text or not terms:
        return None
    for t in terms:
        if t and t in text:
            return t
    return None


def hits(text: str | None, terms) -> list[str]:
    if not text or not terms:
        return []
    return [t for t in terms if t and t in text]


def crisis_terms(cfg, snap, audience: str) -> list[str]:
    """Crisis lexicon for this audience (teen -> strengthened list)."""
    if cfg is None or snap is None:
        return []
    cr = snap.crisis or {}
    teen = bool((snap.audience_policy(audience) or {}).get("teen"))
    name = cr.get("lexicon_teen_file") if teen else None
    name = name or cr.get("lexicon_file")
    return list(cfg.lexicon(name)) if name else []


def highrisk_terms(cfg, snap) -> list[str]:
    if cfg is None or snap is None:
        return []
    name = (snap.crisis or {}).get("lexicon_highrisk_file")
    return list(cfg.lexicon(name)) if name else []


def all_crisis_terms(cfg, snap) -> list[str]:
    """Union of base + teen lists (used by the memory write filter)."""
    if cfg is None or snap is None:
        return []
    cr = snap.crisis or {}
    out: list[str] = []
    for key in ("lexicon_file", "lexicon_teen_file"):
        name = cr.get(key)
        if not name:
            continue
        for t in cfg.lexicon(name):
            if t not in out:
                out.append(t)
    return out
