"""Reviewer dispatch: what is skipped, what a verdict must look like, and the re-check before posting."""

import io
import json
import pathlib
import re
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from scripts import common, dispatch_card, github, harness, identity, review  # noqa: E402
from scripts.common import LaneError  # noqa: E402
from tests.helpers import REQUIRED, TempState, git, origin_and_clone, pull  # noqa: E402
from tests.helpers import review as a_review  # noqa: E402


class SkipTests(unittest.TestCase):
    def reason(self, p, running=None):
        return review.skip_reason(p, REQUIRED, running or {}, "lunate-reviewer")

    def test_a_green_unreviewed_pull_request_is_due(self) -> None:
        self.assertIsNone(self.reason(pull(1, 9)))

    def test_merged_or_closed_pull_requests_are_never_reviewed(self) -> None:
        self.assertEqual(self.reason(pull(1, 9, state="MERGED")), "is merged")
        self.assertEqual(self.reason(pull(1, 9, state="CLOSED")), "is closed")

    def test_drafts_and_running_workers_wait(self) -> None:
        self.assertEqual(self.reason(pull(1, 9, draft=True)), "is a draft")
        self.assertIn("worker on #9 is still running", self.reason(pull(1, 9), {9: frozenset()}))

    def test_checks_that_are_not_green_wait(self) -> None:
        self.assertIn("pending", self.reason(pull(1, 9, checks=[("ci-ok", "IN_PROGRESS", "")])))
        self.assertIn("failing", self.reason(pull(1, 9, checks=[("ci-ok", "COMPLETED", "FAILURE")])))
        self.assertIn("pending", self.reason(pull(1, 9, checks=[])))

    def test_a_head_already_reviewed_is_skipped_but_a_new_head_is_due(self) -> None:
        self.assertIn("already reviewed", self.reason(pull(1, 9, reviews=[a_review("APPROVED")])))
        self.assertIsNone(self.reason(pull(1, 9, head="h2", reviews=[a_review("CHANGES_REQUESTED", commit="h1")])))

    def test_a_pull_request_whose_card_is_parked_is_not_reviewed(self) -> None:
        """#856: card #850 parked at 18:40 — it waits on a person, not on a review."""
        p = pull(856, 850, files=("src/a.cs",))
        self.assertEqual(review.skip_reason(p, REQUIRED, {}, "lunate-reviewer", [p], parked=frozenset({850})),
                         "its card #850 is parked")
        self.assertIsNone(review.skip_reason(p, REQUIRED, {}, "lunate-reviewer", [p], parked=frozenset()))

    def test_847_and_848_are_not_held_behind_843_while_it_is_parked_or_a_draft(self) -> None:
        """2026-11-14 07:25: #847 and #848 were skipped every run behind #843 (card #831, parked) on ci-pipeline."""
        p843 = pull(843, 831, files=("openspec/changes/archive/2026-11-14-ci-fast-pr-gate/specs/ci-pipeline/spec.md",
                                     "openspec/specs/ci-pipeline/spec.md", ".github/workflows/ci.yml"))
        p847 = pull(847, 805, files=("openspec/changes/archive/2026-11-14-pre-ready-gate/specs/ci-pipeline/spec.md",
                                     "openspec/specs/ci-pipeline/spec.md"))
        p848 = pull(848, 809, files=("openspec/changes/archive/2026-11-14-specs-name-current-docs-paths/specs/"
                                     "ci-pipeline/spec.md", "openspec/specs/ci-pipeline/spec.md",
                                     "openspec/specs/tui/spec.md"))
        others = [p843, p847, p848]
        # parked: neither waits on it — but #848 still waits on #847, which is ready, unparked and older
        self.assertIsNone(review.skip_reason(p847, REQUIRED, {}, "lunate-reviewer", others, parked=frozenset({831})))
        self.assertIn("older #847 also changes the OpenSpec capability ci-pipeline",
                      review.skip_reason(p848, REQUIRED, {}, "lunate-reviewer", others, parked=frozenset({831})))
        # #847 parked as well: #848 is due
        self.assertIsNone(review.skip_reason(p848, REQUIRED, {}, "lunate-reviewer", others,
                                             parked=frozenset({831, 805})))
        # a draft #843 holds nothing back either
        drafts = [pull(843, 831, files=p843.files, draft=True), p847]
        self.assertIsNone(review.skip_reason(p847, REQUIRED, {}, "lunate-reviewer", drafts))
        # ready and unparked, #843 lands first, as before
        self.assertIn("older #843 also changes the OpenSpec capability ci-pipeline",
                      review.skip_reason(p847, REQUIRED, {}, "lunate-reviewer", others))

    def test_the_review_run_reads_the_parked_cards_for_the_overlap(self) -> None:
        state = TempState()
        self.addCleanup(state.close)
        p843 = pull(843, 831, files=("openspec/specs/ci-pipeline/spec.md",))
        p847 = pull(847, 805, files=("openspec/specs/ci-pipeline/spec.md",))
        with mock.patch.object(review.github, "required_checks", return_value=REQUIRED), \
                mock.patch.object(review.github, "open_pulls", return_value=[p843, p847]), \
                mock.patch.object(review.github, "pull", side_effect=lambda cfg, n: {843: p843, 847: p847}[n]), \
                mock.patch.object(review.harness, "running_workers", return_value={}), \
                mock.patch.object(review.harness, "parked_cards", return_value=frozenset({831})), \
                mock.patch("sys.stdout", new=io.StringIO()):
            self.assertEqual([p.number for p in review.due(state.cfg)], [847], "a parked card's #843 is not reviewed")
            review.harness.parked_cards.return_value = frozenset()
            self.assertEqual([p.number for p in review.due(state.cfg)], [843])

    def test_an_older_open_pull_request_on_the_same_capability_holds_a_newer_one_back(self) -> None:
        older = pull(4, 8, author="someone", files=("openspec/specs/agent-loop/spec.md",))
        newer = pull(6, 9, files=("openspec/changes/x/specs/agent-loop/spec.md", "src/A.cs"))
        reason = review.skip_reason(newer, REQUIRED, {}, "lunate-reviewer", [older, newer])
        self.assertIn("older #4", reason)
        self.assertIn("agent-loop", reason)
        self.assertIsNone(review.skip_reason(older, REQUIRED, {}, "lunate-reviewer", [older, newer]))
        unrelated = pull(7, 10, files=("openspec/specs/print-mode/spec.md",))
        self.assertIsNone(review.skip_reason(unrelated, REQUIRED, {}, "lunate-reviewer", [older, newer, unrelated]))

    def test_a_conflicting_pull_request_is_not_reviewed(self) -> None:
        self.assertIn("conflicts with the base branch", self.reason(pull(1, 9, mergeable="CONFLICTING")))

    def test_a_pull_request_with_no_card_is_not_reviewed(self) -> None:
        self.assertIn("no card", self.reason(pull(1, None)))


