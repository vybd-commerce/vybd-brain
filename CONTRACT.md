# vybd ⇄ vybd-brain contract: memory layer (v1, draft)

TL;DR: The brain is the memory of each business. The app (`vybd-commerce/vybd`) keeps owning brand records: the brief, beliefs, knowledge and products, plus who may change them and the approvals. When an approved record changes, the app sends the new version to the brain as a signed **record event**. The brain turns each record into claims it can search, next to what the team said over WhatsApp. The app reads business memory back with **search** and **ask**. Neither service reads the other's database.

The two services agree on this file and nothing else. Change it by PR, with a reviewer from each side. The JSON Schemas in `contract/json-schema/` are the source of truth for the bodies; the app keeps a copy and a contract test.

Status: **v1, brain side built** (`packages/server/src/server/routes/memory.py`). Decided 2026-12-31: the app pushes; models are OpenRouter `:free` for now and swappable by setting (§9).

## 1. Who owns what

| Concept | Owner | The other side keeps |
| --- | --- | --- |
| Users, sign-in, members, roles | app | nothing (the brain never sees users; `author` is display text) |
| Business, brands | app | a **space** per business, with a child space per brand (ids are the app's UUIDs) |
| Brief, beliefs, knowledge, products, and their approvals | app | claims derived from the latest version of each record, read-only |
| Team chat memory (WhatsApp facts, decisions, chat) | brain | nothing; the app asks for it with search and ask |
| Embeddings, claims, retrieval, answers | brain | nothing |

The brain never changes an app record. Something the brain learns that should become a record (for example, a decision made on WhatsApp that changes the price) is a proposal for the app to approve; that is v2 (§10).

## 2. Spaces

- **Business space** id = the app's `businesses.id`. The app stores it in `businesses.brain_space_id` once linked.
- **Brand space** id = the app's `brands.id`, with the business space as parent.
- The WhatsApp team brain writes to the business space. It uses the same id once the bots read their directory from the app (bots#1). Until then, bot spaces and app spaces are separate.
- `PUT /v1/memory/businesses/{business}` creates or renames the business space and its brand spaces. Record events for an unknown business or brand return `unknown_space` (§4.3), so the app links first.

## 3. Auth

Same scheme as `/v1/team/events`, with its own secret, `MEMORY_SECRET`, set on both sides:

```
x-vybd-timestamp: <unix seconds>
x-vybd-signature: sha256=<hex hmac-sha256(MEMORY_SECRET, timestamp + "." + raw body)>
```

- A timestamp more than 300 s off, or a bad signature: 401, nothing stored.
- Without `MEMORY_SECRET` set, every `/v1/memory/*` route returns 404.
- Every call is service to service. Reads carry an `audience` (§6) instead of a user, because the app has already decided what the person may see.

## 4. Record events (app → brain)

`POST /v1/memory/events`, body `{ "events": [RecordEvent, …] }`, 1 to 100 events. Schema: `contract/json-schema/record-events.json`.

### 4.1 Event

```jsonc
{
  "id": "2f6c…",                  // UUID, unique per event; the idempotency key
  "business": "<business uuid>",
  "brand": "<brand uuid>",
  "record": { "type": "knowledge", "id": "<record uuid>", "version": 4 },
  "op": "upsert",                 // or "delete"
  "at": "2026-12-31T10:00:00Z",   // when the version was approved
  "author": "Maya (owner)",       // display text only
  "data": { … }                   // upsert only; shape by record type (§4.2)
}
```

When the app sends:
- After the transaction that commits an approved change (brief version, belief version, knowledge version, product version), from an outbox, so a failed send is retried and never lost. At-least-once delivery.
- `delete` when a record is deleted, a belief is turned off (`active: false`), a knowledge item is replaced (`replacedBy` set) or becomes restricted or private, or a product is archived.
- A backfill is the same events, sent for every current record. Safe to repeat.

### 4.2 Data by record type

Only what a teammate in the brand may see goes to the brain. The app never sends:
- knowledge with visibility `restricted` or `private`, or personal memory;
- product `cost` (restricted), or stock levels (they change too often; the app's product records stay the answer for price, SKU and stock);
- drafts, pending requests, or anything not yet approved.

| `record.type` | `data` | How the brain stores it |
| --- | --- | --- |
| `brief` (`record.id` = brand id) | `{ fields: { oneLiner?, customer?, problem?, alternative?, positioning?, competitors?, price?, channels?, goals?, nameDirections?, openQuestions? } }` | One claim per field value, section = field name. Fields left out are cleared. |
| `belief` | `{ kind: "voice" \| "value" \| "rule", text }` | One claim; kind `constraint` for rules, `preference` for voice and values. |
| `knowledge` | `{ title, text, origin?, trust: "external" \| "internal" \| "trusted", checkBy? }` | Text split into passages, one claim each, section `knowledge`, titled with `title`. `checkBy` past today marks it possibly out of date. |
| `product` | `{ title, handle, description, productType?, tags[], currency, variants: [{ title, sku?, price, compareAtPrice? }] }` | One claim for the product, one per variant price line, section `products`. |

### 4.3 Response

200 with one result per event, in order:

```json
{ "results": [ { "id": "2f6c…", "status": "applied" } ] }
```

| `status` | Meaning | App does |
| --- | --- | --- |
| `applied` | Claims for this record now match this version | mark sent |
| `duplicate` | The brain already has this version of this record (a retry, or a backfill with a new event id) | mark sent |
| `stale` | The brain already has a newer version of this record | mark sent |
| `unknown_space` | Business or brand not linked (§2) | link, then resend |
| `rejected` | Body didn't fit the schema for its type; `error` says why | log, don't retry |

Any 5xx or timeout: retry the whole batch with backoff. Ordering is by `record.version`, so retries and out-of-order delivery are safe. A delete carries the record's last version and wins a tie with an upsert of that version; a record that comes back (a belief turned on again) is a new, higher version.

### 4.4 Rules the brain keeps

- Each record's claims are replaced as a unit: an upsert supersedes every claim from the previous version of the same `(brand, record.type, record.id)`; a delete supersedes them with nothing in their place. History stays (status `superseded`).
- App records go in as written: no LLM call at ingest, only embeddings. Claims get authority `app_record` and status `accepted`.
- Each claim keeps its source: `record.type`, `record.id`, `record.version`, so answers can name the record they came from.

## 5. Linking a business

`PUT /v1/memory/businesses/{business}`

```json
{ "name": "Acme Candles", "brands": [ { "id": "<brand uuid>", "name": "Acme Home" } ] }
```

Creates or renames the business space and each brand space. A brand id already linked to another business, or an id used as a business, is 409 `conflict`. Brands left out are not removed; a removed brand is `DELETE /v1/memory/brands/{brand}`, which supersedes all its claims. 200 `{ "business": "<uuid>", "brands": ["<uuid>", …] }`.

## 6. Reading (app → brain)

`audience` says what the reader may see. In v1 it is always `"team"`: the brain only holds what every member of the brand may see (§4.2), plus team chat, which every member of the business may see. Restricted reads come later, with per-claim visibility.

### 6.1 Search

`POST /v1/memory/search`. Schema: `contract/json-schema/search.json`.

```jsonc
// request
{ "business": "<uuid>", "brand": "<uuid>",   // brand optional: without it, the whole business
  "query": "what did we agree about wholesale pricing?",
  "sources": ["records", "team_chat"],        // optional, default both
  "k": 10, "audience": "team" }
// response
{ "results": [ {
    "text": "Wholesale is 50% of retail, net 30.",
    "kind": "decision", "section": "decisions", "score": 0.82,
    "source": { "kind": "team_chat", "author": "Maya (+1555…)", "at": "2026-12-20T…" }
    // or { "kind": "record", "type": "knowledge", "id": "<uuid>", "version": 4, "title": "Wholesale terms" }
} ] }
```

With a brand, the brand space and its business space are searched. Without one, the business and all its brands.

### 6.2 Ask

`POST /v1/memory/ask`. Same scope fields as search, with `question` instead of `query`.

```json
{ "answer": "Wholesale is 50% of retail, net 30 (decided in the team chat on 20 Dec).",
  "sources": [ { "kind": "team_chat", "author": "Maya", "at": "2026-12-20T…" } ] }
```

The answer is written only from what the search returned. When nothing is known it says so, and `sources` is empty. Price, SKU and stock questions: the brain answers from what it has and says to check the product record.

## 7. Errors

Non-2xx bodies are `{ "error": "<code>", "message": "…" }`: `unauthorized` (401), `not_found` (404, feature off or unknown space on reads), `invalid` (400), `conflict` (409), `too_large` (413, more than 100 events or 1 MB), `unavailable` (503, retry).

## 8. Versioning

- This is v1. Paths stay `/v1/memory/*`. Adding optional fields or new `record.type` values is not breaking: the brain answers `rejected` for a type it doesn't know, and the app ignores result fields it doesn't know.
- Breaking changes get `/v2/memory/*`, and both run until the app has moved.

## 9. Models and business data

- Models are settings, not code: `LLM_MODEL` / `LLM_MODELS` and `EMBED_MODEL` pick them, through OpenRouter today (`brain.providers`, OpenAI-compatible). Changing the model needs no code change and no change on the app side. `ALLOW_PAID_MODELS=true` allows paid models.
- v1 runs on OpenRouter `:free` models (decided 2026-12-31). Free models may log prompts or use them for training, so switch to a paid, no-retention model before outside businesses (not Vybd's own) are linked.
- Changing the embedding model to one with a different size (`EMBED_DIM`) needs a migration and re-embedding every claim. Changing the chat model needs neither.
- `MEMORY_SECRET` is set on both sides and differs from `TEAM_BRAIN_SECRET`.
- Deleting a business in the app deletes its spaces in the brain (`DELETE /v1/memory/businesses/{business}`, which removes raw inputs, claims and embeddings, not only supersedes them).

## 10. Not in v1

- **The brain decides what matters:** v1 stores records as written. Later the brain picks out what is important (links records to team chat, notices contradictions, ranks what to surface) with its curator.
- **Brain → app proposals:** a fact or decision from team chat that should change a record becomes a pending change in the app's approvals. Needs a signed webhook from brain to app.
- **Restricted reads:** per-claim visibility and roles, so owners and admins can ask about restricted knowledge.
- **Files:** knowledge file contents beyond the text the app already extracted.
- **Moving tables:** the app keeps its own tables and search for now. Whether the app's knowledge search moves to the brain is decided after v1 has run.
