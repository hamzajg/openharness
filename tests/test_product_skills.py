import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from openharness.skill import SkillError
from skills.product.discover_product import discover_product
from skills.product.spec_scaffold import (
    declared_tier,
    domain_status,
    domain_tier,
    experience_field,
    experience_status,
    experience_surface,
    maturity_status,
    section_status,
    spec_scaffold,
    value_contract_status,
)
from skills.product.wave_plan import wave_plan


def _write(root: Path, rel: str, content: str):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content)
    return p


# ---------- discover_product ----------

def test_discover_product_reports_stack_and_signals(tmp_path):
    _write(tmp_path, "README.md", "# Demo App\nA thing.")
    _write(tmp_path, "app.py", "from flask import Flask\napp = Flask(__name__)\n\n@app.get('/x')\ndef x():\n    # TODO: implement\n    raise NotImplementedError\n")
    _write(tmp_path, "tests/test_app.py", "def test_x():\n    assert True\n")
    _write(tmp_path, "node_modules/junk/index.js", "// skip me\n")

    report = discover_product.invoke(repo_path=str(tmp_path))
    assert "Product Surface Report" in report
    assert "Python" in report
    assert "NotImplementedError" not in report  # counts, not raw hits dump
    assert "placeholder markers" in report.lower()
    assert "specs/" in report


def test_discover_product_missing_dir(tmp_path):
    out = discover_product.invoke(repo_path=str(tmp_path / "nope"))
    assert out.startswith("ERROR")


# ---------- spec_scaffold ----------

def test_spec_scaffold_creates_artifacts_with_outcome_hypothesis(tmp_path):
    out = spec_scaffold.invoke(repo_path=str(tmp_path), feature="User Notifications", output_dir="specs")
    d = tmp_path / "specs" / "user-notifications"
    assert (d / "SPEC.md").is_file()
    assert (d / "EXAMPLES.feature").is_file()
    assert (d / "BACKLOG.md").is_file()
    assert (d / "GATES.md").is_file()
    assert (d / "DOMAIN.md").is_file()
    spec = (d / "SPEC.md").read_text()
    assert "## Experience" in spec
    assert "Navigation/overlay" in spec
    gates = (d / "GATES.md").read_text()
    assert "G2 — Domain model captured" in gates
    assert "G3 — Experience contract filled" in gates
    assert "section:specs/user-notifications/SPEC.md#Experience" in gates
    assert "## Outcome hypothesis" in spec
    assert "Opportunity evidence" in spec
    assert "do not invent baselines" in spec
    assert "target lives in the Value contract" in spec
    assert "## Value contract" in spec
    for field in ("Baseline / current cost", "Target outcome indicator",
                  "Economic hypothesis", "Owner / date"):
        assert field in spec
    assert "user-notifications" in out
    assert "@w1" in (d / "EXAMPLES.feature").read_text()


def test_value_contract_needs_filled_fields_and_a_numeric_target():
    ok, problems = value_contract_status("# Spec: Demo\n\n## Problem\n\nNo contract here.\n")
    assert not ok and "## Value contract" in problems

    filled = """## Value contract

- Problem: 12% of carts are abandoned weekly; support answers 6h of repeat tickets.
- Users: shoppers lose work; support agents answer the same question.
- Baseline / current cost: 12% abandonment and 6h support per week.
- Target outcome indicator: abandonment below 4% within 30 days of release.
- Economic hypothesis: 8h/week saved outweighs build and three-year run cost.
- Owner / date: product owner, 2026-12-21.

## Scope (in)
"""
    ok, problems = value_contract_status(filled)
    assert ok and problems == []

    vague = filled.replace("below 4% within 30 days", "much lower soon")
    ok, problems = value_contract_status(vague)
    assert not ok and any("numeric target" in p for p in problems)

    template = filled.replace(
        "- Problem: 12% of carts are abandoned weekly; support answers 6h of repeat tickets.",
        "- Problem: (severity, frequency; what hurts today)",
    )
    ok, problems = value_contract_status(template)
    assert not ok and "Problem" in problems


FILLED_DOMAIN = """# Domain model: Demo

**Tier:** domain-heavy

## Ubiquitous language

- Order: a customer purchase — used in checkout scenario

## Bounded contexts

- Storefront owns Cart and Order; Payments owns Payment
- Storefront calls Payments synchronously; no shared tables

## Domain model

- Order aggregate enforces the paid-total invariant at commit

## Integration style

- Style: sync request/response
- Consistency: strong — order state commits with the payment record
- Delivery: n/a — synchronous call, no broker
- Why: the checkout path must reject immediately on payment failure

## External translations

- none — no external systems touched
"""


