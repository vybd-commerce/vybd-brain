"""All DB access for the brain. Nothing else in the package issues SQL."""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, sessionmaker

from brain.models import (
    BrandSpaceRow,
    ClaimEvidenceRow,
    ClaimRow,
    PersonRow,
    ProposalRow,
    RawInputRow,
    TeamEventRow,
)
from brain.types import (
    BrandSpaceNotFound,
    Claim,
    Evidence,
    Proposal,
    ProposalAlreadyDecided,
    ProposalNotFound,
)


def _now() -> datetime:
    return datetime.now(UTC)


def _uuid(value: str) -> uuid.UUID:
    try:
        return uuid.UUID(str(value))
    except ValueError as e:
        raise ProposalNotFound(value) from e


def claim_from_row(row: ClaimRow, evidence: Sequence[ClaimEvidenceRow] = ()) -> Claim:
    return Claim(
        id=str(row.id),
        brand_id=row.brand_id,
        text=row.text,
        section=row.section,
        kind=row.kind,  # type: ignore[arg-type]
        status=row.status,  # type: ignore[arg-type]
        authority=row.authority,
        confidence=row.confidence,
        supersedes_id=str(row.supersedes_id) if row.supersedes_id else None,
        created_at=row.created_at,
        updated_at=row.updated_at,
        evidence=[Evidence(raw_input_id=str(e.raw_input_id), excerpt=e.excerpt) for e in evidence],
    )


def proposal_from_row(row: ProposalRow) -> Proposal:
    return Proposal(
        id=str(row.id),
        brand_id=row.brand_id,
        text=row.text,
        section=row.section,
        kind=row.kind,  # type: ignore[arg-type]
        rationale=row.rationale,
        origin=row.origin,
        origin_ref=row.origin_ref,
        status=row.status,  # type: ignore[arg-type]
        decided_by=row.decided_by,
        decision_note=row.decision_note,
        resulting_claim_id=str(row.resulting_claim_id) if row.resulting_claim_id else None,
        created_at=row.created_at,
        decided_at=row.decided_at,
    )


@dataclass(kw_only=True)
class NewClaim:
    """A claim about to be inserted."""

    text: str
    section: str
    kind: str
    confidence: float
    excerpt: str
    embedding: list[float] | None
    authority: str
    status: str = "accepted"


