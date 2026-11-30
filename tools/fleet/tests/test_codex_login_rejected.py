import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
"""A refused Codex login (usage endpoint 401/403) is named, not papered over.

Fleet's Codex collector used to answer a 401 with the newest rollout's old rate limits, so the
USAGE line showed an earlier reading as current and never said why the live read failed.
"""
import json
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from fleet import render
from fleet.collectors import codex, usage_cache

NOW = 1_000_000.0


def _rollout(home, used=95):
    folder = os.path.join(home, "sessions", "2026", "11", "30")
    os.makedirs(folder)
    row = {"payload": {"rate_limits": {"primary": {"used_percent": used, "window_minutes": 300,
                                                   "resets_at": time.time() + 3600}}}}
    with open(os.path.join(folder, "rollout-1.jsonl"), "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "event_msg", "payload": {"type": "token_count", **row["payload"]}}) + "\n")


def _snapshot(error, reason, payload=None):
    return {"payload": payload, "freshness": "unknown" if payload is None else "stale",
            "observed_at": None, "attempted_at": NOW,
            "error_observation": {"error": error, "reason": reason, "observed_at": NOW}}


def _text(rows):
    return "\n".join(render._snapshot_line(row) for row in rows)


class CodexAccountUsageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.dict(os.environ, {"CODEX_HOME": self.tmp.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        _rollout(self.tmp.name)

    def usage(self, reason):
        codex._ACCT.update(ts=0.0, data=None)
        self.addCleanup(codex._ACCT.update, ts=0.0, data=None)
        with mock.patch.object(codex, "_api_usage_detail", return_value=(None, reason)):
            return codex.account_usage()

    def test_a_refused_login_is_an_auth_error_and_not_the_session_sample(self):
        self.assertEqual(self.usage("http-401"), {"error": "auth", "reason": "authentication-rejected"})
        self.assertEqual(self.usage("http-403"), {"error": "auth", "reason": "authentication-forbidden"})

    def test_other_failures_still_fall_back_to_the_session_sample(self):
        for reason in ("http-503", "timeout", "network:URLError", "no-auth"):
            with self.subTest(reason=reason):
                data = self.usage(reason)
                self.assertNotIn("error", data)
                self.assertEqual(data["rl_5h"], 95)

    def test_the_worker_clears_the_old_quota_and_the_error_survives_the_cache(self):
        with tempfile.TemporaryDirectory() as state, \
                mock.patch.dict(os.environ, {"FLEET_USAGE_STATE_DIR": state}):
            usage_cache.record("codex", {"rl_5h": 100, "windows": [["5h", 100, time.time() + 600]]})
            codex._ACCT.update(ts=0.0, data=None)
            self.addCleanup(codex._ACCT.update, ts=0.0, data=None)
            with mock.patch.object(codex, "_api_usage_detail", return_value=(None, "http-401")):
                usage_cache._worker("codex")
            snapshot = usage_cache.read("codex", stale_max=usage_cache.STALE_MAX)
        self.assertIsNone(snapshot["payload"])
        self.assertEqual((snapshot["error_observation"]["error"], snapshot["error_observation"]["reason"]),
                         ("auth", "authentication-rejected"))


class UsageCacheRecordErrorTest(unittest.TestCase):
    def test_record_error_replaces_the_reading_and_refuses_unknown_names(self):
        with tempfile.TemporaryDirectory() as state, \
                mock.patch.dict(os.environ, {"FLEET_USAGE_STATE_DIR": state}):
            usage_cache.record("codex", {"windows": [["5h", 100, NOW + 600]]}, now=NOW - 5)
            self.assertTrue(usage_cache.record_error("codex", "auth", "authentication-forbidden", now=NOW))
            snapshot = usage_cache.read("codex", now=NOW + 1, stale_max=900)
            self.assertNotIn("windows", snapshot["payload"] or {})
            self.assertEqual(snapshot["error_observation"]["reason"], "authentication-forbidden")
            self.assertFalse(usage_cache.record_error("codex", "not-an-error", now=NOW))
            self.assertFalse(usage_cache.record_error("claude", "auth", now=NOW))


class CodexUsageLineTest(unittest.TestCase):
    def rows(self, snapshots, width=120):
        return render._usage_header_rows([], usage_snapshots=snapshots, term_width=width, now=NOW)

    def test_codex_row_says_its_login_was_rejected(self):
        for reason, code in (("authentication-rejected", "(401)"), ("authentication-forbidden", "(403)")):
            with self.subTest(reason=reason):
                text = _text(self.rows({"codex": _snapshot("auth", reason)}))
                self.assertIn("Codex login rejected " + code + " — run Codex once to renew", text)
                self.assertNotIn("Go key", text)
                self.assertNotIn("expired", text)
                self.assertNotIn("%", text)

    def test_opencode_wording_stays_on_the_opencode_row(self):
        snapshots = {"codex": _snapshot("auth", "authentication-rejected"),
                     "opencode": _snapshot("auth", "authentication-rejected")}
        lines = _text(self.rows(snapshots)).splitlines()
        codex_line = next(line for line in lines if "Codex" in line)
        other_line = next(line for line in lines if line.strip().startswith(("OpenCode", "opencode")) or "Go usage" in line)
        self.assertNotIn("Go", codex_line)
        self.assertIn("Go key rejected", other_line)
        self.assertNotIn("Codex login", other_line)

    def test_a_non_auth_codex_error_keeps_the_measured_gauges(self):
        payload = {"rl_5h": 40, "rl_7d": 10, "rs_5h": NOW + 600, "rs_7d": NOW + 6000}
        text = _text(self.rows({"codex": {**_snapshot("unknown", "usage-unreadable", payload),
                                          "observed_at": NOW - 30}}))
        self.assertIn("40%", text)
        self.assertNotIn("Go key", text)
        self.assertNotIn("login rejected", text)


class _State(unittest.TestCase):
    """A private usage-state folder and CODEX_HOME holding one older rollout (100%)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        state = os.path.join(self.tmp.name, "usage")
        home = os.path.join(self.tmp.name, "codex")
        patcher = mock.patch.dict(os.environ, {"FLEET_USAGE_STATE_DIR": state, "CODEX_HOME": home})
        patcher.start()
        self.addCleanup(patcher.stop)
        _rollout(home, used=100)
        rollout = os.path.join(home, "sessions", "2026", "11", "30", "rollout-1.jsonl")
        os.utime(rollout, (time.time() - 120, time.time() - 120))
        codex._ACCT.update(ts=0.0, data=None)
        self.addCleanup(codex._ACCT.update, ts=0.0, data=None)

    def fleet(self, reason, payload=None):
        """One Fleet worker pass whose live read answers `reason` (or `payload` on success)."""
        codex._ACCT.update(ts=0.0, data=None)
        with mock.patch.object(codex, "_api_usage_detail", return_value=(payload, reason)):
            usage_cache._worker("codex")
        return usage_cache.read("codex", stale_max=usage_cache.STALE_MAX)


def _live(pct):
    return {"rl_5h": pct, "windows": [["5h", pct, time.time() + 3600]],
            "window_durations_seconds": [18000]}


class LateReplyOrderTest(_State):
    """Review 1 🔴2: a reply that began earlier never replaces a newer outcome."""

    def _capacity(self):
        import importlib.util
        path = os.path.join(os.path.dirname(__file__), "..", "..", "..", "utilities", "harness-capacity.py")
        spec = importlib.util.spec_from_file_location("hc_order_under_test", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def _paused(self, answer):
        import threading
        gate, started = threading.Event(), threading.Event()

        def detail():
            started.set()
            gate.wait(5)
            return answer
        return gate, started, detail

    def test_a_delayed_dispatch_refusal_does_not_cover_a_newer_fleet_reading(self):
        import threading
        capacity = self._capacity()
        gate, started, detail = self._paused((None, "http-401"))
        with mock.patch.object(codex, "_api_usage_detail", side_effect=detail):
            late = threading.Thread(target=capacity._codex_probe, args=(time.time(), 3600))
            late.start()
            started.wait(5)
        time.sleep(0.01)
        self.assertEqual(self.fleet("live", _live(30))["payload"]["rl_5h"], 30)
        gate.set(); late.join(5)
        snapshot = usage_cache.read("codex", stale_max=usage_cache.STALE_MAX)
        self.assertEqual(snapshot["payload"]["rl_5h"], 30)
        self.assertIsNone(snapshot["error_observation"])

    def test_a_delayed_fleet_reading_does_not_cover_a_newer_dispatch_refusal(self):
        import threading
        capacity = self._capacity()
        gate, started, detail = self._paused((_live(100), "live"))
        with mock.patch.object(codex, "_api_usage_detail", side_effect=detail):
            late = threading.Thread(target=usage_cache._worker, args=("codex",))
            late.start()
            started.wait(5)
        time.sleep(0.01)
        with mock.patch.object(codex, "_api_usage_detail", return_value=(None, "http-403")):
            self.assertIsNone(capacity._codex_probe(time.time(), 3600)[0])
        gate.set(); late.join(5)
        snapshot = usage_cache.read("codex", stale_max=usage_cache.STALE_MAX)
        self.assertNotIn("windows", snapshot["payload"] or {})
        self.assertEqual(snapshot["error_observation"]["reason"], "authentication-forbidden")
        self.assertIsNone(capacity.gauge_limit_epoch("codex"))

    def test_record_and_record_error_drop_an_older_observation(self):
        now = time.time()
        self.assertTrue(usage_cache.record("codex", _live(20), now=now))
        self.assertFalse(usage_cache.record_error("codex", "auth", "authentication-rejected", now=now - 1))
        self.assertTrue(usage_cache.record_error("codex", "auth", "authentication-rejected", now=now + 1))
        self.assertFalse(usage_cache.record("codex", _live(100), now=now))
        self.assertTrue(usage_cache.record_attempt("codex", now=now + 2))
        snapshot = usage_cache.read("codex", now=now + 3, stale_max=usage_cache.STALE_MAX)
        self.assertEqual(snapshot["error_observation"]["error"], "auth")


class RefusalThenTimeoutFleetTest(_State):
    """Review 1 🔴3 (Fleet): a timeout after a refusal does not publish the older session sample."""

    def test_refusal_then_timeout_or_503_then_live_success(self):
        for passing in ("timeout", "http-503"):
            with self.subTest(passing=passing):
                usage_cache.record("codex", _live(100), now=time.time() - 300)
                self.assertEqual(self.fleet("http-401")["error_observation"]["error"], "auth")
                after = self.fleet(passing)        # falls back to the 100% rollout sampled before the refusal
                self.assertNotIn("windows", after["payload"] or {})
                self.assertEqual(after["error_observation"]["error"], "auth")
                self.assertEqual(self.fleet("live", _live(25))["payload"]["rl_5h"], 25)

    def test_without_a_refusal_the_session_sample_still_stands_with_its_own_time(self):
        snapshot = self.fleet("timeout")
        self.assertEqual(snapshot["payload"]["rl_5h"], 100)
        self.assertLess(snapshot["observed_at"], time.time() - 60)   # the sample's time, not "now"


class ExplorerRefusalTest(_State):
    """Review 1 🔴4: the Fleet command's Explorer says why, ahead of a session's older windows."""

    def vm(self, sessions=()):
        from fleet.explorer.live import build_view_model
        return build_view_model({"sessions": list(sessions),
                                 "usage_snapshots": {"codex": usage_cache.read("codex")}},
                                cached_config={}, now=time.time())

    def codex_row(self, vm):
        return next((item for item in vm.usage if item.get("key") == "hb_codex"), None)

    def test_with_and_without_a_session_and_back_to_success(self):
        from fleet.explorer.frame import draw
        from fleet.explorer.state import NavState
        session = {"harness": "codex", "rl_windows": [["5h", 97, time.time() + 600]], "mtime": time.time()}
        for reason, code in (("http-401", "(401)"), ("http-403", "(403)")):
            self.fleet(reason)
            for sessions in ((), (session,)):
                with self.subTest(reason=reason, session=bool(sessions)):
                    row = self.codex_row(self.vm(sessions))
                    self.assertIsNotNone(row)
                    self.assertEqual(row["text"], "codex Login rejected " + code + " · run Codex")
                    self.assertFalse(any(row["windows"]))
                    for width in (60, 80):
                        for expanded in (False, True):
                            text = draw(self.vm(sessions), NavState(usage_open=expanded), width, 30,
                                        beat=1).text_rows()[1]
                            self.assertIn("Login rejected " + code + " · run Codex", text)
                            self.assertNotIn("97", text)
            self.fleet("live", _live(25))
            row = self.codex_row(self.vm((session,)))
            self.assertEqual(row["text"], "codex")
            self.assertTrue(any(row["windows"]))


class NarrowMonitorTest(unittest.TestCase):
    def test_sixty_and_eighty_columns_keep_the_code_and_the_action(self):
        for width, phrase in ((60, "Login rejected (401) · run Codex"),
                              (80, "Codex login rejected (401) — run Codex once to renew")):
            with self.subTest(width=width):
                rows = render._usage_header_rows([], usage_snapshots={
                    "codex": _snapshot("auth", "authentication-rejected")}, term_width=width, now=NOW)
                line = _text(rows)
                self.assertIn(phrase, line)
                self.assertLessEqual(max(len(text) for text in line.splitlines()), width)


if __name__ == "__main__":
    unittest.main()
