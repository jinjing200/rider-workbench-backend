"""FastAPI entrypoint: 共用接口契约 v1 subset + workbench (demo, synthetic data only)."""
import uuid

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.exceptions import HTTPException as StarletteHTTPException
from typing import Optional

from . import agent, vault, workbench

app = FastAPI(title="Rider Recruit Agent Demo", version="1.0.0")
SESSIONS = {}


class MessageIn(BaseModel):
    text: str


class TokenizeIn(BaseModel):
    type: str
    value: str


class DetokenizeIn(BaseModel):
    token: str
    reason: Optional[str] = ""


def _err(status: int, code: str, message: str):
    return JSONResponse(status_code=status, content={"code": code, "message": message})


@app.exception_handler(workbench.ApiError)
async def _api_error(_request: Request, exc: workbench.ApiError):
    return _err(exc.status, exc.code, exc.message)


@app.exception_handler(StarletteHTTPException)
async def _http_error(_request: Request, exc: StarletteHTTPException):
    code = "NOT_FOUND" if exc.status_code == 404 else "HTTP_ERROR"
    return _err(exc.status_code, code, str(exc.detail))


@app.exception_handler(RequestValidationError)
async def _validation_error(_request: Request, exc: RequestValidationError):
    return _err(422, "VALIDATION_ERROR", "; ".join(str(e.get("msg")) for e in exc.errors()))


app.include_router(workbench.router)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/api/v1/agent/sessions")
def create_session():
    sid = uuid.uuid4().hex[:12]
    SESSIONS[sid] = agent.new_state()
    return {"session_id": sid}


@app.post("/api/v1/agent/sessions/{session_id}/messages")
def post_message(session_id: str, body: MessageIn):
    state = SESSIONS.get(session_id)
    if state is None:
        return _err(404, "SESSION_NOT_FOUND", "unknown session_id")
    return agent.handle_message(state, body.text)


@app.post("/api/v1/vault/tokenize")
def vault_tokenize(body: TokenizeIn):
    return {"token": vault.tokenize(body.type, body.value)}


@app.get("/api/v1/vault/tokens")
def vault_tokens():
    """List placeholders only; never returns plaintext."""
    return {"tokens": vault.tokens()}


@app.post("/api/v1/vault/detokenize")
def vault_detokenize(body: DetokenizeIn):
    if not (body.reason or "").strip():
        return _err(400, "REASON_REQUIRED", "reason is required for detokenization")
    try:
        value = vault.detokenize(body.token, body.reason)
    except KeyError:
        return _err(404, "TOKEN_NOT_FOUND", "unknown token")
    return {"token": body.token, "value": value}
