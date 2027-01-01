#!/usr/bin/env python3
"""A durable preference has one write for a manual ``mem add`` and for ``mem tidy-apply``.

Its origin (``preference-origin:direct|observed``) stays only with its ground in ``links``;
such a record is keyed by scope, project, audience labels and subject, so retries, second
writers and late replays find the same record and other audiences stay separate. The time
the user said it (``preference-said:``) orders the writes: session tidy changes a kept rule
only with words said later, and its undo puts back only the state its batch wrote. Every case
runs the real ``mem`` against a throwaway store, session ledger and registry (synthetic only).
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[3]
MEM = ROOT / "tools" / "memory" / "mem.py"
sys.path.insert(0, str(ROOT / "utilities"))
from harness_capabilities import session_env  # noqa: E402
from dispatch_contract import supervisor_lease_path  # noqa: E402

SESSION = "sess-pref-1"
RULE = "Put the date in the first column of every table."
SAID = "앞으로 표의 첫 열에는 꼭 날짜를 써 줘"
LAST = "Put the date in the last column of every table."
OTHER_RULE = "Put the date beside the title of every table."
SAID_LAST = "아니, 표의 마지막 열에 날짜를 둬"
T0, T1, T2, T3 = ("2026-12-01T09:00:00.000Z", "2026-12-02T09:00:00.000Z",
                  "2026-12-03T09:00:00.000Z", "2026-12-04T09:00:00.000Z")


def convo(*rows):
    """Tidy input ``text`` and its ``said`` list (offset, time of each ``[user]`` line) from
    ``(role, words, time)`` rows, as the transcript reader writes them."""
    lines, said, at = [], [], 0
    for role, words, when in rows:
        line = f"[{role}] {words}"
        if role == "user":
            said.append([at, when])
        lines.append(line)
        at += len(line) + 1
    return "\n".join(lines), said


def said_tags(row):
    return [t for t in row["tags"] if t.startswith("preference-said:")]


FUTURE = "2099-01-01T09:00:00.000Z"   # later than any manual write (said now)
DRIVER = """
import os, subprocess, sys
sys.path.insert(0, os.path.dirname(sys.argv[1]))
mem_path, patch, args = sys.argv[1], sys.argv[2], sys.argv[3:]
sys.argv = [mem_path, *args]
import mem, tidy_apply
def manual(body, source="s1"):
    subprocess.run([sys.executable, mem_path, "add", "durable", "preference", body, "--scope", "project",
                    "--source", source, "--tags", "preference-origin:direct"], check=True, stdout=subprocess.DEVNULL)
