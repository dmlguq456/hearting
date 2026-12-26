"""Where a shipment is now."""
from datetime import timedelta

STATUSES = ("booked", "picked_up", "at_hub", "out_for_delivery", "delivered", "returned")
WORDS = {
    "booked": "접수",
    "picked_up": "집화",
    "at_hub": "터미널 도착",
    "out_for_delivery": "배송 출발",
    "delivered": "배송 완료",
    "returned": "반송",
}
FINAL = {"delivered", "returned"}
STALE_HOURS = 36


def latest(events):
    return max(events, key=lambda event: event["at"], default=None)


def event(at, status, place, note=""):
    if status not in STATUSES:
        raise ValueError(f"unknown status: {status}")
    return {"at": at, "status": status, "place": place, "note": note}


def timeline(events):
    """Events oldest first with repeated scans at the same place removed."""
    found = []
    for item in sorted(events, key=lambda entry: entry["at"]):
        if found and (found[-1]["status"], found[-1]["place"]) == (item["status"], item["place"]):
            continue
        found.append(item)
    return found


def finished(events):
    last = latest(events)
    return last is not None and last["status"] in FINAL


def stale(events, now):
    """A parcel nobody has scanned for a day and a half is worth a phone call."""
    last = latest(events)
    if last is None or last["status"] in FINAL:
        return False
    return now - last["at"] > timedelta(hours=STALE_HOURS)


def out_of_order(events):
    """Scans that step backwards in the sequence, which usually means a wrong label was read."""
    found, highest = [], -1
    for item in timeline(events):
        rank = STATUSES.index(item["status"])
        if rank < highest and item["status"] != "returned":
            found.append(item)
        highest = max(highest, rank)
    return found


def hours_in_transit(events):
    steps = timeline(events)
    if len(steps) < 2:
        return 0.0
    return (steps[-1]["at"] - steps[0]["at"]).total_seconds() / 3600


def public_view(events):
    """What the customer sees: no internal notes."""
    rows = []
    for item in timeline(events):
        rows.append({
            "time": item["at"].strftime("%m-%d %H:%M"),
            "status": WORDS[item["status"]],
            "place": item["place"],
        })
    return rows


def headline(events):
    """The one line at the top of the tracking page."""
    last = latest(events)
    if last is None:
        return "아직 접수 전입니다"
    return f"{WORDS[last['status']]} — {last['place']} ({last['at']:%m-%d %H:%M})"


def group(events_by_order, now):
    """Orders sorted into the lists the service desk works through."""
    lists = {"moving": [], "stale": [], "done": [], "unknown": []}
    for order_id, events in sorted(events_by_order.items()):
        if not events:
            lists["unknown"].append(order_id)
        elif finished(events):
            lists["done"].append(order_id)
        elif stale(events, now):
            lists["stale"].append(order_id)
        else:
            lists["moving"].append(order_id)
    return lists


def average_hours(events_by_order):
    """Average time from booking to delivery for the parcels that arrived."""
    times = [
        hours_in_transit(events)
        for events in events_by_order.values()
        if events and latest(events)["status"] == "delivered"
    ]
    return round(sum(times) / len(times), 1) if times else 0.0


def stations(events):
    """Places the parcel passed, in order and without repeats."""
    seen = []
    for item in timeline(events):
        if item["place"] not in seen:
            seen.append(item["place"])
    return seen


def delivery_attempts(events):
    """How often the courier set out with it."""
    return sum(1 for item in timeline(events) if item["status"] == "out_for_delivery")


def dwell(events):
    """Hours spent at each place before the next scan."""
    steps = timeline(events)
    rows = []
    for here, after in zip(steps, steps[1:]):
        hours = (after["at"] - here["at"]).total_seconds() / 3600
        rows.append((here["place"], round(hours, 1)))
    return rows
