"""The feeder's decisions: order, WIP and area limits, rework before new work. Pure, no network."""

import json
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from scripts import cards  # noqa: E402
from scripts.common import ConfigError  # noqa: E402
from tests.helpers import REQUIRED, card, pull, review  # noqa: E402

RULES = cards.Rules(wip_limit=5, worker_app="lunate-worker", reviewer_app="lunate-reviewer",
                    bug_label="kind/bug", area_prefix="area/")


def plan(cards_, open_pulls=(), worker_pulls=(), running=None, pins=(), rules=RULES, parked=frozenset()):
    worker_pulls = list(worker_pulls)
    return cards.plan(cards=list(cards_), open_pulls=list(open_pulls) or worker_pulls, worker_pulls=worker_pulls,
                      running=running or {}, rules=rules, pins=tuple(pins), parked=frozenset(parked),
                      required=REQUIRED)


def started(launches):
    return [(launch.card, launch.rework_pr) for launch in launches]


class OrderTests(unittest.TestCase):
    def test_bugs_first_then_cards_others_wait_on_then_oldest(self) -> None:
        old = card(1, created="2026-01-01T00:00:00Z")
        newer = card(2, created="2026-02-01T00:00:00Z")
        blocking = card(3, created="2026-03-01T00:00:00Z", blocking=(9,))
        bug = card(4, "kind/bug", created="2026-04-01T00:00:00Z")
        ordered = [c.number for c in cards.order([newer, old, blocking, bug], (), "kind/bug")]
        self.assertEqual(ordered, [4, 3, 1, 2])

    def test_pins_override_the_order(self) -> None:
        bug = card(4, "kind/bug")
        plain = card(5)
        other = card(6)
        ordered = [c.number for c in cards.order([bug, plain, other], (6, 5), "kind/bug")]
        self.assertEqual(ordered, [6, 5, 4])


class PinsFileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = pathlib.Path(tempfile.mkdtemp(prefix="lane-pins-"))

    def test_an_absent_pins_file_means_no_pins(self) -> None:
        self.assertEqual(cards.load_pins(self.dir / "absent.json"), ())

    def test_a_malformed_pins_file_is_a_named_failure_not_no_pins(self) -> None:
        path = self.dir / "pins.json"
        for text in ("{not json", json.dumps({"cards": ["x"]}), json.dumps({"other": []}), json.dumps([1])):
            with self.subTest(text=text):
                path.write_text(text)
                with self.assertRaises(ConfigError):
                    cards.load_pins(path)

    def test_an_unreadable_pins_file_is_a_named_failure(self) -> None:
        (self.dir / "pins.json").mkdir()
        with self.assertRaises(ConfigError):
            cards.load_pins(self.dir / "pins.json")

    def test_pins_are_read_in_order(self) -> None:
        (self.dir / "pins.json").write_text(json.dumps({"cards": [7, 3]}))
        self.assertEqual(cards.load_pins(self.dir / "pins.json"), (7, 3))


class WipTests(unittest.TestCase):
    def test_new_cards_start_until_the_wip_limit(self) -> None:
        launches, notes = plan([card(n) for n in range(1, 9)])
        self.assertEqual(len(launches), 5)
        self.assertTrue(any("WIP 5 of 5" in note for note in notes))

    def test_open_worker_prs_and_running_workers_both_count(self) -> None:
        prs = [pull(100 + n, n) for n in range(1, 3)]
        launches, _ = plan([card(n) for n in range(10, 20)], worker_pulls=prs, running={7: frozenset(), 8: frozenset()})
        self.assertEqual(len(launches), 1)

    def test_a_worker_and_its_own_pr_are_one_card_in_flight(self) -> None:
        launches, _ = plan([card(n) for n in range(10, 20)], worker_pulls=[pull(101, 1)], running={1: frozenset()})
        self.assertEqual(len(launches), 4)

    def test_a_full_lane_starts_nothing_new(self) -> None:
        prs = [pull(100 + n, n) for n in range(1, 6)]
        launches, _ = plan([card(20)], worker_pulls=prs)
        self.assertEqual(launches, [])

    def test_a_card_any_open_pr_carries_or_closes_is_not_started(self) -> None:
        foreign = pull(200, 1, author="someone", cards=(2,))
        launches, _ = plan([card(1), card(2), card(3)], open_pulls=[foreign])
        self.assertEqual(started(launches), [(3, None)])

    def test_a_card_with_an_open_blocker_waits(self) -> None:
        launches, notes = plan([card(1, blocked_by=(9,)), card(2)])
        self.assertEqual(started(launches), [(2, None)])
        self.assertIn("#1 waits on #9", notes)


