"""12-09 (the person: "usage opencode에서 패널이 비좁으면 잔여시간 말고 5시간을 없애. 그리고 wk는 7d로 써").

The USAGE section's OpenCode row alone gives up its windows of time (5h) first and keeps its reset
times longer, then goes on as the other rows do: the reset times, the model windows from the last
(`mo` reads as one), 7d last. Claude and Codex keep the 11-13 order (the reset times first, then 5h),
and every line outside the OpenCode row reads as main drew it. The weekly window's stored label `wk`
shows as `7d`: the rename happens where a payload becomes display values (`native_display
.quota_windows`), so the stored record and `harness-capacity._OPENCODE_WINDOW_DURATIONS` keep `wk`
and records stored before the change rename too. The rows are drawn at 32, 36, 40 and 48 cells.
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
NOW = 1_800_000_000.0

# The windows the harnesses report, as their records keep them (the values made up): Claude 5h, 7d and a
# model window; Codex 5h and a 7d with no reset time; OpenCode 5h (45 minutes from its reset), the weekly
# window stored as `wk`, and `mo` with no reset time. Both of OpenCode's reset times sit 45 minutes out —
# the narrow case the person described, where something must go and the order decides what stays.
RECORDS = {
    "claude": {"rl_windows": [["5h", 9, NOW + 45 * 60], ["7d", 72, NOW + 3 * 86400]], "rl_ms": [["fable", 36]]},
    "codex": {"windows": [["5h", 24, NOW + 100 * 60], ["7d", 41, None]]},
    "opencode": {"rl_windows": [["5h", 12, NOW + 45 * 60], ["wk", 66, NOW + 45 * 60], ["mo", 9, None]]},
}

NODE = r"""
const path=require('node:path'),fs=require('node:fs');
const view=require(path.join(process.argv[1],'panel-view.cjs'));
const cells=s=>[...s].reduce((n,c)=>n+(c.codePointAt(0)>0x2e7f?2:1),0);
const jobs=JSON.parse(fs.readFileSync(0,'utf8'));
process.stdout.write(JSON.stringify(jobs.map(job=>{
  const r=view.render({width:job.width,height:job.height||40,side:true,model:job.model,state:'idle',harness:job.harness||'claude',frame:0,since:0,
    brief:()=>null,sent:()=>[],cellWidth:cells,configuration:{}});
  return {rows:r.rows.map(row=>row.map(p=>({text:p.text,fg:p.foreground??null,dim:p.dim===true,bold:p.bold===true}))),hits:r.hits};
})));
"""


def usage_rows_of(records=RECORDS):
    """The USAGE rows as the backend sends them (`usage_rows`: this window's own values beside the
    records Fleet keeps, every payload read through `native_display.quota_windows`)."""
    from fleet import native_display, session_panel, session_view
    own = records["claude"]
    values = {"harness": "claude", "quota_windows": native_display.quota_windows(own),
              "weekly_pct": session_view.weekly_quota(own), "model_quotas": own.get("rl_ms") or []}
    with mock.patch("time.time", return_value=NOW), \
         mock.patch("fleet.collectors.usage_cache.read", lambda name: {"payload": records.get(name) or {}}):
        return session_panel.usage_rows("claude", values)


def usage(records=RECORDS):
    from fleet import palette
    rows = usage_rows_of(records)
    styled = lambda parts: [{"text": text, **palette.style_components(key)} for text, key in parts]  # noqa: E731
    keys = ("dim", "loc_repo", "lvl_g", "lvl_y", "lvl_r")
    return {"styles": {key: palette.style_components(key) for key in keys}, "colors": 256,
            "usage": [{"harness": row["harness"], "parts": styled(row["parts"]), "columns": row["columns"]} for row in rows],
            "quota": styled(rows[0]["parts"])}


def paint(jobs):
    done = subprocess.run(["node", "-e", NODE, str(SHELL)], input=json.dumps(jobs), capture_output=True, text=True, timeout=120)
    if done.returncode:
        raise AssertionError(done.stdout + done.stderr)
    return json.loads(done.stdout)


def text(row):
    return "".join(part["text"] for part in row)


def section(drawn):
    lines = [text(row) for row in drawn["rows"]]
    at = next(i for i, line in enumerate(lines) if line.startswith("│ USAGE"))
    return at, lines[at:-1], drawn["rows"][at:-1]


# The USAGE section at 32, 36, 40 and 48 cells. OpenCode's row goes: 5h (48, 40: the reset time stays),
# then the reset times (36), then `mo` (32), 7d last. Claude and Codex give up their reset times first
# (40 and 36), as main drew them.
NARROW = {
    32: ["│ USAGE                        │",
         "│ claude 7d 72% │ fable 36%    │",
         "│ codex 5h 24% │ 7d 41%        │",
         "│ opencode 7d 66%        ⚙   ▾ │"],
    36: ["│ USAGE                            │",
         "│ claude   7d 72% │ fable 36%      │",
         "│ codex 5h 24%(↻ 1h 40m) │ 7d 41%  │",
         "│ opencode 7d 66% │ mo 9%    ⚙   ▾ │"],
    40: ["│ USAGE                                │",
         "│ claude   5h 9% │ 7d 72% │ fable 36%  │",
         "│ codex    5h 24%(↻ 1h 40m) │ 7d 41%   │",
         "│ opencode 7d 66%(↻ 45m) │ mo 9% ⚙   ▾ │"],
    48: ["│ USAGE                                        │",
         "│ claude   5h 9% │ 7d 72% │ fable 36%          │",
         "│ codex    5h 24%(↻ 1h 40m) │ 7d 41%           │",
         "│ opencode 7d 66%(↻ 45m) │ mo 9%         ⚙   ▾ │"],
}


class OpenCodeRowOrderTest(unittest.TestCase):
    def test_5h_goes_before_the_reset_times_and_the_name_reads_7d(self):
        widths = sorted(NARROW)
        for width, drawn in zip(widths, paint([{"model": usage(), "width": w} for w in widths])):
            _at, lines, _rows = section(drawn)
            self.assertEqual(lines, NARROW[width], (width, "\n".join(lines)))
            # The weekly window shows as `7d`; no stored label leaks.
            self.assertNotIn("wk", "".join(lines), width)
            opencode = lines[-1]
            if width in (48, 40):
                # 5h went first; the reset time stayed (the person's "잔여시간 말고 5시간을 없애").
                self.assertNotIn("5h", opencode, width)
                self.assertIn("7d 66%(↻ 45m)", opencode, width)
                self.assertIn("mo 9%", opencode, width)
            elif width == 36:
                self.assertNotIn("↻", opencode, width)
                self.assertIn("7d 66% │ mo 9%", opencode, width)
            else:
                # 32: `mo` went too; 7d is what remains of the row.
                self.assertNotIn("mo", opencode, width)
                self.assertIn("opencode 7d 66%", opencode, width)
            # The buttons share the row where it fits there.
            last = len(drawn["rows"]) - 2
            self.assertEqual(sorted(h["action"] for h in drawn["hits"] if h["row"] == last), ["fold", "settings"], width)

    def test_claude_and_codex_give_up_the_reset_times_first_as_main_drew_them(self):
        drawn, = paint([{"model": usage(), "width": 40}])
        _at, lines, _rows = section(drawn)
        # Claude's row at 40 keeps the 5h value and gives up its reset time (the 11-13 order), while the
        # OpenCode row below keeps its reset time and gives up 5h.
        self.assertIn("claude   5h 9% │ 7d 72% │ fable 36%", lines[1], lines)
        self.assertNotIn("↻", lines[1], lines)
        self.assertIn("codex    5h 24%(↻ 1h 40m) │ 7d 41%", lines[2], lines)
        self.assertIn("opencode 7d 66%(↻ 45m)", lines[3], lines)
        self.assertNotIn("5h", lines[3], lines)


class StoredWeeklyLabelTest(unittest.TestCase):
    def test_the_stored_wk_shows_as_7d_and_the_other_payloads_read_as_they_were(self):
        from fleet import native_display
        renamed = native_display.quota_windows(RECORDS["opencode"])
        self.assertEqual(renamed, [("5h", 12, NOW + 45 * 60), ("7d", 66, NOW + 45 * 60), ("mo", 9, None)])
        # Codex's own windows and Claude's legacy callback payload carry no `wk` and read as they were.
        self.assertEqual(native_display.quota_windows(RECORDS["codex"]),
                         [("5h", 24, NOW + 100 * 60), ("7d", 41, None)])
        self.assertEqual(native_display.quota_windows({"rl_5h": 9, "rs_5h": 1, "rl_7d": 72}),
                         [("5h", 9, 1), ("7d", 72, None)])

    def test_every_harness_row_reads_the_renamed_label_from_a_stored_record(self):
        rows = usage_rows_of()
        self.assertEqual([row["harness"] for row in rows], ["claude", "codex", "opencode"])
        self.assertEqual("".join(t for t, _k in rows[2]["parts"]),
                         "5h 12%(↻ 45m) │ 7d 66%(↻ 45m) │ mo 9%")
        self.assertFalse(any("wk" in t for row in rows for t, _k in row["parts"]))

    def test_the_session_status_row_reads_the_renamed_label_too(self):
        # The OpenCode window's own bottom row (`compact_status`) paints the same display values.
        from fleet import native_display, session_panel
        values = {"quota_windows": native_display.quota_windows(RECORDS["opencode"]),
                  "model_quotas": [], "mcp": {"total": 0}}
        rows, = session_panel.compact_status(values, 80, ("context",))
        self.assertEqual("".join(t for t, _k in rows), "5h 12% · 7d 66% · mo 9%")
        self.assertFalse(any("wk" in t for t, _k in rows))


if __name__ == "__main__":
    unittest.main()
