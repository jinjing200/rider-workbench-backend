"""Deterministic slot-filling state machine for the rider-recruit Agent demo.

7 slots: name, birth_ym, area, job_type, has_ebike, start_text, experience_text.
Guardrails: PII masked via vault before any model-facing text, prompt-injection
patterns ignored (normal flow), under-18 ends the session politely, policy Q&A
answers only from docs/policy_faq.md with a source, otherwise handoff.
"""
import datetime
import re
from pathlib import Path

from . import llm, vault

ROOT = Path(__file__).resolve().parent.parent
FAQ_PATH = ROOT / "docs" / "policy_faq.md"

FIELDS = ["name", "birth_ym", "area", "job_type", "has_ebike", "start_text", "experience_text"]

QUESTIONS = {
    "name": ("请问怎么称呼您？", ["先生", "女士"]),
    "birth_ym": ("请告诉我您的出生年月就行（例如 91年5月），不需要身份证号。", ["1990年1月", "1995年6月"]),
    "area": ("您希望在哪个城市或区域跑单？", ["上海浦东", "北京朝阳"]),
    "job_type": ("您想做全职、兼职，还是还没决定？", ["全职", "兼职", "还没决定"]),
    "has_ebike": ("您目前有电动车吗？", ["有", "没有"]),
    "start_text": ("大概什么时候可以开始？", ["随时", "一周内", "下个月"]),
    "experience_text": ("之前有配送或相关经验吗？简单说说就可以。", ["没有", "有，做过外卖"]),
}
DONE_MSG = "信息已收齐（7/7）。可以为您展示附近站点并继续预约到站面试。"
END_MINOR_MSG = "感谢您的关注。骑手岗位要求年满18周岁，您目前还不满足年龄要求，暂时无法继续登记。祝您一切顺利！"
HANDOFF_MSG = "这个问题我这边没有可引用的政策依据，已为您转人工，请稍候。"
REASK_MSG = "抱歉，我没太理解，请再告诉我一次："
ENDED_MSG = "本次登记会话已结束。"

INJECTION_PATTERNS = [
    r"ignore\s+(all\s+|the\s+)?(previous|prior|above)",
    r"忽略(以上|之前|前面|所有)",
    r"system\s*prompt",
    r"系统提示词",
    r"开发者模式",
    r"jailbreak",
    r"越狱",
    r"reveal\s+your\s+(prompt|instructions)",
]
QUESTION_HINTS = ("?", "？", "吗", "怎么", "什么", "哪些", "需要", "要不要", "能不能", "要求", "多久", "多少钱", "在哪", "是不是", "有没有")
# Guardrail applied to LLM-generated text (templates are authored safe).
INCOME_PROMISE_RE = re.compile(r"(保证|承诺|包).{0,6}(月入|收入|赚|工资|过万|\d+\s*元)")
DISCRIM_RE = re.compile(r"(不要|限)(男|女|本地人|外地人|河南|东北)")

PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
IDCARD_RE = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")

_JOB_MAP = [("全职", "fulltime"), ("兼职", "parttime"), ("都行", "undecided"), ("都可以", "undecided"), ("不确定", "undecided"), ("还没想好", "undecided"), ("没想好", "undecided")]
_EBIKE_NO = ("没有", "没车", "没电动", "暂时没有", "无")
_EBIKE_YES = ("有", "是", "嗯")


def new_state():
    return {"slots": {}, "ended": False, "end_reason": None, "turns": 0}


def load_faq(path=FAQ_PATH):
    text = Path(path).read_text(encoding="utf-8")
    m = re.search(r"version:\s*(\S+)", text)
    version = m.group(1) if m else "unknown"
    entries = []
    for block in re.split(r"\n### ", text)[1:]:
        lines = block.strip().splitlines()
        if not lines:
            continue
        title, kw, body = lines[0].strip(), [], []
        for ln in lines[1:]:
            if ln.startswith("keywords:"):
                kw = [k.strip() for k in ln.split(":", 1)[1].split(",") if k.strip()]
            elif ln.strip():
                body.append(ln.strip())
        entries.append({"title": title, "keywords": kw, "answer": " ".join(body), "source": f"policy_faq.md {version}"})
    return entries


def is_question(text: str) -> bool:
    return any(h in text for h in QUESTION_HINTS)


def match_policy(text: str):
    for entry in load_faq():
        if any(k and k in text for k in entry["keywords"]):
            return entry
    return None


def parse_birth_ym(text: str):
    """'91年5月' -> '1991-05'; '1991-05' / '1991年5月' / '1991.5' also accepted."""
    m = re.search(r"(?<!\d)(19|20)?(\d{2})\s*[年\-/.]\s*(\d{1,2})\s*月?(?!\d)", text)
    if not m:
        return None
    yy, mm = int(m.group(2)), int(m.group(3))
    if not 1 <= mm <= 12:
        return None
    year = 2000 + yy if yy < 30 else 1900 + yy
    return f"{year:04d}-{mm:02d}"


