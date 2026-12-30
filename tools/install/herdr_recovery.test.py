"""Portable Herdr recovery: synthetic snapshot/check/list/restore, memory round trip, native checks.

Default suites use only synthetic layouts and conversations, fake runtime launchers that record
any launch in a sentinel file, and private roots. `NativeRecoveryTests` (opt in with
HEARTING_REQUIRE_NATIVE_RECOVERY=1) starts the installed Herdr in a disposable XDG root.
"""

from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import argparse
import contextlib
import copy
import datetime as dt
import fcntl
import hashlib
import json
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import tempfile
import threading
import time
import tracemalloc
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "tools" / "memory" / "tests"))
import fixture_env  # noqa: E402
import herdr_recovery as rec  # noqa: E402
from tidy_isolation import bytecode_env  # noqa: E402

HARNESS = ROOT / "tools" / "install" / "harness.sh"
MEM = ROOT / "tools" / "memory" / "mem.py"
CLAUDE_ID = "11111111-1111-4111-8111-111111111111"
CODEX_ID = "22222222-2222-4222-8222-222222222222"
LOST_ID = "33333333-3333-4333-8333-333333333333"
OPENCODE_ID = "ses_synth0001abcdef"
AUTH_SENTINEL = "AUTHSENTINEL-do-not-copy-7f3a"
FINAL = {"claude": "FINAL-CLAUDE-MARK", "codex": "FINAL-CODEX-MARK", "opencode": "FINAL-OPENCODE-MARK"}

FAKE_HERDR = r"""#!/bin/sh
case "$1" in
  --version) echo "herdr 0.6.6"; exit 0;;
  session) if [ "$2" = list ]; then
             if [ -n "${HEARTING_FAKE_HERDR_LIST:-}" ] && [ -f "$HEARTING_FAKE_HERDR_LIST" ]; then cat "$HEARTING_FAKE_HERDR_LIST"; else echo '{"sessions":[]}'; fi
             exit 0; fi;;
esac
echo "LAUNCHED herdr $*" >> "$HEARTING_SENTINEL"; exit 2
"""
FAKE_AGENT = r"""#!/bin/sh
if [ "$1" = --version ]; then echo "%(ver)s"; exit 0; fi
echo "LAUNCHED %(name)s $*" >> "$HEARTING_SENTINEL"; exit 0
"""
FAKE_OPENCODE = r"""#!/bin/sh
case "$1" in
  --version) echo "1.17.13"; exit 0;;
  export) f="$HEARTING_FAKE_OC_DIR/$2.json"; [ -f "$f" ] && { cat "$f"; exit 0; }; exit 1;;
  import) echo "IMPORT $2" >> "$HEARTING_SENTINEL"; exit 0;;
esac
echo "LAUNCHED opencode $*" >> "$HEARTING_SENTINEL"; exit 0
"""
FAKE_OPENCODE_V2 = r"""#!/bin/sh
# v2: `export` and `import` exist only below `session`; an unknown word is a directory and prints the help.
case "$1 $2" in
  "--version ") echo "opencode v2.0.32"; exit 0;;
  "service status") cat "$HEARTING_FAKE_OC_DIR/service"; exit 0;;
  "session export") echo "EXPORT $*" >> "$HEARTING_SENTINEL"; for id in "$@"; do :; done; cat "$HEARTING_FAKE_OC_DIR/$id.json"; exit 0;;
  "session import") echo "IMPORT $*" >> "$HEARTING_SENTINEL"; exit 0;;
esac
echo "DESCRIPTION"; exit 0
"""


def keep_runner_bytecode(env: dict) -> None:
    """fixture_env turns bytecode off; the test runner's own folder is private to this suite."""
    chosen = bytecode_env()
    if "PYTHONPYCACHEPREFIX" in chosen:
        env.pop("PYTHONDONTWRITEBYTECODE", None)
    env.update(chosen)


def tree_state(root: Path) -> list:
    """Bytes-level picture of a tree (files by digest, links by target), for no-change assertions."""
    out = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in sorted(dirnames + filenames):
            full = Path(dirpath) / name
            if full.is_symlink():
                out.append((str(full), "link", os.readlink(full)))
            elif full.is_file():
                out.append((str(full), "file", hashlib.sha256(full.read_bytes()).hexdigest()))
            else:
                out.append((str(full), "dir"))
    return sorted(out)


def pane_node(n):
    return {"Pane": n}


def split(direction, ratio, first, second):
    return {"Split": {"direction": direction, "ratio": ratio, "first": first, "second": second}}


_OPENED = None


def _note_open(event, args):
    if event == "open" and _OPENED is not None and isinstance(args[0], (str, bytes, os.PathLike)):
        _OPENED.append((os.fsdecode(args[0]), args[1], args[2] or 0))


sys.addaudithook(_note_open)


@contextlib.contextmanager
def store_reads(store: Path):
    """``{path below the store: its size}`` of every store file opened for reading inside the block: an upper bound of
    the bytes read from there. Opening is seen below every reader (`open`, `os.open`, `gzip`, `shutil`)."""
    global _OPENED
    _OPENED, seen = [], {}
    try:
        yield seen
    finally:
        opened, _OPENED = _OPENED, None
        for name, mode, flags in opened:
            path = Path(os.path.abspath(name))
            writes_only = flags & os.O_ACCMODE == os.O_WRONLY and "+" not in (mode or "")
            if path.is_relative_to(store) and not writes_only and not flags & os.O_DIRECTORY and path.name != ".lock":
                parts = path.relative_to(store).parts       # <identity>/<endpoint>/<generation or stage>/<member>
                member = "/".join(parts[3:]) or parts[-1]
                final = next(iter(store.glob(f"*/*/gen-*/{member}")), path) if not path.exists() else path
                seen[member] = seen.get(member, 0) + (final.stat().st_size if final.exists() else 0)


