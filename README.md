# Jira Story Agent

A small Python agent (`jira_agent.py`) that uses Claude and the Jira REST API v3 to:

1. **Create Jira stories** from a single natural-language request, or by drafting several
   stories out of a meeting-notes file.
2. **Answer questions** about your project, grounded only in the files you put in `context/`.
3. **Gate stories behind an approver** for chosen Features, using Jira's own status,
   watcher and @mention notifications.

Every project-specific setting is in a config file, so the same code works for any Jira
project. Planned capabilities (story decomposition, coverage matrix, readiness gate and
more) are listed in [docs/ROADMAP.md](docs/ROADMAP.md).

## Setup

1. Install Python 3.10 or newer and the dependencies:
   ```bash
   pip install -r requirements.txt
   ```
2. **Jira credentials.** Copy `mcp.json.example` to `mcp.json` and fill in your Jira URL,
   email and an [Atlassian API token](https://id.atlassian.com/manage-profile/security/api-tokens).
   Alternatively set `JIRA_URL`, `JIRA_USERNAME` and `JIRA_API_TOKEN` as environment variables.
   `mcp.json` is git-ignored; never commit it.
3. **Anthropic access.** Set `ANTHROPIC_API_KEY` in your environment. If you reach the API
   through a gateway (`ANTHROPIC_BASE_URL` set), the agent instead takes the key from the
   `apiKeyHelper` command in `~/.claude/settings.json`, the same way Claude Code does.
4. **Project settings.** Edit `agent_config.json`:

   | Key | Meaning |
   |---|---|
   | `project_key` | Your Jira project key (required; the placeholder `PROJ` fails the self-check) |
   | `story_issue_type` / `feature_issue_type` | Issue type names in your project (`Story` / `Feature`) |
   | `model` | Claude model ID |
   | `default_labels` | Labels added to every created story |
   | `acceptance_criteria_field` | Custom field ID (e.g. `customfield_10059`) for a dedicated Acceptance Criteria field; leave empty to keep criteria in the description only |
   | `approvers_field` | Custom field ID of an approvers user-picker, if your workflow has one |
   | `pending_approval_status` / `rejected_status` | Status names used by the approval gate |

5. Run the self-check:
   ```bash
   python jira_agent.py --selfcheck
   ```

## Usage

```bash
# Create one story immediately (no confirmation prompt, by design)
python jira_agent.py "Add retry logic to the file upload endpoint for transient failures"

# Create it under a parent Feature (by key or by name); the story is grounded in the Feature's description
python jira_agent.py "Add an export button to the reports page under Feature PROJ-123"

# Draft several stories from a notes file; shows a preview and asks for a typed 'yes' first
python jira_agent.py --notes meeting_notes.txt

# Ask a question answered only from the files in context/
python jira_agent.py --ask "What happens when a file fails validation?"

# Report on approval-gated stories (approved / rejected / still waiting)
python jira_agent.py --check-approvals
```

## Optional configuration

- **`context/`**: background files (`.md`, `.txt`, `.csv`) that inform story wording and
  answer `--ask` questions. Git-ignored except for its README.
- **`jira_field_mappings.json`**: extra fields applied to every created story. Plain values
  or `{"value": ...}` wrappers; `assignee` accepts `{"emailAddress": "..."}` and is resolved
  to an account ID. Example:
  ```json
  {
    "labels": ["team-label"],
    "customfield_12345": {"value": "2026 Q3"},
    "assignee": {"emailAddress": "person@example.com"}
  }
  ```
- **`approval_config.json`**: gate stories under a specific Feature:
  ```json
  {
    "features": {
      "PROJ-123": {"require_approval": true, "approver_email": "approver@example.com"}
    }
  }
  ```
  A gated story is still created immediately. The approver is added as a watcher (and to
  `approvers_field` if configured) and @mentioned in a comment, so Jira itself sends the
  notification. The agent never sends email. The approver must be a different Jira account
  from the one in `mcp.json`, because Jira does not notify you about your own changes.
  Resolve decisions with `--check-approvals`: a story still in the pending status is waiting,
  the rejected status means rejected, and any other status means approved.

## How it works

- `run_agent()` gives Claude two tools: `get_feature_context` (reads a parent Feature's
  summary and description) and `create_jira_story` (creates the issue, then applies the
  approval gate if one is configured).
- `run_notes_mode()` drafts all stories as JSON in one model call, shows a preview, and
  creates each only after you confirm.
- Generated stories never cite their source (no "per the meeting notes", no requirement-ID
  tags); undecided items are stated in plain language inside the acceptance criterion.

## Tests

```bash
python -m unittest discover -s tests
```

## Security notes

- `mcp.json`, `.env`, `pending_approvals.json` and everything in `context/` are git-ignored.
- Use a least-privilege Jira account for the API token, and rotate it if it is ever shared.
