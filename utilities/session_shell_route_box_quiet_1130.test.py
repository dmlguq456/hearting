"""11-30: the side ROUTE box reads quieter.

* a route's and a worker's NOW take one row (cut with `…`), never two;
* the owner's and worker's CTX stands on their identity row, beside the model (no row of its own, no word `CTX`), for a unit
  route's worker too;
* a unit route whose field is `other` shows the unit's last word (`explore`), Fleet's same cell too, from one function;
* the rows the box no longer needs are not taken from the rest of the panel: the same fixture keeps its NOW rows at a lower height,
  and at every height the panel keeps its rows, its widths and every route's title.
"""
import os
import sys

if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [
        sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"),
        "--direct-run", sys.executable, *sys.orig_argv[1:],
    ])

import json
import re
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from tools.fleet import session_panel
from tools.fleet.explorer import live, tables
from tools.fleet.explorer.grid import cell_width
from tools.fleet.palette import route_word, style_components

ROOT = Path(__file__).resolve().parents[1]
RENDERER = ROOT / "utilities/session-shell/panel-view.cjs"
NOW = 10_000.0
LONG = "Compare every panel width against the sample layouts and write down which rows moved when the height shrank"


def part(text, key="dim"):
    return {"text": text, **style_components(key)}


def paint(row):
    row["paint"] = {name: part(row[name], row[key]) for name, key in (
        ("glyph", "glyph_key"), ("harness", "harness_key"), ("model_text", "model_key"),
        ("effort", "effort_key"), ("ctx", "ctx_key"),
    ) if row.get(name)}
    for name in ("gauge", "gauge5", "gauge_row"):
        if row.get(name):
            row["paint"][name] = [part(*piece) for piece in row[name]]
    if row.get("now"):
        row["paint"]["now"] = row["now"]
    if "owner_paint" in row:
        paint(row["owner_paint"])
        row["owner_paint"] = row["owner_paint"]["paint"]
    for child in row.get("workers_live", []) + row.get("called", []):
        paint(child)


def worker(harness, model, effort, context, now, minutes, **extra):
    return {"harness": harness, "model": model, "effort": effort, "ctx_pct": context, "now": now,
            "marker": "working", "role": "worker", "stage": "layout", "since": NOW - 60 * minutes, **extra}


def routes():
    team = {"id": "rt-team", "title": "Quiet the route box in the session panel", "state": "working", "shape": "staged",
            "capability": "autopilot-code", "field": "code", "intensity": "standard", "role": "worker", "elapsed_min": 112,
            "owner_doer": {"harness": "claude", "model": "Opus 5.5", "effort": "xhigh", "ctx_pct": 41, "now": LONG},
            "stages": [{"name": "plan", "st": "done"}, {"name": "layout", "st": "active"}, {"name": "report", "st": "pending"}],
            "workers_live": [worker("codex", "gpt-6.2-sol", "high", 63, LONG, 12),
                             worker("opencode", "Atlas-Preview-XL", "", 82, "Check margins", 8)]}
    solo = {"id": "rt-solo", "title": "Fix the narrow popup", "state": "working", "shape": "one-shot-owner",
            "capability": "autopilot-code", "field": "code", "intensity": "quick", "role": "owner", "elapsed_min": 9,
            "owner_doer": {"harness": "claude", "model": "Sonnet 5.5", "effort": "high", "ctx_pct": 27, "now": LONG}}
    explore = {"id": "rt-explore", "title": "Find where the route word is drawn", "state": "working", "shape": "solo",
               "capability": "unit", "field": "other", "worker_unit": "general/explore", "intensity": "quick", "role": "worker",
               "elapsed_min": 3, "owner_doer": {"harness": "claude", "model": "Haiku 5.5", "effort": "medium", "ctx_pct": 12,
                                                "now": LONG}}
    review = {"id": "rt-review", "title": "Review the panel change", "state": "working", "shape": "solo",
              "capability": "unit", "field": "code", "worker_unit": "qa/code-review", "intensity": "quick", "role": "worker",
              "elapsed_min": 5, "owner_doer": {"harness": "codex", "model": "gpt-6.2-sol", "effort": "high", "ctx_pct": 55,
                                               "now": "Read the diff"}}
    return [team, solo, explore, review]


