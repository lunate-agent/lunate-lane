"""The feeder tick end to end, with GitHub and the worker launch replaced. No network, no worker started."""

import io
import os
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from scripts import cleanup, common, feed, github, harness, release  # noqa: E402
from scripts.common import GhError, StateError  # noqa: E402
from tests.helpers import REQUIRED, TempState, card, pull, review  # noqa: E402

REAL_CLOSED_CARD = github.closed_card  # captured before any test patches it
REAL_RUNNING_WORKERS = harness.running_workers


class FeedTests(unittest.TestCase):
    def setUp(self) -> None:
        self.state = TempState()
        self.started = []
        self.patches = [
            mock.patch.object(github, "milestone_cards", return_value=[card(1, "area/tui"), card(2, "kind/bug")]),
            mock.patch.object(github, "open_pulls", return_value=[pull(50, 9)]),
            mock.patch.object(github, "pull", return_value=pull(50, 9, reviews=[review("CHANGES_REQUESTED")])),
            mock.patch.object(harness, "running_workers", return_value={}),
            mock.patch.object(github, "required_checks", return_value=REQUIRED),
            mock.patch.object(feed, "start", side_effect=lambda cfg, launch: self.started.append(launch) or 1),
            mock.patch.object(cleanup, "tidy"),
            mock.patch("sys.stdout", new=io.StringIO()),
            mock.patch.object(github, "run_draft", return_value=False),  # a ready run unless a test says otherwise
        ]
        for patch in self.patches:
            patch.start()

    def tearDown(self) -> None:
        for patch in reversed(self.patches):
            patch.stop()
        self.state.close()

    def test_a_failed_cleanup_fails_the_tick_after_the_launches(self) -> None:
        """#13: tidying runs after the launches; its failure is named, and the work it follows has started."""
        cleanup.tidy.side_effect = StateError("the logs in /x could not be rotated: [Errno 13]")
        self.assertEqual(feed.main(), 1)
        self.assertEqual([l.card for l in self.started], [9, 2, 1])
        self.assertIn("FAILED — the logs in /x could not be rotated", (self.state.cfg.state / "logs" / "feed.log").read_text())

    def test_a_fourth_rework_parks_the_card_with_one_comment_instead(self) -> None:
        """#9: three rework rounds on #50 (the reviewer asked for changes each time); the fourth is a park, said once."""
        from scripts import open_pr

        for _ in range(3):
            harness.note_rework(9, 50)
        comments = []
        with mock.patch.object(open_pr, "comment", side_effect=lambda n, body: comments.append((n, body))):
            self.assertEqual(feed.main(), 0)
            self.assertEqual(feed.main(), 0)
        self.assertNotIn(50, [l.rework_pr for l in self.started])
        self.assertEqual(harness.parked_details(), {9: "reworks"})
        self.assertEqual(len(comments), 1)
        self.assertEqual(comments[0][0], 50)
        self.assertIn("went back to a worker 3 times (cap: 3)", comments[0][1])
        self.assertIn("scripts/lane.py unpark 9", comments[0][1])
        log = (self.state.cfg.state / "logs" / "feed.log").read_text()
        self.assertIn("parked card #9 after 3 rework rounds on #50", log)
        self.assertIn("#50 needs rework (changes requested) but card #9 is parked", log)
        (self.state.cfg.state / "attempts" / "9.json").unlink()  # a person unparks it
        self.started.clear()
        feed.main()
        self.assertIn(50, [l.rework_pr for l in self.started])

    def test_809s_review_rounds_run_and_the_fourth_due_parks_while_status_says_so_in_between(self) -> None:
        """Card #809 on #848, 2026-11-14: rounds at 08:40 (changes requested), 08:50 (checks red), 09:10 (changes
        requested). Since #58 only the reviewer's requests count toward the cap; the red head is a fix rework. A third
        request for changes is the last round — status says it is at the cap while it runs — and the fourth parks."""
        from scripts import lane

        github.milestone_cards.return_value = []
        github.open_pulls.return_value = [pull(848, 809)]
        red = (("ci-ok", "COMPLETED", "FAILURE"),)
        rejected = lambda head: pull(848, 809, head=head, reviews=[review("CHANGES_REQUESTED", commit=head)])  # noqa: E731
        shapes = [(rejected("1e3745a0"), (1, 0)), (pull(848, 809, head="b4f8c482", checks=red), (1, 1)),
                  (rejected("3a0b97ab"), (2, 1)), (pull(848, 809, head="88d76f93", checks=red), (2, 2)),
                  (rejected("5c1d22e0"), (3, 2))]
        for n, (shape, counts) in enumerate(shapes, 1):
            github.pull.return_value = shape
            self.assertEqual(feed.main(), 0)
            harness.note_run(809, True)  # each round pushed a new commit
            self.assertEqual((len(self.started), (harness.rework_rounds(809, 848), harness.fix_rounds(809, 848))),
                             (n, counts))
            self.assertEqual(harness.parked_details(), {})
        with mock.patch.object(harness, "live_pid", return_value=2304):  # round 3 running
            text = lane.status(809)
        self.assertIn("rework rounds: #848: 3 of 3", text)
        self.assertIn("fix reworks (conflict, red check, orphaned draft): #848: 2 of 6", text)
        self.assertIn("parked: no — #848 is at the cap: its last rework round is running; the next tick that finds "
                      "it due for another parks the card instead", text)
        github.pull.return_value = rejected("9e0f11aa")  # round 3 pushed; changes requested again
        self.assertEqual(feed.main(), 0)
        self.assertEqual(len(self.started), 5, "no fourth review round")
        self.assertEqual(harness.parked_details(), {809: "reworks"})
        self.assertIn("parked: yes — reworks", lane.status(809))
        self.assertIn("parked card #809 after 3 rework rounds on #848",
                      (self.state.cfg.state / "logs" / "feed.log").read_text())

    def test_58_conflicts_red_checks_and_orphaned_drafts_spend_no_review_round(self) -> None:
        """#58: #695 (conflicting after approval), #903 (a real queue-shard failure) and #938 (an orphaned draft)
        were each parked at 3 of 3 though no reviewer had asked for changes. Those are fix reworks: they still go
        back to a worker, more than three times, and spend none of the review budget."""
        github.milestone_cards.return_value = []
        github.open_pulls.return_value = [pull(927, 695)]
        failure = github.Ejection("real", "failed_checks", "2026-11-16T10:00:00Z", "w", 4347, "verify (ubuntu-latest, 2/4)",
                                  1320, ("Verify (bash)",))
        shapes = [pull(927, 695, mergeable="CONFLICTING"),
                  pull(927, 695, reviews=[review("APPROVED")], queue_removal="failed_checks",
                       queue_removed_at="2026-11-16T10:00:00Z", ejection=failure),
                  pull(927, 695, draft=True),
                  pull(927, 695, checks=(("ci-ok", "COMPLETED", "FAILURE"),)),
                  pull(927, 695, mergeable="CONFLICTING")]
        for n, shape in enumerate(shapes, 1):
            github.pull.return_value = shape
            self.assertEqual(feed.main(), 0)
            harness.note_run(695, True)  # each fix pushed a new commit
            self.assertEqual([l.rework_pr for l in self.started], [927] * n, self.started[-1].reason)
            self.assertEqual((harness.rework_rounds(695, 927), harness.fix_rounds(695, 927)), (0, n))
        self.assertEqual(harness.parked_details(), {})
        self.assertEqual([l.reason for l in self.started][:3],
                         ["conflicts with the base branch", "queue failure: verify (ubuntu-latest, 2/4)", "orphaned draft"])

    def test_58_fix_reworks_are_still_capped(self) -> None:
        """A branch that keeps pushing red commits is not relaunched forever: the seventh fix parks it, said once."""
        from scripts import lane, open_pr

        github.milestone_cards.return_value = []
        github.pull.return_value = pull(50, 9, mergeable="CONFLICTING")
        comments = []
        with mock.patch.object(open_pr, "comment", side_effect=lambda n, body: comments.append((n, body))):
            for _ in range(harness.FIX_LIMIT + 2):
                self.assertEqual(feed.main(), 0)
                harness.note_run(9, True)  # each fix pushed a new commit, and the head is red again
        self.assertEqual(len(self.started), harness.FIX_LIMIT)
        self.assertEqual(harness.parked_details(), {9: "fixes"})
        self.assertEqual(harness.rework_rounds(9, 50), 0)
        self.assertEqual(len(comments), 1)
        self.assertIn("went back to a worker 6 times for a conflict, a red check or an unfinished draft (cap: 6)",
                      comments[0][1])
        self.assertIn("parked card #9 after 6 fix reworks", (self.state.cfg.state / "logs" / "feed.log").read_text())
        self.assertIn("parked: yes — fixes", lane.status(9))

    def test_a_dry_run_only_says_it_would_park(self) -> None:
        for _ in range(3):
            harness.note_rework(9, 50)
        with mock.patch.object(sys, "argv", ["feed.py", "--dry-run"]):
            self.assertEqual(feed.main(), 0)
        self.assertEqual(harness.parked_details(), {})
        self.assertIn("would park card #9 instead of a rework of #50", (self.state.cfg.state / "logs" / "feed.log").read_text())

    def test_a_rework_that_fails_before_it_starts_still_counts_and_is_parked_at_the_cap(self) -> None:
        """Review of #17, item 5: every launch counts first, so a rework whose worker dies in its setup (a
        diverged branch, a held worktree, a refused draft) is parked after three ticks instead of forever."""
        from scripts import open_pr

        github.milestone_cards.return_value = []  # only the rework, here
        comments = []
        with mock.patch.object(open_pr, "comment", side_effect=lambda n, body: comments.append(n)):
            for tick in range(1, 6):
                feed.main()
                rounds = harness.rework_rounds(9, 50)
                self.assertEqual(rounds, min(tick, 3), f"tick {tick}")
        self.assertEqual([l.rework_pr for l in self.started].count(50), 3)
        self.assertEqual(harness.parked_details(), {9: "reworks"})
        self.assertEqual(comments, [50])

    def test_a_new_card_whose_setup_keeps_failing_is_parked_after_three_ticks(self) -> None:
        """Every launch counts an idle run before anything can fail: a new card whose worker dies before its
        finish (a held worktree, a closed issue, a broken checkout) is parked on the fourth tick, once, on
        the issue — instead of relaunching every tick."""
        from scripts import open_pr

        github.milestone_cards.return_value = [card(2, "kind/bug")]
        github.open_pulls.return_value = []
        comments = []
        with mock.patch.object(open_pr, "comment", side_effect=lambda n, body: comments.append((n, body))):
            for tick in range(1, 6):
                feed.main()
                self.assertEqual(harness.idle_runs(2), min(tick, 3), f"tick {tick}")
        self.assertEqual([l.card for l in self.started], [2, 2, 2])
        self.assertEqual(harness.parked_details(), {2: "idle"})
        self.assertEqual(len(comments), 1)
        self.assertEqual(comments[0][0], 2, "no pull request: the issue gets the comment")
        self.assertIn("3 worker runs in a row ended with no new commit", comments[0][1])
        log = (self.state.cfg.state / "logs" / "feed.log").read_text()
        self.assertIn("parked card #2 after 3 runs with no new commit", log)
        self.assertIn("#2 is parked — left for a person", log)

    def test_a_dry_run_counts_nothing_and_only_says_it_would_park(self) -> None:
        github.milestone_cards.return_value = [card(2)]
        github.open_pulls.return_value = []
        with mock.patch.object(sys, "argv", ["feed.py", "--dry-run"]):
            feed.main()
            self.assertEqual(harness.idle_runs(2), 0)
            for _ in range(3):
                harness.note_attempt(2)
            feed.main()
        self.assertEqual(harness.parked_details(), {})
        self.assertIn("would park card #2 instead of card #2 — 3 runs with no new commit",
                      (self.state.cfg.state / "logs" / "feed.log").read_text())

    def test_a_run_that_makes_a_commit_resets_what_its_launch_counted(self) -> None:
        github.milestone_cards.return_value = [card(2)]
        github.open_pulls.return_value = []
        feed.main()
        feed.main()
        self.assertEqual(harness.idle_runs(2), 2)
        harness.note_run(2, True)  # the worker's finish, with a new commit
        self.assertEqual(harness.idle_runs(2), 0)

    def test_a_failed_start_still_counts_the_round(self) -> None:
        feed.start.side_effect = common.LaneError("the worker for #9 could not be started (OSError)")
        self.assertEqual(feed.main(), 1)
        self.assertEqual(harness.rework_rounds(9, 50), 1)

    def test_an_approved_green_pull_request_that_is_not_queued_is_enqueued_armed_or_not(self) -> None:
        """Review of #17: arming failed after mark_ready, and nobody re-armed it; and arming alone does not put it in
        the queue. The feeder enqueues it itself and reads the entry back."""
        from scripts import open_pr

        github.pull.return_value = pull(50, 9, reviews=[review("APPROVED")], node_id="N50")
        with mock.patch.object(open_pr, "enqueue", return_value={"state": "QUEUED", "position": 1}) as enqueue:
            with mock.patch.object(sys, "argv", ["feed.py", "--dry-run"]):
                feed.main()
            enqueue.assert_not_called()
            feed.main()
            enqueue.assert_called_once_with(50, "N50", "h1")
            github.pull.return_value = pull(50, 9, reviews=[review("APPROVED")], node_id="N50", auto_merge=True)
            feed.main()
            self.assertEqual(enqueue.call_count, 2, "armed but not queued is enqueued too")
            github.pull.return_value = pull(50, 9, reviews=[review("APPROVED")], disarmed_by="a-maintainer")
            feed.main()
            github.pull.return_value = pull(50, 9, reviews=[review("APPROVED")], in_queue=True)
            feed.main()
            self.assertEqual(enqueue.call_count, 2, "a person's disarm stands, and a queued one is left alone")
        log = (self.state.cfg.state / "logs" / "feed.log").read_text()
        self.assertIn("would enqueue #50", log)
        self.assertIn("enqueued #50: ready, approved at h1, green, not in the merge queue — entry QUEUED, position 1", log)

    def test_a_tick_sweeps_stale_token_files_first(self) -> None:
        from scripts import open_pr

        with mock.patch.object(open_pr, "sweep_secret_dir", return_value=2) as sweep:
            feed.main()
        sweep.assert_called_once_with()
        self.assertIn("removed 2 token file(s) a killed push left behind",
                      (self.state.cfg.state / "logs" / "feed.log").read_text())

    def test_two_rework_rounds_still_rework(self) -> None:
        for _ in range(2):
            harness.note_rework(9, 50)
        feed.main()
        self.assertIn(50, [l.rework_pr for l in self.started])

    def infra_pull(self):
        runs = (github.Run("ci-ok", "CANCELLED", 1, "u", 4321), github.Run("verify", "TIMED_OUT", 2, "u", 4321))
        return pull(50, 9, checks=(("ci-ok", "COMPLETED", "CANCELLED"),), runs=runs)

    def test_an_infra_failure_is_rerun_once_then_reworked_if_it_fails_again(self) -> None:
        """Review of #17, item 1: `gh run rerun --failed`, recorded and logged, not a rework round."""
        from scripts import common

        github.pull.return_value = self.infra_pull()
        with mock.patch.object(common, "gh", return_value="") as gh:
            self.assertEqual(feed.main(), 0)
            self.assertEqual(gh.call_args_list[0].args, ("run", "rerun", "4321", "--failed", "-R", "lunate-agent/lunate"))
            self.assertNotIn(50, [l.rework_pr for l in self.started])
            self.assertEqual(harness.reran(), frozenset({(50, "h1")}))
            self.assertEqual(harness.rework_rounds(9, 50), 0)
            feed.main()  # the rerun failed the same way on the same head
            self.assertEqual(gh.call_count, 1, "rerun once per head, never twice")
        self.assertIn(50, [l.rework_pr for l in self.started])
        log = (self.state.cfg.state / "logs" / "feed.log").read_text()
        self.assertIn("reran the failed jobs of run(s) 4321", log)
        self.assertIn("(required checks cancelled or timed out again after a rerun)", log)

    def test_813s_shape_reruns_once_then_goes_back_as_a_rework(self) -> None:
        """The regression: ci-ok red on its aggregate step over two cancelled macOS legs."""
        from scripts import common

        step = "Every required job succeeded"
        runs = (github.Run("verify (macos-latest, 2/4)", "CANCELLED", 1, "u", 4321),
                github.Run("verify (macos-latest, 3/4)", "CANCELLED", 2, "u", 4321),
                github.Run("verify (ubuntu-latest, 1/4)", "SUCCESS", 3, "u", 4321),
                github.Run("ci-ok", "FAILURE", 4, "u", 4321, True, (step,)))
        github.pull.return_value = pull(50, 9, checks=(("ci-ok", "COMPLETED", "FAILURE"),), runs=runs)
        with mock.patch.object(common, "gh", return_value="") as gh:
            feed.main()
            self.assertEqual([c.args for c in gh.call_args_list],
                             [("run", "rerun", "4321", "--failed", "-R", "lunate-agent/lunate")])
            self.assertNotIn(50, [l.rework_pr for l in self.started])
            feed.main()
            self.assertEqual(gh.call_count, 1, "rerun once per head")
        self.assertIn(50, [l.rework_pr for l in self.started])

    def test_a_real_failing_leg_beside_cancelled_ones_is_reworked_at_once(self) -> None:
        from scripts import common

        runs = (github.Run("verify (macos-latest, 2/4)", "CANCELLED", 1, "u", 4321),
                github.Run("verify (ubuntu-latest, 2/4)", "FAILURE", 2, "u", 4321, True, ("Test slice",)),
                github.Run("ci-ok", "FAILURE", 4, "u", 4321, True, ("Every required job succeeded",)))
        github.pull.return_value = pull(50, 9, checks=(("ci-ok", "COMPLETED", "FAILURE"),), runs=runs)
        with mock.patch.object(common, "gh", return_value="") as gh:
            feed.main()
        self.assertNotIn(("run", "rerun"), [c.args[:2] for c in gh.call_args_list])
        self.assertIn(50, [l.rework_pr for l in self.started])

    def test_a_dry_run_only_says_it_would_rerun(self) -> None:
        from scripts import common

        github.pull.return_value = self.infra_pull()
        with mock.patch.object(sys, "argv", ["feed.py", "--dry-run"]), mock.patch.object(common, "gh") as gh:
            feed.main()
        gh.assert_not_called()
        self.assertEqual(harness.reran(), frozenset())
        self.assertIn("would rerun the failed jobs of run(s) 4321", (self.state.cfg.state / "logs" / "feed.log").read_text())

    def test_a_draft_run_is_never_rerun(self) -> None:
        """#815: rerunning a draft run reports a new red ci-ok ("the head is a draft (draft=true), so no gate ran")
        that is newer than the ready run's green one and overrides it."""
        runs = (github.Run("ci-ok", "CANCELLED", 1, "u", 4321), github.Run("verify", "TIMED_OUT", 2, "u", 4322))
        github.pull.return_value = pull(50, 9, checks=(("ci-ok", "COMPLETED", "CANCELLED"),), runs=runs)
        github.run_draft.side_effect = lambda cfg, run_id: {4321: True, 4322: False}[run_id]
        with mock.patch.object(common, "gh", return_value="") as gh:
            feed.main()
        self.assertEqual([c.args for c in gh.call_args_list],
                         [("run", "rerun", "4322", "--failed", "-R", "lunate-agent/lunate")], "the ready run only")
        log = (self.state.cfg.state / "logs" / "feed.log").read_text()
        self.assertIn("not rerunning run(s) 4321 (draft=true) of #50", log)
        self.assertIn("reran the failed jobs of run(s) 4322", log)

    def test_only_draft_or_unread_runs_are_not_rerun_and_the_head_goes_back_as_a_rework(self) -> None:
        github.pull.return_value = self.infra_pull()
        for flag in (True, None):
            with self.subTest(draft=flag):
                self.started.clear()
                harness.prune_reruns([])
                github.run_draft.return_value = flag
                with mock.patch.object(common, "gh", return_value="") as gh:
                    feed.main()
                    self.assertNotIn(("run", "rerun"), [c.args[:2] for c in gh.call_args_list])
                    self.assertEqual(harness.reran(), frozenset({(50, "h1")}), "recorded: the next tick reworks it")
                    self.assertNotIn(50, [l.rework_pr for l in self.started])
                    feed.main()
                    self.assertNotIn(("run", "rerun"), [c.args[:2] for c in gh.call_args_list])
                self.assertIn(50, [l.rework_pr for l in self.started])
        log = (self.state.cfg.state / "logs" / "feed.log").read_text()
        self.assertIn("not rerunning run(s) 4321 (draft flag unread) of #50", log)
        self.assertIn("nothing rerun for #50", log)

    def test_a_failed_draft_read_reruns_nothing_and_records_nothing(self) -> None:
        github.pull.return_value = self.infra_pull()
        github.run_draft.side_effect = GhError("gh api failed (1): HTTP 502")
        with mock.patch.object(common, "gh", return_value="") as gh:
            self.assertEqual(feed.main(), 0)
        self.assertNotIn(("run", "rerun"), [c.args[:2] for c in gh.call_args_list])
        self.assertEqual(harness.reran(), frozenset(), "the next tick tries again")
        self.assertIn("did not rerun #50: could not read whether its run(s) were draft runs",
                      (self.state.cfg.state / "logs" / "feed.log").read_text())

    def test_a_stuck_pull_request_is_reworked_and_the_log_says_why(self) -> None:
        github.pull.return_value = pull(50, 9, mergeable="CONFLICTING")
        with mock.patch.object(sys, "argv", ["feed.py", "--dry-run"]):
            self.assertEqual(feed.main(), 0)
        self.assertIn("would start rework of #50 for card #9 (conflicts with the base branch)",
                      (self.state.cfg.state / "logs" / "feed.log").read_text())

    def test_unreadable_required_checks_start_nothing(self) -> None:
        github.required_checks.side_effect = GhError("no required status checks found on main")
        self.assertEqual(feed.main(), 1)
        self.assertEqual(self.started, [])

    def test_rework_starts_before_new_cards_and_bugs_before_others(self) -> None:
        self.assertEqual(feed.main(), 0)
        self.assertEqual([(l.card, l.rework_pr) for l in self.started], [(9, 50), (2, None), (1, None)])

    def test_an_unreadable_pull_request_list_starts_nothing_and_exits_non_zero(self) -> None:
        github.open_pulls.side_effect = GhError("gh api graphql failed: HTTP 502")
        self.assertEqual(feed.main(), 1)
        self.assertEqual(self.started, [])
        self.assertIn("FAILED — gh api graphql failed", (self.state.cfg.state / "logs" / "feed.log").read_text())

    def test_an_unreadable_worker_record_starts_nothing(self) -> None:
        harness.running_workers.side_effect = StateError("the worker record 7.json could not be read")
        self.assertEqual(feed.main(), 1)
        self.assertEqual(self.started, [])

    def test_an_unreadable_pull_request_starts_nothing(self) -> None:
        github.pull.side_effect = GhError("#50 could not be read")
        self.assertEqual(feed.main(), 1)
        self.assertEqual(self.started, [])

    def test_a_malformed_pins_file_starts_nothing(self) -> None:
        self.state.cfg.pins.write_text("{")
        self.assertEqual(feed.main(), 1)
        self.assertEqual(self.started, [])

    def test_a_card_closed_since_the_milestone_read_is_never_started(self) -> None:
        """#905: its pull request merged between the milestone read and the pull request read, so the card read open
        and unclaimed; GitHub had not closed the issue yet either. A fresh read before the launch stops it."""
        self.state.github.closed_by[2] = 914
        self.state.github.issue(9, state="closed")
        feed.tick()
        self.assertEqual([(l.card, l.rework_pr) for l in self.started], [(1, None)], "only the open card starts")
        log = (self.state.cfg.state / "logs" / "feed.log").read_text()
        self.assertIn("card #2 is closed by #914, merged — not started (card #2)", log)
        self.assertIn("card #9 is CLOSED — not started (rework of #50", log)
        self.assertFalse((self.state.cfg.state / "attempts" / "2.json").exists(), "no attempt is counted")

    def test_979s_shape_a_card_reopened_after_its_closer_merged_starts_and_one_not_reopened_does_not(self) -> None:
        """#1014 closed #979 at its merge; #979 was reopened as open work, and the fresh read refused it every tick
        from 23:10 because #1014 was still its closing reference. The real `closed_card`, on GitHub's answers."""
        from scripts import common

        def answer(reopened, merged=True):
            closers = [{"number": 1014, "merged": merged, "mergedAt": "2026-11-22T19:24:27Z"}]
            return {"repository": {"issue": {
                "state": "OPEN", "closedByPullRequestsReferences": {"pageInfo": {"hasNextPage": False},
                                                                     "nodes": closers},
                "timelineItems": {"nodes": [{"createdAt": t} for t in reopened]}}}}

        answers = {1: answer([], merged=False), 2: answer(["2026-11-22T19:56:20Z"]), 9: answer([])}
        graphql = common.graphql

        def read(query, **kw):
            return answers[kw["n"]] if query == github.CARD_STATE else graphql(query, **kw)

        with mock.patch.object(github, "closed_card", REAL_CLOSED_CARD), \
                mock.patch.object(common, "graphql", side_effect=read):
            feed.tick()
        self.assertEqual(sorted((l.card, l.rework_pr) for l in self.started), [(1, None), (2, None)])
        log = (self.state.cfg.state / "logs" / "feed.log").read_text()
        self.assertIn("card #9 is closed by #1014, merged — not started (rework of #50", log)
        self.assertNotIn("card #2 is closed", log)

    def test_a_dry_run_starts_nothing(self) -> None:
        with mock.patch.object(sys, "argv", ["feed.py", "--dry-run"]):
            self.assertEqual(feed.main(), 0)
        self.assertEqual(self.started, [])
        self.assertIn("would start rework of #50", (self.state.cfg.state / "logs" / "feed.log").read_text())

    def test_a_tick_that_fills_the_limit_logs_its_launches_before_the_wip_note(self) -> None:
        """#3: five cards start, then the sixth is held — the WIP line comes after the five, not above them."""
        import dataclasses
        from scripts import common

        common._CONFIG = dataclasses.replace(self.state.cfg, wip_limit=5)  # this test's own limit, not lane.json's
        github.milestone_cards.return_value = [card(n) for n in range(780, 786)]
        github.open_pulls.return_value = []
        with mock.patch.object(sys, "argv", ["feed.py", "--dry-run"]):
            self.assertEqual(feed.main(), 0)
        lines = (self.state.cfg.state / "logs" / "feed.log").read_text().splitlines()
        starts = [i for i, line in enumerate(lines) if "would start card" in line]
        wip = [i for i, line in enumerate(lines) if "WIP 5 of 5" in line]
        self.assertEqual(len(starts), 5)
        self.assertEqual(len(wip), 1)
        self.assertGreater(wip[0], max(starts), "the WIP note must follow the launches it explains")

    def test_only_the_worker_identitys_pull_requests_are_read_in_full(self) -> None:
        github.open_pulls.return_value = [pull(50, 9), pull(60, 3, author="someone")]
        feed.main()
        self.assertEqual([c.args[1] for c in github.pull.call_args_list], [50])
        self.assertNotIn(3, [l.card for l in self.started])


