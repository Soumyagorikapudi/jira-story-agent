"""Model-driven stages: decomposition, dependency inference, judgement review and feedback revision.

Each stage sends the current backlog as JSON and asks for a JSON reply that is validated against a
Pydantic model. Python code then applies the reply; the model never writes the backlog file itself.
"""

from __future__ import annotations

import json

from pydantic import BaseModel, Field

from . import llm
from .models import (
    AcceptanceCriterion, Backlog, Dependency, Feature, Finding, Requirement, SlicingStrategy,
    Story, UXScreen,
)

SHARED_RULES = """Rules that apply to every story you write:
- Do not invent requirements, rules, personas or UX states. Use only what the Feature text and
  supplied sources state. If something is missing, record it as an open question or an assumption.
- Non-user work (enabler, integration, data, accessibility, telemetry, security, technical
  dependency) must have story_type set accordingly and persona set to "" - never invent an end user.
- Functional stories need persona, need and value (business/user value).
- Acceptance criteria must be observable and testable, each a single sentence, each tagged with
  a category: happy_path, alternate_path, validation, negative_error, boundary, permissions,
  data, business_rule, ux, integration. Cover the categories that apply to the story.
- Never cite where a detail came from (no "per the notes", no requirement-ID tags in the text).
- Reply with ONLY one JSON object. No markdown fences, no commentary."""

# --------------------------------------------------------------------------- decompose


class DecomposeResult(BaseModel):
    requirements: list[Requirement] = Field(default_factory=list)
    ux_catalog: dict[str, UXScreen] = Field(default_factory=dict)
    strategy: SlicingStrategy = Field(default_factory=SlicingStrategy)
    stories: list[Story] = Field(default_factory=list)


DECOMPOSE_SYSTEM = f"""You are a senior business analyst decomposing one Feature into backlog-ready Stories.

Work in this order:
1. Requirements: extract every Feature requirement and business rule as an entry with id
   (R1, R2 ... for requirements; B1, B2 ... for business rules), text and kind ("requirement" or "rule").
   Keep each entry to one testable statement.
2. UX catalog: if UX sources are supplied, list each screen with its state names (use the screen and
   state IDs from the source). Do not invent screens or states.
3. Slicing strategy: choose how to slice the Feature so each Story delivers meaningful incremental
   value. Consider user-journey slices, business capability, workflow stages, integration
   boundaries, risk, dependency and vertical slices. Use CRUD or technical slicing only when it is the
   right fit. Do NOT create one Story per screen or one Story per requirement. Record what you
   deliberately avoided in not_sliced_by.
4. Stories: create appropriately scoped stories. Give each an id (S1, S2 ...), a title, story_type,
   persona/need/value (functional only), description, requirement_refs (ids from step 1),
   business_rules (the rule text that applies), ux_required and ux_refs (screen_id + states),
   dependencies (kind: blocks | blocked_by | requires | parallel | external; target = story id or
   free text for external), assumptions, open_questions (text, blocking true/false) and
   acceptance_criteria.
   Mark no_dependencies true only when the story genuinely has none.

{SHARED_RULES}

Reply shape:
{{"requirements": [{{"id": "R1", "text": "...", "kind": "requirement"}}],
  "ux_catalog": {{"SCR-1": {{"name": "...", "states": ["..."]}}}},
  "strategy": {{"approach": "...", "slices": [{{"name": "...", "kind": "user_journey", "rationale": "...", "requirement_refs": ["R1"]}}],
               "risks": ["..."], "not_sliced_by": ["..."]}},
  "stories": [{{"id": "S1", "title": "...", "story_type": "functional", "persona": "...", "need": "...",
               "value": "...", "description": "...", "requirement_refs": ["R1"], "business_rules": ["..."],
               "ux_required": true, "ux_refs": [{{"screen_id": "SCR-1", "states": ["..."], "behavior": "..."}}],
               "dependencies": [{{"kind": "requires", "target": "S2", "note": "..."}}], "no_dependencies": false,
               "assumptions": ["..."], "open_questions": [{{"text": "...", "blocking": false}}],
               "acceptance_criteria": [{{"category": "happy_path", "text": "..."}}]}}]}}"""


