"""OVERVIEW as the one page of what the fleet is made of (12-22, the person: "덜어내고 한 장에 관계까지").

The left column lists the five views that compare sessions; RESOURCES opens from its own block and
MODELS, MEMORY and SYSTEM from one row at the foot. The session table puts a supervised session
under its supervisor and says each session's most pressing open relation in LINK.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import ast
import importlib
import json
import re
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(ROOT / "tools")]

from tools.fleet.explorer.frame import draw
from tools.fleet.explorer.state import NavState, reduce
from tools.fleet.explorer.view_model import ExplorerViewModel

LEFT = 32
LISTED = ["OVERVIEW", "PEERS", "ROUTES", "QUESTIONS", "HISTORY"]
MOVED = ["COMPUTE", "MODELS", "MEMORY", "SYSTEM"]


def session(tag, repo="alpha", harness="claude", title=None, **more):
    return {"tag": tag, "repo": repo, "repo_id": repo, "harness": harness, "model": ["Opus 5.5", "fam_opus"],
            "effort": "xhigh", "state": "working", "title": title or f"Work of {tag}", "context": 40,
            "window": 1.0, "age": "1h 12m", "now": "Reading the notes", "steward": False, **more}


def request(who, side="out", state="open", age="15m", since=100.0, harness="codex", **more):
    return {"id": "rq-000001", "who": f"[{who}]", "harness": harness, "side": side, "state": state, "age": age,
            "since": since, "way": "→" if side == "out" else "←", "title": "Check it", "status": "", **more}


def model(sessions, supervision=None, requests=None, **more):
    repos = list(dict.fromkeys(item["repo"] for item in sessions))
    return ExplorerViewModel.from_mapping({
        "sessions": sessions, "repos": [{"id": repo, "name": repo} for repo in repos], "routes": [],
        "peer_edges": {"links": [], "supervision": supervision or {},
                       "sessions": {tag: {"messages": [], "requests": rows} for tag, rows in (requests or {}).items()}},
        "compute": [["devbox", True, [31, 100], None, None, []]], "hosts": [{"name": "devbox", "mark": "⌂"}],
        **more})


def screen(vm, cols=140, rows=44, state=None, language="Korean"):
    with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": language}):
        return draw(vm, state or NavState(), cols, rows, beat=1)


def table(vm, cols=140, **kw):
    """The right pane's text rows, the session rows only (each names its ``[tag]``)."""
    lines = [row[LEFT + 2:] for row in screen(vm, cols, **kw).text_rows()[4:-4]]
    end = next(i for i, line in enumerate(lines) if re.search(r"\d+ sessions? · ", line))
    return [line for line in lines[:end] if re.search(r"\[\w+\]", line)]


def row_of(vm, tag, cols=140, **kw):
    """The session row of ``tag`` (its own ``[tag]`` is the first one of the row)."""
    return next(line for line in table(vm, cols, **kw) if re.search(r"\[(\w+)\]", line).group(1) == tag)


