"""Run one headless Pi session, and know which worker sessions are running.

Vendored from the old lane's `worker_harness.py` (the Pi adapter, its minimal environment and the leaked
tool-markup check) and `lunate-claims.py` (a pid file per running worker), cut down to what this lane uses.

A session gets a minimal environment: PATH (with `~/.dotnet` first, always), a HOME of its own
under its scratch directory (seeded with only what Pi needs), a private TMPDIR, and the model credential. It is
handed no GitHub credential: `gh` points at an empty config directory and git's credential helpers are blanked,
so the lane, not the session, pushes and opens pull requests as the worker identity.

Every session — worker and reviewer — runs under `sandbox-exec` (#10): its profile denies reading or writing the
lane's credentials (`~/.config/lunate-lane`), the old lane's (`~/.hermes`), `~/.ssh`, `~/.config/gh` and
`~/Library/Keychains`, and denies process-info calls on other processes. It is the v1 boundary; the session still
runs as the lane's macOS user (README, "Known limitations").
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import pathlib
import re
import shutil
import signal
import stat
import subprocess
import threading
import time
from typing import Callable

from scripts import common, secret_scan
from scripts.common import LaneError, StateError

# every session's PATH, whoever started the lane (`harness.path` in lane.json overrides it): never the caller's own.
# #59: `lane.py rereview` run by an orchestrator whose PATH put a bundled node v22 first gave Pi's
# `#!/usr/bin/env node` that node, which dies by SIGSEGV setting `process.title` under the session sandbox; cron's
# PATH resolves Homebrew's node, which does not
DEFAULT_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
TOOL_MARKUP = ("</arg_value>", "</arg_key>", "<arg_value>", "<arg_key>")
# What Pi needs from the real home, copied into the session's own. Not auth.json: the credential is in the env.
HOME_SEED = (".pi/agent/settings.json", ".pi/agent/models-store.json", ".pi/agent/bin/fd")
# Under the real home: what a session may neither read nor write.
SANDBOX_DENY = (".config/lunate-lane", ".hermes", ".ssh", ".config/gh", "Library/Keychains")
SANDBOX_EXEC = "/usr/bin/sandbox-exec"
# Tools that schedule or start work outside the session (review of #17, round two, item 3). Exec is denied, and so
# is reading them, so a session cannot copy one into its scratch and run the copy.
NO_EXEC = ("/bin/launchctl", "/usr/bin/crontab", "/usr/bin/at", "/usr/bin/atq", "/usr/bin/atrm", "/usr/bin/batch",
           "/usr/bin/osascript", "/usr/bin/open")


class HarnessError(LaneError):
    """The session could not be started, or its output could not be read."""


@dataclasses.dataclass(frozen=True)
class Outcome:
    rc: int | None
    stalled: bool
    elapsed: int
    leaked_markup: bool
    session_id: str = ""  # to continue the same session (`run_session(session_id=...)`)
    stop_reason: str = ""  # why the lane stopped a stalled session: its time cap, or no output for too long


def read_credential(cfg: common.Config) -> str:
    """The model credential, from the dotenv file the config names (`~/.config/lunate-lane/env`). A file whose
    mode is not exactly 600 is refused (#11). Its value is never reported."""
    path = pathlib.Path(cfg.harness["credential_file"]).expanduser()
    key = cfg.harness["credential_key"]
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError as exc:
        raise HarnessError(f"the credential file {path} could not be read ({exc.__class__.__name__})") from exc
    if mode != 0o600:
        raise HarnessError(f"the credential file {path} is mode {mode:o}, not 600 — refusing it; "
                           f"`chmod 600 {path}`")
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise HarnessError(f"the credential file {path} could not be read ({exc.__class__.__name__})") from exc
    for line in lines:
        name, sep, value = line.strip().removeprefix("export ").partition("=")
        if sep and name.strip() == key:
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            if value:
                return value
    raise HarnessError(f"{key} is not set in {path}")


def _git_identity(cfg: common.Config) -> dict:
    """user.name and user.email as the checkout sees them. Unset (git's exit 1) is left out; a failure raises."""
    found = {}
    for key in ("user.name", "user.email"):
        try:
            done = subprocess.run(["git", *common.SAFE_GIT, "-C", str(cfg.checkout), "config", "--get", key],
                                  capture_output=True, text=True, timeout=30)  # a config read: nothing runs
        except (OSError, subprocess.SubprocessError) as exc:
            raise HarnessError(f"git could not read {key} in {cfg.checkout} ({exc.__class__.__name__})") from exc
        if done.returncode not in (0, 1):
            raise HarnessError(f"git could not read {key} in {cfg.checkout}: {done.stderr.strip()[:160]}")
        if done.returncode == 0 and done.stdout.strip():
            found[key.split(".")[1]] = done.stdout.strip()
    return found


def session_home(cfg: common.Config, scratch: pathlib.Path, real_home: pathlib.Path | None = None) -> pathlib.Path:
    """A fresh HOME for one session: Pi's settings, its model cache and its `fd`, and a git identity — no more.

    Wiped and reseeded each run, so nothing one session leaves there reaches the next. The real home's dotfiles,
    `~/.config` (the App keys' config), `~/.ssh` and Pi's `auth.json` are not in it.
    """
    real_home = real_home or pathlib.Path.home()
    home = scratch / "home"
    try:
        if home.is_symlink():  # a session could leave one; rmtree never follows the ones inside
            raise HarnessError(f"the session home {home} is a symlink — refusing to clear it")
        if home.exists():
            shutil.rmtree(home)
        home.mkdir(parents=True)
        for relative in HOME_SEED:
            source = real_home / relative
            if source.is_file():
                (home / relative).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, home / relative)
    except OSError as exc:
        raise HarnessError(f"the session home {home} could not be prepared ({exc.__class__.__name__}: {exc})") from exc
    identity = _git_identity(cfg)
    if identity:
        lines = ["[user]"] + [f"\t{key} = {value}" for key, value in identity.items()]
        try:
            (home / ".gitconfig").write_text("\n".join(lines) + "\n", encoding="utf-8")
        except OSError as exc:
            raise HarnessError(f"the session's git identity could not be written in {home}: {exc}") from exc
    return home


def dotnet_root(real_home: pathlib.Path | None = None) -> pathlib.Path:
    """The one .NET install every session, build and SDK check uses (lunate-lane#118)."""
    return (real_home or pathlib.Path.home()) / ".dotnet"


def session_path(cfg: common.Config) -> str:
    """The PATH every session runs with: the same from cron, a terminal or an orchestrator (#59)."""
    return str(cfg.harness.get("path") or DEFAULT_PATH)


def describe_rc(rc: int | None) -> str:
    """A session's exit, readable: `rc 1`, or `killed by SIGSEGV (rc -11)` for a death by signal."""
    if rc is not None and rc < 0:
        try:
            name = signal.Signals(-rc).name
        except ValueError:
            name = f"signal {-rc}"
        return f"killed by {name} (rc {rc})"
    return f"rc {rc}"


def session_env(cfg: common.Config, scratch: pathlib.Path, extra: dict | None = None,
                real_home: pathlib.Path | None = None, fresh_home: bool = True) -> dict:
    """The whole environment a session gets — nothing inherited, not even PATH (the lane's own, #59), and a HOME of
    its own. `fresh_home`
    False keeps the session's HOME as it is (the build gate runs beside a session and must not wipe its home)."""
    real_home = real_home or pathlib.Path.home()
    nogh = scratch / "gh-config"
    try:
        nogh.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise HarnessError(f"the session's scratch {scratch} could not be prepared: {exc}") from exc
    path = session_path(cfg)
    home = session_home(cfg, scratch, real_home) if fresh_home else scratch / "home"
    if not fresh_home:
        try:
            home.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise HarnessError(f"the session home {home} could not be prepared: {exc}") from exc
    # no git credential helper of any kind (review of #17): Homebrew's system config names osxkeychain and the
    # user's global config names `gh auth git-credential`; the session reads neither, only its own identity
    env = {"PATH": path, "HOME": str(home), "TMPDIR": str(scratch),
           "GH_CONFIG_DIR": str(nogh), "GIT_TERMINAL_PROMPT": "0",
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": str(home / ".gitconfig"),
           # no credential helper; no automatic gc or maintenance, which would write outside what the sandbox
           # allows a session (packed-refs, gc.log)
           "GIT_CONFIG_COUNT": "3", "GIT_CONFIG_KEY_0": "credential.helper", "GIT_CONFIG_VALUE_0": "",
           "GIT_CONFIG_KEY_1": "gc.auto", "GIT_CONFIG_VALUE_1": "0",
           "GIT_CONFIG_KEY_2": "maintenance.auto", "GIT_CONFIG_VALUE_2": "false",
           cfg.harness["credential_env"]: read_credential(cfg)}
    # dotnet is always `~/.dotnet`'s, never /usr/local/share/dotnet through /usr/local/bin: a missing install there
    # is the feeder's SDK check to report (`sdk_missing`, lunate-lane#118), not a reason to fall back to another one
    dotnet = dotnet_root(real_home)
    env["PATH"] = f"{dotnet}{os.pathsep}{path}"
    env["DOTNET_ROOT"] = str(dotnet)
    packages = real_home / ".nuget" / "packages"
    if packages.is_dir():
        env["NUGET_PACKAGES"] = str(packages)  # a package cache, no credentials: spares a full restore per run
    # an eval entry point run through python or bash is refused before it starts (`EVAL_ENTRY` covers direct exec)
    env["PYTHONPATH"] = str(SESSION_GUARDS / "python")
    env["BASH_ENV"] = str(SESSION_GUARDS / "bash_env.sh")
    env.update(extra or {})
    return env


def _sbpl(path: str) -> str:
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _forms(paths) -> list[str]:
    found: list[str] = []
    for path in paths:
        for form in (os.path.abspath(path), os.path.realpath(path)):
            if form not in found:
                found.append(form)
    return found


def denied_paths(cfg: common.Config, real_home: pathlib.Path | None = None) -> list[str]:
    """The directories a session may neither read nor write, each as given and as resolved."""
    real_home = real_home or pathlib.Path.home()
    return _forms([real_home / d for d in SANDBOX_DENY] + [cfg.app_config.parent])


def _rx(path: str, tail: str = "") -> str:
    """An SBPL regex matching exactly `path` (and `path` + `tail`)."""
    return '(regex #"^' + re.escape(path).replace('"', '\\"') + tail + '$")'


