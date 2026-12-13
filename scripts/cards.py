"""The feeder's decisions, as pure functions: which card is next, and whether there is room for it.

Nothing here reads GitHub or the disk except `load_pins`; the feeder hands in what it read, so every rule can
be tested without a network.

    order:  pins first, then `kind/bug`, then cards other open issues wait on, then oldest first
    room:   total WIP (cards with an open worker PR or a running worker, less parked cards with no worker
            running) below the limit, and no other card of the same area in flight — a parked card with no worker
            running frees its WIP slot, but its open pull request still holds its areas (#1110 was parked with
            #1136 open, #1111 started in area/core beside it, and their spec deltas conflicted on the same
            requirement), except against a card it waits on or a pinned card (#627, parked in area/core until #875
            landed, held #875 back every tick). A `kind/bug` card skips the area rule against ordinary cards, but
            not against another bug: it waits while a bug of its area is in flight (#1080 and #1081, both
            area/core bugs, ran at once and their spec deltas conflicted). It still counts toward WIP, still waits
            on its blocked-by, and still holds its area for the cards after it. An in-flight card whose labels
            the lane cannot see (a running worker off the milestone) holds its areas against bugs too
    skip:   an issue labelled `kind/decision` is a question for a maintainer, not work: never started; an issue
            labelled `kind/umbrella` only groups other cards: never started, and a pull request that carries it is
            never reworked (#192 started the moment its last blocker closed, and its PR #917 collided with #910). Blocking is
            GitHub's native blocked-by and nothing else
    rework: a worker PR whose reviewer requested changes on its current head goes back to a worker on its own
            branch, before any new card, and does not add to WIP — its card is already in flight; so does a
            stuck one, and an orphaned draft (a draft with no worker running and the card not parked); so does
            one whose card has a Decision newer than its head commit, unless that verdict was dismissed with
            nothing after it (a review is next, #94) or the worker answered the Decision with no code change
            (lunate-lane#104)
    person: a request for changes whose body says NEEDS-PERSON parks the card instead of a rework
    blocker: so does the third request for changes in a row that finds the same acceptance check not met, each on
            a new head, whatever the rework count (#1146)
"""

from __future__ import annotations

import dataclasses
import json
import pathlib

from scripts.common import ConfigError
from scripts.github import (QUEUE_FAILURE, SAME_BLOCKER_ROUNDS, Card, Pull, needs_person, ready_without_worker,
                            review_due_after_dismissal, same_blocker, stuck_reason, verdict, waits_line)

ORPHANED = "orphaned draft"
PERSON = "needs a person: "
DECIDED = "a Decision newer than its last commit: "
BLOCKER = f"same blocker {SAME_BLOCKER_ROUNDS}×: "


@dataclasses.dataclass(frozen=True)
class Launch:
    card: int
    rework_pr: int | None
    areas: frozenset
    reason: str = ""  # why a rework: changes requested, why the pull request is stuck, or an orphaned draft
    ejection: tuple = ()  # a queue failure's (head, removal time): recorded when it starts (lunate-lane#115)

    @property
    def person(self) -> str | None:
        """The reviewer's NEEDS-PERSON reason: this launch parks the card instead of starting a worker."""
        return self.reason[len(PERSON):] if self.reason.startswith(PERSON) else None

    @property
    def blocker(self) -> str | None:
        """The acceptance check the reviewer found not met in its last verdicts in a row: this launch parks the card
        instead of starting another round, whatever the rework count."""
        return self.reason[len(BLOCKER):] if self.reason.startswith(BLOCKER) else None


@dataclasses.dataclass(frozen=True)
class Rules:
    wip_limit: int
    worker_app: str
    reviewer_app: str
    bug_label: str
    area_prefix: str
    decision_label: str = "kind/decision"
    umbrella_label: str = "kind/umbrella"


def load_pins(path: pathlib.Path) -> tuple:
    """The optional pins file, `{"cards": [n, ...]}`. Absent means no pins; unreadable or malformed raises."""
    if not path.exists():
        return ()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        pins = tuple(int(n) for n in data["cards"])
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise ConfigError(f"the pins file {path} could not be read as {{\"cards\": [numbers]}}: {exc}") from exc
    return pins


def areas_of(labels, prefix: str) -> frozenset:
    return frozenset(label for label in labels if label.startswith(prefix))


def order(cards: list[Card], pins: tuple, bug_label: str) -> list[Card]:
    """Pinned cards in pin order, then bugs, then cards others depend on, then oldest first."""
    def key(card: Card) -> tuple:
        pinned = pins.index(card.number) if card.number in pins else len(pins)
        return (pinned, bug_label not in card.labels, not card.blocking, card.created, card.number)

    return sorted(cards, key=key)


