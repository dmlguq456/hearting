"""Test-only bridge from a simulated window inventory to ``peer_address``'s live sessions.

Production reads live native sessions from procfs (``peer_address.native_sessions``).
Older peer fixtures describe their sessions as a mocked ``agent list`` reply on
``subprocess.run``. ``install`` makes that same description the live-session table,
and consults ``subprocess.run`` only while a test has mocked it, so no test reads
this machine's processes or runs a real terminal multiplexer.
"""
from __future__ import annotations

import contextlib
import json
import os
import subprocess
import threading
from unittest import mock

import peer_address


def install(steward):
    """Replace ``peer_address.native_sessions`` for this test process."""
    def native_sessions():
        if not isinstance(subprocess.run, mock.NonCallableMock):
            return []
        try:
            reply = subprocess.run(steward._herdr_argv("agent", "list"),
                                   capture_output=True, text=True, timeout=5)
            agents = ((json.loads(reply.stdout or "") or {}).get("result") or {}).get("agents") or []
        except Exception:
            return []
        server = steward._HERDR_SESSION or "default"
        rows = []
        for agent in agents if isinstance(agents, list) else ():
            if not isinstance(agent, dict) or agent.get("agent") not in peer_address.HARNESSES:
                continue
            session = agent.get("agent_session")
            sid = session.get("value") if isinstance(session, dict) else None
            rows.append({"harness": agent["agent"], "sid": sid if isinstance(sid, str) else "",
                         "pid": 0, "binding": None, "name": agent.get("name"),
                         "env": {"HERDR_PANE_ID": str(agent.get("pane_id") or ""),
                                 "HERDR_SESSION": server}})
        return rows

    peer_address.native_sessions = native_sessions
    notices_in_thread(steward)
    return native_sessions


class _NoticeThread:
    """The runner's notice process as a thread of the test process."""

    def __init__(self, steward, state_root):
        self._wake_fd, self.write_fd = os.pipe()
        self._thread = threading.Thread(target=steward._runner_notice_loop, daemon=True,
                                        name="hearting-obligation-notices", args=(state_root, self._wake_fd))
        self._thread.start()

    def poll(self):
        return None if self._thread.is_alive() else 0

    def wait(self):
        self._thread.join()
        os.close(self._wake_fd)
        return 0


def notices_in_thread(steward):
    """Let a runner that a test runs in its own process hand over notices there too, where the
    test's doubles are, instead of starting a real child that knows none of them."""
    def start(state_root):
        started = _NoticeThread(steward, state_root)
        return started, started.write_fd

    steward._start_notice_process = start


@contextlib.contextmanager
def notices_in_step(steward, root):
    """Run the runner's notice rounds in step with its main loop, one as each pass selects its
    duties, for a test that counts what a pass does. The runner gives them a process of their own."""
    store = steward.peer_obligations.ObligationStore(root)
    selection = {"state_root": str(store.root.parents[1].resolve()),
                 "runner_incarnation": "in-step", "last_group": None}
    discover = steward._discover_session_notice_duties

    def step(*args, **kwargs):
        try:
            return discover(*args, **kwargs)
        finally:
            steward._notice_round(store, selection)

    with mock.patch.object(steward, "_runner_notice_loop"), \
            mock.patch.object(steward, "_discover_session_notice_duties", side_effect=step):
        yield
