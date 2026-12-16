"""Drive one worker session for one card, then hand its commits to GitHub as the worker identity.

    .venv/bin/python scripts/worker.py --issue 794              # a new card
    .venv/bin/python scripts/worker.py --issue 794 --rework 812 # the reviewer requested changes on #812

The feeder starts this detached. It cuts (or continues) the card's worktree on `wt/issue-<n>`, writes the
brief, and runs the session. The pull request is opened as a draft, without auto-merge, as soon as the branch
has its first commit, so the worker can name its changelog fragment after it. When the session ends with commits
the branch is pushed again and — only if the run was clean — marked ready, then armed. A stalled, failed or dirty
run leaves it a draft and unarmed with a comment saying why; the orchestrator takes it from there. A rework
returns its pull request to draft before the session — except one whose only reason is a newer Decision, which
stays ready, unarmed, and may end with `NO-CHANGE-REQUIRED: <why>` and no commit (lunate-lane#104).
"""

from __future__ import annotations

import argparse
import dataclasses
import os
import pathlib
import re
import subprocess
import time
import tarfile
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from scripts import (cards, common, dispatch_card, github, harness, identity, open_pr, parked, release,  # noqa: E402
                     review, secret_scan)
from scripts.common import GitError, LaneError  # noqa: E402

COMMENT_LIMIT = 60000


def ref_exists(repo: pathlib.Path, ref: str) -> bool:
    """Whether a ref exists. git's 'no' (exit 1) is an answer; any other failure raises."""
    try:
        done = subprocess.run(common.git_argv(repo, "rev-parse", "--verify", "--quiet", ref),
                              capture_output=True, text=True, timeout=60, env=common.git_env())
    except (OSError, subprocess.SubprocessError) as exc:
        raise GitError(f"git could not check {ref} in {repo} ({exc.__class__.__name__})") from exc
    if done.returncode not in (0, 1):
        raise GitError(f"git could not check {ref} in {repo}: {done.stderr.strip()[:160]}")
    return done.returncode == 0


class WorktreeError(GitError):
    """The card's worktree cannot be cut or reused, and the reason — which worktree is in the way — is named."""