def test_domain_status_needs_tier_and_filled_sections():
    ok, problems = domain_status("# Domain model\n\nNo sections.\n")
    assert not ok and "Tier" in problems[0]

    template = "**Tier:** simple | standard | domain-heavy\n\n## Ubiquitous language\n\n- (term: meaning — used in x)\n"
    ok, problems = domain_status(template)
    assert not ok

    ok, problems = domain_status(FILLED_DOMAIN)
    assert ok and problems == []

    # leave only a template placeholder in the section
    broken = FILLED_DOMAIN.replace(
        "- Order aggregate enforces the paid-total invariant at commit",
        "- (aggregates and their invariants)",
    )
    ok, problems = domain_status(broken)
    assert not ok and any("Domain model" in p for p in problems)


def test_domain_status_requires_named_integration_style():
    missing = FILLED_DOMAIN.replace("- Style: sync request/response\n", "")
    ok, problems = domain_status(missing)
    assert not ok and any("Integration style" in p for p in problems)

    bogus = FILLED_DOMAIN.replace("- Style: sync request/response", "- Style: gRPC")
    ok, problems = domain_status(bogus)
    assert not ok and any("must name" in p for p in problems)

    no_consistency = FILLED_DOMAIN.replace(
        "- Consistency: strong — order state commits with the payment record\n", ""
    )
    ok, problems = domain_status(no_consistency)
    assert not ok and any("Consistency" in p for p in problems)


def test_async_integration_style_needs_delivery_guarantee():
    async_style = FILLED_DOMAIN.replace(
        "- Style: sync request/response", "- Style: async events"
    ).replace("- Delivery: n/a — synchronous call, no broker\n", "")
    ok, problems = domain_status(async_style)
    assert not ok and any("Delivery" in p for p in problems)

    complete = async_style.replace(
        "- Consistency: strong — order state commits with the payment record",
        "- Consistency: eventual — read model catches up within 2s\n"
        "- Delivery: at-least-once with dedup on order_id",
    )
    ok, problems = domain_status(complete)
    assert ok and problems == []


def test_none_integration_style_needs_a_reason():
    none_style = FILLED_DOMAIN.replace(
        "- Style: sync request/response", "- Style: none"
    )
    ok, problems = domain_status(none_style)
    assert not ok and any("needs a reason" in p for p in problems)

    ok, problems = domain_status(none_style.replace(
        "- Style: none", "- Style: none — single-process CLI, no integration"
    ))
    assert ok and problems == []


def test_experience_status_needs_fields_or_reasoned_na():
    spec = "# Spec\n\n## Experience\n\n- Primary journey: (steps)\n"
    ok, problems = experience_status(spec)
    assert not ok and "## Experience" not in problems

    na = "# Spec\n\n## Experience\n\nN/A\n"
    ok, problems = experience_status(na)
    assert not ok and "reason" in problems[0]

    na_reason = "# Spec\n\n## Experience\n\nN/A — backend job, no user-facing surface\n"
    ok, problems = experience_status(na_reason)
    assert ok and problems == []

    filled = """## Experience

- Primary journey: 1. open cart 2. checkout 3. see confirmation
- Edge states: empty cart shows browse CTA; payment failure keeps the cart
- UX bar: single-page checkout, no mode switching
- Accessibility: keyboard navigable, labeled fields
- UI pattern: F-pattern — items scan top to bottom into the total
- Navigation/overlay: side-pane — keeps the item list visible while editing

## Scope (in)
"""
    ok, problems = experience_status(filled)
    assert ok and problems == []

    for pattern in ("Z-pattern", "single-column", "F/Z", "Z-pattern — landing page"):
        ok, problems = experience_status(
            filled.replace(
                "- UI pattern: F-pattern — items scan top to bottom into the total",
                f"- UI pattern: {pattern}",
            )
        )
        assert ok and problems == [], pattern

    ok, problems = experience_status(
        filled.replace(
            "- UI pattern: F-pattern — items scan top to bottom into the total",
            "- UI pattern: diagonal",
        )
    )
    assert not ok and any("UI pattern" in p for p in problems)


