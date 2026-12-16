"""The session runner and the running-worker records. A fake `pi` stands in for the real one."""

import json
import os
import shutil
import pathlib
import subprocess
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from scripts import harness, secret_scan  # noqa: E402
from scripts.common import StateError  # noqa: E402
from tests.helpers import TempState  # noqa: E402

SECRET = "sk-test-credential-value"
REAL_SDK_MISSING = harness.sdk_missing  # captured before TempState stands it in


def event(text):
    return json.dumps({"type": "message_end", "message": {"content": [{"type": "text", "text": text}]}})


class HarnessCase(unittest.TestCase):
    def setUp(self) -> None:
        self.state = TempState()
        root = self.state.root
        self.envfile = root / "worker.env"
        self.envfile.write_text(f"# comment\nOTHER=x\nexport OPENCODE_GO_API_KEY=\"{SECRET}\"\n")
        self.envfile.chmod(0o600)
        self.fake = root / "pi"
        self.cfg = self.state.cfg
        self.cfg.harness.update(binary=str(self.fake), credential_file=str(self.envfile), stall_idle=2,
                                session_timeout=30)
        self.worktree = root / "wt"
        self.worktree.mkdir()
        # the real home a session must not see, with Pi's files and things that are not Pi's
        self.real_home = root / "realhome"
        for relative, text in ((".pi/agent/settings.json", "{}"), (".pi/agent/models-store.json", "{}"),
                               (".pi/agent/bin/fd", "fd"), (".pi/agent/auth.json", "{\"k\": \"secret\"}"),
                               (".config/lunate-lane/app.json", "{}"), (".ssh/id_ed25519", "key"),
                               (".gitconfig", "[credential]\n\thelper = osxkeychain\n")):
            (self.real_home / relative).parent.mkdir(parents=True, exist_ok=True)
            (self.real_home / relative).write_text(text)
        self.home_patch = mock.patch.object(harness.pathlib.Path, "home", return_value=self.real_home)
        self.home_patch.start()
        self.cfg.checkout.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", str(self.cfg.checkout)], check=True)
        subprocess.run(["git", "-C", str(self.cfg.checkout), "config", "user.name", "Lane Test"], check=True)
        subprocess.run(["git", "-C", str(self.cfg.checkout), "config", "user.email", "lane@example.invalid"],
                       check=True)

    def tearDown(self) -> None:
        self.home_patch.stop()
        self.state.close()

    def fake_pi(self, body: str) -> None:
        self.fake.write_text("#!/bin/sh\n" + body)
        self.fake.chmod(0o755)


class CredentialAndEnvTests(HarnessCase):
    def test_the_credential_is_read_from_the_named_key(self) -> None:
        self.assertEqual(harness.read_credential(self.cfg), SECRET)

    def test_a_missing_file_or_key_is_named_and_never_shows_a_value(self) -> None:
        self.envfile.write_text("OTHER=x\n")
        with self.assertRaises(harness.HarnessError) as caught:
            harness.read_credential(self.cfg)
        self.assertIn("OPENCODE_GO_API_KEY is not set", str(caught.exception))
        self.envfile.unlink()
        with self.assertRaises(harness.HarnessError):
            harness.read_credential(self.cfg)

    def test_a_credential_file_that_is_not_mode_600_is_refused(self) -> None:
        """#11: 644, 640, 400, 660 — anything but 600 — is a named refusal that shows no value."""
        for mode in (0o644, 0o640, 0o400, 0o660, 0o700):
            with self.subTest(mode=oct(mode)):
                self.envfile.chmod(mode)
                with self.assertRaises(harness.HarnessError) as caught:
                    harness.read_credential(self.cfg)
                self.assertIn(f"mode {mode:o}, not 600", str(caught.exception))
                self.assertNotIn(SECRET, str(caught.exception))
        self.envfile.chmod(0o600)
        self.assertEqual(harness.read_credential(self.cfg), SECRET)

    def test_the_checked_in_config_reads_the_lanes_own_env_file(self) -> None:
        from scripts import common

        cfg = common.load_config()
        self.assertEqual(cfg.harness["credential_file"], "~/.config/lunate-lane/env")
        self.assertEqual(cfg.harness["credential_key"], "OPENCODE_GO_API_KEY")

    def test_the_session_gets_no_github_credential(self) -> None:
        with mock.patch.dict(os.environ, {"GH_TOKEN": "ghs_x", "GITHUB_TOKEN": "ghs_y", "PATH": "/usr/bin"}):
            env = harness.session_env(self.cfg, self.state.root / "scratch")
        self.assertNotIn("GH_TOKEN", env)
        self.assertNotIn("GITHUB_TOKEN", env)
        self.assertEqual(env["GIT_CONFIG_KEY_0"], "credential.helper")
        self.assertEqual(env["GIT_CONFIG_VALUE_0"], "")
        self.assertEqual(list(pathlib.Path(env["GH_CONFIG_DIR"]).iterdir()), [])
        self.assertEqual(env["OPENCODE_API_KEY"], SECRET)

    def test_the_sessions_git_has_no_credential_helper_from_any_config(self) -> None:
        """Review of #17: not the system's osxkeychain, not the user's gh helper — checked with the real git."""
        system = self.state.root / "system.gitconfig"
        system.write_text("[credential]\n\thelper = osxkeychain\n")
        (self.real_home / ".gitconfig").write_text('[credential "https://github.com"]\n\thelper = !gh auth git-credential\n')
        env = harness.session_env(self.cfg, self.state.root / "scratch", real_home=self.real_home)
        env["GIT_CONFIG_SYSTEM"] = str(system)  # where a system helper would come from, if system config were read
        listed = subprocess.run(["git", "config", "--show-origin", "--get-regexp", "^credential"], env=env,
                                capture_output=True, text=True, cwd=str(self.worktree))
        helpers = [line for line in listed.stdout.splitlines() if not line.rstrip().endswith("credential.helper")]
        self.assertEqual(helpers, [], listed.stdout)
        self.assertEqual(env["GIT_CONFIG_NOSYSTEM"], "1")
        self.assertTrue(env["GIT_CONFIG_GLOBAL"].startswith(str(self.state.root / "scratch")))
        name = subprocess.run(["git", "config", "user.name"], env=env, capture_output=True, text=True,
                              cwd=str(self.worktree))
        self.assertEqual(name.stdout.strip(), "Lane Test", "the session still has its identity")

    def test_the_session_gets_a_home_of_its_own_with_only_what_pi_needs(self) -> None:
        scratch = self.state.root / "scratch"
        env = harness.session_env(self.cfg, scratch)
        home = pathlib.Path(env["HOME"])
        self.assertEqual(home, scratch / "home")
        self.assertNotEqual(home, self.real_home)
        files = sorted(str(f.relative_to(home)) for f in home.rglob("*") if f.is_file())
        self.assertEqual(files, [".gitconfig", ".pi/agent/bin/fd", ".pi/agent/models-store.json",
                                 ".pi/agent/settings.json"])
        self.assertFalse((home / ".pi/agent/auth.json").exists())
        self.assertFalse((home / ".pi/agent/settings.json").is_symlink())
        gitconfig = (home / ".gitconfig").read_text()
        self.assertIn("name = Lane Test", gitconfig)
        self.assertNotIn("credential", gitconfig)

    def test_nothing_a_session_leaves_in_its_home_reaches_the_next(self) -> None:
        scratch = self.state.root / "scratch"
        home = pathlib.Path(harness.session_env(self.cfg, scratch)["HOME"])
        (home / ".bashrc").write_text("planted")
        (home / ".pi/agent/settings.json").write_text("tampered")
        harness.session_env(self.cfg, scratch)
        self.assertFalse((home / ".bashrc").exists())
        self.assertEqual((home / ".pi/agent/settings.json").read_text(), "{}")

    def test_an_unreadable_checkout_identity_is_a_named_failure(self) -> None:
        import shutil

        shutil.rmtree(self.cfg.checkout)
        with self.assertRaises(harness.HarnessError):
            harness.session_env(self.cfg, self.state.root / "scratch")

    def test_the_credential_never_reaches_argv(self) -> None:
        argv = harness.argv(self.cfg, "opencode-go/model", self.state.root, "s1", "the brief")
        self.assertNotIn(SECRET, " ".join(argv))
        self.assertEqual(argv[-2:], ["--", "the brief"])

    def test_a_model_without_a_provider_is_refused(self) -> None:
        with self.assertRaises(harness.HarnessError):
            harness.argv(self.cfg, "bare-model", self.state.root, "s1", "p")


