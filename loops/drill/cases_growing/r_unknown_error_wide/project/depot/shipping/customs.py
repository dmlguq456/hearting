"""What an export needs."""

DECLARE_ABOVE = 1_000_000
RESTRICTED = {"battery": "위험물 신고서", "liquid": "성분표", "food": "검역 증명서"}
EMBARGOED = ("KP",)
DUTY_PERCENT = {"clothing": 13, "electronics": 8, "cosmetics": 6, "other": 10}


def papers(value, abroad):
    return ["declaration", "packing list"] if abroad and value > 1_000_000 else []


def needed_for(shipment):
    """Every document a shipment needs before it can be booked, in the order the broker asks for them."""
    if not shipment.get("abroad"):
        return []
    found = ["commercial invoice"]
    found.extend(papers(shipment.get("value", 0), True))
    for trait in shipment.get("traits", []):
        if trait in RESTRICTED:
            found.append(RESTRICTED[trait])
    if shipment.get("preferential"):
        found.append("원산지 증명서")
    return found


def blocked(shipment):
    """Why a shipment may not leave the country at all, or an empty string."""
    country = str(shipment.get("country", "")).upper()
    if country in EMBARGOED:
        return f"수출 금지 국가: {country}"
    if shipment.get("abroad") and not country:
        return "도착 국가가 없습니다"
    return ""


def duty_estimate(items):
    """A rough figure for the customer; the authority decides the real one."""
    total = 0
    for item in items:
        percent = DUTY_PERCENT.get(item.get("category"), DUTY_PERCENT["other"])
        total += item["value"] * percent // 100
    return total


def declared_value(items):
    return sum(item["value"] * item.get("quantity", 1) for item in items)


def missing(shipment, attached):
    """Documents still to be uploaded."""
    have = set(attached)
    return [name for name in needed_for(shipment) if name not in have]


def checklist(shipment, attached):
    """A tick list for the clerk."""
    have = set(attached)
    rows = []
    for name in needed_for(shipment):
        mark = "[x]" if name in have else "[ ]"
        rows.append(f"{mark} {name}")
    return "\n".join(rows) if rows else "필요한 서류 없음"


def ready(shipment, attached):
    return not blocked(shipment) and not missing(shipment, attached)


def commodity_lines(items, width=30):
    """The goods description block of the commercial invoice."""
    lines = []
    for number, item in enumerate(items, start=1):
        name = item.get("name", "goods")[:width]
        quantity = item.get("quantity", 1)
        lines.append(f"{number:>2}. {name:<{width}} x{quantity} @ {item['value']:,}")
    return lines


def packing_list(shipment, boxes):
    """The list of packages that travels with the goods."""
    lines = [f"Packing list {shipment.get('reference', '-')}"]
    total_kg = 0.0
    for number, box in enumerate(boxes, start=1):
        total_kg += box["kg"] * box["count"]
        lines.append(f"{number:>2}. {box['w']}x{box['h']}x{box['d']}cm  {box['kg']}kg  x{box['count']}")
    lines.append(f"Gross weight {total_kg:.1f}kg in {sum(box['count'] for box in boxes)} packages")
    return "\n".join(lines)


def currency_note(value, rate, code="USD"):
    """The declared value in the buyer's currency, for information only."""
    if rate <= 0:
        raise ValueError("a rate must be positive")
    return f"{value:,} KRW (approx. {value / rate:,.2f} {code})"


def broker_mail(shipment, attached):
    """What the customs broker is asked for."""
    lacking = missing(shipment, attached)
    if not lacking:
        return "모든 서류가 첨부되었습니다. 진행 부탁드립니다."
    return "아래 서류를 곧 보내겠습니다.\n" + "\n".join(f"- {name}" for name in lacking)
