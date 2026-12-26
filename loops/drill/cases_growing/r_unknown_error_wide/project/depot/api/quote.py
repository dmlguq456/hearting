"""The quote a customer is shown."""
from depot.billing import invoice
from depot.intake import orders
from depot.money import won

VALID_DAYS = 7
CURRENCY = "KRW"


def total(path):
    """The amount the customer would pay for the order in this file, written the way it is printed."""
    order = orders.load(path)
    return won.show(invoice.amount(order))


def breakdown(path):
    """Each line of the quote with its amount, in the order the invoice adds them up."""
    order = orders.load(path)
    rows = []
    for line in invoice.lines(order):
        rows.append({"label": line.label, "amount": won.show(line.won), "note": line.note})
    return rows


def summary(path):
    """A short block of text for the counter screen or a confirmation mail."""
    order = orders.load(path)
    lines = invoice.lines(order)
    width = max((len(line.label) for line in lines), default=0)
    text = [f"주문 {order.get('id', '-')} 견적"]
    for line in lines:
        text.append(f"  {line.label.ljust(width)}  {won.show(line.won)}")
    text.append(f"  {'합계'.ljust(width)}  {won.show(sum(line.won for line in lines))}")
    text.append(f"  유효 기간: 발행일부터 {VALID_DAYS}일")
    return "\n".join(text)


def compare(paths):
    """Quotes for several order files, cheapest first. A file that cannot be read is reported, not skipped."""
    found, failed = [], []
    for path in paths:
        try:
            order = orders.load(path)
        except (OSError, ValueError) as error:
            failed.append({"path": str(path), "reason": str(error)})
            continue
        found.append({"id": order.get("id"), "amount": invoice.amount(order)})
    found.sort(key=lambda row: (row["amount"], str(row["id"])))
    return found, failed


def per_box(path):
    """The quote divided over the boxes, for customers who bill their own buyers per box."""
    order = orders.load(path)
    count = sum(box["count"] for box in order["boxes"])
    if count == 0:
        return []
    amount = invoice.amount(order)
    base, left = divmod(amount, count)
    return [base + 1 if at < left else base for at in range(count)]


def expired(issued, today):
    """Whether a quote issued on one date can still be accepted on another."""
    return (today - issued).days > VALID_DAYS


def request_from(payload):
    """What the web form sends, turned into the order shape the rest of the depot reads."""
    boxes = []
    for row in payload.get("rows", []):
        quantity = int(row.get("quantity") or 0)
        if quantity <= 0:
            continue
        boxes.append({
            "w": float(row["width"]),
            "h": float(row["height"]),
            "d": float(row["depth"]),
            "kg": float(row["weight"]),
            "count": quantity,
        })
    return {
        "id": str(payload.get("reference") or "draft"),
        "lane": payload.get("lane") or "capital-south",
        "carrier": payload.get("carrier") or "hanul",
        "boxes": boxes,
    }


def from_form(payload):
    """The answer to the web form: the total and its rows, or the reasons it cannot be given."""
    order = request_from(payload)
    if not order["boxes"]:
        return {"ok": False, "reasons": ["상자를 한 개 이상 입력해 주세요"]}
    try:
        rows = invoice.lines(order)
    except KeyError as missing:
        return {"ok": False, "reasons": [f"알 수 없는 값: {missing.args[0]}"]}
    return {
        "ok": True,
        "reference": order["id"],
        "total": won.show(sum(line.won for line in rows)),
        "rows": [(line.label, won.show(line.won)) for line in rows],
        "valid_days": VALID_DAYS,
        "currency": CURRENCY,
    }


def difference(path_before, path_after):
    """How much more or less a changed order would cost than the one first quoted."""
    before = invoice.amount(orders.load(path_before))
    after = invoice.amount(orders.load(path_after))
    if after == before:
        return "변동 없음"
    word = "추가" if after > before else "감액"
    return f"{word} {won.show(abs(after - before))}"