def rework_reason(p: Pull, reviewer_app: str, required: frozenset = frozenset(),
                  reran: frozenset = frozenset(), reworked: frozenset = frozenset()) -> str | None:
    """Why this pull request goes back to a worker: the reviewer's request for changes on the current head (a
    push since then clears it), a stuck pull request — red, conflicting, or out of the queue (#8) — or a draft
    nobody is working on (the caller leaves out running and parked cards). A request for changes that says
    NEEDS-PERSON is `needs a person: <reason>`, and one that finds the same acceptance check not met as the bot's
    verdicts on the heads before it (`same_blocker`) is `same blocker 3×: <which>`: the feeder parks the card
    instead, for either."""
    if verdict(p, reviewer_app) == "CHANGES_REQUESTED":  # a dismissed one, or one a person approved over, is not
        bodies = [r.body for r in p.reviews if r.author == reviewer_app and r.commit == p.head
                  and r.state == "CHANGES_REQUESTED"]
        person = needs_person(bodies[-1]) if bodies else None
        if person:
            return PERSON + person
        repeated = same_blocker(p, reviewer_app)
        if repeated:  # #1146: the third verdict in a row on check 3 — another round would not deliver it either
            checks, heads = repeated
            return (BLOCKER + f"acceptance check{'s' if len(checks) > 1 else ''} {', '.join(map(str, checks))} "
                    f"not met at {', '.join(h[:8] for h in heads)}")
        return "changes requested"
    if p.state == "OPEN" and review_due_after_dismissal(p, reviewer_app):
        # its verdict was withdrawn and nothing was pushed since: a review is next, not a worker (#1089: three reworks
        # with nothing to change parked it as idle). A conflict or a red check is still a worker's; a draft is marked
        # ready by the feeder (`ready_for_review`), never relaunched as orphaned.
        return stuck_reason(p, required, reviewer_app, reran, reworked)
    if p.state == "OPEN" and p.decided_after and not p.decision_answered:
        # approved and green or not: the card's newest Decision comes first — unless the worker answered it with no
        # code change (lunate-lane#104): then a review is next, and the Decision still keeps it out of the queue
        return DECIDED + p.decided_after
    stuck = stuck_reason(p, required, reviewer_app, reran, reworked)
    if stuck:
        return stuck
    if p.state == "OPEN" and p.draft:
        # an approved head left a draft by a run that changed nothing is marked ready by the feeder, not relaunched
        return None if ready_without_worker(p, reviewer_app) else ORPHANED
    return None


def needs_rework(p: Pull, reviewer_app: str, required: frozenset = frozenset()) -> bool:
    return rework_reason(p, reviewer_app, required) is not None


