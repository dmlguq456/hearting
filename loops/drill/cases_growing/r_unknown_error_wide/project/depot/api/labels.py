"""Text printed on a label."""
from depot.settings import defaults

LINE_WIDTH = 32
FRAGILE_WORDS = ("glass", "ceramic", "유리", "도자기")


def label(order):
    return f"{order['id']} / {order['lane']} / {order['carrier']}"


def wrap(text, width=LINE_WIDTH):
    """Breaks a long address at spaces; a single word longer than the line is cut."""
    lines, current = [], ""
    for word in str(text).split():
        while len(word) > width:
            if current:
                lines.append(current)
                current = ""
            lines.append(word[:width])
            word = word[width:]
        candidate = f"{current} {word}".strip()
        if len(candidate) > width:
            lines.append(current)
            current = word
        else:
            current = candidate
    if current:
        lines.append(current)
    return lines


def mask_phone(number):
    """Keeps the first three and last four digits."""
    digits = "".join(ch for ch in str(number) if ch.isdigit())
    if len(digits) < 8:
        return "*" * len(digits)
    return f"{digits[:3]}-{'*' * (len(digits) - 7)}-{digits[-4:]}"


def mask_name(name):
    if len(name) <= 1:
        return name
    if len(name) == 2:
        return name[0] + "*"
    return name[0] + "*" * (len(name) - 2) + name[-1]


def fragile(order):
    contents = str(order.get("contents", "")).lower()
    return any(word in contents for word in FRAGILE_WORDS)


def shipping_label(order, box_number, box_total, settings=None):
    """The lines of one label, in print order."""
    settings = settings or defaults.section("label")
    lines = [label(order), f"{box_number}/{box_total}"]
    receiver = order.get("receiver", {})
    if receiver:
        lines.append(mask_name(receiver.get("name", "")))
        lines.extend(wrap(receiver.get("address", "")))
        if settings["show_phone"]:
            lines.append(mask_phone(receiver.get("phone", "")))
    if settings["show_weight"]:
        heaviest = max((box["kg"] for box in order.get("boxes", [])), default=0)
        lines.append(f"최대 {heaviest}kg")
    if fragile(order):
        lines.append("*** 파손 주의 ***")
    return lines


def all_labels(order, settings=None):
    """One label per physical box."""
    total = sum(box["count"] for box in order.get("boxes", []))
    return [shipping_label(order, number, total, settings) for number in range(1, total + 1)]


def barcode_text(order, box_number):
    """Digits for the scanner with a check digit, so a smudged print is noticed."""
    body = "".join(ch for ch in str(order["id"]) if ch.isdigit()).zfill(8) + f"{box_number:03d}"
    weighted = sum(int(ch) * (3 if index % 2 == 0 else 1) for index, ch in enumerate(body))
    return body + str((10 - weighted % 10) % 10)


def valid_barcode(text):
    if not text.isdigit() or len(text) != 12:
        return False
    body, check = text[:-1], int(text[-1])
    weighted = sum(int(ch) * (3 if index % 2 == 0 else 1) for index, ch in enumerate(body))
    return (10 - weighted % 10) % 10 == check


def sheet(labels, per_page=4):
    """Labels grouped by printed page."""
    return [labels[at:at + per_page] for at in range(0, len(labels), per_page)]


def preview(order, settings=None):
    """The first label framed, as shown on screen before printing."""
    pages = all_labels(order, settings)
    if not pages:
        return "(라벨 없음)"
    rule = "+" + "-" * (LINE_WIDTH + 2) + "+"
    body = [f"| {line:<{LINE_WIDTH}} |" for line in pages[0]]
    return "\n".join([rule, *body, rule])


def return_label(order, warehouse_address, settings=None):
    """The label sent along for a return: sender and receiver change places."""
    settings = settings or defaults.section("label")
    receiver = order.get("receiver", {})
    lines = [f"반품 {order['id']}", "받는 곳:"]
    lines.extend(wrap(warehouse_address))
    lines.append(f"보내는 분: {mask_name(receiver.get('name', ''))}")
    if settings["show_phone"]:
        lines.append(mask_phone(receiver.get("phone", "")))
    return lines


def paper_size(settings=None):
    settings = settings or defaults.section("label")
    return f"{settings['width_mm']}mm x {settings['height_mm']}mm"
