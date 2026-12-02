"""The person's commands: status, park and unpark one card. No network."""

import io
import pathlib
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from scripts import common, digest, harness, lane  # noqa: E402
from tests.helpers import TempState  # noqa: E402

ENVIRONMENT_PROBLEMS = lane.environment_problems  # the real one: TempState stands it in with "no problems"


def run(*argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = lane.main(list(argv))
    return rc, out.getvalue() + err.getvalue()


class LaneTests(unittest.TestCase):
    def setUp(self) -> None:
        self.state = TempState()
        self.live = mock.patch.object(harness, "live_pid", return_value=None)
        self.live.start()

    def tearDown(self) -> None:
        self.live.stop()
        self.state.close()

    def test_status_shows_attempts_rounds_and_why_it_is_parked(self) -> None:
        harness.note_attempt(794)
        for _ in range(3):
            harness.note_rework(794, 813)
        harness.park(794, "reworks")
        rc, text = run("status", "794")
        self.assertEqual(rc, 0)
        for line in ("card #794", "worker: none running", "idle runs: 1 of 3", "rework rounds: #813: 3 of 3",
                     "parked: yes — reworks"):
            self.assertIn(line, text)

    def test_park_with_a_reason_shows_in_status_and_the_digest(self) -> None:
        rc, text = run("park", "780", "--reason", "waits on the API decision")
        self.assertEqual((rc, text.strip().splitlines()[-1]), (0, "card #780 parked: waits on the API decision"))
        self.assertEqual(harness.parked_info(), {780: ("manual", "waits on the API decision")})
        self.assertIn("parked: yes — manual: waits on the API decision", run("status", "780")[1])
        self.assertEqual(digest.parked_line(harness.parked_info()[780]), "parked by hand: waits on the API decision")
        self.assertIn("parked card #780 by hand", (self.state.cfg.state / "logs" / "lane.log").read_text())

    def test_park_needs_a_reason_and_refuses_an_already_parked_card(self) -> None:
        self.assertEqual(run("park", "780", "--reason", "  ")[0], 1)
        harness.park(780, "idle")
        rc, text = run("park", "780", "--reason", "x")
        self.assertEqual(rc, 1)
        self.assertIn("already parked (idle)", text)
        self.assertEqual(harness.parked_info(), {780: ("idle", "")})

    def test_unpark_clears_both_counts(self) -> None:
        harness.note_attempt(794)
        harness.note_rework(794, 813)
        harness.park(794, "reworks")
        rc, text = run("unpark", "794", "--reason", "decided in #820")
        self.assertEqual(rc, 0)
        self.assertIn("card #794 unparked (was parked (reworks)); idle runs and rework rounds cleared", text)
        self.assertEqual(harness.parked_cards(), frozenset())
        self.assertEqual((harness.idle_runs(794), harness.rework_rounds(794, 813)), (0, 0))
        self.assertIn("not parked", run("unpark", "794", "--reason", "decided in #820")[1])

    def test_unpark_refuses_while_a_worker_runs_the_card(self) -> None:
        harness.park(794, "reworks")
        harness.live_pid.return_value = 4242
        rc, text = run("unpark", "794", "--reason", "decided in #820")
        self.assertEqual(rc, 1)
        self.assertIn("a worker (pid 4242) is running card #794", text)
        self.assertEqual(harness.parked_cards(), frozenset({794}))

    def test_a_running_feeder_tick_is_a_refusal_not_a_race(self) -> None:
        harness.park(794, "reworks")
        with common.job_lock("feed"):
            rc, text = run("unpark", "794", "--reason", "decided in #820")
        self.assertEqual(rc, 1)
        self.assertIn("a feeder tick is running", text)
        self.assertEqual(harness.parked_cards(), frozenset({794}))


class WhoAndWhyTests(unittest.TestCase):
    """4: every park and unpark leaves a line with the time, who ran it and why (nobody could tell who unparked
    #794 overnight)."""

    setUp, tearDown = LaneTests.setUp, LaneTests.tearDown

    def log(self) -> str:
        return (self.state.cfg.state / "logs" / "lane.log").read_text()

    def test_park_and_unpark_log_time_user_and_reason(self) -> None:
        with mock.patch.dict("os.environ", {"LANE_ACTOR": "daniel"}), \
                mock.patch.object(lane.getpass, "getuser", return_value="lane-host-user"):
            run("park", "794", "--reason", "waits on #820")
            run("unpark", "794", "--reason", "#820 decided")
        park, unpark = [line for line in self.log().strip().splitlines() if "by hand" in line]
        self.assertRegex(park, r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d lane: parked card #794 by hand — by daniel as "
                               r"lane-host-user via \S+, (no )?terminal — reason: waits on #820$")
        self.assertRegex(unpark, r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d lane: unparked card #794 by hand \(was parked "
                                 r"\(manual\)\) — by daniel as lane-host-user via \S+, (no )?terminal — reason: #820 "
                                 r"decided; idle runs and rework rounds cleared$")

    def test_unpark_needs_a_reason(self) -> None:
        harness.park(794, "reworks")
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                lane.main(["unpark", "794"])
        self.assertEqual(run("unpark", "794", "--reason", " ")[0], 1)
        self.assertEqual(harness.parked_cards(), frozenset({794}))

    def test_a_park_lifted_by_hand_is_named_and_one_lifted_by_the_lane_is_not(self) -> None:
        self.assertEqual(harness.lifted_by_hand(), [], "the first check only remembers")
        for card in (794, 804, 780):
            harness.park(card, "reworks")
        harness.park(781, "idle")
        self.assertEqual(harness.lifted_by_hand(), [])
        (self.state.cfg.state / "attempts" / "794.json").unlink()  # what happened to #794 overnight
        run("unpark", "804", "--reason", "fixed by hand")
        harness.note_run(781, new_commit=True)  # a new commit lifts an idle park
        self.assertEqual(harness.lifted_by_hand(), [794])
        self.assertEqual(harness.lifted_by_hand(), [], "said once")

    def test_status_names_how_the_last_run_died(self) -> None:
        harness.note_death(817, "git -c core.fsmonitor=false failed (128): hint: Diverging branches can't be "
                                "fast-forwarded, you need to either:\nhint:\nhint: \tgit merge --no-ff")
        text = run("status", "817")[1]
        self.assertIn("last run: worker died: git -c core.fsmonitor=false failed (128): hint: Diverging branches "
                      "can't be fast-forwarded, you need to either:", text)
        harness.note_run(817, new_commit=False)
        self.assertNotIn("died", run("status", "817")[1], "a session that reached its end clears it")


class RereviewCommandTests(unittest.TestCase):
    setUp, tearDown = LaneTests.setUp, LaneTests.tearDown

    def test_all_open_rereviews_each_worker_pull_request_and_prints_verdicts_and_blocking_lines(self) -> None:
        from tests.helpers import pull

        pulls = [pull(827, 760), pull(818, 749), pull(900, None, author="a-maintainer")]
        verdicts = {818: ("APPROVE", "## Non-blocking\n\n- wording"),
                    827: ("REQUEST_CHANGES", "Checks 1–3 met.\n\n## Blocking\n\n1. **Scope** — `docs/README.md` is "
                                             "also changed by #820\n2. acceptance 4 not met — no `ci.md` page\n\n"
                                             "## Non-blocking\n\n- a typo")}
        seen = []
        with mock.patch.object(lane.github, "open_pulls", return_value=pulls), \
                mock.patch.object(lane.harness, "exit_on_signals"), \
                mock.patch.object(lane.review, "rereview",
                                  side_effect=lambda cfg, n, who: seen.append(n) or verdicts[n]):
            rc, text = run("rereview", "--all-open")
        self.assertEqual(rc, 0)
        self.assertEqual(seen, [818, 827], "worker pull requests only, in number order")
        self.assertIn("#818: APPROVE\n#827: REQUEST_CHANGES\n  1. **Scope** — `docs/README.md` is also changed by "
                      "#820\n  2. acceptance 4 not met — no `ci.md` page", text)
        self.assertNotIn("typo", text)
        self.assertIn("rereview of #818, #827", (self.state.cfg.state / "logs" / "lane.log").read_text())

    def test_a_running_review_is_a_refusal_and_numbers_or_all_open_is_required(self) -> None:
        with mock.patch.object(lane.harness, "exit_on_signals"), common.job_lock("review"):
            rc, text = run("rereview", "820")
        self.assertEqual(rc, 1)
        self.assertIn("a review run is running", text)
        for argv in (["rereview"], ["rereview", "820", "--all-open"]):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                lane.main(argv)


class EnvironmentCheckTests(unittest.TestCase):
    """An unpark run under the system Python cleared the park, then could not mint the worker identity ("the
    cryptography package is required") to take the label off: half changed. lane.py checks its interpreter and
    the App keys before it changes anything."""

    def setUp(self) -> None:
        self.state = TempState()
        self.addCleanup(self.state.close)
        live = mock.patch.object(harness, "live_pid", return_value=None)
        live.start()
        self.addCleanup(live.stop)
        real = mock.patch.object(lane, "environment_problems", ENVIRONMENT_PROBLEMS)
        real.start()
        self.addCleanup(real.stop)
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        pem = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        config = self.state.cfg.app_config
        config.parent.mkdir(parents=True, exist_ok=True)
        apps = {}
        for name in ("worker", "reviewer"):
            key = config.parent / f"{name}.pem"
            key.write_bytes(pem)
            apps[name] = {"app_id": 1, "installation_id": 2, "key": str(key)}
        config.write_text(__import__("json").dumps(apps))
        harness.park(1088, "person", "a decision")
        self.github = self.state.github

    def assert_unchanged(self, rc: int, text: str) -> None:
        self.assertEqual(rc, 1)
        self.assertIn("nothing was changed; run it with ", text)
        self.assertIn(f"{lane.common.ROOT}/.venv/bin/python".replace(str(pathlib.Path.home()), "~"), text)
        self.assertEqual(harness.parked_info(), {1088: ("person", "a decision")}, "still parked")
        self.assertEqual(self.github.comments, [])
        self.assertFalse((self.state.cfg.state / "logs" / "lane.log").exists(), "no unpark was logged")

    def test_the_lanes_own_venv_with_readable_keys_has_no_problems(self) -> None:
        if sys.prefix == sys.base_prefix:
            self.skipTest("the suite runs outside a venv")
        self.assertEqual(lane.environment_problems(self.state.cfg), [])

    def test_an_unpark_without_cryptography_changes_nothing_and_names_the_venv(self) -> None:
        blocked = {name: None for name in ("cryptography", "cryptography.hazmat", "cryptography.hazmat.primitives",
                                           "cryptography.hazmat.primitives.serialization")}
        with mock.patch.dict(sys.modules, blocked), mock.patch.object(lane.parked, "unflag") as unflag:
            rc, text = run("unpark", "1088", "--reason", "decided")
        self.assert_unchanged(rc, text)
        self.assertIn("the cryptography package is missing from", text)
        unflag.assert_not_called()

    def test_the_system_python_is_refused(self) -> None:
        with mock.patch.object(sys, "base_prefix", sys.prefix):
            rc, text = run("unpark", "1088", "--reason", "decided")
        self.assert_unchanged(rc, text)
        self.assertIn("is not a virtualenv's python", text)

    def test_an_unreadable_or_broken_app_key_is_refused_by_name(self) -> None:
        (self.state.cfg.app_config.parent / "worker.pem").unlink()
        (self.state.cfg.app_config.parent / "reviewer.pem").write_text("not a key")
        rc, text = run("unpark", "1088", "--reason", "decided")
        self.assert_unchanged(rc, text)
        self.assertIn("worker.pem could not be read (FileNotFoundError)", text)
        self.assertIn("reviewer.pem is not a readable private key", text)
        self.assertNotIn("not a key", text.replace("not a readable", ""))

    def test_park_is_checked_too_and_status_is_not(self) -> None:
        self.state.cfg.app_config.unlink()
        rc, text = run("park", "780", "--reason", "x")
        self.assertEqual(rc, 1)
        self.assertIn("could not be read", text)
        self.assertNotIn(780, harness.parked_info())
        rc, text = run("status", "1088")
        self.assertEqual(rc, 0)
        self.assertIn("parked: yes", text)
