"""lunate-lane#124: every test runs under a timeout (tests/__init__.py), so a hang fails one test, not the run."""

import os
import pathlib
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import tests  # noqa: E402


def inner_case() -> type:
    """A test case run only by the tests below: made here, so the loader never collects it on its own."""

    class Inner(unittest.TestCase):
        def test_1_blocks(self) -> None:
            time.sleep(30)

        def test_2_after(self) -> None:
            pass

    return Inner


def run_inner() -> tuple[unittest.TestResult, float]:
    Inner = inner_case()
    suite = unittest.TestSuite([Inner("test_1_blocks"), Inner("test_2_after")])
    result, started = unittest.TestResult(), time.monotonic()
    suite.run(result)
    return result, time.monotonic() - started


class TimeoutTests(unittest.TestCase):
    def test_a_test_that_blocks_fails_with_the_timeout_and_the_next_one_still_runs(self) -> None:
        with mock.patch.dict(os.environ, {"LANE_TEST_TIMEOUT": "0.5"}):
            result, took = run_inner()
        self.assertLess(took, 10)
        self.assertEqual(result.testsRun, 2)
        self.assertEqual([test.id().rsplit(".", 1)[-1] for test, _ in result.errors], ["test_1_blocks"])
        self.assertIn("TestTimedOut", result.errors[0][1])
        self.assertIn("ran longer than 0.5s", result.errors[0][1])
        self.assertIn("time.sleep(30)", result.errors[0][1])  # where it was stuck
        self.assertEqual(result.failures, [])

    def test_zero_turns_the_timeout_off(self) -> None:
        with mock.patch.dict(os.environ, {"LANE_TEST_TIMEOUT": "0"}), \
                mock.patch.object(tests.signal, "setitimer") as setitimer:
            result = unittest.TestResult()
            inner_case()("test_2_after").run(result)
        self.assertTrue(result.wasSuccessful())
        setitimer.assert_not_called()

    def test_the_timeout_defaults_to_120_seconds_and_reads_the_variable(self) -> None:
        for raw, want in (("", 120.0), ("7", 7.0), ("0", 0.0), ("junk", 120.0), ("-3", 0.0)):
            with self.subTest(raw=raw), mock.patch.dict(os.environ, {"LANE_TEST_TIMEOUT": raw}):
                self.assertEqual(tests.test_timeout(), want)

    def test_the_timeout_is_a_base_exception_the_lane_cannot_swallow(self) -> None:
        self.assertFalse(issubclass(tests.TestTimedOut, Exception))


if __name__ == "__main__":
    unittest.main()
