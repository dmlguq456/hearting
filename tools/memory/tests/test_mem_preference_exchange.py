#!/usr/bin/env python3
"""A keyed preference stays one record across two stores that exchange through a remote.

Each store runs the real ``mem tidy-apply`` on its own synthetic input and ``mem sync`` against
one local bare repository. The rule's key gives the same ID on both stores, the later words said
win wherever they are stored, an older batch replayed on either store changes nothing, and two
stores that change the same rule before they exchange keep both variants (D-63) without a second
record; session tidy then leaves it to an explicit ``mem resolve``.
"""

from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest

from helpers import MEMORY_DIR, git, init_bare, load_module


MEM = MEMORY_DIR / "mem.py"
REF = "refs/heads/memory-v2"
FIRST, LAST, OTHER = ("Put the date in the first column of every table.",
                      "Put the date in the last column of every table.",
                      "Put the date in a caption under every table.")
SAID_FIRST, SAID_LAST, SAID_OTHER = "앞으로 표의 첫 열에는 날짜를", "아니, 표의 마지막 열에 날짜를", "날짜는 표 아래 설명에"
T0, T1, T2, T3, T4 = (f"2026-12-0{day}T09:00:00.000Z" for day in range(1, 6))


class PreferenceExchangeTest(unittest.TestCase):

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory(prefix="mem-pref-x-")
        self.addCleanup(self.tempdir.cleanup)
        self.root = Path(self.tempdir.name)
        self.project = self.root / "project"
        self.project.mkdir()
        git(self.project, "init")
        git(self.project, "remote", "add", "origin", "https://example.invalid/team/project.git")
        self.remote = init_bare(self.root / "remote.git")
        (self.root / "runtime-projects").mkdir()
        (self.root / "work").mkdir()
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

    # -- fixture ------------------------------------------------------------

    def env(self, name, remote=False):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("MEM_", "AGENT_", "CODEX_", "OPENCODE_", "CLAUDE", "FLEET_"))}
        config = self.root / "config"
        (config / "hearting").mkdir(parents=True, exist_ok=True)
        (config / "hearting" / "memory-sync.json").write_text('{"enabled": false}\n')
        (self.root / "home").mkdir(exist_ok=True)
        gitconfig = self.root / "gitconfig"
        gitconfig.write_text("[user]\n\tname = pref tests\n\temail = pref-tests@example.invalid\n")
        env.update({"AGENT_HOME": str(self.root / "agent-home"), "GIT_CONFIG_GLOBAL": str(gitconfig),
                    "HOME": str(self.root / "home"), "MEM_DUMP_COMMIT": "0", "MEM_EXCHANGE_AUTO": "0",
                    "MEM_PROJECTS": str(self.root / "runtime-projects"),
                    "MEM_STORE": str(self.root / f"store-{name}"), "XDG_CONFIG_HOME": str(config),
                    "XDG_STATE_HOME": str(self.root / f"state-{name}"), "TMPDIR": "/tmp"})
        if remote:
            env.update({"MEM_SYNC_DIR": str(self.root / f"exchange-{name}.git"), "MEM_SYNC_REF": REF,
                        "MEM_SYNC_REMOTE": "1", "MEM_SYNC_REMOTE_URL": str(self.remote)})
        return env

    def mem(self, name, *args, ok=True, remote=False):
        done = subprocess.run([sys.executable, str(MEM), *args], cwd=self.project, env=self.env(name, remote),
                              text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
        if ok:
            self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        return done

    def sync(self, *names):
        for name in names:
            done = self.mem(name, "sync", "--json", remote=True, ok=False)
            self.assertIn(done.returncode, (0, 1), done.stderr + done.stdout)  # 1: a conflict is kept, not an error

    def tidy(self, name, batch, body, quote, when, sid="sess-1"):
        line = f"[user] {quote}"
        action = {"kind": "add", "type": "preference", "tier": "durable", "body": body, "origin": "direct",
                  "evidence": {"session": sid, "quote": quote}, "source_key": "table-date"}
        (self.root / "work" / f"{batch}.json").write_text(json.dumps(
            {"schema_version": 1, "batch_id": batch, "actions": [action]}, ensure_ascii=False))
        (self.root / "work" / f"{batch}-input.json").write_text(json.dumps(
            {"schema_version": 1, "sessions": [{"harness": "claude", "sid": sid, "text": line, "said": [[0, when]]}],
             "user_choices": []}, ensure_ascii=False))
        self.mem(name, "tidy-apply", str(self.root / "work" / f"{batch}.json"), "--input",
                 str(self.root / "work" / f"{batch}-input.json"), "--cwd", str(self.project), ok=False)
        return json.loads((self.root / f"state-{name}" / "hearting" / "session-tidy" / "runs" / batch / "result.json")
                          .read_text())

    def rules(self, name):
        """Every preference row of the key: ``{id: (status, body)}``."""
        with sqlite3.connect(self.root / f"store-{name}" / "memory.db") as con:
            return {rid: (status, body) for rid, status, body in con.execute(
                "SELECT id, status, body FROM records WHERE type='preference' AND id LIKE 'preference_%table-date%'")}

    def conflicts(self, name):
        return json.loads(self.mem(name, "conflicts", "--json").stdout)["conflicts"]

    # -- cases --------------------------------------------------------------

    def test_the_later_words_stay_after_both_stores_exchange(self):
        (rid,) = self.tidy("a", "a1", FIRST, SAID_FIRST, T1)["added"]
        self.sync("a", "b")
        self.assertEqual(self.rules("b"), {rid: ("active", FIRST)})
        self.assertEqual(self.tidy("b", "b1", LAST, SAID_LAST, T2)["preference_updated"], [rid])
        stale = self.tidy("a", "a0", OTHER, SAID_OTHER, T0)        # an older batch replayed on the other store
        self.assertEqual(stale["skipped"][0]["reason"], "preference-stale")
        self.sync("b", "a", "b")
        for name in ("a", "b"):
            self.assertEqual(self.rules(name), {rid: ("active", LAST)}, name)
            self.assertEqual(self.conflicts(name), [], name)
        # The first store's own batch run again, after the exchange, still changes nothing.
        again = self.tidy("a", "a1-again", FIRST, SAID_FIRST, T1)
        self.assertEqual(again["skipped"][0]["reason"], "preference-stale")
        self.sync("a", "b")
        self.assertEqual(self.rules("a"), self.rules("b"))
        self.assertEqual(self.rules("b"), {rid: ("active", LAST)})

    def test_two_stores_that_change_one_rule_before_exchanging_keep_one_record(self):
        (rid,) = self.tidy("a", "a1", FIRST, SAID_FIRST, T1)["added"]
        self.sync("a", "b")
        self.assertEqual(self.tidy("a", "a2", OTHER, SAID_OTHER, T2)["preference_updated"], [rid])
        self.assertEqual(self.tidy("b", "b2", LAST, SAID_LAST, T3)["preference_updated"], [rid])
        self.sync("a", "b", "a")
        for name in ("a", "b"):
            (conflict,) = self.conflicts(name)
            self.assertEqual((conflict["record_id"], conflict["variants"]), (rid, 2), name)
            shown = self.mem(name, "show-conflict", rid).stdout
            self.assertIn(LAST, shown)                                # the later words are kept, not dropped
            self.assertIn("preference-said:" + T3, shown)            # with the time that orders them
            self.assertEqual(set(self.rules(name)) - {rid}, set(), name)  # never a second record of the key
        blocked = self.tidy("a", "a3", FIRST, SAID_FIRST, T4)
        self.assertEqual(blocked["skipped"][0]["reason"], "preference-conflict")
        self.assertEqual(set(self.rules("a")) - {rid}, set())
        # The person settles it with the later words; tidy then orders writes again.
        shown = json.loads(self.mem("a", "show-conflict", rid, "--json").stdout)
        heads = sorted(item["op_id"] for item in shown["variants"])
        self.mem("a", "resolve", rid, LAST, "--parents", *heads)
        self.sync("a", "b")
        for name in ("a", "b"):
            self.assertEqual((self.rules(name), self.conflicts(name)), ({rid: ("active", LAST)}, []), name)


if __name__ == "__main__":
    unittest.main()
