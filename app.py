import logging
import os
import threading
import time
import json
import hashlib
import ipaddress
import re
from contextlib import asynccontextmanager
from collections import defaultdict, deque
from datetime import timedelta

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response, JSONResponse
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from openai import AuthenticationError, RateLimitError
from sqlalchemy import func, text
from sqlalchemy.orm import Session
from langchain_core.messages import AIMessage, HumanMessage

from auth_verifier import verify_id_token
from persistence import (
    ChatEvent,
    ChatMessage,
    ChatSession,
    complete_question_submission,
    create_question_submission,
    get_db_session,
    Visitor,
    get_recent_messages,
    init_db,
    log_chat_event,
    utcnow,
    normalize_identifier,
    save_turn_pair,
    create_pending_admin_action,
    claim_pending_admin_action,
    complete_pending_admin_action,
    SessionOwnershipError,
    upsert_visitor_and_session,
)
from services.decision_guard import DecisionUnavailable, is_allowed
from runner import run
from schemas import PendingActionResponse, QueryResponse, QueryRequest
from cd_routes import router as cd_router
from graphs.checkpointing import close_checkpointer, get_checkpointer
from tools.master_tools import execute_admin_action
from utils.constants import MASTER_EMAIL

# -----------------------------
# Logging
# -----------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)

# -----------------------------
# FastAPI app
# -----------------------------
@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    get_checkpointer()
    yield
    close_checkpointer()


app = FastAPI(title="Nenad Kajgana AI Assistant", lifespan=lifespan)
app.include_router(cd_router)
trusted_hosts = [host.strip() for host in os.getenv("TRUSTED_HOSTS", "").split(",") if host.strip()]
if trusted_hosts:
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=trusted_hosts)

def _env_int(name: str, default: int, minimum: int) -> int:
    raw_value = os.getenv(name)
    if raw_value is None:
        return default
    try:
        parsed = int(raw_value)
    except ValueError:
        logger.warning("Invalid %s=%r. Using default %s.", name, raw_value, default)
        return default
    if parsed < minimum:
        logger.warning("%s must be >= %s. Using default %s.", name, minimum, default)
        return default
    return parsed


RATE_LIMIT_WINDOW_SECONDS = _env_int("RATE_LIMIT_WINDOW_SECONDS", 60, minimum=1)
RATE_LIMIT_REQUESTS = _env_int("RATE_LIMIT_REQUESTS", 6, minimum=1)
TRUST_X_FORWARDED_FOR = os.getenv("TRUST_X_FORWARDED_FOR", "false").strip().lower() in {
    "1",
    "true",
    "yes",
}
_request_windows: dict[str, deque[float]] = defaultdict(deque)
_rate_limit_lock = threading.Lock()
_last_rate_cleanup = 0.0
_repeat_windows: dict[tuple[str, str], deque[float]] = defaultdict(deque)
TRUSTED_CHAT_PROXY = os.getenv("TRUSTED_CHAT_PROXY", "").strip()

# -----------------------------
# CORS Middleware
# -----------------------------
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",      # dev frontend
        "http://nenadkajgana.com",    # production HTTP (rare)
        "https://nenadkajgana.com",   # production HTTPS
    ],
    allow_methods=["*"],              # allow POST, GET, OPTIONS...
    allow_headers=["*"],              # allow Content-Type, Authorization...
    allow_credentials=True
)

@app.get("/health/live")
async def health_live():
    return {"status": "ok"}


@app.get("/health/ready")
async def health_ready():
    db = _open_db_session()
    try:
        db.execute(text("SELECT 1"))
    except Exception as exc:
        logger.exception("Database readiness check failed: %s", exc)
        raise HTTPException(status_code=503, detail="Persistence service is temporarily unavailable.") from exc
    finally:
        db.close()
    return {"status": "ready"}


def _get_client_ip(request: Request) -> str:
    if request.client and request.client.host == TRUSTED_CHAT_PROXY:
        try:
            return str(ipaddress.ip_address(request.headers.get("x-real-ip", "")))
        except ValueError:
            pass
    if TRUST_X_FORWARDED_FOR:
        forwarded_for = request.headers.get("x-forwarded-for")
        if forwarded_for:
            return forwarded_for.split(",")[0].strip()
    if request.client:
        return request.client.host
    return "unknown"