class Fixture(unittest.TestCase):
    """One synthetic host: private HOME/XDG, native roots, fake launchers, a restricted backup root."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="hrec-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(os.path.realpath(self.tmp.name))
        self.sentinel = self.root / "sentinel.log"
        self.host = self.make_host("a")
        self.backup = self.root / "backup"
        self.backup.mkdir(mode=0o700)
        self.cwd = self.root / "work" / "proj"
        self.cwd.mkdir(parents=True)
        self.state = self.synthetic_state()
        self.install_state(self.host, self.state)

    # -- hosts and fixtures ----------------------------------------------------

    def make_host(self, name, identity=None):
        base = self.root / f"host-{name}"
        for sub in ("home", "xdg", "claude", "codex", "bin", "oc", "tmp"):
            (base / sub).mkdir(parents=True)
        for tool, ver in (("claude", "2.1.353"), ("codex", "0.179.0")):
            self.script(base / "bin" / tool, FAKE_AGENT % {"name": tool, "ver": ver})
        self.script(base / "bin" / "herdr", FAKE_HERDR)
        self.script(base / "bin" / "opencode", FAKE_OPENCODE)
        env = fixture_env.build_environment(base, ROOT, base={"PATH": f"{base / 'bin'}:{Path(sys.executable).parent}:/usr/bin:/bin"})
        env.update({"HOME": str(base / "home"), "XDG_CONFIG_HOME": str(base / "xdg"),
                    "CLAUDE_CONFIG_DIR": str(base / "claude"), "CODEX_HOME": str(base / "codex"),
                    "HEARTING_RECOVERY_IDENTITY": identity or f"host-{name}", "HEARTING_SENTINEL": str(self.sentinel),
                    "HEARTING_FAKE_OC_DIR": str(base / "oc"), "TMPDIR": str(base / "tmp"), "AGENT_HOME": str(ROOT),
                    "LANG": "C.UTF-8"})
        keep_runner_bytecode(env)
        return {"base": base, "env": env}

    @staticmethod
    def script(path: Path, text: str) -> None:
        path.write_text(text)
        path.chmod(0o755)

    def synthetic_state(self):
        cwd = str(self.cwd)
        agent = lambda runtime, ident: {"agent": runtime, "kind": "id", "source": f"herdr:{runtime}", "value": ident}  # noqa: E731
        return {"version": 3, "active": 1, "selected": 1, "agent_panel_scope": "AllWorkspaces", "sidebar_width": 32,
                "sidebar_section_split": 0.5, "collapsed_space_keys": [],
                "workspaces": [
                    {"id": "w-alpha", "custom_name": "alpha", "identity_cwd": cwd, "active_tab": 0,
                     "worktree_space": {"key": "k-1", "label": "alpha", "repo_root": cwd, "checkout_path": cwd,
                                        "is_linked_worktree": False},
                     "tabs": [{"custom_name": None, "zoomed": False, "focused": 2, "root_pane": 1,
                               "layout": split("Horizontal", 0.4, pane_node(1), split("Vertical", 0.5, pane_node(2), pane_node(3))),
                               "panes": {"1": {"cwd": cwd, "agent_session": agent("claude", CLAUDE_ID)},
                                         "2": {"cwd": cwd, "agent_session": agent("codex", CODEX_ID)},
                                         "3": {"cwd": cwd}}}]},
                    {"id": "w-beta", "custom_name": None, "identity_cwd": cwd, "active_tab": 1,
                     "tabs": [{"custom_name": "one", "zoomed": False, "focused": 1, "root_pane": 1, "layout": pane_node(1),
                               "panes": {"1": {"cwd": cwd, "agent_session": agent("opencode", OPENCODE_ID)}}},
                              {"custom_name": None, "zoomed": True, "focused": 5, "root_pane": 4,
                               "layout": split("Vertical", 0.3, pane_node(4), pane_node(5)),
                               "panes": {"4": {"cwd": cwd}, "5": {"cwd": cwd, "agent_session": agent("claude", LOST_ID)}}}]}]}

    def source_dir(self, host, name="default"):
        base = Path(host["env"]["XDG_CONFIG_HOME"]) / "herdr"
        return base if name == "default" else base / "sessions" / name

    def install_state(self, host, state, name="default"):
        d = self.source_dir(host, name)
        d.mkdir(parents=True, exist_ok=True)
        (d / "session.json").write_text(json.dumps(state, indent=2))
        (d / "session-history.json").write_text('{"screen": "TERMINAL-SCREEN-SENTINEL"}')
        (d / "config.toml").write_text("[session]\nhook_command = \"AUTHSENTINEL-config-do-not-copy\"\n")

    def install_conversations(self, host):
        claude = Path(host["env"]["CLAUDE_CONFIG_DIR"])
        (claude / "projects" / "-work-proj").mkdir(parents=True, exist_ok=True)
        lines = [{"type": "user", "sessionId": CLAUDE_ID, "cwd": str(self.cwd), "message": FINAL["claude"]}]
        (claude / "projects" / "-work-proj" / f"{CLAUDE_ID}.jsonl").write_text("\n".join(json.dumps(l) for l in lines) + "\n")
        (claude / ".credentials.json").write_text(json.dumps({"token": AUTH_SENTINEL}))
        codex = Path(host["env"]["CODEX_HOME"])
        day = codex / "sessions" / "2026" / "12" / "21"
        day.mkdir(parents=True, exist_ok=True)
        meta = {"type": "session_meta", "payload": {"id": CODEX_ID, "cwd": str(self.cwd)}}
        turn = {"type": "event_msg", "payload": {"message": FINAL["codex"]}}
        (day / f"rollout-2026-12-21T10-00-00-{CODEX_ID}.jsonl").write_text(json.dumps(meta) + "\n" + json.dumps(turn) + "\n")
        (codex / "auth.json").write_text(json.dumps({"OPENAI_API_KEY": AUTH_SENTINEL}))
        (Path(host["env"]["HEARTING_FAKE_OC_DIR"]) / f"{OPENCODE_ID}.json").write_text(json.dumps(
            {"info": {"id": OPENCODE_ID, "directory": str(self.cwd)}, "messages": [{"text": FINAL["opencode"]}]}))

    # -- command helpers ----------------------------------------------------------

    def cli(self, host, *args, expect=None):
        env = dict(host["env"])
        done = subprocess.run([str(HARNESS), "session", "recovery", *args, "--json"], env=env, text=True,
                              capture_output=True, timeout=120, stdin=subprocess.DEVNULL)
        try:
            data = json.loads(done.stdout)
        except ValueError:
            self.fail(f"not JSON: {done.stdout!r} {done.stderr!r}")
        if expect is not None:
            self.assertEqual(done.returncode, expect, done.stdout + done.stderr)
        data["_code"] = done.returncode
        return data

    def snapshot(self, host=None, *extra, expect=0):
        host = host or self.host
        return self.cli(host, "snapshot", "--backup-root", str(self.backup), *extra, expect=expect)

    def launches(self):
        return [l for l in (self.sentinel.read_text().splitlines() if self.sentinel.exists() else []) if l.startswith("LAUNCHED")]

    def manifest(self, bundle):
        return json.loads((Path(bundle) / "manifest.json").read_text())

    def mapping_tuples(self, mapping):
        return sorted((e["workspace"], e["tab"], e["pane"], e["runtime"], e["native_id"]) for e in mapping)

    EXPECTED_MAPPING = sorted([("w-alpha", 0, "1", "claude", CLAUDE_ID), ("w-alpha", 0, "2", "codex", CODEX_ID),
                               ("w-beta", 0, "1", "opencode", OPENCODE_ID), ("w-beta", 1, "5", "claude", LOST_ID)])

    def gens(self, host=None, name="default"):
        ns = self.backup / (host or self.host)["env"]["HEARTING_RECOVERY_IDENTITY"] / name
        return sorted(p for p in ns.glob("gen-*")) if ns.is_dir() else []


class SnapshotRestoreTests(Fixture):

    def test_three_runtime_roundtrip_through_the_public_command(self):
        self.install_conversations(self.host)
        source_before = tree_state(self.source_dir(self.host))
        snap = self.snapshot()
        self.assertEqual(snap["status"], "partial")           # one conversation (LOST_ID) was never on disk
        self.assertEqual(snap["summary"], {"workspaces": 2, "tabs": 3, "panes": 6, "agent_panes": 4,
                                           "resume_eligible": 3, "mapping_only": 1, "mapping_invalid": 0})
        self.assertTrue(snap["backup_path"].startswith(str(self.backup)))
        self.assertTrue(snap["runtime_path"].startswith(self.host["env"]["XDG_CONFIG_HOME"]))
        self.assertNotEqual(snap["backup_path"], snap["runtime_path"])
        self.assertEqual(snap["omissions"], [{"pane": "5", "reason": "payload-not-found"}])
        self.assertEqual(tree_state(self.source_dir(self.host)), source_before)   # source bytes untouched
        manifest = self.manifest(snap["backup_path"])
        self.assertEqual(self.mapping_tuples(manifest["mapping"]), self.EXPECTED_MAPPING)
        status = {e["native_id"]: e["status"] for e in manifest["mapping"]}
        self.assertEqual(status, {CLAUDE_ID: "resume-eligible", CODEX_ID: "resume-eligible",
                                  OPENCODE_ID: "resume-eligible", LOST_ID: "mapping-only"})
        self.assertEqual(manifest["producer"]["runtime_versions"],
                         {"claude": "2.1.353", "codex": "0.179.0", "opencode": "1.17.13"})
        self.assertEqual(manifest["producer"]["herdr_version"], "0.6.6")
        # Saved layout kept as captured; terminal history and config are never members.
        members = {m["path"] for m in manifest["members"]}
        self.assertEqual(members, {"herdr/session.json", "conversations/000-claude.jsonl.000000",
                                   "conversations/001-codex.jsonl.000000", "conversations/002-opencode.json"})

        checked = self.cli(self.host, "check", "--bundle", snap["backup_path"], expect=0)
        self.assertEqual(checked["status"], "partial")
        self.assertIn("workflow-state-not-transferred", {f["code"] for f in checked["findings"]})
        self.assertEqual(self.cli(self.host, "check", "--latest", "--backup-root", str(self.backup), "--require-complete",
                                  expect=1)["status"], "incomplete")

        # Another host: empty native homes, no live Herdr state; dry-run writes nothing and launches nothing.
        other = self.make_host("b")
        into = other["base"] / "restored"
        before = tree_state(other["base"])
        dry = self.cli(other, "restore", "--bundle", snap["backup_path"], "--into", str(into), expect=0)
        self.assertEqual(dry["status"], "dry-run")
        self.assertEqual(tree_state(other["base"]), before)
        self.assertFalse(into.exists())
        self.assertEqual(dry["layout"]["panes"], 6)
        panes = {p["native_id"]: p for p in dry["panes"]}
        self.assertEqual(panes[CLAUDE_ID]["reopen"], f"claude --resume {CLAUDE_ID}")
        self.assertEqual(panes[CODEX_ID]["reopen"], f"codex resume {CODEX_ID}")
        self.assertEqual(panes[OPENCODE_ID]["reopen"], f"opencode -s {OPENCODE_ID}")
        self.assertEqual(panes[CLAUDE_ID]["payload"], "ready")
        self.assertEqual(panes[LOST_ID]["payload"], "conversation-unavailable")
        self.assertEqual(self.launches(), [])

        # --apply builds a new isolated root only; refs stay inert because native resume is off.
        applied = self.cli(other, "restore", "--bundle", snap["backup_path"], "--into", str(into), "--apply", expect=0)
        self.assertEqual(applied["status"], "staged")
        staged = json.loads((into / "xdg-config" / "herdr" / "session.json").read_text())
        state, mapping, _ = rec.normalize_state(staged)
        self.assertEqual(state, manifest["state"])                                    # layout, focus, geometry, cwd
        self.assertEqual(self.mapping_tuples(mapping), self.EXPECTED_MAPPING)         # exact pane -> runtime -> native ID
        self.assertIn("resume_agents_on_restore = false", (into / "xdg-config" / "herdr" / "config.toml").read_text())
        self.assertTrue((into / "native" / "claude" / "projects" / "-work-proj" / f"{CLAUDE_ID}.jsonl").is_file())
        self.assertTrue((into / "native" / "opencode" / f"{OPENCODE_ID}.json").is_file())
        self.assertEqual(list(Path(other["env"]["CLAUDE_CONFIG_DIR"]).iterdir()), [])  # nothing placed in the live home
        self.assertEqual(oct((into / "attach.sh").stat().st_mode & 0o777), "0o700")
        self.assertIn("unset", (into / "attach.sh").read_text())
        self.assertEqual(self.launches(), [])
        # A second apply refuses the existing root.
        again = self.cli(other, "restore", "--bundle", snap["backup_path"], "--into", str(into), "--apply", expect=1)
        self.assertEqual(again["status"], "target-exists")

    def test_native_resume_needs_both_flags_and_never_overwrites(self):
        self.install_conversations(self.host)
        snap = self.snapshot()
        other = self.make_host("b")
        into = other["base"] / "restored"
        common = ["restore", "--bundle", snap["backup_path"], "--into", str(into), "--apply"]
        for flags in (["--enable-native-resume"], ["--source-fenced"]):
            self.assertEqual(self.cli(other, *common, *flags, expect=64)["status"], "usage")
        self.assertFalse(into.exists())
        # An existing, different Codex file is a conflict: it is kept as is and its pane gets no reference.
        existing = Path(other["env"]["CODEX_HOME"]) / "sessions" / "2026" / "12" / "21" / f"rollout-2026-12-21T10-00-00-{CODEX_ID}.jsonl"
        existing.parent.mkdir(parents=True)
        existing.write_text("local codex bytes\n")
        done = self.cli(other, *common, "--enable-native-resume", "--source-fenced", expect=0)
        self.assertEqual(existing.read_text(), "local codex bytes\n")
        results = {(i["pane"]): i["status"] for i in done["installed"]}
        self.assertEqual(results["w-alpha/0/2"], "conflict")
        self.assertEqual(results["w-alpha/0/1"], "installed")
        self.assertEqual(results["w-beta/0/1"], "imported")
        installed = Path(other["env"]["CLAUDE_CONFIG_DIR"]) / "projects" / "-work-proj" / f"{CLAUDE_ID}.jsonl"
        self.assertIn(FINAL["claude"], installed.read_text())
        self.assertEqual(oct(installed.stat().st_mode & 0o777), "0o600")
        self.assertRegex(self.sentinel.read_text(), rf"IMPORT .*/native/opencode/{OPENCODE_ID}\.json")
        staged = json.loads((into / "xdg-config" / "herdr" / "session.json").read_text())
        refs = {p["agent_session"]["value"] for w in staged["workspaces"] for t in w["tabs"] for p in t["panes"].values()
                if "agent_session" in p}
        self.assertEqual(refs, {CLAUDE_ID, OPENCODE_ID})            # codex conflict and the missing conversation: plain shells
        self.assertIn("resume_agents_on_restore = true", (into / "xdg-config" / "herdr" / "config.toml").read_text())
        self.assertEqual(self.launches(), [])                       # nothing launched, nothing replayed

    def test_credentials_config_and_terminal_history_are_never_copied(self):
        self.install_conversations(self.host)
        snap = self.snapshot()
        other = self.make_host("b")
        into = other["base"] / "restored"
        self.cli(other, "restore", "--bundle", snap["backup_path"], "--into", str(into), "--apply", expect=0)
        for tree in (self.backup, into):
            for dirpath, _, files in os.walk(tree, followlinks=False):
                for name in files:
                    data = (Path(dirpath) / name).read_bytes()
                    for marker in (AUTH_SENTINEL, "AUTHSENTINEL-config", "TERMINAL-SCREEN-SENTINEL"):
                        self.assertNotIn(marker.encode(), data, f"{marker} in {Path(dirpath) / name}")

    def test_backup_root_resolution_and_safety(self):
        env = dict(self.host["env"])
        missing = self.root / "no-mount"
        self.assertEqual(self.cli(self.host, "snapshot", "--backup-root", str(missing), expect=3)["status"], "backup-root-unavailable")
        self.assertEqual(self.cli(self.host, "snapshot", expect=3)["status"], "backup-root-unresolved")
        env["HEARTING_RECOVERY_BACKUP_ROOT"] = str(self.backup)           # env is the second source
        ok = subprocess.run([str(HARNESS), "session", "recovery", "snapshot", "--json"], env=env, text=True, capture_output=True)
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        loose = self.root / "loose"
        loose.mkdir()
        loose.chmod(0o777)
        self.assertEqual(self.cli(self.host, "snapshot", "--backup-root", str(loose), expect=1)["status"], "backup-root-insecure")
        repo = self.root / "repo"
        (repo / ".git").mkdir(parents=True)
        (repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
        self.assertEqual(self.cli(self.host, "snapshot", "--backup-root", str(repo), expect=1)["status"], "backup-root-insecure")
        reports = self.root / ".agent_reports"
        reports.mkdir(mode=0o700)
        self.assertEqual(self.cli(self.host, "snapshot", "--backup-root", str(reports), expect=1)["status"], "backup-root-insecure")
        self.assertEqual(self.gens(), [next(iter(self.gens()))])           # only the env-root snapshot exists

    def test_source_state_failures_are_typed_and_publish_nothing(self):
        d = self.source_dir(self.host)
        good = (d / "session.json").read_text()
        cases = {}
        bad = copy.deepcopy(self.state)
        bad["version"] = 4
        cases["unsupported-schema"] = json.dumps(bad)
        bad = copy.deepcopy(self.state)
        bad["workspaces"][0]["tabs"][0]["focused"] = 99
        cases["inconsistent-state"] = json.dumps(bad)
        bad = copy.deepcopy(self.state)
        bad["workspaces"][0]["tabs"][0]["panes"].pop("3")
        cases["inconsistent-state "] = json.dumps(bad)          # layout names a pane the table lacks
        bad = copy.deepcopy(self.state)
        bad["workspaces"][0]["tabs"][0]["layout"] = {"Split": {"direction": "Sideways", "ratio": 0.5,
                                                               "first": pane_node(1), "second": pane_node(2)}}
        cases["unsupported-schema "] = json.dumps(bad)
        cases["inconsistent-state  "] = good[: len(good) // 2]  # truncated JSON
        for code, text in cases.items():
            (d / "session.json").write_text(text)
            self.assertEqual(self.snapshot(expect=1)["status"], code.strip(), code)
        (d / "session.json").write_text("x" * (rec.STATE_MAX_BYTES + 1))
        self.assertEqual(self.snapshot(expect=1)["status"], "file-oversize")
        # destructive-ok: reason=remove the fixture's own saved-state file to simulate a missing source; boundary=`d/session.json` inside this test's temp root
        (d / "session.json").unlink()
        (d / "session.json").symlink_to(self.root / "elsewhere.json")
        (self.root / "elsewhere.json").write_text(good)
        self.assertIn(self.snapshot(expect=1)["status"], ("file-unreadable", "file-unsafe"))
        # destructive-ok: reason=remove the fixture's own saved-state file to simulate a missing source; boundary=`d/session.json` inside this test's temp root
        (d / "session.json").unlink()
        self.assertEqual(self.snapshot(expect=3)["status"], "source-state-missing")
        self.assertEqual(self.gens(), [])

    def test_snapshot_uses_default_sidebar_preferences_when_herdr_saves_nulls(self):
        state = copy.deepcopy(self.state)
        state["sidebar_width"] = None
        state["sidebar_section_split"] = None
        self.install_state(self.host, state)
        result = self.snapshot()
        bundle = self.manifest(result["backup_path"])
        bundle_state = bundle["state"]
        expected_state, expected_mapping, _ = rec.normalize_state(self.state)
        for key in ("sidebar_width", "sidebar_section_split"):
            expected_state.pop(key)
            with self.subTest(key=key), self.assertRaisesRegex(rec.RecoveryError, key):
                rec.normalize_state({**bundle_state, key: None}, strict=True)
        self.assertEqual(bundle_state, expected_state)
        self.assertEqual([entry["native_id"] for entry in bundle["mapping"]],
                         [entry["native_id"] for entry in expected_mapping])

    def test_unmatched_duplicate_unknown_and_unreadable_references(self):
        self.install_conversations(self.host)
        state = copy.deepcopy(self.state)
        panes = state["workspaces"][0]["tabs"][0]["panes"]
        panes["3"]["agent_session"] = dict(panes["1"]["agent_session"])               # duplicate of pane 1's ID
        panes["2"]["agent_session"]["kind"] = "path"                                   # not an ID reference
        state["workspaces"][1]["tabs"][0]["panes"]["1"]["agent_session"]["agent"] = "pi"  # a runtime without a payload path
        self.install_state(self.host, state)
        snap = self.snapshot()
        mapping = {e["pane"] + e["workspace"]: e for e in self.manifest(snap["backup_path"])["mapping"]}
        self.assertEqual(mapping["1w-alpha"]["reason"], "duplicate-native-id")
        self.assertEqual(mapping["3w-alpha"]["reason"], "duplicate-native-id")
        self.assertIsNone(mapping["1w-alpha"]["native_id"])
        self.assertEqual(mapping["2w-alpha"]["reason"], "ref-unsupported-kind")
        self.assertEqual(mapping["1w-beta"]["reason"], "runtime-unsupported")
        self.assertEqual(mapping["1w-beta"]["native_id"], OPENCODE_ID)
        self.assertEqual(mapping["5w-beta"]["reason"], "payload-not-found")
        self.assertEqual(snap["summary"]["resume_eligible"], 0)
        # A conversation that is not found never blocks the layout restore.
        other = self.make_host("b")
        done = self.cli(other, "restore", "--bundle", snap["backup_path"], "--into", str(other["base"] / "r"), "--apply", expect=0)
        self.assertEqual(done["status"], "staged")
        # Ambiguous ID (two files) and a symlinked conversation are refused, not guessed.
        (Path(self.host["env"]["CLAUDE_CONFIG_DIR"]) / "projects" / "-other").mkdir(parents=True)
        (Path(self.host["env"]["CLAUDE_CONFIG_DIR"]) / "projects" / "-other" / f"{LOST_ID}.jsonl").write_text(
            json.dumps({"sessionId": LOST_ID}) + "\n")
        (Path(self.host["env"]["CLAUDE_CONFIG_DIR"]) / "projects" / "-another").mkdir(parents=True)
        (Path(self.host["env"]["CLAUDE_CONFIG_DIR"]) / "projects" / "-another" / f"{LOST_ID}.jsonl").write_text(
            json.dumps({"sessionId": LOST_ID}) + "\n")
        self.install_state(self.host, self.state)
        omitted = {o["pane"]: o["reason"] for o in self.snapshot()["omissions"]}
        self.assertEqual(omitted["5"], "payload-ambiguous")

    def test_payload_validation_rejects_mismatched_incomplete_and_linked_conversations(self):
        self.install_conversations(self.host)
        claude = Path(self.host["env"]["CLAUDE_CONFIG_DIR"]) / "projects" / "-work-proj"
        target = claude / f"{CLAUDE_ID}.jsonl"
        target.write_text(json.dumps({"sessionId": "someone-else"}) + "\n")
        self.assertEqual({o["pane"]: o["reason"] for o in self.snapshot()["omissions"]}["1"], "payload-id-mismatch")
        target.write_text('{"sessionId": "' + CLAUDE_ID)          # not one complete line yet
        self.assertEqual({o["pane"]: o["reason"] for o in self.snapshot()["omissions"]}["1"], "payload-incomplete")
        # destructive-ok: reason=replace the fixture conversation with a symlink case; boundary=`target` conversation file inside this test's temp root
        target.unlink()
        target.symlink_to(self.root / "outside.jsonl")
        (self.root / "outside.jsonl").write_text(json.dumps({"sessionId": CLAUDE_ID}) + "\n")
        self.assertEqual({o["pane"]: o["reason"] for o in self.snapshot()["omissions"]}["1"], "payload-unreadable")
        (Path(self.host["env"]["HEARTING_FAKE_OC_DIR"]) / f"{OPENCODE_ID}.json").write_text(json.dumps({"info": {"id": "ses_other"}}))
        omitted = {(o["pane"], o["reason"]) for o in self.snapshot()["omissions"]}
        self.assertIn(("1", "payload-id-mismatch"), omitted)          # the opencode pane (also pane "1")

    def test_opencode_v2_conversations_are_exported_and_imported_below_session(self):
        self.install_conversations(self.host)
        self.script(self.host["base"] / "bin" / "opencode", FAKE_OPENCODE_V2)
        service = Path(self.host["env"]["HEARTING_FAKE_OC_DIR"]) / "service"
        for running, private in (("http://127.0.0.1:4096\n", ""), ("stopped\n", "--standalone ")):
            service.write_text(running)
            snap = self.snapshot()
            self.assertEqual({o["pane"] for o in snap["omissions"]}, {"5"})
            self.assertIn(f"EXPORT session export {private}{OPENCODE_ID}", self.sentinel.read_text().splitlines())
        other = self.make_host("b")
        self.script(other["base"] / "bin" / "opencode", FAKE_OPENCODE_V2)
        (Path(other["env"]["HEARTING_FAKE_OC_DIR"]) / "service").write_text("stopped\n")
        self.cli(other, "restore", "--bundle", snap["backup_path"], "--into", str(other["base"] / "r"), "--apply",
                 "--enable-native-resume", "--source-fenced", expect=0)
        imported = [line for line in self.sentinel.read_text().splitlines() if line.startswith("IMPORT")]
        self.assertEqual(len(imported), 1)
        self.assertIn(f"IMPORT session import --standalone --directory {self.cwd} ", imported[0])

    def restored_payload(self, snap, native_id=CLAUDE_ID):
        """The conversation as another host reads it: the dry run calls it ready and `--apply` stages these bytes."""
        other = self.make_host(str(len(self.gens())))
        into = other["base"] / "r"
        dry = self.cli(other, "restore", "--bundle", snap["backup_path"], "--into", str(into), expect=0)
        self.assertEqual({p["native_id"]: p["payload"] for p in dry["panes"]}[native_id], "ready")
        self.cli(other, "restore", "--bundle", snap["backup_path"], "--into", str(into), "--apply", expect=0)
        return into / "native" / "claude" / "projects" / "-work-proj" / f"{native_id}.jsonl"

    def test_a_conversation_larger_than_the_old_limit_is_captured_without_loading_it(self):
        self.install_conversations(self.host)
        target = Path(self.host["env"]["CLAUDE_CONFIG_DIR"]) / "projects" / "-work-proj" / f"{CLAUDE_ID}.jsonl"
        line = json.dumps({"sessionId": CLAUDE_ID, "pad": "x" * (1 << 20)}).encode() + b"\n"
        with open(target, "wb") as handle:
            for _ in range(300):
                handle.write(line)
        self.assertGreater(target.stat().st_size, 300 * 1024 * 1024)
        tracemalloc.start()
        try:
            snap = rec.snapshot(backup_root=str(self.backup), env=dict(self.host["env"]))
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertEqual({o["pane"] for o in snap["omissions"]}, {"5"})       # only the conversation that never existed
        self.assertLess(peak, 32 * 1024 * 1024)
        self.assertEqual(self.restored_payload(snap).stat().st_size, target.stat().st_size)

    def test_a_conversation_being_written_is_captured_up_to_its_last_complete_line(self):
        self.install_conversations(self.host)
        target = Path(self.host["env"]["CLAUDE_CONFIG_DIR"]) / "projects" / "-work-proj" / f"{CLAUDE_ID}.jsonl"
        said = b"".join(json.dumps({"sessionId": CLAUDE_ID, "n": n}).encode() + b"\n" for n in range(3))
        target.write_bytes(said + b'{"sessionId": "' + CLAUDE_ID.encode())        # the fourth line is half written
        line = rec._Jsonl.line

        def write_meanwhile(checker, data):
            with open(target, "ab") as handle:                                     # ... and it grows while copied
                handle.write(b"#")
            line(checker, data)

        with mock.patch.object(rec._Jsonl, "line", write_meanwhile):
            snap = rec.snapshot(backup_root=str(self.backup), env=dict(self.host["env"]))
        self.assertEqual({o["pane"] for o in snap["omissions"]}, {"5"})
        self.assertEqual(self.restored_payload(snap).read_bytes(), said)
        whole = said + json.dumps({"sessionId": CLAUDE_ID, "n": 3}).encode() + b"\n"
        target.write_bytes(whole)
        self.assertEqual(self.restored_payload(self.snapshot()).read_bytes(), whole)      # the next one catches up

    def test_a_line_a_host_crash_left_unreadable_never_drops_the_conversation(self):
        self.install_conversations(self.host)
        target = Path(self.host["env"]["CLAUDE_CONFIG_DIR"]) / "projects" / "-work-proj" / f"{CLAUDE_ID}.jsonl"
        said = json.dumps({"sessionId": CLAUDE_ID}).encode() + b"\n"
        damaged = said + b"\0" * 2313 + b"\n" + said
        target.write_bytes(damaged)
        self.assertEqual(self.restored_payload(self.snapshot()).read_bytes(), damaged)    # kept as the runtime left it

    def test_missing_worktree_cwd_and_runtime_are_reported_not_hidden(self):
        self.install_conversations(self.host)
        snap = self.snapshot()
        other = self.make_host("b")
        # destructive-ok: reason=simulate a destination lacking the project path; boundary=`self.cwd` directory inside this test's temp root
        shutil.rmtree(self.cwd)                                        # the destination lacks the project path and worktree
        for tool in ("codex", "opencode"):
            # destructive-ok: reason=simulate a destination lacking a runtime launcher; boundary=one fake launcher under `other[base]/bin` inside this test's temp root
            (other["base"] / "bin" / tool).unlink()
        done = self.cli(other, "restore", "--bundle", snap["backup_path"], "--into", str(other["base"] / "r"), expect=0)
        codes = [f["code"] for f in done["findings"]]
        self.assertIn("worktree-missing", codes)
        self.assertIn("cwd-missing", codes)
        details = {f["detail"] for f in done["findings"] if f["code"] == "runtime-missing"}
        self.assertEqual(details, {"codex", "opencode"})
        checked = self.cli(other, "check", "--bundle", snap["backup_path"], expect=0)
        self.assertIn("runtime-missing", {f["code"] for f in checked["findings"]})

    def test_tampered_or_unsafe_bundles_fail_cleanly(self):
        self.install_conversations(self.host)
        bundle = Path(self.snapshot()["backup_path"])
        other = self.make_host("b")

        def check(expect_code):
            result = self.cli(other, "check", "--bundle", str(bundle), expect=None)
            self.assertEqual(result["status"], expect_code, result)
            self.assertNotEqual(result["_code"], 0)
            refusal = self.cli(other, "restore", "--bundle", str(bundle), "--into", str(other["base"] / "r"), "--apply")
            self.assertNotEqual(refusal["_code"], 0)
            self.assertFalse((other["base"] / "r").exists())

        pristine = {p: p.read_bytes() for p in bundle.rglob("*") if p.is_file()}

        def reset():
            for extra in [p for p in bundle.rglob("*") if p not in pristine and (p.is_symlink() or p.is_file())]:
                # destructive-ok: reason=reset a tampered fixture bundle to its pristine file set; boundary=extra files and links under this test's own `bundle` directory
                extra.unlink()
            for path, data in pristine.items():
                # destructive-ok: reason=reset a tampered fixture bundle to its pristine file set; boundary=one pristine file path under this test's own `bundle` directory
                path.unlink(missing_ok=True)
                path.write_bytes(data)
                path.chmod(0o600)

        member = bundle / "herdr" / "session.json"                     # a damaged conversation: GrowingConversationTests
        member.write_bytes(member.read_bytes()[:-5])                   # truncated member
        check("bundle-corrupt")
        reset()
        member.write_bytes(member.read_bytes().replace(b"alpha", b"alpho"))   # same size, other bytes
        check("bundle-corrupt")
        reset()
        (bundle / "conversations" / "extra.jsonl").write_text("{}")
        check("bundle-inconsistent")
        reset()
        member = bundle / "conversations" / "000-claude.jsonl.000000"
        # destructive-ok: reason=construct a symlinked bundle member; boundary=`member` file of this test's own `bundle` directory
        member.unlink()
        member.symlink_to(self.root / "elsewhere")
        check("bundle-unsafe")
        reset()
        doc = self.manifest(bundle)
        for mutate, code in (
                (lambda d: d.update(schema="hearting.herdr-recovery-bundle/v9"), "unsupported-schema"),
                (lambda d: d["members"][1].update(path="../escape.jsonl"), "manifest-invalid"),
                (lambda d: d["members"][1].update(path="/etc/passwd"), "manifest-invalid"),
                (lambda d: d["state"].update(version=7), "unsupported-schema"),
                (lambda d: d["mapping"][3].update(native_id=d["mapping"][0]["native_id"]), "mapping-invalid"),
                (lambda d: d["mapping"].pop(0), "manifest-invalid"),
                (lambda d: d["mapping"][0].update(pane="99"), "mapping-invalid"),
                (lambda d: d["mapping"][0]["payload"].update(relpath="../../x"), "mapping-invalid"),
                (lambda d: d["mapping"][0]["payload"].update(relpath="hooks/pre-tool.sh"), "mapping-invalid"),
                (lambda d: d["mapping"][0]["payload"].update(relpath="settings.json"), "mapping-invalid"),
                (lambda d: d["mapping"][1]["payload"].update(relpath=f"projects/x/{CODEX_ID}.jsonl"), "mapping-invalid"),
                (lambda d: d.update(argv=["claude"]), "manifest-invalid")):
            changed = copy.deepcopy(doc)
            mutate(changed)
            (bundle / "manifest.json").write_text(json.dumps(changed))
            result = self.cli(other, "check", "--bundle", str(bundle))
            self.assertNotEqual(result["_code"], 0, (code, result))
            if code:
                self.assertEqual(result["status"], code)
            reset()
        (bundle / "manifest.json").write_text("{ not json")
        check("manifest-invalid")
        reset()
        self.assertEqual(self.cli(other, "check", "--bundle", str(bundle), expect=0)["status"], "partial")
        bundle.chmod(0o777)
        check("bundle-unsafe")
        bundle.chmod(0o700)

    def test_restore_never_targets_live_state(self):
        snap = self.snapshot()
        env = dict(self.host["env"])
        live = Path(env["XDG_CONFIG_HOME"]) / "herdr"
        named = live / "sessions" / "named"
        named.mkdir(parents=True)
        (named / "session.json").write_text(json.dumps(self.state))
        before = tree_state(live)
        for target in (live, named, live / "sessions" / "new", Path(env["XDG_CONFIG_HOME"]), live.parent.parent):
            result = self.cli(self.host, "restore", "--bundle", snap["backup_path"], "--into", str(target), "--apply")
            self.assertIn(result["status"], ("target-live-state", "target-exists"), (target, result))
            self.assertNotEqual(result["_code"], 0)
        # An inherited live socket variable never reaches the staged attach script.
        listing = self.root / "list.json"
        elsewhere = self.root / "custom-herdr"
        elsewhere.mkdir()
        listing.write_text(json.dumps({"sessions": [{"name": "default", "default": True, "running": True,
                                                       "session_dir": str(elsewhere), "socket_path": str(elsewhere / "herdr.sock")}]}))
        env["HEARTING_FAKE_HERDR_LIST"] = str(listing)
        done = subprocess.run([str(HARNESS), "session", "recovery", "restore", "--bundle", snap["backup_path"], "--into",
                               str(elsewhere / "inside"), "--json"], env=env, text=True, capture_output=True)
        self.assertEqual(json.loads(done.stdout)["status"], "target-live-state")      # a custom live root is protected too
        self.assertEqual(tree_state(live), before)
        long_target = self.root / ("x" * 80) / ("y" * 40)
        long_target.parent.mkdir()
        self.assertEqual(self.cli(self.host, "restore", "--bundle", snap["backup_path"], "--into", str(long_target))["status"],
                         "target-invalid")
        self.assertEqual(self.launches(), [])

    def test_source_path_resolution(self):
        env = dict(self.host["env"])
        default = rec.resolve_source(None, None, None, env)
        self.assertEqual((default["method"], default["session_dir"]), ("xdg-default", str(self.source_dir(self.host))))
        named = rec.resolve_source("work", None, None, env)
        self.assertEqual(named["session_dir"], str(self.source_dir(self.host, "work")))
        custom = self.root / "custom-config"
        explicit = rec.resolve_source("work", str(custom), None, env)
        self.assertEqual((explicit["method"], explicit["session_json"]), ("explicit-source-root", str(custom / "sessions" / "work" / "session.json")))
        self.assertEqual(rec.resolve_source(None, str(custom), None, env)["session_json"], str(custom / "session.json"))
        self.assertEqual(rec.resolve_source(None, None, str(self.root / "x" / "s.json"), env)["method"], "explicit-session-json")
        env["HERDR_CONFIG_PATH"] = str(self.root / "ignored")                         # alone it does not relocate state
        self.assertEqual(rec.resolve_source(None, None, None, env)["method"], "xdg-default")
        listing = self.root / "list.json"
        moved = self.root / "moved"
        listing.write_text(json.dumps({"sessions": [{"name": "default", "default": True, "running": True, "session_dir": str(moved),
                                                       "socket_path": str(moved / "herdr.sock")}]}))
        env["HEARTING_FAKE_HERDR_LIST"] = str(listing)
        found = rec.resolve_source(None, None, None, env)
        self.assertEqual((found["method"], found["session_dir"], found["running"]), ("herdr-session-list", str(moved), True))
        for bad in ("../x", "a/b", "", "-x"):
            if bad:
                with self.assertRaises(rec.RecoveryError):
                    rec.resolve_source(bad, None, None, env)
        # The three selectors read the same saved state; the named and the custom roots are snapshot read-only.
        self.install_state(self.host, self.state, "work")
        for args in (("--session", "work"), ("--source-root", str(self.source_dir(self.host))),
                     ("--session-json", str(self.source_dir(self.host, "work") / "session.json"))):
            before = tree_state(self.source_dir(self.host).parent)
            snap = self.snapshot(None, *args)
            self.assertEqual(snap["summary"]["panes"], 6, args)
            self.assertEqual(tree_state(self.source_dir(self.host).parent), before)

    def live_herdr(self, version, protocol, panes):
        """This host's own Herdr server, answering ``ping`` and ``pane.list`` on its private socket."""
        short = tempfile.TemporaryDirectory(prefix="hrec-", dir="/tmp")     # a Unix socket path has a length limit
        self.addCleanup(short.cleanup)
        sock = short.name + "/s"
        listing = self.root / "sessions.json"
        listing.write_text(json.dumps({"sessions": [{"name": "default", "running": True, "socket_path": sock,
                                                     "session_dir": str(self.source_dir(self.host))}]}))
        self.host["env"]["HEARTING_FAKE_HERDR_LIST"] = str(listing)
        answers = {"ping": {"type": "pong", "version": version, "protocol": protocol},
                   "pane.list": {"type": "pane_list", "panes": panes}}
        listener = socket.socket(socket.AF_UNIX)
        listener.bind(sock)
        listener.listen(8)

        def serve():
            while True:
                try:
                    client, _ = listener.accept()
                except OSError:
                    return
                with client, client.makefile("rwb") as stream:
                    request = json.loads(stream.readline())
                    stream.write(json.dumps({"id": request["id"], "result": answers[request["method"]]}).encode() + b"\n")
        threading.Thread(target=serve, daemon=True).start()

        def close():
            with contextlib.suppress(OSError):
                listener.shutdown(socket.SHUT_RDWR)
            listener.close()
        self.addCleanup(close)

    def test_running_agents_without_a_conversation_id_are_said_in_one_line(self):
        registered = {"pane_id": "w1:p1", "agent": "claude",
                      "agent_session": {"agent": "claude", "kind": "id", "source": "herdr:claude", "value": CLAUDE_ID}}
        without = [{"pane_id": "w1:p2", "agent": "claude"}, {"pane_id": "w1:p3", "agent": "codex"}]
        shell = {"pane_id": "w1:p4"}

        def said(result):
            return [line for line in result["lines"] if line.startswith(("  layout only: ", "  창 배치만 저장됨: "))]

        def both():
            return self.snapshot(), self.cli(self.host, "check", "--latest", "--backup-root", str(self.backup), expect=0)

        for version, protocol, language, share, reason in (
                ("0.8.2", 20, "en", "2 of 3 ", "starts or reopens"), ("0.6.6", 12, "en", "2 of 3 ", "cannot register one"),
                ("0.8.2", 20, "ko", "3개 중 2개", "다시 열 때"), ("0.6.6", 12, "ko", "3개 중 2개", "이 판에서는 번호를 등록할 수 없습니다")):
            self.host["env"]["FLEET_NOW_LANG"] = language
            self.live_herdr(version, protocol, [registered, *without, shell])
            for result in both():
                with self.subTest(version=version, language=language, operation=result["operation"]):
                    self.assertEqual(len(said(result)), 1, result["lines"])
                    for part in (f"Herdr {version}", share, "w1:p2 claude, w1:p3 codex", reason):
                        self.assertIn(part, said(result)[0])
                    self.assertEqual(result["layout_only_agents"]["panes"], ["w1:p2 claude", "w1:p3 codex"])
        self.live_herdr("0.9.5", 22, [registered, shell])
        for result in both():
            self.assertEqual((said(result), result["layout_only_agents"]), ([], None))
        # Another place's saved state says nothing about this host's running agents.
        self.live_herdr("0.8.2", 20, without)
        elsewhere = self.root / "elsewhere"
        shutil.copytree(self.source_dir(self.host), elsewhere)
        self.assertEqual(said(self.snapshot(None, "--source-root", str(elsewhere))), [])
        self.assertEqual(len(said(self.snapshot(None, "--source-root", str(self.source_dir(self.host))))), 1)
        # The notice cannot fail a check that passed: this setting names no usable place to ask.
        self.host["env"]["HEARTING_RECOVERY_SOURCE_ROOT"] = "relative/place"
        checked = self.cli(self.host, "check", "--latest", "--backup-root", str(self.backup), expect=0)
        self.assertEqual((checked["layout_only_agents"], said(checked)), (None, []))
        # The Claude window was looked at for its own record; it has none, so nothing was reported or started.
        self.assertEqual(set(self.launches()), {"LAUNCHED herdr pane process-info --pane w1:p2"})

    def test_a_save_first_names_the_claude_windows_that_prove_their_conversation(self):
        """12-30: a window reopened by a restart or a move whose start hook ran too early stayed without its
        conversation until its next prompt; another restart before that opened it empty."""
        self.live_herdr("0.9.5", 22, [
            {"pane_id": "w1:p1", "agent": "claude", "agent_session": {"agent": "claude", "kind": "id",
                                                                      "source": "herdr:claude", "value": CLAUDE_ID}},
            {"pane_id": "w1:p2", "agent": "claude"}, {"pane_id": "w1:p3", "agent": "claude"},
            {"pane_id": "w1:p4", "agent": "codex"}, {"pane_id": "w1:p5"}])
        sys.path.append(str(Path(rec.__file__).resolve().parents[1]))
        parser = argparse.ArgumentParser()
        rec.add_parsers(parser.add_subparsers(), argparse.ArgumentParser)
        done = []
        def named(pane, _socket_path):
            done.append(pane)
            return pane == "w1:p2"          # p3 cannot prove its conversation
        def finished(**_kwargs):
            done.append("saved")
            return {"status": "ok", "exit": 0}
        with mock.patch.dict(os.environ, self.host["env"]), mock.patch.object(rec, "snapshot", finished), \
                mock.patch.object(rec, "check_latest", finished), \
                mock.patch("fleet.herdr_projection.report_unnamed_claude", named):
            saved = rec.run(parser.parse_args(["recovery", "snapshot"]))
            self.assertEqual((done, saved["layout_only_agents"]["panes"]),
                             (["w1:p2", "w1:p3", "saved"], ["w1:p3 claude", "w1:p4 codex"]))
            done.clear()
            checked = rec.run(parser.parse_args(["recovery", "check", "--latest"]))
            self.assertEqual((done, len(checked["layout_only_agents"]["panes"])), (["saved"], 3))     # a check names nothing

    def test_a_reopened_codex_window_that_moved_on_is_saved_without_the_number_it_left(self):
        # Herdr holds the number a window was reopened with from before its first turn. A wrong
        # conversation is worse than none; what counts as a move is codex_reopened_window_1223.test.py.
        self.install_conversations(self.host)
        self.state["workspaces"][0]["public_pane_numbers"] = {"1": 1, "2": 436, "3": 3}
        self.install_state(self.host, self.state)
        sys.path.insert(0, str(ROOT / "utilities"))
        import session_shell
        gone = {"sid": CODEX_ID, "pane": "w-alpha:pDM", "socket_path": str(self.source_dir(self.host) / "herdr.sock")}

        def codex(left, **options):
            with mock.patch.object(session_shell, "codex_windows_left", side_effect=left):
                result = rec.snapshot(backup_root=str(self.backup), env=dict(self.host["env"]), **options)
            rec.verify_bundle(Path(result["backup_path"]))
            entry = next(e for e in self.manifest(result["backup_path"])["mapping"] if e["runtime"] == "codex")
            return entry["native_id"], entry.get("reason", entry["status"]), result["omissions"]
        self.assertEqual(codex([[]])[:2], (CODEX_ID, "resume-eligible"))
        native, reason, omissions = codex([[gone]])
        self.assertEqual((native, reason), (None, "conversation-changed"))
        self.assertIn({"pane": "2", "reason": "conversation-changed"}, omissions)
        # Another pane, another number or another place's saved state is not that window; no reader, no early number.
        elsewhere = self.root / "elsewhere"
        shutil.copytree(self.source_dir(self.host), elsewhere)
        for left, options in (([[{**gone, "pane": "w-alpha:p3"}]], {}), ([[{**gone, "sid": LOST_ID}]], {}),
                              ([[gone]], {"source_root": str(elsewhere)}), (OSError("unread"), {})):
            with self.subTest(left=left, options=options):
                self.assertEqual(codex(left, **options)[0], CODEX_ID)

    def test_concurrent_snapshots_and_partial_failure_keep_the_last_good_generation(self):
        self.install_conversations(self.host)
        env = dict(self.host["env"])
        first = rec.snapshot(backup_root=str(self.backup), env=env)
        ns = Path(first["backup_path"]).parent
        with open(ns / ".lock", "a") as handle:                         # another writer holds the namespace
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(rec.RecoveryError) as ctx:
                rec.snapshot(backup_root=str(self.backup), env=env)
            self.assertEqual(ctx.exception.code, "namespace-busy")
        calls = []
        original = rec.capture_payload

        def flaky(entry, index, *rest):
            calls.append(index)
            if len(calls) == 2:
                raise OSError("disk went away")
            return original(entry, index, *rest)

        with mock.patch.object(rec, "capture_payload", flaky):
            with self.assertRaises(OSError):
                rec.snapshot(backup_root=str(self.backup), env=env)
        self.assertEqual([p.name for p in ns.iterdir() if p.name.startswith(".stage")], [])
        self.assertEqual(len(list(ns.glob("gen-*"))), 1)
        self.assertEqual(rec.check_latest(backup_root=str(self.backup), env=env)["generation"], first["generation"])
        # The saved state moves under every read: the snapshot refuses instead of mixing two states.
        reads = []
        real = rec.read_stable

        def drifting(path, max_bytes, retries=3):
            data, st = real(path, max_bytes, retries)
            if path.name == "session.json" and str(path).startswith(env["XDG_CONFIG_HOME"]):
                reads.append(1)
                data = data.replace(b'"focused": 2', b'"focused": 2 ' if len(reads) % 2 else b'"focused": 3')
            return data, st

        with mock.patch.object(rec, "read_stable", drifting):
            with self.assertRaises(rec.RecoveryError) as ctx:
                rec.snapshot(backup_root=str(self.backup), env=env)
        self.assertEqual(ctx.exception.code, "source-unstable")
        self.assertEqual(len(list(ns.glob("gen-*"))), 1)
        # Two real processes at once: one wins or both run in turn; every generation verifies, none is partial.
        procs = [subprocess.Popen([str(HARNESS), "session", "recovery", "snapshot", "--backup-root", str(self.backup), "--json"],
                                  env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(2)]
        outs = [p.communicate(timeout=120) for p in procs]
        codes = sorted(p.returncode for p in procs)
        self.assertIn(codes, ([0, 0], [0, 1]))
        for out, p in zip(outs, procs):
            if p.returncode == 1:
                self.assertEqual(json.loads(out[0])["status"], "namespace-busy")
        for gen in ns.glob("gen-*"):
            rec.verify_bundle(gen, full=True)

    def test_retention_prunes_only_after_a_newer_verified_generation(self):
        env = dict(self.host["env"])
        base = dt.datetime(2026, 12, 1, 0, 0, tzinfo=dt.timezone.utc)
        names = []
        for step in range(9):
            when = base + dt.timedelta(hours=12 * step)                                  # two per UTC day
            names.append(rec.snapshot(backup_root=str(self.backup), env=env, now=when, keep_recent=3, keep_daily=2)["generation"])
        ns = self.backup / self.host["env"]["HEARTING_RECOVERY_IDENTITY"] / "default"
        kept = sorted(p.name for p in ns.glob("gen-*"))
        # newest three; the newest of each of the last two UTC days (names[8], names[7]) is among them
        self.assertEqual(kept, sorted([names[6], names[7], names[8]]))
        rec.snapshot(backup_root=str(self.backup), env=env, now=base + dt.timedelta(days=4, hours=13), keep_recent=1, keep_daily=3)
        again = sorted(p.name for p in ns.glob("gen-*"))
        self.assertEqual(len(again), 2)                                   # newest (Dec 5 13:00) + Dec 4's newest
        self.assertEqual(set(again) & set(kept), {names[7]})
        kept = again
        # A failed snapshot prunes nothing; an unverifiable generation is not counted and not deleted.
        broken = ns / names[7] / "herdr" / "session.json"
        broken.write_text("changed")
        with mock.patch.object(rec, "capture_payload", side_effect=OSError("boom")):
            self.install_conversations(self.host)
            with self.assertRaises(OSError):
                rec.snapshot(backup_root=str(self.backup), env=env, now=base + dt.timedelta(days=9), keep_recent=1)
        self.assertEqual(sorted(p.name for p in ns.glob("gen-*")), kept)
        newest_name = max(kept)
        latest = rec.check_latest(backup_root=str(self.backup), env=env, now=base + dt.timedelta(days=4, hours=14))
        self.assertEqual((latest["generation"], latest["status"]), (newest_name, "layout-only"))
        self.assertEqual(rec.check_latest(backup_root=str(self.backup), env=env, now=base + dt.timedelta(days=4, hours=16),
                                          max_age_minutes=60)["status"], "stale")
        # keep_recent=1 never removes the newest verified generation, and an unverifiable one is kept, not counted.
        final = rec.snapshot(backup_root=str(self.backup), env=env, now=base + dt.timedelta(days=10), keep_recent=1)
        self.assertEqual({p.name for p in ns.glob("gen-*")}, {final["generation"], names[7]})

    def test_latest_check_reports_missing_stale_and_corrupt(self):
        env = dict(self.host["env"])
        none = self.cli(self.host, "check", "--latest", "--backup-root", str(self.backup), expect=1)
        self.assertEqual(none["status"], "no-verified-generation")
        snap = rec.snapshot(backup_root=str(self.backup), env=env)
        ok = self.cli(self.host, "check", "--latest", "--backup-root", str(self.backup), "--max-age-minutes", "5", expect=0)
        self.assertEqual(ok["status"], "layout-only")             # four agent panes, none captured (no conversations installed)
        late = rec.check_latest(backup_root=str(self.backup), env=env, now=dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=90))
        self.assertEqual((late["status"], late["exit"]), ("stale", 1))
        (Path(snap["backup_path"]) / "herdr" / "session.json").write_text("{}")
        self.assertEqual(self.cli(self.host, "check", "--latest", "--backup-root", str(self.backup), expect=1)["status"],
                         "no-verified-generation")

    def test_opt_in_layout_only_and_default_identity(self):
        self.install_conversations(self.host)
        snap = self.snapshot(None, "--layout-only")
        self.assertEqual(snap["summary"]["resume_eligible"], 0)
        self.assertEqual({o["reason"] for o in snap["omissions"]}, {"payload-skipped"})
        self.assertEqual(self.mapping_tuples(self.manifest(snap["backup_path"])["mapping"]), self.EXPECTED_MAPPING)
        env = dict(self.host["env"])
        env.pop("HEARTING_RECOVERY_IDENTITY")
        identity = rec.snapshot_identity(env)
        self.assertRegex(identity, r"^[A-Za-z0-9_.-]+-[0-9a-f]{8}$")
        self.assertEqual(identity, rec.snapshot_identity(env))


