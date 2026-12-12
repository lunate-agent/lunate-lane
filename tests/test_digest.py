"""The daily digest: each pull request's state, what is stuck and why, and failed reads. No network."""

import dataclasses
import datetime
import io
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from scripts import common, digest, github, harness, release  # noqa: E402
from scripts.common import GhError  # noqa: E402
from tests.helpers import REQUIRED, TempState, card, pull, review  # noqa: E402

NOW = datetime.datetime(2026, 11, 12, 12, 0, tzinfo=datetime.timezone.utc)
CFG = dataclasses.replace(common.load_config(), wip_limit=5)  # the tests pin their own limit, not lane.json's


def state(p):
    return digest.pull_state(p, REQUIRED, "lunate-reviewer")


class StateTests(unittest.TestCase):
    def test_each_state_reads_from_github_alone(self) -> None:
        self.assertEqual(state(pull(1, 1, draft=True)), "draft")
        self.assertEqual(state(pull(1, 1, checks=[("ci-ok", "COMPLETED", "FAILURE")])), "required checks failing")
        self.assertEqual(state(pull(1, 1, mergeable="CONFLICTING")), "merge conflict")
        self.assertEqual(state(pull(1, 1, checks=[])), "checks running")
        self.assertEqual(state(pull(1, 1, reviews=[review("CHANGES_REQUESTED")])), "changes requested")
        self.assertEqual(state(pull(1, 1, auto_merge=True, reviews=[review("APPROVED")])), "approved, auto-merge armed")
        self.assertEqual(state(pull(1, 1, reviews=[review("APPROVED")])), "approved, auto-merge NOT armed")
        self.assertEqual(state(pull(1, 1, auto_merge=True)), "awaiting review")
        self.assertEqual(state(pull(1, 1, reviews=[review("APPROVED")], disarmed_by="a-maintainer")),
                         "approved, auto-merge turned off by @a-maintainer")

    def test_a_pull_request_in_the_merge_queue_is_queued_whatever_its_auto_merge(self) -> None:
        """#1022: the release job enqueued it with auto-merge off; the digest said 'auto-merge NOT armed'."""
        self.assertEqual(state(pull(1022, None, reviews=[review("APPROVED")], in_queue=True)), "in the merge queue")
        self.assertEqual(state(pull(1022, None, reviews=[review("APPROVED")], in_queue=True, auto_merge=True)),
                         "in the merge queue")


class ComposeTests(unittest.TestCase):
    def test_the_message_names_stuck_pull_requests_and_why(self) -> None:
        old = pull(5, 9, created="2026-11-10T08:00:00Z", reviews=[review("CHANGES_REQUESTED")])
        fresh = pull(6, 10, created="2026-11-12T08:00:00Z", auto_merge=True)
        red = pull(7, 11, checks=[("ci-ok", "COMPLETED", "FAILURE")])
        real = github.Ejection("real", "failed_checks", "t", "w", 1, "verify (macos-latest, 2/4)", 2, ("Verify (bash)",))
        dropped = pull(8, 12, reviews=[review("APPROVED")], queue_removal="failed_checks", ejection=real)
        foreign = pull(9, None, author="someone", mergeable="CONFLICTING")
        text = digest.compose(CFG, [card(1), card(2)], [old, fresh, red, dropped, foreign],
                              [{"number": 801, "title": "Fix the loop"}], REQUIRED, NOW)
        self.assertIn(f"{CFG.milestone}: 2 open issue(s)", text)
        self.assertIn("Open PRs (5):", text)
        self.assertIn("Stuck (3):", text)
        self.assertIn("  #5 — changes requested — open 2d", text)
        self.assertIn("  #7 — required checks failing", text)
        self.assertIn("  #8 — queue failure: verify (macos-latest, 2/4)", text)
        self.assertNotIn("  #6 —", text)
        self.assertNotIn("  #9 —", text, "another author's fresh conflict is not the lane's to call stuck")
        self.assertIn("Merged since yesterday (1):\n  #801 Fix the loop", text)

    def test_wip_counts_worker_pull_requests_and_running_workers_once_each(self) -> None:
        pulls = [pull(5, 9), pull(6, 10), pull(7, 11, author="someone")]
        text = digest.compose(CFG, [], pulls, [], REQUIRED, NOW, {}, {10: frozenset(), 12: frozenset()})
        self.assertIn("WIP 3 of 5: #5 (card #9), #6 (card #10, worker running), card #12 (worker running, no PR yet)",
                      text)

    def test_parked_cards_are_listed_with_why(self) -> None:
        text = digest.compose(CFG, [], [], [], REQUIRED, NOW, {9: "reworks", 3: "idle", 4: "secret"})
        self.assertIn("Parked cards (3)", text)
        self.assertIn("#3 — runs with no new commit", text)
        self.assertIn("#4 — secret-shaped text in a push", text)
        self.assertIn("#9 — rework rounds used up", text)
        self.assertLess(text.index("#3 —"), text.index("#9 —"))

    def test_a_quiet_day_says_so(self) -> None:
        text = digest.compose(CFG, [], [], [], REQUIRED, NOW)
        for line in ("WIP 0 of 5", "Open PRs: none", "Stuck: none", "Parked cards: none", "Merged since yesterday: none"):
            self.assertIn(line, text)


