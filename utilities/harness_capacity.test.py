#!/usr/bin/env python3
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import types
import unittest
from unittest import mock


MODULE = Path(__file__).with_name("harness-capacity.py")
SPEC = importlib.util.spec_from_file_location("harness_capacity_under_test", MODULE)
C = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(C)
sys.path.insert(0, str(MODULE.parent))
import dispatch_capacity_evidence  # noqa: E402


_STATE_TMP = None
_STATE_OLD = None


def setUpModule():
    # Every networked probe writes through to Fleet's shared usage cache; keep
    # test fixtures (fake wham payloads) out of the live ~/.local/state store.
    global _STATE_TMP, _STATE_OLD
    _STATE_TMP = tempfile.TemporaryDirectory()
    _STATE_OLD = os.environ.get("FLEET_USAGE_STATE_DIR")
    os.environ["FLEET_USAGE_STATE_DIR"] = _STATE_TMP.name


def tearDownModule():
    if _STATE_OLD is None:
        os.environ.pop("FLEET_USAGE_STATE_DIR", None)
    else:
        os.environ["FLEET_USAGE_STATE_DIR"] = _STATE_OLD
    _STATE_TMP.cleanup()


class ResetAwareCapacityTests(unittest.TestCase):
    now = 1_800_000_000.0
    hour = 3600
    week = 168 * hour

    def test_used_and_time_both_determine_the_window_score(self):
        cases = (
            (76, 3 * self.hour, self.week, 165 * 24 / (165 * 24 + 3 * 76) * 100),
            (76, 144 * self.hour, self.week, 5.0),
            (50, self.hour, self.week, 167 / 168 * 100),
            (50, 144 * self.hour, self.week, 100 / 7),
            (90, 600, 5 * self.hour, 290 / 380 * 100),
            (80, 120 * self.hour, self.week, 100 / 11),
            (0, 1, self.week, 100),
            (100, 1, self.week, 0),
        )
        for used, remaining, duration, expected in cases:
            with self.subTest(used=used, remaining=remaining, duration=duration):
                score = C._headroom([(used, self.now + remaining, duration)], self.now)
                self.assertAlmostEqual(score, expected)
                self.assertAlmostEqual(C.raw_headroom({"codex": score}, "codex"), 100 - used)

    def test_weekly_window_uses_at_least_ten_percent_elapsed(self):
        for elapsed in (5 * 60, self.hour, self.week // 10):
            with self.subTest(elapsed=elapsed):
                score = C._headroom([(1, self.now + self.week - elapsed, self.week)], self.now)
                self.assertAlmostEqual(score, 100 * 99 / (99 + 9))
                self.assertEqual(C.raw_headroom({"claude": score}, "claude"), 99)

    def test_five_hour_window_uses_at_least_ten_percent_elapsed(self):
        duration = 5 * self.hour
        score = C._headroom([(2, self.now + duration - 60, duration)], self.now)
        self.assertAlmostEqual(score, 100 * 98 / (98 + 18))
        self.assertEqual(C.raw_headroom({"codex": score}, "codex"), 98)

    def test_balanced_select_chooses_recently_reset_claude(self):
        scores = {
            "claude": C._headroom([(1, self.now + self.week - 5 * 60, self.week)], self.now),
            "codex": C._headroom([(50, self.now + 3 * 24 * self.hour, self.week)], self.now),
            "opencode": 0,
        }
        policy = {"primary": ["claude", "codex"], "relief": [], "last_resort": ["opencode"]}
        with mock.patch.dict(os.environ, {"HARNESS_CAPACITY_BIAS": ""}):
            chosen, band, _, _ = C.select(
                policy, dict.fromkeys(C.HARNESSES, "ok"), {"claude": 20, "codex": 10, "opencode": 0},
                C.HARNESSES, scores, strategy="balanced", usage_gate_used_percent=85,
                headroom_exponent=2, harness_weights={"claude": 0.95, "codex": 0.425, "opencode": 0.2},
            )
        self.assertEqual((chosen, band), ("claude", "primary"))

    def test_unknown_or_unusable_clock_preserves_raw_headroom(self):
        for reset, duration in (
            (None, self.week),
            (self.now + self.hour, None),
            (self.now + self.hour, 0),
            (self.now + self.hour, float("inf")),
            (self.now + self.week, self.week),
            (self.now + self.week + 1, self.week),
        ):
            with self.subTest(reset=reset, duration=duration):
                self.assertEqual(C._headroom([(76, reset, duration)], self.now), 24)

    def test_tightest_window_wins_and_expired_rows_cannot_weigh_it_down(self):
        almost_reset = (76, self.now + 3 * self.hour, self.week)
        unknown_reset = (55, None, self.week)
        expired = (100, self.now, self.week)
        score = C._headroom([almost_reset, unknown_reset, expired], self.now)
        self.assertEqual(score, 45)
        self.assertEqual(C.raw_headroom({"codex": score}, "codex"), 24)
        self.assertIsNone(C._headroom([expired], self.now))

    def test_gate_and_scarcity_fallback_use_actual_quota(self):
        # ②: the gate reads the time-adjusted score -- a window resetting in
        # minutes lifts proportionally instead of gating until the instant.
        late = C._headroom([(90, self.now + 600, 5 * self.hour)], self.now)
        early = C._headroom([(88, self.now + 6 * 24 * self.hour, self.week)], self.now)
        policy = {"primary": ["codex", "claude"], "relief": [], "last_resort": []}
        states = {"codex": "ok", "claude": "ok"}
        options = {"strategy": "balanced", "usage_gate_used_percent": 85}
        self.assertGreater(late, 15)
        self.assertEqual(C.raw_headroom({"codex": late}, "codex"), 10)
        self.assertFalse(C.is_gated({"codex": late}, "codex", usage_gate_used_percent=85))
        self.assertTrue(C.is_gated({"codex": early}, "codex", usage_gate_used_percent=85))
        for claude in (60,):
            # A healthy peer wins over a genuinely gated candidate.
            with self.subTest(claude_score=claude):
                scores = {"codex": early, "claude": claude}
                chosen, _, _, _ = C.select(policy, states, {}, C.HARNESSES, scores, **options)
                self.assertEqual(chosen, "claude")

    def test_consumption_pace_does_not_move_relief_threshold(self):
        score = C._headroom([(80, self.now + 5 * 24 * self.hour, self.week)], self.now)
        policy = {"primary": ["codex"], "relief": ["claude"], "last_resort": [],
                  "promote_relief_below": 15}
        chosen, band, _, promoted = C.select(
            policy, {"codex": "ok", "claude": "ok"}, {}, C.HARNESSES,
            {"codex": score, "claude": 90}, strategy="balanced", usage_gate_used_percent=85)
        self.assertLess(score, 15)
        self.assertEqual((chosen, band, promoted), ("codex", "primary", False))


class OwnerPreferenceTests(unittest.TestCase):
    def choose(self, *, states=None, scores=None, policy=None, ordered=True):
        names = ["claude", "opencode", "codex"]
        return C.select(
            policy or {"primary": names, "relief": [], "last_resort": [],
                       "promote_relief_below": 0},
            states or {h: "ok" for h in names},
            {"claude": 20, "opencode": 9, "codex": 0}, names,
            scores or {h: 80 for h in names}, strategy="balanced",
            harness_weights={"claude": .5, "opencode": .3},
            preference_order=names if ordered else None)[0]

    def test_owner_order_and_hard_limit_fallback_ignore_worker_share_deficit(self):
        with mock.patch.dict(os.environ, {"HARNESS_CAPACITY_BIAS": ""}):
            self.assertEqual(self.choose(), "claude")
            self.assertEqual(self.choose(states={"claude": "limited", "opencode": "ok", "codex": "ok"}), "opencode")
            self.assertEqual(self.choose(states={"claude": "limited", "opencode": "limited", "codex": "ok"}), "codex")
            self.assertEqual(self.choose(ordered=False), "codex")

    def test_usage_gate_all_gated_recovery_and_unknown_keep_existing_meaning(self):
        with mock.patch.dict(os.environ, {"HARNESS_CAPACITY_BIAS": ""}):
            self.assertEqual(self.choose(scores={"claude": 5, "opencode": 80, "codex": 90}), "opencode")
            self.assertEqual(self.choose(scores={"claude": 5, "opencode": 6, "codex": 9}), "codex")
            self.assertEqual(self.choose(states={"claude": "limited", "opencode": "unknown", "codex": "ok"},
                                         scores={"claude": 0, "opencode": None, "codex": 90}), "opencode")

    def test_quality_band_and_explicit_bias_keep_precedence(self):
        with mock.patch.dict(os.environ, {"HARNESS_CAPACITY_BIAS": ""}):
            self.assertEqual(self.choose(states={"claude": "limited", "opencode": "ok", "codex": "ok"},
                policy={"primary": ["claude", "codex"], "relief": [],
                        "last_resort": ["opencode"], "promote_relief_below": 0}), "codex")
        with mock.patch.dict(os.environ, {"HARNESS_CAPACITY_BIAS": "codex"}):
            self.assertEqual(self.choose(), "codex")


class SharedCacheFallbackTests(unittest.TestCase):
    """2026-09-16: a codex backend 503 at compose time made the gauge `unknown`
    although Fleet had a true reading minutes earlier. The live probe now
    writes through to the shared cache and placement reads it back."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"FLEET_USAGE_STATE_DIR": self.tmp.name,
                                                "HARNESS_CAPACITY_SCORES": ""})
        self.env.start()
        C._LAST_PROBE_REASON.clear()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def _cache(self):
        return C._usage_cache()

    def test_live_probe_writes_through_and_reports_live(self):
        payload = {"rate_limit": {"primary_window": {"used_percent": 76.0},
                                  "secondary_window": {"used_percent": 40.0}}}
        with tempfile.TemporaryDirectory() as home:
            (Path(home) / "auth.json").write_text(
                json.dumps({"tokens": {"access_token": "t", "account_id": "a"}}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"CODEX_HOME": home}), \
                    mock.patch.object(C.urllib.request, "urlopen",
                                      return_value=io.BytesIO(json.dumps(payload).encode("utf-8"))):
                score, source = C._codex_probe(now=1000.0, stale_after=3600)
        self.assertEqual((score, source), (24.0, "live"))
        snapshot = self._cache().read("codex")      # written at wall-clock time
        self.assertEqual(snapshot["freshness"], "fresh")
        self.assertEqual(snapshot["payload"]["windows"][0][1], 76)

    def test_codex_live_timing_is_written_through_and_reused_offline(self):
        now = time.time()
        endpoint = {"rate_limit": {
            "primary_window": {"used_percent": 76, "window_minutes": 10080,
                               "reset_at": now + 10800},
            "secondary_window": {"used_percent": 0, "limit_window_seconds": 18000,
                                 "resets_at": now + 3600},
        }}
        with tempfile.TemporaryDirectory() as home:
            (Path(home) / "auth.json").write_text(
                json.dumps({"tokens": {"access_token": "t", "account_id": "a"}}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"CODEX_HOME": home,
                                             "HARNESS_CAPACITY_SCORES": "claude:93,opencode:0",
                                             "AGENT_DISPATCH_JOBS": ""}), \
                    mock.patch.object(C.urllib.request, "urlopen",
                                      return_value=io.BytesIO(json.dumps(endpoint).encode("utf-8"))) as urlopen:
                report = C.capacity_report(now=now)
                urlopen.assert_called_once()
        payload = self._cache().read("codex")["payload"]
        self.assertEqual(payload["windows"][0], ["7d", 76, now + 10800])
        self.assertEqual(payload["window_durations_seconds"], [604800, 18000])
        score = report["scores"]["codex"]
        self.assertAlmostEqual(score, 165 * 24 / (165 * 24 + 3 * 76) * 100)
        self.assertEqual(report["sources"]["codex"], "live")
        decoded = json.loads(json.dumps(report))
        self.assertEqual(set(decoded), {"scores", "sources", "freshness"})
        self.assertEqual(decoded["scores"], {"claude": 93, "codex": float(score), "opencode": 0})
        self.assertEqual(decoded["freshness"]["codex"], {"raw_headroom": 24})
        with mock.patch.object(C, "_codex_api_score", return_value=None):
            cached, source = C._codex_probe(now + 1, 3600)
        self.assertGreater(cached, score)
        self.assertEqual(C.raw_headroom({"codex": cached}, "codex"), 24)
        self.assertTrue(source.startswith("cache:"))

    def test_codex_five_hour_window_uses_explicit_timing_in_live_and_cached_scores(self):
        now = time.time()
        endpoint = {"rate_limit": {"primary_window": {
            "used_percent": 90, "limit_window_seconds": 18000, "reset_at": now + 600,
        }}}
        with tempfile.TemporaryDirectory() as home:
            (Path(home) / "auth.json").write_text(
                json.dumps({"tokens": {"access_token": "t", "account_id": "a"}}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"CODEX_HOME": home}), \
                    mock.patch.object(C.urllib.request, "urlopen",
                                      return_value=io.BytesIO(json.dumps(endpoint).encode("utf-8"))):
                with mock.patch.object(C.time, "time", return_value=now):
                    live = C._codex_api_score(now)
        cached, _ = C._cached_score("codex", now, 3600)
        self.assertAlmostEqual(live, 290 / 380 * 100)
        self.assertEqual(cached, live)
        self.assertEqual(C.raw_headroom({"codex": cached}, "codex"), 10)

    def test_codex_legacy_label_does_not_prove_window_length(self):
        now = 1_000_000.0
        self._cache().record("codex", {"windows": [["7d", 76, now + 10800]]}, now=now - 1)
        self.assertEqual(C._cached_score("codex", now, 3600), (24.0, "cache:1s"))

    def test_cached_reading_past_the_cutoff_is_used_until_its_windows_reset(self):
        # ①: past stale_after the last-good reading still answers, marked
        # stale, while every window's reset is ahead; a reset that passed
        # (or none recorded) ends the extension.
        cache = self._cache()
        cache.record("codex", {"windows": [["5h", 90, 20000], ["7d", 50, 50000]]}, now=1000.0)
        score, source = C._cached_score("codex", 8200.0, 3600)
        self.assertEqual(score, 10.0)
        self.assertEqual(source, "cache-stale:7200s")
        cache.record("codex", {"windows": [["5h", 90, 7000]]}, now=1000.0)
        self.assertEqual(C._cached_score("codex", 8200.0, 3600), (None, None))
        cache.record("codex", {"windows": [["7d", 50, None]]}, now=1000.0)
        self.assertEqual(C._cached_score("codex", 8200.0, 3600), (None, None))

    def test_probe_failure_reuses_cached_reading_with_age_and_reason(self):
        cache = self._cache()
        cache.record("codex", {"rl_5h": None, "rl_7d": 100, "windows": [["7d", 100, None]]}, now=700.0)
        with mock.patch.object(C, "_codex_api_score", return_value=None), \
                mock.patch.object(C, "_codex_score", side_effect=AssertionError("cache precedes rollouts")):
            C._LAST_PROBE_REASON["codex"] = "http-503"
            score, source = C._codex_probe(now=1000.0, stale_after=3600)
        self.assertEqual(score, 0.0)
        self.assertEqual(source, "cache:300s;live=http-503")

    def _probe(self, reason, now):
        with mock.patch.object(C, "_codex_api_score", return_value=None):
            C._LAST_PROBE_REASON["codex"] = reason
            return C._codex_probe(now=now, stale_after=3600)

    def test_a_refusal_is_noted_beside_the_value_and_the_verdict_is_main_s(self):
        for reason, why in (("http-401", "authentication-rejected"),
                            ("http-403", "authentication-forbidden")):
            with self.subTest(reason=reason):
                cache = self._cache()
                cache.record("codex", {"windows": [["5h", 100, 5000.0]]}, now=700.0)
                self.assertEqual(self._probe(reason, 1000.0), (0.0, f"cache:300s;live={reason}"))
                seen = cache.read("codex", now=1001.0, stale_max=3600)
                self.assertEqual(seen["payload"], {"windows": [["5h", 100, 5000.0]]})
                self.assertEqual(seen["observed_at"], 700.0)
                self.assertIsNone(seen["error_observation"])
                self.assertEqual(seen["login_rejected"], {"reason": why, "observed_at": 1000.0})
                self.assertEqual(C.gauge_limit_epoch("codex", now=1001.0), 5000.0)
                cache.record("codex", {"windows": [["5h", 20, 5000.0]]}, now=1002.0)   # a good read drops it
                self.assertIsNone(cache.read("codex", now=1003.0, stale_max=3600)["login_rejected"])

    def test_a_refusal_that_arrives_late_leaves_the_newer_value(self):
        """3rd review 🔴1: the other side saved 25% while the old request waited; 401 (dispatch)
        and 403 (Fleet) then arrive. The value stays and the next timeout reads it (main's answer)."""
        C._fleet_collectors()
        from fleet.collectors import codex as fleet_codex
        for reason in ("http-401", "http-403"):
            with self.subTest(reason=reason):
                cache = self._cache()
                cache.record("codex", {"windows": [["5h", 25, 5000.0]]}, now=999.0)
                if reason == "http-401":
                    self.assertEqual(self._probe(reason, 1000.0), (75.0, "cache:1s;live=http-401"))
                else:
                    with mock.patch.object(fleet_codex, "_api_usage_detail", return_value=(None, reason)), \
                            mock.patch.object(cache.time, "time", return_value=1000.0):
                        fleet_codex._ACCT.update(ts=0.0, data=None)
                        with mock.patch.object(fleet_codex, "_home", return_value="/nonexistent-codex-home"):
                            cache._worker("codex")
                self.assertEqual(cache.read("codex", now=1000.0, stale_max=3600)["payload"]["windows"][0][1], 25)
                self.assertEqual(self._probe("timeout", 1000.0), (75.0, "cache:1s;live=timeout"))

    def test_an_older_session_sample_does_not_beat_the_newer_full_window_after_a_refusal(self):
        """3rd review 🔴2: 20% sample 10 min ago, 100% read 15 s ago, reset in 2 h; 401, then two
        timeouts: both reads are `0.0 / active-limit`, as on main."""
        now = 1_800_000_000.0
        cache = self._cache()
        cache.record("codex", {"windows": [["5h", 100, now + 7200]],
                               "window_durations_seconds": [18000]}, now=now - 15)
        with tempfile.TemporaryDirectory() as home:
            folder = Path(home) / "sessions"
            folder.mkdir()
            (folder / "rollout.jsonl").write_text(json.dumps({"payload": {"rate_limits": {"primary": {
                "used_percent": 20, "window_minutes": 300, "resets_at": now + 7200}}}}), encoding="utf-8")
            os.utime(folder / "rollout.jsonl", (now - 600, now - 600))
            with mock.patch.dict(os.environ, {"CODEX_HOME": home, "HARNESS_CAPACITY_SCORES": "claude:90,opencode:90",
                                              "AGENT_DISPATCH_JOBS": str(Path(home) / "jobs.log")}):
                self._probe("http-401", now)
                for later in (61, 62):
                    with mock.patch.object(C, "_codex_api_score", return_value=None):
                        C._LAST_PROBE_REASON["codex"] = "timeout"
                        report = C.capacity_report(now=now + later)
                    self.assertEqual((report["scores"]["codex"], report["sources"]["codex"]), (0.0, "active-limit"))

    def test_a_transient_failure_is_not_noted_as_a_refusal(self):
        for reason in ("http-500", "http-503", "timeout", "network:URLError"):
            with self.subTest(reason=reason):
                self._cache().record("codex", {"windows": [["7d", 40, None]]}, now=700.0)
                self.assertEqual(self._probe(reason, 1000.0), (60.0, f"cache:300s;live={reason}"))
                self.assertIsNone(self._cache().read("codex", now=1000.0, stale_max=3600)["login_rejected"])

    def test_gate_release_is_the_last_reset_of_the_windows_at_the_gate(self):
        cache = self._cache()
        cache.record("codex", {"windows": [["5h", 40, 2000.0], ["7d", 90, 5000.0]]}, now=900.0)
        self.assertEqual(C.gate_release_epoch("codex", "live", usage_gate_used_percent=85, now=1000.0), 5000.0)
        self.assertEqual(C.gate_release_epoch("codex", "cache:100s;live=http-503",
                                              usage_gate_used_percent=30, now=1000.0), 5000.0)
        # A score not read from the cache, or a window at the gate without a future reset: unknown.
        self.assertIsNone(C.gate_release_epoch("codex", "rollout;live=timeout", usage_gate_used_percent=85, now=1000.0))
        self.assertIsNone(C.gate_release_epoch("codex", "manual", usage_gate_used_percent=85, now=1000.0))
        self.assertIsNone(C.gate_release_epoch("codex", "live", usage_gate_used_percent=85, now=6000.0))
        cache.record("codex", {"windows": [["7d", 90, None]]}, now=900.0)
        self.assertIsNone(C.gate_release_epoch("codex", "live", usage_gate_used_percent=85, now=1000.0))
        cache.record("opencode", {"rl_windows": [["wk", 88, 7000.0]]}, now=900.0)
        self.assertEqual(C.gate_release_epoch("opencode", "live", usage_gate_used_percent=85, now=1000.0), 7000.0)
        self.assertIsNone(C.gate_release_epoch("opencode", "live", usage_gate_used_percent=95, now=1000.0))
        # R2: a cache-stale grade keeps the exact release time of the same
        # cached rows instead of losing it to the 7-day cap.
        cache.record("codex", {"windows": [["5h", 95, 20000.0], ["7d", 50, 50000.0]]}, now=1000.0)
        score, source = C._cached_score("codex", 8200.0, 3600)
        self.assertEqual(source, "cache-stale:7200s")
        self.assertTrue(C.is_gated({"codex": score}, "codex", usage_gate_used_percent=85))
        self.assertEqual(C.gate_release_epoch("codex", source, usage_gate_used_percent=85, now=8200.0), 20000.0)
        cache.record("codex", {"windows": [["5h", 95, 7000.0]]}, now=1000.0)
        self.assertIsNone(C.gate_release_epoch("codex", "cache-stale:7200s",
                                               usage_gate_used_percent=85, now=8200.0))

    def test_window_release_epoch_reads_both_harness_windows_at_any_gate(self):
        cache = self._cache()
        cache.record("codex", {"windows": [["5h", 100, 2000.0], ["7d", 90, 9000.0]]}, now=900.0)
        self.assertEqual(C.window_release_epoch("codex", usage_gate_used_percent=100, now=1000.0), 2000.0)
        self.assertEqual(C.window_release_epoch("codex", usage_gate_used_percent=90, now=1000.0), 9000.0)
        # A past reset at the gate and a cache older than the staleness bound are unknown.
        self.assertIsNone(C.window_release_epoch("codex", usage_gate_used_percent=100, now=2500.0))
        self.assertIsNone(C.window_release_epoch("codex", usage_gate_used_percent=100, now=5000.0))
        cache.record("opencode", {"rl_windows": [["wk", 100, 8000.0]]}, now=900.0)
        self.assertEqual(C.window_release_epoch("opencode", usage_gate_used_percent=100, now=1000.0), 8000.0)

    def test_an_expired_full_window_cannot_mask_another_current_full_window(self):
        self._cache().record("codex", {
            "windows": [["5h", 100, 999.0], ["7d", 100, 7000.0]],
            "window_durations_seconds": [18000, 604800],
        }, now=990.0)
        self.assertEqual(C.gauge_limit_epoch("codex", now=1000.0), 7000.0)

    def test_gauge_limit_epoch_skips_manual_claude_and_unknown_answers(self):
        cache = self._cache()
        with mock.patch.dict(os.environ, {"HARNESS_CAPACITY_SCORES": ""}):
            cache.record("codex", {"windows": [["7d", 100, 9000.0]]}, now=900.0)
            self.assertEqual(C.gauge_limit_epoch("codex", now=1000.0), 9000.0)
            cache.record("codex", {"windows": [["7d", 99, 9000.0]]}, now=900.0)
            self.assertIsNone(C.gauge_limit_epoch("codex", now=1000.0))
            cache.record("codex", {"windows": [["7d", 100, 9000.0]]}, now=900.0)
            cache.record("claude", {"windows": [["7d", 100, 9000.0]]}, now=900.0)
            self.assertIsNone(C.gauge_limit_epoch("claude", now=1000.0))
        with mock.patch.dict(os.environ, {"HARNESS_CAPACITY_SCORES": "codex:0"}):
            self.assertIsNone(C.gauge_limit_epoch("codex", now=1000.0))

    def test_stale_cache_is_not_reused_beyond_stale_after(self):
        cache = self._cache()
        cache.record("codex", {"windows": [["7d", 10, None]]}, now=0.0)
        with mock.patch.object(C, "_codex_api_score", return_value=None), \
                mock.patch.object(C, "_codex_score", return_value=None):
            C._LAST_PROBE_REASON["codex"] = "timeout"
            score, source = C._codex_probe(now=5000.0, stale_after=3600)
        self.assertIsNone(score)
        self.assertEqual(source, "unknown:timeout")

    def test_codex_credit_matrix_lifts_only_hard_hold(self):
        cases = [({"has_credits": True}, None, True),
                 ({"has_credits": True, "balance": "0"}, False, True),
                 ({"has_credits": False, "unlimited": True}, None, True),
                 ({"has_credits": False, "unlimited": False}, None, False),
                 (None, None, False), ([], None, False),
                 ({"has_credits": "true", "unlimited": 1}, None, False),
                 ({"balance": "56446.1701575000"}, None, False),
                 ({"has_credits": True}, True, False),
                 ({"unlimited": True}, "false", False),
                 ({"has_credits": True}, 0, False)]
        cache = self._cache()
        for credits, spend, usable in cases:
            with self.subTest(credits=credits, spend=spend):
                cache.record("codex", {"windows": [["5h", 100, 2000], ["7d", 100, 9000]],
                                       "credits": credits, "spend_control_reached": spend}, now=900)
                self.assertEqual(C.gauge_limit_epoch("codex", now=1000), None if usable else 9000)
                score, source = C._cached_score("codex", 1000, 3600)
                self.assertEqual(score, 0.0)
                self.assertTrue(C.is_gated({"codex": score}, "codex", usage_gate_used_percent=85))
                self.assertEqual(C.gate_release_epoch("codex", source, now=1000,
                                                       usage_gate_used_percent=85), 9000)
                self.assertEqual(C.rank_band(["codex"], {"codex": "ok"}, {}, ["codex"],
                                             {"codex": score}, strategy="capacity-aware"), [])

    def test_credit_judgment_reads_one_fresh_snapshot(self):
        cache = self._cache()
        # A concurrent later refresh must not supply credits for older windows.
        first = {"payload": {"windows": [["7d", 100, 9000]]}}
        later = {"payload": {"credits": {"has_credits": True}}}
        with mock.patch.object(cache, "read", side_effect=[first, later]) as read:
            self.assertEqual(C.gauge_limit_epoch("codex", now=1000, stale_after=123), 9000)
        read.assert_called_once_with("codex", now=1000, stale_max=123)

    def test_credit_metadata_does_not_change_other_gauges_or_unknown_windows(self):
        cache = self._cache()
        metadata = {"credits": {"has_credits": True}}
        cache.record("opencode", {"rl_windows": [["wk", 100, 9000]], **metadata}, now=900)
        cache.record("claude", {"windows": [["7d", 100, 9000]], **metadata}, now=900)
        self.assertEqual(C.gauge_limit_epoch("opencode", now=1000), 9000)
        self.assertIsNone(C.gauge_limit_epoch("claude", now=1000))
        for rows in ([["7d", 99, 9000]], [["7d", 100, 999]],
                     [["7d", 100, None]], [["5h", 100, 9000], ["7d", 100, None]]):
            for credit in ({}, metadata):
                with self.subTest(rows=rows, credit=credit):
                    cache.record("codex", {"windows": rows, **credit}, now=900)
                    self.assertIsNone(C.gauge_limit_epoch("codex", now=1000))
        cache.record("codex", {"windows": [["7d", 100, 9000]], **metadata}, now=900)
        self.assertIsNone(C.gauge_limit_epoch("codex", now=5000))

    def test_manual_zero_and_positive_scores_skip_credit_and_window_reads(self):
        for score in (0, 42):
            with self.subTest(score=score), mock.patch.dict(os.environ, {
                    "HARNESS_CAPACITY_SCORES": f"codex:{score},claude:80,opencode:70",
                    "AGENT_DISPATCH_JOBS": ""}), \
                    mock.patch.object(C, "_usage_cache", side_effect=AssertionError("manual is offline")):
                self.assertIsNone(C.gauge_limit_epoch("codex", now=1000))
                self.assertEqual(C.capacity_report(now=1000)["scores"]["codex"], score)

    def test_capacity_report_names_manual_and_unknown_sources(self):
        with mock.patch.dict(os.environ, {"HARNESS_CAPACITY_SCORES": "codex:12",
                                         "AGENT_DISPATCH_JOBS": ""}), \
                mock.patch.object(C, "_opencode_api_score", return_value=None), \
                mock.patch.object(C, "_claude_capacity_reading", return_value=(None, None)):
            report = C.capacity_report(now=0.0)
            self.assertEqual(C.capacity_scores(now=0.0)["codex"], 12.0)
        self.assertEqual(report["sources"]["codex"], "manual")
        self.assertTrue(report["sources"]["opencode"].startswith("unknown:"))
        self.assertEqual(report["sources"]["claude"], "unknown:no-fresh-taps")

    def test_the_two_networked_gauges_are_read_side_by_side(self):
        # Each is its own HTTP call; one start waits for the slower, not for both. Neither can return
        # until the other has begun, so a sequential read would stop here for the whole wait.
        import threading
        begun = {"codex": threading.Event(), "opencode": threading.Event()}
        other = {"codex": "opencode", "opencode": "codex"}

        def probe(name, score):
            def read(_now):
                begun[name].set()
                if not begun[other[name]].wait(5):
                    raise AssertionError("the other gauge was not started while this one was read")
                return score
            return read

        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": "", "HARNESS_CAPACITY_SCORES": ""}), \
                mock.patch.object(C, "_codex_api_score", probe("codex", 60.0)), \
                mock.patch.object(C, "_opencode_api_score", probe("opencode", 40.0)), \
                mock.patch.object(C, "_claude_capacity_reading", return_value=(None, None)):
            report = C.capacity_report(now=0.0)
        self.assertEqual((report["scores"]["codex"], report["scores"]["opencode"]), (60.0, 40.0))
        self.assertEqual((report["sources"]["codex"], report["sources"]["opencode"]), ("live", "live"))
        self.assertEqual(list(report["scores"]), ["codex", "claude", "opencode"])     # the same order as before

    def test_a_probe_that_raises_raises_out_of_the_report_as_it_did_in_turn(self):
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": "", "HARNESS_CAPACITY_SCORES": ""}), \
                mock.patch.object(C, "_codex_api_score", side_effect=RuntimeError("boom")), \
                mock.patch.object(C, "_opencode_api_score", return_value=10.0), \
                mock.patch.object(C, "_claude_capacity_reading", return_value=(None, None)):
            with self.assertRaises(RuntimeError):
                C.capacity_report(now=0.0)

    def test_a_skipped_gauge_is_not_read_and_says_why_but_the_cache_writing_gauges_are_always_read(self):
        # A harness the caller has ruled out is never selected on its headroom: the read-only gauge (claude) is
        # not read and the receipt shows `skipped:<why>`. The two gauges whose read refreshes the shared usage
        # cache (codex, opencode) are read whatever is asked, because the next start's limit judgment reads it.
        asked = []
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": "", "HARNESS_CAPACITY_SCORES": ""}), \
                mock.patch.object(C, "_codex_api_score", side_effect=lambda _now: asked.append("codex") or 60.0), \
                mock.patch.object(C, "_opencode_api_score", side_effect=lambda _now: asked.append("opencode") or 40.0), \
                mock.patch.object(C, "_claude_capacity_reading", side_effect=lambda *a: asked.append("claude") or (70.0, None)), \
                mock.patch.object(C, "_claude_cache_score", return_value=(None, None)):
            self.assertEqual(C.CACHE_WRITING_GAUGES, {"codex", "opencode"})
            report = C.capacity_report(now=0.0, skip={"claude": "limited"})
            self.assertEqual(sorted(asked), ["codex", "opencode"])
            self.assertEqual((report["scores"]["claude"], report["sources"]["claude"]), (None, "skipped:limited"))
            self.assertEqual((report["scores"]["codex"], report["sources"]["codex"]), (60.0, "live"))
            asked.clear()
            report = C.capacity_report(now=0.0, skip={"claude": "not-needed", "codex": "not-needed", "opencode": "limited"})
            self.assertEqual(sorted(asked), ["codex", "opencode"])
            self.assertEqual((report["sources"]["codex"], report["sources"]["opencode"]), ("live", "live"))
            self.assertEqual(report["sources"]["claude"], "skipped:not-needed")

    def test_a_manual_score_stands_over_a_skip_and_a_report_without_skip_is_unchanged(self):
        with mock.patch.dict(os.environ, {"HARNESS_CAPACITY_SCORES": "opencode:33", "AGENT_DISPATCH_JOBS": ""}), \
                mock.patch.object(C, "_codex_api_score", return_value=55.0), \
                mock.patch.object(C, "_claude_capacity_reading", return_value=(None, None)), \
                mock.patch.object(C, "_claude_cache_score", return_value=(None, None)):
            skipped = C.capacity_report(now=0.0, skip={"opencode": "limited"})
            plain = C.capacity_report(now=0.0)
        self.assertEqual((skipped["scores"]["opencode"], skipped["sources"]["opencode"]), (33.0, "manual"))
        self.assertEqual(skipped, plain)
        with mock.patch.dict(os.environ, {"HARNESS_CAPACITY_SCORES": "claude:33", "AGENT_DISPATCH_JOBS": ""}), \
                mock.patch.object(C, "_codex_api_score", return_value=55.0), \
                mock.patch.object(C, "_opencode_api_score", return_value=44.0):
            skipped = C.capacity_report(now=0.0, skip={"claude": "limited"})
        self.assertEqual((skipped["scores"]["claude"], skipped["sources"]["claude"]), (33.0, "manual"))

    def test_the_skipped_harness_could_not_have_changed_the_choice(self):
        # Why the skip is safe: `select` ranks only harnesses whose usage state is not limited, so the
        # headroom of a limited one (any number, or none) gives the same choice and the same ranks.
        names = ["claude", "codex", "opencode"]
        policy = {"primary": names, "relief": [], "last_resort": [], "promote_relief_below": 0}
        states = {"claude": "ok", "codex": "ok", "opencode": "limited(2026-12-01)"}
        for strategy in ("balanced", "capacity-aware"):
            outcomes = set()
            for opencode in (None, 0.0, 5.0, 100.0):
                scores = {"claude": 70.0, "codex": 55.0, "opencode": opencode}
                choice, band, ranks, promoted = C.select(policy, states, {"claude": 3, "codex": 1, "opencode": 0}, names,
                                                         scores, strategy=strategy, preferred="claude", affinity_weight=0.65)
                outcomes.add((choice, band, json.dumps(ranks, sort_keys=True), promoted))
            self.assertEqual(len(outcomes), 1, (strategy, outcomes))

    def test_refresh_bumps_attempted_at_on_failure_without_losing_payload(self):
        cache = self._cache()
        cache.record("codex", {"windows": [["7d", 30, None]]}, now=100.0)
        with mock.patch.object(C, "_codex_api_score", return_value=None), \
                mock.patch.object(C, "_codex_score", return_value=None), \
                mock.patch.object(C, "_opencode_api_score", return_value=None), \
                mock.patch.object(C, "_claude_capacity_reading", return_value=(None, None)):
            report = C.refresh_gauges(now=200.0)
        self.assertEqual(report["scores"]["codex"], 70.0)      # cache reused
        snapshot = cache.read("codex", now=200.0)
        self.assertEqual(snapshot["attempted_at"], 200.0)
        self.assertEqual(snapshot["observed_at"], 100.0)
        self.assertEqual(snapshot["payload"]["windows"][0][1], 30)


class CapacityPolicyTests(unittest.TestCase):
    def setUp(self):
        self.policy = {
            "primary": ["claude", "codex"],
            "relief": ["opencode"],
            "last_resort": [],
            "promote_relief_below": 35,
        }
        self.states = {name: "ok" for name in C.HARNESSES}
        self.counts = {name: 0 for name in C.HARNESSES}

    def test_capacity_reorders_only_primary_peers(self):
        chosen, band, _ranks, promoted = C.select(
            self.policy, self.states, self.counts, C.HARNESSES,
            {"claude": 30, "codex": 80, "opencode": 100},
        )
        self.assertEqual((chosen, band, promoted), ("codex", "primary", False))

    def test_relief_promotes_only_below_declared_threshold(self):
        chosen, band, _ranks, promoted = C.select(
            self.policy, self.states, self.counts, C.HARNESSES,
            {"claude": 20, "codex": 30, "opencode": 100},
        )
        self.assertEqual((chosen, band, promoted), ("opencode", "relief", True))

    def test_unknown_gauges_are_excluded_from_every_band(self):
        # Hardened after the 2026-08-10 incident: treating an absent/stale
        # gauge as a neutral 50 silently redirected owners onto a
        # user-exhausted harness. rank_band excludes unknown gauges from
        # eligibility entirely, so with every gauge unknown no band has a
        # candidate at all.
        chosen, band, _ranks, promoted = C.select(
            self.policy, self.states, self.counts, C.HARNESSES,
            {name: None for name in C.HARNESSES},
        )
        self.assertEqual((chosen, band, promoted), (None, None, False))

    def test_one_unknown_primary_gauge_still_blocks_relief_promotion(self):
        chosen, band, _ranks, promoted = C.select(
            self.policy, self.states, self.counts, C.HARNESSES,
            {"claude": 20, "codex": None, "opencode": None},
        )
        self.assertEqual((chosen, band, promoted), ("claude", "primary", False))

    def test_limit_marker_demotes_before_capacity(self):
        states = {**self.states, "claude": "limited(noon)", "codex": "limited(3pm)"}
        chosen, band, _ranks, promoted = C.select(
            self.policy, states, self.counts, C.HARNESSES,
            {"claude": 90, "codex": 90, "opencode": 90},
        )
        self.assertEqual((chosen, band), ("opencode", "relief"))

    def test_manual_bias_never_crosses_quality_band(self):
        with mock.patch.dict(os.environ, {"HARNESS_CAPACITY_BIAS": "opencode"}):
            chosen, band, _ranks, _promoted = C.select(
                self.policy, self.states, self.counts, C.HARNESSES,
                {name: 80 for name in C.HARNESSES},
            )
        self.assertEqual((chosen, band), ("claude", "primary"))

    def test_unknown_or_stale_gauge_is_excluded_from_eligibility(self):
        ranked = C.rank_band(
            list(C.HARNESSES), self.states, self.counts, C.HARNESSES,
            {"claude": 80, "codex": None, "opencode": 40},
        )
        self.assertNotIn("codex", ranked)
        self.assertEqual(set(ranked), {"claude", "opencode"})

    def test_ordering_score_is_neutral_for_unknown_and_never_a_gate(self):
        self.assertEqual(C.ordering_score({}, "opencode"), C.ORDERING_NEUTRAL_SCORE)
        self.assertEqual(C.ordering_score({}, "opencode"), 50.0)
        self.assertEqual(C.ordering_score({"opencode": 73}, "opencode"), 73.0)

    def test_balanced_gate_demotes_used_percent_at_or_above_ninety(self):
        ranked = C.rank_band(
            ["claude", "codex"], self.states, {"claude": 0, "codex": 1},
            ["claude", "codex"], {"claude": 5, "codex": 80},
            strategy="balanced", usage_gate_used_percent=90,
        )
        self.assertEqual(ranked, ["codex", "claude"])

    def test_balanced_bias_cannot_lift_a_gated_harness_over_an_ungated_one(self):
        # Asymmetric, non-round headroom and counts: a unit inversion (percent
        # vs. headroom) or a naive post-sort "move bias to front" override
        # would both happen to pass with tidy round numbers, so this uses
        # uneven values and an uneven count tiebreak (codex has far more
        # recent attempts yet must still rank first) to make either bug show.
        states = {**self.states, "claude": "ok", "codex": "ok"}
        counts = {"claude": 1, "codex": 9}
        scores = {"claude": 7.5, "codex": 63.2}  # claude 92.5% used (gated), codex 36.8% used (ungated)
        with mock.patch.dict(os.environ, {"HARNESS_CAPACITY_BIAS": "claude"}):
            biased = C.rank_band(
                ["claude", "codex"], states, counts, ["claude", "codex"], scores,
                strategy="balanced", usage_gate_used_percent=90,
            )
        unbiased = C.rank_band(
            ["claude", "codex"], states, counts, ["claude", "codex"], scores,
            strategy="balanced", usage_gate_used_percent=90,
        )
        self.assertEqual(biased, ["codex", "claude"])
        self.assertEqual(biased, unbiased)

    def test_balanced_bias_still_reorders_within_the_gated_class(self):
        # The fix must not neuter bias entirely: within a single gate class it
        # should still move the biased harness to the front, same as before.
        states = {**self.states, "claude": "ok", "codex": "ok"}
        counts = {"claude": 4, "codex": 1}
        scores = {"claude": 9.0, "codex": 4.5}  # both gated (>= 90% used)
        unbiased = C.rank_band(
            ["claude", "codex"], states, counts, ["claude", "codex"], scores,
            strategy="balanced", usage_gate_used_percent=90,
        )
        with mock.patch.dict(os.environ, {"HARNESS_CAPACITY_BIAS": "codex"}):
            biased = C.rank_band(
                ["claude", "codex"], states, counts, ["claude", "codex"], scores,
                strategy="balanced", usage_gate_used_percent=90,
            )
        self.assertEqual(unbiased, ["claude", "codex"])
        self.assertEqual(biased, ["codex", "claude"])

    def test_balanced_all_gated_uses_maximum_headroom(self):
        ranked = C.rank_band(
            ["claude", "codex", "opencode"], self.states,
            {"claude": 0, "codex": 0, "opencode": 0}, C.HARNESSES,
            {"claude": 9, "codex": 4, "opencode": 1}, strategy="balanced",
        )
        self.assertEqual(ranked, ["claude", "codex", "opencode"])

    def test_balanced_unknown_gauge_is_optimistic_pass(self):
        ranked = C.rank_band(
            ["claude", "codex"], self.states, {"claude": 3, "codex": 0},
            ["claude", "codex"], {"claude": 10, "codex": None},
            strategy="balanced",
        )
        self.assertEqual(ranked, ["codex", "claude"])

    def test_balanced_prefers_clearly_larger_headroom_at_equal_counts(self):
        # The reported symptom (2026-08-20): 58%-headroom claude beating
        # 99%-headroom codex because the general branch never consulted the
        # gauge value, only the 10%-cutoff gate class.
        ranked = C.rank_band(
            ["claude", "codex"], self.states, {"claude": 0, "codex": 0},
            ["claude", "codex"], {"claude": 58, "codex": 99},
            strategy="balanced",
        )
        self.assertEqual(ranked, ["codex", "claude"])

    def test_balanced_reduces_to_round_robin_when_headroom_is_equal(self):
        ranked_a = C.rank_band(
            ["claude", "codex"], self.states, {"claude": 3, "codex": 1},
            ["claude", "codex"], {"claude": 70, "codex": 70},
            strategy="balanced",
        )
        self.assertEqual(ranked_a, ["codex", "claude"])
        ranked_b = C.rank_band(
            ["claude", "codex"], self.states, {"claude": 1, "codex": 3},
            ["claude", "codex"], {"claude": 70, "codex": 70},
            strategy="balanced",
        )
        self.assertEqual(ranked_b, ["claude", "codex"])

    def test_balanced_recent_attempts_still_outweigh_a_modest_headroom_gap(self):
        # 2026-08-13 balanced-first policy must not be defeated by headroom
        # alone: codex already took 20 of the last 30 attempts, so claude is
        # still due even though codex has more fresh headroom.
        ranked = C.rank_band(
            ["claude", "codex"], self.states, {"claude": 10, "codex": 20},
            ["claude", "codex"], {"claude": 58, "codex": 99},
            strategy="balanced",
        )
        self.assertEqual(ranked, ["claude", "codex"])

    def test_balanced_headroom_weight_is_continuous_not_stepped(self):
        counts = {"claude": 0, "codex": 0}
        values = []
        for codex_score in (58, 58.5, 59, 70, 85, 99):
            deficit = C.allocation_deficit(
                {"claude": 58, "codex": codex_score}, counts, ["claude", "codex"],
            )
            values.append(deficit["codex"] - deficit["claude"])
        # Strictly increasing as codex's headroom rises relative to claude's
        # fixed 58 — a stepped/thresholded formula would show a flat run.
        for earlier, later in zip(values, values[1:]):
            self.assertLess(earlier, later)
        ranked = C.rank_band(
            ["claude", "codex"], self.states, counts,
            ["claude", "codex"], {"claude": 58, "codex": 99},
            strategy="balanced",
        )
        self.assertEqual(ranked, ["codex", "claude"])

    def test_balanced_unknown_gauge_takes_the_neutral_share(self):
        ranked = C.rank_band(
            ["claude", "codex"], self.states, {"claude": 0, "codex": 0},
            ["claude", "codex"], {"claude": 99, "codex": None},
            strategy="balanced",
        )
        self.assertEqual(set(ranked), {"claude", "codex"})
        self.assertEqual(ranked[0], "claude")

    def test_allocation_deficit_all_zero_headroom_falls_back_to_round_robin(self):
        deficit = C.allocation_deficit(
            {"a": 0, "b": 0}, {"a": 2, "b": 0}, ["a", "b"],
        )
        self.assertGreater(deficit["b"], deficit["a"])

    def test_balanced_gate_beats_quality_band_across_bands(self):
        # B-1 framing's smallest falsifier: a gated primary must not win over
        # an ungated relief, regardless of band_rank.
        policy = {
            "primary": ["claude", "codex"],
            "relief": ["opencode"],
            "last_resort": [],
            "promote_relief_below": 0,
        }
        chosen, band, _ranks, _promoted = C.select(
            policy, self.states, self.counts, C.HARNESSES,
            {"claude": 5, "codex": 5, "opencode": 80},
            strategy="balanced",
        )
        self.assertEqual((chosen, band), ("opencode", "relief"))

    def test_balanced_gate_beats_quality_band_into_last_resort(self):
        policy = {
            "primary": ["claude", "codex"],
            "relief": [],
            "last_resort": ["opencode"],
            "promote_relief_below": 0,
        }
        chosen, band, _ranks, _promoted = C.select(
            policy, self.states, self.counts, C.HARNESSES,
            {"claude": 0, "codex": 10, "opencode": 60},
            strategy="balanced",
        )
        self.assertEqual((chosen, band), ("opencode", "last_resort"))

    def test_balanced_unknown_usage_outranks_a_gated_primary(self):
        policy = {
            "primary": ["claude", "codex"],
            "relief": ["opencode"],
            "last_resort": [],
            "promote_relief_below": 0,
        }
        chosen, band, _ranks, _promoted = C.select(
            policy, self.states, self.counts, C.HARNESSES,
            {"claude": 5, "codex": 5, "opencode": None},
            strategy="balanced",
        )
        self.assertEqual((chosen, band), ("opencode", "relief"))

    def test_balanced_gate_boundary_is_inclusive_across_bands(self):
        policy = {
            "primary": ["claude"],
            "relief": ["opencode"],
            "last_resort": [],
            "promote_relief_below": 0,
        }
        chosen, band, _ranks, _promoted = C.select(
            policy, self.states, self.counts, C.HARNESSES,
            {"claude": 10, "opencode": 11},
            strategy="balanced", usage_gate_used_percent=90,
        )
        self.assertEqual((chosen, band), ("opencode", "relief"))
        chosen, band, _ranks, _promoted = C.select(
            policy, self.states, self.counts, C.HARNESSES,
            {"claude": 10.1, "opencode": 11},
            strategy="balanced", usage_gate_used_percent=90,
        )
        self.assertEqual((chosen, band), ("claude", "primary"))

    def test_balanced_all_gated_uses_global_max_headroom_before_band(self):
        policy = {
            "primary": ["claude", "codex"],
            "relief": ["opencode"],
            "last_resort": [],
            "promote_relief_below": 0,
        }
        chosen, band, _ranks, _promoted = C.select(
            policy, self.states, self.counts, C.HARNESSES,
            {"claude": 4, "codex": 1, "opencode": 9},
            strategy="balanced",
        )
        self.assertEqual((chosen, band), ("opencode", "relief"))

    def test_balanced_ungated_primary_still_wins_over_ungated_relief(self):
        policy = {
            "primary": ["claude", "codex"],
            "relief": ["opencode"],
            "last_resort": [],
            "promote_relief_below": 0,
        }
        chosen, band, _ranks, _promoted = C.select(
            policy, self.states, self.counts, C.HARNESSES,
            {"claude": 60, "codex": 40, "opencode": 100},
            strategy="balanced",
        )
        self.assertEqual(band, "primary")
        self.assertIn(chosen, {"claude", "codex"})

    def test_balanced_relief_promotion_survives_the_gate(self):
        policy = {
            "primary": ["claude", "codex"],
            "relief": ["opencode"],
            "last_resort": [],
            "promote_relief_below": 35,
        }
        chosen, band, _ranks, promoted = C.select(
            policy, self.states, self.counts, C.HARNESSES,
            {"claude": 20, "codex": 30, "opencode": 90},
            strategy="balanced",
        )
        self.assertEqual((chosen, band, promoted), ("opencode", "relief", True))

    def test_capacity_aware_has_no_cross_band_gate(self):
        policy = {
            "primary": ["claude", "codex"],
            "relief": ["opencode"],
            "last_resort": [],
            "promote_relief_below": 0,
        }
        chosen, band, _ranks, _promoted = C.select(
            policy, self.states, self.counts, C.HARNESSES,
            {"claude": 5, "codex": 5, "opencode": 80},
        )
        self.assertEqual(band, "primary")
        self.assertIn(chosen, {"claude", "codex"})

    def test_ordered_candidates_demotes_but_never_drops_gated(self):
        ranks = {
            "primary": ["claude", "codex"],
            "relief": ["opencode"],
            "last_resort": [],
        }
        scores = {"claude": 5, "codex": 5, "opencode": 80}
        flat = C.ordered_candidates(
            ranks, ("primary", "relief", "last_resort"), scores, strategy="balanced",
        )
        self.assertEqual(
            [name for _band, name in flat], ["opencode", "claude", "codex"],
        )

    def test_equal_headroom_neutral_affinity_is_exact_round_robin_for_both_exponents(self):
        for exponent in (1, 2):
            for counts, expected in (({"claude": 3, "codex": 2}, {"claude": 0.0, "codex": 1.0}),
                                     ({"claude": 2, "codex": 3}, {"claude": 1.0, "codex": 0.0})):
                deficit = C.allocation_deficit({"claude": 80, "codex": 80}, counts,
                    ["claude", "codex"], preferred=None, affinity_weight=.5,
                    headroom_exponent=exponent)
                self.assertEqual(deficit, expected)

    def test_depth_affinity_flips_owner_and_worker_preference(self):
        allocation = {"depth_affinity": {"owner": "claude", "worker": "codex"}}
        self.assertEqual(C.preferred_for_depth(allocation, 1), "claude")
        self.assertEqual(C.preferred_for_depth(allocation, 2), "codex")
        for preferred, expected in (("claude", {"claude": 1.25, "codex": -.25}),
                                    ("codex", {"claude": -.25, "codex": 1.25})):
            self.assertEqual(C.allocation_deficit({"claude": 80, "codex": 80}, {"claude": 2, "codex": 2},
                ["claude", "codex"], preferred=preferred, affinity_weight=.65,
                headroom_exponent=2), expected)

    def test_preferred_gated_harness_never_beats_ungated_peer(self):
        ranked = C.rank_band(["claude", "codex"], self.states, self.counts,
            ["claude", "codex"], {"claude": 5, "codex": 60}, strategy="balanced",
            usage_gate_used_percent=90, preferred="claude", affinity_weight=1.0)
        self.assertEqual(ranked, ["codex", "claude"])

    def test_headroom_exponent_sharpens_share_without_forcing_order(self):
        for exponent, expected in ((1, (.387096774194, .612903225806)),
                                    (2, (.285148514851, .714851485149))):
            d = C.allocation_deficit({"claude": 60, "codex": 95}, {"claude": 0, "codex": 0},
                ["claude", "codex"], headroom_exponent=exponent)
            self.assertAlmostEqual(d["claude"], expected[0], places=12)
            self.assertAlmostEqual(d["codex"], expected[1], places=12)
            self.assertEqual(C.rank_band(["claude", "codex"], self.states, self.counts,
                ["claude", "codex"], {"claude": 60, "codex": 95}, strategy="balanced",
                headroom_exponent=exponent), ["codex", "claude"])
        for exponent, expected in ((1, (.539792387543, .460207612457)),
                                   (2, (.425551261650, .574448738350))):
            d = C.allocation_deficit({"claude": 60, "codex": 95}, {"claude": 0, "codex": 0},
                ["claude", "codex"], preferred="claude", affinity_weight=.65,
                headroom_exponent=exponent)
            self.assertAlmostEqual(d["claude"], expected[0], places=12)
            self.assertAlmostEqual(d["codex"], expected[1], places=12)

    def test_capacity_aware_affinity_obeys_margin_and_unknown_exclusion(self):
        kwargs = dict(preferred="codex", affinity_weight=.65)
        self.assertEqual(C.rank_band(["claude", "codex"], self.states, self.counts,
            ["claude", "codex"], {"claude": 80, "codex": 55}, **kwargs), ["codex", "claude"])
        self.assertEqual(C.rank_band(["claude", "codex"], self.states, self.counts,
            ["claude", "codex"], {"claude": 90, "codex": 55}, **kwargs), ["claude", "codex"])
        ranked = C.rank_band(["claude", "codex"], self.states, self.counts,
            ["claude", "codex"], {"claude": 80, "codex": None}, **kwargs)
        self.assertEqual(ranked, ["claude"])

    def test_affinity_never_overrides_large_recent_count_gap(self):
        d = C.allocation_deficit({"claude": 80, "codex": 80}, {"claude": 10, "codex": 0},
            ["claude", "codex"], preferred="claude", affinity_weight=.65, headroom_exponent=2)
        self.assertAlmostEqual(d["claude"], -2.85, places=2)
        self.assertAlmostEqual(d["codex"], 3.85, places=2)
        # The recent-count dominance property lives in the `balanced` deficit.
        # `capacity-aware` has no share arithmetic: there the margin is a
        # deliberate in-class hoist modelled on HARNESS_CAPACITY_BIAS, and
        # adding a count veto to it would be the new soft threshold DP-24
        # forbids. Assert each strategy's own contract.
        self.assertEqual(C.rank_band(["claude", "codex"], self.states, {"claude": 10, "codex": 0},
            ["claude", "codex"], {"claude": 80, "codex": 80}, strategy="balanced",
            preferred="claude", affinity_weight=.65, headroom_exponent=2), ["codex", "claude"])
        self.assertEqual(C.rank_band(["claude", "codex"], self.states, {"claude": 10, "codex": 0},
            ["claude", "codex"], {"claude": 80, "codex": 80},
            preferred="claude", affinity_weight=.65, headroom_exponent=2), ["claude", "codex"])

    def test_harness_weights_default_keeps_the_existing_formula_and_low_weight_ranks_later(self):
        args = ({"claude": 80, "codex": 80, "opencode": 80}, {"claude": 0, "codex": 0, "opencode": 0},
                ["claude", "codex", "opencode"])
        base = C.allocation_deficit(*args)
        self.assertEqual(C.allocation_deficit(*args, harness_weights=None), base)
        self.assertEqual(C.allocation_deficit(*args, harness_weights={}), base)
        self.assertEqual(C.allocation_deficit(*args, harness_weights={"opencode": 1.0}), base)
        weighted = C.allocation_deficit(*args, harness_weights={"opencode": 0.3})
        self.assertLess(weighted["opencode"], weighted["claude"])
        self.assertAlmostEqual(sum(weighted.values()), 1.0, places=6)
        states = {"claude": "ok", "codex": "ok", "opencode": "ok"}
        counts = {"claude": 0, "codex": 0, "opencode": 0}
        scores = {"claude": 80, "codex": 80, "opencode": 80}
        order = ["opencode", "claude", "codex"]  # declared order would favour opencode
        self.assertEqual(C.rank_band(["claude", "codex", "opencode"], states, counts, order, scores,
            strategy="balanced")[0], "opencode")
        self.assertEqual(C.rank_band(["claude", "codex", "opencode"], states, counts, order, scores,
            strategy="balanced", harness_weights={"opencode": 0.3})[-1], "opencode")
        # A weighted harness still wins once the others have used their share.
        busy = {"claude": 5, "codex": 5, "opencode": 0}
        self.assertEqual(C.rank_band(["claude", "codex", "opencode"], states, busy, order, scores,
            strategy="balanced", harness_weights={"opencode": 0.3})[0], "opencode")
        name, _band, _ranks, _promote = C.select(
            {"primary": ["claude", "codex", "opencode"], "relief": [], "last_resort": []},
            states, counts, order, scores, strategy="balanced", harness_weights={"opencode": 0.3})
        self.assertNotEqual(name, "opencode")

    # --- field weights: the product `harness_weights x field row` is just `harness_weights` here ---

    FIELD_ROW = {"claude": 0.95, "codex": 0.85, "opencode": 1.0}
    BAND = {"primary": ["claude", "codex", "opencode"], "relief": [], "last_resort": [],
            "promote_relief_below": 0}

    def _sequence(self, weights, *, picks=12, scores=None, states=None, policy=None):
        names = ["claude", "codex", "opencode"]
        states = states or {h: "ok" for h in names}
        scores = scores or {h: 80.0 for h in names}
        window, out = [], []
        for _ in range(picks):
            counts = {h: window[-30:].count(h) for h in names}
            name, *_rest = C.select(policy or self.BAND, states, counts, names, scores,
                                    strategy="balanced", usage_gate_used_percent=85,
                                    headroom_exponent=2, harness_weights=weights)
            window.append(name); out.append(name)
        return out

    def test_a_neutral_field_row_cycles_exactly_as_no_weights_do(self):
        plain = self._sequence(None)
        self.assertEqual(plain[:6], ["claude", "codex", "opencode", "claude", "codex", "opencode"])
        for neutral in ({}, {"claude": 1.0, "codex": 1.0, "opencode": 1.0}):
            self.assertEqual(self._sequence(neutral), plain)

    def test_a_field_row_tilts_the_share_inside_the_band(self):
        tilted = self._sequence(self.FIELD_ROW, picks=300)
        flat = self._sequence(None, picks=300)
        self.assertLess(tilted.count("codex"), flat.count("codex"))
        self.assertGreater(tilted.count("opencode"), flat.count("opencode"))

    def test_a_field_row_never_lifts_a_gated_harness_over_an_ungated_peer(self):
        # claude is past the 85% gate: its class stays behind whatever the field row says
        row = {"claude": 1.0, "codex": 0.2, "opencode": 0.2}
        scores = {"claude": 10.0, "codex": 80.0, "opencode": 80.0}
        ranked = C.rank_band(["claude", "codex", "opencode"], {h: "ok" for h in scores},
            {"claude": 0, "codex": 9, "opencode": 9}, ["claude", "codex", "opencode"], scores,
            strategy="balanced", usage_gate_used_percent=85, headroom_exponent=2, harness_weights=row)
        self.assertEqual(ranked[-1], "claude")
        for pick in self._sequence(row, picks=20, scores=scores):
            self.assertNotEqual(pick, "claude")

    def test_a_field_row_never_returns_a_limited_harness(self):
        row = {"claude": 0.1, "codex": 0.1, "opencode": 1.0}
        states = {"claude": "ok", "codex": "ok", "opencode": "limited(2026-11-28)"}
        for pick in self._sequence(row, picks=20, states=states):
            self.assertIn(pick, {"claude", "codex"})

    def test_a_field_row_never_moves_a_harness_across_quality_bands(self):
        policy = {"primary": ["claude"], "relief": [], "last_resort": ["codex", "opencode"],
                  "promote_relief_below": 0}
        row = {"claude": 0.05, "codex": 1.0, "opencode": 1.0}
        self.assertEqual(set(self._sequence(row, picks=20, policy=policy)), {"claude"})

    def test_single_candidate_is_neutral_for_all_weights(self):
        for weight in (0, .5, 1.0):
            for exponent in (1, 2):
                self.assertEqual(C.allocation_deficit({"claude": 80}, {"claude": 4}, ["claude"],
                    preferred="claude", affinity_weight=weight, headroom_exponent=exponent), {"claude": 1.0})


class ClaudeAccountAggregationTests(unittest.TestCase):
    """C-6: account-wide claude headroom must merge windows, not pick one file.

    Reproduces the 51<->1 oscillation: two session files are both fresh, but
    each only reports one window, and the previous winner-take-all read of
    "the single most-recent file" could answer 51 or 1 depending purely on
    which file's mtime happened to sort first.
    """

    def _write(self, statusline_dir, name, rate_limits, mtime, **payload_fields):
        path = statusline_dir / name
        payload = {"rate_limits": rate_limits, **payload_fields}
        path.write_text(json.dumps(payload), encoding="utf-8")
        os.utime(path, (mtime, mtime))
        return path

    def _report(self, home, now, scopes=None):
        # Manual non-Claude scores keep all networked provider probes disabled.
        with mock.patch.dict(os.environ, {
                "CLAUDE_CONFIG_DIR": str(home),
                "HARNESS_CAPACITY_SCORES": "codex:12,opencode:34",
                "AGENT_DISPATCH_JOBS": "",
        }), mock.patch("dispatch_capacity_evidence._scope_candidates", return_value=scopes or {}):
            return C.capacity_report(now=now)

    def test_merges_windows_across_fresh_sessions_instead_of_picking_one_file(self):
        with tempfile.TemporaryDirectory() as home:
            statusline = Path(home) / ".statusline"
            statusline.mkdir()
            now = 1_000_000.0
            # session A: only reports window "five_hour" at 49% used (51 headroom)
            self._write(statusline, "a.json", {"five_hour": {"used_percentage": 49}}, now - 10)
            # session B, slightly newer: only reports window "week" at 99% used (1 headroom)
            self._write(statusline, "b.json", {"week": {"used_percentage": 99}}, now - 5)
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": home}):
                score = C._claude_score(now, stale_after=3600)
        # Both windows are live and must both count: headroom is the minimum
        # across merged windows, i.e. 100 - max(49, 99) = 1, never a
        # winner-take-all 51 from ignoring session B's window.
        self.assertEqual(score, 1.0)

    def test_stale_file_does_not_contribute_a_window(self):
        with tempfile.TemporaryDirectory() as home:
            statusline = Path(home) / ".statusline"
            statusline.mkdir()
            now = 1_000_000.0
            self._write(statusline, "fresh.json", {"five_hour": {"used_percentage": 49}}, now - 10)
            self._write(statusline, "stale.json", {"week": {"used_percentage": 99}}, now - 10_000)
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": home}):
                score = C._claude_score(now, stale_after=3600)
        self.assertEqual(score, 51.0)

    def test_malformed_file_is_skipped_not_fatal(self):
        with tempfile.TemporaryDirectory() as home:
            statusline = Path(home) / ".statusline"
            statusline.mkdir()
            now = 1_000_000.0
            bad = statusline / "bad.json"
            bad.write_text("{not json", encoding="utf-8")
            os.utime(bad, (now - 5, now - 5))
            self._write(statusline, "ok.json", {"five_hour": {"used_percentage": 20}}, now - 3)
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": home}):
                score = C._claude_score(now, stale_after=3600)
        self.assertEqual(score, 80.0)

    def test_same_window_key_takes_the_most_recent_mtime_value(self):
        with tempfile.TemporaryDirectory() as home:
            statusline = Path(home) / ".statusline"
            statusline.mkdir()
            now = 1_000_000.0
            # Older file for the same window says 90% used; newer file says 10%.
            self._write(statusline, "older.json", {"five_hour": {"used_percentage": 90}}, now - 20)
            self._write(statusline, "newer.json", {"five_hour": {"used_percentage": 10}}, now - 5)
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": home}):
                score = C._claude_score(now, stale_after=3600)
        self.assertEqual(score, 90.0)

    def test_same_reset_keeps_high_usage_despite_fresher_lower_rewrite(self):
        with tempfile.TemporaryDirectory() as home:
            statusline=Path(home)/'.statusline';statusline.mkdir();now=1_000_000.
            self._write(statusline,'high.json',{'seven_day':{'used_percentage':99,'resets_at':now+3600}},now-20)
            self._write(statusline,'identical.json',{'seven_day':{'used_percentage':99,'resets_at':now+3600}},now-2)
            self._write(statusline,'rewrite.json',{'seven_day':{'used_percentage':69,'resets_at':now+3600}},now-1)
            with mock.patch.dict(os.environ,{'CLAUDE_CONFIG_DIR':home}):
                self.assertAlmostEqual(C._claude_score(now, 3600), 16700 / 266)
            report = self._report(home, now)
        self.assertAlmostEqual(report["scores"]["claude"], 16700 / 266)
        self.assertEqual(report["freshness"]["claude"]["raw_headroom"], 1.0)
        self.assertEqual(report["sources"]["claude"], "taps")
        self.assertEqual(report["freshness"]["claude"]["observation_time"], "unknown")
        self.assertEqual(report["freshness"]["claude"]["age_seconds"], 20.0)

    def test_fresh_tap_reports_file_age_threshold_and_unknown_observation_time(self):
        with tempfile.TemporaryDirectory() as home:
            statusline = Path(home) / ".statusline"
            statusline.mkdir()
            now = 1_000_000.0
            self._write(statusline, "fresh.json", {
                "five_hour": {"used_percentage": 65, "resets_at": now + 3600},
            }, now - 42.3)
            report = self._report(home, now)
        self.assertAlmostEqual(report["scores"]["claude"], 14000 / 205)
        self.assertEqual(report["sources"]["claude"], "taps")
        self.assertEqual(report["freshness"]["claude"], {
            "raw_headroom": 35.0,
            "basis": "file-mtime",
            "age_seconds": 42.3,
            "stale_after_seconds": 3600,
            "observation_time": "unknown",
        })

    def test_stale_future_and_scope_mismatched_taps_do_not_report_freshness(self):
        now = 1_000_000.0
        for name, mtime, fields in (
                ("stale", now - 3601, {}),
                ("future", now + 1, {}),
                ("mismatched", now - 5, {"quota_scope": "foreign", "quota_scope_kind": "account"}),
        ):
            with self.subTest(kind=name), tempfile.TemporaryDirectory() as home:
                statusline = Path(home) / ".statusline"
                statusline.mkdir()
                self._write(statusline, f"{name}.json", {
                    "week": {"used_percentage": 80, "resets_at": now + 3600},
                }, mtime, **fields)
                report = self._report(home, now, scopes={"account": "current"})
                self.assertIsNone(report["scores"]["claude"])
                self.assertEqual(report["sources"]["claude"], "unknown:no-fresh-taps")
                self.assertNotIn("claude", report["freshness"])

    def test_expired_window_does_not_block_real_reset_or_merge_other_window(self):
        with tempfile.TemporaryDirectory() as home:
            statusline=Path(home)/'.statusline';statusline.mkdir();now=1_000_000.
            self._write(statusline,'expired.json',{'five_hour':{'used_percentage':99,'resets_at':now-1}},now-1)
            self._write(statusline,'new.json',{'five_hour':{'used_percentage':2,'resets_at':now+18000},
                                             'seven_day':{'used_percentage':73,'resets_at':now+86400}},now-2)
            with mock.patch.dict(os.environ,{'CLAUDE_CONFIG_DIR':home}):
                self.assertAlmostEqual(C._claude_score(now, 3600), 16200 / 235)

    def test_explicit_foreign_account_and_malformed_reset_are_not_current_usage(self):
        with tempfile.TemporaryDirectory() as home:
            statusline=Path(home)/'.statusline';statusline.mkdir();now=1_000_000.
            self._write(statusline,'bad.json',{'seven_day':{'used_percentage':99,'resets_at':'invalid'}},now-1)
            p=self._write(statusline,'foreign.json',{'seven_day':{'used_percentage':99,'resets_at':now+3600}},now-2)
            d=json.loads(p.read_text());d.update(quota_scope='foreign',quota_scope_kind='account');p.write_text(json.dumps(d));os.utime(p,(now-2,now-2))
            self._write(statusline,'current.json',{'seven_day':{'used_percentage':20,'resets_at':now+3600}},now-3)
            with mock.patch.dict(os.environ,{'CLAUDE_CONFIG_DIR':home}), \
                 mock.patch('dispatch_capacity_evidence._scope_candidates',return_value={'account':'current'}):
                self.assertAlmostEqual(C._claude_score(now, 3600), 1336000 / 13380)

    def test_equal_mtime_tie_is_deterministic(self):
        with tempfile.TemporaryDirectory() as home:
            statusline = Path(home) / ".statusline"
            statusline.mkdir()
            now = 1_000_000.0
            tied = now - 5
            self._write(statusline, "b_file.json", {"five_hour": {"used_percentage": 10}}, tied)
            self._write(statusline, "a_file.json", {"five_hour": {"used_percentage": 40}}, tied)
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": home}):
                first = C._claude_score(now, stale_after=3600)
                second = C._claude_score(now, stale_after=3600)
        # Deterministic across repeated calls, and pinned to the name-order
        # tiebreak (alphabetically-first "a_file.json" wins the tie): 60.0.
        self.assertEqual(first, second)
        self.assertEqual(first, 60.0)

    def test_no_files_returns_none(self):
        with tempfile.TemporaryDirectory() as home:
            (Path(home) / ".statusline").mkdir()
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": home}):
                self.assertIsNone(C._claude_score(1_000_000.0, stale_after=3600))

    def test_return_type_is_float_or_none(self):
        with tempfile.TemporaryDirectory() as home:
            statusline = Path(home) / ".statusline"
            statusline.mkdir()
            now = 1_000_000.0
            self._write(statusline, "a.json", {"five_hour": {"used_percentage": 30}}, now - 5)
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": home}):
                score = C._claude_score(now, stale_after=3600)
        self.assertIsInstance(score, float)


class ClaudeAccountCacheTest(unittest.TestCase):
    """2026-11-01: Claude was scored from per-session statusline taps (one account's 96% and
    another reset window's 98% -> headroom 2) while Fleet's credential-bound account cache said
    the weekly window was 1% used. The cache is read first; the taps stay the fallback."""

    FIXTURE = json.loads((Path(__file__).with_name("fixtures") / "claude-usage-incident-1101.json")
                         .read_text(encoding="utf-8"))

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "claude-home"
        self.state = Path(self.tmp.name) / "fleet-state"
        (self.home / ".statusline").mkdir(parents=True)
        self.state.mkdir()
        self.now = self.FIXTURE["now"]
        patch = mock.patch.dict(os.environ, {
            "CLAUDE_CONFIG_DIR": str(self.home), "FLEET_USAGE_STATE_DIR": str(self.state),
            "HARNESS_CAPACITY_SCORES": "codex:12,opencode:34", "AGENT_DISPATCH_JOBS": ""})
        patch.start()
        self.addCleanup(patch.stop)
        scope = mock.patch("dispatch_capacity_evidence._scope_candidates", return_value={})
        scope.start()
        self.addCleanup(scope.stop)
        C._fleet_collectors()
        from fleet.collectors import usage_api, usage_cache
        self.api, self.cache = usage_api, usage_cache

    def credential(self, token="token-a"):
        (self.home / ".credentials.json").write_text(
            json.dumps({"claudeAiOauth": {"accessToken": token}}), encoding="utf-8")

    def taps(self):
        for row in self.FIXTURE["taps"]:
            path = self.home / ".statusline" / row["file"]
            limits = {key: {"used_percentage": value["used_percentage"],
                            "resets_at": self.now + value["resets_in"]}
                      for key, value in row["rate_limits"].items()}
            path.write_text(json.dumps({"rate_limits": limits}), encoding="utf-8")
            os.utime(path, (self.now - row["age"], self.now - row["age"]))

    def payload(self, **override):
        document = json.loads(json.dumps(self.FIXTURE["api_document"]))
        for limit in document["limits"]:
            limit["resets_at"] = self.now + limit.pop("resets_in")
        payload = self.api._quota(document)
        payload.update(override)
        return payload

    def write_cache(self, payload=None, *, age=None, token="token-a"):
        """Fleet's own writer and file format, bound to the credential's generation."""
        self.credential(token)
        fetched = self.now - (self.FIXTURE["cache_age"] if age is None else age)
        self.cache._write("claude", payload if payload is not None else self.payload(),
                          fetched, fetched, credential_generation=self.api._credential().generation)

    def report(self):
        return C.capacity_report(now=self.now)

    def test_the_fixture_is_the_real_cache_format_and_scale(self):
        payload = self.payload()
        self.assertEqual(payload["rl_7d"], 1)           # used percent, 0-100, not a 0-1 fraction
        self.assertEqual(set(payload), {"rl_5h", "rl_7d", "rl_ms", "rs_5h", "rs_7d"})
        self.write_cache(payload)
        snapshot = self.cache.read("claude", now=self.now, stale_max=3600)
        self.assertEqual(snapshot["payload"], payload)  # round trip through Fleet's reader

    def test_a_fresh_account_cache_beats_the_taps_and_reads_99(self):
        self.taps()
        taps, _ = C._claude_capacity_reading(self.now, 3600)
        self.assertEqual(C.raw_headroom({"claude": taps}, "claude"), self.FIXTURE["taps_score"])
        self.write_cache()
        report = self.report()
        self.assertAlmostEqual(report["scores"]["claude"], 1415700 / 14182)
        self.assertEqual(report["sources"]["claude"], f"cache:{self.FIXTURE['cache_age']}s")
        self.assertEqual(report["freshness"]["claude"], {"raw_headroom": self.FIXTURE["cache_score"]})
        # the cache source leaves the gate-release answer where the taps left it: unknown
        self.assertIsNone(C.gate_release_epoch("claude", report["sources"]["claude"], now=self.now))

    def test_without_a_cache_file_the_taps_answer_as_before(self):
        self.taps()
        self.credential()
        report = self.report()
        self.assertAlmostEqual(report["scores"]["claude"], 28600 / 2736)
        self.assertEqual(report["freshness"]["claude"]["raw_headroom"], self.FIXTURE["taps_score"])
        self.assertEqual(report["sources"]["claude"], "taps")
        self.assertEqual(report["freshness"]["claude"]["observation_time"], "unknown")
        self.assertIsNone(C.gate_release_epoch("claude", report["sources"]["claude"], now=self.now))

    def test_a_stale_cache_falls_back_to_the_taps(self):
        self.taps()
        self.write_cache(age=3601)
        report = self.report()
        self.assertEqual(report["sources"]["claude"], "taps")
        self.assertEqual(report["freshness"]["claude"]["raw_headroom"], self.FIXTURE["taps_score"])
        self.write_cache(age=3600)
        self.assertEqual(self.report()["sources"]["claude"], "cache:3600s")

    def test_stale_account_cache_answers_when_no_fresh_taps_remain(self):
        # ①: with no fresh taps, the account cache past its freshness cut
        # still answers (marked stale) while its windows have not reset;
        # fresh taps still win over it (test_a_stale_cache_falls_back_to_the_taps).
        self.credential()
        (self.home / ".statusline").mkdir(parents=True, exist_ok=True)
        self.write_cache(age=7200)
        report = self.report()
        self.assertEqual(report["sources"]["claude"], "cache-stale:7200s")
        self.assertIsNotNone(report["scores"]["claude"])
        self.write_cache(self.payload(rs_7d=self.now - 10), age=7200)
        report = self.report()
        self.assertIsNone(report["scores"]["claude"])
        self.assertEqual(report["sources"]["claude"], "unknown:no-fresh-taps")

    def test_a_cache_of_another_credential_is_not_this_accounts_reading(self):
        self.taps()
        self.write_cache(token="token-a")
        self.credential("token-b")                              # the home now holds another login
        report = self.report()
        self.assertEqual(report["sources"]["claude"], "taps")
        self.assertEqual(report["freshness"]["claude"]["raw_headroom"], self.FIXTURE["taps_score"])

    def test_no_credential_means_no_cache_reading(self):
        self.taps()
        self.write_cache()
        (self.home / ".credentials.json").unlink()
        report = self.report()
        self.assertEqual(report["sources"]["claude"], "taps")

    def test_nothing_readable_is_unknown_not_invented(self):
        report = self.report()
        self.assertIsNone(report["scores"]["claude"])
        self.assertEqual(report["sources"]["claude"], "unknown:no-fresh-taps")

    def test_the_tightest_window_of_the_cache_decides(self):
        self.write_cache(self.payload(rl_5h=40, rl_7d=1, rl_ms=[["opus", 70]]))
        self.assertEqual(self.report()["scores"]["claude"], 30.0)
        self.write_cache(self.payload(rl_5h=None, rl_7d=None, rl_ms=[]))
        self.assertIsNone(self.report()["scores"]["claude"])    # a payload without any window reads nothing

    def test_model_weekly_reset_survives_the_account_cache(self):
        payload = self.api._quota({"limits": [
            {"kind": "weekly_scoped", "percent": 80, "resets_at": self.now + 5 * 86400,
             "scope": {"model": {"display_name": "Opus Model"}}},
        ]})
        self.assertEqual(payload["rl_ms"], [["opus", 80]])
        self.assertEqual(payload["rs_ms"], {"opus": self.now + 5 * 86400})
        self.write_cache(payload)
        self.assertAlmostEqual(self.report()["scores"]["claude"], 100 / 11)

    def test_an_error_payload_or_garbage_percentages_are_not_a_reading(self):
        self.taps()
        for payload in ({"error": "http-401", "rl_7d": 1}, {"rl_7d": True}, {"rl_7d": 140}, {"rl_7d": -3}):
            with self.subTest(payload=payload):
                self.write_cache(payload)
                self.assertEqual(self.report()["sources"]["claude"], "taps")

    def test_a_manual_score_still_wins_and_an_active_limit_still_zeroes_claude(self):
        self.write_cache()
        with mock.patch.dict(os.environ, {"HARNESS_CAPACITY_SCORES": "claude:12,codex:12,opencode:34"}):
            report = self.report()
        self.assertEqual((report["scores"]["claude"], report["sources"]["claude"]), (12.0, "manual"))
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(Path(td) / "jobs.log")}), \
             mock.patch("dispatch_capacity_evidence.active_limits", return_value=["claude"]):
            limited = self.report()
        self.assertEqual((limited["scores"]["claude"], limited["sources"]["claude"]), (0.0, "active-limit"))

    def test_the_hard_limit_reader_is_untouched_by_the_cache(self):
        self.write_cache(self.payload(rl_7d=100))
        self.assertEqual(self.report()["scores"]["claude"], 0.0)  # a full window is no headroom...
        self.assertIsNone(C.gauge_limit_epoch("claude", now=self.now))  # ...but never a hard-limit claim