class VerdictTests(unittest.TestCase):
    def setUp(self) -> None:
        self.state = TempState()
        self.path = self.state.root / "verdict.json"

    def tearDown(self) -> None:
        self.state.close()

    def test_a_missing_verdict_is_never_a_pass(self) -> None:
        with self.assertRaises(review.ReviewError):
            review.read_verdict(self.path)

    def test_a_malformed_verdict_is_never_a_pass(self) -> None:
        for text in ("{", json.dumps({"event": "COMMENT", "body": "x"}), json.dumps({"event": "APPROVE"}),
                     json.dumps({"event": "APPROVE", "body": "  "}), json.dumps(["APPROVE"])):
            with self.subTest(text=text):
                self.path.write_text(text)
                with self.assertRaises(review.ReviewError):
                    review.read_verdict(self.path)

    def test_a_well_formed_verdict_is_read(self) -> None:
        self.path.write_text(json.dumps({"event": "REQUEST_CHANGES", "body": "1. not met — x.cs:3", "written_by": "scripts/verdict.py"}))
        self.assertEqual(review.read_verdict(self.path), ("REQUEST_CHANGES", "1. not met — x.cs:3"))


class PostTests(unittest.TestCase):
    def setUp(self) -> None:
        self.state = TempState()
        self.reviewed = pull(5, 9, head="h1")
        self.patches = [mock.patch.object(common, "rest"), mock.patch("sys.stdout", new=io.StringIO()),
                        mock.patch.object(identity, "installation_token", return_value="ghs_reviewer")]
        self.rest, _, self.mint = [patch.start() for patch in self.patches]
        self.author = "lunate-reviewer[bot]"
        self.rest.side_effect = lambda token, method, path, payload=None: (
            {"id": 31, "user": {"login": self.author}} if method == "POST" else
            {"id": 31, "user": {"login": self.author}} if path.endswith("/reviews/31") else {})

    def tearDown(self) -> None:
        for patch in reversed(self.patches):
            patch.stop()
        self.state.close()

    def test_a_pull_request_merged_during_the_review_gets_no_review(self) -> None:
        with mock.patch.object(github, "pull", return_value=pull(5, 9, state="MERGED")):
            self.assertFalse(review.post(self.state.cfg, self.reviewed, "APPROVE", "ok", "p/model-x"))
        self.rest.assert_not_called()
        self.mint.assert_not_called()

    def test_a_pull_request_that_moved_during_the_review_gets_no_review(self) -> None:
        with mock.patch.object(github, "pull", return_value=pull(5, 9, head="h2")):
            self.assertFalse(review.post(self.state.cfg, self.reviewed, "APPROVE", "ok", "p/model-x"))
        self.rest.assert_not_called()

    def test_the_verdict_is_posted_as_a_real_review_pinned_to_the_reviewed_head(self) -> None:
        with mock.patch.object(github, "pull", return_value=pull(5, 9, head="h1")):
            self.assertTrue(review.post(self.state.cfg, self.reviewed, "REQUEST_CHANGES", "fix x", "p/model-x"))
        self.mint.assert_called_once_with("reviewer")
        token, method, path, payload = self.rest.call_args_list[0].args
        self.assertEqual((token, method, path), ("ghs_reviewer", "POST", "/repos/lunate-agent/lunate/pulls/5/reviews"))
        self.assertEqual(self.rest.call_args_list[1].args[1:3], ("GET", "/repos/lunate-agent/lunate/pulls/5/reviews/31"))
        self.assertEqual((payload["commit_id"], payload["event"]), ("h1", "REQUEST_CHANGES"))
        self.assertTrue(payload["body"].startswith("fix x"))
        self.assertTrue(payload["body"].endswith("Reviewed at `h1` on `p/model-x`."), "the review names its model")

    def test_a_review_that_reads_back_under_another_author_fails_the_run(self) -> None:
        self.author = "lunate-worker[bot]"
        with mock.patch.object(github, "pull", return_value=pull(5, 9, head="h1")):
            with self.assertRaises(review.ReviewError) as caught:
                review.post(self.state.cfg, self.reviewed, "APPROVE", "ok", "p/model-x")
        self.assertIn("authored by 'lunate-worker'", str(caught.exception))

    def test_a_review_with_no_id_to_read_back_fails_the_run(self) -> None:
        self.rest.side_effect = lambda *a, **k: {}
        with mock.patch.object(github, "pull", return_value=pull(5, 9, head="h1")):
            with self.assertRaises(review.ReviewError):
                review.post(self.state.cfg, self.reviewed, "APPROVE", "ok", "p/model-x")

    def test_a_wrong_author_makes_the_job_exit_non_zero(self) -> None:
        self.author = "someone"
        with mock.patch.object(review, "due", return_value=[self.reviewed]), \
                mock.patch.object(review, "run_review", return_value=("APPROVE", "ok", "p/model-x")), \
                mock.patch.object(github, "pull", return_value=pull(5, 9, head="h1")), \
                mock.patch.object(sys, "argv", ["r"]):
            self.assertEqual(review.main(), 1)

    def test_an_unreadable_state_before_posting_posts_nothing(self) -> None:
        with mock.patch.object(github, "pull", side_effect=common.GhError("#5 could not be read")):
            with self.assertRaises(common.GhError):
                review.post(self.state.cfg, self.reviewed, "APPROVE", "ok", "p/model-x")
        self.rest.assert_not_called()

    def test_a_reviewer_that_cannot_mint_is_a_named_failure(self) -> None:
        self.mint.side_effect = identity.IdentityError("the token exchange was refused (401)")
        with mock.patch.object(github, "pull", return_value=pull(5, 9, head="h1")):
            with self.assertRaises(review.ReviewError):
                review.post(self.state.cfg, self.reviewed, "APPROVE", "ok", "p/model-x")


