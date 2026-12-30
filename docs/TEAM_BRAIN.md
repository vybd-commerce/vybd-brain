# Team brain: WhatsApp bot contract (brain side)

The full contract lives in preppr: `docs/team-brain.md` on branch `feat/whatsapp-groups`. This page covers how the brain implements it, and the changes we are asking preppr for.

## Endpoint
`POST /v1/team/events`. Turned on by setting `TEAM_BRAIN_SECRET` (the same value preppr uses). Without it, the endpoint returns 404.

Set preppr's `TEAM_BRAIN_URL` to `https://<brain host>/v1/team/events`.

## What the brain does
| Event | Stored | Response |
|---|---|---|
| bad signature, or timestamp more than 5 min off | nothing | 401 |
| `message` in a **direct** chat from owner/staff | sorted by an LLM into fact, decision, question or chatter (see below) | fact: 200 "Saved: <sentence>"; decision: 200 "Decision logged: <sentence>"; question: 200, answered like `/ask`; chatter: 202, empty |
| `message` in a group, or from a guest | raw input `chat_message`, unprocessed (the tick extracts claims later); guests' messages are stored already processed, so they never become claims | 202, empty |
| `/remember` | raw input `chat_remember`, plus a `fact` claim exactly as written | 200 "Saved." |
| `/decision` | raw input `chat_decision`, plus a `decision` claim | 200 "Decision logged." |
| `/ask` | raw input `chat_ask` | 200, answered only from this business's claims and the last 14 days of chat |
| `/summary [today\|week\|month\|Nd]` | nothing new | 200, an LLM summary of the window (default: 7 days) |
| `business_created` | space (kind `business`, with the name), owner added to `people` | 200, welcome |
| `member_joined` / `member_left` | `people` row added, or closed with `valid_to` | 204 |
| any command from a `guest` | nothing saved | 200 "Only team members can use the team brain." |

- **Idempotency:** the `brain.team_events` table is keyed by event `id`. A repeat returns the stored answer. If an attempt is still running, the repeat gets 503 so the bot retries. A failed attempt is forgotten and returns 503, so the bot's retry processes it again.
- **Time budget:** answers get 45 s. Past that, the brain replies "That took me too long…", because the bot's limit is 60 s.
- **Isolation:** every read is filtered by `business`. Prompts wrap people's text as data.

## Plain one-to-one messages
People text the bot normally; slash commands still work as shortcuts.
- Acknowledgements ("ok", "thanks", emoji only) skip the LLM and are kept as chatter.
- Fact or decision needs confidence ≥ 0.75. The claim is the classifier's one-sentence restatement, which is echoed back so a misread shows at once; the raw input keeps the person's own words. Stored as `chat_remember` / `chat_decision` with `meta.auto`.
- Question needs confidence ≥ 0.5. Any message ending in `?` that isn't a sure save is also answered.
- Anything else, or a classifier failure, is chatter: kept as `chat_message`, no reply. A wrong save is worse than a missed one.
- Group messages are never classified; groups answer `@mentions`, which the bot sends as `/ask`.

## Requests to preppr (open)
1. **Push endpoint:** `POST <BOT_URL>/team/notify`, signed the same way as events. Body:
   `{id, business, chat?: {type,id} | "owners", text, template?: {name, params}}`
   - The bot sends `text` if the chat is inside the 24-hour window. Otherwise it sends the approved `template` (WhatsApp utility template, e.g. "Your daily report is ready, reply to see it").
   - Needed for the daily flash report and overdue-promise nudges.
2. **`member_left` when an owner removes someone:** please also send the removed person's `phone` / `userId`. Today the brain only gets their name, and it matches on name only when exactly one active member has that name.

# STUB: `/summary today` means the last 24 hours, not the business day. It needs the workspace timezone (ontology `workspace.time`).