class SdkFeedTests(FeedTests):
    """lunate-lane#118: while the SDK global.json pins is missing from ~/.dotnet no worker starts, and the feeder
    says so once, not every tick."""

    def log(self) -> str:
        return (self.state.cfg.state / "logs" / "feed.log").read_text()

    def test_no_worker_starts_while_the_pinned_sdk_is_missing_and_it_is_said_once(self) -> None:
        with mock.patch.object(harness, "sdk_missing", return_value="11.0.101"):
            self.assertEqual(feed.main(), 0)
            self.assertEqual(feed.main(), 0)
        self.assertEqual(self.started, [])
        self.assertEqual(self.log().count("lane: SDK 11.0.101 missing"), 1)
        self.assertEqual(harness.idle_runs(2), 0, "nothing charged for a card that did not start")
        self.assertEqual(harness.rework_rounds(9, 50), 0)
        self.assertEqual(harness.sdk_reported(), "11.0.101")
        self.assertEqual(feed.main(), 0)  # installed
        self.assertEqual([l.card for l in self.started], [9, 2, 1])
        self.assertIn("lane: SDK 11.0.101 is no longer missing — workers start again", self.log())
        self.assertEqual(harness.sdk_reported(), "")

    def test_a_new_missing_version_is_said_again(self) -> None:
        for version in ("11.0.101", "11.0.101", "11.0.102"):
            with mock.patch.object(harness, "sdk_missing", return_value=version):
                feed.main()
        self.assertEqual(self.log().count("lane: SDK 11.0.101 missing"), 1)
        self.assertEqual(self.log().count("lane: SDK 11.0.102 missing"), 1)

    def test_a_pin_that_cannot_be_read_starts_no_worker(self) -> None:
        with mock.patch.object(harness, "sdk_missing",
                               side_effect=harness.HarnessError("origin/main:global.json is not valid JSON")):
            self.assertEqual(feed.main(), 0)
        self.assertEqual(self.started, [])
        self.assertIn("lane: the pinned .NET SDK could not be checked — no worker starts: origin/main:global.json "
                      "is not valid JSON", self.log())

    def test_a_dry_run_records_nothing(self) -> None:
        with mock.patch.object(harness, "sdk_missing", return_value="11.0.101"):
            feed.tick(dry_run=True)
        self.assertEqual(harness.sdk_reported(), "")
        self.assertIn("would not start card #2: the pinned SDK is missing", self.log())

    def test_the_digest_lists_it_under_waiting_on_you(self) -> None:
        from scripts import digest

        lines = digest.waiting_on_you(self.state.cfg, [], [], REQUIRED, {}, [], [], sdk_missing="11.0.101")
        self.assertIn("  lane: SDK 11.0.101 missing — global.json pins it; install it in ~/.dotnet", lines)


