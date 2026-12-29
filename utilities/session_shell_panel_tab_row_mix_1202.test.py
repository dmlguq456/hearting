"""12-02: the side panel's tab row in the mixed form the person chose (the person: "작업 요청 기록 탭이 좀 더 누르고 싶게 만들어야 될것 같은데..";
then, of five pictures, "섞은 꼴 · 받침 줄 + 볼 것 띄우기").

1. with each tab shown, the row right under the tab row is a rule: `━` under the shown tab's press cells, `─` under the rest, as long as the
   tab row (before: an empty row);
2. no tab's word is dim, the shown tab's alone is bold (before: the others dim);
3. the count to answer alone is in the question's rose, bold, whichever tab shows; with none to answer there is no number and no rose;
4. `messages_new` above 0 puts a green `•` after the requests tab's name (and count), 0 none; a `memory_new` above 0 puts the same dot after the records tab's name (12-14), 0 or absent none;
5. in 256 colors, 8 and none, on the terminal, light and mono themes: `━` in the shown word's color, `─` in the frame's, the count in the
   question count's look and bold, the dot green (bold where no hue shows); the rule tells the shown tab apart without color too;
6. at widths 32 to 40 and 60, in Korean and English words, every row is the panel's width (a Hangul syllable two cells); short of cells the work
   count goes first, then the dot; the count to answer stays;
7. a press on the tab row or on the rule under it at the same cell carries the same `tab:<name>` (the dot's cell the requests tab's); the
   separators and the cells past the row carry none;
8. at heights 12 to 40, in every tab, with two data sets: as many rows as before, the tab row on its row, no other row changed; the rule stands
   where the empty row stood and goes where it went (the frame's three rows given to the middle, #2157, mean the same);
9. every form without tabs (the bottom layout, the folded strip, the settings screen) is the panel's before, byte for byte.

"Before" is this renderer with its tab row block put back as it was at BEFORE, so the comparison sees this change alone.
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
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RENDERER = ROOT / "utilities/session-shell/panel-view.cjs"
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools")]

BEFORE = "1188aa553"   # the tab row as v4.90.2 with the records and requests tabs' room drew it

# A: routes 5, requests 2 to answer and 2 sent, messages 4 (2 since the person's last input), a question, no new memory (a case adds
# `memory_new`); B: one route, nothing to answer, nothing new, no question.
SCRIPT = r"""
const pv=require(process.argv[1]),crypto=require('crypto');
const P=text=>({text});
const paint=(h,m)=>({glyph:P('●'),harness:P(h),model_text:P(m),effort:P('high'),ctx:P('52%'),now:'comparing'});
const route=i=>({id:'rt-'+i,title:'Route '+i,shape:'one-shot-owner',kind:'working',state:'working',kind_word:'code',role:'owner',elapsed:'12m',
  intensity:'quick',paint:paint('claude','Opus'),workers_live:[],stages:[{name:'execute',mark:'●',current:true}]});
const request=(side,i)=>({id:'rq-'+side+i,side,state:'open',who:'[b2]',title:(side==='in'?'ans ':'snd ')+(i+1),status:'open',age:'2m',
  kind:'request-'+side,paint:paint('codex','GPT')});