class ClaudeWorkerHomeGaugeTest(unittest.TestCase):
    """2026-11-29: 35 of 43 placements in 36 hours saw Claude as unknown, every one decided inside
    a Claude owner and none inside a Codex owner. A registered Claude worker's CLAUDE_CONFIG_DIR is
    its masked worker home, holding neither the credential (so the account cache never bound) nor
    statusline taps; its native Claude reads the store CLAUDE_SECURESTORAGE_CONFIG_DIR names
    (empty = ~/.claude). The account cache follows that store (Fleet `usage_api._home`) unless the
    worker's environment picks its own login; the statusline taps stay where they always were, the
    config home, so a mask yields no taps rather than another account's."""

    FIXTURE = ClaudeAccountCacheTest.FIXTURE
    credential = ClaudeAccountCacheTest.credential
    taps = ClaudeAccountCacheTest.taps
    payload = ClaudeAccountCacheTest.payload
    write_cache = ClaudeAccountCacheTest.write_cache

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.user = self.root / "user"
        self.home = self.user / ".claude"                   # the account's home: credential and taps
        (self.home / ".statusline").mkdir(parents=True)
        self.mask = self.root / "worker-home"               # the worker's CLAUDE_CONFIG_DIR
        self.mask.mkdir()
        (self.mask / "worker-home.json").write_text('{"harness": "claude"}', encoding="utf-8")
        self.state = self.root / "fleet-state"
        self.state.mkdir()
        self.now = self.FIXTURE["now"]
        env = {key: value for key, value in os.environ.items()
               if key not in dispatch_capacity_evidence.ENV_AUTH_NAMES}
        env.update({
            "HOME": str(self.user), "CLAUDE_CONFIG_DIR": str(self.mask),
            "HEARTING_WORKER_HOME": str(self.mask), "CLAUDE_SECURESTORAGE_CONFIG_DIR": "",
            "FLEET_USAGE_STATE_DIR": str(self.state),
            "HARNESS_CAPACITY_SCORES": "codex:12,opencode:34", "AGENT_DISPATCH_JOBS": ""})
        patch = mock.patch.dict(os.environ, env, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        scope = mock.patch("dispatch_capacity_evidence._scope_candidates", return_value={})
        scope.start()
        self.addCleanup(scope.stop)
        C._fleet_collectors()
        from fleet.collectors import usage_api, usage_cache
        self.api, self.cache = usage_api, usage_cache

    def report(self, **kwargs):
        return C.capacity_report(now=self.now, **kwargs)

    def main_session(self):
        """The same machine read from the user's own session: no mask, no store variable."""
        env = {key: value for key, value in os.environ.items()
               if key not in ("CLAUDE_SECURESTORAGE_CONFIG_DIR", "HEARTING_WORKER_HOME")}
        env["CLAUDE_CONFIG_DIR"] = str(self.home)
        return mock.patch.dict(os.environ, env, clear=True)

    def test_a_claude_worker_reads_its_accounts_cache_as_the_main_session_does(self):
        self.taps()
        self.write_cache()
        report = self.report()
        self.assertEqual(report["sources"]["claude"], f"cache:{self.FIXTURE['cache_age']}s")
        self.assertAlmostEqual(report["scores"]["claude"], 1415700 / 14182)
        # `capacity_scores` is the read both placement sites (stage start, parallel batch) make.
        worker = C.capacity_scores(now=self.now)["claude"]
        with self.main_session():
            self.assertEqual(C.capacity_scores(now=self.now)["claude"], worker)

    def test_a_worker_never_reads_taps_outside_its_own_config_home(self):
        """The mask holds no taps. The account home's taps were written by sessions that may run
        another account's config, so no cache and a bare mask is unknown, as on main."""
        self.taps()
        self.credential()
        report = self.report()
        self.assertIsNone(report["scores"]["claude"])
        self.assertEqual(report["sources"]["claude"], "unknown:no-fresh-taps")
        self.assertFalse((self.mask / ".statusline").exists())   # nothing was written into the mask

    def test_a_worker_on_another_account_does_not_read_this_accounts_gauge(self):
        self.taps()
        self.write_cache(token="token-a")                         # account A: cache and taps
        other = self.root / "account-b"
        other.mkdir()
        (other / ".credentials.json").write_text(
            json.dumps({"claudeAiOauth": {"accessToken": "token-b"}}), encoding="utf-8")
        with mock.patch.dict(os.environ, {"CLAUDE_SECURESTORAGE_CONFIG_DIR": str(other)}):
            report = self.report()
        self.assertIsNone(report["scores"]["claude"])
        self.assertEqual(report["sources"]["claude"], "unknown:no-fresh-taps")

    def test_a_worker_whose_environment_picks_its_login_does_not_read_the_file_accounts_cache(self):
        """Review of PR 2009: A's file credential and cache (14% left); the worker inherited B's
        token or API/provider setting, which `claude -p` prefers over the stored login."""
        self.write_cache(self.payload(rl_5h=86, rl_7d=1, rl_ms=[]))
        self.assertEqual(self.report()["scores"]["claude"], 14.0)       # no environment login: A's cache
        for name in dispatch_capacity_evidence.ENV_AUTH_NAMES:
            with self.subTest(name=name), mock.patch.dict(os.environ, {name: "b"}):
                report = self.report()
                self.assertIsNone(report["scores"]["claude"])
                self.assertEqual(report["sources"]["claude"], "unknown:no-fresh-taps")

    def test_a_preserved_credential_in_the_mask_is_not_read_when_the_environment_picks_the_login(self):
        """Review of PR 2009, round 2: the builder keeps a regular `.credentials.json` in a re-made
        mask, so an earlier attempt's account C (cache 14% left, bound to that file) sits there.
        A worker on B's token or API key, or whose name list cannot be read, must not take it."""
        import builtins
        (self.mask / ".credentials.json").write_text(
            json.dumps({"claudeAiOauth": {"accessToken": "token-c"}}), encoding="utf-8")
        with mock.patch.dict(os.environ, {"CLAUDE_SECURESTORAGE_CONFIG_DIR": str(self.mask)}):
            generation = self.api._credential().generation
        fetched = self.now - self.FIXTURE["cache_age"]
        self.cache._write("claude", self.payload(rl_5h=86, rl_7d=1, rl_ms=[]), fetched, fetched,
                          credential_generation=generation)
        real_import = builtins.__import__

        def list_unreadable(name, globals=None, *args, **kwargs):
            if name == "dispatch_capacity_evidence" and (globals or {}).get("__name__", "").endswith("usage_api"):
                raise ImportError(name)
            return real_import(name, globals, *args, **kwargs)

        with mock.patch.dict(os.environ, {"CLAUDE_SECURESTORAGE_CONFIG_DIR": str(self.mask)}):
            self.assertEqual(self.report()["scores"]["claude"], 14.0)    # the file really is readable
        for label, env, deny in (("oauth", {"CLAUDE_CODE_OAUTH_TOKEN": "b"}, False),
                                 ("api key", {"ANTHROPIC_API_KEY": "b"}, False),
                                 ("list unreadable", {}, True)):
            with self.subTest(label), mock.patch.dict(os.environ, env), \
                    mock.patch("builtins.__import__", side_effect=list_unreadable if deny else real_import):
                report = self.report()
                self.assertIsNone(report["scores"]["claude"])
                self.assertEqual(report["sources"]["claude"], "unknown:no-fresh-taps")
        self.assertEqual(self.report()["scores"]["claude"], None)        # the account's own store: no file, no cache

    def test_a_truly_unknown_gauge_stays_unknown_neither_full_nor_empty(self):
        self.taps()
        self.write_cache()
        os.environ.pop("CLAUDE_SECURESTORAGE_CONFIG_DIR")          # nothing names the account's store
        report = self.report()
        self.assertIsNone(report["scores"]["claude"])
        self.assertEqual(report["sources"]["claude"], "unknown:no-fresh-taps")
        scores = report["scores"]
        self.assertEqual(C.ordering_score(scores, "claude"), C.ORDERING_NEUTRAL_SCORE)
        self.assertFalse(C.is_gated(scores, "claude", usage_gate_used_percent=85))

    def test_a_config_home_with_its_own_taps_keeps_reading_them(self):
        self.taps()
        own = self.root / "own-config"
        (own / ".statusline").mkdir(parents=True)
        tap = own / ".statusline" / "s.json"
        tap.write_text(json.dumps({"rate_limits": {"five_hour": {"used_percentage": 30}}}), encoding="utf-8")
        os.utime(tap, (self.now - 5, self.now - 5))
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(own),
                                          "CLAUDE_SECURESTORAGE_CONFIG_DIR": str(self.home)}):
            report = self.report()
        self.assertEqual((report["scores"]["claude"], report["sources"]["claude"]), (70.0, "taps"))

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores directory permissions")
    def test_an_unreadable_config_path_is_unknown_not_an_error_for_the_whole_placement(self):
        """Review of PR 2009: a config home whose parent cannot be searched raised PermissionError
        out of the score read and stopped the placement. Claude alone is unknown."""
        parent = self.root / "sealed"
        (parent / "config").mkdir(parents=True)
        parent.chmod(0)
        self.addCleanup(parent.chmod, 0o700)
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(parent / "config"),
                                          "CLAUDE_SECURESTORAGE_CONFIG_DIR": str(parent / "config")}):
            report = self.report()
        self.assertIsNone(report["scores"]["claude"])
        self.assertEqual(report["sources"]["claude"], "unknown:no-fresh-taps")

    def test_a_skipped_claude_gauge_is_not_read_inside_a_worker(self):
        self.write_cache()
        with mock.patch.object(C, "_claude_cache_score", side_effect=AssertionError("read")), \
             mock.patch.object(C, "_claude_capacity_reading", side_effect=AssertionError("read")):
            report = self.report(skip={"claude": "not-needed"})
        self.assertIsNone(report["scores"]["claude"])
        self.assertEqual(report["sources"]["claude"], "skipped:not-needed")

    def test_the_usage_gate_comes_first_once_claude_is_seen(self):
        self.write_cache(self.payload(rl_5h=90, rl_7d=1, rl_ms=[]))   # 10% left, under the 85% gate
        scores = self.report()["scores"]
        self.assertEqual(C.raw_headroom(scores, "claude"), 10.0)
        policy = {"primary": ["claude", "opencode"], "relief": [], "last_resort": [], "promote_relief_below": 0}
        states = {name: "ok" for name in C.HARNESSES}
        picked, *_ = C.select(policy, states, {"claude": 0, "opencode": 9}, list(C.HARNESSES), scores,
                              strategy="balanced", usage_gate_used_percent=85, headroom_exponent=2,
                              harness_weights={"opencode": 0.2})
        self.assertEqual(picked, "opencode")