MSBUILD_SOCKETS = '(regex #"^/private/tmp/MSBuild[0-9]+$")'
# `dotnet test`'s IPC pipe: a socket named by a GUID, ^/private/tmp/[0-9a-f]{32}$ — spelled out, because the
# sandbox's regex dialect has no {n} counts (with one, nothing matched). It matches paths case-insensitively
# here (APFS), so A-F match too: still only hex names.
DOTNET_TEST_PIPE = '(regex #"^/private/tmp/' + "[0-9a-f]" * 32 + '$")'
# `dotnet format`'s MSBuild build host (Roslyn's BuildHostProcessManager → NamedPipeUtil): a socket named by a
# dashed GUID, ^/private/tmp/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$, spelled out like the
# test pipe. Denied, the build host died binding it (SocketException 13) and format gave up after 60 s.
BUILD_HOST_PIPE = ('(regex #"^/private/tmp/' + "-".join("[0-9a-f]" * n for n in (8, 4, 4, 4, 12)) + '$")')
# container VMs (#888's session made three Podman machines in its scratch, ~9 GB): the hypervisor and network
# helpers a VM needs are neither run nor read (so not copied under another name) wherever they are installed, and
# the machine state a `podman machine init` writes its disk image into is not writable under any HOME
VM_TOOLS = '(regex #"/(vfkit|krunkit|gvproxy|hyperkit|limactl|colima|docker-machine|qemu-system-[^/]+)$")'
VM_STATE = ('(regex #"/containers/podman/machine(/|$)")', '(regex #"/\\.docker/machine(/|$)")',
            '(regex #"/\\.lima(/|$)")', '(regex #"/\\.colima(/|$)")')
# No session runs a container or an eval (lunate-lane, after #1146: a rework started a SWE-bench run through the
# Mac's own Podman machine — `podman --remote` on its API socket, `curl --unix-socket`, a `docker` shim of its own —
# on the shared model allowance; the model key is in every session's environment, so the block cannot be the key).
# A container client is not run, wherever it lies (Homebrew's `podman` is `Cellar/podman/<v>/bin/podman-remote`;
# `/usr/local/bin/docker` may link to it); an installed one (under a `bin/` or `libexec/`) is not read either, so it
# is not copied under another name. Paths compare case-insensitively, so the read rule is kept to those folders: a
# source directory named `Container` stays readable.
CONTAINER_NAMES = "(podman|podman-remote|docker|nerdctl|buildah|skopeo|lima|container)"
CONTAINER_TOOLS = f'(regex #"/{CONTAINER_NAMES}$")'
CONTAINER_BINARIES = f'(regex #"/(bin|libexec)/{CONTAINER_NAMES}$")'
# and no engine's socket can be connected to — the client is not the only way in (curl, a Python docker client):
CONTAINER_SOCKETS = ('(regex #"/(docker|podman)[^/]*\\.sock$")', '(regex #"/podman/[^/]+$")',
                     '(regex #"/containers/podman/")', '(regex #"/\\.(docker|colima|lima|rd|orbstack)/")')
# An eval entry point in the repository (`scripts/eval/*`, `scripts/eval.sh`) is not executed directly; run through
# an interpreter it is refused by `sandbox/python/sitecustomize.py` and `sandbox/bash_env.sh` (session_env). Its
# modules stay readable: the repository's tests import them.
EVAL_ENTRY = '(regex #"/scripts/eval(/[^/]+|\\.sh)$")'
SESSION_GUARDS = common.ROOT / "sandbox"


def sandbox_profile(cfg: common.Config, real_home: pathlib.Path | None = None, *, scratch: pathlib.Path,
                    worktree: pathlib.Path, branch: str | None = None) -> str:
    """The session's sandbox (review of #17, round two, item 1). Writes are denied by default; allowed only:

        the session's scratch (its HOME and TMPDIR) and its worktree;
        what git needs to commit there — `.git/objects`, the worktree's own `.git/worktrees/<name>`, and for a
        worker its own branch ref and that ref's log, and the creation of their leading folders (`refs/heads/wt`,
        `logs/refs/heads/wt`: the folder itself, nothing in it — lunate-lane#113) (not other refs: cleanup trusts
        `refs/remotes/origin`, and another card's branch is not this session's);
        the NuGet package cache the lane points sessions at; /dev/null and /dev/tty;
        (never a container VM's state, read or written: `VM_STATE`, and the VM helpers in `VM_TOOLS` are never run;
        no container client runs, `CONTAINER_TOOLS`, no engine socket is connected to, `CONTAINER_SOCKETS`, and
        no eval entry point is executed, `EVAL_ENTRY`)
        and in /tmp exactly three socket shapes (.NET puts them in /tmp, not TMPDIR, on macOS): MSBuild's node
        sockets, `/private/tmp/MSBuild<pid>` (denied, every build waited 5 minutes for nodes that could not connect
        — #856); `dotnet test`'s IPC pipe, `/private/tmp/<32 lowercase hex>` (denied, it crashed with
        SocketException 13); and `dotnet format`'s build-host pipe, `/private/tmp/<dashed GUID>` (denied, the
        build host died with SocketException 13).

    Inside those, the worktree's `.git` pointer and the admin directory's `gitdir`, `commondir` and
    `config.worktree` stay denied. Reads of the lane's and the user's secrets are denied; process-info only on
    the session's own processes. `sysctl(KERN_PROCARGS2)` is not mediated by the sandbox on this macOS, so
    another process's argv and environment stay readable — the lane keeps tokens out of both (open_pr.push).
    """
    real_home = real_home or pathlib.Path.home()
    git_dir = common.checkout_git(cfg)
    admin = git_dir / "worktrees" / worktree.name
    allowed = [f"(subpath {_sbpl(p)})" for p in _forms([scratch, worktree, git_dir / "objects", admin])]
    if branch:
        for ref in (git_dir / "refs" / "heads" / branch, git_dir / "logs" / "refs" / "heads" / branch):
            allowed += [_rx(form, r"(\.lock)?") for form in _forms([ref])]
            # the ref's leading folders themselves, never what is in them (lunate-lane#113): git mkdir()s one that
            # is missing, and the sandbox's EPERM is no EEXIST to it; other cards' refs in it stay denied
            allowed += [f"(literal {_sbpl(form)})" for form in _forms(leading_folders(ref, branch))]
    packages = real_home / ".nuget" / "packages"
    if packages.is_dir():
        allowed += [f"(subpath {_sbpl(p)})" for p in _forms([packages])]
    allowed += ['(literal "/dev/null")', '(literal "/dev/tty")', MSBUILD_SOCKETS, DOTNET_TEST_PIPE, BUILD_HOST_PIPE]
    pinned = [_rx(form, r"(\.lock)?") for form in _forms([worktree / ".git", admin / "gitdir", admin / "commondir",
                                                            admin / "config.worktree"])]
    deny = " ".join(f"(subpath {_sbpl(p)})" for p in denied_paths(cfg, real_home))
    return ("(version 1)\n(allow default)\n"
            "(deny file-write*)\n"
            f"(allow file-write* {' '.join(allowed)})\n"
            f"(deny file-write* {' '.join(pinned)})\n"
            f"(deny file-read* file-write* {deny})\n"
            f"(deny process-exec* file-read-data {' '.join(f'(literal {_sbpl(b)})' for b in NO_EXEC)})\n"
            f"(deny process-exec* file-read-data {VM_TOOLS})\n"
            f"(deny file-read* file-write* {' '.join(VM_STATE)})\n"
            f"(deny process-exec* {CONTAINER_TOOLS})\n"
            f"(deny file-read-data {CONTAINER_BINARIES})\n"
            f"(deny network-outbound {' '.join(CONTAINER_SOCKETS)})\n"
            f"(deny process-exec* {EVAL_ENTRY})\n"
            # deny, then allow the session's own sandbox: `(target others)` alone is not enforced on this macOS
            # (a probe still read the lane's pids); this form is, and it keeps a session's own children readable
            # (dotnet's test host watches them)
            "(deny process-info*)\n(allow process-info* (target same-sandbox))\n")


SCRATCH_WARN = 2 * 1024 ** 3  # the digest warns about a card's scratch above this many bytes on disk


def disk_usage(path: pathlib.Path) -> int:
    """Bytes `path` really occupies (allocated blocks, so a sparse VM disk counts what it holds, not its size),
    without following symlinks. Unreadable entries count as nothing."""
    total = 0
    for root, dirs, files in os.walk(path, followlinks=False):
        for name in dirs + files:
            try:
                total += os.lstat(os.path.join(root, name)).st_blocks * 512
            except OSError:
                continue
    return total


def large_scratch(cfg: common.Config, limit: int = SCRATCH_WARN) -> list[tuple[str, int, list]]:
    """Each scratch directory above `limit`: (name, bytes, its three largest entries as (name, bytes)), largest
    first."""
    root = cfg.state / "scratch"
    found = []
    try:
        entries = sorted(p for p in root.iterdir() if p.is_dir() and not p.is_symlink())
    except OSError:
        return []
    for entry in entries:
        size = disk_usage(entry)
        if size > limit:
            parts = sorted(((c.name, disk_usage(c) if c.is_dir() and not c.is_symlink() else
                             os.lstat(c).st_blocks * 512) for c in entry.iterdir()), key=lambda x: -x[1])[:3]
            found.append((entry.name, size, parts))
    return sorted(found, key=lambda x: -x[1])


def sandboxed(command: list, profile: pathlib.Path) -> list:
    return [SANDBOX_EXEC, "-f", str(profile), *command]


def leading_folders(ref: pathlib.Path, branch: str) -> list[pathlib.Path]:
    """The folders between `refs/heads` (or `logs/refs/heads`) and `ref`, the path of `branch`'s ref in it:
    `wt` for `wt/issue-3`, none for `main`."""
    return [ref.parents[i] for i in range(branch.count("/"))]


def ensure_ref_dirs(cfg: common.Config, branch: str) -> None:
    """The folders of `branch`'s ref and of its reflog in the checkout's `.git`, made by the driver — outside the
    sandbox — before every session (lunate-lane#111). The sandbox lets a session write its own ref file, not create
    the folder that holds it, and git removes a folder it has emptied: on 2026-12-13 at 09:11 an automatic gc packed
    the checkout's refs, `refs/heads/wt/` went with them, and every worker's `git commit` failed with `unable to
    create directory for .../refs/heads/wt/issue-N` until the lane's setup was fixed (#1155 and #1165 parked)."""
    git_dir = common.checkout_git(cfg)
    for ref in (git_dir / "refs" / "heads" / branch, git_dir / "logs" / "refs" / "heads" / branch):
        try:
            ref.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise HarnessError(f"the ref folder {ref.parent} could not be made ({exc.__class__.__name__}: {exc})") \
                from exc