exec(patch)
mem.main()
"""
# An undo of an earlier release that stopped with the new record down and the old one not back yet; and one that
# stops right after the write that does both.
HALF_UNDONE = ("real = tidy_apply._takedown\ndef wrap(*a, **k):\n    real(*a[:5])\n    os._exit(75)\n"
               "tidy_apply._takedown = wrap\n")
JUST_UNDONE = ("real = tidy_apply._takedown\ndef wrap(*a, **k):\n    assert real(*a, **k)[0]\n    os._exit(75)\n"
               "tidy_apply._takedown = wrap\n")


class PreferenceWriteTest(unittest.TestCase):
    harness = "claude"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="mem-pref-", dir="/tmp")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for name in ("home", "project", "routes", "dispatch", "work"):
            (self.root / name).mkdir()
        self.jobs = self.root / "dispatch" / "jobs.log"
        self.n = 0

    # -- fixture ------------------------------------------------------------

    def env(self, **extra):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("MEM_", "AGENT_", "CODEX_", "OPENCODE_", "CLAUDE", "FLEET_"))}
        env.update({"HOME": str(self.root / "home"), "XDG_STATE_HOME": str(self.root / "state"),
                    "MEM_STORE": str(self.root / "store"), "MEM_EXCHANGE_AUTO": "0", "TMPDIR": "/tmp",
                    "MEM_RECALL_EVENTS": str(self.root / "events.jsonl"),
                    "FLEET_ROUTE_CHAIN_DIR": str(self.root / "chains"),
                    "AGENT_DISPATCH_JOBS": str(self.jobs), "AGENT_DISPATCH_CALLER_HARNESS": self.harness,
                    session_env()[self.harness][0]: SESSION})
        env.update(extra)
        return env

    def mem(self, *args, ok=True, **env):
        done = subprocess.run([sys.executable, str(MEM), *args], cwd=self.root / "project", env=self.env(**env),
                              text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
        if ok:
            self.assertEqual(done.returncode, 0, done.stderr)
        return done

    def patched(self, patch, *args):
        """``mem <args>`` in one process with ``patch`` applied first: it may wrap ``mem`` or ``tidy_apply``
        functions and call ``manual(body)`` (a separate ordinary ``mem add`` of rule ``s1``) at that point."""
        return subprocess.run([sys.executable, "-c", DRIVER, str(MEM), patch, *args], cwd=self.root / "project",
                              env=self.env(), text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)

    def tidy_files(self, actions, batch, text, sid="sess-tidy-1"):
        text, said = text
        (self.root / "work" / f"{batch}.json").write_text(json.dumps(
            {"schema_version": 1, "batch_id": batch, "actions": actions}, ensure_ascii=False))
        (self.root / "work" / f"{batch}-input.json").write_text(json.dumps(
            {"schema_version": 1, "sessions": [{"harness": "codex", "sid": sid, "text": text, "said": said}],
             "user_choices": []}, ensure_ascii=False))
        return ["tidy-apply", str(self.root / "work" / f"{batch}.json"), "--input",
                str(self.root / "work" / f"{batch}-input.json"), "--cwd", str(self.root / "project")]

    def add(self, *extra, body=RULE, scope="global", **env):
        return self.mem("add", "durable", "preference", body, "--scope", scope, *extra, **env)

    def rows(self):
        with sqlite3.connect(self.root / "store" / "memory.db") as con:
            out = {}
            for rid, body, status, source, tags, links, strength in con.execute(
                    "SELECT id, body, status, source, tags, links, strength FROM records WHERE type='preference'"):
                topics = sorted(t for (t,) in con.execute("SELECT topic FROM record_topics WHERE record_id=?", (rid,)))
                out[rid] = {"body": body, "status": status, "source": source, "tags": json.loads(tags or "[]"),
                            "links": json.loads(links or "[]"), "strength": strength, "topics": topics}
            return out

    def active(self):
        return {rid: row for rid, row in self.rows().items() if row["status"] == "active"}

    def record(self, rid):
        with sqlite3.connect(self.root / "store" / "memory.db") as con:
            return con.execute("SELECT status, body, strength, delivery_state, superseded_by FROM records WHERE id=?",
                               (rid,)).fetchone()

    def id_of(self, body):
        with sqlite3.connect(self.root / "store" / "memory.db") as con:
            return con.execute("SELECT id FROM records WHERE body=? AND status='active'", (body,)).fetchone()[0]

    def journal(self, batch):
        return self.root / "state" / "hearting" / "session-tidy" / "runs" / batch / "undo.json"

    def result(self, batch):
        return json.loads((self.root / "state" / "hearting" / "session-tidy" / "runs" / batch / "result.json").read_text())

    def route(self, field, session=SESSION):
        self.n += 1
        route_id = f"rt-{self.n:016x}"
        path = self.root / "routes" / f"{route_id}.json"
        path.write_text(json.dumps({"route_id": route_id, "capability": "autopilot-code", "field": field}))
        directory = self.root / "chains" / self.harness
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / (session + ".jsonl")).open("a") as ledger:
            ledger.write(json.dumps({"v": 1, "ts": time.time(), "event": "start", "harness": self.harness,
                                     "session_id": session, "route_id": route_id, "route_file": str(path),
                                     "capability": "autopilot-code"}) + "\n")
        return route_id

    def correction(self, route_id, unit, attempt):
        path = supervisor_lease_path(self.jobs, attempt).with_suffix(".input.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        item = {"id": "r1", "route_id": route_id, "source_session": SESSION, "state": "queued", "unit": unit,
                "events": [{"state": "queued", "time": time.time()}]}
        path.write_text(json.dumps({"schema_version": 1, "attempt_id": attempt, "requests": [item]}))

    def tidy(self, actions, batch, text, sid="sess-tidy-1", choices=(), said=None):
        if isinstance(text, tuple):
            text, said = text
        doc = {"schema_version": 1, "batch_id": batch, "actions": actions}
        (self.root / "work" / f"{batch}.json").write_text(json.dumps(doc, ensure_ascii=False))
        entry = {"harness": "codex", "sid": sid, "text": text, **({"said": said} if said is not None else {})}
        source = {"schema_version": 1, "sessions": [entry], "user_choices": list(choices)}
        (self.root / "work" / f"{batch}-input.json").write_text(json.dumps(source, ensure_ascii=False))
        self.mem("tidy-apply", str(self.root / "work" / f"{batch}.json"), "--input",
                 str(self.root / "work" / f"{batch}-input.json"), "--cwd", str(self.root / "project"))
        return json.loads((self.root / "state" / "hearting" / "session-tidy" / "runs" / batch / "result.json")
                          .read_text())

    @staticmethod
    def pref_action(body=RULE, quote=SAID, sid="sess-tidy-1", origin="direct", **more):
        ground = "evidence" if origin == "direct" else "approval"
        return {"kind": "add", "type": "preference", "tier": "durable", "body": body, "origin": origin,
                ground: {"session": sid, "quote": quote}, **more}

    # -- manual mem add -------------------------------------------------------

    def test_a_main_session_direct_write_is_keyed_and_names_its_session(self):
        self.add("--source", "table-first-column", "--tags", "preference-origin:direct", "--topic", "field:docs")
        (rid, row), = self.active().items()
        self.assertTrue(rid.startswith("preference_preference-table-first-column_"), rid)
        self.assertTrue(row["source"].startswith("pref:"))
        self.assertEqual(row["tags"][0], "preference-origin:direct")
        self.assertRegex(" ".join(said_tags(row)), r"^preference-said:20\d\d-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
        self.assertEqual(row["links"], [f"evidence:session:{self.harness}:{SESSION}"])
        self.assertEqual(row["topics"], ["field:docs"])

    def test_a_retry_and_concurrent_writers_find_one_record(self):
        argv = [sys.executable, str(MEM), "add", "durable", "preference", RULE, "--scope", "global",
                "--source", "s1", "--tags", "preference-origin:direct", "--topic", "field:docs"]
        self.mem("add", "durable", "decision", "The store exists before the writers race.", "--scope", "global")
        procs = [subprocess.Popen(argv, cwd=self.root / "project", env=self.env(), stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True) for _ in range(4)]
        for proc in procs:
            _out, err = proc.communicate(timeout=120)
            self.assertEqual(proc.returncode, 0, err)
        again = self.add("--source", "s1", "--tags", "preference-origin:direct", "--topic", "field:docs")
        self.assertIn("already holds this rule", again.stdout)
        (rid, row), = self.rows().items()
        self.assertEqual((row["body"], row["strength"]), (RULE, 1))
        self.assertEqual(row["links"], [f"evidence:session:{self.harness}:{SESSION}"])

    def test_a_later_direct_write_replaces_and_an_observation_does_not(self):
        self.add("--source", "s1", "--tags", "preference-origin:direct", "--topic", "field:docs")
        first = next(iter(self.active()))
        self.add("--source", "s1", "--tags", "preference-origin:direct", "--topic", "field:docs",
                 body="Put the date in the first column, newest first.")
        self.assertEqual(self.active()[first]["body"], "Put the date in the first column, newest first.")
        history = self.mem("history", first).stdout
        self.assertIn(RULE[:20], history)
        late = self.add("--source", "s1", "--tags", "preference-origin:observed", "--links", "approval:question:q-1",
                        "--topic", "field:docs", body="Tables usually start with a name column.")
        self.assertIn("[preference]", late.stdout)
        row = self.active()[first]
        self.assertEqual(row["body"], "Put the date in the first column, newest first.")
        self.assertEqual(row["tags"][0], "preference-origin:direct")
        self.assertIn("approval:question:q-1", row["links"])
        self.assertEqual(len(self.active()), 1)

    def test_another_audience_or_scope_is_another_record(self):
        self.add("--source", "s1", "--tags", "preference-origin:direct", "--topic", "field:docs")
        self.add("--source", "s1", "--tags", "preference-origin:direct", "--topic", "field:code",
                 body="Code tables start with the module name.")
        self.add("--tags", "preference-origin:direct", "--topic", "unit:editorial/write")  # the same body
        self.add("--source", "s1", "--tags", "preference-origin:direct", "--topic", "field:docs", scope="project")
        rows = self.active()
        self.assertEqual(len(rows), 4)
        docs = [row for row in rows.values() if row["topics"] == ["field:docs"]]
        self.assertTrue(all(row["body"] == RULE and row["strength"] == 1 for row in docs))
        self.assertEqual(len({row["source"] for row in rows.values()}), 4)

    def test_an_origin_without_its_ground_is_dropped_and_the_write_stays(self):
        worker = self.add("--tags", "preference-origin:direct", body="A worker cannot vouch for this.",
                          AGENT_DISPATCH_DEPTH="2")
        self.assertIn("origin not kept", worker.stderr)
        observed = self.add("--tags", "preference-origin:observed", body="Observed without any approval.")
        self.assertIn("origin not kept", observed.stderr)
        both = self.add("--tags", "preference-origin:direct,preference-origin:observed", "--links", "evidence:x",
                        body="Two origins at once.")
        self.assertIn("origin not kept", both.stderr)
        for row in self.active().values():
            self.assertEqual((row["tags"], row["source"]), (said_tags(row), None))  # no origin: no key, a said time
            self.assertEqual(len(row["tags"]), 1)
            self.assertFalse(any(link.startswith("evidence:session:") for link in row["links"]))

    def test_a_worker_cannot_forge_ground_with_a_caller_link(self):
        # A worker (depth 2) has no session of its own to vouch with: a caller-supplied
        # evidence:/approval: link is not ground from a worker, so the origin tag drops
        # and the write stays unkeyed instead of minting a direct/observed key record.
        direct = self.add("--tags", "preference-origin:direct", "--links", "evidence:session:claude:fake-session",
                          body="A worker forged this ground.", AGENT_DISPATCH_DEPTH="2")
        self.assertIn("origin not kept", direct.stderr)
        observed = self.add("--tags", "preference-origin:observed", "--links", "approval:question:fake",
                            body="A worker forged this approval.", AGENT_DISPATCH_DEPTH="2")
        self.assertIn("origin not kept", observed.stderr)
        inherited = self.add("--tags", "preference-origin:direct", "--links", "evidence:session:claude:other",
                             body="The inherited session cannot vouch for a worker.", AGENT_SESSION_ROLE="worker")
        self.assertIn("origin not kept", inherited.stderr)
        for row in self.active().values():
            self.assertEqual((row["tags"], row["source"]), (said_tags(row), None))
            self.assertFalse(any(link.startswith(("evidence:", "approval:")) for link in row["links"]))

    def test_a_manual_observed_write_carries_no_session_evidence_link(self):
        # The session evidence link is the ground of a rule the user said (direct);
        # an approved observation carries only its approval link.
        self.add("--tags", "preference-origin:observed", "--links", "approval:question:q-1",
                 body="Observed with approval only.")
        (row,) = self.active().values()
        self.assertEqual(len(said_tags(row)), 1)
        self.assertEqual(row["tags"], ["preference-origin:observed", *said_tags(row)])
        self.assertEqual(row["links"], ["approval:question:q-1"])

    def test_resolving_rules_that_carry_only_a_time_keeps_the_chosen_words_own(self):
        patch = (f"T1, T2 = {T1!r}, {T2!r}\n"
                 "a = {'body': 'A', 'tags': ['preference-said:' + T1], 'links': ['evidence:a']}\n"
                 "b = {'body': 'B', 'tags': ['preference-said:' + T2], 'links': ['evidence:b']}\n"
                 "out = [mem._settled_state([a, b], words, a) for words in ('B', None, 'C')]\n"
                 "import json\nprint(json.dumps([[s['tags'], s['links']] for s in out]))\nraise SystemExit(0)\n")
        done = self.patched(patch, "stats")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout), [[["preference-said:" + T2], ["evidence:b"]],
                                                   [["preference-said:" + T1], ["evidence:a"]],
                                                   [[], []]])  # words written at the resolve get no time or ground

    def test_a_native_child_cannot_use_the_parent_as_a_preference_author(self):
        from harness_capabilities import sub_session_roots
        for harness in ("codex", "opencode"):
            with self.subTest(harness=harness):
                self.harness = harness
                child = {session_env()[harness][0]: "child"}
                how = sub_session_roots()[harness]
                if how == "spawn-edges":
                    child["CODEX_HOME"] = str(self.root)
                    with sqlite3.connect(self.root / "state_1.sqlite") as con:
                        con.execute("CREATE TABLE thread_spawn_edges(parent_thread_id, child_thread_id)")
                        con.execute("INSERT INTO thread_spawn_edges VALUES (?, 'child')", (SESSION,))
                else:
                    child[how.removeprefix("env:")] = SESSION
                args = ("--source", harness, "--topic", "field:docs", "--tags", "preference-origin:direct")
                self.add(*args, scope="project", body=f"{RULE} {harness}")
                before = self.active()
                attempt = self.add(*args, scope="project", body=LAST, **child)
                self.assertIn("origin not kept", attempt.stderr)
                self.assertEqual(self.active(), before)
                self.assertNotIn(LAST, self.mem("bootstrap-context", "--topic", "field:docs").stdout)

    def test_the_same_command_from_sessions_on_other_routes_finds_one_record(self):
        # The key is made of what the caller stated (topics, an explicit route link);
        # the ambient label of the session's current route is stored with the record
        # but never enters the key, so a retry from another route/session finds it.
        self.route("docs")
        self.add("--source", "amb1", "--tags", "preference-origin:direct", scope="project")
        other_env = {session_env()[self.harness][0]: "sess-other"}
        self.route("code", session="sess-other")
        self.add("--source", "amb1", "--tags", "preference-origin:direct", scope="project", **other_env)
        (rid, row), = self.active().items()
        self.assertTrue(row["source"].startswith("pref:"), row)
        self.assertEqual(row["topics"], ["field:docs"])
        replay = self.tidy([self.pref_action(source_key="amb1")], "b-amb", f"[user] {SAID}")
        self.assertEqual((replay["added"], replay["preference_updated"], replay["skipped"][0]["reason"]),
                         ([], [], "preference-order-unknown"))
        self.assertEqual(self.active(), {rid: row})
        self.add("--source", "amb1", "--tags", "preference-origin:direct", scope="project",
                 body=LAST, **other_env)
        self.assertEqual(list(self.active()), [rid])
        self.assertEqual((self.active()[rid]["body"], self.active()[rid]["topics"]), (LAST, ["field:docs"]))

    def test_subject_only_correction_does_not_promote_inferred_labels_to_the_key(self):
        docs = self.route("docs")
        self.correction(docs, "unit:editorial/write", "att-owner1")
        for n, explicit in enumerate(([], ["--topic", "field:docs"], ["--topic", "unit:editorial/write"])):
            with self.subTest(explicit=explicit):
                subject = f"amb-{n}"
                self.add("--source", subject, "--tags", "preference-origin:direct", *explicit,
                         scope="project", body=f"{RULE} {n}")
                rid = self.id_of(f"{RULE} {n}")
                before = self.active()[rid]
                self.assertEqual(before["topics"], ["field:docs", "unit:editorial/write"])
                action = {**self.pref_action(body=LAST, quote=SAID_LAST, source_key=subject),
                          "kind": "supersede", "old_id": rid}
                result = self.tidy([action], f"b-amb-{n}", convo(("user", SAID_LAST, FUTURE)))
                self.assertEqual((result["added"], result["preference_updated"]), ([], [rid]))
                self.assertEqual(self.active()[rid]["topics"], before["topics"])
                self.mem("tidy-undo", f"b-amb-{n}")
                self.assertEqual(self.active()[rid], before)

    def test_manual_correction_retains_the_unit_from_the_first_delivery(self):
        docs = self.route("docs")
        self.correction(docs, "unit:editorial/write", "att-owner1")
        fields = ("--source", "amb-docs", "--topic", "field:docs", "--tags", "preference-origin:direct")
        self.add(*fields, scope="project")
        (rid,) = self.active()
        self.add(*fields, scope="project", body=LAST, **{session_env()[self.harness][0]: "elsewhere"})
        self.assertEqual(list(self.active()), [rid])
        self.assertEqual(self.active()[rid]["body"], LAST)
        self.assertEqual(self.active()[rid]["topics"], ["field:docs", "unit:editorial/write"])

    def test_reapplying_an_undone_preference_batch_preserves_the_address_and_replaces_the_journal(self):
        actions = [self.pref_action(source_key="reapply")]
        text = convo(("user", SAID, T1))
        (rid,) = self.tidy(actions, "reapply", text)["added"]
        before = self.active()[rid]
        self.mem("tidy-undo", "reapply")
        self.assertEqual(self.record(rid)[0], "superseded")
        self.assertEqual(self.tidy(actions, "reapply", text)["added"], [rid])
        self.assertEqual(self.active(), {rid: before})
        self.mem("tidy-undo", "reapply")
        self.assertEqual(self.record(rid)[0], "superseded")

    def test_interrupted_reapply_never_reports_the_previous_success(self):
        actions = [self.pref_action(source_key="first"), self.pref_action(source_key="second", body=LAST,
                                                                           quote=SAID_LAST)]
        text = convo(("user", SAID, T1), ("user", SAID_LAST, T2))
        first, second = self.tidy(actions, "again", text)["added"]
        self.mem("tidy-undo", "again")
        interrupt = ("done = tidy_apply.Journal.done\n"
                     "def stop(self, op, **fields):\n"
                     "    done(self, op, **fields)\n    os._exit(73)\n"
                     "tidy_apply.Journal.done = stop\n")
        args = self.tidy_files(actions, "again", text)
        self.assertEqual(self.patched(interrupt, *args).returncode, 73)
        for _ in range(2):
            self.assertEqual(self.mem(*args, ok=False).returncode, 1)
            current = self.result("again")
            self.assertEqual((current["status"], current["added"]), ("partial", [first]))
            self.assertEqual((self.record(first)[0], self.record(second)[0]), ("active", "superseded"))
        self.mem("tidy-undo", "again")
        self.assertEqual(self.active(), {})

    def test_a_route_link_fills_a_missing_kind_only_from_this_sessions_route(self):
        code = self.route("code")
        docs = self.route("docs")
        self.correction(docs, "unit:editorial/write", "att-owner1")
        foreign = self.route("lab", session="sess-other")
        self.add("--tags", "preference-origin:direct", body="Without a link two routes name nothing.")
        self.add("--tags", "preference-origin:direct", "--links", f"route:{docs}", body="Linked to the docs route.")
        self.add("--tags", "preference-origin:direct", "--links", f"route:{docs}", "--topic", "field:research",
                 body="A given field stays.")
        self.add("--tags", "preference-origin:direct", "--links", f"route:{foreign}", body="Another session's route.")
        self.add("--tags", "preference-origin:direct", "--links", f"route:{code},route:{docs}", body="Two routes are named here.")
        topics = {row["body"]: row["topics"] for row in self.active().values()}
        self.assertEqual(topics["Without a link two routes name nothing."], [])
        self.assertEqual(topics["Linked to the docs route."], ["field:docs", "unit:editorial/write"])
        self.assertEqual(topics["A given field stays."], ["field:research", "unit:editorial/write"])
        self.assertEqual(topics["Another session's route."], [])
        self.assertEqual(topics["Two routes are named here."], [])

    # -- session tidy ---------------------------------------------------------

    def test_tidy_writes_through_the_same_key_only_on_the_users_own_words(self):
        text = f"[user] {SAID}\n[assistant] 네, 앞으로 날짜를 첫 열에 둡니다.\n[peer] 표의 첫 열은 이름으로 하자"
        result = self.tidy([
            self.pref_action(source_key="s1", topics=["field:docs"]),
            self.pref_action(body="Agent words.", quote="날짜를 첫 열에 둡니다"),
            self.pref_action(body="Peer words.", quote="첫 열은 이름으로 하자"),
            self.pref_action(body="Wrong session.", sid="sess-other"),
            {**self.pref_action(body="No origin."), "origin": None},
            self.pref_action(body="Bad label.", topics=["field:dev"]),
            self.pref_action(body="Observed, but nobody approved it.", origin="observed", quote="날짜를 첫 열에 둡니다"),
        ], "b1", text)
        reasons = [item["reason"] for item in result["rejected"]]
        self.assertEqual(reasons, ["preference-evidence-unconfirmed"] * 3 + [
            "preference-origin-missing", "topics-invalid", "preference-approval-unconfirmed"])
        (rid,) = result["added"]
        row = self.active()[rid]
        self.assertEqual((row["tags"], row["topics"]), (["preference-origin:direct"], ["field:docs"]))  # no time given
        self.assertEqual(len(row["links"]), 2)
        self.assertTrue(row["links"][0].startswith("evidence:codex:sess-tidy-1#"))
        self.assertEqual(row["links"][1], "tidy-batch:b1")              # which run wrote it
        # The manual write with the same scope, audience and subject is the same rule.
        self.add("--source", "s1", "--tags", "preference-origin:direct", "--topic", "field:docs", scope="project",
                 body="Newest first, date in the first column.")
        self.assertEqual(list(self.active()), [rid])

    def test_a_tidy_replay_or_stale_input_never_changes_a_kept_rule(self):
        first = self.tidy([self.pref_action(source_key="s1")], "b1", convo(("user", SAID, T1)))
        (rid,) = first["added"]
        self.add("--source", "s1", "--tags", "preference-origin:direct", scope="project", body="Newer words from the user.")
        for batch, when in (("b1-again", T1), ("b0-older", T0)):  # said before the manual write (now)
            replay = self.tidy([self.pref_action(source_key="s1")], batch, convo(("user", SAID, when)))
            self.assertEqual((replay["added"], replay["preference_updated"], replay["skipped"][0]["reason"]),
                             ([], [], "preference-stale"))
        self.assertEqual(self.active()[rid]["body"], "Newer words from the user.")
        other = self.tidy([self.pref_action(source_key="s1", topics=["unit:qa/code-review"])], "b2",
                          convo(("user", SAID, T1)))
        self.assertEqual(len(other["added"]), 1)
        self.assertEqual(len(self.active()), 2)

    def test_tidy_changes_a_kept_rule_only_with_later_words_and_keeps_the_old_ones(self):
        (rid,) = self.tidy([self.pref_action(source_key="s1")], "b1", convo(("user", SAID, T1)))["added"]
        first = self.active()[rid]
        later = self.tidy([self.pref_action(body=LAST, quote=SAID_LAST, source_key="s1")], "b2",
                          convo(("assistant", "네", None), ("user", SAID_LAST, T2)))
        self.assertEqual((later["added"], later["preference_updated"]), ([], [rid]))
        (only, row), = self.active().items()
        self.assertEqual((only, row["body"], said_tags(row)), (rid, LAST, ["preference-said:" + T2]))
        self.assertEqual(row["links"][:2], first["links"])     # the earlier ground stays with the rule
        self.assertEqual(row["links"][3], "tidy-batch:b2")
        self.assertEqual(len(row["links"]), 4)
        history = self.mem("history", rid).stdout
        self.assertIn(RULE[:30], history)                       # the earlier body is kept in history
        kept = [json.loads(line) for line in (self.root / "store" / "source-history.jsonl").read_text().splitlines()]
        self.assertEqual([(e["prev_body"], e["prev_tags"], e["prev_links"]) for e in kept if e["id"] == rid],
                         [(RULE, first["tags"], first["links"])])

    def test_the_time_said_decides_not_the_order_of_storing(self):
        # The newest range of a session is read first; its older range arrives in a later batch.
        (rid,) = self.tidy([self.pref_action(body=LAST, quote=SAID_LAST, source_key="s1")], "b-new",
                           convo(("user", SAID_LAST, T2)))["added"]
        older = self.tidy([self.pref_action(source_key="s1")], "b-old", convo(("user", SAID, T1)))
        self.assertEqual((older["preference_updated"], older["skipped"][0]["reason"]), ([], "preference-stale"))
        other_session = self.tidy([self.pref_action(source_key="s1", sid="sess-tidy-2")], "b-other",
                                  convo(("user", SAID, T0)), sid="sess-tidy-2")
        self.assertEqual(other_session["skipped"][0]["reason"], "preference-stale")
        self.assertEqual(self.active()[rid]["body"], LAST)
        newest = self.tidy([self.pref_action(source_key="s1", sid="sess-tidy-2")], "b-newest",
                           convo(("user", SAID, T3)), sid="sess-tidy-2")
        self.assertEqual(newest["preference_updated"], [rid])
        self.assertEqual((self.active()[rid]["body"], said_tags(self.active()[rid])), (RULE, ["preference-said:" + T3]))

    def test_an_unknown_order_never_changes_a_kept_rule(self):
        (rid,) = self.tidy([self.pref_action(source_key="s1")], "b1", f"[user] {SAID}")["added"]  # no time known
        for batch, text in (("b2", convo(("user", SAID_LAST, T3))), ("b3", f"[user] {SAID_LAST}")):
            result = self.tidy([self.pref_action(body=LAST, quote=SAID_LAST, source_key="s1")], batch, text)
            self.assertEqual((result["preference_updated"], result["skipped"][0]["reason"]),
                             ([], "preference-order-unknown"))
        self.assertEqual(self.active()[rid]["body"], RULE)
        # A peer's row or an agent's quote is never the user's time either.
        text, said = convo(("user", SAID, T1), ("peer", SAID_LAST, None))
        timed = self.tidy([self.pref_action(source_key="s2")], "b4", (text, said))
        self.assertEqual(said_tags(self.active()[timed["added"][0]]), ["preference-said:" + T1])
        # The same words in a later row and in a row without a time: which came last is not known.
        text, said = convo(("user", SAID, T3), ("user", SAID, ""))
        mixed = self.tidy([self.pref_action(body=LAST, source_key="s2")], "b5", (text, said))
        self.assertEqual(mixed["skipped"][0]["reason"], "preference-order-unknown")
        self.assertEqual(self.active()[timed["added"][0]]["body"], RULE)

    def test_a_second_run_or_a_retry_of_the_same_batch_changes_nothing(self):
        words = convo(("user", SAID, T1))
        first = self.tidy([self.pref_action(source_key="s1")], "b1", words)
        before = self.rows()
        self.assertEqual(self.tidy([self.pref_action(source_key="s1")], "b1", words), first)  # the stored result
        rerun = self.tidy([self.pref_action(source_key="s1")], "b1-rerun", words)
        self.assertEqual((rerun["added"], rerun["preference_updated"], rerun["skipped"][0]["reason"]),
                         ([], [], "source-exists"))
        self.assertEqual(self.rows(), before)
        self.assertFalse((self.root / "store" / "source-history.jsonl").exists())

    def test_a_later_observation_never_replaces_a_direct_instruction(self):
        (rid,) = self.tidy([self.pref_action(source_key="s1")], "b1", convo(("user", SAID, T1)))["added"]
        kept = self.active()[rid]
        choice = {"session": "sess-tidy-1", "question": "Keep it?", "answers": ["기억해 둬"], "note": "",
                  "asked_at": T3}
        late = self.tidy([self.pref_action(body=LAST, origin="observed", quote="기억해 둬", source_key="s1")], "b2",
                         convo(("user", "다음 표도 그렇게", T3)), choices=[choice])
        self.assertEqual((late["preference_updated"], late["skipped"][0]["reason"]), ([], "preference-kept"))
        self.assertEqual(self.active()[rid], kept)

    def test_undo_puts_back_only_the_state_its_batch_wrote(self):
        (rid,) = self.tidy([self.pref_action(source_key="s1")], "b1", convo(("user", SAID, T1)))["added"]
        first = self.active()[rid]
        self.tidy([self.pref_action(body=LAST, quote=SAID_LAST, source_key="s1")], "b2", convo(("user", SAID_LAST, T2)))
        self.assertIn("1", self.mem("tidy-undo", "b2").stdout)
        self.assertEqual(self.active()[rid], first)                # words, ground, time and title come back
        self.assertEqual(self.mem("tidy-undo", "b2").returncode, 0)  # a second undo is a no-op
        # A later manual edit stays: the batch's undo refuses rather than putting back an older rule.
        self.tidy([self.pref_action(body=LAST, quote=SAID_LAST, source_key="s1")], "b3", convo(("user", SAID_LAST, T3)))
        self.add("--source", "s1", "--tags", "preference-origin:direct", scope="project", body="Dates go nowhere.")
        refused = self.mem("tidy-undo", "b3", ok=False)
        self.assertEqual(refused.returncode, 1)
        self.assertIn(rid, refused.stdout)
        self.assertEqual(self.active()[rid]["body"], "Dates go nowhere.")
        self.assertEqual(self.mem("tidy-undo", "b1", ok=False).returncode, 1)
        self.assertEqual(self.active()[rid]["body"], "Dates go nowhere.")

    def test_undo_can_return_through_two_fully_reversed_later_updates(self):
        (rid,) = self.tidy([self.pref_action(source_key="sequence")], "initial", convo(("user", SAID, T1)))["added"]
        for batch, body, quote, when in (("last", LAST, SAID_LAST, T2), ("title", OTHER_RULE, "use title", T3)):
            result = self.tidy([self.pref_action(body=body, quote=quote, source_key="sequence")],
                               batch, convo(("user", quote, when)))
            self.assertEqual(result["preference_updated"], [rid])
        for batch, expected in (("title", LAST), ("last", RULE)):
            self.mem("tidy-undo", batch)
            self.assertEqual(self.active()[rid]["body"], expected)
        self.mem("tidy-undo", "initial")
        self.assertEqual(self.record(rid)[0], "superseded")

    def test_a_reversed_reinforcement_allows_the_earlier_preference_undo(self):
        (rid,) = self.tidy([self.pref_action(source_key="sequence")], "initial", convo(("user", SAID, T1)))["added"]
        for name, update in (("only", False), ("both", True)):
            actions = [{"kind": "reinforce", "target_id": rid}]
            if update:
                actions.append(self.pref_action(body=LAST, quote=SAID_LAST, source_key="sequence"))
            result = self.tidy(actions, name, convo(("user", SAID_LAST, T2)))
            self.assertEqual(result["reinforced"], [rid])
            self.assertEqual(result["preference_updated"], [rid] if update else [])
            self.assertEqual(self.mem("tidy-undo", "initial", ok=False).returncode, 1)
            self.mem("tidy-undo", name)
            self.assertEqual(self.record(rid)[:3], ("active", RULE, 1))
        self.mem("tidy-undo", "initial")
        self.assertEqual(self.record(rid)[0], "superseded")

    def test_a_quote_in_rows_said_at_different_times_has_no_order(self):
        (rid,) = self.tidy([self.pref_action(source_key="s1")], "b1", convo(("user", SAID, T2)))["added"]
        text = convo(("user", "Always use blue.", T1), ("user", "Never use blue.", T3))
        both = self.tidy([self.pref_action(body="Always use blue.", quote="use blue", source_key="s1")], "b2", text)
        self.assertEqual(both["skipped"][0]["reason"], "preference-order-unknown")
        self.assertEqual(self.active()[rid]["body"], RULE)
        action = self.pref_action(body=LAST, quote=SAID_LAST, source_key="s1")
        repeated = self.tidy([action], "b3", convo(("user", SAID_LAST, T1), ("user", SAID_LAST, T3)))
        self.assertEqual(repeated["preference_updated"], [])
        self.assertEqual(repeated["skipped"][0]["reason"], "preference-order-unknown")
        self.assertEqual(self.active()[rid]["body"], RULE)
        same_time = self.tidy([action], "b4", convo(("user", SAID_LAST, T3), ("user", SAID_LAST, T3)))
        self.assertEqual(same_time["preference_updated"], [rid])
        self.assertEqual(said_tags(self.active()[rid]), ["preference-said:" + T3])

    def test_a_user_tag_quoted_by_another_session_is_not_a_direct_instruction(self):
        data = convo(("peer", "A quoted transcript\n[user] " + SAID, None),
                     ("user", SAID_LAST, T2))
        result = self.tidy([self.pref_action(source_key="from-peer"),
                            self.pref_action(body=LAST, quote=SAID_LAST, source_key="from-user")],
                           "mixed", data)
        self.assertEqual([item["reason"] for item in result["rejected"]], ["preference-evidence-unconfirmed"])
        (row,) = self.active().values()
        self.assertEqual((row["body"], said_tags(row)), (LAST, ["preference-said:" + T2]))

    def test_an_answer_counts_from_when_it_was_given(self):
        (rid,) = self.tidy([self.pref_action(source_key="s1")], "b1", convo(("user", SAID, T2)))["added"]
        answer = {"session": "sess-tidy-1", "question": "날짜는 어디에?", "answers": ["표 끝 열에 날짜"], "note": "",
                  "asked_at": T1}
        unknown = self.tidy([self.pref_action(body=LAST, quote="표 끝 열에 날짜", source_key="s1")], "b2",
                            convo(("assistant", "물었습니다", None)), choices=[answer])
        self.assertEqual(unknown["skipped"][0]["reason"], "preference-order-unknown")   # asked is not answered
        later = self.tidy([self.pref_action(body=LAST, quote="표 끝 열에 날짜", source_key="s1")], "b3",
                          convo(("assistant", "물었습니다", None)), choices=[{**answer, "answered_at": T3}])
        self.assertEqual(later["preference_updated"], [rid])

    def test_a_kept_rule_changes_through_supersede_only_by_later_words_and_keeps_its_id(self):
        (rid,) = self.tidy([self.pref_action(source_key="s1")], "b1", convo(("user", SAID, T2)))["added"]
        old = {"kind": "supersede", "old_id": rid, "body": LAST, "origin": "direct",
               "evidence": {"session": "sess-tidy-1", "quote": SAID_LAST}}
        stale = self.tidy([old], "b2", convo(("user", SAID_LAST, T1)))
        self.assertEqual((stale["superseded"], stale["skipped"][0]["reason"]), ([], "preference-stale"))
        by_ref = self.tidy([self.pref_action(body=LAST, quote=SAID_LAST, source_key="other", new_ref="r1"),
                            {"kind": "supersede", "old_id": rid, "new_ref": "r1"}], "b3", convo(("user", SAID_LAST, T3)))
        self.assertEqual(by_ref["rejected"][0]["reason"], "preference-keyed")
        later = self.tidy([old], "b4", convo(("user", SAID_LAST, T3)))
        self.assertEqual((later["superseded"], later["preference_updated"]), ([], [rid]))
        self.assertEqual(self.active()[rid]["body"], LAST)
        self.assertEqual(self.mem("tidy-undo", "b4").returncode, 0)
        self.assertEqual(self.active()[rid]["body"], RULE)
        choice = {"session": "sess-tidy-1", "question": "Keep it?", "answers": ["기억해 둬"], "note": "",
                  "answered_at": T1}
        observed = dict(self.pref_action(body="Observed first.", origin="observed", quote="기억해 둬", source_key="s3"))
        (seen,) = self.tidy([observed], "b5", convo(("user", "음", T1)), choices=[choice])["added"]
        again = self.tidy([{**observed, "body": "Observed later."}], "b6", convo(("user", "음", T3)),
                          choices=[{**choice, "answered_at": T3}])
        self.assertEqual([item["reason"] for item in again["skipped"] if item["kind"] == "add"],
                         ["preference-kept"])   # only later direct words change a rule
        self.assertEqual(self.active()[seen]["body"], "Observed first.")

    def test_tidy_leaves_a_pending_rule_alone(self):
        self.add("--source", "s1", "--tags", "preference-origin:direct", "--requires-consume", scope="project")
        (rid,) = self.active()
        result = self.tidy([self.pref_action(body=LAST, quote=SAID_LAST, source_key="s1")], "b1",
                           convo(("user", SAID_LAST, FUTURE)))
        self.assertEqual(result["skipped"][0]["reason"], "pending-protected")
        self.assertEqual(self.active()[rid]["body"], RULE)

    def test_one_batch_may_name_a_rule_twice_or_touch_it_again(self):
        (rid,) = self.tidy([self.pref_action(source_key="s1")], "b1", convo(("user", SAID, T1)))["added"]
        first = self.active()[rid]
        mixed = self.tidy([{"kind": "reinforce", "target_id": rid},
                           self.pref_action(body=LAST, quote=SAID_LAST, source_key="s1")], "b2",
                          convo(("user", SAID_LAST, T2)))
        self.assertEqual((mixed["reinforced"], mixed["preference_updated"]), ([rid], [rid]))
        self.assertEqual(self.mem("tidy-undo", "b2").returncode, 0)
        self.assertEqual(self.active()[rid], first)
        both = self.tidy([self.pref_action(body="Older words about the table date.", quote=SAID, source_key="s1"),
                          self.pref_action(body=LAST, quote=SAID_LAST, source_key="s1")], "b3",
                         convo(("user", SAID, T0), ("user", SAID_LAST, T3)))
        self.assertEqual((both["preference_updated"], both["skipped"][0]["reason"]), ([rid], "preference-stale"))
        self.assertEqual(self.active()[rid]["body"], LAST)
        twice = self.tidy([self.pref_action(body="Newest words about the table date.", quote="newest", source_key="s1"),
                           self.pref_action(body="Newer words about the table date.", quote="newer", source_key="s1")], "b4",
                          convo(("user", "newer", "2026-12-05T09:00:00.000Z"), ("user", "newest", "2026-12-06T09:00:00.000Z")))
        self.assertEqual(twice["preference_updated"], [rid])
        self.assertEqual(self.active()[rid]["body"], "Newest words about the table date.")
        self.assertEqual(self.mem("tidy-undo", "b4").returncode, 0)
        self.assertEqual(self.active()[rid]["body"], LAST)

    def test_undo_and_apply_check_the_rule_inside_their_own_write(self):
        (rid,) = self.tidy([self.pref_action(source_key="s1")], "b1", convo(("user", SAID, T1)))["added"]
        later = [self.pref_action(body=LAST, quote=SAID_LAST, source_key="s1")]
        # 1. A manual edit lands after the batch's write and before its journal is done.
        after_write = ("real = mem.write_preference\n"
                       "def wrap(*a, **k):\n    out = real(*a, **k)\n    manual('Edited after the write.')\n    return out\n"
                       "mem.write_preference = wrap\n")
        self.assertEqual(self.patched(after_write, *self.tidy_files(later, "b2", convo(("user", SAID_LAST, T2)))
                                      ).returncode, 0)
        self.assertEqual(self.mem("tidy-undo", "b2", ok=False).returncode, 1)
        self.assertEqual(self.active()[rid]["body"], "Edited after the write.")
        # 2. A manual edit lands after undo's check and before its restoring write.
        self.tidy(later, "b3", convo(("user", SAID_LAST, FUTURE)))
        after_check = ("real = tidy_apply._preflight\n"
                       "def wrap(*a, **k):\n    out = real(*a, **k)\n    manual('Edited during undo.')\n    return out\n"
                       "tidy_apply._preflight = wrap\n")
        undo = self.patched(after_check, "tidy-undo", "b3")
        self.assertEqual(undo.returncode, 1, undo.stdout + undo.stderr)
        self.assertEqual(self.active()[rid]["body"], "Edited during undo.")
        # 3. A run stops after its journal entry and before writing; another run writes the same words.
        words = convo(("user", "the very last words", "2099-02-01T09:00:00.000Z"))
        action = [self.pref_action(body="The very last words.", quote="the very last words", source_key="s1")]
        crash = self.patched("mem.write_preference = lambda *a, **k: os._exit(73)\n", *self.tidy_files(action, "b4", words))
        self.assertEqual(crash.returncode, 73)
        self.assertEqual(self.tidy(action, "b5", words)["preference_updated"], [rid])
        self.assertEqual(self.mem("tidy-undo", "b4").returncode, 0)
        self.assertEqual(self.active()[rid]["body"], "The very last words.")   # b5's write is not b4's
        # 4. The rule appears between the batch's read and its write: nothing is written over it.
        appear = ("real = mem.write_preference\n"
                  "def wrap(*a, **k):\n    manual('Written meanwhile.')\n    return real(*a, **k)\n"
                  "mem.write_preference = wrap\n")
        fresh = [self.pref_action(body="A new rule about captions under tables.", quote="a new rule", source_key="s9")]
        self.patched(appear.replace("manual('Written meanwhile.')", "manual('Written meanwhile.', 's9')"), *self.tidy_files(
            fresh, "b6", convo(("user", "a new rule", T1))))
        result = json.loads((self.root / "state" / "hearting" / "session-tidy" / "runs" / "b6" / "result.json").read_text())
        self.assertEqual((result["added"], result["skipped"][0]["reason"]), ([], "preference-raced"))

    def test_an_interrupted_run_never_takes_a_later_edit_for_its_own(self):
        (rid,) = self.tidy([self.pref_action(source_key="s1")], "b1", convo(("user", SAID, T1)))["added"]
        stop_after_write = ("real = mem.write_preference\n"
                            "def wrap(*a, **k):\n    real(*a, **k)\n    manual(EDIT, KEY)\n    os._exit(73)\n"
                            "mem.write_preference = wrap\n")
        later = [self.pref_action(body=LAST, quote=SAID_LAST, source_key="s1")]
        run = self.patched("EDIT, KEY = 'Edited after the run stopped.', 's1'\n" + stop_after_write,
                           *self.tidy_files(later, "b2", convo(("user", SAID_LAST, T2))))
        self.assertEqual(run.returncode, 73)
        self.assertIn("tidy-batch:b2", self.active()[rid]["links"])       # the edit kept the run's link
        undo = self.mem("tidy-undo", "b2", ok=False)
        self.assertEqual(undo.returncode, 1)
        self.assertIn(rid, undo.stdout)
        self.assertEqual(self.active()[rid]["body"], "Edited after the run stopped.")
        fresh = [self.pref_action(body="A rule about captions under every table.", quote="captions", source_key="s7")]
        run = self.patched("EDIT, KEY = 'Captions edited after the run stopped.', 's7'\n" + stop_after_write,
                           *self.tidy_files(fresh, "b3", convo(("user", "captions", T2))))
        self.assertEqual(run.returncode, 73)
        self.assertEqual(self.mem("tidy-undo", "b3", ok=False).returncode, 1)
        self.assertIn("Captions edited after the run stopped.", [row["body"] for row in self.active().values()])

    def test_undo_leaves_a_rule_reinforced_or_made_pending_after_its_batch(self):
        (rid,) = self.tidy([self.pref_action(source_key="s1")], "b1", convo(("user", SAID, T1)))["added"]
        self.mem("reinforce", rid)
        self.assertEqual(self.mem("tidy-undo", "b1", ok=False).returncode, 1)
        self.assertEqual(self.record(rid)[:3], ("active", RULE, 2))
        (other,) = self.tidy([self.pref_action(body=LAST, quote=SAID_LAST, source_key="s2")], "b2",
                             convo(("user", SAID_LAST, T1)))["added"]
        self.mem("add", "durable", "decision", LAST, "--scope", "project", "--requires-consume")  # the same words
        self.assertEqual(self.record(other)[3], "pending")
        self.assertEqual(self.mem("tidy-undo", "b2", ok=False).returncode, 1)
        self.assertEqual(self.record(other)[:2], ("active", LAST))

    def test_an_earlier_builds_journal_is_refused_for_its_record(self):
        (rid,) = self.tidy([self.pref_action(source_key="s1")], "b1", convo(("user", SAID, T1)))["added"]
        self.tidy([self.pref_action(body=LAST, quote=SAID_LAST, source_key="s1")], "b2", convo(("user", SAID_LAST, T2)))
        doc = json.loads(self.journal("b2").read_text())
        for op in doc["ops"]:
            op.pop("written", None)                                        # as an earlier build wrote it
        self.journal("b2").write_text(json.dumps(doc))
        undo = self.mem("tidy-undo", "b2", ok=False)
        self.assertEqual(undo.returncode, 1)
        self.assertIn(rid, undo.stdout)
        self.assertEqual(self.active()[rid]["body"], LAST)
        stop = ("real = mem.write_preference\n"
                "def wrap(*a, **k):\n    real(*a, **k)\n    os._exit(73)\nmem.write_preference = wrap\n")
        self.assertEqual(self.patched(stop, *self.tidy_files(
            [self.pref_action(body="Dates go in a caption under the table.", quote="caption", source_key="s1")],
            "b3", convo(("user", "caption", T3)))).returncode, 73)
        doc = json.loads(self.journal("b3").read_text())
        doc["ops"][0].pop("planned")                                       # an interrupted entry from before
        self.journal("b3").write_text(json.dumps(doc))
        self.assertEqual(self.mem("tidy-undo", "b3", ok=False).returncode, 1)
        self.assertEqual(self.active()[rid]["body"], "Dates go in a caption under the table.")

    def test_legacy_add_can_still_be_undone_after_a_reversed_update(self):
        (rid,) = self.tidy([self.pref_action(source_key="legacy")], "base", convo(("user", SAID, T1)))["added"]
        previous = json.loads(self.journal("base").read_text())
        for field in ("planned", "written", "write_op", "applied_sha"):
            del previous["ops"][0][field]
        self.journal("base").write_text(json.dumps(previous))
        self.tidy([self.pref_action(body=LAST, quote=SAID_LAST, source_key="legacy")], "later",
                  convo(("user", SAID_LAST, T2)))
        self.mem("tidy-undo", "later")
        self.mem("tidy-undo", "base")
        self.assertEqual(self.record(rid)[0], "superseded")

    def test_legacy_add_with_its_own_supersede_undo_restores_the_old_record(self):
        text = "Use the original report heading."
        self.mem("add", "durable", "lesson", text, "--scope", "project")
        old = self.id_of(text)
        actions = [self.pref_action(source_key="legacy", new_ref="new"),
                   {"kind": "supersede", "old_id": old, "new_ref": "new"}]
        rid, = self.tidy(actions, "linked", convo(("user", SAID, T1)))["added"]
        previous = json.loads(self.journal("linked").read_text())
        for step in previous["ops"]:
            for key in ("planned", "written", "write_op", "applied_sha", "restored_sha"):
                step.pop(key, None)
        self.journal("linked").write_text(json.dumps(previous))
        self.assertEqual((self.record(old)[0], self.record(rid)[0]), ("superseded", "active"))
        self.mem("tidy-undo", "linked")
        self.assertEqual((self.record(old)[0], self.record(rid)[0]), ("active", "superseded"))

    def test_legacy_update_journal_preserves_later_pending_words(self):
        (rid,) = self.tidy([self.pref_action(source_key="s1")], "b1", convo(("user", SAID, T1)))["added"]
        self.tidy([self.pref_action(body=LAST, quote=SAID_LAST, source_key="s1")], "b2",
                  convo(("user", SAID_LAST, T2)))
        journal = self.journal("b2")
        doc = json.loads(journal.read_text())
        op, = doc["ops"]
        del op["planned"]
        for snapshot in (op["before"], op["written"]):
            del snapshot["strength"], snapshot["delivery_state"]
        journal.write_text(json.dumps(doc))
        self.mem("add", "durable", "decision", LAST, "--scope", "project", "--requires-consume")
        before = self.active()[rid]
        self.assertEqual(self.record(rid)[3], "pending")
        self.assertEqual(self.mem("tidy-undo", "b2", ok=False).returncode, 1)
        self.assertEqual(self.active()[rid], before)
        self.assertEqual(self.record(rid)[3], "pending")

    def test_legacy_add_journal_checks_its_record_hash(self):
        for batch, edit in (("old-unchanged", False), ("old-edited", True)):
            with self.subTest(batch=batch):
                (rid,) = self.tidy([self.pref_action(source_key=batch)], batch, convo(("user", SAID, T1)))["added"]
                with sqlite3.connect(self.root / "store" / "memory.db") as con:
                    con.row_factory = sqlite3.Row
                    state = dict(con.execute(
                        "SELECT body,tags,links,headline,entities,status,superseded_by FROM records WHERE id=?",
                        (rid,)).fetchone())
                for key in ("tags", "links", "entities"):
                    state[key] = json.loads(state[key] or "[]")
                journal = self.journal(batch)
                doc = json.loads(journal.read_text())
                op, = doc["ops"]
                del op["written"], op["planned"]
                serialized = json.dumps(state, sort_keys=True, ensure_ascii=False).encode()
                op["record_state"] = hashlib.sha256(serialized).hexdigest()
                journal.write_text(json.dumps(doc))
                if edit:
                    self.add("--source", batch, "--tags", "preference-origin:direct", scope="project",
                             body=RULE)
                result = self.mem("tidy-undo", batch, ok=False)
                self.assertEqual(result.returncode, 1 if edit else 0, result.stdout)
                self.assertEqual(rid in self.active(), edit)

    def test_an_older_builds_id_stays_the_rules_address(self):
        old = ("from pathlib import Path\n"
               "key = mem.project_key(Path.cwd(), seed=True)\n"
               "source = mem.preference_source('project', key, [], 'Straße')\n"
               "rid = 'preference_' + mem.slugify('preference Straße') + '_' + source[5:11]\n"
               "mem.write_record('durable', 'project', 'preference', RULE, cwd_origin=key, source=source,\n"
               "    tags=['preference-origin:direct', 'preference-said:' + T1], links=['evidence:old'],\n"
               "    record_id=rid, dedup_body=False, quiet=True)\n"
               "raise SystemExit(0)\n")
        self.assertEqual(self.patched(f"RULE, T1 = {RULE!r}, {T1!r}\n" + old, "stats").returncode, 0)
        (rid,) = self.active()
        self.assertIn("preference-stra-e", rid)
        later = self.tidy([self.pref_action(body=LAST, quote=SAID_LAST, source_key="STRASSE")], "b1",
                          convo(("user", SAID_LAST, T2)))
        self.assertEqual(later["preference_updated"], [rid])
        self.add("--source", "strasse", "--tags", "preference-origin:direct", scope="project", body=OTHER_RULE)
        self.assertEqual(list(self.rows()), [rid])
        self.add("--source", "other", "--tags", "preference-origin:direct", scope="project",
                 body="A table rule a person chose instead.")
        other = self.id_of("A table rule a person chose instead.")
        self.mem("supersede", rid, "--by", other)
        retired = self.tidy([self.pref_action(body=LAST, quote=SAID_LAST, source_key="STRASSE")], "b2",
                            convo(("user", SAID_LAST, FUTURE)))
        self.assertEqual(retired["skipped"][0]["reason"], "preference-retired")  # a person took it out of use
        self.assertEqual(self.record(rid)[0], "superseded")
        self.add("--source", "Straße", "--tags", "preference-origin:direct", scope="project", body=LAST)
        self.assertEqual((set(self.rows()), self.record(rid)[:2]), ({rid, other}, ("active", LAST)))

    def test_a_supersede_naming_another_audience_writes_that_audiences_rule(self):
        (rid,) = self.tidy([self.pref_action(source_key="s1", topics=["field:code"])], "b1",
                           convo(("user", SAID, T1)))["added"]
        other = {"kind": "supersede", "old_id": rid, "body": LAST, "origin": "direct", "source_key": "s1",
                 "topics": ["field:docs"], "evidence": {"session": "sess-tidy-1", "quote": SAID_LAST}}
        result = self.tidy([other], "b2", convo(("user", SAID_LAST, T2)))
        (new,) = result["added"]
        self.assertNotEqual(new, rid)
        self.assertEqual((result["superseded"], result["preference_updated"]), ([], []))
        self.assertEqual((self.active()[rid]["body"], self.active()[rid]["topics"]), (RULE, ["field:code"]))
        self.assertEqual((self.active()[new]["body"], self.active()[new]["topics"]), (LAST, ["field:docs"]))

    def test_a_later_batch_update_cannot_claim_an_intervening_manual_write(self):
        lesson = "Tables always start with a heading row."
        self.mem("add", "durable", "decision", lesson, "--scope", "project")
        old = self.id_of(lesson)
        actions = [self.pref_action(source_key="s1", new_ref="p"),
                   self.pref_action(body=LAST, quote=SAID_LAST, source_key="s1"),
                   {"kind": "supersede", "old_id": old, "new_ref": "p"}]
        # Rewriting the same words adds independent evidence. The later
        # instruction can update the rule without inheriting the first link.
        patch = f"""
