"""12-01: the panel's ROUTE box keeps its last rows while the shared producer is alive but late.

The projection's age counts from when a pass began; a pass of about 93 seconds put the cache past
``_DISPLAY_TTL`` (180 s) before the next write, ``cached_view`` read it as missing and the panel drew
an empty ROUTE box every cycle. While a producer still holds ``.projection.lock`` the panel now keeps
the last published route rows (``late_route_view``) up to 600 seconds old, the producer's own idle
cut; without one, a clock gone back, and every question, count and answer reader stay as they were.

A private HOME holds a real projection file; the test itself holds the lock where a producer would,
and ``_request_producer`` only records, so no producer process is ever started.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import fcntl
import importlib.util
import json
import re
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools")]
spec = importlib.util.spec_from_file_location("session_shell_late_routes_1201", ROOT / "utilities/session_shell.py")
shell = importlib.util.module_from_spec(spec)
sys.modules["session_shell_late_routes_1201"] = shell
spec.loader.exec_module(shell)

import human_wait_state as waits  # noqa: E402
import session_tidy  # noqa: E402
from fleet import gitinfo  # noqa: E402

SID = "5f0c2a7e-1b2d-4c6e-9a8f-0000000012a1"
KEY = "claude\0" + SID
TITLE = "Keep the route rows while late"
ROUTE = {"id": "rt-late", "title": TITLE, "state": "running", "worker_stage": "execute",
         "shape": "one-shot", "owner": "autopilot-code",
         "stages": [{"name": "plan", "st": "done"}, {"name": "execute", "st": "active"}]}
RENDERER = ROOT / "utilities/session-shell/panel-view.cjs"


class LateProducer(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="late-routes-1201-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        saved = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(saved)))
        for key in tuple(os.environ):
            if key.startswith(("AGENT_", "HERDR_", "OPENCODE_", "CLAUDE_", "CODEX_", "XDG_", "HARNESS_")):
                os.environ.pop(key, None)
        self.home = self.root / "home"
        self.home.mkdir()
        os.environ.update(HOME=str(self.home), XDG_STATE_HOME=str(self.home / ".local" / "state"),
                          XDG_CACHE_HOME=str(self.home / ".cache"), AGENT_PEER_LEDGER_ROOT=str(self.root / "peer"))
        self.requests = []
        patcher = mock.patch.object(waits, "_request_producer",
                                    side_effect=lambda *a, **k: self.requests.append(a))
        patcher.start()
        self.addCleanup(patcher.stop)

    def publish(self, age):
        now = time.time()
        waits._write(waits._cache_path(), {
            "schema_version": 3, "observed_at": now - age, "items": [], "by_session": {}, "total": 0,
            "older": 0, "complete": True, "route_panels": {KEY: [ROUTE]}, "route_status": {KEY: "route 1"}})
        return now

    def hold_lock(self):
        """Where the producer would be: an exclusive hold on ``.projection.lock`` for the test's life."""
        root = waits.state_root()
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(root / ".projection.lock", os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    # ① a live producer, a cache 200 seconds old: the route rows come back as they were
    def test_live_producer_keeps_the_last_route_rows(self):
        self.publish(200)
        self.hold_lock()
        self.assertIsNone(waits.cached_view(request=False))        # the display TTL itself is unchanged
        late = waits.late_route_view()
        self.assertEqual(late["route_panels"], {KEY: [ROUTE]})
        # No question field rides along: waits, counts and answers read what cached_view gives them.
        for name in ("items", "by_session", "total", "complete", "unattributed", "health"):
            self.assertNotIn(name, late)

    # ② no producer, the same cache: as before (nothing)
    def test_no_producer_reads_nothing_as_before(self):
        self.publish(200)
        self.assertIsNone(waits.late_route_view())
        lock = waits.state_root() / ".projection.lock"
        lock.touch(mode=0o600)                        # a lock file nobody holds (a producer that ended)
        self.assertIsNone(waits.late_route_view())
        self.assertFalse(lock.stat().st_size)          # the probe never wrote or took it

    # ③ a clock gone back (negative age) is refused as before, producer or not
    def test_negative_age_is_still_refused(self):
        self.publish(-30)
        self.hold_lock()
        self.assertIsNone(waits.cached_view(request=False))
        self.assertIsNone(waits.late_route_view())

    def test_counts_and_answer_reads_are_unchanged(self):
        self.publish(200)
        self.hold_lock()
        self.assertIsNone(waits._read_cache())
        self.assertIsNone(waits.cached_count("claude", SID))
        self.assertEqual(waits.cached_statusline("claude", SID), (None, ""))
        self.assertTrue(self.requests)                 # a stale cache still asks the producer

    # ④ the panel the shell draws: the ROUTE box is not empty
    def panel(self, *, live):
        self.publish(200)
        if live:
            self.hold_lock()
        # Git fields are outside the assertions. Don't launch a detached refresh into this home.
        self.addCleanup(os.close, gitinfo._display_claim(gitinfo._display_request(str(self.root))))
        with mock.patch.object(session_tidy, "prompt_display", return_value={"received": []}):
            payload = shell.panel_projection("claude", SID, columns=36, rows=40, side=True)
        script = r"""
const fs=require('node:fs'),view=require(process.argv[1]);const p=JSON.parse(fs.readFileSync(0,'utf8'));
const r=view.render({width:36,height:40,side:true,fill:true,model:p.panel,native:p.native_display||{},state:'working',
  harness:'claude',frame:0,routeScroll:0,cwd:'',background:'dark',brief:()=>null,sent:()=>null});
process.stdout.write(JSON.stringify(r.rows.map(row=>row.map(part=>part.text).join(''))));"""
        drawn = subprocess.run(["node", "-e", script, str(RENDERER)], input=json.dumps(payload), text=True,
                               capture_output=True, timeout=60, check=True)
        return payload, json.loads(drawn.stdout)

    def test_drawn_panel_keeps_the_route_box_with_a_live_producer(self):
        payload, rows = self.panel(live=True)
        self.assertEqual([row.get("title") for row in payload["panel"]["routes"]], [TITLE])
        self.assertTrue(payload["panel"]["route_read_at"])   # only the route popup's first screen says as of when
        text = "\n".join(rows)
        # (12-02, the work tab's boxes: the routes stand in a box per zone, here `1 DISPATCH`; before, one `1 ROUTE` box)
        self.assertRegex(text, r"╭─ 1 (ROUTE|DIRECT|DISPATCH)", text)
        self.assertIn("Keep the route", text, text)
        self.assertEqual(payload["questions"], [])            # questions stay as with no view

    def test_drawn_panel_without_producer_is_as_before(self):
        payload, rows = self.panel(live=False)
        self.assertEqual(payload["panel"]["routes"], [])
        self.assertFalse(re.search(r"Keep the route", "\n".join(rows)))
        self.assertTrue(self.requests)

    # ⑤ a resting producer keeps the lock over an hours-old cache: past 600 s the rows are not shown
    def test_hours_old_cache_is_dropped_even_with_the_lock_held(self):
        self.hold_lock()
        self.publish(7200)
        self.assertIsNone(waits.late_route_view())
        self.publish(200)                               # a late pass (about 93 s) stays within the cap
        self.assertEqual(waits.late_route_view()["route_panels"], {KEY: [ROUTE]})

    # ⑥ a FIFO where the lock file would be: no producer, and the probe does not wait for a writer
    def test_lock_path_that_is_not_a_file_is_no_producer(self):
        self.publish(200)
        os.mkfifo(waits.state_root() / ".projection.lock", 0o600)
        signal.signal(signal.SIGALRM, lambda *_: self.fail("the probe waited on a FIFO"))
        self.addCleanup(signal.signal, signal.SIGALRM, signal.SIG_DFL)
        signal.alarm(5)
        self.addCleanup(signal.alarm, 0)
        self.assertIsNone(waits.late_route_view())


if __name__ == "__main__":
    unittest.main()