def plan(*, cards: list[Card], open_pulls: list[Pull], worker_pulls: list[Pull], running: dict,
         rules: Rules, pins: tuple = (), parked: frozenset = frozenset(),
         required: frozenset = frozenset(), reran: frozenset = frozenset(),
         reworked: frozenset = frozenset()) -> tuple[list[Launch], list[str]]:
    """What to start this tick: reworks first, then new cards while there is room. Returns (launches, notes).

    `open_pulls` is every open pull request (any author): a card one of them carries or closes is never started.
    `worker_pulls` are the worker identity's open pull requests, in full. `running` maps the card of each
    running worker to its areas. A `parked` card is neither reworked nor started; unless its worker still runs, it
    does not count toward WIP. Its open pull request still holds its areas — a card started beside it writes the
    same specs, and the conflict waits for whoever unparks it — except against a card the parked card waits on
    (blocked-by) or a pinned card: otherwise a parked card waiting on another card of its own area would hold
    that card back for good. `reworked`: the queue removals already reworked once (`github.stuck_reason`).
    """
    by_number = {card.number: card for card in cards}

    def pull_areas(p: Pull) -> frozenset:
        own = by_number.get(p.card).labels if p.card in by_number else frozenset()
        return areas_of(p.labels | own, rules.area_prefix)

    notes: list[str] = []
    # a parked card waits on a person, not on the lane: it frees its WIP slot and its areas
    active = [p for p in worker_pulls if p.card not in parked or p.card in running]
    in_flight = {("card", p.card) if p.card is not None else ("pr", p.number) for p in active}
    in_flight |= {("card", card) for card in running}
    occupied = frozenset().union(*(pull_areas(p) for p in active), *running.values())

    def holds_for_bugs(number: int | None, labels: frozenset = frozenset()) -> bool:
        """A bug in flight — or one the lane cannot tell is not a bug — holds its areas against other bugs."""
        if number is not None and number not in by_number and not labels:
            return True
        return rules.bug_label in labels | (by_number[number].labels if number in by_number else frozenset())

    bug_held = frozenset().union(*(pull_areas(p) for p in active if holds_for_bugs(p.card, p.labels)),
                                 *(areas for card, areas in running.items() if holds_for_bugs(card)))
    # a parked card's open pull request keeps its areas: (card, areas, the cards it waits on)
    parked_holds = [(p.card, pull_areas(p), frozenset(by_number[p.card].blocked_by) if p.card in by_number else
                     frozenset(), holds_for_bugs(p.card, p.labels))
                    for p in worker_pulls if p.state == "OPEN" and p.card in parked and p.card not in running]
    taken = {n for p in open_pulls for n in (p.card, *p.cards) if n is not None} | set(running)

    reasons = {p.number: rework_reason(p, rules.reviewer_app, required, reran, reworked) for p in worker_pulls}
    for p in worker_pulls:  # lunate-lane#115: one rework per queue removal of a head
        if p.state == "OPEN" and reasons[p.number] is None and p.card not in running and p.card not in parked \
                and p.ejection is not None and (p.number, p.head, p.ejection.at) in reworked \
                and (stuck_reason(p, required, rules.reviewer_app, reran) or "").startswith(QUEUE_FAILURE):
            notes.append(f"#{p.number}: its {stuck_reason(p, required, rules.reviewer_app, reran)} at {p.head[:8]} "
                         f"(removed {p.ejection.at}) was reworked once already — not again, left for a person")
    for p in worker_pulls:
        if p.state != "OPEN" or reasons[p.number] is not None or p.card in parked:
            continue
        if review_due_after_dismissal(p, rules.reviewer_app):
            notes.append(f"#{p.number}: its review at {p.head[:8]} was dismissed and nothing came after — due for a "
                         "review, not a rework" + (" (marked ready for it)" if p.draft else ""))
        elif ready_without_worker(p, rules.reviewer_app):
            notes.append(f"#{p.number} is a draft approved at {p.head[:8]} — marked ready, not reworked")
    for p in worker_pulls:  # a draft whose card waits on an open issue resumes when that closes, not before
        if reasons[p.number] == ORPHANED and p.waits_on and p.card not in running and p.card not in parked:
            reasons[p.number] = None
            notes.append(f"#{p.number} is a draft and card #{p.card} {waits_line(p.waits_on)} — resumes when they close")
    umbrellas = {card.number for card in cards if rules.umbrella_label in card.labels}
    for p in worker_pulls:
        if p.card in umbrellas and reasons[p.number] and p.card not in parked:
            notes.append(f"#{p.number} needs rework ({reasons[p.number]}) but card #{p.card} is an umbrella — "
                         "never reworked, left for a person")
    launches = [Launch(p.card, p.number, pull_areas(p), reasons[p.number],
                       (p.head, p.ejection.at) if p.ejection is not None
                       and reasons[p.number].startswith(QUEUE_FAILURE) else ())
                for p in sorted(worker_pulls, key=lambda p: p.number)
                if p.card is not None and p.card not in running and p.card not in parked
                and p.card not in umbrellas and reasons[p.number]]
    for p in worker_pulls:
        if p.card is None and reasons[p.number]:
            notes.append(f"#{p.number} needs rework ({reasons[p.number]}) but carries no card — left for the orchestrator")
        elif p.card in parked and p.card not in running and reasons[p.number]:
            notes.append(f"#{p.number} needs rework ({reasons[p.number]}) but card #{p.card} is parked — left for a person")

    wip = len(in_flight)
    for card in order(cards, pins, rules.bug_label):
        if wip >= rules.wip_limit:
            notes.append(f"WIP {wip} of {rules.wip_limit} — no new card")
            break
        areas = areas_of(card.labels, rules.area_prefix)
        if card.number in taken or rules.decision_label in card.labels or rules.umbrella_label in card.labels:
            continue
        if card.number in parked:
            notes.append(f"#{card.number} is parked — left for a person")
            continue
        if card.blocked_by:
            notes.append(f"#{card.number} waits on " + ", ".join(f"#{n}" for n in card.blocked_by))
            continue
        bug = rules.bug_label in card.labels
        if areas & occupied and not bug:
            notes.append(f"#{card.number} skipped — {', '.join(sorted(areas & occupied))} already in flight")
            continue
        if areas & bug_held and bug:  # a bug passes ordinary cards of its area, never another bug
            notes.append(f"#{card.number} skipped — a bug in {', '.join(sorted(areas & bug_held))} already in flight")
            continue
        held = sorted((holder, areas & theirs) for holder, theirs, waits, holder_bug in parked_holds
                      if areas & theirs and card.number not in waits and card.number not in pins
                      and (holder_bug or not bug))
        if held:
            holder, shared = held[0]
            notes.append(f"#{card.number} skipped — {', '.join(sorted(shared))} held by parked card #{holder}")
            continue
        launches.append(Launch(card.number, None, areas))
        wip += 1
        occupied |= areas
        if bug:
            bug_held |= areas
        taken.add(card.number)
    return launches, notes