class TickTests(unittest.TestCase):
    def setUp(self) -> None:
        self.state = TempState()
        self.patches = [
            mock.patch.object(github, "required_checks", return_value=REQUIRED),
            mock.patch.object(harness, "running_workers", return_value={}),
            mock.patch.object(github, "open_pulls", return_value=[pull(5, 9), pull(6, 10), pull(7, 11, author="x")]),
            mock.patch.object(github, "pull", side_effect=lambda cfg, n: pull(n, n + 4)),
            mock.patch("sys.stdout", new=io.StringIO()),
        ]
        for patch in self.patches:
            patch.start()

    def tearDown(self) -> None:
        for patch in reversed(self.patches):
            patch.stop()
        self.state.close()

    def test_one_failed_review_does_not_stop_the_next_but_the_run_fails(self) -> None:
        posted = []

        def run_review(cfg, p):
            if p.number == 5:
                raise review.ReviewError("the reviewer wrote no verdict")
            return "APPROVE", "ok", "p/model-x"

        with mock.patch.object(review, "run_review", side_effect=run_review), \
                mock.patch.object(review, "post", side_effect=lambda cfg, p, e, b, m: posted.append(p.number) or True):
            self.assertEqual(review.main(), 1)
        self.assertEqual(posted, [6])
        log = (self.state.cfg.state / "logs" / "review.log").read_text()
        self.assertIn("#5 FAILED — the reviewer wrote no verdict", log)

    def test_a_card_that_cannot_be_read_fails_that_review_only_and_is_logged_not_raised(self) -> None:
        """dispatch_card.CardError is a LaneError: it fails one review, the next still runs, run_job logs it."""
        posted = []

        def run_review(cfg, p):
            if p.number == 5:
                raise dispatch_card.CardError("issue #9 is CLOSED, not open — nothing to dispatch")
            return "APPROVE", "ok", "p/model-x"

        with mock.patch.object(review, "run_review", side_effect=run_review), \
                mock.patch.object(review, "post", side_effect=lambda cfg, p, e, b, m: posted.append(p.number) or True), \
                mock.patch.object(sys, "argv", ["r"]):
            self.assertEqual(review.main(), 1)
        self.assertEqual(posted, [6])
        log = (self.state.cfg.state / "logs" / "review.log").read_text()
        self.assertIn("#5 FAILED — issue #9 is CLOSED", log)
        self.assertIn("review: FAILED — no review was posted for #5", log)

    def test_unreadable_required_checks_review_nothing(self) -> None:
        github.required_checks.side_effect = common.GhError("no required status checks found")
        with mock.patch.object(review, "run_review") as run_review:
            self.assertEqual(review.main(), 1)
        run_review.assert_not_called()

    def test_only_the_worker_identitys_pull_requests_are_considered(self) -> None:
        with mock.patch.object(review, "run_review", return_value=("APPROVE", "ok", "p/model-x")) as run_review, \
                mock.patch.object(review, "post", return_value=True):
            review.main()
        self.assertEqual([c.args[1].number for c in run_review.call_args_list], [5, 6])

    def test_a_dry_run_reviews_nothing(self) -> None:
        with mock.patch.object(review, "run_review") as run_review, mock.patch.object(sys, "argv", ["r", "--dry-run"]):
            self.assertEqual(review.main(), 0)
        run_review.assert_not_called()


class ModelTests(unittest.TestCase):
    """#15: the full model for code, tests, specs and CI; the light one for docs-only."""

    CFG = common.load_config()

    def model(self, files):
        return review.reviewer_model(self.CFG, pull(1, 9, files=files))

    def test_code_tests_specs_and_ci_get_the_full_model(self) -> None:
        for path in ("src/Lunate/Loop.cs", "tests/LoopTests.cs", "openspec/specs/agent-loop/spec.md",
                     ".github/workflows/ci.yml"):
            with self.subTest(path=path):
                self.assertEqual(self.model(("docs/guide.md", path)), "opencode-go/gpt-6-luna")

    def test_docs_only_gets_the_light_model(self) -> None:
        self.assertEqual(self.model(("docs/guide.md", "README.md", "changes/812.md")), "opencode-go/glm-5.3-flash")

    def test_an_unread_or_empty_file_list_gets_the_full_model(self) -> None:
        self.assertEqual(self.model(None), "opencode-go/gpt-6-luna")
        self.assertEqual(self.model(()), "opencode-go/gpt-6-luna")

    def test_a_lookalike_path_is_not_code(self) -> None:
        self.assertEqual(self.model(("docs/src/x.md", "srcs.md")), "opencode-go/glm-5.3-flash")


class BriefTests(unittest.TestCase):
    def test_the_neighbours_name_other_open_pull_requests_on_the_same_capabilities(self) -> None:
        mine = pull(6, 9, files=("openspec/changes/x/specs/agent-loop/spec.md",))
        other = pull(4, 8, title="Loop rewrite", files=("openspec/specs/agent-loop/spec.md", "src/B.cs"))
        text = review.spec_neighbours(mine, [mine, other, pull(5, 7, files=("docs/a.md",))])
        self.assertIn("This pull request changes: agent-loop.", text)
        self.assertIn('#4 "Loop rewrite" also changes agent-loop: `openspec/specs/agent-loop/spec.md`', text)
        self.assertNotIn("#5", text)
        self.assertIn("No other open pull request", review.spec_neighbours(mine, [mine]))
        self.assertIn("changes no OpenSpec capability", review.spec_neighbours(pull(5, 7), []))

    def test_the_review_brief_carries_the_spec_comparison_the_neighbours_and_the_intent_decisions(self) -> None:
        text = common.render("review-brief.md", PR="6", REPO="o/r", TITLE="t", HEAD="abc", WORKTREE="/w",
                             BASE="main", DIFF_FILE="/d", FRAGMENT_CHECK="f", BODY_FILE="/b", VERDICT_CMD="/c", CARD="9", CARD_DECISIONS="",
                             SPEC_NEIGHBOURS="NEIGHBOURS-HERE", ARCHIVE_CHURN="CHURN-HERE", WORKER_REPORT="REPORT-HERE", BODY="b",
                             SCOPE="SCOPE-HERE",
                             DECISIONS="## Decisions this card waited on (verbatim)\n\nDecision: DECIDED-HERE\n")
        self.assertIn("git show origin/main:openspec/specs/<capability>/spec.md", text)
        self.assertLess(text.index("Decision: DECIDED-HERE"), text.index("## The issue (#9)"))
        self.assertIn("NEIGHBOURS-HERE", text)
        self.assertIn("REPORT-HERE", text)
        self.assertIn("**Intent decisions**", text)
        self.assertIn("CHURN-HERE", text)
        self.assertLess(text.index("NEIGHBOURS-HERE"), text.index("CHURN-HERE"))
        # lunate-lane#123: an archive is made once and never reverted; fixes after it in a later round are fine
        self.assertNotIn("reverting the archive commit", text)
        self.assertIn("Reverting an archive commit is a lifecycle violation", text)
        self.assertIn("fix commits on top of the archive in a later rework round are fine", text)
        verdict = text[text.index("## Your verdict"):]
        self.assertIn("a reverted archive", verdict)
        self.assertIn("an archive that is not the last commit of the round that\n  made it", verdict)
        self.assertIn("never by reverting the archive: the worker\n   stops with NEEDS-PERSON", text)