def model_for(width, rows):
    values = {"harness": "codex", "model": "gpt-6.2-sol", "effort": "high", "tag": "[ab]", "cwd": "/fixture/sample-kit",
              "branch": "main", "git": {"repo": 1, "operation": "none", "ahead": 0, "behind": 0}, "ctx_pct": 34,
              "title": "Panel samples", "now": "Compare two placements", "answer_wait": 0, "route_label": f"route {len(rows)}"}
    with patch("time.time", return_value=NOW):
        model = session_panel.presentation(values, {"route_panels": {"codex\0s": rows}}, "codex", "s", width)
    for name in ("head", "repo", "repo_side", "git", "git_side", "worktrees", "selected", "context", "context_side"):
        model[name] = [part(*piece) for piece in model[name]]
    model["context_gauges"] = [[part(*piece) for piece in parts] for parts in model.get("context_gauges", [])]
    for row in model["routes"]:
        paint(row)
    return model


def render_panels(scenes):
    script = r"""
const fs = require('node:fs'), view = require(process.argv[1]);
const scenes = JSON.parse(fs.readFileSync(0, 'utf8'));
console.log(JSON.stringify(scenes.map(scene => view.render({
  side:true, fill:true, state:'working', harness:'codex', frame:2, ...scene,
}).rows.map(row => row.map(part => part.text).join('')))));
"""
    result = subprocess.run(["node", "-e", script, str(RENDERER)], input=json.dumps(scenes), text=True,
                            capture_output=True, timeout=60, check=True)
    return json.loads(result.stdout)


def draw(width, height, rows=None):
    scene = {"width": width, "height": height, "model": model_for(width, rows or routes())}
    return render_panels([scene])[0]


def box(panel):
    start = next(i for i, line in enumerate(panel) if "ROUTE" in line and "╭" in line)
    end = next(i for i in range(start + 1, len(panel)) if "╰" in panel[i])
    # (without the panel's and the box's sides, nor the workers' box's: `│ ` after the indent and ` │` at the end)
    return [re.sub(r"\s*│$", "", re.sub(r"^(\s*)│ ?", r"\1", line[4:-4])).rstrip() for line in panel[start + 2:end]]


class OneRowNowTest(unittest.TestCase):
    def test_a_route_and_a_worker_take_one_row_for_their_now(self):
        for width in (36, 44, 50):
            with self.subTest(width=width):
                rows = box(draw(width, 70))
                text = "\n".join(rows)
                # The value is cut with `…` on its one row; its tail never stands on a row of its own.
                for tail in ("shrank", "rows moved", "height", "write down"):
                    self.assertNotIn(tail, text)
                # The team's owner and first worker, the solo owner, the unit: each long NOW is the one row right under its who row.
                for who in (r"owner +(?:claude )?Opus", r"worker +(?:codex )?gpt-6\.2-sol", r"owner +(?:claude )?Sonnet", r"⠹ explore"):
                    at = next(i for i, line in enumerate(rows) if re.search(who, line))
                    self.assertRegex(rows[at + 1], r"Compare every.*…", (who, rows))
                self.assertEqual(sum(1 for line in rows if "Compare every" in line), 4, text)

    def test_the_short_now_and_the_time_share_the_one_row(self):
        rows = box(draw(50, 70))
        self.assertRegex(next(line for line in rows if "Check margins" in line), r"Check margins +8m$")
        self.assertRegex(next(line for line in rows if "Compare every panel width aga…" in line), r"…\s+12m$")


