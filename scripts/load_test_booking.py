#!/usr/bin/env python3
"""AC3 stress test: 50 threads book the last 5 slots of one station.

Runs the real FastAPI app on 127.0.0.1 (uvicorn in a thread) against a temp
SQLite file, seeds 1 station (capacity 5) + 50 candidates in status complete,
fires 50 concurrent POST /api/v1/bookings behind a Barrier, then checks the
DB invariants. Exits non-zero unless successes == 5 and no oversell happened.
"""
import os
import socket
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import httpx  # noqa: E402
import uvicorn  # noqa: E402

THREADS = 50
CAPACITY = 5
SLOT = "2026-12-22T10:00:00+08:00"


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def main():
    tmpdir = tempfile.mkdtemp(prefix="claw_load_")
    os.environ["CLAW_DB_PATH"] = os.path.join(tmpdir, "load.db")
    from app import store as store_mod, vault
    from app.main import app

    store_mod.reset_default()
    vault.reset()
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            if httpx.get(base + "/health", timeout=0.5).status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.05)
    else:
        print("server did not start")
        return 2

    with httpx.Client(base_url=base, timeout=30.0) as c:
        r = c.post("/api/v1/stations", json={"id": "st_load", "name": "压测站点", "lat": 31.23, "lng": 121.47, "open_quota": CAPACITY})
        assert r.status_code == 201, r.text
        r = c.post("/api/v1/stations/st_load/slots", json={"slot_start": SLOT, "capacity": CAPACITY})
        assert r.status_code == 201, r.text
        cids = []
        for i in range(THREADS):
            r = c.post("/api/v1/candidates", json={"name": f"测试{i:02d}", "phone": f"1380000{i:04d}"})
            assert r.status_code == 201, r.text
            cid = r.json()["id"]
            assert c.post(f"/api/v1/candidates/{cid}/status", json={"to": "collecting"}).status_code == 200
            assert c.post(f"/api/v1/candidates/{cid}/status", json={"to": "complete"}).status_code == 200
            cids.append(cid)

    barrier = threading.Barrier(THREADS)
    results = [None] * THREADS

    def worker(i):
        with httpx.Client(base_url=base, timeout=30.0) as c:
            barrier.wait()
            r = c.post("/api/v1/bookings", json={"candidate_id": cids[i], "station_id": "st_load", "slot_start": SLOT})
            body = r.json()
            results[i] = (r.status_code, body.get("code") if isinstance(body, dict) else None, body.get("id") if r.status_code == 201 else None)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(THREADS)]
    t0 = time.time()
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    elapsed = time.time() - t0

    ok = [x for x in results if x[0] == 201]
    quota_fail = [x for x in results if x[0] == 409 and x[1] == "quota_exhausted"]
    other = [x for x in results if x[0] not in (201,) and not (x[0] == 409 and x[1] == "quota_exhausted")]

    st = store_mod.default_store()
    slot = st.get_slot("st_load", SLOT)
    station = st.get_station("st_load")
    bookings = [b for b in st.list_bookings() if b["status"] == "booked"]
    events = st.list_events()
    booking_events = [e for e in events if e["event_type"] == "booking.created"]

    print(f"server={base} db={os.environ['CLAW_DB_PATH']}")
    print(f"station=st_load capacity={CAPACITY} threads={THREADS} elapsed={elapsed:.2f}s")
    print(f"successes={len(ok)} failures={len(quota_fail) + len(other)} quota_exhausted={len(quota_fail)} other_errors={len(other)}")
    if other:
        print("other_error_samples=" + repr(other[:5]))
    print(f"slot.taken={slot['taken']}/{slot['capacity']} station.open_quota={station['open_quota']} booked_rows={len(bookings)} booking.created_events={len(booking_events)}")
    unique_candidates = len({b['candidate_id'] for b in bookings})
    good = len(ok) == CAPACITY and len(bookings) == CAPACITY and slot["taken"] == CAPACITY and station["open_quota"] == 0 and unique_candidates == CAPACITY and len(other) == 0
    print(f"RESULT: {'PASS' if good else 'FAIL'}")
    server.should_exit = True
    t.join(timeout=5)
    return 0 if good else 1


if __name__ == "__main__":
    sys.exit(main())
