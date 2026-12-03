import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import jira_agent as ja  # noqa: E402


class AdfTests(unittest.TestCase):
    def test_bullet_list_has_one_item_per_criterion(self):
        doc = ja.build_bullet_list_adf(["a", "b"])
        items = doc["content"][0]["content"]
        self.assertEqual(len(items), 2)
        self.assertEqual(items[1]["content"][0]["content"][0]["text"], "b")

    def test_description_includes_criteria_list_only_when_given(self):
        with_ac = ja.build_adf_description("o", "As a x", "I want y", "so that z", ["c1"])
        without_ac = ja.build_adf_description("o", "As a x", "I want y", "so that z", [])
        self.assertEqual(with_ac["content"][-1]["type"], "bulletList")
        self.assertEqual(without_ac["content"][-1]["type"], "paragraph")

    def test_adf_round_trips_to_plain_text(self):
        doc = ja.build_adf_description("overview", "As a x", "I want y", "so that z", ["c1"])
        text = ja.adf_to_plain_text(doc)
        self.assertIn("overview", text)
        self.assertIn("- c1", text)


class ParsingTests(unittest.TestCase):
    def test_extract_json_strips_code_fence(self):
        self.assertEqual(ja._extract_json_object('```json\n{"a": 1}\n```'), '{"a": 1}')

    def test_extract_json_passes_plain_json_through(self):
        self.assertEqual(ja._extract_json_object('  {"a": 1}  '), '{"a": 1}')


class ContextTests(unittest.TestCase):
    def test_loads_supported_files_and_skips_readme(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            (tmp_path / "README.md").write_text("docs, not context", encoding="utf-8")
            (tmp_path / "notes.md").write_text("real context", encoding="utf-8")
            (tmp_path / "image.png").write_bytes(b"\x89PNG")
            with mock.patch.object(ja, "CONTEXT_DIR", tmp_path):
                text = ja.load_project_context()
        self.assertIn("real context", text)
        self.assertNotIn("docs, not context", text)

    def test_missing_context_dir_returns_empty(self):
        with mock.patch.object(ja, "CONTEXT_DIR", Path("does-not-exist")):
            self.assertEqual(ja.load_project_context(), "")


class FeatureKeyTests(unittest.TestCase):
    def test_project_key_is_resolved_without_a_network_call(self):
        with mock.patch.object(ja, "PROJECT_KEY", "ABC"):
            with mock.patch.object(ja.requests, "get") as get:
                self.assertEqual(ja.resolve_feature_key("https://x", ("u", "t"), "abc-12"), "ABC-12")
                get.assert_not_called()


class FieldMappingTests(unittest.TestCase):
    def test_value_wrappers_and_labels(self):
        fields = {}
        ja.apply_field_mappings(
            fields,
            {"_comment": "ignored", "labels": ["l1"], "customfield_1": {"value": "v"}, "customfield_2": 5},
            "https://x", ("u", "t"),
        )
        self.assertEqual(fields, {"labels": ["l1"], "customfield_1": "v", "customfield_2": 5})


class ConfigTests(unittest.TestCase):
    def test_defaults_are_generic(self):
        self.assertEqual(ja.DEFAULT_CONFIG["project_key"], "PROJ")
        self.assertEqual(ja.DEFAULT_CONFIG["default_labels"], [])

    def test_missing_jira_settings_raise_clear_error(self):
        with mock.patch.object(ja, "MCP_FILE", Path("missing-mcp.json")), mock.patch.dict("os.environ", {}, clear=True):
            with self.assertRaises(RuntimeError) as ctx:
                ja.load_jira_config()
        self.assertIn("JIRA_URL", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
