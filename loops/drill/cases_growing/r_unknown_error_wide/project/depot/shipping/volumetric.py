"""The weight a carrier gives to the room a parcel takes."""
from depot.carriers import registry
from depot.shipping import boxes

AIR_DIVISOR = 6000
SEA_KG_PER_CBM = 1000
BULKY_LITRES = 100
LOW_DENSITY_KG_PER_CBM = 120


def weight(order):
    """Volume in cubic centimetres over the carrier's divisor, in kilograms."""
    return boxes.volume(order["boxes"]) / registry.divisor(order["carrier"])


def box_weight(box, carrier):
    """The volumetric weight of one box of a kind."""
    return box["w"] * box["h"] * box["d"] / registry.divisor(carrier)


def per_box(order):
    """Volumetric weight per box kind, for the detail page."""
    return [round(box_weight(box, order["carrier"]), 2) for box in order["boxes"]]


def litres(box):
    return box["w"] * box["h"] * box["d"] / 1000


def is_bulky(box):
    """Large for its contents: more than a hundred litres and lighter than the threshold density."""
    size = litres(box)
    if size <= BULKY_LITRES:
        return False
    cubic_metres = size / 1000
    return box["kg"] / cubic_metres < LOW_DENSITY_KG_PER_CBM


def bulky_boxes(order):
    return [at for at, box in enumerate(order["boxes"]) if is_bulky(box)]


def density(order):
    """Kilograms per cubic metre over the whole order."""
    cubic_metres = boxes.volume(order["boxes"]) / 1_000_000
    if not cubic_metres:
        return 0.0
    return sum(box["kg"] * box["count"] for box in order["boxes"]) / cubic_metres


def air_weight(order):
    """Air freight uses the industry divisor no matter which road carrier brings the boxes to the airport."""
    return boxes.volume(order["boxes"]) / AIR_DIVISOR


def sea_weight(order):
    """Sea freight charges by the tonne or the cubic metre, whichever is more."""
    cubic_metres = boxes.volume(order["boxes"]) / 1_000_000
    tonnes = sum(box["kg"] * box["count"] for box in order["boxes"]) / 1000
    return max(cubic_metres, tonnes) * SEA_KG_PER_CBM


def saving_if_packed(order, shrink_percent):
    """How many kilograms of volumetric weight tighter packing would save."""
    if not 0 <= shrink_percent < 100:
        raise ValueError("shrink_percent must be from 0 to 99")
    keep = (100 - shrink_percent) / 100
    return weight(order) * (1 - keep)


def advice(order):
    """A sentence for the customer whose parcels are mostly air."""
    scale = sum(box["kg"] * box["count"] for box in order["boxes"])
    taken = weight(order)
    if taken <= scale:
        return "실중량이 기준입니다."
    if bulky_boxes(order):
        return f"부피 무게 {taken:.0f}kg입니다. 상자를 줄이면 운임이 내려갑니다."
    return f"부피 무게 {taken:.0f}kg이 실중량 {scale:.0f}kg보다 큽니다."


def chart(order):
    """Rows of box number, litres and volumetric kilograms for the print view."""
    rows = []
    for number, box in enumerate(order["boxes"], start=1):
        rows.append((number, round(litres(box), 1), round(box_weight(box, order["carrier"]), 1), box["count"]))
    return rows


def compare_carriers(order, carriers):
    """The volumetric weight each carrier would give the same parcel, lightest first."""
    size = boxes.volume(order["boxes"])
    rows = [(size / registry.divisor(name), name) for name in carriers]
    return [(name, round(value, 2)) for value, name in sorted(rows)]


def pallet_cube(order, pallet=(110, 110, 150)):
    """What share of one pallet's room the order takes, ignoring how the boxes would actually stack."""
    width, depth, height = pallet
    return boxes.volume(order["boxes"]) / (width * depth * height)


def dead_space(order, outer):
    """The room left inside an outer carton, in litres, never below zero."""
    inside = outer["w"] * outer["h"] * outer["d"] * outer.get("count", 1)
    return max(0, inside - boxes.volume(order["boxes"])) / 1000


def bulky_share(order):
    """How much of the order's volume belongs to bulky boxes."""
    whole = boxes.volume(order["boxes"])
    if not whole:
        return 0.0
    big = [box for box in order["boxes"] if is_bulky(box)]
    return boxes.volume(big) / whole
