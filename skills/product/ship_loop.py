"""Delivery-loop controller: turn the /ship-product playbook into a repeatable loop.

The loop is AGENT-DRIVEN (D001): the harness never launches an agent or a
scheduler. This skill is the deterministic oracle the agent calls once per
iteration — it reads the spec artifacts plus its own run log and answers
"what is the next action?" (frame, spec, plan, wave N, validate, done) or
"blocked/stop". It also records wave outcomes so a loop survives context
loss and session restarts.

State lives in `specs/<feature>/LOOP.md` next to the spec it describes:
a status line, an iteration counter, a wave table, and an append-only event
log — the human/PR-facing rendering. `LOOP.state.json` next to it is the
machine-readable projection (same state, written atomically by the same
`_save_state` call; never hand-edit either). WAVES.md stays the immutable
plan; LOOP.* is the mutable execution record. All are product artifacts
committed with the PRs.

Deterministic; stdlib only.
"""

import json
import re
from datetime import datetime, timezone
from pathlib import Path

from openharness import evidence as evidence_bundles
from openharness.skill import SkillError, skill
from skills.product.spec_scaffold import (
    declared_tier,
    domain_status,
    domain_tier,
    maturity_status,
    section_status,
    value_contract_status,
)

_WAVE_RE = re.compile(r"^##\s+Wave\s+(\d+)\b.*$", re.M)
_SCENARIO_RE = re.compile(r"^\s*Scenario(?: Outline)?:\s*(.+?)\s*$")
_TAG_RE = re.compile(r"@w(\d+)")
_ITEM_ROW_RE = re.compile(r"^\|\s*((?:US|B)\d+)\s*\|\s*([^|]*?)\s*\|", re.M)
_STATE_ROW_RE = re.compile(
    r"^\|\s*(\d+)\s*\|\s*([a-z-]+)\s*\|\s*([^|]*?)\s*\|\s*([^|]*?)\s*\|"
    r"\s*([^|]*?)\s*\|\s*([^|]*?)\s*\|\s*$",
    re.M,
)
_STATUS_RE = re.compile(r"^Status:\s*(\S+)\s*$", re.M)
_ITER_RE = re.compile(r"^Iterations:\s*(\d+)\s*$", re.M)
_REVIEW_RE = re.compile(r"^Review:\s*(\S+)\s*$", re.M)
_GATE_RE = re.compile(r"^##\s+(G\d+)\s*[—-]\s*(.+)$", re.M)
_GATE_STATE_RE = re.compile(
    r"^\|\s*(G\d+)\s*\|\s*([a-z-]+)\s*\|\s*([^|]*?)\s*\|\s*([^|]*?)\s*\|\s*$",
    re.M,
)
_WAVE_STATUSES = ("pending", "in-progress", "done")
_FEATURE_STATUSES = ("running", "blocked", "done")
_GATE_STATUSES = ("pending", "met", "waived", "failed")
_VALIDATION_ROW_RE = re.compile(
    r"^\|\s*(\d+)\s*\|\s*([^|]*?)\s*\|\s*([^|]*?)\s*\|\s*([^|]*?)\s*\|"
    r"\s*([^|]*?)\s*\|\s*$",
    re.M,
)
_MANUAL_SECTION_RE = re.compile(r"^##\s+Manual verification\s*$", re.M | re.I)
_MANUAL_AC_RE = re.compile(r"^\s*-\s*AC\s*(\d+)\b\s*[—:–-]?\s*(.+?)\s*$")
_PLACEHOLDER_EV_RE = re.compile(r"^(?:|—|-|–|\.)$", re.I)
_GATE_PHASES = ("spec", "plan", "validate", "finish")
_GATE_TYPES = ("decision", "artifact", "external", "technical", "quality", "data")
_AGENT_GATE_TYPES = ("artifact", "technical", "data")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clean(value: str, limit: int = 120) -> str:
    value = " ".join(str(value).split()).replace("|", "/")
    return value[:limit]


# ---------------------------------------------------------------- artifacts

def _feature_dirs(root: Path) -> list[Path]:
    specs = root / "specs"
    if not specs.is_dir():
        return []
    return [
        d for d in sorted(specs.iterdir())
        if d.is_dir() and not d.name.startswith(".")
    ]


def _read(path: Path) -> str:
    try:
        return path.read_text(errors="ignore")
    except OSError:
        return ""


def _parse_waves(spec_dir: Path) -> dict[int, dict]:
    """Wave number -> {scenarios, items} from WAVES.md + EXAMPLES.feature."""
    waves: dict[int, dict] = {}
    for m in _WAVE_RE.finditer(_read(spec_dir / "WAVES.md")):
        waves[int(m.group(1))] = {"scenarios": [], "items": []}

    # Scenario names grouped by @w<N> tag.
    tagged: dict[int, list[str]] = {}
    pending: list[int] = []
    for line in _read(spec_dir / "EXAMPLES.feature").splitlines():
        s = line.strip()
        if s.startswith("@"):
            pending = [int(w) for w in _TAG_RE.findall(s)]
        elif _SCENARIO_RE.match(s):
            name = _SCENARIO_RE.match(s).group(1)
            for w in pending:
                tagged.setdefault(w, []).append(name)
            pending = []

    # Item rows inside each wave section.
    sections = list(_WAVE_RE.finditer(_read(spec_dir / "WAVES.md")))
    for i, m in enumerate(sections):
        w = int(m.group(1))
        end = sections[i + 1].start() if i + 1 < len(sections) else len(_read(spec_dir / "WAVES.md"))
        block = _read(spec_dir / "WAVES.md")[m.end():end]
        for row in _ITEM_ROW_RE.finditer(block):
            waves[w]["items"].append(f"{row.group(1)} — {row.group(2)}")

    for w, data in waves.items():
        data["scenarios"] = tagged.get(w, [])
    return dict(sorted(waves.items()))


def _wave_warnings(spec_dir: Path) -> list[str]:
    """Unresolved `## Warnings` bullets emitted by wave_plan into WAVES.md."""
    text = _read(spec_dir / "WAVES.md")
    m = re.search(r"^##\s+Warnings\s*$", text, re.M)
    if not m:
        return []
    rest = text[m.end():]
    nxt = re.search(r"^##\s+", rest, re.M)
    block = rest[:nxt.start()] if nxt else rest
    return [
        line[2:].strip()
        for line in block.splitlines()
        if line.lstrip().startswith("- ")
    ]


def _load_state(spec_dir: Path) -> dict:
    state_file = spec_dir / "LOOP.state.json"
    if state_file.is_file():
        try:
            data = json.loads(state_file.read_text())
            status = data.get("status")
            review = data.get("review", "")
            return {
                "status": status if status in _FEATURE_STATUSES else "running",
                "iterations": int(data.get("iterations", 0)),
                "review": review if review in ("advisory", "required") else "",
                "waves": {int(k): v for k, v in data.get("waves", {}).items()},
                "gates": data.get("gates", {}),
                "events": data.get("events", []),
            }
        except (OSError, ValueError, TypeError):
            pass  # corrupt/missing JSON — fall back to the markdown record
    text = _read(spec_dir / "LOOP.md")
    status = (_STATUS_RE.search(text).group(1) if _STATUS_RE.search(text) else "running")
    iterations = int(_ITER_RE.search(text).group(1)) if _ITER_RE.search(text) else 0
    review_m = _REVIEW_RE.search(text)
    review = review_m.group(1) if review_m else ""
    if review not in ("advisory", "required"):
        review = ""
    if status not in _FEATURE_STATUSES:
        status = "running"
    waves = {}
    for m in _STATE_ROW_RE.finditer(text):
        w = int(m.group(1))
        ev = m.group(5)
        bundle = ""
        bm = re.search(r"\s*·\s*evidence:(\S+)\s*$", ev)
        if bm:
            bundle = bm.group(1)
            ev = ev[: bm.start()].rstrip()
        waves[w] = {
            "status": m.group(2) if m.group(2) in _WAVE_STATUSES else "pending",
            "branch": m.group(3),
            "pr": m.group(4),
            "evidence": ev,
            "bundle": bundle,
            "updated": m.group(6),
        }
    events = []
    if "## Events" in text:
        events = [
            line[2:].strip()
            for line in text.split("## Events", 1)[1].splitlines()
            if line.startswith("- ") and line[2:].strip() != "(none)"
        ]
    gates = {}
    for m in _GATE_STATE_RE.finditer(text):
        gates[m.group(1).upper()] = {
            "status": m.group(2) if m.group(2) in _GATE_STATUSES else "pending",
            "evidence": m.group(3),
            "updated": m.group(4),
        }
    return {
        "status": status,
        "iterations": iterations,
        "review": review,
        "waves": waves,
        "gates": gates,
        "events": events,
    }


