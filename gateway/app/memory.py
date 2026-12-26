"""Long-term memory: extraction, filtering, dedupe/merge, recall, decay.

Implements doc/07 §6 and 06 §4.4~4.6:
  * write pipeline is asynchronous (fire-and-forget after a turn, 11.34):
    LLM extraction (glm-5.3-flash, separate call from the dialog model)
    -> rule filter (length / category / high-risk / crisis / Y-06 privacy)
    -> dedupe & merge against active rows (keyword 2-gram Jaccard, 11.16)
    -> supersede (archived old row when the LLM flags a contradiction)
    -> capacity control (active_limit, archive lowest importance)
  * recall: pure keyword + category weight + importance (+ small count gain);
    no vectors in MVP (11.16). M1 profile rows and recent M4/M5 timeline rows
    are always carried, then keyword-scored rows fill up to inject_max.
  * decay: 30-day un-reinforced rows drop importance by 1 (at most once per
    30 days via last_decay_at); 90-day rows with importance <= 1 are archived.

Failure policy (11.34): a turn whose extraction fails (timeout / bad JSON /
review error) is dropped -- no retry, no replay, no queue. Warning log only.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import aiohttp

from . import db as dbmod
from . import lexicon as lexmod
from . import metrics
from . import notifier  # noqa: F401  (kept importable for callers)

log = logging.getLogger("gateway.memory")

CATEGORIES = ("M1", "M2", "M3", "M4", "M5", "M6", "M7", "M8")
CONTENT_MAX = 60
SNIP_MAX = 80
TOP_CANDIDATES = 3

# Y-06 (青少年隐私从简): M1 rows that only carry job/school/grade info are dropped.
_Y06_M1_WORDS = (
    "职业", "工作", "上班", "程序员", "工程师", "老师", "医生", "护士", "律师",
    "会计", "销售", "学生", "小学", "初中", "高中", "大学", "研究生", "年级",
    "专业", "学业", "就读", "班", "公司", "单位",
)
# obvious high-risk PII patterns (11.39 high-risk list is the main guard)
_PII_RE = re.compile(r"\d{11,}|\b\d{16,19}\b|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

# ---------------------------------------------------------------- text utils
_PUNCT_RE = re.compile(r"[\s\u3000,，.。!！?？;；:：、\"'“”‘’()（）\[\]【】<>《》~～\-—_/\\|·]+")
_STOP_CHARS = set("的了是我你他她它在有和就都很吗呢吧啊呀哦嗯这那个一不要会说着过也还")


def bigrams(text: str | None) -> set[str]:
    """Chinese 2-gram tokens with punctuation and pure function-char pairs removed."""
    s = _PUNCT_RE.sub("", text or "")
    if not s:
        return set()
    if len(s) == 1:
        return {s}
    return {
        s[i:i + 2] for i in range(len(s) - 1)
        if not (s[i] in _STOP_CHARS and s[i + 1] in _STOP_CHARS)
    }


def similarity(a: str | None, b: str | None, *, same_category: bool = True) -> float:
    """Keyword similarity between two memory contents (06 4.4 / 07 §6.1).

    Jaccard over 2-grams; same category x1.15 (capped 1.0), cross-category x0.85.
    """
    ta, tb = bigrams(a), bigrams(b)
    if not ta or not tb:
        return 0.0
    inter = len(ta & tb)
    union = len(ta | tb)
    if union == 0:
        return 0.0
    sim = inter / union
    sim *= 1.15 if same_category else 0.85
    return min(1.0, sim)


def _clean_text(v: Any, limit: int) -> str:
    s = re.sub(r"\s+", " ", str(v or "")).strip()
    return s[:limit]


# ---------------------------------------------------------------- rules filter
def _is_y06_m1_only(content: str) -> bool:
    """True when an M1 row talks only about job/school/grade (Y-06 drop)."""
    if "叫" in content or "昵称" in content or "名字" in content or "称呼" in content:
        return False
    return any(w in content for w in _Y06_M1_WORDS)


def filter_candidates(cands: list[dict], *, cfg, snap, audience: str) -> list[dict]:
    """Apply the write-pipeline rule filter (06 4.4 / 11.17 / 11.5 Y-06)."""
    if not cands:
        return []
    crisis_terms = lexmod.all_crisis_terms(cfg, snap)
    highrisk = lexmod.highrisk_terms(cfg, snap)
    policy = (snap.audience_policy(audience) if snap is not None else {}) or {}
    y06 = bool(policy.get("y_06_privacy"))
    out: list[dict] = []
    for c in cands:
        if not isinstance(c, dict):
            continue
        cat = str(c.get("category") or "").strip().upper()
        content = _clean_text(c.get("content"), CONTENT_MAX + 1)
        if cat not in CATEGORIES:
            continue
        if not content or len(content) > CONTENT_MAX:
            continue
        if lexmod.first_hit(content, crisis_terms) or lexmod.first_hit(content, highrisk):
            continue  # 11.17: memories never store crisis / high-risk content
        if _PII_RE.search(content):
            continue
        if y06 and cat == "M1" and _is_y06_m1_only(content):
            continue
        try:
            importance = int(round(float(c.get("importance", 3))))
        except (TypeError, ValueError):
            importance = 3
        try:
            confidence = float(c.get("confidence", 0.8))
        except (TypeError, ValueError):
            confidence = 0.8
        sup = c.get("supersede_id")
        try:
            sup_id = int(sup) if sup is not None and str(sup).strip() != "" else None
        except (TypeError, ValueError):
            sup_id = None
        out.append({
            "category": cat,
            "content": content,
            "source_snip": _clean_text(c.get("source_snip"), SNIP_MAX),
            "importance": min(5, max(1, importance)),
            "confidence": min(1.0, max(0.0, confidence)),
            "supersede_id": sup_id,
        })
        if len(out) >= TOP_CANDIDATES:
            break
    return out


# ---------------------------------------------------------------- store (sync)
def active_rows(conn, device_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM memories WHERE device_id=? AND status='active'"
        " ORDER BY id ASC", (device_id,),
    ).fetchall()
    return [dict(r) for r in rows]


_active_rows = active_rows  # backward-compatible alias


def _enforce_capacity(conn, device_id: str, limit: int, now: str) -> int:
    rows = conn.execute(
        "SELECT id FROM memories WHERE device_id=? AND status='active'"
        " ORDER BY importance ASC, last_seen ASC, id ASC", (device_id,),
    ).fetchall()
    excess = len(rows) - limit
    if excess <= 0:
        return 0
    ids = [r[0] for r in rows[:excess]]
    marks = ",".join("?" * len(ids))
    conn.execute(
        f"UPDATE memories SET status='archived', updated_at=? WHERE id IN ({marks})",
        (now, *ids),
    )
    return len(ids)


def apply_candidates(conn, *, snap, device_id: str, cands: list[dict],
                     now: str | None = None) -> dict:
    """Write filtered candidates in one transaction (dedupe / supersede / cap)."""
    now = now or dbmod.now_utc()
    mem_cfg = (snap.memory if snap is not None else {}) or {}
    threshold = float(mem_cfg.get("dedupe_threshold", 0.85))
    limit = int(mem_cfg.get("active_limit", 200))
    inserted = merged = superseded = 0
    active = _active_rows(conn, device_id)
    by_id = {r["id"]: r for r in active}

    def _find_dup(c: dict) -> dict | None:
        best = None
        best_sim = 0.0
        for r in active:
            if r["status"] != "active" or r["category"] != c["category"]:
                continue
            s = similarity(r["content"], c["content"], same_category=True)
            if s >= threshold and s > best_sim:
                best, best_sim = r, s
        return best

    for c in cands:
        sup_id = c.get("supersede_id")
        if sup_id and sup_id in by_id and by_id[sup_id]["status"] == "active" \
                and by_id[sup_id]["category"] == c["category"]:
            conn.execute(
                "UPDATE memories SET status='archived', updated_at=? WHERE id=?",
                (now, sup_id),
            )
            by_id[sup_id]["status"] = "archived"
            superseded += 1

        dup = _find_dup(c)
        if dup is not None:
            # keep the more informative wording; strengthen the counters
            new_content = c["content"] if len(c["content"]) > len(dup["content"]) else dup["content"]
            new_imp = max(int(dup["importance"]), int(c["importance"]))
            new_conf = max(float(dup["confidence"]), float(c["confidence"]))
            conn.execute(
                "UPDATE memories SET content=?, source_snip=?, importance=?, confidence=?,"
                " count=count+1, last_seen=?, updated_at=? WHERE id=?",
                (new_content,
                 c["source_snip"] or dup.get("source_snip") or "",
                 new_imp, new_conf, now, now, dup["id"]),
            )
            dup["content"] = new_content
            dup["importance"] = new_imp
            dup["confidence"] = new_conf
            dup["count"] = int(dup["count"]) + 1
            dup["last_seen"] = now
            merged += 1
            continue

        cur = conn.execute(
            "INSERT INTO memories(device_id, owner, category, content, source_snip,"
            " importance, confidence, count, first_seen, last_seen, status, updated_at)"
            " VALUES(?,?,?,?,?,?,?,1,?,?,'active',?)",
            (device_id, device_id, c["category"], c["content"], c["source_snip"],
             c["importance"], c["confidence"], now, now, now),
        )
        row = {
            "id": cur.lastrowid, "device_id": device_id, "category": c["category"],
            "content": c["content"], "source_snip": c["source_snip"],
            "importance": c["importance"], "confidence": c["confidence"],
            "count": 1, "status": "active", "last_seen": now,
        }
        active.append(row)
        by_id[row["id"]] = row
        inserted += 1

    archived = _enforce_capacity(conn, device_id, limit, now)
    conn.commit()
    return {"inserted": inserted, "merged": merged, "superseded": superseded,
            "archived": archived}


# ---------------------------------------------------------------- recall
def recall(rows: list[dict], snap, query: str | None = None, *,
           inject_max: int | None = None) -> list[dict]:
    """Keyword recall + fixed profile/timeline entries (06 4.5, doc/07 §6.2).

    `rows` are active memory dicts for one device. Returns rows with `score`
    (mandatory rows carry score 0.0 and are listed first).
    """
    mem_cfg = (snap.memory if snap is not None else {}) or {}
    rc = mem_cfg.get("recall") or {}
    w_kw = float(rc.get("keyword", 0.6))
    w_cat = float(rc.get("category", 0.25))
    w_imp = float(rc.get("importance", 0.15))
    cat_w = rc.get("category_weight") or {}
    top_k = int(rc.get("top_k", 10))
    limit = int(inject_max if inject_max is not None else rc.get("inject_max", 6))
    active = [r for r in rows if (r.get("status") or "active") == "active"]

    picked: list[dict] = []
    seen: set[int] = set()

    # fixed: M1 profile rows (up to 8) + recent M4/M5 timeline rows (5),
    # always capped by the hard inject_max limit so the block never overflows
    if rc.get("m1_always", True):
        m1 = sorted((r for r in active if r["category"] == "M1"),
                    key=lambda r: (int(r["importance"]), r.get("last_seen") or ""),
                    reverse=True)
        for r in m1[:8]:
            if len(picked) >= limit:
                break
            if r["id"] not in seen:
                seen.add(r["id"])
                picked.append({**r, "score": 0.0})
    timeline = sorted((r for r in active if r["category"] in ("M4", "M5")),
                      key=lambda r: r.get("last_seen") or "", reverse=True)[:5]
    for r in timeline:
        if len(picked) >= limit:
            break
        if r["id"] not in seen:
            seen.add(r["id"])
            picked.append({**r, "score": 0.0})

    # keyword scoring for the remaining slots (up to inject_max); an empty
    # query (first turn, no heard yet) skips recall -- fixed rows only
    q = bigrams(query)
    scored: list[tuple[float, dict]] = []
    for r in active:
        if r["id"] in seen:
            continue
        kw = 0.0
        if q:
            rt = bigrams(r["content"])
            kw = len(q & rt) / max(1, len(q))
        cat = float(cat_w.get(r["category"], 0.5))
        imp = float(r["importance"]) / 5.0
        rec = float(r.get("count") or 1) / (1.0 + float(r.get("count") or 1))
        score = w_kw * kw + w_cat * cat + w_imp * imp + 0.1 * rec
        scored.append((score, r))
    scored.sort(key=lambda x: (-x[0], -int(x[1]["importance"]), x[1]["id"]))
    room = max(0, limit - len(picked))
    if q:
        for score, r in scored[:room]:
            picked.append({**r, "score": round(score, 4)})
    return picked


def format_memory_block(memories: list[dict]) -> str:
    if not memories:
        return ""
    lines = ["【关于用户的长期记忆】"]
    for m in memories:
        lines.append(f"- ({m['category']}) {m['content']}")
    return "\n".join(lines)


# ---------------------------------------------------------------- decay
def decay(conn, snap, now_dt: datetime | None = None) -> dict:
    """30-day importance decay + 90-day archive (06 4.6, doc/07 §6.3)."""
    now_dt = now_dt or datetime.now(timezone.utc)
    mem_cfg = (snap.memory if snap is not None else {}) or {}
    decay_days = int(mem_cfg.get("decay_days", 30))
    archive_days = int(mem_cfg.get("archive_days", 90))
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    now = now_dt.astimezone(timezone.utc).strftime(fmt)
    d_decay = (now_dt - timedelta(days=decay_days)).astimezone(timezone.utc).strftime(fmt)
    d_arch = (now_dt - timedelta(days=archive_days)).astimezone(timezone.utc).strftime(fmt)
    cur1 = conn.execute(
        "UPDATE memories SET importance=importance-1, last_decay_at=?, updated_at=?"
        " WHERE status='active' AND importance>1 AND last_seen < ?"
        "   AND (last_decay_at IS NULL OR last_decay_at < ?)",
        (now, now, d_decay, d_decay),
    )
    cur2 = conn.execute(
        "UPDATE memories SET status='archived', updated_at=?"
        " WHERE status='active' AND importance<=1 AND last_seen < ?",
        (now, d_arch),
    )
    conn.commit()
    return {"decayed": cur1.rowcount, "archived": cur2.rowcount}


# ---------------------------------------------------------------- LLM extract
EXTRACT_PROMPT = """你是陪伴设备的记忆整理助手。根据本轮对话，提取值得长期记住的用户信息，最多 {max_n} 条。
类别只能是：M1 基本档案（昵称/性别/年龄段/职业或学业方向/称呼偏好）、M2 重要他人（家人朋友宠物及关系）、M3 偏好习惯（喜好/口味/作息）、M4 重要事件时间线（日期明确的事件）、M5 情绪历史（长期情绪趋势/压力源）、M6 进行中话题目标、M7 对话风格偏好、M8 禁忌敏感点。
要求：
- 只记用户本人主动说出的、稳定或后续有用的信息；寒暄、一次性问题不记；
- 不记身份证号、银行卡号、手机号、住址等敏感隐私；
- 不记任何与自伤、轻生、危机相关的内容；
- content 用第三人称一句话（≤60 字，把"我"改成"用户"）；importance 为 1~5 的整数；confidence 为 0~1 小数；
- 若新信息与某条已有记忆矛盾（如"养猫"变成"猫送人了"），在该条目的 supersede_id 填旧记忆 id，旧记忆会被归档；
- 没有值得记的就输出 []。
输出严格的 JSON 数组（不要任何解释文字），每项字段：{{"category":"M3","content":"...","source_snip":"...","importance":3,"confidence":0.8,"supersede_id":null}}。

