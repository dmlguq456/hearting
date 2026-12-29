"""Box sizes are in centimetres."""

STANDARD = {
    "S": (22, 19, 9),
    "M": (34, 25, 21),
    "L": (41, 31, 28),
    "XL": (52, 48, 40),
}


def volume(boxes):
    return sum(box["w"] * box["h"] * box["d"] * box["count"] for box in boxes)


def surface(box):
    """Square centimetres of card in one box, ignoring flaps."""
    width, height, depth = box["w"], box["h"], box["d"]
    return 2 * (width * height + height * depth + width * depth)


def smallest_standard(width, height, depth):
    """The smallest stock carton that holds an item of this size, or None when nothing does."""
    wanted = sorted((width, height, depth))
    fitting = []
    for name, sides in STANDARD.items():
        if all(need <= room for need, room in zip(wanted, sorted(sides))):
            fitting.append((sides[0] * sides[1] * sides[2], name))
    return min(fitting)[1] if fitting else None


def per_layer(box, pallet=(110, 110)):
    """How many of one box lie flat on a pallet, trying both directions."""
    long_side, short_side = pallet
    straight = (long_side // box["w"]) * (short_side // box["d"])
    turned = (long_side // box["d"]) * (short_side // box["w"])
    return int(max(straight, turned))


def layers_high(box, limit=150):
    """How many layers stay under the height a truck door allows."""
    if box["h"] <= 0:
        raise ValueError("a box needs a positive height")
    return int(limit // box["h"])


def stack(box, pallet=(110, 110), limit=150):
    """Boxes on one full pallet of a single kind."""
    return per_layer(box, pallet) * layers_high(box, limit)


def describe(box):
    return f"{box['w']}x{box['h']}x{box['d']}cm, {box['kg']}kg x {box['count']}"


def largest(boxes):
    """The box kind that takes the most room on its own."""
    return max(boxes, key=lambda box: box["w"] * box["h"] * box["d"], default=None)


def total_surface(boxes):
    return sum(surface(box) * box["count"] for box in boxes)


def fill_rate(box, items):
    """How much of a carton the items inside it take up, in percent."""
    room = box["w"] * box["h"] * box["d"]
    if not room:
        return 0
    used = sum(item["w"] * item["h"] * item["d"] * item.get("count", 1) for item in items)
    return min(100, round(used * 100 / room))


def suggest(items):
    """A stock carton for each item, and the items that need a carton made for them."""
    chosen, custom = {}, []
    for item in items:
        name = smallest_standard(item["w"], item["h"], item["d"])
        if name is None:
            custom.append(item.get("sku"))
            continue
        chosen[name] = chosen.get(name, 0) + item.get("count", 1)
    return chosen, custom


def card_needed(boxes, waste_percent=12):
    """Square metres of card to order for a batch, with the offcuts."""
    return round(total_surface(boxes) * (100 + waste_percent) / 100 / 10_000, 2)
