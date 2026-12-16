"""What every lane script shares: the config, named errors, gh/git/HTTP calls that raise, logs and locks.

Rule one lives here. Every read goes through `run`, `gh_json`, `graphql`, `git` or `rest`, and each of them
either returns what it read or raises a named `LaneError`. None of them turns a failure into an empty value.
"""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import json
import os
import pathlib
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Iterator

ROOT = pathlib.Path(__file__).resolve().parents[1]
CONFIG_PATH = pathlib.Path(os.environ.get("LANE_CONFIG") or ROOT / "lane.json")
API = "https://api.github.com"


class LaneError(RuntimeError):
    """A named failure. It stops the decision it happened in. Never carries a token."""


class ConfigError(LaneError):
    """The config file is missing, unreadable or inconsistent."""


class GhError(LaneError):
    """A gh call failed, timed out or answered something unparseable."""


class GitError(LaneError):
    """A git call failed or timed out."""


class ApiError(LaneError):
    """A direct GitHub REST call (with an App token) was refused or unreachable."""


class StateError(LaneError):
    """A runtime state file under the state directory could not be read or written."""


class LockBusy(LaneError):
    """Another run of the same job holds its lock."""


@dataclasses.dataclass(frozen=True)
class Config:
    slug: str
    milestone: str
    base: str
    wip_limit: int
    worker_app: str
    reviewer_app: str
    worker_model: str
    reviewer_full: str  # any pull request touching code, tests, specs or CI (#15)
    reviewer_light: str  # docs-only pull requests
    bug_label: str
    area_prefix: str
    decision_label: str  # an issue that asks a maintainer to decide: never started, listed in the digest
    umbrella_label: str  # an issue that only groups other cards: never started or reworked, listed in the digest
    aggregate_check: str  # the required check that rolls up the CI jobs (`ci-ok`)
    aggregate_step: str  # its step that fails when an aggregated job did not succeed
    ci_workflow: str  # the workflow that runs on pull requests and reports the aggregate check (`CI`)
    ready_job: str  # its job that is skipped on a draft and runs on a ready pull request (`plan`)
    parked_label: str  # on a parked card and its open pull request (`lane/parked`)
    parked_assignee: str  # who a parked card and its pull request are assigned to
    harness: dict
    plan_usage_url: str  # the opencode-go plan's meters, read before any session starts (lunate-lane#119)
    plan_limit: float  # percent at which any meter holds every new session
    plan_reserve: float  # percent of the monthly pool kept for the maintainer: monthly holds at 100 - this
    checkout: pathlib.Path
    state: pathlib.Path
    app_config: pathlib.Path
    pins: pathlib.Path

    @property
    def owner(self) -> str:
        return self.slug.split("/")[0]

    @property
    def name(self) -> str:
        return self.slug.split("/")[1]


def _need(data: dict, *keys: str) -> Any:
    value: Any = data
    for key in keys:
        if not isinstance(value, dict) or key not in value:
            raise ConfigError(f"the config has no {'.'.join(keys)}")
        value = value[key]
    return value


