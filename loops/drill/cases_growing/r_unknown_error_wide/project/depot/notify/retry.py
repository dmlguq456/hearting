"""Sending again after a failure."""
import random
from datetime import timedelta

from depot.settings import defaults

PERMANENT = {"bad_address", "blocked", "unsubscribed"}
CAP_SECONDS = 3600


def delays(retries, first=5):
    return [first * 2 ** turn for turn in range(retries)]


def capped(retries, first=5, cap=CAP_SECONDS):
    """The same doubling, never waiting longer than the cap."""
    return [min(cap, delay) for delay in delays(retries, first)]


def jittered(retries, first=5, spread=0.2, rng=None):
    """Delays moved a little at random so that a thousand failures do not come back at once."""
    rng = rng or random.Random()
    found = []
    for delay in capped(retries, first):
        shift = delay * spread
        found.append(max(0.0, delay + rng.uniform(-shift, shift)))
    return found


def worth_retrying(reason):
    """An address that does not exist will not start existing."""
    return reason not in PERMANENT


class Attempts:
    """The record of one notice: what was tried, when and how it went."""

    def __init__(self, notice_id, retries=None):
        self.notice_id = notice_id
        self.limit = defaults.NOTICE["retries"] if retries is None else retries
        self.tries = []

    def record(self, when, ok, reason=""):
        self.tries.append({"when": when, "ok": ok, "reason": reason})
        return self

    @property
    def delivered(self):
        return any(item["ok"] for item in self.tries)

    @property
    def failures(self):
        return sum(1 for item in self.tries if not item["ok"])

    def exhausted(self):
        if self.delivered:
            return False
        if self.tries and not worth_retrying(self.tries[-1]["reason"]):
            return True
        return self.failures > self.limit

    def next_try(self, first=60):
        """The time of the next attempt, or None when there is nothing more to do."""
        if self.delivered or self.exhausted():
            return None
        if not self.tries:
            return None
        wait = capped(self.failures, first)[-1]
        return self.tries[-1]["when"] + timedelta(seconds=wait)

    def describe(self):
        if self.delivered:
            return f"{self.notice_id}: 전달됨 ({len(self.tries)}회 시도)"
        if self.exhausted():
            last = self.tries[-1]["reason"] or "알 수 없음"
            return f"{self.notice_id}: 포기 — {last}"
        return f"{self.notice_id}: 대기 중"


def due(attempts, now):
    """Those whose next try has come."""
    found = []
    for item in attempts:
        when = item.next_try()
        if when is not None and when <= now:
            found.append(item)
    return found


def given_up(attempts):
    """Notices that need a person to phone the customer."""
    return [item.notice_id for item in attempts if item.exhausted()]


def run(send, notice_id, clock, retries=None):
    """Calls `send` until it works or the limit is reached. `send` returns (ok, reason)."""
    record = Attempts(notice_id, retries)
    while True:
        ok, reason = send()
        record.record(clock(), ok, reason)
        if record.delivered or record.exhausted():
            return record


def success_rate(attempts):
    if not attempts:
        return 0.0
    return sum(1 for item in attempts if item.delivered) / len(attempts)


def reasons(attempts):
    """Why sends failed, most common first."""
    counts = {}
    for item in attempts:
        for one in item.tries:
            if not one["ok"]:
                counts[one["reason"]] = counts.get(one["reason"], 0) + 1
    return sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))


def budget(retries, first=5):
    """The longest one notice can stay in the queue, in seconds."""
    return sum(capped(retries, first))


def report(attempts):
    done = sum(1 for item in attempts if item.delivered)
    lines = [f"알림 {len(attempts)}건 중 {done}건 전달 ({success_rate(attempts):.0%})"]
    for reason, number in reasons(attempts):
        lines.append(f"  실패 사유 {reason}: {number}")
    waiting = [item.notice_id for item in attempts if not item.delivered and not item.exhausted()]
    if waiting:
        lines.append(f"  대기 {len(waiting)}건")
    return "\n".join(lines)
