#!/usr/bin/env python3
"""An obligation record knows the session that wrote it, and the steward check reads that.

Real ``mem add`` / ``mem note`` under each harness's own session variable writes into a
throwaway store, and ``steward_check._open_work`` reads it through the real Fleet work
source. Only the session registry, liveness and handover lineage are stubbed.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import json
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "utilities"))
sys.path.insert(0, str(ROOT / "tools"))

import steward_check as SC  # noqa: E402
from harness_capabilities import session_env  # noqa: E402
sys.path.insert(0, str(ROOT / "tools" / "memory" / "tests"))
from helpers import init_bare, load_module  # noqa: E402

MEM = ROOT / "tools" / "memory" / "mem.py"
HARNESSES = ("claude", "codex", "opencode")
STEWARD = "steward-session-0001"
OTHER = "other-session-0002"
EARLIER = "earlier-session-0003"


class ObligationMakerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="obligation-maker-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.project = self.root / "proj"
        self.project.mkdir()
        (self.root / "home").mkdir()
        for command in (["init", "-q"], ["remote", "add", "origin", "https://example.com/o/proj.git"]):
            subprocess.run(["git", "-C", str(self.project), *command], check=True)
        patcher = mock.patch.dict(os.environ, {
            "MEM_STORE": str(self.root / "store"), "XDG_STATE_HOME": str(self.root / "state"),
            "HOME": str(self.root / "home"), "MEM_EXCHANGE_AUTO": "0"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.liveness = {STEWARD: "live", OTHER: "live", EARLIER: "ended"}
        self.successors = {}
        self.known = [(harness, STEWARD) for harness in HARNESSES]

    # -- fixture ------------------------------------------------------------

    def env(self, harness, session):
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("AGENT_", "CODEX_", "OPENCODE_", "CLAUDE", "FLEET_"))}
        if session:
            env.update({"AGENT_DISPATCH_CALLER_HARNESS": harness, session_env()[harness][0]: session})
        env["CODEX_HOME"] = str(self.root / "home" / "codex")
        return env

    def mem(self, harness, session, *args, command=()):
        done = subprocess.run([sys.executable, *(command or (str(MEM),)), *args], cwd=self.project,
                              env=self.env(harness, session), text=True, capture_output=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done

    def add(self, harness, session, headline, *extra, rtype="unresolved-obligation"):
        self.mem(harness, session, "add", "durable", rtype, f"{headline} is still owed to the user.",
                 "--scope", "project", "--headline", headline, *extra)

    def entities(self, headline):
        with sqlite3.connect(self.root / "store" / "memory.db") as con:
            rows = con.execute("SELECT entities FROM records WHERE headline=? AND status='active'",
                               (headline,)).fetchall()
        self.assertEqual(len(rows), 1, headline)
        return json.loads(rows[0][0] or "[]")

    def work(self, harness):
        """The steward check's open work for ``STEWARD`` of ``harness``, newest first."""
        rows = [SimpleNamespace(harness=h, session_id=s, cwd=str(self.project)) for h, s in self.known]
        collector = SimpleNamespace(
            _registry_sessions=lambda: rows,
            _session_keys=lambda row: [(row.harness, row.session_id)],
            _repository_key=lambda cwd: str(self.project / ".git") if cwd == str(self.project) else None)
        with mock.patch.object(SC, "_collector", return_value=collector), \
                mock.patch("dispatch_seat_handover.session_successor",
                           side_effect=lambda sid, **_: self.successors.get(sid, ("", ""))), \
                mock.patch("peer_request._index_load", return_value={}), \
                mock.patch.object(SC, "_session_liveness",
                                  side_effect=lambda h, s, agents=None, observation=None:
                                  self.liveness.get(s, "unknown")):
            return sorted(SC._open_work(harness, STEWARD)[0])

    # -- cases --------------------------------------------------------------

    def test_another_windows_record_is_not_offered_and_mine_is(self):
        # The other window wrote no session number of its own: the tool left it.
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                self.add(harness, OTHER, f"other window {harness}")
                self.add(harness, STEWARD, f"my window {harness}")
                self.assertEqual(self.entities(f"other window {harness}")[0],
                                 f"maker-session:{harness}:{OTHER}")
                self.assertEqual([item for item in self.work(harness) if harness in item],
                                 [f"my window {harness}"])

    def test_note_and_obligation_type_are_stamped_and_other_types_are_not(self):
        self.mem("claude", OTHER, "note", "A promise the other window made to the user.",
                 "--type", "obligation")
        self.add("claude", OTHER, "a decision", rtype="decision")
        self.assertEqual(self.work("claude"), [])
        self.assertFalse([item for item in self.entities("a decision") if item.startswith("maker-session:")])

    def test_work_taken_over_from_an_earlier_window_is_offered(self):
        self.add("claude", EARLIER, "from before clear")
        self.successors[EARLIER] = (STEWARD, "claude")
        self.assertEqual(self.work("claude"), ["from before clear"])
        self.successors[EARLIER] = (OTHER, "claude")
        self.assertEqual(self.work("claude"), [])

    def test_an_ended_writer_without_successor_stays_visible(self):
        self.add("codex", EARLIER, "left behind")
        self.assertEqual(self.work("claude"), ["left behind"])
        # Neither live nor proven ended: a window this machine knows stays hidden, one it
        # does not know (a record from another device) is shown as before.
        self.liveness[EARLIER] = "unknown"
        self.assertEqual(self.work("claude"), ["left behind"])
        self.known.append(("codex", EARLIER))
        self.assertEqual(self.work("claude"), [])

    def test_no_session_number_writes_and_offers_as_before(self):
        self.add("claude", "", "written by no session")
        self.assertFalse([item for item in self.entities("written by no session")
                          if item.startswith("maker-session:")])
        self.assertEqual(self.work("claude"), ["written by no session"])

    def test_replacing_a_record_keeps_the_first_writer(self):
        key = ("--source", "promise-1")
        self.add("claude", OTHER, "first wording", *key)
        self.add("claude", STEWARD, "second wording", *key, "--entity", "tools/memory/mem.py")
        entities = self.entities("second wording")
        self.assertEqual([item for item in entities if item.startswith("maker-session:")],
                         [f"maker-session:claude:{OTHER}"])
        self.assertIn("tools/memory/mem.py", entities)
        self.assertEqual(self.work("claude"), [])

    def test_the_number_travels_to_another_device_through_the_exchange(self):
        remote = init_bare(self.root / "remote.git")
        (self.root / "config" / "hearting").mkdir(parents=True)
        (self.root / "config" / "hearting" / "memory-sync.json").write_text('{"enabled": false}\n')
        (self.root / "gitconfig").write_text("[user]\n\tname = t\n\temail = t@example.invalid\n")

        def device(name):
            return mock.patch.dict(os.environ, {
                "MEM_STORE": str(self.root / f"store-{name}"), "XDG_STATE_HOME": str(self.root / f"state-{name}"),
                "XDG_CONFIG_HOME": str(self.root / "config"), "GIT_CONFIG_GLOBAL": str(self.root / "gitconfig"),
                "AGENT_HOME": str(self.root / "agent-home"), "MEM_DUMP_COMMIT": "0",
                "MEM_PROJECTS": str(self.root / "runtime-projects"),
                "MEM_SYNC_DIR": str(self.root / f"exchange-{name}.git"), "MEM_SYNC_REF": "refs/heads/memory-v2",
                "MEM_SYNC_REMOTE": "1", "MEM_SYNC_REMOTE_URL": str(remote)})

        sync_v2 = load_module("sync_v2")
        for name in ("a", "b"):
            with device(name):
                self.mem("claude", STEWARD, "index", "--rebuild")
                con = sqlite3.connect(self.root / f"store-{name}" / "memory.db")
                try:
                    con.execute("BEGIN IMMEDIATE")
                    sync_v2.initialize_fresh_v2_epoch(con, "test-epoch", proof="empty-store-proof")
                    sync_v2.activate_v2_only_fence(con, "test-epoch", fence_proof="test-suite-v2-only-writer-proof",
                                                   operator_authorized=True)
                    con.commit()
                finally:
                    con.close()
        with device("a"):
            self.add("opencode", OTHER, "carried over")
            self.mem("claude", STEWARD, "sync", "--json")
        with device("b"):
            self.mem("claude", STEWARD, "sync", "--json")
            with sqlite3.connect(self.root / "store-b" / "memory.db") as con:
                stored = json.loads(con.execute("SELECT entities FROM records WHERE headline='carried over'")
                                    .fetchone()[0])
        self.assertIn(f"maker-session:opencode:{OTHER}", stored)

    def tidy(self, batch, actions, seat, sessions, caller=STEWARD, command=()):
        """One ``mem tidy-apply`` as the detached runner calls it: no session variable of its own."""
        (self.root / f"{batch}.json").write_text(json.dumps(
            {"schema_version": 1, "batch_id": batch, "actions": actions}))
        (self.root / f"{batch}-input.json").write_text(json.dumps(
            {"schema_version": 1, "seat": {"kind": seat, "key": "k"}, "user_choices": [],
             "caller": {"harness": "codex", "sid": caller},
             "sessions": [{"harness": "codex", "sid": sid, "text": "[user] hello"} for sid in sessions]}))
        args = ("tidy-apply", str(self.root / f"{batch}.json"), "--input",
                str(self.root / f"{batch}-input.json"), "--cwd", str(self.project))
        self.mem("codex", "", *args, command=command)

    def writers(self, headline):
        return [item for item in self.entities(headline) if item.startswith("maker-session:")]

    def promise(self, headline, **extra):
        return {"kind": "add", "type": "unresolved-obligation", "tier": "durable",
                "body": f"{headline} is still owed to the user.", "headline": headline, **extra}

    def test_a_tidy_writes_the_tidied_window(self):
        mine = f"maker-session:codex:{STEWARD}"
        # One window's own seat: whatever part of it was read, the tidied window is the writer.
        self.tidy("b-pane", [self.promise("from a pane")], "pane", [EARLIER, STEWARD])
        self.assertEqual(self.writers("from a pane"), [mine])
        # A seat windows share: only one read window is certain.
        self.tidy("b-one", [self.promise("from one window")], "project", [OTHER])
        self.assertEqual(self.writers("from one window"), [f"maker-session:codex:{OTHER}"])
        self.tidy("b-two", [self.promise("from two windows")], "project", [OTHER, STEWARD])
        self.assertEqual(self.writers("from two windows"), [])
        self.assertEqual(self.work("codex"), ["from a pane", "from two windows"])

    def test_a_tidy_replacement_keeps_the_writer_it_replaces(self):
        self.add("claude", OTHER, "old wording")
        with sqlite3.connect(self.root / "store" / "memory.db") as con:
            old = con.execute("SELECT id FROM records WHERE headline='old wording'").fetchone()[0]
        self.tidy("b-replace", [{"kind": "supersede", "old_id": old, "headline": "new wording",
                                 "body": "new wording is still owed to the user."}], "pane", [STEWARD])
        self.assertEqual(self.writers("new wording"), [f"maker-session:claude:{OTHER}"])
        self.assertEqual(self.work("claude"), [])

    def test_a_tidy_replacement_of_an_unnamed_record_names_nobody(self):
        # An older record names no writer: the window that tidied it is not the one that owes it.
        self.add("codex", "", "old unnamed")
        with sqlite3.connect(self.root / "store" / "memory.db") as con:
            old = con.execute("SELECT id FROM records WHERE headline='old unnamed'").fetchone()[0]
        self.tidy("b-unnamed", [{"kind": "supersede", "old_id": old, "headline": "rewritten unnamed",
                                 "body": "rewritten unnamed is still owed to the user."}], "pane", [STEWARD],
                  caller=OTHER)
        self.assertEqual(self.writers("rewritten unnamed"), [])
        self.assertEqual(self.work("codex"), ["rewritten unnamed"])

    def test_a_tidy_still_writes_when_the_identity_module_fails(self):
        breaks = {"missing": "sys.modules['session_identity'] = None\n",
                  "raising": "import session_identity\n"
                             "def boom(*_args): raise RuntimeError('declarations unreadable')\n"
                             "session_identity.maker_entity = boom\n"}
        for name, patch in breaks.items():
            with self.subTest(name):
                driver = (f"import sys\nsys.path[:0] = [{str(MEM.parent)!r}, {str(ROOT / 'utilities')!r}]\n"
                          f"{patch}import mem\nsys.argv = ['mem', *sys.argv[1:]]\nmem.main()\n")
                self.tidy(f"b-{name}", [self.promise(f"written while {name}")], "pane", [STEWARD],
                          command=("-c", driver))
                self.assertEqual(self.writers(f"written while {name}"), [])

    def test_the_session_number_is_not_searched_or_put_on_a_card(self):
        self.add("claude", OTHER, "searchable promise", "--entity", "tools/memory/mem.py")
        mem, structure = load_module("mem"), load_module("structure")
        con = sqlite3.connect(self.root / "store" / "memory.db")
        self.addCleanup(con.close)
        rid = con.execute("SELECT id FROM records WHERE headline='searchable promise'").fetchone()[0]
        for word in ("maker", "session", "claude", OTHER):
            with self.subTest(word=word):
                self.assertEqual(con.execute("SELECT id FROM records_capsule_fts WHERE records_capsule_fts MATCH ?",
                                             (f'"{word}"',)).fetchall(), [])
        card = structure.record_card(mem, con, rid, visible={rid}, hist_visible={rid})
        self.assertEqual(card["entities"], ["tools/memory/mem.py"])
        self.assertEqual(self.writers("searchable promise"), [f"maker-session:claude:{OTHER}"])

    def test_a_full_entity_list_takes_no_session_number(self):
        def flags(items):
            return [part for item in items for part in ("--entity", item)]

        room = [f"thing-{n}" for n in range(23)]
        self.add("claude", OTHER, "one place left", *flags(room))
        self.assertEqual(self.entities("one place left"), [f"maker-session:claude:{OTHER}", *room])
        full = [*room, "apid:artifact:last-item"]
        self.add("claude", OTHER, "no place left", *flags(full))
        self.assertEqual(self.entities("no place left"), full)

    def test_the_session_number_links_no_records_to_each_other(self):
        self.add("claude", OTHER, "one promise")
        self.add("claude", OTHER, "second promise")
        mem, structure = load_module("mem"), load_module("structure")
        with sqlite3.connect(self.root / "store" / "memory.db") as con:
            rows = con.execute("SELECT id, cwd_origin FROM records").fetchall()
            shared = structure.shared_items(mem, con, rows[0][1], {rid for rid, _ in rows})
        self.assertFalse([item for item in shared if item.startswith("maker-session:")], shared)


if __name__ == "__main__":
    unittest.main()
