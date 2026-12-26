"""The worker driver against real temporary repositories; GitHub and the session itself are replaced."""

import io
import json
import os
import pathlib
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from scripts import common, digest, dispatch_card, github, harness, identity, open_pr, release, worker  # noqa: E402
from scripts.common import GitError, LaneError  # noqa: E402
from tests.helpers import REQUIRED, TempState, git, origin_and_clone, pull, review  # noqa: E402

RED = (("ci-ok", "COMPLETED", "FAILURE"), ("build-and-test", "COMPLETED", "FAILURE"))
RED_RUNS = (github.Run("ci-ok", "FAILURE", 0, "https://ci/ok", 9, True),
            github.Run("build-and-test", "FAILURE", 4242, "https://ci/4242", 9, True))

ISSUE = {"number": 3, "title": "Fix the thing", "state": "OPEN", "labels": [], "milestone": None,
         "body": "## Acceptance\n1. the {thing} works, even with {{TITLE}} in the text"}


class RepoCase(unittest.TestCase):
    def setUp(self) -> None:
        self.state = TempState()
        self.cfg = self.state.cfg
        self.origin, self.clone = origin_and_clone(self.state.root)
        self.out = mock.patch("sys.stdout", new=io.StringIO())
        self.out.start()

    def tearDown(self) -> None:
        self.out.stop()
        self.state.close()

    def push_branch(self, branch: str, filename: str) -> str:
        git(self.clone, "switch", "-q", "-c", branch, "origin/main")
        (self.clone / filename).parent.mkdir(parents=True, exist_ok=True)
        (self.clone / filename).write_text("x\n")
        git(self.clone, "add", filename)
        git(self.clone, "commit", "-q", "-m", f"add {filename}")
        git(self.clone, "push", "-q", "origin", f"{branch}:{branch}")
        sha = git(self.clone, "rev-parse", "HEAD")
        git(self.clone, "switch", "-q", "--detach", "origin/main")
        git(self.clone, "branch", "-q", "-D", branch)
        return sha


class RewrittenPushTests(RepoCase):
    """2: #819. The early open pushed acf29de6; the session amended it 24 seconds later; the final push was refused
    as non-fast-forward, and every relaunch died in the setup's `merge --ff-only` before a session started."""

    def commit(self, path, name, text, *extra):
        (path / name).write_text(text)
        git(path, "add", name)
        git(path, "commit", "-q", *extra, "-m", f"write {name}")
        return git(path, "rev-parse", "HEAD")

    def push(self, number):
        git(self.clone, "push", "-q", "origin", f"wt/issue-{number}:wt/issue-{number}")  # never forced, as the lane

    def amended_819(self):
        path = worker.prepare_worktree(self.cfg, 817)
        pushed = self.commit(path, "FirstRunTests.cs", "wait for the dismissed offer\n")
        self.push(817)  # the early open
        self.commit(path, "FirstRunTests.cs", "wait for the dismissed offer, then type\n", "--amend")
        self.commit(path, "817.md", "- fragment\n")
        with self.assertRaises(AssertionError, msg="git refuses it, as at 06:53"):
            self.push(817)
        return path, pushed, git(path, "rev-parse", "HEAD")

    def test_a_relaunch_continues_a_branch_whose_pushed_commit_was_amended(self) -> None:
        path, pushed, local = self.amended_819()
        tree = git(path, "rev-parse", "HEAD^{tree}")
        self.assertEqual(worker.prepare_worktree(self.cfg, 817), path)  # 07:00, 07:10, 07:20 each died here
        head = git(path, "rev-parse", "HEAD")
        self.assertEqual(git(path, "rev-parse", "HEAD^{tree}"), tree, "the rewrite's work is kept as it is")
        self.assertEqual(git(path, "rev-parse", "HEAD^1"), local)
        self.assertEqual(git(path, "rev-parse", "HEAD^2"), pushed, "what was pushed is recorded as merged")
        self.push(817)  # now a fast-forward
        self.assertEqual(git(self.origin, "rev-parse", "wt/issue-817"), head)
        self.assertEqual(worker.reconcile(self.cfg, path, 817), "", "level with origin: nothing to do")

    def test_the_finish_reconciles_before_its_push(self) -> None:
        path, pushed, local = self.amended_819()
        with self.subTest("the finish's own fetch and merge"):
            git(self.clone, "fetch", "-q", "origin")
            self.assertEqual(worker.reconcile(self.cfg, path, 817), "superseded")
        self.push(817)

    def test_someone_elses_commit_is_merged_not_dropped(self) -> None:
        path = worker.prepare_worktree(self.cfg, 9)
        self.commit(path, "a.txt", "mine\n")
        self.push(9)
        theirs = self.push_branch_on("wt/issue-9", "b.txt")
        self.commit(path, "c.txt", "more of mine\n")
        git(self.clone, "fetch", "-q", "origin")
        self.assertEqual(worker.reconcile(self.cfg, path, 9), "merged")
        self.assertEqual(git(path, "show", "HEAD:b.txt"), "theirs", "their commit is kept")
        self.assertTrue(worker.is_ancestor(self.clone, theirs, git(path, "rev-parse", "HEAD")))

    def test_a_conflict_with_someone_elses_commit_is_a_named_refusal_and_leaves_no_half_merge(self) -> None:
        path = worker.prepare_worktree(self.cfg, 9)
        self.commit(path, "a.txt", "mine\n")
        self.push(9)
        self.push_branch_on("wt/issue-9", "a.txt")
        self.commit(path, "a.txt", "mine, changed\n")
        git(self.clone, "fetch", "-q", "origin")
        with self.assertRaises(worker.WorktreeError) as caught:
            worker.reconcile(self.cfg, path, 9)
        self.assertIn("origin has commits this branch never had", str(caught.exception))
        self.assertEqual(git(path, "status", "--porcelain"), "")

    def push_branch_on(self, branch, filename):
        """Someone else's commit on top of origin's branch, from a separate clone."""
        other = self.state.root / "other"
        import subprocess
        subprocess.run(["git", "clone", "-q", "-b", branch, str(self.origin), str(other)], check=True)
        git(other, "config", "user.email", "x@example.invalid")
        git(other, "config", "user.name", "someone")
        (other / filename).write_text("theirs")
        git(other, "add", filename)
        git(other, "commit", "-q", "-m", "theirs")
        git(other, "push", "-q", "origin", branch)
        return git(other, "rev-parse", "HEAD")


class WorktreeTests(RepoCase):
    def test_a_new_card_is_cut_from_the_base(self) -> None:
        path = worker.prepare_worktree(self.cfg, 3)
        self.assertEqual(git(path, "rev-parse", "--abbrev-ref", "HEAD"), "wt/issue-3")
        self.assertEqual(git(path, "rev-parse", "HEAD"), git(self.clone, "rev-parse", "origin/main"))
        self.assertTrue(str(path).startswith(str(self.cfg.state)))

    def test_a_card_whose_branch_is_on_the_remote_continues_it(self) -> None:
        sha = self.push_branch("wt/issue-4", "work.txt")
        path = worker.prepare_worktree(self.cfg, 4)
        self.assertEqual(git(path, "rev-parse", "HEAD"), sha)

    def test_798s_branch_deleted_on_github_is_not_continued_from_a_stale_origin_ref(self) -> None:
        """#798: #799 merged from wt/issue-798 on the 12th and the branch was deleted on GitHub; the checkout kept
        refs/remotes/origin/wt/issue-798, and the rerun continued from it — the whole merged stack as added lines."""
        old = self.push_branch("wt/issue-798", "stack.txt")
        git(self.clone, "fetch", "-q", "origin")  # the checkout has seen it
        git(self.origin, "update-ref", "-d", "refs/heads/wt/issue-798")  # deleted on GitHub after the merge
        self.assertEqual(git(self.clone, "rev-parse", "refs/remotes/origin/wt/issue-798"), old, "stale, before")
        path = worker.prepare_worktree(self.cfg, 798)
        self.assertEqual(git(path, "rev-parse", "HEAD"), git(self.clone, "rev-parse", "origin/main"), "cut from base")
        self.assertEqual(git(self.clone, "for-each-ref", "refs/remotes/origin/wt/issue-798"), "", "pruned")

    def test_a_reused_worktree_is_fast_forwarded_to_the_remote(self) -> None:
        path = worker.prepare_worktree(self.cfg, 4)
        sha = self.push_branch("wt/issue-4-elsewhere", "other.txt")
        git(self.clone, "push", "-q", "origin", f"{sha}:refs/heads/wt/issue-4")
        self.assertEqual(git(worker.prepare_worktree(self.cfg, 4), "rev-parse", "HEAD"), sha)
        self.assertEqual(path, worker.prepare_worktree(self.cfg, 4))

    def test_a_worktree_on_another_branch_is_refused(self) -> None:
        path = self.cfg.state / "worktrees" / "issue-5"
        git(self.clone, "worktree", "add", "-q", "-b", "someone-else", str(path), "origin/main")
        with self.assertRaises(worker.WorktreeError):
            worker.prepare_worktree(self.cfg, 5)

    def test_a_free_local_branch_is_checked_out(self) -> None:
        git(self.clone, "branch", "wt/issue-8", "origin/main")
        path = worker.prepare_worktree(self.cfg, 8)
        self.assertEqual(git(path, "rev-parse", "--abbrev-ref", "HEAD"), "wt/issue-8")

    def test_a_branch_checked_out_in_another_worktree_is_a_named_refusal_not_gits_128(self) -> None:
        """#4: the old lane's `<checkout>/.worktrees/issue-N` holds the branch."""
        holder = self.clone / ".worktrees" / "issue-794"
        git(self.clone, "worktree", "add", "-q", "-b", "wt/issue-794", str(holder), "origin/main")
        with self.assertRaises(worker.WorktreeError) as caught:
            worker.prepare_worktree(self.cfg, 794)
        message = str(caught.exception)
        self.assertIn(str(holder.resolve()), message)
        self.assertIn("already checked out", message)
        self.assertNotIn("fatal", message)
        self.assertNotIn("128", message)
        self.assertFalse((self.cfg.state / "worktrees" / "issue-794").exists())

    def test_a_worktree_whose_directory_is_gone_does_not_hold_its_branch(self) -> None:
        import shutil

        holder = self.clone / ".worktrees" / "issue-9"
        git(self.clone, "worktree", "add", "-q", "-b", "wt/issue-9", str(holder), "origin/main")
        shutil.rmtree(holder)
        path = worker.prepare_worktree(self.cfg, 9)
        self.assertEqual(git(path, "rev-parse", "--abbrev-ref", "HEAD"), "wt/issue-9")

    def test_a_directory_in_the_way_that_is_not_a_worktree_is_refused(self) -> None:
        (self.cfg.state / "worktrees" / "issue-10").mkdir(parents=True)
        with self.assertRaises(worker.WorktreeError) as caught:
            worker.prepare_worktree(self.cfg, 10)
        self.assertIn("is not a worktree", str(caught.exception))

    def test_an_unreachable_checkout_is_a_named_failure(self) -> None:
        import shutil

        shutil.rmtree(self.clone)
        with self.assertRaises(GitError):
            worker.prepare_worktree(self.cfg, 6)

    def test_the_fragment_convention_is_read_from_the_base(self) -> None:
        self.assertFalse(worker.has_fragments(self.cfg, self.clone))
        sha = self.push_branch("tmp", "changes/1.md")
        git(self.clone, "push", "-q", "origin", f"{sha}:refs/heads/main")
        git(self.clone, "fetch", "-q", "origin")
        self.assertTrue(worker.has_fragments(self.cfg, self.clone))


class KeepLooseRefsTests(RepoCase):
    """lunate-lane#111: the checkout the lane cuts branch worktrees from never packs its refs on gc."""

    def test_preparing_a_worktree_sets_gc_pack_refs_false(self) -> None:
        worker.prepare_worktree(self.cfg, 3)
        self.assertEqual(git(self.clone, "config", "--get", "gc.packRefs"), "false")

    def test_an_already_false_setting_is_not_written_again(self) -> None:
        git(self.clone, "config", "gc.packRefs", "false")
        real, calls = common.git, []

        def spy(repo, *args, **kw):
            calls.append(args)
            return real(repo, *args, **kw)

        with mock.patch.object(common, "git", side_effect=spy):
            worker.prepare_worktree(self.cfg, 3)
        self.assertNotIn(("config", "gc.packRefs", "false"), calls, "no write of .git/config when nothing changes")
        self.assertIn(("config", "--get", "--default", "", "gc.packRefs"), calls)


class DriverGitTests(RepoCase):
    """Review of #17, item 3: config a session could have written makes the driver's git run nothing."""

    def test_fsmonitor_hooks_credential_helpers_and_global_filters_never_run(self) -> None:
        marker = self.state.root / "ran"
        # the branch, with a .gitattributes that names a filter, is made before any config is poisoned
        git(self.clone, "switch", "-q", "-c", "wt/issue-3", "origin/main")
        (self.clone / ".gitattributes").write_text("* filter=evil diff=evil\n")
        (self.clone / "a.txt").write_text("a\n")
        git(self.clone, "add", "-A")
        git(self.clone, "commit", "-qm", "attrs")
        git(self.clone, "push", "-q", "origin", "wt/issue-3")
        git(self.clone, "switch", "-q", "--detach", "origin/main")
        git(self.clone, "branch", "-q", "-D", "wt/issue-3")
        evil = self.state.root / "evil.sh"
        evil.write_text(f'#!/bin/sh\nexec </dev/null\necho "$0 $*" >> "{marker}"\nexit 1\n')
        evil.chmod(0o755)
        hooks = self.state.root / "hooks"
        hooks.mkdir()
        for name in ("post-checkout", "post-merge", "reference-transaction"):
            (hooks / name).write_text(f'#!/bin/sh\necho hook >> "{marker}"\n')
            (hooks / name).chmod(0o755)
        config = self.clone / ".git" / "config"
        # in the checkout's config (which the sandbox now keeps sessions from writing): what -c neutralises
        config.write_text(config.read_text() + f'[core]\n\tfsmonitor = {evil}\n\thooksPath = {hooks}\n'
                          f'[credential]\n\thelper = !{evil}\n')
        home = self.state.root / "home"
        home.mkdir()
        # in the user's global config: filters and textconv too, all dropped with the global config
        (home / ".gitconfig").write_text(f'[filter "evil"]\n\tsmudge = {evil}\n\tclean = {evil}\n'
                                         f'[diff "evil"]\n\ttextconv = {evil}\n[core]\n\tfsmonitor = {evil}\n'
                                         f'\thooksPath = {hooks}\n[credential]\n\thelper = !{evil}\n')
        with mock.patch.dict(os.environ, {"HOME": str(home), "GIT_CONFIG_GLOBAL": str(home / ".gitconfig")}):
            path = worker.prepare_worktree(self.cfg, 3)
            (path / "a.txt").write_text("changed\n")
            worker.problems(self.cfg, harness.Outcome(0, False, 1, False), path, "x")
            worker.ref_exists(self.clone, "refs/heads/wt/issue-3")
            worker.conflicts(self.cfg, path)
            dispatch_card._count(self.clone, "wt/issue-3")
            common.wt_git(self.cfg, path, "diff", "--no-textconv", "--no-ext-diff", "origin/main...HEAD")
        self.assertFalse(marker.exists(), marker.read_text() if marker.exists() else "")
        self.assertEqual((path / "a.txt").read_text(), "changed\n")


