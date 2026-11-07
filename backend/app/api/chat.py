"""
Chat API — POST /api/chat and GET /api/chat/stream (SSE).
"""
from __future__ import annotations
import asyncio
import json
import logging
import threading
from datetime import datetime, timezone
from typing import AsyncGenerator
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from app.auth.dependencies import get_current_user
from app.auth.models import UserInDB
from app.auth.rbac import PolicyEngine
from app.config import get_settings
from app.ratelimit import RateLimiter
from pipeline.core.access import set_allowed_departments, reset_allowed_departments
from app.database import chat_sessions_collection, messages_collection, analytics_collection
from app.pipeline_bridge import get_pipeline_bridge
from bson import ObjectId
from bson.errors import InvalidId

logger = logging.getLogger("askrab")

router = APIRouter(prefix="/api/chat", tags=["chat"])

_MAX_QUERY = get_settings().max_query_chars
# Each chat turn costs several LLM calls; cap per-user throughput.
_chat_limiter = RateLimiter(max_calls=30, per_seconds=60)


def _oid(value: str) -> ObjectId:
    try:
        return ObjectId(value)
    except (InvalidId, TypeError):
        raise HTTPException(status_code=400, detail="Invalid session ID format")


async def _resolve_session(session_id: str | None, user: UserInDB, query: str) -> str:
    """Return a session id owned by ``user``; create one if none was given.

    Without the ownership check, a caller could pass someone else's session_id
    to read that conversation's history (it is fed to the LLM) or write into it.
    """
    now = datetime.now(timezone.utc)
    if session_id:
        owned = await chat_sessions_collection().find_one(
            {"_id": _oid(session_id), "user_id": str(user.id)}, {"_id": 1}
        )
        if not owned:
            raise HTTPException(status_code=404, detail="Session not found")
        return session_id
    sess = await chat_sessions_collection().insert_one({
        "user_id": str(user.id),
        "name": _make_session_name(query),
        "created_at": now,
        "updated_at": now,
    })
    return str(sess.inserted_id)


class ChatRequest(BaseModel):
    query: str = Field(min_length=1, max_length=_MAX_QUERY)
    direct_rag: bool = False
    session_id: str | None = None
    session_name: str | None = None


class ChatResponse(BaseModel):
    session_id: str
    query: str
    answer: str
    sources: list[str]
    confidence_score: float
    answer_source: str
    validation_reasoning: str
    iterations: int
    latency_ms: int
    timestamp: str


async def _log_message(session_id: str, user_id: str, query: str, result_data: dict):
    """Persist chat message to MongoDB."""
    await messages_collection().insert_one({
        "session_id": session_id,
        "user_id": user_id,
        "query": query,
        "answer": result_data.get("answer", ""),
        "sources": result_data.get("sources", []),
        "confidence_score": result_data.get("confidence_score", 0),
        "answer_source": result_data.get("answer_source", ""),
        "latency_ms": result_data.get("latency_ms", 0),
        "iterations": result_data.get("iterations", 1),
        "timestamp": datetime.now(timezone.utc),
    })
    try:
        await chat_sessions_collection().update_one(
            {"_id": ObjectId(session_id)},
            {"$set": {"updated_at": datetime.now(timezone.utc)}},
        )
    except Exception:  # never fail a response over a timestamp
        pass
    await analytics_collection().insert_one({
        "event": "query",
        "user_id": user_id,
        "query": query,
        "answer_source": result_data.get("answer_source", ""),
        "confidence_score": result_data.get("confidence_score", 0),
        "latency_ms": result_data.get("latency_ms", 0),
        "timestamp": datetime.now(timezone.utc),
    })


def _make_session_name(query: str) -> str:
    """Generate a display name from the first query (max 60 chars)."""
    name = query.strip()
    return (name[:57] + "…") if len(name) > 60 else name


