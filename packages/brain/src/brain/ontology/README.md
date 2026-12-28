# Brain ontology (v0 draft)

How the brain knows what a business is made of. Draft from 2026-12-27; nothing reads these files yet.

## Layers
- `core.yaml` is fixed and shared by every business: Parties exchange Offerings through Agreements, settled by Events (Payment, Refund, Void), backed by Commitments. Generic code targets core types only.
- `packs/*.yaml` hold domain types. Each one **extends** a core type:
  - `commerce`: DTC brands on Shopify. The Customer is at the center.
  - `restaurant`: Clover restaurants. Menu item and time are at the center; guests are mostly anonymous.
- **Per-business extensions** are learned at onboarding from Shopify metafields and metaobjects, Clover categories and modifiers, and chat. Each one must extend a core or pack type, and the owner confirms it.
- `mappings/*.yaml` map source-system fields to ontology types. They are re-runnable over the raw event log.

## Rules
1. Systems of record stay the truth for transactions. The brain stores **pointers** (`entity_refs`), not copies, and reads numbers live.
2. Money is integer cents plus currency. Times are stored in UTC and interpreted with the workspace timezone and business-day cutoff.
3. **Terms** (net_sales, active_customer, ...) are computable definitions. The brain quotes a term as fact only after the owner confirms it.
4. Link types come from a closed list. The LLM may propose a new type, link or term; it never creates one silently.
5. The owner approves schema changes. Instance data flows in without approval.

## Next
- Tables: object_types, link_types, terms, mappings, entities, entity_refs, edges, merge_log (migration b0003).
- Loader: YAML seeds into those tables per workspace.
- Connectors: Clover (sandbox, then pilot), then Shopify. Each has introspect, backfill, poll and map.
- First output: the restaurant daily flash report over WhatsApp.