def test_experience_status_enforces_tier_pattern_depth():
    filled = """## Experience

- Primary journey: 1. open stock 2. filter 3. adjust
- Edge states: empty list shows a create CTA; save failure keeps the form
- UX bar: filters and totals stay visible while editing
- Accessibility: keyboard reachable, labelled fields
- UI pattern: F-pattern — dense stock tables
- Navigation/overlay: side-pane — keeps the stock list visible while adjusting a level (NN/g: context preservation)
"""
    ok, problems = experience_status(filled, tier="standard")
    assert ok and problems == []

    # simple: the Z-pattern default or the F/Z hedge, decided by nobody.
    assert experience_status(filled, tier="simple")[0] is False
    ok, problems = experience_status(
        filled.replace("F-pattern — dense stock tables", "F/Z"), tier="simple"
    )
    assert ok and problems == []
    ok, _ = experience_status(
        filled.replace("F-pattern — dense stock tables", "Z-pattern — default"),
        tier="simple",
    )
    assert ok

    # standard: F/Z is a hedge, not a decision.
    ok, problems = experience_status(filled.replace("F-pattern", "F/Z"), tier="standard")
    assert not ok and any("standard tier" in p for p in problems)

    # domain-heavy: the named pattern must cite a design standard.
    ok, problems = experience_status(filled, tier="domain-heavy")
    assert not ok and any("design standard" in p for p in problems)
    ok, _ = experience_status(
        filled.replace("dense stock tables", "dense stock tables, per Material Design"),
        tier="domain-heavy",
    )
    assert ok

    # A whole-section N/A is exempt from the tier rule.
    ok, _ = experience_status(
        "## Experience\n\nN/A — backend job, no user-facing surface\n", tier="simple"
    )
    assert ok

    assert domain_tier("# D\n\n**Tier:** domain-heavy\n") == "domain-heavy"
    assert domain_tier("# D\n\n**Tier:** simple | standard | domain-heavy\n") is None


def test_experience_status_validates_navigation_surface_by_tier():
    filled = """## Experience

- Primary journey: 1. open stock 2. filter 3. adjust
- Edge states: empty list shows a create CTA; save failure keeps the form
- UX bar: filters and totals stay visible while editing
- Accessibility: keyboard reachable, labelled fields
- UI pattern: F-pattern — dense stock tables
- Navigation/overlay: side-pane — keeps the filtered list visible while editing
"""
    for tier in (None, "standard"):
        ok, problems = experience_status(filled, tier=tier)
        assert ok and problems == [], tier

    # The vocabulary is closed: popup and a bare page are not surfaces.
    ok, problems = experience_status(
        filled.replace("side-pane — keeps the filtered list visible while editing", "popup"),
        tier="standard",
    )
    assert not ok and any("Navigation/overlay" in p for p in problems)

    # `drawer` is an accepted alias for the canonical `side-pane`.
    ok, _ = experience_status(
        filled.replace("side-pane", "drawer"), tier="standard"
    )
    assert ok

    # standard: the choice must say why; simple accepts the token alone.
    token_only = filled.replace(
        "side-pane — keeps the filtered list visible while editing", "side-pane"
    )
    ok, problems = experience_status(token_only, tier="standard")
    assert not ok and any("explain the choice" in p for p in problems)
    simple = token_only.replace("F-pattern — dense stock tables", "Z-pattern")
    assert experience_status(simple, tier="simple")[0]

    # domain-heavy: the rationale must cite the standard behind the choice.
    ok, problems = experience_status(filled, tier="domain-heavy")
    assert not ok and any("design standard" in p for p in problems)
    cited = filled.replace(
        "F-pattern — dense stock tables",
        "F-pattern — dense stock tables, per Material Design",
    ).replace(
        "side-pane — keeps the filtered list visible while editing",
        "side-pane — keeps the filtered list visible while editing, per Material Design",
    )
    ok, problems = experience_status(cited, tier="domain-heavy")
    assert ok and problems == []

    # Per-field and whole-section reasoned N/A stay valid.
    na_nav = cited.replace(
        "side-pane — keeps the filtered list visible while editing, per Material Design",
        "n/a — backend-only stock reconciliation",
    )
    assert experience_status(na_nav, tier="domain-heavy")[0]
    assert experience_status(
        "## Experience\n\nN/A — backend job, no user-facing surface\n",
        tier="domain-heavy",
    )[0]


def test_experience_field_reads_continuations_and_surface():
    spec = """## Experience

- Primary journey: opens the list, edits a row
- Navigation/overlay: drawer — keeps the list visible
  while editing
"""
    assert experience_field(spec, "Primary journey") == "opens the list, edits a row"
    assert experience_field(spec, "Navigation/overlay") == (
        "drawer — keeps the list visible while editing"
    )
    assert experience_surface(spec) == "side-pane"
    assert experience_field(spec, "UX bar") == ""
    assert experience_surface("## Experience\n\n- Primary journey: x\n") is None


def test_section_status_dispatches_experience():
    ok, _ = section_status(FILLED_DOMAIN, "Ubiquitous language")
    assert ok
    ok, problems = section_status("# x\n\n## Missing\n\n- (placeholder only)\n", "Nope")
    assert not ok and "## Nope" in problems[0]


