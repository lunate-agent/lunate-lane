"""Cron job: start workers — reworks first, then the next cards of the milestone while there is room.

    .venv/bin/python scripts/feed.py            # one tick
    .venv/bin/python scripts/feed.py --dry-run  # say what would start, start nothing

Reads GitHub (the milestone's open issues, the open pull requests, the worker identity's pull requests in full)
and the running-worker records, asks `cards.plan` what to start, and starts each as a detached `worker.py`. Any
read that fails stops the tick with a named error: an unreadable count is never read as room.
"""

from __future__ import annotations

import dataclasses
import pathlib
import subprocess
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from scripts import cards, cleanup, common, github, harness, identity, open_pr, parked, plan_meter, release, worker  # noqa: E402
from scripts.common import LaneError  # noqa: E402

JOB = "feed"


def rules(cfg: common.Config) -> cards.Rules:
    return cards.Rules(cfg.wip_limit, cfg.worker_app, cfg.reviewer_app, cfg.bug_label, cfg.area_prefix,
                       cfg.decision_label, cfg.umbrella_label)


def decide(cfg: common.Config) -> tuple[list[cards.Launch], list[str]]:
    """Read everything the decision needs, then decide. Every read raises on failure."""
    launches, notes, *_ = decide_all(cfg)
    return launches, notes


def decide_all(cfg: common.Config) -> tuple[list[cards.Launch], list[str], list[github.Pull], list[github.Pull],
                                            list[github.Pull], list[github.Pull], list[github.Pull], list[github.Pull]]:
    """The launches and notes; the worker pull requests whose required checks failed for infra reasons and have
    not been rerun on their head yet (rerun once, not reworked); those to enqueue; armed ones whose card waits on
    an open issue (disarmed: a slice started before its predecessor must not land first); and approved ones the
    merge queue removed at their head for an infra reason (re-enqueued, up to `github.REQUEUE_LIMIT` per head);
    those whose bot reviews a person's approval supersedes; and drafts whose verdict was dismissed with nothing
    after it, to mark ready for a review (#1089).
    A queue removal that failed for real, or left a conflict, is a rework (`cards.plan`)."""
    # the running workers first: a worker that finishes between the two reads leaves its pull request ready, and
    # a draft read before that would look orphaned
    running = harness.running_workers()
    milestone = github.milestone_cards(cfg)
    pulls = github.open_pulls(cfg)
    worker_pulls = [github.pull(cfg, p.number) for p in pulls if p.author == cfg.worker_app]
    # the card's newest Decision, when it came after the head commit: a rework, never an enqueue first (#839) —
    # unless an approval on the head came after it (lunate-lane#96), which the log names; a worker's answer of no
    # code change (lunate-lane#104) stops the reworks but not the hold: a review is next
    triggers = {p.number: github.decision_trigger(cfg, p) for p in worker_pulls
                if p.state == "OPEN" and p.card is not None and p.card not in running}
    worker_pulls = [dataclasses.replace(p, decided_after=triggers[p.number][0],
                                        decision_answered=triggers[p.number][2]) if p.number in triggers else p
                    for p in worker_pulls]
    pins = cards.load_pins(cfg.pins)
    required = github.required_checks(cfg)
    reran, parked, reworked = harness.reran(), harness.parked_cards(), harness.ejection_reworks()
    launches, notes = cards.plan(cards=milestone, open_pulls=pulls, worker_pulls=worker_pulls, running=running,
                                 rules=rules(cfg), pins=pins, parked=parked, required=required, reran=reran,
                                 reworked=reworked)
    notes = notes + [f"#{number}: its Decision needs no rework — {cleared}"
                     for number, (_, cleared, _) in sorted(triggers.items()) if cleared]
    notes = notes + [f"#{number}: its Decision was {answered} — no rework; it waits on a review newer than the "
                     f"Decision before it is enqueued"
                     for number, (_, _, answered) in sorted(triggers.items()) if answered]
    rerun = [p for p in worker_pulls if p.state == "OPEN" and not p.draft and p.card not in running
             and p.card not in parked and (p.number, p.head) not in reran
             and github.failure_kind(p, required) == "infra"]
    enqueue = [p for p in worker_pulls if p.card not in running and p.card not in parked
               and not github.release_owned(p.branch)  # the release job lands those, after its own gate
               and github.needs_enqueue(p, required, cfg.reviewer_app)]
    disarm = [p for p in worker_pulls if p.state == "OPEN" and p.auto_merge and (p.waits_on or p.decided_after)]
    ejected = [p for p in worker_pulls if p.card not in running and p.card not in parked and p.state == "OPEN"
               and not github.release_owned(p.branch)
               and not p.draft and not p.in_queue and not p.waits_on and not p.disarmed_by and not p.dequeued_by
               and p.ejection is not None and p.ejection.kind == "infra" and p.review_decision == "APPROVED"
               and github.verdict(p, cfg.reviewer_app) == "APPROVED"]
    superseded = [p for p in worker_pulls if p.state == "OPEN" and github.superseded_by_person(p, cfg.reviewer_app)[1]]
    # a dismissed verdict with nothing after it is due for a review (#1089), and review skips a draft; an approved
    # head left a draft is enqueued once ready: both are marked ready, never sent to a worker
    to_ready = [p for p in worker_pulls if p.card not in running and p.card not in parked
                and github.ready_without_worker(p, cfg.reviewer_app)
                and cards.rework_reason(p, cfg.reviewer_app, required, reran, reworked) is None]
    # a fragment that lands while a release pull request is open ships in neither changelog (lunate#1003 after #1006):
    # it waits for the release to merge. Read only when one would be enqueued, so a quiet tick costs nothing.
    # Auto-merge would land one past this hold the moment the reviewer approves (lunate#1014, armed by its worker
    # before 0.6.0's fix #1012 merged): an armed one is disarmed while the hold lasts, and enqueued after it.
    adding = [p for p in enqueue + ejected if release.adds_fragment(p)]
    armed = [p for p in worker_pulls if p.state == "OPEN" and p.auto_merge and p not in disarm
             and release.adds_fragment(p)]
    held = release.holding_fragments(cfg) if adding or armed else None
    if held:
        for p in adding:
            notes.append(f"#{p.number} adds {release.adds_fragment(p)}: not enqueued while {held}")
        for p in armed:
            notes.append(f"#{p.number} adds {release.adds_fragment(p)}: auto-merge turned off while {held}")
        enqueue = [p for p in enqueue if p not in adding]
        ejected = [p for p in ejected if p not in adding]
        disarm = disarm + armed
    return launches, notes, rerun, enqueue, disarm, ejected, superseded, to_ready


