import base64
import io
import importlib.util
import json
import os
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


def openrouter_response(content: str, model: str = "free-model") -> io.BytesIO:
    payload = {
        "model": model,
        "choices": [
            {"message": {"content": content}, "finish_reason": "stop"}
        ],
    }
    return io.BytesIO(json.dumps(payload).encode("utf-8"))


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
    def test_review_finding_line_snaps_to_matching_diff_line_text(self):
        patch = (
            "@@ -0,0 +1,5 @@\n"
            "+# comment\n"
            "+SSLCipherSuite ALL:+EXP:+eNULL\n"
            "+# more\n"
            '+SSLCertificateKeyFile "${BEARSAMPP_LIN_PATH}/ssl/localhost.pub"\n'
            "+# end"
        )
        changed = assistant.DiffLines(
            {"httpd-ssl.conf": assistant.changed_lines_from_patch(patch)},
            line_texts={
                "httpd-ssl.conf": assistant.changed_line_texts_from_patch(patch)
            },
        )
        output = assistant.format_review_response(
            {
                "summary": "The SSL config has issues.",
                "findings": [
                    {
                        "severity": "high",
                        "title": "Key points to a public key",
                        "path": "httpd-ssl.conf",
                        "line": 99,
                        "line_text": (
                            '+SSLCertificateKeyFile '
                            '"${BEARSAMPP_LIN_PATH}/ssl/localhost.pub"'
                        ),
                        "impact": "TLS fails to start.",
                        "suggestion": "Use the .key file.",
                    },
                    {
                        "severity": "medium",
                        "title": "Weak cipher suite",
                        "path": "httpd-ssl.conf",
                        "line": 4,
                        "line_text": "SSLCipherSuite ALL:+EXP:+eNULL",
                        "impact": "Weak ciphers are enabled.",
                        "suggestion": "Remove EXP and eNULL.",
                    },
                ],
            },
            changed,
            {"head": {"sha": "abc123"}},
        )
        self.assertIn("httpd-ssl.conf#L4", output)
        self.assertIn("httpd-ssl.conf#L2", output)
        self.assertIn("<code>httpd-ssl.conf:4</code>", output)
        self.assertIn("<code>httpd-ssl.conf:2</code>", output)

    def test_improve_suggestion_line_snaps_to_matching_diff_line_text(self):
        changed = assistant.DiffLines(
            {"src/app.py": {10, 11}},
            line_texts={
                "src/app.py": {10: "old line", 11: "dangerous_call(user_input)"}
            },
        )
        suggestion = assistant.validate_improve_suggestion(
            {
                "category": "Security",
                "title": "Validate input",
                "path": "src/app.py",
                "line": 99,
                "line_text": "dangerous_call(user_input)",
                "impact": "User input reaches a dangerous call.",
                "score": 9,
            },
            changed,
        )
        self.assertEqual(suggestion["line"], 11)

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
        self.assertIn(assistant.COMMAND_FOOTER, output)
        self.assertLess(output.index("High —"), output.index("Low —"))

    @patch.dict("os.environ", {"GITHUB_REPOSITORY": "Bearsampp/example"})
    def test_review_formatter_uses_model_metadata_and_categories(self):
        output = assistant.format_review_response(
            {
                "summary": "The PR adds token logging.",
                "effort": 4,
                "score": 87,
                "relevant_tests": True,
                "security_concerns": "Tokens are written to logs.",
                "findings": [
                    {
                        "severity": "medium",
                        "category": "Reliability",
                        "title": "Missing timeout",
                        "path": "tests/test_app.py",
                        "line": 10,
                        "impact": "Requests can hang forever.",
                        "suggestion": "Pass a timeout.",
                    }
                ],
            },
            {"tests/test_app.py": {10}},
        )
        self.assertIn("4 🔵🔵🔵🔵⚪", output)
        self.assertIn("Score</strong>: 87/100", output)
        self.assertIn("Relevant tests</strong>: Yes", output)
        self.assertIn(
            "Security concerns</strong>: Tokens are written to logs.", output
        )
        self.assertIn("Medium · Reliability", output)
        self.assertIn("Missing timeout", output)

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

    @patch.dict("os.environ", {"GITHUB_REPOSITORY": "Bearsampp/example"})
    @patch.object(assistant, "api_request")
    def test_pr_context_caps_huge_files_but_keeps_later_files(self, api_request):
        api_request.return_value = [
            {
                "filename": "big.conf",
                "status": "modified",
                "additions": 1,
                "deletions": 0,
                "patch": "@@ -1 +1 @@\n+" + "x" * 30000,
            },
            {
                "filename": "bin/archived/httpd-ssl.conf",
                "status": "added",
                "additions": 1,
                "deletions": 0,
                "patch": (
                    "@@ -0,0 +1,1 @@\n"
                    "+SSLCertificateKeyFile localhost.pub"
                ),
            },
        ]
        context, changed_lines = assistant.pull_request_context(
            {"number": 5, "title": "T", "body": "B", "user": {"login": "u"}}
        )
        self.assertIn("[Patch truncated at the per-file context limit.]", context)
        self.assertIn("### bin/archived/httpd-ssl.conf", context)
        self.assertIn("+SSLCertificateKeyFile localhost.pub", context)
        self.assertEqual(changed_lines["bin/archived/httpd-ssl.conf"], {1})
        self.assertEqual(
            changed_lines.line_texts["bin/archived/httpd-ssl.conf"][1],
            "SSLCertificateKeyFile localhost.pub",
        )

    @patch.dict("os.environ", {"GITHUB_REPOSITORY": "Bearsampp/example"})
    @patch.object(assistant, "api_request")
    def test_pr_context_global_limit_lists_omitted_files(self, api_request):
        api_request.return_value = [
            {
                "filename": f"file{index}.conf",
                "status": "modified",
                "additions": 1,
                "deletions": 0,
                "patch": "@@ -1 +1 @@\n+" + "x" * 24000,
            }
            for index in range(6)
        ]
        context, changed_lines = assistant.pull_request_context(
            {"number": 5, "title": "T", "body": "B", "user": {"login": "u"}}
        )
        self.assertIn(
            "[Diff truncated at the assistant context limit; remaining files: "
            "file4.conf, file5.conf]",
            context,
        )
        self.assertNotIn("### file5.conf", context)
        self.assertIn("file5.conf", changed_lines)

    @patch.object(
        assistant,
        "openrouter",
        return_value=json.dumps(
            {
                "summary": "The PR updates input validation.",
                "findings": [],
                "resolved": [],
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
        self.assertIn("medium-severity", review_prompt)
        self.assertIn("`security_concerns`", review_prompt)
        self.assertIn("`resolved`", review_prompt)
        self.assertIn("`line_text`", review_prompt)
        self.assertIn("merge readiness", review_prompt)
        self.assertEqual(openrouter.call_args.kwargs["max_tokens"], 4000)
        self.assertTrue(openrouter.call_args.kwargs["expect_json"])

    def test_json_response_accepts_fenced_or_embedded_json(self):
        self.assertEqual(
            assistant.parse_json_object('```json\n{"entry":"Added"}\n```'),
            {"entry": "Added"},
        )
        self.assertEqual(
            assistant.parse_json_object(
                'Here is the result:\n{"entry":"Added","count":2}\nDone.'
            ),
            {"entry": "Added", "count": 2},
        )
        with self.assertRaises(ValueError):
            assistant.parse_json_object('["not", "an object"]')
        with self.assertRaises(ValueError):
            assistant.parse_json_object("No JSON object at all.")

    @patch.object(assistant, "openrouter")
    def test_ask_requires_a_question(self, openrouter):
        with self.assertRaisesRegex(ValueError, "Usage: /ask"):
            assistant.response_for("/ask", "PR context")
        openrouter.assert_not_called()

    @patch.object(assistant, "openrouter", return_value="The answer.")
    def test_ask_adds_compact_footer_once(self, openrouter):
        output = assistant.response_for("/ask", "PR context", "Why?")
        self.assertIn("The answer.", output)
        self.assertEqual(output.count(assistant.COMMAND_FOOTER), 1)

    def test_mentions_are_neutralized_before_posting(self):
        self.assertEqual(assistant.sanitize_mentions("@here @user"), "@\u200bhere @\u200buser")


class StateAndTrackingTests(unittest.TestCase):
    @patch.dict("os.environ", {"GITHUB_REPOSITORY": "Bearsampp/example"})
    def test_review_marks_resolved_previous_finding_fixed(self):
        state = {
            "version": 1,
            "head_sha": "oldsha123",
            "open": [
                {
                    "id": "r-abc",
                    "severity": "high",
                    "category": "Configuration",
                    "title": "SSLCertificateKeyFile points to a certificate",
                    "path": "conf/httpd-ssl.conf",
                    "line": 133,
                    "impact": "TLS fails to start.",
                    "suggestion": "Point to the private key file.",
                }
            ],
            "fixed": [
                {
                    "id": "r-old",
                    "severity": "medium",
                    "title": "Earlier fixed issue",
                    "path": "conf/httpd.conf",
                    "line": 20,
                    "resolved_in": "0000000aaaa",
                    "evidence": "Removed the invalid directive.",
                }
            ],
        }
        response = {
            "summary": "The TLS key path was corrected.",
            "effort": 3,
            "score": 91,
            "relevant_tests": False,
            "security_concerns": "No.",
            "findings": [],
            "resolved": [
                {
                    "id": "r-abc",
                    "evidence": "Now points at the private key via a different directive.",
                }
            ],
        }
        body, new_state = assistant.build_review_response(
            response,
            {"conf/httpd-ssl.conf": {133}},
            {"head": {"sha": "newsha456"}},
            state,
        )
        self.assertIn("3 🔵🔵🔵⚪⚪", body)
        self.assertIn("91/100", body)
        self.assertIn("Fixed since previous review</strong>: 2", body)
        self.assertIn("Fixed since previous review</strong> (2)", body)
        self.assertIn("~~🟠 High — SSLCertificateKeyFile points to a certificate~~", body)
        self.assertIn("**✓ Fixed** in `newsha4`", body)
        self.assertIn(
            "Now points at the private key via a different directive.", body
        )
        self.assertIn("Earlier fixed issue", body)
        self.assertIn("Removed the invalid directive.", body)
        self.assertEqual(new_state["head_sha"], "newsha456")
        self.assertEqual(new_state["open"], [])
        self.assertEqual(len(new_state["fixed"]), 2)
        self.assertEqual(new_state["fixed"][0]["id"], "r-abc")
        self.assertEqual(new_state["fixed"][0]["resolved_in"], "newsha456")
        self.assertEqual(new_state["fixed"][1]["id"], "r-old")

    @patch.dict("os.environ", {"GITHUB_REPOSITORY": "Bearsampp/example"})
    def test_review_keeps_dropped_previous_findings_open(self):
        state = {
            "version": 1,
            "head_sha": "oldsha123",
            "open": [
                {
                    "id": "r-abc",
                    "severity": "medium",
                    "title": "Missing retry cap",
                    "path": "src/app.py",
                    "line": 10,
                    "impact": "Can loop forever.",
                    "suggestion": "Cap retries.",
                }
            ],
            "fixed": [],
        }
        body, new_state = assistant.build_review_response(
            {"summary": "Unchanged.", "findings": [], "resolved": []},
            {"src/app.py": {10}},
            {"head": {"sha": "newsha456"}},
            state,
        )
        self.assertIn("Missing retry cap", body)
        self.assertNotIn("Fixed since previous review", body)
        self.assertEqual(len(new_state["open"]), 1)
        self.assertEqual(new_state["open"][0]["id"], "r-abc")
        self.assertEqual(new_state["fixed"], [])

    @patch.dict("os.environ", {"GITHUB_REPOSITORY": "Bearsampp/example"})
    def test_review_does_not_resolve_findings_without_a_new_commit(self):
        state = {
            "version": 1,
            "head_sha": "samesha",
            "open": [
                {
                    "id": "r-abc",
                    "severity": "high",
                    "title": "Validation bypass",
                    "path": "src/app.py",
                    "line": 10,
                    "impact": "Invalid input is stored.",
                    "suggestion": "Validate before saving.",
                }
            ],
            "fixed": [],
        }
        body, new_state = assistant.build_review_response(
            {
                "summary": "Still present.",
                "findings": [],
                "resolved": [{"id": "r-abc", "evidence": "Claimed fixed."}],
            },
            {"src/app.py": {10}},
            {"head": {"sha": "samesha"}},
            state,
        )
        self.assertIn("Validation bypass", body)
        self.assertNotIn("Fixed since previous review", body)
        self.assertEqual([item["id"] for item in new_state["open"]], ["r-abc"])
        self.assertEqual(new_state["fixed"], [])

    @patch.dict("os.environ", {"GITHUB_REPOSITORY": "Bearsampp/example"})
    def test_review_reuses_finding_id_when_reported_again(self):
        state = {
            "version": 1,
            "head_sha": "oldsha",
            "open": [
                {
                    "id": "r-abc",
                    "severity": "medium",
                    "title": "Missing validation on empty input",
                    "path": "src/app.py",
                    "line": 10,
                    "impact": "Empty values are accepted.",
                    "suggestion": "Reject empty values.",
                }
            ],
            "fixed": [],
        }
        _, new_state = assistant.build_review_response(
            {
                "summary": "Still present on a moved line.",
                "findings": [
                    {
                        "severity": "medium",
                        "category": "Validation",
                        "title": "Missing validation on empty input",
                        "path": "src/app.py",
                        "line": 11,
                        "impact": "Empty values are accepted.",
                        "suggestion": "Reject empty values.",
                    }
                ],
                "resolved": [],
            },
            {"src/app.py": {11}},
            {"head": {"sha": "newsha"}},
            state,
        )
        self.assertEqual(len(new_state["open"]), 1)
        self.assertEqual(new_state["open"][0]["id"], "r-abc")
        self.assertEqual(new_state["open"][0]["line"], 11)
        self.assertEqual(new_state["fixed"], [])

    def test_state_round_trip_is_compressed_and_accepts_plain_base64(self):
        state = {
            "version": 1,
            "head_sha": "abc123",
            "open": [
                {
                    "id": "r-abc",
                    "severity": "medium",
                    "title": "Café issue",
                    "path": "src/app.py",
                    "line": 10,
                    "impact": "Impact.",
                    "suggestion": "Fix it.",
                }
            ],
            "fixed": [],
        }
        marker = assistant.state_marker(state)
        self.assertIn("openrouter-pr-assistant-state:", marker)
        self.assertEqual(assistant.decode_state(f"body\n\n{marker}"), state)
        plain = base64.b64encode(
            json.dumps(state).encode("utf-8")
        ).decode("ascii")
        self.assertEqual(
            assistant.decode_state(
                f"<!-- openrouter-pr-assistant-state:{plain} -->"
            ),
            state,
        )
        self.assertEqual(assistant.decode_state("no state here"), {})
        self.assertEqual(
            assistant.decode_state(
                "<!-- openrouter-pr-assistant-state:not-base64! -->"
            ),
            {},
        )

    def test_review_prompt_includes_incremental_diff_and_resolution_instructions(self):
        prompt = assistant.review_prompt(
            "PR CONTEXT",
            "focus on config",
            {
                "head_sha": "oldsha123",
                "current_sha": "newsha456",
                "incremental_expected": True,
                "open": [
                    {
                        "id": "r-abc",
                        "severity": "medium",
                        "category": "Bug",
                        "title": "Missing timeout",
                        "path": "src/app.py",
                        "line": 10,
                        "impact": "Hangs.",
                        "suggestion": "Add timeout.",
                    }
                ],
            },
            "### src/app.py\n@@ -10 +10 @@\n-timeout = None\n+timeout = 5",
        )
        self.assertIn("Previous open findings", prompt)
        self.assertIn("Re-check every previous finding", prompt)
        self.assertIn("slightly varies from the suggested fix", prompt)
        self.assertIn(
            "Changes pushed since the previous review (oldsha1 -> newsha4)", prompt
        )
        self.assertIn("-timeout = None", prompt)
        self.assertIn("focus on config", prompt)
        self.assertIn("PR CONTEXT", prompt)

    @patch.dict("os.environ", {"GITHUB_REPOSITORY": "Bearsampp/example"})
    @patch.object(assistant, "compare_context")
    @patch.object(assistant, "openrouter")
    def test_review_generation_uses_incremental_compare_diff(
        self, openrouter, compare_context
    ):
        compare_context.return_value = (
            "### src/app.py\n@@ -10 +10 @@\n-old\n+new",
            2,
            1,
        )
        openrouter.return_value = json.dumps(
            {
                "summary": "Updated with the pushed fix.",
                "effort": 2,
                "score": 95,
                "relevant_tests": False,
                "security_concerns": "No",
                "findings": [],
                "resolved": [
                    {"id": "r-abc", "evidence": "Pushed the suggested fix."}
                ],
            }
        )
        state = {
            "version": 1,
            "head_sha": "oldsha123",
            "open": [
                {
                    "id": "r-abc",
                    "severity": "medium",
                    "title": "Missing timeout",
                    "path": "src/app.py",
                    "line": 10,
                    "impact": "Hangs.",
                    "suggestion": "Add timeout.",
                }
            ],
            "fixed": [],
        }
        body, new_state = assistant.generate_response(
            "/review",
            "PR CONTEXT",
            "",
            {"src/app.py": {10}},
            {"head": {"sha": "newsha456"}},
            state,
        )
        compare_context.assert_called_once_with("oldsha123", "newsha456")
        prompt = openrouter.call_args.args[0][1]["content"]
        self.assertIn("### src/app.py", prompt)
        self.assertIn("+new", prompt)
        self.assertIn("Incremental review", body)
        self.assertIn("(2 commits, 1 file)", body)
        self.assertIn("Fixed since previous review", body)
        self.assertEqual(new_state["open"], [])
        self.assertEqual(new_state["fixed"][0]["id"], "r-abc")


class ImproveAndDescribeTests(unittest.TestCase):
    @patch.dict("os.environ", {"GITHUB_REPOSITORY": "Bearsampp/example"})
    def test_improve_formatter_renders_qodo_table_and_diff(self):
        output = assistant.format_improve_response(
            {
                "suggestions": [
                    {
                        "category": "Security",
                        "title": "Parameterize the query",
                        "path": "src/app.py",
                        "line": 10,
                        "impact": "Stops SQL injection from user input.",
                        "score": 9,
                        "score_why": "User input reaches the SQL string.",
                        "existing_code": 'cursor.execute(f"SELECT * FROM t WHERE id = {user}")',
                        "improved_code": 'cursor.execute("SELECT * FROM t WHERE id = ?", (user,))',
                    },
                    {
                        "category": "Reliability",
                        "title": "Handle timeouts",
                        "path": "src/app.py",
                        "line": 12,
                        "impact": "Avoids hanging workers.",
                        "score": 7,
                    },
                ],
                "resolved": [],
            },
            {"src/app.py": {10, 12}},
            {"head": {"sha": "abc123"}},
        )
        self.assertIn("## PR Code Suggestions ✨", output)
        self.assertIn("<td><strong>Category</strong></td>", output)
        self.assertIn("<td>Security</td>", output)
        self.assertIn("<td>Reliability</td>", output)
        self.assertIn("Parameterize the query", output)
        self.assertIn("<code>9/10</code>", output)
        self.assertIn("<code>7/10</code>", output)
        self.assertIn("<td align='center'>High</td>", output)
        self.assertIn("<td align='center'>Medium</td>", output)
        self.assertIn("**Impact:** Stops SQL injection from user input.", output)
        self.assertIn("Why this score: User input reaches the SQL string.", output)
        self.assertIn("```diff", output)
        self.assertIn("-cursor.execute", output)
        self.assertIn("+cursor.execute", output)
        self.assertIn(
            "https://github.com/Bearsampp/example/blob/abc123/src/app.py#L10",
            output,
        )
        self.assertEqual(output.count(assistant.COMMAND_FOOTER), 1)
        self.assertLess(
            output.index("Parameterize the query"), output.index("Handle timeouts")
        )

    def test_improve_formatter_rejects_suggestions_outside_the_diff(self):
        with self.assertRaisesRegex(ValueError, "line in the PR diff"):
            assistant.format_improve_response(
                {
                    "suggestions": [
                        {
                            "title": "Bad line",
                            "path": "src/app.py",
                            "line": 99,
                            "impact": "Impact.",
                            "score": 5,
                        }
                    ]
                },
                {"src/app.py": {10}},
            )

    def test_improve_formatter_rejects_more_than_ten_suggestions(self):
        with self.assertRaisesRegex(ValueError, "at most 10 suggestions"):
            assistant.format_improve_response({"suggestions": [{}] * 11}, {})

    @patch.dict("os.environ", {"GITHUB_REPOSITORY": "Bearsampp/example"})
    def test_improve_marks_resolved_suggestion_fixed(self):
        state = {
            "version": 1,
            "head_sha": "oldsha123",
            "open": [
                {
                    "id": "s-abc",
                    "category": "Performance",
                    "title": "Cache repeated lookups",
                    "path": "src/app.py",
                    "line": 20,
                    "impact": "Repeats expensive work.",
                    "score": 8,
                }
            ],
            "fixed": [],
        }
        body, new_state = assistant.build_improve_response(
            {
                "suggestions": [],
                "resolved": [
                    {"id": "s-abc", "evidence": "Lookup is cached in a helper."}
                ],
            },
            {"src/app.py": {20}},
            {"head": {"sha": "newsha456"}},
            state,
        )
        self.assertIn("Incremental suggestions", body)
        self.assertIn("<strong>Fixed suggestions</strong> (1)", body)
        self.assertIn("~~**Cache repeated lookups**~~", body)
        self.assertIn("**✓ Fixed** in `newsha4`", body)
        self.assertIn("src/app.py:20", body)
        self.assertIn("Lookup is cached in a helper.", body)
        self.assertEqual(new_state["open"], [])
        self.assertEqual(new_state["fixed"][0]["id"], "s-abc")

    @patch.object(
        assistant,
        "openrouter",
        return_value=json.dumps(
            {
                "suggestions": [
                    {
                        "category": "Tests",
                        "title": "Add a regression test",
                        "path": "src/app.py",
                        "line": 10,
                        "impact": "Prevents regressions.",
                        "score": 7,
                    }
                ],
                "resolved": [],
            }
        ),
    )
    def test_improve_command_uses_structured_output(self, openrouter):
        output = assistant.response_for(
            "/improve",
            "PR context and diff",
            changed_lines={"src/app.py": {10}},
        )
        self.assertIn("## PR Code Suggestions ✨", output)
        self.assertIn("Add a regression test", output)
        prompt = openrouter.call_args.args[0][1]["content"]
        self.assertIn("up to 10 concrete improvements", prompt)
        self.assertIn("`score_why`", prompt)
        self.assertIn("`line_text`", prompt)
        self.assertIn("`resolved`", prompt)
        self.assertTrue(openrouter.call_args.kwargs["expect_json"])

    def test_improve_prompt_includes_previous_suggestions_and_diff(self):
        prompt = assistant.improve_prompt(
            "PR CONTEXT",
            "",
            {
                "head_sha": "oldsha123",
                "current_sha": "newsha456",
                "open": [
                    {
                        "id": "s-abc",
                        "category": "Performance",
                        "title": "Cache repeated lookups",
                        "path": "src/app.py",
                        "line": 20,
                        "impact": "Repeats expensive work.",
                        "score": 8,
                    }
                ],
            },
            "### src/app.py\n+new lines",
        )
        self.assertIn("Previous open suggestions", prompt)
        self.assertIn("Re-check every previous suggestion", prompt)
        self.assertIn("slightly varies from the proposed implementation", prompt)
        self.assertIn("+new lines", prompt)
        self.assertIn("PR CONTEXT", prompt)

    @patch.dict("os.environ", {"GITHUB_REPOSITORY": "Bearsampp/example"})
    def test_describe_formatter_renders_structured_sections(self):
        output = assistant.format_describe_response(
            {
                "pr_type": "Feature",
                "types": ["Feature", "Tests"],
                "summary": ["Adds request validation.", "Adds unit tests."],
                "walkthrough": [
                    {
                        "path": "src/app.py",
                        "summary": "Validates incoming requests.",
                    },
                    {"path": "ghost.py", "summary": "Not in the diff."},
                ],
            },
            {"src/app.py": {1}, "tests/test_app.py": {1}},
            {
                "head": {"sha": "newsha456"},
                "body": "Original body text",
            },
            incremental_meta=(2, 1),
            state={"head_sha": "oldsha123"},
        )
        self.assertIn("## PR Description", output)
        self.assertIn("### PR Type", output)
        self.assertIn("- [x] **Feature**", output)
        self.assertIn("- [x] **Tests**", output)
        self.assertIn("### Summary", output)
        self.assertIn("- Adds request validation.", output)
        self.assertIn("- Adds unit tests.", output)
        self.assertIn("### Changes Walkthrough", output)
        self.assertIn(
            "<a href='https://github.com/Bearsampp/example/blob/newsha456/src/app.py#L1'>"
            "<code>src/app.py</code></a>",
            output,
        )
        self.assertIn("Validates incoming requests.", output)
        self.assertNotIn("ghost.py", output)
        self.assertIn("Original PR description", output)
        self.assertIn("Original body text", output)
        self.assertIn("Incremental description", output)
        self.assertIn("(2 commits, 1 file)", output)
        self.assertEqual(output.count(assistant.COMMAND_FOOTER), 1)

    def test_describe_formatter_requires_a_summary(self):
        with self.assertRaisesRegex(ValueError, "must include a summary"):
            assistant.format_describe_response(
                {"pr_type": "Feature"}, {"src/app.py": {1}}
            )

    @patch.object(
        assistant,
        "openrouter",
        return_value=json.dumps(
            {
                "pr_type": "Bug fix",
                "types": ["Bug fix"],
                "summary": ["Fixes the timeout handling."],
                "walkthrough": [
                    {"path": "src/app.py", "summary": "Adds a timeout."}
                ],
            }
        ),
    )
    def test_describe_command_uses_structured_output(self, openrouter):
        body, state = assistant.generate_response(
            "/describe",
            "PR context and diff",
            "",
            {"src/app.py": {1}},
            {"head": {"sha": "abc123"}},
        )
        self.assertIn("## PR Description", body)
        self.assertIn("- [x] **Bug fix**", body)
        self.assertEqual(state["head_sha"], "abc123")
        prompt = openrouter.call_args.args[0][1]["content"]
        self.assertIn("Qodo-style PR description", prompt)
        self.assertIn("`walkthrough`", prompt)
        self.assertTrue(openrouter.call_args.kwargs["expect_json"])


class ValidationRecoveryTests(unittest.TestCase):
    @patch.object(assistant, "openrouter")
    def test_review_drops_invalid_findings_and_keeps_valid(self, openrouter):
        openrouter.return_value = json.dumps(
            {
                "summary": "Found issues.",
                "findings": [
                    {
                        "severity": "high",
                        "title": "Valid issue",
                        "path": "src/app.py",
                        "line": 10,
                        "impact": "Breaks input handling.",
                        "suggestion": "Fix the check.",
                    },
                    {
                        "severity": "medium",
                        "title": "Bad line finding",
                        "path": "src/app.py",
                        "line": 99,
                        "impact": "Not in the diff.",
                        "suggestion": "Fix it.",
                    },
                ],
                "resolved": [],
            }
        )
        body, state = assistant.generate_response(
            "/review",
            "PR context",
            "",
            {"src/app.py": {10}},
            {"head": {"sha": "abc123"}},
        )
        self.assertEqual(openrouter.call_count, 1)
        self.assertIn("Valid issue", body)
        self.assertNotIn("Bad line finding", body)
        self.assertEqual(len(state["open"]), 1)
        self.assertEqual(state["open"][0]["title"], "Valid issue")

    @patch.object(assistant, "openrouter")
    def test_review_retries_when_all_findings_are_outside_the_diff(
        self, openrouter
    ):
        invalid = {
            "summary": "Found an issue.",
            "findings": [
                {
                    "severity": "high",
                    "title": "Wrong location",
                    "path": "src/app.py",
                    "line": 99,
                    "impact": "Not in the diff.",
                    "suggestion": "Fix it.",
                }
            ],
            "resolved": [],
        }
        valid = {
            "summary": "Found the issue at the changed line.",
            "findings": [
                {
                    "severity": "high",
                    "title": "Corrected location",
                    "path": "src/app.py",
                    "line": 10,
                    "impact": "Breaks input handling.",
                    "suggestion": "Fix the check.",
                }
            ],
            "resolved": [],
        }
        openrouter.side_effect = [json.dumps(invalid), json.dumps(valid)]
        body, state = assistant.generate_response(
            "/review",
            "PR context",
            "",
            {"src/app.py": {10}},
            {"head": {"sha": "abc123"}},
        )
        self.assertEqual(openrouter.call_count, 2)
        retry_messages = openrouter.call_args_list[1].args[0]
        self.assertEqual(len(retry_messages), 4)
        self.assertEqual(retry_messages[2]["role"], "assistant")
        self.assertIn("failed validation", retry_messages[3]["content"])
        self.assertIn("Corrected location", body)
        self.assertEqual(state["open"][0]["title"], "Corrected location")

    @patch.object(assistant, "openrouter")
    def test_improve_drops_invalid_suggestions_and_keeps_valid(self, openrouter):
        openrouter.return_value = json.dumps(
            {
                "suggestions": [
                    {
                        "category": "Reliability",
                        "title": "Valid suggestion",
                        "path": "src/app.py",
                        "line": 10,
                        "impact": "Avoids a failure.",
                        "score": 7,
                    },
                    {
                        "category": "Reliability",
                        "title": "Invalid suggestion",
                        "path": "src/app.py",
                        "line": 99,
                        "impact": "Not in the diff.",
                        "score": 7,
                    },
                ],
                "resolved": [],
            }
        )
        body, state = assistant.generate_response(
            "/improve",
            "PR context",
            "",
            {"src/app.py": {10}},
            {"head": {"sha": "abc123"}},
        )
        self.assertEqual(openrouter.call_count, 1)
        self.assertIn("Valid suggestion", body)
        self.assertNotIn("Invalid suggestion", body)
        self.assertEqual(len(state["open"]), 1)
        self.assertEqual(state["open"][0]["title"], "Valid suggestion")


class CommentHandlingTests(unittest.TestCase):
    def test_review_and_agentic_review_share_canonical_marker(self):
        self.assertEqual(
            assistant.comment_marker("/agentic_review"),
            assistant.comment_marker("/review"),
        )
        self.assertIn(
            "<!-- openrouter-pr-assistant:/review -->",
            assistant.comment_marker("/review"),
        )
        self.assertNotEqual(
            assistant.comment_marker("/ask", "why"),
            assistant.comment_marker("/ask", "how"),
        )

    @patch.dict("os.environ", {"GITHUB_REPOSITORY": "Bearsampp/example"})
    @patch.object(assistant, "paginated")
    def test_find_existing_comment_prefers_canonical_and_migrates_legacy_marker(
        self, paginated
    ):
        canonical = {
            "id": 2,
            "user": {"type": "Bot"},
            "body": "new\n<!-- openrouter-pr-assistant:/review -->",
        }
        legacy = {
            "id": 1,
            "user": {"type": "Bot"},
            "body": "old\n<!-- openrouter-pr-assistant:/agentic_review -->",
        }
        paginated.return_value = [legacy, canonical]
        self.assertEqual(
            assistant.find_existing_comment(5, "/agentic_review"), canonical
        )
        paginated.return_value = [legacy]
        self.assertEqual(
            assistant.find_existing_comment(5, "/review"), legacy
        )
        paginated.return_value = []
        self.assertIsNone(assistant.find_existing_comment(5, "/review"))

    @patch.dict("os.environ", {"GITHUB_REPOSITORY": "Bearsampp/example"})
    @patch.object(assistant, "api_request")
    def test_create_or_update_comment_patches_with_state_and_marker(
        self, api_request
    ):
        api_request.return_value = {"id": 123}
        assistant.create_or_update_comment(
            5,
            "/review",
            "Body mentioning @here",
            existing={"id": 123, "body": "old"},
            state={"version": 1, "head_sha": "abc"},
        )
        api_request.assert_called_once()
        method, path, payload = api_request.call_args.args
        self.assertEqual(method, "PATCH")
        self.assertEqual(
            path, "/repos/Bearsampp/example/issues/comments/123"
        )
        self.assertIn("@\u200bhere", payload["body"])
        self.assertNotIn("@here", payload["body"])
        self.assertIn("openrouter-pr-assistant-state:", payload["body"])
        self.assertTrue(
            payload["body"].endswith(
                "<!-- openrouter-pr-assistant:/review -->"
            )
        )
        self.assertEqual(
            assistant.decode_state(payload["body"]),
            {"version": 1, "head_sha": "abc"},
        )

    @patch.dict("os.environ", {"GITHUB_REPOSITORY": "Bearsampp/example"})
    @patch.object(assistant, "api_request", return_value={"id": 9})
    @patch.object(assistant, "find_existing_comment", return_value=None)
    def test_create_or_update_comment_creates_when_missing(
        self, find_existing, api_request
    ):
        assistant.create_or_update_comment(5, "/improve", "Body")
        api_request.assert_called_once()
        method, path, payload = api_request.call_args.args
        self.assertEqual(method, "POST")
        self.assertEqual(path, "/repos/Bearsampp/example/issues/5/comments")
        self.assertIn("Body", payload["body"])
        self.assertTrue(
            payload["body"].endswith(
                "<!-- openrouter-pr-assistant:/improve -->"
            )
        )

    @patch.dict("os.environ", {"GITHUB_REPOSITORY": "Bearsampp/example"})
    @patch.object(assistant, "pull_request_context")
    @patch.object(assistant, "find_existing_comment", return_value=None)
    @patch.object(assistant, "generate_response")
    @patch.object(assistant, "api_request")
    def test_process_command_posts_progress_placeholder_then_updates(
        self, api_request, generate_response, find_existing, pr_context
    ):
        pr_context.return_value = ("PR context", {"src/app.py": {10}})
        generate_response.return_value = (
            "## PR Reviewer Guide 🔍\n\nfinal",
            {"version": 1, "head_sha": "abc123"},
        )
        api_request.side_effect = [{"id": 77}, {"id": 77}]
        assistant.process_command(
            {"number": 5, "head": {"sha": "abc123"}}, "/review", "", {}
        )
        self.assertEqual(api_request.call_count, 2)
        first = api_request.call_args_list[0].args
        second = api_request.call_args_list[1].args
        self.assertEqual(first[0], "POST")
        self.assertIn("⏳ Preparing PR review...", first[2]["body"])
        self.assertIn(
            "<!-- openrouter-pr-assistant:/review -->", first[2]["body"]
        )
        self.assertEqual(second[0], "PATCH")
        self.assertEqual(
            second[1], "/repos/Bearsampp/example/issues/comments/77"
        )
        self.assertIn("final", second[2]["body"])
        self.assertIn("openrouter-pr-assistant-state:", second[2]["body"])
        self.assertEqual(generate_response.call_args.args[5], {})

    @patch.dict("os.environ", {"GITHUB_REPOSITORY": "Bearsampp/example"})
    @patch.object(assistant, "pull_request_context")
    @patch.object(assistant, "find_existing_comment")
    @patch.object(assistant, "generate_response")
    @patch.object(assistant, "api_request")
    def test_process_command_preserves_previous_state_and_restores_on_failure(
        self, api_request, generate_response, find_existing, pr_context
    ):
        pr_context.return_value = ("PR context", {"src/app.py": {10}})
        state = {
            "version": 1,
            "head_sha": "oldsha",
            "open": [
                {
                    "id": "r-abc",
                    "severity": "medium",
                    "title": "Missing timeout",
                    "path": "src/app.py",
                    "line": 10,
                    "impact": "Hangs.",
                    "suggestion": "Add timeout.",
                }
            ],
            "fixed": [],
        }
        previous_body = (
            "old review\n\n"
            + assistant.state_marker(state)
            + "\n\n<!-- openrouter-pr-assistant:/review -->"
        )
        find_existing.return_value = {"id": 55, "body": previous_body}
        api_request.side_effect = [{"id": 55}, {}]
        generate_response.side_effect = RuntimeError("model failed")
        with self.assertRaisesRegex(RuntimeError, "model failed"):
            assistant.process_command(
                {"number": 5, "head": {"sha": "newsha"}}, "/review", "", {}
            )
        self.assertEqual(api_request.call_count, 2)
        progress = api_request.call_args_list[0]
        self.assertEqual(progress.args[0], "PATCH")
        self.assertIn("⏳ Preparing PR review...", progress.args[2]["body"])
        self.assertIn("openrouter-pr-assistant-state:", progress.args[2]["body"])
        restore = api_request.call_args_list[1]
        self.assertEqual(restore.args[0], "PATCH")
        self.assertEqual(
            restore.args[1], "/repos/Bearsampp/example/issues/comments/55"
        )
        self.assertEqual(restore.args[2]["body"], previous_body)
        self.assertEqual(generate_response.call_args.args[5], state)

    @patch.dict("os.environ", {"GITHUB_REPOSITORY": "Bearsampp/example"})
    @patch.object(assistant, "pull_request_context")
    @patch.object(assistant, "find_existing_comment")
    @patch.object(assistant, "generate_response")
    @patch.object(assistant, "api_request")
    def test_process_command_updates_existing_comment_in_place(
        self, api_request, generate_response, find_existing, pr_context
    ):
        pr_context.return_value = ("PR context", {"src/app.py": {10}})
        find_existing.return_value = {"id": 55, "body": "old review"}
        api_request.side_effect = [{"id": 55}, {"id": 55}]
        generate_response.return_value = (
            "new review",
            {"version": 1, "head_sha": "newsha"},
        )
        assistant.process_command(
            {"number": 5, "head": {"sha": "newsha"}}, "/agentic_review", "", {}
        )
        self.assertEqual(api_request.call_count, 2)
        self.assertEqual(api_request.call_args_list[0].args[0], "PATCH")
        self.assertEqual(api_request.call_args_list[1].args[0], "PATCH")
        self.assertEqual(
            api_request.call_args_list[1].args[1],
            "/repos/Bearsampp/example/issues/comments/55",
        )
        self.assertIn("new review", api_request.call_args_list[1].args[2]["body"])


class OpenRouterReliabilityTests(unittest.TestCase):
    def test_fallback_models_default_and_override(self):
        with patch.dict("os.environ", {}, clear=False):
            os.environ.pop("OPENROUTER_FALLBACK_MODELS", None)
            models = assistant.fallback_models("openrouter/free")
        self.assertEqual(
            models,
            ["z-ai/glm-5.3:free", "google/gemma-4-31b-it:free"],
        )
        self.assertNotIn("z-ai/glm-5.3:free", assistant.fallback_models("z-ai/glm-5.3:free"))
        with patch.dict(
            "os.environ",
            {"OPENROUTER_FALLBACK_MODELS": " custom/a:free, custom/b:free "},
        ):
            self.assertEqual(
                assistant.fallback_models("openrouter/free"),
                ["custom/a:free", "custom/b:free"],
            )
        with patch.dict("os.environ", {"OPENROUTER_FALLBACK_MODELS": "none"}):
            self.assertEqual(assistant.fallback_models("openrouter/free"), [])

    @patch.dict(
        "os.environ",
        {
            "GITHUB_REPOSITORY": "Bearsampp/example",
            "OPENROUTER_KEY": "test-key",
            "OPENROUTER_FALLBACK_MODELS": "custom/fallback:free",
        },
    )
    @patch.object(
        assistant,
        "urlopen",
        side_effect=[
            io.BytesIO(
                json.dumps(
                    {
                        "model": "primary-model",
                        "choices": [
                            {"message": {"content": ""}, "finish_reason": "length"}
                        ],
                    }
                ).encode()
            ),
            io.BytesIO(
                json.dumps(
                    {
                        "model": "primary-model",
                        "choices": [
                            {"message": {"content": ""}, "finish_reason": "length"}
                        ],
                    }
                ).encode()
            ),
            openrouter_response("Fallback result", "custom/fallback:free"),
        ],
    )
    def test_retries_empty_openrouter_response_with_fallback_model(self, urlopen):
        messages = [{"role": "user", "content": "Review"}]
        self.assertEqual(assistant.openrouter(messages), "Fallback result")
        self.assertEqual(urlopen.call_count, 3)
        first = json.loads(urlopen.call_args_list[0].args[0].data)
        second = json.loads(urlopen.call_args_list[1].args[0].data)
        third = json.loads(urlopen.call_args_list[2].args[0].data)
        self.assertEqual(first["model"], "openrouter/free")
        self.assertEqual(second["model"], "openrouter/free")
        self.assertEqual(third["model"], "custom/fallback:free")
        self.assertEqual(first["max_tokens"], 2200)
        self.assertEqual(second["max_tokens"], 4400)
        self.assertEqual(third["max_tokens"], 4400)
        self.assertEqual(len(second["messages"]), 2)
        self.assertIn("concise final answer", second["messages"][-1]["content"])
        self.assertEqual(len(third["messages"]), 1)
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
    @patch.object(assistant, "urlopen")
    def test_retries_empty_openrouter_response(self, urlopen):
        urlopen.side_effect = [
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
            openrouter_response("Review result", "free-model-b"),
        ]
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
            "OPENROUTER_FALLBACK_MODELS": "custom/fallback:free",
        },
    )
    @patch.object(
        assistant,
        "urlopen",
        side_effect=[
            openrouter_response("Not JSON, just prose.", "primary-model"),
            openrouter_response('{"ok": true}', "primary-model"),
        ],
    )
    def test_retries_invalid_json_response(self, urlopen):
        result = assistant.openrouter(
            [{"role": "user", "content": "Return JSON"}],
            max_tokens=1000,
            expect_json=True,
        )
        self.assertEqual(result, '{"ok": true}')
        self.assertEqual(urlopen.call_count, 2)
        second = json.loads(urlopen.call_args_list[1].args[0].data)
        self.assertEqual(len(second["messages"]), 2)
        self.assertIn("usable JSON object", second["messages"][-1]["content"])

    @patch.dict(
        "os.environ",
        {
            "GITHUB_REPOSITORY": "Bearsampp/example",
            "OPENROUTER_KEY": "test-key",
            "OPENROUTER_FALLBACK_MODELS": "custom/fallback:free",
        },
    )
    @patch.object(
        assistant,
        "urlopen",
        side_effect=[
            openrouter_response("Not JSON, just prose.", "primary-model"),
            openrouter_response("Still not JSON.", "primary-model"),
            openrouter_response('{"ok": true}', "custom/fallback:free"),
        ],
    )
    def test_falls_back_to_next_model_on_invalid_json(self, urlopen):
        result = assistant.openrouter(
            [{"role": "user", "content": "Return JSON"}],
            max_tokens=1000,
            expect_json=True,
        )
        self.assertEqual(result, '{"ok": true}')
        self.assertEqual(urlopen.call_count, 3)
        third = json.loads(urlopen.call_args_list[2].args[0].data)
        self.assertEqual(third["model"], "custom/fallback:free")
        self.assertEqual(len(third["messages"]), 2)
        self.assertIn("usable JSON object", third["messages"][-1]["content"])

    @patch.dict(
        "os.environ",
        {
            "GITHUB_REPOSITORY": "Bearsampp/example",
            "OPENROUTER_KEY": "test-key",
            "OPENROUTER_FALLBACK_MODELS": "none",
        },
    )
    @patch.object(
        assistant,
        "urlopen",
        side_effect=[
            openrouter_response("Not JSON, just prose.", "primary-model"),
            openrouter_response("Still not JSON.", "primary-model"),
        ],
    )
    def test_reports_invalid_json_after_retry(self, urlopen):
        with self.assertRaisesRegex(
            RuntimeError,
            "invalid JSON after retries.*model=primary-model.*not JSON",
        ):
            assistant.openrouter(
                [{"role": "user", "content": "Return JSON"}],
                max_tokens=1000,
                expect_json=True,
            )
        self.assertEqual(urlopen.call_count, 2)

    @patch.dict(
        "os.environ",
        {
            "GITHUB_REPOSITORY": "Bearsampp/example",
            "OPENROUTER_KEY": "test-key",
            "OPENROUTER_FALLBACK_MODELS": "none",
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
