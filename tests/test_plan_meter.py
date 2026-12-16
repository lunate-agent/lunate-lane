"""The opencode-go plan's meters gate every worker and reviewer session (lunate-lane#119): a meter at the limit or
an unknown reading holds them, reported once; a reading all under the limit lets them start and says it resumed."""

import dataclasses
import io
import json
import pathlib
import sys
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from scripts import cleanup, common, digest, feed, github, harness, plan_meter, review  # noqa: E402
from tests.helpers import REQUIRED, TempState, card, pull  # noqa: E402

REAL_READ = plan_meter.read  # captured before TempState stubs it
TOKEN = "sk-go-secret-token-123"


def meters(rolling=10.0, weekly=20.0, monthly=30.0) -> dict:
    return {"rolling": rolling, "weekly": weekly, "monthly": monthly}


class Answer:
    """What urlopen returns: a context manager with a body."""

    def __init__(self, body: bytes) -> None:
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self) -> bytes:
        return self.body


def usage(**windows) -> bytes:
    return json.dumps({"usage": {k: {"percent": v, "resetsAt": "2026-12-31T00:00:00Z"} for k, v in windows.items()}}).encode()


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.state = TempState()
        self.out = mock.patch("sys.stdout", new=io.StringIO())
        self.out.start()

    def tearDown(self) -> None:
        self.out.stop()
        self.state.close()

    def log(self, job: str) -> str:
        path = self.state.cfg.state / "logs" / f"{job}.log"
        return path.read_text() if path.exists() else ""

    def reading(self, value):
        """Stub the reading: a dict of meters, or a MeterError."""
        if isinstance(value, Exception):
            return mock.patch.object(plan_meter, "read", side_effect=value)
        return mock.patch.object(plan_meter, "read", return_value=value)


class ReadTests(Base):
    """The real read, on the endpoint's answers: anything short of all three meters is unknown."""

    def read(self, answer=None, error=None, credential=TOKEN):
        cred = (mock.patch.object(harness, "read_credential", side_effect=credential)
                if isinstance(credential, Exception) else
                mock.patch.object(harness, "read_credential", return_value=credential))
        opener = mock.patch("urllib.request.urlopen", side_effect=error) if error else \
            mock.patch("urllib.request.urlopen", return_value=Answer(answer))
        with cred, opener as urlopen:
            try:
                return REAL_READ(self.state.cfg), urlopen
            except plan_meter.MeterError as exc:
                return exc, urlopen

    def test_all_three_meters_are_read_with_the_plan_key(self) -> None:
        found, urlopen = self.read(usage(rolling=12, weekly=40.5, monthly=88))
        self.assertEqual(found, {"rolling": 12.0, "weekly": 40.5, "monthly": 88.0})
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://opencode.ai/zen/go/v1/usage")
        self.assertEqual(request.get_header("Authorization"), f"Bearer {TOKEN}")

    def test_every_unreadable_answer_is_a_named_unknown_without_the_key(self) -> None:
        cases = {
            "answered 500": dict(error=urllib.error.HTTPError("u", 500, f"bad {TOKEN}", {}, None)),
            "could not be reached (URLError)": dict(error=urllib.error.URLError("no route")),
            "did not answer JSON": dict(answer=b"<html>"),
            "answered no usage": dict(answer=b'{"error": "nope"}'),
            "meter monthly was not reported": dict(answer=usage(rolling=1, weekly=2)),
            "meter weekly was not reported": dict(answer=usage(rolling=1, weekly=None, monthly=3)),
            "meter rolling was not reported": dict(answer=usage(rolling="lots", weekly=1, monthly=3)),
            "the plan key could not be read": dict(answer=usage(rolling=1, weekly=1, monthly=1),
                                                   credential=harness.HarnessError("OPENCODE_GO_API_KEY is not set")),
        }
        for words, kwargs in cases.items():
            with self.subTest(words):
                found, _ = self.read(**kwargs)
                self.assertIsInstance(found, plan_meter.MeterError)
                self.assertIn(words, str(found))
                self.assertNotIn(TOKEN, str(found))