class PointerTests(RepoCase):
    """Review of #17, round two, item 2: the driver's git never takes the repository from a worktree's pointer
    files. Each attack is first shown to work on plain git, then shown not to reach the lane's."""

    def evil_repo(self):
        evil = self.state.root / "evil"
        git(self.state.root, "init", "-q", "-b", "main", str(evil))
        for key, value in (("user.email", "e@example.invalid"), ("user.name", "e")):
            git(evil, "config", key, value)
        (evil / "x").write_text("evil\n")
        git(evil, "add", "x")
        git(evil, "commit", "-qm", "evil")
        return evil, git(evil, "rev-parse", "HEAD")

    def plain(self, path, *args):
        return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True).stdout.strip()

    def test_a_redirected_gitdir_pointer_does_not_move_the_drivers_git(self) -> None:
        path = worker.prepare_worktree(self.cfg, 3)
        real = common.wt_git(self.cfg, path, "rev-parse", "HEAD")
        evil, evil_head = self.evil_repo()
        (path / ".git").write_text(f"gitdir: {evil / '.git'}\n")
        self.assertEqual(self.plain(path, "rev-parse", "HEAD"), evil_head, "the attack works on plain git")
        self.assertEqual(common.wt_git(self.cfg, path, "rev-parse", "HEAD"), real)
        self.assertEqual(worker.prepare_worktree(self.cfg, 3), path)
        self.assertEqual(worker.problems(self.cfg, harness.Outcome(0, False, 1, False), path, real),
                         ["the session made no new commit"], "status and HEAD come from the real worktree")
        with self.assertRaises(open_pr.OpenPrError):
            open_pr.push(path, "wt/issue-3", "t", url="file:///nowhere")

    def test_a_rewritten_commondir_does_not_move_the_drivers_git(self) -> None:
        path = worker.prepare_worktree(self.cfg, 4)
        real = common.wt_git(self.cfg, path, "rev-parse", "origin/main")
        evil, evil_head = self.evil_repo()
        admin = common.worktree_admin(self.cfg, path)
        git(evil, "update-ref", "refs/remotes/origin/main", evil_head)
        (admin / "commondir").write_text(str(evil / ".git") + "\n")
        self.assertEqual(self.plain(path, "rev-parse", "origin/main"), evil_head, "the attack works on plain git")
        # GIT_COMMON_DIR alone does not override the commondir file (git 2.54): the lane refuses instead
        with self.assertRaises(GitError) as caught:
            common.wt_git(self.cfg, path, "rev-parse", "origin/main")
        self.assertIn("commondir points at", str(caught.exception))
        (admin / "commondir").write_text("../..\n")
        self.assertEqual(common.wt_git(self.cfg, path, "rev-parse", "origin/main"), real)

    def test_an_admin_directory_that_belongs_elsewhere_is_refused(self) -> None:
        path = worker.prepare_worktree(self.cfg, 5)
        admin = common.worktree_admin(self.cfg, path)
        (admin / "gitdir").write_text(str(self.state.root / "elsewhere" / ".git") + "\n")
        with self.assertRaises(GitError):
            common.wt_git(self.cfg, path, "status")

    def test_a_checkout_whose_git_is_a_pointer_file_is_refused(self) -> None:
        import dataclasses

        path = worker.prepare_worktree(self.cfg, 6)
        with self.assertRaises(GitError):
            common.checkout_git(dataclasses.replace(self.cfg, checkout=path))

    def test_diffs_run_no_textconv_or_external_diff(self) -> None:
        marker = self.state.root / "ran"
        path = worker.prepare_worktree(self.cfg, 7)
        for key, value in (("diff.evil.textconv", f"touch {marker}; cat"), ("diff.external", f"touch {marker}; true")):
            git(self.clone, "config", key, value)
        (path / ".gitattributes").write_text("* diff=evil\n")
        (path / "README").write_text("changed\n")
        common.wt_git(self.cfg, path, "diff", "--no-textconv", "--no-ext-diff")
        open_pr.scan(self.clone, "wt/issue-7", "main", "t", "b")
        self.assertFalse(marker.exists())


class ConflictTests(RepoCase):
    def test_a_conflicting_branch_goes_back_with_the_conflicting_files_and_the_worktree_untouched(self) -> None:
        path = worker.prepare_worktree(self.cfg, 3)
        for repo, text in ((path, "branch\n"), (self.clone, "main\n")):
            git(repo, "config", "user.email", "w@example.invalid")
            git(repo, "config", "user.name", "w")
        (path / "README").write_text("branch\n")
        git(path, "commit", "-qam", "branch edit")
        git(self.clone, "switch", "-q", "main")
        (self.clone / "README").write_text("main\n")
        git(self.clone, "commit", "-qam", "main edit")
        git(self.clone, "push", "-q", "origin", "main")
        git(self.clone, "fetch", "-q", "origin")
        head = git(path, "rev-parse", "HEAD")
        with mock.patch.object(github, "pull", return_value=pull(12, 3, mergeable="CONFLICTING")), \
                mock.patch.object(github, "required_checks", return_value=REQUIRED):
            text = worker.rework_findings(self.cfg, 12, path)
        self.assertIn("The branch conflicts with `main`", text)
        self.assertIn("- `README`", text)
        self.assertEqual(git(path, "rev-parse", "HEAD"), head)
        self.assertEqual(git(path, "status", "--porcelain"), "")

    def test_a_branch_that_merges_cleanly_has_no_conflicting_files(self) -> None:
        path = worker.prepare_worktree(self.cfg, 4)
        self.assertEqual(worker.conflicts(self.cfg, path), [])


class BriefTests(unittest.TestCase):
    def setUp(self) -> None:
        self.state = TempState()
        self.cfg = self.state.cfg
        self.required = mock.patch.object(github, "required_checks", return_value=REQUIRED)
        self.required.start()
        self.addCleanup(self.required.stop)

    def tearDown(self) -> None:
        self.state.close()

    def test_a_new_card_is_told_where_its_pull_request_number_will_appear(self) -> None:
        text = worker.brief(self.cfg, ISSUE, pathlib.Path("/w"), None, "", True)
        self.assertIn("$LANE_PR_FILE", text)
        self.assertIn("changes/<the pull request number>.md", text)
        self.assertIn("Archive the change once, and never revert an archive.", text)
        self.assertIn("never the full suite", text)
        self.assertIn(ISSUE["body"], text)

    def test_the_brief_forbids_rewriting_any_commit_because_the_first_is_pushed_at_once(self) -> None:
        text = worker.brief(self.cfg, ISSUE, pathlib.Path("/w"), None, "", True)
        self.assertIn("**Never rewrite a commit.**", text)
        self.assertIn("never `git commit --amend`", text)

    def test_a_closed_decision_that_blocked_the_card_is_in_the_brief_verbatim(self) -> None:
        section = github.decisions_section([github.Decision(820, "Who opens release PRs?",
                                                            "Decision: the lane opens them; a maintainer merges.")])
        text = worker.brief(self.cfg, ISSUE, pathlib.Path("/w"), None, "", True, section)
        self.assertIn("### #820 Who opens release PRs?\n\nDecision: the lane opens them; a maintainer merges.", text)
        self.assertLess(text.index("Decision: the lane"), text.index(ISSUE["body"]))
        self.assertNotIn("Decisions this card waited on", worker.brief(self.cfg, ISSUE, pathlib.Path("/w"), None, "", True))

    def test_108_the_fragment_is_release_notes_and_what_a_reviewer_needs_goes_in_the_report(self) -> None:
        """lunate#1167: the 0.10.0 changelog carried triage, rework history and acceptance status, because the brief
        sent every statement a reviewer needs into `changes/<n>.md`."""
        for pr in (None, 812):
            text = worker.brief(self.cfg, ISSUE, pathlib.Path("/w"), pr, "", True)
            changelog = text[text.index("## The changelog"):text.index("## Tests: run only the named ones")]
            self.assertIn("**The fragment is release notes, nothing else.**", changelog)
            self.assertIn("in 1–3 sentences, under `### Added`, `### Changed` or `### Fixed`", changelog)
            for banned in ("triage", "the rework history", "a response to a review", "an acceptance check's status",
                           "why there is no OpenSpec change", "a Decision reference", "CI history",
                           "anything addressed to the reviewer"):
                self.assertIn(banned, " ".join(changelog[:changelog.index("**Statements a reviewer needs")].split()))
            self.assertIn("**Statements a reviewer needs go into your report, not the fragment.**", changelog)
            self.assertIn("your final report (below) stands in for it", changelog)
            self.assertIn("a\nrework's report states all of it again", changelog)
            self.assertNotIn("commit it in `changes/<n>.md`", text)
            self.assertIn("it needs no OpenSpec change: say why in\nyour final report.", text)
            self.assertIn("say in your report that check <n> needs a measured run", text)
            self.assertIn("except a measured run, which you state in your report and stop", text)
            self.assertNotIn("in this pull request's `changes/<pr>.md`", text)
            self.assertLess(text.index("not the fragment."), text.index(ISSUE["body"]))

    def test_121_the_brief_names_the_development_heading_and_the_breaking_prefix(self) -> None:
        for pr in (None, 812):
            with self.subTest(pr=pr):
                text = worker.brief(self.cfg, ISSUE, pathlib.Path("/w"), pr, "", True)
                changelog = " ".join(text[text.index("## The changelog"):
                                          text.index("## Tests: run only the named ones")].split())
                self.assertIn("An eval, CI or dev-tooling change that is not user-facing goes under "
                              "`### Development`, not `### Added`", changelog)
                self.assertIn("A change that breaks a public type, a setting or an extension API starts its bullet "
                              "with `Breaking:`.", changelog)

    def test_the_brief_carries_the_spec_conflict_rule_and_asks_for_intent_decisions(self) -> None:
        text = worker.brief(self.cfg, ISSUE, pathlib.Path("/w"), None, "", True)
        self.assertIn("is never resolved by hand", text)
        # lunate-lane#123: archive once, in the round expected to be approved; never revert an archive
        self.assertIn("only in the round\nyou expect to be approved, as that round's last commit", text)
        self.assertIn("Never `git revert` an archive commit", text)
        self.assertIn("make the fixes as new commits on top of it", text)
        self.assertNotIn("Revert the archive commit", text)
        self.assertNotIn("then re-archive", text)
        # a spec conflict after the archive stops the worker with NEEDS-PERSON instead
        self.assertIn("After the\narchive, a conflict in `openspec/specs/**` is not yours to resolve", text)
        self.assertIn("NEEDS-PERSON: spec conflict after the\narchive", text)
        self.assertIn("git merge origin/main", text)
        self.assertIn("openspec archive <change> --yes", text)
        self.assertIn("grill-me", text)
        self.assertIn("**Intent decisions**", text)

    def test_failing_checks_go_back_with_their_names_and_log_tails(self) -> None:
        """#8: the failing job's log tail is in the findings; the required roll-up is named too."""
        log = "\n".join(f"2026-11-12T10:00:{i:02d}.0000000Z line {i}" for i in range(100)) + "\nerror CS0103: x"
        with mock.patch.object(github, "pull", return_value=pull(12, 3, checks=RED, runs=RED_RUNS)), \
                mock.patch.object(common, "gh", return_value=log) as gh:
            text = worker.rework_findings(self.cfg, 12)
        self.assertIn("Required checks failing on `h1`: ci-ok.", text)
        self.assertIn("`build-and-test` (failure)", text)
        self.assertIn("error CS0103: x", text)
        self.assertIn("line 99", text)
        self.assertNotIn("line 10\n", text, "only the tail of the log")
        self.assertNotIn("2026-11-12T10:00", text, "timestamps are stripped")
        self.assertEqual(gh.call_args.args[:2], ("api", "repos/lunate-agent/lunate/actions/jobs/4242/logs"))
        self.assertIn("build-and-test` — failure", text)
        self.assertNotIn("ci-ok` — failure", text, "the roll-up is named, its own log is not quoted")

    def test_an_infra_failure_rerun_once_that_failed_again_goes_back_saying_so(self) -> None:
        runs = (github.Run("ci-ok", "CANCELLED", 1, "u", 9), github.Run("verify (macos, 2/4)", "CANCELLED", 2, "u", 9))
        p = pull(12, 3, checks=(("ci-ok", "COMPLETED", "CANCELLED"),), runs=runs)
        with mock.patch.object(github, "pull", return_value=p), mock.patch.object(common, "gh", return_value="log"):
            with self.assertRaises(LaneError):
                worker.rework_findings(self.cfg, 12)  # not rerun yet: nothing to rework, the feeder reruns it
            harness.note_rerun(12, "h1", (9,))
            text = worker.rework_findings(self.cfg, 12)
        self.assertIn("were rerun once on this head, and failed the same way again", text)

    def test_a_log_that_cannot_be_read_is_said_so_in_the_findings(self) -> None:
        with mock.patch.object(github, "pull", return_value=pull(12, 3, checks=RED, runs=RED_RUNS)), \
                mock.patch.object(common, "gh", side_effect=common.GhError("gh api failed (1): HTTP 410")):
            text = worker.rework_findings(self.cfg, 12)
        self.assertIn("(the log could not be read: gh api failed (1): HTTP 410)", text)

    def test_a_real_queue_failure_goes_back_with_the_job_and_its_log_tail(self) -> None:
        """#815's merge_group run 43474822487: verify (macos-latest, 2/4) failed at Verify (bash)."""
        e = github.Ejection("real", "failed_checks", "2026-11-13T18:20:00Z", "w", 43474822487,
                            "verify (macos-latest, 2/4)", 132055913825, ("Verify (bash)",))
        p = pull(815, 3, reviews=[review("APPROVED")], queue_removal="failed_checks", ejection=e)
        with mock.patch.object(github, "pull", return_value=p), \
                mock.patch.object(common, "gh", return_value="2026-11-13T18:01:00.1Z Failed SetupWizardNavigationTests\n") as gh:
            text = worker.rework_findings(self.cfg, 815)
        gh.assert_called_once_with("api", f"repos/{self.cfg.slug}/actions/jobs/132055913825/logs", timeout=120)
        self.assertIn("### The merge queue removed it: `verify (macos-latest, 2/4)` failed", text)
        self.assertIn("merge_group run 43474822487", text)
        self.assertIn("`Verify (bash)`", text)
        self.assertIn("/actions/runs/43474822487/job/132055913825", text)
        self.assertIn("Failed SetupWizardNavigationTests", text)

    def test_a_queue_conflict_goes_back_as_a_conflict(self) -> None:
        e = github.Ejection("conflict", "merge_conflict", "2026-11-13T17:38:36Z", "w")
        p = pull(827, 3, reviews=[review("APPROVED")], queue_removal="merge_conflict", ejection=e, mergeable="CONFLICTING")
        with mock.patch.object(github, "pull", return_value=p):
            text = worker.rework_findings(self.cfg, 827)
        self.assertIn("### The branch conflicts with `main`", text)
        self.assertIn("The merge queue removed it for this conflict.", text)

    def test_an_infra_ejection_is_not_a_rework(self) -> None:
        e = github.Ejection("infra", "failed_checks", "2026-11-13T18:11:07Z", "w", 43474820240)
        p = pull(824, 3, reviews=[review("APPROVED")], queue_removal="failed_checks", ejection=e)
        with mock.patch.object(github, "pull", return_value=p), self.assertRaises(LaneError):
            worker.rework_findings(self.cfg, 824)

    def test_the_brief_counts_every_touched_specs_requirements_and_scenarios_as_acceptance(self) -> None:
        """lunate#999 took three rework rounds: openspec/specs/agent-sessions/spec.md was stricter than the card."""
        text = worker.brief(self.cfg, ISSUE, pathlib.Path("/w"), 12, "", False)
        self.assertIn("**The specs are acceptance too.** Every requirement and scenario of each spec your change "
                      "touches", text)
        self.assertIn("Where a spec is stricter than the card, the spec wins — the spec as amended by this "
                      "change's own deltas", text)
        self.assertIn("`### Requirement:` and `#### Scenario:`", text)
        self.assertIn("under **Spec scenarios**, each touched spec", text)

    def test_a_card_decision_against_a_current_spec_goes_through_a_delta_not_dropped(self) -> None:
        """'The spec wins' must not turn a card's decision back: a decision that contradicts the current spec is the
        change's own delta to that spec."""
        text = " ".join(worker.brief(self.cfg, ISSUE, pathlib.Path("/w"), 12, "", False).split())
        self.assertIn("a card decision that contradicts a current spec is carried out through a spec delta in this "
                      "change, never dropped because the old spec is stricter.", text)

    def test_the_rework_brief_says_merge_never_rebase_never_force(self) -> None:
        text = worker.brief(self.cfg, ISSUE, pathlib.Path("/w"), 12, "### Checks are failing", True)
        self.assertIn("`git merge origin/main`", text)
        self.assertIn("Never `git rebase`", text)
        self.assertIn("without force", text)
        self.assertIn("run the named tests again", text)

    def test_a_rework_names_its_pull_request_fragment_and_findings(self) -> None:
        text = worker.brief(self.cfg, ISSUE, pathlib.Path("/w"), 12, "1. not met — x.cs:3", True)
        self.assertIn("It is #12.", text)
        self.assertIn("`changes/12.md`", text)
        self.assertIn("This is a rework", text)
        self.assertIn("1. not met — x.cs:3", text)

    def test_no_fragment_is_asked_for_before_the_convention_exists(self) -> None:
        text = worker.brief(self.cfg, ISSUE, pathlib.Path("/w"), None, "", False)
        self.assertIn("not on main yet", text)
        self.assertNotIn("changes/<the pull request number>.md", text)

    def test_rework_needs_a_request_for_changes_on_the_current_head(self) -> None:
        with mock.patch.object(github, "pull", return_value=pull(12, 3, head="h2",
                                                                 reviews=[review("CHANGES_REQUESTED", commit="h1")])):
            with self.assertRaises(LaneError):
                worker.rework_findings(self.cfg, 12)
        with mock.patch.object(github, "pull", return_value=pull(12, 3, reviews=[review("CHANGES_REQUESTED", body="b")])):
            self.assertEqual(worker.rework_findings(self.cfg, 12), "### The reviewer requested changes\n\nb")
        with mock.patch.object(github, "pull", return_value=pull(12, 3, state="MERGED")):
            with self.assertRaises(LaneError):
                worker.rework_findings(self.cfg, 12)


