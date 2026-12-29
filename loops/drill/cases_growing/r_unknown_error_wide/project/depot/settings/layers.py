"""Settings come in layers, from the general one to the most specific."""
import os

PREFIX = "DEPOT_"
TRUE_WORDS = {"1", "true", "yes", "on"}
FALSE_WORDS = {"0", "false", "no", "off"}


def merge(*layers):
    """One mapping from several layers; where two say something, the more specific one stands."""
    found = {}
    for layer in layers:
        for key, value in layer.items():
            found.setdefault(key, value)
    return found


def coerce(value, like):
    """A string from the environment or a form, read as the same kind of value as `like`."""
    if isinstance(like, bool):
        word = value.strip().lower()
        if word in TRUE_WORDS:
            return True
        if word in FALSE_WORDS:
            return False
        raise ValueError(f"not a yes-or-no word: {value!r}")
    if isinstance(like, int):
        return int(value)
    if isinstance(like, float):
        return float(value)
    if isinstance(like, (list, tuple)):
        return type(like)(part.strip() for part in value.split(",") if part.strip())
    return value


def from_environment(section, known, environ=None):
    """The overrides an operator put in the environment for one section, typed like the known values."""
    environ = os.environ if environ is None else environ
    start = f"{PREFIX}{section.upper()}_"
    found = {}
    for key, value in environ.items():
        if not key.startswith(start):
            continue
        name = key[len(start):].lower()
        if name in known:
            found[name] = coerce(value, known[name])
    return found


def unknown_keys(layer, known):
    """Keys a layer sets that nothing reads, which are usually typing mistakes."""
    return sorted(set(layer) - set(known))


def missing_keys(layer, required):
    return [key for key in required if key not in layer]


def flatten(mapping, parent=""):
    """Nested sections as dotted names, for showing them in one table."""
    rows = {}
    for key, value in mapping.items():
        name = f"{parent}.{key}" if parent else str(key)
        if isinstance(value, dict):
            rows.update(flatten(value, name))
        else:
            rows[name] = value
    return rows


def nest(rows):
    """The reverse of flatten."""
    found = {}
    for name, value in rows.items():
        parts = name.split(".")
        place = found
        for part in parts[:-1]:
            place = place.setdefault(part, {})
        place[parts[-1]] = value
    return found


def pick(mapping, keys):
    """The named settings only, leaving out those that are not set."""
    return {key: mapping[key] for key in keys if key in mapping}


def changes(before, after):
    """What differs between two versions of a section: name, old value, new value."""
    rows = []
    for key in sorted(set(before) | set(after)):
        old, new = before.get(key), after.get(key)
        if old != new:
            rows.append((key, old, new))
    return rows


def freeze(mapping):
    """A hashable snapshot, so that a cached quote can be tied to the settings it was made with."""
    frozen = []
    for key in sorted(mapping):
        value = mapping[key]
        if isinstance(value, dict):
            value = freeze(value)
        elif isinstance(value, list):
            value = tuple(value)
        frozen.append((key, value))
    return tuple(frozen)


def show(mapping):
    """One `name = value` line per setting, in a stable order."""
    rows = flatten(mapping)
    width = max((len(name) for name in rows), default=0)
    return "\n".join(f"{name.ljust(width)} = {rows[name]!r}" for name in sorted(rows))


def redact(mapping, secret_words=("token", "password", "secret")):
    """A copy safe to put in a support ticket."""
    found = {}
    for key, value in mapping.items():
        if isinstance(value, dict):
            found[key] = redact(value, secret_words)
        elif any(word in key.lower() for word in secret_words):
            found[key] = "***"
        else:
            found[key] = value
    return found


def validate(mapping, known):
    """Problems with a section before it is saved: keys nothing reads and values of the wrong kind."""
    found = [f"unknown setting: {key}" for key in unknown_keys(mapping, known)]
    for key, value in mapping.items():
        if key in known and not isinstance(value, type(known[key])):
            found.append(f"{key}: expected {type(known[key]).__name__}, got {type(value).__name__}")
    return found


def parse_lines(text):
    """`name = value` lines from a small settings file, blank lines and # comments left out."""
    rows = {}
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if "=" not in line:
            raise ValueError(f"line {number}: expected name = value")
        name, value = line.split("=", 1)
        rows[name.strip()] = value.strip()
    return rows