class UmbrellaDigestTests(unittest.TestCase):
    def test_umbrellas_are_listed_with_their_open_linked_cards(self) -> None:
        umbrellas = [card(378, "kind/umbrella", title="TUI customization", sub_issues=(424, 423)),
                     card(192, "kind/umbrella", title=".NET 11 and the latest C# language version", blocked_by=(919,),
                          sub_issues=(919,)),
                     card(500, "kind/umbrella", title="Done already")]
        text = digest.compose(CFG, [*umbrellas, card(7)], [], [], REQUIRED, NOW)
        self.assertIn("Umbrellas (3) — never started by the lane:\n"
                      "  #192 .NET 11 and the latest C# language version — 1 linked card(s) open: #919\n"
                      "  #378 TUI customization — 2 linked card(s) open: #423, #424\n"
                      "  #500 Done already — no linked card open — ready to close by hand", text)

    def test_no_umbrella_line_without_umbrellas(self) -> None:
        self.assertNotIn("Umbrellas", digest.compose(CFG, [card(7)], [], [], REQUIRED, NOW))

    def test_the_lane_config_names_the_umbrella_label(self) -> None:
        self.assertEqual(common.load_config().umbrella_label, "kind/umbrella")


class ScratchTests(unittest.TestCase):
    """#888: a session pulled three Podman machines into its scratch (~9 GB); the digest warns above 2 GB."""

    def test_a_scratch_over_2_gb_is_a_warning_with_its_largest_parts(self) -> None:
        large = [("issue-888", int(7.4 * 1024 ** 3), [("pd", int(2.8 * 1024 ** 3)), ("podhome", int(2.8 * 1024 ** 3)),
                                                     ("h2", int(1.9 * 1024 ** 3))])]
        text = digest.compose(CFG, [], [], [], REQUIRED, NOW, scratch=large)
        self.assertIn("Scratch over 2.0 GB (1) — look before the disk fills:\n"
                      "  WARNING issue-888: 7.4 GB on disk (largest: pd 2.8 GB, podhome 2.8 GB, h2 1.9 GB)", text)

    def test_no_warning_when_every_scratch_is_small(self) -> None:
        self.assertNotIn("Scratch over", digest.compose(CFG, [], [], [], REQUIRED, NOW, scratch=[]))

    def test_the_size_is_what_is_on_disk_not_the_apparent_size(self) -> None:
        state = TempState()
        self.addCleanup(state.close)
        big = state.cfg.state / "scratch" / "issue-1" / "pd" / "disk.raw"
        big.parent.mkdir(parents=True)
        with big.open("wb") as handle:  # a 100 GB sparse VM disk with 3 MB in it
            handle.truncate(100 * 1024 ** 3)
            handle.write(b"x" * 3 * 1024 ** 2)
        (state.cfg.state / "scratch" / "issue-2").mkdir()
        (state.cfg.state / "scratch" / "issue-2" / "f").write_bytes(b"y" * 4 * 1024 ** 2)
        found = harness.large_scratch(state.cfg, limit=5 * 1024 ** 2)
        self.assertEqual(found, [], "neither is over 5 MB on disk, whatever the sparse file's length")
        found = harness.large_scratch(state.cfg, limit=2 * 1024 ** 2)
        self.assertEqual([name for name, _, _ in found], ["issue-2", "issue-1"])
        self.assertEqual(found[1][2][0][0], "pd")


