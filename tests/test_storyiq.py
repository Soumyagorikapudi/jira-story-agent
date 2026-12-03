import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from storyiq import analysis, llm, store  # noqa: E402
from storyiq.models import (  # noqa: E402
    AcCategory, AcceptanceCriterion, Backlog, Dependency, DependencyKind, Feature, OpenQuestion,
    Requirement, Story, StoryType, UXRef, UXScreen,
)
from storyiq.publish import build_description_adf, plan_publish  # noqa: E402


def _ac(cat=AcCategory.HAPPY_PATH, text="The user sees the confirmation message after saving"):
    return AcceptanceCriterion(category=cat, text=text)


def _functional(sid="S1", **kw):
    base = dict(id=sid, title="Save a draft", persona="claims analyst", need="to save a draft",
                value="work is not lost", description="Saves the draft.",
                requirement_refs=["R1"], acceptance_criteria=[_ac(), _ac(AcCategory.VALIDATION, "A blank title is rejected with a message")],
                dependencies=[], no_dependencies=True)
    base.update(kw)
    return Story(**base)


def _backlog(stories, requirements=None, ux=None):
    return Backlog(
        feature=Feature(key="PROJ-1", summary="Drafts"),
        requirements=requirements if requirements is not None else [Requirement(id="R1", text="Users can save drafts")],
        ux_catalog=ux or {},
        stories=stories,
    )


class CoverageTests(unittest.TestCase):
    def test_uncovered_requirement_is_an_error(self):
        b = _backlog([_functional()], [Requirement(id="R1", text="a"), Requirement(id="R2", text="b")])
        codes = {f.code for f in analysis.coverage_findings(b)}
        self.assertIn("uncovered_requirement", codes)

    def test_orphan_functional_story_is_flagged(self):
        b = _backlog([_functional(requirement_refs=[])])
        self.assertIn("orphan_story", {f.code for f in analysis.coverage_findings(b)})

    def test_non_user_story_without_refs_is_not_an_orphan(self):
        s = _functional(story_type=StoryType.ENABLER, persona="", requirement_refs=[], description="Set up queue")
        self.assertNotIn("orphan_story", {f.code for f in analysis.coverage_findings(_backlog([s]))})

    def test_duplicate_coverage_is_reported_as_overlap(self):
        b = _backlog([_functional("S1"), _functional("S2")])
        rows = analysis.coverage_matrix(b)
        self.assertEqual(rows[0].status, "overlap")
        self.assertIn("duplicate_coverage", {f.code for f in analysis.coverage_findings(b)})

    def test_unknown_requirement_reference(self):
        b = _backlog([_functional(requirement_refs=["R9"])])
        self.assertIn("unknown_requirement_ref", {f.code for f in analysis.coverage_findings(b)})


class QualityTests(unittest.TestCase):
    def test_fabricated_persona_on_non_user_story_is_an_error(self):
        s = _functional(story_type=StoryType.SECURITY, persona="end user", requirement_refs=["R1"], description="Encrypt at rest")
        codes = {f.code for f in analysis.quality_findings(_backlog([s]))}
        self.assertIn("fabricated_persona", codes)

    def test_functional_story_needs_persona_need_value(self):
        s = _functional(persona="", need="", value="")
        codes = [f.code for f in analysis.quality_findings(_backlog([s]))]
        self.assertIn("missing_persona", codes)
        self.assertIn("missing_need", codes)
        self.assertIn("missing_value", codes)

    def test_no_acceptance_criteria_is_an_error(self):
        s = _functional(acceptance_criteria=[])
        self.assertIn("no_acceptance_criteria", {f.code for f in analysis.quality_findings(_backlog([s]))})

    def test_vague_criterion_is_warned(self):
        s = _functional(acceptance_criteria=[_ac(text="Handled as appropriate, TBD")])
        self.assertIn("vague_criterion", {f.code for f in analysis.quality_findings(_backlog([s]))})

    def test_blocking_open_question_is_an_error(self):
        s = _functional(open_questions=[OpenQuestion(text="Who approves?", blocking=True)])
        self.assertIn("blocking_question", {f.code for f in analysis.quality_findings(_backlog([s]))})

    def test_undocumented_dependencies_are_warned(self):
        s = _functional(no_dependencies=False, dependencies=[])
        self.assertIn("dependencies_undocumented", {f.code for f in analysis.quality_findings(_backlog([s]))})


class UxTests(unittest.TestCase):
    ux = {"SCR-1": UXScreen(name="Draft", states=["empty", "saved"])}

    def test_ux_required_without_link_is_an_error(self):
        s = _functional(ux_required=True, ux_refs=[])
        self.assertIn("ux_not_linked", {f.code for f in analysis.ux_findings(_backlog([s], ux=self.ux))})

    def test_unknown_screen_is_an_error(self):
        s = _functional(ux_refs=[UXRef(screen_id="SCR-9")])
        self.assertIn("unknown_screen", {f.code for f in analysis.ux_findings(_backlog([s], ux=self.ux))})

    def test_unknown_state_is_an_error(self):
        s = _functional(ux_refs=[UXRef(screen_id="SCR-1", states=["error"])])
        self.assertIn("unknown_state", {f.code for f in analysis.ux_findings(_backlog([s], ux=self.ux))})

    def test_unassigned_state_is_a_gap_warning(self):
        s = _functional(ux_refs=[UXRef(screen_id="SCR-1", states=["empty"])])
        codes = {f.code for f in analysis.ux_findings(_backlog([s], ux=self.ux))}
        self.assertIn("ux_state_unassigned", codes)