def ready_for_review(cfg: common.Config, p: github.Pull, dry_run: bool) -> None:
    """Mark a draft ready, auto-merge off, that needs no worker (`github.ready_without_worker`): one whose verdict
    was dismissed is reviewed by the next review tick (#1089), an approved one is enqueued by a later feeder tick."""
    what = f"#{p.number} ready at {p.head[:8]} ({github.ready_without_worker(p, cfg.reviewer_app)})"
    if dry_run:
        common.log(JOB, f"would mark {what}")
        return
    try:
        open_pr._settle(open_pr._worker_token(), p.number, p.node_id, False, cfg.base, p.head, ready_only=True)
    except LaneError as exc:
        common.log(JOB, f"FAILED to mark {what} — {exc}")
        return
    common.log(JOB, f"marked {what}, auto-merge off")


SUPERSEDED = "Superseded by the maintainer's approval at the current head"
ALREADY_DISMISSED = "Can not dismiss a dismissed pull request review"  # GitHub's 422 when it is dismissed already


def dismiss_superseded(cfg: common.Config, p: github.Pull, dry_run: bool) -> list[int]:
    """A person with write access approved the worker pull request at its head: dismiss every standing request for
    changes the reviewer bot left on it, at any head (`github.superseded_by_person`): dismiss those bot reviews, as the reviewer identity, with `SUPERSEDED`, and read each back. The
    lane already acts on the person's approval (`github.verdict`); this makes GitHub's reviewDecision agree, so
    the next tick enqueues it. Only the bot's own requests for changes on this head are touched — each is read
    first and left alone unless it is exactly that — never a person's review. A failure is logged, not fatal.
    Returns the review ids dismissed."""
    person, ids = github.superseded_by_person(p, cfg.reviewer_app)
    what = f"{cfg.reviewer_app}'s request for changes on #{p.number} at {p.head[:8]}"
    try:
        if not github.can_write(cfg, person):
            common.log(JOB, f"left {what}: @{person} approved after it but has no write access")
            return []
        if dry_run:
            common.log(JOB, f"would dismiss {what} (review {', '.join(map(str, ids))}): superseded by @{person}'s "
                            "approval at the current head")
            return []
        token = identity.installation_token("reviewer")
        done = []
        for review_id in ids:
            path = f"/repos/{cfg.slug}/pulls/{int(p.number)}/reviews/{int(review_id)}"
            before = common.rest(token, "GET", path)
            if github.login(before.get("user")) != cfg.reviewer_app:
                common.log(JOB, f"left review {review_id} on #{p.number}: it is not {cfg.reviewer_app}'s")
                continue
            if before.get("state") == "DISMISSED":
                common.log(JOB, f"review {review_id} on #{p.number} is dismissed already — nothing to do")
                continue
            if before.get("state") != "CHANGES_REQUESTED":
                common.log(JOB, f"left review {review_id} on #{p.number}: it is not a standing request for changes")
                continue
            try:
                common.rest(token, "PUT", path + "/dismissals", {"message": SUPERSEDED, "event": "DISMISS"})
            except LaneError as exc:
                if ALREADY_DISMISSED not in str(exc):
                    raise
                # someone dismissed it between the read and the call (#839, 13:40:13): the goal state holds
                common.log(JOB, f"review {review_id} on #{p.number} was dismissed by someone else meanwhile — done")
                continue
            if common.rest(token, "GET", path).get("state") != "DISMISSED":
                raise LaneError(f"review {review_id} on #{p.number} does not read back as dismissed")
            done.append(review_id)
    except LaneError as exc:
        common.log(JOB, f"FAILED to dismiss {what} after @{person}'s approval — {exc}")
        return []
    if done:
        common.log(JOB, f"dismissed {what} (review {', '.join(map(str, done))}): {SUPERSEDED} — @{person} approved "
                        "it; it is treated as approved and enqueued once GitHub reads it so")
    return done


