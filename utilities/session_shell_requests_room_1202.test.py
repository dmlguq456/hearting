"""12-02: the requests tab's MESSAGES get their room as the records tab's MEM did (the person: "요청에서 메시지도 마찬가지 맥락으로" ·
"탭을 나눴으면 그래도 되잖아").

1. a tall requests tab shows five messages, a long one on two rows (before: three, one row each);
2. in a low window (18 to 30 rows) the middle does not overflow and gives way in its order (the second rows, the oldest message's first; then
   the fifth and fourth messages; then as before), never showing fewer request rows or messages than the panel before at the same height,
   and (12-02, merged with v4.90.2's frame rows) a taller window never fewer messages beside the same request rows;
3. the frame stands on the same rows in every tab with messages on two rows (also `session_shell_panel_tabs_1201` and
   `session_shell_records_room_1202`, whose frame tests take a two-row message input);
4. a press on a message's second row opens the MESSAGES popup, as its first row does;
5. the bottom layout keeps its three two-row messages, and the folded strip, the settings screen and the work and records tabs do not change
   with the messages' text (12-02, the work tab's boxes: but for the frame's three rows without a word, which go where the requests tab's
   middle stands larger too).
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

ROOT = Path(__file__).resolve().parents[1]
RENDERER = ROOT / "utilities/session-shell/panel-view.cjs"

# The data: received requests 2, sent requests 2, messages 8 (four long, the newest last).
SCRIPT = r"""
const pv=require(process.argv.at(-1));
const P=text=>({text});
const styles={dim:{dim:true},plain:{},loc_repo:{foreground:253},lvl_g:{foreground:150},lvl_y:{foreground:186},lvl_r:{foreground:217,bold:true},g_blocked:{foreground:217},g_idle:{foreground:250}};
const paint=(h,m)=>({glyph:P('●'),harness:P(h),model_text:P(m),effort:P('high'),ctx:P('52%'),now:'comparing'});
const requests=n=>Array.from({length:n},(_,i)=>({id:'rq-'+String(i).padStart(6,'0'),side:i<2?'in':'out',state:'open',who:i<2?'[b2]':'[73]',
  title:(i<2?'Review the panel tabs ':'Check the records room ')+i,status:'open',age:(i+2)+'m',kind:i<2?'request-in':'request-out',paint:paint('codex','GPT')}));
const LONG=['The requests tab now shows up to five messages and a long one reads on two rows',
  'Review is ready: the records tab keeps its frame and the second rows fold first in a low window',
  'Please check the tab row count and the press areas before the merge so nothing overlaps',
  'Short of rows the second rows of the oldest messages give way before any request row does'];
const SHORT=['ready','started','thanks','ok'];
const TEXTS={mixed:[SHORT[0],LONG[0],SHORT[1],LONG[1],LONG[2],SHORT[2],LONG[3],SHORT[3]],short:[...SHORT,...SHORT],none:[]};
const messages=c=>TEXTS[c.messages??'mixed'].map((text,i)=>({way:i%2?'→':'←',who:i%3?'[b2]':'[73]',harness:'codex',when:'09:0'+i,kind:'notice',text,body:text,
  delivery:i%2?['delivered','dim']:null}));
const model=c=>({styles,colors:256,tag:'[e9]',repo_side:[P('hearting')],repo:[P('hearting')],selected:[P('Opus high')],context_side:[P('52%')],
  session_title:'Requests room',now:'Comparing the requests tab',route_count:2,route_total:2,
  routes:[0,1].map(i=>({id:'rt-'+i,title:'Route '+i,shape:'one-shot-owner',kind:'working',state:'working',kind_word:'code',role:'owner',elapsed:'12m',
    intensity:'quick',paint:paint('claude','Opus'),workers_live:[],stages:[{name:'execute',mark:'●',current:true}]})),
  requests:requests(c.requests??4),messages:messages(c),
  status_doc:{word:'STATUS',has_doc:true,total:5,items:[]},backlog_doc:{word:'BACKLOG',has_doc:true,total:9,counts:{topics:3,items:9},
    items:[{key:'i:0',text:'one',kind:'task',state:'ready',date:'2026-11-30'}]},
  memory_items:[{text:'A memory long enough to take two rows in the records tab of the side panel',kind:'decision',scope:'project',tier:'durable',age:'1h'}],
  ...(c.usage===false?{quota:[P('5h 12%'),P(' │ '),P('7d 52%')]}:{usage:['claude','codex','opencode'].map(harness=>({harness,parts:[P('7d 52%')]}))})});
