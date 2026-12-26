"""What holds when nothing more specific is said."""

CARRIER = {"divisor": 5000, "cutoff": "16:00", "insured": False}
NOTICE = {"channel": "mail", "retries": 2}

PICKUP = {
    "earliest": "09:00",
    "latest": "18:00",
    "slot_minutes": 120,
    "slots_per_window": 4,
    "days_ahead": 5,
}

LABEL = {
    "width_mm": 100,
    "height_mm": 150,
    "show_weight": True,
    "show_phone": False,
}

EXPORT = {
    "delimiter": ",",
    "header": True,
    "encoding": "utf-8-sig",
    "money_as_text": False,
}

STOCK = {
    "low_floor": 10,
    "reorder_multiple": 5,
    "count_tolerance": 1,
}

REPORT = {
    "week_starts": "monday",
    "include_cancelled": False,
    "top_lanes": 3,
}

HOLIDAYS_FIXED = (
    (1, 1),
    (3, 1),
    (5, 5),
    (6, 6),
    (8, 15),
    (10, 3),
    (10, 9),
    (12, 25),
)


def section(name):
    """A copy of one section, so that a caller cannot change the defaults by accident."""
    table = {
        "carrier": CARRIER,
        "notice": NOTICE,
        "pickup": PICKUP,
        "label": LABEL,
        "export": EXPORT,
        "stock": STOCK,
        "report": REPORT,
    }
    if name not in table:
        raise KeyError(f"no such section: {name}")
    return dict(table[name])


def sections():
    return ("carrier", "notice", "pickup", "label", "export", "stock", "report")


def is_fixed_holiday(day):
    """Lunar holidays are kept by the calendar service; these are the ones that never move."""
    return (day.month, day.day) in HOLIDAYS_FIXED


def is_working_day(day):
    return day.weekday() < 5 and not is_fixed_holiday(day)


def working_days_between(start, end):
    """Working days after `start`, up to and including `end`."""
    count, ordinal = 0, start.toordinal()
    while ordinal < end.toordinal():
        ordinal += 1
        if is_working_day(start.fromordinal(ordinal)):
            count += 1
    return count


def describe():
    """Every section on one page, for the settings screen."""
    lines = []
    for name in sections():
        lines.append(f"[{name}]")
        for key, value in section(name).items():
            lines.append(f"  {key} = {value!r}")
    return "\n".join(lines)
