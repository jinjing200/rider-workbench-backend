"""AC1-7 tests for the workbench/business service (SQLite store, outbox, page)."""
import json
import re
import threading
import time

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app import store as store_mod, vault, workbench
from app.events import EventDispatcher, make_dispatcher
from app.main import app
from outbox import WebhookSender, verify_signature

SECRET = "test-webhook-secret"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAW_DB_PATH", str(tmp_path / "test.db"))
    store_mod.reset_default()
    vault.reset()
    with TestClient(app) as c:
        yield c
    store_mod.reset_default()


def mk_candidate(c, name="王小明", phone="13812345678"):
    r = c.post("/api/v1/candidates", json={"name": name, "phone": phone})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def advance(c, cid, *statuses):
    for s in statuses:
        r = c.post(f"/api/v1/candidates/{cid}/status", json={"to": s})
        assert r.status_code == 200, r.text


def mk_station(c, open_quota=2, capacity=2, slot="2026-12-22T10:00:00+08:00"):
    r = c.post("/api/v1/stations", json={"id": "st_1", "name": "浦东站", "lat": 31.23, "lng": 121.47, "open_quota": open_quota})
    assert r.status_code == 201, r.text
    r = c.post("/api/v1/stations/st_1/slots", json={"slot_start": slot, "capacity": capacity})
    assert r.status_code == 201, r.text
    return slot


# ---- AC1: candidate state machine -----------------------------------------
def test_ac1_state_machine_legal_and_illegal(client):
    cid = mk_candidate(client)
    assert client.get(f"/api/v1/candidates/{cid}").json()["status"] == "new"

    # illegal from new
    r = client.post(f"/api/v1/candidates/{cid}/status", json={"to": "hired"})
    assert r.status_code == 409
    body = r.json()
    assert set(body) == {"code", "message"} and body["code"] == "ILLEGAL_TRANSITION"
    assert client.post(f"/api/v1/candidates/{cid}/status", json={"to": "nope"}).status_code == 409
    assert client.post("/api/v1/candidates/cand_missing/status", json={"to": "collecting"}).status_code == 404

    # legal path: new -> collecting -> complete -> booked (via booking) -> interviewed -> hired -> handoff
    advance(client, cid, "collecting", "complete")
    slot = mk_station(client)
    r = client.post("/api/v1/bookings", json={"candidate_id": cid, "station_id": "st_1", "slot_start": slot})
    assert r.status_code == 201, r.text
    assert client.get(f"/api/v1/candidates/{cid}").json()["status"] == "booked"
    # illegal while booked
    r = client.post(f"/api/v1/candidates/{cid}/status", json={"to": "hired"})
    assert r.status_code == 409 and r.json()["code"] == "ILLEGAL_TRANSITION"
    advance(client, cid, "interviewed", "hired", "handoff")
    assert client.get(f"/api/v1/candidates/{cid}").json()["status"] == "handoff"
    # handoff is terminal
    assert client.post(f"/api/v1/candidates/{cid}/status", json={"to": "collecting"}).status_code == 409

    # rejected is terminal too
    cid2 = mk_candidate(client, "李四", "13900002222")
    advance(client, cid2, "rejected")
    r = client.post(f"/api/v1/candidates/{cid2}/status", json={"to": "collecting"})
    assert r.status_code == 409 and r.json()["code"] == "ILLEGAL_TRANSITION"

    # every legal transition produced an event
    events = client.get("/api/v1/events").json()["items"]
    types = [e["event_type"] for e in events]
    assert types.count("candidate.completed") == 1
    assert types.count("handoff.requested") == 1
    assert types.count("booking.created") == 1
    updated = [e["payload"]["data"] for e in events if e["event_type"] == "candidate.updated"]
    assert {"candidate_id": cid, "from": "new", "to": "collecting", "reason": None} in updated


