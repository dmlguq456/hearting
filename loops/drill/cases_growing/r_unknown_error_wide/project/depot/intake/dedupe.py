"""The same order sent twice."""
from datetime import timedelta

SAME_WITHIN_MINUTES = 10
KEY_FIELDS = ("lane", "carrier")


def unique(orders):
    return list({order["id"]: order for order in orders}.values())


def box_signature(boxes):
    """A description of the boxes that does not depend on the order in which they were typed."""
    totals = {}
    for box in boxes:
        key = (box["w"], box["h"], box["d"], box["kg"])
        totals[key] = totals.get(key, 0) + box["count"]
    return tuple(sorted(totals.items()))


def signature(order):
    """What makes two orders the same shipment even under different numbers."""
    receiver = order.get("receiver", {})
    address = " ".join(str(receiver.get("address", "")).split()).lower()
    return (
        order.get("customer"),
        tuple(order.get(field) for field in KEY_FIELDS),
        address,
        box_signature(order.get("boxes", [])),
    )


def resent(first, second, minutes=SAME_WITHIN_MINUTES):
    """A second click on the send button: same content, only moments apart."""
    if signature(first) != signature(second):
        return False
    gap = abs(second["received_at"] - first["received_at"])
    return gap <= timedelta(minutes=minutes)


def suspects(orders, minutes=SAME_WITHIN_MINUTES):
    """Pairs of numbers that look like one shipment entered twice."""
    groups = {}
    for order in orders:
        groups.setdefault(signature(order), []).append(order)
    found = []
    for rows in groups.values():
        rows.sort(key=lambda order: order["received_at"])
        for first, second in zip(rows, rows[1:]):
            if second["received_at"] - first["received_at"] <= timedelta(minutes=minutes):
                found.append((first["id"], second["id"]))
    return found


def drop_resent(orders, minutes=SAME_WITHIN_MINUTES):
    """Keeps the first of each resent group; returns what was kept and which numbers were dropped."""
    dropped = {second for _, second in suspects(orders, minutes)}
    kept = [order for order in orders if order["id"] not in dropped]
    return kept, sorted(dropped)


def latest_version(orders):
    """When one number arrived several times, the revision received last counts."""
    found = {}
    for order in sorted(orders, key=lambda entry: entry.get("received_at")):
        found[order["id"]] = order
    return list(found.values())


def changed_fields(old, new):
    """What a resent order changes, so the clerk can confirm it was intended."""
    names = sorted(set(old) | set(new))
    return [name for name in names if name != "received_at" and old.get(name) != new.get(name)]


def conflicts(orders):
    """One number used for two different shipments, which needs a person."""
    seen, found = {}, []
    for order in orders:
        number = order["id"]
        if number in seen and signature(seen[number]) != signature(order):
            found.append(number)
        seen.setdefault(number, order)
    return sorted(set(found))


class Window:
    """Remembers recent signatures so that the web form can refuse a double click at once."""

    def __init__(self, minutes=SAME_WITHIN_MINUTES):
        self.span = timedelta(minutes=minutes)
        self.recent = {}

    def forget_before(self, now):
        old = [key for key, when in self.recent.items() if now - when > self.span]
        for key in old:
            del self.recent[key]
        return len(old)

    def seen(self, order, now):
        """True when the same shipment was accepted a moment ago."""
        self.forget_before(now)
        key = signature(order)
        if key in self.recent:
            return True
        self.recent[key] = now
        return False


def summary(orders):
    kept, dropped = drop_resent(orders)
    return f"접수 {len(orders)}건 중 중복 {len(dropped)}건, 처리 대상 {len(kept)}건"