class DependencyTests(unittest.TestCase):
    def test_cycle_is_detected(self):
        a = _functional("S1", dependencies=[Dependency(kind=DependencyKind.BLOCKED_BY, target="S2")], no_dependencies=False)
        b = _functional("S2", dependencies=[Dependency(kind=DependencyKind.BLOCKED_BY, target="S1")], no_dependencies=False)
        codes = {f.code for f in analysis.dependency_findings(_backlog([a, b]))}
        self.assertIn("dependency_cycle", codes)

    def test_blocks_direction_is_respected_for_cycles(self):
        # S1 blocks S2 and S2 blocks S1 is a cycle; S1 blocks S2 alone is not
        a = _functional("S1", dependencies=[Dependency(kind=DependencyKind.BLOCKS, target="S2")], no_dependencies=False)
        b = _functional("S2", no_dependencies=True)
        self.assertNotIn("dependency_cycle", {f.code for f in analysis.dependency_findings(_backlog([a, b]))})

    def test_unknown_dependency_target(self):
        a = _functional("S1", dependencies=[Dependency(kind=DependencyKind.REQUIRES, target="S9")], no_dependencies=False)
        self.assertIn("unknown_dependency", {f.code for f in analysis.dependency_findings(_backlog([a]))})

    def test_external_dependency_is_not_checked_against_backlog(self):
        a = _functional("S1", dependencies=[Dependency(kind=DependencyKind.EXTERNAL, target="Payments API v2")], no_dependencies=False)
        self.assertEqual(analysis.dependency_findings(_backlog([a])), [])


class ReadinessTests(unittest.TestCase):
    def test_clean_story_is_sprint_ready(self):
        rows = analysis.readiness(_backlog([_functional()]))
        self.assertEqual(rows[0].verdict, analysis.Verdict.SPRINT_READY)

    def test_warning_only_story_is_conditionally_ready(self):
        s = _functional(acceptance_criteria=[_ac(text="Handled as appropriate, TBD")])
        self.assertEqual(analysis.readiness(_backlog([s]))[0].verdict, analysis.Verdict.CONDITIONALLY_READY)

    def test_blocking_question_makes_story_not_ready(self):
        s = _functional(open_questions=[OpenQuestion(text="Who approves?", blocking=True)])
        self.assertEqual(analysis.readiness(_backlog([s]))[0].verdict, analysis.Verdict.NOT_READY)

    def test_gate_names_the_ten_spec_checks(self):
        rows = analysis.readiness(_backlog([_functional()]))
        self.assertEqual(len(rows[0].checks), 9)
        self.assertIn("No unresolved blocking question", rows[0].checks)


class ModelTests(unittest.TestCase):
    def test_content_hash_changes_when_content_changes(self):
        s = _functional()
        before = s.content_hash()
        s.acceptance_criteria.append(_ac(AcCategory.BOUNDARY, "A title of 200 characters is rejected"))
        self.assertNotEqual(before, s.content_hash())

    def test_content_hash_ignores_jira_fields(self):
        s = _functional()
        before = s.content_hash()
        s.jira_key = "PROJ-99"
        s.published_hash = "x"
        self.assertEqual(before, s.content_hash())

    def test_next_story_id_skips_used_ids(self):
        b = _backlog([_functional("S1"), _functional("S2")])
        self.assertEqual(b.next_story_id(), "S3")


class JsonExtractionTests(unittest.TestCase):
    def test_fenced_json_with_prose(self):
        self.assertEqual(llm.extract_json('Here you go:\n```json\n{"a": 1}\n```'), '{"a": 1}')

    def test_no_object_raises(self):
        with self.assertRaises(ValueError):
            llm.extract_json("no json here")


class StoreTests(unittest.TestCase):
    def test_save_keeps_previous_version_in_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "PROJ-1.json"
            b = _backlog([_functional()])
            store.save(b, path)
            b.version = 2
            store.save(b, path)
            self.assertTrue((Path(tmp) / "history" / "PROJ-1.v1.json").exists())

    def test_feature_key_maps_to_backlog_dir(self):
        self.assertEqual(store.resolve_path("PROJ-12", Path("/x")).name, "PROJ-12.json")


class PublishTests(unittest.TestCase):
    def test_non_user_description_has_no_persona_sentence(self):
        s = _functional(story_type=StoryType.DATA, persona="", description="Migrate the draft table")
        text = str(build_description_adf(s, _backlog([s])))
        self.assertNotIn("As a ", text)
        self.assertIn("non-user work", text)

    def test_not_ready_stories_are_blocked_from_publish(self):
        s = _functional(open_questions=[OpenQuestion(text="Who approves?", blocking=True)])
        b = _backlog([s])
        plan = plan_publish(b, {"S1": analysis.Verdict.NOT_READY})
        self.assertEqual(plan.blocked, ["S1"])
        self.assertEqual(plan.will_write, 0)

    def test_unchanged_published_story_is_skipped(self):
        s = _functional(jira_key="PROJ-5")
        s.published_hash = s.content_hash()
        plan = plan_publish(_backlog([s]), {"S1": analysis.Verdict.SPRINT_READY})
        self.assertEqual(plan.items[0].action, "skip")

    def test_changed_published_story_is_updated(self):
        s = _functional(jira_key="PROJ-5")
        s.published_hash = s.content_hash()
        s.title = "Save a draft and notify"
        plan = plan_publish(_backlog([s]), {"S1": analysis.Verdict.SPRINT_READY})
        self.assertEqual(plan.items[0].action, "update")


if __name__ == "__main__":
    unittest.main()