class Store:
    def __init__(self, session_factory: sessionmaker[Session], embed_model: str):
        self.sf = session_factory
        self.embed_model = embed_model

    # ---------- tenancy ----------

    def create_brand_space(self, brand_id: str) -> None:
        with self.sf.begin() as s:
            s.execute(
                pg_insert(BrandSpaceRow)
                .values(brand_id=brand_id, created_at=_now())
                .on_conflict_do_nothing()
            )

    def _require_brand(self, s: Session, brand_id: str) -> None:
        if s.get(BrandSpaceRow, brand_id) is None:
            raise BrandSpaceNotFound(brand_id)

    def require_brand(self, brand_id: str) -> None:
        with self.sf() as s:
            self._require_brand(s, brand_id)

    # ---------- raw inputs + claims ----------

    def add_raw_input(self, brand_id: str, *, content: str, source_type: str, author: str,
                      section_hint: str | None, source_ref: str | None) -> str:
        with self.sf.begin() as s:
            self._require_brand(s, brand_id)
            row = RawInputRow(
                id=uuid.uuid4(), brand_id=brand_id, content=content, source_type=source_type,
                author=author, section_hint=section_hint, source_ref=source_ref,
                created_at=_now(),
            )
            s.add(row)
        return str(row.id)

    def commit_claims(self, brand_id: str, raw_input_id: str, claims: Iterable[NewClaim], *,
                      supersede_origin: tuple[str, str] | None = None,
                      supersede_section: str | None = None
                      ) -> tuple[list[Claim], list[str]]:
        """Insert claims + evidence, optionally superseding earlier claims from the same origin
        (source_type, source_ref) or every accepted claim in one section, and mark the raw input
        processed. One transaction."""
        raw_id = uuid.UUID(raw_input_id)
        superseded: list[str] = []
        with self.sf.begin() as s:
            if supersede_section:
                old = s.scalars(
                    select(ClaimRow.id).where(
                        ClaimRow.brand_id == brand_id, ClaimRow.status == "accepted",
                        ClaimRow.section == supersede_section,
                    )
                ).all()
                if old:
                    s.execute(
                        update(ClaimRow).where(ClaimRow.id.in_(old))
                        .values(status="superseded", updated_at=_now())
                    )
                    superseded += [str(i) for i in old]
            if supersede_origin:
                source_type, source_ref = supersede_origin
                old_ids = s.scalars(
                    select(ClaimRow.id)
                    .join(ClaimEvidenceRow, ClaimEvidenceRow.claim_id == ClaimRow.id)
                    .join(RawInputRow, RawInputRow.id == ClaimEvidenceRow.raw_input_id)
                    .where(
                        ClaimRow.brand_id == brand_id,
                        ClaimRow.status == "accepted",
                        RawInputRow.source_type == source_type,
                        RawInputRow.source_ref == source_ref,
                        RawInputRow.id != raw_id,
                    )
                    .distinct()
                ).all()
                if old_ids:
                    s.execute(
                        update(ClaimRow)
                        .where(ClaimRow.id.in_(old_ids))
                        .values(status="superseded", updated_at=_now())
                    )
                    superseded = [str(i) for i in old_ids]

            out: list[Claim] = []
            for c in claims:
                now = _now()
                row = ClaimRow(
                    id=uuid.uuid4(), brand_id=brand_id, text=c.text, section=c.section,
                    kind=c.kind, status=c.status, authority=c.authority,
                    confidence=c.confidence, embedding=c.embedding,
                    embed_model=self.embed_model if c.embedding is not None else None,
                    created_at=now, updated_at=now,
                )
                ev = ClaimEvidenceRow(claim_id=row.id, raw_input_id=raw_id, excerpt=c.excerpt)
                s.add(row)
                s.flush()
                s.add(ev)
                out.append(claim_from_row(row, [ev]))

            s.execute(
                update(RawInputRow).where(RawInputRow.id == raw_id).values(processed_at=_now())
            )
        return out, superseded

    def claims(self, brand_id: str, *, statuses: Sequence[str] = ("accepted",),
               sections: Sequence[str] | None = None) -> list[Claim]:
        with self.sf() as s:
            self._require_brand(s, brand_id)
            q = select(ClaimRow).where(
                ClaimRow.brand_id == brand_id, ClaimRow.status.in_(list(statuses))
            )
            if sections:
                q = q.where(ClaimRow.section.in_(list(sections)))
            rows = s.scalars(q.order_by(ClaimRow.created_at, ClaimRow.id)).all()
            ev = self._evidence(s, [r.id for r in rows])
            return [claim_from_row(r, ev.get(r.id, [])) for r in rows]

    def search(self, brand_id: str, query_vec: list[float], *, statuses: Sequence[str],
               sections: Sequence[str] | None, k: int) -> list[Claim]:
        with self.sf() as s:
            self._require_brand(s, brand_id)
            dist = ClaimRow.embedding.cosine_distance(query_vec)
            q = select(ClaimRow, dist.label("dist")).where(
                ClaimRow.brand_id == brand_id,
                ClaimRow.status.in_(list(statuses)),
                ClaimRow.embedding.is_not(None),
            )
            if sections:
                q = q.where(ClaimRow.section.in_(list(sections)))
            rows = s.execute(q.order_by(dist).limit(k)).all()
            ev = self._evidence(s, [r.ClaimRow.id for r in rows])
            out = []
            for r in rows:
                c = claim_from_row(r.ClaimRow, ev.get(r.ClaimRow.id, []))
                c.score = 1.0 - float(r.dist)
                out.append(c)
            return out

    @staticmethod
    def _evidence(s: Session, claim_ids: list[uuid.UUID]) -> dict[uuid.UUID, list]:
        if not claim_ids:
            return {}
        rows = s.scalars(
            select(ClaimEvidenceRow).where(ClaimEvidenceRow.claim_id.in_(claim_ids))
        ).all()
        out: dict[uuid.UUID, list] = {}
        for e in rows:
            out.setdefault(e.claim_id, []).append(e)
        return out

    # ---------- proposals ----------

    def add_proposal(self, brand_id: str, *, text: str, section: str, kind: str, rationale: str,
                     origin: str, origin_ref: str | None) -> Proposal:
        with self.sf.begin() as s:
            self._require_brand(s, brand_id)
            row = ProposalRow(
                id=uuid.uuid4(), brand_id=brand_id, text=text, section=section, kind=kind,
                rationale=rationale, origin=origin, origin_ref=origin_ref, status="pending",
                created_at=_now(),
            )
            s.add(row)
            s.flush()
            return proposal_from_row(row)

    def proposals(self, brand_id: str, status: str | None) -> list[Proposal]:
        with self.sf() as s:
            self._require_brand(s, brand_id)
            q = select(ProposalRow).where(ProposalRow.brand_id == brand_id)
            if status:
                q = q.where(ProposalRow.status == status)
            return [proposal_from_row(r) for r in s.scalars(q.order_by(ProposalRow.created_at))]

    def get_pending_proposal(self, brand_id: str, proposal_id: str) -> Proposal:
        with self.sf() as s:
            row = s.get(ProposalRow, _uuid(proposal_id))
            if row is None or row.brand_id != brand_id:
                raise ProposalNotFound(proposal_id)
            if row.status != "pending":
                raise ProposalAlreadyDecided(f"{proposal_id} is {row.status}")
            return proposal_from_row(row)

    def decide_proposal(self, brand_id: str, proposal_id: str, *, status: str, by: str,
                        note: str | None, raw_input: dict, claim: NewClaim) -> Claim:
        """Atomically: lock proposal (must be pending), store raw input + claim + evidence,
        mark proposal decided. Used by both accept (claim = the proposal text) and reject
        (claim = a decision recording why)."""
        with self.sf.begin() as s:
            row = s.execute(
                select(ProposalRow).where(ProposalRow.id == _uuid(proposal_id)).with_for_update()
            ).scalar_one_or_none()
            if row is None or row.brand_id != brand_id:
                raise ProposalNotFound(proposal_id)
            if row.status != "pending":
                raise ProposalAlreadyDecided(f"{proposal_id} is {row.status}")

            raw = RawInputRow(id=uuid.uuid4(), brand_id=brand_id, created_at=_now(),
                              processed_at=_now(), **raw_input)
            s.add(raw)
            now = _now()
            crow = ClaimRow(
                id=uuid.uuid4(), brand_id=brand_id, text=claim.text, section=claim.section,
                kind=claim.kind, status=claim.status, authority=claim.authority,
                confidence=claim.confidence, embedding=claim.embedding,
                embed_model=self.embed_model if claim.embedding is not None else None,
                created_at=now, updated_at=now,
            )
            s.add(crow)
            s.flush()
            ev = ClaimEvidenceRow(claim_id=crow.id, raw_input_id=raw.id, excerpt=claim.excerpt)
            s.add(ev)

            row.status = status
            row.decided_by = by
            row.decision_note = note
            row.decided_at = now
            if status == "accepted":
                row.resulting_claim_id = crow.id
            return claim_from_row(crow, [ev])

    # ---------- business spaces ----------

    def ensure_space(self, space_id: str, *, kind: str, name: str | None = None) -> None:
        """Create the space if missing. A later call with a name fills in a missing name."""
        with self.sf.begin() as s:
            s.execute(
                pg_insert(BrandSpaceRow)
                .values(brand_id=space_id, kind=kind, name=name, created_at=_now())
                .on_conflict_do_nothing()
            )
            if name:
                s.execute(
                    update(BrandSpaceRow)
                    .where(BrandSpaceRow.brand_id == space_id, BrandSpaceRow.name.is_(None))
                    .values(name=name)
                )

    def space_name(self, space_id: str) -> str | None:
        with self.sf() as s:
            row = s.get(BrandSpaceRow, space_id)
            return row.name if row else None

    # ---------- team events (idempotency) ----------

    def begin_event(self, event_id: str, *, space_id: str, kind: str, command: str | None,
                    stale_after: timedelta = timedelta(seconds=90)
                    ) -> tuple[str, int | None, dict | None]:
        """Claim an event id. Returns ("new", None, None) when the caller should process it,
        ("done", status, response) when it was already answered, or ("busy", None, None) when
        another request is still processing it. A "processing" row older than `stale_after`
        (a crashed request) is taken over."""
        with self.sf.begin() as s:
            inserted = s.execute(
                pg_insert(TeamEventRow)
                .values(id=event_id, space_id=space_id, kind=kind, command=command,
                        status="processing", created_at=_now(), updated_at=_now())
                .on_conflict_do_nothing()
                .returning(TeamEventRow.id)
            ).first()
            if inserted:
                return "new", None, None
            row = s.execute(
                select(TeamEventRow).where(TeamEventRow.id == event_id).with_for_update()
            ).scalar_one()
            if row.status == "done":
                return "done", row.response_status, row.response
            if _now() - row.updated_at > stale_after:
                row.updated_at = _now()
                return "new", None, None
            return "busy", None, None

    def finish_event(self, event_id: str, status: int, response: dict | None) -> None:
        with self.sf.begin() as s:
            s.execute(
                update(TeamEventRow).where(TeamEventRow.id == event_id)
                .values(status="done", response_status=status, response=response,
                        updated_at=_now())
            )

    def drop_event(self, event_id: str) -> None:
        """Forget a failed attempt so the bot's retry processes the event again."""
        with self.sf.begin() as s:
            s.execute(delete(TeamEventRow).where(TeamEventRow.id == event_id,
                                                 TeamEventRow.status == "processing"))

    # ---------- chat inputs ----------

    def add_chat_input(self, space_id: str, *, source_type: str, source_ref: str | None,
                       content: str, author: str, occurred_at: datetime | None, meta: dict,
                       processed: bool) -> tuple[str, bool]:
        """Store one chat input. Idempotent on (space, source_type, source_ref): a repeat
        returns the existing id and existed=True."""
        with self.sf.begin() as s:
            self._require_brand(s, space_id)
            if source_ref:
                existing = s.scalars(
                    select(RawInputRow.id).where(
                        RawInputRow.brand_id == space_id, RawInputRow.source_type == source_type,
                        RawInputRow.source_ref == source_ref,
                    )
                ).first()
                if existing:
                    return str(existing), True
            row = RawInputRow(
                id=uuid.uuid4(), brand_id=space_id, content=content, source_type=source_type,
                author=author[:255], source_ref=source_ref, occurred_at=occurred_at, meta=meta,
                created_at=_now(), processed_at=_now() if processed else None,
            )
            s.add(row)
        return str(row.id), False

    def claims_for_raw(self, raw_input_id: str) -> list[Claim]:
        with self.sf() as s:
            rows = s.scalars(
                select(ClaimRow)
                .join(ClaimEvidenceRow, ClaimEvidenceRow.claim_id == ClaimRow.id)
                .where(ClaimEvidenceRow.raw_input_id == uuid.UUID(raw_input_id))
            ).all()
            ev = self._evidence(s, [r.id for r in rows])
            return [claim_from_row(r, ev.get(r.id, [])) for r in rows]

    def chat_inputs(self, space_id: str, *, since: datetime, source_types: Sequence[str],
                    limit: int) -> list[dict]:
        """Chat inputs at or after `since`, oldest first; the newest `limit` when there are
        more. Guests' inputs are left out."""
        with self.sf() as s:
            self._require_brand(s, space_id)
            when = RawInputRow.occurred_at
            rows = s.scalars(
                select(RawInputRow)
                .where(RawInputRow.brand_id == space_id,
                       RawInputRow.source_type.in_(list(source_types)),
                       when >= since)
                .order_by(when.desc(), RawInputRow.created_at.desc())
                .limit(limit)
            ).all()
            out = [
                {"content": r.content, "author": r.author, "at": r.occurred_at,
                 "source_type": r.source_type, "meta": r.meta or {}}
                for r in reversed(rows)
            ]
            return [x for x in out if x["meta"].get("role") != "guest"]

    def raw_sources(self, raw_input_ids: Sequence[str]) -> dict[str, dict]:
        if not raw_input_ids:
            return {}
        with self.sf() as s:
            rows = s.scalars(
                select(RawInputRow).where(
                    RawInputRow.id.in_([uuid.UUID(i) for i in raw_input_ids]))
            ).all()
            return {str(r.id): {"author": r.author, "at": r.occurred_at or r.created_at,
                                "meta": r.meta or {}} for r in rows}

    # ---------- people ----------

    def upsert_person(self, space_id: str, *, person_key: str, phone: str | None,
                      wa_user_id: str | None, name: str | None, role: str,
                      at: datetime) -> None:
        """Add or re-activate a team member (clears valid_to)."""
        with self.sf.begin() as s:
            self._require_brand(s, space_id)
            stmt = pg_insert(PersonRow).values(
                id=uuid.uuid4(), space_id=space_id, person_key=person_key, phone=phone,
                wa_user_id=wa_user_id, name=name, role=role, valid_from=at, valid_to=None,
                updated_at=_now(),
            )
            s.execute(stmt.on_conflict_do_update(
                constraint="uq_people_space_key",
                set_={"phone": stmt.excluded.phone, "wa_user_id": stmt.excluded.wa_user_id,
                      "name": stmt.excluded.name, "role": stmt.excluded.role,
                      "valid_to": None, "updated_at": _now()},
            ))

    def end_person(self, space_id: str, *, at: datetime, person_key: str | None = None,
                   name: str | None = None) -> int:
        """Mark someone as having left, by key, or by name when the key is unknown (only when
        exactly one active member has that name). Returns how many rows changed."""
        with self.sf.begin() as s:
            q = select(PersonRow).where(PersonRow.space_id == space_id,
                                        PersonRow.valid_to.is_(None))
            if person_key:
                q = q.where(PersonRow.person_key == person_key)
            elif name:
                q = q.where(PersonRow.name == name)
            else:
                return 0
            rows = s.scalars(q).all()
            if len(rows) != 1:
                return 0
            rows[0].valid_to = at
            rows[0].updated_at = _now()
            return 1

    def people(self, space_id: str, *, active_only: bool = True) -> list[dict]:
        with self.sf() as s:
            q = select(PersonRow).where(PersonRow.space_id == space_id)
            if active_only:
                q = q.where(PersonRow.valid_to.is_(None))
            return [{"key": r.person_key, "name": r.name, "role": r.role, "phone": r.phone,
                     "valid_from": r.valid_from, "valid_to": r.valid_to}
                    for r in s.scalars(q.order_by(PersonRow.valid_from))]

    # ---------- inspection ----------

    def inspect_space(self, space_id: str, *, limit: int = 50) -> dict | None:
        """Everything stored for one space, newest first (for operators and tests)."""
        with self.sf() as s:
            space = s.get(BrandSpaceRow, space_id)
            if space is None:
                return None
            raws = s.scalars(
                select(RawInputRow).where(RawInputRow.brand_id == space_id)
                .order_by(RawInputRow.created_at.desc()).limit(limit)
            ).all()
            claims = s.scalars(
                select(ClaimRow).where(ClaimRow.brand_id == space_id)
                .order_by(ClaimRow.created_at.desc()).limit(limit)
            ).all()
            events = s.scalars(
                select(TeamEventRow).where(TeamEventRow.space_id == space_id)
                .order_by(TeamEventRow.created_at.desc()).limit(limit)
            ).all()
            return {
                "space": {"id": space.brand_id, "kind": space.kind, "name": space.name,
                          "created_at": space.created_at},
                "people": self.people(space_id, active_only=False),
                "raw_inputs": [
                    {"source_type": r.source_type, "author": r.author, "content": r.content,
                     "occurred_at": r.occurred_at, "processed": r.processed_at is not None,
                     "role": (r.meta or {}).get("role")} for r in raws],
                "claims": [
                    {"kind": c.kind, "section": c.section, "text": c.text, "status": c.status,
                     "authority": c.authority, "embedded": c.embedding is not None,
                     "created_at": c.created_at} for c in claims],
                "events": [
                    {"id": e.id, "kind": e.kind, "command": e.command, "status": e.status,
                     "response_status": e.response_status, "created_at": e.created_at}
                    for e in events],
            }


    # ---------- app records (CONTRACT.md: memory layer) ----------

    def link_space(self, space_id: str, *, kind: str, name: str,
                   parent_id: str | None = None) -> None:
        """Create the space, or rename it and set its parent."""
        with self.sf.begin() as s:
            s.execute(
                pg_insert(BrandSpaceRow)
                .values(brand_id=space_id, kind=kind, name=name, parent_id=parent_id,
                        created_at=_now())
                .on_conflict_do_update(index_elements=[BrandSpaceRow.brand_id],
                                       set_={"kind": kind, "name": name,
                                             "parent_id": parent_id})
            )

    def space(self, space_id: str) -> dict | None:
        with self.sf() as s:
            row = s.get(BrandSpaceRow, space_id)
            if row is None:
                return None
            return {"id": row.brand_id, "kind": row.kind, "name": row.name,
                    "parent_id": row.parent_id}

    def child_spaces(self, space_id: str) -> list[str]:
        with self.sf() as s:
            return list(s.scalars(select(BrandSpaceRow.brand_id)
                                  .where(BrandSpaceRow.parent_id == space_id)).all())

    @staticmethod
    def _record_state(s: Session, space_id: str, source_type: str,
                      source_ref: str) -> tuple[int, str] | None:
        """(version, op) of the newest stored version of a record, or None."""
        row = s.scalars(
            select(RawInputRow).where(RawInputRow.brand_id == space_id,
                                      RawInputRow.source_type == source_type,
                                      RawInputRow.source_ref == source_ref)
            .order_by(RawInputRow.created_at.desc()).limit(1)
        ).first()
        if row is None:
            return None
        rec = (row.meta or {}).get("record") or {}
        return int(rec.get("version", 0)), str((row.meta or {}).get("op", "upsert"))

    def record_state(self, space_id: str, source_type: str,
                     source_ref: str) -> tuple[int, str] | None:
        with self.sf() as s:
            return self._record_state(s, space_id, source_type, source_ref)

    def apply_record(self, space_id: str, *, source_type: str, source_ref: str, version: int,
                     op: str, content: str, author: str, occurred_at: datetime | None,
                     meta: dict, claims: list[NewClaim]) -> str:
        """Store one record version and replace the record's accepted claims, in one
        transaction, serialised per record. Returns "applied", "duplicate" or "stale".

        Ordering is by version: an older version is stale; the same version is a duplicate,
        except that a delete wins a tie with an upsert (a record is deleted at its last
        version)."""
        with self.sf.begin() as s:
            s.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
                      {"k": f"{space_id}|{source_ref}"})
            state = self._record_state(s, space_id, source_type, source_ref)
            if state is not None:
                have, have_op = state
                if version < have:
                    return "stale"
                if version == have:
                    if op == have_op:
                        return "duplicate"
                    if op == "upsert":  # the record was already deleted at this version
                        return "stale"
            raw = RawInputRow(
                id=uuid.uuid4(), brand_id=space_id, content=content, source_type=source_type,
                author=author[:255], source_ref=source_ref, occurred_at=occurred_at,
                meta=meta, created_at=_now(), processed_at=_now(),
            )
            s.add(raw)
            s.flush()
            old = s.scalars(
                select(ClaimRow.id)
                .join(ClaimEvidenceRow, ClaimEvidenceRow.claim_id == ClaimRow.id)
                .join(RawInputRow, RawInputRow.id == ClaimEvidenceRow.raw_input_id)
                .where(ClaimRow.brand_id == space_id, ClaimRow.status == "accepted",
                       RawInputRow.source_type == source_type,
                       RawInputRow.source_ref == source_ref)
                .distinct()
            ).all()
            if old:
                s.execute(update(ClaimRow).where(ClaimRow.id.in_(old))
                          .values(status="superseded", updated_at=_now()))
            for c in claims:
                now = _now()
                row = ClaimRow(
                    id=uuid.uuid4(), brand_id=space_id, text=c.text, section=c.section,
                    kind=c.kind, status=c.status, authority=c.authority,
                    confidence=c.confidence, embedding=c.embedding,
                    embed_model=self.embed_model if c.embedding is not None else None,
                    created_at=now, updated_at=now,
                )
                s.add(row)
                s.flush()
                s.add(ClaimEvidenceRow(claim_id=row.id, raw_input_id=raw.id, excerpt=c.excerpt))
        return "applied"

    def supersede_space(self, space_id: str) -> int:
        """Retire every accepted claim in a space (a brand removed from a business)."""
        with self.sf.begin() as s:
            res = s.execute(update(ClaimRow)
                            .where(ClaimRow.brand_id == space_id,
                                   ClaimRow.status == "accepted")
                            .values(status="superseded", updated_at=_now()))
            return res.rowcount or 0

    def delete_spaces(self, space_ids: Sequence[str]) -> int:
        """Remove spaces and everything stored in them. Not reversible."""
        ids = list(space_ids)
        if not ids:
            return 0
        with self.sf.begin() as s:
            claim_ids = select(ClaimRow.id).where(ClaimRow.brand_id.in_(ids))
            s.execute(delete(ProposalRow).where(ProposalRow.brand_id.in_(ids)))
            s.execute(delete(ClaimEvidenceRow).where(ClaimEvidenceRow.claim_id.in_(claim_ids)))
            s.execute(update(ClaimRow).where(ClaimRow.brand_id.in_(ids))
                      .values(supersedes_id=None))
            s.execute(delete(ClaimRow).where(ClaimRow.brand_id.in_(ids)))
            s.execute(delete(RawInputRow).where(RawInputRow.brand_id.in_(ids)))
            s.execute(delete(PersonRow).where(PersonRow.space_id.in_(ids)))
            s.execute(delete(TeamEventRow).where(TeamEventRow.space_id.in_(ids)))
            s.execute(update(BrandSpaceRow).where(BrandSpaceRow.brand_id.in_(ids))
                      .values(parent_id=None))
            res = s.execute(delete(BrandSpaceRow).where(BrandSpaceRow.brand_id.in_(ids)))
            return res.rowcount or 0

    def search_scope(self, space_ids: Sequence[str], query_vec: list[float], *,
                     source_types: Sequence[str], k: int) -> list[tuple[Claim, dict]]:
        """Accepted claims across spaces whose evidence comes from `source_types`, nearest
        first, each with its source raw input (author, at, source_type, meta)."""
        with self.sf() as s:
            dist = ClaimRow.embedding.cosine_distance(query_vec)
            # App-record and chat claims each have exactly one source raw input.
            rows = s.execute(
                select(ClaimRow, RawInputRow, dist.label("dist"))
                .join(ClaimEvidenceRow, ClaimEvidenceRow.claim_id == ClaimRow.id)
                .join(RawInputRow, RawInputRow.id == ClaimEvidenceRow.raw_input_id)
                .where(ClaimRow.brand_id.in_(list(space_ids)),
                       ClaimRow.status == "accepted",
                       ClaimRow.embedding.is_not(None),
                       RawInputRow.source_type.in_(list(source_types)),
                       or_(RawInputRow.meta.is_(None),
                           RawInputRow.meta["role"].astext.is_distinct_from("guest")))
                .order_by(dist).limit(k)
            ).all()
            ev = self._evidence(s, [r.ClaimRow.id for r in rows])
            out = []
            for r in rows:
                c = claim_from_row(r.ClaimRow, ev.get(r.ClaimRow.id, []))
                c.score = 1.0 - float(r.dist)
                raw = r.RawInputRow
                out.append((c, {"author": raw.author, "at": raw.occurred_at or raw.created_at,
                                "source_type": raw.source_type, "meta": raw.meta or {}}))
            return out