def _save_state(spec_dir: Path, state: dict) -> None:
    numbers = sorted(set(state["waves"]) | set(_parse_waves(spec_dir)))
    out = [
        f"# Delivery Loop — {spec_dir.name}",
        "",
        "<!-- generated by ship_loop — do not edit; "
        "LOOP.state.json is the machine-readable projection -->",
        "",
        f"Status: {state['status']}",
        f"Iterations: {state['iterations']}",
        f"Review: {state.get('review') or 'required'}",
        f"Updated: {_now()}",
        "",
        "| Wave | Status | Branch | PR | Evidence | Updated |",
        "|------|--------|--------|----|----------|---------|",
    ]
    for w in numbers:
        row = state["waves"].get(w, {})
        ev = row.get("evidence", "—")
        if row.get("bundle"):
            ev = f"{ev} · evidence:{row['bundle']}"
        out.append(
            f"| {w} | {row.get('status', 'pending')} | {row.get('branch', '—')} "
            f"| {row.get('pr', '—')} | {ev} "
            f"| {row.get('updated', '—')} |"
        )
    gate_numbers = sorted(
        set(state.get("gates", {})) | set(_parse_gates(spec_dir)),
        key=lambda g: int(g[1:]) if g[1:].isdigit() else 10**6,
    )
    if gate_numbers:
        out += [
            "",
            "## Gates",
            "",
            "| Gate | Status | Evidence | Updated |",
            "|------|--------|----------|---------|",
        ]
        for gid in gate_numbers:
            row = state["gates"].get(gid, {})
            out.append(
                f"| {gid} | {row.get('status', 'pending')} "
                f"| {row.get('evidence', '—')} | {row.get('updated', '—')} |"
            )
    out += ["", "## Events", ""]
    out += [f"- {e}" for e in state["events"][-200:]] or ["- (none)"]
    md_tmp = spec_dir / "LOOP.md.tmp"
    md_tmp.write_text("\n".join(out) + "\n")
    md_tmp.replace(spec_dir / "LOOP.md")

    payload = {
        "feature": spec_dir.name,
        "status": state["status"],
        "iterations": state["iterations"],
        "review": state.get("review") or "required",
        "updated": _now(),
        "waves": {str(w): state["waves"][w] for w in sorted(state["waves"])},
        "gates": state.get("gates", {}),
        "events": state["events"][-200:],
    }
    tmp = spec_dir / "LOOP.state.json.tmp"
    tmp.write_text(json.dumps(payload, indent=2) + "\n")
    tmp.replace(spec_dir / "LOOP.state.json")


def _wave(state: dict, n: int) -> dict:
    return state["waves"].setdefault(
        n, {"status": "pending", "branch": "—", "pr": "—", "evidence": "—",
            "bundle": "", "updated": "—"}
    )


def _gate(state: dict, gid: str) -> dict:
    return state["gates"].setdefault(
        gid, {"status": "pending", "evidence": "—", "updated": "—"}
    )


def _event(state: dict, text: str) -> None:
    state["events"].append(f"{_now()} {text}")


# --------------------------------------------------------------------- gates

def _field(block: str, name: str, default: str = "") -> str:
    m = re.search(rf"^-\s*{re.escape(name)}:\s*(.*)$", block, re.M | re.I)
    return m.group(1).strip() if m else default


def _normalize_before(raw: str) -> tuple[str, bool]:
    value = raw.strip().lower()
    if value in _GATE_PHASES:
        return value, True
    m = re.match(r"^(?:wave|w)[:\s]*(\d+)$", value)
    if m:
        return f"wave:{int(m.group(1))}", True
    return raw.strip(), False


def _parse_gates(spec_dir: Path) -> dict[str, dict]:
    """Gate definitions from GATES.md, keyed by id (G1, G2, ...)."""
    text = _read(spec_dir / "GATES.md")
    gates: dict[str, dict] = {}
    matches = list(_GATE_RE.finditer(text))
    for i, m in enumerate(matches):
        gid = m.group(1).upper()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        block = text[m.end():end]
        gtype = _field(block, "Type", "decision").lower()
        if gtype not in _GATE_TYPES:
            gtype = "decision"
        resolver = _field(block, "Resolver", "").lower()
        if resolver not in ("agent", "human"):
            resolver = "agent" if gtype in _AGENT_GATE_TYPES else "human"
        blocking_raw = _field(block, "Blocking", "yes").lower()
        before, valid = _normalize_before(_field(block, "Before", "spec"))
        gates[gid] = {
            "id": gid,
            "title": m.group(2).strip(),
            "before": before,
            "before_valid": valid,
            "type": gtype,
            "owner": _field(block, "Owner", "unassigned"),
            "resolver": resolver,
            "blocking": blocking_raw not in ("no", "false", "advisory"),
            "check": _field(block, "Check", "manual").strip(),
            "why": _field(block, "Why", ""),
        }
    return gates


def _filled_decision_review(path: Path) -> bool:
    """True when DECISION-REVIEW.md has a completed verdict block.

    Requires a single-value VERDICT plus substantive STEELMAN,
    SMALLEST NEXT STEP and REVISIT TRIGGER entries — the template's
    `ACCEPT | REVISE | ...` alternation and `<...>` placeholders do not
    count. The verdict stays advisory; this only proves the challenger
    actually ran.
    """
    text = _read(path)
    verdict = re.search(
        r"^\s*VERDICT:\s*(?:ACCEPT|REVISE|REVISIT|SPLIT)\b([^\n|]*)$",
        text,
        re.M | re.I,
    )
    if not verdict:
        return False
    for field in ("STEELMAN", "SMALLEST NEXT STEP", "REVISIT TRIGGER"):
        m = re.search(
            rf"^\s*{re.escape(field)}:\s*(.+?)\s*$", text, re.M | re.I
        )
        if not m:
            return False
        value = m.group(1).strip()
        if "|" in value or re.fullmatch(r"<[^>]*>", value):
            return False
    return True


def _check_target(check: str) -> tuple[str, str]:
    """(repo-relative path, section) for `file:`/`section:` gate checks."""
    payload = check.split(":", 1)[1].strip()
    if "#" in payload:
        rel, section = payload.rsplit("#", 1)
        return rel.strip(), section.strip()
    return payload, ""


def _maturity_problems(path: Path) -> list[str]:
    """Shallow maturity gaps for an EXAMPLES.feature gate check (D020)."""
    tier = declared_tier(_read(path.parent / "DOMAIN.md"))
    ok, problems = maturity_status(_read(path), tier)
    return [] if ok else problems


def _experience_tier(spec_path: Path) -> str | None:
    """DOMAIN.md tier beside a SPEC.md, or None when the file is absent."""
    domain = spec_path.parent / "DOMAIN.md"
    return domain_tier(_read(domain)) if domain.is_file() else None


