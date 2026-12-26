"""What to buy again."""
from datetime import timedelta

from depot.inventory import stock as shelves
from depot.settings import defaults

SAFETY_DAYS = 5
DEFAULT_LEAD_DAYS = 7


def short(stock, floor):
    return sorted(sku for sku, row in stock.items() if row["on_hand"] < floor)


def daily_use(stock, sku, today, days=28):
    """Average units picked per day over the last few weeks."""
    since = today - timedelta(days=days)
    return shelves.turnover(stock, sku, since) / days


def reorder_point(use_per_day, lead_days=DEFAULT_LEAD_DAYS, safety_days=SAFETY_DAYS):
    """The level at which a new order must go out to arrive before the shelf is empty."""
    return use_per_day * (lead_days + safety_days)


def round_up(quantity, multiple):
    """Suppliers ship in full cartons."""
    if multiple <= 1:
        return int(quantity)
    return int(-(-quantity // multiple)) * multiple


def quantity_to_order(stock, sku, use_per_day, lead_days=DEFAULT_LEAD_DAYS, cover_days=30):
    """Enough to cover the lead time and a month beyond it, less what is already free."""
    target = use_per_day * (lead_days + cover_days)
    missing = target - shelves.available(stock, sku)
    if missing <= 0:
        return 0
    return round_up(missing, defaults.STOCK["reorder_multiple"])


def suggestions(stock, today, suppliers):
    """One line per item that has reached its reorder point, the most urgent first."""
    found = []
    for sku in stock:
        use = daily_use(stock, sku, today)
        supplier = suppliers.get(sku, {})
        lead = supplier.get("lead_days", DEFAULT_LEAD_DAYS)
        free = shelves.available(stock, sku)
        if use <= 0 or free > reorder_point(use, lead):
            continue
        found.append({
            "sku": sku,
            "supplier": supplier.get("name", "미지정"),
            "quantity": quantity_to_order(stock, sku, use, lead),
            "days_left": round(free / use, 1),
        })
    found.sort(key=lambda item: (item["days_left"], item["sku"]))
    return found


def by_supplier(lines):
    """Suggestions gathered into one purchase order per supplier."""
    orders = {}
    for line in lines:
        orders.setdefault(line["supplier"], []).append((line["sku"], line["quantity"]))
    return orders


def purchase_order(number, supplier, lines, day):
    text = [f"발주서 {number} — {supplier} ({day:%Y-%m-%d})"]
    for index, (sku, quantity) in enumerate(lines, start=1):
        text.append(f"{index:>2}. {sku:<16}{quantity:>8,}")
    text.append(f"총 {sum(quantity for _, quantity in lines):,}개")
    return "\n".join(text)


def arrivals(open_orders, today, suppliers):
    """When the orders already placed should land, soonest first."""
    rows = []
    for order in open_orders:
        lead = suppliers.get(order["sku"], {}).get("lead_days", DEFAULT_LEAD_DAYS)
        due = order["placed"] + timedelta(days=lead)
        rows.append((max(0, (due - today).days), order["sku"], order["quantity"]))
    return sorted(rows)


def overdue_orders(open_orders, today, suppliers):
    """Orders that should have arrived and have not."""
    found = []
    for order in open_orders:
        lead = suppliers.get(order["sku"], {}).get("lead_days", DEFAULT_LEAD_DAYS)
        if today - order["placed"] > timedelta(days=lead):
            found.append(order)
    return found


def dead_stock(stock, today, days=180):
    """Items nobody has taken for half a year, though some are still on the shelf."""
    since = today - timedelta(days=days)
    return sorted(
        sku for sku, row in stock.items()
        if row["on_hand"] > 0 and shelves.turnover(stock, sku, since) == 0
    )


def budget(lines, unit_cost):
    """What the suggestions would cost, and which items have no price yet."""
    total, unpriced = 0, []
    for line in lines:
        cost = unit_cost.get(line["sku"])
        if cost is None:
            unpriced.append(line["sku"])
            continue
        total += cost * line["quantity"]
    return total, unpriced


def cover_days(stock, sku, use_per_day):
    """How long the free stock lasts at the present rate, or None for an item nobody takes."""
    if use_per_day <= 0:
        return None
    return round(shelves.available(stock, sku) / use_per_day, 1)


def abc_classes(value_by_sku):
    """A, B and C items: the few that make most of the value are watched most closely."""
    whole = sum(value_by_sku.values())
    if whole <= 0:
        return {}
    classes, running = {}, 0
    for sku, value in sorted(value_by_sku.items(), key=lambda item: (-item[1], item[0])):
        running += value
        share = running / whole
        classes[sku] = "A" if share <= 0.8 else ("B" if share <= 0.95 else "C")
    return classes
