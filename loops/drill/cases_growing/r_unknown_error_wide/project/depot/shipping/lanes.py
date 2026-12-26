"""Which lane serves a postcode."""

ISLAND_PREFIXES = ("63", "402", "403")
EAST_PREFIXES = ("04", "05", "12", "13", "24", "25")
SOUTH_PREFIXES = ("06", "07", "08", "14", "15", "16", "17", "18")
DEFAULT_LANE = "capital-south"
TRANSIT_DAYS = {"capital-south": 1, "capital-east": 1, "island": 3}


class UnknownPostcode(ValueError):
    """A postcode that is not five digits."""


def normalise(postcode):
    digits = "".join(ch for ch in str(postcode) if ch.isdigit())
    if len(digits) != 5:
        raise UnknownPostcode(f"a postcode has five digits: {postcode!r}")
    return digits


def lane(postcode):
    code = normalise(postcode)
    if code.startswith(ISLAND_PREFIXES):
        return "island"
    if code.startswith(EAST_PREFIXES):
        return "capital-east"
    if code.startswith(SOUTH_PREFIXES):
        return "capital-south"
    return DEFAULT_LANE


def transit_days(name):
    """Working days from pickup to the door."""
    return TRANSIT_DAYS.get(name, max(TRANSIT_DAYS.values()))


def assign(orders):
    """Fills in the lane of orders that only carry a postcode. Orders that already name one keep it."""
    done, rejected = [], []
    for order in orders:
        if order.get("lane"):
            done.append(order)
            continue
        try:
            done.append({**order, "lane": lane(order.get("postcode", ""))})
        except UnknownPostcode as error:
            rejected.append((order.get("id"), str(error)))
    return done, rejected


def split(orders):
    """Orders by lane, each lane's list in order-number order."""
    groups = {}
    for order in orders:
        groups.setdefault(order["lane"], []).append(order)
    for rows in groups.values():
        rows.sort(key=lambda order: str(order.get("id")))
    return groups


def busiest(orders):
    """The lane with the most boxes waiting, or None when nothing waits."""
    counts = {}
    for order in orders:
        boxes = sum(box["count"] for box in order.get("boxes", []))
        counts[order["lane"]] = counts.get(order["lane"], 0) + boxes
    if not counts:
        return None
    return max(sorted(counts), key=counts.get)


def needs_ferry(name):
    return name == "island"


def promise(order, booked, holidays=()):
    """The day the customer can expect the parcel, counting only working days."""
    remaining = transit_days(order["lane"])
    day = booked
    while remaining:
        day = day.fromordinal(day.toordinal() + 1)
        if day.weekday() < 5 and day not in holidays:
            remaining -= 1
    return day


def surcharged(postcodes):
    """Postcodes of a mailing list that will cost more to reach, unreadable ones left out."""
    found = []
    for code in postcodes:
        try:
            if needs_ferry(lane(code)):
                found.append(normalise(code))
        except UnknownPostcode:
            continue
    return found


def coverage(postcodes):
    """How a customer's addresses spread over the lanes, in percent."""
    counts, total = {}, 0
    for code in postcodes:
        try:
            name = lane(code)
        except UnknownPostcode:
            continue
        counts[name] = counts.get(name, 0) + 1
        total += 1
    return {name: round(number * 100 / total) for name, number in sorted(counts.items())} if total else {}