MATURE_FEATURE = """\
# Checkout — specifications by example
# Scenario tags @w<N> map items to delivery waves.

Feature: Checkout

  @w1 @happy-path
  Scenario: place an order from a full cart
    Given a checkout with two items
    When I confirm the order
    Then an order is created

  @w1 @m-data
  Scenario: reload restores the pending checkout
    Given a checkout with two items
    When I reload the page
    Then both items are still present

  @w2 @m-failure
  Scenario: a timed-out payment is not charged twice
    Given a payment request with an idempotency key
    When the gateway times out and the request is retried
    Then the order is charged once

  @w3 @m-ownership
  Scenario: another shopper cannot open this checkout
    Given a checkout owned by one shopper
    When another shopper opens its link
    Then access is denied

  @w4 @m-ux
  Scenario: the empty cart explains the next step
    Given an empty cart
    When I open checkout
    Then I see an empty state with a next step

  @w5 @m-outcome
  Scenario: the retry signal records exactly one charge
    Given a retried payment request
    When the outcome signal is read
    Then exactly one charge is recorded
"""


SHALLOW_FEATURE = """\
# Checkout — specifications by example

Feature: Checkout

  @w1 @happy-path
  Scenario: place an order from a full cart
    Given a checkout with two items
    When I confirm the order
    Then an order is created

  @w1 @m-data
  Scenario: reload restores the pending checkout
    Given a checkout with two items
    When I reload the page
    Then both items are still present

  @w2 @m-ux
  Scenario: the empty cart explains the next step
    Given an empty cart
    When I open checkout
    Then I see an empty state with a next step

# Maturity N/A: @m-failure — gateway retries are out of scope
# Maturity N/A: @m-ownership — checkout is anonymous
# Maturity N/A: @m-outcome — signal arrives after release
"""


def test_maturity_status_is_tier_aware():
    for tier in ("simple", "standard", "domain-heavy"):
        ok, problems = maturity_status(MATURE_FEATURE, tier)
        assert ok and problems == []

    ok, problems = maturity_status(SHALLOW_FEATURE, "simple")
    assert ok and problems == []
    ok, problems = maturity_status(SHALLOW_FEATURE, "standard")
    assert not ok and any("@m-failure" in p for p in problems)


def test_maturity_status_rejects_unknown_tags_and_bare_na():
    bad_tag = MATURE_FEATURE.replace("@m-failure", "@m-security")
    ok, problems = maturity_status(bad_tag, "standard")
    assert not ok and any("@m-security" in p for p in problems)

    bare_na = MATURE_FEATURE.replace(
        "  @w1 @m-data\n", "  # Maturity N/A: @m-data\n  @w1 @m-data\n",
    )
    ok, problems = maturity_status(bare_na, "standard")
    assert not ok and any("N/A needs a reason" in p for p in problems)


def test_maturity_status_spreads_axes_across_waves():
    crowded = MATURE_FEATURE.replace("  @w2 @m-failure", "  @w1 @m-failure")
    ok, problems = maturity_status(crowded, "domain-heavy")
    assert not ok
    assert any("wave @w1 introduces" in p and "@m-data" in p for p in problems)


def test_maturity_status_requires_dedicated_scenarios():
    mixed = MATURE_FEATURE.replace(
        "  @w3 @m-ownership\n  Scenario: another shopper cannot open this checkout",
        "  @w3 @m-ownership @m-outcome\n"
        "  Scenario: another shopper cannot open this checkout",
    )
    ok, problems = maturity_status(mixed, "domain-heavy")
    assert not ok and any("dedicated scenario" in p for p in problems)

    happy_mixed = MATURE_FEATURE.replace(
        "  @w1 @happy-path\n  Scenario: place an order from a full cart",
        "  @w1 @happy-path @m-data\n  Scenario: place an order from a full cart",
    )
    ok, problems = maturity_status(happy_mixed, "domain-heavy")
    assert not ok and any("mixes @happy-path" in p for p in problems)


def test_declared_tier_defaults_to_simple():
    assert declared_tier(FILLED_DOMAIN) == "domain-heavy"
    assert declared_tier("# Domain model\n\nNo tier here.\n") == "simple"


def test_scaffold_emits_maturity_gate_and_header(tmp_path):
    spec_scaffold.invoke(repo_path=str(tmp_path), feature="Checkout", output_dir="specs")
    d = tmp_path / "specs" / "checkout"
    gates = (d / "GATES.md").read_text()
    assert "G4 — Scenario maturity floor" in gates
    assert "Before: plan" in gates and "Blocking: yes" in gates
    assert "Check: file:specs/checkout/EXAMPLES.feature" in gates
    assert "## G5 — Pricing rules approved" in gates  # agent gates start at G5
    feature = (d / "EXAMPLES.feature").read_text()
    assert "@m-failure" in feature and "@m-outcome" in feature
    assert "Maturity N/A: @m-ownership" in feature
    assert "one new maturity axis per wave" in feature