# ---- AC2: quota never oversold --------------------------------------------
def test_ac2_quota_claim_and_cancel_release(client):
    slot = mk_station(client, open_quota=2, capacity=2)
    cids = [mk_candidate(client, f"骑手{i}", f"1380000000{i}") for i in range(3)]
    for cid in cids:
        advance(client, cid, "collecting", "complete")

    b1 = client.post("/api/v1/bookings", json={"candidate_id": cids[0], "station_id": "st_1", "slot_start": slot})
    b2 = client.post("/api/v1/bookings", json={"candidate_id": cids[1], "station_id": "st_1", "slot_start": slot})
    b3 = client.post("/api/v1/bookings", json={"candidate_id": cids[2], "station_id": "st_1", "slot_start": slot})
    assert b1.status_code == 201 and b2.status_code == 201
    assert b3.status_code == 409 and b3.json()["code"] == "quota_exhausted"
    st = client.get("/api/v1/stations").json()["items"][0]
    assert st["open_quota"] == 0
    slots = client.get("/api/v1/stations/st_1/slots").json()["items"]
    assert slots[0]["taken"] == 2 and slots[0]["capacity"] == 2
    # candidate that failed to book stays complete
    assert client.get(f"/api/v1/candidates/{cids[2]}").json()["status"] == "complete"

    # cancel releases both slot and station quota; double cancel is rejected
    rc = client.post(f"/api/v1/bookings/{b1.json()['id']}/cancel")
    assert rc.status_code == 200 and rc.json()["status"] == "cancelled"
    assert client.post(f"/api/v1/bookings/{b1.json()['id']}/cancel").status_code == 409
    assert client.get("/api/v1/stations").json()["items"][0]["open_quota"] == 1
    assert client.get(f"/api/v1/candidates/{cids[0]}").json()["status"] == "complete"
    b3b = client.post("/api/v1/bookings", json={"candidate_id": cids[2], "station_id": "st_1", "slot_start": slot})
    assert b3b.status_code == 201


def test_ac2_concurrent_store_claim_never_oversells(client):
    slot = mk_station(client, open_quota=3, capacity=3)
    cids = []
    for i in range(20):
        cid = mk_candidate(client, f"并发{i}", f"1370000{i:04d}")
        advance(client, cid, "collecting", "complete")
        cids.append(cid)
    st = store_mod.default_store()
    outcomes, barrier = [], threading.Barrier(len(cids))

    def book(cid):
        barrier.wait()
        try:
            st.create_booking(cid, "st_1", slot)
            outcomes.append("ok")
        except store_mod.QuotaExhausted:
            outcomes.append("full")

    threads = [threading.Thread(target=book, args=(cid,)) for cid in cids]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert outcomes.count("ok") == 3 and outcomes.count("full") == 17
    assert st.get_slot("st_1", slot)["taken"] == 3
    assert st.get_station("st_1")["open_quota"] == 0
    assert len([b for b in st.list_bookings() if b["status"] == "booked"]) == 3


# ---- AC4: events, signature, retry, idempotency ---------------------------
class Receiver:
    """Fake webhook receiver: verifies HMAC, fails first N calls, dedups by key."""

    def __init__(self, secret=SECRET, fail_first=0):
        self.secret = secret
        self.fail_first = fail_first
        self.calls = []
        self.seen = set()
        self.accepted = []

    def handler(self, request: httpx.Request):
        key = request.headers.get("X-Idempotency-Key")
        ts = request.headers.get("X-Claw-Timestamp")
        sig = request.headers.get("X-Claw-Signature")
        sig_ok = verify_signature(self.secret, ts, key, request.content, sig)
        self.calls.append({"key": key, "body": request.content, "sig_ok": sig_ok})
        if not sig_ok:
            return httpx.Response(401, json={"code": "BAD_SIGNATURE", "message": "bad signature"})
        if len(self.calls) <= self.fail_first:
            return httpx.Response(500, json={"code": "TEMP", "message": "try again"})
        if key in self.seen:
            return httpx.Response(200, json={"ok": True, "duplicate": True})
        self.seen.add(key)
        self.accepted.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"ok": True})