def _extract_bearer_token(request: Request) -> str | None:
    auth_header = request.headers.get("authorization", "").strip()
    if not auth_header.lower().startswith("bearer "):
        return None
    token = auth_header[7:].strip()
    return token or None


def _allow_request(rate_limit_key: str) -> bool:
    global _last_rate_cleanup
    now = time.monotonic()
    with _rate_limit_lock:
        if now - _last_rate_cleanup >= RATE_LIMIT_WINDOW_SECONDS:
            for key, bucket in list(_request_windows.items()):
                while bucket and now - bucket[0] > RATE_LIMIT_WINDOW_SECONDS:
                    bucket.popleft()
                if not bucket:
                    del _request_windows[key]
            _last_rate_cleanup = now

        bucket = _request_windows[rate_limit_key]
        while bucket and now - bucket[0] > RATE_LIMIT_WINDOW_SECONDS:
            bucket.popleft()
        if len(bucket) >= RATE_LIMIT_REQUESTS:
            return False
        bucket.append(now)
        return True


def _is_repeated_query(ip_address: str, query: str) -> bool:
    normalized = re.sub(r"\s+", " ", query.casefold()).strip()
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    now = time.monotonic()
    with _rate_limit_lock:
        for key, bucket in list(_repeat_windows.items()):
            while bucket and now - bucket[0] > 300:
                bucket.popleft()
            if not bucket:
                del _repeat_windows[key]
        bucket = _repeat_windows[(ip_address, digest)]
        bucket.append(now)
        return len(bucket) >= 3


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    if request.url.path == "/ask" and any(
        error.get("loc") == ("body", "query") and error.get("type") == "string_too_long"
        for error in exc.errors()
    ):
        return JSONResponse(status_code=400, content={"rejected": True})
    return await request_validation_exception_handler(request, exc)


def _safe_log_chat_event(db: Session, **kwargs) -> None:
    try:
        log_chat_event(db, **kwargs)
    except Exception:
        db.rollback()
        logger.exception("Failed to log chat event.")


def _safe_complete_question_submission(
    db: Session,
    *,
    request_id: str | None,
    outcome: str,
    status_code: int,
) -> None:
    if not request_id:
        return
    try:
        complete_question_submission(
            db,
            request_id=request_id,
            outcome=outcome,
            status_code=status_code,
        )
    except Exception:
        db.rollback()
        logger.exception("Failed to update question submission %s.", request_id)


def _history_messages(rows: list[dict[str, str]]) -> list[HumanMessage | AIMessage]:
    """Rehydrate prior turns as role-preserving LangChain messages."""
    messages: list[HumanMessage | AIMessage] = []
    for row in rows:
        if row["role"] == "user":
            messages.append(HumanMessage(id=row["id"], content=row["content"]))
        elif row["role"] == "ai":
            messages.append(AIMessage(id=row["id"], content=row["content"]))
    return messages


def _open_db_session() -> Session:
    try:
        return get_db_session()
    except Exception as exc:
        logger.exception("Failed to open database session: %s", exc)
        raise HTTPException(
            status_code=503,
            detail="Persistence service is temporarily unavailable.",
        ) from exc


def _provider_error_detail(exc: Exception) -> str | None:
    """Return a safe client-facing message for OpenAI auth/quota failures."""
    if isinstance(exc, AuthenticationError):
        return "The AI service is temporarily unavailable because its credentials are invalid."
    if isinstance(exc, RateLimitError):
        error_code = getattr(exc, "code", None)
        if error_code == "insufficient_quota" or "insufficient_quota" in str(exc):
            return "The AI service is temporarily unavailable because its usage quota is exhausted."
        return "The AI service is temporarily busy. Please try again shortly."
    return None