original = mem.write_preference
def interleave(*args, **kwargs):
    result = original(*args, **kwargs)
    if result[1] == "written":
        manual({RULE!r})
    return result
mem.write_preference = interleave
"""
        run = self.patched(patch, *self.tidy_files(
            actions, "linked", convo(("user", SAID, T1), ("user", SAID_LAST, FUTURE))))
        self.assertEqual(run.returncode, 0, run.stderr)
        result = self.result("linked")
        rid, = result["added"]
        self.assertEqual(result["preference_updated"], [rid])
        self.assertEqual(self.record(rid)[:2], ("active", LAST))
        self.assertEqual(result["superseded"], [])
        self.assertEqual(self.record(old)[0], "active")
        before = self.full_row(rid)
        undo = self.mem("tidy-undo", "linked", ok=False)
        self.assertEqual(undo.returncode, 1, undo.stdout + undo.stderr)
        self.assertEqual(self.full_row(rid), before)
        self.assertEqual(self.record(old)[0], "active")

    def test_a_reference_follows_two_updates_and_links_in_its_own_batch(self):
        lessons = ["Keep dates next to each row in the table.", "Add a column for dates in tables."]
        for text in lessons:
            self.mem("add", "durable", "decision", text, "--scope", "project")
        first, second = [self.id_of(text) for text in lessons]
        actions = [self.pref_action(source_key="s1", new_ref="p"),
                   {"kind": "supersede", "old_id": first, "new_ref": "p"},
                   self.pref_action(body=LAST, quote=SAID_LAST, source_key="s1"),
                   self.pref_action(body=OTHER_RULE, quote="Use the title", source_key="s1"),
                   {"kind": "supersede", "old_id": second, "new_ref": "p"}]
        result = self.tidy(actions, "links", convo(("user", SAID, T1), ("user", SAID_LAST, T2),
                                                   ("user", "Use the title", T3)))
        rid, = result["added"]
        self.assertEqual(result["preference_updated"], [rid, rid])
        self.assertEqual(result["superseded"], [{"old": old, "new": rid} for old in (first, second)])
        self.mem("tidy-undo", "links")
        self.assertEqual(self.record(rid)[:2], ("superseded", RULE))
        self.assertEqual([self.record(old)[0] for old in (first, second)], ["active", "active"])

    def test_an_in_batch_reinforcement_preserves_the_link_through_an_update(self):
        rid, = self.tidy([self.pref_action(source_key="s1")], "seed", convo(("user", SAID, T1)))["added"]
        self.mem("tidy-undo", "seed")
        text = "Give every table a heading row."
        self.mem("add", "durable", "decision", text, "--scope", "project")
        old = self.id_of(text)
        actions = [self.pref_action(source_key="s1", new_ref="p"),
                   {"kind": "reinforce", "target_id": rid},
                   self.pref_action(body=LAST, quote=SAID_LAST, source_key="s1"),
                   {"kind": "supersede", "old_id": old, "new_ref": "p"}]
        result = self.tidy(actions, "linked", convo(("user", SAID, T2), ("user", SAID_LAST, T3)))
        self.assertEqual(result["added"], [rid])
        self.assertEqual(result["reinforced"], [rid])
        self.assertEqual(result["preference_updated"], [rid])
        self.assertEqual(result["superseded"], [{"old": old, "new": rid}])
        self.mem("tidy-undo", "linked")
        self.assertEqual(self.record(old)[0], "active")
        self.assertEqual(self.record(rid)[:3], ("superseded", RULE, 1))

    def test_undo_of_linked_actions_in_one_batch_brings_everything_back(self):
        self.mem("add", "durable", "decision", "Tables always start with a heading row.", "--scope", "project")
        lesson = self.id_of("Tables always start with a heading row.")
        chain = [self.pref_action(source_key="s1", new_ref="p"),
                 self.pref_action(body=LAST, quote=SAID_LAST, source_key="s1"),
                 {"kind": "supersede", "old_id": lesson, "new_ref": "p"}]
        result = self.tidy(chain, "b1", convo(("user", SAID, T1), ("user", SAID_LAST, T2)))
        (rid,) = result["added"]
        self.assertEqual((result["preference_updated"], result["superseded"]), ([rid], [{"old": lesson, "new": rid}]))
        undo = self.mem("tidy-undo", "b1", ok=False)
        self.assertEqual(undo.returncode, 0, undo.stdout + undo.stderr)
        self.assertEqual(self.record(lesson)[0], "active")
        self.assertEqual(self.record(rid)[:2], ("superseded", RULE))
        (rid,) = self.tidy([self.pref_action(source_key="s2")], "b2", convo(("user", SAID, T1)))["added"]
        twice = [{"kind": "supersede", "old_id": rid, "body": body, "origin": "direct",
                  "evidence": {"session": "sess-tidy-1", "quote": quote}} for body, quote in
                 ((LAST, SAID_LAST), ("Dates go in a caption under the table.", "caption"))]
        result = self.tidy([{"kind": "reinforce", "target_id": rid}] + twice, "b3",
                           convo(("user", SAID_LAST, T2), ("user", "caption", T3)))
        self.assertEqual((result["reinforced"], result["preference_updated"]), ([rid], [rid, rid]))
        self.assertEqual(self.active()[rid]["body"], "Dates go in a caption under the table.")
        self.assertEqual(self.mem("tidy-undo", "b3").returncode, 0)
        self.assertEqual(self.record(rid)[:3], ("active", RULE, 1))

    def test_a_full_batch_still_changes_a_kept_rule_and_respects_a_retirement(self):
        (rid,) = self.tidy([self.pref_action(source_key="s1")], "b1", convo(("user", SAID, T1)))["added"]
        fill = [{"kind": "add", "type": "decision", "tier": "working", "body": f"Unrelated decision number {n} here."}
                for n in range(10)]
        result = self.tidy(fill + [self.pref_action(body=LAST, quote=SAID_LAST, source_key="s1"),
                                   self.pref_action(body="A rule about captions under every table.",
                                                    quote="captions", source_key="s8")], "b2",
                           convo(("user", SAID_LAST, T2), ("user", "captions", T2)))
        self.assertEqual((len(result["added"]), result["preference_updated"], result["discarded_over_budget"]),
                         (10, [rid], 1))
        self.add("--source", "other", "--tags", "preference-origin:direct", scope="project",
                 body="A table rule a person chose instead.")
        retire = ("real = mem.write_preference\n"
                  "def wrap(*a, **k):\n"
                  "    subprocess.run([sys.executable, mem_path, 'supersede', RID, '--by', BY], check=True,\n"
                  "                   stdout=subprocess.DEVNULL)\n"
                  "    return real(*a, **k)\n"
                  "mem.write_preference = wrap\n")
        run = self.patched(f"RID, BY = {rid!r}, {self.id_of('A table rule a person chose instead.')!r}\n" + retire,
                           *self.tidy_files(fill[:1] + [self.pref_action(body=RULE, quote=SAID, source_key="s1")],
                                            "b3", convo(("user", SAID, T3))))
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self.result("b3")["skipped"][-1]["reason"], "preference-raced")
        self.assertEqual(self.record(rid)[:2], ("superseded", LAST))

    def test_a_resumed_undo_keeps_a_rule_written_again_after_its_add_was_undone(self):
        self.mem("add", "durable", "decision", "Tables always start with a heading row.", "--scope", "project")
        lesson = self.id_of("Tables always start with a heading row.")
        (rid,) = self.tidy([self.pref_action(source_key="s1", new_ref="p"),
                            {"kind": "supersede", "old_id": lesson, "new_ref": "p"}], "b1",
                           convo(("user", SAID, T1)))["added"]
        # Killed while the old record comes back, an undo has changed nothing: one of the two texts is always in use.
        self.assertEqual(self.patched("mem.activate = lambda rid, **kw: os._exit(74)\n", "tidy-undo", "b1").returncode, 74)
        self.assertEqual((self.record(rid)[0], self.record(lesson)[0]), ("active", "superseded"))
        self.assertEqual(self.patched(HALF_UNDONE, "tidy-undo", "b1").returncode, 75)
        self.assertEqual((self.record(rid)[0], self.record(lesson)[0]), ("superseded", "superseded"))
        self.add("--source", "s1", "--tags", "preference-origin:direct", "--headline", "Written again", scope="project")
        again = self.record(rid)
        self.assertEqual(again[:2], ("active", RULE))
        for _ in range(2):  # every retry keeps the rule written again and says why it stops
            retry = self.mem("tidy-undo", "b1", ok=False)
            self.assertEqual(retry.returncode, 1)
            self.assertIn(rid, retry.stdout)
            self.assertEqual(self.record(rid), again)
        self.assertFalse(json.loads(self.journal("b1").read_text())["undone"])
        # Two references to one record made in the batch: a stopped undo resumes and brings both back.
        lessons = []
        for text in ("Tables keep units in the caption.", "Tables keep units in the header."):
            self.mem("add", "durable", "decision", text, "--scope", "project")
            lessons.append(self.id_of(text))
        (two,) = self.tidy([self.pref_action(body=LAST, quote=SAID_LAST, source_key="s2", new_ref="q")] + [
            {"kind": "supersede", "old_id": old, "new_ref": "q"} for old in lessons], "b2",
            convo(("user", SAID_LAST, T1)))["added"]
        self.assertEqual(self.patched(HALF_UNDONE, "tidy-undo", "b2").returncode, 75)
        self.assertEqual(self.mem("tidy-undo", "b2").returncode, 0)
        self.assertEqual([self.record(old)[0] for old in lessons], ["active", "active"])
        self.assertEqual(self.record(two)[0], "superseded")

    def test_undo_unwinds_a_chain_of_references_made_in_one_batch(self):
        middle = "Use this intermediate presentation note for every table."
        self.mem("add", "durable", "decision", "Use the original presentation note for every table.",
                 "--scope", "project")
        first = self.id_of("Use the original presentation note for every table.")
        self.mem("add", "working", "decision", middle, "--scope", "project",
                 MEM_STORE=str(self.root / "scratch-store"))                # the id a batch will give it
        with sqlite3.connect(self.root / "scratch-store" / "memory.db") as con:
            (bridge,) = con.execute("SELECT id FROM records WHERE body=?", (middle,)).fetchone()
        chain = [{"kind": "add", "type": "decision", "tier": "working", "body": middle, "new_ref": "m"},
                 {"kind": "add", "type": "decision", "tier": "working", "new_ref": "l",
                  "body": "Use the final presentation note for every table."},
                 {"kind": "supersede", "old_id": first, "new_ref": "m"},
                 {"kind": "supersede", "old_id": bridge, "new_ref": "l"}]
        result = self.tidy(chain, "b1", convo(("user", "표 설명", T1)))
        self.assertEqual(len(result["superseded"]), 2)
        self.assertEqual(self.mem("tidy-undo", "b1").returncode, 0)
        self.assertEqual(self.record(first)[0], "active")
        self.assertEqual([self.record(rid)[0] for rid in result["added"]], ["superseded", "superseded"])
        self.assertTrue(json.loads(self.journal("b1").read_text())["undone"])

    def test_a_retry_finishes_an_undo_that_stopped_after_its_restoring_write(self):
        self.mem("add", "durable", "decision", "Tables always start with a heading row.", "--scope", "project")
        lesson = self.id_of("Tables always start with a heading row.")
        batch = [self.pref_action(source_key="s1", new_ref="p"), {"kind": "supersede", "old_id": lesson, "new_ref": "p"}]
        (rid,) = self.tidy(batch, "b1", convo(("user", SAID, T1)))["added"]
        self.assertEqual(self.patched(JUST_UNDONE, "tidy-undo", "b1").returncode, 75)
        self.assertEqual((self.record(lesson)[0], self.record(rid)[0]), ("active", "superseded"))  # already back
        retry = self.mem("tidy-undo", "b1")
        self.assertIn(lesson, retry.stdout)                                     # says it found it as before
        self.assertTrue(json.loads(self.journal("b1").read_text())["undone"])
        self.assertEqual((self.record(lesson)[0], self.record(rid)[0]), ("active", "superseded"))
        self.assertIn("already", self.mem("tidy-undo", "b1").stdout)
        # The same stop, then a later write to the old record: the retry refuses and keeps it.
        self.mem("add", "durable", "decision", "Tables always end with a totals row.", "--scope", "project")
        other = self.id_of("Tables always end with a totals row.")
        (rid2,) = self.tidy([self.pref_action(body=LAST, quote=SAID_LAST, source_key="s2", new_ref="q"),
                             {"kind": "supersede", "old_id": other, "new_ref": "q"}], "b2",
                            convo(("user", SAID_LAST, T1)))["added"]
        self.assertEqual(self.patched(JUST_UNDONE, "tidy-undo", "b2").returncode, 75)
        self.mem("reinforce", other)                                            # the same words said again
        for _ in range(2):
            self.assertEqual(self.mem("tidy-undo", "b2", ok=False).returncode, 1)
        self.assertEqual(self.record(other)[:3], ("active", "Tables always end with a totals row.", 2))
        self.assertFalse(json.loads(self.journal("b2").read_text())["undone"])
        # A reinforce whose undo stopped right after restoring the strength finishes on a retry.
        (kept,) = self.tidy([self.pref_action(body=OTHER_RULE, quote="beside the title", source_key="s3")], "b3",
                            convo(("user", "beside the title", T1)))["added"]
        self.assertEqual(self.tidy([{"kind": "reinforce", "target_id": kept}], "b4",
                                   convo(("user", "음", T1)))["reinforced"], [kept])
        stop = ("real = tidy_apply._restore_strength\n"
                "def wrap(*a, **k):\n    real(*a, **k)\n    os._exit(75)\ntidy_apply._restore_strength = wrap\n")
        self.assertEqual(self.patched(stop, "tidy-undo", "b4").returncode, 75)
        self.assertEqual(self.record(kept)[2], 1)
        self.assertEqual(self.mem("tidy-undo", "b4").returncode, 0)
        self.assertTrue(json.loads(self.journal("b4").read_text())["undone"])

    def full_row(self, rid):
        with sqlite3.connect(self.root / "store" / "memory.db") as con:
            row = con.execute("SELECT status, body, headline, tags, links, strength, delivery_state, superseded_by, "
                              "last_accessed FROM records WHERE id=?", (rid,)).fetchone()
            ops = con.execute("SELECT COUNT(*) FROM sync_objects").fetchone()[0]
        return row, ops

    def test_reinforcement_undo_preserves_a_read_before_its_restoring_commit(self):
        for timing in ("before-undo", "before-commit", "during-retry"):
            with self.subTest(timing=timing):
                body = f"Keep the {timing} date beside the synthetic chart."
                self.patched("mem.today=lambda:'2026-12-01'\n", *self.tidy_files(
                    [{"kind": "add", "type": "lesson", "tier": "durable", "body": body,
                      "source_key": timing}], "l-" + timing, convo(("user", "음", T1))))
                rid = self.id_of(body)
                batch = "r-" + timing
                self.patched("mem.today=lambda:'2026-12-03'\n", *self.tidy_files(
                    [{"kind": "reinforce", "target_id": rid}], batch, convo(("user", "음", T1))))
                if timing != "before-undo":
                    cut = "tidy_apply._restore_strength=lambda *a, **kw: os._exit(75)\n"
                    self.assertEqual(self.patched(cut, "tidy-undo", batch).returncode, 75)
                if timing == "during-retry":
                    interpose = (
                        "original=tidy_apply._restore_strength\n"
                        "def restore(*a, **kw):\n"
                        "    mem.today=lambda:'2026-12-09'\n"
                        f"    mem.show_record({rid!r})\n"
                        "    return original(*a, **kw)\n"
                        "tidy_apply._restore_strength=restore\n")
                    old_ops = self.full_row(rid)[1]
                    self.assertEqual(self.patched(interpose, "tidy-undo", batch).returncode, 1)
                    self.assertEqual(self.full_row(rid)[1], old_ops)
                else:
                    self.assertEqual(self.patched("mem.today=lambda:'2026-12-09'\n", "show", rid).returncode, 0)
                touched = self.full_row(rid)
                self.assertEqual(touched[0][-1], "2026-12-09")
                self.assertEqual(self.mem("tidy-undo", batch, ok=False).returncode, 1)
                self.assertEqual(self.full_row(rid), touched)
                self.assertFalse(json.loads(self.journal(batch).read_text())["undone"])

    def test_reactivation_checks_the_retired_record_again_before_committing(self):
        for timing in ("before-undo", "before-retry", "during-retry"):
            with self.subTest(timing=timing):
                body = f"Record the {timing} deadline under the chart."
                day = "mem.today=lambda:'2026-12-01'\n"
                self.patched(day, "add", "durable", "lesson", body, "--scope", "project")
                rid = self.id_of(body)
                batch = "s-" + timing
                actions = [self.pref_action(body=f"{RULE} {timing}", source_key=timing, new_ref="x"),
                           {"kind": "supersede", "old_id": rid, "new_ref": "x"}]
                self.assertEqual(self.patched(day, *self.tidy_files(actions, batch, convo(("user", SAID, T1)))).returncode, 0)
                if timing != "before-undo":
                    self.assertEqual(self.patched(HALF_UNDONE, "tidy-undo", batch).returncode, 75)
                if timing == "during-retry":
                    interpose = ("activate=mem.activate\ndef run(rid, **kw):\n"
                                 "    mem.today=lambda:'2026-12-09'\n"
                                 "    mem.show_record(rid, include_superseded=True)\n"
                                 "    return activate(rid, **kw)\nmem.activate=run\n")
                    old_ops = self.full_row(rid)[1]
                    self.assertEqual(self.patched(interpose, "tidy-undo", batch).returncode, 1)
                    self.assertEqual(self.full_row(rid)[1], old_ops)
                else:
                    self.assertEqual(self.patched("mem.today=lambda:'2026-12-09'\n", "show",
                                                  rid, "--include-superseded").returncode, 0)
                touched = self.full_row(rid)
                self.assertEqual((touched[0][0], touched[0][-1]), ("superseded", "2026-12-09"))
                self.assertEqual(self.mem("tidy-undo", batch, ok=False).returncode, 1)
                self.assertEqual(self.full_row(rid), touched)
                self.assertFalse(json.loads(self.journal(batch).read_text())["undone"])

    def test_a_retry_tells_its_own_finished_step_from_a_later_change(self):
        day = lambda d: f"mem.today = lambda: '2026-12-{d:02d}'\n"
        stop_strength = ("real = tidy_apply._restore_strength\n"
                         "def wrap(*a, **k):\n    assert real(*a, **k)\n    os._exit(75)\n"
                         "tidy_apply._restore_strength = wrap\n")
        for later in ("none", "touch", "links"):
            body = f"Keep the {later} dataset revision beside every chart."
            self.patched(day(1), *self.tidy_files([{"kind": "add", "type": "lesson", "tier": "durable", "body": body,
                                                    "source_key": "strength-" + later}], "l-" + later,
                                                  convo(("user", "음", T1))))
            rid = self.id_of(body)
            self.patched(day(3), *self.tidy_files([{"kind": "reinforce", "target_id": rid}], "r-" + later,
                                                  convo(("user", "음", T1))))
            self.assertEqual(self.patched(stop_strength, "tidy-undo", "r-" + later).returncode, 75)
            self.assertEqual(self.full_row(rid)[0][5:], (1, "ordinary", None, "2026-12-01"))  # already back
            if later == "touch":   # a read moves the access date and writes no operation
                self.patched(day(9), "recall", f"{later} dataset", "--json")
            elif later == "links":
                self.patched(day(9), "add", "durable", "lesson", body, "--scope", "project",
                             "--source", "strength-" + later, "--links", "evidence:later-note")
            ready = self.full_row(rid)
            codes = [self.mem("tidy-undo", "r-" + later, ok=False).returncode for _ in range(2)]
            self.assertEqual(self.full_row(rid), ready, later)                  # no field, no operation added
            closed = json.loads(self.journal("r-" + later).read_text())["undone"]
            self.assertEqual((codes, bool(closed)), ([0, 0], True) if later == "none" else ([1, 1], False), later)
        for later in ("none", "pending", "headline"):
            body = f"Record the {later} chart revision note beside every chart."
            self.patched(day(1), *self.tidy_files([{"kind": "add", "type": "lesson", "tier": "durable", "body": body,
                                                    "source_key": "old-" + later}], "o-" + later,
                                                  convo(("user", "음", T1))))
            old = self.id_of(body)
            original = self.full_row(old)[0]
            (rid,) = self.tidy([self.pref_action(body=f"Rule for {later}: date in the first column of every table.",
                                                 source_key="new-" + later, new_ref="p"),
                                {"kind": "supersede", "old_id": old, "new_ref": "p"}], "s-" + later,
                               convo(("user", SAID, T1)))["added"]
            self.assertEqual(self.patched(JUST_UNDONE, "tidy-undo", "s-" + later).returncode, 75)
            self.assertEqual(self.full_row(old)[0], original)                   # already back as before
            if later == "pending":
                self.mem("add", "durable", "lesson", body, "--scope", "project", "--source", "old-" + later,
                         "--requires-consume")
            elif later == "headline":
                self.mem("add", "durable", "lesson", body, "--scope", "project", "--source", "old-" + later,
                         "--headline", "A later title")
            ready = (self.full_row(old), self.full_row(rid))
            runs = [self.mem("tidy-undo", "s-" + later, ok=False) for _ in range(2)]
            self.assertEqual((self.full_row(old), self.full_row(rid)), ready, later)
            closed = json.loads(self.journal("s-" + later).read_text())["undone"]
            if later == "none":
                self.assertEqual(([r.returncode for r in runs], bool(closed)), ([0, 0], True))
                self.assertIn(old, runs[0].stdout)                              # reported as already back
            else:
                self.assertEqual(([r.returncode for r in runs], bool(closed)), ([1, 1], False), later)
                self.assertNotIn("already", runs[0].stdout)

    def test_a_later_write_that_recreates_the_batchs_state_is_not_the_batchs(self):
        day = lambda d: f"mem.today = lambda: '2026-12-{d:02d}'\n"
        stop = ("real = tidy_apply._restore_strength\n"
                "def wrap(*a, **k):\n    assert real(*a, **k)\n    os._exit(75)\ntidy_apply._restore_strength = wrap\n")
        body = "Keep the dataset revision beside every chart in the report."
        self.patched(day(1), *self.tidy_files([{"kind": "add", "type": "lesson", "tier": "durable", "body": body,
                                                "source_key": "same-day"}], "l1", convo(("user", "음", T1))))
        rid = self.id_of(body)
        self.patched(day(4), *self.tidy_files([{"kind": "reinforce", "target_id": rid}], "r1", convo(("user", "음", T1))))
        applied = self.full_row(rid)[0]
        self.assertEqual(self.patched(stop, "tidy-undo", "r1").returncode, 75)
        self.patched(day(4), "reinforce", rid)                                  # a person, the same day
        ready = self.full_row(rid)
        self.assertEqual(ready[0], applied)                                     # the very state the batch wrote
        codes = [self.mem("tidy-undo", "r1", ok=False).returncode for _ in range(2)]
        self.assertEqual((codes, self.full_row(rid)), ([1, 1], ready))         # strength 2, its date, no operation
        self.assertFalse(json.loads(self.journal("r1").read_text())["undone"])
        # After an undo brought a replaced lesson back, a person saves that same lesson again: the state
        # is the one the undo left, but the record's last write is theirs, so the retry leaves it open.
        lesson = "Record the chart revision note beside every chart in the report."
        self.patched(day(1), *self.tidy_files([{"kind": "add", "type": "lesson", "tier": "durable", "body": lesson,
                                                "source_key": "resaved"}], "l2", convo(("user", "음", T1))))
        old = self.id_of(lesson)
        self.tidy([self.pref_action(body="Rule: dates go in the first column of every chart table.", source_key="rs",
                                    new_ref="p"), {"kind": "supersede", "old_id": old, "new_ref": "p"}], "s2",
                  convo(("user", SAID, T1)))
        self.assertEqual(self.patched(JUST_UNDONE, "tidy-undo", "s2").returncode, 75)
        restored = self.full_row(old)
        self.mem("add", "durable", "lesson", lesson, "--scope", "project", "--source", "resaved")
        self.assertEqual(self.full_row(old)[0], restored[0])                    # same state, a new operation
        codes = [self.mem("tidy-undo", "s2", ok=False).returncode for _ in range(2)]
        self.assertEqual(codes, [1, 1])
        self.assertFalse(json.loads(self.journal("s2").read_text())["undone"])

    def legacy_reinforce_journal(self, batch, rid, before):
        """An earlier build's journal for a reinforce that stopped at ``intent`` (it kept no operation id)."""
        project = json.loads(self.journal("l-legacy").read_text())["project_key"]
        self.journal(batch).parent.mkdir(parents=True)
        self.journal(batch).write_text(json.dumps({
            "schema_version": 1, "batch_id": batch, "project_key": project, "cwd": str(self.root / "project"),
            "created": "2026-12-04T00:00:00Z", "undone": None,
            "ops": [{"op": "reinforce", "id": rid, "before": before, "seq": 0, "state": "intent"}]}))

    def test_an_earlier_builds_reinforce_intent_preserves_later_writes_from_either_writer(self):
        bodies = ("Keep the chart legend below each figure in drafts.", "Keep the chart legend left of each figure.")
        self.tidy([{"kind": "add", "type": "lesson", "tier": "durable", "body": b, "source_key": f"legacy-{n}"}
                   for n, b in enumerate(bodies)], "l-legacy", convo(("user", "음", T1)))
        person, writer = (self.id_of(b) for b in bodies)
        for rid, batch in ((person, "old-person"), (writer, "old-writer")):
            row = self.full_row(rid)[0]
            self.legacy_reinforce_journal(batch, rid, {"strength": row[5], "last_accessed": row[8]})
        self.mem("reinforce", person)
        self.tidy([{"kind": "reinforce", "target_id": writer}], "later-batch", convo(("user", "음", T2)))
        for rid, batch in ((person, "old-person"), (writer, "old-writer")):
            ready = self.full_row(rid)
            self.assertEqual(ready[0][5], 2)
            for _ in range(2):
                refused = self.mem("tidy-undo", batch, ok=False)
                self.assertEqual(refused.returncode, 1)
                self.assertIn(rid, refused.stdout)
                self.assertEqual(self.full_row(rid), ready)
            self.assertFalse(json.loads(self.journal(batch).read_text())["undone"])
        self.mem("tidy-undo", "later-batch")
        self.assertEqual(self.full_row(writer)[0][5], 1)

    def test_a_history_restore_after_an_interrupted_write_is_reported_and_kept(self):
        (rid,) = self.tidy([self.pref_action(source_key="s1")], "b1", convo(("user", SAID, T1)))["added"]
        before = self.active()[rid]
        stop = ("real = mem.write_preference\n"
                "def wrap(*a, **k):\n    real(*a, **k)\n    os._exit(73)\nmem.write_preference = wrap\n")
        later = [self.pref_action(body=LAST, quote=SAID_LAST, source_key="s1")]
        self.assertEqual(self.patched(stop, *self.tidy_files(later, "b2", convo(("user", SAID_LAST, T2)))).returncode, 73)
        self.mem("history", rid, "--restore", "1")                             # the person picks the earlier words
        self.assertNotIn("tidy-batch:b2", self.active()[rid]["links"])
        undo = self.mem("tidy-undo", "b2")
        self.assertIn(rid, undo.stdout)                                         # reported as already back
        self.assertEqual(self.active()[rid], before)
        self.assertTrue(json.loads(self.journal("b2").read_text())["undone"])
        # An older body picked instead: the batch's write is known from the store's log, so undo refuses
        # rather than overwrite the person's choice, and the journal stays open.
        self.tidy(later, "b3", convo(("user", SAID_LAST, T2)))
        other = [self.pref_action(body=OTHER_RULE, quote="beside the title", source_key="s1")]
        self.assertEqual(self.patched(stop, *self.tidy_files(other, "b4", convo(("user", "beside the title", T3))))
                         .returncode, 73)
        self.mem("history", rid, "--restore", "2")                             # older than what b4 read
        chosen = self.active()[rid]
        self.assertEqual(chosen["body"], RULE)
        for _ in range(2):
            refused = self.mem("tidy-undo", "b4", ok=False)
            self.assertEqual(refused.returncode, 1)
            self.assertIn(rid, refused.stdout)
        self.assertEqual(self.active()[rid], chosen)
        self.assertFalse(json.loads(self.journal("b4").read_text())["undone"])

    def test_an_interrupted_entry_that_cannot_be_settled_keeps_the_journal_open(self):
        (rid,) = self.tidy([self.pref_action(source_key="s1")], "b1", convo(("user", SAID, T1)))["added"]
        after_write = ("real = mem.write_preference\n"
                       "def wrap(*a, **k):\n    real(*a, **k)\n    os._exit(73)\nmem.write_preference = wrap\n")
        later = [self.pref_action(body=LAST, quote=SAID_LAST, source_key="s1")]
        self.assertEqual(self.patched(after_write, *self.tidy_files(later, "b2", convo(("user", SAID_LAST, T2))))
                         .returncode, 73)
        doc = json.loads(self.journal("b2").read_text())
        del doc["ops"][0]["planned"]                                      # an earlier build's entry
        self.journal("b2").write_text(json.dumps(doc))
        for _ in range(2):
            self.assertEqual(self.mem("tidy-undo", "b2", ok=False).returncode, 1)
            self.assertFalse(json.loads(self.journal("b2").read_text())["undone"])
        self.assertEqual(self.active()[rid]["body"], LAST)
        # The same entry stopped before its write: the record is what the batch read, so it closes with 0.
        before_write = "mem.write_preference = lambda *a, **k: os._exit(72)\n"
        self.assertEqual(self.patched(before_write, *self.tidy_files(
            [self.pref_action(body=RULE, quote=SAID, source_key="s1")], "b3", convo(("user", SAID, FUTURE))))
            .returncode, 72)
        doc = json.loads(self.journal("b3").read_text())
        del doc["ops"][0]["planned"]
        self.journal("b3").write_text(json.dumps(doc))
        self.assertEqual(self.mem("tidy-undo", "b3").returncode, 0)
        self.assertEqual(self.active()[rid]["body"], LAST)

    def test_a_body_supersede_takes_the_key_parts_it_leaves_out_from_the_kept_rule(self):
        cases = (("subject-only", {"source_key": "k1"}), ("audience-only", {"topics": ["field:code"]}),
                 ("neither", {}))
        for n, (name, given) in enumerate(cases):
            (rid,) = self.tidy([self.pref_action(source_key="k1" if name != "subject-only" else "k1",
                                                 topics=["field:code"])], f"base{n}",
                               convo(("user", SAID, T1)))["added"]
            change = {"kind": "supersede", "old_id": rid, "body": f"{LAST} ({name})", "origin": "direct",
                      "evidence": {"session": "sess-tidy-1", "quote": SAID_LAST}, **given}
            result = self.tidy([change], f"change{n}", convo(("user", SAID_LAST, T2)))
            self.assertEqual((result["added"], result["preference_updated"]), ([], [rid]), name)
            self.assertEqual(self.active()[rid]["topics"], ["field:code"], name)
            self.mem("tidy-undo", f"change{n}")
            self.mem("tidy-undo", f"base{n}")
        (rid,) = self.tidy([self.pref_action(source_key="k1", topics=["field:code"])], "base9",
                           convo(("user", SAID, T1)))["added"]
        unknown = {"kind": "supersede", "old_id": rid, "body": LAST, "origin": "direct", "topics": ["field:docs"],
                   "evidence": {"session": "sess-tidy-1", "quote": SAID_LAST}}
        result = self.tidy([unknown], "change9", convo(("user", SAID_LAST, T2)))
        self.assertEqual(result["rejected"][0]["reason"], "preference-key-unknown")   # the subject is only a hash
        other = {**unknown, "source_key": "k1"}
        result = self.tidy([other], "change10", convo(("user", SAID_LAST, T2)))
        (new,) = result["added"]
        self.assertEqual((self.active()[new]["topics"], self.active()[rid]["body"]), (["field:docs"], RULE))

    def test_an_observation_the_user_approved_stays_observed(self):
        choice = {"session": "sess-tidy-1", "question": "Keep it?", "answers": ["기억해 둬"], "note": ""}
        result = self.tidy([self.pref_action(body="Reports open with a one-line answer.", origin="observed",
                                             quote="기억해 둬")], "b1", "[user] 다음 보고도 그렇게", choices=[choice])
        (rid,) = result["added"]
        row = self.active()[rid]
        self.assertEqual(row["tags"], ["preference-origin:observed"])
        self.assertTrue(row["links"][0].startswith("approval:codex:sess-tidy-1#"))

    # -- tidy supersede cannot downgrade an origin ----------------------------

    def test_tidy_supersede_body_observed_cannot_replace_direct(self):
        text = f"[user] {SAID}\n[user] 표는 이름 열로 시작해도 된다"
        (rid,) = self.tidy([self.pref_action(source_key="s1", topics=["field:docs"])], "b1", text)["added"]
        action = {**self.pref_action(body="Reports start with the name column.", origin="observed",
                                     quote="표는 이름 열로 시작해도 된다", topics=["field:docs"]),
                  "kind": "supersede", "old_id": rid}
        result = self.tidy([action], "b2", text)
        self.assertEqual(result["superseded"], [])
        self.assertEqual(list(self.active()), [rid])  # the observed replacement is not left in use
        row = self.active()[rid]
        self.assertEqual((row["body"], row["tags"]), (RULE, ["preference-origin:direct"]))
        self.assertEqual(result["preference_updated"], [])
        self.assertEqual(result["skipped"][0]["reason"], "preference-kept")

    def test_tidy_supersede_new_ref_observed_cannot_replace_direct(self):
        text = f"[user] {SAID}\n[user] 표는 이름 열로 시작해도 된다"
        (rid,) = self.tidy([self.pref_action(source_key="s1", topics=["field:docs"])], "b1", text)["added"]
        add = self.pref_action(body="Reports start with the name column.", origin="observed",
                               quote="표는 이름 열로 시작해도 된다", new_ref="n1")
        result = self.tidy([add, {"kind": "supersede", "old_id": rid, "new_ref": "n1"}], "b2", text)
        self.assertEqual(result["superseded"], [])
        (new_id,) = result["added"]  # the new_ref record itself stays a separate rule
        self.assertEqual(self.active()[rid]["tags"], ["preference-origin:direct"])
        self.assertEqual(self.active()[new_id]["tags"], ["preference-origin:observed"])
        self.assertEqual(result["rejected"][0]["reason"], "preference-keyed")
        self.assertEqual(self.active()[rid]["body"], RULE)

    def test_tidy_supersede_direct_can_replace_observed(self):
        text = convo(("user", "보고는 한 줄 답으로 시작해", T1), ("user", SAID, T2))
        observed = self.pref_action(body="Reports usually open with a one-line answer.", origin="observed",
                                    quote="보고는 한 줄 답으로 시작해")
        (old,) = self.tidy([observed], "b1", text)["added"]
        action = {**self.pref_action(body="Reports open with a one-line answer.", origin="direct", quote=SAID),
                  "kind": "supersede", "old_id": old}
        result = self.tidy([action], "b2", text)
        self.assertEqual((result["superseded"], result["added"], result["preference_updated"]), ([], [], [old]))
        self.assertEqual(list(self.active()), [old])
        self.assertEqual(self.active()[old]["tags"], ["preference-origin:direct", "preference-said:" + T2])
        self.assertEqual(self.active()[old]["body"], action["body"])
        self.mem("tidy-undo", "b2")
        self.assertEqual(self.active()[old]["body"], observed["body"])
        self.assertEqual(self.active()[old]["tags"], ["preference-origin:observed", "preference-said:" + T1])

    def test_manual_supersede_observed_cannot_replace_direct(self):
        (rid,) = self.tidy([self.pref_action(source_key="s1")], "b1", f"[user] {SAID}")["added"]
        self.add("--tags", "preference-origin:observed", "--links", "approval:question:q-1",
                 scope="project", body="Tables usually start with a name column.")
        (observed_id,) = [one for one, row in self.active().items()
                          if "preference-origin:observed" in row["tags"]]
        done = self.mem("supersede", rid, "--by", observed_id, ok=False)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("origin downgrade", done.stdout)
        self.assertEqual(self.rows()[rid]["status"], "active")
        self.mem("add", "durable", "decision", "No preference origin here.", "--scope", "project")
        plain = self.id_of("No preference origin here.")
        refused = self.mem("supersede", rid, "--by", plain, ok=False)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("origin downgrade", refused.stdout)
        self.assertEqual(self.active()[rid]["body"], RULE)

    def test_undo_retires_a_tidy_rule_and_a_new_write_brings_back_its_id(self):
        (rid,) = self.tidy([self.pref_action(source_key="s1")], "b1", f"[user] {SAID}")["added"]
        self.mem("tidy-undo", "b1")
        self.assertEqual(self.rows()[rid]["status"], "superseded")
        self.add("--source", "s1", "--tags", "preference-origin:direct", scope="project", body=LAST)
        self.assertEqual(list(self.rows()), [rid])   # one key, one id in every store; no "-2"
        self.assertEqual(self.active()[rid]["body"], LAST)
        kept = [json.loads(line) for line in (self.root / "store" / "source-history.jsonl").read_text().splitlines()]
        self.assertEqual([(e["prev_body"], e["prev_status"]) for e in kept if e["id"] == rid], [(RULE, "superseded")])

    def test_one_rule_in_other_letters_is_one_record(self):
        self.add("--source", "Straße", "--tags", "preference-origin:direct", scope="project")
        self.add("--source", "STRASSE", "--tags", "preference-origin:direct", scope="project", body=LAST)
        (row,) = self.active().values()
        self.assertEqual(row["body"], LAST)


if __name__ == "__main__":
    unittest.main()
