"""Cron job: one short daily message — what waits on a maintainer first, then the milestone, WIP, the open pull
requests, what is stuck and why, the parked cards, and what merged since yesterday.

    .venv/bin/python scripts/digest.py

The message goes to stdout (the cron job's delivery) and to `<state>/digest/latest.md`. A read that fails
fails the digest: a digest that silently leaves out what it could not read would report a quiet lane.
"""

from __future__ import annotations

import datetime
import pathlib
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from scripts import cleanup, common, github, harness, parked, plan_meter, release  # noqa: E402
from scripts.common import GhError, LaneError  # noqa: E402

JOB = "digest"
MERGED_LIMIT = 100


def pull_state(p: github.Pull, required: frozenset, reviewer: str) -> str:
    """One phrase for where a pull request stands, from GitHub's own state only. One in the merge queue is queued,
    whatever its auto-merge reads (#1022, enqueued by the release job with auto-merge off, read as held)."""
    if p.in_queue:
        return "in the merge queue"
    if p.waits_on:
        return github.waits_line(p.waits_on) + (" (auto-merge still armed)" if p.auto_merge else "")
    if p.draft:
        return "draft"
    checks = github.check_state(p, required)
    if checks == "failing":
        return "required checks failing"
    if p.mergeable == "CONFLICTING":
        return "merge conflict"
    if checks == "pending":
        return "checks running"
    verdict = github.verdict(p, reviewer)
    if verdict == "CHANGES_REQUESTED":
        return "changes requested"
    if verdict == "APPROVED":
        if p.disarmed_by:
            return f"approved, auto-merge turned off by @{p.disarmed_by}"
        return "approved, auto-merge armed" if p.auto_merge else "approved, auto-merge NOT armed"
    return "awaiting review" + ("" if p.auto_merge else " (auto-merge not armed)")


def merged_since(cfg: common.Config, since: datetime.datetime) -> list[dict]:
    stamp = since.strftime("%Y-%m-%dT%H:%M:%SZ")
    merged = common.gh_json("pr", "list", "-R", cfg.slug, "--state", "merged", "--search", f"merged:>={stamp}",
                            "--limit", str(MERGED_LIMIT), "--json", "number,title,mergedAt,closingIssuesReferences")
    if not isinstance(merged, list):
        raise GhError("the merged pull requests came back as something other than a list")
    if len(merged) >= MERGED_LIMIT:
        raise GhError(f"{MERGED_LIMIT} or more merges in a day — the list may be truncated")
    return sorted(merged, key=lambda m: m["number"])


def age_days(created: str, now: datetime.datetime) -> float:
    opened = datetime.datetime.fromisoformat(created.replace("Z", "+00:00"))
    return (now - opened).total_seconds() / 86400


PARKED_WHY = harness.PARKED_WHY  # the wording lives in harness: the held train's lines say it too
parked_line = harness.parked_line


def in_flight(cfg: common.Config, pulls: list, running: dict, parked=frozenset()) -> list[str]:
    """What counts toward WIP, as the feeder counts it: each worker pull request's card, and each running worker,
    a worker and its own pull request once. A parked card with no worker running does not count."""
    items, seen = [], set()
    for p in sorted((p for p in pulls if p.author == cfg.worker_app), key=lambda p: p.number):
        key = p.card if p.card is not None else ("pr", p.number)
        if key in seen or (p.card in parked and p.card not in running):
            continue
        seen.add(key)
        items.append(f"#{p.number} (card #{p.card}" + (", worker running)" if p.card in running else ")")
                     if p.card is not None else f"#{p.number}")
    items += [f"card #{card} (worker running, no PR yet)" for card in sorted(running) if card not in seen]
    return items