def test_wave_plan_keeps_maturity_waves_distinct(tmp_path):
    d = tmp_path / "specs" / "checkout"
    d.mkdir(parents=True)
    (d / "BACKLOG.md").write_text(
        "## US1 — As a shopper, I want checkout, so that I get my order\n"
        "- Scenarios: @w1\n- Size: M\n\n"
        "## US2 — As a shopper, I want a safe payment retry\n"
        "- Scenarios: @w2\n- Depends: US1\n- Size: S\n"
    )
    (d / "EXAMPLES.feature").write_text(MATURE_FEATURE)
    out = wave_plan.invoke(spec_dir=str(d))
    waves = (d / "WAVES.md").read_text()
    assert "reload restores the pending checkout" in waves
    assert "a timed-out payment is not charged twice" in waves
    assert "D020 baby steps" not in out
    assert "@m-" not in out


def test_wave_plan_warns_on_a_crowded_maturity_wave(tmp_path):
    d = tmp_path / "specs" / "checkout"
    d.mkdir(parents=True)
    (d / "BACKLOG.md").write_text(
        "## US1 — As a shopper, I want checkout, so that I get my order\n"
        "- Scenarios: @w1\n- Size: M\n"
    )
    (d / "EXAMPLES.feature").write_text(
        MATURE_FEATURE.replace("  @w2 @m-failure", "  @w1 @m-failure")
    )
    out = wave_plan.invoke(spec_dir=str(d))
    assert "## Warnings" in out
    assert "D020 baby steps" in out
    assert "wave @w1 introduces" in out


def test_spec_scaffold_never_overwrites(tmp_path):
    spec_scaffold.invoke(repo_path=str(tmp_path), feature="Cart", output_dir="specs")
    spec = tmp_path / "specs" / "cart" / "SPEC.md"
    spec.write_text("# custom\n")
    spec_scaffold.invoke(repo_path=str(tmp_path), feature="Cart", output_dir="specs")
    assert spec.read_text() == "# custom\n"


def test_spec_scaffold_requires_feature(tmp_path):
    out = spec_scaffold.invoke(repo_path=str(tmp_path), feature="  ", output_dir="specs")
    assert out.startswith("ERROR")


# ---------- wave_plan ----------

_BACKLOG = textwrap.dedent("""\
    # Backlog: Demo

    ## B1 — Base model
    - Scenarios: @w1
    - Size: M

    ## B2 — API endpoint
    - Scenarios: @w2
    - Depends: B1
    - Size: M

    ## B3 — UI screen
    - Scenarios: @w2
    - Depends: B1
    - Size: L
    - Notes: needs design

    ## B4 — Export
    - Scenarios: @w3
    - Depends: B2, B3
    - Size: S
""")

_FEATURE = textwrap.dedent("""\
    Feature: Demo

      @w1
      Scenario: Create base
        Given x
        When y
        Then z

      @w2
      Scenario: See it in API
        Given x
        When y
        Then z

      @w2
      Scenario: See it on screen
        Given x
        When y
        Then z

      @w3
      Scenario: Export it
        Given x
        When y
        Then z
""")


def _spec_dir(tmp_path: Path, backlog=_BACKLOG, feature=_FEATURE) -> Path:
    d = tmp_path / "specs" / "demo"
    d.mkdir(parents=True)
    (d / "BACKLOG.md").write_text(backlog)
    (d / "EXAMPLES.feature").write_text(feature)
    return d


def test_wave_plan_orders_by_dependencies(tmp_path):
    d = _spec_dir(tmp_path)
    out = wave_plan.invoke(spec_dir=str(d))
    assert (d / "WAVES.md").is_file()
    # B1 wave1, B2/B3 wave2, B4 wave3
    assert "## Wave 1" in out and "## Wave 3" in out
    w1 = out.index("## Wave 1"); w2 = out.index("## Wave 2"); w3 = out.index("## Wave 3")
    assert "B1" in out[w1:w2] and "B4" not in out[w1:w3]
    assert "Create base" in out
    assert "Export it" in out


def test_wave_plan_detects_missing_dep(tmp_path):
    d = _spec_dir(tmp_path, backlog=_BACKLOG.replace("Depends: B1\n- Size: M\n\n## B3", "Depends: B9\n- Size: M\n\n## B3"))
    out = wave_plan.invoke(spec_dir=str(d))
    assert "#9" in out and "does not exist" in out


def test_wave_plan_requires_backlog(tmp_path):
    d = tmp_path / "specs" / "empty"
    d.mkdir(parents=True)
    out = wave_plan.invoke(spec_dir=str(d))
    assert out.startswith("ERROR")


def test_wave_plan_refuses_empty_backlog_loudly(tmp_path):
    # A BACKLOG.md with no `## US<n>` / `## B<n>` blocks must raise, not return
    # an "ERROR" string that every caller reads as success.
    d = tmp_path / "specs" / "empty"
    d.mkdir(parents=True)
    (d / "BACKLOG.md").write_text("# Backlog: Empty\n\nNothing approved yet.\n")

    with pytest.raises(SkillError) as err:
        wave_plan.invoke(spec_dir=str(d))

    assert "no backlog items parsed" in str(err.value)
    assert "WAVES.md was not written" in str(err.value)
    assert not (d / "WAVES.md").exists()