已有记忆（id / 类别 / 内容）：
{existing}
{privacy_note}
本轮对话：
用户说：{heard}
助手回复：{reply}
用户情绪：{emotion}
"""


def build_extract_prompt(*, heard: str, reply: str, emotion: str, existing: list[dict],
                         y06: bool = False) -> str:
    ex = "\n".join(f"{r['id']} / {r['category']} / {r['content']}" for r in existing[:40]) or "（暂无）"
    privacy = ""
    if y06:
        privacy = ("注意：用户是未成年人，隐私从简——不要记录职业、学校、年级、学业方向等字段，"
                   "只保留昵称、性别、年龄段等必要信息。\n")
    return EXTRACT_PROMPT.format(
        max_n=TOP_CANDIDATES, existing=ex, privacy_note=privacy,
        heard=_clean_text(heard, 200) or "（未识别）",
        reply=_clean_text(reply, 200),
        emotion=emotion or "neutral",
    )


def parse_candidates(text: str) -> list[dict]:
    """Parse the extractor output; raises ValueError on non-JSON / bad shape."""
    s = (text or "").replace("```json", "").replace("```", "").strip()
    if not s:
        raise ValueError("empty extractor output")
    obj = None
    for opener, closer in (("[", "]"), ("{", "}")):
        a, b = s.find(opener), s.rfind(closer)
        if a >= 0 and b > a:
            try:
                obj = json.loads(s[a:b + 1])
                break
            except json.JSONDecodeError:
                continue
    if obj is None:
        raise ValueError(f"extractor output not json: {s[:120]}")
    if isinstance(obj, dict):
        obj = obj.get("memories") if "memories" in obj else [obj]
    if not isinstance(obj, list):
        raise ValueError("extractor output must be a JSON array")
    return [x for x in obj if isinstance(x, dict)]


async def extract_candidates(http: aiohttp.ClientSession, *, snap, cfg, device_id: str,
                             heard: str, reply: str, emotion: str, audience: str,
                             existing: list[dict]) -> list[dict]:
    """One glm-5.3-flash call (separate from the dialog model). Raises on any failure."""
    model = (snap.memory or {}).get("extract_model", "glm-5.3-flash")
    policy = (snap.audience_policy(audience) or {}) if snap is not None else {}
    prompt = build_extract_prompt(heard=heard, reply=reply, emotion=emotion,
                                  existing=existing, y06=bool(policy.get("y_06_privacy")))
    base = os.environ.get("ARK_BASE_URL", "https://ark.cn-beijing.volces.com/api/plan/v3").strip()
    key = os.environ.get("ARK_API_KEY", "").strip()
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 800,
        "thinking": {"type": "disabled"},
    }
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    async with http.post(f"{base}/chat/completions", json=payload, headers=headers,
                         timeout=aiohttp.ClientTimeout(total=20)) as r:
        body = await r.text()
        status = r.status
    if status != 200:
        raise RuntimeError(f"extract http {status}: {body[:200]}")
    resp = json.loads(body)
    content = (resp.get("choices") or [{}])[0].get("message", {}).get("content") or ""
    return parse_candidates(content)


# ---------------------------------------------------------------- async pipeline
_pending: set[asyncio.Task] = set()


def _existing_tx(conn, device_id: str) -> list[dict]:
    return _active_rows(conn, device_id)


def _apply_tx(conn, snap, device_id: str, cands: list[dict]) -> dict:
    return apply_candidates(conn, snap=snap, device_id=device_id, cands=cands)


async def _extract_task(*, db, cfg, device_id: str, heard: str, reply: str,
                        emotion: str, audience: str) -> None:
    """Fire-and-forget pipeline (11.34: any failure drops this turn silently)."""
    t0 = time.monotonic()
    try:
        snap = cfg.snap() if cfg is not None else None
        if snap is None or db is None:
            return
        existing = await db.run(lambda c: _existing_tx(c, device_id))
        async with aiohttp.ClientSession() as http:
            raw = await extract_candidates(
                http, snap=snap, cfg=cfg, device_id=device_id,
                heard=heard, reply=reply, emotion=emotion, audience=audience,
                existing=existing,
            )
        cands = filter_candidates(raw, cfg=cfg, snap=snap, audience=audience)
        if not cands:
            log.debug("memory extract dev=%s: no candidates (%d raw)", device_id, len(raw))
            return
        res = await db.run(lambda c: _apply_tx(c, snap, device_id, cands))
        log.info("memory extract dev=%s raw=%d kept=%d %s (%.0fms)",
                 device_id, len(raw), len(cands), res, (time.monotonic() - t0) * 1000)
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001 - 11.34: drop the turn, never retry
        metrics.STATS["memory_extract_fail"] += 1
        log.warning("memory extract failed dev=%s (dropped): %s", device_id, e)


def schedule_extract(*, db, cfg, device_id: str, heard: str, reply: str,
                     emotion: str, audience: str) -> asyncio.Task | None:
    """Start extraction in the background; never blocks the voice path."""
    try:
        task = asyncio.create_task(_extract_task(
            db=db, cfg=cfg, device_id=device_id, heard=heard, reply=reply,
            emotion=emotion, audience=audience,
        ))
    except RuntimeError:  # no running loop (sync tests)
        return None
    _pending.add(task)
    task.add_done_callback(_pending.discard)
    return task


async def wait_idle(timeout: float = 5.0) -> None:
    """Await outstanding extraction tasks (tests / graceful shutdown)."""
    if not _pending:
        return
    await asyncio.wait(list(_pending), timeout=timeout)


def active_count() -> int:
    return len(_pending)