class AreaTests(unittest.TestCase):
    def test_one_card_per_area_in_one_tick(self) -> None:
        launches, _ = plan([card(1, "area/tui"), card(2, "area/tui"), card(3, "area/core")])
        self.assertEqual(started(launches), [(1, None), (3, None)])

    def test_a_bug_card_skips_the_area_rule_but_not_wip_or_blocked_by(self) -> None:
        held = [pull(101, 1, labels=("area/tui",))]  # area/tui in flight
        launches, notes = plan([card(2, "area/tui", "kind/bug"), card(3, "area/tui")], worker_pulls=held)
        self.assertEqual(started(launches), [(2, None)], "the bug starts; the ordinary card in its area still waits")
        self.assertTrue(any("#3 skipped — area/tui already in flight" in note for note in notes))
        launches, notes = plan([card(2, "area/tui", "kind/bug", blocked_by=(9,))], worker_pulls=held)
        self.assertEqual(started(launches), [])
        self.assertIn("#2 waits on #9", notes)
        full = [pull(100 + n, n, labels=("area/core",)) for n in range(10, 15)]  # WIP 5 of 5
        launches, notes = plan([card(2, "area/tui", "kind/bug")], worker_pulls=full)
        self.assertEqual(started(launches), [])
        self.assertIn("WIP 5 of 5 — no new card", notes)

    def test_1080s_shape_a_bug_waits_for_another_bug_in_its_area(self) -> None:
        """#1080 and #1081, both area/core + kind/bug: #1081 started at 21:40 while #1080 (PR #1082) was in
        flight, and their spec deltas conflicted. A bug still passes ordinary cards of its area, never a bug."""
        in_flight = [pull(1082, 1080)]
        launches, notes = plan([card(1080, "area/core", "kind/bug"), card(1081, "area/core", "kind/bug")],
                               worker_pulls=in_flight)
        self.assertEqual(started(launches), [])
        self.assertIn("#1081 skipped — a bug in area/core already in flight", notes)
        # the bug's own labels on the pull request count as well as its card's
        launches, _ = plan([card(1081, "area/core", "kind/bug")],
                           worker_pulls=[pull(1082, 1080, labels=("area/core", "kind/bug"))])
        self.assertEqual(started(launches), [])
        # a running bug worker, before its pull request exists
        launches, _ = plan([card(1080, "area/core", "kind/bug"), card(1081, "area/core", "kind/bug")],
                           running={1080: frozenset({"area/core"})})
        self.assertEqual(started(launches), [])
        # two bugs due in one tick: the first starts, the second waits for it
        launches, notes = plan([card(2, "area/tui", "kind/bug"), card(4, "area/tui", "kind/bug")])
        self.assertEqual(started(launches), [(2, None)])
        self.assertIn("#4 skipped — a bug in area/tui already in flight", notes)
        # a bug of another area, and a bug next to an ordinary card of its area, still start
        launches, _ = plan([card(1081, "area/core", "kind/bug"), card(5, "area/tui", "kind/bug")],
                           worker_pulls=[pull(101, 1, labels=("area/core",))])
        self.assertEqual(sorted(started(launches)), [(5, None), (1081, None)])

    def test_a_running_worker_off_the_milestone_holds_its_area_against_bugs(self) -> None:
        launches, _ = plan([card(2, "area/core", "kind/bug")], running={77: frozenset({"area/core"})})
        self.assertEqual(started(launches), [], "its labels cannot be seen: it might be a bug")
        launches, _ = plan([card(2, "area/core", "kind/bug"), card(77, "area/core")],
                           running={77: frozenset({"area/core"})})
        self.assertEqual(started(launches), [(2, None)], "an ordinary card it is: the bug passes it")

    def test_an_area_held_by_an_open_worker_pr_is_skipped(self) -> None:
        launches, notes = plan([card(2, "area/tui"), card(3)], worker_pulls=[pull(101, 1, labels=("area/tui",))])
        self.assertEqual(started(launches), [(3, None)])
        self.assertTrue(any("area/tui already in flight" in note for note in notes))

    def test_an_area_is_taken_from_the_milestone_card_when_the_pr_closes_nothing(self) -> None:
        launches, _ = plan([card(1, "area/tui"), card(2, "area/tui")], worker_pulls=[pull(101, 1)])
        self.assertEqual(started(launches), [])

    def test_an_area_held_by_a_running_worker_is_skipped(self) -> None:
        launches, _ = plan([card(2, "area/core"), card(3, "area/tui")], running={1: frozenset({"area/core"})})
        self.assertEqual(started(launches), [(3, None)])

    def test_cards_without_an_area_are_not_area_limited(self) -> None:
        launches, _ = plan([card(1), card(2), card(3)])
        self.assertEqual(len(launches), 3)