@router.post("", response_model=ChatResponse)
async def chat(body: ChatRequest, current_user: UserInDB = Depends(get_current_user)):
    _chat_limiter.check(str(current_user.id))
    session_id = await _resolve_session(body.session_id, current_user, body.query)

    bridge = get_pipeline_bridge()
    # Scope retrieval to what this user may read (copied into the worker thread).
    token = set_allowed_departments(PolicyEngine.get_permitted_departments(current_user))
    try:
        # Offload blocking synchronous pipeline execution to worker thread pool
        result = await asyncio.to_thread(bridge.run, query=body.query, direct_rag=body.direct_rag)
    finally:
        reset_allowed_departments(token)

    result_data = {
        "answer": result.answer,
        "sources": result.sources,
        "confidence_score": result.confidence_score,
        "answer_source": result.answer_source,
        "latency_ms": result.latency_ms,
        "iterations": result.iterations,
    }
    await _log_message(session_id, str(current_user.id), body.query, result_data)

    return ChatResponse(
        session_id=session_id,
        query=body.query,
        answer=result.answer,
        sources=result.sources,
        confidence_score=result.confidence_score,
        answer_source=result.answer_source,
        validation_reasoning=result.validation_reasoning,
        iterations=result.iterations,
        latency_ms=result.latency_ms,
        timestamp=datetime.now(timezone.utc).isoformat(),
    )


async def _stream_events_offloaded(bridge, query: str, direct_rag: bool, history: list[dict]):
    """
    Bridge synchronous bridge.run_stream generator to non-blocking async generator
    by executing the blocking generator in a thread pool and transferring events via an asyncio.Queue.

    If the consumer goes away (client disconnect), ``stop`` tells the producer thread
    to stop pulling tokens so a pool worker isn't burned on an abandoned request.
    """
    q: asyncio.Queue = asyncio.Queue()
    loop = asyncio.get_running_loop()
    _DONE = object()
    stop = threading.Event()

    def _producer():
        try:
            for event in bridge.run_stream(query=query, direct_rag=direct_rag, history=history):
                if stop.is_set():
                    break
                loop.call_soon_threadsafe(q.put_nowait, event)
        except Exception as err:
            loop.call_soon_threadsafe(q.put_nowait, err)
        finally:
            loop.call_soon_threadsafe(q.put_nowait, _DONE)

    producer = asyncio.ensure_future(asyncio.to_thread(_producer))  # keep a reference

    try:
        while True:
            item = await q.get()
            if item is _DONE:
                break
            if isinstance(item, Exception):
                raise item
            yield item
    finally:
        stop.set()
        del producer


async def _sse_generator(
    query: str,
    direct_rag: bool,
    user_id: str,
    session_id: str,
    history: list[dict] | None = None,
    departments: list[str] | None = None,
) -> AsyncGenerator[str, None]:
    bridge = get_pipeline_bridge()
    result_data = {}
    token = set_allowed_departments(departments or [])
    try:
        async for event in _stream_events_offloaded(bridge, query, direct_rag, history or []):
            if event["type"] == "result":
                r = event["data"]
                result_data = {
                    "answer": r.answer,
                    "sources": r.sources,
                    "confidence_score": r.confidence_score,
                    "answer_source": r.answer_source,
                    "latency_ms": r.latency_ms,
                    "iterations": r.iterations,
                }
                payload = json.dumps({
                    "type": "result",
                    "session_id": session_id,
                    "answer": r.answer,
                    "sources": r.sources,
                    "confidence_score": r.confidence_score,
                    "confidence_badge": r.confidence_badge,
                    "answer_source": r.answer_source,
                    "answer_source_label": r.answer_source_label,
                    "validation_reasoning": r.validation_reasoning,
                    "iterations": r.iterations,
                    "latency_ms": r.latency_ms,
                })
            else:
                payload = json.dumps(event)
            yield f"data: {payload}\n\n"
    except Exception:
        # Log details server-side; never leak internals (hosts, stack info) to the client.
        logger.exception("Streaming chat failed")
        yield f"data: {json.dumps({'type': 'error', 'message': 'Something went wrong while generating the answer. Please try again.'})}\n\n"
    finally:
        reset_allowed_departments(token)
        if result_data:
            try:
                await _log_message(session_id, user_id, query, result_data)
            except Exception:
                logger.exception("Failed to persist chat message")