class CtxBesideTheModelTest(unittest.TestCase):
    def test_no_row_of_its_own_and_no_word(self):
        for width in (36, 44, 50):
            with self.subTest(width=width):
                rows = box(draw(width, 70))
                self.assertFalse(any(re.search(r"\bCTX\b", line) for line in rows), rows)
                # A row of the context reading alone (gauge and percent) is a row of its own.
                self.assertFalse(any(re.fullmatch(r"\s*[━─]*\s*\d+%\s*", line) for line in rows), rows)
                for who, percent in ((r"owner +(?:claude )?Opus", "41%"), (r"worker +(?:codex )?gpt-6\.2-sol", "63%"), (r"owner +(?:claude )?Sonnet", "27%"),
                                      (r"⠹ explore", "12%"), (r"⠹ code-review", "55%")):
                    line = next(line for line in rows if re.search(who, line))
                    self.assertIn(percent, line, (who, rows))

    def test_the_unit_row_gives_up_what_the_one_row_form_gives_up_first(self):
        # Where the row is short the effort goes, then the harness, then the model; the unit's name and the percent stay.
        for width, want in ((50, r"explore claude Haiku 5\.5 med +[━─]+ 12%$"), (36, r"explore Haiku 5\.5 +12%$")):
            with self.subTest(width=width):
                line = next(line for line in box(draw(width, 70)) if "⠹ explore" in line)
                self.assertRegex(line, want)


class OtherReadsTheUnitTest(unittest.TestCase):
    def test_the_panel_says_explore_where_it_said_other(self):
        for width in (36, 50):
            with self.subTest(width=width):
                rows = box(draw(width, 70))
                self.assertTrue(any(re.match(r"● explore\(unit\)", line) for line in rows), rows)
                self.assertFalse(any("other" in line for line in rows), rows)
                self.assertTrue(any(re.match(r"● code\(unit\)", line) for line in rows), rows)

    def test_the_panel_and_fleet_read_one_word(self):
        row = {"capability": "unit", "worker_unit": "general/explore", "marker": "working", "field": "other", "intensity": "quick"}
        shown = session_panel.route_row(row)
        self.assertEqual((shown["kind_word"], shown["unit_word"], shown["unit_route"]), ("explore", "explore", True))
        self.assertNotIn("kind_field", shown)            # (the body's color, as `other` had)
        fleet = tables._kind_cell({**row, "shape": "solo"})
        self.assertEqual(fleet[0], ("explore", "grp"))
        self.assertEqual(fleet[0][0], shown["kind_word"])
        # A field with a hue and an older route that records none read as they did.
        self.assertEqual(session_panel.route_row({**row, "field": "code", "worker_unit": "qa/code-review"})["kind_word"], "code")
        self.assertEqual(tables._kind_cell({**row, "field": "code", "worker_unit": "qa/code-review"})[0][0], "code")
        self.assertEqual(session_panel.route_row({**row, "field": ""})["kind_word"], "unit")
        self.assertEqual(route_word("other", "general/explore"), "explore")
        self.assertEqual(route_word("other", None), "other")
        self.assertEqual(route_word("docs", "docs/write"), "docs")

    def test_a_called_unit_reads_the_same_word_in_both(self):
        item = {"unit": "explore", "field": "other", "kind": "explore", "marker": "working"}
        self.assertEqual(tables.called_kind_parts(item)[0][0], "explore")
        shown = session_panel.called_rows([{"unit": "general/explore", "field": "other", "kind": "other", "marker": "working"}], NOW)
        self.assertEqual(shown[0]["kind_word"], "explore")
        # What is recorded is untouched: the list of fields keeps `other`.
        from tools.fleet.palette import ROUTE_FIELDS
        self.assertEqual(ROUTE_FIELDS[-1], "other")


