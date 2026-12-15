"""12-08: what the shell panel's SHELL box reads, collected once (the person: "그 세션이 돌리는 쉘이나 명령들이 패널에 떴으면").

1. Claude ``run_in_background``: the Bash ``description`` is kept (redacted as the command is) and names the row; the
   acknowledgement alone is unknown, the task notification ends it (``exit code 0`` done, ``exit code 3`` its code).
2. Codex 0.171: an ``exec`` cell that answers ``Script running with cell ID N`` is a running job named by its cell; the
   ``item_completed``/``CommandExecution`` that spanned its yield gives it its command and exit code; a ``wait`` on the
   cell that says ``Script completed``/``Script failed`` ends it. Replacing the host retires its cells. A cell
   awaiting only one poll can also end with the corresponding command-session allocation and turn.
3. OpenCode v2: a background ``shell`` row, running then exited with its code, with its output's last line.
4. The output's last lines: read only when the file's size changed (one read of its last 4 KiB), after ``\\n`` or
   ``\\r``, with terminal escapes and control characters cleaned and secrets redacted as a command's are.
5. A finished job stays 15 minutes (Fleet's afterglow), running ones first, newest first.
6. The producer hands each displayed session's rows to the panel's cache, for a session with no route too; a
   malformed row never reaches it.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import json
import re
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "utilities"), str(ROOT)]

from fleet.collectors import opencode, shell_jobs  # noqa: E402

NOW = time.time()


def iso(at):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(at)) + ".%03dZ" % int(at % 1 * 1000)


class ShellBoxRowsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)

    def write(self, path, rows):
        with open(path, "a", encoding="utf-8") as stream:
            for row in rows:
                stream.write(json.dumps(row) + "\n")

    # 1 ---------------------------------------------------------------------------------------------
    def test_claude_background_bash_keeps_its_description_and_ends_with_its_code(self):
        path, output = self.root / "claude.jsonl", self.root / "tasks" / "b7task01.output"
        output.parent.mkdir()
        output.write_text("collecting\n1532 passed, 3 failed in 12.0s\n")
        call = lambda cid, desc: {"type": "assistant", "sessionId": "sid-a", "timestamp": iso(NOW - 600), "message": {"content": [
            {"type": "tool_use", "name": "Bash", "id": cid, "input": {"command": "pytest -x --token=abc123", "description": desc,
                                                                    "run_in_background": True}}]}}
        ack = lambda cid, task: {"type": "user", "sessionId": "sid-a", "timestamp": iso(NOW - 599), "toolUseResult": {"backgroundTaskId": task},
                                 "message": {"content": [{"type": "tool_result", "tool_use_id": cid, "content":
                                             "Command running in background with ID: %s. Output is being written to: %s" % (task, output)}]}}
        self.write(path, [call("toolu_01", "Run the whole suite PASSWORD=hunter2"), ack("toolu_01", "b7task01"), call("toolu_02", None),
                          ack("toolu_02", "b7task02")])
        rows = shell_jobs.panel_shell_rows(shell_jobs.read_claude_jobs(str(path), session_id="sid-a", now=NOW), now=NOW)
        self.assertEqual([r["state"] for r in rows], ["unknown", "unknown"])
        self.assertEqual([r["kind"] for r in rows], ["background", "background"])   # 12-09: the SHELL box's second row words it
        named = next(r for r in rows if r["description"])
        self.assertEqual(named["description"], "Run the whole suite [redacted]")
        self.assertEqual(named["command"], "pytest -x [redacted]")
        self.assertEqual(named["tail"], ["collecting", "1532 passed, 3 failed in 12.0s"])
        self.assertEqual(named["output"], str(output))
        unnamed = next(r for r in rows if not r["description"])
        self.assertEqual(unnamed["command"], "pytest -x [redacted]")
        note = lambda task, cid, summary: {"type": "user", "sessionId": "sid-a", "timestamp": iso(NOW - 60), "promptSource": "system",
                                           "turnOrigin": "task_notification", "origin": {"kind": "task-notification", "producer": "session-task"},
                                           "message": {"content": "<task-notification><task-id>%s</task-id><tool-use-id>%s</tool-use-id>"
                                                       "<status>completed</status><summary>%s</summary></task-notification>" % (task, cid, summary)}}
        self.write(path, [note("b7task01", "toolu_01", "Background command finished with exit code 3"),
                          note("b7task02", "toolu_02", "Background command finished with exit code 0")])
        rows = shell_jobs.panel_shell_rows(shell_jobs.read_claude_jobs(str(path), session_id="sid-a", now=NOW), now=NOW)
        self.assertEqual(sorted((r["state"], r["exit"], r["elapsed_s"]) for r in rows), [("done", 0, 540), ("done", 3, 540)])

    def test_a_claude_writer_seen_this_collection_runs(self):
        job = {"harness": "claude", "session_id": "s", "source_generation": "1", "source_locator": "/x", "native_id": "t",
               "native_status": "acknowledged", "started_at": NOW - 30, "current_generation_valid": True,
               "current_execution_state": "running", "current_execution_source": "process.exact-descendant-writable-output-fd",
               "current_execution_at": NOW}
        self.assertEqual(shell_jobs.panel_shell_rows([shell_jobs.normalize_job(job, now=NOW)], now=NOW)[0]["state"], "running")
        retired = dict(job, current_generation_valid=False)
        self.assertEqual(shell_jobs.panel_shell_rows([shell_jobs.normalize_job(retired, now=NOW)], now=NOW)[0]["state"], "unknown")

    # 2 ---------------------------------------------------------------------------------------------
    @staticmethod
    def codex_call(name, call_id, at, arguments=None, *, script="await tools.exec_command({cmd: 'x'})"):
        payload = ({"type": "custom_tool_call", "name": name, "call_id": call_id, "input": script}
                   if arguments is None else {"type": "function_call", "name": name, "call_id": call_id, "arguments": json.dumps(arguments)})
        return {"timestamp": iso(at), "type": "response_item", "payload": payload}

    @staticmethod
    def codex_output(call_id, at, first, *, listed=True):
        text = first + "\nWall time 30.0 seconds\nOutput:\nScript running with cell ID 99\n"
        kind = "custom_tool_call_output" if listed else "function_call_output"
        return {"timestamp": iso(at), "type": "response_item",
                "payload": {"type": kind, "call_id": call_id, "output": [{"type": "input_text", "text": text}] if listed else text}}

    @staticmethod
    def codex_command(started, completed, command, code, status="completed", *, turn_id=None,
                      process_id="4242", item_id="exec-1", cwd="/tmp"):
        return {"timestamp": iso(completed), "type": "event_msg", "payload": {
            "type": "item_completed", "thread_id": "thr-a", "turn_id": turn_id,
            "started_at_ms": int(started * 1000), "completed_at_ms": int(completed * 1000),
            "item": {"type": "CommandExecution", "id": item_id, "command": ["/bin/zsh", "-lc", command], "exit_code": code,
                     "cwd": cwd,
                     "status": status, "source": "unified_exec_startup", "process_id": process_id, "aggregated_output": "API_KEY=zzz"}}}

    @staticmethod
    def codex_turn(kind, turn_id, at, *, thread_id="thr-a"):
        return {"timestamp": iso(at), "type": "event_msg",
                "payload": {"type": kind, "thread_id": thread_id, "turn_id": turn_id}}

    @staticmethod
    def codex_sessions(at, sessions, *, full=False):
        return {"timestamp": iso(at), "type": "world_state", "payload": {
            "full": full, "state": {"command_sessions": {"sessions": sessions}}}}

    def codex_batch_and_ticks(self, label, events):
        def read(path):
            jobs = shell_jobs.read_codex_jobs(path, session_id="thr-a", now=NOW)
            return [(j["cell_id"], j["lifecycle_state"], j.get("exit_code")) for j in jobs]

        batch = self.root / f"{label}-batch.jsonl"
        ticks = self.root / f"{label}-ticks.jsonl"
        self.write(batch, events)
        for event in events:
            self.write(ticks, [event])
            incremental = read(ticks)
        self.assertEqual(incremental, read(batch))
        return incremental

    def test_codex_competing_synchronous_call_cannot_end_a_yielded_cell(self):
        start = int(NOW) - 60
        for suffix, cwd in (("same", "/tmp/first"), ("different", "/tmp/other")):
            with self.subTest(cwd=cwd):
                script = 'const r=await tools.exec_command({cmd:"./run.sh",workdir:%s});text(r.output)'
                events = [
                    self.codex_turn("task_started", "turn", start),
                    self.codex_call("exec", "yielding", start + 1, script=script % '"/tmp/first"'),
                    self.codex_call("exec", "synchronous", start + 2, script=script % json.dumps(cwd)),
                    self.codex_output("yielding", start + 4, "Script running with cell ID 3"),
                    self.codex_command(start + 3, start + 5, "./run.sh", 0, turn_id="turn", cwd=cwd),
                    self.codex_output("synchronous", start + 6, "Script completed"),
                    self.codex_turn("task_complete", "turn", start + 7),
                    self.codex_turn("task_started", "next", start + 8),
                ]
                self.assertEqual(self.codex_batch_and_ticks(suffix, events), [("3", "running", None)])

    def test_codex_write_stdin_does_not_end_from_late_reused_handle_event(self):
        start = int(NOW) - 60
        script = 'const r=await tools.write_stdin({session_id:4242,chars:""});text(r.output)'
        for old_started in (start - 2, start + 1):
            with self.subTest(old_started=old_started):
                events = [
                    self.codex_turn("task_started", "turn", start),
                    self.codex_sessions(start + 0.5, {"4242": {"session_id": 4242, "status": "Running"}}, full=True),
                    self.codex_sessions(start + 1, {"4242": None}),
                    self.codex_sessions(start + 2, {"4242": {"session_id": 4242, "status": "Running"}}),
                    self.codex_call("exec", "poll-new", start + 3, script=script),
                    self.codex_output("poll-new", start + 4, "Script running with cell ID 8"),
                    self.codex_command(old_started, start + 5, "old", 0,
                                       turn_id="turn", item_id="old-generation"),
                    self.codex_sessions(start + 6, {"4242": {"status": "Exited"}}),
                    self.codex_turn("task_complete", "turn", start + 7),
                ]
                self.assertEqual(self.codex_batch_and_ticks(str(old_started), events), [("8", "running", None)])

    def test_cold_catchup_first_tick_codex_running(self):
        # 12-10 cold read: a cell started near byte 0 must still surface on the
        # first tick behind 8 MiB of later history (no tail-only read).
        path = self.root / "rollout-cold.jsonl"
        t0 = NOW - 300
        self.write(path, [
            self.codex_call("exec", "c-1", t0), self.codex_output("c-1", t0 + 10, "Script running with cell ID 3")])
        prefix = b'{"type":"other","pad":"'
        pad_line = prefix + b"x" * (8192 - len(prefix) - len(b'"}\n')) + b'"}\n'
        with open(path, "ab") as stream:
            stream.write(pad_line * 1024)
        jobs = shell_jobs.read_codex_jobs(str(path), session_id="thr-a", now=NOW)
        rows = shell_jobs.panel_shell_rows(jobs, now=NOW)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["state"], rows[0]["cell"]), ("running", "3"))
        source_key = ("codex", str(path), "thr-a", None)
        self.assertEqual(shell_jobs.source_status(str(path), source_key)["state"], "observed")

    def test_codex_exec_cell_runs_takes_its_command_and_ends_on_its_wait(self):
        path = self.root / "rollout.jsonl"
        t0 = NOW - 300
        self.write(path, [
            self.codex_call("exec", "c-sync", t0 - 30), self.codex_output("c-sync", t0 - 29, "Script completed"),
            self.codex_call("exec", "c-1", t0), self.codex_output("c-1", t0 + 10, "Script running with cell ID 3")])
        read = lambda: shell_jobs.panel_shell_rows(shell_jobs.read_codex_jobs(str(path), session_id="thr-a", now=NOW), now=NOW)
        rows = read()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["state"], rows[0]["cell"], rows[0]["command"], rows[0]["started_at"]), ("running", "3", None, shell_jobs.parse_time(iso(t0))))
        self.assertEqual(rows[0]["tail"], [])           # Codex keeps no output file
        self.assertEqual(rows[0]["kind"], "exec")
        self.write(path, [
            self.codex_command(t0 - 50, t0 - 40, "git status", 0),                # before the yield: not the cell's
            self.codex_command(t0 + 1, NOW - 100, "pytest -x tests --password=pw", 3)])
        rows = read()                                    # named, and still running: a name never ends the cell
        self.assertEqual([(r["state"], r["exit"], r["command"]) for r in rows], [("running", None, "pytest -x tests [redacted]")])
        self.write(path, [
            self.codex_call("wait", "w-1", NOW - 99, {"cell_id": "3", "yield_time_ms": 30000}),
            self.codex_output("w-1", NOW - 98, "Script completed", listed=False)])
        rows = read()
        self.assertEqual([(r["state"], r["exit"], r["command"], r["cell"], r["kind"]) for r in rows],
                         [("done", 3, "pytest -x tests [redacted]", "3", "exec")])
        # A failed cell without a command it can name keeps its cell and fails.
        self.write(path, [self.codex_call("exec", "c-2", NOW - 50), self.codex_output("c-2", NOW - 49, "Script running with cell ID g1:7"),
                          self.codex_call("wait", "w-2", NOW - 20, {"cell_id": "g1:7"}),
                          self.codex_output("w-2", NOW - 19, "Script failed", listed=False)])
        failed = read()[0]
        self.assertEqual((failed["state"], failed["failed"], failed["exit"], failed["cell"], failed["command"]), ("done", True, None, "g1:7", None))

    def test_codex_named_cell_ends_on_its_wait_failed_and_leaves_after_fifteen_minutes(self):
        # (review of #2211: a named cell read as done at once, its later `wait` dropped, and it never left)
        path, t0 = self.root / "rollout.jsonl", NOW - 3000
        user_shell = dict(self.codex_command(t0, t0 + 50, "rm -rf build", 1))
        user_shell["payload"] = dict(user_shell["payload"], item=dict(user_shell["payload"]["item"], source="user_shell"))
        self.write(path, [self.codex_call("exec", "c-1", t0), self.codex_output("c-1", t0 + 10, "Script running with cell ID 5"),
                          user_shell])                    # the person's own `!` command is not the cell's
        read = lambda at: shell_jobs.panel_shell_rows(shell_jobs.read_codex_jobs(str(path), session_id="thr-a", now=at), now=at)
        self.assertEqual([(r["state"], r["command"]) for r in read(t0 + 60)], [("running", None)])
        self.write(path, [self.codex_command(t0 + 1, t0 + 100, "make build", 0)])
        self.assertEqual([(r["state"], r["exit"], r["command"]) for r in read(t0 + 110)], [("running", None, "make build")])
        self.write(path, [self.codex_call("wait", "w-5", t0 + 119, {"cell_id": "5"}),
                          self.codex_output("w-5", t0 + 120, "Script failed", listed=False)])
        done = read(t0 + 130)
        self.assertEqual([(r["state"], r["failed"], r["exit"], r["command"], r["elapsed_s"]) for r in done],
                         [("done", True, 0, "make build", 120)])
        self.assertEqual(len(read(t0 + 120 + 14 * 60)), 1)
        self.assertEqual(read(t0 + 120 + 16 * 60), [])     # Fleet's 15 minutes after its end

    def test_codex_command_two_open_cells_could_own_names_neither(self):
        path = self.root / "rollout.jsonl"
        t0 = NOW - 200
        self.write(path, [self.codex_call("exec", "c-1", t0), self.codex_output("c-1", t0 + 5, "Script running with cell ID 1"),
                          self.codex_call("exec", "c-2", t0 + 6), self.codex_output("c-2", t0 + 7, "Script running with cell ID 2"),
                          self.codex_command(t0, NOW - 10, "make all", 0)])
        rows = shell_jobs.panel_shell_rows(shell_jobs.read_codex_jobs(str(path), session_id="thr-a", now=NOW), now=NOW)
        self.assertEqual([(r["state"], r["cell"], r["command"]) for r in rows], [("running", "2", None), ("running", "1", None)])
        # A later answer on the same cell keeps it running and current; the first cell's evidence is older than 120 s.
        self.write(path, [self.codex_call("wait", "w-1", NOW - 5, {"cell_id": "1"}),
                          self.codex_output("w-1", NOW - 4, "Script running with cell ID 1", listed=False)])
        jobs = {job["cell_id"]: job for job in shell_jobs.read_codex_jobs(str(path), session_id="thr-a", now=NOW)}
        self.assertEqual((jobs["1"]["current_execution_state"], jobs["2"]["current_execution_state"]), ("running", "unknown"))
        # Another thread's command record is not this session's.
        other = self.root / "other.jsonl"
        self.write(other, [self.codex_call("exec", "c-1", t0), self.codex_output("c-1", t0 + 5, "Script running with cell ID 1"),
                           self.codex_command(t0, NOW - 10, "make all", 0)])
        self.assertIsNone(shell_jobs.read_codex_jobs(str(other), session_id="thr-b", now=NOW)[0]["command"])

    def codex_poll_events(self, start):
        script = 'const r=await tools.write_stdin({session_id:4242,chars:""});text(JSON.stringify(r))'
        return [
            self.codex_turn("task_started", "turn", start),
            self.codex_sessions(start + 1, {}, full=True),
            self.codex_sessions(start + 3, {"4242": {"session_id": 4242, "status": "Running"}}),
            self.codex_call("exec", "call", start + 4, script=script),
            self.codex_output("call", start + 5, "Script running with cell ID 8"),
            self.codex_command(start + 2, start + 6, "one", 0, turn_id="turn", item_id="spawn"),
            self.codex_sessions(start + 7, {"4242": {"status": "Exited"}}),
            self.codex_sessions(start + 8, {"4242": None}),
        ]

    def test_codex_single_poll_ends_at_its_turn_if_its_allocation_exited(self):
        start = int(NOW) - 60
        events = self.codex_poll_events(start)
        events.extend([
            self.codex_turn("task_complete", "another-turn", start + 8),
            self.codex_turn("task_complete", "turn", start + 9, thread_id="other-thread"),
        ])
        self.assertEqual(self.codex_batch_and_ticks("pre-end", events), [("8", "running", None)])
        events.append(self.codex_turn("task_complete", "turn", start + 10))
        self.assertEqual(self.codex_batch_and_ticks("end", events), [("8", "completed", 0)])
        path = self.root / "end-batch.jsonl"
        jobs = shell_jobs.read_codex_jobs(path, session_id="thr-a", now=NOW)
        self.assertEqual(jobs[0]["completed_at"], start + 10)
        self.assertEqual(shell_jobs.panel_shell_rows(jobs, now=start + 911), [])

        self.write(path, [
            self.codex_call("wait", "later-wait", start + 11, {"cell_id": "8"}),
            self.codex_output("later-wait", start + 12, "Script failed", listed=False),
        ])
        jobs = shell_jobs.read_codex_jobs(path, session_id="thr-a", now=NOW)
        self.assertEqual([(j["native_status"], j["completed_at"]) for j in jobs],
                         [("failed", start + 12)])

    def test_codex_replaced_host_retires_its_cells_and_keeps_the_new_cell_running(self):
        start = int(NOW) - 60
        script = 'const r=await tools.exec_command({cmd:"one"});text(r.output)'
        events = [
            {"timestamp": iso(start), "type": "session_meta", "payload": {
                "id": "thr-a", "cli_version": "0.171.0"}},
            self.codex_turn("task_started", "turn", start + 1),
            self.codex_call("exec", "old-host", start + 2, script=script),
            self.codex_output("old-host", start + 3, "Script running with cell ID g15:60"),
            self.codex_command(start + 2, start + 4, "one", 0, turn_id="turn"),
            self.codex_turn("task_complete", "turn", start + 5),
            self.codex_turn("task_started", "next", start + 6),
            self.codex_call("exec", "same-host", start + 7, script=script),
            self.codex_output("same-host", start + 8, "Script running with cell ID g15:61"),
        ]
        self.assertCountEqual(self.codex_batch_and_ticks("same-host", events),
                              [("g15:60", "running", None), ("g15:61", "running", None)])
        events.extend([
            self.codex_call("exec", "fresh-host", start + 9, script=script),
            self.codex_output("fresh-host", start + 10, "Script running with cell ID 1"),
        ])
        self.assertCountEqual(self.codex_batch_and_ticks("fresh-host", events),
                              [("g15:60", "completed", None), ("g15:61", "completed", None),
                               ("1", "running", None)])

    def test_codex_overlapping_yields_keep_their_host_when_the_host_is_replaced(self):
        start = int(NOW) - 60
        events = [
            {"timestamp": iso(start), "type": "session_meta", "payload": {
                "id": "thr-a", "cli_version": "0.171.0"}},
            self.codex_call("exec", "a", start + 1),
            self.codex_call("exec", "b", start + 2),
            self.codex_output("b", start + 3, "Script running with cell ID g15:2"),
            self.codex_output("a", start + 4, "Script running with cell ID g15:1"),
            self.codex_call("exec", "replacement", start + 5),
            self.codex_output("replacement", start + 6, "Script running with cell ID 1"),
        ]
        self.assertCountEqual(self.codex_batch_and_ticks("out-of-order", events),
                              [("g15:1", "completed", None), ("g15:2", "completed", None),
                               ("1", "running", None)])

    def test_codex_overlapping_host_change_keeps_cells_until_a_correlated_wait(self):
        start = int(NOW) - 60
        events = [
            {"timestamp": iso(start), "type": "session_meta", "payload": {
                "id": "thr-a", "cli_version": "0.171.0"}},
            self.codex_call("exec", "late", start + 1),
            self.codex_call("exec", "old", start + 2),
            self.codex_output("old", start + 3, "Script running with cell ID g15:2"),
            self.codex_call("wait", "wait-old", start + 4, {"cell_id": "g15:2"}),
            self.codex_call("exec", "replacement", start + 5),
            self.codex_output("replacement", start + 6, "Script running with cell ID 1"),
            self.codex_output("late", start + 7, "Script running with cell ID g15:1"),
        ]
        self.assertCountEqual(self.codex_batch_and_ticks("late-old", events),
                              [("g15:1", "running", None), ("g15:2", "running", None),
                               ("1", "running", None)])
        events.extend([
            self.codex_output("wait-old", start + 8, "Script failed", listed=False),
            self.codex_call("wait", "wait-late", start + 8.5, {"cell_id": "g15:1"}),
            self.codex_call("exec", "reset", start + 9),
            self.codex_output("reset", start + 10, "Script running with cell ID g15:1"),
            self.codex_output("wait-late", start + 11, "Script completed", listed=False),
            self.codex_call("wait", "ambiguous-wait", start + 12, {"cell_id": "g15:1"}),
            self.codex_output("ambiguous-wait", start + 13, "Script completed", listed=False),
        ])
        self.assertCountEqual(self.codex_batch_and_ticks("number-reused", events),
                              [("g15:1", "completed", None), ("g15:2", "completed", None),
                               ("1", "running", None), ("g15:1", "running", None)])
        for method in ("batch", "ticks"):
            jobs = shell_jobs.read_codex_jobs(self.root / f"number-reused-{method}.jsonl",
                                             session_id="thr-a", now=NOW)
            by_call = {job["native_call_id"]: job for job in jobs}
            old = by_call["old"]
            self.assertEqual((old["native_status"], old["native_status_source"], old["completed_at"]),
                             ("failed", "codex.wait.cell-status-line", start + 8))
            self.assertEqual(by_call["late"]["completed_at"], start + 11)
            self.assertEqual(by_call["reset"]["native_status"], "running")

    def test_codex_wait_without_a_target_does_not_close_a_later_cell(self):
        start = int(NOW) - 60
        events = [
            {"timestamp": iso(start), "type": "session_meta", "payload": {
                "id": "thr-a", "cli_version": "0.171.0"}},
            self.codex_call("wait", "wait-old", start + 1, {"cell_id": "1"}),
            self.codex_call("exec", "new", start + 2),
            self.codex_output("new", start + 3, "Script running with cell ID 1"),
            self.codex_output("wait-old", start + 4, "Script completed", listed=False),
        ]
        self.assertEqual(self.codex_batch_and_ticks("unbound-wait", events), [("1", "running", None)])

    def test_codex_reused_host_number_does_not_establish_replacement(self):
        start = int(NOW) - 60
        events = [
            {"timestamp": iso(start), "type": "session_meta", "payload": {
                "id": "thr-a", "cli_version": "0.171.0"}},
            self.codex_call("exec", "first", start + 1),
            self.codex_output("first", start + 2, "Script running with cell ID g15:1"),
            self.codex_call("exec", "next", start + 3),
            self.codex_output("next", start + 4, "Script running with cell ID 1"),
            self.codex_call("exec", "reuse", start + 5),
            self.codex_output("reuse", start + 6, "Script running with cell ID g15:2"),
        ]
        self.assertCountEqual(self.codex_batch_and_ticks("reused-host-tag", events),
                              [("g15:1", "completed", None), ("1", "running", None),
                               ("g15:2", "running", None)])

    def test_codex_reused_cell_id_makes_the_host_uncertain(self):
        start = int(NOW) - 60
        events = [
            {"timestamp": iso(start), "type": "session_meta", "payload": {
                "id": "thr-a", "cli_version": "0.171.0"}},
            self.codex_call("exec", "first", start + 1),
            self.codex_output("first", start + 2, "Script running with cell ID 1"),
            self.codex_call("exec", "reuse", start + 3),
            self.codex_output("reuse", start + 4, "Script running with cell ID 1"),
            self.codex_call("exec", "next", start + 5),
            self.codex_output("next", start + 6, "Script running with cell ID g2:1"),
        ]
        self.assertCountEqual(self.codex_batch_and_ticks("reused-public-id", events),
                              [("1", "running", None), ("1", "running", None),
                               ("g2:1", "running", None)])

    def test_codex_unknown_host_generation_keeps_native_cell_status(self):
        start = int(NOW) - 60
        for version, cell in (("0.172.0", "g15:1"), ("0.171.0", "g15:opaque")):
            with self.subTest(version=version, cell=cell):
                events = [
                    {"timestamp": iso(start), "type": "session_meta", "payload": {
                        "id": "thr-a", "cli_version": version}},
                    self.codex_call("exec", "first", start + 1),
                    self.codex_output("first", start + 2, f"Script running with cell ID {cell}"),
                    self.codex_call("exec", "second", start + 3),
                    self.codex_output("second", start + 4, "Script running with cell ID 1"),
                ]
                self.assertCountEqual(self.codex_batch_and_ticks(version, events),
                                      [(cell, "running", None), ("1", "running", None)])
                events.extend([
                    self.codex_call("wait", "wait", start + 5, {"cell_id": cell}),
                    self.codex_output("wait", start + 6, "Script completed", listed=False),
                ])
                self.assertCountEqual(self.codex_batch_and_ticks(f"{version}-wait", events),
                                      [(cell, "completed", None), ("1", "running", None)])

    def test_codex_overlapping_host_reset_keeps_the_new_cell_running(self):
        start = int(NOW) - 60
        events = [
            {"timestamp": iso(start), "type": "session_meta", "payload": {
                "id": "thr-a", "cli_version": "0.171.0"}},
            self.codex_call("exec", "first", start + 1),
            self.codex_output("first", start + 2, "Script running with cell ID 1"),
            self.codex_call("exec", "middle", start + 3),
            self.codex_call("exec", "new", start + 4),
            self.codex_output("new", start + 5, "Script running with cell ID 2"),
            self.codex_output("middle", start + 6, "Script running with cell ID g2:1"),
        ]
        self.assertCountEqual(self.codex_batch_and_ticks("overlapping-reset", events),
                              [("1", "running", None), ("2", "running", None),
                               ("g2:1", "running", None)])
        events.extend([
            self.codex_call("exec", "later", start + 7),
            self.codex_output("later", start + 8, "Script running with cell ID g3:1"),
            self.codex_call("wait", "wait", start + 9, {"cell_id": "1"}),
            self.codex_output("wait", start + 10, "Script completed", listed=False),
        ])
        events.extend(self.codex_poll_events(start + 11))
        events.append(self.codex_turn("task_complete", "turn", start + 21))
        self.assertCountEqual(self.codex_batch_and_ticks("after-overlapping-reset", events),
                              [("1", "completed", None), ("2", "running", None),
                               ("g2:1", "running", None), ("g3:1", "running", None),
                               ("8", "running", None)])

    def test_codex_turn_ends_before_poll_exits_or_allocation_changes(self):
        start = int(NOW) - 60
        for label, event, index in (
            ("early-turn", self.codex_turn("task_complete", "turn", start + 5.5), 5),
            ("reuse", self.codex_sessions(start + 5.5, {"4242": None}), 5),
            ("other-allocation", self.codex_command(start + 3.5, start + 6.5, "other", 0,
                                                    turn_id="turn", item_id="other"), 6),
            ("ambiguous-item", self.codex_command(start + 1.5, start + 6.5, "other", 0,
                                                  turn_id="turn", item_id="other"), 6),
        ):
            with self.subTest(label=label):
                events = self.codex_poll_events(start)
                events.insert(index, event)
                if label != "early-turn":
                    events.append(self.codex_turn("task_complete", "turn", start + 10))
                self.assertEqual(self.codex_batch_and_ticks(label, events), [("8", "running", None)])

    def test_codex_opaque_poll_cells_stay_running_even_if_the_handle_exits(self):
        start = int(NOW) - 60
        for index, script in enumerate((
            '// comment\nconst r=await tools.write_stdin({session_id:4242,chars:""});text(r.output)',
            'const r=await tools.write_stdin({session_id:4242,chars:` `});text(r.output)',
            'const r=await tools.write_stdin({session_id:4242,chars:""});text(r.output);await other()',
        )):
            with self.subTest(index=index):
                events = self.codex_poll_events(start)
                events[3] = self.codex_call("exec", "call", start + 4, script=script)
                events.append(self.codex_turn("task_complete", "turn", start + 10))
                self.assertEqual(self.codex_batch_and_ticks(f"opaque-{index}", events),
                                 [("8", "running", None)])

    def test_codex_turn_completion_preserves_cells_with_more_work_or_unmatched_shell_exit(self):
        start = int(NOW) - 60
        cases = (
            ('const a = await tools.exec_command({cmd:"first"}); text(a.output);'
             'await tools.exec_command({cmd:"second"});', "first", "4242"),
            ('const r = await tools.exec_command({cmd:"first"}); text(r.output);', "other", "4242"),
            ('const r = await tools.write_stdin({session_id:4242,chars:""}); text(r.output);',
             "first", "9999"),
        )
        for index, (script, command, process_id) in enumerate(cases):
            with self.subTest(index=index):
                path = self.root / f"still-running-{index}.jsonl"
                self.write(path, [
                    self.codex_turn("task_started", "turn", start - 1),
                    self.codex_call("exec", "call", start, script=script),
                    self.codex_output("call", start + 2, "Script running with cell ID 3"),
                    self.codex_command(start + 1, start + 3, command, 0,
                                       turn_id="turn", process_id=process_id),
                    self.codex_turn("task_complete", "turn", start + 4),
                    self.codex_turn("task_started", "next", start + 5),
                ])
                jobs = shell_jobs.read_codex_jobs(path, session_id="thr-a", now=NOW)
                rows = shell_jobs.panel_shell_rows(jobs, now=NOW)
                self.assertEqual([(r["cell"], r["state"], r["exit"]) for r in rows],
                                 [("3", "running", None)])

    def test_codex_newer_native_running_response_takes_precedence_over_turn_inference(self):
        start = int(NOW) - 60
        for wait_at in (start + 8.5, start + 11):
            with self.subTest(wait_at=wait_at):
                events = self.codex_poll_events(start)
                end = self.codex_turn("task_complete", "turn", start + 10)
                wait = [
                    self.codex_call("wait", "poll", wait_at, {"cell_id": "8"}),
                    self.codex_output("poll", wait_at + 1, "Script running with cell ID 8", listed=False),
                ]
                events.extend([*wait, end] if wait_at < start + 10 else [end, *wait])
                self.assertEqual(self.codex_batch_and_ticks(f"later-wait-{wait_at}", events),
                                 [("8", "running", None)])

    def test_claude_queued_attachment_notifications_end_their_tasks_first_one_counts(self):
        # (review of #2211: a third of real ends come only as this attachment, several blocks at times; `killed` too)
        path = self.root / "claude.jsonl"
        rows = []
        for n in (1, 2, 3, 4):
            rows += [{"type": "assistant", "sessionId": "sid-a", "timestamp": iso(NOW - 900), "message": {"content": [
                {"type": "tool_use", "name": "Bash", "id": "toolu_0%d" % n, "input": {"command": "job %d" % n, "run_in_background": True}}]}},
                     {"type": "user", "sessionId": "sid-a", "timestamp": iso(NOW - 899), "toolUseResult": {"backgroundTaskId": "bgtask0%d" % n},
                      "message": {"content": [{"type": "tool_result", "tool_use_id": "toolu_0%d" % n, "content": "Running in background"}]}}]
        block = lambda n, status, summary: ("<task-notification><task-id>bgtask0%d</task-id><tool-use-id>toolu_0%d</tool-use-id>"
                                            "<output-file>/tmp/x/tasks/bgtask0%d.output</output-file><status>%s</status>"
                                            "<summary>%s</summary></task-notification>" % (n, n, n, status, summary))
        queued = lambda at, *blocks: {"type": "attachment", "sessionId": "sid-a", "timestamp": iso(at), "attachment": {
            "type": "queued_command", "origin": {"kind": "task-notification", "producer": "session-task"}, "commandMode": "task-notification",
            "prompt": "\n".join(blocks)}}
        rows += [queued(NOW - 300, block(1, "completed", "Background command finished with exit code 0"),
                        block(2, "killed", "Background command was stopped")),
                 queued(NOW - 200, block(3, "failed", "Background command failed with exit code 2")),
                 # the same end again, later, as the system turn: the first one counts
                 {"type": "user", "sessionId": "sid-a", "timestamp": iso(NOW - 100), "promptSource": "system", "turnOrigin": "task_notification",
                  "origin": {"kind": "task-notification", "producer": "session-task"},
                  "message": {"content": block(3, "completed", "Background command finished with exit code 0")}},
                 # an older release's turn marks its origin's kind alone
                 {"type": "user", "sessionId": "sid-a", "timestamp": iso(NOW - 50), "promptSource": "system",
                  "origin": {"kind": "task-notification"}, "message": {"content": block(4, "completed", "exit code 0")}},
                 # another session's or another producer's attachment ends nothing
                 dict(queued(NOW - 90, block(1, "failed", "exit code 9")), sessionId="sid-b"),
                 {**queued(NOW - 80, block(2, "failed", "exit code 9")), "attachment": {
                     **queued(0, "")["attachment"], "origin": {"kind": "human"}, "prompt": block(2, "failed", "exit code 9")}}]
        self.write(path, rows)
        done = shell_jobs.panel_shell_rows(shell_jobs.read_claude_jobs(str(path), session_id="sid-a", now=NOW), now=NOW)
        self.assertEqual(sorted((r["command"], r["state"], r["exit"], r["failed"], r["completed_at"]) for r in done), [
            ("job 1", "done", 0, False, shell_jobs.parse_time(iso(NOW - 300))),
            ("job 2", "done", None, True, shell_jobs.parse_time(iso(NOW - 300))),
            ("job 3", "done", 2, True, shell_jobs.parse_time(iso(NOW - 200))),
            ("job 4", "done", 0, False, shell_jobs.parse_time(iso(NOW - 50)))])

    def test_secrets_never_reach_a_row_or_fleets_tail(self):
        # (review of #2211: only `name=value` forms were hidden)
        secrets = ["ghp_" + "a1" * 18, "sk-proj-" + "Zx9" * 8, "AKIA" + "ABCDEFGHIJKLMNOP", '{"password": "hunter2"}',
                   "'api_key': 'k3y-v4lue'", "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.e30.sig", "https://deploy:pa55w0rd@git.example.com/r",
                   "curl -H 'Bearer abcdefgh12345678' x", "export GITHUB_TOKEN=gho_" + "b" * 30]
        leaked = ("s3cr3tvalue", "a1" * 18, "Zx9" * 8, "ABCDEFGHIJKLMNOP", "hunter2", "k3y-v4lue", "eyJhbGci", "pa55w0rd", "abcdefgh12345678", "b" * 30)
        output = self.root / "secret.output"
        output.write_text("\n".join(secrets[-3:]) + "\napi key: s3cr3tvalue\n")
        jobs = [shell_jobs.normalize_job({"harness": "claude", "session_id": "s", "source_generation": "1", "source_locator": "/x",
                                          "native_id": "t%d" % n, "native_status": "running", "started_at": NOW - 10, "output_path": str(output),
                                          "command": "deploy " + text, "description": "Use " + text}, now=NOW)
                for n, text in enumerate(secrets)]
        rows = shell_jobs.panel_shell_rows(jobs, now=NOW)
        shown = json.dumps(rows)
        for secret in leaked:
            self.assertNotIn(secret, shown)
        self.assertEqual(rows[0]["tail"][-1], "[redacted]")     # a line Fleet would skip as a secret goes whole
        self.assertIn("https://[redacted]@git.example.com/r", shown)
        from fleet import render_status
        for job in jobs:
            job.update(background_state="confirmed", background_source="t", current_generation_valid=True,
                       current_execution_state="running", current_execution_source="t", current_execution_at=NOW)
            tail = render_status._background_shell_tail(SimpleNamespace(shell_jobs=[job]), now=NOW, width=200)
            self.assertTrue(tail and not any(secret in tail for secret in leaked), tail)

    def test_unknown_rows_leave_fifteen_minutes_after_their_last_evidence(self):
        def job(native_id, **fields):
            return shell_jobs.normalize_job({"harness": "claude", "session_id": "s", "source_generation": "1", "source_locator": "/x",
                                             "native_id": native_id, "native_status": "acknowledged", "started_at": NOW - 7200, **fields}, now=NOW)
        rows = shell_jobs.panel_shell_rows([job("old"), job("heard", native_event_at=NOW - 14 * 60),
                                            job("cell", native_status="running", harness="codex")], now=NOW)
        self.assertEqual([(r["state"], r["started_at"]) for r in rows], [("running", NOW - 7200), ("unknown", NOW - 7200)])
        self.assertEqual(len(rows), 2)                     # `old` left; the inferred running cell stays

    # 3 ---------------------------------------------------------------------------------------------
    def test_opencode_v2_background_shell_runs_then_exits_with_its_code(self):
        data = self.root / "data"
        (data / "shell" / "key").mkdir(parents=True)
        (data / "shell" / "key" / "sh-1.out").write_text("step 1\rstep 2\rstep 3 of 9\n")
        session, db = SimpleNamespace(pid=None, proc_start=None, attempt_id=None), self.root / "opencode.db"
        db.write_text("")
        task = lambda status, **extra: {"native_id": "sh-1", "native_id_kind": "session-message-shellID",
                                        "native_record_kind": "session-message-shell", "input": {"command": "npm test", "background": True},
                                        "native_status": status, "started_at_ms": int((NOW - 120) * 1000), "seq": 1,
                                        "time_updated": int(NOW * 1000), **extra}
        observed = lambda *tasks: {"database_identity": {"device": 1, "inode": 2}, "shell_cursor": {"next_seq": 1, "state": "observed"},
                                   "shell_tasks": list(tasks)}
        opencode._attach_v2_shell_tasks(session, observed(task("running")), str(db), "ses_a", native_data_root=data)
        row = shell_jobs.panel_shell_rows(session.shell_jobs, now=NOW)[0]
        self.assertEqual((row["state"], row["command"], row["tail"], row["kind"]), ("running", "npm test", ["step 1", "step 2", "step 3 of 9"], "shell"))
        opencode._attach_v2_shell_tasks(session, observed(task("exited", exit_code=2, completed_at_ms=int((NOW - 5) * 1000))),
                                        str(db), "ses_a", native_data_root=data)
        row = shell_jobs.panel_shell_rows(session.shell_jobs, now=NOW)[0]
        self.assertEqual((row["state"], row["exit"], row["elapsed_s"]), ("done", 2, 115))

    # 4 ---------------------------------------------------------------------------------------------
    def test_output_tail_is_read_only_when_the_size_changed_and_is_cleaned(self):
        output = self.root / "job.output"
        output.write_bytes(b"x" * 5000 + b"\n\x1b[31mFAILED\x1b[0m test_a\x07\nexport TOKEN=s3cret\r 40%\r 80%\x1b]0;title\x07\n\n")
        job = {"harness": "claude", "session_id": "s", "source_generation": "1", "source_locator": "/x", "native_id": "t1",
               "native_status": "running", "started_at": NOW - 10, "output_path": str(output)}
        with mock.patch.object(shell_jobs, "_output_tail", wraps=shell_jobs._output_tail) as reads:
            first = shell_jobs.normalize_job(job, now=NOW)
            again = shell_jobs.normalize_job(job, now=NOW + 1)
            self.assertEqual(reads.call_count, 1)
            os.utime(output, (NOW + 2, NOW + 2))                # touched, same size: not read
            shell_jobs.normalize_job(job, now=NOW + 3)
            self.assertEqual(reads.call_count, 1)
            with open(output, "ab") as stream:
                stream.write(b"done \x01 ok\n")
            grown = shell_jobs.normalize_job(job, now=NOW + 4)
            self.assertEqual(reads.call_count, 2)
        self.assertEqual(first["output_tail"], ["export [redacted]", "40%", "80%"])
        self.assertEqual(again["output_tail"], first["output_tail"])
        self.assertEqual(grown["output_tail"], ["40%", "80%", "done ok"])
        self.assertNotIn("x" * 10, "".join(first["output_tail"]))   # the cut first line of the 4 KiB is not a line
        self.assertEqual(shell_jobs._output_tail(str(self.root / "missing"), 10), ())
        fifo = self.root / "fifo"
        os.mkfifo(fifo)                                      # (turned into a FIFO after its stat: never blocks, never read)
        self.assertEqual(shell_jobs._output_tail(str(fifo), 10), ())
        output.write_bytes(b"\x1b]0;unterminated title\nnext line\n")
        self.assertEqual(shell_jobs._output_tail(str(output), output.stat().st_size), ("next line",))

    def test_output_tail_picks_its_last_lines_before_cleaning_the_window(self):
        # (12-08, review of #2211: only the last three non-empty lines are cleaned;
        # the result is the one cleaning every line of the window gave)
        def previous_tail(data, size):
            lines = re.split(r"[\r\n]",
                             shell_jobs._TERMINAL_ESCAPE.sub("", data.decode("utf-8", "replace")))
            if size > shell_jobs.OUTPUT_TAIL_BYTES:
                lines = lines[1:]
            lines = ["[redacted]" if shell_jobs._SECRET_LINE.search(line) else line
                     for line in map(shell_jobs.command_summary, lines) if line]
            return tuple(lines)[-shell_jobs.OUTPUT_TAIL_LINES:]

        cases = [
            b"\n".join(b"line %d of many" % n for n in range(300)) + b"\n",
            b"\n".join(b"line %d of many" % n for n in range(300)) + b"\n\n\n",
            b"only one line\n",
            b"a\r\nb\r\rc\n",
            b"secret TOKEN=s3cret\nplain after\n",
            b"\x1b[31mred\x1b[0m\n\x1b]0;title\x07\n\x00\x07\nok\n",
            b"x" * 5000 + b"\nfirst\nsecond\nthird\nfourth\n",
        ]
        for data in cases:
            path = self.root / "tail.output"
            path.write_bytes(data)
            size = path.stat().st_size
            self.assertEqual(shell_jobs._output_tail(str(path), size), previous_tail(data, size), data[:40])
            path.unlink()

    # 5 ---------------------------------------------------------------------------------------------
    def test_finished_jobs_stay_fifteen_minutes_running_ones_first(self):
        def job(native_id, **fields):
            base = {"harness": "opencode", "session_id": "s", "source_generation": "1", "source_locator": "/x",
                    "native_id": native_id, "native_status": "running", "started_at": NOW - 2000}
            return shell_jobs.normalize_job({**base, **fields}, now=NOW)
        rows = shell_jobs.panel_shell_rows([
            job("old", native_status="exited", exit_code=0, completed_at=NOW - 16 * 60),
            job("recent", native_status="exited", exit_code=0, completed_at=NOW - 14 * 60),
            job("newest", native_status="failed", completed_at=NOW - 60),
            job("run-a", started_at=NOW - 500), job("run-b", started_at=NOW - 100),
            job("seen", native_status="acknowledged", native_event_at=NOW - 60)], now=NOW)
        self.assertEqual([(r["state"], r["started_at"], r["completed_at"]) for r in rows], [
            ("running", NOW - 100, None), ("running", NOW - 500, None), ("unknown", NOW - 2000, None),
            ("done", NOW - 2000, NOW - 60), ("done", NOW - 2000, NOW - 14 * 60)])
        self.assertTrue(rows[3]["failed"])

    # 6 ---------------------------------------------------------------------------------------------
    def test_producer_hands_each_displayed_sessions_rows_to_the_cache(self):
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "state")}):
            import human_wait_state as state
            with mock.patch.object(state, "_request_producer"):
                running = shell_jobs.normalize_job({"harness": "codex", "session_id": "thr-a", "source_generation": "1",
                                                    "source_locator": "/x", "native_id": "cell:3:c", "cell_id": "3",
                                                    "native_status": "running", "started_at": NOW - 60}, now=NOW)
                sessions = [SimpleNamespace(harness="codex", session_id="thr-a", session_aliases=["thr-alias"], shell_jobs=[running]),
                            SimpleNamespace(harness="claude", session_id="sid-b", session_aliases=[], shell_jobs=[running]),
                            SimpleNamespace(harness="claude", session_id="sid-c", session_aliases=[], shell_jobs=[])]
                demands = {"codex\0thr-alias": NOW, "claude\0sid-c": NOW}
                shells = state.session_shells(SimpleNamespace(sessions=sessions), demands)
                self.assertEqual(list(shells), ["codex\0thr-alias"])       # displayed, with rows; no route needed
                self.assertEqual(shells["codex\0thr-alias"][0]["cell"], "3")
                result = {"items": [], "complete": True, "observed_at": NOW, "session_shells": shells}
                self.assertTrue(state.publish_cache(result))
                self.assertEqual(state.cached_view(request=False)["session_shells"], shells)
                # past its share of the cache one session's rows are left out, not every session's
                heavy = [dict(shells["codex\0thr-alias"][0], tail=["x" * 300] * 3, description="y" * 300, command="z" * 300)] * 12
                many = {"claude\0s%02d" % n: heavy for n in range(40)}
                many["codex\0thr-alias"] = shells["codex\0thr-alias"]
                kept = state._valid_shells(many)
                self.assertIn("codex\0thr-alias", kept)
                self.assertTrue(0 < len(kept) < 41 and len(json.dumps(kept)) <= state._CACHE_MAX_BYTES // 8)
                broken = {"codex\0thr-a": [dict(shells["codex\0thr-alias"][0], command="bad\x1b[2J")]}
                self.assertTrue(state.publish_cache({**result, "session_shells": broken}))
                self.assertEqual(state.cached_view(request=False)["session_shells"], {})
                self.assertEqual(state._valid_shells({"codex\0x": [dict(shells["codex\0thr-alias"][0], state="alive")]}), {})
                self.assertEqual(state._valid_shells({"codex\0x": [dict(shells["codex\0thr-alias"][0], kind=7)]}), {})   # (12-09: its kind too)

    def test_rows_are_built_only_for_a_displayed_session(self):
        # (12-08, review of #2211: a session that is not in keys never builds its rows)
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "state")}):
            import human_wait_state as state
            from tools.fleet.collectors import shell_jobs as state_shell_jobs
            running = shell_jobs.normalize_job({"harness": "codex", "session_id": "thr-a", "source_generation": "1",
                                                "source_locator": "/x", "native_id": "cell:3:c", "cell_id": "3",
                                                "native_status": "running", "started_at": NOW - 60}, now=NOW)
            jobs_a, jobs_b, jobs_c = [running], [running], [running]
            sessions = [SimpleNamespace(harness="codex", session_id="thr-a", session_aliases=["thr-alias"], shell_jobs=jobs_a),
                        SimpleNamespace(harness="codex", session_id="thr-b", session_aliases=[], shell_jobs=jobs_b),
                        SimpleNamespace(harness="codex", session_id="thr-c", session_aliases=[], shell_jobs=jobs_c)]
            keys = {"codex\0thr-alias": NOW, "codex\0thr-b": NOW}
            with mock.patch.object(state_shell_jobs, "panel_shell_rows",
                                   wraps=state_shell_jobs.panel_shell_rows) as built:
                shells = state.session_shells(SimpleNamespace(sessions=sessions), keys)
            self.assertEqual(sorted(shells), ["codex\0thr-alias", "codex\0thr-b"])
            self.assertEqual(shells["codex\0thr-alias"], shells["codex\0thr-b"])
            self.assertEqual(shells["codex\0thr-b"][0]["cell"], "3")
            self.assertEqual(built.call_count, 2)             # thr-c is not on screen
            self.assertEqual(built.call_args_list[0].args[0], jobs_a)
            self.assertEqual(built.call_args_list[1].args[0], jobs_b)


if __name__ == "__main__":
    unittest.main()
