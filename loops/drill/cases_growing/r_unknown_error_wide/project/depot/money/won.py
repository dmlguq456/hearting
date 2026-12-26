"""Won has no smaller unit: whole numbers only."""

UNIT = "원"
LARGE_UNITS = (("억", 100_000_000), ("만", 10_000))


def show(amount):
    return f"{int(amount):,}원"


def parse(text):
    """The number in a printed amount such as "1,240원". A minus sign is kept."""
    cleaned = str(text).replace(",", "").replace(UNIT, "").strip()
    if not cleaned.lstrip("-").isdigit():
        raise ValueError(f"not an amount in won: {text!r}")
    return int(cleaned)


def spoken(amount):
    """The amount as a clerk would say it over the phone, in units of ten thousand and hundred million."""
    value = int(amount)
    if value == 0:
        return f"0{UNIT}"
    sign, value = ("마이너스 ", -value) if value < 0 else ("", value)
    parts = []
    for name, size in LARGE_UNITS:
        count, value = divmod(value, size)
        if count:
            parts.append(f"{count:,}{name}")
    if value:
        parts.append(f"{value:,}")
    return sign + " ".join(parts) + UNIT


def signed(amount):
    """With an explicit plus sign, for adjustment rows."""
    value = int(amount)
    return f"+{show(value)}" if value > 0 else show(value)


def total(amounts):
    """A sum that refuses fractions, so that a rounding slip upstream is noticed."""
    found = 0
    for amount in amounts:
        if amount != int(amount):
            raise ValueError(f"won cannot have a fraction: {amount}")
        found += int(amount)
    return found


def per_unit(amount, units):
    """A unit price for the quotation, rounded down so the units never add up to more than the total."""
    if units <= 0:
        raise ValueError("there must be at least one unit")
    return amount // units