def test_wave_plan_refuses_a_fresh_scaffold(tmp_path):
    # Regression: the scaffold used to ship a parseable placeholder story, so
    # `wave_plan` happily planned the placeholders (the ship-loop run shipped a
    # plan reading "(first user-facing capability)").
    spec_scaffold.invoke(repo_path=str(tmp_path), feature="demo feature", output_dir="specs")
    d = tmp_path / "specs" / "demo-feature"

    with pytest.raises(SkillError):
        wave_plan.invoke(spec_dir=str(d))
    assert not (d / "WAVES.md").exists()


def test_wave_plan_cli_exits_nonzero_without_a_backlog(tmp_path):
    d = tmp_path / "specs" / "empty"
    d.mkdir(parents=True)
    (d / "BACKLOG.md").write_text("# Backlog: Empty\n")

    run = subprocess.run(
        [sys.executable, "-m", "openharness", "run", "wave_plan", f"--spec_dir={d}"],
        cwd=Path(__file__).resolve().parent.parent,
        capture_output=True,
        text=True,
    )

    assert run.returncode == 2, run.stdout + run.stderr
    assert "no backlog items parsed" in run.stderr
    assert "Traceback" not in run.stderr
    assert not (d / "WAVES.md").exists()


# ---------- user-story backlog format ----------

def test_wave_plan_accepts_user_story_ids(tmp_path):
    backlog = textwrap.dedent("""\
        # Backlog: US format

        ## US1 — As a user, I want login, so that I can save work
        - Scenarios: @w1
        - Size: M

        ## US2 — As a user, I want logout, so that I can switch accounts
        - Scenarios: @w2
        - Depends: US1
        - Size: S
    """)
    d = _spec_dir(tmp_path, backlog=backlog)
    out = wave_plan.invoke(spec_dir=str(d))
    assert "US1" in out and "US2" in out
    w1 = out.index("## Wave 1"); w2 = out.index("## Wave 2")
    assert "US1" in out[w1:w2] and "US2" in out[w2:]


# ---------- product_map ----------

def test_product_map_aggregates_specs(tmp_path):
    from skills.product.product_map import product_map
    d1 = _spec_dir(tmp_path)
    wave_plan.invoke(spec_dir=str(d1))
    d2 = tmp_path / "specs" / "other"
    d2.mkdir(parents=True)
    (d2 / "SPEC.md").write_text("# Spec: Other Feature\n")
    (d2 / "BACKLOG.md").write_text("## US1 — story\n- Scenarios: @w1\n")
    (d2 / "EXAMPLES.feature").write_text("Feature: X\n\n  @w1\n  Scenario: S\n    Given a\n    When b\n    Then c\n")
    out = product_map.invoke(repo_path=str(tmp_path))
    assert (tmp_path / "specs" / "PRODUCT.md").is_file()
    assert "demo" in out and "other" in out
    assert "Planned" in out


# ---------- ship_validate ----------

def test_ship_validate_writes_traceability(tmp_path):
    from skills.product.ship_validate import ship_validate
    repo = tmp_path / "repo"
    d = repo / "specs" / "demo"
    d.mkdir(parents=True)
    (d / "SPEC.md").write_text(
        "# Spec: Demo\n\n## Acceptance criteria\n\n| # | Criterion | Scenario(s) |\n|---|-----------|-------------|\n| 1 | It works | @w1 |\n"
    )
    (d / "EXAMPLES.feature").write_text(
        "Feature: Demo\n\n  @w1 @happy-path\n  Scenario: Create base\n    Given x\n    When y\n    Then z\n"
    )
    (d / "WAVES.md").write_text("# Waves\n\n## Wave 1 — iteration 1\n\n| Item |\n")
    _write(repo, "tests/test_demo.py", "def test_create_base():\n    # covers 'Create base' scenario\n    assert True\n")
    out = ship_validate.invoke(spec_dir=str(d), repo_path=str(repo))
    assert (d / "VALIDATION.md").is_file()
    assert "Traceability" in out and "Demo script" in out
    assert "test_demo.py" in out  # evidence found
    assert "## TDD evidence" in out and "Wave 1: no bundle recorded" in out


