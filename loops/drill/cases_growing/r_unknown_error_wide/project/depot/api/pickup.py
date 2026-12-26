"""Books a pickup window."""
from datetime import timedelta

from depot.settings import defaults, layers


class Full(RuntimeError):
    """The window has no room left."""


def window(day, slots):
    return [slot for slot in slots if slot["day"] == day and slot["free"]]


def rules(overrides=None):
    """The pickup settings, with whatever the branch sets for itself."""
    general = defaults.section("pickup")
    return layers.merge(general, overrides or {})


def hours(settings):
    start = int(settings["earliest"].split(":")[0])
    end = int(settings["latest"].split(":")[0])
    step = settings["slot_minutes"] // 60 or 1
    return [f"{hour:02d}:00" for hour in range(start, end, step)]


def open_slots(day, settings=None):
    """The empty slot table for one day."""
    settings = settings or rules()
    return [
        {"day": day, "start": start, "free": True, "bookings": []}
        for start in hours(settings)
    ]


def calendar(today, settings=None, holidays=()):
    """Slot tables for the coming working days."""
    settings = settings or rules()
    found, day = {}, today
    while len(found) < settings["days_ahead"]:
        day += timedelta(days=1)
        if day.weekday() >= 5 or day in holidays:
            continue
        found[day] = open_slots(day, settings)
    return found


def book(slot, order_id, settings=None):
    """Adds an order to a slot and closes the slot once it holds as many as it may."""
    settings = settings or rules()
    if not slot["free"]:
        raise Full(f"{slot['day']} {slot['start']} is already full")
    if order_id in slot["bookings"]:
        return slot
    slot["bookings"].append(order_id)
    slot["free"] = len(slot["bookings"]) < settings["slots_per_window"]
    return slot


def cancel(slot, order_id):
    if order_id not in slot["bookings"]:
        return False
    slot["bookings"].remove(order_id)
    slot["free"] = True
    return True


def find(tables, order_id):
    """Where an order is booked, as (day, start), or None."""
    for day, slots in sorted(tables.items()):
        for slot in slots:
            if order_id in slot["bookings"]:
                return day, slot["start"]
    return None


def first_free(tables, after=None):
    """The earliest slot with room, optionally only after a given day."""
    for day, slots in sorted(tables.items()):
        if after is not None and day <= after:
            continue
        for slot in slots:
            if slot["free"]:
                return slot
    return None


def move(tables, order_id, day, start, settings=None):
    """Rebooks an order, leaving it where it was if the new slot cannot take it."""
    target = next((slot for slot in tables.get(day, []) if slot["start"] == start), None)
    if target is None:
        raise KeyError(f"no slot at {day} {start}")
    if not target["free"]:
        raise Full(f"{day} {start} is already full")
    for slots in tables.values():
        for slot in slots:
            cancel(slot, order_id)
    return book(target, order_id, settings)


def load_report(tables):
    """How booked each day is, in percent of the slots that are closed."""
    rows = []
    for day, slots in sorted(tables.items()):
        closed = sum(1 for slot in slots if not slot["free"])
        rows.append((day, round(closed * 100 / len(slots)) if slots else 0))
    return rows


def describe_day(day, slots):
    """One day of the booking screen."""
    lines = [f"{day:%m-%d}"]
    for slot in slots:
        held = len(slot["bookings"])
        state = "예약 가능" if slot["free"] else "마감"
        lines.append(f"  {slot['start']}  {held}건  {state}")
    return "\n".join(lines)


def release_day(tables, day):
    """Frees a day that the carrier cancelled and returns the orders to rebook."""
    orders = []
    for slot in tables.pop(day, []):
        orders.extend(slot["bookings"])
    return orders


def upcoming(tables, today, limit=5):
    """The next booked slots after today, for the driver's morning list."""
    rows = []
    for day, slots in sorted(tables.items()):
        if day <= today:
            continue
        for slot in slots:
            if slot["bookings"]:
                rows.append((day, slot["start"], list(slot["bookings"])))
            if len(rows) >= limit:
                return rows
    return rows
