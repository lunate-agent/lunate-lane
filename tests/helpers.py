"""Shared test fixtures: a config whose state lives in a temporary directory, and small builders."""

from __future__ import annotations

import dataclasses
import pathlib
import subprocess
import sys
import tempfile
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from scripts import common, github, harness  # noqa: E402

REQUIRED = frozenset({"ci-ok"})
GREEN = (("ci-ok", "COMPLETED", "SUCCESS"),)


class FakeIssues:
    """GitHub's issues and pull requests as `scripts.parked` sees them: labels, assignees, state, blocked-by.
    Installed by every TempState, so no test reaches GitHub through a park. `fail` names path fragments refused;
    `drop_assignee` makes GitHub accept an assignment and not keep it (as it does for a user without access)."""

    def __init__(self) -> None:
        self.issues: dict = {}
        self.labels_made: list = []
        self.pulls_of: dict = {}  # card -> {open pull request numbers}
        self.pr_card: dict = {}  # pull request -> its card
        self.blocked: dict = {}  # card -> {blocker numbers}
        self.fail: set = set()
        self.pulls: dict = {}  # pull request -> {"state", "auto_merge"} as GitHub's REST pulls endpoint has them
        self.disarmed: list = []
        self.drop_assignee = False
        self.calls: list = []
        self.comments: list = []  # (number, body): what `open_pr.comment` would have posted
        self.closed_by: dict = {}  # card -> merged pull request that closes it (the issue may still read open)

    def issue(self, number: int, **over) -> dict:
        n = int(number)
        if n not in self.issues:
            self.issues[n] = {"number": n, "id": 10_000 + n, "state": "open", "labels": set(), "assignees": set()}
        self.issues[n].update(over)
        return self.issues[n]

    def _shape(self, n: int) -> dict:
        i = self.issue(n)
        out = {"number": n, "id": i["id"], "state": i["state"], "labels": [{"name": x} for x in sorted(i["labels"])],
               "assignees": [{"login": x} for x in sorted(i["assignees"])]}
        if "pull_request" in i:
            out["pull_request"] = i["pull_request"]
        return out

    def call(self, token, method, path, payload=None):
        from scripts import open_pr
        self.calls.append((method, path, payload))
        if any(f in path for f in self.fail):
            raise open_pr.OpenPrError(f"GitHub refused {method} {path} (403): forbidden")
        parts = path.strip("/").split("/")  # repos/o/r/...
        rest = parts[3:]
        if method == "GET" and rest and rest[0].startswith("issues?"):  # the listing, by state and label
            import urllib.parse
            query = urllib.parse.parse_qs(rest[0].split("?", 1)[1])
            return [self._shape(n) for n, i in sorted(self.issues.items())
                    if i["state"] == query["state"][0] and query["labels"][0] in i["labels"]]
        if method == "GET" and len(rest) == 3 and rest[2].startswith("timeline"):
            return list(self.issue(int(rest[1])).get("events", []))
        if rest == ["labels"]:
            if payload["name"] in self.labels_made:
                raise open_pr.OpenPrError(f"GitHub refused POST {path} (422): already_exists")
            self.labels_made.append(payload["name"])
            return {}
        if rest[0] == "pulls" and method == "GET":
            n = int(rest[1])
            self.pulls.setdefault(n, {"state": "open", "auto_merge": None})  # an open pull request, not armed
            return {"number": n, "node_id": f"PR_{n}", **self.pulls[n]}
        n, tail = int(rest[1]), rest[2:]
        i = self.issue(n)
        if method == "GET" and not tail:
            return self._shape(n)
        if tail == ["labels"] and method == "POST":
            i["labels"] |= set(payload["labels"])
        elif tail[:1] == ["labels"] and method == "DELETE":
            import urllib.parse
            i["labels"].discard(urllib.parse.unquote(tail[1]))
        elif tail == ["assignees"] and method == "POST":
            if not self.drop_assignee:
                i["assignees"] |= set(payload["assignees"])
                i.setdefault("events", []).extend({"event": "assigned", "actor": {"login": "lunate-worker[bot]"},
                                                   "assignee": {"login": x}} for x in payload["assignees"])
        elif tail == ["assignees"] and method == "DELETE":
            i["assignees"] -= set(payload["assignees"])
        elif tail == ["dependencies", "blocked_by"] and method == "POST":
            blocker = next(k for k, v in self.issues.items() if v["id"] == payload["issue_id"])
            self.blocked.setdefault(n, set()).add(blocker)
        else:
            raise AssertionError(f"FakeIssues: unexpected {method} {path}")
        return {}

    def _disarm(self, number, node_id):
        if any(f in f"/pulls/{number}/auto-merge" for f in self.fail):
            from scripts import open_pr
            raise open_pr.OpenPrError(f"#{number}'s auto-merge still reads as on after turning it off")
        self.disarmed.append((number, node_id))
        self.pulls[int(number)]["auto_merge"] = None

    def get(self, path):
        return self.call("", "GET", "/" + path)

    def _closed_card(self, cfg, card: int) -> str | None:
        i = self.issues.get(int(card))
        if i and i["state"] != "open":
            return f"is {i['state'].upper()}"
        return f"is closed by #{self.closed_by[card]}, merged" if card in self.closed_by else None

    def install(self) -> list:
        from unittest import mock
        from scripts import open_pr, parked
        return [mock.patch.object(github, "closed_card", self._closed_card),
                mock.patch.object(parked, "_token", return_value="t"), mock.patch.object(parked, "_call", self.call),
                mock.patch.object(parked, "_get", self.get),
                mock.patch.object(parked, "_card_pulls", lambda cfg, card: set(self.pulls_of.get(card, ()))),
                mock.patch.object(parked, "_blockers", lambda cfg, card: tuple(sorted(
                    b for b in self.blocked.get(card, ()) if self.issue(b)["state"] == "open"))),
                mock.patch.object(parked, "_pr_card", lambda cfg, n: self.pr_card.get(n)),
                mock.patch.object(parked, "_disarm", self._disarm),
                # a park's comment: recorded, never posted (until 2026-11-14 every suite run posted two on #1 and #2)
                mock.patch.object(open_pr, "comment", lambda number, body: self.comments.append((number, body)))]