def load_config(path: pathlib.Path | None = None) -> Config:
    """The lane's one config file, validated. A missing key is a named failure, never a default."""
    path = path or CONFIG_PATH
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"the config {path} could not be read: {exc}") from exc
    expand = lambda *keys: pathlib.Path(str(_need(data, *keys))).expanduser()  # noqa: E731
    cfg = Config(
        slug=str(_need(data, "repo")), milestone=str(_need(data, "milestone")), base=str(_need(data, "base")),
        wip_limit=int(_need(data, "wip_limit")),
        worker_app=str(_need(data, "apps", "worker")), reviewer_app=str(_need(data, "apps", "reviewer")),
        worker_model=str(_need(data, "models", "worker")),
        reviewer_full=str(_need(data, "models", "reviewer", "full")),
        reviewer_light=str(_need(data, "models", "reviewer", "light")),
        bug_label=str(_need(data, "labels", "bug")), area_prefix=str(_need(data, "labels", "area_prefix")),
        decision_label=str(_need(data, "labels", "decision")),
        umbrella_label=str(_need(data, "labels", "umbrella")),
        aggregate_check=str(_need(data, "checks", "aggregate")),
        aggregate_step=str(_need(data, "checks", "aggregate_step")),
        ci_workflow=str(_need(data, "checks", "workflow")),
        ready_job=str(_need(data, "checks", "ready_job")),
        parked_label=str(_need(data, "parked", "label")), parked_assignee=str(_need(data, "parked", "assignee")),
        harness=dict(_need(data, "harness")),
        plan_usage_url=str(_need(data, "plan", "usage_url")),
        plan_limit=float(_need(data, "plan", "limit_percent")),
        plan_reserve=float(_need(data, "plan", "reserve_percent")),
        checkout=expand("paths", "checkout"), state=expand("paths", "state"),
        app_config=expand("paths", "app_config"), pins=expand("paths", "pins"),
    )
    if cfg.slug.count("/") != 1:
        raise ConfigError(f"repo must be owner/name, not {cfg.slug!r}")
    if cfg.wip_limit < 1:
        raise ConfigError("wip_limit must be at least 1")
    for kind, model in (("full", cfg.reviewer_full), ("light", cfg.reviewer_light)):
        if model == cfg.worker_model:
            raise ConfigError(f"the {kind} reviewer model must differ from the worker model ({model})")
    if not 0 < cfg.plan_limit <= 100:
        raise ConfigError(f"plan.limit_percent must be over 0 and at most 100, not {cfg.plan_limit:g}")
    if not 0 <= cfg.plan_reserve < 100:
        raise ConfigError(f"plan.reserve_percent must be at least 0 and under 100, not {cfg.plan_reserve:g}")
    if not cfg.plan_usage_url.startswith("https://"):
        raise ConfigError("plan.usage_url must be an https:// URL")
    for key in ("binary", "credential_file", "credential_key", "credential_env", "session_timeout", "stall_idle"):
        _need(data, "harness", key)
    return cfg


_CONFIG: Config | None = None


def config() -> Config:
    global _CONFIG
    if _CONFIG is None:
        _CONFIG = with_milestone(load_config())
    return _CONFIG


def _milestone_path(cfg: Config) -> pathlib.Path:
    return cfg.state / "milestone.json"


def with_milestone(cfg: Config) -> Config:
    """The feeder's milestone: `<state>/milestone.json` once a release has moved it on (lunate-lane#21), else the
    one in lane.json. Unreadable is a named failure, never the old milestone."""
    path = _milestone_path(cfg)
    if not path.exists():
        return cfg
    try:
        title = str(json.loads(path.read_text(encoding="utf-8"))["milestone"]).strip()
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ConfigError(f"the milestone record {path} could not be read: {exc}") from exc
    if not title:
        raise ConfigError(f"the milestone record {path} names no milestone")
    return dataclasses.replace(cfg, milestone=title)


