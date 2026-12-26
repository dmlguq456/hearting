"""Which way a customer is told."""
from depot.settings import defaults, layers

KNOWN = ("mail", "sms", "push", "post")
NEEDS = {"mail": "email", "sms": "phone", "push": "device", "post": "address"}
FALLBACK_ORDER = ("push", "sms", "mail", "post")


def pick(customer, settings):
    return customer.get("channel") or settings["channel"]


def settings_for(branch_overrides=None):
    """The notice settings a branch works with."""
    return layers.merge(defaults.section("notice"), branch_overrides or {})


def reachable(customer):
    """Channels for which the customer has given what is needed."""
    return [name for name in KNOWN if customer.get(NEEDS[name])]


def consented(customer, channel):
    refused = set(customer.get("opted_out", ()))
    return channel not in refused


def usable(customer):
    return [name for name in reachable(customer) if consented(customer, name)]


def choose(customer, settings=None):
    """The wanted channel if it works, otherwise the next one that does, or None."""
    settings = settings or settings_for()
    wanted = pick(customer, settings)
    open_ways = usable(customer)
    if wanted in open_ways:
        return wanted
    for name in FALLBACK_ORDER:
        if name in open_ways:
            return name
    return None


def address_for(customer, channel):
    if channel not in NEEDS:
        raise ValueError(f"unknown channel: {channel}")
    return customer.get(NEEDS[channel])


def plan(customers, settings=None):
    """Who is told how, and who cannot be told at all."""
    routes, unreachable = {}, []
    for customer in customers:
        channel = choose(customer, settings)
        if channel is None:
            unreachable.append(customer["id"])
            continue
        routes.setdefault(channel, []).append((customer["id"], address_for(customer, channel)))
    return routes, unreachable


def opt_out(customer, channel):
    """A copy of the customer who no longer wants this channel."""
    if channel not in KNOWN:
        raise ValueError(f"unknown channel: {channel}")
    refused = sorted(set(customer.get("opted_out", ())) | {channel})
    return {**customer, "opted_out": refused}


def opt_in(customer, channel):
    refused = sorted(set(customer.get("opted_out", ())) - {channel})
    return {**customer, "opted_out": refused}


def counts(customers, settings=None):
    """How many notices each channel would carry, for the monthly phone bill estimate."""
    routes, unreachable = plan(customers, settings)
    found = {channel: len(rows) for channel, rows in routes.items()}
    if unreachable:
        found["none"] = len(unreachable)
    return found


def cost(customers, prices, settings=None):
    """What one round of notices costs."""
    total = 0
    for channel, number in counts(customers, settings).items():
        total += prices.get(channel, 0) * number
    return total


def missing_details(customers):
    """Customers who asked for a channel without giving what it needs."""
    found = []
    for customer in customers:
        wanted = customer.get("channel")
        if wanted in NEEDS and not customer.get(NEEDS[wanted]):
            found.append((customer["id"], NEEDS[wanted]))
    return found


def describe(customer, settings=None):
    channel = choose(customer, settings)
    if channel is None:
        return f"{customer['id']}: 연락 수단 없음"
    return f"{customer['id']}: {channel} → {address_for(customer, channel)}"


def audit(customers, settings=None):
    """The lines the service desk reads once a week."""
    lines = [describe(customer, settings) for customer in customers]
    for number, need in missing_details(customers):
        lines.append(f"{number}: {need} 정보 요청 필요")
    return lines


def fallback_chain(customer):
    """Every usable channel in the order they would be tried."""
    open_ways = usable(customer)
    first = customer.get("channel")
    chain = [first] if first in open_ways else []
    chain.extend(name for name in FALLBACK_ORDER if name in open_ways and name not in chain)
    return chain