class StartTests(unittest.TestCase):
    def setUp(self) -> None:
        self.state = TempState()

    def tearDown(self) -> None:
        self.state.close()

    def test_a_started_worker_is_recorded_with_its_pid_and_argv(self) -> None:
        from scripts import cards

        fake = mock.Mock(pid=4321)
        with mock.patch.object(feed.subprocess, "Popen", return_value=fake) as popen:
            feed.start(self.state.cfg, cards.Launch(12, 99, frozenset({"area/tui"})))
        argv = popen.call_args.args[0]
        self.assertEqual(argv[-4:], ["--issue", "12", "--rework", "99"])
        record = (self.state.cfg.state / "workers" / "12.json").read_text()
        self.assertIn('"pid": 4321', record)
        self.assertIn("area/tui", record)


class UnreadableStateTests(unittest.TestCase):
    """A state folder that cannot be listed stops the tick: nothing starts on a count it could not read."""

    def setUp(self) -> None:
        self.state = TempState()
        self.started = []
        self.patches = [
            mock.patch.object(github, "milestone_cards", return_value=[card(1), card(2)]),
            mock.patch.object(github, "open_pulls", return_value=[]),
            mock.patch.object(github, "required_checks", return_value=REQUIRED),
            mock.patch.object(feed, "start", side_effect=lambda cfg, launch: self.started.append(launch) or 1),
            mock.patch.object(cleanup, "tidy"),
            mock.patch.object(sys, "argv", ["feed.py"]),
            mock.patch("sys.stdout", new=io.StringIO()),
        ]
        for patch in self.patches:
            patch.start()

    def tearDown(self) -> None:
        for patch in reversed(self.patches):
            patch.stop()
        self.state.close()

    def lock(self, name: str) -> pathlib.Path:
        folder = self.state.cfg.state / name
        folder.mkdir(parents=True, exist_ok=True)
        folder.chmod(0)
        self.addCleanup(folder.chmod, 0o755)
        return folder

    def assert_nothing_started(self, name: str) -> None:
        self.assertEqual(feed.main(), 1)
        self.assertEqual(self.started, [])
        log = (self.state.cfg.state / "logs" / "feed.log").read_text()
        self.assertIn("FAILED — the state folder", log)
        self.assertIn(name, log)

    def test_an_unreadable_attempts_folder_starts_nothing(self) -> None:
        folder = self.lock("attempts")
        with self.assertRaises(StateError):
            harness.parked_cards()
        with mock.patch.object(harness, "running_workers", return_value={}):
            self.assert_nothing_started(str(folder))

    def test_an_unreadable_workers_folder_starts_nothing(self) -> None:
        folder = self.lock("workers")
        with self.assertRaises(StateError):
            harness.running_workers()
        self.assert_nothing_started(str(folder))


if __name__ == "__main__":
    unittest.main()


class OrphanFeedTests(unittest.TestCase):
    """A, through the tick: #816's shape — a draft nobody works on — is relaunched with its idle runs counted, and
    parked with one comment at the cap; never left silent."""

    tearDown = FeedTests.tearDown

    def setUp(self) -> None:
        FeedTests.setUp(self)
        github.milestone_cards.return_value = []
        github.open_pulls.return_value = [pull(816, 780, draft=True)]
        github.pull.return_value = pull(816, 780, head="3d35f9855", draft=True,
                                        checks=(("ci-ok", "COMPLETED", "FAILURE"),))

    def test_an_orphaned_draft_is_relaunched_counting_idle_runs_then_parked_with_one_comment(self) -> None:
        from scripts import open_pr

        harness.note_attempt(780)  # #816's card ran once already with no new commit (its record this morning)
        comments = []
        with mock.patch.object(open_pr, "comment", side_effect=lambda n, body: comments.append((n, body))):
            for _ in range(4):
                self.assertEqual(feed.main(), 0)
        self.assertEqual([(l.card, l.rework_pr, l.reason) for l in self.started], [(780, 816, "orphaned draft")] * 2)
        self.assertEqual(harness.idle_runs(780), 3)
        self.assertEqual(harness.parked_details(), {780: "idle"})
        self.assertEqual(len(comments), 1)
        self.assertEqual(comments[0][0], 816)
        self.assertIn("3 worker runs in a row ended with no new commit", comments[0][1])
        log = (self.state.cfg.state / "logs" / "feed.log").read_text()
        self.assertIn("started rework of #816 for card #780 (orphaned draft)", log)
        self.assertIn("parked card #780 after 3 runs with no new commit", log)
        self.assertIn("#816 needs rework (orphaned draft) but card #780 is parked — left for a person", log)

    def test_running_workers_are_read_before_the_pull_requests(self) -> None:
        """A worker that finishes between the reads leaves its pull request ready; read the other way round, its
        stale draft would look orphaned."""
        order = []
        harness.running_workers.side_effect = lambda: order.append("running") or {}
        github.open_pulls.side_effect = lambda cfg: order.append("pulls") or [pull(816, 780, draft=True)]
        feed.decide_all(self.state.cfg)
        self.assertEqual(order[:2], ["running", "pulls"])


class NeedsPersonFeedTests(unittest.TestCase):
    setUp, tearDown = FeedTests.setUp, FeedTests.tearDown

    def test_the_reviewers_needs_person_parks_the_card_with_its_reason_and_starts_nothing(self) -> None:
        from scripts import open_pr

        github.milestone_cards.return_value = []
        github.pull.return_value = pull(50, 9, reviews=[review(
            "CHANGES_REQUESTED", body="NEEDS-PERSON: check 2 needs the maintainer to choose the wire format")])
        comments = []
        with mock.patch.object(open_pr, "comment", side_effect=lambda n, body: comments.append((n, body))):
            self.assertEqual(feed.main(), 0)
            self.assertEqual(feed.main(), 0)
        self.assertEqual(self.started, [])
        self.assertEqual(harness.parked_info(),
                         {9: ("person", "check 2 needs the maintainer to choose the wire format")})
        self.assertEqual(harness.rework_rounds(9, 50), 0, "no round spent")
        self.assertEqual(len(comments), 1)
        self.assertEqual(comments[0][0], 50)
        self.assertIn("The review of #50 says it needs a person: check 2 needs the maintainer", comments[0][1])
        log = (self.state.cfg.state / "logs" / "feed.log").read_text()
        self.assertIn("parked card #9 — the review of #50 says NEEDS-PERSON: check 2", log)
        self.assertIn("#50 needs rework (needs a person: check 2", log)


