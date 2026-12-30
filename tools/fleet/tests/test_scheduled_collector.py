"""12-14: the SCHEDULED box's collector, producer, panel rows and render.

The collector is driven only by fake ``systemctl``/``journalctl`` output and
temporary fixtures: no real timer is touched. Covered: the five states
(scheduled/ran/failed/cancelled-suspected/unknown) through the snapshot state
machine, ``[tag]`` attribution markers, strict systemd-run attribution, the
producer's tag resolution, the panel rows, and the real panel renderer (node)
at tall and tiny heights.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import json
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "utilities"), str(ROOT)]

from fleet.collectors import scheduled, shell_jobs  # noqa: E402
from fleet import session_panel  # noqa: E402

NOW0 = time.mktime((2026, 12, 14, 6, 0, 0, 0, 0, -1))   # a Monday, 06:00 local


def stamp(epoch):
    return time.strftime("%a %Y-%m-%d %H:%M:%S KST", time.localtime(epoch))


def show_block(unit, description="", service=None, last=None, nxt=None, result=None, status=None,
               fragment=""):
    # fragment="" is a successful read of a transient unit (empty FragmentPath);
    # fragment=None omits the property entirely (an unreadable classification).
    lines = [f"Id={unit}"]
    if fragment is not None:
        lines.append(f"FragmentPath={fragment}")
    if description:
        lines.append(f"Description={description}")
    if service:
        lines.append(f"Unit={service}")
    if last is not None:
        lines.append(f"LastTriggerUSec={stamp(last)}")
    if nxt is not None:
        lines.append(f"NextElapseUSec={stamp(nxt)}")
    if result is not None:
        lines.append(f"Result={result}")
    if status is not None:
        lines.append(f"ExecMainStatus={status}")
    return "\n".join(lines)


def fake_runner(timers="", shows=None, journals=None):
    shows = shows or {}
    journals = journals or {}

    def run(argv):
        if "list-timers" in argv:
            return timers
        if argv[0] == "journalctl":
            return journals.get(argv[argv.index("-u") + 1], "")
        units = [a for a in argv if a.endswith((".timer", ".service"))]
        return "\n".join(shows.get(u, "") for u in units)

    return run


def timers_line(unit, service, epoch=NOW0 + 7200):
    if epoch is None:   # a fired one-shot timer: NEXT is "-"
        return f"- - {stamp(NOW0 - 86400)} 22h ago {unit} {service}"
    return f"{stamp(epoch)} 2h left {stamp(NOW0 - 86400)} 22h ago {unit} {service}"


class ScheduledCollectorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        scheduled._reset_for_tests()

    def collect(self, now, runner, **kw):
        return scheduled.collect(now=now, runner=runner, **kw)

    def test_scheduled_timer_with_marker(self):
        nxt = NOW0 + 2 * 3600
        runner = fake_runner(
            timers=timers_line("demo.timer", "demo.service") + "\n\n1 timers listed.\n",
            shows={"demo.timer": show_block("demo.timer", "주간 점검 [b3]", "demo.service",
                                            last=NOW0 - 86400, nxt=nxt)})
        rows = self.collect(NOW0, runner)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["state"], "scheduled")
        self.assertEqual(row["tag"], "b3")
        self.assertEqual(row["at"], nxt)
        self.assertEqual(row["name"], "demo")   # the description is never the row name
        self.assertNotIn("주간 점검", row["name"])

    def test_fired_persistent_ran_and_failed(self):
        last = NOW0 - 3600
        runner = fake_runner(
            timers=(timers_line("ok.timer", "ok.service", None) + "\n"
                    + timers_line("bad.timer", "bad.service", None) + "\n"),
            shows={
                "ok.timer": show_block("ok.timer", "정상 점검", "ok.service", last=last),
                "bad.timer": show_block("bad.timer", "나쁜 점검", "bad.service", last=last),
                "ok.service": show_block("ok.service", result="success", status=0),
                "bad.service": show_block("bad.service", result="failure", status=1),
            })
        by_id = {r["id"]: r for r in self.collect(NOW0, runner)}
        self.assertEqual(by_id["ok.timer"]["state"], "ran")
        self.assertEqual(by_id["bad.timer"]["state"], "failed")
        self.assertTrue(by_id["bad.timer"]["failed"])

    def test_vanished_after_elapse_journal_ran_and_failed(self):
        nxt = NOW0 + 3600
        runner1 = fake_runner(
            timers=timers_line("gone.timer", "gone.service") + "\n"
                   + timers_line("badgone.timer", "badgone.service") + "\n",
            shows={
                "gone.timer": show_block("gone.timer", "일회성 확인", "gone.service", nxt=nxt),
                "badgone.timer": show_block("badgone.timer", "일회성 실패", "badgone.service", nxt=nxt),
            })
        self.collect(NOW0, runner1)   # the snapshot learns both pending timers
        journals = {
            "gone.service": "Dec 14 07:00:20 systemd[1]: Started gone.service - 일회성 확인.\n"
                            "Dec 14 07:00:23 systemd[1]: Finished gone.service - 일회성 확인.\n"
                            "Dec 14 07:00:23 systemd[1]: gone.service: Consumed 3s CPU time.\n",
            "badgone.service": "Dec 14 07:00:20 systemd[1]: Started badgone.service - 일회성 실패.\n"
                               "Dec 14 07:00:21 systemd[1]: badgone.service: Main process exited, code=exited, status=1/FAILURE\n",
        }
        rows = self.collect(NOW0 + 2 * 3600, fake_runner(journals=journals))
        by_id = {r["id"]: r for r in rows}
        self.assertEqual(by_id["gone.timer"]["state"], "ran")
        self.assertEqual(by_id["badgone.timer"]["state"], "failed")

    def test_cancelled_suspected_and_unknown(self):
        nxt = NOW0 + 3600
        runner1 = fake_runner(
            timers=timers_line("soon.timer", "soon.service") + "\n"
                   + timers_line("gone2.timer", "gone2.service") + "\n",
            shows={
                "soon.timer": show_block("soon.timer", "곧 취소", "soon.service", nxt=nxt),
                "gone2.timer": show_block("gone2.timer", "증거 없음", "gone2.service", nxt=nxt),
            })
        self.collect(NOW0, runner1)
        # Before the elapse: vanished -> cancelled-suspected (only that one is gone).
        runner2 = fake_runner(timers=timers_line("gone2.timer", "gone2.service") + "\n",
                              shows={"gone2.timer": show_block(
                                  "gone2.timer", "증거 없음", "gone2.service", nxt=nxt)})
        rows = self.collect(NOW0 + 600, runner2)
        by_id = {r["id"]: r for r in rows}
        self.assertEqual(by_id["soon.timer"]["state"], "cancelled")
        self.assertEqual(by_id["gone2.timer"]["state"], "scheduled")
        # After the elapse with no journal evidence: unknown, never a claimed run.
        rows = self.collect(NOW0 + 7200, fake_runner())
        by_id = {r["id"]: r for r in rows}
        self.assertEqual(by_id["gone2.timer"]["state"], "unknown")
        self.assertEqual(by_id["soon.timer"]["state"], "cancelled")

    def test_unattributed_filter(self):
        rows = [{"owner": None, "tag": "b3"}, {"owner": None, "tag": None},
                {"owner": ("claude", "s"), "tag": None}, {"owner": None, "tag": "zz"}]
        out = scheduled.unattributed(rows, known_tags={"b3"})
        self.assertEqual(out, [rows[1], rows[3]])


class ScheduledProducerTests(unittest.TestCase):
    def setUp(self):
        import human_wait_state
        self.view = human_wait_state

    def test_producer_maps_owner_and_tag_and_leaves_the_rest(self):
        rows = [
            {"id": "attributed.timer", "name": "attributed", "state": "scheduled", "at": NOW0 + 3600,
             "tag": None, "owner": ("claude", "sid-b3"), "source": "systemd",
             "evidence": "systemd 타이머 · transcript systemd-run", "failed": False},
            {"id": "demo.timer", "name": "주간 점검", "state": "scheduled", "at": NOW0 + 7200,
             "tag": "b3", "owner": None, "source": "systemd",
             "evidence": "systemd 타이머", "failed": False},
            {"id": "other.timer", "name": "남의 예약", "state": "scheduled", "at": NOW0 + 7200,
             "tag": "zz", "owner": None, "source": "systemd",
             "evidence": "systemd 타이머", "failed": False},
        ]
        snapshot = SimpleNamespace(sessions=[
            SimpleNamespace(harness="claude", session_id="sid-b3", session_aliases=[]),
            SimpleNamespace(harness="codex", session_id="sid-9", session_aliases=[]),
        ])
        keys = {"claude\0sid-b3", "codex\0sid-9"}
        with mock.patch("tools.fleet.collectors.scheduled.collect", return_value=rows), \
                mock.patch("tools.fleet.session_tags.assigned_tags",
                           return_value=lambda h, s: "b3" if (h, s) == ("claude", "sid-b3") else None):
            out = self.view.session_scheduled(snapshot, keys)
        mine = out.get("claude\0sid-b3") or []
        self.assertEqual({r["id"] for r in mine}, {"attributed.timer", "demo.timer"})
        self.assertNotIn("codex\0sid-9", out)

    def test_valid_scheduled_bounds_rows(self):
        good = {"claude\0s": [{"id": "x.timer", "name": "점검", "state": "ran", "at": NOW0,
                                "tag": None, "source": "systemd", "evidence": "e", "failed": False}]}
        self.assertEqual(list(self.view._valid_scheduled(good)), ["claude\0s"])
        bad = {"claude\0s": [{"id": "x", "name": "n", "state": "bogus", "at": None,
                              "tag": None, "source": "s", "evidence": "e", "failed": False}]}
        self.assertEqual(self.view._valid_scheduled(bad), {})


class ScheduledPanelRowsTests(unittest.TestCase):
    def test_rows_marks_names_and_words(self):
        raw = [
            {"state": "scheduled", "name": "d7 작업 재개 확인", "tag": "b3", "at": NOW0 + 7200,
             "source": "systemd", "evidence": "systemd 타이머", "failed": False},
            {"state": "failed", "name": "주간 점검 보고", "tag": None, "at": NOW0 - 3600,
             "source": "systemd", "evidence": "결과 (failure)", "failed": True},
            {"state": "bogus", "name": "무시", "tag": None, "at": None,
             "source": "x", "evidence": "y", "failed": False},
        ]
        rows = session_panel.scheduled_rows(raw, now=NOW0)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["mark"], "◷")
        self.assertEqual(rows[0]["name"], "[b3]·d7 작업 재개 확인")
        self.assertEqual(rows[0]["when"], "08:00")
        self.assertTrue(rows[0]["word"])
        self.assertEqual(rows[1]["mark"], "✕")


class ScheduledRenderTests(unittest.TestCase):
    def render(self, height):
        script = r"""
