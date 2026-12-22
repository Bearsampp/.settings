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
    def test_changed_line_parser_tracks_new_side_hunk_lines(self):
        self.assertEqual(
            assistant.changed_lines_from_patch(
                "@@ -8,3 +8,4 @@\n context before\n-old line\n+new line\n context after"
            ),
            {8, 9, 10},
        )

    @patch.dict("os.environ", {"GITHUB_REPOSITORY": "Bearsampp/example"})
    def test_review_formatter_orders_findings_and_includes_actionable_details(self):
        output = assistant.format_review_response(
            {
                "summary": "The PR updates request validation.",
                "findings": [
                    {
                        "severity": "low",
                        "title": "Missing edge-case handling",
                        "path": "src/app.py",
                        "line": 12,
                        "impact": "An empty value is accepted unexpectedly.",
                        "suggestion": "Reject empty input before processing.",
                    },
                    {
                        "severity": "high",
                        "title": "Validation is bypassed",
                        "path": "src/app.py",
                        "line": 10,
                        "impact": "Invalid values reach the database.",
                        "suggestion": "Run validation before writing.",
                    },
                ],
            },
            {"src/app.py": {10, 12}},
            {"head": {"sha": "abc123"}},
        )
        self.assertIn("## PR Reviewer Guide 🔍", output)
        self.assertIn("Estimated effort to review", output)
        self.assertIn("2 🔵🔵⚪⚪⚪", output)
        self.assertIn("No relevant tests", output)
        self.assertIn("No security concerns identified", output)
        self.assertIn("Recommended focus areas for review", output)
        self.assertIn(
            "https://github.com/Bearsampp/example/blob/abc123/src/app.py#L10",
            output,
        )
        self.assertIn("Suggested fix", output)
        self.assertLess(output.index("High —"), output.index("Low —"))

    def test_review_formatter_allows_ten_findings_and_flags_tests_and_security(self):
        findings = [
            {
                "severity": "medium",
                "title": "SQL injection risk" if index == 0 else f"Issue {index}",
                "path": "tests/test_app.py",
                "line": index + 1,
                "impact": "Unsafe query handling.",
                "suggestion": "Use a parameterized query.",
            }
            for index in range(10)
        ]
        output = assistant.format_review_response(
            {"summary": "The PR adds a database helper.", "findings": findings},
            {"tests/test_app.py": set(range(1, 11))},
        )
        self.assertEqual(output.count("<details>"), 10)
        self.assertIn("Relevant tests</strong>: Yes", output)
        self.assertIn("Security concerns</strong>", output)

    def test_review_formatter_rejects_more_than_ten_findings(self):
        with self.assertRaisesRegex(ValueError, "at most 10 findings"):
            assistant.format_review_response(
                {"summary": "The PR changes validation.", "findings": [{}] * 11},
                {},
            )

    def test_review_formatter_rejects_findings_outside_the_pr_diff(self):
        with self.assertRaisesRegex(ValueError, "line in the PR diff"):
            assistant.format_review_response(
                {
                    "summary": "The PR changes a setting.",
                    "findings": [
                        {
                            "severity": "high",
                            "title": "Potential issue",
                            "path": "src/app.py",
                            "line": 99,
                            "impact": "A failure could occur.",
                            "suggestion": "Change the setting.",
                        }
                    ],
                },
                {"src/app.py": {10}},
            )

    def test_review_formatter_marks_empty_findings_as_clear(self):
        output = assistant.format_review_response(
            {"summary": "No issues were found in the changed code.", "findings": []},
            {},
        )
        self.assertIn("No major issues detected", output)

    @patch.object(
        assistant,
        "openrouter",
        return_value=json.dumps(
            {
                "summary": "The PR updates input validation.",
                "findings": [],
            }
        ),
    )
    def test_review_command_uses_structured_output(self, openrouter):
        output = assistant.response_for(
            "/review",
            "PR context and diff",
            changed_lines={"src/app.py": {10}},
        )
        self.assertIn("## PR Reviewer Guide 🔍", output)
        self.assertIn("No major issues detected", output)
        review_prompt = openrouter.call_args.args[0][1]["content"]
        self.assertIn("only for concrete bugs", review_prompt)
        self.assertIn("at most 10 findings", review_prompt)
        self.assertEqual(openrouter.call_args.kwargs["max_tokens"], 4000)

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
        messages = [{"role": "user", "content": "Review"}]
        self.assertEqual(assistant.openrouter(messages), "Review result")
        self.assertEqual(urlopen.call_count, 2)
        self.assertEqual(messages, [{"role": "user", "content": "Review"}])
        first = json.loads(urlopen.call_args_list[0].args[0].data)
        second = json.loads(urlopen.call_args_list[1].args[0].data)
        self.assertEqual(first["max_tokens"], 2200)
        self.assertEqual(second["max_tokens"], 4400)
        self.assertEqual(len(second["messages"]), 2)
        self.assertIn("concise final answer", second["messages"][-1]["content"])
        self.assertGreater(
            second["reasoning"]["max_tokens"], first["reasoning"]["max_tokens"]
        )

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