def _verify_admin_request(request: Request) -> str:
    master_email = (MASTER_EMAIL or "").strip().lower()
    if not master_email:
        raise HTTPException(status_code=503, detail="Analytics endpoint is not configured.")

    token = _extract_bearer_token(request)
    if not token:
        raise HTTPException(status_code=401, detail="Authentication required.")

    try:
        claims = verify_id_token(token)
    except ValueError as exc:
        raise HTTPException(status_code=401, detail="Invalid authentication token.") from exc

    email = (claims.get("email") or "").strip().lower()
    email_verified = bool(claims.get("email_verified"))
    if not email or not email_verified or email != master_email:
        raise HTTPException(status_code=403, detail="Not authorized.")
    return email


def _is_admin_claims(claims: dict) -> bool:
    """Authorize chat mutations from verified identity claims only."""
    master_email = (MASTER_EMAIL or "").strip().lower()
    email = (claims.get("email") or "").strip().lower()
    return bool(
        master_email
        and claims.get("email_verified") is True
        and email == master_email
    )


# -----------------------------
# Explicit OPTIONS handler for /ask (preflight)
# -----------------------------
@app.options("/ask")
async def preflight(request: Request):
    """
    Handle CORS preflight requests explicitly.
    Required because Tailscale Funnel sometimes breaks automatic OPTIONS handling.
    """
    return Response(
        headers={
            "Access-Control-Allow-Origin": "https://nenadkajgana.com",
            "Access-Control-Allow-Methods": "POST, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type, Authorization, X-Visitor-Id, X-Chat-Session-Id",
        }
    )