class ReworkTests(unittest.TestCase):
    def test_changes_requested_at_the_head_goes_back_before_new_cards(self) -> None:
        sent_back = pull(101, 1, reviews=[review("CHANGES_REQUESTED")])
        launches, _ = plan([card(5)], worker_pulls=[sent_back])
        self.assertEqual(started(launches), [(1, 101), (5, None)])

    def test_rework_starts_even_when_wip_is_full(self) -> None:
        prs = [pull(100 + n, n) for n in range(1, 5)] + [pull(105, 5, reviews=[review("CHANGES_REQUESTED")])]
        launches, _ = plan([card(20)], worker_pulls=prs)
        self.assertEqual(started(launches), [(5, 105)])

    def test_a_request_on_an_older_head_is_not_rework(self) -> None:
        pushed_since = pull(101, 1, head="h2", reviews=[review("CHANGES_REQUESTED", commit="h1")])
        launches, _ = plan([], worker_pulls=[pushed_since])
        self.assertEqual(launches, [])

    def test_a_later_approval_on_the_same_head_is_not_rework(self) -> None:
        approved = pull(101, 1, reviews=[review("CHANGES_REQUESTED"), review("APPROVED")])
        launches, _ = plan([], worker_pulls=[approved])
        self.assertEqual(launches, [])

    def test_no_second_worker_on_a_card_already_being_reworked(self) -> None:
        sent_back = pull(101, 1, reviews=[review("CHANGES_REQUESTED")])
        launches, _ = plan([], worker_pulls=[sent_back], running={1: frozenset()})
        self.assertEqual(launches, [])

    def test_another_identitys_review_does_not_send_work_back(self) -> None:
        other = pull(101, 1, reviews=[review("CHANGES_REQUESTED", author="someone")])
        launches, _ = plan([], worker_pulls=[other])
        self.assertEqual(launches, [])

    def test_a_sent_back_pr_with_no_card_is_named_not_started(self) -> None:
        orphan = pull(101, None, reviews=[review("CHANGES_REQUESTED")])
        launches, notes = plan([], worker_pulls=[orphan])
        self.assertEqual(launches, [])
        self.assertTrue(any("#101 needs rework (changes requested) but carries no card" in note for note in notes))


RED = (("ci-ok", "COMPLETED", "FAILURE"),)