const doc=word=>({word,has_doc:true,total:3,counts:{topics:3},items:['one','two','three'].map((text,i)=>({key:'i:'+i,mark:'·',text,kind:'task',state:'discuss',date:'2026-11-30'}))});
const DATA={A:{routes:5,owed:2,sent:2,fresh:2,questions:1},B:{routes:1,owed:0,sent:0,fresh:0,questions:0}};
const ENGLISH={tab_work:'Work',tab_requests:'Talk',tab_records:'Records'};
const model=(c,d,styles)=>({styles,colors:c.colors||256,no_color:c.colors===0,labels:c.english?ENGLISH:{},tag:'[e9]',repo_side:[P('hearting')],
  repo:[P('hearting')],selected:[P('Opus high')],context_side:[P('52%')],session_title:'Tab row',now:'Comparing the tab row',
  route_count:d.routes,route_total:d.routes,routes:Array.from({length:d.routes},(_,i)=>route(i)),
  requests:[...Array.from({length:d.owed},(_,i)=>request('in',i)),...Array.from({length:d.sent},(_,i)=>request('out',i))],
  messages:['ready','waiting for review','started','done'].map(text=>({way:'←',who:'[b2]',harness:'codex',when:'09:01',kind:'notice',text,body:text})),
  messages_new:d.fresh,...(d.memory_new!==undefined?{memory_new:d.memory_new}:{}),status_doc:doc('STATUS'),backlog_doc:doc('BACKLOG'),
  memory_items:['first rule','second rule'].map((text,i)=>({text,kind:'decision',scope:'project',tier:'durable',age:i+'h'})),
  resources:[{host:[P('atlas')],brief:[[P('CPU 34%')]]}],usage:['claude','codex'].map(harness=>({harness,parts:[P('7d 52%')]}))});
const briefOf=d=>()=>d.questions?{count:d.questions,answerable:true,label:'QUESTIONS',
  waits:Array.from({length:d.questions},(_,i)=>({word:'answer wait',answerable:true,open:'S4:'+i,line:[P('Which order '+i+'?')]}))}:null;
const given=JSON.parse(require('fs').readFileSync(0,'utf8'));
const out=given.cases.map(c=>{
  const d={...DATA[c.data||'A'],...(c.over||{})},colors=c.colors??256,styles=given.styles[String(colors)];
  const configuration={theme:c.theme||'terminal',rule_motion:'off'};
  const args={width:c.width??36,height:c.height??40,side:c.side??true,fill:true,harness:'claude',model:model(c,d,styles),state:'idle',frame:1,
    brief:briefOf(d),background:'dark',configuration,folded:c.folded??false};
  if(c.tab!==undefined)args.tab=c.tab;
  if(c.settings!==undefined)args.settings={index:c.settings,value:{...pv.defaults}};
  args.tabGap=false;   // (12-22: the empty row over the tab row, `session_shell_panel_tab_gap_1222`, is set aside here: with it the panel is the one a row lower without it.)
  const v=pv.render(args),rows=v.rows.map(r=>r.map(p=>p.text).join(''));
  if(c.digest)return {digest:crypto.createHash('sha256').update(JSON.stringify({rows:v.rows,hits:v.hits})).digest('hex')};
  if(c.lean)return {rows,hits:v.hits};
  // the dot's expected look: the panel's green on this face (Fleet's `lvl_g` painted as the panel paints its rows)
  const dot=pv.appearance([[{text:'•',...styles.lvl_g}]],configuration,{colors:c.colors||256,noColor:c.colors===0,background:'dark'})[0][0];
  return {rows,parts:v.rows,hits:v.hits,dot};
});
process.stdout.write(JSON.stringify(out));
"""

TABS = ("work", "requests", "records")
WORDS = {False: ("작업", "소통", "기록"), True: ("Work", "Talk", "Records")}
# (12-16: the second tab is `소통`; the before renderer's tab row block still says `요청`.)
NAMES = WORDS[False] + WORDS[True] + ("요청",)
TAB_ROW = re.compile(r"│ +(작업|Work)( \d+)? │ (소통|요청|Talk)")
EMPTY, BAR = re.compile(r"│ +│"), re.compile(r"│ [━─]+ *│")
STYLES = {}


def styles():
    """Fleet's styles as the backend sends them for 256 colors, 8 and none (`session_shell.PANEL_STYLE_KEYS`)."""
    if not STYLES:
        from fleet.palette import style_components
        from session_shell import PANEL_STYLE_KEYS
        for colors in (256, 8, 0):
            STYLES[str(colors)] = {key: style_components(key, colors=colors or 256, no_color=not colors) for key in PANEL_STYLE_KEYS}
    return STYLES


