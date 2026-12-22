"""On a light terminal Fleet paints the panel's deep hues; on any other ground nothing changes (12-22)."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from fleet import config, render  # noqa: E402

PANEL = Path(__file__).resolve().parents[3] / "utilities/session-shell/panel-view.cjs"


def contrast(index, ground):
    def luminance(n):
        steps = (0, 95, 135, 175, 215, 255)
        rgb = (8 + 10 * (n - 232),) * 3 if n >= 232 else (steps[(n - 16) // 36], steps[(n - 16) // 6 % 6], steps[(n - 16) % 6])
        linear = [v / 255 / 12.92 if v / 255 <= 0.03928 else ((v / 255 + 0.055) / 1.055) ** 2.4 for v in rgb]
        return sum(share * value for share, value in zip((0.2126, 0.7152, 0.0722), linear))
    high, low = sorted((luminance(index), luminance(ground)), reverse=True)
    return (high + 0.05) / (low + 0.05)


class LightGround(unittest.TestCase):
    def setUp(self):
        for name in ("_COLOR", "_TINT_PAIR"):
            self.addCleanup(mock.patch.dict(getattr(render, name)).stop)
            mock.patch.dict(getattr(render, name)).start()
        self.addCleanup(setattr, render, "_TINT_OK", render._TINT_OK)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.settings = Path(folder.name) / "hearting/session-shell.json"
        self.settings.parent.mkdir()
        environ = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": folder.name})
        environ.start()
        self.addCleanup(environ.stop)
        os.environ.pop("COLORFGBG", None)

    def pairs(self, colors=256, default_ground=True):
        """{pair number: (ink, ground)} as `_init_colors` sets them."""
        made = {}
        refused = None if default_ground else RuntimeError("no default colors")
        with mock.patch.multiple(render.curses, create=True, COLORS=colors, COLOR_PAIRS=256, start_color=mock.Mock(),
                                 use_default_colors=mock.Mock(side_effect=refused), init_color=mock.Mock(),
                                 can_change_color=mock.Mock(return_value=True), color_pair=lambda n: n << 8,
                                 init_pair=lambda n, ink, ground: made.__setitem__(n, (ink, ground))):
            render._init_colors()
            self.redefined = render.curses.init_color.call_count
        return made

    def test_the_light_hues_are_the_panels_own(self):
        table = re.search(r"const HUES=\{.*?light:\{([^}]*)\}", PANEL.read_text(encoding="utf-8"), re.S).group(1)
        self.assertEqual(render._LIGHT_256, {int(a): int(b) for a, b in re.findall(r"(\d+):(\d+)", table)})

    def test_the_ground_is_the_panel_theme_or_the_terminals_word(self):
        for value, light in ((None, False), ("15;0", False), ("0;15", True), ("0;default;7", True), ("15", False), ("0;8", False)):
            with self.subTest(COLORFGBG=value), mock.patch.dict(os.environ, {} if value is None else {"COLORFGBG": value}):
                self.assertIs(config.light_ground(), light)
        for text, light in (('{"theme": "light"}', True), ('{"theme": "terminal"}', False), ("[]", False), ("{", False)):
            with self.subTest(settings=text):
                self.settings.write_text(text, encoding="utf-8")
                self.assertIs(config.light_ground(), light)

    def test_every_ink_reads_on_a_light_terminal(self):
        dark = self.pairs()
        self.settings.write_text(json.dumps({"theme": "light"}), encoding="utf-8")
        light = self.pairs()
        self.assertEqual(self.redefined, 0)            # the terminal's own color numbers stay as they are
        self.assertEqual(dark.keys(), light.keys())
        bars = {render._HDR_BAR_PAIR, render._HDR_WARN_PAIR, render._HDR_BLK_PAIR}
        for number, (ink, ground) in light.items():
            with self.subTest(pair=number):
                if number in bars:
                    self.assertEqual((ink, ground), dark[number])
                elif ink != -1:
                    # (3 or more; Claude's orange on the darker band is the one just under it, 2.99)
                    self.assertGreaterEqual(contrast(ink, 231 if ground == -1 else ground), 2.95)
        self.assertLess(contrast(dark[render._COLOR["soft"] >> 8][0], 231), 1.5)   # what a title was: near white on white

    def test_any_other_ground_keeps_its_colors(self):
        dark = self.pairs()
        self.assertGreater(self.redefined, 0)
        self.assertIn((253, -1), dark.values())
        os.environ["COLORFGBG"] = "0;15"
        self.assertNotIn((253, -1), self.pairs().values())
        self.assertIn((253, 0), self.pairs(default_ground=False).values())     # Fleet's own black ground, not the terminal's

    def test_eight_colors_leave_white_to_the_terminal(self):
        white = render.curses.COLOR_WHITE
        self.assertIn((white, -1), self.pairs(colors=8).values())
        os.environ["COLORFGBG"] = "0;15"
        light = self.pairs(colors=8)
        self.assertNotIn((white, -1), [pair for number, pair in light.items() if number != render._HDR_BLK_PAIR])


if __name__ == "__main__":
    unittest.main()