class DispatchStateFixture(Fixture):
    """A host with conversations and a small dispatch state."""

    def setUp(self):
        super().setUp()
        self.install_conversations(self.host)
        self.live = self.state_dir(self.host)
        self.put("dispatch/jobs.log", "row-1\n")
        self.put("dispatch/workflow/rt-1/state.json", '{"n": 1}')
        self.put("dispatch/completion/rt-1/execute.json", '{"passed": true}')
        self.put("human-waits/wait.json", '{"question": 1}')
        for rel in ("dispatch/homes/w/auth.json", "dispatch/logs/a.log", "dispatch/execution-access/auth.json",
                    "dispatch/project-runtimes/x"):
            self.put(rel, AUTH_SENTINEL)
        self.put("dispatch/jobs.log.lock", "")
        self.put("other/keep.json", "{}")
        (self.live / "dispatch" / "link.json").symlink_to(self.live / "dispatch" / "homes" / "w" / "auth.json")

    @staticmethod
    def state_dir(host):
        return Path(host["env"]["XDG_STATE_HOME"]) / "hearting"

    def put(self, rel, text):
        path = self.live / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path


class DispatchStateTests(DispatchStateFixture):
    """The attempt registry and route records travel with a generation and unpack below the new root only."""

    def unpacked(self, bundle, name):
        """Restore on another host that has its own live state; returns the new root and that host."""
        other = self.make_host(name)
        mine = self.state_dir(other) / "dispatch" / "jobs.log"
        mine.parent.mkdir(parents=True)
        mine.write_text("the other host's own registry\n")
        (self.state_dir(other) / "distribution.json").write_text("{}")
        (Path(other["env"]["XDG_STATE_HOME"]) / "neighbour").mkdir()
        before = tree_state(self.state_dir(other))
        into = other["base"] / "restored"
        dry = self.cli(other, "restore", "--bundle", str(bundle), "--into", str(into), expect=0)
        self.assertEqual(dry["workflow_state"]["status"], "captured")
        self.cli(other, "restore", "--bundle", str(bundle), "--into", str(into), "--apply", expect=0)
        self.assertEqual(tree_state(self.state_dir(other)), before)
        return into, other

    @staticmethod
    def files(root):
        return {p.relative_to(root).as_posix(): p.read_text() for p in root.rglob("*")
                if p.is_file() and not p.is_symlink() and p.name != "recovered-from.json"}

    def test_state_is_saved_checked_and_unpacked_below_the_new_root_only(self):
        before = tree_state(self.live)
        snap = self.snapshot()
        self.assertEqual(tree_state(self.live), before)                   # the source is only read
        self.assertEqual(snap["workflow_state"]["status"], "captured")
        self.assertEqual(snap["workflow_state"]["files"], 4)
        for checked in (self.cli(self.host, "check", "--bundle", snap["backup_path"], expect=0),
                        self.cli(self.host, "check", "--latest", "--backup-root", str(self.backup), expect=0)):
            self.assertEqual(checked["workflow_state"]["jobs"], str(self.live / "dispatch" / "jobs.log"))
            self.assertNotIn("workflow-state-not-transferred", {f["code"] for f in checked.get("findings", [])})
            self.assertTrue(any("dispatch state: 4 files" in line for line in checked["lines"]))
        into, other = self.unpacked(snap["backup_path"], "b")
        root = into / "xdg-state" / "hearting"
        self.assertEqual(self.files(root), {
            "dispatch/jobs.log": "row-1\n", "dispatch/workflow/rt-1/state.json": '{"n": 1}',
            "dispatch/completion/rt-1/execute.json": '{"passed": true}', "human-waits/wait.json": '{"question": 1}'})
        source, = json.loads((root / "dispatch" / "recovered-from.json").read_text())["sources"]
        self.assertEqual((source["jobs"], source["fenced"]), (str(self.live / "dispatch" / "jobs.log"), False))
        self.assertEqual((root / "distribution.json").resolve(), self.state_dir(other) / "distribution.json")
        self.assertTrue((into / "xdg-state" / "neighbour").is_symlink())
        self.assertIn(f"XDG_STATE_HOME={into / 'xdg-state'}", (into / "attach.sh").read_text())
        for path in Path(snap["backup_path"]).glob("state/*"):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_a_later_generation_writes_only_what_changed(self):
        first = Path(self.snapshot()["backup_path"])
        self.put("dispatch/jobs.log", "row-1\nrow-2\n")
        self.put("dispatch/workflow/rt-1/state.json", '{"n": 22}')
        self.put("dispatch/workflow/rt-2/state.json", '{"n": 3}')
        # destructive-ok: reason=a state record its owner removed between two generations; boundary=one fixture file under this test's temp root
        (self.live / "human-waits" / "wait.json").unlink()
        snap = self.snapshot()
        second = Path(snap["backup_path"])
        kept, fresh = "state/pack-000001.tar.gz", "state/pack-000002.tar.gz"
        self.assertEqual((first / kept).stat().st_ino, (second / kept).stat().st_ino)
        self.assertTrue((second / fresh).is_file())
        self.assertEqual(snap["workflow_state"]["written_bytes"], len("row-1\nrow-2\n") + len('{"n": 22}') + len('{"n": 3}'))
        root = self.unpacked(second, "b")[0] / "xdg-state" / "hearting"
        self.assertEqual(self.files(root), {
            "dispatch/jobs.log": "row-1\nrow-2\n", "dispatch/workflow/rt-1/state.json": '{"n": 22}',
            "dispatch/workflow/rt-2/state.json": '{"n": 3}', "dispatch/completion/rt-1/execute.json": '{"passed": true}'})
        # A pack damaged in the store is found by the check that reads every file back. Without the generations that
        # share it, the next one packs those files from this host again.
        (second / kept).write_bytes(bytes((second / kept).stat().st_size))
        for generation in (first, second):
            self.assertEqual(self.cli(self.host, "check", "--bundle", str(generation), expect=1)["status"], "bundle-corrupt")
            # destructive-ok: reason=a person removes a generation the full check refused; boundary=one fixture generation directory under this test's temp root
            shutil.rmtree(generation)
        third = Path(self.snapshot()["backup_path"])
        self.assertEqual(self.files(self.unpacked(third, "c")[0] / "xdg-state" / "hearting"), self.files(root))

    def test_a_store_without_hard_links_is_written_again_and_never_read(self):
        env = dict(self.host["env"])
        rec.snapshot(backup_root=str(self.backup), env=env)
        with mock.patch.object(rec.os, "link", side_effect=OSError("not supported")), store_reads(self.backup) as read:
            again = rec.snapshot(backup_root=str(self.backup), env=env)
        self.assertEqual(set(read), {"manifest.json", "cadence.json", "state/index.json.gz"})
        rec.verify_bundle(Path(again["backup_path"]), full=True)

    def test_a_row_still_being_appended_and_backup_login_names_are_left_out(self):
        self.put("dispatch/jobs.log", "row-1\nrow-2\nrow-3 half")
        for name in ("auth.json.bak", ".credentials.json.tmp-1a2b", ".env", ".env.local", "token.json", "tokens.json~", "host.pem.old"):
            self.put(f"dispatch/execution-access/{name}", AUTH_SENTINEL)
        for name in ("author.json", "tokenizer.json", "environment.json"):            # names that only begin alike
            self.put(f"dispatch/execution-access/{name}", "{}")
        snap = self.snapshot()
        root = self.unpacked(snap["backup_path"], "b")[0] / "xdg-state" / "hearting"
        self.assertEqual((root / "dispatch" / "jobs.log").read_text(), "row-1\nrow-2\n")
        self.assertEqual(sorted(p.name for p in (root / "dispatch" / "execution-access").iterdir()),
                         ["author.json", "environment.json", "tokenizer.json"])

    def test_packs_are_merged_before_they_pile_up(self):
        with mock.patch.object(rec, "STATE_PACK_LIMIT", 3):
            for n in range(8):
                self.put(f"dispatch/workflow/rt-n{n}/state.json", "x" * (100 + n))
                snap = rec.snapshot(backup_root=str(self.backup), env=dict(self.host["env"]))
                self.assertLessEqual(len(list(Path(snap["backup_path"]).glob("state/pack-*"))), 4)
        self.assertEqual(snap["workflow_state"]["files"], 12)
        rec._unpack_state(Path(snap["backup_path"]), self.root / "out")
        self.assertEqual(len(self.files(self.root / "out")), 12)

    def test_a_registry_change_alone_makes_the_next_generation_due(self):
        # destructive-ok: reason=leave only panes whose conversations have a cheap marker; boundary=one fixture file under this test's temp root
        (self.source_dir(self.host) / "session.json").unlink()
        state = copy.deepcopy(self.state)
        del state["workspaces"][1]["tabs"][0]["panes"]["1"]["agent_session"]           # the OpenCode pane
        self.install_state(self.host, state)
        tick = lambda minutes: rec.snapshot(backup_root=str(self.backup), env=dict(self.host["env"]), cadence=True,  # noqa: E731
                                            now=dt.datetime(2026, 12, 22, 3, minutes, tzinfo=dt.timezone.utc))["mode"]
        self.assertEqual([tick(0), tick(31)], ["full", "unchanged"])
        self.put("dispatch/jobs.log", "row-1\nrow-2\n")
        self.assertEqual([tick(32), tick(33)], ["full", "unchanged"])

    def test_an_unreadable_state_never_costs_the_conversations(self):
        with mock.patch.object(rec, "_state_files", side_effect=PermissionError("state")):
            snap = rec.snapshot(backup_root=str(self.backup), env=dict(self.host["env"]))
        self.assertEqual((snap["workflow_state"]["status"], snap["workflow_state"]["reason"]), ("not-captured", "state-unreadable"))
        self.assertEqual((snap["status"], snap["summary"]["resume_eligible"]), ("partial", 3))
        self.assertFalse((Path(snap["backup_path"]) / "state").exists())

    def test_a_generation_from_before_the_state_was_saved_still_restores(self):
        bundle = Path(self.snapshot(None, "--layout-only")["backup_path"])
        manifest = self.manifest(bundle)
        manifest.update(schema="hearting.herdr-recovery-bundle/v1", workflow_state="workflow-state-not-transferred")
        (bundle / "manifest.json").write_text(json.dumps(manifest))
        checked = self.cli(self.host, "check", "--bundle", str(bundle), expect=0)
        self.assertEqual(checked["workflow_state"], {"status": "not-captured", "reason": "older-generation"})
        self.assertIn("workflow-state-not-transferred", {f["code"] for f in checked["findings"]})
        into = self.make_host("b")["base"] / "restored"
        self.cli(self.host, "restore", "--bundle", str(bundle), "--into", str(into), "--apply", expect=0)
        self.assertFalse((into / "xdg-state").exists())
        self.assertNotIn("XDG_STATE_HOME", (into / "attach.sh").read_text())


