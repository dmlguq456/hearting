"""An exact attachment reads Fleet's native parsers, never neighboring sessions."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import datetime
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from tools.fleet import session_view as view, titles
from tools.fleet.collectors import claude, procscan, usage_cache
from tools.fleet.model import Session
from tools.fleet.native_refresh import NativeDisplayReader

if str(Path(__file__).resolve().parents[2]) not in sys.path:  # Fleet's collection imports `fleet` lazily
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


class SessionViewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shell-view-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.sid = "00000000-0000-4000-8000-000000000052"
        self.env = patch.dict(os.environ, {"HOME": str(self.root), "CLAUDE_CONFIG_DIR": str(self.root / "claude"),
                    "CODEX_HOME": str(self.root / "codex"), "XDG_STATE_HOME": str(self.root / "state"),
                    "FLEET_TITLE_STATE_DIR": str(self.root / "titles")})
        self.env.start(); self.addCleanup(self.env.stop)
        self.quota = patch.object(usage_cache, "read", return_value={"payload": {"rl_7d": 60}})
        self.quota.start(); self.addCleanup(self.quota.stop)
        self.git_patch = patch.object(view.gitinfo, "cached_display", return_value=None)
        self.git = self.git_patch.start(); self.addCleanup(self.git_patch.stop)
        self.start = procscan.read_proc_start(os.getpid())

    def write(self, path, *rows):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))

    def test_claude_prefers_the_exact_native_callback_over_transcript_telemetry(self):
        transcript = self.root / "claude/projects/test" / (self.sid + ".jsonl")
        self.write(transcript, {"type": "assistant", "sessionId": self.sid, "effort": "high",
                   "message": {"model": "claude-opus", "usage": {"input_tokens": 123}}})
        self.write(self.root / "claude/.statusline" / (self.sid + ".json"),
                   {"session_id": self.sid, "pid": os.getpid(), "proc_start": self.start,
                    "model": {"id": "native-current-model"}, "effort": {"level": "xhigh"},
                    "context_window": {"used_percentage": 37}})
        self.write(Path(titles.sidecar_path(self.sid, "claude")), {"title": "Shared title"})
        values, watched = view.observe("claude", os.getpid(), self.start, self.sid)
        self.assertEqual(values["model"], "native-current-model")
        self.assertEqual(values["effort"], "xhigh")
        self.assertEqual(values["title"], "Shared title")
        self.assertEqual(values["weekly_pct"], 60)
        self.assertEqual(values["ctx_pct"], 37)
        self.assertIn(str(transcript), watched)
        self.assertIn(str(self.root / "claude/.statusline" / (self.sid + ".json")), watched)

    def test_native_context_zero_and_exact_callback_window_are_not_unknown(self):
        path = self.root / "claude/.statusline" / (self.sid + ".json")
        for window, expected in (({"used_percentage": 0}, 0),
                ({"context_window_size": 100000, "current_usage": {
                    "input_tokens": 10000, "cache_creation_input_tokens": 5000,
                    "cache_read_input_tokens": 2000}}, 17)):
            with self.subTest(window=window):
                self.write(path, {"session_id": self.sid, "model": {"id": "native"},
                                  "context_window": window})
                values, _ = view.observe("claude", os.getpid(), self.start, self.sid)
                self.assertEqual(values["ctx_pct"], expected)

    def test_another_sid_or_process_birth_cannot_supply_native_display_values(self):
        path = self.root / "claude/.statusline" / (self.sid + ".json")
        for extra in ({"session_id": "another-session"},
                      {"pid": os.getpid(), "proc_start": self.start + "0"}):
            with self.subTest(extra=extra):
                self.write(path, {"session_id": self.sid, "model": {"id": "wrong"},
                                  "context_window": {"used_percentage": 99}, **extra})
                values, _ = view.observe("claude", os.getpid(), self.start, self.sid)
                self.assertIsNone(values["model"])
                self.assertIsNone(values["ctx_pct"])

    # RC-PANEL-MODEL-LINE-STALE-1207: a statusline tap not rewritten after `/model` kept the
    # panel MODEL line on the old model while the transcript's replies came from the new one.
    # The tap's own text; Fleet's board draws the native cell without the parenthetical.
    TAP = {"panel": ("Opus 5.5 (1M context)", "xhigh"), "fleet": ("Opus 5.5 (1M context)", "xhigh"),
           "native": ("Opus 5.5", "xhigh")}

    def stale_tap(self, *replies, tap_at, file_at=None, tail=()):
        """Replies (model, epoch) under a tap claiming this process (Opus 5.5, xhigh) written at
        `tap_at`; returns the (model, effort) of the panel, Fleet and Fleet's native reader."""
        stamp = lambda at: datetime.datetime.fromtimestamp(at, datetime.timezone.utc).isoformat().replace("+00:00", "Z")
        transcript = self.root / "claude/projects/test" / (self.sid + ".jsonl")
        self.write(transcript, *({"type": "assistant", "sessionId": self.sid, "timestamp": stamp(at), "effort": "high",
                                  "message": {"model": model}} for model, at in replies), *tail)
        tap = self.root / "claude/.statusline" / (self.sid + ".json")
        self.write(tap, {"session_id": self.sid, "pid": os.getpid(), "proc_start": self.start, "effort": {"level": "xhigh"},
                         "model": {"id": "claude-opus-5-5[1m]", "display_name": "Opus 5.5 (1M context)"}})
        file_at = file_at or max(at for _model, at in replies)
        os.utime(transcript, (file_at, file_at))
        os.utime(tap, (tap_at, tap_at))
        panel, _ = view.observe("claude", os.getpid(), self.start, self.sid)
        sess = Session("claude", os.getpid(), cwd=os.getcwd(), session_id=self.sid)
        sess.proc_start, sess.liveness = self.start, "idle"
        claude.enrich(sess)
        native = NativeDisplayReader._read(sess, ("claude", self.sid, str(os.getpid()), self.start), None, tap, None, None)
        return {"panel": (panel["model"], panel["effort"]), "fleet": (sess.model, sess.effort),
                "native": (native["model"][0], native["effort"])}

    def test_a_reply_after_the_tap_by_another_model_shows_that_model_and_its_effort(self):
        t = time.time() - 1000
        seen = self.stale_tap(("claude-opus-5-5", t), ("claude-fable-5-2", t + 200), tap_at=t + 100)
        self.assertEqual(seen, dict.fromkeys(("panel", "fleet", "native"), ("Fable 5.2", "high")))

    def test_a_tap_newer_than_the_last_reply_keeps_its_model(self):
        # `/model` just rewrote the tap and the new model has not answered yet.
        t = time.time() - 1000
        seen = self.stale_tap(("claude-fable-5-2", t + 100), tap_at=t + 200)
        self.assertEqual(seen, self.TAP)

    def test_a_prompt_typed_after_the_tap_does_not_revert_to_the_older_reply(self):
        # The file is newer than the tap only because of the prompt: the reply's time decides.
        t = time.time() - 1000
        seen = self.stale_tap(("claude-fable-5-2", t + 100), tap_at=t + 200, file_at=t + 300,
                              tail=({"type": "user", "sessionId": self.sid, "message": {"role": "user", "content": "next"}},))
        self.assertEqual(seen, self.TAP)

    def test_a_synthetic_reply_is_not_the_session_model_answering(self):
        t = time.time() - 1000
        seen = self.stale_tap(("claude-fable-5-2", t), ("<synthetic>", t + 200), tap_at=t + 100)
        self.assertEqual(seen, self.TAP)

    def test_the_same_model_after_the_tap_keeps_the_tap_text(self):
        t = time.time() - 1000
        seen = self.stale_tap(("claude-opus-5-5", t + 200), tap_at=t + 100)
        self.assertEqual(seen, self.TAP)

    def test_observed_non_git_is_distinct_from_unavailable_git(self):
        with patch.object(view.gitinfo, "branch", return_value=None), patch.object(view.gitinfo, "resolve_gitdir", return_value=(None, None)):
            self.git.return_value = {"git": {"repo": 0}}
            values, _ = view.observe("claude", os.getpid(), self.start, self.sid)
            self.assertEqual(values["branch"], "no-git")
            self.git.return_value = {"git": {"repo": 1, "branch": "observed-branch"}}
            values, _ = view.observe("claude", os.getpid(), self.start, self.sid)
            self.assertEqual(values["branch"], "observed-branch")
            self.git.return_value = {"git": {"repo": None}}
            values, _ = view.observe("claude", os.getpid(), self.start, self.sid)
            self.assertIsNone(values["branch"])

    def test_unavailable_cwd_does_not_borrow_the_backend_git_observation(self):
        readlink = os.readlink
        def observed(path, *args, **kwargs):
            if str(path) == f"/proc/{os.getpid()}/cwd":
                raise PermissionError("synthetic unavailable cwd")
            return readlink(path, *args, **kwargs)
        self.git.return_value = {"git": {"repo": 0}}
        with patch.object(view.os, "readlink", side_effect=observed):
            values, _ = view.observe("claude", os.getpid(), self.start, self.sid)
        self.assertIsNone(values["branch"])
        self.git.assert_not_called()

    def test_codex_selects_only_the_addressed_rollout_in_a_shared_directory(self):
        sessions = self.root / "codex/sessions"
        exact = sessions / ("rollout-2026-11-06-" + self.sid + ".jsonl")
        neighbor = sessions / "rollout-2026-11-06-00000000-0000-4000-8000-000000000073.jsonl"
        self.write(exact, {"type": "turn_context", "payload": {"model": "fixture-current", "effort": "high"}})
        self.write(neighbor, {"type": "turn_context", "payload": {"model": "fixture-neighbor", "effort": "low"}})
        values, watched = view.observe("codex", os.getpid(), self.start, self.sid)
        self.assertEqual((values["model"], values["effort"]), ("fixture-current", "high"))
        self.assertIn(str(exact), watched)
        self.assertNotIn(str(neighbor), watched)
        self.assertIsNone(values["ctx_pct"])

    def test_codex_native_usage_is_not_hidden_by_an_unknown_compaction_policy(self):
        exact = self.root / "codex/sessions" / ("rollout-2026-11-07-" + self.sid + ".jsonl")
        self.write(exact, {"type": "turn_context", "payload": {"model": "fixture-current", "effort": "high"}},
            {"type": "event_msg", "payload": {"type": "token_count", "info": {
                "last_token_usage": {"total_tokens": 82000}, "model_context_window": 112000}}})
        values, watched = view.observe("codex", os.getpid(), self.start, self.sid)
        self.assertEqual(values["ctx_pct"], 70)
        self.assertIn(str(exact), watched)

    def test_opencode_uses_observed_native_capacity_without_guessing_one(self):
        def enrich(sess, **_options):
            sess.model = "native-model"
            sess.active_context_tokens = 20000
            sess.context_window_tokens = 200000
        with patch.object(view.opencode, "enrich", side_effect=enrich):
            values, _ = view.observe("opencode", os.getpid(), self.start, self.sid)
            self.assertEqual((values["model"], values["ctx_pct"]), ("native-model", 10))
        with patch.object(view.opencode, "enrich"):
            values, _ = view.observe("opencode", os.getpid(), self.start, self.sid)
            self.assertIsNone(values["ctx_pct"])

    def test_other_dynamic_quota_windows_never_take_the_seven_day_label(self):
        self.assertIsNone(view.weekly_quota({"rl_windows": [["24h", 80, 0]], "rl_7d": 30}))
        self.assertEqual(view.weekly_quota({"rl_windows": [["7d", 0, 0]], "rl_7d": 30}), 0)

    def test_exact_native_rate_windows_keep_resets_and_model_buckets(self):
        path=self.root / "claude/.statusline" / (self.sid + ".json")
        self.write(path, {"session_id":self.sid,"rate_limits":{
            "five_hour":{"used_percentage":31,"resets_at":1800000000},
            "seven_day":{"used_percentage":62,"resets_at":1800200000},
            "seven_day_opus":{"used_percentage":57},
            "model_scoped":[{"display_name":"Fable 5","utilization":.42}]}})
        values,_=view.observe("claude",os.getpid(),self.start,self.sid)
        self.assertEqual(values["quota_windows"],[("5h",31,1800000000),("7d",62,1800200000)])
        self.assertEqual(values["model_quotas"],[("opus",57),("fable",42)])
        self.assertEqual(values["weekly_pct"],62)

    def test_a_window_at_rest_shows_the_use_the_account_has_reached_since(self):
        path = self.root / "claude/.statusline" / (self.sid + ".json")
        self.write(path, {"session_id": self.sid, "rate_limits": {
            "five_hour": {"used_percentage": 31, "resets_at": 1800000000},
            "seven_day": {"used_percentage": 67, "resets_at": 1800200000}}})
        for account, shown in (({"rl_7d": 79, "rs_7d": 1800200000.0}, 79),      # the same period, read later
                               ({"rl_7d": 60, "rs_7d": 1800200000.0}, 67),      # the same period, read earlier
                               ({"rl_7d": 79, "rs_7d": None}, 67), ({"rl_7d": None, "rs_7d": 1800804800.0}, 67)):
            with patch.object(usage_cache, "read", return_value={"payload": account, "freshness": "fresh"}):
                values, _ = view.observe("claude", os.getpid(), self.start, self.sid)
            self.assertEqual(values["quota_windows"], [("5h", 31, 1800000000), ("7d", shown, 1800200000)], account)
            self.assertEqual(values["weekly_pct"], shown, account)
        # Another weekly reset: a new week, or the person logged in to another account since this window's last turn.
        for freshness in ("fresh", "stale"):
            for reset in (1800804800.0, 1800100000.0):
                account = {"rl_5h": None, "rs_5h": None, "rl_7d": 5, "rs_7d": reset, "rl_ms": [["fable", 3]]}
                with patch.object(usage_cache, "read", return_value={"payload": account, "freshness": freshness}):
                    values, _ = view.observe("claude", os.getpid(), self.start, self.sid)
                self.assertEqual((values["weekly_pct"], values["quota_windows"], values["model_quotas"]),
                                 (5, [("5h", None, None), ("7d", 5, reset)], [["fable", 3]]), (freshness, reset))
        # No record of the login in use now (just changed, not read yet): the window's own value stays.
        with patch.object(usage_cache, "read", return_value={"payload": None, "freshness": "unknown"}):
            values, _ = view.observe("claude", os.getpid(), self.start, self.sid)
        self.assertEqual(values["weekly_pct"], 67)

    def test_a_callback_without_model_windows_keeps_the_cached_model_quota(self):
        # Correction 7 (2026-11-13): Claude's statusline callback carries only `five_hour` and
        # `seven_day`; the account cache's model windows (`rl_ms`, Fable's) stay beside them.
        # A callback that carries model windows wins; no cache, no model value.
        path = self.root / "claude/.statusline" / (self.sid + ".json")
        windows = {"five_hour": {"used_percentage": 31, "resets_at": 1800000000},
                   "seven_day": {"used_percentage": 62, "resets_at": 1800200000}}
        self.write(path, {"session_id": self.sid, "rate_limits": windows})
        with patch.object(usage_cache, "read", return_value={"payload": {"rl_7d": 60, "rl_ms": [["fable", 70]]},
                                                            "freshness": "fresh"}):
            values, _ = view.observe("claude", os.getpid(), self.start, self.sid)
        self.assertEqual(values["quota_windows"], [("5h", 31, 1800000000), ("7d", 62, 1800200000)])
        self.assertEqual([tuple(row) for row in values["model_quotas"]], [("fable", 70)])
        self.assertEqual(values["weekly_pct"], 62)
        self.write(path, {"session_id": self.sid, "rate_limits": {**windows, "model_scoped": [
            {"display_name": "Fable 5", "utilization": .42}]}})
        with patch.object(usage_cache, "read", return_value={"payload": {"rl_ms": [["fable", 70]]},
                                                            "freshness": "fresh"}):
            values, _ = view.observe("claude", os.getpid(), self.start, self.sid)
        self.assertEqual([tuple(row) for row in values["model_quotas"]], [("fable", 42)])
        self.write(path, {"session_id": self.sid, "rate_limits": windows})
        with patch.object(usage_cache, "read", return_value={}):
            values, _ = view.observe("claude", os.getpid(), self.start, self.sid)
        self.assertEqual(values["model_quotas"], [])

    def test_the_cached_model_quota_beside_a_callback_is_only_a_fresh_one(self):
        # Review 1597-2 (11-13): the callback's 5h/7d took the cache's model windows without the
        # cache's age, so a 600-second-old `fable 70%` read as now. They stay beside the callback
        # only while the account cache calls itself fresh (180 s, the rule Fleet shows it by).
        import time
        from tools.fleet import session_panel
        from tools.fleet.collectors import usage_api
        self.quota.stop()
        credential = self.root / "claude/.credentials.json"
        credential.parent.mkdir(parents=True, exist_ok=True)
        credential.write_text(json.dumps({"claudeAiOauth": {"accessToken": "synthetic-A"}}))
        self.write(self.root / "claude/.statusline" / (self.sid + ".json"),
                   {"session_id": self.sid, "pid": os.getpid(), "proc_start": self.start,
                    "rate_limits": {"five_hour": {"used_percentage": 11},
                                    "seven_day": {"used_percentage": 22}}})
        with patch.dict(os.environ, {"FLEET_USAGE_STATE_DIR": str(self.root / "usage")}):
            generation = usage_api._credential().generation
            rows = {}
            for age in (0, 181, 600, 899, 901):
                now = time.time()
                usage_cache._write("claude", {"rl_5h": 99, "rl_7d": 99, "rl_ms": [["fable", 70]]},
                                   now - age, now - age, credential_generation=generation)
                self.assertEqual(usage_cache.read("claude")["freshness"],
                                 "fresh" if age <= 180 else "stale" if age <= 900 else "unknown")
                values, _ = view.observe("claude", os.getpid(), self.start, self.sid)
                rows[age] = "".join(text for text, _key in session_panel.quota_row(values))
            self.assertEqual(rows, {0: "5h 11% │ 7d 22% │ fable 70%", 181: "5h 11% │ 7d 22%",
                                    600: "5h 11% │ 7d 22%", 899: "5h 11% │ 7d 22%",
                                    901: "5h 11% │ 7d 22%"})
            # Another credential's cache stays out, fresh or not.
            now = time.time()
            usage_cache._write("claude", {"rl_ms": [["fable", 70]]}, now, now, credential_generation=generation)
            credential.write_text(json.dumps({"claudeAiOauth": {"accessToken": "synthetic-B"}}))
            values, _ = view.observe("claude", os.getpid(), self.start, self.sid)
            self.assertEqual(values["model_quotas"], [])

    def test_changed_process_birth_yields_no_other_session_values(self):
        self.assertEqual(view.observe("claude", os.getpid(), self.start + "0", self.sid), ({}, []))


if __name__ == "__main__": unittest.main()
