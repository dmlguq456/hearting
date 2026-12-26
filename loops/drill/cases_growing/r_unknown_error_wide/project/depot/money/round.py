"""Rounding a price to ten won."""

STEP = 10
MODES = ("half-up", "down", "up", "half-even")


def to_ten(amount):
    return (amount + 5) // 10 * 10


def down(amount, step=STEP):
    """Toward the customer's favour."""
    return amount // step * step


def up(amount, step=STEP):
    return -(-amount // step) * step


def half_up(amount, step=STEP):
    return (amount + step // 2) // step * step


def half_even(amount, step=STEP):
    """Ties go to the even multiple, so that many roundings do not drift one way."""
    lower, rest = divmod(amount, step)
    if rest * 2 > step or (rest * 2 == step and lower % 2):
        lower += 1
    return lower * step


def apply(amount, mode="half-up", step=STEP):
    """Rounds by the named rule."""
    table = {"half-up": half_up, "down": down, "up": up, "half-even": half_even}
    if mode not in table:
        raise ValueError(f"unknown rounding rule: {mode}")
    if step <= 0:
        raise ValueError("a step must be positive")
    return table[mode](amount, step)


def remainder(amount, step=STEP):
    """What rounding down would leave behind."""
    return amount - down(amount, step)


def spread(total, weights):
    """Divides an amount by weights so that the parts add up to it exactly."""
    whole = sum(weights)
    if whole <= 0:
        raise ValueError("weights must add up to a positive number")
    exact = [total * weight / whole for weight in weights]
    parts = [int(value) for value in exact]
    leftovers = sorted(range(len(weights)), key=lambda at: exact[at] - parts[at], reverse=True)
    for at in leftovers[:total - sum(parts)]:
        parts[at] += 1
    return parts


def percent_of(amount, percent, mode="half-up"):
    """A percentage as a price: discounts and surcharges are quoted in tens."""
    return apply(amount * percent // 100, mode)


def price_ladder(base, percents):
    """The same price with several discounts, for a quotation that offers options."""
    return [(percent, apply(base * (100 - percent) // 100, "down")) for percent in percents]


def adjustments(amounts, step=STEP):
    """How much rounding changed a list of amounts altogether, for the day's cash book."""
    rounded = [half_up(amount, step) for amount in amounts]
    return sum(rounded) - sum(amounts)


def cash_change(due, paid):
    """Coins and notes to give back, largest first."""
    change = paid - due
    if change < 0:
        raise ValueError("not enough was paid")
    found = {}
    for unit in (50000, 10000, 5000, 1000, 500, 100, 50, 10):
        number, change = divmod(change, unit)
        if number:
            found[unit] = number
    return found, change


def nearest_hundred(amount):
    """Estimates given over the phone are quoted in hundreds."""
    return half_up(amount, 100)


def explain(amount, mode="half-up", step=STEP):
    """Shows the figure before and after, for a disputed receipt."""
    result = apply(amount, mode, step)
    if result == amount:
        return f"{amount:,} (반올림 없음)"
    return f"{amount:,} → {result:,} ({result - amount:+,})"


def is_rounded(amount, step=STEP):
    return amount % step == 0


def unrounded(rows, column="amount", step=STEP):
    """Rows of an export whose amounts were never rounded."""
    return [row for row in rows if not is_rounded(row[column], step)]