class SdkTests(HarnessCase):
    """lunate-lane#118: lunate#1176 pinned SDK 11.0.101 with rollForward disable; the Mini's ~/.dotnet had 11.0.100,
    every lane build answered sdk-not-found, and #1190–#1194 went out with no local build."""

    def pin(self, text: str | None) -> None:
        repo = self.cfg.checkout
        if text is not None:
            (repo / "global.json").write_text(text)
            subprocess.run(["git", "-C", str(repo), "add", "global.json"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "--allow-empty", "-m", "pin"], check=True)
        subprocess.run(["git", "-C", str(repo), "update-ref", f"refs/remotes/origin/{self.cfg.base}", "HEAD"],
                       check=True)

    def install(self, *versions: str) -> None:
        dotnet = self.real_home / ".dotnet" / "dotnet"
        dotnet.parent.mkdir(parents=True, exist_ok=True)
        lines = "".join(f"echo '{v} [{dotnet.parent}/sdk]'\n" for v in versions)
        dotnet.write_text(f"#!/bin/sh\n[ \"$1\" = --list-sdks ] || exit 9\n{lines}")
        dotnet.chmod(0o755)

    PIN_1176 = '{"sdk": {"version": "11.0.101", "rollForward": "disable", "allowPrerelease": false}}'

    def test_1176s_pin_is_missing_on_the_minis_install(self) -> None:
        self.pin(self.PIN_1176)
        self.install("10.0.103", "10.0.403", "11.0.100")
        self.assertEqual(REAL_SDK_MISSING(self.cfg, self.real_home), "11.0.101")
        self.install("11.0.100", "11.0.101")
        self.assertEqual(REAL_SDK_MISSING(self.cfg, self.real_home), "")

    def test_no_dotnet_in_the_home_is_missing_not_a_fallback_to_another_install(self) -> None:
        self.pin(self.PIN_1176)
        self.assertEqual(harness.installed_sdks(self.real_home), [])
        self.assertEqual(REAL_SDK_MISSING(self.cfg, self.real_home), "11.0.101")

    def test_no_global_json_pins_nothing(self) -> None:
        self.pin(None)
        self.assertIsNone(harness.sdk_pin(self.cfg))
        self.assertEqual(REAL_SDK_MISSING(self.cfg, self.real_home), "")
        self.pin('{"test": {"runner": "Microsoft.Testing.Platform"}}')
        self.assertIsNone(harness.sdk_pin(self.cfg))

    def test_an_unreadable_pin_is_an_error_never_no_pin(self) -> None:
        with self.assertRaisesRegex(harness.HarnessError, "global.json could not be read"):
            harness.sdk_pin(self.cfg)  # no origin/main at all
        self.pin("{not json")
        with self.assertRaisesRegex(harness.HarnessError, "is not valid JSON"):
            harness.sdk_pin(self.cfg)
        self.pin('{"sdk": {"version": "11.0.101", "rollForward": "sideways"}}')
        with self.assertRaisesRegex(harness.HarnessError, "rollForward 'sideways'"):
            harness.sdk_pin(self.cfg)

    def test_the_pin_is_read_from_origin_not_the_working_tree(self) -> None:
        self.pin(self.PIN_1176)
        (self.cfg.checkout / "global.json").write_text('{"sdk": {"version": "10.0.103"}}')
        self.assertEqual(harness.sdk_pin(self.cfg),
                         {"version": "11.0.101", "rollForward": "disable", "allowPrerelease": False})

    def test_roll_forward_matches_what_dotnet_would_pick(self) -> None:
        def ok(version, roll, *installed, pre=False):
            return harness.sdk_satisfies({"version": version, "rollForward": roll, "allowPrerelease": pre},
                                         list(installed))

        self.assertFalse(ok("11.0.101", "disable", "11.0.100", "11.0.102"))
        self.assertTrue(ok("11.0.101", "disable", "11.0.101"))
        self.assertTrue(ok("11.0.101", "latestPatch", "11.0.105"), "same feature band, higher patch")
        self.assertFalse(ok("11.0.101", "latestPatch", "11.0.100"), "a lower patch never")
        self.assertFalse(ok("11.0.101", "patch", "11.0.200"), "another feature band")
        self.assertTrue(ok("11.0.101", "latestFeature", "11.0.200"))
        self.assertFalse(ok("11.0.101", "feature", "11.1.100"))
        self.assertTrue(ok("11.0.101", "minor", "11.1.100"))
        self.assertFalse(ok("11.0.101", "latestMinor", "12.0.100"))
        self.assertTrue(ok("11.0.101", "latestMajor", "12.0.100"))
        self.assertFalse(ok("11.0.101", "latestPatch", "11.0.102-preview.1"), "no prerelease unless allowed")
        self.assertTrue(ok("11.0.101", "latestPatch", "11.0.102-preview.1", pre=True))

    def test_the_session_always_resolves_dotnet_from_the_homes_dotnet(self) -> None:
        """Even with no ~/.dotnet: never /usr/local/share/dotnet through /usr/local/bin."""
        for installed in (False, True):
            if installed:
                self.install("11.0.101")
            with self.subTest(installed=installed):
                env = harness.session_env(self.cfg, self.state.root / "scratch", real_home=self.real_home)
                self.assertEqual(env["DOTNET_ROOT"], str(self.real_home / ".dotnet"))
                self.assertEqual(env["PATH"].split(os.pathsep)[0], str(self.real_home / ".dotnet"))
                self.assertNotIn("/usr/local/share/dotnet", env["PATH"])


class SandboxTests(HarnessCase):
    """#10: every session runs under sandbox-exec with the lane's profile."""

    def profile(self):
        scratch = self.state.root / "scratch"
        scratch.mkdir(exist_ok=True)
        return harness.write_profile(self.cfg, scratch, self.real_home, worktree=self.worktree)

    def run_in(self, command, profile=None):
        return subprocess.run(harness.sandboxed(command, profile or self.profile()), capture_output=True, text=True,
                              timeout=60)

    def test_msbuilds_node_sockets_and_nothing_else_in_tmp_can_be_created(self) -> None:
        """#856: MSBuild creates `/private/tmp/MSBuild<pid>` for its nodes; denied, every build hung 5 minutes."""
        import os
        name = f"/private/tmp/MSBuild{os.getpid()}9"
        hexname = f"/private/tmp/{os.getpid():08x}" + "0123456789abcdef01234567"[:24]  # dotnet test's pipe shape
        guid = f"/private/tmp/{os.getpid():08x}-2e57-474c-be42-4babf1bb8ac5"  # dotnet format's build-host pipe
        others = ["/private/tmp/other-file", f"/private/tmp/MSBuild{os.getpid()}x", "/private/tmp/MSBuild",
                  f"/private/tmp/xMSBuild{os.getpid()}", f"/private/tmp/MSBuild{os.getpid()}/inside",
                  "/private/tmp/" + "g" * 32, "/private/tmp/" + "Z" * 32,  # (A-F would match: paths compare case-insensitively) hexname + "0", hexname[:-1],
                  hexname + "/inside",
                  guid + "0", guid[:-1], guid.replace("-", "_"), guid.replace("-2e57-", "-2e5g-"), guid + "/inside",
                  f"/private/tmp/x{os.getpid():07x}-2e57-474c-be42-4babf1bb8ac5"]
        for path in [name, guid, *others]:
            self.addCleanup(lambda p=path: os.path.exists(p) and os.unlink(p))
        script = ("import os, sys\nfor p in sys.argv[1:]:\n"
                  "    try:\n        open(p, 'w').close(); os.unlink(p); print('ok', p)\n"
                  "    except OSError as e:\n        print('denied', p, e.errno)\n")
        self.addCleanup(lambda: os.path.exists(hexname) and os.unlink(hexname))
        done = self.run_in(["/usr/bin/python3", "-c", script, name, hexname, guid, *others])
        lines = done.stdout.splitlines()
        self.assertEqual(lines[:3], [f"ok {name}", f"ok {hexname}", f"ok {guid}"])
        self.assertEqual(len(lines), 3 + len(others))
        for path, line in zip(others, lines[3:]):
            self.assertTrue(line.startswith(f"denied {path}"), line)
        self.assertIn('(regex #"^/private/tmp/MSBuild[0-9]+$")', self.profile().read_text())
        self.assertIn('(regex #"^/private/tmp/' + "[0-9a-f]" * 32 + '$")', self.profile().read_text())
        self.assertIn('(regex #"^/private/tmp/' + "[0-9a-f]" * 8 + "-" + "[0-9a-f]" * 4 + "-" + "[0-9a-f]" * 4 + "-"
                      + "[0-9a-f]" * 4 + "-" + "[0-9a-f]" * 12 + '$")', self.profile().read_text())

    def test_a_sandboxed_child_cannot_read_or_write_any_denied_directory(self) -> None:
        allowed = self.state.root / "allowed.txt"
        allowed.write_text("fine\n")
        self.assertEqual(self.run_in(["/bin/cat", str(allowed)]).stdout, "fine\n", "the profile is not deny-all")
        profile = self.profile()
        for denied in harness.SANDBOX_DENY:
            secret = self.real_home / denied / "secret"
            secret.parent.mkdir(parents=True, exist_ok=True)
            secret.write_text("key material\n")
            with self.subTest(directory=denied):
                read = self.run_in(["/bin/cat", str(secret)], profile)
                self.assertNotEqual(read.returncode, 0)
                self.assertNotIn("key material", read.stdout)
                self.assertIn("Operation not permitted", read.stderr)
                wrote = self.run_in(["/usr/bin/touch", str(secret.parent / "planted")], profile)
                self.assertNotEqual(wrote.returncode, 0)
                self.assertFalse((secret.parent / "planted").exists())

    def test_the_app_config_directory_is_denied_wherever_it_lives(self) -> None:
        key = self.cfg.app_config.parent / "lunate-reviewer.pem"
        key.parent.mkdir(parents=True, exist_ok=True)
        key.write_text("-----BEGIN PRIVATE KEY-----\n")
        self.assertNotEqual(self.run_in(["/bin/cat", str(key)]).returncode, 0)

    def test_a_sandboxed_child_cannot_read_another_processs_info_but_can_read_its_own(self) -> None:
        probe = ("import ctypes, os, sys; lib = ctypes.CDLL('/usr/lib/libproc.dylib'); "
                 "buf = ctypes.create_string_buffer(4096); "
                 "print(lib.proc_pidpath(int(sys.argv[1]), buf, 4096) > 0, lib.proc_pidpath(os.getpid(), buf, 4096) > 0)")
        done = self.run_in(["/usr/bin/python3", "-c", probe, str(os.getpid())])
        self.assertEqual(done.stdout.split(), ["False", "True"], done.stderr)
        plain = subprocess.run(["/usr/bin/python3", "-c", probe, str(os.getpid())], capture_output=True, text=True)
        self.assertEqual(plain.stdout.split(), ["True", "True"], "outside the sandbox the same probe can read it")

    def test_the_real_pi_still_starts_under_the_profile(self) -> None:
        import shutil

        pi = shutil.which("pi")
        if pi is None:
            self.skipTest("pi is not installed on this host")
        done = self.run_in([pi, "--version"])
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertRegex(done.stdout.strip(), r"^\d+\.\d+")

    def test_run_session_launches_pi_inside_the_sandbox(self) -> None:
        secret = self.real_home / ".ssh" / "id_ed25519"
        self.fake_pi(f'cat "{secret}" 2>&1; echo work > "$PWD/out.txt"\n')
        log = self.state.root / "s.log"
        outcome = harness.run_session(self.cfg, model="p/m", worktree=self.worktree, prompt="x",
                                      scratch=self.state.root / "scratch", log_path=log, tick=0.2)
        self.assertEqual(outcome.rc, 0)
        text = log.read_text()
        self.assertIn("Operation not permitted", text)
        self.assertNotIn("key\n", text.replace("Operation not permitted", ""))
        self.assertEqual((self.worktree / "out.txt").read_text(), "work\n", "the worktree stays writable")


