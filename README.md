# lunate-lane

**The tooling that drives Lunate's AI workers.** It is not part of the product: it is what decides which
card a worker picks up, opens the pull request as the `lunate-worker` identity, has `lunate-reviewer` review it,
and lets GitHub's merge queue land it. License: MIT.

The lane is one loop, in one sentence.

**card → worker → PR → CI → review → auto-merge**, and Daniel steps in only when something fails.

This repository holds the lane's scripts and their tests. Nothing else. Runtime state — locks, snapshots,
markers, logs — lives in `~/.local/state/lunate-lane`, never here. Cron jobs run only from this repository's
main checkout; changes happen in worktrees and reach main only after Daniel has reviewed them.

## The design rules

1. **An unreadable input is never a pass.** Every read failure is reported and stops the decision. This is the
   first rule because the old lane got it wrong: `lunate-pr-ready.py`'s `sh()` returned `""` on any exception,
   the changed-file list became empty, and the docs-only branch's `all([])` was `True` — so a gate that could
   not read the repository reported "no fragment required". A gate that fails open is worse than no gate.
2. **GitHub is the state machine.** Draft/ready, review state, merge-queue position and required checks are
   already modelled; the lane does not keep a second copy in labels or markers.
3. **The reviewer's verdict is a real PR review** from the `lunate-reviewer` identity — approve or request
   changes. Never a label, never a comment that only the lane understands.
4. **One identity authors, another reviews.** The author is `lunate-worker`; nobody approves their own work,
   and Daniel's personal token is used by neither.
5. **"Done" means merged and running.** A branch is written, not done.
6. **One immutable record of what ran.** History is never rewritten, not even for a rename.

## Credentials

`~/.config/lunate-lane/app.json` holds the App ids and key paths; the private keys are
`lunate-worker.pem` and `lunate-reviewer.pem`, mode 600 in a directory mode 700. The model key is
`~/.config/lunate-lane/env`, mode 600 (see Configuration). They are never printed,
copied into a repository, or passed to a model. Installation tokens are minted per run and are short-lived.

## How the loop runs

Three cron jobs and one detached driver. Every lane git that writes the product checkout's shared `.git` (fetch, worktree add/remove/prune, branch
create/delete) runs under one more lock, `<state>/locks/checkout.lock`, so workers started in the same tick never
race for `.git/config.lock`; new branches are cut with `--no-track`. Each cron job is one script, takes its own lock
(`<state>/locks/<job>.lock`, a kernel `flock`, so two runs never overlap and a crash never leaves it held),
logs to `<state>/logs/<job>.log`, and exits non-zero when a read failed.

**The plan meters gate every session** (lunate-lane#119). Worker and reviewer sessions all run on the opencode-go
plan the maintainer's own evals use, and its monthly pool is small. Before the feeder starts a worker (once per
tick, at the first launch that would start a session) and before each review, the lane reads the plan's meters,
`GET plan.usage_url` (`https://opencode.ai/zen/go/v1/usage`, the endpoint Hermes reads for `/usage`) with the
model credential as a bearer token. If any meter (rolling, weekly or monthly) is at `plan.limit_percent` (90) or
over, no session starts. The monthly meter holds at `100 - plan.reserve_percent` (10, kept for the maintainer's
evals) when that is lower. A reading that fails, is not JSON, or lacks any meter's percent is **unknown**, and
unknown holds too (rule 1). A hold is logged once, as `lane: plan meter <name> at N%` or `lane: plan meter unknown
— <reason>`, and again only when the meter that holds changes. It is kept in `<state>/plan-meter.json`, which both
jobs share, and the digest lists it under "Waiting on you". The first reading all under the limit removes it and
logs `lane: plan meters under the limit again — sessions resume`. A held launch counts no attempt or round. A tick
with no session to start reads nothing. Parks, enqueues, reruns, requeues, cleanup and releases go on during a
hold, and so does a worker run already started. `lane.py rereview`, a maintainer's explicit command, is not held.