def set_milestone(title: str) -> None:
    """Point the feeder at `title` from the next read of the config on: written to lane state, not lane.json, so a
    release needs no lane pull request."""
    global _CONFIG
    cfg = config()
    path = _milestone_path(cfg)
    tmp = path.with_suffix(".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps({"milestone": title, "set": time.time()}), encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        raise StateError(f"the milestone record {path} could not be written: {exc}") from exc
    _CONFIG = dataclasses.replace(cfg, milestone=title)


def run(argv: list[str], *, error: type[LaneError] = LaneError, cwd: pathlib.Path | None = None,
        timeout: int = 120, env: dict | None = None, stdin: str | None = None) -> str:
    """Run a command and return its stdout, or raise `error` naming what failed."""
    what = " ".join(argv[:3])
    try:
        done = subprocess.run(argv, capture_output=True, text=True, cwd=str(cwd) if cwd else None,
                              timeout=timeout, env=env, input=stdin)
    except OSError as exc:
        raise error(f"{argv[0]} could not be run ({exc.__class__.__name__}: {exc})") from exc
    except subprocess.SubprocessError as exc:
        raise error(f"{what} did not finish ({exc.__class__.__name__})") from exc
    if done.returncode != 0:
        tail = ((done.stderr or "") + (done.stdout or "")).strip()[:300]
        raise error(f"{what} failed ({done.returncode}): {tail or 'no output'}")
    return done.stdout or ""


def gh(*args: str, timeout: int = 120) -> str:
    return run(["gh", *args], error=GhError, timeout=timeout)


def gh_json(*args: str, timeout: int = 120) -> Any:
    raw = gh(*args, timeout=timeout)
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise GhError(f"gh {' '.join(args[:2])} answered something that is not JSON: {exc}") from exc


def graphql(query: str, **variables: Any) -> dict:
    """A GraphQL read through gh. Strings go as -f, everything else as -F; errors in the answer raise."""
    args = ["api", "graphql", "-f", f"query={query}"]
    for key, value in variables.items():
        args += ["-f" if isinstance(value, str) else "-F", f"{key}={value}"]
    payload = gh_json(*args)
    if not isinstance(payload, dict) or payload.get("errors") or not isinstance(payload.get("data"), dict):
        raise GhError(f"the GraphQL read failed: {str(payload.get('errors') if isinstance(payload, dict) else payload)[:200]}")
    return payload["data"]


# Every git the lane runs (review of #17, item 3): a session can write a worktree's files, so nothing git would
# execute on the lane's behalf may come from config — no fsmonitor, no hooks, no credential helper — and neither
# system nor global config (a filter or merge driver there plus a .gitattributes in the branch would run
# unsandboxed). The product repository is public: fetching needs no credential.
SAFE_GIT = ("-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-c", "credential.helper=")


def empty_gitconfig() -> pathlib.Path:
    """`<state>/git/empty.gitconfig`: the lane's global git config, kept empty. Sessions cannot write the state
    directory; the lane truncates the file if anything ever appears in it."""
    path = state_dir("git") / "empty.gitconfig"
    try:
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise StateError(f"{path} is not a plain file — refusing to use it as git's global config")
        if not path.exists() or path.stat().st_size:
            path.write_text("")
    except OSError as exc:
        raise StateError(f"the lane's empty git config {path} could not be prepared: {exc}") from exc
    return path


def git_env(extra: dict | None = None) -> dict:
    """The environment for the lane's own git: no inherited GIT_*/GH_* settings, no system config, and a global
    config that is an empty lane-owned file."""
    env = {key: value for key, value in os.environ.items() if not key.startswith(("GIT_", "GH_", "GITHUB_"))}
    env.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": str(empty_gitconfig()), "GIT_TERMINAL_PROMPT": "0",
                "GIT_OPTIONAL_LOCKS": "0"})  # a read (status) never refreshes and writes an index
    env.update(extra or {})
    return env


def checkout_git(cfg: Config) -> pathlib.Path:
    """The checkout's own `.git` directory, resolved. A `.git` that is a file or a symlink is refused: the lane
    never takes a repository's location from a pointer file."""
    path = cfg.checkout / ".git"
    if path.is_symlink() or not path.is_dir():
        raise GitError(f"{path} is not a plain directory — refusing to read where the repository is from it")
    return path.resolve()


def worktree_admin(cfg: Config, worktree: pathlib.Path) -> pathlib.Path:
    """`<checkout>/.git/worktrees/<name>` for a lane worktree, computed by the lane — never read from the
    worktree's `.git` pointer file — and checked against the admin directory's own `gitdir` record."""
    admin = checkout_git(cfg) / "worktrees" / worktree.name
    try:
        recorded = (admin / "gitdir").read_text().strip()
    except OSError as exc:
        raise GitError(f"{worktree} is not a registered worktree of {cfg.checkout} ({exc.__class__.__name__})") from exc
    if os.path.realpath(recorded) != os.path.realpath(worktree / ".git"):
        raise GitError(f"{admin} belongs to {recorded}, not {worktree} — refusing to use it")
    # git follows <admin>/commondir even with GIT_COMMON_DIR set and --git-dir given, so it is checked too
    try:
        common = (admin / "commondir").read_text().strip()
    except OSError as exc:
        raise GitError(f"{admin}/commondir could not be read ({exc.__class__.__name__})") from exc
    if pathlib.Path(os.path.realpath(admin / common)) != checkout_git(cfg):
        raise GitError(f"{admin}/commondir points at {common}, not {checkout_git(cfg)} — refusing to use it")
    return admin


