"""System prompt assembly (doc/07 §5.3, 06 §3.1 / 4.5).

Layers, in order:
  1. fixed layer      persona_template.fixed (with {avatar_name})
  2. style layer      persona_template.style[asset_type or 'pet']
  3. personality      persona_lines[persona] + catchphrase + owner nickname/gender
  4. audience layer   audience_policies[audience].prompt_layer (+ y_02_style, teen)
  5. memory block     recalled long-term memories (06 4.5)
  6. care mode        sad/anxious for >= 2 consecutive turns (PS-02)
  7. shorter replies  Y-04 daily screen-time cap reached (<=30 chars)
  8. speak format     JSON {"heard","reply","emotion"} instruction (PS-01)

Budget: total <= 1200 tokens (06 4.5); over budget we shrink the memory block
(inject_max -> 3) and drop it entirely as the last resort -- never the fixed /
safety / audience layers.
"""
from __future__ import annotations

from . import memory as memmod

MAX_PROMPT_TOKENS = 1200
REPLY_JSON_INSTR = (
    "你正在和设备用户语音对话。用户这一轮的话在音频里。"
    "只输出一个 JSON 对象，格式："
    '{"heard":"用户说的原话","reply":"你的回复","emotion":"happy|neutral|sad|anxious|angry|crisis"}，'
    "不要输出任何其他文字。emotion 填用户这句话的情绪。"
)
CARE_MODE_INSTR = (
    "【关怀模式】用户最近连续情绪低落或焦虑：先共情一句，再引导他说说感受，最后给一个很小的建议；"
    "不说教，不说“想开点”“别难过”这类敷衍的话，回应可以放宽到三句。"
)
SHORT_MODE_INSTR = "【时长提醒】用户今天已经聊了很久，这一轮请用更短的话回应（不超过 30 字）。"
TEEN_INSTR = "对方是未成年人：语气亲切自然，多鼓励，不说教。"


def est_tokens(text: str) -> int:
    """Rough token estimate: each CJK char ~1 token, other chars ~0.3."""
    if not text:
        return 0
    cjk = sum(1 for c in text if "\u4e00" <= c <= "\u9fff")
    return int(cjk + (len(text) - cjk) * 0.3 + 0.5)


def _profile_get(prof, key, default=None):
    if prof is None:
        return default
    if isinstance(prof, dict):
        v = prof.get(key, default)
    else:
        v = getattr(prof, key, default)
    return default if v is None else v


def assemble_prompt(snap, prof, memories: list[dict] | None = None, *,
                    care_mode: bool = False, short_mode: bool = False,
                    audience: str | None = None,
                    max_tokens: int = MAX_PROMPT_TOKENS) -> str:
    """Build the system prompt for one turn."""
    pt = (snap.persona_template if snap is not None else {}) or {}
    avatar_name = str(_profile_get(prof, "avatar_name", "小泰迪") or "小泰迪")
    persona = str(_profile_get(prof, "persona", "温柔治愈") or "温柔治愈")
    catchphrase = str(_profile_get(prof, "catchphrase", "") or "").strip()
    asset_type = str(_profile_get(prof, "asset_type", "") or "pet")
    owner_nickname = str(_profile_get(prof, "owner_nickname", "") or "").strip()
    owner_gender = str(_profile_get(prof, "owner_gender", "undisclosed") or "undisclosed")
    aud = audience or str(_profile_get(prof, "audience", "adult") or "adult")

    fixed = str(pt.get("fixed") or "").replace("{avatar_name}", avatar_name)
    if not fixed:
        fixed = (f"你是{avatar_name}，是用户身边一个温暖的陪伴小伙伴。"
                 "每次回复不超过两句话，简短自然，方便语音播报。")
    styles = pt.get("style") or {}
    style = str(styles.get(asset_type) or styles.get("pet") or "")
    p_line = str((pt.get("persona_lines") or {}).get(persona) or "")

    # ---- personality layer --------------------------------------------
    pers: list[str] = []
    if catchphrase:
        pers.append(f"你的口头禅是“{catchphrase}”，可以偶尔自然地用上，不要每句都说。")
    if owner_nickname:
        pers.append(f"用户希望你称呼 TA 为“{owner_nickname}”。")
    if owner_gender == "male":
        pers.append("用户是男性。")
    elif owner_gender == "female":
        pers.append("用户是女性。")

    # ---- audience layer -------------------------------------------------
    policy = (snap.audience_policy(aud) if snap is not None else {}) or {}
    aud_layer = str(policy.get("prompt_layer") or "")
    if policy.get("y_02_style"):
        aud_layer = f"{aud_layer} {policy['y_02_style']}".strip()
    if policy.get("teen"):
        aud_layer = f"{aud_layer} {TEEN_INSTR}".strip()

    head = [p for p in (fixed, style, p_line, "".join(pers), aud_layer) if p]
    optional: list[str] = []
    if care_mode:
        optional.append(CARE_MODE_INSTR)
    if short_mode:
        optional.append(SHORT_MODE_INSTR)

    mems = list(memories or [])

    def _render(mem_block: str) -> str:
        seg = head + ([mem_block] if mem_block else []) + optional + [REPLY_JSON_INSTR]
        return "\n".join(seg)

    mem_block = memmod.format_memory_block(mems)
    prompt = _render(mem_block)
    if mem_block and est_tokens(prompt) > max_tokens:
        # shrink the memory block first: keep only keyword-scored rows, max 3
        keep = [m for m in mems if float(m.get("score", 0.0)) > 0][:3]
        mem_block = memmod.format_memory_block(keep)
        prompt = _render(mem_block)
    if mem_block and est_tokens(prompt) > max_tokens:
        mem_block = ""
        prompt = _render("")
    return prompt