def requeue(cfg: common.Config, p: github.Pull, dry_run: bool) -> None:
    """An infra removal from the merge queue at this head: enqueue it again, at most REQUEUE_LIMIT times per head;
    past that, say once that it is stuck in the queue (the digest lists it) and leave it for a person. Each removal
    is acted on once, and recorded before the enqueue, which can fail."""
    e = p.ejection
    assert e is not None
    done = harness.requeues(p.number, p.head)
    if e.at in done:
        return  # acted on already: re-enqueued (and removed again since would be a newer removal), or stuck
    label = "infra" if e.reason.lower() != "merge_conflict" else "queue conflict, mergeable now"
    what = f"#{p.number} was removed from the merge queue at {p.head[:8]} ({e.reason}: {e.why})"
    if len(done) >= github.REQUEUE_LIMIT:
        if dry_run:
            common.log(JOB, f"would leave {what} — stuck in queue after {len(done)} re-enqueues on this head")
            return
        harness.note_requeue(p.number, p.head, e.at)
        harness.note_queue_event(f"stuck in queue #{p.number} ({label}, {len(done)} re-enqueues at {p.head[:8]})")
        common.log(JOB, f"{what} — stuck in queue: re-enqueued {len(done)} times on this head already, left for a person")
        return
    if dry_run:
        common.log(JOB, f"would re-enqueue {what}")
        return
    count = harness.note_requeue(p.number, p.head, e.at)
    entry = open_pr.enqueue(p.number, p.node_id, p.head)
    harness.note_queue_event(f"re-enqueued #{p.number} ({label})")
    common.log(JOB, f"re-enqueued {what} — {count} of {github.REQUEUE_LIMIT} on this head; entry {entry['state']}, "
                    f"position {entry['position']}")