def decompose(client, model: str, feature: Feature, sources: str, ux_source: str = "") -> Backlog:
    user = (
        f"Feature {feature.key}: {feature.summary}\n\nFeature description:\n{feature.description or '(none)'}\n\n"
        f"Requirement and rule sources:\n{sources or '(none supplied - work from the Feature description only)'}\n\n"
        f"UX sources:\n{ux_source or '(none supplied - set ux_required false and leave ux_catalog empty)'}"
    )
    result = llm.complete_json(client, model, DECOMPOSE_SYSTEM, user, DecomposeResult)
    return Backlog(
        feature=feature,
        requirements=result.requirements,
        ux_catalog=result.ux_catalog,
        strategy=result.strategy,
        stories=result.stories,
        history=["Decomposed Feature from source material"],
    )


# --------------------------------------------------------------------------- dependencies


class StoryDependencies(BaseModel):
    story_id: str
    dependencies: list[Dependency] = Field(default_factory=list)
    no_dependencies: bool = False
    poor_slicing_notes: list[str] = Field(default_factory=list)


class DependencyResult(BaseModel):
    stories: list[StoryDependencies] = Field(default_factory=list)


DEPENDENCY_SYSTEM = """You identify dependencies between backlog Stories so they can be sequenced.

For each story, classify every real dependency as one of:
- blocks: this story must finish before the target can start
- blocked_by: the target must finish before this story can start
- requires: this story consumes an output or capability the target produces (data, API, component)
- parallel: the pair can run at the same time (record only when it is useful for sequencing)
- external: depends on something outside the backlog; target is the free-text name of that thing

Avoid dependencies that exist only because the stories were sliced poorly. If two stories are only
coupled because the slicing split one coherent behaviour across them, do not record the coupling;
instead add a note to poor_slicing_notes on the affected story suggesting a re-slice.
Mark inferred true on any dependency you derived rather than read directly from the story.
Use no_dependencies true only when the story truly stands alone.
Reply with ONLY: {"stories": [{"story_id": "S1", "dependencies": [{"kind": "...", "target": "S2", "note": "...", "inferred": false}], "no_dependencies": false, "poor_slicing_notes": []}]}"""


def infer_dependencies(client, model: str, backlog: Backlog) -> DependencyResult:
    user = json.dumps({"stories": [s.model_dump(mode="json", exclude={"jira_key", "published_hash"}) for s in backlog.stories]}, indent=2)
    return llm.complete_json(client, model, DEPENDENCY_SYSTEM, user, DependencyResult)


def apply_dependencies(backlog: Backlog, result: DependencyResult) -> list[str]:
    changed: list[str] = []
    for entry in result.stories:
        story = backlog.story(entry.story_id)
        if story is None:
            continue
        story.dependencies = entry.dependencies
        story.no_dependencies = entry.no_dependencies and not entry.dependencies
        changed.append(story.id)
    return changed


# --------------------------------------------------------------------------- judgement review


class ReviewFinding(BaseModel):
    severity: str = "warn"  # error | warn | info
    code: str  # conflicting_criteria | ux_contradiction | critical_ambiguity
    story_id: str = ""
    message: str


class ReviewResult(BaseModel):
    findings: list[ReviewFinding] = Field(default_factory=list)


REVIEW_SYSTEM = """You review a Feature backlog for problems that need judgement. Report only real problems.

Check for:
- conflicting_criteria: two stories (or two criteria in one story) that state incompatible behaviour
  for the same thing, or a criterion that contradicts a business rule.
- ux_contradiction: a story's acceptance criteria describe behaviour that the linked UX screen/state
  behaviour contradicts. Name the screen and state in the message.
- critical_ambiguity: a criterion or story that cannot be built or tested as written because a
  decision is missing (for example an undefined threshold, role or error behaviour). Only flag
  ambiguity that would block implementation or testing.

Severity: error for contradictions that would ship the wrong behaviour; warn for ambiguity; info for
minor points. Do not repeat checks that are purely structural (missing fields, counts).
Reply with ONLY: {"findings": [{"severity": "warn", "code": "...", "story_id": "S1", "message": "..."}]}"""


