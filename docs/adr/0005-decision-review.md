# ADR 0005 — Advisory design review with a default ship-loop artifact gate

Status: accepted · 2026-11-15 · amended to clarify G1 policy · decision D011

## Context

The delivery loop (ADR 0003) and its gates (ADR 0004) make *what* must be
decided explicit and stop the loop on missing preconditions. They do not
challenge *how* a decision is made. For complex domains the expensive mistakes
are design mistakes: a boundary drawn in the wrong place, an aggregate split
across transactions, a framework leaking into the domain, a public contract
with no versioning, a test suite with no seams.

The review verdict is not a binary precondition: making approval a gate would
give a reviewer veto power. The delivery loop still needs a durable record of
inherited design choices before wave planning. A completed review artifact is
therefore a default G1 precondition for scaffolded features, while the
verdict remains advisory and a human may waive G1 for a trivial feature.

## Decision

Add an **advisory** decision review and require its completed artifact by
default for features scaffolded for the delivery loop:

1. **Deterministic brief** — `skills/product/challenge_decision.py`. It reads a
   decision from an ADR, a spec's `## Decisions`, or inline text, then reports:
   - record completeness (context, decision, alternatives, consequences,
     forces, evidence) and a readiness hint;
   - reversibility and detected decision type;
   - heuristic code signals (framework/IO in domain paths, missing tests,
     getter/setter-heavy models, domain-event/invariant vocabulary, repo
     layout), explicitly labelled as heuristics;
   - neutral design moves and lens questions with "good looks like" criteria;
   - a scorecard and verdict block for the agent.
2. **Semantic review** — `/challenge-decision` and the `decision-challenger`
   subagent. It steelmans the decision, generates at least two credible
   alternatives, builds a tradeoff matrix, applies the lenses, scores only with
   evidence, and returns `ACCEPT`/`REVISE`/`REVISIT`/`SPLIT` plus the smallest
   next step and a revisit trigger.
3. **Artifact** — `specs/<feature>/DECISION-REVIEW.md` or
   `<adr>-review.md`. It is a snapshot; the ADR/spec remains the source of
   truth.

`spec_scaffold` writes blocking gate G1 with a `file:` check for a completed
`DECISION-REVIEW.md` before planning. Missing or incomplete artifacts block
planning unless a human waives G1. The review verdict itself never blocks a
gate, wave, merge, or loop iteration; `REVISE`, `REVISIT`, and `SPLIT` are
feedback to record in the spec or backlog. Outside the scaffolded delivery
loop, the review remains optional. The review writes only review documents,
never product code.

## Consequences

- Scaffolded delivery features record inherited design choices and tradeoffs
  before wave planning, while the advisory verdict prevents a reviewer veto.
- The deterministic brief keeps the review grounded: missing record elements
  and code signals are surfaced before the agent opines.
- The skill judges record completeness, not design quality; the agent judges
  design, and only with evidence. `unverified` is an honest score.
- The default artifact gate adds ceremony; humans can waive it for genuinely
  trivial features, and features outside the ship-loop can still use the
  review optionally.
- Cost: one skill, one command, one subagent role, and a review document for
  each scaffolded ship-loop feature unless G1 is waived.
