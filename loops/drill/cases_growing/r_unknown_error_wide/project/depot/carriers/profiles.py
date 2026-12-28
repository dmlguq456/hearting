"""A carrier's terms: what holds for every carrier, and what its own contract says."""
from dataclasses import asdict, dataclass

from depot.carriers import contracts
from depot.settings import defaults, layers

REQUIRED = ("divisor", "cutoff")
DIVISOR_RANGE = (3000, 7000)


@dataclass(frozen=True)
class Profile:
    """The terms of one carrier in the shape the booking screen shows."""

    name: str
    divisor: int
    cutoff: str
    insured: bool
    contact: str = ""


def load(name):
    """The terms in force for a carrier: the depot's general ones, then the ones signed with it."""
    return layers.merge(defaults.CARRIER, contracts.TERMS.get(name, {}))


def names():
    return tuple(contracts.TERMS)


def profile(name):
    """The terms as a record, with the contact from the contract book."""
    terms = load(name)
    return Profile(
        name=name,
        divisor=terms["divisor"],
        cutoff=terms["cutoff"],
        insured=bool(terms.get("insured")),
        contact=contracts.CONTACTS.get(name, ""),
    )


def every():
    return [profile(name) for name in sorted(names())]


def export():
    """Plain dictionaries for the spreadsheet of carrier terms."""
    return [asdict(row) for row in every()]


def problems(name):
    """What is wrong with a contract as written, before it is put into use."""
    signed = contracts.TERMS.get(name)
    if signed is None:
        return [f"{name}: 계약이 없습니다"]
    found = []
    for key in REQUIRED:
        if key not in signed:
            found.append(f"{name}: {key} 항목이 계약에 없습니다")
    low, high = DIVISOR_RANGE
    value = signed.get("divisor")
    if value is not None and not low <= value <= high:
        found.append(f"{name}: 부피 기준 {value}은 보통 범위 밖입니다")
    cutoff = signed.get("cutoff", "")
    if cutoff and (len(cutoff) != 5 or cutoff[2] != ":"):
        found.append(f"{name}: 마감 시각 형식이 다릅니다")
    return found


def audit():
    """Problems across every contract, for the monthly review."""
    found = []
    for name in sorted(names()):
        found.extend(problems(name))
    return found


def own_terms(name):
    """Only what the carrier's contract says, without the general conditions."""
    return dict(contracts.TERMS.get(name, {}))


def renewal_due(today, within_days=60):
    """Contracts ending soon, soonest first."""
    due = []
    for name, ends in contracts.EXPIRES.items():
        left = (ends - today).days
        if 0 <= left <= within_days:
            due.append((left, name))
    return [name for _, name in sorted(due)]


def lapsed(today):
    """Contracts past their end date that are still listed as in force."""
    return sorted(name for name, ends in contracts.EXPIRES.items() if ends < today and name in contracts.TERMS)


def describe(name):
    record = profile(name)
    cover = "보험 포함" if record.insured else "보험 별도"
    who = f", 담당 {record.contact}" if record.contact else ""
    return f"{record.name} — 부피 {record.divisor}, 마감 {record.cutoff}, {cover}{who}"


def missing_contacts():
    """Carriers under contract that the contract book has no person for."""
    return sorted(name for name in names() if not contracts.CONTACTS.get(name))


def with_cutoff_after(stamp):
    """Carriers that still pick up later than the given time of day."""
    return [row.name for row in every() if row.cutoff > stamp]


def as_table():
    """Fixed-width text for printing the carrier terms next to the dispatch desk."""
    rows = every()
    if not rows:
        return "계약된 운송사가 없습니다."
    width = max(len(row.name) for row in rows)
    text = [f"{'운송사'.ljust(width)}  부피기준  마감   보험"]
    for row in rows:
        text.append(f"{row.name.ljust(width)}  {row.divisor:>8}  {row.cutoff}  {'포함' if row.insured else '별도'}")
    return "\n".join(text)


def history(name):
    """Earlier versions of a carrier's contract followed by the current one."""
    rows = list(reversed(contracts.superseded_for(name)))
    current = own_terms(name)
    if current:
        rows.append({"name": name, **current})
    return rows


def raised_since(name):
    """Whether the divisor went up compared with the oldest contract on file."""
    rows = history(name)
    if len(rows) < 2:
        return False
    return rows[-1]["divisor"] > rows[0]["divisor"]