def wt_git(cfg: Config, worktree: pathlib.Path, *args: str, timeout: int = 300) -> str:
    """git in a lane worktree with --git-dir and --work-tree computed by the lane and GIT_COMMON_DIR pinned, so a
    rewritten `.git` pointer or `commondir` file cannot point it elsewhere (review of #17, round two)."""
    admin = worktree_admin(cfg, worktree)
    argv = ["git", *SAFE_GIT, f"--git-dir={admin}", f"--work-tree={worktree}", *args]
    return run(argv, error=GitError, timeout=timeout, cwd=worktree,
               env=git_env({"GIT_COMMON_DIR": str(checkout_git(cfg))})).strip()


def git_argv(repo: pathlib.Path, *args: str) -> list:
    return ["git", *SAFE_GIT, "-C", str(repo), *args]


def git(repo: pathlib.Path, *args: str, timeout: int = 300, env: dict | None = None) -> str:
    return run(git_argv(repo, *args), error=GitError, timeout=timeout, env=git_env(env)).strip()


def keep_loose_refs(repo: pathlib.Path) -> None:
    """`gc.packRefs=false` on a checkout the lane cuts branch worktrees from (lunate-lane#111): an automatic gc that
    packs refs removes a folder it empties — `refs/heads/wt/` on 2026-12-13 — and a sandboxed session may write its
    own ref but not recreate that folder (`harness.ensure_ref_dirs` makes it before every session as well). Set only
    when it is not already false, since it writes `.git/config`: call it under `checkout_lock`."""
    current = git(repo, "config", "--get", "--default", "", "gc.packRefs")
    if current.lower() != "false":
        git(repo, "config", "gc.packRefs", "false")


LANE_BASE = "main"  # the lane's own repository's branch, not the card repository's `base`


def lane_behind(root: pathlib.Path = ROOT, base: str = LANE_BASE) -> tuple[int, str, str]:
    """(commits behind, HEAD, origin/<base>) for the checkout this code runs from — the one cron runs. Fetched
    now, never pulled: #77 merged on 2026-11-25 and #789 parked on its exact case on 2026-11-28, because nothing
    had pulled it. Raises GitError when the fetch or a read fails."""
    git(root, "fetch", "-q", "origin", base, timeout=60)
    head = git(root, "rev-parse", "HEAD")
    origin = git(root, "rev-parse", f"origin/{base}")
    return int(git(root, "rev-list", "--count", f"HEAD..origin/{base}") or 0), head, origin


def inside_state(path: pathlib.Path, under: str = "") -> pathlib.Path:
    """`path`, resolved, if it lies strictly inside the state directory (or its `under` folder): no `..` in it, not
    itself a symlink. Anything else — a forged record, a symlink a session planted — is a StateError, never a path
    to delete (review of #17, item 3)."""
    root = (config().state / under).resolve() if under else config().state.resolve()
    given = pathlib.Path(path)
    if ".." in given.parts or given.is_symlink():
        raise StateError(f"{path} has a '..' or is a symlink — refusing to touch it")
    resolved = given.resolve()
    if resolved == root or root not in resolved.parents:
        raise StateError(f"{path} resolves to {resolved}, outside {root} — refusing to touch it")
    return resolved


