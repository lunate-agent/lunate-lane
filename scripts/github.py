"""Reads of GitHub's state: the milestone's cards, open pull requests, their reviews and checks.

GitHub is the lane's state machine, so these reads are the whole of what the lane knows. Each one is complete
or raises: a list that might be truncated (a next page that was not read, a connection capped at its first
page) is a `GhError`, because a partial list would be read as "nothing else exists".
"""

from __future__ import annotations

import dataclasses
import datetime
import re
import typing

from scripts import common
from scripts.common import GhError

BRANCH = re.compile(r"^wt/issue-(\d+)$")
PASSED = {"SUCCESS", "NEUTRAL", "SKIPPED"}


class Run(typing.NamedTuple):
    """One check run on a head. `failed_step` is True when a step failed, or the steps could not all be read."""
    name: str
    conclusion: str
    job: int = 0  # the Actions job id, 0 for another app's check
    url: str = ""
    run_id: int = 0  # the workflow run it belongs to, for a rerun
    failed_step: bool = False
    failed_steps: tuple = ()  # names of the steps that failed ("<steps unread>" when they could not all be read)


INFRA = frozenset({"CANCELLED", "TIMED_OUT", "STARTUP_FAILURE"})


@dataclasses.dataclass(frozen=True)
class Card:
    number: int
    title: str
    labels: frozenset
    created: str
    blocked_by: tuple = ()  # open issues this one waits on
    blocking: tuple = ()  # open issues waiting on this one
    sub_issues: tuple = ()  # open sub-issues (an umbrella's other way of linking its cards)


@dataclasses.dataclass(frozen=True)
class Review:
    author: str
    state: str
    commit: str
    body: str = ""
    id: int = 0  # GitHub's REST id (`databaseId`), to dismiss it by
    submitted: str = ""  # submittedAt (ISO): a review after a Decision appeared was written knowing it


@dataclasses.dataclass(frozen=True)
class Pull:
    number: int
    author: str
    branch: str
    cards: tuple = ()  # issue numbers it closes
    title: str = ""
    state: str = "OPEN"
    draft: bool = False
    created: str = ""
    head: str = ""
    mergeable: str = ""
    auto_merge: bool = False
    labels: frozenset = frozenset()  # labels of the issues it closes
    reviews: tuple = ()  # Review, oldest first
    checks: tuple = ()  # (name, status, conclusion)
    files: tuple | None = None  # changed paths; None means not read
    in_queue: bool = False  # in the merge queue now
    queue_removal: str = ""  # why the merge queue removed it — only a removal of the current head counts
    queue_removed_at: str = ""  # when (the removal's createdAt), with `queue_removal`
    dequeued_by: str = ""  # a person who took the current head out of the queue: their decision, never re-enqueued
    ejection: "Ejection | None" = None  # out of the queue at this head, not back in it: what the queue run says
    disarmed_by: str = ""  # a person who turned auto-merge off last (the latest auto-merge event is theirs)
    node_id: str = ""
    runs: tuple = ()  # Run, for every check run on the head
    review_decision: str = ""  # GitHub's: APPROVED, CHANGES_REQUESTED, REVIEW_REQUIRED, or '' when none is required
    waits_on: tuple = ()  # open issues its card is blocked by: not reviewed, not armed, not enqueued until they close
    committed: str = ""  # the head commit's committedDate (ISO)
    decided_after: str = ""  # the card's newest Decision entry, when it appeared after `committed` (feed sets it)
    decision_answered: str = ""  # a worker's "no code change required" for `decided_after`, posted after it appeared

    @property
    def capabilities(self) -> frozenset:
        """The OpenSpec capabilities this pull request touches (see `capabilities`)."""
        return capabilities(self.files or ())

    @property
    def card(self) -> int | None:
        """The card this pull request carries: its `wt/issue-<n>` branch, else the first issue it closes."""
        match = BRANCH.match(self.branch)
        if match:
            return int(match.group(1))
        return self.cards[0] if self.cards else None


# openspec/specs/<cap>/… and a change's delta, openspec/changes/[archive/]<change>/specs/<cap>/…
SPEC_PATH = re.compile(r"^openspec/(?:specs|changes/(?:archive/)?[^/]+/specs)/([^/]+)/")
FILES_LIMIT = 3000  # GitHub lists at most this many files of one pull request


def capabilities(paths) -> frozenset:
    return frozenset(m.group(1) for m in map(SPEC_PATH.match, paths) if m)


def spec_overlap(p: Pull, others, parked=frozenset()) -> tuple[int, frozenset] | None:
    """The oldest *older*, ready (not draft) open pull request touching one of `p`'s OpenSpec capabilities, and
    the shared ones. A draft does not hold anything back: it may stay unfinished for days (review of #17). Nor
    does one whose card is `parked`: it waits on a person, maybe for days (#847 and #848 sat behind parked #843
    on ci-pipeline, 2026-11-14).

    A pull request whose files were not read cannot be cleared: that is a refusal, not 'no overlap'.
    """
    if p.files is None:
        raise GhError(f"#{p.number}'s files were not read — cannot tell whether it overlaps an older spec change")
    mine = p.capabilities
    if not mine:
        return None
    for other in sorted(others, key=lambda o: o.number):
        if other.number >= p.number:
            break
        if other.draft or (other.card is not None and other.card in parked):
            continue
        if other.files is None:
            raise GhError(f"#{other.number}'s files were not read — cannot clear #{p.number} of a spec overlap")
        shared = mine & other.capabilities
        if shared:
            return other.number, shared
    return None


def _files(cfg: common.Config, number: int, connection: dict) -> tuple:
    """Every changed path of a pull request: the first page from GraphQL, the rest from the REST listing."""
    nodes = connection.get("nodes") or []
    if not (connection.get("pageInfo") or {}).get("hasNextPage"):
        return tuple(str(n["path"]) for n in nodes)
    raw = common.gh("api", "--paginate", f"repos/{cfg.slug}/pulls/{int(number)}/files?per_page=100",
                    "--jq", ".[].filename")
    paths = tuple(line for line in raw.splitlines() if line)
    if len(paths) >= FILES_LIMIT:
        raise GhError(f"#{number} changes {FILES_LIMIT} files or more — GitHub's listing may be cut off")
    if len(paths) <= len(nodes):
        raise GhError(f"#{number}'s file listing came back shorter than its first page")
    return paths


def login(raw: dict | None) -> str:
    """REST says `lunate-worker[bot]`, GraphQL says `lunate-worker`; the lane compares the bare form."""
    name = str((raw or {}).get("login") or "")
    return name[:-5] if name.endswith("[bot]") else name


def _complete(connection: dict, what: str) -> list:
    if (connection.get("pageInfo") or {}).get("hasNextPage"):
        raise GhError(f"{what} has more entries than one page holds — refusing to decide on part of it")
    # GraphQL answers a node it could not resolve (a deleted suite, a run it cannot read) with null in place
    return [node for node in connection.get("nodes") or [] if node is not None]


def _paged(query: str, path: tuple, what: str, **variables) -> list:
    """Every node of a paginated connection; `path` leads from `data` to the connection."""
    nodes: list = []
    cursor = None
    for _ in range(50):
        data = common.graphql(query, **variables, **({"cursor": cursor} if cursor else {}))
        connection = data
        for key in path:
            connection = (connection or {}).get(key)
        if not isinstance(connection, dict):
            raise GhError(f"{what}: the answer had no {'.'.join(path)}")
        nodes += connection.get("nodes") or []
        page = connection.get("pageInfo") or {}
        if not page.get("hasNextPage"):
            return nodes
        cursor = page.get("endCursor")
    raise GhError(f"{what}: more than fifty pages — refusing to decide on part of it")


MILESTONES = """query($owner:String!,$name:String!,$q:String!){repository(owner:$owner,name:$name){
milestones(first:20,query:$q){nodes{title number}}}}"""

ISSUES = """query($owner:String!,$name:String!,$m:String!,$cursor:String){repository(owner:$owner,name:$name){
issues(first:50,after:$cursor,states:OPEN,filterBy:{milestoneNumber:$m},orderBy:{field:CREATED_AT,direction:ASC}){
pageInfo{hasNextPage endCursor} nodes{number title createdAt labels(first:50){pageInfo{hasNextPage} nodes{name}}
blockedBy(first:50){pageInfo{hasNextPage} nodes{number state}} blocking(first:50){pageInfo{hasNextPage} nodes{number state}}
subIssues(first:50){pageInfo{hasNextPage} nodes{number state}}}}}}"""


