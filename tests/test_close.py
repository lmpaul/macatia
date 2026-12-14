"""`macatia close` in memory: the fake GitHub, a scripted confirmer, no Git checkout."""

import contextlib
import hashlib
import io
import pathlib
import shutil
import sys
import tempfile
import unittest
from unittest import mock


TESTS = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parent / "src"))
sys.path.insert(0, str(TESTS))

from macatia import check, cli, close  # noqa: E402
from macatia.commands import MacatiaError  # noqa: E402
from macatia.loop_core import REVIEWED_RUN, STANDARD_RUN  # noqa: E402
from run_support import (  # noqa: E402
    FIXTURES,
    CommitPull,
    FakeGitHub,
    implementation_evidence,
    legacy_implementation_evidence,
    reset_marker,
)


PARENT = 69
NO_EVIDENCE = "implemented without evidence: merge not verified"


def sha(name):
    """A distinct 40-hex commit SHA for a name."""
    return hashlib.sha1(name.encode()).hexdigest()


class ScriptedConfirmer:
    """Answers each Yes/No question, or typed prompt, in turn; an answer can be an exception to raise."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.questions = []

    def __call__(self, question):
        self.questions.append(question)
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer


class ScriptedPicker:
    """Picks `answer` among the closable run targets, or raises it; keeps what it was offered."""

    def __init__(self, answer):
        self.answer = answer
        self.offered = []
        self.preselected = []

    def __call__(self, targets, preselected):
        self.offered.append([target.label for target in targets])
        self.preselected.append(preselected)
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


class TerminalOutput(io.StringIO):
    def isatty(self):
        return True


class CloseTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        # A plain directory, not a Git checkout: closing needs only the configuration.
        self.root = pathlib.Path(directory.name).resolve()
        shutil.copyfile(FIXTURES / "macatia.toml", self.root / "macatia.toml")
        self.github = FakeGitHub()

    def add_parent(self, *, labels=("human-review",), **options):
        return self.github.add_issue(PARENT, labels=labels, **options)

    def add_child(self, number, *, labels=("implemented",), comments=None, **options):
        """A child; by default with standard run evidence whose verified head is merged."""
        if comments is None:
            comments = [self.evidence(number)]
        return self.github.add_issue(number, parent=PARENT, labels=labels, comments=comments, **options)

    def evidence(self, number, *, mode=STANDARD_RUN, merged=True, version="v1"):
        verified_head = sha(f"verified-{number}-{version}")
        self.github.on_branch[verified_head] = merged
        return implementation_evidence(mode, sha(f"implementation-{number}-{version}"), verified_head)

    def close(self, *arguments, confirm=None, typed=None, choose=None, branch=None):
        """Run `macatia close`; confirm=None, typed=None and choose=None stand for no
        terminal, and `branch` is the checked-out branch."""
        stdout, stderr = io.StringIO(), io.StringIO()
        self.opened = 0

        def github(_root, _repository):
            self.opened += 1
            return self.github

        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                code = close.run(
                    list(arguments),
                    github=github,
                    confirm=confirm,
                    type_answer=typed,
                    choose_run_target=choose,
                    branch=lambda _root: branch,
                    repository_root=self.root,
                )
            except SystemExit as error:  # argparse usage errors.
                code = error.code
        self.stdout, self.stderr = stdout.getvalue(), stderr.getvalue()
        return code

    def state(self, number):
        issue = self.github.issues[number]
        return issue["state"], issue.get("stateReason")

    def assert_nothing_written(self, *numbers):
        for number in numbers:
            self.assertEqual(self.state(number), ("OPEN", None))
        self.assertEqual(self.github.comments(PARENT), [])

    def test_closes_open_children_then_comments_on_and_closes_the_parent(self):
        self.add_parent()
        self.add_child(70)
        self.add_child(71)
        closings = []
        self.github.after_close = lambda number, reason: closings.append(number)

        code = self.close(str(PARENT), "--yes")

        self.assertEqual(code, 0, self.stderr)
        self.assertEqual(closings, [70, 71, PARENT])
        for number in (70, 71, PARENT):
            self.assertEqual(self.state(number), ("CLOSED", "COMPLETED"))
        [comment] = self.github.comments(PARENT)
        self.assertIn("#70", comment)
        self.assertIn("#71", comment)
        self.assertEqual(self.github.labels(70), {"implemented"})
        self.assertEqual(self.github.labels(PARENT), {"human-review"})
        self.assertIn(f"Closed #{PARENT}", self.stdout)

    def test_a_terminal_sees_the_checks_in_progress(self):
        self.add_parent()
        self.add_child(70)
        terminal = TerminalOutput()
        with contextlib.redirect_stdout(terminal), contextlib.redirect_stderr(io.StringIO()):
            code = close.run(
                ["--yes", str(PARENT)],
                github=lambda _root, _repository: self.github,
                repository_root=self.root,
            )
        self.assertEqual(code, 0)
        self.assertIn(f"Checking #{PARENT} and any sub-issues before closing", terminal.getvalue())

    def test_other_output_gets_no_progress(self):
        self.add_parent()
        self.add_child(70)
        self.assertEqual(self.close("--yes", str(PARENT)), 0)
        self.assertNotIn("Checking", self.stdout)

    def test_the_parent_comment_comes_before_the_parent_closes(self):
        self.add_parent()
        self.add_child(70)
        parent_state_at_comment = []
        self.github.after_comment = lambda number, _body: parent_state_at_comment.append(
            self.state(number)
        )

        self.assertEqual(self.close(str(PARENT), "--yes"), 0, self.stderr)

        self.assertEqual(parent_state_at_comment, [("OPEN", None)])

    def test_closed_children_are_ignored_whatever_their_labels(self):
        self.add_parent()
        self.add_child(70, state="closed", labels=("needs-triage", "agent-working"))
        self.add_child(71)

        self.assertEqual(self.close(str(PARENT), "--yes"), 0, self.stderr)

        self.assertEqual(self.state(70), ("CLOSED", None))
        self.assertEqual(self.state(71), ("CLOSED", "COMPLETED"))
        [comment] = self.github.comments(PARENT)
        self.assertIn("#71", comment)
        self.assertNotIn("#70", comment)

    def test_a_closed_parent_is_already_closed(self):
        self.add_parent(state="closed")
        self.add_child(70)

        self.assertEqual(self.close(str(PARENT), "--yes"), 0)

        self.assertIn("already closed", self.stdout)
        self.assertEqual(self.state(70), ("OPEN", None))
        self.assertEqual(self.github.comments(PARENT), [])

    def test_a_nonexistent_issue_is_refused(self):
        self.assertEqual(self.close("404", "--yes"), 1)

        self.assertIn("#404", self.stderr)

    def add_standalone(self, number=80, *, labels=("implemented",), comments=None, **options):
        """A standalone issue; by default with standard run evidence whose verified head is merged."""
        if comments is None:
            comments = [self.evidence(number)]
        return self.github.add_issue(number, labels=labels, comments=comments, **options)

    def closure_comments(self, number):
        return [comment for comment in self.github.comments(number) if close.CLOSURE_MARKER in comment]

    def test_a_merged_standalone_issue_is_closed_alone(self):
        self.add_standalone(80, labels=("implemented", "standalone"))
        closings = []
        self.github.after_close = lambda number, reason: closings.append(number)

        code = self.close("80", "--yes")

        self.assertEqual(code, 0, self.stderr)
        self.assertEqual(closings, [80])
        self.assertEqual(self.state(80), ("CLOSED", "COMPLETED"))
        [comment] = self.closure_comments(80)
        self.assertIn("standalone issue", comment)
        self.assertNotIn("sub-issues", comment)
        self.assertEqual(self.github.labels(80), {"implemented", "standalone"})
        self.assertIn("Closing standalone issue #80 Issue 80", self.stdout)
        self.assertIn("Closed #80.", self.stdout)

    def test_a_standalone_issue_needs_no_human_review_label(self):
        self.add_standalone(80)

        self.assertEqual(self.close("80", "--yes"), 0, self.stderr)

        self.assertNotIn("human-review", self.stdout)

    def test_the_confirmation_of_a_standalone_issue_names_it(self):
        self.add_standalone(80)
        confirmer = ScriptedConfirmer(True)

        self.assertEqual(self.close("80", confirm=confirmer), 0, self.stderr)

        self.assertEqual(confirmer.questions, ["Close #80?"])

    def test_a_standalone_issue_merged_by_a_pull_request_is_named_with_it(self):
        verified_head = sha("verified-80-v1")
        self.add_standalone(80)
        self.merge_through_pull_requests(verified_head, CommitPull(12, sha("merge-12")))

        self.assertEqual(self.close("80", "--yes"), 0, self.stderr)

        [comment] = self.closure_comments(80)
        self.assertIn("merged by PR #12", comment)

    def test_an_unmerged_standalone_issue_is_refused(self):
        self.add_standalone(80, comments=[self.evidence(80, merged=False)])

        self.assertEqual(self.close("80", "--yes", confirm=ScriptedConfirmer()), 1)

        self.assertIn("#80 might not be merged", self.stderr)
        self.assertEqual(self.closure_comments(80), [])

    def test_a_standalone_issue_that_is_not_implemented_is_refused(self):
        self.add_standalone(80, labels=("agent-working", "standalone"))

        self.assertEqual(self.close("80", "--yes", confirm=ScriptedConfirmer()), 1)

        self.assertIn("#80 is not implemented", self.stderr)
        self.assertEqual(self.state(80), ("OPEN", None))
        self.assertEqual(self.closure_comments(80), [])

    def test_an_untrusted_standalone_issue_is_refused(self):
        self.add_standalone(80, author="stranger")

        self.assertEqual(self.close("80", "--yes", confirm=ScriptedConfirmer()), 1)

        self.assertIn("#80 is authored by @stranger", self.stderr)
        self.assertEqual(self.state(80), ("OPEN", None))

    def test_an_unevidenced_standalone_issue_is_refused_even_at_a_terminal(self):
        self.add_standalone(80, comments=[])
        confirmer = ScriptedConfirmer()

        self.assertEqual(self.close("80", confirm=confirmer), 1)

        self.assertIn("#80 has no implementation evidence", self.stderr)
        self.assertIn("Nothing closed", self.stderr)
        self.assertEqual(confirmer.questions, [])
        self.assertEqual(self.state(80), ("OPEN", None))
        self.assertEqual(self.closure_comments(80), [])

    def test_untrusted_evidence_does_not_count_for_a_standalone_issue(self):
        evidence = self.evidence(80)
        self.add_standalone(80, comments=[{"author": {"login": "intruder"}, "body": evidence["body"]}])

        self.assertEqual(self.close("80", "--yes"), 1)

        self.assertIn("#80 has no implementation evidence", self.stderr)
        self.assertEqual(self.state(80), ("OPEN", None))

    def test_force_closes_an_unevidenced_standalone_issue_after_the_typed_number(self):
        self.add_standalone(80, comments=[])

        self.assertEqual(self.close("--force", "80", typed=ScriptedConfirmer("80")), 0, self.stderr)

        self.assertIn("⚠️  #80 has no implementation evidence", self.stdout)
        self.assertEqual(self.state(80), ("CLOSED", "COMPLETED"))
        [comment] = self.closure_comments(80)
        self.assertIn("forced", comment)
        self.assertIn("#80 has no implementation evidence", comment)

    def test_a_rerun_after_a_standalone_issue_failed_to_close_does_not_comment_again(self):
        self.add_standalone(80)
        self.github.close_error = {80: MacatiaError("command failed (gh issue close 80): HTTP 502")}
        self.assertEqual(self.close("80", "--yes"), 1)
        self.assertIn("macatia close 80", self.stderr)
        self.github.close_error = {}

        self.assertEqual(self.close("80", "--yes"), 0, self.stderr)

        self.assertEqual(self.state(80), ("CLOSED", "COMPLETED"))
        self.assertEqual(len(self.closure_comments(80)), 1)

    def test_a_closed_standalone_issue_is_already_closed(self):
        self.add_standalone(80, state="closed")

        self.assertEqual(self.close("80", "--yes"), 0)

        self.assertIn("already closed", self.stdout)
        self.assertEqual(self.closure_comments(80), [])

    def test_a_sub_issue_is_refused_naming_its_parent(self):
        self.add_parent()
        self.add_child(70)

        self.assertEqual(self.close("70", "--yes", confirm=ScriptedConfirmer()), 1)

        self.assertIn(f"#70 is a sub-issue of #{PARENT}", self.stderr)
        self.assertIn(f"close #{PARENT} instead", self.stderr)
        self.assertEqual(self.state(70), ("OPEN", None))
        self.assert_nothing_written(PARENT)
        self.assertEqual(self.closure_comments(70), [])

    def test_a_sub_issue_of_a_closed_parent_is_refused_too(self):
        self.add_parent(state="closed")
        self.add_child(70)

        self.assertEqual(self.close("70", "--yes", confirm=ScriptedConfirmer()), 1)

        self.assertIn(f"#70 is a sub-issue of #{PARENT}", self.stderr)
        self.assertEqual(self.state(70), ("OPEN", None))

    def add_nested_parent(self):
        """Child #70 of the parent, itself the parent of #75, whose work is merged."""
        self.add_parent()
        self.github.add_issue(70, parent=PARENT, labels=("human-review",))
        self.github.add_issue(75, parent=70, labels=("implemented",), comments=[self.evidence(75)])

    def test_a_nested_parent_closes_with_its_children_and_leaves_its_parent_open(self):
        self.add_nested_parent()

        self.assertEqual(self.close("70", "--yes"), 0, self.stderr)

        for number in (70, 75):
            self.assertEqual(self.state(number), ("CLOSED", "COMPLETED"))
        self.assertEqual(self.state(PARENT), ("OPEN", None))
        self.assertEqual(self.github.comments(PARENT), [])

    def test_a_parent_with_an_open_nested_parent_is_refused_until_that_one_is_closed(self):
        self.add_nested_parent()

        self.assertEqual(self.close(str(PARENT), "--yes"), 1)

        self.assertIn("#70 has sub-issues of its own", self.stderr)
        self.assertIn("close #70 first", self.stderr)
        for number in (70, 75, PARENT):
            self.assertEqual(self.state(number), ("OPEN", None))

        self.assertEqual(self.close("70", "--yes"), 0, self.stderr)
        self.assertEqual(self.close(str(PARENT), "--yes"), 0, self.stderr)
        self.assertEqual(self.state(PARENT), ("CLOSED", "COMPLETED"))

    def test_without_issue_the_picker_offers_a_nested_parent_but_not_its_parent(self):
        self.add_nested_parent()
        picker = ScriptedPicker(KeyboardInterrupt())

        self.close(choose=picker)

        self.assertEqual(picker.offered, [["#70  Issue 70  (parent · 1 open children)"]])

    def test_a_github_error_on_the_parent_lookup_writes_nothing(self):
        self.add_standalone(80)
        self.github.parent_error = {80: MacatiaError("command failed (gh api parent): HTTP 502")}

        self.assertEqual(self.close("80", "--yes"), 1)

        self.assertIn("#80", self.stderr)
        self.assertIn("HTTP 502", self.stderr)
        self.assertEqual(self.state(80), ("OPEN", None))
        self.assertEqual(self.closure_comments(80), [])

    def test_a_refusal_lists_every_failed_check_and_writes_nothing(self):
        self.add_parent(labels=("ready-for-agent",), author="stranger")
        self.add_child(70, author="intruder")
        self.add_child(71, labels=("ready-for-agent",))
        self.add_child(72, labels=("implemented", "human-review"))
        self.add_child(73)

        code = self.close(str(PARENT), "--yes", confirm=ScriptedConfirmer())

        self.assertEqual(code, 1)
        for failure in (
            f"#{PARENT} is not labelled human-review",
            f"#{PARENT} is authored by @stranger",
            "#70 is authored by @intruder",
            "#71 is not implemented",
            "#72 is not implemented",
        ):
            self.assertIn(failure, self.stderr)
        self.assertNotIn("#73", self.stderr)
        self.assert_nothing_written(PARENT, 70, 71, 72, 73)

    def test_an_open_child_needs_implemented_as_its_only_lifecycle_label(self):
        self.add_parent()
        self.add_child(70, labels=("implemented", "agent-working"))
        self.add_child(71, labels=())
        # Triage labels other than lifecycle ones do not count.
        self.add_child(72, labels=("implemented", "needs-info"))

        self.assertEqual(self.close(str(PARENT), "--yes"), 1)

        self.assertIn("#70 is not implemented", self.stderr)
        self.assertIn("#71 is not implemented", self.stderr)
        self.assertNotIn("#72", self.stderr)
        self.assert_nothing_written(PARENT, 70, 71, 72)

    def test_the_confirmation_lists_what_will_be_closed(self):
        self.add_parent()
        self.add_child(70)
        self.add_child(71, state="closed")
        confirmer = ScriptedConfirmer(True)

        self.assertEqual(self.close(str(PARENT), confirm=confirmer), 0, self.stderr)

        self.assertEqual(len(confirmer.questions), 1)
        self.assertIn("#70 Issue 70", self.stdout)
        self.assertNotIn("#71", self.stdout)
        self.assertIn(f"#{PARENT} Issue {PARENT}", self.stdout)
        self.assertEqual(self.state(PARENT), ("CLOSED", "COMPLETED"))

    def test_declining_the_confirmation_writes_nothing(self):
        self.add_parent()
        self.add_child(70)

        self.assertEqual(self.close(str(PARENT), confirm=ScriptedConfirmer(False)), 1)

        self.assertIn("Nothing closed", self.stderr)
        self.assert_nothing_written(PARENT, 70)

    def test_yes_skips_the_confirmation(self):
        self.add_parent()
        self.add_child(70)
        confirmer = ScriptedConfirmer()

        self.assertEqual(self.close(str(PARENT), "--yes", confirm=confirmer), 0, self.stderr)

        self.assertEqual(confirmer.questions, [])

    def test_without_a_terminal_or_yes_the_command_refuses(self):
        self.add_parent()
        self.add_child(70)

        self.assertEqual(self.close(str(PARENT)), 1)

        self.assertIn("--yes", self.stderr)
        self.assert_nothing_written(PARENT, 70)

    def test_ctrl_c_at_the_confirmation_exits_130_and_writes_nothing(self):
        self.add_parent()
        self.add_child(70)

        code = self.close(str(PARENT), confirm=ScriptedConfirmer(KeyboardInterrupt()))

        self.assertEqual(code, 130)
        self.assert_nothing_written(PARENT, 70)

    def test_a_github_error_while_closing_exits_1_and_a_rerun_finishes_the_closure(self):
        self.add_parent()
        self.add_child(70)
        self.add_child(71)
        self.github.close_error = {71: MacatiaError("command failed (gh issue close 71): HTTP 502")}

        self.assertEqual(self.close(str(PARENT), "--yes"), 1)

        self.assertIn("HTTP 502", self.stderr)
        self.assertEqual(self.state(70), ("CLOSED", "COMPLETED"))
        self.assertEqual(self.state(71), ("OPEN", None))
        self.assertEqual(self.state(PARENT), ("OPEN", None))
        self.assertEqual(self.github.comments(PARENT), [])

        self.assertEqual(self.close(str(PARENT), "--yes"), 0, self.stderr)

        self.assertEqual(self.state(71), ("CLOSED", "COMPLETED"))
        self.assertEqual(self.state(PARENT), ("CLOSED", "COMPLETED"))
        [comment] = self.github.comments(PARENT)
        self.assertIn("#71", comment)
        self.assertNotIn("#70", comment)

    def test_a_rerun_after_the_parent_failed_to_close_does_not_comment_again(self):
        self.add_parent()
        self.add_child(70)
        self.github.close_error = {PARENT: MacatiaError("command failed (gh issue close 69): HTTP 502")}

        self.assertEqual(self.close(str(PARENT), "--yes"), 1)
        self.assertEqual(self.close(str(PARENT), "--yes"), 0, self.stderr)

        self.assertEqual(self.state(PARENT), ("CLOSED", "COMPLETED"))
        [comment] = self.github.comments(PARENT)
        self.assertIn("#70", comment)

    def test_a_rerun_after_every_child_closed_still_closes_the_parent(self):
        self.add_parent()
        self.add_child(70, state="closed")

        self.assertEqual(self.close(str(PARENT), "--yes"), 0, self.stderr)

        self.assertEqual(self.state(PARENT), ("CLOSED", "COMPLETED"))
        self.assertEqual(len(self.github.comments(PARENT)), 1)

    def test_a_configuration_path_is_read_relative_to_the_root(self):
        configuration = (self.root / "macatia.toml").read_text(encoding="utf-8")
        (self.root / "other.toml").write_text(
            configuration.replace('human_review = "human-review"', 'human_review = "handoff"'),
            encoding="utf-8",
        )
        self.add_parent(labels=("handoff",))
        self.add_child(70)

        self.assertEqual(self.close(str(PARENT), "--config", "other.toml", "--yes"), 0, self.stderr)

        self.assertEqual(self.state(PARENT), ("CLOSED", "COMPLETED"))

    def test_a_missing_configuration_is_refused(self):
        self.assertEqual(self.close(str(PARENT), "--config", "missing.toml", "--yes"), 1)

        self.assertIn("missing.toml", self.stderr)

    def test_a_child_whose_verified_head_is_not_on_the_base_branch_is_refused(self):
        self.add_parent()
        self.add_child(70, comments=[self.evidence(70, merged=False)])
        self.add_child(71, labels=("ready-for-agent",))
        self.add_child(72)

        self.assertEqual(self.close(str(PARENT), "--yes"), 1)

        self.assertIn(f"#70 might not be merged\n    ↳ verified head {sha('verified-70-v1')[:7]} is neither on main", self.stderr)
        self.assertIn("#71 is not implemented", self.stderr)
        self.assertNotIn("#72", self.stderr)
        self.assert_nothing_written(PARENT, 70, 71, 72)

    def test_the_merge_check_compares_the_base_branch_with_the_verified_head(self):
        self.add_parent()
        self.add_child(70)

        self.assertEqual(self.close(str(PARENT), "--yes"), 0, self.stderr)

        self.assertEqual(self.github.compared, [("main", sha("verified-70-v1"))])

    def test_evidence_from_either_run_and_the_legacy_format_counts(self):
        self.add_parent()
        self.add_child(70, comments=[self.evidence(70, mode=STANDARD_RUN)])
        self.add_child(71, comments=[self.evidence(71, mode=REVIEWED_RUN)])
        legacy_head = sha("legacy-72")
        self.github.on_branch[legacy_head] = True
        self.add_child(72, comments=[legacy_implementation_evidence(sha("base-72"), legacy_head)])
        confirmer = ScriptedConfirmer()

        self.assertEqual(self.close(str(PARENT), "--yes", confirm=confirmer), 0, self.stderr)

        self.assertEqual(confirmer.questions, [])
        self.assertNotIn(NO_EVIDENCE, self.stdout)
        self.assertIn(legacy_head, {head for _branch, head in self.github.compared})

    def merge_through_pull_requests(self, verified_head, *pulls):
        """GitHub associates the verified head, which is not on main, with these pull requests."""
        self.github.on_branch[verified_head] = False
        self.github.commit_pulls[verified_head] = list(pulls)

    def test_a_child_merged_through_a_merged_pull_request_is_closed_and_named_with_it(self):
        self.add_parent()
        self.add_child(70)
        self.add_child(71)
        self.merge_through_pull_requests(sha("verified-71-v1"), CommitPull(12, sha("merge-12")))

        self.assertEqual(self.close(str(PARENT), "--yes"), 0, self.stderr)

        self.assertEqual(self.state(71), ("CLOSED", "COMPLETED"))
        self.assertEqual(self.state(PARENT), ("CLOSED", "COMPLETED"))
        [comment] = self.github.comments(PARENT)
        self.assertIn("- #71 Issue 71, merged by PR #12", comment)
        self.assertIn("- #70 Issue 70\n", comment)
        self.assertNotIn("PR #", comment.replace("PR #12", ""))

    def test_a_child_merged_by_ancestry_needs_no_pull_request_lookup(self):
        self.add_parent()
        self.add_child(70)

        self.assertEqual(self.close(str(PARENT), "--yes"), 0, self.stderr)

        self.assertEqual(self.github.pull_lookups, [])
        [comment] = self.github.comments(PARENT)
        self.assertNotIn("PR #", comment)

    def test_a_child_whose_pull_request_was_not_merged_is_refused(self):
        for pull in (
            CommitPull(12, sha("test-merge-12"), state="closed"),
            CommitPull(12, sha("test-merge-12"), state="open"),
            CommitPull(12, sha("merge-12"), base="release"),
        ):
            with self.subTest(pull=pull):
                self.github = FakeGitHub()
                self.add_parent()
                self.add_child(70)
                self.merge_through_pull_requests(sha("verified-70-v1"), pull)

                self.assertEqual(self.close(str(PARENT), "--yes"), 1)

                self.assertIn(
                    f"#70 might not be merged\n    ↳ verified head {sha('verified-70-v1')[:7]} is neither on main",
                    self.stderr,
                )
                self.assertEqual(self.github.pull_lookups, [("main", sha("verified-70-v1"))])
                self.assert_nothing_written(PARENT, 70)

    def test_a_merged_pull_request_into_the_base_branch_counts_among_others(self):
        self.add_parent()
        self.add_child(70)
        self.merge_through_pull_requests(
            sha("verified-70-v1"),
            CommitPull(11, sha("test-merge-11"), state="closed"),
            CommitPull(12, sha("merge-12"), base="release"),
            CommitPull(13, sha("merge-13")),
        )

        self.assertEqual(self.close(str(PARENT), "--yes"), 0, self.stderr)

        [comment] = self.github.comments(PARENT)
        self.assertIn("#70 Issue 70, merged by PR #13", comment)

    def test_every_evidence_format_works_through_a_merged_pull_request(self):
        self.add_parent()
        self.add_child(70, comments=[self.evidence(70, mode=STANDARD_RUN)])
        self.add_child(71, comments=[self.evidence(71, mode=REVIEWED_RUN)])
        legacy_head = sha("legacy-72")
        self.add_child(72, comments=[legacy_implementation_evidence(sha("base-72"), legacy_head)])
        for number, head in ((70, sha("verified-70-v1")), (71, sha("verified-71-v1")), (72, legacy_head)):
            self.merge_through_pull_requests(head, CommitPull(number + 100, sha(f"merge-{number}")))
        confirmer = ScriptedConfirmer()

        self.assertEqual(self.close(str(PARENT), "--yes", confirm=confirmer), 0, self.stderr)

        self.assertEqual(confirmer.questions, [])
        [comment] = self.github.comments(PARENT)
        for number in (70, 71, 72):
            self.assertIn(f"#{number} Issue {number}, merged by PR #{number + 100}", comment)

    def test_a_github_error_during_the_pull_request_lookup_writes_nothing(self):
        self.add_parent()
        self.add_child(70)
        self.add_child(71)
        self.github.on_branch[sha("verified-71-v1")] = False
        self.github.commit_pulls[sha("verified-71-v1")] = MacatiaError(
            "command failed (gh api repos/lmpaul/buyr/commits/x/pulls): HTTP 502"
        )

        self.assertEqual(self.close(str(PARENT), "--yes"), 1)

        self.assertIn("HTTP 502", self.stderr)
        self.assert_nothing_written(PARENT, 70, 71)

    def test_force_still_closes_a_child_merged_neither_way(self):
        self.add_parent()
        self.add_child(70)
        self.merge_through_pull_requests(
            sha("verified-70-v1"), CommitPull(12, sha("test-merge-12"), state="closed")
        )

        self.assertEqual(self.close("--force", str(PARENT), typed=ScriptedConfirmer(str(PARENT))), 0, self.stderr)

        self.assertIn("⚠️  #70 might not be merged", self.stdout)
        self.assertEqual(self.state(70), ("CLOSED", "COMPLETED"))
        [comment] = self.github.comments(PARENT)
        self.assertNotIn("PR #", comment)

    def test_the_latest_trusted_evidence_wins(self):
        self.add_parent()
        self.add_child(70, comments=[
            self.evidence(70, version="old", merged=True),
            self.evidence(70, mode=REVIEWED_RUN, version="new", merged=False),
        ])
        self.add_child(71, comments=[
            self.evidence(71, version="old", merged=False),
            self.evidence(71, version="new", merged=True),
        ])

        self.assertEqual(self.close(str(PARENT), "--yes"), 1)

        self.assertIn(f"#70 might not be merged\n    ↳ verified head {sha('verified-70-new')[:7]}", self.stderr)
        self.assertNotIn("#71", self.stderr)

    def test_untrusted_evidence_is_ignored(self):
        self.add_parent()
        untrusted = {**self.evidence(70, version="untrusted", merged=False), "author": {"login": "intruder"}}
        self.add_child(70, comments=[self.evidence(70), untrusted])

        self.assertEqual(self.close(str(PARENT), "--yes"), 0, self.stderr)

        self.assertEqual(self.github.compared, [("main", sha("verified-70-v1"))])

    def test_evidence_older_than_a_childs_reset_marker_is_ignored(self):
        self.add_parent()
        self.add_child(70)
        self.add_child(71, comments=[self.evidence(71), reset_marker()])

        self.assertEqual(self.close(str(PARENT), "--yes"), 1)

        self.assertIn("#71", self.stderr)
        self.assertIn("terminal", self.stderr)
        self.assertEqual(self.github.compared, [("main", sha("verified-70-v1"))])
        self.assert_nothing_written(PARENT, 70, 71)

    def test_evidence_after_a_reset_marker_or_before_an_untrusted_one_counts(self):
        for name, comments in (
            ("evidence after the reset marker", lambda: [reset_marker(), self.evidence(70)]),
            ("untrusted reset marker", lambda: [self.evidence(70), reset_marker(author="intruder")]),
        ):
            with self.subTest(name):
                self.github = FakeGitHub()
                self.add_parent()
                self.add_child(70, comments=comments())

                self.assertEqual(self.close(str(PARENT), "--yes"), 0, self.stderr)

                self.assertEqual(self.state(70), ("CLOSED", "COMPLETED"))

    def test_an_implemented_child_without_trusted_evidence_is_listed_apart(self):
        self.add_parent()
        self.add_child(70)
        untrusted = {**self.evidence(71), "author": {"login": "intruder"}}
        self.add_child(71, comments=[untrusted])
        confirmer = ScriptedConfirmer(True)

        self.assertEqual(self.close(str(PARENT), confirm=confirmer), 0, self.stderr)

        listing = self.stdout.split(NO_EVIDENCE, 1)
        self.assertEqual(len(listing), 2, self.stdout)
        self.assertNotIn("#71", listing[0])
        self.assertIn("#71 Issue 71", listing[1])
        self.assertEqual(self.github.compared, [("main", sha("verified-70-v1"))])
        self.assertEqual(self.state(71), ("CLOSED", "COMPLETED"))

    def test_yes_does_not_skip_the_confirmation_of_a_child_without_evidence(self):
        self.add_parent()
        self.add_child(70, comments=[])
        confirmer = ScriptedConfirmer(False)

        self.assertEqual(self.close(str(PARENT), "--yes", confirm=confirmer), 1)

        self.assertEqual(len(confirmer.questions), 1)
        self.assert_nothing_written(PARENT, 70)

    def test_a_child_without_evidence_without_a_terminal_is_refused_even_with_yes(self):
        self.add_parent()
        self.add_child(70, comments=[])

        self.assertEqual(self.close(str(PARENT), "--yes"), 1)

        self.assertIn("#70", self.stderr)
        self.assertIn("terminal", self.stderr)
        self.assert_nothing_written(PARENT, 70)

    def test_the_parent_comment_lists_children_without_evidence_apart(self):
        self.add_parent()
        self.add_child(70)
        self.add_child(71, comments=[])

        self.assertEqual(self.close(str(PARENT), "--yes", confirm=ScriptedConfirmer(True)), 0, self.stderr)

        [comment] = self.github.comments(PARENT)
        proven, unproven = comment.split("confirmed by a human without implementation evidence", 1)
        self.assertIn("#70", proven)
        self.assertNotIn("#71", proven)
        self.assertIn("#71", unproven)
        self.assertNotIn("#70", unproven)

    def test_the_command_line_lists_and_dispatches_close(self):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            self.assertEqual(cli.main(["--help"]), 0)
        self.assertIn("close [--yes | --force] [--config PATH] [ISSUE]", stdout.getvalue())
        with (
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit) as usage,
        ):
            cli.main(["close"])
        self.assertEqual(usage.exception.code, 2)

    def test_usage_errors_exit_2(self):
        self.assertEqual(self.close(), 2)
        self.assertEqual(self.close("not-a-number"), 2)
        self.assertEqual(self.close(str(PARENT), "--unknown"), 2)

    def add_failing_parent(self):
        """A parent not in human review, with a child that is not implemented and one not merged."""
        self.add_parent(labels=("ready-for-agent",))
        self.add_child(70, labels=("agent-working",))
        self.add_child(71, comments=[self.evidence(71, merged=False)])
        self.add_child(72)

    def test_force_warns_of_every_failure_then_closes_after_the_typed_parent_number(self):
        self.add_failing_parent()
        typed = ScriptedConfirmer(str(PARENT))
        confirmer = ScriptedConfirmer()

        code = self.close("--force", str(PARENT), confirm=confirmer, typed=typed)

        self.assertEqual(code, 0, self.stderr)
        self.assertEqual(confirmer.questions, [])
        self.assertEqual(len(typed.questions), 1)
        self.assertIn(str(PARENT), typed.questions[0])
        for failure in (
            f"#{PARENT} is not labelled human-review",
            "#70 is not implemented",
            "#71 might not be merged",
        ):
            self.assertIn(f"⚠️  {failure}", self.stdout)
        for number in (70, 71, 72, PARENT):
            self.assertEqual(self.state(number), ("CLOSED", "COMPLETED"))
        self.assertEqual(self.github.labels(70), {"agent-working"})
        self.assertEqual(self.github.labels(PARENT), {"ready-for-agent"})

    def test_force_closes_children_before_the_parent(self):
        self.add_failing_parent()
        closings = []
        self.github.after_close = lambda number, reason: closings.append((number, reason))

        self.assertEqual(self.close("--force", str(PARENT), typed=ScriptedConfirmer(str(PARENT))), 0, self.stderr)

        self.assertEqual([number for number, _reason in closings], [70, 71, 72, PARENT])

    def test_the_forced_parent_comment_says_so_and_lists_the_failed_checks(self):
        self.add_failing_parent()

        self.assertEqual(self.close("--force", str(PARENT), typed=ScriptedConfirmer(str(PARENT))), 0, self.stderr)

        [comment] = self.github.comments(PARENT)
        self.assertIn("forced", comment)
        self.assertIn(f"#{PARENT} is not labelled human-review", comment)
        self.assertIn("#70 is not implemented", comment)
        self.assertIn("#71 might not be merged", comment)
        for number in (70, 71, 72):
            self.assertIn(f"#{number} Issue {number}", comment)

    def test_a_forced_child_without_evidence_is_listed_apart_whatever_its_labels(self):
        self.add_parent()
        self.add_child(70)
        self.add_child(71, labels=("agent-working",), comments=[])

        self.assertEqual(self.close("--force", str(PARENT), typed=ScriptedConfirmer(str(PARENT))), 0, self.stderr)

        listing = self.stdout.split(NO_EVIDENCE, 1)
        self.assertEqual(len(listing), 2, self.stdout)
        self.assertNotIn("#71 Issue 71", listing[0])
        self.assertIn("#71 Issue 71", listing[1])
        [comment] = self.github.comments(PARENT)
        proven, unproven = comment.split("confirmed by a human without implementation evidence", 1)
        self.assertNotIn("#71", proven)
        self.assertIn("#71 Issue 71", unproven)

    def test_force_refuses_anything_but_the_parent_number(self):
        for answer in ("", "y", "yes", "70", f"{PARENT}0", EOFError()):
            with self.subTest(answer=answer):
                self.github = FakeGitHub()
                self.add_failing_parent()

                code = self.close("--force", str(PARENT), typed=ScriptedConfirmer(answer))

                self.assertNotEqual(code, 0)
                self.assertIn("Nothing closed", self.stderr)
                self.assert_nothing_written(PARENT, 70, 71, 72)

    def test_force_accepts_the_parent_number_with_surrounding_spaces(self):
        self.add_failing_parent()

        self.assertEqual(self.close("--force", str(PARENT), typed=ScriptedConfirmer(f" {PARENT}\n")), 0, self.stderr)

        self.assertEqual(self.state(PARENT), ("CLOSED", "COMPLETED"))

    def test_ctrl_c_at_the_typed_confirmation_exits_130_and_writes_nothing(self):
        self.add_failing_parent()

        code = self.close("--force", str(PARENT), typed=ScriptedConfirmer(KeyboardInterrupt()))

        self.assertEqual(code, 130)
        self.assert_nothing_written(PARENT, 70, 71, 72)

    def test_force_without_a_terminal_is_refused(self):
        self.add_failing_parent()

        self.assertEqual(self.close("--force", str(PARENT)), 1)

        self.assertIn("--force", self.stderr)
        self.assertIn("terminal", self.stderr)
        self.assert_nothing_written(PARENT, 70, 71, 72)

    def test_force_with_yes_is_a_usage_error(self):
        self.add_failing_parent()

        code = self.close("--force", "--yes", str(PARENT), typed=ScriptedConfirmer(str(PARENT)))

        self.assertEqual(code, 2)
        self.assert_nothing_written(PARENT, 70, 71, 72)

    def test_force_on_a_sub_issue_closes_only_that_issue(self):
        self.add_parent()
        self.add_child(70)

        self.assertEqual(self.close("--force", "70", typed=ScriptedConfirmer("70")), 0, self.stderr)

        self.assertIn(f"⚠️  #70 is a sub-issue of #{PARENT}", self.stdout)
        self.assertEqual(self.state(70), ("CLOSED", "COMPLETED"))
        self.assertEqual(self.state(PARENT), ("OPEN", None))
        [comment] = self.closure_comments(70)
        self.assertIn("forced", comment)
        self.assertIn(f"#70 is a sub-issue of #{PARENT}", comment)
        self.assertIn("sub-issue alone", comment)
        self.assertEqual(self.github.comments(PARENT), [])

    def test_force_closes_a_failing_standalone_issue_after_the_typed_number(self):
        self.add_standalone(80, labels=("agent-working",), comments=[self.evidence(80, merged=False)])
        confirmer = ScriptedConfirmer()
        typed = ScriptedConfirmer("80")

        code = self.close("--force", "80", confirm=confirmer, typed=typed)

        self.assertEqual(code, 0, self.stderr)
        self.assertEqual(confirmer.questions, [])
        self.assertEqual(len(typed.questions), 1)
        self.assertIn("⚠️  #80 is not implemented", self.stdout)
        self.assertIn("⚠️  #80 might not be merged", self.stdout)
        self.assertEqual(self.state(80), ("CLOSED", "COMPLETED"))
        [comment] = self.closure_comments(80)
        self.assertIn("forced", comment)
        self.assertIn("#80 is not implemented", comment)

    def test_force_refuses_a_standalone_issue_without_the_typed_number(self):
        self.add_standalone(80, labels=("agent-working",))

        self.assertEqual(self.close("--force", "80", typed=ScriptedConfirmer("y")), 1)

        self.assertIn("Nothing closed", self.stderr)
        self.assertEqual(self.state(80), ("OPEN", None))
        self.assertEqual(self.closure_comments(80), [])

    def test_force_still_refuses_a_nonexistent_issue(self):
        self.assertEqual(self.close("--force", "404", typed=ScriptedConfirmer("404")), 1)

        self.assertIn("#404", self.stderr)

    def test_force_still_reports_a_closed_parent_as_already_closed(self):
        self.add_parent(state="closed")
        self.add_child(70, labels=("agent-working",))
        typed = ScriptedConfirmer()

        self.assertEqual(self.close("--force", str(PARENT), typed=typed), 0)

        self.assertIn("already closed", self.stdout)
        self.assertEqual(typed.questions, [])
        self.assertEqual(self.state(70), ("OPEN", None))
        self.assertEqual(self.github.comments(PARENT), [])

    def test_a_forced_rerun_is_suggested_with_force(self):
        self.add_failing_parent()
        self.github.close_error = {71: MacatiaError("command failed (gh issue close 71): HTTP 502")}

        self.assertEqual(self.close("--force", str(PARENT), typed=ScriptedConfirmer(str(PARENT))), 1)

        self.assertIn(f"macatia close --force {PARENT}", self.stderr)


    # Without ISSUE: the closable run target picker.

    def add_closable_and_refused_run_targets(self):
        """A closable parent #69 and standalone #80, among run targets and issues that are not."""
        self.add_parent()
        self.add_child(70)
        self.add_standalone(80)
        # Refused: not in human review, unmerged, untrusted, and not implemented.
        self.github.add_issue(90, labels=("ready-for-agent",))
        self.github.add_issue(91, parent=90, labels=("implemented",), comments=[self.evidence(91)])
        self.add_standalone(81, comments=[self.evidence(81, merged=False)])
        self.add_standalone(82, author="stranger")
        self.github.add_issue(83, labels=("ready-for-agent",))

    def test_without_issue_the_picker_offers_only_the_closable_run_targets(self):
        self.add_closable_and_refused_run_targets()
        picker = ScriptedPicker(80)

        code = self.close("--yes", choose=picker)

        self.assertEqual(code, 0, self.stderr)
        self.assertEqual(picker.offered, [[
            "#69  Issue 69  (parent · 1 open children)",
            "#80  Issue 80  (standalone)",
        ]])

    def test_the_picked_run_target_closes_as_if_its_number_had_been_passed(self):
        self.add_closable_and_refused_run_targets()
        confirmer = ScriptedConfirmer(True)

        code = self.close(choose=ScriptedPicker(PARENT), confirm=confirmer)

        self.assertEqual(code, 0, self.stderr)
        self.assertEqual(confirmer.questions, ["Close these 2 issues?"])
        for number in (70, PARENT):
            self.assertEqual(self.state(number), ("CLOSED", "COMPLETED"))
        self.assertEqual(self.state(80), ("OPEN", None))

    def test_a_parent_whose_children_are_all_closed_is_closable(self):
        self.add_parent()
        self.add_child(70, state="closed")

        self.assertEqual(self.close("--yes", choose=(picker := ScriptedPicker(PARENT))), 0)

        self.assertEqual(picker.offered, [["#69  Issue 69  (parent · 0 open children)"]])

    def test_a_parent_with_a_child_without_evidence_is_closable_after_the_confirmation(self):
        self.add_parent()
        self.add_child(70, comments=[])
        confirmer = ScriptedConfirmer(True)

        code = self.close("--yes", choose=ScriptedPicker(PARENT), confirm=confirmer)

        self.assertEqual(code, 0, self.stderr)
        self.assertEqual(len(confirmer.questions), 1)
        self.assertEqual(self.state(70), ("CLOSED", "COMPLETED"))

    def test_without_a_closable_run_target_close_says_so_without_the_picker(self):
        self.add_failing_parent()
        picker = ScriptedPicker(PARENT)

        code = self.close(choose=picker)

        self.assertEqual(code, 0, self.stderr)
        self.assertEqual(picker.offered, [])
        self.assertIn("No run target in", self.stdout)
        self.assertIn("is ready to close", self.stdout)
        self.assert_nothing_written(70, 71, 72)

    def test_the_picker_preselects_the_run_branch_issue_when_it_is_listed(self):
        self.add_closable_and_refused_run_targets()
        for branch, preselected in (
            ("macatia/issue-80", 80),
            ("macatia/issue-8", None),
            ("macatia/issue-81", None),
            ("main", None),
            (None, None),
        ):
            with self.subTest(branch=branch):
                picker = ScriptedPicker(KeyboardInterrupt())
                self.close(choose=picker, branch=branch)
                self.assertEqual(picker.preselected, [preselected])

    def test_ctrl_c_in_the_picker_cancels_and_writes_nothing(self):
        self.add_parent()
        self.add_child(70)

        code = self.close(choose=ScriptedPicker(KeyboardInterrupt()))

        self.assertEqual(code, 130)
        self.assertIn("Cancelled. Nothing closed.", self.stderr)
        self.assert_nothing_written(70, PARENT)

    def test_a_github_error_while_listing_exits_1_and_writes_nothing(self):
        self.add_parent()
        self.add_child(70)
        self.github.open_issues_error = MacatiaError("command failed (gh api): HTTP 502")
        picker = ScriptedPicker(PARENT)

        self.assertEqual(self.close(choose=picker), 1)

        self.assertIn("HTTP 502", self.stderr)
        self.assertEqual(picker.offered, [])
        self.assert_nothing_written(70, PARENT)

    def test_a_number_outside_the_closable_run_targets_is_refused(self):
        self.add_closable_and_refused_run_targets()

        self.assertEqual(self.close("--yes", choose=ScriptedPicker(81)), 1)

        self.assertIn("#81 is not one of the closable run targets", self.stderr)
        self.assertEqual(self.state(81), ("OPEN", None))

    def test_a_rerun_after_a_failure_names_the_picked_run_target(self):
        self.add_parent()
        self.add_child(70)
        self.add_child(71)
        self.github.close_error = {71: MacatiaError("command failed (gh issue close 71): HTTP 502")}

        shutil.copyfile(self.root / "macatia.toml", self.root / "other.toml")

        self.assertEqual(self.close("--yes", "--config", "other.toml", choose=ScriptedPicker(PARENT)), 1)

        self.assertIn(f"macatia close --config other.toml {PARENT}", self.stderr)

    def test_without_issue_or_the_picker_close_asks_for_the_issue_before_reading_github(self):
        self.assertEqual(self.close("--yes"), 2)

        self.assertIn("pass the issue to close", self.stderr)
        self.assertEqual(self.opened, 0)

    def test_force_without_issue_is_a_usage_error_even_with_the_picker(self):
        self.add_failing_parent()
        picker = ScriptedPicker(PARENT)

        code = self.close("--force", choose=picker, typed=ScriptedConfirmer(str(PARENT)))

        self.assertEqual(code, 2)
        self.assertIn("--force needs the issue to close", self.stderr)
        self.assertEqual(picker.offered, [])
        self.assertEqual(self.opened, 0)

    def test_an_explicit_issue_never_opens_the_picker(self):
        self.add_closable_and_refused_run_targets()
        picker = ScriptedPicker(80)

        self.assertEqual(self.close("--yes", str(PARENT), choose=picker), 0, self.stderr)

        self.assertEqual(picker.offered, [])

    def test_a_terminal_sees_the_listing_in_progress(self):
        self.add_parent()
        self.add_child(70)
        terminal = TerminalOutput()
        with contextlib.redirect_stdout(terminal), contextlib.redirect_stderr(io.StringIO()):
            close.run(
                ["--yes"],
                github=lambda _root, _repository: self.github,
                choose_run_target=ScriptedPicker(PARENT),
                branch=lambda _root: None,
                repository_root=self.root,
            )
        self.assertIn("Reading the closable run targets", terminal.getvalue())

    def test_the_current_branch_is_read_from_git_and_is_none_outside_a_checkout(self):
        self.assertIsNone(close.current_branch(self.root))