class LeftColumn(unittest.TestCase):
    def setUp(self):
        self.vm = model([session("aa"), session("bb", harness="codex")])

    def test_views_lists_the_five_that_compare_sessions(self):
        for cols in (80, 100, 140, 160):
            for usage_open in (False, True):
                with self.subTest(cols=cols, usage_open=usage_open):
                    rows = [row[:LEFT] for row in screen(self.vm, cols, state=NavState(usage_open=usage_open)).text_rows()]
                    top = next(i for i, row in enumerate(rows) if row.startswith(" VIEWS"))
                    self.assertEqual([row.split()[0] for row in rows[top + 1:top + 6]], LISTED)
                    self.assertTrue(rows[top + 6].startswith(" ┈┈┈"), rows[top + 6])
                    self.assertTrue(rows[top + 7].startswith(" SESSIONS"), rows[top + 7])

    def test_the_other_four_stand_at_the_foot_and_open_by_mouse(self):
        for cols, height in ((80, 24), (100, 30), (140, 44), (160, 50)):
            frame = screen(self.vm, cols, height)
            foot = frame.text_rows()[height - 5][:LEFT]
            self.assertEqual(foot.split(), ["MODELS", "·", "MEMORY", "·", "SYSTEM", "›"])
            box = next(i for i, row in enumerate(frame.text_rows()) if row.startswith(" RESOURCES"))
            presses = {"COMPUTE": [(2, box), (20, box + 1), (4, box + 2)],
                       **{name: [(foot.index(name) + 2, height - 5)] for name in MOVED[1:]}}
            for view, places in presses.items():
                for x, y in places:
                    with self.subTest(cols=cols, view=view, at=(x, y)):
                        state, effects = reduce(NavState(), {"type": "mouse", "phase": "press", "button": 0,
                                                             "x": x, "y": y}, frame)
                        self.assertEqual((state.view, state.scope, effects), (view, "-", ()))
                        opened = screen(self.vm, cols, height, state)
                        name = "RESOURCES" if view == "COMPUTE" else view
                        self.assertIn("{ " + name + " }", opened.text_rows()[3])
                        lit = box if view == "COMPUTE" else height - 5
                        self.assertEqual(opened.cells[lit][x][2], 236, "the open view is lit where it is opened from")

    def test_the_foot_mark_goes_on_to_the_next_of_the_three(self):
        state, seen = NavState(), []
        for _ in range(4):
            frame = screen(self.vm, state=state)
            state, _ = reduce(state, {"type": "mouse", "phase": "press", "button": 0, "x": 30, "y": 39}, frame)
            seen.append(state.view)
        self.assertEqual(seen, ["MODELS", "MEMORY", "SYSTEM", "MODELS"])

    def test_every_view_is_reached_by_keyboard_in_the_order_the_column_reads(self):
        for key, order in (("tab", LISTED + MOVED), ("right", LISTED + MOVED),
                           ("shift-tab", ["OVERVIEW"] + (LISTED[1:] + MOVED)[::-1]),
                           ("left", ["OVERVIEW"] + (LISTED[1:] + MOVED)[::-1])):
            with self.subTest(key=key):
                state, seen = NavState(), ["OVERVIEW"]
                for _ in range(8):
                    state, _ = reduce(state, {"type": "key", "key": key}, screen(self.vm, state=state))
                    seen.append(state.view)
                self.assertEqual(seen, order)
                state, _ = reduce(state, {"type": "key", "key": key}, screen(self.vm, state=state))
                self.assertEqual(state.view, "OVERVIEW")

    def test_a_saved_view_and_the_links_from_other_pages_still_open_them(self):
        from tools.fleet.explorer.state import restore, serialize
        for view in MOVED:
            for action in (("tab", view), ("root", view)):
                state, _ = reduce(NavState(scope="session:aa"), {"type": "click", "action": action})
                self.assertEqual((state.view, state.scope), (view, "-"))
            self.assertEqual(restore(serialize(NavState(view=view, title=view))).view, view)

    def test_the_key_legend_names_only_keys_that_do_something(self):
        legend = screen(self.vm, 160).text_rows()[-2]
        self.assertNotIn("filter", legend)
        self.assertNotIn("feed", legend)
        for word in ("move", "focus", "scroll", "pane", "Tab view", "u usage", "q quit"):
            self.assertIn(word, legend)