const view = require(process.argv[1]);
const plain = row => row.map(p => p.text || '').join('');
const model = {
  scheduled: [
    {state:'scheduled', mark:'◷', mark_key:'dim', name:'[b3]·d7 작업 재개 확인', when:'04:00', word:'예약', source:'systemd', evidence:'systemd 타이머 · 다음 실행 대기'},
    {state:'ran', mark:'✓', mark_key:'lvl_g', name:'메모리 프레임 시작', when:'04:00', word:'실행됨', source:'systemd', evidence:'systemd 서비스 결과'},
  ],
  shells: [{state:'running', mark:'⠋', mark_key:'g_work', name:'긴 테스트', time:'12s'}],
};
const r = view.render({width:64, height:Number(process.argv[2]), side:true, fill:true, model,
  state:'idle', sid:'x', harness:'claude', frame:0, since:0, brief:()=>null, sent:()=>[]});
process.stdout.write((r.rows || []).map(plain).join('\n'));
process.stdout.write('\n===BODY===\n');
process.stdout.write(view.scheduledBody({model, columns:48}).map(plain).join('\n'));
"""
        panel = str(ROOT / "utilities" / "session-shell" / "panel-view.cjs")
        proc = subprocess.run(["node", "-e", script, panel, str(height)],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr[:2000])
        return proc.stdout

    def test_box_renders_rows_and_yields_first(self):
        if shutil.which("node") is None:
            self.skipTest("node unavailable")
        tall = self.render(40)
        self.assertIn("SCHEDULED", tall)
        self.assertIn("d7 작업 재개 확인", tall)
        self.assertIn("예약", tall)
        self.assertIn("systemd 타이머 · 다음 실행 대기", tall)   # the popup body, same run
        tiny = self.render(8).split("===BODY===")[0]
        self.assertNotIn("SCHEDULED", tiny)              # short of rows it yields whole, head included
        self.assertIn("SHELL", tiny)                     # the live command keeps its place


def _iso(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(epoch)) + ".000Z"


def _claude_row(kind, epoch, sid, content):
    return {"type": kind, "timestamp": _iso(epoch), "sessionId": sid, "session_id": sid,
            "message": {"role": kind, "content": content}}


class TranscriptAttributionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        scheduled._reset_for_tests()

    def write_transcript(self, name, rows):
        path = Path(self.temp.name) / name
        path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n")
        return str(path)

    def bash_row(self, command, sid="sid-b3", epoch=NOW0):
        return _claude_row("assistant", epoch, sid,
                           [{"type": "tool_use", "id": "t1", "name": "Bash",
                             "input": {"command": command}}])

    def test_a_command_is_split_only_when_it_can_name_a_timer(self):
        named = ("systemd-run --user --unit=demo.timer true", "'systemd-run' -u demo x",
                 "bash -lc 'systemd-run --unit=demo x'", "bash -lc sys\\temd-run\\ --unit=demo\\ x",
                 "A=1 /usr/bin/systemd-run -u demo x")
        for command in named:
            self.assertEqual(shell_jobs._systemd_run_timer_unit(command), "demo.timer", command)
        with mock.patch.object(shell_jobs.shlex, "split", side_effect=AssertionError("split")):
            for command in ("git status", "echo 'systemd run'", "x" * 5000 + " systemd-run --unit=demo", None, {"a": 1}):
                self.assertIsNone(shell_jobs._systemd_run_timer_unit(command))

    def test_a_task_record_keeps_only_the_redacted_text_of_its_command(self):
        secret = "curl -u me:hunter2 https://x " + "a" * 200
        rows = [_claude_row("assistant", NOW0, "sid-b3", [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {
                    "command": secret, "description": "fetch  it", "run_in_background": True}}]),
                {**_claude_row("user", NOW0 + 1, "sid-b3", [{"type": "tool_result", "tool_use_id": "t1",
                    "content": "Command running in background with ID: task01"}]),
                 "toolUseResult": {"backgroundTaskId": "task01"}}]
        path = self.write_transcript("secret.jsonl", rows)
        job, = shell_jobs.read_claude_jobs(path, session_id="sid-b3")
        self.assertEqual((job["command"], job["description"]), (shell_jobs.command_summary(secret), "fetch it"))
        held = shell_jobs._TASKS[("claude", os.path.abspath(path), "sid-b3", None)]
        self.assertNotIn("hunter2", json.dumps([held["jobs"], list(held["calls"].values())]))

    def demo_runner(self, description="D7 재개 확인", fragment=""):
        return fake_runner(
            timers=timers_line("demo.timer", "demo.service") + "\n",
            shows={"demo.timer": show_block("demo.timer", description, "demo.service",
                                            nxt=NOW0 + 7200, fragment=fragment)})

    def collect(self, runner):
        return scheduled.collect(now=NOW0, runner=runner)

    def systemd_result_row(self, sid="sid-b3", epoch=NOW0, text="Running timer as unit: demo.timer",
                           is_error=None):
        part = {"type": "tool_result", "tool_use_id": "t1", "content": text}
        if is_error is not None:
            part["is_error"] = is_error
        return _claude_row("user", epoch, sid, [part])

    def test_named_systemd_run_attributes_to_its_session_panel(self):
        path = self.write_transcript("b3.jsonl", [
            self.bash_row("systemd-run --user --unit=demo --on-calendar='2026-12-15 04:00' /bin/true"),
            self.systemd_result_row()])
        shell_jobs.read_claude_jobs(path, session_id="sid-b3")
        owners = shell_jobs.transcript_unit_owners()
        self.assertEqual(owners.get("demo.timer"), {("claude", "sid-b3")})
        rows = self.collect(self.demo_runner())
        mine = [r for r in rows if r["id"] == "demo.timer"]
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]["owner"], ("claude", "sid-b3"))
        self.assertIn("transcript systemd-run", mine[0]["evidence"])
        # ...and the producer puts it on that session's panel rows.
        import human_wait_state
        snapshot = SimpleNamespace(sessions=[
            SimpleNamespace(harness="claude", session_id="sid-b3", session_aliases=[])])
        with mock.patch("tools.fleet.collectors.scheduled.collect", return_value=rows):
            out = human_wait_state.session_scheduled(snapshot, {"claude\0sid-b3"})
        self.assertEqual({r["id"] for r in out["claude\0sid-b3"]}, {"demo.timer"})

    def test_same_unit_in_two_sessions_stays_unattributed(self):
        for sid in ("sid-b3", "sid-c9"):
            path = self.write_transcript(sid + ".jsonl", [
                self.bash_row("systemd-run --user --unit=demo --on-calendar='2026-12-15 04:00' /bin/true",
                              sid=sid),
                self.systemd_result_row(sid=sid)])
            shell_jobs.read_claude_jobs(path, session_id=sid)
        rows = self.collect(self.demo_runner())
        mine = [r for r in rows if r["id"] == "demo.timer"]
        self.assertEqual(len(mine), 1)
        self.assertIsNone(mine[0]["owner"])

    def test_unnamed_transient_is_not_recorded(self):
        path = self.write_transcript("b3.jsonl", [self.bash_row(
            "systemd-run --user --on-calendar='2026-12-15 04:00' /bin/true")])
        shell_jobs.read_claude_jobs(path, session_id="sid-b3")
        self.assertEqual(shell_jobs.transcript_unit_owners(), {})

    def test_package_timer_excluded_transient_kept(self):
        runner = fake_runner(
            timers=(timers_line("pkg.timer", "pkg.service") + "\n"
                    + timers_line("tran.timer", "tran.service") + "\n"),
            shows={
                "pkg.timer": show_block("pkg.timer", "패키지 점검", "pkg.service",
                                        nxt=NOW0 + 7200,
                                        fragment="/usr/lib/systemd/user/pkg.timer"),
                "tran.timer": show_block("tran.timer", "일회성 확인", "tran.service",
                                         nxt=NOW0 + 7200,
                                         fragment="/run/user/1000/systemd/transient/tran.timer"),
            })
        rows = self.collect(runner)
        ids = {r["id"] for r in rows}
        self.assertNotIn("pkg.timer", ids)
        self.assertIn("tran.timer", ids)


    def test_two_systemd_run_in_one_call_not_attributed(self):
        path = self.write_transcript("b3.jsonl", [
            self.bash_row("systemd-run --user --unit=demo --on-calendar='2026-12-15 04:00' true; "
                          "systemd-run --user --unit=demo2 --on-calendar='2026-12-15 04:00' true"),
            self.systemd_result_row()])
        shell_jobs.read_claude_jobs(path, session_id="sid-b3")
        self.assertEqual(shell_jobs.transcript_unit_owners(), {})

    def test_control_symbol_not_attributed(self):
        path = self.write_transcript("b3.jsonl", [
            self.bash_row("systemd-run --user --unit=demo --on-calendar='2026-12-15 04:00' true && echo ok"),
            self.systemd_result_row()])
        shell_jobs.read_claude_jobs(path, session_id="sid-b3")
        self.assertEqual(shell_jobs.transcript_unit_owners(), {})

    def test_inexact_result_line_not_attributed(self):
        for text in ("Running timer as unit: demo2.timer",
                     "note: Running timer as unit: demo.timer"):
            scheduled._reset_for_tests()
            path = self.write_transcript("b3.jsonl", [
                self.bash_row("systemd-run --user --unit=demo --on-calendar='2026-12-15 04:00' true"),
                self.systemd_result_row(text=text)])
            shell_jobs.read_claude_jobs(path, session_id="sid-b3")
            self.assertEqual(shell_jobs.transcript_unit_owners(), {}, text)


class EvidenceTests(unittest.TestCase):
    """R3: assertions must match evidence (review RV-panel-scheduled-work-1214)."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        scheduled._reset_for_tests()

    def collect(self, runner, now=NOW0):
        return scheduled.collect(now=now, runner=runner)

    def demo(self, description="D7 재개 확인", fragment="", nxt=NOW0 + 7200, last=None):
        return fake_runner(
            timers=timers_line("demo.timer", "demo.service") + "\n",
            shows={"demo.timer": show_block("demo.timer", description, "demo.service",
                                            nxt=nxt, last=last, fragment=fragment)})

    def test_description_never_shown(self):
        for description in ("--token=supersecretvalue 점검", "my passphrase is hunter2",
                            "점검 --force 재시작", "api_key=deadbeef 주간 점검", "주간 점검"):
            scheduled._reset_for_tests()
            rows = self.collect(self.demo(description=description))
            mine = [r for r in rows if r["id"] == "demo.timer"]
            self.assertEqual(len(mine), 1, description)
            self.assertEqual(mine[0]["name"], "demo", description)
            blob = json.dumps(mine[0], ensure_ascii=False)
            self.assertNotIn("supersecretvalue", blob)
            self.assertNotIn("hunter2", blob)
            self.assertNotIn("--force", blob)

    def test_service_state_needs_success_and_zero(self):
        last = NOW0 - 3600
        runner = fake_runner(
            timers=(timers_line("a.timer", "a.service", None) + "\n"
                    + timers_line("b.timer", "b.service", None) + "\n"
                    + timers_line("c.timer", "c.service", None) + "\n"),
            shows={
                "a.timer": show_block("a.timer", "에이", "a.service", last=last),
                "b.timer": show_block("b.timer", "비", "b.service", last=last),
                "c.timer": show_block("c.timer", "씨", "c.service", last=last),
                "a.service": show_block("a.service", result="success", status=1),
                "b.service": show_block("b.service", result="success"),
                # c.service unreadable entirely
            })
        by_id = {r["id"]: r for r in self.collect(runner)}
        self.assertEqual(by_id["a.timer"]["state"], "failed")
        self.assertEqual(by_id["b.timer"]["state"], "unknown")
        self.assertEqual(by_id["c.timer"]["state"], "unknown")

    def test_journal_start_only_is_unknown(self):
        nxt = NOW0 + 3600
        self.collect(fake_runner(
            timers=timers_line("gone.timer", "gone.service") + "\n",
            shows={"gone.timer": show_block("gone.timer", "일회성", "gone.service", nxt=nxt)}))
        rows = self.collect(fake_runner(journals={
            "gone.service": "Dec 14 07:00:20 systemd[1]: Started gone.service - 일회성.\n"}),
            now=NOW0 + 7200)
        mine = [r for r in rows if r["id"] == "gone.timer"]
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]["state"], "unknown")

    def test_list_read_failure_keeps_previous_state(self):
        self.collect(self.demo())
        def failing(argv):
            return None if "list-timers" in argv else ""
        rows = self.collect(failing, now=NOW0 + 60)
        mine = [r for r in rows if r["id"] == "demo.timer"]
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]["state"], "scheduled")

    def test_unknown_time_row_does_not_break_the_rest(self):
        runner = fake_runner(
            timers=(timers_line("demo.timer", "demo.service") + "\n"
                    + "- - - mystery.timer mystery.service\n"),
            shows={
                "demo.timer": show_block("demo.timer", "점검", "demo.service", nxt=NOW0 + 7200),
                "mystery.timer": show_block("mystery.timer", "미확인", "mystery.service"),
            })
        rows = self.collect(runner)
        by_id = {r["id"]: r for r in rows}
        self.assertEqual(by_id["demo.timer"]["state"], "scheduled")
        self.assertEqual(by_id["mystery.timer"]["state"], "unknown")
        self.assertIsNone(by_id["mystery.timer"]["at"])

    def test_unreadable_fragment_withheld(self):
        # show answered nothing for the unit: no block at all.
        rows = self.collect(fake_runner(timers=timers_line("demo.timer", "demo.service") + "\n"))
        self.assertNotIn("demo.timer", {r["id"] for r in rows})
        # show answered but FragmentPath was not in it: classification withheld.
        rows = self.collect(self.demo(fragment=None))
        self.assertNotIn("demo.timer", {r["id"] for r in rows})

    def test_journal_budget_caps_lookups(self):
        nxt = NOW0 + 3600
        timers, shows, journals, calls = "", {}, {}, []
        for i in range(7):
            unit, service = f"u{i}.timer", f"u{i}.service"
            timers += timers_line(unit, service) + "\n"
            shows[unit] = show_block(unit, f"단위 {i}", service, nxt=nxt)
            journals[service] = (f"Dec 14 07:00:20 systemd[1]: Started {service} - x.\n"
                                 f"Dec 14 07:00:21 systemd[1]: Finished {service} - x.\n")
        self.collect(fake_runner(timers=timers, shows=shows))
        base = fake_runner(journals=journals)

        def counting(argv):
            if argv[0] == "journalctl":
                calls.append(argv)
            return base(argv)

        rows = self.collect(counting, now=NOW0 + 7200)
        states = [r["state"] for r in rows if r["id"].startswith("u")]
        self.assertEqual(len(calls), 5)
        self.assertEqual(states.count("ran"), 5)
        self.assertEqual(states.count("unknown"), 2)

    def test_empty_result_is_cached(self):
        calls = []
        def counting(argv, runner=None):
            calls.append("list-timers" in argv)
            return ""
        with mock.patch.object(scheduled, "_run", counting):
            scheduled.collect(now=NOW0)
            scheduled.collect(now=NOW0 + 5)
        self.assertEqual(calls.count(True), 1)



    def test_vanished_row_survives_read_failure(self):
        self.collect(self.demo())
        rows = self.collect(fake_runner(), now=NOW0 + 600)
        mine = [r for r in rows if r["id"] == "demo.timer"]
        self.assertEqual(mine[0]["state"], "cancelled")
        def failing(argv):
            return None if "list-timers" in argv else ""
        rows = self.collect(failing, now=NOW0 + 1200)
        mine = [r for r in rows if r["id"] == "demo.timer"]
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]["state"], "cancelled")   # last shown, not resurrected scheduled

    def test_reappearing_unit_clears_gone_future(self):
        nxt = NOW0 + 3600
        present = fake_runner(
            timers=timers_line("demo.timer", "demo.service") + "\n",
            shows={"demo.timer": show_block("demo.timer", "점검", "demo.service", nxt=nxt)})
        self.collect(present)
        rows = self.collect(fake_runner(), now=NOW0 + 600)
        self.assertEqual({r["id"]: r for r in rows}["demo.timer"]["state"], "cancelled")
        rows = self.collect(present, now=NOW0 + 1200)
        self.assertEqual({r["id"]: r for r in rows}["demo.timer"]["state"], "scheduled")
        rows = self.collect(fake_runner(journals={
            "demo.service": "Dec 14 07:00:21 systemd[1]: Finished demo.service - 점검.\n"}),
            now=NOW0 + 7200)
        self.assertEqual({r["id"]: r for r in rows}["demo.timer"]["state"], "ran")

    def test_journal_budget_rotates_across_passes(self):
        nxt = NOW0 + 3600
        timers, shows, journals = "", {}, {}
        for i in range(7):
            unit, service = f"u{i}.timer", f"u{i}.service"
            timers += timers_line(unit, service) + "\n"
            shows[unit] = show_block(unit, f"단위 {i}", service, nxt=nxt)
            journals[service] = (f"Dec 14 07:00:20 systemd[1]: Started {service} - x.\n"
                                 f"Dec 14 07:00:21 systemd[1]: Finished {service} - x.\n")
        self.collect(fake_runner(timers=timers, shows=shows))
        gone = fake_runner(journals=journals)
        first = {r["id"]: r for r in self.collect(gone, now=NOW0 + 7200)}
        self.assertEqual([first[f"u{i}.timer"]["state"] for i in range(7)],
                         ["ran"] * 5 + ["unknown"] * 2)
        second = {r["id"]: r for r in self.collect(gone, now=NOW0 + 7300)}
        self.assertEqual(second["u5.timer"]["state"], "ran")
        self.assertEqual(second["u6.timer"]["state"], "ran")

    def test_settled_outcomes_stay_and_spend_no_lookup(self):
        # R4 review: rotating the budget over settled units turned a read
        # ran/failed back to unknown on the passes that skipped it.
        nxt = NOW0 + 3600
        timers, shows, journals = "", {}, {}
        for i in range(7):
            unit, service = f"u{i}.timer", f"u{i}.service"
            timers += timers_line(unit, service) + "\n"
            shows[unit] = show_block(unit, f"단위 {i}", service, nxt=nxt)
            journals[service] = (f"Dec 14 07:00:20 systemd[1]: Started {service} - x.\n"
                                 f"Dec 14 07:00:21 systemd[1]: Finished {service} - x.\n")
        self.collect(fake_runner(timers=timers, shows=shows))
        base, calls = fake_runner(journals=journals), []

        def counting(argv):
            if argv[0] == "journalctl":
                calls.append(argv)
            return base(argv)

        self.collect(counting, now=NOW0 + 7200)
        self.assertEqual(len(calls), 5)
        for when, lookups in ((NOW0 + 7300, 2), (NOW0 + 7400, 0), (NOW0 + 7500, 0)):
            calls.clear()
            rows = {r["id"]: r for r in self.collect(counting, now=when)}
            self.assertEqual(len(calls), lookups)
            self.assertEqual([rows[f"u{i}.timer"]["state"] for i in range(7)], ["ran"] * 7)


class FailedAttributionTests(TranscriptAttributionTests):
    def test_failed_systemd_run_not_attributed(self):
        path = self.write_transcript("b3.jsonl", [
            self.bash_row("systemd-run --user --unit=demo --on-calendar='2026-12-15 04:00' /bin/true"),
            self.systemd_result_row(text="Running timer as unit: demo.timer", is_error=True)])
        shell_jobs.read_claude_jobs(path, session_id="sid-b3")
        self.assertEqual(shell_jobs.transcript_unit_owners(), {})

    def test_success_without_unit_wording_not_attributed(self):
        path = self.write_transcript("b3.jsonl", [
            self.bash_row("systemd-run --user --unit=demo --on-calendar='2026-12-15 04:00' /bin/true"),
            self.systemd_result_row(text="타이머를 걸었습니다")])
        shell_jobs.read_claude_jobs(path, session_id="sid-b3")
        self.assertEqual(shell_jobs.transcript_unit_owners(), {})


if __name__ == "__main__":
    unittest.main()
