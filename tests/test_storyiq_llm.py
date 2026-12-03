"""Model-stage tests with a fake client: checks JSON handling, retries and how replies are applied.
No network calls are made."""

import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from storyiq import llm, llm_stages  # noqa: E402
from storyiq.models import (  # noqa: E402
    AcCategory, AcceptanceCriterion, Backlog, Feature, Requirement, Story,
)


class FakeMessages:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        text = self.replies.pop(0)
        return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=text)])


class FakeClient:
    def __init__(self, *replies):
        self.messages = FakeMessages(replies)


def _valid_decompose():
    return json.dumps({
        "requirements": [{"id": "R1", "text": "Users can save drafts", "kind": "requirement"}],
        "ux_catalog": {},
        "strategy": {"approach": "user journey", "slices": [], "risks": [], "not_sliced_by": []},
        "stories": [{
            "id": "S1", "title": "Save a draft", "story_type": "functional", "persona": "analyst",
            "need": "save work", "value": "no loss", "requirement_refs": ["R1"],
            "acceptance_criteria": [{"category": "happy_path", "text": "The draft is saved"}],
        }],
    })


class JsonCallTests(unittest.TestCase):
    def test_returns_validated_model(self):
        client = FakeClient(_valid_decompose())
        result = llm_stages.DecomposeResult.model_validate_json(_valid_decompose())
        out = llm.complete_json(client, "m", "sys", "user", llm_stages.DecomposeResult)
        self.assertEqual(out.stories[0].title, result.stories[0].title)

    def test_retries_once_with_error_feedback_after_bad_json(self):
        client = FakeClient("not json at all", _valid_decompose())
        out = llm.complete_json(client, "m", "sys", "user", llm_stages.DecomposeResult)
        self.assertEqual(len(out.stories), 1)
        second_call = client.messages.calls[1]["messages"]
        self.assertIn("Your reply was not valid", second_call[-1]["content"])

    def test_gives_up_after_retries(self):
        client = FakeClient("bad", "still bad")
        with self.assertRaises(llm.LLMError):
            llm.complete_json(client, "m", "sys", "user", llm_stages.DecomposeResult)

    def test_refusal_is_reported(self):
        client = FakeClient()
        client.messages.create = lambda **kw: SimpleNamespace(stop_reason="refusal", content=[])
        with self.assertRaises(llm.LLMError) as ctx:
            llm.complete_json(client, "m", "sys", "user", llm_stages.DecomposeResult)
        self.assertIn("declined", str(ctx.exception))

    def test_max_tokens_truncation_is_reported(self):
        client = FakeClient()
        client.messages.create = lambda **kw: SimpleNamespace(stop_reason="max_tokens", content=[])
        with self.assertRaises(llm.LLMError) as ctx:
            llm.complete_json(client, "m", "sys", "user", llm_stages.DecomposeResult)
        self.assertIn("cut off", str(ctx.exception))


class DecomposeTests(unittest.TestCase):
    def test_decompose_builds_backlog_and_prompt_mentions_slicing_guidance(self):
        client = FakeClient(_valid_decompose())
        backlog = llm_stages.decompose(client, "m", Feature(key="PROJ-1", summary="Drafts"), "src text", "")
        self.assertEqual(backlog.feature.key, "PROJ-1")
        self.assertEqual(backlog.stories[0].id, "S1")
        system = client.messages.calls[0]["system"]
        self.assertIn("Do NOT create one Story per screen", system)
        self.assertIn("persona to \"\"", system.replace("persona set to \"\"", "persona to \"\""))


class DependencyStageTests(unittest.TestCase):
    def test_apply_dependencies_sets_links_and_no_dependency_flag(self):
        backlog = Backlog(feature=Feature(key="PROJ-1"), stories=[
            Story(id="S1", title="a"), Story(id="S2", title="b"),
        ])
        reply = json.dumps({"stories": [
            {"story_id": "S1", "dependencies": [{"kind": "blocks", "target": "S2"}], "no_dependencies": False},
            {"story_id": "S2", "dependencies": [], "no_dependencies": True},
        ]})
        result = llm_stages.DependencyResult.model_validate_json(reply)
        llm_stages.apply_dependencies(backlog, result)
        self.assertEqual(backlog.story("S1").dependencies[0].target, "S2")
        self.assertTrue(backlog.story("S2").no_dependencies)


class RevisionTests(unittest.TestCase):
    def _backlog(self):
        return Backlog(
            feature=Feature(key="PROJ-1"),
            requirements=[Requirement(id="R1", text="x")],
            stories=[
                Story(id="S1", title="Save", persona="a", need="n", value="v", requirement_refs=["R1"],
                      acceptance_criteria=[AcceptanceCriterion(category=AcCategory.HAPPY_PATH, text="Saved and confirmed")],
                      jira_key="PROJ-7", published_hash="abc"),
                Story(id="S2", title="Other", persona="a", need="n", value="v", requirement_refs=["R1"],
                      acceptance_criteria=[AcceptanceCriterion(category=AcCategory.HAPPY_PATH, text="Other works")]),
            ],
        )

    def test_revision_replaces_only_listed_stories_and_keeps_jira_link(self):
        b = self._backlog()
        revision = llm_stages.RevisionResult(
            updated_stories=[Story(id="S1", title="Save and notify", persona="a", need="n", value="v",
                                   requirement_refs=["R1"],
                                   acceptance_criteria=[AcceptanceCriterion(category=AcCategory.HAPPY_PATH, text="Saved and notified")])],
            changes=[llm_stages.StoryChange(story_id="S1", field="title", before="Save", after="Save and notify", feedback_index=0)],
        )
        changes = llm_stages.apply_revision(b, revision)
        self.assertEqual(b.story("S1").title, "Save and notify")
        self.assertEqual(b.story("S1").jira_key, "PROJ-7")
        self.assertEqual(b.story("S1").published_hash, "abc")
        self.assertEqual(b.story("S2").title, "Other")
        self.assertEqual(changes[0].story_id, "S1")

    def test_new_story_gets_a_fresh_id(self):
        b = self._backlog()
        revision = llm_stages.RevisionResult(new_stories=[Story(id="S1", title="Audit log")])
        llm_stages.apply_revision(b, revision)
        self.assertIsNotNone(b.story("S3"))
        self.assertEqual(b.story("S3").title, "Audit log")

    def test_removed_story_is_dropped(self):
        b = self._backlog()
        llm_stages.apply_revision(b, llm_stages.RevisionResult(removed_story_ids=["S2"]))
        self.assertIsNone(b.story("S2"))


if __name__ == "__main__":
    unittest.main()
