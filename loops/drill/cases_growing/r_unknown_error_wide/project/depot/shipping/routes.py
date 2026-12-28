"""Stops of a delivery round."""

SPEED_KMH = 28
STOP_MINUTES = 12
BREAK_AFTER_MINUTES = 240
BREAK_MINUTES = 30


def ordered(stops):
    return sorted(stops, key=lambda stop: (stop["zone"], stop["street"]))


def zones(stops):
    """Zone names in the order the round visits them."""
    seen = []
    for stop in ordered(stops):
        if stop["zone"] not in seen:
            seen.append(stop["zone"])
    return seen


def distance(first, second):
    """Kilometres between two stops on a grid of streets."""
    return abs(first["x"] - second["x"]) + abs(first["y"] - second["y"])


def nearest_first(depot_stop, stops):
    """A round built by always driving to the closest stop not yet visited."""
    left = list(stops)
    here, found = depot_stop, []
    while left:
        closest = min(left, key=lambda stop: (distance(here, stop), stop["street"]))
        left.remove(closest)
        found.append(closest)
        here = closest
    return found


def length(depot_stop, stops):
    """Kilometres of the whole round, out from the depot and back."""
    path = [depot_stop, *stops, depot_stop]
    return sum(distance(a, b) for a, b in zip(path, path[1:]))


def minutes(depot_stop, stops):
    """Driving, stopping and the legally required break."""
    driving = length(depot_stop, stops) * 60 / SPEED_KMH
    standing = len(stops) * STOP_MINUTES
    total = driving + standing
    breaks = int(total // BREAK_AFTER_MINUTES) * BREAK_MINUTES
    return round(total + breaks)


def split_round(depot_stop, stops, limit_minutes=480):
    """Cuts a long round into several that each fit into one shift."""
    rounds, current = [], []
    for stop in stops:
        if current and minutes(depot_stop, [*current, stop]) > limit_minutes:
            rounds.append(current)
            current = []
        current.append(stop)
    if current:
        rounds.append(current)
    return rounds


def windows(stops, start_minute=540):
    """The clock time each stop is expected, as HH:MM, assuming stops are served in the given order."""
    found, clock, here = [], start_minute, None
    for stop in stops:
        if here is not None:
            clock += distance(here, stop) * 60 / SPEED_KMH
        hour, minute = divmod(round(clock), 60)
        found.append((stop["street"], f"{hour:02d}:{minute:02d}"))
        clock += STOP_MINUTES
        here = stop
    return found


def sheet(depot_stop, stops):
    """The driver's round as text: stop number, street and expected time."""
    round_stops = nearest_first(depot_stop, stops)
    lines = [f"총 {length(depot_stop, round_stops)}km, 약 {minutes(depot_stop, round_stops)}분"]
    for number, (street, clock) in enumerate(windows(round_stops), start=1):
        lines.append(f"{number:>2}. {clock}  {street}")
    return "\n".join(lines)


def improve(depot_stop, stops):
    """Reverses stretches of the round as long as that makes it shorter."""
    best = list(stops)
    better = True
    while better:
        better = False
        for first in range(len(best) - 1):
            for last in range(first + 2, len(best) + 1):
                candidate = best[:first] + best[first:last][::-1] + best[last:]
                if length(depot_stop, candidate) < length(depot_stop, best):
                    best, better = candidate, True
    return best
