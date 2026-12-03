"""Data model for a Feature backlog: requirements, UX catalog, slicing strategy and stories."""

from __future__ import annotations

import hashlib
import json
from enum import Enum

from pydantic import BaseModel, Field


class StoryType(str, Enum):
    FUNCTIONAL = "functional"
    ENABLER = "enabler"
    INTEGRATION = "integration"
    DATA = "data"
    ACCESSIBILITY = "accessibility"
    TELEMETRY = "telemetry"
    SECURITY = "security"
    TECHNICAL_DEPENDENCY = "technical_dependency"


NON_USER_TYPES = frozenset(t for t in StoryType if t is not StoryType.FUNCTIONAL)

STORY_TYPE_LABELS = {
    StoryType.FUNCTIONAL: "Functional",
    StoryType.ENABLER: "Enabler",
    StoryType.INTEGRATION: "Integration",
    StoryType.DATA: "Data",
    StoryType.ACCESSIBILITY: "Accessibility",
    StoryType.TELEMETRY: "Telemetry/Observability",
    StoryType.SECURITY: "Security",
    StoryType.TECHNICAL_DEPENDENCY: "Technical dependency",
}


class AcCategory(str, Enum):
    HAPPY_PATH = "happy_path"
    ALTERNATE_PATH = "alternate_path"
    VALIDATION = "validation"
    NEGATIVE_ERROR = "negative_error"
    BOUNDARY = "boundary"
    PERMISSIONS = "permissions"
    DATA = "data"
    BUSINESS_RULE = "business_rule"
    UX = "ux"
    INTEGRATION = "integration"


class DependencyKind(str, Enum):
    BLOCKS = "blocks"          # this story blocks the target
    BLOCKED_BY = "blocked_by"  # this story is blocked by the target
    REQUIRES = "requires"      # this story needs the target's output or capability
    PARALLEL = "parallel"      # can run in parallel with the target
    EXTERNAL = "external"      # depends on something outside the backlog (target is free text)


class AcceptanceCriterion(BaseModel):
    category: AcCategory
    text: str


class Dependency(BaseModel):
    kind: DependencyKind
    target: str  # a story id, or free text for external dependencies
    note: str = ""
    inferred: bool = False


class UXRef(BaseModel):
    screen_id: str
    states: list[str] = Field(default_factory=list)
    behavior: str = ""  # what the design says this screen/state shows or does, if known


class OpenQuestion(BaseModel):
    text: str
    blocking: bool = False
    resolved: bool = False


class Link(BaseModel):
    kind: str = "other"  # ux | architecture | rule | evidence | other
    title: str
    url: str


class Requirement(BaseModel):
    id: str
    text: str
    kind: str = "requirement"  # "requirement" or "rule" (a business rule)


class UXScreen(BaseModel):
    name: str = ""
    states: list[str] = Field(default_factory=list)


class Slice(BaseModel):
    name: str
    kind: str  # user_journey | business_capability | workflow_stage | integration_boundary | risk | dependency | vertical | crud | technical
    rationale: str = ""
    requirement_refs: list[str] = Field(default_factory=list)


class SlicingStrategy(BaseModel):
    approach: str = ""
    slices: list[Slice] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    not_sliced_by: list[str] = Field(default_factory=list)  # what was deliberately avoided and why


class Story(BaseModel):
    id: str = ""
    title: str
    story_type: StoryType = StoryType.FUNCTIONAL
    persona: str = ""  # required for functional stories; must be empty for non-user types
    need: str = ""
    value: str = ""
    description: str = ""
    parent_feature: str = ""
    requirement_refs: list[str] = Field(default_factory=list)
    business_rules: list[str] = Field(default_factory=list)
    ux_required: bool = False
    ux_refs: list[UXRef] = Field(default_factory=list)
    dependencies: list[Dependency] = Field(default_factory=list)
    no_dependencies: bool = False  # confirmed: this story has no dependencies
    assumptions: list[str] = Field(default_factory=list)
    open_questions: list[OpenQuestion] = Field(default_factory=list)
    acceptance_criteria: list[AcceptanceCriterion] = Field(default_factory=list)
    links: list[Link] = Field(default_factory=list)
    jira_key: str = ""
    published_hash: str = ""

    @property
    def is_non_user(self) -> bool:
        return self.story_type in NON_USER_TYPES

    def content_hash(self) -> str:
        """Hash of everything published to Jira, to detect edits since the last publish."""
        payload = self.model_dump(mode="json", exclude={"jira_key", "published_hash"})
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:16]


class Feature(BaseModel):
    key: str
    summary: str = ""
    description: str = ""
    epic_key: str = ""


class Backlog(BaseModel):
    version: int = 1
    feature: Feature
    requirements: list[Requirement] = Field(default_factory=list)
    ux_catalog: dict[str, UXScreen] = Field(default_factory=dict)
    strategy: SlicingStrategy = Field(default_factory=SlicingStrategy)
    stories: list[Story] = Field(default_factory=list)
    history: list[str] = Field(default_factory=list)  # one change-summary line per saved version

    def story(self, story_id: str) -> Story | None:
        return next((s for s in self.stories if s.id == story_id), None)

    def requirement(self, req_id: str) -> Requirement | None:
        return next((r for r in self.requirements if r.id == req_id), None)

    def next_story_id(self) -> str:
        used = {s.id for s in self.stories}
        n = 1
        while f"S{n}" in used:
            n += 1
        return f"S{n}"


class Finding(BaseModel):
    """A single issue found by an analysis stage."""
    severity: str  # "error" | "warn" | "info"
    code: str
    message: str
    story_id: str = ""