class PersonOutranksFeedTests(unittest.TestCase):
    setUp, tearDown = FeedTests.setUp, FeedTests.tearDown

    def test_813s_shape_is_not_reworked_and_is_enqueued(self) -> None:
        from scripts import open_pr

        github.milestone_cards.return_value = []
        github.open_pulls.return_value = [pull(813, 794)]
        github.pull.return_value = pull(813, 794, head="5809330d1", node_id="PR_813", reviews=[
            review("DISMISSED", commit="5809330d1"), review("APPROVED", commit="5809330d1", author="a-maintainer")])
        with mock.patch.object(open_pr, "enqueue", return_value={"state": "QUEUED", "position": 1}) as enqueue:
            self.assertEqual(feed.main(), 0)
        self.assertEqual(self.started, [])
        enqueue.assert_called_once_with(813, "PR_813", "5809330d1")
        self.assertIn("enqueued #813", (self.state.cfg.state / "logs" / "feed.log").read_text())


class WaitsOnFeedTests(unittest.TestCase):
    """A slice started before its predecessor (S3 #820 on card #751, blocked by #749 and #750): its armed pull
    request is disarmed, and an approved one is not re-armed while the blockers are open."""

    setUp, tearDown = FeedTests.setUp, FeedTests.tearDown

    def test_820s_shape_is_disarmed_and_not_rearmed_until_its_blockers_close(self) -> None:
        from scripts import open_pr

        github.milestone_cards.return_value = []
        github.open_pulls.return_value = [pull(820, 751)]
        github.pull.return_value = pull(820, 751, node_id="PR_820", auto_merge=True, waits_on=(749, 750))
        with mock.patch.object(open_pr, "disarm") as disarm, \
                mock.patch.object(open_pr, "enqueue", return_value={"state": "QUEUED", "position": 1}) as rearm:
            with mock.patch.object(sys, "argv", ["feed.py", "--dry-run"]):
                self.assertEqual(feed.main(), 0)
            disarm.assert_not_called()
            self.assertEqual(feed.main(), 0)
            disarm.assert_called_once_with(820, "PR_820")
            github.pull.return_value = pull(820, 751, node_id="PR_820", reviews=[review("APPROVED")],
                                            waits_on=(749,))
            self.assertEqual(feed.main(), 0)
            rearm.assert_not_called()
            github.pull.return_value = pull(820, 751, node_id="PR_820", reviews=[review("APPROVED")])
            self.assertEqual(feed.main(), 0)
            rearm.assert_called_once_with(820, "PR_820", "h1")
        log = (self.state.cfg.state / "logs" / "feed.log").read_text()
        self.assertIn("would turn auto-merge off on #820: card #751 waits on #749, #750", log)
        self.assertIn("turned auto-merge off on #820: card #751 waits on #749, #750", log)


class QueueEjectionFeedTests(unittest.TestCase):
    """The merge queue removed an approved worker pull request at its head (2026-11-13's shapes): infra is
    re-enqueued at most twice per head, then 'stuck in queue'; a conflict or a real failure is a rework."""

    setUp, tearDown = FeedTests.setUp, FeedTests.tearDown

    def ejected(self, number, kind, at, head="h1", **over):
        jobs = {"real": ("verify (macos-latest, 2/4)", 132055913825, ("Verify (bash)",))}.get(kind, ("", 0, ()))
        reason = "merge_conflict" if kind == "conflict" or over.pop("conflict", False) else "failed_checks"
        e = github.Ejection(kind, reason, at, "w", 43474820240, *jobs)
        github.milestone_cards.return_value = []
        github.open_pulls.return_value = [pull(number, 3, head=head)]
        github.pull.return_value = pull(number, 3, head=head, node_id=f"PR_{number}", reviews=[review("APPROVED", commit=head)],
                                        queue_removal=reason, queue_removed_at=at, ejection=e, **over)

    def tick(self, dry_run=False):
        argv = ["feed.py", "--dry-run"] if dry_run else ["feed.py"]
        with mock.patch.object(sys, "argv", argv):
            self.assertEqual(feed.main(), 0)

    def log(self):
        return (self.state.cfg.state / "logs" / "feed.log").read_text()

    def test_824_infra_is_re_enqueued_twice_per_head_then_stuck_in_queue(self) -> None:
        from scripts import open_pr

        with mock.patch.object(open_pr, "enqueue", return_value={"state": "QUEUED", "position": 1}) as enqueue:
            self.ejected(824, "infra", "2026-11-13T18:11:07Z")
            self.tick(dry_run=True)
            enqueue.assert_not_called()
            self.tick()
            self.tick()  # the same removal again (the read raced the enqueue): acted on once
            enqueue.assert_called_once_with(824, "PR_824", "h1")
            self.ejected(824, "infra", "2026-11-13T19:00:00Z")
            self.tick()
            self.assertEqual(enqueue.call_count, 2)
            self.ejected(824, "infra", "2026-11-13T20:00:00Z")
            self.tick()
            self.tick()
            self.assertEqual(enqueue.call_count, 2, "a third removal at the same head is left for a person")
            self.ejected(824, "infra", "2026-11-13T21:00:00Z", head="h2")
            self.tick()
            self.assertEqual(enqueue.call_count, 3, "a new head starts over")
        self.assertEqual(self.started, [], "infra is never a rework")
        self.assertEqual(harness.queue_events(0), ["re-enqueued #824 (infra)", "re-enqueued #824 (infra)",
                                                   "stuck in queue #824 (infra, 2 re-enqueues at h1)",
                                                   "re-enqueued #824 (infra)"])
        log = self.log()
        self.assertIn("would re-enqueue #824 was removed from the merge queue at h1 (failed_checks: w)", log)
        self.assertIn("re-enqueued #824 was removed from the merge queue at h1 (failed_checks: w) — 1 of 2 on this head", log)
        self.assertIn("stuck in queue: re-enqueued 2 times on this head already, left for a person", log)

    def test_829_and_827_mergeable_again_are_re_enqueued_saying_which(self) -> None:
        from scripts import open_pr

        with mock.patch.object(open_pr, "enqueue", return_value={"state": "QUEUED", "position": 1}) as enqueue:
            self.ejected(829, "infra", "2026-11-13T17:38:36Z")
            self.tick()
            self.ejected(827, "infra", "2026-11-13T17:38:36Z", conflict=True)
            self.tick()
        self.assertEqual([c.args[0] for c in enqueue.call_args_list], [829, 827])
        self.assertEqual(harness.queue_events(0), ["re-enqueued #829 (infra)",
                                                   "re-enqueued #827 (queue conflict, mergeable now)"])

    def test_827_unmergeable_is_a_rework_saying_queue_conflict(self) -> None:
        from scripts import open_pr

        with mock.patch.object(open_pr, "enqueue") as enqueue:
            self.ejected(827, "conflict", "2026-11-13T17:38:36Z", mergeable="CONFLICTING")
            self.tick()
        enqueue.assert_not_called()
        self.assertEqual([(l.card, l.rework_pr, l.reason) for l in self.started], [(3, 827, "queue conflict")])
        self.assertEqual(harness.queue_events(0), ["rework #827 (queue conflict)"])

    def test_a_real_queue_failure_is_a_rework_naming_the_job(self) -> None:
        self.ejected(815, "real", "2026-11-13T18:20:00Z")
        self.tick()
        self.assertEqual([(l.rework_pr, l.reason) for l in self.started],
                         [(815, "queue failure: verify (macos-latest, 2/4)")])
        self.assertEqual(harness.queue_events(0), ["rework #815 (queue failure: verify (macos-latest, 2/4))"])

    # lunate-lane#115: #1170 (card #1157) went back to a worker at 09:10 and again at 12:40 for the one `tree-checks`
    # removal of 378deecda; the first run had delivered nothing (its ref write was refused, lunate-lane#113)
    AT_1170 = "2026-12-13T08:58:41Z"
    FAILURE_1170 = "queue failure: verify (macos-latest, 2/4)"

    def test_115_a_queue_failure_is_reworked_once_per_removal_of_its_head(self) -> None:
        self.ejected(1170, "real", self.AT_1170, head="378deecda")
        self.tick()
        self.assertEqual([(l.rework_pr, l.reason) for l in self.started], [(1170, self.FAILURE_1170)])
        self.assertEqual(harness.ejection_reworks(), {(1170, "378deecda", self.AT_1170)})
        self.tick()  # the run ended, the head did not move, the same removal stands
        self.tick(dry_run=True)
        self.assertEqual(len(self.started), 1, "not again for the same removal of the same head")
        self.assertIn(f"#1170: its {self.FAILURE_1170} at 378deecd (removed {self.AT_1170}) was reworked once already "
                      "— not again, left for a person", self.log())
        self.assertEqual(harness.queue_events(0), [f"rework #1170 ({self.FAILURE_1170})"])

    def test_115_a_new_removal_of_the_same_head_is_reworked_again(self) -> None:
        self.ejected(1170, "real", self.AT_1170, head="378deecda")
        self.tick()
        self.ejected(1170, "real", "2026-12-13T11:30:00Z", head="378deecda")
        self.tick()
        self.assertEqual([l.rework_pr for l in self.started], [1170, 1170])

    def test_115_after_a_rework_pushed_a_new_head_the_old_removal_triggers_nothing(self) -> None:
        """#1170's 12:52 push of 04de35010: the removal at 08:58 predates the head's commit, so it is history."""
        removal = {"queueRemoval": {"nodes": [{"createdAt": self.AT_1170, "reason": "failed_checks",
                                               "actor": {"__typename": "Bot", "login": "github-merge-queue"}}]}}
        self.assertEqual(github._queue_removal(removal, {"committedDate": "2026-12-13T08:31:00Z"})["at"], self.AT_1170)
        self.assertEqual(github._queue_removal(removal, {"committedDate": "2026-12-13T12:52:00Z"}),
                         {"reason": "", "at": "", "person": ""})
        self.ejected(1170, "real", self.AT_1170, head="378deecda")
        self.tick()
        github.pull.return_value = pull(1170, 3, head="04de35010", node_id="PR_1170",
                                        reviews=[review("APPROVED", commit="04de35010")])
        from scripts import open_pr

        with mock.patch.object(open_pr, "enqueue", return_value={"state": "QUEUED", "position": 1}) as enqueue:
            self.tick()
        self.assertEqual(len(self.started), 1, "no rework for the old removal")
        enqueue.assert_called_once_with(1170, "PR_1170", "04de35010")

    def test_115_a_run_that_delivered_nothing_through_the_lanes_fault_hands_the_removal_back(self) -> None:
        from scripts import common, dispatch_card, worker

        def launch_failure():
            harness.note_launch_failure(3, "the worktree is held by another")

        def ref_refused():
            charged = harness.attempts(3)["charged"]
            harness.note_launched(3)
            harness.note_ref_refused(3, charged, f"{harness.REF_REFUSED}: fatal: cannot lock ref 'HEAD'")

        def push_failed():
            harness.note_launched(3)
            worker.push_failed(self.state.cfg, 3, 1170, "the push mirror could not be updated", True, False,
                               "worker-3")

        def died():
            def dies(cfg, number, rework_pr):
                harness.note_launched(number)
                raise common.LaneError("the brief could not be written")

            with mock.patch.object(harness, "live_pid", return_value=99999999), \
                    mock.patch.object(os, "getpid", return_value=99999999), \
                    mock.patch.object(dispatch_card, "card", return_value={"labels": []}), \
                    mock.patch.object(worker, "drive", side_effect=dies), \
                    mock.patch.object(harness, "clear_worker"), \
                    mock.patch.object(sys, "argv", ["worker.py", "--issue", "3", "--rework", "1170"]):
                self.assertEqual(worker.main(), 1)

        def stopped():  # SIGTERM: exit_on_signals turns it into SystemExit
            def killed(cfg, number, rework_pr):
                harness.note_launched(number)
                raise SystemExit(143)

            with mock.patch.object(harness, "live_pid", return_value=99999999), \
                    mock.patch.object(os, "getpid", return_value=99999999), \
                    mock.patch.object(worker, "drive", side_effect=killed), \
                    mock.patch.object(harness, "exit_on_signals"), \
                    mock.patch.object(harness, "clear_worker"), \
                    mock.patch.object(sys, "argv", ["worker.py", "--issue", "3", "--rework", "1170"]), \
                    self.assertRaises(SystemExit):
                worker.main()

        def vanished():  # killed outright: the feeder finds its record with a dead pid
            harness.record_worker(3, 99999999, frozenset(), 1170)
            with mock.patch.object(harness, "reap_session"):
                harness.running_workers.side_effect = None
                self.assertEqual(REAL_RUNNING_WORKERS(), {})

        for what, end in (("launch failure", launch_failure), ("refused ref write", ref_refused),
                          ("failed push", push_failed), ("death", died), ("signal", stopped),
                          ("vanished driver", vanished)):
            with self.subTest(what):
                for path in [*(self.state.cfg.state / "ejection-reworks").glob("*.json"),
                             *(self.state.cfg.state / "attempts").glob("*.json")]:
                    path.unlink()  # each case from a fresh card: idle runs would park it by the third
                self.started.clear()
                self.ejected(1170, "real", self.AT_1170, head="378deecda")
                self.tick()
                self.assertEqual(len(self.started), 1)
                end()
                self.assertEqual(harness.ejection_reworks(), frozenset(), "handed back")
                self.tick()
                self.assertEqual(len(self.started), 2, "the same removal is reworked again")

    def test_115_the_workers_own_brief_still_names_the_failure_while_the_record_is_held(self) -> None:
        self.ejected(1170, "real", self.AT_1170, head="378deecda")
        self.tick()
        p = github.pull.return_value
        self.assertEqual(github.stuck_reason(p, REQUIRED, "lunate-reviewer[bot]", harness.reran()), self.FAILURE_1170)
        self.assertIsNone(github.stuck_reason(p, REQUIRED, "lunate-reviewer[bot]", harness.reran(),
                                              harness.ejection_reworks()))

    def test_115_records_of_closed_pull_requests_are_pruned(self) -> None:
        harness.note_ejection_rework(3, 1170, "378deecda", self.AT_1170)
        harness.note_ejection_rework(4, 1171, "dc80b5bf", self.AT_1170)
        self.assertEqual(harness.prune_ejection_reworks([1171]), 1)
        self.assertEqual(harness.ejection_reworks(), {(1171, "dc80b5bf", self.AT_1170)})

    def test_not_re_enqueued_while_its_card_runs_or_is_parked_or_a_person_took_it_out_or_still_pending(self) -> None:
        from scripts import open_pr

        with mock.patch.object(open_pr, "enqueue") as enqueue:
            for over, running in ((dict(), {3: frozenset()}), (dict(dequeued_by="a-maintainer"), {}),
                                  (dict(disarmed_by="a-maintainer"), {}), (dict(waits_on=(749,)), {})):
                with self.subTest(over=over):
                    harness.running_workers.return_value = running
                    self.ejected(824, "infra", "2026-11-13T18:11:07Z", **over)
                    self.tick()
            harness.running_workers.return_value = {}
            self.ejected(827, "pending", "2026-11-13T17:38:36Z", conflict=True, mergeable="UNKNOWN")
            self.tick()
            harness.park(3, "manual", "test")
            self.ejected(824, "infra", "2026-11-13T18:11:07Z")
            self.tick()
        enqueue.assert_not_called()
        self.assertEqual(self.started, [])

    def test_a_failed_enqueue_fails_the_tick_by_name_and_the_removal_still_counts(self) -> None:
        from scripts import open_pr

        with mock.patch.object(open_pr, "enqueue", side_effect=open_pr.OpenPrError("#824 is not in the merge queue")):
            self.ejected(824, "infra", "2026-11-13T18:11:07Z")
            self.assertEqual(feed.main(), 1)
        self.assertEqual(harness.requeues(824, "h1"), ("2026-11-13T18:11:07Z",))
        self.assertIn("#824 is not in the merge queue", self.log())


