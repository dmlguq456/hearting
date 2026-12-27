"""Checks an order before it is taken."""
from depot.carriers import registry
from depot.shipping import parcel, tariff

REQUIRED = ("id", "lane", "carrier", "boxes")
BOX_FIELDS = ("w", "h", "d", "kg", "count")
LONGEST_SIDE_CM = 250
HEAVIEST_BOX_KG = 100


def problems(order):
    return [field for field in ("id", "lane", "carrier", "boxes") if field not in order]


def box_problems(box, position):
    """What is wrong with one box row, in words the person typing it can act on."""
    name = f"{position}번 상자"
    missing = [field for field in BOX_FIELDS if field not in box]
    if missing:
        return [f"{name}: {', '.join(missing)} 값이 없습니다"]
    found = []
    for field in ("w", "h", "d"):
        if box[field] <= 0:
            found.append(f"{name}: {field}는 0보다 커야 합니다")
        elif box[field] > LONGEST_SIDE_CM:
            found.append(f"{name}: 한 변은 {LONGEST_SIDE_CM}cm를 넘을 수 없습니다")
    if box["kg"] < 0:
        found.append(f"{name}: 무게가 음수입니다")
    elif box["kg"] > HEAVIEST_BOX_KG:
        found.append(f"{name}: {HEAVIEST_BOX_KG}kg을 넘는 상자는 받지 않습니다")
    if box["count"] != int(box["count"]) or box["count"] <= 0:
        found.append(f"{name}: 수량은 1 이상의 정수여야 합니다")
    return found


def lane_problems(order):
    lane = order.get("lane")
    if lane not in tariff.lanes():
        return [f"알 수 없는 구간: {lane}"]
    return []


def full(order):
    """Every complaint about an order, missing fields first. An empty list means it can be taken."""
    missing = problems(order)
    if missing:
        return [f"{field} 항목이 없습니다" for field in missing]
    found = []
    if not order["boxes"]:
        found.append("상자가 하나도 없습니다")
    for position, box in enumerate(order["boxes"], start=1):
        found.extend(box_problems(box, position))
    found.extend(lane_problems(order))
    found.extend(registry.check(order))
    return found


def acceptable(order):
    return not full(order)


def warnings(order):
    """Things that do not stop an order but that the clerk should mention."""
    found = []
    if problems(order) or any(box_problems(box, 1) for box in order["boxes"]):
        return found
    if parcel.too_heavy(order):
        found.append("혼자 들 수 없는 상자가 있습니다")
    if parcel.refused(order):
        found.append("택배 규격을 넘는 상자는 화물로 접수됩니다")
    if not order.get("receiver"):
        found.append("받는 분 정보가 아직 없습니다")
    return found


def triage(orders):
    """Splits a batch into accepted and returned orders, keeping the reasons with the latter."""
    accepted, returned = [], []
    for order in orders:
        reasons = full(order)
        if reasons:
            returned.append((order.get("id"), reasons))
        else:
            accepted.append(order)
    return accepted, returned


def receiver_problems(receiver):
    """The address block of an order."""
    found = []
    for field, word in (("name", "이름"), ("address", "주소"), ("phone", "전화")):
        if not str(receiver.get(field, "")).strip():
            found.append(f"받는 분 {word}이 없습니다")
    phone = "".join(ch for ch in str(receiver.get("phone", "")) if ch.isdigit())
    if phone and not 9 <= len(phone) <= 11:
        found.append("전화번호 자릿수가 맞지 않습니다")
    postcode = str(receiver.get("postcode", ""))
    if postcode and (len(postcode) != 5 or not postcode.isdigit()):
        found.append("우편번호는 다섯 자리 숫자입니다")
    return found


def explain(order):
    """One paragraph for the reply mail."""
    reasons = full(order)
    if not reasons:
        return "접수되었습니다."
    lines = ["다음 내용을 확인해 주세요."]
    lines.extend(f"- {reason}" for reason in reasons)
    return "\n".join(lines)


def batch_report(orders):
    """The morning's intake at a glance."""
    accepted, returned = triage(orders)
    lines = [f"접수 가능 {len(accepted)}건, 반려 {len(returned)}건"]
    for number, reasons in returned:
        lines.append(f"  {number or '번호 없음'}: {reasons[0]}")
    return "\n".join(lines)
