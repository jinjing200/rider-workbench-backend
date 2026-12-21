# REPORT — ClawHunt #1806 招聘工作台与业务服务 (rider recruitment backend, demo)

Date: 2026-12-21. Machine: macOS, Python 3.9.6, venv `/Users/liujinjing/rider-recruit-demo/.venv/bin/python`. No docker / node / browser / network / remote used. No git commits made.

## Files added / changed

| File | Status | Lines | What |
| --- | --- | --- | --- |
| `app/store.py` | new | 417 | SQLite (WAL) storage: candidates, stations, slots, bookings, outbox_events, audit; `ALLOWED` state machine; atomic quota claim (`UPDATE slots ... WHERE taken < capacity` + `UPDATE stations ... open_quota > 0` in `BEGIN IMMEDIATE`) |
| `app/workbench.py` | new | 313 | `/api/v1` workbench + business endpoints, masking, vault mock call + audit, reject-with-reason, `GET /workbench` HTML with CSS watermark |
| `app/events.py` | new | 66 | `EventDispatcher.deliver_pending()` over existing `outbox.WebhookSender`; CLI `python -m app.events` |
| `app/main.py` | changed | 93 | includes workbench router; uniform `{code,message}` handlers for `ApiError`, HTTP 404/4xx, 422 validation |
| `scripts/load_test_booking.py` | new | 116 | AC3: real uvicorn + 50 threads booking last 5 slots; non-zero exit unless successes == 5 |
| `tests/test_workbench.py` | new | 402 | 11 tests for AC1, AC2, AC4, AC5, AC6, AC7 (incl. MockTransport + local uvicorn webhook receiver) |
| `.gitignore` | changed | +1 | ignore `data/` (SQLite runtime dir) |
| `README.md` | changed | — | Run / Test / load-test / endpoints / real outputs / verified-vs-unverified |
| `REPORT.md` | new | — | this file |

## Exact commands + real outputs

### 1. pytest — `.venv/bin/python -m pytest -q`

```text
......................                                                   [100%]
22 passed in 1.00s
```

(Existing 11 tests: 8 contract + 3 outbox; new 11 tests in `tests/test_workbench.py`. Re-runs: `22 passed in 0.95s`, `22 passed in 0.98s`.)

What the 11 new tests prove:
- AC1 `test_ac1_state_machine_legal_and_illegal`: legal path `new→collecting→complete→booked→interviewed→hired→handoff` via API; illegal `new→hired`, `booked→hired`, `handoff→collecting`, `rejected→collecting` all 409 `ILLEGAL_TRANSITION` with `{code,message}`; unknown candidate 404; every transition produced `candidate.updated`, plus `candidate.completed` / `handoff.requested`.
- AC2 `test_ac2_quota_claim_and_cancel_release`: capacity 2 → 2 booked, 3rd 409 `quota_exhausted`, `open_quota=0`, `taken=2`; cancel releases both, double cancel 409, next booking succeeds. `test_ac2_concurrent_store_claim_never_oversells`: 20 threads, capacity 3 → exactly 3 ok / 17 `QuotaExhausted`, DB consistent.
- AC4 (5 tests): all 6 event types written as outbox rows with `idempotency_key == event_id`; delivery verifies `X-Claw-Signature`; first event failed twice (500) then succeeded on attempt 3 with identical body + key; second `deliver_pending()` sends nothing; simulated crash (row reset to pending) re-sends same key and receiver dedups (accepted list unchanged); wrong secret → receiver 401 → non-retryable `failed` after 1 attempt; always-500 → 3 attempts each with same key → `failed`; real local uvicorn receiver on 127.0.0.1: first call 500 then 200, 10 events accepted, 11 calls, all signatures valid.
- AC5 `test_ac5_workbench_masked_contact_audit_and_reject`: list shows `138****5678` / `王**` and raw values absent; contact without/blank reason 400 `REASON_REQUIRED` and vault mock not called; with reason → raw returned, vault mock called with that reason, audit row has actor/reason/candidate, no raw phone in audit; reject without/blank reason 400; with reason → `rejected` + `reject_reason`; second reject 409.
- AC6 `test_ac6_workbench_page_has_operator_watermark`: `/workbench?operator=运营小周&operator_id=op-42` returns HTML containing `data-testid='watermark'`, operator name, id, UTC timestamp, `position:fixed`, `pointer-events:none`, masked phone, no raw phone.
- AC7 `test_ac7_openapi_paths_and_error_bodies`: `/openapi.json` contains all 14 required paths; 404/409/422/400 bodies are exactly `{code,message}`.