1. **Feeder** (`scripts/feed.py`, every 10 minutes). Reads the open issues of the milestone, every open pull
   request, the worker identity's pull requests in full, and the running-worker records, then starts:
   - **rework first**: a worker pull request whose reviewer requested changes *on its current head* goes back to
     a worker — unless a person outranks the bot: a dismissed `lunate-reviewer` review counts for nothing, and a
     person's approval on the head after the bot's last request for changes there means no rework (the reviewer
     does not review that head again, and a ready, green pull request not in the queue is enqueued). It goes back to
     a worker on the same branch, with the review's findings in the brief. So does a **stuck** one — ready (not a
     draft) and red on a required check, `CONFLICTING` with main, or approved and removed from the merge queue at
     its head for a real failure — with the failing check names and the tail of each failing job's log, or the
     conflicting files, in the brief. **Merge-queue ejections** are classified from the last merge_group run of
     the entry (`gh-readonly-queue/main/pr-<n>-*`), and only a removal after the head's commit counts (the
     event's `beforeCommit` is the queue's merge-group commit, never the head; one from before the last push is
     history; a removal by a person, like a person turning auto-merge off, is their decision): `CONFLICTING` is a
     rework as **queue conflict** (merge origin/main, resolve, no rebase or force-push); a job with a failing step
     is a rework as **queue failure: <job>**, with that job's link and log tail in the brief — once per removal of
     a head (lunate-lane#115: `<state>/ejection-reworks/<pr>.json` keys it by head and removal time; a rework that
     ran and left the head where it was is not repeated, and the feeder notes "reworked once already — not again,
     left for a person"; one that delivered nothing through the lane's fault — a launch failure, a refused ref
     write, a failed push, a death or a driver that vanished — hands it back, and the next tick reworks it again;
     a new removal or a new head is a new event); anything else — jobs
     cancelled or timed out with no failing step (a macOS shard "not acquired by Runner", 0 steps), no failed job,
     no run, or a `merge_conflict` removal of a pull request GitHub reads MERGEABLE again (the conflict was with
     an entry ahead of it that left) — is **infra**: the feeder enqueues it again, at most twice per head
     (`<state>/requeues/<pr>.json`), then leaves it and the digest says "stuck in queue". A failure that is the
     runner's fault is not a rework. `ci-ok` (`checks.aggregate` in `lane.json`) is judged by the jobs it rolls
     up: when its only failing step is the aggregate check (`checks.aggregate_step`) and every job beside it that
     did not succeed was cancelled, timed out or failed to start with no failing step, it is infra; any aggregated
     job with a failing step, or ci-ok failing anywhere else, is real. Any other required check that failed for
     real is real. For infra, the feeder reruns the
     failed jobs once for that head (`gh run rerun <id> --failed`, recorded in `<state>/reruns/`), and only a
     second such failure on the same head, or any real failing step, goes back to a worker. Only a workflow run
     whose event payload had `draft=false` (the ready run) is ever rerun: the API does not return the payload, so
     the feeder reads it from the `DRAFT:` line in the ci-ok job's log. A draft run's rerun would report a new red
     `ci-ok` ("the head is a draft") newer than the ready run's green one (#815). A run that is a draft run, or
     whose flag cannot be read, is not rerun; with nothing left to rerun the head still counts as rerun, so the
     next tick sends it back as a rework, which pushes a new head. Conflicts are resolved
     by merging `origin/main` into the branch, never by rebasing; the lane never force-pushes (a rewritten branch
     is refused). Then the named tests, the push, and a new review (the ruleset dismisses the stale approval). A
     rework does not add to WIP — its card is already in flight. An **orphaned draft** goes back too: a worker
     pull request that is a draft, with no worker running its card and the card not parked — what an unclean
     finish leaves, which nothing else would ever touch (#816). Its brief quotes the last run's reason; if the
     branch's work is already complete the run may end with no new commit and the pull request is marked ready.
     It counts an idle run and a fix rework at launch like any rework, so it is parked, with a comment, at
     either cap. The running workers are read before the pull requests, so a worker finishing between the reads
     never makes its own pull request look orphaned. A request for changes whose body says **`NEEDS-PERSON:
     <reason>`** is not reworked: the card is parked at once with that reason, and the comment and the digest
     say it — unless the reason only says one other pull request or card must merge first (its first sentence
     says so and it names no other `#n`, as #807's "PR #827 … must merge first, or …"): then the lane records that
     card as blocking this one (GitHub's blocked-by, read back) instead of parking, the card and its draft wait,
     and once the blocker closes it is reworked on the review's findings (the same for a worker's NEEDS-PERSON);
   - **then new cards**, in order: the pins file (if any), then `kind/bug`, then cards that other open issues
     depend on (native GitHub dependency edges), then oldest first. A card waiting on an open issue is skipped —
     GitHub's native blocked-by is the only blocking mechanism, there is no blocking label; so is a card any open
     pull request (any author) already carries or closes. An issue labelled **`kind/decision`** (`labels.decision`)
     is a question for a maintainer, not work: it is never started, and the digest lists it under "Waiting on you".
     An issue labelled **`kind/umbrella`** (`labels.umbrella`) only groups other cards (by blocked-by or as
     sub-issues): it is never started, even once its last blocker closes, and a worker pull request that carries it
     is never reworked (#192 started the moment its last blocker closed; its PR #917 collided with #910). The digest
     lists each with its linked cards still open.
     A pull request whose card has an open blocked-by issue (a slice started before its predecessor — S3 #820 and
     S4 #825 before S1 #818) is **not reviewed, not armed and not enqueued**: the worker leaves it unarmed at its
     finish, the feeder turns auto-merge off on one already armed, and the digest shows it as "waits on #n". Once the
     blockers close it is reviewed, and enqueued when approved.
     A maintainer answers it in a comment that starts with **`Decision:`** and closes it; the worker and reviewer
     briefs of every card it blocked then carry that comment verbatim, in case the card text was not updated.
   - **limits**: total WIP ≤ `wip_limit`, where WIP is the cards in flight — each open worker pull request plus
     each running worker, a worker and its own pull request counted once, leaving out parked cards with no worker
     running (they wait on a person, not on the lane) — and at most one card in flight per `area/*` label. A
     parked card's open pull request still holds its areas (#1110 was parked with #1136 open, #1111 started in
     `area/core` beside it, and their OpenSpec deltas conflicted on the same requirement), except against a card
     the parked card waits on (native blocked-by) or a pinned card — so a parked card waiting on another card of
     its own area does not hold it back (#627 and #875). A card without an area label has no area limit. A
     `kind/bug` card skips the area limit against ordinary cards, but not against another bug: it waits while
     a bug of its area is in flight (#1080 and #1081, two `area/core` bugs run at once, conflicted in their spec
     deltas). It still counts toward WIP and still waits on its blocked-by.
   - **parked cards**: a card is parked when its worker runs ended with no new commit three times in a row (new
     card or rework), when the reviewer has requested changes on one pull request's head three times (rework
     rounds), or when one pull request has gone back to a worker six times for anything else — a conflict with
     main, a red required check, a queue conflict or failure, an orphaned draft, a newer Decision (fix reworks, #58:
     a worker resolves those unaided, so they do not spend the review budget, but a branch that keeps pushing red
     commits is still stopped). A Decision rework answered with no code change counts as neither a fix nor an
     idle run (lunate-lane#104, below). The feeder parks it instead of starting the next one. Every cap is
     read from one function, `harness.cap(kind)`, by the feeder, the worker and `lane.py status` alike; a round is
     counted when it starts, so status's "at the cap: its last rework round is running" is the third of three,
     and the next one due parks the card (#1146: its 17:10, 17:50 and 19:00 reworks were rounds 1–3, not past
     the cap). **Same blocker 3×**: when the reviewer bot's last three verdicts, each on a different head, all
     request changes and all mark one acceptance check not met (its numbered item `3. **Not met …`, or
     `Acceptance check 3 not met`/`is unmet` in a finding), the card is parked at once as "same blocker 3×",
     whatever its counts — a worker that missed a check three times will not deliver it on another round
     (#1146's check 3, a benchmark run the worker could not make, took all three of its rounds). An approval or a
     dismissed verdict among the three breaks the run; a re-review of one head counts once. The feeder no longer starts or reworks a parked card, its
     open pull request no longer counts toward WIP (it still holds its areas, see **limits**), the run that parked it says so once in a comment on the pull
     request (on the issue if there is none), and the digest lists it. A new commit resets the idle-run count (and
     lifts an idle park) but not the rework rounds or fix reworks. Every count is taken when the feeder launches a run, before
     anything that can fail — and handed back if the run fails before its session starts (#1061): a held worktree,
     a failed fetch or a broken checkout is an infra failure, not a run or a rework round. Such a launch is logged
     ("LAUNCH FAILED before the session started"), retried each tick, and in the digest as "launch failing:
     <reason>" (and `lane.py status`) until a session starts. After 6 launch failures in a row (about an hour of
     ticks) the card is parked as "launch failing: <reason>", with a comment: a parked card frees its WIP slot, and
     one that never opened a pull request holds no area either, so one broken setup does not hold up its whole area.
     A **commit the sandbox refused** counts the same way, though its session ran (lunate-lane#111): when a tool
     call's output shows git refused a write of the session's own branch ref or its reflog (`cannot lock ref` /
     `unable to create directory for` / `Operation not permitted` on `refs/heads/wt/issue-N`), the run is no idle
     run, rework round or fix, a NEEDS-PERSON the worker wrote about it parks nothing, nothing is pushed, and it is
     logged ("LAUNCH FAILED in the session") and reported as "launch failing: lane: sandbox refused git ref write"
     toward the same cap. A refused write of another ref (a session's `git fetch` touching `refs/remotes`) is not
     one. A session that ends on a **detached HEAD** (lunate-lane#113: #1155 committed there when its branch ref
     was refused) has its branch fast-forwarded to it from the host and the worktree re-attached, before anything
     else is decided — only when the detached commit is the branch's or descends from it; one that does not is
     logged and left, and the next launch is refused as before. A worktree an earlier session left detached the same
     way is re-attached when the next launch prepares it. A push that fails after the worker made its
     commits (#1087) is an infra failure too: the commits stay in the worktree, the run is not an idle run —
     neither is a later run that finds the work done and only has those commits to push — and it is logged
     ("PUSH FAILED"), in the digest as "push failing: <reason>" and in `lane.py status` until a push succeeds;
     after 6 in a row the card is parked as "push failing: <reason>". Any other run that fails after its session
     started is a death, and counts. Use
     `scripts/lane.py` rather than touching `<state>/attempts/` by hand:

         .venv/bin/python scripts/lane.py status 794                  # worker, idle runs, rework rounds, fix reworks, parked and why
         .venv/bin/python scripts/lane.py park 794 --reason "waits on the API decision"
         .venv/bin/python scripts/lane.py unpark 794 --reason "decided in #820"   # unparked, both counts cleared
         .venv/bin/python scripts/lane.py rereview 820                # review again at its head, today's brief
         .venv/bin/python scripts/lane.py rereview --all-open         # every open worker pull request, in turn

     Every command but `status` first checks its interpreter — the lane's venv, the `cryptography` package, both
     App keys readable — and refuses before it changes anything, naming the venv's python to run it with (an
     unpark under the system Python once cleared the park, then could not mint the token to take its label off).
     Park and unpark take the feeder's lock (refused while a tick runs — try again in a minute); unpark is
     refused while a worker runs the card. Both need a `--reason` and write a line to `<state>/logs/lane.log`
     with the time, who ran it (login, `$LANE_ACTOR` if set, parent process, terminal or not) and the reason. A
     `rereview` takes the review job's lock and reviews a ready, green worker pull request again at its current
     head even if the bot reviewed it there (every other review rule holds: not a draft, not waiting on an open
     issue, no worker running, a person's approval stands); only once the new verdict is in does it dismiss the
     bot's standing review on that head ("superseded by re-review under the calibrated brief") and post the new
     one. It prints each verdict, and a request for changes' blocking findings one line each. A
     park lifted any other way (its attempts record edited or removed by hand) is named in `feed.log` at the
     next tick. A card parked by hand shows in the digest as "parked by hand" with
     its reason. **Every park is visible on GitHub** (`scripts/parked.py`): the card and its open pull request get
     the label `parked.label` (`lane/parked`) and are assigned to `parked.assignee` (lane.json), as the worker
     identity, read back, and its auto-merge is turned off (read back): a parked card's pull request never merges
     on its own (#856 stayed armed for 15 minutes after its park). An unpark takes the label off and the
     assignment where the lane added it, and never re-arms: the normal path does, once ready, approved and green.
     A run that finishes after its card was parked re-reads the park just before its push: its commits are
     pushed, its pull request stays a draft with auto-merge off (#856 was armed at 18:50, ten minutes after
     its card was parked). The reviewer skips a parked card's pull request; the feeder never enqueues it. A failure is
     logged and listed under "Waiting on you", and the feeder retries it each tick (it also flags a park and
     unflags an unpark made any other way). A parked card that is closed is unparked by the feeder, logged. Each
     tick also takes the label off any closed issue or pull request still carrying it (`parked.sweep_closed`),
     and the assignment where the lane made it (its record, or the worker identity made the last assignment): a
     closed one carries no park, record or not (#780 kept it after a lost record).
   - **enqueuing**: a worker pull request that is ready, approved at its head, green, MERGEABLE and not in the
     merge queue — armed or not: arming alone does not put it in the queue, and a removal turns auto-merge off —
     is enqueued (`enqueuePullRequest` with its head as the expected head) and its queue entry read back. Not when
     a person turned auto-merge off last or took it out of the queue, not while its card waits on an open issue,
     and not when the queue removed this head (an ejection, above). Only when GitHub's `reviewDecision` is
     APPROVED: the bot's approval does not satisfy a code-owner review (the queue refuses it, "Waiting on code
     owner review"), so such a pull request waits — the digest lists it — and the tick after the maintainer's
     approval enqueues it. An infra ejection is re-enqueued under the same condition.
   - **a person's approval over the bot's**: when a person with write access approves a worker pull request at
     its current head after `lunate-reviewer` asked for changes there, the lane already acts on the approval; the
     feeder also dismisses those bot reviews itself, as the reviewer identity, with "Superseded by the
     maintainer's approval at the current head", reads each back and logs it, so GitHub reads it APPROVED and
     the next tick enqueues it. Only the bot's own standing requests for changes on that head — never a person's
     review, never one the bot posted after the approval. Every standing bot request for changes goes, at any
     head — one left on an older head keeps GitHub's reviewDecision from approving (#839). A dismissal GitHub
     refuses because the review is dismissed already counts as done (logged as info). A refusal is logged and
     the tick goes on.
   - **where a Decision lives**: a maintainer's Decision on a card is an entry of the card body's Decisions
     section, and nothing else (lunate-lane#104). That section is the one source for routing, the worker's
     brief and the reviewer's brief, which share one parser (`github.decision_entries`): a heading `## Decision`
     or `## Decisions`, with anything after it (`## Decision (maintainer)`), whose entries are its list items,
     dated or not, each with its indented continuation lines, and its paragraphs. A sub-heading inside it is not
     an entry. When an entry appeared comes from the card's edit history, never from a date written in it.
     A `Decision:` comment on the card or on the pull request is read by nothing: write it into the card. (A
     closed `kind/decision` issue the card waited on is quoted in both briefs from its maintainer's `Decision:`
     comment; that is settled before the card starts, so it never routes a pull request.) Before #104, routing
     and the reviewer's list read only dated list items under exactly `## Decisions`: #1145's
     `## Decision (maintainer)` paragraph was in neither.
   - **a newer Decision reworks first**: when the card's Decisions section has an entry that first appeared
     after the pull request's head commit, the pull
     request is due for a rework that carries it out — approved and green or not. It is not enqueued, armed
     auto-merge is turned off, and the rework brief quotes the entry (#839 would have merged without #624's
     newest decision). An approval on the head submitted after the entry appeared — the reviewer bot's or a
     person's — handles it (lunate-lane#96): a Decision that asks for no change (#1089: "the Purpose line stands")
     is answered by approving the head as it is, so no rework is launched, and the feeder's log says
     `#N: its Decision needs no rework — approved at <time> by <login>, after <entry>`. A request for changes
     clears nothing; with no approval after it, the Decision still reworks.
     When that Decision is the rework's only reason (no request for changes, not stuck, not a draft), the
     worker leaves the pull request ready with auto-merge off, and may conclude that no code change is required
     (lunate-lane#104: #1145's Decision only moved acceptance check 4 to `## Maintainer steps`). It then makes no
     commit and ends its report with `NO-CHANGE-REQUIRED: <why>`. The lane posts that on the pull request as a
     worker session comment that cites the Decision and carries `**No code change required**`, and requests a
     re-review: the bot's standing review on the head is dismissed ("Re-review requested: …"), so the review tick
     reviews the head again. The run's fix and idle run are handed back: it is no rework round, and the pull
     request was never a draft. The feeder reads the comment, if it is newer than the Decision: no rework, but
     the Decision still holds it (not enqueued, auto-merge off), and the log says `#N: its Decision was answered
     with no code change at <time> — no rework; it waits on a review newer than the Decision before it is
     enqueued`. The re-review's approval then clears the Decision; its request for changes is an ordinary rework
     round. A worker that changes something instead pushes as usual (a fix rework). The line counts only with no
     commit, a clean session, and the pull request still open, ready and at the same head; otherwise the run
     finishes as any rework that made no commit.
   - **a dismissed verdict is reviewed again, not reworked**: when the newest review on the pull request is the
     reviewer bot's, dismissed, at the current head, with nothing after it (a maintainer withdrew the verdict,
     usually with a Decision), the next step is a review: the feeder launches no worker (#1089: three reworks
     with nothing to change parked the card as idle), marks a draft ready with auto-merge off, and the review tick
     reviews the head. That holds even when a Decision is newer than the head commit (lunate-lane#104): the
     review reads it, and the Decision keeps the pull request out of the queue until an approval newer than it. A conflict or a red check still goes to a worker; a new commit is the ordinary rule again.
     Likewise a draft whose head carries a standing approval (a rework that changed nothing left it a draft) is
     marked ready and then enqueued, not relaunched as an orphaned draft.
     If the worker armed auto-merge on it (it does when it marks a pull request ready), GitHub's auto-merge
     usually gets there first: it enqueues the pull request the moment it reads APPROVED, and the timeline
     attributes the `added_to_merge_queue` to the arming identity, `lunate-worker` — with no feeder log line,
     since the lane did not call `enqueuePullRequest`. #843 and #849 on 2026-11-14: auto-merge armed by
     `lunate-worker` at 02:06Z and 03:59Z, the bot reviews dismissed at 07:08:13Z and 07:08:22Z, added to the
     queue by `lunate-worker` at 07:08:39Z and 07:09:17Z, before the next tick (#847 the same at 07:06:49Z, 8 s
     after the maintainer's approval). The feeder's `enqueuePullRequest` covers a pull request nobody armed.
   - **tidying, after the launches** (`scripts/cleanup.py`): a card whose lane pull request (`wt/issue-N`) is merged
     or closed, with none open and no worker running, loses its worktree, its local branch and its scratch
     directory (a merged one first has its merge commit's parent count logged — 1 is the squash the queue should
     make) — but only when nothing would be lost: no uncommitted or untracked change in the worktree, and every
     commit on the branch on an origin ref or a pull request's head as GitHub has it. Nothing is forced
     (`git worktree remove`, the branch deleted only at the tip that was checked). Before any lane worktree goes —
     a card's, a review's, a Lunate build's — every process whose working directory is inside it (a dev server, a
     .NET test host a session left) is stopped: SIGTERM, then SIGKILL; for a card, its scratch directory too, and a
     working directory deleted under its process still counts (#1111's overlay server, working in
     `scratch/issue-1111/ovl/work`, outlived its card). A scratch directory is made `u+rwx` throughout before
     it is removed — inside it only: no symlink in it is followed or changed — so a folder a session's test left
     unreadable no longer stops the clean-up (`scratch/issue-1164/enumcheck-dir2/packages`, Errno 13, 13 Dec). The process list comes from `lsof -b`, which makes
     no kernel call that can block: a stale `hard` NFS mount on the host made every plain `lsof` take ~20 s and could hang it
     for good (lunate-lane#124). One that survives, or a process list `lsof`
     cannot read, keeps that worktree — named in the log and under "Kept by cleanup" (a review's keeps its record,
     and is tried again next tick) — while the rest of the tick goes on: other cards are still tidied, launched and
     reviewed, the release step still runs. Only that clean-up step fails, by name, at the end. A card that fails the check
     is kept, logged, and listed in the digest under "Kept by cleanup" for a person. Rerun records of pull requests no longer open are pruned. Logs over 5 MB are rotated (three generations kept), Pi event logs older than 14 days are deleted, and
     review sessions left by a killed review run are cleared. A cleanup that fails fails the tick by name, but only
     after the launches.
2. **Worker** (`scripts/worker.py --issue N [--rework PR]`, started detached by the feeder). Cuts or continues
   the worktree `<state>/worktrees/issue-N` of the checkout on `wt/issue-N`, renders `templates/worker-brief.md`
   with the issue body (and the `Decision:` comment of each closed `kind/decision` issue that blocked it), and runs one Pi session on the worker model. The session has no GitHub credential; the
   lane pushes. At the branch's first commit the pull request is opened **as a draft**, without auto-merge (so
   the worker can name its `changes/<pr>.md` fragment, and Lunate's CI skips its heavy legs on work still being
   written); when the session ends with commits the branch is pushed again (never forced: a session that amended
   or rebased a commit the early open already pushed — #819 — has the pushed commit recorded as merged with its
   own tree kept, `-s ours`, when the commit is in the branch's reflog; someone else's commits are merged
   normally, and a conflict there is a named failure; the worktree setup of a relaunch does the same), the session's final report is posted
   on the pull request, and — only if the run was clean (exit 0, not stalled, nothing uncommitted, a new commit, a
   real final message) — the pull request is marked ready and then auto-merge is armed. Otherwise it stays a draft
   with auto-merge off, with a comment naming why, and the next feeder tick relaunches it as an orphaned draft. A
   final report with a **`NEEDS-PERSON: <reason>`** line (a finding nobody can meet inside the card: a
   maintainer's decision, a failure in code the diff does not touch, evidence only a real release gives) is never
   armed: the card is parked at once with that reason. Marking ready waits first for GitHub to show the pushed
   head, then for the push's own (draft) CI run to exist — marked ready earlier, the late draft run cancelled the
   ready run through CI's concurrency group on #816. After marking ready the lane waits for a CI run that saw the
   pull request as ready (its `checks.ready_job`, `plan`, ran instead of being skipped) and is not cancelled on two
   reads; if the ready run was cancelled it toggles draft then ready once. If that fails too, or no ready run
   starts, the pull request is left ready and unarmed and the card is parked naming the runs. A rework returns its pull
   request to draft, with auto-merge off, before its session starts, and is made ready again only at its own clean
   finish. The draft and auto-merge state in the comment and the log are read back from
   GitHub, never assumed. Auto-merge is armed with the merge queue's own method, read from the base branch's
   rules (no queue rule is a refusal, not a guess). GitHub may record a different `mergeMethod` on the pull
   request than the one sent (it recorded `MERGE` on #813, armed with `SQUASH`); the log shows both, and what
   actually lands is checked on the merged commit's parent count. The final report is scanned before posting: anything token- or key-shaped (GitHub
   tokens, `sk-` keys, private-key blocks, AWS keys, JWTs, `key=…`/`token=…` assignments, long opaque strings, or
   the model credential itself) has each matched span replaced by `[redacted: <kind>]` and the rest is posted (a
   repository path is no opaque string when it names a file in the worktree, or when every `/`-separated segment
   is a plain name — no `+`, `=` or empty segment, none itself a long mixed run — and the last has an extension:
   lunate-lane#100; a `/` alone exempts nothing, since AWS secret keys and base64 carry it); the
   worker log names each kind, and the full message stays in the local session log. That log and Pi's own
   session files never hold the model key either: the session's environment carries it (Pi needs it), so a tool
   call that prints the environment would otherwise write it there (five worker sessions did, 2026-11-13/14).
   Every line of Pi's output is redacted before it is written — the key whole and any 12-character run of it, and
   the strict secret shapes — and Pi's session files are scrubbed when it stops. A worktree is cut after
   `git fetch --prune`, so a branch deleted on GitHub is not continued from a stale `origin/` ref (#798). The
   review brief puts the card's dated `## Decisions` entries in its verdict rules: a finding that contradicts one
   is non-blocking (#848's ADR renumber, Decision of 2026-11-14 on #809).
   The session sandbox allows MSBuild's node sockets, `/private/tmp/MSBuild<pid>` (regex, nothing else in /tmp):
   MSBuild puts them in /tmp, not TMPDIR, and with them denied every build waited 5 minutes for nodes that
   could not connect. `dotnet test`'s IPC pipe, `/private/tmp/<32 hex>`, is allowed the same way (denied, it
   crashed). Nothing else in /tmp is writable.
   **Two harnesses.** Pi is the default; a card labelled `lane/harness-lunate` runs on Lunate — a
   pinned build of a main commit (`harness.lunate_binary`, `lunate_commit`, `lunate_sha256`; a session never
   starts on a binary whose sha256 differs, and that refusal is a setup failure) — in its unattended mode, mapped flag for flag: `-p --json` (↔ `--print --mode json`),
   the same model id, `--yolo` (↔ `--approve`), `--no-extensions` (no user `mcp.json` exists in its fresh state
   root and unattended runs never load project MCP servers, ↔ `--no-mcp`), `--offline`, `--max-steps 2000` (`harness.lunate_max_steps`; Pi has no step limit, so
   the ceiling sits above what the 5400 s time cap allows and the time cap stays what stops a session); its state root
   `LUNATE_HOME` in the session's scratch (↔ `--session-dir`), continued with `--session <id>` as reported in
   `run_started` (↔ `--session-id`). Same sandbox, same environment, the key only as `OPENCODE_API_KEY`, the
   same line-by-line transcript redaction and a scrub of `LUNATE_HOME` when it stops. A Lunate session that fails
   in setup or ends without a commit sends the card's next attempt to Pi once, logged `fallback to pi: <reason>`.
   What Lunate lacks is a lunate card, not a workaround: `--` (#869), a caller-chosen session id (#870; the
   reaper tells a Lunate session apart by its worktree path meanwhile), the credential strip breaking git's
   `GIT_CONFIG_KEY_<n>` (#871), `costUsd` for this model (#872), the bash guard inside a sandbox (#873). Every
   session is recorded (`<state>/session-stats.jsonl`), and the digest has a line per harness: sessions,
   merges, rework rounds per merge, idle runs, send-back rate, spend.
   **Updating the Lunate build is a deliberate step**, never automatic: `lane.py lunate-pin <commit>` refuses a
   commit that is not on `origin/main`, checks it out detached under `<state>/tools/src/`, runs the release
   workflow's `dotnet publish` (osx-arm64, single file) there under the session sandbox with no model key, checks
   that the built binary's `--version` names the commit, copies it to `<state>/tools/lunate-main-<sha12>/lunate`
   and writes the three keys into lane.json — which lands through a lane pull request like any other change.
   **Before every push the branch is built** (`harness.build_gate`, on). Every project holding a file the branch changes — the nearest
   `.csproj` above it, test projects under `tests/` included — is built with `dotnet build -c Release`, in the
   session's sandbox and environment without the model key. Compile errors (`file(line,col): error CS0103: …`)
   are never pushed: they go back into the same Pi session (`--session-id`) to fix, up to 2 rounds; a run that
   ends still failing is not pushed and counts as an idle run. The early open at the first commit builds too, and
   waits for a commit that builds (#856: CS0103 in a new test file, pushed because the worker built only the
   project it changed). **A build that cannot run is never a push** (lunate-lane#118): no SDK, a failed or hung
   restore (NETSDK1004/1005, NU1301), an SDK-resolver error (MSB4236, NETSDK1141, NETSDK1045), a timeout, or a
   failure with no compile-error line stops the session — at the early open too — as a launch failure: nothing
   pushed, the worktree kept, nothing charged, parked as "launch failing: lane: build could not run: …" at the cap.
   lunate#1176 pinned SDK 11.0.101 (`rollForward: disable`), the Mini had 11.0.100, and #1190–#1194 had gone out
   with no local build. **Before starting workers the feeder checks the pinned SDK**: `global.json` on
   `origin/<base>` of the product checkout against `~/.dotnet/dotnet --list-sdks`, by its `rollForward`. While it
   is missing no worker starts (nothing is charged); the feed log says `lane: SDK <v> missing` once
   (`<state>/sdk-missing.json`), the digest lists it under "Waiting on you", and its return is logged once. A
   global.json that cannot be read starts no worker either.
   **Before every push** the diff's added lines (against `origin/main`), the pull request's title and its body
   are scanned for the shapes that are secrets by construction (private keys, GitHub tokens, `sk-`/`oc_` keys,
   AWS keys, JWTs) and the model credential. A match pushes nothing, parks the card, comments once naming the kind
   and where it was found — for the diff the file and line in the branch (`docs/setup.md:3`) — and logs the same,
   never the value. Only a value that is not already on `origin/main` blocks: one main already has (a test
   fixture) is logged as "already on origin/main — not new" and passes, since a branch cut from a squash-merged
   one shows main's own content as added lines (#798); the configured credential always blocks. Cleanup keeps the worktree, branch and scratch of a card parked for a secret until it is
   unparked (digest: "Kept by cleanup"), so a person can judge the match (#798 lost both 8 minutes after its park). (The looser assignment and opaque-string rules
   apply to the report only: on a diff they would fire on ordinary code such as `cancellationToken = …`.)
   Stopping a worker with `kill <pid>` (SIGTERM, also SIGHUP or SIGINT) kills its Pi session's process group on
   the way out. If the driver is SIGKILLed, its record names the session's group, and the next feeder or
   reviewer tick that finds the driver dead kills that session before clearing the record.
3. **Reviewer** (`scripts/review.py`, every 10 minutes). For each open worker pull request that is not a draft,
   has no running worker, has every *required* check green on its head, has no review from
   `lunate-reviewer` at that head, and is not held back by an *older*, ready (not draft) and unparked open pull request (any author) that changes
   the same OpenSpec capability (`openspec/specs/<cap>/…` or a change's `specs/<cap>/…` delta) — the older one
   lands first: runs a Pi session on a reviewer model — `models.reviewer.full` (`opencode-go/gpt-6-luna`) for any
   pull request touching `src/`, `tests/`, `openspec/` or `.github/` (or whose file list is empty), and
   `models.reviewer.light` (`opencode-go/glm-5.3-flash`) for docs-only; the config refuses either one equal to the
   worker's, and the posted review names the model it ran on — in a detached worktree at the head, with the diff and the issue in `templates/review-brief.md`. The
   brief also carries the other open pull requests on the same capabilities and the worker's session report: the
   reviewer compares the spec delta with main's spec and with theirs, and checks the worker's **Intent
   decisions** (the grill-me questions it answered itself). It requests changes **only for a blocking finding**: an
   acceptance check not met, a behaviour or spec defect, a red or missing required gate, a missing changelog
   fragment or archive, a fragment bullet that is not a release note (lunate-lane#108: one that addresses the
   reviewer, describes the process — triage, rework, review responses, CI history — or claims an acceptance
   check's status), a breaking change whose bullet lacks the `Breaking:` prefix, an OpenSpec lifecycle
   violation, a scope violation (a change outside the card's
   `area/*`, which the brief names; a small cleanup in the card's own area is not one — and overlap with another
   open pull request never is: a merge conflict is a rework already), and a test the acceptance asks for that would pass with the change reverted (any
   other such test is non-blocking). Everything else — wording, style, the pull request's
   description, suggestions — goes under **Non-blocking** in an approval.
   **A fragment is release notes** (lunate-lane#108: 0.10.0 assembled 564 lines, much of it triage and rework
   history). `changes/<pr>.md` ships word for word: each bullet says what changed for someone using Lunate, in
   1–3 sentences, under Added/Changed/Fixed. An eval, CI or dev-tooling change goes under `### Development`, and
   the reviewer never sends a fragment back for using that heading (lunate-lane#121: lunate#1225, #1227 and #1229
   each lost a round to it); a change that breaks a public type, a setting or an extension API starts its bullet
   with `Breaking:`. Everything the reviewer needs — a triage, how each finding was
   answered, each acceptance check's status, why there is no OpenSpec change, a Decision reference — goes in the
   worker's session report, which the lane posts on the pull request in place of a description the worker
   cannot edit, or in the OpenSpec proposal. Test evidence is CI's: the reviewer
   never asks the worker which tests it ran. A **`NEEDS-PERSON:`** line counts only at the start of a line, in a
   review or a worker's report; a mention inside a sentence is not one, nor is a line that denies the
   need (`NEEDS-PERSON: none.`, `no`, `n/a`, `not required`). One whose first sentence is about the
   card's **Maintainer steps**, or a check only evidence after the merge or outside this repository can satisfy
   (a `merge_group` wall time "before and after", a nightly, the lane's own briefs), is not one either: those are
   the maintainer's after the merge. Both briefs say so, and the reviewer lists such a check under
   **Non-blocking** as "maintainer step after merge" and judges the rest; the worker logs and ignores such a
   line, a review with it is an ordinary approval or rework, never a park (a merge-first reason still waits).
   **A measured run is the maintainer's, never a worker's** (after #1146: three reviews asked #1153 for "a
   measured run" of check 3, and the third rework started a full SWE-bench run through the Mac's Podman on the
   shared allowance). The worker brief says a worker never runs `scripts/eval/*`, `scripts/eval.sh`, podman or
   docker; a check that needs a measured run (a benchmark, an eval, a rate or a timing from running the agent or a
   model) is stated in the worker's report and the worker stops. The review brief says never to ask a worker for a
   measured run: such a check, still open, is not blocking — the reviewer flags it with a
   `MEASUREMENT: check <n> — <what to run>` line at the start of a line and approves when nothing else blocks. That
   reverses #1035's rule for measured runs only (#1035 is why any other check deferred to a maintainer is still a
   request for changes): a flagged check is never turned into one (`review.deferred_acceptance`). The lane keeps an
   approval's flags (`<state>/measurements/<pr>.json`, replaced by the next approval) and the digest lists them under
   "Measurements to run" once the pull request has merged, for the maintainer to run (`wall_e_eval.py`). The worker's brief says to archive the
   OpenSpec change once, as the last commit of the round it expects to be approved, and never to revert an archive
   (lunate-lane#123: #1175 and #1206 reverted and re-archived every rework round, ~96 files a round); a conflict
   in `openspec/specs/**` after the archive stops the worker with `NEEDS-PERSON`, never resolved by hand. The brief
   carries a non-blocking note when the pull request archives the same change in more than one commit
   (`review.archive_churn`). The
   session writes its review as Markdown and hands it in with `scripts/verdict.py --event …` (run with the system
   python: the lane's venv is outside the reviewer's sandbox), which writes `verdict.json` once and atomically —
   a temporary file, then a no-clobber link — and refuses a second verdict, logged by the review job as an
   ERROR; the first stands. A verdict the command did not write is not used. The lane re-reads the pull request and, only if it is still open at the same
   head, posts a real review — `APPROVE` or `REQUEST_CHANGES` with the findings — as `lunate-reviewer`. It then
   reads the review back, and if GitHub names any other author the run exits non-zero. A review run records
   itself in `<state>/reviewing/<pr>.json` with its session's group; if it is `kill -9`ed, the next review or
   feeder tick kills that exact session and removes its worktree, as for workers. A submitted review cannot
   be deleted, so a person has to dismiss it. A missing or malformed verdict posts nothing.
4. **Merging** is GitHub's: the ruleset (one approval, code-owner review for `adr/`, required checks, merge queue)
   plus the auto-merge the worker armed.
5. **Digest** (`scripts/digest.py`, daily). One short message on stdout and in `<state>/digest/latest.md`. It
   opens with **Waiting on you**, short enough for a phone: open `kind/decision` issues (oldest first, with the
   open cards each blocks), every parked card whatever its reason (the reason and a link), a park whose label or
   assignment failed, pull requests that are ready
   and green but still need a maintainer's or code owner's approval (the bot approved the head, or it carries no
   card) — `code-owner review: #n (paths)` when the paths it changes are in CODEOWNERS — and a card still open after the pull request closing it merged. Then: open issues in the milestone; WIP against its limit, with what is in flight (as the feeder counts it); every open
   pull request with its state; what is stuck and why (a worker pull request that is red, conflicting or out of
   the merge queue for a real failure, "stuck in queue" after two infra re-enqueues at one head, any pull request
   open for more than a day, and a card whose last worker run failed by name before its session could end —
   "worker died: <reason>", also in `lane.py status`, and a card whose launch keeps failing before any session
   starts — "launch failing: <reason>" — or whose worker's commits keep failing to push — "push failing:
   <reason>"); the parked cards and why; the umbrella cards, each with how
   many linked cards (open blockers and open sub-issues) are still open; **Merge queue since yesterday**
   ("re-enqueued #n (infra)", "rework #n (queue conflict)", "rework #n (queue failure: <job>)", from
   `<state>/queue/events.jsonl`); and what merged since yesterday, with titles.

## Files

| File | What it does |
| --- | --- |
| `lane.json` | The one config: repo slug, milestone, base, WIP limit, App slugs, the worker model and the full and light reviewer models, labels, Pi harness settings, paths. |
| `scripts/common.py` | Config loading, the named errors, `gh`/`git`/GraphQL/REST calls that raise instead of returning empty, templates, logs, locks, the cron job wrapper. |
| `scripts/github.py` | Reads of GitHub's state: milestone cards with dependency edges, open pull requests, one pull request in full, required checks; the check and review verdicts. Each check is judged by its newest check run on the head (a rerun attempt or a newer workflow run wins), and stays pending while a run or attempt of its workflow that will produce it again is queued or in progress — so the draft run's deliberate `ci-ok` failure stops counting once the pull request is ready. |
| `scripts/cards.py` | The feeder's pure decisions: order, pins, WIP and area limits, rework before new work. |
| `scripts/release.py` | `lane.py release`: preflight, release pull request, the maintainer's approval, merge, tag, published release, channels, mirror, smoke, milestone (#21). |
| `scripts/harness.py` | Runs one headless Pi session under `sandbox-exec` with a minimal environment, its own HOME and a stall watchdog; the running-worker records, orphan clean-up, idle-run and rework counts. |
| `scripts/secret_scan.py` | The secret shapes, shared by the report scan and the scan before every push. |
| `scripts/feed.py` | Cron entry point: the feeder. |
| `scripts/cleanup.py` | The feeder's tidying: finished cards' worktrees and branches, log rotation, dead review runs. |
| `scripts/worker.py` | The detached driver for one card's worker session. |
| `scripts/review.py` | Cron entry point: reviewer dispatch. |
| `scripts/digest.py` | Cron entry point: the daily digest. |
| `scripts/lane.py` | A person's commands for one card: `status`, `park --reason`, `unpark` (refused while its worker runs). |
| `scripts/dispatch_card.py` | A card becomes (or reuses) its pull request: reads the issue, checks the branch, writes the body: `Closes #n` and a link to the card, no card copy. |
| `scripts/open_pr.py` | Pushes and opens a pull request as `lunate-worker`, optionally arms auto-merge, comments as the worker. |
| `scripts/identity.py` | Mints installation tokens for either App. |
| `templates/worker-brief.md` | The worker's fixed brief: OpenSpec lifecycle, archive once and never revert it, the changelog fragment (a release card — title starting `chore(release)` — may edit `CHANGELOG.md` and needs none), run only the named tests, and `NEEDS-PERSON` to stop for a person. |
| `templates/review-brief.md` | The reviewer's brief and the verdict file format. A release pull request (`release/<version>` branch or `chore(release)` title) may edit `CHANGELOG.md` without a fragment; a check no pull request can evidence gets `NEEDS-PERSON` (an approval carrying it is posted as a request for changes). Who opens and merges release pull requests is not decided yet. |

## Configuration

`lane.json` is checked in. Runtime inputs outside the repository:

- `~/.config/lunate-lane/app.json` — App and installation ids and key paths (see Credentials).
- `~/.config/lunate-lane/pins.json` — optional, `{"cards": [812, 790]}`: these cards first, in this order. Pins
  change the order only, never the limits. Absent means no pins; a malformed file stops the feeder.
- The model credential for Pi: `~/.config/lunate-lane/env` (`harness.credential_file`), a dotenv file holding
  `OPENCODE_GO_API_KEY=…` (`harness.credential_key`). It must be mode 600 — any other mode is refused and the
  session does not start. It is exported to the session as `harness.credential_env` and never logged or put in
  argv. (The old lane's `~/.hermes/.env` is no longer read.)
- `plan` in `lane.json`: `usage_url`, `limit_percent` and `reserve_percent` for the plan-meter gate (see How
  the loop runs). The meters are read with the same model credential.
- State: `~/.local/state/lunate-lane/`: `locks/`, `logs/`, `workers/` (one pid file per running worker, with
  its session's process group), `attempts/` (idle-run, rework and fix counts, and parks — read and changed with `scripts/lane.py`),
  `worktrees/`, `reviews/`, `reviewing/` (one record per running review), `scratch/` (each session's TMPDIR and its own `home/`), `sessions/` (Pi event logs),
  `digest/`.
- The session's HOME: `<scratch>/home`, wiped and reseeded before every session. It gets copies of
  `~/.pi/agent/settings.json`, `models-store.json` and `bin/fd` (not `auth.json`; the credential is passed in the
  environment), and a `.gitconfig` holding only the checkout's `user.name` and `user.email`. `NUGET_PACKAGES`
  points at the real `~/.nuget/packages` cache.
- The session's PATH: the lane's own, `/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin` (with
  `~/.dotnet` first, and `DOTNET_ROOT=~/.dotnet`, always — never `/usr/local/share/dotnet` through
  `/usr/local/bin`), or `harness.path` in `lane.json` — never the caller's. A session must run the
  same `pi` and `node` from cron, a terminal or an orchestrator: `lane.py rereview 927`, run by an orchestrator whose
  PATH put a bundled node v22 first, died twice by SIGSEGV (`process.title` under the sandbox, #59). A session that
  dies by a signal is reported by name (`killed by SIGSEGV (rc -11)`), and `rereview` then exits non-zero.

## Releases

A release is one deterministic command (`scripts/release.py`, lunate-lane#21), and the trigger is the milestone,
not a clock (lunate-lane#78): **when the milestone the feeder works is complete, or on a maintainer's word**. A
version number then says what it contains: `0.8.0` means 0.8.0's scope shipped, and its changelog section matches
the milestone.

- **When the milestone is complete**, checked daily from cron (07:00, below): `lane.py release --train --yes`
  releases the milestone the feeder works once it has no open issue or pull request left. It does nothing while
  another release is open, when main has no changelog fragment (no pull request with a release note has merged
  since the last tag), or while the milestone still has open cards (`0.8.0 still has 3 open card(s)`). A straggler
  holds the release until someone moves it to the next milestone by hand — an explicit decision, not a clock's.
  Only the cron line passes `--yes`. By hand, `--train` asks for the version to be typed back from a terminal, and
  is refused with no terminal (an agent's shell has none: 0.6.0 was cut that way by accident on 2026-11-22).
  `--train --dry-run` says what it would cut and changes nothing.
- **On a maintainer's word**, any day, relayed by the orchestrator: `lane.py release <version>` — the way to ship
  something urgent mid-milestone. Open cards do not hold it: they move to the next milestone at the cut.

    .venv/bin/python scripts/lane.py release 0.5.0             # record the intent, advance as far as it can
    .venv/bin/python scripts/lane.py release --train --dry-run # what the train would cut; changes nothing
    .venv/bin/python scripts/lane.py release --status          # where it is and what it waits on
    .venv/bin/python scripts/lane.py release 0.5.0 --resmoke   # dispatch the smoke again after a fix
    .venv/bin/python scripts/lane.py release --abandon "wrong version"   # drop the record; GitHub is left as it is
    .venv/bin/python scripts/lane.py release --fix-pr 1012     # tag the open release on a merged release fix

No model session decides or edits anything on this path. Each step reads GitHub, does one thing and reads it back;
a step that is done is skipped, so running it again is always safe, and the feeder tick advances an open release
every 10 minutes. A step that needs a person stops by name (`blocked — …`): the command exits 1, the feeder tick
fails with it, and the digest's first line says it.

1. **preflight**: the milestone named by the version exists (its open cards do not hold the release), main's
   `ci-ok` is green, the version is newer than `<Version>` on main, and main's `scripts/changelog-assemble` has
   `--release`. Then the self-test: every helper in `release.HELPERS` runs once with `--help` the way a step runs
   it (`python3 -I`, in the session sandbox), so an import error blocks here rather than halfway through.
   A red main is said once per head and cause, not every tick (lunate-lane#127): the feeder records it as the
   release's `main_red`, and a repeat logs nothing and fails nothing. When every leg that did not pass was
   cancelled before a step ran and `ci-ok` failed only at its aggregating step, the tick logs `main red: runner
   capacity at <sha> (<legs> cancelled before a step)` and does not fail; any other red fails the tick once.
   Only the jobs `ci-ok` waits for count (lunate-lane#129): the lane reads `ci-ok`'s `needs:` from the run's
   workflow file at main's head, so a failing job outside it (`red-main-issue`, which files the red-main card)
   does not make a capacity red real; a workflow it cannot read counts every job.
   `lane.py release` and the status line still say it every time.
2. **pr**: `release/<version>`, `chore(release): <version>`, by `lunate-worker`. `changelog-assemble --release
   <version>` and `--check` run in the session sandbox on a fresh worktree. The result may change only
   `CHANGELOG.md` and `Directory.Build.props` and delete fragments. The pull request is ready, not armed, and its
   body carries the changelog as it ships and the pre-release checks as tick boxes. Above them it warns, and
   the tick logs, about any fragment the cut assembled that is over 15 non-blank lines and an assembled section
   over 150 (`release.size_warnings`, lunate-lane#108): a warning for the maintainer, never a block. It is cut only once no pull
   request in the merge queue adds a changelog fragment (`changes/<its number>.md`). **The fragment hold**: from
   the release's start until its pull request merges, the feeder enqueues no pull request that adds one, and says
   so in its log. Auto-merge would bypass that, so during the hold a worker leaves a pull request that adds a
   fragment unarmed, and the feeder turns auto-merge off on one already armed; both are enqueued once the hold
   ends (lunate#1014 was queued by auto-merge on approval while 0.6.0's fix #1012 was open). A fragment that lands
   in between would ship in neither changelog, because the release's squash deletes only the fragments it saw
   (lunate#1003 after #1006 broke v0.6.0's gate).
3. **merge**: the one human gate. Only the maintainer's (`parked.assignee`) latest review at the head being an
   approval lets the release job enqueue it. The feeder never enqueues a release-owned branch
   (`github.release_owned`), and the reviewer bot skips it (no card). A fragment that reached main after the cut
   some other way (a person's merge) blocks the enqueue by name: close the release pull request and delete its
   branch, and the next advance cuts it again from main.
4. **tag**: `v<version>` on the merged commit, as `lunate-worker`, read back. `release.yml` publishes it. First,
   `changelog-assemble --check --tag v<version>` runs on that commit in the sandbox, the check `release.yml`'s gate
   runs, so a commit the gate would refuse is never tagged. A release fixed after its merge is tagged on the fix:
   a `chore(release)` pull request recorded with `lane.py release --fix-pr N`. Record it once the fix is open: until
   it merges, the feeder holds fragments as it does for the release pull request, and the tick logs the tag as
   waiting on the open fix, not as blocked. A tag already on the old
   commit is deleted by a person first, and only when nothing was published from it. `published` reads only the
   Release runs on the tag's own commit.
5. **forward** (stable only), the cut: every open issue and pull request of the milestone moves to the next minor
   one (created if missing), as `lunate-worker`, and the feeder is pointed at it through `<state>/milestone.json`,
   which overrides `lane.json`'s `milestone`. The milestone's description moves too: the next one is created with
   it, or gets it when it has none (one it has is never overwritten), and the released one keeps its own. A card
   mid-rework moves with its pull request, and its rounds go with it (they are kept by card). Recorded in
   `release.json`, so it runs once.
6. **published**: the tag's Release workflow succeeded, and the release reads back published with six assets
   including `SHA256SUMS`.
7. **channels** (stable only): `chore/<version>-channels`, filled by `scripts/fill-release-hashes` and `docs-sync`
   in the sandbox, ready and not armed. Once it is green and its files are only the channel manifests and the
   README, the reviewer identity approves it (a check of the diff's shape) and the release job enqueues it. When
   the fill changes nothing, main already carries them: the step is recorded as done with no pull request.
8. **mirror** (stable only): the Homebrew tap's formula and the Scoop bucket's manifest get main's copies, through
   the contents API as `lunate-worker`. The App must be installed on both repositories.
9. **smoke**: `smoke.yml -f tag=v<version>`, dispatched once and waited for. Its `smoke-gate` job decides, not the
   run's conclusion (lunate-lane#132): the gate passes a macOS leg that never got a runner, and the run still ends
   `failure` (lunate#1231). The release then goes on, and `macOS smoke not run: capacity (<legs>)` is logged once,
   kept in the release's record and shown in its done line. A run with no `smoke-gate` job is judged by its conclusion.
   While lunate's capacity retry is still coming (every red leg never got a runner, before attempt 4, the last job under
   4 hours ago), the step waits instead of blocking, so the ticks log no `FAILED` (lunate-lane#134).
10. **close** (stable only): anything opened in the milestone since the cut moves forward too. Then the milestone
    is closed and read back closed with no open item, so its counts are what shipped.

The intent is `<state>/release.json`; a finished or abandoned one moves to `<state>/releases/<version>.json`.

## Tests

    cd ~/dev/lunate-lane
    .venv/bin/python -m pip install -r requirements.txt   # once, or after requirements.txt changes
    .venv/bin/python -m unittest discover -s tests -v

Every decision has a unit test without network: ordering, pins, WIP and area limits, rework before new work,
review skipping, the re-check before posting, and the error paths (a failed read stops the decision). The
worker tests use real temporary git repositories. `tests/test_identity.py` is the one live test: it mints a token
for each App and makes one harmless read, and skips when `app.json` is absent.

Every test runs under a timeout (`tests/__init__.py`): one that runs longer than `LANE_TEST_TIMEOUT` seconds
(default 120; `0` turns it off) fails with a traceback of where it was stuck, and the run goes on (lunate-lane#124).

Each cron job also has a safe manual mode: `scripts/feed.py --dry-run` and `scripts/review.py --dry-run` say what
they would start, and start nothing.

## Installing the crons (for the orchestrator)

Not installed by this repository. Run them from the main checkout only, with this repository's `.venv`. Add to
the orchestrating user's crontab (`crontab -e`):

    PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin
    LANE=/Users/danielwallner/dev/lunate-lane
    */10 * * * *  cd $LANE && .venv/bin/python scripts/feed.py   >> $HOME/.local/state/lunate-lane/logs/cron.out 2>&1
    5-59/10 * * * * cd $LANE && .venv/bin/python scripts/review.py >> $HOME/.local/state/lunate-lane/logs/cron.out 2>&1
    0 7 * * *     cd $LANE && .venv/bin/python scripts/digest.py
    0 7 * * *     cd $LANE && .venv/bin/python scripts/lane.py release --train --yes >> $HOME/.local/state/lunate-lane/logs/cron.out 2>&1

`PATH` must reach `gh` and `git`; sessions get their own PATH, see above. The last line is the release train,
checked daily; once it cuts, the feeder tick advances the release every 10 minutes. The digest prints its message on stdout, so whatever runs that line
delivers it (cron mail, or the orchestrator's own scheduler capturing stdout). Before the first real tick, run
`feed.py --dry-run` and `review.py --dry-run` by hand and read what they would do.

**WIP is 5** (`wip_limit` in `lane.json`); the first unattended nights ran at 3. Retire the old jobs in
`~/.hermes` that feed, review or label the same repository, so two lanes never drive it at once.

## Known limitations

- **A merge closes its card only if `lunate-worker` may write issues.** The worker arms auto-merge, so the merge
  queue merges as `lunate-worker`, and GitHub closes the `Closes #n` issue as that actor. With the App's
  `issues: read`, #813 merged and #794 stayed open (people's pull requests with the same line closed theirs). The
  App needs **Issues: write** (App settings → Permissions, then accept the change on the installation). Until
  then the digest lists every card still open after its pull request merged, under "Waiting on you".
- **The sandbox is the v1 boundary, and it is deny-by-default for writes; a separate macOS user is the
  follow-up.** Every Pi session — worker and reviewer — runs under `sandbox-exec` with a profile
  (`harness.sandbox_profile`) that:
  - denies **every write** except: the session's own scratch (its HOME and TMPDIR) and worktree; what git needs to
    commit there (`.git/objects`, the worktree's own `.git/worktrees/<name>`, and for a worker its own
    `refs/heads/wt/issue-N` and that ref's log — no other ref, since cleanup trusts `refs/remotes/origin`; the
    folders holding them, which git removes when gc packs the refs they held, may be created by the session (the
    folder itself, `refs/heads/wt` and `logs/refs/heads/wt`, never another card's ref in it — lunate-lane#113) and
    are made by the driver before every session too; a branch that is only in `packed-refs` is written as a loose
    ref at the commit it is already at before every session (`harness.materialise_ref`: written directly under
    `<ref>.lock`, since `git update-ref` with an unchanged value writes nothing); and the checkout is set to
    `gc.packRefs=false` when a branch worktree is cut — lunate-lane#111); the
    NuGet package cache the lane points sessions at; `/dev/null` and `/dev/tty`. Inside those, the worktree's
    `.git` pointer and the admin directory's `gitdir`, `commondir` and `config.worktree` stay denied. So the
    lane's code, its state, the checkout's config and hooks, the user's dotfiles (`~/.zshrc`, `~/.gitconfig`),
    `~/Library/LaunchAgents` and Homebrew's prefix are all out of reach — tested by running each write;
  - denies **reading** `~/.config/lunate-lane` (the App keys, `app.json`, the model key, the push's askpass
    files), `~/.hermes`, `~/.ssh`, `~/.config/gh` and `~/Library/Keychains`;
  - denies process-info calls on any process outside the session's own sandbox;
  - denies running — and reading, so they cannot be copied and run — `launchctl`, `crontab`, `at`/`atq`/`atrm`/
    `batch`, `osascript` and `open`: the tools that would start or schedule work outside the sandbox;
  - **runs no container and no eval** (after #1146, whose rework reached the Mac's running Podman machine through
    its API socket — `podman --remote`, `curl --unix-socket`, a `docker` shim of its own — and ran SWE-bench on the
    shared allowance; the model key is in every session's environment, since Pi needs it, so the block is not the
    key): a container client (`podman`, `podman-remote`, `docker`, `nerdctl`, `buildah`, `skopeo`, `lima`,
    `container`) is not run wherever it lies, and an installed one (under `bin/` or `libexec/`) is not read, so
    not copied; no engine socket can be connected to (`*docker*.sock`, `*podman*.sock`, anything in a `podman/`
    folder or under `.docker/`, `.colima/`, `.lima/`, `.rd/`, `.orbstack/`); a container VM's state is neither
    read (the machine's ssh key) nor written; and the repository's eval entry points (`scripts/eval/*`,
    `scripts/eval.sh`) are not executed. Run through an interpreter they are refused before they start
    (exit 126, with the reason): the session's `PYTHONPATH` carries `sandbox/python/sitecustomize.py` (a script
    under `scripts/eval/`, or `-m` on one) and its `BASH_ENV` `sandbox/bash_env.sh` (a one-shot DEBUG trap, since
    bash 3.2 has not set `$0` while it reads BASH_ENV). Their modules stay importable and `--help` alone runs:
    the repository's tests do both. Tested for real with the key present (`NoEvalNoContainerTests`), each rule
    checked by removing it. Not covered: a session that deliberately strips the interpreter guards and runs an
    eval through `python -I` or `sh` gets no container and no engine socket, so a SWE-bench run fails at once,
    but a pure model eval (`scripts/eval.sh` run that way) is stopped only by the brief.

  The lane's own git never takes a worktree's location from its pointer files: it passes `--git-dir` and
  `--work-tree` it computes, checks the admin directory's `gitdir` and `commondir` (git follows `commondir` even
  with `GIT_COMMON_DIR` set), runs with no system config and an empty lane-owned global config, with fsmonitor,
  hooks and credential helpers neutralised, and diffs with `--no-textconv --no-ext-diff`. Every path the lane
  deletes is resolved and refused unless it lies inside the state directory.

  What it does not cover:
  - `sysctl(KERN_PROCARGS2)` is not mediated by the sandbox on this macOS, so a session can still read the
    argv and environment of any process of the same user. The lane therefore keeps secrets out of both: the
    push's token reaches git through a `GIT_ASKPASS` helper that reads a mode-600 file in a denied directory,
    and answers only a prompt for exactly `https://x-access-token@github.com`. Files a killed push left there are
    swept at the start of every feeder tick and every push. The push itself goes from a
    lane-private bare mirror (`<state>/push-mirror.git`, whose config is checked; the branch's copy there is read
    back, since git drops a ref from a shallow checkout and still exits 0, and a shallow checkout is deepened
    from its `origin` first — #1087) to the explicit URL
    `https://github.com/lunate-agent/lunate.git`, with system and global config off and hooks pointing nowhere,
    so nothing a session writes into the checkout's config (a `pushurl`, an `insteadOf`) decides where the
    token goes. The model key is in the session's own environment by design.
  - **Direct calls to macOS services.** The profile allows everything that is not a file write, a secret read,
    or another process's information — so a session can still talk to system services over Mach/XPC itself
    (launchd, the keychain's securityd, LaunchServices) rather than through the command-line tools the
    profile blocks. That is
    the remaining risk this sandbox does not close; running sessions as a separate macOS user is the follow-up
    that does.
  - Filters and diff drivers named by a branch's `.gitattributes` still run in the lane's git when the
    checkout's own `.git/config` defines them; sessions cannot write that file, and the lane's git ignores the
    global and system config where a planted one would otherwise sit.
  - The login keychain's *service* (securityd) is reachable over Mach IPC even though its files are denied;
    sessions get no git credential helper — their git reads neither the system config (Homebrew's
    `osxkeychain`) nor the user's global config (`gh auth git-credential`), only their own identity — so nothing in
    them asks the keychain for a GitHub credential. Denying the service itself could not be verified and is not
    done.
  - `sandbox-exec` is deprecated by Apple and the profile language is undocumented; a macOS update could change
    what it enforces. `tests/test_harness.py` checks the profile against the real `sandbox-exec` on every run.

  The session still runs with `--approve` as the lane's uid. Running sessions as a separate macOS user that
  cannot read the keys, write the lane, or see the lane's processes remains the follow-up.
