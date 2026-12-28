"""Value added tax on services."""

RATE_PERCENT = 10
EXEMPT_CODES = {"export", "diplomatic"}


def vat(amount):
    return amount // 10


def with_vat(amount):
    """A net amount grossed up."""
    return amount + vat(amount)


def included_vat(gross):
    """The tax already contained in a gross amount, rounded down as the tax office does."""
    return gross * RATE_PERCENT // (100 + RATE_PERCENT)


def net(gross):
    return gross - included_vat(gross)


def is_exempt(customer):
    """Exports and diplomatic customers are billed without tax, with a certificate on file."""
    return customer.get("tax_code") in EXEMPT_CODES and bool(customer.get("certificate"))


def for_customer(amount, customer):
    if is_exempt(customer):
        return 0
    return vat(amount)


def invoice_figures(amount, customer):
    """Supply value, tax and total as the electronic invoice wants them."""
    tax_part = for_customer(amount, customer)
    return {"supply": amount, "vat": tax_part, "total": amount + tax_part}


def quarter_of(day):
    return (day.month - 1) // 3 + 1


def filing_due(year, quarter):
    """The 25th of the month after the quarter ends."""
    if quarter not in (1, 2, 3, 4):
        raise ValueError("a year has four quarters")
    month = quarter * 3 + 1
    if month > 12:
        return (year + 1, 1, 25)
    return (year, month, 25)


def quarterly(invoices, year, quarter):
    """Supply value and tax of everything issued in one quarter."""
    supply = tax_total = exempt = 0
    for row in invoices:
        issued = row["issued"]
        if issued.year != year or quarter_of(issued) != quarter:
            continue
        if row.get("exempt"):
            exempt += row["supply"]
        else:
            supply += row["supply"]
            tax_total += row["vat"]
    return {"supply": supply, "vat": tax_total, "exempt": exempt}


def mismatches(invoices):
    """Invoices whose stated tax is off by more than a won from what the rate gives."""
    found = []
    for row in invoices:
        expected = 0 if row.get("exempt") else vat(row["supply"])
        if abs(row["vat"] - expected) > 1:
            found.append((row["number"], row["vat"], expected))
    return found


def registration_number_ok(number):
    """The check digit of a ten-digit business registration number."""
    digits = [int(ch) for ch in str(number) if ch.isdigit()]
    if len(digits) != 10:
        return False
    weights = (1, 3, 7, 1, 3, 7, 1, 3, 5)
    total = sum(digit * weight for digit, weight in zip(digits, weights))
    total += digits[8] * 5 // 10
    return (10 - total % 10) % 10 == digits[9]


def format_registration(number):
    digits = "".join(ch for ch in str(number) if ch.isdigit())
    if len(digits) != 10:
        return str(number)
    return f"{digits[:3]}-{digits[3:5]}-{digits[5:]}"


def split_supply(gross, exempt_part=0):
    """A mixed invoice: the exempt part carries no tax, the rest is taken apart."""
    if not 0 <= exempt_part <= gross:
        raise ValueError("the exempt part cannot be larger than the whole")
    taxed = gross - exempt_part
    return {"supply": net(taxed), "vat": included_vat(taxed), "exempt": exempt_part}


def certificate_expired(customer, today):
    """An exemption is only good while the certificate is."""
    expires = customer.get("certificate_until")
    return expires is not None and expires < today


def yearly(invoices, year):
    """The four quarters and their sum."""
    rows = [quarterly(invoices, year, quarter) for quarter in (1, 2, 3, 4)]
    total = {key: sum(row[key] for row in rows) for key in ("supply", "vat", "exempt")}
    return rows, total