def dispatcher_for(receiver, max_attempts=4):
    client = httpx.Client(transport=httpx.MockTransport(receiver.handler))
    sender = WebhookSender(url="https://receiver.example.test/hook", secret=SECRET,
                           client=client, max_attempts=max_attempts, backoff=0, sleep=lambda s: None)
    return EventDispatcher(sender)


def seed_all_event_types(c):
    """create, collecting, complete(+completed), booking(+booked), cancel(+complete), handoff = 10 events."""
    slot = mk_station(c, open_quota=1, capacity=1)
    cid = mk_candidate(c)
    advance(c, cid, "collecting", "complete")
    bk = c.post("/api/v1/bookings", json={"candidate_id": cid, "station_id": "st_1", "slot_start": slot}).json()
    c.post(f"/api/v1/bookings/{bk['id']}/cancel")
    c.post(f"/api/v1/candidates/{cid}/status", json={"to": "handoff"})
    return 10


def test_ac4_events_written_for_every_state_change(client):
    seed_all_event_types(client)
    events = client.get("/api/v1/events").json()["items"]
    types = {e["event_type"] for e in events}
    assert types == {"candidate.created", "candidate.updated", "candidate.completed",
                     "booking.created", "booking.cancelled", "handoff.requested"}
    assert all(e["status"] == "pending" and e["idempotency_key"] == e["event_id"] for e in events)


def test_ac4_signed_delivery_retry_and_no_duplicate_send(client):
    n = seed_all_event_types(client)
    rec = Receiver(fail_first=2)
    disp = dispatcher_for(rec, max_attempts=4)
    results = disp.deliver_pending()
    assert len(results) == n and all(r["ok"] for r in results)
    # first event needed 3 attempts; every attempt carried a valid signature and the same key
    first_key = results[0]["idempotency_key"]
    first_calls = [x for x in rec.calls if x["key"] == first_key]
    assert len(first_calls) == 3 and results[0]["attempts"] == 3
    assert all(x["sig_ok"] for x in rec.calls)
    assert len({x["body"] for x in first_calls}) == 1
    assert len(rec.accepted) == n and len(rec.seen) == n
    assert {e["event_type"] for e in rec.accepted} == {
        "candidate.created", "candidate.updated", "candidate.completed",
        "booking.created", "booking.cancelled", "handoff.requested"}

    # second dispatch: nothing pending -> sender does not duplicate
    calls_before = len(rec.calls)
    assert disp.deliver_pending() == []
    assert len(rec.calls) == calls_before
    events = client.get("/api/v1/events").json()["items"]
    assert all(e["status"] == "delivered" for e in events)


def test_ac4_duplicate_delivery_is_idempotent(client):
    n = seed_all_event_types(client)
    rec = Receiver()
    disp = dispatcher_for(rec)
    disp.deliver_pending()
    assert len(rec.accepted) == n
    # simulate crash after send, before row marked delivered: row goes back to pending
    st = store_mod.default_store()
    first_event = st.list_events()[0]
    st.reset_event_to_pending(first_event["event_id"])
    again = disp.deliver_pending()
    assert len(again) == 1 and again[0]["ok"] is True
    # receiver saw the same key twice and deduped: accepted list unchanged
    assert len(rec.accepted) == n
    assert len([x for x in rec.calls if x["key"] == first_event["idempotency_key"]]) == 2


