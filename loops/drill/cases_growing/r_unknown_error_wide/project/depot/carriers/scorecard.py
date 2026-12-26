"""How often a carrier was on time."""
from depot.carriers import contracts, registry

GOOD_ON_TIME = 0.97
POOR_ON_TIME = 0.90
DAMAGE_LIMIT = 0.01


def on_time(deliveries):
    return sum(d["on_time"] for d in deliveries) / max(1, len(deliveries))


def damaged(deliveries):
    """Share of deliveries reported damaged."""
    return sum(1 for d in deliveries if d.get("damaged")) / max(1, len(deliveries))


def by_carrier(deliveries):
    groups = {}
    for delivery in deliveries:
        groups.setdefault(registry.canonical(delivery["carrier"]), []).append(delivery)
    return groups


def grade(deliveries):
    """A letter for the quarterly review: A keeps the contract, C is up for renegotiation."""
    if not deliveries:
        return "-"
    punctual = on_time(deliveries)
    broken = damaged(deliveries)
    if punctual >= GOOD_ON_TIME and broken <= DAMAGE_LIMIT:
        return "A"
    if punctual >= POOR_ON_TIME and broken <= DAMAGE_LIMIT * 2:
        return "B"
    return "C"


def report(deliveries):
    """One row per carrier, the worst grade first."""
    rows = []
    for name, held in by_carrier(deliveries).items():
        rows.append({
            "carrier": name,
            "count": len(held),
            "on_time": round(on_time(held), 3),
            "damaged": round(damaged(held), 3),
            "grade": grade(held),
        })
    rows.sort(key=lambda row: (row["grade"], row["carrier"]), reverse=True)
    return rows


def owed(deliveries):
    """Penalties the carriers owe for this period, by carrier."""
    found = {}
    for delivery in deliveries:
        name = registry.canonical(delivery["carrier"])
        amount = 0
        if not delivery["on_time"]:
            amount += contracts.penalty(name, "late", delivery.get("freight", 0))
        if delivery.get("damaged"):
            amount += contracts.penalty(name, "damaged", delivery.get("freight", 0))
        if amount:
            found[name] = found.get(name, 0) + amount
    return found


def trend(months):
    """On-time share month by month, with the change from the month before."""
    rows, before = [], None
    for label, held in months:
        share = on_time(held)
        change = None if before is None else round(share - before, 3)
        rows.append((label, round(share, 3), change))
        before = share
    return rows


def late_days(deliveries):
    """How many days late the late ones were on average."""
    late = [d.get("days_late", 1) for d in deliveries if not d["on_time"]]
    return sum(late) / len(late) if late else 0.0


def summary_line(name, deliveries):
    held = by_carrier(deliveries).get(registry.canonical(name), [])
    if not held:
        return f"{name}: 이번 기간에 배송이 없습니다"
    return f"{name}: {len(held)}건, 정시 {on_time(held):.1%}, 등급 {grade(held)}"


def watch_list(deliveries, minimum=20):
    """Carriers graded C on enough deliveries for the grade to mean something."""
    return [row["carrier"] for row in report(deliveries) if row["grade"] == "C" and row["count"] >= minimum]


def better(first, second, deliveries):
    """Which of two carriers did better, by punctuality and then by damage."""
    groups = by_carrier(deliveries)

    def score(name):
        held = groups.get(registry.canonical(name), [])
        return (on_time(held), -damaged(held))

    return first if score(first) >= score(second) else second