# -----------------------------
# POST /ask endpoint
# -----------------------------
@app.post("/ask", response_model=QueryResponse)
def ask(query_request: QueryRequest, request: Request):
    """
    Endpoint to send a user query to the agent.
    """
    started_at = time.monotonic()
    db = _open_db_session()
    ip_address = _get_client_ip(request)
    user_agent = request.headers.get("user-agent")
    origin = request.headers.get("origin")
    requested_visitor_id = query_request.visitor_id or request.headers.get("x-visitor-id")
    requested_chat_session_id = query_request.chat_session_id or request.headers.get("x-chat-session-id")
    chat_session_id = normalize_identifier(requested_chat_session_id, prefix="session")
    visitor_id = (
        normalize_identifier(requested_visitor_id, prefix="visitor")
        if requested_visitor_id
        else None
    )
    if requested_chat_session_id and not visitor_id:
        existing_session = (
            db.query(ChatSession)
            .filter(ChatSession.chat_session_id == chat_session_id)
            .first()
        )
        if existing_session:
            visitor_id = existing_session.visitor_id
    if not visitor_id:
        visitor_id = normalize_identifier(None, prefix="visitor")
    user_email = "guest"
    firebase_uid = None
    is_admin = False
    request_id = None

    try:
        request_id = create_question_submission(
            db,
            visitor_id=visitor_id,
            chat_session_id=chat_session_id,
            question=query_request.query,
        )
        token = _extract_bearer_token(request)
        if token:
            try:
                claims = verify_id_token(token)
            except ValueError as exc:
                latency_ms = int((time.monotonic() - started_at) * 1000)
                _safe_log_chat_event(
                    db,
                    visitor_id=visitor_id,
                    chat_session_id=chat_session_id,
                    event_type="auth_failed",
                    status_code=401,
                    query=query_request.query,
                    latency_ms=latency_ms,
                    ip_address=ip_address,
                    user_agent=user_agent,
                    origin=origin,
                    user_email=user_email,
                    error_detail=str(exc),
                )
                _safe_complete_question_submission(
                    db,
                    request_id=request_id,
                    outcome="auth_failed",
                    status_code=401,
                )
                raise HTTPException(status_code=401, detail="Invalid authentication token.") from exc

            firebase_uid = claims.get("uid")
            token_email = (claims.get("email") or "").strip().lower()
            if token_email and claims.get("email_verified"):
                user_email = token_email
            is_admin = _is_admin_claims(claims)

        rate_limit_key = ip_address
        if not _allow_request(rate_limit_key):
            latency_ms = int((time.monotonic() - started_at) * 1000)
            _safe_log_chat_event(
                db,
                visitor_id=visitor_id,
                chat_session_id=chat_session_id,
                event_type="rate_limited",
                status_code=429,
                query=query_request.query,
                latency_ms=latency_ms,
                ip_address=ip_address,
                user_agent=user_agent,
                origin=origin,
                user_email=user_email,
                error_detail="Too many requests.",
            )
            _safe_complete_question_submission(
                db,
                request_id=request_id,
                outcome="rate_limited",
                status_code=429,
            )
            return JSONResponse(status_code=429, content={"rejected": True})

        if _is_repeated_query(ip_address, query_request.query):
            _safe_log_chat_event(
                db, visitor_id=visitor_id, chat_session_id=chat_session_id,
                event_type="rejected_repeat", status_code=403, query=query_request.query,
                latency_ms=int((time.monotonic() - started_at) * 1000),
                ip_address=ip_address, user_agent=user_agent, origin=origin, user_email=user_email,
            )
            _safe_complete_question_submission(db, request_id=request_id, outcome="rejected_repeat", status_code=403)
            return JSONResponse(status_code=403, content={"rejected": True})

        try:
            upsert_visitor_and_session(
                db,
                visitor_id=visitor_id,
                chat_session_id=chat_session_id,
                user_email=user_email,
                firebase_uid=firebase_uid,
                ip_address=ip_address,
                user_agent=user_agent,
            )
        except SessionOwnershipError as exc:
            db.rollback()
            latency_ms = int((time.monotonic() - started_at) * 1000)
            _safe_log_chat_event(
                db,
                visitor_id=visitor_id,
                chat_session_id=chat_session_id,
                event_type="session_mismatch",
                status_code=409,
                query=query_request.query,
                latency_ms=latency_ms,
                ip_address=ip_address,
                user_agent=user_agent,
                origin=origin,
                user_email=user_email,
                error_detail=str(exc),
            )
            _safe_complete_question_submission(
                db,
                request_id=request_id,
                outcome="session_mismatch",
                status_code=409,
            )
            raise HTTPException(
                status_code=409,
                detail="Session identifier does not match this visitor.",
            ) from exc

        history_messages = _history_messages(
            get_recent_messages(db, chat_session_id=chat_session_id, max_messages=12)
        )
        try:
            allowed = is_allowed(query_request.query, history_messages, is_admin)
        except DecisionUnavailable:
            _safe_complete_question_submission(db, request_id=request_id, outcome="decision_unavailable", status_code=503)
            raise HTTPException(status_code=503, detail="The assistant is temporarily unavailable.")
        if not allowed:
            _safe_log_chat_event(
                db, visitor_id=visitor_id, chat_session_id=chat_session_id,
                event_type="rejected_decision", status_code=403, query=query_request.query,
                latency_ms=int((time.monotonic() - started_at) * 1000),
                ip_address=ip_address, user_agent=user_agent, origin=origin, user_email=user_email,
            )
            _safe_complete_question_submission(db, request_id=request_id, outcome="rejected_decision", status_code=403)
            return JSONResponse(status_code=403, content={"rejected": True})

        run_result = run(
            query_request.query,
            chat_session_id=chat_session_id,
            history_messages=history_messages,
            is_admin=is_admin,
        )
        answer = run_result.message.content
        if not isinstance(answer, str):
            raise RuntimeError("The assistant returned an unsupported response format.")
        save_turn_pair(db, chat_session_id=chat_session_id, user_query=query_request.query, answer=answer)

        pending_action = None
        if run_result.pending_proposal:
            pending = create_pending_admin_action(
                db,
                chat_session_id=chat_session_id,
                requested_by=user_email,
                action=run_result.pending_proposal.action,
                payload=run_result.pending_proposal.model_dump(exclude={"action"}),
            )
            pending_action = PendingActionResponse(
                action_id=pending.action_id,
                action=run_result.pending_proposal.action,
                summary=run_result.proposal_summary or "Change awaiting confirmation.",
            )

        latency_ms = int((time.monotonic() - started_at) * 1000)
        _safe_log_chat_event(
            db,
            visitor_id=visitor_id,
            chat_session_id=chat_session_id,
            event_type="chat_success",
            status_code=200,
            query=query_request.query,
            response_chars=len(answer),
            latency_ms=latency_ms,
            ip_address=ip_address,
            user_agent=user_agent,
            origin=origin,
            user_email=user_email,
        )
        _safe_complete_question_submission(
            db,
            request_id=request_id,
            outcome="success",
            status_code=200,
        )
        return QueryResponse(
            answer=answer,
            visitor_id=visitor_id,
            chat_session_id=chat_session_id,
            pending_action=pending_action,
        )

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        provider_detail = _provider_error_detail(e)
        status_code = 503 if provider_detail else 500
        latency_ms = int((time.monotonic() - started_at) * 1000)
        _safe_log_chat_event(
            db,
            visitor_id=visitor_id,
            chat_session_id=chat_session_id,
            event_type="chat_error",
            status_code=status_code,
            query=query_request.query,
            latency_ms=latency_ms,
            ip_address=ip_address,
            user_agent=user_agent,
            origin=origin,
            user_email=user_email,
            error_detail=str(e),
        )
        _safe_complete_question_submission(
            db,
            request_id=request_id,
            outcome="error",
            status_code=status_code,
        )
        logger.exception("Error processing query: %s", e)
        if provider_detail:
            raise HTTPException(status_code=503, detail=provider_detail) from e
        raise HTTPException(status_code=500, detail="Internal server error.")
    finally:
        db.close()


