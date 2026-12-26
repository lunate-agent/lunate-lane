"""Cleanup after finished cards, log rotation, and review sessions a killed run left behind (#13).

Real repositories and real processes; only GitHub's answers are replaced.
"""

import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from scripts import cleanup, common, github, harness, open_pr, review, worker  # noqa: E402
from scripts.common import GhError  # noqa: E402
from tests.helpers import TempState, git, origin_and_clone, pull  # noqa: E402


class FinishedCardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.state = TempState()
        self.cfg = self.state.cfg
        self.origin, self.clone = origin_and_clone(self.state.root)
        self.out = mock.patch("sys.stdout", new=io.StringIO())
        self.out.start()
        self.addCleanup(self.out.stop)
        self.addCleanup(self.state.close)
        self.states = {}  # card -> [(number, state)]
        self.heads = {}  # pull request -> its head as GitHub has it
        gh = mock.patch.object(common, "gh_json", side_effect=self.gh_json)
        gh.start()
        self.addCleanup(gh.stop)
        landed = mock.patch.object(github, "landed_parents", side_effect=lambda cfg, n: ("abcdef0123", 1))
        self.landed = landed.start()
        self.addCleanup(landed.stop)

    def gh_json(self, *args, **_):
        card = int(args[args.index("--head") + 1].split("-")[-1])
        return [{"number": n, "state": s, "headRefOid": self.heads.get(n, "")} for n, s in self.states.get(card, [])]

    def card(self, number):
        path = worker.prepare_worktree(self.cfg, number)
        (self.cfg.state / "scratch" / f"issue-{number}").mkdir(parents=True, exist_ok=True)
        return path

    def test_a_merged_or_closed_cards_worktree_branch_and_scratch_go_and_the_rest_stay(self) -> None:
        merged, closed, still_open, running, never = (self.card(n) for n in (1, 2, 3, 4, 5))
        self.states = {1: [(11, "MERGED")], 2: [(12, "CLOSED")], 3: [(13, "OPEN")], 4: [(14, "MERGED")], 5: []}
        cleanup.tidy(self.cfg, "feed", [pull(13, 3)], {4: frozenset()})
        branches = git(self.clone, "for-each-ref", "--format=%(refname:short)", "refs/heads/wt/").splitlines()
        self.assertEqual(sorted(branches), ["wt/issue-3", "wt/issue-4", "wt/issue-5"])
        self.assertFalse(merged.exists())
        self.assertFalse(closed.exists())
        for path in (still_open, running, never):
            self.assertTrue((path / ".git").exists())
        self.assertFalse((self.cfg.state / "scratch" / "issue-1").exists())
        self.assertTrue((self.cfg.state / "scratch" / "issue-3").exists())
        self.assertNotIn("issue-1", git(self.clone, "worktree", "list"))
        log = (self.cfg.state / "logs" / "feed.log").read_text()
        self.assertIn("#11 landed as abcdef012 with 1 parent(s)", log)
        self.assertIn("card #1 is done (#11 merged) — removed worktree", log)

    def commit(self, path, name="w.cs"):
        for key, value in (("user.email", "w@example.invalid"), ("user.name", "w")):
            git(path, "config", key, value)
        (path / name).write_text(name + "\n")
        git(path, "add", name)
        git(path, "commit", "-qm", name)
        return git(path, "rev-parse", "HEAD")

    def assert_kept(self, card, path, why):
        self.assertTrue((path / ".git").exists())
        self.assertIn(f"wt/issue-{card}", git(self.clone, "branch", "--list", f"wt/issue-{card}"))
        self.assertIn(why, cleanup.read_held()[card])
        self.assertIn(f"card #{card} is done", (self.cfg.state / "logs" / "feed.log").read_text())

    def test_798s_shape_a_card_parked_for_a_secret_keeps_its_worktree_until_unparked(self) -> None:
        """#798, 2026-11-14: parked for a secret at 04:12, its worktree removed at 04:20 because #799 (the maintainer's
        stacked pull request on wt/issue-798) had merged two days before. Kept now, until it is unparked."""
        path = self.card(798)
        self.states = {798: [(799, "MERGED")]}
        harness.park(798, "secret")
        cleanup.tidy(self.cfg, "feed", [], {})
        self.assertTrue((path / ".git").exists())
        self.assertIn("wt/issue-798", git(self.clone, "branch", "--list", "wt/issue-798"))
        self.assertTrue((self.cfg.state / "scratch" / "issue-798").exists())
        self.assertEqual(cleanup.read_held(), {798: cleanup.SECRET_KEPT})
        self.landed.assert_not_called()
        harness.park(799, "idle")  # any other park is not a reason to keep it
        harness.unpark(798)
        cleanup.tidy(self.cfg, "feed", [], {})
        self.assertFalse(path.exists())
        self.assertEqual(cleanup.read_held(), {})

    def spawn(self, cwd, ignore_term=False):
        """A stand-in for what a session leaves running — a dev server, a .NET test host — working in `cwd`."""
        code = ("import signal, time\n" + ("signal.signal(signal.SIGTERM, signal.SIG_IGN)\n" if ignore_term else "")
                + "print('up', flush=True)\ntime.sleep(300)")
        proc = subprocess.Popen([sys.executable, "-c", code], cwd=str(cwd), stdout=subprocess.PIPE, text=True,
                                start_new_session=True)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.wait)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        self.assertEqual(proc.stdout.readline().strip(), "up")
        return proc

    def test_972s_shape_processes_working_in_a_finished_cards_worktree_are_stopped_before_it_goes(self) -> None:
        """A node process from issue-972's worktree sat at 100% CPU for a week and .NET test servers from
        issue-850/741/781/817 sat idle for two: removing a worktree now first stops every process working in it."""
        path = self.card(972)
        (path / "src" / "server").mkdir(parents=True)
        at_root, deep, stubborn = self.spawn(path), self.spawn(path / "src" / "server"), self.spawn(path, True)
        neighbour = self.card(973)  # issue-973 is still open: its processes, and one in a look-alike path, stay
        alike = self.state.root / "elsewhere" / "issue-972x"
        alike.mkdir(parents=True)
        kept = [self.spawn(neighbour), self.spawn(alike), self.spawn(self.clone)]
        self.states = {972: [(980, "MERGED")], 973: [(981, "OPEN")]}
        real = harness.stop_processes_in
        with mock.patch.object(harness, "stop_processes_in", side_effect=lambda p: real(p, grace=1.0)):
            cleanup.tidy(self.cfg, "feed", [pull(981, 973)], {})
        for proc in (at_root, deep, stubborn):
            self.assertIsNotNone(proc.wait(timeout=10), "stopped — the one that ignores SIGTERM by SIGKILL")
        self.assertEqual(stubborn.returncode, -9)
        self.assertFalse(path.exists())
        for proc in kept:
            self.assertIsNone(proc.poll(), "a process working anywhere else is left alone")
        log = (self.cfg.state / "logs" / "feed.log").read_text()
        self.assertIn(f"pid {deep.pid}", log)

    def test_1111s_shape_a_server_working_in_the_scratch_directory_is_stopped_even_with_its_cwd_deleted(self) -> None:
        """#1111's overlay server (pid 32032) worked in scratch/issue-1111/ovl/work, a directory deleted under it;
        the clean-up of 11 Dec stopped only what worked in the worktree, removed the scratch directory, and the
        server outlived the card. Its old working directory is still the scratch directory's, deleted or not."""
        path = self.card(1111)
        work = self.cfg.state / "scratch" / "issue-1111" / "ovl" / "work"
        work.mkdir(parents=True)
        server = self.spawn(work)
        shutil.rmtree(work)  # its working directory is gone; lsof still names the old path
        neighbour = self.card(1112)
        kept = self.spawn(self.cfg.state / "scratch" / "issue-1112")
        self.states = {1111: [(1137, "MERGED")], 1112: [(1138, "OPEN")]}
        real = harness.stop_processes_in
        with mock.patch.object(harness, "stop_processes_in", side_effect=lambda p: real(p, grace=1.0)):
            cleanup.tidy(self.cfg, "feed", [pull(1138, 1112)], {})
        self.assertIsNotNone(server.wait(timeout=10), "the server in the deleted scratch directory is stopped")
        self.assertFalse(path.exists())
        self.assertFalse((self.cfg.state / "scratch" / "issue-1111").exists())
        self.assertIsNone(kept.poll(), "an open card's scratch processes are left alone")
        self.assertTrue(neighbour.exists())
        self.assertIn(f"pid {server.pid}", self.log())

    def test_a_scratch_process_it_cannot_stop_keeps_the_card_whole(self) -> None:
        path = self.card(1113)
        proc = self.spawn(self.cfg.state / "scratch" / "issue-1113")
        self.states = {1113: [(1139, "MERGED")]}
        with mock.patch.object(harness, "_running", return_value=True), mock.patch.object(os, "kill"), \
                mock.patch.object(harness, "stop_processes_in",
                                  side_effect=lambda p, real=harness.stop_processes_in: real(p, grace=0.2)):
            with self.assertRaises(harness.ProcessesError):
                cleanup.tidy(self.cfg, "feed", [], {})
        self.assertTrue((path / ".git").exists(), "the worktree stays with the scratch directory")
        self.assertTrue((self.cfg.state / "scratch" / "issue-1113").exists())
        self.assertIn(f"survived SIGKILL: pid {proc.pid}", cleanup.read_held()[1113])

    def outside_tree(self):
        """A folder outside the scratch root with modes clean-up must leave as they are; put back for TempState."""
        outside = self.state.root / "elsewhere" / "kept"
        outside.mkdir(parents=True)
        (outside / "secret.txt").write_text("x\n")
        os.chmod(outside / "secret.txt", 0o400)
        os.chmod(outside, 0o500)
        self.addCleanup(os.chmod, outside, 0o700)
        return outside

    def test_1164s_shape_a_scratch_folder_a_test_left_unreadable_is_still_removed(self) -> None:
        """13 Dec 14:31: the clean-up of card #1164 failed with Errno 13 on scratch/issue-1164/enumcheck-dir2/
        packages, a folder a session's test left at mode 000. Everything inside the scratch directory is made u+rwx
        before rmtree — and nothing outside it: links a session left there to elsewhere are not followed."""
        path = self.card(1164)
        scratch = self.cfg.state / "scratch" / "issue-1164"
        packages = scratch / "enumcheck-dir2" / "packages"
        (packages / "deep").mkdir(parents=True)
        (packages / "deep" / "pkg.json").write_text("{}\n")
        (scratch / "locked.txt").write_text("x\n")
        outside = self.outside_tree()
        (scratch / "to-dir").symlink_to(outside, target_is_directory=True)
        (scratch / "enumcheck-dir2" / "to-file").symlink_to(outside / "secret.txt")
        os.chmod(scratch / "locked.txt", 0o000)
        os.chmod(packages / "deep", 0o000)
        os.chmod(packages, 0o000)
        os.chmod(scratch / "enumcheck-dir2", 0o500)
        self.addCleanup(lambda: scratch.exists() and subprocess.run(["chmod", "-R", "u+rwx", str(scratch)]))
        roots = {p: os.stat(p).st_mode for p in (self.cfg.state, self.cfg.state / "scratch")}
        with self.assertRaises(PermissionError):
            shutil.rmtree(scratch)  # what failed before: rmtree alone cannot empty a folder it cannot list
        self.states = {1164: [(1190, "MERGED")]}
        cleanup.tidy(self.cfg, "feed", [], {})
        self.assertFalse(scratch.exists())
        self.assertFalse(path.exists())
        self.assertIn("card #1164 is done", self.log())
        self.assertEqual(os.stat(outside).st_mode & 0o777, 0o500, "a linked folder outside scratch keeps its mode")
        self.assertEqual(os.stat(outside / "secret.txt").st_mode & 0o777, 0o400, "so does a linked file")
        self.assertEqual((outside / "secret.txt").read_text(), "x\n")
        self.assertEqual({p: os.stat(p).st_mode for p in roots}, roots, "the scratch root and state are not touched")

    def test_a_scratch_directory_that_is_a_symlink_is_refused_and_its_target_left_alone(self) -> None:
        outside = self.outside_tree()
        os.chmod(outside, 0o000)
        link = self.cfg.state / "scratch" / "issue-1165"
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(common.StateError):
            cleanup._rmtree(link, writable=True)
        self.assertEqual(os.stat(outside).st_mode & 0o777, 0o000)
        self.assertTrue(link.is_symlink())

    def test_writable_removal_is_only_for_folders_inside_the_scratch_root(self) -> None:
        worktree_side = self.cfg.state / "worktrees" / "issue-1166"
        worktree_side.mkdir(parents=True)
        with self.assertRaises(common.StateError):
            cleanup._rmtree(worktree_side, writable=True)
        self.assertTrue(worktree_side.exists())

    def test_lsof_s_deleted_marker_still_matches_the_path(self) -> None:
        """Where lsof marks a removed working directory "<path> (deleted)" (Linux), the path still counts; a
        deleted directory elsewhere does not."""
        path = self.card(1114)
        inside, elsewhere = path / "src", self.state.root / "elsewhere"
        listing = (f"p4242\nfcwd\nn{inside} (deleted)\np4343\nfcwd\nn{elsewhere} (deleted)\n"
                   f"p4444\nfcwd\nn{path} (deleted)\n")
        done = subprocess.CompletedProcess([], 0, stdout=listing, stderr="")
        with mock.patch.object(harness.subprocess, "run", return_value=done):
            found = harness.processes_in(path)
        self.assertEqual(sorted(found), [4242, 4444])

    def test_lsof_runs_without_calls_that_block_on_a_dead_mount(self) -> None:
        """lunate-lane#124: a stale `hard` NFS mount made every plain `lsof` take ~20 s, and a stuck child held its
        pipe open for good; `-b` keeps lsof off the kernel calls (a mount point's stat) that block on it."""
        done = subprocess.CompletedProcess([], 0, stdout="p4242\nfcwd\nn/\n", stderr="")
        with mock.patch.object(harness.subprocess, "run", return_value=done) as run:
            harness.processes_in(self.state.root)
        argv = run.call_args.args[0]
        self.assertEqual(argv[1:], ["-b", "-w", "-n", "-P", "-d", "cwd", "-Fpn"])

    def test_a_worktree_it_cannot_empty_is_kept_by_name_and_every_other_card_still_goes(self) -> None:
        """lsof cannot read one card's processes: that worktree stays (never removed from under a process it
        could not see), the digest lists it under "Kept by cleanup", the other finished card is still removed and
        the steps after the cards still run — then the step fails, naming the card."""
        blind, fine = self.card(850), self.card(741)
        proc = self.spawn(blind)
        self.states = {850: [(856, "MERGED")], 741: [(745, "MERGED")]}
        big = common.state_dir("logs") / "worker-9.log"
        big.write_bytes(b"x" * (cleanup.LOG_LIMIT + 1))
        failed = subprocess.CompletedProcess([], 1, stdout="", stderr="lsof: no permission")
        real_in = harness.processes_in

        def processes_in(path):
            if path.name == "issue-850":
                with mock.patch.object(harness.subprocess, "run", return_value=failed):
                    return real_in(path)
            return real_in(path)

        with mock.patch.object(harness, "processes_in", side_effect=processes_in):
            with self.assertRaises(harness.ProcessesError) as caught:
                cleanup.tidy(self.cfg, "feed", [], {})
        self.assertIn("card #850", str(caught.exception))
        self.assertTrue((blind / ".git").exists(), "never removed from under a process it could not see")
        self.assertIsNone(proc.poll())
        self.assertFalse(fine.exists(), "the other finished card is still removed")
        self.assertTrue((self.cfg.state / "logs" / "worker-9.log.1").exists(), "the later steps still ran")
        self.assertIn("lsof failed (1) listing the processes in", cleanup.read_held()[850])
        self.assertNotIn(741, cleanup.read_held())
        self.assertIn("card #850 is done but its worktree is kept — lsof failed", self.log())

    def log(self):
        return (self.cfg.state / "logs" / "feed.log").read_text()

    def test_cron_s_path_without_usr_sbin_still_finds_lsof_and_stops_the_process(self) -> None:
        """#85 under cron, 30 Nov from 21:10: crontab's PATH is /usr/bin:/bin, `lsof` lives in /usr/sbin, the bare
        name raised FileNotFoundError, and every tick kept the worktrees of #1064, #1072 and #1077."""
        path = self.card(1064)
        proc = self.spawn(path)
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}):
            self.assertEqual(harness.lsof_path(), harness.LSOF_FALLBACK)
            stopped = harness.stop_processes_in(path, grace=1.0)
        self.assertEqual(len(stopped), 1)
        self.assertIn(f"pid {proc.pid}", stopped[0])
        self.assertIsNotNone(proc.wait(timeout=10))

    def test_no_lsof_anywhere_is_named_with_both_places_looked(self) -> None:
        path = self.card(1072)
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}), \
                mock.patch.object(harness, "LSOF_FALLBACK", str(self.state.root / "no-such" / "lsof")):
            with self.assertRaises(harness.ProcessesError) as caught:
                harness.stop_processes_in(path)
        self.assertIn("PATH (/usr/bin:/bin)", str(caught.exception))
        self.assertIn(str(self.state.root / "no-such" / "lsof"), str(caught.exception))

    def test_a_process_that_survives_sigkill_is_named_and_its_worktree_kept(self) -> None:
        path = self.card(781)
        proc = self.spawn(path)
        self.states = {781: [(790, "MERGED")]}
        with mock.patch.object(harness, "_running", return_value=True), mock.patch.object(os, "kill"), \
                mock.patch.object(harness, "stop_processes_in",
                                  side_effect=lambda p, real=harness.stop_processes_in: real(p, grace=0.2)):
            with self.assertRaises(harness.ProcessesError):
                cleanup.tidy(self.cfg, "feed", [], {})
        self.assertTrue((path / ".git").exists())
        self.assertIn(f"survived SIGKILL: pid {proc.pid}", cleanup.read_held()[781])

    def test_the_feeder_still_launches_and_releases_when_cleanup_keeps_a_worktree(self) -> None:
        from scripts import cards, feed, release
        launch = cards.Launch(817, None, frozenset(), "")
        order = []
        with mock.patch.object(feed, "check_lane_code"), mock.patch.object(open_pr, "sweep_secret_dir", return_value=0), \
                mock.patch.object(harness, "lifted_by_hand", return_value=[]), \
                mock.patch.object(feed, "decide_all", return_value=([launch], [], [], [], [], [], [], [])), \
                mock.patch.object(github, "closed_card", return_value=None), \
                mock.patch.object(feed, "start", side_effect=lambda cfg, l: order.append("launch") or 4242), \
                mock.patch.object(github, "open_pulls", return_value=[]), \
                mock.patch.object(cleanup, "tidy", side_effect=harness.ProcessesError("card #850: lsof failed")), \
                mock.patch.object(release, "tick", side_effect=lambda cfg, job: order.append("release")):
            self.assertEqual(feed.main(), 1, "the tick fails, by name")
        self.assertEqual(order, ["launch", "release"])
        self.assertIn("FAILED — card #850: lsof failed", self.log())

    def test_a_review_worktree_is_emptied_of_processes_before_it_is_removed(self) -> None:
        worktree = common.state_dir("reviews") / "pr-741"
        git(self.clone, "worktree", "add", "-q", "--detach", str(worktree), "origin/main")
        proc = self.spawn(worktree)
        review.remove_review_worktree(self.cfg, 741)
        self.assertIsNotNone(proc.wait(timeout=15))
        self.assertFalse(worktree.exists())
        self.assertIn(f"stopped pid {proc.pid}", (self.cfg.state / "logs" / "review.log").read_text())

    def test_a_dirty_or_untracked_worktree_is_kept_and_flagged(self) -> None:
        """Review of #17, item 4."""
        dirty, untracked = self.card(1), self.card(2)
        (dirty / "README").write_text("edited\n")
        (untracked / "new.cs").write_text("x\n")
        self.states = {1: [(11, "CLOSED")], 2: [(12, "MERGED")]}
        cleanup.tidy(self.cfg, "feed", [], {})
        self.assert_kept(1, dirty, "uncommitted or untracked changes")
        self.assert_kept(2, untracked, "uncommitted or untracked changes")
        self.landed.assert_not_called()

    def test_commits_a_refused_push_left_behind_are_kept_and_flagged(self) -> None:
        """The review's path: the PR is closed, the card runs again, its push is refused — nothing is open."""
        path = self.card(3)
        old_head = self.commit(path, "first.cs")
        git(path, "push", "-q", "origin", "wt/issue-3")
        self.commit(path, "unpushed.cs")
        self.states, self.heads = {3: [(13, "CLOSED")]}, {13: old_head}
        cleanup.tidy(self.cfg, "feed", [], {})
        self.assert_kept(3, path, "1 commit(s) on wt/issue-3 that are not on GitHub")

    def test_a_squash_merged_branch_whose_remote_was_deleted_goes(self) -> None:
        path = self.card(4)
        head = self.commit(path, "fix.cs")
        self.states, self.heads = {4: [(14, "MERGED")]}, {14: head}  # never on an origin ref, but GitHub has it
        cleanup.tidy(self.cfg, "feed", [], {})
        self.assertFalse(path.exists())
        self.assertEqual(git(self.clone, "branch", "--list", "wt/issue-4"), "")
        self.assertEqual(cleanup.read_held(), {})

    def test_a_head_that_cannot_be_checked_is_kept(self) -> None:
        path = self.card(5)
        self.commit(path, "fix.cs")
        self.states, self.heads = {5: [(15, "CLOSED")]}, {15: "0123456789abcdef0123456789abcdef01234567"}
        cleanup.tidy(self.cfg, "feed", [], {})
        self.assert_kept(5, path, "could not be checked")

    def test_the_digest_lists_what_cleanup_kept(self) -> None:
        from scripts import digest
        from tests.helpers import REQUIRED
        import datetime

        text = digest.compose(self.cfg, [], [], [], REQUIRED, datetime.datetime.now(datetime.timezone.utc),
                              kept={3: "1 commit(s) on wt/issue-3 that are not on GitHub"})
        self.assertIn("Kept by cleanup (1)", text)
        self.assertIn("card #3 — 1 commit(s) on wt/issue-3 that are not on GitHub", text)

    def test_no_script_forces_a_git_removal(self) -> None:
        import re

        for script in sorted((pathlib.Path(cleanup.__file__).parent).glob("*.py")):
            code = "\n".join(line.split("#")[0] for line in script.read_text().splitlines())
            with self.subTest(script=script.name):
                self.assertNotRegex(code, r'"--force"|"-D"|--force-with-lease')

    def test_a_merge_that_is_not_a_squash_is_called_out(self) -> None:
        self.card(1)
        self.states = {1: [(11, "MERGED")]}
        self.landed.side_effect = lambda cfg, n: ("abcdef0123", 2)
        cleanup.tidy(self.cfg, "feed", [], {})
        self.assertIn("NOT a squash", (self.cfg.state / "logs" / "feed.log").read_text())

    def test_a_reopened_card_whose_branch_has_an_open_pull_request_stays(self) -> None:
        path = self.card(6)
        self.states = {6: [(16, "CLOSED"), (26, "OPEN")]}
        cleanup.tidy(self.cfg, "feed", [], {})
        self.assertTrue(path.exists())

    def test_a_dry_run_removes_nothing(self) -> None:
        path = self.card(1)
        self.states = {1: [(11, "MERGED")]}
        cleanup.tidy(self.cfg, "feed", [], {}, dry_run=True)
        self.assertTrue(path.exists())
        self.assertIn("would remove card #1", (self.cfg.state / "logs" / "feed.log").read_text())

    def test_an_unreadable_pull_request_list_removes_nothing(self) -> None:
        path = self.card(1)
        common.gh_json.side_effect = GhError("HTTP 502")
        with self.assertRaises(GhError):
            cleanup.tidy(self.cfg, "feed", [], {})
        self.assertTrue(path.exists())


