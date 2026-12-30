"""WhatsApp team bot -> business brain (contract: docs/TEAM_BRAIN.md).

The preppr bot POSTs one signed event per team message, command or membership change.
We verify, deduplicate by event id, store under `business`, and answer commands.
Responses use the bot's own shape ({"replies": [...]}), not the API envelope.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import time
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError

from brain import BrandBrain, team
from server.auth import SvcDep

log = logging.getLogger("server.team")

router = APIRouter(tags=["team"], include_in_schema=False)

MAX_SKEW_SECONDS = 300
ANSWER_BUDGET_SECONDS = 45.0  # the bot waits 60s
MAX_REPLIES = 5
MAX_REPLY_CHARS = 4000

GUEST_REFUSAL = "Only team members can use the team brain."
USAGE = {
    "remember": "Add what to remember, like: /remember oven runs hot, set to 425",
    "decision": "Add the decision, like: /decision no lunch special in January",
    "ask": "Add your question, like: /ask what did we agree about supplier payments?",
}
TOO_SLOW = "That took me too long. Please ask again in a minute."


class Chat(BaseModel):
    type: Literal["direct", "group"]
    id: str


class Sender(BaseModel):
    phone: str | None = None
    userId: str | None = None  # noqa: N815 (bot's field name)
    name: str | None = None
    role: Literal["owner", "staff", "guest"]


class Message(BaseModel):
    id: str | None = None
    type: str = "text"
    text: str = ""


class TeamEvent(BaseModel):
    id: str
    business: str
    kind: Literal["message", "command", "business_created", "member_joined", "member_left"]
    command: Literal["remember", "decision", "summary", "ask"] | None = None
    chat: Chat
    sender: Sender
    message: Message
    at: datetime


def sign(secret: str, timestamp: str, body: bytes) -> str:
    mac = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256)
    return "sha256=" + mac.hexdigest()


def verify(secret: str, timestamp: str | None, signature: str | None, body: bytes,
           now: float | None = None) -> bool:
    if not timestamp or not signature or not timestamp.isdigit():
        return False
    if abs((now if now is not None else time.time()) - int(timestamp)) > MAX_SKEW_SECONDS:
        return False
    return hmac.compare_digest(sign(secret, timestamp, body).encode(), signature.encode())


def replies(*texts: str) -> dict:
    """Bot reply body: at most 5 non-empty replies of at most 4000 chars (long text is split)."""
    out: list[dict] = []
    for t in texts:
        t = (t or "").strip()
        while t and len(out) < MAX_REPLIES:
            out.append({"text": t[:MAX_REPLY_CHARS]})
            t = t[MAX_REPLY_CHARS:].strip()
    return {"replies": out}


def person_key(s: Sender) -> str | None:
    return s.phone or (f"wa:{s.userId}" if s.userId else None)


def author(s: Sender) -> str:
    return f"{s.name or 'Someone'} ({s.phone or s.userId or 'unknown'})"


def meta(ev: TeamEvent) -> dict:
    return {"event_id": ev.id, "kind": ev.kind, "command": ev.command,
            "chat": ev.chat.model_dump(), "role": ev.sender.role,
            "sender": ev.sender.model_dump(), "message_id": ev.message.id}


def handle(brain: BrandBrain, ev: TeamEvent) -> tuple[int, dict | None]:
    """Process one event. Returns (status, body); body None means an empty response."""
    space = ev.business
    at = ev.at.astimezone(UTC)
    text = ev.message.text.strip()
    guest = ev.sender.role == "guest"
    common = {"author": author(ev.sender), "source_ref": ev.message.id or ev.id,
              "occurred_at": at, "meta": meta(ev)}

    if ev.kind == "business_created":
        brain.ensure_space(space, kind="business", name=text or None)
        if key := person_key(ev.sender):
            brain.add_person(space, person_key=key, phone=ev.sender.phone,
                             wa_user_id=ev.sender.userId, name=ev.sender.name, role="owner",
                             at=at)
        name = f" for *{text}*" if text else ""
        return 200, replies(
            f"Your team brain{name} is ready. Everything the team says here is remembered.\n"
            "/remember <fact> · /decision <decision> · /ask <question> · /summary")

    brain.ensure_space(space, kind="business")

    if ev.kind == "member_joined":
        if key := person_key(ev.sender):
            brain.add_person(space, person_key=key, phone=ev.sender.phone,
                             wa_user_id=ev.sender.userId, name=text or ev.sender.name,
                             role="staff" if guest else ev.sender.role, at=at)
        return 204, None

    if ev.kind == "member_left":
        # The sender is the person who left, unless an owner removed someone else: then we
        # only know the removed person's name.
        removed_by_owner = ev.sender.role == "owner" and text and text != ev.sender.name
        if removed_by_owner:
            brain.remove_person(space, at=at, name=text)
        else:
            brain.remove_person(space, at=at, person_key=person_key(ev.sender))
        return 204, None

    if ev.kind == "message":
        if not text:
            return 202, None
        # Plain talk to the bot one-to-one gets understood; group talk is only kept
        # (groups answer @mentions, which arrive as /ask commands).
        intent = (brain.classify_chat(text) if ev.chat.type == "direct" and not guest
                  else team.CHATTER)
        if intent.kind in ("fact", "decision"):
            claim = brain.remember(
                space, text, kind=intent.kind, claim_text=intent.text,
                confidence=intent.confidence,
                **{**common, "meta": {**common["meta"], "auto": intent.kind}})
            label = "Decision logged" if intent.kind == "decision" else "Saved"
            return 200, replies(f"{label}: {claim.text}")
        if intent.kind == "question":
            brain.record_chat(space, text, source_type="chat_ask", processed=True,
                              **{**common, "meta": {**common["meta"], "auto": "question"}})
            return 200, replies(brain.answer(space, intent.text or text))
        brain.record_chat(space, text, source_type="chat_message", processed=guest,
                          **common)
        return 202, None

    # kind == "command"
    if ev.command is None:
        return 400, None
    if guest:
        return 200, replies(GUEST_REFUSAL)
    if ev.command in ("remember", "decision"):
        if not text:
            return 200, replies(USAGE[ev.command])
        kind = "decision" if ev.command == "decision" else "fact"
        brain.remember(space, text, kind=kind, **common)
        return 200, replies("Decision logged." if kind == "decision" else "Saved.")
    if ev.command == "ask":
        if not text:
            return 200, replies(USAGE["ask"])
        brain.record_chat(space, text, source_type="chat_ask", processed=True, **common)
        return 200, replies(brain.answer(space, text))
    # summary
    return 200, replies(brain.summarize(space, text))


def _respond(status: int, body: dict | None) -> Response:
    if body is None:
        return Response(status_code=status)
    return JSONResponse(body, status_code=status)


@router.post("/v1/team/events")
async def team_event(request: Request, svc: SvcDep) -> Response:
    secret = svc.settings.team_brain_secret
    if not secret:
        return JSONResponse({"error": "team brain is not enabled"}, status_code=404)
    body = await request.body()
    if not verify(secret, request.headers.get("x-preppr-timestamp"),
                  request.headers.get("x-preppr-signature"), body):
        return JSONResponse({"error": "bad signature"}, status_code=401)
    try:
        ev = TeamEvent.model_validate_json(body)
    except ValidationError as e:
        return JSONResponse({"error": "invalid event", "detail": e.errors()[:3]},
                            status_code=400)

    brain: BrandBrain = svc.brain
    state, status, stored = await run_in_threadpool(
        brain.begin_event, ev.id, space_id=ev.business, kind=ev.kind, command=ev.command)
    if state == "done":
        return _respond(status or 200, stored)
    if state == "busy":  # an earlier attempt is still running; the bot retries later
        return JSONResponse({"error": "event in progress"}, status_code=503)

    try:
        status, out = await asyncio.wait_for(run_in_threadpool(handle, brain, ev),
                                             timeout=ANSWER_BUDGET_SECONDS)
    except TimeoutError:
        status, out = 200, replies(TOO_SLOW)
    except Exception:
        log.exception("team event %s failed", ev.id)
        await run_in_threadpool(brain.drop_event, ev.id)
        return JSONResponse({"error": "internal error"}, status_code=503)

    await run_in_threadpool(brain.finish_event, ev.id, status, out)
    return _respond(status, out)


@router.get("/v1/team/businesses/{business}")
async def inspect_business(business: str, request: Request, svc: SvcDep,
                           limit: int = 50) -> Response:
    """Operator view of what the brain stored for one business.
    Auth: `Authorization: Bearer <TEAM_BRAIN_SECRET>`."""
    secret = svc.settings.team_brain_secret
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if not secret or scheme.lower() != "bearer" or not hmac.compare_digest(
            token.strip().encode(), secret.encode()):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    data = await run_in_threadpool(svc.brain.inspect_space, business,
                                   limit=max(1, min(limit, 500)))
    if data is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse(jsonable_encoder(data))