class SupervisedRows(unittest.TestCase):
    def order(self, vm, cols=140):
        return [re.search(r"\[(\w+)\]", line).group(1) for line in table(vm, cols)]

    def test_a_supervised_session_stands_in_right_under_its_supervisor(self):
        sessions = [session("aa"), session("s1", steward=True), session("bb"), session("cc", harness="codex")]
        vm = model(sessions, {"s1": ["cc"]})
        self.assertEqual(self.order(vm), ["aa", "s1", "cc", "bb"])
        for cols in (80, 100, 140, 160, 200):
            with self.subTest(cols=cols):
                above, below = row_of(vm, "s1", cols), row_of(vm, "cc", cols)
                self.assertIn("└", below)
                self.assertLess(below.index("└"), below.index("[cc]"))
                self.assertGreater(below.index("[cc]"), above.index("[s1]"))
                self.assertEqual(below.index("codex"), above.index("claude"), "MODEL keeps its column")
                self.assertNotIn("└", row_of(vm, "bb", cols))

    def test_a_session_of_another_project_keeps_its_own_place(self):
        vm = model([session("s1", steward=True), session("aa"), session("x1", "beta"), session("x2", "beta")],
                   {"s1": ["x2"]})
        self.assertEqual(self.order(vm), ["s1", "aa", "x1", "x2"])
        self.assertNotIn("└", "".join(table(vm)))
        self.assertIn("⚑ [x2] 감독", row_of(vm, "s1"))
        self.assertIn("← [s1] 감독", row_of(vm, "x2"))

    def test_a_chain_a_shared_target_and_a_ring_draw_every_session_once(self):
        sessions = [session(tag, steward=tag != "dd") for tag in ("aa", "bb", "cc", "dd")]
        for supervision, expected in (
                ({"aa": ["bb"], "bb": ["cc"]}, ["aa", "bb", "cc", "dd"]),
                ({"aa": ["dd"], "bb": ["dd"]}, ["aa", "dd", "bb", "cc"]),
                ({"cc": ["aa"], "aa": ["cc"]}, ["bb", "dd", "aa", "cc"]),
                ({"aa": ["aa"]}, ["aa", "bb", "cc", "dd"])):
            with self.subTest(supervision=supervision):
                vm = model(sessions, supervision)
                for cols in (80, 140):
                    self.assertEqual(self.order(vm, cols), expected)
        # Every supervisor in a chain keeps its flag before MODEL, however deep it stands.
        chain = model(sessions, {"aa": ["bb"], "bb": ["cc"], "cc": ["dd"]})
        for cols in (80, 100, 140):
            for tag in ("aa", "bb", "cc"):
                self.assertRegex(row_of(chain, tag, cols), r"\[%s\] ?⚑ +claude" % tag)
        # The second supervisor of a shared target is said on its row; the one it stands under is not.
        shared = row_of(model(sessions, {"aa": ["dd"], "bb": ["dd"]}), "dd")
        self.assertIn("← [bb] 감독", shared)
        self.assertNotIn("[aa]", shared)

    def test_two_rows_without_a_number_are_both_drawn(self):
        vm = model([session(None, title="First"), session(None, title="Second"), session("aa")], {"aa": ["bb"]})
        text = "\n".join(screen(vm).text_rows())
        self.assertIn("First", text)
        self.assertIn("Second", text)


