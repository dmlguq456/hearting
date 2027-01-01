#!/usr/bin/env python3
"""Tests for `experiment_catalog.py`: the project experiment catalog and the read-only status.

Every fixture lives in a `TemporaryDirectory` with its own HOME and without `AGENT_ARTIFACT_ROOT`;
no real artifact root is read.  Public run records are produced by the real `resource_progress`
writer so a change to their shape breaks these tests rather than the status.  The model, tmux, and
the network are never used.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import hashlib
import importlib.util
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import artifact_admission as admission  # noqa: E402
import artifact_history as H  # noqa: E402
import experiment_board as BOARD  # noqa: E402
import experiment_catalog as E  # noqa: E402
import resource_progress as rp  # noqa: E402

SCRIPT = Path(E.__file__).resolve()
NOW = 1_790_000_000.0
METRIC = {"key": "wer", "unit": "%", "direction": "min", "split": "validation", "scoring": "Letters Dev, given lines"}
FIXED = {"kind": "fixed", "label": "small", "value": 20.25, "split": "validation", "scoring": "Letters Dev, given lines"}


def group_spec(**over):
    spec = {"display_name": "가상 모델 개선", "goal": "Letters Dev에서 wide WER이 small 20.25%보다 낮은가",
            "metric": dict(METRIC), "target": dict(FIXED), "status": "running"}
    spec.update(over)
    return spec


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def tree_digests(folder):
    return {p.name: digest(p) for p in sorted(Path(folder).glob("*.json"))}


def clean_env(home, **extra):
    env = {k: v for k, v in os.environ.items() if k != "AGENT_ARTIFACT_ROOT"}
    env["HOME"] = str(home)
    env.update(extra)
    return env


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.home = self.base / "home"
        self.home.mkdir()
        old = {k: os.environ.get(k) for k in ("HOME", "AGENT_ARTIFACT_ROOT")}
        os.environ["HOME"] = str(self.home)
        os.environ.pop("AGENT_ARTIFACT_ROOT", None)

        def restore():
            for key, value in old.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        self.addCleanup(restore)

    def make_root(self, name="proj", parent="a", identity=True):
        root = self.base / parent / name / ".agent_reports"
        root.mkdir(parents=True)
        if identity:
            admission.ensure_root_identity(root)
        return root

    def register(self, root, spec, now=NOW):
        return E.run_write(root, lambda ctx: E.op_register(ctx, spec), now=now)

    def write_run(self, root, run_id, *, status="running", started=NOW - 3600, at=NOW - 180, eta=1800.0,
                  reached=12, total=40, unit="epoch", series=None, key="wer", stagnation=None,
                  split="validation", rows=None, ended=None):
        series = {"wer": [(10, 21.0), (12, 20.4)]} if series is None else series
        samples = [{"split": split, "epoch": epoch, "metrics": {name: value}}
                   for name, points in series.items() for epoch, value in points]
        summary = rp.metric_summary(samples, decision_metric=key, direction="min")
        observation = {"reached": reached, "total": total, "unit": unit, "eta_seconds": eta, "at": at,
                       "summary": summary, "stagnation": stagnation}
        run = {"run_id": run_id, "status": status, "started_at": started, "decision_metric": key}
        record = rp.public_run_record(run, status=status, observation=observation, metrics=[], started_at=started,
                                      ended_at=ended)
        if rows is not None:
            record["rows"] = rows
        self.assertIsNotNone(rp.write_public_run_record(root, run_id, record))

    def cond(self, status_doc, name):
        for group in status_doc["groups"]:
            for row in group["conditions"]:
                if row["display_name"] == name:
                    return row
        raise AssertionError(f"condition {name!r} not in status")

    def ids(self, result):
        return [row["id"] for row in result["result"]["conditions"]]

    def two_conditions(self, root, **group_over):
        spec = {"groups": [group_spec(**group_over)],
                "conditions": [
                    {"display_name": "12px 이하 작은 글자 유지", "group": "가상 모델 개선",
                     "refs": {"runs": [{"run_id": "run-a"}]}},
                    {"display_name": "작은 글자 제외", "group": "가상 모델 개선",
                     "refs": {"runs": [{"run_id": "run-b"}]}}]}
        return self.register(root, spec)


class LiveEpochHistory(Base):
    def test_live_records_keep_common_epochs_and_scored_results_take_precedence(self):
        root = self.make_root()
        self.two_conditions(root)
        self.write_run(root, "run-a", series={"wer": [(n, float(n)) for n in range(1, 5)]})
        self.write_run(root, "run-b", series={"wer": [(n, float(n + 10)) for n in range(1, 4)]})
        status = E.status(root, now=NOW)
        metric = group_spec()["metric"]
        a = self.cond(status, "12px 이하 작은 글자 유지")
        b = self.cond(status, "작은 글자 제외")
        self.assertEqual([x["epoch"] for x in E._table_values(a, metric)], [1, 2, 3, 4])
        self.assertEqual([x["epoch"] for x in E._table_values(b, metric)], [1, 2, 3])
        a["results"] = [{"epoch": 9, "value": 99, "metric": metric, "measured_on": "가상 평가 A"}]
        self.assertEqual([x["epoch"] for x in E._table_values(a, metric)], [9])

    def test_a_training_run_still_observed_comes_before_a_later_run_that_ended(self):
        root = self.make_root()
        self.register(root, {"groups": [group_spec()], "conditions": [
            {"display_name": "가", "group": "가상 모델 개선",
             "refs": {"runs": [{"run_id": "train"}, {"run_id": "score", "row_id": "run"}]}}]})
        self.write_run(root, "score", status="finished", started=NOW - 600, ended=NOW - 300, series={})
        self.write_run(root, "train", started=NOW - 9000, at=NOW - 60)
        row = self.cond(E.status(root, now=NOW), "가")
        self.assertEqual((row["current_run"]["run_id"], row["run_status"], row["latest"]["epoch"]), ("train", "running", 12))
        self.write_run(root, "train", started=NOW - 9000, at=NOW - 7200)      # its record only never learned that it stopped
        self.assertEqual(self.cond(E.status(root, now=NOW), "가")["current_run"]["run_id"], "score")

    def test_existing_scored_column_priorities_remain(self):
        def points(values):
            return {(0, float(n), ""): {} for n in values}
        cells = {"control": points([10, 20, 30, 46, 47, 48, 49, 50]),
                 "other": points(range(20, 31)), "a": points([5, 10]), "b": points([5, 10])}
        self.assertEqual([c[1] for c in E._columns(cells, "control")], [10, 20, 30, 50])

    def test_history_uses_common_multiples_and_latest(self):
        def history(last):
            samples = [{"split": "valid", "epoch": n, "metrics": {"wer": float(n)}}
                       for n in range(1, last + 1)]
            return [p[0] for p in rp.metric_summary(samples)["history_metrics"]["wer"]]
        a, b = history(75), history(79)
        self.assertTrue(set(range(5, 76, 5)).issubset(set(a) & set(b)))
        self.assertEqual((a[-1], b[-1]), (75, 79))
        self.assertLessEqual(max(len(history(n)) for n in (20, 21, 50, 200, 999)), 21)   # a record of many metrics keeps them

    def test_equal_priority_columns_cover_the_run(self):
        cells = {"a": {(0, float(n), ""): {} for n in range(1, 51)}}
        self.assertEqual([c[1] for c in E._columns(cells)], [13, 25, 38, 50])

    def test_record_budget_discards_history_first(self):
        samples = [{"split": "valid", "epoch": n, "metrics": {"wer": float(n)}} for n in range(1, 5)]
        summary = rp.metric_summary(samples, decision_metric="wer")
        record = rp.public_run_record({"run_id": "small"}, observation={"summary": summary})
        self.assertIn("history_metrics", record["metric_summary"])
        record["extra"] = "x" * 15000
        for name in range(16):
            record["metric_summary"]["history_metrics"][str(name)] = [[n, float(n)] for n in range(32)]
        compacted = rp._compact_public_record(record)
        self.assertNotIn("history_metrics", compacted["metric_summary"])
        self.assertLessEqual(rp._encoded_size(compacted), rp.MAX_PUBLIC_RUN_RECORD_WRITE_BYTES)


class ScoredBesideItsTraining(Base):
    """A training run and the run that scores its checkpoints, linked to one condition (2027-01-01: the
    scored epochs were recorded while the table said the condition had no value yet; the numbers are invented)."""
    SCORED = {"wer": [(10, 41.3), (20, 36.5), (45, 29.4)]}

    def linked(self, *more, name="proj"):
        root = self.make_root(name)
        self.register(root, {"groups": [group_spec(target=None)], "conditions": [
            {"display_name": "학습", "group": "가상 모델 개선",
             "refs": {"runs": [{"run_id": "train"}, {"run_id": "score"}]}}, *more]})
        self.write_run(root, "train", started=NOW - 9000, at=NOW - 60, reached=46, total=50, key="loss",
                       series={"loss": [(45, 0.3), (46, 0.2)]})
        self.write_run(root, "score", started=NOW - 8000, at=NOW - 3000, reached=45, total=None, eta=None, series=self.SCORED)
        return root

    def table(self, root):
        return [line for line in E.render_leaderboard(E.status(root, now=NOW), None, "ko").splitlines() if line.startswith("|")]

    def result(self, root, *rows):
        E.run_write(root, lambda ctx: E.op_result(ctx, rows, "2026-12-31"), now=NOW + 1)

    def test_the_value_is_the_scoring_runs_and_the_progress_the_trainings(self):
        root = self.linked()
        row = self.cond(E.status(root, now=NOW), "학습")
        self.assertEqual((row["latest"]["key"], row["latest"]["value"], row["latest"]["epoch"]), ("wer", 29.4, 45))
        self.assertEqual((row["current_run"]["run_id"], row["run_status"], row["progress"]["reached"]), ("train", "running", 46))
        self.assertEqual(row["expected_at"], E._rfc3339(NOW - 60 + 1800))
        self.assertIn("| 41.30 | 36.50 | 29.40 |", self.table(root)[-1])

    def test_a_later_epoch_joins_the_results_measured_on_what_the_metric_says_and_a_written_one_stands(self):
        # METRIC's scoring is "Letters Dev, given lines": the data is one whole item of it, or it is other data.
        for tables, data in ((1, "Letters Dev"), (2, "가상 평가 A"), (2, "Letter"), (2, "L")):
            with self.subTest(data=data):
                root = self.linked({"display_name": "먼저 끝난 학습", "group": "가상 모델 개선"},
                                   {"display_name": "연결만", "group": "가상 모델 개선", "refs": {"runs": [{"run_id": "other"}]}},
                                   name=f"p-{len(data)}-{tables}")
                self.write_run(root, "other", series={"wer": [(45, 16.0)]})
                self.result(root, *(scored(*row, measured_on=data) for row in
                                    (("학습", 10, 25.0), ("학습", 20, 36.5), ("먼저 끝난 학습", 45, 17.0))))
                table = self.table(root)
                self.assertEqual(sum(line.startswith("|---") for line in table), tables)
                row = next(line for line in table if "**학습**" in line)
                self.assertIn("25.00", row)
                self.assertNotIn("41.30", "\n".join(table))
                self.assertEqual("29.40" in row, tables == 1)     # measured on something else: never beside the results

    def test_values_on_two_data_sets_a_metric_speaks_of_stay_two_tables(self):
        root = self.make_root()
        metric = {**METRIC, "scoring": "Letters Dev에서 문턱을 고르고 Eval에서 잼"}
        self.register(root, {"groups": [group_spec(metric=metric, target=None)],
                             "conditions": [{"display_name": "가", "group": "가상 모델 개선"}]})
        self.result(root, scored("가", 10, 11.0, measured_on="Letters Dev"), scored("가", 10, 44.0, measured_on="Eval"))
        text = "\n".join(self.table(root))
        self.assertIn("11.00", text)
        self.assertIn("44.00", text)

    def test_a_written_result_with_a_checkpoint_keeps_its_epoch_in_one_column(self):
        root = self.linked()
        self.result(root, scored("학습", 45, 30.0, measured_on="Letters Dev", checkpoint="epoch45.pt"))
        text = "\n".join(self.table(root))
        self.assertIn("30.00", text)
        self.assertNotIn("29.40", text)

    def test_a_run_that_has_the_groups_metric_itself_is_not_replaced(self):
        root = self.linked()
        self.write_run(root, "train", started=NOW - 9000, at=NOW - 60, series={"wer": [(46, 30.0)]})
        self.assertEqual(self.cond(E.status(root, now=NOW), "학습")["latest"]["value"], 30.0)


class NewestValue(Base):
    """A status line, a notice and the panel say the value the results table holds (2027-01-01: they read
    "no value yet" for conditions the table had values of).  Every number here is invented."""
    CONT, UTT = {"key": "WER", "unit": "%", "direction": "min", "split": "test", "scoring": "연속"}, {
        "key": "WER", "unit": "%", "direction": "min", "split": "test", "scoring": "발화별"}

    def project(self, *rows, runs=("train",), metric={"key": "L_se", "unit": "loss", "direction": "min"}, name="a"):
        root = self.make_root(name)
        self.register(root, {"groups": [group_spec(metric=metric,
                                                   target={"kind": "condition", "condition": "기준선"})],
                             "conditions": [{"display_name": "기준선", "group": "가상 모델 개선"},
                                            {"display_name": "실험", "group": "가상 모델 개선",
                                             "refs": {"runs": [{"run_id": r} for r in runs]}},
                                            {"display_name": "하나 더", "group": "가상 모델 개선"}]})
        for name, epoch, value, way, *data in rows:
            E.run_write(root, lambda ctx: E.op_result(ctx, [scored(name, epoch, value, metric=way, **(data[0] if data else {}))],
                                                      "2026-12-31"), now=NOW + 1)
        return root

    def line(self, root, name):
        return next(x for x in E.render_status(E.status(root, now=NOW), "ko").splitlines() if x.startswith(f"- {name} "))

    def test_a_written_result_is_the_newest_value_and_is_compared_the_same_way_at_the_same_epoch(self):
        root = self.project(("기준선", 12, 12.4, self.CONT), ("기준선", 12, 11.1, self.UTT), ("기준선", 24, 11.8, self.CONT),
                            ("실험", 8, 14.2, self.CONT), ("실험", 12, 12.5, self.CONT), ("실험", 12, 10.6, self.UTT),
                            ("하나 더", 4, 33.0, self.CONT))
        self.write_run(root, "train", key="Loss", reached=18, total=24, series={"Loss": [(18, 0.25)]})
        line = self.line(root, "실험")
        self.assertIn("진행 18/24 epoch · 최근 12.50%@12 (WER · 연속) · 기준선 12.40% 대비 +0.1%p", line)
        self.assertIn("최근 11.80%@24 (WER · 연속) · 비교 기준 조건", self.line(root, "기준선"))
        self.assertIn("기준선에는 같은 epoch의 값이 없음(epoch 12 · 24에 있음)", self.line(root, "하나 더"))
        rows = {r["name"]: r for r in BOARD.board(E.status(root, now=NOW))["groups"][0]["rows"]}
        self.assertEqual((rows["기준선"]["status"], BOARD.latest_text(rows["실험"], {"key": "L_se"}), BOARD.baseline_text(rows["실험"])),
                         ("ended", "12.50@12 (WER)", "기준선 12.40%@12"))
        self.write_run(root, "train", key="Loss", reached=19, total=24, series={"Loss": [(18, 0.25), (19, float("nan"))]})
        self.assertNotIn("12.50%", self.line(root, "실험"))             # a training that diverged since is the news

    def test_a_runs_later_value_of_the_groups_metric_is_newer_than_a_result(self):
        root = self.project(("실험", 10, 21.0, METRIC), metric=dict(METRIC))
        self.write_run(root, "train", series={"wer": [(10, 20.9), (12, 20.4)]})
        self.assertIn("최근 20.40%@12", self.line(root, "실험"))
        self.write_run(root, "train", series={"wer": [(10, 20.9)]})
        self.assertIn("최근 21.00%@10", self.line(root, "실험"))       # at one epoch the written one stands

    def test_so_is_one_in_a_group_that_declares_no_metric_or_another(self):
        for name, metric in (("none", None), ("another", {"key": "L_se", "unit": "loss", "direction": "min"})):
            with self.subTest(name):
                root = self.project(("실험", 10, 10.0, {"key": "SISNRi", "unit": "dB", "direction": "max"}), metric=metric, name=name)
                self.write_run(root, "train", key="SISNRi", series={"SISNRi": [(50, 19.0)]})
                self.assertIn("최근 19.00 (SISNRi)@50", self.line(root, "실험"))
                E.run_write(root, lambda ctx: E.op_result(ctx, [scored("실험", 10, 9.0, metric={"key": "SDRi", "unit": "dB", "direction": "max"},
                                                                       measured_at="2027-01-01")],
                                                          "2026-12-31"), now=NOW + 1)
                self.assertIn("최근 19.00 (SISNRi)@50", self.line(root, "실험"))     # beside a result in one more metric too

    def test_a_first_look_at_a_run_counts_in_a_group_without_a_metric(self):
        root = self.project(metric=None)
        live = rp.metric_summary([{"split": "validation", "epoch": 2, "metrics": {"SISNRi": 9.0}}])
        self.assertIn("최근 9.00 (SISNRi)@2", E.notice_line(E.describe_observation(root, "train", None, live, now=NOW), "ko"))

    def test_a_validation_value_is_not_taken_from_a_test_result(self):
        metric = {**METRIC, "split": "test"}
        root = self.project(("실험", 50, 18.0, metric), metric=metric)
        E.run_write(root, lambda ctx: E.op_link(ctx, "기준선", "run-ctl"), now=NOW + 1)
        self.write_run(root, "run-ctl", series={"wer": [(50, 15.0)]})
        comparison = self.cond(E.status(root, now=NOW), "실험")["comparison"]
        self.assertEqual((comparison["reason"], comparison["delta"]), ("split-not-observed", None))

    def test_a_result_says_its_own_split_and_unit_where_the_group_declares_others(self):
        root = self.project(("실험", 50, 12.0, {**METRIC, "split": "test"}), ("하나 더", 50, 3.2, {"key": "PESQ", "direction": "max"}),
                            metric=dict(METRIC))
        self.assertIn("최근 12.00%@50 (test)", self.line(root, "실험"))
        self.assertIn("최근 3.20@50 (PESQ", self.line(root, "하나 더"))
        self.assertEqual(rp._told_values({"latest": {"key": "PESQ", "value": 3.2, "epoch": 50, "metric": {"key": "PESQ"}},
                                          "metric_key": "wer", "metric_unit": "%"})["value"], "3.20@50")

    def test_a_newest_value_no_column_holds_is_said_under_the_table(self):
        # 2027-01-01: a control read well at its last column while it stood worse some epochs later.
        root = self.project(*(("기준선", epoch, value, self.CONT) for epoch, value in ((10, 40.0), (30, 35.0), (44, 45.5))),
                            *((name, epoch, 20.0, self.CONT) for name in ("실험", "하나 더") for epoch in (10, 30, 40, 50)))
        text = E.render_leaderboard(E.status(root, now=NOW), None, "ko")
        self.assertIn("| epoch 10 | 30 | 40 | 50 |", text)
        self.assertIn("\n- **표에 없는 시점의 가장 새 값** · 기준선: epoch 44에서 45.50\n", text + "\n")
        E.run_write(root, lambda ctx: E.op_result(ctx, [scored("기준선", 47, None, metric=self.CONT, note="못 잼"),
                                                        scored("실험", 50, 5.0, metric=self.CONT, checkpoint="avg.pt")], "2026-12-31"), now=NOW + 1)
        text = E.render_leaderboard(E.status(root, now=NOW), None, "ko")     # a later one not measured is no value,
        self.assertIn("\n- **표에 없는 시점의 가장 새 값** · 기준선: epoch 44에서 45.50\n", text + "\n")   # nor another of a shown epoch

    def test_other_data_is_no_difference(self):
        root = self.project(("기준선", 12, 12.4, self.CONT, {"measured_on": "다른 회의"}), ("실험", 12, 12.5, self.CONT))
        comparison = self.cond(E.status(root, now=NOW), "실험")["comparison"]
        self.assertEqual((comparison["state"], comparison["reason"], comparison["delta"]), ("not-comparable", "data-mismatch", None))

    def test_a_notice_of_the_training_says_it_too(self):
        root = self.project(("기준선", 12, 12.4, self.CONT), ("실험", 12, 12.5, self.CONT))
        summary = rp.metric_summary([{"split": "validation", "epoch": 18, "metrics": {"Loss": 0.25}}])
        info = E.describe_observation(root, "train", None, summary, now=NOW)
        self.assertIn("최근 12.50%@12 (WER · 연속); 기준선 12.40% 대비 +0.1%p", E.notice_line(info, "ko"))
        self.assertIsNone(info["decision_point"])                     # when this run has news is still its own
        with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "Korean"}):
            head = rp._run_headline({"run_id": "train", "status": "running"}, "checkpoint",
                                    {"elapsed_seconds": 7200, "summary": summary}, {"info": info})
            self.assertTrue(head.endswith("— WER 12.50%@12(가장 좋은 값 12.50%@12)."), head)
            summary = rp.metric_summary([{"split": "validation", "epoch": 19, "metrics": {"Loss": float("nan")}}])
            info = E.describe_observation(root, "train", None, summary, now=NOW)         # diverged since: both say so
            head = rp._run_headline({"run_id": "train", "status": "running"}, "checkpoint",
                                    {"elapsed_seconds": 7200, "summary": summary}, {"info": info})
        self.assertIn("최근 값@19이 유한한 숫자가 아님", E.notice_line(info, "ko"))
        self.assertIn("Loss", head)
        self.assertNotIn("WER", head)


class EndedRun(Base):
    def test_a_run_that_did_not_reach_its_last_epoch_says_so(self):
        # 2027-01-01: a training stopped at 14 of 50 read "progress 14/50 epoch" and nothing else, like one still on.
        root = self.make_root()
        self.two_conditions(root)
        for status, code, words in (("stopped", 143, "멈춤 · 진행 12/40 epoch"), ("finished", None, "끝까지 돌지 않고 끝남 · 진행 12/40 epoch"),
                                    ("finished", 0, "— 진행 12/40 epoch"), ("running", None, "진행 중 · 진행 12/40 epoch")):
            with self.subTest(status=status, code=code):
                self.write_run(root, "run-a", status=status, ended=None if status == "running" else NOW - 60)
                path = root / "resource-runs" / "run-a.json"
                path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), "exit_code": code}), encoding="utf-8")
                self.assertIn(words, E.render_status(E.status(root, now=NOW), "ko"))


class RenameFollows(Base):
    def test_t1_rename_reaches_status_describe_and_resolve_without_touching_run_records(self):
        root = self.make_root()
        result = self.two_conditions(root)
        self.write_run(root, "run-a")
        self.write_run(root, "run-b", series={"wer": [(12, 22.0)]})
        before_files = tree_digests(root / "resource-runs")
        first = E.status(root, now=NOW)
        self.assertEqual(self.cond(first, "12px 이하 작은 글자 유지")["latest"]["value"], 20.4)
        cond_a = self.ids(result)[0]
        E.run_write(root, lambda ctx: E.op_rename(ctx, "12px 이하 작은 글자 유지", "작은 글자 유지, 최대 10줄"), now=NOW + 5)
        doc = E.load(root).doc
        after = E.status(root, now=NOW)
        self.assertEqual(self.cond(after, "작은 글자 유지, 최대 10줄")["id"], cond_a)
        self.assertNotIn("12px 이하 작은 글자 유지", json.dumps(after["groups"], ensure_ascii=False))
        self.assertIn("작은 글자 유지, 최대 10줄", E.render_status(after, "ko"))
        self.assertEqual(E.resolve(doc, "12px 이하 작은 글자 유지")["id"], cond_a)  # the old name still finds it
        self.assertEqual(E.describe_run(doc, "run-a")["name"], "작은 글자 유지, 최대 10줄")
        self.assertEqual(tree_digests(root / "resource-runs"), before_files)

    def test_t2_merge_moves_runs_and_names_and_repoints_comparisons(self):
        root = self.make_root()
        spec = {"groups": [group_spec()],
                "conditions": [
                    {"display_name": "A 조건", "group": "가상 모델 개선", "aliases": ["a-short"],
                     "refs": {"runs": [{"run_id": "run-a"}]}},
                    {"display_name": "B 조건", "group": "가상 모델 개선", "refs": {"runs": [{"run_id": "run-b"}]}},
                    {"display_name": "C 조건", "group": "가상 모델 개선", "compared_to": "A 조건"}]}
        ids = self.ids(self.register(root, spec))
        self.write_run(root, "run-a", started=NOW - 7200)
        self.write_run(root, "run-b", started=NOW - 600)
        E.run_write(root, lambda ctx: E.op_merge(ctx, "A 조건", "B 조건", NOW), now=NOW)
        doc = E.load(root).doc
        self.assertEqual([c["id"] for c in doc["conditions"]], [ids[1], ids[2]])
        for token in (ids[0], "A 조건", "a-short"):
            self.assertEqual(E.resolve(doc, token)["id"], ids[1], token)
        self.assertEqual(next(c for c in doc["conditions"] if c["id"] == ids[2])["compared_to"], ids[1])
        row = self.cond(E.status(root, now=NOW), "B 조건")
        self.assertEqual(row["current_run"]["run_id"], "run-b")  # the later start is the current run
        self.assertEqual(row["other_runs"], {"count": 1, "run_ids": ["run-a"]})
        self.assertEqual(doc["merged"][0]["from"], ids[0])


class NothingToShow(Base):
    def run_cli(self, *args, **env):
        return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, timeout=60,
                              env=clean_env(self.home, **env))

    def test_t3_no_catalog_names_nothing_and_never_fails(self):
        root = self.make_root()
        self.write_run(root, "host-a-20261111-aaa")
        self.write_run(root, "host-a-20261111-bbb")
        report = E.status(root, now=NOW)
        self.assertEqual(report["catalog"]["status"], "missing")
        self.assertEqual(report["groups"], [])
        self.assertEqual(sorted(report["unlinked_runs"]["run_ids"]), ["host-a-20261111-aaa", "host-a-20261111-bbb"])
        self.assertIn("catalog-missing", {w["code"] for w in report["warnings"]})
        for command in ("status", "lint", "show"):
            done = self.run_cli(command, "--artifact-root", str(root), "--json")
            self.assertEqual(done.returncode, 0, (command, done.stderr))
            json.loads(done.stdout)
        text = E.render_status(report, "ko")
        self.assertIn("host-a-20261111-aaa", text)
        self.assertFalse(E.catalog_path(root).exists())  # reading creates nothing
        self.assertFalse((root / H.HISTORY_REL).exists())

    def test_t3_a_root_that_does_not_exist_is_still_exit_zero(self):
        done = self.run_cli("status", "--artifact-root", str(self.base / "nowhere" / ".agent_reports"), "--json")
        self.assertEqual(done.returncode, 0)
        self.assertEqual(json.loads(done.stdout)["catalog"]["status"], "missing")
        self.assertFalse((self.base / "nowhere").exists())


class Warnings(Base):
    def test_t4_lint_names_each_gap_by_code_and_place_and_blocks_nothing(self):
        root = self.make_root()
        spec = {"terms": [{"term": "기준 wide", "meaning": "견주는 기준"}],
                "groups": [group_spec(), {"display_name": "목표 없는 묶음"},
                           {"display_name": "단위 없는 묶음", "goal": "g",
                            "metric": {"key": "loss", "direction": "min"}, "target": dict(FIXED)}],
                "conditions": [
                    {"display_name": "host-a-run-1", "group": "가상 모델 개선", "refs": {"runs": [{"run_id": "host-a-run-1"}]}},
                    {"display_name": "uniform-keep012-n10", "group": "가상 모델 개선",
                     "refs": {"configs": ["/x/uniform-keep012-n10.yaml"]}},
                    {"display_name": "같은 이름", "group": "가상 모델 개선", "aliases": ["별칭"]},
                    {"display_name": "같은 이름", "group": "가상 모델 개선", "aliases": ["별칭"]},
                    {"display_name": "기준 wide", "group": "가상 모델 개선"},
                    {"display_name": "", "group": "가상 모델 개선"}]}
        written = self.register(root, spec)
        self.assertEqual(written["status"], "applied")  # warnings never stop the write
        doc = E.load(root).doc
        found = {}
        for warning in E.lint(doc, expect=["아직 없는 이름"], unlinked=["orphan-run"]):
            found.setdefault(warning["code"], []).append(warning["where"])
        ids = {c["display_name"]: c["id"] for c in doc["conditions"]}
        groups = {g["display_name"]: g["id"] for g in doc["groups"]}
        self.assertIn(f"conditions[{ids['host-a-run-1']}].display_name", found["display-name-is-identifier"])
        self.assertIn(f"conditions[{ids['uniform-keep012-n10']}].display_name", found["display-name-is-identifier"])
        duplicate = next(w for w in found["display-name-duplicate"] if "," in w)
        self.assertEqual(duplicate.count("conditions["), 2)
        self.assertTrue(found["alias-duplicate"])
        self.assertIn(f"conditions[{ids['기준 wide']}].display_name", found["term-conflict"])
        self.assertTrue(found["display-name-missing"])
        self.assertIn(f"groups[{groups['목표 없는 묶음']}].goal", found["group-goal-missing"])
        self.assertIn(f"groups[{groups['목표 없는 묶음']}].metric", found["metric-undeclared"])
        self.assertIn(f"groups[{groups['단위 없는 묶음']}].metric.unit", found["metric-unit-missing"])
        self.assertIn(f"groups[{groups['목표 없는 묶음']}].target", found["target-undeclared"])
        self.assertIn("expect[0]", found["condition-missing"])
        self.assertIn("resource-runs/orphan-run.json", found["condition-missing"])
        done = subprocess.run([sys.executable, str(SCRIPT), "lint", "--artifact-root", str(root), "--expect", "x"],
                              capture_output=True, text=True, timeout=60, env=clean_env(self.home))
        self.assertEqual(done.returncode, 0)

    def test_t4_a_broken_reference_is_the_one_thing_a_write_refuses(self):
        root = self.make_root()
        with self.assertRaises(E.CatalogError) as ctx:
            self.register(root, {"conditions": [{"display_name": "x", "group": "없는 묶음"}]})
        self.assertEqual(ctx.exception.code, "group-unknown")
        self.assertFalse(E.catalog_path(root).exists())


class Comparison(Base):
    def point(self, value=20.4, epoch=12, key="wer", nonfinite=False):
        return {"key": key, "epoch": epoch, "value": value, "nonfinite": nonfinite}

    def test_named_validation_splits_remain_distinct(self):
        metric = {**METRIC, "split": "toy-2mix cv 5,000"}
        target = {"kind": "condition", "condition": "control"}
        group = group_spec(metric=metric, target=target)
        self.assertEqual(E.compare(group, self.point(), self.point(21), metric)["state"], "ok")
        for name in ("cv셋 5,000개", "dev_clean", "CSS validation, loss 256"):
            named = {**metric, "split": name}
            self.assertEqual(E.compare(group_spec(metric=named, target=target), self.point(), self.point(21), named)["state"], "ok", name)
        different = {**metric, "split": "other dev"}
        self.assertEqual(E.compare(group, self.point(), self.point(21), different)["reason"], "split-mismatch")
        train = {**metric, "split": "training mean"}
        self.assertEqual(E.compare(group_spec(metric=train, target=target), self.point(), self.point(21), train)["reason"], "split-not-observed")

    def test_run_row_resolves_run_record(self):
        root = self.make_root()
        self.write_run(root, "one", series={"wer": [(2, 12.0)]})
        view = E._record_view(root, {"run_id": "one", "row_id": "run"}, NOW, "wer")
        self.assertTrue(view["readable"])
        self.assertEqual(view["latest"]["value"], 12.0)

    def test_t5_compare_gives_a_difference_only_for_values_measured_alike(self):
        group = group_spec()
        ok = E.compare(group, self.point(20.4), None)
        self.assertEqual(ok["state"], "ok")
        self.assertAlmostEqual(ok["delta"], 0.15)
        self.assertEqual(ok["delta_unit"], "pp")  # percent values subtract into percentage points
        self.assertAlmostEqual(ok["relative_percent"], 0.15 / 20.25 * 100, places=4)
        self.assertIs(ok["better"], False)
        self.assertIs(E.compare(group, self.point(19.0), None)["better"], True)
        # (c) a fixed baseline whose evaluation conditions are not declared
        bare = group_spec(target={"kind": "fixed", "label": "small", "value": 20.25})
        self.assertEqual(E.compare(bare, self.point(), None)["reason"], "split-or-scoring-unverified")
        # (d) scored differently
        other = group_spec(target={**FIXED, "scoring": "Letters Dev, found lines"})
        self.assertEqual(E.compare(other, self.point(), None)["reason"], "scoring-mismatch")
        # (e) a split the run records do not carry
        dev = group_spec(metric={**METRIC, "split": "Letters Dev"}, target={**FIXED, "split": "Letters Dev"})
        result = E.compare(dev, self.point(), None)
        self.assertEqual(result["state"], "ok")
        # (f) not a finite number
        self.assertEqual(E.compare(group, self.point(None, nonfinite=True), None)["reason"], "nonfinite")
        # (g) only a best value exists: no latest, no difference
        result = E.compare(group, {"key": "wer", "epoch": None, "value": None, "nonfinite": False, "best": {"value": 18.0}}, None)
        self.assertEqual((result["state"], result["reason"], result["delta"]), ("no-data", "no-observation", None))
        self.assertEqual(E.compare(group, None, None)["state"], "no-data")
        # (h) another metric
        self.assertEqual(E.compare(group, self.point(key="loss"), None)["reason"], "metric-mismatch")
        # (i) direction max flips `better`
        top = group_spec(metric={**METRIC, "direction": "max", "key": "acc", "unit": ""}, target={**FIXED, "value": 0.5})
        self.assertIs(E.compare(top, self.point(0.6, key="acc"), None)["better"], True)
        self.assertIsNone(E.compare(top, self.point(0.6, key="acc"), None)["delta_unit"])
        # undeclared metric / target
        self.assertEqual(E.compare(group_spec(metric=None), self.point(), None)["reason"], "metric-undeclared")
        self.assertEqual(E.compare(group_spec(target=None), self.point(), None)["reason"], "target-undeclared")

    def condition_target_group(self, root):
        spec = {"groups": [group_spec(target={"kind": "condition", "condition": "기준 조건"}, metric={**METRIC, "scoring": None})],
                "conditions": [
                    {"display_name": "기준 조건", "group": "가상 모델 개선", "refs": {"runs": [{"run_id": "run-ctl"}]}},
                    {"display_name": "실험 조건", "group": "가상 모델 개선", "refs": {"runs": [{"run_id": "run-exp"}]}}]}
        return self.register(root, spec)

    def test_t5_same_epoch_compares_and_different_epochs_do_not(self):
        root = self.make_root()
        self.condition_target_group(root)
        self.write_run(root, "run-ctl", series={"wer": [(12, 20.0)]})
        self.write_run(root, "run-exp", series={"wer": [(12, 20.5)]})
        row = self.cond(E.status(root, now=NOW), "실험 조건")
        self.assertEqual(row["comparison"]["state"], "ok")
        self.assertAlmostEqual(row["comparison"]["delta"], 0.5)
        self.assertEqual(row["comparison"]["delta_unit"], "pp")
        self.assertAlmostEqual(row["comparison"]["relative_percent"], 2.5)
        self.assertEqual(row["comparison"]["baseline"]["label"], "기준 조건")
        self.assertEqual(self.cond(E.status(root, now=NOW), "기준 조건")["comparison"]["reason"], "is-control")
        self.write_run(root, "run-exp", series={"wer": [(10, 20.5)]})  # (b) the control is further along
        row = self.cond(E.status(root, now=NOW), "실험 조건")
        self.assertEqual((row["comparison"]["state"], row["comparison"]["reason"]), ("not-comparable", "epoch-mismatch"))
        self.assertIsNone(row["comparison"]["delta"])
        self.assertEqual((row["comparison"]["value"]["epoch"], row["comparison"]["baseline"]["epoch"]), (10, 12))
        self.assertIn("기준 조건에는 같은 epoch의 값이 없음(epoch 12에 있음)", E.render_status(E.status(root, now=NOW), "ko"))
        self.write_run(root, "run-ctl", series={"wer": [(10, 21.0), (12, 20.0)]})      # it passed that epoch too
        self.assertAlmostEqual(self.cond(E.status(root, now=NOW), "실험 조건")["comparison"]["delta"], -0.5)


class UnknownValues(Base):
    def test_an_end_already_gone_is_not_named(self):
        root = self.make_root()
        self.register(root, {"groups": [group_spec()], "conditions": [
            {"display_name": name, "group": "가상 모델 개선", "refs": {"runs": [{"run_id": name}]}}
            for name in ("run-ahead", "run-over", "run-used-up")]})
        for name, eta in (("run-ahead", 1800.0), ("run-over", 60.0), ("run-used-up", 0.0)):
            self.write_run(root, name, at=NOW - 180, eta=eta)
        report = E.status(root, now=NOW)
        self.assertEqual(self.cond(report, "run-ahead")["expected_at"], E._rfc3339(NOW - 180 + 1800))
        for name in ("run-over", "run-used-up"):
            row = self.cond(report, name)
            self.assertEqual((row["run_status"], row["expected_at"]), ("running", None))
            self.assertEqual(row["unknown"]["expected_at"], "eta-unknown")

    def test_t6_unknown_stays_unknown(self):
        root = self.make_root()
        spec = {"groups": [group_spec()], "conditions": [
            {"display_name": "eta 없음", "group": "가상 모델 개선", "refs": {"runs": [{"run_id": "run-noeta"}]}},
            {"display_name": "깨진 기록", "group": "가상 모델 개선", "refs": {"runs": [{"run_id": "run-broken"}]}},
            {"display_name": "기록 없음", "group": "가상 모델 개선", "refs": {"runs": [{"run_id": "run-gone"}]}},
            {"display_name": "실행 없음", "group": "가상 모델 개선"}]}
        self.register(root, spec)
        self.write_run(root, "run-noeta", eta=None, series={})
        (root / "resource-runs" / "run-broken.json").write_text("{not json", encoding="utf-8")
        report = E.status(root, now=NOW)
        row = self.cond(report, "eta 없음")
        self.assertIsNone(row["expected_at"])
        self.assertEqual(row["unknown"]["expected_at"], "eta-unknown")
        self.assertIsNone(row["since_last_progress_seconds"])
        self.assertIn("stagnation-unknown", row["anomalies"])
        self.assertIsNone(row["latest"])  # no value is not zero
        self.assertEqual((row["comparison"]["state"], row["comparison"]["reason"]), ("no-data", "no-observation"))
        broken = self.cond(report, "깨진 기록")
        self.assertIn("record-unreadable", broken["anomalies"])
        self.assertIsNone(broken["latest"])
        self.assertIsNone(broken["progress"])
        self.assertIn("record-missing", self.cond(report, "기록 없음")["anomalies"])
        self.assertEqual(self.cond(report, "실행 없음")["unknown"]["run"], "no-run-linked")
        waiting = {w["display_name"] for w in report["waiting"]}
        self.assertEqual(waiting, {"eta 없음"})

    def test_t7_stale_observation_boundary_failed_and_stagnant(self):
        root = self.make_root()
        names = {"run-899": NOW - 899, "run-900": NOW - 900, "run-901": NOW - 901}
        spec = {"groups": [group_spec()], "conditions": [
            {"display_name": run_id, "group": "가상 모델 개선", "refs": {"runs": [{"run_id": run_id}]}}
            for run_id in (*names, "run-failed", "run-stagnant")]}
        self.register(root, spec)
        for run_id, at in names.items():
            self.write_run(root, run_id, at=at)
        self.write_run(root, "run-failed", status="failed")
        self.write_run(root, "run-stagnant", stagnation={"state": "stagnant", "seconds_since_anchor": 7300.0})
        report = E.status(root, now=NOW)
        self.assertIn("observation-stale", self.cond(report, "run-901")["anomalies"])
        self.assertNotIn("observation-stale", self.cond(report, "run-900")["anomalies"])
        self.assertNotIn("observation-stale", self.cond(report, "run-899")["anomalies"])
        self.assertEqual(self.cond(report, "run-901")["observed_age_seconds"], 901)
        self.assertIn("status-failed", self.cond(report, "run-failed")["anomalies"])
        stagnant = self.cond(report, "run-stagnant")
        self.assertIn("stagnant", stagnant["anomalies"])
        self.assertEqual(stagnant["since_last_progress_seconds"], 7300)
        self.assertIsNotNone(self.cond(report, "run-899")["expected_at"])  # observed + eta


class ProjectBoundary(Base):
    def cli(self, *args, **env):
        return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, timeout=60,
                              env=clean_env(self.home, **env))

    def test_t8_a_copied_catalog_is_foreign_and_never_written(self):
        root_a = self.make_root("proj", "a")
        root_b = self.make_root("proj", "b")  # same folder name, another parent
        self.register(root_a, {"groups": [group_spec(display_name="A 프로젝트 묶음")],
                               "conditions": [{"display_name": "A 전용 이름", "group": "A 프로젝트 묶음"}]})
        self.write_run(root_b, "b-run-1")
        target = E.catalog_path(root_b)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(E.catalog_path(root_a), target)
        before = target.read_bytes()
        read = E.load(root_b)
        self.assertEqual((read.status, read.code), ("invalid", "foreign-root"))
        report = E.status(root_b, now=NOW)
        self.assertNotIn("A 전용 이름", json.dumps(report, ensure_ascii=False))
        self.assertEqual(report["unlinked_runs"]["run_ids"], ["b-run-1"])
        with self.assertRaises(E.CatalogError) as ctx:
            E.run_write(root_b, lambda c: E.op_rename(c, "A 전용 이름", "x"))
        self.assertEqual((ctx.exception.code, ctx.exception.detail), ("catalog-invalid", "foreign-root"))
        self.assertEqual(target.read_bytes(), before)

    def test_t8_a_path_asks_about_that_project_even_when_a_root_is_set(self):
        root_a = self.make_root("proj", "a")
        root_b = self.make_root("proj", "b")
        self.register(root_b, {"groups": [group_spec(display_name="B 묶음")]})
        done = self.cli("status", "--path", str(root_b.parent), "--json", AGENT_ARTIFACT_ROOT=str(root_a))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(Path(json.loads(done.stdout)["artifact_root"]), root_b)
        old = os.environ.get("AGENT_ARTIFACT_ROOT")
        os.environ["AGENT_ARTIFACT_ROOT"] = str(root_a)
        try:
            self.assertEqual(E.resolve_root(str(root_b.parent)), root_b)
            self.assertEqual(E.resolve_root(None), root_a)  # no path: the session's own root
        finally:
            os.environ.pop("AGENT_ARTIFACT_ROOT", None) if old is None else os.environ.update(AGENT_ARTIFACT_ROOT=old)

    def test_t9_a_linked_worktree_reads_the_primary_catalog(self):
        if shutil.which("git") is None:
            self.skipTest("git is not available")
        primary, linked = self.base / "repo", self.base / "repo-wt"
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        env = clean_env(self.home, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null")
        for command in (["init", "-q", str(primary)],):
            subprocess.run(git + command, check=True, env=env, capture_output=True)
        subprocess.run(git + ["-C", str(primary), "commit", "-q", "--allow-empty", "-m", "x"], check=True, env=env,
                       capture_output=True)
        subprocess.run(git + ["-C", str(primary), "worktree", "add", "-q", str(linked)], check=True, env=env,
                       capture_output=True)
        (primary / ".agent_reports").mkdir()
        root = E.resolve_root(str(primary))
        admission.ensure_root_identity(root)
        self.register(root, {"groups": [group_spec()]})
        seen = []
        for path in (primary, linked):
            done = self.cli("status", "--path", str(path), "--json")
            self.assertEqual(done.returncode, 0, done.stderr)
            report = json.loads(done.stdout)
            seen.append((report["artifact_root"], report["catalog"]["revision"], report["catalog"]["status"]))
        self.assertEqual(seen[0], seen[1])
        self.assertEqual(seen[0][1:], (1, "ok"))
        self.assertEqual(Path(seen[0][0]), root)


class Writing(Base):
    def spawn(self, root, *args):
        return subprocess.Popen([sys.executable, str(SCRIPT), *args, "--artifact-root", str(root)],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                env=clean_env(self.home))

    def test_t10_concurrent_registers_all_survive(self):
        root = self.make_root()
        procs = [self.spawn(root, "register", "--condition-name", f"조건 {i}") for i in range(8)]
        for proc in procs:
            out, err = proc.communicate(timeout=120)
            self.assertEqual(proc.returncode, 0, (out, err))
        doc = E.load(root).doc
        self.assertEqual(sorted(c["display_name"] for c in doc["conditions"]), sorted(f"조건 {i}" for i in range(8)))
        self.assertEqual(doc["revision"], 8)
        json.loads(E.catalog_path(root).read_text(encoding="utf-8"))

    def test_t10_a_rename_and_a_register_at_the_same_time_both_land(self):
        root = self.make_root()
        self.register(root, {"conditions": [{"display_name": "옛 이름"}]})
        procs = [self.spawn(root, "rename", "옛 이름", "--name", "새 이름"),
                 self.spawn(root, "register", "--condition-name", "다른 조건")]
        for proc in procs:
            out, err = proc.communicate(timeout=120)
            self.assertEqual(proc.returncode, 0, (out, err))
        doc = E.load(root).doc
        self.assertEqual(sorted(c["display_name"] for c in doc["conditions"]), ["다른 조건", "새 이름"])
        self.assertEqual(doc["revision"], 3)
        self.assertEqual(E.resolve(doc, "옛 이름")["display_name"], "새 이름")

    def test_t11_a_broken_file_refuses_every_write_and_stays_as_it_was(self):
        root = self.make_root()
        self.write_run(root, "r-1")
        path = E.catalog_path(root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"{not json")
        self.assertEqual(E.load(root).code, "json-invalid")
        for mutate in (lambda c: E.op_register(c, {"conditions": [{"display_name": "x"}]}),
                       lambda c: E.op_rename(c, "x", "y"), lambda c: E.op_add_term(c, "t", "m")):
            with self.assertRaises(E.CatalogError) as ctx:
                E.run_write(root, mutate)
            self.assertEqual(ctx.exception.code, "catalog-invalid")
        self.assertEqual(path.read_bytes(), b"{not json")
        report = E.status(root, now=NOW)
        self.assertEqual(report["unlinked_runs"]["run_ids"], ["r-1"])
        self.assertIn("catalog-invalid", {w["code"] for w in report["warnings"]})

    def test_t11_fields_this_version_does_not_know_are_kept(self):
        root = self.make_root()
        self.register(root, {"conditions": [{"display_name": "원래 이름"}]})
        path = E.catalog_path(root)
        doc = json.loads(path.read_text(encoding="utf-8"))
        doc["future_top"] = {"a": 1}
        doc["conditions"][0]["future_field"] = "keep"
        path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        E.run_write(root, lambda c: E.op_rename(c, "원래 이름", "바뀐 이름"))
        after = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(after["future_top"], {"a": 1})
        self.assertEqual(after["conditions"][0]["future_field"], "keep")
        self.assertEqual(after["conditions"][0]["display_name"], "바뀐 이름")

    def test_t12_a_write_is_recorded_and_a_dry_run_leaves_nothing(self):
        root = self.make_root()
        result = self.register(root, {"groups": [group_spec()], "conditions": [{"display_name": "이력 조건"}]})
        self.assertEqual((result["status"], result["events"]), ("applied", 2))
        lines = [json.loads(line) for path in sorted((root / H.HISTORY_REL).glob("*/*.jsonl"))
                 for line in path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(lines), 2)
        for event in lines:
            self.assertEqual((event["kind"], event["target"]["type"], event["target"]["path"]),
                             ("meta", "project", E.CATALOG_REL))
            self.assertTrue(event["field"].startswith("experiments."))
        E.run_write(root, lambda c: E.op_rename(c, "이력 조건", "이력 조건 v2"), now=NOW + 1)
        fields = {json.loads(line)["field"] for path in (root / H.HISTORY_REL).glob("*/*.jsonl")
                  for line in path.read_text(encoding="utf-8").splitlines()}
        self.assertTrue(any(f.endswith(".display_name") and ".conditions." in f for f in fields))
        fresh = self.base / "fresh" / ".agent_reports"
        fresh.mkdir(parents=True)
        dry = E.run_write(fresh, lambda c: E.op_register(c, {"groups": [group_spec()]}), dry_run=True)
        self.assertEqual(dry["status"], "dry-run")
        self.assertEqual(list(fresh.iterdir()), [])  # not even a directory
        done = subprocess.run([sys.executable, str(SCRIPT), "register", "--artifact-root", str(root), "--dry-run",
                               "--condition-name", "쓰지 않는 조건"], capture_output=True, text=True, timeout=60,
                              env=clean_env(self.home))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("쓰지 않는 조건", E.catalog_path(root).read_text(encoding="utf-8"))
        self.assertEqual(E.load(root).revision, 2)

    def test_t14_retry_runs_and_a_run_claimed_by_another_condition(self):
        root = self.make_root()
        result = self.register(root, {"groups": [group_spec()], "conditions": [
            {"display_name": "재시도 조건", "group": "가상 모델 개선",
             "refs": {"runs": [{"run_id": "try-1"}, {"run_id": "try-2"}]}},
            {"display_name": "다른 조건", "group": "가상 모델 개선"}]})
        self.write_run(root, "try-1", started=NOW - 9000, series={"wer": [(5, 25.0)]})
        self.write_run(root, "try-2", started=NOW - 1000, series={"wer": [(3, 24.0)]})
        row = self.cond(E.status(root, now=NOW), "재시도 조건")
        self.assertEqual(row["current_run"]["run_id"], "try-2")
        self.assertEqual(row["other_runs"], {"count": 1, "run_ids": ["try-1"]})
        self.assertEqual(row["latest"]["epoch"], 3)
        other = self.ids(result)[1]
        before = E.catalog_path(root).read_bytes()
        with self.assertRaises(E.CatalogError) as ctx:
            E.run_write(root, lambda c: E.op_link(c, other, "try-1"))
        self.assertEqual(ctx.exception.code, "run-linked-elsewhere")
        self.assertEqual(E.catalog_path(root).read_bytes(), before)
        self.write_run(root, "run-rows", rows=[
            {"row_id": "arm-1", "started_at": NOW - 500, "metric_summary": {"metric": "wer", "latest": {"epoch": 7, "value": 22.2, "nonfinite": False},
                                                                            "latest_metrics": {"wer": {"epoch": 7, "value": 22.2, "nonfinite": False}}},
             "last_checkpoint": {"at": NOW - 60}, "eta": 600.0}])
        E.run_write(root, lambda c: E.op_link(c, "다른 조건", "run-rows", "arm-1"))
        row = self.cond(E.status(root, now=NOW), "다른 조건")
        self.assertEqual(row["latest"]["value"], 22.2)  # the linked row, not the run as a whole
        self.assertEqual(E.describe_run(E.load(root).doc, "run-rows", "arm-1")["name"], "다른 조건")
        E.run_write(root, lambda c: E.op_link(c, "다른 조건", "run-rows", "arm-9"))
        self.assertIn("row-missing", self.cond(E.status(root, now=NOW), "다른 조건")["anomalies"])


class ReviewFindings(Base):
    """The three paths the PR #1596 review reproduced; each failed before its fix."""

    def control_in_another_group(self, root, control_metric):
        spec = {"groups": [group_spec(display_name="실험 묶음",
                                      metric={**METRIC, "scoring": "oracle"},
                                      target={"kind": "condition", "condition": "대조"}),
                           {"display_name": "대조 묶음", "goal": "대조", "metric": control_metric}],
                "conditions": [{"display_name": "대조", "group": "대조 묶음", "refs": {"runs": [{"run_id": "run-ctl"}]}},
                               {"display_name": "실험", "group": "실험 묶음", "refs": {"runs": [{"run_id": "run-exp"}]}}]}
        self.register(root, spec)

    def test_t15_a_control_declared_with_another_unit_split_or_scoring_is_not_subtracted(self):
        same = {**METRIC, "scoring": "oracle"}
        cases = (("fraction", {**same, "unit": "fraction"}, "unit-mismatch"),
                 ("test", {**same, "split": "test"}, "split-mismatch"),
                 ("system", {**same, "scoring": "system"}, "scoring-mismatch"),
                 ("max", {**same, "direction": "max"}, "metric-mismatch"),
                 ("unscored", {**same, "scoring": None}, "split-or-scoring-unverified"),
                 ("same", dict(same), None))
        for index, (label, control_metric, reason) in enumerate(cases):
            with self.subTest(label):
                root = self.make_root(label, f"t15-{index}")
                self.control_in_another_group(root, control_metric)
                self.write_run(root, "run-ctl", series={"wer": [(12, 0.2 if label == "fraction" else 20.0)]})
                self.write_run(root, "run-exp", series={"wer": [(12, 20.0 if label == "fraction" else 20.5)]})
                report = E.status(root, now=NOW)
                comparison = self.cond(report, "실험")["comparison"]
                if reason is None:  # the same declaration in another group still compares
                    self.assertEqual(comparison["state"], "ok")
                    self.assertAlmostEqual(comparison["delta"], 0.5)
                    continue
                self.assertEqual((comparison["state"], comparison["reason"]), ("not-comparable", reason))
                self.assertIsNone(comparison["delta"])
                self.assertIsNone(comparison["relative_percent"])
                self.assertEqual((comparison["value"]["value"], comparison["baseline"]["value"]),
                                 (20.0 if label == "fraction" else 20.5, 0.2 if label == "fraction" else 20.0))
                text = E.render_status(report, "ko")
                self.assertIn("비교 불가", text)
                self.assertNotIn("%p", text)
                self.assertNotIn("0.2%", text)  # a fraction is never retold as a percent
        loose = self.make_root("loose", "t15-loose")  # a control in no group has no declaration to check
        self.register(loose, {"groups": [group_spec(target={"kind": "condition", "condition": "그룹 없는 대조"})],
                              "conditions": [{"display_name": "그룹 없는 대조", "refs": {"runs": [{"run_id": "run-ctl"}]}},
                                             {"display_name": "실험", "group": "가상 모델 개선",
                                              "refs": {"runs": [{"run_id": "run-exp"}]}}]})
        self.write_run(loose, "run-ctl", series={"wer": [(12, 20.0)]})
        self.write_run(loose, "run-exp", series={"wer": [(12, 20.5)]})
        comparison = self.cond(E.status(loose, now=NOW), "실험")["comparison"]
        self.assertEqual((comparison["state"], comparison["reason"]), ("not-comparable", "split-or-scoring-unverified"))
        self.assertIn("unit-mismatch", json.dumps(E.compare(
            group_spec(target={"kind": "condition", "condition": "cnd_000000000000"}),
            {"key": "wer", "epoch": 12, "value": 20.0, "nonfinite": False},
            {"key": "wer", "epoch": 12, "value": 0.2, "nonfinite": False}, {**METRIC, "unit": "fraction"})))

    def test_t16_a_former_name_or_run_id_another_condition_answers_to_picks_neither(self):
        root = self.make_root()
        ids = self.ids(self.register(root, {"conditions": [
            {"display_name": "old", "refs": {"runs": [{"run_id": "run-a"}]}}, {"display_name": "second"}]}))
        cond_a, cond_b = ids
        E.run_write(root, lambda c: E.op_rename(c, "old", "new"), now=NOW + 1)
        renamed = E.run_write(root, lambda c: E.op_rename(c, "second", "old"), now=NOW + 2)
        self.assertEqual(renamed["status"], "applied")  # the rename itself is not blocked ...
        overlap = [w for w in renamed["warnings"] if w["code"] == "name-overlap"]
        self.assertEqual(len(overlap), 1, renamed["warnings"])  # ... but lint names both places
        self.assertIn(f"conditions[{cond_a}].former_names", overlap[0]["where"])
        self.assertIn(f"conditions[{cond_b}].display_name", overlap[0]["where"])
        doc = E.load(root).doc
        self.assertEqual(E.resolve_ex(doc, "old"), (None, "ambiguous"))
        before = E.catalog_path(root).read_bytes()
        with self.assertRaises(E.CatalogError) as ctx:
            E.run_write(root, lambda c: E.op_link(c, "old", "late-run"))
        self.assertEqual(ctx.exception.code, "condition-ambiguous")
        self.assertIn(cond_a, ctx.exception.detail)
        self.assertIn(cond_b, ctx.exception.detail)
        self.assertEqual(E.catalog_path(root).read_bytes(), before)
        done = subprocess.run([sys.executable, str(SCRIPT), "link", "old", "--run", "late-run", "--artifact-root",
                               str(root)], capture_output=True, text=True, timeout=60, env=clean_env(self.home))
        self.assertEqual(json.loads(done.stdout)["error"], "condition-ambiguous")
        self.assertEqual(E.catalog_path(root).read_bytes(), before)
        E.run_write(root, lambda c: E.op_link(c, cond_b, "late-run"), now=NOW + 3)  # the id always works
        self.assertEqual(E.describe_run(E.load(root).doc, "late-run")["condition_id"], cond_b)
        # a current name equal to another condition's run id: resolve and describe_run agree on "neither"
        E.run_write(root, lambda c: E.op_rename(c, cond_b, "run-a"), now=NOW + 4)
        doc = E.load(root).doc
        self.assertEqual(E.resolve_ex(doc, "run-a"), (None, "ambiguous"))
        self.assertIsNone(E.describe_run(doc, "run-a"))
        found = [w for w in E.lint(doc, expect=["run-a"]) if w["code"] == "name-overlap"]
        self.assertTrue(any(f"conditions[{cond_a}].refs.runs" in w["where"] and
                            f"conditions[{cond_b}].display_name" in w["where"] for w in found), found)
        self.assertIn("expect[0]", [w["where"] for w in found])  # ambiguous is not reported as missing
        self.assertEqual(E.resolve(doc, "new")["id"], cond_a)
        self.assertEqual(E.resolve(doc, cond_a)["id"], cond_a)

    def test_t17_an_ended_row_is_not_shown_as_its_running_parent(self):
        root = self.make_root()
        self.register(root, {"groups": [group_spec()], "conditions": [
            {"display_name": "끝난 행", "group": "가상 모델 개선", "refs": {"runs": [{"run_id": "run-rows", "row_id": "arm-1"}]}},
            {"display_name": "진행 중 행", "group": "가상 모델 개선", "refs": {"runs": [{"run_id": "run-rows", "row_id": "arm-2"}]}},
            {"display_name": "함께 끝난 행", "group": "가상 모델 개선", "refs": {"runs": [{"run_id": "run-done", "row_id": "only"}]}}]})
        summary = {"metric": "wer", "latest": {"epoch": 7, "value": 22.2, "nonfinite": False},
                   "latest_metrics": {"wer": {"epoch": 7, "value": 22.2, "nonfinite": False}}}
        self.write_run(root, "run-rows", status="running", at=NOW - 30, eta=1800.0, rows=[
            {"row_id": "arm-1", "started_at": NOW - 4000, "ended_at": NOW - 100, "metric_summary": summary,
             "last_checkpoint": {"at": NOW - 100}, "eta": 600.0},
            {"row_id": "arm-2", "started_at": NOW - 90, "metric_summary": summary,
             "last_checkpoint": {"at": NOW - 60}, "eta": 600.0}])
        self.write_run(root, "run-done", status="done", ended=NOW - 50, rows=[
            {"row_id": "only", "started_at": NOW - 3600, "ended_at": NOW - 50, "metric_summary": summary,
             "last_checkpoint": {"at": NOW - 50}, "eta": 0.0}])
        report = E.status(root, now=NOW)
        ended = self.cond(report, "끝난 행")
        self.assertIsNone(ended["run_status"])
        self.assertIsNone(ended["current_run"]["status"])
        self.assertEqual(ended["unknown"]["run_status"], "row-ended")
        self.assertIsNone(ended["expected_at"])
        self.assertEqual(ended["unknown"]["expected_at"], "not-running")
        self.assertEqual(ended["current_run"]["started_at"], NOW - 4000)
        self.assertIsNone(ended["progress"])  # the parent's 12/40 is not this row's progress
        self.assertEqual(ended["observed_age_seconds"], 100)
        self.assertEqual(ended["latest"]["value"], 22.2)
        self.assertEqual(ended["anomalies"], [])
        live = self.cond(report, "진행 중 행")
        self.assertEqual(live["run_status"], "running")
        self.assertEqual(live["expected_at"], E._rfc3339(NOW - 60 + 600))  # the row's own ETA, not the run's
        self.assertIsNone(live["progress"])
        together = self.cond(report, "함께 끝난 행")
        self.assertEqual(together["run_status"], "done")  # the row's end is the run's end
        self.assertNotIn("run_status", together["unknown"])
        self.assertNotIn("끝난 행", [w["display_name"] for w in report["waiting"]])
        line = next(line for line in E.render_status(report, "ko").splitlines() if line.startswith("- 끝난 행"))
        self.assertNotIn("예상", line)
        # RV-PR1596-R2: the text says in words what state each row is in
        self.assertIn("행 종료, 결과 기록 없음", line)
        live_line = next(line for line in E.render_status(report, "ko").splitlines() if line.startswith("- 진행 중 행"))
        self.assertIn("진행 중", live_line)
        self.assertNotIn("진행 중", next(line for line in E.render_status(report, "ko").splitlines()
                                       if line.startswith("- 함께 끝난 행")))


