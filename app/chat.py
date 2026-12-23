"""POST /api/chat: one user message in, a stream of server-sent events out."""

from __future__ import annotations

import json
import logging
import secrets

import anyio
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from google.genai import errors as genai_errors
from pydantic import BaseModel, Field

from app.agent import _is_timeout, conversations, genie
from app.api import _token
from app.auth import user_for_token
from app.db import session_scope

router = APIRouter(prefix="/api")
log = logging.getLogger("twiggy.chat")


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    conversation_id: str | None = Field(None, max_length=64)


def _user_id(token: str) -> int | None:
    with session_scope() as db:
        user = user_for_token(db, token)
        return user.id if user else None


@router.post("/chat")
async def chat(body: ChatIn, token: str = Depends(_token)):
    user_id = await anyio.to_thread.run_sync(_user_id, token)
    if user_id is None:
        raise HTTPException(401, "Invalid or expired token.")
    conv = conversations.get(body.conversation_id or secrets.token_hex(8), user_id)

    async def stream():
        yield _sse("conversation", {"conversation_id": conv.id})
        try:
            async for event in genie.run_turn(conv, token, body.message):
                yield _sse(event["type"], event)
        except Exception as e:  # keep the stream well-formed; details go to the log
            log.exception("chat turn failed")
            yield _sse("error", {"type": "error", "message": _friendly(e)})

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def _root_cause(e: BaseException) -> BaseException:
    """Task groups wrap errors in ExceptionGroups; find the error that actually happened."""
    while isinstance(e, BaseExceptionGroup) and e.exceptions:
        e = e.exceptions[0]
    return e


def _friendly(e: BaseException) -> str:
    cause = _root_cause(e)
    busy = isinstance(cause, genai_errors.APIError) and cause.code in (429, 500, 502, 503, 504)
    if busy or _is_timeout(cause):
        return "The AI model is busy right now. Please send your message again in a moment."
    return f"Genie hit an error ({type(cause).__name__}). Please try again."


def _sse(event: str, data) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"
