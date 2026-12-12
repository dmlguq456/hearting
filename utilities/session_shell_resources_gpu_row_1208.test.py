"""12-08 (the person: "그 resources 부분에 GPU 사용량을 좀 더 상세히 표시하도록 다시 고쳐줘."; of the design's three, "접힌 줄을 GPU마다로").

Folded, a RESOURCES host with GPUs is its name, then one group a GPU in its number's order: the number, the use, the memory (``used/totalG``)
and, on a busy GPU, the sessions that hold it (12-11: nothing where its holder is no session or not known; it was ``[?]``). ``GPU 2/4``, ``max``, CPU and MEM stand in
the open rows only. One grid for the section: the name column as wide as the longest name, the use and the memory right-aligned, a group in
the same place on the same cells on every host's row (a group with no session keeps that width blank). A GPU nothing runs on is all dim, the
use of a busy one in its level's color and the sessions in theirs, as before; a value the sample did not observe is a dim ``?``. Short of
cells the groups left go onto further rows, in by the name column, as many on each; a host with no GPU keeps its summary row. The further rows
stand only on rows the panel leaves empty in every tab, so no other row moves and RESOURCES stands alike in every tab; short of rows they go
first (from the last host's), then the host rows (from the last). The open rows are as they were. Every host is fictional.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import json
import subprocess
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SHELL = ROOT / "utilities/session-shell"
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools"), str(ROOT)]


def gpu(i, busy, util, used, total=24, users=()):
    return {"i": i, "busy": busy, "util": util, "used": used, "total": total, "users": list(users)}


def host(name, gpus, cpu=20, mem=40):
    return {"name": name, "self": False, "cpu": cpu, "mem": mem, "gpus": gpus}


# The design's picture (its names as the design wrote them).
PICTURE_HOSTS = [host("서버1", [gpu(0, False, 0, 0, 48), gpu(1, True, 63, 9, 48, ["3b"])], 4, 23),
                 host("서버3", [gpu(0, True, 91, 20, 24, ["4f"]), gpu(1, False, 0, 0, 24)], 30, 41)]
PICTURE = ["서버1  0  0%  0/48G       1 63%  9/48G [3b]",
           "서버3  0 91% 20/24G [4f]  1  0%  0/24G"]

# Five hosts of two GPUs (busy, idle, two sessions on one, a use and a memory not observed, a holder not known), one of four and one of
# eight GPUs, one with none.
FIVE = [
    host("server1", [gpu(0, False, 0, 0, 48), gpu(1, True, 63, 9, 48, ["3b"])], 4, 23),
    host("server2", [gpu(0, True, 91, 20, 24, ["4f"]), gpu(1, False, 0, 0, 24)], 30, 41),
    host("server3", [gpu(0, True, 100, 22, 24, ["9c", "e8"]), gpu(1, True, 80, 21, 24, ["9c"])], 88, 77),
    host("server4", [gpu(0, False, 0, 0, 48), gpu(1, False, 0, 0, 48)], 2, 11),
    host("server5", [gpu(0, True, None, 18, 24, ["a1"]), gpu(1, True, 40, None, 24)], 19, None),
]
FOUR = host("server6", [gpu(0, True, 75, 30, 48, ["5d"]), gpu(1, False, 0, 0, 48), gpu(2, True, 12, 3, 48, ["5d"]), gpu(3, False, 0, 0, 48)], 51, 62)
EIGHT = host("server7", [gpu(i, i % 3 == 0, 97 - 9 * i if i % 3 == 0 else 0, 21 - i if i % 3 == 0 else 0, 24, ["b2"] if i % 3 == 0 else ())
                         for i in range(8)], 70, 58)
NO_GPU = host("server8", [], 11, 26)
MIXED = [FIVE[0], NO_GPU, FOUR, FIVE[2], EIGHT]

MIXED_ROWS = {
    40: [
        "server1  0   0%  0/48G",
        "         1  63%  9/48G [3b]",
        "server8 GPU 0/0 CPU 11% MEM 26%",
        "server6  0  75% 30/48G [5d]",
        "         1   0%  0/48G",
        "         2  12%  3/48G [5d]",
        "         3   0%  0/48G",
        "server3  0 100% 22/24G [9c]+1",
        "         1  80% 21/24G [9c]",
        "server7  0  97% 21/24G [b2]",
        "         1   0%  0/24G",
        "         2   0%  0/24G",
        "         3  70% 18/24G [b2]",
        "         4   0%  0/24G",
        "         5   0%  0/24G",
        "         6  43% 15/24G [b2]",
        "         7   0%  0/24G",
    ],
    48: [
        "server1  0 0% 0/48G  1 63% 9/48G [3b]",
        "server8 GPU 0/0 CPU 11% MEM 26%",
        "server6  0  75% 30/48G [5d]    1   0%  0/48G",
        "         2  12%  3/48G [5d]    3   0%  0/48G",
        "server3  0 100% 22/24G [9c]+1",
        "         1  80% 21/24G [9c]",
        "server7  0  97% 21/24G [b2]",
        "         1   0%  0/24G",
        "         2   0%  0/24G",
        "         3  70% 18/24G [b2]",
        "         4   0%  0/24G",
        "         5   0%  0/24G",
        "         6  43% 15/24G [b2]",
        "         7   0%  0/24G",
    ],
    64: [
        "server1  0   0%  0/48G         1  63%  9/48G [3b]",
        "server8 GPU 0/0 CPU 11% MEM 26%",
        "server6  0  75% 30/48G [5d]    1   0%  0/48G",
        "         2  12%  3/48G [5d]    3   0%  0/48G",
        "server3  0 100% 22/24G [9c]+1  1  80% 21/24G [9c]",
        "server7  0  97% 21/24G [b2]    1   0%  0/24G",
        "         2   0%  0/24G         3  70% 18/24G [b2]",
        "         4   0%  0/24G         5   0%  0/24G",
        "         6  43% 15/24G [b2]    7   0%  0/24G",
    ],
}
# 12-09: a 52-cell panel (48 inside), five hosts of seven letters and two GPUs, one GPU at 100% held by two sessions: a row a host (some
# in their own widths); at 40 the ones that fit in no way go onto further rows, as before.
FIVE_ROWS = {
    40: [
        "server1  0   0%  0/48G",
        "         1  63%  9/48G [3b]",
        "server2  0  91% 20/24G [4f]",
        "         1   0%  0/24G",
        "server3  0 100% 22/24G [9c]+1",
        "         1  80% 21/24G [9c]",
        "server4  0 0% 0/48G  1 0% 0/48G",
        "server5  0 ? 18/24G [a1]  1 40% ?",
    ],
    52: [
        "server1  0 0% 0/48G  1 63% 9/48G [3b]",
        "server2  0  91% 20/24G [4f]    1   0%  0/24G",
        "server3  0 100% 22/24G [9c]+1  1 80% 21/24G [9c]",
        "server4  0   0%  0/48G         1   0%  0/48G",
        "server5  0    ? 18/24G [a1]    1  40%      ?",
    ],
}

NODE = r"""
const path=require('node:path'),fs=require('node:fs');
const view=require(path.join(process.argv[1],'panel-view.cjs'));
const cells=s=>[...s].reduce((n,c)=>n+(c.codePointAt(0)>0x2e7f?2:1),0);
const jobs=JSON.parse(fs.readFileSync(0,'utf8'));
process.stdout.write(JSON.stringify(jobs.map(job=>{
  const r=view.render({width:job.width,height:job.height,side:true,model:job.model,state:'idle',harness:'claude',frame:0,since:0,brief:()=>null,sent:()=>[],
    cellWidth:cells,configuration:{},resourcesOpen:!!job.open,...(job.tab?{tab:job.tab}:{})});
  return {lines:r.rows.map(row=>row.map(p=>p.text).join('')),parts:r.rows.map(row=>row.map(p=>[p.text,!!p.dim])),hits:r.hits};
})));
"""


def styled(parts):
    from fleet import palette
    return [{"text": text, **palette.style_components(key)} for text, key in parts]


def resources(hosts, *, numbers=True):
    """The panel's RESOURCES rows as the backend sends them (``numbers=False``: a backend that sends no GPU number, the summary rows)."""
    from fleet import session_panel
    rows = session_panel.resource_rows({"observed_at": 1000.0, "hosts": hosts}, 1000.0)
    return [{"host": styled(r["host"]), "stats": [styled(item) for item in r["stats"]],
             "gpus": [{name: styled(parts) for name, parts in g.items() if numbers or name not in ("num", "held")} for g in r["gpus"]],
             "brief": [styled(item) for item in r["brief"]]} for r in rows]