class LinkCell(unittest.TestCase):
    sessions = [session("aa"), session("bb", harness="codex"), session("cc", harness="opencode"), session("dd")]

    def test_the_head_stands_between_title_and_age(self):
        for cols in (140, 160, 200):
            head = screen(model(self.sessions), cols).text_rows()[4]
            self.assertRegex(head, r"TITLE .*LINK +AGE")

    def test_a_request_says_direction_other_session_state_and_how_long(self):
        vm = model(self.sessions, requests={
            "aa": [request("bb")], "bb": [request("aa", "in", harness="claude")],
            "cc": [request("dd", state="partial", age="2m", harness="claude")],
            "dd": [request("cc", "in", discussion="rq-000009", age="4m", harness="opencode")]})
        for cols in (176, 200):
            with self.subTest(cols=cols):
                self.assertIn("→ [bb] 요청 15m", row_of(vm, "aa", cols))
                self.assertIn("← [aa] 요청 15m", row_of(vm, "bb", cols))
                self.assertIn("→ [dd] 일부 답 2m", row_of(vm, "cc", cols))
                self.assertIn("← [cc] 토론 4m", row_of(vm, "dd", cols))
        english = [row_of(vm, tag, 180, language="English") for tag in ("aa", "cc", "dd")]
        for line, said in zip(english, ("→ [bb] request 15m", "→ [dd] partial 2m", "← [cc] discuss 4m")):
            self.assertIn(said, line)

    def test_a_closed_request_is_no_open_relation(self):
        for state in ("final", "rejected", "cancelled"):
            row = row_of(model(self.sessions, requests={"aa": [request("bb", state=state)]}), "aa")
            self.assertNotIn("[bb]", row)

    def test_the_most_pressing_leads_and_the_rest_are_counted(self):
        waits_on = request("bb", since=10.0, age="3h")
        answered = request("cc", "in", "partial", since=20.0, harness="opencode")
        asked_late, asked_first = (request("dd", "in", since=90.0, age="5m"),
                                   request("bb", "in", since=30.0, age="50m"))
        supervision = {"aa": ["dd"]}
        for rows, lead, more in (
                ([waits_on, answered, asked_late, asked_first], "← [bb] 요청 50m", 3),       # to answer, longest first
                ([waits_on, answered], "← [cc] 일부 답 15m", 2),                             # still owes the rest
                ([waits_on], "→ [bb] 요청 3h", 1),                                          # a request before supervision
                ([], "⚑ [dd] 감독", 0)):
            with self.subTest(lead=lead):
                line = row_of(model(self.sessions, supervision, {"aa": rows}), "aa", 180)
                self.assertIn(lead + (f" +{more}" if more else ""), line)
                self.assertEqual("+" in line, bool(more))

    def test_a_supervised_session_with_an_open_request_is_counted_once(self):
        line = row_of(model(self.sessions, {"aa": ["bb"]}, {"aa": [request("bb")]}), "aa", 180)
        self.assertIn("→ [bb] 요청 15m", line)
        self.assertNotIn("+", line)

    def test_a_partner_without_a_number_reads_its_recorded_name(self):
        lost = {**request("bb"), "who": "web-api-b2-long-name"}
        self.assertIn("→ web-api-b… 요청", row_of(model(self.sessions, requests={"aa": [lost]}), "aa", 180))

    def test_the_head_says_when_the_records_are_not_read(self):
        unread = model(self.sessions, system={"peer_observation": {"state": "unknown", "last_good": False}})
        self.assertIn("LINK ?", screen(unread).text_rows()[4])
        kept = model(self.sessions, system={"peer_observation": {"state": "failed", "last_good": True}})
        self.assertNotIn("LINK ?", screen(kept).text_rows()[4])
        basic = model(self.sessions, system={"details_wait": True})       # the first frame: nothing late is in yet
        self.assertNotIn("LINK", screen(basic).text_rows()[4])

    def test_real_records_reach_the_cell(self):
        from tools.fleet import render
        from tools.fleet.tests import readme_demo
        with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "Korean"}):
            snapshot, hosts = readme_demo.snapshot()
            render.set_explorer_mode(True)
            render.set_compute_hosts(hosts)
            rows = readme_demo.frame(render, snapshot, NavState(), 180, 44).text_rows()
        line = {tag: next(row for row in rows if re.search(r"│ .*?\[(\w+)\]", row[LEFT:])
                          and re.search(r"\[(\w+)\]", row[LEFT:]).group(1) == tag) for tag in ("4f", "b2", "d1", "e8")}
        self.assertIn("→ [b2] 일부 답 2m", line["4f"])
        self.assertIn("← [4f] 일부 답 2m", line["b2"])
        self.assertIn("⚑ [e8] 감독", line["d1"])
        self.assertIn("└", line["e8"])
        self.assertTrue(any("4 projects  ·  claude 4 · codex 2 · opencode 2" in row for row in rows))