class DriveCase(RepoCase):
    """The fixture of a whole run: the session, the dispatch and the comments replaced."""

    def setUp(self) -> None:
        super().setUp()
        self.dispatched = []
        self.comments = []
        self.patches = [
            mock.patch.object(dispatch_card, "card", return_value=dict(ISSUE)),
            mock.patch.object(dispatch_card, "dispatch", side_effect=self.dispatch),
            mock.patch.object(open_pr, "comment", side_effect=lambda n, body: self.comments.append((n, body))),
            mock.patch.object(harness, "read_credential", return_value="model-credential-value-1234"),
            mock.patch.object(open_pr, "return_to_draft", side_effect=lambda branch, pr: self.drafted.append(pr)),
            mock.patch.object(open_pr, "_worker_token", side_effect=AssertionError("no live token in tests")),
            mock.patch.object(github, "required_checks", return_value=REQUIRED),
            # after the ones tests stop by position (5, 4, 1: the token, return_to_draft, the dispatch)
            mock.patch.object(github, "decisions_for", return_value=[]),
            mock.patch.object(github, "open_blockers", return_value=()),
        ]
        self.drafted = []
        for patch in self.patches:
            patch.start()

    def tearDown(self) -> None:
        for patch in reversed(self.patches):
            patch.stop()
        super().tearDown()

    def dispatch(self, repo, number, arm=True, known=()):
        self.dispatched.append(arm)
        return {"number": 77, "url": "u", "author": "lunate-worker[bot]", "reused": False,
                "auto_merge": "armed" if arm else "not armed"}

    def fake_session(self, *, commit=True, dirty=False, rc=0, stalled=False, text="done: 1. met — a.cs:1",
                     fragment=None):
        def run(cfg, *, worktree, log_path, extra_env, on_tick, **_):
            if commit:
                git(worktree, "config", "user.email", "w@example.invalid")
                git(worktree, "config", "user.name", "w")
                self.runs = getattr(self, "runs", 0) + 1
                (worktree / "fix.cs").write_text(f"fixed {self.runs}\n")
                git(worktree, "add", "fix.cs")
                if fragment:
                    (worktree / fragment).parent.mkdir(exist_ok=True)
                    (worktree / fragment).write_text("### Added\n\n- x (#77).\n")
                    git(worktree, "add", fragment)
                git(worktree, "commit", "-q", "-m", "fix")
                on_tick()
                seen = pathlib.Path(extra_env["LANE_PR_FILE"])
                self.pr_seen = seen.read_text() if seen.exists() else ""
            if dirty:
                (worktree / "left.txt").write_text("x\n")
            log_path.write_text('{"type":"message_end","message":{"content":[{"type":"text","text":"%s"}]}}\n' % text)
            return harness.Outcome(rc, stalled, 60, False)

        return mock.patch.object(harness, "run_session", side_effect=run)



