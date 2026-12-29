"""Shared read-only helpers for the memory-reach measurement scripts.

Nothing here writes to the memory store: the database is opened ``mode=ro`` with
``query_only``, ``mem`` is imported against a throwaway store, and the only file
a script creates is the private sample a caller names with ``--out``.
"""
import atexit
import datetime
import json
import math
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

SEED = 1223
MEASURE_DIR = Path(__file__).resolve().parent
MEMORY_DIR = MEASURE_DIR.parent
REPO_ROOT = MEMORY_DIR.parents[1]


def default_db():
    store = os.environ.get("MEM_STORE")
    if not store:
        data = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
        store = str(Path(data) / "hearting" / "memory")
    return str(Path(store) / "memory.db")


def open_readonly(db):
    """One read transaction, so every count of a run sees the same store."""
    path = Path(db)
    if not path.is_file():
        raise SystemExit("measure: no memory database at the given --db path")
    con = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
    con.execute("PRAGMA query_only=ON")
    con.execute("BEGIN")
    return con


def load_mem():
    """Import ``mem`` and ``structure`` with every store path pointed at a temp dir.

    The caller passes its own read-only connection to the functions it uses.
    """
    scratch = tempfile.mkdtemp(prefix="mem-measure-")
    atexit.register(shutil.rmtree, scratch, True)
    os.environ.update({"MEM_STORE": scratch, "MEM_EXCHANGE_AUTO": "0", "MEM_SYNC_REMOTE": "0"})
    sys.dont_write_bytecode = True
    for path in (REPO_ROOT / "tools", REPO_ROOT / "utilities", MEMORY_DIR):
        sys.path.insert(0, str(path))
    import mem
    import structure
    return mem, structure


def write_private(out, document):
    """Create ``out`` owner-only. Samples hold record text, so never inside this repository."""
    target = Path(out).expanduser().resolve()
    if target == REPO_ROOT or REPO_ROOT in target.parents:
        raise SystemExit("measure: --out holds record text and must be outside the repository")
    try:
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise SystemExit("measure: --out already exists; choose a new file")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(document, handle, ensure_ascii=False, indent=1)


def rubric(name):
    return (MEASURE_DIR / "rubrics" / f"{name}.md").read_text(encoding="utf-8")


def read_json(path):
    with open(Path(path).expanduser(), encoding="utf-8") as handle:
        return json.load(handle)


def emit(report):
    print(json.dumps(report, ensure_ascii=False, indent=1))


def share(part, whole):
    """``[part, whole, percent]``; percent is None for an empty whole."""
    return [part, whole, round(100.0 * part / whole, 1) if whole else None]


def wilson(part, whole, z=1.96):
    """Wilson 95% interval in percent."""
    if not whole:
        return None
    p = part / whole
    centre = p + z * z / (2 * whole)
    spread = z * math.sqrt(p * (1 - p) / whole + z * z / (4 * whole * whole))
    scale = 1 + z * z / whole
    return [round(100 * (centre - spread) / scale, 1), round(100 * (centre + spread) / scale, 1)]


def utc_stamp(value=None):
    """``YYYY-MM-DDTHH:MM:SS`` in UTC, the prefix transcript timestamps compare with.

    ``value`` is an ISO time; without an offset it is taken as UTC.
    """
    if value is None:
        moment = datetime.datetime.now(datetime.timezone.utc)
    else:
        moment = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=datetime.timezone.utc)
    return moment.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def project_label(cwd_origin, scope):
    if scope == "global":
        return "common"
    return (cwd_origin or "").rstrip("/").split("/")[-1]