class Widths(unittest.TestCase):
    long = "세션 표의 제목이 칸보다 길어서 끝이 잘리는 아주 긴 한국어 제목 하나"

    def pair(self):
        sessions = [session("aa", title=self.long, branch="main"), session("bb", title="Short", branch="feat/x"),
                    session("cc", title="A title of some twenty", harness="codex", age="12d 13h"),
                    session("dd", title="Zero")]
        requests = {tag: [request("dd", "in", state="partial")] for tag in ("aa", "bb", "cc")}
        return model(sessions), model(sessions, {"aa": ["dd"]}, requests)

    def test_link_goes_first_and_no_title_gets_shorter(self):
        plain, linked = self.pair()
        for cols in range(60, 221):
            with self.subTest(cols=cols):
                before, after = screen(plain, cols), screen(linked, cols)
                head = after.text_rows()[4]
                if cols < 136:
                    self.assertNotIn("LINK", head)
                elif cols >= 140:
                    self.assertIn("LINK", head)
                if "TITLE" not in head:
                    continue
                at = head.index("TITLE")
                title = lambda frame, tag: next(
                    row for row in frame.text_rows()[5:-8] if re.search(r"\[(\w+)\]", row[LEFT:] + "[-]")
                    and row[LEFT:].find(f"[{tag}]") == row[LEFT:].find("["))[at:]
                for tag in ("aa", "bb", "cc"):
                    old, new = title(before, tag), title(after, tag)
                    shown = re.split(r"\s{2,}|\s+(?:1h|12d)", old)[0]
                    self.assertTrue(new.startswith(shown), (cols, tag, old, new))

    def test_narrow_tables_keep_their_columns(self):
        plain, linked = self.pair()
        for cols in (80, 100, 120):
            with self.subTest(cols=cols):
                before, after = (screen(vm, cols).text_rows() for vm in self.pair())
                self.assertEqual(before[4], after[4])
                # Only the supervised row moved (under its supervisor, one mark in); every other row reads the same.
                keep = lambda rows: [row[LEFT:] for row in rows[5:-4] if "[dd]" not in row]
                self.assertEqual(keep(before), keep(after))

    def test_every_link_that_fits_starts_in_the_same_column(self):
        requests = {"aa": [request("bb", state="partial", age="2m")], "bb": [request("aa", "in", state="partial")],
                    "cc": [request("aa")]}
        vm = model([session("aa"), session("bb"), session("cc"), session("dd", steward=True)], {"dd": ["zz"]}, requests)
        for cols in range(136, 200):
            starts = {row_of(vm, tag, cols).index(way) for tag, way in (("aa", "→"), ("bb", "←"), ("cc", "→"), ("dd", "⚑ [zz]"))}
            self.assertEqual(starts, {screen(vm, cols).text_rows()[4][LEFT + 2:].index("LINK")}, cols)

    def test_a_row_whose_title_fills_its_cell_still_shows_there_is_a_link(self):
        _plain, linked = self.pair()
        for cols in range(140, 144):
            line = row_of(linked, "aa", cols)
            self.assertRegex(line, r"… \(main\) +← +1h 12m")
            self.assertRegex(row_of(linked, "cc", cols), r"\S +12d 13h")      # a long age is never touched

    def test_the_cell_drops_the_time_then_the_state_and_now_keeps_its_share(self):
        vm = model([session("aa"), session("bb", harness="codex")], requests={"aa": [request("bb", state="partial", age="2m")]})
        said = {cols: re.search(r"→.*?(?=  | 1h 12m)", row_of(vm, "aa", cols)).group() for cols in (140, 145, 160, 180)}
        self.assertEqual(said[140], "→ [bb] 일부 답")
        self.assertEqual(said[160], "→ [bb] 일부 답")
        self.assertEqual(said[180], "→ [bb] 일부 답 2m")
        self.assertIn(said[145], ("→ [bb]", "→ [bb] 2m"))
        for cols, whole in ((160, "Reading the not…"), (180, "Reading the notes")):
            self.assertIn(whole, row_of(vm, "aa", cols))

    def test_now_keeps_its_cell_on_rows_without_a_link(self):
        plain, linked = self.pair()
        for cols in (150, 160, 180):
            self.assertEqual(row_of(plain, "dd", cols).replace("└", " ").split(),
                             row_of(linked, "dd", cols).replace("└", " ").split())
            self.assertIn("NOW", screen(linked, cols).text_rows()[4])

    def test_the_harness_counts_are_whole_or_absent(self):
        vm = model([session("aa"), session("bb", harness="codex"), session("cc", harness="codex")])
        for cols in range(60, 200, 4):
            line = next(row for row in screen(vm, cols).text_rows() if "3 sessions" in row)
            self.assertEqual("claude" in line, "1 project  ·  claude 1 · codex 2" in line, line)
            if cols >= 140:
                self.assertIn("claude 1 · codex 2", line)
            self.assertNotIn("opencode", line)