class StoreReadTests(DispatchStateFixture):
    """The store can be slow to read: only a person's `check --bundle` and a restore read what a generation holds."""

    SMALL = {"manifest.json", "cadence.json"}
    HELD = re.compile(r"conversations/|state/pack-|state/jobs")

    def setUp(self):
        super().setUp()
        self.env = dict(self.host["env"])
        self.claude = Path(self.env["CLAUDE_CONFIG_DIR"]) / "projects" / "-work-proj" / f"{CLAUDE_ID}.jsonl"
        with open(self.claude, "ab") as handle:
            handle.write((json.dumps({"sessionId": CLAUDE_ID, "pad": "x" * 4096}).encode() + b"\n") * 512)
        self.put("dispatch/workflow/rt-1/big.json", os.urandom(1 << 19).hex())

    def save(self):
        with store_reads(self.backup) as read:
            snap = rec.snapshot(backup_root=str(self.backup), env=self.env)
        return Path(snap["backup_path"]), read

    def held_bytes(self, bundle):
        return sum(m["size"] for m in self.manifest(bundle)["members"])

    def test_a_save_reads_no_conversation_and_no_pack_back(self):
        first, read = self.save()
        self.assertEqual(set(read), self.SMALL)                              # its own manifest, to check the inventory and sizes
        self.assertLess(sum(read.values()), self.held_bytes(first) / 100)
        rec.verify_bundle(first, full=True)                                  # what was counted while writing is right
        second, read = self.save()
        self.assertEqual({name for name in read if self.HELD.match(name)}, set())
        self.assertEqual(set(read), self.SMALL | {"state/index.json.gz"})
        # Nothing changed: every conversation and the earlier pack are the very same files.
        self.assertEqual(len(list(first.glob("conversations/*"))), 3)
        for old in (*first.glob("conversations/*"), first / "state" / "pack-000001.tar.gz"):
            self.assertEqual(old.stat().st_ino, (second / old.relative_to(first)).stat().st_ino)
        with open(self.claude, "ab") as handle:                              # one conversation grows a little
            handle.write(json.dumps({"sessionId": CLAUDE_ID}).encode() + b"\n")
        third, read = self.save()
        self.assertEqual({name for name in read if self.HELD.match(name)}, set())
        same = {p.name for p in second.glob("conversations/*") if p.stat().st_ino == (third / "conversations" / p.name).stat().st_ino}
        self.assertEqual(same, {"001-codex.jsonl.000000", "002-opencode.json"})
        self.assertEqual((third / "conversations" / "000-claude.jsonl.000000").read_bytes(), self.claude.read_bytes())
        rec.verify_bundle(third, full=True)

    def test_the_scheduled_check_reads_the_manifest_and_a_persons_check_reads_everything(self):
        bundle, _ = self.save()
        with store_reads(self.backup) as read:
            latest = rec.check_latest(backup_root=str(self.backup), env=self.env)
        self.assertEqual((latest["exit"], set(read)), (0, self.SMALL))
        self.assertLess(sum(read.values()), self.held_bytes(bundle) / 100)
        with store_reads(self.backup) as read:
            rec.check_bundle(bundle, self.env)
        self.assertGreaterEqual(sum(read.values()), self.held_bytes(bundle))
        with store_reads(self.backup) as read:
            rec.restore(into=str(self.make_host("b")["base"] / "r"), bundle=str(bundle), env=self.env)
        self.assertGreaterEqual(sum(read.values()), self.held_bytes(bundle))
        # A file cut short is seen by its size, one changed in place by the check that reads it.
        held = bundle / "conversations" / "000-claude.jsonl.000000"
        whole = held.read_bytes()
        held.write_bytes(whole[:-1] + b"#")
        self.assertEqual(rec.check_latest(backup_root=str(self.backup), env=self.env)["exit"], 0)
        with self.assertRaises(rec.RecoveryError) as ctx:
            rec.check_bundle(bundle, self.env)
        self.assertEqual(ctx.exception.code, "bundle-corrupt")
        held.write_bytes(whole[:-1])
        self.assertEqual(rec.check_latest(backup_root=str(self.backup), env=self.env)["status"], "no-verified-generation")