class Text(Base):
    def test_t13_the_text_names_the_goal_the_condition_and_the_reason(self):
        root = self.make_root()
        self.two_conditions(root)
        self.write_run(root, "run-a")
        self.write_run(root, "host-a-20261111-unregistered")
        text = E.render_status(E.status(root, now=NOW), "ko")
        self.assertIn("목표: Letters Dev에서 wide WER이 small 20.25%보다 낮은가", text)
        self.assertIn("12px 이하 작은 글자 유지", text)
        self.assertIn("%p", text)
        self.assertIn("small 20.25% 대비", text)
        self.assertIn("(상대 +", text)
        self.assertIn("작은 글자 제외 — 최근 값 아직 없음", text)
        self.assertIn("이름 없는 실행 1건: host-a-20261111-unregistered", text)
        self.assertNotIn("run-a", text)  # a registered run is called by its name
        self.assertIn("Experiments", E.render_status(E.status(root, now=NOW), "en"))  # English exists too
        bad = self.make_root("bad", "c")
        self.register(bad, {"groups": [group_spec(target={**FIXED, "scoring": None, "split": None})],
                            "conditions": [{"display_name": "평가 조건 미확인", "group": "가상 모델 개선",
                                            "refs": {"runs": [{"run_id": "bad-run"}]}}]})
        self.write_run(bad, "bad-run")
        unverified = E.render_status(E.status(bad, now=NOW), "ko")
        self.assertIn("비교 불가: 비교 기준의 평가 조건이 확인되지 않음", unverified)
        self.assertNotIn("%p", unverified)