def summary(hosts):
    """The one summary row's parts the backend sends with them (12-11, ``resources_summary``)."""
    from fleet import session_panel
    return styled(session_panel.resource_summary({"observed_at": 1000.0, "hosts": hosts}, 1000.0))


def model(hosts, **kw):
    from fleet import palette
    usage = [{"harness": "claude", "parts": styled([("5h ", "dim"), ("9%", "lvl_g"), (" │ ", "dim"), ("7d ", "dim"), ("72%", "lvl_y")])},
             {"harness": "codex", "parts": styled([("5h ", "dim"), ("24%", "lvl_g")])}]
    return {"styles": {key: palette.style_components(key) for key in ("dim", "loc_repo", "lvl_g", "lvl_y", "lvl_r")}, "colors": 256,
            "resources": resources(hosts, **kw), "resources_summary": summary(hosts), "usage": usage}


def paint(jobs):
    done = subprocess.run(["node", "-e", NODE, str(SHELL)], input=json.dumps(jobs), capture_output=True, text=True, timeout=600)
    if done.returncode:
        raise AssertionError(done.stdout + done.stderr)
    return json.loads(done.stdout)


def block(lines):
    """The RESOURCES head's index and how many rows it and its rows take (up to USAGE; 12-11: or up to the last row, where its one
    summary row outlasted USAGE's head)."""
    at = next((i for i, line in enumerate(lines) if line.startswith("│ RESOURCES")), None)
    if at is None:
        return None, 0
    end = next((i for i in range(at + 1, len(lines)) if lines[i].startswith("│ USAGE")), len(lines) - 2)
    return at, end - at


