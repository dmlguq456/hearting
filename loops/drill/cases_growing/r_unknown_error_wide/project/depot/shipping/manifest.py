"""The list a driver signs."""
from depot.shipping import boxes, parcel

COLUMNS = ("순번", "주문", "상자", "실중량", "비고")
ROWS_PER_PAGE = 20


def rows(orders):
    return [(order["id"], len(order["boxes"])) for order in orders]


def detailed(orders):
    """One row per order with its box count, scale weight and anything the driver should know."""
    found = []
    for number, order in enumerate(orders, start=1):
        notes = []
        if parcel.too_heavy(order):
            notes.append("중량물")
        if parcel.refused(order):
            notes.append("화물 규격")
        if order.get("collect"):
            notes.append("착불")
        found.append({
            "number": number,
            "order": order["id"],
            "boxes": parcel.count(order),
            "kg": round(parcel.actual(order), 1),
            "notes": ", ".join(notes),
        })
    return found


def totals(orders):
    """The figures at the foot of the sheet."""
    return {
        "orders": len(orders),
        "boxes": sum(parcel.count(order) for order in orders),
        "kg": round(sum(parcel.actual(order) for order in orders), 1),
        "litres": round(sum(boxes.volume(order["boxes"]) for order in orders) / 1000, 1),
    }


def pages(orders, per_page=ROWS_PER_PAGE):
    """The detailed rows cut into printable pages."""
    if per_page <= 0:
        raise ValueError("a page needs at least one row")
    all_rows = detailed(orders)
    return [all_rows[at:at + per_page] for at in range(0, len(all_rows), per_page)]


def render(orders, truck, day):
    """The sheet as text: heading, pages of rows, totals and a line to sign on."""
    text = [f"출고 목록 — {truck} ({day:%Y-%m-%d})"]
    for index, page in enumerate(pages(orders), start=1):
        text.append(f"[{index}쪽] " + " | ".join(COLUMNS))
        for row in page:
            text.append(f"{row['number']:>4} | {row['order']} | {row['boxes']} | {row['kg']} | {row['notes']}")
    foot = totals(orders)
    text.append(f"합계: {foot['orders']}건, {foot['boxes']}상자, {foot['kg']}kg")
    text.append("기사 서명: ________________")
    return "\n".join(text)


def missing(signed, expected):
    """Order numbers that were on the sheet but not ticked off, and ticks that match no order."""
    wanted = {order["id"] for order in expected}
    got = set(signed)
    return {"not_loaded": sorted(wanted - got), "unknown": sorted(got - wanted)}


def loading_order(orders, lane_sequence):
    """Last stop goes in first, so the orders are listed from the far end of the round."""
    place = {name: at for at, name in enumerate(lane_sequence)}
    return sorted(orders, key=lambda order: (-place.get(order.get("lane"), -1), order["id"]))


def by_truck(orders, assignments):
    """The orders of each truck. An order nobody assigned is listed under an empty name."""
    groups = {}
    for order in orders:
        groups.setdefault(assignments.get(order["id"], ""), []).append(order)
    return groups


def combined(orders, assignments, day):
    """Every truck's sheet, one after another, unassigned orders last."""
    sheets = []
    groups = by_truck(orders, assignments)
    for truck in sorted(groups, key=lambda name: (not name, name)):
        sheets.append(render(groups[truck], truck or "미배정", day))
    return "\n\n".join(sheets)


def csv_line(row):
    return ",".join(str(row[key]) for key in ("number", "order", "boxes", "kg"))


def handover_note(orders, driver):
    """The two lines the gate keeper files."""
    foot = totals(orders)
    return f"{driver} 기사 인수: {foot['orders']}건 {foot['boxes']}상자\n실중량 {foot['kg']}kg, 부피 {foot['litres']}L"


def reconcile(signed_sheets, expected):
    """Order numbers ticked on more than one sheet, and those on none."""
    seen = {}
    for sheet in signed_sheets:
        for number in sheet:
            seen[number] = seen.get(number, 0) + 1
    twice = sorted(number for number, times in seen.items() if times > 1)
    lost = sorted(order["id"] for order in expected if order["id"] not in seen)
    return {"twice": twice, "nowhere": lost}


def weight_ok(orders, truck_limit_kg):
    return totals(orders)["kg"] <= truck_limit_kg
