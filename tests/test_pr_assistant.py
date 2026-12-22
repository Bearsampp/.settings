import io
import importlib.util
import json
import unittest
from pathlib import Path
from unittest.mock import patch


MODULE_PATH = (
    Path(__file__).parents[1]
    / ".common"
    / "scripts"
    / "pr_assistant.py"
)
SPEC = importlib.util.spec_from_file_location("pr_assistant", MODULE_PATH)
assistant = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(assistant)


class CommandParsingTests(unittest.TestCase):
    def test_parses_command_and_multiline_argument(self):
        self.assertEqual(
            assistant.parse_command("/ask Why?\nMore detail"),
            ("/ask", "Why?\nMore detail"),
        )

    def test_ignores_unknown_and_command_prefixes(self):
        self.assertIsNone(assistant.parse_command("/reviewer"))
        self.assertIsNone(assistant.parse_command("please /review"))

    def test_accepts_all_supported_commands(self):
        for command in assistant.COMMANDS:
            with self.subTest(command=command):
                self.assertEqual(assistant.parse_command(command), (command, ""))


class WriteGuardTests(unittest.TestCase):
    def test_documentation_paths_must_stay_under_docs(self):
        self.assertTrue(assistant.validate_doc_path("docs/setup.rst"))
        self.assertTrue(assistant.validate_doc_path("docs/guide/usage.md"))
        self.assertFalse(assistant.validate_doc_path("../docs/setup.rst"))
        self.assertFalse(assistant.validate_doc_path("docs/../README.md"))
        self.assertFalse(assistant.validate_doc_path(".github/workflows/test.md"))
        self.assertFalse(assistant.validate_doc_path("docs/secret.txt"))

    @patch.dict("os.environ", {"GITHUB_REPOSITORY": "Bearsampp/example"})
    def test_write_commands_reject_fork_prs(self):
        pr = {"head": {"repo": {"full_name": "contributor/example"}}}
        event = {
            "comment": {"author_association": "MEMBER"},
        }
        with self.assertRaisesRegex(RuntimeError, "same-repository"):
            assistant.ensure_writable_pr(pr, event)

    @patch.dict("os.environ", {"GITHUB_REPOSITORY": "Bearsampp/example"})
    def test_write_commands_require_collaborator(self):
        pr = {"head": {"repo": {"full_name": "Bearsampp/example"}}}
        event = {
            "comment": {"author_association": "CONTRIBUTOR"},
        }
        with self.assertRaisesRegex(RuntimeError, "repository collaborator"):
            assistant.ensure_writable_pr(pr, event)

    def test_changelog_selection_prefers_root_markdown_file(self):
        self.assertEqual(
            assistant.changelog_candidates(
                ["docs/CHANGELOG.md", "CHANGELOG.md", "src/changes.md", "HISTORY.rst"]
            ),
            ["CHANGELOG.md", "docs/CHANGELOG.md", "src/changes.md"],
        )

    def test_changelog_entry_is_inserted_under_title_without_replacing_history(self):
        existing = "# Changelog\n\n## 1.0.0\n\n- Previous release.\n"
        result = assistant.insert_changelog_entry(existing, "- New feature.")
        self.assertEqual(
            result,
            "# Changelog\n\n- New feature.\n\n## 1.0.0\n\n- Previous release.\n",
        )
        self.assertEqual(
            assistant.insert_changelog_entry(result, "- New feature."),
            result,
        )

    @patch.dict("os.environ", {"GITHUB_REPOSITORY": "Bearsampp/example"})
    @patch.object(assistant, "api_request")
    def test_pr_tree_resolves_commit_sha_to_tree_sha(self, api_request):
        api_request.side_effect = [
            {"tree": {"sha": "tree-sha"}},
            {"tree": [{"type": "blob", "path": "CHANGELOG.md"}]},
        ]
        paths = assistant.get_pr_tree({"head": {"sha": "commit-sha"}})
        self.assertEqual(paths, ["CHANGELOG.md"])
        self.assertEqual(
            api_request.call_args_list[1].args[1],
            "/repos/Bearsampp/example/git/trees/tree-sha?recursive=1",
        )


class OutputSafetyTests(unittest.TestCase):
    def test_json_response_accepts_fenced_json_only(self):
        self.assertEqual(
            assistant.parse_json_object('```json\n{"entry":"Added"}\n```'),
            {"entry": "Added"},
        )
        with self.assertRaises(ValueError):
            assistant.parse_json_object('["not", "an object"]')

    @patch.object(assistant, "openrouter")
    def test_ask_requires_a_question(self, openrouter):
        with self.assertRaisesRegex(ValueError, "Usage: /ask"):
            assistant.response_for("/ask", "PR context")
        openrouter.assert_not_called()

    def test_mentions_are_neutralized_before_posting(self):
        self.assertEqual(assistant.sanitize_mentions("@here @user"), "@\u200bhere @\u200buser")

    @patch.dict(
        "os.environ",
        {
            "GITHUB_REPOSITORY": "Bearsampp/example",
            "OPENROUTER_KEY": "test-key",
        },
    )
    @patch.object(
        assistant,
        "urlopen",
        side_effect=[
            io.BytesIO(
                json.dumps(
                    {
                        "model": "free-model-a",
                        "choices": [
                            {"message": {"content": ""}, "finish_reason": "length"}
                        ],
                    }
                ).encode()
            ),
            io.BytesIO(
                json.dumps(
                    {
                        "model": "free-model-b",
                        "choices": [{"message": {"content": "Review result"}}],
                    }
                ).encode()
            ),
        ],
    )
    def test_retries_empty_openrouter_response(self, urlopen):
        self.assertEqual(
            assistant.openrouter([{"role": "user", "content": "Review"}]),
            "Review result",
        )
        self.assertEqual(urlopen.call_count, 2)

    @patch.dict(
        "os.environ",
        {
            "GITHUB_REPOSITORY": "Bearsampp/example",
            "OPENROUTER_KEY": "test-key",
        },
    )
    @patch.object(
        assistant,
        "urlopen",
        side_effect=[
            io.BytesIO(
                json.dumps(
                    {
                        "model": "free-model-a",
                        "choices": [
                            {"message": {"content": ""}, "finish_reason": "length"}
                        ],
                    }
                ).encode()
            ),
            io.BytesIO(
                json.dumps(
                    {
                        "model": "free-model-a",
                        "choices": [
                            {"message": {"content": ""}, "finish_reason": "length"}
                        ],
                    }
                ).encode()
            ),
        ],
    )
    def test_reports_model_when_openrouter_is_empty_after_retry(self, urlopen):
        with self.assertRaisesRegex(
            RuntimeError,
            "empty assistant message after retry.*model=free-model-a.*finish_reason=length",
        ):
            assistant.openrouter([{"role": "user", "content": "Review"}])
        self.assertEqual(urlopen.call_count, 2)


if __name__ == "__main__":
    unittest.main()
