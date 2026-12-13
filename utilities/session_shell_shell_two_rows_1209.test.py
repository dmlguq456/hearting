"""12-09: the SHELL box's second row (the person: "쉘파일 명령어 도는걸 패널에 뜨게끔 해둔것 같은데 지금은 설명 같은게 뜨는 느낌인데,
실제 쉘파일 명령어나 종류 같은 것들도 함께 표시해서 두줄 정도가 뜨게끔 해줘.").

1. The producer tells a row's kind from the job's own fields (a Claude Bash confirmed in the background, else Bash; Codex's
   `exec_command`, `write_stdin`, exec cell and exec JSON command; OpenCode's `!` shell and its background tool; nothing else),
   the cache keeps it, and the presentation words it in the person's language, with the command as the second row's detail only
   where the description names the first row.
2. At widths 36, 48 and 64 three commands (a running background Bash with its description, one with no description, one finished)
   each take a second row, two cells in, dim: the kind, then the command where the first row is the description. A first row that is
   the command already is not repeated under it. Past the box the command's end is cut, no `…`, its program's name kept.
3. Short of rows: the output's line, then the second rows (the last command's first), then the commands, then all but the head row;
   a taller panel never shows less.
4. Where the middle stands whole, the rows outside the SHELL box are those of the box without its second rows, byte for byte, and the
   requests and records tabs are unchanged; at every height the frame stays alike in every tab.
5. The popup puts the kind before the command.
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
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools")]

from fleet import config, session_panel  # noqa: E402
from fleet.collectors import shell_jobs  # noqa: E402

RENDERER = ROOT / "utilities/session-shell/panel-view.cjs"
NOW = time.time()
WIDTHS = (36, 48, 64)
SCRIPT = r"""
const pv=require(process.argv[1]);
const P=text=>({text});
const paint=(h,m)=>({glyph:P('●'),harness:P(h),model_text:P(m),effort:P('high'),ctx:P('52%'),now:'comparing'});
const route=i=>({id:'rt-'+i,title:'Route '+i,shape:'one-shot-owner',kind:'working',state:'working',kind_word:'code',role:'owner',elapsed:'12m',
  intensity:'quick',paint:paint('claude','Opus'),workers_live:[],stages:[{name:'execute',mark:'●',current:true}],zone:i?'dispatch':'direct'});