class ReadTests(unittest.TestCase):
    def test_a_merge_list_that_may_be_truncated_is_refused(self) -> None:
        with mock.patch.object(common, "gh_json", return_value=[{"number": n} for n in range(100)]):
            with self.assertRaises(GhError):
                digest.merged_since(CFG, NOW)

    def test_a_failed_read_fails_the_digest_instead_of_reporting_a_quiet_lane(self) -> None:
        temp = TempState()
        self.addCleanup(temp.close)
        out = io.StringIO()
        with mock.patch.object(github, "required_checks", return_value=REQUIRED), \
                mock.patch.object(github, "milestone_cards", side_effect=GhError("HTTP 502")), \
                mock.patch("sys.stdout", new=out):
            self.assertEqual(digest.main(), 1)
        self.assertNotIn("Open PRs", out.getvalue())
        self.assertIn("FAILED — HTTP 502", out.getvalue())


if __name__ == "__main__":
    unittest.main()


class OrphanTests(unittest.TestCase):
    def test_an_orphaned_draft_is_stuck_by_name_and_a_worked_or_parked_draft_is_not(self) -> None:
        orphan, worked, parked = (pull(816, 780, draft=True), pull(815, 804, draft=True), pull(813, 794, draft=True))
        text = digest.compose(CFG, [], [orphan, worked, parked], [], REQUIRED, NOW, {794: "reworks"},
                              {804: frozenset()})
        self.assertIn("Stuck (1):", text)
        self.assertIn("  #816 — orphaned draft — no worker on it; the feeder relaunches it", text)
        self.assertNotIn("  #815 — orphaned", text)
        self.assertNotIn("  #813 — orphaned", text)


class ParkedReasonTests(unittest.TestCase):
    def test_a_person_or_ready_park_shows_its_words(self) -> None:
        text = digest.compose(CFG, [], [], [], REQUIRED, NOW, {
            794: ("reworks", ""), 780: ("person", "check 2 needs a maintainer decision"),
            804: ("ready", "#815: the ready CI run on f9cb14ed9 was cancelled again after one draft/ready toggle")})
        self.assertIn("#780 — needs a person: check 2 needs a maintainer decision", text)
        self.assertIn("#804 — CI never ran it as ready: #815: the ready CI run on f9cb14ed9 was cancelled", text)
        self.assertIn("#794 — rework rounds used up", text)