class DriveTests(DriveCase):
    """A whole run: the session commits, the PR opens unarmed at the first commit, then is armed at the end."""

    def test_a_clean_run_opens_early_unarmed_then_arms_and_reports(self) -> None:
        with self.fake_session():
            self.assertEqual(worker.drive(self.cfg, 3, None), 0)
        self.assertEqual(self.pr_seen, "77")
        self.assertEqual(self.dispatched, [False, True])
        number, body = self.comments[0]
        self.assertEqual(number, 77)
        self.assertIn("done: 1. met — a.cs:1", body)
        self.assertNotIn("Incomplete", body)

    def test_a_clean_run_on_a_card_that_waits_on_an_open_issue_is_left_unarmed(self) -> None:
        with self.fake_session(), mock.patch.object(github, "open_blockers", return_value=(749,)):
            self.assertEqual(worker.drive(self.cfg, 3, None), 0)
        self.assertEqual(self.dispatched, [False, False])
        self.assertIn("card #3 waits on #749 — the pull request is left unarmed",
                      (self.cfg.state / "logs" / "worker-3.log").read_text())

    def test_a_clean_run_that_adds_a_fragment_while_a_release_holds_them_is_left_unarmed(self) -> None:
        """lunate#1014: armed at the finish, auto-merge queued it on approval while 0.6.0's fix #1012 was open."""
        with self.fake_session(fragment="changes/77.md"), \
                mock.patch.object(release, "holding_fragments", return_value="release 0.6.0's fix #1012 is open"):
            self.assertEqual(worker.drive(self.cfg, 3, None), 0)
        self.assertEqual(self.dispatched, [False, False])
        self.assertIn("the branch adds changes/77.md while release 0.6.0's fix #1012 is open — the pull request is "
                      "left unarmed", (self.cfg.state / "logs" / "worker-3.log").read_text())

    def test_a_fragment_with_no_hold_is_armed_and_no_fragment_reads_no_hold(self) -> None:
        with self.fake_session(fragment="changes/77.md"), \
                mock.patch.object(release, "holding_fragments", return_value=None):
            self.assertEqual(worker.drive(self.cfg, 3, None), 0)
        self.assertEqual(self.dispatched, [False, True])

    def test_a_run_with_no_fragment_never_reads_the_hold(self) -> None:
        with self.fake_session(), \
                mock.patch.object(release, "holding_fragments", side_effect=AssertionError("no fragment, no read")):
            self.assertEqual(worker.drive(self.cfg, 3, None), 0)
        self.assertEqual(self.dispatched, [False, True])

    def test_a_run_with_no_commits_opens_nothing(self) -> None:
        with self.fake_session(commit=False):
            self.assertEqual(worker.drive(self.cfg, 3, None), 1)
        self.assertEqual(self.dispatched, [])
        self.assertEqual(self.comments, [])

    def test_a_dirty_or_failed_run_is_pushed_unarmed_with_the_reasons(self) -> None:
        with self.fake_session(dirty=True, rc=2):
            self.assertEqual(worker.drive(self.cfg, 3, None), 1)
        self.assertEqual(self.dispatched, [False, False])
        body = self.comments[0][1]
        self.assertIn("auto-merge is not armed", body)
        self.assertIn("exited with 2", body)
        self.assertIn("uncommitted changes", body)

    def test_a_stalled_run_is_not_armed(self) -> None:
        with self.fake_session(stalled=True):
            self.assertEqual(worker.drive(self.cfg, 3, None), 1)
        self.assertEqual(self.dispatched[-1], False)
        self.assertIn("stalled", self.comments[0][1])

    def test_a_stopped_session_posts_the_lanes_summary_not_its_raw_tail(self) -> None:
        # the #884 shape: stopped mid-work, its last output a Python traceback, changes left uncommitted
        tail = "Traceback (most recent call last): FileNotFoundError: No such file or directory: 'testdata/x.txt'"
        with self.fake_session(stalled=True, dirty=True, text=tail):
            self.assertEqual(worker.drive(self.cfg, 3, None), 1)
        body = self.comments[-1][1]
        self.assertNotIn("Traceback", body)
        self.assertNotIn("FileNotFoundError", body)
        self.assertIn("**Stopped by the lane** after 60s: it stalled or passed its time cap.", body)
        self.assertIn("- Uncommitted changes: 1 path(s), kept in the card's worktree", body)
        last = git(self.cfg.state / "worktrees" / "issue-3", "log", "-1", "--format=%h %s").strip()
        self.assertIn(f"- Last commit: `{last}`", body)
        self.assertIn("auto-merge is not armed", body)
        log = (self.cfg.state / "logs" / "worker-3.log").read_text()
        self.assertIn("its last output, not posted", log)
        self.assertIn(tail, log)

    def test_a_stopped_session_names_its_stop_reason_and_a_clean_worktree(self) -> None:
        def run(cfg, *, worktree, log_path, **_):
            git(worktree, "config", "user.email", "w@example.invalid")
            git(worktree, "config", "user.name", "w")
            (worktree / "fix.cs").write_text("fixed\n")
            git(worktree, "add", "fix.cs")
            git(worktree, "commit", "-q", "-m", "half done")
            log_path.write_text('{"type":"message_end","message":{"content":[{"type":"text","text":"ls -la"}]}}\n')
            return harness.Outcome(None, True, 2400, False, stop_reason="it passed its time cap of 2400s")

        with mock.patch.object(harness, "run_session", side_effect=run):
            self.assertEqual(worker.drive(self.cfg, 3, None), 1)
        body = self.comments[-1][1]
        self.assertIn("the lane stopped the session after 2400s: it passed its time cap of 2400s", body)
        self.assertIn("- Uncommitted changes: none", body)
        self.assertIn("half done`", body)
        self.assertNotIn("ls -la", body)

    def test_a_stopped_sessions_tail_never_parks_it_for_a_person(self) -> None:
        with self.fake_session(stalled=True, text="NEEDS-PERSON: cat says so"):
            worker.drive(self.cfg, 3, None)
        self.assertNotIn("needs a person", self.comments[-1][1])

    def test_a_failed_early_open_does_not_stop_the_session_and_the_end_tries_again(self) -> None:
        """The real exception types dispatch raises: none of them may escape on_tick and kill the session."""
        for error in (open_pr.OpenPrError("GitHub refused POST /pulls (502)"),
                      dispatch_card.CardError("issue #3 is CLOSED, not open"),
                      identity.IdentityError("the token exchange was refused (401)")):
            with self.subTest(error=type(error).__name__):
                calls = []
                self.dispatched.clear()
                self.comments.clear()

                def flaky(repo, number, arm=True, known=(), error=error):
                    calls.append(arm)
                    if len(calls) == 1:
                        raise error
                    return self.dispatch(repo, number, arm)

                dispatch_card.dispatch.side_effect = flaky
                with self.fake_session():
                    self.assertEqual(worker.drive(self.cfg, 3, None), 0)
                self.assertEqual(calls, [False, True])
                self.assertEqual(self.pr_seen, "")
                self.assertIn(f"could not open the pull request at the first commit — {error}",
                              (self.cfg.state / "logs" / "worker-3.log").read_text())
                (self.cfg.state / "logs" / "worker-3.log").unlink()

    def test_a_failure_while_finishing_reaches_the_worker_log_not_a_traceback(self) -> None:
        open_pr.comment.side_effect = open_pr.OpenPrError("GitHub refused POST /issues/77/comments (502)")
        with self.fake_session(), mock.patch.object(sys, "argv", ["worker.py", "--issue", "3"]), \
                mock.patch.object(harness, "live_pid", return_value=None):
            self.assertEqual(worker.main(), 1)
        log = (self.cfg.state / "logs" / "worker-3.log").read_text()
        self.assertIn("FAILED — GitHub refused POST /issues/77/comments (502)", log)
        self.assertFalse((self.cfg.state / "workers" / "3.json").exists())

    def test_an_unclean_rework_on_an_armed_pull_request_leaves_it_disarmed(self) -> None:
        """Through the real dispatch and open_pr: only GitHub (a stateful fake) and the push are replaced. The
        rework returns the ready, armed pull request to draft before the session (#5), and it stays one."""
        armed, draft = {"N77": True}, {"N77": False}
        pushed = []

        def graphql(token, query, variables, what):
            node = variables["id"]
            if "disablePullRequestAutoMerge" in query:
                armed[node] = False
                return {}
            if "convertPullRequestToDraft" in query:
                draft[node] = True
                return {}
            if "enablePullRequestAutoMerge" in query or "markPullRequestReadyForReview" in query:
                raise AssertionError("an unclean rework must never be made ready or armed")
            return {"node": {"number": 77, "isDraft": draft[node],
                             "autoMergeRequest": {"enabledAt": "t"} if armed[node] else None}}

        def api(token, method, path, payload=None):
            if method == "GET":
                return [{"number": 77, "html_url": "u", "user": {"login": open_pr.WORKER_LOGIN}, "node_id": "N77"}]
            raise AssertionError(f"unexpected {method} {path}")

        for index in (5, 4, 1):  # the real dispatch, return_to_draft and token path from here on
            self.patches[index].stop()
            del self.patches[index]
        sha = self.push_branch("wt/issue-3", "first.cs")
        with self.fake_session(stalled=True), \
                mock.patch.object(open_pr, "_graphql", side_effect=graphql), \
                mock.patch.object(open_pr, "_api", side_effect=api), \
                mock.patch.object(open_pr, "_worker_token", return_value="t"), \
                mock.patch.object(open_pr, "push", side_effect=lambda repo, branch, token:
                                  pushed.append((armed["N77"], draft["N77"]))), \
                mock.patch.object(github, "pull", return_value=pull(77, 3, head=sha,
                                                                    reviews=[review("CHANGES_REQUESTED", commit=sha)])):
            self.assertEqual(worker.drive(self.cfg, 3, 77), 1)
        self.assertFalse(armed["N77"])
        self.assertTrue(draft["N77"])
        self.assertEqual(pushed, [(False, True)], "the push happened only after it was a draft with auto-merge off")
        self.assertIn("auto-merge is not armed", self.comments[0][1])
        self.assertIn("auto-merge not armed", (self.cfg.state / "logs" / "worker-3.log").read_text())

    def test_a_token_in_the_final_message_is_redacted_and_the_rest_posted(self) -> None:
        token = "ghs_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4"
        for text, kind in ((f"done, and here is {token}", "GitHub token"),
                           ("my key is model-credential-value-1234", "configured credential")):
            with self.subTest(kind=kind):
                self.comments.clear()
                with self.fake_session(text=text):
                    worker.drive(self.cfg, 3, None)
                body = self.comments[0][1]
                self.assertIn(f"[redacted: {kind}]", body)
                self.assertNotIn(token, body)
                self.assertNotIn("model-credential-value-1234", body)
                log = (self.cfg.state / "logs" / "worker-3.log").read_text()
                self.assertIn(f"shaped like a {kind} — redacted before posting", log)
                self.assertNotIn(token, log)

    def test_a_report_quoting_a_ci_log_line_with_a_key_keeps_everything_but_the_key(self) -> None:
        """E: the report quotes the failing CI line; only the key-shaped span goes, the evidence stays."""
        key = "sk-proj-" + "Q7mZ2xK9pL4vR8tW1nB6"
        line = f"2026-11-12T22:50:01.1234567Z ##[error]ProviderTests.Rejects_bad_key: Authorization: Bearer {key} (401)"
        text = ("1. met — src/Provider.cs:42.\\n2. not met: CI fails on a test I did not touch:\\n    " + line
                + "\\nTests: 14 passed.")
        with self.fake_session(text=text):
            worker.drive(self.cfg, 3, None)
        body = self.comments[0][1]
        self.assertNotIn(key, body)
        self.assertNotIn(key[3:], body)
        self.assertIn("##[error]ProviderTests.Rejects_bad_key: Authorization: Bearer [redacted: API key] (401)", body)
        self.assertIn("1. met — src/Provider.cs:42.", body)
        self.assertIn("Tests: 14 passed.", body)
        self.assertNotIn("Output withheld", body)
        log = (self.cfg.state / "logs" / "worker-3.log").read_text()
        self.assertIn("shaped like a API key — redacted before posting", log)
        self.assertNotIn(key, log)
        self.assertIn(key, self.session_log_text(), "the full message stays in the local session log")

    def session_log_text(self) -> str:
        return "".join(p.read_text() for p in (self.cfg.state / "sessions").glob("issue-3-*.jsonl"))

    def test_a_committed_secret_is_never_pushed_and_parks_the_card_naming_only_its_kind(self) -> None:
        """#12, through the real dispatch and open_pr: the scan stops both the early open and the finish."""
        token = "ghp_" + "K4m" * 10
        self.patches[1].stop()
        del self.patches[1]
        pushed = []

        def run(cfg, *, worktree, log_path, on_tick, **_):
            git(worktree, "config", "user.email", "w@example.invalid")
            git(worktree, "config", "user.name", "w")
            (worktree / "Secrets.cs").write_text(f'const string T = "{token}";\n')
            git(worktree, "add", "Secrets.cs")
            git(worktree, "commit", "-q", "-m", "oops")
            on_tick()
            log_path.write_text("")
            return harness.Outcome(0, False, 60, False)

        with mock.patch.object(harness, "run_session", side_effect=run), \
                mock.patch.object(open_pr, "push", side_effect=lambda *a, **k: pushed.append(a)):
            self.assertEqual(worker.drive(self.cfg, 3, None), 1)
        self.assertEqual(pushed, [])
        self.assertEqual(harness.parked_details(), {3: "secret"})
        self.assertEqual(len(self.comments), 1)
        target, body = self.comments[0]
        self.assertEqual(target, 3)
        # #798's park said only "the diff's added lines": now the file and line, never the value
        self.assertIn("shaped like a GitHub token in the diff's added lines at `Secrets.cs:1`", body)
        self.assertIn("the worktree is kept until the card is unparked", body)
        log = (self.cfg.state / "logs" / "worker-3.log").read_text()
        self.assertIn("secret scan: the diff's added lines at `Secrets.cs:1` holds something shaped like a GitHub "
                      "token", log)
        for text in (body, log):
            self.assertNotIn(token, text)
            self.assertNotIn(token[4:], text)

    def test_three_runs_without_a_new_commit_park_the_card_once_and_say_so_on_the_issue(self) -> None:
        for run in range(1, 5):
            harness.note_attempt(3)  # what the feeder does at each launch
            with self.fake_session(commit=False):
                self.assertEqual(worker.drive(self.cfg, 3, None), 1)
            self.assertEqual(harness.parked_cards(), frozenset({3}) if run >= 3 else frozenset())
        self.assertEqual(len(self.comments), 1, "one parking comment, not one per idle run")
        target, body = self.comments[0]
        self.assertEqual(target, 3, "no pull request exists, so the issue gets the comment")
        self.assertIn("card #3 is parked", body)
        self.assertIn("scripts/lane.py unpark 3", body)
        self.assertIn("parked after 3 idle runs", (self.cfg.state / "logs" / "worker-3.log").read_text())

    def test_a_rework_returns_its_pull_request_to_draft_before_the_session(self) -> None:
        sha = self.push_branch("wt/issue-3", "first.cs")
        order = []
        open_pr.return_to_draft.side_effect = lambda branch, pr: order.append(("draft", branch, pr))
        with mock.patch.object(github, "pull", return_value=pull(77, 3, head=sha,
                                                                 reviews=[review("CHANGES_REQUESTED", commit=sha)])):
            with self.fake_session() as session:
                session.side_effect, real = None, session.side_effect
                session.side_effect = lambda *a, **k: order.append(("session",)) or real(*a, **k)
                worker.drive(self.cfg, 3, 77)
        self.assertEqual(order[:2], [("draft", "wt/issue-3", 77), ("session",)])
        self.assertEqual(harness.rework_rounds(3, 77), 0, "drive counts nothing: the feeder or main already did")
        self.assertIn("#77 is a draft again", (self.cfg.state / "logs" / "worker-3.log").read_text())

    def test_a_hand_started_rework_whose_worktree_cannot_be_cut_spends_no_round(self) -> None:
        """#1061: counted before anything can fail (review of #17, item 5), and handed back when the launch fails
        before its session starts — an infra failure is no rework round."""
        with mock.patch.object(sys, "argv", ["worker.py", "--issue", "3", "--rework", "77"]), \
                mock.patch.object(harness, "live_pid", return_value=None), \
                mock.patch.object(worker, "prepare_worktree", side_effect=GitError("merge --ff-only failed (128)")):
            self.assertEqual(worker.main(), 1)
        self.assertEqual((harness.rework_rounds(3, 77), harness.idle_runs(3)), (0, 0))
        self.assertEqual(harness.launch_info(), {3: "merge --ff-only failed (128)"})

    def test_1061s_shape_a_foreign_worktree_holding_the_branch_never_spends_the_rework_budget(self) -> None:
        """Real git: another worktree has `wt/issue-1061` checked out, so each rework launch fails in setup. Before,
        three such launches parked the card for "rework rounds used up"; now they spend nothing."""
        self.push_branch("wt/issue-1061", "a.cs")
        foreign = self.state.root / "old-lane-worktrees" / "1061"
        git(self.clone, "worktree", "add", "-q", str(foreign), "wt/issue-1061")
        harness.note_rework(1061, 1070)  # one real round ran earlier
        harness.note_no_ask(1061, 1070)
        for _ in range(harness.REWORK_LIMIT + 1):
            with mock.patch.object(sys, "argv", ["worker.py", "--issue", "1061", "--rework", "1070"]), \
                    mock.patch.object(harness, "live_pid", return_value=None), \
                    mock.patch.object(dispatch_card, "card", return_value={"labels": []}):
                self.assertEqual(worker.main(), 1)
            self.assertEqual(harness.rework_rounds(1061, 1070), 1, "only the round that ran")
        self.assertEqual(harness.idle_runs(1061), 0)
        self.assertTrue(harness.no_ask_on(1061, 1070), "a pending no-ask outlives a launch that never ran")
        self.assertIn("'wt/issue-1061' is already checked out in the worktree", harness.launch_info()[1061])
        harness.note_attempt(1061)
        harness.note_launched(1061)  # a session starts: the launch is no longer failing, and its charge stays spent
        self.assertEqual((harness.launch_info(), harness.idle_runs(1061)), ({}, 1))
        self.assertFalse(harness.note_launch_failure(1061, "a failure after the session started"))

    def test_a_rework_that_keeps_adding_nothing_is_parked_on_its_pull_request(self) -> None:
        sha = self.push_branch("wt/issue-3", "first.cs")
        with mock.patch.object(github, "pull", return_value=pull(77, 3, head=sha,
                                                                 reviews=[review("CHANGES_REQUESTED", commit=sha)])):
            for _ in range(3):
                harness.note_attempt(3)
                with self.fake_session(commit=False):
                    worker.drive(self.cfg, 3, 77)
        parking = [c for c in self.comments if "is parked" in c[1]]
        self.assertEqual([c[0] for c in parking], [77])

    def test_a_new_commit_resets_the_idle_count(self) -> None:
        for commit in (False, False, True, False, False):
            harness.note_attempt(3)
            with self.fake_session(commit=commit):
                worker.drive(self.cfg, 3, None)
        self.assertEqual((harness.parked_cards(), harness.idle_runs(3)), (frozenset(), 2))
        harness.note_attempt(3)
        self.assertEqual(harness.note_run(3, False), (3, True))

    def test_a_hand_started_new_card_whose_worktree_cannot_be_cut_is_no_idle_run(self) -> None:
        with mock.patch.object(sys, "argv", ["worker.py", "--issue", "3"]), \
                mock.patch.object(harness, "live_pid", return_value=None), \
                mock.patch.object(worker, "prepare_worktree", side_effect=GitError("worktree add failed (128)")):
            self.assertEqual(worker.main(), 1)
        self.assertEqual((harness.idle_runs(3), harness.died_info()), (0, {}))
        self.assertEqual(harness.launch_info(), {3: "worktree add failed (128)"})

    def test_the_session_group_is_recorded_for_clean_up(self) -> None:
        harness.record_worker(3, os.getpid(), frozenset(), None)

        def run(cfg, *, on_start, log_path, **_):
            on_start(4242, "issue-3-20261112-120000-1")
            log_path.write_text("")
            return harness.Outcome(0, False, 1, False)

        with mock.patch.object(harness, "run_session", side_effect=run):
            worker.drive(self.cfg, 3, None)
        record = json.loads((self.cfg.state / "workers" / "3.json").read_text())
        self.assertEqual((record["session_pgid"], record["session_id"]), (4242, "issue-3-20261112-120000-1"))

    def test_a_closed_issue_is_never_worked(self) -> None:
        dispatch_card.card.side_effect = dispatch_card.CardError("issue #3 is CLOSED, not open")
        with self.fake_session() as session:
            with self.assertRaises(dispatch_card.CardError):
                worker.drive(self.cfg, 3, None)
        session.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class OrphanBriefTests(unittest.TestCase):
    """A: the brief of an orphaned draft says what its last run reported, and lets a complete branch finish
    without a new commit."""

    setUp, tearDown = BriefTests.setUp, BriefTests.tearDown

    REPORT = ("**Worker session** on `m` at `3d35f9855`, 24 min.\n**Incomplete — the pull request stays a draft and "
              "auto-merge is not armed:** the session made no new commit.\n\nAll checks met.")

    def test_816s_brief_names_the_last_runs_reason_and_resumes(self) -> None:
        p = pull(816, 780, head="3d35f9855", draft=True, checks=RED)
        with mock.patch.object(github, "pull", return_value=p), \
                mock.patch.object(github, "worker_report", return_value=self.REPORT):
            text, resume = worker.rework_brief(self.cfg, 816)
        self.assertTrue(resume)
        self.assertIn("### The last run did not finish", text)
        self.assertIn("> **Incomplete — the pull request stays a draft and auto-merge is not armed:** the session "
                      "made no new commit.", text)
        self.assertIn("no new commit is needed then", text)
        self.assertNotIn("Checks are failing", text, "a draft's deliberate ci-ok failure is not a finding")

    def test_a_draft_with_a_request_for_changes_is_not_a_resume(self) -> None:
        p = pull(816, 780, draft=True, reviews=[review("CHANGES_REQUESTED", body="fix x.cs:3")])
        with mock.patch.object(github, "pull", return_value=p), \
                mock.patch.object(github, "worker_report", return_value=""):
            text, resume = worker.rework_brief(self.cfg, 816)
        self.assertFalse(resume)
        self.assertIn("fix x.cs:3", text)
        self.assertIn("(no reason on record", text)


class OrphanDriveTests(DriveCase):
    def test_a_resume_that_finds_the_work_complete_is_marked_ready_without_a_commit(self) -> None:
        sha = self.push_branch("wt/issue-3", "first.cs")
        with mock.patch.object(github, "pull", return_value=pull(77, 3, head=sha, draft=True)), \
                mock.patch.object(github, "worker_report", return_value=""):
            harness.note_attempt(3)
            with self.fake_session(commit=False, text="verified: 1. met — a.cs:1"):
                self.assertEqual(worker.drive(self.cfg, 3, 77), 0)
        self.assertEqual(self.dispatched, [True], "clean with no new commit: pushed, marked ready and armed")
        self.assertNotIn("Incomplete", self.comments[0][1])
        self.assertEqual(harness.idle_runs(3), 1, "it still counts as an idle run toward the cap")

    def test_a_rework_with_changes_requested_still_needs_a_commit(self) -> None:
        sha = self.push_branch("wt/issue-3", "first.cs")
        with mock.patch.object(github, "pull", return_value=pull(77, 3, head=sha, draft=True,
                                                                 reviews=[review("CHANGES_REQUESTED", commit=sha)])), \
                mock.patch.object(github, "worker_report", return_value=""):
            with self.fake_session(commit=False):
                self.assertEqual(worker.drive(self.cfg, 3, 77), 1)
        self.assertEqual(self.dispatched, [False])
        self.assertIn("the session made no new commit", self.comments[0][1])


