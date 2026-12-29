#!/usr/bin/env python3
"""Which commit a review or test unit looked at.

A session that made a change itself starts its review beside the work, so nothing but the request says what
was reviewed. `read` takes that commit from the request text (the one it calls the head first) and falls
back to the folder's own tip. Compose seals the answer in the unit route as `seen`; a later turn's own text
is read the same way and kept with that text. The completion summary shows it on one line, and `last_passed`
answers which commit of a branch the last passing review saw. It is a record only: what cannot be read is
left out, and nothing is refused or held back for it.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

UNITS = ("qa/code-review", "qa/test")
GIT_SECONDS = 3
NAMES_READ = 40       # commit names of one request looked up in the repository
CHAIN_COMMITS = 500   # how far back a branch is followed
DEFAULT_BRANCHES = ("main", "master")
REVIEWS_READ = 40     # newest finished reviews `last_passed` opens

_HEX = r"(?<![0-9A-Za-z/_.@-])(?=[a-f]*[0-9])([0-9a-f]{7,40})(?![0-9A-Za-z_/-])"
_NAMED = re.compile(_HEX)
_HEAD = re.compile(r"\bhead(?![0-9A-Za-z_])[^0-9A-Za-z\n]{0,12}" + _HEX, re.I)
_COMMIT = re.compile(r"(?:커밋|\bcommit\b)[^0-9A-Za-z\n]{0,12}" + _HEX, re.I)
_PR = re.compile(r"\bPR\s*#\d+")
# The verdict line a request asks the report to open on names the reviewed head once more.
_ASKED = re.compile(r"(?:verdict|판정)[^\n]{0,60}?[—–-]\s*head\b[^0-9A-Za-z\n]{0,12}" + _HEX, re.I)


def _git(cwd, *args):
    """One read-only git answer, or None when it fails or takes longer than `GIT_SECONDS`."""
    try:
        done = subprocess.run(["git", "-c", "log.showSignature=false", "-C", str(cwd), *args], text=True,
                              capture_output=True, timeout=GIT_SECONDS, check=False,
                              env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"})
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def _branch(refs, text):
    """The branch a commit is the tip of: the one the request names, else the folder's own, else any."""
    found = []
    for ref in refs.split(", "):
        current, ref = ref.startswith("HEAD -> "), ref.removeprefix("HEAD -> ")
        if ref.startswith("refs/heads/"):
            name, rank = ref.removeprefix("refs/heads/"), 0 if current else 1
        elif ref.startswith("refs/remotes/"):
            name, rank = ref.removeprefix("refs/remotes/").partition("/")[2], 2
        else:
            continue
        if name != "HEAD":     # a fetched `pr-<N>` copy does not follow its branch, so it is taken last
            found.append((name in DEFAULT_BRANCHES, bool(re.fullmatch(r"pr-\d+", name)), name not in text, rank, name))
    return min(found)[-1] if found else None


def read(text, cwd, *, folder=True):
    """`{"commit", "branch"?, "uncommitted"?}` for a request, or None when it cannot be told.

    The commit is the first one the request calls the head; else the folder's tip when the request names it;
    else the first one it calls a commit; else (`folder`) the folder's tip. A name the repository does not
    have, or a verdict line asking for another head, leaves it untold rather than guessed."""
    text = str(text or "")
    heads, commits, names = _HEAD.findall(text), _COMMIT.findall(text), _NAMED.findall(text)
    out = _git(cwd, "log", "--no-walk", "--ignore-missing", "--decorate=full", "--format=%H%x09%D",
               *(name + "^{commit}" for name in list(dict.fromkeys(heads[:1] + commits[:1] + names))[:NAMES_READ]),
               "HEAD", "--")
    if out is None:
        return None
    refs = dict(line.split("\t", 1) for line in out.splitlines() if "\t" in line)
    tip = next((sha for sha, row in refs.items() if re.match(r"HEAD(?: ->|,|$)", row)), None)

    def full(name):
        return next((sha for sha in refs if sha.startswith(name.lower())), None)

    if heads:
        asked = _ASKED.search(text)
        commit = full(heads[0])
        if asked and full(asked.group(1)) != commit:
            return None
    elif tip and any(tip.startswith(name) for name in names):
        commit = tip
    elif commits:
        commit = full(commits[0])
    else:
        commit = tip if folder else None
        branch = _branch(refs[tip], text) if commit else None
        if branch and (branch in DEFAULT_BRANCHES or branch not in text) and _PR.search(text):
            commit = None      # a PR named by its number alone, from a folder that holds another branch
    if commit is None:
        return None
    seen = {"commit": commit}
    branch = _branch(refs[commit], text)
    if branch:
        seen["branch"] = branch
    if commit == tip and _git(cwd, "status", "--porcelain", "--untracked-files=no"):
        seen["uncommitted"] = True
    return seen


