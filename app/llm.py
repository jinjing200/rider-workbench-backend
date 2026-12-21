"""Optional LLM adapter.

Default (no OPENAI_BASE_URL / OPENAI_API_KEY): deterministic mock that returns
the caller's template text and makes NO network calls.

If both env vars are set, calls {OPENAI_BASE_URL}/chat/completions with stdlib
urllib; any error or empty answer falls back to the template. NOTE: this path
has not been exercised against a real endpoint in this repo's verification.
"""
import json
import os
import urllib.request


def enabled() -> bool:
    return bool(os.getenv("OPENAI_BASE_URL") and os.getenv("OPENAI_API_KEY"))


def complete(messages, fallback: str, timeout: int = 8) -> str:
    """Return model text if configured and reachable, else deterministic fallback."""
    if not enabled():
        return fallback
    url = os.environ["OPENAI_BASE_URL"].rstrip("/") + "/chat/completions"
    payload = {
        "model": os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
        "messages": messages,
        "temperature": 0.2,
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + os.environ["OPENAI_API_KEY"],
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        text = (data["choices"][0]["message"]["content"] or "").strip()
        return text or fallback
    except Exception:
        return fallback
