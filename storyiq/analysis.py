"""Deterministic checks over a backlog: coverage, orphans, duplicates, quality rules, UX gaps,
dependency cycles and the Definition-of-Ready gate. No model calls here, so these are testable
and repeatable. Model-based judgement (conflicts, contradictions, ambiguity) lives in llm_stages.py."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from enum import Enum

from .models import AcCategory, Backlog, DependencyKind, Finding, Story, StoryType

VAGUE_PATTERN = re.compile(r"\b(TBD|TBC|etc\.?|as needed|appropriate|various)\b", re.IGNORECASE)
MAX_TITLE = 120
MAX_CRITERIA_BEFORE_OVERSIZED = 12


# --------------------------------------------------------------------------- coverage

@dataclass
class CoverageRow:
    requirement_id: str
    text: str
    kind: str
    story_ids: list[str] = field(default_factory=list)
    status: str = "uncovered"  # covered | overlap | uncovered


def coverage_matrix(backlog: Backlog) -> list[CoverageRow]:
    """Feature requirement / rule -> stories covering it -> status."""
    rows = {r.id: CoverageRow(r.id, r.text, r.kind) for r in backlog.requirements}
    for story in backlog.stories:
        for ref in story.requirement_refs:
            if ref in rows and story.id not in rows[ref].story_ids:
                rows[ref].story_ids.append(story.id)
    for row in rows.values():
        if not row.story_ids:
            row.status = "uncovered"
        elif len(row.story_ids) > 1:
            row.status = "overlap"
        else:
            row.status = "covered"
    return list(rows.values())


def coverage_findings(backlog: Backlog) -> list[Finding]:
    findings: list[Finding] = []
    req_ids = {r.id for r in backlog.requirements}
    for row in coverage_matrix(backlog):
        if row.status == "uncovered":
            findings.append(Finding(severity="error", code="uncovered_requirement",
                                    message=f"{row.requirement_id} is not covered by any story: {row.text[:120]}"))
        elif row.status == "overlap":
            findings.append(Finding(severity="info", code="duplicate_coverage",
                                    message=f"{row.requirement_id} is covered by {', '.join(row.story_ids)}; "
                                            "confirm the overlap is intended"))
    for story in backlog.stories:
        unknown = [r for r in story.requirement_refs if r not in req_ids]
        if unknown:
            findings.append(Finding(severity="error", code="unknown_requirement_ref", story_id=story.id,
                                    message=f"{story.id} references unknown requirement(s): {', '.join(unknown)}"))
        if not story.requirement_refs and not story.is_non_user:
            findings.append(Finding(severity="error", code="orphan_story", story_id=story.id,
                                    message=f"{story.id} '{story.title}' traces to no Feature requirement"))
    return findings


# --------------------------------------------------------------------------- UX

def ux_findings(backlog: Backlog) -> list[Finding]:
    """Missing design states are gaps. Story references must resolve to the UX catalog."""
    findings: list[Finding] = []
    referenced: dict[str, set[str]] = defaultdict(set)
    for story in backlog.stories:
        for ref in story.ux_refs:
            if ref.screen_id not in backlog.ux_catalog:
                findings.append(Finding(severity="error", code="unknown_screen", story_id=story.id,
                                        message=f"{story.id} references screen '{ref.screen_id}', which is not in the UX catalog"))
                continue
            known = set(backlog.ux_catalog[ref.screen_id].states)
            for state in ref.states:
                referenced[ref.screen_id].add(state)
                if known and state not in known:
                    findings.append(Finding(severity="error", code="unknown_state", story_id=story.id,
                                            message=f"{story.id} references state '{state}' on '{ref.screen_id}', which the design does not define"))
        if story.ux_required and not story.ux_refs:
            findings.append(Finding(severity="error", code="ux_not_linked", story_id=story.id,
                                    message=f"{story.id} needs UX but no screen or state is linked"))
    for screen_id, screen in backlog.ux_catalog.items():
        for state in screen.states:
            if state not in referenced[screen_id]:
                findings.append(Finding(severity="warn", code="ux_state_unassigned",
                                        message=f"UX state '{state}' on '{screen_id}' is not covered by any story"))
    return findings


# --------------------------------------------------------------------------- dependencies

def dependency_findings(backlog: Backlog) -> list[Finding]:
    findings: list[Finding] = []
    ids = {s.id for s in backlog.stories}
    edges: dict[str, set[str]] = defaultdict(set)  # a -> b means a must come after b
    for story in backlog.stories:
        for dep in story.dependencies:
            if dep.kind == DependencyKind.EXTERNAL:
                continue
            if dep.target not in ids:
                findings.append(Finding(severity="error", code="unknown_dependency", story_id=story.id,
                                        message=f"{story.id} depends on '{dep.target}', which is not in the backlog"))
                continue
            if dep.kind == DependencyKind.BLOCKED_BY or dep.kind == DependencyKind.REQUIRES:
                edges[story.id].add(dep.target)
            elif dep.kind == DependencyKind.BLOCKS:
                edges[dep.target].add(story.id)
    for cycle in _find_cycles(edges):
        findings.append(Finding(severity="error", code="dependency_cycle",
                                message="Dependency cycle: " + " -> ".join(cycle)))
    return findings


def _find_cycles(edges: dict[str, set[str]]) -> list[list[str]]:
    cycles, state = [], {}
    stack: list[str] = []

    def visit(node: str) -> None:
        state[node] = 1
        stack.append(node)
        for nxt in sorted(edges.get(node, ())):
            if state.get(nxt) == 1:
                cycles.append(stack[stack.index(nxt):] + [nxt])
            elif state.get(nxt) is None:
                visit(nxt)
        stack.pop()
        state[node] = 2

    for node in sorted(edges):
        if state.get(node) is None:
            visit(node)
    return cycles


# --------------------------------------------------------------------------- quality

class Verdict(str, Enum):
    SPRINT_READY = "Sprint Ready"
    CONDITIONALLY_READY = "Conditionally Ready"
    NOT_READY = "Not Ready"


def quality_findings(backlog: Backlog) -> list[Finding]:
    findings: list[Finding] = []
    for story in backlog.stories:
        def add(sev: str, code: str, msg: str) -> None:
            findings.append(Finding(severity=sev, code=code, story_id=story.id, message=msg))

        if not story.title.strip() or len(story.title) > MAX_TITLE:
            add("warn", "title", f"{story.id}: title is empty or longer than {MAX_TITLE} characters")

        if story.is_non_user:
            if story.persona.strip():
                add("error", "fabricated_persona",
                    f"{story.id} is a {story.story_type.value} story but has a persona; non-user stories must not invent one")
            if not story.description.strip():
                add("error", "no_description", f"{story.id}: non-user story has no description of the work")
        else:
            for name in ("persona", "need", "value"):
                if not getattr(story, name).strip():
                    add("error", f"missing_{name}", f"{story.id}: functional story is missing its {name}")

        if not story.acceptance_criteria:
            add("error", "no_acceptance_criteria", f"{story.id} has no acceptance criteria")
        else:
            cats = {c.category for c in story.acceptance_criteria}
            if not story.is_non_user and AcCategory.HAPPY_PATH not in cats:
                add("warn", "no_happy_path", f"{story.id} has no happy-path criterion")
            if AcCategory.NEGATIVE_ERROR not in cats and AcCategory.VALIDATION not in cats and not story.is_non_user:
                add("info", "no_negative_case", f"{story.id} has no validation or error-behaviour criterion")
            if len(story.acceptance_criteria) > MAX_CRITERIA_BEFORE_OVERSIZED:
                add("warn", "oversized", f"{story.id} has {len(story.acceptance_criteria)} criteria; consider splitting it")
            for ac in story.acceptance_criteria:
                if VAGUE_PATTERN.search(ac.text) or len(ac.text.strip()) < 15:
                    add("warn", "vague_criterion", f"{story.id}: criterion is vague or too short: '{ac.text[:80]}'")

        if not story.dependencies and not story.no_dependencies:
            add("warn", "dependencies_undocumented", f"{story.id}: dependencies are not documented (list them or mark none)")

        if not story.parent_feature and not backlog.feature.key:
            add("error", "no_parent_feature", f"{story.id} has no parent Feature")

        for q in story.open_questions:
            if q.blocking and not q.resolved:
                add("error", "blocking_question", f"{story.id}: unresolved blocking question: {q.text[:120]}")

        rule_refs = [r for r in story.requirement_refs if (req := backlog.requirement(r)) and req.kind == "rule"]
        if rule_refs and not story.business_rules:
            add("warn", "rules_unmapped", f"{story.id} traces to business rule(s) {', '.join(rule_refs)} but lists none")
    return findings


# --------------------------------------------------------------------------- readiness

@dataclass
class ReadinessRow:
    story_id: str
    verdict: Verdict
    checks: dict[str, str]  # gate item -> "pass" | "warn" | "fail"


def readiness(backlog: Backlog) -> list[ReadinessRow]:
    """Definition-of-Ready gate per story, using the same findings the rest of the analysis produces."""
    all_findings = coverage_findings(backlog) + ux_findings(backlog) + dependency_findings(backlog) + quality_findings(backlog)
    rows: list[ReadinessRow] = []
    for story in backlog.stories:
        mine = [f for f in all_findings if f.story_id == story.id]
        codes = {f.code: f.severity for f in mine}

        def status(*codes_to_check: str, warn_codes: tuple[str, ...] = ()) -> str:
            sevs = [codes[c] for c in codes_to_check if c in codes]
            if "error" in sevs:
                return "fail"
            if sevs or any(c in codes for c in warn_codes):
                return "warn"
            return "pass"

        checks = {
            "Clear intent and value": status("missing_persona", "missing_need", "missing_value", "no_description", "fabricated_persona"),
            "Testable criteria": status("no_acceptance_criteria", "vague_criterion", "no_happy_path"),
            "UX available where needed": status("ux_not_linked", "unknown_screen", "unknown_state"),
            "Critical technical dependencies understood": status("unknown_dependency", "dependency_cycle"),
            "Business rules mapped": status(warn_codes=("rules_unmapped",)),
            "No unresolved blocking question": status("blocking_question"),
            "Parent Feature traceability": status("orphan_story", "unknown_requirement_ref", "no_parent_feature"),
            "Dependencies identified": status(warn_codes=("dependencies_undocumented",)),
            "Test conditions understandable": status(warn_codes=("vague_criterion", "oversized", "no_negative_case")),
        }
        if "fail" in checks.values():
            verdict = Verdict.NOT_READY
        elif "warn" in checks.values():
            verdict = Verdict.CONDITIONALLY_READY
        else:
            verdict = Verdict.SPRINT_READY
        rows.append(ReadinessRow(story.id, verdict, checks))
    return rows


def story_type_breakdown(backlog: Backlog) -> dict[str, int]:
    counts: dict[str, int] = defaultdict(int)
    for story in backlog.stories:
        counts[story.story_type.value] += 1
    return dict(counts)


def assert_non_user_labelled(story: Story) -> bool:
    """Non-user stories must carry no end-user persona."""
    return not (story.is_non_user and story.persona.strip())


__all__ = [
    "coverage_matrix", "coverage_findings", "ux_findings", "dependency_findings",
    "quality_findings", "readiness", "ReadinessRow", "Verdict", "story_type_breakdown",
    "StoryType", "assert_non_user_labelled",
]