def _gate_effective(gate: dict, state: dict, root: Path) -> tuple[str, str]:
    """(effective status, evidence) — `stale` means met but evidence vanished."""
    row = state["gates"].get(gate["id"], {})
    status = row.get("status", "pending")
    evidence = row.get("evidence", "—")
    if status == "waived":
        return "waived", evidence
    check = gate["check"].lower()
    if status == "met" and (check.startswith("file:") or check.startswith("section:")):
        rel, section = _check_target(gate["check"])
        path = root / rel if rel else Path("")
        if not rel or not path.exists():
            return "stale", evidence
        if path.name == "DECISION-REVIEW.md" and not _filled_decision_review(path):
            return "stale", evidence
        if path.name == "DOMAIN.md" and not domain_status(_read(path))[0]:
            return "stale", evidence
        if path.name == "EXAMPLES.feature" and _maturity_problems(path):
            return "stale", evidence
        if check.startswith("file:") and path.name == "SPEC.md":
            if not value_contract_status(_read(path))[0]:
                return "stale", evidence
        if check.startswith("section:"):
            tier = (
                _experience_tier(path)
                if section.strip().lower() == "experience" else None
            )
            if not section_status(_read(path), section, tier=tier)[0]:
                return "stale", evidence
    if status in ("met", "failed"):
        return status, evidence
    return "pending", evidence


def _phase_rank(phase: str) -> int:
    if phase == "spec":
        return 10
    if phase == "plan":
        return 20
    if phase.startswith("wave:"):
        try:
            return 30 + int(phase.split(":", 1)[1])
        except ValueError:
            return 30
    if phase == "validate":
        return 1000
    if phase == "finish":
        return 1001
    return 10**6


def _blocking_gates(spec_dir: Path, state: dict, phase: str, root: Path) -> list[tuple[dict, str]]:
    """Blocking gates due at or before `phase` that are not met/waived.

    Overdue gates keep blocking: filling artifacts out of order must not let a
    pending `Before: spec` gate slip past by jumping straight to a wave.
    """
    out = []
    limit = _phase_rank(phase)
    for gate in _parse_gates(spec_dir).values():
        if not gate["blocking"]:
            continue
        if not gate["before_valid"]:
            out.append((gate, "invalid"))
            continue
        if _phase_rank(gate["before"]) > limit:
            continue
        status, _ = _gate_effective(gate, state, root)
        if status in ("pending", "failed", "stale"):
            out.append((gate, status))
    return out


def _phase_label(phase: str) -> str:
    if phase.startswith("wave:"):
        return f"starting wave {phase.split(':', 1)[1]}"
    return {
        "spec": "writing the spec",
        "plan": "planning waves",
        "validate": "validation",
        "finish": "closing the feature",
    }.get(phase, phase)


def _gate_directive(root: Path, spec_dir: Path, phase: str, blocking: list[tuple[dict, str]]) -> str:
    rel = _rel(root, spec_dir)
    overdue = any(
        gate["before_valid"] and _phase_rank(gate["before"]) < _phase_rank(phase)
        for gate, _ in blocking
    )
    suffix = " (including overdue)" if overdue else ""
    lines = [
        f"GATE: {len(blocking)} blocking precondition(s) before {_phase_label(phase)}"
        f"{suffix} — {spec_dir.name}",
        "",
    ]
    for gate, status in blocking:
        lines.append(f"- {gate['id']} — {gate['title']}  [{status}]")
        lines.append(
            f"  before {gate['before']} · {gate['type']} · owner {gate['owner']} "
            f"· resolver {gate['resolver']} · check {gate['check']}"
        )
        if gate["why"]:
            lines.append(f"  why: {gate['why']}")
        if status == "invalid":
            lines.append(
                f"  fix: set `- Before:` to spec|plan|wave:<n>|validate|finish "
                f"in `{rel}/GATES.md`"
            )
        elif status == "stale":
            lines.append("  fix: the evidence no longer satisfies the gate — restore it or re-record the gate")
        elif gate["resolver"] == "agent":
            hint = "create the artifact" if gate["type"] in ("artifact", "data") else "run the check"
            gcheck = gate["check"].lower()
            if gcheck.endswith("domain.md"):
                hint = "fill DOMAIN.md — tier, glossary, bounded contexts, aggregates (D019)"
            elif gcheck.endswith("examples.feature"):
                hint = (
                    "stage EXAMPLES.feature — @w<N> plus one new @m-failure/"
                    "@m-ownership/@m-data/@m-ux/@m-outcome axis per wave, each "
                    "in a dedicated scenario, or reasoned N/A (D020)"
                )
            elif gcheck.startswith("section:"):
                hint = (
                    f"fill `## {gate['check'].rsplit('#', 1)[-1]}` in the checked "
                    "file (D019)"
                )
            elif gcheck.endswith("spec.md"):
                hint = "fill `## Value contract` in SPEC.md (D017)"
            lines.append(f"  next (agent): {hint}, then record it:")
            lines.append(
                f"    python -m openharness run ship_loop --action=gate --spec_dir={rel} "
                f"--gate={gate['id']} --status=met --evidence=\"<path or command output>\""
            )
        else:
            lines.append("  next (human): stop and hand this back:")
            lines.append(
                f"    python -m openharness run ship_loop --action=block --spec_dir={rel} "
                f"--note=\"{gate['id']}: <what the human must decide or provide>\""
            )
        lines.append("")
    lines += [
        "Resolve agent-owned gates inline; block for human-owned gates. A waiver is",
        "a human decision and must be recorded, never assumed:",
        "  python -m openharness run ship_loop --action=gate --gate=<G> "
        "--status=waived --waived-by=\"<name>\" --note=\"<reason>\"",
    ]
    return "\n".join(lines)


# ------------------------------------------------------------------ decisions

def _phase_guidance(root: Path) -> str:
    return "\n".join([
        "# Delivery loop — no specs yet",
        "",
        "NEXT: frame the first feature (ship-product phases 1–5).",
        "",
        "1. Facts: `python -m openharness run discover_product --repo_path="
        f"{root}`",
        "2. Read the report + README; propose 3–5 feature themes and score",
        "   value × feasibility × differentiation. In autonomous mode pick the",
        "   highest score and record the choice in SPEC.md → Decisions.",
        "3. Scaffold: `python -m openharness run spec_scaffold --repo_path="
        f"{root} --feature=\"<name>\"`",
        "4. Fill SPEC.md (incl. `## Value contract` with a numeric target,",
        "   `## Experience` — journey/edge states/UX bar/UI pattern/"
        "navigation surface or N/A — reason, and",
        "   `## Decisions` — every one-way-door choice, options + simplest/",
        "   reversible alternative, consequences), DOMAIN.md (tier, glossary,",
        "   bounded contexts, aggregates), EXAMPLES.feature (@w<N> waves plus",
        "   Scenario maturity: one new @m-<axis> case per wave, in a dedicated",
        "   scenario, or reasoned N/A — G4) and BACKLOG.md (user stories, one",
        "   block each). Keep G0–G4; baby steps, not a big-bang wave.",
        "5. Challenge the decisions: `challenge_decision --spec_dir=<dir> --write`,",
        "   decision-challenger fills DECISION-REVIEW.md, record gate G1 met.",
        "6. `python -m openharness run wave_plan --spec_dir="
        f"{root}/specs/<feature>` (after G0 and G1 are met and SPEC-AUDIT passes).",
        "",
        "Then call `ship_loop --action=next` again to start wave 1.",
    ])


def _rel(root: Path, spec_dir: Path) -> str:
    return str(spec_dir.relative_to(root)) if root in spec_dir.parents else str(spec_dir)


