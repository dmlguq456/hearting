"""Credit notes against an invoice."""
from datetime import timedelta

from depot.billing import tax
from depot.money import won

REASONS = {
    "damaged": "파손",
    "lost": "분실",
    "late": "배송 지연",
    "overcharge": "과다 청구",
    "goodwill": "서비스 차원",
}
APPROVAL_ABOVE = 100_000
VALID_DAYS = 365


def note(invoice_total, returned):
    return min(invoice_total, sum(item["refund"] for item in returned))


def issue(number, invoice_number, amount_won, reason, issued):
    """A credit note. It can never be negative or without a reason the books know."""
    if reason not in REASONS:
        raise ValueError(f"unknown reason for a credit note: {reason}")
    if amount_won <= 0:
        raise ValueError("a credit note must be for a positive amount")
    return {
        "number": number,
        "invoice": invoice_number,
        "amount": amount_won,
        "vat": tax.included_vat(amount_won),
        "reason": reason,
        "issued": issued,
        "used": 0,
        "approved": amount_won <= APPROVAL_ABOVE,
    }


def approve(credit, by):
    """A second person signs a large note."""
    if credit["approved"]:
        return credit
    if not by:
        raise ValueError("an approver is needed")
    return {**credit, "approved": True, "approved_by": by}


def expires(credit):
    return credit["issued"] + timedelta(days=VALID_DAYS)


def remaining(credit):
    return credit["amount"] - credit["used"]


def usable(credit, today):
    """Approved, not used up and not past its date."""
    return credit["approved"] and remaining(credit) > 0 and today <= expires(credit)


def apply(credit, invoice_total, today):
    """Sets a note against a new invoice and returns what is still to pay and the note afterwards."""
    if not usable(credit, today):
        return invoice_total, credit
    taken = min(remaining(credit), invoice_total)
    return invoice_total - taken, {**credit, "used": credit["used"] + taken}


def apply_all(credits, invoice_total, today):
    """Several notes, the one that runs out first being used first."""
    left, updated = invoice_total, []
    for credit in sorted(credits, key=expires):
        left, after = apply(credit, left, today)
        updated.append(after)
    return left, updated


def balance(credits, today):
    """What a customer still holds in notes."""
    return sum(remaining(credit) for credit in credits if usable(credit, today))


def by_reason(credits):
    """Totals for the monthly report on why money went back."""
    totals = {}
    for credit in credits:
        label = REASONS[credit["reason"]]
        totals[label] = totals.get(label, 0) + credit["amount"]
    return dict(sorted(totals.items(), key=lambda item: -item[1]))


def pending(credits):
    """Notes waiting for a second signature, largest first."""
    waiting = [credit for credit in credits if not credit["approved"]]
    return sorted(waiting, key=lambda credit: -credit["amount"])


def document(credit):
    """The printed note."""
    lines = [
        f"대변 전표 {credit['number']}",
        f"원 청구서: {credit['invoice']}",
        f"사유: {REASONS[credit['reason']]}",
        f"금액: {won.show(credit['amount'])} (부가세 {won.show(credit['vat'])} 포함)",
        f"발행일: {credit['issued']:%Y-%m-%d}, 유효: {expires(credit):%Y-%m-%d}까지",
    ]
    if credit.get("approved_by"):
        lines.append(f"승인: {credit['approved_by']}")
    return "\n".join(lines)


def expiring(credits, today, within_days=30):
    """Notes a customer should be reminded to use."""
    limit = today + timedelta(days=within_days)
    return [credit["number"] for credit in credits if usable(credit, today) and expires(credit) <= limit]


def void(credit, why):
    """A note issued by mistake is kept on file but can no longer be used."""
    if credit["used"]:
        raise ValueError("a note that has been used cannot be voided")
    return {**credit, "approved": False, "amount": 0, "vat": 0, "voided": why}
