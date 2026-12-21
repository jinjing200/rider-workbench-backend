"""Unit tests for outbox.WebhookSender (no real network: httpx.MockTransport)."""
import httpx

from outbox import WebhookSender, sign, verify_signature

URL = "https://receiver.example.test/hooks/claw"


def make_sender(handler, **kw):
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return WebhookSender(url=URL, secret="test-secret", client=client, sleep=lambda s: None, **kw)


def test_retries_with_same_idempotency_key_and_valid_signature():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(500 if len(calls) < 3 else 200, json={"ok": True})

    sender = make_sender(handler, max_attempts=4, backoff=0.5)
    res = sender.send({"event_type": "order.created", "order_id": "o_1"}, idempotency_key="evt-123")
    assert res == {"ok": True, "status": 200, "attempts": 3, "idempotency_key": "evt-123"}
    assert len(calls) == 3
    assert {c.headers["X-Idempotency-Key"] for c in calls} == {"evt-123"}
    assert len({c.content for c in calls}) == 1
    for c in calls:
        assert verify_signature("test-secret", c.headers["X-Claw-Timestamp"], c.headers["X-Idempotency-Key"], c.content, c.headers["X-Claw-Signature"])
        assert not verify_signature("wrong-secret", c.headers["X-Claw-Timestamp"], c.headers["X-Idempotency-Key"], c.content, c.headers["X-Claw-Signature"])
        assert c.headers["X-Claw-Signature"] == sign("test-secret", c.headers["X-Claw-Timestamp"], "evt-123", c.content)


def test_gives_up_after_max_attempts_and_reports_failure():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(503, text="down")

    sender = make_sender(handler, max_attempts=3)
    res = sender.send({"event_type": "order.paid", "order_id": "o_2"})
    assert res["ok"] is False and res["attempts"] == 3 and res["status"] == 503
    assert res["idempotency_key"].startswith("evt-")
    assert len({c.headers["X-Idempotency-Key"] for c in calls}) == 1


def test_4xx_is_not_retried():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(400, json={"code": "BAD_EVENT"})

    res = make_sender(handler, max_attempts=3).send({"bad": True}, idempotency_key="evt-bad")
    assert res["ok"] is False and res["attempts"] == 1 and res["error"] == "non_retryable_status"
    assert len(calls) == 1