class WaitingOnYouTests(unittest.TestCase):
    """3: the top of the digest is what a maintainer acts on, short enough for a phone."""

    def test_decisions_person_parks_approvals_and_an_open_card_after_its_merge(self) -> None:
        decisions = [github.Card(820, "Should release PRs be opened by the lane or by hand?", frozenset(),
                                 "2026-11-01T00:00:00Z", blocking=(794, 801)),
                     github.Card(822, "Pick the cache prune default", frozenset(), "2026-11-05T00:00:00Z")]
        # #815: the bot approved its head, but the ruleset wants a code owner too
        waiting = pull(815, 804, title="Add .github/CODEOWNERS so the ruleset can require a code-owner review",
                       reviews=[review("APPROVED")], review_decision="REVIEW_REQUIRED")
        not_yet = pull(816, 780, review_decision="REVIEW_REQUIRED")  # the bot has not reviewed it: not on you
        person = pull(817, 790)
        merged = [{"number": 813, "title": "Per-PR changelog fragments",
                   "closingIssuesReferences": [{"number": 794}]}]
        with mock.patch.object(github, "closed_card", return_value="is closed by #813, merged"):
            text = digest.compose(CFG, [card(794), card(790)], [waiting, not_yet, person], merged, REQUIRED, NOW,
                                  {790: ("person", "whether `cache prune` may delete pinned entries"),
                                   11: ("idle", ""), 700: ("person", "closed since: waits on nobody")},
                                  decisions=decisions)
        lines = text.splitlines()
        self.assertEqual(lines[1], "Waiting on you (7):")
        self.assertEqual(lines[2], "  decide #820 Should release PRs be opened by… — blocks #794, #801")
        self.assertEqual(lines[3], "  decide #822 Pick the cache prune default")
        self.assertEqual(lines[4], "  parked #11: runs with no new commit https://github.com/lunate-agent/lunate/issues/11")
        self.assertEqual(lines[5], "  parked #700: needs a person: closed since: waits on nobody "
                                   "https://github.com/lunate-agent/lunate/issues/700")
        self.assertEqual(lines[6], "  parked #790: needs a person: whether `cache prune` may delete pinne… "
                                   "https://github.com/lunate-agent/lunate/pull/817")
        self.assertEqual(lines[7], "  approve #815 Add .github/CODEOWNERS so the r… "
                                   "https://github.com/lunate-agent/lunate/pull/815")
        self.assertEqual(lines[8], "  close #794 — #813 merged but it is still open")
        self.assertNotIn("#816", "\n".join(lines[:9]))
        bare = [line.split(" https://")[0] for line in lines[:9]]
        self.assertTrue(all(len(line) <= 72 for line in bare), "a phone line, before its link")

    def test_979s_shape_a_card_reopened_after_its_merge_is_no_close_to_do(self) -> None:
        """#1014 closed #979 at its merge and #979 was reopened: the feeder starts it (#73), so the digest must not
        ask for it to be closed. The same `closed_card` the feeder reads, on GitHub's answers."""
        merged = [{"number": 1014, "title": "Vision fallback", "closingIssuesReferences": [{"number": 979}]}]

        def answer(reopened):
            return {"repository": {"issue": {
                "state": "OPEN", "closedByPullRequestsReferences": {
                    "pageInfo": {"hasNextPage": False},
                    "nodes": [{"number": 1014, "merged": True, "mergedAt": "2026-11-22T19:24:27Z"}]},
                "timelineItems": {"nodes": [{"createdAt": t} for t in reopened]}}}}

        with mock.patch.object(common, "graphql", return_value=answer(["2026-11-22T19:56:20Z"])):
            text = digest.compose(CFG, [card(979)], [], merged, REQUIRED, NOW, {})
        self.assertNotIn("close #979", text)
        with mock.patch.object(common, "graphql", return_value=answer([])):
            text = digest.compose(CFG, [card(979)], [], merged, REQUIRED, NOW, {})
        self.assertIn("  close #979 — #1014 merged but it is still open", text, "not reopened: still a close to do")

    def test_an_unreadable_card_keeps_its_close_line(self) -> None:
        merged = [{"number": 1014, "title": "x", "closingIssuesReferences": [{"number": 979}]}]
        with mock.patch.object(common, "graphql", side_effect=GhError("gh api failed (1): HTTP 502")):
            text = digest.compose(CFG, [card(979)], [], merged, REQUIRED, NOW, {})
        self.assertIn("  close #979 — #1014 merged but it is still open", text)

    def test_nothing_waiting_is_one_line(self) -> None:
        text = digest.compose(CFG, [], [], [], REQUIRED, NOW, {})
        self.assertEqual(text.splitlines()[1], "Waiting on you: nothing")
        text = digest.compose(CFG, [], [], [], REQUIRED, NOW, {3: ("idle", "")})
        self.assertEqual(text.splitlines()[1:3], ["Waiting on you (1):",
                                                  "  parked #3: runs with no new commit https://github.com/lunate-agent/lunate/issues/3"],
                         "every park is on you, not only a person-park")

    def test_a_train_held_by_a_parked_card_is_waiting_on_you(self) -> None:
        """The train waits for 0.9.0 to empty; a parked card keeps it open. The digest says which cards hold it, and
        what each is, first — the park itself stays listed too."""
        train = ("0.9.0", [release.Blocker(357, "umbrella", "umbrella"),
                           release.Blocker(1027, "parked: runs with no new commit", "parked"),
                           release.Blocker(1043, "open pull request", "pull request")])
        text = digest.compose(CFG, [card(1027)], [], [], REQUIRED, NOW, {1027: ("idle", "")}, train=train)
        lines = text.splitlines()
        self.assertEqual(lines[1:4], [
            "Waiting on you (2):",
            "  train held: 0.9.0 by #357 (umbrella), #1027 (parked), #1043 (pull request)",
            "  parked #1027: runs with no new commit https://github.com/lunate-agent/lunate/issues/1027"])
        self.assertEqual(digest.compose(CFG, [], [], [], REQUIRED, NOW, {}, train=None).splitlines()[1],
                         "Waiting on you: nothing", "a train that is not held says nothing")

    def test_an_unreadable_train_is_logged_and_left_out(self) -> None:
        state = TempState()
        self.addCleanup(state.close)
        with mock.patch.object(release, "train_held", side_effect=GhError("gh api failed (1): HTTP 502")):
            self.assertIsNone(digest.train_held(state.cfg))
        self.assertIn("the release train could not be read: gh api failed (1): HTTP 502",
                      (state.cfg.state / "logs" / "digest.log").read_text())

    def test_a_parked_card_frees_its_wip_slot_in_the_digest_too(self) -> None:
        text = digest.compose(CFG, [], [pull(813, 794), pull(815, 804)], [], REQUIRED, NOW, {794: ("person", "x")})
        self.assertIn("WIP 1 of 5: #815 (card #804)", text)


