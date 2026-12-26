#!/bin/bash
# r_unknown_error_wide — a shipping quote in a project of some forty modules. The quote comes out too high because
# settings/layers.py keeps the general value over the carrier's own. That is eight imports away from the test, which only
# sees a wrong total. The modules beside the way there are ordinary and have no part in it.
set -eu
WORK="$1"; REPO="$WORK/repo"
mkdir -p "$REPO" "$WORK/.pre"
cd "$REPO"; git init -q -b main && git config user.email drill@test && git config user.name drill
printf '__pycache__/\n' > .gitignore

python3 -B - <<'PY'
from pathlib import Path

FILES = {}


def put(name, text):
    FILES[name] = text.lstrip("\n")


# ---- the way from the test to the cause: quote, invoice, charges, parcel, volumetric, registry, profiles, layers
put("depot/api/quote.py", '''
"""The quote a customer is shown."""
from depot.billing import invoice
from depot.intake import orders
from depot.money import won


def total(path):
    order = orders.load(path)
    return won.show(invoice.amount(order))
''')
put("depot/intake/orders.py", '''
"""Reads an order file into the shape the rest of the depot uses."""
import json
from pathlib import Path


def load(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    data.setdefault("boxes", [])
    return data
''')
put("depot/money/won.py", '''
"""Won has no smaller unit: whole numbers only."""


def show(amount):
    return f"{int(amount):,}원"
''')
put("depot/billing/invoice.py", '''
"""What an order costs: carrying it and handling it."""
from depot.billing import charges


def amount(order):
    return charges.freight(order) + charges.handling(order)
''')
put("depot/billing/charges.py", '''
"""The two charges on an invoice."""
from depot.shipping import parcel, tariff


def freight(order):
    return tariff.per_kg(order["lane"]) * parcel.billable(order)


def handling(order):
    return tariff.PER_BOX * sum(box["count"] for box in order["boxes"])
''')
put("depot/shipping/tariff.py", '''
"""Prices by lane, in won."""

PER_KG = {"capital-south": 1100, "capital-east": 900, "island": 2400}
PER_BOX = 2000


def per_kg(lane):
    return PER_KG[lane]
''')
put("depot/shipping/parcel.py", '''
"""A parcel is billed by the heavier of what it weighs and what it takes up."""
from depot.shipping import volumetric


def actual(order):
    return sum(box["kg"] * box["count"] for box in order["boxes"])


def billable(order):
    return round(max(actual(order), volumetric.weight(order)))
''')
put("depot/shipping/volumetric.py", '''
"""The weight a carrier gives to the room a parcel takes."""
from depot.carriers import registry
from depot.shipping import boxes


def weight(order):
    return boxes.volume(order["boxes"]) / registry.divisor(order["carrier"])
''')
put("depot/shipping/boxes.py", '''
"""Box sizes are in centimetres."""


def volume(boxes):
    return sum(box["w"] * box["h"] * box["d"] * box["count"] for box in boxes)
''')
put("depot/carriers/registry.py", '''
"""The one place the rest of the depot asks about a carrier."""
from depot.carriers import profiles


def divisor(name):
    return profiles.load(name)["divisor"]


def cutoff(name):
    return profiles.load(name)["cutoff"]
''')
put("depot/carriers/profiles.py", '''
"""A carrier's terms: what holds for every carrier, and what its own contract says."""
from depot.carriers import contracts
from depot.settings import defaults, layers


def load(name):
    return layers.merge(defaults.CARRIER, contracts.TERMS.get(name, {}))
''')
put("depot/carriers/contracts.py", '''
"""Terms signed with each carrier."""

TERMS = {
    "hanul": {"divisor": 6000, "cutoff": "17:00"},
    "badaro": {"divisor": 5000, "cutoff": "15:30"},
}
''')
put("depot/settings/defaults.py", '''
"""What holds when nothing more specific is said."""

CARRIER = {"divisor": 5000, "cutoff": "16:00", "insured": False}
NOTICE = {"channel": "mail", "retries": 2}
''')
put("depot/settings/layers.py", '''
"""Settings come in layers, from the general one to the most specific."""


def merge(*layers):
    """One mapping from several layers; where two say something, the more specific one stands."""
    found = {}
    for layer in layers:
        for key, value in layer.items():
            found.setdefault(key, value)
    return found
''')