def _wave_brief(root: Path, spec_dir: Path, state: dict, n: int, waves: dict) -> str:
    rel = _rel(root, spec_dir)
    lines = [f"NEXT: implement wave {n} — {spec_dir.name}", ""]
    items = waves[n]["items"]
    scenarios = waves[n]["scenarios"]
    if scenarios:
        lines.append("Scenarios proven by this wave:")
        lines += [f"- {s}" for s in scenarios]
        lines.append("")
    if items:
        lines.append("Backlog items:")
        lines += [f"- {i}" for i in items]
        lines.append("")
    lines += [
        "Protocol:",
        f"1. Branch `feat/{spec_dir.name}-w{n}` from the default branch.",
        "2. Write the failing checks first — the scenarios above are the",
        "   acceptance spec; tests cite their names.",
        "3. Implement minimally, matching repo conventions (KISS). If the",
        "   wave introduces a new one-way-door decision (schema, public",
        "   contract, service/module boundary, persistence model), record it",
        "   in SPEC.md → Decisions and run /challenge-decision BEFORE coding;",
        "   a REVISE verdict shapes this wave's scope.",
        "4. Verify locally: build + tests green.",
        "5. One commit series, one PR; wait for CI.",
        "6. Record the outcome:",
        f"   `python -m openharness run ship_loop --action=complete --spec_dir={rel} "
        f"--wave={n} --pr=\"#<n>\" --note=\"<tests N/N, CI green>\"`",
        "",
        "Before implementing, mark it in progress:",
        f"   `python -m openharness run ship_loop --action=start --spec_dir={rel} --wave={n}`",
    ]
    return "\n".join(lines)


def _validate_brief(root: Path, spec_dir: Path) -> str:
    rel = _rel(root, spec_dir)
    return "\n".join([
        f"NEXT: validate {spec_dir.name} (ship-product phase 7)",
        "",
        f"1. `python -m openharness run ship_validate --spec_dir={rel} "
        f"--repo_path={root}`",
        "2. Walk VALIDATION.md's demo script by hand; close real gaps",
        "   (missing checks, unproven scenarios) before declaring done.",
        "3. Refresh the product map:",
        f"   `python -m openharness run product_map --repo_path={root}`",
        "4. Update README/AGENTS.md for what shipped, then mark the feature:",
        f"   `python -m openharness run ship_loop --action=finish --spec_dir={rel}`",
    ])


_AUDIT_VERDICT_RE = re.compile(
    r"^AUDIT:\s*(PASS|CONCERNS|BLOCK)\s*$", re.M | re.I
)


def _audit_status(spec_dir: Path, filename: str) -> str:
    """Review artifact status: missing | unverified | pass | concerns | block.

    `unverified` means the deterministic brief exists but no reviewer filled a
    single-value verdict. The template line (`AUDIT: PASS | CONCERNS | BLOCK`)
    does not count.
    """
    path = spec_dir / filename
    if not path.is_file():
        return "missing"
    match = _AUDIT_VERDICT_RE.search(_read(path))
    return match.group(1).lower() if match else "unverified"


def _audit_brief(root: Path, spec_dir: Path, phase: str, status: str) -> str:
    rel = _rel(root, spec_dir)
    filename = "SPEC-AUDIT.md" if phase == "spec" else "DELIVERY-AUDIT.md"
    why = (
        f"`{rel}/{filename}` is missing"
        if status == "missing"
        else f"`{rel}/{filename}` has no filled verdict"
    )
    lines = [
        f"NEXT: audit the {phase} for {spec_dir.name}",
        "",
        f"{why}. The loop runs with `--review=required`.",
        "",
        "1. Build the deterministic evidence brief:",
        f"   `python -m openharness run review_delivery --repo_path={root} "
        f"--spec_dir={rel} --phase={phase} --write`",
        "2. Give the brief to the `delivery-auditor` subagent. It re-verifies",
        "   every finding against the code, checks the tests assert the",
        "   scenarios, and fills `AUDIT: PASS|CONCERNS|BLOCK`.",
        "3. Fix every confirmed blocker, then re-run and re-audit.",
        "",
        "A `BLOCK` verdict stops the loop. `PASS` or `CONCERNS` lets it",
        "continue; `CONCERNS` must be explicitly accepted.",
    ]
    return "\n".join(lines)


def _audit_block_brief(root: Path, spec_dir: Path, phase: str) -> str:
    rel = _rel(root, spec_dir)
    filename = "SPEC-AUDIT.md" if phase == "spec" else "DELIVERY-AUDIT.md"
    return "\n".join([
        f"AUDIT-BLOCK: {spec_dir.name} — the {phase} audit says BLOCK",
        "",
        f"Read `{rel}/{filename}`. Fix every confirmed blocker, then re-run",
        f"`python -m openharness run ship_validate --spec_dir={rel} "
        f"--repo_path={root}` (delivery) and",
        f"`python -m openharness run review_delivery --repo_path={root} "
        f"--spec_dir={rel} --phase={phase} --write`,",
        "and have the `delivery-auditor` re-review.",
        "",
        "The loop will not continue while the audit says BLOCK. Do not edit",
        "the verdict by hand; fix the delivery or the spec.",
    ])



def _resolve_bundle(root: Path, feature: str, run_id: str) -> Path | None:
    return evidence_bundles.resolve_bundle(root, feature, run_id)


def _evidence_error(
    root: Path,
    feature: str,
    wave: int | None = None,
    required_waves: set[int] | None = None,
    bundle: str = "",
) -> str:
    """ADR 0007: completion is proven only by verifying evidence bundles.

    `wave=N` requires a bundle recorded for that wave. Feature close-out
    (`wave=None`) accepts a feature-level bundle (`wave` 0/None) or, when
    `required_waves` is given, one verified bundle for every done wave —
    a single later-wave bundle must not prove the whole feature. `bundle`
    pins the check to one run id instead of "any verifying bundle".
    """
    roots = [
        evidence_bundles.bundle_root(root),
        evidence_bundles.bundle_root(root, tracked=True),
    ]
    pinned = None
    if bundle.strip():
        pinned = _resolve_bundle(root, feature, bundle)
        if pinned is None:
            return (
                f"ERROR: --bundle={bundle.strip()} does not resolve to an "
                f"evidence bundle for {feature!r} under {roots[0]} or "
                f"{roots[1]}."
            )
    rejected: list[str] = []
    covered: set[int] = set()
    if pinned is not None:
        run_list = [pinned]
    else:
        run_list = []
        for base in roots:
            feature_dir = base / feature
            if feature_dir.is_dir():
                run_list += sorted(
                    (b for b in feature_dir.iterdir() if b.is_dir()),
                    key=lambda b: b.name,
                    reverse=True,  # newest run first: the run just captured matches
                )
    for bundle in run_list:
        if not (bundle / "evidence.json").is_file():
            continue
        if not (bundle / "index.html").is_file():
            rejected.append(f"{bundle.name}: not rendered (no index.html)")
            continue
        try:
            manifest = evidence_bundles.load(bundle)
        except evidence_bundles.EvidenceError as ex:
            rejected.append(f"{bundle.name}: invalid manifest ({ex})")
            continue
        recorded_wave = manifest.get("wave")
        if wave is not None and recorded_wave != wave:
            rejected.append(
                f"{bundle.name}: records wave {recorded_wave}, not wave {wave}"
            )
            continue
        report = evidence_bundles.verify(bundle, repo=root)
        if not report.ok:
            why = "; ".join(f.message for f in report.errors[:2])
            rejected.append(f"{bundle.name}: verify failed ({why})")
            continue
        proof = evidence_bundles.tdd_proof(manifest)
        if not proof["ok"]:
            why = "; ".join(proof["problems"][:3])
            rejected.append(f"{bundle.name}: TDD proof incomplete ({why})")
            continue
        if wave is not None or required_waves is None:
            return ""
        if recorded_wave in (None, 0):
            return ""
        if recorded_wave in required_waves:
            covered.add(recorded_wave)
            continue
        rejected.append(
            f"{bundle.name}: records wave {recorded_wave}, "
            "not required for finish"
        )

    if required_waves is not None:
        missing = sorted(w for w in required_waves if w not in covered)
        if not missing:
            return ""
        what = f"waves {', '.join(map(str, missing))} of {feature!r}"
    else:
        what = f"wave {wave}" if wave is not None else "this feature"
    lines = [
        f"ERROR: no verified evidence bundle for {what} — "
        "a wave is not proven by a sentence.",
        f"Looked in {roots[0]} and {roots[1]}.",
    ]
    if rejected:
        lines.append("Rejected:")
        lines += [f"  - {r}" for r in rejected[:5]]
        if len(rejected) > 5:
            lines.append(f"  - … {len(rejected) - 5} more")
    lines += [
        "Capture a bundle for this wave, then render and verify it:",
        f"  python -m openharness run harness_evidence --action=new --repo={root} "
        f"--feature={feature} --wave={wave if wave is not None else '<N>'}",
        "  ... --action=step for build/tests; --action=attach for screenshots "
        "(UI waves: one per scenario touched) ...\n"
        "  TDD is required: record `--action=step --tdd=red --expected-failure` "
        "for the failing test run, `--tdd=green` once it passes, and "
        "`--tdd=refactor` for the post-cleanup suite re-run ...\n"
        f"  ... --action=render --repo={root} --feature={feature}\n"
        f"  ... --action=verify --repo={root} --feature={feature}",
        "The bundle must cover this wave, verify clean and record the commit now "
        "checked out. `--tracked` on `new` stores it under `evidence/` instead "
        "of the scratch root. For UI media (screenshots, recordings, log "
        "summaries) create a companion `--kind=walkthrough` bundle — it stays "
        "local and never satisfies a gate.",
        "The harness does not drive browsers — produce screenshots with "
        "Playwright/manual capture and attach them.",
    ]
    return "\n".join(lines)


