# ADR 0016 — Integration style as a named contract, and design signals for the delivery loop

Status: accepted · 2026-12-04 · relates to D002 (markdown specs),
D003/D016 (complexity budgets), D010 (gates), D011 (advisory review),
D013 (delivery audit), D017 (value contract), D019 (domain model), D021

## Context

D019 made `DOMAIN.md` a spec artifact with an `## Integration style`
section, but its template was prose: `(domain events vs synchronous calls,
and why)` and `(what must be strongly consistent vs may be eventual)`.
`domain_status` only checked that the section had one non-placeholder line,
so `- Synchronous calls; order state strongly consistent` passed every gate
while hiding three decisions a reviewer needs: which style (sync, event,
outbox, batch, shared DB, or none), what consistency it buys, and — for async
— what delivery guarantee and dedup key make duplicates safe.

Two second-order effects follow. First, `challenge_decision` asks async
questions only when the decision text already mentions events, queues or
integrations. A decision framed as "orders table + REST endpoints" never
hears the event alternative, so the default shape is CRUD-over-sync by
omission. Second, `review_delivery` checks artifacts but not the shape of
the changed code, so a domain module importing SQLAlchemy, or an event
consumer without an idempotency marker, reaches the delivery auditor with no
deterministic hint.

This ADR records three linked moves: name the integration decision in the
spec, ask the async question of every high-impact decision, and surface three
cheap design smells on changed product code. All three are shallow,
advisory or gate-reusing — no new runtime module, gate, or score.

## Decision

### 1. `DOMAIN.md` integration style is a closed vocabulary

The `## Integration style` section must contain:

```markdown
- Style: sync request/response | async events | outbox | batch | shared DB | none — <reason>
- Consistency: strong | eventual — <what must hold, and where>
- Delivery: <guarantee + dedup>   # async events / outbox only
- Why: <the tradeoff>             # recommended, not gated
```

- `Style` is required and must start with one of the declared values.
  `none` (alias `n/a`) requires a reason after an em dash; the reason lives
  outside parentheses so a template placeholder cannot satisfy it.
- Every non-`none` style requires `Consistency` starting with `strong` or
  `eventual`.
- `async events` and `outbox` additionally require `Delivery` naming a
  guarantee or dedup marker (`at-least-once`, `at-most-once`,
  `exactly-once`, `idempotent`, `dedup`).
- `Why` stays in the template as guidance. The rationale belongs in the
  decision review or ADR; gating prose would reward the longest sentence,
  not the best decision.
- `domain_status` implements these checks, so `G2` refuses `met` and
  turns a previously `met` G2 `stale` through the existing `ship_loop`
  validator. `review_delivery`'s `domain-model-incomplete` finding gains
  the specific problem text for free.

### 2. `challenge_decision` asks the async question of high-impact decisions

For decision types `architecture`, `data`, `persistence` and `api`, the
brief adds three moves (temporal coupling, the async alternative and the
consistency it trades away, idempotency on retry) and a `## Framing check`
section asking whether the decision is a consistency boundary or a table
with a CRUD API, whether an event would remove the temporal coupling, and
where the idempotency key lives. Decisions already typed `events` or
`integration` keep their existing, more specific moves; the cross-type moves
are deduplicated. Verdicts remain advisory (D011); no new required line is
added to `_filled_decision_review`, so existing `DECISION-REVIEW.md` files
do not become stale.

### 3. `review_delivery` emits advisory design signals on changed code

In the delivery phase, each changed product file (tests and exempt paths
excluded) is scanned for three patterns, reported as `concern` findings:

| Code | Pattern | Message |
|---|---|---|
| `arch-domain-infra` | a path under a domain-ish directory imports a framework/ORM/HTTP client | invert the dependency or move the adapter outside |
| `arch-sync-in-transaction` | a transaction construct and a synchronous remote call in the same file | split it or call after commit |
| `arch-event-no-idempotency` | a consumer/handler construct with no idempotency/dedup marker | duplicate delivery can double-apply |

Each message ends with `(heuristic — verify before acting)`. The auditor
re-verifies code; the findings never block. Findings obey the existing
per-code cap (`_MAX_PER_CODE`) and total cap.

## Alternatives considered

- **Leave integration style as prose; judge it in review.** Rejected: D019's
  own lesson is that presence must be checkable or it decays. Prose passed
  every gate for months; a closed vocabulary is a one-line check with a
  stable review vocabulary.
- **Require `Why` as a gate.** Rejected: rationale quality is semantic.
  Gating a reason line produces filler ("because it is simpler") while the
  existing decision review already asks for consequences and alternatives.
- **Add a new `G5` for integration style.** Rejected: the contract belongs to
  DOMAIN.md, whose G2 already validates it. A second gate would duplicate
  evidence and add a loop-state field for no new information.
- **Add async moves only for `events`/`integration` types.** Rejected: that
  is exactly the framing bias this change targets — a decision that never
  says "event" never hears the alternative. Type detection is heuristic, so
  the high-impact net is deliberately wide.
- **Make the audit signals blocking or run them at spec time.** Rejected:
  they are file heuristics with real false positives (pydantic value objects,
  batched calls). Blocking would trade KISS for noise and violate D011/D013's
  advisory review split. Spec-time scanning has no changed code to read.
- **A new "architecture score" or dependency-graph analyzer.** Rejected:
  complexity budget and D018 (lenses, not scores). Three regexes and one
  review question cost a few lines and catch the expensive coupling early.

## Consequences

- New and existing `DOMAIN.md` files are **not** retroactively gated; the
  next G2 mark (or `oh run ship_loop --action=next` staleness check) will
  ask for the named style. Specs scaffolded before this ADR must be backfilled
  when their loop next touches G2. This mirrors ADR 0012's backfill
  consequence and is deliberate: silently accepting old prose would make the
  contract unenforceable.
- `spec_scaffold`'s DOMAIN template and `domain_status` change; the four
  test fixtures that embed a filled DOMAIN.md were updated in the same
  commit. No production data or loop state migrates.
- `G2` error text now cites D019/D021.
- `challenge_decision` output grows by three moves and a short framing
  section for high-impact types; its verdict contract is unchanged.
- `review_delivery` gains three finding codes; counts in reports may rise,
  but no blocker is added, and `_trim` still caps repetition.
- Skills are outside the core/platform LOC budgets (D003/D016); core stays
  330/330, platform 1020/1100. No runtime module is added.
- Docs updated in the same commit: `SELF/PRINCIPLES.md` (D021),
  `SELF/blocks/delivery-loop.md`, `decision-review.md`,
  `delivery-audit.md`, `AGENTS.md`, `docs/ARCHITECTURE.md`, and the
  `D001–D021` range references.