class ErrorTypeTests(unittest.TestCase):
    def test_review_errors_are_lane_errors(self) -> None:
        self.assertTrue(issubclass(review.ReviewError, LaneError))

    def test_every_error_the_lane_catches_is_a_lane_error(self) -> None:
        from scripts import open_pr

        for error in (dispatch_card.CardError, open_pr.OpenPrError, identity.IdentityError):
            with self.subTest(error=error.__name__):
                self.assertTrue(issubclass(error, LaneError))


class ArchiveChurnTests(unittest.TestCase):
    """lunate-lane#123: #1175 and #1206 reverted and re-archived their OpenSpec change every rework round."""

    ARCHIVED = "openspec/changes/archive/{date}-{change}/{name}"

    def archive(self, sha, change, date="2026-12-20", status="A"):
        return (sha, [(status, self.ARCHIVED.format(date=date, change=change, name=name))
                      for name in ("proposal.md", "tasks.md", "specs/agent-loop/spec.md")])

    def test_one_archive_commit_gets_no_note(self) -> None:
        self.assertEqual(review.archive_churn([self.archive("aaa1111", "loop-retry")]), "")

    def test_an_archive_reverted_and_made_again_is_noted_with_both_commits(self) -> None:
        commits = [self.archive("ccc3333", "loop-retry", date="2026-12-21"),  # newest first, as git log gives them
                   self.archive("bbb2222", "loop-retry", status="D"),  # the revert
                   ("abc0000", [("M", "src/Loop.cs")]),
                   self.archive("aaa1111", "loop-retry")]
        note = review.archive_churn(commits)
        self.assertIn("**Archive churn**", note)
        self.assertIn("- `loop-retry`: archived in `aaa1111`, `ccc3333`", note)
        self.assertNotIn("bbb2222", note)
        self.assertIn("**Non-blocking**", note)

    def test_two_changes_archived_once_each_get_no_note(self) -> None:
        self.assertEqual(review.archive_churn([self.archive("bbb2222", "docs-paths"),
                                               self.archive("aaa1111", "loop-retry")]), "")

    def test_no_archive_gets_no_note(self) -> None:
        self.assertEqual(review.archive_churn([]), "")
        self.assertEqual(review.archive_churn([("abc0000", [("A", "openspec/changes/loop-retry/proposal.md")])]), "")

    def test_the_log_parses_into_commits(self) -> None:
        log = ("\0ccc3333\n\nA\topenspec/changes/archive/2026-12-21-x/proposal.md\n"
               "\0bbb2222\n\nD\topenspec/changes/archive/2026-12-20-x/proposal.md\n\0abc0000\n")
        self.assertEqual(review.archive_commits(log), [
            ("ccc3333", [("A", "openspec/changes/archive/2026-12-21-x/proposal.md")]),
            ("bbb2222", [("D", "openspec/changes/archive/2026-12-20-x/proposal.md")]),
            ("abc0000", [])])
        self.assertEqual(review.archive_commits(""), [])


class ArchiveChurnBriefTests(unittest.TestCase):
    """The note reaches the rendered brief from the pull request's real history."""

    def setUp(self) -> None:
        self.state = TempState()
        self.addCleanup(self.state.close)
        self.cfg = self.state.cfg
        _, self.clone = origin_and_clone(self.state.root)
        out = mock.patch("sys.stdout", new=io.StringIO())
        out.start()
        self.addCleanup(out.stop)

    def commit(self, message: str) -> None:
        git(self.clone, "add", "-A")
        git(self.clone, "commit", "-q", "-m", message)

    def brief_for(self, *steps: str) -> str:
        change, archived = self.clone / "openspec/changes/loop-retry", self.clone / "openspec/changes/archive"
        git(self.clone, "checkout", "-q", "-b", "wt/9")
        change.mkdir(parents=True)
        (change / "proposal.md").write_text("why\n")
        self.commit("propose")
        for i, step in enumerate(steps):
            if step == "archive":
                (archived / f"2026-12-2{i}-loop-retry").parent.mkdir(parents=True, exist_ok=True)
                change.rename(archived / f"2026-12-2{i}-loop-retry")
                self.commit("archive")
            elif step == "revert":
                git(self.clone, "revert", "--no-edit", "HEAD")
        git(self.clone, "push", "-q", "origin", "wt/9")
        head = git(self.clone, "rev-parse", "HEAD")
        prompts = []

        def session(cfg, *, prompt, log_path, on_start, **_):
            prompts.append(prompt)
            on_start(4242, "review-5-x")
            log_path.write_text("")
            return harness.Outcome(0, False, 1, False)

        with mock.patch.object(harness, "run_session", side_effect=session), \
                mock.patch.object(review.dispatch_card, "card", return_value={"body": "b"}), \
                mock.patch.object(github, "worker_report", return_value=""), \
                mock.patch.object(github, "decisions_for", return_value=[]), \
                mock.patch.object(github, "open_pulls", return_value=[]):
            with self.assertRaisesRegex(review.ReviewError, "wrote no verdict"):
                review.run_review(self.cfg, pull(5, 9, head=head, branch="wt/9"))
        return prompts[0]

    def test_a_reverted_and_remade_archive_is_noted_in_the_brief(self) -> None:
        text = self.brief_for("archive", "revert", "archive")
        self.assertIn("**Archive churn**", text)
        self.assertIn("- `loop-retry`: archived in `", text)
        self.assertLess(text.index("## OpenSpec neighbours"), text.index("**Archive churn**"))
        self.assertLess(text.index("**Archive churn**"), text.index("## The worker's report"))

    def test_a_single_archive_leaves_the_brief_without_a_note(self) -> None:
        self.assertNotIn("Archive churn", self.brief_for("archive"))


if __name__ == "__main__":
    unittest.main()


class NeedsPersonVerdictTests(unittest.TestCase):
    setUp, tearDown = VerdictTests.setUp, VerdictTests.tearDown

    def test_an_approval_with_needs_person_is_posted_as_a_request_for_changes(self) -> None:
        body = "1. met.\n4. cannot tell.\nNEEDS-PERSON: check 4 needs a real release"
        self.path.write_text(json.dumps({"event": "APPROVE", "body": body, "written_by": "scripts/verdict.py"}))
        self.assertEqual(review.read_verdict(self.path), ("REQUEST_CHANGES", body))

    def test_the_review_brief_blocks_only_on_the_five_kinds_and_leaves_test_evidence_to_ci(self) -> None:
        """3: overnight send-back was 9 of 9. Only blocking findings send a pull request back."""
        text = (review.common.ROOT / "templates" / "review-brief.md").read_text()
        verdict = text[text.index("## Your verdict"):]
        for kind in ("an acceptance check not met", "a behaviour or spec defect", "a required gate that is red or missing",
                     "a missing changelog fragment, or a missing or misplaced archive", "an OpenSpec lifecycle violation"):
            self.assertIn(kind, verdict)
        self.assertIn("**REQUEST_CHANGES only for a blocking finding**", verdict)
        self.assertIn("**Non-blocking**", verdict)
        self.assertIn("the pull request's title or description", verdict)
        self.assertIn("**Test evidence is CI's job**: never ask the worker to prove which tests it ran", text)
        for gone in ("Report counts.", "the tests you ran with counts", "a scope nit",
                     "a test\nthat does not test the change", "or anything you could not establish"):
            self.assertNotIn(gone, text)

    def test_the_review_brief_offers_needs_person_for_what_no_pull_request_can_evidence(self) -> None:
        text = (review.common.ROOT / "templates" / "review-brief.md").read_text()
        self.assertIn("NEEDS-PERSON: <the check, by number, and why no pull request can evidence it>", text)