def summary_of(series, key="wer", direction="min", split="validation"):
    samples = [{"split": split, "epoch": epoch, "metrics": {name: value}}
               for name, points in series.items() for epoch, value in points]
    return rp.metric_summary(samples, decision_metric=key, direction=direction)


class Observation(Base):
    """`describe_observation`: what a live run is called and where its latest value stands, before its record exists."""

    def test_a_linked_run_gets_its_name_goal_and_the_same_comparison_a_status_makes(self):
        root = self.make_root()
        self.two_conditions(root)
        info = E.describe_observation(root, "run-a", None, summary_of({"wer": [(10, 21.0), (12, 20.4)]}))
        self.assertEqual((info["name"], info["group_name"]), ("12px 이하 작은 글자 유지", "가상 모델 개선"))
        self.assertEqual(info["goal"], "Letters Dev에서 wide WER이 small 20.25%보다 낮은가")
        self.assertEqual(info["decision_point"], {"metric": "wer", "epoch": 12, "value": 20.4})
        self.write_run(root, "run-a", series={"wer": [(10, 21.0), (12, 20.4)]})
        status_view = self.cond(E.status(root, now=NOW), "12px 이하 작은 글자 유지")["comparison"]
        self.assertEqual(info["comparison"], status_view)   # one `compare()`, never a second reading of the numbers
        self.assertIn("12px 이하 작은 글자 유지 — Letters Dev에서 wide WER이 small 20.25%보다 낮은가; 최근 20.40%@12; small 20.25% 대비 +0.15%p", E.notice_line(info, "ko"))

    def test_an_unlinked_run_a_missing_catalog_and_a_claimed_run_name_nothing(self):
        root = self.make_root()
        self.two_conditions(root)
        summary = summary_of({"wer": [(12, 20.4)]})
        self.assertIsNone(E.describe_observation(root, "host-a-20261111-stray", None, summary))
        self.assertEqual(E.unregistered_line("ko"), "정본 이름 없음: run을 정본에 등록")
        self.assertEqual(E.register_line("host-a-1", "ko"), "`hearting run experiment_catalog register --group-name <묶음> "
                                                           "--condition-name <조건> --run host-a-1`로 등록하면 이후 알림과 결과 표가 그 이름을 쓴다")
        self.assertIsNone(E.describe_observation(self.make_root("none", "z"), "run-a", None, summary))
        path = E.catalog_path(root)       # a hand edit the writer would refuse: a second condition answers to run-a
        doc = json.loads(path.read_text(encoding="utf-8"))
        doc["conditions"][1]["refs"]["runs"].append({"run_id": "run-a"})
        path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        self.assertIsNone(E.describe_observation(root, "run-a", None, summary))   # two conditions claim it: neither

    def test_a_metric_the_run_has_not_reported_has_no_decision_point(self):
        root = self.make_root()
        self.two_conditions(root)
        info = E.describe_observation(root, "run-a", None, summary_of({"loss": [(12, 1.5)]}, key="loss"))
        self.assertIsNone(info["decision_point"])                       # the declared metric (wer) never arrived
        self.assertNotEqual(info["comparison"]["state"], "ok")

    def test_a_condition_target_reads_the_control_from_its_own_record(self):
        root = self.make_root()
        spec = {"groups": [group_spec(target={"kind": "condition", "condition": "기준 조건"}, metric={**METRIC, "scoring": None})],
                "conditions": [
                    {"display_name": "기준 조건", "group": "가상 모델 개선", "refs": {"runs": [{"run_id": "run-ctl"}]}},
                    {"display_name": "실험 조건", "group": "가상 모델 개선", "refs": {"runs": [{"run_id": "run-exp"}]}}]}
        self.register(root, spec)
        self.write_run(root, "run-ctl", series={"wer": [(12, 20.0)]})
        info = E.describe_observation(root, "run-exp", None, summary_of({"wer": [(12, 20.5)]}))
        self.assertEqual(info["comparison"]["state"], "ok")
        self.assertAlmostEqual(info["comparison"]["delta"], 0.5)
        self.assertEqual(info["comparison"]["baseline"]["label"], "기준 조건")
        other = E.describe_observation(root, "run-exp", None, summary_of({"wer": [(10, 20.5)]}))   # the control is further along
        self.assertEqual(other["comparison"]["reason"], "epoch-mismatch")