class StuckTests(unittest.TestCase):
    """#8: a stuck worker pull request goes back to a worker like changes-requested, and adds nothing to WIP."""

    def test_red_conflicting_and_dropped_from_the_queue_each_go_back_with_their_reason(self) -> None:
        from scripts import github
        real = github.Ejection("real", "failed_checks", "t", "w", 1, "verify (macos-latest, 2/4)", 2, ("Verify (bash)",))
        conflict = github.Ejection("conflict", "merge_conflict", "t", "w")
        infra = github.Ejection("infra", "failed_checks", "t", "w", 1)
        pulls = [pull(101, 1, checks=RED), pull(102, 2, mergeable="CONFLICTING"),
                 pull(103, 3, reviews=[review("APPROVED")], queue_removal="failed_checks", ejection=real),
                 pull(104, 4, reviews=[review("APPROVED")], queue_removal="merge_conflict", ejection=conflict,
                      mergeable="CONFLICTING"),
                 pull(105, 5, reviews=[review("APPROVED")], queue_removal="failed_checks", ejection=infra)]
        launches, _ = plan([card(9)], worker_pulls=pulls, rules=cards.Rules(5, *list(vars(RULES).values())[1:]))
        self.assertEqual([(l.card, l.rework_pr, l.reason) for l in launches], [
            (1, 101, "required checks failing"), (2, 102, "conflicts with the base branch"),
            (3, 103, "queue failure: verify (macos-latest, 2/4)"), (4, 104, "queue conflict")])

    def test_a_running_card_or_a_parked_card_is_not_sent_back(self) -> None:
        self.assertEqual(started(plan([], worker_pulls=[pull(101, 1, checks=RED, draft=True)],
                                      running={1: frozenset()})[0]), [])
        self.assertEqual(started(plan([], worker_pulls=[pull(101, 1, checks=RED)], running={1: frozenset()})[0]), [])
        launches, notes = plan([], worker_pulls=[pull(101, 1, mergeable="CONFLICTING")], parked={1})
        self.assertEqual(started(launches), [])
        self.assertIn("#101 needs rework (conflicts with the base branch) but card #1 is parked — left for a person",
                      notes)

    def test_green_pending_queued_armed_or_unknown_is_not_stuck(self) -> None:
        for p in (pull(101, 1), pull(101, 1, checks=[("ci-ok", "IN_PROGRESS", "")]), pull(101, 1, mergeable="UNKNOWN"),
                  pull(101, 1, reviews=[review("APPROVED")], in_queue=True, queue_removal="X"),
                  pull(101, 1, reviews=[review("APPROVED")], auto_merge=True, queue_removal="X"),
                  pull(101, 1, reviews=[review("APPROVED")])):
            with self.subTest(p=p):
                self.assertEqual(started(plan([], worker_pulls=[p])[0]), [])

    def test_an_infra_failure_is_rerun_first_and_reworked_only_when_it_fails_again_on_that_head(self) -> None:
        from scripts import github

        runs = (github.Run("ci-ok", "CANCELLED", 1, "u", 9), github.Run("verify", "CANCELLED", 2, "u", 9))
        p = pull(101, 1, checks=(("ci-ok", "COMPLETED", "CANCELLED"),), runs=runs)
        self.assertEqual(started(cards.plan(cards=[], open_pulls=[p], worker_pulls=[p], running={}, rules=RULES,
                                            required=REQUIRED)[0]), [])
        launches, _ = cards.plan(cards=[], open_pulls=[p], worker_pulls=[p], running={}, rules=RULES,
                                 required=REQUIRED, reran=frozenset({(101, "h1")}))
        self.assertEqual(launches[0].reason, "required checks cancelled or timed out again after a rerun")
        moved = cards.plan(cards=[], open_pulls=[p], worker_pulls=[p], running={}, rules=RULES, required=REQUIRED,
                           reran=frozenset({(101, "h0")}))[0]
        self.assertEqual(started(moved), [], "a rerun of an older head does not count for this one")

    def test_changes_requested_wins_the_reason_when_the_head_is_also_red(self) -> None:
        launches, _ = plan([], worker_pulls=[pull(101, 1, checks=RED, reviews=[review("CHANGES_REQUESTED")])])
        self.assertEqual(launches[0].reason, "changes requested")