class CloseCommandLineTests(unittest.TestCase):
    """`macatia close` picks its run target with the arrow keys only in a terminal."""

    def picker_passed(self, *, stdin_tty, stdout_tty):
        with (
            mock.patch.object(sys.stdin, "isatty", return_value=stdin_tty),
            mock.patch.object(sys.stdout, "isatty", return_value=stdout_tty),
            mock.patch.object(close, "run", return_value=0) as run,
            mock.patch.object(sys, "dont_write_bytecode", sys.dont_write_bytecode),
        ):
            self.assertEqual(cli.main(["close"]), 0)
        return run.call_args.kwargs["choose_run_target"]

    def test_both_terminals_get_the_arrow_key_picker(self):
        self.assertIs(self.picker_passed(stdin_tty=True, stdout_tty=True), cli.close_target_with_arrows)

    def test_without_both_terminals_there_is_no_picker(self):
        for stdin_tty, stdout_tty in ((False, True), (True, False), (False, False)):
            with self.subTest(stdin_tty=stdin_tty, stdout_tty=stdout_tty):
                self.assertIsNone(self.picker_passed(stdin_tty=stdin_tty, stdout_tty=stdout_tty))

    def test_the_picker_offers_the_entries_and_returns_the_picked_number(self):
        targets = [
            close.ClosableRunTarget(12, "Add a cart", 3),
            close.ClosableRunTarget(20, "Fix login", None),
        ]
        for preselected, default in ((None, "#12  Add a cart  (parent · 3 open children)"),
                                     (20, "#20  Fix login  (standalone)")):
            with (
                self.subTest(preselected=preselected),
                mock.patch.object(
                    check, "arrow_select", return_value="#20  Fix login  (standalone)"
                ) as select,
            ):
                self.assertEqual(cli.close_target_with_arrows(targets, preselected), 20)
                select.assert_called_once_with(
                    "Which run target should Macatia close?",
                    [("#12  Add a cart  (parent · 3 open children)", ""),
                     ("#20  Fix login  (standalone)", "")],
                    default,
                )


if __name__ == "__main__":
    unittest.main()
