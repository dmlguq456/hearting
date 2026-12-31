"""Create-once installation only touches a private prefix and its exact profile block."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import pty
import shlex
import shutil
import sys
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parent))
import session_shell_install as install
ROOT = Path(__file__).resolve().parents[2]
SHELL_CLI = [sys.executable, str(ROOT / "tools/install/installer.py"), "session", "shell"]
LOOKUP = 'for agent in claude codex opencode; do command -v "$agent" || exit; done'
ZSH = shutil.which("zsh")


class SessionShellInstallTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shell-install-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        env = {"HOME": str(self.root / "home"), "XDG_CONFIG_HOME": str(self.root / "config"),
               "XDG_DATA_HOME": str(self.root / "data"), "XDG_CACHE_HOME": str(self.root / "cache"),
               "XDG_STATE_HOME": str(self.root / "state"), "SHELL": "/bin/bash", "ZDOTDIR": "",
               "AGENT_HOME": str(ROOT), "HEARTING_FIXTURE_ROOT": str(self.root), "FLEET_NOW_LANG": "en"}
        self.env = patch.dict(os.environ, env);self.env.start();self.addCleanup(self.env.stop)
        self.home = self.root / "home";self.home.mkdir()
        self.profile = self.home / ".bashrc"
        self.profile.write_bytes(b"# person's existing profile\nalias ll='ls -l'\n");self.profile.chmod(0o600)
        self.native = self.root / "native";self.native.mkdir()
        for harness in install.HARNESSES:
            target = self.native / harness;target.write_bytes(b"#!/bin/sh\nprintf 'native\\n'\n");target.chmod(0o755)
        os.environ["PATH"] = str(self.native)
        self.assets = patch.object(install, "prepare_assets", return_value=self.root / "prepared")
        self.assets.start();self.addCleanup(self.assets.stop)

    def test_default_off_does_not_create_policy_prefix_or_change_profile(self):
        before = self.profile.read_bytes()
        self.assertEqual(install.ensure(), {"status": "disabled", "changed": False})
        self.assertFalse(install._bin().exists())
        self.assertFalse(install._client().policy_path().exists())
        self.assertEqual(self.profile.read_bytes(), before)

    def test_new_install_default_enables_every_launcher_and_one_step_disable(self):
        before = self.profile.read_bytes()
        self.assertEqual(install.ensure(default_enabled=True)["status"], "enabled")
        self.assertTrue(install._client().policy()[0])
        for harness in install.HARNESSES:
            self.assertTrue((install._bin() / harness).is_file())
        install.set_enabled(False)
        disabled = install._client().policy_path().read_bytes()
        self.assertEqual(install.ensure(default_enabled=True)["status"], "disabled")
        self.assertEqual(install._client().policy_path().read_bytes(), disabled)
        self.assertEqual(self.profile.read_bytes(), before)

    def test_new_default_preserves_present_policy_bytes_and_layout(self):
        policy = install._client().policy_path()
        policy.parent.mkdir(parents=True, exist_ok=True)
        for payload, enabled in ((b'{"enabled":false,"layout":"side"}\n', False),
                                 (b'{ "enabled": true, "side_width": 48 }\n', True),
                                 (b'invalid user content\n', False)):
            with self.subTest(payload=payload):
                policy.write_bytes(payload); policy.chmod(0o600)
                stamp = policy.stat().st_mtime_ns
                result = install.ensure(default_enabled=True)
                self.assertEqual(result["status"], "enabled" if enabled else "disabled")
                self.assertEqual(policy.read_bytes(), payload)
                self.assertEqual(policy.stat().st_mtime_ns, stamp)

    def test_new_default_dry_run_and_failed_assets_do_not_publish_policy(self):
        before = self.profile.read_bytes()
        self.assertEqual(install.ensure(default_enabled=True, dry_run=True)["status"], "planned")
        self.assertFalse(install._client().policy_path().exists())
        self.assertFalse(install._bin().exists())
        with patch.object(install, "prepare_assets", side_effect=ValueError("unavailable assets")):
            with self.assertRaises(ValueError):
                install.ensure(default_enabled=True)
        self.assertEqual(self.profile.read_bytes(), before)
        self.assertFalse(install._client().policy_path().exists())

    def test_install_detection_preserves_older_absent_policy_and_managed_state(self):
        import installer
        self.assertTrue(installer._new_global_install("global"))
        self.assertFalse(installer._new_global_install("project"))
        for harness in install.HARNESSES:
            for record in (installer.paths.harness_state_dir(harness, "global") / "activation.json",
                           installer.manifest._manifest_path(harness, "global")):
                record.parent.mkdir(parents=True, exist_ok=True)
                record.write_text("{}")
                self.assertFalse(installer._new_global_install("global"))
                # destructive-ok: reason=remove this test's own fixture record before the next one; boundary=one record file under this test's temporary HOME
                record.unlink()
        state = installer.distribution.state_path()
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text("{}")
        self.assertFalse(installer._new_global_install("global"))

    def test_enable_and_disable_keep_native_files_and_restore_profile(self):
        before = self.profile.read_bytes()
        natives = {p: p.read_bytes() for p in self.native.iterdir()}
        result = install.set_enabled(True)
        self.assertEqual(result["status"], "enabled")
        self.assertTrue(install._client().policy()[0])
        for harness in install.HARNESSES:
            self.assertEqual((install._bin() / harness).read_bytes(), install._wrapper(harness, str(self.native / harness)))
        install.set_enabled(False)
        self.assertFalse(install._client().policy()[0])
        self.assertEqual(self.profile.read_bytes(), before)
        self.assertEqual({p: p.read_bytes() for p in self.native.iterdir()}, natives)

    def test_enable_disable_preserves_optional_layout_preferences(self):
        policy=install._client().policy_path();policy.parent.mkdir(parents=True,exist_ok=True)
        policy.write_text(json.dumps({'enabled':False,'layout':'side','side_width':48,'side_min_columns':150}));policy.chmod(0o600)
        install.set_enabled(True)
        self.assertEqual(install._client().display_policy(),{'layout':'side','side_width':48,'side_min_columns':150,'narrow':'bottom','auxiliary':'summary','bottom_rows':14,'position':'right','theme':'terminal','shade':'none','route_line':'time','worker_box':'closed','rule_motion':'rule'})
        install.set_enabled(False)
        self.assertEqual(json.loads(policy.read_text())['side_width'],48)
        # A stored appearance choice (position, theme, shade, route line, rule motion) survives both toggles.
        chosen={'position':'left','theme':'mono','shade':'medium','route_line':'model','worker_box':'open','rule_motion':'off'}
        policy.write_text(json.dumps({**json.loads(policy.read_text()),**chosen}))
        for enabled in (True,False):
            install.set_enabled(enabled)
            stored=json.loads(policy.read_text())
            self.assertEqual({key:stored[key] for key in chosen},chosen)
            self.assertEqual({key:install._client().display_policy()[key] for key in chosen},chosen)

    def test_enable_and_disable_restore_a_profile_without_its_own_final_lf(self):
        before = b"alias keep='printf keep'"
        self.profile.write_bytes(before)
        install.set_enabled(True)
        install.set_enabled(True)  # Repeated ensure preserves the separator provenance.
        install.set_enabled(False)
        self.assertEqual(self.profile.read_bytes(), before)

    def test_disable_preserves_lines_appended_after_the_owned_block(self):
        for suffix in (b"export AFTER=two\n", b"\nexport AFTER=two\n", b"# appended comment"):
            with self.subTest(suffix=suffix):
                self.profile.write_bytes(b"export BEFORE=one")
                install.set_enabled(True)
                with self.profile.open("ab") as stream:
                    stream.write(suffix)
                install.set_enabled(False)
                self.assertEqual(self.profile.read_bytes(), b"export BEFORE=one\n" + suffix)
                if b"AFTER" in suffix:
                    result = subprocess.run(["/bin/bash", "--noprofile", "--norc", "-c",
                        'source "$1"; printf "%s|%s" "$BEFORE" "$AFTER"', "fixture", str(self.profile)],
                        env={"HOME": str(self.home), "PATH": "/usr/bin:/bin"},
                        capture_output=True, text=True, check=True)
                    self.assertEqual(result.stdout, "one|two")

    def test_changed_launcher_is_preserved_before_any_profile_or_policy_change(self):
        target = install._bin() / "claude";target.parent.mkdir(parents=True)
        target.write_bytes(b"#!/bin/sh\n# user-owned command\n")
        before = self.profile.read_bytes()
        with self.assertRaisesRegex(ValueError, "foreign"):
            install.set_enabled(True)
        self.assertEqual(target.read_bytes(), b"#!/bin/sh\n# user-owned command\n")
        self.assertEqual(self.profile.read_bytes(), before)
        self.assertFalse(install._client().policy_path().exists())

    def test_dry_run_has_no_writes(self):
        before = self.profile.read_bytes()
        self.assertEqual(install.set_enabled(True, dry_run=True)["status"], "planned")
        self.assertEqual(self.profile.read_bytes(), before)
        self.assertFalse(install._bin().exists())
        self.assertFalse(install._client().policy_path().exists())

    def found_by(self, *flags):
        """Resolve the three agents in an interactive or login Bash."""
        return subprocess.run(["/bin/bash", *flags, "-c", LOOKUP], env={"HOME": str(self.home),
            "PATH": str(self.native), "TERM": "dumb"}, capture_output=True, text=True, check=True,
            timeout=10).stdout.splitlines()

    def test_a_login_shell_finds_the_panel_too(self):
        # Ubuntu's own ~/.profile: it reads ~/.bashrc, then puts ~/.local/bin first.
        login = self.home / ".profile"
        login.write_text('if [ -n "$BASH_VERSION" ]; then\n    . "$HOME/.bashrc"\nfi\n'
                         'if [ -d "$HOME/.local/bin" ] ; then\n    PATH="$HOME/.local/bin:$PATH"\nfi\n')
        login.chmod(0o600)
        native_bin = self.home / ".local/bin"
        native_bin.mkdir(parents=True)
        for harness in install.HARNESSES:
            shutil.copy2(self.native / harness, native_bin / harness)
        before = {path: path.read_bytes() for path in (self.profile, login)}
        native = [str(native_bin / harness) for harness in install.HARNESSES]
        panel = [str(install._bin() / harness) for harness in install.HARNESSES]
        self.assertEqual(self.found_by("-l"), native)
        # An older install has the block in ~/.bashrc alone; its next update adds the other.
        with patch.object(install, "_login_profiles", return_value=[]):
            install.set_enabled(True)
        self.assertEqual((self.found_by("-i"), self.found_by("-l")), (panel, native))
        self.assertTrue(install.ensure()["changed"])
        self.assertEqual((self.found_by("-i"), self.found_by("-l"), self.found_by("-l", "-i")), (panel,) * 3)
        self.assertFalse(install.ensure()["changed"])
        for path in before:
            self.assertEqual(path.read_bytes().count(install.START), 1)
        # A file bash reads first now hides ~/.profile; turning the panel off still cleans both.
        first = self.home / ".bash_profile"
        first.write_text('. "$HOME/.profile"\n'); first.chmod(0o600)
        install.ensure()
        self.assertIn(install.START, first.read_bytes())
        install.set_enabled(False)
        self.assertEqual({path: path.read_bytes() for path in before}, before)
        self.assertEqual(first.read_text(), '. "$HOME/.profile"\n')

    def test_a_login_file_that_is_missing_or_a_link_is_left_as_it_is(self):
        install.set_enabled(True)
        self.assertEqual(sorted(path.name for path in self.home.iterdir() if path.is_file()), [".bashrc"])
        install.set_enabled(False)
        shared = self.root / "dotfiles-profile"
        shared.write_text("# shared\n")
        (self.home / ".profile").symlink_to(shared)
        self.assertEqual(install.set_enabled(True)["profile"]["login"], [])
        self.assertTrue(install._client().policy()[0])
        self.assertEqual(shared.read_text(), "# shared\n")

    def run_shell(self, *args, exit_code=0):
        import installer
        with contextlib.redirect_stdout(io.StringIO()) as output:
            result = installer.main(["session", "shell", *args])
        self.assertEqual(result, exit_code, output.getvalue())
        return output.getvalue()

    def assert_login_skipped(self, output, path, reason, *, block_may_remain=False):
        result = json.loads(output)
        self.assertEqual(result["exit"], 0)
        self.assertEqual(result["session_shell"]["profile"].get("skipped_login"), [
            {"path": str(path), "reason": reason, "block_may_remain": block_may_remain},
        ])
        self.assertEqual(len(result["lines"]), 2)
        self.assertIn(str(path), result["lines"][1])
        return result["lines"][1]

    @unittest.skipIf(os.geteuid() == 0, "requires a user who cannot read a mode-000 file")
    def test_an_unreadable_first_login_file_does_not_block_enable(self):
        blocked = self.home / ".bash_profile"
        fallback = self.home / ".bash_login"
        original = b"# user-owned unreadable profile\n"
        login = b'. "$HOME/.bashrc"\nPATH="$HOME/.local/bin:$PATH"\n'
        blocked.write_bytes(original)
        fallback.write_bytes(login)
        fallback.chmod(0o600)
        rc_before = self.profile.read_bytes()
        blocked.chmod(0)
        try:
            self.assertFalse(os.access(blocked, os.R_OK))
            output = self.run_shell("enable", "--json")
            self.assertTrue(install._client().policy()[0])
            self.assertEqual(self.found_by("-i"), [str(install._bin() / h) for h in install.HARNESSES])
            self.assertEqual(fallback.read_bytes(), login)
            self.assertEqual(blocked.stat().st_mode & 0o777, 0)
            self.assertIn("could not read it", self.assert_login_skipped(output, blocked, "unreadable"))
        finally:
            blocked.chmod(0o600)
        self.assertEqual(blocked.read_bytes(), original)
        install.set_enabled(False)
        self.assertEqual(self.profile.read_bytes(), rc_before)

    @unittest.skipIf(os.geteuid() == 0, "requires a user who cannot read a mode-000 file")
    def test_unreadable_login_warning_reaches_install_and_disable(self):
        import installer
        login = self.home / ".profile"
        login.write_bytes(b"# user-owned login profile\n")
        login.chmod(0o600)
        rc_before = self.profile.read_bytes()
        login.chmod(0)
        try:
            lines = []
            installer._ensure_session_shell(lines, default_enabled=True)
            self.assertEqual(lines, ["session shell: enabled",
                                     f"Skipped Bash login file {str(login)!r} (could not read it)."])
            self.assertEqual(self.run_shell("enable").splitlines(), lines)
        finally:
            login.chmod(0o600)
        install.ensure()
        installed = login.read_bytes()
        self.assertIn(install.START, installed)
        login.chmod(0)
        try:
            with patch.dict(os.environ, {"FLEET_NOW_LANG": "ko"}):
                output = self.run_shell("disable", "--json")
            line = self.assert_login_skipped(output, login, "unreadable", block_may_remain=True)
            self.assertEqual(line, f"Bash 로그인 파일 {str(login)!r} 건너뜀 (읽을 수 없음). "
                                   "이 파일에 패널 설정 블록이 남아 있을 수 있습니다.")
            self.assertFalse(install._client().policy()[0])
            self.assertEqual(self.profile.read_bytes(), rc_before)
            self.assertEqual(login.stat().st_mode & 0o777, 0)
        finally:
            login.chmod(0o600)
        self.assertEqual(login.read_bytes(), installed)

    def test_a_login_file_replaced_by_a_symlink_before_writing_is_preserved(self):
        login = self.home / ".profile"
        login.write_bytes(b'. "$HOME/.bashrc"\nPATH="$HOME/.local/bin:$PATH"\n')
        login.chmod(0o600)
        shared = self.home / "dotfiles-profile"
        shared.write_bytes(b"# user-managed dotfile\n")
        pending = self.home / ".profile.next"
        pending.symlink_to(shared)
        rc_before = self.profile.read_bytes()
        write = install._write

        def after_interactive_write(path, *args, **kwargs):
            result = write(path, *args, **kwargs)
            if path == self.profile:
                # destructive-ok: reason=simulate a dotfile manager after validation; boundary=two paths in this test's fake HOME
                os.replace(pending, login)
            return result

        with patch.object(install, "_write", side_effect=after_interactive_write):
            output = self.run_shell("enable", "--json")
        self.assertTrue(install._client().policy()[0])
        self.assertIn(install.START, self.profile.read_bytes())
        self.assertTrue(login.is_symlink(), "the installer replaced the new login symlink")
        self.assertEqual(login.readlink(), shared)
        self.assertEqual(shared.read_bytes(), b"# user-managed dotfile\n")
        self.assert_login_skipped(output, login, "symlink")
        output = self.run_shell("disable", "--json")
        self.assert_login_skipped(output, login, "symlink", block_may_remain=True)
        self.assertEqual(self.profile.read_bytes(), rc_before)
        self.assertEqual(login.readlink(), shared)

    def test_a_concurrently_edited_login_file_reports_incomplete_cleanup(self):
        login = self.home / ".profile"
        login.write_bytes(b"# user login profile\n")
        login.chmod(0o600)
        rc_before = self.profile.read_bytes()
        install.set_enabled(True)
        installed = login.read_bytes()
        appended = b"export LOCAL_CHANGE=yes\n"
        write = install._write

        def edit_before_login_write(path, *args, **kwargs):
            if path == login:
                with path.open("ab") as stream:
                    stream.write(appended)
            return write(path, *args, **kwargs)

        with patch.object(install, "_write", side_effect=edit_before_login_write):
            output = self.run_shell("disable", "--json")
        warning = self.assert_login_skipped(output, login, "changed", block_may_remain=True)
        self.assertIn("changed during the update", warning)
        self.assertIn("panel block may still be in this file", warning)
        self.assertEqual(login.read_bytes(), installed + appended)
        self.assertEqual(self.profile.read_bytes(), rc_before)
        self.assertFalse(install._client().policy()[0])

    def test_large_login_file_is_skipped_before_adding_an_unreadable_block(self):
        login = self.home / ".profile"
        limit = install.safe_fs.STATE_PAYLOAD_LIMIT
        for size in (limit - 1, limit):
            with self.subTest(size=size):
                original = b"#" + b"a" * (size - 1)
                login.write_bytes(original)
                login.chmod(0o600)
                output = self.run_shell("enable", "--json")
                self.assertEqual(login.stat().st_size, size)
                self.assert_login_skipped(output, login, "too_large")
                self.assertEqual(login.read_bytes(), original)
                self.assertEqual(self.run_shell("disable").splitlines(), ["session shell: disabled"])

        # A previous version could leave a block that made the file exceed the read limit.
        legacy = install._profile_payload(original, True, fish=False)
        self.assertGreater(len(legacy), limit)
        fits = original[:-(len(legacy) - limit)]
        login.write_bytes(fits)
        self.run_shell("enable")
        self.assertEqual(login.stat().st_size, limit)
        self.run_shell("disable")
        self.assertEqual(login.read_bytes(), fits)

        login.write_bytes(legacy)
        output = self.run_shell("disable", "--json")
        self.assert_login_skipped(output, login, "too_large", block_may_remain=True)
        self.assertEqual(login.read_bytes(), legacy)

    @unittest.skipUnless(ZSH, "requires Zsh")
    def test_zsh_without_bash_on_path_does_not_edit_login_profiles(self):
        os.environ.update(SHELL=ZSH, ZDOTDIR=str(self.home))
        self.assertIsNone(shutil.which("bash"))
        # destructive-ok: reason=only Zsh has a startup file in this fixture; boundary=the fake .bashrc created by setUp
        self.profile.unlink()
        rc, login = self.home / ".zshrc", self.home / ".profile"
        rc_before, login_before = b"export KEEP=one", b"export KEEP=two\n"
        rc.write_bytes(rc_before)
        rc.chmod(0o600)
        login.write_bytes(login_before)

        install.set_enabled(True)
        self.assertFalse(install.ensure()["changed"])
        result = subprocess.run([ZSH, "-dfc", '. "$ZDOTDIR/.zshrc"\n' + LOOKUP],
                                capture_output=True, text=True, check=True, timeout=10)
        self.assertEqual(result.stdout.splitlines(), [str(install._bin() / h) for h in install.HARNESSES])
        self.assertEqual(rc.read_bytes().count(install.START), 1)
        self.assertFalse(self.profile.exists())
        install.set_enabled(False)
        self.assertEqual(rc.read_bytes(), rc_before)
        self.assertEqual(login.read_bytes(), login_before)

    def test_each_shell_has_one_startup_file_and_an_unknown_one_none(self):
        zdotdir, config = self.root / "zdot", self.root / "config"
        for shell, expected in (("/bin/sh", self.profile), ("/bin/zsh", zdotdir / ".zshrc"),
                                ("/usr/bin/fish", config / "fish/conf.d/hearting-session-shell.fish"), ("/bin/tcsh", None)):
            with self.subTest(shell), patch.dict(os.environ, {"SHELL": shell, "ZDOTDIR": str(zdotdir)}):
                self.assertEqual(install._profile_path(), expected)

    def test_an_unsafe_startup_file_is_kept_and_the_reason_says_how_to_go_on(self):
        before = self.profile.read_bytes()
        self.profile.chmod(0o664)
        said = self.run_shell("enable", exit_code=1)
        self.assertIn(f"run chmod go-w {self.profile}, then run this again", said)
        elsewhere = self.home / "dotfiles-bashrc"
        self.profile.chmod(0o600)
        self.profile.rename(elsewhere)
        self.profile.symlink_to(elsewhere)
        said = self.run_shell("enable", exit_code=1)
        self.assertIn(f"{self.profile} is a link to {elsewhere.resolve()}", said)
        self.assertTrue(self.profile.is_symlink())
        self.assertEqual(elsewhere.read_bytes(), before)

    @unittest.skipUnless(os.name == "posix" and os.access("/var/tmp", os.W_OK), "requires a sticky /var/tmp")
    def test_a_system_directory_above_the_startup_file_is_no_reason_to_refuse(self):
        # /var is root's and not writable by this user, which is safe.
        with tempfile.TemporaryDirectory(dir="/var/tmp") as temporary:
            install._validate_profile_path(Path(temporary) / ".bashrc")

    def test_a_parent_another_user_can_change_is_refused(self):
        foreign = self.root / "foreign"
        (foreign / "owned").mkdir(parents=True)
        foreign.chmod(0o777)
        real_stat = Path.stat

        def another_owner(candidate, *args, **options):
            info = real_stat(candidate, *args, **options)
            return SimpleNamespace(st_mode=info.st_mode, st_uid=os.geteuid() + 1) if candidate == foreign else info

        with patch.object(Path, "stat", another_owner), self.assertRaisesRegex(ValueError, "parent is not owner-writable"):
            install._validate_profile_path(foreign / "owned/.bashrc")

    def enable_ready_panel(self):
        node = self.native / "node"
        node.write_text('#!/bin/sh\ncase "$1 $2" in\n'
                        '"--version ") echo v24.19.0 ;;\n'
                        '"-p process.execPath") printf "%s\\n" "$0" ;;\n'
                        '"-p process.versions.modules") echo 137 ;;\n'
                        '*) exit 2 ;;\nesac\n')
        node.chmod(0o755)
        target = install._entry().asset_root(str(node))
        target.mkdir(parents=True)
        (target / "ready.json").write_text(json.dumps({"key": target.name}))
        os.environ["FLEET_NOW_LANG"] = "en"
        self.run_shell("enable")

    def terminal_output(self, command):
        master, terminal = pty.openpty()
        try:
            result = subprocess.run(["/bin/bash", "--noprofile", "--norc", "-o", "pipefail", "-c", command],
                                    stdin=terminal, stdout=terminal, stderr=subprocess.PIPE,
                                    text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            os.set_blocking(master, False)
            return os.read(master, 8192).decode().replace("\r\n", "\n")
        finally:
            os.close(terminal)
            os.close(master)

    def test_status_json_keeps_terminal_context_through_a_pipe(self):
        self.enable_ready_panel()
        args = [*SHELL_CLI, "status", "--json"]
        command = shlex.join(args)
        direct = json.loads(self.terminal_output(command))
        piped = json.loads(self.terminal_output(f"test -t 0 && {command} | /bin/cat"))
        headless = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True,
                                  text=True, check=True, timeout=15)
        self.assertEqual(direct["session_shell"]["native_here"], list(install.HARNESSES))
        self.assertIn("claude, codex, opencode still open without the panel", direct["lines"][1])
        self.assertEqual(piped["session_shell"], direct["session_shell"])
        self.assertNotIn("native_here", json.loads(headless.stdout)["session_shell"])

    def test_shell_json_with_closed_stdin_or_stderr(self):
        self.enable_ready_panel()
        npm = self.native / "npm"
        npm.write_bytes(b"#!/bin/sh\nexit 2\n")
        npm.chmod(0o755)
        (self.native / "python3").symlink_to(Path(sys.executable).resolve())
        launcher = ["/bin/sh", str(ROOT / "tools/install/harness.sh"), "session", "shell"]
        actions = [(("status",), "enabled"), (("status", "--dry-run"), "enabled"),
                   (("enable", "--dry-run"), "planned"), (("disable",), "disabled"), (("enable",), "enabled")]
        with patch.dict(os.environ, {"PATH": f"{self.native}{os.pathsep}{os.defpath}"}):
            for redirect in ("0<&-", "2>&-", "0<&- 2>&-"):
                for args, expected in actions:
                    with self.subTest(redirect=redirect, args=args):
                        command = shlex.join([*launcher, *args, "--json"])
                        process = subprocess.run(
                            ["/bin/bash", "--noprofile", "--norc", "-c", f"exec {command} {redirect}"],
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
                        self.assertEqual(process.returncode, 0, process.stderr + process.stdout)
                        result = json.loads(process.stdout)
                        self.assertEqual(result["exit"], 0)
                        self.assertEqual(result["session_shell"]["status"], expected)
                        self.assertNotIn("native_here", result["session_shell"])
                        self.assertEqual(install._client().policy()[0], expected != "disabled")
                        self.assertEqual(install.START in self.profile.read_bytes(), expected != "disabled")

    def test_status_recognizes_the_launcher_through_path_aliases(self):
        self.enable_ready_panel()
        launcher_bin = install._bin()
        alias = self.root / "launcher-alias"
        alias.symlink_to(launcher_bin, target_is_directory=True)
        command = shlex.join([*SHELL_CLI, "status"])
        for path in (f"{launcher_bin}/.", str(alias)):
            with self.subTest(path=path), patch.dict(os.environ, {"PATH": f"{path}:{self.native}"}):
                found, *status = self.terminal_output(f"command -v claude\n{command}").splitlines()
                self.assertTrue(Path(found).samefile(launcher_bin / "claude"))
                self.assertEqual(status, ["session shell: enabled"])

    def test_modified_profile_block_is_not_overwritten(self):
        install.set_enabled(True)
        self.profile.write_bytes(self.profile.read_bytes().replace(b'export PATH=', b'export CUSTOM='))
        before = self.profile.read_bytes()
        with self.assertRaisesRegex(ValueError, "preserved"):
            install.set_enabled(False)
        self.assertEqual(self.profile.read_bytes(), before)
        self.assertFalse(install._client().policy()[0])

    def test_an_edited_login_end_marker_is_kept_as_a_comment(self):
        login = self.home / ".profile"
        original = b'. "$HOME/.bashrc"\nPATH="$HOME/.local/bin:$PATH"\n'
        login.write_bytes(original)
        login.chmod(0o600)
        install.set_enabled(True)
        installed = login.read_bytes()
        edited = installed.replace(install.END + b"\n", install.END + b" export USER_COMMENT=one\n")
        login.write_bytes(edited)

        def login_value():
            return subprocess.run(["/bin/bash", "-lc", 'printf "%s" "$USER_COMMENT"'],
                                  env={"HOME": str(self.home), "PATH": str(self.native)},
                                  capture_output=True, text=True, timeout=10, check=True).stdout

        self.assertEqual(login_value(), "")
        result = json.loads(self.run_shell("disable", "--json", exit_code=1))
        self.assertIn("changed session shell profile block preserved", result["lines"][0])
        self.assertEqual(login.read_bytes(), edited)
        self.assertEqual(login_value(), "")

        # A separate line belongs to the user and must survive removal of the exact block.
        user_line = b"export USER_COMMENT=one\n"
        for ending in (b"\n", b"\r\n"):
            with self.subTest(ending=ending):
                login.write_bytes(installed[:-1] + ending + user_line)
                self.run_shell("disable")
                self.assertEqual(login.read_bytes(), original + user_line)
                self.assertEqual(login_value(), "one")


if __name__ == "__main__":
    unittest.main()
