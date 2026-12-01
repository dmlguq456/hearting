"""One route, one stage count and one failure mark on every screen (12-01).

A route of five stages that failed at the second, and one running its third: the shell panel's route row
(``execute ✕ 2/5``), Fleet's ROUTES row and the popup table that reuses it, the route page's stage box and its
band, the band the panel carries and draws, and the PEERS card all write the same ``n/5``
(``session_line.stage_at``). A finished route whose result did not pass reads ``✕`` in Fleet's table and card
too, as the panel's row does. Made-up values only.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..")))

import json
import shutil
import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace

from tools.fleet import session_panel
from tools.fleet.explorer import live, pages, peers, tables
from tools.fleet.explorer.grid import CellGrid
from tools.fleet.palette import style_components
from tools.fleet.session_line import stage_at

ROOT = Path(__file__).resolve().parents[3]
NAMES = ("plan", "execute", "impl-review", "test", "report")


def route(rid, state, states, outcome=None):
    return {"id": rid, "repo": "", "title": "synthetic " + rid, "capability": "autopilot-code", "mode": "dev",
            "intensity": "standard", "shape": "staged", "age": "3m", "state": state, "outcome": outcome,
            "activity": "running" if state == "working" else "idle", "tree_label": "code", "worker_stage": "execute",
            "legs": [["code", "failed" if "failed" in states else "active", None]], "session_tag": "a1",
            "stages": [{"name": name, "st": st} for name, st in zip(NAMES, states)]}


FAILED = route("rt-failed", "done", ("done", "failed", "todo", "todo", "todo"), outcome="FAIL")
RUNNING = route("rt-running", "working", ("done", "done", "active", "todo", "todo"))
COUNT = {"rt-failed": "2/5", "rt-running": "3/5"}


def groups(item):
    nodes = [{"id": stage["name"], "state": {"todo": "pending"}.get(stage["st"], stage["st"])} for stage in item["stages"]]
    return live._node_groups(nodes, item, item["id"], item["legs"], 0.0, 0, item["legs"][0][1])


def text(grid):
    return "\n".join(grid.rows_text())


class OneCountTest(unittest.TestCase):
    def test_stage_at_is_the_stage_that_matters_now(self):
        self.assertIsNone(stage_at([]))
        self.assertEqual(stage_at(FAILED["stages"]), 1)
        self.assertEqual(stage_at(RUNNING["stages"]), 2)
        self.assertEqual(stage_at([{"st": "done"}, {"st": "todo"}]), 1)        # none running: the first not done
        self.assertEqual(stage_at([{"st": "done"}, {"st": "done"}]), 1)        # all done: the last
        self.assertEqual(stage_at([{"state": "done"}, {"state": "active"}], "state"), 1)

    def test_panel_row_and_fleet_rows_write_the_same_count(self):
        for item in (FAILED, RUNNING):
            with self.subTest(route=item["id"]):
                shown = session_panel.route_row(dict(item, marker="dead" if item is FAILED else "working"))
                self.assertTrue(shown["step"].endswith(" " + COUNT[item["id"]]), shown["step"])
                for cols in (82, 120):                 # the popup table and Fleet's ROUTES width
                    grid = CellGrid(cols, 12)
                    tables.draw_routes(grid, SimpleNamespace(routes=(item,), repos=(), nodes={}),
                                       SimpleNamespace(view="ROUTES", no_repo_group=True,
                                                       opened_for=lambda key, default="": default), x=1, y=1)
                    self.assertIn(COUNT[item["id"]] + ": " + NAMES[stage_at(item["stages"])], text(grid))

    def test_route_page_box_band_and_panel_band_write_the_same_count(self):
        for item in (FAILED, RUNNING):
            with self.subTest(route=item["id"]):
                band = groups(item)[0]
                grid = CellGrid(60, 3)
                pages._current_leg(grid, 0, 0, band["detail"], 60)
                self.assertIn(COUNT[item["id"]], grid.rows_text()[0])
                self.assertEqual(band["verdict"], COUNT[item["id"]])
                carried = live._panel_bands([band])[0]["stage"]
                self.assertEqual("%d/%d" % (carried["at"] + 1, carried["of"]), COUNT[item["id"]])

    def test_peers_card_writes_the_same_count_and_the_failure_mark(self):
        _nodes, edges = live._finish_peers([], {"cross": [], "side_lanes": [], "links": [[["a1"], ["b2"], "steer"]]},
                                           [{"tag": "a1", "repo": "r"}], {}, [FAILED, RUNNING], [])
        owners = edges["cards"]["a1"]["owners"]
        grid = CellGrid(40, 10)
        peers._draw_card(grid, {"harness": "claude", "state": "idle", "title": "t"}, "a1", 0, 0, 40, 40, "dim", [], owners)
        rows = [row for row in grid.rows_text() if "code" in row]
        self.assertEqual(len(rows), 2, rows)
        marks = {row.split()[1]: row for row in rows}
        self.assertIn("✕", marks)                  # the failed result, as the panel's row marks it
        self.assertTrue(marks["✕"].rstrip(" │").endswith("2/5"), rows)
        self.assertTrue(marks["⠏"].rstrip(" │").endswith("3/5"), rows)


class OneFailureMarkTest(unittest.TestCase):
    def test_a_finished_route_that_did_not_pass_reads_dead_everywhere(self):
        self.assertEqual(live.route_marker_state(FAILED), "dead")
        self.assertEqual(live.route_marker_state(dict(FAILED, outcome="PASS")), "done")
        self.assertEqual(live.route_marker_state(dict(FAILED, outcome=None)), "done")
        grid = CellGrid(82, 6)
        tables.draw_routes(grid, SimpleNamespace(routes=(FAILED,), repos=(), nodes={}),
                           SimpleNamespace(view="ROUTES", no_repo_group=True, opened_for=lambda key, default="": default),
                           x=1, y=1)
        row = next(line for line in grid.rows_text() if "FAIL" in line)
        self.assertIn("✕", row.split("FAIL")[0])
        self.assertNotIn("✓", row)


def part(text, key="dim"):
    return {"text": text, **style_components(key)}


def panel_model():
    """The panel's model as the host hands it to the view: the producer's rows (the marker is Fleet's shared one) through
    ``session_panel.presentation``, their painted values as the host paints them."""
    rows = [{"id": item["id"], "title": item["title"], "state": item["state"], "shape": "staged",
             "capability": "autopilot-code", "field": "code", "intensity": "standard", "role": "owner",
             "stages": [{"name": s["name"], "st": s["st"]} for s in item["stages"]], "bands": live._panel_bands(groups(item)),
             "outcome": item["outcome"], "result_at": 990.0 if item["outcome"] else None,
             "marker": live.route_marker_state(item), "elapsed_min": 3} for item in (FAILED, RUNNING)]
    values = {"harness": "claude", "model": "Opus 5.5", "effort": "high", "tag": "[a1]", "title": "t", "now": "n",
              "answer_wait": 0, "route_label": "route 2"}
    model = session_panel.presentation(values, {"route_panels": {"claude\0s": rows}}, "claude", "s", 69,
                                       display={"human": {"at": 0}}, now=1000.0)
    for name in ("head", "repo", "repo_side", "git", "git_side", "worktrees", "selected", "context", "context_side"):
        model[name] = [part(*piece) for piece in model.get(name) or []]
    model["context_gauges"] = []
    for row in model["routes"]:
        row["paint"] = {"glyph": part(row["glyph"], row["glyph_key"])}
    return model


SCRIPT = r"""
const fs=require('node:fs'),view=require(process.argv[1]);const model=JSON.parse(fs.readFileSync(0,'utf8'));
const text=rows=>rows.map(row=>row.map(p=>p.text).join(''));
const panel=view.render({width:69,height:40,side:true,fill:true,state:'working',harness:'claude',frame:2,model,
  configuration:{side_width:69,rule_motion:'off',theme:'terminal',position:'right'}}).rows;
console.log(JSON.stringify({panel:text(panel),pages:model.routes.map(r=>text(view.routePageFirst({model,id:r.id,columns:69}).rows))}));
"""


@unittest.skipUnless(shutil.which("node"), "needs node")
class PanelViewTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        result = subprocess.run(["node", "-e", SCRIPT, str(ROOT / "utilities/session-shell/panel-view.cjs")],
                                input=json.dumps(panel_model()), text=True, capture_output=True, timeout=120)
        assert result.returncode == 0, result.stderr
        cls.drawn = json.loads(result.stdout)

    def test_the_panel_rows_write_the_count_and_the_failed_route_keeps_its_result_word(self):
        panel = "\n".join(self.drawn["panel"])
        self.assertRegex(panel, r"✕ code\(team·standard\) · 2/5: execute ✕", panel)
        self.assertRegex(panel, r"3/5: impl-review", panel)
        # The shared marker reads the failed result `dead` now: its row still leads the title with `FAIL ·`.
        self.assertIn("FAIL · synthetic rt-failed", panel)

    def test_the_panel_route_page_box_writes_the_count(self):
        for item, page in zip((FAILED, RUNNING), self.drawn["pages"]):
            line = next((row for row in page if " stage " in row), None)
            self.assertIsNotNone(line, "\n".join(page))
            self.assertIn(COUNT[item["id"]], line, "\n".join(page))


if __name__ == "__main__":
    unittest.main()