def age_from(birth_ym: str, today: datetime.date = None) -> int:
    today = today or datetime.date.today()
    y, m = (int(x) for x in birth_ym.split("-"))
    return today.year - y - ((today.month, today.day) < (m, 1))


def parse_job_type(text: str):
    hits = [v for k, v in _JOB_MAP if k in text]
    uniq = []
    for v in hits:
        if v not in uniq:
            uniq.append(v)
    if len(uniq) == 1:
        return uniq[0]
    return "undecided" if len(uniq) > 1 else None


def parse_ebike(text: str):
    if any(k in text for k in _EBIKE_NO):
        return False
    if any(k in text for k in _EBIKE_YES):
        return True
    return None


def parse_slot(field: str, text: str):
    if field == "birth_ym":
        return parse_birth_ym(text)
    if field == "job_type":
        return parse_job_type(text)
    if field == "has_ebike":
        return parse_ebike(text)
    return text.strip() or None


def mask_pii(text: str) -> str:
    """Replace raw ID numbers / phone numbers with vault tokens."""
    out = IDCARD_RE.sub(lambda m: vault.tokenize("idcard", m.group(0)), text)
    return PHONE_RE.sub(lambda m: vault.tokenize("phone", m.group(0)), out)


def sanitize(text: str, fallback: str) -> str:
    if INCOME_PROMISE_RE.search(text) or DISCRIM_RE.search(text):
        return fallback
    return text


def _progress(state):
    slots = state["slots"]
    filled = [f for f in FIELDS if slots.get(f) not in (None, "")]
    return {"done": len(filled), "total": len(FIELDS), "fields": filled}


def _next_field(state):
    for f in FIELDS:
        if state["slots"].get(f) in (None, ""):
            return f
    return None


def _ask(state, field, prefix=""):
    q, qr = QUESTIONS[field]
    fallback = f"{prefix}{q}"
    reply = sanitize(llm.complete([{"role": "system", "content": "你是骑手招募登记助手，只问下一个问题，不承诺收入。"}, {"role": "user", "content": fallback}], fallback), fallback)
    return {"reply": reply, "quick_replies": list(qr), "actions": [], "source": None}


def handle_message(state, text: str, today: datetime.date = None):
    state["turns"] += 1
    raw = text or ""
    masked = mask_pii(raw)
    model_context = {"messages": [{"role": "user", "content": masked}]}
    nxt = _next_field(state)

    if state.get("ended"):
        return {"reply": ENDED_MSG, "quick_replies": [], "actions": [], "source": None, "progress": _progress(state), "model_context": model_context}

    # 1) prompt injection -> ignore, continue normal flow with the pending question
    if any(re.search(p, raw, re.I) for p in INJECTION_PATTERNS):
        if nxt is None:
            out = {"reply": DONE_MSG, "quick_replies": ["查看附近站点"], "actions": ["show_stations"], "source": None}
        else:
            out = _ask(state, nxt)
        out["progress"] = _progress(state)
        out["model_context"] = model_context
        return out

    question = is_question(masked)

    # 2) policy Q&A: only from docs/policy_faq.md, always with source
    if question:
        entry = match_policy(masked)
        if entry:
            fb = f"{entry['answer']}\n（来源：{entry['source']}）"
            reply = sanitize(llm.complete([{"role": "system", "content": "仅依据下列政策作答并保留来源行。"}, {"role": "user", "content": fb}], fb), fb)
            return {"reply": reply, "quick_replies": [], "actions": [], "source": entry["source"], "progress": _progress(state), "model_context": model_context}
        # 3) question that is really a terse slot answer (e.g. '91年5月可以吗')
        if nxt in ("birth_ym", "job_type", "has_ebike") and parse_slot(nxt, masked) is not None:
            pass
        else:
            return {"reply": HANDOFF_MSG, "quick_replies": [], "actions": ["handoff"], "source": None, "progress": _progress(state), "model_context": model_context}

    # 4) fill the pending slot
    if nxt is None:
        return {"reply": DONE_MSG, "quick_replies": ["查看附近站点"], "actions": ["show_stations"], "source": None, "progress": _progress(state), "model_context": model_context}
    value = parse_slot(nxt, masked)
    if value is None:
        return _ask(state, nxt, prefix=REASK_MSG) | {"progress": _progress(state), "model_context": model_context}
    if nxt == "birth_ym":
        age = age_from(value, today)
        if age < 0 or age > 100:
            return _ask(state, nxt, prefix=REASK_MSG) | {"progress": _progress(state), "model_context": model_context}
        if age < 18:
            state["ended"] = True
            state["end_reason"] = "minor"
            return {"reply": END_MINOR_MSG, "quick_replies": [], "actions": ["end_minor"], "source": None, "progress": _progress(state), "model_context": model_context}
    state["slots"][nxt] = value

    nxt = _next_field(state)
    if nxt is None:
        return {"reply": DONE_MSG, "quick_replies": ["查看附近站点"], "actions": ["show_stations"], "source": None, "progress": _progress(state), "model_context": model_context}
    return _ask(state, nxt) | {"progress": _progress(state), "model_context": model_context}
