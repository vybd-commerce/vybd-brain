"""App -> brain memory layer: /v1/memory/* (CONTRACT.md)."""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from brain import memory
from brain.providers import FakeEmbedder, ProviderError, embed_dim
from brain.testing import fake_llm
from server.config import Settings
from server.main import create_app
from server.routes.team import sign

SECRET = "memory-test-secret"
SCHEMAS = Path(__file__).resolve().parents[3] / "contract" / "json-schema"


# ---------- pure helpers (no DB) ----------

def test_brief_becomes_one_claim_per_filled_field() -> None:
    conv = memory.convert("brief", memory.parse("brief", {"fields": {
        "oneLiner": "Soy candles for small flats", "competitors": ["Boy Smells", " ", "Diptyque"],
        "goals": "  "}}))
    assert [(d.section, d.text) for d in conv.drafts] == [
        ("one_liner", "One-liner: Soy candles for small flats"),
        ("competitors", "Competitors: Boy Smells, Diptyque"),
    ]


def test_belief_kinds_map_to_claim_kinds() -> None:
    def belief(kind: str, text: str):
        return memory.convert("belief", memory.parse("belief", {"kind": kind, "text": text}))

    rule, voice = belief("rule", "No discounts over 20%"), belief("voice", "Warm, plain")
    assert (rule.drafts[0].kind, rule.drafts[0].section) == ("constraint", "rules")
    assert (voice.drafts[0].kind, voice.drafts[0].section) == ("preference", "voice")


def test_product_lines_carry_exact_prices() -> None:
    conv = memory.convert("product", memory.parse("product", {
        "title": "Oak candle", "handle": "oak", "tags": ["wood"], "currency": "USD",
        "variants": [{"title": "8 oz", "price": "38", "sku": "OAK-8"},
                     {"title": "12 oz", "price": "52.5", "compareAtPrice": "60"}]}))
    assert conv.drafts[1].text == "Oak candle — 8 oz: 38.00 USD, SKU OAK-8"
    assert conv.drafts[2].text == "Oak candle — 12 oz: 52.50 USD (compare at 60.00 USD)"


def test_product_cost_and_stock_are_refused() -> None:
    with pytest.raises(ValueError):
        memory.parse("product", {"title": "x", "handle": "x", "tags": [], "currency": "USD",
                                 "variants": [{"title": "a", "price": "1", "cost": "0.4"}]})
    with pytest.raises(ValueError):
        memory.parse("product", {"title": "x", "handle": "x", "tags": [], "currency": "USD",
                                 "variants": [{"title": "a", "price": "1",
                                               "inventoryQuantity": 4}]})


def test_passages_pack_and_split() -> None:
    assert memory.passages("a\n\nb") == ["a\n\nb"]
    long = ". ".join(["word " * 30] * 20)
    parts = memory.passages(long, limit=400)
    assert all(len(p) <= 400 for p in parts) and len(parts) > 1
    assert memory.passages("x" * 1000, limit=300) == ["x" * 300] * 3 + ["x" * 100]


def test_schemas_match_the_code() -> None:
    """Drift guard: the contract's enums are the ones the code accepts."""
    events = json.loads((SCHEMAS / "record-events.json").read_text())
    defs = events["$defs"]
    record = defs["event"]["properties"]["record"]["properties"]
    assert record["type"]["enum"] == list(memory.RECORD_TYPES)
    assert set(defs["result"]["properties"]["status"]["enum"]) == {
        "applied", "duplicate", "stale", "unknown_space", "rejected"}
    for t, model in memory.DATA_MODELS.items():
        assert set(defs[t]["properties"]) == set(model.model_fields), t
    assert set(defs["brief"]["properties"]["fields"]["properties"]) == set(memory.BRIEF_LABELS)
    read = json.loads((SCHEMAS / "read.json").read_text())
    sources = read["$defs"]["searchRequest"]["properties"]["sources"]
    assert sources["items"]["enum"] == list(memory.SOURCES)


# ---------- endpoint ----------

@pytest.fixture
def mem_client(services) -> TestClient:
    services.settings = Settings(admin_emails=frozenset(), memory_secret=SECRET)
    return TestClient(create_app(services=services))


def call(client: TestClient, method: str, path: str, payload: dict | None = None, *,
         secret: str = SECRET, ts: int | None = None):
    body = json.dumps(payload).encode() if payload is not None else b""
    stamp = str(ts if ts is not None else int(time.time()))
    return client.request(method, path, content=body, headers={
        "Content-Type": "application/json", "X-Vybd-Timestamp": stamp,
        "X-Vybd-Signature": sign(secret, stamp, body)})


@pytest.fixture
def linked(mem_client) -> dict:
    biz, brand = str(uuid.uuid4()), str(uuid.uuid4())
    r = call(mem_client, "PUT", f"/v1/memory/businesses/{biz}",
             {"name": "Acme Candles", "brands": [{"id": brand, "name": "Acme Home"}]})
    assert r.status_code == 200, r.text
    assert r.json() == {"business": biz, "brands": [brand]}
    return {"business": biz, "brand": brand}


