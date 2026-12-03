"""Publish a backlog to Jira: create or update stories under the parent Feature, link dependencies,
and attach reference links. Only stories whose content changed since the last publish are updated.

Nothing is written to Jira until the caller confirms the plan returned by plan_publish()."""

from __future__ import annotations

import json
from dataclasses import dataclass, field

import requests

from .analysis import Verdict
from .models import Backlog, DependencyKind, Story, STORY_TYPE_LABELS

PUBLISHABLE = {Verdict.SPRINT_READY, Verdict.CONDITIONALLY_READY}


def _para(text: str, bold: bool = False) -> dict:
    node = {"type": "text", "text": text}
    if bold:
        node["marks"] = [{"type": "strong"}]
    return {"type": "paragraph", "content": [node]}


def _heading(text: str) -> dict:
    return {"type": "heading", "attrs": {"level": 4}, "content": [{"type": "text", "text": text}]}


def _bullets(items: list[str]) -> dict | None:
    if not items:
        return None
    return {
        "type": "bulletList",
        "content": [{"type": "listItem", "content": [{"type": "paragraph", "content": [{"type": "text", "text": i}]}]}
                    for i in items],
    }


def build_description_adf(story: Story, backlog: Backlog) -> dict:
    """Full story body as ADF: intent, traceability, rules, UX, dependencies, assumptions, questions, criteria."""
    content: list[dict] = []
    if not story.is_non_user:
        content += [_para(f"As a {story.persona}, I need {story.need}, so that {story.value}.")]
    if story.description:
        content += [_heading("Description"), _para(story.description)]
    if story.is_non_user:
        content += [_para(f"Story type: {STORY_TYPE_LABELS[story.story_type]} (non-user work; no end-user persona).", bold=True)]

    content += [_heading("Traceability"),
                _para(f"Parent Feature: {backlog.feature.key}" + (f" ({backlog.feature.summary})" if backlog.feature.summary else "")),
                _para("Requirements: " + (", ".join(story.requirement_refs) or "none"))]

    if story.business_rules:
        content += [_heading("Business rules"), _bullets(story.business_rules)]
    if story.ux_refs:
        ux_items = []
        for ref in story.ux_refs:
            name = backlog.ux_catalog.get(ref.screen_id).name if ref.screen_id in backlog.ux_catalog else ""
            states = f" - states: {', '.join(ref.states)}" if ref.states else ""
            ux_items.append(f"{ref.screen_id}{' (' + name + ')' if name else ''}{states}" + (f". {ref.behavior}" if ref.behavior else ""))
        content += [_heading("UX references"), _bullets(ux_items)]
    if story.dependencies:
        dep_items = [f"{d.kind.value.replace('_', ' ')}: {d.target}" + (f" - {d.note}" if d.note else "") for d in story.dependencies]
        content += [_heading("Dependencies"), _bullets(dep_items)]
    elif story.no_dependencies:
        content += [_heading("Dependencies"), _para("None.")]
    if story.assumptions:
        content += [_heading("Assumptions"), _bullets(story.assumptions)]
    open_items = [q.text for q in story.open_questions if not q.resolved]
    if open_items:
        content += [_heading("Open questions"), _bullets(open_items)]
    if story.links:
        content += [_heading("References"), _bullets([f"{l.title} ({l.kind}): {l.url}" for l in story.links])]

    content += [_heading("Acceptance criteria")]
    criteria = [f"[{ac.category.value.replace('_', ' ')}] {ac.text}" for ac in story.acceptance_criteria]
    content.append(_bullets(criteria) or _para("None."))
    return {"type": "doc", "version": 1, "content": [c for c in content if c]}


def _labels_for(story: Story) -> list[str]:
    labels = ["storyiq"]
    if story.is_non_user:
        labels.append(f"storyiq-{story.story_type.value.replace('_', '-')}")
    return labels


def _ac_field_value(story: Story) -> dict | None:
    if not story.acceptance_criteria:
        return None
    return {
        "type": "doc", "version": 1,
        "content": [{
            "type": "bulletList",
            "content": [{"type": "listItem", "content": [{"type": "paragraph", "content": [{"type": "text", "text": ac.text}]}]}
                        for ac in story.acceptance_criteria],
        }],
    }


@dataclass
class PublishItem:
    story_id: str
    action: str  # create | update | skip
    reason: str = ""


@dataclass
class PublishPlan:
    items: list[PublishItem] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)  # story ids not publishable (Not Ready)

    @property
    def will_write(self) -> int:
        return sum(1 for i in self.items if i.action in ("create", "update"))


def plan_publish(backlog: Backlog, verdicts: dict[str, Verdict], include_not_ready: bool = False) -> PublishPlan:
    plan = PublishPlan()
    for story in backlog.stories:
        verdict = verdicts.get(story.id, Verdict.NOT_READY)
        if verdict not in PUBLISHABLE and not include_not_ready:
            plan.blocked.append(story.id)
            continue
        if not story.jira_key:
            plan.items.append(PublishItem(story.id, "create", f"new under {backlog.feature.key}"))
        elif story.content_hash() != story.published_hash:
            plan.items.append(PublishItem(story.id, "update", f"changed since {story.jira_key} was published"))
        else:
            plan.items.append(PublishItem(story.id, "skip", f"{story.jira_key} is up to date"))
    return plan


