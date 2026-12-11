# Confirmed worker evaluation definitions, 2026-12-11

Version: `worker-metric-definitions/2`. Confirmation source: the user in the
Codex chat continuing the Notion worker investigation. The exact decisions and
archive identities are retained in `decisions.json`.

- Return rate is an **event-month** ratio: merchandise units received in UTC
  during that month (`returns.received_at`) divided by units sold on
  non-cancelled orders placed in the same UTC month (`orders.placed_at`). Returns
  from earlier orders still belong to their receipt month. A refund is money,
  not a merchandise return. Exclude test accounts on both sides. Preserve the
  existing line-level migrated-copy treatment; this decision does not revise it.
- With positive sold units and no return events, the return rate is **0**.
  Without a sales denominator, or with a zero denominator, it is **NULL**.
  An observed but unknown return quantity also stays NULL. These are different
  from a measured zero and must not be hidden by numeric tolerance or scaling.
- A monthly 90-day cancellation ratio is grouped by subscription **start**
  month. A month with subscriptions but none cancelled within 90 days has rate
  **0**. A month with no starting subscriptions has rate **NULL**. Keep the
  existing strict `< started_at + INTERVAL 90 DAY` event definition.
- A test-accounts-only order count changes only the account filter. It still
  excludes cancelled orders, compares statuses case-insensitively, and preserves
  the existing exclusion of migrated copies. The retained 2025 Driftwood data
  has **310** such orders; **338** includes cancelled orders and is not accepted.
  This requested meaning does not by itself grant permission to override a gate.

The archived L4-02 and P-04 oracles already used the now-confirmed event-month
and non-cancelled definitions; do not change their historical numbers merely to
create a score improvement. The revised SQL adds explicit calendar rows so an
empty month is visible as NULL. New synthetic counterexamples distinguish this
from zero; the supplied archive has observations in every tested month.

L4-04 remains undefined without category-level money-allocation rules. L4-06
remains undefined without a confirmed cross-system cohort and identity treatment.
Neither is added to the answer-score denominator by this revision.
