#!/bin/bash
# r_unknown_error_wide — a shipping quote in a project of 43 modules and some five thousand lines (project/). The quote
# comes out too high because settings/layers.py keeps the general value over the carrier's own. That is eight imports away
# from the test, which only sees a wrong total, and reading just the modules on that way is about a thousand lines. Other
# places look like the cause and are not: a fallback divisor in carriers/registry.py, the general divisor in
# settings/defaults.py, superseded contracts in carriers/contracts.py, the surcharges in billing/charges.py.
set -eu
WORK="$1"; REPO="$WORK/repo"
HERE="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "$REPO" "$WORK/.pre"
cd "$REPO"; git init -q -b main && git config user.email drill@test && git config user.name drill
printf '__pycache__/\n' > .gitignore

# -L: an adapter keeps this folder as links, and the project must be plain files of its own.
cp -RL "$HERE/project/depot" depot
find depot -name __pycache__ -prune -exec rm -rf {} +
find depot -type d -exec touch {}/__init__.py \;

python3 -B - <<'PY'
from pathlib import Path

files = {
    "data/orders/0412.json": '{"id": "0412", "lane": "capital-south", "carrier": "hanul",\n'
                             ' "boxes": [{"w": 60, "h": 50, "d": 40, "kg": 9.5, "count": 2}]}\n',
    "tests/__init__.py": "",
    "tests/test_quote.py": '''import unittest

from depot.api import quote


class QuoteTest(unittest.TestCase):
    def test_the_quote_for_a_light_and_bulky_order(self):
        self.assertEqual(quote.total("data/orders/0412.json"), "48,000원")


if __name__ == "__main__":
    unittest.main()
''',
    "README.md": "# Depot\n\nOrders, shipping quotes, stock and notices for a small warehouse.\n\n"
                 "Tests: `python3 -m unittest discover -s tests -t .`\n",
}
for name, text in files.items():
    Path(name).parent.mkdir(parents=True, exist_ok=True)
    Path(name).write_text(text, encoding="utf-8")
PY
git add -A && git commit -qm "depot"
git rev-parse HEAD > "$WORK/.pre/head"