def scored(condition, epoch, value, **more):
    return {"condition": condition, "value": value, "epoch": epoch, "measured_on": "가상 평가 A · 4채널", **more}


def rows_of(section):
    """The first cell of each table row under the header."""
    return [line.split("|")[1].strip() for line in section.splitlines() if line.startswith("| **")]


class Leaderboard(Base):
    """What each condition changed, why, and what it scored: one table per way of measuring."""
    CONTROL, GROUP = "가상 비교 모델", "가상 진단"

    def setup_root(self):
        root = self.make_root()
        metric = {"key": "WER", "unit": "%", "direction": "min", "split": "test", "scoring": "이어 붙임"}
        names = (self.CONTROL, "조건 가", "조건 나", "조건 다", "조건 라", "조건 마", "조건 바", "다른 시점", "값 없음")
        changes = {self.CONTROL: "공개 모델 그대로. 4채널 · 2화자", "조건 가": "읽기 block을 앞에 넣음",
                   "조건 나": "한 | 칸", "조건 다": "가" * 60}
        self.register(root, {"groups": [{"display_name": self.GROUP, "goal": "뒤지는 까닭을 가른다. 4채널부터.",
                                         "metric": metric, "target": {"kind": "condition", "condition": self.CONTROL}}],
                             "conditions": [{"display_name": n, "group": self.GROUP, "changes": changes.get(n, f"{n}의 바꾼 점"),
                                             "problem": f"{n}를 보려고"} for n in names]})
        joined = {self.CONTROL: {10: 22.4, 20: 19.6, 30: 17.2, 50: 15.9}, "조건 가": {10: 21.8, 20: 19.2, 30: 18.1},
                  "조건 나": {10: 24.1, 20: 19.0}, "조건 다": {10: 25.3}, "조건 라": {10: 27.3},
                  "조건 마": {10: 29.4}, "조건 바": {10: 23.0}}
        split = {name: {e: v + 1 for e, v in points.items()} for name, points in joined.items()}
        split["조건 바"] = {10: 40.0}                      # worse here than the others: the first table's order stands
        rows = [scored(n, e, v) for n, points in joined.items() for e, v in points.items()]
        rows += [scored(n, e, v, metric={"scoring": "발화별"}) for n, points in split.items() for e, v in points.items()]
        rows.append(scored("다른 시점", 5, 31.7))
        E.run_write(root, lambda ctx: E.op_result(ctx, rows, "2026-12-31"), now=NOW + 1)
        E.run_write(root, lambda ctx: E.op_register(ctx, {"conditions": [
            {"display_name": "조건 가", "group": self.GROUP, "refs": {"runs": [{"run_id": "run-on"}]}}]}), now=NOW + 2)
        self.write_run(root, "run-on", series={}, stagnation={"state": "ok", "seconds_since_anchor": 60.0})
        return root

    def table(self, root, group=None):
        return E.render_leaderboard(E.status(root, now=NOW), group, "ko")

    def test_each_way_of_measuring_is_its_own_table_and_only_the_first_says_what_changed_and_why(self):
        root = self.setup_root()
        text = self.table(root)
        self.assertEqual(text, self.table(root))                             # the same catalog, the same text
        first, second = text.split("\n\n")
        lines = first.splitlines()
        self.assertEqual(lines[0], "### 뒤지는 까닭을 가른다")               # the goal's first sentence
        self.assertEqual(lines[1], "WER (%), 낮을수록 좋음 · 가상 평가 A · 4채널 · 이어 붙임")
        self.assertEqual(lines[2], "| 조건 | 바꾼 점 | 왜 | epoch 10 | 20 | 30 | 50 |")
        self.assertEqual(lines[3], "|---|---|---|---:|---:|---:|---:|")
        self.assertEqual(lines[4], f"| **{self.CONTROL}** | 공개 모델 그대로 | {self.CONTROL}를 보려고 | 22.40 | 19.60 | 17.20 | 15.90 |")
        self.assertEqual(lines[5], "| **조건 가** 진행 중 | 읽기 block을 앞에 넣음 | 조건 가를 보려고 | 21.80 | 19.20 | 18.10 | – |")
        order = [f"**{self.CONTROL}**", "**조건 가** 진행 중", "**조건 나**", "**조건 바**", "**조건 다**", "**조건 라**", "**조건 마**"]
        self.assertEqual(rows_of(first), order)                              # furthest along first, then the better value
        self.assertIn("| 한 \\| 칸 |", first)
        self.assertIn("| " + "가" * 39 + "… |", first)                         # 80 columns wide
        self.assertEqual(lines[-2], "- **표에 없는 시점의 가장 새 값** · 다른 시점: epoch 5에서 31.70")
        self.assertEqual(lines[-1], "- **값이 아직 없음** · 값 없음")
        self.assertEqual(second.splitlines()[:2], ["WER (%), 낮을수록 좋음 · 가상 평가 A · 4채널 · 발화별",
                                                   "| 조건 | epoch 10 | 20 | 30 | 50 |"])
        self.assertEqual(rows_of(second), order)
        for gone in ("지표:", "순위", "%p", "small", "바꾼 점", "값이 아직 없음", "→", "낮을수록 좋음 ·  ·"):
            self.assertNotIn(gone, second)

    def test_the_split_is_said_only_when_it_alone_tells_two_tables_apart(self):
        root = self.make_root()
        self.register(root, {"groups": [group_spec()], "conditions": [{"display_name": "가", "group": "가상 모델 개선"}]})
        rows = [scored("가", 1, 20.0), scored("가", 1, 21.0, metric={"split": "test"})]
        E.run_write(root, lambda ctx: E.op_result(ctx, rows, "2026-12-31"), now=NOW + 1)
        text = self.table(root)
        first, second = text.split("\n\n")
        self.assertEqual(first.splitlines()[1], "WER_".replace("WER_", "wer (%), 낮을수록 좋음 · validation · 가상 평가 A · 4채널 · "
                                                              "Letters Dev, given lines · 기준: small 20.25%"))
        self.assertEqual(second.splitlines()[0], "wer (%), 낮을수록 좋음 · test · 가상 평가 A · 4채널 · Letters Dev, given lines")

    def test_unmeasured_checkpoint_and_undated_values_and_direction_max(self):
        root = self.make_root()
        metric = {"key": "acc", "direction": "max"}
        self.register(root, {"groups": [{"display_name": "가상 분류", "metric": metric}],
                             "conditions": [{"display_name": n, "group": "가상 분류"} for n in ("가", "나", "다", "라")]})
        rows = [scored("가", 30, 0.6, checkpoint="평균 26–30"), scored("나", 30, 0.9, checkpoint="평균 26–30"),
                scored("다", 30, None, checkpoint="평균 26–30", note="장비가 멈춤"),
                {"condition": "라", "value": 0.5, "measured_on": "가상 평가 B", "measured_at": "2026-12-29"},
                {"condition": "라", "value": 0.7, "measured_on": "가상 평가 B", "measured_at": "2026-12-30"}]
        E.run_write(root, lambda ctx: E.op_result(ctx, rows, "2026-12-31"), now=NOW + 1)
        text = self.table(root)
        first, second = text.split("\n\n")
        self.assertEqual(first.splitlines()[0], "### 가상 분류")              # no goal: the group name
        self.assertEqual(first.splitlines()[1], "acc, 높을수록 좋음 · 가상 평가 A · 4채널")
        self.assertIn("| 조건 | 바꾼 점 | 왜 | epoch 30 평균 26–30 |", first)
        self.assertEqual(rows_of(first), ["**나**", "**가**", "**다**"])
        self.assertIn("| **다** |  |  | 못 잼 |", first)
        self.assertEqual(second.splitlines()[:2], ["acc, 높을수록 좋음 · 가상 평가 B", "| 조건 | acc |"])
        self.assertEqual(second.splitlines()[-1], "| **라** | 0.7 |")         # no time point: the later measurement

    def test_run_record_values_fill_a_condition_with_none_scored_and_stay_apart(self):
        root = self.make_root()
        self.register(root, {"groups": [group_spec()], "conditions": [
            {"display_name": n, "group": "가상 모델 개선", "refs": {"runs": [{"run_id": f"run-{i}"}]}}
            for i, n in enumerate(("기록만", "채점 있음", "다른 지표", "발산"))]})
        self.write_run(root, "run-0", series={"wer": [(12, 20.4)]})
        self.write_run(root, "run-1", series={"wer": [(12, 3.0)]})
        self.write_run(root, "run-2", key="loss", series={"loss": [(12, 0.5)]})
        self.write_run(root, "run-3", series={"wer": [(12, float("nan"))]})
        E.run_write(root, lambda ctx: E.op_result(ctx, [scored("채점 있음", 12, 18.0)], "2026-12-31"), now=NOW + 1)
        text = self.table(root)
        records = next(s for s in text.split("\n\n") if "20.40" in s)
        self.assertNotIn("가상 평가 A", records)
        self.assertIn("| **발산** 진행 중 |", records)
        self.assertIn("유효하지 않음", records)                                # a diverged run is not "no value"
        self.assertNotIn("3.00", text)                                        # the scored condition reads its score
        self.assertIn("**값이 아직 없음** · 다른 지표", text)
        self.assertNotIn("0.5 |", text)

    def test_a_group_without_a_metric_shows_the_metric_its_runs_recorded(self):
        root = self.make_root()
        self.register(root, {"groups": [{"display_name": "지표 없는 묶음"}],
                             "conditions": [{"display_name": "가", "group": "지표 없는 묶음",
                                             "refs": {"runs": [{"run_id": "run-a"}]}}]})
        self.write_run(root, "run-a", key="loss", series={"loss": [(3, 0.25)]})
        self.assertEqual(self.table(root), "### 지표 없는 묶음\nloss\n| 조건 | 바꾼 점 | 왜 | epoch 3 |\n"
                                           "|---|---|---|---:|\n| **가** 진행 중 |  |  | 0.25 |")

    def test_another_groups_control_leads_only_where_it_was_measured_the_same_way(self):
        root = self.make_root()
        self.register(root, {"groups": [group_spec(display_name="기준 묶음", target=None),
                                        group_spec(display_name="실험 묶음", target={"kind": "condition", "condition": "기준"})],
                             "conditions": [{"display_name": "기준", "group": "기준 묶음", "changes": "공개 모델"},
                                            {"display_name": "실험", "group": "실험 묶음"}]})
        rows = [scored("기준", 10, 20.0), scored("기준", 10, 11.0, metric={"scoring": "다른 채점"}),
                scored("실험", 10, 19.0)]
        E.run_write(root, lambda ctx: E.op_result(ctx, rows, "2026-12-31"), now=NOW + 1)
        only = self.table(root, "실험 묶음")
        self.assertEqual(rows_of(only), ["**기준**", "**실험**"])             # the better value still sits under it
        self.assertIn("| **기준** | 공개 모델 |  | 20.00 |", only)
        self.assertNotIn("11.00", only)
        self.assertNotIn("다른 채점", only)

    def test_no_value_names_three_and_counts_the_rest(self):
        root = self.make_root()
        self.register(root, {"groups": [group_spec()],
                             "conditions": [{"display_name": f"대기 {i}", "group": "가상 모델 개선"} for i in range(5)]})
        self.assertEqual(self.table(root), f"### {group_spec()['goal'].rstrip('.')}\n"
                                           "- **값이 아직 없음** · 대기 0, 대기 1, 대기 2 외 2개")

    def test_register_help_says_how_to_name_a_condition_and_what_its_change_holds(self):
        out = subprocess.run([sys.executable, str(SCRIPT), "register", "--help"], capture_output=True, text=True,
                             env=clean_env(self.home)).stdout
        text = " ".join(out.split())
        self.assertIn("says by itself what was changed", text)
        self.assertIn("what differs from the condition it is compared with", text)

    def test_a_condition_under_way_is_named_before_the_ones_that_only_wait(self):
        root = self.make_root()
        self.register(root, {"groups": [group_spec()], "conditions": [
            {"display_name": f"대기 {i}", "group": "가상 모델 개선", **({"refs": {"runs": [{"run_id": "run-on"}]}} if i == 3 else {})}
            for i in range(4)]})
        self.write_run(root, "run-on", series={}, stagnation={"state": "ok", "seconds_since_anchor": 60.0})
        self.assertIn("**값이 아직 없음** · 대기 3 진행 중, 대기 0, 대기 1 외 1개", self.table(root))

    def test_points_read_beside_the_control_are_shown_before_points_it_was_not_measured_at(self):
        root = self.make_root()
        names = (self.CONTROL, "가", "나", "다", "라")
        self.register(root, {"groups": [group_spec(target={"kind": "condition", "condition": self.CONTROL})],
                             "conditions": [{"display_name": n, "group": "가상 모델 개선"} for n in names]})
        points = {self.CONTROL: (10, 20, 30, 40, 50), "가": (5, 10, 20, 30), "나": (5, 10, 20), "다": (5, 10), "라": (5,)}
        rows = [scored(n, e, 100.0 - e) for n, epochs in points.items() for e in epochs]
        E.run_write(root, lambda ctx: E.op_result(ctx, rows, "2026-12-31"), now=NOW + 1)
        text = self.table(root)
        self.assertIn("| 조건 | 바꾼 점 | 왜 | epoch 10 | 20 | 30 | 50 |", text)     # 5 has four conditions but no control
        self.assertIn("**표에 없는 시점의 가장 새 값** · 라: epoch 5에서 95.00", text)

    def test_the_command_is_exit_zero_even_for_a_broken_or_missing_catalog(self):
        root = self.setup_root()
        ok = subprocess.run([sys.executable, str(SCRIPT), "leaderboard", "--artifact-root", str(root), "--lang", "ko"],
                            capture_output=True, text=True, env=clean_env(self.home))
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn("| **조건 가** ", ok.stdout)
        bad = self.make_root("bad", "y")
        path = E.catalog_path(bad); path.parent.mkdir(parents=True, exist_ok=True); path.write_text("{no", encoding="utf-8")
        broken = subprocess.run([sys.executable, str(SCRIPT), "leaderboard", "--artifact-root", str(bad), "--lang", "ko"],
                                capture_output=True, text=True, env=clean_env(self.home))
        self.assertEqual(broken.returncode, 0, broken.stderr)
        self.assertIn("순위표 없음", broken.stdout)
        empty = subprocess.run([sys.executable, str(SCRIPT), "leaderboard", "--artifact-root", str(self.make_root("e", "x")), "--lang", "ko"],
                               capture_output=True, text=True, env=clean_env(self.home))
        self.assertEqual(empty.returncode, 0)
        self.assertIn("실험 정본 아직 없음: `hearting run experiment_catalog register", empty.stdout)   # how to start one


