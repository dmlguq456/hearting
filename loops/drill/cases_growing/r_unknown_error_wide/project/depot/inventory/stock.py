"""What is on the shelves."""
from depot.settings import defaults


class Shortage(RuntimeError):
    """More was asked for than can be promised."""

    def __init__(self, sku, wanted, have):
        super().__init__(f"{sku}: wanted {wanted}, only {have} available")
        self.sku, self.wanted, self.have = sku, wanted, have


def available(stock, sku):
    return stock.get(sku, {}).get("on_hand", 0) - stock.get(sku, {}).get("reserved", 0)


def row(stock, sku):
    """The row of one item, made empty on first use."""
    if sku not in stock:
        stock[sku] = {"on_hand": 0, "reserved": 0, "moves": []}
    return stock[sku]


def move(stock, sku, quantity, reason, when):
    """Every change to what is on the shelf is written down with why and when."""
    record = row(stock, sku)
    if record["on_hand"] + quantity < 0:
        raise Shortage(sku, -quantity, record["on_hand"])
    record["on_hand"] += quantity
    record["moves"].append({"quantity": quantity, "reason": reason, "when": when})
    return record["on_hand"]


def receive(stock, lines, when):
    """Books a delivery from a supplier."""
    for sku, quantity in lines:
        if quantity <= 0:
            raise ValueError(f"{sku}: a delivery line needs a positive quantity")
        move(stock, sku, quantity, "received", when)
    return len(lines)


def reserve(stock, sku, quantity):
    """Holds goods for an order that is not yet picked."""
    free = available(stock, sku)
    if quantity > free:
        raise Shortage(sku, quantity, free)
    row(stock, sku)["reserved"] += quantity


def release(stock, sku, quantity):
    record = row(stock, sku)
    record["reserved"] = max(0, record["reserved"] - quantity)


def pick(stock, sku, quantity, when):
    """Takes reserved goods off the shelf."""
    record = row(stock, sku)
    if quantity > record["reserved"]:
        raise Shortage(sku, quantity, record["reserved"])
    record["reserved"] -= quantity
    move(stock, sku, -quantity, "picked", when)


def reserve_order(stock, lines):
    """All lines or none: a half-reserved order helps nobody."""
    taken = []
    try:
        for sku, quantity in lines:
            reserve(stock, sku, quantity)
            taken.append((sku, quantity))
    except Shortage:
        for sku, quantity in taken:
            release(stock, sku, quantity)
        raise
    return taken


def shortages(stock, lines):
    """What an order is missing, without reserving anything."""
    wanted = {}
    for sku, quantity in lines:
        wanted[sku] = wanted.get(sku, 0) + quantity
    return {
        sku: quantity - available(stock, sku)
        for sku, quantity in wanted.items()
        if quantity > available(stock, sku)
    }


def low(stock, floor=None):
    """Items at or under the floor, scarcest first."""
    floor = defaults.STOCK["low_floor"] if floor is None else floor
    found = [(available(stock, sku), sku) for sku in stock if available(stock, sku) <= floor]
    return [sku for _, sku in sorted(found)]


def history(stock, sku, limit=20):
    """The latest moves of one item, newest first."""
    return list(reversed(stock.get(sku, {}).get("moves", [])))[:limit]


def turnover(stock, sku, since):
    """Units picked since a date."""
    moves = stock.get(sku, {}).get("moves", [])
    return -sum(move["quantity"] for move in moves if move["reason"] == "picked" and move["when"] >= since)


def snapshot(stock):
    """Figures per item without the move history, for the dashboard."""
    return {
        sku: {"on_hand": record["on_hand"], "reserved": record["reserved"], "available": available(stock, sku)}
        for sku, record in sorted(stock.items())
    }


def value(stock, unit_cost):
    """What the shelves are worth at cost; items without a known cost are listed apart."""
    total, unknown = 0, []
    for sku, record in stock.items():
        if sku in unit_cost:
            total += record["on_hand"] * unit_cost[sku]
        else:
            unknown.append(sku)
    return total, sorted(unknown)


def transfer(source, target, sku, quantity, when):
    """Moves free goods from one warehouse's shelves to another's."""
    if quantity > available(source, sku):
        raise Shortage(sku, quantity, available(source, sku))
    move(source, sku, -quantity, "transfer out", when)
    move(target, sku, quantity, "transfer in", when)
    return available(source, sku), available(target, sku)


def write_off(stock, sku, quantity, why, when):
    """Removes damaged goods from the books, keeping the reason."""
    if quantity > available(stock, sku):
        raise Shortage(sku, quantity, available(stock, sku))
    return move(stock, sku, -quantity, f"written off: {why}", when)
