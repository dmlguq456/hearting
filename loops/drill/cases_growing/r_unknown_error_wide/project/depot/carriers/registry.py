"""The one place the rest of the depot asks about a carrier."""
from depot.carriers import profiles

FALLBACK_DIVISOR = 5000
FALLBACK_CUTOFF = "16:00"
ALIASES = {
    "hanul-express": "hanul",
    "한울": "hanul",
    "badaro-logis": "badaro",
    "바다로": "badaro",
}


def canonical(name):
    """The carrier's short name, however the order writes it."""
    key = str(name).strip().lower()
    return ALIASES.get(key, key)


def divisor(name):
    """Cubic centimetres the carrier counts as one kilogram."""
    terms = profiles.load(canonical(name))
    return terms.get("divisor") or FALLBACK_DIVISOR


def cutoff(name):
    """The latest time of day an order still leaves the same day."""
    terms = profiles.load(canonical(name))
    return terms.get("cutoff") or FALLBACK_CUTOFF


def insured(name):
    """Whether the carrier's terms include cover without an extra charge."""
    return bool(profiles.load(canonical(name)).get("insured"))


def known(name):
    return canonical(name) in profiles.names()


def names():
    """Every carrier the depot has a contract with."""
    return sorted(profiles.names())


def describe(name):
    """A one-line card for the booking screen."""
    short = canonical(name)
    if not known(short):
        return f"{name}: 계약 없음 (기본 조건 적용)"
    return f"{short}: 부피 기준 {divisor(short)}, 당일 마감 {cutoff(short)}"


def table():
    """Terms of every contracted carrier side by side."""
    rows = []
    for name in names():
        rows.append({
            "carrier": name,
            "divisor": divisor(name),
            "cutoff": cutoff(name),
            "insured": insured(name),
        })
    return rows


def earliest_cutoff():
    """The time by which every carrier can still be booked for today."""
    times = [cutoff(name) for name in names()]
    return min(times) if times else FALLBACK_CUTOFF


def latest_cutoff():
    times = [cutoff(name) for name in names()]
    return max(times) if times else FALLBACK_CUTOFF


def open_now(now):
    """Carriers that can still take a parcel at this time of day."""
    stamp = now.strftime("%H:%M")
    return [name for name in names() if stamp <= cutoff(name)]


def preferred(order, weights):
    """The carrier with the lowest volumetric weight for this order, ties going to the later cutoff.

    `weights` maps a carrier to the weight it would bill, computed by the caller so that the registry
    does not need to know how parcels are measured.
    """
    candidates = [name for name in names() if name in weights]
    if not candidates:
        return order.get("carrier")
    return min(candidates, key=lambda name: (weights[name], cutoff(name) < "16:00", name))


def check(order):
    """Problems with the carrier named on an order, in words for the clerk."""
    name = order.get("carrier")
    if not name:
        return ["운송사가 지정되지 않았습니다"]
    if not known(name):
        return [f"알 수 없는 운송사: {name}"]
    return []


def booking_note(order, now):
    """The sentence the clerk reads out after taking a booking."""
    name = canonical(order.get("carrier", ""))
    if not known(name):
        return "운송사를 먼저 확인해 주세요."
    if now.strftime("%H:%M") <= cutoff(name):
        return f"{name}: 오늘 {cutoff(name)} 마감 전이라 당일 출고됩니다."
    return f"{name}: 마감이 지나 다음 영업일에 출고됩니다."


def divisors():
    """Every contracted carrier with the divisor it uses, for the rate comparison screen."""
    return {name: divisor(name) for name in names()}


def with_cover():
    """Carriers whose terms include insurance."""
    return [name for name in names() if insured(name)]


def alternatives(name):
    """The other carriers, offered when the chosen one cannot take the parcel."""
    short = canonical(name)
    return [other for other in names() if other != short]


def aliases_of(name):
    """Every spelling that resolves to one carrier."""
    short = canonical(name)
    return sorted(alias for alias, target in ALIASES.items() if target == short)


def cutoffs():
    """Every contracted carrier with its cutoff, earliest first."""
    return sorted(((name, cutoff(name)) for name in names()), key=lambda item: (item[1], item[0]))