class SupersededReviewTests(unittest.TestCase):
    """#843 on 2026-11-14: lunate-reviewer asked for changes at c6262afc (02:27), the maintainer approved that head
    (06:36). The lane acted on the approval, but GitHub's reviewDecision stayed CHANGES_REQUESTED, so it was never
    enqueued. Now the lane dismisses the bot's review itself, and the next tick enqueues it."""

    HEAD = "c6262afc5d"
    BOT_ID = 5900875935

    def setUp(self) -> None:
        FeedTests.setUp(self)
        self.addCleanup(FeedTests.tearDown, self)
        self.server = {self.BOT_ID: {"id": self.BOT_ID, "user": {"login": "lunate-reviewer"}, "state": "CHANGES_REQUESTED",
                                     "commit_id": self.HEAD},
                       77: {"id": 77, "user": {"login": "wdaniel1993"}, "state": "APPROVED", "commit_id": self.HEAD}}
        self.calls = []
        self.writers = {"wdaniel1993"}
        from scripts import identity, open_pr
        for patch in (mock.patch.object(identity, "installation_token", return_value="t"),
                      mock.patch.object(common, "rest", side_effect=self.rest),
                      mock.patch.object(github, "can_write", side_effect=lambda cfg, who: who in self.writers),
                      mock.patch.object(open_pr, "enqueue", return_value={"state": "QUEUED", "position": 1})):
            patch.start()
            self.addCleanup(patch.stop)
        self.enqueue = open_pr.enqueue
        self.shape()

    def rest(self, token, method, path, payload=None):
        self.calls.append((method, path, payload))
        review_id = int(path.split("/reviews/")[1].split("/")[0])
        if method == "PUT":
            self.server[review_id]["state"] = "DISMISSED"
            return {}
        return dict(self.server[review_id])

    def shape(self):
        """#843 as the feeder reads it from what GitHub holds now (the bot's review first, then the person's)."""
        from scripts.github import Review
        reviews = [Review(s["user"]["login"], s["state"], s["commit_id"], "", i) for i, s in self.server.items()]
        decision = "APPROVED" if self.server[self.BOT_ID]["state"] == "DISMISSED" else "CHANGES_REQUESTED"
        github.milestone_cards.return_value = []
        github.open_pulls.return_value = [pull(843, 831, head=self.HEAD)]
        github.pull.return_value = pull(843, 831, head=self.HEAD, node_id="PR_843", reviews=reviews,
                                        review_decision=decision)

    def log(self):
        return (self.state.cfg.state / "logs" / "feed.log").read_text()

    def test_843s_bot_review_is_dismissed_and_the_next_tick_enqueues_it(self) -> None:
        self.assertEqual(github.superseded_by_person(github.pull.return_value, "lunate-reviewer"),
                         ("wdaniel1993", (self.BOT_ID,)))
        self.assertEqual(feed.main(), 0)
        self.assertEqual(self.server[self.BOT_ID]["state"], "DISMISSED")
        self.assertEqual(self.server[77]["state"], "APPROVED", "the person's review is never touched")
        put = [c for c in self.calls if c[0] == "PUT"]
        self.assertEqual(put, [("PUT", f"/repos/lunate-agent/lunate/pulls/843/reviews/{self.BOT_ID}/dismissals",
                                {"message": "Superseded by the maintainer's approval at the current head",
                                 "event": "DISMISS"})])
        self.enqueue.assert_not_called()  # GitHub still read CHANGES_REQUESTED on this tick's read
        self.assertIn(f"dismissed lunate-reviewer's request for changes on #843 at c6262afc (review {self.BOT_ID}): "
                      "Superseded by the maintainer's approval at the current head — @wdaniel1993 approved it", self.log())
        self.shape()  # the next tick reads the dismissal and GitHub's APPROVED
        self.assertEqual(feed.main(), 0)
        self.enqueue.assert_called_once_with(843, "PR_843", self.HEAD)
        self.assertEqual(len([c for c in self.calls if c[0] == "PUT"]), 1, "dismissed once")

    def test_never_without_write_access_and_never_in_a_dry_run(self) -> None:
        with mock.patch.object(sys, "argv", ["feed.py", "--dry-run"]):
            self.assertEqual(feed.main(), 0)
        self.assertIn(f"would dismiss lunate-reviewer's request for changes on #843 at c6262afc (review {self.BOT_ID})",
                      self.log())
        self.writers = set()
        self.assertEqual(feed.main(), 0)
        self.assertEqual([c for c in self.calls if c[0] == "PUT"], [])
        self.assertIn("@wdaniel1993 approved after it but has no write access", self.log())

    def test_never_the_other_way_round(self) -> None:
        from scripts.github import Review
        bot, person = "lunate-reviewer", "wdaniel1993"
        # the bot asked for changes after the person approved: nothing supersedes it
        later = pull(843, 831, head="h", reviews=[Review(person, "APPROVED", "h", "", 1), Review(bot, "CHANGES_REQUESTED", "h", "", 2)])
        self.assertEqual(github.superseded_by_person(later, bot), ("", ()))
        # a person's request for changes is never the bot's to dismiss, whatever the bot says after it
        theirs = pull(843, 831, head="h", reviews=[Review(person, "CHANGES_REQUESTED", "h", "", 1), Review(bot, "APPROVED", "h", "", 2),
                                                   Review("someone", "APPROVED", "h", "", 3)])
        self.assertEqual(github.superseded_by_person(theirs, bot), ("", ()))
        # an older head's standing request for changes goes too (#839); a person's at an older head never does
        old = pull(843, 831, head="h2", reviews=[Review(bot, "CHANGES_REQUESTED", "h1", "", 1),
                                                 Review(person, "CHANGES_REQUESTED", "h1", "", 3),
                                                 Review(person, "APPROVED", "h2", "", 2)])
        self.assertEqual(github.superseded_by_person(old, bot), (person, (1,)))
        # a review that GitHub says is not the bot's standing request at this head is left, even if the read said so
        self.server[self.BOT_ID]["user"] = {"login": person}
        self.assertEqual(feed.main(), 0)
        self.assertEqual([c for c in self.calls if c[0] == "PUT"], [])
        self.assertIn(f"left review {self.BOT_ID} on #843", self.log())

    def test_a_refused_dismissal_is_logged_and_the_tick_goes_on(self) -> None:
        def refuse(token, method, path, payload=None):
            if method == "PUT":
                raise common.ApiError(f"GitHub refused PUT {path} (403): Resource not accessible by integration")
            return self.rest(token, method, path, payload)

        common.rest.side_effect = refuse
        self.assertEqual(feed.main(), 0)
        self.assertIn("FAILED to dismiss lunate-reviewer's request for changes on #843 at c6262afc after "
                      "@wdaniel1993's approval — GitHub refused PUT", self.log())


