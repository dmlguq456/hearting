"""Reads an order file into the shape the rest of the depot uses."""
import json
from pathlib import Path

SUFFIX = ".json"


def load(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    data.setdefault("boxes", [])
    return data


def load_folder(folder):
    """Every order file in a folder, by file name, so that a day's intake is read in the order it arrived."""
    found = []
    for path in sorted(Path(folder).glob(f"*{SUFFIX}")):
        found.append(load(path))
    return found


def save(order, folder):
    """Writes an order back under its own number. The folder is made when it is not there yet."""
    number = order.get("id")
    if not number:
        raise ValueError("an order without a number cannot be saved")
    target = Path(folder) / f"{number}{SUFFIX}"
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(order, ensure_ascii=False, indent=1, sort_keys=True)
    target.write_text(text + "\n", encoding="utf-8")
    return target


def number_after(existing):
    """The next four-digit order number after the ones already used."""
    used = [int(value) for value in existing if str(value).isdigit()]
    return f"{max(used, default=0) + 1:04d}"


def box_count(order):
    return sum(box["count"] for box in order["boxes"])


def amend(order, changes):
    """A copy of the order with some fields replaced. The number never changes once it is given out."""
    if "id" in changes and changes["id"] != order.get("id"):
        raise ValueError("the order number cannot be changed")
    updated = dict(order)
    updated.update(changes)
    return updated


def add_box(order, width, height, depth, kg, count=1):
    """A copy of the order with one more kind of box."""
    if min(width, height, depth) <= 0 or kg < 0 or count <= 0:
        raise ValueError("a box needs positive sides and count")
    box = {"w": width, "h": height, "d": depth, "kg": kg, "count": count}
    return {**order, "boxes": [*order["boxes"], box]}


def drop_box(order, position):
    """A copy of the order without the box kind at this position."""
    boxes = list(order["boxes"])
    if not 0 <= position < len(boxes):
        raise IndexError(f"no box at position {position}")
    del boxes[position]
    return {**order, "boxes": boxes}


def by_carrier(orders):
    """Orders grouped by the carrier that will take them."""
    groups = {}
    for order in orders:
        groups.setdefault(order.get("carrier", "unassigned"), []).append(order)
    return groups


def open_orders(orders):
    """Those not yet shipped and not cancelled."""
    return [order for order in orders if not order.get("shipped_on") and not order.get("cancelled")]


def search(orders, text):
    """Orders whose number, customer or address contains the text, for the phone desk."""
    needle = str(text).strip().lower()
    if not needle:
        return []
    found = []
    for order in orders:
        address = order.get("receiver", {}).get("address", "")
        haystack = " ".join(str(part) for part in (order.get("id"), order.get("customer"), address))
        if needle in haystack.lower():
            found.append(order)
    return found


def cancel(order, day, reason=""):
    """A parcel already on the road cannot be cancelled, only returned."""
    if order.get("shipped_on"):
        raise ValueError(f"order {order.get('id')} has already left")
    return {**order, "cancelled": day, "cancel_reason": reason}