class RerunPruneTests(unittest.TestCase):
    """Review of #17, round two, item 5: rerun records go with the pull requests they were for."""

    def setUp(self) -> None:
        self.state = TempState()
        self.cfg = self.state.cfg
        self.addCleanup(self.state.close)
        out = mock.patch("sys.stdout", new=io.StringIO())
        out.start()
        self.addCleanup(out.stop)
        for pr, head in ((50, "h1"), (51, "h2"), (52, "h3")):
            harness.note_rerun(pr, head, (77,))

    def tidy(self, open_pulls, dry_run=False):
        with mock.patch.object(cleanup, "finished", return_value={}), mock.patch.object(review, "reap"):
            cleanup.tidy(self.cfg, "feed", open_pulls, {}, dry_run)

    def test_records_of_pull_requests_no_longer_open_are_pruned(self) -> None:
        self.tidy([pull(50, 9)])
        self.assertEqual(harness.reran(), frozenset({(50, "h1")}))
        self.assertIn("pruned 2 rerun record(s)", (self.cfg.state / "logs" / "feed.log").read_text())

    def test_a_dry_run_prunes_nothing(self) -> None:
        self.tidy([], dry_run=True)
        self.assertEqual(len(harness.reran()), 3)

    def test_an_unreadable_record_is_a_named_failure_not_a_silent_skip(self) -> None:
        (self.cfg.state / "reruns" / "53.json").write_text("{")
        with self.assertRaises(common.StateError):
            harness.prune_reruns([50])


class LogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.state = TempState()
        self.addCleanup(self.state.close)
        self.logs = common.state_dir("logs")

    def test_a_log_over_the_limit_is_rotated_and_the_oldest_dropped(self) -> None:
        log = self.logs / "feed.log"
        for n in range(1, 5):
            log.write_text("x" * 20 + f" generation {n}\n")
            self.assertEqual(cleanup.rotate_logs(limit=10, keep=3), ["feed.log"])
        self.assertFalse(log.exists())
        self.assertEqual([(self.logs / f"feed.log.{n}").read_text().split()[-1] for n in (1, 2, 3)], ["4", "3", "2"])
        self.assertFalse((self.logs / "feed.log.4").exists())

    def test_a_small_log_is_left_alone(self) -> None:
        (self.logs / "review.log").write_text("short\n")
        (self.logs / "worker-3.out").write_text("short\n")
        self.assertEqual(cleanup.rotate_logs(limit=1000), [])

    def test_old_session_logs_are_pruned(self) -> None:
        sessions = common.state_dir("sessions")
        old, new = sessions / "issue-1-1.jsonl", sessions / "issue-2-2.jsonl"
        old.write_text("{}")
        new.write_text("{}")
        os.utime(old, (time.time() - 20 * 86400,) * 2)
        self.assertEqual(cleanup.prune_sessions(days=14), 1)
        self.assertEqual(sorted(p.name for p in sessions.iterdir()), ["issue-2-2.jsonl"])