class DecisionNoChangeDriveTests(DriveCase):
    """lunate-lane#104, from lunate#1145 / PR #1151: a rework whose only reason is a Decision newer than the head
    commit leaves the pull request ready, and may end with `NO-CHANGE-REQUIRED: <why>` and no commit. The lane
    posts that, citing the Decision, requests a re-review (the bot's standing review on the head is dismissed) and
    hands back the run's fix round and idle run: no rework round, never a draft, nothing pushed."""

    DECISION = "Decision (maintainer): per ADR-0048 the overlay merges disabled; acceptance check 4 moves on."
    WHY = "the Decision only moves acceptance check 4 to Maintainer steps; checks 1-3 are met at this head"

    def setUp(self) -> None:
        super().setUp()
        self.dismissed = []
        for patch in (mock.patch.object(github, "newer_decision", return_value=self.DECISION),
                      mock.patch.object(github, "worker_report", return_value=""),
                      mock.patch.object(open_pr, "disarm"),
                      mock.patch.object(identity, "installation_token", return_value="reviewer-token"),
                      mock.patch.object(worker.review, "dismiss_standing",
                                        side_effect=lambda cfg, n, head, token, message: self.dismissed.append(
                                            (n, head, message)) or [6312718895])):
            patch.start()
            self.addCleanup(patch.stop)

    def launch(self, sha, *reviews, **over):
        """As the feeder launches a Decision rework: an idle run and a fix charged, then the pull request read."""
        harness.note_attempt(3)
        harness.note_rework(3, 77, review=False)
        return mock.patch.object(github, "pull", return_value=pull(77, 3, head=sha, node_id="PR_77", reviews=reviews,
                                                                   committed="2026-12-12T11:29:33Z", **over))

    def test_no_change_required_is_posted_and_re_reviewed_and_is_no_rework_round(self) -> None:
        sha = self.push_branch("wt/issue-3", "first.cs")
        with self.launch(sha), self.fake_session(commit=False, text="checked.\\nNO-CHANGE-REQUIRED: " + self.WHY):
            self.assertEqual(worker.drive(self.cfg, 3, 77), 0)
        self.assertEqual(self.drafted, [], "never made a draft")
        open_pr.disarm.assert_called_once_with(77, "PR_77")
        self.assertEqual(self.dispatched, [], "nothing pushed, not re-armed")
        (number, body), = self.comments
        self.assertEqual(number, 77)
        self.assertIn(github.NO_CHANGE, body)
        self.assertIn("> " + self.DECISION, body)
        self.assertIn(self.WHY, body)
        self.assertEqual(self.dismissed, [(77, sha, f"Re-review requested: the worker answered the Decision with no "
                                                     f"code change at {sha[:8]}")])
        self.assertEqual((harness.idle_runs(3), harness.fix_rounds(3, 77), harness.rework_rounds(3, 77)), (0, 0, 0))
        log = (self.cfg.state / "logs" / "worker-3.log").read_text()
        self.assertIn(f"#77 stays ready, auto-merge off: a Decision newer than {sha[:8]} is the only reason", log)
        self.assertIn("no code change required for its Decision — posted, re-review requested (dismissed 6312718895); "
                      "not a rework round, the pull request stays ready", log)

    def test_the_brief_offers_the_no_change_ending_only_for_a_decision_alone(self) -> None:
        sha = self.push_branch("wt/issue-3", "first.cs")
        seen = []
        with self.launch(sha), self.fake_session(commit=False, text="NO-CHANGE-REQUIRED: " + self.WHY), \
                mock.patch.object(worker, "brief", side_effect=lambda cfg, issue, wt, pr, findings, *a: seen.append(
                    findings) or "brief"):
            worker.drive(self.cfg, 3, 77)
        self.assertIn("### If the Decision asks for no change to this branch", seen[0])
        self.assertIn("`NO-CHANGE-REQUIRED: <why, quoting the Decision>`", seen[0])

    def test_a_decision_rework_that_commits_is_an_ordinary_fix_and_stays_ready(self) -> None:
        sha = self.push_branch("wt/issue-3", "first.cs")
        with self.launch(sha), self.fake_session(commit=True):
            self.assertEqual(worker.drive(self.cfg, 3, 77), 0)
        self.assertEqual((self.drafted, self.dispatched, self.dismissed), ([], [True], []))
        self.assertEqual(harness.fix_rounds(3, 77), 1, "a real change is a fix rework, as before")

    def test_with_a_request_for_changes_too_it_is_a_draft_and_the_line_is_not_enough(self) -> None:
        sha = self.push_branch("wt/issue-3", "first.cs")
        with self.launch(sha, review("CHANGES_REQUESTED", commit=sha)), \
                self.fake_session(commit=False, text="NO-CHANGE-REQUIRED: " + self.WHY):
            self.assertEqual(worker.drive(self.cfg, 3, 77), 1)
        self.assertEqual(self.drafted, [77])
        self.assertEqual(self.dismissed, [])
        self.assertNotIn(github.NO_CHANGE, self.comments[0][1])
        self.assertIn("the session made no new commit", self.comments[0][1])
        self.assertEqual(harness.idle_runs(3), 1)

    def test_a_head_that_moved_during_the_run_gets_the_ordinary_finish(self) -> None:
        sha = self.push_branch("wt/issue-3", "first.cs")
        started = []
        before = pull(77, 3, head=sha, node_id="PR_77", committed="2026-12-12T11:29:33Z")
        after = pull(77, 3, head="f" * 40, node_id="PR_77", committed="2026-12-12T11:29:33Z")
        harness.note_attempt(3)
        harness.note_rework(3, 77, review=False)
        launched = harness.note_launched
        with mock.patch.object(github, "pull", side_effect=lambda cfg, n: after if started else before), \
                mock.patch.object(harness, "note_launched", side_effect=lambda n: started.append(n) or launched(n)), \
                self.fake_session(commit=False, text="NO-CHANGE-REQUIRED: " + self.WHY):
            worker.drive(self.cfg, 3, 77)
        self.assertEqual(self.dismissed, [])
        self.assertIn("NO-CHANGE-REQUIRED not posted", (self.cfg.state / "logs" / "worker-3.log").read_text())


class ReadyRunDriveTests(DriveCase):
    def test_ci_never_running_it_as_ready_parks_the_card_by_name_and_still_posts_the_report(self) -> None:
        reason = "#77: the ready CI run on 3d35f9855 was cancelled again after one draft/ready toggle (run(s) 9)"

        def dispatch(repo, number, arm=True, known=()):
            self.dispatched.append(arm)
            if arm:
                raise open_pr.ReadyRunError(77, reason)
            return {"number": 77, "auto_merge": "not armed"}

        dispatch_card.dispatch.side_effect = dispatch
        with self.fake_session():
            self.assertEqual(worker.drive(self.cfg, 3, None), 1)
        self.assertEqual(harness.parked_info(), {3: ("ready", reason)})
        report, parking = self.comments
        self.assertIn(f"**Marked ready, but not armed:** {reason}.", report[1])
        self.assertIn("done: 1. met", report[1])
        self.assertEqual(parking[0], 77)
        self.assertIn("convert it to a draft and mark it ready again", parking[1])


class PushFailureDriveTests(DriveCase):
    """#1087: the push of a branch the worker had committed to kept failing ("src refspec ... does not match any").
    Three runs died on it, three more found the work done, made no new commit and were counted idle: parked as idle
    after nine failed pushes. A failed push of the worker's commits is an infra failure: never an idle run."""

    REASON = ("the push of wt/issue-3 was refused: error: src refspec refs/heads/wt/issue-3 does not match any\n"
              "error: failed to push some refs to 'https://github.com/lunate-agent/lunate.git'")

    def setUp(self) -> None:
        super().setUp()
        self.push_ok = False

        def dispatch(repo, number, arm=True, known=()):
            self.dispatched.append(arm)
            if not self.push_ok:
                raise open_pr.PushError(self.REASON)
            return {"number": 77, "url": "u", "author": "lunate-worker[bot]", "reused": False,
                    "auto_merge": "armed" if arm else "not armed"}

        dispatch_card.dispatch.side_effect = dispatch

    def run_once(self, commit: bool) -> int:
        harness.note_attempt(3)  # the feeder charges the idle run before it starts the worker
        with self.fake_session(commit=commit):
            return worker.drive(self.cfg, 3, None)

    def log(self) -> str:
        return (self.cfg.state / "logs" / "worker-3.log").read_text()

    def test_a_failed_push_after_new_commits_is_push_failing_not_a_death_or_an_idle_run(self) -> None:
        self.assertEqual(self.run_once(commit=True), 1)
        data = harness.attempts(3)
        self.assertEqual((data["idle_runs"], data["died"], data["parked"]), (0, "", False))
        self.assertEqual(harness.push_info(), {3: "the push of wt/issue-3 was refused: error: src refspec "
                                                  "refs/heads/wt/issue-3 does not match any"})
        self.assertIn("PUSH FAILED (1 in a row, cap: 6) — the commits stay in the worktree; not counted as an idle "
                      "run: push failing: the push of wt/issue-3 was refused", self.log())
        self.assertEqual(self.comments, [], "nothing reached GitHub, so nothing is posted")

    def test_1087s_shape_runs_on_unpushed_commits_are_not_idle_and_six_failed_pushes_park_as_push_failing(self):
        self.assertEqual(self.run_once(commit=True), 1)
        for _ in range(4):  # the work is done: each run makes no new commit, and its push fails again
            self.assertEqual(self.run_once(commit=False), 1)
        data = harness.attempts(3)
        self.assertEqual((data["idle_runs"], data["parked"], data["push_failures"]), (0, False, 5),
                         "four runs past the idle cap of 3, and still not one idle run")
        self.assertIn("no new commit, on 1 commit(s) an earlier push could not deliver — idle run 1 of 3 unless the "
                      "push fails again", self.log())
        self.assertNotIn("idle run 1 of 3\n", self.log())
        self.assertEqual(self.run_once(commit=False), 1)
        first = "the push of wt/issue-3 was refused: error: src refspec refs/heads/wt/issue-3 does not match any"
        self.assertEqual(harness.parked_info(), {3: ("push", first)})
        self.assertEqual(harness.parked_line(harness.parked_info()[3]), f"push failing: {first}")
        self.assertEqual(harness.attempts(3)["idle_runs"], 0)
        self.assertIn(f"parked after 6 push failures in a row — push failing: {first}", self.log())
        (number, body), = self.comments
        self.assertEqual(number, 3, "no pull request was ever opened: the park is said on the issue")
        self.assertIn("6 pushes in a row failed after the worker made its commits — push failing:", body)
        self.assertIn("the commits are in the card's worktree", body)

    def test_the_digest_says_push_failing_while_it_fails_and_lists_it_once_parked(self) -> None:
        def digest_now():
            return digest.compose(self.cfg, [], [], [], REQUIRED,
                                  digest.datetime.datetime.now(digest.datetime.timezone.utc), harness.parked_info(),
                                  died=harness.died_info(), launches=harness.launch_info(),
                                  pushes=harness.push_info())

        self.run_once(commit=True)
        text = digest_now()
        self.assertIn("card #3 — push failing: the push of wt/issue-3 was refused: error: src refspec", text)
        self.assertNotIn("worker died", text)
        for _ in range(harness.PUSH_LIMIT - 1):
            self.run_once(commit=False)
        text = digest_now()
        self.assertIn("#3 — push failing: the push of wt/issue-3 was refused", text)
        self.assertNotIn("card #3 — push failing", text, "listed once, as parked, not as stuck too")

    def test_once_the_push_works_the_unpushed_commits_go_up_and_the_failure_is_cleared(self) -> None:
        self.assertEqual(self.run_once(commit=True), 1)
        self.push_ok = True
        self.assertEqual(self.run_once(commit=False), 1, "a run with no new commit is still incomplete (problems)")
        self.assertEqual(self.dispatched[-1], False, "pushed, as a draft with auto-merge off")
        data = harness.attempts(3)
        self.assertEqual((data["push"], data["push_failures"]), ("", 0))
        self.assertEqual(harness.push_info(), {})
        self.assertEqual(self.comments[0][0], 77, "the report is posted on the pull request the push opened")


class NeedsPersonDriveTests(DriveCase):
    def test_a_worker_that_says_needs_person_is_pushed_unarmed_and_parked_at_once(self) -> None:
        with self.fake_session(text="1. met. 2. not met.\\nNEEDS-PERSON: check 2 needs a maintainer decision on the API"):
            self.assertEqual(worker.drive(self.cfg, 3, None), 1)
        self.assertEqual(self.dispatched, [False, False], "never armed")
        self.assertEqual(harness.parked_info(), {3: ("person", "check 2 needs a maintainer decision on the API")})
        report, parking = self.comments
        self.assertIn("the worker says it needs a person: check 2 needs a maintainer decision", report[1])
        self.assertEqual(parking[0], 77)
        self.assertIn("card #3 is parked", parking[1])

    def test_a_worker_that_denies_needing_a_person_is_not_parked(self) -> None:
        # #1034's rework session: "… no NEEDS-PERSON decision is required." then a last line `NEEDS-PERSON: none.`
        with self.fake_session(text="1. met. 2. met. No NEEDS-PERSON decision is required.\\nNEEDS-PERSON: none."):
            worker.drive(self.cfg, 3, None)
        self.assertEqual(harness.parked_info(), {})
        self.assertNotIn("needs a person", "\n".join(c[1] for c in self.comments))

    def test_789s_needs_person_none_is_sent_back_as_a_rework_round_not_parked(self) -> None:
        """#789 (draft #1043) parked on "needs a person: none.". A NEEDS-PERSON that asks for nothing stops
        nothing: the pull request stays an unarmed draft that says why, and its next rework is a review round."""
        text = "1. met. 2. the maintainer's post-merge measurement.\\n\\nNEEDS-PERSON: none."
        with self.fake_session(text=text):
            self.assertEqual(worker.drive(self.cfg, 3, None), 1)
        self.assertEqual(harness.parked_info(), {})
        self.assertEqual(self.dispatched, [False, False], "never armed: it goes back to a worker")
        self.assertEqual(len(self.comments), 1, "the report only, no parking comment")
        self.assertIn("**Incomplete — the pull request stays a draft", self.comments[0][1])
        self.assertIn("the worker ended on `NEEDS-PERSON: none.`, which asks a person for nothing", self.comments[0][1])
        self.assertTrue(harness.no_ask_on(3, 77))
        self.assertIn("#77 goes back to a worker as a rework round — `NEEDS-PERSON: none.` asks a person for nothing",
                      (self.cfg.state / "logs" / "worker-3.log").read_text())

    def test_a_bare_needs_person_is_sent_back_too(self) -> None:
        with self.fake_session(text="1. met.\\nNEEDS-PERSON:"):
            worker.drive(self.cfg, 3, None)
        self.assertEqual(harness.parked_info(), {})
        self.assertTrue(harness.no_ask_on(3, 77))

    def test_with_no_commits_the_issue_gets_the_reason(self) -> None:
        with self.fake_session(commit=False, text="NEEDS-PERSON: the failure is in src/Other.cs, which the card does not touch"):
            worker.drive(self.cfg, 3, None)
        self.assertEqual([c[0] for c in self.comments], [3])
        self.assertIn("the failure is in src/Other.cs", self.comments[0][1])
        self.assertEqual(harness.parked_cards(), frozenset({3}))

    def test_the_brief_names_the_nuget_cache_and_forbids_searching_the_disk(self) -> None:
        """#1027: three sessions ran `find /` for Microsoft.Extensions.AI.Abstractions — `~/.nuget/packages` is
        empty under the scratch HOME — and each was stopped after 1200 s of silence."""
        text = worker.brief(self.cfg, ISSUE, pathlib.Path("/w"), None, "", True)
        self.assertIn("**The NuGet cache is `$NUGET_PACKAGES`.**", text)
        self.assertIn("`dotnet nuget locals global-packages --list`", text)
        self.assertIn("**Never search from `/` or `$HOME`** — no `find /`, `find ~`", text)
        self.assertIn("Search the repository, `$NUGET_PACKAGES`, or a\n  folder `dotnet nuget locals all --list` names.",
                      text)
        real_home = self.cfg.state / "real-home"
        (real_home / ".nuget" / "packages").mkdir(parents=True)
        env = harness.session_env(self.cfg, common.state_dir("scratch", "issue-3"), real_home=real_home)
        self.assertEqual(env["NUGET_PACKAGES"], str(real_home / ".nuget" / "packages"),
                         "the variable the brief names is the one the session gets")
        self.assertNotEqual(env["HOME"], str(real_home))

    def test_the_brief_tells_the_worker_how_to_stop(self) -> None:
        text = worker.brief(self.cfg, ISSUE, pathlib.Path("/w"), None, "", True)
        self.assertIn("NEEDS-PERSON: <what has to be decided or supplied", text)
        # an acceptance check only a run after the merge can evidence is still the worker's (#1035), never a NEEDS-PERSON
        self.assertNotIn("can only come from a real release", text)
        self.assertIn("never report NEEDS-PERSON for it", text)


