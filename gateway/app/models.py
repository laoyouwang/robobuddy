"""Row dataclasses for the persistent entities (doc/07 §2.2).

SQLite rows come back as dicts; these dataclasses are the typed view used by
the non-HTTP layers (memory recall, prompt assembly). They are intentionally
thin: `from_row` accepts any mapping (sqlite3.Row or dict).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping


def _row_to_mapping(row: Any) -> Mapping[str, Any]:
    return row if isinstance(row, Mapping) else dict(row)


@dataclass(frozen=True)
class Memory:
    id: int
    device_id: str
    category: str
    content: str
    importance: int
    confidence: float
    count: int
    last_seen: str
    status: str = "active"
    first_seen: str = ""
    source_snip: str = ""

    @classmethod
    def from_row(cls, row: Any) -> "Memory":
        d = _row_to_mapping(row)
        return cls(
            id=int(d["id"]),
            device_id=str(d["device_id"]),
            category=str(d["category"]),
            content=str(d["content"]),
            importance=int(d["importance"]),
            confidence=float(d["confidence"]),
            count=int(d["count"]),
            last_seen=str(d.get("last_seen") or ""),
            status=str(d.get("status") or "active"),
            first_seen=str(d.get("first_seen") or ""),
            source_snip=str(d.get("source_snip") or ""),
        )


@dataclass(frozen=True)
class Profile:
    device_id: str
    avatar_name: str = "小泰迪"
    persona: str = "温柔治愈"
    catchphrase: str = ""
    voice: str | None = None
    asset_type: str | None = None
    asset_ver: int = 0
    owner_nickname: str = ""
    owner_gender: str = "undisclosed"
    audience: str = "adult"
    volume: int = 60
    rev: int = 1

    @classmethod
    def from_row(cls, row: Any) -> "Profile":
        d = _row_to_mapping(row)
        return cls(
            device_id=str(d["device_id"]),
            avatar_name=str(d.get("avatar_name") or "小泰迪"),
            persona=str(d.get("persona") or "温柔治愈"),
            catchphrase=str(d.get("catchphrase") or ""),
            voice=d.get("voice"),
            asset_type=d.get("asset_type"),
            asset_ver=int(d.get("asset_ver") or 0),
            owner_nickname=str(d.get("owner_nickname") or ""),
            owner_gender=str(d.get("owner_gender") or "undisclosed"),
            audience=str(d.get("audience") or "adult"),
            volume=int(d.get("volume") if d.get("volume") is not None else 60),
            rev=int(d.get("rev") or 1),
        )


@dataclass(frozen=True)
class Asset:
    """One asset version row (doc/07 §7, 06 §5)."""

    id: int
    device_id: str
    asset_ver: int
    kind: str = "custom"
    asset_type: str | None = None
    state: str = "uploaded"
    src_path: str | None = None
    pack_path: str | None = None
    pack_sha: str | None = None
    pack_size: int | None = None
    err: str | None = None
    consent_at: str = ""
    created_at: str = ""
    ready_at: str | None = None
    superseded_at: str | None = None
    deliver_fails: int = 0
    delivered_at: str | None = None

    @classmethod
    def from_row(cls, row: Any) -> "Asset":
        d = _row_to_mapping(row)
        return cls(
            id=int(d["id"]),
            device_id=str(d["device_id"]),
            asset_ver=int(d["asset_ver"]),
            kind=str(d.get("kind") or "custom"),
            asset_type=d.get("asset_type"),
            state=str(d.get("state") or "uploaded"),
            src_path=d.get("src_path"),
            pack_path=d.get("pack_path"),
            pack_sha=d.get("pack_sha"),
            pack_size=int(d["pack_size"]) if d.get("pack_size") is not None else None,
            err=d.get("err"),
            consent_at=str(d.get("consent_at") or ""),
            created_at=str(d.get("created_at") or ""),
            ready_at=d.get("ready_at"),
            superseded_at=d.get("superseded_at"),
            deliver_fails=int(d.get("deliver_fails") or 0),
            delivered_at=d.get("delivered_at"),
        )