def render(*cases, renderer=RENDERER):
    done = subprocess.run(["node", "-e", SCRIPT, str(renderer)], input=json.dumps({"cases": list(cases), "styles": styles()}),
                          check=True, capture_output=True, text=True, timeout=600)
    return json.loads(done.stdout)


def cells(text):
    return sum(2 if ord(c) > 0x2E7F else 1 for c in text)


def columns(row):
    """Each screen cell's character (a wide one's second cell None)."""
    out = []
    for c in row:
        out += [c, None] if ord(c) > 0x2E7F else [c]
    return out


def tab_row(view):
    return next(i for i, row in enumerate(view["rows"]) if TAB_ROW.match(row))


def shown_cells(view, tab):
    """The screen columns of the shown tab's press on the tab row."""
    at = tab_row(view)
    hit = next(h for h in view["hits"] if h["row"] == at and h["action"] == "tab:" + tab)
    return set(range(hit["left"], hit["right"] + 1))


def tab_parts(view):
    """The tab row's parts between the borders and its words' parts by tab (a name, its count, the dot)."""
    parts = view["parts"][tab_row(view)]
    inner = [p for p in parts[1:-1] if p["text"].strip()]
    out, i = {}, -1
    for part in inner:
        if part["text"].strip() == "│":
            continue
        if part["text"].strip() in NAMES or part["text"].split(" ")[0] in NAMES:
            i += 1
        out.setdefault(TABS[i], []).append(part)
    return out


