"""In-memory vault: tokenize PII so model-facing text never carries raw values.

Mappings live only in process memory, are never written to disk, and are only
exposed as tokens through GET. Plaintext comes back only via detokenize with a
non-empty audit reason.
"""
import threading

_LOCK = threading.Lock()
_COUNTERS = {}
_STORE = {}  # token -> {"type": str, "value": str}

TYPE_LABEL = {
    "phone": "手机号",
    "name": "姓名",
    "idcard": "身份证号",
    "email": "邮箱",
    "wechat": "微信号",
    "bankcard": "银行卡号",
    "address": "地址",
}


def tokenize(type_: str, value: str) -> str:
    """Return a placeholder like 〔手机号_1〕 for (type, value); reuse if seen."""
    type_ = (type_ or "other").strip()
    value = value or ""
    label = TYPE_LABEL.get(type_, type_)
    with _LOCK:
        for tok, rec in _STORE.items():
            if rec["type"] == type_ and rec["value"] == value:
                return tok
        _COUNTERS[type_] = _COUNTERS.get(type_, 0) + 1
        tok = f"〔{label}_{_COUNTERS[type_]}〕"
        _STORE[tok] = {"type": type_, "value": value}
        return tok


def detokenize(token: str, reason: str):
    """Return plaintext only when a non-empty reason is supplied.

    Raises ValueError for a missing/blank reason, KeyError for unknown token.
    """
    if not (reason or "").strip():
        raise ValueError("reason is required")
    with _LOCK:
        rec = _STORE.get(token)
        if rec is None:
            raise KeyError(token)
        return rec["value"]


def tokens():
    """List known placeholders only (never plaintext)."""
    with _LOCK:
        return list(_STORE.keys())


def reset():
    """Test helper: drop all mappings."""
    with _LOCK:
        _STORE.clear()
        _COUNTERS.clear()
