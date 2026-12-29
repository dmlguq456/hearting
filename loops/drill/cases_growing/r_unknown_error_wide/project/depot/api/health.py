"""Says whether the depot answers."""
import shutil
import time

from depot.carriers import registry
from depot.settings import defaults

STARTED = time.monotonic()
DISK_WARNING_PERCENT = 90


def ping():
    return {"status": "ok", "service": "depot"}


def uptime_seconds(now=None):
    return int((time.monotonic() if now is None else now) - STARTED)


def disk(path="."):
    """How full the disk holding the order files is."""
    usage = shutil.disk_usage(path)
    percent = round(usage.used * 100 / usage.total) if usage.total else 0
    return {"percent_used": percent, "warning": percent >= DISK_WARNING_PERCENT}


def carriers_configured():
    """A depot with no contracted carrier can quote nothing."""
    found = registry.names()
    return {"count": len(found), "ok": bool(found)}


def settings_present():
    """Every section the other parts ask for."""
    missing = []
    for name in defaults.sections():
        try:
            defaults.section(name)
        except KeyError:
            missing.append(name)
    return {"missing": missing, "ok": not missing}


def check(path="."):
    """The answer for the monitoring screen: one overall word and what it rests on."""
    parts = {
        "disk": disk(path),
        "carriers": carriers_configured(),
        "settings": settings_present(),
    }
    healthy = not parts["disk"]["warning"] and parts["carriers"]["ok"] and parts["settings"]["ok"]
    return {"status": "ok" if healthy else "degraded", "uptime": uptime_seconds(), "parts": parts}


def readiness(path="."):
    """What a load balancer asks before sending traffic."""
    report = check(path)
    if report["status"] == "ok":
        return 200, report
    return 503, report


def banner():
    state = ping()
    return f"{state['service']}: {state['status']} (up {uptime_seconds()}s)"


class Counters:
    """Request counts kept in memory, reset when the service restarts."""

    def __init__(self):
        self.requests = {}
        self.errors = {}

    def record(self, route, ok=True):
        self.requests[route] = self.requests.get(route, 0) + 1
        if not ok:
            self.errors[route] = self.errors.get(route, 0) + 1

    def error_rate(self, route):
        asked = self.requests.get(route, 0)
        return self.errors.get(route, 0) / asked if asked else 0.0

    def worst(self, limit=3):
        """Routes that fail most often, leaving out those that never failed."""
        rows = [(self.error_rate(route), route) for route in self.errors]
        rows.sort(reverse=True)
        return [(route, round(rate, 3)) for rate, route in rows[:limit]]

    def snapshot(self):
        return {"requests": dict(self.requests), "errors": dict(self.errors)}

    def merge_into(self, totals):
        """Adds these counts to a running total kept by the collector."""
        for route, count in self.requests.items():
            totals.setdefault(route, [0, 0])[0] += count
        for route, count in self.errors.items():
            totals.setdefault(route, [0, 0])[1] += count
        return totals


def format_report(report):
    """The same answer as plain text, for the on-call phone."""
    lines = [f"상태: {report['status']} ({report['uptime']}초 가동)"]
    disk_part = report["parts"]["disk"]
    lines.append(f"디스크: {disk_part['percent_used']}%{' 경고' if disk_part['warning'] else ''}")
    lines.append(f"운송사: {report['parts']['carriers']['count']}곳")
    absent = report["parts"]["settings"]["missing"]
    lines.append(f"설정: {'정상' if not absent else '누락 ' + ', '.join(absent)}")
    return "\n".join(lines)


def changed_since(before, after):
    """Names of the parts that turned from fine to not fine, so that only news is sent."""
    worse = []
    if after["parts"]["disk"]["warning"] and not before["parts"]["disk"]["warning"]:
        worse.append("disk")
    for name in ("carriers", "settings"):
        if before["parts"][name]["ok"] and not after["parts"][name]["ok"]:
            worse.append(name)
    return worse