def test_ac4_bad_signature_and_exhausted_retries_mark_failed(client):
    seed_all_event_types(client)
    # wrong secret -> receiver returns 401 (non-retryable) -> failed after 1 attempt
    bad = Receiver(secret="other-secret")
    client_bad = httpx.Client(transport=httpx.MockTransport(bad.handler))
    sender_bad = WebhookSender(url="https://r.test/h", secret=SECRET, client=client_bad, max_attempts=3, backoff=0, sleep=lambda s: None)
    res = EventDispatcher(sender_bad).deliver_pending()
    assert all(r["ok"] is False and r["attempts"] == 1 for r in res)
    assert all(not x["sig_ok"] for x in bad.calls)
    events = client.get("/api/v1/events").json()["items"]
    assert all(e["status"] == "failed" for e in events)

    # always-500 receiver -> retried max_attempts times with the same key, then failed
    st = store_mod.default_store()
    for e in events:
        st.reset_event_to_pending(e["event_id"])
    down = Receiver(fail_first=1000)
    res2 = dispatcher_for(down, max_attempts=3).deliver_pending()
    assert all(r["ok"] is False and r["attempts"] == 3 for r in res2)
    assert len(down.calls) == 10 * 3
    keys_per_event = {}
    for x in down.calls:
        keys_per_event[x["key"]] = keys_per_event.get(x["key"], 0) + 1
    assert set(keys_per_event.values()) == {3}
    assert all(e["status"] == "failed" for e in client.get("/api/v1/events").json()["items"])