const briefOf=c=>()=>(c.questions??0)?{count:c.questions,answerable:true,label:'QUESTIONS',
  waits:Array.from({length:c.questions},(_,i)=>({word:'answer wait',answerable:true,open:'S4:'+i,line:[P('Which order '+i+'?')]}))}:null;
const out=JSON.parse(require('fs').readFileSync(0,'utf8')).map(c=>{
  const args={width:c.width??36,height:c.height??45,side:c.side??true,fill:true,harness:'claude',model:model(c),state:'working',frame:1,brief:briefOf(c),
    background:'dark',configuration:{theme:'terminal',rule_motion:'off'},folded:c.folded??false,tab:c.tab??'requests'};
  if(c.settings)args.settings={index:0,value:pv.defaults};
  const v=pv.render(args),rows=v.rows.map(r=>r.map(p=>p.text).join(''));
  return c.lean?{rows}:{rows,hits:v.hits,json:JSON.stringify({rows:v.rows,hits:v.hits})};
});
process.stdout.write(JSON.stringify(out));
"""

TABS = ("work", "requests", "records")
TAB_ROW = re.compile(r"작업( \d+)? │ 요청")
# The panel before this change, the same data, heights 18 to 30: `(request rows in the box, messages)` for each height. (12-02, the merge with
# the frame's three rows without a word: v4.90.2 with 084448b. Where the work tab's middle takes those rows the requests tab has them too, and
# there, as from v4.90.2 on, its box takes its two-row form before MESSAGES stand at three: at four heights in each column 084448b alone had
# (4, 3), (4, 3), (8, 1), (8, 2) where this has (8, 1), (8, 2), (8, 3), (8, 3).)
BEFORE = {(0, 36): [(4, 1), (4, 1), (4, 1), (4, 1), (4, 1), (4, 2), (8, 1), (8, 2), (8, 3), (8, 3), (8, 3), (8, 3), (8, 3)],
          (0, 60): [(4, 1), (4, 1), (4, 1), (4, 1), (4, 2), (8, 1), (8, 2), (8, 3), (8, 3), (8, 3), (8, 3), (8, 3), (8, 3)],
          (1, 36): [(4, 1), (4, 1), (4, 1), (4, 1), (4, 1), (4, 1), (4, 1), (4, 1), (4, 2), (8, 1), (8, 2), (8, 3), (8, 3)],
          (1, 60): [(4, 1), (4, 1), (4, 1), (4, 1), (4, 1), (4, 1), (4, 1), (4, 2), (8, 1), (8, 2), (8, 3), (8, 3), (8, 3)]}
NEWEST = ["ok", "Short of rows", "thanks", "Please check", "Review is ready"]     # the newest first


def render(*cases):
    done = subprocess.run(["node", "-e", SCRIPT, str(RENDERER)], input=json.dumps(list(cases)),
                          check=True, capture_output=True, text=True, timeout=600)
    return json.loads(done.stdout)


def find(rows, test):
    return next((i for i, row in enumerate(rows) if (test.search(row) if hasattr(test, "search") else test in row)), -1)


def messages(rows):
    """The messages a requests tab shows, in order: `[first row, second row or None]` each."""
    at = find(rows, re.compile(r"^│ MESSAGES"))
    out = []
    for row in rows[at + 1:] if at >= 0 else []:
        if re.match(r"^│  [←→] ", row):
            out.append([row, None])
        elif re.match(r"^│ {4}\S", row) and out and out[-1][1] is None:
            out[-1][1] = row
        else:
            break
    return out


def box_rows(rows):
    top = find(rows, re.compile(r"╭─ \d+ REQUESTS"))
    return next(i for i in range(top, len(rows)) if "╰" in rows[i]) - top - 1


def frame(rows):
    """The frame's rows: the head to QUESTIONS' end (to the tab row without a question) and the foot from USAGE down, with its first row.
    (12-02: the rule under the tab row, `━` under the shown tab, stands in every tab; read as its place, `session_shell_panel_tab_row_mix_1202`.)"""
    at = find(rows, TAB_ROW)
    rows = [row.replace("━", "─") if at >= 0 and i == at + 1 else row for i, row in enumerate(rows)]
    q = find(rows, "QUESTIONS")
    end = next((i for i in range(q, len(rows)) if "╰" in rows[i]), q) if q >= 0 and "╭" in rows[q] else q
    if end < 0:
        end = find(rows, TAB_ROW)
    foot = next(i for i in range(end + 1, len(rows)) if rows[i].strip("│ ").startswith(("USAGE", "claude", "codex", "opencode")) or "⚙" in rows[i])
    return rows[:end + 1], foot, rows[foot:]


class RequestsRoom(unittest.TestCase):
    def test_1_a_tall_requests_tab_shows_five_messages_and_a_long_one_on_two_rows(self):
        for width, view in zip((36, 60), render(*({"width": width, "height": 45} for width in (36, 60)))):
            rows = view["rows"]
            shown = messages(rows)
            self.assertEqual(len(shown), 5, "\n".join(rows))
            self.assertRegex(rows[find(rows, re.compile(r"^│ MESSAGES"))], r"^│ MESSAGES \+3 +› │$")
            for word, (first, second) in zip(NEWEST, reversed(shown)):
                self.assertIn(word, first, "\n".join(rows))
                self.assertRegex(first, r" 09:0\d │$")       # the time stays at the first row's end
            # the long ones (Review is ready, Please check, Short of rows) take a second row, two cells further in, `…` where it goes on;
            # the short ones one row
            self.assertEqual([second is not None for _first, second in shown], [True, True, False, True, False], "\n".join(rows))
            for _first, second in shown:
                if second:
                    self.assertTrue(second.startswith("│    ") and not second.startswith("│     "), second)
            if width == 36:
                self.assertTrue(shown[0][1].rstrip(" │").endswith("…"), "\n".join(rows))
            self.assertEqual(box_rows(rows), 8)

    def test_2_a_low_window_gives_way_in_order_and_never_shows_less_than_before(self):
        cases = [{"width": width, "height": height, "questions": q} for q in (0, 1) for width in (36, 60) for height in range(18, 31)]
        for case, view in zip(cases, render(*cases)):
            rows, label = view["rows"], case
            self.assertEqual(len(rows), case["height"], label)
            shown = messages(rows)
            usage = frame(rows)[1]
            self.assertTrue(0 < find(rows, re.compile(r"^│ MESSAGES")) < usage, (label, rows))
            self.assertTrue(all(i < usage for i, r in enumerate(rows) if re.match(r"^│ ( [←→]|   )\S", r)), (label, rows))
            # the order: a second row stands only with five messages shown, and on the newest ones (the oldest's went first)
            seconds = [second is not None for _first, second in shown]
            if any(seconds):
                self.assertEqual(len(shown), 5, (label, rows))
                longs = [k for k, (first, _s) in enumerate(shown) if not re.search(r"\] (ok|thanks) ", first)]
                kept = [k for k in longs if seconds[k]]
                self.assertEqual(kept, longs[len(longs) - len(kept):], (label, rows))
            # never fewer request rows or messages than before at the same height
            box, count = BEFORE[(case["questions"], case["width"])][case["height"] - 18]
            self.assertGreaterEqual(box_rows(rows), box, (label, rows))
            self.assertGreaterEqual(len(shown), count, (label, rows))

    def test_2b_a_taller_window_never_shows_fewer_messages_beside_the_same_requests(self):
        # 12-02 (the merge with v4.90.2's frame rows that give way where the work tab's middle stands larger): a row higher the frame may keep
        # them again; the fourth and fifth messages and the second rows then stand as they would there, so only the box taking its two-row
        # form (more request rows) folds messages in a taller window.
        groups = [(q, width) for q in (0, 1) for width in (36, 50, 60)]
        cases = [{"width": width, "height": height, "questions": q, "lean": True} for q, width in groups for height in range(18, 46)]
        views = render(*cases)
        for i in range(len(cases) - 1):
            if cases[i + 1]["height"] < cases[i]["height"]:
                continue
            now, taller = views[i]["rows"], views[i + 1]["rows"]
            if box_rows(taller) == box_rows(now):
                rows = lambda shown: sum(1 + (second is not None) for _first, second in shown)
                self.assertGreaterEqual(len(messages(taller)), len(messages(now)), (cases[i], now, taller))
                self.assertGreaterEqual(rows(messages(taller)), rows(messages(now)), (cases[i], now, taller))

    def test_3_the_frame_stands_alike_in_every_tab_with_messages_on_two_rows(self):
        inputs = ({}, {"questions": 1}, {"questions": 3}, {"questions": 1, "usage": False})
        cases = [{"tab": tab, "width": width, "height": height, "lean": True, **given}
                 for given in inputs for width in (36, 50, 69) for height in range(14, 61) for tab in TABS]
        views = render(*cases)
        for i in range(0, len(cases), 3):
            frames = [frame(view["rows"]) for view in views[i:i + 3]]
            for tab, other in zip(TABS[1:], frames[1:]):
                self.assertEqual(frames[0], other, {**cases[i], "tab": tab})

    def test_4_a_press_on_a_second_row_opens_the_messages_popup(self):
        for view in render(*({"width": width, "height": 45} for width in (36, 60))):
            rows = view["rows"]
            at = find(rows, re.compile(r"^│ MESSAGES"))
            seconds = 0
            for i in range(at + 1, at + 1 + sum(1 + (s is not None) for _f, s in messages(rows))):
                seconds += bool(re.match(r"^│ {4}\S", rows[i]))
                hits = [(h["left"], h["right"], h["action"]) for h in view["hits"] if h["row"] == i]
                self.assertEqual(hits, [(2, len(rows[i]) - 3, "popup:MESSAGES")], (i, rows[i]))
            self.assertEqual(seconds, 3)

    def test_5_the_other_forms_keep_their_messages(self):
        # the bottom layout: three messages, each its head and its text's first row, as before
        bottom, = render({"side": False, "width": 100, "height": 40})
        at = find(bottom["rows"], "│ messages +5 ─")
        self.assertGreaterEqual(at, 0, bottom["rows"])
        self.assertEqual([r.strip("│").rstrip() for r in bottom["rows"][at + 1:at + 7]], [
            " → [b2] codex · 09:05 · notice · delivered", "   thanks",
            " ← [73] codex · 09:06 · notice", "   Short of rows the second rows of the oldest messages give way before any request row does",
            " → [b2] codex · 09:07 · notice · delivered", "   ok"])
        # the folded strip, the settings screen and the work and records tabs: the same bytes with long messages, short ones, or none
        forms = [{"folded": True, "height": 50}, {"side": False, "folded": True, "width": 100}, {"settings": True, "height": 40}]
        forms += [{"tab": tab, "width": width, "height": height} for tab in ("work", "records") for width in (36, 60) for height in (18, 30, 45)]
        cases = [dict(form, messages=data) for form in forms for data in ("mixed", "short")]
        cases += [dict(form, messages="none") for form in forms[3:]]
        views = render(*cases)
        pairs = len(forms) * 2

        def alike(a, b, case):
            if a["json"] == b["json"]:
                return
            # 12-02 (the work tab's boxes): the frame's three rows without a word (the tab row's rule among them) go where any tab's middle
            # stands larger, and the messages are the requests tab's: a tab may then stand with those rows given, its frame's words the same
            # and its middle showing no less
            self.assertIn("tab", case)
            words = lambda rows: [row for row in rows if row.strip("│ ") and set(row.strip("│ ")) - {"─", "━"}]
            (head, foot, rest), (head2, foot2, rest2) = frame(a["rows"]), frame(b["rows"])
            self.assertEqual(words(head + rest), words(head2 + rest2), case)
            more, less = (a, b) if len(head + rest) < len(head2 + rest2) else (b, a)
            middle = lambda rows: words(rows[len(frame(rows)[0]):frame(rows)[1]])
            self.assertGreaterEqual(len(middle(more["rows"])), len(middle(less["rows"])), case)

        for i in range(0, pairs, 2):
            alike(views[i], views[i + 1], cases[i])
        for k, view in enumerate(views[pairs:]):
            alike(view, views[(3 + k) * 2], cases[pairs + k])


if __name__ == "__main__":
    unittest.main()