class FleetRouteRecordTest(unittest.TestCase):
    def test_fleets_route_record_reads_the_same_word_as_the_panel(self):
        # A unit route whose recorded field is `other`: Fleet's route record (the session tree's label, the KIND cell) reads `explore`.
        rid, repo, now = "rt-explore", "/synthetic/repo", 1_000_000.0
        view = {"nodes": [{"id": "unit", "state": "active", "depends_on": [], "unit": "general/explore", "worker_type": "support"}],
                "capability": "unit", "field": "other", "execution_topology": "one-shot-owner", "effective_intensity": "quick",
                "cwd": repo, "slug": "look it up"}
        record = {"route_id": rid, "capability": "unit", "field": "other", "execution_topology": "one-shot-owner",
                  "selection": {"shape": "solo"}, "effective_intensity": "quick", "owner_attempt_id": "att-u1", "result": None,
                  "slug": "look it up"}
        job = {"key": "route-unit", "depth": 1, "dispatch_depth": 1, "route_node": "unit", "worker_type": "support",
               "worker_mode": "general/explore", "unit": "general/explore", "liveness": "working", "harness": "claude",
               "model": "haiku", "resolved_model": None, "effort": "medium", "route_id": rid, "attempt_id": "att-u1", "elapsed_min": 3}
        session = {"harness": "claude", "session_id": "sid-u", "session_tag": "u1", "cwd": repo, "liveness": "idle",
                   "is_child": False, "title": "owner"}
        with patch.object(live, "_collect_routes", return_value={rid: {"view": view, "record": record, "jobs": [job],
                                                                       "sessions": [session]}}):
            rows, index = live._session_records({"sessions": [session]}, now, lambda _cwd: "repo")
            routes, _nodes = live._route_records({"resources": []}, rows, index, lambda _cwd: "repo", now)
        route = routes[0]
        self.assertEqual((route["capability"], route["tree_label"], route["field"]), ("unit", "explore", "other"))
        self.assertEqual(tables._kind_cell(route)[0][0], "explore")
        self.assertEqual(session_panel.route_row({**route, "marker": "working"})["kind_word"], "explore")


class HeightTest(unittest.TestCase):
    def test_the_rows_the_box_gave_back_are_not_taken_from_the_rest(self):
        for width in (36, 50):
            full = draw(width, 80)
            full_rows = box(full)
            now_row = next(line for line in full_rows if "Check margins" in line)
            self.assertTrue(now_row)
            heights = list(range(80, 17, -1))
            seen = {}
            for height in heights:
                panel = draw(width, height)
                with self.subTest(width=width, height=height):
                    self.assertEqual(len(panel), height)
                    self.assertTrue(all(cell_width(line) == width for line in panel))
                    # What stands above and under the box stands at every height from the lowest on.
                    for word in ("REPO", "MODEL", "TITLE", "ROUTE"):
                        self.assertTrue(any(word in line for line in panel), (word, panel))
                    self.assertIn("⚙", panel[-2])
                    rows = box(panel)
                    for title in ("Quiet the", "Fix the narrow", "Find where", "Review the panel"):
                        self.assertTrue(any(title in line for line in rows), (title, rows))
                    seen[height] = len(rows)
            # The box never takes more rows at a lower height.
            counts = [seen[h] for h in heights]
            self.assertEqual(counts, sorted(counts, reverse=True))
            # Its full form needs no more rows than its parts: the rule, then for each route its head row, its title, its who row and
            # its one NOW row, a team's box adding its top and bottom lines and its workers' two rows each.
            self.assertLessEqual(len(full_rows), {36: 25, 50: 24}[width])
            # The lowest height at which every NOW row stands is lower than the rows the old two-row NOW needed (the old form took
            # one more row for each of the four long NOW values).
            lowest = min(h for h in heights if all(
                any(text in line for line in box(draw(width, h))) for text in ("Check margins", "Read the diff")))
            self.assertLessEqual(lowest, len(full_rows) + 14, (width, lowest, len(full_rows)))


if __name__ == "__main__":
    unittest.main()