class TempState:
    """Point the lane's config at a temporary state directory for the duration of a test, with a FakeIssues
    standing in for GitHub wherever a park labels, assigns or links (`self.github`)."""

    def __init__(self, **over) -> None:
        self.root = pathlib.Path(tempfile.mkdtemp(prefix="lane-state-"))
        self.cfg = dataclasses.replace(common.load_config(), state=self.root / "state", checkout=self.root / "checkout",
                                       pins=self.root / "pins.json", app_config=self.root / "config" / "app.json",
                                       **over)
        self.saved = common._CONFIG
        common._CONFIG = self.cfg
        self.github = FakeIssues()
        # the feeder compares the lane's own checkout with origin each tick: never a real fetch in a test
        self._fakes = [*self.github.install(), mock.patch.object(common, "lane_behind", return_value=(0, "a" * 40, "a" * 40)),
                       # lane.py's check of its venv and the App keys: the state has no keys (test_lane checks it)
                       mock.patch("scripts.lane.environment_problems", return_value=[]),
                       # the feeder's check of the pinned .NET SDK (lunate-lane#118): never the host's install
                       mock.patch.object(harness, "sdk_missing", return_value=""),
                       # the opencode-go plan's meters (lunate-lane#119): all low, never a real request in a test
                       mock.patch("scripts.plan_meter.read", return_value=dict.fromkeys(("rolling", "weekly", "monthly"), 1.0))]
        for patch in self._fakes:
            patch.start()

    def close(self) -> None:
        import shutil

        common._CONFIG = self.saved
        for patch in reversed(self._fakes):
            patch.stop()
        shutil.rmtree(self.root, ignore_errors=True)


def card(number: int, *labels: str, created: str | None = None, blocked_by=(), blocking=(), sub_issues=(),
         title: str | None = None) -> github.Card:
    return github.Card(number=number, title=title or f"card {number}", labels=frozenset(labels),
                       created=created or f"2026-11-{number % 28 + 1:02d}T00:00:00Z",
                       blocked_by=tuple(blocked_by), blocking=tuple(blocking), sub_issues=tuple(sub_issues))


def pull(number: int, card_number: int | None = None, *, author: str = "lunate-worker", head: str = "h1",
         reviews=(), labels=(), checks=GREEN, **over) -> github.Pull:
    branch = f"wt/issue-{card_number}" if card_number is not None else f"feature/{number}"
    values = dict(number=number, author=author, branch=branch, head=head, reviews=tuple(reviews),
                  labels=frozenset(labels), checks=tuple(checks), title=f"pr {number}",
                  created="2026-11-12T00:00:00Z", files=(), mergeable="MERGEABLE",
                  review_decision="APPROVED")
    values.update(over)
    return github.Pull(**values)


def review(state: str, commit: str = "h1", author: str = "lunate-reviewer", body: str = "findings") -> github.Review:
    return github.Review(author=author, state=state, commit=commit, body=body)


def git(repo: pathlib.Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if done.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {done.stderr}")
    return done.stdout.strip()


def origin_and_clone(root: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    """A bare origin with one commit on main, and a clone of it — the shape of ~/dev/lunate."""
    seed, origin, clone = root / "seed", root / "origin.git", root / "checkout"
    seed.mkdir(parents=True)
    git(seed, "init", "-q", "-b", "main")
    git(seed, "config", "user.email", "lane@example.invalid")
    git(seed, "config", "user.name", "lane test")
    (seed / "README").write_text("seed\n")
    git(seed, "add", "README")
    git(seed, "commit", "-q", "-m", "seed")
    subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True)
    git(clone, "config", "user.email", "lane@example.invalid")
    git(clone, "config", "user.name", "lane test")
    return origin, clone
