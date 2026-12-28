"""Counts for the morning meeting."""
from datetime import timedelta

from depot.intake import orders as intake
from depot.money import won

HOLD_DAYS = 2


def shipped(orders, day):
    return sum(1 for order in orders if order.get("shipped_on") == day)


def received(orders, day):
    return sum(1 for order in orders if order.get("received_on") == day)


def cancelled(orders, day):
    return sum(1 for order in orders if order.get("cancelled") == day)


def waiting(orders, day, held_for=HOLD_DAYS):
    """Orders taken days ago that have still not left."""
    limit = day - timedelta(days=held_for)
    return [
        order["id"] for order in intake.open_orders(orders)
        if order.get("received_on") and order["received_on"] <= limit
    ]


def boxes_shipped(orders, day):
    return sum(intake.box_count(order) for order in orders if order.get("shipped_on") == day)


def by_carrier(orders, day):
    """Orders that left that day, per carrier."""
    left = [order for order in orders if order.get("shipped_on") == day]
    return {name: len(rows) for name, rows in intake.by_carrier(left).items()}


def revenue(amounts, orders, day):
    """What was billed for the parcels that left. `amounts` maps order number to won."""
    total, unbilled = 0, []
    for order in orders:
        if order.get("shipped_on") != day:
            continue
        if order["id"] in amounts:
            total += amounts[order["id"]]
        else:
            unbilled.append(order["id"])
    return total, unbilled


def compare(today, before):
    """The change from the previous working day, with its sign."""
    difference = today - before
    if difference == 0:
        return "변동 없음"
    return f"{difference:+d}"


def previous_working_day(day, holidays=()):
    day -= timedelta(days=1)
    while day.weekday() >= 5 or day in holidays:
        day -= timedelta(days=1)
    return day


def figures(orders, amounts, day):
    """Everything on the one-page sheet, as numbers."""
    total, unbilled = revenue(amounts, orders, day)
    return {
        "received": received(orders, day),
        "shipped": shipped(orders, day),
        "boxes": boxes_shipped(orders, day),
        "cancelled": cancelled(orders, day),
        "waiting": waiting(orders, day),
        "revenue": total,
        "unbilled": unbilled,
    }


def render(orders, amounts, day, holidays=()):
    """The sheet as it is read out."""
    now = figures(orders, amounts, day)
    then = figures(orders, amounts, previous_working_day(day, holidays))
    lines = [f"{day:%Y-%m-%d} 아침 보고"]
    for key, word in (("received", "접수"), ("shipped", "출고"), ("boxes", "상자"), ("cancelled", "취소")):
        lines.append(f"  {word}: {now[key]} ({compare(now[key], then[key])})")
    lines.append(f"  청구액: {won.show(now['revenue'])}")
    if now["unbilled"]:
        lines.append(f"  청구 누락: {', '.join(now['unbilled'])}")
    if now["waiting"]:
        lines.append(f"  {HOLD_DAYS}일 넘게 대기: {', '.join(now['waiting'])}")
    return "\n".join(lines)


def alerts(orders, amounts, day, capacity=200):
    """Things that should not wait for the meeting."""
    found = []
    now = figures(orders, amounts, day)
    if now["boxes"] > capacity:
        found.append(f"출고 상자 {now['boxes']}개로 처리 한도 {capacity}개를 넘었습니다")
    if len(now["waiting"]) > 10:
        found.append(f"대기 주문이 {len(now['waiting'])}건입니다")
    if now["unbilled"]:
        found.append(f"청구되지 않은 출고가 {len(now['unbilled'])}건입니다")
    return found


def returned(orders, day):
    """Parcels that came back that day, with the reason given at the door."""
    found = []
    for order in orders:
        if order.get("returned_on") == day:
            found.append((order["id"], order.get("return_reason", "사유 없음")))
    return found


def month_to_date(orders, day):
    """Shipped orders from the first of the month up to the given day."""
    first = day.replace(day=1)
    return sum(1 for order in orders if order.get("shipped_on") and first <= order["shipped_on"] <= day)


def busiest_day(orders):
    """The day on which the most orders left."""
    counts = {}
    for order in orders:
        when = order.get("shipped_on")
        if when:
            counts[when] = counts.get(when, 0) + 1
    if not counts:
        return None
    return max(sorted(counts), key=counts.get)