class WithoutColor(unittest.TestCase):
    def test_every_relation_reads_from_its_marks_and_words_alone(self):
        vm = model([session("s1", steward=True), session("aa"), session("bb"), session("cc", "beta")],
                   {"s1": ["aa", "cc"]}, {"bb": [request("cc", "in")]})
        plain = {tag: row_of(vm, tag, 180) for tag in ("s1", "aa", "bb", "cc")}      # ``text_rows``: glyphs, no keys
        self.assertIn("⚑ [cc] 감독 +1", plain["s1"])         # the one that stands elsewhere leads
        self.assertRegex(plain["aa"], r"└ ⠏ \[aa\]")
        self.assertIn("← [cc] 요청 15m", plain["bb"])
        self.assertIn("← [s1] 감독", plain["cc"])
        self.assertEqual(len({re.search(r"[→←⚑└]", line[1:]).group() for line in plain.values()}), 3)


class PanelCalls(unittest.TestCase):
    """The session panel draws its popups with Fleet's functions: each one it names is still there."""

    def test_every_explorer_name_the_shell_backend_uses_exists(self):
        tree = ast.parse((ROOT / "utilities" / "session_shell.py").read_text(encoding="utf-8"))
        used = set()
        for scope in [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)]:
            modules = {}
            for node in ast.walk(scope):
                if isinstance(node, ast.ImportFrom) and str(node.module).startswith("fleet.explorer"):
                    for name in node.names:
                        used.add((node.module, name.name))
                        modules[name.asname or name.name] = f"{node.module}.{name.name}"
            for node in ast.walk(scope):
                if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                        and modules.get(node.value.id, "").count(".") == 2):
                    used.add((modules[node.value.id], node.attr))
        self.assertGreater(len(used), 10)
        for module, name in sorted(used):
            with self.subTest(module=module, name=name):
                try:
                    found = importlib.import_module("tools." + module)
                except ModuleNotFoundError:
                    continue                      # a class or function of the parent module, looked up above
                if not hasattr(found, name):
                    importlib.import_module(f"tools.{module}.{name}")

    def test_the_route_table_and_page_draw_for_the_panel(self):
        from tools.fleet.explorer import pages
        from tools.fleet.explorer.grid import CellGrid
        from tools.fleet.explorer.view_model import load_fixture
        vm = load_fixture(ROOT / "tools/fleet/tests/fixtures/explorer/view_model.json")
        ident = str(vm.routes[0].get("id"))
        grid = CellGrid(100, 60)
        pages._draw_route_subset(grid, vm, vm.routes, 0, 0, 56, opened="", no_repo_group=True)
        self.assertTrue(any(cell[0].strip() for row in grid.cells for cell in row))
        page = CellGrid(100, 60)
        pages._route_page(page, vm, ident, 0, 99, 60, pages._SubsetState(None, "route:" + ident, ident, True),
                          whole=True, frame_first=False)
        self.assertTrue(any(cell[0].strip() for row in page.cells for cell in row))


class Words(unittest.TestCase):
    def test_the_link_words_are_in_the_message_table_in_both_languages(self):
        table_ = json.loads((ROOT / "tools/i18n/messages.json").read_text(encoding="utf-8"))
        names = [key for key in _keys(table_) if key.startswith("fleet.overview.link_")]
        self.assertEqual(sorted(name.rsplit("_", 1)[1] for name in names),
                         ["discussion", "open", "partial", "steward", "watched"])


def _keys(value):
    for key, item in value.items() if isinstance(value, dict) else ():
        yield key
        yield from _keys(item)


if __name__ == "__main__":
    unittest.main()