def stuck(cfg: common.Config, pulls: list, required: frozenset, now: datetime.datetime,
          running=frozenset(), parked=frozenset(), requeued: dict | None = None) -> list[tuple]:
    """(number, why) for every open pull request that is stuck: a worker PR that is red, conflicting or out of
    the queue, or an orphaned draft (the feeder sends those back), and any pull request open for more than a
    day, with its state."""
    found = []
    for p in sorted(pulls, key=lambda p: p.number):
        why = github.stuck_reason(p, required, cfg.reviewer_app) if p.author == cfg.worker_app else None
        if why is None and p.author == cfg.worker_app and github.orphaned_draft(p, running, parked):
            why = "orphaned draft — no worker on it; the feeder relaunches it"
        if why is None and p.author == cfg.worker_app:
            why = queue_stuck(p, (requeued or {}).get(p.number, ()))
        age = age_days(p.created, now)
        if why or age > 1:
            parts = [why] if why else [pull_state(p, required, cfg.reviewer_app)]
            if age > 1:
                parts.append(f"open {age:.0f}d")
            found.append((p.number, " — ".join(parts)))
    return found


def queue_stuck(p: github.Pull, removals: tuple) -> str | None:
    """'stuck in queue' for a pull request the queue removed at its head for an infra reason again after the feeder
    re-enqueued it REQUEUE_LIMIT times, or whose re-enqueue did not take (`removals`: the removals of this head the
    feeder acted on — the latest among them, and still out of the queue)."""
    e = p.ejection
    if e is None or e.kind != "infra" or p.in_queue or e.at not in removals:
        return None
    if len(removals) <= github.REQUEUE_LIMIT:
        return (f"stuck in queue — the re-enqueue after removal {len(removals)} at {p.head[:8]} did not take "
                f"(see feed.log); last: {e.reason}")
    return (f"stuck in queue — removed {len(removals)} times at {p.head[:8]}, re-enqueued {github.REQUEUE_LIMIT}; "
            f"last: {e.reason} ({_short(e.why, WAIT_REASON + 40)})")


WAIT_TITLE = 32
WAIT_REASON = 60