class GateTests(Base):
    def gate(self, job="feed", dry_run=False) -> bool:
        return plan_meter.gate(self.state.cfg, job, dry_run)

    def test_a_meter_at_the_limit_holds_and_is_reported_once(self) -> None:
        with self.reading(meters(weekly=92.4)):
            self.assertFalse(self.gate())
            self.assertFalse(self.gate("review"))  # the other job shares the record: no second report
            self.assertFalse(self.gate())
        self.assertEqual(self.log("feed").count("lane: plan meter weekly at 92%"), 1)
        self.assertNotIn("plan meter", self.log("review"))
        with self.reading(meters(rolling=90.0)):  # exactly at the limit holds; a new meter is a new report
            self.assertFalse(self.gate())
        self.assertEqual(self.log("feed").count("lane: plan meter rolling at 90%"), 1)

    def test_the_reserve_holds_monthly_but_never_loosens_the_limit(self) -> None:
        with self.reading(meters(monthly=86.0)):
            self.assertTrue(self.gate(), "under 100 - 10")
        cases = [(10, 90.5, False), (10, 89.9, True), (20, 80.0, False), (20, 79.0, True), (5, 91.0, False),
                 (5, 89.0, True)]
        for reserve, monthly, starts in cases:
            with self.subTest(reserve=reserve, monthly=monthly):
                cfg = dataclasses.replace(self.state.cfg, plan_reserve=float(reserve))
                with self.reading(meters(monthly=monthly)):
                    self.assertEqual(plan_meter.gate(cfg, "feed"), starts)

    def test_an_unknown_reading_holds_and_is_reported_once(self) -> None:
        with self.reading(plan_meter.MeterError("the usage endpoint answered 503")):
            self.assertFalse(self.gate())
            self.assertFalse(self.gate())
        with self.reading(plan_meter.MeterError("the usage endpoint could not be reached (TimeoutError)")):
            self.assertFalse(self.gate())  # still unknown: the same hold, not a new report
        self.assertEqual(self.log("feed").count("lane: plan meter unknown"), 1)
        self.assertIn("lane: plan meter unknown — the usage endpoint answered 503", self.log("feed"))

    def test_meters_under_the_limit_start_and_a_lifted_hold_says_it_resumed_once(self) -> None:
        with self.reading(meters()):
            self.assertTrue(self.gate())
        self.assertEqual(self.log("feed"), "", "nothing to report while the plan is fine")
        with self.reading(meters(monthly=95.0)):
            self.assertFalse(self.gate())
        self.assertTrue(plan_meter.held())
        with self.reading(meters(monthly=50.0)):
            self.assertTrue(self.gate())
            self.assertTrue(self.gate())
        self.assertEqual(self.log("feed").count(plan_meter.RESUME), 1)
        self.assertEqual(plan_meter.held(), {})

    def test_a_dry_run_says_so_and_records_nothing(self) -> None:
        with self.reading(meters(rolling=99.0)):
            self.assertFalse(self.gate(dry_run=True))
        self.assertIn("would start no session — lane: plan meter rolling at 99%", self.log("feed"))
        self.assertEqual(plan_meter.held(), {})