def review_judgement(client, model: str, backlog: Backlog) -> list[Finding]:
    payload = {
        "requirements": [r.model_dump(mode="json") for r in backlog.requirements],
        "ux_catalog": {k: v.model_dump(mode="json") for k, v in backlog.ux_catalog.items()},
        "stories": [s.model_dump(mode="json", exclude={"jira_key", "published_hash"}) for s in backlog.stories],
    }
    result = llm.complete_json(client, model, REVIEW_SYSTEM, json.dumps(payload, indent=2), ReviewResult)
    return [Finding(severity=f.severity, code=f.code, message=f.message, story_id=f.story_id) for f in result.findings]


# --------------------------------------------------------------------------- revision from feedback


class FeedbackItem(BaseModel):
    source: str  # developer | qe | architect | product_owner
    story_id: str = ""  # empty if the feedback is not about one story
    text: str


class StoryChange(BaseModel):
    story_id: str
    field: str
    before: str = ""
    after: str = ""
    feedback_index: int = -1  # index into the feedback list this change responds to


class RevisionResult(BaseModel):
    updated_stories: list[Story] = Field(default_factory=list)  # full replacement content, by id
    new_stories: list[Story] = Field(default_factory=list)
    removed_story_ids: list[str] = Field(default_factory=list)
    changes: list[StoryChange] = Field(default_factory=list)
    cross_story_impacts: list[str] = Field(default_factory=list)
    feature_intent_preserved: bool = True
    intent_note: str = ""
    summary: str = ""


REVISE_SYSTEM = f"""You revise backlog Stories in response to refinement feedback from developers, QE and architects.

For each feedback item:
- Identify the story it affects (story_id, or the stories it implies if it is general). Map it explicitly.
- Change only what the feedback requires. Keep untouched stories out of updated_stories.
- Return the FULL content of every story you change in updated_stories (same schema as the backlog).
- If a change in one story affects another (a dependency, a shared rule, a shared screen), list it in
  cross_story_impacts and update the other story if the impact is clear.
- Record each field-level change in changes, with before/after text and the feedback_index.
- Feedback that conflicts with the Feature's stated intent must not be applied silently: leave the
  story unchanged and explain the conflict in intent_note, setting feature_intent_preserved false.
- Give a short summary a reviewer can read in one minute.

{SHARED_RULES}

Reply shape: {{"updated_stories": [...], "new_stories": [...], "removed_story_ids": [],
  "changes": [{{"story_id": "S1", "field": "acceptance_criteria", "before": "...", "after": "...", "feedback_index": 0}}],
  "cross_story_impacts": ["..."], "feature_intent_preserved": true, "intent_note": "", "summary": "..."}}"""


def revise(client, model: str, backlog: Backlog, feedback: list[FeedbackItem]) -> RevisionResult:
    numbered = [{"index": i, **f.model_dump(mode="json")} for i, f in enumerate(feedback)]
    payload = {
        "feature": backlog.feature.model_dump(mode="json"),
        "requirements": [r.model_dump(mode="json") for r in backlog.requirements],
        "ux_catalog": {k: v.model_dump(mode="json") for k, v in backlog.ux_catalog.items()},
        "stories": [s.model_dump(mode="json", exclude={"jira_key", "published_hash"}) for s in backlog.stories],
        "feedback": numbered,
    }
    return llm.complete_json(client, model, REVISE_SYSTEM, json.dumps(payload, indent=2), RevisionResult)


def apply_revision(backlog: Backlog, result: RevisionResult) -> list[StoryChange]:
    """Apply a revision to the backlog. Returns the changes, with highlighted content kept in changes."""
    by_id = {s.id: s for s in backlog.stories}
    for updated in result.updated_stories:
        if updated.id in by_id:
            keep = by_id[updated.id]
            updated.jira_key = keep.jira_key
            updated.published_hash = keep.published_hash
            by_id[updated.id] = updated
    backlog.stories = [s for s in backlog.stories if s.id not in set(result.removed_story_ids)]
    backlog.stories = [by_id.get(s.id, s) for s in backlog.stories]
    existing = {s.id for s in backlog.stories}
    for new in result.new_stories:
        if not new.id or new.id in existing:
            new.id = backlog.next_story_id()
        backlog.stories.append(new)
        existing.add(new.id)
    return result.changes