_BASES = {}


def readme_bases():
    """The README demo's side panel (a route box, messages, usage; every tab) at 40, 48 and 64 columns, its RESOURCES replaced per test."""
    if not _BASES:
        with mock.patch.dict(os.environ):
            from tools.fleet.tests import readme_captures, readme_demo, readme_panel
            readme_captures.isolate()
            snapshot, demo_hosts = readme_demo.snapshot()
            world = readme_panel.World(snapshot, readme_demo.NOW, demo_hosts)
            for width in (40, 48, 64):
                _BASES[width] = readme_panel.projection(world, "claude", readme_panel.API, columns=width, rows=46, side=True)["panel"]
    return _BASES


def rows_of(drawn):
    """The RESOURCES rows, without the frame, the one cell in and the trailing blanks."""
    at, size = block(drawn["lines"])
    return [line[2:-1].rstrip() for line in drawn["lines"][at + 1:at + size]] if at is not None else []


class ResourcesGpuRowTest(unittest.TestCase):
    def test_the_designs_picture_row_for_row(self):
        for drawn in paint([{"model": model(PICTURE_HOSTS), "width": w, "height": 40} for w in (48, 64)]):
            self.assertEqual(rows_of(drawn), PICTURE)

    def test_the_backend_gives_the_number_and_the_holders_and_makes_nothing_up(self):
        from fleet import session_panel
        rows = session_panel.resource_rows({"observed_at": 1000.0, "hosts": FIVE}, 1000.0)
        gpus = [g for r in rows for g in r["gpus"]]
        self.assertEqual([g["num"] for g in gpus[:2]], [[("0", "dim")], [("1", "dim")]])
        self.assertNotIn("held", gpus[0])                                        # nothing runs on it: no holder
        self.assertEqual(gpus[1]["held"], [("[3b]", "loc_repo")])
        self.assertEqual(gpus[4]["held"], [("[9c]", "loc_repo"), ("[e8]", "loc_repo")])  # each once, one part each
        self.assertNotIn("held", gpus[9])                                         # busy, its holder not known: nothing (12-11)
        self.assertNotIn("pct", gpus[8])                                          # a use not observed is not made up here
        self.assertNotIn("mem", gpus[9])
        # The open rows' fields and the host's are as they were.
        self.assertEqual({k for g in gpus for k in g} - {"num", "held"}, {"label", "pct", "mem", "users", *("gauge%d" % n for n in range(4, 11))})
        self.assertEqual(set(rows[0]), {"host", "gpus", "stats", "brief"})

    def test_an_idle_gpu_is_dim_and_a_value_not_observed_is_a_dim_question_mark(self):
        drawn, = paint([{"model": model(FIVE), "width": 64, "height": 40}])
        at, size = block(drawn["lines"])
        rows = {line[2:].split()[0]: parts for line, parts in zip(drawn["lines"][at + 1:at + size], drawn["parts"][at + 1:at + size])}
        shown = lambda name: [(t.strip(), dim) for t, dim in rows[name][3:-1] if t.strip()]  # noqa: E731 (after the frame, the cell in and the name)
        # server4: both idle, every value dim.
        self.assertEqual(shown("server4"), [("0", True), ("0%", True), ("0/48G", True), ("1", True), ("0%", True), ("0/48G", True)])
        # server1: the idle group dim; the busy one's use and session in their colors (not dim), its number and memory dim as the open rows.
        self.assertEqual(shown("server1"), [("0", True), ("0%", True), ("0/48G", True), ("1", True), ("63%", False), ("9/48G", True), ("[3b]", False)])
        # server5: a use and a memory not observed: `?`, dim; a holder not known: nothing (12-11).
        self.assertEqual(shown("server5"), [("0", True), ("?", True), ("18/24G", True), ("[a1]", False), ("1", True), ("40%", False), ("?", True)])
        # server3 (12-09): a GPU two sessions hold shows the first and how many more, dim.
        self.assertEqual(shown("server3"), [("0", True), ("100%", False), ("22/24G", True), ("[9c]", False), ("+1", True),
                                            ("1", True), ("80%", False), ("21/24G", True), ("[9c]", False)])

    def test_the_rows_keep_their_columns_at_40_48_and_64_with_four_eight_and_no_gpu_hosts(self):
        widths = (40, 48, 64)
        for width, drawn in zip(widths, paint([{"model": model(MIXED), "width": w, "height": 60} for w in widths])):
            rows = rows_of(drawn)
            self.assertEqual(rows, MIXED_ROWS[width], width)
            # Every group starts on its column: the name column and two cells, then a group's width and two cells each.
            starts = {len(row) - len(row.lstrip()) for row in rows if row.startswith(" ")}
            self.assertEqual(starts, {9}, width)

    def test_a_row_a_host_at_52_cells_with_two_sessions_and_100_percent_on_one_gpu(self):
        """12-09 (the design's "GPU 2장 서버는 지금처럼 서버당 한 줄", before the columns): one long value of one host no longer makes every
        host two rows. The sessions show the first and how many more; a host that still does not fit stands in its own widths; only where it
        fits in no way does it go onto further rows. The open rows still show every session."""
        drawn = paint([{"model": model(FIVE), "width": w, "height": 60} for w in (40, 52)] + [{"model": model(FIVE), "width": 52, "height": 60, "open": True}])
        self.assertEqual(rows_of(drawn[0]), FIVE_ROWS[40])
        self.assertEqual(rows_of(drawn[1]), FIVE_ROWS[52])
        self.assertEqual([row.split()[0] for row in rows_of(drawn[1])], ["server%d" % n for n in range(1, 6)])
        self.assertIn("[9c] [e8]", "\n".join(rows_of(drawn[2])))

    def test_short_of_rows_the_further_rows_go_first_then_the_host_rows(self):
        hosts = FIVE[:3] + [FOUR]
        heights = list(range(14, 61))
        # (12-09: at 40 cells, where every host here goes onto further rows; at 48 two of them now stand on one row.)
        base = readme_bases()[40]
        drawn = paint([{"model": {**base, "resources": resources(hosts), "resources_summary": summary(hosts)}, "width": 40, "height": h} for h in heights])
        full = rows_of(drawn[-1])
        self.assertEqual(len(full), 10)
        firsts = [row for row in full if not row.startswith(" ")]
        further = [i for i, row in enumerate(full) if row.startswith(" ")]
        # The forms it may stand in: every host row with the further rows from the first (the last host's go first), or, with none of
        # those left, the host rows from the first (the last goes first).
        forms = [[row for i, row in enumerate(full) if not row.startswith(" ") or i in further[:m]] for m in range(len(further), -1, -1)]
        forms += [firsts[:k] for k in range(len(firsts) - 1, -1, -1)]
        seen = [forms.index(rows_of(d)) for d in drawn]
        self.assertEqual(seen[-1], 0)
        self.assertGreaterEqual(len({n for n in seen if 0 < n < len(further)}), 4, "the further rows go one at a time")
        self.assertGreaterEqual(len({n for n in seen if n > len(further)}), 3, "then the host rows")
        # 12-11: with no host row left the head stays, carrying the one summary row (cut with `…` at this width).
        heads = {d["lines"][block(d["lines"])[0]][2:-1].rstrip() for d in drawn if block(d["lines"])[0] is not None and not rows_of(d)}
        self.assertTrue(heads)
        self.assertTrue(all(head.startswith("RESOURCES  GPU 6/10 in use ·") for head in heads), heads)

    def test_no_other_row_moves_and_resources_stands_alike_in_every_tab(self):
        """The same panel with the summary rows (a backend that sends no GPU number: the rows as they stood before): every other row reads the
        same, the rows under RESOURCES stand on the same rows, every press stays on its row's text, and RESOURCES is the same in every tab."""
        bases = {w: base for w, base in readme_bases().items() if w in (40, 64)}
        hosts = FIVE + [FOUR]
        jobs, keys = [], []
        for width, base in bases.items():
            for height in range(16, 61):
                for tab in ("work", "requests", "records"):
                    for numbers in (True, False):
                        jobs.append({"model": {**base, "resources": resources(hosts, numbers=numbers), "resources_summary": summary(hosts)},
                                     "width": width, "height": height, "tab": tab})
                        keys.append((width, height, tab))
        drawn = paint(jobs)
        grew = 0
        for i in range(0, len(jobs), 6):
            news = []
            for j in range(i, i + 6, 2):
                key, new, old = keys[j], drawn[j], drawn[j + 1]
                (na, nk), (oa, ok) = block(new["lines"]), block(old["lines"])
                if oa is None:
                    self.assertEqual(new["lines"], old["lines"], key)
                    news.append(None)
                    continue
                grew += nk > ok

                def rest(lines, at, size):
                    return [line for n, line in enumerate(lines) if not at <= n < at + size and line[1:-1].strip()]

                def tagged(r, at, size):
                    return [("RESOURCES" if at <= x["row"] < at + size else r["lines"][x["row"]], x["left"], x["right"], x.get("action")) for x in r["hits"]]
                self.assertEqual(rest(new["lines"], na, nk), rest(old["lines"], oa, ok), key)
                self.assertEqual(na + nk, oa + ok, key)
                self.assertEqual(new["lines"][na + nk:], old["lines"][oa + ok:], key)
                self.assertEqual(tagged(new, na, nk), tagged(old, oa, ok), key)
                # It takes only empty rows: the first row that differs is an empty one or one of RESOURCES.
                first = next((n for n, (a, b) in enumerate(zip(new["lines"], old["lines"])) if a != b), None)
                self.assertTrue(first is None or not old["lines"][first][1:-1].strip() or oa <= first < oa + ok, key)
                news.append((na, new["lines"][na:na + nk]))
            self.assertEqual(len(set(map(json.dumps, news))), 1, keys[i][:2])
        self.assertGreater(grew, 100, "the further rows stood somewhere")

    def test_the_open_rows_are_as_they_were(self):
        hosts = FIVE + [FOUR, EIGHT]
        jobs = [{"model": model(hosts, numbers=numbers), "width": w, "height": h, "open": True}
                for w in (40, 48, 64) for h in (20, 40, 80) for numbers in (True, False)]
        drawn = paint(jobs)
        for i in range(0, len(drawn), 2):
            self.assertEqual(drawn[i], drawn[i + 1], (jobs[i]["width"], jobs[i]["height"]))
        self.assertIn("   GPU0 ", "\n".join(drawn[-1]["lines"]))


if __name__ == "__main__":
    unittest.main()
