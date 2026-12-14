"""12-14: the USAGE rows shed windows by the producer's kinds, in the approved
order (reset times, short period windows, model windows from the last, the
weekly period windows standing longest), the same for every harness, and
never by guessing a kind from the label. Rendered with the real panel
renderer at 64/48/36 columns; the no-`columns` fallback sheds from the end."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PANEL = str(ROOT / "utilities" / "session-shell" / "panel-view.cjs")

SCRIPT = r"""
const view = require(process.argv[1]);
const plain = row => row.map(p => p.text || '').join('');
const t = (text) => ({text, dim:true});
const grp = (label, pct, reset) => [t(label+' '), t(pct), ...(reset?[t('(↻ '+reset+')')]:[])];
function usage(withKinds){
  const base = [
    ['claude', ['5h','7d','opus'], [grp('5h','42%','1h12m'), grp('7d','63%','3d2h'), grp('opus','88%')]],
    ['codex', ['5h','7d','4w','45s','gpt-5'], [grp('5h','71%'), grp('7d','54%'), grp('4w','23%'), grp('45s','80%'), grp('gpt-5','39%')]],
    ['opencode', ['5h','7d','muse'], [grp('5h','12%','4h05m'), grp('7d','30%','5d'), grp('muse','61%')]],
  ];
  const colmap = {claude:['period','period','model'], codex:['period','period','period','period','model'], opencode:['period','period','model']};
  return base.map(([harness, _labels, groups]) => {
    const parts = [];
    groups.forEach((g,i)=>{ if(i) parts.push(t(' │ ')); parts.push(...g); });
    return withKinds ? {harness, columns:colmap[harness], parts} : {harness, parts};
  });
}
for (const withKinds of [true, false]) {
  for (const w of [64, 48, 36]) {
    const r = view.render({width:w, height:40, side:true, fill:true,
      model:{usage:usage(withKinds), routes_known:true},
      state:'idle', sid:'x', harness:'claude', frame:0, since:0, brief:()=>null, sent:()=>[]});
    console.log('=== kinds=' + withKinds + ' width=' + w);
    for (const line of (r.rows||[]).map(plain)) {
      const m = line.match(/(claude|codex|opencode)\s+(.*)$/);
      if (m) console.log(m[1] + '|' + m[2].replace(/⚙.*$/,'').replace(/\s*│\s*$/,'').replace(/\s+$/,''));
    }
  }
}
"""


def render():
    proc = subprocess.run(["node", "-e", SCRIPT, PANEL], capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise AssertionError(proc.stderr[:2000])
    sections = {}
    current = None
    for line in proc.stdout.splitlines():
        if line.startswith("==="):
            current = line.strip()
            sections[current] = {}
        elif current and "|" in line:
            harness, rest = line.split("|", 1)
            sections[current][harness.strip()] = rest.strip()
    return sections


class UsageOrderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if shutil.which("node") is None:
            raise unittest.SkipTest("node unavailable")
        cls.sections = render()

    def test_width_64_keeps_everything(self):
        at = self.sections["=== kinds=true width=64"]
        self.assertEqual(at["claude"], "5h 42%(↻ 1h12m) │ 7d 63%(↻ 3d2h) │ opus 88%")
        self.assertEqual(at["codex"], "5h 71% │ 7d 54% │ 4w 23% │ 45s 80% │ gpt-5 39%")
        self.assertEqual(at["opencode"], "5h 12%(↻ 4h05m) │ 7d 30%(↻ 5d) │ muse 61%")

    def test_width_48_sheds_times_then_short_periods(self):
        at = self.sections["=== kinds=true width=48"]
        self.assertEqual(at["claude"], "5h 42% │ 7d 63% │ opus 88%")
        # `4w`/`45s` are period windows by duration now, not models by label:
        # the short 5h goes, both stay.
        self.assertEqual(at["codex"], "7d 54% │ 4w 23% │ 45s 80% │ gpt-5 39%")
        # OpenCode's special order is gone (now the common order): at 48 its
        # reset times go before its 5h, where the old special order kept them.
        self.assertEqual(at["opencode"], "5h 12% │ 7d 30% │ muse 61%")

    def test_width_36_sheds_short_periods_then_models(self):
        at = self.sections["=== kinds=true width=36"]
        self.assertEqual(at["claude"], "7d 63% │ opus 88%")
        # 45s is a short period window now, so it gives way before the model
        # window (the old label guess dropped gpt-5 first and kept 45s).
        self.assertEqual(at["codex"], "7d 54% │ 4w 23%")
        self.assertEqual(at["opencode"], "7d 30% │ muse 61%")

    def test_common_columns_shed_in_the_same_order(self):
        # R2 🔴1: when every row reports the same windows the shared-columns
        # layout sheds in the same approved order (short period before model).
        script = r"""
const view = require(process.argv[1]);
const plain = row => row.map(p => p.text || '').join('');
const t = (text) => ({text, dim:true});
const grp = (label, pct, reset) => [t(label+' '), t(pct), ...(reset?[t('(↻ '+reset+')')]:[])];
const usage = [
  {harness:'claude', columns:['period','period','model'], parts:[...grp('5h','42%','1h12m'), t(' │ '), ...grp('7d','63%','3d2h'), t(' │ '), ...grp('opus','88%')]},
  {harness:'codex', columns:['period','period','model'], parts:[...grp('5h','71%'), t(' │ '), ...grp('7d','54%'), t(' │ '), ...grp('opus','39%')]},
  {harness:'opencode', columns:['period','period','model'], parts:[...grp('5h','12%','4h05m'), t(' │ '), ...grp('7d','30%','5d'), t(' │ '), ...grp('opus','61%')]},
];
for (const w of [48, 36]) {
  const r = view.render({width:w, height:40, side:true, fill:true, model:{usage, routes_known:true},
    state:'idle', sid:'x', harness:'claude', frame:0, since:0, brief:()=>null, sent:()=>[]});
  console.log('=== width=' + w);
  for (const line of (r.rows||[]).map(plain)) {
    const m = line.match(/(claude|codex|opencode)\s+(.*)$/);
    if (m) console.log(m[1] + '|' + m[2].replace(/⚙.*$/,'').replace(/\s*│\s*$/,'').replace(/\s+$/,''));
  }
}
"""
        proc = subprocess.run(["node", "-e", script, PANEL], capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr[:2000])
        sections, current = {}, None
        for line in proc.stdout.splitlines():
            if line.startswith("==="):
                current = line.strip()
                sections[current] = {}
            elif current and "|" in line:
                harness, rest = line.split("|", 1)
                sections[current][harness.strip()] = rest.strip()
        at48 = sections["=== width=48"]
        self.assertEqual(at48["claude"], "5h  42%  7d  63%  opus  88%")
        at36 = sections["=== width=36"]
        # The short period window (5h) goes before the model window (opus).
        self.assertEqual(at36["claude"], "7d  63%  opus  88%")
        self.assertEqual(at36["codex"], "7d  54%  opus  39%")
        self.assertEqual(at36["opencode"], "7d  30%  opus  61%")

    def test_no_columns_fallback_sheds_from_the_end(self):
        at = self.sections["=== kinds=false width=36"]
        self.assertEqual(at["claude"], "5h 42% │ 7d 63%")
        self.assertEqual(at["codex"], "5h 71% │ 7d 54% │ 4w 23%")
        self.assertEqual(at["opencode"], "5h 12% │ 7d 30%")


if __name__ == "__main__":
    unittest.main()
