import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
"""A refused Codex login (usage endpoint 401/403) is shown beside the cached value, never over it.

The verdict and the cached value stay as they were (a refusal writes no error over the value);
Fleet's monitor and Explorer say why the value is old and what renews it.
"""
import json
import shutil
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from fleet import render
from fleet.collectors import codex, usage_cache

REASON = {"http-401": "authentication-rejected", "http-403": "authentication-forbidden"}


def _rollout(home, used=95):
    folder = os.path.join(home, "sessions", "2026", "11", "30")
    os.makedirs(folder)
    row = {"rate_limits": {"primary": {"used_percent": used, "window_minutes": 300,
                                       "resets_at": time.time() + 3600}}}
    with open(os.path.join(folder, "rollout-1.jsonl"), "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "event_msg", "payload": {"type": "token_count", **row}}) + "\n")


def _live(pct, now=None):
    now = time.time() if now is None else now
    return {"rl_5h": pct, "windows": [["5h", pct, now + 3600]], "window_durations_seconds": [18000]}


class _State(unittest.TestCase):
    """A private usage-state folder and CODEX_HOME holding one older session sample (95%)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        state, home = os.path.join(self.tmp.name, "usage"), os.path.join(self.tmp.name, "codex")
        patcher = mock.patch.dict(os.environ, {"FLEET_USAGE_STATE_DIR": state, "CODEX_HOME": home})
        patcher.start()
        self.addCleanup(patcher.stop)
        _rollout(home)
        codex._ACCT.update(ts=0.0, data=None, rejected=None)
        self.addCleanup(codex._ACCT.update, ts=0.0, data=None, rejected=None)

    def fleet(self, reason, payload=None):
        """One Fleet worker pass whose live read answers `reason` (or `payload` on success)."""
        codex._ACCT.update(ts=0.0, data=None)
        with mock.patch.object(codex, "_api_usage_detail", return_value=(payload, reason)):
            usage_cache._worker("codex")
        return usage_cache.read("codex", stale_max=usage_cache.STALE_MAX)


class WorkerTest(_State):
    def test_a_refusal_keeps_main_fallback_and_notes_itself_beside_the_value(self):
        for reason in ("http-401", "http-403"):
            with self.subTest(reason=reason):
                data = self.fleet("live", _live(25))["payload"]
                self.assertEqual(data["rl_5h"], 25)
                seen = self.fleet(reason)
                # main's fallback (the session sample) is what the cache holds; no `auth` error replaces it
                self.assertEqual(seen["payload"]["rl_5h"], 95)
                self.assertNotIn("error", seen["payload"])
                self.assertIsNone(seen["error_observation"])
                self.assertEqual(seen["login_rejected"]["reason"], REASON[reason])

    def test_without_a_sample_the_last_good_value_stays_untouched(self):
        self.fleet("live", _live(25))
        for old in os.listdir(os.path.join(os.environ["CODEX_HOME"], "sessions", "2026", "11", "30")):
            os.unlink(os.path.join(os.environ["CODEX_HOME"], "sessions", "2026", "11", "30", old))
        before = usage_cache.read("codex")
        seen = self.fleet("http-401")
        self.assertEqual(seen["payload"], before["payload"])
        self.assertEqual(seen["observed_at"], before["observed_at"])
        self.assertEqual(seen["login_rejected"]["reason"], "authentication-rejected")

    def test_a_failure_that_is_not_a_refusal_keeps_the_note_and_a_new_value_clears_it(self):
        self.fleet("live", _live(25))
        self.fleet("http-401")
        shutil.rmtree(os.path.join(os.environ["CODEX_HOME"], "sessions"))
        self.assertIsNotNone(self.fleet("timeout")["login_rejected"])
        self.assertIsNone(self.fleet("live", _live(30))["login_rejected"])
        self.assertIsNone(usage_cache.read("codex")["login_rejected"])

    def test_the_note_ages_out_with_the_cache_horizon(self):
        self.fleet("live", _live(25))
        self.fleet("http-401")
        later = time.time() + usage_cache.STALE_MAX + 5
        self.assertIsNone(usage_cache.read("codex", now=later)["login_rejected"])


def _snapshot(reason, pct=None, age=720):
    now = time.time()
    payload = _live(pct, now) if pct is not None else None
    return {"payload": payload, "freshness": "stale" if pct is not None else "unknown",
            "observed_at": now - age if pct is not None else None, "attempted_at": now,
            "error_observation": None,
            "login_rejected": {"reason": reason, "observed_at": now - 5}}


def _text(rows):
    return "\n".join(render._snapshot_line(row) for row in rows)


class MonitorTest(unittest.TestCase):
    def rows(self, snapshots, width=120):
        return render._usage_header_rows([], usage_snapshots=snapshots, term_width=width, now=time.time())

    def test_a_value_shows_beside_its_age_and_the_refusal(self):
        for reason, code in (("authentication-rejected", "(401)"), ("authentication-forbidden", "(403)")):
            with self.subTest(reason=reason):
                lines = _text(self.rows({"codex": _snapshot(reason, 25)}, 140)).splitlines()
                self.assertIn("25%", lines[0])
                self.assertNotIn("rejected", lines[0])
                self.assertIn("12m old · Codex login rejected " + code + " — run Codex once to renew", lines[1])

    def test_narrow_widths_keep_value_age_and_the_short_refusal(self):
        for width in (60, 80, 100):
            with self.subTest(width=width):
                lines = _text(self.rows({"codex": _snapshot("authentication-rejected", 25)}, width)).splitlines()
                self.assertTrue(all(len(line) <= width for line in lines), lines)
                self.assertIn("25%", lines[0])
                self.assertIn("12m old", lines[1])
                self.assertIn("401", lines[1])
                self.assertIn("run Codex", lines[1])

    def test_no_value_says_why_there_is_none(self):
        for width, phrase in ((60, "Login rejected (401) · run Codex"),
                              (120, "Codex login rejected (401) — run Codex once to renew")):
            with self.subTest(width=width):
                line = _text(self.rows({"codex": _snapshot("authentication-rejected")}, width))
                self.assertIn(phrase, line)
                self.assertNotIn("%", line)

    def test_a_snapshot_without_a_refusal_is_drawn_as_before(self):
        snapshot = _snapshot("authentication-rejected", 25)
        snapshot["login_rejected"] = None
        text = _text(self.rows({"codex": snapshot}, 140))
        self.assertIn("25%", text)
        self.assertNotIn("rejected", text)
        self.assertNotIn("old ·", text)


class ExplorerTest(_State):
    def vm(self, claude=None):
        from fleet.explorer.live import build_view_model
        snapshots = {"codex": usage_cache.read("codex"), **({"claude": claude} if claude else {})}
        return build_view_model({"sessions": [], "usage_snapshots": snapshots}, cached_config={},
                                now=time.time())

    def text(self, vm, width, expanded):
        from fleet.explorer.frame import draw
        from fleet.explorer.state import NavState
        rows = draw(vm, NavState(usage_open=expanded), width, 30, beat=1).text_rows()
        return "\n".join(rows[1:5] if expanded else rows[1:2])

    def aged(self, reason):
        """A 12-minute-old 25% value and then a refusal, as the cache keeps them."""
        self.fleet("live", _live(25))
        path = usage_cache._path("codex")
        with open(path, encoding="utf-8") as fh:
            item = json.load(fh)
        item["fetched_at"] -= 720
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(item, fh)
        for name in os.listdir(os.path.join(os.environ["CODEX_HOME"], "sessions", "2026", "11", "30")):
            os.unlink(os.path.join(os.environ["CODEX_HOME"], "sessions", "2026", "11", "30", name))
        self.fleet(reason)

    def test_value_age_and_reason_show_folded_and_open_and_vanish_after_a_good_read(self):
        for reason, code in (("http-401", "401"), ("http-403", "403")):
            self.aged(reason)
            for width in (60, 80, 100):
                for expanded in (False, True):
                    with self.subTest(reason=reason, width=width, expanded=expanded):
                        text = self.text(self.vm(), width, expanded)
                        self.assertIn("25%", text)
                        self.assertIn("12m", text)
                        self.assertIn(code, text)
                        self.assertIn("run Codex", text)
            self.fleet("live", _live(30))
            for width in (60, 100):
                self.assertNotIn("old ·", self.text(self.vm(), width, False))
                self.assertNotIn("run Codex", self.text(self.vm(), width, True))

    def test_without_a_value_the_row_names_the_refusal(self):
        for reason, code in (("http-401", "401"), ("http-403", "403")):
            for name in os.listdir(os.path.join(os.environ["CODEX_HOME"], "sessions", "2026", "11", "30")):
                os.unlink(os.path.join(os.environ["CODEX_HOME"], "sessions", "2026", "11", "30", name))
            self.fleet(reason)
            for width in (60, 80):
                for expanded in (False, True):
                    with self.subTest(reason=reason, width=width, expanded=expanded):
                        text = self.text(self.vm(), width, expanded)
                        self.assertIn(code, text)
                        self.assertIn("run Codex", text)
                        self.assertNotIn("%", text)

    def test_folded_row_keeps_claude_value_the_code_and_the_action(self):
        """3rd review 🔴3: a window that exactly fits its room is drawn (60 and 80 columns)."""
        now = time.time()
        claude = {"freshness": "fresh", "observed_at": now - 30, "payload": {
            "rl_5h": 12, "rl_7d": 66, "rs_5h": now + 7200 - 30, "rs_7d": now + 432000}}
        one = {"freshness": "fresh", "observed_at": now - 30, "payload": {
            "rl_5h": 12, "rl_7d": None, "rs_5h": now + 4170, "rs_7d": None}}   # `5h 12%(↻ 1h 9m)`: 23 columns
        for name in os.listdir(os.path.join(os.environ["CODEX_HOME"], "sessions", "2026", "11", "30")):
            os.unlink(os.path.join(os.environ["CODEX_HOME"], "sessions", "2026", "11", "30", name))
        self.fleet("http-401")
        for width, snapshot, wanted in ((80, claude, ("5h 12%", "7d 66%")), (60, one, ("5h 12%",))):
            with self.subTest(width=width):
                text = self.text(self.vm(claude=snapshot), width, False)
                for piece in wanted + ("401", "run Codex"):
                    self.assertIn(piece, text)


if __name__ == "__main__":
    unittest.main()