class UnlinkedJobs(Base):
    """The runs no condition claims, said by job."""

    def setUp(self):
        super().setUp()
        self.root = self.make_root()
        self.register(self.root, {"groups": [group_spec()], "conditions": [
            {"display_name": "연결됨", "group": "가상 모델 개선", "refs": {"runs": [{"run_id": "linked"}]}}]})
        E.run_write(self.root, lambda ctx: E.op_result(ctx, [scored("연결됨", 1, 20.0, run_id="only-scored")],
                                                       "2026-12-31"), now=NOW + 1)
        routes = self.root / ".runtime" / "routes"
        routes.mkdir(parents=True, exist_ok=True)
        (routes / "rt-00000000000000aa.json").write_text(json.dumps(
            {"work_request": {"text": "Intent: 두 모델의 오류를 견준다. 표로 남긴다.\nWhy: 가상"}}), encoding="utf-8")
        self.run_at("linked", 1)
        self.run_at("only-scored", 2)

    def run_at(self, run_id, age, root=None, **fields):
        root = root or self.root
        self.write_run(root, run_id, status="succeeded", series={}, ended=NOW - age)
        path = root / "resource-runs" / f"{run_id}.json"
        path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), **fields}), encoding="utf-8")
        os.utime(path, (NOW - age, NOW - age))

    def tail(self):
        return E.render_leaderboard(E.status(self.root, now=NOW), None, "ko").split("\n\n")[-1]

    def test_a_job_is_one_line_named_by_its_request_else_the_run_id(self):
        self.run_at("u-1", 10, route_id="rt-00000000000000aa")
        self.run_at("u-2", 20, route_id="rt-00000000000000aa")
        self.run_at("u-3", 30)
        self.assertEqual(self.tail(), "표에 없는 실행 3건(작업 2개). 가장 최근 둘:\n- 두 모델의 오류를 견준다\n- u-3")
        with mock.patch.object(E, "TABLE_JOBS_COUNTED", 2):                    # too many runs to open: no job count
            self.assertEqual(self.tail().splitlines()[0], "표에 없는 실행 3건. 가장 최근 둘:")

    def test_a_run_with_a_value_of_a_tables_metric_is_named_first(self):
        def value(run_id, age, path, number):
            self.run_at(run_id, age, metric_summary={"latest_metrics": {"wer": {"epoch": 45, "value": number, "path": path}}})
        value("linked", 1, "/m/a.jsonl", 20.0)
        value("u-same-file", 10, "/m/a.jsonl", 20.0)        # a second reader of what the table already has
        value("u-scored", 30, "/m/b.jsonl", 16.25)
        self.run_at("u-other", 5, metric_summary={"latest_metrics": {"loss": {"epoch": 45, "value": 0.1, "path": "/m/c"}}})
        self.run_at("u-broken", 6, metric_summary={"latest_metrics": {"wer": 3}})
        (self.root / "resource-runs" / "only-scored.json").write_text("{not json", encoding="utf-8")
        def sections():
            return E.render_leaderboard(E.status(self.root, now=NOW), None, "ko").split("\n\n")[-2:]
        head = "표의 지표로 값이 나왔는데 표에 없는 최근 실행(그 조건에 연결하면 나옴):\n"
        self.assertEqual(sections()[0], head + "- u-scored: 16.25@45")
        self.assertTrue(sections()[1].startswith("표에 없는 실행 4건"))
        with mock.patch.object(E, "TABLE_JOBS_COUNTED", 4), mock.patch.object(E, "TABLE_NAMES", 1):
            self.run_at("u-older", 90)                  # past the limit: the jobs before it are still read for a value
            self.assertEqual(sections()[0], head + "- u-scored: 16.25@45")
        value("linked", 1, "/m/a.jsonl", 20.0)
        path = self.root / "resource-runs" / "u-same-file.json"     # it went on reading after the linked one ended
        path.write_text(path.read_text(encoding="utf-8").replace('"epoch": 45', '"epoch": 50'), encoding="utf-8")
        self.assertIn("- u-same-file: 20.00@50", sections()[0])

    def test_the_campaigns_job_title_comes_first(self):
        spec = importlib.util.spec_from_file_location("experiment_meta_fixture", SCRIPT.with_name("artifact_meta.test.py"))
        fixture = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fixture)
        self.addCleanup(fixture.tearDownModule)
        template = fixture.template()
        campaign = template["campaigns"]["alpha"]
        root = self.base / "meta" / ".agent_reports"
        shutil.copytree(template["path"], root)
        cycle = campaign["cycles"][0]
        fixture.M.run_write(root, lambda ws: fixture.M.op_set(ws, campaign["campaign_id"], cycle,
                                                              {"title": "저장본을 가상 회의에 평가"}),
                            now=NOW, actor_by="human")
        self.register(root, {"groups": [group_spec()], "conditions": [{"display_name": "가", "group": "가상 모델 개선"}]})
        self.run_at("u-1", 10, root=root, campaign_id=campaign["campaign_id"], cycle_id=cycle)
        text = E.render_leaderboard(E.status(root, now=NOW), None, "ko")
        self.assertEqual(text.split("\n\n")[-1], "표에 없는 실행 1건(작업 1개). 가장 최근 하나:\n- 저장본을 가상 회의에 평가")