class Shape839Tests(unittest.TestCase):
    """#839 (card #624), 2026-11-14. lunate-reviewer asked for changes at 9817096fa (01:24Z) and at 64a8aec75
    (07:37Z), the head; the maintainer approved 64a8aec75 at 12:33Z. GitHub's reviewDecision stayed
    CHANGES_REQUESTED because of the older head's review; the maintainer dismissed both by hand at 12:40:13Z, one
    second before the feeder's own call, which GitHub refused as already dismissed. And #624's newest Decision
    appeared at 12:22:33Z, after #839's last commit (07:06:48Z): approved and clean, it would have merged without it."""

    HEAD, OLD = "64a8aec75e", "9817096fa1"

    def setUp(self) -> None:
        FeedTests.setUp(self)
        self.addCleanup(FeedTests.tearDown, self)
        from scripts import identity, open_pr
        self.server = {5900388701: {"user": {"login": "lunate-reviewer"}, "state": "CHANGES_REQUESTED", "commit_id": self.OLD},
                       5902748044: {"user": {"login": "lunate-reviewer"}, "state": "CHANGES_REQUESTED", "commit_id": self.HEAD},
                       5904348527: {"user": {"login": "wdaniel1993"}, "state": "APPROVED", "commit_id": self.HEAD}}
        self.calls, self.race = [], set()
        for patch in (mock.patch.object(identity, "installation_token", return_value="t"),
                      mock.patch.object(common, "rest", side_effect=self.rest),
                      mock.patch.object(github, "can_write", return_value=True),
                      mock.patch.object(github, "decision_trigger", return_value=("", "", "")),
                      mock.patch.object(open_pr, "enqueue", return_value={"state": "QUEUED", "position": 1}),
                      mock.patch.object(open_pr, "disarm")):
            patch.start()
            self.addCleanup(patch.stop)
        self.open_pr = open_pr
        github.milestone_cards.return_value = []
        github.open_pulls.return_value = [pull(839, 624, head=self.HEAD)]
        self.shape()

    def rest(self, token, method, path, payload=None):
        self.calls.append((method, path))
        rid = int(path.split("/reviews/")[1].split("/")[0])
        if method == "PUT":
            if rid in self.race:  # the maintainer's own dismissal landed first
                self.server[rid]["state"] = "DISMISSED"
                raise common.ApiError(f"GitHub refused PUT {path} (422): {{\"message\":\"Can not dismiss a dismissed "
                                      "pull request review\"}}")
            self.server[rid]["state"] = "DISMISSED"
            return {}
        return dict(self.server[rid])

    def shape(self, **over):
        from scripts.github import Review
        reviews = [Review(r["user"]["login"], r["state"], r["commit_id"], "", i) for i, r in self.server.items()]
        standing = any(r["state"] == "CHANGES_REQUESTED" for r in self.server.values())
        github.pull.return_value = pull(839, 624, head=self.HEAD, node_id="PR_839", reviews=reviews,
                                        review_decision="CHANGES_REQUESTED" if standing else "APPROVED",
                                        committed="2026-11-14T07:06:48Z", **over)

    def log(self):
        return (self.state.cfg.state / "logs" / "feed.log").read_text()

    def test_an_approval_of_the_head_dismisses_the_bots_reviews_on_every_head_and_never_a_persons(self) -> None:
        self.assertEqual(github.superseded_by_person(github.pull.return_value, "lunate-reviewer"),
                         ("wdaniel1993", (5900388701, 5902748044)))
        self.assertEqual(feed.main(), 0)
        self.assertEqual({k: v["state"] for k, v in self.server.items()},
                         {5900388701: "DISMISSED", 5902748044: "DISMISSED", 5904348527: "APPROVED"})
        self.assertNotIn(("PUT", "/repos/lunate-agent/lunate/pulls/839/reviews/5904348527/dismissals"), self.calls)
        self.shape()
        self.assertEqual(feed.main(), 0)
        self.open_pr.enqueue.assert_called_once_with(839, "PR_839", self.HEAD)

    def test_already_dismissed_by_someone_else_is_done_not_failed(self) -> None:
        self.race = {5902748044}
        self.assertEqual(feed.main(), 0)
        log = self.log()
        self.assertNotIn("FAILED", log)
        self.assertIn("review 5902748044 on #839 was dismissed by someone else meanwhile — done", log)
        self.assertEqual(self.server[5900388701]["state"], "DISMISSED", "the other one still goes")
        self.server[5900388701]["state"] = "DISMISSED"  # read as dismissed before the call: nothing to do
        self.shape()
        self.calls.clear()
        self.assertEqual(feed.main(), 0)
        self.assertEqual([c for c in self.calls if c[0] == "PUT"], [])

    def test_a_decision_newer_than_the_last_commit_reworks_and_is_never_enqueued_first(self) -> None:
        for review_id in self.server:
            if self.server[review_id]["user"]["login"] == "lunate-reviewer":
                self.server[review_id]["state"] = "DISMISSED"
        self.shape(auto_merge=True)  # approved, green, clean, armed: it would have merged
        newest = ("- 2026-11-14 (afternoon): The rerun is done and verified: rerun-624-bosgame-2 on Bosgame, 20/20 "
                  "resolved counts reconciled with their report.json.")
        github.decision_trigger.return_value = (newest, "", "")
        self.assertEqual(feed.main(), 0)
        self.open_pr.enqueue.assert_not_called()
        self.open_pr.disarm.assert_called_once_with(839, "PR_839")
        self.assertEqual([(l.card, l.rework_pr) for l in self.started], [(624, 839)])
        self.assertTrue(self.started[0].reason.startswith("a Decision newer than its last commit: - 2026-11-14 (afternoon)"))
        self.assertIn("has a Decision newer than 64a8aec7", self.log())


class Shape1089Tests(unittest.TestCase):
    """#1092 (card #1089), 2026-12-02. lunate-reviewer asked for changes at a62038957 (08:36Z); the maintainer
    recorded a binding Decision that the change is not to be made and dismissed the review. Nothing changed after
    that, but the Decision was newer than the head commit, so the feeder sent #1092 back to a worker three times
    (21:30, 21:40, 21:50): each session had nothing to change, made no commit, and the card parked as idle. With
    the newest verdict dismissed and no newer review, the next step is a review, not a rework."""

    HEAD = "a6203895700"
    DECISION = ("- **2026-12-02 (maintainer, binding):** the stale **Purpose** line in the doc-search spec stands, "
                "and the review's one blocking item is withdrawn")

    def setUp(self) -> None:
        FeedTests.setUp(self)
        self.addCleanup(FeedTests.tearDown, self)
        from scripts import open_pr
        self.settled = []
        for patch in (mock.patch.object(github, "decision_trigger", return_value=(self.DECISION, "", "")),
                      mock.patch.object(open_pr, "_worker_token", return_value="t"),
                      mock.patch.object(open_pr, "_settle", side_effect=lambda *a, **k: self.settled.append((a, k)))):
            patch.start()
            self.addCleanup(patch.stop)
        github.milestone_cards.return_value = [card(1089, "area/process")]
        github.open_pulls.return_value = [pull(1092, 1089, head=self.HEAD)]

    def shape(self, *reviews, **over):
        from scripts.github import Review
        dismissed = Review("lunate-reviewer", "DISMISSED", self.HEAD, "blocking: the Purpose line", 5911,
                           "2026-12-02T08:36:44Z")
        values = dict(head=self.HEAD, node_id="PR_1092", reviews=(dismissed, *reviews), draft=True,
                      committed="2026-12-02T08:20:00Z", review_decision="REVIEW_REQUIRED")
        values.update(over)
        github.pull.return_value = pull(1092, 1089, **values)
        return github.pull.return_value

    def log(self):
        return (self.state.cfg.state / "logs" / "feed.log").read_text()

    def test_a_dismissed_verdict_with_no_new_commit_is_due_for_review_and_no_rework_is_launched(self) -> None:
        from scripts import review as review_job
        p = self.shape()
        self.assertTrue(github.review_due_after_dismissal(p, "lunate-reviewer"))
        for _ in range(3):  # each tick: never a worker, so never an idle run and never the idle park
            self.assertEqual(feed.main(), 0)
        self.assertEqual(self.started, [])
        self.assertEqual(harness.idle_runs(1089), 0)
        self.assertEqual(harness.parked_cards(), frozenset())
        (args, kwargs), *_ = self.settled  # the draft is marked ready, auto-merge off, for the review tick
        self.assertEqual((args[1], args[2], args[3], args[5], kwargs), (1092, "PR_1092", False, self.HEAD,
                                                                         {"ready_only": True}))
        self.assertIn("#1092: its review at a6203895 was dismissed and nothing came after — due for a review, not a "
                      "rework (marked ready for it)", self.log())
        self.assertIn("marked #1092 ready at a6203895 (its verdict was dismissed, nothing newer), auto-merge off",
                      self.log())
        ready = self.shape(draft=False)
        self.assertIsNone(review_job.skip_reason(ready, REQUIRED, {}, "lunate-reviewer"), "the review is due")

    def test_a_ready_one_is_left_for_the_review_tick_without_marking_anything(self) -> None:
        self.shape(draft=False)
        self.assertEqual(feed.main(), 0)
        self.assertEqual((self.started, self.settled), ([], []))

    def test_a_commit_after_the_dismissed_review_is_the_ordinary_rule_again(self) -> None:
        p = self.shape(head="b" * 11)  # the dismissed review is on the older head
        github.open_pulls.return_value = [p]
        self.assertFalse(github.review_due_after_dismissal(p, "lunate-reviewer"))
        self.assertEqual(feed.main(), 0)
        self.assertEqual([(l.card, l.rework_pr) for l in self.started], [(1089, 1092)])
        self.assertTrue(self.started[0].reason.startswith("a Decision newer than its last commit"))

    def test_a_conflict_still_goes_to_a_worker(self) -> None:
        self.shape(draft=False, mergeable="CONFLICTING")
        self.assertEqual(feed.main(), 0)
        self.assertEqual([(l.card, l.rework_pr, l.reason) for l in self.started], [(1089, 1092, github.CONFLICT)])

    def test_an_approval_after_the_dismissal_left_a_draft_by_a_rework_is_marked_ready_not_reworked(self) -> None:
        """22:38–22:46: the re-review approved a62038957 at 21:39:59Z; the rework started at 21:40 on the Decision
        made it a draft again. The approval was written after the Decision (no Decision rework), and an approved
        draft is not an orphan: marked ready, then enqueued like any approved pull request."""
        from scripts.github import Review
        approved = Review("lunate-reviewer", "APPROVED", self.HEAD, "approve", 5913, "2026-12-02T21:39:59Z")
        p = self.shape(approved)
        github.decision_trigger.return_value = ("", "", "")  # the approval was submitted after it appeared (test_github)
        self.assertEqual(github.ready_without_worker(p, "lunate-reviewer"), "approved at a6203895")
        self.assertEqual(feed.main(), 0)
        self.assertEqual(self.started, [])
        self.assertEqual(self.settled[0][0][1], 1092)
        self.assertIn("#1092 is a draft approved at a6203895 — marked ready, not reworked", self.log())

    def test_a_draft_with_no_verdict_at_its_head_is_still_an_orphan(self) -> None:
        p = self.shape(reviews=())
        self.assertEqual(github.ready_without_worker(p, "lunate-reviewer"), "")
        github.decision_trigger.return_value = ("", "", "")
        self.assertEqual(feed.main(), 0)
        self.assertEqual([(l.card, l.reason) for l in self.started], [(1089, "orphaned draft")])
        self.assertEqual(self.settled, [])

    def test_a_persons_review_after_the_dismissal_is_newer_so_the_rule_does_not_apply(self) -> None:
        from scripts.github import Review
        p = self.shape(Review("wdaniel1993", "COMMENTED", self.HEAD, "see the Decision", 5912, "2026-12-02T20:40:00Z"))
        self.assertFalse(github.review_due_after_dismissal(p, "lunate-reviewer"))