class ReleaseFragmentTests(unittest.TestCase):
    """D: the review brief's changelog rule for a release pull request and for every other one."""

    def test_a_release_branch_or_title_may_edit_the_changelog(self) -> None:
        for p in (pull(820, None, branch="release/0.4.0", title="Release 0.4.0"),
                  pull(821, 830, title="chore(release): 0.4.0")):
            with self.subTest(p=p.number):
                text = review.fragment_check(p, True)
                self.assertIn("may edit `CHANGELOG.md` and needs no `changes/<n>.md` fragment", text)
                self.assertIn("anything this review needs to verify — a callout, a triage, a Decision reference — "
                              "must be in its OpenSpec proposal", text)

    def test_a_release_pull_requests_rendered_brief_checks_the_proposal_not_a_fragment(self) -> None:
        p = pull(821, 830, title="chore(release): 0.4.0")
        names = set(re.findall(r"\{\{(\w+)\}\}", (common.ROOT / "templates" / "review-brief.md").read_text()))
        text = common.render("review-brief.md", **{**{k: "" for k in names}, "PR": "821", "CARD": "830",
                                                   "FRAGMENT_CHECK": review.fragment_check(p, True)})
        changelog = text[text.index("5. **Changelog**"):text.index("6. **Scope**")]
        self.assertIn("must be in its OpenSpec proposal (`openspec/changes/**/proposal.md`): check it there.",
                      changelog)
        self.assertNotIn("proposal", review.fragment_check(pull(822, 9, title="Fix x"), True))

    def test_other_pull_requests_keep_the_rule(self) -> None:
        for p in (pull(822, 9, title="Fix x"), pull(823, None, branch="release/0.4.0/x", title="x"),
                  pull(824, None, branch="feature/release", title="chore: release prep")):
            with self.subTest(p=p.number):
                self.assertEqual(review.fragment_check(p, True),
                                 f"never edit `CHANGELOG.md`; the PR must add `changes/{p.number}.md`. "
                                 + review.RELEASE_NOTES)
        self.assertIn("not on main yet", review.fragment_check(pull(825, 9), False))


class ReleaseNotes108Tests(unittest.TestCase):
    """lunate-lane#108: a fragment ships as release notes, so narration in it is a blocking finding."""

    def render(self, p) -> str:
        names = set(re.findall(r"\{\{(\w+)\}\}", (common.ROOT / "templates" / "review-brief.md").read_text()))
        return common.render("review-brief.md", **{**{k: "" for k in names}, "PR": str(p.number), "CARD": "9",
                                                   "FRAGMENT_CHECK": review.fragment_check(p, True)})

    def test_narration_in_a_fragment_is_blocking_in_the_changelog_check_and_the_blocking_list(self) -> None:
        text = self.render(pull(1160, 9, title="Fix x"))
        changelog = text[text.index("5. **Changelog**"):text.index("6. **Scope**")]
        self.assertIn("must add `changes/1160.md`", changelog)
        self.assertIn("every bullet says what changed for someone using Lunate, in 1–3 sentences", changelog)
        for shape in ("addresses the reviewer", "describes the process (a triage, the rework, a response to a "
                      "review, CI history)", "claims an acceptance check's status"):
            self.assertIn(shape, changelog)
        self.assertIn("is **blocking**", changelog)
        blocking = text[text.index("**REQUEST_CHANGES only for a blocking finding**"):
                        text.index("**Check the committed change")]
        self.assertIn("- a fragment bullet that is not a release note: one that addresses the reviewer, describes the "
                      "process\n  (triage, rework, a response to a review, CI history) or claims an acceptance "
                      "check's status", blocking)

    def sections(self) -> tuple[str, str]:
        """The rendered brief's changelog check and its blocking list, with line breaks folded."""
        text = self.render(pull(1225, 9, title="FreeHand as a baseline arm"))
        return (" ".join(text[text.index("5. **Changelog**"):text.index("6. **Scope**")].split()),
                " ".join(text[text.index("**REQUEST_CHANGES only for a blocking finding**"):
                              text.index("**Check the committed change")].split()))

    def test_121_a_development_fragment_is_never_sent_back_for_its_heading(self) -> None:
        """lunate#1225, #1227 and #1229 (2026-12-25): each was sent back only for using `### Development`."""
        changelog, blocking = self.sections()
        self.assertIn("for an eval, CI or dev-tooling change, what changed for someone working on Lunate, under "
                      "`### Development`", changelog)
        self.assertIn("**never request changes because a fragment uses it**", changelog)
        self.assertNotIn("every line of it is a user-facing change", changelog)
        self.assertIn("`### Development` is the heading an eval, CI or dev-tooling change belongs under: a fragment "
                      "that uses it is never blocking for that", blocking)

    def test_121_a_breaking_change_without_its_prefix_is_blocking(self) -> None:
        changelog, blocking = self.sections()
        self.assertIn("A bullet for a change that breaks a public type, a setting or an extension API must start with "
                      "`Breaking:`; a missing prefix there is **blocking**.", changelog)
        self.assertIn("- a fragment for a change that breaks a public type, a setting or an extension API whose "
                      "bullet does not start with `Breaking:`;", blocking)

    def test_a_release_pull_request_is_not_held_to_a_fragment_it_does_not_have(self) -> None:
        self.assertNotIn(review.RELEASE_NOTES, review.fragment_check(pull(1167, None, title="chore(release): 0.10.0"),
                                                                     True))
        self.assertNotIn(review.RELEASE_NOTES, review.fragment_check(pull(1161, 9), False))


class PersonOutranksSkipTests(unittest.TestCase):
    def test_a_head_a_person_approved_after_the_bot_was_dismissed_is_not_reviewed_again(self) -> None:
        p = pull(813, 794, head="5809330d1", reviews=[a_review("DISMISSED", commit="5809330d1"),
                                                      a_review("APPROVED", commit="5809330d1", author="a-maintainer")])
        self.assertEqual(review.skip_reason(p, REQUIRED, {}, "lunate-reviewer"), "@a-maintainer approved it at 5809330d")