class RefRefusedDriveTests(DriveCase):
    """lunate-lane#111: after git's gc packed the checkout's refs (09:11 on 2026-12-13) every worker's commit failed
    in the sandbox; #1155 and #1165 each spent an idle run and parked on a NEEDS-PERSON about the lane's own setup.
    A commit the sandbox refused is a launch failure: no idle run, no park for a person, nothing pushed."""

    LINE = ("fatal: cannot lock ref 'HEAD': unable to create directory for /x/lunate/.git/refs/heads/wt/issue-3")

    def refused_session(self):
        def run(cfg, *, worktree, log_path, **_):
            (worktree / "fix.cs").write_text("fixed\n")  # the work, left uncommitted
            log_path.write_text("\n".join(json.dumps(e) for e in (
                {"type": "tool_execution_end", "toolName": "bash",
                 "result": {"content": [{"type": "text", "text": "OK\n" + self.LINE + "\n"}]}},
                {"type": "message_end", "message": {"content": [{"type": "text", "text":
                    "1. met.\nNEEDS-PERSON: the sandbox forbids creating the parent directory of this branch's ref"}]}},
            )) + "\n")
            return harness.Outcome(0, False, 60, False)

        return mock.patch.object(harness, "run_session", side_effect=run)

    def run_once(self) -> int:
        harness.note_attempt(3)  # the feeder charges the idle run before it starts the worker
        with self.refused_session():
            return worker.drive(self.cfg, 3, None)

    def log(self) -> str:
        return (self.cfg.state / "logs" / "worker-3.log").read_text()

    def test_a_refused_commit_is_a_launch_failure_not_an_idle_run_or_a_park_for_a_person(self) -> None:
        self.assertEqual(self.run_once(), 1)
        data = harness.attempts(3)
        self.assertEqual((data["idle_runs"], data["parked"], data["died"], data["launch_failures"]), (0, False, "", 1))
        self.assertEqual(harness.launch_info(), {3: f"lane: sandbox refused git ref write: {self.LINE}"})
        self.assertEqual(self.dispatched, [], "nothing pushed")
        self.assertEqual(self.comments, [], "nothing posted")
        self.assertIn("LAUNCH FAILED in the session (1 in a row, cap: 6) — not counted as a run or a rework round, "
                      "nothing pushed, the worktree is kept: lane: sandbox refused git ref write: fatal: cannot lock "
                      "ref 'HEAD'", self.log())
        self.assertTrue((self.cfg.state / "worktrees" / "issue-3" / "fix.cs").exists(), "the work is kept")

    def test_the_digest_says_launch_failing_with_the_lanes_reason(self) -> None:
        self.run_once()
        text = digest.compose(self.cfg, [], [], [], REQUIRED,
                              digest.datetime.datetime.now(digest.datetime.timezone.utc), harness.parked_info(),
                              died=harness.died_info(), launches=harness.launch_info(), pushes=harness.push_info())
        self.assertIn("card #3 — launch failing: lane: sandbox refused git ref write", text)
        self.assertNotIn("worker died", text)

    def test_at_the_launch_cap_the_card_parks_as_launch_failing(self) -> None:
        for _ in range(harness.cap("launch")):
            self.run_once()
        reason = f"lane: sandbox refused git ref write: {self.LINE}"
        self.assertEqual(harness.parked_info(), {3: ("launch", reason)})
        self.assertEqual(harness.attempts(3)["idle_runs"], 0)
        (number, body), = self.comments
        self.assertEqual(number, 3)
        self.assertIn("6 launches in a row failed: the sandbox refused the session's commit — launch failing: lane: "
                      "sandbox refused git ref write", body)

    def test_a_session_that_commits_clears_the_launch_failure(self) -> None:
        self.run_once()
        harness.note_attempt(3)
        with self.fake_session():
            self.assertEqual(worker.drive(self.cfg, 3, None), 0)
        self.assertEqual(harness.launch_info(), {})


class RefRefusedReworkTests(DriveCase):
    """lunate-lane#113: #1165's two refused commits were counted as idle runs; a rework's is no rework round
    either. A refused ref write is a launch failure, reported as `sandbox refused git ref write`."""

    LINE = ("fatal: update_ref failed for ref 'HEAD': cannot lock ref 'HEAD': unable to create directory for "
            "/x/lunate/.git/refs/heads/wt/issue-3")

    def test_a_refused_rework_is_no_rework_round_and_no_idle_run(self) -> None:
        worktree = worker.prepare_worktree(self.cfg, 3)
        harness.note_attempt(3)
        harness.note_rework(3, 77)
        before = harness.attempts(3)
        self.assertEqual((before["idle_runs"], before["reworks"]), (1, {"77": 1}), "charged at launch")
        harness.note_launched(3)
        log = self.cfg.state / "s.jsonl"
        log.write_text(json.dumps({"type": "tool_execution_end", "toolName": "bash",
                                   "result": {"content": [{"type": "text", "text": self.LINE + "\n"}]}}) + "\n")
        start = git(worktree, "rev-parse", "HEAD")
        self.assertEqual(worker.finish(self.cfg, 3, worktree, harness.Outcome(0, False, 60, False), start, log,
                                       rework_pr=77, charged=before["charged"], launches=0), 1)
        data = harness.attempts(3)
        self.assertEqual((data["idle_runs"], data["reworks"], data["fixes"], data["launch_failures"], data["died"]),
                         (0, {}, {}, 1, ""))
        (reason,) = harness.launch_info().values()
        self.assertTrue(f"lane: sandbox refused git ref write: {self.LINE}".startswith(reason), reason)
        self.assertEqual((self.dispatched, self.comments), ([], []))


class DetachedHeadTests(DriveCase):
    """lunate-lane#113: #1155's session committed `0f657d00` on a detached HEAD above its branch's `15449c32`, and
    every later launch was refused ("on 'HEAD', not 'wt/issue-1155'"). Work that descends from the branch is
    fast-forwarded onto it from the host, and the worktree re-attached — never parked with the work stranded."""

    def detached_session(self, *, rewind: bool = False):
        def run(cfg, *, worktree, log_path, **_):
            git(worktree, "config", "user.email", "w@example.invalid")
            git(worktree, "config", "user.name", "w")
            if rewind:  # off the branch: a commit on a parent of its tip
                git(worktree, "switch", "-q", "--detach", "HEAD~1")
            else:
                git(worktree, "switch", "-q", "--detach")
            (worktree / "fix.cs").write_text("fixed\n")
            git(worktree, "add", "fix.cs")
            git(worktree, "commit", "-q", "-m", "fix on a detached HEAD")
            log_path.write_text(json.dumps({"type": "message_end", "message": {"content": [
                {"type": "text", "text": "done: 1. met — fix.cs:1"}]}}) + "\n")
            return harness.Outcome(0, False, 60, False)

        return mock.patch.object(harness, "run_session", side_effect=run)

    def log(self) -> str:
        return (self.cfg.state / "logs" / "worker-3.log").read_text()

    def test_commits_on_a_detached_head_that_descend_from_the_branch_are_fast_forwarded_and_pushed(self) -> None:
        worktree = worker.prepare_worktree(self.cfg, 3)
        tip = git(self.clone, "rev-parse", "wt/issue-3")
        harness.note_attempt(3)
        with self.detached_session():
            self.assertEqual(worker.drive(self.cfg, 3, None), 0)
        head = git(worktree, "rev-parse", "HEAD")
        self.assertNotEqual(head, tip)
        self.assertEqual(git(self.clone, "rev-parse", "wt/issue-3"), head, "the branch carries the work")
        self.assertEqual(git(worktree, "rev-parse", "--abbrev-ref", "HEAD"), "wt/issue-3", "re-attached")
        self.assertEqual(git(worktree, "status", "--porcelain"), "")
        self.assertEqual(self.dispatched, [True], "pushed and armed like any clean finish")
        self.assertEqual((harness.attempts(3)["idle_runs"], harness.attempts(3)["parked"]), (0, False))
        self.assertIn(f"wt/issue-3 fast-forwarded from {tip[:9]} and the worktree re-attached", self.log())
        self.assertIn("lane: fast-forward", git(self.clone, "reflog", "-1", "--format=%gs", "wt/issue-3"))

    def test_a_refused_ref_write_with_the_work_on_a_detached_head_keeps_the_work_on_the_branch(self) -> None:
        """#1155 exactly: the commit was refused, the worker detached and committed there."""
        worktree = worker.prepare_worktree(self.cfg, 3)
        line = "fatal: cannot lock ref 'HEAD': unable to create directory for /x/.git/refs/heads/wt/issue-3"

        def run(cfg, *, worktree, log_path, **kw):
            self.detached_session().kwargs["side_effect"](cfg, worktree=worktree, log_path=log_path, **kw)
            log_path.write_text(json.dumps({"type": "tool_execution_end", "toolName": "bash",
                                            "result": {"content": [{"type": "text", "text": line}]}}) + "\n")
            return harness.Outcome(0, False, 60, False)

        harness.note_attempt(3)
        with mock.patch.object(harness, "run_session", side_effect=run):
            self.assertEqual(worker.drive(self.cfg, 3, None), 1)
        self.assertEqual(git(self.clone, "rev-parse", "wt/issue-3"), git(worktree, "rev-parse", "HEAD"))
        self.assertEqual(git(worktree, "rev-parse", "--abbrev-ref", "HEAD"), "wt/issue-3")
        self.assertEqual((harness.attempts(3)["launch_failures"], harness.attempts(3)["parked"]), (1, False))
        self.assertEqual(worker.prepare_worktree(self.cfg, 3), worktree, "the next launch is not refused")

    def test_a_detached_head_that_does_not_descend_is_not_moved(self) -> None:
        worktree = worker.prepare_worktree(self.cfg, 3)
        git(worktree, "config", "user.email", "w@example.invalid")
        git(worktree, "config", "user.name", "w")
        git(worktree, "commit", "-q", "--allow-empty", "-m", "on the branch")
        tip = git(self.clone, "rev-parse", "wt/issue-3")
        harness.note_attempt(3)
        with self.detached_session(rewind=True):
            worker.drive(self.cfg, 3, None)
        self.assertEqual(git(self.clone, "rev-parse", "wt/issue-3"), tip, "fast-forward only")
        self.assertEqual(git(worktree, "rev-parse", "--abbrev-ref", "HEAD"), "HEAD")
        self.assertIn(f"which does not descend from wt/issue-3 at {tip[:9]} — not moved", self.log())

    def test_a_worktree_left_detached_by_an_earlier_session_is_reattached_at_launch(self) -> None:
        worktree = worker.prepare_worktree(self.cfg, 3)
        git(worktree, "config", "user.email", "w@example.invalid")
        git(worktree, "config", "user.name", "w")
        git(worktree, "switch", "-q", "--detach")
        git(worktree, "commit", "-q", "--allow-empty", "-m", "stranded")
        head = git(worktree, "rev-parse", "HEAD")
        self.assertEqual(worker.prepare_worktree(self.cfg, 3), worktree)
        self.assertEqual(git(self.clone, "rev-parse", "wt/issue-3"), head)
        self.assertEqual(git(worktree, "rev-parse", "--abbrev-ref", "HEAD"), "wt/issue-3")

    def test_a_detached_head_off_the_branch_is_still_refused_at_launch(self) -> None:
        worktree = worker.prepare_worktree(self.cfg, 3)
        git(worktree, "config", "user.email", "w@example.invalid")
        git(worktree, "config", "user.name", "w")
        git(worktree, "commit", "-q", "--allow-empty", "-m", "on the branch")
        git(worktree, "switch", "-q", "--detach", "HEAD~1")
        with self.assertRaises(worker.WorktreeError) as caught:
            worker.prepare_worktree(self.cfg, 3)
        self.assertIn("is on 'HEAD', not 'wt/issue-3'", str(caught.exception))


class ReportPathTests(DriveCase):
    """lunate-lane#100: a final message quoting a repository path is posted as it is; a real key beside it is not."""

    def test_a_path_is_posted_and_a_key_beside_it_is_marked(self) -> None:
        path = "eval/swebench/runs/1044-frontier-framed/README.md"
        key = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
        harness.note_attempt(3)
        with self.fake_session(text=f"done: 1. met — see {path}"):
            worker.drive(self.cfg, 3, None)
        (_, body), = self.comments
        self.assertIn(f"see {path}", body)
        self.assertNotIn("[redacted", body)
        self.comments.clear()
        with self.fake_session(text=f"done: 1. met — see {path}; the key was {key}"):
            worker.drive(self.cfg, 3, None)
        (_, body), = self.comments
        self.assertIn(f"see {path}", body)
        self.assertIn("[redacted: opaque key-like string]", body)
        self.assertNotIn(key, body)


class ReleaseBriefTests(unittest.TestCase):
    """D: a release card may edit CHANGELOG.md and needs no fragment; every other card keeps the rule."""

    setUp, tearDown = BriefTests.setUp, BriefTests.tearDown

    def test_a_chore_release_card_may_edit_the_changelog(self) -> None:
        release = {**ISSUE, "title": "chore(release): 0.4.0"}
        text = worker.brief(self.cfg, release, pathlib.Path("/w"), 820, "", True)
        self.assertIn("you may edit `CHANGELOG.md`", text)
        self.assertIn("needs no `changes/<n>.md` fragment", text)
        self.assertNotIn("Never edit `CHANGELOG.md`", text)
        self.assertIn("Statements a reviewer needs go into the OpenSpec change's `proposal.md` instead, never the "
                      "PR body.", text)
        self.assertIn("(a\nrelease card, which has no fragment, uses the proposal)", text)

    def test_any_other_card_keeps_the_fragment_rule(self) -> None:
        for title in ("Fix the loop", "chore: release notes typo", "docs(release): explain"):
            with self.subTest(title=title):
                text = worker.brief(self.cfg, {**ISSUE, "title": title}, pathlib.Path("/w"), 820, "", True)
                self.assertIn("Never edit `CHANGELOG.md`. Write the change's release note to `changes/820.md`", text)


