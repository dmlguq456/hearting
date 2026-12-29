"""One route, one stage count and one failure mark on every screen (12-01).

A route of five stages that failed at the second, and one running its third: the shell panel's route row
(``execute ✕ 2/5``), Fleet's ROUTES row and the popup table that reuses it, the route page's stage box and its
band, the band the panel carries and draws, and the PEERS card all write the same ``n/5``
(``session_line.stage_at``). A finished route whose result did not pass reads ``✕`` in Fleet's table and card
too, as the panel's row does. 12-02: a route whose two reviews run side by side counts its four stages
(``4/4 · 2/4 · 3/4``) on every screen though its page merges the pair into one box; a result row that ended FAIL
leaves the panel's route box line its own; a running route's title has no result word. Made-up values only.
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


def groups(item, graph=None):
    nodes = [{"id": stage["name"], "state": {"todo": "pending"}.get(stage["st"], stage["st"]), **(graph or {}).get(stage["name"], {})}
             for stage in item["stages"]]
    return live._node_groups(nodes, item, item["id"], item["legs"], 0.0, 0, item["legs"][0][1])


# 12-02: two reviews run side by side (`plan → review-a ∥ review-b → report`); the route page merges the pair into one box,
# and every display still counts the route's four stages.
PAIR = {"plan": {"depends_on": ()}, "review-a": {"depends_on": ("plan",), "parallel_group": "review"},
        "review-b": {"depends_on": ("plan",), "parallel_group": "review"}, "report": {"depends_on": ("review-a", "review-b")}}


def paired(rid, state, states, outcome=None):
    item = route(rid, state, states, outcome)
    item["stages"] = [{"name": name, "st": st} for name, st in zip(PAIR, states)]
    return item


PAIRED = (paired("rt-pair-done", "done", ("done",) * 4, outcome="PASS"),
          paired("rt-pair-running", "working", ("done", "active", "active", "todo")),
          paired("rt-pair-failed", "done", ("done", "done", "failed", "todo"), outcome="FAIL"))
COUNT.update({"rt-pair-done": "4/4", "rt-pair-running": "2/4", "rt-pair-failed": "3/4"})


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

    def test_a_route_with_a_parallel_pair_counts_its_stages_the_same_on_every_screen(self):
        for item in PAIRED:
            with self.subTest(route=item["id"]):
                at = stage_at(item["stages"])
                grid = CellGrid(120, 12)                                       # ROUTES
                tables.draw_routes(grid, SimpleNamespace(routes=(item,), repos=(), nodes={}),
                                   SimpleNamespace(view="ROUTES", no_repo_group=True,
                                                   opened_for=lambda key, default="": default), x=1, y=1)
                self.assertIn(COUNT[item["id"]] + ": " + item["stages"][at]["name"], text(grid))
                band = groups(item, PAIR)[0]
                self.assertTrue(any(stage.get("group") for stage in band["detail"]), band["detail"])   # the pair is one box
                self.assertEqual(band["verdict"], COUNT[item["id"]])           # the band
                name = item["stages"][at]["name"]
                grid = CellGrid(60, 3)                                         # the route page's stage line
                pages._current_leg(grid, 0, 0, band["detail"], 60)
                self.assertIn(COUNT[item["id"]], grid.rows_text()[0])
                self.assertTrue(grid.rows_text()[0].startswith(name), grid.rows_text()[0])
                # Its rule keeps the hue of the box its stage sits in (the pair shares one box and one hue).
                box = next(i for i, stage in enumerate(band["detail"]) if name in stage["members"])
                hue = CellGrid(1, 1)
                hue.put(0, 0, "━", (pages._STAGE_HUE[box % 5], 0, 0))
                self.assertIn(hue.cells[0][0], grid.cells[0])
                carried = live._panel_bands([band])[0]["stage"]               # the band the panel carries
                self.assertEqual(("%d/%d" % (carried["at"] + 1, carried["of"]), carried["n"]), (COUNT[item["id"]], name))
                self.assertEqual(session_panel.route_bands([{"n": "leg", "stage": carried}])[0]["stage"]["box"], box)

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


def panel_model(items=(FAILED, RUNNING), graph=None):
    """The panel's model as the host hands it to the view: the producer's rows (the marker is Fleet's shared one) through
    ``session_panel.presentation``, their painted values as the host paints them."""
    rows = [{"id": item["id"], "title": item["title"], "state": item["state"], "shape": "staged",
             "capability": "autopilot-code", "field": "code", "intensity": "standard", "role": "owner",
             "stages": [{"name": s["name"], "st": s["st"]} for s in item["stages"]], "bands": live._panel_bands(groups(item, graph)),
             "outcome": item["outcome"], "result_at": 990.0 if item["outcome"] else None,
             "marker": live.route_marker_state(item), "elapsed_min": 3} for item in items]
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
const args={width:69,height:40,side:true,fill:true,state:'working',harness:'claude',frame:2,
  configuration:{side_width:69,rule_motion:'off',theme:'terminal',position:'right'}};
const panel=view.render({...args,model}).rows;
// The route box's top line as the panel paints it with its styles.
const top=view.render({...args,model:{...model,styles:{g_dead:{foreground:217,bold:true}}}}).rows.flat()
  .find(p=>/^route/.test(p.role||'')&&p.text.startsWith('╭'))||{};
console.log(JSON.stringify({panel:text(panel),top:{role:top.role,foreground:top.foreground??null},
  pages:model.routes.map(r=>Array.isArray(r.bands)?text(view.routePageFirst({model,id:r.id,columns:69}).rows):[])}));
"""


def draw(model):
    result = subprocess.run(["node", "-e", SCRIPT, str(ROOT / "utilities/session-shell/panel-view.cjs")],
                            input=json.dumps(model), text=True, capture_output=True, timeout=120)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@unittest.skipUnless(shutil.which("node"), "needs node")
class PanelViewTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.drawn = draw(panel_model())
        cls.paired = draw(panel_model(PAIRED, PAIR))

    def test_the_panel_rows_write_the_count_and_the_failed_route_keeps_its_result_word(self):
        panel = "\n".join(self.drawn["panel"])
        self.assertRegex(panel, r"✕ code\(team·standard\) · 2/5: execute ✕", panel)
        self.assertRegex(panel, r"3/5: impl-review", panel)
        # The shared marker reads the failed result `dead` now: its row still leads the title with `FAIL ·`.
        self.assertIn("FAIL · synthetic rt-failed", panel)

    def test_the_panel_route_page_box_writes_the_count(self):
        for item, page in zip(sorted((FAILED, RUNNING), key=lambda it: it["state"] == "done" and bool(it["outcome"])), self.drawn["pages"]):   # (presentation: current routes first, then finished)
            line = next((row for row in page if " stage " in row), None)
            self.assertIsNotNone(line, "\n".join(page))
            self.assertIn(COUNT[item["id"]], line, "\n".join(page))

    def test_a_route_with_a_parallel_pair_writes_the_same_count_on_the_panel(self):
        panel = "\n".join(self.paired["panel"])
        for item, page in zip(sorted(PAIRED, key=lambda it: it["state"] == "done" and bool(it["outcome"])), self.paired["pages"]):
            with self.subTest(route=item["id"]):
                self.assertIn(COUNT[item["id"]] + ": " + item["stages"][stage_at(item["stages"])]["name"], panel)
                line = next((row for row in page if " stage " in row), "")
                self.assertIn(COUNT[item["id"]], line, "\n".join(page))

    def test_a_finished_failed_result_row_leaves_the_route_box_line_its_own(self):
        # A running route and a route that ended FAIL a minute ago (its result row): only a failed current route turns the
        # box line to the failure color (spec rule 25), so the running route's box does not read failed.
        self.assertIn("FAIL · synthetic rt-failed", "\n".join(self.drawn["panel"]))
        self.assertEqual(self.drawn["top"]["role"], "route", self.drawn["top"])
        self.assertNotEqual(self.drawn["top"]["foreground"], 217)

    def test_a_running_route_with_a_result_has_no_result_word(self):
        drawn = draw({"route_count": 1, "routes": [{"id": "w", "title": "still going", "kind": "working", "state": "done",
                                                     "outcome": "PASS", "outcome_key": "lvl_g", "paint": {"glyph": part("·")}}]})
        panel = "\n".join(drawn["panel"])
        self.assertIn("still going", panel)
        self.assertNotIn("PASS ·", panel)


if __name__ == "__main__":
    unittest.main()
