"""HMAC-SHA256 signed webhook sender with retry and idempotency key.

Signature scheme: header X-Claw-Signature = "sha256=" + hex(hmac_sha256(
    secret, f"{timestamp}.{idempotency_key}.".encode() + body))
Headers: X-Claw-Timestamp, X-Idempotency-Key, X-Claw-Signature.
Retries reuse the same idempotency key and body so the receiver can dedupe.
"""
import hashlib
import hmac
import json
import time
import uuid

import httpx

RETRYABLE_STATUS = {429}


def sign(secret: str, timestamp: str, idempotency_key: str, body: bytes) -> str:
    msg = f"{timestamp}.{idempotency_key}.".encode("utf-8") + body
    digest = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    return "sha256=" + digest


def verify_signature(secret: str, timestamp: str, idempotency_key: str, body: bytes, signature: str) -> bool:
    expected = sign(secret, timestamp, idempotency_key, body)
    return hmac.compare_digest(expected, signature or "")


class WebhookSender:
    def __init__(self, url: str, secret: str, max_attempts: int = 3, backoff: float = 0.5,
                 timeout: float = 5.0, client: httpx.Client = None, sleep=time.sleep, clock=time.time):
        self.url = url
        self.secret = secret
        self.max_attempts = max(1, max_attempts)
        self.backoff = backoff
        self.client = client or httpx.Client(timeout=timeout)
        self.sleep = sleep
        self.clock = clock

    def send(self, event: dict, idempotency_key: str = None) -> dict:
        body = json.dumps(event, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        key = idempotency_key or f"evt-{uuid.uuid4().hex}"
        attempts, last_status, last_error = 0, None, None
        while attempts < self.max_attempts:
            attempts += 1
            ts = str(int(self.clock()))
            headers = {
                "Content-Type": "application/json",
                "User-Agent": "rider-recruit-demo-outbox/1.0",
                "X-Claw-Timestamp": ts,
                "X-Idempotency-Key": key,
                "X-Claw-Signature": sign(self.secret, ts, key, body),
            }
            try:
                resp = self.client.post(self.url, content=body, headers=headers)
                last_status = resp.status_code
                if 200 <= resp.status_code < 300:
                    return {"ok": True, "status": last_status, "attempts": attempts, "idempotency_key": key}
                if resp.status_code < 500 and resp.status_code not in RETRYABLE_STATUS:
                    return {"ok": False, "status": last_status, "attempts": attempts,
                            "idempotency_key": key, "error": "non_retryable_status"}
            except httpx.HTTPError as exc:
                last_error = type(exc).__name__
            if attempts < self.max_attempts and self.backoff:
                self.sleep(self.backoff * (2 ** (attempts - 1)))
        return {"ok": False, "status": last_status, "attempts": attempts, "idempotency_key": key,
                "error": last_error or "max_attempts_exhausted"}