class Scratch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scratch = tempfile.TemporaryDirectory()
        old = subprocess.check_output(["git", "show", BEFORE + ":utilities/session-shell/panel-view.cjs"], cwd=ROOT, text=True, timeout=10)
        before = before_source(RENDERER.read_text(encoding="utf-8"), old)
        before = before.replace("./settings-popup.cjs", str(RENDERER.with_name("settings-popup.cjs")))
        cls.before = Path(cls.scratch.name) / "panel-view-before.cjs"
        cls.before.write_text(before, encoding="utf-8")
        # the same with a `·` in the empty row under the tab row: where it stands that row was kept (an empty middle row looks alike)
        empty = "if(content||view.tabs){spacers.add(top.length);top.push([]);}"
        assert before.count(empty) == 1, "the empty row under the tab row is not where it was at " + BEFORE
        cls.marked = Path(cls.scratch.name) / "panel-view-marked.cjs"
        cls.marked.write_text(before.replace(empty, empty.replace("top.push([])", "top.push(view.tabs?[text('·')]:[])")), encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        cls.scratch.cleanup()


def block(source):
    """The tab row block: from `if(view.tabs){` after the content rows to the line that adds the empty row under the metadata."""
    start = source.index("      if(view.tabs){\n", source.index("const content=title||now"))
    end = source.index("spacers.add(top.length);top.push([]);}\n", start)
    return start, end + len("spacers.add(top.length);top.push([]);}\n")


def before_source(now, old):
    (i, j), (a, b) = block(now), block(old)
    return now[:i] + old[a:b] + now[j:]


class Rule(Scratch):
    def test_1_the_row_under_the_tab_row_is_the_rule(self):
        for width in (36, 60):
            views = render(*({"tab": tab, "width": width} for tab in TABS))
            old = render(*({"tab": tab, "width": width} for tab in TABS), renderer=self.before)
            for tab, view, was in zip(TABS, views, old):
                at = tab_row(view)
                row, under = view["rows"][at], columns(view["rows"][at + 1])
                self.assertTrue(BAR.fullmatch(view["rows"][at + 1]), (tab, view["rows"][at + 1]))
                heavy = {c for c, ch in enumerate(under) if ch == "━"}
                self.assertEqual(heavy, shown_cells(view, tab), tab)
                # as long as the tab row: from the cell under its first one to the last tab's press; blank past it
                last = max(h["right"] for h in view["hits"] if h["row"] == at)
                self.assertEqual({c for c, ch in enumerate(under) if ch in "━─"}, set(range(2, last + 1)), tab)
                self.assertEqual(last, cells(row.rstrip(" │")))
                # before: an empty row
                self.assertTrue(EMPTY.fullmatch(was["rows"][tab_row(was) + 1]), tab)

    def test_2_no_tab_is_dim_and_the_shown_one_alone_is_bold(self):
        views = render(*({"tab": tab} for tab in TABS))
        old = render(*({"tab": tab} for tab in TABS), renderer=self.before)
        for tab, view, was in zip(TABS, views, old):
            for name, parts in tab_parts(view).items():
                word = parts[0]
                self.assertFalse(word.get("dim"), (tab, name))
                self.assertEqual(bool(word.get("bold")), name == tab, (tab, name))
                self.assertEqual(word.get("foreground"), tab_parts(view)[tab][0].get("foreground"), (tab, name))
            # before: the others dim
            self.assertTrue(all(parts[0].get("dim") for name, parts in tab_parts(was).items() if name != tab), tab)


class Marks(Scratch):
    def test_3_the_count_to_answer_alone_is_rose_and_bold(self):
        views = render(*({"tab": tab} for tab in TABS), *({"tab": tab, "over": {"owed": 0}} for tab in TABS))
        for tab, view in zip(TABS, views[:3]):
            parts = tab_parts(view)
            count = next(p for p in parts["requests"] if p["text"] == "2")
            self.assertEqual(count.get("role"), "accent", tab)
            self.assertTrue(count.get("bold"), tab)
            self.assertFalse(count.get("dim"), tab)
            q = next(i for i, row in enumerate(view["rows"]) if "QUESTIONS" in row)
            question = next(p for p in view["parts"][q] if p.get("role") == "accent" and p["text"] == "1")
            self.assertEqual(count.get("foreground"), question.get("foreground"), tab)
            others = [p for name in TABS for p in parts[name] if p is not count]
            self.assertFalse([p for p in others if p.get("role") == "accent" or p.get("foreground") == count.get("foreground")], tab)
            self.assertIn("작업 5 │ 소통 2• │ 기록", view["rows"][tab_row(view)])
        for tab, view in zip(TABS, views[3:]):
            self.assertIn("│ 소통• │ 기록", view["rows"][tab_row(view)], tab)
            self.assertFalse([p for p in view["parts"][tab_row(view)] if p.get("role") == "accent"], tab)

    def test_4_new_messages_put_a_dot_after_the_requests_tab(self):
        cases = [{"tab": tab, "over": over} for tab in TABS
                 for over in ({}, {"fresh": 0}, {"fresh": 0, "owed": 0}, {"fresh": 5, "owed": 0},
                              {"memory_new": 3}, {"fresh": 0, "memory_new": 3})]
        for case, view in zip(cases, render(*cases)):
            row, parts = view["rows"][tab_row(view)], tab_parts(view)
            fresh = case["over"].get("fresh", 2) > 0
            memory = case["over"].get("memory_new", 0) > 0
            self.assertEqual(row.count("•"), int(fresh) + int(memory), case)
            if fresh:
                dot = parts["requests"][-1]
                self.assertEqual(dot["text"], "•", case)
                self.assertEqual(dot.get("foreground"), view["dot"].get("foreground"), case)
                self.assertFalse(dot.get("dim"), case)
                self.assertRegex(row, r"│ 소통( 2)?• │ 기록•? ", case)
            # 12-14: a `memory_new` puts the same green dot after the records tab's name
            records = "".join(p["text"] for p in parts["records"])
            self.assertEqual(records.endswith("•"), memory, case)
            if memory:
                dot = parts["records"][-1]
                self.assertEqual(dot.get("foreground"), view["dot"].get("foreground"), case)
            self.assertRegex(row, r"기록•? +│$" if memory else r"기록 +│$", case)


class Looks(Scratch):
    def test_5_every_color_count_and_theme(self):
        cases = [{"tab": tab, "colors": colors, "theme": theme} for colors in (256, 8, 0) for theme in ("terminal", "light", "mono") for tab in TABS]
        views = render(*cases)
        for i in range(0, len(cases), 3):
            bars = []
            for case, view in zip(cases[i:i + 3], views[i:i + 3]):
                at, tab = tab_row(view), case["tab"]
                parts, under = tab_parts(view), view["parts"][at + 1]
                word = parts[tab][0]
                self.assertTrue(word.get("bold"), case)
                for name in TABS:
                    self.assertFalse(parts[name][0].get("dim"), (case, name))
                    self.assertEqual(bool(parts[name][0].get("bold")), name == tab, (case, name))
                heavy = [p for p in under if "━" in p["text"]]
                light = [p for p in under if "─" in p["text"]]
                self.assertTrue(heavy and light, case)
                self.assertEqual({p.get("foreground") for p in heavy}, {word.get("foreground")}, case)
                self.assertFalse(any(p.get("dim") for p in heavy), case)
                border = under[0]   # the frame's own `│`
                self.assertEqual(border["text"], "│")
                # 12-22: an idle session's frame takes its harness's color; the rule under the tabs keeps the neutral frame gray, as it does while it runs.
                line = {"terminal": (244, False), "light": (243, False)}.get(case["theme"]) if case["colors"] == 256 else None
                self.assertEqual({(p.get("foreground"), bool(p.get("dim"))) for p in light}, {line or (border.get("foreground"), bool(border.get("dim")))}, case)
                count = next(p for p in parts["requests"] if p["text"] == "2")
                q = next(j for j, row in enumerate(view["rows"]) if "QUESTIONS" in row)
                question = next(p for p in view["parts"][q] if p.get("role") == "accent" and p["text"] == "1")
                self.assertEqual(count.get("foreground"), question.get("foreground"), case)
                self.assertTrue(count.get("bold"), case)
                dot = parts["requests"][-1]
                self.assertEqual((dot["text"], dot.get("foreground")), ("•", view["dot"].get("foreground")), case)
                plain = case["colors"] == 0 or case["theme"] == "mono"
                self.assertEqual(bool(dot.get("bold")), plain, case)
                if plain:
                    self.assertIsNone(count.get("foreground"), case)
                else:
                    self.assertNotEqual(count.get("foreground"), word.get("foreground"), case)
                    self.assertNotEqual(dot.get("foreground"), word.get("foreground"), case)
                bars.append(view["rows"][at + 1])
            # without color too, the rule alone tells which tab shows
            self.assertEqual(len(set(bars)), 3, cases[i])


class Widths(Scratch):
    def test_6_rows_fit_and_the_work_count_goes_first_then_the_dot(self):
        cases = [{"tab": tab, "width": width, "english": english} for english in (False, True)
                 for width in (*range(32, 41), 60) for tab in TABS]
        for case, view in zip(cases, render(*cases)):
            width, (w, r, c) = case["width"], WORDS[case["english"]]
            for row in view["rows"]:
                self.assertEqual(cells(row), width, (case, row))
            forms = [f"{w} 5 │ {r} 2• │ {c}", f"{w} │ {r} 2• │ {c}", f"{w} │ {r} 2 │ {c}"]
            expected = next(form for form in forms if 1 + cells(form) <= width - 4)
            self.assertEqual(view["rows"][tab_row(view)].strip("│ "), expected, case)
            self.assertTrue(BAR.fullmatch(view["rows"][tab_row(view) + 1]), case)

    def test_7_the_tab_row_and_its_rule_press_alike(self):
        cases = [{"tab": tab, "width": width, "english": english} for english in (False, True) for width in (32, 36, 60) for tab in TABS]
        for case, view in zip(cases, render(*cases)):
            at = tab_row(view)
            press = {row: {c: h["action"] for h in view["hits"] if h["row"] == row for c in range(h["left"], h["right"] + 1)}
                     for row in (at, at + 1)}
            self.assertEqual(press[at], press[at + 1], case)
            self.assertEqual(set(press[at].values()), {"tab:" + tab for tab in TABS}, case)
            row = columns(view["rows"][at])
            separators = [i for i, ch in enumerate(row) if ch == "│" and 0 < i < len(row) - 1]
            self.assertEqual(len(separators), 2, case)
            for i in separators:
                self.assertNotIn(i, press[at], case)
            last = max(i for i, ch in enumerate(row[:-1]) if ch != " ")   # (a wide word's second cell counts)
            self.assertEqual(max(press[at]), min(last + 1, case["width"] - 3), case)   # (a press never reaches the frame's right cell)
            for i, ch in enumerate(row):
                if ch not in (" ", "│", None) and i < len(row) - 1:
                    self.assertIn(i, press[at], (case, ch))
            if "•" in row:
                self.assertEqual(press[at][row.index("•")], "tab:requests", case)


class Heights(Scratch):
    def test_8_only_the_tab_row_and_the_row_under_it_change(self):
        cases = [{"tab": tab, "data": data, "width": width, "height": height, "lean": True}
                 for data in "AB" for width in (36, 60) for height in range(12, 41) for tab in TABS]
        old, marked, new, gone = render(*cases, renderer=self.before), render(*cases, renderer=self.marked), render(*cases), set()
        for case, was, mark, now in zip(cases, old, marked, new):
            where = {k: case[k] for k in ("tab", "data", "width", "height")}
            self.assertEqual(len(now["rows"]), len(was["rows"]), where)
            at = tab_row(was)
            self.assertEqual(tab_row(now), at, where)
            for i, (a, b, m) in enumerate(zip(was["rows"], now["rows"], mark["rows"])):
                if i not in (at, at + 1):
                    self.assertEqual(b, a, (where, i))
                if i != at + 1:
                    self.assertEqual(m, a, (where, i))   # (the mark moves nothing)
            if re.fullmatch(r"│ · +│", mark["rows"][at + 1]):
                self.assertTrue(EMPTY.fullmatch(was["rows"][at + 1]), where)
                self.assertTrue(BAR.fullmatch(now["rows"][at + 1]), where)
            else:
                # no rule where no empty row stood: the row there is the row before
                self.assertEqual(now["rows"][at + 1], was["rows"][at + 1], where)
                gone.add((case["data"], case["width"], case["height"]))
            keep = lambda hits: sorted(json.dumps(h, sort_keys=True) for h in hits if h["row"] not in (at, at + 1))
            self.assertEqual(keep(now["hits"]), keep(was["hits"]), where)
        # the rule goes with the empty row in a low window
        self.assertTrue(gone, "no height took the empty row away")


class Untouched(Scratch):
    def test_9_forms_without_tabs_are_the_panel_before(self):
        forms = [{"side": False, "height": height} for height in (6, 8, 12, 20)] + [
            {"side": True, "folded": True, "height": 40}, {"side": False, "folded": True, "height": 10},
            {"side": True, "height": 30, "settings": 2}, {"side": True, "height": 12, "settings": 0}]
        cases = [{**form, "data": data, "width": width, "colors": colors, "digest": True, **({"tab": tab} if tab else {})}
                 for data in "AB" for form in forms for width in (36, 69, 100) for colors in (256, 0) for tab in (None, *TABS)]
        old, new = render(*cases, renderer=self.before), render(*cases)
        for case, was, now in zip(cases, old, new):
            self.assertEqual(now["digest"], was["digest"], case)


if __name__ == "__main__":
    unittest.main()