class DecisionApproval96Tests(unittest.TestCase):
    """lunate-lane#96, from #1089 (2026-12-02): the Decision "the Purpose line stands" asked for no change, but it
    was newer than #1092's head commit, so the feeder sent the approved pull request back to a worker; with nothing
    to do each run made no commit and the card parked as idle. A Decision is handled once the head carries an
    approval newer than it: no rework, and the run log names the approval. With no approval after it, it reworks."""

    HEAD = "a6203895700"
    DECISION = "- 2026-12-02 (maintainer, binding): the stale Purpose line in the doc-search spec stands"

    def setUp(self) -> None:
        FeedTests.setUp(self)
        self.addCleanup(FeedTests.tearDown, self)
        from scripts import open_pr
        for patch in (mock.patch.object(github, "decision_times", return_value=[(self.DECISION, "2026-12-02T20:30:00Z")]),
                      mock.patch.object(github, "decision_answer", return_value=""),
                      mock.patch.object(open_pr, "enqueue", return_value={"state": "QUEUED", "position": 1}),
                      mock.patch.object(open_pr, "disarm")):
            patch.start()
            self.addCleanup(patch.stop)
        github.milestone_cards.return_value = [card(1089, "area/process")]
        github.open_pulls.return_value = [pull(1092, 1089, head=self.HEAD)]

    def shape(self, *reviews, **over):
        github.pull.return_value = pull(1092, 1089, head=self.HEAD, node_id="PR_1092", reviews=reviews,
                                        committed="2026-12-02T08:20:00Z", **over)

    def log(self):
        return (self.state.cfg.state / "logs" / "feed.log").read_text()

    def test_a_decision_with_a_newer_approval_launches_no_rework_and_parks_nothing(self) -> None:
        from scripts.github import Review
        self.shape(Review("lunate-reviewer", "DISMISSED", self.HEAD, "blocking", 5911, "2026-12-02T08:36:44Z"),
                   Review("lunate-reviewer", "APPROVED", self.HEAD, "approve", 5913, "2026-12-02T21:39:59Z"),
                   in_queue=True, auto_merge=True)
        for _ in range(3):
            self.assertEqual(feed.main(), 0)
        self.assertEqual(self.started, [])
        self.assertEqual((harness.idle_runs(1089), harness.parked_cards()), (0, frozenset()))
        from scripts import open_pr
        open_pr.disarm.assert_not_called()  # left in the merge queue
        self.assertIn("#1092: its Decision needs no rework — approved at 2026-12-02T21:39:59Z by lunate-reviewer, "
                      "after - 2026-12-02 (maintainer, binding)", self.log())

    def test_a_decision_with_no_approval_after_it_still_reworks(self) -> None:
        from scripts.github import Review
        self.shape(Review("lunate-reviewer", "APPROVED", self.HEAD, "approve", 5910, "2026-12-02T09:00:00Z"))
        self.assertEqual(feed.main(), 0)
        self.assertEqual([(l.card, l.rework_pr) for l in self.started], [(1089, 1092)])
        self.assertTrue(self.started[0].reason.startswith("a Decision newer than its last commit: " + self.DECISION))
        self.assertNotIn("needs no rework", self.log())


class DecisionNoChange104Tests(unittest.TestCase):
    """lunate-lane#104, from lunate#1145 / PR #1151 (2026-12-12): the maintainer's Decision (12:23:05Z) only moved
    acceptance check 4 to `## Maintainer steps`, newer than the head 8e4c613c (committed 11:29:33Z). A worker that
    answers such a Decision with no code change ends the reworks it triggers: the feeder launches none, but the
    pull request stays unarmed and out of the queue until a review newer than the Decision. A verdict a maintainer
    dismissed with nothing after it is due for a review, never a rework, even with that Decision newer (#94)."""

    HEAD = "8e4c613c14bc"
    DECISION = "Decision (maintainer): per ADR-0048 the overlay merges disabled; acceptance check 4 moves on."
    ANSWERED = "2026-12-12T13:40:00Z"

    def setUp(self) -> None:
        FeedTests.setUp(self)
        self.addCleanup(FeedTests.tearDown, self)
        from scripts import open_pr
        self.answered = ""
        for patch in (mock.patch.object(github, "decision_times", return_value=[(self.DECISION, "2026-12-12T12:23:05Z")]),
                      mock.patch.object(github, "decision_answer", side_effect=lambda cfg, n, since: self.answered),
                      mock.patch.object(open_pr, "enqueue", side_effect=AssertionError("never enqueued here")),
                      mock.patch.object(open_pr, "disarm")):
            patch.start()
            self.addCleanup(patch.stop)
        github.milestone_cards.return_value = [card(1145, "area/core")]
        github.open_pulls.return_value = [pull(1151, 1145, head=self.HEAD)]

    def shape(self, *reviews, **over):
        values = dict(head=self.HEAD, node_id="PR_1151", reviews=reviews, committed="2026-12-12T11:29:33Z",
                      review_decision="REVIEW_REQUIRED")
        values.update(over)
        github.pull.return_value = pull(1151, 1145, **values)
        return github.pull.return_value

    def log(self):
        return (self.state.cfg.state / "logs" / "feed.log").read_text()

    def test_an_answered_decision_launches_no_rework_and_is_held_until_a_newer_review(self) -> None:
        from scripts import open_pr
        from scripts.github import Review
        old = Review("lunate-reviewer", "APPROVED", self.HEAD, "approve", 1, "2026-12-12T11:56:35Z")
        self.shape(old, auto_merge=True, review_decision="APPROVED")
        self.answered = self.ANSWERED
        for _ in range(3):
            self.assertEqual(feed.main(), 0)
        self.assertEqual(self.started, [])
        self.assertEqual((harness.idle_runs(1145), harness.fix_rounds(1145, 1151), harness.parked_cards()),
                         (0, 0, frozenset()))
        open_pr.disarm.assert_called_with(1151, "PR_1151")  # the approval from before the Decision does not land it
        self.assertIn(f"#1151: its Decision was answered with no code change at {self.ANSWERED} — no rework; it waits "
                      "on a review newer than the Decision before it is enqueued", self.log())
        self.assertIn("it is reviewed and enqueued again once approved after the Decision", self.log())

    def test_without_the_answer_the_same_decision_reworks(self) -> None:
        self.shape()
        self.assertEqual(feed.main(), 0)
        self.assertEqual([(l.card, l.rework_pr) for l in self.started], [(1145, 1151)])
        self.assertEqual(self.started[0].reason, "a Decision newer than its last commit: " + self.DECISION)

    def test_a_request_for_changes_after_the_answer_is_an_ordinary_review_round(self) -> None:
        from scripts.github import Review
        self.shape(Review("lunate-reviewer", "CHANGES_REQUESTED", self.HEAD, "check 2: name the Roslyn tools", 2,
                          "2026-12-12T13:55:00Z"))
        self.answered = self.ANSWERED
        self.assertEqual(feed.main(), 0)
        self.assertEqual([(l.rework_pr, l.reason) for l in self.started], [(1151, "changes requested")])
        self.assertEqual(harness.rework_rounds(1145, 1151), 1)

    def test_an_approval_after_the_decision_clears_it_and_the_answer_is_moot(self) -> None:
        from scripts.github import Review
        p = self.shape(Review("lunate-reviewer", "APPROVED", self.HEAD, "approve", 3, "2026-12-12T13:58:00Z"))
        self.answered = self.ANSWERED
        self.assertEqual(github.decision_trigger(self.state.cfg, p)[0], "")
        self.assertEqual(feed.main(), 0)
        self.assertEqual(self.started, [])
        self.assertIn("#1151: its Decision needs no rework — approved at 2026-12-12T13:58:00Z by lunate-reviewer",
                      self.log())

    def test_a_dismissed_verdict_with_no_newer_commit_is_reviewed_even_with_a_newer_decision(self) -> None:
        """#94's rule with the Decision really read (no mock of decision_trigger): the maintainer dismissed the
        bot's CHANGES_REQUESTED at the head, nothing came after it, and the Decision is newer than the head commit
        and unanswered. The next step is a review, not a rework: no worker, nothing counted, and the review job
        does not skip it as reviewed."""
        from scripts import review as review_job
        from scripts.github import Review
        p = self.shape(Review("lunate-reviewer", "DISMISSED", self.HEAD, "check 4 not met", 4, "2026-12-12T11:56:35Z"))
        self.assertEqual(github.decision_trigger(self.state.cfg, p), (self.DECISION, "", ""))
        for _ in range(2):
            self.assertEqual(feed.main(), 0)
        self.assertEqual(self.started, [])
        self.assertEqual((harness.idle_runs(1145), harness.fix_rounds(1145, 1151), harness.rework_rounds(1145, 1151)),
                         (0, 0, 0))
        self.assertIsNone(review_job.skip_reason(p, REQUIRED, {}, "lunate-reviewer"))
        drafted = self.shape(Review("lunate-reviewer", "DISMISSED", self.HEAD, "check 4", 4, "2026-12-12T11:56:35Z"),
                             draft=True)
        self.assertEqual(github.ready_without_worker(drafted, "lunate-reviewer"), "its verdict was dismissed, nothing newer")


class ParkedNotEnqueuedTests(unittest.TestCase):
    def test_856_approved_green_and_ready_but_its_card_parked_is_never_enqueued(self) -> None:
        FeedTests.setUp(self)
        self.addCleanup(FeedTests.tearDown, self)
        from scripts import open_pr
        github.milestone_cards.return_value = []
        github.open_pulls.return_value = [pull(856, 850)]
        github.pull.return_value = pull(856, 850, node_id="PR_856", reviews=[review("APPROVED")])
        harness.park(850, "manual", "scope decision 2026-11-14")
        with mock.patch.object(open_pr, "enqueue", side_effect=AssertionError("never enqueued while parked")):
            self.assertEqual(feed.main(), 0)


class FragmentHoldTests(unittest.TestCase):
    """lunate#1003 was enqueued and merged while the 0.6.0 release pull request #1006 was open; #1006 then merged
    without its fragment, and v0.6.0's gate failed. While a release pull request is open, a pull request that adds a
    changelog fragment waits; one that adds none does not."""

    def setUp(self) -> None:
        FeedTests.setUp(self)
        self.addCleanup(FeedTests.tearDown, self)
        from scripts import open_pr
        github.milestone_cards.return_value = []
        self.tick = mock.patch.object(release, "tick").start()
        self.enqueue = mock.patch.object(open_pr, "enqueue", return_value={"state": "QUEUED", "position": 1}).start()
        self.addCleanup(mock.patch.stopall)

    def ready(self, number: int, card: int, *files: str) -> None:
        p = pull(number, card, node_id=f"PR_{number}", reviews=[review("APPROVED")], files=files)
        github.open_pulls.return_value = [p]
        github.pull.return_value = p

    def log(self) -> str:
        return (self.state.cfg.state / "logs" / "feed.log").read_text()

    def test_1003s_shape_waits_while_the_release_pull_request_is_open_and_is_enqueued_after_it_merges(self) -> None:
        self.ready(1003, 1002, "changes/1003.md", "scripts/ci-report")
        release.start("0.6.0", "test")
        with mock.patch.object(release, "_pull_for", return_value={"number": 1006, "state": "open"}):
            self.assertEqual(feed.main(), 0)
        self.enqueue.assert_not_called()
        self.assertIn("#1003 adds changes/1003.md: not enqueued while release 0.6.0's pull request #1006 is open",
                      self.log())
        with mock.patch.object(release, "_pull_for", return_value={"number": 1006, "merged_at": "t"}):
            self.assertEqual(feed.main(), 0)
        self.enqueue.assert_called_once_with(1003, "PR_1003", "h1")

    def test_1014s_shape_an_armed_fragment_is_disarmed_while_the_fix_is_open_and_left_alone_after(self) -> None:
        """lunate#1014 was armed by its worker; the reviewer approved while 0.6.0's fix #1012 was open and auto-merge
        put it in the queue four seconds later, past the enqueue hold."""
        from scripts import open_pr
        p = pull(1014, 1001, node_id="PR_1014", auto_merge=True, files=("changes/1014.md", "a.cs"))
        github.open_pulls.return_value = [p]
        github.pull.return_value = p
        release.start("0.6.0", "test")
        disarm = mock.patch.object(open_pr, "disarm").start()
        with mock.patch.object(release, "_pull_for", return_value={"number": 1006, "state": "open"}):
            self.assertEqual(feed.main(), 0)
        disarm.assert_called_once_with(1014, "PR_1014")
        self.assertIn("#1014 adds changes/1014.md: auto-merge turned off while release 0.6.0's pull request #1006 "
                      "is open", self.log())
        self.assertIn("it is enqueued once the release has merged", self.log())
        disarm.reset_mock()
        with mock.patch.object(release, "_pull_for", return_value={"number": 1006, "merged_at": "t"}):
            self.assertEqual(feed.main(), 0)
        disarm.assert_not_called()

    def test_an_armed_pull_request_without_a_fragment_stays_armed_and_nothing_is_read(self) -> None:
        from scripts import open_pr
        p = pull(1004, 1001, node_id="PR_1004", auto_merge=True, files=("docs/x.md",))
        github.open_pulls.return_value = [p]
        github.pull.return_value = p
        release.start("0.6.0", "test")
        disarm = mock.patch.object(open_pr, "disarm").start()
        with mock.patch.object(release, "_pull_for", side_effect=AssertionError("read only for a fragment")):
            self.assertEqual(feed.main(), 0)
        disarm.assert_not_called()

    def test_a_pull_request_without_a_fragment_is_enqueued_during_a_release(self) -> None:
        self.ready(1004, None, "docs/dev/distribution.md")
        release.start("0.6.0", "test")
        with mock.patch.object(release, "_pull_for", side_effect=AssertionError("read only for a fragment")):
            self.assertEqual(feed.main(), 0)
        self.enqueue.assert_called_once_with(1004, "PR_1004", "h1")

    def test_with_no_release_open_a_fragment_is_enqueued_and_nothing_is_read(self) -> None:
        self.ready(1003, 1002, "changes/1003.md")
        with mock.patch.object(release, "_pull_for", side_effect=AssertionError("no release, no read")):
            self.assertEqual(feed.main(), 0)
        self.enqueue.assert_called_once_with(1003, "PR_1003", "h1")