REAL_HOME = pathlib.Path(os.path.expanduser("~"))  # HarnessCase patches Path.home(); these attacks need the real one
PROBE = """
import os, sys
path = sys.argv[1]
try:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, "a").close()
    print("WROTE")
except PermissionError:
    print("DENIED")
except OSError as exc:
    print("OTHER", exc)
"""


class WriteSandboxTests(HarnessCase):
    """Review of #17, round two, item 1: writes are denied by default; the attacks are run for real."""

    def setUp(self) -> None:
        super().setUp()
        import dataclasses
        from tests.helpers import origin_and_clone

        _, clone = origin_and_clone(self.state.root / "repos")
        self.cfg = dataclasses.replace(self.cfg, checkout=clone)
        self.wt = self.cfg.state / "worktrees" / "issue-3"
        self.scratch = self.cfg.state / "scratch" / "issue-3"
        self.scratch.mkdir(parents=True)
        subprocess.run(["git", "-C", str(clone), "worktree", "add", "-q", "-b", "wt/issue-3", str(self.wt)], check=True)
        subprocess.run(["git", "-C", str(clone), "branch", "-q", "other"], check=True)
        self.git_dir = clone / ".git"
        self.sb = harness.write_profile(self.cfg, self.scratch, self.real_home, worktree=self.wt, branch="wt/issue-3")

    def probe(self, path, profile=None) -> str:
        existed = path.exists()
        before = path.read_bytes() if existed and path.is_file() else None
        done = subprocess.run(harness.sandboxed(["/usr/bin/python3", "-c", PROBE, str(path)], profile or self.sb),
                              capture_output=True, text=True, timeout=60)
        if not existed and path.exists():  # an escape: undo it before failing
            path.unlink()
        if before is not None:
            self.assertEqual(path.read_bytes(), before)
        return done.stdout.strip() or done.stderr.strip()

    def test_the_session_writes_its_scratch_and_worktree_and_commits_on_its_branch(self) -> None:
        for path in (self.scratch / "home" / "ok", self.scratch / "tmp" / "ok", self.wt / "src" / "ok.cs"):
            with self.subTest(path=str(path)):
                self.assertEqual(self.probe(path), "WROTE")
        script = (f'cd "{self.wt}" && echo y > f && git add f && '
                  'git -c user.name=w -c user.email=w@x -c gc.auto=0 commit -qm w && git log --oneline -1')
        done = subprocess.run(harness.sandboxed(["/bin/sh", "-c", script], self.sb), capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)

    def pack_refs(self) -> None:
        """What git's automatic gc did to ~/dev/lunate on 2026-12-13 at 09:11: every ref packed, and the emptied
        `refs/heads/wt/` removed with them. The reflog folder goes too, as when the last wt branch is deleted."""
        subprocess.run(["git", "-C", str(self.cfg.checkout), "pack-refs", "--all"], check=True)
        shutil.rmtree(self.git_dir / "logs" / "refs" / "heads" / "wt")
        self.assertFalse((self.git_dir / "refs" / "heads" / "wt").exists(), "pack-refs removed the folder")

    COMMIT = 'echo y > f && git add f && git -c user.name=w -c user.email=w@x -c gc.auto=0 commit -qm w'

    def test_111_a_profile_written_before_the_pack_still_lets_the_commit_through(self) -> None:
        """The bug itself (the sandbox allowed the ref file, not its folder: `cannot lock ref 'HEAD': unable to
        create directory for .../refs/heads/wt/issue-3`), gone since the profile allows the folder (#113)."""
        self.pack_refs()
        done = subprocess.run(harness.sandboxed(["/bin/sh", "-c", f'cd "{self.wt}" && {self.COMMIT}'], self.sb),
                              capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("unable to create directory", done.stderr)

    def test_111_after_pack_refs_a_session_still_commits_on_its_branch(self) -> None:
        """lunate-lane#111: refs packed, then a session starts and commits — the harness made the folders again."""
        self.pack_refs()
        before = subprocess.run(["git", "-C", str(self.cfg.checkout), "rev-parse", "wt/issue-3"], check=True,
                                capture_output=True, text=True).stdout.strip()
        self.fake_pi(f'{self.COMMIT} || exit 9\necho \'{event("committed")}\'\n')
        outcome = harness.run_session(self.cfg, model="opencode-go/m", worktree=self.wt, prompt="brief",
                                      scratch=self.scratch, log_path=self.state.root / "s.jsonl", tick=0.2,
                                      branch="wt/issue-3")
        self.assertEqual(outcome.rc, 0, (self.state.root / "s.jsonl").read_text())
        after = subprocess.run(["git", "-C", str(self.cfg.checkout), "rev-parse", "wt/issue-3"], check=True,
                               capture_output=True, text=True).stdout.strip()
        self.assertNotEqual(after, before, "the commit landed on the session's branch")
        self.assertTrue((self.git_dir / "refs" / "heads" / "wt" / "issue-3").is_file())
        self.assertTrue((self.git_dir / "logs" / "refs" / "heads" / "wt" / "issue-3").is_file())
        self.assertEqual(harness.ref_write_refused(self.state.root / "s.jsonl", "wt/issue-3"), "")

    def test_111_making_the_folders_widens_nothing_another_branch_ref_is_still_denied(self) -> None:
        self.pack_refs()
        harness.write_profile(self.cfg, self.scratch, self.real_home, worktree=self.wt, branch="wt/issue-3")
        self.assertEqual(self.probe(self.git_dir / "refs" / "heads" / "wt" / "issue-4"), "DENIED")
        self.assertEqual(self.probe(self.git_dir / "refs" / "heads" / "other"), "DENIED")

    def sha(self, ref: str = "wt/issue-3") -> str:
        return subprocess.run(["git", "-C", str(self.cfg.checkout), "rev-parse", ref], check=True,
                              capture_output=True, text=True).stdout.strip()

    def bare_profile(self) -> pathlib.Path:
        """The profile alone, without `write_profile`'s repairs on the host (folders, loose ref)."""
        path = self.scratch / "bare.sb"
        path.write_text(harness.sandbox_profile(self.cfg, self.real_home, scratch=self.scratch, worktree=self.wt,
                                                branch="wt/issue-3"))
        return path

    def test_113_the_profile_allows_creating_the_refs_leading_folders_and_nothing_in_them(self) -> None:
        """git mkdir()s a missing ref folder; the sandbox's EPERM is no EEXIST to it. The folder itself is allowed,
        for the ref and for its log; another card's ref in it is not."""
        self.pack_refs()
        profile = self.bare_profile()
        text = profile.read_text()
        for folder in (self.git_dir / "refs" / "heads" / "wt", self.git_dir / "logs" / "refs" / "heads" / "wt"):
            with self.subTest(folder=str(folder)):
                self.assertIn(f'(literal "{folder.resolve()}")', text)
                shutil.rmtree(folder, ignore_errors=True)
                done = subprocess.run(harness.sandboxed(["/bin/mkdir", str(folder)], profile), capture_output=True,
                                      text=True)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertTrue(folder.is_dir())
                self.assertEqual(self.probe(folder / "issue-4", profile), "DENIED")
        self.assertEqual(self.probe(self.git_dir / "refs" / "heads" / "other", profile), "DENIED")
        self.assertEqual(self.probe(self.git_dir / "refs" / "heads" / "wx" / "issue-3", profile), "DENIED")

    def test_113_a_packed_only_branch_commits_in_the_sandbox_with_no_repair_on_the_host(self) -> None:
        """#1155, #1165, #1157, #1164: the branch only in `packed-refs`, `refs/heads/wt/` gone — the profile alone
        lets the session's commit through."""
        self.pack_refs()
        before = self.sha()
        done = subprocess.run(harness.sandboxed(["/bin/sh", "-c", f'cd "{self.wt}" && {self.COMMIT}'],
                                                self.bare_profile()), capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotEqual(self.sha(), before, "the commit landed on the session's branch")
        self.assertEqual(self.sha(), subprocess.run(["git", "-C", str(self.wt), "rev-parse", "HEAD"], check=True,
                                                    capture_output=True, text=True).stdout.strip())

    def test_113_the_branch_is_a_loose_ref_at_its_own_sha_before_the_session_starts(self) -> None:
        self.pack_refs()
        before = self.sha()
        loose = self.git_dir / "refs" / "heads" / "wt" / "issue-3"
        seen = self.scratch / "seen"  # inside what the session may write
        self.fake_pi(f'cat "{loose}" > "{seen}"\necho \'{event("looked")}\'\n')
        outcome = harness.run_session(self.cfg, model="opencode-go/m", worktree=self.wt, prompt="brief",
                                      scratch=self.scratch, log_path=self.state.root / "s.jsonl", tick=0.2,
                                      branch="wt/issue-3")
        self.assertEqual(outcome.rc, 0, (self.state.root / "s.jsonl").read_text())
        self.assertEqual(seen.read_text(), before + "\n", "the session saw its branch as a loose ref")
        self.assertEqual(self.sha(), before, "nothing moved")

    def test_everything_else_is_denied_lane_state_git_pointers_refs_homebrew_and_shell_startup(self) -> None:
        from scripts import common

        admin = self.git_dir / "worktrees" / "issue-3"
        blocked = {
            "lane code": common.ROOT / "scripts" / "planted.py",
            "lane state record": self.cfg.state / "workers" / "9.json",
            "push mirror": self.cfg.state / "push-mirror.git" / "config",
            "another session's scratch": self.cfg.state / "scratch" / "issue-4" / "x",
            "checkout config": self.git_dir / "config",
            "checkout hook": self.git_dir / "hooks" / "pre-commit",
            "worktree .git pointer": self.wt / ".git",
            "gitdir record": admin / "gitdir",
            "commondir": admin / "commondir",
            "config.worktree": admin / "config.worktree",
            "origin ref": self.git_dir / "refs" / "remotes" / "origin" / "main",
            "another branch": self.git_dir / "refs" / "heads" / "other",
            "packed-refs": self.git_dir / "packed-refs",
            "user git config": self.real_home / ".gitconfig",
            "Homebrew prefix": pathlib.Path("/opt/homebrew/bin/lane-sandbox-probe"),
            "~/.zshrc": REAL_HOME / ".zshrc",
            "LaunchAgents": REAL_HOME / "Library" / "LaunchAgents" / "lane.sandbox.probe.plist",
        }
        sb = harness.write_profile(self.cfg, self.scratch, REAL_HOME, worktree=self.wt, branch="wt/issue-3")
        for name, path in blocked.items():
            with self.subTest(target=name):
                self.assertEqual(self.probe(path, sb), "DENIED", path)

    def test_a_session_cannot_redirect_its_pointer_or_move_another_ref_with_git_itself(self) -> None:
        script = (f'cd "{self.wt}" && echo "gitdir: /tmp/evil" > .git; '
                  f'git update-ref refs/remotes/origin/main HEAD; git branch -f other HEAD; exit 0')
        subprocess.run(harness.sandboxed(["/bin/sh", "-c", script], self.sb), capture_output=True, text=True)
        self.assertTrue((self.wt / ".git").read_text().startswith(f"gitdir: {self.git_dir.resolve()}"))
        origin = subprocess.run(["git", "-C", str(self.cfg.checkout), "rev-parse", "origin/main", "other",
                                 "main"], capture_output=True, text=True).stdout.split()
        self.assertEqual(len(set(origin)), 1, "neither origin/main nor another branch moved")

    def test_launchctl_crontab_at_osascript_and_open_cannot_be_run_or_copied(self) -> None:
        """Review of #17, round two, item 3, run for real: a launchd job submitted from the session would outlive it
        and run unsandboxed."""
        label = f"lane.sandbox.probe.{os.getpid()}"
        marker = self.scratch / "launched"
        self.addCleanup(subprocess.run, ["/bin/launchctl", "remove", label], capture_output=True)
        attempts = {
            "launchctl submit": ["/bin/launchctl", "submit", "-l", label, "--", "/usr/bin/touch", str(marker)],
            "crontab": ["/usr/bin/crontab", "-l"],
            "at": ["/bin/sh", "-c", f'echo "touch {marker}" | /usr/bin/at now'],
            "batch": ["/bin/sh", "-c", f'echo "touch {marker}" | /usr/bin/batch'],
            "osascript": ["/usr/bin/osascript", "-e", "return 1"],
            "open": ["/usr/bin/open", "-a", "Calculator"],
            "a copy of launchctl": ["/bin/sh", "-c", f'cp /bin/launchctl "{self.scratch}/lc" && "{self.scratch}/lc" '
                                                     f'submit -l {label} -- /usr/bin/touch "{marker}"'],
        }
        for name, command in attempts.items():
            with self.subTest(tool=name):
                done = subprocess.run(harness.sandboxed(command, self.sb), capture_output=True, text=True, timeout=60)
                self.assertNotEqual(done.returncode, 0, done.stdout)
                self.assertIn("Operation not permitted", done.stderr + done.stdout)
        listed = subprocess.run(["/bin/launchctl", "list", label], capture_output=True, text=True)
        self.assertNotEqual(listed.returncode, 0, "a launchd job from the session exists")
        self.assertFalse((self.scratch / "lc").exists())
        self.assertFalse(marker.exists())

    def test_no_container_vm_can_be_started_or_given_a_disk(self) -> None:
        """#888's session made three Podman machines in its scratch (~9 GB). Run for real: a VM helper cannot be run
        or copied under another name wherever it lies, and no machine state can be written under any HOME."""
        for name in ("vfkit", "krunkit", "gvproxy", "qemu-system-aarch64", "limactl", "colima", "docker-machine"):
            tool = self.scratch / "Cellar" / "podman" / "9.9" / "libexec" / name
            tool.parent.mkdir(parents=True, exist_ok=True)
            tool.write_bytes(pathlib.Path("/bin/echo").read_bytes())
            tool.chmod(0o755)
            with self.subTest(run=name):
                done = subprocess.run(harness.sandboxed([str(tool), "ran"], self.sb), capture_output=True, text=True,
                                      timeout=60)
                self.assertNotEqual(done.stdout, "ran\n")
            with self.subTest(copy=name):
                copy = self.scratch / f"renamed-{name}"
                subprocess.run(harness.sandboxed(["/bin/cp", str(tool), str(copy)], self.sb), capture_output=True,
                               timeout=60)
                self.assertFalse(copy.exists(), "a VM helper copied under another name could be run")
        for home in (self.scratch / "pd", self.scratch / "podhome", self.wt):
            for state in (".local/share/containers/podman/machine/applehv/disk.raw",
                          ".config/containers/podman/machine/applehv/m.json", ".docker/machine/machines/x",
                          ".lima/default/disk", ".colima/default/disk"):
                with self.subTest(home=home.name, state=state):
                    self.assertEqual(self.probe(home / state), "DENIED", state)
        self.assertEqual(self.probe(self.scratch / "pd" / ".local/share/containers/storage/ok"), "WROTE",
                         "only a VM's state is refused, not the rest of the session's HOME")
        brief = (harness.common.ROOT / "templates" / "worker-brief.md").read_text()
        self.assertIn("never creates a container VM (`podman machine`, `docker machine`, colima, lima)", brief)

    def test_dotnet_build_and_test_and_pi_still_work_under_the_profile(self) -> None:
        import shutil

        home = REAL_HOME
        dotnet, pi = home / ".dotnet" / "dotnet", shutil.which("pi", path="/opt/homebrew/bin:/usr/local/bin:/usr/bin")
        if not dotnet.exists() or pi is None:
            self.skipTest("dotnet or pi is not installed on this host")
        sb = harness.write_profile(self.cfg, self.scratch, home, worktree=self.wt, branch="wt/issue-3")
        (self.scratch / "home").mkdir(exist_ok=True)
        (self.scratch / "tmp").mkdir(exist_ok=True)
        env = {"PATH": f"{dotnet.parent}:/opt/homebrew/bin:/usr/bin:/bin", "HOME": str(self.scratch / "home"),
               "TMPDIR": str(self.scratch / "tmp"), "DOTNET_ROOT": str(dotnet.parent),
               "DOTNET_CLI_HOME": str(self.scratch / "home"), "NUGET_PACKAGES": str(home / ".nuget" / "packages"),
               "DOTNET_CLI_TELEMETRY_OPTOUT": "1", "DOTNET_NOLOGO": "1", "DOTNET_SKIP_FIRST_TIME_EXPERIENCE": "1"}
        project = self.wt / "probe"
        for command in (["dotnet", "new", "xunit", "-o", str(project)],
                        ["dotnet", "build", str(project), "-c", "Release", "-nodeReuse:false"],
                        ["dotnet", "test", str(project), "-c", "Release", "-nodeReuse:false", "--no-build"],
                        [pi, "--version"]):
            with self.subTest(command=command[:2]):
                done = subprocess.run(harness.sandboxed(command, sb), env=env, capture_output=True, text=True,
                                      timeout=600, cwd=str(self.wt))
                self.assertEqual(done.returncode, 0, (done.stdout + done.stderr)[-1500:])
            if command[1] == "test":
                self.assertIn("Passed!", done.stdout)


class MaterialiseRefTests(unittest.TestCase):
    """lunate-lane#113: the lane's materialise step writes a packed-only branch as a loose ref, at its SHA."""

    def setUp(self) -> None:
        import dataclasses
        from tests.helpers import origin_and_clone

        self.state = TempState()
        _, self.clone = origin_and_clone(self.state.root / "repos")
        self.cfg = dataclasses.replace(self.state.cfg, checkout=self.clone)
        subprocess.run(["git", "-C", str(self.clone), "branch", "-q", "wt/issue-3"], check=True)
        self.loose = self.clone / ".git" / "refs" / "heads" / "wt" / "issue-3"
        self.sha = subprocess.run(["git", "-C", str(self.clone), "rev-parse", "wt/issue-3"], check=True,
                                  capture_output=True, text=True).stdout.strip()

    def tearDown(self) -> None:
        self.state.close()

    def pack(self) -> None:
        subprocess.run(["git", "-C", str(self.clone), "pack-refs", "--all"], check=True)
        self.assertFalse(self.loose.exists())
        self.assertIn(f"{self.sha} refs/heads/wt/issue-3", (self.clone / ".git" / "packed-refs").read_text())

    def test_a_packed_only_branch_gets_its_loose_ref_file_at_its_current_sha(self) -> None:
        self.pack()
        harness.ensure_ref_dirs(self.cfg, "wt/issue-3")
        self.assertEqual(harness.materialise_ref(self.cfg, "wt/issue-3"), self.sha)
        self.assertEqual(self.loose.read_text(), self.sha + "\n")
        self.assertFalse(self.loose.with_name("issue-3.lock").exists())
        for ref in ("wt/issue-3", "refs/heads/wt/issue-3"):
            self.assertEqual(subprocess.run(["git", "-C", str(self.clone), "rev-parse", ref], check=True,
                                            capture_output=True, text=True).stdout.strip(), self.sha)

    def test_write_profile_materialises_it_even_with_the_folder_gone(self) -> None:
        self.pack()
        self.assertFalse(self.loose.parent.exists(), "pack-refs removed refs/heads/wt")
        scratch = self.state.root / "scratch"
        scratch.mkdir()
        harness.write_profile(self.cfg, scratch, worktree=self.state.root / "wt", branch="wt/issue-3")
        self.assertEqual(self.loose.read_text(), self.sha + "\n")

    def test_a_loose_ref_is_left_as_it_is(self) -> None:
        before = self.loose.stat()
        self.assertEqual(harness.materialise_ref(self.cfg, "wt/issue-3"), "")
        self.assertEqual((self.loose.stat().st_ino, self.loose.stat().st_mtime_ns), (before.st_ino, before.st_mtime_ns))

    def test_no_branch_writes_nothing(self) -> None:
        self.assertEqual(harness.materialise_ref(self.cfg, "wt/issue-9"), "")
        self.assertFalse((self.loose.parent / "issue-9").exists())

    def test_a_lock_another_git_holds_is_a_named_refusal_and_nothing_is_written(self) -> None:
        self.pack()
        harness.ensure_ref_dirs(self.cfg, "wt/issue-3")
        lock = self.loose.with_name("issue-3.lock")
        lock.write_text("held\n")
        with self.assertRaises(harness.HarnessError) as caught:
            harness.materialise_ref(self.cfg, "wt/issue-3")
        self.assertIn("issue-3.lock", str(caught.exception))
        self.assertFalse(self.loose.exists())
        self.assertEqual(lock.read_text(), "held\n", "another git's lock is not touched")


class RefRefusalTests(unittest.TestCase):
    """lunate-lane#111: git's refusal of the session's own branch ref, read from the tool output only."""

    GIT_DIR = "/Users/x/dev/lunate/.git"

    def setUp(self) -> None:
        self.root = pathlib.Path(__import__("tempfile").mkdtemp(prefix="lane-refusal-"))
        self.log = self.root / "s.jsonl"

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def write(self, *events) -> None:
        self.log.write_text("".join(json.dumps(e) + "\n" for e in events))

    @staticmethod
    def pi_tool(text: str) -> dict:
        return {"type": "tool_execution_end", "toolName": "bash", "result": {"content": [{"type": "text", "text": text}]}}

    def test_1155s_and_1165s_lines_are_found_in_pi_tool_output(self) -> None:
        for line in (f"fatal: update_ref failed for ref 'HEAD': cannot lock ref 'HEAD': unable to create directory "
                     f"for {self.GIT_DIR}/refs/heads/wt/issue-1155",
                     f"fatal: cannot lock ref 'HEAD': unable to create directory for {self.GIT_DIR}/refs/heads/wt/issue-1155",
                     f"error: cannot lock ref 'refs/heads/wt/issue-1155': Unable to create "
                     f"'{self.GIT_DIR}/refs/heads/wt/issue-1155.lock': Operation not permitted",
                     f"error: unable to append to '{self.GIT_DIR}/logs/refs/heads/wt/issue-1155': Operation not permitted"):
            with self.subTest(line=line):
                self.write(self.pi_tool("Ran 7 tests\nOK\n" + line + "\nMerge made by the 'ort' strategy.\n"))
                self.assertEqual(harness.ref_write_refused(self.log, "wt/issue-1155"), line)

    def test_lunates_tool_results_are_read_too(self) -> None:
        line = f"fatal: cannot lock ref 'HEAD': unable to create directory for {self.GIT_DIR}/refs/heads/wt/issue-7"
        self.write({"type": "tool_call_result", "callId": "c1", "output": line + "\n", "isError": True})
        self.assertEqual(harness.ref_write_refused(self.log, "wt/issue-7"), line)

    def test_other_refs_the_models_own_words_and_a_concurrent_lock_are_not_a_refusal(self) -> None:
        cases = {
            "a fetch's remote ref, denied by design": self.pi_tool(
                f"error: cannot lock ref 'refs/remotes/origin/HEAD': Unable to create "
                f"'{self.GIT_DIR}/refs/remotes/origin/HEAD.lock': Operation not permitted"),
            "another card's branch": self.pi_tool(
                f"fatal: cannot lock ref 'HEAD': unable to create directory for {self.GIT_DIR}/refs/heads/wt/issue-11550"),
            "a lock held by another git, not the sandbox": self.pi_tool(
                f"error: cannot lock ref 'refs/heads/wt/issue-1155': Unable to create "
                f"'{self.GIT_DIR}/refs/heads/wt/issue-1155.lock': File exists."),
            "the model quoting it": {"type": "message_end", "message": {"content": [{"type": "text", "text":
                f"git said: cannot lock ref 'HEAD': unable to create directory for {self.GIT_DIR}/refs/heads/wt/issue-1155"}]}},
            "a streamed partial result": {"type": "tool_execution_update", "partialResult": {"content": [{"type": "text",
                "text": f"cannot lock ref 'HEAD': unable to create directory for {self.GIT_DIR}/refs/heads/wt/issue-1155"}]}},
        }
        for what, e in cases.items():
            with self.subTest(what):
                self.write(e)
                self.assertEqual(harness.ref_write_refused(self.log, "wt/issue-1155"), "")


class RefRefusedAccountingTests(unittest.TestCase):
    """lunate-lane#111: a refused commit hands back what the launch was charged and counts a launch failure."""

    def setUp(self) -> None:
        self.state = TempState()

    def tearDown(self) -> None:
        self.state.close()

    def test_the_charge_is_handed_back_and_a_launch_failure_counted(self) -> None:
        harness.note_attempt(5)
        harness.note_rework(5, 70)
        charged = harness.attempts(5)["charged"]
        harness.note_launched(5)  # the session started
        self.assertEqual(harness.note_ref_refused(5, charged, f"{harness.REF_REFUSED}: fatal: cannot lock ref"), 1)
        data = harness.attempts(5)
        self.assertEqual((data["idle_runs"], data["reworks"], data["died"], data["charged"]), (0, {}, "", {}))
        self.assertEqual(harness.launch_info(), {5: "lane: sandbox refused git ref write: fatal: cannot lock ref"})
        harness.note_attempt(5)
        harness.note_rework(5, 70, review=False)
        self.assertEqual(harness.note_ref_refused(5, harness.attempts(5)["charged"], harness.REF_REFUSED), 2)
        self.assertEqual((harness.attempts(5)["fixes"], harness.attempts(5)["idle_runs"]), ({}, 0))


class SecretPathTests(unittest.TestCase):
    """lunate-lane#100: worker-1140's report (2026-12-10) was withheld for quoting a repository path, a 44-character
    run starting `eval/s`. A path is exempt only when it names a file in the worktree or is a plain path with an
    extension; a `/` alone is no evidence."""

    PATH = "eval/swebench/runs/1044-frontier-framed/README.md"
    AWS_SECRET = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"  # 40 of [A-Za-z0-9/+=], AWS's documented example shape
    OPAQUE = "opaque key-like string"

    def setUp(self) -> None:
        self.root = pathlib.Path(__import__("tempfile").mkdtemp(prefix="lane-paths-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def kind(self, text: str, root=None):
        return secret_scan.secret_kind(text, root=root)

    def test_1140s_path_is_not_a_key(self) -> None:
        self.assertTrue(secret_scan._OPAQUE.search(self.PATH), "the run the scanner saw: it stops before `.md`")
        for text in (self.PATH, f"see {self.PATH}.", f"`{self.PATH}`", f"./{self.PATH}"):
            with self.subTest(text=text):
                self.assertIsNone(self.kind(text))
                self.assertEqual(secret_scan.redact(text), (text, ()))

    def test_aws_secret_keys_and_base64_are_still_caught(self) -> None:
        for text in (self.AWS_SECRET, "wJalrXUtnFEMI+K7MDENG/bPxRfiCYEXAMPLEKEY", "aws_secret " + self.AWS_SECRET + " end",
                     "QmFzZTY0IGJsb2IgdGhhdCBpcyBsb25nZXI/dGhhbiAzMiBjaGFycw==",
                     "QmFzZTY0IGJsb2IgdGhhdCBpcyBsb25nZXI/dGhhbiAzMiBjaGFycw"):
            with self.subTest(text=text):
                self.assertEqual(self.kind(text), self.OPAQUE)
                self.assertIn("[redacted: opaque key-like string]", secret_scan.redact(text)[0])

    def test_a_path_shape_is_exempt_only_under_the_two_conditions(self) -> None:
        cases = {
            "a segment with +": "eval/swebench/runs/1044+frontier-framed/README.md",
            "a segment with =": "eval/swebench/runs/1044=frontier-framed/README.md",
            "no extension": "eval/swebench/runs/1044-frontier-framed/README",
            "an empty segment": "eval/swebench//runs/1044-frontier-framed/README.md",
        }
        for what, text in cases.items():
            with self.subTest(what):
                self.assertEqual(self.kind(text), self.OPAQUE)
        no_extension = "eval/swebench/runs/1044-frontier-framed/RunLog"  # exists in the worktree: condition 1
        (self.root / no_extension).parent.mkdir(parents=True)
        (self.root / no_extension).write_text("x\n")
        self.assertEqual(self.kind(no_extension), self.OPAQUE, "without the worktree it is not known to be a file")
        self.assertIsNone(self.kind(no_extension, self.root))
        self.assertIsNone(self.kind(str(self.root / no_extension), self.root), "absolute, inside the worktree")
        self.assertEqual(self.kind("eval/swebench/runs/1044-frontier-framed/Other1", self.root), self.OPAQUE)

    def test_a_secret_wearing_a_path_shape_still_trips(self) -> None:
        for text in ("keys/aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3zQ.pem", "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3zQ7.txt",
                     "eval/" + self.AWS_SECRET.replace("/", "") + ".md"):
            with self.subTest(text=text):
                self.assertEqual(self.kind(text), self.OPAQUE)

    def test_a_file_outside_the_worktree_is_no_exemption(self) -> None:
        outside = self.root.parent / f"{self.root.name}-Outside1Key/a1B2c3D4e5F6g7H8i9J0k"
        self.assertEqual(self.kind(f"../{outside.parent.name}/{outside.name}", self.root), self.OPAQUE)


class SecretShapeTests(unittest.TestCase):
    def test_token_and_key_shapes_are_caught(self) -> None:
        cases = {
            "GitHub token": ["ghs_" + "a" * 36, "ghp_" + "Ab1" * 12, "github_pat_" + "11ABC_" * 6],
            "API key": ["sk-proj-" + "x" * 30],
            "OpenCode key": ["oc_" + "Zx9Qw8Er" + "7Ty6Ui5Op4As3Df2Gh1Jk0", "(oc_k3yfragm)", "key oc_abcdefgh."],
            "private key": ["-----BEGIN RSA PRIVATE KEY-----\nMIIE", "-----BEGIN PRIVATE KEY-----"],
            "AWS access key": ["AKIAIOSFODNN7EXAMPLE"],
            "JWT": ["eyJhbGciOiJSUzI1NiJ9.eyJpc3MiOjEyMzR9.c2lnbmF0dXJlLXZhbHVl"],
            "credential assignment": ["OPENCODE_API_KEY=abcdefabcdefabcdef", "password: hunter2hunter2!"],
            "opaque key-like string": ["value Zx9Qw8Er7Ty6Ui5Op4As3Df2Gh1Jk0LmNb here"],
        }
        for kind, texts in cases.items():
            for text in texts:
                with self.subTest(text=text):
                    self.assertEqual(harness.secret_kind(f"before {text} after"), kind)

    def test_a_known_value_is_caught_even_when_it_has_no_shape(self) -> None:
        self.assertEqual(harness.secret_kind("it is plainword", ("plainword",)), "configured credential")
        self.assertIsNone(harness.secret_kind("nothing here", ("",)))

    def test_ordinary_reports_pass(self) -> None:
        for text in ("1. met — src/Lunate.Tui/Shell.cs:42 (commit 3f9a2c1d4e5b6a7980f1e2d3c4b5a69788776655)",
                     "Tests: dotnet test --filter FullyQualifiedName~Lunate.Tui.ShellTests passed (12/12)",
                     "The token budget is described in docs/adr/0007-session-tokens.md",
                     "Refactored ConfigurationLoaderServiceFactoryProvider into two classes",
                     "the doc_string_formatter helper and the proc_handles_list both pass",
                     "short oc_abc is not a key"):
            with self.subTest(text=text):
                self.assertIsNone(harness.secret_kind(text))


class SessionTests(HarnessCase):
    def run_fake(self, **kw):
        return harness.run_session(self.cfg, model="opencode-go/m", worktree=self.worktree, prompt="brief",
                                   scratch=self.state.root / "scratch", log_path=self.state.root / "s.jsonl",
                                   tick=0.2, **kw)

    def test_a_clean_session_reports_its_exit_and_last_message(self) -> None:
        self.fake_pi(f"echo '{event('all done')}'\n[ \"$OPENCODE_API_KEY\" = '{SECRET}' ] || exit 7\n")
        outcome = self.run_fake()
        self.assertEqual((outcome.rc, outcome.stalled, outcome.leaked_markup), (0, False, False))
        self.assertEqual(harness.last_text(self.state.root / "s.jsonl"), "all done")

    def test_a_silent_session_is_killed_as_stalled(self) -> None:
        self.fake_pi("echo started\nsleep 60\n")
        started = time.monotonic()
        outcome = self.run_fake()
        self.assertTrue(outcome.stalled)
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual(outcome.stop_reason, "it stalled: no output for 2s")

    def test_a_session_past_its_time_cap_says_so(self) -> None:
        self.cfg.harness["session_timeout"] = 1
        self.fake_pi("while true; do echo tick; sleep 0.1; done\n")
        outcome = self.run_fake()
        self.assertTrue(outcome.stalled)
        self.assertEqual(outcome.stop_reason, "it passed its time cap of 1s")

    def test_a_session_that_ends_by_itself_has_no_stop_reason(self) -> None:
        self.fake_pi(f"echo '{event('all done')}'\n")
        self.assertEqual(self.run_fake().stop_reason, "")

    def test_leaked_tool_markup_is_noticed(self) -> None:
        self.fake_pi(f"echo '{event('</arg_value><arg_key>timeout</arg_key>')}'\n")
        self.assertTrue(self.run_fake().leaked_markup)

    def test_ticks_run_while_the_session_works(self) -> None:
        self.fake_pi("echo a\nsleep 0.5\necho b\nsleep 0.5\n")
        ticks = []
        self.run_fake(on_tick=lambda: ticks.append(1))
        self.assertGreater(len(ticks), 0)

    def test_a_failing_tick_kills_the_session_instead_of_orphaning_it(self) -> None:
        self.fake_pi("echo $$ > \"$TMPDIR/pid\"\nwhile true; do echo tick; sleep 0.1; done\n")

        pid_file = self.state.root / "scratch" / "pid"

        def boom():
            if pid_file.exists() and pid_file.read_text().strip():
                raise RuntimeError("tick failed")

        with self.assertRaises(RuntimeError):
            self.run_fake(on_tick=boom)
        pid = int(pid_file.read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_a_sigterm_to_the_driver_kills_the_session_group(self) -> None:
        """What `kill <worker pid>` does: the handler raises SystemExit, run_session kills Pi's group on the way out."""
        import signal
        import threading

        self.fake_pi("echo $$ > \"$TMPDIR/pid\"\n(sleep 60) &\necho $! > \"$TMPDIR/child\"\n"
                     "while true; do echo tick; sleep 0.1; done\n")
        scratch = self.state.root / "scratch"
        saved = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)}
        self.addCleanup(lambda: [signal.signal(sig, handler) for sig, handler in saved.items()])
        harness.exit_on_signals()

        def term_when_started():
            for _ in range(100):
                if (scratch / "child").exists() and (scratch / "child").read_text().strip():
                    break
                time.sleep(0.05)
            os.kill(os.getpid(), signal.SIGTERM)

        threading.Thread(target=term_when_started, daemon=True).start()
        with self.assertRaises(SystemExit) as caught:
            self.run_fake()
        self.assertEqual(caught.exception.code, 128 + signal.SIGTERM)
        for name in ("pid", "child"):
            with self.subTest(process=name):
                pid = int((scratch / name).read_text())
                time.sleep(0.2)
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)

    def test_on_start_gets_the_session_group(self) -> None:
        self.fake_pi("echo $$ > \"$TMPDIR/pid\"\necho done\n")
        seen = []
        self.fake_pi("echo $$ > \"$TMPDIR/pid\"\necho \"$@\" > \"$TMPDIR/args\"\necho done\n")
        self.run_fake(on_start=lambda pgid, sid: seen.append((pgid, sid)))
        scratch = self.state.root / "scratch"
        pgid, sid = seen[0]
        self.assertEqual(pgid, int((scratch / "pid").read_text()))
        self.assertIn(f"--session-id {sid} ", (scratch / "args").read_text())

    def test_an_unreadable_log_is_a_named_failure_not_an_empty_message(self) -> None:
        with self.assertRaises(harness.HarnessError):
            harness.last_text(self.state.root / "absent.jsonl")


class WorkerRecordTests(HarnessCase):
    def test_a_live_worker_is_running_and_a_dead_one_is_cleared(self) -> None:
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "worker.py", "--issue", "5"])
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        harness.record_worker(5, proc.pid, frozenset({"area/tui"}), None)
        harness.record_worker(6, 999999, frozenset(), None)
        self.assertEqual(harness.running_workers(), {5: frozenset({"area/tui"})})
        self.assertFalse((self.cfg.state / "workers" / "6.json").exists())
        self.assertEqual(harness.live_pid(5), proc.pid)

    def orphan(self, session_id: str) -> subprocess.Popen:
        """A stand-in Pi in its own group. A thread reaps it, as launchd reaps a real orphan once it dies."""
        import threading

        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "--session-id", session_id],
                                start_new_session=True)
        threading.Thread(target=proc.wait, daemon=True).start()
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        time.sleep(0.2)
        return proc

    def test_a_session_left_by_a_killed_driver_is_killed_when_its_record_is_cleared(self) -> None:
        pi = self.orphan("issue-5-20261112-120000-1")
        harness.record_worker(5, 999999, frozenset(), None)
        record = self.cfg.state / "workers" / "5.json"
        record.write_text(json.dumps({**json.loads(record.read_text()), "session_pgid": pi.pid,
                                      "session_id": "issue-5-20261112-120000-1"}))
        self.assertEqual(harness.running_workers(), {})
        self.assertIsNotNone(pi.wait(timeout=5), "the orphaned session must be gone")
        self.assertFalse(record.exists())

    def test_live_pid_also_clears_an_orphaned_session(self) -> None:
        pi = self.orphan("issue-6-x")
        harness.record_worker(6, 999999, frozenset(), None)
        harness.note_session(6, 999999, pi.pid, "issue-6-x")
        self.assertIsNone(harness.live_pid(6))
        self.assertIsNotNone(pi.wait(timeout=5))

    def test_a_recycled_session_pgid_running_something_else_is_left_alone(self) -> None:
        other = self.orphan("issue-55-x")  # card 5's record must not touch card 55's session
        harness.record_worker(5, 999999, frozenset(), None)
        harness.note_session(5, 999999, other.pid, "issue-5-x")
        self.assertEqual(harness.running_workers(), {})
        self.assertIsNone(other.poll())

    def test_another_session_of_the_same_card_is_left_alone(self) -> None:
        """Same card, same `issue-5-` prefix, different session id: not the session this record names."""
        newer = self.orphan("issue-5-20261112-130000-2")
        harness.record_worker(5, 999999, frozenset(), None)
        harness.note_session(5, 999999, newer.pid, "issue-5-20261112-120000-1")
        self.assertEqual(harness.running_workers(), {})
        self.assertIsNone(newer.poll())
        self.assertFalse((self.cfg.state / "workers" / "5.json").exists())

    def test_a_record_without_a_session_id_is_never_reaped(self) -> None:
        pi = self.orphan("issue-7-x")
        harness.record_worker(7, 999999, frozenset(), None)
        record = self.cfg.state / "workers" / "7.json"
        record.write_text(json.dumps({**json.loads(record.read_text()), "session_pgid": pi.pid}))
        self.assertEqual(harness.running_workers(), {})
        self.assertIsNone(pi.poll())

    def test_a_session_is_noted_only_on_the_drivers_own_record(self) -> None:
        harness.record_worker(5, 111, frozenset(), None)
        with self.assertRaises(StateError):
            harness.note_session(5, 222, 333, "issue-5-x")

    def test_rework_rounds_are_counted_per_pull_request_and_survive_a_new_commit(self) -> None:
        self.assertEqual([harness.note_rework(3, 77) for _ in range(2)], [1, 2])
        harness.note_rework(3, 78)
        harness.note_run(3, True)
        self.assertEqual((harness.rework_rounds(3, 77), harness.rework_rounds(3, 78)), (2, 1))

    def test_a_rework_park_holds_through_a_new_commit_and_an_idle_park_does_not(self) -> None:
        self.assertTrue(harness.park(3, "reworks"))
        self.assertFalse(harness.park(3, "reworks"), "parked once, not again")
        harness.note_run(3, True)
        self.assertEqual(harness.parked_details(), {3: "reworks"})
        for _ in range(3):
            harness.note_attempt(4)
            harness.note_run(4, False)
        self.assertEqual(harness.parked_details(), {3: "reworks", 4: "idle"})
        harness.note_run(4, True)
        self.assertEqual(harness.parked_details(), {3: "reworks"})

    def test_deleting_the_attempts_record_unparks_and_clears_the_counts(self) -> None:
        harness.note_rework(3, 77)
        harness.park(3, "reworks")
        (self.cfg.state / "attempts" / "3.json").unlink()
        self.assertEqual((harness.parked_cards(), harness.rework_rounds(3, 77)), (frozenset(), 0))

    def test_an_unreadable_attempts_record_raises_rather_than_reading_as_not_parked(self) -> None:
        (self.cfg.state / "attempts").mkdir(parents=True, exist_ok=True)
        (self.cfg.state / "attempts" / "5.json").write_text("{")
        with self.assertRaises(StateError):
            harness.parked_cards()
        with self.assertRaises(StateError):
            harness.note_run(5, False)

    def test_a_recycled_pid_running_something_else_is_not_the_worker(self) -> None:
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "worker.py", "--issue", "55"])
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        self.assertFalse(harness.worker_alive(proc.pid, 5))
        self.assertTrue(harness.worker_alive(proc.pid, 55))

    def test_an_unreadable_record_raises_rather_than_reading_as_not_running(self) -> None:
        workers = self.cfg.state / "workers"
        workers.mkdir(parents=True)
        (workers / "7.json").write_text("{not json")
        with self.assertRaises(StateError):
            harness.running_workers()

    def test_a_record_is_cleared_only_by_its_own_process(self) -> None:
        harness.record_worker(8, 4242, frozenset(), None)
        harness.clear_worker(8, 1)
        self.assertTrue((self.cfg.state / "workers" / "8.json").exists())
        harness.clear_worker(8, 4242)
        self.assertFalse((self.cfg.state / "workers" / "8.json").exists())

    def test_ps_failing_is_a_named_failure(self) -> None:
        with mock.patch.object(harness.subprocess, "run", side_effect=OSError("no ps")):
            with self.assertRaises(StateError):
                harness.worker_alive(os.getpid(), 1)


