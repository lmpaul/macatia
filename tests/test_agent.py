"""Engine command translation and result parsing against outputs recorded from the real CLIs."""

import json
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


KIT_ROOT = pathlib.Path(__file__).resolve().parents[1]
ENGINE_FIXTURES = KIT_ROOT / "tests" / "fixtures" / "engines"
sys.path.insert(0, str(KIT_ROOT / "src"))

from live_support import FORBIDDEN_FIXTURE_MARKERS
from macatia.agent import agent_command, session_prompt, write_agent_result
from macatia.config import AgentProfile
from macatia.loop_core import OUTCOME_SCHEMA_PATH, MacatiaError, parse_agent_result


RECORDED = json.loads((ENGINE_FIXTURES / "recorded.json").read_text(encoding="utf-8"))
CLAUDE_STDOUT = (ENGINE_FIXTURES / RECORDED["claude"]["output"]).read_text(encoding="utf-8")
CODEX_RESULT = (ENGINE_FIXTURES / RECORDED["codex"]["output"]).read_text(encoding="utf-8")
REPOSITORY = pathlib.Path("/work/repository")
OUTPUT = pathlib.Path("/work/result.json")
SYSTEM_PROMPT = (
    "Read and follow AGENTS.md in the repository and applicable directories. "
    "Work in the current repository; leave pushing and GitHub mutations to Macatia."
)

MISSING_RESULT = "Claude Code did not return a structured_output object"