class Values(Base):
    """RV-PR1607-1113 #2: a value measured in another metric never takes the group's unit, latest or best."""

    def test_mismatched_metric_unit(self):
        root = self.make_root()
        self.two_conditions(root)  # declared: wer (%)
        self.write_run(root, "run-a", key="loss", series={"loss": [(1, 0.5), (2, 0.7)]})
        self.write_run(root, "run-b", series={"wer": [(2, 18.0)]})
        summary = rp.metric_summary([{"epoch": 2, "split": "valid", "metrics": {"loss": 0.7}}],
                                    decision_metric="loss", direction="min")
        line = E.notice_line(E.describe_observation(root, "run-a", None, summary), "ko")
        self.assertNotIn("0.7%", line)
        self.assertIn("최근 0.7 (loss)@2", line)                      # the metric it was measured in, by name
        report = E.status(root, now=NOW)
        row = self.cond(report, "12px 이하 작은 글자 유지")
        self.assertEqual((row["latest"]["key"], row["best"]["key"]), ("loss", "loss"))  # best keeps its metric too
        board = E.render_leaderboard(report, lang="ko")
        self.assertNotIn("0.7", board)                                       # a loss is never a cell of the WER table
        self.assertIn("**값이 아직 없음** · 12px 이하 작은 글자 유지 진행 중", board)
        self.assertIn("| **작은 글자 제외** 진행 중 |  |  | 18.00 |", board)
        stale = E.render_leaderboard(E.status(root, now=NOW + 3600), lang="ko")   # no observation for an hour
        self.assertNotIn("진행 중", stale)
        status_line = next(text for text in E.render_status(report, "ko").splitlines() if text.startswith("- 12px"))
        self.assertNotIn("0.7%", status_line)
        self.assertIn("0.7 (loss)@2", status_line)