def _manual_acs(text: str) -> set[int]:
    """AC numbers with a substantive `## Manual verification` entry."""
    m = _MANUAL_SECTION_RE.search(text)
    if not m:
        return set()
    rest = text[m.end():]
    nxt = re.search(r"^##\s+", rest, re.M)
    block = rest[:nxt.start()] if nxt else rest
    out = set()
    for line in block.splitlines():
        am = _MANUAL_AC_RE.match(line)
        # The entry must say what was run and observed — a bare "AC 3"
        # marker is not verification.
        if am and len(am.group(2)) >= 10:
            out.add(int(am.group(1)))
    return out


def _unproven_acs(spec_dir: Path) -> tuple[int, list[int]]:
    """(row count, unproven AC numbers) from VALIDATION.md.

    An AC row is proven by strong test evidence (a file name, not the
    `(weak)` token-match marker or a `—` placeholder). Rows without it are
    unproven unless `## Manual verification` records the AC.
    """
    text = _read(spec_dir / "VALIDATION.md")
    manual = _manual_acs(text)
    rows = 0
    unproven = []
    for m in _VALIDATION_ROW_RE.finditer(text):
        rows += 1
        ev = m.group(5).strip()
        placeholder = not ev or bool(_PLACEHOLDER_EV_RE.match(ev))
        weak = ev.lower().startswith("(weak)")
        if (placeholder or weak) and int(m.group(1)) not in manual:
            unproven.append(int(m.group(1)))
    return rows, unproven


def _decide(
    root: Path, spec_dir: Path, state: dict, waves: dict,
    review: str = "required",
) -> str:
    missing = [
        name for name in ("SPEC.md", "EXAMPLES.feature", "BACKLOG.md")
        if not (spec_dir / name).is_file()
    ]
    if missing:
        blocked = _blocking_gates(spec_dir, state, "spec", root)
        if blocked:
            return _gate_directive(root, spec_dir, "spec", blocked)
        return "\n".join([
            f"NEXT: complete the spec for {spec_dir.name}",
            "",
            f"Missing: {', '.join(missing)}",
            f"Run `python -m openharness run spec_scaffold --repo_path={root} "
            f"--feature=\"{spec_dir.name}\"` (existing files are kept), then fill",
            "the artifacts: problem/users/scope/acceptance criteria in SPEC.md,",
            "observable Gherkin scenarios with @w<N> tags in EXAMPLES.feature,",
            "and user stories in BACKLOG.md.",
        ])
    if not waves:
        blocked = _blocking_gates(spec_dir, state, "plan", root)
        if blocked:
            return _gate_directive(root, spec_dir, "plan", blocked)
        if review == "required":
            status = _audit_status(spec_dir, "SPEC-AUDIT.md")
            if status in ("missing", "unverified"):
                return _audit_brief(root, spec_dir, "spec", status)
            if status == "block":
                return _audit_block_brief(root, spec_dir, "spec")
        return "\n".join([
            f"NEXT: plan waves for {spec_dir.name}",
            "",
            f"`python -m openharness run wave_plan --spec_dir="
            f"{spec_dir.relative_to(root) if root in spec_dir.parents else spec_dir}`",
            "",
            "Fix any dependency/retag warnings in BACKLOG.md, re-run until clean.",
        ])

    for n in sorted(waves):
        if _wave(state, n)["status"] == "in-progress":
            return "\n".join([
                f"NEXT: resume wave {n} — {spec_dir.name}",
                "",
                "The wave is recorded in progress. Re-read the branch/PR in",
                f"`{spec_dir.name}/LOOP.md`, finish the checks, then record the",
                "outcome with `--action=complete` (or `--action=block` if stuck).",
                "",
                _wave_brief(root, spec_dir, state, n, waves),
            ])

    pending = [n for n in sorted(waves) if _wave(state, n)["status"] != "done"]
    if pending:
        phase = f"wave:{pending[0]}"
        blocked = _blocking_gates(spec_dir, state, phase, root)
        if blocked:
            return _gate_directive(root, spec_dir, phase, blocked)
        if review == "required" and not any(
            _wave(state, w)["status"] == "done" for w in waves
        ):
            # The spec audit is a precondition for wave 1, not only for
            # planning: a plan written without it must not reach code.
            audit = _audit_status(spec_dir, "SPEC-AUDIT.md")
            if audit in ("missing", "unverified"):
                return _audit_brief(root, spec_dir, "spec", audit)
            if audit == "block":
                return _audit_block_brief(root, spec_dir, "spec")
        warnings = _wave_warnings(spec_dir)
        if warnings:
            rel = _rel(root, spec_dir)
            lines = [
                f"NEXT: fix wave-plan warnings for {spec_dir.name}",
                "",
                "WAVES.md still carries unresolved warnings:",
            ]
            lines += [f"- {w}" for w in warnings]
            lines += [
                "",
                "Fix BACKLOG.md / EXAMPLES.feature, re-run",
                f"`python -m openharness run wave_plan --spec_dir={rel}`,",
                "then call `ship_loop --action=next` again.",
            ]
            return "\n".join(lines)
        return _wave_brief(root, spec_dir, state, pending[0], waves)

    if not (spec_dir / "VALIDATION.md").is_file():
        blocked = _blocking_gates(spec_dir, state, "validate", root)
        if blocked:
            return _gate_directive(root, spec_dir, "validate", blocked)
        return _validate_brief(root, spec_dir)

    blocked = _blocking_gates(spec_dir, state, "finish", root)
    if blocked:
        return _gate_directive(root, spec_dir, "finish", blocked)

    rows, unproven = _unproven_acs(spec_dir)
    if rows == 0 or unproven:
        detail = (
            "no traceability rows parsed — re-run ship_validate"
            if rows == 0
            else f"unproven: {', '.join(f'AC{n}' for n in unproven)}"
        )
        return "\n".join([
            f"NEXT: prove acceptance criteria for {spec_dir.name}",
            "",
            f"VALIDATION.md — {detail}.",
            "Weak token matches and '—' are not proof. Add scenario-named",
            "test evidence (re-run `ship_validate`) or record each AC under",
            "`## Manual verification` with the command run and result.",
        ])

    done_waves = {n for n in waves if _wave(state, n)["status"] == "done"}
    ev_err = _evidence_error(root, spec_dir.name, required_waves=done_waves)
    if ev_err:
        return "\n".join([
            f"NEXT: record finish evidence for {spec_dir.name}",
            "",
            ev_err,
        ])
    if review == "required":
        status = _audit_status(spec_dir, "DELIVERY-AUDIT.md")
        if status in ("missing", "unverified"):
            return _audit_brief(root, spec_dir, "delivery", status)
        if status == "block":
            return _audit_block_brief(root, spec_dir, "delivery")
    return "FEATURE-DONE"