def milestone_cards(cfg: common.Config) -> list[Card]:
    """Every open issue in the configured milestone, with its labels and open dependency edges."""
    data = common.graphql(MILESTONES, owner=cfg.owner, name=cfg.name, q=cfg.milestone)
    found = [m for m in data["repository"]["milestones"]["nodes"] if m.get("title") == cfg.milestone]
    if len(found) != 1:
        raise GhError(f"milestone {cfg.milestone!r} was not found as exactly one open milestone in {cfg.slug}")
    nodes = _paged(ISSUES, ("repository", "issues"), f"milestone {cfg.milestone}",
                   owner=cfg.owner, name=cfg.name, m=str(found[0]["number"]))
    cards = []
    for node in nodes:
        what = f"issue #{node['number']}"
        cards.append(Card(
            number=int(node["number"]), title=str(node.get("title") or ""), created=str(node["createdAt"]),
            labels=frozenset(label["name"] for label in _complete(node["labels"], f"{what}'s labels")),
            blocked_by=tuple(i["number"] for i in _complete(node["blockedBy"], f"{what}'s blockers")
                             if i.get("state") == "OPEN"),
            blocking=tuple(i["number"] for i in _complete(node["blocking"], f"{what}'s dependents")
                           if i.get("state") == "OPEN"),
            sub_issues=tuple(i["number"] for i in _complete(node.get("subIssues") or {}, f"{what}'s sub-issues")
                             if i.get("state") == "OPEN"),
        ))
    return cards


DECISIONS = """query($owner:String!,$name:String!,$label:String!,$cursor:String){repository(owner:$owner,name:$name){
issues(first:50,after:$cursor,states:OPEN,labels:[$label],orderBy:{field:CREATED_AT,direction:ASC}){
pageInfo{hasNextPage endCursor} nodes{number title createdAt
blocking(first:50){pageInfo{hasNextPage} nodes{number state}}}}}}"""


def decision_issues(cfg: common.Config) -> list[Card]:
    """Every open issue labelled as a decision, in any milestone or none, oldest first, with the open issues it
    blocks."""
    nodes = _paged(DECISIONS, ("repository", "issues"), f"the open {cfg.decision_label} issues",
                   owner=cfg.owner, name=cfg.name, label=cfg.decision_label)
    found = [Card(number=int(n["number"]), title=str(n.get("title") or ""), created=str(n["createdAt"]),
                  labels=frozenset({cfg.decision_label}),
                  blocking=tuple(i["number"] for i in _complete(n["blocking"], f"issue #{n['number']}'s dependents")
                                 if i.get("state") == "OPEN"))
             for n in nodes]
    return sorted(found, key=lambda c: (c.created, c.number))


BLOCKERS = """query($owner:String!,$name:String!,$n:Int!){repository(owner:$owner,name:$name){issue(number:$n){
blockedBy(first:50){pageInfo{hasNextPage} nodes{number title state labels(first:50){pageInfo{hasNextPage} nodes{name}}
comments(last:100){pageInfo{hasPreviousPage} nodes{body authorAssociation}}}}}}}"""

MAINTAINERS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
DECISION = re.compile(r"^\s*\**decision\**\s*:", re.IGNORECASE)


@dataclasses.dataclass(frozen=True)
class Decision:
    number: int
    title: str
    text: str  # the maintainer's latest `Decision:` comment, verbatim; '' when the issue was closed without one


def decisions_for(cfg: common.Config, card: int) -> list[Decision]:
    """For each closed decision issue that blocked `card`, the maintainer's latest comment that starts with
    `Decision:`, verbatim. The card text may not have been updated with it yet."""
    data = common.graphql(BLOCKERS, owner=cfg.owner, name=cfg.name, n=int(card))
    issue = (data.get("repository") or {}).get("issue")
    if not issue:
        raise GhError(f"issue #{card} was not found in {cfg.slug}")
    found = []
    for node in _complete(issue["blockedBy"], f"issue #{card}'s blockers"):
        what = f"issue #{node['number']}"
        labels = {label["name"] for label in _complete(node["labels"], f"{what}'s labels")}
        if node.get("state") != "CLOSED" or cfg.decision_label not in labels:
            continue
        comments = node["comments"]
        said = [c["body"] for c in comments.get("nodes") or []
                if c.get("authorAssociation") in MAINTAINERS and DECISION.match(c.get("body") or "")]
        if not said and (comments.get("pageInfo") or {}).get("hasPreviousPage"):
            raise GhError(f"{what} has more than 100 comments and none of the last 100 is a maintainer's Decision: — "
                          "refusing to brief without it")
        found.append(Decision(int(node["number"]), str(node.get("title") or ""), said[-1].strip() if said else ""))
    return sorted(found, key=lambda d: d.number)


def decisions_section(decisions: list[Decision]) -> str:
    """The briefs' section for `decisions_for`, or '' when the card waited on none."""
    if not decisions:
        return ""
    parts = ["## Decisions this card waited on (verbatim)\n\nA maintainer decided these before the card was started. "
             "The card text may not have been updated with them yet: where the card and a decision disagree, the "
             "decision wins."]
    for d in decisions:
        parts.append(f"### #{d.number} {d.title}\n\n" + (d.text or "(closed with no `Decision:` comment from a "
                                                                    "maintainer — read the issue before relying on it)"))
    return "\n\n".join(parts) + "\n"


def waits_for_approval(p: Pull, required: frozenset, reviewer: str) -> bool:
    """Ready, green, not conflicting, and GitHub still requires an approval the reviewer bot cannot give: the bot
    approved the head (so a maintainer or code owner must), or the pull request carries no card (the bot never
    reviews those)."""
    if (p.state != "OPEN" or p.draft or p.review_decision != "REVIEW_REQUIRED" or p.mergeable == "CONFLICTING"
            or p.waits_on):
        return False
    if check_state(p, required) != "green":
        return False
    return p.card is None or verdict(p, reviewer) == "APPROVED"


OPEN_PULLS = """query($owner:String!,$name:String!,$cursor:String){repository(owner:$owner,name:$name){
pullRequests(first:50,after:$cursor,states:OPEN){pageInfo{hasNextPage endCursor}
nodes{number title isDraft author{login} headRefName closingIssuesReferences(first:10){pageInfo{hasNextPage} nodes{number}}
files(first:100){pageInfo{hasNextPage} nodes{path}}}}}}"""


def open_pulls(cfg: common.Config) -> list[Pull]:
    """Every open pull request, any author, light: number, title, author, branch, the issues it closes, its files."""
    nodes = _paged(OPEN_PULLS, ("repository", "pullRequests"), "the open pull requests",
                   owner=cfg.owner, name=cfg.name)
    return [Pull(number=int(n["number"]), title=str(n.get("title") or ""), author=login(n.get("author")),
                 draft=bool(n.get("isDraft")),
                 branch=str(n.get("headRefName") or ""),
                 cards=tuple(i["number"] for i in _complete(n["closingIssuesReferences"], f"#{n['number']}'s issues")),
                 files=_files(cfg, int(n["number"]), n["files"]))
            for n in nodes]


PULL = """query($owner:String!,$name:String!,$n:Int!){repository(owner:$owner,name:$name){pullRequest(number:$n){
id number title state isDraft createdAt headRefName headRefOid mergeable reviewDecision author{login}
autoMergeRequest{enabledAt}
isInMergeQueue queueRemoval:timelineItems(last:1,itemTypes:[REMOVED_FROM_MERGE_QUEUE_EVENT]){nodes{
... on RemovedFromMergeQueueEvent{createdAt reason actor{__typename login}}}}
autoMergeEvents:timelineItems(last:1,itemTypes:[AUTO_MERGE_ENABLED_EVENT,AUTO_MERGE_DISABLED_EVENT]){nodes{__typename
... on AutoMergeDisabledEvent{actor{__typename login}}}}
closingIssuesReferences(first:10){pageInfo{hasNextPage} nodes{number labels(first:50){pageInfo{hasNextPage} nodes{name}}
blockedBy(first:50){pageInfo{hasNextPage} nodes{number state}}}}
reviews(last:100){pageInfo{hasPreviousPage} nodes{databaseId author{login} state body commit{oid} submittedAt}}
files(first:100){pageInfo{hasNextPage} nodes{path}}
commits(last:1){nodes{commit{oid committedDate checkSuites(first:50){pageInfo{hasNextPage} nodes{databaseId status createdAt
workflowRun{databaseId runAttempt workflow{databaseId}}}} statusCheckRollup{contexts(first:100){pageInfo{hasNextPage}
nodes{__typename ... on CheckRun{name status conclusion databaseId detailsUrl checkSuite{databaseId status createdAt
workflowRun{databaseId runAttempt workflow{databaseId}}}
steps(first:100){pageInfo{hasNextPage} nodes{name conclusion}}} ... on StatusContext{context state}}}}}}}}}}"""


