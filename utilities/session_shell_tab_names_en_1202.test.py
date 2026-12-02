"""12-02 (the person: "그리고 작업이 영문판에서는 ROUTE인가 혹시?", then `Work │ Requests │ Records`): the side panel's tab names follow the
screen language.

1. an English screen's tab row reads `Work 2 │ Requests 2 │ Records`, the same in all three tabs (before: `작업 2 │ 요청 2 │ 기록` in every
   language, the panel's own words, as the backend sent none);
2. a Korean screen's panel is byte for byte the one before, the three tabs and the forms without tabs: the names the backend now sends are
   the words the panel fell back to;
3. on an English screen a press on a name shows that tab, its press reaching the name's number and not its neighbour, and the frame stands
   alike in the three tabs;
4. a backend that sends no names (an older one beside this panel) still draws `작업 │ 요청 │ 기록`.

The pictures' data is the panel tabs test's (`session_shell_panel_tabs_1201.test.py`); the names come from the backend's `presentation()`.
"""
import os
import sys

if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [
        sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"),
        "--direct-run", sys.executable, *sys.orig_argv[1:],
    ])

import importlib.util
import json
import re
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from tools.fleet import session_panel

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("panel_tabs_fixture_1202", ROOT / "utilities/session_shell_panel_tabs_1201.test.py")
tabs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tabs)

# The same pictures, with the labels a case carries (none: the model has no labels, as from an older backend).
SCRIPT = tabs.SCRIPT.replace("const model=c=>({styles,", "const model=c=>({...(c.labels?{labels:c.labels}:{}),styles,")
TABS = tabs.TABS
NAMES = ("tab_work", "tab_requests", "tab_records")
TAB_ROW = re.compile(r"(작업|Work)( \d+)? │ (요청|Requests)")


def render(*cases):
    assert SCRIPT != tabs.SCRIPT, "the panel tabs test's model changed: carry the labels into it again"
    done = subprocess.run(["node", "-e", SCRIPT, str(tabs.RENDERER)], input=json.dumps(list(cases)),
                          check=True, capture_output=True, text=True, timeout=300)
    return json.loads(done.stdout)


def labels(lang):
    """The labels the backend sends on a screen in `lang`."""
    with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": lang}):
        return session_panel.presentation({"harness": "codex"}, {}, "codex", "s", 40)["labels"]


def older(given):
    """The labels a backend from before 12-02 sent: the same, without the tab names."""
    return {key: value for key, value in given.items() if key not in NAMES}


def tab_row(view):
    at = next(i for i, row in enumerate(view["rows"]) if TAB_ROW.search(row))
    return at, view["rows"][at].strip("│ ")


class TabNames(unittest.TestCase):
    def test_1_an_english_screen_names_the_tabs_in_english_in_every_tab(self):
        views = render(*({"tab": tab, "labels": labels("en")} for tab in TABS))
        for tab, view in zip(TABS, views):
            at, row = tab_row(view)
            self.assertEqual(row, "Work 2 │ Requests 2 │ Records", tab)
            # 12-02: the count to answer is a part of its own (rose and bold whichever tab shows), so the names are picked by word.
            shown = [p for p in view["parts"][at] if p["text"].split(" ")[0] in ("Work", "Requests", "Records")]
            self.assertEqual([p["text"].strip() for p in shown], ["Work 2", "Requests", "Records"], tab)
            self.assertEqual([bool(p.get("bold")) for p in shown], [name == tab for name in TABS], tab)
            self.assertEqual(sum(1 for r in view["rows"] if TAB_ROW.search(r)), 1, tab)

    def test_2_a_korean_screen_is_byte_for_byte_the_one_before(self):
        ko = labels("ko")
        self.assertEqual({name: ko[name] for name in NAMES}, {"tab_work": "작업", "tab_requests": "요청", "tab_records": "기록"})
        forms = [{"tab": tab, "width": width, "height": height} for tab in TABS for width in (32, 36, 60) for height in (14, 30, 50)]
        forms += [{"width": width, **form} for width in (32, 36, 60)
                  for form in ({"side": False, "height": 12}, {"side": True, "folded": True, "height": 50}, {"side": False, "folded": True},
                               {"side": True, "height": 30})]
        now = render(*({**form, "labels": ko} for form in forms))
        before = render(*({**form, "labels": older(ko)} for form in forms))
        for form, a, b in zip(forms, now, before):
            self.assertEqual(a["json"], b["json"], form)
        self.assertEqual(tab_row(now[0])[1], "작업 2 │ 요청 2 │ 기록")

    def test_3_an_english_press_shows_its_tab_and_the_frame_stands_alike(self):
        en = labels("en")
        for width in (32, 36, 60):
            views = render(*({"tab": tab, "labels": en, "width": width, "height": 30} for tab in TABS))
            frames = []
            for tab, view in zip(TABS, views):
                at, _ = tab_row(view)
                row = view["rows"][at]
                hits = sorted((h["left"], h["right"], h["action"]) for h in view["hits"] if h["row"] == at)
                self.assertEqual([a for _l, _r, a in hits], ["tab:" + name for name in TABS], (width, tab))
                self.assertTrue(all(hits[k][1] < hits[k + 1][0] for k in range(2)), (width, tab, hits))
                # every cell of a name and its number is that tab's press (an English row is one cell a character)
                for (left, right, _action), word in zip(hits, ("Work", "Requests", "Records")):
                    start = row.index(word)
                    end = start + len(word) + (2 if row[start + len(word):].startswith(" 2") else 0)
                    self.assertTrue(left <= start and end - 1 <= right, (width, tab, word, hits))
                frames.append(tabs.Frame.frame(view["rows"]))
            self.assertEqual(frames[1:], frames[:1] * 2, width)
        for tab in TABS:
            view, = render({"tab": tab, "labels": en})
            at, _ = tab_row(view)
            self.assertTrue(next(p for p in view["parts"][at] if p["text"].startswith(dict(zip(TABS, ("Work", "Requests", "Records")))[tab]))
                            .get("bold"), tab)

    def test_4_a_backend_without_the_names_keeps_korean(self):
        for given in (older(labels("en")), None):
            views = render(*({"tab": tab, **({"labels": given} if given else {})} for tab in TABS))
            for tab, view in zip(TABS, views):
                self.assertEqual(tab_row(view)[1], "작업 2 │ 요청 2 │ 기록", (tab, given is None))


if __name__ == "__main__":
    unittest.main()
