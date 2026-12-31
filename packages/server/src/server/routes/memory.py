"""The app -> brain memory layer (contract: CONTRACT.md, JSON Schemas in contract/json-schema).

Every route is service to service, signed like /v1/team/events with its own secret
(MEMORY_SECRET). Without the secret every route answers 404. Bodies here are the
contract's, not the API envelope.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from brain import BrandBrain, BrandSpaceNotFound, SpaceConflict, memory
from brain.providers import ProviderError
from server.auth import SvcDep
from server.routes.team import verify

log = logging.getLogger("server.memory")

router = APIRouter(prefix="/v1/memory", tags=["memory"], include_in_schema=False)

MAX_BODY_BYTES = 1_000_000
MAX_EVENTS = 100


def _err(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": code, "message": message}, status_code=status)


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RecordRef(_In):
    type: str = Field(min_length=1, max_length=32)
    id: UUID
    version: int = Field(ge=1)


class RecordEvent(_In):
    id: UUID
    business: UUID
    brand: UUID
    record: RecordRef
    op: Literal["upsert", "delete"]
    at: datetime
    author: str = Field(min_length=1, max_length=255)
    data: dict[str, Any] | None = None


class EventBatch(_In):
    events: list[dict[str, Any]] = Field(min_length=1)


class BrandIn(_In):
    id: UUID
    name: str = Field(min_length=1, max_length=255)


class BusinessIn(_In):
    name: str = Field(min_length=1, max_length=255)
    brands: list[BrandIn] = Field(max_length=500)


class Scope(_In):
    business: UUID
    brand: UUID | None = None
    sources: list[Literal["records", "team_chat"]] | None = Field(default=None, min_length=1)
    audience: Literal["team"]


class SearchIn(Scope):
    query: str = Field(min_length=1, max_length=2000)
    k: int = Field(default=10, ge=1, le=50)


class AskIn(Scope):
    question: str = Field(min_length=1, max_length=2000)


async def _signed_body(request: Request, svc) -> bytes | JSONResponse:
    secret = svc.settings.memory_secret
    if not secret:
        return _err(404, "not_found", "memory layer is not enabled")
    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        return _err(413, "too_large", f"body over {MAX_BODY_BYTES} bytes")
    if not verify(secret, request.headers.get("x-vybd-timestamp"),
                  request.headers.get("x-vybd-signature"), body):
        return _err(401, "unauthorized", "bad signature")
    return body


def _invalid(e: ValidationError) -> JSONResponse:
    first = e.errors()[0]
    where = ".".join(str(x) for x in first["loc"]) or "body"
    return _err(400, "invalid", f"{where}: {first['msg']}")


@router.post("/events")
async def record_events(request: Request, svc: SvcDep) -> Response:
    body = await _signed_body(request, svc)
    if isinstance(body, Response):
        return body
    try:
        batch = EventBatch.model_validate_json(body)
    except ValidationError as e:
        return _invalid(e)
    if len(batch.events) > MAX_EVENTS:
        return _err(413, "too_large", f"at most {MAX_EVENTS} events per call")

    brain: BrandBrain = svc.brain
    results = []
    for raw in batch.events:
        try:
            ev = RecordEvent.model_validate(raw)
        except ValidationError as e:
            eid = raw.get("id") if isinstance(raw.get("id"), str) else ""
            first = e.errors()[0]
            where = ".".join(str(x) for x in first["loc"]) or "event"
            results.append({"id": eid, "status": "rejected",
                            "error": f"{where}: {first['msg']}"[:1000]})
            continue
        try:
            status, error = await run_in_threadpool(
                brain.apply_record, event_id=str(ev.id), business=str(ev.business),
                brand=str(ev.brand), record_type=ev.record.type, record_id=str(ev.record.id),
                version=ev.record.version, op=ev.op, at=ev.at, author=ev.author, data=ev.data)
        except ProviderError:
            log.warning("memory event %s: provider failed", ev.id, exc_info=True)
            return _err(503, "unavailable", "embedding provider failed; retry the batch")
        out = {"id": str(ev.id), "status": status}
        if error:
            out["error"] = error
        results.append(out)
    return JSONResponse({"results": results})


@router.put("/businesses/{business}")
async def link_business(business: UUID, request: Request, svc: SvcDep) -> Response:
    body = await _signed_body(request, svc)
    if isinstance(body, Response):
        return body
    try:
        data = BusinessIn.model_validate_json(body)
    except ValidationError as e:
        return _invalid(e)
    try:
        brands = await run_in_threadpool(
            svc.brain.link_business, str(business), data.name,
            [(str(b.id), b.name) for b in data.brands])
    except SpaceConflict as e:
        return _err(409, "conflict", str(e))
    return JSONResponse({"business": str(business), "brands": brands})


@router.delete("/businesses/{business}")
async def delete_business(business: UUID, request: Request, svc: SvcDep) -> Response:
    body = await _signed_body(request, svc)
    if isinstance(body, Response):
        return body
    try:
        await run_in_threadpool(svc.brain.delete_business, str(business))
    except BrandSpaceNotFound:
        return _err(404, "not_found", "unknown business")
    return Response(status_code=204)


@router.delete("/brands/{brand}")
async def remove_brand(brand: UUID, request: Request, svc: SvcDep) -> Response:
    body = await _signed_body(request, svc)
    if isinstance(body, Response):
        return body
    try:
        await run_in_threadpool(svc.brain.remove_brand, str(brand))
    except BrandSpaceNotFound:
        return _err(404, "not_found", "unknown brand")
    return Response(status_code=204)


def _scope_args(q: Scope) -> dict:
    return {"brand": str(q.brand) if q.brand else None, "sources": q.sources}


@router.post("/search")
async def search(request: Request, svc: SvcDep) -> Response:
    body = await _signed_body(request, svc)
    if isinstance(body, Response):
        return body
    try:
        q = SearchIn.model_validate_json(body)
    except ValidationError as e:
        return _invalid(e)
    try:
        hits = await run_in_threadpool(svc.brain.search_memory, str(q.business), q.query,
                                       k=q.k, **_scope_args(q))
    except ProviderError:
        return _err(503, "unavailable", "embedding provider failed; retry")
    if hits is None:
        return _err(404, "not_found", "unknown business or brand")
    return JSONResponse({"results": [
        {"text": c.text, "kind": c.kind, "section": c.section,
         "score": round(c.score or 0.0, 4), "source": memory.source_out(raw)}
        for c, raw in hits]})


@router.post("/ask")
async def ask(request: Request, svc: SvcDep) -> Response:
    body = await _signed_body(request, svc)
    if isinstance(body, Response):
        return body
    try:
        q = AskIn.model_validate_json(body)
    except ValidationError as e:
        return _invalid(e)
    try:
        out = await run_in_threadpool(svc.brain.ask_memory, str(q.business), q.question,
                                      **_scope_args(q))
    except ProviderError:
        return _err(503, "unavailable", "model provider failed; retry")
    if out is None:
        return _err(404, "not_found", "unknown business or brand")
    answer, sources = out
    return JSONResponse({"answer": answer, "sources": sources})