def test_ship_validate_reports_maturity_coverage(tmp_path):
    from skills.product.ship_validate import ship_validate
    repo = tmp_path / "repo"
    d = repo / "specs" / "demo"
    d.mkdir(parents=True)
    (d / "SPEC.md").write_text("# Spec: Demo\n")
    (d / "EXAMPLES.feature").write_text(
        "Feature: Demo\n"
        "# Maturity N/A: @m-ownership — anonymous local tool\n"
        "# Maturity N/A: @m-outcome — outcome is post-release\n"
        "  @w1 @happy-path\n"
        "  Scenario: open the draft editor\n"
        "    Given a draft\n"
        "    When I open it\n"
        "    Then the editor is ready\n"
        "  @w1 @m-data\n"
        "  Scenario: reload restores the draft\n"
        "    Given a draft\n"
        "    When I reload\n"
        "    Then it returns\n"
        "  @w2 @m-failure\n"
        "  Scenario: retry after timeout does not duplicate\n"
        "    Given a timed-out save\n"
        "    When I retry\n"
        "    Then one draft exists\n"
        "# Maturity N/A: @m-ux — no user-facing surface\n"
    )
    (d / "WAVES.md").write_text("# Waves\n\n## Wave 1 — iteration 1\n\n| Item |\n")
    out = ship_validate.invoke(spec_dir=str(d), repo_path=str(repo))
    assert "## Maturity coverage" in out
    assert "@m-failure — exercised by a @w2 scenario" in out
    assert "@m-data — exercised by a @w1 scenario" in out
    assert "@m-ownership — anonymous local tool" in out


def test_ship_validate_finds_tsx_test_evidence(tmp_path):
    from skills.product.ship_validate import ship_validate
    repo = tmp_path / "repo"
    d = repo / "specs" / "demo"
    d.mkdir(parents=True)
    (d / "SPEC.md").write_text(
        "# Spec: Demo\n\n## Acceptance criteria\n\n| # | Criterion | Scenario(s) |\n|---|-----------|-------------|\n| 1 | It works | @w1 |\n"
    )
    (d / "EXAMPLES.feature").write_text(
        "Feature: Demo\n\n  @w1 @happy-path\n  Scenario: Render shell\n    Given x\n    When y\n    Then z\n"
    )
    (d / "WAVES.md").write_text("# Waves\n\n## Wave 1 — iteration 1\n\n| Item |\n")
    _write(repo, "src/__tests__/shell.test.tsx",
           "describe('Render shell', () => { it('works', () => {}) })\n")
    out = ship_validate.invoke(spec_dir=str(d), repo_path=str(repo))
    assert "shell.test.tsx" in out


def test_ship_validate_preserves_outcome_followup_on_rerun(tmp_path):
    from skills.product.ship_validate import ship_validate
    repo = tmp_path / "repo"
    d = repo / "specs" / "demo"
    d.mkdir(parents=True)
    (d / "SPEC.md").write_text("# Spec: Demo\n")
    (d / "EXAMPLES.feature").write_text("Feature: Demo\n")
    (d / "WAVES.md").write_text("# Waves\n")
    validation = d / "VALIDATION.md"

    ship_validate.invoke(spec_dir=str(d), repo_path=str(repo))
    text = validation.read_text().replace(
        "- Status: not yet measured",
        "- Status: measured\n- Learning or next action: schedule follow-up",
    )
    validation.write_text(text)

    out = ship_validate.invoke(spec_dir=str(d), repo_path=str(repo))
    assert "- Status: measured" in out
    assert "- Learning or next action: schedule follow-up" in out
    assert "not yet measured" not in out


def test_ship_validate_preserves_manual_verification_on_rerun(tmp_path):
    from skills.product.ship_validate import ship_validate
    repo = tmp_path / "repo"
    d = repo / "specs" / "demo"
    d.mkdir(parents=True)
    (d / "SPEC.md").write_text("# Spec: Demo\n")
    (d / "EXAMPLES.feature").write_text("Feature: Demo\n")
    (d / "WAVES.md").write_text("# Waves\n")
    validation = d / "VALIDATION.md"

    ship_validate.invoke(spec_dir=str(d), repo_path=str(repo))
    assert "## Manual verification" in validation.read_text()
    text = validation.read_text().replace(
        "## Manual verification\n",
        "## Manual verification\n\n- AC 1 — ran the demo flow → order created\n",
    )
    validation.write_text(text)

    out = ship_validate.invoke(spec_dir=str(d), repo_path=str(repo))
    assert "- AC 1 — ran the demo flow → order created" in out


def test_ship_validate_resolves_scenario_names_in_ac(tmp_path):
    from skills.product.ship_validate import ship_validate
    repo = tmp_path / "repo"
    d = repo / "specs" / "demo"
    d.mkdir(parents=True)
    (d / "SPEC.md").write_text(
        "# Spec: Demo\n\n## Acceptance criteria\n\n| # | Criterion | Scenario(s) |\n|---|-----------|-------------|\n| 1 | It works | Create base |\n"
    )
    (d / "EXAMPLES.feature").write_text(
        "Feature: Demo\n\n  @w1 @happy-path\n  Scenario: Create base\n    Given x\n"
    )
    (d / "WAVES.md").write_text("# Waves\n\n## Wave 1 — iteration 1\n\n| Item |\n")
    _write(repo, "tests/test_demo.py", "def test_unrelated():\n    assert True\n")
    out = ship_validate.invoke(spec_dir=str(d), repo_path=str(repo))
    assert "| 1 | It works | Create base | 1 |" in out  # name resolved to scenario+wave


