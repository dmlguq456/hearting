"""A parcel is billed by the heavier of what it weighs and what it takes up."""
from depot.shipping import volumetric

MINIMUM_KG = 1
MAXIMUM_BOX_KG = 30
CONSIGNMENT_KG = 500
GIRTH_LIMIT_CM = 300


def actual(order):
    """What the boxes weigh on the scale, all together."""
    return sum(box["kg"] * box["count"] for box in order["boxes"])


def billable(order):
    """The weight the invoice uses: the larger of the scale weight and the volumetric weight, whole kilograms."""
    weight = round(max(actual(order), volumetric.weight(order)))
    if weight == 0 and order["boxes"]:
        return MINIMUM_KG
    return weight


def billed_by(order):
    """Which of the two weights decided the price, for the line under the quote."""
    if volumetric.weight(order) > actual(order):
        return "부피"
    return "실중량"


def too_heavy(order):
    """Boxes a single person may not lift; the warehouse moves them with a trolley."""
    return [at for at, box in enumerate(order["boxes"]) if box["kg"] > MAXIMUM_BOX_KG]


def girth(box):
    """Length plus twice the other two sides, the measure parcel carriers refuse by."""
    short, middle, long_side = sorted((box["w"], box["h"], box["d"]))
    return long_side + 2 * (short + middle)


def refused(order):
    """Boxes over the girth limit have to go as freight, not as parcels."""
    return [at for at, box in enumerate(order["boxes"]) if girth(box) > GIRTH_LIMIT_CM]


def consignments(order):
    """Splits a heavy order into loads of at most one consignment each, keeping identical boxes together."""
    loads, current, carried = [], [], 0.0
    for box in order["boxes"]:
        remaining = box["count"]
        while remaining:
            room = int((CONSIGNMENT_KG - carried) // box["kg"]) if box["kg"] else remaining
            if room <= 0 and current:
                loads.append(current)
                current, carried = [], 0.0
                continue
            take = max(1, min(room, remaining))
            current.append({**box, "count": take})
            carried += box["kg"] * take
            remaining -= take
    if current:
        loads.append(current)
    return loads


def count(order):
    return sum(box["count"] for box in order["boxes"])


def average_kg(order):
    boxes = count(order)
    return actual(order) / boxes if boxes else 0.0


def label_weights(order):
    """One rounded weight per physical box, in the order the labels are printed."""
    found = []
    for box in order["boxes"]:
        found.extend([round(box["kg"], 1)] * box["count"])
    return found


def describe(order):
    """One line the picker reads before fetching a pallet jack."""
    heavy = too_heavy(order)
    text = f"{count(order)}상자, 실중량 {actual(order):.1f}kg, 청구 {billable(order)}kg ({billed_by(order)})"
    if heavy:
        text += f", 무거운 상자 {len(heavy)}종"
    if refused(order):
        text += ", 택배 규격 초과"
    return text


def manifest_line(order):
    """The fields the driver's sheet prints for one order."""
    return {
        "order": order.get("id"),
        "boxes": count(order),
        "kg": round(actual(order), 1),
        "trolley": bool(too_heavy(order)),
    }


def fits_locker(box, locker=(40, 35, 55)):
    """Whether one box goes into a pickup locker, turned whichever way suits it."""
    sides = sorted((box["w"], box["h"], box["d"]))
    return all(side <= room for side, room in zip(sides, sorted(locker)))


def locker_eligible(order):
    """Locker pickup is offered only when every box fits and none is too heavy to take out by hand."""
    if too_heavy(order):
        return False
    return all(fits_locker(box) for box in order["boxes"])


def merge_identical(order):
    """Rows with the same size and weight become one row with their counts added."""
    seen = {}
    for box in order["boxes"]:
        key = (box["w"], box["h"], box["d"], box["kg"])
        seen[key] = seen.get(key, 0) + box["count"]
    return [{"w": w, "h": h, "d": d, "kg": kg, "count": number} for (w, h, d, kg), number in seen.items()]