def _create_issue(jira_url: str, auth: tuple[str, str], project_key: str, story_type: str, backlog: Backlog,
                  story: Story, mappings: dict, ac_field: str, apply_mappings) -> str:
    fields: dict = {
        "project": {"key": project_key},
        "issuetype": {"name": story_type},
        "summary": story.title,
        "description": build_description_adf(story, backlog),
        "labels": _labels_for(story),
        "parent": {"key": backlog.feature.key},
    }
    if ac_field:
        value = _ac_field_value(story)
        if value:
            fields[ac_field] = value
    apply_mappings(fields, mappings, jira_url, auth)
    r = requests.post(f"{jira_url}/rest/api/3/issue", json={"fields": fields}, auth=auth, timeout=30)
    if r.status_code not in (200, 201):
        raise RuntimeError(f"Jira could not create {story.id}: HTTP {r.status_code} {r.text[:300]}")
    return r.json()["key"]


def _update_issue(jira_url: str, auth: tuple[str, str], key: str, story: Story, backlog: Backlog, ac_field: str) -> None:
    fields: dict = {"summary": story.title, "description": build_description_adf(story, backlog)}
    if ac_field:
        value = _ac_field_value(story)
        if value:
            fields[ac_field] = value
    r = requests.put(f"{jira_url}/rest/api/3/issue/{key}", json={"fields": fields}, auth=auth, timeout=30)
    if r.status_code not in (200, 204):
        raise RuntimeError(f"Jira could not update {key}: HTTP {r.status_code} {r.text[:300]}")


def _add_remote_links(jira_url: str, auth: tuple[str, str], key: str, story: Story) -> None:
    for link in story.links:
        requests.post(
            f"{jira_url}/rest/api/3/issue/{key}/remotelink",
            json={"object": {"url": link.url, "title": link.title}},
            auth=auth, timeout=30,
        )


def _add_dependency_links(jira_url: str, auth: tuple[str, str], backlog: Backlog, keys: dict[str, str],
                          link_type: str, created: set[str]) -> list[str]:
    """Create blocks links only where at least one end was created in this run, so re-publishing
    does not duplicate links that already exist in Jira."""
    problems: list[str] = []
    for story in backlog.stories:
        for dep in story.dependencies:
            if dep.kind not in (DependencyKind.BLOCKS, DependencyKind.BLOCKED_BY):
                continue
            if story.id not in keys or dep.target not in keys:
                continue
            if story.id not in created and dep.target not in created:
                continue
            blocker, blocked = (story.id, dep.target) if dep.kind == DependencyKind.BLOCKS else (dep.target, story.id)
            r = requests.post(
                f"{jira_url}/rest/api/3/issueLink",
                json={"type": {"name": link_type},
                      "inwardIssue": {"key": keys[blocked]},
                      "outwardIssue": {"key": keys[blocker]}},
                auth=auth, timeout=30,
            )
            if r.status_code not in (200, 201):
                problems.append(f"{blocker} blocks {blocked}: HTTP {r.status_code}")
    return problems


def execute_publish(backlog: Backlog, plan: PublishPlan, *, jira_url: str, auth: tuple[str, str], project_key: str,
                    story_type: str, mappings: dict, ac_field: str, link_type: str, apply_mappings) -> list[str]:
    """Carry out the plan. Updates backlog in place (jira_key, published_hash). Returns a report of lines."""
    report: list[str] = []
    keys = {s.id: s.jira_key for s in backlog.stories if s.jira_key}
    by_id = {s.id: s for s in backlog.stories}
    created: set[str] = set()

    for item in plan.items:
        story = by_id[item.story_id]
        try:
            if item.action == "create":
                key = _create_issue(jira_url, auth, project_key, story_type, backlog, story, mappings, ac_field, apply_mappings)
                story.jira_key = key
                keys[story.id] = key
                created.add(story.id)
                _add_remote_links(jira_url, auth, key, story)
                story.published_hash = story.content_hash()
                report.append(f"created {story.id} -> {key}")
            elif item.action == "update":
                _update_issue(jira_url, auth, story.jira_key, story, backlog, ac_field)
                story.published_hash = story.content_hash()
                report.append(f"updated {story.id} -> {story.jira_key}")
            else:
                report.append(f"skipped {story.id} ({item.reason})")
        except (RuntimeError, requests.RequestException) as exc:
            report.append(f"FAILED {story.id}: {exc}")

    for problem in _add_dependency_links(jira_url, auth, backlog, keys, link_type, created):
        report.append(f"link not created: {problem}")
    backlog.history.append(f"Published to Jira: {sum(1 for i in plan.items if i.action in ('create', 'update'))} write(s)")
    return report


def dumps_plan(plan: PublishPlan) -> str:
    return json.dumps({"write": [i.__dict__ for i in plan.items], "blocked": plan.blocked}, indent=2)
