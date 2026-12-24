"""A test's own view of the host's processes.

A shared host runs other tasks' processes, and a scan that meets one it cannot read answers
"unverifiable", as it should. A test of what a scan makes of its own processes sees only those.
"""
import os
from pathlib import Path
from unittest import mock


def scan_only(test, own):
    """Until ``test`` ends, listing ``/proc`` in this process finds only the PIDs in ``own``."""
    listed = Path.iterdir
    patcher = mock.patch.object(Path, "iterdir", lambda path: (
        entry for entry in listed(path)
        if str(path) != "/proc" or not entry.name.isdigit() or int(entry.name) in own))
    patcher.start()
    test.addCleanup(patcher.stop)


class Descendants:
    """The PIDs whose parents lead to this process, read when asked."""

    def __contains__(self, pid):
        while pid > 1:
            if pid == os.getpid():
                return True
            try:
                pid = int(Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()[1])
            except (OSError, ValueError, IndexError):
                return False
        return False
