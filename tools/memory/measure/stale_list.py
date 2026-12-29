#!/usr/bin/env python3
"""Which records should be put aside or repointed once? (read-only)

  count  how many point only at places that are gone, and how many say their matter ended
  list   the same, and the records themselves into a private file a person or supervisor applies

A record that also states a rule or a user's decision is counted and left out unless its new place is
certain: the rule can hold although the file moved.

``left_as_they_are`` names those and the ones this device could not settle, with the reason.

An item of the list is ``{id, action, reason, gone, new_place}``: ``replace`` with the new place where
that is certain, else ``search_only``. Nothing here changes a record. Stdout carries counts only.

A place counts as gone only when this device can tell, which it can for a record it wrote itself: another
device may keep the project's untracked reports, and the same mount path can be another disk there. In any
other record a missing path is ``not_checkable``, unless the same report stands here at exactly one new
place: then the old path was this disk's. A home path (``~``) is some device's own and is never gone. Neither
is an outside service, a folder that does not open or a look that takes too long. Each path is looked at by
itself; no folder tree is walked.
"""
import argparse
import collections
import datetime
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import measure_common as common
import scope_measure
from stale_measure import FACT_TYPES

# A convention is a rule: it can hold after the file it names moved, so a gone path never puts it aside.
POINTING_TYPES = tuple(rtype for rtype in FACT_TYPES if rtype != "convention")
REPORT_ROOTS = (".agent_reports", ".claude_reports")
# Folders of a report root that a text also names without the root.
REPORT_KINDS = ("campaigns", "experiments", "research", "documents", "plans", "analysis_project", "spec", "_scratch")
MOUNTS = ("/home/nas/",)  # seen from several devices, but not the same disk on every one
LOOKERS = 8
NAME = r"[\w.@+~%=-]+"
PATH = re.compile(rf"(?<![\w/.~:@-])(?:([A-Za-z][\w.-]*):)?((?:~|\.{{1,2}})?/(?:{NAME}/)*{NAME}/?|(?:{NAME}/)+(?:{NAME})?)(.?)", re.S)
FILE = re.compile(r"\.[A-Za-z][A-Za-z0-9]{0,7}\Z")
PARTICLE = re.compile(r"(?:(?<=[A-Za-z0-9_)])|(?<=/))(?:에서는|에서|으로|에는|까지|부터|이며|이다|에|의|로|를|을|은|는|이|가|와|과|도|만)\Z")
# A user's decision or a rule can hold after a file it names moved, whatever type it was saved as.
RULE = re.compile(r"사용자(?:가|의|는)? ?(?:원문|결정|지시|요청|교정|확정|원칙|선호|답)|금지|반드시|할 것\b|말 것\b|마라|하지 않는다|해야 한다"
                  r"|\b(?:must|never|always|user (?:decided|asked|wants|prefers))\b", re.I)
# Any other Korean run on to a Latin name may be a word of the sentence, so the name is not certain.
RUN_ON = re.compile(r"[A-Za-z0-9_)][가-힣]+\Z")

# Runs in children, so a mount that hangs costs the time limit and nothing else.
LOOK = r"""
import errno, json, os, sys
mounts = json.loads(sys.argv[1])
def look(path):
    try:
        os.stat(path)
        return "there"
    except OSError as error:
        if error.errno not in (errno.ENOENT, errno.ENOTDIR) or os.path.islink(path):
            return "unknown"
    at, name = os.path.split(path.rstrip("/"))
    while at not in ("", "/"):
        try:
            entries = os.listdir(at)
        except NotADirectoryError:
            return "gone"
        except FileNotFoundError:
            at, name = os.path.split(at)
            continue
        except OSError:
            return "unknown"
        if any(path.startswith(mount) and not (at + "/").startswith(mount) for mount in mounts):
            return "unknown"  # the mount itself is not here
        # A name cut at a space or a sign this reader does not know is not a missing one.
        return "unknown" if any(entry != name and entry.startswith(name) for entry in entries) else "gone"
    return "unknown"
for line in sys.stdin:
    path = json.loads(line)
    print(json.dumps([path, look(path)]), flush=True)
"""


