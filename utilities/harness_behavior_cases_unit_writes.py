#!/usr/bin/env python3
"""Unit routes past read-only review and lookup units, on the three harnesses (`harness_behavior_scenarios.py`).

``unit-route-stage``
    The depth-0 session runs ``compose --start --unit analysis/analyze --field code``. The unit is
    read-only and its head says ``worker_type: stage``: the start launches it as the unit route's one
    depth-1 leg (it was refused ``owner-tuple-required`` before), the worker writes its report and ends,
    the route closes and the session is woken with the sealed summary.

``unit-route-writes-ephemeral``
    The depth-0 session runs ``compose --start --unit material/pdf-extract --field research --ephemeral``.
    The unit writes only its own output folder (``writes: output``): its first instruction names that
    folder once, the worker writes a file there and a report naming it, and ends. The file is in the
    scratch root's cycle (``units/unit/``), nothing is added to the project's artifact folder, the
    caller's worktree is unchanged (``git status``), and the notice's ``Answer:`` carries the file's path.

The oracle reads the registry row, the files and the requests the fixture model received. Synthetic data
stays under the fixture root.
"""
from __future__ import annotations

import re
import shlex
import subprocess
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness_behavior_scenarios import Reply  # noqa: E402
import harness_behavior_cases_unit_route as unit  # noqa: E402
from harness_behavior_cases_unit_nested import ANSWER, EphemeralScenario, _shells  # noqa: E402
from harness_behavior_cases_e import _base  # noqa: E402

FILE_NAME = "figure-01.txt"
OUTPUT_LINE = re.compile(r"Your output folder is (\S+)/: the unit text's")


class UnitRouteStageScenario(unit.UnitRouteScenario):
    name = "unit-route-stage"
    summary = ("A read-only unit whose head says worker_type: stage (analysis/analyze) starts as a unit route's "
               "one leg, ends and closes the route like a review leg.")
    unit_name = "analysis/analyze"
    unit_args = ("--field", "code")
    worker_type = "stage"
    wake_marker = "report.md"   # a stage leg's summary names its report; the blocking-findings item is a review's


class UnitRouteWritesEphemeralScenario(EphemeralScenario):
    name = "unit-route-writes-ephemeral"
    summary = ("A unit that writes only its own folder (material/pdf-extract) opened with --ephemeral: its file stays "
               "in the scratch cycle's units/unit/, the project's folders are unchanged and the answer names the file.")
    unit_name = "material/pdf-extract"
    answer_lines = 1
    report_head = "SUCCESS"

    def compose_shell(self, run):
        return super().compose_shell(run).replace(" --ephemeral ", " --field research --ephemeral ")

    def script(self, run):
        self.worker_end = threading.Event()

        def answer(record, earlier):
            text, last = record["text"], record["last_text"]
            if unit.side_request(record):
                return Reply("TITLE: fixture unit route\nNOW: fixture")
            if "Dispatch metadata:" in text and unit.WORK in text:
                found = OUTPUT_LINE.search(text)
                run.evidence["output_line_count"] = len(OUTPUT_LINE.findall(text))
                folder = found.group(1) if found else "/nonexistent"
                made = f"{folder}/{FILE_NAME}"
                body = f"{self.report_head}\n\n- {ANSWER} line 0: made {made}\n"
                target = f"{folder}/report.md"
                if not any("report.md" in s for s in _shells(earlier, unit.WORK)):
                    return Reply(shell=(f"mkdir -p '{folder}' && printf %s 'fixture figure' > '{made}' && "
                                        f"printf %s {shlex.quote(body)} > '{target}'"))
                return Reply(f"artifact: {target}\nverdict: PASS\nblocker: none", gate=self.worker_end)
            if record["last_kind"] == "tool":
                return Reply("The unit route runs; I will continue when its result arrives.")
            if unit.START in last and not any(r["reply"].get("shell") for r in earlier):
                return Reply(shell=self.compose_shell(run))
            return Reply("Nothing new.")
        return answer

    def drive(self, run):
        status = lambda: subprocess.run(["git", "--no-optional-locks", "-C", str(run.home.workspace), "status", "--porcelain"],  # noqa: E731
                                        text=True, capture_output=True, env=run.home.env).stdout
        self.git_before = status()
        verdict = super().drive(run)
        run.evidence["git_status_changed"] = status() != self.git_before
        return verdict if verdict != "pass" or not run.evidence["git_status_changed"] else "fail"

    def verdict(self, run, ev, rows, notice):
        scratch = Path(rows[-1].get("artifact_root", "")) if rows else None
        made = sorted(str(p) for p in scratch.rglob(FILE_NAME)) if scratch and scratch.is_dir() else []
        ev["made_files"] = made
        ev["made_in_unit_folder"] = bool(made) and all("/units/unit/" in p for p in made)
        ev["answer_names_the_file"] = bool(made) and made[0] in (notice or {}).get("text", "")
        ok = (super().verdict(run, ev, rows, notice) == "pass" and ev.get("output_line_count") == 1
              and ev["made_in_unit_folder"] and ev["answer_names_the_file"])
        return "pass" if ok else "fail"


SCENARIOS = [UnitRouteStageScenario, UnitRouteWritesEphemeralScenario]
