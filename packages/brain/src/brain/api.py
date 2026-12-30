"""BrandBrain — the only interface the rest of the system uses (spec §5)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy.orm import Session, sessionmaker

from brain import curator, team
from brain.brief import build_brief
from brain.providers import Embedder, LLMProvider, ProviderError
from brain.retrieval import Retriever
from brain.store import NewClaim, Store
from brain.types import (
    CLAIM_KINDS,
    USER_SOURCE_TYPES,
    BriefView,
    Claim,
    IngestResult,
    Proposal,
)

DEFAULT_STATUSES = ("accepted",)

log = logging.getLogger("brain")


class BrandBrain:
    def __init__(self, session_factory: sessionmaker[Session], llm: LLMProvider,
                 embedder: Embedder):
        self.llm = llm
        self.embedder = embedder
        self.store = Store(session_factory, embed_model=embedder.model)
        self.retriever = Retriever(self.store, embedder)

    # --- tenancy ---
    def create_brand_space(self, brand_id: str) -> None:
        self.store.create_brand_space(brand_id)

    # --- ingestion ---
    def ingest(self, brand_id: str, content: str, *, source_type: str, author: str,
               section_hint: str | None = None, source_ref: str | None = None) -> IngestResult:
        """Store raw input, run the curator, return claims created.

        User-authored sources (challenge_answer, note, import) become `accepted` claims.
        Run output must go through propose(), never ingest().
        Re-answering a challenge (source_type=challenge_answer + same source_ref) supersedes the
        claims from the earlier answer to that challenge.
        """
        if source_type not in USER_SOURCE_TYPES:
            raise ValueError(
                f"source_type {source_type!r} cannot write claims directly; "
                f"allowed: {sorted(USER_SOURCE_TYPES)} (run output must use propose())"
            )
        if not content.strip():
            raise ValueError("content is empty")

        raw_id = self.store.add_raw_input(
            brand_id, content=content, source_type=source_type, author=author,
            section_hint=section_hint, source_ref=source_ref,
        )
        # LLM + embedding calls happen outside any DB transaction.
        extracted, llm_result = curator.extract(self.llm, content, section_hint)
        vectors = self.embedder.embed([c.text for c in extracted])
        new = [
            NewClaim(
                text=c.text, section=c.section, kind=c.kind, confidence=c.confidence,
                excerpt=c.excerpt or content.strip()[:500], embedding=v, authority="user",
            )
            for c, v in zip(extracted, vectors, strict=True)
        ]
        supersede = (
            (source_type, source_ref)
            if source_type == "challenge_answer" and source_ref
            else None
        )
        claims, superseded = self.store.commit_claims(
            brand_id, raw_id, new, supersede_origin=supersede
        )
        return IngestResult(
            raw_input_id=raw_id, claims=claims, superseded_claim_ids=superseded,
            model=llm_result.model, input_tokens=llm_result.input_tokens,
            output_tokens=llm_result.output_tokens,
        )

    def set_section(self, brand_id: str, section: str, values: list[str], *, author: str,
                    source_ref: str | None = None) -> IngestResult:
        """Replace a section's accepted claims with `values`, one claim each, as written.

        No curator call: the caller already holds structured fields (the vybd-agent brief).
        Only embeddings are computed. Empty `values` clears the section.
        """
        values = [v.strip() for v in values if v and v.strip()]
        content = "\n".join(values) or f"(cleared {section})"
        raw_id = self.store.add_raw_input(
            brand_id, content=content, source_type="import", author=author,
            section_hint=section, source_ref=source_ref,
        )
        vectors = self.embedder.embed(values) if values else []
        new = [
            NewClaim(text=v, section=section, kind="fact", confidence=1.0, excerpt=v[:500],
                     embedding=vec, authority="user")
            for v, vec in zip(values, vectors, strict=True)
        ]
        claims, superseded = self.store.commit_claims(
            brand_id, raw_id, new, supersede_section=section
        )
        return IngestResult(raw_input_id=raw_id, claims=claims, superseded_claim_ids=superseded)

    # --- reading ---
    def brief(self, brand_id: str) -> BriefView:
        return build_brief(brand_id, self.store.claims(brand_id))

    def search(self, brand_id: str, query: str, *, sections: list[str] | None = None,
               statuses: list[str] | None = None, k: int = 10) -> list[Claim]:
        return self.retriever.search(
            brand_id, query, sections=sections, statuses=list(statuses or DEFAULT_STATUSES), k=k
        )

    def context_pack(self, brand_id: str, purpose: str, max_tokens: int = 4000) -> str:
        return self.retriever.context_pack(brand_id, purpose, max_tokens)

    # --- proposals ---
    def propose(self, brand_id: str, text: str, *, section: str, kind: str, rationale: str,
                origin: str, origin_ref: str | None = None) -> Proposal:
        if kind not in CLAIM_KINDS:
            raise ValueError(f"kind must be one of {CLAIM_KINDS}")
        if not text.strip():
            raise ValueError("proposal text is empty")
        return self.store.add_proposal(
            brand_id, text=text.strip(), section=curator.normalize_section(section, None),
            kind=kind, rationale=rationale, origin=origin, origin_ref=origin_ref,
        )

    def list_proposals(self, brand_id: str, status: str | None = "pending") -> list[Proposal]:
        """status=None lists all."""
        return self.store.proposals(brand_id, status)

    def accept_proposal(self, brand_id: str, proposal_id: str, by: str) -> Claim:
        p = self.store.get_pending_proposal(brand_id, proposal_id)
        [vec] = self.embedder.embed([p.text])
        return self.store.decide_proposal(
            brand_id, proposal_id, status="accepted", by=by, note=None,
            raw_input={"source_type": "proposal_accept", "source_ref": proposal_id,
                       "author": by, "section_hint": p.section, "content": p.text},
            claim=NewClaim(text=p.text, section=p.section, kind=p.kind, confidence=1.0,
                           excerpt=p.text, embedding=vec, authority="user_approved"),
        )

    def reject_proposal(self, brand_id: str, proposal_id: str, by: str, reason: str) -> None:
        """Rejection reason is stored as an accepted `decision` claim so it isn't re-proposed."""
        p = self.store.get_pending_proposal(brand_id, proposal_id)
        reason = reason.strip() or "no reason given"
        text = f'Rejected suggestion "{p.text}". Reason: {reason}'
        [vec] = self.embedder.embed([text])
        self.store.decide_proposal(
            brand_id, proposal_id, status="rejected", by=by, note=reason,
            raw_input={"source_type": "proposal_reject", "source_ref": proposal_id,
                       "author": by, "section_hint": p.section, "content": reason},
            claim=NewClaim(text=text, section=p.section, kind="decision", confidence=1.0,
                           excerpt=reason, embedding=vec, authority="user"),
        )

    # --- business (team chat) memory ---
    def ensure_space(self, space_id: str, *, kind: str = "business",
                     name: str | None = None) -> None:
        self.store.ensure_space(space_id, kind=kind, name=name)

    def begin_event(self, event_id: str, *, space_id: str, kind: str, command: str | None):
        return self.store.begin_event(event_id, space_id=space_id, kind=kind, command=command)

    def finish_event(self, event_id: str, status: int, response: dict | None) -> None:
        self.store.finish_event(event_id, status, response)

    def drop_event(self, event_id: str) -> None:
        self.store.drop_event(event_id)

    def record_chat(self, space_id: str, content: str, *, source_type: str, author: str,
                    source_ref: str | None, occurred_at: datetime | None, meta: dict,
                    processed: bool = False) -> str:
        """Store a chat input as raw input. Plain messages stay unprocessed until the
        background curator runs; commands and guests' messages are stored processed."""
        if source_type not in team.CHAT_SOURCE_TYPES:
            raise ValueError(f"source_type must be one of {team.CHAT_SOURCE_TYPES}")
        raw_id, _ = self.store.add_chat_input(
            space_id, source_type=source_type, source_ref=source_ref, content=content,
            author=author, occurred_at=occurred_at, meta=meta, processed=processed,
        )
        return raw_id

    def classify_chat(self, text: str) -> team.Intent:
        """Sort a plain one-to-one message: fact, decision, question or chatter.
        Provider trouble or an unsure answer means chatter (store it, say nothing)."""
        if team.is_chatter(text):
            return team.CHATTER
        try:
            result = self.llm.complete_structured(
                team.INTENT_SYSTEM, team.intent_prompt(text), team.Intent, max_tokens=300)
        except ProviderError:
            log.warning("intent classification failed; treating as chatter", exc_info=True)
            return team.settle(team.CHATTER, text)
        return team.settle(result.value, text)

    def remember(self, space_id: str, text: str, *, kind: str, author: str,
                 source_ref: str | None, occurred_at: datetime | None, meta: dict,
                 claim_text: str | None = None, confidence: float = 1.0) -> Claim:
        """Save a fact or decision (no curator), with its chat source. The claim is `text`
        as written, or `claim_text` (a restatement) when given; the raw input keeps `text`.
        A retry with the same source_ref returns the claim saved the first time."""
        if kind not in ("fact", "decision"):
            raise ValueError("kind must be fact or decision")
        raw_text = text.strip()
        text = (claim_text or "").strip() or raw_text
        if not text:
            raise ValueError("text is empty")
        source_type = "chat_decision" if kind == "decision" else "chat_remember"
        raw_id, existed = self.store.add_chat_input(
            space_id, source_type=source_type, source_ref=source_ref, content=raw_text,
            author=author, occurred_at=occurred_at, meta=meta, processed=False,
        )
        if existed and (claims := self.store.claims_for_raw(raw_id)):
            return claims[0]
        try:
            [vec] = self.embedder.embed([text])
        except ProviderError:
            # Never lose what someone asked us to keep: save it unembedded.
            # STUB: the tick should re-embed claims whose embedding is null.
            log.warning("embedding failed; saving claim without embedding", exc_info=True)
            vec = None
        claims, _ = self.store.commit_claims(space_id, raw_id, [NewClaim(
            text=text, section="decisions" if kind == "decision" else "notes", kind=kind,
            confidence=confidence, excerpt=raw_text[:500], embedding=vec, authority="user",
        )])
        return claims[0]

    def answer(self, space_id: str, question: str, *, now: datetime | None = None,
               recent_days: int = 14) -> str:
        """Answer from this space's memory only: saved claims by relevance, plus recent chat."""
        now = now or datetime.now(UTC)
        try:
            claims = self.search(space_id, question, k=12)
        except ProviderError:
            log.warning("search failed; falling back to newest claims", exc_info=True)
            claims = self.store.claims(space_id)[-12:]
        sources = self.store.raw_sources(
            sorted({e.raw_input_id for c in claims for e in c.evidence}))
        memory = team.memory_lines(claims, sources)
        recent = self.store.chat_inputs(
            space_id, since=now - timedelta(days=recent_days),
            source_types=team.SUMMARY_SOURCE_TYPES, limit=200)
        messages, _ = team.trim_to_budget(team.message_lines(recent), 12_000)
        if not memory and not messages:
            return team.NOTHING_KNOWN
        result = self.llm.complete(team.ANSWER_SYSTEM,
                                   team.answer_prompt(question, memory, messages),
                                   max_tokens=600)
        return result.text.strip() or team.NOTHING_KNOWN

    def summarize(self, space_id: str, period_text: str = "", *,
                  now: datetime | None = None) -> str:
        now = now or datetime.now(UTC)
        since, label = team.summary_window(period_text, now)
        items = self.store.chat_inputs(space_id, since=since,
                                       source_types=team.SUMMARY_SOURCE_TYPES, limit=1000)
        if not items:
            return f"Nothing was said in the team chat in {label}."
        lines, dropped = team.trim_to_budget(team.message_lines(items), 24_000)
        result = self.llm.complete(team.SUMMARY_SYSTEM, team.summary_prompt(label, lines),
                                   max_tokens=900)
        text = result.text.strip()
        if dropped:
            text += f"\n\n_(Covers the latest {len(lines)} of {len(items)} messages.)_"
        return text

    def add_person(self, space_id: str, *, person_key: str, phone: str | None,
                   wa_user_id: str | None, name: str | None, role: str,
                   at: datetime) -> None:
        self.store.upsert_person(space_id, person_key=person_key, phone=phone,
                                 wa_user_id=wa_user_id, name=name, role=role, at=at)

    def remove_person(self, space_id: str, *, at: datetime, person_key: str | None = None,
                      name: str | None = None) -> int:
        return self.store.end_person(space_id, at=at, person_key=person_key, name=name)

    def people(self, space_id: str, *, active_only: bool = True) -> list[dict]:
        return self.store.people(space_id, active_only=active_only)

    def space_name(self, space_id: str) -> str | None:
        return self.store.space_name(space_id)

    def inspect_space(self, space_id: str, *, limit: int = 50) -> dict | None:
        return self.store.inspect_space(space_id, limit=limit)
