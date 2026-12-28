"""How many pallets a load needs."""
from depot.shipping import boxes

PER_PALLET = 24
PALLET_KG = 18
PALLET_LIMIT_KG = 800
TRUCK_PALLETS = {"1t": 2, "2.5t": 6, "5t": 12, "11t": 18}


def needed(total_boxes, per_pallet=24):
    return -(-total_boxes // per_pallet)


def by_weight(total_kg, limit=PALLET_LIMIT_KG):
    """Pallets needed so that none carries more than it may."""
    if limit <= PALLET_KG:
        raise ValueError("the limit must be above the weight of an empty pallet")
    usable = limit - PALLET_KG
    return int(-(-total_kg // usable))


def for_order(order):
    """The larger of what the box count and the weight ask for, going by the order's biggest box."""
    biggest = boxes.largest(order["boxes"])
    if biggest is None:
        return 0
    per_pallet = boxes.stack(biggest) or 1
    number = sum(box["count"] for box in order["boxes"])
    weight = sum(box["kg"] * box["count"] for box in order["boxes"])
    return max(needed(number, per_pallet), by_weight(weight))


def smallest_truck(pallet_count):
    """The smallest truck that carries this many pallets, or None when more than one trip is needed."""
    for name, room in sorted(TRUCK_PALLETS.items(), key=lambda item: item[1]):
        if pallet_count <= room:
            return name
    return None


def trips(pallet_count, truck):
    if truck not in TRUCK_PALLETS:
        raise KeyError(f"unknown truck: {truck}")
    return needed(pallet_count, TRUCK_PALLETS[truck])


def plan(orders, truck="5t"):
    """Fills trucks with orders one after another without splitting an order across two trucks."""
    room = TRUCK_PALLETS[truck]
    loads, current, used = [], [], 0
    for order in orders:
        wanted = for_order(order)
        if wanted > room:
            loads.append({"orders": [order["id"]], "pallets": wanted, "split": True})
            continue
        if used + wanted > room and current:
            loads.append({"orders": current, "pallets": used, "split": False})
            current, used = [], 0
        current.append(order["id"])
        used += wanted
    if current:
        loads.append({"orders": current, "pallets": used, "split": False})
    return loads


def deposit(sent, returned, per_pallet=12000):
    """What a customer is charged for pallets that did not come back."""
    lost = max(0, sent - returned)
    return lost * per_pallet


def utilisation(load, truck):
    """How full a planned load leaves the truck, in percent."""
    return min(100, round(load["pallets"] * 100 / TRUCK_PALLETS[truck]))


def describe_plan(loads, truck="5t"):
    """The loading plan as the warehouse reads it."""
    lines = []
    for number, load in enumerate(loads, start=1):
        if load["split"]:
            lines.append(f"{number}차: {load['orders'][0]} — {load['pallets']}팔레트, 나눠 실어야 함")
            continue
        lines.append(f"{number}차: {', '.join(load['orders'])} — {utilisation(load, truck)}% 적재")
    return "\n".join(lines) if lines else "실을 주문이 없습니다"


def rental(pallet_count, days, per_day=300, minimum=3000):
    """Hired pallets are charged by the day, with a smallest bill."""
    if pallet_count <= 0:
        return 0
    return max(minimum, pallet_count * days * per_day)


def stock_needed(loads, spare_percent=10):
    """Empty pallets to have ready for a day's loading."""
    used = sum(load["pallets"] for load in loads)
    return used + -(-used * spare_percent // 100)