class GrowingConversationTests(DispatchStateFixture):
    """A conversation only grows at its end: a save writes what is new, and a restore gives back the one file."""

    PIECE = 8 * 1024 * 1024
    SMALL = 4096                              # the same rules on a conversation of a few kilobytes

    def setUp(self):
        super().setUp()
        self.env = dict(self.host["env"])
        self.claude = Path(self.env["CLAUDE_CONFIG_DIR"]) / "projects" / "-work-proj" / f"{CLAUDE_ID}.jsonl"

    @staticmethod
    def said(n, size=60):
        return json.dumps({"sessionId": CLAUDE_ID, "n": n, "pad": hashlib.sha256(str(n).encode()).hexdigest() * (size // 64)}).encode() + b"\n"

    def save(self, piece=SMALL, **kw):
        with mock.patch.object(rec, "PIECE_BYTES", piece, create=True):
            snap = rec.snapshot(backup_root=str(self.backup), env=self.env, **kw)
        self.assertEqual({o["pane"] for o in snap["omissions"]}, {"5"})       # only the conversation that never existed
        return Path(snap["backup_path"])

    def written(self, bundle, runtime="*"):
        """Bytes of conversation files no earlier generation holds."""
        earlier = {p.stat().st_ino for gen in self.gens() if gen != bundle for p in gen.glob("conversations/*")}
        return sum(p.stat().st_size for p in bundle.glob(f"conversations/*-{runtime}.json*") if p.stat().st_ino not in earlier)

    def restored(self, bundle, **kw):
        """``(result, new root)`` on a host that has nothing."""
        other = self.make_host(f"r{len(list(self.root.glob('host-r*')))}")
        into = other["base"] / "r"
        return rec.restore(into=str(into), bundle=str(bundle), apply=True, env=other["env"], **kw), into

    def restored_claude(self, bundle):
        rec.check_bundle(bundle, self.env)
        return (self.restored(bundle)[1] / "native" / "claude" / "projects" / "-work-proj" / f"{CLAUDE_ID}.jsonl").read_bytes()

    def test_a_save_writes_what_was_added_and_at_most_one_piece_more(self):
        with open(self.claude, "wb") as out:
            for n in range(1600):
                out.write(self.said(n, 1 << 16))
        self.assertGreater(self.claude.stat().st_size, 100 * 1000 * 1000)
        first = self.save(self.PIECE)
        self.assertGreaterEqual(self.written(first, "claude"), self.claude.stat().st_size)
        for lines in (16, 300):                                               # about 1 MB, and more than one piece
            before = self.claude.stat().st_size
            with open(self.claude, "ab") as out:
                for n in range(lines):
                    out.write(self.said(n, 1 << 16))
            grown = self.save(self.PIECE)
            self.assertLessEqual(self.written(grown), self.claude.stat().st_size - before + self.PIECE)
        same = self.save(self.PIECE)
        self.assertEqual(self.written(same), 0)                               # nothing changed: nothing of any conversation
        self.assertEqual(hashlib.sha256(self.restored_claude(same)).digest(), hashlib.sha256(self.claude.read_bytes()).digest())

    def test_repeated_saves_give_back_the_file_up_to_its_last_complete_line(self):
        whole = self.said(0) + b"\0" * 5000 + b"\n" + b"".join(self.said(n, 64 * (n % 90)) for n in range(40))
        for turn in range(5):
            half = self.said(900 + turn, 7000)
            self.claude.write_bytes(whole + half[:3000])                      # a line still being written, over a piece's end
            self.assertEqual(self.restored_claude(self.save()), whole)
            whole += half + b"".join(self.said(1000 * turn + n, 64 * n) for n in range(turn * 7))
        whole = whole[:-1]                                                    # finished without a last newline
        self.claude.write_bytes(whole)
        self.assertEqual(self.restored_claude(self.save()), whole)
        whole += b"\n"
        whole += b"#" * (-len(whole) % self.SMALL - 1) + b"\n"                 # ends exactly where a piece ends
        self.claude.write_bytes(whole)
        self.assertEqual(self.restored_claude(self.save()), whole)
        self.claude.write_bytes(whole + self.said(5))
        last = self.save()
        self.assertEqual(self.written(last, "claude"), len(self.said(5)))
        self.assertEqual(self.restored_claude(last), whole + self.said(5))

    def test_a_rewritten_conversation_is_stored_anew_from_where_it_differs(self):
        lines = [self.said(n, 640) for n in range(60)]
        self.claude.write_bytes(b"".join(lines))
        first = self.save()
        kept = {p.name: p.stat().st_ino for p in first.glob("conversations/*-claude.*")}
        self.claude.write_bytes(b"".join(lines[:30]) + b"".join(self.said(n, 640) for n in range(500, 540)))
        second = self.save()
        self.assertEqual(self.restored_claude(second), self.claude.read_bytes())
        differs = len(b"".join(lines[:30])) // self.SMALL
        linked = {p.name for p in second.glob("conversations/*-claude.*") if p.stat().st_ino == kept.get(p.name)}
        self.assertEqual(linked, {f"000-claude.jsonl.{n:06d}" for n in range(differs)})
        for rewritten in ([self.said(77, 640), *lines[1:]], [self.said(n, 640) for n in range(700, 720)]):  # the first line, all of it
            self.claude.write_bytes(b"".join(rewritten))
            self.assertEqual(self.restored_claude(self.save()), self.claude.read_bytes())
        self.assertEqual(self.restored_claude(first), b"".join(lines))        # an earlier generation is left as it was

    def test_a_generation_is_whole_after_the_earlier_ones_are_removed(self):
        for n in range(4):
            with open(self.claude, "ab") as out:
                out.write(self.said(n, 9000))
            newest = self.save(keep_recent=1)
            self.assertEqual(self.gens(), [newest])
        self.assertEqual(self.restored_claude(newest), self.claude.read_bytes())

    def test_a_conversation_that_shrinks_while_saved_is_read_again_and_leaves_nothing_behind(self):
        long, short = b"".join(self.said(n, 9000) for n in range(200)), self.said(1) + self.said(2)
        line, attempts = rec._Jsonl.line, []

        def shrinks(times):
            """The conversation is rewritten shorter during its first ``times`` reads."""
            def checked(checker, data):
                if checker.runtime == "claude" and checker not in attempts:
                    attempts.append(checker)
                    if len(attempts) <= times:
                        self.claude.write_bytes(short if times == 1 else long[:-len(attempts) * 10000])
                line(checker, data)
            attempts.clear()
            return mock.patch.object(rec._Jsonl, "line", checked)

        self.claude.write_bytes(long)
        with shrinks(1):
            bundle = self.save()
        self.assertEqual((len(attempts), self.restored_claude(bundle)), (2, short))
        self.claude.write_bytes(long)
        with shrinks(3), mock.patch.object(rec, "PIECE_BYTES", self.SMALL, create=True):
            snap = rec.snapshot(backup_root=str(self.backup), env=self.env)
        self.assertIn({"pane": "1", "reason": "payload-unstable"}, snap["omissions"])
        self.assertEqual({p.name[:3] for p in Path(snap["backup_path"]).glob("conversations/*")}, {"001", "002"})

    def as_older(self, bundle, version):
        """The same generation as an earlier Hearting wrote it: each conversation in one file, and `v1` without the state."""
        doc = self.manifest(bundle)
        members = {m["path"]: m for m in doc["members"]}
        for payload in [e["payload"] for e in doc["mapping"] if e.get("payload")]:
            pieces = sorted(bundle.glob(payload["member"] + ".*"))
            if pieces:
                role = members[pieces[0].relative_to(bundle).as_posix()]["role"]
                (bundle / payload["member"]).write_bytes(b"".join(p.read_bytes() for p in pieces))
                for piece in pieces:
                    del members[piece.relative_to(bundle).as_posix()]
                    # destructive-ok: reason=replace a conversation's pieces with the one file an older version wrote; boundary=files of this test's own generation directory
                    piece.unlink()
                members[payload["member"]] = {"path": payload["member"], "size": payload["size"], "sha256": payload["sha256"], "role": role}
        if version == "v1":
            # destructive-ok: reason=an older generation held no dispatch state; boundary=`state/` of this test's own generation directory
            shutil.rmtree(bundle / "state")
            members = {path: m for path, m in members.items() if not path.startswith("state/")}
            doc["workflow_state"] = "workflow-state-not-transferred"
        doc.update(schema=f"hearting.herdr-recovery-bundle/{version}", members=list(members.values()))
        (bundle / "manifest.json").write_text(json.dumps(doc))
        return bundle

    def test_older_generations_are_read_and_the_next_save_after_one_is_whole(self):
        self.claude.write_bytes(b"".join(self.said(n, 900) for n in range(40)))
        for version, state in (("v1", "older-generation"), ("v2", None)):
            older = self.as_older(self.save(), version)
            self.assertEqual(sorted(p.name for p in older.glob("conversations/*")), ["000-claude.jsonl", "001-codex.jsonl", "002-opencode.json"])
            self.assertEqual(rec.check_bundle(older, self.env)["workflow_state"].get("reason"), state)
            self.assertEqual(rec.check_latest(backup_root=str(self.backup), env=self.env)["generation"], older.name)
            self.assertEqual(self.restored_claude(older), self.claude.read_bytes())
            result, into = self.restored(older)
            self.assertEqual({p["payload"] for p in result["panes"] if p["native_id"] != LOST_ID}, {"ready"})
            self.assertIn(FINAL["codex"], next((into / "native" / "codex").rglob("*.jsonl")).read_text())
            with open(self.claude, "ab") as out:
                out.write(self.said(41))
            newer = self.save()
            self.assertEqual(self.written(newer, "claude"), self.claude.stat().st_size)       # once more in full, in pieces
            self.assertEqual(self.manifest(newer)["schema"], "hearting.herdr-recovery-bundle/v3")
            self.assertEqual(self.restored_claude(newer), self.claude.read_bytes())
            if version == "v2":                                                # what did not change its shape is still shared
                for name in ("conversations/002-opencode.json", "state/pack-000001.tar.gz"):
                    self.assertEqual((older / name).stat().st_ino, (newer / name).stat().st_ino)
            self.assertEqual(self.written(self.save()), 0)

    def test_a_damaged_piece_costs_only_its_own_conversation_and_is_named(self):
        self.claude.write_bytes(b"".join(self.said(n, 900) for n in range(40)))
        bundle = self.save()
        piece = bundle / "conversations" / "000-claude.jsonl.000002"
        whole = piece.read_bytes()

        def left_out(code, what):
            checked = self.cli(self.host, "check", "--bundle", str(bundle), expect=1)
            self.assertEqual((checked["status"], checked["detail"]),
                             (code, f"w-alpha/0/1 claude {CLAUDE_ID}: conversations/{piece.name}: {what}"))
            other = self.make_host(f"r{len(list(self.root.glob('host-r*')))}")
            into = other["base"] / "r"
            done = self.cli(other, "restore", "--bundle", str(bundle), "--into", str(into), "--apply", "--enable-native-resume",
                            "--source-fenced", expect=0)
            panes = {p["native_id"]: (p["payload"], p.get("detail")) for p in done["panes"]}
            self.assertEqual(panes[CLAUDE_ID], ("conversation-unavailable", "payload-damaged"))
            self.assertEqual((panes[CODEX_ID][0], panes[OPENCODE_ID][0]), ("ready", "ready"))
            self.assertIn(f"  conversation-damaged: {checked['detail']}", done["lines"])
            self.assertEqual(sorted(p.name for p in (into / "native").iterdir()), ["codex", "opencode"])
            self.assertIn(FINAL["codex"], next(Path(other["env"]["CODEX_HOME"]).rglob("*.jsonl")).read_text())
            herdr = (into / "xdg-config" / "herdr" / "session.json").read_text()
            self.assertEqual((CLAUDE_ID in herdr, CODEX_ID in herdr), (False, True))

        piece.write_bytes(whole[:-1] + b"#")
        left_out("bundle-corrupt", "digest differs")
        piece.write_bytes(whole[:-1])
        left_out("bundle-corrupt", "size differs")
        # destructive-ok: reason=a piece the store lost; boundary=one file of this test's own generation directory
        piece.unlink()
        left_out("bundle-inconsistent", "missing")
        self.assertEqual(rec.check_latest(backup_root=str(self.backup), env=self.env)["status"], "no-verified-generation")
        self.assertEqual(self.restored_claude(self.save()), self.claude.read_bytes())         # the next save writes it again
        doc = self.manifest(bundle)
        doc["members"] = [m for m in doc["members"] if not m["path"].endswith(piece.name)]   # an inventory that hides the gap
        (bundle / "manifest.json").write_text(json.dumps(doc))
        self.assertEqual(self.cli(self.host, "check", "--bundle", str(bundle), expect=1)["status"], "manifest-invalid")


class RecordTests(Fixture):

    def build(self, **changes):
        self.install_conversations(self.host)
        snap = rec.snapshot(backup_root=str(self.backup), env=self.host["env"])
        doc, digest = rec.verify_bundle(Path(snap["backup_path"]), full=True)
        pointer = f"{doc['producer']['identity']}/{doc['source']['endpoint']}/{doc['generation']}"
        return doc, digest, pointer

    def test_record_is_allowlisted_small_and_rebuilds_layout_and_mapping_alone(self):
        doc, digest, pointer = self.build()
        body = rec.build_record(doc, digest, pointer)
        self.assertLessEqual(len(body), rec.RECORD_MAX_BYTES)
        parsed = rec.validate_record(body)
        self.assertEqual(parsed["state"], doc["state"])
        self.assertEqual(self.mapping_tuples(parsed["mapping"]), self.EXPECTED_MAPPING)
        self.assertEqual(parsed["pointer"], {"store": pointer, "manifest_sha256": digest})
        text = body.decode()
        for forbidden in (FINAL["claude"], FINAL["codex"], AUTH_SENTINEL, "TERMINAL-SCREEN", '"payload":', '"relpath"', '"members"'):
            self.assertNotIn(forbidden, text)
        for key in ('"argv"', '"env"', '"transcript"', '"history"', '"session-history"'):
            self.assertNotIn(key, text)

    def test_record_refuses_forbidden_unknown_oversize_and_inconsistent_content(self):
        doc, digest, pointer = self.build()
        good = json.loads(rec.build_record(doc, digest, pointer))
        cases = {
            "record-forbidden-field": [lambda d: d["machine"].update(env={"X": "1"}),
                                       lambda d: d["state"]["workspaces"][0].update(argv=["claude"]),
                                       lambda d: d["machine"].update(hostname="token=abcdefghijklmnop"),
                                       lambda d: d.update(transcript="hello")],
            "record-unknown-field": [lambda d: d.update(extra=1), lambda d: d["state"]["workspaces"][0].update(zzz=1)],
            "mapping-invalid": [lambda d: d["mapping"][3].update(native_id=d["mapping"][0]["native_id"]),
                                lambda d: d["mapping"][0].update(pane="42")],
            "record-malformed": [lambda d: d.update(captured_at="yesterday"),
                                 lambda d: d["pointer"].update(store="../../etc"),
                                 lambda d: d["pointer"].update(manifest_sha256="abc")],
            "record-unsupported": [lambda d: d.update(schema="hearting.herdr-recovery-record/v2")],
            "unsupported-schema": [lambda d: d["state"].update(version=9)],
        }
        for code, mutations in cases.items():
            for mutate in mutations:
                bad = copy.deepcopy(good)
                mutate(bad)
                with self.assertRaises(rec.RecoveryError) as ctx:
                    rec.validate_record(json.dumps(bad))
                self.assertEqual(ctx.exception.code, code, bad)
        with self.assertRaises(rec.RecoveryError) as ctx:
            rec.validate_record(b"x" * (rec.RECORD_MAX_BYTES + 1))
        self.assertEqual(ctx.exception.code, "record-oversize")
        with self.assertRaises(rec.RecoveryError) as ctx:
            rec.validate_record("{not json")
        self.assertEqual(ctx.exception.code, "record-malformed")
        huge = copy.deepcopy(doc)
        ws = huge["state"]["workspaces"][0]
        huge["state"]["workspaces"] = [dict(copy.deepcopy(ws), id=f"w-{i}") for i in range(120)]
        huge["mapping"] = []
        with self.assertRaises(rec.RecoveryError) as ctx:
            rec.build_record(huge, digest, pointer)                     # refused, never truncated
        self.assertEqual(ctx.exception.code, "record-oversize")


class ExchangeFixture(Fixture):
    """Two isolated memory stores and one bare exchange; the record travels only through `mem sync`."""

    def setUp(self):
        super().setUp()
        from helpers import git, init_bare, load_module  # tools/memory/tests
        self.git = git
        self.project = self.root / "project"
        self.project.mkdir()
        git(self.project, "init")
        git(self.project, "remote", "add", "origin", "https://example.invalid/team/project.git")
        self.remote = init_bare(self.root / "remote.git")
        (self.root / "runtime-projects").mkdir()
        gitconfig = self.root / "gitconfig"
        gitconfig.write_text("[user]\n\tname = recovery tests\n\temail = recovery-tests@example.invalid\n")
        (self.root / "memcfg" / "hearting").mkdir(parents=True)
        (self.root / "memcfg" / "hearting" / "memory-sync.json").write_text('{"enabled": false}\n')
        self.gitconfig = gitconfig
        for name in ("a", "b"):
            self.mem(name, "index", "--rebuild")
            sync = load_module("sync_v2")
            con = sqlite3.connect(self.root / f"store-{name}" / "memory.db")
            try:
                con.execute("BEGIN IMMEDIATE")
                sync.initialize_fresh_v2_epoch(con, "test-fresh-epoch", proof="empty-store-proof")
                sync.activate_v2_only_fence(con, "test-fresh-epoch", fence_proof="test-suite-v2-only-writer-proof",
                                            operator_authorized=True)
                con.commit()
            finally:
                con.close()
        self.host_b = self.make_host("b", identity="host-b")
        self.install_conversations(self.host)

    def mem_env(self, name, remote=False):
        inherited = {k: v for k, v in os.environ.items() if not k.startswith(("MEM_", "AGENT_", "CODEX_", "OPENCODE_", "CLAUDE", "FLEET_"))}
        env = fixture_env.build_environment(self.root, ROOT, base=inherited)   # scrubs/rebinds ZDOTDIR and the other host selectors
        env.update({"AGENT_HOME": str(ROOT), "GIT_CONFIG_GLOBAL": str(self.gitconfig), "HOME": str(self.root / "memhome"),
                    "MEM_DUMP_COMMIT": "0", "MEM_EXCHANGE_AUTO": "0", "MEM_PROJECTS": str(self.root / "runtime-projects"),
                    "MEM_STORE": str(self.root / f"store-{name}"), "XDG_CONFIG_HOME": str(self.root / "memcfg"),
                    "XDG_STATE_HOME": str(self.root / f"state-{name}"), "TMPDIR": str(self.root / "tmp-mem")})
        (self.root / "memhome").mkdir(exist_ok=True)
        (self.root / "tmp-mem").mkdir(exist_ok=True)
        keep_runner_bytecode(env)
        if remote:
            env.update({"MEM_SYNC_DIR": str(self.root / f"exchange-{name}.git"), "MEM_SYNC_REF": "refs/heads/memory-v2",
                        "MEM_SYNC_REMOTE": "1", "MEM_SYNC_REMOTE_URL": str(self.remote)})
        return env

    def mem(self, name, *args, remote=False, ok=True):
        done = subprocess.run([sys.executable, str(MEM), *args], cwd=self.project, env=self.mem_env(name, remote), text=True,
                              capture_output=True, timeout=120)
        if ok:
            self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        return done

    def sync(self, *names):
        for name in names:
            done = self.mem(name, "sync", "--json", remote=True, ok=False)
            self.assertIn(done.returncode, (0, 1), done.stderr + done.stdout)

    def with_store(self, host, name, remote=False):
        env = dict(host["env"])
        env.update({k: v for k, v in self.mem_env(name, remote).items() if k.startswith(("MEM_", "GIT_")) or k in ("XDG_STATE_HOME",)})
        env["XDG_CONFIG_HOME"] = host["env"]["XDG_CONFIG_HOME"]
        env["HOME"] = host["env"]["HOME"]
        return env

    def publish(self, **kw):
        env = self.with_store(self.host, "a")
        return rec.snapshot(backup_root=str(self.backup), env=env, publish_record=True, **kw)


class MemoryExchangeTests(ExchangeFixture):

    def test_record_travels_through_memory_and_layout_restores_without_the_restricted_store(self):
        result = self.publish()
        self.assertEqual(result["record"]["status"], "published")
        self.assertEqual(result["status"], "partial")
        self.sync("a", "b")
        env_b = self.with_store(self.host_b, "b")
        env_b["HEARTING_RECOVERY_BACKUP_ROOT"] = str(self.root / "unmounted")              # the NAS is not there on host b
        found = rec.discover(env_b, backup_root=None)
        self.assertEqual([s["source"] for s in found["sources"]], ["host-a/default"])
        listed = found["sources"][0]
        self.assertEqual(listed["pointer"]["status"], "bundle-unavailable")
        self.assertFalse(listed["stale"])
        self.assertIn("age_minutes", listed)
        self.assertIsNotNone(listed["store_updated"])
        self.assertIsInstance(listed["remote"]["fetched_age_minutes"], float)    # it arrived through the exchange
        # Dry run and apply from the record alone: layout and mapping are exact, conversations are unavailable.
        into = self.host_b["base"] / "rc1"
        dry = rec.restore(into=into, record="host-a/default", env=env_b)
        self.assertEqual(dry["origin"], "record")
        self.assertEqual({p["payload"] for p in dry["panes"]}, {"conversation-unavailable"})
        self.assertFalse(into.exists())
        applied = rec.restore(into=into, record="host-a:default", apply=True, env=env_b)
        staged = json.loads((into / "xdg-config" / "herdr" / "session.json").read_text())
        state, mapping, _ = rec.normalize_state(staged)
        self.assertEqual(state, self.manifest(result["backup_path"])["state"])
        self.assertEqual(self.mapping_tuples(mapping), self.EXPECTED_MAPPING)
        self.assertFalse((into / "native").exists())
        self.assertEqual(applied["status"], "staged")
        self.assertEqual(self.launches(), [])
        # With the restricted store reachable, the same record also stages the original conversations.
        env_b["HEARTING_RECOVERY_BACKUP_ROOT"] = str(self.backup)
        into2 = self.host_b["base"] / "rc2"
        full = rec.restore(into=into2, record="host-a/default", apply=True, env=env_b)
        self.assertEqual({p["payload"] for p in full["panes"] if p["native_id"] != LOST_ID}, {"ready"})
        self.assertIn(FINAL["codex"], next((into2 / "native" / "codex").rglob("*.jsonl")).read_text())
        self.assertEqual(rec.discover(env_b)["sources"][0]["pointer"]["status"], "bundle-reachable")

    def test_discovery_reports_missing_malformed_stale_and_broken_pointers(self):
        env_b = self.with_store(self.host_b, "b")
        env_b["HEARTING_RECOVERY_BACKUP_ROOT"] = str(self.backup)
        self.assertEqual(rec.discover(env_b)["sources"], [])
        with self.assertRaises(rec.RecoveryError) as ctx:
            rec.restore(into=self.host_b["base"] / "r", record="host-a/default", env=env_b)
        self.assertEqual(ctx.exception.code, "record-missing")
        listing = self.cli(self.host_b, "list", expect=None)
        self.assertEqual(listing["_code"], 3)                                   # no memory store configured for this host env
        result = self.publish()
        # A record with the right type but a malformed body is a typed problem, not a crash.
        self.mem("a", "add", "durable", rec.RECORD_TYPE, "this is not json at all, but long enough", "--scope", "global",
                 "--source", "herdr-recovery:junk:default")
        self.sync("a", "b")
        found = rec.discover(env_b)
        self.assertEqual([p["status"] for p in found["problems"]], ["record-malformed"])
        self.assertEqual([s["source"] for s in found["sources"]], ["host-a/default"])
        later = rec.discover(env_b, max_age_minutes=30, now=dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=45))
        self.assertTrue(later["sources"][0]["stale"])
        gen = Path(result["backup_path"])
        manifest = gen / "manifest.json"
        saved = manifest.read_bytes()
        manifest.write_bytes(saved.replace(b"hearting", b"hearTing", 1))
        self.assertEqual(rec.discover(env_b)["sources"][0]["pointer"]["status"], "bundle-mismatch")
        manifest.write_bytes(saved)
        # destructive-ok: reason=simulate a generation removed from the backup store; boundary=one `gen` directory inside this test's own backup root
        shutil.rmtree(gen)
        self.assertEqual(rec.discover(env_b)["sources"][0]["pointer"], {"status": "bundle-unavailable", "reason": "generation-not-found"})
        self.assertEqual(rec.discover(dict(env_b, HEARTING_RECOVERY_BACKUP_ROOT=str(self.root / "gone")))["sources"][0]["pointer"]["reason"],
                         "backup-root-unavailable")

    def test_a_record_restores_the_conversations_beside_a_damaged_one(self):
        held = Path(self.publish()["backup_path"]) / "conversations" / "001-codex.jsonl.000000"
        self.sync("a", "b")
        env_b = self.with_store(self.host_b, "b")
        env_b["HEARTING_RECOVERY_BACKUP_ROOT"] = str(self.backup)
        held.write_bytes(held.read_bytes()[:-1] + b"#")
        view = rec.restore(into=self.host_b["base"] / "r", record="host-a/default", apply=True, env=env_b)
        self.assertEqual({p["native_id"]: p["payload"] for p in view["panes"] if p["native_id"] != LOST_ID},
                         {CLAUDE_ID: "ready", CODEX_ID: "conversation-unavailable", OPENCODE_ID: "ready"})
        self.assertIn({"code": "conversation-damaged", "detail": f"w-alpha/0/2 codex {CODEX_ID}: conversations/{held.name}: digest differs"},
                      view["findings"])
        self.assertIsNone(view["conversation_reason"])

    def test_a_record_that_disagrees_with_its_bundle_is_not_trusted_for_conversations(self):
        result = self.publish()
        self.sync("a", "b")
        env_b = self.with_store(self.host_b, "b")
        env_b["HEARTING_RECOVERY_BACKUP_ROOT"] = str(self.backup)
        manifest = Path(result["backup_path"]) / "manifest.json"
        saved = manifest.read_bytes()
        doc = json.loads(saved)
        doc["state"]["workspaces"][0]["identity_cwd"] = "/somewhere/else"
        manifest.write_text(json.dumps(doc))
        view = rec.restore(into=self.host_b["base"] / "r", record="host-a/default", env=env_b)
        self.assertEqual(view["conversation_reason"], "bundle-mismatch")
        self.assertEqual({p["payload"] for p in view["panes"]}, {"conversation-unavailable"})
        manifest.write_bytes(saved)

    def test_newer_record_is_never_replaced_or_preferred_by_an_older_one(self):
        first = self.publish()
        self.sync("a", "b")
        time.sleep(0.01)
        second = self.publish()
        self.assertGreater(second["captured_at"], first["captured_at"])
        self.sync("a", "b")
        env_a, env_b = self.with_store(self.host, "a"), self.with_store(self.host_b, "b")
        for env in (env_a, env_b):
            self.assertEqual(rec.discover(env)["sources"][0]["generation"], second["generation"])
        # Re-publishing the older body (a late retry) must not bring it back.
        doc, digest = rec.verify_bundle(Path(first["backup_path"]), full=True)
        older = rec.build_record(doc, digest, f"host-a/default/{doc['generation']}").decode()
        self.mem("a", "add", "durable", rec.RECORD_TYPE, older, "--scope", "global", "--source", "herdr-recovery:host-a:default",
                 ok=False)
        self.sync("a", "b")
        for env in (env_a, env_b):
            self.assertEqual(rec.discover(env)["sources"][0]["generation"], second["generation"])
        # Two valid records claiming one source: the newest wins and the conflict is reported.
        rows = [{"id": "r1", "source_key": "herdr-recovery:host-a:default", "store_updated": "t", "body": older},
                {"id": "r2", "source_key": "herdr-recovery:host-a:default", "store_updated": "t",
                 "body": rec.build_record(*rec.verify_bundle(Path(second["backup_path"]), full=True)[:1],
                                          rec.verify_bundle(Path(second["backup_path"]))[1],
                                          f"host-a/default/{second['generation']}").decode()}]
        with mock.patch.object(rec, "read_records", return_value=(rows, None)):
            entry = rec.discover(env_b)["sources"][0]
        self.assertTrue(entry["conflict"])
        self.assertEqual(entry["generation"], second["generation"])

    def test_record_is_kept_out_of_routine_recall(self):
        self.publish()
        self.sync("a", "b")
        for name in ("a", "b"):
            prompt = "herdr recovery host-a default session layout"
            out = self.mem(name, "candidates", prompt).stdout
            self.assertNotIn(rec.RECORD_TYPE, out)
            self.assertNotIn("host-a", out)
            for query in ("host-a", "herdr recovery", "w-alpha"):
                for extra in ([], ["--all"], ["--full"]):
                    shown = self.mem(name, "recall", query, *extra).stdout.split("\n", 1)[1]    # past the echoed query
                    self.assertNotIn(rec.RECORD_TYPE, shown)
                    self.assertNotIn("w-alpha", shown)
            boot = self.mem(name, "bootstrap-context", "--query", "herdr recovery host-a", "--cwd", str(self.project)).stdout
            self.assertNotIn("w-alpha", boot)
            injected = self.mem(name, "inject").stdout
            self.assertNotIn("w-alpha", injected)
        listed = json.loads(self.mem("b", "recovery-records").stdout)
        self.assertEqual(len(listed["records"]), 1)

    def test_publish_failures_never_advance_the_record(self):
        first = self.publish()
        before = json.loads(self.mem("a", "recovery-records").stdout)["records"][0]["body"]
        # A failed snapshot publishes nothing.
        with mock.patch.object(rec, "capture_payload", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                self.publish()
        self.assertEqual(json.loads(self.mem("a", "recovery-records").stdout)["records"][0]["body"], before)
        # An oversize record is refused (typed, nothing written) while the generation itself stays valid.
        with mock.patch.object(rec, "RECORD_MAX_BYTES", 200):
            result = self.publish()
        self.assertEqual((result["status"], result["record"]["status"], result["exit"]), ("record-publish-failed", "record-oversize", 1))
        self.assertEqual(json.loads(self.mem("a", "recovery-records").stdout)["records"][0]["body"], before)
        rec.verify_bundle(Path(result["backup_path"]), full=True)
        # The memory command cannot run: typed failure, bundle kept.
        env = self.with_store(self.host, "a")
        gone = rec.snapshot(backup_root=str(self.backup), env=env, publish_record=True,
                            mem_cli=[sys.executable, str(self.root / "no-such-mem.py")])
        self.assertEqual(gone["status"], "record-publish-failed")
        self.assertEqual(first["record"]["status"], "published")

    def test_cli_round_trip_between_stores(self):
        env = self.with_store(self.host, "a")
        snap = subprocess.run([str(HARNESS), "session", "recovery", "snapshot", "--backup-root", str(self.backup),
                               "--publish-record", "--keep-recent", "5", "--keep-daily", "2", "--json"], env=env, text=True,
                              capture_output=True, timeout=180)
        self.assertEqual(snap.returncode, 0, snap.stdout + snap.stderr)
        self.sync("a", "b")
        env_b = self.with_store(self.host_b, "b")
        listed = subprocess.run([str(HARNESS), "session", "recovery", "list", "--backup-root", str(self.backup)], env=env_b,
                                text=True, capture_output=True, timeout=120)
        self.assertEqual(listed.returncode, 0, listed.stdout + listed.stderr)
        self.assertIn("host-a/default", listed.stdout)
        self.assertIn("bundle-reachable", listed.stdout)
        done = subprocess.run([str(HARNESS), "session", "recovery", "restore", "--record", "host-a/default", "--backup-root",
                               str(self.backup), "--into", str(self.host_b["base"] / "vc"), "--json"], env=env_b, text=True,
                              capture_output=True, timeout=120)
        self.assertEqual(json.loads(done.stdout)["status"], "dry-run")


class CadenceTests(ExchangeFixture):
    """Save cadence: change-driven record, coalesced bursts, separate full-generation interval, three distinct phases."""

    def setUp(self):
        super().setUp()
        self.t0 = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)

    # -- helpers -------------------------------------------------------------------

    def tick(self, at=0, host=None, remote=False, **kw):
        host = host or self.host
        env = self.with_store(host, "a", remote)
        kw.setdefault("publish_record", True)
        return rec.snapshot(backup_root=str(self.backup), env=env, cadence=True,
                            now=self.t0 + dt.timedelta(seconds=at), **kw)

    def edit(self, mutate, mtime_at=-600):
        """Rewrite the saved Herdr state and stamp its mtime relative to t0 (old = settled, recent = a burst)."""
        state = copy.deepcopy(self.state)
        mutate(state)
        self.state = state
        self.install_state(self.host, state)
        stamp = (self.t0 + dt.timedelta(seconds=mtime_at)).timestamp()
        os.utime(self.source_dir(self.host) / "session.json", (stamp, stamp))

    def without_opencode(self):
        self.edit(lambda st: st["workspaces"][1]["tabs"][0]["panes"]["1"].pop("agent_session"))

    def ops(self, name="a"):
        con = sqlite3.connect(self.root / f"store-{name}" / "memory.db")
        try:
            return con.execute("SELECT COUNT(*) FROM sync_objects").fetchone()[0]
        finally:
            con.close()

    def stored_record(self, name="a"):
        row = json.loads(self.mem(name, "recovery-records").stdout)["records"][0]
        return json.loads(row["body"])

    def mapping_ids(self, record):
        return sorted(e["native_id"] for e in record["mapping"] if e["native_id"])

    def written(self):
        """When the held record was captured: every write moves it."""
        return self.stored_record()["captured_at"]

    # -- record cadence --------------------------------------------------------------

    def test_unchanged_writes_nothing_and_a_changed_layout_or_mapping_writes_exactly_once(self):
        self.edit(lambda st: None)
        first = self.tick(0)
        self.assertEqual((first["mode"], first["status"], first["record"]["status"]), ("full", "partial", "published"))
        ops, gens, wrote = self.ops(), self.gens(), self.written()
        self.assertEqual(len(gens), 1)
        for at in (60, 120):
            idle = self.tick(at)
            self.assertEqual((idle["status"], idle["exit"]), ("unchanged", 0))
            self.assertIsNone(idle["record"])
        self.assertEqual((self.ops(), self.gens(), self.written()), (ops, gens, wrote))
        # A changed native mapping: one write, no new generation.
        new_id = "44444444-4444-4444-8444-444444444444"
        self.edit(lambda st: st["workspaces"][0]["tabs"][0]["panes"]["3"].update(
            agent_session={"agent": "codex", "kind": "id", "source": "herdr:codex", "value": new_id}))
        moved = self.tick(180)
        self.assertEqual((moved["mode"], moved["status"], moved["record"]["status"]), ("record", "record-published", "published"))
        self.assertEqual((self.ops(), self.gens()), (ops, gens))
        self.assertGreater(self.written(), wrote)
        self.assertIn(new_id, self.mapping_ids(self.stored_record()))
        wrote = self.written()
        self.assertEqual(self.tick(240)["status"], "unchanged")
        self.assertEqual(self.written(), wrote)
        # A changed layout: one more write.
        self.edit(lambda st: st["workspaces"][0]["tabs"][0]["layout"]["Split"].update(ratio=0.7))
        self.assertEqual(self.tick(300)["status"], "record-published")
        self.assertGreater(self.written(), wrote)
        self.assertEqual(self.stored_record()["state"]["workspaces"][0]["tabs"][0]["layout"]["Split"]["ratio"], 0.7)
        wrote = self.written()
        self.assertEqual(self.tick(360)["status"], "unchanged")
        self.assertEqual((self.written(), self.ops(), self.gens()), (wrote, ops, gens))

    def test_a_burst_is_deferred_then_written_once_and_max_deferral_is_honored(self):
        self.edit(lambda st: None)
        self.tick(0)
        ops, wrote = self.ops(), self.written()
        base = 1000
        ratios = iter([0.31, 0.32, 0.33, 0.34])
        # Changes keep arriving: each tick sees a fresh mtime inside the coalesce window.
        for at in (0, 10, 20):
            self.edit(lambda st: st["workspaces"][0]["tabs"][0]["layout"]["Split"].update(ratio=next(ratios)), mtime_at=base + at)
            burst = self.tick(base + at + 2)
            self.assertEqual((burst["status"], burst["exit"], burst["mode"]), ("deferred-burst", 0, "deferred-burst"))
            self.assertIn("coalesce 30s", burst["detail"])
        self.assertEqual(self.written(), wrote)
        self.assertEqual(self.stored_record()["state"]["workspaces"][0]["tabs"][0]["layout"]["Split"]["ratio"], 0.4)
        settled = self.tick(base + 20 + 31)                 # quiet for longer than the window: the burst is one write
        self.assertEqual(settled["status"], "record-published")
        self.assertGreater(self.written(), wrote)
        self.assertEqual(self.stored_record()["state"]["workspaces"][0]["tabs"][0]["layout"]["Split"]["ratio"], 0.33)
        # A change that never settles is written once the maximum deferral is reached.
        wrote = self.written()
        results = []
        for at in (0, 20, 40, 60, 80, 100):
            self.edit(lambda st: st["workspaces"][0]["tabs"][0]["layout"]["Split"].update(ratio=0.5 + at / 1000),
                      mtime_at=3000 + at)
            results.append(self.tick(3000 + at + 1, max_defer_seconds=90, transcript_interval_minutes=1000)["status"])
        self.assertEqual(results, ["deferred-burst"] * 5 + ["record-published"])      # written at the bound, not when quiet
        self.assertGreater(self.written(), wrote)
        self.assertEqual(self.ops(), ops)

    def test_full_generation_cadence_is_independent_and_reports_coverage(self):
        self.without_opencode()
        self.assertEqual(self.tick(0)["mode"], "full")
        self.assertEqual(len(self.gens()), 1)
        # Within the interval a layout change is a record only: the conversations are older than the layout.
        self.edit(lambda st: st["workspaces"][0]["tabs"][0]["layout"]["Split"].update(ratio=0.6))
        light = self.tick(60)
        self.assertEqual((light["mode"], len(self.gens())), ("record", 1))
        ages = light["ages"]
        self.assertEqual((ages["saved_age_minutes"], ages["transcript_saved_age_minutes"]), (0.0, 1.0))
        self.assertEqual(self.stored_record()["transcript_saved_at"], self.manifest(self.gens()[0])["captured_at"])
        # Interval elapsed: the layout moved since the last generation, so one is taken; then idle ticks take none.
        again = self.tick(31 * 60)
        self.assertEqual((again["mode"], len(self.gens())), ("full", 2))
        self.assertEqual(self.tick(61 * 60)["status"], "unchanged")
        self.assertEqual(len(self.gens()), 2)
        # A grown conversation brings a generation once the interval has passed, not before.
        claude_file = next(Path(self.host["env"]["CLAUDE_CONFIG_DIR"]).rglob(f"{CLAUDE_ID}.jsonl"))
        claude_file.write_text(claude_file.read_text() + json.dumps({"type": "assistant", "sessionId": CLAUDE_ID, "message": "later"}) + "\n")
        self.assertEqual(self.tick(40 * 60)["status"], "unchanged")
        full = self.tick(62 * 60)
        self.assertEqual((full["mode"], full["record"]["status"]), ("full", "published"))
        self.assertEqual(len(self.gens()), 3)
        self.assertEqual(full["ages"]["transcript_saved_age_minutes"], 0.0)
        self.assertEqual(self.stored_record()["generation"], full["generation"])      # the pointer moved with the new generation
        # The interval knob is its own: a short interval brings the next one sooner.
        claude_file.write_text(claude_file.read_text() + json.dumps({"type": "assistant", "sessionId": CLAUDE_ID, "message": "again"}) + "\n")
        self.assertEqual(self.tick(62 * 60 + 4 * 60, transcript_interval_minutes=5)["status"], "unchanged")
        self.assertEqual(self.tick(62 * 60 + 6 * 60, transcript_interval_minutes=5)["mode"], "full")
        # Coverage is reported by check as well.
        checked = rec.check_latest(backup_root=str(self.backup), env=self.with_store(self.host, "a"),
                                   now=self.t0 + dt.timedelta(seconds=62 * 60 + 7 * 60))
        self.assertEqual(checked["stale_basis"], "last-tick")
        self.assertEqual(checked["ages"]["transcript_saved_age_minutes"], 1.0)

    def test_an_opencode_pane_has_no_cheap_marker_so_a_due_generation_always_captures(self):
        self.tick(0, )
        self.edit(lambda st: None)
        before = len(self.gens())
        again = self.tick(31 * 60)
        self.assertEqual((again["mode"], len(self.gens())), ("full", before + 1))

    def test_idle_host_is_not_stale_and_a_stopped_ticker_is(self):
        self.without_opencode()
        self.tick(0)
        for at in (60, 3600, 7200):
            self.tick(at)
        env = self.with_store(self.host, "a")
        ok = rec.check_latest(backup_root=str(self.backup), env=env, now=self.t0 + dt.timedelta(seconds=7230))
        self.assertEqual((ok["status"], ok["exit"]), ("partial", 0))                    # generation is 2 h old, ticks are not
        self.assertGreater(ok["age_minutes"], 100)
        gone = rec.check_latest(backup_root=str(self.backup), env=env, now=self.t0 + dt.timedelta(seconds=7200 + 3 * 3600))
        self.assertEqual((gone["status"], gone["exit"], gone["stale_basis"]), ("stale", 1, "last-tick"))

    # -- the three phases ------------------------------------------------------------------

    def test_saved_age_and_remote_confirmed_age_are_reported_or_typed_unsupported(self):
        self.without_opencode()
        done = self.tick(0, remote=True)
        self.assertEqual(done["record"]["remote"]["status"], "pending")                   # queued locally, not yet on the remote
        env_a = self.with_store(self.host, "a", remote=True)
        later = self.t0 + dt.timedelta(seconds=120)
        pending = rec.check_latest(backup_root=str(self.backup), env=env_a, now=later)
        self.assertEqual(pending["remote"]["status"], "pending")
        self.assertIsNone(pending["remote"]["remote_confirmed_age_minutes"])
        self.assertIn("saved_age_minutes", pending["ages"])
        self.sync("a", "b")
        confirmed = rec.check_latest(backup_root=str(self.backup), env=env_a, now=dt.datetime.now(dt.timezone.utc))
        self.assertEqual(confirmed["remote"]["status"], "confirmed")
        self.assertIsInstance(confirmed["remote"]["remote_confirmed_age_minutes"], float)
        # The other store knows when it folded the record, not when the source confirmed it: typed, never guessed.
        env_b = self.with_store(self.host_b, "b", remote=True)
        env_b["HEARTING_RECOVERY_BACKUP_ROOT"] = str(self.backup)
        listed = rec.discover(env_b)["sources"][0]
        self.assertEqual(listed["remote"]["status"], "remote-confirmation-unsupported")
        self.assertEqual(listed["remote"]["reason"], "record-from-another-host")
        self.assertIsNone(listed["remote_confirmed_age_minutes"])
        self.assertIn("saved_age_minutes", listed)
        self.assertIn("transcript_saved_age_minutes", listed)
        self.assertIsInstance(listed["remote"]["fetched_age_minutes"], float)
        # No exchange remote configured: reported as such. Memory unavailable: typed.
        plain = rec.check_latest(backup_root=str(self.backup), env=self.with_store(self.host, "a"),
                                 now=dt.datetime.now(dt.timezone.utc))
        self.assertEqual(plain["remote"]["status"], "remote-not-configured")
        gone = rec.check_latest(backup_root=str(self.backup), env=env_a, now=dt.datetime.now(dt.timezone.utc),
                                mem_cli=[sys.executable, str(self.root / "no-such-mem.py")])
        self.assertEqual((gone["remote"]["status"], gone["remote"]["reason"]), ("remote-confirmation-unsupported", "memory-unavailable"))
        text = "\n".join(rec.render_lines("list", {**rec.discover(env_b), "status": "ok"}))
        self.assertIn("saved_age", text)
        self.assertIn("remote-confirmation-unsupported", text)
        self.assertNotRegex(text, r"(?i)\blag\b|within \d+ ?(s|min)")                      # no lag promise anywhere

    def test_explicit_fetch_brings_recent_remote_state_before_discovery(self):
        self.without_opencode()
        self.tick(0, remote=True)
        self.sync("a")                                    # the source pushed; store b has not read anything yet
        env_b = self.with_store(self.host_b, "b", remote=True)
        env_b["HEARTING_RECOVERY_BACKUP_ROOT"] = str(self.backup)
        self.assertEqual(rec.discover(env_b)["sources"], [])             # lazy path: nothing folded yet
        found = rec.discover(env_b, fetch=True)
        self.assertEqual(found["fetch"]["status"], "fetched", found["fetch"])
        self.assertEqual([s["source"] for s in found["sources"]], ["host-a/default"])
        # restore --record fetches by default through the CLI and reports it.
        fresh = self.with_store(self.host_b, "b", remote=True)
        fresh["HEARTING_RECOVERY_BACKUP_ROOT"] = str(self.backup)
        dry = rec.restore(into=self.host_b["base"] / "rf", record="host-a/default", env=fresh, fetch=True)
        self.assertEqual((dry["status"], dry["fetch"]["status"]), ("dry-run", "fetched"))
        skipped = rec.restore(into=self.host_b["base"] / "rg", record="host-a/default", env=fresh)
        self.assertEqual(skipped["fetch"]["status"], "fetch-skipped")

    def test_failed_or_unconfigured_fetch_falls_back_to_the_local_store_and_says_so(self):
        self.without_opencode()
        self.tick(0, remote=True)
        self.sync("a", "b")
        env_b = self.with_store(self.host_b, "b", remote=True)
        env_b["HEARTING_RECOVERY_BACKUP_ROOT"] = str(self.backup)
        env_b["MEM_SYNC_REMOTE_URL"] = str(self.root / "no-such-remote.git")
        down = rec.discover(env_b, fetch=True)
        self.assertEqual(down["fetch"]["status"], "fetch-failed")
        self.assertEqual(down["fetch"]["fallback"], "local-state")
        self.assertEqual([s["source"] for s in down["sources"]], ["host-a/default"])      # local state still lists
        lines = rec.render_lines("list", {**down, "status": "ok"})
        self.assertTrue(any("fetch-failed" in l and "using local state" in l for l in lines))
        offline = self.with_store(self.host_b, "b")
        offline["HEARTING_RECOVERY_BACKUP_ROOT"] = str(self.backup)
        self.assertEqual(rec.discover(offline, fetch=True)["fetch"]["status"], "fetch-not-configured")
        missing = rec.fetch_remote(offline, [sys.executable, str(self.root / "no-such-mem.py")])
        self.assertEqual((missing["status"], missing["fallback"]), ("fetch-failed", "local-state"))

    def test_a_newer_layout_than_the_conversations_still_restores_and_marks_missing_ones(self):
        self.without_opencode()
        self.tick(0)
        new_id = "55555555-5555-4555-8555-555555555555"
        self.edit(lambda st: st["workspaces"][0]["tabs"][0]["panes"]["3"].update(
            agent_session={"agent": "claude", "kind": "id", "source": "herdr:claude", "value": new_id}))
        self.assertEqual(self.tick(90)["mode"], "record")
        self.sync("a", "b")
        env_b = self.with_store(self.host_b, "b")
        env_b["HEARTING_RECOVERY_BACKUP_ROOT"] = str(self.backup)
        dry = rec.restore(into=self.host_b["base"] / "rn", record="host-a/default", env=env_b)
        by_id = {p["native_id"]: p["payload"] for p in dry["panes"]}
        self.assertEqual((by_id[CLAUDE_ID], by_id[CODEX_ID]), ("ready", "ready"))     # from the older full generation
        self.assertEqual(by_id[new_id], "conversation-unavailable")                    # not captured yet; layout unaffected
        self.assertEqual(dry["layout"]["panes"], 6)
        self.assertIsNone(dry["conversation_reason"])
        env_b["HEARTING_RECOVERY_BACKUP_ROOT"] = str(self.root / "unmounted")
        alone = rec.restore(into=self.host_b["base"] / "ro", record="host-a/default", apply=True, env=env_b)
        staged = json.loads((self.host_b["base"] / "ro" / "xdg-config" / "herdr" / "session.json").read_text())
        self.assertIn(new_id, json.dumps(staged))
        self.assertEqual(alone["status"], "staged")

    # -- failures keep the last good record and generation ----------------------------------------

    def test_failed_capture_in_every_mode_keeps_the_last_good_record_and_generation(self):
        self.without_opencode()
        self.tick(0)
        good_record = self.mem("a", "recovery-records").stdout
        gens, ops = self.gens(), self.ops()

        def untouched():
            self.assertEqual((self.mem("a", "recovery-records").stdout, self.gens(), self.ops()), (good_record, gens, ops))

        # full mode: capture fails
        with mock.patch.object(rec, "capture_payload", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                self.tick(10, force=True)
        untouched()
        self.assertEqual(self.tick(20)["status"], "unchanged")
        # record mode: publication fails, oversize refuses, source unreadable; nothing advances and the retry writes once
        self.edit(lambda st: st["workspaces"][0]["tabs"][0]["layout"]["Split"].update(ratio=0.55))
        with mock.patch.object(rec, "publish_record_for", side_effect=rec.RecoveryError("record-publish-failed", "boom")):
            failed = self.tick(30)
        self.assertEqual((failed["status"], failed["exit"]), ("record-publish-failed", 1))
        untouched()
        with mock.patch.object(rec, "RECORD_MAX_BYTES", 200):
            big = self.tick(40)
        self.assertEqual((big["status"], big["record"]["status"]), ("record-publish-failed", "record-oversize"))
        untouched()
        src = self.source_dir(self.host) / "session.json"
        saved = src.read_bytes()
        src.write_text("{not json")
        with self.assertRaises(rec.RecoveryError) as ctx:
            self.tick(50)
        self.assertEqual(ctx.exception.code, "inconsistent-state")
        untouched()
        src.write_bytes(saved)
        os.utime(src, ((self.t0 - dt.timedelta(seconds=600)).timestamp(),) * 2)
        retry = self.tick(60)
        self.assertEqual((retry["status"], self.ops()), ("record-published", ops))
        self.assertEqual(self.stored_record()["state"]["workspaces"][0]["tabs"][0]["layout"]["Split"]["ratio"], 0.55)
        # full mode where the record fails after the generation verified: the generation stays, the old record stays,
        # and the next tick publishes it as a record that points at the newer generation.
        good_record, ops = self.mem("a", "recovery-records").stdout, self.ops()
        claude_file = next(Path(self.host["env"]["CLAUDE_CONFIG_DIR"]).rglob(f"{CLAUDE_ID}.jsonl"))
        claude_file.write_text(claude_file.read_text() + json.dumps({"type": "assistant", "sessionId": CLAUDE_ID, "message": "n"}) + "\n")
        with mock.patch.object(rec, "publish_record_for", side_effect=rec.RecoveryError("record-publish-failed", "boom")):
            half = self.tick(40 * 60)
        self.assertEqual((half["mode"], half["status"], len(self.gens())), ("full", "record-publish-failed", 2))
        self.assertEqual(self.mem("a", "recovery-records").stdout, good_record)
        healed = self.tick(40 * 60 + 60)
        self.assertEqual((healed["status"], self.ops()), ("record-published", ops))
        self.assertEqual(self.stored_record()["generation"], self.gens()[-1].name)

    def test_a_store_another_command_is_writing_defers_the_scheduled_record_and_lasting_that_way_goes_stale(self):
        """A long exchange holds the store's write lock past the wait of one command; the next tick writes the record."""
        self.without_opencode()
        self.tick(0)
        good_record, ops = self.mem("a", "recovery-records").stdout, self.ops()
        self.edit(lambda st: st["workspaces"][0]["tabs"][0]["layout"]["Split"].update(ratio=0.55))
        writer = sqlite3.connect(self.root / "store-a" / "memory.db", isolation_level=None)
        self.addCleanup(writer.close)
        writer.execute("BEGIN IMMEDIATE")
        busy = self.tick(60)
        self.assertEqual((busy["status"], busy["exit"], busy["record"]["status"]), ("record-deferred", 0, "memory-busy"))
        # A full generation whose record waits does not count as a save that covers the source, however short its interval.
        claude_file = next(Path(self.host["env"]["CLAUDE_CONFIG_DIR"]).rglob(f"{CLAUDE_ID}.jsonl"))
        claude_file.write_text(claude_file.read_text() + json.dumps({"type": "assistant", "sessionId": CLAUDE_ID, "message": "n"}) + "\n")
        full = self.tick(6 * 60, transcript_interval_minutes=5)
        self.assertEqual((full["mode"], full["status"], full["exit"], len(self.gens())), ("full", "record-deferred", 0, 2))
        self.assertEqual((self.mem("a", "recovery-records").stdout, self.ops()), (good_record, ops))
        checked = rec.check_latest(backup_root=str(self.backup), env=self.with_store(self.host, "a"), max_age_minutes=10,
                                   now=self.t0 + dt.timedelta(minutes=12))
        self.assertEqual((checked["status"], checked["exit"], checked["stale_basis"]), ("stale", 1, "last-tick"))
        # A person who runs the snapshot is told that the record was not written.
        by_hand = self.publish()
        self.assertEqual((by_hand["status"], by_hand["exit"], by_hand["record"]["status"]),
                         ("record-publish-failed", 1, "memory-busy"))
        writer.execute("ROLLBACK")
        self.assertEqual((self.tick(13 * 60)["status"], self.ops()), ("record-published", ops))
        self.assertNotEqual(self.mem("a", "recovery-records").stdout, good_record)

    def test_scheduled_commands_leave_the_failed_upload_notice_for_a_person(self):
        """The notice is said once, on the stderr of a memory command; nobody sees that of the commands run here."""
        self.without_opencode()
        state_file = self.root / "store-a" / ".exchange-state.json"
        failed = json.dumps({"failure_notice": {"reason": "push-retry-exhausted", "at": time.time()}})
        env = self.with_store(self.host, "a")
        for name, command in (("a tick that writes the record", lambda: self.tick(0)["record"]["status"]),
                              ("a tick with nothing new", lambda: self.tick(60)["status"]),
                              ("check", lambda: rec.check_latest(backup_root=str(self.backup), env=env)["exit"]),
                              ("list", lambda: rec.discover(env, fetch=True)["fetch"]["status"]),
                              ("the record reader alone", lambda: self.mem("a", "recovery-records").returncode)):
            with self.subTest(name):
                state_file.write_text(failed)
                self.assertIn(command(), ("published", "unchanged", 0, "fetch-not-configured"))
                self.assertIn("failure_notice", json.loads(state_file.read_text()))
        self.assertIn("last background exchange failed: push-retry-exhausted", self.mem("a", "recall", "anything").stderr)
        self.assertNotIn("failure_notice", json.loads(state_file.read_text()))

    # -- policy and the public command ---------------------------------------------------------

    def test_knobs_come_from_the_shared_policy_environment_and_bad_values_are_refused(self):
        env = {"HEARTING_RECOVERY_COALESCE_SECONDS": "12", "HEARTING_RECOVERY_MAX_DEFER_SECONDS": "99",
               "HEARTING_RECOVERY_TRANSCRIPT_INTERVAL_MINUTES": "7", "HEARTING_RECOVERY_KEEP_RECENT": "9"}
        self.assertEqual(rec.cadence_policy(env), {"coalesce_seconds": 12, "max_defer_seconds": 99, "transcript_interval_minutes": 7,
                                                   "keep_recent": 9, "keep_daily": None})
        self.assertEqual(rec.cadence_policy({}, coalesce_seconds=3)["coalesce_seconds"], 3)             # flag beats environment
        self.assertEqual(rec.cadence_policy({})["transcript_interval_minutes"], rec.DEFAULT_TRANSCRIPT_INTERVAL_MINUTES)
        for bad in ({"HEARTING_RECOVERY_COALESCE_SECONDS": "soon"}, {"HEARTING_RECOVERY_KEEP_RECENT": "0"},
                    {"HEARTING_RECOVERY_MAX_DEFER_SECONDS": "-1"}):
            with self.assertRaises(rec.RecoveryError) as ctx:
                rec.cadence_policy(bad)
            self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ("policy-invalid", 64))

    def test_public_command_tick_is_idempotent_and_typed(self):
        self.without_opencode()
        host_env = self.with_store(self.host, "a")

        def run(*extra):
            done = subprocess.run([str(HARNESS), "session", "recovery", "snapshot", "--backup-root", str(self.backup),
                                   "--publish-record", "--cadence", *extra, "--json"], env=host_env, text=True,
                                  capture_output=True, timeout=180, stdin=subprocess.DEVNULL)
            return done.returncode, json.loads(done.stdout)
        code, first = run()
        self.assertEqual(code, 0, first)
        self.assertIn(first["status"], ("partial", "complete", "deferred-burst"))          # a state saved just now may still be settling
        self.edit(lambda st: None)
        code, second = run("--force")
        self.assertEqual((code, second["mode"]), (0, "full"))
        code, third = run()
        self.assertEqual((code, third["status"], third["exit"]), (0, "unchanged", 0))
        self.assertEqual(third["policy"], {"coalesce_seconds": 30, "max_defer_seconds": 300, "transcript_interval_minutes": 30})
        self.assertIn("saved_age_minutes", third["ages"])
        done = subprocess.run([str(HARNESS), "session", "recovery", "snapshot", "--backup-root", str(self.backup), "--cadence"],
                              env=dict(host_env, HEARTING_RECOVERY_COALESCE_SECONDS="soon"), text=True, capture_output=True,
                              timeout=60, stdin=subprocess.DEVNULL)
        self.assertEqual(done.returncode, 64, done.stdout + done.stderr)


class RecoveryPlaceTests(ExchangeFixture):
    """The record's own overwritten place on the exchange: what a reboot must not cost, mixed releases, no growth."""

    REF = "refs/heads/memory-v2-recovery/"

    def setUp(self):
        super().setUp()
        # Ticks name their own times: all past, unless a test means a date ahead of the clock.
        self.t0 = dt.datetime.now(dt.timezone.utc).replace(microsecond=0) - dt.timedelta(hours=2)

    tick = CadenceTests.tick
    edit = CadenceTests.edit
    without_opencode = CadenceTests.without_opencode
    ops = CadenceTests.ops

    def boot(self, name):
        registry = rec._utility("resource_run_registry")
        identity = {"boot_id": name, "boot_host": "0" * 32 + ":host-a"} if name else {}
        return mock.patch.object(registry, "boot_identity", return_value=identity)

    def bare(self, label):
        """What Herdr holds just after a reboot: one shell, no agent window."""
        cwd = str(self.cwd)
        state = {"version": 3, "active": 0, "selected": 0, "agent_panel_scope": "AllWorkspaces", "sidebar_width": 32,
                 "sidebar_section_split": 0.5, "collapsed_space_keys": [],
                 "workspaces": [{"id": "w-new", "custom_name": label, "identity_cwd": cwd, "active_tab": 0,
                                 "tabs": [{"custom_name": None, "zoomed": False, "focused": 1, "root_pane": 1,
                                           "layout": pane_node(1), "panes": {"1": {"cwd": cwd}}}]}]}
        self.edit(lambda st: (st.clear(), st.update(state)))

    def reader(self):
        env = self.with_store(self.host_b, "b", remote=True)
        env["HEARTING_RECOVERY_BACKUP_ROOT"] = str(self.backup)
        return env

    def listed(self, env=None, **kw):
        return rec.discover(env or self.reader(), **kw)["sources"][0]

    def staged(self, into):
        state, mapping, _ = rec.normalize_state(json.loads((into / "xdg-config" / "herdr" / "session.json").read_text()))
        return state, mapping

    def test_the_records_of_earlier_boots_stay_selectable_across_two_reboots(self):
        self.without_opencode()
        with self.boot("boot-a"):
            first = self.tick(0)
            self.edit(lambda st: st["workspaces"][0]["tabs"][0]["layout"]["Split"].update(ratio=0.6))
            self.assertEqual(self.tick(30)["status"], "record-published")          # same boot: nothing is kept beside
        before = self.manifest(first["backup_path"])
        layout_a, _ = rec.normalize_state(self.state)[:2]
        self.sync("a", "b")
        self.assertEqual(self.listed()["earlier"], [])
        for boot, at in (("boot-b", 60), ("boot-c", 180)):
            with self.boot(boot):
                for offset in (0, 60):
                    self.bare(f"{boot}-{offset}")
                    self.assertEqual(self.tick(at + offset)["record"]["status"], "published")
        self.sync("a", "b")
        source = self.listed()
        self.assertEqual((source["summary"]["agent_panes"], source["conflict"]), (0, False))
        self.assertEqual([(old["generation"], old["agent_panes"], old["resume_eligible"], old["pointer"]["status"])
                          for old in source["earlier"]],
                         [(first["generation"], 0, 0, "bundle-reachable"),
                          (first["generation"], 3, 2, "bundle-reachable")])
        lines = rec.render_lines("list", {**rec.discover(self.reader()), "status": "ok"})
        self.assertIn(f"    earlier boot: {first['generation']}  captured {source['earlier'][1]['captured_at']}; panes 6, "
                      "with conversations 2/3; store bundle-reachable", lines)
        # The default is still the newest record; it says where the conversations are and does not switch by itself.
        dry = rec.restore(into=self.host_b["base"] / "r0", record="host-a/default", env=self.reader())
        self.assertEqual((dry["layout"]["agent_panes"], dry["panes"]), (0, []))
        said = [f["detail"] for f in dry["findings"] if f["code"] == "earlier-boot-has-more-conversations"]
        self.assertEqual(len(said), 1)
        self.assertIn(f"--record host-a/default --generation {first['generation']}", said[0])
        into = self.host_b["base"] / "r1"
        old = rec.restore(into=into, record="host-a/default", generation=first["generation"], apply=True, env=self.reader())
        state, mapping = self.staged(into)
        self.assertEqual(state, layout_a)
        self.assertEqual(len(mapping), 3)
        ready = {p["native_id"]: p["payload"] for p in old["panes"]}
        self.assertEqual(ready, {CLAUDE_ID: "ready", CODEX_ID: "ready", LOST_ID: "conversation-unavailable"})
        self.assertIn(FINAL["codex"], next((into / "native" / "codex").rglob("*.jsonl")).read_text())
        self.assertFalse([f for f in old["findings"] if f["code"] == "earlier-boot-has-more-conversations"])
        self.assertEqual(before["generation"], old["generation"])
        with self.assertRaises(rec.RecoveryError) as ctx:
            rec.restore(into=self.host_b["base"] / "r2", record="host-a/default", env=self.reader(),
                        generation="gen-20000101T000000000000Z-0000")
        self.assertEqual(ctx.exception.code, "record-generation-missing")
        # A later full generation after the reboot changes nothing about the earlier ones.
        with self.boot("boot-c"):
            self.bare("boot-c-later")
            later = self.tick(40 * 60)
        self.assertNotEqual(later["generation"], first["generation"])
        self.sync("a", "b")
        self.assertEqual([old["resume_eligible"] for old in self.listed()["earlier"]], [0, 2])
        # The public command, on the other server.
        env = self.reader()
        shown = subprocess.run([str(HARNESS), "session", "recovery", "restore", "--record", "host-a/default",
                                "--generation", first["generation"], "--into", str(self.host_b["base"] / "vc"), "--json"],
                               env=env, text=True, capture_output=True, timeout=180)
        self.assertEqual(shown.returncode, 0, shown.stdout + shown.stderr)
        self.assertEqual(json.loads(shown.stdout)["layout"]["agent_panes"], 3)
        # An unreachable remote: the last received values, and it says so.
        env["MEM_SYNC_REMOTE_URL"] = str(self.root / "no-such-remote.git")
        down = rec.discover(env, fetch=True)
        self.assertEqual((down["fetch"]["status"], down["fetch"]["fallback"]), ("fetch-failed", "local-state"))
        self.assertEqual([old["resume_eligible"] for old in down["sources"][0]["earlier"]], [0, 2])
        offline = rec.restore(into=self.host_b["base"] / "r3", record="host-a/default", generation=first["generation"],
                              env=env, fetch=True)
        self.assertEqual((offline["fetch"]["status"], {p["native_id"]: p["payload"] for p in offline["panes"]}),
                         ("fetch-failed", ready))

    def test_three_earlier_boots_are_kept_and_an_unknown_boot_counts_as_one(self):
        self.without_opencode()
        kept = lambda: [json.loads(body)["state"]["workspaces"][0]["custom_name"]  # noqa: E731
                        for body in json.loads(self.mem("a", "recovery-records").stdout)["records"][0].get("earlier", [])]
        for index, boot in enumerate(("b1", "b2", "b3", "b4", "b5")):
            with self.boot(boot):
                self.bare(boot)
                self.tick(60 * index)
        self.assertEqual(kept(), ["b4", "b3", "b2"])
        with self.boot(""):
            self.bare("unknown")
            self.tick(600)
            self.assertEqual(kept(), ["b5", "b4", "b3"])
            self.bare("unknown again")
            self.tick(630)
        self.assertEqual(kept(), ["b5", "b4", "b3"])          # one record a mark, the unknown one included
        with self.boot("b6"):
            self.bare("b6")
            self.tick(660)
        self.assertEqual(kept(), ["unknown again", "b5", "b4"])

    def test_a_save_of_unknown_boot_does_not_cost_the_record_before_it(self):
        self.without_opencode()
        with self.boot("boot-a"):
            first = self.tick(0)
        for boot, at in (("", 60), ("boot-b", 120)):
            with self.boot(boot):
                self.bare(boot or "unknown")
                self.tick(at)
        self.sync("a", "b")
        self.assertEqual([old["agent_panes"] for old in self.listed()["earlier"]], [0, 3])
        old = rec.restore(into=self.host_b["base"] / "r0", record="host-a/default", generation=first["generation"],
                          env=self.reader())
        self.assertEqual(old["layout"]["agent_panes"], 3)

    def test_a_store_put_back_from_an_older_copy_does_not_publish_over_what_it_sent_since(self):
        self.without_opencode()
        store, copies = self.root / "store-a" / "memory.db", {}

        def copied(source, target):
            with contextlib.closing(sqlite3.connect(source)) as old, contextlib.closing(sqlite3.connect(target)) as new:
                old.backup(new)

        def copy_now(name):
            copies[name] = self.root / f"copy-{name}.db"
            copied(store, copies[name])

        def bare_tick(boot, label, at):
            with self.boot(boot):
                self.bare(label)
                self.assertEqual(self.tick(at)["record"]["status"], "published")

        copy_now("before the first record")
        with self.boot("boot-a"):
            first = self.tick(0)
        doc, digest = rec.verify_bundle(Path(first["backup_path"]), full=True)
        doc["source"]["endpoint"] = "second"
        env = self.with_store(self.host, "a")
        rec.publish_record_for(doc, digest, f"host-a/second/{doc['generation']}", env)
        self.sync("a")
        copy_now("in the first boot")
        bare_tick("boot-b", "b-first", 60)
        self.sync("a")
        copy_now("in the second boot")
        bare_tick("boot-b", "b-last", 120)
        self.sync("a", "b")
        ref = self.git(self.remote, "for-each-ref", "--format=%(refname)", self.REF).strip()
        sent = self.git(self.remote, "rev-parse", ref).strip()

        def names(reading):
            found = {s["source"]: s for s in rec.discover(reading)["sources"]}
            self.assertEqual(set(found), {"host-a/default", "host-a/second"})
            self.assertEqual(found["host-a/second"]["summary"]["resume_eligible"], 2)
            return found["host-a/default"]

        for turn, (name, copy_path) in enumerate(copies.items()):
            for first_step in ("sync", "save"):
                with self.subTest(copy=name, first_step=first_step):
                    copied(copy_path, store)
                    self.git(self.remote, "update-ref", ref, sent)
                    if first_step == "sync":
                        self.sync("a")                        # nothing written yet: its own records come back
                        self.assertEqual(self.git(self.remote, "rev-parse", ref).strip(), sent)
                        self.assertEqual([old["agent_panes"] for old in names(env)["earlier"]], [3])
                    bare_tick("boot-c", f"c-{turn}-{first_step}", 180 + 120 * turn + 60 * (first_step == "save"))
                    self.sync("a", "b")
                    for reading in (env, self.reader()):
                        self.assertEqual([old["agent_panes"] for old in names(reading)["earlier"]], [0, 3])
                    held = json.loads(self.mem("b", "recovery-records").stdout)["records"]
                    earlier = next(row["earlier"] for row in held if row["source"].endswith(":default"))
                    self.assertEqual(json.loads(earlier[0])["state"]["workspaces"][0]["custom_name"], "b-last")

    def test_the_newer_of_the_two_places_is_given_and_one_in_each_is_no_conflict(self):
        self.without_opencode()
        env = self.with_store(self.host, "a")
        snap = rec.snapshot(backup_root=str(self.backup), env=env)
        doc, digest = rec.verify_bundle(Path(snap["backup_path"]), full=True)
        early, late = (rec._iso(self.t0 - dt.timedelta(hours=hours)) for hours in (2, 1))

        def version(endpoint, captured):
            made = copy.deepcopy(doc)
            made["source"]["endpoint"], made["captured_at"] = endpoint, captured
            return made, f"host-a/{endpoint}/{made['generation']}"

        def earlier_release(endpoint, captured):
            made, pointer = version(endpoint, captured)
            self.mem("a", "add", "durable", rec.RECORD_TYPE, rec.build_record(made, digest, pointer).decode(), "--scope",
                     "global", "--source", f"herdr-recovery:host-a:{endpoint}")

        def this_release(endpoint, captured):
            made, pointer = version(endpoint, captured)
            ops = self.ops()
            done = rec.publish_record_for(made, digest, pointer, env)
            self.assertEqual((done["status"], self.ops()), ("published", ops))

        earlier_release("memory-only", early)
        this_release("place-only", early)
        earlier_release("place-newer", early)
        this_release("place-newer", late)
        this_release("memory-newer", early)
        earlier_release("memory-newer", late)
        want = {"host-a/memory-only": early, "host-a/place-only": early, "host-a/place-newer": late,
                "host-a/memory-newer": late}
        self.sync("a", "b")
        for reading in (env, self.reader()):
            found = rec.discover(reading)
            self.assertEqual({s["source"]: s["captured_at"] for s in found["sources"]}, want)
            self.assertEqual(({s["conflict"] for s in found["sources"]}, found["problems"]), ({False}, []))
        # A late retry of an older record changes nothing.
        with self.assertRaises(rec.RecoveryError) as ctx:
            this_release("place-only", rec._iso(self.t0 - dt.timedelta(days=1)))
        self.assertEqual(ctx.exception.code, "record-publish-failed")
        self.assertEqual({s["source"]: s["captured_at"] for s in rec.discover(env)["sources"]}, want)
        # The exchange branch of the operations holds operations only; this place is outside it.
        tracked = self.git(self.remote, "ls-tree", "-r", "--name-only", "refs/heads/memory-v2").split()
        self.assertEqual([name for name in tracked if not name.startswith("protocol/v2/ops/")], [])

    def test_a_bad_file_of_one_device_is_dropped_and_what_it_sent_before_stays(self):
        self.without_opencode()
        self.tick(0, remote=True)
        self.sync("a", "b")
        held = self.listed()["captured_at"]
        ref = self.git(self.remote, "for-each-ref", "--format=%(refname)", self.REF).strip()
        good = self.git(self.remote, "show", f"{ref}:recovery.json")
        secret = good.replace('\\"hostname\\":\\"', '\\"hostname\\":\\"token=abcdefghijklmnop ')
        self.assertNotEqual(secret, good)
        for bad in ("not json", secret, good.replace("hearting-memory-recovery/1", "hearting-memory-recovery/2")):
            blob = subprocess.run(["git", "--git-dir", str(self.remote), "hash-object", "-w", "--stdin"], input=bad,
                                  text=True, capture_output=True, check=True).stdout.strip()
            tree = subprocess.run(["git", "--git-dir", str(self.remote), "mktree"], input=f"100644 blob {blob}\trecovery.json\n",
                                  text=True, capture_output=True, check=True).stdout.strip()
            commit = subprocess.run(["git", "--git-dir", str(self.remote), "-c", "user.name=t", "-c", "user.email=t@t.invalid",
                                     "commit-tree", tree, "-m", "bad"], text=True, capture_output=True, check=True).stdout.strip()
            self.git(self.remote, "update-ref", ref, commit)
            self.sync("b")
            self.assertEqual((self.listed()["captured_at"], rec.discover(self.reader())["problems"]), (held, []), bad[:40])
        self.git(self.remote, "update-ref", "-d", ref)
        self.sync("b")
        self.assertEqual(rec.discover(self.reader())["sources"], [])

    def test_ten_sends_add_no_operation_and_leave_one_parentless_file(self):
        self.without_opencode()
        self.tick(0, remote=True)
        self.sync("a")
        ops = self.ops()
        for turn in range(1, 11):
            self.edit(lambda st: st["workspaces"][0]["tabs"][0]["layout"]["Split"].update(ratio=0.4 + turn / 100))
            self.assertEqual(self.tick(60 * turn, remote=True)["record"]["status"], "published")
            self.sync("a")
        self.assertEqual(self.ops(), ops)
        refs = self.git(self.remote, "for-each-ref", "--format=%(refname)", self.REF).split()
        self.assertEqual(len(refs), 1)
        self.assertEqual(self.git(self.remote, "rev-list", "--count", refs[0]).strip(), "1")
        self.assertEqual(self.git(self.remote, "ls-tree", "--name-only", refs[0]).split(), ["recovery.json"])
        self.assertIn('\\"ratio\\":0.5', self.git(self.remote, "show", f"{refs[0]}:recovery.json"))

    def body(self, doc, digest, **changes):
        made = {**doc, "captured_at": rec._iso(rec._now()), **changes}
        return rec.build_record(made, digest, f"host-a/default/{doc['generation']}").decode()

    def generation(self):
        self.without_opencode()
        snap = rec.snapshot(backup_root=str(self.backup), env=self.with_store(self.host, "a"))
        return rec.verify_bundle(Path(snap["backup_path"]), full=True)

    def age(self, name):
        """As if this store last received, and last tried to, an hour ago."""
        path = self.root / f"store-{name}" / ".exchange-state.json"
        state = json.loads(path.read_text()) if path.exists() else {}
        state.update(last_success_receive=time.time() - 3600, last_receive_attempt=time.time() - 3600)
        path.write_text(json.dumps(state))

    def stored(self, name, sql, *args):
        con = sqlite3.connect(self.root / f"store-{name}" / "memory.db")
        try:
            return [row[0] for row in con.execute(sql, args)]
        finally:
            con.close()

    def test_a_recovery_write_folds_and_receives_only_when_the_store_has_not_received_for_a_while(self):
        doc, digest = self.generation()
        self.sync("a")                                                  # this store has just received
        other = "written on the other server while this one was idle"
        self.mem("b", "add", "durable", "lesson", other, "--headline", "other server")
        self.sync("b")
        held = lambda: self.stored("a", "SELECT COUNT(*) FROM records WHERE body=?", other)  # noqa: E731
        self.assertEqual(self.inline("a", self.PUT % self.body(doc, digest)), {"folds": 0})
        self.assertEqual(held(), [0])
        self.age("a")
        self.assertGreaterEqual(self.inline("a", self.PUT % self.body(doc, digest))["folds"], 1)
        self.assertEqual(held(), [1])

    def test_an_operation_a_failed_pass_left_goes_out_with_the_next_recovery_write(self):
        doc, digest = self.generation()
        self.mem("a", "add", "durable", "lesson", "left unsent by a pass that failed", "--headline", "unsent")
        self.inline("a", 'mem._schedule_exchange("write")\nprint("{}")',
                    MEM_SYNC_REMOTE_URL=str(self.root / "no-such-remote.git"))
        states = lambda: set(self.stored("a", "SELECT state FROM sync_outbox"))  # noqa: E731
        self.assertNotIn("confirmed", states())
        self.age("a")
        self.inline("a", self.PUT % self.body(doc, digest))
        self.assertEqual(states(), {"confirmed"})

    def test_a_record_dated_ahead_of_the_clock_holds_nothing_back(self):
        self.without_opencode()
        day = 86400
        ratio = lambda value: self.edit(lambda st: st["workspaces"][0]["custom_name"] != value and  # noqa: E731
                                        st["workspaces"][0].update(custom_name=value))
        taken = lambda at: rec._iso(self.t0 + dt.timedelta(seconds=at))  # noqa: E731

        def now_is_listed(at):
            self.sync("a", "b")
            for env in (self.with_store(self.host, "a"), self.reader()):
                self.assertEqual(self.listed(env)["captured_at"], taken(at))

        with self.boot("boot-a"):
            self.assertEqual(self.tick(day)["record"]["status"], "published")            # the clock is a day ahead
        with self.boot("boot-b"):
            self.bare("after reboot")
            self.assertEqual(self.tick(0)["record"]["status"], "published")              # and right again
        now_is_listed(0)
        self.assertEqual(self.listed()["earlier"][0]["captured_at"], taken(day))
        dry = rec.restore(into=self.host_b["base"] / "r0", record="host-a/default", env=self.reader())
        self.assertEqual(dry["layout"]["agent_panes"], 0)                               # the newest is this boot's
        with self.boot("boot-b"):                                                       # the same within one boot
            ratio("ahead again")
            self.assertEqual(self.tick(day + 60)["record"]["status"], "published")
            ratio("right again")
            self.assertEqual(self.tick(60)["record"]["status"], "published")
        now_is_listed(60)
        # An earlier release's memory record dated ahead does not outrank it either.
        record = json.loads(self.mem("a", "recovery-records").stdout)["records"][0]["body"]
        self.mem("a", "add", "durable", rec.RECORD_TYPE, record.replace(taken(60), taken(day)), "--scope", "global",
                 "--source", "herdr-recovery:host-a:default")
        with self.boot("boot-b"):
            ratio("beside an old one")
            self.assertEqual(self.tick(120)["record"]["status"], "published")
        now_is_listed(120)

    COUNT_FOLDS = """
import protocol_v2
calls = []
def counted(name, real):
    def count(*args, **kwargs):
        calls.append(name)
        return real(*args, **kwargs)
    setattr(protocol_v2, name, count)
for name in ("fold_operations", "fold_once"):
    if hasattr(protocol_v2, name):
        counted(name, getattr(protocol_v2, name))
mem.put_recovery_record(%r, "boot-a")
mem._exchange_after_command()
print(__import__("json").dumps({"calls": calls}))
"""

    def on_remote(self, generation):
        return any(generation in self.git(self.remote, "show", f"{ref}:recovery.json")
                   for ref in self.git(self.remote, "for-each-ref", "--format=%(refname)", self.REF).split())

    def test_a_pass_for_this_place_alone_folds_nothing_at_all(self):
        doc, digest = self.generation()
        self.mem("a", "add", "durable", "lesson", "an ordinary record for the store to hold", "--headline", "held")
        self.sync("a")                                    # just received: the write below goes alone
        self.assertEqual(self.inline("a", self.COUNT_FOLDS % self.body(doc, digest)), {"calls": []})
        self.assertTrue(self.on_remote(doc["generation"]))

    def just_tried(self, name):
        """As if this store asked the remote a moment ago: a recovery write now goes alone."""
        path = self.root / f"store-{name}" / ".exchange-state.json"
        state = json.loads(path.read_text()) if path.exists() else {}
        state["last_receive_attempt"] = time.time()
        path.write_text(json.dumps(state))

    def publish_as(self, name, doc, digest, endpoint, captured=None):
        """A record of this generation under another source, written into store ``name`` and not yet sent."""
        made = {**doc, "source": {**doc["source"], "endpoint": endpoint}, "captured_at": captured or rec._iso(rec._now())}
        body = rec.build_record(made, digest, f"host-a/{endpoint}/{doc['generation']}").decode()
        self.mem(name, "recovery-records", "--put", body, "--boot", "boot-a")
        return made["captured_at"]

    def received(self, name):
        records = [json.loads(row["body"]) for row in json.loads(self.mem(name, "recovery-records").stdout)["records"]]
        return {record["source"]: record["captured_at"] for record in records}

    def sent(self, source, captured):
        self.sync("a")                                    # the healthy store receives it
        return self.received("a").get(source) == captured

    def blocked_stores(self):
        """``b``: records that no operation states. ``c``: never fenced."""
        self.mem("b", "add", "durable", "lesson", "captured operation state", "--headline", "captured")
        con = sqlite3.connect(self.root / "store-b" / "memory.db")
        try:
            con.execute("UPDATE records SET body='uncaptured old-writer mutation'")
            con.commit()
        finally:
            con.close()
        self.mem("c", "index", "--rebuild")
        return {"b": "semantic-state-without-v2-objects", "c": "fresh-or-sealed-seed-required"}

    def status_of(self, name):
        done = self.mem(name, "sync", "--json", remote=True, ok=False)
        return json.loads(done.stdout.splitlines()[-1])

    def test_blocked_operations_do_not_hold_this_place_back(self):
        doc, digest = self.generation()
        self.publish_as("a", doc, digest, "other")
        self.mem("a", "add", "durable", "lesson", "an operation the healthy store sends", "--headline", "sent")
        self.sync("a")
        ops = lambda: self.git(self.remote, "rev-parse", "refs/heads/memory-v2").strip()  # noqa: E731
        for name, reason in self.blocked_stores().items():
            with self.subTest(store=name):
                # The pass of this place alone.
                self.just_tried(name)
                captured = rec._iso(rec._now())
                made = {**doc, "source": {**doc["source"], "endpoint": f"{name}-alone"}, "captured_at": captured}
                body = rec.build_record(made, digest, f"host-a/{name}-alone/{doc['generation']}").decode()
                self.assertEqual(self.inline(name, self.PUT % body), {"folds": 0})
                self.assertIn("host-a/other", self.received(name))
                self.assertTrue(self.sent(f"host-a/{name}-alone", captured))
                # The full pass: the operations stay blocked, the place does not.
                newer = self.publish_as("a", doc, digest, "other")
                self.sync("a")
                captured = self.publish_as(name, doc, digest, f"{name}-full")
                before = ops()
                status = self.status_of(name)
                self.assertEqual((status["reason"], status["phases"]["remote-recovery"],
                                  status["phases"]["remote-fetch-validate"], status["phases"]["remote-push"]),
                                 (reason, "ok", "blocked", "blocked"))
                self.assertEqual(ops(), before)
                self.assertEqual(self.received(name)["host-a/other"], newer)
                self.assertTrue(self.sent(f"host-a/{name}-full", captured))
        # A local step of the sync that fails does not hold it back either.
        # destructive-ok: reason=make this fixture's own dump step fail; boundary=the one dump file of the private store-c
        (self.root / "store-c" / "dump.jsonl").unlink(missing_ok=True)
        (self.root / "store-c" / "dump.jsonl").mkdir()
        newer = self.publish_as("a", doc, digest, "other")
        self.sync("a")
        status = self.status_of("c")
        self.assertEqual((status["reason"], status["phases"]["remote-recovery"]), ("local-phase-failed", "ok"))
        self.assertEqual(self.received("c")["host-a/other"], newer)

    def test_list_fetch_exchanges_this_place_alone_and_speaks_for_it(self):
        self.without_opencode()
        self.tick(0, remote=True)
        self.sync("a", "b")
        ref = self.git(self.remote, "for-each-ref", "--format=%(refname)", self.REF).strip()
        good = self.git(self.remote, "rev-parse", ref).strip()
        # It fails: the other server's file is not one.
        filing = self.git(self.remote, "for-each-ref", "--format=%(objectname)", "refs/heads/memory-v2-filing/").split()
        self.git(self.remote, "update-ref", ref, filing[0])
        found = rec.discover(self.reader(), fetch=True)
        self.assertEqual(found["fetch"], {"status": "fetch-failed", "reason": "recovery-exchange-failed",
                                          "fallback": "local-state"})
        self.assertEqual([s["source"] for s in found["sources"]], ["host-a/default"])
        self.git(self.remote, "update-ref", ref, good)
        # A newer record and an ordinary memory are on the remote, and this store's own operations are blocked.
        self.edit(lambda st: st["workspaces"][0]["tabs"][0]["layout"]["Split"].update(ratio=0.6))
        self.assertEqual(self.tick(60, remote=True)["record"]["status"], "published")
        self.mem("a", "add", "durable", "lesson", "an ordinary memory of the other server", "--headline", "ordinary")
        self.sync("a")
        self.mem("b", "add", "durable", "lesson", "captured operation state", "--headline", "captured")
        con = sqlite3.connect(self.root / "store-b" / "memory.db")
        try:
            con.execute("UPDATE records SET body='uncaptured old-writer mutation'")
            con.commit()
        finally:
            con.close()
        ops = self.ops("b")
        found = rec.discover(self.reader(), fetch=True)
        self.assertEqual(found["fetch"], {"status": "fetched"})
        self.assertEqual(found["sources"][0]["captured_at"], rec._iso(self.t0 + dt.timedelta(seconds=60)))
        self.assertEqual(self.ops("b"), ops)                       # the ordinary memory was not asked for
        # Another exchange of this store holds it.
        real = rec._mem
        with mock.patch.object(rec, "_mem", side_effect=lambda command, *rest, **how: (
                mock.Mock(stdout='{"status": "busy"}\n', returncode=1) if "--fetch" in command
                else real(command, *rest, **how))):
            busy = rec.discover(self.reader(), fetch=True)
        self.assertEqual((busy["fetch"]["reason"], busy["fetch"]["fallback"], len(busy["sources"])),
                         ("another-memory-exchange-is-running", "local-state", 1))
        self.assertEqual(self.inline("b", "def held(): raise mem._SyncLockBusy('held')\nmem._sync_process_lock = held\n"
                                          "mem._exchange_read_trigger = lambda: None\nmem.fetch_recovery_records()"),
                         {"status": "busy"})

    def test_another_devices_record_dated_ahead_does_not_win(self):
        doc, digest = self.generation()
        pointer = f"host-a/default/{doc['generation']}"
        day = rec._iso(rec._now() + dt.timedelta(days=1))
        env_a, env_b = self.with_store(self.host, "a"), self.with_store(self.host_b, "b")
        rec.publish_record_for({**doc, "captured_at": day}, digest, pointer, env_a)   # its clock is a day ahead
        self.sync("a")
        now = rec._iso(rec._now())                                                   # another store, the same source
        rec.publish_record_for({**doc, "captured_at": now}, digest, pointer, env_b)
        self.sync("b", "a")
        for env in (env_a, env_b):
            self.assertEqual(rec.discover(env)["sources"][0]["captured_at"], now)
        later = rec._iso(rec._now())
        self.assertEqual(rec.publish_record_for({**doc, "captured_at": later}, digest, pointer, env_b)["status"],
                         "published")

    INLINE = """
import os, sys
os.environ.pop("DISPATCH_DEFAULTS_CONFIG", None)
from pathlib import Path
assert Path(os.environ["MEM_STORE"]).resolve().is_relative_to(Path(%(root)r))
sys.path.insert(0, %(memory)r)
import mem
folds = []
real_fold = mem._ingest_and_fold_snapshot
def fold(*args, **kwargs):
    folds.append(1)
    if %(broken)r:
        raise mem.sync_v2.SyncInvariantError("injected fold failure")
    return real_fold(*args, **kwargs)
mem._ingest_and_fold_snapshot = fold
"""

    PUT = """
mem.put_recovery_record(%r, "boot-a")
mem._exchange_after_command()
print(__import__("json").dumps({"folds": len(folds)}))
"""

    def inline(self, name, script, *, broken=False, **extra):
        """``script`` after importing this store's memory tool, its exchange running in the same process."""
        env = self.mem_env(name, remote=True)
        env.update({"MEM_EXCHANGE_AUTO": "inline", **extra})
        head = self.INLINE % {"root": str(self.root), "memory": str(MEM.parent), "broken": broken}
        done = subprocess.run([sys.executable, "-c", head + script], cwd=self.project, env=env, text=True,
                              capture_output=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        return json.loads(done.stdout.splitlines()[-1])

    def test_it_travels_while_the_operation_exchange_fails_and_alone_folds_nothing(self):
        self.without_opencode()
        env = self.with_store(self.host, "a")
        snap = rec.snapshot(backup_root=str(self.backup), env=env)
        doc, digest = rec.verify_bundle(Path(snap["backup_path"]), full=True)
        body = rec.build_record(doc, digest, f"host-a/default/{doc['generation']}").decode()
        self.mem("a", "add", "durable", "lesson", "an ordinary record the failing store keeps waiting",
                 "--headline", "waiting record")
        result = self.inline("a", broken=True, script=f"""
mem._schedule_exchange("write")
full = len(folds)
folds.clear()
mem.put_recovery_record({body!r}, "boot-a")
mem._exchange_after_command()
print(__import__("json").dumps({{"full": full, "alone": len(folds)}}))
""")
        self.assertEqual(result, {"full": 1, "alone": 0})
        ref = self.git(self.remote, "for-each-ref", "--format=%(refname)", self.REF).strip()
        self.assertIn(doc["generation"], self.git(self.remote, "show", f"{ref}:recovery.json"))
        received = self.inline("b", broken=True, script="""
import io, contextlib
out = io.StringIO()
with contextlib.redirect_stdout(out):
    code = mem.sync(json_output=True)
status = json.loads(out.getvalue().splitlines()[-1]) if (json := __import__("json")) else None
print(json.dumps({"code": code, "folds": len(folds), "recovery": status["phases"]["remote-recovery"],
                  "fold": status["phases"]["remote-fold"]}))
""")
        self.assertEqual(received, {"code": 2, "folds": 1, "recovery": "ok", "fold": "failed"})
        self.assertEqual(self.listed()["generation"], doc["generation"])
        # A memory write that lands while the file goes alone still gets its full pass from the same worker.
        later = rec.build_record({**doc, "captured_at": "2099-01-01T00:00:00.000000Z"}, digest,
                                 f"host-a/default/{doc['generation']}").decode()
        during = self.inline("a", broken=True, script=f"""
alone = mem._exchange_run_recovery
def write_meanwhile():
    with mem._exchange_schedule_lock() as held:
        state = mem._exchange_state_load()
        state.update(dirty_gen=state["dirty_gen"] + 1, full_wanted=True)
        mem._exchange_state_save(state)
    return alone()
mem._exchange_run_recovery = write_meanwhile
mem.put_recovery_record({later!r}, "boot-a")
mem._exchange_after_command()
print(__import__("json").dumps({{"folds": len(folds)}}))
""")
        self.assertEqual(during, {"folds": 1})


class ScheduledUnitTests(ExchangeFixture):
    """The scheduled tick runs as a systemd ``Type=oneshot`` unit: when its main process ends, systemd stops everything
    left in the unit's control group, a process in a session of its own included. The record must reach the remote anyway."""

    # Stands in for the user manager: notes the process it moves to a control group of its own, then runs it.
    FAKE_SYSTEMD_RUN = """#!/bin/sh
echo "$$ $*" >> "%(log)s"
[ -e "%(down)s" ] && exit 1
while [ "$1" != -- ]; do shift; done
shift
exec "$@"
"""

    def setUp(self):
        super().setUp()
        self.scopes, self.no_manager = self.root / "scopes.log", self.root / "no-user-manager"
        self.script(self.host["base"] / "bin" / "systemd-run",
                    self.FAKE_SYSTEMD_RUN % {"log": self.scopes, "down": self.no_manager})
        self.addCleanup(lambda: self.kill(self.processes()))

    def unit_env(self, **extra):
        env = self.with_store(self.host, "a", remote=True)
        env.update({"MEM_EXCHANGE_AUTO": "on", "MEM_EXCHANGE_WINDOW_SECONDS": "1", **extra})
        return env

    def scope_starts(self):
        return self.scopes.read_text().splitlines() if self.scopes.exists() else []

    def processes(self):
        """Live processes working on this test's stores."""
        needle, found = f"MEM_STORE={self.root}/".encode(), []
        for entry in Path("/proc").iterdir():
            if entry.name.isdigit() and int(entry.name) != os.getpid():
                try:
                    if needle in (entry / "environ").read_bytes():
                        found.append(int(entry.name))
                except OSError:
                    continue
        return found

    @staticmethod
    def kill(pids):
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def run_unit(self, env, control_group=True):
        """The tick as its unit runs it; ``control_group=False`` is a scheduler that leaves other sessions alone."""
        done = subprocess.run([str(HARNESS), "session", "recovery", "snapshot", "--backup-root", str(self.backup),
                               "--publish-record", "--cadence", "--json"], env=env, text=True, capture_output=True,
                              timeout=180, stdin=subprocess.DEVNULL)
        if control_group:
            moved = {int(line.split()[0]) for line in self.scope_starts()}
            for pid in self.processes():
                try:
                    if os.getsid(pid) not in moved:
                        self.kill([pid])
                except ProcessLookupError:
                    continue
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return json.loads(done.stdout)

    def remote_status(self):
        env = self.with_store(self.host, "a", remote=True)             # MEM_EXCHANGE_AUTO=0: looking starts nothing
        return rec.check_latest(backup_root=str(self.backup), env=env)["remote"]["status"]

    def wait_idle(self, seconds=90):
        deadline = time.monotonic() + seconds
        while self.processes() and time.monotonic() < deadline:
            time.sleep(0.2)
        self.assertEqual(self.processes(), [], "an exchange worker did not finish")

    def settle(self):
        """One saved layout, last changed long enough ago not to be a burst."""
        self.state["workspaces"][1]["tabs"][0]["panes"]["1"].pop("agent_session")      # OpenCode has no cheap change marker
        self.install_state(self.host, self.state)
        long_ago = time.time() - 600
        os.utime(self.source_dir(self.host) / "session.json", (long_ago, long_ago))

    def test_a_record_reaches_the_remote_although_its_unit_ends_at_once(self):
        self.settle()
        result = self.run_unit(self.unit_env())
        self.assertEqual(result["record"]["status"], "published")
        self.wait_idle()
        self.assertEqual(self.remote_status(), "confirmed")
        self.sync("b")
        env_b = self.with_store(self.host_b, "b")
        self.assertEqual([s["source"] for s in rec.discover(env_b)["sources"]], ["host-a/default"])
        self.assertEqual(len(self.scope_starts()), 1)
        self.assertIn("--user --scope ", self.scope_starts()[0])
        # The private directories the memory command runs in are no project to look after.
        state = json.loads((self.root / "store-a" / ".exchange-state.json").read_text())
        self.assertEqual((state.get("repair_intents", {}), state.get("repair_gen", 0)), ({}, 0))

    def test_a_tick_with_nothing_new_uploads_the_record_left_waiting(self):
        self.settle()
        self.run_unit(self.unit_env(MEM_EXCHANGE_AUTO="0"))
        self.assertEqual((self.remote_status(), self.scope_starts()), ("pending", []))
        idle = self.run_unit(self.unit_env())
        self.assertEqual((idle["status"], idle["record"]), ("unchanged", None))
        self.wait_idle()
        self.assertEqual(self.remote_status(), "confirmed")
        # Nothing waits any more: the next tick starts no exchange.
        self.assertEqual(self.run_unit(self.unit_env(MEM_SYNC_READ_INTERVAL_SECONDS="0"))["status"], "unchanged")
        self.assertEqual(len(self.scope_starts()), 1)

    def test_an_unreachable_remote_never_holds_or_fails_the_tick(self):
        import socket
        self.settle()
        silent = socket.create_server(("127.0.0.1", 0))                 # accepts a connection and never answers
        self.addCleanup(silent.close)
        url = f"http://127.0.0.1:{silent.getsockname()[1]}/memory.git"
        done = self.run_unit(self.unit_env(MEM_SYNC_REMOTE_URL=url, MEM_EXCHANGE_WINDOW_SECONDS="0"))
        self.assertTrue(self.processes(), "the exchange should still be waiting for the remote when the tick has ended")
        self.assertEqual((done["exit"], done["record"]["status"], done["record"]["remote"]["status"]), (0, "published", "pending"))
        self.assertEqual(len(self.gens()), 1)
        rec.verify_bundle(self.gens()[0], full=True)

    def test_without_a_user_manager_the_exchange_still_starts_in_its_own_session(self):
        self.settle()
        self.no_manager.touch()
        self.assertEqual(self.run_unit(self.unit_env(), control_group=False)["record"]["status"], "published")
        self.wait_idle()
        self.assertEqual(self.remote_status(), "confirmed")

    def test_a_real_oneshot_unit_uploads_its_record(self):
        """The same tick under the installed user manager; opt in with HEARTING_REQUIRE_NATIVE_RECOVERY=1."""
        if os.environ.get("HEARTING_REQUIRE_NATIVE_RECOVERY") != "1":
            self.skipTest("set HEARTING_REQUIRE_NATIVE_RECOVERY=1 to run a transient unit under the user manager")
        runtime = f"/run/user/{os.getuid()}"
        manager = {"XDG_RUNTIME_DIR": runtime, "DBUS_SESSION_BUS_ADDRESS": f"unix:path={runtime}/bus"}
        self.settle()
        # destructive-ok: reason=let the installed systemd-run answer in place of the stand-in; boundary=the one stand-in script this test's own setUp wrote below its private root
        (self.host["base"] / "bin" / "systemd-run").unlink()
        env = {**self.unit_env(), **manager}
        done = subprocess.run(["systemd-run", "--user", "--wait", "--pipe", "--quiet", "--collect", "--property=Type=oneshot",
                               "--property=TimeoutStartSec=120", *(f"--setenv={k}={v}" for k, v in env.items()),
                               str(HARNESS), "session", "recovery", "snapshot", "--backup-root", str(self.backup),
                               "--publish-record", "--cadence", "--json"], env={"PATH": "/usr/bin:/bin", **manager}, text=True,
                              capture_output=True, timeout=180, stdin=subprocess.DEVNULL)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["record"]["remote"]["status"], "pending")
        self.wait_idle()
        self.assertEqual(self.remote_status(), "confirmed")


class NativeRecoveryTests(Fixture):
    """Installed Herdr in a disposable XDG root; opt in with HEARTING_REQUIRE_NATIVE_RECOVERY=1."""

    @classmethod
    def setUpClass(cls):
        if os.environ.get("HEARTING_REQUIRE_NATIVE_RECOVERY") != "1":
            raise unittest.SkipTest("set HEARTING_REQUIRE_NATIVE_RECOVERY=1 to run against the installed Herdr")
        if not shutil.which("herdr"):
            raise unittest.SkipTest("herdr is not installed on this host")

    def setUp(self):
        super().setUp()
        self.real_path = os.environ.get("HEARTING_TEST_HOST_PATH") or os.defpath
        real = shutil.which("herdr")
        self.herdr_bin = real

    def attach(self, into, *args, check=True, timeout=30):
        env = {"PATH": f"{self.host['base'] / 'bin2'}:{Path(self.herdr_bin).parent}:/usr/bin:/bin", "HOME": str(self.host["base"] / "home"),
               "HEARTING_SENTINEL": str(self.sentinel), "XDG_RUNTIME_DIR": str(self.host["base"] / "run")}
        return subprocess.run([str(into / "attach.sh"), *args], env=env, text=True, capture_output=True, timeout=timeout,
                              stdin=subprocess.DEVNULL, check=check)

    def start_server(self, into):
        env = {"PATH": f"{self.host['base'] / 'bin2'}:{Path(self.herdr_bin).parent}:/usr/bin:/bin", "HOME": str(self.host["base"] / "home"),
               "HEARTING_SENTINEL": str(self.sentinel), "XDG_RUNTIME_DIR": str(self.host["base"] / "run")}
        proc = subprocess.Popen([str(into / "attach.sh"), "server"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                stdin=subprocess.DEVNULL, start_new_session=True)
        sock = into / "xdg-config" / "herdr" / "herdr.sock"
        for _ in range(100):
            if sock.exists():
                time.sleep(0.5)
                break
            time.sleep(0.1)
        self.addCleanup(self.stop_server, into, proc)
        return proc

    def stop_server(self, into, proc):
        with_stop = None
        try:
            with_stop = self.attach(into, "server", "stop", check=False, timeout=15)
        except Exception:  # noqa: BLE001 - teardown only touches this fixture's own endpoint
            pass
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=10)
        return with_stop

    def make_bin2(self):
        bin2 = self.host["base"] / "bin2"
        bin2.mkdir(exist_ok=True)
        for tool in ("claude", "codex"):
            self.script(bin2 / tool, FAKE_AGENT % {"name": tool, "ver": "9.9.9"})
        self.script(bin2 / "opencode", FAKE_OPENCODE)

    def test_isolated_herdr_loads_layout_and_native_refs_without_touching_live_state(self):
        self.install_conversations(self.host)
        self.make_bin2()
        snap = self.snapshot()
        other = self.make_host("b")
        into = other["base"] / "restored"
        live = self.source_dir(self.host)
        live_before = tree_state(live)
        self.cli(other, "restore", "--bundle", snap["backup_path"], "--into", str(into), "--apply", expect=0)
        self.start_server(into)
        workspaces = json.loads(self.attach(into, "workspace", "list").stdout)["result"]["workspaces"]
        self.assertEqual(sorted(w["workspace_id"] for w in workspaces), ["w-alpha", "w-beta"])
        self.assertEqual(sorted(w["pane_count"] for w in workspaces), [3, 3])
        panes = json.loads(self.attach(into, "pane", "list").stdout)["result"]["panes"]
        refs = {p["agent_session"]["value"] for p in panes if "agent_session" in p}
        self.assertEqual(refs, {CLAUDE_ID, CODEX_ID, OPENCODE_ID, LOST_ID})              # mapping survives the real server
        self.assertEqual(self.launches(), [])                                            # auto-resume is off: nothing launched
        self.assertEqual(tree_state(live), live_before)

    def test_verified_restart_launches_only_exact_eligible_ids(self):
        self.install_conversations(self.host)
        self.make_bin2()
        snap = self.snapshot()
        other = self.make_host("b")
        for tool in ("claude", "codex"):
            self.script(other["base"] / "bin" / tool, FAKE_AGENT % {"name": tool, "ver": "9.9.9"})
        into = other["base"] / "restored"
        done = self.cli(other, "restore", "--bundle", snap["backup_path"], "--into", str(into), "--apply",
                        "--enable-native-resume", "--source-fenced", expect=0)
        self.assertEqual({i["status"] for i in done["installed"]}, {"installed", "imported"})
        # The fake launchers sit first on PATH; Herdr (native resume on) must start them with the exact IDs only.
        bin2 = self.host["base"] / "bin2"
        for tool in ("claude", "codex"):
            self.script(bin2 / tool, FAKE_AGENT % {"name": tool, "ver": "9.9.9"})
        self.start_server(into)
        time.sleep(2)
        launched = " ".join(self.launches())
        self.assertNotIn(LOST_ID, launched)                      # no payload, no reference, no launch
        self.assertEqual(len(self.launches()), 3)
        for expected in (f"claude --resume {CLAUDE_ID}", f"codex resume {CODEX_ID}", f"opencode --session {OPENCODE_ID}"):
            self.assertIn(expected, launched)


if __name__ == "__main__":
    unittest.main()
