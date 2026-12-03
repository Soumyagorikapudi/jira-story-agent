"""StoryIQ: Feature-to-backlog workflow for the Jira story agent.

Stages: decompose -> coverage -> dependencies -> UX mapping -> quality -> readiness
-> revise (from refinement feedback) -> publish to Jira. All stages read and write one
backlog JSON file, so each can be run, reviewed and re-run on its own.
"""