def _summary(
    root: Path, spec_dir: Path, state: dict, waves: dict, budget: int,
    review: str = "required",
) -> str:
    done = sum(1 for w in waves if _wave(state, w)["status"] == "done")
    progress = sum(1 for w in waves if _wave(state, w)["status"] == "in-progress")
    gates = _parse_gates(spec_dir)
    gate_text = ""
    if gates:
        met = sum(
            1 for g in gates.values()
            if _gate_effective(g, state, root)[0] in ("met", "waived")
        )
        pending = sum(
            1 for g in gates.values()
            if g["blocking"] and _gate_effective(g, state, root)[0] in ("pending", "failed", "stale")
        )
        gate_text = f" · gates {met}/{len(gates)} met"
        if pending:
            gate_text += f" ({pending} blocking pending)"
    review_text = ""
    if review == "required":
        spec = _audit_status(spec_dir, "SPEC-AUDIT.md")
        delivery = _audit_status(spec_dir, "DELIVERY-AUDIT.md")
        review_text = f" · review spec:{spec} delivery:{delivery}"
    return (
        f"Feature: `{spec_dir.name}` · status {state['status']} · "
        f"iteration {state['iterations']}/{budget} · "
        f"waves {done}/{len(waves)} done"
        + (f", {progress} in progress" if progress else "")
        + gate_text
        + review_text
    )


def _compliance_report(root: Path, dirs: list[Path]) -> str:
    """Read-only snapshot: does each loop satisfy the current contract?

    `done-compliant` means review=required with filled non-BLOCK audits,
    proven ACs and verifying evidence. `done-legacy` means the feature
    finished before enforcement (advisory/unrecorded review or missing
    audit verdicts) — treat as unverified, not compliant. `done-attention`
    means required-mode artifacts exist but something fails today.
    """
    lines = [
        "# Loop compliance",
        "",
        "Facts from LOOP.* state and spec artifacts; nothing was written.",
        "`done-legacy` = finished before audit/evidence enforcement —",
        "unverified, not compliant. `done-attention` = required-mode loop",
        "with a current failure (unproven ACs, missing bundle, BLOCK).",
        "",
        "| Feature | Status | Review | Spec audit | Delivery audit | ACs | Evidence | Verdict |",
        "|---|---|---|---|---|---|---|---|",
    ]
    counts = {"done-compliant": 0, "done-legacy": 0, "done-attention": 0,
              "running": 0, "blocked": 0}
    for d in dirs:
        state = _load_state(d)
        waves = _parse_waves(d)
        review_mode = state.get("review") or "—"
        spec_audit = _audit_status(d, "SPEC-AUDIT.md")
        del_audit = _audit_status(d, "DELIVERY-AUDIT.md")
        val = d / "VALIDATION.md"
        if val.is_file():
            rows, unproven = _unproven_acs(d)
            acs = f"{rows - len(unproven)}/{rows} proven"
            acs_bad = rows == 0 or bool(unproven)
        else:
            acs, acs_bad = "missing", True
        done_waves = {n for n in waves if _wave(state, n)["status"] == "done"}
        ev_err = (_evidence_error(root, d.name, required_waves=done_waves)
                  if done_waves else "")
        evidence = "ok" if not ev_err else "missing"

        status = state["status"]
        if status != "done":
            verdict = status
        elif review_mode != "required":
            verdict = "done-legacy"
        elif spec_audit in ("missing", "unverified") or del_audit in ("missing", "unverified"):
            verdict = "done-legacy"
        elif (spec_audit == "block" or del_audit == "block" or acs_bad
              or evidence == "missing"):
            verdict = "done-attention"
        else:
            verdict = "done-compliant"
        counts[verdict] = counts.get(verdict, 0) + 1
        lines.append(
            f"| `{d.name}` | {status} | {review_mode} | {spec_audit} | "
            f"{del_audit} | {acs} | {evidence} | **{verdict}** |"
        )
    lines += [
        "",
        "Summary: " + " · ".join(f"{k}: {v}" for k, v in counts.items() if v),
    ]
    return "\n".join(lines)


# --------------------------------------------------------------------- skill

