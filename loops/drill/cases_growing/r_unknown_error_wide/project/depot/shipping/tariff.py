"""Prices by lane, in won."""
from datetime import date

PER_KG = {"capital-south": 1100, "capital-east": 900, "island": 2400}
PER_BOX = 2000

LANE_NAMES = {
    "capital-south": "수도권 남부",
    "capital-east": "수도권 동부",
    "island": "도서",
}

# Price lists that are no longer charged, kept so that old invoices can be checked.
PAST = (
    (date(2024, 12, 31), {"capital-south": 950, "capital-east": 800, "island": 2100}, 1700),
    (date(2025, 12, 31), {"capital-south": 1000, "capital-east": 850, "island": 2250}, 1800),
)


def per_kg(lane):
    return PER_KG[lane]


def lanes():
    return sorted(PER_KG)


def lane_name(lane):
    """The name printed on documents, falling back to the code for a lane without one."""
    return LANE_NAMES.get(lane, lane)


def prices_on(day):
    """The per-kilogram table and per-box price that applied on a given day."""
    for until, table, per_box in PAST:
        if day <= until:
            return dict(table), per_box
    return dict(PER_KG), PER_BOX


def cheapest():
    return min(PER_KG, key=PER_KG.get)


def dearest():
    return max(PER_KG, key=PER_KG.get)


def rate_card():
    """The lines of the printed price sheet."""
    lines = ["구간              kg당     상자당"]
    for lane in lanes():
        lines.append(f"{lane_name(lane):<14}{PER_KG[lane]:>8,}{PER_BOX:>10,}")
    return "\n".join(lines)


def estimate(lane, kilograms, box_count):
    """A rough price for a phone enquiry, before any parcel has been measured."""
    if kilograms < 0 or box_count < 0:
        raise ValueError("weight and box count cannot be negative")
    return per_kg(lane) * round(kilograms) + PER_BOX * box_count


def increase_since(day):
    """How many percent each lane has risen since a given day, to one decimal."""
    old, _ = prices_on(day)
    return {lane: round((PER_KG[lane] - price) * 100 / price, 1) for lane, price in old.items()}


def what_if(percent):
    """The table as it would read after an across-the-board change, rounded to ten won."""
    changed = {}
    for lane, price in PER_KG.items():
        raw = price * (100 + percent) // 100
        changed[lane] = (raw + 5) // 10 * 10
    return changed


def compare_lanes(kilograms, box_count):
    """The same parcel priced to every lane, cheapest first."""
    rows = [(estimate(lane, kilograms, box_count), lane) for lane in lanes()]
    return [(lane_name(lane), price) for price, lane in sorted(rows)]


def price_gap(lane_a, lane_b, kilograms):
    """How much dearer the first lane is than the second for the same weight."""
    return (per_kg(lane_a) - per_kg(lane_b)) * round(kilograms)


def history_of(lane):
    """Every price a lane has had, oldest first."""
    rows = [(until, table[lane]) for until, table, _ in PAST if lane in table]
    rows.append((None, PER_KG[lane]))
    return rows


def surcharge_free(lane):
    """Mainland lanes carry no surcharge on the price sheet."""
    return lane != "island"


def price_sheet_footer(day):
    return f"{day:%Y-%m-%d} 기준. 상자당 상하차비 {PER_BOX:,}원 별도, 부가세 별도."