def rerun(cfg: common.Config, p: github.Pull, dry_run: bool) -> None:
    """Rerun the failed jobs of an infra failure, once per head, and record it before anything else can fail.

    Only a workflow run whose event payload had draft=false (the ready run) is rerun. A draft run's aggregate
    check fails on purpose ("the head is a draft"): rerunning it reports a new red `ci-ok` that is newer than the
    ready run's green one and overrides it (#815). A run whose flag cannot be read is not rerun either. With
    nothing left to rerun, the head is still recorded, so a second tick sends it back as a rework, which pushes a
    new head with fresh runs."""
    runs = github.infra_runs(p)
    what = f"#{p.number}'s required checks were cancelled or timed out at {p.head[:8]}"
    try:
        drafts = {run_id: github.run_draft(cfg, run_id) for run_id in runs}
    except LaneError as exc:
        common.log(JOB, f"did not rerun #{p.number}: could not read whether its run(s) were draft runs ({exc}); "
                        "next tick tries again")
        return
    ready = tuple(run_id for run_id in runs if drafts[run_id] is False)
    held = [f"{run_id} ({'draft=true' if drafts[run_id] else 'draft flag unread'})"
            for run_id in runs if drafts[run_id] is not False]
    if held:
        common.log(JOB, f"{'would not rerun' if dry_run else 'not rerunning'} run(s) {', '.join(held)} of #{p.number}: "
                        "only a run whose event payload had draft=false is rerun — a draft run's rerun reports a "
                        "new red ci-ok over the ready run's")
    if dry_run:
        if ready:
            common.log(JOB, f"would rerun the failed jobs of run(s) {', '.join(map(str, ready))} — {what}")
        return
    harness.note_rerun(p.number, p.head, ready)
    for run_id in ready:
        common.gh("run", "rerun", str(run_id), "--failed", "-R", cfg.slug)
    if ready:
        common.log(JOB, f"reran the failed jobs of run(s) {', '.join(map(str, ready))} — {what}; a second such "
                        "failure on this head is a rework")
    else:
        common.log(JOB, f"nothing rerun for #{p.number} — {what}, in no ready run; the next tick sends it back as "
                        "a rework")


def start(cfg: common.Config, launch: cards.Launch) -> int:
    """Start `worker.py` detached for one launch, and record it as running before returning."""
    argv = [sys.executable, str(common.ROOT / "scripts" / "worker.py"), "--issue", str(launch.card)]
    if launch.rework_pr is not None:
        argv += ["--rework", str(launch.rework_pr)]
    output = common.state_dir("logs") / f"worker-{launch.card}.out"
    try:
        with output.open("a") as sink:
            proc = subprocess.Popen(argv, cwd=str(common.ROOT), stdin=subprocess.DEVNULL, stdout=sink,
                                    stderr=subprocess.STDOUT, start_new_session=True)
    except OSError as exc:
        raise LaneError(f"the worker for #{launch.card} could not be started ({exc.__class__.__name__}: {exc})") from exc
    harness.record_worker(launch.card, proc.pid, launch.areas, launch.rework_pr)
    return proc.pid


def check_lane_code(dry_run: bool) -> None:
    """Compare the lane's own checkout with origin each tick and say so when it is behind — the code cron runs is
    this checkout, and nothing pulls it (#789 parked on a case #77 had fixed three days before). Never a pull: a
    person decides when lane code goes live. A fetch that fails is logged, and the tick goes on."""
    try:
        behind, head, origin = common.lane_behind()
    except LaneError as exc:
        common.log(JOB, f"could not compare the lane code with origin/{common.LANE_BASE}: {exc}")
        return
    if behind:
        common.log(JOB, f"lane code {behind} commit(s) behind origin/{common.LANE_BASE} (at {head[:9]}, origin at "
                        f"{origin[:9]}) — `git -C {common.ROOT} pull --ff-only origin {common.LANE_BASE}` to take it")
    if not dry_run:
        harness.note_lane_code(behind, head, origin)


def sdk_ready(cfg: common.Config, dry_run: bool) -> bool:
    """Whether workers may start: the SDK global.json pins is in `~/.dotnet` (lunate-lane#118). A missing one is
    logged once — `lane: SDK <v> missing` — and recorded for the digest; its return is logged once too. A pin or
    an install that cannot be read starts no worker either, and says why every tick."""
    try:
        missing = harness.sdk_missing(cfg)
        reported = harness.sdk_reported()
    except LaneError as exc:
        common.log(JOB, f"lane: the pinned .NET SDK could not be checked — no worker starts: {exc}")
        return False
    if not missing:
        if reported:
            common.log(JOB, f"lane: SDK {reported} is no longer missing — workers start again")
            if not dry_run:
                harness.note_sdk_missing("")
        return True
    if missing != reported or dry_run:
        common.log(JOB, f"lane: SDK {missing} missing — global.json on origin/{cfg.base} pins it and "
                        f"{harness.dotnet_root()} cannot satisfy it; no worker starts until it is installed")
        if not dry_run:
            harness.note_sdk_missing(missing)
    return False


