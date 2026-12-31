# Vybd Brain

The one brain behind [Vybd](https://www.vybd.ai): the memory layer for every business and brand on Vybd. Formerly `vybd-brand-builder`.

It holds:
- **Business memory:** facts, decisions and questions from the team's chat (the WhatsApp bot in `vybd-commerce/bots` posts to `/v1/team/events`; contract in [docs/TEAM_BRAIN.md](docs/TEAM_BRAIN.md)).
- **Brand knowledge:** claims with evidence, the brief, retrieval, proposals.
- **App records (draft, not built):** the app sends approved brief, beliefs, knowledge and products, and reads business memory back. Contract: [CONTRACT.md](CONTRACT.md).
- **Research runs:** a founder (or their AI agent) completes a guided brand brief, then submits it for a budgeted, checkpointed run that returns a report and evidence-backed changes to the brief.
- **Ontology** drafts for commerce and restaurants (`packages/brain/src/brain/ontology/`, not loaded yet).

Other Vybd services talk to it only over HTTP. Who owns what across repos: see the [org profile](https://github.com/vybd-commerce).

## How it is built

| Package | What it does |
|---|---|
| `packages/brain` | Brand knowledge: claims with evidence, the brief, retrieval, proposals, model providers |
| `packages/server` | FastAPI HTTP API: users, brands, brief challenges, scoring, runs |
| `packages/runner` | Background worker: research phases (understand, market scan, customer insight, opportunities, focus plan, report), budget and checkpoints |
| `packages/cli` | `vybd`, a thin HTTP client designed to be driven by an AI agent (`--json`, `next_actions`) |
| `content/` | Brief questions and agent instructions as YAML |

Models are any OpenAI-compatible provider (OpenRouter by default). Postgres with pgvector stores claims and embeddings.

## Run it

```bash
uv sync
cp .env.example .env   # set LLM_API_KEY for real model calls
make dev               # Postgres + pgvector, migrations, API on :8000, worker
make test              # uses fake providers; no keys needed
make e2e-fake          # scripted founder run end to end
```

`make help` lists every command. `CLAUDE.md` explains how to drive the CLI from a coding agent.

## Status

Early. Web search uses Tavily when `SEARCH_PROVIDER=tavily` and a fake provider otherwise. See `docs/BACKLOG.md`.

## Contributing

Read the [contributing guide](https://github.com/vybd-commerce/.github/blob/main/CONTRIBUTING.md). Report security problems privately as described in [SECURITY.md](https://github.com/vybd-commerce/.github/blob/main/SECURITY.md).

## Licence

[Apache-2.0](LICENSE). The licence does not cover the Vybd name or logo.
