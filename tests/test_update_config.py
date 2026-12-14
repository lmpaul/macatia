"""macatia update-config: write the defaulted settings into the configuration, then the labels on GitHub."""

import contextlib
import io
import json
import pathlib
import shutil
import sys
import tempfile
import unittest


KIT_ROOT = pathlib.Path(__file__).resolve().parents[1]
FIXTURES = KIT_ROOT / "tests" / "fixtures"
sys.path.insert(0, str(KIT_ROOT / "src"))

from macatia import cli, config, init, update_config


ALL_LABELS = [
    "needs-triage", "needs-info", "ready-for-agent", "ready-for-human", "wontfix",
    "agent-working", "human-review", "implemented", "work-started", "standalone",
]


REVIEW = """\
# true makes every run a reviewed run; macatia run --no-review overrides it.
review_by_default = false
"""
REVIEW_MODE = """\
# How a reviewed run reviews its work: "child" (a review session per child) or "final" (one review of the whole run target).
review_mode = "child"
"""
CAFFEINATE = """\
# true makes every run hold a sleep lock; macatia run --no-caffeinate overrides it.
caffeinate_by_default = false
"""
TMUX = """\
# true offers to restart every run in a persistent terminal (tmux); macatia run --no-tmux overrides it.
tmux_by_default = false
"""
WORKTREE = """\
# true runs every run in a run worktree, away from your own checkout; macatia run --no-worktree overrides it.
worktree_by_default = false
"""
TOP_LEVEL = REVIEW + REVIEW_MODE + CAFFEINATE + TMUX + WORKTREE
LIMITS_COMMENT = """\
# The most agent sessions one child may receive in a run. The correction limit (three corrections)
# bounds a child at 4 sessions in a standard run and 8 in a reviewed run, so higher values have no effect.
"""
LIMITS = "\n[child_session_limit]\n" + LIMITS_COMMENT + "standard = 5\nreviewed = 9\n"
MANIFEST = 'quality_manifest = ".github/quality-gates.json"\n'
FINAL_CI_CHECK = """\
# With ci_checks = false, true checks CI once on the run's final head, before the PR is marked ready;
# ci_checks = true already checks CI after each child, so this setting then has no effect.
final_ci_check = false
"""


class UpdateConfigTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = pathlib.Path(directory.name).resolve()
        self.config = self.root / "macatia.toml"
        shutil.copy2(FIXTURES / "macatia.toml", self.config)
        self.labels = list(ALL_LABELS)
        self.commands = []
        self.declare_top_level_settings()
        self.config.write_text(self.config.read_text().replace(MANIFEST, MANIFEST + FINAL_CI_CHECK) + LIMITS)

    def command(self, *args):
        self.commands.append(args)
        if args == ("gh", "api", "--paginate", "--slurp", "repos/lmpaul/buyr/labels"):
            return json.dumps([[{"name": name} for name in self.labels]])
        if args[:3] == ("gh", "label", "create"):
            self.labels.append(args[3])
            return ""
        raise AssertionError(f"unexpected command {args}")

    def remove_line(self, line):
        text = self.config.read_text()
        assert line in text, line
        self.config.write_text(text.replace(line, ""))

    def run_update(self, confirm=None):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            code = update_config.run(self.root, self.config, confirm=confirm, command=self.command)
        return code, output.getvalue()

    def declare_top_level_settings(self):
        """The fixture with both defaulted top-level settings, as init writes them."""
        text = self.config.read_text().replace('trusted_authors = ["lmpaul"]\n', 'trusted_authors = ["lmpaul"]\n' + TOP_LEVEL)
        self.config.write_text(text)
        return text

    def test_a_missing_label_role_is_added_at_the_end_of_labels_and_nothing_else_changes(self):
        text = self.config.read_text().replace('work_started = "work-started"\n', "")
        text = text.replace("[labels]\n", "[labels]\n# Our own names.\n")
        text = text.replace("\n[models.implementation]\n", "\n# Our models.\n[models.implementation]\n")
        self.config.write_text(text)

        code, output = self.run_update()

        self.assertEqual(code, 0, output)
        self.assertEqual(
            self.config.read_text(),
            text.replace('standalone = "standalone"\n', 'standalone = "standalone"\nwork_started = "work-started"\n'),
        )
        self.assertIn('✓ macatia.toml: added work_started = "work-started"', output)
        self.assertIn("✓ all 10 labels present on lmpaul/buyr", output)
        self.assertIn("Commit macatia.toml", output)

    def test_a_configuration_without_standalone_gets_it_and_its_github_label(self):
        self.remove_line('standalone = "standalone"\n')
        self.labels.remove("standalone")

        code, output = self.run_update(confirm=lambda question: True)

        self.assertEqual(code, 0, output)
        self.assertIn('work_started = "work-started"\nstandalone = "standalone"\n', self.config.read_text())
        self.assertIn('✓ macatia.toml: added standalone = "standalone"', output)
        self.assertIn(
            ("gh", "label", "create", "standalone", "--repo", "lmpaul/buyr",
             "--description", "Macatia has started work on this standalone issue", "--color", "E4E9F2"),
            self.commands,
        )
        self.assertIn("✓ standalone created", output)

    def test_a_configuration_refused_for_missing_label_keys_is_completed(self):
        self.remove_line('agent_working = "agent-working"\n')
        self.remove_line('work_started = "work-started"\n')

        code, output = self.run_update()

        self.assertEqual(code, 0, output)
        self.assertIn('standalone = "standalone"\nagent_working = "agent-working"\nwork_started = "work-started"\n\n[models', self.config.read_text())

    def test_labels_missing_on_github_are_created_once_confirmed(self):
        self.labels.remove("work-started")
        questions = []

        code, output = self.run_update(confirm=lambda question: questions.append(question) or True)

        self.assertEqual(code, 0, output)
        self.assertEqual(questions, ["Create the 1 missing label on lmpaul/buyr?"])
        self.assertIn(
            ("gh", "label", "create", "work-started", "--repo", "lmpaul/buyr",
             "--description", "Macatia has started work on this parent", "--color", "E4E9F2"),
            self.commands,
        )
        self.assertIn("✓ work-started created", output)
        self.assertNotIn("Commit macatia.toml", output)

    def test_labels_missing_on_github_are_left_without_a_terminal_or_for_later(self):
        self.labels.remove("work-started")
        for confirm in (None, lambda question: False):
            with self.subTest(confirm=confirm):
                code, output = self.run_update(confirm=confirm)

                self.assertEqual(code, 1)
                self.assertIn("1 missing on lmpaul/buyr: work-started", output)
                self.assertIn("gh label create work-started --color E4E9F2", output)
                self.assertFalse(any(args[:3] == ("gh", "label", "create") for args in self.commands))

    def test_nothing_to_do_leaves_the_file_alone(self):
        original = self.config.read_text()

        code, output = self.run_update()

        self.assertEqual(code, 0, output)
        self.assertEqual(self.config.read_text(), original)
        self.assertIn("✓ macatia.toml: nothing to add, every defaulted setting is declared", output)
        self.assertNotIn("added", output)
        self.assertIn("✓ all 10 labels present on lmpaul/buyr", output)
        self.assertNotIn("Commit macatia.toml", output)

    def test_missing_top_level_settings_are_added_before_the_first_table_with_their_comments(self):
        declared = self.config.read_text()
        for kept, completed, added in (
            ("", TOP_LEVEL, ["review_by_default = false", 'review_mode = "child"', "caffeinate_by_default = false", "tmux_by_default = false", "worktree_by_default = false"]),
            (REVIEW + REVIEW_MODE + CAFFEINATE + TMUX, TOP_LEVEL, ["worktree_by_default = false"]),
            (REVIEW + REVIEW_MODE + CAFFEINATE + WORKTREE, REVIEW + REVIEW_MODE + CAFFEINATE + WORKTREE + TMUX, ["tmux_by_default = false"]),
            (REVIEW + REVIEW_MODE + TMUX + WORKTREE, REVIEW + REVIEW_MODE + TMUX + WORKTREE + CAFFEINATE, ["caffeinate_by_default = false"]),
            (REVIEW + CAFFEINATE + TMUX + WORKTREE, REVIEW + CAFFEINATE + TMUX + WORKTREE + REVIEW_MODE, ['review_mode = "child"']),
            (REVIEW_MODE + CAFFEINATE + TMUX + WORKTREE, REVIEW_MODE + CAFFEINATE + TMUX + WORKTREE + REVIEW, ["review_by_default = false"]),
        ):
            with self.subTest(added=added):
                self.config.write_text(declared.replace(TOP_LEVEL, kept))

                code, output = self.run_update()

                self.assertEqual(code, 0, output)
                self.assertEqual(self.config.read_text(), declared.replace(TOP_LEVEL, completed))
                self.assertEqual(
                    [line for line in output.splitlines() if "added" in line],
                    [f"✓ macatia.toml: added {setting}" for setting in added],
                )
                self.assertIn("✓ all 10 labels present on lmpaul/buyr", output)
                self.assertIn("Commit macatia.toml", output)

    def test_a_missing_review_mode_is_added_with_its_comment_keeping_a_declared_one(self):
        declared = self.config.read_text()
        text = declared.replace(REVIEW_MODE, "").replace("[labels]\n", "# Our names.\n[labels]\n")
        self.config.write_text(text)
        self.assertIn("review_mode", config.load_config(self.config, self.root).defaulted_settings)

        code, output = self.run_update()

        self.assertEqual(code, 0, output)
        self.assertEqual(self.config.read_text(), text.replace(WORKTREE, WORKTREE + REVIEW_MODE))
        self.assertEqual(
            [line for line in output.splitlines() if "added" in line],
            ['✓ macatia.toml: added review_mode = "child"'],
        )
        self.assertNotIn("review_mode", config.load_config(self.config, self.root).defaulted_settings)

        final = declared.replace('review_mode = "child"', 'review_mode = "final"')
        self.config.write_text(final)
        code, output = self.run_update()
        self.assertEqual(code, 0, output)
        self.assertEqual(self.config.read_text(), final)
        self.assertIn("nothing to add", output)

    def test_a_file_init_wrote_gets_back_the_lines_init_writes(self):
        rendered = init.render(config.load_config(self.config, self.root, require_review=False), self.root)
        self.config.write_text(rendered.replace(TOP_LEVEL, ""))

        code, output = self.run_update()

        self.assertEqual(code, 0, output)
        self.assertEqual(self.config.read_text(), rendered)

    def test_top_level_settings_go_after_the_last_setting_and_keep_hand_written_comments(self):
        text = self.config.read_text().replace(TOP_LEVEL, "")
        text = text.replace('version = 1\n', '# Our Macatia setup.\nversion = 1  # format\n')
        text = text.replace('trusted_authors = ["lmpaul"]\n', 'trusted_authors = [\n  "lmpaul",  # owner\n]\n# Labels follow.\n\n')
        text = text.replace("[labels]\n", "# Our names.\n[labels]\n")
        self.config.write_text(text)

        code, output = self.run_update()

        self.assertEqual(code, 0, output)
        self.assertEqual(
            self.config.read_text(),
            text.replace('# Labels follow.\n', '# Labels follow.\n' + TOP_LEVEL),
        )

    def test_line_endings_and_a_missing_final_line_break_are_kept(self):
        declared = self.config.read_text()
        removed = declared.replace(TOP_LEVEL, "").replace('standalone = "standalone"\n', "")
        for name, text, completed in (
            ("crlf", removed.replace("\n", "\r\n"), declared.replace("\n", "\r\n")),
            ("no final line break", removed.removesuffix("\n"), declared.removesuffix("\n")),
        ):
            with self.subTest(name):
                self.config.write_bytes(text.encode())

                code, output = self.run_update()

                self.assertEqual(code, 0, output)
                self.assertEqual(self.config.read_bytes(), completed.encode())

    def test_a_layout_the_settings_cannot_be_added_to_is_left_for_a_fix_by_hand(self):
        text = self.config.read_text().replace(TOP_LEVEL, "")
        text = text.replace('trusted_authors = ["lmpaul"]\n', 'trusted_authors = [\n["lmpaul"],\n]\n')
        self.config.write_text(text)

        code, output = self.run_update()

        self.assertEqual(code, 1)
        self.assertIn("cannot add review_by_default, review_mode, caffeinate_by_default, tmux_by_default, worktree_by_default to this file's layout: add them by hand", output)
        self.assertEqual(self.config.read_text(), text)

    def test_top_level_settings_and_label_roles_are_added_together(self):
        text = self.config.read_text().replace(TOP_LEVEL, "").replace('standalone = "standalone"\n', "")
        self.config.write_text(text)

        code, output = self.run_update()

        self.assertEqual(code, 0, output)
        self.assertEqual(
            self.config.read_text(),
            text.replace('trusted_authors = ["lmpaul"]\n', 'trusted_authors = ["lmpaul"]\n' + TOP_LEVEL)
            .replace('work_started = "work-started"\n', 'work_started = "work-started"\nstandalone = "standalone"\n'),
        )
        self.assertIn(
            "✓ macatia.toml: added review_by_default = false\n"
            '✓ macatia.toml: added review_mode = "child"\n'
            "✓ macatia.toml: added caffeinate_by_default = false\n"
            "✓ macatia.toml: added tmux_by_default = false\n"
            "✓ macatia.toml: added worktree_by_default = false\n"
            '✓ macatia.toml: added standalone = "standalone"\n',
            output,
        )

    def test_a_missing_final_ci_check_is_added_at_the_end_of_verification_with_its_comment(self):
        declared = self.config.read_text()
        text = declared.replace(FINAL_CI_CHECK, "")
        self.config.write_text(text)
        self.assertIn("verification.final_ci_check", config.load_config(self.config, self.root).defaulted_settings)

        code, output = self.run_update()

        self.assertEqual(code, 0, output)
        self.assertEqual(self.config.read_text(), declared)
        self.assertEqual(
            [line for line in output.splitlines() if "added" in line],
            ["✓ macatia.toml: added verification.final_ci_check = false"],
        )
        self.assertIn("Commit macatia.toml", output)
        completed = config.load_config(self.config, self.root)
        self.assertFalse(completed.verification.final_ci_check)
        self.assertNotIn("verification.final_ci_check", completed.defaulted_settings)

    def test_a_declared_final_ci_check_is_kept(self):
        text = self.config.read_text().replace("final_ci_check = false\n", "final_ci_check = true\n")
        self.config.write_text(text)

        code, output = self.run_update()

        self.assertEqual(code, 0, output)
        self.assertEqual(self.config.read_text(), text)
        self.assertIn("nothing to add", output)

    def test_a_verification_without_a_table_header_is_left_for_a_fix_by_hand(self):
        text = self.config.read_text().replace(FINAL_CI_CHECK, "")
        start = text.index("[verification]\n")
        end = text.index("\n[child_session_limit]")
        dotted = "".join(f"verification.{line}\n" for line in text[start:end].splitlines()[1:] if line)
        text = text[:start] + text[end + 1:]
        text = text.replace("[labels]\n", dotted + "\n[labels]\n")
        self.config.write_text(text)
        self.assertIn("verification.final_ci_check", config.load_config(self.config, self.root).defaulted_settings)

        code, output = self.run_update()

        self.assertEqual(code, 1)
        self.assertIn("cannot add verification.final_ci_check to a verification written as an inline table or with dotted keys", output)
        self.assertEqual(self.config.read_text(), text)

    def test_optional_model_profiles_left_out_stay_absent(self):
        text = self.config.read_text()
        start, end = text.index("[models.review]"), text.index("[models.correction]")
        text = (text[:start] + text[end:]).replace(TOP_LEVEL, "")
        self.config.write_text(text)

        code, output = self.run_update()

        self.assertEqual(code, 0, output)
        completed = self.config.read_text()
        self.assertNotIn("[models.review]", completed)
        self.assertNotIn("[models.backup]", completed)
        self.assertNotIn("models", output)
        self.assertNotIn("worktree_setup", completed + output)

    def test_a_missing_child_session_limit_table_is_added_at_the_end_of_the_file(self):
        declared = self.config.read_text()
        text = declared.replace(LIMITS, "")
        text = text.replace("[verification]\n", "# Our checks.\n[verification]\n")
        self.config.write_text(text)
        limits = config.load_config(self.config, self.root, require_review=False).child_session_limits

        code, output = self.run_update()

        self.assertEqual(code, 0, output)
        self.assertEqual(self.config.read_text(), text + LIMITS)
        self.assertEqual(
            [line for line in output.splitlines() if "added" in line],
            ["✓ macatia.toml: added child_session_limit.standard = 5", "✓ macatia.toml: added child_session_limit.reviewed = 9"],
        )
        self.assertIn("Commit macatia.toml", output)
        self.assertEqual(config.load_config(self.config, self.root, require_review=False).child_session_limits, limits)

    def test_a_partial_child_session_limit_table_gets_the_other_limit_at_its_end(self):
        declared = self.config.read_text()
        for kept, added in (("standard = 3\n", "reviewed = 9\n"), ("reviewed = 7\n", "standard = 5\n")):
            with self.subTest(kept=kept):
                text = declared.replace(LIMITS, f"\n[child_session_limit]  # ours\n{kept}\n")
                self.config.write_text(text)
                limits = config.load_config(self.config, self.root, require_review=False).child_session_limits

                code, output = self.run_update()

                self.assertEqual(code, 0, output)
                self.assertEqual(self.config.read_text(), text.replace(kept, kept + added))
                key, value = added.strip().split(" = ")
                self.assertEqual(
                    [line for line in output.splitlines() if "added" in line],
                    [f"✓ macatia.toml: added child_session_limit.{key} = {value}"],
                )
                self.assertEqual(config.load_config(self.config, self.root, require_review=False).child_session_limits, limits)

    def test_a_partial_child_session_limit_table_before_another_table_is_completed_in_place(self):
        text = self.config.read_text().replace(LIMITS, "")
        text = text.replace("[verification]\n", "[child_session_limit]\nreviewed = 7\n\n# Our checks.\n[verification]\n")
        self.config.write_text(text)

        code, output = self.run_update()

        self.assertEqual(code, 0, output)
        self.assertEqual(self.config.read_text(), text.replace("reviewed = 7\n", "reviewed = 7\nstandard = 5\n"))

    def test_an_empty_or_quoted_child_session_limit_table_is_completed_in_place(self):
        declared = self.config.read_text()
        for header, kept in (("[child_session_limit]", ""), ('["child_session_limit"]', "standard = 3\n")):
            with self.subTest(header=header):
                text = declared.replace(LIMITS, f"\n{header}\n{kept}")
                self.config.write_text(text)

                code, output = self.run_update()

                self.assertEqual(code, 0, output)
                added = "reviewed = 9\n" if kept else "standard = 5\nreviewed = 9\n"
                self.assertEqual(self.config.read_text(), text + added)

    def test_child_session_limits_that_are_not_a_table_are_left_for_a_fix_by_hand(self):
        base = self.config.read_text().replace(LIMITS, "")
        for name, text in (
            ("inline table", base.replace("[labels]\n", "child_session_limit = { standard = 5 }\n\n[labels]\n")),
            ("dotted keys", base.replace("[labels]\n", "child_session_limit.reviewed = 9\n\n[labels]\n")),
        ):
            with self.subTest(name):
                self.config.write_text(text)

                code, output = self.run_update()

                self.assertEqual(code, 1)
                self.assertIn("as an inline table or with dotted keys: write it as a [child_session_limit] table by hand", output)
                self.assertEqual(self.config.read_text(), text)
                self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["macatia.toml"])

    def test_a_default_name_another_role_uses_is_refused(self):
        self.remove_line('work_started = "work-started"\n')
        text = self.config.read_text().replace('wontfix = "wontfix"', 'wontfix = "work-started"')
        self.config.write_text(text)

        code, output = self.run_update()

        self.assertEqual(code, 1)
        self.assertIn("work-started is already the label of wontfix", output)
        self.assertEqual(self.config.read_text(), text)
        self.assertEqual(self.commands, [])

    def test_labels_outside_a_labels_table_are_left_for_a_fix_by_hand(self):
        text = self.config.read_text()
        start, end = text.index("[labels]\n"), text.index("[models.implementation]")
        inline = 'labels = { needs_triage = "needs-triage" }\n'
        text = text[:start].replace('trusted_authors = ["lmpaul"]\n', f'trusted_authors = ["lmpaul"]\n{inline}') + text[end:]
        self.config.write_text(text)

        code, output = self.run_update()

        self.assertEqual(code, 1)
        self.assertIn("no [labels] table", output)
        self.assertEqual(self.config.read_text(), text)

    def test_a_missing_configuration_points_to_init(self):
        self.config.unlink()

        code, output = self.run_update()

        self.assertEqual(code, 1)
        self.assertIn("run `macatia init` first", output)

    def test_another_configuration_problem_is_reported_after_the_labels_are_added(self):
        self.remove_line('work_started = "work-started"\n')
        text = self.config.read_text().replace('remote = "origin"', 'remote = "-x"')
        self.config.write_text(text)

        code, output = self.run_update()

        self.assertEqual(code, 1)
        self.assertEqual(self.config.read_bytes(), text.encode())
        self.assertIn("configuration.remote is not a safe Git name", output)
        self.assertNotIn("added", output)
        self.assertEqual(self.commands, [])
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["macatia.toml"])

    def test_a_missing_setting_without_a_default_leaves_the_file_unchanged(self):
        self.remove_line('work_started = "work-started"\n')
        self.remove_line('remote = "origin"\n')
        text = self.config.read_text()

        code, output = self.run_update()

        self.assertEqual(code, 1)
        self.assertEqual(self.config.read_bytes(), text.encode())
        self.assertIn("missing keys: remote", output)
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["macatia.toml"])

    def test_no_staged_copy_is_left_once_the_completed_file_is_written(self):
        self.remove_line('work_started = "work-started"\n')

        code, output = self.run_update()

        self.assertEqual(code, 0, output)
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["macatia.toml"])

    def test_the_command_is_dispatched_with_its_own_arguments(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
            cli.main(["update-config", "--bogus"])
        self.assertEqual(raised.exception.code, 2)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            cli.main(["--help"])
        self.assertIn("update-config [--config PATH]", output.getvalue())
        self.assertNotIn("update-labels", output.getvalue())

    def test_the_old_command_name_is_a_usage_error(self):
        output = io.StringIO()
        with contextlib.redirect_stderr(output):
            code = cli.main(["update-labels"])
        self.assertEqual(code, 2)
        self.assertIn("unknown command 'update-labels'", output.getvalue())
        self.assertIn("update-config [--config PATH]", output.getvalue())


if __name__ == "__main__":
    unittest.main()
