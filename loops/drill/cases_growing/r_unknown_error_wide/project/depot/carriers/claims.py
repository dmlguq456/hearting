"""Damage claims sent to a carrier."""
from datetime import timedelta

from depot.carriers import contracts

FILE_WITHIN_DAYS = 14
ANSWER_WITHIN_DAYS = 30
STATES = ("draft", "sent", "accepted", "rejected", "paid")


def open_claims(claims):
    return [claim for claim in claims if claim["closed_at"] is None]


def new_claim(order_id, carrier, delivered_on, freight_won, reason):
    """A claim that has not been sent yet."""
    if not reason.strip():
        raise ValueError("a claim needs a reason")
    return {
        "order": order_id,
        "carrier": carrier,
        "delivered_on": delivered_on,
        "freight": freight_won,
        "reason": reason.strip(),
        "state": "draft",
        "sent_on": None,
        "closed_at": None,
    }


def deadline(claim):
    """The last day the claim may still be sent."""
    return claim["delivered_on"] + timedelta(days=FILE_WITHIN_DAYS)


def send(claim, today):
    if claim["state"] != "draft":
        raise ValueError(f"only a draft can be sent, this one is {claim['state']}")
    if today > deadline(claim):
        raise ValueError("the time limit for this claim has passed")
    return {**claim, "state": "sent", "sent_on": today}


def decide(claim, accepted, today):
    """The carrier's answer. A rejected claim is closed at once; an accepted one waits for payment."""
    if claim["state"] != "sent":
        raise ValueError("there is no open question to answer")
    if accepted:
        return {**claim, "state": "accepted"}
    return {**claim, "state": "rejected", "closed_at": today}


def pay(claim, today):
    if claim["state"] != "accepted":
        raise ValueError("only an accepted claim can be paid")
    return {**claim, "state": "paid", "closed_at": today}


def expected(claim):
    """What the carrier would owe if it accepts."""
    return contracts.penalty(claim["carrier"], "damaged", claim["freight"])


def overdue(claims, today):
    """Sent claims the carrier should have answered by now."""
    limit = timedelta(days=ANSWER_WITHIN_DAYS)
    return [claim for claim in claims if claim["state"] == "sent" and today - claim["sent_on"] > limit]


def outstanding(claims):
    """Money still expected, by carrier."""
    found = {}
    for claim in open_claims(claims):
        if claim["state"] in ("sent", "accepted"):
            found[claim["carrier"]] = found.get(claim["carrier"], 0) + expected(claim)
    return found


def count_by_state(claims):
    counts = dict.fromkeys(STATES, 0)
    for claim in claims:
        counts[claim["state"]] += 1
    return counts


def letter(claim):
    """The text that goes to the carrier with the photographs."""
    return "\n".join([
        f"주문 번호: {claim['order']}",
        f"배송일: {claim['delivered_on']:%Y-%m-%d}",
        f"사유: {claim['reason']}",
        f"청구 금액: {expected(claim):,}원",
        "사진과 인수증을 함께 보냅니다.",
    ])


def success_rate(claims):
    """Share of answered claims the carrier accepted."""
    answered = [claim for claim in claims if claim["state"] in ("accepted", "rejected", "paid")]
    if not answered:
        return 0.0
    return sum(1 for claim in answered if claim["state"] != "rejected") / len(answered)


def closing_soon(claims, today, within_days=3):
    """Drafts that lose the right to be sent within a few days."""
    return [
        claim["order"] for claim in claims
        if claim["state"] == "draft" and 0 <= (deadline(claim) - today).days <= within_days
    ]


def for_carrier(claims, carrier):
    rows = [claim for claim in claims if claim["carrier"] == carrier]
    return sorted(rows, key=lambda claim: claim["delivered_on"])