class ReviewReapTests(unittest.TestCase):
    """A review run SIGKILLed mid-session: its record names the session, which the next tick kills."""

    def setUp(self) -> None:
        self.state = TempState()
        self.cfg = self.state.cfg
        self.origin, self.clone = origin_and_clone(self.state.root)
        self.addCleanup(self.state.close)
        out = mock.patch("sys.stdout", new=io.StringIO())
        out.start()
        self.addCleanup(out.stop)

    def test_a_dead_review_runs_session_is_killed_and_its_worktree_removed(self) -> None:
        worktree = common.state_dir("reviews") / "pr-77"
        git(self.clone, "worktree", "add", "-q", "--detach", str(worktree), "origin/main")
        import threading

        session = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)", "--session-id",
                                    "review-77-x"], start_new_session=True)
        threading.Thread(target=session.wait, daemon=True).start()  # as launchd reaps a real orphan
        self.addCleanup(lambda: session.poll() is None and session.kill())
        time.sleep(0.3)
        self.assertIsNone(session.poll(), "the stand-in session is running")
        harness.record_review(77, 999999, worktree)  # a driver pid that is not running
        harness.note_review_session(77, 999999, session.pid, "review-77-x")
        review.reap(self.cfg, "review")
        self.assertIsNotNone(session.wait(timeout=30), "the session was killed")
        self.assertFalse(worktree.exists())
        self.assertNotIn("pr-77", git(self.clone, "worktree", "list"))
        self.assertEqual(list((self.cfg.state / "reviewing").iterdir()), [])
        self.assertIn("cleared the review of #77", (self.cfg.state / "logs" / "review.log").read_text())

    def session(self) -> subprocess.Popen:
        """A stand-in session that nothing reaps until the test is over: killed, it stays a zombie."""
        session = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)", "--session-id",
                                    "review-78-x"], start_new_session=True)
        self.addCleanup(session.wait)
        self.addCleanup(session.kill)
        time.sleep(0.3)
        return session

    def test_136_a_killed_session_that_is_not_reaped_yet_is_gone(self) -> None:
        """macOS answers EPERM for its group, which read as a session that could not be signalled."""
        session = self.session()
        self.assertTrue(harness.reap_session(78, (session.pid, "review-78-x"), grace=2.0))
        self.assertFalse(harness._group_running(session.pid))

    def test_136_a_running_session_that_cannot_be_signalled_and_an_unread_process_table_are_errors(self) -> None:
        session = self.session()
        self.assertTrue(harness._group_running(session.pid))
        with mock.patch.object(harness.os, "killpg", side_effect=PermissionError(1, "Operation not permitted")):
            with self.assertRaisesRegex(common.StateError, "could not be signalled"):
                harness.reap_session(78, (session.pid, "review-78-x"))
            with mock.patch.object(harness, "_command", return_value="pi --session-id review-78-x"):
                for answer in ({"side_effect": OSError("no ps")},
                               {"return_value": subprocess.CompletedProcess([], 1, "", "ps: denied")},
                               {"return_value": subprocess.CompletedProcess([], 0, "", "")}):
                    with self.subTest(answer), mock.patch.object(harness.subprocess, "run", **answer):
                        with self.assertRaisesRegex(common.StateError, "ps (could not be run|failed)"):
                            harness.reap_session(78, (session.pid, "review-78-x"))
        self.assertIsNone(session.poll())

    def test_a_dead_review_whose_worktree_cannot_be_emptied_is_kept_and_the_reviews_due_still_run(self) -> None:
        """Two dead review runs: #850's worktree has a process lsof cannot see, #817's does not. #817 is cleared,
        #850 keeps its worktree and record (tried again next tick), and the review due now is still posted."""
        for pr in (850, 817):
            git(self.clone, "worktree", "add", "-q", "--detach", str(common.state_dir("reviews") / f"pr-{pr}"),
                "origin/main")
            harness.record_review(pr, 999999, common.state_dir("reviews") / f"pr-{pr}")
        real_stop = harness.stop_processes_in

        def stop(path, **kw):
            if path.name == "pr-850":
                raise harness.ProcessesError(f"lsof failed (1) listing the processes in {path}: no permission")
            return real_stop(path, **kw)

        posted = []
        due = pull(900, 9)
        with mock.patch.object(harness, "stop_processes_in", side_effect=stop), \
                mock.patch.object(review, "due", return_value=[due]), \
                mock.patch.object(review, "run_review", return_value=("APPROVE", "ok", "m")), \
                mock.patch.object(review, "post", side_effect=lambda cfg, p, *a: posted.append(p.number) or True):
            self.assertEqual(review.main(), 1, "the reap step fails, by name")
        self.assertEqual(posted, [900], "the review due was still posted")
        self.assertTrue((common.state_dir("reviews") / "pr-850").exists())
        self.assertFalse((common.state_dir("reviews") / "pr-817").exists())
        self.assertEqual(sorted(p.name for p in (self.cfg.state / "reviewing").iterdir()), ["850.json"])
        log = (self.cfg.state / "logs" / "review.log").read_text()
        self.assertIn("review worktree(s) kept, cleared 1 other(s): #850: lsof failed", log)
        self.assertIn("#900 reviewed at", log)

    def test_a_live_review_run_is_left_alone(self) -> None:
        worktree = common.state_dir("reviews") / "pr-78"
        git(self.clone, "worktree", "add", "-q", "--detach", str(worktree), "origin/main")
        harness.record_review(78, os.getpid(), worktree)
        with mock.patch.object(harness, "review_alive", return_value=True):
            review.reap(self.cfg, "review")
        self.assertTrue(worktree.exists())

    def victim(self):
        victim = self.state.root / "victim"
        victim.mkdir()
        (victim / "precious").write_text("keep\n")
        return victim

    def test_a_forged_record_cannot_make_cleanup_touch_anything_outside(self) -> None:
        """Review of #17, item 3: `…/reviews/../../victim` in a record written by a session."""
        victim = self.victim()
        for forged in (common.state_dir("reviews") / ".." / ".." / "victim", victim):
            with self.subTest(worktree=str(forged)):
                record = self.cfg.state / "reviewing" / "77.json"
                common.state_dir("reviewing")
                record.write_text(json.dumps({"pr": 77, "pid": 999999, "worktree": str(forged)}))
                with self.assertRaises(common.StateError):
                    review.reap(self.cfg, "review")
                self.assertEqual((victim / "precious").read_text(), "keep\n")
                record.unlink()

    def test_a_symlinked_review_worktree_is_refused_not_followed(self) -> None:
        victim = self.victim()
        (common.state_dir("reviews") / "pr-78").symlink_to(victim)
        harness.record_review(78, 999999, self.cfg.state / "reviews" / "pr-78")
        with self.assertRaises(common.StateError):
            review.reap(self.cfg, "review")
        self.assertEqual((victim / "precious").read_text(), "keep\n")

    def test_a_symlinked_card_worktree_is_refused_not_followed(self) -> None:
        victim = self.victim()
        (common.state_dir("worktrees") / "issue-7").symlink_to(victim)
        with self.assertRaises(common.StateError):
            cleanup.remove_card(self.cfg, 7)
        self.assertEqual((victim / "precious").read_text(), "keep\n")

    def test_the_review_run_records_itself_and_clears_its_record(self) -> None:
        seen = {}

        def session(cfg, *, on_start, worktree, log_path, scratch, model, **_):
            seen["model"] = model
            on_start(4242, "review-5-x")
            seen["record"] = json.loads((self.cfg.state / "reviewing" / "5.json").read_text())
            (scratch / "verdict.json").write_text(json.dumps({"event": "APPROVE", "body": "ok", "written_by": "scripts/verdict.py"}))
            log_path.write_text("")
            return harness.Outcome(0, False, 1, False)

        head = git(self.clone, "rev-parse", "origin/main")
        with mock.patch.object(harness, "run_session", side_effect=session), \
                mock.patch.object(review.dispatch_card, "card", return_value={"body": "b"}), \
                mock.patch.object(github, "worker_report", return_value=""), \
                mock.patch.object(github, "decisions_for", return_value=[]), \
                mock.patch.object(github, "open_pulls", return_value=[]):
            result = review.run_review(self.cfg, pull(5, 9, head=head, files=("docs/a.md",)))
        self.assertEqual(result, ("APPROVE", "ok", self.cfg.reviewer_light))
        self.assertEqual(seen["model"], self.cfg.reviewer_light, "the session ran on the model the review names")
        self.assertEqual((seen["record"]["pid"], seen["record"]["session_pgid"]), (os.getpid(), 4242))
        self.assertFalse((self.cfg.state / "reviewing" / "5.json").exists())


if __name__ == "__main__":
    unittest.main()