@app.post("/admin/actions/{action_id}/confirm")
def confirm_admin_action(action_id: str, request: Request):
    """Execute one previously proposed action after explicit admin confirmation."""
    admin_email = _verify_admin_request(request)
    db = _open_db_session()
    try:
        pending, claimed = claim_pending_admin_action(
            db,
            action_id=action_id,
            requested_by=admin_email,
        )
        if pending is None:
            raise HTTPException(status_code=404, detail="Pending action not found.")
        if pending.status == "executing" and not claimed:
            raise HTTPException(status_code=409, detail="This action is already being executed.")
        if not claimed:
            return {
                "action_id": pending.action_id,
                "status": pending.status,
                "result": pending.result,
            }

        try:
            payload = json.loads(pending.payload)
        except json.JSONDecodeError as exc:
            completed = complete_pending_admin_action(
                db,
                action_id=action_id,
                status="error",
                result="The stored action was invalid and was not executed.",
            )
            raise HTTPException(status_code=500, detail=completed.result) from exc

        outcome = execute_admin_action(pending.action, payload)
        completed = complete_pending_admin_action(
            db,
            action_id=action_id,
            status=outcome["status"],
            result=outcome["message"],
        )
        return {
            "action_id": completed.action_id,
            "status": completed.status,
            "result": completed.result,
        }
    finally:
        db.close()


@app.get("/analytics/summary")
async def analytics_summary(request: Request):
    admin_email = _verify_admin_request(request)
    db = _open_db_session()
    try:
        now = utcnow()
        from_24h = now - timedelta(hours=24)
        total_visitors = db.query(func.count(Visitor.visitor_id)).scalar() or 0
        total_sessions = db.query(func.count(ChatSession.chat_session_id)).scalar() or 0
        total_messages = db.query(func.count(ChatMessage.id)).scalar() or 0
        total_events = db.query(func.count(ChatEvent.id)).scalar() or 0
        events_24h = (
            db.query(func.count(ChatEvent.id))
            .filter(ChatEvent.created_at >= from_24h)
            .scalar()
            or 0
        )
        anonymous_visitors = (
            db.query(func.count(Visitor.visitor_id))
            .filter((Visitor.user_email == "guest") | (Visitor.user_email.is_(None)))
            .scalar()
            or 0
        )
        authenticated_visitors = total_visitors - anonymous_visitors

        return {
            "admin": admin_email,
            "totals": {
                "visitors": total_visitors,
                "sessions": total_sessions,
                "messages": total_messages,
                "events": total_events,
            },
            "window_24h": {
                "events": events_24h,
            },
            "segments": {
                "anonymous_visitors": anonymous_visitors,
                "authenticated_visitors": authenticated_visitors,
            },
        }
    finally:
        db.close()
