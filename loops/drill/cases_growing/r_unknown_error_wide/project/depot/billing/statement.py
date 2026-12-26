"""A month of invoices for one customer."""
from depot.money import won

AGE_BANDS = ((30, "30일 이내"), (60, "31-60일"), (90, "61-90일"))
OLDEST_BAND = "90일 초과"


def month(invoices, customer):
    return sum(row["total"] for row in invoices if row["customer"] == customer)


def rows_for(invoices, customer, year, number):
    """One customer's invoices of one month, oldest first."""
    found = [
        row for row in invoices
        if row["customer"] == customer and row["issued"].year == year and row["issued"].month == number
    ]
    return sorted(found, key=lambda row: (row["issued"], row["number"]))


def paid(payments, invoice_number):
    """What has come in against one invoice, over however many transfers."""
    return sum(row["amount"] for row in payments if row["invoice"] == invoice_number)


def open_items(invoices, payments, customer):
    """Invoices with something left to pay, and how much."""
    found = []
    for row in invoices:
        if row["customer"] != customer:
            continue
        left = row["total"] - paid(payments, row["number"])
        if left > 0:
            found.append({**row, "left": left})
    return found


def overpaid(invoices, payments):
    """Invoices that received more than they asked for, so the difference can be returned."""
    found = {}
    for row in invoices:
        extra = paid(payments, row["number"]) - row["total"]
        if extra > 0:
            found[row["number"]] = extra
    return found


def band(age_days):
    for limit, label in AGE_BANDS:
        if age_days <= limit:
            return label
    return OLDEST_BAND


def aging(invoices, payments, customer, today):
    """What is owed, split by how long it has been owed."""
    totals = {label: 0 for _, label in AGE_BANDS}
    totals[OLDEST_BAND] = 0
    for row in open_items(invoices, payments, customer):
        totals[band((today - row["issued"]).days)] += row["left"]
    return totals


def opening_balance(invoices, payments, customer, first_day):
    """What was still owed when the month began."""
    before = [row for row in invoices if row["customer"] == customer and row["issued"] < first_day]
    billed = sum(row["total"] for row in before)
    numbers = {row["number"] for row in before}
    received = sum(
        row["amount"] for row in payments if row["invoice"] in numbers and row["received"] < first_day
    )
    return billed - received


def customers(invoices):
    return sorted({row["customer"] for row in invoices})


def ranking(invoices, year, number, top=5):
    """The customers who were billed the most in a month."""
    totals = []
    for name in customers(invoices):
        amount = month(rows_for(invoices, name, year, number), name)
        if amount:
            totals.append((amount, name))
    totals.sort(key=lambda item: (-item[0], item[1]))
    return [(name, amount) for amount, name in totals[:top]]


def render(invoices, payments, customer, year, number, today):
    """The statement as sent: the month's invoices, then what is still open."""
    text = [f"{customer} 거래 명세 ({year}년 {number}월)"]
    for row in rows_for(invoices, customer, year, number):
        text.append(f"{row['issued']:%m-%d}  {row['number']}  {won.show(row['total'])}")
    billed = month(rows_for(invoices, customer, year, number), customer)
    text.append(f"당월 청구: {won.show(billed)}")
    for label, amount in aging(invoices, payments, customer, today).items():
        if amount:
            text.append(f"  미수 {label}: {won.show(amount)}")
    return "\n".join(text)


def reminder(invoices, payments, customer, today, grace_days=30):
    """A polite note when something is older than the grace period, otherwise nothing."""
    late = [row for row in open_items(invoices, payments, customer) if (today - row["issued"]).days > grace_days]
    if not late:
        return ""
    amount = sum(row["left"] for row in late)
    oldest = min(row["issued"] for row in late)
    return (
        f"{customer} 님, {oldest:%Y-%m-%d} 발행분을 포함해 {len(late)}건, "
        f"{won.show(amount)}이 아직 확인되지 않았습니다."
    )


def settle(invoices, payments, customer, amount, received):
    """Spreads one transfer over the oldest open invoices first; what is left over is returned."""
    applied = []
    for row in sorted(open_items(invoices, payments, customer), key=lambda item: item["issued"]):
        if amount <= 0:
            break
        part = min(amount, row["left"])
        applied.append({"invoice": row["number"], "amount": part, "received": received})
        amount -= part
    return applied, amount


def export_rows(invoices, payments, customer):
    """The statement as rows for the spreadsheet export."""
    rows = []
    for row in open_items(invoices, payments, customer):
        rows.append({
            "customer": customer,
            "invoice": row["number"],
            "issued": row["issued"].isoformat(),
            "total": row["total"],
            "open": row["left"],
        })
    return rows