def pull(cfg: common.Config, number: int) -> Pull:
    """One pull request in full: state, head, auto-merge, reviews and the checks on its head."""
    data = common.graphql(PULL, owner=cfg.owner, name=cfg.name, n=int(number))
    node = (data.get("repository") or {}).get("pullRequest")
    if not node:
        raise GhError(f"pull request #{number} was not found in {cfg.slug}")
    if (node["reviews"].get("pageInfo") or {}).get("hasPreviousPage"):
        raise GhError(f"#{number} has more than 100 reviews — refusing to decide on part of them")
    issues = _complete(node["closingIssuesReferences"], f"#{number}'s issues")
    commits = node["commits"]["nodes"]
    rollup = (commits[0]["commit"].get("statusCheckRollup") if commits else None) or {}
    contexts = _complete(rollup["contexts"], f"#{number}'s checks") if rollup else []
    suites = _complete(commits[0]["commit"]["checkSuites"], f"#{number}'s check suites") if commits else []
    newest = newest_runs([c for c in contexts if c["__typename"] == "CheckRun"], suites)
    removal = _queue_removal(node, commits[0]["commit"] if commits else {})
    in_queue = bool(node.get("isInMergeQueue"))
    mergeable = str(node.get("mergeable") or "")
    ejection = None
    if removal["reason"] and not in_queue and str(node["state"]) == "OPEN":
        ejection = queue_ejection(cfg, int(number), removal["reason"], removal["at"], mergeable)
    checks = tuple((c["name"], c["status"], c.get("conclusion") or "") for c in newest) + tuple(
        (c["context"], "COMPLETED" if c["state"] not in ("PENDING", "EXPECTED") else c["state"], c["state"])
        for c in contexts if c["__typename"] != "CheckRun")
    return Pull(
        committed=str((commits[0]["commit"] if commits else {}).get("committedDate") or ""),
        number=int(node["number"]), title=str(node.get("title") or ""), state=str(node["state"]),
        draft=bool(node["isDraft"]), created=str(node["createdAt"]), author=login(node.get("author")),
        branch=str(node["headRefName"]), head=str(node["headRefOid"]), mergeable=mergeable,
        auto_merge=node.get("autoMergeRequest") is not None, cards=tuple(i["number"] for i in issues),
        labels=frozenset(label["name"] for i in issues
                         for label in _complete(i["labels"], f"#{number}'s issue #{i['number']}'s labels")),
        reviews=tuple(Review(login(r.get("author")), str(r["state"]), str((r.get("commit") or {}).get("oid") or ""),
                             str(r.get("body") or ""), int(r.get("databaseId") or 0), str(r.get("submittedAt") or ""))
                      for r in node["reviews"]["nodes"]),
        checks=checks, files=_files(cfg, int(number), node["files"]),
        in_queue=in_queue, queue_removal=removal["reason"], queue_removed_at=removal["at"],
        dequeued_by=removal["person"], ejection=ejection, disarmed_by=_disarmed_by(node, cfg.worker_app),
        node_id=str(node.get("id") or ""),
        runs=tuple(_run(c) for c in newest),
        review_decision=str(node.get("reviewDecision") or ""),
        waits_on=_waits_on(node, issues, number),
    )


def _waits_on(node: dict, issues: list, number: int) -> tuple:
    """The open blockers of the card this pull request carries (its `wt/issue-<n>` branch, else the issues it
    closes), from the issues it closes."""
    match = BRANCH.match(str(node.get("headRefName") or ""))
    mine = [i for i in issues if match and i["number"] == int(match.group(1))] or issues
    return tuple(sorted({b["number"] for i in mine
                         for b in _complete(i.get("blockedBy") or {}, f"#{number}'s issue #{i['number']}'s blockers")
                         if b.get("state") == "OPEN"}))


OPEN_BLOCKERS = """query($owner:String!,$name:String!,$n:Int!){repository(owner:$owner,name:$name){issue(number:$n){
blockedBy(first:50){pageInfo{hasNextPage} nodes{number state}}}}}"""


def open_blockers(cfg: common.Config, card: int) -> tuple:
    """The open issues `card` is blocked by (GitHub's native blocked-by). Unreadable raises."""
    data = common.graphql(OPEN_BLOCKERS, owner=cfg.owner, name=cfg.name, n=int(card))
    issue = (data.get("repository") or {}).get("issue")
    if not issue:
        raise GhError(f"issue #{card} was not found in {cfg.slug}")
    return tuple(sorted(b["number"] for b in _complete(issue["blockedBy"], f"issue #{card}'s blockers")
                        if b.get("state") == "OPEN"))


CARD_STATE = """query($owner:String!,$name:String!,$n:Int!){repository(owner:$owner,name:$name){issue(number:$n){
state closedByPullRequestsReferences(first:20,includeClosedPrs:true){pageInfo{hasNextPage} nodes{number merged mergedAt}}
timelineItems(last:1,itemTypes:[REOPENED_EVENT]){nodes{... on ReopenedEvent{createdAt}}}}}}"""


def closed_card(cfg: common.Config, card: int) -> str | None:
    """Why `card` must not be started, read fresh just before a launch, or None. It is closed, or a merged pull
    request closes it: GitHub closes the issue a moment after the merge, so the milestone read earlier in the same
    tick can still list it while the open pull requests no longer carry it (#905, 2026-11-16 01:00:10). A card
    reopened after its closer merged is open work again: that closer no longer counts (#979, reopened after #1014
    merged, refused every tick from 23:10). Unreadable raises."""
    data = common.graphql(CARD_STATE, owner=cfg.owner, name=cfg.name, n=int(card))
    issue = (data.get("repository") or {}).get("issue")
    if not issue:
        raise GhError(f"issue #{card} was not found in {cfg.slug}")
    if issue.get("state") != "OPEN":
        return f"is {issue.get('state')}"
    reopens = [str(e.get("createdAt") or "") for e in (issue.get("timelineItems") or {}).get("nodes") or []
               if e is not None]
    reopened = max(reopens, default="")
    merged = sorted(p["number"] for p in _complete(issue["closedByPullRequestsReferences"],
                                                   f"issue #{card}'s closing pull requests")
                    if p.get("merged") and not (reopened and str(p.get("mergedAt") or "") < reopened))
    if merged:
        return "is closed by " + ", ".join(f"#{n}" for n in merged) + ", merged"
    return None


# "PR #827 (S7, head `b468752d`) must merge first, or …" (#807), "#755 has to land first", "waits on #755",
# "blocked by card #755": the reason's first sentence is a merge-first dependency on one pull request or card
MERGE_FIRST = re.compile(
    r"^[\s>*_`-]*(?:(?:PR|pull request|card|issue)\s+)?#(\d+)\b[^.;:]*?\b(?:must|has to|needs to|should)\s+"
    r"(?:be\s+)?(?:merge|merged|land|landed)\s+first\b"
    r"|^[\s>*_`-]*(?:it\s+|this\s+card\s+)?(?:waits on|is blocked by|blocked by|depends on)\s+"
    r"(?:(?:PR|pull request|card|issue)\s+)?#(\d+)\b", re.IGNORECASE)
REF = re.compile(r"(?<![\w/])#(\d+)\b")


def merge_first(reason: str) -> int | None:
    """The one pull request or card a NEEDS-PERSON reason only asks to merge first, else None: its first sentence
    says so, and it names no other `#n`. Anything more — two dependencies, a decision — stays a park."""
    match = MERGE_FIRST.match(reason or "")
    if not match:
        return None
    ref = int(match.group(1) or match.group(2))
    return ref if {int(n) for n in REF.findall(reason)} == {ref} else None