class WaitsOnReviewTests(unittest.TestCase):
    def test_a_pull_request_whose_card_waits_on_an_open_issue_is_not_reviewed(self) -> None:
        p = pull(820, 751, waits_on=(749, 750))
        self.assertEqual(review.skip_reason(p, REQUIRED, {}, "lunate-reviewer"), "waits on #749, #750")
        self.assertIsNone(review.skip_reason(pull(820, 751), REQUIRED, {}, "lunate-reviewer"))


class ScopeTests(unittest.TestCase):
    """Scope blocks only outside the card's area or on a file another open pull request changes; a test that
    passes with the change reverted blocks only when the acceptance asks for it."""

    def test_the_brief_draws_the_lines(self) -> None:
        text = (review.common.ROOT / "templates" / "review-brief.md").read_text()
        verdict = text[text.index("## Your verdict"):]
        blocking = verdict[:verdict.index("**Everything else is non-blocking**")]
        rest = verdict[verdict.index("**Everything else is non-blocking**"):]
        self.assertIn("- a scope violation: a change neither the card's Scope nor its Acceptance asks for, or another "
                      "open card's work;\n", blocking)
        self.assertNotIn("outside the card's area", text, "the area label schedules a card, it does not fence it")
        self.assertNotIn("another open pull request", blocking, "overlap is never blocking (#818, #826)")
        self.assertIn("a test the acceptance asks for that would pass with the change reverted", blocking)
        self.assertIn("a small cleanup next to the change", rest)
        self.assertIn("work in another area's\ncode that the card's Scope or Acceptance asks for", rest)
        self.assertIn("a file or lines\nanother open pull request also changes", rest)
        self.assertIn("is **never** blocking and never a scope finding", text)
        self.assertIn("## Scope\n\n{{SCOPE}}", text)

    # #992's shape: an `area/tui` card whose Scope asks for work in Lunate.Coding and Lunate.Contracts
    BODY_992 = ("A `todo` tool the model calls, rendered by the TUI.\n\n## Scope\n\n"
                "- the tool and its session state in `Lunate.Coding`;\n- the `TodoUpdated` event in `Lunate.Contracts`;\n"
                "- the TUI shows the list in the live area, bounded.\n\n## Acceptance\n\n"
                "- `--json` emits one event per update with the full list.\n\n## Decisions\n\n- 2026-11-22: kept.\n")

    def test_the_scope_is_the_cards_scope_and_acceptance_not_its_area_label(self) -> None:
        mine = pull(992, 976, labels=["area/tui", "kind/feature"],
                    files=("src/Lunate.Coding/Sessions/InteractiveSession.Todo.cs", "src/Lunate.Contracts/Todo.cs"))
        text = review.scope_context(mine, "area/", self.BODY_992, [mine])
        self.assertIn("The card's **Scope** section:\n\n> - the tool and its session state in `Lunate.Coding`;", text)
        self.assertIn("> - the `TodoUpdated` event in `Lunate.Contracts`;", text)
        self.assertIn("The card's **Acceptance** section:\n\n> - `--json` emits one event per update", text)
        self.assertIn("Its area label (`area/tui`) schedules the card; it does not fence its scope.", text)
        self.assertNotIn("2026-11-22: kept", text, "Decisions are their own section of the brief")
        self.assertNotIn("process card", text)
        self.assertNotIn("Other open", text, "its own pull request is not another card")

    def test_another_open_pull_requests_card_is_named_and_its_files_are_not(self) -> None:
        # #818's shape: S1 shares openspec/specs/repo-quality/spec.md with #820 — overlap is never raised
        mine = pull(818, 749, labels=["area/docs"], files=("openspec/specs/repo-quality/spec.md",))
        other = pull(820, 750, files=("openspec/specs/repo-quality/spec.md",))
        text = review.scope_context(mine, "area/", "", [mine, other, pull(5, None, author="someone")])
        self.assertIn("The card has no Scope or Acceptance section: its scope is what its own text asks.", text)
        self.assertIn("Other open pull requests' cards (their work is out of scope here): card #750 (#820, pr 820).",
                      text)
        self.assertNotIn("repo-quality", text)

    def test_a_process_card_keeps_repo_wide_tooling_and_formatter_output_in_scope(self) -> None:
        for label in ("area/process", "kind/process"):
            text = review.scope_context(pull(9, 9, labels=[label]), "area/", "## Scope\n\nCI timing.\n")
            self.assertIn("This is a process card: repo-wide tooling and formatter output are in scope.", text)

    def test_the_card_sections_stop_at_the_next_heading(self) -> None:
        self.assertEqual(review.card_section(self.BODY_992, "acceptance"),
                         "- `--json` emits one event per update with the full list.")
        self.assertEqual(review.card_section("no sections", "Scope"), "")


