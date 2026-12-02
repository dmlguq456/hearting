#!/usr/bin/env python3
"""One save of the steward role and its chosen targets, read alike by PEERS and the check.

Synthetic git repositories, session rows, tags, titles and markers in a temporary home
(the cap fixture); no real session, marker, pane or Herdr server is touched.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import importlib.util
import json
import random
import time
from pathlib import Path
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("cap_fixture_selection", HERE / "peer_steward_cap.test.py")
f = importlib.util.module_from_spec(spec)
spec.loader.exec_module(f)
pm, ps, fs = f.peer_message, f.peer_steward, f.fleet_steward
from fleet.model import Session                                          # noqa: E402
from fleet.explorer import live                                          # noqa: E402

OLD = "2026-10-27T00:00:00Z"        # evidence taken before any save in these tests
LATER = "2099-01-01T00:00:00Z"      # evidence taken after every save in these tests


def _real_check():
    spec = importlib.util.spec_from_file_location("steward_check_selection", HERE / "steward_check.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class SelectionFixture(f.GrantFixture):
    def setUp(self):
        super().setUp()
        self.settings(limit=3)
        self.closed, self.unknown, self.tags = set(), set(), {}
        for patcher in (
                mock.patch.object(fs, "session_liveness", side_effect=lambda h, sid, **kw:
                                  "ended" if sid in self.closed else "unknown" if sid in self.unknown
                                  else "live"),
                mock.patch("fleet.session_tags.assigned_tag", side_effect=lambda h, sid: self.tags.get(sid)),
                mock.patch("fleet.herdr_projection.session_title", side_effect=lambda h, sid: "title " + sid)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def add(self, sid, harness="claude", cwd=None, tag=None):
        self.session(sid, cwd or self.primary, harness)
        self.tags[sid] = tag or sid[-2:]
        return {"harness": harness, "session_id": sid}

    def save(self, steward, targets, harness="claude"):
        return pm.save_steward_selection(harness, steward, [dict(t) for t in targets], steward_seat=None)

    def evidence(self, steward, target, source="watch", ts=OLD, harness="claude"):
        result = pm.grant_steward(harness, steward, dict(target, name=target["session_id"]), source, ts,
                                  source=source, steward_seat=None)
        self.assertTrue(result["written"], result)

    def targets(self, steward, harness="claude"):
        return sorted((t["harness"], t["session_id"])
                      for t in fs.role_targets(harness, steward, sessions=list(self.rows)))

    def marker(self, steward, harness="claude"):
        return json.loads(pm.steward_marker_path(harness, steward).read_text(encoding="utf-8"))

    def enriched(self):
        sessions = [Session(harness=row.harness, pid=n + 1, cwd=row.cwd, slug=row.session_id,
                            session_id=row.session_id) for n, row in enumerate(self.rows)]
        fs.enrich(sessions, record_supervision=False)
        return {s.session_id: s for s in sessions}

    def peers(self, sessions):
        """The PEERS entries Fleet and the panel read, from the enriched sessions."""
        source = {"resources": [], "sessions": [
            {"harness": s.harness, "session_id": s.session_id, "session_tag": self.tags[s.session_id],
             "cwd": s.cwd, "liveness": "working", "steward": s.steward, "title": s.session_id,
             "steward_targets": s.steward_targets, "steward_parents": s.steward_parents}
            for s in sessions.values()]}
        found = live.session_peers(source, 1_800_000_000.0)
        return {key.split("\0")[1]: entry for key, entry in found.items()}

    def observed(self, steward, harness="claude"):
        check = _real_check()
        with mock.patch("peer_steward_native.native_agent", return_value=None), \
                mock.patch.object(check, "_open_work", return_value=([], [])), \
                mock.patch.object(check, "_observe_lab", return_value={}), \
                mock.patch.object(check, "_registry_view", return_value=None):
            return sorted((t["harness"], t["session_id"]) for t in check._observe_role(harness, steward)["targets"])


class SelectionSaveTest(SelectionFixture):
    def test_01_two_targets_draw_one_group_and_are_the_check_targets(self):
        a, b = self.add("sess-a1"), self.add("sess-b2", "codex")
        self.add("stew-s0")
        result = self.save("stew-s0", [a, b])
        self.assertTrue(result["ok"], result)
        self.assertEqual([t["session_id"] for t in result["targets"]], ["sess-a1", "sess-b2"])
        self.assertEqual(self.targets("stew-s0"), [("claude", "sess-a1"), ("codex", "sess-b2")])
        sessions = self.enriched()
        self.assertTrue(sessions["stew-s0"].steward)
        peers = self.peers(sessions)
        self.assertEqual(peers["stew-s0"]["targets"], [["a1", "claude"], ["b2", "codex"]])
        self.assertEqual(peers["sess-a1"]["supervisors"], [["s0", "claude"]])
        self.assertEqual(self.observed("stew-s0"), [("claude", "sess-a1"), ("codex", "sess-b2")])

    def test_02_no_targets_is_a_saved_choice(self):
        self.add("stew-s0")
        self.add("sess-a1")
        result = self.save("stew-s0", [])
        self.assertTrue(result["ok"], result)
        self.assertEqual((result["targets"], result["added"], result["removed"]), ([], [], []))
        self.assertTrue(fs.role_flag("claude", "stew-s0", sessions=list(self.rows)))
        self.assertEqual(self.targets("stew-s0"), [])
        self.assertEqual(self.observed("stew-s0"), [])

    def test_03_a_change_reports_added_and_removed_and_older_evidence_cannot_restore(self):
        a, b, c = self.add("sess-a1"), self.add("sess-b2"), self.add("sess-c3", "opencode")
        self.add("stew-s0")
        self.evidence("stew-s0", a)
        self.evidence("stew-s0", b)
        result = self.save("stew-s0", [a, c])
        self.assertEqual([t["session_id"] for t in result["added"]], ["sess-c3"])
        self.assertEqual([t["session_id"] for t in result["removed"]], ["sess-b2"])
        self.assertEqual(self.targets("stew-s0"), [("claude", "sess-a1"), ("opencode", "sess-c3")])
        # A watch on b armed before the save is restored (as `steward on` and `rearm` do).
        arm = {"steward": {"harness": "claude", "session_id": "stew-s0"}, "armed_ts": OLD,
               "agent": {"harness": "claude", "session_id": "sess-b2", "name": "b", "pane": "-"}}
        ps._restore_watch_role("w-b", arm, identity=("stew-s0", "claude"))
        self.assertEqual(self.targets("stew-s0"), [("claude", "sess-a1"), ("opencode", "sess-c3")])
        self.assertNotIn("sess-b2", self.marker("stew-s0")["targets"])
        self.assertIn("sess-b2", self.marker("stew-s0")["removed_targets"])

    def test_04_a_session_started_after_the_save_is_added(self):
        a, d = self.add("sess-a1"), self.add("sess-d4", "codex")
        self.add("stew-s0")
        self.save("stew-s0", [a])
        self.evidence("stew-s0", d, source="start", ts=LATER)
        self.assertEqual(self.targets("stew-s0"), [("claude", "sess-a1"), ("codex", "sess-d4")])

    def test_05_choosing_another_stewards_target_takes_it_over(self):
        t = self.add("sess-t1")
        self.add("stew-s1")
        self.add("stew-s2")
        self.save("stew-s1", [t])
        result = self.save("stew-s2", [t])
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["taken_over"], [{"harness": "claude", "session_id": "sess-t1", "tag": "t1",
                                                 "previous": {"harness": "claude", "session_id": "stew-s1",
                                                              "tag": "s1"}}])
        self.assertEqual(self.targets("stew-s1"), [])
        self.assertEqual(self.targets("stew-s2"), [("claude", "sess-t1")])
        self.assertNotIn("sess-t1", self.marker("stew-s1")["targets"])

    def test_06_a_supervised_steward_has_its_incoming_and_outgoing_groups(self):
        # Only evidence the existing paths already write: this fails on the old collector.
        s2, t = self.add("stew-s2"), self.add("sess-t1")
        self.add("stew-s1")
        self.evidence("stew-s1", s2)
        self.evidence("stew-s2", t, ts="2026-10-28T00:00:00Z")
        sessions = self.enriched()
        self.assertEqual([p["session_id"] for p in sessions["stew-s2"].steward_parents or ()], ["stew-s1"])
        self.assertEqual([t["session_id"] for t in sessions["stew-s2"].steward_targets or ()], ["sess-t1"])
        peers = self.peers(sessions)
        self.assertEqual((peers["stew-s2"]["supervisors"], peers["stew-s2"]["targets"]),
                         ([["s1", "claude"]], [["t1", "claude"]]))

    def test_07_release_frees_role_and_targets_keeps_incoming_and_reaches_an_old_root(self):
        s, t = self.add("stew-s5"), self.add("sess-t1")
        self.add("stew-s0")
        self.save("stew-s0", [s])
        self.save("stew-s5", [t])
        result = pm.release_steward("claude", "stew-s5")
        self.assertEqual((result["status"], result["removed"]),
                         ("released", [{"harness": "claude", "session_id": "sess-t1"}]))
        self.assertEqual(self.targets("stew-s5"), [])
        self.assertFalse(fs.role_flag("claude", "stew-s5", sessions=list(self.rows)))
        self.assertEqual(self.targets("stew-s0"), [("claude", "stew-s5")])
        # A marker only under an older root (an installed runtime's own) is released too.
        old_root = self.base / "old-runtime" / "dispatch"
        path = old_root / "peer-steward" / "codex" / "stew-q9.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"schema_version": 2, "harness": "codex", "session_id": "stew-q9",
                                    "targets": {"-": {"harness": "unknown", "name": "-", "session_id": None,
                                                      "kind": "explicit", "source": "explicit", "ts": OLD}}}))
        from fleet.collectors import peer_messages
        with mock.patch.object(peer_messages, "_state_roots", return_value=[str(pm.peer_state_root()), str(old_root)]):
            self.assertIn(("codex", "stew-q9"), pm.read_steward_markers(pm.steward_marker_roots()[0]))
            self.assertEqual(pm.release_steward("codex", "stew-q9")["status"], "released")
        self.assertFalse(path.exists())

    def test_08_limit_refuses_and_ineligible_targets_are_skipped_with_reasons(self):
        a = self.add("sess-a1")
        x = self.add("sess-x2")
        y = self.add("sess-y3", cwd=self.other)
        me = self.add("stew-s0")
        self.closed.add("sess-x2")
        listed = pm.steward_candidates("claude", "stew-s0")
        self.assertEqual([c["session_id"] for c in listed["candidates"]], ["sess-a1"])
        self.assertEqual(listed["excluded"], {"claude:sess-x2": "ended", "claude:sess-y3": "other-repository",
                                              "claude:stew-s0": "self"})
        result = self.save("stew-s0", [a, x, y, me, {"harness": "codex", "session_id": "sess-gone"}])
        self.assertTrue(result["ok"], result)
        self.assertEqual([t["session_id"] for t in result["targets"]], ["sess-a1"])
        self.assertEqual([(s["session_id"], s["reason"]) for s in result["skipped"]],
                         [("sess-x2", "ended"), ("sess-y3", "other-repository"), ("stew-s0", "self"),
                          ("sess-gone", "unknown-session")])
        self.settings(limit=1)
        self.add("stew-s1")
        refused = self.save("stew-s1", [a])
        self.assertEqual((refused["ok"], refused["status"], refused["reason"], refused["limit"]),
                         (False, "limited", "steward-limit", 1))
        self.assertFalse(pm.steward_marker_path("claude", "stew-s1").exists())
        self.assertEqual(self.targets("stew-s0"), [("claude", "sess-a1")])

    def test_09_twenty_candidates_keep_their_order_and_fields(self):
        for n in range(20):
            self.add(f"sess-{n:02d}", ("claude", "codex", "opencode")[n % 3], tag=f"{n:02x}")
        self.add("stew-s0", tag="f0")
        self.add("stew-s1", tag="f1")
        self.save("stew-s1", [{"harness": "codex", "session_id": "sess-07"}])
        first = pm.steward_candidates("claude", "stew-s0")["candidates"]
        random.Random(1203).shuffle(self.rows)
        again = pm.steward_candidates("claude", "stew-s0")["candidates"]
        self.assertEqual(first, again)
        self.assertEqual([c["tag"] for c in first], [f"{n:02x}" for n in range(20)] + ["f1"])
        held = next(c for c in first if c["session_id"] == "sess-07")
        self.assertEqual((held["harness"], held["title"], held["steward"], held["selected"]),
                         ("codex", "title sess-07", {"harness": "claude", "session_id": "stew-s1", "tag": "f1"},
                          False))
        self.assertTrue(all(set(c) >= {"tag", "harness", "title", "steward", "selected"} for c in first))

    def test_10_the_same_save_twice_is_one_save(self):
        a, b = self.add("sess-a1"), self.add("sess-b2")
        self.add("stew-s0")
        first = self.save("stew-s0", [a, b])
        before = pm.steward_marker_path("claude", "stew-s0").read_bytes()
        second = self.save("stew-s0", [b, a])
        self.assertEqual(first, second)
        self.assertEqual(pm.steward_marker_path("claude", "stew-s0").read_bytes(), before)

    def test_11_every_harness_saves_and_reads_alike(self):
        shapes = []
        for steward in ("claude", "codex", "opencode"):
            with self.subTest(steward=steward):
                self.rows.clear()
                targets = [self.add(f"{steward}-to-{h}", h) for h in ("claude", "codex", "opencode")]
                self.add(f"stew-{steward}", steward)
                result = self.save(f"stew-{steward}", targets, harness=steward)
                self.assertTrue(result["ok"], result)
                self.assertEqual(self.targets(f"stew-{steward}", steward),
                                 sorted((t["harness"], t["session_id"]) for t in targets))
                shapes.append([(t["harness"], t["tag"]) for t in result["targets"]])
                pm.release_steward(steward, f"stew-{steward}")
        self.assertEqual(shapes, [shapes[0]] * 3)


class ReviewFixesTest(SelectionFixture):
    """The two reviews of the first head: what a save says is what was written and read."""

    def view_then(self, action):
        """Run ``action`` after the save has looked and before it writes."""
        real = pm.steward_candidates

        def view(h, sid):
            seen = real(h, sid)
            action(sid)
            return seen
        return mock.patch.object(pm, "steward_candidates", side_effect=view)

    def test_r1_a_takeover_leaves_a_start_only_steward_its_role(self):
        t = self.add("sess-t1")
        self.add("stew-s1")
        self.add("stew-s2")
        self.evidence("stew-s1", t, source="start")
        result = self.save("stew-s2", [t])
        self.assertEqual([i["previous"]["session_id"] for i in result["taken_over"]], ["stew-s1"])
        self.assertEqual(self.targets("stew-s1"), [])
        self.assertTrue(fs.role_flag("claude", "stew-s1", sessions=list(self.rows)))
        holders = {h["session_id"]: h["counted"] for h in fs.repo_supervision(
            cwd=str(self.primary), sessions=list(self.rows), agents=())["holders"]}
        self.assertEqual(holders, {"stew-s1": True, "stew-s2": True})

    def test_r2_a_session_added_while_the_save_runs_stays(self):
        a, b, d = self.add("sess-a1"), self.add("sess-b2"), self.add("sess-d4", "codex")
        self.add("stew-s0")
        self.evidence("stew-s0", a)
        pm.grant_steward("claude", "stew-s0", {"harness": "codex", "name": "pending-w"}, "start", OLD,
                         source="start", steward_seat=None)
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with self.view_then(lambda sid: self.evidence("stew-s0", d, source="start", ts=now)):
            result = self.save("stew-s0", [b])
        written = self.marker("stew-s0")["targets"]
        self.assertTrue({"sess-b2", "sess-d4", "pending-w"} <= set(written))
        self.assertNotIn("sess-a1", written)
        self.assertEqual(sorted(t["session_id"] for t in result["targets"]), ["sess-b2", "sess-d4"])
        self.assertEqual([t["session_id"] for t in result["removed"]], ["sess-a1"])
        self.assertEqual(self.targets("stew-s0"), [("claude", "sess-b2"), ("codex", "sess-d4")])

    def test_r3_two_saves_at_once_line_up_in_one_order(self):
        x, y = self.add("sess-x1"), self.add("sess-y2")
        self.add("stew-a1")
        self.add("stew-b2")
        self.save("stew-a1", [y])
        self.save("stew-b2", [x])
        early = []
        with self.view_then(lambda sid: early.append(self.save("stew-b2", [x, y])) if sid == "stew-a1" else None):
            late = self.save("stew-a1", [x, y])
        # B wrote first, A last: each result is what its own write made true.
        self.assertEqual([t["session_id"] for t in early[0]["targets"]], ["sess-x1", "sess-y2"])
        self.assertEqual([(i["session_id"], i["previous"]["session_id"]) for i in early[0]["taken_over"]],
                         [("sess-y2", "stew-a1")])
        self.assertEqual([(i["session_id"], i["previous"]["session_id"]) for i in late["taken_over"]],
                         [("sess-x1", "stew-b2"), ("sess-y2", "stew-b2")])
        self.assertEqual(self.targets("stew-a1"), [("claude", "sess-x1"), ("claude", "sess-y2")])
        self.assertEqual(self.targets("stew-b2"), [])
        self.assertFalse({"sess-x1", "sess-y2"} & set(self.marker("stew-b2")["targets"]))
        self.assertTrue(fs.role_flag("claude", "stew-b2", sessions=list(self.rows)))

    def test_r4_a_deliberate_watch_shows_again_but_an_older_arm_does_not(self):
        a, b = self.add("sess-a1"), self.add("sess-b2")
        self.add("stew-s0")
        self.save("stew-s0", [a, b])
        for ts in ("same-second", OLD):  # the save's own second, then a clock that went back
            saved = self.save("stew-s0", [a])
            self.assertEqual([t["session_id"] for t in saved["removed"]], ["sess-b2"])
            self.evidence("stew-s0", b, ts=saved["saved_at"] if ts == "same-second" else ts)
            self.assertIn(("claude", "sess-b2"), self.targets("stew-s0"))
            self.assertIn(("claude", "sess-b2"), self.observed("stew-s0"))
        self.save("stew-s0", [a])
        arm = {"steward": {"harness": "claude", "session_id": "stew-s0"}, "armed_ts": OLD,
               "agent": {"harness": "claude", "session_id": "sess-b2", "name": "b", "pane": "-"}}
        ps._restore_watch_role("w-b", arm, identity=("stew-s0", "claude"))
        self.assertEqual(self.targets("stew-s0"), [("claude", "sess-a1")])

    def test_r5_release_takes_only_a_known_harness(self):
        victim = pm.peer_state_root() / "victim.json"
        victim.parent.mkdir(parents=True, exist_ok=True)
        victim.write_text("{}", encoding="utf-8")
        for harness in ("..", "gemini", ""):
            self.assertEqual(pm.release_steward(harness, "victim"),
                             {"ok": False, "status": "refused", "reason": "unknown-harness", "removed": []})
        self.assertTrue(victim.exists())

    def handover(self, holder, predecessor, seat, target_sid):
        """A predecessor's marker and the session-tidy ledger row that hands its role to ``holder``."""
        import dispatch_seat_handover as handover
        marker = {"schema_version": 2, "harness": "claude", "session_id": predecessor, "generation": "gen-" + seat,
                  "seat_key": seat, "updated": OLD, "targets": {target_sid: {
                      "harness": "claude", "session_id": target_sid, "name": "t", "kind": "watch",
                      "source": "watch", "ts": OLD}}}
        path = pm.steward_marker_path("claude", predecessor)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(marker), encoding="utf-8")
        held = handover._marker_relation("claude", predecessor, marker, pm.steward_evidence_targets(marker))
        held.pop("released")
        held.update(holder={"harness": "claude", "sid": holder},
                    lineage=[{"from": predecessor, "to": holder, "snapshot_id": "snap-" + seat}])
        ledger = handover._st().state_root() / "sessions" / f"{seat}.jsonl"
        ledger.parent.mkdir(parents=True, exist_ok=True)
        ledger.write_text(json.dumps({"event": "handover", "harness": "claude", "from": predecessor, "sid": holder,
                                      "seat_key": seat, "snapshot_id": "snap-" + seat,
                                      "steward": {"schema": 1, "roles": [held], "watches": []}}) + "\n",
                          encoding="utf-8")

    def test_r6_a_target_inherited_through_a_handover_leaves_with_the_save(self):
        for n, copy_sid in ((1, "sess-t1"), (2, "sess-t2-old")):  # the copy may name an older alias
            with self.subTest(copy=copy_sid):
                holder, target, kept = f"stew-h{n}", f"sess-t{n}", self.add(f"sess-k{n}")
                self.session(target, self.primary)
                self.rows[-1].session_aliases = [copy_sid] if copy_sid != target else []
                self.tags[target] = f"t{n}"
                self.add(holder)
                self.add(f"pred-p{n}")
                self.handover(holder, f"pred-p{n}", f"seat-{n}", copy_sid)
                self.assertEqual(self.targets(holder), [("claude", target)])
                result = self.save(holder, [kept])
                self.assertEqual([t["session_id"] for t in result["removed"]], [target])
                self.assertEqual(self.targets(holder), [("claude", kept["session_id"])])
                self.assertEqual(self.observed(holder), [("claude", kept["session_id"])])
                self.assertEqual(self.enriched()[target].steward_parents, None)
                before = pm.steward_marker_path("claude", holder).read_bytes()
                self.assertEqual(self.save(holder, [kept]), result)
                self.assertEqual(pm.steward_marker_path("claude", holder).read_bytes(), before)

    def test_r7_a_mutual_pair_keeps_exactly_one_relation(self):
        self.add("pair-a")
        self.add("pair-b")
        later = "2026-10-27T00:00:05Z"
        for case, ts_a, ts_b, winner in (("different", OLD, later, "pair-b"), ("same", OLD, OLD, "pair-b"),
                                         ("none", None, None, "pair-b"), ("one", OLD, None, "pair-a")):
            with self.subTest(case=case):
                markers = {("claude", sid): {"session_id": sid, "targets": {other: dict(
                    {"harness": "claude", "session_id": other, "kind": "watch", "source": "watch"},
                    **({"ts": ts} if ts else {}))}}
                    for sid, other, ts in (("pair-a", "pair-b", ts_a), ("pair-b", "pair-a", ts_b))}
                found = {sid: fs.role_targets("claude", sid, markers=markers, sessions=list(self.rows), _relations=[])
                         for sid in ("pair-a", "pair-b")}
                self.assertEqual([sid for sid, targets in found.items() if targets], [winner])
                self.assertEqual(len(found[winner]), 1)

    def test_r9_the_fleet_tree_walks_a_chain_from_its_head(self):
        from fleet import render_rows

        def row(n, sid, targets=()):
            return Session(harness="claude", pid=100 + n, cwd=str(self.primary), slug=sid, session_id=sid,
                           liveness="idle", steward=bool(targets),
                           steward_targets=[{"harness": "claude", "session_id": t} for t in targets] or None)
        zz, mm, aa = row(1, "zz", ["mm"]), row(2, "mm", ["aa"]), row(3, "aa")
        for rows in ([aa, mm, zz], [zz, mm, aa], [mm, aa, zz]):
            ordered, edges = render_rows._steward_hierarchy(rows)
            self.assertEqual([s.session_id for s in ordered], ["zz", "mm", "aa"])
            self.assertEqual((edges.get(id(zz)), edges.get(id(mm))), ([mm], [aa]))
        ring = [row(4, "ca", ["cb"]), row(5, "cb", ["cc"]), row(6, "cc", ["ca"])]
        self.assertEqual(sorted(s.session_id for s in render_rows._steward_hierarchy(ring)[0]), ["ca", "cb", "cc"])

    def test_r10_an_unproven_session_is_not_called_ended(self):
        a, u, x = self.add("sess-a1"), self.add("sess-u2"), self.add("sess-x3")
        self.add("stew-s0")
        self.unknown.add("sess-u2")
        self.closed.add("sess-x3")
        listed = pm.steward_candidates("claude", "stew-s0")["excluded"]
        self.assertEqual((listed["claude:sess-u2"], listed["claude:sess-x3"]), ("liveness-unknown", "ended"))
        result = self.save("stew-s0", [a, u, x])
        self.assertEqual([(s["session_id"], s["reason"]) for s in result["skipped"]],
                         [("sess-u2", "liveness-unknown"), ("sess-x3", "ended")])


if __name__ == "__main__":
    unittest.main()
