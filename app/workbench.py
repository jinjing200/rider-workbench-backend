"""Workbench + business endpoints (ClawHunt #1806 demo).

Candidates are stored as vault tokens only; lists are masked by default.
Full contact requires a non-empty reason, goes through the vault mock
detokenize and is written to the audit table. GET /workbench renders a
server-side HTML page with a per-operator CSS watermark overlay.
"""
import html
import json
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from . import vault
from .store import Conflict, NotFound, QuotaExhausted, default_store

router = APIRouter()


class ApiError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _store():
    return default_store()


def _operator(request):
    return (
        request.headers.get("X-Operator", "demo-operator"),
        request.headers.get("X-Operator-Id", "op-0001"),
    )


def mask_phone(phone):
    return phone[:3] + "****" + phone[-4:] if len(phone) >= 7 else "****"


def mask_name(name):
    return name[:1] + "*" * max(2, len(name) - 1) if name else ""


class VaultMock:
    """In-process mock of POST /api/v1/vault/detokenize (same vault module)."""

    def detokenize(self, token, reason):
        return vault.detokenize(token, reason)


VAULT = VaultMock()


def _candidate_view(row):
    return {
        "id": row["id"],
        "name_masked": row["name_masked"],
        "phone_masked": row["phone_masked"],
        "status": row["status"],
        "reject_reason": row["reject_reason"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _booking_view(row):
    return {k: row[k] for k in ("id", "candidate_id", "station_id", "slot_start", "status", "created_at", "updated_at")}


# ---- request models ------------------------------------------------------
class CandidateIn(BaseModel):
    name: str
    phone: str


class StatusIn(BaseModel):
    to: str
    reason: Optional[str] = None


class StationIn(BaseModel):
    id: Optional[str] = None
    name: str
    lat: float
    lng: float
    open_quota: int


class SlotIn(BaseModel):
    slot_start: str
    capacity: int


class BookingIn(BaseModel):
    candidate_id: str
    station_id: str
    slot_start: str


class ContactIn(BaseModel):
    reason: Optional[str] = ""


class RejectIn(BaseModel):
    reason: Optional[str] = ""


# ---- candidates ----------------------------------------------------------
@router.post("/api/v1/candidates", status_code=201)
def create_candidate(body: CandidateIn):
    name, phone = body.name.strip(), body.phone.strip()
    if not name or not phone:
        raise ApiError(400, "INVALID_INPUT", "name and phone are required")
    name_token = vault.tokenize("name", name)
    phone_token = vault.tokenize("phone", phone)
    row = _store().create_candidate(name_token, phone_token, mask_name(name), mask_phone(phone))
    return _candidate_view(row)


@router.get("/api/v1/candidates")
def list_candidates(status: Optional[str] = None):
    return {"items": [_candidate_view(r) for r in _store().list_candidates(status)]}


@router.get("/api/v1/candidates/{cid}")
def get_candidate(cid: str):
    try:
        return _candidate_view(_store().get_candidate(cid))
    except NotFound as exc:
        raise ApiError(404, "CANDIDATE_NOT_FOUND", str(exc))


@router.post("/api/v1/candidates/{cid}/status")
def transition_status(cid: str, body: StatusIn):
    try:
        row = _store().transition_candidate(cid, body.to, body.reason)
    except NotFound as exc:
        raise ApiError(404, "CANDIDATE_NOT_FOUND", str(exc))
    except Conflict as exc:
        raise ApiError(409, exc.code, exc.message)
    return _candidate_view(row)


# ---- stations / slots / bookings -----------------------------------------
@router.post("/api/v1/stations", status_code=201)
def create_station(body: StationIn):
    if body.open_quota < 0:
        raise ApiError(400, "INVALID_INPUT", "open_quota must be >= 0")
    sid = body.id or ("st_" + datetime.now(timezone.utc).strftime("%H%M%S%f"))
    row = _store().create_station(sid, body.name, body.lat, body.lng, body.open_quota)
    return row


@router.get("/api/v1/stations")
def list_stations():
    return {"items": _store().list_stations()}


@router.post("/api/v1/stations/{sid}/slots", status_code=201)
def create_slot(sid: str, body: SlotIn):
    try:
        return _store().create_slot(sid, body.slot_start, body.capacity)
    except NotFound as exc:
        raise ApiError(404, "STATION_NOT_FOUND", str(exc))
    except Conflict as exc:
        raise ApiError(400, exc.code, exc.message)


@router.get("/api/v1/stations/{sid}/slots")
def list_slots(sid: str):
    return {"items": _store().list_slots(sid)}


@router.post("/api/v1/bookings", status_code=201)
def create_booking(body: BookingIn):
    try:
        return _booking_view(_store().create_booking(body.candidate_id, body.station_id, body.slot_start))
    except NotFound as exc:
        raise ApiError(404, "NOT_FOUND", str(exc))
    except Conflict as exc:
        raise ApiError(409, exc.code, exc.message)
    except QuotaExhausted as exc:
        raise ApiError(409, "quota_exhausted", str(exc))


@router.post("/api/v1/bookings/{bid}/cancel")
def cancel_booking(bid: str):
    try:
        return _booking_view(_store().cancel_booking(bid))
    except NotFound as exc:
        raise ApiError(404, "BOOKING_NOT_FOUND", str(exc))
    except Conflict as exc:
        raise ApiError(409, exc.code, exc.message)


# ---- workbench -----------------------------------------------------------
@router.get("/api/v1/workbench/candidates")
def workbench_candidates(status: Optional[str] = None):
    rows = _store().list_candidates(status)
    return {"items": [_candidate_view(r) for r in rows], "masked": True}


def _view_contact(cid, reason, request):
    reason = (reason or "").strip()
    if not reason:
        raise ApiError(400, "REASON_REQUIRED", "reason is required to view full contact")
    store = _store()
    try:
        row = store.get_candidate(cid)
    except NotFound as exc:
        raise ApiError(404, "CANDIDATE_NOT_FOUND", str(exc))
    try:
        name = VAULT.detokenize(row["name_token"], reason)
        phone = VAULT.detokenize(row["phone_token"], reason)
    except KeyError:
        raise ApiError(404, "TOKEN_NOT_FOUND", "vault token missing (process restarted?)")
    actor, _ = _operator(request)
    audit_id = store.add_audit(
        actor, "view_contact", candidate_id=cid, token=row["phone_token"],
        reason=reason, detail=json.dumps({"name_token": row["name_token"]}, ensure_ascii=False),
    )
    return {"candidate_id": cid, "name": name, "phone": phone, "reason": reason, "audit_id": audit_id}


@router.get("/api/v1/workbench/candidates/{cid}/contact")
async def view_contact_get(cid: str, request: Request):
    reason = None
    raw = await request.body()
    if raw:
        try:
            reason = json.loads(raw).get("reason")
        except Exception:
            reason = None
    if reason is None:
        reason = request.query_params.get("reason")
    return _view_contact(cid, reason, request)


@router.post("/api/v1/workbench/candidates/{cid}/contact")
def view_contact_post(cid: str, body: ContactIn, request: Request):
    return _view_contact(cid, body.reason, request)


@router.post("/api/v1/workbench/candidates/{cid}/reject")
def reject_candidate(cid: str, body: RejectIn, request: Request):
    reason = (body.reason or "").strip()
    if not reason:
        raise ApiError(400, "REASON_REQUIRED", "reason is required to mark 不合适")
    store = _store()
    try:
        row = store.transition_candidate(cid, "rejected", reason=reason)
    except NotFound as exc:
        raise ApiError(404, "CANDIDATE_NOT_FOUND", str(exc))
    except Conflict as exc:
        raise ApiError(409, exc.code, exc.message)
    actor, _ = _operator(request)
    store.add_audit(actor, "reject", candidate_id=cid, reason=reason)
    return _candidate_view(row)


@router.get("/api/v1/workbench/audit")
def workbench_audit():
    return {"items": _store().list_audit()}


@router.get("/api/v1/events")
def list_events():
    return {"items": _store().list_events()}


# ---- server-rendered workbench page with watermark -----------------------
PAGE_CSS = """
body{font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;margin:24px;color:#1b1f24}
h1{font-size:20px} table{border-collapse:collapse;width:100%;max-width:900px}
th,td{border:1px solid #d0d7de;padding:6px 10px;font-size:13px;text-align:left}
.watermark{position:fixed;inset:-40%;display:flex;flex-direction:column;justify-content:space-around;
 align-items:center;transform:rotate(-28deg);pointer-events:none;z-index:9999;
 color:rgba(20,40,80,.10);font-size:26px;font-weight:700;white-space:nowrap;user-select:none}
.watermark span{display:block}
"""


@router.get("/workbench", response_class=HTMLResponse)
def workbench_page(request: Request, operator: Optional[str] = None, operator_id: Optional[str] = None):
    hdr_op, hdr_id = _operator(request)
    op = operator or hdr_op
    op_id = operator_id or hdr_id
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    wm = f"{op} · {ts} · {op_id}"
    rows = _store().list_candidates()
    trs = "".join(
        "<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>".format(
            html.escape(r["id"]), html.escape(r["name_masked"]),
            html.escape(r["phone_masked"]), html.escape(r["status"]),
        )
        for r in rows
    ) or '<tr><td colspan="4">暂无候选人</td></tr>'
    marks = "".join(f"<span>{html.escape(wm)}</span>" for _ in range(7))
    page = (
        "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
        "<title>骑手招聘工作台</title><style>" + PAGE_CSS + "</style></head><body>"
        f"<div class='watermark' data-testid='watermark' aria-hidden='true'>{marks}</div>"
        "<h1>骑手招聘工作台（掩码视图）</h1>"
        "<table><thead><tr><th>ID</th><th>姓名</th><th>手机号</th><th>状态</th></tr></thead>"
        f"<tbody>{trs}</tbody></table></body></html>"
    )
    return HTMLResponse(page)