def tick(dry_run: bool = False) -> None:
    cfg = common.config()
    check_lane_code(dry_run)
    if not dry_run:
        swept = open_pr.sweep_secret_dir()
        if swept:
            common.log(JOB, f"removed {swept} token file(s) a killed push left behind")
    if not dry_run:
        for card in harness.lifted_by_hand():
            common.log(JOB, f"card #{card} is no longer parked, and not by `lane.py unpark`: its attempts record was "
                            "edited or removed by hand")
    parked.clear_closed(cfg, harness.parked_cards(), JOB, dry_run)  # a closed card waits on nobody
    if not dry_run:  # a park or unpark that happened without its label and assignment, or whose flagging failed
        parked.reconcile(cfg, harness.parked_cards(), JOB)
    parked.sweep_closed(cfg, harness.parked_cards(), JOB, dry_run)  # labels a lost record left on closed ones
    launches, notes, reruns, enqueues, disarms, ejected, superseded, to_ready = decide_all(cfg)
    for p in superseded:  # first: GitHub reads it APPROVED from the next tick, which enqueues it
        dismiss_superseded(cfg, p, dry_run)
    for p in to_ready:
        ready_for_review(cfg, p, dry_run)
    for p in reruns:
        rerun(cfg, p, dry_run)
    # the launches first, in the order they were chosen, then the notes on why nothing else was (#3)
    sdk = sdk_ready(cfg, dry_run) if launches else True  # a worker that cannot build is never started (#118)
    metered: bool | None = None  # the plan's meters, read once, at the first session due to start (lunate-lane#119)
    for launch in launches:
        what = (f"rework of #{launch.rework_pr} for card #{launch.card} ({launch.reason})" if launch.rework_pr
                else f"card #{launch.card}")
        closed = github.closed_card(cfg, launch.card)  # read now, not with the milestone: it may have just closed
        if closed:
            common.log(JOB, f"card #{launch.card} {closed} — not started ({what})")
            continue
        deferred = parked.defer(cfg, launch.card, launch.person, JOB, dry_run) if launch.person is not None else None
        if deferred == parked.WAIT:  # it only asked for another pull request to merge first: the card waits on it
            continue
        if deferred == parked.DONE:  # that has merged already: an ordinary rework on the review's findings
            launch = cards.Launch(launch.card, launch.rework_pr, launch.areas, "changes requested")
            what = f"rework of #{launch.rework_pr} for card #{launch.card} ({launch.reason})"
        if launch.person is not None:  # the reviewer said a person must decide: parked at once, never reworked
            if dry_run:
                common.log(JOB, f"would park card #{launch.card} — the review of #{launch.rework_pr} says NEEDS-PERSON: "
                                f"{launch.person}")
                continue
            if harness.park(launch.card, "person", launch.person):
                worker.park(cfg, launch.card, launch.rework_pr, "person",
                            detail=f"the review of #{launch.rework_pr} says it needs a person: {launch.person}")
            common.log(JOB, f"parked card #{launch.card} — the review of #{launch.rework_pr} says NEEDS-PERSON: "
                            f"{launch.person}")
            continue
        if launch.blocker is not None:  # the same check unmet 3 times in a row: parked, whatever the cap (#1146)
            if dry_run:
                common.log(JOB, f"would park card #{launch.card} instead of a {what}")
                continue
            if harness.park(launch.card, "blocker", launch.blocker):
                worker.park(cfg, launch.card, launch.rework_pr, "blocker",
                            detail=f"the reviewer found {launch.blocker} — {github.SAME_BLOCKER_ROUNDS} reviews in "
                                   "a row; another rework round would not deliver it either")
            common.log(JOB, f"parked card #{launch.card} — {cards.BLOCKER}{launch.blocker} on #{launch.rework_pr}")
            continue
        # only the reviewer's request for changes spends a review round (#58); a conflict, a red check, a queue
        # failure, an orphaned draft or a Decision is a fix, with its own larger cap — except the draft a worker
        # left on a NEEDS-PERSON that asks for nothing (#789): that goes back to it as a review round
        review = launch.reason == "changes requested" or (
            launch.reason == cards.ORPHANED and bool(launch.rework_pr)
            and harness.no_ask_on(launch.card, launch.rework_pr))
        kind, words = (("reworks", "rework rounds") if review else
                       ("fixes", "fix reworks (conflicts, red checks, unfinished drafts)"))
        rounds = 0
        if launch.rework_pr:
            rounds = (harness.rework_rounds if review else harness.fix_rounds)(launch.card, launch.rework_pr)
        if harness.at_cap(kind, rounds):  # the same cap `lane.py status` reads
            if dry_run:
                common.log(JOB, f"would park card #{launch.card} instead of a {what} — {rounds} {words}")
                continue
            if harness.park(launch.card, kind):
                worker.park(cfg, launch.card, launch.rework_pr, kind, rounds)
            common.log(JOB, f"parked card #{launch.card} after {rounds} {words} on #{launch.rework_pr}")
            continue
        idle = harness.idle_runs(launch.card)
        if harness.at_cap("idle", idle):  # runs that never got far enough to finish count too
            if dry_run:
                common.log(JOB, f"would park card #{launch.card} instead of {what} — {idle} runs with no new commit")
                continue
            if harness.park(launch.card, "idle"):
                worker.park(cfg, launch.card, launch.rework_pr or launch.card, "idle", idle)
            common.log(JOB, f"parked card #{launch.card} after {idle} runs with no new commit")
            continue
        if not sdk:  # no attempt, no rework round charged: it starts once the SDK is there
            if dry_run:
                common.log(JOB, f"would not start {what}: the pinned SDK is missing")
            continue
        if metered is None:  # a park above starts no session and is never held; a session waits for the plan
            metered = plan_meter.gate(cfg, JOB, dry_run)
        if not metered:  # reported once by the gate; nothing is counted, so the card starts as it would have
            continue
        if dry_run:
            common.log(JOB, f"would start {what}")
            continue
        harness.note_attempt(launch.card)  # before anything that can fail, as for rework rounds
        if launch.rework_pr:
            # counted before anything that can fail; a launch that fails before its session starts is handed it back
            # (harness.note_launch_failure, #1061): an infra failure is no rework round, and the digest names it
            harness.note_rework(launch.card, launch.rework_pr, review)
        if launch.ejection:  # this removal of this head is reworked once (lunate-lane#115); handed back if the run
            # delivers nothing through the lane's fault — a launch failure, a refused ref write, a push, a death
            harness.note_ejection_rework(launch.card, launch.rework_pr, *launch.ejection)
        try:
            pid = start(cfg, launch)
        except LaneError:
            if launch.ejection:
                harness.release_ejection_rework(launch.rework_pr)
            raise
        common.log(JOB, f"started {what} (pid {pid})")
        if launch.rework_pr and (launch.reason == github.QUEUE_CONFLICT or launch.reason.startswith(github.QUEUE_FAILURE)):
            harness.note_queue_event(f"rework #{launch.rework_pr} ({launch.reason})")
    if not launches:
        common.log(JOB, "nothing to start")
    for note in notes:
        common.log(JOB, note)
    for p in enqueues:  # approved, green and mergeable, but not in the queue: arming alone does not put it there
        if dry_run:
            common.log(JOB, f"would enqueue #{p.number}: ready, approved at {p.head[:8]}, green, not in the merge queue")
            continue
        entry = open_pr.enqueue(p.number, p.node_id, p.head)
        common.log(JOB, f"enqueued #{p.number}: ready, approved at {p.head[:8]}, green, not in the merge queue — "
                        f"entry {entry['state']}, position {entry['position']}")
    for p in ejected:
        requeue(cfg, p, dry_run)
    for p in disarms:
        why = (github.waits_line(p.waits_on) if p.waits_on else
               f"has a Decision newer than {p.head[:8]}: {p.decided_after[:120]}" if p.decided_after else
               f"adds {release.adds_fragment(p)} while a release holds fragments")
        what = f"#{p.number}: card #{p.card} {why}"
        if dry_run:
            common.log(JOB, f"would turn auto-merge off on {what}")
            continue
        open_pr.disarm(p.number, p.node_id)
        common.log(JOB, f"turned auto-merge off on {what} — "
                        + ("it is enqueued once approved after they close" if p.waits_on else
                           "it is reviewed and enqueued again once approved after the Decision"
                           if p.decided_after and p.decision_answered else
                           "it is reworked first, then reviewed and enqueued again" if p.decided_after else
                           "it is enqueued once the release has merged"))
    # after the launches, so a cleanup that fails never holds work back — it still fails the tick, by name. One
    # whose worktree could not be emptied of processes fails only that step: the release still runs, then it fails
    kept: harness.ProcessesError | None = None
    try:
        cleanup.tidy(cfg, JOB, github.open_pulls(cfg), harness.running_workers(), dry_run)
    except harness.ProcessesError as exc:
        kept = exc
    if not dry_run:  # last: a release that is blocked fails the tick by name, after everything else ran
        release.tick(cfg, JOB)
    if kept is not None:
        raise kept


def main() -> int:
    dry_run = "--dry-run" in sys.argv[1:]
    return common.run_job(JOB, lambda: tick(dry_run))


if __name__ == "__main__":
    raise SystemExit(main())