class NoSubprocessTestCase(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(
            subprocess, "Popen", side_effect=AssertionError("engine tests must not start a process")
        )
        patcher.start()
        self.addCleanup(patcher.stop)


class RecordedFixtureTests(unittest.TestCase):
    def test_each_engine_fixture_names_the_cli_version_that_recorded_it(self):
        self.assertRegex(RECORDED["claude"]["version"], r"^\d+\.\d+\.\d+ \(Claude Code\)$")
        self.assertRegex(RECORDED["codex"]["version"], r"^codex-cli \d+\.\d+\.\d+$")

    def test_fixtures_hold_no_machine_paths_or_credentials(self):
        recorded = (ENGINE_FIXTURES / "recorded.json").read_text(encoding="utf-8")
        for text in (CLAUDE_STDOUT, CODEX_RESULT, recorded):
            for marker in FORBIDDEN_FIXTURE_MARKERS:
                self.assertNotIn(marker, text)


class CommandTranslationTests(NoSubprocessTestCase):
    def test_codex_command_carries_the_profile_schema_result_file_and_repository(self):
        profile = AgentProfile("gpt-5.6-terra", "GPT-5.6 Terra", "high", "codex")

        self.assertEqual(
            agent_command(profile, "$implement issue #7", REPOSITORY, OUTCOME_SCHEMA_PATH, OUTPUT),
            [
                "codex", "exec", "--model", "gpt-5.6-terra",
                "-c", 'model_reasoning_effort="high"',
                "--dangerously-bypass-approvals-and-sandbox",
                "--cd", "/work/repository",
                "--output-schema", str(OUTCOME_SCHEMA_PATH),
                "--output-last-message", "/work/result.json",
                "$implement issue #7",
            ],
        )

    def test_claude_command_carries_the_profile_schema_without_uri_and_system_prompt(self):
        profile = AgentProfile("opus", "Opus", "medium", "claude")
        schema = json.loads(OUTCOME_SCHEMA_PATH.read_text(encoding="utf-8"))
        self.assertIn("$schema", schema)
        del schema["$schema"]

        self.assertEqual(
            agent_command(profile, "/implement issue #7", REPOSITORY, OUTCOME_SCHEMA_PATH, OUTPUT),
            [
                "claude", "-p", "--model", "opus",
                "--effort", "medium",
                "--dangerously-skip-permissions",
                "--disallowedTools", "ScheduleWakeup",
                "--output-format", "json",
                "--json-schema", json.dumps(schema),
                "--append-system-prompt", SYSTEM_PROMPT,
                "/implement issue #7",
            ],
        )

    def test_claude_command_ends_with_the_intact_prompt_after_a_single_value_option(self):
        profile = AgentProfile("opus", "Opus", "medium", "claude")
        prompt = "/implement issue #7\n\n--not-a-flag, \"quoted\" and 'spaced' text"

        command = agent_command(profile, prompt, REPOSITORY, OUTCOME_SCHEMA_PATH, OUTPUT)

        self.assertEqual(command[-1], prompt)
        self.assertEqual(command.count(prompt), 1)
        # --disallowedTools takes every value up to the next flag: the prompt must not be one.
        denied = command.index("--disallowedTools")
        self.assertEqual(command[denied + 1], "ScheduleWakeup")
        self.assertTrue(command[denied + 2].startswith("--"))

    def test_implement_prefix_is_translated_for_claude_only(self):
        prompt = "$implement issue #7\n\nShared context"

        self.assertEqual(session_prompt("claude", prompt), "/implement issue #7\n\nShared context")
        self.assertEqual(session_prompt("codex", prompt), prompt)

    def test_prompt_without_implement_prefix_is_unchanged_for_claude(self):
        prompt = "Review the changes since the issue base commit."

        self.assertEqual(session_prompt("claude", prompt), prompt)


class ResultParsingTests(NoSubprocessTestCase):
    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.output_path = pathlib.Path(directory.name) / "result.json"

    def claude_outcome(self, stdout):
        write_agent_result("claude", stdout, self.output_path)
        return parse_agent_result(self.output_path)

    def changed_envelope(self, edit_in_place):
        envelope = json.loads(CLAUDE_STDOUT)
        edit_in_place(envelope)
        return json.dumps(envelope)

    def assert_claude_rejected(self, stdout, message):
        with self.assertRaisesRegex(ValueError, f"^{re.escape(message)}$"):
            write_agent_result("claude", stdout, self.output_path)
        self.assertFalse(self.output_path.exists())

    def test_recorded_claude_envelope_and_codex_result_give_the_same_outcome(self):
        claude = self.claude_outcome(CLAUDE_STDOUT)

        self.output_path.write_text(CODEX_RESULT, encoding="utf-8")
        write_agent_result("codex", "codex stdout is ignored", self.output_path)
        codex = parse_agent_result(self.output_path)

        self.assertEqual(
            claude,
            {"outcome": "no_changes", "summary": "Fixture session: nothing to do.", "findings": []},
        )
        self.assertEqual(codex, claude)

    def test_invalid_json_is_rejected(self):
        self.assert_claude_rejected(CLAUDE_STDOUT[:-10], "Claude Code did not return valid JSON output")

    def test_non_object_envelope_is_rejected(self):
        stdout = json.dumps([json.loads(CLAUDE_STDOUT)])

        self.assert_claude_rejected(stdout, "Claude Code output is not an object")

    def test_error_envelope_is_rejected(self):
        stdout = self.changed_envelope(lambda envelope: envelope.update(is_error=True))

        self.assert_claude_rejected(stdout, "Claude Code reported an error; inspect retained session output")

    def missing_result_message(self, **fields):
        """The error for an envelope without structured_output that holds only `fields`."""
        with self.assertRaises(ValueError) as raised:
            write_agent_result("claude", json.dumps({"is_error": False, **fields}), self.output_path)
        self.assertFalse(self.output_path.exists())
        return str(raised.exception)

    def test_missing_structured_output_is_rejected(self):
        def end_in_plain_text(envelope):
            del envelope["structured_output"]
            envelope.update(stop_reason="end_turn", num_turns=1, result_index=2, result="The gate failed.")

        self.assert_claude_rejected(
            self.changed_envelope(end_in_plain_text),
            "Claude Code did not return a structured_output object: subtype=success, "
            "terminal_reason=completed, stop_reason=end_turn, num_turns=1, result_index=2, "
            "result=`The gate failed.`",
        )

    def test_missing_structured_output_names_only_the_fields_present(self):
        self.assertEqual(self.missing_result_message(), MISSING_RESULT)
        self.assertEqual(
            self.missing_result_message(subtype="success", stop_reason=None, result_index=0),
            f"{MISSING_RESULT}: subtype=success, result_index=0",
        )
        self.assertEqual(self.missing_result_message(result=" \n"), f"{MISSING_RESULT}: result is empty")

    def test_missing_structured_output_cuts_a_long_result(self):
        self.assertEqual(
            self.missing_result_message(result="x" * 300), f"{MISSING_RESULT}: result=`{'x' * 300}`"
        )
        self.assertEqual(
            self.missing_result_message(result="x" * 301), f"{MISSING_RESULT}: result=`{'x' * 300}…`"
        )

    def test_missing_structured_output_puts_a_multiline_result_on_one_line(self):
        self.assertEqual(
            self.missing_result_message(result="Failed:\n\n1. `a.test.ts`\r\n\t2. @someone <!-- b\n"),
            f"{MISSING_RESULT}: result=`Failed: 1. 'a.test.ts' 2. @someone <!-- b`",
        )

    def test_missing_structured_output_redacts_the_result_before_cutting_it(self):
        # The cut falls inside the credentials, before the "@" that redaction relies on.
        result = "x" * 280 + " https://user:hunter2hunter2@example.invalid password: hunter2"

        message = self.missing_result_message(result=result)

        self.assertNotIn("hunter2", message)
        self.assertNotIn("user:", message)
        self.assertIn("password: [REDACTED]", self.missing_result_message(result="password: hunter2"))

    def test_invalid_codex_result_file_is_rejected(self):
        self.output_path.write_text(CODEX_RESULT[:-10], encoding="utf-8")

        with self.assertRaisesRegex(MacatiaError, "^agent did not return valid structured output$"):
            parse_agent_result(self.output_path)


if __name__ == "__main__":
    unittest.main()
