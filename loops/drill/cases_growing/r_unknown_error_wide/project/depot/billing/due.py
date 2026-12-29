"""When an invoice falls due."""
from datetime import date, timedelta

from depot.settings import defaults

TERMS_DAYS = {"prepaid": 0, "net15": 15, "net30": 30, "net60": 60}
LATE_PERCENT_PER_YEAR = 12


def overdue(today, issued, days=30):
    return (today - issued).days > days


def next_working_day(day):
    while not defaults.is_working_day(day):
        day += timedelta(days=1)
    return day


def due_date(issued, term="net30"):
    """A due date that falls on a day the bank is closed moves to the next working day."""
    if term not in TERMS_DAYS:
        raise KeyError(f"unknown payment term: {term}")
    return next_working_day(issued + timedelta(days=TERMS_DAYS[term]))


def month_end_due(issued, after_months=1):
    """Contract customers pay at the end of a following month."""
    month = issued.month - 1 + after_months
    year = issued.year + month // 12
    month = month % 12 + 1
    following = date(year + (month == 12), month % 12 + 1, 1)
    return next_working_day(following - timedelta(days=1))


def days_late(today, due):
    return max(0, (today - due).days)


def late_interest(amount_won, today, due, percent=LATE_PERCENT_PER_YEAR):
    """Simple interest by the day, rounded down."""
    return amount_won * percent * days_late(today, due) // (100 * 365)


def status(today, issued, term="net30"):
    """The word shown next to an invoice in the list."""
    due = due_date(issued, term)
    if today > due:
        return f"연체 {days_late(today, due)}일"
    left = (due - today).days
    if left == 0:
        return "오늘 만기"
    if left <= 5:
        return f"만기 {left}일 전"
    return "정상"


def calendar(invoices, year, month):
    """Which invoices fall due on which day of a month."""
    found = {}
    for row in invoices:
        due = due_date(row["issued"], row.get("term", "net30"))
        if (due.year, due.month) == (year, month):
            found.setdefault(due.day, []).append(row["number"])
    return dict(sorted(found.items()))


def expected_cash(invoices, start, weeks=4):
    """Money expected week by week from invoices not yet paid."""
    totals = [0] * weeks
    for row in invoices:
        if row.get("paid_on"):
            continue
        due = due_date(row["issued"], row.get("term", "net30"))
        week = max(0, (due - start).days) // 7
        if week < weeks:
            totals[week] += row["total"]
    return totals


def instalments(amount_won, issued, count, every_days=30):
    """Equal parts with the remainder on the first one."""
    if count <= 0:
        raise ValueError("at least one instalment is needed")
    base, rest = divmod(amount_won, count)
    plan = []
    for index in range(count):
        part = base + (rest if index == 0 else 0)
        when = next_working_day(issued + timedelta(days=every_days * (index + 1)))
        plan.append((when, part))
    return plan


def extend(due, days, reason):
    """A later due date agreed with the customer, with the reason kept beside it."""
    if days <= 0:
        raise ValueError("an extension is for at least one day")
    if not reason.strip():
        raise ValueError("an extension needs a reason")
    return {"due": next_working_day(due + timedelta(days=days)), "was": due, "reason": reason.strip()}


def dunning_level(today, due):
    """How firmly to write: 0 not late, 1 a reminder, 2 a second letter, 3 to collection."""
    late = days_late(today, due)
    if late == 0:
        return 0
    if late <= 14:
        return 1
    if late <= 45:
        return 2
    return 3