class CardDecisionsTests(unittest.TestCase):
    """#848 (card #809), 2026-11-14 09:06: the review flagged `adr/0037-ci-gate-sized-by-event.md:1` as a scope
    violation ("an ADR renumbering unrelated to the card"); the card's Decisions entry, dated that day, kept it."""

    BODY_809 = ("The 0.4.0 documentation slices moved pages under `docs/dev/` …\n\n**Done when:** one archived "
                "OpenSpec change updates those path requirements.\n\nRefs #614, #750, #751, #752.\n\n## Decisions\n\n"
                "- 2026-11-14: The ADR renumbering to 0037 stays in this pull request; it fixes the duplicate ADR 0036 "
                "on main. The 07:38 lifecycle finding is obsolete since #849 (one pull request per card). Fix "
                "verify-docs and nothing else.\n")
    FINDING_848 = ("**Scope violation:** `adr/0037-ci-gate-sized-by-event.md:1` is an ADR renumbering unrelated to the "
                   "card's documentation-path requirements.")

    def render(self, body):
        names = {"PR": "848", "REPO": "o/r", "TITLE": "t", "HEAD": "3a0b97ab1", "WORKTREE": "/w", "BASE": "main",
                 "DIFF_FILE": "/d", "FRAGMENT_CHECK": "f", "BODY_FILE": "/b", "VERDICT_CMD": "/c", "CARD": "809",
                 "SPEC_NEIGHBOURS": "", "ARCHIVE_CHURN": "", "WORKER_REPORT": "", "SCOPE": "", "DECISIONS": "", "BODY": body,
                 "CARD_DECISIONS": review.card_decisions(body)}
        return common.render("review-brief.md", **names)

    def test_809s_decision_sits_in_the_verdict_rules_and_binds_over_the_adr_finding(self) -> None:
        entry = self.BODY_809[self.BODY_809.index("- 2026-11-14"):].strip()
        self.assertEqual(review.card_decisions(self.BODY_809).strip().splitlines()[-1], entry)
        text = self.render(self.BODY_809)
        verdict = text[text.index("## Your verdict"):text.index("## The issue (#809)")]
        self.assertIn("**A maintainer's Decision is binding.**", verdict)
        self.assertIn("a finding that contradicts one is never blocking — not a scope violation", verdict)
        self.assertIn("`contradicts the maintainer's Decision <its date or first words>:\n<the finding>`", verdict)
        self.assertIn("A decision written only in a comment on the card or the pull request is not\none.", verdict)
        self.assertIn(entry, verdict, "the Decision is weighed where the findings are")
        self.assertIn("The ADR renumbering to 0037 stays in this pull request", verdict)
        self.assertIn("adr/0037", self.FINDING_848)  # the finding this Decision makes non-blocking

    def test_a_stale_purpose_paragraph_is_no_finding_in_the_rendered_brief(self) -> None:
        """#1089 (2026-12-02): #1092's review blocked on the stale `## Purpose` line of the doc-search spec; the
        maintainer's Decision withdrew it. The brief says so up front, among the OpenSpec checks."""
        text = self.render(self.BODY_809)
        checks = text[text.index("## What to check"):text.index("## Scope")]
        lifecycle = checks[checks.index("4. **OpenSpec lifecycle**"):checks.index("5. **Changelog**")]
        self.assertIn("A stale `## Purpose` paragraph in a spec is not a finding; mention it as a note at most.",
                      lifecycle)
        self.assertEqual(text.count("stale `## Purpose`"), 1)

    def test_what_a_review_verifies_is_in_the_committed_change_never_the_pr_body_or_card_comments(self) -> None:
        """Workers can edit no pull request description and read no card comment, so a review that asks for either
        cannot be answered: the rendered brief sends the reviewer to `changes/<n>.md` or the OpenSpec proposal."""
        text = self.render(self.BODY_809)
        verdict = text[text.index("## Your verdict"):text.index("## The issue (#809)")]
        rule = verdict[verdict.index("**Check the committed change"):verdict.index("**A maintainer's Decision")]
        self.assertIn("never the pull request's description or the card's\ncomments.**", rule)
        self.assertIn("never ask the worker to update the description, reply on the card", rule)
        self.assertIn("a callout, a triage, why a fix has no OpenSpec change, a reference to the Decision", rule)
        self.assertIn("must be in the worker's report (above;", rule)
        self.assertIn("never in the `changes/<n>.md` fragment: the fragment ships as release notes", rule)
        self.assertIn("A statement\nmissing from both is an acceptance check not met", rule)
        checks = text[text.index("## What to check"):text.index("## Scope")]
        self.assertIn("name the requirement it restores, in the worker's report or its OpenSpec proposal.", checks)
        self.assertIn("the pull request's title or description", verdict[verdict.index("**Everything else"):],
                      "the description itself stays non-blocking")

    def test_no_decisions_section_adds_nothing_and_every_entry_of_one_is_listed(self) -> None:
        """lunate-lane#104: the brief lists what routing reads (`github.decision_entries`), undated entries too —
        #1145's `## Decision (maintainer)` paragraph had no date and was missing from both."""
        self.assertEqual(review.card_decisions("## Acceptance\n\n- a\n"), "")
        self.assertEqual(review.card_decisions("## Decisions\n\n- maybe later\n").strip().splitlines()[-1],
                         "- maybe later")
        two = review.card_decisions("## Decisions\n- 2026-11-12: one\n  continued\n- **2026-11-13**: two\n## Next\n- 2026-11-14: not\n")
        self.assertEqual(two.strip().splitlines()[2:], ["- 2026-11-12: one", "  continued", "- **2026-11-13**: two"])


class RereviewAfterUnparkTests(unittest.TestCase):
    """#59: #927's card #695 was parked, unparked by hand, and `lane.py rereview 927` died twice with rc -11. The
    session had inherited the caller's PATH, whose first node segfaulted setting `process.title` under the sandbox.
    Now the session runs on the lane's own PATH; a session that still dies by signal is a named failure."""

    def setUp(self) -> None:
        self.state = TempState()
        self.cfg = self.state.cfg
        standing = a_review("CHANGES_REQUESTED", commit="63ed3623")
        self.p = pull(927, 695, head="63ed3623", reviews=[standing])
        self.sessions = []
        self.outcome = harness.Outcome(0, False, 1, False)

        def run_session(cfg, **kw):
            self.sessions.append(harness.session_env(cfg, kw["scratch"]))
            (kw["scratch"] / "verdict.json").write_text(json.dumps({"event": "APPROVE", "body": "decided: ok"}))
            return self.outcome

        self.patches = [
            mock.patch.object(github, "required_checks", return_value=REQUIRED),
            mock.patch.object(github, "open_pulls", return_value=[self.p]),
            mock.patch.object(github, "pull", return_value=self.p),
            mock.patch.object(github, "worker_report", return_value=""),
            mock.patch.object(github, "decisions_for", return_value=[]),
            mock.patch.object(harness, "running_workers", return_value={}),
            mock.patch.object(harness, "read_credential", return_value="sk-test"),
            mock.patch.object(harness, "_git_identity", return_value={}),
            mock.patch.object(harness, "run_session", side_effect=run_session),
            mock.patch.object(dispatch_card, "card", return_value={"body": "the card"}),
            mock.patch.object(common, "git", return_value=""),
            mock.patch.object(review, "remove_review_worktree"),
            mock.patch.object(review, "read_verdict", return_value=("APPROVE", "decided: ok")),
            mock.patch.object(review, "dismiss_standing", return_value=[5891654079]),
            mock.patch.object(review, "post", return_value=True),
            mock.patch.object(identity, "installation_token", return_value="ghs_reviewer"),
            mock.patch("sys.stdout", new=io.StringIO()),
        ]
        for patch in self.patches:
            patch.start()

    def tearDown(self) -> None:
        for patch in reversed(self.patches):
            patch.stop()
        self.state.close()

    def park_and_unpark(self) -> None:
        harness.park(695, "person", "decision model home")
        self.assertEqual(review.rereview(self.cfg, 927)[0], "SKIPPED", "parked: not re-reviewed")
        harness.unpark(695)

    def test_review_park_unpark_then_rereview_posts_a_fresh_verdict_at_the_head(self) -> None:
        self.park_and_unpark()
        with mock.patch.dict("os.environ", {"PATH": "/Users/x/.hermes/node/bin:/opt/homebrew/bin:/usr/bin"}):
            self.assertEqual(review.rereview(self.cfg, 927, "eve"), ("APPROVE", "decided: ok"))
        review.dismiss_standing.assert_called_once_with(self.cfg, 927, "63ed3623", "ghs_reviewer")
        review.post.assert_called_once()
        path = self.sessions[-1]["PATH"]
        self.assertNotIn(".hermes", path, "the session never runs on the caller's PATH")
        self.assertTrue(path.endswith(harness.DEFAULT_PATH))

    def test_a_session_killed_by_a_signal_is_a_readable_failure(self) -> None:
        from scripts import lane

        self.park_and_unpark()
        self.outcome = harness.Outcome(-11, False, 1, False)
        with self.assertRaises(review.ReviewError) as caught:
            review.rereview(self.cfg, 927)
        self.assertIn("did not finish cleanly (killed by SIGSEGV (rc -11))", str(caught.exception))
        self.assertIn("DiagnosticReports", str(caught.exception))
        review.post.assert_not_called()
        review.dismiss_standing.assert_not_called()
        out = io.StringIO()
        with mock.patch.object(harness, "exit_on_signals"), mock.patch("sys.stdout", new=out):
            self.assertEqual(lane.main(["rereview", "927"]), 1, "a failed re-review exits non-zero")
        self.assertIn("#927: FAILED — the review session did not finish cleanly (killed by SIGSEGV", out.getvalue())