def ev(linked: dict, rtype: str, data: dict | None, *, rid: str | None = None,
       version: int = 1, op: str = "upsert", brand: str | None = None) -> dict:
    out = {"id": str(uuid.uuid4()), "business": linked["business"],
           "brand": brand or linked["brand"],
           "record": {"type": rtype, "id": rid or str(uuid.uuid4()), "version": version},
           "op": op, "at": "2026-12-31T10:00:00Z", "author": "Maya (owner)"}
    if data is not None:
        out["data"] = data
    return out


KNOWLEDGE = {"title": "Wholesale terms", "trust": "internal",
             "text": "Wholesale is 50% of retail, net 30. Minimum order is 24 units."}


def send(client, *events):
    r = call(client, "POST", "/v1/memory/events", {"events": list(events)})
    assert r.status_code == 200, r.text
    return [x["status"] for x in r.json()["results"]]


def search(client, linked, query, **kw):
    r = call(client, "POST", "/v1/memory/search",
             {"business": linked["business"], "query": query, "audience": "team", **kw})
    assert r.status_code == 200, r.text
    return r.json()["results"]


def test_off_without_secret(client) -> None:
    r = call(client, "POST", "/v1/memory/events", {"events": []})
    assert r.status_code == 404


def test_bad_signature_and_old_timestamp(mem_client, linked) -> None:
    e = ev(linked, "knowledge", KNOWLEDGE)
    assert call(mem_client, "POST", "/v1/memory/events", {"events": [e]},
                secret="wrong").status_code == 401
    assert call(mem_client, "POST", "/v1/memory/events", {"events": [e]},
                ts=int(time.time()) - 301).status_code == 401
    assert search(mem_client, linked, "wholesale") == []


def test_knowledge_round_trip_with_source(mem_client, linked) -> None:
    rid = str(uuid.uuid4())
    assert send(mem_client, ev(linked, "knowledge", KNOWLEDGE, rid=rid)) == ["applied"]
    hits = search(mem_client, linked, KNOWLEDGE["text"])
    assert hits[0]["text"] == KNOWLEDGE["text"]
    assert hits[0]["source"] == {"kind": "record", "type": "knowledge", "id": rid,
                                 "version": 1, "title": "Wholesale terms"}


def test_versions_replace_and_order(mem_client, linked) -> None:
    rid = str(uuid.uuid4())
    v2 = {**KNOWLEDGE, "text": "Wholesale is 45% of retail, net 15."}
    e1 = ev(linked, "knowledge", KNOWLEDGE, rid=rid, version=1)
    e2 = ev(linked, "knowledge", v2, rid=rid, version=2)
    assert send(mem_client, e2) == ["applied"]
    assert send(mem_client, e1) == ["stale"]          # out of order: older loses
    assert send(mem_client, e2) == ["duplicate"]      # retry of the same event
    again = {**e2, "id": str(uuid.uuid4())}           # backfill: new id, same version
    assert send(mem_client, again) == ["duplicate"]
    texts = [h["text"] for h in search(mem_client, linked, "wholesale", k=50)]
    assert texts == [v2["text"]]


def test_delete_retires_claims_and_wins_a_tie(mem_client, linked) -> None:
    rid = str(uuid.uuid4())
    up = ev(linked, "knowledge", KNOWLEDGE, rid=rid, version=3)
    assert send(mem_client, up) == ["applied"]
    gone = ev(linked, "knowledge", None, rid=rid, version=3, op="delete")
    assert send(mem_client, gone) == ["applied"]
    assert search(mem_client, linked, "wholesale") == []
    assert send(mem_client, {**up, "id": str(uuid.uuid4())}) == ["stale"]
    assert send(mem_client, ev(linked, "knowledge", KNOWLEDGE, rid=rid, version=4)) == ["applied"]
    assert len(search(mem_client, linked, "wholesale")) == 1


def test_rejections_are_per_event(mem_client, linked) -> None:
    ok = ev(linked, "belief", {"kind": "rule", "text": "Never discount over 20%"})
    cost = ev(linked, "product", {"title": "x", "handle": "x", "tags": [], "currency": "USD",
                                  "variants": [{"title": "a", "price": "1", "cost": "0.2"}]})
    unknown_type = ev(linked, "supplier", {"name": "x"})
    delete_with_data = ev(linked, "belief", {"kind": "rule", "text": "x"}, op="delete")
    upsert_without = ev(linked, "belief", None)
    r = call(mem_client, "POST", "/v1/memory/events", {"events": [
        ok, cost, unknown_type, delete_with_data, upsert_without, {"id": "nope"}]})
    res = r.json()["results"]
    assert [x["status"] for x in res] == ["applied"] + ["rejected"] * 5
    assert "cost" in res[1]["error"]
    assert res[5]["id"] == "nope"