def read_turn(text, route):
    """`read` for a later turn's text. One that names no commit means the folder's tip only where the
    first request meant it too; a folder that never held the reviewed branch says nothing about it."""
    first = route.get("seen") or {}
    return read(text, route.get("cwd"), folder=first.get("commit") == route.get("source_commit"))


def of_attempt(route, jobs, attempt_id):
    """What this attempt of a unit route looked at: the route's own `seen`, or its later turn's."""
    import unit_continue
    route_id = route.get("route_id")
    requests = unit_continue.entries(jobs, route_id)
    if not requests:
        return route.get("seen")
    rows = unit_continue.route_rows(jobs, route_id)
    meta = rows[attempt_id][1] if attempt_id in rows else {}
    if unit_continue.turn_of(meta) == 1:
        return route.get("seen")
    started = unit_continue.request_attempts(jobs, route_id, meta.get("route_node"), rows, requests)
    return next((item.get("seen") for item in requests if started.get(item["id"]) == attempt_id), None)


def _later(cwd, seen):
    """How many commits its branch got after the seen one, or None when the branch no longer holds it."""
    branch, found = seen.get("branch"), []
    for ref in ((f"refs/heads/{branch}", f"refs/remotes/origin/{branch}") if branch else ("HEAD",)):
        chain = (_git(cwd, "rev-list", "--first-parent", f"--max-count={CHAIN_COMMITS}", ref, "--") or "").split()
        if seen["commit"] in chain:
            found.append(chain.index(seen["commit"]))
    return max(found, default=None)


def summary_line(route, jobs, attempt_id, t):
    """The completion summary's one line, e.g. `본 것: a1b2c3d (그 뒤 커밋 2개)`; "" when it cannot be told."""
    try:
        seen = of_attempt(route, jobs, attempt_id)
        if not seen:
            return ""
        later = _later(route.get("cwd"), seen)
        notes = [] if later is None else [t("completion.seen_later", count=later) if later else t("completion.seen_tip")]
        if seen.get("uncommitted"):
            notes.append(t("completion.seen_uncommitted"))
        return t("completion.seen", commit=seen["commit"][:7], notes=f" ({' · '.join(notes)})" if notes else "")
    except Exception:  # noqa: BLE001 -- the summary is the same without the line
        return ""


def last_passed(jobs, artifact_root, cwd, head, base=None):
    """`{"commit", "later", "route_id", "attempt_id"}` of the newest review of this branch when it passed, or
    None: also when a later one found something to fix, whatever passed before it.

    The branch is `head`'s own line of commits (without `base`'s, when given); `later` is how many of them
    came after the seen one. Only the newest finished reviews in the registry are opened, never the folder."""
    from codex_dispatch_terminal import closed_review_kind
    from dispatch_registry_cache import registry_view
    from dispatch_terminal_commit import terminal_slot
    from unit_ephemeral import counted_root
    chain = (_git(cwd, "rev-list", "--first-parent", f"--max-count={CHAIN_COMMITS}", head,
                  *([f"^{base}"] if base else []), "--") or "").split()
    opened = 0
    for record in reversed(registry_view(Path(jobs)).records if chain else ()):
        meta = record.completion_metadata()
        if (record.status != "done" or meta.get("capability") != "unit" or meta.get("unit") != UNITS[0]
                or counted_root(meta.get("artifact_root") or "-") != Path(artifact_root)):
            continue
        opened += 1
        if opened > REVIEWS_READ:
            break
        try:
            route = json.loads(Path(meta["route_file"]).read_text(encoding="utf-8"))
            seen = of_attempt(route, jobs, meta["attempt_id"])
            if not seen or seen["commit"] not in chain:
                continue
            slot = terminal_slot(Path(route["artifact_root"]), route["route_id"], meta["attempt_id"])
            report = json.loads((slot / "owner-envelope.json").read_text(encoding="utf-8")).get("primary_path")
        except (OSError, ValueError, KeyError, TypeError):
            continue
        kind = closed_review_kind(report)
        if kind == "merge":
            return {"commit": seen["commit"], "later": chain.index(seen["commit"]),
                    "route_id": route["route_id"], "attempt_id": meta["attempt_id"]}
        if kind:
            return None
    return None
