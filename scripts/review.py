"""Cron job: review every worker pull request that is green and not yet reviewed at its head.

    .venv/bin/python scripts/review.py            # review everything due, one at a time
    .venv/bin/python scripts/review.py --dry-run  # say what is due and why the rest is skipped

The review runs on the reviewer model (which the config keeps different from the worker's), in a detached
worktree at the head, with the diff and the issue in its brief. It writes its review as Markdown and hands it in
by running `scripts/verdict.py` once, which writes the JSON verdict atomically and refuses a second one (logged
here); a verdict the command did not write is not used. The lane re-reads the
pull request and, only if it is still open at the same head, posts the verdict as a real GitHub review —
APPROVE or REQUEST_CHANGES — as the `lunate-reviewer` identity, then reads the review back and fails the run if
GitHub does not name `lunate-reviewer` as its author. A missing or malformed verdict posts nothing.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import shlex
import shutil
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from scripts import common, dispatch_card, github, harness, identity, plan_meter, verdict  # noqa: E402
from scripts.common import LaneError  # noqa: E402

JOB = "review"
EVENTS = verdict.EVENTS


class ReviewError(LaneError):
    """The review could not be run, or produced no usable verdict."""


def skip_reason(p: github.Pull, required: frozenset, running: dict, reviewer: str, others=(),
                rereview: bool = False, parked=frozenset()) -> str | None:
    """Why this pull request is not reviewed now, or None if it is due. `others` are the open pull requests (any
    author, with their files): one that is older, ready and not parked (`parked`: the parked cards) and touches
    the same OpenSpec capability holds this one back.
    A `rereview` (`lane.py rereview`) reviews a head the bot already reviewed; every other rule holds."""
    if p.state != "OPEN":
        return f"is {p.state.lower()}"
    if p.card is not None and p.card in parked:  # parked: it waits on a person, not on a review
        return f"its card #{p.card} is parked"
    if p.draft:
        return "is a draft"
    if p.waits_on:  # a slice started before its predecessor: reviewed once the predecessor has landed
        return github.waits_line(p.waits_on)
    if p.card in running:
        return f"its worker on #{p.card} is still running"
    if p.card is None:
        return "carries no card to review against"
    if p.mergeable == "CONFLICTING":
        return "conflicts with the base branch — it goes back to a worker first"
    checks = github.check_state(p, required)
    if checks != "green":
        return f"required checks are {checks}"
    if not rereview and github.reviewer_verdict(p, reviewer) is not None:
        return f"already reviewed at {p.head[:8]}"
    person = github.person_approved(p, reviewer)
    if person:  # the bot's review was dismissed and a person approved: reviewing again would overrule them
        return f"@{person} approved it at {p.head[:8]}"
    overlap = github.spec_overlap(p, [o for o in others if o.number != p.number], parked)
    if overlap:
        older, shared = overlap
        return f"older #{older} also changes the OpenSpec capability {', '.join(sorted(shared))} — it lands first"
    return None


FULL_REVIEW = ("src/", "tests/", "openspec/", ".github/")


def reviewer_model(cfg: common.Config, p: github.Pull) -> str:
    """The full model for anything touching code, tests, specs or CI; the light one for docs-only (#15). A file
    list that was not read, or is empty, gets the full model — never the lighter review by default."""
    if not p.files or any(path.startswith(FULL_REVIEW) for path in p.files):
        return cfg.reviewer_full
    return cfg.reviewer_light


def due(cfg: common.Config) -> list[github.Pull]:
    required = github.required_checks(cfg)
    running = harness.running_workers()
    parked = harness.parked_cards()  # a parked pull request holds no spec overlap back
    found = []
    pulls = github.open_pulls(cfg)
    for summary in pulls:
        if summary.author != cfg.worker_app:
            continue
        p = github.pull(cfg, summary.number)
        reason = skip_reason(p, required, running, cfg.reviewer_app, pulls, parked=parked)
        if reason:
            common.log(JOB, f"#{p.number} skipped — {reason}")
        else:
            found.append(p)
    return found


# A line of the review that puts acceptance check <n> on the maintainer: `4. **Not evidenced; maintainer step after
# merge**` or `- **Check 4:** maintainer step after merge — …` (#1035, card #1028). A check marked met is not one.
DEFERRAL = re.compile(r"^[ \t>*_`-]*(?:check[ \t]+)?(\d+)\b(?![.):]?[ \t*_`]*met\b)[.):]?[^\n]*?\bmaintainer[ -]steps?\b",
                      re.IGNORECASE | re.MULTILINE)
# A check the reviewer flags as needing a measured run (lunate-lane, after #1146): `MEASUREMENT: check 3 — run …`, at
# the start of a line. Never a reason for changes: the lane records it on an approval and the digest names it.
MEASUREMENT_LINE = re.compile(r"^[ \t>*_`-]*MEASUREMENT[*_`]*[ \t]*:[*_`]*[ \t]*(\S[^\n]*)$", re.MULTILINE)
CHECK_NUMBER = re.compile(r"\bcheck[ \t]+(\d+)\b", re.IGNORECASE)


def measurement_flags(body: str) -> list[tuple[int | None, str]]:
    """The review's MEASUREMENT lines: (the check's number, or None when it names none; the line's words)."""
    flags = []
    for what in MEASUREMENT_LINE.findall(body or ""):
        number = CHECK_NUMBER.search(what)
        flags.append((int(number.group(1)) if number else None, what.strip()))
    return flags


LIST_ITEM = re.compile(r"^[ ]{0,1}(?:[-*+]|\d+[.)])[ \t]+(?:\[[ xX]\][ \t]+)?(.*)")


def list_items(section: str) -> list[str]:
    """The top-level list items of a card section, in order, each with its continuation lines."""
    items: list[str] = []
    for line in section.splitlines():
        match = LIST_ITEM.match(line)
        if match:
            items.append(match.group(1))
        elif items and line.strip() and line.startswith((" ", "\t")):
            items[-1] += " " + line.strip()
    return items


def _plain(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[*_`]", "", text)).strip(" .;:").lower()


def deferred_acceptance(review_body: str, card_body: str) -> list[int]:
    """The acceptance checks the review leaves to the maintainer although the card does not (lunate-lane, after
    #1035: card #1028's benchmark comparison merged unmet, relabelled "maintainer step after merge"). Check <n> is
    the card's n-th `## Acceptance` item; it is the maintainer's only when the card itself lists that item under
    `## Maintainer steps`. A number past the acceptance items is one of the Maintainer steps when the card has any.
    A check the review flags with a MEASUREMENT line is none: a measured run is the maintainer's, whatever the card
    says (lunate-lane, after #1146)."""
    acceptance = list_items(card_section(card_body or "", "Acceptance"))
    steps = [_plain(s) for s in list_items(card_section(card_body or "", "Maintainer steps"))]
    measured = {n for n, _ in measurement_flags(review_body)}  # a measured run is the maintainer's (lunate-lane, #1146)
    held = []
    for n in sorted({int(m) for m in DEFERRAL.findall(review_body or "")} - measured):
        if 1 <= n <= len(acceptance):
            item = _plain(acceptance[n - 1])
            if not any(item and step and (item in step or step in item) for step in steps):
                held.append(n)
        elif not steps:
            held.append(n)
    return held


def deferral_note(held: list[int]) -> str:
    checks = ", ".join(f"check {n}" for n in held)
    return ("## Blocking (the lane)\n\n"
            f"- **{checks} not met.** An acceptance check is never a maintainer step on the worker's or the "
            "reviewer's say: only an item the card itself lists under \"## Maintainer steps\" is. Deliver it in "
            "this pull request. If no pull request can, say so in the report: a person decides whether the card "
            "moves it to its Maintainer steps.")


def read_verdict(path: pathlib.Path, card_body: str = "") -> tuple[str, str]:
    """(event, body) from the reviewer's verdict file. Anything else is a ReviewError — never an approval. A review
    that leaves an acceptance check to the maintainer which the card does not (`deferred_acceptance`) is a request
    for changes, with the lane's note on it, whatever the reviewer chose."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ReviewError(f"the reviewer wrote no verdict to {path}") from exc
    except (OSError, ValueError) as exc:
        raise ReviewError(f"the verdict {path} could not be read as JSON: {exc}") from exc
    if not isinstance(data, dict) or data.get("written_by") != verdict.WRITTEN_BY:
        raise ReviewError(f"the verdict {path} was not written by {verdict.WRITTEN_BY} — the reviewer wrote it by hand")
    if data.get("event") not in EVENTS:
        raise ReviewError(f"the verdict's event must be one of {', '.join(EVENTS)}")
    body = data.get("body")
    if not isinstance(body, str) or not body.strip():
        raise ReviewError("the verdict has no body")
    held = deferred_acceptance(body, card_body)
    if held:
        return "REQUEST_CHANGES", body.strip() + "\n\n" + deferral_note(held)
    if data["event"] == "APPROVE" and github.needs_person(body) is not None:
        return "REQUEST_CHANGES", body.strip()  # a check nobody can evidence is not an approval
    return data["event"], body.strip()


def post(cfg: common.Config, p: github.Pull, event: str, body: str, model: str) -> bool:
    """Post the review as the reviewer identity — only if the pull request is still open at the reviewed head."""
    now = github.pull(cfg, p.number)
    if now.state != "OPEN":
        common.log(JOB, f"#{p.number} is {now.state.lower()} now — the review is not posted")
        return False
    if now.head != p.head:
        common.log(JOB, f"#{p.number} moved to {now.head[:8]} during the review — not posted, the next run reviews it")
        return False
    try:
        token = identity.installation_token("reviewer")
    except identity.IdentityError as exc:
        raise ReviewError(f"the reviewer identity could not mint a token: {exc}") from exc
    footer = f"\n\n---\nReviewed at `{p.head[:9]}` on `{model}`."
    posted = common.rest(token, "POST", f"/repos/{cfg.slug}/pulls/{p.number}/reviews",
                         {"commit_id": p.head, "event": event, "body": body + footer})
    review_id = posted.get("id") if isinstance(posted, dict) else None
    if not review_id:
        raise ReviewError(f"#{p.number}: the review was sent but GitHub returned no id — its author is unchecked")
    back = common.rest(token, "GET", f"/repos/{cfg.slug}/pulls/{p.number}/reviews/{review_id}")
    author = github.login(back.get("user") if isinstance(back, dict) else None)
    if author != cfg.reviewer_app:
        raise ReviewError(f"#{p.number}: review {review_id} reads back as authored by {author or 'nobody'!r}, "
                          f"not {cfg.reviewer_app} — check app.json; a submitted review cannot be deleted, "
                          "dismiss it by hand")
    if event == "APPROVE":  # the approval that merges is the last one: its flags replace any an earlier one left
        harness.note_measurements(p.number, p.card, p.head, measurement_flags(body))
    return True


SUPERSEDED = "superseded by re-review under the calibrated brief"


def dismiss_standing(cfg: common.Config, number: int, head: str, token: str, message: str = SUPERSEDED) -> list[int]:
    """Dismiss the reviewer identity's approvals and requests for changes on `head`, as that identity, with
    `message`. Returns the dismissed review ids. A listing that may be cut off is refused."""
    reviews = common.rest(token, "GET", f"/repos/{cfg.slug}/pulls/{int(number)}/reviews?per_page=100")
    if not isinstance(reviews, list):
        raise ReviewError(f"#{number}'s reviews came back as something other than a list")
    if len(reviews) >= 100:
        raise ReviewError(f"#{number} has 100 or more reviews — refusing to dismiss on part of them")
    standing = [r["id"] for r in reviews if github.login(r.get("user")) == cfg.reviewer_app
                and r.get("commit_id") == head and r.get("state") in ("APPROVED", "CHANGES_REQUESTED")]
    for review_id in standing:
        common.rest(token, "PUT", f"/repos/{cfg.slug}/pulls/{int(number)}/reviews/{review_id}/dismissals",
                    {"message": message, "event": "DISMISS"})
    return standing


def rereview(cfg: common.Config, number: int, actor: str = "") -> tuple[str, str]:
    """Review a ready, green worker pull request again at its current head under the current brief, even if the bot
    reviewed that head already: run the session, then dismiss the bot's standing review on the head ("superseded
    by re-review under the calibrated brief") and post the new one. Returns (event, body), or ('SKIPPED', why).
    The caller holds the review job's lock."""
    required = github.required_checks(cfg)
    others = github.open_pulls(cfg)
    p = github.pull(cfg, number)
    if p.author != cfg.worker_app:
        return "SKIPPED", f"is not a {cfg.worker_app} pull request"
    reason = skip_reason(p, required, harness.running_workers(), cfg.reviewer_app, others, rereview=True,
                         parked=harness.parked_cards())
    if reason:
        common.log(JOB, f"#{p.number} not re-reviewed — {reason}")
        return "SKIPPED", reason
    event, body, model = run_review(cfg, p)
    now = github.pull(cfg, p.number)
    if now.state != "OPEN" or now.head != p.head:
        common.log(JOB, f"#{p.number} moved or closed during the re-review — nothing dismissed or posted")
        return "SKIPPED", "moved or closed during the re-review"
    try:
        token = identity.installation_token("reviewer")
    except identity.IdentityError as exc:
        raise ReviewError(f"the reviewer identity could not mint a token: {exc}") from exc
    dismissed = dismiss_standing(cfg, p.number, p.head, token)
    if not post(cfg, p, event, body, model):
        return "SKIPPED", "not posted"
    by = f" by {actor}" if actor else ""
    common.log(JOB, f"#{p.number} re-reviewed at {p.head[:8]} on {model}{by}: {event}"
                    + (f" (dismissed {', '.join(map(str, dismissed))})" if dismissed else ""))
    return event, body


# the system interpreter: the lane's own venv python links into a directory the reviewer's sandbox may not read
# (`scripts/verdict.py` needs only the standard library)
VERDICT_PYTHON = "/usr/bin/python3"


def card_decisions(body: str) -> str:
    """The entries of the card's Decisions section, verbatim, for the verdict section of the brief — where a finding
    is weighed against them — or '' when the card has none. The same entries routing reads (`github.decision_entries`,
    lunate-lane#104: #1145's `## Decision (maintainer)` paragraph was in neither). #809's 2026-11-14 entry kept #848's
    ADR renumbering in scope; the review had flagged it as a scope violation."""
    entries = github.decision_entries(body)
    if not entries:
        return ""
    return ("The card's Decisions, verbatim — binding over any finding that contradicts them:\n\n"
            + "\n".join(entries) + "\n")


def verdict_command(verdict_file: pathlib.Path, body_file: pathlib.Path) -> str:
    """The command the reviewer runs once to hand in its verdict (it adds `--event`): the system python and
    `scripts/verdict.py`, which only reads the body and writes inside the reviewer's scratch directory."""
    script = pathlib.Path(verdict.__file__).resolve()
    python = VERDICT_PYTHON if os.path.exists(VERDICT_PYTHON) else sys.executable
    return " ".join(shlex.quote(part) for part in (python, "-B", str(script), "--out", str(verdict_file),
                                                   "--body-file", str(body_file)))


def log_refused(number: int, refused: pathlib.Path) -> None:
    """Each second verdict the command refused during the session: an error in the log, the first verdict stands."""
    try:
        lines = refused.read_text(encoding="utf-8").splitlines() if refused.exists() else []
    except OSError as exc:
        common.log(JOB, f"#{number} FAILED — the refused-verdict record {refused} could not be read: {exc}")
        return
    for line in lines:
        try:
            attempt = json.loads(line)
        except ValueError:
            attempt = {"at": "?", "event": line[:40]}
        common.log(JOB, f"#{number} ERROR — the reviewer tried to write a second verdict ({attempt.get('event')}, "
                        f"{attempt.get('at')}): refused, the first verdict stands")


def run_review(cfg: common.Config, p: github.Pull) -> tuple[str, str, str]:
    """Run the reviewer session at the head and return its verdict and the model it ran on."""
    model = reviewer_model(cfg, p)
    repo, worktree = cfg.checkout, common.state_dir("reviews") / f"pr-{p.number}"
    scratch = common.state_dir("scratch", f"review-{p.number}")
    verdict_file, diff_file = scratch / "verdict.json", scratch / "diff.patch"
    body_file, refused = scratch / "review.md", verdict.refused_path(verdict_file)
    try:
        for old in (verdict_file, body_file, refused):
            old.unlink(missing_ok=True)
    except OSError as exc:
        raise ReviewError(f"the old verdict in {scratch} could not be removed: {exc}") from exc
    driver = os.getpid()
    with common.checkout_lock():  # fetch and worktree add write the shared .git
        common.git(repo, "fetch", "-q", "origin", p.head)
        if worktree.exists() or worktree.is_symlink():
            remove_review_worktree(cfg, p.number)
        harness.record_review(p.number, driver, worktree)  # so a SIGKILLed run's session and worktree get cleared
        common.git(repo, "worktree", "add", "--detach", str(worktree), p.head)
    try:
        try:
            diff_file.write_text(common.git(repo, "diff", "--no-textconv", "--no-ext-diff",
                                            f"origin/{cfg.base}...{p.head}"))
        except OSError as exc:
            raise ReviewError(f"the diff {diff_file} could not be written: {exc}") from exc
        issue = dispatch_card.card(repo, p.card)
        fragments = fragment_check(p, bool(common.git(repo, "ls-tree", "--name-only", f"origin/{cfg.base}", "--",
                                                      "changes")))
        others = github.open_pulls(cfg)
        churn = archive_churn(archive_commits(common.git(repo, *ARCHIVE_LOG_ARGS, f"origin/{cfg.base}..{p.head}",
                                                         "--", "openspec/changes/archive/")))
        report = github.worker_report(cfg, p.number) or "(the worker posted no session report on this pull request)"
        prompt = common.render("review-brief.md", PR=str(p.number), REPO=cfg.slug, TITLE=p.title, HEAD=p.head[:9],
                               WORKTREE=str(worktree), BASE=cfg.base, DIFF_FILE=str(diff_file),
                               FRAGMENT_CHECK=fragments, BODY_FILE=str(body_file),
                               VERDICT_CMD=verdict_command(verdict_file, body_file), CARD=str(p.card),
                               SPEC_NEIGHBOURS=spec_neighbours(p, others), ARCHIVE_CHURN=churn,
                               WORKER_REPORT=report,
                               SCOPE=scope_context(p, cfg.area_prefix, issue.get("body") or "", others),
                               DECISIONS=github.decisions_section(github.decisions_for(cfg, p.card)),
                               CARD_DECISIONS=card_decisions(issue.get("body") or ""),
                               BODY=(issue.get("body") or "").strip())
        log_path = common.state_dir("sessions") / f"review-{p.number}-{p.head[:8]}.jsonl"
        outcome = harness.run_session(cfg, model=model, worktree=worktree, prompt=prompt,
                                      scratch=scratch, log_path=log_path,
                                      on_start=lambda pgid, sid: harness.note_review_session(p.number, driver, pgid, sid))
        log_refused(p.number, refused)
        if outcome.stalled or outcome.rc != 0:
            if outcome.stalled:
                raise ReviewError(f"the review session did not finish cleanly ({harness.describe_rc(outcome.rc)}, "
                                  f"{outcome.stop_reason or 'stalled'})")
            crashed = (f" — the session's own process crashed (its PATH: {harness.session_path(cfg)}; a crash "
                       "report is in ~/Library/Logs/DiagnosticReports)") if (outcome.rc or 0) < 0 else ""
            raise ReviewError(f"the review session did not finish cleanly ({harness.describe_rc(outcome.rc)}){crashed}")
        return (*read_verdict(verdict_file, issue.get("body") or ""), model)
    finally:
        try:
            remove_review_worktree(cfg, p.number)
        except harness.ProcessesError as exc:  # kept with its record: the reaper tries it again on a later tick
            common.log(JOB, f"#{p.number}: the review worktree is kept — {exc}")
        else:
            harness.clear_review(p.number, driver)


RELEASE_CHECK = ("this is a release pull request (a `release/<version>` branch or a `chore(release)` title): it may "
                 "edit `CHANGELOG.md` and needs no `changes/<n>.md` fragment. Check that the CHANGELOG entries match "
                 "the fragments it collects. It has no fragment of its own, so anything this review needs to verify — a callout, "
                 "a triage, a Decision reference — must be in its OpenSpec proposal "
                 "(`openspec/changes/**/proposal.md`): check it there.")


# lunate-lane#108: the 0.10.0 changelog assembled 564 lines, much of it triage and rework history for the reviewer.
# lunate-lane#121: lunate#1225, #1227 and #1229 were each sent back only for using `### Development`
RELEASE_NOTES = ("The fragment ships word for word as release notes: every bullet says what changed for someone using "
                 "Lunate, in 1–3 sentences, under `### Added`, `### Changed` or `### Fixed` — or, for an eval, CI or "
                 "dev-tooling change, what changed for someone working on Lunate, under `### Development`. "
                 "`### Development` is a valid heading: **never request changes because a fragment uses it**; if "
                 "another heading would fit better, say so under **Non-blocking**. A bullet for a change that breaks a "
                 "public type, a setting or an extension API must start with `Breaking:`; a missing prefix there is "
                 "**blocking**. A bullet that addresses the "
                 "reviewer, describes the process (a triage, the rework, a response to a review, CI history) or "
                 "claims an acceptance check's status (met, not met, a measurement still open) is **blocking**: "
                 "quote it, and say it belongs in the worker's report. A long fragment is fine only when every line "
                 "of it is such a change.")


def fragment_check(p: github.Pull, fragments: bool) -> str:
    """The changelog rule for the review brief: a release pull request is the one that may edit CHANGELOG.md."""
    if github.is_release(p.branch, p.title):
        return RELEASE_CHECK
    if fragments:
        return ("never edit `CHANGELOG.md`; the PR must add `changes/" + str(p.number) + ".md`. " + RELEASE_NOTES)
    return "the `changes/` convention is not on main yet; `CHANGELOG.md` must not be edited."


def spec_neighbours(p: github.Pull, others) -> str:
    """The other open pull requests that change one of `p`'s OpenSpec capabilities, for the review brief."""
    mine = p.capabilities
    if not mine:
        return "This pull request changes no OpenSpec capability."
    lines = [f"This pull request changes: {', '.join(sorted(mine))}."]
    for other in sorted(others, key=lambda o: o.number):
        shared = mine & other.capabilities
        if other.number != p.number and shared:
            paths = [f for f in other.files or () if github.capabilities([f]) & shared]
            lines.append(f"- #{other.number} \"{other.title}\" also changes {', '.join(sorted(shared))}: "
                         + ", ".join(f"`{f}`" for f in paths[:20]) + (" …" if len(paths) > 20 else ""))
    if len(lines) == 1:
        lines.append("No other open pull request changes these capabilities.")
    return "\n".join(lines)


# openspec/changes/archive/<YYYY-MM-DD>-<change>/proposal.md, the file every archive of a change adds
ARCHIVED_PROPOSAL = re.compile(r"^openspec/changes/archive/\d{4}-\d{2}-\d{2}-([^/]+)/proposal\.md$")
ARCHIVE_LOG_ARGS = ("log", "--no-renames", "--name-status", "--format=%x00%h")


def archive_commits(log: str) -> list[tuple[str, list[tuple[str, str]]]]:
    """`git log` output in `ARCHIVE_LOG_ARGS`' format, as (short sha, [(status, path)]) per commit, newest first."""
    commits = []
    for chunk in log.split("\0")[1:]:
        lines = [line for line in chunk.splitlines() if line.strip()]
        if not lines:
            continue
        files = [tuple(line.split("\t", 1)) for line in lines[1:] if "\t" in line]
        commits.append((lines[0].strip(), [(status.strip(), path.strip()) for status, path in files]))
    return commits


def archive_churn(commits) -> str:
    """A note for the review brief when the pull request archives the same OpenSpec change in more than one commit
    (lunate-lane#123: #1175 and #1206 reverted and re-archived every rework round, ~96 files a round), or ''.
    `commits` is `archive_commits`' list; a commit that adds the change's archived `proposal.md` is an archive of
    it, whatever its date prefix."""
    archives: dict[str, list[str]] = {}
    for sha, files in reversed(list(commits)):  # oldest first
        for status, path in files:
            match = ARCHIVED_PROPOSAL.match(path)
            if status.startswith("A") and match and sha not in archives.setdefault(match.group(1), []):
                archives[match.group(1)].append(sha)
    churned = {change: shas for change, shas in archives.items() if len(shas) > 1}
    if not churned:
        return ""
    lines = ["", "**Archive churn**: this pull request archives the same OpenSpec change more than once. A change is "
             "archived once and an archive is never reverted. Note it under **Non-blocking** as an OpenSpec lifecycle "
             "note; on its own it is not blocking."]
    for change in sorted(churned):
        lines.append(f"- `{change}`: archived in " + ", ".join(f"`{sha}`" for sha in churned[change]))
    return "\n".join(lines) + "\n"


PROCESS_LABELS = ("area/process", "kind/process")
SCOPE_SECTIONS = ("Scope", "Acceptance")


def card_section(body: str, name: str) -> str:
    """The text under the card's `## <name>` heading, up to the next `##` heading; empty when it has none."""
    lines, out, inside = body.splitlines(), [], False
    for line in lines:
        if line.startswith("## "):
            if inside:
                break
            inside = line[3:].strip().lower() == name.lower()
            continue
        if inside:
            out.append(line)
    return "\n".join(out).strip()


def scope_context(p: github.Pull, area_prefix: str, body: str = "", others=()) -> str:
    """For the brief's scope check: the card's own Scope and Acceptance sections, which are its scope; its `area/*`
    label, which only schedules it (#992: an `area/tui` card whose Scope names Lunate.Coding and Lunate.Contracts
    work was flagged for reaching outside `area/tui`); and the other open pull requests' cards, whose work is out of
    scope here. Their files are not listed: overlap is never blocking (a merge conflict goes back to a worker)."""
    out = []
    for name in SCOPE_SECTIONS:
        text = card_section(body, name)
        if text:
            out.append(f"The card's **{name}** section:\n\n" + "\n".join(f"> {line}" if line else ">"
                                                                         for line in text.splitlines()))
    if not out:
        out.append("The card has no Scope or Acceptance section: its scope is what its own text asks.")
    areas = sorted(label for label in p.labels if label.startswith(area_prefix))
    if areas:
        out.append(f"Its area label ({', '.join(f'`{a}`' for a in areas)}) schedules the card; it does not fence "
                   "its scope.")
    if any(label in PROCESS_LABELS for label in p.labels):
        out.append("This is a process card: repo-wide tooling and formatter output are in scope.")
    cards = sorted({(o.card, o.number, o.title) for o in others
                    if o.number != p.number and o.card is not None and o.card != p.card})
    if cards:
        out.append("Other open pull requests' cards (their work is out of scope here): "
                   + "; ".join(f"card #{card} (#{number}, {title})" for card, number, title in cards) + ".")
    return "\n\n".join(out)


def remove_review_worktree(cfg: common.Config, pr: int) -> None:
    """Remove the review worktree of `pr`, and prune its registration. The path is derived from the number and
    resolved; a symlink or anything outside <state>/reviews is refused.

    No --force (review of #17, item 4): a clean worktree goes through `git worktree remove`. One the reviewer's
    build left untracked files in is deleted as a directory instead — it is detached at a head that is already on
    GitHub and holds nothing the lane keeps.
    """
    with common.checkout_lock():
        _remove_review_worktree(cfg, pr)


def _remove_review_worktree(cfg: common.Config, pr: int) -> None:
    worktree = common.inside_state(common.state_dir("reviews") / f"pr-{int(pr)}", "reviews")
    if worktree.is_dir() and not worktree.is_symlink():
        for stopped in harness.stop_processes_in(worktree):
            common.log("review", f"stopped {stopped}, left working in the review worktree {worktree}")
    if (worktree / ".git").exists():
        try:
            common.git(cfg.checkout, "worktree", "remove", str(worktree))
        except common.GitError:
            pass  # untracked build output: removed as a directory below
    if worktree.exists():
        try:
            shutil.rmtree(worktree)
        except OSError as exc:
            raise common.StateError(f"the review worktree {worktree} could not be removed: {exc}") from exc
    common.git(cfg.checkout, "worktree", "prune")


def reap(cfg: common.Config, job: str) -> None:
    for pr in harness.reap_reviews(lambda number: remove_review_worktree(cfg, number)):
        common.log(job, f"cleared the review of #{pr} that a dead run left behind (session and worktree)")


def tick(dry_run: bool = False) -> None:
    cfg = common.config()
    failed: list = []
    kept: harness.ProcessesError | None = None
    if not dry_run:
        try:
            reap(cfg, JOB)
        except harness.ProcessesError as exc:  # that review's worktree is kept; the due reviews still run
            common.log(JOB, f"FAILED reaping dead reviews — {exc}")
            kept = exc
    pulls = due(cfg)
    if not pulls:
        common.log(JOB, "nothing due for review")
    for p in pulls:
        # each review is a session on the opencode-go plan, and one can run long: the meters are read before each
        # (lunate-lane#119); a hold is reported once by the gate, and the rest wait for the next tick
        if not plan_meter.gate(cfg, JOB, dry_run):
            break
        if dry_run:
            common.log(JOB, f"#{p.number} would be reviewed at {p.head[:8]} on {reviewer_model(cfg, p)}")
            continue
        try:
            event, body, model = run_review(cfg, p)
            if post(cfg, p, event, body, model):
                common.log(JOB, f"#{p.number} reviewed at {p.head[:8]} on {model}: {event}")
        except LaneError as exc:
            common.log(JOB, f"#{p.number} FAILED — {exc}")
            failed.append(p.number)
    if failed:
        raise LaneError("no review was posted for " + ", ".join(f"#{n}" for n in failed)
                        + (f"; and {kept}" if kept else ""))
    if kept is not None:
        raise kept


def main() -> int:
    dry_run = "--dry-run" in sys.argv[1:]
    harness.exit_on_signals()  # a killed run still kills its session and removes its worktree
    return common.run_job(JOB, lambda: tick(dry_run))


if __name__ == "__main__":
    raise SystemExit(main())