class SessionPathTests(unittest.TestCase):
    def test_describe_rc(self) -> None:
        self.assertEqual(harness.describe_rc(1), "rc 1")
        self.assertEqual(harness.describe_rc(-11), "killed by SIGSEGV (rc -11)")
        self.assertEqual(harness.describe_rc(-9), "killed by SIGKILL (rc -9)")

    def test_the_config_can_name_the_session_path(self) -> None:
        cfg = common.load_config()
        self.assertEqual(harness.session_path(cfg), harness.DEFAULT_PATH)
        with mock.patch.dict(cfg.harness, {"path": "/opt/x/bin:/usr/bin"}):
            self.assertEqual(harness.session_path(cfg), "/opt/x/bin:/usr/bin")


# #1153's third verdict, as the reviewer would write it under the measured-run rule (lunate-lane, after #1146)
MEASURED = """## Acceptance checks

1. **Met.** The refusal carries the numbered excerpt (`src/Lunate.Coding/Tools/EditTool.cs:237-246`).
2. **Met.** Tier 3 is attempted with the uniform-offset guard (`src/Lunate.Coding/Tools/EditTool.cs:258-266`).
3. **Open — a measured run.** The rate's rendering is tested; the rate itself needs the next benchmark run.

MEASUREMENT: check 3 — run the SWE-bench frontier arms with this head's linux-x64 binary and record the per-arm
failed-edit rate in the change's archive.

## Non-blocking

- The committed `eval/swebench/runs/1153-edit-rate` trajectory used the old refusal text: stale, not evidence.
"""
CARD_1146 = """## Acceptance

1. A stale read's refusal carries the numbered excerpt.
2. The indent tier applies a uniformly shifted block.
3. The failed-edit rate is measured on the next run.
"""


class MeasuredRun1146Tests(unittest.TestCase):
    """A check that needs a measured run is never a reason for changes: the reviewer flags it with a MEASUREMENT
    line and approves; the lane records it, and the digest names it once the pull request merges."""

    def setUp(self) -> None:
        self.state = TempState()

    def tearDown(self) -> None:
        self.state.close()

    def verdict(self, event: str, body: str) -> tuple[str, str]:
        path = self.state.root / "verdict.json"
        path.write_text(json.dumps({"event": event, "body": body, "written_by": "scripts/verdict.py"}))
        return review.read_verdict(path, CARD_1146)

    def test_the_flags_are_read_with_their_check(self) -> None:
        self.assertEqual(review.measurement_flags(MEASURED),
                         [(3, "check 3 — run the SWE-bench frontier arms with this head's linux-x64 binary and record "
                              "the per-arm")])
        self.assertEqual(review.measurement_flags("- **MEASUREMENT:** the edit rate, on the next run"),
                         [(None, "the edit rate, on the next run")])
        self.assertEqual(review.measurement_flags("We need a MEASUREMENT: of check 2 inside a sentence"), [])

    def test_an_approval_with_a_measured_run_stays_an_approval(self) -> None:
        self.assertEqual(self.verdict("APPROVE", MEASURED)[0], "APPROVE")
        # even worded as a maintainer step, the flagged check is not turned into a request for changes (#1035's rule)
        worded = MEASURED + "\n3. Check 3 is a maintainer step: the benchmark runs after the merge.\n"
        self.assertEqual(review.deferred_acceptance(worded, CARD_1146), [])
        self.assertEqual(self.verdict("APPROVE", worded)[0], "APPROVE")
        unflagged = "3. Check 3 is a maintainer step: the benchmark runs after the merge.\n"
        self.assertEqual(review.deferred_acceptance(unflagged, CARD_1146), [3], "the #1035 rule still holds")

    def test_an_approval_records_its_flags_and_a_later_one_without_them_clears_them(self) -> None:
        reviewed = pull(1153, 1146, head="674addf5")
        reply = lambda token, method, path, payload=None: {"id": 31, "user": {"login": "lunate-reviewer[bot]"}}  # noqa: E731
        with mock.patch.object(common, "rest", side_effect=reply), \
                mock.patch.object(identity, "installation_token", return_value="ghs_reviewer"), \
                mock.patch.object(github, "pull", return_value=reviewed), mock.patch("sys.stdout", new=io.StringIO()):
            self.assertTrue(review.post(self.state.cfg, reviewed, "REQUEST_CHANGES", "3. **Not met.** x", "p/m"))
            self.assertEqual(harness.measurements(), {})
            self.assertTrue(review.post(self.state.cfg, reviewed, "APPROVE", MEASURED, "p/m"))
            record = harness.measurements()[1153]
            self.assertEqual((record["card"], record["head"], [c["check"] for c in record["checks"]]),
                             (1146, "674addf5", [3]))
            self.assertTrue(review.post(self.state.cfg, reviewed, "APPROVE", "All met.", "p/m"))
            self.assertEqual(harness.measurements(), {})

    def test_the_briefs_say_it(self) -> None:
        brief = (common.ROOT / "templates" / "review-brief.md").read_text()
        self.assertIn("**A measured run is never a reason for REQUEST_CHANGES**", brief)
        self.assertIn("never ask it for a measured\nrun", brief)
        self.assertIn("    MEASUREMENT: check <n> — <what to run, and what to record>", brief)
        worker = (common.ROOT / "templates" / "worker-brief.md").read_text()
        self.assertIn("A worker never runs `scripts/eval/*` or `scripts/eval.sh`, and never\n  runs `podman`", worker)
        self.assertIn("say in your report that check <n> needs a measured run", worker)
        self.assertIn("The worker\nstates such a check in its report;", brief)