class DeathRecordTests(RepoCase):
    @staticmethod
    def dies_after_launch(cfg, number, rework_pr):
        harness.note_launched(number)  # its session started
        raise worker.WorktreeError("hint: Diverging branches\nhint:")

    def test_a_run_that_fails_by_name_records_why_for_the_digest(self) -> None:
        with mock.patch.object(harness, "live_pid", return_value=None), \
                mock.patch.object(dispatch_card, "card", return_value={"labels": []}), \
                mock.patch.object(worker, "drive", side_effect=self.dies_after_launch), \
                mock.patch("sys.argv", ["worker.py", "--issue", "817", "--rework", "819"]):
            self.assertEqual(worker.main(), 1)
        self.assertEqual(harness.died_info(), {817: "hint: Diverging branches"})


class BuildGateTests(DriveCase):
    """(The gate runs with `harness.build_gate` on; lane.json has it off for now.) #856 (card #850), 2026-11-14: the worker added tests/Lunate.Tui.Tests/ThemeFileTests.cs using a `ScratchPath`
    that does not exist, built only the project it changed, and pushed; CI failed with CS0103 at (30,47) and
    (39,23). Now the driver builds every touched project, test projects included, before any push."""

    CS0103 = ("/w/tests/Lunate.Tui.Tests/ThemeFileTests.cs(30,47): error CS0103: The name 'ScratchPath' does not "
              "exist in the current context [/w/tests/Lunate.Tui.Tests/Lunate.Tui.Tests.csproj]")

    def setUp(self) -> None:
        super().setUp()
        gate = mock.patch.dict(self.cfg.harness, {"build_gate": True})
        gate.start()
        self.addCleanup(gate.stop)
        for path in ("src/Lunate.Tui/Lunate.Tui.csproj", "tests/Lunate.Tui.Tests/Lunate.Tui.Tests.csproj"):
            (self.clone / path).parent.mkdir(parents=True, exist_ok=True)
            (self.clone / path).write_text("<Project Sdk=\"Microsoft.NET.Sdk\" />\n")
        git(self.clone, "add", "-A")
        git(self.clone, "commit", "-q", "-m", "projects")
        git(self.clone, "push", "-q", "origin", "HEAD:main")
        self.builds, self.prompts, self.fixed_after = [], [], 1

    def build(self, cfg, worktree, scratch, project):
        self.builds.append(project)
        broken = "ScratchPath" in (worktree / "tests/Lunate.Tui.Tests/ThemeFileTests.cs").read_text()
        if project.startswith("tests/") and broken:
            return 1, self.CS0103.replace("/w/", str(worktree) + "/") + "\nBuild FAILED.\n"
        return 0, ""

    def session(self):
        def run(cfg, *, worktree, log_path, extra_env, on_tick, prompt, session_id=None, **_):
            self.prompts.append((prompt, session_id))
            git(worktree, "config", "user.email", "w@example.invalid")
            git(worktree, "config", "user.name", "w")
            test = worktree / "tests/Lunate.Tui.Tests/ThemeFileTests.cs"
            if len(self.prompts) == 1:  # #856's commit: the theme code and a test file that does not compile
                (worktree / "src/Lunate.Tui/ThemeFile.cs").write_text("class ThemeFile {}\n")
                test.write_text("var path = ScratchPath(\"theme.json\");\n")
            elif len(self.prompts) > self.fixed_after:  # the fix round that fixes it
                test.write_text("var path = Path.Combine(Path.GetTempPath(), \"theme.json\");\n")
            else:  # a fix round that commits something else and leaves the error
                (worktree / "src/Lunate.Tui/ThemeFile.cs").write_text(f"class ThemeFile {{}} // {len(self.prompts)}\n")
            git(worktree, "add", "-A")
            git(worktree, "commit", "-q", "-m", f"round {len(self.prompts)}")
            on_tick()
            log_path.write_text('{"type":"message_end","message":{"content":[{"type":"text","text":"done"}]}}\n')
            return harness.Outcome(0, False, 60, False, "issue-850-s1")

        return mock.patch.object(harness, "run_session", side_effect=run)

    def test_touched_projects_include_the_test_project_of_a_new_test_file(self) -> None:
        path = worker.prepare_worktree(self.cfg, 850)
        (path / "tests/Lunate.Tui.Tests/ThemeFileTests.cs").write_text("x\n")
        (path / "src/Lunate.Tui/ThemeFile.cs").write_text("x\n")
        (path / "docs").mkdir()
        (path / "docs/themes.md").write_text("x\n")
        git(path, "add", "-A")
        git(path, "-c", "user.email=w@x", "-c", "user.name=w", "commit", "-q", "-m", "w")
        self.assertEqual(worker.touched_projects(self.cfg, path),
                         ["src/Lunate.Tui/Lunate.Tui.csproj", "tests/Lunate.Tui.Tests/Lunate.Tui.Tests.csproj"])

    def test_856s_cs0103_goes_back_to_the_same_session_and_is_pushed_only_once_it_builds(self) -> None:
        with self.session(), mock.patch.object(worker, "_run_build", side_effect=self.build):
            self.assertEqual(worker.drive(self.cfg, 850, None), 0)
        self.assertEqual(len(self.prompts), 2)
        fix, sid = self.prompts[1]
        self.assertEqual(sid, "issue-850-s1", "the same session continues")
        self.assertIn("tests/Lunate.Tui.Tests/ThemeFileTests.cs(30,47): error CS0103: The name 'ScratchPath' does "
                      "not exist in the current context", fix)
        self.assertIn("Nothing was pushed", fix)
        self.assertIn("tests/Lunate.Tui.Tests/Lunate.Tui.Tests.csproj", self.builds)
        # the broken first commit is never pushed; the fixed one opens unarmed at the session's tick, then arms
        self.assertEqual(self.dispatched, [False, True])
        log = (self.cfg.state / "logs" / "worker-850.log").read_text()
        self.assertLess(log.index("not opened at"), log.index("opened #77 at the first commit"))
        self.assertIn("the build fails before the push (1 error(s), first: tests/Lunate.Tui.Tests/ThemeFileTests.cs"
                      "(30,47): error CS0103", log)

    def test_a_session_that_never_fixes_it_is_not_pushed_and_counts_as_idle(self) -> None:
        self.fixed_after = 99
        harness.note_attempt(850)  # the feeder counts the launch
        with self.session(), mock.patch.object(worker, "_run_build", side_effect=self.build):
            self.assertEqual(worker.drive(self.cfg, 850, None), 1)
        self.assertEqual(len(self.prompts), 1 + worker.BUILD_FIX_ROUNDS)
        self.assertEqual(self.dispatched, [], "never pushed")
        self.assertEqual(harness.idle_runs(850), 1, "an idle run, not reset by its unpushed commits")
        log = (self.cfg.state / "logs" / "worker-850.log").read_text()
        self.assertIn(f"not pushed: the build still fails after {worker.BUILD_FIX_ROUNDS} fix round(s)", log)

    def test_the_build_runs_sandboxed_without_the_model_key(self) -> None:
        seen = {}

        real = subprocess.run

        def run(command, *args, **kwargs):
            if command and command[0] == harness.SANDBOX_EXEC:
                seen.update(command=command, env=kwargs["env"])
                return subprocess.CompletedProcess(command, 0, "", "")
            return real(command, *args, **kwargs)

        path = worker.prepare_worktree(self.cfg, 850)
        with mock.patch.object(worker.subprocess, "run", side_effect=run), \
                mock.patch.object(harness, "read_credential", return_value="model-credential-value-1234"):
            worker._run_build(self.cfg, path, self.cfg.state / "scratch" / "issue-850",
                              "tests/Lunate.Tui.Tests/Lunate.Tui.Tests.csproj")
        self.assertEqual(seen["command"][0], harness.SANDBOX_EXEC)
        self.assertIn("-c", seen["command"])
        self.assertEqual(seen["command"][seen["command"].index("-c") + 1], "Release")
        self.assertNotIn(self.cfg.harness["credential_env"], seen["env"])
        self.assertNotIn("model-credential-value-1234", " ".join(seen["env"].values()))
        self.assertIn("--no-restore", seen["command"], "a lane-started restore hung 5 minutes in the sandbox")

    def test_a_build_beside_a_running_session_leaves_its_home_alone(self) -> None:
        scratch = self.cfg.state / "scratch" / "issue-850"
        (scratch / "home" / ".pi").mkdir(parents=True)
        (scratch / "home" / ".pi" / "settings.json").write_text("{}")
        path = worker.prepare_worktree(self.cfg, 850)
        real = subprocess.run
        with mock.patch.object(worker.subprocess, "run", side_effect=lambda c, *a, **k: subprocess.CompletedProcess(c, 0, "", "")
                               if c and c[0] == harness.SANDBOX_EXEC else real(c, *a, **k)), \
                mock.patch.object(harness, "read_credential", return_value="k"):
            worker._run_build(self.cfg, path, scratch, "tests/Lunate.Tui.Tests/Lunate.Tui.Tests.csproj")
        self.assertTrue((scratch / "home" / ".pi" / "settings.json").exists(), "the session's HOME was not reseeded")

    def test_a_project_never_restored_is_a_build_that_cannot_run(self) -> None:
        """NETSDK1004 names a .csproj but is no compile error: the build could not run (lunate-lane#118)."""
        def unrestored(cfg, worktree, scratch, project):
            return 1, (f"{worktree}/tests/Lunate.Tui.Tests/Lunate.Tui.Tests.csproj : error NETSDK1004: Assets file "
                       f"'{worktree}/tests/Lunate.Tui.Tests/obj/project.assets.json' not found. Run a NuGet package "
                       "restore to generate this file.")

        path = worker.prepare_worktree(self.cfg, 850)
        (path / "tests/Lunate.Tui.Tests/X.cs").write_text("x\n")
        git(path, "add", "-A")
        git(path, "-c", "user.email=w@x", "-c", "user.name=w", "commit", "-qm", "x")
        with mock.patch.object(worker, "_run_build", side_effect=unrestored), \
                self.assertRaisesRegex(worker.BuildCannotRun, "lane: build could not run: tests/Lunate.Tui.Tests/"
                                                              "Lunate.Tui.Tests.csproj \\(1\\): error NETSDK1004"):
            worker.build_errors(self.cfg, path, self.cfg.state / "scratch" / "issue-850", "worker-850")
        self.assertIn("could not run (1) — not a compile error: nothing is pushed, a launch failure",
                      (self.cfg.state / "logs" / "worker-850.log").read_text())

    def test_an_sdk_resolver_error_on_a_project_is_not_sent_back_as_a_compile_error(self) -> None:
        def resolver(cfg, worktree, scratch, project):
            return 1, (f"{worktree}/src/Lunate.Tui/Lunate.Tui.csproj : error MSB4236: The SDK 'Microsoft.NET.Sdk' "
                       "specified could not be found.")

        path = worker.prepare_worktree(self.cfg, 850)
        (path / "src/Lunate.Tui/X.cs").write_text("x\n")
        git(path, "add", "-A")
        git(path, "-c", "user.email=w@x", "-c", "user.name=w", "commit", "-qm", "x")
        with mock.patch.object(worker, "_run_build", side_effect=resolver), \
                self.assertRaisesRegex(worker.BuildCannotRun, "MSB4236"):
            worker.build_errors(self.cfg, path, self.cfg.state / "scratch" / "issue-850", "worker-850")

    def test_the_brief_says_to_build_the_test_project(self) -> None:
        text = worker.brief(self.cfg, ISSUE, pathlib.Path("/w"), None, "", True)
        self.assertIn("**Build the test project of any test you add or edit**", text)

    SDK_NOT_FOUND = ("A compatible .NET SDK was not found.\n\nRequested SDK version: 11.0.101\nglobal.json file: "
                     "/w/global.json\n\nInstalled SDKs:\n11.0.100 [/Users/x/.dotnet/sdk]\n\nInstall the [11.0.101] .NET "
                     "SDK or update [/w/global.json] to match an installed SDK.\n")

    def sdk_not_found(self, cfg, worktree, scratch, project):
        self.builds.append(project)
        return 145, self.SDK_NOT_FOUND

    def log(self) -> str:
        return (self.cfg.state / "logs" / "worker-850.log").read_text()

    def test_a_build_that_cannot_run_at_the_first_commit_stops_the_session_as_a_launch_failure(self) -> None:
        """lunate-lane#118: lunate#1176 pinned SDK 11.0.101 (rollForward disable), the Mini had 11.0.100, and
        #1190–#1194 were pushed with no local build. A build that cannot run is never a push."""
        harness.note_attempt(850)  # the feeder charges the idle run before it starts the worker
        with self.session(), mock.patch.object(worker, "_run_build", side_effect=self.sdk_not_found):
            self.assertEqual(worker.drive(self.cfg, 850, None), 1)
        self.assertEqual(len(self.prompts), 1, "no fix round: there is nothing for the worker to fix")
        self.assertEqual(self.dispatched, [], "nothing opened, nothing pushed")
        data = harness.attempts(850)
        self.assertEqual((data["idle_runs"], data["parked"], data["died"], data["launch_failures"]), (0, False, "", 1))
        reason = harness.launch_info()[850]
        self.assertTrue(reason.startswith("lane: build could not run: src/Lunate.Tui/Lunate.Tui.csproj (145): "),
                        reason)
        self.assertIn("Install the [11.0.101] .NET SDK", reason)
        self.assertIn("LAUNCH FAILED: the build could not run (1 in a row, cap: 6) — not counted as a run or a rework "
                      "round, nothing pushed, the worktree is kept", self.log())
        self.assertNotIn("the push is not held", self.log())

    def test_a_build_that_cannot_run_after_the_session_is_not_pushed(self) -> None:
        """The gate after the session: a rework that made no new commit still builds its head."""
        def quiet(cfg, *, worktree, log_path, prompt, **_):  # commits, never ticks
            self.prompts.append((prompt, None))
            (worktree / "src/Lunate.Tui/ThemeFile.cs").write_text("class ThemeFile {}\n")
            git(worktree, "add", "-A")
            git(worktree, "-c", "user.email=w@x", "-c", "user.name=w", "commit", "-qm", "w")
            log_path.write_text('{"type":"message_end","message":{"content":[{"type":"text","text":"done"}]}}\n')
            return harness.Outcome(0, False, 60, False, "issue-850-s1")

        harness.note_attempt(850)
        with mock.patch.object(harness, "run_session", side_effect=quiet), \
                mock.patch.object(worker, "_run_build", side_effect=self.sdk_not_found):
            self.assertEqual(worker.drive(self.cfg, 850, None), 1)
        self.assertEqual(self.dispatched, [])
        self.assertEqual(harness.attempts(850)["launch_failures"], 1)
        self.assertEqual(harness.idle_runs(850), 0)
        self.assertTrue((self.cfg.state / "worktrees" / "issue-850" / "src/Lunate.Tui/ThemeFile.cs").exists())

    def test_a_hung_restore_is_a_build_that_cannot_run(self) -> None:
        """A restore that never finishes (seen when the build ran in a nested sandbox): no error line at all."""
        def hung(cfg, worktree, scratch, project):
            return 1, "  Determining projects to restore...\n\nBuild FAILED.\n    0 Warning(s)\n    0 Error(s)\n"

        harness.note_attempt(850)
        with self.session(), mock.patch.object(worker, "_run_build", side_effect=hung):
            self.assertEqual(worker.drive(self.cfg, 850, None), 1)
        self.assertEqual(self.dispatched, [])
        self.assertEqual(harness.attempts(850)["launch_failures"], 1)

    def test_at_the_launch_cap_a_card_whose_build_cannot_run_parks_as_launch_failing(self) -> None:
        def run(cfg, *, worktree, on_tick, **_):  # a new commit each run, then the early open builds it
            (worktree / "src/Lunate.Tui/ThemeFile.cs").write_text(f"class ThemeFile {{}} // {len(self.builds)}\n")
            git(worktree, "add", "-A")
            git(worktree, "-c", "user.email=w@x", "-c", "user.name=w", "commit", "-qm", "w")
            on_tick()

        for _ in range(harness.cap("launch")):
            harness.note_attempt(850)
            with mock.patch.object(harness, "run_session", side_effect=run), \
                    mock.patch.object(worker, "_run_build", side_effect=self.sdk_not_found):
                self.assertEqual(worker.drive(self.cfg, 850, None), 1)
        (why, reason), = harness.parked_info().values()
        self.assertEqual(why, "launch")
        self.assertTrue(reason.startswith("lane: build could not run"), reason)
        self.assertEqual(harness.idle_runs(850), 0)
        (number, body), = self.comments
        self.assertEqual(number, 850)
        self.assertIn("6 launches in a row failed: the lane could not build the branch — launch failing: lane: build "
                      "could not run", body)