def materialise_ref(cfg: common.Config, branch: str) -> str:
    """Write `branch` as a loose ref, at the commit it is at, when it is only in `packed-refs` (lunate-lane#113).
    Returns that commit, or '' when there was nothing to write: the ref is loose already, or there is no branch.

    A packed-only branch is what git's automatic gc left on 2026-12-13 (#1155, #1165, #1157, #1164 parked): a
    loose ref keeps its folder in place, and the session's first commit then updates a file it is allowed to
    write. `git update-ref <ref> <sha> <sha>` cannot do this — with old == new it writes nothing — so the file is
    written here, the way git writes one: under `<ref>.lock`, made exclusively (a git holding it is refused, not
    waited for), then renamed into place. Nothing moves: the value is the one the branch has."""
    git_dir = common.checkout_git(cfg)
    loose = git_dir / "refs" / "heads" / branch
    if loose.exists() or loose.is_symlink():
        return ""
    listed = common.git(cfg.checkout, "for-each-ref", "--format=%(refname) %(objectname)", f"refs/heads/{branch}")
    sha = next((line.split()[1] for line in listed.splitlines() if line.split()[0] == f"refs/heads/{branch}"), "")
    if not sha:
        return ""
    lock = loose.with_name(loose.name + ".lock")
    try:
        fd = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    except OSError as exc:
        raise HarnessError(f"the loose ref {loose} could not be written: {lock} "
                           f"({exc.__class__.__name__}: {exc})") from exc
    try:
        with os.fdopen(fd, "w") as out:
            out.write(sha + "\n")
        if loose.exists() or loose.is_symlink():  # a git wrote it between the look and the lock: its value stands
            lock.unlink()
            return ""
        os.replace(lock, loose)
    except OSError as exc:
        lock.unlink(missing_ok=True)
        raise HarnessError(f"the loose ref {loose} could not be written ({exc.__class__.__name__}: {exc})") from exc
    return sha


def write_profile(cfg: common.Config, scratch: pathlib.Path, real_home: pathlib.Path | None = None, *,
                  worktree: pathlib.Path, branch: str | None = None) -> pathlib.Path:
    """The session's sandbox profile, written to its scratch. With a `branch`, its ref folders are made first
    (`ensure_ref_dirs`) and a packed-only branch is written as a loose ref (`materialise_ref`): every session's
    profile is written just before it starts."""
    if branch:
        ensure_ref_dirs(cfg, branch)
        materialise_ref(cfg, branch)
    path = scratch / "session.sb"
    try:
        path.write_text(sandbox_profile(cfg, real_home, scratch=scratch, worktree=worktree, branch=branch),
                        encoding="utf-8")
    except OSError as exc:
        raise HarnessError(f"the sandbox profile {path} could not be written ({exc.__class__.__name__}: {exc})") from exc
    return path


PI, LUNATE = "pi", "lunate"
HARNESSES = (PI, LUNATE)
LUNATE_MAX_STEPS = 2000
LUNATE_MARK = "lunate:"  # a Lunate session's record: it takes no lane-chosen id, so it is told apart by its worktree


def lunate_argv(cfg: common.Config, model: str, resume: str | None, prompt: str) -> list:
    """Lunate's unattended mode — the pinned build of main lane.json names (`verify_lunate`) — flag for flag with
    Pi's (`argv`): print mode with the JSON event stream
    (`-p --json`, docs/print.md, docs/json-events.md), the same model id, every tool approved (`--yolo` ↔ `--approve`),
    no extensions (`--no-extensions`; no user `mcp.json` exists in its fresh LUNATE_HOME and an unattended run never
    loads project MCP servers, ↔ `--no-mcp`), no update check. Its state — sessions included — lives under the
    session's own LUNATE_HOME (↔ `--session-dir`); a later round continues with `--session <id>`, the id its first
    run reported (↔ `--session-id`: Lunate cannot be given an id up front). No `--`: Lunate 0.4.0 refuses it, and a
    brief never starts with `-`. `--max-steps` (lunate#875, #883): Pi has no step limit — a session is bounded by
    the lane's time cap and stall timer — so the ceiling is set well above what the time cap allows (the first
    real sessions ran at up to ~12 steps a minute; 5400 s is ~1100 steps), and the time cap stays what stops it."""
    return [str(pathlib.Path(cfg.harness.get("lunate_binary", "lunate")).expanduser()), "-p", "--json",
            "--model", model, "--yolo", "--no-extensions", "--offline",
            "--max-steps", str(int(cfg.harness.get("lunate_max_steps", LUNATE_MAX_STEPS))),
            *(["--session", resume] if resume else []), prompt]