def look_at(paths, seconds):
    """``{path: there | gone | unknown}``; a path not answered in time is ``unknown``."""
    paths = sorted(paths)
    end = time.monotonic() + seconds
    children = []
    for at in range(LOOKERS):
        share = paths[at::LOOKERS]
        if share:
            child = subprocess.Popen([sys.executable, "-I", "-c", LOOK, json.dumps(MOUNTS)],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            children.append((child, "".join(json.dumps(path) + "\n" for path in share)))
    state = dict.fromkeys(paths, "unknown")
    for child, text in children:
        try:
            out, _ = child.communicate(text, timeout=max(0.1, end - time.monotonic()))
        except subprocess.TimeoutExpired as late:
            child.kill()
            out = late.stdout or ""
            out = out.decode("utf-8", "replace") if isinstance(out, bytes) else out
        for line in out.splitlines():
            try:
                path, found = json.loads(line)
            except ValueError:
                continue
            state[path] = found
    return state


# Which folders below a root are projects, and which key each has now. A child, like ``LOOK``.
FOLDERS = r"""
import json, sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
sys.path[:0] = json.loads(sys.argv[1])
import mem, scope_measure
def look(folder, is_root):
    labelled, below = scope_measure._look(folder, is_root)
    key = mem.project_key(folder, seed=False) if labelled or (folder / ".git").is_dir() else ""
    print(json.dumps([key, str(folder)]), flush=True)
    return below
def named_after(key):
    folder = mem._decode_enc_cwd(key)
    if folder and Path(folder).is_dir():
        print(json.dumps([key, str(folder)]), flush=True)
level = [Path(root) for root in json.loads(sys.argv[2])]
with ThreadPoolExecutor(16) as pool:
    list(pool.map(named_after, json.loads(sys.argv[4])))
    for step in range(int(sys.argv[3]) + 1):
        level = [child for below in pool.map(look, level, [step == 0] * len(level)) for child in below]
"""


def project_folders(roots, depth, wanted, seconds):
    """``({project key: its folders}, {folder name: folders})`` for the wanted keys whose folder stands
    under a root, as far as the time limit allows. A project without one keeps only its absolute paths
    checkable."""
    imports = [str(path) for path in (common.MEMORY_DIR, common.MEASURE_DIR, common.REPO_ROOT / "tools",
                                      common.REPO_ROOT / "utilities")]
    try:
        out = subprocess.run([sys.executable, "-c", FOLDERS, json.dumps(imports),
                              json.dumps([str(Path(root).expanduser()) for root in roots]), str(depth),
                              json.dumps(sorted(key for key in wanted if key.startswith("-")))],
                             capture_output=True, timeout=seconds).stdout
    except subprocess.TimeoutExpired as late:
        out = late.stdout or b""
    found, names = collections.defaultdict(set), collections.defaultdict(set)
    for line in out.decode("utf-8", "replace").splitlines():
        try:
            key, folder = json.loads(line)
        except ValueError:
            continue
        names[Path(folder).name].add(Path(folder))
        if key in wanted:
            found[key].add(Path(folder))
    return {key: tuple(sorted(folders)) for key, folders in found.items()}, names


def written_here(con):
    """IDs of the records whose latest text this device wrote."""
    here = {row[0] for row in con.execute("SELECT replica_id FROM sync_replica")}
    writer = {}
    for replica, raw in con.execute("SELECT replica_id,payload_bytes FROM sync_objects ORDER BY rowid"):
        payload = json.loads(bytes(raw))
        first_hand = replica in here and (payload.get("provenance") or {}).get("reason") in (
            "record-write", "source-upsert")
        for mutation in payload["mutations"]:
            body = (mutation.get("post_state") or {}).get("body")
            if body is not None and writer.get(mutation["record_id"], (None,))[0] != body:
                writer[mutation["record_id"]] = (body, first_hand)
    return {rid for rid, (_body, first_hand) in writer.items() if first_hand}


def places(text, folders, local):
    """``(checkable, uncheckable)`` places a text points at; a checkable one is a tuple of the paths any
    of which would be it."""
    checkable, uncheckable = {}, 0
    for host, path, after in PATH.findall(text):
        if after and after in "*<{…$":
            continue  # a pattern, not one place
        path = PARTICLE.sub("", path).rstrip(".")
        parts = [part for part in path.split("/") if part]
        if host or len(parts) < 2 or ".." in parts or RUN_ON.search(parts[-1]):
            uncheckable += bool(host)
            continue
        if path.startswith("/") and path.startswith(MOUNTS):
            checkable[path] = (path,)
        elif path.startswith(("/", "~")):
            if local:
                checkable[path] = (os.path.expanduser(path),)
            else:
                uncheckable += 1
        elif parts[0] in REPORT_ROOTS:
            if folders:
                checkable[path] = tuple(str(folder / path) for folder in folders)
            else:
                uncheckable += 1
        elif not path.startswith(".") and (FILE.search(parts[-1]) or parts[0] in REPORT_KINDS):
            if folders:
                checkable[path] = tuple(str(base / path) for folder in folders for base in
                                        (folder, *(folder / root for root in REPORT_ROOTS)))
            else:
                uncheckable += 1
    return checkable, uncheckable


def tracked(folder, seconds=20):
    """Every file name the repository tracks now, or None when git does not answer."""
    try:
        out = subprocess.run(["git", "-C", str(folder), "ls-files", "-z"], capture_output=True, timeout=seconds)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout.decode("utf-8", "replace").split("\0") if out.returncode == 0 else None


class Repositories:
    """What a project's repository and report folders hold by name, read once and only when asked."""

    def __init__(self, names):
        self.files, self.cycles, self.names = {}, {}, names

    def holds(self, folder, path):
        """A code path is often written from inside its package: does a tracked file end with it? None
        when git cannot tell."""
        if folder not in self.files:
            self.files[folder] = tracked(folder)
        names = self.files[folder]
        return names if names is None else any(name == path or name.endswith("/" + path) for name in names)

    def top(self, folder, name):
        """Does the project have a folder of this name at its top? Else the text named something else."""
        return any((base / name).is_dir() for base in (folder, *(folder / root for root in REPORT_ROOTS)))

    def moved(self, folders, path):
        """Where a report path may stand now, as paths to look at: in the project folder of the same name
        that moved, under the other report root, or its dated folder under exactly one campaign."""
        parts = path.strip("/").split("/")
        at = next((i for i, part in enumerate(parts) if part in REPORT_ROOTS), None)
        if at is None or path.startswith("~"):
            return []
        old = Path("/" + "/".join(parts[:at])) if path.startswith("/") else None
        bases = {old, *self.names.get(old.name, ())} if old else set(folders)
        out = {place for base in bases for place in self._in(base, parts[at + 1:])}
        return sorted(str(place) for place in out if str(place) != path)

    def _in(self, base, rest):
        out = [base / root / "/".join(rest) for root in REPORT_ROOTS]
        if rest[:1] == ["spec"]:  # a spec moves to the shared folder when a cycle publishes it
            out += [reference.joinpath("current", *rest[1:]) for root in REPORT_ROOTS
                    for reference in scope_measure._look(base / root / "shared" / "spec", True)[1]]
        dated = [i for i, part in enumerate(rest) if re.match(r"\d{4}-\d\d-\d\d_.", part)]
        if dated:
            if base not in self.cycles:
                index = self.cycles[base] = collections.defaultdict(list)
                for root in REPORT_ROOTS:
                    for campaign in scope_measure._look(base / root / "campaigns", True)[1]:
                        for cycle in scope_measure._look(campaign, True)[1]:
                            index[cycle.name].append(cycle)
            homes = self.cycles[base].get(rest[dated[-1]], [])
            if len(homes) == 1:
                tail = rest[dated[-1] + 1:]
                out += [homes[0].joinpath(*tail), homes[0].joinpath("artifacts", *tail)]
        return out


def build(con, mem, args):
    today = args.today or datetime.date.today().isoformat()
    began = time.monotonic()
    marks = ",".join("?" * len(POINTING_TYPES))
    fence = ("status='active' AND COALESCE(injection_flag,0)=0 AND COALESCE(delivery_state,'ordinary')<>'pending' "
             "AND (tier<>'working' OR expires IS NULL OR expires>=?) "
             "AND instr(COALESCE(tags,''),'\"reach:search-only:')=0")
    ended = [(rid, rtype) for rid, rtype, headline, body in con.execute(
        f"SELECT id,type,headline,body FROM records WHERE {fence}", (today,))
        if mem.says_it_ended(rtype, headline, body)]
    items = [{"id": rid, "action": "search_only", "reason": "done", "gone": [], "new_place": None}
             for rid, _rtype in ended]
    done = {rid for rid, _rtype in ended}

    rows = con.execute(
        f"SELECT id,type,scope,cwd_origin,body FROM records WHERE {fence} AND type IN ({marks}) ORDER BY id",
        (today, *POINTING_TYPES)).fetchall()
    folders, names = project_folders(args.label_root or [], args.label_depth,
                                     {row[3] for row in rows if row[2] == "project"}, args.seconds / 3)
    here, repos = written_here(con), Repositories(names)
    pointing, looks = {}, set()
    for rid, _rtype, scope, project, body in rows:
        own = folders.get(project, ()) if scope == "project" else ()
        checkable, uncheckable = places(body, own, rid in here)
        pointing[rid] = (own, checkable, uncheckable)
        looks.update(path for choices in checkable.values() for path in choices)
    state = look_at(looks, max(1, args.seconds - (time.monotonic() - began)) * 0.7)

    def standing(own, path, choices):
        found = {state[choice] for choice in choices}
        if "there" in found:
            return "there"
        if "unknown" in found:
            return "unknown"
        if not path.startswith(("/", "~", ".")):  # written from inside the project
            held = [repos.holds(folder, path) for folder in own]
            if any(held):
                return "there"
            if None in held:
                return "unknown"
            first = path.split("/")[0]
            if first not in REPORT_KINDS and not any(repos.top(folder, first) for folder in own):
                return None
        return "gone"

    ruled = {row[0] for row in rows if RULE.search(row[4])}
    verdict, gone = {}, {}
    for rid, (own, checkable, uncheckable) in pointing.items():
        found = {path: standing(own, path, choices) for path, choices in checkable.items()}
        missing = [path for path, kind in found.items() if kind == "gone"]
        for path in missing:
            if rid not in here or path.startswith("~"):
                found[path] = "missing here"
        kinds = collections.Counter(kind for kind in found.values() if kind)
        if missing and not kinds["there"] and not kinds["unknown"] and not uncheckable:
            verdict[rid] = "not_checkable" if kinds["missing here"] else "every_place_gone"
            gone[rid] = missing
        elif kinds["gone"] and kinds["there"]:
            verdict[rid] = "some_places_gone"
        elif kinds["there"]:
            verdict[rid] = "there"
        elif missing or kinds["unknown"] or uncheckable:
            verdict[rid] = "not_checkable"
        else:
            verdict[rid] = "points_nowhere"

    choices = {rid: {path: repos.moved(pointing[rid][0], path) for path in paths}
               for rid, paths in gone.items() if rid not in done}
    again = look_at({place for paths in choices.values() for places_ in paths.values() for place in places_},
                    max(1, args.seconds - (time.monotonic() - began)))
    for rid, paths in choices.items():
        now = {path: [place for place in found if again.get(place) == "there"] for path, found in paths.items()}
        certain = all(len(found) == 1 for found in now.values())
        if certain:
            verdict[rid] = "every_place_gone"
        elif verdict[rid] == "not_checkable":
            continue
        elif rid in ruled:
            verdict[rid] = "every_place_gone_but_holds_a_rule"  # left as it is: a person decides
            continue
        items.append({"id": rid, "action": "replace" if certain else "search_only", "reason": "gone",
                      "gone": gone[rid],
                      "new_place": {path: found[0] for path, found in now.items()} if certain else None})
    types = dict(con.execute("SELECT id,type FROM records").fetchall())
    counts = {
        "records_that_can_point": len(rows), "places": dict(collections.Counter(verdict.values())),
        "projects_with_a_folder": [len(folders), len({row[3] for row in rows if row[2] == "project"})],
        "list": {"replace": sum(item["action"] == "replace" for item in items),
                 "search_only_place_gone": sum(item["action"] == "search_only" and item["reason"] == "gone"
                                               for item in items),
                 "search_only_done": len(done), "place_gone_and_done": len(done & set(gone))},
        "list_by_type": dict(collections.Counter(types[item["id"]] for item in items)),
        "seconds": round(time.monotonic() - began, 1)}
    left = {rid: why for rid, why in verdict.items()
            if why in ("some_places_gone", "every_place_gone_but_holds_a_rule", "not_checkable")}
    return counts, items, left


def command(args):
    con = common.open_readonly(args.db)
    mem, _structure = common.load_mem()
    counts, items, left = build(con, mem, args)
    if args.command == "list":
        common.write_private(args.out, {"made": args.today or datetime.date.today().isoformat(),
                                        "counts": counts, "items": items, "left_as_they_are": left})
    common.emit(counts)
    return 0


def parser():
    top = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], allow_abbrev=False)
    sub = top.add_subparsers(dest="command", required=True)
    for name in ("count", "list"):
        one = sub.add_parser(name, allow_abbrev=False)
        one.add_argument("--db", default=common.default_db())
        one.add_argument("--today", help="date the expiry rules are read at (default today)")
        one.add_argument("--label-root", action="append",
                         help="folder that holds your projects; repeatable. Without one, only absolute paths "
                              "are checked")
        one.add_argument("--label-depth", type=int, default=1)
        one.add_argument("--seconds", type=float, default=60, help="time limit for looking at paths")
        if name == "list":
            one.add_argument("--out", required=True, help="new private file, outside the repository")
    return top


def main(argv=None):
    args = parser().parse_args(argv)
    return command(args)


if __name__ == "__main__":
    sys.exit(main())
