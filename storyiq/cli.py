"""Command-line entry points for StoryIQ. jira_agent.py dispatches to run_command() with the parsed args."""

from __future__ import annotations

import json
from pathlib import Path

from . import analysis, llm_stages, publish, store
from .models import Backlog, Feature, Finding

BACKLOG_DIR_NAME = "backlogs"


def _client_and_model(config: dict):
    import jira_agent  # local import: jira_agent imports this package lazily too
    return jira_agent.build_anthropic_client(), config["model"]


def _root_dir() -> Path:
    return Path(__file__).resolve().parent.parent


def _backlog_dir() -> Path:
    path = _root_dir() / BACKLOG_DIR_NAME
    path.mkdir(exist_ok=True)
    return path


def _read_sources(paths: list[str]) -> str:
    parts = []
    for p in paths:
        path = Path(p)
        if not path.is_absolute():
            path = _root_dir() / path
        parts.append(f"### Source: {path.name}\n{path.read_text(encoding='utf-8').strip()}")
    return "\n\n".join(parts)


def _print_findings(findings: list[Finding]) -> None:
    if not findings:
        print("  none")
        return
    order = {"error": 0, "warn": 1, "info": 2}
    for f in sorted(findings, key=lambda x: (order.get(x.severity, 3), x.story_id)):
        where = f" [{f.story_id}]" if f.story_id else ""
        print(f"  {f.severity.upper():5} {f.code}{where}: {f.message}")


def _print_table(headers: list[str], rows: list[list[str]]) -> None:
    widths = [max(len(str(x)) for x in col) for col in zip(headers, *rows)] if rows else [len(h) for h in headers]
    line = "  ".join(h.ljust(w) for h, w in zip(headers, widths))
    print(line)
    print("  ".join("-" * w for w in widths))
    for row in rows:
        print("  ".join(str(c).ljust(w) for c, w in zip(row, widths)))


# --------------------------------------------------------------------------- commands

def cmd_decompose(feature_ref: str, sources: list[str], ux: list[str]) -> int:
    import jira_agent
    jira_url, username, token = jira_agent.load_jira_config()
    auth = (username, token)
    key = jira_agent.resolve_feature_key(jira_url, auth, feature_ref)
    ctx = jira_agent.fetch_issue_context(jira_url, auth, key)
    feature = Feature(key=key, summary=ctx["summary"], description=ctx["description"])

    client, model = _client_and_model(jira_agent.CONFIG)
    print(f"Decomposing {key} ({feature.summary})...")
    backlog = llm_stages.decompose(client, model, feature, _read_sources(sources), _read_sources(ux))
    path = store.save(backlog, store.resolve_path(key, _backlog_dir()))
    print(f"Saved {len(backlog.stories)} stories, {len(backlog.requirements)} requirements to {path}")
    print("Run --coverage, --dependencies, --review, --quality and --readiness next.")
    return 0


def _load(target: str) -> tuple[Backlog, Path]:
    return store.load(target, _backlog_dir())


def cmd_show(target: str) -> int:
    backlog, path = _load(target)
    print(f"{backlog.feature.key}: {backlog.feature.summary}  ({path.name}, v{backlog.version})")
    print(f"Requirements: {len(backlog.requirements)}   UX screens: {len(backlog.ux_catalog)}   Stories: {len(backlog.stories)}")
    print(f"Story types: {analysis.story_type_breakdown(backlog)}")
    rows = [[s.id, s.story_type.value, s.title[:70], s.jira_key or "-"] for s in backlog.stories]
    _print_table(["ID", "Type", "Title", "Jira"], rows)
    return 0


def cmd_coverage(target: str) -> int:
    backlog, _ = _load(target)
    print("Coverage matrix: requirement / rule -> stories -> status")
    rows = [[r.requirement_id, r.kind, ", ".join(r.story_ids) or "-", r.status, r.text[:60]]
            for r in analysis.coverage_matrix(backlog)]
    _print_table(["Req", "Kind", "Stories", "Status", "Text"], rows)
    print("\nFindings:")
    _print_findings(analysis.coverage_findings(backlog))
    return 0


def cmd_dependencies(target: str) -> int:
    backlog, path = _load(target)
    client, model = _client_and_model(_config())
    print("Classifying dependencies...")
    result = llm_stages.infer_dependencies(client, model, backlog)
    llm_stages.apply_dependencies(backlog, result)
    backlog.history.append("Dependencies classified")
    store.save(backlog, path)
    rows = [[s.id, ", ".join(f"{d.kind.value}:{d.target}" for d in s.dependencies) or ("none" if s.no_dependencies else "-")]
            for s in backlog.stories]
    _print_table(["Story", "Dependencies"], rows)
    print("\nStructural findings:")
    _print_findings(analysis.dependency_findings(backlog))
    notes = [(s.id, n) for s in backlog.stories for n in _slicing_notes(result, s.id)]
    if notes:
        print("\nPoor-slicing notes (consider re-slicing):")
        for sid, note in notes:
            print(f"  [{sid}] {note}")
    return 0


def _slicing_notes(result, story_id: str) -> list[str]:
    entry = next((e for e in result.stories if e.story_id == story_id), None)
    return entry.poor_slicing_notes if entry else []


def cmd_review(target: str) -> int:
    backlog, _ = _load(target)
    client, model = _client_and_model(_config())
    print("Reviewing for conflicts, UX contradictions and critical ambiguity...")
    findings = llm_stages.review_judgement(client, model, backlog)
    _print_findings(findings)
    return 0


