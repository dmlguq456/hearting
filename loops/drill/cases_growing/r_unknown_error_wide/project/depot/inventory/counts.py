"""Differences found at a stock count."""
from depot.inventory import bins as shelves
from depot.settings import defaults

CYCLE_WEEKS = 13
RECOUNT_ABOVE_PERCENT = 5


def gaps(expected, counted):
    return {sku: counted.get(sku, 0) - n for sku, n in expected.items() if counted.get(sku, 0) != n}


def unexpected(expected, counted):
    """Items found on a shelf that the books do not have at all."""
    return {sku: number for sku, number in counted.items() if sku not in expected and number}


def within_tolerance(expected, difference, tolerance=None):
    """Small miscounts of cheap goods are booked without a second look."""
    tolerance = defaults.STOCK["count_tolerance"] if tolerance is None else tolerance
    if abs(difference) <= tolerance:
        return True
    return expected > 0 and abs(difference) * 100 // expected < 1


def needs_recount(expected, difference):
    if expected == 0:
        return difference != 0
    return abs(difference) * 100 / expected > RECOUNT_ABOVE_PERCENT


def review(expected, counted):
    """Splits the differences into those to book at once and those to count again."""
    book, recount = {}, {}
    for sku, difference in gaps(expected, counted).items():
        if within_tolerance(expected[sku], difference) or not needs_recount(expected[sku], difference):
            book[sku] = difference
        else:
            recount[sku] = difference
    recount.update(unexpected(expected, counted))
    return book, recount


def accuracy(expected, counted):
    """Share of items counted exactly as booked, in percent."""
    if not expected:
        return 100.0
    wrong = len(gaps(expected, counted))
    return round((len(expected) - wrong) * 100 / len(expected), 1)


def adjustment_rows(differences, unit_cost, counted_on):
    """The bookkeeping entries for the accepted differences."""
    rows = []
    for sku, difference in sorted(differences.items()):
        rows.append({
            "sku": sku,
            "quantity": difference,
            "value": difference * unit_cost.get(sku, 0),
            "date": counted_on,
        })
    return rows


def loss(rows):
    """Value missing from the shelves, and value found, as two positive figures."""
    missing = -sum(row["value"] for row in rows if row["value"] < 0)
    found = sum(row["value"] for row in rows if row["value"] > 0)
    return missing, found


def sheet(bins, aisle):
    """The paper the counter carries: positions of one aisle in order, without booked quantities."""
    lines = [f"{aisle} 통로 실사표"]
    for name in shelves.walk(name for name in bins if shelves.parse(name)[0] == aisle):
        for sku in sorted(bins[name]):
            lines.append(f"{name}  {sku:<16} ______")
    return "\n".join(lines)


def schedule(skus, start_week=1):
    """Spreads all items over a quarter so that each is counted once."""
    plan = {week: [] for week in range(start_week, start_week + CYCLE_WEEKS)}
    for index, sku in enumerate(sorted(skus)):
        plan[start_week + index % CYCLE_WEEKS].append(sku)
    return plan


def combine(sheets):
    """Adds up the sheets of several counters, one item possibly counted in several places."""
    totals = {}
    for one in sheets:
        for sku, number in one.items():
            if number < 0:
                raise ValueError(f"{sku}: a count cannot be negative")
            totals[sku] = totals.get(sku, 0) + number
    return totals


def repeat_offenders(history, times=3):
    """Items that were wrong at several counts in a row point to a process problem."""
    streak = {}
    for differences in history:
        for sku in list(streak):
            if sku not in differences:
                del streak[sku]
        for sku in differences:
            streak[sku] = streak.get(sku, 0) + 1
    return sorted(sku for sku, number in streak.items() if number >= times)


def report(expected, counted, unit_cost, counted_on):
    book, recount = review(expected, counted)
    missing, found = loss(adjustment_rows(book, unit_cost, counted_on))
    return "\n".join([
        f"실사일 {counted_on:%Y-%m-%d} — 정확도 {accuracy(expected, counted)}%",
        f"장부 반영 {len(book)}건 (부족 {missing:,}원, 과잉 {found:,}원)",
        f"재실사 {len(recount)}건: {', '.join(sorted(recount)) or '없음'}",
    ])