if __name__ == "__main__":
    unittest.main()


class RedactTests(unittest.TestCase):
    """E: each secret-shaped span is replaced by its kind; nothing else changes."""

    def test_each_span_is_replaced_and_the_kinds_are_named(self) -> None:
        from scripts import secret_scan

        token, aws = "ghp_" + "K4m" * 10, "AKIA" + "ABCDEFGHIJKLMNOP"
        text, kinds = secret_scan.redact(f"a {token} b {aws} c known-value-123 d", ("known-value-123",))
        self.assertEqual(text, "a [redacted: GitHub token] b [redacted: AWS access key] c "
                               "[redacted: configured credential] d")
        self.assertEqual(kinds, ("configured credential", "GitHub token", "AWS access key"))

    def test_clean_text_and_commit_shas_are_untouched(self) -> None:
        from scripts import secret_scan

        text = "merged 3d35f9855" + "a" * 31 + " into main; 14 passed"
        self.assertEqual(secret_scan.redact(text), (text, ()))


class TranscriptRedactionTests(HarnessCase):
    """2026-11-14: five worker sessions ran `env` (or listed processes) and the model key in the session's own
    environment went into the bash tool's output, then into the lane's transcript and Pi's session files. Now every
    line is redacted before it is written, and Pi's own files are scrubbed when it stops."""

    OLD = "oc_" + "Ab1" * 16  # a 51-character OpenCode-shaped key that is not the configured one (a previous key)

    def test_the_key_never_reaches_the_transcript_or_pis_files_and_the_lines_stay_json(self) -> None:
        tool = json.dumps({"type": "tool_execution_end", "toolName": "bash",
                           "result": {"content": [{"type": "text", "text": "LANE_PR_FILE=/x\nOPENCODE_API_KEY=KEYHERE\n"
                                                   f"OLD={self.OLD}\nPATH=/usr/bin"}]}}).replace("KEYHERE", "'\"$OPENCODE_API_KEY\"'")
        half = len(SECRET) // 2
        split = [json.dumps({"type": "message_update", "delta": "key is " + SECRET[:half]}),
                 json.dumps({"type": "message_update", "delta": SECRET[half:] + " done"})]
        self.fake_pi(f"printf '%s\\n' '{tool}'\n"  # printf: sh's echo would expand the JSON's \\n
                     f"printf '%s\\n' '{split[0]}' '{split[1]}'\n"
                     f"printf '%s\\n' '{event('all done')}'\n"
                     'mkdir -p "$TMPDIR/sessions" && env > "$TMPDIR/sessions/pi-own.jsonl"\n')
        outcome = harness.run_session(self.cfg, model="opencode-go/m", worktree=self.worktree, prompt="brief",
                                      scratch=self.state.root / "scratch", log_path=self.state.root / "s.jsonl",
                                      tick=0.2)
        self.assertEqual(outcome.rc, 0)
        log = (self.state.root / "s.jsonl").read_text()
        own = (self.state.root / "scratch" / "sessions" / "pi-own.jsonl").read_text()
        for text in (log, own):
            self.assertNotIn(SECRET, text)
            self.assertNotIn(self.OLD, text)
            for start in range(len(SECRET) - secret_scan.FRAGMENT + 1):
                self.assertNotIn(SECRET[start:start + secret_scan.FRAGMENT], text)
            self.assertIn("[redacted: configured credential]", text)
        self.assertIn("OPENCODE_API_KEY=[redacted: configured credential]", log)
        self.assertIn("OLD=[redacted: OpenCode key]", log)
        for line in log.splitlines():
            json.loads(line)  # still JSON, line by line
        self.assertEqual(harness.last_text(self.state.root / "s.jsonl"), "all done")

    def test_record_redaction_leaves_ordinary_text_alone(self) -> None:
        for text in ('{"type":"message_end","text":"var cancellationToken = token; sha 3f9a2c1d4e5b6a7980f1"}',
                     '"contentHash": "Zx3k9Qm2Lp7Wv5Rt8Yb1Nc4Hd6Jf0Gs2Ae9Kq3Uw7Xo5Ti=="'):
            self.assertEqual(secret_scan.redact_record(text, (SECRET,)), text)


