"""Where a thing is kept."""

AISLES = "ABCDEF"
BAYS = 12
LEVELS = 4
HEAVY_LEVEL_LIMIT = 2


def locate(bins, sku):
    return next((name for name, held in bins.items() if sku in held), None)


def code(aisle, bay, level):
    """A shelf position such as A-03-2."""
    if aisle not in AISLES:
        raise ValueError(f"no aisle {aisle}")
    if not 1 <= bay <= BAYS or not 1 <= level <= LEVELS:
        raise ValueError(f"no position {aisle}-{bay}-{level}")
    return f"{aisle}-{bay:02d}-{level}"


def parse(name):
    aisle, bay, level = name.split("-")
    return aisle, int(bay), int(level)


def all_codes():
    return [code(aisle, bay, level) for aisle in AISLES for bay in range(1, BAYS + 1) for level in range(1, LEVELS + 1)]


def locate_all(bins, sku):
    """Every position holding an item, in walking order."""
    return sorted((name for name, held in bins.items() if sku in held), key=parse)


def free_positions(bins):
    return [name for name in all_codes() if not bins.get(name)]


def put_away(bins, sku, quantity, heavy=False):
    """Adds to the item's own position, or takes the first free one; heavy goods stay low."""
    home = locate(bins, sku)
    if home is None:
        for name in free_positions(bins):
            if not heavy or parse(name)[2] <= HEAVY_LEVEL_LIMIT:
                home = name
                break
    if home is None:
        raise RuntimeError("no free position left")
    held = bins.setdefault(home, {})
    held[sku] = held.get(sku, 0) + quantity
    return home


def take(bins, sku, quantity):
    """Empties positions in walking order until enough has been taken."""
    wanted, visits = quantity, []
    for name in locate_all(bins, sku):
        here = min(wanted, bins[name][sku])
        if here <= 0:
            continue
        bins[name][sku] -= here
        if not bins[name][sku]:
            del bins[name][sku]
        visits.append((name, here))
        wanted -= here
        if not wanted:
            break
    if wanted:
        raise RuntimeError(f"{sku}: {wanted} short on the shelves")
    return visits


def walk(positions):
    """Serpentine order: up one aisle and down the next, so that nobody walks back empty-handed."""
    def key(name):
        aisle, bay, level = parse(name)
        column = AISLES.index(aisle)
        return (column, bay if column % 2 == 0 else -bay, level)

    return sorted(set(positions), key=key)


def pick_list(bins, lines):
    """Positions to visit for an order, with what to take at each."""
    stops = {}
    for sku, quantity in lines:
        wanted = quantity
        for name in locate_all(bins, sku):
            here = min(wanted, bins[name][sku])
            if here > 0:
                stops.setdefault(name, []).append((sku, here))
                wanted -= here
            if not wanted:
                break
    return [(name, stops[name]) for name in walk(stops)]


def occupancy(bins):
    """Share of positions in use, per aisle."""
    per_aisle = BAYS * LEVELS
    used = dict.fromkeys(AISLES, 0)
    for name, held in bins.items():
        if held:
            used[parse(name)[0]] += 1
    return {aisle: round(count * 100 / per_aisle) for aisle, count in used.items()}


def scattered(bins):
    """Items kept in more than two places, which are worth bringing together."""
    places = {}
    for name, held in bins.items():
        for sku in held:
            places.setdefault(sku, []).append(name)
    return {sku: sorted(names) for sku, names in places.items() if len(names) > 2}


def relocate(bins, source, target):
    """Moves a whole position onto another."""
    if source not in bins or not bins[source]:
        raise KeyError(f"{source} is empty")
    held = bins.setdefault(target, {})
    for sku, quantity in bins.pop(source).items():
        held[sku] = held.get(sku, 0) + quantity
    return target


def label_text(name):
    """What is printed on the shelf edge."""
    aisle, bay, level = parse(name)
    return f"{aisle}통로 {bay}번 {level}단"


def emptiest_aisle(bins):
    """Where a new delivery has the most room."""
    used = occupancy(bins)
    return min(sorted(used), key=used.get)
