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
        env.pop("PYTHONPYCACHEPREFIX", None)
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
            self.assertEqual((row["tags"], row["source"]), ([], None))  # no origin: no key and no said time
            self.assertFalse(any(link.startswith("evidence:session:") for link in row["links"]))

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
        self.assertEqual(len(row["links"]), 1)
        self.assertTrue(row["links"][0].startswith("evidence:codex:sess-tidy-1#"))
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
        self.assertEqual(row["links"][0], first["links"][0])   # the earlier ground stays with the rule
        self.assertEqual(len(row["links"]), 2)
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

    def test_an_observation_the_user_approved_stays_observed(self):
        choice = {"session": "sess-tidy-1", "question": "Keep it?", "answers": ["기억해 둬"], "note": ""}
        result = self.tidy([self.pref_action(body="Reports open with a one-line answer.", origin="observed",
                                             quote="기억해 둬")], "b1", "[user] 다음 보고도 그렇게", choices=[choice])
        (rid,) = result["added"]
        row = self.active()[rid]
        self.assertEqual(row["tags"], ["preference-origin:observed"])
        self.assertTrue(row["links"][0].startswith("approval:codex:sess-tidy-1#"))

    def test_undo_retires_a_tidy_rule_and_a_new_write_keeps_the_old_id(self):
        (rid,) = self.tidy([self.pref_action(source_key="s1")], "b1", f"[user] {SAID}")["added"]
        self.mem("tidy-undo", "b1")
        self.assertEqual(self.rows()[rid]["status"], "superseded")
        self.add("--source", "s1", "--tags", "preference-origin:direct", scope="project")
        (again,) = self.active()
        self.assertEqual(again, rid + "-2")
        self.assertEqual(self.rows()[rid]["status"], "superseded")


if __name__ == "__main__":
    unittest.main()
