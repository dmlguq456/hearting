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


if __name__ == "__main__":
    unittest.main()