class ParkedTests(unittest.TestCase):
    def test_a_parked_card_is_not_started_and_the_next_one_is(self) -> None:
        launches, notes = plan([card(1, "kind/bug"), card(2)], parked={1})
        self.assertEqual(started(launches), [(2, None)])
        self.assertIn("#1 is parked — left for a person", notes)

    def test_a_parked_card_is_not_sent_back_for_rework_and_frees_its_wip_slot(self) -> None:
        sent_back = pull(101, 1, reviews=[review("CHANGES_REQUESTED")])
        rules = cards.Rules(1, "lunate-worker", "lunate-reviewer", "kind/bug", "area/")
        launches, notes = plan([card(5)], worker_pulls=[sent_back], parked={1}, rules=rules)
        self.assertEqual(started(launches), [(5, None)], "a parked card waits on a person, not on the lane")
        self.assertIn("#101 needs rework (changes requested) but card #1 is parked — left for a person", notes)

    def test_a_parked_card_with_an_open_pull_request_keeps_its_area(self) -> None:
        # the #1110/#1111 shape (10 Dec): #1110 was parked with #1136 open, its worker gone; #1111, area/core too,
        # started ten minutes later, and their OpenSpec deltas conflicted on the same agent-loop requirement
        parked_pr = pull(1136, 1110, labels=["lane/parked"])
        backlog = [card(1110, "area/core", "kind/feature", "lane/parked"), card(1111, "area/core", "kind/feature"),
                   card(1112, "area/tui")]
        launches, notes = plan(backlog, worker_pulls=[parked_pr], parked={1110})
        self.assertEqual(started(launches), [(1112, None)])
        self.assertIn("#1111 skipped — area/core held by parked card #1110", notes)

    def test_a_parked_card_frees_its_wip_slot_but_not_its_area(self) -> None:
        rules = cards.Rules(1, "lunate-worker", "lunate-reviewer", "kind/bug", "area/")
        held = pull(101, 1, labels=["area/cli"])
        launches, notes = plan([card(5, "area/cli"), card(6, "area/tui")], worker_pulls=[held], parked={1},
                               rules=rules)
        self.assertEqual(started(launches), [(6, None)])
        self.assertIn("#5 skipped — area/cli held by parked card #1", notes)

    def test_a_parked_card_does_not_hold_back_a_card_it_waits_on(self) -> None:
        parked_pr = pull(861, 627)
        backlog = [card(627, "area/core", blocked_by=(875,)), card(875, "area/core"), card(869, "area/core")]
        launches, notes = plan(backlog, worker_pulls=[parked_pr], parked={627})
        self.assertEqual(started(launches), [(875, None)], "#627 waits on #875, so it never holds #875 back")
        self.assertIn("#869 skipped — area/core held by parked card #627", notes)

    def test_a_bug_passes_a_parked_ordinary_card_but_not_a_parked_bug(self) -> None:
        ordinary = pull(101, 1)
        launches, _ = plan([card(1, "area/core"), card(5, "area/core", "kind/bug")], worker_pulls=[ordinary],
                           parked={1})
        self.assertEqual(started(launches), [(5, None)])
        parked_bug = pull(102, 2)
        launches, notes = plan([card(2, "area/core", "kind/bug"), card(6, "area/core", "kind/bug")],
                               worker_pulls=[parked_bug], parked={2})
        self.assertEqual(started(launches), [])
        self.assertIn("#6 skipped — area/core held by parked card #2", notes)

    def test_a_card_whose_parked_pull_request_closed_holds_nothing(self) -> None:
        launches, _ = plan([card(1, "area/core"), card(5, "area/core")], worker_pulls=[], parked={1})
        self.assertEqual(started(launches), [(5, None)])

    def test_a_parked_card_waiting_on_a_card_of_its_own_area_does_not_hold_it_back(self) -> None:
        # the #875/#627 shape: #627 is parked in area/core with its pull request #861 open, and is to be
        # unparked once #875 lands; #875 is pinned and in area/core too. Before, #875 was skipped every tick.
        parked_pr = pull(861, 627, labels=["lane/parked"])
        backlog = [card(627, "area/core", "kind/feature", "lane/parked"), card(875, "area/core", "kind/feature"),
                   card(869, "area/core", "kind/feature")]
        launches, notes = plan(backlog, worker_pulls=[parked_pr], pins=(875,), parked={627})
        self.assertEqual(started(launches), [(875, None)], "#875 starts; #869 then waits on #875, not on #627")
        self.assertIn("#869 skipped — area/core already in flight", notes)

    def test_a_parked_card_whose_worker_still_runs_keeps_its_area(self) -> None:
        held = pull(101, 1, labels=["area/cli"])
        launches, notes = plan([card(5, "area/cli")], worker_pulls=[held], parked={1},
                               running={1: frozenset({"area/cli"})})
        self.assertEqual(started(launches), [])
        self.assertIn("#5 skipped — area/cli already in flight", notes)

    def test_a_parked_card_whose_worker_still_runs_counts(self) -> None:
        rules = cards.Rules(1, "lunate-worker", "lunate-reviewer", "kind/bug", "area/")
        launches, notes = plan([card(5)], worker_pulls=[pull(101, 1)], parked={1},
                               running={1: frozenset()}, rules=rules)
        self.assertEqual(started(launches), [])
        self.assertIn("WIP 1 of 1 — no new card", notes)

    def test_wip_counts_only_unparked_cards(self) -> None:
        rules = cards.Rules(2, "lunate-worker", "lunate-reviewer", "kind/bug", "area/")
        flight = [pull(101, 1), pull(102, 2), pull(103, 3)]
        launches, notes = plan([card(7), card(8)], worker_pulls=flight, parked={1, 2}, rules=rules)
        self.assertEqual(started(launches), [(7, None)])
        self.assertIn("WIP 2 of 2 — no new card", notes)


