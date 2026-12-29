"""Sync-status collection and its pinned Fleet warning.

Fixtures reuse the field names and value shapes the two OneDrive wrappers write
(``key=value`` files of ``job state run_id started_at updated_at last_success_at
consecutive_skips stale alert alert_file detail``). Nothing here touches a real NAS or remote.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import json
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from tools.fleet import config, details
from tools.fleet.collectors import sync_status
from tools.fleet.explorer import chrome, live
from tools.fleet.explorer.grid import CellGrid
from tools.fleet.explorer.state import NavState
from tools.fleet.tests import explorer_fixture as ef

NOW = 1730000000.0


def status_text(job, **over):
    fields = {"job": job, "state": "ok", "run_id": "276038.1730000000.20399",
              "started_at": "1730000000", "updated_at": "1730000000",
              "last_success_at": "1730000000", "consecutive_skips": "0", "stale": "0",
              "alert": "cleared", "alert_file": "onedrive:fixture-project/_SYNC_ALERT.txt",
              "detail": "정상 완료 (elapsed=0s)"}
    fields.update({key: str(value) for key, value in over.items()})
    return "".join(f"{key}={value}\n" for key, value in fields.items())


class _Home(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.status = self.root / "status"
        self.status.mkdir()
        self.xdg = self.root / "xdg"
        patcher = mock.patch.dict(os.environ, {
            "XDG_CONFIG_HOME": str(self.xdg), "FLEET_NOW_LANG": "en", "HOME": str(self.root)})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("FLEET_SYNC_STATUS_DIR", None)

    def write_config(self, value):
        (self.xdg / "hearting").mkdir(parents=True, exist_ok=True)
        text = value if isinstance(value, str) else json.dumps(value)
        (self.xdg / "hearting" / "fleet.json").write_text(text, encoding="utf-8")

    def put(self, job, **over):
        (self.status / (job + ".status")).write_text(status_text(job, **over), encoding="utf-8")

    def setting(self, jobs=None):
        return {"state": "configured", "dir": str(self.status), "jobs": jobs or {}}

    def levels(self, jobs=None, now=NOW):
        result = sync_status.collect(self.setting(jobs), now)
        return result, {row["job"]: row["level"] for row in result["jobs"]}


class CollectTest(_Home):
    def test_each_wrapper_state_gets_its_level(self):
        self.put("ok-job")
        self.put("running-job", state="running", stale=0)
        self.put("stalled-job", state="running", stale=1, alert="publish-failed",
                 detail="running-over-interval")
        self.put("failed-job", state="failed", alert="published")
        self.put("alertfailed-job", state="alert-failed", alert="publish-failed")
        self.put("unknown-job", state="unknown")
        self.put("recovered-job", state="ok", recovered=1, alert="cleared")
        self.put("left-job", state="ok", alert="clear-failed")
        result, levels = self.levels()
        self.assertEqual(result["state"], "success")
        self.assertEqual(levels, {
            "ok-job": "none", "running-job": "running", "stalled-job": "alert",
            "failed-job": "alert", "alertfailed-job": "alert", "unknown-job": "alert",
            "recovered-job": "none", "left-job": "warn"})
        counts = sync_status.summarize(result["jobs"])
        self.assertEqual(counts, {"ok": 2, "running": 1, "warn": 5, "unobserved": 0, "paused": 0})
        stalled = next(row for row in result["jobs"] if row["job"] == "stalled-job")
        self.assertEqual((stalled["alert"], stalled["started_at"], stalled["last_observed_at"]),
                         ("publish-failed", 1730000000, 1730000000))

    def test_gap_past_two_intervals_plus_grace(self):
        self.put("bisync-fixture", updated_at=1730000000)
        edge = NOW + 2 * 600 + 300
        _, levels = self.levels({"bisync-fixture": {"interval_seconds": 600, "scheduled": True}}, now=edge)
        self.assertEqual(levels["bisync-fixture"], "none")
        _, levels = self.levels({"bisync-fixture": {"interval_seconds": 600, "scheduled": True}}, now=edge + 1)
        self.assertEqual(levels["bisync-fixture"], "gap")

    def test_scheduled_job_without_file_is_unobserved_and_paused_only_when_off(self):
        self.put("bisync-fixture")
        on = {"artifact-backup": {"interval_seconds": 10800, "scheduled": True}}
        result, levels = self.levels(on)
        self.assertEqual(levels, {"bisync-fixture": "none", "artifact-backup": "unobserved"})
        missing = next(row for row in result["jobs"] if row["job"] == "artifact-backup")
        self.assertIsNone(missing["last_observed_at"])
        self.assertEqual(sync_status.worst(result["jobs"])[0]["job"], "artifact-backup")
        # (b) switched off on purpose: shown as paused, never a warning
        off = {"artifact-backup": {"interval_seconds": 10800, "scheduled": False}}
        result, levels = self.levels(off)
        self.assertEqual(levels["artifact-backup"], "paused")
        self.assertEqual(sync_status.worst(result["jobs"]), (None, 0))
        # (c) switched off, an old clean file exists (not refreshed for over 2 intervals + grace):
        # paused, not a gap, with its last observation kept
        old = int(NOW) - 100000
        self.put("artifact-backup", updated_at=old)
        result, levels = self.levels(off)
        self.assertEqual(levels["artifact-backup"], "paused")
        row = next(row for row in result["jobs"] if row["job"] == "artifact-backup")
        self.assertEqual(row["last_observed_at"], old)
        self.assertNotIn("scheduled_mismatch", row)
        # unspecified `scheduled` counts as scheduled
        _, levels = self.levels({"gone": {"interval_seconds": 60}})
        self.assertEqual(levels["gone"], "unobserved")

    def test_switched_off_job_that_is_really_running_is_judged_normally(self):
        off = {"artifact-backup": {"interval_seconds": 600, "scheduled": False}}
        edge = int(NOW) - (2 * 600 + sync_status.GRACE_SECONDS)
        # (a) recently refreshed + stalled: the stall is an alert, flagged as a mismatch with the setting
        self.put("artifact-backup", state="running", stale=1, alert="publish-failed", updated_at=int(NOW) - 60)
        result, levels = self.levels(off)
        self.assertEqual(levels["artifact-backup"], "alert")
        row = result["jobs"][0]
        self.assertTrue(row["scheduled_mismatch"])
        self.assertEqual(sync_status.worst(result["jobs"])[0]["job"], "artifact-backup")
        # the edge of "recent" counts as running, one second older is paused again
        self.put("artifact-backup", state="failed", updated_at=edge)
        self.assertEqual(self.levels(off)[1]["artifact-backup"], "alert")
        self.put("artifact-backup", state="ok", updated_at=edge - 1)
        result, levels = self.levels(off)
        self.assertEqual(levels["artifact-backup"], "paused")
        self.assertNotIn("scheduled_mismatch", result["jobs"][0])
        # (b) an old "running" record without a stall is only a job left off
        self.put("artifact-backup", state="running", stale=0, updated_at=int(NOW) - 100000)
        result, levels = self.levels(off)
        self.assertEqual(levels["artifact-backup"], "paused")
        self.assertEqual(sync_status.worst(result["jobs"]), (None, 0))
        # a healthy refreshed job left off is simply running/ok, still flagged
        self.put("artifact-backup", state="ok", updated_at=int(NOW) - 60)
        result, levels = self.levels(off)
        self.assertEqual(levels["artifact-backup"], "none")
        self.assertTrue(result["jobs"][0]["scheduled_mismatch"])
        # no interval: 3600 s default window
        nointerval = {"artifact-backup": {"scheduled": False}}
        self.put("artifact-backup", state="ok", updated_at=int(NOW) - (2 * 3600 + sync_status.GRACE_SECONDS))
        self.assertEqual(self.levels(nointerval)[1]["artifact-backup"], "none")
        self.put("artifact-backup", state="ok", updated_at=int(NOW) - (2 * 3600 + sync_status.GRACE_SECONDS + 1))
        self.assertEqual(self.levels(nointerval)[1]["artifact-backup"], "paused")

    def test_switched_off_job_keeps_the_warning_its_old_record_holds(self):
        off = {"artifact-backup": {"interval_seconds": 600, "scheduled": False}}
        old = int(NOW) - 100000

        def judged(**over):
            self.put("artifact-backup", updated_at=old, **over)
            result, _ = self.levels(off)
            row = result["jobs"][0]
            self.assertFalse(row["scheduled"])      # still readable as switched off
            self.assertNotIn("scheduled_mismatch", row)
            return row["level"], sync_status.summarize(result["jobs"])
        warned = {"ok": 0, "running": 0, "warn": 1, "unobserved": 0, "paused": 0}
        quiet = {"ok": 0, "running": 0, "warn": 0, "unobserved": 0, "paused": 1}
        for state in ("failed", "alert-failed", "unknown"):
            self.assertEqual(judged(state=state), ("alert", warned), state)
        self.assertEqual(judged(state="running", stale=1), ("alert", warned))
        self.assertEqual(judged(state="ok", alert="clear-failed"), ("warn", warned))
        self.assertEqual(judged(state="ok"), ("paused", quiet))
        os.unlink(self.status / "artifact-backup.status")
        self.assertEqual(self.levels(off)[1], {"artifact-backup": "paused"})     # no status file
        (self.status / "artifact-backup.status").write_text("not a status file\n", encoding="utf-8")
        self.assertEqual(self.levels(off)[1], {"artifact-backup": "paused"})     # nothing written to read

    def test_links_oversize_and_broken_files_are_unreadable_not_fine(self):
        real = self.root / "real.status"
        real.write_text(status_text("linked"), encoding="utf-8")
        os.symlink(real, self.status / "linked.status")
        (self.status / "big.status").write_text("state=ok\n" + "x=" * sync_status.MAX_BYTES, encoding="utf-8")
        (self.status / "broken.status").write_text("not a status file\n", encoding="utf-8")
        (self.status / "badstate.status").write_text("state=weird\n", encoding="utf-8")
        _, levels = self.levels()
        self.assertEqual(set(levels.values()), {"unreadable"})
        self.assertEqual(set(levels), {"linked", "big", "broken", "badstate"})

    def test_unreadable_directory_is_a_failed_read(self):
        result = sync_status.collect({"state": "configured", "dir": str(self.root / "nope"),
                                      "jobs": {"artifact-backup": {"interval_seconds": 1, "scheduled": True}}}, NOW)
        self.assertEqual(result["state"], "failed")
        self.assertEqual([row["level"] for row in result["jobs"]], ["unreadable"])

    def test_time_budget_leaves_the_rest_unreadable_not_fine(self):
        for name in ("a-job", "b-job", "c-job"):
            self.put(name)
        ticks = [0, 0, 0, 0, 0] + [9]       # deadline, three directory entries, first job: in time; then over
        calls = []

        def clock():
            calls.append(1)
            return ticks[min(len(calls), len(ticks)) - 1]
        result = sync_status.collect(self.setting(), NOW, clock=clock, budget=1.0)
        rows = {row["job"]: row for row in result["jobs"]}
        self.assertEqual(rows["a-job"]["level"], "none")
        for name in ("b-job", "c-job"):
            self.assertEqual((rows[name]["level"], rows[name]["reason"]), ("unreadable", "time-budget"))

    def test_time_budget_ending_the_directory_read_is_a_failed_read(self):
        self.put("a-job")
        ticks = [0, 9]
        calls = []

        def clock():
            calls.append(1)
            return ticks[min(len(calls), len(ticks)) - 1]
        result = sync_status.collect(self.setting({"a-job": {"interval_seconds": 60, "scheduled": True}}), NOW,
                                     clock=clock, budget=1.0)
        self.assertEqual((result["state"], result["reason"]), ("failed", "time-budget"))
        self.assertEqual([(r["job"], r["level"]) for r in result["jobs"]], [("a-job", "unreadable")])

    def test_job_names_past_the_limit_are_counted_not_silently_dropped(self):
        specs = {"j%02d" % i: {"interval_seconds": 60, "scheduled": True} for i in range(sync_status.MAX_JOBS + 2)}
        result = sync_status.collect(self.setting(specs), NOW)
        self.assertEqual(len(result["jobs"]), sync_status.MAX_JOBS)
        self.assertEqual(result["truncated"], 2)
        self.assertNotIn("truncated", sync_status.collect(self.setting({"only": {"scheduled": True}}), NOW))

    def test_unconfigured_and_invalid_read_nothing(self):
        for setting, state in (({"state": "unconfigured"}, "unconfigured"),
                               ({"state": "invalid", "reason": "x"}, "invalid")):
            with mock.patch.object(sync_status.os, "scandir", side_effect=AssertionError("read")):
                result = sync_status.collect(setting, NOW)
            self.assertEqual((result["state"], result["jobs"]), (state, []))

    def test_unknown_keys_ignored_detail_truncated_nothing_written(self):
        self.put("bisync-fixture", detail="d" * 500, surprise="1")
        before = sorted(p.name for p in self.status.iterdir())
        result, _ = self.levels()
        self.assertEqual(len(result["jobs"][0]["detail"]), sync_status.DETAIL_LIMIT)
        self.assertNotIn("surprise", result["jobs"][0])
        self.assertEqual(before, sorted(p.name for p in self.status.iterdir()))

    def test_severity_order_and_other_count(self):
        self.put("a-left", state="ok", alert="clear-failed")
        self.put("b-stalled", state="running", stale=1)
        result, _ = self.levels({"c-missing": {"interval_seconds": 60, "scheduled": True}})
        worst, others = sync_status.worst(result["jobs"])
        self.assertEqual((worst["job"], others), ("b-stalled", 2))


class SettingTest(_Home):
    def test_unconfigured_without_a_key(self):
        self.write_config({"title_language": "auto"})
        self.assertEqual(config.sync_status_setting(), {"state": "unconfigured"})

    def test_valid_setting_survives_a_bad_title_language(self):
        self.write_config({"title_language": "no 123 good", "sync_status_dir": str(self.status),
                           "sync_status_jobs": {"artifact-backup": {"interval_seconds": 10800,
                                                                    "scheduled": False}}})
        setting = config.sync_status_setting()
        self.assertEqual(setting["state"], "configured")
        self.assertEqual(setting["jobs"]["artifact-backup"], {"interval_seconds": 10800, "scheduled": False})
        self.assertEqual(config.title_language(), "auto")

    def test_bad_sync_keys_never_change_the_title_language(self):
        for bad in ({"sync_status_dir": "relative/path"}, {"sync_status_dir": 5},
                    {"sync_status_dir": str(self.status), "sync_status_jobs": []},
                    {"sync_status_dir": str(self.status),
                     "sync_status_jobs": {"x": {"interval_seconds": 0}}},
                    {"sync_status_dir": str(self.status),
                     "sync_status_jobs": {"x": {"scheduled": "yes"}}},
                    {"sync_status_dir": str(self.status),
                     "sync_status_jobs": {"../x": {"scheduled": True}}}):
            self.write_config(dict(bad, title_language="Korean"))
            self.assertEqual(config.sync_status_setting()["state"], "invalid", bad)
            self.assertEqual(config.title_language(), "Korean")

    def test_json_error_link_and_relative_xdg_are_invalid_not_raised(self):
        self.write_config("{not json")
        self.assertEqual(config.sync_status_setting()["state"], "invalid")
        (self.xdg / "hearting" / "fleet.json").unlink()
        real = self.root / "real.json"
        real.write_text("{}", encoding="utf-8")
        os.symlink(real, self.xdg / "hearting" / "fleet.json")
        self.assertEqual(config.sync_status_setting()["state"], "invalid")
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": "relative"}):
            self.assertEqual(config.sync_status_setting()["state"], "invalid")

    def test_env_dir_wins_over_the_file(self):
        self.write_config({"sync_status_dir": "/elsewhere"})
        with mock.patch.dict(os.environ, {"FLEET_SYNC_STATUS_DIR": str(self.status)}):
            self.assertEqual(config.sync_status_setting()["dir"], str(self.status))
        with mock.patch.dict(os.environ, {"FLEET_SYNC_STATUS_DIR": "relative"}):
            self.assertEqual(config.sync_status_setting()["state"], "invalid")


class ScreenTest(_Home):
    """One sync warning on the pinned row (``height - 3``) and the SYSTEM row counts."""

    def model(self, observation, events=None):
        snapshot, hosts = ef.demo_snapshot(NOW)
        view = types.SimpleNamespace(**{name: getattr(snapshot, name) for name in snapshot.__dataclass_fields__})
        view.compute_hosts = hosts
        view.observations = dict(view.observations or {})
        if observation is not None:
            view.observations["optional:sync"] = observation
        vm = live.build_view_model(view, now=NOW)
        return vm if events is None else vm.with_updates(events=events)

    def rows(self, vm, view="OVERVIEW", height=40):
        grid = CellGrid(200, height)
        chrome.draw_chrome(grid, vm, NavState(view=view))
        return ["".join(cell[0] for cell in row) for row in grid.cells]

    def observation(self, jobs=None, now=NOW, **over):
        setting = self.setting(jobs)
        return dict(sync_status.collect(setting, now), **over)

    def news(self, text):
        return [["12:00", "t", "src", "kind", "k", text]]

    def test_stalled_job_stays_pinned_over_newer_news(self):
        self.put("artifact-backup", state="running", stale=1, alert="publish-failed",
                 started_at=1729990000, updated_at=1729999940)
        vm = self.model(self.observation())
        for events in (None, self.news("brand new feed item")):
            if events:
                vm = vm.with_updates(events=events)
            line = self.rows(vm)[-3]
            self.assertIn("sync artifact-backup stalled", line)
            self.assertIn("alert publish failed", line)
            self.assertIn("started", line)
            self.assertIn("last seen", line)
        self.assertNotIn("brand new feed item", self.rows(vm)[-3])
        self.assertEqual(vm.system["sync_alert"]["level"], "alert")

    def test_recovery_releases_the_row_and_the_news_returns(self):
        self.put("artifact-backup", state="running", stale=1, alert="publish-failed")
        stalled = self.model(self.observation(), self.news("news after stall"))
        self.assertIn("stalled", self.rows(stalled)[-3])
        self.put("artifact-backup", state="ok", recovered=1, alert="cleared")
        healed = self.model(self.observation(), self.news("news after stall"))
        self.assertNotIn("sync_alert", healed.system)
        line = self.rows(healed)[-3]
        self.assertNotIn("stalled", line)
        self.assertIn("news after stall", line)

    def test_failed_read_says_so_and_keeps_the_last_seen_time(self):
        self.put("artifact-backup")
        good = self.observation()
        def held(observation):
            snapshot = types.SimpleNamespace(observations={"optional:sync": observation},
                                             sessions=[], memory=None)
            return details.DetailSnapshot("key", snapshot)
        failed = {"state": "failed", "jobs": [], "observed_at": NOW + 600}
        merged = details.retain_optional_last_good(held(good), held(failed)).snapshot
        kept = merged.observations["optional:sync"]
        self.assertTrue(kept["last_good"])
        self.assertEqual(kept["last_good_observed_at"], NOW)
        self.assertEqual(len(kept["jobs"]), 1)
        vm = self.model(kept)
        line = self.rows(vm)[-3]
        self.assertIn("sync status read failed", line)
        self.assertIn("last seen", line)
        self.assertNotIn("stalled", line)
        self.assertEqual(vm.system["sync_alert"]["kind"], "read_failed")
        self.assertIn("status unread", self.rows(vm, "SYSTEM")[-1])

    def test_failed_read_without_a_last_good_says_never_observed(self):
        vm = self.model({"state": "failed", "jobs": [], "observed_at": NOW})
        line = self.rows(vm)[-3]
        self.assertIn("sync status read failed", line)
        self.assertIn("never observed", line)

    def test_unobserved_scheduled_job_is_pinned_and_paused_is_not(self):
        self.put("bisync-fixture")
        on = self.observation({"artifact-backup": {"interval_seconds": 10800, "scheduled": True}})
        vm = self.model(on, self.news("later news"))
        line = self.rows(vm)[-3]
        self.assertIn("sync artifact-backup unobserved", line)
        self.assertIn("never observed", line)
        off = self.observation({"artifact-backup": {"interval_seconds": 10800, "scheduled": False}})
        vm = self.model(off, self.news("later news"))
        self.assertNotIn("sync_alert", vm.system)
        self.assertIn("later news", self.rows(vm)[-3])
        status = self.rows(vm, "SYSTEM")[-1]
        self.assertIn("sync ok 1 / paused 1", status)

    def test_paused_job_shows_its_last_observation_or_that_there_is_none(self):
        off = {"artifact-backup": {"interval_seconds": 10800, "scheduled": False}}
        status = self.rows(self.model(self.observation(off)), "SYSTEM")[-1]
        self.assertIn("paused 1 (never observed)", status)
        self.put("artifact-backup", updated_at=1729890000)   # older than 2 intervals + grace: still paused
        vm = self.model(self.observation(off))
        status = self.rows(vm, "SYSTEM")[-1]
        self.assertIn("paused 1 (last seen ", status)
        self.assertNotIn("never observed", status)
        self.assertNotIn("sync_alert", vm.system)       # a gap alone is not a warning on a job left off

    def test_switched_off_but_running_stall_is_pinned_and_marked_on_the_system_row(self):
        off = {"artifact-backup": {"interval_seconds": 10800, "scheduled": False}}
        self.put("artifact-backup", state="running", stale=1, alert="publish-failed",
                 started_at=1729990000, updated_at=1729999940)
        vm = self.model(self.observation(off), self.news("later news"))
        self.assertIn("sync artifact-backup stalled", self.rows(vm)[-3])
        self.assertEqual(vm.system["sync_alert"]["level"], "alert")
        self.assertEqual(vm.system["sync"]["mismatch"], 1)
        status = self.rows(vm, "SYSTEM")[-1]
        self.assertIn("set to unscheduled but running 1", status)
        self.assertNotIn("paused", status)
        # a stale record on the same job left off stays pinned, no longer counted as running
        self.put("artifact-backup", state="running", stale=1, updated_at=1729500000)
        vm = self.model(self.observation(off), self.news("later news"))
        self.assertIn("sync artifact-backup stalled", self.rows(vm)[-3])
        self.assertIs(vm.system["sync"]["jobs"][0]["scheduled"], False)
        status = self.rows(vm, "SYSTEM")[-1]
        self.assertIn("sync warning 1", status)
        self.assertNotIn("unscheduled", status)
        self.assertNotIn("paused", status)

    def test_time_budget_and_truncated_names_reach_the_screen(self):
        self.put("a-job")
        observation = self.observation()
        observation["truncated"] = 3
        vm = self.model(observation)
        self.assertIn("3 jobs not shown", self.rows(vm, "SYSTEM")[-1])
        stuck = dict(self.observation({"b-job": {"interval_seconds": 60, "scheduled": True}}))
        stuck["jobs"] = [dict(row, level="unreadable", reason="time-budget") for row in stuck["jobs"]]
        line = self.rows(self.model(stuck))[-3]
        self.assertIn("status not read in time", line)

    def test_running_counts_apart_from_warnings(self):
        self.put("bisync-fixture", state="running", stale=0)
        self.put("bisync-second")
        self.put("artifact-backup", state="failed")
        vm = self.model(self.observation())
        status = self.rows(vm, "SYSTEM")[-1]
        self.assertIn("sync ok 1 / running 1 / warning 1", status)
        self.assertEqual(vm.system["sync"]["counts"]["running"], 1)
        # a running job alone raises no warning
        os.unlink(self.status / "artifact-backup.status")
        vm = self.model(self.observation())
        self.assertNotIn("sync_alert", vm.system)

    def test_no_setting_shows_nothing(self):
        vm = self.model({"state": "unconfigured", "jobs": [], "observed_at": NOW}, self.news("plain news"))
        self.assertNotIn("sync", vm.system)
        self.assertIn("plain news", self.rows(vm)[-3])
        self.assertNotIn(" sync ", self.rows(vm, "SYSTEM")[-1])

    def test_invalid_setting_is_a_visible_warning(self):
        vm = self.model({"state": "invalid", "jobs": [], "observed_at": NOW, "reason": "x"})
        self.assertIn("sync status setting is invalid", self.rows(vm)[-3])


if __name__ == "__main__":
    unittest.main()