CODEOWNERS_PATHS = (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS")  # GitHub's order: the first found counts


def codeowners(cfg: common.Config) -> tuple:
    """The path patterns of the base branch's CODEOWNERS (comments and owners dropped); () when there is none."""
    for path in CODEOWNERS_PATHS:
        try:
            raw = common.gh("api", f"repos/{cfg.slug}/contents/{path}?ref={cfg.base}",
                            "-H", "Accept: application/vnd.github.raw")
        except GhError as exc:
            if "404" in str(exc) or "Not Found" in str(exc):
                continue
            raise
        return tuple(line.split()[0] for line in raw.splitlines()
                     if line.strip() and not line.lstrip().startswith("#"))
    return ()


def _owned(path: str, pattern: str) -> bool:
    """CODEOWNERS matching, for the patterns a repository like this uses: `/x/` and `x/` a directory, `/x` anchored
    at the root, a bare name anywhere, `*` and `**` globs."""
    anchored = pattern.startswith("/") or "/" in pattern.rstrip("/")
    body = pattern.strip("/")
    directory = pattern.endswith("/")
    rx = re.escape(body).replace(r"\*\*", ".*").replace(r"\*", "[^/]*").replace(r"\?", "[^/]")
    rx = ("^" if anchored else r"(?:^|.*/)") + rx + (r"/.*$" if directory else r"(?:/.*)?$")
    return re.match(rx, path) is not None


def owned_paths(files, patterns) -> tuple:
    """The changed paths a CODEOWNERS pattern covers, in order."""
    return tuple(f for f in files or () if any(_owned(f, pattern) for pattern in patterns))


def waits_line(blockers) -> str:
    return "waits on " + ", ".join(f"#{n}" for n in blockers)


def required_checks(cfg: common.Config) -> frozenset:
    """The status-check contexts the base branch's rules require. None found is a refusal, not 'all green'."""
    rules = common.gh_json("api", f"repos/{cfg.slug}/rules/branches/{cfg.base}")
    if not isinstance(rules, list):
        raise GhError(f"the rules for {cfg.base} came back as {type(rules).__name__}, not a list")
    names = frozenset(check["context"] for rule in rules if rule.get("type") == "required_status_checks"
                      for check in (rule.get("parameters") or {}).get("required_status_checks") or [])
    if not names:
        raise GhError(f"no required status checks found on {cfg.base} — refusing to call any head green")
    return names


def check_state(p: Pull, required: frozenset) -> str:
    """green, pending or failing — over the required checks only. A required check not reported is pending."""
    verdict = "green"
    for name in sorted(required):
        runs = [c for c in p.checks if c[0] == name]
        if not runs or any(status != "COMPLETED" for _, status, _ in runs):
            verdict = "pending" if verdict == "green" else verdict
        elif any(conclusion not in PASSED for _, _, conclusion in runs):
            return "failing"
    return verdict


def reviewer_verdict(p: Pull, reviewer: str) -> str | None:
    """The reviewer identity's latest review state on the current head, or None if it has not reviewed it.

    A dismissed review is a withdrawn verdict, so it does not count as the head having been reviewed.
    """
    states = [r.state for r in p.reviews if r.author == reviewer and r.commit == p.head
              and r.state not in ("DISMISSED", "PENDING")]
    return states[-1] if states else None


def verdict(p: Pull, reviewer: str) -> str | None:
    """The verdict the lane acts on at the current head: a person outranks the reviewer bot.

    A dismissed bot review counts for nothing (`reviewer_verdict`). A person's APPROVED on the head after the bot's
    last CHANGES_REQUESTED there (or with no bot verdict at all) is APPROVED: no rework, and a ready, green, unqueued
    pull request is enqueued. A person's own request for changes is theirs to follow up, not a rework trigger, so
    only approvals are read from people.
    """
    on_head = [r for r in p.reviews if r.commit == p.head and r.state in ("APPROVED", "CHANGES_REQUESTED")]
    last_bot_change = max((i for i, r in enumerate(on_head) if r.author == reviewer and r.state == "CHANGES_REQUESTED"),
                          default=-1)
    if any(r.author != reviewer and r.state == "APPROVED" for r in on_head[last_bot_change + 1:]):
        return "APPROVED"
    return reviewer_verdict(p, reviewer)


# An acceptance check a review marks not met: its numbered item in the checks list (`3. **Not met — blocking.**`),
# a finding that names it (`**Acceptance check 3 is unmet.**`, `**Check 5:** not met`), or the lane's own note (`**check 3, check 4 not met.**`).
# A check marked met, or one only mentioned, is none.
UNMET_ITEM = re.compile(r"^[ \t>]*(\d+)[.)][ \t]+[*_`]*[ \t]*(?:not[ \t]+met|unmet)\b", re.IGNORECASE | re.MULTILINE)
UNMET_NAMED = re.compile(r"\b(?:acceptance[ \t]+)?check[ \t]+(\d+)[ \t*_`:]*(?:is[ \t]+)?(?:still[ \t]+)?(?:not[ \t]+met|unmet)\b",
                         re.IGNORECASE)
UNMET_LANE = re.compile(r"\b((?:check[ \t]+\d+(?:,[ \t]*)?)+)[ \t]+not[ \t]+met\b", re.IGNORECASE)


def unmet_checks(body: str) -> frozenset:
    """The acceptance checks, by number, that a review body marks not met."""
    found = {int(n) for n in UNMET_ITEM.findall(body or "")} | {int(n) for n in UNMET_NAMED.findall(body or "")}
    for group in UNMET_LANE.findall(body or ""):
        found |= {int(n) for n in re.findall(r"\d+", group)}
    return frozenset(found)


SAME_BLOCKER_ROUNDS = 3  # verdicts in a row with one acceptance check not met: the card parks, whatever its cap


def same_blocker(p: Pull, reviewer: str, rounds: int = SAME_BLOCKER_ROUNDS) -> tuple:
    """The acceptance checks the reviewer bot marked not met in each of its last `rounds` verdicts, in a row, each
    on a different head — or () when there is no such check (#1146: check 3 of #1153 blocked at 503c3abb, b57eec9e
    and 674addf5, and the cap still let a third rework round start). The bot's latest verdict on each head counts
    (a re-review supersedes the one before it there); an approval or a dismissed verdict among those breaks the run.
    Returns (checks, heads) — the check numbers in order and the heads, oldest first."""
    latest: dict[str, Review] = {}
    for r in p.reviews:
        if r.author == reviewer and r.state in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED") and r.commit:
            latest.pop(r.commit, None)  # re-inserted: the order is that of each head's latest verdict
            latest[r.commit] = r
    last = list(latest.items())[-rounds:]
    if rounds < 1 or len(last) < rounds or any(r.state != "CHANGES_REQUESTED" for _, r in last):
        return ()
    shared = frozenset.intersection(*(unmet_checks(r.body) for _, r in last))
    return (tuple(sorted(shared)), tuple(head for head, _ in last)) if shared else ()


def review_due_after_dismissal(p: Pull, reviewer: str) -> bool:
    """The newest review on the pull request is the reviewer bot's, dismissed, at the current head, and nothing
    came after it: a maintainer withdrew the verdict (#1089: with a Decision that the requested change is not to be
    made). There is nothing for a worker to change — the next step is a review of the same head, not a rework."""
    reviews = [r for r in p.reviews if r.state != "PENDING"]
    if not reviews:
        return False
    last = reviews[-1]
    return last.author == reviewer and last.state == "DISMISSED" and last.commit == p.head


def ready_without_worker(p: Pull, reviewer: str) -> str:
    """Why an open draft needs no worker, only to be marked ready: its verdict was dismissed with nothing after it
    (a review is next), or an approval stands on its head (a rework that changed nothing left it a draft: #1092 was
    approved at 21:39:59Z, and the rework started at 21:40 on the old Decision turned it back into one). '' else."""
    if p.state != "OPEN" or not p.draft:
        return ""
    if review_due_after_dismissal(p, reviewer):
        return "its verdict was dismissed, nothing newer"
    if verdict(p, reviewer) == "APPROVED":
        return f"approved at {p.head[:8]}"
    return ""


def person_approved(p: Pull, reviewer: str) -> str:
    """The login of a person (not the reviewer bot) whose approval on the current head stands, or ''."""
    if verdict(p, reviewer) != "APPROVED":
        return ""
    people = [r.author for r in p.reviews if r.commit == p.head and r.state == "APPROVED" and r.author != reviewer]
    return people[-1] if people else ""


# The card body's Decisions section is the one source of a maintainer's Decisions for routing, the worker's brief and
# the reviewer's brief (lunate-lane#104). Its heading is `## Decision` or `## Decisions`, with anything after it
# (#1145 wrote `## Decision (maintainer)`); its entries are its list items, dated or not, each with its continuation
# lines, and its paragraphs. When an entry appeared comes from the card's edit history, never from a date in it.
DECISIONS_HEADING = re.compile(r"^##\s+decisions?\b", re.IGNORECASE)
DECISION_ITEM = re.compile(r"^ ?[-*+]\s+")
CARD_EDITS = """query($owner:String!,$name:String!,$n:Int!){repository(owner:$owner,name:$name){issue(number:$n){
createdAt body userContentEdits(first:100){pageInfo{hasNextPage} nodes{editedAt diff}}}}}"""


def decision_entries(body: str) -> list[str]:
    """The entries of the card's Decisions section (see `DECISIONS_HEADING`), each verbatim, its lines joined by
    newlines: every top-level list item with its indented continuation lines, and every paragraph. A sub-heading
    inside the section is not an entry."""
    entries: list[str] = []
    current: list[str] = []
    kind, inside = "", False

    def flush() -> None:
        nonlocal current, kind
        if current:
            entries.append("\n".join(current))
        current, kind = [], ""

    for line in (body or "").splitlines():
        if line.startswith("## "):
            flush()
            inside = bool(DECISIONS_HEADING.match(line))
            continue
        if not inside:
            continue
        if not line.strip():
            if kind == "paragraph":
                flush()
            continue
        if DECISION_ITEM.match(line):
            flush()
            current, kind = [line.rstrip()], "item"
        elif kind == "item" and line.startswith((" ", "\t")):
            current.append(line.rstrip())
        elif line.lstrip().startswith("#"):
            flush()
        elif kind == "paragraph":
            current.append(line.rstrip())
        else:
            flush()
            current, kind = [line.rstrip()], "paragraph"
    flush()
    return entries


def _flat(text: str) -> str:
    return " ".join(str(text).split())


def decision_times(cfg: common.Config, card: int) -> list[tuple[str, str]]:
    """(entry, when it first appeared on the card) for each entry of the card's Decisions section now, the entry on
    one line. The time comes from the card's edit history: the first edit whose text holds the entry. One that is in
    no recorded edit dates from the card's creation."""
    data = common.graphql(CARD_EDITS, owner=cfg.owner, name=cfg.name, n=int(card))
    issue = (data.get("repository") or {}).get("issue")
    if not issue:
        raise GhError(f"card #{card} was not found in {cfg.slug}")
    edits = issue["userContentEdits"]
    if (edits.get("pageInfo") or {}).get("hasNextPage"):
        raise GhError(f"card #{card} has more than 100 edits — cannot tell when its Decisions appeared")
    history = sorted(((str(e["editedAt"]), str(e.get("diff") or "")) for e in edits["nodes"]), key=lambda e: e[0])
    out = []
    for entry in decision_entries(issue.get("body") or ""):
        flat = _flat(entry)
        key = flat[:120]
        when = next((at for at, text in history if key in _flat(text)), str(issue["createdAt"]))
        out.append((flat, when))
    return out


def newer_decision(cfg: common.Config, p: Pull) -> str:
    """The card's newest Decision entry that appeared after the pull request's head commit and that no approval on
    the head came after, or ''. Such a pull request is due for a rework that carries it out, approved and green or
    not, and is not enqueued first (#839, 2026-11-14: approved and clean, it would have merged without #624's newest
    decision). See `decision_trigger`."""
    return decision_trigger(cfg, p)[0]


NO_CHANGE = "**No code change required**"  # the worker's answer to a Decision that asks for nothing in the branch
NO_CHANGE_LINE = re.compile(r"^[ \t>*_`]*NO-CHANGE-REQUIRED[*_`]*[ \t]*:[*_`]*[ \t]*(\S.*)$", re.MULTILINE)


def no_change_reason(report: str) -> str | None:
    """The worker's `NO-CHANGE-REQUIRED: <why>`, if its final message has one with a reason, else None."""
    found = NO_CHANGE_LINE.findall(report or "")
    return found[-1].strip() if found else None


def decision_answer(cfg: common.Config, number: int, since: datetime.datetime) -> str:
    """When the worker identity last answered the pull request's Decision with no code change (a comment carrying
    `NO_CHANGE`) after `since`, as an ISO time, or ''."""
    data = common.graphql(REPORT, owner=cfg.owner, name=cfg.name, n=int(number))
    node = (data.get("repository") or {}).get("pullRequest")
    if not node:
        raise GhError(f"pull request #{number} was not found in {cfg.slug}")
    times = [at for c in node["comments"]["nodes"]
             if login(c.get("author")) == cfg.worker_app and NO_CHANGE in str(c.get("body") or "")
             for at in (_when(str(c.get("createdAt") or "")),) if at is not None and at > since]
    return max(times).strftime("%Y-%m-%dT%H:%M:%SZ") if times else ""


def decision_trigger(cfg: common.Config, p: Pull) -> tuple[str, str, str]:
    """(Decision, cleared, answered) for the card's newest Decision entry that appeared after the head commit.

    `cleared` — 'approved at <time> by <login>, after <entry>' — when the head carries an approval submitted after it
    appeared (lunate-lane#96): a Decision that asks for no change (#1089: "the Purpose line stands") is answered by
    approving the head as it is. Any standing APPROVED review on the head counts, the reviewer bot's or a person's:
    its brief, or the person, read the Decision. Decision is '' then.

    `answered` — 'answered with no code change at <time>' — when, with no such approval, the worker answered it with
    no code change after it appeared (lunate-lane#104: #1145's Decision only moved an acceptance check to
    `## Maintainer steps`). Decision stays set: the pull request is still not enqueued and stays unarmed, but it is
    not reworked again; a review is next, and an approval then clears it, a request for changes is a rework round.

    Otherwise the Decision still asks for a rework. A request for changes clears nothing. ('', '', '') when no
    Decision is newer than the head commit."""
    if p.card is None or not p.committed:
        return "", "", ""
    committed = _when(p.committed)
    if committed is None:
        return "", "", ""
    later = [(_when(when) or committed, entry) for entry, when in decision_times(cfg, p.card)]
    later = [(when, entry) for when, entry in later if when > committed]
    if not later:
        return "", "", ""
    when, entry = max(later)
    approvals = [(at, r.author) for r in p.reviews if r.commit == p.head and r.state == "APPROVED"
                 for at in (_when(r.submitted),) if at is not None and at > when]
    if approvals:
        at, who = max(approvals)
        return "", f"approved at {at.strftime('%Y-%m-%dT%H:%M:%SZ')} by {who}, after {entry[:120]}", ""
    answered = decision_answer(cfg, p.number, when)
    return entry, "", f"answered with no code change at {answered}" if answered else ""


def superseded_by_person(p: Pull, reviewer: str) -> tuple[str, tuple[int, ...]]:
    """(person, bot review ids): the reviewer bot's standing (not dismissed) requests for changes that a person's
    approval of the current head supersedes, with that person's login; ('', ()) when there are none. Every one on
    an older head (#839, 2026-11-14: two left at 9817096fa and 64a8aec75 kept GitHub's reviewDecision from
    approving), and on the current head those before the approval — a bot review after it still stands. Only ever
    the bot's reviews: a person's review is never superseded by the bot's."""
    order = list(p.reviews)
    approvals = [i for i, r in enumerate(order) if r.commit == p.head and r.author != reviewer and r.state == "APPROVED"]
    if not approvals:
        return "", ()
    last = approvals[-1]
    ids = tuple(r.id for i, r in enumerate(order) if r.author == reviewer and r.state == "CHANGES_REQUESTED" and r.id
                and (r.commit != p.head or i < last))
    return (order[last].author, ids) if ids else ("", ())


WRITE_ACCESS = ("admin", "maintain", "write")


def can_write(cfg: common.Config, login_name: str) -> bool:
    """Whether `login_name` has write access (or more) to the repository: only their approval counts for GitHub."""
    data = common.gh_json("api", f"repos/{cfg.slug}/collaborators/{login_name}/permission")
    return str(data.get("role_name") or data.get("permission") or "") in WRITE_ACCESS


def landed_parents(cfg: common.Config, number: int) -> tuple[str, int]:
    """(merge commit, its parent count) of a merged pull request: 1 is a squash, 2 a merge commit (#6)."""
    data = common.graphql("""query($owner:String!,$name:String!,$n:Int!){repository(owner:$owner,name:$name){
pullRequest(number:$n){state mergeCommit{oid parents(first:3){totalCount}}}}}""", owner=cfg.owner, name=cfg.name,
                          n=int(number))
    node = (data.get("repository") or {}).get("pullRequest") or {}
    commit = node.get("mergeCommit")
    if node.get("state") != "MERGED" or not isinstance(commit, dict):
        raise GhError(f"#{number} is {str(node.get('state') or 'unreadable').lower()}, not merged with a commit")
    return str(commit["oid"]), int(commit["parents"]["totalCount"])


REPORT = """query($owner:String!,$name:String!,$n:Int!){repository(owner:$owner,name:$name){pullRequest(number:$n){
comments(last:50){nodes{author{login} body createdAt}}}}}"""


def worker_report(cfg: common.Config, number: int) -> str:
    """The worker identity's latest session report on the pull request, or '' when it has posted none."""
    data = common.graphql(REPORT, owner=cfg.owner, name=cfg.name, n=int(number))
    node = (data.get("repository") or {}).get("pullRequest")
    if not node:
        raise GhError(f"pull request #{number} was not found in {cfg.slug}")
    found = [c["body"] for c in node["comments"]["nodes"]
             if login(c.get("author")) == cfg.worker_app and str(c.get("body") or "").startswith("**Worker session**")]
    return found[-1] if found else ""


DONE = "COMPLETED"


def _suite_key(suite: dict) -> tuple:
    run = suite.get("workflowRun") or {}
    return (str(suite.get("createdAt") or ""), int(run.get("runAttempt") or 0), int(suite.get("databaseId") or 0))


def newest_runs(check_runs: list, suites: list) -> list:
    """For each check name, its newest check run on the head — the latest created (check-run ids only grow, so a
    rerun attempt's run and a newer workflow run's run both win) — as GitHub judges a head.

    A check is still pending while a run or attempt of the same workflow that will produce it again is queued or
    in progress: a newer check suite of that workflow, or the same suite re-queued for a rerun, that is not
    completed. That is the state right after a pull request is marked ready: the draft run's deliberate `ci-ok`
    failure is the newest `ci-ok` until the ready run creates its own. The returned runs are copies with
    status IN_PROGRESS and no conclusion where that applies.
    """
    suites = [s for s in suites if s is not None]  # a null node: GraphQL could not resolve that suite
    check_runs = [c for c in check_runs if c is not None]
    every_suite = {int(s.get("databaseId") or 0): s for s in suites}
    for c in check_runs:
        suite = c.get("checkSuite") or {}
        every_suite.setdefault(int(suite.get("databaseId") or 0), suite)

    def workflow(suite: dict):
        return (((suite.get("workflowRun") or {}).get("workflow")) or {}).get("databaseId")

    latest: dict = {}
    for c in check_runs:
        current = latest.get(c["name"])
        if current is None or int(c.get("databaseId") or 0) > int(current.get("databaseId") or 0):
            latest[c["name"]] = c
    found = []
    for name in sorted(latest):
        c = latest[name]
        own = c.get("checkSuite") or {}
        flow = workflow(own)
        coming = flow is not None and any(
            workflow(s) == flow and s.get("status") not in (None, DONE) and _suite_key(s) >= _suite_key(own)
            for s in every_suite.values())
        if c.get("status") == DONE and coming:
            c = {**c, "status": "IN_PROGRESS", "conclusion": None}
        found.append(c)
    return found


def _run(c: dict) -> Run:
    steps = c.get("steps") or {}
    unread = (steps.get("pageInfo") or {}).get("hasNextPage") or "nodes" not in steps
    names = tuple(str((s or {}).get("name") or "") for s in steps.get("nodes") or []
                  if (s or {}).get("conclusion") == "FAILURE")
    if unread:
        names += ("<steps unread>",)
    run_id = ((c.get("checkSuite") or {}).get("workflowRun") or {}).get("databaseId")
    return Run(str(c["name"]), str(c.get("conclusion") or ""), int(c.get("databaseId") or 0),
               str(c.get("detailsUrl") or ""), int(run_id or 0), bool(names), names)


def _when(stamp: str) -> datetime.datetime | None:
    try:
        return datetime.datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return None


def _queue_removal(node: dict, head_commit: dict) -> dict:
    """The queue's latest removal, when it removed the current head: {reason, at, person}, empty strings otherwise.

    The event's `beforeCommit` is the merge group's commit, not the pull request's head (#824: 94545e80, the queue's
    squash of the head f6343b65), so it never names the head. A removal counts for the current head when it came
    after the head was committed: a rework always ends in a new commit (it merges origin/main), so an older removal
    is history, not a reason to act (review of #17). A removal by a person (a User) is their decision: `person`."""
    found = {"reason": "", "at": "", "person": ""}
    for event in ((node.get("queueRemoval") or {}).get("nodes") or [])[-1:]:
        at, committed = _when(event.get("createdAt") or ""), _when(head_commit.get("committedDate") or "")
        if at is None or committed is None or at <= committed:
            continue
        actor = event.get("actor") or {}
        if actor.get("__typename") == "User":
            found["person"] = login(actor)
        else:
            found.update(reason=str(event.get("reason") or "removed"), at=str(event["createdAt"]))
    return found


def _disarmed_by(node: dict, worker_app: str) -> str:
    """The login of a person (a User, not an App) whose turning auto-merge off is the latest auto-merge event."""
    for event in ((node.get("autoMergeEvents") or {}).get("nodes") or [])[-1:]:
        actor = event.get("actor") or {}
        if event.get("__typename") == "AutoMergeDisabledEvent" and actor.get("__typename") == "User" \
                and login(actor) != worker_app:
            return login(actor)
    return ""


def failure_kind(p: Pull, required: frozenset, aggregate: tuple | None = None) -> str | None:
    """'infra' or 'real' for a head whose required checks are failing, else None.

    A run is infra when it was cancelled, timed out or failed to start with no failing step. The required
    aggregate check (`ci-ok`, `aggregate` = (check name, its aggregating step), from lane.json) is judged by the
    jobs it rolls up — the other check runs of its workflow run: its failure is infra when the only step that
    failed is the aggregating one and every job beside it that did not succeed is infra; it is real when any
    aggregated job has a failing step, when ci-ok fails at another step, or when it fails with nothing beneath
    it failing. Any other required check that failed for real is real, whatever its legs did. A failure the
    lane cannot attribute (a status context, unread steps, no workflow run) is real: a rerun is only for what
    is plainly the runner's fault.
    """
    if check_state(p, required) != "failing":
        return None
    if aggregate is None:
        cfg = common.config()
        aggregate = (cfg.aggregate_check, cfg.aggregate_step)
    name, step = aggregate
    failing = [r for r in p.runs if r.conclusion and r.conclusion not in PASSED]
    if any(c[0] in required and c[0] not in {r.name for r in p.runs} for c in p.checks if c[2] not in PASSED):
        return "real"  # a required status context, not a check run: nothing to rerun

    def infra(r: Run) -> bool:
        return r.conclusion in INFRA and not r.failed_step and r.run_id > 0

    if not failing:
        return "real"
    for r in failing:
        if r.name == name and r.name in required and not infra(r):
            if r.run_id == 0 or set(r.failed_steps) != {step}:
                return "real"  # ci-ok failed somewhere other than its aggregating step
            jobs = [j for j in p.runs if j.run_id == r.run_id and j.name != name and j.conclusion not in PASSED]
            if not jobs or not all(infra(j) for j in jobs):
                return "real"  # an aggregated job failed for real, or ci-ok failed with nothing beneath it
        elif not infra(r):
            return "real"
    return "infra"


def infra_runs(p: Pull) -> tuple:
    """The workflow runs to rerun for an infra failure: those of the failing check runs, each once."""
    return tuple(sorted({r.run_id for r in p.runs if r.conclusion and r.conclusion not in PASSED and r.run_id}))


# the aggregate job's step prints the payload's flag in its log, as its env `DRAFT: ${{ github.event.pull_request.draft }}`
DRAFT_ENV = re.compile(r"^\S*\s+DRAFT: (true|false)\s*$", re.MULTILINE)


def run_draft(cfg: common.Config, run_id: int) -> bool | None:
    """The `draft` flag of the pull_request event payload a workflow run started from: True, False, or None when
    no log of its aggregate job shows it (none ran, the logs expired, or the run is not a pull_request run).

    GitHub's API does not return a run's payload, and a draft run looks like the ready run in every field it does
    return. The aggregate job (`ci-ok`) of the CI workflow prints it. Every attempt of a run keeps the first
    attempt's payload, so any attempt's log answers. A failed read raises."""
    jobs = common.gh_json("api", f"repos/{cfg.slug}/actions/runs/{int(run_id)}/jobs?filter=all&per_page=100")
    for job in sorted((j for j in jobs.get("jobs") or [] if j.get("name") == cfg.aggregate_check),
                      key=lambda j: -int(j.get("id") or 0)):
        try:
            log = common.gh("api", f"repos/{cfg.slug}/actions/jobs/{int(job['id'])}/logs")
        except GhError:
            continue  # a job that never started has no log; another attempt's may
        found = DRAFT_ENV.search(log)
        if found:
            return found.group(1) == "true"
    return None


CONFLICT = "conflicts with the base branch"
QUEUE_CONFLICT = "queue conflict"
QUEUE_FAILURE = "queue failure: "
REQUEUE_LIMIT = 2  # infra ejections re-enqueued per head; past it the digest says "stuck in queue"
QUEUE_RUN_WINDOW = datetime.timedelta(hours=24)  # how far before its removal an entry's merge_group run is looked for
RUN_LISTING_LIMIT = 1000  # GitHub's run search returns at most this many


@dataclasses.dataclass(frozen=True)
class Ejection:
    """What took a pull request out of the merge queue at its current head, from the last merge_group run of its
    entry (`gh-readonly-queue/<base>/pr-<n>-*`). `kind`: 'infra' (re-enqueue), 'conflict' (rework), 'real' (rework
    with the failing job), or 'pending' (GitHub has not computed mergeability yet: next tick)."""
    kind: str
    reason: str  # GitHub's removal reason (failed_checks, merge_conflict, …)
    at: str  # the removal's createdAt: one removal is acted on once
    why: str  # one line: what was found
    run_id: int = 0
    job: str = ""  # real: the failing job's name
    job_id: int = 0
    steps: tuple = ()  # real: its failing steps

    @property
    def job_url(self) -> str:
        return f"https://github.com/{common.config().slug}/actions/runs/{self.run_id}/job/{self.job_id}"


def queue_run(cfg: common.Config, number: int, removed_at: str) -> dict | None:
    """The last run of the CI workflow for this pull request's queue entry that started before its removal, or None.
    The listing is complete or raises (rows counted against GitHub's total)."""
    end = _when(removed_at)
    if end is None:
        raise GhError(f"#{number}'s queue removal has no readable time ({removed_at!r})")
    start = end - QUEUE_RUN_WINDOW
    stamp = "%Y-%m-%dT%H:%M:%SZ"
    raw = common.gh("api", "--paginate", f"repos/{cfg.slug}/actions/runs?event=merge_group&per_page=100"
                    f"&created={start.strftime(stamp)}..{end.strftime(stamp)}",
                    "--jq", '"T\\t\\(.total_count)", (.workflow_runs[] | [.id, .name, .head_branch, .created_at] | @tsv)')
    totals, rows = set(), []
    for line in raw.splitlines():
        cells = line.split("\t")
        if cells[0] == "T" and len(cells) == 2:
            totals.add(int(cells[1]))
        elif len(cells) == 4:
            rows.append(cells)
        elif line.strip():
            raise GhError(f"the merge_group run listing for #{number} has a line it cannot read: {line[:80]!r}")
    if len(totals) != 1 or len(rows) != next(iter(totals)) or len(rows) >= RUN_LISTING_LIMIT:
        raise GhError(f"the merge_group run listing for #{number} came back incomplete "
                      f"({len(rows)} rows, total {sorted(totals) or 'unread'})")
    prefix = f"gh-readonly-queue/{cfg.base}/pr-{int(number)}-"
    mine = [r for r in rows if r[1] == cfg.ci_workflow and r[2].startswith(prefix)]
    if not mine:
        return None
    run_id, name, branch, created = max(mine, key=lambda r: (r[3], int(r[0])))
    return {"id": int(run_id), "name": name, "branch": branch, "created": created}


PASSED_JOB = {"success", "skipped", "neutral"}

# A failing step whose last lines carry one of these failed on the network or a registry, not on the change: #1095
# (2026-12-03, merge_group run 47191772435) left the queue on `docker pull ubuntu:24.04` failing with
# `Post "https://auth.docker.io/token": net/http: TLS handshake timeout`, was reworked as a real failure, and the
# rework had nothing to change.
NETWORK_FAILURES = re.compile(
    r"TLS handshake timeout|i/o timeout|connection reset by peer|connection refused|Could not resolve host|"
    r"Temporary failure in name resolution|net/http: request canceled|failed to fetch oauth token|toomanyrequests|"
    r"\b(?:502 Bad Gateway|503 Service Unavailable|504 Gateway Time-?out)\b", re.IGNORECASE)
STEP_TAIL = 15  # how many lines before a failing step's `##[error]` are read for a network failure


def network_failure(cfg: common.Config, job_id: int) -> str:
    """The network or registry error that failed this job's failing step, from the last lines before its first
    `##[error]` (within that step), or ''. A log that cannot be read is '' — the removal stays a real failure."""
    try:
        log = common.gh("api", f"repos/{cfg.slug}/actions/jobs/{int(job_id)}/logs")
    except GhError:
        return ""
    lines = str(log or "").splitlines()
    end = next((i for i, line in enumerate(lines) if "##[error]" in line), None)
    if end is None:
        return ""
    start = max((i for i in range(end) if "##[group]Run " in lines[i]), default=0)
    for line in reversed(lines[max(start, end - STEP_TAIL):end + 1]):
        found = NETWORK_FAILURES.findall(line)
        if found:  # the last on the line: an error chain ends with its cause
            return found[-1]
    return ""


def queue_ejection(cfg: common.Config, number: int, reason: str, at: str, mergeable: str) -> Ejection:
    """Classify a removal of the current head from the merge queue.

    conflict: GitHub reads the pull request CONFLICTING with the base. A merge_conflict removal of a pull request
    that is MERGEABLE now conflicted with an entry ahead of it that has since left (#827): there is nothing to merge
    in a rework, so it is re-enqueued like infra, under the same cap. UNKNOWN is 'pending'.
    real: a job of the entry's merge_group run has a failing step — the aggregate check (`ci-ok`) only when it
    failed at a step other than its aggregating one — that did not fail on the network (`network_failure`).
    infra: everything else — the failed jobs were cancelled or timed out without a failing step (#824 and #829:
    a macOS shard "not acquired by Runner", 0 steps), their failing step failed on the network or a registry
    (#1095: Docker Hub's TLS handshake timeout), no job failed, or no merge_group run of the entry exists."""
    if mergeable == "CONFLICTING":
        return Ejection("conflict", reason, at, "GitHub reads it CONFLICTING with the base")
    if reason.lower() == "merge_conflict":
        if mergeable != "MERGEABLE":
            return Ejection("pending", reason, at, f"the queue saw a conflict; GitHub reads it {mergeable or 'unread'}")
        return Ejection("infra", reason, at, "the queue saw a conflict with an entry ahead of it; GitHub reads it "
                                              "MERGEABLE with the base now")
    run = queue_run(cfg, number, at)
    if run is None:
        return Ejection("infra", reason, at, "no merge_group run of its entry was found")
    listing = common.gh_json("api", f"repos/{cfg.slug}/actions/runs/{run['id']}/jobs?filter=latest&per_page=100")
    jobs = listing.get("jobs") if isinstance(listing, dict) else None
    if not isinstance(jobs, list) or int(listing.get("total_count") or 0) != len(jobs):
        raise GhError(f"the jobs of merge_group run {run['id']} (#{number}) came back incomplete")
    real, infra = [], []
    for job in sorted(jobs, key=lambda j: (j.get("name") == cfg.aggregate_check, str(j.get("name")))):
        conclusion = str(job.get("conclusion") or "")
        if not conclusion or conclusion in PASSED_JOB:
            continue
        steps = job.get("steps") or []
        failed = tuple(str(s.get("name") or "") for s in steps if s.get("conclusion") == "failure")
        name = str(job.get("name") or "")
        if name == cfg.aggregate_check:
            if failed and set(failed) != {cfg.aggregate_step}:
                real.append((name, int(job.get("id") or 0), failed))
            continue
        if failed:
            network = network_failure(cfg, int(job.get("id") or 0))
            if network:
                infra.append(f"{name} failed at {', '.join(failed)} on the network ({network})")
            else:
                real.append((name, int(job.get("id") or 0), failed))
        else:
            infra.append(f"{name} {conclusion} with {len(steps)} step(s)")
    if real:
        name, job_id, failed = real[0]
        return Ejection("real", reason, at, f"{name} failed at {', '.join(failed)} in merge_group run {run['id']}",
                        run["id"], name, job_id, failed)
    return Ejection("infra", reason, at, (", ".join(infra) if infra else "no job failed")
                    + f" in merge_group run {run['id']}", run["id"])


def needs_enqueue(p: Pull, required: frozenset, reviewer: str) -> bool:
    """A ready, approved, green worker pull request that is not in the merge queue: the feeder enqueues it itself
    (`enqueuePullRequest`) instead of arming auto-merge and trusting GitHub to add it. Not when a person turned
    auto-merge off or took it out of the queue, not while its card waits on an open issue, not when GitHub does not
    read it MERGEABLE, and not when the queue removed this head: that is an ejection (`Ejection`), handled by kind.
    Only when GitHub's reviewDecision is APPROVED: the bot's approval alone does not satisfy a code-owner review
    (GitHub refuses the enqueue with "Waiting on code owner review"), so such a pull request waits for the
    maintainer's approval — the digest lists it — and the next tick after it enqueues it."""
    return (p.state == "OPEN" and not p.draft and not p.in_queue and not p.disarmed_by and not p.dequeued_by
            and not p.waits_on and not p.decided_after and p.mergeable == "MERGEABLE" and not p.queue_removal and p.ejection is None
            and p.review_decision == "APPROVED" and check_state(p, required) == "green"
            and verdict(p, reviewer) == "APPROVED")


def stuck_reason(p: Pull, required: frozenset, reviewer: str, reran: frozenset = frozenset(),
                 reworked: frozenset = frozenset()) -> str | None:
    """Why an open, ready pull request is stuck and goes back to a worker (#8), or None.

    Red on a required check; CONFLICTING with the base (a `queue conflict` when the queue removed this head); or
    approved, removed from the merge queue at this head, and its merge_group run failed for real (a failing step:
    `queue failure: <job>`). An infra ejection is not stuck: the feeder re-enqueues it. A draft is unfinished work,
    not stuck; UNKNOWN mergeability is not a conflict. A queue failure whose removal was reworked once already —
    `reworked`: (pull request, head, removal time), `harness.ejection_reworks` — is not stuck again (lunate-lane#115:
    #1170 went back to a worker twice for one `tree-checks` removal of `378deecda`); the worker's own brief passes
    none, so it still names the failure.
    """
    if p.state != "OPEN" or p.draft:
        return None
    if p.mergeable == "CONFLICTING":
        return QUEUE_CONFLICT if p.ejection is not None else CONFLICT
    if check_state(p, required) == "failing":
        if failure_kind(p, required) == "real":
            return "required checks failing"
        if (p.number, p.head) in reran:  # `reran`: (pull request, head) pairs already rerun once
            return "required checks cancelled or timed out again after a rerun"
        return None  # the feeder reruns it once instead
    if p.disarmed_by or p.dequeued_by:
        return None  # a person turned auto-merge off or dequeued it: their decision, not a rework (the digest says who)
    if p.ejection is not None and p.ejection.kind == "real" and verdict(p, reviewer) == "APPROVED":
        if (p.number, p.head, p.ejection.at) in reworked:
            return None  # reworked once for this removal of this head; the feeder notes it (`cards.plan`)
        return QUEUE_FAILURE + p.ejection.job
    return None  # an infra ejection is re-enqueued by the feeder; one still being read is left for the next tick


def orphaned_draft(p: Pull, running, parked) -> bool:
    """A worker pull request left a draft with nobody on it: no worker running its card, and the card not parked.
    A run that does not finish cleanly leaves its pull request a draft; nothing else moves a draft, so it would
    sit unseen (#816). The feeder relaunches it, with idle runs counted, and parks it at the cap."""
    return p.state == "OPEN" and p.draft and p.card is not None and p.card not in running and p.card not in parked


# only at the start of a line (after markup, a quote or a list marker): a mention mid-sentence — #818's review said
# "this is a worker-fixable omission, not a `NEEDS-PERSON` item." — is not a request for a person
NEEDS_PERSON = re.compile(r"^[ \t>*_`-]*NEEDS-PERSON\b[*_`]*[ \t]*[:—–-]?[ \t]*(.*)", re.MULTILINE)
REASON_LIMIT = 300
# a line that denies the need — `NEEDS-PERSON: none.` after "no NEEDS-PERSON decision is required" (#1034, which
# parked its own finished card on the reason "none.") — is no request: the whole reason is the denial, or the
# denial ends at a stop ("none — every check is met")
DENIAL = re.compile(r"(?:none|no|n/?a|nothing|not (?:needed|required))(?:[ \t]+(?:needed|required))?"
                    r"[ \t]*(?:[.;:,!—–(-].*)?", re.IGNORECASE)
# nor is a line that names nothing a person could do (#789 parked on "none."; a bare `NEEDS-PERSON`, "-", "TBD",
# "(none)", "no person is needed", "nothing to decide"): it goes back to the worker as a rework round instead
NO_ASK = re.compile(r"[\W_]*(?:(?:tbd|tba|todo|unknown|n/?a|none|nil)[\W_]*)?"
                    r"|no (?:person|one|human|maintainer|decision|input|action)(?: is)? (?:needed|required|necessary)\b.*"
                    r"|nothing (?:to (?:decide|supply|do)|(?:is )?(?:needed|required|left)(?: to do)?)\b.*",
                    re.IGNORECASE | re.DOTALL)


def no_ask(reason: str) -> bool:
    """The reason of a NEEDS-PERSON line asks a person for nothing: a denial, a placeholder or nothing at all."""
    reason = (reason or "").strip()
    return DENIAL.fullmatch(reason) is not None or NO_ASK.fullmatch(reason) is not None
# a card's "## Maintainer steps", and any check only evidence from after the merge or from outside this repository
# can satisfy, are the maintainer's after the merge: never a reason to stop for a person
AFTER_MERGE = re.compile(r"\bmaintainer[ -]steps?\b|\bpost-merge\b|\bafter (?:the |it )?merg(?:e|es|ing)\b"
                         r"|\b(?:outside|not in) (?:this|the) repositor(?:y|ies)\b", re.IGNORECASE)


def after_merge_only(reason: str) -> bool:
    """A NEEDS-PERSON reason whose first sentence puts it after the merge or outside the repository: the card's
    Maintainer steps (#817: "the two Maintainer steps require consecutive green nightly macOS full-suite runs after
    merge. …"), or a check only a measurement after merge can evidence (#843's check 6: "… the first real queue
    run for this change is only available after merge; …")."""
    first = re.split(r"(?<=[.;!?])\s", (reason or "").strip(), maxsplit=1)[0]
    return AFTER_MERGE.search(first) is not None


def needs_person(text: str) -> str | None:
    """The reason after the first line that starts with `NEEDS-PERSON:` in a worker's report or a review body, or
    None when there is no such line. A finding nobody can meet inside the card — a maintainer's decision, a failure in code the diff
    does not touch, evidence only a real release gives — stops the card for a person instead of another round.
    One about the card's Maintainer steps, or a check only evidence after the merge or outside this repository
    can satisfy, is not one (`after_merge_only`): those are the maintainer's after the merge, so it is read as no
    NEEDS-PERSON at all."""
    reason = raw_needs_person(text)
    if reason is None or (after_merge_only(reason) and merge_first(reason) is None):  # a merge-first is a wait
        return None
    return reason[:REASON_LIMIT]


def _line_reason(text: str) -> tuple[str, str] | None:
    """(the NEEDS-PERSON line as written, its reason), or None without such a line. A line with nothing after the
    marker takes its reason from the next non-blank line, unless that is a heading or another marker."""
    text = text or ""
    match = NEEDS_PERSON.search(text)
    if not match:
        return None
    reason = match.group(1).strip().strip("*_` ").strip()
    if not reason:
        following = next((l.strip() for l in text[match.end():].splitlines() if l.strip()), "")
        if following and not following.startswith("#") and not NEEDS_PERSON.match(following):
            reason = following.strip("*_` ").strip()
    return match.group(0).strip(), reason


def raw_needs_person(text: str) -> str | None:
    """The NEEDS-PERSON line's reason as written, Maintainer steps or not; None without such a line, or with one
    that asks a person for nothing (`NEEDS-PERSON: none.`, a bare marker, a placeholder: `no_ask`)."""
    found = _line_reason(text)
    return None if found is None or no_ask(found[1]) else found[1]


def empty_needs_person(text: str) -> str | None:
    """The NEEDS-PERSON line as written when it asks a person for nothing (`no_ask`); None without such a line, or
    when it names a concrete ask. The worker's is no park: its pull request goes back to it as a rework round."""
    found = _line_reason(text)
    return found[0] if found is not None and no_ask(found[1]) else None


class CiRun(typing.NamedTuple):
    """One run of the pull-request CI workflow on a head. `ready_job` is the status or conclusion of the job that
    only runs on a ready pull request ('SKIPPED' on a draft), '' while it does not exist yet."""
    id: int
    status: str
    conclusion: str
    created: str
    ready_job: str

    @property
    def cancelled(self) -> bool:
        return self.conclusion == "CANCELLED"


CI_RUNS = """query($owner:String!,$name:String!,$oid:GitObjectID!,$job:String!){repository(owner:$owner,name:$name){
object(oid:$oid){... on Commit{checkSuites(first:100){pageInfo{hasNextPage} nodes{status conclusion createdAt
workflowRun{databaseId event workflow{name}} checkRuns(first:10,filterBy:{checkName:$job}){nodes{status conclusion}}}}}}}}"""


def ci_runs(cfg: common.Config, head: str) -> list[CiRun]:
    """Every pull-request run of the CI workflow (`checks.workflow`) on `head`, oldest first. An unreadable head is
    a GhError, never 'no runs'."""
    data = common.graphql(CI_RUNS, owner=cfg.owner, name=cfg.name, oid=head, job=cfg.ready_job)
    commit = (data.get("repository") or {}).get("object")
    if not isinstance(commit, dict) or "checkSuites" not in commit:
        raise GhError(f"the commit {head[:9]} was not found in {cfg.slug}")
    found = []
    for suite in _complete(commit["checkSuites"], f"{head[:9]}'s check suites"):
        run = suite.get("workflowRun") or {}
        if (run.get("workflow") or {}).get("name") != cfg.ci_workflow or run.get("event") != "pull_request":
            continue
        jobs = (suite.get("checkRuns") or {}).get("nodes") or []
        job = jobs[-1] if jobs else {}
        found.append(CiRun(int(run.get("databaseId") or 0), str(suite.get("status") or ""),
                           str(suite.get("conclusion") or ""), str(suite.get("createdAt") or ""),
                           str(job.get("conclusion") or job.get("status") or "")))
    return sorted(found, key=lambda r: r.id)


def ready_run(r: CiRun, draft_runs: frozenset) -> bool:
    """Whether a CI run saw the pull request as ready: its ready-only job ran (anything but SKIPPED). Before that
    job exists — a run cancelled while queued never gets it — a run that was not on the head yet when the pull
    request was marked ready (`draft_runs`) is the ready_for_review run."""
    if r.ready_job:
        return r.ready_job != "SKIPPED"
    return r.id not in draft_runs


RELEASE_BRANCH = re.compile(r"^release/[^/]+$")
CHANNELS_BRANCH = re.compile(r"^chore/[^/]+-channels$")


def release_owned(branch: str) -> bool:
    """A pull request the release job opens and lands itself (`scripts/release.py`): the release pull request,
    which waits for the maintainer's approval, and its channels pull request. The feeder never enqueues either."""
    return bool(RELEASE_BRANCH.match(branch or "") or CHANNELS_BRANCH.match(branch or ""))
RELEASE_TITLE = "chore(release)"


def is_release(branch: str, title: str) -> bool:
    """A release pull request — branch `release/<version>`, or a title starting with `chore(release)` — may edit
    CHANGELOG.md (it collects the fragments) and needs no `changes/<n>.md` of its own. The release job opens and
    lands it (`scripts/release.py`, lunate-lane#21); this is also the exception in both briefs."""
    return bool(RELEASE_BRANCH.match(branch or "")) or (title or "").strip().startswith(RELEASE_TITLE)
