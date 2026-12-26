"""The two charges on an invoice."""
from depot.shipping import parcel, tariff

REMOTE_LANES = {"island"}
REMOTE_SURCHARGE = 4000
OVERSIZE_SIDE_CM = 100
OVERSIZE_FEE = 5000
COD_PERCENT = 2
COD_MINIMUM = 1500
INSURANCE_PER_MILLION = 3000


def freight(order):
    """Carriage: the lane's price per kilogram times the weight the carrier bills."""
    return tariff.per_kg(order["lane"]) * parcel.billable(order)


def handling(order):
    """Loading and unloading, per box."""
    return tariff.PER_BOX * sum(box["count"] for box in order["boxes"])


def remote_area(order):
    """A flat surcharge per order for lanes that need a ferry or a second truck."""
    if order.get("lane") not in REMOTE_LANES:
        return 0
    if order.get("pickup_at_port"):
        return REMOTE_SURCHARGE // 2
    return REMOTE_SURCHARGE


def longest_side(box):
    return max(box["w"], box["h"], box["d"])


def oversize(order):
    """A fee for every box too long for the ordinary conveyor."""
    long_boxes = sum(box["count"] for box in order["boxes"] if longest_side(box) >= OVERSIZE_SIDE_CM)
    return long_boxes * OVERSIZE_FEE


def cash_on_delivery(order):
    """The fee for collecting payment at the door, a percentage with a lower bound."""
    collect = order.get("collect")
    if not collect:
        return 0
    return max(COD_MINIMUM, collect * COD_PERCENT // 100)


def insurance(order):
    """Cover is charged per started million of declared value, only when the customer asks."""
    value = order.get("declared_value") or 0
    if value <= 0:
        return 0
    started = -(-value // 1_000_000)
    return started * INSURANCE_PER_MILLION


def fuel_adjustment(amount_won, index, base_index=100):
    """A fuel surcharge for contracts indexed to the oil price; spot orders carry none."""
    if index <= base_index:
        return 0
    return amount_won * (index - base_index) // 1000


def waiting_time(minutes, free_minutes=30, per_block=7000, block=30):
    """A truck kept waiting at the dock is charged for each started block after the free time."""
    over = minutes - free_minutes
    if over <= 0:
        return 0
    return -(-over // block) * per_block


def redelivery(attempts):
    """The first delivery is included. Each further visit costs half of a handling unit."""
    extra = max(0, attempts - 1)
    return extra * (tariff.PER_BOX // 2)


def split_between(amount_won, shares):
    """Shares one charge between several payers by weight, losing no won to rounding."""
    whole = sum(shares.values())
    if whole <= 0:
        raise ValueError("shares must add up to a positive number")
    found = {name: amount_won * part // whole for name, part in shares.items()}
    left = amount_won - sum(found.values())
    for name in sorted(shares, key=shares.get, reverse=True)[:left]:
        found[name] += 1
    return found


def explain(order):
    """The pieces behind the two main charges, for a customer who asks why."""
    weight = parcel.billable(order)
    return {
        "lane": order["lane"],
        "price_per_kg": tariff.per_kg(order["lane"]),
        "billable_kg": weight,
        "boxes": sum(box["count"] for box in order["boxes"]),
        "per_box": tariff.PER_BOX,
    }


def night_handling(boxes, booked_hour, from_hour=20, until_hour=6, percent=50):
    """Handling done at night costs half as much again."""
    base = tariff.PER_BOX * boxes
    if booked_hour >= from_hour or booked_hour < until_hour:
        return base + base * percent // 100
    return base


def storage(days, pallets, free_days=3, per_pallet_day=1500):
    """Goods left in the warehouse are charged per pallet and day once the free days are used up."""
    charged = max(0, days - free_days)
    return charged * pallets * per_pallet_day


def return_freight(order, reason):
    """Carriage back to the sender. It is free when the goods were damaged on the way."""
    if reason == "damaged":
        return 0
    amount = freight(order)
    if reason == "refused":
        return amount
    return amount * 7 // 10


def quote_floor(amount_won, floor_won):
    """The larger of a computed charge and the agreed floor for a contract customer."""
    if floor_won < 0:
        raise ValueError("a floor cannot be negative")
    return max(amount_won, floor_won)
