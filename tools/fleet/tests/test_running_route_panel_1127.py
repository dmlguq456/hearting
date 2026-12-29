"""A running route keeps its row and its stage in its session's panel, and Fleet counts it the same way (11-27).

A staged route's owner ran for an hour and a half while its session's panel showed no route: the
registry had the owner's open row and the owner was alive, but Fleet's route reading
(``explorer.live._route_records``) called the route not current in two cases:

* a stage ended FAIL or BLOCKED (``dead-worker-*``), so its node reads ``failed``, and no stage
  was running at that moment (the owner handling that result, between stages, or after the last
  stage) — the route left the panel and OVERVIEW's count while ROUTES still listed it;
* the route carried several owner attempts (a continued, resumed or relaunched owner) — no owner
  liveness was read at all.

The route now runs while its owner's registry row is open and the attempt is alive, unless the
route is closed (its outcome's ``closed_at``): a closed route, a closed owner row, or several live
owner attempts read exactly as before.

The registry rows, the sealed route record and its outcome sidecar are real files here; the
dispatch collector, the route node reading, Fleet's route records and the panel producer
(``human_wait_state``) run as in operation. Only the native observation backends are held: the
process table, the native session enrichers, herdr, and each attempt's liveness (what the shared
classifier answers for its row). Made-up ids only.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import copy
import json
from contextlib import ExitStack
import subprocess
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

from tools.fleet import collectors, route
from tools.fleet.collectors import claude, codex, dispatch, herdr, liveness, opencode, procscan, steward, tmux
from tools.fleet.explorer import live
from tools.fleet.explorer.tables import route_is_history
from tools.fleet.model import Session

SID = "sid-native"
KEY = "claude\0" + SID
NODES = ("plan", "execute", "impl-review")
DAY = 86400


class RunningRoutePanel(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="rrp-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.jobs = self.root / "jobs.log"
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch.dict(os.environ, {
            "XDG_STATE_HOME": str(self.root / "state"), "HOME": str(self.root / "home"),
            "AGENT_DISPATCH_JOBS": str(self.jobs)}))
        self.seal([{"id": node, "depends_on": [NODES[i - 1]] if i else []} for i, node in enumerate(NODES)])
        self.lines = []
        self.started = set()     # the processes this test starts: the only ones the process table lists
        self.live = {}           # attempt -> liveness the classifier answers for its row
        self.revived = set()     # closed rows a live process contradicts (F-64)
        session = Session(harness="claude", pid=os.getpid(), session_id=SID, session_tag="s1",
                          cwd=str(self.root), liveness="idle")
        self.stack.enter_context(mock.patch.object(collectors.procscan, "scan",
                                                   side_effect=lambda **kwargs: [copy.deepcopy(session)]))
        for module in (claude, codex, opencode, tmux, steward):
            self.stack.enter_context(mock.patch.object(module, "enrich", return_value=None))
        self.stack.enter_context(mock.patch.object(herdr, "enrich", return_value={"complete": True, "agents": []}))
        self.stack.enter_context(mock.patch.object(dispatch, "_scan_processes", return_value=[]))
        listed = procscan._ps_lines
        self.stack.enter_context(mock.patch.object(procscan, "_ps_lines", side_effect=lambda: [
            line for line in listed() if line.split(None, 1)[:1] and line.split(None, 1)[0] in self.started]))
        self.stack.enter_context(mock.patch.object(
            dispatch, "_terminal_row_process_alive",
            side_effect=lambda meta, *a, **k: meta.get("attempt_id") in self.revived))
        self.stack.enter_context(mock.patch.object(dispatch, "_dispatch_liveness", side_effect=self.classify))
        self.stack.enter_context(mock.patch.object(liveness, "classify", return_value="idle"))
        # The panel producer runs in this process (``_refresh_cache``); no resident one is started.
        import human_wait_state
        self.stack.enter_context(mock.patch.object(human_wait_state, "_request_producer"))

    def classify(self, job, *args, **kwargs):
        """The held classifier: its answer for the row, and the process evidence Fleet's pass records
        as ``_dispatch_liveness`` does (the row's accepted PID identity and its start observed now)."""
        observed = procscan.read_proc_start(job.pid) if job.pid and job.proc_start else None
        job.state_evidence = {"inputs": {
            "pid": job.pid, "proc_start": job.proc_start, "pid_identity_source": job.pid_identity_source,
            "pid_alive": True if observed else None,
            "proc_start_match": str(observed) == str(job.proc_start) if observed else None}}
        return self.live.get(job.attempt_id, "done")

    def process(self, argv=("sleep", "300")):
        """``(pid, start)`` of a process this test starts and ends: an attempt's own process."""
        child = subprocess.Popen(list(argv), cwd=str(self.root))
        self.addCleanup(lambda: (child.kill(), child.wait()))
        self.started.add(str(child.pid))
        return str(child.pid), str(procscan.read_proc_start(child.pid))

    # -- the route and its registry -----------------------------------------------------------------
    def seal(self, nodes, folder=".runtime/routes", slug="fixture-route", **fields):
        """Write the sealed route record where the runtime keeps it (``<root>/.runtime/routes``; an
        older route sits in ``<root>/routes``)."""
        record = {"schema_version": 1, "cwd": str(self.root), "artifact_root": str(self.root / "artifacts"),
                  "capability": "autopilot-code", "capability_mode": "dev", "execution_topology": "staged",
                  "effective_intensity": "standard", "owner_attempt_id": "-", "slug": slug,
                  "nodes": nodes, **fields}
        record["route_hash"] = route.route_hash(record)
        record["route_id"] = "rt-" + record["route_hash"].split(":")[1][:16]
        self.record = record
        self.route_file = self.root / "artifacts" / folder / (record["route_id"] + ".json")
        self.route_file.parent.mkdir(parents=True, exist_ok=True)
        self.route_file.write_text(json.dumps(record))

    def close_route(self, proven):
        """The completion controller's (or ``capability-route close``'s) outcome sidecar."""
        self.route_file.with_name(self.route_file.stem + ".outcome.json").write_text(json.dumps({
            "route_id": self.record["route_id"], "route_hash": self.record["route_hash"],
            "terminal_gate_proven": proven,
            "closed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}))

    def row(self, attempt, status="running", *, owner=False, node=None, liveness_now="working",
            harness="codex", age=0, own="process", **extra):
        """One registry row. An open owner row records its own process (``own="process"``; its start in
        the older ``proc_start`` field with ``"proc_start"``), none (``"none"``, a row with no PID) or a
        live PID with another start (``"other-start"``)."""
        rid, digest, path = self.record["route_id"], self.record["route_hash"], str(self.route_file)
        # The attempt axes the dispatch wrapper writes on a registered headless row.
        meta = {"attempt_schema_version": "2", "transport": "headless", "execution_surface": "registered-headless",
                "registered_worker": "1", "fallback_hop": "same-harness-headless",
                "attempt_id": attempt, "parent_sid": SID, "parent_harness": "claude", "harness": harness,
                "capability": "autopilot-code", "route_id": rid, "route_hash": digest, "route_file": path}
        if owner:
            meta.update(worker_type="owner", dispatch_depth="1", owner_route_id=rid, owner_route_hash=digest,
                        owner_route_file=path)
            if status != "done" and own != "none":
                pid, start = self.process()
                if own == "proc_start":
                    meta.update(pid=pid, proc_start=start)
                else:
                    meta.update(pid=pid, pid_start=start if own == "process" else str(int(start) + 1))
        else:
            meta.update(worker_type="stage", dispatch_depth="2", route_node=node, parent_attempt_id="att-owner")
        meta.update(extra)
        # Written ``age`` seconds ago, as the registry writes it: a closed row stays a display row
        # for its afterglow (a continued owner's first turn is one beside its second).
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - age))
        self.lines.append(f"{stamp}\t{status}\trepo\t{self.root}\t{attempt}\t"
                          + ",".join(k + "=" + v for k, v in meta.items()))
        self.live[attempt] = "done" if status == "done" and attempt not in self.revived else liveness_now

    def observe(self):
        """What the four places show for this route in one pass: the panel's rows, OVERVIEW's count
        for the session, whether ROUTES lists it among the active routes, and the statusline."""
        self.write_jobs()
        import human_wait_state as cache
        with mock.patch.object(cache, "_route_demands", return_value={KEY: time.time()}), \
                mock.patch.object(cache, "_notify_result"):
            self.assertTrue(cache._refresh_cache())
        view = cache.cached_view(request=False) or {}
        panel = [row for row in (view.get("route_panels") or {}).get(KEY) or ()
                 if row.get("id") == self.record["route_id"]]
        fleet = live.build_view_model(collectors.collect_all(include_report_verification=False))
        found = next((r for r in fleet.routes if r.get("id") == self.record["route_id"]), None)
        counts, _opened = live.current_route_counts(fleet.routes)
        (tag,) = {row["tag"] for row in fleet.sessions}      # the fixture's one session
        return {"panel": panel, "route": found, "overview": counts.get(tag, 0), "tag": tag,
                "routes_active": int(found is not None and not route_is_history(found)),
                "statusline": cache.cached_statusline("claude", SID)[1]}

    def assert_running(self, stage, state="working"):
        seen = self.observe()
        self.assertEqual([(r["state"], r["worker_stage"]) for r in seen["panel"]], [(state, stage)])
        self.assertIs(seen["route"]["current"], True)
        # bound to the session that started it, and OVERVIEW and the statusline count what the panel shows
        self.assertEqual(seen["route"]["session_tag"], seen["tag"])
        self.assertEqual((seen["overview"], seen["routes_active"]), (1, 1))
        self.assertTrue(str(seen["statusline"]).startswith("route 1"), seen["statusline"])
        return seen

    def assert_over(self, routes_active):
        """Shown as before the change: no panel row, no OVERVIEW count, no statusline route."""
        seen = self.observe()
        self.assertEqual(seen["panel"], [])
        self.assertTrue(seen["route"] is None or seen["route"]["current"] is False)
        self.assertEqual((seen["overview"], seen["routes_active"]), (0, routes_active))
        self.assertFalse(str(seen["statusline"] or "").startswith("route"), seen["statusline"])
        return seen

    @staticmethod
    def detail_owner(route_row):
        return (route_row.get("visibility") or {}).get("codes", {}).get("owner", {})

    def handoff_route(self, slug, parent, *, status="running", **extra):
        harness, sid = parent
        self.seal([{"id": "execute", "depends_on": []}], slug=slug)
        self.row(f"att-{slug}", status, owner=True, parent_sid=sid, parent_harness=harness, **extra)
        return self.record["route_id"]

    def write_jobs(self):
        self.jobs.write_text("\n".join(self.lines) + "\n")

    def handoff(self, parent, successor, slugs, *, source="retire"):
        from dispatch_registry_cache import registry_view
        from dispatch_seat_handover import binding_of
        import session_tidy

        view = registry_view(self.jobs)
        bindings = [binding_of(self.jobs, view.handover_attempt(f"att-{slug}")[1]) for slug in slugs]
        harness, sid = successor
        seat = session_tidy.Seat("pane", f"fixture-{harness}-{sid}")
        session_tidy._append_ledger_entry(seat, {
            "event": "handover", "source": source, "ts": time.time(), "harness": harness,
            "sid": sid, "from": {"harness": parent[0], "sid": parent[1]}, "bindings": bindings,
        })

    def handoff_surfaces(self, *visible, requested=None, open_routes=None):
        """Read the shell's published cache and Fleet from the same registry and lineage."""
        import human_wait_state as cache
        from tools.fleet import session_panel

        cwd = self.root / "supervisor"
        cwd.mkdir(exist_ok=True)
        sessions = [Session(harness=h, session_id=sid, pid=2 ** 30 + i, proc_start="1",
                            cwd=str(cwd), liveness="idle")
                    for i, (h, sid) in enumerate(visible)]
        demands = {"\0".join(pair): time.time() for pair in (requested or visible)}
        with mock.patch.object(collectors.procscan, "scan", side_effect=lambda **_: copy.deepcopy(sessions)), \
                mock.patch.object(cache, "_route_demands", return_value=demands), \
                mock.patch.object(cache, "_notify_result"):
            self.assertTrue(cache._refresh_cache())
            snapshot = collectors.collect_all(include_report_verification=False)
            if open_routes is not None:
                self.assert_route_pages(*open_routes)
        view = cache.cached_view(request=False) or {}
        panels = {pair: session_panel.presentation({}, view, *pair, 64)
                  for pair in dict.fromkeys(visible + tuple(requested or ()))}
        fleet = live.build_view_model(snapshot)
        return view, panels, snapshot, fleet

    def assert_route_pages(self, successor, owner_attempts):
        import session_shell
        from fleet import collectors as popup_collectors

        binding = {"harness": successor[0], "sid": successor[1], "native_pid": 2, "native_start": "1"}
        # The shell loads the same collector via the installed package name.
        with mock.patch.object(popup_collectors, "collect_all", side_effect=collectors.collect_all), \
                mock.patch.object(session_shell, "_HELD_VIEW", {}):
            for i, (rid, attempt) in enumerate(owner_attempts.items()):
                answer = session_shell._panel_popup(binding, {
                    "kind": "routes", "columns": 100, "open": rid, "page": True, "reuse": i > 0,
                })
                self.assertTrue(answer.get("page"), answer)
                self.assertCountEqual(answer["routes"], owner_attempts)
                text = "\n".join("".join(piece[0] for piece in row) for row in answer["rows"])
                self.assertIn(attempt, text)

    def test_confirmed_handoff_reaches_the_panel_before_and_after_the_old_window_closes(self):
        from dispatch_registry_cache import registry_view
        from dispatch_supervision import open_route_count
        import human_wait_state as cache

        self.maxDiff = None
        cases = [
            (5, ("claude", "start-five"), ("codex", "next-five")),
            (2, ("codex", "start-two"), ("opencode", "next-two")),
        ]
        for count, parent, successor in cases:
            slugs = [f"handoff-{count}-{i}" for i in range(count)]
            owner_attempts = {self.handoff_route(slug, parent): f"att-{slug}" for slug in slugs}
            ids = sorted(owner_attempts)
            self.write_jobs()
            jobs_bytes = self.jobs.read_bytes()
            self.handoff(parent, successor, slugs)
            for visible in ((parent, successor), (successor,)):
                with self.subTest(routes=count, starting_window_visible=parent in visible):
                    _view, panels, snapshot, fleet = self.handoff_surfaces(
                        *visible, open_routes=(successor, owner_attempts))
                    tags = {(r["harness"], r["sid"]): r["tag"] for r in fleet.sessions}
                    counts, _opened = live.current_route_counts(fleet.routes)
                    ledger = registry_view(self.jobs)
                    expected = {pair: ids if pair == successor else [] for pair in visible}
                    summaries = {pair: live.build_view_model(snapshot, accepted_detail={
                        "key": {"harness": pair[0], "sid": pair[1]},
                    }).system["task_summary"]["by_route"] for pair in visible}
                    seen = {
                        "panel": {pair: sorted(r["id"] for r in panels[pair]["routes"]) for pair in visible},
                        "fleet": {pair: sorted(r["id"] for r in fleet.routes if r["current"]
                                               and r["session_tag"] == tags[pair]) for pair in visible},
                        "fleet counts": {pair: counts.get(tags[pair], 0) for pair in visible},
                        "work summaries": {pair: sorted(summary) for pair, summary in summaries.items()},
                        "status": {pair: cache.cached_statusline(*pair)[1].split()[:2] for pair in visible},
                        "supervision": {pair: open_route_count(ledger, pair[1]) for pair in visible},
                    }
                    self.assertEqual(seen, {
                        "panel": expected, "fleet": expected, "work summaries": expected,
                        "fleet counts": {pair: len(routes) for pair, routes in expected.items()},
                        "status": {pair: ["route", str(count)] if routes else []
                                   for pair, routes in expected.items()},
                        "supervision": {pair: len(routes) for pair, routes in expected.items()},
                    })
                    self.assertEqual([job.parent_sid for job in snapshot.jobs if job.route_id in ids],
                                     [parent[1]] * count)
                    self.assertEqual(self.jobs.read_bytes(), jobs_bytes)

    def test_individual_assignment_and_a_chained_handoff_keep_each_sessions_other_work(self):
        from dispatch_registry_cache import registry_view
        from dispatch_supervision import open_route_count

        parent, middle, successor, assignee = (("opencode", "origin"), ("opencode", "middle"),
                                                ("claude", "successor"), ("codex", "assignee"))
        moved = self.handoff_route("initial", parent)
        self.write_jobs()
        self.handoff(parent, middle, ["initial"])
        for attempt, status in (("att-initial", "done"), ("att-retry-one", "done"), ("att-retry-two", "running")):
            self.row(attempt, status, owner=True, parent_sid=parent[1], parent_harness=parent[0])

        kept = self.handoff_route("kept", parent)
        own_middle = self.handoff_route("middle-work", middle)
        own_successor = self.handoff_route("successor-work", successor)
        assigned = self.handoff_route("assigned", parent)
        self.write_jobs()
        self.handoff(middle, successor, ["retry-two"])
        self.handoff(parent, assignee, ["assigned"], source="assign")

        expected = {parent: [kept], middle: [own_middle], successor: [moved, own_successor], assignee: [assigned]}
        _view, panels, _snap, fleet = self.handoff_surfaces(*expected)
        self.assertEqual({pair: sorted(r["id"] for r in panel["routes"]) for pair, panel in panels.items()},
                         {pair: sorted(ids) for pair, ids in expected.items()})
        tags = {(r["harness"], r["sid"]): r["tag"] for r in fleet.sessions}
        self.assertCountEqual([(r["session_tag"], r["id"]) for r in fleet.routes if r["current"]],
                              [(tags[pair], rid) for pair, ids in expected.items() for rid in ids])
        ledger = registry_view(self.jobs)
        self.assertEqual({pair: open_route_count(ledger, pair[1]) for pair in expected},
                         {pair: len(ids) for pair, ids in expected.items()})
        retry, = [r for r in fleet.routes if r["id"] == moved]
        self.assertEqual(self.detail_owner(retry)["attempt_id"], "att-retry-two")

        # With just the successor demanding the panel, the scoped read still finds
        # the launched attempts and both route details while all windows exist.
        _view, scoped, _snap, _fleet = self.handoff_surfaces(
            *expected, requested=[successor],
            open_routes=(successor, {moved: "att-retry-two", own_successor: "att-successor-work"}))
        self.assertCountEqual([r["id"] for r in scoped[successor]["routes"]], expected[successor])

    def test_missing_holder_and_unresolved_handoff_do_not_attach_to_a_visible_candidate(self):
        from dispatch_registry_cache import registry_view
        from dispatch_supervision import open_route_count

        parent, successor, unrelated = ("claude", "starting"), ("codex", "next"), ("opencode", "next")
        rid = self.handoff_route("uncertain", parent)
        self.write_jobs()
        self.handoff(parent, successor, ["uncertain"])
        for conflict in (False, True):
            with self.subTest(conflicting_lineage=conflict):
                if conflict:
                    self.handoff(parent, unrelated, ["uncertain"])
                visible = (parent, unrelated, successor) if conflict else (parent, unrelated)
                _view, panels, _snap, fleet = self.handoff_surfaces(*visible)
                self.assertEqual({pair: panel["routes"] for pair, panel in panels.items()},
                                 {pair: [] for pair in visible})
                route_row, = [r for r in fleet.routes if r["id"] == rid]
                self.assertIsNone(route_row["session_tag"])
                self.assertTrue(route_row["current"])
                wanted = None if conflict else 1
                self.assertEqual(open_route_count(registry_view(self.jobs), successor[1]), wanted)

    def test_a_parent_sid_without_a_harness_does_not_attach_to_a_same_sid_session(self):
        parent, unrelated, successor = ("claude", "shared-id"), ("codex", "shared-id"), ("opencode", "next")
        moved = self.handoff_route("unqualified-moved", ("", parent[1]))
        kept = self.handoff_route("unqualified-kept", ("", parent[1]))
        self.write_jobs()
        for transferred in (False, True):
            with self.subTest(confirmed_handoff=transferred):
                if transferred:
                    self.handoff(parent, successor, ["unqualified-moved"])
                _view, panels, _snap, fleet = self.handoff_surfaces(unrelated, successor)
                self.assertEqual([r["id"] for r in panels[unrelated]["routes"]], [])
                self.assertEqual([r["id"] for r in panels[successor]["routes"]], [moved] if transferred else [])
                tag = next(r["tag"] for r in fleet.sessions if r["harness"] == successor[0])
                self.assertCountEqual([(r["id"], r["session_tag"]) for r in fleet.routes if r["current"]],
                                      [(kept, None), (moved, tag if transferred else None)])

    def test_a_route_finished_after_handoff_is_history(self):
        parent, successor = ("claude", "origin"), ("codex", "receiver")
        rid = self.handoff_route("finished", parent)
        self.write_jobs()
        self.handoff(parent, successor, ["finished"])
        self.row("att-finished", "done", owner=True, parent_sid=parent[1], parent_harness=parent[0])
        self.close_route(proven=True)
        self.write_jobs()
        _view, panels, _snap, fleet = self.handoff_surfaces(parent, successor)
        self.assertEqual(panels[successor]["routes"], [])
        history, = [r for r in fleet.routes if r["id"] == rid]
        old_tag = next(r["tag"] for r in fleet.sessions if r["sid"] == parent[1])
        self.assertEqual(history["session_tag"], old_tag)
        self.assertFalse(history["current"])
        self.assertTrue(route_is_history(history))

    def test_a_closed_handed_route_stays_out_of_current_work_while_its_owner_lingers(self):
        import human_wait_state as cache

        parent, successor = ("claude", "closing-origin"), ("opencode", "closing-successor")
        for stage_status in ("running", "done"):
            with self.subTest(stage_status=stage_status):
                self.lines.clear()
                slug = "closing-" + stage_status
                rid = self.handoff_route(slug, parent)
                self.row("att-stage-" + stage_status, stage_status, node="execute",
                         parent_attempt_id="att-" + slug, parent_sid=parent[1], parent_harness=parent[0])
                self.write_jobs()
                self.handoff(parent, successor, [slug])
                self.close_route(proven=stage_status == "done")

                _view, panels, snapshot, fleet = self.handoff_surfaces(parent, successor)
                closed, = [r for r in fleet.routes if r["id"] == rid]
                tag = next(row["tag"] for row in fleet.sessions if row["sid"] == parent[1])
                counts, _opened = live.current_route_counts(fleet.routes)
                self.assertEqual((closed["closed"], closed["current"], closed["session_tag"]), (True, False, tag))
                self.assertEqual(counts, {})
                for pair in (parent, successor):
                    self.assertEqual(panels[pair]["routes"], [])
                    self.assertEqual(cache.cached_statusline(*pair)[1], "")
                    summary = live.build_view_model(snapshot, accepted_detail={
                        "key": {"harness": pair[0], "sid": pair[1]},
                    }).system["task_summary"]
                    self.assertEqual(summary["by_route"], {})

    def test_an_unreadable_handoff_file_leaves_only_its_route_unattributed(self):
        from dispatch_seat_handover import _snapshot_path
        import session_tidy

        parent, possible, other = ("claude", "before"), ("claude", "after"), ("codex", "elsewhere")
        stuck = self.handoff_route("stuck", parent)
        independent = self.handoff_route("independent", other)
        self.write_jobs()
        seat = session_tidy.Seat("pane", "fixture-unread")
        for stamp, (harness, sid) in enumerate((parent, possible), start=1):
            session_tidy._append_ledger_entry(seat, {
                "ts": stamp, "first_seen": stamp, "event": "start", "source": "clear",
                "harness": harness, "sid": sid,
            })
        unread = _snapshot_path(seat.key)
        unread.parent.mkdir(parents=True, exist_ok=True)
        unread.write_bytes(b"")

        _view, panels, _snap, fleet = self.handoff_surfaces(parent, possible, other)
        self.assertEqual([r["id"] for r in panels[other]["routes"]], [independent])
        self.assertEqual(panels[parent]["routes"] + panels[possible]["routes"], [])
        route_row, = [r for r in fleet.routes if r["id"] == stuck]
        self.assertTrue(route_row["current"])
        self.assertIsNone(route_row["session_tag"])

    # -- the route runs -----------------------------------------------------------------------------
    def test_owner_after_a_blocked_stage_keeps_the_row_and_the_stage(self):
        self.row("att-owner", owner=True)
        self.row("att-plan", "done", node="plan")
        self.row("att-execute", "done", node="execute", note="dead-worker-blocked", failure_class="blocked")
        self.assert_running("execute")

    def test_a_parked_owner_after_a_failed_stage_keeps_the_row(self):
        self.row("att-owner", owner=True, liveness_now="idle")
        self.row("att-plan", "done", node="plan", note="dead-worker-fail", failure_class="fail")
        self.assert_running("plan", state="idle")

    def test_an_owner_waiting_for_a_person_for_three_days_keeps_the_row(self):
        self.row("att-owner", owner=True, liveness_now="blocked", age=3 * DAY)
        self.row("att-plan", "done", node="plan", age=3 * DAY)
        self.row("att-execute", "done", node="execute", note="dead-worker-blocked", failure_class="blocked",
                 age=3 * DAY)
        self.assert_running("execute", state="blocked")

    def test_a_continued_route_runs_by_its_one_live_owner(self):
        self.row("att-owner-1", "done", owner=True)
        self.row("att-owner", owner=True)
        self.row("att-plan", "done", node="plan")
        self.assert_running("execute")
        self.row("att-execute", node="execute")
        self.assert_running("execute")

    def test_an_earlier_owner_closed_later_does_not_take_the_detail(self):
        # The Codex owner runs; the OpenCode owner it replaced wrote its `done` row afterwards.
        self.row("att-owner", owner=True, harness="codex")
        self.row("att-owner-0", "done", owner=True, harness="opencode")
        self.row("att-plan", "done", node="plan")
        seen = self.assert_running("execute")
        for shown in (seen["route"], seen["panel"][0]):
            owner = self.detail_owner(shown)
            self.assertEqual((owner.get("attempt_id"), owner.get("harness"), owner.get("liveness")),
                             ("att-owner", "codex", "working"))
        # Which attempt is the owner is still not guessed for the row's own owner cell.
        self.assertIsNone(seen["route"]["harness"])

    def test_an_owner_recording_its_start_in_proc_start_keeps_the_row(self):
        # The older start field the collector still accepts (`proc_start`).
        self.row("att-owner", owner=True, own="proc_start")
        self.row("att-plan", "done", node="plan")
        self.row("att-execute", "done", node="execute", note="dead-worker-blocked", failure_class="blocked")
        self.assert_running("execute")

    def test_an_unvalidated_route_file_beside_a_running_route_changes_nothing(self):
        # Another route's file is a JSON array (the projection cannot validate it) with a matching
        # `closed_at` beside it, and its owner row is open with its own process. No reading fails:
        # the running route keeps its row, the other one reads as before (no row).
        self.row("att-owner", owner=True)
        self.row("att-plan", node="plan")
        other = self.route_file.with_name("rt-arrayfixture01.json")
        other.write_text("[]")
        other.with_name(other.stem + ".outcome.json").write_text(json.dumps(
            {"route_id": "rt-arrayfixture01", "closed_at": "2026-11-28T00:00:00Z", "terminal_gate_proven": True}))
        pid, start = self.process()
        self.live["att-owner-b"] = "working"
        self.lines.append(
            f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\trunning\trepo\t{self.root}\towner-b\t"
            "attempt_schema_version=2,transport=headless,execution_surface=registered-headless,registered_worker=1,"
            f"fallback_hop=same-harness-headless,attempt_id=att-owner-b,parent_sid={SID},parent_harness=claude,"
            f"harness=codex,capability=autopilot-code,route_id=rt-arrayfixture01,route_file={other},"
            f"worker_type=owner,dispatch_depth=1,owner_route_id=rt-arrayfixture01,owner_route_file={other},"
            f"pid={pid},pid_start={start}")
        self.assert_running("plan")
        self.assertEqual([row for row in (__import__("human_wait_state").cached_view(request=False) or {})
                          .get("route_panels", {}).get(KEY, ()) if row.get("id") == "rt-arrayfixture01"], [])

    def test_owner_finishing_after_the_last_stage_keeps_the_row(self):
        self.row("att-owner", owner=True)
        for node in NODES:
            self.row("att-" + node, "done", node=node)
        self.assert_running("impl-review")

    def test_a_stage_running_under_its_owner_is_shown_as_before(self):
        self.row("att-owner", owner=True)
        self.row("att-plan", node="plan")
        self.assert_running("plan")

    def test_a_long_remote_training_under_a_parked_owner_is_shown_as_before(self):
        # The lab stage launched a training on a compute host thirty hours ago; its owner is parked.
        # The run is a real resource registry row (its recorded receipt says it runs); placement and
        # remote progress reads are held, so no host is reached.
        import goal_line
        import resource_placement
        import resource_progress
        import resource_run_registry as runs
        goal = self.root / "artifacts" / "GOAL-TRAINING.md"
        self.seal([{"id": "plan", "depends_on": []},
                   {"id": "lab-run", "depends_on": ["plan"], "unit": "_kernel/resource"}],
                  work_request={"text": f"Goal: {goal}"})
        rid = self.record["route_id"]
        self.row("att-owner", owner=True, liveness_now="idle")
        self.row("att-plan", "done", node="plan")
        receipt = {"kind": "compute-hosts", "run_id": "compute-1", "host": "gpu-b", "receipt_state": "running",
                   **{name + "_sha256": name[0] * 64 for name in ("meta", "exit", "receipt", "outputs", "contract")}}
        registry, index = self.root / "resource-runs.json", self.root / "resource-index.json"
        registry.write_text(json.dumps({"schema_version": 1, "runs": {"train-1": {
            "execution": receipt, "cwd": str(self.root), "status": "running", "resource_policy": "supervised-owner",
            "route": str(self.route_file), "node": "lab-run", "route_id": self.record["route_id"],
            "parent_attempt_id": "att-owner", "started_at": time.time() - 30 * 3600,
            "command": ["python3", "train.py"]}}}))
        runs.register_registry(registry, index)
        with mock.patch.dict(os.environ, {"AGENT_RESOURCE_RUN_INDEX": str(index)}), \
                mock.patch.object(resource_placement, "observe", return_value=None), \
                mock.patch.object(resource_progress, "collect", return_value=None), \
                mock.patch.object(resource_progress, "remote_candidates", return_value=[]):
            seen = self.assert_running("lab-run", state="idle")
            parent, successor = ("claude", SID), ("opencode", "training-supervisor")
            self.handoff(parent, successor, ["owner"])
            _view, panels, snapshot, fleet = self.handoff_surfaces(parent, successor)
        self.assertEqual([(s["name"], s["st"]) for s in seen["panel"][0]["stages"]],
                         [("plan", "done"), ("lab-run", "active")])
        self.assertIn("running 1d 6h", "".join(str(piece[0]) for piece in seen["panel"][0]["worker"]))
        self.assertEqual(panels[parent]["routes"], [])
        panel = panels[successor]
        moved, = panel["routes"]
        self.assertEqual((moved["id"], moved["stage"]), (rid, "lab-run"))
        tag_of = {(row["harness"], row["sid"]): row["tag"] for row in fleet.sessions}
        goal.write_text(f"# Goal — Training finishes (steward [{tag_of[parent]}])\n", encoding="utf-8")
        with mock.patch.object(goal_line, "_FIRST_READ_SECONDS", 5):
            headings = goal_line.panel_goals(*successor, str(goal.parent), panel, jobs=self.jobs,
                                             tag_of=lambda h, s: tag_of.get((h, s)))
        heading, = headings["mine"]
        self.assertEqual((moved["goal"], heading["own"]["tag"]), (heading["id"], tag_of[parent]))
        run, = snapshot.resources
        self.assertEqual((run.route_id, run.parent_attempt_id, run.compute_host), (rid, "att-owner", "gpu-b"))

    # -- the route is over --------------------------------------------------------------------------
    def test_a_closed_route_whose_owner_process_lingers_is_over(self):
        # The owner's row is still open and its attempt reads alive, but the route is closed: cancelled
        # (closed with an unproven gate), parked behind a held supervisor lease, or a Codex owner whose
        # process outlived its last `turn.completed`. Each reads as before the change.
        for name, owner_liveness, proven in (("cancelled, process alive", "working", False),
                                             ("lease still held", "idle", True),
                                             ("codex process after its last turn", "working", True)):
            with self.subTest(name):
                self.lines.clear()
                self.row("att-owner", owner=True, liveness_now=owner_liveness)
                for node in NODES:
                    self.row("att-" + node, "done", node=node)
                self.close_route(proven)
                seen = self.assert_over(routes_active=1)
                self.assertIs(seen["route"]["closed"], True)

    def test_an_older_route_closed_in_its_own_folder_is_over(self):
        # An older route keeps its record under ``<root>/routes``, with a matching `closed_at` beside it
        # (a success). Its owner row is still `open`: with no PID, read alive only by another session's
        # record in the same folder (four days later), or with its own process still alive.
        self.seal([{"id": node, "depends_on": [NODES[i - 1]] if i else []} for i, node in enumerate(NODES)],
                  folder="routes")
        for name, own in (("no PID, alive by another record", "none"), ("its own process lingers", "process")):
            with self.subTest(name):
                self.lines.clear()
                self.row("att-owner", owner=True, own=own, age=4 * DAY)
                for node in NODES:
                    self.row("att-" + node, "done", node=node, age=4 * DAY)
                self.close_route(True)
                self.assert_over(routes_active=1)

    def test_a_legacy_row_filled_from_a_same_folder_claude_keeps_the_stage_rule(self):
        # A legacy open owner row (no attempt id, no harness) records a PID and start the collector does
        # not accept (observed from another PID namespace); a live `claude -p` in the same folder has
        # exactly that PID and start, so the collector fills the row from it and the classifier reads it
        # alive. That is not the row's own accepted process: as before, no row after a BLOCKED stage.
        launcher = self.root / "bin" / "claude"
        launcher.parent.mkdir()
        launcher.symlink_to(sys.executable)
        pid, start = self.process([str(launcher), "-c", "import time; time.sleep(300)", "-p"])
        rid, digest, path = self.record["route_id"], self.record["route_hash"], self.route_file
        self.live[None] = "working"
        self.lines.append(
            f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\trunning\trepo\t{self.root}\tlegacy-owner\t"
            "attempt_schema_version=2,transport=headless,execution_surface=registered-headless,registered_worker=1,"
            f"fallback_hop=same-harness-headless,parent_sid={SID},parent_harness=claude,capability=autopilot-code,"
            f"route_id={rid},route_hash={digest},route_file={path},worker_type=owner,dispatch_depth=1,"
            f"owner_route_id={rid},owner_route_file={path},pid={pid},pid_start={start},pid_scope=host-visible,"
            "pid_observer_ns=pid:[4026531999]")
        self.row("att-plan", "done", node="plan")
        self.row("att-execute", "done", node="execute", note="dead-worker-blocked", failure_class="blocked")
        seen = self.assert_over(routes_active=1)
        self.assertEqual(seen["route"]["state"], "working")      # it is read alive, and still not the new path

    def test_a_legacy_row_whose_ended_pid_is_refilled_keeps_the_stage_rule(self):
        # The legacy open owner row (no attempt id, no harness) records the PID and start of an owner that
        # has already ended, accepted as the row's own identity; a live `claude -p` runs in the same folder
        # and the collector fills the row from it. A row with no attempt id never takes the new path.
        ended_pid, ended_start = self.process()
        os.kill(int(ended_pid), 9)
        os.waitpid(int(ended_pid), 0)
        launcher = self.root / "bin" / "claude"
        launcher.parent.mkdir()
        launcher.symlink_to(sys.executable)
        self.process([str(launcher), "-c", "import time; time.sleep(300)", "-p"])
        rid, digest, path = self.record["route_id"], self.record["route_hash"], self.route_file
        self.live[None] = "working"
        self.lines.append(
            f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\trunning\trepo\t{self.root}\tlegacy-owner\t"
            "attempt_schema_version=2,transport=headless,execution_surface=registered-headless,registered_worker=1,"
            f"fallback_hop=same-harness-headless,parent_sid={SID},parent_harness=claude,capability=autopilot-code,"
            f"route_id={rid},route_hash={digest},route_file={path},worker_type=owner,dispatch_depth=1,"
            f"owner_route_id={rid},owner_route_file={path},pid={ended_pid},pid_start={ended_start}")
        self.row("att-plan", "done", node="plan")
        self.row("att-execute", "done", node="execute", note="dead-worker-blocked", failure_class="blocked")
        self.assert_over(routes_active=1)

    def test_a_route_file_that_cannot_be_read_back_keeps_the_stage_rule(self):
        # Route B (an older layout) is open with its own live owner after a BLOCKED stage. Its file is a
        # JSON array from the start, is replaced by one right after the projection validated it, or is
        # removed then. Its closure cannot be read: B reads as before (no row); route A keeps its row.
        record_a, file_a = self.record, self.route_file
        self.row("att-owner", owner=True)
        self.row("att-plan", node="plan")
        a_lines = list(self.lines)
        self.seal([{"id": node, "depends_on": [NODES[i - 1]] if i else []} for i, node in enumerate(NODES)],
                  folder="routes", slug="fixture-route-b")
        record_b, file_b = self.record, self.route_file
        self.assertNotEqual(record_b["route_id"], record_a["route_id"])
        sealed_b = file_b.read_text()
        self.row("att-owner-b", owner=True)
        self.row("att-plan-b", "done", node="plan", parent_attempt_id="att-owner-b")
        self.row("att-execute-b", "done", node="execute", note="dead-worker-blocked", failure_class="blocked",
                 parent_attempt_id="att-owner-b")
        b_lines = self.lines[len(a_lines):]
        self.record, self.route_file = record_a, file_a
        interpret = live._route_records

        def after_projection(change):
            def read(*args, **kwargs):
                change()
                try:
                    return interpret(*args, **kwargs)
                finally:
                    file_b.write_text(sealed_b)        # the next pass projects it validly again
            return read
        for name, change in (("a JSON array from the start", None),
                             ("replaced by an array after the projection", lambda: file_b.write_text("[]")),
                             ("removed after the projection", lambda: file_b.unlink())):
            with self.subTest(name):
                self.lines = a_lines + b_lines
                file_b.write_text("[]" if change is None else sealed_b)
                with mock.patch.object(live, "_route_records",
                                       side_effect=after_projection(change) if change else interpret):
                    self.assert_running("plan")
                    view = __import__("human_wait_state").cached_view(request=False) or {}
                    self.assertEqual([row for row in (view.get("route_panels") or {}).get(KEY, ())
                                      if row.get("id") == record_b["route_id"]], [])
                    fleet = live.build_view_model(collectors.collect_all(include_report_verification=False))
                    b = next((r for r in fleet.routes if r.get("id") == record_b["route_id"]), None)
                    self.assertTrue(b is None or b["current"] is False)

    def test_an_owner_alive_by_anything_but_its_own_process_keeps_the_stage_rule(self):
        # No outcome: the owner row is open and reads alive, but not by its own process: it records no
        # PID, or its PID now belongs to a process with another start. As before: no row after a
        # BLOCKED stage while nothing runs.
        for name, own in (("no PID", "none"), ("PID with another start", "other-start")):
            with self.subTest(name):
                self.lines.clear()
                self.row("att-owner", owner=True, own=own)
                self.row("att-plan", "done", node="plan")
                self.row("att-execute", "done", node="execute", note="dead-worker-blocked", failure_class="blocked")
                self.assert_over(routes_active=1)

    def test_a_cancelled_owner_row_a_live_process_contradicts_does_not_revive_the_route(self):
        # F-64: the replacement owner's row is `cancelled` but a live process carries its attempt, so it
        # reads `working`; beside it the earlier owner's `done` row. No open owner row runs the route.
        self.revived.add("att-owner")
        self.row("att-owner-1", "done", owner=True)
        self.row("att-owner", "cancelled", owner=True, liveness_now="working")
        self.row("att-plan", "done", node="plan")
        self.assert_over(routes_active=1)

    def test_two_live_open_owner_attempts_are_not_guessed(self):
        self.row("att-owner-1", owner=True)
        self.row("att-owner", owner=True)
        self.row("att-plan", "done", node="plan")
        self.row("att-execute", "done", node="execute", note="dead-worker-blocked", failure_class="blocked")
        self.assert_over(routes_active=0)              # as before: a failed stage and no owner read

    def test_ended_or_stopped_routes_do_not_stay(self):
        # The owner's row closed: the route is over (its result row is the panel's for ten
        # minutes only when the route recorded one; here it has none).
        self.row("att-owner", "done", owner=True)
        for node in NODES:
            self.row("att-" + node, "done", node=node)
        self.assert_over(routes_active=0)
        # The owner's row is still open but its attempt is gone: nothing of the route runs.
        self.lines.clear()
        self.row("att-owner", owner=True, liveness_now="dead")
        self.row("att-plan", "done", node="plan", note="dead-worker-blocked", failure_class="blocked")
        self.assert_over(routes_active=0)


class OwnProcessEvidence(unittest.TestCase):
    """What the new path trusts is the collector's own reading of the row (unheld): the PID identity it
    accepted from the registry (``dispatch._authoritative_registry_pid``) and the real classifier's
    evidence for that process."""

    def job(self, meta, borrowed=None):
        from tools.fleet.model import DispatchJob
        job = DispatchJob(key="owner", slug="owner", harness=meta.get("harness"), depth=1, worker_type="owner",
                          attempt_id=meta.get("attempt_id"), route_id="rt-evidencefixture", status="open")
        job.pid, job.proc_start, job.pid_identity_source = dispatch._authoritative_registry_pid(meta)
        if borrowed is not None and job.pid is None:
            # The collector's same-folder fill for a row with no attempt id and no harness (a live
            # `claude -p` there): a PID and start, with no registry identity behind them.
            job.pid, job.proc_start = borrowed
        job._registry_metadata = meta
        dispatch._dispatch_liveness(job, time.time(), track=False)
        return job

    def test_only_the_accepted_own_process_with_its_start_counts(self):
        processes = []
        for _ in range(2):
            child = subprocess.Popen(["sleep", "120"])
            self.addCleanup(lambda child=child: (child.kill(), child.wait()))
            processes.append((child.pid, str(procscan.read_proc_start(child.pid))))
        (pid, start), (other, other_start) = processes
        owner = {"attempt_id": "att-owner", "harness": "codex"}
        for name, meta, borrowed, expected in (
                ("its own process", {**owner, "pid": str(pid), "pid_start": start}, None, True),
                ("its start in proc_start", {**owner, "pid": str(pid), "proc_start": start}, None, True),
                ("another start", {**owner, "pid": str(pid), "pid_start": str(int(start) + 1)}, None, False),
                ("no PID", dict(owner), None, False),
                ("a live row with no attempt id (start in proc_start): not counted, a known limit",
                 {"harness": "codex", "pid": str(pid), "proc_start": start}, None, False),
                ("a legacy row filled from a same-folder process",
                 {"pid": str(pid), "pid_start": start, "pid_scope": "host-visible",
                  "pid_observer_ns": "pid:[4026531999]"}, (pid, start), False)):
            with self.subTest(name):
                self.assertIs(live._own_pid_alive(self.job(meta, borrowed)), expected)
        first = self.job({**owner, "pid": str(pid), "pid_start": start})
        second = self.job({**owner, "attempt_id": "att-owner-2", "pid": str(other), "pid_start": other_start})
        first.liveness = second.liveness = "working"
        self.assertIs(live._running_owner(None, [first]), first)
        self.assertIsNone(live._running_owner(None, [first, second]))     # two alive: not guessed


class FramedLegRoute(unittest.TestCase):
    """A staged leg its frame opened, after the frame closed: the leg runs as itself (11-27)."""

    def test_leg_after_a_finished_frame_keeps_its_row_after_a_blocked_stage(self):
        rid = "rt-legfixture00001"
        view = {"nodes": [{"id": "plan", "state": "done"}, {"id": "execute", "state": "failed"},
                          {"id": "impl-review", "state": "pending"}],
                "capability": "autopilot-code", "capability_mode": "dev", "execution_topology": "staged",
                "effective_intensity": "standard", "cwd": "/fixture-wt/leg", "slug": "leg"}
        record = {"route_id": rid, "capability": "autopilot-code", "capability_mode": "dev",
                  "execution_topology": "staged", "selection": {"shape": "staged"}, "owner_attempt_id": "-"}
        owner = {"key": "route-leg", "depth": 1, "dispatch_depth": 1, "route_node": None, "worker_type": "owner",
                 "harness": "codex", "route_id": rid, "attempt_id": "att-owner", "status": "open",
                 "liveness": "working", "parent_sid": SID, "elapsed_min": 90,
                 # its own registered process, observed alive with its recorded start
                 "state_evidence": {"inputs": {"pid": 4242, "proc_start": "777", "pid_identity_source": "local",
                                               "pid_alive": True, "proc_start_match": True}}}
        chain = [{"route_id": "rt-frame", "capability": "route-frame", "state": "done"},
                 {"route_id": rid, "capability": "autopilot-code", "state": "active",
                  "route_plan": {"decision": "frame/route-decision.json", "digest": "sha256:" + "0" * 64, "index": 0}}]
        session = {"harness": "claude", "session_id": SID, "session_tag": "s1", "cwd": "/fixture-wt/leg",
                   "liveness": "idle", "is_child": False, "title": "supervisor", "route_chain": {"nodes": chain}}
        slot = {"view": view, "record": record, "jobs": [owner], "sessions": [session]}
        now = time.time()
        with tempfile.TemporaryDirectory(prefix="leg-") as tmp:
            owner["owner_route_file"] = str(Path(tmp) / (rid + ".json"))      # the route file it records
            Path(owner["owner_route_file"]).write_text(json.dumps(record))
            with mock.patch.object(live, "_collect_routes", return_value={rid: slot}):
                rows, index = live._session_records({"sessions": [session]}, now, lambda _cwd: "repo")
                routes, _nodes = live._route_records({"resources": []}, rows, index, lambda _cwd: "repo", now)
        leg = next(r for r in routes if r["id"] == rid)
        self.assertEqual((leg["current"], leg["state"], leg["worker_stage"], leg["session_tag"]),
                         (True, "working", "execute", "s1"))


if __name__ == "__main__":
    unittest.main()
