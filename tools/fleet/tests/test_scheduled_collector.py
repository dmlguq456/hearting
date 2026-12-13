"""12-14: the SCHEDULED box's collector, producer, panel rows and render.

The collector is driven only by fake ``systemctl``/``journalctl`` output and
temporary at/crontab/watch fixtures: no real timer is touched. Covered: the
five states (scheduled/ran/failed/cancelled-suspected/unknown) through the
snapshot state machine, ``[tag]`` attribution markers, crontab comments read
without their commands, peer-watch ownership, the producer's tag resolution,
the panel rows, and the real panel renderer (node) at tall and tiny heights.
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
               fragment=None):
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
        if argv[:2] == ["crontab", "-l"]:
            return ""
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
        kw.setdefault("watch_root", str(Path(self.temp.name) / "no-watches"))
        kw.setdefault("at_dir", str(Path(self.temp.name) / "no-at"))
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
        self.assertIn("주간 점검", row["name"])
        self.assertNotIn("[b3]", row["name"])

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

    def test_crontab_comment_only_never_reads_command(self):
        text = ("# [b3] 야간 정리\n"
                "0 4 * * * TOKEN=supersecretvalue /opt/run.sh --key abcdefghij\n"
                "# 태그 없는 주기 점검\n"
                "*/10 * * * * /usr/bin/check.sh\n"
                "30 5 * * * /usr/bin/bare.sh\n")
        rows = self.collect(NOW0, fake_runner(), crontab=text)
        by_name = {r["name"]: r for r in rows}
        tagged = [r for r in rows if r["tag"] == "b3"]
        self.assertEqual(len(tagged), 1)
        self.assertIn("야간 정리", tagged[0]["name"])
        self.assertEqual(tagged[0]["at"],
                         time.mktime((2026, 12, 15, 4, 0, 0, 0, 0, -1)))
        for row in rows:
            self.assertNotIn("supersecretvalue", json.dumps(row, ensure_ascii=False))
            self.assertNotIn("run.sh", json.dumps(row, ensure_ascii=False))
        plain = [r for r in rows if r["tag"] is None]
        self.assertEqual(len(plain), 1)
        self.assertIn("주기 점검", plain[0]["name"])
        self.assertEqual(len(rows), 2)   # the bare (uncommented) job is no session's row

    def test_cron_next_or_rule(self):
        # dom=15 or dow=Monday: from Mon 2026-12-14 06:00 the 15th 04:00 wins.
        self.assertEqual(scheduled._cron_next("0 4 15 * 1", NOW0),
                         time.mktime((2026, 12, 15, 4, 0, 0, 0, 0, -1)))
        self.assertEqual(scheduled._cron_next("0 4 * * 1", NOW0),
                         time.mktime((2026, 12, 21, 4, 0, 0, 0, 0, -1)))

    def test_at_spool_and_watch_rows(self):
        root = Path(self.temp.name)
        at_dir = root / "atjobs"
        at_dir.mkdir()
        (at_dir / "42").write_text("%f\nsome command TOKEN=x\n" % (NOW0 + 3600))
        watch_root = root / "peer-watches"
        watch_root.mkdir()
        (watch_root / "w1.json").write_text(json.dumps(
            {"steward": {"harness": "claude", "session_id": "sid-b3"},
             "target": "codex:sid-x"}))
        (watch_root / "w2.json").write_text(json.dumps(
            {"steward": {"harness": "opencode", "session_id": "sid-y"},
             "target": "claude:sid-z"}))
        (watch_root / "w2.receipt.json").write_text(json.dumps({"state": "done"}))
        old_arm = watch_root / "w0.json"
        old_arm.write_text(json.dumps(
            {"steward": {"harness": "claude", "session_id": "sid-b3"}, "target": "x"}))
        os.utime(old_arm, (NOW0 - 90000, NOW0 - 90000))   # past the 24h retention: history, not a row
        rows = self.collect(NOW0, fake_runner(), watch_root=str(watch_root),
                            at_dir=str(at_dir))
        at_rows = [r for r in rows if r["source"] == "at"]
        self.assertEqual(len(at_rows), 1)
        self.assertEqual(at_rows[0]["at"], NOW0 + 3600)
        self.assertIsNone(at_rows[0]["tag"])
        self.assertNotIn("some command", json.dumps(at_rows[0], ensure_ascii=False))
        watches = {r["id"]: r for r in rows if r["source"] == "watch"}
        self.assertEqual(watches["watch:w1"]["owner"], ("claude", "sid-b3"))
        self.assertEqual(watches["watch:w1"]["state"], "scheduled")
        self.assertEqual(watches["watch:w2"]["state"], "ran")
        self.assertNotIn("watch:w0", watches)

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
            {"id": "watch:w1", "name": "peer 감시", "state": "scheduled", "at": None,
             "tag": None, "owner": ("claude", "sid-b3"), "source": "watch",
             "evidence": "peer watch 감시 중", "failed": False},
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
        self.assertEqual({r["id"] for r in mine}, {"watch:w1", "demo.timer"})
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
        self.assertIn("SCHEDULED", tiny)                 # its head still stands
        self.assertNotIn("d7 작업 재개 확인", tiny)        # its rows yielded first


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

    def demo_runner(self, description="D7 재개 확인", fragment=None):
        return fake_runner(
            timers=timers_line("demo.timer", "demo.service") + "\n",
            shows={"demo.timer": show_block("demo.timer", description, "demo.service",
                                            nxt=NOW0 + 7200, fragment=fragment)})

    def collect(self, runner):
        return scheduled.collect(
            now=NOW0, runner=runner,
            watch_root=str(Path(self.temp.name) / "no-watches"),
            at_dir=str(Path(self.temp.name) / "no-at"))

    def test_named_systemd_run_attributes_to_its_session_panel(self):
        path = self.write_transcript("b3.jsonl", [self.bash_row(
            "systemd-run --user --unit=demo --on-calendar='2026-12-15 04:00' /bin/true")])
        shell_jobs.read_claude_jobs(path, session_id="sid-b3")
        owners, _cron = shell_jobs.transcript_reservations(NOW0)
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
            path = self.write_transcript(sid + ".jsonl", [self.bash_row(
                "systemd-run --user --unit=demo --on-calendar='2026-12-15 04:00' /bin/true",
                sid=sid)])
            shell_jobs.read_claude_jobs(path, session_id=sid)
        rows = self.collect(self.demo_runner())
        mine = [r for r in rows if r["id"] == "demo.timer"]
        self.assertEqual(len(mine), 1)
        self.assertIsNone(mine[0]["owner"])

    def test_unnamed_transient_is_not_recorded(self):
        path = self.write_transcript("b3.jsonl", [self.bash_row(
            "systemd-run --user --on-calendar='2026-12-15 04:00' /bin/true")])
        shell_jobs.read_claude_jobs(path, session_id="sid-b3")
        owners, _cron = shell_jobs.transcript_reservations(NOW0)
        self.assertEqual(owners, {})

    def test_cron_create_wakeup_and_delete(self):
        at = NOW0
        rows_in = [
            _claude_row("assistant", at, "sid-b3", [
                {"type": "tool_use", "id": "c1", "name": "CronCreate",
                 "input": {"cron": "0 4 * * *", "prompt": "야간 점검 token=supersecretvalue"}}]),
            _claude_row("user", at, "sid-b3", [
                {"type": "tool_result", "tool_use_id": "c1",
                 "content": "Scheduled job a1b2c3d4 created"}]),
            _claude_row("assistant", at, "sid-b3", [
                {"type": "tool_use", "id": "c2", "name": "CronCreate",
                 "input": {"cron": "0 5 * * *", "prompt": "지울 일"}}]),
            _claude_row("user", at, "sid-b3", [
                {"type": "tool_result", "tool_use_id": "c2",
                 "content": "Scheduled job b2c3d4e5 created"}]),
            _claude_row("assistant", at, "sid-b3", [
                {"type": "tool_use", "id": "d1", "name": "CronDelete",
                 "input": {"id": "b2c3d4e5"}}]),
            _claude_row("assistant", at, "sid-b3", [
                {"type": "tool_use", "id": "w1", "name": "ScheduleWakeup",
                 "input": {"delaySeconds": 3600, "reason": "재개 확인"}}]),
            _claude_row("user", at, "sid-b3", [
                {"type": "tool_result", "tool_use_id": "w1", "content": "Wakeup scheduled"}]),
        ]
        path = self.write_transcript("cron.jsonl", rows_in)
        shell_jobs.read_claude_jobs(path, session_id="sid-b3")
        _owners, cron_rows = shell_jobs.transcript_reservations(NOW0)
        self.assertEqual({r["key"] for r in cron_rows}, {"a1b2c3d4", "call:w1"})
        rows = self.collect(fake_runner())
        by_id = {r["id"]: r for r in rows}
        cron = by_id["cron:a1b2c3d4"]
        self.assertEqual(cron["owner"], ("claude", "sid-b3"))
        self.assertEqual(cron["at"], time.mktime((2026, 12, 15, 4, 0, 0, 0, 0, -1)))
        self.assertIn("야간 점검", cron["name"])
        self.assertNotIn("supersecretvalue", json.dumps(cron, ensure_ascii=False))
        self.assertEqual(by_id["cron:call:w1"]["at"], NOW0 + 3600)
        self.assertEqual(by_id["cron:call:w1"]["state"], "scheduled")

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


if __name__ == "__main__":
    unittest.main()