### 2. AC3 load test — `.venv/bin/python scripts/load_test_booking.py`

```text
server=http://127.0.0.1:55733 db=/var/folders/_3/w4gv2zyx7bn5hy2j_hxlzsgm0000gn/T/claw_load_a1ivzf1p/load.db
station=st_load capacity=5 threads=50 elapsed=0.19s
successes=5 failures=45 quota_exhausted=45 other_errors=0
slot.taken=5/5 station.open_quota=0 booked_rows=5 booking.created_events=5
RESULT: PASS
exit=0
```

(50 real HTTP threads behind a `threading.Barrier`, real uvicorn server on 127.0.0.1, temp SQLite file; script asserts successes==5, 5 booked rows, distinct candidates, taken==5, open_quota==0.)

### 3. Live uvicorn smoke (temp DB `/tmp/claw_smoke.db`, removed afterwards)

```text
GET  /health -> {"status":"ok"}
POST /api/v1/candidates {"name":"王小明","phone":"13812345678"} ->
  {"id":"cand_7e5607c177ab","name_masked":"王**","phone_masked":"138****5678","status":"new","reject_reason":null,...}
GET  /api/v1/workbench/candidates -> {"items":[{... "name_masked":"王**","phone_masked":"138****5678" ...}],"masked":true}
POST /api/v1/workbench/candidates/x/reject {} -> 400 {"code":"REASON_REQUIRED","message":"reason is required to mark 不合适"}
GET  /workbench?operator=zhou&operator_id=op-42 -> data-testid='watermark' aria-hidden='true'><span>zhou · 2026-12-21 07:07:53 UTC · op-42
GET  /openapi.json -> 19 paths
```

## Blunt gaps vs customer criteria

- **AC0 成果优先 (runnable repo + start instructions)**: code runs locally in `/Users/liujinjing/rider-build/t3`; it has **not** been pushed to any public Git remote from this machine (task rules: no GitHub/remote/commits). Until pushed, this is not a "可浏览的源码仓库".
- **AC1 状态机**: satisfied by code + tests. Edge choice to confirm with customer: cancelling a booking reverts candidate `booked→complete` (emits `candidate.updated` only), and `rejected`/`handoff` are terminal.
- **AC2 名额不超卖**: satisfied at thread level with SQLite `BEGIN IMMEDIATE` + conditional UPDATE. **Not tested** with multiple processes/workers sharing one DB file, and no Postgres implementation (compose's postgres is unused).
- **AC3 50 并发抢最后 5 个**: real run passes (5/45, exit 0). Load test uses 50 client threads against one uvicorn worker; it is not a multi-host/k6 benchmark.
- **AC4 事件/Webhook**: outbox row written in the same transaction as each change; signed delivery, retry with same idempotency key, receiver-side dedupe, and sender no-duplicate all tested. **Gap**: no background dispatcher daemon — delivery only happens when `EventDispatcher.deliver_pending()` or `python -m app.events` is invoked; failed events stay `failed` (manual reset); no real third-party webhook endpoint was called.
- **AC5 掩码/理由/保险箱**: masked list by default; full contact requires non-empty reason; calls the **in-process vault mock** (`vault.detokenize`), not an HTTP call to the vault service; audit table records actor/action/reason/token. **Gap**: vault is in-memory, so after a restart contact returns 404 `TOKEN_NOT_FOUND`; no real auth — operator identity is a header/query default `demo-operator`.
- **AC6 页面水印（附截图）**: HTML page has a CSS overlay watermark (operator + UTC timestamp + operator id) and a pytest assertion. **NO SCREENSHOT was produced** — no browser on this machine. This criterion's "附截图" is NOT met; the screenshot must be taken on a machine with a browser (`GET /workbench`).
- **AC7 OpenAPI + 契约测试 + 一条命令全绿 + 验证记录**: `/openapi.json` (FastAPI auto-generated, 19 paths) + contract tests + `python -m pytest -q` → 22 passed; this REPORT.md + README real outputs are the verification record. **Gap**: error bodies `{code,message}` are enforced by tests, not declared as response schemas in OpenAPI; no external contract-test suite against a customer-provided spec file.
- **Docker / compose**: NOT built or run (no docker); compose still references postgres which the app does not use.