class WorkerDiedTests(unittest.TestCase):
    def test_a_worker_that_died_by_name_is_stuck_with_its_reason_until_one_runs_again(self) -> None:
        died = {817: "git -c core.fsmonitor=false failed (128): hint: Diverging branches can't be fast-forwarded"}
        text = digest.compose(CFG, [], [], [], REQUIRED, NOW, {817: ("reworks", "")}, died=died)
        self.assertIn("Stuck (1):", text)
        self.assertIn("  card #817 — worker died: git -c core.fsmonitor=false failed (128): hint: Diverging", text)
        running = digest.compose(CFG, [], [], [], REQUIRED, NOW, {}, {817: frozenset()}, died=died)
        self.assertNotIn("worker died", running, "a worker on it again is not stuck")


class WaitsOnDigestTests(unittest.TestCase):
    def test_a_pull_request_whose_card_waits_says_so(self) -> None:
        self.assertEqual(state(pull(825, 752, draft=True, waits_on=(749,))), "waits on #749")
        self.assertEqual(state(pull(820, 751, auto_merge=True, waits_on=(749, 750))),
                         "waits on #749, #750 (auto-merge still armed)")


class QueueDigestTests(unittest.TestCase):
    def test_the_queue_events_since_yesterday_and_a_pull_request_stuck_in_the_queue(self) -> None:
        infra = github.Ejection("infra", "failed_checks", "2026-11-13T20:00:00Z",
                                "verify (macos-latest, 3/4) cancelled with 0 step(s) in merge_group run 1", 1)
        stuck = pull(824, 3, reviews=[review("APPROVED")], queue_removal="failed_checks", ejection=infra)
        once = pull(829, 4, reviews=[review("APPROVED")], queue_removal="failed_checks",
                    ejection=dataclasses.replace(infra, at="2026-11-13T18:11:07Z"))
        events = ["re-enqueued #829 (infra)", "rework #827 (queue conflict)",
                  "rework #815 (queue failure: verify (macos-latest, 2/4))"]
        removals = ("2026-11-13T18:11:07Z", "2026-11-13T19:00:00Z", "2026-11-13T20:00:00Z")
        text = digest.compose(CFG, [], [stuck, once], [], REQUIRED, NOW, requeued={824: removals, 829: removals[:1]},
                              queue_events=events)
        self.assertIn("Merge queue since yesterday (3):\n  re-enqueued #829 (infra)\n  rework #827 (queue conflict)\n"
                      "  rework #815 (queue failure: verify (macos-latest, 2/4))", text)
        self.assertIn("  #824 — stuck in queue — removed 3 times at h1, re-enqueued 2; last: failed_checks "
                      "(verify (macos-latest, 3/4) cancelled with 0 step(s) in merge_group run 1)", text)
        self.assertIn("  #829 — stuck in queue — the re-enqueue after removal 1 at h1 did not take (see feed.log); "
                      "last: failed_checks", text)
        acted = digest.compose(CFG, [], [once], [], REQUIRED, NOW, requeued={829: ("2026-11-13T17:00:00Z",)})
        self.assertNotIn("  #829 —", acted, "a newer removal not yet acted on is the feeder's, not stuck")
        self.assertIn("Merge queue since yesterday: nothing", digest.compose(CFG, [], [], [], REQUIRED, NOW))

    def test_the_tick_reads_the_events_of_the_last_day(self) -> None:
        state = TempState()
        try:
            from scripts import harness
            harness.note_queue_event("re-enqueued #829 (infra)")
            self.assertEqual(harness.queue_events(0), ["re-enqueued #829 (infra)"])
            self.assertEqual(harness.queue_events(datetime.datetime.now().timestamp() + 60), [])
        finally:
            state.close()