def cmd_quality(target: str) -> int:
    backlog, _ = _load(target)
    print("Story quality findings (structure and rules):")
    findings = analysis.quality_findings(backlog) + analysis.ux_findings(backlog)
    _print_findings(findings)
    return 0


def cmd_readiness(target: str) -> int:
    backlog, _ = _load(target)
    rows_data = analysis.readiness(backlog)
    checks = list(rows_data[0].checks) if rows_data else []
    rows = []
    for row in rows_data:
        rows.append([row.story_id, row.verdict.value] + [
            {"pass": "ok", "warn": "WARN", "fail": "FAIL"}[row.checks[c]] for c in checks])
    _print_table(["Story", "Verdict"] + [c.split()[0] for c in checks], rows)
    counts = {v.value: sum(1 for r in rows_data if r.verdict == v) for v in analysis.Verdict}
    print(f"\nSprint Ready: {counts['Sprint Ready']}   Conditionally Ready: {counts['Conditionally Ready']}   "
          f"Not Ready: {counts['Not Ready']}")
    print("\nCheck legend: " + "; ".join(f"{i + 1}={c}" for i, c in enumerate(checks)))
    return 0


def cmd_revise(target: str, feedback_path: str) -> int:
    backlog, path = _load(target)
    raw = json.loads(Path(feedback_path).read_text(encoding="utf-8"))
    items = [llm_stages.FeedbackItem.model_validate(i) for i in raw]
    client, model = _client_and_model(_config())
    print(f"Revising {len(backlog.stories)} stories from {len(items)} feedback item(s)...")
    result = llm_stages.revise(client, model, backlog, items)
    changes = llm_stages.apply_revision(backlog, result)
    backlog.version += 1
    backlog.history.append(f"v{backlog.version}: {result.summary or 'revised from feedback'}")
    store.save(backlog, path)

    print("\nRevision summary:")
    print(f"  {result.summary}")
    print(f"  Feature intent preserved: {'yes' if result.feature_intent_preserved else 'NO - see note'}")
    if result.intent_note:
        print(f"  Note: {result.intent_note}")
    print("\nChanged content (feedback -> story -> field):")
    for c in changes:
        src = items[c.feedback_index] if 0 <= c.feedback_index < len(items) else None
        via = f" <- {src.source}: {src.text[:60]}" if src else ""
        print(f"  {c.story_id} {c.field}{via}")
        if c.before or c.after:
            print(f"    - {c.before[:160]}")
            print(f"    + {c.after[:160]}")
    if result.new_stories:
        print("\nNew stories: " + ", ".join(s.id for s in result.new_stories))
    if result.removed_story_ids:
        print("Removed stories: " + ", ".join(result.removed_story_ids))
    if result.cross_story_impacts:
        print("\nCross-story impacts:")
        for impact in result.cross_story_impacts:
            print(f"  - {impact}")
    print(f"\nSaved as backlog v{backlog.version}. Previous version kept in backlogs/history/.")
    return 0


def cmd_publish(target: str, include_not_ready: bool, assume_yes: bool) -> int:
    import jira_agent
    backlog, path = _load(target)
    jira_url, username, token = jira_agent.load_jira_config()
    auth = (username, token)
    verdicts = {r.story_id: r.verdict for r in analysis.readiness(backlog)}
    plan = publish.plan_publish(backlog, verdicts, include_not_ready)

    print(f"Publish plan for {backlog.feature.key} into project {jira_agent.PROJECT_KEY}:")
    _print_table(["Story", "Action", "Detail"], [[i.story_id, i.action, i.reason] for i in plan.items])
    if plan.blocked:
        print(f"Not publishing (Not Ready, fix or pass --include-not-ready): {', '.join(plan.blocked)}")
    if plan.will_write == 0:
        print("Nothing to write.")
        return 0
    if not assume_yes:
        if input(f"\nWrite {plan.will_write} change(s) to Jira? (yes/no): ").strip().lower() not in ("yes", "y"):
            print("Cancelled - nothing written to Jira.")
            return 0

    report = publish.execute_publish(
        backlog, plan,
        jira_url=jira_url, auth=auth, project_key=jira_agent.PROJECT_KEY,
        story_type=jira_agent.STORY_TYPE, mappings=jira_agent.load_field_mappings(),
        ac_field=jira_agent.ACCEPTANCE_CRITERIA_FIELD, link_type=jira_agent.CONFIG.get("blocks_link_type", "Blocks"),
        apply_mappings=jira_agent.apply_field_mappings,
    )
    store.save(backlog, path)
    print("\n".join(report))
    return 0


def _config() -> dict:
    import jira_agent
    return jira_agent.CONFIG


# --------------------------------------------------------------------------- dispatch

def run_command(args) -> int | None:
    """Run a StoryIQ command from parsed args. Returns None when no StoryIQ command was requested."""
    if args.decompose:
        return cmd_decompose(args.decompose, args.sources or [], args.ux or [])
    if args.show:
        return cmd_show(args.show)
    if args.coverage:
        return cmd_coverage(args.coverage)
    if args.dependencies:
        return cmd_dependencies(args.dependencies)
    if args.review:
        return cmd_review(args.review)
    if args.quality:
        return cmd_quality(args.quality)
    if args.readiness:
        return cmd_readiness(args.readiness)
    if args.revise:
        if not args.feedback:
            print("--revise needs --feedback <file.json>")
            return 1
        return cmd_revise(args.revise, args.feedback)
    if args.publish:
        return cmd_publish(args.publish, args.include_not_ready, args.yes)
    return None