def test_ship_validate_weak_evidence_marked(tmp_path):
    from skills.product.ship_validate import ship_validate
    repo = tmp_path / "repo"
    d = repo / "specs" / "demo"
    d.mkdir(parents=True)
    (d / "SPEC.md").write_text(
        "# Spec: Demo\n\n## Acceptance criteria\n\n| # | Criterion | Scenario(s) |\n|---|-----------|-------------|\n| 1 | It works | @w1 |\n"
    )
    (d / "EXAMPLES.feature").write_text(
        "Feature: Demo\n\n  @w1\n  Scenario: Order history shows own orders\n    Given x\n"
    )
    (d / "WAVES.md").write_text("# Waves\n\n## Wave 1 — iteration 1\n\n| Item |\n")
    _write(repo, "tests/test_orders.py",
           "def test_orders_list_only_own_orders_history():\n    assert True\n")
    out = ship_validate.invoke(spec_dir=str(d), repo_path=str(repo))
    assert "~" in out and "weak" in out


def test_ship_validate_counts_groovy_specs(tmp_path):
    from skills.product.ship_validate import ship_validate
    repo = tmp_path / "repo"
    d = repo / "specs" / "demo"
    d.mkdir(parents=True)
    (d / "SPEC.md").write_text(
        "# Spec: Demo\n\n## Acceptance criteria\n\n| # | Criterion | Scenario(s) |\n|---|-----------|-------------|\n| 1 | It works | @w1 |\n"
    )
    (d / "EXAMPLES.feature").write_text(
        "Feature: Demo\n\n  @w1\n  Scenario: Referral keeps posted details\n    Given x\n"
    )
    (d / "WAVES.md").write_text("# Waves\n\n## Wave 1 — iteration 1\n\n| Item |\n")
    _write(repo, "src/test/groovy/DemoSpec.groovy",
           "def 'Referral keeps posted details'() {\n    expect: true\n}\n")
    out = ship_validate.invoke(spec_dir=str(d), repo_path=str(repo))
    assert "DemoSpec.groovy" in out


def test_ship_validate_named_scenarios_do_not_expand_to_whole_wave(tmp_path):
    from skills.product.ship_validate import ship_validate
    repo = tmp_path / "repo"
    d = repo / "specs" / "demo"
    d.mkdir(parents=True)
    (d / "SPEC.md").write_text(
        "# Spec: Demo\n\n## Acceptance criteria\n\n"
        "| # | Criterion | Scenario(s) |\n|---|-----------|-------------|\n"
        "| 1 | It works | Create base |\n"
        "| 2 | Everything in wave 1 | @w1 |\n"
    )
    (d / "EXAMPLES.feature").write_text(
        "Feature: Demo\n\n  @w1\n  Scenario: Create base\n    Given x\n\n"
        "  @w1\n  Scenario: Other thing\n    Given x\n"
    )
    (d / "WAVES.md").write_text("# Waves\n\n## Wave 1 — iteration 1\n\n| Item |\n")
    _write(repo, "tests/test_demo.py", "def test_create_base():\n    assert True\n")
    out = ship_validate.invoke(spec_dir=str(d), repo_path=str(repo))
    row1 = next(line for line in out.splitlines() if line.startswith("| 1 |"))
    row2 = next(line for line in out.splitlines() if line.startswith("| 2 |"))
    assert "Other thing" not in row1
    assert "Other thing" in row2  # explicit @w1 still expands to the wave


def test_ship_validate_parses_numbered_acceptance_criteria(tmp_path):
    from skills.product.ship_validate import ship_validate
    repo = tmp_path / "repo"
    d = repo / "specs" / "demo"
    d.mkdir(parents=True)
    (d / "SPEC.md").write_text(
        "# Spec: Demo\n\n## Acceptance criteria\n\n1. Create base works (@w1)\n2. Export it works (@w2)\n"
    )
    (d / "EXAMPLES.feature").write_text(
        "Feature: Demo\n\n  @w1 @happy-path\n  Scenario: Create base\n    Given x\n\n  @w2\n  Scenario: Export it\n    Given x\n"
    )
    (d / "WAVES.md").write_text("# Waves\n\n## Wave 1 — iteration 1\n\n| Item |\n\n## Wave 2 — iteration 2\n\n| Item |\n")
    _write(repo, "tests/test_demo.py", "def test_create_base():\n    # Create base\n    assert True\n")
    out = ship_validate.invoke(spec_dir=str(d), repo_path=str(repo))
    assert "| 1 | Create base works (@w1) | Create base | 1 | test_demo.py |" in out
    assert "| 2 | Export it works (@w2) | Export it | 2 |" in out