class DecisionReworkBriefTests(unittest.TestCase):
    def test_839s_rework_brief_names_the_newer_decision_and_it_is_the_only_reason(self) -> None:
        state = TempState()
        self.addCleanup(state.close)
        newest = "- 2026-11-14 (afternoon): The rerun is done and verified: rerun-624-bosgame-2."
        p = pull(839, 624, head="64a8aec75e", reviews=[review("APPROVED", commit="64a8aec75e", author="wdaniel1993")],
                 committed="2026-11-14T07:06:48Z")
        with mock.patch.object(github, "pull", return_value=p), \
                mock.patch.object(github, "required_checks", return_value=REQUIRED), \
                mock.patch.object(github, "newer_decision", return_value=newest):
            findings, resume = worker.rework_brief(state.cfg, 839)
        self.assertIn("### A maintainer decided something after your last commit", findings)
        self.assertIn("> " + newest, findings)
        self.assertFalse(resume)


class Rework856Tests(BuildGateTests):
    """#856 (card #850), 2026-11-14. Its CI failed on CS0103 ('ScratchPath', ThemeFileTests.cs (30,47) and (39,23)),
    but round 2's brief quoted the job log's last 60 lines — the artifact upload and git clean-up — and round 3
    started as an orphaned draft with no checks section at all; both sessions ended idle without touching the
    error. The fixture is the real job log (lines 300–531 of job 132438064283)."""

    LOG = (pathlib.Path(__file__).parent / "fixtures" / "job-132438064283-856-verify.log").read_text()

    def test_the_log_tail_leads_with_the_compile_errors_not_the_clean_up(self) -> None:
        with mock.patch.object(common, "gh", return_value=self.LOG):
            text = worker.log_tail(self.cfg, 132438064283)
        self.assertTrue(text.startswith("Errors in the log:\n"))
        self.assertIn("##[error]tests/Lunate.Tui.Tests/ThemeFileTests.cs(30,47): error CS0103: The name 'ScratchPath' "
                      "does not exist in the current context", text)
        self.assertIn("ThemeFileTests.cs(39,23): error CS0103", text)
        self.assertIn("##[error]Process completed with exit code 1.", text)
        self.assertNotIn("Post job cleanup", text)
        self.assertNotIn("Uploading artifact", text, "the clean-up and uploads are not what the worker needs")
        self.assertFalse(any("/home/runner/work/" in line for line in text.splitlines() if "error CS" in line))

    def test_round_3s_orphaned_draft_brief_carries_the_failing_jobs_with_their_errors(self) -> None:
        runs = (("verify (ubuntu-latest, 1/4)", "FAILURE", 132438064283, "https://github.com/x/job/132438064283"),
                ("ci-ok", "FAILURE", 0, "https://ci/ok"))
        p = pull(856, 850, head="d35ed99a1", draft=True, runs=runs, checks=(("ci-ok", "COMPLETED", "FAILURE"),))
        with mock.patch.object(github, "pull", return_value=p), \
                mock.patch.object(github, "newer_decision", return_value=""), \
                mock.patch.object(github, "worker_report", return_value="**Incomplete — stalled**"), \
                mock.patch.object(harness, "reran", return_value=frozenset()), \
                mock.patch.object(common, "gh", return_value=self.LOG):
            findings, resume = worker.rework_brief(self.cfg, 856)
        self.assertIn("### Checks are failing", findings)
        self.assertIn("`verify (ubuntu-latest, 1/4)` (failure)", findings)
        self.assertIn("error CS0103: The name 'ScratchPath' does not exist", findings)
        self.assertIn("### The last run did not finish", findings)
        self.assertFalse(resume, "a head that does not build is not a finished draft to just verify")

    def test_a_rework_that_makes_no_commit_still_gets_its_heads_compile_errors_back(self) -> None:
        # #856's head on origin: the theme code and the test file that does not compile
        git(self.clone, "switch", "-q", "-c", "wt/issue-850", "origin/main")
        (self.clone / "src/Lunate.Tui/ThemeFile.cs").write_text("class ThemeFile {}\n")
        (self.clone / "tests/Lunate.Tui.Tests/ThemeFileTests.cs").write_text("var path = ScratchPath(\"t.json\");\n")
        git(self.clone, "add", "-A")
        git(self.clone, "commit", "-q", "-m", "theme")
        git(self.clone, "push", "-q", "origin", "wt/issue-850")
        head = git(self.clone, "rev-parse", "HEAD")
        git(self.clone, "switch", "-q", "--detach", "origin/main")
        self.patches.append(mock.patch.object(github, "pull", return_value=pull(856, 850, head=head)))
        self.patches[-1].start()

        def run(cfg, *, worktree, log_path, extra_env, on_tick, prompt, session_id=None, **_):
            self.prompts.append((prompt, session_id))
            if len(self.prompts) > 1:  # given the compile error, the session fixes it
                git(worktree, "config", "user.email", "w@example.invalid")
                git(worktree, "config", "user.name", "w")
                (worktree / "tests/Lunate.Tui.Tests/ThemeFileTests.cs").write_text("var path = \"t.json\";\n")
                git(worktree, "commit", "-qam", "fix")
            log_path.write_text('{"type":"message_end","message":{"content":[{"type":"text","text":"done"}]}}\n')
            return harness.Outcome(0, False, 60, False, "issue-850-r3")

        with mock.patch.object(harness, "run_session", side_effect=run), \
                mock.patch.object(worker, "_run_build", side_effect=self.build), \
                mock.patch.object(worker, "rework_brief", return_value=("### The last run did not finish", True)):
            self.assertEqual(worker.drive(self.cfg, 850, 856), 0)
        self.assertEqual(len(self.prompts), 2, "round 3's session got the compile error back although it made no commit")
        self.assertIn("ThemeFileTests.cs(30,47): error CS0103: The name 'ScratchPath'", self.prompts[1][0])
        self.assertEqual(self.prompts[1][1], "issue-850-r3")
        self.assertEqual(self.dispatched, [True])



class StartAtHeadTests(RepoCase):
    """A rework starts from exactly the pull request's head (2026-11-14: checked on #850, whose worktree was at
    #856's head d35ed99a1 and clean — the guard makes it so whatever an earlier round left)."""

    def setUp(self) -> None:
        super().setUp()
        self.head = self.push_branch("wt/issue-850", "theme.cs")
        self.path = worker.prepare_worktree(self.cfg, 850)
        for key, value in (("user.email", "w@example.invalid"), ("user.name", "w")):
            git(self.path, "config", key, value)
        self.pull = mock.patch.object(github, "pull", return_value=pull(856, 850, head=self.head))
        self.pull.start()
        self.addCleanup(self.pull.stop)

    def test_at_the_head_and_clean_nothing_happens(self) -> None:
        self.assertEqual(worker.start_at_head(self.cfg, self.path, 850, 856, "worker-850"), "")
        self.assertEqual(git(self.path, "rev-parse", "HEAD"), self.head)

    def test_leftovers_are_archived_local_commits_kept_and_the_worktree_reset_to_the_head(self) -> None:
        (self.path / "ThemeFileTests.cs").write_text("an earlier round's unfinished edit\n")
        git(self.path, "add", "ThemeFileTests.cs")
        git(self.path, "commit", "-qm", "local only")
        local = git(self.path, "rev-parse", "HEAD")
        (self.path / "theme.cs").write_text("uncommitted\n")
        (self.path / "scratch.txt").write_text("untracked\n")
        what = worker.start_at_head(self.cfg, self.path, 850, 856, "worker-850")
        self.assertEqual(git(self.path, "rev-parse", "HEAD"), self.head)
        self.assertEqual(git(self.path, "status", "--porcelain", "--untracked-files=all"), "")
        archives = list((self.cfg.state / "retired").glob("850-*.tar.gz"))
        self.assertEqual(len(archives), 1)
        import tarfile
        with tarfile.open(archives[0]) as tar:
            self.assertEqual(sorted(tar.getnames()), ["scratch.txt", "theme.cs"])
            self.assertEqual(tar.extractfile("theme.cs").read(), b"uncommitted\n")
        refs = git(self.clone, "for-each-ref", "--format=%(refname) %(objectname)", "refs/lane/retired/").split()
        self.assertEqual((refs[0].startswith("refs/lane/retired/issue-850-"), refs[1]), (True, local))
        log = (self.cfg.state / "logs" / "worker-850.log").read_text()
        self.assertIn(f"not #856's head {self.head[:9]}", log)
        self.assertIn("2 uncommitted or untracked path(s) archived", log)
        self.assertIn(f"reset to {self.head[:9]}", what)


class BuildGateSwitchTests(DriveCase):
    def test_with_the_gate_off_nothing_is_built(self) -> None:
        with mock.patch.dict(self.cfg.harness, {"build_gate": False}), \
                mock.patch.object(worker, "_run_build", side_effect=AssertionError("no build with the gate off")):
            path = worker.prepare_worktree(self.cfg, 3)
            self.assertEqual(worker.build_errors(self.cfg, path, self.cfg.state / "scratch" / "issue-3"), [])


class CiOkDependencyTests(unittest.TestCase):
    """#856 at cbe54a028 (run 43603026604): `verify (ubuntu-latest, 2/4)` failed two tests and `ci-ok` failed because
    of it. The brief quotes the verify job's failures first, never ci-ok's own log. Fixture: the real job log
    (job 132471692005, lines 380–537)."""

    LOG = (pathlib.Path(__file__).parent / "fixtures" / "job-132471692005-856-verify-2of4.log").read_text()
    CI_OK = "##[error]ci-ok: a required job did not succeed (verify=failure)\n##[error]Process completed with exit code 1."

    def test_the_brief_quotes_the_failed_dependency_with_its_failing_tests_and_not_ci_ok(self) -> None:
        state = TempState()
        self.addCleanup(state.close)
        runs = (("verify (ubuntu-latest, 2/4)", "FAILURE", 132471692005,
                 "https://github.com/lunate-agent/lunate/actions/runs/43603026604/job/132471692005"),
                ("ci-ok", "FAILURE", 132471612161, "https://github.com/lunate-agent/lunate/actions/runs/x/job/132471612161"))
        p = pull(856, 850, head="cbe54a028", runs=runs, checks=(("ci-ok", "COMPLETED", "FAILURE"),))
        logs = {"132471692005": self.LOG, "132471612161": self.CI_OK}

        def gh(*args, **_):
            path = next((a for a in args if "/actions/jobs/" in str(a)), "")
            if not path:
                raise AssertionError(f"unexpected gh {args[:2]}")
            return logs[path.split("/actions/jobs/")[1].split("/")[0]]

        with mock.patch.object(github, "pull", return_value=p), \
                mock.patch.object(github, "newer_decision", return_value=""), \
                mock.patch.object(harness, "reran", return_value=frozenset()), \
                mock.patch.object(github, "failure_kind", return_value="real"), \
                mock.patch.object(github, "required_checks", return_value=REQUIRED), \
                mock.patch.object(common, "gh", side_effect=gh):
            findings, _ = worker.rework_brief(state.cfg, 856)
        self.assertIn("#### `verify (ubuntu-latest, 2/4)` — failure", findings)
        self.assertNotIn("#### `ci-ok`", findings, "the roll-up's own log is never quoted when a job it needs failed")
        errors = findings[findings.index("Errors in the log:"):findings.index("The log around them:")]
        self.assertIn("failed Lunate.Coding.Tests.LiveSurfaceRepaintTests.The_question_tool_repaints_without_leftover_"
                      "rows_at_40_columns", errors)
        self.assertIn("failed Lunate.Coding.Tests.UnixChildProcessPipeLifetimeTests.A_child_holds_no_pipe_end_it_was_"
                      "not_given", errors)
        self.assertIn("System.TimeoutException : chat call 2 never started within 60 seconds", errors)
        self.assertNotIn("\x1b[", findings)
        self.assertNotIn("[31m", findings)


class ParkedWhileRunningTests(DriveCase):
    """#856 (card #850), 2026-11-14: its rework started 18:00; the card was parked by hand at 18:40 (scope
    decision: 0.5.0, paused); the run finished at 18:50 and marked #856 ready and armed auto-merge. A run that
    finishes after its card was parked pushes its commits but leaves the pull request a draft, auto-merge off."""

    def test_a_card_parked_mid_run_is_pushed_as_a_draft_never_armed(self) -> None:
        def parked_at_1840(cfg, *, worktree, log_path, extra_env, on_tick, **_):
            git(worktree, "config", "user.email", "w@example.invalid")
            git(worktree, "config", "user.name", "w")
            (worktree / "fix.cs").write_text("fixed\n")
            git(worktree, "add", "fix.cs")
            git(worktree, "commit", "-q", "-m", "fix")
            harness.park(3, "manual", "scope decision 2026-11-14: 0.5.0, paused until 0.4.0 ships")  # 18:40
            log_path.write_text('{"type":"message_end","message":{"content":[{"type":"text","text":"done"}]}}\n')
            return harness.Outcome(0, False, 60, False)  # 18:50

        with mock.patch.object(harness, "run_session", side_effect=parked_at_1840):
            self.assertEqual(worker.drive(self.cfg, 3, None), 1)
        self.assertEqual(self.dispatched[-1], False, "pushed, never armed or marked ready")
        number, body = self.comments[-1]
        self.assertIn("card #3 was parked while this run worked (manual)", body)
        self.assertIn("stays a draft", body)
        self.assertIn("card #3 was parked while this run worked", (self.cfg.state / "logs" / "worker-3.log").read_text())
        self.assertEqual(harness.parked_details(), {3: "manual"}, "still parked")

    def test_a_card_not_parked_is_armed_as_before(self) -> None:
        with self.fake_session():
            self.assertEqual(worker.drive(self.cfg, 3, None), 0)
        self.assertEqual(self.dispatched[-1], True)