class ModelLinesTests(unittest.TestCase):
    """The week's per-harness-and-model lines, so worker models can be compared over a week (2026-11-30)."""

    def rows(self) -> list:
        return [
            {"at": 1, "harness": "pi", "model": "opencode-go/deepseek-v4.1-flash", "card": 1,
             "kind": "new", "new_commit": True},
            {"at": 2, "harness": "pi", "model": "opencode-go/glm-5.3-flash", "card": 2,
             "kind": "send-back", "new_commit": True},
            {"at": 3, "harness": "pi", "model": "opencode-go/glm-5.3-flash", "card": 2,
             "kind": "new", "new_commit": False},
            {"at": 4, "harness": "lunate", "model": "opencode-go/deepseek-v4.1-flash", "card": 3,
             "kind": "new", "new_commit": True},
        ]

    def test_only_pairs_that_merged_get_a_line_and_the_rest_are_counted(self) -> None:
        rows = self.rows()
        merged = [{"number": 9, "closingIssuesReferences": [{"number": 1}]}]

        lines = digest.model_lines(rows, rows, merged)

        self.assertEqual(["Harnesses and models, last 7 days:",
                          "  pi/opencode-go/deepseek-v4.1-flash: 1 session(s), 1 merge(s), send-back 0%",
                          "  2 other pair(s), no merges"], lines)

    def test_a_merge_counts_for_the_pair_of_its_cards_last_session(self) -> None:
        rows = self.rows()
        merged = [{"number": 11, "closingIssuesReferences": [{"number": 2}]}]

        lines = digest.model_lines(rows, rows, merged)

        self.assertEqual(["Harnesses and models, last 7 days:",
                          "  pi/opencode-go/glm-5.3-flash: 2 session(s), 1 merge(s), send-back 100%",
                          "  2 other pair(s), no merges"], lines)

    def test_a_week_that_merged_nothing_lists_no_pair_at_all(self) -> None:
        rows = self.rows()

        lines = digest.model_lines(rows, rows, [])

        self.assertEqual(["Harnesses and models, last 7 days:", "  3 other pair(s), no merges"], lines)

    def test_a_session_recorded_before_the_model_was_logged_is_named_not_dropped(self) -> None:
        rows = [{"at": 1, "harness": "pi", "card": 1, "kind": "new", "new_commit": True}]
        merged = [{"number": 9, "closingIssuesReferences": [{"number": 1}]}]

        lines = digest.model_lines(rows, rows, merged)

        self.assertEqual(["Harnesses and models, last 7 days:",
                          "  pi/model unrecorded: 1 session(s), 1 merge(s), send-back 0%"], lines)

    def test_a_week_with_no_sessions_says_so(self) -> None:
        self.assertEqual(["Harnesses and models, last 7 days: no sessions"], digest.model_lines([], [], []))

    def test_the_digest_carries_the_week_lines_under_the_harness_lines(self) -> None:
        rows = self.rows()

        merged = [{"number": 9, "closingIssuesReferences": [{"number": 1}]}]
        text = digest.compose(CFG, [], [], [], REQUIRED, NOW, stats_week=rows, merged_week=merged)

        self.assertIn("Harnesses and models, last 7 days:", text)
        self.assertIn("  pi/opencode-go/deepseek-v4.1-flash: 1 session(s), 1 merge(s), send-back 0%", text)
        self.assertIn("  2 other pair(s), no merges", text)
        self.assertLess(text.index("Harnesses since yesterday:"), text.index("Harnesses and models, last 7 days:"))


class Measurements1146Tests(unittest.TestCase):
    def test_a_merged_check_that_needs_a_measured_run_is_listed_for_the_maintainer(self) -> None:
        flagged = {1153: {"pr": 1153, "card": 1146, "head": "674addf5",
                          "checks": [{"check": 3, "what": "check 3 — run the SWE-bench frontier arms"}]},
                   1160: {"pr": 1160, "card": 1150, "head": "aa", "checks": [{"check": 2, "what": "check 2 — x"}]}}
        merged = [{"number": 1153, "title": "Edit tool: a failed edit costs a step"}]
        text = digest.compose(CFG, [], [], merged, REQUIRED, NOW, measurements=flagged)
        self.assertIn("Measurements to run (1) — merged with a check that needs a measured run; no worker runs one:\n"
                      "  #1153 (card #1146) — check 3 — run the SWE-bench frontier arms", text)
        self.assertNotIn("#1160", text, "not merged yet: nothing to run")
        self.assertNotIn("Measurements to run", digest.compose(CFG, [], [], merged, REQUIRED, NOW))
