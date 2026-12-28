"""Whether today's truck can still be caught."""
from datetime import datetime, timedelta

from depot.carriers import registry

PICKUPS_PER_DAY = {"hanul": 2, "badaro": 1, "sandeul": 3}
WARNING_MINUTES = 30
SATURDAY_CARRIERS = {"hanul"}


def catches(now, cutoff):
    return now.strftime("%H:%M") <= cutoff


def minutes_left(now, cutoff):
    """Minutes until the cutoff on the same day, negative once it has passed."""
    hour, minute = (int(part) for part in cutoff.split(":"))
    deadline = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return int((deadline - now).total_seconds() // 60)


def urgent(now, name):
    """True in the last half hour before the carrier stops accepting parcels."""
    left = minutes_left(now, registry.cutoff(name))
    return 0 <= left <= WARNING_MINUTES


def runs_on(day, name):
    """Saturdays are served by some carriers only, Sundays by none."""
    if day.weekday() == 6:
        return False
    if day.weekday() == 5:
        return registry.canonical(name) in SATURDAY_CARRIERS
    return True


def next_dispatch(now, name, holidays=()):
    """The day the parcel leaves if it is booked now."""
    day = now.date()
    if not catches(now, registry.cutoff(name)):
        day += timedelta(days=1)
    while day in holidays or not runs_on(day, name):
        day += timedelta(days=1)
    return day


def week_plan(start, name, holidays=()):
    """The days in the coming week on which this carrier calls."""
    days = [start + timedelta(days=offset) for offset in range(7)]
    return [day for day in days if day not in holidays and runs_on(day, name)]


def pickups(name):
    return PICKUPS_PER_DAY.get(registry.canonical(name), 1)


def pickup_times(name, first="10:00"):
    """Evenly spaced collection times between the first call and the cutoff."""
    start = datetime.strptime(first, "%H:%M")
    end = datetime.strptime(registry.cutoff(name), "%H:%M")
    count = pickups(name)
    if count == 1:
        return [registry.cutoff(name)]
    step = (end - start) / (count - 1)
    return [(start + step * index).strftime("%H:%M") for index in range(count)]


def board(now):
    """The wall display: each carrier, its cutoff and what is left of the day."""
    rows = []
    for name in registry.names():
        cutoff = registry.cutoff(name)
        left = minutes_left(now, cutoff)
        state = "마감" if left < 0 else ("서두르세요" if left <= WARNING_MINUTES else "접수 중")
        rows.append(f"{name:<10} {cutoff}  {state}")
    return "\n".join(rows)


def holidays_between(start, end, holidays):
    """The closed days inside a span, for telling a customer why a parcel waits."""
    return sorted(day for day in holidays if start <= day <= end)


def working_days(start, end, name, holidays=()):
    """How many days in the span the carrier actually calls."""
    found, day = 0, start
    while day <= end:
        if day not in holidays and runs_on(day, name):
            found += 1
        day += timedelta(days=1)
    return found


def missed(bookings, now):
    """Bookings made for today that can no longer leave today."""
    late = []
    for booking in bookings:
        if booking["day"] == now.date() and not catches(now, registry.cutoff(booking["carrier"])):
            late.append(booking["order"])
    return late


def countdown(now, name):
    left = minutes_left(now, registry.cutoff(name))
    if left < 0:
        return "오늘 접수 마감"
    hours, minutes = divmod(left, 60)
    return f"마감까지 {hours}시간 {minutes}분"