def test_unknown_space(mem_client, linked) -> None:
    stranger = ev(linked, "belief", {"kind": "rule", "text": "x"}, brand=str(uuid.uuid4()))
    other_biz = {**ev(linked, "belief", {"kind": "rule", "text": "x"}),
                 "business": str(uuid.uuid4())}
    assert send(mem_client, stranger, other_biz) == ["unknown_space", "unknown_space"]


def test_batch_limits(mem_client, linked) -> None:
    many = [ev(linked, "belief", {"kind": "rule", "text": "x"}) for _ in range(101)]
    assert call(mem_client, "POST", "/v1/memory/events", {"events": many}).status_code == 413
    assert call(mem_client, "POST", "/v1/memory/events", {"events": []}).status_code == 400


def test_brand_of_another_business_conflicts(mem_client, linked) -> None:
    r = call(mem_client, "PUT", f"/v1/memory/businesses/{uuid.uuid4()}",
             {"name": "Other", "brands": [{"id": linked["brand"], "name": "Taken"}]})
    assert r.status_code == 409


def test_search_scope_brand_vs_business(mem_client, linked) -> None:
    second = str(uuid.uuid4())
    call(mem_client, "PUT", f"/v1/memory/businesses/{linked['business']}",
         {"name": "Acme Candles", "brands": [{"id": second, "name": "Acme Kids"}]})
    send(mem_client, ev(linked, "knowledge", KNOWLEDGE),
         ev(linked, "knowledge", {**KNOWLEDGE, "text": "Kids line ships in March."},
            brand=second))
    everything = {h["text"] for h in search(mem_client, linked, "x", k=50)}
    assert {KNOWLEDGE["text"], "Kids line ships in March."} <= everything
    one = {h["text"] for h in search(mem_client, linked, "x", k=50, brand=linked["brand"])}
    assert "Kids line ships in March." not in one and KNOWLEDGE["text"] in one
    r = call(mem_client, "POST", "/v1/memory/search",
             {"business": str(uuid.uuid4()), "query": "x", "audience": "team"})
    assert r.status_code == 404


def test_search_includes_team_chat_on_the_business(mem_client, services, linked) -> None:
    services.brain.remember(linked["business"], "Supplier invoices are paid on Fridays",
                            kind="decision", author="Ravi (+12015550155)", source_ref="m1",
                            occurred_at=None, meta={"role": "staff"})
    hits = search(mem_client, linked, "Supplier invoices are paid on Fridays",
                  brand=linked["brand"])
    assert hits[0]["source"]["kind"] == "team_chat"
    assert search(mem_client, linked, "Supplier invoices", sources=["records"]) == []


def test_ask_answers_from_memory_with_sources(services, linked) -> None:
    seen = {}

    def answer(system: str, user: str) -> str:
        seen["user"] = user
        return "Wholesale is 50% of retail, net 30."

    services.brain.llm = fake_llm()
    services.brain.llm.text_handler = answer
    services.settings = Settings(admin_emails=frozenset(), memory_secret=SECRET)
    client = TestClient(create_app(services=services))
    send(client, ev(linked, "knowledge", {**KNOWLEDGE, "checkBy": "2020-01-01"}))
    r = call(client, "POST", "/v1/memory/ask", {"business": linked["business"],
                                                 "question": "wholesale terms?",
                                                 "audience": "team"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["answer"] == "Wholesale is 50% of retail, net 30."
    assert body["sources"][0]["title"] == "Wholesale terms"
    assert "(may be out of date)" in seen["user"]


def test_ask_with_nothing_known_skips_the_model(mem_client, linked) -> None:
    r = call(mem_client, "POST", "/v1/memory/ask", {"business": linked["business"],
                                                     "question": "anything?",
                                                     "audience": "team"})
    assert r.json() == {"answer": memory.NOTHING_KNOWN, "sources": []}


def test_embedding_outage_is_503_and_retry_applies(services, linked) -> None:
    class Down(FakeEmbedder):
        def embed(self, texts):
            raise ProviderError("down")

    good = services.brain.embedder
    services.brain.embedder = Down(dim=embed_dim())
    services.settings = Settings(admin_emails=frozenset(), memory_secret=SECRET)
    client = TestClient(create_app(services=services))
    e = ev(linked, "knowledge", KNOWLEDGE)
    r = call(client, "POST", "/v1/memory/events", {"events": [e]})
    assert r.status_code == 503
    services.brain.embedder = good
    assert send(client, e) == ["applied"]


def test_remove_brand_and_delete_business(mem_client, services, linked) -> None:
    send(mem_client, ev(linked, "knowledge", KNOWLEDGE))
    assert call(mem_client, "DELETE", f"/v1/memory/brands/{linked['brand']}").status_code == 204
    assert search(mem_client, linked, "wholesale") == []
    assert call(mem_client, "DELETE",
                f"/v1/memory/businesses/{linked['business']}").status_code == 204
    assert services.brain.store.space(linked["business"]) is None
    assert services.brain.store.space(linked["brand"]) is None
    assert call(mem_client, "DELETE",
                f"/v1/memory/businesses/{linked['business']}").status_code == 404