class CodexGaugeReaderTests(unittest.TestCase):
    """The codex gauge must not starve on idle: live probe first, rollout second.

    A rollout-only reader self-reinforces (idle codex → stale gauge → unknown →
    never selected → still idle), which skewed capacity-aware placement to
    claude on 2026-08-13 while fleet's live probe showed real headroom."""

    def test_api_probe_precedes_rollout_gauge(self):
        with mock.patch.object(C, "_codex_api_score", return_value=24.0), \
                mock.patch.object(
                    C, "_codex_score",
                    side_effect=AssertionError("rollout must not be read when the probe answers")), \
                mock.patch.dict(os.environ, {"HARNESS_CAPACITY_SCORES": ""}):
            self.assertEqual(C.capacity_scores(now=0.0)["codex"], 24.0)

    def test_zero_headroom_probe_answer_does_not_fall_through(self):
        with mock.patch.object(C, "_codex_api_score", return_value=0.0), \
                mock.patch.object(
                    C, "_codex_score",
                    side_effect=AssertionError("0.0 headroom is an answer, not a miss")), \
                mock.patch.dict(os.environ, {"HARNESS_CAPACITY_SCORES": ""}):
            self.assertEqual(C.capacity_scores(now=0.0)["codex"], 0.0)

    def test_probe_failure_falls_back_to_rollout_gauge(self):
        with mock.patch.object(C, "_codex_api_score", return_value=None), \
                mock.patch.object(C, "_codex_score", return_value=61.0), \
                mock.patch.dict(os.environ, {"HARNESS_CAPACITY_SCORES": ""}):
            self.assertEqual(C.capacity_scores(now=0.0)["codex"], 61.0)

    def test_rollout_fallback_uses_timing_and_drops_expired_rows(self):
        now = time.time()
        with tempfile.TemporaryDirectory() as home:
            sessions = Path(home) / "sessions"
            sessions.mkdir()
            (sessions / "rollout.jsonl").write_text(json.dumps({"payload": {"rate_limits": {
                "primary": {"used_percent": 100, "limit_window_seconds": 18000,
                            "resets_at": now - 1},
                "secondary": {"used_percent": 76.5, "window_minutes": 10080,
                              "reset_at": now + 10800},
            }}}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"CODEX_HOME": home}), \
                    mock.patch.object(C, "_codex_api_score", return_value=None), \
                    mock.patch.object(C, "_cached_score", return_value=(None, None)):
                score, source = C._codex_probe(now, 3600)
        self.assertAlmostEqual(score, 165 * 23.5 / (165 * 23.5 + 3 * 76.5) * 100)
        self.assertEqual(C.raw_headroom({"codex": score}, "codex"), 23.5)
        self.assertTrue(source.startswith("rollout;"))

    def test_manual_override_stays_offline(self):
        with mock.patch.object(
                C, "_codex_api_score",
                side_effect=AssertionError("manual override must not probe")), \
                mock.patch.dict(os.environ, {"HARNESS_CAPACITY_SCORES": "codex:12"}):
            self.assertEqual(C.capacity_scores(now=0.0)["codex"], 12.0)

    def test_missing_auth_returns_none_before_any_network(self):
        with tempfile.TemporaryDirectory() as home, \
                mock.patch.dict(os.environ, {"CODEX_HOME": home}), \
                mock.patch.object(
                    C.urllib.request, "urlopen",
                    side_effect=AssertionError("no network without auth.json")):
            self.assertIsNone(C._codex_api_score())

    def test_api_payload_parses_wham_rate_limit_windows(self):
        payload = {"rate_limit": {"primary_window": {"used_percent": 76.0},
                                  "secondary_window": {"used_percent": 40.0}}}
        with tempfile.TemporaryDirectory() as home:
            (Path(home) / "auth.json").write_text(
                json.dumps({"tokens": {"access_token": "t", "account_id": "a"}}),
                encoding="utf-8")
            with mock.patch.dict(os.environ, {"CODEX_HOME": home}), \
                    mock.patch.object(
                        C.urllib.request, "urlopen",
                        return_value=io.BytesIO(json.dumps(payload).encode("utf-8"))):
                self.assertEqual(C._codex_api_score(), 24.0)


