"""Repository steward assignments. All mutations use the existing grant lock."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import secrets
import time
from pathlib import Path

from dispatch_contract_roots import stable_state_root


def state_root():
    override = os.environ.get("AGENT_PEER_LEDGER_ROOT")
    return Path(override) if override else stable_state_root(os.environ)


@contextlib.contextmanager
def grant_lock(root, wait=10.0):
    directory = Path(root) / "peer-steward"
    directory.mkdir(parents=True, exist_ok=True)
    fd = os.open(directory / "grant.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def identity(address):
    harness, sid = address.split(":", 1)
    return {"harness": harness, "session_id": sid}


def launch_key(entry):
    fields = [entry.get(field) for field in ("harness", "server", "pane", "start_process")]
    return "launch:" + json.dumps([*fields, entry.get("namespace")]) if all(fields) else None


class Assignments:
    """One file generation, used by both the transaction and its readers."""

    def __init__(self, root=None):
        self.path = Path(root if root is not None else state_root()) / "peer-steward" / "assignments.json"
        empty = dict(schema=1, sequence=0, repositories={}, addresses={}, sessions={}, roles={}, targets={})
        try:
            with os.fdopen(os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW), encoding="utf-8") as handle:
                data = json.load(handle)
        except FileNotFoundError:
            data = empty
        if not isinstance(data, dict) or data.get("schema") != 1 or any(
                type(data.get(key)) is not type(value) for key, value in empty.items()):
            raise ValueError("invalid-steward-assignments")
        self.data = data
        self.sequence = data["sequence"]
        self.repositories, self.addresses = data["repositories"], data["addresses"]
        self.sessions, self.roles, self.targets = data["sessions"], data["roles"], data["targets"]

    def publish(self):
        from dispatch_recipient_inbox import _atomic_write_json

        self.sequence += 1
        self.data["sequence"] = self.sequence
        _atomic_write_json(self.path, self.data)
        # The replace has committed even if directory sync is unsupported.
        with contextlib.suppress(OSError):
            fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    def key(self, address):
        return self.addresses.get(address, address)

    def address(self, key):
        return self.sessions.get(key, {}).get("address", key)

    def covers(self, address, repository=None):
        return self.key(address) in self.sessions or repository in self.repositories

    def alive(self, key):
        return not self.sessions.get(key, {}).get("session_end")

    def held(self, key):
        return self.roles.get(key, {}).get("active", False) and self.alive(key)

    def project(self):
        """Return the same active edges, indexed for both directions by lineage key."""
        return {key: row for key, row in sorted(self.targets.items(), key=lambda pair: pair[1]["order"])
                if row["owner"] and self.held(row["owner"]) and self.alive(key)
                and row["repo"] == self.roles[row["owner"]]["repo"]}

    def entries(self, owner, *, unresolved=False):
        return [dict(row["entry"], **(identity(address) if address else {"unresolved": True}))
                for key, row in self.project().items() if row["owner"] == owner
                and bool(address := self.address(key)) != unresolved]

    def remember(self, key, address):
        if address:
            self.addresses[address] = key
        self.sessions.setdefault(key, {"address": address})

    def clear(self, owner, keep=()):
        for key, row in self.targets.items():
            if row["owner"] == owner and key not in keep:
                row["owner"] = None

    def activate(self, owner, repo, ts):
        role = self.roles.get(owner, {})
        if role.get("active") and role.get("repo") == repo and self.alive(owner):
            return False
        if role.get("repo") != repo:
            self.clear(owner)
            role = {}
        self.remember(owner, self.address(owner))
        self.sessions[owner].pop("session_end", None)
        self.roles[owner] = dict(role, active=True, repo=repo, ts=ts)
        return True

    def release(self, owner):
        if not self.roles.get(owner, {}).get("active"):
            return None
        removed = [identity(f"{entry['harness']}:{entry['session_id']}") for entry in self.entries(owner)]
        self.roles[owner].update(active=False, empty=False, receipt=None)
        self.clear(owner)
        return removed

    def assign(self, owner, key, repo, entry, *, kind, index=0):
        self.remember(key, None if key.startswith("launch:") and key not in self.sessions else self.address(key))
        prior = self.targets.get(key, {})
        start = prior.get("start")
        if not start and (entry.get("source") == "start" or "start_ts" in entry):
            start = owner
        combined = {**prior.get("entry", {}), **{k: v for k, v in entry.items() if v is not None}}
        if "start_ts" in prior.get("entry", {}):
            combined["start_ts"] = prior["entry"]["start_ts"]
        start_entry = prior.get("start_entry") or (entry if entry.get("source") == "start" else None)
        self.targets[key] = dict(repo=repo, owner=owner, order=[self.sequence + 1, index],
                                 kind=kind, entry=combined, start=start, start_entry=start_entry)
        reverse = self.targets.get(owner)
        if reverse and reverse["owner"] == key:
            reverse["owner"] = None

    def observe(self, owner, repo, entry):
        address = f"{entry['harness']}:{entry['session_id']}" if entry.get("session_id") else None
        key = self.key(address) if address else launch_key(entry)
        if not key or key == owner:
            return False
        reverse = self.targets.get(owner, {})
        if entry["source"] == "watch" and reverse.get("start") == key and reverse["repo"] == repo:
            return False
        self.activate(owner, repo, entry["ts"])
        self.assign(owner, key, repo, entry, kind="observe")
        self.roles[owner]["empty"] = False
        own = sorted(((row["order"], k) for k, row in self.project().items() if row["owner"] == owner))
        for _, oldest in own[:-31]:
            self.targets[oldest]["owner"] = None
        return True

    def save(self, owner, repo, wanted, entries, skipped, seen, ts, tags):
        before = self.project()
        old = {key for key, row in before.items() if row["owner"] == owner and self.address(key)}
        keep = list(entries)
        for key, row in reversed(list(before.items())):
            if (len(keep) < 31 and key not in entries and row["owner"] == owner
                    and row["kind"] == "observe" and row["order"][0] > seen):
                keep.append(key)
        role = self.roles.get(owner, {})
        receipt = role.get("receipt")
        request = sorted(set(wanted))
        if (receipt and role["repo"] == repo and self.held(owner) and receipt["request"] == request
                and {frozenset(item.items()) for item in receipt["skipped"]}
                == {frozenset(item.items()) for item in skipped}
                and set(receipt["targets"]) == old
                and set(keep) == {key for key, row in before.items() if row["owner"] == owner}
                and role.get("empty", False) == (not wanted)):
            return self.result(receipt, tags), False

        self.activate(owner, repo, ts)
        self.clear(owner, keep)
        for index, (key, entry) in enumerate(entries.items()):
            self.assign(owner, key, repo, entry, kind="save", index=index)
        after = self.project()
        current = [key for key in keep if key in after and after[key]["owner"] == owner and self.address(key)]
        receipt = dict(request=request, skipped=skipped, save_id=secrets.token_hex(8), saved_at=ts,
                       targets=current, added=[key for key in current if key not in old],
                       removed=sorted(old.difference(current)), taken_over={
                           key: before[key]["owner"] for key in entries if key in current and key in before
                           and before[key]["repo"] == repo and before[key]["owner"] != owner})
        self.roles[owner].update(empty=not wanted, receipt=receipt)
        return self.result(receipt, tags), True

    def result(self, receipt, tags):
        def describe(key):
            address = self.address(key)
            return dict(identity(address), tag=tags.get(address))

        return dict(ok=True, status="saved", reason=None, save_id=receipt["save_id"],
                    saved_at=receipt["saved_at"], skipped=receipt["skipped"],
                    **{name: [describe(key) for key in receipt[name]]
                       for name in ("targets", "added", "removed")},
                    taken_over=[dict(describe(key), previous=describe(previous))
                                for key, previous in receipt["taken_over"].items()])

    def successor(self, old, new):
        key = self.key(old)
        if (key not in self.sessions or self.address(key) != old or self.covers(new)
                or old.split(":", 1)[0] != new.split(":", 1)[0]):
            return False
        self.addresses[new] = key
        self.sessions[key] = {"address": new}
        return True

    def follow(self, edges):
        changed = False
        for session in list(self.sessions.values()):
            address = session.get("address")
            while address in edges and self.successor(address, edges[address]):
                address = edges[address]
                changed = True
        return changed

    def seed(self, address, edges, predecessors):
        """Import a confirmed lineage once, including addresses before its current SID."""
        newest = address
        while newest in edges:
            newest = edges[newest]
        chain = [newest]
        while chain[-1] in predecessors:
            chain.append(predecessors[chain[-1]])
        if any(self.covers(old) for old in chain):
            return self.key(address)
        for old in chain:
            self.remember(chain[-1], old)
        return chain[-1]

    def bind_launch(self, launch, address):
        row = self.targets.get(launch)
        if not row or self.address(launch):
            return False
        key = self.key(address)
        if key in self.targets or key in self.sessions:
            exact = self.targets.setdefault(key, row)
            exact["entry"] = {**row["entry"], **exact["entry"]}
            exact["start"] = exact.get("start") or row.get("start")
            exact["start_entry"] = exact.get("start_entry") or row.get("start_entry")
            del self.targets[launch]
        else:
            key = launch
        self.addresses[address] = key
        self.sessions.setdefault(key, {})["address"] = address
        return True

    def lifetime(self, key, address, receipt):
        if key not in self.sessions or self.address(key) != address:
            return False
        current = self.sessions[key]
        if all(current.get(field) == value for field, value in receipt.items()):
            return False
        self.sessions[key] = {"address": address, **receipt}
        return True