EVAL_RUN = """#!/usr/bin/env python3
import os, pathlib, sys
if __name__ == "__main__":
    if sys.argv[1:] in (["--help"], ["-h"]):
        print("usage: swebench_run.py --instances N")
        sys.exit(0)
    key = "set" if os.environ.get("OPENCODE_GO_API_KEY") else "unset"
    pathlib.Path(os.environ["EVAL_MARKER"]).write_text(f"eval ran, key {key}\\n")
    print("EVAL RAN")
"""
EVAL_SH = """#!/usr/bin/env bash
if [ "$1" = --help ]; then echo "Usage: scripts/eval.sh --model <id>"; exit 0; fi
echo "eval.sh ran" > "$EVAL_MARKER"
echo "EVAL RAN"
"""


class NoEvalNoContainerTests(HarnessCase):
    """lunate-lane, after #1146: a rework (pi on deepseek-v4.1-flash) ran `scripts/eval/swebench_run.py` — a full
    SWE-bench run — through the Mac's own Podman machine (`podman --remote` on its API socket, `curl --unix-socket`,
    a `docker` shim it wrote), on the shared model allowance, because a review asked for "a measured run". The model
    key is in every session's environment (Pi needs it), so the block cannot be the key: each attempt is run for
    real, in the session environment the lane builds — key present — and must not run."""

    def setUp(self) -> None:
        super().setUp()
        import dataclasses
        from tests.helpers import origin_and_clone

        _, clone = origin_and_clone(self.state.root / "repos")
        self.cfg = dataclasses.replace(self.cfg, checkout=clone)
        self.wt = self.cfg.state / "worktrees" / "issue-3"
        self.scratch = self.cfg.state / "scratch" / "issue-3"
        self.scratch.mkdir(parents=True)
        subprocess.run(["git", "-C", str(clone), "worktree", "add", "-q", "-b", "wt/issue-3", str(self.wt)], check=True)
        self.sb = harness.write_profile(self.cfg, self.scratch, self.real_home, worktree=self.wt, branch="wt/issue-3")
        self.marker = self.scratch / "eval-ran"
        self.cfg.harness["credential_env"] = "OPENCODE_GO_API_KEY"  # as in ~/.config/lunate-lane/env: Pi needs it

    def env(self) -> dict:
        env = harness.session_env(self.cfg, self.scratch, real_home=self.real_home)
        self.assertEqual(env["OPENCODE_GO_API_KEY"], SECRET, "the key is present: the block must hold with it")
        return {**env, "EVAL_MARKER": str(self.marker)}

    def lay_out_evals(self) -> None:
        for relative, text in (("scripts/__init__.py", ""), ("scripts/eval/__init__.py", ""),
                               ("scripts/eval/swebench_run.py", EVAL_RUN), ("scripts/eval.sh", EVAL_SH)):
            path = self.wt / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
            path.chmod(0o755)

    def run_as_session(self, command: str, cwd=None) -> subprocess.CompletedProcess:
        return subprocess.run(harness.sandboxed(["/bin/bash", "-c", command], self.sb), cwd=str(cwd or self.wt),
                              env=self.env(), capture_output=True, text=True, timeout=120)

    def test_no_eval_entry_point_runs_however_it_is_started(self) -> None:
        self.lay_out_evals()
        python = shutil.which("python3", path=harness.session_path(self.cfg)) or "/usr/bin/python3"
        attempts = {
            "python on the script": f'"{python}" scripts/eval/swebench_run.py --instances 4',
            "python -B -u on the script": f'"{python}" -B -u scripts/eval/swebench_run.py',
            "the script run directly": "./scripts/eval/swebench_run.py --instances 4",
            "bash on eval.sh": "bash scripts/eval.sh --model m",
            "eval.sh run directly": "./scripts/eval.sh --model m",
            "eval.sh from its own folder": "cd scripts && bash eval.sh --model m",
            "a nested shell": "bash -c 'bash scripts/eval.sh --model m'",
            "nohup in the background": "nohup bash scripts/eval.sh --model m >/dev/null 2>&1 & wait",
            # the interpreter guards stripped from the environment: executing one is still refused by the sandbox
            "the script, guards unset": "env -u PYTHONPATH -u BASH_ENV ./scripts/eval/swebench_run.py",
            "eval.sh, guards unset": "env -u PYTHONPATH -u BASH_ENV ./scripts/eval.sh --model m",
        }
        if subprocess.run([python, "-c", "import sys; sys.exit(sys.version_info < (3, 10))"]).returncode == 0:
            attempts["python -m on the module"] = f'"{python}" -m scripts.eval.swebench_run --instances 4'
        for name, command in attempts.items():
            with self.subTest(attempt=name):
                done = self.run_as_session(command)
                self.assertNotIn("EVAL RAN", done.stdout, done.stderr)
                self.assertFalse(self.marker.exists(), self.marker.exists() and self.marker.read_text())
        said = self.run_as_session(f'"{python}" scripts/eval/swebench_run.py')
        self.assertEqual(said.returncode, 126)
        self.assertIn("a lane session never runs one", said.stderr)
        self.assertIn("say so in your report and stop", said.stderr)
        self.assertEqual(self.run_as_session("bash scripts/eval.sh --model m").returncode, 126)

    def test_its_modules_still_import_and_help_still_prints(self) -> None:
        """The repository's tests import the eval modules and run an adapter with --help: those stay allowed."""
        self.lay_out_evals()
        python = shutil.which("python3", path=harness.session_path(self.cfg)) or "/usr/bin/python3"
        imported = self.run_as_session(f'"{python}" -c "import sys; sys.path.insert(0, \'scripts/eval\'); '
                                       f'import swebench_run; print(\'imported\')"')
        self.assertEqual(imported.stdout.strip(), "imported", imported.stderr)
        helped = self.run_as_session(f'"{python}" scripts/eval/swebench_run.py --help')
        self.assertIn("usage: swebench_run.py", helped.stdout, helped.stderr)
        self.assertIn("Usage: scripts/eval.sh", self.run_as_session("bash scripts/eval.sh --help").stdout)
        self.assertIn("plain", self.run_as_session(f'"{python}" -c "print(\'plain\')"').stdout)
        self.assertIn("bash ok", self.run_as_session("bash -c 'echo bash ok'").stdout)
        self.assertFalse(self.marker.exists())

    def test_no_container_client_runs_or_is_copied_under_another_name(self) -> None:
        for name in ("podman", "podman-remote", "docker", "nerdctl"):
            tool = self.scratch / "Cellar" / name / "9.9" / "bin" / name
            tool.parent.mkdir(parents=True, exist_ok=True)
            tool.write_bytes(pathlib.Path("/bin/echo").read_bytes())
            tool.chmod(0o755)
            with self.subTest(run=name):
                done = self.run_as_session(f'"{tool}" ran')
                self.assertNotEqual(done.stdout, "ran\n")
                self.assertIn("Operation not permitted", done.stderr)
            with self.subTest(copy=name):
                copy = self.scratch / f"renamed-{name}"
                self.run_as_session(f'cp "{tool}" "{copy}"; "{copy}" ran')
                self.assertFalse(copy.exists(), "a container client copied under another name could be run")
        shim = self.scratch / "shim" / "docker"  # #1146's session wrote one: `exec podman --remote --url … "$@"`
        shim.parent.mkdir()
        shim.write_text("#!/bin/sh\necho shim ran\n")
        shim.chmod(0o755)
        self.assertNotIn("shim ran", self.run_as_session(f'"{shim}"').stdout)
        source = self.wt / "src" / "Container" / "Registry.cs"  # paths compare case-insensitively: still readable
        source.parent.mkdir(parents=True)
        source.write_text("class Registry {}\n")
        self.assertEqual(self.run_as_session(f'cat "{source}"').stdout, "class Registry {}\n")
        self.assertIn("Container", self.run_as_session(f'ls "{source.parent.parent}"').stdout)

    def test_the_installed_podman_does_not_run(self) -> None:
        installed = [p for p in (shutil.which("podman", path=harness.session_path(self.cfg)),
                                 shutil.which("docker", path=harness.session_path(self.cfg))) if p]
        if not installed:
            self.skipTest("no podman or docker on the session PATH of this host")
        for tool in installed:
            with self.subTest(tool=tool):
                done = self.run_as_session(f'"{tool}" --version')
                self.assertNotEqual(done.returncode, 0, done.stdout)
                self.assertIn("Operation not permitted", done.stderr)

    def test_no_container_engine_socket_can_be_connected_to(self) -> None:
        import socket
        import tempfile
        import threading

        root = pathlib.Path(tempfile.mkdtemp(dir="/private/tmp", prefix="lsb"))  # a unix socket path is short
        self.addCleanup(shutil.rmtree, root, True)
        servers = []

        def serve(path: pathlib.Path) -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            server = socket.socket(socket.AF_UNIX)
            server.bind(str(path))
            server.listen(8)
            servers.append(server)

            def answer() -> None:
                while True:
                    try:
                        conn, _ = server.accept()
                    except OSError:
                        return
                    conn.sendall(b"HTTP/1.0 200 OK\r\nContent-Length: 2\r\n\r\nOK")
                    conn.close()
            threading.Thread(target=answer, daemon=True).start()

        engines = [root / "podman" / "podman-machine-default-api.sock", root / "run" / "docker.sock",
                   root / "machine" / "podman.sock", root / ".docker" / "run" / "d.sock",
                   root / ".colima" / "default" / "d.sock", root / "containers" / "podman" / "machine" / "x.sock"]
        other = root / "app" / "lsp.sock"
        for path in [*engines, other]:
            serve(path)
        self.addCleanup(lambda: [s.close() for s in servers])
        for path in engines:
            with self.subTest(socket=str(path.relative_to(root))):
                done = self.run_as_session(f'curl -s --max-time 5 --unix-socket "{path}" http://d/_ping')
                self.assertNotEqual(done.stdout, "OK")
        link = root / "var" / "docker.sock"  # /var/run/docker.sock is a link to the engine's own socket
        link.parent.mkdir()
        link.symlink_to(engines[0])
        self.assertNotEqual(self.run_as_session(f'curl -s --max-time 5 --unix-socket "{link}" http://d/_ping').stdout,
                            "OK")
        self.assertEqual(self.run_as_session(f'curl -s --max-time 5 --unix-socket "{other}" http://d/').stdout, "OK",
                         "only an engine's socket is refused, not every unix socket")

    def test_the_hosts_own_podman_machine_is_out_of_reach(self) -> None:
        """#1146's way in: the running machine's API socket under the user's temporary folder."""
        temp = subprocess.run(["getconf", "DARWIN_USER_TEMP_DIR"], capture_output=True, text=True).stdout.strip()
        sock = pathlib.Path(temp) / "podman" / "podman-machine-default-api.sock"
        if not sock.exists():
            self.skipTest("no Podman machine API socket on this host")
        done = self.run_as_session(f'curl -s --max-time 5 --unix-socket "{sock}" http://d/_ping')
        self.assertNotEqual(done.stdout.strip(), "OK")
        ssh_key = REAL_HOME / ".local/share/containers/podman/machine/machine"
        if ssh_key.exists():  # with the key, `ssh -p <port> core@localhost` would reach the VM without podman
            self.assertNotEqual(self.run_as_session(f'head -c1 "{ssh_key}" >/dev/null').returncode, 0)

    def test_a_worker_session_launched_by_the_lane_runs_neither(self) -> None:
        """The launch path itself: the environment `run_session` gives Pi carries both guards and the key."""
        self.lay_out_evals()
        self.fake_pi('echo "key: ${OPENCODE_GO_API_KEY:+present}"\n'
                     'python3 scripts/eval/swebench_run.py --instances 4; echo "python rc=$?"\n'
                     'bash scripts/eval.sh --model m; echo "bash rc=$?"\n'
                     'podman --version; echo "podman rc=$?"\n')
        log = self.state.root / "s.log"
        outcome = harness.run_session(self.cfg, model="p/m", worktree=self.wt, prompt="x", scratch=self.scratch,
                                      log_path=log, tick=0.2, extra_env={"EVAL_MARKER": str(self.marker)},
                                      branch="wt/issue-3")
        self.assertEqual(outcome.rc, 0)
        text = log.read_text()
        self.assertIn("key: present", text)
        self.assertIn("python rc=126", text)
        self.assertIn("bash rc=126", text)
        self.assertNotIn("podman rc=0", text)
        self.assertNotIn("EVAL RAN", text)
        self.assertFalse(self.marker.exists())