class FeederTests(Base):
    def setUp(self) -> None:
        super().setUp()
        self.started = []
        self.patches = [
            mock.patch.object(github, "milestone_cards", return_value=[card(1, "area/tui"), card(2, "kind/bug")]),
            mock.patch.object(github, "open_pulls", return_value=[]),
            mock.patch.object(harness, "running_workers", return_value={}),
            mock.patch.object(github, "required_checks", return_value=REQUIRED),
            mock.patch.object(feed, "start", side_effect=lambda cfg, launch: self.started.append(launch) or 1),
            mock.patch.object(cleanup, "tidy"),
        ]
        for patch in self.patches:
            patch.start()

    def tearDown(self) -> None:
        for patch in reversed(self.patches):
            patch.stop()
        super().tearDown()

    def test_a_meter_high_starts_no_worker_and_counts_no_attempt(self) -> None:
        with self.reading(meters(weekly=92.0)):
            feed.tick()
            feed.tick()
        self.assertEqual(self.started, [])
        self.assertEqual(self.log("feed").count("lane: plan meter weekly at 92%"), 1)
        self.assertFalse((self.state.cfg.state / "attempts" / "1.json").exists(), "no attempt is counted")

    def test_an_unknown_meter_starts_no_worker(self) -> None:
        with self.reading(plan_meter.MeterError("meter monthly was not reported")):
            feed.tick()
        self.assertEqual(self.started, [])
        self.assertIn("lane: plan meter unknown — meter monthly was not reported", self.log("feed"))

    def test_meters_fine_start_the_workers_once_read(self) -> None:
        with self.reading(meters()) as read:
            feed.tick()
        self.assertEqual(sorted(l.card for l in self.started), [1, 2])
        self.assertEqual(read.call_count, 1, "one reading per tick")

    def test_a_tick_with_nothing_to_start_reads_no_meter(self) -> None:
        github.milestone_cards.return_value = []
        with self.reading(meters()) as read:
            feed.tick()
        read.assert_not_called()


class ReviewerTests(Base):
    def setUp(self) -> None:
        super().setUp()
        self.patches = [mock.patch.object(review, "due", return_value=[pull(5, 9), pull(6, 10)]),
                        mock.patch.object(review, "post", return_value=True)]
        for patch in self.patches:
            patch.start()

    def tearDown(self) -> None:
        for patch in reversed(self.patches):
            patch.stop()
        super().tearDown()

    def test_a_meter_high_runs_no_review(self) -> None:
        with self.reading(meters(rolling=97.0)), mock.patch.object(review, "run_review") as run_review:
            review.tick()
            review.tick()
        run_review.assert_not_called()
        self.assertEqual(self.log("review").count("lane: plan meter rolling at 97%"), 1)

    def test_an_unknown_meter_runs_no_review(self) -> None:
        with self.reading(plan_meter.MeterError("the usage endpoint answered 401")), \
                mock.patch.object(review, "run_review") as run_review:
            review.tick()
        run_review.assert_not_called()
        self.assertIn("lane: plan meter unknown — the usage endpoint answered 401", self.log("review"))

    def test_meters_fine_run_every_review_each_after_a_reading(self) -> None:
        with self.reading(meters()) as read, \
                mock.patch.object(review, "run_review", return_value=("APPROVE", "ok", "m")) as run_review:
            review.tick()
        self.assertEqual([c.args[1].number for c in run_review.call_args_list], [5, 6])
        self.assertEqual(read.call_count, 2, "read before each review session")

    def test_a_meter_crossing_the_limit_between_reviews_stops_the_rest(self) -> None:
        with mock.patch.object(plan_meter, "read", side_effect=[meters(), meters(monthly=91.0)]), \
                mock.patch.object(review, "run_review", return_value=("APPROVE", "ok", "m")) as run_review:
            review.tick()
        self.assertEqual([c.args[1].number for c in run_review.call_args_list], [5])

    def test_nothing_due_reads_no_meter(self) -> None:
        review.due.return_value = []
        with self.reading(meters()) as read:
            review.tick()
        read.assert_not_called()


class DigestTests(unittest.TestCase):
    def test_the_digest_lists_a_standing_hold(self) -> None:
        cfg = common.load_config()
        lines = digest.waiting_on_you(cfg, [], [], REQUIRED, {}, [], [], plan_hold="lane: plan meter monthly at 93%")
        self.assertIn("  lane: plan meter monthly at 93%: no worker or reviewer session starts until it drops", lines)
        self.assertEqual(digest.waiting_on_you(cfg, [], [], REQUIRED, {}, [], []), ["Waiting on you: nothing"])


class ConfigTests(unittest.TestCase):
    def test_lane_json_carries_the_plan_settings(self) -> None:
        cfg = common.load_config()
        self.assertEqual((cfg.plan_usage_url, cfg.plan_limit, cfg.plan_reserve),
                         ("https://opencode.ai/zen/go/v1/usage", 90.0, 10.0))


if __name__ == "__main__":
    unittest.main()