class OpencodeGaugeTests(unittest.TestCase):
    """The Go-plan gauge the placement probe ignored until 2026-09-10."""

    def _with_collector(self, payload):
        module = types.ModuleType("fleet.collectors.zen_go_usage")
        module.account_usage = lambda: payload
        fleet = types.ModuleType("fleet")
        collectors = types.ModuleType("fleet.collectors")
        collectors.zen_go_usage = module
        fleet.collectors = collectors
        return mock.patch.dict(sys.modules, {
            "fleet": fleet,
            "fleet.collectors": collectors,
            "fleet.collectors.zen_go_usage": module,
        })

    def test_the_tightest_window_decides_the_headroom(self):
        with self._with_collector({"rl_windows": [["5h", 100, None], ["wk", 67, None], ["mo", 53, None]]}):
            self.assertEqual(C._opencode_api_score(), 0.0)
        with self._with_collector({"rl_windows": [["5h", 12, None], ["wk", 40, None]]}):
            self.assertEqual(C._opencode_api_score(), 60.0)

    def test_go_five_hour_and_weekly_are_timed_but_monthly_length_is_unknown(self):
        C._fleet_collectors()
        from fleet.collectors import zen_go_usage
        now = 1_000_000.0
        payload = zen_go_usage._usage_payload({"usage": {
            "rolling": {"percent": 90, "resetsAt": now + 600},
            "weekly": {"percent": 80, "resetsAt": now + 5 * 86400},
            "monthly": {"percent": 70, "resetsAt": now + 600},
        }})
        self.assertEqual(payload["rl_windows"], [
            ["5h", 90, now + 600], ["wk", 80, now + 5 * 86400], ["mo", 70, now + 600],
        ])
        cache = mock.Mock()
        with mock.patch.object(zen_go_usage, "account_usage", return_value=payload), \
                mock.patch.object(C, "_usage_cache", return_value=cache):
            self.assertAlmostEqual(C._opencode_api_score(now), 100 / 11)
            cache.record.assert_called_once_with("opencode", payload)
            cache.read.return_value = {"payload": {**payload, "rl_windows": [payload["rl_windows"][0],
                                                                          payload["rl_windows"][2]]},
                                       "observed_at": now - 1}
            score, source = C._cached_score("opencode", now, 3600)
        self.assertEqual((score, source), (30, "cache:1s"))
        self.assertEqual(C.raw_headroom({"opencode": score}, "opencode"), 10)

    def test_absence_and_rejection_stay_unknown_never_a_guess(self):
        for payload in (None, {}, {"rl_windows": []}, {"error": "auth", "detail": 401}):
            with self.subTest(payload=payload), self._with_collector(payload):
                self.assertIsNone(C._opencode_api_score())

    def test_capacity_scores_publishes_the_gauge_and_honours_the_manual_override(self):
        with self._with_collector({"rl_windows": [["5h", 30, None]]}):
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("HARNESS_CAPACITY_SCORES", None)
                self.assertEqual(C.capacity_scores()["opencode"], 70.0)
            with mock.patch.dict(os.environ, {"HARNESS_CAPACITY_SCORES": "opencode:5"}):
                self.assertEqual(C.capacity_scores()["opencode"], 5.0)


if __name__ == "__main__":
    unittest.main()