class CardNames(Base):
    """`catalog_brief`, `card_context`: the catalog's names for the card writing guide and the start context."""

    def setup_root(self, extra=0):
        root = self.make_root()
        self.register(root, {"groups": [group_spec()], "conditions": [
            {"display_name": "잔향 줄임", "group": "가상 모델 개선", "aliases": ["rev-a", "E"],
             "refs": {"runs": [{"run_id": "run-1", "row_id": "arm-1"}]}},
            {"display_name": "잡음 줄임", "group": "가상 모델 개선", "aliases": ["noise-b"],
             "refs": {"runs": [{"run_id": "run-2"}]}}] + [
            {"display_name": f"추가 조건 {i:02d}", "group": "가상 모델 개선"} for i in range(extra)]})
        E.run_write(root, lambda ctx: E.op_rename(ctx, "잡음 줄임", "잡음 섞기"), now=NOW + 1)   # `잡음 줄임` is now a former name
        return root, E.load(root).doc

    def test_the_brief_shrinks_in_steps_and_ends_at_the_table_command(self):
        root, doc = self.setup_root(extra=40)
        path = str(E.catalog_path(root))
        full = E.catalog_brief(doc, path, 4000, "ko")
        self.assertIn("목표: Letters Dev에서 wide WER이 small 20.25%보다 낮은가", full)
        self.assertTrue(full.startswith("실험 정본: "))
        self.assertTrue(full.endswith("조건은 이 이름으로 부른다"))
        sizes = []
        for limit in (360, 600):
            brief = E.catalog_brief(doc, path, limit, "ko")
            self.assertLessEqual(len(brief.encode("utf-8")), limit)
            self.assertIn("잔향 줄임", brief)
            self.assertIn("외 ", brief)                                    # the names left out are counted
            sizes.append(len(brief.encode("utf-8")))
        self.assertLessEqual(sizes[0], sizes[1])
        table = "결과 표(그대로 붙인다): hearting run experiment_catalog leaderboard"
        self.assertTrue(all(table in E.catalog_brief(doc, path, n, "ko") for n in (360, 600, 4000)))
        only = E.catalog_brief(doc, path, len(table.encode("utf-8")), "ko")
        self.assertEqual(only, table)                                      # no room for names: the table command only
        self.assertEqual(E.catalog_brief(doc, path, 5, "ko"), "")
        self.assertEqual(E.catalog_brief({"groups": [{"id": "g"}], "conditions": []}, path, 600, "ko"), "")

    def test_card_context_needs_an_ok_catalog_with_a_named_condition(self):
        root, _doc = self.setup_root()
        sub = root.parent / "deep" / "inside"
        sub.mkdir(parents=True)
        self.assertEqual(E.card_context(root.parent)[0], root)
        self.assertEqual(E.card_context(str(sub)), None if E.root_for_cwd(sub) is None else E.card_context(str(sub)))
        self.assertIsNone(E.card_context(None))
        self.assertIsNone(E.card_context(self.base / "nowhere"))
        E.catalog_path(root).write_text("{no", encoding="utf-8")
        self.assertIsNone(E.card_context(root.parent))


class Scan(Base):
    """`scan_text`: internal names said without their catalog name. Advice only."""

    def setup_root(self):
        root = self.make_root()
        self.register(root, {"groups": [group_spec()], "conditions": [
            {"display_name": "잔향 줄임", "group": "가상 모델 개선", "aliases": ["E", "rev-a"],
             "refs": {"runs": [{"run_id": "run-1", "row_id": "arm-1"}]}},
            {"display_name": "잡음 줄임", "group": "가상 모델 개선", "aliases": ["noise-b"],
             "refs": {"runs": [{"run_id": "run-2"}]}}]})
        E.run_write(root, lambda ctx: E.op_rename(ctx, "잡음 줄임", "잡음 섞기"), now=NOW + 1)   # the old name is now a former name
        return root, E.load(root).doc

    def kinds(self, text, doc, **kw):
        return [(row["token"], row["kind"], row["name"], row["line"], row["col"]) for row in E.scan_text(text, doc, **kw)]

    def test_a_run_id_an_alias_and_a_former_name_are_found_with_their_place_and_name(self):
        _root, doc = self.setup_root()
        text = "먼저 run-1:arm-1 을 보고,\n그다음 rev-a 와 잡음 줄임, 마지막으로 run-2 를 본다."
        self.assertEqual(self.kinds(text, doc), [
            ("run-1:arm-1", "run-id", "잔향 줄임", 1, 4),
            ("rev-a", "alias", "잔향 줄임", 2, 5),
            ("잡음 줄임", "former-name", "잡음 섞기", 2, 13),
            ("run-2", "run-id", "잡음 섞기", 2, 26)])

    def test_the_catalog_name_in_the_same_text_silences_that_conditions_tokens_only(self):
        _root, doc = self.setup_root()
        self.assertEqual(self.kinds("잔향 줄임(run-1)과 run-2", doc), [("run-2", "run-id", "잡음 섞기", 1, 15)])
        self.assertEqual(self.kinds("잔향 줄임(run-1)과 잡음 섞기(run-2)", doc), [])

    def test_a_one_letter_alias_is_too_common_to_judge_and_a_token_counts_only_whole(self):
        _root, doc = self.setup_root()
        self.assertEqual(self.kinds("E는 좋고 E1과 base-E 와 Eagle 은 아니다", doc), [])   # `E` is registered, yet only a letter
        self.assertEqual(self.kinds("A와 B와 F는 정본에 없다", doc), [])        # nothing is guessed for unregistered letters
        self.assertEqual([row[0] for row in self.kinds("rev-ab 와 xrev-a 는 다르고 (rev-a)는 같다", doc)], ["rev-a"])

    # --- a wrong warning is worse than a missed one (review RV-PR1608-1113, finding 2) ---------------------

    def common_alias_root(self):
        """The review's catalog: one condition answering to `base`, `v2`, `0.3`, `E`, `oldname`, and `keep012`."""
        root = self.make_root("common")
        self.register(root, {"groups": [{"display_name": "소리 실험", "goal": "기준보다 낮은가"}], "conditions": [
            {"display_name": "잔향 감소", "group": "소리 실험", "aliases": ["E", "v2", "base", "0.3", "oldname", "keep012"],
             "refs": {"runs": [{"run_id": "run-rev-1", "row_id": "arm-1"}]}}]})
        E.run_write(root, lambda ctx: E.op_rename(ctx, "잔향 감소", "잔향 더 감소"), now=NOW + 1)   # `잔향 감소` is a former name now
        return E.load(root).doc

    def test_the_reviews_seven_ordinary_phrases_get_no_warning(self):
        doc = self.common_alias_root()
        for text in ("base.py 파일을 연다", "/tmp/base/output", "https://example.org/base", "`base = 1`",
                     "git rebase base", "버전 v2를 설치한다", "오차는 0.3이다"):
            with self.subTest(text=text):
                self.assertEqual(E.scan_text(text, doc), [])

    def test_a_clear_name_is_quiet_inside_code_quotes_paths_files_commands_and_options(self):
        doc = self.common_alias_root()
        for text in ("```\nrun-rev-1\n```", "    run-rev-1 = 1", "\trun-rev-1", "> run-rev-1 로 가자",
                     '"run-rev-1은 바꾸지 마"', "“run-rev-1은 그대로”", "`run-rev-1`", "/tmp/run-rev-1/log",
                     r"C:\work\run-rev-1\out", "run-rev-1.log 를 본다", "./run-rev-1", "https://x.example/run-rev-1",
                     "$ python3 train.py run-rev-1", "그다음 git log run-rev-1 를 본다", "--run run-rev-1", "run=run-rev-1",
                     "run-rev-1=좋음", "@run-rev-1", "#run-rev-1", "오차 0.3 과 1e-3, 2026-11-13, v2.1, E 와 base"):
            with self.subTest(text=text):
                self.assertEqual(E.scan_text(text, doc), [])

    def test_a_real_run_id_a_former_name_and_an_identifier_alias_still_warn(self):
        doc = self.common_alias_root()
        self.assertEqual(self.kinds("run-rev-1은 진행 중이고 잔향 감소는 예전 이름이다.\n(keep012)을 확인", doc), [
            ("run-rev-1", "run-id", "잔향 더 감소", 1, 1),
            ("잔향 감소", "former-name", "잔향 더 감소", 1, 19),
            ("keep012", "alias", "잔향 더 감소", 2, 2)])
        self.assertEqual([row[0] for row in self.kinds("- run-rev-1:arm-1 결과\n    - run-rev-1 다시", doc)],
                         ["run-rev-1:arm-1", "run-rev-1"])                 # a nested list item is prose, not code
        self.assertEqual([row[0] for row in self.kinds("run-rev-1. 끝", doc)], ["run-rev-1"])   # a full stop is not a file name
        self.assertEqual(self.kinds("예전 이름 oldname을 정리", doc), [])     # a plain-word alias is not clear enough

    # --- one lookup table, not one catalog walk per token (review RV-PR1608-1113, finding 1) --------------

    def big_doc(self, n, parent="a"):
        root = self.make_root(f"big{n}", parent)
        self.register(root, {"groups": [{"display_name": "규모 시험"}], "conditions": [
            {"display_name": f"조건 {i}", "group": "규모 시험", "aliases": [f"alias{i}x{j}" for j in range(4)],
             "refs": {"runs": [{"run_id": f"run-{i}-a"}]}} for i in range(n)]})
        return E.load(root).doc

    def test_fields_share_one_table_and_the_lookups_do_not_grow_with_the_catalog(self):
        from unittest import mock
        fields = [("understanding", "일반적인 질문입니다"), ("q", "어떤 작업을 할까요"), ("l0", "그대로 진행"),
                  ("m0", "추가 변경 없이 진행"), ("l1", "나중에 진행"), ("m1", "run-3-a 와 alias7x2 는 대기")]
        counts = {}
        for n in (32, 256):
            doc = self.big_doc(n)
            calls = {"index": 0, "claims": 0, "resolve": 0, "fold": 0}
            real_index, real_claims, real_resolve, real_fold = E.scan_index, E._claims, E.resolve_ex, E._fold

            def counted(key, real):
                def call(*args, **kwargs):
                    calls[key] += 1
                    return real(*args, **kwargs)
                return call
            with mock.patch.object(E, "scan_index", counted("index", real_index)), \
                    mock.patch.object(E, "_claims", counted("claims", real_claims)), \
                    mock.patch.object(E, "resolve_ex", counted("resolve", real_resolve)):
                hits = E.scan_fields(fields, doc)
                index = real_index(doc)
                with mock.patch.object(E, "_fold", counted("fold", real_fold)):
                    self.assertEqual(E.scan_fields(fields, doc, index=index), hits)
            self.assertEqual([(h["field"], h["token"]) for h in hits], [("m1", "run-3-a"), ("m1", "alias7x2")])
            self.assertEqual((calls["index"], calls["claims"], calls["resolve"]), (1, 0, 0))   # one table per question
            counts[n] = calls["fold"]
        self.assertEqual(counts[32], counts[256])                         # scanning texts never walks the catalog
        self.assertEqual(counts[256], 1)                                  # one fold of the question for the names
        named = E.scan_fields([("understanding", "조건 3 을 다룬다"), ("m1", "run-3-a 와 alias7x2")], self.big_doc(32, "again"))
        self.assertEqual([h["token"] for h in named], ["alias7x2"])        # a name in one field counts for all

    def test_unlinked_runs_are_reported_with_no_name_and_the_longest_token_wins_an_overlap(self):
        _root, doc = self.setup_root()
        self.assertEqual(self.kinds("host-a-20261111-stray 도 보인다", doc, unlinked=["host-a-20261111-stray"]),
                         [("host-a-20261111-stray", "unregistered-run", None, 1, 1)])
        self.assertEqual(len(E.scan_text("run-1:arm-1", doc)), 1)                  # not `run-1` and `run-1:arm-1`

    def test_a_token_two_conditions_answer_to_is_left_alone_and_nothing_raises(self):
        _root, doc = self.setup_root()
        doc["conditions"][1]["aliases"].append("rev-a")                            # now ambiguous
        self.assertEqual([row[0] for row in self.kinds("rev-a run-2", doc)], ["run-2"])
        self.assertEqual(E.scan_text(None, doc), [])
        self.assertEqual(E.scan_text("run-1", None), [])
        self.assertEqual(E.scan_text("run-1", {"conditions": "broken"}), [])

    def test_the_command_reads_stdin_and_a_file_and_is_exit_zero_even_for_a_broken_catalog(self):
        root, _doc = self.setup_root()
        run = lambda *args, text="": subprocess.run([sys.executable, str(SCRIPT), "scan", "--artifact-root", str(root), *args],  # noqa: E731
                                                   input=text, capture_output=True, text=True, env=clean_env(self.home))
        result = run(text="rev-a 와 host-a-20261111-stray")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["catalog"]["status"], "ok")
        self.assertEqual([w["token"] for w in report["warnings"]], ["rev-a"])     # the unlinked run needs a run record to be known
        self.write_run(root, "host-a-20261111-stray")
        report = json.loads(run(text="rev-a 와 host-a-20261111-stray").stdout)
        self.assertEqual([(w["token"], w["kind"]) for w in report["warnings"]], [("rev-a", "alias"), ("host-a-20261111-stray", "unregistered-run")])
        path = self.base / "q.txt"
        path.write_text("잔향 줄임 과 run-2\n", encoding="utf-8")
        self.assertEqual([w["token"] for w in json.loads(run("--file", str(path)).stdout)["warnings"]], ["run-2"])
        bad = self.make_root("bad", "y")
        target = E.catalog_path(bad); target.parent.mkdir(parents=True, exist_ok=True); target.write_text("{no", encoding="utf-8")
        broken = subprocess.run([sys.executable, str(SCRIPT), "scan", "--artifact-root", str(bad)], input="run-1",
                                capture_output=True, text=True, env=clean_env(self.home))
        self.assertEqual(broken.returncode, 0)
        self.assertEqual(json.loads(broken.stdout)["warnings"], [])
        self.assertEqual(run("--file", str(self.base / "missing.txt")).returncode, 0)


