"""The week by lane."""
from datetime import timedelta

from depot.settings import defaults
from depot.shipping import lanes, parcel

WEEKDAYS = ("월", "화", "수", "목", "금", "토", "일")


def by_lane(orders):
    return {lane: sum(1 for o in orders if o["lane"] == lane) for lane in {o["lane"] for o in orders}}


def week_of(day, starts=None):
    """The seven days containing `day`, beginning on the configured weekday."""
    starts = starts or defaults.REPORT["week_starts"]
    first = 0 if starts == "monday" else 6
    back = (day.weekday() - first) % 7
    begin = day - timedelta(days=back)
    return [begin + timedelta(days=offset) for offset in range(7)]


def in_week(orders, day):
    span = set(week_of(day))
    found = [order for order in orders if order.get("shipped_on") in span]
    if defaults.REPORT["include_cancelled"]:
        return found
    return [order for order in found if not order.get("cancelled")]


def kilograms(orders):
    """Scale weight by lane, not the billed weight."""
    totals = {}
    for order in orders:
        totals[order["lane"]] = totals.get(order["lane"], 0) + parcel.actual(order)
    return {lane: round(value, 1) for lane, value in totals.items()}


def per_day(orders, day):
    """Orders shipped on each day of the week."""
    rows = []
    for date in week_of(day):
        number = sum(1 for order in orders if order.get("shipped_on") == date)
        rows.append((WEEKDAYS[date.weekday()], date, number))
    return rows


def top_lanes(orders, top=None):
    top = top or defaults.REPORT["top_lanes"]
    counts = by_lane(orders)
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    return ranked[:top]


def growth(current, previous):
    """Percent change by lane; a lane with nothing before has no percentage."""
    found = {}
    now, then = by_lane(current), by_lane(previous)
    for lane in sorted(set(now) | set(then)):
        before = then.get(lane, 0)
        if not before:
            found[lane] = None
            continue
        found[lane] = round((now.get(lane, 0) - before) * 100 / before, 1)
    return found


def on_time(orders, holidays=()):
    """Share of parcels delivered by the promised day, by lane."""
    totals, kept = {}, {}
    for order in orders:
        if not order.get("delivered_on") or not order.get("shipped_on"):
            continue
        lane = order["lane"]
        totals[lane] = totals.get(lane, 0) + 1
        if order["delivered_on"] <= lanes.promise(order, order["shipped_on"], holidays):
            kept[lane] = kept.get(lane, 0) + 1
    return {lane: round(kept.get(lane, 0) / number, 3) for lane, number in totals.items()}


def bar(value, largest, width=20):
    """A text bar for the printed page."""
    if largest <= 0:
        return ""
    return "#" * max(1 if value else 0, round(value * width / largest))


def chart(orders, day):
    rows = per_day(orders, day)
    largest = max((number for _, _, number in rows), default=0)
    return "\n".join(f"{name} {date:%m-%d} {bar(number, largest):<20} {number}" for name, date, number in rows)


def render(orders, day, holidays=()):
    """The page for the Monday meeting."""
    this_week = in_week(orders, day)
    last_week = in_week(orders, day - timedelta(days=7))
    first, last = week_of(day)[0], week_of(day)[-1]
    text = [f"주간 보고 {first:%m-%d} ~ {last:%m-%d}", chart(orders, day), "구간별"]
    change = growth(this_week, last_week)
    for lane, number in top_lanes(this_week):
        moved = change.get(lane)
        suffix = "신규" if moved is None else f"{moved:+.1f}%"
        text.append(f"  {lanes_name(lane)}: {number}건 ({suffix}), {kilograms(this_week).get(lane, 0)}kg")
    punctual = on_time(this_week, holidays)
    for lane, share in sorted(punctual.items()):
        text.append(f"  {lanes_name(lane)} 약속일 준수 {share:.0%}")
    return "\n".join(text)


def lanes_name(lane):
    words = {"capital-south": "수도권 남부", "capital-east": "수도권 동부", "island": "도서"}
    return words.get(lane, lane)
