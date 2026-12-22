"""Fleet's `지금 보기`: one worker's own record, read in a window under its route row."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)),
             "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "utilities"))

import attempt_view
from claude_project_dir import encode_project_dir
from tools.fleet import render
from tools.fleet.explorer import live
from tools.fleet.explorer.focus import FocusReader
from tools.fleet.explorer.frame import draw
from tools.fleet.explorer.state import NavState, serialize
from tools.fleet.explorer.types import FocusRequest
from tools.fleet.explorer.view_model import ExplorerViewModel, persistable_view_model
from tools.fleet.tests import explorer_fixture as fixture

RT = "rt-190ccbbe5da99e22"
OWNER, WORKER, NEXT = ("att-" + digit * 32 for digit in "123")
KEY = {"enter": 13, "escape": 27, "f": ord("f"), "up": render.curses.KEY_UP, "down": render.curses.KEY_DOWN,
       "end": render.curses.KEY_END, "home": render.curses.KEY_HOME, "pageup": render.curses.KEY_PPAGE}
ACTION = "지금 보기"


class Records:
    """The same work as each harness records it: a said line, a check that returned twelve lines, and an open edit."""

    CHECK = "python3 tools/check_links.py docs/api.md"
    OUTPUT = "\n".join(["checked 41 links", "broken one", "broken two", "2 broken"] + [f"ok {n}" for n in range(8)])
    SAID = "두 곳이 아직 깨져 있습니다."

    @staticmethod
    def stamp(ago):
        return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() - ago))

    @classmethod
    def tool(cls, harness, ident, name, given, output=None, ago=60):
        """The rows of one call: begun, and returned when ``output`` is given."""
        if harness == "claude":
            rows = [{"type": "assistant", "timestamp": cls.stamp(ago), "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": ident, "name": name, "input": given}]}}]
            if output is not None:
                rows.append({"type": "user", "timestamp": cls.stamp(ago), "message": {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": ident, "content": output}]}})
            return rows
        if harness == "codex":
            command = given.get("command") or f"apply_patch {given['file_path']}"
            item = {"type": "command_execution", "id": ident, "command": f"/usr/bin/zsh -lc '{command}'"}
            rows = [{"type": "item.started", "timestamp": cls.stamp(ago), "item": item}]
            if output is not None:
                rows.append({"type": "item.completed", "timestamp": cls.stamp(ago),
                             "item": {**item, "aggregated_output": output, "exit_code": 0}})
            return rows
        name = {"Bash": "shell"}.get(name, name.lower())
        given = {("filePath" if key == "file_path" else key): value for key, value in given.items()}
        state = {"status": "running" if output is None else "completed", "input": given,
                 **({} if output is None else {"output": output})}
        return [{"type": "tool_use", "timestamp": int((time.time() - ago) * 1000),
                 "part": {"type": "tool", "tool": name, "id": ident, "state": state}}]

    @classmethod
    def said(cls, harness, text, ident="m1", ago=60):
        if harness == "claude":
            return [{"type": "assistant", "timestamp": cls.stamp(ago), "message": {
                "role": "assistant", "content": [{"type": "text", "text": text}]}}]
        if harness == "codex":
            return [{"type": "item.completed", "timestamp": cls.stamp(ago),
                     "item": {"type": "agent_message", "id": ident, "text": text}}]
        return [{"type": "text", "timestamp": int((time.time() - ago) * 1000), "part": {"type": "text", "text": text}}]

    @classmethod
    def work(cls, harness):
        return [*cls.tool(harness, "c1", "Bash", {"command": cls.CHECK}, cls.OUTPUT, ago=120),
                *cls.said(harness, cls.SAID, ago=100),
                *cls.tool(harness, "c2", "Edit", {"file_path": "docs/api.md"}, ago=60)]


class NowViewTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "logs").mkdir()
        self.jobs, self.rows = [], {}
        self.enterContext(mock.patch.multiple(
            render, _EXPLORER_STATE=NavState(view="ROUTES", folds=(("ropen:ROUTES", RT),)), _EXPLORER_FRAME=None,
            _EXPLORER_MODEL=None, _EXPLORER_REPLAY_ACTIVE=False, _HIT_SIZE=None, _EXPLORER_EARLIER=False))
        self.enterContext(mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "Korean"}))
        self.enterContext(mock.patch.object(attempt_view, "_dispatch_roots", lambda: (self.root,)))
        self.enterContext(mock.patch.dict(attempt_view._REGISTRY_READERS, clear=True))
        self.reader = FocusReader(live_jobs=lambda: list(self.jobs), output_reader=fixture.output_reader())

    # -- a route with a running owner and one stage worker -----------------------------------------
    def attempt(self, ident, harness, role, node, *, status="open", **more):
        log = self.root / "logs" / f"x.{ident}.{harness}.jsonl"
        self.rows[ident] = {"attempt_id": ident, "harness": harness, "worker_type": role, "route_id": RT,
                            "route_node": node, "log_file": str(log), "_status": status, **more}
        self.registry()
        return log

    def registry(self):
        lines = []
        for row in self.rows.values():
            meta = ",".join(f"{key}={value}" for key, value in row.items() if key != "_status" and value)
            lines.append(f"2026-12-22T12:00:00Z\t{row['_status']}\t/s\t{self.root}\tfixture\t{meta}\n")
        (self.root / "jobs.log").write_text("".join(lines), encoding="utf-8")
        for reader in attempt_view._REGISTRY_READERS.values():
            reader.checked = -10.0                              # do not wait out the reader's one-second pause

    def end(self, ident):
        self.rows[ident]["_status"] = "done"
        self.registry()

    @staticmethod
    def append(log, rows):
        with log.open("a", encoding="utf-8") as stream:
            stream.write("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))

    def route(self, harness="opencode", role="stage", node="execute", worker=WORKER):
        """The model as Fleet builds it from its jobs: an owner, and the worker its shown stage names."""
        def job(ident, kind, name, depth, at):
            meta = {key: value for key, value in self.rows.get(ident, {}).items() if key != "_status"}
            return SimpleNamespace(
                attempt_id=ident, harness=at, worker_type=kind, route_node=name, depth=depth, status="open", parent_sid="parent",
                liveness="working", elapsed_min=2, model="fixture-model", effort="high", route_id=RT,
                state_evidence={"inputs": {"pid_alive": True, "proc_start_match": True, "pid_identity_source": "registry"}},
                _registry_metadata=meta, _registry_path=str(self.root / "jobs.log"), _log_file=meta.get("log_file"),
                work_projection=SimpleNamespace(route_id=RT, _route_view=None))
        if OWNER not in self.rows:
            self.attempt(OWNER, "claude", "owner", "")
        owner, stage = job(OWNER, "owner", None, 1, self.rows[OWNER]["harness"]), job(worker, role, node, 2, harness)
        record = {"route_id": RT, "route_hash": "sha256:" + RT[3:] + "0" * 48, "owner_attempt_id": OWNER, "capability": "autopilot-code",
                  "execution_topology": "staged", "cwd": str(self.root)}
        view = {"capability": "autopilot-code", "liveness": "working", "nodes": [
            {"id": "plan", "state": "done"},
            {"id": node, "state": "active", "attempt_id": worker, "harness": harness, "job": stage, "elapsed_min": 2},
            {"id": "report", "state": "pending"}]}
        owner.work_projection._route_view = {"record": record, "view": view}
        owner.route_hash = record["route_hash"]
        owner.route_file = str(self.root / (RT + ".json"))
        Path(owner.route_file).write_text(json.dumps(record), encoding="utf-8")
        self.jobs = [owner, stage]
        routes, nodes = live._route_records({"jobs": self.jobs}, [], {}, lambda _: "demo", time.time())
        render._EXPLORER_MODEL = ExplorerViewModel.from_mapping({"routes": routes, "nodes": nodes, "clock": time.time()})

    # -- the screen and its keys ---------------------------------------------------------------------
    def paint(self, cols=120, rows=40):
        frame = draw(render._EXPLORER_MODEL, render._EXPLORER_STATE, cols, rows)
        render._EXPLORER_FRAME, render._HIT_SIZE = frame, (frame.rows, frame.cols)
        return frame

    def text(self, **size):
        return "\n".join(self.paint(**size).text_rows())

    def press(self, *names, **size):
        for name in names:
            frame = self.paint(**size)
            render._explorer_handle(KEY[name], None, (frame.rows, frame.cols))

    def buttons(self, cols=120):
        frame = self.paint(cols)
        return {hit.action[1].attempt: (hit, frame.text_rows()[hit.y]) for hit in frame.hits
                if hit.action[0] == "now-view.open"}

    def open(self, attempt=WORKER):
        """Open it by the mouse, as the row shows it, and read once as the feed does."""
        found = self.buttons()
        self.assertIn(attempt, found, "the row that names the attempt carries 지금 보기")
        hit = found[attempt][0]
        frame = render._EXPLORER_FRAME
        render._explorer_handle(render.curses.KEY_MOUSE, (hit.x0, hit.y, render.curses.BUTTON1_PRESSED),
                                (frame.rows, frame.cols))
        self.read()

    def read(self):
        requests = render._explorer_requests(None, render._EXPLORER_STATE, render._EXPLORER_MODEL)
        self.assertIn("now", requests)
        key, expanded, wants = requests["now"]
        result = self.reader(FocusRequest(key, 1, 0, expanded, wants))
        render._explorer_accept_now_view(result)
        return result.source_records["now"]

    def steps(self):
        """The window's rows between its borders, as text."""
        rows = self.paint().text_rows()
        start = next(index for index, row in enumerate(rows) if "┌─ " + ACTION in row)
        stop = next(index for index, row in enumerate(rows) if index > start and "└─ " in row and "─┘" in row)
        # A wide character's second cell is an empty string, so the right border is found, not counted.
        return [row[35:].rstrip().removesuffix("│").rstrip() for row in rows[start:stop + 1]]

    def picked(self):
        return next(row for row in self.steps() if row.lstrip().startswith("▶"))

    # -- what the window promises ----------------------------------------------------------------------
    def test_each_row_that_names_a_run_has_the_action(self):
        for harness in ("claude", "codex", "opencode"):
            for role in ("stage", "review"):
                with self.subTest(harness=harness, role=role):
                    self.rows = {}
                    self.attempt(WORKER, harness, role, "execute")
                    self.route(harness, role)
                    found = self.buttons()
                    self.assertEqual(set(found), {OWNER, WORKER})
                    self.assertIn("└ owner", found[OWNER][1])
                    self.assertIn("running 2m  " + ACTION, found[WORKER][1])
        narrow = self.buttons(80)
        self.assertEqual(set(narrow), {OWNER, WORKER}, "a narrow table keeps both, below their rows if need be")

    def test_a_called_units_row_opens_its_own_run_and_its_entry_stays_plain_data(self):
        self.attempt(WORKER, "codex", "stage", "execute")
        log = self.attempt(NEXT, "opencode", "review", "unit")
        self.append(log, Records.work("opencode"))
        self.route("codex")
        route = dict(render._EXPLORER_MODEL.routes[0], called=[{
            "id": "rt-0", "attempt": NEXT, "caller": WORKER, "title": "링크 확인", "unit": "code-review", "kind": "code", "field": "code",
            "marker": "working", "state": "working", "harness": "opencode", "model": ["m", "dim"], "effort": "high", "elapsed_min": 3}])
        json.dumps(route["called"])
        render._EXPLORER_MODEL = render._EXPLORER_MODEL.with_updates(routes=(route,))
        for cols in (80, 120):
            self.assertEqual(set(self.buttons(cols)), {OWNER, WORKER, NEXT})
        self.open(NEXT)
        shown = "\n".join(self.steps())
        self.assertIn("code-review · running 3m", shown)
        self.assertIn("python3", shown)
        self.assertNotIn(Records.SAID, shown, "a called reviewer keeps its words until it ends too")

    def test_enter_opens_what_the_arrows_chose_and_the_note_stays_first(self):
        self.attempt(WORKER, "codex", "stage", "execute")
        self.route("codex")
        route = dict(render._EXPLORER_MODEL.routes[0])
        from tools.fleet.explorer.owner_note import Target
        route["owner_note_target"] = Target(RT, "jobs", OWNER, "claude", "a" * 64)
        render._EXPLORER_MODEL = render._EXPLORER_MODEL.with_updates(routes=(route,))
        self.assertIn("한마디  " + ACTION, self.buttons()[OWNER][1])
        self.press("enter")
        self.assertIsNotNone(render._EXPLORER_STATE.owner_note, "Enter alone is still the note")
        self.press("escape", "down")
        self.assertIn("▶" + ACTION, self.buttons()[OWNER][1])
        self.press("down")
        self.assertIn("▶" + ACTION, self.buttons()[WORKER][1])
        self.press("enter")
        self.assertIsNone(render._EXPLORER_STATE.owner_note)
        self.assertEqual(render._EXPLORER_STATE.now_view.target.attempt, WORKER)
        self.press("escape")
        self.assertIsNone(render._EXPLORER_STATE.now_view)
        self.assertNotIn("now", render._explorer_requests(None, render._EXPLORER_STATE, None), "a closed window reads nothing")

    def test_three_harnesses_read_the_same_steps(self):
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                self.rows, self.reader._now_reader, self.reader._now = {}, None, None
                log = self.attempt(WORKER, harness, "stage", "execute")
                log.unlink(missing_ok=True)
                self.append(log, Records.work(harness))
                self.route(harness)
                self.open()
                rows = self.steps()
                self.assertIn("따라가는 중", rows[0])
                self.assertIn("att-22222222", rows[0])
                self.assertIn(harness, rows[1])
                self.assertIn("execute 2/3", rows[1])
                self.assertIn("읽기만", rows[1])
                shown = "\n".join(rows)
                self.assertRegex(shown, r">_   Bash · " + Records.CHECK + r" +12줄 ›")
                self.assertIn("말   " + Records.SAID, shown)
                self.assertRegex(self.picked(), r">_   (Edit · |Bash · apply_patch )docs/api.md +⠋ 지금 · 1m")
                self.assertNotIn("checked 41 links", shown)
                self.press("escape")

    def test_a_supervised_owner_is_read_from_its_native_record(self):
        # Claude: the announced transcript. OpenCode: its database, not the receipts its log keeps.
        home, cwd = self.root / "home", str(self.root)
        log = self.attempt(OWNER, "claude", "owner", "", runtime_home=str(home))
        self.append(log, fixture.supervisor_rows(OWNER, "sid-owner", cwd))
        transcript = home / "projects" / encode_project_dir(cwd) / "sid-owner.jsonl"
        transcript.parent.mkdir(parents=True)
        task = "# Portable Worker Kernel\n\nAssignment:\n깨진 링크를 고친다\n- 지킬 것"
        self.append(transcript, [{"type": "user", "message": {"role": "user", "content": task}}, *Records.work("claude")])
        self.attempt(WORKER, "opencode", "stage", "execute")
        self.route()
        self.open(OWNER)
        rows = self.steps()
        self.assertIn("owner", rows[0])
        self.assertRegex("\n".join(rows), r"과제 .*깨진 링크를 고친다 +2줄 ›")
        self.assertNotIn("Portable Worker Kernel", "\n".join(rows))
        self.assertIn("12줄 ›", "\n".join(rows))

        from tools.fleet.explorer.now_view import steps_from
        from tools.fleet.explorer.output import SourcePlan
        database, receipts = self.root / "oc.db", self.root / "oc.opencode.jsonl"
        fixture.write_opencode_db(database, "ses_nowview", "v2", [
            {"seq": 1, "type": "user", "data": {"text": "링크를 고친다"}},
            {"seq": 2, "type": "assistant", "data": {"time": {}, "content": [
                {"type": "tool", "id": "c1", "name": "read", "state": {"status": "completed", "input": {"path": "a.md"},
                                                                      "content": [{"type": "text", "text": "one\ntwo"}]}},
                {"type": "tool", "id": "c2", "name": "shell", "time": {"created": 1797900000000, "ran": 1797900001000},
                 "state": {"status": "running", "input": {"command": "make check"}}}]}}])
        self.append(receipts, [{"type": "tool_use", "part": {"tool": "read", "id": "c1", "state": {"status": "completed"}}}])
        sources = [attempt_view.Source(receipts, "opencode"), attempt_view.Source(database, "opencode", "opencode-db", "ses_nowview")]
        view = fixture.output_reader(resolver=lambda _: (sources, None)).read(
            "k", "", [SourcePlan("att-oc", "", "opencode", "OC")])
        steps = steps_from(view.events, running=True)
        self.assertEqual([(step.mark, step.name, step.text, step.running) for step in steps],
                         [("task", "", "링크를 고친다", False), ("tool", "Read", "a.md", False), ("tool", "Bash", "make check", True)])
        self.assertEqual((steps[1].output, steps[2].at), ("one\ntwo", 1797900001.0))

    def test_an_opencode_owner_is_read_from_its_own_session_in_the_users_store(self):
        # Its row names no home of its own, and its log keeps a receipt a call: a name, no target and no words.
        store = self.root / "store"
        store.mkdir()
        self.enterContext(mock.patch.dict(os.environ, {"OPENCODE_DATA_DIR": str(store), "OPENCODE_DB": ""}))
        said = {"type": "text", "text": Records.SAID}
        read = {"type": "tool", "id": "c1", "name": "read", "state": {
            "status": "completed", "input": {"path": "a.md"}, "content": [{"type": "text", "text": "one\ntwo"}]}}
        fixture.write_opencode_db(store / "opencode.db", "ses_nowview", "v2", [
            {"seq": 1, "type": "user", "data": {"text": "링크를 고친다"}},
            {"seq": 2, "type": "assistant", "data": {"time": {}, "content": [read, said]}}])
        fixture.write_opencode_db(store / "opencode.db", "ses_another", "v2", [
            {"seq": 1, "type": "assistant", "data": {"time": {}, "content": [{"type": "text", "text": "다른 세션의 말"}]}}])
        log = self.attempt(OWNER, "opencode", "owner", "", runtime_home="shared-service")
        self.append(log, [*fixture.supervisor_rows(OWNER, "ses_nowview", str(self.root)),
                          {"type": "tool_use", "part": {"tool": "read", "id": "c1", "state": {"status": "completed"}}}])
        self.attempt(WORKER, "claude", "stage", "execute")
        self.route("claude")
        self.open(OWNER)
        shown = "\n".join(self.steps())
        self.assertRegex(shown, r"과제 .*링크를 고친다")
        self.assertRegex(shown, r">_ +Read · a\.md +2줄 ›")
        self.assertIn(Records.SAID, shown)
        self.assertNotIn("다른 세션", shown)
        self.rows[OWNER].pop("runtime_home")
        self.registry()
        self.assertEqual([source.kind for source in attempt_view.resolve_sources(OWNER)[0]], ["log"],
                         "a row that does not name the user's store is not looked up there")

    def test_it_follows_new_steps_until_the_reader_goes_up_and_end_follows_again(self):
        log = self.attempt(WORKER, "codex", "stage", "execute")
        self.append(log, Records.work("codex"))
        self.route("codex")
        self.open()
        self.append(log, [*Records.tool("codex", "c2", "Edit", {"file_path": "docs/api.md"}, "ok")[1:],
                          *Records.tool("codex", "c3", "Bash", {"command": "make check"}, ago=1)])
        self.read()
        self.assertIn("make check", self.picked())
        self.press("up")
        self.assertIn("멈춤 · End로 따라가기", self.steps()[0])
        stood = self.picked()
        self.append(log, Records.tool("codex", "c4", "Bash", {"command": "git status"}, ago=0))
        self.read()
        self.assertEqual(self.picked(), stood)
        self.assertIn("git status", "\n".join(self.steps()))
        self.press("end")
        self.assertIn("git status", self.picked())
        self.assertIn("따라가는 중", self.steps()[0])

    def test_a_long_record_keeps_the_readers_place_and_reads_back_when_asked(self):
        log = self.attempt(WORKER, "claude", "stage", "execute")
        for number in range(260):
            self.append(log, Records.said("claude", f"걸음 {number:03d}"))
        self.route("claude")
        self.open()
        self.assertIn("걸음 259", self.picked())
        self.assertNotIn("걸음 000", str(render._EXPLORER_STATE.now_view.steps))
        self.press("home")
        self.assertIn("앞 걸음 더", self.picked())
        self.press("down", "down")
        stood = self.picked()
        self.press("home", "up")
        self.assertTrue(render._EXPLORER_EARLIER, "going up from the first row asks for what came before it")
        self.press("down", "down")
        self.reader.load_earlier(render._explorer_requests(None, render._EXPLORER_STATE, None)["now"][0])
        self.read()
        self.assertEqual(self.picked().split("걸음")[1], stood.split("걸음")[1])
        self.assertIn("걸음 000", "".join(step.text for step in render._EXPLORER_STATE.now_view.steps))

    def test_long_outputs_do_not_leave_the_window_with_a_few_steps(self):
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                self.rows, self.reader._now_reader, self.reader._now = {}, None, None
                log = self.attempt(WORKER, harness, "stage", "execute")
                log.unlink(missing_ok=True)
                for number in range(60):
                    # Every seventh output alone is longer than one bounded read.
                    self.append(log, Records.tool(harness, f"c{number}", "Bash", {"command": f"step {number:02d}"},
                                                  "x" * (90000 if number % 7 == 0 else 9000)))
                self.route(harness)
                self.open()
                shown = [step.text for step in render._EXPLORER_STATE.now_view.steps if step.mark == "tool"]
                self.assertGreaterEqual(len(shown), 20)
                self.assertLess(len(shown), 60, "it does not read the whole record at once")
                self.assertEqual(shown, [f"step {number:02d}" for number in range(60 - len(shown), 60)])
                self.press("escape")

    def test_enter_opens_the_head_of_an_output_and_f_all_of_it(self):
        log = self.attempt(WORKER, "opencode", "stage", "execute")
        self.append(log, Records.work("opencode"))
        self.route()
        self.open()
        self.press("up", "up", "enter")
        rows = self.steps()
        at = next(index for index, row in enumerate(rows) if row.lstrip().startswith("▶"))
        self.assertIn("⌄", rows[at])
        self.assertEqual([row.strip() for row in rows[at + 1:at + 6]],
                         ["│ checked 41 links", "│ broken one", "│ broken two", "│ 2 broken", "│ … (+8줄 생략 · f 전체)"])
        self.assertIn("⏎ 접기 · f 전체", rows[-1])
        self.press("f")
        self.assertIn("│ ok 7", "\n".join(self.steps()))
        self.press("enter")
        self.assertNotIn("checked 41 links", "\n".join(self.steps()))
        self.press("f")
        self.assertIn("│ ok 7", "\n".join(self.steps()))

    def test_a_run_without_a_record_says_so(self):
        self.attempt(WORKER, "codex", "stage", "execute")
        self.route("codex")
        self.open()
        rows = self.steps()
        self.assertIn("기다리는 중", rows[0])
        self.assertIn("기록 없음", "\n".join(rows))
        self.assertIn("0/0", rows[-1])

    def test_the_window_stays_with_its_run_when_the_row_moves_on(self):
        log = self.attempt(WORKER, "codex", "stage", "execute")
        self.append(log, Records.work("codex"))
        self.route("codex")
        self.open()
        self.end(WORKER)
        self.read()
        rows = self.steps()
        self.assertIn("끝남", rows[0])
        self.assertNotIn("지금 ·", "\n".join(rows))
        later = self.attempt(NEXT, "codex", "stage", "execute")
        self.append(later, Records.said("codex", "다른 실행의 말"))
        self.route("codex", worker=NEXT)
        record = self.read()
        self.assertEqual(record["attempt"], WORKER)
        rows = self.steps()
        self.assertIn("실행 바뀜", rows[0])
        self.assertIn("att-22222222", rows[0])
        self.assertIn(Records.SAID, "\n".join(rows))
        self.assertNotIn("다른 실행의 말", "\n".join(rows))
        # A late read of another attempt never lands in this window.
        before = render._EXPLORER_STATE.now_view
        render._explorer_accept_now_view(SimpleNamespace(source_records={"now": dict(record, attempt=NEXT, steps=())}))
        self.assertEqual(render._EXPLORER_STATE.now_view, before)

    def test_a_running_reviewer_shows_its_tools_only_and_its_words_when_it_ended(self):
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                self.rows, self.reader._now_reader, self.reader._now = {}, None, None
                log = self.attempt(WORKER, harness, "review", "impl-review")
                log.unlink(missing_ok=True)
                self.append(log, [*Records.work(harness),
                                  *Records.tool(harness, "c3", "Bash", {"command": "echo 'verdict FAIL' > r.md"}, "FAIL\nwhy")])
                self.route(harness, "review", "impl-review")
                self.open()
                held = json.dumps([str(self.read()), str(render._EXPLORER_STATE)], ensure_ascii=False)
                shown = "\n".join(self.steps())
                self.assertIn("reviewer", shown)
                self.assertRegex(shown, r">_   python3")
                self.assertIn("끝난 뒤에 열립니다", shown)
                self.press("up", "up", "enter", "f")
                for text in (Records.SAID, "verdict", "checked 41 links", "why"):
                    self.assertNotIn(text, held)
                    self.assertNotIn(text, "\n".join(self.steps()))
                self.end(WORKER)
                self.read()
                shown = "\n".join(self.steps())
                self.assertIn("끝남", shown)
                self.assertIn(Records.SAID, shown)
                self.press("escape")

    def test_what_was_read_stays_on_this_screen(self):
        log = self.attempt(WORKER, "claude", "stage", "execute")
        self.append(log, Records.work("claude"))
        self.route("claude")
        self.open()
        for kept in (serialize(render._EXPLORER_STATE), persistable_view_model(render._EXPLORER_MODEL)):
            self.assertNotIn(Records.SAID, str(kept))
            self.assertNotIn(WORKER, str(kept))

    def test_the_live_feed_reads_only_while_the_window_is_open(self):
        log = self.attempt(WORKER, "codex", "stage", "execute")
        self.append(log, Records.work("codex"))
        self.route("codex")
        snapshot = SimpleNamespace(sessions=(), jobs=tuple(self.jobs), display_snapshot=None)
        feed = render._ExplorerFeed(self.reader, 0.05)
        self.addCleanup(feed.stop)

        def tick():
            feed.update(render._EXPLORER_STATE, 1, time.monotonic(), snapshot)
            render._explorer_accept_now_view(feed.results.get("now"))
        with mock.patch.object(self.reader, "read_now", wraps=self.reader.read_now) as read, \
                mock.patch("tools.fleet.explorer.focus.read_pane_map", return_value={}):
            tick()
            read.assert_not_called()
            self.press("down", "enter")
            self.assertEqual(render._EXPLORER_STATE.now_view.target.attempt, WORKER)
            deadline = time.monotonic() + 10
            while not render._EXPLORER_STATE.now_view.steps and time.monotonic() < deadline:
                tick()
                time.sleep(0.02)
            self.assertIn(Records.SAID, "\n".join(self.steps()))
            self.press("escape")
            tick()
            self.assertIsNone(feed.results.get("now"))
            self.assertNotIn("now", feed.selected)


if __name__ == "__main__":
    unittest.main(verbosity=2)
