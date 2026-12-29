"""Terms signed with each carrier."""
from datetime import date

TERMS = {
    "hanul": {"divisor": 6000, "cutoff": "17:00"},
    "badaro": {"divisor": 5000, "cutoff": "15:30"},
    "sandeul": {"divisor": 5500, "cutoff": "14:00", "insured": True},
}

CONTACTS = {
    "hanul": "영업 2팀 윤 과장",
    "badaro": "터미널 접수 창구",
    "sandeul": "산들 법인 상담",
}

EXPIRES = {
    "hanul": date(2028, 3, 31),
    "badaro": date(2027, 12, 31),
    "sandeul": date(2027, 6, 30),
}

# Earlier contracts, kept for disputes about old invoices. Nothing prices new orders from these.
SUPERSEDED = {
    "hanul-2024": {"divisor": 5000, "cutoff": "16:00", "until": date(2025, 3, 31)},
    "badaro-2024": {"divisor": 5000, "cutoff": "15:00", "until": date(2025, 12, 31)},
}

PENALTIES = {
    "hanul": {"late_percent": 10, "damaged_percent": 100, "cap_won": 500_000},
    "badaro": {"late_percent": 5, "damaged_percent": 80, "cap_won": 300_000},
    "sandeul": {"late_percent": 15, "damaged_percent": 100, "cap_won": 1_000_000},
}


def superseded_for(carrier):
    """Old versions of one carrier's contract, newest first."""
    rows = [(terms["until"], name, terms) for name, terms in SUPERSEDED.items() if name.startswith(f"{carrier}-")]
    return [{"name": name, **terms} for _, name, terms in sorted(rows, reverse=True)]


def in_force_on(carrier, day):
    """The terms that priced an order booked on a given day, for reopening an old invoice."""
    for old in reversed(superseded_for(carrier)):
        if day <= old["until"]:
            return {key: value for key, value in old.items() if key not in ("name", "until")}
    return dict(TERMS.get(carrier, {}))


def penalty(carrier, kind, freight_won):
    """What the carrier owes back for a late or damaged delivery, limited by its cap."""
    rule = PENALTIES.get(carrier)
    if rule is None:
        return 0
    if kind == "late":
        owed = freight_won * rule["late_percent"] // 100
    elif kind == "damaged":
        owed = freight_won * rule["damaged_percent"] // 100
    else:
        raise ValueError(f"unknown kind of penalty: {kind}")
    return min(owed, rule["cap_won"])


def expiring_text(today, within_days=90):
    """The reminder the purchasing desk receives before a contract runs out."""
    lines = []
    for name, ends in sorted(EXPIRES.items(), key=lambda item: item[1]):
        left = (ends - today).days
        if left > within_days:
            continue
        who = CONTACTS.get(name, "담당자 미지정")
        state = "만료됨" if left < 0 else f"{left}일 남음"
        lines.append(f"{name}: {ends:%Y-%m-%d} ({state}) — {who}")
    return "\n".join(lines)


def penalty_table():
    """The penalty rules as rows, for the contract binder."""
    rows = []
    for name, rule in sorted(PENALTIES.items()):
        rows.append((name, rule["late_percent"], rule["damaged_percent"], rule["cap_won"]))
    return rows


def strictest_late():
    """The carrier that pays the most when it is late."""
    return max(sorted(PENALTIES), key=lambda name: PENALTIES[name]["late_percent"])