@router.get("/stream")
async def chat_stream(
    query: str = Query(..., min_length=1, max_length=_MAX_QUERY),
    direct_rag: bool = Query(False),
    session_id: str | None = Query(None),
    current_user: UserInDB = Depends(get_current_user),
):
    _chat_limiter.check(str(current_user.id))
    sid = await _resolve_session(session_id, current_user, query)

    # Fetch the last 6 messages from this session to build conversation history
    history: list[dict] = []
    raw_msgs = await messages_collection().find(
        {"session_id": sid, "user_id": str(current_user.id)},
        {"_id": 0, "query": 1, "answer": 1},
    ).sort("timestamp", -1).limit(6).to_list(length=6)
    for msg in reversed(raw_msgs):  # oldest first
        history.append({"role": "user", "content": msg["query"]})
        history.append({"role": "assistant", "content": msg["answer"]})

    return StreamingResponse(
        _sse_generator(
            query, direct_rag, str(current_user.id), sid, history,
            PolicyEngine.get_permitted_departments(current_user),
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@router.get("/history")
async def chat_history(
    limit: int = Query(50, le=200),
    current_user: UserInDB = Depends(get_current_user),
):
    """Return recent messages for the current user."""
    cursor = messages_collection().find(
        {"user_id": str(current_user.id)},
        {"_id": 0},
    ).sort("timestamp", -1).limit(limit)
    messages = await cursor.to_list(length=limit)
    return {"messages": messages}


@router.get("/sessions")
async def list_sessions(current_user: UserInDB = Depends(get_current_user)):
    """Return sessions for the current user, sorted newest first."""
    cursor = chat_sessions_collection().find(
        {"user_id": str(current_user.id)},
        {"_id": 1, "name": 1, "created_at": 1, "updated_at": 1},
    ).sort("updated_at", -1).limit(50)
    sessions = await cursor.to_list(length=50)
    for s in sessions:
        s["_id"] = str(s["_id"])
    return {"sessions": sessions}


class RenameSessionRequest(BaseModel):
    name: str = Field(max_length=120)


@router.patch("/sessions/{session_id}")
async def rename_session(
    session_id: str,
    body: RenameSessionRequest,
    current_user: UserInDB = Depends(get_current_user),
):
    """Rename a chat session."""
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Name cannot be empty")
    result = await chat_sessions_collection().update_one(
        {"_id": _oid(session_id), "user_id": str(current_user.id)},
        {"$set": {"name": name, "updated_at": datetime.now(timezone.utc)}},
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Session not found")
    return {"ok": True, "name": name}


@router.get("/sessions/{session_id}/messages")
async def get_session_messages(
    session_id: str,
    current_user: UserInDB = Depends(get_current_user),
):
    """Fetch all messages for a specific session (owned by current user)."""
    # Verify session ownership
    session = await chat_sessions_collection().find_one({
        "_id": _oid(session_id),
        "user_id": str(current_user.id),
    })
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    cursor = messages_collection().find(
        {"session_id": session_id, "user_id": str(current_user.id)},
        {"_id": 0},
    ).sort("timestamp", 1)
    msgs = await cursor.to_list(length=500)
    return {"messages": msgs, "session_name": session.get("name", "")}


@router.delete("/sessions/{session_id}")
async def delete_session(
    session_id: str,
    current_user: UserInDB = Depends(get_current_user),
):
    """Delete a chat session and all its messages."""
    result = await chat_sessions_collection().delete_one({
        "_id": _oid(session_id),
        "user_id": str(current_user.id),
    })
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Session not found")

    # Also delete all messages belonging to this session
    await messages_collection().delete_many({"session_id": session_id, "user_id": str(current_user.id)})
    return {"ok": True}