def worktrees(repo: pathlib.Path) -> dict:
    """branch -> worktree path for every worktree of `repo` that has a branch checked out. Stale registrations
    (their directory is gone) are pruned first, so a deleted worktree does not hold its branch."""
    common.git(repo, "worktree", "prune")
    found, path = {}, None
    for line in common.git(repo, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            path = pathlib.Path(line[len("worktree "):])
        elif line.startswith("branch refs/heads/") and path is not None:
            found[line[len("branch refs/heads/"):]] = path
    return found


def prepare_worktree(cfg: common.Config, number: int) -> pathlib.Path:
    """The card's worktree on `wt/issue-<n>`: reused, continued from the local or remote branch, or cut from base.

    A branch git would refuse to check out because another worktree holds it (the old lane kept its worktrees at
    `<checkout>/.worktrees/<card>`) is a named `WorktreeError` saying which one, never git's bare exit 128 (#4).
    All of it — the fetch, the prune, the add, the fast-forward — runs under the checkout lock, and a new branch
    is created with --no-track, so cutting a worktree never writes `.git/config`.
    """
    with common.checkout_lock():
        return _prepare_worktree(cfg, number)


def _prepare_worktree(cfg: common.Config, number: int) -> pathlib.Path:
    repo, branch = cfg.checkout, f"wt/issue-{number}"
    path = common.state_dir("worktrees") / f"issue-{number}"
    common.keep_loose_refs(repo)  # a packed refs/heads/wt stops every sandboxed commit (lunate-lane#111)
    # --prune: a branch deleted on GitHub must not survive as a stale origin ref the card then continues from
    # (#798, 2026-11-14: wt/issue-798, deleted after #799 merged on the 12th, came back as the whole merged stack)
    common.git(repo, "fetch", "-q", "--prune", "origin")
    remote = ref_exists(repo, f"refs/remotes/origin/{branch}")
    if (path / ".git").exists():
        current = common.wt_git(cfg, path, "rev-parse", "--abbrev-ref", "HEAD")
        if current == "HEAD" and reattach(cfg, path, number, locked=True):
            current = branch  # an earlier session left it detached on work that continues the branch (#113)
        if current != branch:
            raise WorktreeError(f"the worktree {path} is on {current!r}, not {branch!r}")
    elif path.exists():
        raise WorktreeError(f"{path} exists but is not a worktree — move it aside and the next run cuts the card")
    else:
        holder = worktrees(repo).get(branch)
        if holder is not None and holder.resolve() != path.resolve():
            raise WorktreeError(f"{branch!r} is already checked out in the worktree {holder}; remove that worktree "
                                f"(`git -C {repo} worktree remove {holder}`) or switch it to another branch, and "
                                "the next run continues the card here")
        if ref_exists(repo, f"refs/heads/{branch}"):
            common.git(repo, "worktree", "add", str(path), branch)
        elif remote:
            common.git(repo, "worktree", "add", "--no-track", "-b", branch, str(path), f"origin/{branch}")
        else:
            common.git(repo, "worktree", "add", "--no-track", "-b", branch, str(path), f"origin/{cfg.base}")
    if remote:
        reconcile(cfg, path, number)
    return path


def reattach(cfg: common.Config, path: pathlib.Path, number: int, *, locked: bool = False) -> str:
    """A worktree a session left on a detached HEAD, put back on `wt/issue-<n>` (lunate-lane#113). When the
    detached commit is the branch's or descends from it, the branch is moved to it from the host — fast-forward
    only, and only from the value it was read at — and the worktree's HEAD names the branch again; its files and
    index are not touched. Returns what was done ('' when nothing was: HEAD is on a branch, or the detached commit
    does not descend from the branch, which is logged and left for a person).

    #1155 on 2026-12-13: the sandbox refused its branch ref, its session committed `0f657d00` on a detached HEAD
    above the branch's `15449c32`, and every later launch was refused as "on 'HEAD', not 'wt/issue-1155'".
    `locked`: the caller holds the checkout lock already."""
    if not locked:
        with common.checkout_lock():
            return reattach(cfg, path, number, locked=True)
    repo, branch, job = cfg.checkout, f"wt/issue-{number}", f"worker-{number}"
    if common.wt_git(cfg, path, "rev-parse", "--abbrev-ref", "HEAD") != "HEAD":
        return ""
    head = common.wt_git(cfg, path, "rev-parse", "HEAD")
    if not ref_exists(repo, f"refs/heads/{branch}"):
        common.log(job, f"the worktree {path} is detached at {head[:9]} and {branch} does not exist — left as it is")
        return ""
    tip = common.git(repo, "rev-parse", f"refs/heads/{branch}")
    if not is_ancestor(repo, tip, head):
        common.log(job, f"the worktree {path} is detached at {head[:9]}, which does not descend from {branch} at "
                        f"{tip[:9]} — not moved; a person decides which to keep")
        return ""
    holder = worktrees(repo).get(branch)
    if holder is not None and holder.resolve() != path.resolve():
        common.log(job, f"the worktree {path} is detached at {head[:9]}, but {branch} is checked out in {holder} — "
                        "not moved")
        return ""
    if head != tip:
        common.git(repo, "update-ref", "-m", f"lane: fast-forward to the detached HEAD of {path.name}",
                   f"refs/heads/{branch}", head, tip)
    common.wt_git(cfg, path, "symbolic-ref", "-m", "lane: re-attach", "HEAD", f"refs/heads/{branch}")
    what = (f"the session left the worktree detached at {head[:9]}: {branch} fast-forwarded from {tip[:9]} and the "
            "worktree re-attached" if head != tip else
            f"the session left the worktree detached at {branch}'s {head[:9]}: re-attached")
    common.log(job, what)
    return what


def is_ancestor(repo: pathlib.Path, older: str, newer: str) -> bool:
    """Whether `older` is an ancestor of (or is) `newer`. git's 'no' (exit 1) is an answer; anything else raises."""
    try:
        done = subprocess.run(common.git_argv(repo, "merge-base", "--is-ancestor", older, newer),
                              capture_output=True, text=True, timeout=60, env=common.git_env())
    except (OSError, subprocess.SubprocessError) as exc:
        raise GitError(f"git could not compare {older[:9]} and {newer[:9]} ({exc.__class__.__name__})") from exc
    if done.returncode not in (0, 1):
        raise GitError(f"git could not compare {older[:9]} and {newer[:9]}: {done.stderr.strip()[:160]}")
    return done.returncode == 0


def reconcile(cfg: common.Config, path: pathlib.Path, number: int) -> str:
    """Bring the local `wt/issue-<n>` level with `origin/wt/issue-<n>` without rewriting either, so the lane's
    push (never forced) goes through. Returns what it did: '', 'fast-forward', 'superseded' or 'merged'.

    A session that amends or rebases a commit the lane already pushed (#819: the early open pushed `acf29de6`,
    the session amended it 24 seconds later) leaves the two diverged. When every commit only the remote has was
    once on this local branch (it is in the branch's reflog), the local branch is the rewrite of it: the remote
    is recorded as merged with the local tree kept (`-s ours`). Commits the branch never had — someone else's —
    are merged normally; a conflict there is a named failure, never a guess.
    """
    repo, branch = cfg.checkout, f"wt/issue-{number}"
    local = common.wt_git(cfg, path, "rev-parse", "HEAD")
    remote = common.git(repo, "rev-parse", f"refs/remotes/origin/{branch}")
    if is_ancestor(repo, remote, local):
        return ""
    if is_ancestor(repo, local, remote):
        common.wt_git(cfg, path, "merge", "--ff-only", "-q", remote)
        return "fast-forward"
    known = common.git(repo, "reflog", "show", "--format=%H", f"refs/heads/{branch}").split()
    job = f"worker-{number}"
    if any(is_ancestor(repo, remote, seen) for seen in known):
        common.wt_git(cfg, path, "merge", "-q", "-s", "ours", "--no-edit", "-m",
                      f"Keep the rewritten {branch}: it supersedes {remote[:9]}, which was pushed before the rewrite",
                      remote)
        common.log(job, f"{branch} was rewritten after {remote[:9]} was pushed — recorded it as merged, kept the "
                        f"local tree at {local[:9]}")
        return "superseded"
    try:
        common.wt_git(cfg, path, "merge", "-q", "--no-edit", remote)
    except GitError as exc:
        try:
            common.wt_git(cfg, path, "merge", "--abort")
        except GitError:
            pass
        raise WorktreeError(f"{branch} and origin/{branch} diverged and origin has commits this branch never had; "
                            f"merging them conflicts — a person resolves it ({str(exc)[:160]})") from exc
    common.log(job, f"{branch} had diverged from origin — merged origin's {remote[:9]} into {local[:9]}")
    return "merged"


def has_fragments(cfg: common.Config, repo: pathlib.Path) -> bool:
    """Whether the `changes/` fragment convention exists on the base branch."""
    return bool(common.git(repo, "ls-tree", "--name-only", f"origin/{cfg.base}", "--", "changes"))


LOG_TAIL_LINES = 60
LOG_TAIL_CHARS = 6000
MAX_FAILING_LOGS = 5


LOG_ERROR = re.compile(r"##\[error\]|\berror [A-Z]{2,}\d{3,}:|\[FAIL\]|^\s*failed [A-Za-z]|\berror:|Exception\s?:"
                       r"|Test run summary: Failed", re.IGNORECASE)
ANSI = re.compile(r"\x1b\[[0-9;]*m|\[(?:\d{1,2}(?:;\d{1,2})*)?m(?=\S|\s|$)")
RUNNER_ROOT = re.compile(r"/home/runner/work/[^/\s]+/[^/\s]+/|[A-Z]:\\a\\[^\\\s]+\\[^\\\s]+\\|/Users/runner/work/[^/\s]+/[^/\s]+/")


def log_tail(cfg: common.Config, job_id: int) -> str:
    """What a worker needs from a failed GitHub Actions job's log: its error lines first (compiler errors,
    `##[error]`, failing tests), then the last lines before the job's clean-up steps. The raw last lines are the
    artifact upload and git clean-up — #856's brief quoted those and never showed its CS0103. Supporting material
    for a brief: a log that cannot be read is said so in the brief, never left out silently."""
    if not job_id:
        return "(not a GitHub Actions job — no log to fetch; see the check's page)"
    try:
        raw = common.gh("api", f"repos/{cfg.slug}/actions/jobs/{int(job_id)}/logs", timeout=120)
    except LaneError as exc:
        return f"(the log could not be read: {exc})"
    lines = [ANSI.sub("", RUNNER_ROOT.sub("", re.sub(r"^\d{4}-\d\d-\d\dT[\d:.]+Z ", "", line)))
             for line in raw.splitlines()]
    cut = next((i for i, line in enumerate(lines) if line.startswith("Post job cleanup")), len(lines))
    body = lines[:cut]
    hits = [i for i, line in enumerate(body) if LOG_ERROR.search(line)]
    if not hits:
        return "\n".join(body[-LOG_TAIL_LINES:])[-LOG_TAIL_CHARS:]
    errors = list(dict.fromkeys(body[i].strip() for i in hits))
    context = "\n".join(body[max(0, hits[0] - LOG_TAIL_LINES // 2):hits[-1] + 1])  # what led up to them
    return ("Errors in the log:\n" + "\n".join(errors[:40]) + "\n\nThe log around them:\n" + context)[:LOG_TAIL_CHARS]


def conflicts(cfg: common.Config, worktree: pathlib.Path) -> list[str]:
    """The files that conflict when origin/<base> is merged into the branch, without touching the worktree."""
    try:
        head = common.wt_git(cfg, worktree, "rev-parse", "HEAD")  # the worktree's HEAD, via the lane's git-dir
        done = subprocess.run(common.git_argv(cfg.checkout, "merge-tree", "--write-tree", "--name-only",
                                              "--no-messages", f"origin/{cfg.base}", head),
                              capture_output=True, text=True, timeout=120, env=common.git_env())
    except (OSError, subprocess.SubprocessError) as exc:
        raise GitError(f"git merge-tree could not be run in {worktree} ({exc.__class__.__name__})") from exc
    if done.returncode not in (0, 1):
        raise GitError(f"git merge-tree failed in {worktree}: {done.stderr.strip()[:160]}")
    return [line for line in done.stdout.splitlines()[1:] if line.strip()] if done.returncode == 1 else []


def rework_findings(cfg: common.Config, pr: int, worktree: pathlib.Path | None = None) -> str:
    return rework_brief(cfg, pr, worktree)[0]


def rework_brief(cfg: common.Config, pr: int, worktree: pathlib.Path | None = None) -> tuple[str, bool]:
    """Everything that sends this pull request back, read now: the reviewer's request for changes on the head,
    the failing checks with their log tails, the conflicting files, the merge queue's removal (#8), and for an
    orphaned draft what its last run reported. None of them is a refusal to rework.

    Returns (findings, resume): `resume` is True when the only reason is an orphaned draft — the run may then end
    with no new commit if the work is already complete (it still counts as an idle run)."""
    p = github.pull(cfg, pr)
    if p.state != "OPEN":
        raise LaneError(f"#{pr} is {p.state.lower()} — nothing to rework")
    required = github.required_checks(cfg)
    sections = []
    found = [r.body for r in p.reviews if r.author == cfg.reviewer_app and r.commit == p.head
             and r.state == "CHANGES_REQUESTED"]
    if found:
        sections.append("### The reviewer requested changes\n\n" + found[-1].strip())
    newer = github.newer_decision(cfg, p)
    if newer:  # a maintainer decided after the last commit: carry it out before this can merge
        sections.append("### A maintainer decided something after your last commit\n\nThe card's Decisions section "
                        "has an entry added after this branch's head was committed. It is binding: carry it out "
                        "(the whole card, with its Decisions, is below), then end with your report.\n\n> " + newer)
    stuck = github.stuck_reason(p, required, cfg.reviewer_app, harness.reran())
    # a draft is never "stuck", but its jobs can still have failed for real (a draft's own ci-ok fails by design):
    # #856's round 3 started as an orphaned draft and its brief never said the head does not compile
    draft_failing = p.draft and any(r[1] not in github.PASSED and r[1] and r[0] not in required for r in p.runs)
    if (stuck and stuck.startswith("required checks")) or (not stuck and draft_failing):
        failing = [r for r in p.runs if r[1] not in github.PASSED and r[1]]
        failing.sort(key=lambda r: (r[0] in required, r[0]))  # the jobs first, the required roll-up last
        parts = [f"Required checks failing on `{p.head[:9]}`: "
                 + ", ".join(sorted(n for n in required if github.check_state(
                     dataclasses.replace(p, checks=tuple(c for c in p.checks if c[0] == n)), frozenset({n})) == "failing"))
                 + ". Failing check runs: " + ", ".join(f"`{r[0]}` ({r[1].lower()})" for r in failing) + "."]
        # the jobs a roll-up like ci-ok depends on, never the roll-up itself: its log only says which job failed
        # (#856: "ci-ok: a required job did not succeed (verify=failure)"); the roll-up only when nothing else failed
        quoted = [r for r in failing if r[0] not in required] or failing
        for name, conclusion, job, url, *_ in quoted[:MAX_FAILING_LOGS]:
            parts.append(f"#### `{name}` — {conclusion.lower()}\n{url}\n\n```\n{log_tail(cfg, job)}\n```")
        if stuck and stuck != "required checks failing":
            parts.insert(0, "They were cancelled or timed out, were rerun once on this head, and failed the same "
                            "way again: look for what makes them hang or run out of time (a test that never ends, "
                            "a step that waits on input), not only for a failing assertion.")
        sections.append("### Checks are failing\n\n" + "\n\n".join(parts))
    elif stuck and stuck.startswith(github.QUEUE_FAILURE) and p.ejection is not None:
        e = p.ejection
        sections.append(
            f"### The merge queue removed it: `{e.job}` failed\n\nThe merge queue tested this branch together with "
            f"`{cfg.base}` and what was queued ahead of it (merge_group run {e.run_id}), and `{e.job}` failed at "
            + ", ".join(f"`{step}`" for step in e.steps) + f". The pull request's own checks were green: merge "
            f"`origin/{cfg.base}`, find what breaks in combination, and fix it.\n\n#### `{e.job}`\n{e.job_url}\n\n"
            f"```\n{log_tail(cfg, e.job_id)}\n```")
    elif stuck in (github.CONFLICT, github.QUEUE_CONFLICT):
        files = conflicts(cfg, worktree) if worktree is not None else []
        sections.append(f"### The branch conflicts with `{cfg.base}`\n\n"
                        + ("The merge queue removed it for this conflict. " if stuck == github.QUEUE_CONFLICT else "")
                        + ("Conflicting files when `origin/" + cfg.base + "` is merged in:\n"
                           + "\n".join(f"- `{f}`" for f in files) if files else
                           "GitHub reports a conflict; merge `origin/" + cfg.base + "` to see it."))
    elif stuck:
        sections.append(f"### It is {stuck}\n\nThe merge queue tests the branch together with what lands before "
                        f"it. Merge `origin/{cfg.base}`, find what breaks in combination, and fix it.")
    resume = False
    if p.draft:
        resume = not sections and not newer
        report = github.worker_report(cfg, pr)
        incomplete = [line.strip() for line in report.splitlines() if line.strip().startswith("**Incomplete")]
        sections.append(
            "### The last run did not finish\n\nThis pull request was left a draft by a worker run that did not "
            "finish cleanly, and nobody has worked on it since. That run reported:\n\n> "
            + (incomplete[-1] if incomplete else "(no reason on record — read the branch and the card)")
            + "\n\nPick the card up where it stopped. If the work on the branch is already complete, verify it — "
            "the named tests, `openspec validate --all --strict`, the acceptance checks — and end with your report: "
            "no new commit is needed then, and the lane marks the pull request ready.")
    if not sections:
        raise LaneError(f"#{pr} has no request for changes on its head {p.head[:8]}, is not stuck and is not a "
                        "draft — nothing to rework")
    return "\n\n".join(sections), resume


def decision_only(cfg: common.Config, pr: int) -> tuple[str, github.Pull | None]:
    """(the Decision, the pull request) when a Decision newer than the head commit is the only reason this pull
    request goes back to a worker: open and ready, no standing request for changes, not stuck, its verdict not
    dismissed with nothing after it (that is a review, #94). ('', None) otherwise. Such a rework may end with no
    code change (lunate-lane#104): the pull request stays ready, and the run is no rework round."""
    p = github.pull(cfg, pr)
    if p.state != "OPEN" or p.draft or github.verdict(p, cfg.reviewer_app) == "CHANGES_REQUESTED":
        return "", None
    if github.review_due_after_dismissal(p, cfg.reviewer_app):
        return "", None
    if github.stuck_reason(p, github.required_checks(cfg), cfg.reviewer_app, harness.reran()):
        return "", None
    newer = github.newer_decision(cfg, p)
    return (newer, p) if newer else ("", None)


NO_CHANGE_BRIEF = (
    "### If the Decision asks for no change to this branch\n\nThe Decision is the only reason for this run, and the "
    "pull request stays ready while you work. Read the Decision against the branch. If the branch already does what "
    "it says (for example, it only moves an acceptance check to `## Maintainer steps`, or confirms what the branch "
    "does), make no commit and end your report with one line `NO-CHANGE-REQUIRED: <why, quoting the Decision>`. "
    "The lane posts it on the pull request and asks for a new review; that is no rework round. If the Decision asks "
    "for any change — code, specs, tests, the changes fragment or the proposal — make it and commit as usual.")


def brief(cfg: common.Config, issue: dict, worktree: pathlib.Path, pr: int | None, findings: str,
          fragments: bool, decisions: str = "") -> str:
    number = issue["number"]
    if pr is not None:
        pr_line = f"It is #{pr}."
        fragment_name = f"`changes/{pr}.md`"
    else:
        pr_line = ("The lane opens it after your first commit and writes its number to the file named by "
                   "`$LANE_PR_FILE` (`cat \"$LANE_PR_FILE\"`). Commit a first slice early, then read it.")
        fragment_name = "`changes/<the pull request number>.md`"
    if github.is_release(f"wt/issue-{number}", issue["title"]):
        fragment = ("This is a release card (its title starts with `chore(release)`): you may edit `CHANGELOG.md` — "
                    "the release collects the `changes/` fragments into it — and this pull request needs no "
                    "`changes/<n>.md` fragment of its own. Statements a reviewer needs go into the OpenSpec change's "
                    "`proposal.md` instead, never the PR body.")
    elif fragments:
        fragment = (f"Never edit `CHANGELOG.md`. Write the change's release note to {fragment_name}, under the "
                    "release's own headings (look at the existing files in `changes/`), and commit it before the "
                    "archive.")
    else:
        fragment = "The `changes/` fragment convention is not on main yet: do not edit `CHANGELOG.md`, add nothing."
    rework = ""
    if findings:
        rework = ("\n## This is a rework\n\nThis pull request went back to a worker for what follows. Address all of "
                  "it on this same branch, then finish as below (the archive stays the last commit — redo it if your "
                  f"fixes land after it).\n\n**Bring the branch up to date by merging, never by rebasing:** "
                  f"`git merge origin/{cfg.base}` (the lane has fetched it), resolve every conflict in the files, and "
                  "commit the merge. Never `git rebase`, never rewrite a pushed commit — the lane pushes without "
                  "force, so rewritten history is refused. A conflict in `openspec/specs/**` is resolved by reverting "
                  "the archive commit, merging, and re-archiving, never by hand. Then run the named tests again.\n\n"
                  + findings.strip() + "\n")
    return common.render("worker-brief.md", NUMBER=str(number), REPO=cfg.slug, TITLE=issue["title"],
                         WORKTREE=str(worktree), BRANCH=f"wt/issue-{number}", BASE=cfg.base, PR_LINE=pr_line,
                         FRAGMENT_RULE=fragment, REWORK=rework, DECISIONS=decisions,
                         BODY=(issue.get("body") or "").strip())


# --- the build before every push: a branch whose projects do not compile is never pushed (#856: CS0103 in a new
# test file, pushed because the worker built only the project it changed, not the test project) ---

# the build could not run, whatever file the line names: no restore output, no feed, no SDK (MSBuild's resolver,
# global.json's version not installed, a target the SDK does not know) — the lane's, never a compile error
CANNOT_RUN_CODES = frozenset({"NETSDK1004", "NETSDK1005", "NU1301", "MSB4236", "NETSDK1141", "NETSDK1045"})
BUILD_FIX_ROUNDS = 2  # how often the same session gets its compile errors back before the run ends unpushed
BUILD_TIMEOUT = 300
BUILD_ERROR = re.compile(r"^\s*(?:/.*?/)?(?P<where>[^\s(:]+\.(?:cs|csproj|props|targets|fs|vb)(?:\([0-9,]+\))?)"
                         r"\s*:\s*error\s+(?P<code>[A-Z]+[0-9]+)\s*:\s*(?P<what>.*?)(?:\s+\[[^\]]*\])?\s*$")


class BuildCannotRun(LaneError):
    """The build gate could not build at all (lunate-lane#118): no SDK, a failed restore, a timeout. The lane's
    setup failed, not the worker — the run ends as a launch failure, and nothing is pushed."""


def touched_projects(cfg: common.Config, worktree: pathlib.Path) -> list[str]:
    """The projects (`.csproj`, relative to the worktree) holding a file the branch changes against the base — the
    nearest project above each changed path, test projects under tests/ included."""
    changed = common.wt_git(cfg, worktree, "diff", "--name-only", f"origin/{cfg.base}...HEAD").splitlines()
    found: set = set()
    for name in changed:
        path = worktree / name
        if name.endswith(".csproj"):
            if path.exists():
                found.add(name)
            continue
        folder = path.parent
        while folder != worktree and worktree in folder.parents:
            if folder.is_dir():
                projects = sorted(folder.glob("*.csproj"))
                if projects:
                    found.update(str(p.relative_to(worktree)) for p in projects)
                    break
            folder = folder.parent
    return sorted(found)


def _run_build(cfg: common.Config, worktree: pathlib.Path, scratch: pathlib.Path, project: str) -> tuple[int, str]:
    """`dotnet build <project> -c Release --no-restore`, as the session would run it: in the session's sandbox and
    environment (its HOME kept, never reseeded: a session may be running), without the model credential — a build
    runs the branch's own MSBuild code. No restore: the session restored already, and a restore started by the
    lane hung for 5 minutes in the sandbox (#856's round 3, 14:49–15:05); a project never restored answers
    NETSDK1004, which is no compile error but a build that could not run (lunate-lane#118)."""
    env = harness.session_env(cfg, scratch, fresh_home=False)
    env.pop(cfg.harness["credential_env"], None)
    command = harness.sandboxed(["dotnet", "build", project, "-c", "Release", "--no-restore", "-nodeReuse:false",
                                 "-p:UseSharedCompilation=false", "-nologo", "-v:quiet", "-clp:ErrorsOnly"],
                                harness.write_profile(cfg, scratch, worktree=worktree, branch=None))
    try:
        done = subprocess.run(command, cwd=str(worktree), env=env, capture_output=True, text=True,
                              timeout=BUILD_TIMEOUT, start_new_session=True)
    except subprocess.TimeoutExpired:
        return 124, f"the build of {project} did not finish in {BUILD_TIMEOUT}s"
    except OSError as exc:
        return 127, f"the build of {project} could not be started ({exc.__class__.__name__}: {exc})"
    return done.returncode, (done.stdout or "") + (done.stderr or "")


def build_errors(cfg: common.Config, worktree: pathlib.Path, scratch: pathlib.Path, job: str = "") -> list[str]:
    """Build every touched project; the compile errors, one line each (`file(line,col): error CS0103: …`, the path
    relative to the worktree), or [] when everything builds. A build that fails with no compile error — it could
    not run: no SDK, a restore that failed or never finished, a timeout — raises BuildCannotRun: never a push
    (lunate-lane#118: with global.json's SDK missing, #1190–#1194 went out with no local build)."""
    if not cfg.harness.get("build_gate", False):  # off until the sandboxed build stops hanging (lane.json)
        return []
    errors: list = []
    for project in touched_projects(cfg, worktree):
        rc, output = _run_build(cfg, worktree, scratch, project)
        if rc == 0:
            continue
        lines, cannot = [], []
        for raw in output.splitlines():
            match = BUILD_ERROR.match(raw.replace(str(worktree) + "/", ""))
            if match and match["code"] in CANNOT_RUN_CODES:
                cannot.append(f"error {match['code']}: {match['what']}")
            elif match:
                lines.append(f"{match['where']}: error {match['code']}: {match['what']}")
        if cannot or not lines:
            tail = " | ".join(cannot[:1] or [line.strip() for line in output.strip().splitlines()
                                             if line.strip()][-3:])[:300] or "no output"
            common.log(job or "worker", f"the build of {project} could not run ({rc}) — not a compile error: "
                                        f"nothing is pushed, a launch failure: {tail}")
            raise BuildCannotRun(f"{harness.BUILD_CANNOT_RUN}: {project} ({rc}): {tail}")
        errors.extend(line for line in dict.fromkeys(lines) if line not in errors)
    return errors[:40]


def build_fix_prompt(errors: list[str]) -> str:
    return ("The lane built the projects your branch changes before pushing it, and the build failed. Nothing was "
            "pushed. Fix these compile errors, build each project yourself (`dotnet build <project> -c Release "
            "-nodeReuse:false`, the test project too), and commit the fix — the lane builds again before it pushes:\n\n"
            + "\n".join(f"- {line}" for line in errors)
            + "\n\nThen end the session with your report, as before.")


def problems(cfg: common.Config, outcome: harness.Outcome, worktree: pathlib.Path, start_head: str,
             resume: bool = False) -> list[str]:
    """Why a finished session is not clean. rc=0 only says the process exited. A `resume` of an orphaned draft
    may end with no new commit: its work can be complete already."""
    found = []
    if outcome.stalled:
        found.append(f"the lane stopped the session after {outcome.elapsed}s: "
                     + (outcome.stop_reason or "it stalled or passed its time cap"))
    elif outcome.rc != 0:
        found.append(f"the session exited with {outcome.rc}")
    if outcome.leaked_markup:
        found.append("the session's last message is tool-call markup, not a report")
    if common.wt_git(cfg, worktree, "status", "--porcelain"):
        found.append("the session left uncommitted changes in the worktree")
    if not resume and common.wt_git(cfg, worktree, "rev-parse", "HEAD") == start_head:
        found.append("the session made no new commit")
    return found


def start_at_head(cfg: common.Config, worktree: pathlib.Path, number: int, pr: int, job: str) -> str:
    """A rework starts from exactly the pull request's head. Uncommitted and untracked changes are archived to
    `<state>/retired/<card>-<time>.tar.gz`; commits only this worktree has are kept under
    `refs/lane/retired/issue-<card>-<time>`; then the worktree is reset to the head, and that is logged. Returns
    what was done ('' when it already was at the head and clean)."""
    head = github.pull(cfg, pr).head
    with common.checkout_lock():
        common.git(cfg.checkout, "fetch", "-q", "origin", head)
    local = common.wt_git(cfg, worktree, "rev-parse", "HEAD")
    dirty = common.wt_git(cfg, worktree, "status", "--porcelain", "-z", "--untracked-files=all")
    if local == head and not dirty:
        return ""
    stamp = time.strftime("%Y%m%dT%H%M%S")
    done = []
    if dirty:
        archive = common.state_dir("retired") / f"{number}-{stamp}.tar.gz"
        listed = (common.wt_git(cfg, worktree, "ls-files", "-z", "--modified", "--others", "--exclude-standard")
                  + "\0" + common.wt_git(cfg, worktree, "diff", "--cached", "--name-only", "-z"))
        paths = sorted({name for name in listed.split("\0") if name})
        try:
            with tarfile.open(archive, "w:gz") as tar:
                for name in paths:
                    if (worktree / name).exists() or (worktree / name).is_symlink():
                        tar.add(worktree / name, arcname=name, recursive=False)
        except OSError as exc:
            raise common.StateError(f"the uncommitted changes of {worktree} could not be archived: {exc}") from exc
        done.append(f"{len(paths)} uncommitted or untracked path(s) archived to {archive}")
    if local != head and not is_ancestor(cfg.checkout, local, head):
        ref = f"refs/lane/retired/issue-{number}-{stamp}"
        common.git(cfg.checkout, "update-ref", ref, local)
        done.append(f"its commits not on #{pr} kept at {ref} ({local[:9]})")
    common.wt_git(cfg, worktree, "reset", "-q", "--hard", head)
    common.wt_git(cfg, worktree, "clean", "-q", "-fd")
    what = (f"the worktree was at {local[:9]}" + (" with uncommitted changes" if dirty else "")
            + f", not #{pr}'s head {head[:9]}: " + "; ".join(done + [f"reset to {head[:9]}"]))
    common.log(job, what)
    return what



def fragment_hold(cfg: common.Config, worktree: pathlib.Path) -> tuple[str, str] | None:
    """(the fragment, why it is held) when the branch adds a changelog fragment while a release holds them, else
    None. The fragments are those the branch adds against origin/<base>; the hold is `release.holding_fragments`."""
    added = common.wt_git(cfg, worktree, "diff", "--name-only", "--diff-filter=A", f"origin/{cfg.base}...HEAD",
                          "--", "changes/")
    fragments = sorted(line.strip() for line in added.splitlines() if release.FRAGMENT.match(line.strip()))
    if not fragments:
        return None
    held = release.holding_fragments(cfg)
    return (", ".join(fragments), held) if held else None


def drive(cfg: common.Config, number: int, rework_pr: int | None) -> int:
    job = f"worker-{number}"
    worktree = prepare_worktree(cfg, number)
    if rework_pr:  # exactly the pull request's head: no leftovers of an earlier round, no local-only commits
        start_at_head(cfg, worktree, number, rework_pr, job)
    issue = dispatch_card.card(cfg.checkout, number)
    findings, resume = rework_brief(cfg, rework_pr, worktree) if rework_pr else ("", False)
    decision, decided = decision_only(cfg, rework_pr) if rework_pr else ("", None)
    if decided is not None:
        # only a Decision: it stays ready, unarmed (the reviewer skips it while this worker runs), and the run may
        # answer it with no code change (lunate-lane#104)
        open_pr.disarm(rework_pr, decided.node_id)
        findings += "\n\n" + NO_CHANGE_BRIEF
        common.log(job, f"#{rework_pr} stays ready, auto-merge off: a Decision newer than {decided.head[:8]} is the "
                        f"only reason for this run — {decision[:120]}")
    elif rework_pr:
        # back to draft before the session: CI's heavy legs and the reviewer wait for the clean finish (#5)
        open_pr.return_to_draft(f"wt/issue-{number}", rework_pr)
        rounds = harness.rework_rounds(number, rework_pr)  # counted before this run started (feed, main)
        common.log(job, f"#{rework_pr} is a draft again for rework round {rounds} of {harness.cap('reworks')}, "
                        "auto-merge off")
    scratch = common.state_dir("scratch", f"issue-{number}")
    pr_file = scratch / "pr-number"
    try:
        pr_file.unlink(missing_ok=True)
        if rework_pr:
            pr_file.write_text(str(rework_pr))
    except OSError as exc:
        raise common.StateError(f"the pull request number file {pr_file} could not be written: {exc}") from exc
    text = brief(cfg, issue, worktree, rework_pr, findings, has_fragments(cfg, cfg.checkout),
                 github.decisions_section(github.decisions_for(cfg, number)))
    start_head = common.wt_git(cfg, worktree, "rev-parse", "HEAD")
    opened: dict = {"pr": rework_pr, "tried": False, "built": ""}

    def open_early() -> None:
        if opened["pr"] is not None or opened["tried"]:
            return
        try:
            head = common.wt_git(cfg, worktree, "rev-parse", "HEAD")
            if head == start_head or head == opened["built"]:
                return
            opened["built"] = head
            failing = build_errors(cfg, worktree, scratch, job)
            if failing:  # never pushed: tried again when the session commits again
                common.log(job, f"not opened at {head[:9]}: the build fails ({len(failing)} error(s), first: "
                                f"{failing[0][:160]})")
                return
            opened["tried"] = True  # one attempt; the end of the session tries again and fails loudly
            opened["pr"] = dispatch_card.dispatch(cfg.checkout, number, arm=False,
                                                  known=(harness.read_credential(cfg),))["number"]
            try:
                pr_file.write_text(str(opened["pr"]))
            except OSError as exc:
                raise common.StateError(f"#{opened['pr']} opened, but {pr_file} could not be written: {exc}") from exc
            common.log(job, f"opened #{opened['pr']} at the first commit, auto-merge not armed yet")
        except BuildCannotRun:  # stops the session (run_session kills it and re-raises): never a push
            raise
        except LaneError as exc:
            common.log(job, f"could not open the pull request at the first commit — {exc}")

    session_log = common.state_dir("sessions") / f"issue-{number}-{os.getpid()}.jsonl"
    use = harness_for(cfg, number, issue, job)
    common.log(job, f"session on {cfg.worker_model} via {use}" + (f", rework of #{rework_pr}" if rework_pr else ""))
    driver = os.getpid()
    session = dict(cfg=cfg, model=cfg.worker_model, worktree=worktree, scratch=scratch, log_path=session_log,
                   extra_env={"LANE_PR_FILE": str(pr_file)}, on_tick=open_early, branch=f"wt/issue-{number}",
                   on_start=lambda pgid, sid: harness.note_session(number, driver, pgid, sid), harness=use)
    before = harness.attempts(number)
    charged = before["charged"]  # what this run cost: handed back if it answers with no change
    launches = before["launch_failures"]  # continued if the sandbox refuses its commit (lunate-lane#111)
    harness.note_launched(number)  # from here a failure is the run's own; before it, the launch's (#1061)
    failing: list = []
    cannot_build = ""  # the build could not run (lunate-lane#118): a launch failure, nothing pushed
    try:
        try:
            outcome = harness.run_session(prompt=text, **session)
        except harness.HarnessError as exc:
            if use == harness.LUNATE:  # failed in setup: the next attempt runs on Pi
                harness.note_fallback(number, f"Lunate failed in setup: {exc}")
            raise
        for round_no in range(1, BUILD_FIX_ROUNDS + 2):
            if not rework_pr and common.wt_git(cfg, worktree, "rev-parse", "HEAD") == start_head:
                break  # a new card with no commit: nothing to push, nothing to build
            # a rework builds its head even without a new commit: a head that does not compile goes back to the session
            failing = build_errors(cfg, worktree, scratch, job)
            if not failing or round_no > BUILD_FIX_ROUNDS or outcome.stalled or outcome.rc != 0:
                break
            common.log(job, f"the build fails before the push ({len(failing)} error(s), first: {failing[0][:160]}) — "
                            f"back to the same session to fix it (round {round_no} of {BUILD_FIX_ROUNDS})")
            outcome = harness.run_session(prompt=build_fix_prompt(failing), session_id=outcome.session_id or None,
                                          **session)
    except BuildCannotRun as exc:  # at the early open (the session was stopped) or at the gate after it
        cannot_build = str(exc)
    if cannot_build:
        return build_cannot_run(cfg, number, worktree, rework_pr, cannot_build, charged, launches, job)
    new_commit = common.wt_git(cfg, worktree, "rev-parse", "HEAD") != start_head
    if use == harness.LUNATE and not new_commit:
        harness.note_fallback(number, f"the Lunate session ended without a commit ({harness.describe_rc(outcome.rc)}"
                                      + (", stalled" if outcome.stalled else "") + ")")
    kind = ("send-back" if "### The reviewer requested changes" in findings else "rework") if rework_pr else "new"
    try:
        spend = harness.session_spend(session_log)
    except harness.HarnessError:
        spend = None
    harness.note_session_stat(harness=use, card=number, pr=rework_pr or opened["pr"], kind=kind,
                              new_commit=new_commit, spend=spend, rc=outcome.rc, stalled=outcome.stalled,
                              model=cfg.worker_model)
    return finish(cfg, number, worktree, outcome, start_head, session_log, resume, failing,
                  decision=decision, rework_pr=rework_pr, charged=charged, launches=launches)


def harness_for(cfg: common.Config, number: int, issue: dict, job: str) -> str:
    """Pi, unless the card carries the Lunate label (`harness.lunate_label`, lane/harness-lunate). A Lunate session
    that failed in setup or ended without a commit sends the card's next attempt to Pi, once: logged
    `fallback to pi: <reason>`; the attempt after that is on Lunate again."""
    label = cfg.harness.get("lunate_label", "lane/harness-lunate")
    labels = {str(l.get("name") if isinstance(l, dict) else l) for l in issue.get("labels") or []}
    if label not in labels:
        return harness.PI
    reason = harness.take_fallback(number)
    if reason:
        common.log(job, f"fallback to pi: {reason}")
        return harness.PI
    return harness.LUNATE


def person_reason(cfg: common.Config, report: str, root: pathlib.Path | None = None) -> str | None:
    """The worker's `NEEDS-PERSON: <reason>`, if its final message has one, with anything secret-shaped in it
    redacted, as in the report itself (a path in `root`, the worktree, is not: lunate-lane#100)."""
    reason = github.needs_person(report)
    if reason is None:
        raw = github.raw_needs_person(report)
        if raw is not None:  # Maintainer steps, or evidence only after the merge: the maintainer's, not a park
            # (one that asks for nothing is not raw: `empty_needs_person`, a rework round)
            common.log("worker", "NEEDS-PERSON about a maintainer step after merge is not a park — it is for the "
                                 "maintainer after the merge: " + secret_scan.redact(
                                     raw, (harness.read_credential(cfg),), root)[0][:200])
        return None
    return secret_scan.redact(reason, (harness.read_credential(cfg),), root)[0]


def finish(cfg: common.Config, number: int, worktree: pathlib.Path, outcome: harness.Outcome, start_head: str,
           session_log: pathlib.Path, resume: bool = False, build_failing: list | None = None, *,
           decision: str = "", rework_pr: int | None = None, charged: dict | None = None, launches: int = 0) -> int:
    job = f"worker-{number}"
    try:  # first, so nothing below — the refusal included — leaves work stranded off the branch (#113)
        reattach(cfg, worktree, number)
    except LaneError as exc:
        common.log(job, f"could not check the worktree for a detached HEAD — {exc}")
    try:
        refused = harness.ref_write_refused(session_log, f"wt/issue-{number}")
    except harness.HarnessError as exc:  # unreadable: the ordinary finish, which reads the log again and says so
        common.log(job, f"could not check the session for a refused ref write — {exc}")
        refused = ""
    if refused:
        return ref_refused(cfg, number, rework_pr, refused, charged or {}, launches, job)
    if build_failing:  # nothing is pushed; the run counts as idle (its count was taken at launch, never reset here)
        idle, parked_now = harness.note_run(number, False)
        common.log(job, f"not pushed: the build still fails after {BUILD_FIX_ROUNDS} fix round(s) — "
                        f"{len(build_failing)} error(s), first: {build_failing[0][:160]}"
                        + (f"; idle run {idle} of {harness.cap('idle')}" if idle else ""))
        if parked_now:
            park(cfg, number, rework_pr_of(cfg, number) or number, "idle", idle)
        return 1
    found = problems(cfg, outcome, worktree, start_head, resume)
    try:  # read before the push, for its NEEDS-PERSON; an unreadable log never holds the commits back
        report = harness.last_text(session_log).strip() or "(the session left no final message)"
    except harness.HarnessError as exc:
        report = f"(the session's final message could not be read: {exc})"
    person = None if outcome.stalled else person_reason(cfg, report, worktree)
    # a NEEDS-PERSON that asks a person for nothing (#789: "none.") is no park: never armed, and the draft goes
    # back to the worker as a review round (the feeder reads `note_no_ask`)
    empty = None if outcome.stalled or person is not None else github.empty_needs_person(report)
    if person is not None:  # the worker stopped for a person: never armed, and the card parks at once
        found.append(f"the worker says it needs a person: {person}")
    elif empty is not None:
        found.append(f"the worker ended on `{empty}`, which asks a person for nothing — no reason to stop: finish "
                     "the card, or name exactly what a person must decide or supply")
    why = None if outcome.stalled else github.no_change_reason(report)
    if decision and rework_pr and why and person is None and empty is None \
            and found == ["the session made no new commit"]:
        answered = answer_no_change(cfg, number, rework_pr, start_head, decision, why, report, outcome, charged or {},
                                    root=worktree)
        if answered is not None:
            return answered
    idle, parked_now = harness.note_run(number, common.wt_git(cfg, worktree, "rev-parse", "HEAD") != start_head)
    commits = dispatch_card._count(cfg.checkout, f"wt/issue-{number}")
    if idle and commits and harness.attempts(number)["push"]:
        # an earlier run's commits never reached GitHub: this run had nothing new to add, and whether it is idle
        # is settled by the push below (a failure hands the count back: note_push_failure)
        common.log(job, f"no new commit, on {commits} commit(s) an earlier push could not deliver — idle run "
                        f"{idle} of {harness.cap('idle')} unless the push fails again")
    elif idle:
        common.log(job, f"no new commit — idle run {idle} of {harness.cap('idle')}")
    if commits == 0:
        common.log(job, "the session ended with no commits — no pull request. " + "; ".join(found))
        if person is not None:
            park_for_person(cfg, number, number, person)
        elif parked_now:
            park(cfg, number, number, "idle", idle)
        return 1
    not_ready = ""
    # a slice started before its predecessor: pushed and marked ready like any clean finish, but never armed while
    # its card waits on an open issue — the feeder enqueues it once it is approved after they close
    blockers = github.open_blockers(cfg, number)
    if blockers:
        common.log(job, f"card #{number} {github.waits_line(blockers)} — the pull request is left unarmed")
    # a fragment armed now lands the moment the reviewer approves, past the feeder's hold (lunate#1014 merged while
    # 0.6.0's fix #1012 was open): left unarmed, and the feeder enqueues it once the release has merged
    held = fragment_hold(cfg, worktree)
    if held:
        common.log(job, f"the branch adds {held[0]} while {held[1]} — the pull request is left unarmed")
    with common.checkout_lock():  # the session may have rewritten a commit the early open already pushed
        common.git(cfg.checkout, "fetch", "-q", "origin")
        if ref_exists(cfg.checkout, f"refs/remotes/origin/wt/issue-{number}"):
            reconcile(cfg, worktree, number)
    # read again now, just before the push: a card parked while this run worked (#850 at 18:40, its run finished
    # 18:50 and armed #856) has its commits pushed, but its pull request stays a draft with auto-merge off
    data = harness.attempts(number)
    if data["parked"] and not parked_now:
        found.append(f"card #{number} was parked while this run worked ({data['reason'] or 'parked'}) — its commits "
                     "are pushed, the pull request stays a draft with auto-merge off")
        common.log(job, found[-1])
    try:
        result = dispatch_card.dispatch(cfg.checkout, number, arm=not found and not blockers and not held,
                                        known=(harness.read_credential(cfg),))
    except open_pr.ReadyRunError as exc:
        # pushed and marked ready, but CI never ran it as ready: left unarmed, and parked by name below
        not_ready = str(exc)
        common.log(job, f"#{exc.number} — {not_ready}")
        found.append(not_ready)
        result = {"number": exc.number, "auto_merge": "not armed"}
    except open_pr.PushError as exc:
        return push_failed(cfg, number, rework_pr_of(cfg, number), str(exc), bool(idle), parked_now, job)
    except open_pr.SecretFound as exc:
        # nothing was pushed; the card stops here until a person looks (#12). The kind, never the value.
        common.log(job, f"secret scan: {exc}")
        if harness.park(number, "secret"):
            park(cfg, number, rework_pr_of(cfg, number) or number, "secret",
                 detail=f"the secret scan before the push found something shaped like a {exc.kind} in the "
                        f"{exc.location}; nothing was pushed, and the worktree is kept until the card is unparked")
        return 1
    harness.note_pushed(number)
    head = common.wt_git(cfg, worktree, "rev-parse", "HEAD")[:9]
    lines = [f"**Worker session** on `{cfg.worker_model}` at `{head}`, {outcome.elapsed // 60} min."]
    if not_ready:
        lines.append(f"**Marked ready, but not armed:** {not_ready}.")
    elif found:
        lines.append(f"**Incomplete — the pull request stays a draft and auto-merge is {result['auto_merge']}:** "
                     + "; ".join(found) + ".")
    report, kinds = secret_scan.redact(report, (harness.read_credential(cfg),), worktree)
    if outcome.stalled:  # the session never wrote a report: its last output is a raw tail, kept out of the comment
        common.log(job, f"the session was stopped; its last output, not posted (full session log {session_log}):\n"
                        + report[-STOPPED_TAIL:])
        lines.append("\n" + stopped_summary(cfg, worktree, outcome))
    else:
        for kind in kinds:  # each span is replaced, the rest is posted; the full message stays in the local log
            common.log(job, f"the session's final message holds something shaped like a {kind} — redacted before "
                            f"posting; the full message stays in {session_log}")
        lines.append("\n" + report)
    open_pr.comment(result["number"], "\n".join(lines)[:COMMENT_LIMIT])
    method = (f" (queue {result['queue_method']}, GitHub records {result.get('merge_method') or 'none'})"
              if result.get("queue_method") else "")
    common.log(job, f"#{result['number']} pushed at {head}, auto-merge {result['auto_merge']}{method}"
               + (f" — {'; '.join(found)}" if found else ""))
    if person is not None:
        park_for_person(cfg, number, result["number"], person)
    elif empty is not None:
        harness.note_no_ask(number, result["number"])
        common.log(job, f"#{result['number']} goes back to a worker as a rework round — `{empty}` asks a person for "
                        "nothing; the card is not parked")
    elif not_ready:
        if harness.park(number, "ready", not_ready):
            park(cfg, number, result["number"], "ready", detail=not_ready)
    elif parked_now:
        park(cfg, number, result["number"], "idle", idle)
    return 1 if found else 0


def answer_no_change(cfg: common.Config, number: int, pr: int, start_head: str, decision: str, why: str,
                     report: str, outcome: harness.Outcome, charged: dict,
                     root: pathlib.Path | None = None) -> int | None:
    """A rework whose only reason was a Decision ended with `NO-CHANGE-REQUIRED: <why>` and no commit
    (lunate-lane#104): post that on the pull request, citing the Decision, and request a re-review — the reviewer
    bot's standing review on the head is dismissed, so the review tick reviews it again. The run's fix round and
    idle run are handed back: it is no rework round, and the pull request was never made a draft. The feeder reads
    the comment (`github.decision_answer`): no rework, still not enqueued until a review newer than the Decision.
    None when the pull request moved, or the card was parked, while the run worked: the ordinary finish then."""
    job = f"worker-{number}"
    p = github.pull(cfg, pr)
    if p.state != "OPEN" or p.draft or p.head != start_head:
        common.log(job, f"NO-CHANGE-REQUIRED not posted: #{pr} is no longer open and ready at {start_head[:8]}")
        return None
    if harness.attempts(number)["parked"]:
        common.log(job, f"NO-CHANGE-REQUIRED not posted: card #{number} was parked while this run worked")
        return None
    known = (harness.read_credential(cfg),)
    why, _ = secret_scan.redact(why, known, root)
    report, kinds = secret_scan.redact(report, known, root)
    for kind in kinds:
        common.log(job, f"the session's final message holds something shaped like a {kind} — redacted before posting")
    open_pr.comment(pr, "\n".join([
        f"**Worker session** on `{cfg.worker_model}` at `{start_head[:9]}`, {outcome.elapsed // 60} min.",
        f"\n{github.NO_CHANGE} for the card's Decision newer than this head:\n\n> {decision[:600]}\n\n"
        f"{why}\n\nNothing was pushed and the pull request stays ready. A re-review is requested: the lane reviews "
        "this head again, and it is enqueued only once approved after the Decision.",
        "\n" + report])[:COMMENT_LIMIT])
    message = f"Re-review requested: the worker answered the Decision with no code change at {start_head[:8]}"
    try:
        dismissed = review.dismiss_standing(cfg, pr, start_head, identity.installation_token("reviewer"), message)
    except LaneError as exc:
        common.log(job, f"#{pr}: NO-CHANGE-REQUIRED posted, but the bot's review on {start_head[:8]} could not be "
                        f"dismissed for a re-review — {exc}")
        dismissed = None
    harness.note_no_change(number, charged)
    common.log(job, f"#{pr}: no code change required for its Decision — posted, "
                    + ("re-review requested" + (f" (dismissed {', '.join(map(str, dismissed))})" if dismissed else "")
                       if dismissed is not None else "re-review NOT requested")
                    + "; not a rework round, the pull request stays ready")
    return 0 if dismissed is not None else 1


STOPPED_TAIL = 2000  # how much of a stopped session's last output goes to the worker log


def stopped_summary(cfg: common.Config, worktree: pathlib.Path, outcome: harness.Outcome) -> str:
    """The lane's own report for a session it stopped. Such a session wrote no report, and its last output
    (a tool result, a traceback, a half-sentence) is no account of the work, so it goes only to the log."""
    why = outcome.stop_reason or "it stalled or passed its time cap"
    changed = [line for line in common.wt_git(cfg, worktree, "status", "--porcelain").splitlines() if line.strip()]
    last = common.wt_git(cfg, worktree, "log", "-1", "--format=%h %s")
    return "\n".join([
        f"**Stopped by the lane** after {outcome.elapsed}s: {why}. The session wrote no report; its last output "
        "is kept in the lane's log, not posted here.",
        f"- Uncommitted changes: {len(changed)} path(s), kept in the card's worktree; the next run archives them "
        "under the lane's `retired/` and starts from this pull request's head" if changed
        else "- Uncommitted changes: none",
        f"- Last commit: `{last}`",
    ])


def park_for_person(cfg: common.Config, card: int, target: int, reason: str) -> None:
    """The worker wrote NEEDS-PERSON: park the card now, with its reason, whatever the counters say — unless it only
    says another pull request or card must merge first: then the card waits on it (blocked-by), or, when that has
    merged already, the feeder takes the draft up again."""
    if parked.defer(cfg, card, reason, f"worker-{card}") != parked.PARK:
        return
    if harness.park(card, "person", reason):
        park(cfg, card, target, "person", detail=f"the worker says it needs a person: {reason}")


PARK_WHY = {
    "idle": "{n} worker runs in a row ended with no new commit (cap: {cap})",
    "reworks": "it went back to a worker {n} times (cap: {cap}) and is still not ready",
    "fixes": "it went back to a worker {n} times for a conflict, a red check or an unfinished draft (cap: {cap}) "
             "and is still not ready",
}


PARK_ADVICE = {
    "default": "split or clarify the card, or push a fix",
    "person": "make the decision or supply what the reason names, on the card or the pull request",
    "ready": "the pull request is ready with auto-merge off; convert it to a draft and mark it ready again, and "
             "check that CI starts a run that sees it as ready",
    "launch": "fix what the reason names on the lane host (another worktree holding the branch, a fetch that "
              "fails), then unpark it",
    "blocker": "the worker keeps missing the same acceptance check: clarify or split it, move it to the card's "
               "Maintainer steps if no pull request can deliver it, or push a fix",
    "push": "fix what the reason names on the lane host (the checkout, the push mirror, the token); the commits "
            "are in the card's worktree and the next run pushes them — then unpark it",
}


def rework_pr_of(cfg: common.Config, card: int) -> int | None:
    """The card's open pull request, from the worker record or the pr-number file the run wrote, if any."""
    path = cfg.state / "scratch" / f"issue-{card}" / "pr-number"
    try:
        text = path.read_text().strip() if path.exists() else ""
    except OSError as exc:
        raise common.StateError(f"{path} could not be read: {exc}") from exc
    return int(text) if text.isdigit() else None


def park(cfg: common.Config, card: int, target: int, why: str, n: int = 0, detail: str = "") -> None:
    """Say, once, on the pull request (or the issue when there is none), that the lane stops working this card."""
    cap = harness.cap(why) if why in ("idle", "reworks", "fixes") else 0
    reason = PARK_WHY[why].format(n=n, cap=cap) if why in PARK_WHY else detail
    open_pr.comment(target, (
        f"**Lane: card #{card} is parked.** {reason[:1].upper() + reason[1:].rstrip('.')}. The feeder will not start "
        f"or rework it again. It needs a person: {PARK_ADVICE.get(why, PARK_ADVICE['default'])}. To let the lane "
        f"pick it up again, run `scripts/lane.py unpark {card} --reason '...'` on the lane host."))
    label = {"idle": f"after {n} idle runs", "reworks": f"after {n} rework rounds",
             "fixes": f"after {n} fix reworks"}.get(why, f"({why})")
    common.log(f"worker-{card}", f"parked {label} — commented on #{target}")
    parked.flag(cfg, card, target if target != card else None, job=f"worker-{card}")


def push_failed(cfg: common.Config, card: int, rework_pr: int | None, reason: str, counted_idle: bool,
                parked_now: bool, job: str) -> int:
    """The worker's commits could not be pushed (#1087): an infra failure, not an idle run and not a death. The
    commits stay in the worktree for the next run's push; after PUSH_LIMIT in a row the card is parked as
    "push failing: <reason>"."""
    n = harness.note_push_failure(card, reason, counted_idle, parked_now)
    if rework_pr and harness.release_ejection_rework(rework_pr):  # nothing reached GitHub (lunate-lane#115)
        common.log(job, f"#{rework_pr}'s queue failure is handed back: the next tick reworks it again")
    common.log(job, f"PUSH FAILED ({n} in a row, cap: {harness.cap('push')}) — the commits stay in the worktree; "
                    f"not counted as an idle run: push failing: {reason}")
    if harness.at_cap("push", n):
        first = harness.attempts(card)["push"]
        if harness.park(card, "push", first):
            common.log(job, f"parked after {n} push failures in a row — push failing: {first}")
            park(cfg, card, rework_pr or card, "push",
                 detail=f"{n} pushes in a row failed after the worker made its commits — push failing: {first}")
    return 1


def ref_refused(cfg: common.Config, card: int, rework_pr: int | None, refused: str, charged: dict,
                launches: int, job: str) -> int:
    """The sandbox refused the session's commit (lunate-lane#111: a packed `refs/heads/wt/` it may not recreate).
    The lane's setup failed, not the worker: a launch failure, as one before the session (#1061) — no idle run, no
    rework round or fix, and a NEEDS-PERSON the worker wrote about it parks nothing. Nothing is pushed; the worktree
    and whatever the session left in it are kept for the next run. `launches`: the launch failures in a row before
    this session started (`note_launched` cleared them), continued here; parked as "launch failing" at the cap."""
    reason = f"{harness.REF_REFUSED}: {refused}"
    n = harness.note_ref_refused(card, charged, reason, launches)
    common.log(job, f"LAUNCH FAILED in the session ({n} in a row, cap: {harness.cap('launch')}) — not counted as a "
                    f"run or a rework round, nothing pushed, the worktree is kept: {reason}")
    if harness.at_cap("launch", n):
        park_launch(cfg, card, rework_pr, n, job)
    return 1


def build_cannot_run(cfg: common.Config, card: int, worktree: pathlib.Path, rework_pr: int | None, reason: str,
                     charged: dict, launches: int, job: str) -> int:
    """The build gate could not build at all (lunate-lane#118: global.json's SDK missing, so #1190–#1194 were
    pushed with no local build). As a refused ref write: a launch failure though the session ran — nothing pushed,
    the worktree kept, no idle run, rework round or fix, a queue-failure record handed back; parked as "launch
    failing" at the cap."""
    try:  # a session stopped at its first commit may have left a detached HEAD (#113)
        reattach(cfg, worktree, card)
    except LaneError as exc:
        common.log(job, f"could not check the worktree for a detached HEAD — {exc}")
    n = harness.note_ref_refused(card, charged, reason, launches)
    common.log(job, f"LAUNCH FAILED: the build could not run ({n} in a row, cap: {harness.cap('launch')}) — not "
                    f"counted as a run or a rework round, nothing pushed, the worktree is kept: {reason}")
    if harness.at_cap("launch", n):
        park_launch(cfg, card, rework_pr, n, job)
    return 1


def park_launch(cfg: common.Config | None, card: int, rework_pr: int | None, n: int, job: str) -> None:
    """Park a card whose launches failed `n` times in a row (#1061): a parked card frees its WIP slot and its area,
    so one broken setup does not hold up its whole area. The digest reads "launch failing: <reason>"."""
    try:
        reason = harness.attempts(card)["launch"]
        if not harness.park(card, "launch", reason):
            return
        common.log(job, f"parked after {n} launch failures in a row — launch failing: {reason}")
        if cfg is not None:
            target = rework_pr or rework_pr_of(cfg, card) or card
            when = ("failed: the sandbox refused the session's commit" if reason.startswith(harness.REF_REFUSED)
                    else "failed: the lane could not build the branch" if reason.startswith(harness.BUILD_CANNOT_RUN)
                    else "failed before a session started")
            park(cfg, card, target, "launch", detail=f"{n} launches in a row {when} — launch failing: {reason}")
    except LaneError as exc:
        common.log(job, f"FAILED — the launch-failure park could not be completed: {exc}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--issue", type=int, required=True)
    parser.add_argument("--rework", type=int, help="the pull request whose requested changes to address")
    args = parser.parse_args()
    job, pid = f"worker-{args.issue}", os.getpid()
    harness.exit_on_signals()
    cfg = None
    try:
        cfg = common.config()
        live = harness.live_pid(args.issue)
        if live not in (None, pid):
            common.log(job, f"worker {live} is already running this card — leaving")
            return 1
        if live is None:  # started by hand rather than by the feeder, which records the worker itself
            harness.note_attempt(args.issue)  # the feeder counts its own launches; a hand-started one counts here
            if args.rework:
                harness.note_rework(args.issue, args.rework)
            labels = [label["name"] for label in dispatch_card.card(cfg.checkout, args.issue).get("labels") or []]
            harness.record_worker(args.issue, pid, cards.areas_of(labels, cfg.area_prefix), args.rework)
        try:
            return drive(cfg, args.issue, args.rework)
        except SystemExit:  # stopped by a signal (exit_on_signals): it delivered nothing either (#115); a head it
            if args.rework:  # pushed already makes the old removal history, so handing it back is harmless
                harness.release_ejection_rework(args.rework)
            raise
        finally:
            harness.clear_worker(args.issue, pid)
    except LaneError as exc:
        try:
            # before its session started — another worktree holds the branch, a fetch failed — the launch failed,
            # not the worker: its idle run and rework round are handed back, and the digest says why (#1061)
            launch = harness.note_launch_failure(args.issue, str(exc))
        except LaneError as also:
            common.log(job, f"FAILED — {exc}")
            common.log(job, f"FAILED — its failure could not be recorded: {also}")
            return 1
        if launch:
            common.log(job, f"LAUNCH FAILED before the session started ({launch} in a row, cap: "
                            f"{harness.cap('launch')}) — not counted as a run or a rework round: {exc}")
            if harness.at_cap("launch", launch):
                park_launch(cfg, args.issue, args.rework, launch, job)
            return 1
        common.log(job, f"FAILED — {exc}")
        try:
            harness.note_death(args.issue, str(exc))
            if args.rework:  # a run that died delivered nothing: its queue failure is reworked again (#115)
                harness.release_ejection_rework(args.rework)
        except LaneError as also:
            common.log(job, f"FAILED — its death could not be recorded: {also}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
