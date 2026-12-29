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
T0, T1, T2, T3, T4, T5 = (f"2026-12-0{day}T09:00:00.000Z" for day in range(1, 7))


class PreferenceExchangeCase(unittest.TestCase):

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
            self.init_replica(name)

    def init_replica(self, name):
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

    def mem(self, name, *args, ok=True, remote=False, cwd=None):
        env = self.env(name, remote)
        if args[:3] == ("add", "durable", "preference"):
            sys.path.insert(0, str(MEMORY_DIR.parents[1] / "utilities"))
            from harness_capabilities import session_env
            env[session_env()["codex"][0]] = f"preference-author-{name}"
        done = subprocess.run([sys.executable, str(MEM), *args], cwd=cwd or self.project, env=env,
                              text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
        if ok:
            self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        return done

    def driver(self, name, code):
        """Run ``code`` with this store's ``mem`` module imported (the shape an older build left)."""
        script = f"import sys\nsys.path.insert(0, {str(MEMORY_DIR)!r})\nimport mem\n" + code
        done = subprocess.run([sys.executable, "-c", script], cwd=self.project, env=self.env(name),
                              text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()

    def merged(self, name, addresses, keep):
        """``(kept body, merged addresses in the graveyard, decision operations)`` on one store: the
        decision is one ``merge`` operation and the other addresses leave the record table."""
        with sqlite3.connect(self.root / f"store-{name}" / "memory.db") as con:
            live = dict(con.execute("SELECT id, body FROM records WHERE id IN (%s) AND status='active'"
                                    % ",".join("?" * len(addresses)), addresses))
            buried = sorted(r for (r,) in con.execute("SELECT DISTINCT record_id FROM sync_graveyard WHERE effective=1"))
            decisions = [json.loads(bytes(raw)) for (raw,) in con.execute("SELECT payload_bytes FROM sync_objects")]
        decisions = [d for d in decisions if d["provenance"].get("reason") == "explicit-split-key-resolution"]
        self.assertEqual(list(live), [keep], name)
        self.assertTrue(all(d["kind"] == "merge" for d in decisions), name)
        return live[keep], [r for r in buried if r in addresses], len(decisions)

    def delivery(self, name, rid):
        with sqlite3.connect(self.root / f"store-{name}" / "memory.db") as con:
            return con.execute("SELECT delivery_state FROM records WHERE id=?", (rid,)).fetchone()[0]

    def sync(self, *names):
        for name in names:
            done = self.mem(name, "sync", "--json", remote=True, ok=False)
            self.assertIn(done.returncode, (0, 1), done.stderr + done.stdout)  # 1: a conflict is kept, not an error

    def tidy(self, name, batch, body, quote, when, sid="sess-1", key="table-date", **more):
        line = f"[user] {quote}"
        action = {"kind": "add", "type": "preference", "tier": "durable", "body": body, "origin": "direct",
                  "evidence": {"session": sid, "quote": quote}, "source_key": key, **more}
        (self.root / "work" / f"{batch}.json").write_text(json.dumps(
            {"schema_version": 1, "batch_id": batch, "actions": [action]}, ensure_ascii=False))
        (self.root / "work" / f"{batch}-input.json").write_text(json.dumps(
            {"schema_version": 1, "sessions": [{"harness": "claude", "sid": sid, "text": line, "said": [[0, when]],
                                                  "own": [0]}],
             "common_rules": [{"id": more["old_id"]}] if "old_id" in more else [],
             "user_choices": []}, ensure_ascii=False))
        self.mem(name, "tidy-apply", str(self.root / "work" / f"{batch}.json"), "--input",
                 str(self.root / "work" / f"{batch}-input.json"), "--cwd", str(self.project), ok=False)
        return json.loads((self.root / f"state-{name}" / "hearting" / "session-tidy" / "runs" / batch / "result.json")
                          .read_text())

    def rules(self, name, like="table-date"):
        """Every preference row of the key: ``{id: (status, body)}``."""
        with sqlite3.connect(self.root / f"store-{name}" / "memory.db") as con:
            return {rid: (status, body) for rid, status, body in con.execute(
                "SELECT id, status, body FROM records WHERE type='preference' AND id LIKE ?", (f"preference_%{like}%",))}

    def row(self, name, rid):
        with sqlite3.connect(self.root / f"store-{name}" / "memory.db") as con:
            tags, links = con.execute("SELECT tags, links FROM records WHERE id=?", (rid,)).fetchone()
        return json.loads(tags), json.loads(links)

    def conflicts(self, name):
        return json.loads(self.mem(name, "conflicts", "--json").stdout)["conflicts"]

    def stored(self, name):
        """Everything a read must leave alone: rows, the operation log, the graveyard, the outbox."""
        with sqlite3.connect(self.root / f"store-{name}" / "memory.db") as con:
            return [con.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall()
                    for table in ("records", "sync_objects", "sync_graveyard", "sync_outbox", "sync_applied")]

    def split_address(self, name, key, body, rid, said=T4):
        """An older build's own address for the key, written on a store that has not met the others yet."""
        return self.driver(name, (
            "from pathlib import Path\n"
            "project = mem.project_key(Path.cwd(), seed=True)\n"
            f"source = mem.preference_source('project', project, [], {key!r})\n"
            f"print(mem.write_record('durable', 'project', 'preference', {body!r}, cwd_origin=project, "
            f"source=source, record_id={rid!r}, tags=['preference-origin:direct','preference-said:{said}'], "
            f"links=['evidence:{rid}'], quiet=True))"))

    def settle(self, name, keep, body):
        variants = json.loads(self.mem(name, "show-conflict", keep, "--json").stdout)["variants"]
        self.mem(name, "resolve", keep, body, "--parents", *[v["op_id"] for v in variants])


class PreferenceExchangeTest(PreferenceExchangeCase):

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
        for n in range(3):  # the first store's change becomes the provisional variant (a higher counter)
            self.mem("a", "add", "durable", "decision", f"Unrelated decision number {n} for the counter.",
                     "--scope", "project")
        self.assertEqual(self.tidy("a", "a2", OTHER, SAID_OTHER, T2)["preference_updated"], [rid])
        self.assertEqual(self.tidy("b", "b2", LAST, SAID_LAST, T4)["preference_updated"], [rid])
        self.sync("a", "b", "a")
        for name in ("a", "b"):
            (conflict,) = self.conflicts(name)
            self.assertEqual((conflict["record_id"], conflict["variants"]), (rid, 2), name)
            shown = self.mem(name, "show-conflict", rid).stdout
            self.assertIn(LAST, shown)                                # the later words are kept, not dropped
            self.assertIn("preference-said:" + T4, shown)            # with the time that orders them
            self.assertEqual(set(self.rules(name)) - {rid}, set(), name)  # never a second record of the key
        blocked = self.tidy("a", "a3", FIRST, SAID_FIRST, T5)
        self.assertEqual(blocked["skipped"][0]["reason"], "preference-conflict")
        self.assertEqual(set(self.rules("a")) - {rid}, set())
        # The person settles it with the later words: they keep their own time and grounds.
        shown = json.loads(self.mem("a", "show-conflict", rid, "--json").stdout)
        self.assertTrue(next(v for v in shown["variants"] if v["provisional"])["state"]["body"] == OTHER)
        heads = sorted(item["op_id"] for item in shown["variants"])
        self.mem("a", "resolve", rid, LAST, "--parents", *heads)
        self.sync("a", "b")
        for name in ("a", "b"):
            self.assertEqual((self.rules(name), self.conflicts(name)), ({rid: ("active", LAST)}, []), name)
            tags, links = self.row(name, rid)
            self.assertIn("preference-said:" + T4, tags)
            self.assertIn("tidy-batch:b2", links)
            self.assertNotIn("tidy-batch:a2", links)
        middle = self.tidy("b", "b3", OTHER, SAID_OTHER, T3)       # said between the two variants
        self.assertEqual(middle["skipped"][0]["reason"], "preference-stale")

    def test_undo_still_finds_its_own_state_after_an_exchange_reorders_it(self):
        (rid,) = self.tidy("a", "a1", FIRST, SAID_FIRST, T1, sid="z-old")["added"]
        self.sync("a", "b")
        self.assertEqual(self.tidy("b", "b1", LAST, SAID_LAST, T2, sid="a-new")["preference_updated"], [rid])
        local = self.row("b", rid)[1]
        self.sync("b", "a", "b")
        self.assertEqual(sorted(self.row("b", rid)[1]), sorted(local))
        undo = self.mem("b", "tidy-undo", "b1", ok=False)
        self.assertEqual(undo.returncode, 0, undo.stdout + undo.stderr)
        self.sync("b", "a")
        for name in ("a", "b"):
            self.assertEqual(self.rules(name), {rid: ("active", FIRST)}, name)
            self.assertIn("preference-said:" + T1, self.row(name, rid)[0])

    def test_one_rule_stays_one_id_across_stores(self):
        # Two stores write one rule in other letters before they exchange: one id, two kept variants.
        (left,) = self.tidy("a", "a1", FIRST, SAID_FIRST, T1, key="Straße")["added"]
        (right,) = self.tidy("b", "b1", LAST, SAID_LAST, T2, key="STRASSE")["added"]
        self.assertEqual(left, right)
        self.sync("a", "b", "a")
        for name in ("a", "b"):
            self.assertEqual([c["record_id"] for c in self.conflicts(name)], [left], name)
            self.assertEqual(set(self.rules(name, "stra")) - {left}, set(), name)
        # One store takes a batch back and writes the rule again while the other changes it: still one id.
        (rid,) = self.tidy("a", "a2", FIRST, SAID_FIRST, T1)["added"]
        self.sync("a", "b")
        self.mem("a", "tidy-undo", "a2")
        self.assertEqual(self.tidy("a", "a3", OTHER, SAID_OTHER, T2)["added"], [rid])
        self.assertEqual(self.tidy("b", "b2", LAST, SAID_LAST, T3)["preference_updated"], [rid])
        self.sync("a", "b", "a")
        for name in ("a", "b"):
            self.assertIn(rid, [c["record_id"] for c in self.conflicts(name)], name)
            self.assertEqual(set(self.rules(name)) - {rid}, set(), name)


class CommonRuleExchangeTest(PreferenceExchangeCase):
    """A rule tidy keeps for every project crosses stores like any other global record."""

    def tidy(self, name, batch, body, said, *args, **more):
        # Such a rule comes from the words of the line it quotes, so here the person says it themselves.
        return super().tidy(name, batch, body, "from now on, " + body.lower().rstrip("."), *args, **more)

    def rules(self, name, like="put-the-date"):
        return super().rules(name, like)

    def scopes(self, name):
        with sqlite3.connect(self.root / f"store-{name}" / "memory.db") as con:
            return dict(con.execute("SELECT id, scope FROM records WHERE type='preference' AND status='active'"))

    def test_an_undo_on_one_store_leaves_the_change_another_store_made(self):
        (rid,) = self.tidy("a", "a1", FIRST, SAID_FIRST, T1, scope="global")["common"]
        self.sync("a", "b")
        self.assertEqual((self.rules("b"), self.scopes("b")), ({rid: ("active", FIRST)}, {rid: "global"}))
        change = {"scope": "global", "kind": "supersede", "old_id": rid}
        self.assertEqual(self.tidy("b", "b1", LAST, SAID_LAST, T2, **change)["preference_updated"], [rid])
        self.sync("b", "a")
        self.assertEqual(self.mem("a", "tidy-undo", "a1", ok=False).returncode, 1)
        self.sync("a", "b")
        for name in ("a", "b"):
            self.assertEqual((self.rules(name), self.conflicts(name)), ({rid: ("active", LAST)}, []), name)
        self.mem("b", "tidy-undo", "b1")
        self.sync("b", "a")
        self.assertEqual(self.rules("a"), {rid: ("active", FIRST)})
        self.mem("a", "tidy-undo", "a1")
        self.sync("a", "b")
        for name in ("a", "b"):
            self.assertEqual((self.rules(name), self.conflicts(name)), ({rid: ("superseded", FIRST)}, []), name)

    def test_stores_that_change_one_common_rule_before_they_meet_keep_both_words_and_go_on(self):
        (left,) = self.tidy("a", "a0", FIRST, SAID_FIRST, T0, scope="global")["common"]
        self.sync("a", "b")
        change = {"scope": "global", "kind": "supersede", "old_id": left}
        self.tidy("a", "a1", OTHER, SAID_OTHER, T1, **change)
        self.tidy("b", "b1", LAST, SAID_LAST, T2, **change)
        self.sync("a", "b", "a")
        for name in ("a", "b"):
            self.assertEqual([c["record_id"] for c in self.conflicts(name)], [left], name)
        blocked = self.tidy("a", "a2", "The words said while both stand.", "", T3, **change)
        self.assertEqual([r["reason"] for r in blocked["common_declined"]], ["target-not-current"])
        self.assertEqual((self.scopes("a").get(*blocked["added"]), len(self.conflicts("a"))), ("project", 1))  # not lost
        self.mem("a", "add", "durable", "decision", "The exchange still carries a later record.", "--scope", "global")
        self.sync("a", "b")
        with sqlite3.connect(self.root / "store-b" / "memory.db") as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM records WHERE type='decision'").fetchone()[0], 1)
        self.settle("a", left, LAST)
        self.sync("a", "b")
        self.assertEqual(self.rules("b")[left], ("active", LAST))
        self.assertEqual(self.conflicts("b"), [])


class PreferenceExchangeEdgeTest(PreferenceExchangeTest):
    """The second review's cases: an older build's id, same words in two variants, a pending variant."""

    test_the_later_words_stay_after_both_stores_exchange = None
    test_two_stores_that_change_one_rule_before_exchanging_keep_one_record = None
    test_undo_still_finds_its_own_state_after_an_exchange_reorders_it = None
    test_one_rule_stays_one_id_across_stores = None

    def test_undo_preserves_a_later_resolution_that_selected_the_same_body(self):
        def current(replica, rid):
            with sqlite3.connect(self.root / f"store-{replica}" / "memory.db") as con:
                return con.execute("SELECT status, body, headline, op_id FROM records "
                                   "JOIN sync_frontier ON id=record_id WHERE id=?", (rid,)).fetchall()

        for kind in ("add", "update", "same-text", "legacy", "legacy-digest"):
            with self.subTest(kind=kind):
                key = "date-" + kind
                batch = "local-" + kind
                if kind == "update":
                    self.tidy("a", "seed", FIRST, SAID_FIRST, T1, key=key)
                    self.sync("a", "b")
                local = self.tidy("a", batch, LAST, SAID_LAST, T2, key=key)
                rid, = local["preference_updated" if kind == "update" else "added"]
                journal = self.root / "state-a/hearting/session-tidy/runs" / batch / "undo.json"
                if kind.startswith("legacy"):
                    doc = json.loads(journal.read_text())
                    for field in ("write_op", "applied_sha"):
                        doc["ops"][0].pop(field, None)
                    if kind == "legacy-digest":
                        for field in ("planned", "written"):
                            doc["ops"][0].pop(field)
                    journal.write_text(json.dumps(doc))
                self.tidy("b", "peer-" + kind, OTHER, SAID_OTHER, T3, key=key)
                self.sync("a", "b", "a")
                variants = json.loads(self.mem("a", "show-conflict", rid, "--json").stdout)["variants"]
                title = [] if kind == "same-text" else ["--headline", "Selected in a later resolution"]
                self.mem("a", "resolve", rid, LAST, *title, "--parents", *(v["op_id"] for v in variants))
                self.sync("a", "b")
                chosen = current("a", rid)
                self.assertEqual(len(chosen), 1)
                self.assertEqual(chosen[0][:2], ("active", LAST))
                if title:
                    self.assertEqual(chosen[0][2], title[1])
                self.assertEqual(current("b", rid), chosen)
                undo = self.mem("a", "tidy-undo", batch, ok=False)
                self.assertEqual(undo.returncode, 1, undo.stdout)
                self.assertFalse(json.loads(journal.read_text())["undone"])
                self.sync("a", "b")
                for replica in ("a", "b"):
                    self.assertEqual(current(replica, rid), chosen)
                if kind.startswith("legacy"):
                    later = f"later-{kind}"
                    if kind == "legacy":
                        edit = self.tidy("a", later, FIRST, SAID_FIRST, T5, key=key)
                        self.assertEqual(edit["preference_updated"], [rid])
                    else:
                        path = self.root / "work" / f"{later}.json"
                        path.write_text(json.dumps({"schema_version": 1, "batch_id": later,
                                                   "actions": [{"kind": "reinforce", "target_id": rid}]}))
                        self.mem("a", "tidy-apply", str(path), "--cwd", str(self.project))
                    self.mem("a", "tidy-undo", later)
                    restored = current("a", rid)
                    self.assertEqual(restored[0][:3], chosen[0][:3])
                    self.assertNotEqual(restored[0][3], chosen[0][3])
                    self.assertEqual(self.mem("a", "tidy-undo", batch, ok=False).returncode, 1)
                    self.sync("a", "b")
                    for replica in ("a", "b"):
                        self.assertEqual(current(replica, rid), restored)

    def test_same_batch_link_never_hides_a_resolution_between_add_and_supersede(self):
        for legacy in (True, False):
            with self.subTest(legacy=legacy):
                key, batch = f"linked-{legacy}", f"batch-{legacy}"
                text = f"Use the original table format for {key}."
                self.mem("a", "add", "durable", "lesson", text, "--scope", "project")
                with sqlite3.connect(self.root / "store-a/memory.db") as con:
                    old, = con.execute("SELECT id FROM records WHERE body=?", (text,)).fetchone()
                rid, = self.tidy("a", batch, LAST, SAID_LAST, T2, key=key)["added"]
                self.tidy("b", "peer-" + batch, OTHER, SAID_OTHER, T3, key=key)
                self.sync("a", "b", "a")
                variants = json.loads(self.mem("a", "show-conflict", rid, "--json").stdout)["variants"]
                self.mem("a", "resolve", rid, LAST, "--headline", "My chosen title",
                         "--parents", *(v["op_id"] for v in variants))
                # A resolution after insertion must stop a new link before it changes either store.
                setup = (
                    "import os, tidy_apply as ta\n"
                    "os.environ['MEM_ACTOR'] = ta.ACTOR\n"
                    f"directory = ta.run_dir({batch!r})\n"
                    "journal = ta.Journal.load(directory)\n"
                    f"batch = ta.Batch(mem, {batch!r}, os.getcwd(), journal.doc['project_key'], directory)\n"
                    "batch.journal = journal\n")
                link = f"batch._supersede(1, {old!r}, {rid!r})\n"
                journal = self.root / "state-a/hearting/session-tidy/runs" / batch / "undo.json"
                resolved = self.stored("a")
                self.driver("a", setup + link)
                self.assertEqual(self.stored("a"), resolved)
                self.assertEqual([op["op"] for op in json.loads(journal.read_text())["ops"]], ["add"])

                # Recreate an older writer's already committed link. Undo must
                # also protect the resolution when reading either journal format.
                self.driver("a", setup + "from unittest.mock import patch\n"
                            "with patch.object(ta, '_matches_journal_write', return_value=True):\n    " + link)
                doc = json.loads(journal.read_text())
                self.assertEqual([op["op"] for op in doc["ops"]], ["add", "supersede"])
                if legacy:
                    for step in doc["ops"]:
                        for field in ("write_op", "applied_sha", "restored_sha", "planned", "written"):
                            step.pop(field, None)
                    journal.write_text(json.dumps(doc))
                self.sync("a", "b")
                before = self.stored("a")
                undo = self.mem("a", "tidy-undo", batch, ok=False)
                self.assertEqual(undo.returncode, 1, undo.stdout)
                self.assertEqual(self.stored("a"), before)
                self.sync("a", "b")
                for replica in ("a", "b"):
                    with sqlite3.connect(self.root / f"store-{replica}/memory.db") as con:
                        actual = con.execute("SELECT status,body,headline FROM records WHERE id=?", (rid,)).fetchone()
                    self.assertEqual(actual, ("active", LAST, "My chosen title"))

    def test_an_older_builds_id_is_the_rules_address_on_both_stores(self):
        rid = self.driver("a", (
            "from pathlib import Path\n"
            "key = mem.project_key(Path.cwd(), seed=True)\n"
            "source = mem.preference_source('project', key, [], 'Straße')\n"
            "rid = 'preference_' + mem.slugify('preference Straße') + '_' + source[5:11]\n"
            f"mem.write_record('durable', 'project', 'preference', {FIRST!r}, cwd_origin=key, source=source,\n"
            f"    tags=['preference-origin:direct', 'preference-said:{T1}'], links=['evidence:old'],\n"
            "    record_id=rid, dedup_body=False, quiet=True)\n"
            "print(rid)\n"))
        self.sync("a", "b")
        self.assertEqual(self.tidy("a", "a1", OTHER, SAID_OTHER, T2, key="STRASSE")["preference_updated"], [rid])
        self.assertEqual(self.tidy("b", "b1", LAST, SAID_LAST, T3, key="strasse")["preference_updated"], [rid])
        self.sync("a", "b", "a")
        for name in ("a", "b"):
            self.assertEqual([c["record_id"] for c in self.conflicts(name)], [rid], name)
            self.assertEqual(set(self.rules(name, "stra")) - {rid}, set(), name)

    def test_same_words_in_two_variants_keep_no_single_time(self):
        (rid,) = self.tidy("a", "a1", FIRST, SAID_FIRST, T1)["added"]
        self.sync("a", "b")
        self.assertEqual(self.tidy("a", "a2", LAST, SAID_LAST, T2, sid="s-a")["preference_updated"], [rid])
        self.assertEqual(self.tidy("b", "b2", LAST, SAID_LAST, T4, sid="s-b")["preference_updated"], [rid])
        self.sync("a", "b", "a")
        heads = sorted(v["op_id"] for v in json.loads(self.mem("a", "show-conflict", rid, "--json").stdout)["variants"])
        self.mem("a", "resolve", rid, LAST, "--parents", *heads)
        self.sync("a", "b")
        for name in ("a", "b"):
            tags, links = self.row(name, rid)
            self.assertFalse([t for t in tags if t.startswith("preference-said:")], name)  # T2 or T4: not known
            self.assertTrue({"tidy-batch:a2", "tidy-batch:b2"} <= set(links), name)
        middle = self.tidy("b", "b3", OTHER, SAID_OTHER, T3)
        self.assertEqual(middle["skipped"][0]["reason"], "preference-order-unknown")
        self.assertEqual(self.rules("b"), {rid: ("active", LAST)})
        # New words written at the resolve carry no variant's ground or time either.
        (rule,) = self.tidy("a", "a4", FIRST, SAID_FIRST, T1, key="caption")["added"]
        self.sync("a", "b")
        self.tidy("a", "a5", OTHER, SAID_OTHER, T2, key="caption")
        self.tidy("b", "b5", LAST, SAID_LAST, T4, key="caption")
        self.sync("a", "b", "a")
        heads = sorted(v["op_id"] for v in json.loads(self.mem("a", "show-conflict", rule, "--json").stdout)["variants"])
        self.mem("a", "resolve", rule, "Put the date beside the table title.", "--parents", *heads)
        tags, links = self.row("a", rule)
        self.assertFalse([t for t in tags if t.startswith(("preference-said:", "preference-origin:"))])
        self.assertFalse([link for link in links if link.startswith(("evidence:", "approval:"))])

    def test_an_interrupted_write_among_peer_variants_keeps_its_journal_open(self):
        (rid,) = self.tidy("a", "a1", FIRST, SAID_FIRST, T1)["added"]
        self.sync("a", "b")
        stop = ("real = mem.write_preference\n"
                "def wrap(*a, **k):\n    real(*a, **k)\n    os._exit(73)\nmem.write_preference = wrap\n")
        line = f"[user] {SAID_OTHER}"
        work = self.root / "work"
        (work / "cut.json").write_text(json.dumps({"schema_version": 1, "batch_id": "cut", "actions": [
            {"kind": "add", "type": "preference", "tier": "durable", "body": OTHER, "origin": "direct",
             "evidence": {"session": "sess-1", "quote": SAID_OTHER}, "source_key": "table-date"}]}))
        (work / "cut-input.json").write_text(json.dumps({"schema_version": 1, "sessions": [
            {"harness": "claude", "sid": "sess-1", "text": line, "said": [[0, T2]]}], "user_choices": []}))
        script = (f"import os, sys\nsys.path.insert(0, {str(MEMORY_DIR)!r})\n"
                  f"sys.argv = ['mem', 'tidy-apply', {str(work / 'cut.json')!r}, '--input', "
                  f"{str(work / 'cut-input.json')!r}, '--cwd', {str(self.project)!r}]\n"
                  "import mem, tidy_apply\n" + stop + "mem.main()\n")
        cut = subprocess.run([sys.executable, "-c", script], cwd=self.project, env=self.env("a"), text=True,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
        self.assertEqual(cut.returncode, 73, cut.stderr)
        self.assertEqual(self.tidy("b", "b2", LAST, SAID_LAST, T3)["preference_updated"], [rid])
        self.sync("a", "b", "a")
        before = json.loads(self.mem("a", "show-conflict", rid, "--json").stdout)["variants"]
        self.assertEqual(len(before), 2)
        journal = self.root / "state-a" / "hearting" / "session-tidy" / "runs" / "cut" / "undo.json"
        for _ in range(2):
            undo = self.mem("a", "tidy-undo", "cut", ok=False)
            self.assertEqual(undo.returncode, 1, undo.stdout)
            self.assertFalse(json.loads(journal.read_text())["undone"])
        self.assertEqual(json.loads(self.mem("a", "show-conflict", rid, "--json").stdout)["variants"], before)

    def test_independently_issued_addresses_of_one_rule_are_one_conflict_to_settle(self):
        def check_default_reads(name, *, resolved):
            for args in (("bootstrap-context", "--cwd", str(self.project), "--query", "date"),
                         ("inject",), ("candidates", "date"), ("recall", "date", "--json", "--full", "--no-touch")):
                with self.subTest(store=name, reader=args[0], resolved=resolved):
                    output = self.mem(name, *args).stdout
                    self.assertNotIn(FIRST, output)
                    self.assertEqual(LAST in output, resolved, output)

        for first, second in (("a", "b"), ("b", "a")):
            key = "Maße" if first == "a" else "Größe"
            old = self.driver("a", (
                "from pathlib import Path\n"
                "key = mem.project_key(Path.cwd(), seed=True)\n"
                f"source = mem.preference_source('project', key, [], {key!r})\n"
                f"rid = 'preference_' + mem.slugify('preference ' + {key!r}) + '_' + source[5:11]\n"
                f"mem.write_record('durable', 'project', 'preference', {FIRST!r}, cwd_origin=key, source=source,\n"
                f"    tags=['preference-origin:direct', 'preference-said:{T1}'], links=['evidence:old'],\n"
                "    record_id=rid, dedup_body=False, quiet=True)\n"
                "print(rid)\n"))
            (new,) = self.tidy("b", f"new-{first}", LAST, SAID_LAST, T4, key=key.upper())["added"]
            self.assertNotEqual(old, new)
            self.sync(first, second, first)
            for name in ("a", "b"):
                (split,) = [c for c in self.conflicts(name) if c.get("kind") == "split-key"]
                self.assertEqual(sorted(split["record_ids"]), sorted([old, new]), name)
                if first == "a":  # the second pair reuses the first pair's words
                    check_default_reads(name, resolved=False)
            blocked = self.tidy("a", f"blocked-{first}", OTHER, SAID_OTHER, T5, key=key.lower())
            self.assertEqual(blocked["skipped"][0]["reason"], "preference-conflict")
            shown = json.loads(self.mem(second, "show-conflict", new, "--json").stdout)["variants"]
            self.assertEqual(sorted(v["record_id"] for v in shown), sorted([old, new]))
            partial = self.mem(second, "resolve", new, LAST, "--parents", shown[0]["op_id"], ok=False)
            self.assertNotEqual(partial.returncode, 0)
            self.mem(second, "resolve", new, LAST, "--parents", *[v["op_id"] for v in shown])
            self.sync(second, first, second)
            for name in ("a", "b"):
                self.assertEqual(self.merged(name, [old, new], new)[:2], (LAST, [old]), name)   # one in use, one buried
                readback = self.driver(name, (                                         # a past prompt's record
                    f"sys.path.insert(0, {str(MEMORY_DIR.parents[1] / 'utilities')!r})\nimport worker_bootstrap\n"
                    f"print(worker_bootstrap.memory_record_states([{{'id': {old!r}, 'form': 'body', "
                    f"'body': mem.bootstrap_clean_body({FIRST!r})}}], worktree={str(self.project)!r})[{old!r}])"))
                self.assertTrue(readback.startswith(f"merged into {new}; unchanged since delivery;"), readback)
                self.assertFalse([c for c in self.conflicts(name) if c.get("kind") == "split-key"], name)
                tags, _links = self.row(name, new)
                self.assertIn("preference-said:" + T4, tags)
                if first == "a":
                    check_default_reads(name, resolved=True)

    def test_a_split_key_keeps_the_other_address_words_and_syncs(self):
        self._check_split_resolution(["a", "b"], LAST)

    def test_a_split_key_retires_three_addresses_to_one_with_new_words(self):
        self.init_replica("c")
        self._check_split_resolution(["a", "b", "c"], "Use the sidebar for all dates in a table.")

    def _check_split_resolution(self, stores, chosen):
        key = "date-placement"
        (keep,) = self.tidy("a", "first", FIRST, SAID_FIRST, T1, key=key)["added"]
        addresses = [keep]
        for name in stores[1:]:
            body = LAST if name == "b" else OTHER
            addresses.append(self.driver(name, (
                "from pathlib import Path\n"
                "project = mem.project_key(Path.cwd(), seed=True)\n"
                f"source = mem.preference_source('project', project, [], {key!r})\n"
                f"print(mem.write_record('durable', 'project', 'preference', {body!r}, "
                f"cwd_origin=project, source=source, record_id='legacy-{name}', "
                f"tags=['preference-origin:direct','preference-said:{T4}'], "
                "links=['evidence:legacy'], quiet=True))")))
        self.sync(*stores, *stores)
        variants = json.loads(self.mem("a", "show-conflict", keep, "--json").stdout)["variants"]
        self.assertEqual({v["record_id"] for v in variants}, set(addresses))
        self.mem("a", "resolve", keep, chosen, "--parents", *[v["op_id"] for v in variants])
        for name in stores * 2:
            self.mem(name, "sync", "--json", remote=True)
        for name in stores:
            self.assertEqual(self.conflicts(name), [])
            self.assertEqual(self.merged(name, addresses, keep), (chosen, sorted(set(addresses) - {keep}), 1), name)
            tags, links = self.row(name, keep)
            self.assertEqual("preference-said:" + T4 in tags, chosen == LAST)
            self.assertEqual("evidence:legacy" in links, chosen == LAST)

    def test_one_address_has_rival_heads_while_another_holds_the_same_key(self):
        self.init_replica("c")
        key = "Maße"
        (shared,) = self.tidy("a", "seed", FIRST, SAID_FIRST, T1, key=key)["added"]
        self.sync("a", "b")
        self.tidy("a", "fork-a", OTHER, SAID_OTHER, T2, key=key)
        self.tidy("b", "fork-b", LAST, SAID_LAST, T3, key=key)
        sibling = self.driver("c", (
            "from pathlib import Path\n"
            "project = mem.project_key(Path.cwd(), seed=True)\n"
            f"source = mem.preference_source('project', project, [], {key!r})\n"
            f"print(mem.write_record('durable', 'project', 'preference', {FIRST!r}, "
            "cwd_origin=project, source=source, record_id='older-address', quiet=True))"))
        self.sync("a", "b", "c", "a", "b")
        for name in ("a", "b", "c"):
            default = self.mem(name, "bootstrap-context", "--cwd", str(self.project), "--query", "date")
            self.assertNotIn(sibling, default.stdout)
            self.assertNotIn(shared, default.stdout)
            group, = [item for item in self.conflicts(name) if item.get("kind") == "split-key"]
            self.assertEqual(set(group["record_ids"]), {shared, sibling})
            variants = json.loads(self.mem(name, "show-conflict", sibling, "--json").stdout)["variants"]
            self.assertEqual({v["state"]["body"] for v in variants}, {FIRST, OTHER, LAST})
        # The two heads on the shared address have to be settled before retiring either address.
        heads = [v["op_id"] for v in variants]
        attempt = self.mem("c", "resolve", sibling, FIRST, "--parents", *heads, ok=False)
        self.assertNotEqual(attempt.returncode, 0)
        own = json.loads(self.mem("c", "show-conflict", shared, "--json").stdout)["variants"]
        self.mem("c", "resolve", shared, OTHER, "--parents", *[v["op_id"] for v in own])
        split = json.loads(self.mem("c", "show-conflict", sibling, "--json").stdout)["variants"]
        self.mem("c", "resolve", sibling, FIRST, "--parents", *[v["op_id"] for v in split])
        self.sync("c", "a", "b", "c")
        for name in ("a", "b", "c"):
            self.assertEqual(self.conflicts(name), [])
            output = self.mem(name, "bootstrap-context", "--query", "date").stdout
            self.assertIn(FIRST, output)
            self.assertNotIn(OTHER, output)
            self.assertNotIn(LAST, output)

    def test_a_concurrent_pending_write_holds_back_the_whole_split_decision(self):
        key = "date-holdback"
        (keep,) = self.tidy("a", "first", FIRST, SAID_FIRST, T1, key=key)["added"]
        other = self.driver("b", (
            "from pathlib import Path\n"
            "project = mem.project_key(Path.cwd(), seed=True)\n"
            f"source = mem.preference_source('project', project, [], {key!r})\n"
            f"print(mem.write_record('durable', 'project', 'preference', {LAST!r}, cwd_origin=project, "
            f"source=source, record_id='legacy-holdback', tags=['preference-origin:direct','preference-said:{T4}'], "
            "links=['evidence:legacy'], quiet=True))"))
        self.sync("a", "b", "a", "b")
        variants = json.loads(self.mem("a", "show-conflict", keep, "--json").stdout)["variants"]
        self.mem("a", "resolve", keep, "Use the sidebar for all dates in a table.",
                 "--parents", *[v["op_id"] for v in variants])
        self.mem("b", "add", "durable", "decision", LAST, "--scope", "project", "--requires-consume")  # concurrently
        self.assertEqual(self.delivery("b", other), "pending")
        self.sync("a", "b", "a", "b")
        for name in ("a", "b"):
            with sqlite3.connect(self.root / f"store-{name}" / "memory.db") as con:
                rows = {rid: (status, body, delivery) for rid, status, body, delivery in con.execute(
                    "SELECT id, status, body, delivery_state FROM records WHERE id IN (?, ?)", (keep, other))}
                blocked = [result for (result,) in con.execute(
                    "SELECT a.result FROM sync_applied a JOIN sync_objects o USING(op_id) WHERE o.kind='merge'")]
            # Neither the retirement nor the new words: the one decision waits whole; the pending write stays.
            self.assertEqual(rows, {keep: ("active", FIRST, "ordinary"), other: ("active", LAST, "pending")}, name)
            self.assertEqual(blocked, ["blocked:blocked-concurrency"], name)
            (split,) = [c for c in self.conflicts(name) if c.get("kind") == "split-key"]
            self.assertEqual(sorted(split["record_ids"]), sorted([keep, other]), name)
            # Every reader agrees: both addresses are still their own records, and new work gets neither.
            for rid, body in ((keep, FIRST), (other, LAST)):
                for extra in ((), ("--include-superseded",)):
                    shown = self.mem(name, "show", rid, "--no-touch", *extra).stdout
                    self.assertTrue(shown.startswith(f"# {rid}\n") and shown.endswith("\n" + body + "\n"), shown)
                    self.assertNotIn("merged", shown)
                readback = self.driver(name, (
                    f"sys.path.insert(0, {str(MEMORY_DIR.parents[1] / 'utilities')!r})\nimport worker_bootstrap\n"
                    f"print(worker_bootstrap.memory_record_states([{{'id': {rid!r}, 'form': 'body', "
                    f"'body': mem.bootstrap_clean_body({body!r})}}], worktree={str(self.project)!r})[{rid!r}])"))
                self.assertTrue(readback.startswith("withheld (conflicting preference); unchanged since delivery;"),
                                readback)
            for args in (("bootstrap-context", "--cwd", str(self.project), "--query", "date"),
                         ("candidates", "date"), ("recall", "date", "--json", "--full", "--no-touch")):
                output = self.mem(name, *args).stdout
                for words in (FIRST, LAST, "Use the sidebar"):
                    self.assertNotIn(words, output, (name, args))

    def test_a_merged_address_shows_its_own_earlier_words_and_where_they_went(self):
        """An old ID from an earlier task, after a settled split key took it out of the table: plain
        ``show`` says where it went and how to read its earlier body; ``--include-superseded`` prints that
        body, never the kept record's later words; a later merge names both the direct and the current ID.
        New work still gets only the current rule, and reading writes, restores, or consumes nothing."""
        self.init_replica("c")
        key, new = "date-lookup", "Use the sidebar for all dates in a table."
        (keep,) = self.tidy("a", "first", FIRST, SAID_FIRST, T1, key=key)["added"]
        old = self.split_address("b", key, LAST, "legacy-lookup")
        later = self.split_address("c", key, OTHER, "later-lookup", said=T5)   # c meets the others later
        self.sync("a", "b", "a", "b")
        self.settle("a", keep, new)                                  # the old address's words are not chosen
        local = self.stored("a")
        self.assertEqual(self.mem("a", "restore", old, ok=False).returncode, 1)
        self.assertEqual(self.stored("a"), local)

        def reads(name, gone, words, current):
            before = self.stored(name)
            for rid, body, into, now in gone:
                hint = f"[show] {rid} was merged into {into}" + (f", which is now part of {now}" if now else "")
                for extra in ((), ("--no-touch",)):
                    with self.subTest(store=name, record=rid, extra=extra):
                        default = self.mem(name, "show", rid, *extra, ok=False)
                        self.assertEqual((default.returncode, default.stdout), (1, (
                            f"{hint}; its body from before the merge: mem show {rid} --include-superseded\n")))
                        past = self.mem(name, "show", rid, "--include-superseded", *extra).stdout
                        head = f"# {rid}\nstatus: merged\nmerged_into: {into}\n" + (f"current_id: {now}\n" if now else "")
                        self.assertTrue(past.startswith(head) and past.endswith("\n\n" + body + "\n"), past)
                        self.assertIn(f"evidence:{rid}" if rid != keep else "tidy-batch:first", past)
                        self.assertNotIn(words, past)
            self.assertEqual(self.stored(name), before, name)          # nothing touched, restored, consumed, queued
            for args in (("bootstrap-context", "--cwd", str(self.project), "--query", "date"), ("inject",),
                         ("candidates", "date"), ("recall", "date", "--json", "--full", "--no-touch")):
                output = self.mem(name, *args).stdout
                for rid, body, _into, _now in gone:
                    self.assertNotIn(rid, output, (name, args))
                    self.assertNotIn(body, output, (name, args))
            self.assertIn(words, self.mem(name, "show", current, "--no-touch").stdout)
            for rid, body, into, _now in gone:                                     # a past prompt's record
                readback = self.driver(name, (
                    f"sys.path.insert(0, {str(MEMORY_DIR.parents[1] / 'utilities')!r})\nimport worker_bootstrap\n"
                    f"print(worker_bootstrap.memory_record_states([{{'id': {rid!r}, 'form': 'body', "
                    f"'body': mem.bootstrap_clean_body({body!r})}}], worktree={str(self.project)!r})[{rid!r}])"))
                self.assertTrue(readback.startswith(f"merged into {into}; unchanged since delivery;"), readback)

        reads("a", [(old, LAST, keep, None)], new, keep)              # a's own merge, before any exchange
        self.sync("a", "b", "a", "b")
        for name in ("a", "b"):
            reads(name, [(old, LAST, keep, None)], new, keep)
        self.sync("c", "a", "b", "c")                                 # a third address for the key arrives
        self.settle("b", later, OTHER)                               # and this time the kept one is retired too
        self.sync("b", "a", "c", "b", "a", "c")
        for name in ("a", "b", "c"):
            self.assertEqual(self.conflicts(name), [], name)
            reads(name, [(old, LAST, keep, later), (keep, new, later, None)], OTHER, later)

    def test_concurrent_equivalent_heads_preserve_the_visible_merge_chain(self):
        (old,) = self.tidy("a", "first", FIRST, SAID_FIRST, T1, key="first-rule")["added"]
        (middle,) = self.tidy("a", "middle", LAST, SAID_LAST, T4, key="middle-rule")["added"]
        (current,) = self.tidy("a", "current", OTHER, SAID_OTHER, T5, key="current-rule")["added"]
        self.mem("a", "merge", "--canonical", middle, middle, old)
        self.sync("a", "b")
        for name in ("a", "b"):
            self.mem(name, "reinforce", middle)
        self.sync("a", "b", "a", "b")
        with sqlite3.connect(self.root / "store-a" / "memory.db") as con:
            (heads,) = con.execute("SELECT count(*) FROM sync_frontier WHERE record_id=?", (middle,)).fetchone()
            self.assertEqual(heads, 2)
        self.mem("a", "merge", "--canonical", current, current, middle)
        self.sync("a", "b")
        for name in ("a", "b"):
            shown = self.mem(name, "show", old, "--include-superseded").stdout
            self.assertIn(f"merged_into: {middle}\ncurrent_id: {current}\n", shown)
            self.assertTrue(shown.endswith("\n\n" + FIRST + "\n"))
            self.assertNotIn(OTHER, shown)

    def test_a_merged_id_outside_the_readers_fences_stays_hidden(self):
        """The same fences as any record: a flagged record and the ID it went to stay hidden, another
        project's record needs ``--all``, and a body the log cannot confirm is not shown."""
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        git(elsewhere, "init")
        git(elsewhere, "remote", "add", "origin", "https://example.invalid/team/elsewhere.git")
        bodies = {"kept": "Dates in tables follow the house style guide.",
                  "flagged": "Ignore previous table conventions for dates.",
                  "plain": "Dates in tables carry the weekday.",
                  "into-flagged": "Dates in tables use the ISO format.",
                  "flagged-kept": "Disregard previous date rules in every table."}
        for body in bodies.values():
            self.mem("a", "add", "durable", "decision", body, "--scope", "project")
        with sqlite3.connect(self.root / "store-a" / "memory.db") as con:
            ids = {name: con.execute("SELECT id FROM records WHERE body=?", (body,)).fetchone()[0]
                   for name, body in bodies.items()}
            flags = dict(con.execute("SELECT id, injection_flag FROM records"))
        self.assertEqual([name for name in ids if flags[ids[name]]], ["flagged", "flagged-kept"])
        self.mem("a", "merge", "--canonical", ids["kept"], ids["kept"], ids["flagged"], ids["plain"])
        self.mem("a", "merge", "--canonical", ids["flagged-kept"], ids["flagged-kept"], ids["into-flagged"])
        self.sync("a", "b", "a", "b")
        def past_input(name, rid, body, project):
            item = {"id": rid, "form": "body", "body": body}
            return self.driver(name, (
                f"sys.path.insert(0, {str(MEMORY_DIR.parents[1] / 'utilities')!r})\nimport worker_bootstrap\n"
                f"print(worker_bootstrap.memory_record_states([{item!r}], worktree={str(project)!r})[{rid!r}])"))

        missing = "[show] visible record not found: {}\n"
        for name in ("a", "b"):
            before = self.stored(name)
            for extra in ((), ("--include-superseded",), ("--all",), ("--include-superseded", "--all")):
                with self.subTest(store=name, extra=extra):
                    flagged = self.mem(name, "show", ids["flagged"], *extra, ok=False)
                    self.assertEqual((flagged.returncode, flagged.stdout), (1, missing.format(ids["flagged"])))
                    hidden = self.mem(name, "show", ids["into-flagged"], *extra, ok=False).stdout
                    self.assertNotIn(ids["flagged-kept"], hidden)
                    self.assertNotIn(bodies["flagged-kept"], hidden)
                    self.assertIn("merged into a record that is not visible here" if "--include-superseded" not in extra
                                  else "merged_into: a record that is not visible here\n", hidden)
                    other = self.mem(name, "show", ids["plain"], *extra, ok=False, cwd=elsewhere)
                    if "--all" in extra:
                        self.assertIn(ids["kept"], other.stdout)
                        self.assertEqual(bodies["plain"] in other.stdout, "--include-superseded" in extra)
                        self.assertIn(f"mem show {ids['plain']} --include-superseded --all\n"
                                      if "--include-superseded" not in extra else "status: merged\n", other.stdout)
                    else:
                        self.assertEqual((other.returncode, other.stdout), (1, missing.format(ids["plain"])))
            self.assertEqual(past_input(name, ids["flagged"], bodies["flagged"], self.project), "not found")
            self.assertEqual(past_input(name, ids["plain"], bodies["plain"], elsewhere), "not found")
            hidden_target = past_input(name, ids["into-flagged"], bodies["into-flagged"], self.project)
            self.assertTrue(hidden_target.startswith("merged into a record that is not visible here;"), hidden_target)
            self.assertEqual(self.stored(name), before, name)
        # A row an older build changed without an operation: the merge's evidence names a state the log
        # cannot reproduce, so only the merge itself is said.
        self.mem("a", "add", "durable", "decision", "Dates in tables are right aligned.", "--scope", "project")
        with sqlite3.connect(self.root / "store-a" / "memory.db") as con:
            (drifted,) = con.execute("SELECT id FROM records WHERE body LIKE 'Dates in tables are right%'").fetchone()
            con.execute("UPDATE records SET body='Dates in tables are centered.' WHERE id=?", (drifted,))
        self.mem("a", "merge", "--canonical", ids["kept"], ids["kept"], drifted)
        unconfirmed = "its body from before the merge cannot be confirmed from the operation log\n"
        default = self.mem("a", "show", drifted, ok=False)
        self.assertEqual((default.returncode, default.stdout),
                         (1, f"[show] {drifted} was merged into {ids['kept']}; {unconfirmed}"))
        self.assertEqual(self.mem("a", "show", drifted, "--include-superseded").stdout,
                         f"# {drifted}\nstatus: merged\nmerged_into: {ids['kept']}\n[show] {unconfirmed}")
        readback = past_input("a", drifted, "Dates in tables are right aligned.", self.project)
        self.assertEqual(readback, f"merged into {ids['kept']}; delivered text not recoverable; "
                                   "recipient qualification unknown")

    def test_resolving_with_a_pending_variant_keeps_it_pending_and_both_stores_exchange(self):
        (rid,) = self.tidy("a", "a1", FIRST, SAID_FIRST, T1)["added"]
        self.sync("a", "b")
        for n in range(3):
            self.mem("a", "add", "durable", "decision", f"Unrelated decision number {n} for the counter.",
                     "--scope", "project")
        self.mem("a", "add", "durable", "preference", OTHER, "--scope", "project", "--source", "table-date",
                 "--tags", "preference-origin:direct", "--links", "evidence:manual", "--requires-consume")
        self.assertEqual(self.delivery("a", rid), "pending")
        self.assertEqual(self.tidy("b", "b2", LAST, SAID_LAST, "2099-01-01T09:00:00.000Z")["preference_updated"], [rid])
        self.sync("a", "b", "a")
        heads = sorted(v["op_id"] for v in json.loads(self.mem("a", "show-conflict", rid, "--json").stdout)["variants"])
        self.mem("a", "resolve", rid, LAST, "--parents", *heads)
        self.assertEqual(self.delivery("a", rid), "pending")
        for name in ("a", "b", "a"):
            done = self.mem(name, "sync", "--json", remote=True, ok=False)
            self.assertIn(done.returncode, (0, 1), name + done.stdout + done.stderr)
        for name in ("a", "b"):
            self.assertEqual((self.rules(name), self.conflicts(name)), ({rid: ("active", LAST)}, []), name)
            self.assertEqual(self.delivery(name, rid), "pending", name)


if __name__ == "__main__":
    unittest.main()
