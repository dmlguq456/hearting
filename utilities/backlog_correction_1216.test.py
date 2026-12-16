"""12-16 (the person: "에이전트가 반복해서 앞으로 그러지 않겠다는 말만큼 의미없는게 없어"): a correction the person
asked for stays one open job until the work linked to it is verified (artifact-path-contract U11a).

The flow the incident lacked, through the shipped command (`hearting run backlog`): the correction comes in and is
written once with what counts as done (`verify:`) and the work that carries it (`route:`); the same request again adds
nothing; an apology, a promise, a received answer or a remembered note closes nothing; the work stops, another owner
continues it as a later route, a further correction arrives, and only the verified completion of the work linked last,
after that correction, closes the job, once. Jobs without `verify:` close as before.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import datetime
import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities")]
import backlog_items as B  # noqa: E402

TITLE = "Turso 복제 사고 재발 방지와 교정 결과 검증"
SOURCE = "사용자 “재발한 원인을 조사해. 그리고 하팅에서 해결 방안을 마련해”"
VERIFY = "모의 CLI·라이브러리 원격 호출 0회, 허용 사례와 로컬 복원 통과"


def env():
    out = dict(os.environ, AGENT_HOME=str(ROOT))
    out.pop("AGENT_ARTIFACT_ROOT", None)
    return out


def iso(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


class CorrectionJobTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="blg-correction-")
        self.addCleanup(self._tmp.cleanup)
        self.project = Path(self._tmp.name) / "project"
        self.root = self.project / ".agent_reports"
        (self.root / ".runtime" / "routes").mkdir(parents=True)
        self.cycles = self.root / ".runtime" / "artifact-producer" / "v1" / "cycles"
        self.cycles.mkdir(parents=True)
        self.file = self.root / "backlog.md"
        self.closed = self.root / "backlog-closed.md"

    def run_backlog(self, *args, ok=True):
        done = subprocess.run(["sh", str(ROOT / "tools/install/harness.sh"), "run", "backlog", *args], cwd=self.project,
                              env=env(), capture_output=True, text=True, timeout=120)
        if ok:
            self.assertEqual(done.returncode, 0, done.stderr)
        return done

    def route(self, route_id):
        (self.root / ".runtime" / "routes" / f"{route_id}.json").write_text(json.dumps({"route_id": route_id}))
        return route_id

    def cycle(self, route_id, cycle_id, *, state, cycle_state=None, completed=None):
        record = {"cycle_id": cycle_id, "route_id": route_id, "state": state, "schema_version": 1,
                  "started_on": iso(datetime.datetime.now(datetime.timezone.utc))}
        if cycle_state:
            record["cycle_state"] = cycle_state
        if completed:
            record["completion"] = {"at": iso(completed)}
        (self.cycles / f"{cycle_id}.json").write_text(json.dumps(record))

    def job(self):
        found = [job for _h, job in B.jobs(B.parse(self.file.read_text(encoding="utf-8").splitlines()))
                 if job["title"].strip() == TITLE]
        return found

    def refused(self, *args, says):
        before = (self.file.read_bytes(), self.closed.read_bytes() if self.closed.exists() else None)
        done = self.run_backlog("close", TITLE, *args, ok=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("stays open", done.stderr)
        self.assertIn(says, done.stderr)
        self.assertEqual((self.file.read_bytes(), self.closed.read_bytes() if self.closed.exists() else None), before,
                         "a refused close writes nothing")

    def test_received_interrupted_handed_over_and_closed_once_on_the_latest_verification(self):
        now = lambda: datetime.datetime.now(datetime.timezone.utc)  # noqa: E731
        first = self.route("rt-" + "a" * 16)
        # Received: one job, with what counts as done and the work that carries it.
        self.run_backlog("add", TITLE, "--campaign", "2026-12-16_incident-recurrence", "--kind", "fix",
                         "--source", SOURCE, "--verify", VERIFY, "--route", first, "--priority", "1")
        text = self.file.read_text(encoding="utf-8")
        self.assertIn(f"  verify: {VERIFY}\n", text)
        self.assertRegex(text, rf"  route: {first} · linked [0-9T:-]+Z\n")
        # The same request again (a new session, a repeated message): still one job, one link.
        again = self.run_backlog("add", TITLE, "--campaign", "2026-12-16_incident-recurrence", "--route", first)
        self.assertIn("already linked", again.stdout)
        self.assertEqual(len(self.job()), 1)
        self.assertEqual(self.file.read_text(encoding="utf-8").count(f"route: {first}"), 1)
        # Apologies, promises, a received answer or a remembered note are no evidence.
        self.refused("--text", "사과드립니다. 앞으로 그러지 않겠습니다", says="no producer cycle")
        self.refused("--text", "답변 수신 확인(ACK)·기억 저장 완료", says="no producer cycle")
        # The work starts, then stops: abandoned is not a completion.
        self.cycle(first, "cyc_first", state="open")
        self.refused(says="still running")
        self.cycle(first, "cyc_first", state="sealed", cycle_state="abandoned")
        self.refused(says="ended without a completion")
        # Another owner continues it as a later route; linking it twice is one line.
        time.sleep(1.1)
        second = self.route("rt-" + "b" * 16)
        self.run_backlog("link", TITLE, second)
        self.assertIn("already linked", self.run_backlog("link", TITLE, second).stdout)
        self.cycle(second, "cyc_second", state="open")
        self.refused(says="still running")
        # A progress note while it runs holds nothing; its completion after the link closes the job.
        self.run_backlog("note", TITLE, "진행: 1단계 구현 완료, 검토 대기")
        time.sleep(1.1)
        self.cycle(second, "cyc_second", state="sealed", cycle_state="completed", completed=now())
        self.assertIn("close: allowed", self.run_backlog("evidence", TITLE).stdout)
        # The person says it again before it is closed: that correction is written, not dropped.
        time.sleep(1.1)
        said = self.run_backlog("add", TITLE, "--note", "사용자: 아직도 원격 호출이 난다", "--route", second)
        self.assertIn("already open", said.stdout)
        self.assertRegex(self.file.read_text(encoding="utf-8"),
                         r"  correction: 사용자: 아직도 원격 호출이 난다 · at [0-9T:-]+Z\n")
        self.refused(says="before the last correction")
        # The same correction again adds no second line.
        self.run_backlog("add", TITLE, "--note", "사용자: 아직도 원격 호출이 난다", "--route", second)
        self.assertEqual(self.file.read_text(encoding="utf-8").count("correction:"), 1)
        # An old completed route linked now is earlier evidence, not this correction's.
        old = self.route("rt-" + "c" * 16)
        self.cycle(old, "cyc_old", state="sealed", cycle_state="completed",
                   completed=now() - datetime.timedelta(days=30))
        self.run_backlog("link", TITLE, old)
        self.refused(says="completed before it was linked")
        shown = self.run_backlog("evidence", TITLE).stdout
        self.assertIn(f"verify: {VERIFY}", shown)
        self.assertIn("correction at", shown)
        self.assertIn("close: refused", shown)
        # The work that covers the correction, completed after it, closes the job once.
        time.sleep(1.1)
        latest = self.route("rt-" + "d" * 16)
        self.run_backlog("link", TITLE, latest)
        self.cycle(latest, "cyc_latest", state="sealed", cycle_state="completed",
                   completed=now() + datetime.timedelta(seconds=1))
        self.assertIn("close: allowed", self.run_backlog("evidence", TITLE).stdout)
        done = self.run_backlog("close", TITLE, "--text", "실행 경계에서 확인")
        self.assertIn("Closed", done.stdout)
        closed = self.closed.read_text(encoding="utf-8")
        self.assertRegex(closed, rf"  closed: [0-9-]+ completed by linked work {latest} \(cycle cyc_latest, "
                                 r"[0-9T:-]+Z\) 실행 경계에서 확인\n")
        self.assertEqual(closed.count(f"- {TITLE}"), 1)
        self.assertEqual(self.job(), [])
        again = self.run_backlog("close", TITLE, ok=False)
        self.assertNotEqual(again.returncode, 0)
        self.assertEqual(self.closed.read_text(encoding="utf-8").count(f"- {TITLE}"), 1, "closed once")

    def test_the_running_work_closes_after_a_correction_it_receives(self):
        first = self.route("rt-" + "1" * 16)
        self.run_backlog("add", TITLE, "--verify", VERIFY, "--route", first)
        self.cycle(first, "cyc_one", state="open")
        time.sleep(1.1)
        self.run_backlog("note", TITLE, "사용자: 비밀 답변도 검색하지 마", "--correction")
        self.refused(says="still running")
        time.sleep(1.1)
        self.cycle(first, "cyc_one", state="sealed", cycle_state="completed",
                   completed=datetime.datetime.now(datetime.timezone.utc))
        self.assertIn("Closed", self.run_backlog("close", TITLE).stdout)

    def test_re_input_elsewhere_joins_the_one_open_job(self):
        first = self.route("rt-" + "2" * 16)
        self.run_backlog("add", TITLE, "--campaign", "c1", "--verify", VERIFY, "--route", first)
        self.run_backlog("add", TITLE + " 후속 정리", "--campaign", "c1")      # a title sharing the prefix
        done = self.run_backlog("add", TITLE, "--campaign", "c2", "--topic", "다른 주제", "--route", first)
        self.assertIn("already open", done.stdout)
        self.assertEqual(len(self.job()), 1, "no second job in another campaign")
        self.assertEqual(self.file.read_text(encoding="utf-8").count(f"route: {first}"), 1)
        # Two hand-written jobs with the one title: nothing is guessed.
        self.run_backlog("add", "Twice", "--campaign", "c1")
        self.run_backlog("add", "Twice", "--campaign", "c2")
        before = self.file.read_bytes()
        twice = self.run_backlog("add", "Twice", "--verify", VERIFY, ok=False)
        self.assertNotEqual(twice.returncode, 0)
        self.assertIn("open 2 times", twice.stderr)
        self.assertEqual(self.file.read_bytes(), before)

    def test_unregistered_route_is_not_linked(self):
        self.run_backlog("add", TITLE, "--verify", VERIFY)
        before = self.file.read_bytes()
        done = self.run_backlog("link", TITLE, "rt-" + "e" * 16, ok=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("no route", done.stderr)
        done = self.run_backlog("link", TITLE, "not-a-route", ok=False)
        self.assertIn("not a route id", done.stderr)
        self.assertEqual(self.file.read_bytes(), before)
        self.refused(says="no registered work is linked")

    def test_an_existing_job_gains_its_criterion_and_work_once(self):
        # The 12-16 job was written before verify: existed; the same request joins it, it does not duplicate it.
        self.run_backlog("add", TITLE, "--kind", "fix", "--source", SOURCE)
        first = self.route("rt-" + "9" * 16)
        done = self.run_backlog("add", TITLE, "--verify", VERIFY, "--route", first)
        self.assertIn("already open", done.stdout)
        text = self.file.read_text(encoding="utf-8")
        self.assertEqual(text.count(f"verify: {VERIFY}"), 1)
        self.assertEqual(text.count(f"route: {first}"), 1)
        self.assertIn("its verify: line is kept",
                      self.run_backlog("link", TITLE, first, "--verify", "다른 기준").stdout)
        self.assertEqual(self.file.read_text(encoding="utf-8").count("verify:"), 1)
        self.assertEqual(len(self.job()), 1)
        self.refused(says="no producer cycle")

    def test_jobs_without_verify_close_as_before(self):
        self.run_backlog("add", "Panel shows the wrong count", "--kind", "fix")
        done = self.run_backlog("close", "Panel shows the wrong count", "--text", "fixed by #1234")
        self.assertIn("Closed", done.stdout)
        self.assertIn("closed: ", self.closed.read_text(encoding="utf-8"))
        self.assertIn("fixed by #1234", self.closed.read_text(encoding="utf-8"))
        self.assertNotIn("verified:", self.closed.read_text(encoding="utf-8"))
        self.assertIn("(none: closes as any job)", self.run_backlog("add", "Other", "--kind", "task") and
                      self.run_backlog("evidence", "Other").stdout)

    def test_a_continuation_is_judged_by_its_own_completion(self):
        import backlog
        from unittest import mock
        first, later = "rt-" + "3" * 16, "rt-" + "4" * 16
        t1, t2 = "2026-12-16T01:00:00Z", "2026-12-16T03:00:00Z"
        record = {"cycle_id": "cyc_shared", "route_id": first, "state": "sealed", "cycle_state": "completed",
                  "completion": {"at": t1}}

        def event(kind, by, at, route=None):
            return {"event_type": kind, "recorded_at": at, "provenance": {"producer_route_id": by},
                    "payload": {"route_id": route} if route else {}}
        closed_again = {"cycle": {"state": "completed"}, "events": [
            event("cycle.completed", first, t1), event("route.terminal.recorded", first, t1, first),
            event("cycle.completed", later, t2), event("route.terminal.recorded", later, t2, later)]}
        with mock.patch.object(backlog, "_cycle_document", return_value=closed_again):
            self.assertEqual(backlog.route_completion(self.root, record, later), backlog._parse_utc(t2))
            self.assertEqual(backlog.route_completion(self.root, record, first), backlog._parse_utc(t1))
        abandoned_first = {"cycle": {"state": "completed"}, "events": [
            event("cycle.abandoned", first, t1), event("route.terminal.recorded", first, t1, first),
            event("route.terminal.recorded", later, t2, later)]}
        with mock.patch.object(backlog, "_cycle_document", return_value=abandoned_first):
            self.assertIsNone(backlog.route_completion(self.root, record, first),
                              "the route that abandoned the cycle did not complete it")
            self.assertEqual(backlog.route_completion(self.root, record, later), backlog._parse_utc(t2))
        with mock.patch.object(backlog, "_cycle_document", return_value=None):
            self.assertEqual(backlog.route_completion(self.root, record, first), backlog._parse_utc(t1))
            self.assertIsNone(backlog.route_completion(self.root, record, later),
                              "the first completion is not a continuation's")

    def test_reader_keeps_the_new_lines_as_text(self):
        first = self.route("rt-" + "f" * 16)
        self.run_backlog("add", TITLE, "--kind", "fix", "--verify", VERIFY, "--route", first)
        job = self.job()[0]
        self.assertEqual(job["kind"], "fix")
        self.assertIn((None, f"verify: {VERIFY}"), job["lines"])
        self.assertTrue(any(name is None and value.startswith(f"route: {first}") for name, value in job["lines"]))


if __name__ == "__main__":
    unittest.main()
