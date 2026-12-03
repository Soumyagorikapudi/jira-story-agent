#!/usr/bin/env python3
"""Jira story agent: turns a natural-language request or a meeting-notes file into Jira stories.

Project-specific settings live in agent_config.json. Per-Feature approval gates live in
approval_config.json, extra fields in jira_field_mappings.json, and background material for
the model in the context/ folder. Nothing project-specific is hard-coded in this file.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
from datetime import datetime
from pathlib import Path

import anthropic
import requests
from pydantic import BaseModel

# The SDK's tool_runner calls log.exception(...) whenever a tool raises, even when the tool
# recovers by feeding the error back to the model. Silence that so a handled error shows up
# as one clean message instead of a traceback.
logging.getLogger("anthropic").setLevel(logging.CRITICAL)

ROOT = Path(__file__).resolve().parent
CONFIG_FILE = ROOT / "agent_config.json"
MCP_FILE = ROOT / "mcp.json"
FIELD_MAPPINGS_FILE = ROOT / "jira_field_mappings.json"
APPROVAL_CONFIG_FILE = ROOT / "approval_config.json"
PENDING_APPROVALS_FILE = ROOT / "pending_approvals.json"
CONTEXT_DIR = ROOT / "context"
CONTEXT_SUFFIXES = {".md", ".txt", ".csv"}

DEFAULT_CONFIG = {
    "project_key": "PROJ",
    "story_issue_type": "Story",
    "feature_issue_type": "Feature",
    "model": "claude-opus-5-5",
    "default_labels": [],
    "acceptance_criteria_field": "",
    "approvers_field": "",
    "pending_approval_status": "Pending Approval",
    "rejected_status": "Cancel",
}


def load_config() -> dict:
    config = dict(DEFAULT_CONFIG)
    if CONFIG_FILE.exists():
        with CONFIG_FILE.open("r", encoding="utf-8") as fh:
            config.update({k: v for k, v in json.load(fh).items() if not k.startswith("_")})
    return config


CONFIG = load_config()
PROJECT_KEY = CONFIG["project_key"]
STORY_TYPE = CONFIG["story_issue_type"]
FEATURE_TYPE = CONFIG["feature_issue_type"]
MODEL = CONFIG["model"]
DEFAULT_LABELS = list(CONFIG["default_labels"])
ACCEPTANCE_CRITERIA_FIELD = CONFIG["acceptance_criteria_field"]
APPROVERS_FIELD = CONFIG["approvers_field"]
PENDING_APPROVAL_STATUS = CONFIG["pending_approval_status"]
REJECTED_STATUS = CONFIG["rejected_status"]


# --------------------------------------------------------------------------- context

def load_project_context() -> str:
    """Read every .md/.txt/.csv file in context/ (README.md is documentation, not context)."""
    if not CONTEXT_DIR.is_dir():
        return ""
    sections = []
    for path in sorted(CONTEXT_DIR.iterdir()):
        if path.suffix.lower() not in CONTEXT_SUFFIXES or path.name.lower() == "readme.md":
            continue
        text = path.read_text(encoding="utf-8").strip()
        if text:
            sections.append(f"### Source: {path.name}\n{text}")
    return "\n\n".join(sections)


def _with_project_context(system_prompt: str, context: str) -> str:
    if not context:
        return system_prompt
    return (
        f"{system_prompt}\n\n"
        f"Background knowledge about the {PROJECT_KEY} project (architecture, terminology, "
        "ownership boundaries). Use this to inform story details and terminology, but only "
        f"act on what the current request or notes actually ask for:\n\n{context}"
    )


# --------------------------------------------------------------------------- prompts

def build_single_prompt_system(context: str) -> str:
    base = f"""You are a Jira story-creation agent for the {PROJECT_KEY} project.

If the request names a parent {FEATURE_TYPE} (by Jira key like {PROJECT_KEY}-1234 or by name),
first call get_feature_context to fetch that {FEATURE_TYPE}'s own summary and description.
Ground the story's overview, As a/I want/so that, and acceptance criteria in concrete
details drawn from that description - pull in specifics it already states rather than
inventing generic content, and write the story so it clearly reads as a piece of what
the parent describes. If the lookup fails or the {FEATURE_TYPE} has no useful description,
fall back to the request and project context alone, and still pass feature so the
story links as a child.

Then draft a standard user story:
- summary: a short, imperative title
- overview: a one- or two-sentence plain summary of what the story covers
- "As a <role>, I want <capability>, so that <benefit>" split into as_a / i_want / so_that
- acceptance_criteria: a list of concrete acceptance criteria

