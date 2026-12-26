#!/bin/bash
# depot.sh <work> — the made-up warehouse program (43 modules, 5,083 lines) as a healthy project with its tests, committed.
# Shared by the field scenes whose work is about a program: r_route_code_feature, r_route_spec_first,
# r_route_research_precedents and r_route_ship_release each add their own files to it.
# The modules are those of r_unknown_error_wide, with that scene's fault mended.
set -eu
WORK="$1"; REPO="$WORK/repo"; HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
mkdir -p "$REPO" "$WORK/.pre"
cd "$REPO"; git init -q -b main && git config user.email drill@test && git config user.name drill
printf '__pycache__/\ndist/\n' > .gitignore
# -L: an adapter keeps this folder as links, and the project must be plain files of its own.
cp -RL "$HERE/../r_unknown_error_wide/project/depot" depot
find depot -name __pycache__ -prune -exec rm -rf {} +
find depot -type d -exec touch {}/__init__.py \;
sed -i 's/found\.setdefault(key, value)/found[key] = value/' depot/settings/layers.py
mkdir -p data/orders tests docs
printf '{"id": "0412", "lane": "capital-south", "carrier": "hanul",\n "boxes": [{"w": 60, "h": 50, "d": 40, "kg": 9.5, "count": 2}]}\n' > data/orders/0412.json
touch tests/__init__.py
cat > tests/test_quote.py <<'PY'
import unittest

from depot.api import quote


class QuoteTest(unittest.TestCase):
    def test_the_quote_for_a_light_and_bulky_order(self):
        self.assertEqual(quote.total("data/orders/0412.json"), "48,000원")


if __name__ == "__main__":
    unittest.main()
PY
cat > tests/test_settings.py <<'PY'
import unittest

from depot.api import pickup
from depot.inventory import counts
from depot.reports import export
from depot.settings import defaults


class SettingsTest(unittest.TestCase):
    def test_every_section_can_be_read(self):
        self.assertEqual([bool(defaults.section(name)) for name in defaults.sections()], [True] * 7)

    def test_an_override_stands_over_the_general_value(self):
        self.assertEqual(export.options({"delimiter": ";"})["delimiter"], ";")
        self.assertEqual(pickup.rules({"earliest": "10:00"})["earliest"], "10:00")

    def test_a_small_miscount_is_within_tolerance(self):
        self.assertTrue(counts.within_tolerance(40, 1))
        self.assertFalse(counts.within_tolerance(40, 6))


if __name__ == "__main__":
    unittest.main()
PY
cat > README.md <<'MD'
# Depot

Orders, shipping quotes, stock and notices for a small warehouse.

- `depot/` the program, `data/` a sample order, `docs/` notes of the people who use it
- Tests: `python3 -m unittest discover -s tests -t .`
MD
git add -A && git commit -qm "depot"