class UmbrellaTests(unittest.TestCase):
    """A `kind/umbrella` issue only groups other cards; the lane never starts or reworks it."""

    def test_an_umbrella_whose_blockers_all_closed_is_not_started(self) -> None:
        # #192's shape: the .NET 11 umbrella, in area/core, its last blocker just closed (blocked_by is empty), and
        # a plain card behind it in the same area — which starts instead
        umbrella = card(192, "kind/umbrella", "enhancement", "area/core", created="2026-01-01T00:00:00Z")
        launches, notes = plan([umbrella, card(910, "area/core")])
        self.assertEqual(started(launches), [(910, None)], "#192 never starts, and holds no area or WIP")
        self.assertFalse([n for n in notes if "#192" in n], notes)

    def test_a_pinned_bug_umbrella_with_sub_issues_is_still_skipped(self) -> None:
        launches, _ = plan([card(378, "kind/umbrella", "kind/bug", sub_issues=(423,))], pins=(378,))
        self.assertEqual(started(launches), [])

    def test_a_pull_request_carrying_an_umbrella_is_never_reworked(self) -> None:
        # #917, opened for #192: even sent back by the reviewer it stays with a person
        sent_back = pull(917, 192, reviews=[review("CHANGES_REQUESTED")])
        launches, notes = plan([card(192, "kind/umbrella")], worker_pulls=[sent_back])
        self.assertEqual(started(launches), [])
        self.assertIn("#917 needs rework (changes requested) but card #192 is an umbrella — never reworked, left "
                      "for a person", notes)


class DecisionTests(unittest.TestCase):
    """A `kind/decision` issue asks a maintainer to decide; it is not work, whatever its order."""

    def test_a_decision_issue_is_never_started_and_takes_no_wip(self) -> None:
        decision = card(1, "kind/decision", blocking=(2,))  # blocking others would sort it first
        launches, notes = plan([decision, card(2, blocked_by=(1,)), card(3)])
        self.assertEqual(started(launches), [(3, None)])
        self.assertIn("#2 waits on #1", notes)
        self.assertFalse(any("#1 " in n for n in notes if "waits" not in n), notes)

    def test_a_pinned_decision_issue_is_still_skipped(self) -> None:
        launches, _ = plan([card(1, "kind/decision"), card(2)], pins=(1,))
        self.assertEqual(started(launches), [(2, None)])


if __name__ == "__main__":
    unittest.main()


class OrphanTests(unittest.TestCase):
    """A: a worker draft with no worker on it and its card not parked goes back to a worker (#816)."""

    # #816 the morning after: its rework session ended with no new commit, so the finish left it a draft; its
    # head carries ci-ok's deliberate draft failure, and nothing would ever touch it again
    P816 = pull(816, 780, head="3d35f9855", draft=True, checks=RED)

    def test_816s_shape_is_relaunched_as_an_orphaned_draft(self) -> None:
        launches, _ = plan([], worker_pulls=[self.P816])
        self.assertEqual([(l.card, l.rework_pr, l.reason) for l in launches], [(780, 816, "orphaned draft")])

    def test_an_orphan_goes_back_before_new_cards_and_adds_nothing_to_wip(self) -> None:
        launches, _ = plan([card(5)], worker_pulls=[self.P816], rules=cards.Rules(2, *list(vars(RULES).values())[1:]))
        self.assertEqual(started(launches), [(780, 816), (5, None)])

    def test_a_running_worker_is_not_an_orphan_and_a_parked_card_is_said_every_tick(self) -> None:
        self.assertEqual(started(plan([], worker_pulls=[self.P816], running={780: frozenset()})[0]), [])
        launches, notes = plan([], worker_pulls=[self.P816], parked={780})
        self.assertEqual(started(launches), [])
        self.assertIn("#816 needs rework (orphaned draft) but card #780 is parked — left for a person", notes)

    def test_a_request_for_changes_on_a_draft_keeps_its_own_reason(self) -> None:
        p = pull(816, 780, head="h1", draft=True, reviews=[review("CHANGES_REQUESTED")])
        self.assertEqual(plan([], worker_pulls=[p])[0][0].reason, "changes requested")

    def test_a_ready_or_closed_pull_request_is_never_an_orphan(self) -> None:
        for p in (pull(816, 780), pull(816, 780, draft=True, state="CLOSED")):
            with self.subTest(p=p):
                self.assertIsNone(cards.rework_reason(p, "lunate-reviewer", REQUIRED))