def rest(token: str, method: str, path: str, payload: dict | None = None) -> Any:
    """A GitHub REST call with an App token. The token is in a header only, never in a message."""
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(f"{API}{path}", data=data, method=method, headers={
        "Authorization": f"token {token}", "Accept": "application/vnd.github+json", "User-Agent": "lunate-lane"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:200].replace(token, "[REDACTED]")
        raise ApiError(f"GitHub refused {method} {path} ({exc.code}): {detail}") from exc
    except Exception as exc:
        raise ApiError(f"GitHub could not be reached for {method} {path} ({exc.__class__.__name__})") from exc


def render(template: str, **values: str) -> str:
    """Fill `{{KEY}}` placeholders in templates/<template> in one pass, so inserted text is never re-read."""
    path = ROOT / "templates" / template
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"the template {path} could not be read: {exc}") from exc

    def fill(match: "re.Match[str]") -> str:
        if match.group(1) not in values:
            raise ConfigError(f"the template {template} needs {match.group(1)}, which was not given")
        return str(values[match.group(1)])

    return re.sub(r"\{\{([A-Z_]+)\}\}", fill, text)


def state_dir(*parts: str) -> pathlib.Path:
    path = config().state.joinpath(*parts)
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise StateError(f"the state directory {path} could not be created: {exc}") from exc
    return path


def log(job: str, message: str) -> None:
    """One timestamped line to the job's log under the state directory, and to stdout for cron."""
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {job}: {message}"
    print(line, flush=True)
    path = state_dir("logs") / f"{job}.log"
    try:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError as exc:
        raise StateError(f"the log {path} could not be written: {exc}") from exc


@contextlib.contextmanager
def job_lock(job: str) -> Iterator[None]:
    """An exclusive, non-blocking flock per job. Released by the kernel even if the process dies."""
    path = state_dir("locks") / f"{job}.lock"
    try:
        handle = path.open("a")
    except OSError as exc:
        raise StateError(f"the lock {path} could not be opened: {exc}") from exc
    with handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise LockBusy(f"another {job} run holds {path}") from exc
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


_CHECKOUT_LOCK = threading.local()
CHECKOUT_LOCK_WAIT = 600


@contextlib.contextmanager
def checkout_lock(timeout: float | None = None) -> Iterator[None]:
    """One writer at a time for the shared `<checkout>/.git`: every driver git that writes it — fetch, worktree
    add/remove/prune, branch create/delete — runs under `<state>/locks/checkout.lock`. Concurrent `worktree add`s
    raced for `.git/config.lock` on the first live tick and one card lost its launch. Blocks (a kernel flock,
    released if the holder dies) up to CHECKOUT_LOCK_WAIT seconds, then a named StateError. Re-entrant within a
    thread, so a locked step can call another."""
    if getattr(_CHECKOUT_LOCK, "depth", 0):
        _CHECKOUT_LOCK.depth += 1
        try:
            yield
        finally:
            _CHECKOUT_LOCK.depth -= 1
        return
    path = state_dir("locks") / "checkout.lock"
    try:
        handle = path.open("a")
    except OSError as exc:
        raise StateError(f"the checkout lock {path} could not be opened: {exc}") from exc
    with handle:
        deadline = time.monotonic() + (CHECKOUT_LOCK_WAIT if timeout is None else timeout)
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise StateError(f"the checkout lock {path} stayed held for {timeout or CHECKOUT_LOCK_WAIT}s") \
                        from None
                time.sleep(0.1)
        _CHECKOUT_LOCK.depth = 1
        try:
            yield
        finally:
            _CHECKOUT_LOCK.depth = 0
            fcntl.flock(handle, fcntl.LOCK_UN)


def run_job(job: str, body: Callable[[], None]) -> int:
    """A cron entry point: take the job's lock, run, and turn a named failure into a logged non-zero exit."""
    try:
        with job_lock(job):
            body()
    except LockBusy as exc:
        _last_word(job, f"skipped — {exc}")
        return 0
    except LaneError as exc:
        _last_word(job, f"FAILED — {exc}")
        return 1
    return 0


def _last_word(job: str, message: str) -> None:
    """Log the job's outcome; if even the log cannot be written, say both on stderr rather than a traceback."""
    try:
        log(job, message)
    except LaneError as exc:
        print(f"{job}: {message} (and the log could not be written: {exc})", file=sys.stderr, flush=True)