def _short(text: str, limit: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _home(path: pathlib.Path) -> str:
    home = str(pathlib.Path.home())
    return "~" + str(path)[len(home):] if str(path).startswith(home + "/") else str(path)


def _left_open(cfg: common.Config, number: int) -> bool:
    """Whether an open card a merge closes was left open by mistake: the feeder's own check (`github.closed_card`),
    so a card reopened after that merge is open work, not a close to do (#979 after #1014). Unreadable keeps the
    line: a close to check is safer than one hidden."""
    try:
        return github.closed_card(cfg, number) is not None
    except GhError:
        return True


def waiting_on_you(cfg: common.Config, decisions: list, pulls: list, required: frozenset, parked: dict,
                   merged: list, cards: list, flag_errors: dict | None = None, codeowners: tuple = (),
                   train: tuple | None = None, lane_code: dict | None = None, sdk_missing: str = "",
                   plan_hold: str = "") -> list[str]:
    """The lines a maintainer acts on, short enough for a phone: open decisions (oldest first, with the cards each
    blocks), every parked card whatever the reason (its reason and a link), a park whose label or assignment
    failed, pull requests waiting for a maintainer's approval (`code-owner review: #n (paths)` when the bot approved
    and the paths it changes are code-owned: the feeder enqueues it on the tick after that approval), a merge that left its card
    open, and a release train held on open cards (`release.train_held`): each one by number and what it is."""
    url = f"https://github.com/{cfg.slug}"
    lines = []
    if plan_hold:  # the opencode-go plan's meters hold every new session (lunate-lane#119)
        lines.append(f"  {plan_hold}: no worker or reviewer session starts until it drops")
    if sdk_missing:  # the feeder starts no worker until it is installed (lunate-lane#118)
        lines.append(f"  lane: SDK {sdk_missing} missing — global.json pins it; install it in ~/.dotnet")
    if (lane_code or {}).get("behind"):  # the feeder's last tick: the code cron runs is not what main says
        lines.append(f"  lane code {lane_code['behind']} commit(s) behind origin/{common.LANE_BASE}: pull "
                     f"{_home(common.ROOT)}")
    if train:
        milestone, blockers = train
        lines.append(f"  train held: {milestone} by " + ", ".join(f"#{b.number} ({b.short})" for b in blockers))
    for d in decisions:
        blocks = (" — blocks " + ", ".join(f"#{n}" for n in d.blocking)) if d.blocking else ""
        lines.append(f"  decide #{d.number} {_short(d.title, WAIT_TITLE)}{blocks}")
    pr_of = {p.card: p.number for p in pulls if p.author == cfg.worker_app and p.card is not None}
    still_open = {c.number for c in cards}
    for number in sorted(parked):  # every park needs a person, whatever its reason (a closed card's is cleared)
        link = f"{url}/pull/{pr_of[number]}" if number in pr_of else f"{url}/issues/{number}"
        lines.append(f"  parked #{number}: {_short(parked_line(parked[number]), WAIT_REASON - 5)} {link}")
    for number, error in sorted((flag_errors or {}).items()):
        lines.append(f"  card #{number}: {cfg.parked_label} / @{cfg.parked_assignee} FAILED — "
                     f"{_short(error, WAIT_REASON + 40)}")
    for p in sorted(pulls, key=lambda p: p.number):
        if not github.waits_for_approval(p, required, cfg.reviewer_app):
            continue
        owned = github.owned_paths(p.files, codeowners) if p.card is not None else ()
        if owned:  # the bot approved; GitHub wants the code owner's too before it can be enqueued
            lines.append(f"  code-owner review: #{p.number} ({_short(', '.join(owned), WAIT_REASON - 20)}) "
                         f"{url}/pull/{p.number}")
        else:
            lines.append(f"  approve #{p.number} {_short(p.title, WAIT_TITLE)} {url}/pull/{p.number}")
    for m in merged:
        for ref in m.get("closingIssuesReferences") or []:
            if ref.get("number") in still_open and _left_open(cfg, int(ref["number"])):
                lines.append(f"  close #{ref['number']} — #{m['number']} merged but it is still open")
    return [f"Waiting on you ({len(lines)}):", *lines] if lines else ["Waiting on you: nothing"]


def harness_lines(stats: list, stats_all: list, merged: list) -> list[str]:
    """One line per harness for the sessions since yesterday (`harness.session_stats`): sessions, merges (a merged
    pull request counts for the harness of its card's last session), rework rounds per merge (that card's rework
    and send-back sessions, all time), idle runs (sessions with no new commit), the send-back rate (sessions the
    reviewer's request for changes started, over the sessions that pushed a commit) and spend (n/a when the
    harness priced nothing)."""
    last_harness = {}
    for row in sorted(stats_all, key=lambda r: r.get("at") or 0):
        last_harness[row.get("card")] = row.get("harness")
    merged_cards = [ref.get("number") for m in merged for ref in (m.get("closingIssuesReferences") or [])[:1]]
    names = sorted({r.get("harness") for r in stats} | {last_harness.get(c) for c in merged_cards if c in last_harness},
                   key=lambda n: (n != "pi", str(n)))
    if not names:
        return ["Harnesses since yesterday: no sessions"]
    lines = ["Harnesses since yesterday:"]
    for name in names:
        rows = [r for r in stats if r.get("harness") == name]
        merges = [c for c in merged_cards if last_harness.get(c) == name]
        reworks = sum(1 for r in stats_all if r.get("card") in merges and r.get("kind") in ("rework", "send-back"))
        pushed = sum(1 for r in rows if r.get("new_commit"))
        sendbacks = sum(1 for r in rows if r.get("kind") == "send-back")
        spends = [r.get("spend") for r in rows]
        priced = [s for s in spends if isinstance(s, (int, float))]
        spend = ("n/a" if not priced else f"${sum(priced):.2f}"
                 + (f" (+{len(spends) - len(priced)} unpriced)" if len(priced) < len(spends) else ""))
        per_merge = f"{reworks / len(merges):.1f}" if merges else "–"
        rate = f"{sendbacks / pushed:.0%}" if pushed else "–"
        lines.append(f"  {name}: {len(rows)} session(s), {len(merges)} merge(s), {per_merge} rework rounds/merge, "
                     f"{sum(1 for r in rows if not r.get('new_commit'))} idle, send-back {rate}, {spend}")
    return lines


def model_lines(stats_week: list, stats_all: list, merged_week: list) -> list[str]:
    """One line per harness **and model** that **merged** something this week, and a count of the rest.

    The harness line above says what happened since yesterday; this one exists so a week of worker models can be
    compared side by side. Only pairs with at least one merge get a line — a pair with sessions but nothing merged
    is noise on a phone screen, so the digest says how many there were instead. A merge counts for the pair of its
    card's last session, exactly as the harness line counts it; the send-back rate is the sessions the reviewer's
    request for changes started, over the sessions that pushed a commit. A row recorded before the model was
    logged is named `model unrecorded`, never dropped.
    """
    last_pair = {}
    for row in sorted(stats_all, key=lambda r: r.get("at") or 0):
        last_pair[row.get("card")] = (row.get("harness"), row.get("model"))
    merged_cards = [ref.get("number") for m in merged_week for ref in (m.get("closingIssuesReferences") or [])[:1]]
    pairs = ({(r.get("harness"), r.get("model")) for r in stats_week}
             | {last_pair[c] for c in merged_cards if c in last_pair})
    if not pairs:
        return ["Harnesses and models, last 7 days: no sessions"]
    merged_pairs = sorted({last_pair[c] for c in merged_cards if c in last_pair},
                          key=lambda pair: (pair[0] != "pi", str(pair[1])))
    lines = ["Harnesses and models, last 7 days:"]
    for harness_name, model in merged_pairs:
        rows = [r for r in stats_week if (r.get("harness"), r.get("model")) == (harness_name, model)]
        merges = [c for c in merged_cards if last_pair.get(c) == (harness_name, model)]
        pushed = sum(1 for r in rows if r.get("new_commit"))
        sendbacks = sum(1 for r in rows if r.get("kind") == "send-back")
        rate = f"{sendbacks / pushed:.0%}" if pushed else "–"
        lines.append(f"  {harness_name}/{model or 'model unrecorded'}: {len(rows)} session(s), "
                     f"{len(merges)} merge(s), send-back {rate}")
    others = pairs - set(merged_pairs)
    if others:
        lines.append(f"  {len(others)} other pair(s), no merges")
    return lines


def _gb(size: int) -> str:
    return f"{size / 1024 ** 3:.1f} GB"


def scratch_lines(large: list) -> list[str]:
    """A warning per scratch directory above 2 GB on disk — a session that pulled a VM image or a toolchain into its
    scratch (#888: three Podman machines, ~9 GB)."""
    if not large:
        return []
    lines = [f"Scratch over {_gb(harness.SCRATCH_WARN)} ({len(large)}) — look before the disk fills:"]
    for name, size, parts in large:
        top = ", ".join(f"{part} {_gb(part_size)}" for part, part_size in parts)
        lines.append(f"  WARNING {name}: {_gb(size)} on disk" + (f" (largest: {top})" if top else ""))
    return lines


def umbrella_lines(cfg: common.Config, cards: list) -> list[str]:
    """The milestone's umbrella cards, which the feeder never starts, each with its linked cards still open (open
    blockers and open sub-issues): an umbrella is done by hand once that count is zero."""
    umbrellas = sorted((c for c in cards if cfg.umbrella_label in c.labels), key=lambda c: c.number)
    if not umbrellas:
        return []
    lines = [f"Umbrellas ({len(umbrellas)}) — never started by the lane:"]
    for c in umbrellas:
        linked = sorted(set(c.blocked_by) | set(c.sub_issues))
        what = (f"{len(linked)} linked card(s) open: " + ", ".join(f"#{n}" for n in linked)) if linked \
            else "no linked card open — ready to close by hand"
        lines.append(f"  #{c.number} {c.title[:50]} — {what}")
    return lines


def _sdk_missing() -> str:
    """The missing SDK the feeder reported (lunate-lane#118); an unreadable record is shown, not a pass."""
    try:
        return harness.sdk_reported()
    except common.StateError as exc:
        return f"(record unreadable: {exc})"


def compose(cfg: common.Config, cards: list, pulls: list, merged: list, required: frozenset,
            now: datetime.datetime, parked: dict | None = None, running: dict | None = None,
            kept: dict | None = None, decisions: list | None = None, died: dict | None = None,
            requeued: dict | None = None, queue_events: list | None = None, flag_errors: dict | None = None,
            codeowners: tuple = (), stats: list | None = None, stats_all: list | None = None,
            scratch: list | None = None, releasing: str = "", train: tuple | None = None,
            lane_code: dict | None = None, stats_week: list | None = None,
            merged_week: list | None = None, launches: dict | None = None, pushes: dict | None = None,
            measurements: dict | None = None, sdk_missing: str = "", plan_hold: str = "") -> str:
    running = running or {}
    parked = parked or {}
    flight = in_flight(cfg, pulls, running, frozenset(parked))
    lines = [f"Lunate lane — {now:%Y-%m-%d}",
             *([f"Release: {releasing}"] if releasing else []),  # an open `lane.py release`: where it stands
             *waiting_on_you(cfg, decisions or [], pulls, required, parked, merged, cards, flag_errors, codeowners,
                             train, lane_code, sdk_missing, plan_hold),
             f"{cfg.milestone}: {len(cards)} open issue(s)",
             f"WIP {len(flight)} of {cfg.wip_limit}" + (": " + ", ".join(flight) if flight else "")]
    lines.append(f"Open PRs ({len(pulls)}):" if pulls else "Open PRs: none")
    for p in sorted(pulls, key=lambda p: p.number):
        lines.append(f"  #{p.number} {p.title[:60]} — {pull_state(p, required, cfg.reviewer_app)}")
    held = stuck(cfg, pulls, required, now, running, frozenset(parked), requeued)
    # a worker run that failed by name — its setup, its push — before its session could end: the reason, by card
    dead = [(card, why) for card, why in sorted((died or {}).items()) if card not in running]
    # a launch that failed before its session started (#1061): an infra failure, not a run — it costs no round
    failing = [(card, why) for card, why in sorted((launches or {}).items())
               if card not in running and card not in parked]  # once parked for it, it is listed there
    # commits the worker made that could not be pushed (#1087): an infra failure, not an idle run
    unpushed = [(card, why) for card, why in sorted((pushes or {}).items())
                if card not in running and card not in parked]
    stuck_n = len(held) + len(dead) + len(failing) + len(unpushed)
    lines.append(f"Stuck ({stuck_n}):" if stuck_n else "Stuck: none")
    lines += [f"  #{number} — {why}" for number, why in held]
    lines += [f"  card #{card} — worker died: {_short(why, WAIT_REASON + 40)}" for card, why in dead]
    lines += [f"  card #{card} — launch failing: {_short(why, WAIT_REASON + 40)}" for card, why in failing]
    lines += [f"  card #{card} — push failing: {_short(why, WAIT_REASON + 40)}" for card, why in unpushed]
    lines += scratch_lines(scratch or [])
    lines.append(f"Parked cards ({len(parked)}) — `scripts/lane.py unpark <card> --reason '...'` to unpark:" if parked
                 else "Parked cards: none")
    for number in sorted(parked):
        lines.append(f"  #{number} — {parked_line(parked[number])}")
    lines += umbrella_lines(cfg, cards)
    events = queue_events or []
    lines.append(f"Merge queue since yesterday ({len(events)}):" if events else "Merge queue since yesterday: nothing")
    lines += [f"  {line}" for line in events]
    kept = kept or {}
    lines.append(f"Kept by cleanup ({len(kept)}) — its PR is closed, but removing it would lose work:" if kept
                 else "Kept by cleanup: none")
    lines += [f"  card #{number} — {kept[number]}" for number in sorted(kept)]
    lines += harness_lines(stats or [], stats_all if stats_all is not None else (stats or []), merged)
    lines += model_lines(stats_week or [], stats_all or stats_week or [], merged_week or [])
    lines += measurement_lines(merged, measurements or {})
    lines.append(f"Merged since yesterday ({len(merged)}):" if merged else "Merged since yesterday: none")
    lines += [f"  #{m['number']} {str(m.get('title') or '')[:60]}" for m in merged]
    return "\n".join(lines)


def measurement_lines(merged: list, measurements: dict) -> list[str]:
    """The acceptance checks merged since yesterday that the reviewer flagged as needing a measured run (lunate-lane,
    after #1146): workers never run evals, so each is the maintainer's to run (wall_e_eval.py), once."""
    owed = [(m["number"], c) for m in merged if m["number"] in measurements
            for c in measurements[m["number"]].get("checks") or []]
    if not owed:
        return []
    lines = [f"Measurements to run ({len(owed)}) — merged with a check that needs a measured run; no worker runs one:"]
    for number, check in owed:
        card = measurements[number].get("card")
        lines.append(f"  #{number}" + (f" (card #{card})" if card else "") + f" — {_short(check['what'], 160)}")
    return lines


def tick() -> None:
    cfg = common.config()
    now = datetime.datetime.now(datetime.timezone.utc)
    required = github.required_checks(cfg)
    cards = github.milestone_cards(cfg)
    pulls = [github.pull(cfg, p.number) for p in github.open_pulls(cfg)]
    merged = merged_since(cfg, now - datetime.timedelta(days=1))
    merged_week = merged_since(cfg, now - datetime.timedelta(days=7))
    decisions = github.decision_issues(cfg)
    message = compose(cfg, cards, pulls, merged, required, now, harness.parked_info(), harness.running_workers(),
                      cleanup.read_held(), decisions, harness.died_info(),
                      {p.number: harness.requeues(p.number, p.head) for p in pulls if p.ejection is not None},
                      harness.queue_events((now - datetime.timedelta(days=1)).timestamp()), parked.errors(),
                      github.codeowners(cfg), harness.session_stats((now - datetime.timedelta(days=1)).timestamp()),
                      harness.session_stats(), harness.large_scratch(cfg),
                      release.status() if release.intent() else "", train_held(cfg), harness.lane_code(),
                      harness.session_stats((now - datetime.timedelta(days=7)).timestamp()),
                      merged_week, launches=harness.launch_info(), pushes=harness.push_info(),
                      measurements=harness.measurements(), sdk_missing=_sdk_missing(),
                      plan_hold=plan_meter.held().get("message", ""))
    latest = common.state_dir("digest") / "latest.md"
    try:
        latest.write_text(message + "\n", encoding="utf-8")
    except OSError as exc:
        raise common.StateError(f"the digest {latest} could not be written: {exc}") from exc
    print(message)


def train_held(cfg: common.Config) -> tuple | None:
    """The held train for "Waiting on you", or None; one the digest cannot read is logged, never a failed digest."""
    try:
        return release.train_held(cfg)
    except (LaneError, GhError) as exc:
        common.log(JOB, f"the release train could not be read: {exc}")
        return None


def main() -> int:
    return common.run_job(JOB, tick)


if __name__ == "__main__":
    raise SystemExit(main())