const given=JSON.parse(require('fs').readFileSync(0,'utf8'));
const out=given.cases.map(c=>{
  const model={labels:{},tag:'[e9]',repo_side:[P('hearting')],repo:[P('hearting')],selected:[P('Opus high')],context_side:[P('52%')],
    session_title:'Shell box',now:'Comparing',route_count:c.routes,route_total:c.routes,routes:Array.from({length:c.routes},(_,i)=>route(i)),
    requests:[{id:'rq-1',side:'in',state:'open',who:'[b2]',title:'ans',status:'open',age:'2m',kind:'request-in',paint:paint('codex','GPT')}],
    messages:[{way:'←',who:'[b2]',harness:'codex',when:'09:01',kind:'notice',text:'ready',body:'ready'}],
    memory_items:[{text:'a rule',kind:'decision',scope:'project',tier:'durable',age:'1h'}],
    shells:given[c.set||'shells']};
  if(c.popup)return {rows:pv.shellBody({model,columns:c.popup}).map(r=>r.map(p=>p.text).join(''))};
  const args={width:c.width,height:c.height,side:true,fill:true,harness:'claude',model,state:'idle',frame:1,brief:()=>null,
    background:'dark',configuration:{theme:'terminal',rule_motion:'off'},folded:false,tab:c.tab||'work'};
  const v=pv.render(args);
  return {rows:v.rows.map(r=>r.map(p=>p.text).join('')),parts:c.parts?v.rows:undefined,hits:c.hits?v.hits:undefined};
});
process.stdout.write(JSON.stringify(out));
"""


def job(state, **values):
    return {"state": state, "exit": None, "failed": False, "description": None, "command": None, "kind": None, "cell": None, "output": None,
            "started_at": NOW - 720, "completed_at": None, "elapsed_s": None, "tail": [], **values}


# Made-up commands only: a running background Bash with its description, one with no description, one finished.
JOBS = [
    job("running", description="Run the unit suite", command="python3 tools/run-tests.py --select utilities/demo.test.py",
        kind="background", output="/tmp/claude-1/demo/tasks/b1.output", tail=["collecting", "41 passed in 3.2s"]),
    job("running", command="npm run build --watch", kind="bash", started_at=NOW - 300),
    job("done", description="Fetch the demo remote", command="git fetch demo-remote --prune", kind="background", exit=0,
        elapsed_s=40, completed_at=NOW - 60),
]
# (the middle command with neither a kind nor a description: no second row of its own, between two that have one)
GAP = [JOBS[0], job("unknown", command="make demo-target", started_at=NOW - 300), JOBS[2]]


def shown(rows, language="en"):
    with mock.patch.object(config, "ui_language", return_value=language):
        return session_panel.presentation({}, {"session_shells": {"claude\0s": rows}}, "claude", "s", 40, now=NOW)["shells"]


def render(*cases, language="en"):
    rows = shown(JOBS, language)
    given = {"shells": rows, "bare": [dict(row, kind="", detail="") for row in rows], "gap": shown(GAP, language), "cases": list(cases)}
    result = subprocess.run(["node", "-e", SCRIPT, str(RENDERER)], input=json.dumps(given), capture_output=True, text=True, timeout=120)
    if result.returncode:
        raise AssertionError(result.stderr)
    return json.loads(result.stdout)


def box(rows):
    """(top, end, content column) of the SHELL box, or None where it stands as a head row or not at all."""
    at = next((i for i, row in enumerate(rows) if re.search(r"\d SHELL", row)), None)
    if at is None or "╭" not in rows[at]:
        return None
    return at, next(i for i in range(at + 1, len(rows)) if "╰" in rows[i]), rows[at].index("╭") + 2


def commands(rows):
    """Each shown command as (first row, second row or None, tail row or None), the content between the box's borders."""
    found = box(rows)
    if not found:
        return []
    at, end, col = found
    out = []
    for row in rows[at + 1:end]:
        inside = re.sub(r" │ *│$", "", row[col:]).rstrip()                # (the box's right border, then the panel's)
        if row[col] != " ":
            out.append([inside, None, None])
        elif "└" in row:
            out[-1][2] = inside
        else:
            out[-1][1] = inside
    return out