@skill
def ship_loop(
    repo_path: str = ".",
    spec_dir: str = "",
    action: str = "next",
    wave: int = 0,
    note: str = "",
    pr: str = "",
    bundle: str = "",
    branch: str = "",
    gate: str = "",
    status: str = "",
    evidence: str = "",
    waived_by: str = "",
    max_iterations: int = 25,
    review: str = "",
    force: bool = False,
    offline: bool = False,
) -> str:
    """Drive one delivery-loop iteration: report the next action and record wave/gate outcomes.

    Actions: `next` (default; increments the iteration counter and prints the
    next action or DONE/BLOCKED/GATE/STOP), `status` (same without incrementing),
    `start` (mark a wave in progress), `complete` (mark it done with evidence),
    `gate` (record a precondition as met/waived/failed/pending), `block` (stop
    the loop with a reason), `resume` (clear blocked), `reset` (clear wave
    state), `finish` (mark a validated feature done), `reconcile` (alias
    `check`; compare LOOP's claims with git and GitHub and raise on drift).

    Gates are preconditions declared in `specs/<feature>/GATES.md`; their
    status is recorded in `LOOP.md`. A blocking gate prevents the phase it is
    attached to (`spec`, `plan`, `wave:<n>`, `validate`, `finish`).

    State is `specs/<feature>/LOOP.md`; the plan stays in WAVES.md. The agent
    executes the action — the harness never launches agents (D001).

    Params:
      repo_path: Repository root containing specs/.
      spec_dir: Feature dir; defaults to the first unfinished feature.
      action: next|status|start|complete|gate|block|resume|reset|finish|reconcile.
      wave: Wave number for start/complete/reset.
      note: Evidence (complete), reason (block), or waiver/failure reason (gate).
      pr: PR reference recorded on complete.
      bundle: Proof-bundle run id for `complete` — pins completion to one
        verified bundle instead of "any verifying bundle"; recorded on the
        wave row as `bundle`.
      branch: Branch name recorded on start (default feat/<feature>-w<N>).
      gate: Gate id for `gate` (e.g. G1).
      status: Gate status for `gate`: pending|met|waived|failed.
      evidence: Proof recorded when a gate is marked met — `evidence:<run-id>`
        pins it to a verified proof bundle under either evidence root.
      waived_by: Human who approved a waiver (required with `--status=waived`).
      max_iterations: Hard stop after this many `next` calls (default 25).
      review: `required` (default) or `advisory`. When required, the loop
        refuses to plan waves until `SPEC-AUDIT.md` has a filled verdict,
        refuses to start wave 1 until the spec audit passes, and refuses to
        finish until `DELIVERY-AUDIT.md` has one. A `BLOCK` verdict stops
        the loop. `advisory` keeps existing loops working and never
        enforces the audit. The mode is persisted in loop state once a
        mutating action records it; pass `--review` again to change it.
      force: Allow out-of-order start/complete or a full reset.
      offline: For `reconcile` only — check git facts and skip GitHub, so
        PR/CI claims are reported as unverified instead of quietly assumed.
    """
    budget = max(1, int(max_iterations))
    if review not in ("", "advisory", "required"):
        return "ERROR: --review must be advisory|required"
    root = Path(repo_path).resolve()
    if not root.is_dir():
        return f"ERROR: {repo_path} is not a directory"
    if action not in (
        "next", "status", "compliance", "start", "complete", "gate",
        "block", "resume", "reset", "finish", "reconcile", "check",
    ):
        return (
            f"ERROR: unknown action {action!r} "
            "(next|status|compliance|start|complete|gate|block|resume|reset|finish|reconcile)"
        )

    dirs = _feature_dirs(root)
    explicit = bool(spec_dir)
    if explicit:
        d = Path(spec_dir)
        if not d.is_absolute():
            d = (root / d).resolve()
        if not d.is_dir():
            return f"ERROR: spec_dir {spec_dir} not found"
        dirs = [d]
    elif not dirs:
        return _phase_guidance(root)

    if action == "compliance":
        # Read-only corpus audit: which done loops actually satisfy the
        # current review/evidence contract vs which predate it.
        return _compliance_report(root, dirs)

    if action != "next" and action != "status":
        d = dirs[0] if explicit else next(
            (x for x in dirs if _load_state(x)["status"] != "done"), dirs[0]
        )
        state = _load_state(d)
        waves = _parse_waves(d)
        review = review or state.get("review") or "required"
        state["review"] = review

        if action in ("reconcile", "check"):
            # Read-only: the record is the claim, git and GitHub are the truth.
            from openharness import verify

            findings = verify.reconcile(
                repo=root,
                wave_state=state["waves"],
                plan_waves=sorted(waves),
                feature_status=state["status"],
                offline=offline,
            )
            info = [f for f in findings if f.severity == "info"]
            warnings = [f for f in findings if f.severity == "warning"]
            drift = [f for f in findings if f.severity == "drift"]
            unverified = [f for f in findings if f.severity == "unverified"]

            report = [
                f"# Reconcile — {d.name}",
                "",
                "Facts: git + GitHub. Claims: LOOP.md / LOOP.state.json. Nothing was written.",
                "",
            ]
            if info:
                report.extend(f.render() for f in info)
            elif not drift and not unverified:
                report.append("- no completed or in-progress wave to check")
            if warnings:
                report += ["", "True right now, not drift:"]
                report.extend(f.render() for f in warnings)

            if not drift and not unverified:
                report += ["", "OK — LOOP state matches git and GitHub."]
                return "\n".join(report)

            report.append("")
            if drift:
                report.append(f"DRIFT ({len(drift)}) — the record contradicts reality:")
                report.extend(f.render() for f in drift)
                report.append("")
            if unverified:
                report.append(f"UNVERIFIED ({len(unverified)}) — reality could not be checked:")
                report.extend(f.render() for f in unverified)
                report.append("")
            waves_in_drift = sorted(
                int(f.subject.split()[1])
                for f in drift
                if f.subject.startswith("wave ") and f.subject.split()[1].isdigit()
            )
            if waves_in_drift:
                resets = ", ".join(f"--action=reset --wave={n}" for n in waves_in_drift)
                report.append(
                    f"Fix the record (`{resets}`, then redo the wave) or the world "
                    "(merge the PR, push the branch), then reconcile again."
                )
            else:
                report.append(
                    "Fix the record or the world, then reconcile again."
                )
            raise SkillError("\n".join(report))

        if action == "gate":
            gates = _parse_gates(d)
            gid = gate.strip().upper()
            if not gid:
                return "ERROR: --gate is required (e.g. --gate=G1)"
            if gid not in gates:
                return f"ERROR: gate {gid} is not defined in {_rel(root, d)}/GATES.md"
            if status not in _GATE_STATUSES:
                return "ERROR: --status must be pending|met|waived|failed"
            g = gates[gid]
            row = _gate(state, gid)
            if status == "met":
                if not evidence.strip():
                    return "ERROR: --evidence is required to mark a gate met"
                gcheck = g["check"].lower()
                if gcheck.startswith("file:") or gcheck.startswith("section:"):
                    rel, section = _check_target(g["check"])
                    path = root / rel if rel else Path("")
                    if not rel or not path.exists():
                        return f"ERROR: evidence file `{rel}` does not exist — create it first"
                    if path.name == "DECISION-REVIEW.md" and not _filled_decision_review(path):
                        return (
                            "ERROR: DECISION-REVIEW.md has no completed verdict "
                            "block — run /challenge-decision and have "
                            "decision-challenger fill VERDICT, STEELMAN, "
                            "SMALLEST NEXT STEP and REVISIT TRIGGER first"
                        )
                    if path.name == "DOMAIN.md":
                        ok, problems = domain_status(_read(path))
                        if not ok:
                            return (
                                "ERROR: DOMAIN.md has no filled domain model — "
                                + ", ".join(problems[:4])
                                + ". Fill the tier and every section before "
                                "marking this gate met (D019/D021)"
                            )
                    if path.name == "EXAMPLES.feature":
                        problems = _maturity_problems(path)
                        if problems:
                            return (
                                "ERROR: EXAMPLES.feature has no staged scenario "
                                "maturity — "
                                + ", ".join(problems[:4])
                                + ". Cover one new @m-<axis> per wave in a "
                                "dedicated scenario or justify with "
                                "`Maturity N/A: @m-<axis> — <reason>` (D020)"
                            )
                    if gcheck.startswith("file:") and path.name == "SPEC.md":
                        ok, problems = value_contract_status(_read(path))
                        if not ok:
                            return (
                                "ERROR: SPEC.md has no filled value contract — "
                                + ", ".join(problems[:3])
                                + ". Fill all fields with a measurable target "
                                "before marking this gate met (D017)"
                            )
                    if gcheck.startswith("section:"):
                        tier = (
                            _experience_tier(path)
                            if section.strip().lower() == "experience" else None
                        )
                        ok, problems = section_status(
                            _read(path), section, tier=tier
                        )
                        if not ok:
                            return (
                                f"ERROR: {path.name} has no filled `## {section}` — "
                                + ", ".join(problems[:4])
                                + ". Fill it (or declare `N/A — <reason>`) "
                                "before marking this gate met (D019)"
                            )
                ev = evidence.strip()
                if ev.lower().startswith("evidence:"):
                    rid = ev.split(":", 1)[1].strip()
                    bdir = _resolve_bundle(root, d.name, rid)
                    if bdir is None:
                        return (
                            f"ERROR: evidence bundle `{rid}` not found for "
                            f"{d.name} under either evidence root"
                        )
                    try:
                        bman = evidence_bundles.load(bdir)
                    except evidence_bundles.EvidenceError as ex:
                        return f"ERROR: evidence bundle `{rid}` invalid ({ex})"
                    if bman.get("kind") == "walkthrough":
                        return (
                            "ERROR: walkthrough bundles are companion media, "
                            "not gate evidence — bind a proof bundle"
                        )
                    rep = evidence_bundles.verify(bdir, repo=root)
                    if not rep.ok:
                        why = "; ".join(f.message for f in rep.errors[:2])
                        return (
                            f"ERROR: evidence bundle `{rid}` fails verify "
                            f"({why})"
                        )
                row.update({"status": "met", "evidence": _clean(evidence), "updated": _now()})
                _event(state, f"gate {gid} met: {_clean(evidence)}")
            elif status == "waived":
                if not waived_by.strip() or not note.strip():
                    return "ERROR: --waived-by and --note (reason) are required to waive a gate"
                row.update({
                    "status": "waived",
                    "evidence": _clean(f"waived by {waived_by}: {note}"),
                    "updated": _now(),
                })
                _event(state, f"gate {gid} waived by {_clean(waived_by)}: {_clean(note)}")
            elif status == "failed":
                reason = note.strip() or evidence.strip()
                if not reason:
                    return "ERROR: --note or --evidence is required to mark a gate failed"
                row.update({"status": "failed", "evidence": _clean(reason), "updated": _now()})
                _event(state, f"gate {gid} failed: {_clean(reason)}")
            else:
                row.update({"status": "pending", "evidence": "—", "updated": _now()})
                _event(state, f"gate {gid} reset to pending")
            _save_state(d, state)
            return (
                f"Gate {gid} {status}.\n\n" + _summary(root, d, state, waves, budget, review)
                + "\n\n" + _decide(root, d, state, waves, review)
            )

        if action == "start":
            if not wave:
                return "ERROR: --wave is required"
            if not waves:
                return "ERROR: WAVES.md has no waves — run wave_plan first"
            if wave not in waves:
                return f"ERROR: wave {wave} is not in WAVES.md ({', '.join(map(str, waves))})"
            for earlier in sorted(w for w in waves if w < wave):
                if _wave(state, earlier)["status"] != "done" and not force:
                    return f"ERROR: wave {earlier} is not done — finish it first (or --force)"
            blocked = _blocking_gates(d, state, f"wave:{wave}", root)
            if blocked:
                return _gate_directive(root, d, f"wave:{wave}", blocked)
            if _wave(state, wave)["status"] == "done" and not force:
                return f"ERROR: wave {wave} is already done (or --force)"
            row = _wave(state, wave)
            row.update({
                "status": "in-progress",
                "branch": _clean(branch) if branch else f"feat/{d.name}-w{wave}",
                "updated": _now(),
            })
            state["status"] = "running"
            _event(state, f"start wave {wave} on {row['branch']}")
            _save_state(d, state)
            return f"Recorded wave {wave} in progress (`{row['branch']}`).\n\n" + _summary(root, d, state, waves, budget, review)

        if action == "complete":
            if not wave:
                return "ERROR: --wave is required"
            if waves and wave not in waves:
                return f"ERROR: wave {wave} is not in WAVES.md"
            if not note.strip():
                return "ERROR: --note is required — record the evidence (tests, CI, demo)"
            ev_err = _evidence_error(root, d.name, wave, bundle=bundle)
            if ev_err and not force:
                return ev_err
            row = _wave(state, wave)
            if row["status"] != "in-progress" and not force:
                return f"ERROR: wave {wave} is {row['status']}, not in-progress (or --force)"
            pinned = _resolve_bundle(root, d.name, bundle) if bundle.strip() else None
            row.update({
                "status": "done",
                "pr": _clean(pr) if pr else row.get("pr", "—"),
                "evidence": _clean(note),
                "bundle": pinned.name if pinned else row.get("bundle", ""),
                "updated": _now(),
            })
            _event(state, f"complete wave {wave}" + (f" ({pr})" if pr else "")
                      + (f" [bundle {pinned.name}]" if pinned else "")
                      + f": {_clean(note)}")
            _save_state(d, state)
            return (f"Recorded wave {wave} done.\n\n" + _summary(root, d, state, waves, budget, review)
                    + "\n\n" + _decide(root, d, state, waves, review))

        if action == "block":
            if not note.strip():
                return "ERROR: --note is required — say what the human must decide"
            state["status"] = "blocked"
            _event(state, f"blocked: {_clean(note)}")
            _save_state(d, state)
            return f"BLOCKED: {_clean(note)}\n\nResume with `--action=resume` once resolved."

        if action == "resume":
            state["status"] = "running"
            _event(state, "resumed")
            _save_state(d, state)
            return f"Resumed {d.name}.\n\n" + _summary(root, d, state, waves, budget, review)

        if action == "reset":
            if wave:
                row = _wave(state, wave)
                row.update({"status": "pending", "evidence": "—", "updated": _now()})
                _event(state, f"reset wave {wave}")
            else:
                if not force:
                    return "ERROR: a full reset needs --force (or pass --wave=N)"
                state.update({"status": "running", "iterations": 0, "waves": {}})
                _event(state, "full reset")
            _save_state(d, state)
            return f"Reset {d.name}.\n\n" + _summary(root, d, state, waves, budget, review)

        if action == "finish":
            undone = [n for n in sorted(waves) if _wave(state, n)["status"] != "done"]
            if undone and not force:
                return (
                    f"ERROR: waves {', '.join(map(str, undone))} are not done "
                    "— finish them first (or --force)"
                )
            if not (d / "VALIDATION.md").is_file():
                return "ERROR: VALIDATION.md is missing — run ship_validate first"
            blocked = _blocking_gates(d, state, "finish", root)
            if blocked:
                return _gate_directive(root, d, "finish", blocked)
            rows, unproven = _unproven_acs(d)
            if rows == 0 and not force:
                return (
                    "ERROR: VALIDATION.md has no traceability rows — "
                    "re-run ship_validate after SPEC.md/EXAMPLES.feature exist"
                )
            if unproven and not force:
                return (
                    "ERROR: acceptance criteria "
                    + ", ".join(f"AC{n}" for n in unproven)
                    + " of VALIDATION.md have no strong test evidence — "
                    "weak token matches and '—' are not proof.\n"
                    "Fix: cite the scenario-named test in Test evidence "
                    "(re-run ship_validate), or record each AC under "
                    "`## Manual verification` with the command run and "
                    "observed result, then retry."
                )
            done_waves = {
                n for n in waves if _wave(state, n)["status"] == "done"
            }
            ev_err = _evidence_error(root, d.name, required_waves=done_waves)
            if ev_err and not force:
                return ev_err
            if review == "required":
                audit = _audit_status(d, "DELIVERY-AUDIT.md")
                if audit in ("missing", "unverified"):
                    return _audit_brief(root, d, "delivery", audit)
                if audit == "block":
                    return _audit_block_brief(root, d, "delivery")
            state["status"] = "done"
            _event(state, "feature validated and shipped")
            _save_state(d, state)
            return f"Feature {d.name} marked done.\n\n" + _next_feature(root, d, review)

    # status / next: pick the first unfinished feature.
    for d in dirs:
        state = _load_state(d)
        waves = _parse_waves(d)
        mode = review or state.get("review") or "required"
        if state["status"] == "done":
            continue
        if action == "next":
            state["review"] = mode
            if state["iterations"] >= budget:
                _save_state(d, state)
                return (
                    f"STOP: iteration budget exhausted ({state['iterations']}/{budget}) "
                    f"on `{d.name}`.\n\nReport progress and hand back to the human; "
                    "raise --max_iterations to continue."
                )
            state["iterations"] += 1
            _save_state(d, state)
        if state["status"] == "blocked":
            return (
                f"BLOCKED: `{d.name}` is blocked.\n\n"
                + (state["events"][-1] if state["events"] else "")
                + "\n\nResolve it, then run `--action=resume`."
            )
        verdict = _decide(root, d, state, waves, mode)
        if verdict == "FEATURE-DONE":
            state["status"] = "done"
            state["review"] = mode
            _event(state, "feature validated and shipped")
            _save_state(d, state)
            continue
        head = f"# Delivery loop — {d.name}\n\n{_summary(root, d, state, waves, budget, mode)}\n"
        return head + "\n" + verdict

    return "\n".join([
        "DONE: every specced feature is validated.",
        "",
        "Close the loop:",
        f"- refresh `python -m openharness run product_map --repo_path={root}`",
        "- make sure README/AGENTS.md describe what shipped",
        "- report iterations, waves, PRs and remaining known gaps",
        "- if new work is wanted, frame the next feature (discover → spec → plan)",
    ])


def _next_feature(
    root: Path, current: Path, review: str = "required",
) -> str:
    remaining = [d for d in _feature_dirs(root)
                 if d != current and _load_state(d)["status"] != "done"]
    if not remaining:
        return "No unfinished feature remains — the product map is complete."
    d = remaining[0]
    state = _load_state(d)
    waves = _parse_waves(d)
    return f"Next feature: `{d.name}`.\n\n" + _decide(root, d, state, waves, review)
