"""Fleet's note action sends one correction to the exact selected owner."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)),
             "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

from collections import deque
from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import time
import unittest
from unittest import mock
import uuid

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "utilities"))

import dispatch_owner_input as owner_input
from dispatch_contract import hold_supervisor_lease, supervisor_lease_path
from tools.fleet import render
from tools.fleet.render_input import KEY_PASTE
from tools.fleet.explorer import live
from tools.fleet.explorer.frame import draw
from tools.fleet.explorer.state import NavState, serialize
from tools.fleet.explorer.view_model import ExplorerViewModel, persistable_view_model


class OwnerNoteTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.jobs = self.root / "jobs.log"
        self.route_id = "rt-d57b96346ad75fc1"
        self.route_file = self.root / (self.route_id + ".json")
        self.state = NavState(view="ROUTES", folds=(("ropen:ROUTES", self.route_id),))
        self.pump = mock.Mock()
        self.pump.poll.return_value = None
        self.pump.running = False
        self.enterContext(mock.patch.multiple(
            render, _EXPLORER_STATE=self.state, _EXPLORER_FRAME=None,
            _EXPLORER_REPLAY_ACTIVE=False, _EXPLORER_QUESTION_QUEUE=deque(),
            _EXPLORER_QUESTION_RESULTS=deque(), _EXPLORER_QUESTION_PUMP=self.pump,
            _EXPLORER_MODEL=None, _HIT_SIZE=None,
        ))
        self.enterContext(mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "Korean"}))

    def owner(self, harness="codex", *, role="owner"):
        self.attempt = "att-" + uuid.uuid4().hex
        route_hash = "sha256:" + self.route_id[3:] + "0" * 48
        node = {"owner": "one-shot", "stage": "code-execute", "review": "impl-review"}[role]
        depth = 1 if role == "owner" else 2
        self.record = {"route_id": self.route_id, "route_hash": route_hash,
                       "owner_attempt_id": self.attempt if role == "owner" else "-",
                       "capability": "autopilot-code", "execution_topology": "one-shot-owner",
                       "cwd": str(self.root)}
        self.route_file.write_text(json.dumps(self.record), encoding="utf-8")
        lease = supervisor_lease_path(self.jobs, self.attempt)
        self.meta = {
            "attempt_id": self.attempt, "attempt_schema_version": "2", "worker_type": role,
            "dispatch_depth": str(depth), "harness": harness, "transport": "headless",
            "execution_surface": "registered-headless", "registered_worker": "1", "launch_started": "1",
            "completion_delivery": ("app-server-supervised" if harness == "codex" else "session-resume-supervised"),
            "supervisor_lease": "flock-v1", "supervisor_lease_file": str(lease),
            "supervisor_lease_nonce": "d" * 64, "parent_sid": "synthetic-parent",
            "route_id": self.route_id, "route_hash": route_hash, "route_file": str(self.route_file),
            "route_node": node,
        }
        self.write_registry()
        self.job = SimpleNamespace(
            **self.meta, depth=depth, status="open", liveness="working", elapsed_min=4,
            state_evidence={"inputs": {"pid_alive": True, "proc_start_match": True,
                                       "pid_identity_source": "registry"}},
            _registry_path=self.jobs, _registry_metadata=self.meta,
        )
        view = {"capability": "autopilot-code", "liveness": "working",
                "nodes": [{"id": node, "state": "active", "attempt_id": self.attempt,
                           "harness": harness, "job": self.job, "elapsed_min": 4}]}
        self.job.work_projection = SimpleNamespace(
            route_id=self.route_id, _route_view={"record": self.record, "view": view})
        routes, nodes = live._route_records({"jobs": [self.job]}, [], {}, lambda _: "demo", time.time())
        render._EXPLORER_MODEL = ExplorerViewModel.from_mapping({"routes": routes, "nodes": nodes})
        if role == "owner":
            self.enterContext(hold_supervisor_lease(self.jobs, self.attempt, lease))
            transport = "codex-active-turn" if harness == "codex" else f"{harness}-next-turn"
            return owner_input.OwnerInput(self.jobs, self.attempt, "synthetic-thread", transport, lambda _: None)

    def write_registry(self, *, status="open"):
        self.jobs.write_text(self.registry_line(self.meta, status), encoding="utf-8")

    def registry_line(self, meta, status="open"):
        metadata = ",".join(f"{key}={value}" for key, value in meta.items())
        return f"2026-11-30T12:00:00Z\t{status}\t/synthetic\t{self.root}\tfixture\t{metadata}\n"

    def paint(self, cols=120):
        frame = draw(render._EXPLORER_MODEL, render._EXPLORER_STATE, cols, 40)
        render._EXPLORER_FRAME = frame
        render._HIT_SIZE = (frame.rows, frame.cols)
        return frame

    def open_note(self, *, keyboard=False):
        frame = self.paint()
        hits = [hit for hit in frame.hits if hit.action[0] == "owner-note.open"]
        self.assertEqual(len(hits), 1, "one note action on the selected owner row")
        hit = hits[0]
        self.assertIn("한마디", frame.text_rows()[hit.y])
        self.assertIn("owner", frame.text_rows()[hit.y])
        if keyboard:
            render._explorer_handle(13)
        else:
            render._explorer_handle(render.curses.KEY_MOUSE,
                                    (hit.x0, hit.y, render.curses.BUTTON1_PRESSED),
                                    (frame.rows, frame.cols))
        self.assertIsNotNone(render._EXPLORER_STATE.owner_note)

    def paste(self, text="검증부터 이어 주세요.\n이 줄도 함께 보냅니다."):
        render._explorer_handle(KEY_PASTE, text)

    def accept_worker_result(self):
        self.assertIsNotNone(render._explorer_question_worker())
        render._explorer_question_pump_tick()

    def receipt_text(self, word, cols=120):
        rows = [row for row in self.paint(cols).text_rows() if "└ owner" in row]
        row = next((row for row in rows if word in row), None)
        self.assertIsNotNone(row, (word, rows))
        return row

    def test_open_submit_and_repeat_enter_share_one_correction(self):
        self.owner()
        self.open_note()
        self.paste()
        self.assertIn("이 줄도 함께 보냅니다.", "\n".join(self.paint().text_rows()))
        self.assertEqual(owner_input.inspect(self.jobs, self.attempt)["requests"], [])
        self.assertNotIn("검증부터", str(serialize(render._EXPLORER_STATE)))
        self.assertNotIn(str(self.jobs), str(persistable_view_model(render._EXPLORER_MODEL)))
        with mock.patch.object(owner_input, "submit", wraps=owner_input.submit) as submit:
            render._explorer_handle(13)
            self.assertEqual(len(render._EXPLORER_QUESTION_QUEUE), 1)
            self.accept_worker_result()
            self.paint()
            render._explorer_handle(13)
            draft = render._EXPLORER_STATE.owner_note
            self.assertIsNotNone(draft)
            self.assertEqual(draft.text, "")
            self.paint()
            render._explorer_handle(13)
            self.paint()
            self.assertFalse(render._EXPLORER_QUESTION_QUEUE)
            submit.assert_called_once()
            self.assertEqual(submit.call_args.args[:2], (self.jobs, self.attempt))
            self.assertEqual(len(owner_input.inspect(self.jobs, self.attempt)["requests"]), 1)
            self.assertEqual(owner_input.inspect(self.jobs, self.attempt)["requests"][0]["id"],
                             submit.call_args.args[3])
            args, kwargs = submit.call_args
        self.assertTrue(owner_input.submit(*args, **kwargs)["duplicate"])
        self.assertEqual(len(owner_input.inspect(self.jobs, self.attempt)["requests"]), 1)

    def test_four_receipt_states_follow_existing_selected_read(self):
        for resolution in ("received", "undelivered", "unknown"):
            with self.subTest(resolution=resolution):
                render._EXPLORER_STATE = self.state
                consumer = self.owner()
                self.open_note(keyboard=True)
                self.paste()
                render._explorer_handle(13)
                self.accept_worker_result()
                self.receipt_text("대기", cols=80)
                if resolution == "received":
                    consumer.prepare("fixture turn")
                    with mock.patch.object(owner_input.time, "time", return_value=1_796_045_400):
                        consumer.started("synthetic-turn")
                    consumer.completed("synthetic-turn")
                    word = "받음 확인 " + time.strftime("%H:%M", time.localtime(1_796_045_400))
                else:
                    if resolution == "unknown":
                        consumer.take("active-turn")
                    consumer.close()
                    word = "미전달" if resolution == "undelivered" else "확인 못 함"
                render._explorer_refresh_owner_note()
                self.accept_worker_result()
                self.receipt_text(word, cols=80)

    def test_three_harnesses_explain_timing_and_submit_to_the_same_api(self):
        for harness in ("codex", "claude", "opencode"):
            with self.subTest(harness=harness):
                render._EXPLORER_STATE = self.state
                consumer = self.owner(harness)
                self.open_note(keyboard=True)
                shown = "\n".join(self.paint().text_rows())
                self.assertIn("지금 차례" if harness == "codex" else "다음 차례", shown)
                self.assertIn(harness, shown)
                self.paste("Read the fixture first.")
                render._explorer_handle(13)
                self.accept_worker_result()
                if harness == "codex":
                    server = SimpleNamespace(next_id=7, send=mock.Mock())
                    consumer.active_turn = "current-turn"
                    consumer.tick(server)
                    message = server.send.call_args.args[0]
                    self.assertEqual(message["method"], "turn/steer")
                    self.assertEqual(message["params"]["expectedTurnId"], "current-turn")
                    self.assertIn("Read the fixture first.", message["params"]["input"][0]["text"])
                    consumer.response({"id": 7, "result": {"turnId": "current-turn"}})
                else:
                    self.assertIn("Read the fixture first.", consumer.prepare("synthetic next turn"))
                    consumer.started("next-turn")
                render._explorer_refresh_owner_note()
                self.accept_worker_result()
                self.receipt_text("받음 확인")

    def test_changed_owner_is_never_redirected_even_if_the_frame_is_old(self):
        for source in ("route", "registry"):
            with self.subTest(source=source):
                render._EXPLORER_STATE = self.state
                self.owner()
                self.open_note()
                self.paste()
                replacement = "att-" + uuid.uuid4().hex
                if source == "route":
                    self.route_file.write_text(
                        json.dumps(dict(self.record, owner_attempt_id=replacement)), encoding="utf-8")
                else:
                    lease = supervisor_lease_path(self.jobs, replacement)
                    other = dict(self.meta, attempt_id=replacement, supervisor_lease_file=str(lease))
                    with self.jobs.open("a", encoding="utf-8") as jobs:
                        jobs.write(self.registry_line(other))
                    self.enterContext(hold_supervisor_lease(self.jobs, replacement, lease))
                    owner_input.OwnerInput(self.jobs, replacement, "successor-thread", "codex-active-turn", lambda _: None)
                # The prior input channel and lease are still readable, as is the painted frame.
                render._explorer_handle(13)
                self.accept_worker_result()
                self.receipt_text("미전달 — 대상 바뀜", cols=80)
                self.assertEqual(owner_input.inspect(self.jobs, self.attempt)["requests"], [])
                if source == "registry":
                    self.assertEqual(owner_input.inspect(self.jobs, replacement)["requests"], [])

    def test_replaced_owner_keeps_pending_then_undelivered_receipt(self):
        consumer = self.owner()
        self.open_note()
        self.paste()
        render._explorer_handle(13)
        self.accept_worker_result()
        self.receipt_text("대기", cols=80)

        model = render._EXPLORER_MODEL
        route, = model.routes
        successor = replace(route["owner_note_target"], attempt="att-" + uuid.uuid4().hex,
                            identity="e" * 64)
        render._EXPLORER_MODEL = model.with_updates(
            routes=(dict(route, owner_note_target=successor),))
        with self.subTest(state="pending"):
            self.receipt_text("대기 — 대상 바뀜", cols=80)
        consumer.close()
        render._explorer_refresh_owner_note()
        self.accept_worker_result()
        with self.subTest(state="undelivered"):
            self.receipt_text("미전달 — 대상 바뀜", cols=80)
        self.assertEqual([item["state"] for item in owner_input.inspect(self.jobs, self.attempt)["requests"]],
                         ["undelivered"])

    def test_finished_owner_is_undelivered_without_changed_target(self):
        self.owner()
        self.open_note()
        self.paste()
        self.write_registry(status="done")
        render._explorer_handle(13)
        self.accept_worker_result()
        self.assertNotIn("대상 바뀜", self.receipt_text("미전달", cols=80))
        self.assertEqual(owner_input.inspect(self.jobs, self.attempt)["requests"], [])

    def test_missing_lease_is_undelivered_without_changed_target(self):
        self.owner()
        self.open_note()
        self.paste()
        with mock.patch.object(owner_input, "supervisor_lease_is_held", return_value=False):
            render._explorer_handle(13)
            self.accept_worker_result()
        self.assertNotIn("대상 바뀜", self.receipt_text("미전달", cols=80))
        self.assertEqual(owner_input.inspect(self.jobs, self.attempt)["requests"], [])

    def test_recovered_inspect_resolves_an_unstored_submission(self):
        self.owner()
        self.open_note()
        self.paste()
        route = self.route_file.read_text(encoding="utf-8")
        self.route_file.write_text("{not json", encoding="utf-8")
        render._explorer_handle(13)
        self.accept_worker_result()
        self.receipt_text("확인 못 함", cols=80)
        self.route_file.write_text(route, encoding="utf-8")
        render._explorer_refresh_owner_note()
        self.accept_worker_result()
        self.receipt_text("미전달", cols=80)
        self.assertEqual(owner_input.inspect(self.jobs, self.attempt)["requests"], [])

    def test_restored_view_reads_the_latest_fleet_receipt_once(self):
        self.owner()
        target = render._EXPLORER_MODEL.routes[0]["owner_note_target"]
        owner_input.submit(self.jobs, self.attempt, "Older note", "fleet-" + uuid.uuid4().hex,
                           expected_live_target=target.identity)
        self.open_note()
        self.paste()
        render._explorer_handle(13)
        self.accept_worker_result()
        latest = render._EXPLORER_STATE.owner_receipts[0]
        owner_input.submit(self.jobs, self.attempt, "CLI note", "input-" + uuid.uuid4().hex,
                           expected_live_target=target.identity)
        self.receipt_text("대기", cols=80)
        saved = json.loads(json.dumps(serialize(render._EXPLORER_STATE)))
        render._EXPLORER_STATE = NavState.from_value(saved)
        self.assertEqual(render._EXPLORER_STATE.owner_receipts, ())

        screen = mock.Mock()
        screen.getmaxyx.return_value = (40, 80)
        with mock.patch.object(owner_input, "inspect", wraps=owner_input.inspect) as inspect:
            for _ in range(2):
                render._draw_explorer(screen, None, frame=self.paint(80))
            self.assertEqual(len(render._EXPLORER_QUESTION_QUEUE), 1)
            self.accept_worker_result()
            render._draw_explorer(screen, None, frame=self.paint(80))
            inspect.assert_called_once_with(self.jobs, self.attempt)
        self.assertEqual(render._EXPLORER_STATE.owner_receipts, (latest,))
        self.assertFalse(render._EXPLORER_QUESTION_QUEUE)
        self.receipt_text("대기", cols=80)

    def test_stage_and_review_rows_have_no_note_hit(self):
        self.owner()
        self.open_note(keyboard=True)
        render._explorer_handle(27)
        for role in ("stage", "review"):
            with self.subTest(role=role):
                self.owner(role=role)
                frame = self.paint()
                self.assertTrue(any("worker" in row for row in frame.text_rows()))
                self.assertFalse(any(hit.action[0] == "owner-note.open" for hit in frame.hits))
                render._explorer_handle(13)
                self.assertIsNone(render._EXPLORER_STATE.owner_note)
                self.assertFalse(render._EXPLORER_QUESTION_QUEUE)

    def test_escape_drops_the_text_without_submitting(self):
        self.owner()
        self.open_note(keyboard=True)
        self.paste()
        self.assertIsNotNone(render._EXPLORER_STATE.owner_note)
        render._explorer_handle(27)
        self.assertIsNone(render._EXPLORER_STATE.owner_note)
        self.assertFalse(render._EXPLORER_QUESTION_QUEUE)
        self.assertEqual(owner_input.inspect(self.jobs, self.attempt)["requests"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
