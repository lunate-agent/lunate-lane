"""What the feeder tidies after its launches (#13): finished cards' worktrees and branches, the lane's logs, and
review sessions a killed run left behind.

    finished  a card whose lane pull request (`wt/issue-<n>`) is merged or closed, with none open and no worker
              running: its worktree under <state>/worktrees, its local branch and its scratch directory go
    logs      a log over LOG_LIMIT bytes is rotated to .1 … .LOG_KEEP; session event logs older than
              SESSION_DAYS days are deleted
    reviews   a review whose driver is dead: its session is killed and its worktree removed (harness.reap_reviews)

Only what the lane made is touched: worktrees under its state directory and `wt/issue-<n>` branches.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import time

from scripts import common, github, harness, review
from scripts.common import GhError, StateError

LOG_LIMIT = 5 * 1024 * 1024
LOG_KEEP = 3
SESSION_DAYS = 14
CARD_DIR = re.compile(r"^issue-(\d+)$")
CARD_BRANCH = re.compile(r"^wt/issue-(\d+)$")


def lane_cards(cfg: common.Config) -> set[int]:
    """Cards that have a lane worktree or a local `wt/issue-<n>` branch."""
    found = set()
    folder = common.state_dir("worktrees")
    try:
        names = [entry.name for entry in os.scandir(folder) if entry.is_dir()]
    except OSError as exc:
        raise StateError(f"the state folder {folder} could not be listed: {exc}") from exc
    found |= {int(m.group(1)) for m in map(CARD_DIR.match, names) if m}
    branches = common.git(cfg.checkout, "for-each-ref", "--format=%(refname:short)", "refs/heads/wt/")
    found |= {int(m.group(1)) for m in map(CARD_BRANCH.match, branches.splitlines()) if m}
    return found


def closed_pulls(cfg: common.Config, card: int) -> list[dict]:
    """Every pull request ever opened from `wt/issue-<card>`, with its state and its head as GitHub has it."""
    found = common.gh_json("pr", "list", "-R", cfg.slug, "--head", f"wt/issue-{card}", "--state", "all",
                           "--limit", "50", "--json", "number,state,headRefOid")
    if not isinstance(found, list) or len(found) >= 50:
        raise GhError(f"the pull requests of wt/issue-{card} came back unreadable or cut off")
    return found


def finished(cfg: common.Config, open_pulls, running: dict) -> dict:
    """card -> its merged or closed pull requests, for cards the lane is done with. Open or running is not done."""
    carried = {p.card for p in open_pulls if p.card is not None} | {
        int(m.group(1)) for p in open_pulls for m in [CARD_BRANCH.match(p.branch)] if m}
    done = {}
    for card in sorted(lane_cards(cfg) - carried - set(running)):
        pulls = closed_pulls(cfg, card)
        if pulls and all(p.get("state") in ("MERGED", "CLOSED") for p in pulls):
            done[card] = pulls
    return done


def unsafe(cfg: common.Config, card: int, pulls: list) -> str | None:
    """Why removing the card's worktree and branch would lose work, or None (review of #17, item 4).

    Uncommitted or untracked changes in the worktree, or a commit on the branch that is on no origin ref and is
    no pull request's head as GitHub has it (a squash-merged branch whose remote was deleted is still covered by
    its pull request's head). What cannot be checked is unsafe too.
    """
    path = common.state_dir("worktrees") / f"issue-{card}"
    branch = f"refs/heads/wt/issue-{card}"
    try:
        if (path / ".git").exists() and common.wt_git(cfg, path, "status", "--porcelain", "--untracked-files=all"):
            return "uncommitted or untracked changes in its worktree"
        if not common.git(cfg.checkout, "for-each-ref", "--format=%(refname)", branch):
            return None
        heads = [str(p["headRefOid"]) for p in pulls if p.get("headRefOid")]
        ahead = common.git(cfg.checkout, "rev-list", branch, "--not", "--remotes=origin", *heads)
    except common.GitError as exc:
        return f"its work could not be checked ({str(exc)[:120]})"
    if ahead:
        return f"{len(ahead.splitlines())} commit(s) on wt/issue-{card} that are not on GitHub"
    return None


def remove_card(cfg: common.Config, card: int) -> list[str]:
    """Remove the card's worktree, local branch and scratch directory — without --force: git refuses a dirty
    worktree, and the branch is deleted only at the tip that was checked. Returns what was removed. Runs under the
    checkout lock: worktree remove, prune and the branch delete write the shared .git."""
    with common.checkout_lock():
        return _remove_card(cfg, card)


def _remove_card(cfg: common.Config, card: int) -> list[str]:
    removed = []
    path = common.state_dir("worktrees") / f"issue-{card}"
    if path.exists() or path.is_symlink():
        common.inside_state(path, "worktrees")
    scratch = cfg.state / "scratch" / f"issue-{card}"
    # a dev server or test host a session left must not outlive it — in the worktree, or in the scratch directory
    # (#1111's overlay server worked in scratch/issue-1111/ovl/work and survived the clean-up of 11 Dec)
    for folder, area in ((path, "worktrees"), (scratch, "scratch")):
        if folder.is_dir() and not folder.is_symlink():
            common.inside_state(folder, area)
            removed += [f"process {p}" for p in harness.stop_processes_in(folder)]
    if (path / ".git").exists():
        common.git(cfg.checkout, "worktree", "remove", str(path))
        removed.append(f"worktree {path}")
    elif path.exists():
        _rmtree(path)
        removed.append(f"directory {path}")
    common.git(cfg.checkout, "worktree", "prune")
    branch = f"refs/heads/wt/issue-{card}"
    tip = common.git(cfg.checkout, "for-each-ref", "--format=%(objectname)", branch)
    if tip:
        common.git(cfg.checkout, "update-ref", "-d", branch, tip)
        removed.append(f"branch wt/issue-{card}")
    if scratch.exists() or scratch.is_symlink():
        _rmtree(scratch, writable=True)
        removed.append(f"scratch {scratch}")
    return removed


def _rmtree(path: pathlib.Path, writable: bool = False) -> None:
    """Remove `path`. With `writable` (a scratch directory only) everything in it is given u+rwx first: a test a
    session ran can leave a folder it cannot list or empty (scratch/issue-1164/enumcheck-dir2/packages, mode 000,
    stopped the clean-up of 13 Dec with Errno 13)."""
    common.inside_state(path, "scratch" if writable else "")
    try:
        if writable and path.is_dir() and not path.is_symlink():
            make_writable(path)
        shutil.rmtree(path)
    except OSError as exc:
        raise StateError(f"{path} could not be removed: {exc}") from exc


def make_writable(folder: pathlib.Path) -> None:
    """chmod -R u+rwx inside `folder` — never outside it: no symlink is followed or changed (chmod with
    follow_symlinks=False, every directory opened by its descriptor with O_NOFOLLOW), so a link a session left in
    scratch to somewhere else leaves that place as it was."""
    os.chmod(folder, os.lstat(folder).st_mode | 0o700, follow_symlinks=False)
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _make_writable_at(fd)
    finally:
        os.close(fd)


def _make_writable_at(fd: int) -> None:
    with os.scandir(fd) as entries:
        children = [(e.name, e.is_dir(follow_symlinks=False), e.is_file(follow_symlinks=False)) for e in entries]
    for name, is_dir, is_file in children:
        if not (is_dir or is_file):
            continue  # a symlink, socket or fifo: its own mode does not stop rmtree, and a link is never followed
        mode = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
        os.chmod(name, mode | 0o700, dir_fd=fd, follow_symlinks=False)
        if is_dir:
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            try:
                _make_writable_at(child)
            finally:
                os.close(child)


def rotate_logs(limit: int = LOG_LIMIT, keep: int = LOG_KEEP) -> list[str]:
    """Rotate every log over `limit` bytes: name.log → name.log.1 → … → name.log.<keep> (the oldest is dropped)."""
    folder = common.state_dir("logs")
    rotated = []
    try:
        logs = [pathlib.Path(e.path) for e in os.scandir(folder)
                if e.is_file() and e.name.endswith((".log", ".out")) and e.stat().st_size > limit]
        for log in sorted(logs):
            for n in range(keep - 1, 0, -1):
                older = log.with_name(f"{log.name}.{n}")
                if older.exists():
                    os.replace(older, log.with_name(f"{log.name}.{n + 1}"))
            os.replace(log, log.with_name(f"{log.name}.1"))
            rotated.append(log.name)
    except OSError as exc:
        raise StateError(f"the logs in {folder} could not be rotated: {exc}") from exc
    return rotated


def prune_sessions(days: int = SESSION_DAYS, now: float | None = None) -> int:
    """Delete Pi event logs (and their working copies) older than `days`. Returns how many went."""
    folder = common.state_dir("sessions")
    cutoff = (now or time.time()) - days * 86400
    gone = 0
    try:
        for entry in os.scandir(folder):
            if entry.is_file() and entry.name.endswith(".jsonl") and entry.stat().st_mtime < cutoff:
                os.unlink(entry.path)
                gone += 1
    except OSError as exc:
        raise StateError(f"old session logs in {folder} could not be pruned: {exc}") from exc
    return gone


def write_held(held: dict) -> None:
    """<state>/held.json: card -> why cleanup kept it, rewritten each tick, for the digest."""
    path = common.state_dir() / "held.json"
    try:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({str(k): v for k, v in sorted(held.items())}))
        os.replace(tmp, path)
    except OSError as exc:
        raise StateError(f"{path} could not be written: {exc}") from exc


def read_held() -> dict:
    path = common.state_dir() / "held.json"
    if not path.exists():
        return {}
    try:
        return {int(k): str(v) for k, v in json.loads(path.read_text()).items()}
    except (OSError, ValueError, AttributeError) as exc:
        raise StateError(f"{path} could not be read: {exc}") from exc


SECRET_KEPT = "parked for a secret — its worktree and branch are kept until it is unparked, for a person to judge"


def tidy(cfg: common.Config, job: str, open_pulls, running: dict, dry_run: bool = False) -> None:
    """Remove finished cards, prune records, rotate logs, reap dead reviews. A worktree whose processes cannot be
    stopped (harness.ProcessesError) is kept and named — in the log and the digest's "Kept by cleanup" — while
    every other card and step still runs; then one ProcessesError names each one kept."""
    held, stuck = {}, []
    parks = harness.parked_info()
    for card, pulls in finished(cfg, open_pulls, running).items():
        if (parks.get(card) or ("",))[0] == "secret":  # #798: removed 8 minutes after its secret park
            held[card] = SECRET_KEPT
            continue
        try:
            with common.checkout_lock():  # the check and the removal, as one step on the shared .git
                _tidy_card(cfg, job, card, pulls, held, dry_run)
        except harness.ProcessesError as exc:
            held[card] = f"a process in its worktree could not be stopped: {exc}"
            common.log(job, f"card #{card} is done but its worktree is kept — {exc}")
            stuck.append(f"card #{card}")
    try:
        _after_cards(cfg, job, open_pulls, held, dry_run)
    except harness.ProcessesError as exc:
        common.log(job, f"FAILED reaping dead reviews — {exc}")
        stuck.append(str(exc))
    if stuck:
        raise harness.ProcessesError("cleanup kept worktree(s) it could not empty of processes: " + "; ".join(stuck))


def _tidy_card(cfg: common.Config, job: str, card: int, pulls: list, held: dict, dry_run: bool) -> None:
    if True:
        names = ", ".join(f"#{p['number']} {str(p['state']).lower()}" for p in pulls)
        why = unsafe(cfg, card, pulls)
        if why:
            held[card] = why
            common.log(job, f"card #{card} is done ({names}) but kept — {why}; a person decides")
            return
        if dry_run:
            common.log(job, f"would remove card #{card}'s worktree and branch ({names})")
            return
        for p in pulls:
            if p.get("state") == "MERGED":
                oid, parents = github.landed_parents(cfg, int(p["number"]))
                common.log(job, f"#{p['number']} landed as {oid[:9]} with {parents} parent(s)"
                                + ("" if parents == 1 else " — NOT a squash; check the merge queue's method"))
        removed = remove_card(cfg, card)
        common.log(job, f"card #{card} is done ({names}) — removed " + (", ".join(removed) or "nothing left"))


def _after_cards(cfg: common.Config, job: str, open_pulls, held: dict, dry_run: bool) -> None:
    if dry_run:
        return
    write_held(held)
    pruned_reruns = harness.prune_reruns(p.number for p in open_pulls)
    if pruned_reruns:
        common.log(job, f"pruned {pruned_reruns} rerun record(s) of pull requests no longer open")
    pruned_requeues = harness.prune_requeues(p.number for p in open_pulls)
    if pruned_requeues:
        common.log(job, f"pruned {pruned_requeues} requeue record(s) of pull requests no longer open")
    pruned_ejections = harness.prune_ejection_reworks(p.number for p in open_pulls)
    if pruned_ejections:
        common.log(job, f"pruned {pruned_ejections} ejection rework record(s) of pull requests no longer open")
    for name in rotate_logs():
        common.log(job, f"rotated {name}")
    pruned = prune_sessions()
    if pruned:
        common.log(job, f"pruned {pruned} session log(s) older than {SESSION_DAYS} days")
    review.reap(cfg, job)
