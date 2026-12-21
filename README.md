# rider-recruit-demo

Small, runnable reference implementation for the **共用接口契约 v1** subset plus the **招聘工作台与业务服务** (ClawHunt #1806) backend of a rider-recruitment platform.
All data and policy text here are **synthetic** (no real stations, prices, or personal data). This is a bid-time runnable artifact, so this README separates what was actually executed on the authoring machine from what was not.

## What is inside

| Path | Purpose |
| --- | --- |
| `app/main.py` | FastAPI app: `/health`, agent session endpoints, `/api/v1/vault/*`, workbench router, uniform `{code,message}` error handlers (incl. 404 / 422) |
| `app/agent.py` | Deterministic slot-filling state machine for 7 fields, under-18 exit, policy Q&A with source, handoff, prompt-injection ignore, PII masking |
| `app/vault.py` | In-memory token vault: placeholders like `〔手机号_1〕`; plaintext only via detokenize with a non-empty `reason` |
| `app/llm.py` | Optional LLM adapter; default deterministic mock with no network |
| `app/store.py` | **NEW** SQLite (stdlib `sqlite3`, WAL) storage: candidates, stations, slots, bookings, outbox_events, audit. Candidate state machine (`ALLOWED`). Quota claim = one `UPDATE slots SET taken=taken+1 WHERE ... AND taken < capacity` + `UPDATE stations SET open_quota=open_quota-1 WHERE open_quota>0` inside `BEGIN IMMEDIATE` |
| `app/workbench.py` | **NEW** `/api/v1` endpoints: candidates CRUD/status, stations/slots, bookings/cancel, workbench masked list, reason-gated full contact (vault mock + audit), reject with reason, audit list, events list, and server-rendered `GET /workbench` page with CSS operator watermark |
| `app/events.py` | **NEW** `EventDispatcher` delivering outbox rows via `outbox.WebhookSender`; `python -m app.events` CLI drains pending events once (env `CLAW_WEBHOOK_URL`, `CLAW_WEBHOOK_SECRET`) |
| `outbox.py` | HMAC-SHA256 signed webhook sender: `X-Claw-Signature`, `X-Claw-Timestamp`, `X-Idempotency-Key`, retry with backoff, same key across retries |
| `scripts/load_test_booking.py` | **NEW** AC3 stress script: real uvicorn on 127.0.0.1 + 50 threads booking the last 5 slots of one station; exits non-zero unless successes == 5 |
| `tests/test_contract.py`, `tests/test_outbox.py`, `tests/test_workbench.py` | pytest suite: 8 contract + 3 outbox + 11 workbench/AC tests |
| `Dockerfile`, `docker-compose.yml` | Container sketch (app + postgres:16) — **NOT verified**, see below |
| `REPORT.md` | **NEW** delivery report: commands, real outputs, gaps vs customer criteria |

## Endpoints added (contract v1 subset)

| Method | Path | Notes |
| --- | --- | --- |
| POST | `/api/v1/candidates` | `{name, phone}` → 201 masked candidate (status `new`); emits `candidate.created` |
| GET | `/api/v1/candidates` / `/api/v1/candidates/{cid}` | masked view |
| POST | `/api/v1/candidates/{cid}/status` | `{to, reason?}`; legal per state machine; illegal → 409 `{code:"ILLEGAL_TRANSITION", message}`; emits `candidate.updated` (+ `candidate.completed` / `handoff.requested`) |
| POST/GET | `/api/v1/stations`, `/api/v1/stations/{sid}/slots` | station `{id,name,lat,lng,open_quota}`; slot `{slot_start, capacity}` |
| POST | `/api/v1/bookings` | `{candidate_id, station_id, slot_start}`; candidate must be `complete`; full → 409 `{code:"quota_exhausted"}`; emits `booking.created` + candidate → `booked` |
| POST | `/api/v1/bookings/{bid}/cancel` | releases slot + `open_quota`, candidate back to `complete`; emits `booking.cancelled` |
| GET | `/api/v1/workbench/candidates` | masked list by default (`138****5678`, `王**`) |
| GET/POST | `/api/v1/workbench/candidates/{cid}/contact` | JSON body `{"reason": "..."}` (GET also accepts `?reason=`); blank/missing → 400 `REASON_REQUIRED`; calls vault mock detokenize + writes `audit` row |
| POST | `/api/v1/workbench/candidates/{cid}/reject` | `{"reason": "..."}` required else 400 `REASON_REQUIRED`; sets `rejected` + `reject_reason` |
| GET | `/api/v1/workbench/audit`, `/api/v1/events` | audit rows / outbox rows |
| GET | `/workbench` | server-rendered HTML (masked table) with CSS watermark overlay `operator · UTC time · operator_id` |

State machine: `new→collecting|rejected`, `collecting→complete|rejected|handoff`, `complete→booked|rejected|handoff`, `booked→interviewed|rejected|handoff`, `interviewed→hired|rejected|handoff`, `hired→handoff`; `rejected`/`handoff` terminal. Cancelling a booking returns the candidate `booked→complete` (internal revert, emits `candidate.updated` only).

Events: `candidate.created`, `candidate.updated`, `candidate.completed`, `booking.created`, `booking.cancelled`, `handoff.requested` — each written in the same SQLite transaction as the state change (transactional outbox), `idempotency_key = event_id`.

## Run

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --port 8000
# other terminal
curl -s http://127.0.0.1:8000/health
curl -s -X POST http://127.0.0.1:8000/api/v1/candidates -H 'Content-Type: application/json' \
  -d '{"name":"王小明","phone":"13812345678"}'
open http://127.0.0.1:8000/workbench          # masked table + watermark overlay
# deliver pending webhook events once (needs a receiver)
CLAW_WEBHOOK_URL=https://example.test/hook CLAW_WEBHOOK_SECRET=secret .venv/bin/python -m app.events
```

DB path: `CLAW_DB_PATH` (default `data/rider.db`, SQLite WAL).

## Test

```bash
.venv/bin/python -m pytest -q
```

## Load test (AC3)

```bash
.venv/bin/python scripts/load_test_booking.py
```

## 已在本机实跑 (actually executed on the authoring machine)

Machine: macOS, Python **3.9.6**, venv `/Users/liujinjing/rider-recruit-demo/.venv/bin/python` (fastapi 0.128.8, pydantic 2.13.5, httpx 0.28.1, uvicorn 0.39.0, pytest 8.4.2). **No docker, no node, no browser.** No network/remote used.

1. Unit + contract tests — `.venv/bin/python -m pytest -q`:

```text
......................                                                   [100%]
22 passed in 1.00s
```

(8 original contract + 3 outbox + 11 new workbench/AC tests. Re-runs: `22 passed in 0.95s`, `22 passed in 0.98s`.)

2. AC3 load test — `.venv/bin/python scripts/load_test_booking.py` (real uvicorn on 127.0.0.1, 50 threads behind a Barrier, temp SQLite DB):

```text
server=http://127.0.0.1:55733 db=/var/folders/_3/w4gv2zyx7bn5hy2j_hxlzsgm0000gn/T/claw_load_a1ivzf1p/load.db
station=st_load capacity=5 threads=50 elapsed=0.19s
successes=5 failures=45 quota_exhausted=45 other_errors=0
slot.taken=5/5 station.open_quota=0 booked_rows=5 booking.created_events=5
RESULT: PASS
exit=0
```

3. Live smoke with real uvicorn (`CLAW_DB_PATH=/tmp/claw_smoke.db uvicorn app.main:app --port 8019`, temp DB, deleted afterwards):

```text
GET  /health                              -> {"status":"ok"}
POST /api/v1/candidates                   -> {"id":"cand_7e5607c177ab","name_masked":"王**","phone_masked":"138****5678","status":"new",...}
GET  /api/v1/workbench/candidates         -> {"items":[{... "name_masked":"王**","phone_masked":"138****5678" ...}],"masked":true}
POST /api/v1/workbench/candidates/x/reject {} -> HTTP 400 {"code":"REASON_REQUIRED","message":"reason is required to mark 不合适"}
GET  /workbench?operator=zhou&operator_id=op-42 -> HTML contains data-testid='watermark' ... <span>zhou · 2026-12-21 07:07:53 UTC · op-42
GET  /openapi.json                        -> 19 paths
```

4. Event delivery tests ran two ways without external network: `httpx.MockTransport` receiver (signature verify, 500×2 then 200 retried with the same `X-Idempotency-Key`, duplicate delivery deduped by key, wrong secret → 401 non-retryable failed, always-500 → 3 attempts failed) and a real local uvicorn receiver on 127.0.0.1 (first call 500, retry 200, all 10 events accepted, all signatures valid).

## 未验证 / 不夸大 (NOT verified on this machine)

- **No screenshot of the watermarked page was produced** — there is no browser on this machine. AC6's "附截图" is therefore NOT satisfied by this repo; only the server-rendered HTML + a pytest assertion that the watermark element (operator, timestamp, operator id) is present exist. Take the screenshot on a machine with a browser via `GET /workbench`.
- **`Dockerfile` / `docker-compose.yml` were never built or run** (no docker). The compose file still describes app + postgres:16; the app now persists to **SQLite** via `CLAW_DB_PATH` and does **not** read `DATABASE_URL` or talk to Postgres. Do not cite compose as working.
- **Vault is in-process memory**: candidate rows store only tokens; after a process restart `contact` returns 404 `TOKEN_NOT_FOUND` because mappings are gone. The workbench calls the vault mock in-process (`vault.detokenize`), not over HTTP to `/api/v1/vault/detokenize`.
- **Webhook dispatch is not a background worker**: events sit in `outbox_events` as `pending` until `EventDispatcher.deliver_pending()` or `python -m app.events` is run. No automatic retry loop, no dead-letter UI; failed rows stay `failed` and must be reset manually. No real external webhook endpoint was contacted.
- **Concurrency verified at thread level on one process** (SQLite WAL + `BEGIN IMMEDIATE` + busy_timeout 15s). Multi-process/multi-host sharing of the same SQLite file was not tested; no Postgres implementation.
- **No authentication/authorization**: operator identity for watermark/audit comes from `X-Operator` / `X-Operator-Id` headers or query params, defaulting to `demo-operator` / `op-0001`; any caller can view contact with any non-empty reason. Rate limiting and multi-tenant isolation are not implemented.
- **OpenAPI is FastAPI's auto-generated `/openapi.json`** with pydantic models; no hand-written spec, no response-schema declarations for error bodies (the `{code,message}` shape is enforced by tests, not by the spec).
- The optional LLM adapter (`app/llm.py`) live HTTP path was not called; only the mock path is exercised.

## Design notes

- **PII**: phone numbers (`1[3-9]\d{9}`) and 18-digit IDs are replaced with vault tokens before text enters `model_context` or session state; candidate records store only tokens + precomputed masks. The demo never asks for an ID card or bank card number.
- **Under 18**: parsed `birth_ym` < 18 → polite refusal, `actions: ["end_minor"]`.
- **Policy Q&A**: keyword hits in `docs/policy_faq.md` only, each answer carries `source: "policy_faq.md v1"`; unknown → `handoff`.
- **Guardrails**: prompt-injection patterns ignored; no concrete income promises.
- **Quota**: slot claim and station `open_quota` decrement happen in one transaction; either failing rolls back both, so `sum(booked) + open_quota` stays consistent (cancel restores both).
