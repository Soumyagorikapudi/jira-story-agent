# Roadmap

The current agent creates stories, answers questions from context files, and gates stories
behind an approver. The capabilities below extend it from "write stories" to a full
Feature-to-backlog workflow. Each item lists the outcome it must deliver.

Status: implemented in StoryIQ (`storyiq/`) and driven by the commands in the README's "StoryIQ"
section. The decomposition and review stages call the model, so their output depends on the model
and the sources. Live Jira publication has been tested only with unit tests and the dry-run plan, so
run `--publish` against a test Feature before relying on it.

## 1. Story decomposition strategy

Propose how a Feature should be sliced so each Story delivers meaningful incremental value.
Consider user-journey slices, business capability, workflow stages, integration boundaries,
risk, dependency and vertical slices; use CRUD or technical slicing only when appropriate.
Avoid blindly creating one Story per screen or per requirement.

## 2. Functional Stories

Create appropriately scoped Stories that can enter backlog refinement with minimal manual
drafting. Each contains: Title, Persona, Need, Business/user value, Description, Parent
Feature, Relevant business rules, UX references, Dependencies, Assumptions.

## 3. Non-user Story types

Identify work that does not fit a traditional end-user Story, and label it distinctly rather
than inventing an end-user persona: Enabler, Integration, Data, Accessibility,
Telemetry/Observability, Security, Technical dependency.

## 4. Detailed acceptance criteria

Observable, testable criteria covering, where applicable: happy path, alternate paths,
validation, negative/error behavior, boundary conditions, permissions, data behavior,
business rules, UX behavior and integration behavior.

## 5. Map Stories to UX

Reference the relevant screen/state IDs, state which UI states each Story includes, raise
missing design states as gaps, and check Story criteria against UX behavior for contradictions.

## 6. Requirement and rule coverage

Produce a coverage matrix: Feature requirement / rule -> Story or Stories -> status. Identify
uncovered requirements, orphan Stories, duplicate coverage and conflicting criteria.

## 7. Story dependencies

Classify each dependency as blocks, blocked by, requires, can run in parallel, or external.
Avoid dependencies that exist only because Stories were poorly sliced.

## 8. Story quality validation

Check each Story is independent enough, valuable, understandable, appropriately sized
conceptually, testable, has explicit acceptance criteria, documented dependencies, linked UX,
and no unresolved critical ambiguity.

## 9. Backlog-refinement feedback

Revise Stories from Developer, QE and Architect feedback: map each piece of feedback to the
impacted Story, highlight revised content, identify cross-Story impacts, keep the Feature's
intent intact, and provide a revision/change summary.

## 10. Jira publication

Create or update approved Stories while keeping the Epic -> Feature -> Story hierarchy and the
links to UX, architecture, rules and evidence intact.

## 11. Story readiness assessment

Assess each Story against a Definition of Ready before sprint planning: clear intent and
value, testable criteria, UX available where needed, critical technical dependencies
understood, business rules mapped, no unresolved blocking question, parent Feature
traceability, dependencies identified, and understandable test conditions.
Output: **Sprint Ready / Conditionally Ready / Not Ready**.

## Suggested build order

1. Structured Story model with persona, value, rules, UX references, dependencies, assumptions, and Story type (items 2, 3).
2. Decomposition proposal from a Feature (item 1).
3. Acceptance-criteria generation with category coverage (item 4).
4. Coverage matrix and dependency classification (items 6, 7).
5. Quality validation and readiness gate (items 8, 11).
6. UX mapping (item 5) and feedback revision loop (item 9).
7. Hierarchy-aware Jira publication (item 10).