def test_ac4_real_http_delivery_to_local_receiver(client):
    n = seed_all_event_types(client)
    rec = Receiver(fail_first=1)
    recv_app = FastAPI()

    @recv_app.post("/hook")
    async def hook(request: Request):
        resp = rec.handler(httpx.Request(request.method, str(request.url), content=await request.body(), headers=dict(request.headers)))
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=resp.status_code, content=json.loads(resp.content))

    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    server = uvicorn.Server(uvicorn.Config(recv_app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.02)
    try:
        disp = make_dispatcher(f"http://127.0.0.1:{port}/hook", SECRET, max_attempts=3, backoff=0, sleep=lambda s: None)
        results = disp.deliver_pending()
        assert len(results) == n and all(r["ok"] for r in results)
        assert results[0]["attempts"] == 2  # first call 500, retry succeeded
        assert len(rec.accepted) == n and all(x["sig_ok"] for x in rec.calls)
        assert len(rec.calls) == n + 1
    finally:
        server.should_exit = True
        t.join(timeout=5)


# ---- AC5: masking, reason-gated contact, reject reason ---------------------
def test_ac5_workbench_masked_contact_audit_and_reject(client, monkeypatch):
    cid = mk_candidate(client, "王小明", "13812345678")
    listing = client.get("/api/v1/workbench/candidates")
    assert listing.status_code == 200
    item = listing.json()["items"][0]
    assert item["phone_masked"] == "138****5678" and item["name_masked"] == "王**"
    raw = listing.text
    assert "13812345678" not in raw and "王小明" not in raw
    assert client.get(f"/api/v1/candidates/{cid}").json()["phone_masked"] == "138****5678"

    # vault mock spy: contact view must call detokenize with the operator's reason
    calls = []
    real = vault.detokenize

    def spy(token, reason):
        calls.append((token, reason))
        return real(token, reason)

    monkeypatch.setattr(workbench.VAULT, "detokenize", spy)

    r = client.get(f"/api/v1/workbench/candidates/{cid}/contact")
    assert r.status_code == 400 and r.json()["code"] == "REASON_REQUIRED" and set(r.json()) == {"code", "message"}
    r = client.request("GET", f"/api/v1/workbench/candidates/{cid}/contact", json={"reason": "   "})
    assert r.status_code == 400 and r.json()["code"] == "REASON_REQUIRED"
    assert calls == []  # vault never touched without a reason

    r = client.request("GET", f"/api/v1/workbench/candidates/{cid}/contact",
                       json={"reason": "回访确认面试时间"}, headers={"X-Operator": "zhou"})
    assert r.status_code == 200, r.text
    assert r.json()["phone"] == "13812345678" and r.json()["name"] == "王小明"
    assert len(calls) == 2 and calls[0][1] == "回访确认面试时间"
    audit = client.get("/api/v1/workbench/audit").json()["items"]
    assert len(audit) == 1
    assert audit[0]["action"] == "view_contact" and audit[0]["reason"] == "回访确认面试时间"
    assert audit[0]["actor"] == "zhou" and audit[0]["candidate_id"] == cid
    assert "13812345678" not in json.dumps(audit, ensure_ascii=False)

    # reject ("标记不合适") requires a reason
    r = client.post(f"/api/v1/workbench/candidates/{cid}/reject", json={})
    assert r.status_code == 400 and r.json()["code"] == "REASON_REQUIRED"
    r = client.post(f"/api/v1/workbench/candidates/{cid}/reject", json={"reason": "  "})
    assert r.status_code == 400
    r = client.post(f"/api/v1/workbench/candidates/{cid}/reject", json={"reason": "年龄不符"}, headers={"X-Operator": "zhou"})
    assert r.status_code == 200 and r.json()["status"] == "rejected" and r.json()["reject_reason"] == "年龄不符"
    # rejected is terminal: rejecting again is a conflict
    r = client.post(f"/api/v1/workbench/candidates/{cid}/reject", json={"reason": "重复"})
    assert r.status_code == 409 and r.json()["code"] == "ILLEGAL_TRANSITION"
    assert any(a["action"] == "reject" for a in client.get("/api/v1/workbench/audit").json()["items"])


# ---- AC6: watermark page ---------------------------------------------------
def test_ac6_workbench_page_has_operator_watermark(client):
    mk_candidate(client, "王小明", "13812345678")
    r = client.get("/workbench", params={"operator": "运营小周", "operator_id": "op-42"})
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    body = r.text
    assert "data-testid='watermark'" in body
    assert "运营小周" in body and "op-42" in body
    assert re.search(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} UTC", body)
    assert "138****5678" in body and "13812345678" not in body
    assert "position:fixed" in body and "pointer-events:none" in body


# ---- AC7: OpenAPI + contract error shape -----------------------------------
def test_ac7_openapi_paths_and_error_bodies(client):
    spec = client.get("/openapi.json")
    assert spec.status_code == 200
    paths = spec.json()["paths"]
    for p in [
        "/api/v1/candidates", "/api/v1/candidates/{cid}", "/api/v1/candidates/{cid}/status",
        "/api/v1/stations", "/api/v1/stations/{sid}/slots", "/api/v1/bookings",
        "/api/v1/bookings/{bid}/cancel", "/api/v1/workbench/candidates",
        "/api/v1/workbench/candidates/{cid}/contact", "/api/v1/workbench/candidates/{cid}/reject",
        "/api/v1/workbench/audit", "/api/v1/events", "/api/v1/vault/detokenize", "/workbench",
    ]:
        assert p in paths, f"missing path {p}"

    def assert_err(resp, status, code=None):
        assert resp.status_code == status, resp.text
        body = resp.json()
        assert set(body) == {"code", "message"} and isinstance(body["code"], str) and body["message"]
        if code:
            assert body["code"] == code

    assert_err(client.get("/api/v1/no-such-route"), 404)
    assert_err(client.get("/api/v1/candidates/cand_missing"), 404, "CANDIDATE_NOT_FOUND")
    cid = mk_candidate(client)
    assert_err(client.post(f"/api/v1/candidates/{cid}/status", json={"to": "hired"}), 409, "ILLEGAL_TRANSITION")
    assert_err(client.post("/api/v1/candidates", json={}), 422, "VALIDATION_ERROR")
    assert_err(client.post("/api/v1/vault/detokenize", json={"token": "〔手机号_1〕"}), 400, "REASON_REQUIRED")
    assert_err(client.post(f"/api/v1/workbench/candidates/{cid}/reject", json={"reason": ""}), 400, "REASON_REQUIRED")