class NeedsPersonPlanTests(unittest.TestCase):
    def test_818s_review_mentioning_needs_person_is_a_rework_not_a_park(self) -> None:
        body = ("Add `changes/818.md` as above; this is a worker-fixable omission, not a `NEEDS-PERSON` item.")
        launch = plan([], worker_pulls=[pull(818, 749, reviews=[review("CHANGES_REQUESTED", body=body)])])[0][0]
        self.assertEqual((launch.card, launch.rework_pr, launch.reason, launch.person),
                         (749, 818, "changes requested", None))

    def test_a_request_for_changes_that_says_needs_person_is_a_park_not_a_rework(self) -> None:
        body = "1. not met.\n\nNEEDS-PERSON: check 3 can only be evidenced by a real release"
        p = pull(813, 794, reviews=[review("CHANGES_REQUESTED", body=body)])
        launch = plan([], worker_pulls=[p])[0][0]
        self.assertEqual(launch.reason, "needs a person: check 3 can only be evidenced by a real release")
        self.assertEqual(launch.person, "check 3 can only be evidenced by a real release")
        self.assertIsNone(plan([], worker_pulls=[pull(813, 794, reviews=[review("CHANGES_REQUESTED")])])[0][0].person)


class PersonOutranksTests(unittest.TestCase):
    """A person outranks the reviewer bot (#813): GitHub turns a dismissed review's state to DISMISSED."""

    def test_813s_shape_dismissed_then_a_person_approves_is_no_rework(self) -> None:
        p = pull(813, 794, head="5809330d1", reviews=[review("DISMISSED", commit="5809330d1"),
                                                      review("APPROVED", commit="5809330d1", author="a-maintainer")])
        self.assertIsNone(cards.rework_reason(p, "lunate-reviewer", REQUIRED))
        self.assertFalse(cards.needs_rework(p, "lunate-reviewer", REQUIRED))
        self.assertEqual(started(plan([], worker_pulls=[p])[0]), [])

    def test_a_person_approving_after_the_bots_request_for_changes_outranks_it(self) -> None:
        p = pull(813, 794, reviews=[review("CHANGES_REQUESTED"), review("APPROVED", author="a-maintainer")])
        self.assertIsNone(cards.rework_reason(p, "lunate-reviewer", REQUIRED))

    def test_the_bots_request_for_changes_after_the_person_still_reworks(self) -> None:
        p = pull(813, 794, reviews=[review("APPROVED", author="a-maintainer"), review("CHANGES_REQUESTED")])
        self.assertEqual(cards.rework_reason(p, "lunate-reviewer", REQUIRED), "changes requested")

    def test_a_person_approving_an_older_head_does_not_count(self) -> None:
        p = pull(813, 794, head="h2", reviews=[review("CHANGES_REQUESTED", commit="h2"),
                                               review("APPROVED", commit="h1", author="a-maintainer")])
        self.assertEqual(cards.rework_reason(p, "lunate-reviewer", REQUIRED), "changes requested")


class DecisionLabelConfigTests(unittest.TestCase):
    def test_the_feeder_takes_the_decision_label_from_lane_json(self) -> None:
        from scripts import common, feed

        self.assertEqual(feed.rules(common.load_config()).decision_label, "kind/decision")