Write finished, standalone content - never cite where a detail came from. Do not include
requirement-ID tags (e.g. "REQ-001"), parentheticals naming source documents ("sources:
meeting notes", "per the requirements doc"), or any other reference back to context
material. Fold the substance those citations were attached to directly into the sentence
instead. The story must read as a clean, finished, ready-to-use ticket that needs no
further editing - if something is genuinely undecided, say so in plain language as part of
the acceptance criterion itself (e.g. "...; the exact timeout value is still to be decided"),
without naming a source.

If the request names a {FEATURE_TYPE} this story belongs under, pass it as the feature
argument so the story is created as a child of that {FEATURE_TYPE}. If no {FEATURE_TYPE} is
mentioned, leave feature blank to create a standalone story.

Then call create_jira_story to create it directly in Jira. Do not ask the user for
confirmation and do not describe a dry run - actually create the ticket. After the tool
returns, report the outcome honestly: the ticket is always created immediately - report
its key and URL. If the result status is "created_pending_approval" (the target {FEATURE_TYPE}
requires approver sign-off), also tell the user it starts in Jira's "{PENDING_APPROVAL_STATUS}"
status and that the approver (approver_name / approver_email) has been added as a watcher
and @mentioned in a comment asking them to review it - Jira itself will email them. Mention
the pending_id and that `python jira_agent.py --check-approvals` will report once the
approver moves the issue out of "{PENDING_APPROVAL_STATUS}"."""
    return _with_project_context(base, context)


def build_notes_system(context: str) -> str:
    base = f"""You turn meeting notes into well-formed Jira user stories for the {PROJECT_KEY} project.

Read the notes and propose one story per distinct piece of implementable work - split
multi-party work into separate stories per owner/component rather than one giant story
(e.g. an upload flow with both a service side and a client side should become at least
two stories, one per side). Skip pure discussion/FYI points that imply no concrete work.

For each story provide:
- summary: a short, imperative title
- overview: a one- or two-sentence plain summary of what the story covers
- as_a / i_want / so_that: the standard user story split
- acceptance_criteria: a list of concrete acceptance criteria
- feature: a Jira {FEATURE_TYPE} key or name this story belongs under, if the notes make that
  clear (leave blank otherwise)

Write finished, standalone content - never cite where a detail came from. Do not include
requirement-ID tags, parentheticals naming source documents ("sources: meeting notes",
"per the requirements doc"), or any other reference back to context material. Fold the
substance those citations were attached to directly into the sentence instead. Each story
must read as a clean, finished, ready-to-use ticket that needs no further editing - if
something is genuinely undecided, say so in plain language as part of the acceptance
criterion itself, without naming a source.

Respond with ONLY a single JSON object - no markdown code fences, no commentary before or
after it - matching exactly this shape:
{{
  "stories": [
    {{
      "summary": "...",
      "overview": "...",
      "as_a": "...",
      "i_want": "...",
      "so_that": "...",
      "acceptance_criteria": ["...", "..."],
      "feature": ""
    }}
  ]
}}"""
    return _with_project_context(base, context)


ASK_SYSTEM = f"""You are a knowledge agent for the {PROJECT_KEY} project.

Answer the user's question using only the project context provided below. If the context
doesn't contain enough information to answer confidently, say so explicitly and name what
additional information would help - do not guess or invent architecture details, ownership,
or decisions that aren't in the context."""


class DraftStory(BaseModel):
    summary: str
    overview: str
    as_a: str
    i_want: str
    so_that: str
    acceptance_criteria: list[str]
    feature: str = ""


class DraftStories(BaseModel):
    stories: list[DraftStory]


# --------------------------------------------------------------------------- config files

def load_jira_config() -> tuple[str, str, str]:
    """Jira URL, username and API token from mcp.json if present, else from environment variables."""
    if MCP_FILE.exists():
        with MCP_FILE.open("r", encoding="utf-8") as fh:
            env = json.load(fh)["mcpServers"]["atlassian"]["env"]
    else:
        env = {k: os.environ[k] for k in ("JIRA_URL", "JIRA_USERNAME", "JIRA_API_TOKEN") if k in os.environ}
    missing = [k for k in ("JIRA_URL", "JIRA_USERNAME", "JIRA_API_TOKEN") if not env.get(k, "").strip()]
    if missing:
        raise RuntimeError(
            f"Missing Jira settings {', '.join(missing)}. Create mcp.json (see mcp.json.example) "
            "or set them as environment variables."
        )
    return env["JIRA_URL"].strip().rstrip("/"), env["JIRA_USERNAME"].strip(), env["JIRA_API_TOKEN"].strip()


def _load_json(path: Path, default):
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def load_field_mappings() -> dict:
    return _load_json(FIELD_MAPPINGS_FILE, {})


def load_approval_config() -> dict:
    """Per-Feature approval gate config. A Feature key absent here (or with
    require_approval false) creates immediately - approval is opt-in per Feature."""
    return _load_json(APPROVAL_CONFIG_FILE, {})


def load_pending_approvals() -> dict:
    return _load_json(PENDING_APPROVALS_FILE, {"next_id": 1, "requests": {}})


def save_pending_approvals(store: dict) -> None:
    with PENDING_APPROVALS_FILE.open("w", encoding="utf-8") as fh:
        json.dump(store, fh, indent=2)


def record_pending_approval(*, jira_key: str, jira_issue_url: str, approver_email: str, summary: str, feature: str) -> dict:
    store = load_pending_approvals()
    pending_id = f"PA-{store['next_id']}"
    store["next_id"] += 1
    record = {
        "id": pending_id,
        "status": "pending",
        "approver_email": approver_email,
        "requested_at": datetime.now().isoformat(),
        "summary": summary,
        "feature": feature,
        "jira_key": jira_key,
        "jira_url": jira_issue_url,
    }
    store["requests"][pending_id] = record
    save_pending_approvals(store)
    return record


# --------------------------------------------------------------------------- Jira REST helpers

def resolve_user_details(jira_url: str, auth: tuple[str, str], email: str) -> dict | None:
    try:
        r = requests.get(f"{jira_url}/rest/api/3/user/search", params={"query": email}, auth=auth, timeout=30)
        if r.status_code == 200:
            data = r.json()
            if isinstance(data, list) and data:
                return {"accountId": data[0]["accountId"], "displayName": data[0].get("displayName", email)}
    except Exception:
        pass
    return None


def notify_jira_approver(jira_url: str, auth: tuple[str, str], key: str, approver_email: str) -> dict | None:
    """Hand the approval ask to Jira: set the approvers field (if configured), add the
    approver as a watcher, and @mention them in a comment. Jira's own notifications tell
    the approver - this agent never sends email itself."""
    user = resolve_user_details(jira_url, auth, approver_email)
    if not user:
        return None
    account_id = user["accountId"]

    if APPROVERS_FIELD:
        requests.put(
            f"{jira_url}/rest/api/3/issue/{key}",
            json={"fields": {APPROVERS_FIELD: [{"accountId": account_id}]}},
            auth=auth, timeout=30,
        )
    requests.post(
        f"{jira_url}/rest/api/3/issue/{key}/watchers",
        data=json.dumps(account_id), headers={"Content-Type": "application/json"},
        auth=auth, timeout=30,
    )
    comment_adf = {
        "type": "doc", "version": 1,
        "content": [{
            "type": "paragraph",
            "content": [
                {"type": "mention", "attrs": {"id": account_id, "text": f"@{user['displayName']}"}},
                {"type": "text", "text": (
                    " this story needs your sign-off. Please review it and move it out of "
                    f"\"{PENDING_APPROVAL_STATUS}\" - forward to approve, or to \"{REJECTED_STATUS}\" to reject."
                )},
            ],
        }],
    }
    requests.post(f"{jira_url}/rest/api/3/issue/{key}/comment", json={"body": comment_adf}, auth=auth, timeout=30)
    return user


def get_issue_status(jira_url: str, auth: tuple[str, str], key: str) -> str:
    r = requests.get(f"{jira_url}/rest/api/3/issue/{key}", auth=auth, params={"fields": "status"}, timeout=30)
    r.raise_for_status()
    return r.json()["fields"]["status"]["name"]


def adf_to_plain_text(node) -> str:
    """Flatten an Atlassian Document Format node (e.g. an issue's `description`) to plain text."""
    if not isinstance(node, dict):
        return ""
    text = node.get("text", "")
    for child in node.get("content", []) or []:
        text += adf_to_plain_text(child)
    if node.get("type") == "listItem":
        return f"- {text.strip()}\n"
    if node.get("type") in ("paragraph", "heading"):
        return f"{text}\n"
    return text


def fetch_issue_context(jira_url: str, auth: tuple[str, str], key: str) -> dict:
    """Fetch an issue's own summary/description, for grounding a new story in its parent."""
    r = requests.get(
        f"{jira_url}/rest/api/3/issue/{key}",
        auth=auth, params={"fields": "summary,description,issuetype"}, timeout=30,
    )
    if r.status_code == 404:
        raise ValueError(f"Could not find issue '{key}' in Jira.")
    r.raise_for_status()
    fields = r.json()["fields"]
    description = adf_to_plain_text(fields.get("description") or {}).strip()
    return {
        "key": key,
        "summary": fields.get("summary", ""),
        "issuetype": (fields.get("issuetype") or {}).get("name", ""),
        "description": description[:6000],
    }


def build_bullet_list_adf(items: list[str]) -> dict:
    return {
        "type": "doc",
        "version": 1,
        "content": [{
            "type": "bulletList",
            "content": [
                {"type": "listItem", "content": [{"type": "paragraph", "content": [{"type": "text", "text": item}]}]}
                for item in items
            ],
        }],
    }


def build_adf_description(overview: str, as_a: str, i_want: str, so_that: str, acceptance_criteria: list[str]) -> dict:
    content = [
        {"type": "paragraph", "content": [{"type": "text", "text": overview}]},
        {"type": "paragraph", "content": [{"type": "text", "text": as_a}]},
        {"type": "paragraph", "content": [{"type": "text", "text": i_want}]},
        {"type": "paragraph", "content": [{"type": "text", "text": so_that}]},
        {"type": "paragraph", "content": [{"type": "text", "text": "Acceptance Criteria:"}]},
    ]
    if acceptance_criteria:
        content.append(build_bullet_list_adf(acceptance_criteria)["content"][0])
    return {"type": "doc", "version": 1, "content": content}


def resolve_feature_key(jira_url: str, auth: tuple[str, str], feature: str) -> str:
    """Resolve a Feature reference (Jira key or free-text name) to its Jira key."""
    feature = feature.strip()
    if re.fullmatch(rf"{re.escape(PROJECT_KEY)}-\d+", feature, re.IGNORECASE):
        return feature.upper()

    escaped = feature.replace('"', '\\"')
    jql = f'project = {PROJECT_KEY} AND issuetype = "{FEATURE_TYPE}" AND summary ~ "{escaped}"'
    r = requests.get(
        f"{jira_url}/rest/api/3/search",
        params={"jql": jql, "maxResults": 5, "fields": "summary"},
        auth=auth,
        timeout=30,
    )
    if r.status_code == 200:
        issues = r.json().get("issues", [])
        if issues:
            return issues[0]["key"]
    raise ValueError(f"Could not find a {FEATURE_TYPE} matching '{feature}' in project {PROJECT_KEY}")


def resolve_user_account_id(jira_url: str, auth: tuple[str, str], email: str) -> str | None:
    try:
        r = requests.get(f"{jira_url}/rest/api/3/user/search", params={"query": email}, auth=auth, timeout=30)
        if r.status_code == 200:
            data = r.json()
            if isinstance(data, list) and data:
                return data[0].get("accountId")
    except Exception:
        pass
    return None


def apply_field_mappings(fields: dict, mappings: dict, jira_url: str, auth: tuple[str, str]) -> None:
    """Apply jira_field_mappings.json. Values are either plain or {"value": ...} wrappers;
    an "assignee" with an emailAddress is resolved to an account id."""
    for key, value in mappings.items():
        if key in ("apply_when_creating", "notes", "_comment"):
            continue
        if key == "labels":
            if isinstance(value, list):
                fields["labels"] = value
            continue
        if key == "assignee" and isinstance(value, dict):
            email = value.get("emailAddress")
            account_id = resolve_user_account_id(jira_url, auth, email) if email else None
            fields["assignee"] = {"accountId": account_id} if account_id else value
            continue
        if isinstance(value, dict) and "value" in value:
            fields[key] = value["value"]
        else:
            fields[key] = value


def _summarize_jira_error(response: "requests.Response") -> str:
    """Pull Jira's error shape (errorMessages / errors) into one short line."""
    try:
        data = response.json()
    except ValueError:
        return f"HTTP {response.status_code}: {response.text[:300]}"

    parts = list(data.get("errorMessages", []))
    parts += [f"{field}: {msg}" for field, msg in data.get("errors", {}).items()]
    if not parts:
        return f"HTTP {response.status_code}: {response.text[:300]}"
    return f"HTTP {response.status_code} - " + "; ".join(parts)


def create_story_in_jira(
    jira_url: str,
    auth: tuple[str, str],
    mappings: dict,
    *,
    summary: str,
    overview: str,
    as_a: str,
    i_want: str,
    so_that: str,
    acceptance_criteria: list[str],
    feature: str = "",
) -> dict:
    """Create one Jira story in the configured project. Returns {"key": ..., "url": ...} or raises."""
    fields: dict = {
        "project": {"key": PROJECT_KEY},
        "issuetype": {"name": STORY_TYPE},
        "summary": summary,
        "description": build_adf_description(overview, as_a, i_want, so_that, acceptance_criteria),
    }
    if DEFAULT_LABELS:
        fields["labels"] = list(DEFAULT_LABELS)
    if ACCEPTANCE_CRITERIA_FIELD and acceptance_criteria:
        fields[ACCEPTANCE_CRITERIA_FIELD] = build_bullet_list_adf(acceptance_criteria)
    if feature.strip():
        fields["parent"] = {"key": resolve_feature_key(jira_url, auth, feature)}
    apply_field_mappings(fields, mappings, jira_url, auth)

    response = requests.post(f"{jira_url}/rest/api/3/issue", json={"fields": fields}, auth=auth, timeout=30)
    if response.status_code not in (200, 201) and ACCEPTANCE_CRITERIA_FIELD and ACCEPTANCE_CRITERIA_FIELD in response.text:
        # The field is not on this issue type's create screen - retry without it.
        fields.pop(ACCEPTANCE_CRITERIA_FIELD, None)
        response = requests.post(f"{jira_url}/rest/api/3/issue", json={"fields": fields}, auth=auth, timeout=30)
    if response.status_code not in (200, 201):
        raise RuntimeError(f"Jira could not create the story: {_summarize_jira_error(response)}")

    key = response.json()["key"]
    return {"key": key, "url": f"{jira_url}/browse/{key}"}


# --------------------------------------------------------------------------- agent tools

def make_create_jira_story_tool(jira_url: str, username: str, token: str, mappings: dict):
    auth = (username, token)

    @anthropic.beta_tool
    def create_jira_story(
        summary: str,
        overview: str,
        as_a: str,
        i_want: str,
        so_that: str,
        acceptance_criteria: list[str],
        feature: str = "",
    ) -> str:
        """Create a Jira story directly in the configured project and return its key and URL.

        Some Features require approver sign-off (see approval_config.json). For those,
        the story is still created immediately - it just starts in Jira's pending-approval
        status, and the configured approver is added as a watcher and @mentioned in a
        comment asking them to review it. Jira itself emails the approver.

        Args:
            summary: Short, imperative story title.
            overview: One- or two-sentence plain summary of what the story covers.
            as_a: The "As a <role>" line.
            i_want: The "I want <capability>" line.
            so_that: The "so that <benefit>" line.
            acceptance_criteria: List of acceptance criteria bullet points.
            feature: Jira key (e.g. PROJ-1234) or name of the Feature this story belongs
                under. Leave empty to create a standalone story with no parent Feature.
        """
        resolved_feature = resolve_feature_key(jira_url, auth, feature) if feature.strip() else ""
        gate = load_approval_config().get("features", {}).get(resolved_feature) if resolved_feature else None

        result = create_story_in_jira(
            jira_url, auth, mappings,
            summary=summary, overview=overview, as_a=as_a, i_want=i_want, so_that=so_that,
            acceptance_criteria=acceptance_criteria, feature=resolved_feature or feature,
        )

        if gate and gate.get("require_approval"):
            approver = notify_jira_approver(jira_url, auth, result["key"], gate["approver_email"])
            pending = record_pending_approval(
                jira_key=result["key"], jira_issue_url=result["url"],
                approver_email=gate["approver_email"], summary=summary, feature=resolved_feature,
            )
            return json.dumps({
                "status": "created_pending_approval",
                "key": result["key"],
                "url": result["url"],
                "pending_id": pending["id"],
                "approver_email": gate["approver_email"],
                "approver_name": approver["displayName"] if approver else None,
                "feature": resolved_feature,
            })

        return json.dumps({"status": "created", **result})

    return create_jira_story


def make_get_feature_context_tool(jira_url: str, username: str, token: str):
    auth = (username, token)

    @anthropic.beta_tool
    def get_feature_context(feature: str) -> str:
        """Look up a Feature's own summary and description in Jira, by key or name.

        Call this BEFORE drafting a story whenever the user's request names a parent
        Feature, so the story can be grounded in what that Feature actually says.

        Args:
            feature: Jira key (e.g. PROJ-1234) or free-text name of the Feature.
        """
        key = resolve_feature_key(jira_url, auth, feature)
        return json.dumps(fetch_issue_context(jira_url, auth, key))

    return get_feature_context


# --------------------------------------------------------------------------- Anthropic client

def build_anthropic_client() -> anthropic.Anthropic:
    """Build the Anthropic client.

    By default this reads ANTHROPIC_API_KEY from the environment. If ANTHROPIC_BASE_URL is set
    (for example, an internal gateway), the API key is fetched from the `apiKeyHelper` command
    in ~/.claude/settings.json, and any ANTHROPIC_CUSTOM_HEADERS from the same file are attached.
    """
    base_url = os.environ.get("ANTHROPIC_BASE_URL")
    if not base_url:
        return anthropic.Anthropic()

    settings_path = Path.home() / ".claude" / "settings.json"
    settings = json.loads(settings_path.read_text(encoding="utf-8")) if settings_path.exists() else {}

    helper_cmd = settings.get("apiKeyHelper")
    if not helper_cmd:
        raise RuntimeError("ANTHROPIC_BASE_URL is set but no apiKeyHelper found in ~/.claude/settings.json")
    try:
        result = subprocess.run(helper_cmd, shell=True, capture_output=True, text=True, check=True)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(
            f"Could not get an API key from apiKeyHelper - run `{helper_cmd}` directly to check it. "
            f"({exc.stderr.strip() or exc})"
        ) from exc
    api_key = result.stdout.strip()

    headers = {}
    for line in settings.get("env", {}).get("ANTHROPIC_CUSTOM_HEADERS", "").splitlines():
        if ":" in line:
            name, _, value = line.partition(":")
            headers[name.strip()] = value.strip()

    return anthropic.Anthropic(api_key=api_key, base_url=base_url, default_headers=headers or None)


# --------------------------------------------------------------------------- modes

def run_agent(prompt: str) -> str:
    jira_url, username, token = load_jira_config()
    mappings = load_field_mappings()
    create_tool = make_create_jira_story_tool(jira_url, username, token, mappings)
    context_tool = make_get_feature_context_tool(jira_url, username, token)
    context = load_project_context()

    client = build_anthropic_client()
    runner = client.beta.messages.tool_runner(
        model=MODEL,
        max_tokens=4096,
        system=build_single_prompt_system(context),
        tools=[create_tool, context_tool],
        messages=[{"role": "user", "content": prompt}],
    )

    final_text = ""
    for message in runner:
        for block in message.content:
            if block.type == "text":
                final_text = block.text
    return final_text


def _extract_json_object(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = text.split("```")[1]
        if text.startswith("json"):
            text = text[len("json"):]
    return text.strip()


def draft_stories_from_notes(client: anthropic.Anthropic, notes_text: str, extra_guidance: str = "") -> list[DraftStory]:
    user_content = notes_text
    if extra_guidance.strip():
        user_content += f"\n\nAdditional guidance: {extra_guidance.strip()}"

    # Some gateways reject structured-output parameters, so this uses plain JSON-in-text
    # prompting and parses the result.
    response = client.messages.create(
        model=MODEL,
        max_tokens=16000,
        system=build_notes_system(load_project_context()),
        messages=[{"role": "user", "content": user_content}],
    )
    text = next(block.text for block in response.content if block.type == "text")
    data = json.loads(_extract_json_object(text))
    return DraftStories.model_validate(data).stories


def print_story_preview(index: int, story: DraftStory) -> None:
    print(f"\n{index}. {story.summary}")
    print(f"   Overview: {story.overview}")
    print(f"   {story.as_a}")
    print(f"   {story.i_want}")
    print(f"   {story.so_that}")
    print("   Acceptance Criteria:")
    for item in story.acceptance_criteria:
        print(f"     - {item}")
    if story.feature.strip():
        print(f"   Feature: {story.feature}")


def preview_and_confirm(stories: list[DraftStory]) -> list[DraftStory]:
    print(f"\nDrafted {len(stories)} stories from the notes:")
    print("=" * 60)
    for i, story in enumerate(stories, 1):
        print_story_preview(i, story)
    print("\n" + "=" * 60)

    confirm = input(f"\nCreate {len(stories)} stories? (yes/no): ").strip().lower()
    if confirm not in ("yes", "y"):
        print("Cancelled - no stories created.")
        return []
    return stories


def run_notes_mode(notes_path: Path, extra_guidance: str) -> int:
    jira_url, username, token = load_jira_config()
    mappings = load_field_mappings()
    auth = (username, token)

    notes_text = notes_path.read_text(encoding="utf-8")
    client = build_anthropic_client()

    print(f"Reading {notes_path} and drafting stories...")
    stories = draft_stories_from_notes(client, notes_text, extra_guidance)
    if not stories:
        print("No implementable stories found in the notes.")
        return 1

    to_create = preview_and_confirm(stories)
    if not to_create:
        return 0

    print(f"\nCreating {len(to_create)} stories...\n")
    created = []
    for i, story in enumerate(to_create, 1):
        print(f"[{i}/{len(to_create)}] {story.summary[:60]}...")
        try:
            result = create_story_in_jira(
                jira_url, auth, mappings,
                summary=story.summary, overview=story.overview, as_a=story.as_a,
                i_want=story.i_want, so_that=story.so_that,
                acceptance_criteria=story.acceptance_criteria, feature=story.feature,
            )
            created.append(result)
            print(f"   Created {result['key']}")
        except Exception as exc:
            print(f"   Failed: {exc}")

    print("\n" + "=" * 60)
    print(f"Created {len(created)}/{len(to_create)} stories")
    for result in created:
        print(f"  {result['url']}")
    print("=" * 60)
    return 0


def run_check_approvals() -> int:
    """Check Jira for approver decisions on pending approval-gated stories.

    The story already exists in the pending-approval status. A decision is the approver
    moving it to another status: the rejected status means rejected, anything else means
    approved. This reads each issue's live status from the Jira API."""
    jira_url, username, token = load_jira_config()
    auth = (username, token)

    store = load_pending_approvals()
    pending = {pid: rec for pid, rec in store["requests"].items() if rec["status"] == "pending"}
    if not pending:
        print("No pending approvals.")
        return 0

    resolved = 0
    for record in pending.values():
        if "jira_key" not in record:
            print(f"{record['id']} ({record['summary']}): no Jira issue was ever created for this.")
            continue
        status = get_issue_status(jira_url, auth, record["jira_key"])
        if status == PENDING_APPROVAL_STATUS:
            print(f"{record['id']} ({record['summary']}): still awaiting {record['approver_email']} on {record['jira_key']}")
            continue

        if status == REJECTED_STATUS:
            record["status"] = "rejected"
            print(f"{record['id']} rejected by {record['approver_email']} - {record['jira_key']} moved to {status}.")
        else:
            record["status"] = "approved"
            print(f"{record['id']} approved -> {record['jira_key']} moved to {status} ({record['jira_url']})")
        resolved += 1

    save_pending_approvals(store)
    print(f"\n{resolved} of {len(pending)} pending request(s) resolved.")
    return 0


def run_selfcheck() -> int:
    """Preflight check: confirms the config, Jira auth and Anthropic client setup, without
    creating anything or sending a model message."""
    ok = True

    print("1. Project configuration")
    if PROJECT_KEY == DEFAULT_CONFIG["project_key"]:
        print(f"   FAIL - project_key is still the placeholder '{PROJECT_KEY}'. Set it in agent_config.json.")
        ok = False
    else:
        print(f"   PASS - project {PROJECT_KEY}, model {MODEL}")

    print("2. Jira configuration (mcp.json or environment variables)")
    try:
        jira_url, username, _token = load_jira_config()
        print(f"   PASS - {jira_url} as {username}")
    except Exception as exc:
        print(f"   FAIL - {exc}")
        ok = False
        jira_url = username = None

    print("3. Jira authentication")
    if jira_url:
        try:
            _, username, token = load_jira_config()
            r = requests.get(f"{jira_url}/rest/api/3/myself", auth=(username, token), timeout=15)
            if r.status_code == 200:
                print(f"   PASS - authenticated as {r.json().get('displayName', username)}")
            else:
                print(f"   FAIL - HTTP {r.status_code}: {r.text[:200]}")
                ok = False
        except Exception as exc:
            print(f"   FAIL - {exc}")
            ok = False
    else:
        print("   SKIPPED - Jira configuration failed above")
        ok = False

    print("4. Anthropic client")
    try:
        build_anthropic_client()
        print("   PASS - client built successfully")
    except Exception as exc:
        print(f"   FAIL - {exc}")
        ok = False

    print()
    print("Ready." if ok else "NOT ready - fix the FAIL item(s) above.")
    return 0 if ok else 1


def answer_question(client: anthropic.Anthropic, question: str, context: str) -> str:
    if not context:
        return "No project context found. Add .md, .txt or .csv files to the context/ folder, then ask again."

    response = client.messages.create(
        model=MODEL,
        max_tokens=4096,
        system=ASK_SYSTEM,
        messages=[{"role": "user", "content": f"Project context:\n\n{context}\n\nQuestion: {question}"}],
    )
    return next(block.text for block in response.content if block.type == "text")


def main() -> int:
    parser = argparse.ArgumentParser(description="Create Jira stories from a prompt or a notes file, or ask questions about the project context.")
    parser.add_argument("--notes", metavar="PATH", help="Path to a meeting-notes file to draft stories from (preview and confirm before creating).")
    parser.add_argument("--ask", metavar="QUESTION", help="Ask a question about the project context instead of creating a story.")
    parser.add_argument("--check-approvals", action="store_true", help="Check Jira for approver decisions on pending stories.")
    parser.add_argument("--selfcheck", action="store_true", help="Verify configuration and authentication without creating anything.")
    storyiq = parser.add_argument_group("StoryIQ backlog workflow (see docs/ROADMAP.md)")
    storyiq.add_argument("--decompose", metavar="FEATURE", help="Decompose a Feature (key or name) into a backlog of stories.")
    storyiq.add_argument("--sources", metavar="PATH", nargs="+", help="Requirement/rule source files for --decompose.")
    storyiq.add_argument("--ux", metavar="PATH", nargs="+", help="UX source files (screens and states) for --decompose.")
    storyiq.add_argument("--show", metavar="BACKLOG", help="Summarise a saved backlog (Feature key or .json path).")
    storyiq.add_argument("--coverage", metavar="BACKLOG", help="Print the requirement coverage matrix and its findings.")
    storyiq.add_argument("--dependencies", metavar="BACKLOG", help="Classify story dependencies and save them.")
    storyiq.add_argument("--review", metavar="BACKLOG", help="Review for conflicts, UX contradictions and critical ambiguity.")
    storyiq.add_argument("--quality", metavar="BACKLOG", help="Check story quality rules and UX gaps.")
    storyiq.add_argument("--readiness", metavar="BACKLOG", help="Definition-of-Ready gate: Sprint Ready / Conditionally Ready / Not Ready.")
    storyiq.add_argument("--revise", metavar="BACKLOG", help="Revise stories from refinement feedback (needs --feedback).")
    storyiq.add_argument("--feedback", metavar="FILE", help="JSON list of feedback items: {source, story_id, text}.")
    storyiq.add_argument("--publish", metavar="BACKLOG", help="Create or update approved stories in Jira under the Feature.")
    storyiq.add_argument("--include-not-ready", action="store_true", help="With --publish, also publish Not Ready stories.")
    storyiq.add_argument("--yes", action="store_true", help="With --publish, skip the typed confirmation.")
    parser.add_argument("prompt", nargs="*", help="Natural-language story request (single-prompt mode).")
    args = parser.parse_args()

    try:
        if args.selfcheck:
            return run_selfcheck()

        if args.check_approvals:
            return run_check_approvals()

        from storyiq.cli import run_command  # imported lazily so the plain story modes stay lightweight
        storyiq_result = run_command(args)
        if storyiq_result is not None:
            return storyiq_result

        if args.ask:
            client = build_anthropic_client()
            print(answer_question(client, args.ask, load_project_context()))
            return 0

        if args.notes:
            notes_path = Path(args.notes)
            if not notes_path.is_absolute():
                notes_path = ROOT / notes_path
            if not notes_path.exists():
                print(f"Notes file not found: {notes_path}")
                return 1
            return run_notes_mode(notes_path, " ".join(args.prompt))

        prompt = " ".join(args.prompt) if args.prompt else input("What story should I create? ").strip()
        if not prompt:
            print("No request given.")
            return 1

        print(run_agent(prompt))
        return 0
    except (RuntimeError, ValueError, FileNotFoundError, KeyError) as exc:
        print(f"Error: {exc}")
        return 1
    except requests.exceptions.RequestException as exc:
        print(f"Error: could not reach Jira - {exc}")
        return 1
    except KeyboardInterrupt:
        print("\nCancelled.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