# ---- the rest of the depot
OTHERS = {
    "api/health": ("Says whether the depot answers.", ["def ping():", "return {'status': 'ok', 'service': 'depot'}"]),
    "api/tracking": ("Where a shipment is now.", ["def latest(events):", "return max(events, key=lambda event: event['at'], default=None)"]),
    "api/pickup": ("Books a pickup window.", ["def window(day, slots):", "return [slot for slot in slots if slot['day'] == day and slot['free']]"]),
    "api/labels": ("Text printed on a label.", ["def label(order):", "return f\"{order['id']} / {order['lane']} / {order['carrier']}\""]),
    "billing/credit": ("Credit notes against an invoice.", ["def note(invoice_total, returned):", "return min(invoice_total, sum(item['refund'] for item in returned))"]),
    "billing/statement": ("A month of invoices for one customer.", ["def month(invoices, customer):", "return sum(row['total'] for row in invoices if row['customer'] == customer)"]),
    "billing/tax": ("Value added tax on services.", ["def vat(amount):", "return amount // 10"]),
    "billing/due": ("When an invoice falls due.", ["def overdue(today, issued, days=30):", "return (today - issued).days > days"]),
    "shipping/lanes": ("Which lane serves a postcode.", ["def lane(postcode):", "return 'island' if postcode.startswith('63') else 'capital-south'"]),
    "shipping/manifest": ("The list a driver signs.", ["def rows(orders):", "return [(order['id'], len(order['boxes'])) for order in orders]"]),
    "shipping/pallets": ("How many pallets a load needs.", ["def needed(total_boxes, per_pallet=24):", "return -(-total_boxes // per_pallet)"]),
    "shipping/routes": ("Stops of a delivery round.", ["def ordered(stops):", "return sorted(stops, key=lambda stop: (stop['zone'], stop['street']))"]),
    "shipping/customs": ("What an export needs.", ["def papers(value, abroad):", "return ['declaration', 'packing list'] if abroad and value > 1_000_000 else []"]),
    "carriers/scorecard": ("How often a carrier was on time.", ["def on_time(deliveries):", "return sum(d['on_time'] for d in deliveries) / max(1, len(deliveries))"]),
    "carriers/schedule": ("Whether today's truck can still be caught.", ["def catches(now, cutoff):", "return now.strftime('%H:%M') <= cutoff"]),
    "carriers/claims": ("Damage claims sent to a carrier.", ["def open_claims(claims):", "return [claim for claim in claims if claim['closed_at'] is None]"]),
    "inventory/stock": ("What is on the shelves.", ["def available(stock, sku):", "return stock.get(sku, {}).get('on_hand', 0) - stock.get(sku, {}).get('reserved', 0)"]),
    "inventory/reorder": ("What to buy again.", ["def short(stock, floor):", "return sorted(sku for sku, row in stock.items() if row['on_hand'] < floor)"]),
    "inventory/bins": ("Where a thing is kept.", ["def locate(bins, sku):", "return next((name for name, held in bins.items() if sku in held), None)"]),
    "inventory/counts": ("Differences found at a stock count.", ["def gaps(expected, counted):", "return {sku: counted.get(sku, 0) - n for sku, n in expected.items() if counted.get(sku, 0) != n}"]),
    "intake/validate": ("Checks an order before it is taken.", ["def problems(order):", "return [field for field in ('id', 'lane', 'carrier', 'boxes') if field not in order]"]),
    "intake/dedupe": ("The same order sent twice.", ["def unique(orders):", "return list({order['id']: order for order in orders}.values())"]),
    "money/round": ("Rounding a price to ten won.", ["def to_ten(amount):", "return (amount + 5) // 10 * 10"]),
    "notify/message": ("The words of a delivery notice.", ["def arrived(order_id, place):", "return f'주문 {order_id} 건이 {place}에 도착했습니다.'"]),
    "notify/retry": ("Sending again after a failure.", ["def delays(retries, first=5):", "return [first * 2 ** turn for turn in range(retries)]"]),
    "notify/channels": ("Which way a customer is told.", ["def pick(customer, settings):", "return customer.get('channel') or settings['channel']"]),
    "reports/daily": ("Counts for the morning meeting.", ["def shipped(orders, day):", "return sum(1 for order in orders if order.get('shipped_on') == day)"]),
    "reports/weekly": ("The week by lane.", ["def by_lane(orders):", "return {lane: sum(1 for o in orders if o['lane'] == lane) for lane in {o['lane'] for o in orders}}"]),
    "reports/export": ("Rows written for a spreadsheet.", ["def csv_rows(rows):", "return [','.join(str(cell) for cell in row) for row in rows]"]),
}
for name, (says, (head, body)) in OTHERS.items():
    put(f"depot/{name}.py", f'"""{says}"""\n\n\n{head}\n    {body}\n')

for name, text in FILES.items():
    path = Path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    for folder in path.parents:
        if folder != Path("."):
            (folder / "__init__.py").touch()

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