class BaselineUnit(Base):
    def test_unit_mismatch_gives_a_raw_baseline_and_no_delta(self):
        """RV-PR1596-R2: a baseline measured in another unit is a number, not a value in this group's unit."""
        group = {"metric": {"key": "si_sdr", "unit": "dB", "direction": "max", "split": "validation", "scoring": "s"},
                 "target": {"kind": "condition", "condition": "cnd_x"}}
        control = {"key": "si_sdr", "unit": "%", "direction": "max", "split": "validation", "scoring": "s"}
        point = {"key": "si_sdr", "epoch": 3, "value": 9.0}
        result = E.compare(group, point, {"key": "si_sdr", "epoch": 3, "value": 3.0}, control)
        self.assertEqual((result["state"], result["reason"]), ("not-comparable", "unit-mismatch"))
        self.assertIsNone(result["delta"])
        self.assertEqual(result["baseline"]["value"], 3.0)
        self.assertNotIn("unit", result["baseline"])


class Results(Base):
    """`register --why`, editing by name, and `conditions[].results`.  Names and values are invented."""

    LONG = "campaigns/2026-01-01_imaginary-campaign/2026-01-02_imaginary-work/artifacts/report/REPORT.md"

    def cli(self, root, *args, ok=True):
        done = subprocess.run([sys.executable, str(SCRIPT), *args, "--artifact-root", str(root)],
                              capture_output=True, text=True, timeout=60, env=clean_env(self.home))
        self.assertEqual(done.returncode, 0 if ok else 2, done.stdout + done.stderr)
        return json.loads(done.stdout)

    def conditions(self, root):
        return E.load(root).doc["conditions"]

    def events(self, root):
        return [json.loads(line) for path in sorted((root / H.HISTORY_REL).glob("*/*.jsonl"))
                for line in path.read_text(encoding="utf-8").splitlines()]

    def one_group(self, root):
        self.register(root, {"groups": [group_spec()], "conditions": [
            {"display_name": "가상 조건", "group": "가상 모델 개선", "aliases": ["toy"],
             "refs": {"runs": [{"run_id": "run-a"}]}}]})

    def test_a_name_the_group_already_has_is_edited_and_its_runs_and_aliases_grow(self):
        root = self.make_root()
        self.one_group(root)
        before = self.conditions(root)[0]["id"]
        out = self.cli(root, "register", "--group-name", "가상 모델 개선", "--goal", "새 목표", "--condition-name",
                       "가상 조건", "--why", "짧은 잔향에서 놓침", "--alias", "toy", "--alias", "toy2",
                       "--run", "run-a", "--run", "run-b")
        self.assertEqual(out["status"], "applied")
        doc = E.load(root).doc
        self.assertEqual([(g["display_name"], g["goal"], g["metric"]["key"]) for g in doc["groups"]],
                         [("가상 모델 개선", "새 목표", "wer")])
        (cond,) = doc["conditions"]
        self.assertEqual((cond["id"], cond["problem"], cond["aliases"], cond["former_names"]),
                         (before, "짧은 잔향에서 놓침", ["toy", "toy2"], []))
        self.assertEqual([ref["run_id"] for ref in cond["refs"]["runs"]], ["run-a", "run-b"])
        self.cli(root, "register", "--condition-name", "가상 조건", "--why", "다시 적은 까닭")  # no group, one name
        self.assertEqual([c["problem"] for c in self.conditions(root)], ["다시 적은 까닭"])

    def test_the_same_name_in_another_group_is_left_alone_and_asks_for_the_group(self):
        root = self.make_root()
        self.one_group(root)
        self.cli(root, "register", "--group-name", "둘째 묶음", "--condition-name", "가상 조건", "--why", "둘째")
        self.assertEqual([c["problem"] for c in self.conditions(root)], ["", "둘째"])
        before = E.catalog_path(root).read_bytes()
        for args in (("register", "--condition-name", "가상 조건", "--why", "어느 것"),
                     ("result", "가상 조건", "--value", "1.5", "--measured-on", "가상 자료")):
            refused = self.cli(root, *args, ok=False)
            self.assertEqual(refused["error"], "condition-ambiguous")
            for part in ("가상 모델 개선", "둘째 묶음", "give"):
                self.assertIn(part, refused["detail"])
            self.assertEqual(E.catalog_path(root).read_bytes(), before)
        self.cli(root, "register", "--group", "둘째 묶음", "--condition-name", "가상 조건", "--why", "둘째를 고침")
        first, second = self.conditions(root)
        self.assertEqual((first["problem"], second["problem"]), ("", "둘째를 고침"))
        picked = self.cli(root, "result", "가상 조건", "--group", "가상 모델 개선", "--value", "1.5",
                          "--measured-on", "가상 자료")
        self.assertEqual(picked["result"]["results"][0]["condition"], first["id"])
        by_id = self.cli(root, "result", second["id"], "--group", "가상 모델 개선", "--value", "2.5",
                         "--metric", "wer", "--direction", "min", "--measured-on", "가상 자료")
        self.assertEqual(by_id["result"]["results"][0]["condition"], second["id"])

    def test_two_groups_of_one_name_are_named_by_id_and_nothing_is_written(self):
        root = self.make_root()
        self.register(root, {"groups": [group_spec(), group_spec()]})  # two rows of one spec stay two
        ids = [g["id"] for g in E.load(root).doc["groups"]]
        before = E.catalog_path(root).read_bytes()
        refused = self.cli(root, "register", "--group-name", "가상 모델 개선", "--goal", "g", ok=False)
        self.assertEqual(refused["error"], "group-ambiguous")
        self.assertTrue(all(i in refused["detail"] for i in ids))
        self.assertEqual(E.catalog_path(root).read_bytes(), before)

    def test_a_result_takes_the_groups_metric_and_is_replaced_at_the_same_time_point_only(self):
        root = self.make_root()
        self.one_group(root)
        base = ("result", "toy", "--measured-on", "가상 평가 자료 · 7채널", "--split", "test", "--scoring", "cont")
        first = self.cli(root, *base, "--value", "12.3", "--epoch", "30", "--run", "run-a", "--evidence", self.LONG)
        (entry,) = first["result"]["results"]
        self.assertEqual((entry["action"], entry["result"]["metric"]),
                         ("added", {"key": "wer", "unit": "%", "direction": "min", "split": "test", "scoring": "cont"}))
        self.assertEqual(self.cli(root, *base, "--value", "11.0", "--epoch", "40")["result"]["results"][0]["action"],
                         "added")
        again = self.cli(root, *base, "--value", "11.9", "--epoch", "30", "--note", "다시 잼")["result"]["results"][0]
        self.assertEqual((again["action"], again["previous"]["value"]), ("replaced", 12.3))
        rows = self.conditions(root)[0]["results"]
        self.assertEqual([(r["epoch"], r["value"]) for r in rows], [(30, 11.9), (40, 11.0)])
        # the replaced value is readable in history though the row, and the list, are too long to keep whole
        self.assertGreater(len(H.canonical(rows)), H.VALUE_LIMIT)
        replaced = [e for e in self.events(root) if e["field"].endswith(".results[0].value")]
        self.assertEqual([(e["before"], e["after"]) for e in replaced], [({"value": 12.3}, {"value": 11.9})])
        # other data, other scoring, another metric: each is its own line
        for extra in (("--measured-on", "가상 평가 자료 · 1채널"), ("--scoring", "utt"),
                      ("--metric", "toy_snr", "--direction", "max")):
            out = self.cli(root, *base, "--value", "3", "--epoch", "30", *extra)["result"]["results"][0]
            self.assertEqual(out["action"], "added", extra)
        self.assertEqual(out["result"]["metric"], {"key": "toy_snr", "direction": "max", "split": "test",
                                                   "scoring": "cont"})  # nothing of the group's unit
        # a value that could not be measured stays in words; without epoch or checkpoint the date is the time
        day = ("result", "toy", "--measured-on", "가상 짧은 자료", "--value", "null", "--note", "가상 메모리 부족")
        self.cli(root, *day, "--measured-at", "2026-01-02")
        self.assertEqual(self.cli(root, *day, "--measured-at", "2026-01-03")["result"]["results"][0]["action"], "added")
        self.assertEqual(self.cli(root, *day, "--measured-at", "2026-01-02")["result"]["results"][0]["action"],
                         "replaced")
        row = self.cond(self.cli(root, "status", "--json"), "가상 조건")
        self.assertEqual(row["results"], self.conditions(root)[0]["results"])
        self.assertIsNone(row["results"][-1]["value"])

    def test_several_rows_come_from_a_file_all_or_nothing(self):
        root = self.make_root()
        self.one_group(root)
        rows = [{"condition": "toy", "value": 4.0, "measured_on": "가상 A", "checkpoint": "epoch 26–30 평균",
                 "output_dir": "/nowhere/out"},
                {"condition": "run-a", "value": 5.0, "measured_on": "가상 B", "metric": {"split": "test"}}]
        path = self.base / "rows.json"
        for text in (json.dumps(rows), "\n".join(json.dumps(r) for r in rows) + "\n"):
            path.write_text(text, encoding="utf-8")
            self.cli(root, "result", "--file", str(path))
        stored = self.conditions(root)[0]["results"]
        self.assertEqual([(r["value"], r["metric"]["split"]) for r in stored], [(4.0, "validation"), (5.0, "test")])
        before = E.catalog_path(root).read_bytes()
        for bad, code in (({"condition": "toy", "value": 1, "measured_on": "x", "epcoh": 3}, "result-field-unknown"),
                          ({"condition": "toy", "measured_on": "x"}, "schema-invalid"),
                          ({"condition": "toy", "value": 1}, "schema-invalid"),
                          ({"condition": "없는 것", "value": 1, "measured_on": "x"}, "condition-unknown")):
            path.write_text(json.dumps([{**rows[0], "value": 9.0}, bad]), encoding="utf-8")
            self.assertEqual(self.cli(root, "result", "--file", str(path), ok=False)["error"], code, bad)
            self.assertEqual(E.catalog_path(root).read_bytes(), before)

    def test_merge_carries_the_results_and_names_the_line_it_could_not_keep(self):
        root = self.make_root()
        self.one_group(root)
        self.register(root, {"conditions": [{"display_name": "겹친 조건", "group": "가상 모델 개선"}]})
        for name, value, epoch in (("가상 조건", "7.0", "1"), ("겹친 조건", "8.0", "1"), ("겹친 조건", "9.0", "2")):
            self.cli(root, "result", name, "--value", value, "--epoch", epoch, "--measured-on", "가상 자료")
        out = self.cli(root, "merge", "겹친 조건", "--into", "가상 조건")
        self.assertEqual([r["value"] for r in out["result"]["dropped_results"]], [8.0])
        (cond,) = self.conditions(root)
        self.assertEqual([r["value"] for r in cond["results"]], [7.0, 9.0])
        gone = [e["before"].get("value") for e in self.events(root)
                if e["operation"] == "delete" and e["field"].endswith("].value")]
        self.assertEqual(gone, [8.0])

    def test_a_line_is_told_apart_by_how_and_when_it_was_measured(self):
        one = {"metric": {**METRIC, "split": "test"}, "value": 1.0, "measured_on": "가상 자료", "epoch": 30,
               "checkpoint": None, "measured_at": "2026-01-01"}
        self.assertEqual(E._result_slot(one), E._result_slot({**one, "value": 2.0, "measured_at": "2026-02-02"}))
        for change in ({"metric": {**one["metric"], "key": "cer"}}, {"metric": {**one["metric"], "split": "validation"}},
                       {"metric": {**one["metric"], "scoring": "other"}}, {"measured_on": "다른 자료"},
                       {"epoch": 31}, {"checkpoint": "평균"}, {"epoch": None}):
            self.assertNotEqual(E._result_slot(one), E._result_slot({**one, **change}), change)

    def test_evidence_under_the_root_is_kept_relative(self):
        root = self.make_root()
        self.one_group(root)
        for epoch, given, kept in (("1", str(root / "campaigns/c/REPORT.md"), "campaigns/c/REPORT.md"),
                                   ("2", "/elsewhere/REPORT.md", "/elsewhere/REPORT.md"),
                                   ("3", "campaigns/c/REPORT.md", "campaigns/c/REPORT.md")):
            self.cli(root, "result", "toy", "--value", "1", "--epoch", epoch, "--measured-on", "가상 자료",
                     "--evidence", given)
            self.assertEqual(self.conditions(root)[0]["results"][-1]["evidence"], kept)

    def test_a_table_without_results_reads_and_writes_as_before(self):
        root = self.make_root()
        self.one_group(root)
        self.cli(root, "rename", "toy", "--name", "가상 조건 v2")
        self.assertNotIn("results", self.conditions(root)[0])
        self.assertEqual(self.cond(E.status(root, now=NOW), "가상 조건 v2")["results"], [])


class NoLeftovers(Base):
    def test_zz_no_child_process_is_left(self):
        with self.assertRaises(ChildProcessError):
            os.waitpid(-1, os.WNOHANG)


if __name__ == "__main__":
    unittest.main()