def file_sha256(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_lunate(cfg: common.Config) -> pathlib.Path:
    """The Lunate binary lane.json pins, or a HarnessError: a session never starts on a binary whose sha256 is not
    the one recorded beside its commit (`lane.py lunate-pin`). A refusal is a setup failure, so the card's next
    attempt runs on Pi."""
    binary = pathlib.Path(cfg.harness.get("lunate_binary", "")).expanduser()
    want, commit = cfg.harness.get("lunate_sha256", ""), cfg.harness.get("lunate_commit", "")
    if not want or not commit:
        raise HarnessError("lane.json pins no Lunate build (lunate_commit and lunate_sha256) — "
                           "pin one with `lane.py lunate-pin <commit>`")
    try:
        got = file_sha256(binary)
    except OSError as exc:
        raise HarnessError(f"the pinned Lunate binary {binary} could not be read: {exc}") from exc
    if got != want:
        raise HarnessError(f"refused: the Lunate binary {binary} has sha256 {got}, lane.json pins {want} "
                           f"(commit {commit[:12]})")
    return binary


def argv(cfg: common.Config, model: str, session_dir: pathlib.Path, session_id: str, prompt: str) -> list:
    provider, slash, model_id = model.partition("/")
    if not slash:
        raise HarnessError(f"model {model!r} must be provider/model")
    return [cfg.harness["binary"], "--print", "--mode", "json", "--provider", provider, "--model", model_id,
            "--session-dir", str(session_dir), "--session-id", session_id,
            "--approve", "--no-extensions", "--no-mcp", "--", prompt]


def run_session(cfg: common.Config, *, model: str, worktree: pathlib.Path, prompt: str, scratch: pathlib.Path,
                log_path: pathlib.Path, extra_env: dict | None = None, on_tick: Callable[[], None] | None = None,
                branch: str | None = None,
                on_start: Callable[[int, str], None] | None = None, tick: float = 30.0,
                session_id: str | None = None, harness: str = PI) -> Outcome:
    """Run Pi to completion in `worktree`, killing it when its event stream stalls or it passes the hard cap.

    Pi runs in a process group of its own; `on_start` gets that group and the session id, so a record can name
    exactly this session for clean-up if this
    driver is killed outright. Any exception here — including the SystemExit `exit_on_signals` raises on
    SIGTERM — kills that group before it propagates.
    """
    timeout, idle = int(cfg.harness["session_timeout"]), int(cfg.harness["stall_idle"])
    if harness not in HARNESSES:
        raise HarnessError(f"unknown harness {harness!r}; known: {', '.join(HARNESSES)}")
    env = session_env(cfg, scratch, extra_env)
    if harness == LUNATE:
        verify_lunate(cfg)
        lunate_home = scratch / "lunate-home"
        try:
            lunate_home.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise HarnessError(f"the session's LUNATE_HOME {lunate_home} could not be prepared: {exc}") from exc
        env["LUNATE_HOME"] = str(lunate_home)
        record_id = LUNATE_MARK + str(worktree)  # what the reaper matches, with the binary, on the command line
        command = sandboxed(lunate_argv(cfg, model, session_id, prompt),
                            write_profile(cfg, scratch, worktree=worktree, branch=branch))
    else:
        # a given id continues that session (Pi's --session-id, same --session-dir): the build gate's fix round
        session_id = session_id or f"{worktree.name}-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
        record_id = session_id
        command = sandboxed(argv(cfg, model, scratch / "sessions", session_id, prompt),
                            write_profile(cfg, scratch, worktree=worktree, branch=branch))
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        out_file = log_path.open("ab")
    except OSError as exc:
        raise HarnessError(f"the session log {log_path} could not be opened: {exc}") from exc
    known = (env.get(cfg.harness["credential_env"], ""),)
    with out_file as out:
        try:
            proc = subprocess.Popen(command, cwd=str(worktree), env=env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as exc:
            raise HarnessError(f"{command[0]} could not be started ({exc.__class__.__name__}: {exc})") from exc
        # every line is redacted before it is written: the session's own environment holds the model key, and a
        # tool call that prints it (`env`) would otherwise put it in this file (2026-11-14: five worker sessions)
        pump = threading.Thread(target=_redacting_copy, args=(proc.stdout, out, known), daemon=True)
        pump.start()
        started = last_activity = time.monotonic()
        size, stalled, stop_reason = -1, False, ""
        try:
            if on_start is not None:
                on_start(proc.pid, record_id)
            while proc.poll() is None:
                time.sleep(tick)
                now = time.monotonic()
                try:
                    current = log_path.stat().st_size
                except OSError as exc:
                    raise HarnessError(f"the session log {log_path} could not be read: {exc}") from exc
                if current != size:
                    size, last_activity = current, now
                if now - started > timeout or now - last_activity > idle:
                    stalled = True
                    stop_reason = (f"it passed its time cap of {timeout}s" if now - started > timeout
                                   else f"it stalled: no output for {idle}s")
                    _kill_group(proc)
                    break
                if on_tick is not None:
                    on_tick()
        except BaseException:
            _kill_group(proc)  # never leave a session running behind a driver that is going away
            raise
        finally:
            pump.join(timeout=30)
            # the harness's own session files, which it writes itself: Pi's session dir, Lunate's whole state root
            scrub_dir(scratch / ("lunate-home" if harness == LUNATE else "sessions"), known)
    if harness == LUNATE:
        session_id = lunate_session_id(log_path) or session_id
    return Outcome(proc.returncode, stalled, int(time.monotonic() - started), leaked_markup(log_path), session_id,
                   stop_reason)


def _events(log_path: pathlib.Path):
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        raise HarnessError(f"the session log {log_path} could not be read: {exc}") from exc
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            yield event


REF_REFUSED = "lane: sandbox refused git ref write"
BUILD_CANNOT_RUN = "lane: build could not run"  # lunate-lane#118: no SDK, no restore — never a push
# git's words for a ref or reflog write it could not make; with "unable to create directory" (a ref folder) or
# "Operation not permitted" on the same line, the sandbox refused it, not a concurrent lock
_REF_WRITE = re.compile(r"cannot lock ref|unable to create directory for|unable to create '[^']*\.lock'|"
                        r"unable to append to", re.I)
_REFUSED = re.compile(r"unable to create directory|operation not permitted", re.I)


def tool_output(log_path: pathlib.Path):
    """Each finished tool call's output in a Pi (`tool_execution_end`) or Lunate (`tool_call_result`) event log:
    what the tools printed, never the model's own text (which may quote it)."""
    for event in _events(log_path):
        if event.get("type") == "tool_execution_end":  # Pi
            result = event.get("result")
            for part in (result.get("content") if isinstance(result, dict) else None) or []:
                if isinstance(part, dict) and part.get("type") == "text":
                    yield str(part.get("text") or "")
        elif event.get("type") == "tool_call_result":  # Lunate
            yield str(event.get("output") or "")


def ref_write_refused(log_path: pathlib.Path, branch: str) -> str:
    """git's line, if a tool call in this session was refused a write of the session's own branch ref or its reflog
    (lunate-lane#111: `fatal: cannot lock ref 'HEAD': unable to create directory for .../refs/heads/wt/issue-1155`);
    '' if none. A refused write of any other ref — a session's `git fetch` updating `refs/remotes`, which the sandbox
    denies by design — is not one. An unreadable log raises HarnessError."""
    own = re.compile(re.escape(f"refs/heads/{branch}") + r"(\.lock)?(?![\w/.-])")
    for text in tool_output(log_path):
        for line in text.splitlines():
            if _REF_WRITE.search(line) and _REFUSED.search(line) and own.search(line):
                return line.strip()
    return ""


def lunate_session_id(log_path: pathlib.Path) -> str:
    """The session id Lunate reported (`run_started`/`run_finished`), to continue it with `--session`; '' if none."""
    found = ""
    for event in _events(log_path):
        if event.get("type") in ("run_started", "run_finished") and event.get("sessionId"):
            found = str(event["sessionId"])
    return found


def session_spend(log_path: pathlib.Path) -> float | None:
    """What a session cost in USD, from its transcript: Pi's assistant `message_end` usage cost, Lunate's
    `usage_updated.costUsd`. None when the transcript prices nothing (Lunate 0.4.0 omits `costUsd` for some
    catalog-priced models)."""
    total, seen = 0.0, False
    for event in _events(log_path):
        if event.get("type") == "usage_updated" and isinstance(event.get("costUsd"), (int, float)):
            total, seen = total + float(event["costUsd"]), True
        elif event.get("type") == "message_end":
            message = event.get("message") or {}
            cost = ((message.get("usage") or {}).get("cost") or {}).get("total")
            if message.get("role") == "assistant" and isinstance(cost, (int, float)):
                total, seen = total + float(cost), True
    return round(total, 6) if seen else None


def _redacting_copy(source, out, known: tuple) -> None:
    """Copy the session's output to its log a line at a time, each line redacted (`secret_scan.redact_record`)
    before it is written."""
    for raw in iter(source.readline, b""):
        line = raw.decode("utf-8", errors="replace")
        out.write(secret_scan.redact_record(line, known).encode("utf-8"))
        out.flush()


def scrub_dir(directory: pathlib.Path, known: tuple) -> list[pathlib.Path]:
    """Redact every file under `directory` in place (`secret_scan.redact_record`), atomically per file; returns
    the files changed. Pi writes its own session files while it runs, so they are scrubbed when it stops."""
    changed = []
    if not directory.is_dir() or directory.is_symlink():
        return changed
    for path in sorted(directory.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
            clean = secret_scan.redact_record(text, known)
            if clean != text:
                tmp = path.with_name(path.name + ".scrub")
                tmp.write_text(clean, encoding="utf-8")
                os.replace(tmp, path)
                changed.append(path)
        except OSError as exc:
            raise HarnessError(f"{path} could not be scrubbed of secrets ({exc.__class__.__name__})") from exc
    return changed


def exit_on_signals() -> None:
    """SIGTERM, SIGHUP and SIGINT become SystemExit, so a killed driver still runs its clean-up — the session's
    group is killed (run_session) and its record cleared — instead of leaving Pi running behind it."""
    def leave(signum, _frame):
        raise SystemExit(128 + signum)

    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(sig, leave)


def _kill_group(proc: subprocess.Popen) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            return
        except PermissionError:  # macOS answers EPERM for a group whose only member has exited unreaped
            if proc.poll() is not None:
                return
            raise HarnessError(f"the session group {proc.pid} could not be signalled") from None
        try:
            proc.wait(timeout=20)
            return
        except subprocess.TimeoutExpired:
            continue


def last_text(log_path: pathlib.Path) -> str:
    """The last assistant text in a Pi or Lunate JSON event log. An unreadable log raises; no message is ''."""
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        raise HarnessError(f"the session log {log_path} could not be read ({exc.__class__.__name__})") from exc
    last = ""
    for line in lines:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "message_end":  # Pi
            for part in (event.get("message") or {}).get("content") or []:
                if isinstance(part, dict) and part.get("type") == "text":
                    last = part.get("text") or ""
        elif event.get("type") == "text_message_start":  # Lunate: a message's text arrives in content pieces
            lunate_id, lunate_parts = event.get("messageId"), []
        elif event.get("type") == "text_message_content":
            if "lunate_parts" not in locals() or event.get("messageId") != lunate_id:
                lunate_id, lunate_parts = event.get("messageId"), []
            lunate_parts.append(str(event.get("text") or ""))
            if "".join(lunate_parts).strip():
                last = "".join(lunate_parts)
    return last


# The secret shapes live in scripts/secret_scan.py, shared with open_pr's scan before every push.
SECRET_SHAPES, secret_kind = secret_scan.SECRET_SHAPES, secret_scan.secret_kind


def leaked_markup(log_path: pathlib.Path) -> bool:
    """The session ended with tool-call markup as prose: rc=0, but the work was not done."""
    return any(mark in last_text(log_path) for mark in TOOL_MARKUP)


# --- running workers: one pid file per card under <state>/workers ---

def _record(card: int) -> pathlib.Path:
    return common.state_dir("workers") / f"{int(card)}.json"


def record_worker(card: int, pid: int, areas: frozenset, rework_pr: int | None) -> None:
    _write_record(_record(card), {"card": card, "pid": pid, "areas": sorted(areas), "rework_pr": rework_pr,
                                  "started": time.time()})


def _write_record(path: pathlib.Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(data))
        os.replace(tmp, path)
    except OSError as exc:
        raise StateError(f"the worker record {path} could not be written: {exc}") from exc


def note_session(card: int, pid: int, session_pgid: int, session_id: str) -> None:
    """Add the running session's process group to this driver's own record (another driver's is left alone)."""
    path = _record(card)
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise StateError(f"the worker record {path} could not be read: {exc}") from exc
    if data.get("pid") != pid:
        raise StateError(f"the worker record {path} belongs to pid {data.get('pid')}, not {pid}")
    data["session_pgid"] = int(session_pgid)
    data["session_id"] = str(session_id)
    _write_record(path, data)


def _command(pid: int) -> str | None:
    """The command line of a live pid, or None if it is gone. ps failing for another reason raises."""
    try:
        done = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        raise StateError(f"ps could not be run to check pid {pid} ({exc.__class__.__name__})") from exc
    if done.returncode == 1 and not done.stdout.strip():
        return None
    if done.returncode != 0:
        raise StateError(f"ps failed ({done.returncode}) checking pid {pid}: {done.stderr.strip()[:120]}")
    return done.stdout.strip()


# --- processes left in a worktree: a session's dev server, test host or watcher can outlive it — a node process
#     from issue-972 at 100% CPU for a week, .NET test servers from issue-850/741/781/817 idle for two. Before the
#     lane removes a worktree it stops every process whose working directory is inside it.

class ProcessesError(StateError):
    """The processes working in a worktree could not be listed or stopped: that worktree is kept, and only the
    clean-up step that wanted it gone fails — the rest of the tick goes on."""


LSOF_FALLBACK = "/usr/sbin/lsof"  # where macOS keeps it — and cron's PATH (/usr/bin:/bin) has no /usr/sbin


def lsof_path() -> str:
    """`lsof` on PATH, else LSOF_FALLBACK. Neither is a ProcessesError naming both places looked."""
    found = shutil.which("lsof")
    if found:
        return found
    if os.access(LSOF_FALLBACK, os.X_OK):
        return LSOF_FALLBACK
    raise ProcessesError(f"lsof was found neither on PATH ({os.environ.get('PATH', '')}) nor at {LSOF_FALLBACK}")


DELETED = " (deleted)"  # how lsof (Linux /proc) marks a working directory removed from under its process


def processes_in(path: pathlib.Path) -> dict:
    """pid -> working directory, for every process (but this one) whose working directory is `path` or under it,
    deleted or not. `lsof` that cannot be found, run, or fails says so: an unreadable process list is never
    "nothing there"."""
    root = os.path.realpath(path)
    lsof = lsof_path()
    try:
        done = subprocess.run([lsof, "-b", "-w", "-n", "-P", "-d", "cwd", "-Fpn"], capture_output=True, text=True,
                              timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ProcessesError(f"lsof could not be run to find the processes in {path} "
                             f"({exc.__class__.__name__})") from exc
    # lsof exits 1 when one search item found nothing; with none given, only an empty listing means it failed
    if done.returncode not in (0, 1) or not done.stdout.strip():
        raise ProcessesError(f"lsof failed ({done.returncode}) listing the processes in {path}: "
                             f"{done.stderr.strip()[:120]}")
    found, pid = {}, None
    for line in done.stdout.splitlines():
        if line.startswith("p"):
            pid = int(line[1:])
        elif line.startswith("n") and pid is not None and pid != os.getpid():
            # a working directory deleted under the process: macOS's lsof names its old path as it was; others
            # mark it "<path> (deleted)" — either way it is still inside `path`
            name = line[1:].removesuffix(DELETED)
            cwd = os.path.realpath(name)
            if cwd == root or cwd.startswith(root.rstrip("/") + "/"):
                found[pid] = cwd
    return found


def stop_processes_in(path: pathlib.Path, grace: float = 5.0) -> list[str]:
    """Stop every process working inside `path`: SIGTERM, then SIGKILL after `grace` seconds. Returns each one
    stopped as "pid <n> (<command>)". One that survives SIGKILL or cannot be signalled raises — the worktree is
    then kept, not removed from under it."""
    found = processes_in(path)
    if not found:
        return []
    names = {pid: (_command(pid) or "?")[:80] for pid in found}
    alive = set(found)
    try:
        for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, grace)):
            for pid in sorted(alive):
                try:
                    os.kill(pid, sig)
                except ProcessLookupError:
                    alive.discard(pid)
            deadline = time.monotonic() + wait
            while alive and time.monotonic() < deadline:
                alive = {pid for pid in alive if _running(pid)}
                if alive:
                    time.sleep(0.1)
            if not alive:
                break
    except PermissionError as exc:
        raise ProcessesError(f"a process working in {path} could not be signalled: {exc}") from exc
    if alive:
        raise ProcessesError(f"process(es) working in {path} survived SIGKILL: "
                         + ", ".join(f"pid {pid} ({names[pid]})" for pid in sorted(alive)))
    return [f"pid {pid} ({names[pid]})" for pid in sorted(found)]


def _running(pid: int) -> bool:
    """The pid still runs (a zombie our own child left does not count: it has stopped, it is only unreaped)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        reaped, _ = os.waitpid(pid, os.WNOHANG)
        if reaped:
            return False
    except ChildProcessError:
        pass
    try:
        done = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        raise StateError(f"ps could not be run to check pid {pid} ({exc.__class__.__name__})") from exc
    return bool(done.stdout.strip()) and not done.stdout.strip().startswith("Z")


def _group_running(pgid: int) -> bool:
    """A member of the process group still runs (a zombie has stopped, it is only unreaped). An unreadable process
    table is an error, never "nothing runs"."""
    try:
        done = subprocess.run(["ps", "-axo", "pgid=,stat="], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        raise StateError(f"ps could not be run to check group {pgid} ({exc.__class__.__name__})") from exc
    if done.returncode or not done.stdout.strip():
        raise StateError(f"ps failed ({done.returncode}) checking group {pgid}: {done.stderr.strip()[:120]}")
    rows = (line.split() for line in done.stdout.splitlines())
    return any(len(row) == 2 and row[0] == str(pgid) and not row[1].startswith("Z") for row in rows)


def reap_session(card: int, session: tuple | None, grace: float = 10.0) -> bool:
    """Kill the Pi session a dead driver left behind. `session` is the recorded (process group, session id); only
    a group whose leader still runs with exactly that session id is touched — a recycled pid, or another session
    of the same card, is not. A record without both is never acted on. Returns whether a session was killed."""
    if not session:
        return False
    session_pgid, session_id = session
    command = _command(session_pgid)
    if command is None:
        return False
    if session_id.startswith(LUNATE_MARK):  # a Lunate session: its binary, in print mode, briefed with this worktree
        worktree = session_id[len(LUNATE_MARK):]
        if not (worktree and "lunate" in command and " -p " in f" {command} " and worktree in command):
            return False
    elif not re.search(rf"--session-id {re.escape(session_id)}(\s|$)", command):
        return False
    try:
        for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, grace)):
            try:
                os.killpg(session_pgid, sig)
            except ProcessLookupError:
                return True
            deadline = time.monotonic() + wait
            while time.monotonic() < deadline:
                try:
                    os.killpg(session_pgid, 0)
                except ProcessLookupError:
                    return True
                time.sleep(0.1)
    except PermissionError as exc:
        # macOS answers EPERM, not ESRCH, for a group whose members have all exited unreaped (lunate-lane#136)
        if not _group_running(session_pgid):
            return True
        raise StateError(f"the orphaned session of card #{card} (group {session_pgid}) could not be signalled: "
                         f"{exc}") from exc
    raise StateError(f"the orphaned session of card #{card} (group {session_pgid}) survived SIGKILL")


def _clear_dead(path: pathlib.Path, card: int, session: tuple | None) -> None:
    reap_session(card, session)
    try:  # a driver that vanished (killed outright, the host restarted) delivered nothing: lunate-lane#115
        rework = json.loads(path.read_text()).get("rework_pr")
    except (OSError, ValueError, AttributeError):
        rework = None
    if rework:
        release_ejection_rework(int(rework))
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        raise StateError(f"the dead worker's record {path} could not be removed: {exc}") from exc


def clear_worker(card: int, pid: int) -> None:
    """Remove the card's record, but only if it is this process's own."""
    path = _record(card)
    try:
        if path.exists() and json.loads(path.read_text()).get("pid") == pid:
            path.unlink()
    except (OSError, ValueError) as exc:
        raise StateError(f"the worker record {path} could not be cleared: {exc}") from exc


def worker_alive(pid: int, card: int) -> bool:
    """The pid is alive and is the worker driver for this card (a recycled pid is not)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    try:
        done = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        raise StateError(f"ps could not be run to check worker pid {pid} ({exc.__class__.__name__})") from exc
    if done.returncode == 1 and not done.stdout.strip():
        return False  # the process exited between the two checks
    if done.returncode != 0:
        raise StateError(f"ps failed ({done.returncode}) checking worker pid {pid}: {done.stderr.strip()[:120]}")
    return "worker.py" in done.stdout and re.search(rf"--issue {int(card)}(\s|$)", done.stdout) is not None


def _read_record(path: pathlib.Path) -> tuple:
    try:
        data = json.loads(path.read_text())
        pgid, session_id = data.get("session_pgid"), data.get("session_id")
        session = (int(pgid), str(session_id)) if pgid and session_id else None
        return int(data["card"]), int(data["pid"]), frozenset(data["areas"]), session
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise StateError(f"the worker record {path} could not be read: {exc}") from exc


def live_pid(card: int) -> int | None:
    """The pid of the live worker for this card, or None. A dead record is removed, after killing any session
    its driver left running; an unreadable one raises."""
    path = _record(card)
    if not path.exists():
        return None
    _, pid, _, session = _read_record(path)
    if worker_alive(pid, card):
        return pid
    _clear_dead(path, card, session)
    return None


def _listing(folder: pathlib.Path) -> list[pathlib.Path]:
    """The `*.json` records in a state folder. A folder that cannot be listed is a failure, never 'no records'."""
    try:
        with os.scandir(folder) as entries:
            return sorted(pathlib.Path(e.path) for e in entries if e.name.endswith(".json") and e.is_file())
    except OSError as exc:
        raise StateError(f"the state folder {folder} could not be listed: {exc}") from exc


def running_workers() -> dict:
    """card -> areas for every live worker. A record that cannot be read raises; a dead one is removed, and the
    session its driver left running is killed first."""
    found = {}
    for path in _listing(common.state_dir("workers")):
        card, pid, areas, session = _read_record(path)
        if worker_alive(pid, card):
            found[card] = areas
        else:
            _clear_dead(path, card, session)
    return found


# --- running reviews: one record per pull request under <state>/reviewing (#13) ---
#     The review driver is the cron run of review.py; if it is SIGKILLed its Pi session and worktree outlive it.

def _review_record(pr: int) -> pathlib.Path:
    return common.state_dir("reviewing") / f"{int(pr)}.json"


def record_review(pr: int, pid: int, worktree: pathlib.Path) -> None:
    _write_record(_review_record(pr), {"pr": int(pr), "pid": pid, "worktree": str(worktree), "started": time.time()})


def note_review_session(pr: int, pid: int, session_pgid: int, session_id: str) -> None:
    path = _review_record(pr)
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise StateError(f"the review record {path} could not be read: {exc}") from exc
    if data.get("pid") != pid:
        raise StateError(f"the review record {path} belongs to pid {data.get('pid')}, not {pid}")
    data["session_pgid"], data["session_id"] = int(session_pgid), str(session_id)
    _write_record(path, data)


def clear_review(pr: int, pid: int) -> None:
    path = _review_record(pr)
    try:
        if path.exists() and json.loads(path.read_text()).get("pid") == pid:
            path.unlink()
    except (OSError, ValueError) as exc:
        raise StateError(f"the review record {path} could not be cleared: {exc}") from exc


def review_alive(pid: int) -> bool:
    """The pid is alive and is a review.py run (a recycled pid is not)."""
    command = _command(pid)
    return command is not None and "review.py" in command


def reap_reviews(remove_worktree: Callable[[int], None]) -> list[int]:
    """Clear every review whose driver is dead: kill the session it left (only that exact session id), remove its
    worktree, drop the record. Returns the pull requests cleared. An unreadable record raises. A worktree whose
    processes cannot be stopped is kept with its record (tried again next tick) and the others are still cleared;
    then a ProcessesError names each one kept."""
    cleared, kept = [], []
    for path in _listing(common.state_dir("reviewing")):
        try:
            data = json.loads(path.read_text())
            pr, pid, worktree = int(data["pr"]), int(data["pid"]), pathlib.Path(str(data["worktree"]))
            pgid, session_id = data.get("session_pgid"), data.get("session_id")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise StateError(f"the review record {path} could not be read: {exc}") from exc
        if review_alive(pid):
            continue
        expected = common.state_dir("reviews") / f"pr-{pr}"
        if os.path.abspath(worktree) != os.path.abspath(expected):
            raise StateError(f"the review record {path} names {worktree}, not {expected} — a forged record; "
                             "nothing was touched")
        reap_session(pr, (int(pgid), str(session_id)) if pgid and session_id else None)
        try:
            remove_worktree(pr)
        except ProcessesError as exc:
            kept.append(f"#{pr}: {exc}")
            continue
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            raise StateError(f"the review record {path} could not be removed: {exc}") from exc
        cleared.append(pr)
    if kept:
        raise ProcessesError(f"review worktree(s) kept, cleared {len(cleared)} other(s): " + "; ".join(kept))
    return cleared


# --- reruns: an infra failure is rerun once per head; <state>/reruns/<pr>.json names the head it was for ---

def _rerun_record(pr: int) -> pathlib.Path:
    return common.state_dir("reruns") / f"{int(pr)}.json"


def note_rerun(pr: int, head: str, runs: tuple) -> None:
    _write_record(_rerun_record(pr), {"pr": int(pr), "head": str(head), "runs": list(runs), "at": time.time()})


def reran() -> frozenset:
    """(pull request, head) for every head whose infra failure was already rerun once."""
    found = set()
    for path in _listing(common.state_dir("reruns")):
        try:
            data = json.loads(path.read_text())
            found.add((int(data["pr"]), str(data["head"])))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise StateError(f"the rerun record {path} could not be read: {exc}") from exc
    return frozenset(found)


def prune_reruns(open_prs) -> int:
    """Remove the rerun records of pull requests that are no longer open (review of #17, round two, item 5).
    An unreadable record raises, like every other state read. Returns how many went."""
    keep, gone = {int(n) for n in open_prs}, 0
    for path in _listing(common.state_dir("reruns")):
        try:
            pr = int(json.loads(path.read_text())["pr"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise StateError(f"the rerun record {path} could not be read: {exc}") from exc
        if pr not in keep:
            try:
                path.unlink()
            except OSError as exc:
                raise StateError(f"the rerun record {path} could not be removed: {exc}") from exc
            gone += 1
    return gone


# --- measurements: an approval that flags an acceptance check as needing a measured run (a `MEASUREMENT:` line of
#     the review) merges without it — workers never run evals — and the maintainer runs it. <state>/measurements/
#     <pr>.json keeps the last approval's flags for the digest, which lists them once the pull request has merged.


def _measurement_record(pr: int) -> pathlib.Path:
    return common.state_dir("measurements") / f"{int(pr)}.json"


def note_measurements(pr: int, card: int | None, head: str, flags: list) -> None:
    """Keep the flags of the approval just posted at `head` — [(check or None, what to run)] — or, with none, drop
    any an earlier approval left: the merged head's approval is the one that counts."""
    path = _measurement_record(pr)
    if not flags:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            raise StateError(f"the measurement record {path} could not be removed: {exc}") from exc
        return
    _write_record(path, {"pr": int(pr), "card": card, "head": str(head), "at": time.time(),
                         "checks": [{"check": n, "what": str(what)} for n, what in flags]})


def measurements() -> dict:
    """pr -> its record, for every pull request whose last approval flagged a measured run. An unreadable record is
    a StateError: the digest must not drop a measurement the maintainer owes."""
    found = {}
    for path in _listing(common.state_dir("measurements")):
        try:
            data = json.loads(path.read_text())
            found[int(data["pr"])] = data
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise StateError(f"the measurement record {path} could not be read: {exc}") from exc
    return found


# --- queue ejections: an infra removal from the merge queue is re-enqueued at most REQUEUE_LIMIT times per head;
#     <state>/requeues/<pr>.json names the head and the removals (by their time) already acted on. The queue's
#     events (re-enqueued, sent back) go to <state>/queue/events.jsonl for the digest.

QUEUE_EVENT_DAYS = 7


def _requeue_record(pr: int) -> pathlib.Path:
    return common.state_dir("requeues") / f"{int(pr)}.json"


def requeues(pr: int, head: str) -> tuple:
    """The removals of this head already acted on (their times), oldest first. Another head's are history."""
    path = _requeue_record(pr)
    if not path.exists():
        return ()
    try:
        data = json.loads(path.read_text())
        return tuple(str(at) for at in data["removals"]) if str(data["head"]) == str(head) else ()
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise StateError(f"the requeue record {path} could not be read: {exc}") from exc


def note_requeue(pr: int, head: str, removed_at: str) -> int:
    """Record that this removal of this head was acted on, before anything that can fail. Returns the count."""
    done = requeues(pr, head)
    if removed_at not in done:
        done += (str(removed_at),)
    _write_record(_requeue_record(pr), {"pr": int(pr), "head": str(head), "removals": list(done), "at": time.time()})
    return len(done)


def prune_requeues(open_prs) -> int:
    """Remove the requeue records of pull requests that are no longer open. Returns how many went."""
    keep, gone = {int(n) for n in open_prs}, 0
    for path in _listing(common.state_dir("requeues")):
        try:
            pr = int(json.loads(path.read_text())["pr"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise StateError(f"the requeue record {path} could not be read: {exc}") from exc
        if pr not in keep:
            try:
                path.unlink()
            except OSError as exc:
                raise StateError(f"the requeue record {path} could not be removed: {exc}") from exc
            gone += 1
    return gone


def _queue_events() -> pathlib.Path:
    return common.state_dir("queue") / "events.jsonl"


def queue_events(since: float) -> list[str]:
    """The queue's event lines since `since` (epoch seconds), oldest first. An unreadable file raises."""
    path = _queue_events()
    if not path.exists():
        return []
    try:
        events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        return [str(e["line"]) for e in events if float(e["at"]) >= since]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise StateError(f"the queue events {path} could not be read: {exc}") from exc


def note_queue_event(line: str) -> None:
    """Append one event line for the digest, keeping the last QUEUE_EVENT_DAYS days."""
    path, now = _queue_events(), time.time()
    try:
        kept = [l for l in (path.read_text(encoding="utf-8").splitlines() if path.exists() else [])
                if l.strip() and float(json.loads(l)["at"]) >= now - QUEUE_EVENT_DAYS * 86400]
        tmp = path.with_suffix(".tmp")
        tmp.write_text("".join(f"{l}\n" for l in kept + [json.dumps({"at": now, "line": str(line)})]), encoding="utf-8")
        os.replace(tmp, path)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise StateError(f"the queue events {path} could not be written: {exc}") from exc


# --- attempts: a card is parked after IDLE_RUN_LIMIT runs with no new commit, after REWORK_LIMIT rework rounds
#     on one pull request (#9) — a round is one the reviewer asked for, a request for changes at the head (#58) —
#     or after FIX_LIMIT reworks for anything else (a conflict, a red check, a queue failure, an orphaned draft, a
#     Decision): those a worker resolves unaided, so they do not spend the review budget, but they are still capped
#     so a branch that keeps pushing red commits is not relaunched forever. `scripts/lane.py unpark <card>
#     --reason ...` unparks it and clears every count.
#     The feeder keeps last tick's parked set (`<state>/parked-seen.json`) and the cards the lane itself unparked
#     since (`<state>/unparked.json`): a park that vanished any other way was lifted by hand, and is logged.

# --- ejection reworks (lunate-lane#115): a queue failure sends its pull request back to a worker once per removal of
#     its head. <state>/ejection-reworks/<pr>.json names the head and the removal (its time) a rework was started
#     for; it is handed back (removed) when that run delivered nothing through the lane's fault: a launch failure,
#     a refused ref write, a failed push, a death. A new head or a new removal is a new event.

def _ejection_record(pr: int) -> pathlib.Path:
    return common.state_dir("ejection-reworks") / f"{int(pr)}.json"


def note_ejection_rework(card: int, pr: int, head: str, removed_at: str) -> None:
    """A rework started for this removal of this head: recorded before the worker starts."""
    _write_record(_ejection_record(pr), {"pr": int(pr), "card": int(card), "head": str(head),
                                         "removed_at": str(removed_at), "at": time.time()})


def ejection_reworks() -> frozenset:
    """(pull request, head, removal time) for every queue removal a rework was started for and not handed back."""
    found = set()
    for path in _listing(common.state_dir("ejection-reworks")):
        try:
            data = json.loads(path.read_text())
            found.add((int(data["pr"]), str(data["head"]), str(data["removed_at"])))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise StateError(f"the ejection rework record {path} could not be read: {exc}") from exc
    return frozenset(found)


def release_ejection_rework(pr: int) -> bool:
    """Hand back this pull request's ejection rework: its run delivered nothing through the lane's fault, so the
    next tick reworks the same removal again. Whether there was one."""
    path = _ejection_record(pr)
    try:
        existed = path.exists()
        path.unlink(missing_ok=True)
    except OSError as exc:
        raise StateError(f"the ejection rework record {path} could not be removed: {exc}") from exc
    return existed


def prune_ejection_reworks(open_prs) -> int:
    """Remove the ejection rework records of pull requests that are no longer open. Returns how many went."""
    keep, gone = {int(n) for n in open_prs}, 0
    for path in _listing(common.state_dir("ejection-reworks")):
        try:
            pr = int(json.loads(path.read_text())["pr"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise StateError(f"the ejection rework record {path} could not be read: {exc}") from exc
        if pr not in keep:
            try:
                path.unlink()
            except OSError as exc:
                raise StateError(f"the ejection rework record {path} could not be removed: {exc}") from exc
            gone += 1
    return gone


IDLE_RUN_LIMIT = 3
REWORK_LIMIT = 3
FIX_LIMIT = 6


def cap(kind: str) -> int:
    """The one cap of each count — 'idle', 'reworks', 'fixes', 'launch' or 'push' — for the feeder, the worker and
    `lane.py status` alike: none of them reads a *_LIMIT on its own (#1146: status and the feeder read as if they
    disagreed). Read at the call, so a test that patches a limit moves every reader."""
    caps = {"idle": IDLE_RUN_LIMIT, "reworks": REWORK_LIMIT, "fixes": FIX_LIMIT, "launch": LAUNCH_LIMIT,
            "push": PUSH_LIMIT}
    if kind not in caps:
        raise ValueError(f"no cap for {kind!r}")
    return caps[kind]


def at_cap(kind: str, count: int) -> bool:
    """Whether `count` of `kind` has reached its cap: a round is counted when it starts, so the last one allowed
    runs and the next one due parks the card instead."""
    return count >= cap(kind)


def _attempts(card: int) -> pathlib.Path:
    return common.state_dir("attempts") / f"{int(card)}.json"


def _read_attempts(path: pathlib.Path) -> dict:
    if not path.exists():
        return {"idle_runs": 0, "parked": False, "reason": "", "detail": "", "reworks": {}, "fixes": {}, "died": "",
                "fallback": "", "no_ask": 0, "charged": {}, "launch": "", "launch_failures": 0, "push": "",
                "push_failures": 0}
    try:
        data = json.loads(path.read_text())
        return {"idle_runs": int(data["idle_runs"]), "parked": bool(data["parked"]),
                "reason": str(data.get("reason") or ""), "detail": str(data.get("detail") or ""),
                "reworks": {str(int(k)): int(v) for k, v in (data.get("reworks") or {}).items()},
                "fixes": {str(int(k)): int(v) for k, v in (data.get("fixes") or {}).items()},
                "died": str(data.get("died") or ""), "fallback": str(data.get("fallback") or ""),
                "no_ask": int(data.get("no_ask") or 0), "charged": _charged(data.get("charged")),
                "launch": str(data.get("launch") or ""), "launch_failures": int(data.get("launch_failures") or 0),
                "push": str(data.get("push") or ""), "push_failures": int(data.get("push_failures") or 0)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise StateError(f"the attempts record {path} could not be read: {exc}") from exc


def _charged(raw) -> dict:
    """What the launch in flight was charged (note_attempt, note_rework), until its session starts: {} or
    {"idle": bool, "kind": "reworks"|"fixes"|"", "pr": int, "no_ask": int}."""
    if not raw:
        return {}
    return {"idle": bool(raw.get("idle")), "kind": str(raw.get("kind") or ""), "pr": int(raw.get("pr") or 0),
            "no_ask": int(raw.get("no_ask") or 0)}


def _write_attempts(path: pathlib.Path, data: dict) -> None:
    if not data["idle_runs"] and not data["parked"] and not data["reworks"] and not data.get("fixes") \
            and not data["died"] and not data.get("fallback") and not data.get("no_ask") \
            and not data.get("charged") and not data.get("launch") and not data.get("launch_failures") \
            and not data.get("push") and not data.get("push_failures"):
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            raise StateError(f"the attempts record {path} could not be removed: {exc}") from exc
        return
    tmp = path.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps({**data, "updated": time.time()}))
        os.replace(tmp, path)
    except OSError as exc:
        raise StateError(f"the attempts record {path} could not be written: {exc}") from exc


def note_attempt(card: int) -> int:
    """Count a worker run as idle *before* it starts — by the feeder, or by a hand-started worker — so a run whose
    setup keeps failing (and never reaches its finish) still reaches the cap. A run that ends with a new commit
    resets the count (note_run). Returns the idle runs so far, this one included."""
    path = _attempts(card)
    data = _read_attempts(path)
    data["idle_runs"] += 1
    data["charged"] = {"idle": True, "kind": "", "pr": 0, "no_ask": 0}  # refunded if the launch fails (#1061)
    _write_attempts(path, data)
    return data["idle_runs"]


def idle_runs(card: int) -> int:
    return _read_attempts(_attempts(card))["idle_runs"]


def note_run(card: int, new_commit: bool) -> tuple[int, bool]:
    """A finished run: a new commit resets the idle count (and lifts an idle park); none leaves the count as
    note_attempt already set it and parks the card once it is at the cap. Rework rounds are kept.
    Returns (idle runs, parked just now)."""
    path = _attempts(card)
    data = _read_attempts(path)
    data["died"] = ""  # the session ran to its end: whatever killed an earlier run did not kill this one
    if new_commit:
        data["idle_runs"] = 0
        if data["parked"] and data["reason"] == "idle":
            data["parked"], data["reason"] = False, ""
            _note_lifted(card)
        _write_attempts(path, data)
        return 0, False
    parked_now = at_cap("idle", data["idle_runs"]) and not data["parked"]
    if parked_now:
        data["parked"], data["reason"] = True, "idle"
    _write_attempts(path, data)
    return data["idle_runs"], parked_now


def note_no_ask(card: int, pr: int) -> None:
    """The worker's last run on this pull request ended on a NEEDS-PERSON that asks for nothing (#789): its next
    rework is a review round (`no_ask_on`), not a fix."""
    path = _attempts(card)
    data = _read_attempts(path)
    data["no_ask"] = int(pr)
    _write_attempts(path, data)


def no_ask_on(card: int, pr: int) -> bool:
    return _read_attempts(_attempts(card))["no_ask"] == int(pr)


def note_rework(card: int, pr: int, review: bool = True) -> int:
    """Count one rework started on this pull request — a review round when the reviewer asked for changes
    (`review`), a fix otherwise; returns that count so far, this one included. A rework started clears a pending
    `note_no_ask`: the run it starts sets it again if it ends the same way."""
    path = _attempts(card)
    data = _read_attempts(path)
    kind = "reworks" if review else "fixes"
    data["charged"] = {**(data["charged"] or {"idle": False}), "kind": kind, "pr": int(pr), "no_ask": data["no_ask"]}
    data["no_ask"] = 0
    data[kind][str(int(pr))] = data[kind].get(str(int(pr)), 0) + 1
    _write_attempts(path, data)
    return data[kind][str(int(pr))]


def _refund(data: dict, charged: dict) -> None:
    """Hand back what a launch was charged (`_charged`): its idle run and its rework round or fix."""
    if charged.get("idle"):
        data["idle_runs"] = max(0, data["idle_runs"] - 1)
    if charged.get("kind") and charged.get("pr"):
        counts, pr = data[charged["kind"]], str(charged["pr"])
        counts[pr] = counts.get(pr, 0) - 1
        if counts[pr] <= 0:
            del counts[pr]


def note_no_change(card: int, charged: dict) -> None:
    """A finished rework whose only reason was a Decision, answered with no code change (lunate-lane#104): it is
    no rework round and no idle run. `charged` is what its launch was charged (`attempts(card)["charged"]`, read
    before `note_launched` clears it); that is handed back, as for a launch failure (#1061)."""
    path = _attempts(card)
    data = _read_attempts(path)
    data["died"] = ""  # the session ran to its end
    _refund(data, _charged(charged))
    _write_attempts(path, data)


def rework_rounds(card: int, pr: int) -> int:
    return _read_attempts(_attempts(card))["reworks"].get(str(int(pr)), 0)


def fix_rounds(card: int, pr: int) -> int:
    return _read_attempts(_attempts(card))["fixes"].get(str(int(pr)), 0)


DIED_LIMIT = 160


# --- launches (#1061): a run that fails before its session starts — its worktree cannot be cut because another
#     worktree holds the branch, a fetch fails, the brief cannot be read — is an infra failure, not a worker run.
#     The idle run and the rework round the feeder charged before starting it are handed back, and the reason is
#     kept for the digest's "launch failing: <reason>" until a session starts. The feeder tries it again each tick;
#     after LAUNCH_LIMIT failures in a row (an hour of ticks) the card is parked as "launch failing: <reason>", so
#     one broken setup frees its WIP slot (and its area, unless it has an open pull request) instead of blocking the whole area.

LAUNCH_LIMIT = 6

def note_launched(card: int) -> None:
    """The run's session is about to start: what was charged for it stays spent, and a launch failure is over."""
    path = _attempts(card)
    data = _read_attempts(path)
    if data["charged"] or data["launch"] or data["launch_failures"]:
        data["charged"], data["launch"], data["launch_failures"] = {}, "", 0
        _write_attempts(path, data)


def note_launch_failure(card: int, reason: str) -> int:
    """A run failed by name. If its session never started (what was charged for it is still pending), it is a
    launch failure: the charge is handed back — the idle run, the rework round or fix, a pending no-ask — the
    first line of why is kept, and the failures in a row are counted. Returns that count (this one included), or 0
    when the session ran and it is a death."""
    path = _attempts(card)
    data = _read_attempts(path)
    charged = data["charged"]
    if not charged:
        return 0
    _refund(data, charged)
    if charged["kind"] and charged["pr"]:
        data["no_ask"] = charged["no_ask"]
        release_ejection_rework(charged["pr"])  # its run never started (lunate-lane#115)
    first = next((line.strip() for line in str(reason).splitlines() if line.strip()), "no reason given")
    data["charged"], data["launch"] = {}, first[:DIED_LIMIT]
    data["launch_failures"] += 1
    _write_attempts(path, data)
    return data["launch_failures"]


def note_ref_refused(card: int, charged: dict, reason: str, before: int = 0) -> int:
    """A session the sandbox refused its commit (`ref_write_refused`, lunate-lane#111), or whose build could not
    run (`BUILD_CANNOT_RUN`, lunate-lane#118): the lane's setup failed,
    not the worker, so it is a launch failure though its session ran. `charged` — what its launch was charged, read
    before `note_launched` cleared it — is handed back, with a pending no-ask, and the failures in a row are
    counted with `reason`, continuing `before`: the count `note_launched` cleared when this session started.
    Returns that count, this one included."""
    path = _attempts(card)
    data = _read_attempts(path)
    charged = _charged(charged)
    _refund(data, charged)
    if charged.get("kind") and charged.get("pr"):
        data["no_ask"] = charged["no_ask"]
        release_ejection_rework(charged["pr"])  # the lane, not the worker, stopped it (lunate-lane#115)
    first = next((line.strip() for line in str(reason).splitlines() if line.strip()), REF_REFUSED)
    data["charged"], data["launch"], data["died"] = {}, first[:DIED_LIMIT], ""
    data["launch_failures"] = max(int(before), data["launch_failures"]) + 1
    _write_attempts(path, data)
    return data["launch_failures"]


def launch_info() -> dict:
    """card -> why its last launch failed before a session started, for every card whose last launch did."""
    found = {}
    for path in _listing(common.state_dir("attempts")):
        data = _read_attempts(path)
        if data["launch"]:
            found[int(path.stem)] = data["launch"]
    return found


# A push that fails after the worker made its commits (the mirror copy, the push itself: #1087's shallow
# checkout) is an infra failure too: the commits are in the worktree, the worker did its part. The run is not an
# idle run — the next run on the same unpushed commits makes no new commit, and is not one either — and the reason
# is kept for the digest's "push failing: <reason>" until a push succeeds. After PUSH_LIMIT failed pushes in a row
# the card is parked as "push failing: <reason>", so a broken push frees its WIP slot (and its area, unless it has an open pull request), as a launch does.

PUSH_LIMIT = 6


def note_push_failure(card: int, reason: str, counted_idle: bool, parked_now: bool) -> int:
    """A run whose commits could not be pushed. `counted_idle`: note_run counted it as an idle run (no new commit
    in this run) — handed back; `parked_now`: that count parked the card — lifted. Returns the failed pushes in a
    row, this one included."""
    path = _attempts(card)
    data = _read_attempts(path)
    if counted_idle:
        data["idle_runs"] = max(0, data["idle_runs"] - 1)
    if parked_now and data["parked"] and data["reason"] == "idle":
        data["parked"], data["reason"] = False, ""
    first = next((line.strip() for line in str(reason).splitlines() if line.strip()), "no reason given")
    data["push"], data["died"] = first[:DIED_LIMIT], ""
    data["push_failures"] += 1
    _write_attempts(path, data)
    return data["push_failures"]


def note_pushed(card: int) -> None:
    """The run's commits reached GitHub: a push failure is over."""
    path = _attempts(card)
    data = _read_attempts(path)
    if data["push"] or data["push_failures"]:
        data["push"], data["push_failures"] = "", 0
        _write_attempts(path, data)


def push_info() -> dict:
    """card -> why its last push failed, for every card whose last push did."""
    found = {}
    for path in _listing(common.state_dir("attempts")):
        data = _read_attempts(path)
        if data["push"]:
            found[int(path.stem)] = data["push"]
    return found


def note_death(card: int, reason: str) -> None:
    """A worker run that failed by name (its setup, its push, its finish): the first line of why, for the digest's
    "worker died: <reason>" and `lane.py status`. Cleared when a later run's session reaches its end (note_run)."""
    path = _attempts(card)
    data = _read_attempts(path)
    first = next((line.strip() for line in str(reason).splitlines() if line.strip()), "no reason given")
    data["died"] = first[:DIED_LIMIT]
    _write_attempts(path, data)


def died_info() -> dict:
    """card -> why its last worker run died, for every card whose last run died."""
    found = {}
    for path in _listing(common.state_dir("attempts")):
        data = _read_attempts(path)
        if data["died"]:
            found[int(path.stem)] = data["died"]
    return found


def park(card: int, reason: str, detail: str = "") -> bool:
    """Park the card for `reason` ('idle', 'reworks', 'fixes', 'secret', 'person', 'ready', 'launch', 'push',
    'blocker'), with the words a person reads in the digest (`detail`, for 'person', 'ready', 'launch', 'push' and
    'blocker'). Returns whether it
    was parked just now."""
    path = _attempts(card)
    data = _read_attempts(path)
    if data["parked"]:
        return False
    data["parked"], data["reason"], data["detail"] = True, reason, detail
    _write_attempts(path, data)
    return True


def parked_details() -> dict:
    """card -> why it is parked, for every parked card."""
    found = {}
    for path in _listing(common.state_dir("attempts")):
        data = _read_attempts(path)
        if data["parked"]:
            found[int(path.stem)] = data["reason"] or "idle"
    return found


def attempts(card: int) -> dict:
    """The card's attempts record as read: idle runs, rework rounds per pull request, parked, reason, detail."""
    return _read_attempts(_attempts(card))


def note_fallback(card: int, reason: str) -> None:
    """A Lunate session failed in setup or ended without a commit: the card's next attempt runs on Pi."""
    path = _attempts(card)
    data = _read_attempts(path)
    data["fallback"] = str(reason)[:300]
    _write_attempts(path, data)


def take_fallback(card: int) -> str:
    """The pending fallback reason, cleared as it is taken (one attempt on Pi), or ''."""
    path = _attempts(card)
    data = _read_attempts(path)
    reason = data.get("fallback") or ""
    if reason:
        data["fallback"] = ""
        _write_attempts(path, data)
    return reason


def _session_stats_path() -> pathlib.Path:
    return common.state_dir() / "session-stats.jsonl"


def note_session_stat(**record) -> None:
    """One worker session, for the digest's per-harness line and its per-harness-and-model week: harness, the
    model the session ran on, card, pull request, kind (new / rework / review send-back), new commit or not,
    spend, exit code."""
    line = json.dumps({"at": time.time(), **record}, sort_keys=True)
    try:
        with _session_stats_path().open("a", encoding="utf-8") as out:
            out.write(line + "\n")
    except OSError as exc:
        raise StateError(f"the session statistics {_session_stats_path()} could not be written: {exc}") from exc


def session_stats(since: float = 0.0) -> list[dict]:
    path = _session_stats_path()
    if not path.exists():
        return []
    try:
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    except (OSError, ValueError) as exc:
        raise StateError(f"the session statistics {path} could not be read: {exc}") from exc
    return [row for row in rows if float(row.get("at") or 0) >= since]


def unpark(card: int) -> bool:
    """Remove the card's attempts record — unparked, both counts cleared. Returns whether there was one."""
    path = _attempts(card)
    was_parked = _read_attempts(path)["parked"]  # a record that cannot be read is named, not silently removed
    if not path.exists():
        return False
    if was_parked:
        _note_lifted(card)
    try:
        path.unlink()
    except OSError as exc:
        raise StateError(f"the attempts record {path} could not be removed: {exc}") from exc
    return True


def _read_cards(path: pathlib.Path) -> set:
    if not path.exists():
        return set()
    try:
        return {int(n) for n in json.loads(path.read_text())}
    except (OSError, ValueError, TypeError) as exc:
        raise StateError(f"{path} could not be read: {exc}") from exc


def _write_cards(path: pathlib.Path, cards) -> None:
    tmp = path.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(sorted(int(n) for n in cards)))
        os.replace(tmp, path)
    except OSError as exc:
        raise StateError(f"{path} could not be written: {exc}") from exc


def _note_lifted(card: int) -> None:
    """The lane itself lifted this card's park (`lane.py unpark`, or a new commit lifting an idle park)."""
    path = common.state_dir() / "unparked.json"
    _write_cards(path, _read_cards(path) | {int(card)})


def lifted_by_hand() -> list[int]:
    """Cards parked at the last check that are no longer parked, and that the lane did not unpark itself: their
    attempts record was edited or removed by hand. Updates the check's memory; the first check finds none."""
    seen_path, lifted_path = common.state_dir() / "parked-seen.json", common.state_dir() / "unparked.json"
    first = not seen_path.exists()
    seen, lifted, now = _read_cards(seen_path), _read_cards(lifted_path), set(parked_cards())
    _write_cards(seen_path, now)
    _write_cards(lifted_path, set())
    return [] if first else sorted(seen - now - lifted)


def parked_info() -> dict:
    """card -> (why it is parked, the detail a person reads), for every parked card."""
    found = {}
    for path in _listing(common.state_dir("attempts")):
        data = _read_attempts(path)
        if data["parked"]:
            found[int(path.stem)] = (data["reason"] or "idle", data["detail"])
    return found


def _lane_code() -> pathlib.Path:
    return common.state_dir() / "lane-code.json"


def note_lane_code(behind: int, head: str, origin: str) -> None:
    """What the feeder found on its last tick: how far the lane's own checkout is behind origin (`lane_behind`)."""
    path = _lane_code()
    tmp = path.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps({"behind": int(behind), "head": head, "origin": origin, "at": time.time()}))
        os.replace(tmp, path)
    except OSError as exc:
        raise StateError(f"the lane-code record {path} could not be written: {exc}") from exc


def lane_code() -> dict:
    """The feeder's last lane-code record, or {} when there is none or it cannot be read (the digest only shows it)."""
    try:
        data = json.loads(_lane_code().read_text())
        return {"behind": int(data["behind"]), "head": str(data["head"]), "origin": str(data["origin"]),
                "at": float(data["at"])}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


# --- the pinned .NET SDK (lunate-lane#118): lunate#1176 pinned 11.0.101 with rollForward disable, the Mini had
#     11.0.100, every build answered sdk-not-found, and #1190–#1194 were pushed with no local build. The feeder
#     starts no worker while the SDK global.json pins is not in `~/.dotnet`, and says so once.

ROLL_FORWARD = {"disable": "exact", "patch": "band", "latestpatch": "band", "feature": "minor", "latestfeature": "minor",
                "minor": "major", "latestminor": "major", "major": "any", "latestmajor": "any"}
_SDK_VERSION = re.compile(r"^(\d+)\.(\d+)\.(\d+)(-\S+)?$")


def sdk_pin(cfg: common.Config) -> dict | None:
    """What `global.json` on `origin/<base>` of the product checkout pins: {version, rollForward, allowPrerelease},
    or None when it has no global.json or no sdk.version. Unreadable or malformed is an error, never "no pin"."""
    ref = f"origin/{cfg.base}:global.json"
    try:
        listed = common.git(cfg.checkout, "ls-tree", "--name-only", f"origin/{cfg.base}", "--", "global.json")
        if not listed.strip():
            return None
        text = common.git(cfg.checkout, "show", ref)
    except LaneError as exc:
        raise HarnessError(f"{ref} could not be read: {exc}") from exc
    try:
        sdk = (json.loads(text) or {}).get("sdk") or {}
    except (ValueError, AttributeError) as exc:
        raise HarnessError(f"{ref} is not valid JSON: {exc}") from exc
    if not isinstance(sdk, dict):
        raise HarnessError(f"{ref}: `sdk` is not an object")
    version = str(sdk.get("version") or "").strip()
    if not version:
        return None
    if not _SDK_VERSION.match(version):
        raise HarnessError(f"{ref}: sdk.version {version!r} is not an SDK version")
    roll = str(sdk.get("rollForward") or "latestPatch")
    if roll.lower() not in ROLL_FORWARD:
        raise HarnessError(f"{ref}: rollForward {roll!r} is not one dotnet knows")
    return {"version": version, "rollForward": roll,
            "allowPrerelease": bool(sdk.get("allowPrerelease", "-" in version))}


def installed_sdks(real_home: pathlib.Path | None = None) -> list[str]:
    """The SDK versions `~/.dotnet/dotnet --list-sdks` names; [] when there is no `~/.dotnet/dotnet`. It runs no
    project code: `--list-sdks` reads only the install, from the state folder (no global.json there)."""
    root = dotnet_root(real_home)
    binary = root / "dotnet"
    if not binary.exists():
        return []
    env = {"PATH": f"{root}{os.pathsep}{DEFAULT_PATH}", "HOME": str(real_home or pathlib.Path.home()),
           "DOTNET_ROOT": str(root), "DOTNET_CLI_TELEMETRY_OPTOUT": "1", "DOTNET_NOLOGO": "1",
           "DOTNET_SKIP_FIRST_TIME_EXPERIENCE": "1"}
    try:
        done = subprocess.run([str(binary), "--list-sdks"], cwd=str(common.state_dir()), env=env,
                              capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HarnessError(f"`{binary} --list-sdks` could not run ({exc.__class__.__name__}: {exc})") from exc
    if done.returncode != 0:
        raise HarnessError(f"`{binary} --list-sdks` exited {done.returncode}: {(done.stderr or done.stdout).strip()[:200]}")
    return [line.split()[0] for line in done.stdout.splitlines() if line.strip()]


def _sdk_key(version: str) -> tuple | None:
    match = _SDK_VERSION.match(version)
    if not match:
        return None
    major, minor, patch = (int(match[i]) for i in (1, 2, 3))
    return major, minor, patch // 100, patch % 100, match[4] or ""


def sdk_satisfies(pin: dict, installed: list[str]) -> bool:
    """Whether dotnet would pick an installed SDK for `pin` (global.json's rollForward: `disable` the exact version;
    `patch`/`latestPatch` its feature band, at or above its patch; `feature` its major.minor; `minor` its major;
    `major` anything at or above it). A prerelease is taken only with allowPrerelease, or as the exact pin."""
    want = _sdk_key(pin["version"])
    scope = ROLL_FORWARD[pin["rollForward"].lower()]
    for version in installed:
        have = _sdk_key(version)
        if have is None:
            continue
        if version == pin["version"]:
            return True
        if scope == "exact" or (have[4] and not pin["allowPrerelease"]):
            continue
        same = {"band": 3, "minor": 2, "major": 1, "any": 0}[scope]
        if have[:same] == want[:same] and have[:4] >= want[:4]:
            return True
    return False


def sdk_missing(cfg: common.Config, real_home: pathlib.Path | None = None) -> str:
    """The SDK version global.json pins when `~/.dotnet` cannot satisfy it, else "" (also when nothing is pinned).
    Raises HarnessError when the pin or the install cannot be read."""
    pin = sdk_pin(cfg)
    if pin is None or sdk_satisfies(pin, installed_sdks(real_home)):
        return ""
    return pin["version"]


def _sdk_record() -> pathlib.Path:
    return common.state_dir() / "sdk-missing.json"


def sdk_reported() -> str:
    """The missing SDK version the feeder last reported, or "" (none, or it is installed again)."""
    try:
        return str(json.loads(_sdk_record().read_text()).get("version") or "")
    except FileNotFoundError:
        return ""
    except (OSError, ValueError, AttributeError) as exc:
        raise StateError(f"the SDK record {_sdk_record()} could not be read: {exc}") from exc


def note_sdk_missing(version: str) -> None:
    """Record the missing SDK the feeder reported ("" clears it), so it is reported once, not every tick."""
    path = _sdk_record()
    try:
        if not version:
            path.unlink(missing_ok=True)
            return
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"version": version, "at": time.time()}))
        os.replace(tmp, path)
    except OSError as exc:
        raise StateError(f"the SDK record {path} could not be written: {exc}") from exc


PARKED_WHY = {"idle": "runs with no new commit", "reworks": "rework rounds used up",
              "fixes": "fix reworks used up",
              "secret": "secret-shaped text in a push", "person": "needs a person",
              "ready": "CI never ran it as ready", "manual": "parked by hand", "launch": "launch failing",
              "push": "push failing", "blocker": "same blocker 3×"}


def parked_line(why) -> str:
    """One parked card's reason: the kind, and for a person's decision or a failed ready run, the words why."""
    reason, detail = why if isinstance(why, tuple) else (why, "")
    text = PARKED_WHY.get(reason, reason)
    return f"{text}: {detail}" if detail else text


def parked_cards() -> frozenset:
    """Cards the feeder must not start again until a person deletes their attempts record."""
    return frozenset(parked_details())