class ShellTwoRowsTests(unittest.TestCase):
    # 1 ---------------------------------------------------------------------------------------------
    def test_kind_comes_from_the_jobs_own_fields_and_is_worded(self):
        kind = shell_jobs.panel_shell_kind
        self.assertEqual(kind({"harness": "claude", "background_state": "confirmed"}), "background")
        self.assertEqual(kind({"harness": "claude", "background_state": "unknown"}), "bash")
        for record, word in (("codex.exec_command", "exec_command"), ("codex.write_stdin", "write_stdin"),
                             ("codex.exec-cell", "exec"), ("codex.command_execution", "shell")):
            self.assertEqual(kind({"harness": "codex", "native_record_kind": record}), word)
        self.assertEqual(kind({"harness": "opencode", "native_record_kind": "session-message-shell"}), "shell")
        self.assertEqual(kind({"harness": "opencode", "native_record_kind": "assistant-shell-tool-part"}), "background")
        self.assertEqual(kind({"harness": "opencode",
                               "native_record_kind": "assistant-shell-tool-part-foreground"}), "shell")
        for unknown in ({"harness": "codex", "native_record_kind": "codex.other"}, {"harness": "opencode"}, {"harness": "gemini"}, {}):
            self.assertIsNone(kind(unknown))
        row = shell_jobs.panel_shell_rows([shell_jobs.normalize_job({
            "harness": "codex", "session_id": "thr-a", "source_generation": "1", "source_locator": "/x", "native_id": "handle:7",
            "native_record_kind": "codex.write_stdin", "command": "make demo", "native_status": "running", "started_at": NOW - 9}, now=NOW)], now=NOW)[0]
        self.assertEqual(row["kind"], "write_stdin")
        english, korean = shown(JOBS), shown(JOBS, "ko")
        self.assertEqual([(r["name"], r["kind"], r["detail"]) for r in english], [
            ("Run the unit suite", "background", "python3 tools/run-tests.py --select utilities/demo.test.py"),
            ("npm run build --watch", "Bash", ""),                                  # the first row is the command: not repeated
            ("Fetch the demo remote", "background", "git fetch demo-remote --prune")])
        self.assertEqual([r["kind"] for r in korean], ["백그라운드", "Bash", "백그라운드"])
        self.assertEqual(shown([job("running", command="ls -la", kind="shell")], "ko")[0]["kind"], "셸")
        # a kind the panel does not know, or none, is not written
        self.assertEqual([r["kind"] for r in shown([job("running", command="ls", kind="mystery"), job("running", cell="3")])], ["", ""])

    # 2 ---------------------------------------------------------------------------------------------
    def test_each_command_takes_a_dim_second_row_at_three_widths(self):
        views = render(*[{"width": w, "height": 40, "routes": 1, "parts": True} for w in WIDTHS])
        for width, view in zip(WIDTHS, views):
            rows = view["rows"]
            self.assertTrue(all(sum(2 if ord(ch) > 0x2e7f else 1 for ch in row) == width for row in rows), rows)
            shown_rows = commands(rows)
            self.assertEqual(len(shown_rows), 3, rows)
            (first, two, tail), (second, two2, tail2), (third, two3, tail3) = shown_rows
            self.assertRegex(first, r"^⠙ Run the unit suite +12m$")
            self.assertRegex(second, r"^⠙ npm run build --watch +5m$")
            self.assertRegex(third, r"^✓ Fetch the demo remote +40s$")
            self.assertEqual(tail, "  └ 41 passed in 3.2s")
            self.assertIsNone(tail2)
            # the kind, then the command, two cells in; cut at the box's edge with no `…`, the program's name kept
            for row, command in ((two, "python3 tools/run-tests.py --select utilities/demo.test.py"), (two3, "git fetch demo-remote --prune")):
                self.assertTrue(row.startswith("  background python3" if command.startswith("python3") else "  background git"), (width, row))
                self.assertNotIn("…", row)
                self.assertTrue(command.startswith(row[len("  background "):]), (width, row))
            self.assertEqual(two2, "  Bash")                                       # the command is not repeated under itself
            at, end, col = box(rows)
            if width == 36:
                self.assertLess(len(two) - 13, len(JOBS[0]["command"]))           # (at 36 cells the command is cut)
            # every second row is dim, and a press on it opens the popup as the box's other rows do
            for index in range(at + 1, end):
                if rows[index][col] == " " and "└" not in rows[index]:
                    painted = [p for p in view["parts"][index] if p["text"].strip() and p["text"].strip() not in ("│",)]
                    self.assertTrue(painted and all(p.get("dim") for p in painted), (width, view["parts"][index]))
        hits = render({"width": 48, "height": 40, "routes": 1, "hits": True})[0]
        at, end, _col = box(hits["rows"])
        self.assertEqual({h["action"] for h in hits["hits"] if at <= h["row"] <= end}, {"popup:SHELL"})
        self.assertEqual(sorted({h["row"] for h in hits["hits"] if at <= h["row"] <= end}), list(range(at, end + 1)))
        # Korean words, at the same widths
        for width, view in zip(WIDTHS, render(*[{"width": w, "height": 40, "routes": 1} for w in WIDTHS], language="ko")):
            rows = commands(view["rows"])
            self.assertTrue(rows[0][1].startswith("  백그라운드 python3"), (width, rows))
            self.assertEqual(rows[1][1], "  Bash")

    # 3 ---------------------------------------------------------------------------------------------
    def test_short_of_rows_second_rows_go_after_the_tail_and_before_the_commands(self):
        heights = list(range(44, 5, -1))
        sets = {"shells": (True, True, True), "gap": (True, False, True)}      # (which commands have a second row at all)
        cases = [{"width": w, "height": h, "routes": r, "set": name} for name in sets for w in WIDTHS for r in (1, 2) for h in heights]
        views = iter(render(*cases))
        for name, able in sets.items():
            whole = sum(able)
            for width in WIDTHS:
                for routes in (1, 2):
                    before, seen = None, set()
                    for height in heights:
                        rows = next(views)["rows"]
                        found = commands(rows)
                        head = any(re.search(r"\d SHELL", row) for row in rows)
                        twos = [two is not None for (_first, two, _tail), can in zip(found, able) if can]
                        tail = sum(1 for *_x, t in found if t)
                        case = (name, width, routes, height)
                        self.assertFalse(any(two is not None for (_f, two, _t), can in zip(found, able) if not can), case)
                        self.assertEqual(twos, sorted(twos, reverse=True), case)  # the last command's second row goes first
                        if found and len(found) < 3:
                            self.assertFalse(any(twos), case)                    # every second row goes before a command does
                        if found and not all(twos):
                            self.assertEqual(tail, 0, case)                      # the output's line goes before a second row
                        now = (head, len(found), sum(twos), tail)
                        seen.add(now[1:])
                        if before:
                            self.assertGreaterEqual(before, now, case)            # one row lower never shows more
                        before = now
                    expected = {(3, n, 0) for n in range(whole + 1)} | {(3, whole, 1), (2, 0, 0), (1, 0, 0), (0, 0, 0)}
                    self.assertTrue(expected <= seen, (name, width, routes, seen))

    # 4 ---------------------------------------------------------------------------------------------
    def test_rows_outside_the_box_and_other_tabs_are_unchanged(self):
        def outside(rows):
            at, end, _col = box(rows)
            blank = re.compile(r"^│ *│$")
            return rows[:at], [row for row in rows[end + 1:] if not blank.match(row)]
        cases = [{"width": w, "height": h, "routes": r, "tab": tab, "set": kind}
                 for w in WIDTHS for h in (36, 44) for r in (1, 2) for tab in ("work", "requests", "records") for kind in ("shells", "bare")]
        views = iter(render(*cases))
        for w in WIDTHS:
            for h in (36, 44):
                for r in (1, 2):
                    got = {(tab, kind): next(views)["rows"] for tab in ("work", "requests", "records") for kind in ("shells", "bare")}
                    case = (w, h, r)
                    self.assertTrue(all(two for _f, two, _t in commands(got["work", "shells"])), case)   # (the box stands whole)
                    self.assertEqual(outside(got["work", "shells"]), outside(got["work", "bare"]), case)
                    for tab in ("requests", "records"):
                        self.assertEqual(got[tab, "shells"], got[tab, "bare"], (tab, case))

        def frame(rows):
            at = next(i for i, row in enumerate(rows) if re.search(r"작업.*│.*요청.*│.*기록", row))
            return rows[:at + 1] + ["━" in rows[at + 1]]
        heights = range(8, 45)
        cases = [{"width": w, "height": h, "routes": 1, "tab": tab} for w in WIDTHS for h in heights for tab in ("work", "requests", "records")]
        views = iter(render(*cases))
        for w in WIDTHS:
            for h in heights:
                frames = {tab: frame(next(views)["rows"]) for tab in ("work", "requests", "records")}
                self.assertEqual(frames["requests"], frames["work"], (w, h))
                self.assertEqual(frames["records"], frames["work"], (w, h))

    # 5 ---------------------------------------------------------------------------------------------
    def test_popup_puts_the_kind_before_the_command(self):
        rows = render({"popup": 60, "routes": 0, "width": 40, "height": 30})[0]["rows"]
        self.assertIn("⠋ Run the unit suite 12m", rows[0])
        self.assertEqual([row.strip() for row in rows[1:3]], ["kind background", "command python3 tools/run-tests.py --select"])
        text = "\n".join(row.strip() for row in rows)
        self.assertIn("⠋ npm run build --watch 5m\nkind Bash\ncommand npm run build --watch", text)
        self.assertTrue(all(len(row) <= 60 for row in rows))


if __name__ == "__main__":
    unittest.main()