class NoAskFeedTests(unittest.TestCase):
    """#789: a worker's draft left on a NEEDS-PERSON that asks for nothing goes back to a worker as a review round
    (REWORK_LIMIT), not as an orphaned draft's fix (FIX_LIMIT), and parks as "reworks" at the cap."""

    tearDown = FeedTests.tearDown

    def setUp(self) -> None:
        FeedTests.setUp(self)
        github.milestone_cards.return_value = []
        github.open_pulls.return_value = [pull(1043, 789, draft=True)]
        github.pull.return_value = pull(1043, 789, head="d70d82083", draft=True)

    def test_789s_draft_spends_a_review_round_each_time_and_parks_at_the_cap(self) -> None:
        from scripts import open_pr

        comments = []
        with mock.patch.object(open_pr, "comment", side_effect=lambda n, body: comments.append((n, body))):
            for n in range(1, harness.REWORK_LIMIT + 1):
                harness.note_no_ask(789, 1043)  # the run before ended on `NEEDS-PERSON: none.`
                self.assertEqual(feed.main(), 0)
                self.assertEqual((harness.rework_rounds(789, 1043), harness.fix_rounds(789, 1043)), (n, 0))
                self.assertFalse(harness.no_ask_on(789, 1043), "the started rework clears it")
                harness.note_run(789, True)
            harness.note_no_ask(789, 1043)
            self.assertEqual(feed.main(), 0)
        self.assertEqual([(l.rework_pr, l.reason) for l in self.started], [(1043, "orphaned draft")] * 3)
        self.assertEqual(harness.parked_details(), {789: "reworks"})
        self.assertEqual([c[0] for c in comments], [1043])
        self.assertIn("parked card #789 after 3 rework rounds on #1043",
                      (self.state.cfg.state / "logs" / "feed.log").read_text())

    def test_without_it_an_orphaned_draft_is_still_a_fix(self) -> None:
        self.assertEqual(feed.main(), 0)
        self.assertEqual((harness.rework_rounds(789, 1043), harness.fix_rounds(789, 1043)), (0, 1))


# #1153's three verdicts, cut down to the lines the lane reads (2026-12-12, at 503c3abb, b57eec9e and 674addf5)
CHECK3_FIRST = """# Review: PR #1153
## Acceptance checks

1. **Met.** `EditMatcher.StaleRead` constructs a numbered current excerpt.
2. **Met.** The indent tier is attempted for whitespace-significant files.
3. **Not met — blocking.** The committed proposal states that "no rate is claimed in this change".

## Blocking

- **Acceptance check 3 not met:** add the observed per-arm failed-edit rates from the next benchmark run.
"""
CHECK3_SECOND = """# Review: REQUEST_CHANGES
## Acceptance checks

1. **Met.** The stale refusal carries the excerpt.
2. **Met.** Tier 3 is attempted with the whitespace-significance guard.
3. **Not met.** The committed fragment records that no instance ran.

## Blocking

- **Acceptance check 3 is unmet.** Run the requested SWE-bench arms and commit the measured rates.
"""
CHECK3_THIRD = """## Review: REQUEST_CHANGES
### Acceptance checks

1. **Met.** The refusal includes the numbered current excerpt.
2. **Met.** Tier 3 is attempted with the uniform-offset guard.
3. **Not met.** The committed trajectory does not establish that this measurement used the changed tool.

### Blocking

- **Acceptance check 3 not met:** regenerate and commit the measurement artifacts.
"""
CHECK2_ONLY = """## Acceptance checks

1. **Met.** It is.
2. **Not met.** The closest-region lines carry no numbers.
3. **Met.** The rate is committed.
"""


class SharedCap1146Tests(unittest.TestCase):
    """#1146 / #1153 (2026-12-12): `lane.py status` said "at the cap: the next tick parks the card" while the feeder
    kept starting rework rounds. Both now read `harness.cap`; a card at its cap is parked, never dispatched. And the
    reviewer finding the same acceptance check not met in three verdicts in a row parks the card at once, whatever
    the cap ("same blocker 3×")."""

    setUp = FeedTests.setUp
    tearDown = FeedTests.tearDown

    def rejected(self, head: str, body: str, reviews=()) -> github.Pull:
        return pull(1153, 1146, head=head, reviews=[*reviews, review("CHANGES_REQUESTED", commit=head, body=body)])

    def test_status_and_the_feeder_read_one_cap_and_a_card_at_it_is_parked_not_dispatched(self) -> None:
        from scripts import lane, open_pr

        github.milestone_cards.return_value = []
        github.open_pulls.return_value = [pull(1153, 1146)]
        for kind, limit, shape in (("reworks", "REWORK_LIMIT", self.rejected("h1", "findings")),
                                   ("fixes", "FIX_LIMIT", pull(1153, 1146, mergeable="CONFLICTING"))):
            with self.subTest(kind), mock.patch.object(harness, limit, 2), \
                    mock.patch.object(open_pr, "comment") as comment:
                (self.state.cfg.state / "attempts" / "1146.json").unlink(missing_ok=True)
                self.started.clear()
                github.pull.return_value = shape
                self.assertEqual(harness.cap(kind), 2, "the patched limit is the cap every reader sees")
                for _ in range(2):
                    harness.note_rework(1146, 1153, review=kind == "reworks")
                self.assertTrue(harness.at_cap(kind, 2))
                self.assertIn("#1153 is at the cap", lane.status(1146))
                self.assertIn("#1153: 2 of 2", lane.status(1146))
                self.assertEqual(feed.main(), 0)
                self.assertEqual(self.started, [], "a card at its cap is never dispatched")
                self.assertEqual(harness.parked_details(), {1146: kind})
                self.assertIn("(cap: 2)", comment.call_args.args[1])
                self.assertIn(f"parked: yes — {kind}", lane.status(1146))
        with self.assertRaises(ValueError):
            harness.cap("rounds")

    def test_1146_the_third_verdict_on_the_same_check_parks_before_the_cap(self) -> None:
        """17:06, 17:46 and 18:57: check 3 not met each time, on three heads. Rounds 1 and 2 ran; the third verdict
        parks the card as "same blocker 3×" though one review round is left (19:00 started round 3 instead)."""
        from scripts import lane, open_pr

        github.milestone_cards.return_value = []
        github.open_pulls.return_value = [pull(1153, 1146)]
        first = review("CHANGES_REQUESTED", commit="503c3abb8", body=CHECK3_FIRST)
        second = review("CHANGES_REQUESTED", commit="b57eec9e6", body=CHECK3_SECOND)
        comments = []
        with mock.patch.object(open_pr, "comment", side_effect=lambda n, body: comments.append((n, body))):
            for shape in (self.rejected("503c3abb8", CHECK3_FIRST), self.rejected("b57eec9e6", CHECK3_SECOND, [first])):
                github.pull.return_value = shape
                self.assertEqual(feed.main(), 0)
                harness.note_run(1146, True)
            self.assertEqual([l.reason for l in self.started], ["changes requested"] * 2)
            github.pull.return_value = self.rejected("674addf54", CHECK3_THIRD, [first, second])
            self.assertEqual(feed.main(), 0)
            self.assertEqual(feed.main(), 0)  # said once
        self.assertEqual(len(self.started), 2, "no third round")
        self.assertEqual(harness.rework_rounds(1146, 1153), 2, "parked with a round left under the cap")
        self.assertEqual(harness.parked_details(), {1146: "blocker"})
        self.assertEqual(len(comments), 1)
        self.assertEqual(comments[0][0], 1153)
        self.assertIn("acceptance check 3 not met at 503c3abb, b57eec9e, 674addf5 — 3 reviews in a row", comments[0][1])
        self.assertIn("keeps missing the same acceptance check", comments[0][1])
        self.assertEqual(harness.parked_line((harness.attempts(1146)["reason"], harness.attempts(1146)["detail"]))
                         .split(":")[0], "same blocker 3×")
        self.assertIn("parked: yes — blocker", lane.status(1146))
        self.assertIn("parked card #1146 — same blocker 3×: acceptance check 3 not met at 503c3abb, b57eec9e, "
                      "674addf5 on #1153", (self.state.cfg.state / "logs" / "feed.log").read_text())

    def test_a_dry_run_only_says_it_would_park_for_the_same_blocker(self) -> None:
        github.milestone_cards.return_value = []
        github.pull.return_value = pull(50, 9, head="c", reviews=[
            review("CHANGES_REQUESTED", commit="a", body=CHECK3_FIRST),
            review("CHANGES_REQUESTED", commit="b", body=CHECK3_SECOND),
            review("CHANGES_REQUESTED", commit="c", body=CHECK3_THIRD)])
        feed.tick(dry_run=True)
        self.assertEqual((self.started, harness.parked_details()), ([], {}))
        self.assertIn("would park card #9 instead of a rework of #50 for card #9 (same blocker 3×: acceptance check 3",
                      (self.state.cfg.state / "logs" / "feed.log").read_text())

    def test_another_check_an_approval_or_a_dismissal_in_between_is_no_run_of_three(self) -> None:
        github.milestone_cards.return_value = []
        github.open_pulls.return_value = [pull(1153, 1146)]
        cases = {
            "another check blocked in between": [("CHANGES_REQUESTED", "a", CHECK3_FIRST),
                                                 ("CHANGES_REQUESTED", "b", CHECK2_ONLY),
                                                 ("CHANGES_REQUESTED", "c", CHECK3_THIRD)],
            "approved in between": [("CHANGES_REQUESTED", "a", CHECK3_FIRST), ("APPROVED", "b", "lgtm"),
                                    ("CHANGES_REQUESTED", "c", CHECK3_THIRD)],
            "dismissed in between": [("CHANGES_REQUESTED", "a", CHECK3_FIRST), ("DISMISSED", "b", CHECK3_SECOND),
                                     ("CHANGES_REQUESTED", "c", CHECK3_THIRD)],
            "a re-review of one head counts once": [("CHANGES_REQUESTED", "a", CHECK3_FIRST),
                                                    ("CHANGES_REQUESTED", "c", CHECK3_SECOND),
                                                    ("CHANGES_REQUESTED", "c", CHECK3_THIRD)],
            "two verdicts only": [("CHANGES_REQUESTED", "b", CHECK3_SECOND), ("CHANGES_REQUESTED", "c", CHECK3_THIRD)],
        }
        for name, verdicts in cases.items():
            with self.subTest(name):
                (self.state.cfg.state / "attempts" / "1146.json").unlink(missing_ok=True)
                self.started.clear()
                github.pull.return_value = pull(1153, 1146, head="c", reviews=[review(s, commit=h, body=b)
                                                                               for s, h, b in verdicts])
                self.assertEqual(feed.main(), 0)
                self.assertEqual([l.reason for l in self.started], ["changes requested"])
                self.assertEqual(harness.parked_details(), {})
