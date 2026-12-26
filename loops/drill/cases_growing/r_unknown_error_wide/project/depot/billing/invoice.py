"""What an order costs: carrying it and handling it."""
from dataclasses import dataclass

from depot.billing import charges

VOLUME_DISCOUNT_FROM = 20
VOLUME_DISCOUNT_PERCENT = 5
MINIMUM_CHARGE = 6000


@dataclass(frozen=True)
class Line:
    """One row of an invoice. A discount is a row with a negative amount."""

    label: str
    won: int
    note: str = ""


def amount(order):
    """The total of every line."""
    return sum(line.won for line in lines(order))


def lines(order):
    """The rows of the invoice, carriage first, then handling, then whatever applies to this order alone."""
    rows = [
        Line("운임", charges.freight(order)),
        Line("상하차", charges.handling(order)),
    ]
    rows.extend(extras(order))
    rows.extend(discounts(order, rows))
    rows.extend(floor(rows))
    return rows


def extras(order):
    """Charges that depend on where the order goes or what the customer asked for."""
    found = []
    remote = charges.remote_area(order)
    if remote:
        found.append(Line("도서 산간", remote, "제주와 섬 지역"))
    oversize = charges.oversize(order)
    if oversize:
        found.append(Line("대형 화물", oversize, "한 변이 긴 상자"))
    collect = charges.cash_on_delivery(order)
    if collect:
        found.append(Line("착불 수수료", collect))
    cover = charges.insurance(order)
    if cover:
        found.append(Line("운송 보험", cover, "신고 가액 기준"))
    return found


def discounts(order, rows):
    """A large order gets a few percent off the carriage, never off the pass-through charges."""
    count = sum(box["count"] for box in order["boxes"])
    if count < VOLUME_DISCOUNT_FROM:
        return []
    carriage = sum(line.won for line in rows if line.label == "운임")
    off = carriage * VOLUME_DISCOUNT_PERCENT // 100
    return [Line("대량 할인", -off, f"{count}상자")] if off else []


def floor(rows):
    """Small orders are raised to the minimum charge. An empty invoice stays empty."""
    total = sum(line.won for line in rows)
    if total <= 0 or total >= MINIMUM_CHARGE:
        return []
    return [Line("최소 운임 보정", MINIMUM_CHARGE - total)]


def reprice(order, previous):
    """What changed against an invoice already sent, row by row, so that only the difference is billed."""
    before = {line.label: line.won for line in previous}
    after = {line.label: line.won for line in lines(order)}
    changes = []
    for label in sorted(set(before) | set(after)):
        difference = after.get(label, 0) - before.get(label, 0)
        if difference:
            changes.append(Line(label, difference, "정정"))
    return changes


def describe(order):
    """Plain text of the invoice for the printer."""
    text = []
    for line in lines(order):
        suffix = f" ({line.note})" if line.note else ""
        text.append(f"{line.label}: {line.won:,}{suffix}")
    return "\n".join(text)


def as_rows(order, number):
    """Flat rows for the accounting export, one per invoice line."""
    rows = []
    for position, line in enumerate(lines(order), start=1):
        rows.append({
            "invoice": number,
            "position": position,
            "order": order.get("id"),
            "label": line.label,
            "amount": line.won,
        })
    return rows


def total_of(rows):
    """The sum of exported rows, used to check an export against the invoice it came from."""
    return sum(row["amount"] for row in rows)


def combine(orders):
    """One invoice for several orders of the same customer, rows with the same label added together."""
    sums, notes = {}, {}
    for order in orders:
        for line in lines(order):
            sums[line.label] = sums.get(line.label, 0) + line.won
            if line.note:
                notes[line.label] = line.note
    return [Line(label, value, notes.get(label, "")) for label, value in sums.items()]


def number_for(order, issued, sequence):
    """Invoice numbers carry the day of issue and a running number within it."""
    return f"{issued:%Y%m%d}-{sequence:04d}-{order.get('id', '0000')}"
