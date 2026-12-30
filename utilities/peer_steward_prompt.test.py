#!/usr/bin/env python3
"""peer-steward kill, prompt resolution, notice carrier, obligation and clear/continue tests.

Split from peer_steward.test.py, which keeps the shared fixtures, helpers and
screen constants, so the parts run on separate CI shards. Test class and method
names are unchanged.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import importlib.util
import itertools
import sys
import unittest
from pathlib import Path

# A suite that borrows classes from both parts gets one fixture instance, so
# both see the same loaded peer-steward module.
FIXTURE = sys.modules.get("peer_steward_test_fixture")
if FIXTURE is None:
    _FIXTURE_SPEC = importlib.util.spec_from_file_location(
        "peer_steward_test_fixture", Path(__file__).resolve().with_name("peer_steward.test.py"))
    FIXTURE = importlib.util.module_from_spec(_FIXTURE_SPEC)
    sys.modules[_FIXTURE_SPEC.name] = FIXTURE
    _FIXTURE_SPEC.loader.exec_module(FIXTURE)
# The classes below use the fixture module's imports, helpers and constants by
# their bare names, as they did before the split. Its own test classes are not
# imported, so they run only in peer_steward.test.py.
globals().update({name: value for name, value in vars(FIXTURE).items()
                  if not name.startswith("__")
                  and not (isinstance(value, type) and issubclass(value, unittest.TestCase))})
import peer_address  # noqa: E402

sys.modules.setdefault(peer_steward.__name__, peer_steward)


def _install_native_seats(test, rows, tags=None):
    """Simulated Hearting records for ``peer_address`` (no procfs, no multiplexer).

    ``rows()`` returns the fixture's live-session table (``agent list`` shaped rows):
    each row with a session id is a live native session whose registry name is the
    row's ``name`` and whose own environment carries the row's pane on the current
    server. ``tags`` maps a Fleet number to ``(harness, sid)``; it is a record, so it
    resolves whether or not the session is live. Presence follows the live table."""
    tags = {} if tags is None else tags

    def live():
        server = peer_address.caller_endpoint(server=peer_steward._HERDR_SESSION)["server"]
        found = []
        for row in rows() or ():
            if not isinstance(row, dict) or row.get("agent") not in peer_address.HARNESSES:
                continue
            session = row.get("agent_session")
            sid = session.get("value") if isinstance(session, dict) else None
            found.append({"harness": row["agent"], "sid": sid or "", "pid": 0, "binding": None,
                          "name": row.get("name"),
                          "env": {"HERDR_PANE_ID": str(row.get("pane_id") or ""),
                                  "HERDR_SESSION": server}})
        return found

    def registry_name(harness, sid):
        names = {row["name"] for row in live()
                 if (row["harness"], row["sid"]) == (harness, sid) and row["name"]}
        return next(iter(names)) if len(names) == 1 else None

    def resolve_tag(tag):
        seat = tags.get(tag.lower())
        if seat is None:
            return None, "fleet-tag-not-found"
        return {"harness": seat[0], "session_id": seat[1]}, None

    def presence(harness, sid, **_kwargs):
        return "present" if any((row["harness"], row["sid"]) == (harness, sid)
                                for row in live()) else "absent"

    for name, value in (("native_sessions", live), ("_registry_name", registry_name),
                        ("_resolve_tag", resolve_tag), ("presence", presence)):
        patch = mock.patch.object(peer_address, name, side_effect=value)
        patch.start()
        test.addCleanup(patch.stop)
    owner = mock.patch.object(peer_steward, "_prompt_codex_native_owner", return_value=None)
    owner.start()
    test.addCleanup(owner.stop)
    return tags


class KillFixtureTest(_WatchMixin, unittest.TestCase):
    """Detached native observer lifetime, reattachment, and wake ownership."""

    def _native_env(self):
        env = self._env("held")
        site = self.tmp_root / "native-watch-site"
        site.mkdir(exist_ok=True)
        env["TEST_NATIVE_PID"] = str(self.shell.pid)
        env["TEST_UTILITIES_ROOT"] = str(_HERE)
        (site / "sitecustomize.py").write_text(
            "import os, sys\n"
            "pid=int(os.environ['TEST_NATIVE_PID'])\n"
            "start=open(f'/proc/{pid}/stat').read().rsplit(') ',1)[1].split()[19]\n"
            "namespace=os.readlink(f'/proc/{pid}/ns/pid')\n"
            "utilities=os.environ['TEST_UTILITIES_ROOT']\n"
            "sys.path.insert(0,utilities) if utilities not in sys.path else None\n"
            "import peer_address, peer_steward_native\n"
            "peer_address.resolve=lambda target,**kw: ({'harness':'claude','session_id':'sid-fake','pane':'w1:p9'},None) if target=='peer-a' else (None,'target-not-found')\n"
            "peer_steward_native.native_agent=lambda harness,sid,*,pane=None,server=None: {'result':{'agent':{'agent':harness,'agent_status':'working','agent_session':{'value':sid},'name':'peer-a','pane_id':pane or 'w1:p9','pid':pid,'pid_start':start,'pid_namespace':namespace}}} if (harness,sid)==('claude','sid-fake') else None\n"
            "if os.environ.get('TEST_REFUSE_ARM_WRITE') and b'__watch-run' in open('/proc/self/cmdline','rb').read().split(b'\\0'):\n"
            " import errno, re\n"
            " old=os.replace\n"
            " def replace(src,dst,*a,**kw):\n"
            "  if re.fullmatch(r'[0-9a-f]{16}\\.json',os.path.basename(str(dst))): raise OSError(errno.ENOSPC,'fixture')\n"
            "  return old(src,dst,*a,**kw)\n"
            " os.replace=replace\n",
            encoding="utf-8")
        env["PYTHONPATH"] = os.pathsep.join(
            item for item in (str(site), env.get("PYTHONPATH")) if item)
        return env

    def _run(self, *argv, env=None, timeout=30, **kw):
        return subprocess.run([sys.executable, str(_HERE / "peer-steward.py"), *argv],
                              capture_output=True, text=True,
                              env=env or self._native_env(), timeout=timeout, **kw)

    def _spawn_caller(self, subcommand):
        script = (
            "import subprocess,sys;"
            f"p=subprocess.run([sys.executable,{str(_HERE / 'peer-steward.py')!r},"
            f"{subcommand!r},'peer-a'],capture_output=True,text=True);"
            "open(%r,'w').write(p.stdout);" % str(self.tmp_root / "caller.out")
            + "import time;time.sleep(300)"
        )
        return subprocess.Popen([sys.executable, "-c", script], env=self._native_env(),
                                start_new_session=True)

    def _run_spawner(self, argv, after_spawn, env=None):
        source = (
            "import importlib.util,os,signal,subprocess,sys\n"
            f"sys.path.insert(0,{str(_HERE)!r})\n"
            "spec=importlib.util.spec_from_file_location('peer_steward_spawner',"
            f"{str(_HERE / 'peer-steward.py')!r})\n"
            "module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)\n"
            "real_popen=subprocess.Popen\n"
            "def popen(command,*args,**kwargs):\n"
            " process=real_popen(command,*args,**kwargs)\n"
            " if '__watch-run' in command:\n"
            f"  {after_spawn}\n"
            " return process\n"
            "subprocess.Popen=popen\n"
            f"sys.exit(module.main({list(argv)!r}))\n"
        )
        return subprocess.run([sys.executable, "-c", source], env=env or self._native_env(),
                              capture_output=True, text=True, timeout=30)

    def _armed(self):
        proc = self._run("watch", "peer-a")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        fields = self._fields(proc.stdout)
        watch_id = fields["watch_id"]
        path = self.watch_root / f"{watch_id}.json"
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if path.exists():
                arm = json.loads(path.read_text())
                if (arm.get("watcher") or {}).get("pid"):
                    return arm
            time.sleep(0.02)
        self.fail("native watch arm did not name its observer")

    def test_watcher_survives_sigkill_of_callers_process_group(self):
        caller = self._spawn_caller("watch")
        deadline = time.monotonic() + 10
        arms = []
        while time.monotonic() < deadline:
            arms = self._arm_records()
            if arms and (json.loads(arms[0].read_text()).get("watcher") or {}).get("pid"):
                break
            time.sleep(0.02)
        self.assertTrue(arms, "watch never armed")
        arm = json.loads(arms[0].read_text())
        pid, start = arm["watcher"]["pid"], arm["watcher"]["pid_start"]
        os.killpg(os.getpgid(caller.pid), signal.SIGKILL)
        caller.wait(timeout=10)
        self.assertTrue(peer_steward._pid_identity_ok(pid, start))
        self.assertEqual(arm["observer_protocol"], 3)
        observation_path = self.watch_root / f"{arm['watch_id']}.observation.json"
        deadline = time.monotonic() + 3
        observation = {}
        while not observation_path.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        if observation_path.exists():
            observation = json.loads(observation_path.read_text())
            self.assertEqual((observation.get("native_wait") or {}).get("state"), "armed")
        self.assertTrue(peer_steward.settle_steward_exited_watch(arm["watch_id"]))
        self.assertEqual(self._wait_for_receipt(arm["watch_id"])["state"], "steward-exited")

    def test_reattach_replaces_only_observer_and_never_starts_a_native_wait_child(self):
        arm = self._armed()
        watch_id, first_pid = arm["watch_id"], arm["watcher"]["pid"]
        os.kill(first_pid, signal.SIGKILL)
        deadline = time.monotonic() + 5
        while peer_steward._pid_identity_ok(first_pid, arm["watcher"]["pid_start"]) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertFalse(peer_steward._pid_identity_ok(first_pid, arm["watcher"]["pid_start"]))
        peer_steward._HERDR_SESSION = None
        with mock.patch.object(peer_steward, "native_agent", side_effect=lambda h,sid,**kw:
                {"result":{"agent":{"agent":h,"agent_status":"working","agent_session":{"value":sid},
                 "name":"peer-a","pane_id":"w1:p9","pid":self.shell.pid,
                 "pid_start":peer_steward._proc_start_ticks(self.shell.pid),
                 "pid_namespace":os.readlink(f"/proc/{self.shell.pid}/ns/pid")}}}):
            peer_steward._ensure_watch_observers()
        replacement = json.loads((self.watch_root / f"{watch_id}.json").read_text())
        self.assertEqual(replacement["watch_id"], watch_id)
        self.assertGreaterEqual(replacement.get("observer_generation", 1), 2)
        self.assertNotEqual(replacement["watcher"]["pid"], first_pid)
        observation_path = self.watch_root / f"{watch_id}.observation.json"
        if observation_path.exists():
            record = json.loads(observation_path.read_text())["native_wait"]
            self.assertEqual(record["state"], "armed")
            self.assertNotIn("pid", record)
        # No native wait child and no Herdr call of any kind (the call guard stayed empty).
        self.assertEqual(self.calllog.read_text() if self.calllog.exists() else "", "")

    def test_failed_self_naming_releases_lock_so_the_same_watch_can_reattach(self):
        arm = self._armed()
        watch_id = arm["watch_id"]
        old_pid, old_start = arm["watcher"]["pid"], arm["watcher"]["pid_start"]
        os.kill(old_pid, signal.SIGKILL)
        deadline = time.monotonic() + 5
        while peer_steward._pid_identity_ok(old_pid, old_start) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertFalse(peer_steward._pid_identity_ok(old_pid, old_start))
        env=self._native_env(); env["TEST_REFUSE_ARM_WRITE"] = "1"
        spawner=self._run_spawner(["rearm",watch_id],"os.kill(os.getpid(),signal.SIGKILL)",env=env)
        self.assertEqual(spawner.returncode,-signal.SIGKILL,spawner.stdout+spawner.stderr)
        lock=self.watch_root/f"{watch_id}.lock"
        deadline=time.monotonic()+5
        while peer_steward._lock_held(lock) and time.monotonic()<deadline: time.sleep(0.02)
        self.assertFalse(peer_steward._lock_held(lock))
        self.assertTrue(self._run("rearm",watch_id).returncode in {0,3})


class F100cPromptAndResolutionTest(_TmpRootMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        for key in ("AGENT_DISPATCH_CALLER_HARNESS", "AGENT_DISPATCH_CURRENT_HARNESS",
                    "CLAUDE_SESSION_ID", "CODEX_SESSION_ID", "OPENCODE_SESSION_ID"):
            os.environ.pop(key, None)
        runner = mock.patch.object(peer_steward.peer_obligations, "ensure_normal_runner", return_value=False)
        runner.start()
        self.addCleanup(runner.stop)
        # These tests replace herdr's RPC and native observations below. Declare
        # the executable boundary too; the isolated runner strips workstation PATH.
        herdr = mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr")
        herdr.start()
        self.addCleanup(herdr.stop)
        self._readiness_patch = mock.patch.object(
            peer_steward, "_pane_readiness",
            return_value=SimpleNamespace(state="ready", reason=""))
        self._readiness_patch.start()
        self.addCleanup(self._readiness_patch.stop)
        self._native_sid_by_harness = {}
        self._native_sid_by_pid = {}
        self._codex_server_observations = []
        self._pane_pid = {}
        self._census_panes = [{"pane_id": "w1:pX", "agent": "claude",
                               "agent_session": {"kind": "id", "value": "sid-child"},
                               "agent_status": "idle", "cwd": "/fixture"}]

        def census(session=None):
            return SimpleNamespace(
                endpoint=peer_steward.herdr_observation.endpoint_name(session),
                complete=True, observed_at=time.monotonic(),
                panes=tuple(dict(row) for row in self._census_panes))

        self._census_patch = mock.patch.object(
            peer_steward.herdr_observation, "pane_census", side_effect=census)
        self._census_patch.start()
        self.addCleanup(self._census_patch.stop)

        from fleet import process_identity as native_identity

        def process_identity(pid, harness):
            sid = self._native_sid_by_pid.get(pid, self._native_sid_by_harness.get(harness))
            if sid:
                return SimpleNamespace(confidence=native_identity.PROVEN, session_id=sid)
            return SimpleNamespace(confidence=native_identity.HARNESS_ONLY, session_id="")

        self._native_identity_patch = mock.patch.object(
            native_identity, "process_identity", side_effect=process_identity)
        self._native_identity_patch.start()
        self.addCleanup(self._native_identity_patch.stop)
        # Patch the module function where the production helper imports it.
        import pane_ownership
        self._codex_identity_patch = mock.patch.object(
            pane_ownership, "current_codex_thread",
            side_effect=lambda _pane, pid=None, server=None, **_kw:
            (self._codex_server_observations.append(server),
             self._native_sid_by_pid.get(pid, self._native_sid_by_harness.get("codex", "")) or "")[1])
        self._codex_identity_patch.start()
        self.addCleanup(self._codex_identity_patch.stop)
        self._listed_rows = []
        self._tags = _install_native_seats(self, lambda: self._listed_rows)

    def _set_inventory(self, rows):
        self._listed_rows = list(rows)
        self._census_panes = []
        for index, row in enumerate(rows):
            pid = 40000 + index
            self._pane_pid[row["pane_id"]] = pid
            sid = row.get("agent_session") or {}
            sid = sid.get("value") if isinstance(sid, dict) else None
            if sid:
                self._native_sid_by_pid[pid] = sid
                self._native_sid_by_harness[row["agent"]] = sid
            census = {"pane_id": row["pane_id"], "agent": row["agent"],
                      "agent_status": "idle", "cwd": "/fixture"}
            if sid:
                census["agent_session"] = {"kind": "id", "value": sid}
            self._census_panes.append(census)

    def _target_for(self, pane):
        row = next((item for item in self._census_panes if item["pane_id"] == pane), None)
        if row is None:
            return "agent-not-found", {"harness": "-", "session_id": "-",
                                       "name": pane, "pane": "-"}, 2, None
        listed = next((item for item in getattr(self, "_listed_rows", ())
                       if item.get("pane_id") == pane), {})
        identity = row.get("agent_session") or {}
        return row.get("agent_status", "idle"), {
            "harness": row["agent"], "session_id": identity.get("value") or "-",
            "name": listed.get("name") or pane, "pane": pane}, 0, None

    def _pane_info_for(self, pane):
        pid = self._pane_pid.setdefault(pane, 41000 + len(self._pane_pid))
        return {"pane_id": pane, "shell_pid": os.getpid(),
                "foreground_process_group_id": pid,
                "foreground_processes": [{"pid": pid, "argv": ["claude"]}]}

    def _fake_run(self, payload, calls=None):
        agent = payload["result"]["agent"]
        self._listed_rows = [agent]
        self._set_inventory([agent])
        sid = (agent.get("agent_session") or {}).get("value")
        if sid:
            self._native_sid_by_pid[os.getpid()] = sid
            # The pane's own foreground pid carries the same native session; the
            # OpenCode send path now proves it exactly like Claude's.
            self._native_sid_by_pid.setdefault(
                self._pane_pid.get(agent.get("pane_id"), 40000), sid)
            self._native_sid_by_harness[agent.get("agent")] = sid

        def run(argv, **kwargs):
            if calls is not None:
                calls.append(argv)
            command = list(argv)
            if command[:2] == ["herdr", "--session"]:
                command = command[3:]
            elif command[:1] == ["herdr"]:
                command = command[1:]
            if command[:2] == ["agent", "list"]:
                return _herdr_json({"result": {"agents": [agent]}})
            if command[:2] == ["pane", "list"]:
                return _herdr_json({"result": {"panes": self._census_panes}})
            if command[:2] == ["agent", "get"]:
                return _herdr_json(payload)
            if command[:2] == ["pane", "process-info"]:
                pid = os.getpid()
                return _herdr_json({"result": {"process_info": {
                    "pane_id": "w1:pX", "shell_pid": pid,
                    "foreground_process_group_id": os.getpgrp(),
                    "foreground_processes": [{"pid": pid, "argv": ["python3", "peer_steward.test"]}],
                }}})
            return subprocess.CompletedProcess(argv, 0, stdout="{}", stderr="")
        return run

    @staticmethod
    def _codex_process_info(pids, pane="w1:pX"):
        return {"pane_id": pane, "shell_pid": os.getpid(),
                "foreground_process_group_id": pids[0],
                "foreground_processes": [{"pid": pid, "argv": ["codex"]} for pid in pids]}

    def _run_immediate_codex_restart(self, scenario):
        """An exact Codex thread outside a shell: its native owner process (pid, birth)
        read at resolution is re-read immediately before the queue add."""
        peer_steward._HERDR_SESSION = "selected"
        sid = "codex-thread-original"
        first = (41002, "birth-after-restart")
        later = {"same-thread": first, "changed-owner": (41003, "birth-replacement"),
                 "unknown-proof": None}[scenario]
        proofs, submissions = [], []

        def owner(thread):
            proofs.append(thread)
            return first if len(proofs) == 1 else later

        def submit(_socket, **kwargs):
            if kwargs["allow_add"]:
                kwargs["before_add"]()
                submissions.append(kwargs)
            return {"status": "queued"}

        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(peer_steward, "_prompt_codex_native_owner",
                                                   side_effect=owner))
            stack.enter_context(mock.patch.object(peer_steward, "_current_session_identity",
                                                   return_value=("sender-session", "claude")))
            stack.enter_context(mock.patch.object(peer_steward, "_from_name", return_value="sender"))
            stack.enter_context(mock.patch("codex_queue_dispatch.resolve_queue_socket",
                                           return_value="fixture-socket"))
            stack.enter_context(mock.patch("codex_queue_delivery.send_at_least_once", side_effect=submit))
            stack.enter_context(mock.patch("builtins.print"))
            rc = peer_steward.main([
                "prompt", "codex:" + sid, "[steer] same Codex thread through a process restart " + scenario])

        record = self._all_records()[-1]
        ref = record["transfer_ref"]
        return rc, proofs, submissions, ref, peer_steward.peer_message._read_pending(ref)

    def _run_deferred_codex_restart(self, scenario):
        """The courier queues a retained row on its sealed thread id, whatever process now runs it."""
        self._readiness_patch.stop()
        peer_steward._HERDR_SESSION = "selected"
        sid = "codex-thread-original"
        pane = "w1:pDeferred"
        sender = {"harness": "claude", "session_id": "sender-session", "name": "sender"}
        recipient = {"harness": "codex", "session_id": sid,
                     "name": "child", "pane_id": pane}
        _text, ref = peer_steward.peer_message.prepare_peer_message(
            "[steer] same Codex thread through deferred resume", sender, recipient, defer=True)
        row = peer_steward.peer_message._read_pending(ref)
        store = peer_steward.peer_obligations.ObligationStore()
        duty = store.create("message-" + ref, "message",
            {"server": "selected", "pane": pane, "harness": "codex", "session_id": sid},
            {"ref": ref, "body_digest": row["body_sha256"], "target": pane,
             "from": sender, "to": row["to"]})
        submissions = []

        def submit(_socket, **kwargs):
            if kwargs["allow_add"]:
                kwargs["before_add"]()
                submissions.append(kwargs)
            return {"status": "queued"}

        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(
                peer_steward, "_retire_pane_info", side_effect=AssertionError("no window is read")))
            stack.enter_context(mock.patch("codex_queue_dispatch.resolve_queue_socket",
                                           return_value="fixture-socket"))
            stack.enter_context(mock.patch("codex_queue_delivery.send_at_least_once", side_effect=submit))
            peer_steward._resume_message_obligation(duty, store)

        return store, duty, [], submissions, ref, peer_steward.peer_message._read_pending(ref)

    @staticmethod
    def _pane_io_calls(calls):
        return [argv for argv in calls if argv[:3] in (
            ["herdr", "agent", "prompt"], ["herdr", "pane", "send-text"],
            ["herdr", "pane", "send-keys"], ["herdr", "agent", "send-text"],
            ["herdr", "agent", "send-keys"],
        )]

    @staticmethod
    def _inventory_row(harness="claude", sid="sid-child", name="child", pane="w1:pX"):
        return {"agent": harness, "name": name, "pane_id": pane,
                "agent_session": ({"agent": harness, "kind": "id", "value": sid}
                                  if sid else None)}

    @staticmethod
    def _current_target(harness="claude", sid="sid-child", name="child", pane="w1:pX"):
        return "idle", {"harness": harness, "session_id": sid or "-",
                         "name": name, "pane": pane}, 0, None

    @contextlib.contextmanager
    def _current_claude_resume(self, *, fork=False):
        """Real shared registry/tap reader; private native files and observed own PID."""
        from fleet.collectors import claude, procscan
        self._native_identity_patch.stop()
        self._readiness_patch.stop()
        pane, pid = "w1:pResume", os.getpid()
        old = "11111111-1111-4111-8111-111111111111"
        new = "22222222-2222-4222-8222-222222222222"
        start = peer_steward._proc_start_ticks(pid)
        home = self.tmp_root / "native-claude"
        (home / "sessions").mkdir(exist_ok=True, parents=True)
        (home / ".statusline").mkdir(exist_ok=True)
        registry = home / "sessions" / f"{pid}.json"
        argv = ["/usr/bin/claude", "--resume", old] + (["--fork-session"] if fork else [])
        foreground = {"pid": pid, "start": start, "argv": argv}
        info = {"pane_id": pane, "shell_pid": pid,
                "foreground_processes": [{"pid": pid, "argv": argv}]}
        observation = {"state": "idle", "label": old, "screen": CLAUDE_EMPTY}

        def select(mode):
            registry.unlink(missing_ok=True)
            for path in (home / ".statusline").glob("*.json"):
                path.unlink()
            if mode.startswith("registry"):
                sid = new if mode == "registry-new" else old
                registry.write_text(json.dumps({"pid": pid, "procStart": start,
                    "sessionId": sid, "cwd": str(home)}))
            taps = ([old, new] if mode == "conflict" else
                    [new] if mode == "tap-new" else [old] if mode == "tap" else [])
            for sid in taps:
                (home / ".statusline" / f"{sid}.json").write_text(json.dumps(
                    {"pid": pid, "proc_start": start, "session_id": sid}))

        def target(_target):
            return observation["state"], {"harness": "claude", "session_id": observation["label"],
                "pane": pane, "name": "resumed"}, 0, None

        select("registry")
        with mock.patch.object(claude, "_home", return_value=str(home)), \
             mock.patch.object(procscan, "_comm_of", return_value="fixture"), \
             mock.patch.object(procscan, "_read_cwd", return_value=(str(home), None)), \
             mock.patch.object(procscan.claude_process_identity, "observe_process", return_value=None), \
             mock.patch.object(peer_steward, "_retire_target", side_effect=target), \
             mock.patch.object(peer_steward, "_retire_pane_info", return_value=info), \
             patch_split(peer_steward, "_retire_process_record", return_value=foreground), \
             mock.patch.object(peer_steward, "_prompt_foreground", return_value=foreground), \
             mock.patch.object(peer_steward, "_agent_state",
                               side_effect=lambda _: (observation["state"], pane)), \
             mock.patch.object(peer_steward, "_read_screen",
                 side_effect=lambda _: peer_steward._screen_lines(observation["screen"])), \
             mock.patch.object(peer_steward.peer_obligations, "bound_work_for_pane",
                               return_value=((), "observed")), \
             mock.patch.object(peer_steward, "_herdr_prompt", return_value=(0, {})) as send:
            yield pane, old, new, select, observation, send

    def test_claude_resume_uses_current_pid_start_registry_and_tap_evidence(self):
        with self._current_claude_resume() as (pane, old, new, select, observation, send):
            for mode in ("registry", "tap"):
                with self.subTest(mode=mode):
                    select(mode)
                    candidate, error = peer_steward._prompt_current_candidate(
                        pane, expected_harness="claude", expected_sid=old)
                    self.assertIsNone(error)
                    self.assertEqual(candidate["session_id"], old)
                    reason, proof = peer_steward._native_idle_prompt_guard(pane, "claude", old, pane)
                    self.assertIsNone(reason)
                    self.assertEqual(proof["session_id"], old)
            # A PID-bound current selection outranks the delayed launch/pane label.
            select("registry-new")
            candidate, error = peer_steward._prompt_current_candidate(pane, expected_sid=new)
            self.assertIsNone(error)
            self.assertEqual(candidate["session_id"], new)
            send.assert_not_called()

    def test_unsent_claude_message_reenters_guarded_sender_once_then_only_observes(self):
        import session_shell
        peer = peer_steward.peer_message
        pane, sid = "w1:pReplay", "resumed-native"
        sender = {"harness": "codex", "session_id": "requester"}
        recipient = {"harness": "claude", "session_id": sid, "pane_id": pane}
        text, ref = peer.prepare_peer_message("[steer] correction", sender, recipient, defer=True)
        row = peer._read_pending(ref)
        store = peer_steward.peer_obligations.ObligationStore()
        duty = peer_steward._schedule_message_obligation(row, pane, pane)
        binding = {"harness": "claude", "sid": sid, "host_pid": 1}
        delivered = []

        def host(ref_, harness, sid_):
            # The shell host's status/inject accepted the sealed text once.
            delivered.append((ref_, harness, sid_, peer._read_pending(ref_)["text"]))
            with peer.pending_lock(ref_):
                peer._save_pending(dict(peer._read_pending(ref_), state="queued",
                                        receipt="session-shell-injected"))
            return {"ok": True}
        with mock.patch.object(session_shell, "exact_binding", return_value=(binding, "")), \
             mock.patch.object(session_shell, "deliver_pending", side_effect=host), \
             mock.patch.object(peer_steward, "_herdr_prompt",
                               side_effect=AssertionError("no window input")):
            peer_steward._resume_message_obligation(duty, store)
            peer_steward._resume_message_obligation(store.get(duty["id"]), store)
        self.assertEqual(delivered, [(ref, "claude", sid, text)])
        self.assertEqual(peer._read_pending(ref)["state"], "queued")
        self.assertEqual(store.get(duty["id"])["observation"]["state"], "queued")

    def test_name_resolution_uses_matching_native_proof_when_inventory_label_is_late(self):
        row = self._inventory_row(sid="late-label", name="child")
        self._set_inventory([row])
        self._census_panes[0]["agent_session"]["value"] = "current-native"
        self._native_sid_by_pid[40000] = "current-native"
        stale = ("idle", {"harness": "claude", "session_id": "late-label",
                          "name": "child", "pane": "w1:pX"}, 0, None)
        with mock.patch.object(peer_steward, "_prompt_agent_inventory", return_value=([row], None)), \
             mock.patch.object(peer_steward, "_retire_target", return_value=stale), \
             mock.patch.object(peer_steward, "_retire_pane_info", side_effect=self._pane_info_for):
            current, error, _panes = peer_steward._resolve_prompt_target("child")
            self.assertIsNone(error)
            self.assertEqual(current["session_id"], "current-native")
            self._native_sid_by_pid[40000] = "actually-other"
            current, error, _panes = peer_steward._resolve_prompt_target("child")
            self.assertIsNone(current)
            self.assertEqual(error, "target-identity-changed")

    def test_korean_display_name_resolves_by_registered_slug(self):
        # The receipt names the session "새 세션" but herdr registered it under
        # its slug; prompt by the display name must still find it.
        slug = peer_steward._herdr_agent_name("새 세션")
        row = self._inventory_row(sid="sid-child", name=slug)
        self._set_inventory([row])
        with mock.patch.object(peer_steward, "_prompt_agent_inventory",
                               return_value=([row], None)), \
             mock.patch.object(peer_steward, "_retire_target", side_effect=self._target_for), \
             mock.patch.object(peer_steward, "_retire_pane_info", side_effect=self._pane_info_for):
            current, error, _panes = peer_steward._resolve_prompt_target("새 세션")
        self.assertIsNone(error)
        self.assertEqual((current["session_id"], current["pane"]), ("sid-child", "w1:pX"))

    def test_native_process_wins_over_stale_label_but_other_native_sid_is_protected(self):
        ident = {"harness": "claude", "session_id": "stale-label", "pane": "w1:pX", "name": "peer"}
        info = self._pane_info_for("w1:pX")
        pid = info["foreground_processes"][0]["pid"]
        self._native_sid_by_pid[pid] = "expected"
        candidate, error = peer_steward._prompt_current_candidate(
            "w1:pX", expected_harness="claude", expected_sid="expected",
            target_observation=("idle", ident), pane_info=info)
        self.assertIsNone(error)
        self.assertEqual(candidate["session_id"], "expected")
        self._native_sid_by_pid[pid] = "other-native"
        candidate, error = peer_steward._prompt_current_candidate(
            "w1:pX", expected_sid="expected", target_observation=("idle", ident), pane_info=info)
        self.assertIsNone(candidate)
        self.assertEqual(error, "target-identity-changed")

    def _native_address_retry_observations(self, stack):
        """One live Codex session named ``child`` on window w1:pX of server ``selected``."""
        self._readiness_patch.stop()
        peer_steward._HERDR_SESSION = "selected"
        row = self._inventory_row(harness="codex", sid="exact-native-thread")
        self._set_inventory([row])
        stack.enter_context(mock.patch.object(peer_steward, "_current_session_identity", return_value=("original-sender", "claude")))
        stack.enter_context(mock.patch.object(peer_steward, "_from_name", return_value="sender"))
        stack.enter_context(mock.patch("codex_queue_dispatch.resolve_queue_socket", return_value="fixture-socket"))
        stack.enter_context(mock.patch("builtins.print"))

    def test_native_queue_failure_duty_recovers_without_process_sid_and_preserves_wire(self):
        import codex_queue_delivery as queue
        peer = peer_steward.peer_message
        # A queue that did not take the row, or raised before taking it, leaves it
        # pending: the receipt is queued for the carrier and one duty keeps it.
        for failure, expected in (("retryable", 0), ("unverified", 0), ("raises", 0), ("rpc-error", 0)):
            with self.subTest(failure=failure), contextlib.ExitStack() as stack:
                self._native_address_retry_observations(stack)
                # Older same-sender rows from sibling subtests would be delivered first;
                # this fixture counts one row's RPC sequence (promotion has its own tests).
                stack.enter_context(mock.patch.object(peer, "_promote_prior_codex_rows", return_value=[]))
                submissions = []
                def submit(_socket, **kwargs):
                    submissions.append(kwargs)
                    kwargs["before_add"]()
                    return {"status": "queued"}
                send = stack.enter_context(mock.patch.object(queue, "send_at_least_once", side_effect=submit))
                args = peer_steward.build_parser().parse_args([
                    "prompt", "child", "original correction " + failure, "--ref", "original-ref"])
                if failure == "rpc-error":
                    with mock.patch.object(queue, "send_at_least_once", side_effect=queue.QueueDeliveryError("queue-outage")):
                        code = peer_steward.cmd_prompt(args)
                else:
                    with mock.patch.object(peer, "deliver_pending_codex",
                            side_effect=OSError("queue-outage") if failure == "raises" else None,
                            return_value={"status": failure, "reason": "queue-outage"}):
                        code = peer_steward.cmd_prompt(args)
                self.assertEqual(code, expected)
                original, = [r for r in peer._pending_rows()
                             if r["source_sha256"] == hashlib.sha256(args.text.encode()).hexdigest()]
                ref = original["ref"]
                self.assertEqual(original["state"], "pending")
                store = peer_steward.peer_obligations.ObligationStore()
                duties = [d for d in store.list() if d["intent"].get("ref") == ref]
                self.assertEqual(len(duties), 1, "a sealed pending row keeps its courier duty")
                duty, = duties
                self.assertEqual((duty["intent"]["identity"]["harness"],
                                  duty["intent"]["identity"]["session_id"]), ("codex", "exact-native-thread"))
                self.assertEqual(duty["intent"]["identity"]["server"], "selected")
                peer_steward._resume_message_obligation(duty, store)
                self.assertEqual(send.call_count, 1)
                self.assertEqual(submissions[0]["thread_id"], "exact-native-thread")
                self.assertEqual(submissions[0]["client_message_id"], "delivery-peer-" + ref)
                self.assertEqual(submissions[0]["message"], original["text"])
                latest = peer._read_pending(ref)
                for key in ("ref", "text", "refs", "body_sha256", "source_sha256", "from", "to"):
                    self.assertEqual(latest[key], original[key])
                self.assertEqual(latest["state"], "queued")
                peer_steward._resume_message_obligation(store.get(duty["id"]), store)
                self.assertEqual(send.call_count, 1)  # Submitted rows are observed only.
                self.assertEqual(store.get(duty["id"])["state"], "pending")
                self.assertEqual(store.get(duty["id"])["observation"]["state"], "queued")

    def test_unresolved_native_address_becomes_exact_in_the_existing_duty(self):
        import codex_queue_delivery as queue
        peer = peer_steward.peer_message
        with contextlib.ExitStack() as stack:
            self._native_address_retry_observations(stack)
            saved_rows = self._listed_rows
            self._set_inventory([])
            args = peer_steward.build_parser().parse_args(["prompt", "child", "preserved unresolved correction"])
            send = stack.enter_context(mock.patch.object(queue, "send_at_least_once", return_value={"status": "queued"}))
            self.assertEqual(peer_steward.cmd_prompt(args), 5)
            store = peer_steward.peer_obligations.ObligationStore()
            duty, = [d for d in store.list() if d["intent"]["kind"] == "message"]
            original = peer._read_pending(duty["intent"]["ref"])
            send.assert_not_called()
            self._set_inventory(saved_rows)
            peer_steward._resume_message_obligation(duty, store)
            self.assertEqual(send.call_count, 1)
            row = peer._read_pending(duty["intent"]["ref"])
            self.assertEqual(row["to"], original["to"])
            self.assertEqual(row["text"], original["text"])
            self.assertEqual(row["body_sha256"], original["body_sha256"])
            self.assertEqual(peer.pending_delivery_recipient(row)["session_id"], "exact-native-thread")

    def test_unresolved_retries_keep_one_ref_duty_and_native_submission_on_caller_or_runner_recovery(self):
        import codex_queue_delivery as queue
        peer = peer_steward.peer_message
        for recovery, submitted in ((r, s) for r in ("caller", "runner") for s in ("queued", "ambiguous")):
            with self.subTest(recovery=recovery, submitted=submitted), contextlib.ExitStack() as stack:
                self._native_address_retry_observations(stack)
                # Older same-sender rows from sibling subtests would be delivered first;
                # this fixture counts one row's RPC sequence (promotion has its own tests).
                stack.enter_context(mock.patch.object(peer, "_promote_prior_codex_rows", return_value=[]))
                saved_rows = self._listed_rows
                self._set_inventory([])
                args = peer_steward.build_parser().parse_args([
                    "prompt", "child", "original unresolved " + recovery + submitted, "--ref", "stable-request"])
                store = peer_steward.peer_obligations.ObligationStore()
                submissions = []
                observations = []
                def submit(_socket, **kwargs):
                    observations.append(kwargs["allow_add"])
                    if kwargs["allow_add"]:
                        kwargs["before_add"]()
                        submissions.append(kwargs)
                        if submitted == "ambiguous":
                            raise queue.QueueDeliveryError("submitted-but-unverified", ambiguous=True)
                    return {"status": "queued"}
                stack.enter_context(mock.patch.object(queue, "send_at_least_once", side_effect=submit))
                for _ in range(3):
                    self.assertEqual(peer_steward.cmd_prompt(args), 5)
                duties = [d for d in store.list()
                          if d["intent"].get("refs") == ["stable-request"]
                          and peer._read_pending(d["intent"]["ref"])["source_sha256"]
                          == hashlib.sha256(args.text.encode()).hexdigest()]
                duty, = duties
                original = peer._read_pending(duty["intent"]["ref"])
                self.assertFalse(submissions)
                self._set_inventory(saved_rows)
                if recovery == "caller":
                    self.assertEqual(peer_steward.cmd_prompt(args), 0 if submitted == "queued" else 5)
                else:
                    peer_steward._resume_message_obligation(duty, store)
                row = peer._read_pending(original["ref"])
                self.assertEqual(len(submissions), 1)
                self.assertEqual(submissions[0]["thread_id"], "exact-native-thread")
                self.assertEqual(submissions[0]["client_message_id"], "delivery-peer-" + original["ref"])
                for key in ("ref", "text", "from", "to", "refs", "body_sha256", "source_sha256"):
                    self.assertEqual(row[key], original[key])
                # A later outage and both caller/runner retries remain receipt-only.
                self._set_inventory([])
                self.assertEqual(peer_steward.cmd_prompt(args), 5)
                self._set_inventory(saved_rows)
                peer_steward.cmd_prompt(args)
                peer_steward._resume_message_obligation(store.get(duty["id"]), store)
                self.assertEqual(len(submissions), 1)
                self.assertEqual(len([d for d in store.list() if d["intent"].get("ref") == original["ref"]]), 1)
                self.assertEqual(len([r for r in peer._pending_rows()
                                      if r["source_sha256"] == original["source_sha256"]]), 1)
                # Submitted rows are never offered to the queue again (no observe RPC either).
                self.assertEqual(observations, [True])
                sys.stdout.write("peer-retry-probe=" + json.dumps({"recovery": recovery,
                    "submitted": submitted, "ref": original["ref"], "duties": 1,
                    "native_adds": len(submissions), "allow_add": observations,
                    "thread_id": submissions[0]["thread_id"], "server": original["server"],
                    "body_sha256": original["body_sha256"], "original_wire_preserved": True}) + "\n")

    def test_exact_request_survives_outages_namesakes_and_caller_or_runner_recovery(self):
        import codex_queue_delivery as queue
        peer = peer_steward.peer_message
        for initial in ("pending", "queued", "ambiguous"):
            for recovery in ("caller", "runner"):
                for address in ("child", "w1:pX", "[3e]"):
                    with self.subTest(initial=initial, recovery=recovery, address=address), contextlib.ExitStack() as stack:
                        self._native_address_retry_observations(stack)
                        self._tags["3e"] = ("codex", "exact-native-thread")
                        inventory = self._listed_rows

                        def outage():
                            # No live session and no Fleet record: no address resolves.
                            self._set_inventory([])
                            self._tags.pop("3e", None)

                        def restore(rows):
                            self._set_inventory(rows)
                            self._tags["3e"] = ("codex", "exact-native-thread")
                        args = peer_steward.build_parser().parse_args([
                            "prompt", address, "exact outage " + initial + recovery + address,
                            "--ref", "stable-exact-request"])
                        adds, observations = [], []
                        def submit(_socket, **kw):
                            observations.append(kw["allow_add"])
                            if kw["allow_add"]:
                                kw["before_add"]()
                                adds.append(kw)
                                if initial == "ambiguous":
                                    raise queue.QueueDeliveryError("submitted-but-unverified", ambiguous=True)
                            return {"status": "queued"}
                        stack.enter_context(mock.patch.object(queue, "send_at_least_once", side_effect=submit))
                        binder = stack.enter_context(mock.patch.object(peer, "bind_unresolved_pending_recipient",
                                                                      wraps=peer.bind_unresolved_pending_recipient))
                        if initial == "pending":
                            # The queue did not take it: the sealed row stays pending.
                            with mock.patch.object(peer, "deliver_pending_codex",
                                                   return_value={"status": "retryable", "reason": "queue-outage"}):
                                codes = [peer_steward.cmd_prompt(args)]
                        else:
                            codes = [peer_steward.cmd_prompt(args)]
                        store = peer_steward.peer_obligations.ObligationStore()
                        duty, = [d for d in store.list() if d["intent"].get("refs") == args.ref
                                 and peer._read_pending(d["intent"]["ref"])["source_sha256"]
                                 == hashlib.sha256(args.text.encode()).hexdigest()]
                        original = peer._read_pending(duty["intent"]["ref"])
                        transfer = peer._transfer_path(original["ref"]).read_bytes()
                        def retained():
                            rows = [r for r in peer._pending_rows() if r["source_sha256"] == original["source_sha256"]]
                            self.assertEqual(len(rows), 1)
                            for key in ("ref", "text", "refs", "from", "to", "body_sha256", "source_sha256"):
                                self.assertEqual(rows[0][key], original[key])
                            self.assertEqual(peer._transfer_path(original["ref"]).read_bytes(), transfer)
                            self.assertEqual(store.get(duty["id"])["intent"], duty["intent"])
                            return rows[0]
                        for _ in range(3):
                            outage()
                            codes.append(peer_steward.cmd_prompt(args))
                            self.assertEqual(retained(), original)  # Submission evidence is unchanged.
                        # A current namesake, even if exactly resolved, cannot replace the pin:
                        # the retained row is reused and only its pinned thread is ever queued.
                        for rows in ([self._inventory_row(harness="codex", sid="other-native")],
                                     [self._inventory_row(harness="codex", sid="other-native"),
                                      self._inventory_row(harness="codex", sid="another-native", pane="w1:pY")]):
                            # The pin still exists elsewhere: these observations
                            # prove a different occupant, not terminal pin loss.
                            restore(rows + [self._inventory_row(harness="codex",
                                sid="exact-native-thread", name="original moved", pane="w1:pOriginal")])
                            codes.append(peer_steward.cmd_prompt(args))
                            peer_steward._resume_message_obligation(store.get(duty["id"]), store)
                            self.assertEqual([add["thread_id"] for add in adds], ["exact-native-thread"])
                            retained()
                        restore(inventory)
                        if recovery == "caller":
                            codes.append(peer_steward.cmd_prompt(args))
                        else:
                            peer_steward._resume_message_obligation(store.get(duty["id"]), store)
                        self.assertEqual(len(adds), 1)
                        # Another outage after submission and both retry routes stay receive-only.
                        outage()
                        codes.append(peer_steward.cmd_prompt(args))
                        restore(inventory)
                        peer_steward.cmd_prompt(args)
                        peer_steward._resume_message_obligation(store.get(duty["id"]), store)
                        retained()
                        binder.assert_not_called()
                        self.assertEqual(len(adds), 1)
                        self.assertEqual(adds[0]["thread_id"], "exact-native-thread")
                        self.assertEqual(adds[0]["client_message_id"], "delivery-peer-" + original["ref"])
                        self.assertEqual(adds[0]["message"], original["text"])
                        self.assertEqual(len([d for d in store.list() if d["intent"].get("ref") == original["ref"]]), 1)
                        sys.stdout.write("peer-retained-probe=" + json.dumps({
                            "initial": initial, "recovery": recovery, "address": address,
                            "codes": codes, "ref": original["ref"], "rows": 1, "duties": 1,
                            "native_adds": len(adds), "allow_add": observations,
                            "recipient": original["to"], "server": original["server"],
                            "body_sha256": original["body_sha256"], "immutable_preserved": True}) + "\n")

    def test_verified_alias_sequences_keep_the_pin_through_outages_and_reassignment(self):
        for unresolved in (False, True):
            for initial in ("pending", "queued", "ambiguous"):
                for recovery in ("caller", "runner"):
                    with self.subTest(unresolved=unresolved, initial=initial, recovery=recovery):
                        self._verified_alias_sequence(initial, recovery, unresolved=unresolved)

    def _canonical_runtime_notice(self, body, prepared):
        """Use the real notice producer, courier, preparation and owner callback."""
        import session_notice
        obligations = peer_steward.peer_obligations
        with mock.patch.object(obligations, "ensure_normal_runner", return_value=False), \
             mock.patch.object(obligations, "request_dispatch_reconciliation", return_value=False):
            record = session_notice.notify("codex", "exact-native-thread",
                key="alias-courier:" + hashlib.sha256(body.encode()).hexdigest(),
                subject="runtime alias fixture", text=body, jobs=self.jobs_path)
        store = obligations.ObligationStore(self.jobs_path.parent)
        duty, = [d for d in store.list() if d["intent"].get("delivery_id") == record["delivery_id"]]
        command = peer_steward.cmd_prompt
        real_run = peer_steward.subprocess.run
        captured = []
        def transport(argv, *args, **kwargs):
            if "agent" in argv and "list" in argv:
                return SimpleNamespace(returncode=0, stdout=json.dumps({"result": {"agents": self._listed_rows}}))
            if "agent" in argv and "get" in argv:
                match = next((r for r in self._listed_rows if r.get("pane_id") == argv[-1]), {})
                return SimpleNamespace(returncode=0, stdout=json.dumps({"result": {"agent": match}}))
            return real_run(argv, *args, **kwargs)
        def prepare(args, **kwargs):
            original_callback = kwargs["on_prepared"]
            def callback(ref):
                original_callback(ref)
                prepared.append(ref)
            kwargs["on_prepared"] = callback
            text = Path(args.body_file).read_text()
            retained = peer_steward.build_parser().parse_args(["prompt", args.target, text,
                *[item for ref in args.ref for item in ("--ref", ref)]])
            code = command(args, **kwargs)
            captured.append((retained, kwargs, code))
            return code
        with mock.patch.dict(os.environ, {"AGENT_HERDR_SESSION": "selected"}), \
             mock.patch.object(peer_steward.subprocess, "run", side_effect=transport), \
             mock.patch.object(peer_steward, "cmd_prompt", side_effect=prepare):
            peer_steward._reconcile_obligations(store, [duty])
        self.assertEqual(len(captured), 1, store.get(duty["id"]))
        args, kwargs, code = captured[0]
        return args, kwargs, store.get(duty["id"]), code

    def test_typed_short_long_and_runtime_aliases_keep_the_original_callback_and_controller(self):
        for context in ("short", "long", "runtime"):
            for recovery in ("caller", "runner"):
                with self.subTest(context=context, recovery=recovery):
                    self._verified_alias_sequence("queued", recovery, context_kind=context)

    def _verified_alias_sequence(self, initial, recovery, *, unresolved=False, context_kind="ordinary"):
        import codex_queue_delivery as queue
        peer = peer_steward.peer_message
        real_print = print
        with contextlib.ExitStack() as stack:
            self._native_address_retry_observations(stack)
            inventory = self._listed_rows
            def tags(exact, others=None):
                # Fleet numbers are records: the exact thread's number, plus any
                # number since reassigned to another session.
                self._tags.clear()
                self._tags[exact] = ("codex", "exact-native-thread")
                for number, sid in (others or {}).items():
                    self._tags[number] = ("codex", sid)

            def outage():
                self._set_inventory([])
                self._tags.clear()
            tags("3e")
            adds, allows, prepared = [], [], []
            def submit(_socket, **kw):
                allows.append(kw["allow_add"])
                if kw["allow_add"]:
                    kw["before_add"]()
                    adds.append({"id": kw["client_message_id"], "thread": kw["thread_id"]})
                    if initial == "ambiguous" and len(adds) == 1:
                        raise queue.QueueDeliveryError("submitted-but-unverified", ambiguous=True)
                return {"status": "queued"}
            stack.enter_context(mock.patch.object(queue, "send_at_least_once", side_effect=submit))
            body = "verified alias sequence " + str((initial, recovery, unresolved, context_kind))
            if context_kind == "long": body += "\ncomplete card and referenced documents " * 180
            body = body.rstrip()
            first = "[3e]" if initial == "ambiguous" else "w1:pX" if recovery == "runner" else "child"
            args = peer_steward.build_parser().parse_args(["prompt", first, body])
            kwargs = {"on_prepared": prepared.append}
            store = peer_steward.peer_obligations.ObligationStore()
            producer_duty = None
            runtime_first = context_kind == "runtime"
            if context_kind != "runtime":
                args.ref = [body[:90]]
            def prompt():
                nonlocal args, kwargs, producer_duty, runtime_first
                if runtime_first:
                    args, kwargs, producer_duty, code = self._canonical_runtime_notice(body, prepared)
                    args.target = first
                    runtime_first = False
                    return code
                if initial == "pending":
                    with mock.patch.object(peer, "deliver_pending_codex",
                                           return_value={"status": "retryable", "reason": "known-unsent"}):
                        return peer_steward.cmd_prompt(args, **kwargs)
                return peer_steward.cmd_prompt(args, **kwargs)
            if context_kind in ("short", "long"):
                import session_tidy as tidy
                import session_tidy_runner as runner
                import dispatch_seat_handover as handover
                stack.enter_context(mock.patch.object(runner, "_handoff_steward", return_value=peer_steward))
                stack.enter_context(mock.patch.object(runner, "injected_executable", return_value=None))
                stack.enter_context(mock.patch.object(tidy, "read_latest_card", return_value={
                    "generation": 7, "body": body, "prompt_seq": 0}))
                stack.enter_context(mock.patch.object(tidy, "mark_card_handed_off"))
                stack.enter_context(mock.patch.object(handover, "record_retire_handover", return_value={}))
                stack.enter_context(mock.patch.object(peer_steward, "_retire_foreground", return_value=None))
                # The tidy handoff still picks its successor through the window-based
                # resolver (session tidy keeps Herdr); the send itself is the native path.
                stack.enter_context(mock.patch.object(peer_steward, "_prompt_agent_inventory",
                                                       side_effect=lambda: (self._listed_rows, None)))
                stack.enter_context(mock.patch.object(peer_steward, "_retire_target", side_effect=self._target_for))
                stack.enter_context(mock.patch.object(peer_steward, "_retire_pane_info", side_effect=self._pane_info_for))
                stack.enter_context(mock.patch.object(peer_steward, "_prompt_process_session", return_value=(None, None)))
                stack.enter_context(mock.patch.object(peer_steward, "_prompt_foreground", return_value=None))
                prior = {r["ref"] for r in peer._pending_rows()}
                # The production typed caller and its on_prepared callback run.
                with mock.patch("builtins.print", side_effect=real_print):
                    _line, code = runner.handoff(tidy.Seat("project", "original-source"), first)
                self.assertEqual(code, 0, _line)
                self.assertIn("prompted=queued", _line)
                original, = [r for r in peer._pending_rows() if r["ref"] not in prior]
                kwargs["handoff"] = original["handoff"]
                args.ref = original["refs"]
                prepared.append(original["ref"])
                # No window read proves the recipient's read scope now: a long card is inline.
                self.assertIsNone(original.get("body_ref"))
                self.assertIn(peer.handoff_accept_command(original["ref"]), original["text"])
            else:
                if unresolved: outage()
                prompt()
                original = peer._read_pending(prepared[-1])
                self._set_inventory(inventory); tags("3e")
                prompt()
            ref = original["ref"]
            original = peer._read_pending(ref)
            wire = peer._transfer_path(ref).read_bytes()
            immutable = {k: original.get(k) for k in (
                "ref", "text", "to", "from", "refs", "handoff", "producer_binding", "body_ref", "body_sha256", "source_sha256")}
            # Observe and use aliases in sequence, including a moved pane/name.
            for alias in ("[3e]", "renamed", "w1:pMoved", "[4f]"):
                if alias != "[3e]":
                    tags("4f")
                    self._set_inventory([self._inventory_row(harness="codex", sid="exact-native-thread",
                        name="renamed", pane="w1:pMoved")])
                args.target = alias
                prompt()
                self.assertEqual(prepared[-1], ref)
            for _ in range(2):
                outage()
                for alias in (first, "[3e]", "renamed", "w1:pMoved", "[4f]"):
                    args.target = alias
                    before = peer._read_pending(ref)
                    self.assertEqual(peer_steward.cmd_prompt(args, **kwargs), 5)
                    self.assertEqual(peer._read_pending(ref), before)
                    self.assertEqual(prepared[-1], ref)
            # Name/tag ambiguity and reassignment while the original SID is
            # still observable elsewhere reuse the pinned row: only the original
            # thread is ever queued, never the namesake or the reassigned number.
            for ambiguous in (False, True):
                tags("5a", {"3e": "other-native"})
                rows = [self._inventory_row(harness="codex", sid="other-native", name="renamed"),
                        self._inventory_row(harness="codex", sid="exact-native-thread",
                            name="original moved", pane="w1:pOriginal")]
                if ambiguous:
                    rows.append(self._inventory_row(harness="codex", sid="second-namesake",
                        name="renamed", pane="w1:pOther"))
                self._set_inventory(rows)
                for alias in ("renamed", "[3e]"):
                    args.target = alias
                    peer_steward.cmd_prompt(args, **kwargs)
                    self.assertEqual(prepared[-1], ref)
                    for duty in store.list():
                        if duty["intent"].get("ref") == ref:
                            peer_steward._resume_message_obligation(duty, store)
                    self.assertLessEqual(len(adds), 1)
                    self.assertTrue(all(add["thread"] == "exact-native-thread" for add in adds))
            self._set_inventory(inventory); tags("3e")
            args.target = first
            if recovery == "caller":
                peer_steward.cmd_prompt(args, **kwargs)
            elif context_kind == "runtime":
                peer_steward._reconcile_obligations(store, [store.get(producer_duty["id"])])
            else:
                peer_steward._resume_message_obligation(store.get("message-" + ref), store)
            # All observed aliases remain associated even after recovery.
            outage()
            for alias in ("[3e]", "renamed", "w1:pMoved", "[4f]"):
                args.target = alias
                peer_steward.cmd_prompt(args, **kwargs)
                self.assertEqual(prepared[-1], ref)
            latest = peer._read_pending(ref)
            self.assertEqual({k: latest.get(k) for k in immutable}, immutable)
            self.assertEqual(peer._transfer_path(ref).read_bytes(), wire)
            self.assertEqual(peer.pending_delivery_recipient(latest)["session_id"], "exact-native-thread")
            self.assertTrue(all(value == ref for value in prepared))
            self.assertEqual(adds, [{"id": "delivery-peer-" + ref, "thread": "exact-native-thread"}])
            self.assertEqual(len([r for r in peer._pending_rows() if r["source_sha256"] == original["source_sha256"]]), 1)
            if producer_duty:
                current_duty = store.get(producer_duty["id"])
                self.assertEqual(current_duty["intent"], producer_duty["intent"])
                self.assertEqual(current_duty["observation"]["transfer_ref"], ref)
                self.assertIsNone(store.get("message-" + ref))
            else:
                self.assertIsNotNone(store.get("message-" + ref))
            sys.stdout.write("peer-verified-alias=" + json.dumps({"initial": initial, "unresolved_first": unresolved,
                "recovery": recovery, "context": context_kind, "ref": ref, "callbacks": len(prepared),
                "aliases": latest.get("verified_addresses"), "adds": adds, "allow_add": allows,
                "immutable_preserved": True, "producer_controller_preserved": bool(producer_duty)}) + "\n")

    def test_alias_recording_failure_keeps_the_caller_callback_and_transport_unpublished(self):
        peer = peer_steward.peer_message
        with contextlib.ExitStack() as stack:
            self._native_address_retry_observations(stack)
            self._tags["3e"] = ("codex", "exact-native-thread")
            stack.enter_context(mock.patch("codex_queue_delivery.send_at_least_once", return_value={"status": "queued"}))
            args = peer_steward.build_parser().parse_args(["prompt", "child", "failed alias record"])
            refs = []
            peer_steward.cmd_prompt(args, on_prepared=refs.append)
            ref, = refs
            args.target = "[3e]"
            for failure in ("write", "read"):
                patch = (mock.patch.object(peer, "_save_pending", side_effect=OSError("address-write-failed"))
                         if failure == "write" else mock.patch.object(peer, "_read_pending", side_effect=OSError("unavailable")))
                with patch, mock.patch.object(peer, "deliver_pending_codex") as send, \
                     mock.patch.object(peer, "_prepare_peer_message") as publish:
                    self.assertEqual(peer_steward.cmd_prompt(args, on_prepared=refs.append), 5)
                    self.assertEqual(refs, [ref])
                    send.assert_not_called(); publish.assert_not_called()
            self.assertEqual(len(list(peer._pending_rows())), 1)
            peer_steward.cmd_prompt(args, on_prepared=refs.append)
            self.assertEqual(refs, [ref, ref])

    def test_retained_typed_handoff_keeps_context_through_unresolved_caller(self):
        peer = peer_steward.peer_message
        with contextlib.ExitStack() as stack:
            self._native_address_retry_observations(stack)
            inventory = self._listed_rows
            adds, prepared = [], []
            def submit(_socket, **kw):
                if kw['allow_add']:
                    kw['before_add']()
                    adds.append(kw['client_message_id'])
                return {'status': 'queued'}
            stack.enter_context(mock.patch('codex_queue_delivery.send_at_least_once', side_effect=submit))
            args = peer_steward.build_parser().parse_args(['prompt', 'child', '[handoff] retained context', '--ref', 'context-ref'])
            context = {'card_id': 'original-card', 'predecessor': {'harness': 'claude', 'session_id': 'original-sender'},
                       'successor': {'harness': 'codex', 'session_id': 'exact-native-thread'}}
            self.assertEqual(peer_steward.cmd_prompt(args, handoff=context, on_prepared=prepared.append), 0)
            ref, = prepared
            original = peer._read_pending(ref)
            self._set_inventory([])
            for _ in range(3):
                self.assertEqual(peer_steward.cmd_prompt(args, handoff=context, on_prepared=prepared.append), 5)
                self.assertEqual(prepared[-1], ref)
                self.assertEqual(peer._read_pending(ref), original)
            self.assertEqual(prepared, [ref] * 4)
            self.assertEqual(len(list(peer._pending_rows())), 1)
            self.assertEqual(len(peer_steward.peer_obligations.ObligationStore().list()), 1)
            # A genuinely different context is a different request, even during outage.
            peer_steward.cmd_prompt(args, handoff=dict(context, card_id='other-card'), on_prepared=prepared.append)
            self.assertNotEqual(prepared[-1], ref)
            self._set_inventory(inventory)
            peer_steward.cmd_prompt(args, handoff=context, on_prepared=prepared.append)
            self.assertEqual(prepared[-1], ref)
            self.assertEqual(adds, ['delivery-peer-' + ref])

    def test_retained_runtime_producer_keeps_its_original_controller_through_outage(self):
        peer = peer_steward.peer_message
        with contextlib.ExitStack() as stack:
            self._native_address_retry_observations(stack)
            inventory = self._listed_rows
            store = peer_steward.peer_obligations.ObligationStore()
            adds, prepared = [], []
            def submit(_socket, **kwargs):
                if kwargs["allow_add"]:
                    kwargs["before_add"]()
                    adds.append(kwargs["client_message_id"])
                return {"status": "queued"}
            stack.enter_context(mock.patch("codex_queue_delivery.send_at_least_once", side_effect=submit))
            args, kwargs, duty, code = self._canonical_runtime_notice("runtime retained context", prepared)
            self.assertEqual(code, 0)
            ref, = prepared
            original = peer._read_pending(ref)
            intent = dict(duty["intent"])
            wire = peer._transfer_path(ref).read_bytes()
            # The runtime courier addresses its exact ``harness:sid``: with no live
            # session observed the retry still reuses the queued row, never resends.
            self._set_inventory([])
            for _ in range(3):
                self.assertEqual(peer_steward.cmd_prompt(args, **kwargs), 0)
                self.assertEqual(prepared[-1], ref)
                self.assertEqual(peer._read_pending(ref), original)
            self.assertEqual(prepared, [ref] * 4)
            self.assertEqual(store.get(duty["id"])["intent"], intent)
            self.assertEqual(len(store.list()), 1)
            self._set_inventory([self._inventory_row(harness="codex", sid="other-native"),
                self._inventory_row(harness="codex", sid="exact-native-thread", name="original moved", pane="w1:pOriginal")])
            self.assertEqual(peer_steward.cmd_prompt(args, **kwargs), 0)
            self.assertEqual(prepared[-1], ref)
            self.assertEqual(adds, ["delivery-peer-" + ref])
            self._set_inventory(inventory)
            peer_steward.cmd_prompt(args, **kwargs)
            self.assertEqual(prepared[-1], ref)
            self.assertEqual(adds, ["delivery-peer-" + ref])
            bad = json.loads(json.dumps(kwargs["producer_binding"]))
            bad["records"][0]["receipt_digest"] = "sha256:" + "c" * 64
            before = len(prepared)
            peer_steward.cmd_prompt(args, **{**kwargs, "producer_binding": bad})
            self.assertEqual(len(prepared), before)
            self.assertEqual(adds, ["delivery-peer-" + ref])
            self.assertEqual(peer._transfer_path(ref).read_bytes(), wire)
            self.assertEqual(store.get(duty["id"])["intent"], intent)
            self.assertEqual(len(store.list()), 1)

    def test_concurrent_exact_outage_retries_reuse_the_original_duty(self):
        import codex_queue_delivery as queue
        peer = peer_steward.peer_message
        with contextlib.ExitStack() as stack:
            self._native_address_retry_observations(stack)
            inventory = self._listed_rows
            args = peer_steward.build_parser().parse_args(["prompt", "child", "concurrent exact outage"])
            # The queue did not take it: the sealed row stays pending with its duty.
            with mock.patch.object(peer, "deliver_pending_codex",
                                   return_value={"status": "retryable", "reason": "queue-outage"}):
                self.assertEqual(peer_steward.cmd_prompt(args), 0)
            store = peer_steward.peer_obligations.ObligationStore()
            duty, = store.list()
            original = peer._read_pending(duty["intent"]["ref"])
            self._set_inventory([])
            entered, release = threading.Event(), threading.Event()
            read = peer._pending_rows
            def paused_read(**kw):
                entered.set()
                self.assertTrue(release.wait(5))
                yield from read(**kw)
            codes, errors = [], []
            def retry():
                try: codes.append(peer_steward.cmd_prompt(args))
                except BaseException as exc: errors.append(exc)
            with mock.patch.object(peer, "_pending_rows", side_effect=paused_read):
                thread = threading.Thread(target=retry)
                thread.start()
                try:
                    self.assertTrue(entered.wait(5))
                    self.assertEqual(peer_steward.cmd_prompt(args), 5)
                finally:
                    release.set()
                    thread.join(5)
            self.assertFalse(thread.is_alive())
            self.assertFalse(errors)
            self.assertEqual(codes, [5])
            self.assertEqual(list(peer._pending_rows()), [original])
            self.assertEqual(store.list(), [duty])
            self._set_inventory(inventory)
            adds = []
            def submit(_socket, **kw):
                if kw["allow_add"]:
                    kw["before_add"]()
                    adds.append(kw["client_message_id"])
                return {"status": "queued"}
            with mock.patch.object(queue, "send_at_least_once", side_effect=submit):
                peer_steward.cmd_prompt(args)
                peer_steward._resume_message_obligation(store.get(duty["id"]), store)
            self.assertEqual(adds, ["delivery-peer-" + original["ref"]])

    def test_concurrent_unresolved_prompt_retries_retain_one_duty_and_submit_once(self):
        import codex_queue_delivery as queue
        peer = peer_steward.peer_message
        with contextlib.ExitStack() as stack:
            self._native_address_retry_observations(stack)
            saved_rows = self._listed_rows
            self._set_inventory([])
            args = peer_steward.build_parser().parse_args([
                "prompt", "child", "concurrent caller correction", "--ref", "stable-concurrent-request"])
            entered, release = threading.Event(), threading.Event()
            original_prepare = peer._prepare_peer_message
            codes, errors = [], []
            def delayed(*args, **kwargs):
                entered.set()
                if not release.wait(5): raise AssertionError("preparation not released")
                return original_prepare(*args, **kwargs)
            def first():
                try: codes.append(peer_steward.cmd_prompt(args))
                except BaseException as exc: errors.append(exc)
            with mock.patch.object(peer, "_prepare_peer_message", side_effect=delayed):
                thread = threading.Thread(target=first)
                thread.start()
                try:
                    self.assertTrue(entered.wait(5))
                    self.assertEqual(peer_steward.cmd_prompt(args), 5)
                finally:
                    release.set()
                    thread.join(5)
                    self.assertFalse(thread.is_alive())
            self.assertFalse(errors)
            self.assertEqual(codes, [5])
            self.assertEqual(peer_steward.cmd_prompt(args), 5)
            store = peer_steward.peer_obligations.ObligationStore()
            duty, = [d for d in store.list() if d["intent"]["kind"] == "message"]
            row, = list(peer._pending_rows())
            self.assertEqual(duty["intent"]["ref"], row["ref"])
            self._set_inventory(saved_rows)
            adds = []
            def submit(_socket, **kwargs):
                kwargs["before_add"]()
                adds.append(kwargs["client_message_id"])
                return {"status": "queued"}
            with mock.patch.object(queue, "send_at_least_once", side_effect=submit):
                peer_steward._resume_message_obligation(duty, store)
                peer_steward._resume_message_obligation(store.get(duty["id"]), store)
            self.assertEqual(adds, ["delivery-peer-" + row["ref"]])

    def test_message_recovery_scopes_alternating_endpoints_before_binding_and_restores_on_returns(self):
        import codex_queue_delivery as queue
        peer = peer_steward.peer_message
        with contextlib.ExitStack() as stack:
            self._native_address_retry_observations(stack)
            stack.enter_context(mock.patch.object(peer, "_promote_prior_codex_rows", return_value=[]))
            # The same window number on two terminal servers: each live session's own
            # environment names its server. ``None`` is a server with no live session seen.
            endpoints = {server: [self._inventory_row(harness="codex", sid=server + "-thread")]
                         for server in ("selected", "ambient")}
            observed = []

            def sessions():
                observed.append(peer_steward._HERDR_SESSION)
                return [{"harness": row["agent"], "sid": row["agent_session"]["value"], "pid": 0,
                         "binding": None, "env": {"HERDR_PANE_ID": row["pane_id"], "HERDR_SESSION": server}}
                        for server, rows in endpoints.items() for row in rows or ()]
            stack.enter_context(mock.patch.object(peer_address, "native_sessions", side_effect=sessions))
            submissions = []
            def submit(_socket, **kwargs):
                kwargs["before_add"]()
                submissions.append((peer_steward._HERDR_SESSION, kwargs["thread_id"]))
                return {"status": "queued"}
            stack.enter_context(mock.patch.object(queue, "send_at_least_once", side_effect=submit))
            store = peer_steward.peer_obligations.ObligationStore()
            duties = []
            for index, server in enumerate(("selected", "ambient", "selected")):
                peer_steward._HERDR_SESSION = server
                _text, ref = peer.prepare_peer_message("endpoint recovery " + str(index),
                    {"harness": "claude", "session_id": "sender"},
                    {"harness": "unknown", "session_id": None, "name": "w1:pX"},
                    defer=True, original_target="w1:pX", server=server)
                duties.append(peer_steward._schedule_message_obligation(peer._read_pending(ref), "w1:pX"))
            # An unavailable selected endpoint cannot borrow ambient's same window.
            selected = endpoints["selected"]
            endpoints["selected"] = None
            peer_steward._HERDR_SESSION = "ambient"
            peer_steward._resume_message_obligation(duties[0], store)
            self.assertEqual(peer_steward._HERDR_SESSION, "ambient")
            self.assertIsNone(peer._read_pending(duties[0]["intent"]["ref"]).get("bound_to"))
            self.assertEqual(store.get(duties[0]["id"])["observation"]["reason"], "target-pane-unresolved")
            # Two sessions claiming the selected window bind neither.
            endpoints["selected"] = selected + [self._inventory_row(harness="codex", sid="another-thread")]
            peer_steward._resume_message_obligation(store.get(duties[0]["id"]), store)
            self.assertIsNone(peer._read_pending(duties[0]["intent"]["ref"]).get("bound_to"))
            self.assertEqual(store.get(duties[0]["id"])["observation"]["reason"], "target-pane-ambiguous")
            self.assertFalse(submissions)
            self.assertEqual(peer_steward._HERDR_SESSION, "ambient")
            endpoints["selected"] = selected
            for duty in duties:
                peer_steward._HERDR_SESSION = "ambient"
                peer_steward._resume_message_obligation(store.get(duty["id"]), store)
                server = duty["intent"]["identity"]["server"]
                row = peer._read_pending(duty["intent"]["ref"])
                self.assertEqual(row["bound_to"]["session_id"], server + "-thread")
                self.assertEqual(peer_steward._HERDR_SESSION, "ambient")
                peer_steward._resume_message_obligation(store.get(duty["id"]), store)
                self.assertEqual(peer_steward._HERDR_SESSION, "ambient")
            self.assertEqual(submissions, [(s, s + "-thread") for s in ("selected", "ambient", "selected")])
            # Unexpected errors and the missing-row early return also restore scope.
            with mock.patch.object(peer, "_read_pending", side_effect=OSError("unreadable")):
                peer_steward._resume_message_obligation(duties[0], store)
            self.assertEqual(peer_steward._HERDR_SESSION, "ambient")
            with mock.patch.object(peer, "_read_pending", side_effect=RuntimeError("interrupted")):
                with self.assertRaises(RuntimeError):
                    peer_steward._resume_message_obligation(duties[0], store)
            self.assertEqual(peer_steward._HERDR_SESSION, "ambient")
            self.assertIn("selected", observed)
            sys.stdout.write("peer-endpoint-probe=" + json.dumps({"submissions": submissions,
                "ambient_restored": peer_steward._HERDR_SESSION, "outage_ambiguity_other_sid_unsent": True}) + "\n")

    def test_ambiguous_native_submission_duty_is_receive_only_without_process_sid(self):
        import codex_queue_delivery as queue
        peer = peer_steward.peer_message
        with contextlib.ExitStack() as stack:
            self._native_address_retry_observations(stack)
            def ambiguous(_socket, **kwargs):
                kwargs["before_add"]()
                raise queue.QueueDeliveryError("submitted-but-unverified", ambiguous=True)
            send = stack.enter_context(mock.patch.object(queue, "send_at_least_once", side_effect=ambiguous))
            args = peer_steward.build_parser().parse_args(["prompt", "child", "ambiguous original"])
            self.assertEqual(peer_steward.cmd_prompt(args), 5)
            store = peer_steward.peer_obligations.ObligationStore()
            duty, = [d for d in store.list() if d["intent"]["kind"] == "message"]
            original = peer._read_pending(duty["intent"]["ref"])
            self.assertEqual(original["state"], "unverified")
            peer_steward._resume_message_obligation(duty, store)
            peer_steward._resume_message_obligation(store.get(duty["id"]), store)
            self.assertEqual(send.call_count, 1)
            self.assertEqual(peer._read_pending(duty["intent"]["ref"])["body_sha256"], original["body_sha256"])

    def test_native_endpoint_without_process_sid_is_distinct_from_input_proof(self):
        ident = {"harness": "codex", "session_id": "native-thread", "pane": "w1:pX", "name": "peer"}
        candidate, error = peer_steward._prompt_current_candidate(
            "w1:pX", expected_sid="native-thread", require_process_session=True,
            target_observation=("idle", ident), pane_info=self._pane_info_for("w1:pX"),
            native_address=("codex", "native-thread", "w1:pX"))
        self.assertIsNone(error)
        self.assertEqual(candidate["session_id"], "native-thread")
        self.assertIsNone(candidate["_native_session_id"])

    def test_name_tag_and_pane_addresses_pin_the_same_current_recipient(self):
        row = self._inventory_row()
        self._set_inventory([row])
        self._native_sid_by_pid[40000] = "sid-child"
        target = self._current_target()
        with mock.patch.object(peer_steward, "_prompt_agent_inventory",
                               return_value=([row], None)), \
             mock.patch.object(peer_steward, "_retire_target", return_value=target), \
             mock.patch.object(peer_steward, "_retire_pane_info", side_effect=self._pane_info_for), \
             mock.patch.object(peer_steward, "_prompt_fleet_tag", return_value=("3e", None)):
            resolved = [peer_steward._resolve_prompt_target(address)
                        for address in ("child", "[3e]", "w1:pX")]
        identities = [(item[0]["harness"], item[0]["session_id"], item[0]["pane"])
                      for item in resolved]
        self.assertEqual(identities, [("claude", "sid-child", "w1:pX")] * 3)
        self.assertTrue(all(item[1] is None for item in resolved))

    def test_unnamed_herdr_row_does_not_hide_an_exact_named_recipient(self):
        rows = [self._inventory_row(), self._inventory_row(
            harness="claude", sid="sid-unnamed", name=None, pane="w1:pU")]
        self._set_inventory(rows)
        with mock.patch.object(peer_steward, "_prompt_agent_inventory",
                               return_value=(rows, None)), \
             mock.patch.object(peer_steward, "_retire_target", side_effect=self._target_for), \
             mock.patch.object(peer_steward, "_retire_pane_info", side_effect=self._pane_info_for):
            resolved = peer_steward._resolve_prompt_target("child")
        self.assertIsNone(resolved[1])
        self.assertEqual((resolved[0]["harness"], resolved[0]["session_id"],
                          resolved[0]["pane"]), ("claude", "sid-child", "w1:pX"))

    def test_unrelated_unknown_identity_does_not_block_exact_name_or_tag(self):
        rows = [self._inventory_row(), self._inventory_row(
            harness="claude", sid="sid-unrelated", name="other", pane="w1:pU")]
        self._set_inventory(rows)
        self._native_sid_by_pid.pop(40001, None)
        self._native_sid_by_harness["claude"] = ""
        with mock.patch.object(peer_steward, "_prompt_agent_inventory",
                               return_value=(rows, None)), \
             mock.patch.object(peer_steward, "_retire_target", side_effect=self._target_for), \
             mock.patch.object(peer_steward, "_retire_pane_info", side_effect=self._pane_info_for), \
             mock.patch.object(peer_steward, "_prompt_process_session",
                               wraps=peer_steward._prompt_process_session) as process_session, \
             mock.patch.object(peer_steward, "_prompt_fleet_tag",
                               side_effect=lambda _harness, sid, **_kw:
                               ({"sid-child": "3e", "sid-unrelated": "7a"}.get(sid), None)):
            named = peer_steward._resolve_prompt_target("child")
            tagged = peer_steward._resolve_prompt_target("[3e]")
        self.assertIsNone(named[1])
        self.assertIsNone(tagged[1])
        self.assertEqual((named[0]["pane"], tagged[0]["pane"]), ("w1:pX", "w1:pX"))
        self.assertEqual(process_session.call_count, 4,
                         "only the matching pane needs native identity proof per address")

        self._native_sid_by_pid.pop(40000, None)
        with mock.patch.object(peer_steward, "_prompt_agent_inventory",
                               return_value=(rows, None)), \
             mock.patch.object(peer_steward, "_retire_target", side_effect=self._target_for), \
             mock.patch.object(peer_steward, "_retire_pane_info", side_effect=self._pane_info_for):
            uncertain = peer_steward._resolve_prompt_target("child")
        self.assertEqual(uncertain[0]["session_id"], "sid-child")
        self.assertIsNone(uncertain[0]["_native_session_id"])
        self.assertIsNone(uncertain[1])

    def test_native_identity_can_discover_a_registry_name_when_census_has_no_name(self):
        row = self._inventory_row(sid=None, name=None)
        self._set_inventory([row])
        self._census_panes[0].pop("agent_session", None)
        self._native_sid_by_pid[40000] = "sid-native-only"
        target = ("idle", {"harness": "claude", "session_id": "-",
                            "name": None, "pane": "w1:pX"}, 0, None)
        with mock.patch.object(peer_steward, "_prompt_agent_inventory",
                               return_value=([row], None)), \
             mock.patch.object(peer_steward, "_retire_target", return_value=target), \
             mock.patch.object(peer_steward, "_retire_pane_info", side_effect=self._pane_info_for), \
             mock.patch.object(peer_steward, "_from_name", return_value="registry-only"):
            resolved = peer_steward._resolve_prompt_target("registry-only")
        self.assertIsNone(resolved[1])
        self.assertEqual((resolved[0]["session_id"], resolved[0]["pane"]),
                         ("sid-native-only", "w1:pX"))

    def test_same_pane_duplicate_observation_merges_optional_name_and_identity(self):
        rows = [self._inventory_row(sid=None, name=None), self._inventory_row()]
        collapsed = peer_steward._prompt_collapse_rows([
            peer_steward._prompt_inventory_fields(row) for row in rows])
        self.assertEqual(len(collapsed), 1)
        self.assertEqual((collapsed[0]["name"], collapsed[0]["session_id"]),
                         ("child", "sid-child"))

    def test_duplicate_name_and_tag_candidates_return_every_pane_without_selecting(self):
        rows = [self._inventory_row(pane="w1:pA"), self._inventory_row(pane="w1:pB")]
        self._set_inventory(rows)
        with mock.patch.object(peer_steward, "_prompt_agent_inventory",
                               return_value=(rows, None)), \
             mock.patch.object(peer_steward, "_retire_target", side_effect=self._target_for), \
             mock.patch.object(peer_steward, "_retire_pane_info", side_effect=self._pane_info_for), \
             mock.patch.object(peer_steward, "_prompt_fleet_tag", return_value=("3e", None)), \
             mock.patch.object(peer_steward, "_prompt_process_session",
                               wraps=peer_steward._prompt_process_session) as current:
            name_result = peer_steward._resolve_prompt_target("child")
            tag_result = peer_steward._resolve_prompt_target("[3e]")
        self.assertEqual(name_result[1:], ("target-name-ambiguous", ["w1:pA", "w1:pB"]))
        self.assertEqual(tag_result[1:], ("fleet-tag-ambiguous", ["w1:pA", "w1:pB"]))
        self.assertEqual(current.call_count, 4)

    def test_bracket_tag_that_is_also_another_panes_name_is_ambiguous(self):
        rows = [self._inventory_row(harness="claude", sid="sid-a", name="alpha",
                                    pane="w1:pA"),
                self._inventory_row(harness="codex", sid="sid-b", name="[3e]",
                                    pane="w1:pB")]
        self._set_inventory(rows)
        with mock.patch.object(peer_steward, "_prompt_agent_inventory",
                               return_value=(rows, None)), \
             mock.patch.object(peer_steward, "_retire_target", side_effect=self._target_for), \
             mock.patch.object(peer_steward, "_retire_pane_info", side_effect=self._pane_info_for), \
             mock.patch.object(peer_steward, "_prompt_fleet_tag",
                               side_effect=lambda harness, sid, **_kw:
                               ("3e" if sid == "sid-a" else "7a", None)):
            result = peer_steward._resolve_prompt_target("[3e]")
        self.assertEqual(result[1:], ("fleet-tag-ambiguous", ["w1:pA", "w1:pB"]))

    def _resolve_bare(self, rows, tags, addresses):
        self._set_inventory(rows)
        with mock.patch.object(peer_steward, "_prompt_agent_inventory",
                               return_value=(rows, None)), \
             mock.patch.object(peer_steward, "_retire_target", side_effect=self._target_for), \
             mock.patch.object(peer_steward, "_retire_pane_info", side_effect=self._pane_info_for), \
             mock.patch.object(peer_steward, "_prompt_fleet_tag",
                               side_effect=lambda _harness, sid, **_kw: (tags.get(sid), None)):
            return [peer_steward._resolve_prompt_target(address) for address in addresses]

    def test_bare_fleet_number_resolves_as_tag_only_when_no_name_matches(self):
        # Agents and reports call sessions by their Fleet number without brackets
        # (W7, 11-03: three `prompt e8` failures with target-name-not-found).
        rows = [self._inventory_row(sid="sid-a", name="alpha", pane="w1:pA")]
        lower, upper = self._resolve_bare(rows, {"sid-a": "3e"}, ("3e", "3E"))
        for result in (lower, upper):
            self.assertIsNone(result[1])
            self.assertEqual((result[0]["session_id"], result[0]["pane"]), ("sid-a", "w1:pA"))

    def test_bare_fleet_number_keeps_name_precedence_and_ambiguity(self):
        named = self._resolve_bare(
            [self._inventory_row(sid="sid-a", name="3e", pane="w1:pA"),
             self._inventory_row(harness="codex", sid="sid-b", name="beta", pane="w1:pB")],
            {"sid-a": "7a", "sid-b": "3e"}, ("3e",))[0]
        self.assertIsNone(named[1])
        self.assertEqual(named[0]["pane"], "w1:pA", "an exact name wins over a Fleet tag")
        ambiguous = self._resolve_bare(
            [self._inventory_row(sid="sid-a", name="alpha", pane="w1:pA"),
             self._inventory_row(harness="codex", sid="sid-b", name="beta", pane="w1:pB")],
            {"sid-a": "3e", "sid-b": "3e"}, ("3e",))[0]
        self.assertEqual(ambiguous[1:], ("fleet-tag-ambiguous", ["w1:pA", "w1:pB"]))
        missing = self._resolve_bare(
            [self._inventory_row(sid="sid-a", name="alpha", pane="w1:pA")],
            {"sid-a": "7a"}, ("3e",))[0]
        self.assertEqual(missing[1:], ("fleet-tag-not-found", []))

    def test_bare_fleet_number_does_not_fall_back_past_an_uncertain_name_stage(self):
        row = self._inventory_row(sid="sid-a", name="alpha", pane="w1:pA")
        self._set_inventory([row])
        with mock.patch.object(peer_steward.herdr_observation, "pane_census", return_value=None), \
             mock.patch.object(peer_steward, "_prompt_agent_inventory",
                               return_value=([row], None)), \
             mock.patch.object(peer_steward, "_prompt_fleet_tag",
                               return_value=("3e", None)) as tag:
            result = peer_steward._resolve_prompt_target("3e")
        self.assertEqual(result[1:], ("pane-census-unavailable", ["w1:pA"]))
        tag.assert_not_called()

    def test_non_fleet_number_shapes_stay_names(self):
        rows = [self._inventory_row(sid="sid-a", name="alpha", pane="w1:pA")]
        results = self._resolve_bare(rows, {"sid-a": "3e"}, ("3g", "abc", "[3e", "3e]"))
        self.assertEqual([result[1:] for result in results],
                         [("target-name-not-found", [])] * 4)

    def test_prompt_process_identity_rejects_conflicting_foreground_claims(self):
        self._native_sid_by_pid.update({51001: "sid-first", 51002: "sid-second"})
        info = {"pane_id": "w1:pX", "foreground_processes": [
            {"pid": 51001}, {"pid": 51002}]}
        self.assertEqual(peer_steward._prompt_process_session("w1:pX", "claude", info),
                         (None, "target-identity-changed"))

    def test_prompt_name_lookup_includes_current_registry_and_fleet_pane_names(self):
        row = self._inventory_row(name="herdr-child")
        self._set_inventory([row])
        self._census_panes[0].update(title="Fleet pane title", terminal_title_stripped="Terminal title")
        self._census_panes[0]["display_agent"] = "[3e] claude"
        self._native_sid_by_pid[40000] = "sid-child"

        def names(harness, sid):
            return "registry-display-name" if sid == "sid-child" else None

        with mock.patch.object(peer_steward, "_prompt_agent_inventory",
                               return_value=([row], None)), \
             mock.patch.object(peer_steward, "_retire_target", side_effect=self._target_for), \
             mock.patch.object(peer_steward, "_retire_pane_info", side_effect=self._pane_info_for), \
             mock.patch.object(peer_steward, "_from_name", side_effect=names):
            results = [peer_steward._resolve_prompt_target(name)
                       for name in ("herdr-child", "registry-display-name", "Fleet pane title",
                                    "Terminal title", "[3e] claude")]
        self.assertTrue(all(result[1] is None for result in results))
        self.assertEqual({(result[0]["harness"], result[0]["session_id"], result[0]["pane"])
                          for result in results}, {("claude", "sid-child", "w1:pX")})

    def test_failed_pane_census_keeps_agent_list_candidate_panes(self):
        row = self._inventory_row()
        self._set_inventory([row])
        with mock.patch.object(peer_steward.herdr_observation, "pane_census", return_value=None), \
             mock.patch.object(peer_steward, "_prompt_agent_inventory",
                               return_value=([row], None)):
            result = peer_steward._resolve_prompt_target("child")
        self.assertEqual(result[1:], ("pane-census-unavailable", ["w1:pX"]))

    def test_missing_name_or_tag_and_failed_inventory_report_distinct_reasons(self):
        self._set_inventory([])
        with mock.patch.object(peer_steward, "_prompt_agent_inventory",
                               return_value=([], None)):
            name_result = peer_steward._resolve_prompt_target("absent-peer")
            tag_result = peer_steward._resolve_prompt_target("[ff]")
        self.assertEqual(name_result[1:], ("target-name-not-found", []))
        self.assertEqual(tag_result[1:], ("fleet-tag-not-found", []))
        with mock.patch.object(peer_steward, "_prompt_agent_inventory",
                               return_value=(None, "herdr-agent-list-unavailable")):
            unavailable = peer_steward._resolve_prompt_target("absent-peer")
        self.assertEqual(unavailable[1:], ("herdr-agent-list-unavailable", []))

    def test_tag_resolution_and_identity_observation_fail_closed(self):
        rows = [self._inventory_row(pane="w1:pX"), self._inventory_row(
            harness="codex", sid="thread-other", name="other", pane="w1:pY")]
        self._set_inventory(rows)
        self._native_sid_by_pid.pop(40000, None)
        self._native_sid_by_harness["claude"] = ""
        with mock.patch.object(peer_steward, "_prompt_agent_inventory",
                               return_value=(rows, None)), \
             mock.patch.object(peer_steward, "_retire_target", side_effect=self._target_for) as current, \
             mock.patch.object(peer_steward, "_retire_pane_info", side_effect=self._pane_info_for), \
             mock.patch.object(peer_steward, "_prompt_fleet_tag", return_value=("3e", None)):
            result = peer_steward._resolve_prompt_target("[3e]")
        self.assertEqual(result[1], "fleet-tag-ambiguous")
        self.assertEqual(result[2], ["w1:pX", "w1:pY"])
        self.assertEqual(current.call_count, 2)

        replacement = self._current_target(sid="sid-new")
        self._set_inventory([self._inventory_row()])
        self._native_sid_by_pid[40000] = "sid-new"
        with mock.patch.object(peer_steward, "_prompt_agent_inventory",
                               return_value=([self._inventory_row()], None)), \
             mock.patch.object(peer_steward, "_retire_target", return_value=replacement), \
             mock.patch.object(peer_steward, "_retire_pane_info", side_effect=self._pane_info_for):
            result = peer_steward._resolve_prompt_target("child")
        self.assertEqual(result[1:], ("target-identity-changed", ["w1:pX"]))

    def test_ambiguous_prompt_returns_candidates_before_creating_or_sending(self):
        rows = [self._inventory_row(pane="w1:pA"), self._inventory_row(pane="w1:pB")]
        self._set_inventory(rows)
        args = peer_steward.build_parser().parse_args(["prompt", "child", "do not guess"])
        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward, "_prompt_agent_inventory",
                               return_value=(rows, None)), \
             mock.patch.object(peer_steward, "_retire_target", side_effect=self._target_for), \
             mock.patch.object(peer_steward, "_retire_pane_info", side_effect=self._pane_info_for), \
             mock.patch.object(peer_steward, "_current_session_identity",
                               return_value=("sid-steward", "claude")), \
             mock.patch.object(peer_steward, "_from_name", return_value="steward"), \
             mock.patch.object(peer_steward, "_project_of", return_value="/fixture"), \
             mock.patch.object(peer_steward.peer_message, "prepare_peer_message") as prepare, \
             mock.patch.object(peer_steward, "_herdr_prompt") as send, \
             mock.patch("builtins.print") as printed:
            rc = peer_steward.cmd_prompt(args)
        self.assertEqual(rc, 5)
        self.assertIn("prompted=unverified", printed.call_args[0][0])
        prepare.assert_called_once()
        send.assert_not_called()

    def test_opencode_sid_prompt_uses_the_same_guarded_native_input_as_claude(self):
        """An exact-SID OpenCode session outside a shell takes Claude's native path:
        no window input, the row stays pending for its own callback (rc 3)."""
        os.environ["CLAUDE_CODE_SESSION_ID"] = "sid-steward"
        os.environ["HERDR_PANE_ID"] = "w:sender"
        harness = "opencode"
        calls = []
        payload = _agent_json(harness, "sid-" + harness, "child", status="idle")
        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward.subprocess, "run",
                               side_effect=self._fake_run(payload, calls)), \
             mock.patch.object(peer_steward, "_schedule_message_obligation"), \
             mock.patch("builtins.print") as printed:
            rc = peer_steward.main(["prompt", "child", "[steer] deliver once"])
        self.assertEqual(rc, 0)
        self.assertIn("prompted=queued", printed.call_args[0][0])
        self.assertEqual(self._pane_io_calls(calls), [])
        row = peer_steward.peer_message._read_pending(self._all_records()[-1]["transfer_ref"])
        self.assertEqual(row["state"], "pending")
        # The sender row carries no window: replies address ``harness:sid``.
        self.assertNotIn("pane_id", row["from"])
        self.assertNotIn("sid=", row["text"])
        self.assertNotIn("pane=", row["text"])
        self.assertEqual(row["to"]["session_id"], "sid-opencode")
        self.assertTrue(peer_steward.peer_message.parse_peer_trailer(
            row["text"], row["to"], include_ref=True))

    def test_unproven_sender_pane_is_not_borrowed_from_recipient_or_environment(self):
        import pane_ownership
        with mock.patch.dict(os.environ, {"HERDR_PANE_ID": "w:inherited"}), \
             mock.patch.object(pane_ownership, "verified_pane", return_value=""):
            rc, _printed, row, _sent, _schedule = self._run_claude_prompt()
        self.assertNotIn("pane_id", row["from"])
        self.assertNotIn("sid=", row["text"])
        self.assertNotIn("pane=", row["text"])
        self.assertNotIn("pane_id", row["to"])

    def _run_claude_prompt(self, *, shell=None, producer_binding=None,
                           body="[steer] exact private recipient ref", on_prepared=None):
        """Claude ``child`` (sid-child) is live on w1:pX. ``shell(ref, harness, sid, text)``
        stands in for its shell host (``session_shell.deliver_pending``); without it
        the session has no attachment. No window is read or typed into."""
        import session_shell
        os.environ["CLAUDE_CODE_SESSION_ID"] = "sid-steward"
        self._set_inventory([self._inventory_row()])
        binding = {"harness": "claude", "sid": "sid-child", "host_pid": 1}
        sent = []

        def deliver(ref, harness, sid):
            text = peer_steward.peer_message._read_pending(ref)["text"]
            sent.append((ref, harness, sid, text))
            return shell(ref, harness, sid, text)
        attachment = (binding, "") if shell is not None else (None, "attachment-unavailable")
        with mock.patch.object(peer_steward, "_current_session_identity",
                               return_value=("sid-steward", "claude")), \
             mock.patch.object(peer_steward, "_from_name", return_value="steward"), \
             mock.patch.object(peer_steward, "_project_of", return_value="/fixture"), \
             mock.patch.object(session_shell, "exact_binding", return_value=attachment), \
             mock.patch.object(session_shell, "deliver_pending", side_effect=deliver), \
             mock.patch.object(peer_steward, "_read_screen",
                               side_effect=AssertionError("no window screen is read")), \
             mock.patch.object(peer_steward, "_herdr_prompt",
                               side_effect=AssertionError("no window input")), \
             mock.patch.object(peer_steward, "_schedule_message_obligation") as schedule, \
             mock.patch("builtins.print") as printed:
            prompt_args = ["prompt", "child", body]
            if producer_binding is not None:
                for value in (producer_binding["duty_id"], producer_binding["attempt_id"],
                              producer_binding["delivery_id"]):
                    prompt_args.extend(("--ref", value))
            args = peer_steward.build_parser().parse_args(prompt_args)
            rc = peer_steward.cmd_prompt(args, producer_binding=producer_binding,
                                        on_prepared=on_prepared)
        record = self._all_records()[-1]
        row = peer_steward.peer_message._read_pending(record["transfer_ref"])
        return rc, printed.call_args[0][0], row, sent, schedule

    def test_a_completion_a_window_turns_away_keeps_its_duty_from_that_refusal(self):
        import session_shell
        for harness, carrier, answer, kept in (
                ("claude", "claude-parent-runtime", {"reason": "not-idle-empty", "hold": "form"}, True),
                ("opencode", "opencode-turn", {"reason": "not-idle-empty", "hold": "busy"}, True),
                # Not the window's own reason: the registered duty decides again on the next pass.
                ("claude", "claude-parent-runtime", {"reason": "attachment-changed"}, False)):
            with self.subTest(harness=harness, answer=answer):
                sid = f"sid-{harness}-{answer['reason']}"
                producer = {
                    "schema": peer_steward.peer_message._RUNTIME_PRODUCER_SCHEMA,
                    "duty_id": "registered-batch-" + "c" * 32, "jobs": str(self.jobs_path),
                    "attempt_id": "att-turned-away", "carrier": carrier,
                    "delivery_id": "delivery-turned-away", "receipt_digest": "b" * 64,
                    "recipient": {"harness": harness, "session_id": sid},
                    "route_id": "rt-runtime", "route_node": "execute"}
                args = peer_steward.build_parser().parse_args(["prompt", f"{harness}:{sid}", "body", *[
                    word for key in ("duty_id", "attempt_id", "delivery_id") for word in ("--ref", producer[key])]])
                binding = {"harness": harness, "sid": sid, "host_pid": 1}
                with mock.patch.object(session_shell, "deliver_pending",
                                       return_value={"ok": False, "not_started": True, **answer}), \
                     mock.patch.object(peer_steward, "_current_shell_binding", return_value=(binding, "")), \
                     mock.patch.object(peer_steward.peer_obligations, "ensure_normal_runner"), \
                     mock.patch("builtins.print"):
                    peer_steward._cmd_prompt_native(
                        args, "body", harness, sid, from_identity=(None, "runtime", "/fixture"),
                        from_name="Hearting runtime", producer_binding=producer, binding=binding,
                        sender_row={"harness": "runtime", "session_id": None, "name": "Hearting runtime"})
                duties = [duty["intent"]["to"]["session_id"]
                          for duty in peer_steward.peer_obligations.ObligationStore().list(kinds={"message"})]
                self.assertEqual(duties.count(sid), int(kept))

    def test_registered_runtime_prompt_preserves_producer_through_sender_duty_and_receipt(self):
        import dispatch_pending_delivery as pending
        import dispatch_session_sweep as sweep

        producer = {
            "schema": peer_steward.peer_message._RUNTIME_PRODUCER_SCHEMA,
            "duty_id": "registered-batch-" + "a" * 32,
            "jobs": str(Path(self._tmp.name) / "jobs.log"),
            "attempt_id": "att-runtime-completion",
            "carrier": "claude-parent-runtime",
            "delivery_id": "delivery-runtime-completion",
            "receipt_digest": "b" * 64,
            "recipient": {"harness": "claude", "session_id": "sid-child"},
            "route_id": "rt-runtime", "route_node": "execute",
        }
        jobs = Path(producer["jobs"])
        jobs.touch()
        sid, attempt, did = "sid-child", producer["attempt_id"], producer["delivery_id"]
        receipt = dict(schema_version=2, state="delivered", job_registry=str(jobs),
            parent_attempt_id="att-runtime-parent", children=[dict(attempt_id=attempt,
                status="done", readiness="ready", reason="terminal-failure-or-unclosed",
                required_action="inspect-done-failure")])
        stored = pending.create(jobs.parent, recipient_kind=producer["carrier"], recipient_key=sid,
            delivery_id=did, session_generation="", session_generation_supported="0",
            attempt_ids=[attempt], parent_attempt_id="att-runtime-parent",
            route_id=producer["route_id"], route_node=producer["route_node"], receipt=receipt,
            receipt_digest=pending._canonical_receipt_digest(receipt), row_revisions={attempt: "revision-runtime"})
        producer["receipt_digest"] = stored["receipt_digest"]
        _register_completion_fixture(jobs, attempt, dict(parent_sid=sid, parent_harness="claude",
            parent_completion_delivery=producer["carrier"], delivery_intent="1", delivery_id=did,
            delivery_receipt_digest=stored["receipt_digest"], delivery_row_revision="revision-runtime",
            route_id=producer["route_id"], route_node=producer["route_node"]))
        store = peer_steward.peer_obligations.ObligationStore(jobs.parent)
        store.create(producer["duty_id"], "registered-batch", dict(jobs=str(jobs), attempt_id=attempt,
            session_id=sid, harness="claude", server="default"), dict(carrier=producer["carrier"]))
        owner = "retained-rewake:" + producer["duty_id"]
        pending.claim(jobs.parent, sid, did, claim_owner=owner, lease_seconds=30,
                      require_generation_proof=False, jobs=jobs)
        binding = dict(duty_id=producer["duty_id"], jobs=str(jobs), attempt_id=attempt,
            carrier=producer["carrier"], recipient_sid=sid, storage_recipient=sid, delivery_id=did,
            receipt_digest=stored["receipt_digest"], claim_owner=owner)
        body = "[steer] exact private recipient ref\n" + sweep.delivery_context([
            (jobs.parent, [{**stored, sweep.STORAGE_KEY: sid}])])
        def host(ref, harness, sid, text):
            # The shell host injects the sealed text; the session's receiver consumes it.
            self.assertEqual(peer_steward.peer_message.receive_peer_message(
                text, {"harness": harness, "session_id": sid}), 0)
            return {"ok": True}
        rc, line, row, sent, schedule = self._run_claude_prompt(
            shell=host, producer_binding=producer, body=body,
            on_prepared=lambda ref: peer_steward.peer_message.bind_dispatch_notice(ref, binding))
        self.assertEqual(rc, 0, line)
        self.assertIn("prompted=true", line)
        self.assertIn("via=session-shell", line)
        self.assertEqual(len(sent), 1)
        self.assertIn("runtime-from:", sent[0][3])
        self.assertEqual(row["state"], "received")
        self.assertEqual(row["from"], {"harness": "runtime", "session_id": None,
                                        "name": "Hearting runtime"})
        self.assertEqual(row["producer_binding"], producer)
        schedule.assert_not_called()
        rows = [item for item in self._all_records()
                if item.get("transfer_ref") == row["ref"]]
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(item["from"]["harness"] == "runtime"
                            and item.get("producer_binding") == producer for item in rows))
        duty = peer_steward._schedule_message_obligation(row, "child")
        self.assertEqual(duty["intent"]["from"], row["from"])
        self.assertEqual(duty["intent"]["producer_binding"], producer)

    def test_busy_claude_uses_callback_without_reading_or_typing_into_pane(self):
        # Outside a shell the Claude session receives the row at its own next callback.
        rc, line, row, sent, schedule = self._run_claude_prompt()
        self.assertEqual(rc, 0, line)
        self.assertIn("reason=awaiting-native-callback", line)
        self.assertEqual(row["state"], "pending")
        self.assertEqual(sent, [])
        schedule.assert_called_once()

    def test_opencode_prompt_with_attachment_leaves_row_pending_for_native_callback(self):
        # An OpenCode recipient with a shell attachment still does not take the
        # screen inject: the row stays pending for the plugin callback, no shell
        # control runs, and the receipt/via name that path, not session-shell.
        import session_shell
        os.environ["CLAUDE_CODE_SESSION_ID"] = "sid-steward"
        self._set_inventory([self._inventory_row(harness="opencode", sid="sid-oc")])
        binding = {"harness": "opencode", "sid": "sid-oc", "host_pid": 1}
        with mock.patch.object(peer_steward, "_current_session_identity",
                               return_value=("sid-steward", "claude")), \
             mock.patch.object(peer_steward, "_from_name", return_value="steward"), \
             mock.patch.object(peer_steward, "_project_of", return_value="/fixture"), \
             mock.patch.object(session_shell, "exact_binding", return_value=(binding, "")), \
             mock.patch.object(session_shell, "control",
                               side_effect=AssertionError("no shell control")) as control, \
             mock.patch.object(peer_steward, "_read_screen",
                               side_effect=AssertionError("no window screen is read")), \
             mock.patch.object(peer_steward, "_herdr_prompt",
                               side_effect=AssertionError("no window input")), \
             mock.patch.object(peer_steward, "_schedule_message_obligation") as schedule, \
             mock.patch("builtins.print") as printed:
            args = peer_steward.build_parser().parse_args(
                ["prompt", "child", "[steer] exact private recipient ref"])
            rc = peer_steward.cmd_prompt(args)
        line = printed.call_args[0][0]
        self.assertEqual(rc, 0, line)
        self.assertIn("prompted=queued", line)
        self.assertIn("via=opencode-native", line)
        self.assertNotIn("via=session-shell", line)
        self.assertIn("reason=awaiting-native-callback", line)
        control.assert_not_called()
        record = self._all_records()[-1]
        row = peer_steward.peer_message._read_pending(record["transfer_ref"])
        self.assertEqual(row["state"], "pending")
        self.assertEqual(record["delivery"]["receipt"],
                         "native-callback:awaiting-native-callback")
        schedule.assert_called_once()

    def test_opencode_runner_pass_without_attachment_holds_for_the_native_callback(self):
        # An OpenCode row with no shell attachment is also taken by the plugin's own callback, not by a
        # window: the courier's pass must say that, never "outside the shell, type once in that window".
        import session_shell
        sender = {"harness": "claude", "session_id": "sid-steward", "name": "steward"}
        recipient = {"harness": "opencode", "session_id": "sid-oc", "name": None}
        _text, ref = peer_steward.peer_message.prepare_peer_message(
            "runner pass for an OpenCode row", sender, recipient, defer=True)
        row = peer_steward.peer_message._read_pending(ref)
        duty = peer_steward._schedule_message_obligation(row, "child")
        self.assertIsNotNone(duty)
        store = peer_steward.peer_obligations.ObligationStore()
        with mock.patch.object(session_shell, "exact_binding", return_value=(None, "attachment-unavailable")), \
             mock.patch.object(session_shell, "control", side_effect=AssertionError("no shell control")), \
             mock.patch("peer_steward_native.native_lifetime", return_value="live"):
            peer_steward._resume_message_obligation(store.get(duty["id"]), store)
        held = peer_steward.peer_message._read_pending(ref)
        self.assertEqual(held["state"], "pending")
        self.assertEqual((held.get("held") or {}).get("reason"), "awaiting-native-callback")
        self.assertEqual(store.get(duty["id"])["observation"].get("reason"), "awaiting-native-callback")

    def test_prompt_foreground_proof_requires_sid_pid_birth_and_namespace(self):
        pid = 424242
        group = pid
        info = {"pane_id": "w1:pX", "shell_pid": 123,
                "foreground_process_group_id": group,
                "foreground_processes": [{"pid": pid, "argv": ["/usr/bin/claude", "--tui"]}]}
        fields = ["S", "1", str(group), "0", "0", *(["0"] * 14), "123"]
        stat = f"{pid} (claude) " + " ".join(fields)

        def prove(*, session_ids=("sid-child", "sid-child"),
                  starts=("123", "123"),
                  target_ns="pid:[77]", sender_ns="pid:[77]"):
            def read_text(path, *args, **kwargs):
                if str(path) == f"/proc/{pid}/stat":
                    return stat
                if str(path) == f"/proc/{pid}/comm":
                    return "claude\n"
                raise AssertionError(f"unexpected proc read: {path}")
            def readlink(path):
                return sender_ns if str(path) == "/proc/self/ns/pid" else target_ns
            with mock.patch.object(peer_steward, "_retire_pane_info", return_value=info), \
                 mock.patch.object(peer_steward, "_prompt_foreground", return_value={"pid": pid, "start": "123"}), \
                 patch_split(peer_steward, "_proc_start_ticks", side_effect=starts), \
                 mock.patch.object(peer_steward, "_prompt_process_session", side_effect=[(sid, None) for sid in session_ids]), \
                 mock.patch.object(peer_steward.os, "readlink", side_effect=readlink):
                return peer_steward._prompt_foreground_proof("w1:pX", "claude", "sid-child")

        proof = prove()
        self.assertEqual(proof, {"pid": pid, "start": "123",
                                 "pid_namespace": "pid:[77]", "session_id": "sid-child"})
        self.assertIsNone(prove(session_ids=("sid-child", "different-sid")))
        self.assertIsNone(prove(starts=("123", "456")))
        self.assertIsNone(prove(target_ns="pid:[other]"))

    def test_codex_prompt_uses_exact_native_queue_and_never_prompt_typing(self):
        os.environ["CLAUDE_CODE_SESSION_ID"] = "sid-steward"
        calls, queued = [], []
        payload = _agent_json("codex", "exact-thread", "child", status="working")

        def accept(ref, *, timeout=1.0, **_kw):
            row = peer_steward.peer_message._read_pending(ref)
            queued.append((row["to"]["session_id"], ref, row["text"]))
            return {"status": "queued", "reason": "native-queue-accepted"}

        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward.subprocess, "run", side_effect=self._fake_run(payload, calls)), \
             mock.patch.object(peer_steward.peer_message, "deliver_pending_codex", side_effect=accept), \
             mock.patch("builtins.print") as printed:
            rc = peer_steward.main(["prompt", "child", "[handoff] continue"])
        self.assertEqual(rc, 0)
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0][0], "exact-thread")
        self.assertEqual(self._pane_io_calls(calls), [])
        self.assertIn("native-queue-accepted", printed.call_args[0][0])
        record = self._all_records()[-1]
        self.assertEqual(record["delivery"]["status"], "unknown")
        self.assertIn("native-queue-accepted", record["delivery"]["receipt"])

    # --- D1 end-to-end: real prompt -> real deliver_pending_codex -> real send_at_least_once ---
    class _AppServer:
        """Method-keyed fake Codex app-server; records every RPC."""

        def __init__(self, *, turn_status="completed", queue=(), turn_id="turn-live"):
            self.turn_status, self.turn_id = turn_status, turn_id
            self.queue = [dict(item) for item in queue]
            self.calls, self.errors, self.history_state = [], {}, "not_observed"
            self.added = 0

        def methods(self):
            return [method for method, _params in self.calls]

        def params(self, method):
            return [params for name, params in self.calls if name == method]

        def __call__(self, _path, method, params, **_kw):
            self.calls.append((method, dict(params)))
            error = self.errors.get(method)
            if error is not None:
                raise error
            if method == "thread/queue/list":
                return {"data": [dict(item) for item in self.queue]}
            if method == "thread/turns/list":
                if self.turn_status is None:
                    return {"data": []}
                return {"data": [{"id": self.turn_id, "status": self.turn_status, "items": []}]}
            if method == "thread/queue/add":
                self.added += 1
                item = {"id": "queued-%d" % self.added, "input": params["input"],
                        "clientUserMessageId": params["clientUserMessageId"]}
                self.queue.append(item)
                return {"queuedSubmission": {"id": item["id"]}}
            if method == "thread/queue/delete":
                self.queue = [i for i in self.queue if i["id"] != params["queuedSubmissionId"]]
                return {"deleted": True}
            if method == "thread/queue/start":
                return {"turn": {"id": "turn-started"}}
            if method == "turn/steer":
                return {"turnId": params["expectedTurnId"]}
            raise AssertionError("unexpected rpc " + method)

    @contextlib.contextmanager
    def _codex_e2e(self, server, *, shell=None):
        """Patch only the transport: RPC, native history observation, and the shell host.

        ``shell`` is the recipient's shell-host ``status`` reply (its own input judgment);
        None means the Codex session has no shell attachment."""
        import codex_queue_delivery
        import session_shell
        self._readiness_patch.stop()
        old_session = peer_steward._HERDR_SESSION
        peer_steward._HERDR_SESSION = "selected"
        self.addCleanup(setattr, peer_steward, "_HERDR_SESSION", old_session)
        sid = "codex-thread-e2e"
        payload = _agent_json("codex", sid, "child", status="idle")
        binding = {"harness": "codex", "sid": sid, "host_pid": 1}
        state = SimpleNamespace(server=server, sid=sid, shell=shell, output=[], controls=[])

        def observe(_path, _thread, _client_id, *, timeout, expected_message=None):
            return codex_queue_delivery._PeerObservation(state.server.history_state)

        def control(seat, op, **_kw):
            state.controls.append((seat, op))
            return dict(state.shell)

        def run_prompt(body, *, sender=("sender-session", "claude")):
            state.output.clear()
            with contextlib.ExitStack() as stack:
                stack.enter_context(mock.patch.object(peer_steward.subprocess, "run",
                                                       side_effect=self._fake_run(payload, [])))
                stack.enter_context(mock.patch.object(peer_steward, "_current_session_identity",
                                                       return_value=sender))
                stack.enter_context(mock.patch.object(peer_steward, "_from_name", return_value="sender"))
                stack.enter_context(mock.patch.object(
                    session_shell, "exact_binding",
                    side_effect=lambda h, s: ((binding, "") if state.shell is not None and (h, s) == ("codex", sid)
                                              else (None, "attachment-unavailable"))))
                stack.enter_context(mock.patch.object(session_shell, "control", side_effect=control))
                stack.enter_context(mock.patch.object(
                    peer_steward, "_read_screen", side_effect=AssertionError("no window screen is read")))
                printed = stack.enter_context(mock.patch("builtins.print"))
                rc = peer_steward.main(["prompt", "child", body])
                state.output = [call.args[0] for call in printed.call_args_list if call.args]
            ref = self._all_records()[-1]["transfer_ref"]
            return rc, "\n".join(state.output), ref

        state.run = run_prompt
        with mock.patch("codex_queue_dispatch.resolve_queue_socket", return_value="fixture-socket"), \
             mock.patch.object(codex_queue_delivery, "_rpc", server), \
             mock.patch.object(codex_queue_delivery, "_observe_peer_message", side_effect=observe):
            yield state

    _SHELL_IDLE_EMPTY = {"ok": True, "state": "idle", "empty": True, "focused": False}

    @contextlib.contextmanager
    def _empty_codex_window(self, sid):
        """Private app-server socket with the Codex 0.171 first-turn behavior."""
        import base64
        import socketserver
        import struct
        import threading
        from fleet.collectors import codex, procscan
        import codex_queue_delivery as queue

        owner = (44101, "123456")
        state = SimpleNamespace(calls=[], adds=[], turn=None, pending=[], history_visible=True,
                                lose_add=False, root_pid=owner[0], read_failed=False,
                                error_sid=sid, error_text="thread/turns/list is unavailable before first user message",
                                screen=CODEX_EMPTY, draft_on_add=False)

        def rpc(method, params):
            state.calls.append((method, params))
            if method == "initialize":
                return {"result": {}}
            if method == "thread/loaded/list":
                return {"result": {"data": [sid]}}
            self.assertEqual(params["threadId"], sid)
            if method == "thread/read":
                self.assertIs(params["includeTurns"], False)
                if state.read_failed:
                    return {"error": {"code": -32600, "message": "read failed"}}
                return {"result": {"thread": {"id": sid, "threadSource": "user"}}}
            if method == "mcpServerStatus/list":
                return {"result": {"data": [{"name": "codex_tui", "runtimeStatus": "connected",
                                             "httpOrigin": "http://127.0.0.1:41501"}]}}
            if method == "thread/turns/list":
                if state.turn is not None and (state.history_visible or state.pending):
                    return {"result": {"data": [state.turn]}}
                return {"error": {"code": -32600, "message": (
                    f"thread {state.error_sid} is not materialized yet; {state.error_text}")}}
            if method == "thread/queue/list":
                return {"result": {"data": state.pending}}
            if method == "thread/queue/add":
                state.adds.append(params)
                if state.draft_on_add:
                    state.screen = CODEX_DRAFT
                state.turn = {"id": "first-turn", "status": "completed", "items": [
                    {"type": "userMessage", "clientId": params["clientUserMessageId"],
                     "content": params["input"]}]}
                return None if state.lose_add else {"result": {"queuedSubmission": {"id": "first-item"}}}
            self.fail(f"unexpected app-server RPC: {method}")

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                self.connection.settimeout(3)
                headers = {}
                self.rfile.readline()
                while (line := self.rfile.readline()) not in (b"", b"\r\n"):
                    key, value = line.split(b":", 1)
                    headers[key.lower()] = value.strip()
                salt = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
                accept = base64.b64encode(hashlib.sha1(headers[b"sec-websocket-key"] + salt).digest())
                self.wfile.write(b"HTTP/1.1 101 Switching Protocols\r\nSec-WebSocket-Accept: "
                                 + accept + b"\r\n\r\n")
                while header := self.rfile.read(2):
                    length = header[1] & 127
                    if length == 126:
                        length, = struct.unpack("!H", self.rfile.read(2))
                    mask = self.rfile.read(4)
                    request = json.loads(bytes(byte ^ mask[i % 4]
                                               for i, byte in enumerate(self.rfile.read(length))))
                    if "id" not in request:
                        continue
                    response = rpc(request["method"], request["params"])
                    if response is None:
                        return  # Add succeeded and started the turn, but no reply reached Hearting.
                    body = json.dumps({"jsonrpc": "2.0", "id": request["id"], **response}).encode()
                    size = bytes([len(body)]) if len(body) < 126 else b"\x7e" + struct.pack("!H", len(body))
                    self.wfile.write(b"\x81" + size + body)

        def observe(_path, thread, client_id, **_kwargs):
            self.assertEqual(thread, sid)
            if state.history_visible and state.turn and state.turn["items"][0]["clientId"] == client_id:
                return queue._PeerObservation("matched", state.turn)
            return queue._PeerObservation("unknown")

        def screen(pane, **_kwargs):
            self.assertEqual(pane, "w1:pX")
            state.calls.append(("screen", {}))
            return peer_steward._screen_lines(state.screen)

        def run(command, target, body):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = peer_steward.main([command, target, body])
            return code, output.getvalue()

        self._set_inventory([self._inventory_row(harness="codex", sid=sid)])
        with tempfile.TemporaryDirectory(prefix="cx1-", dir="/tmp") as scratch, contextlib.ExitStack() as stack:
            home = Path(scratch) / "codex"
            endpoint = home / "app-server-control" / "app-server-control.sock"
            endpoint.parent.mkdir(parents=True, mode=0o700)
            stack.enter_context(mock.patch.dict(os.environ, CODEX_HOME=str(home)))
            os.environ.pop("AGENT_CODEX_MANAGED_CONTROL_SOCKET", None)
            server = stack.enter_context(socketserver.ThreadingUnixStreamServer(str(endpoint), Handler))
            endpoint.chmod(0o600)
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
            thread.start()
            stack.callback(thread.join)
            stack.callback(server.shutdown)
            stack.enter_context(mock.patch.object(peer_steward, "_current_session_identity",
                                                   return_value=("first-request-sender", "claude")))
            stack.enter_context(mock.patch.object(peer_steward, "_prompt_codex_native_owner", return_value=owner))
            stack.enter_context(mock.patch.object(peer_steward, "_read_screen", side_effect=screen))
            stack.enter_context(mock.patch.object(peer_steward, "_retire_pane_info", return_value={
                "foreground_processes": [{"pid": owner[0]}]}))
            stack.enter_context(mock.patch.object(peer_steward, "_proc_start_ticks", return_value=owner[1]))
            stack.enter_context(mock.patch("session_shell._codex_current_root",
                                           side_effect=lambda pid, birth, thread: (pid, birth, thread) == (*owner, sid)))
            stack.enter_context(mock.patch.object(codex, "_tcp_listener_snapshot",
                                                   side_effect=lambda *_: ({"socket-inode"}, {state.root_pid})))
            stack.enter_context(mock.patch.object(codex, "_live_tui_start", return_value=owner[1]))
            stack.enter_context(mock.patch.object(procscan, "read_proc_start", return_value=owner[1]))
            stack.enter_context(mock.patch.object(queue, "_observe_peer_message", side_effect=observe))
            stack.enter_context(mock.patch("session_shell.exact_binding", return_value=(None, "attachment-unavailable")))
            stack.enter_context(mock.patch.object(peer_steward.subprocess, "run",
                                                   side_effect=AssertionError("fixture must not touch a window")))
            state.run = run
            yield state

    def test_empty_codex_request_adds_once_and_receives_its_original_ref(self):
        import peer_request as pr
        pm = peer_steward.peer_message
        for lose_reply in (False, True):
            sid = "01000013-0000-7000-8000-00000000001" + str(int(lose_reply))
            with self.subTest(lose_reply=lose_reply), self._empty_codex_window(sid) as fixture:
                fixture.lose_add = lose_reply
                fixture.history_visible = False
                fixture.draft_on_add = not lose_reply
                body = f"first request through the window address (loss={lose_reply})"
                _code, line = fixture.run("request", "w1:pX", body)
                self.assertIn("delivery=queued-not-delivered", line)
                request = re.search(r"request=(rq-[a-f0-9]+)", line)[1]
                ref = pr.load(request)["revisions"][0]["transfer_ref"]
                self.assertEqual([p["clientUserMessageId"] for p in fixture.adds], ["delivery-peer-" + ref])
                methods = [method for method, _params in fixture.calls]
                self.assertLess(methods.index("thread/turns/list"), methods.index("thread/read"))
                self.assertLess(methods.index("thread/read"), methods.index("screen"))
                self.assertLess(methods.index("screen"), methods.index("thread/queue/add"))
                if lose_reply:
                    self.assertEqual(pm._read_pending(ref)["receipt"], "native-queue-inflight")
                else:
                    self.assertEqual(fixture.screen, CODEX_DRAFT)
                self.assertIn(f"request={request} ", fixture.run("request", "w1:pX", body)[1])
                self.assertEqual(pm.deliver_pending_codex(ref)["status"], "unverified")
                fixture.pending = [{"id": "first-item", **fixture.adds[0]}]
                fixture.turn["status"] = "interrupted"
                self.assertEqual(pm.deliver_pending_codex(ref, start_interrupted=True)["status"], "queued")
                fixture.pending = []
                fixture.history_visible = True
                self.assertEqual(pm.deliver_pending_codex(ref)["status"], "received")
                self.assertEqual(pm._read_pending(ref)["actual_message_id"], "delivery-peer-" + ref)
                received = fixture.run("request", "w1:pX", body)[1]
                self.assertIn(f"request={request} delivery=delivered", received)
                self.assertEqual(len(fixture.adds), 1)
                self.assertEqual([method for method, _params in fixture.calls].count("screen"), 1)
                self.assertNotIn("thread/queue/start", [method for method, _params in fixture.calls])

    def test_empty_codex_first_input_waits_for_each_missing_condition(self):
        cases = (("error_sid", "01000013-0000-7000-8000-000000000099"),
                 ("error_text", "thread/turns/list is unavailable for an unrelated reason"),
                 ("root_pid", 44102), ("read_failed", True),
                 ("screen", CODEX_DRAFT), ("screen", CODEX_FORM))
        for index, (field, value) in enumerate(cases):
            sid = f"01000013-0000-7000-8000-00000000002{index}"
            with self.subTest(field=field, index=index), self._empty_codex_window(sid) as fixture:
                original = getattr(fixture, field)
                setattr(fixture, field, value)
                body = f"first prompt through the window address (case {index})"
                code, waiting = fixture.run("prompt", "w1:pX", body)
                self.assertEqual(code, 0, waiting)
                self.assertIn("prompted=queued", waiting)
                self.assertEqual(fixture.adds, [])
                setattr(fixture, field, original)
                code, queued = fixture.run("prompt", "w1:pX", body)
                self.assertEqual(code, 0, queued)
                ref = re.search(r"ref=([0-9a-f]{32})", waiting)[1]
                self.assertIn("ref=" + ref, queued)
                self.assertEqual([p["clientUserMessageId"] for p in fixture.adds], ["delivery-peer-" + ref])
                self.assertNotIn("thread/queue/start", [method for method, _params in fixture.calls])

    def test_empty_codex_first_input_by_name_or_sid_adds_once(self):
        import peer_request as pr
        cases = (("name", "child", "prompt"), ("sid", None, "prompt"),
                 ("tag", "[3e]", "prompt"), ("name-request", "child", "request"))
        for index, (label, target, command) in enumerate(cases):
            sid = f"01000013-0000-7000-8000-00000000003{index}"
            body = f"first input through the {label} address (case {index})"
            with self.subTest(address=label), self._empty_codex_window(sid) as fixture:
                fixture.history_visible = False
                if label == "tag":
                    self._tags["3e"] = ("codex", sid)
                address = f"codex:{sid}" if label == "sid" else target
                _code, line = fixture.run(command, address, body)
                if command == "prompt":
                    self.assertIn("prompted=queued", line)
                    ref = re.search(r"ref=([0-9a-f]{32})", line)[1]
                else:
                    self.assertIn("delivery=queued-not-delivered", line)
                    request = re.search(r"request=(rq-[a-f0-9]+)", line)[1]
                    ref = pr.load(request)["revisions"][0]["transfer_ref"]
                self.assertEqual([p["clientUserMessageId"] for p in fixture.adds],
                                   ["delivery-peer-" + ref], line)
                methods = [method for method, _params in fixture.calls]
                self.assertLess(methods.index("thread/turns/list"), methods.index("thread/read"))
                self.assertLess(methods.index("thread/read"), methods.index("screen"))
                self.assertLess(methods.index("screen"), methods.index("thread/queue/add"))
                self.assertEqual(methods.count("screen"), 1)
                self.assertNotIn("thread/queue/start", methods)

    def test_sidless_start_shows_its_window_address_and_a_request_by_its_name_waits_for_the_session(self):
        pane = "w1:pX"
        payload = _agent_json("codex", None, "new-window")
        marker = {"targets": {"new-window": {"harness": "codex", "name": "new-window",
                                              "source": "start", "pane": pane, "server": "default",
                                              "start_process": [44101, "123456"]}}}
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(peer_steward, "_HERDR_SESSION", None))
            stack.enter_context(mock.patch.object(peer_steward, "_current_session_identity",
                                                   return_value=("first-request-sender", "claude")))
            stack.enter_context(mock.patch.object(peer_steward, "_observed_start_agent",
                                                   return_value=payload["result"]["agent"]))
            stack.enter_context(mock.patch.object(peer_steward, "_read_screen", return_value=[]))
            stack.enter_context(mock.patch.object(peer_steward, "_mark_started"))
            stack.enter_context(mock.patch("dispatch_contract.process_identity_disposition", return_value="live"))
            stack.enter_context(mock.patch.object(peer_address, "native_sessions", return_value=[
                {"harness": "codex", "sid": "", "pid": 44101, "env": {"HERDR_PANE_ID": pane}}]))
            stack.enter_context(mock.patch.object(peer_steward.peer_message, "_steward_marker", return_value=marker))
            output = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            self.assertEqual(peer_steward.main(["start", "new-window", "--kind", "codex", "--pane", pane]), 0)
            self.assertEqual(peer_steward.main(["request", "new-window", "body"]), 5)
        start, refused = output.getvalue().splitlines()
        with self.subTest(command="start"):
            self.assertIn(f"pane={pane}", start)
            self.assertIn("hint=use-pane-address-instead-of-name", start)
        with self.subTest(command="request"):
            # The name finds the window; the window's own address gets the same answer for now.
            self.assertEqual("request=- delivery=refused reason=target-session-unresolved", refused)

    def test_d1_interrupted_empty_composer_starts_exact_hearting_item(self):
        server = self._AppServer(turn_status="interrupted")
        with self._codex_e2e(server, shell=self._SHELL_IDLE_EMPTY) as env:
            rc, line, ref = env.run("[steer] resume the work")
        self.assertEqual(rc, 0, line)
        self.assertIn("reason=native-queue-started", line)
        self.assertIn("via=session-shell", line)
        self.assertIn("status", [op for _seat, op in env.controls])
        starts = server.params("thread/queue/start")
        self.assertEqual(starts, [{"threadId": env.sid, "queuedSubmissionId": "queued-1"}])
        self.assertEqual(server.params("thread/queue/add")[0]["clientUserMessageId"], "delivery-peer-" + ref)
        row = peer_steward.peer_message._read_pending(ref)
        self.assertEqual((row["state"], row["receipt"]), ("queued", "native-queue-started"))

    def test_d1_interrupted_hold_without_start(self):
        # The shell host's own input judgment (draft, form, focus) or no shell at all
        # gives no start evidence; a person's own queued item holds the start too.
        cases = (("screen-unknown", {**self._SHELL_IDLE_EMPTY, "empty": False}, ()),
                 ("screen-unknown", {**self._SHELL_IDLE_EMPTY, "focused": True}, ()),
                 ("screen-unknown", None, ()),
                 ("user-queue", self._SHELL_IDLE_EMPTY,
                  ({"id": "user-1", "input": [{"type": "text", "text": "mine"}]},)))
        for index, (expected, shell, queue) in enumerate(cases):
            with self.subTest(hold=expected, shell=shell):
                server = self._AppServer(turn_status="interrupted", queue=queue)
                with self._codex_e2e(server, shell=shell) as env:
                    rc, line, ref = env.run("[steer] resume the work %d" % index)
                self.assertEqual(rc, 0, line)
                self.assertEqual(server.params("thread/queue/start"), [])
                self.assertIn("reason=native-queue-held-interrupted:" + expected, line)
                self.assertEqual(server.methods().count("thread/queue/add"), 1)
                self.assertTrue(all(item["id"] != "user-1" for item in server.params("thread/queue/delete")))

    def test_d2_in_progress_steers_active_turn(self):
        server = self._AppServer(turn_status="inProgress")
        with self._codex_e2e(server) as env:
            rc, line, ref = env.run("plain adjustment for the running turn")
        self.assertEqual(rc, 0, line)
        self.assertIn("prompted=queued", line)
        self.assertIn("reason=native-steer-accepted", line)
        text = peer_steward.peer_message._read_pending(ref)["text"]
        self.assertEqual(server.params("turn/steer"), [{
            "threadId": env.sid, "expectedTurnId": "turn-live",
            "clientUserMessageId": "delivery-peer-" + ref,
            "input": [{"type": "text", "text": text}]}])
        self.assertEqual(server.params("thread/queue/add"), [])
        row = peer_steward.peer_message._read_pending(ref)
        self.assertEqual((row["state"], row["receipt"], row["steer_turn_id"]),
                         ("queued", "native-steer-accepted", "turn-live"))

    def test_d2_steer_refusal_falls_back_to_queue_add(self):
        server = self._AppServer(turn_status="inProgress")
        server.errors["turn/steer"] = _queue_error(
            "queue-rpc-refused:turn/steer:-32600:expected turn mismatch", ambiguous=False)
        with self._codex_e2e(server) as env:
            rc, line, ref = env.run("plain adjustment, steer will be refused")
        self.assertEqual(rc, 0, line)
        self.assertIn("reason=native-queue-behind-active-turn", line)
        self.assertEqual(server.methods().count("thread/queue/add"), 1)

    def test_d2_ambiguous_steer_does_not_add(self):
        server = self._AppServer(turn_status="inProgress")
        server.errors["turn/steer"] = _queue_error("queue-websocket-timeout", ambiguous=True)
        with self._codex_e2e(server) as env:
            rc, line, ref = env.run("plain adjustment, steer reply is lost")
        self.assertEqual(rc, 5, line)
        self.assertIn("prompted=unverified", line)
        self.assertEqual(server.params("thread/queue/add"), [])
        row = peer_steward.peer_message._read_pending(ref)
        self.assertEqual((row["state"], row["receipt"], row["steer_turn_id"]),
                         ("unverified", "native-steer-inflight", "turn-live"))

    def test_d2_lost_steer_is_requeued_exactly_once(self):
        server = self._AppServer(turn_status="inProgress")
        with self._codex_e2e(server) as env:
            rc, line, ref = env.run("plain adjustment that Codex later drops")
            self.assertIn("native-steer-accepted", line)
            server.turn_status = "completed"
            first = peer_steward.peer_message.deliver_pending_codex(ref)
            second = peer_steward.peer_message.deliver_pending_codex(ref)
        self.assertEqual(first["status"], "queued", first)
        self.assertEqual(second["status"], "queued", second)
        self.assertEqual(server.methods().count("thread/queue/add"), 1)
        self.assertEqual(server.methods().count("turn/steer"), 1)
        self.assertEqual(peer_steward.peer_message._read_pending(ref)["receipt"], "native-queue-accepted")

    def test_d3_prior_same_sender_rows_are_promoted_before_new_steer(self):
        server = self._AppServer(turn_status="completed",
                                 queue=({"id": "user-1", "input": [{"type": "text", "text": "mine"}]},))
        pm = peer_steward.peer_message
        with self._codex_e2e(server) as env:
            _rc, _line, first_ref = env.run("older note one")
            _rc, _line, second_ref = env.run("older note two")
            foreign_sender = {"harness": "claude", "session_id": "other-sender", "name": "other"}
            recipient = {"harness": "codex", "session_id": env.sid, "name": "child", "pane_id": "w1:pX"}
            _text, foreign_ref = pm.prepare_peer_message(
                "foreign note", foreign_sender, recipient, defer=True)
            server.queue.append({"id": "foreign-1", "clientUserMessageId": "delivery-peer-" + foreign_ref,
                                 "input": [{"type": "text", "text": _text}]})
            with pm.pending_lock(foreign_ref):
                pm._save_pending(dict(pm._read_pending(foreign_ref), state="queued",
                                      receipt="native-queue-accepted"))
            server.calls.clear()
            server.turn_status = "inProgress"
            rc, line, new_ref = env.run("newest note while running")
        self.assertEqual(rc, 0, line)
        steers = [params["clientUserMessageId"] for params in server.params("turn/steer")]
        self.assertEqual(steers, ["delivery-peer-" + first_ref, "delivery-peer-" + second_ref,
                                  "delivery-peer-" + new_ref])
        deleted = [params["queuedSubmissionId"] for params in server.params("thread/queue/delete")]
        self.assertEqual(deleted, ["queued-1", "queued-2"])
        self.assertEqual([m for m in server.methods() if m in {"thread/queue/delete", "turn/steer"}],
                         ["thread/queue/delete", "turn/steer", "thread/queue/delete", "turn/steer", "turn/steer"])
        self.assertEqual(server.params("thread/queue/add"), [])
        self.assertEqual({item["id"] for item in server.queue}, {"user-1", "foreign-1"})
        for ref in (first_ref, second_ref, new_ref):
            self.assertEqual(pm._read_pending(ref)["receipt"], "native-steer-accepted")
        self.assertEqual(pm._read_pending(foreign_ref)["receipt"], "native-queue-accepted")

    def _codex_prompt_receipt(self, result, shell, body="[steer] receipt report"):
        """``shell`` is the recipient shell host's ``status`` reply, None for no attachment."""
        import session_shell
        os.environ["CLAUDE_CODE_SESSION_ID"] = "sid-steward"
        calls, gates = [], []
        payload = _agent_json("codex", "exact-thread", "child", status="working")
        binding = {"harness": "codex", "sid": "exact-thread", "host_pid": 1}

        def deliver(ref, **kwargs):
            gates.append(kwargs.get("start_interrupted", "missing"))
            return result

        attachment = (binding, "") if shell is not None else (None, "attachment-unavailable")
        with mock.patch.object(peer_steward.subprocess, "run", side_effect=self._fake_run(payload, calls)), \
             mock.patch.object(session_shell, "exact_binding", return_value=attachment), \
             mock.patch.object(session_shell, "control", return_value=shell), \
             mock.patch.object(peer_steward, "_read_screen",
                               side_effect=AssertionError("no window screen is read")), \
             mock.patch.object(peer_steward.peer_message, "deliver_pending_codex", side_effect=deliver), \
             mock.patch("builtins.print") as printed:
            rc = peer_steward.main(["prompt", "child", body])
        return rc, printed.call_args[0][0], gates, self._all_records()[-1]["delivery"]["receipt"]

    def test_codex_prompt_passes_the_screen_gate_and_reports_the_real_receipt(self):
        idle = {"ok": True, "state": "idle", "empty": True, "focused": False}
        cases = (
            (idle, True, {"status": "queued", "reason": "native-queue-started"}, 0, "session-shell:"),
            ({**idle, "empty": False}, False,
             {"status": "queued", "reason": "native-queue-held-interrupted:screen-unknown"}, 0, "session-shell:"),
            (None, False, {"status": "queued", "reason": "native-queue-held-interrupted:screen-unknown"},
             0, "codex-queue:"),
            (idle, True, {"status": "queued", "reason": "native-steer-accepted"}, 0, "session-shell:"),
            (idle, True, {"status": "unverified", "reason": "queue-websocket-timeout"}, 0, "session-shell:"),
        )
        for index, (shell, gate, result, rc_expected, via) in enumerate(cases):
            with self.subTest(reason=result["reason"], shell=shell):
                rc, line, gates, receipt = self._codex_prompt_receipt(
                    result, shell, body="[steer] receipt report %d" % index)
                # The outcome follows the row (the mocked queue left it pending; an
                # exact receive is test_codex_exact_history_receipt_is_the_only_prompted_true).
                self.assertEqual((rc, gates), (rc_expected, [gate]), line)
                self.assertIn("reason=" + result["reason"], line)
                self.assertEqual(receipt, via + result["reason"])

    def test_immediate_codex_restart_queues_the_original_sealed_thread_and_ref(self):
        rc, proofs, submissions, ref, pending = self._run_immediate_codex_restart("same-thread")
        self.assertEqual(rc, 0)
        self.assertEqual(proofs, ["codex-thread-original", "codex-thread-original"])
        self.assertEqual(len(submissions), 1)
        self.assertEqual(submissions[0]["thread_id"], "codex-thread-original")
        self.assertEqual(submissions[0]["client_message_id"], "delivery-peer-" + ref)
        self.assertEqual(submissions[0]["message"], pending["text"])
        self.assertEqual((pending["ref"], pending["state"], pending["to"]["session_id"]),
                         (ref, "queued", "codex-thread-original"))

    def test_immediate_codex_restart_still_rejects_changed_or_unknown_current_proof(self):
        for scenario in ("changed-owner", "unknown-proof"):
            with self.subTest(scenario=scenario):
                rc, proofs, submissions, _ref, pending = \
                    self._run_immediate_codex_restart(scenario)
                self.assertEqual(len(proofs), 2)
                self.assertEqual(submissions, [])
                self.assertEqual(pending["state"], "pending")
                self.assertEqual(rc, 0)

    def test_deferred_codex_restart_queues_the_original_sealed_thread_and_ref(self):
        store, duty, _proofs, submissions, ref, pending = \
            self._run_deferred_codex_restart("same-thread")
        self.assertEqual(len(submissions), 1)
        self.assertEqual(submissions[0]["thread_id"], "codex-thread-original")
        self.assertEqual(submissions[0]["client_message_id"], "delivery-peer-" + ref)
        self.assertEqual(submissions[0]["message"], pending["text"])
        self.assertEqual((pending["ref"], pending["state"], pending["to"]["session_id"],
                          pending["to"]["pane_id"]),
                         (ref, "queued", "codex-thread-original", "w1:pDeferred"))
        self.assertEqual(store.get(duty["id"])["state"], "pending")

    def test_codex_exact_history_receipt_is_the_only_prompted_true(self):
        os.environ["CLAUDE_CODE_SESSION_ID"] = "sid-steward"
        payload = _agent_json("codex", "exact-thread", "child", status="idle")
        calls = []

        def consume(ref, *, timeout=1.0, **_kw):
            with peer_steward.peer_message.pending_lock(ref):
                row = peer_steward.peer_message._read_pending(ref)
                peer_steward.peer_message._save_pending(dict(
                    row, state="received", text=None, receipt="exact-native-history"))
            return {"status": "received", "reason": "exact-native-history"}

        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward.subprocess, "run", side_effect=self._fake_run(payload, calls)), \
             mock.patch.object(peer_steward.peer_message, "deliver_pending_codex", side_effect=consume), \
             mock.patch("builtins.print") as printed:
            rc = peer_steward.main(["prompt", "child", "[steer] exact receipt"])
        self.assertEqual(rc, 0)
        self.assertIn("prompted=true", printed.call_args[0][0])
        self.assertIn("reason=exact-native-history", printed.call_args[0][0])
        self.assertEqual(peer_steward.peer_message._read_pending(self._all_records()[-1]["transfer_ref"])["state"],
                         "received")
        self.assertEqual(self._pane_io_calls(calls), [])

    def test_sidless_target_remains_pane_bound_until_native_session_exists(self):
        # A live window whose session has no id yet (first input to a fresh window):
        # Hearting's records hold no session for it, so both its name and its window
        # address are named refusals that retain the body; nothing is typed.
        os.environ["CLAUDE_CODE_SESSION_ID"] = "sid-steward"
        calls = []
        payload = _agent_json("codex", None, "fresh", status="idle")
        for address, reason in (("fresh", "target-name-not-found"), ("w1:pX", "target-session-unresolved")):
            with self.subTest(address=address), \
                 mock.patch.object(peer_steward.subprocess, "run", side_effect=self._fake_run(payload, calls)), \
                 mock.patch("builtins.print") as printed:
                rc = peer_steward.main(["prompt", address, "wait for the exact thread"])
            self.assertEqual(rc, 5)
            self.assertIn("prompted=unverified reason=" + reason, printed.call_args[0][0])
            failed = self._all_records()[-1]
            self.assertNotIn("transfer_ref", failed)
            self.assertEqual(failed["delivery"]["status"], "unknown")
            rows = [row for row in peer_steward.peer_message._pending_rows()
                    if row.get("original_target") == address]
            self.assertEqual(len(rows), 1)
            self.assertIsNone(rows[0]["to"]["session_id"])
        self.assertEqual(self._pane_io_calls(calls), [])

    def test_a_refused_queue_rpc_that_left_the_row_for_the_carrier_is_reported_queued(self):
        os.environ["CLAUDE_CODE_SESSION_ID"] = "sid-steward"
        refused = {"status": "unverified", "reason":
                   "queue-rpc-refused:thread/turns/list:-32600:not materialized yet"}
        with mock.patch.object(peer_steward.peer_message, "deliver_pending_codex", return_value=refused), \
             mock.patch("builtins.print") as printed:
            peer_steward.main(["prompt", "codex:proven-thread", "[steer] first message not sent yet"])
        line = printed.call_args[0][0]
        self.assertIn("prompted=queued", line)
        self.assertIn("queue-rpc-refused:thread/turns/list", line)
        self.assertNotIn("prompted=unverified", line)

    def test_same_sender_recipient_body_retry_reuses_the_same_ref(self):
        os.environ["CLAUDE_CODE_SESSION_ID"] = "sid-steward"
        payload = _agent_json("claude", "sid-child", "child", status="idle")
        refs = []
        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward.subprocess, "run", side_effect=self._fake_run(payload)), \
             mock.patch("builtins.print"):
            for _ in range(2):
                self.assertEqual(peer_steward.main(["prompt", "child", "retry this exact body"]), 0)
                refs.append(self._all_records()[-1]["transfer_ref"])
        self.assertEqual(refs[0], refs[1])
        self.assertEqual(peer_steward.peer_message._read_pending(refs[0])["state"], "pending")

    def test_whole_prompt_resolves_name_tag_and_pane_for_each_harness(self):
        import session_shell
        peer_steward._HERDR_SESSION = "selected"
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                sid = "sid-" + harness
                # One live session: registry name ``child``, window w1:pX on server
                # ``selected``, Fleet number 3e. Claude is shell-attached here.
                self._set_inventory([self._inventory_row(harness=harness, sid=sid)])
                self._tags.clear()
                self._tags["3e"] = (harness, sid)
                callback_sid = {"value": sid}
                binding = {"harness": harness, "sid": sid, "host_pid": 1}
                shell = harness == "claude"

                def host(ref, kind, session):
                    self.assertEqual((kind, session), (harness, sid))
                    text = peer_steward.peer_message._read_pending(ref)["text"]
                    received = peer_steward.peer_message.receive_peer_message(
                        text, {"harness": kind, "session_id": callback_sid["value"]})
                    return {"ok": received == 0}

                def queue(ref, *, timeout=1.0, **_kw):
                    with peer_steward.peer_message.pending_lock(ref):
                        row = peer_steward.peer_message._read_pending(ref)
                        peer_steward.peer_message._save_pending(dict(
                            row, state="queued", receipt="native-queue-accepted"))
                    return {"status": "queued", "reason": "native-queue-accepted"}

                with mock.patch.object(peer_steward, "_current_session_identity",
                                       return_value=("sender-session", "claude")), \
                     mock.patch.object(peer_steward, "_from_name",
                                       side_effect=lambda h, s: "sender" if s == "sender-session" else None), \
                     mock.patch.object(session_shell, "exact_binding",
                                       return_value=(binding, "") if shell else (None, "attachment-unavailable")), \
                     mock.patch.object(session_shell, "deliver_pending", side_effect=host) as send, \
                     mock.patch.object(peer_steward, "_read_screen",
                                       side_effect=AssertionError("no window screen is read")), \
                     mock.patch.object(peer_steward, "_herdr_prompt",
                                       side_effect=AssertionError("no window input")), \
                     mock.patch.object(peer_steward.peer_message, "deliver_pending_codex",
                                       side_effect=queue) as codex_queue, \
                     mock.patch("builtins.print") as printed:
                    for address in ("child", "[3e]", "w1:pX"):
                        rc = peer_steward.main([
                            "prompt", address, f"[steer] {harness} via {address}"])
                        self.assertEqual(rc, 0,
                                         printed.call_args[0][0])
                    if harness == "claude":
                        callback_sid["value"] = "wrong-current-session"
                        rc = peer_steward.main([
                            "prompt", "child", "[steer] mismatched callback cannot receive"])
                        self.assertEqual(rc, 0, printed.call_args[0][0])
                        self.assertIn("prompted=queued", printed.call_args[0][0])

                records = [row for row in self._all_records()
                           if row.get("transfer_ref")
                           and row.get("kind") == "steer"
                           and row.get("from", {}).get("session_id") == "sender-session"
                           and row.get("to", {}).get("harness") == harness]
                self.assertEqual(len(records), 4 if harness == "claude" else 3)
                for address, ledger in zip(("child", "[3e]", "w1:pX"), records):
                    pending = peer_steward.peer_message._read_pending(ledger["transfer_ref"])
                    self.assertEqual((pending["to"]["harness"], pending["to"]["session_id"]),
                                     (harness, sid))
                    self.assertEqual((ledger["to"]["harness"], ledger["to"]["session_id"],
                                      ledger["to"]["name"]), (harness, sid, address))
                    if harness == "claude":
                        self.assertEqual((pending["state"], pending["receipt"]),
                                         ("received", "exact-peer-ref"))
                    if harness == "codex":
                        self.assertEqual(pending["state"], "queued")
                    if harness == "opencode":
                        self.assertEqual(pending["state"], "pending")
                        duty = peer_steward.peer_obligations.ObligationStore().get(
                            "message-" + ledger["transfer_ref"])
                        identity = duty["intent"]["identity"]
                        self.assertEqual((identity["server"], identity["session_id"],
                                          duty["intent"]["target"]),
                                         ("selected", sid, harness + ":" + sid))
                if harness == "claude":
                    unreceived = records[-1]
                    pending = peer_steward.peer_message._read_pending(unreceived["transfer_ref"])
                    self.assertNotEqual(pending["state"], "received")
                    self.assertNotEqual(pending.get("receipt"), "exact-peer-ref")
                    self.assertEqual(send.call_count, 4)
                else:
                    send.assert_not_called()
                self.assertEqual(codex_queue.call_count, 3 if harness == "codex" else 0)

    def test_unresolved_full_prompt_retains_body_without_native_submission(self):
        peer_steward._HERDR_SESSION = "selected"
        cases = []
        for harness in ("claude", "codex", "opencode"):
            cases.append((harness, "absent", "target-name-not-found"))
            cases.append((harness, "ambiguous", "target-name-ambiguous"))
            cases.append((harness, "unknown", "target-observation-unavailable"))
        for index, (harness, mode, reason) in enumerate(cases):
            with self.subTest(harness=harness, mode=mode):
                target = "absent-" + harness if mode == "absent" else "child"
                if mode == "ambiguous":
                    self._set_inventory([
                        self._inventory_row(harness=harness, sid="sid-a", name="child", pane="w1:pA"),
                        self._inventory_row(harness=harness, sid="sid-b", name="child", pane="w1:pB")])
                else:
                    self._set_inventory([self._inventory_row(harness=harness, sid="sid-known")])
                args = peer_steward.build_parser().parse_args(
                    ["prompt", target, "private body " + str(index)])
                before = len(self._all_records())
                unreadable = (mock.patch.object(peer_address, "native_sessions",
                                                side_effect=OSError("process table unreadable"))
                              if mode == "unknown" else contextlib.nullcontext())
                with unreadable, \
                     mock.patch.object(peer_steward, "_current_session_identity",
                                       return_value=("sender-session", "claude")), \
                     mock.patch.object(peer_steward, "_from_name", return_value="sender"), \
                     mock.patch.object(peer_steward.peer_message, "prepare_peer_message",
                                       wraps=peer_steward.peer_message.prepare_peer_message) as prepare, \
                     mock.patch.object(peer_steward.peer_message, "deliver_pending_codex") as codex, \
                     mock.patch.object(peer_steward, "_herdr_prompt") as herdr_send, \
                     mock.patch.object(peer_steward, "_schedule_message_obligation") as schedule, \
                     mock.patch("builtins.print") as printed:
                    rc = peer_steward.cmd_prompt(args)
                self.assertEqual(rc, 5)
                self.assertNotIn("private body", printed.call_args[0][0])
                self.assertIn("prompted=unverified reason=" + reason, printed.call_args[0][0])
                ledger = self._all_records()[before:][-1]
                self.assertNotIn("transfer_ref", ledger)
                self.assertEqual((ledger["to"]["name"], ledger["summary"],
                                  ledger["delivery"]["status"]), (target, "", "unknown"))
                self.assertIn(reason, ledger["delivery"]["receipt"])
                prepare.assert_called_once()
                codex.assert_not_called()
                herdr_send.assert_not_called()
                schedule.assert_called_once()
                row = peer_steward.peer_message._read_pending(schedule.call_args.args[0]["ref"])
                self.assertIn("private body " + str(index), row["text"])
                self.assertIsNone(row["to"]["session_id"])
                self.assertEqual(peer_steward.peer_obligations.ObligationStore().list(), [])

    def test_whole_prompt_rejects_sid_and_pane_replacement_and_pid_change(self):
        import session_shell
        peer_steward._HERDR_SESSION = "selected"
        sid = "sid-original"
        self._set_inventory([self._inventory_row(harness="claude", sid=sid)])
        # The shell attachment is replaced (new host/native process) between the
        # resolution read and the delivery boundary: nothing is delivered.
        first = {"harness": "claude", "sid": sid, "host_pid": 101, "native_pid": 201}
        replaced = dict(first, host_pid=102, native_pid=202)
        attachments = iter(((first, ""), (replaced, "")))
        with mock.patch.object(session_shell, "exact_binding",
                               side_effect=lambda *_a: next(attachments, (replaced, ""))), \
             mock.patch.object(session_shell, "deliver_pending") as deliver, \
             mock.patch.object(peer_steward, "_current_session_identity",
                               return_value=("sender-session", "codex")), \
             mock.patch.object(peer_steward, "_from_name", return_value="sender"), \
             mock.patch("builtins.print") as printed:
            rc = peer_steward.main(["prompt", "child", "[steer] keep the original process"])
        self.assertEqual(rc, 0)
        self.assertIn("reason=target-process-changed", printed.call_args[0][0])
        deliver.assert_not_called()
        record = self._all_records()[-1]
        pending = peer_steward.peer_message._read_pending(record["transfer_ref"])
        self.assertEqual((pending["state"], pending["to"]["session_id"]), ("pending", sid))
        duty = peer_steward.peer_obligations.ObligationStore().get(
            "message-" + record["transfer_ref"])
        identity = duty["intent"]["identity"]
        self.assertEqual((identity["server"], identity["session_id"], duty["intent"]["target"]),
                         ("selected", sid, "claude:" + sid))

        # A caller that pinned its recipient refuses an address now naming another session.
        self._set_inventory([self._inventory_row(harness="codex", sid="sid-replacement")])
        args = peer_steward.build_parser().parse_args(["prompt", "child", "[steer] pin the original SID"])
        with mock.patch.object(peer_steward.peer_message, "deliver_pending_codex") as queued, \
             mock.patch.object(peer_steward, "_current_session_identity",
                               return_value=("sender-session", "claude")), \
             mock.patch.object(peer_steward, "_from_name", return_value="sender"), \
             mock.patch("builtins.print") as printed:
            rc = peer_steward.cmd_prompt(args, expected_recipient=("codex", sid))
        self.assertEqual(rc, 5)
        self.assertIn("target-identity-changed", printed.call_args[0][0])
        queued.assert_not_called()
        self.assertFalse([row for row in peer_steward.peer_message._pending_rows()
                          if row["to"].get("session_id") == "sid-replacement"])

    def test_deferred_resume_keeps_the_sealed_endpoint_pane_and_session(self):
        import session_shell
        peer_steward._HERDR_SESSION = "selected"
        payload = _agent_json("opencode", "oc-original", "child", status="idle")
        with mock.patch.object(peer_steward.subprocess, "run",
                               side_effect=self._fake_run(payload, [])), \
             mock.patch.object(peer_steward, "_current_session_identity",
                               return_value=("sender-session", "claude")), \
             mock.patch.object(peer_steward, "_from_name", return_value="sender"), \
             mock.patch("builtins.print"):
            self.assertEqual(peer_steward.main(
                ["prompt", "child", "[steer] defer on the original recipient"]), 0)
        record = self._all_records()[-1]
        ref = record["transfer_ref"]
        store = peer_steward.peer_obligations.ObligationStore()
        duty = store.get("message-" + ref)
        self.assertEqual(duty["intent"]["target"], "opencode:oc-original")
        identity = duty["intent"]["identity"]
        self.assertEqual((identity["server"], identity["harness"], identity["session_id"]),
                         ("selected", "opencode", "oc-original"))

        # Another session now holds the name and the window: the courier keeps the seal.
        self._set_inventory([self._inventory_row(harness="opencode", sid="oc-replacement")])
        with mock.patch.object(peer_steward.peer_message, "deliver_pending_codex") as codex, \
             mock.patch.object(session_shell, "deliver_pending") as shell:
            peer_steward._resume_message_obligation(duty, store)
        codex.assert_not_called()
        shell.assert_not_called()
        resumed = store.get(duty["id"])
        identity = resumed["intent"]["identity"]
        self.assertEqual((resumed["state"], identity["server"], identity["session_id"]),
                         ("pending", "selected", "oc-original"))
        # OpenCode waits for its plugin callback: that is the courier's recorded reason for it.
        self.assertEqual(resumed["observation"]["reason"], "awaiting-native-callback")
        pending = peer_steward.peer_message._read_pending(ref)
        self.assertEqual((pending["state"], pending["to"]["session_id"]), ("pending", "oc-original"))

    def test_claude_prompt_guard_accepts_a_finished_turn_but_not_work_or_questions(self):
        ident = {"harness": "claude", "session_id": "sid-1", "pane": "w1:p1"}
        proof = {"pid": 1, "start": "2", "pid_namespace": "pid:[1]", "session_id": "sid-1"}
        ready = mock.Mock(state="ready", reason=None)
        for state, expected in (("idle", None), ("done", None), ("working", "native-state-working"),
                                ("blocked", "native-state-blocked")):
            with self.subTest(state=state), \
                 mock.patch.object(peer_steward, "_retire_target", return_value=(state, ident, 0, None)), \
                 mock.patch.object(peer_steward, "_prompt_current_candidate",
                                   return_value=({"_native_session_id": "sid-1"}, None)), \
                 mock.patch.object(peer_steward, "_agent_state", return_value=(state, "w1:p1")), \
                 mock.patch.object(peer_steward, "_pane_readiness", return_value=ready), \
                 mock.patch.object(peer_steward, "_prompt_foreground_proof", return_value=proof), \
                 mock.patch.object(peer_steward, "_read_screen", return_value=["> "]), \
                 mock.patch.object(peer_steward, "_screen_ready", return_value=None):
                reason, got = peer_steward._native_idle_prompt_guard("w1:p1", "claude", "sid-1", "w1:p1")
                self.assertEqual(reason, expected)
                self.assertEqual(got, proof if expected is None else None)

    def test_source_has_no_general_prompt_observation_or_no_verify_bypass(self):
        source = (_HERE / "../utilities/peer-steward.py").resolve().read_text()
        # The function itself: the "# --- clear:" section that followed it moved to
        # peer_steward_duties.py when this file was split.
        import ast
        segments = {node.name: ast.get_source_segment(source, node) for node in ast.parse(source).body
                    if isinstance(node, ast.FunctionDef)}
        prompt = segments["cmd_prompt"]
        for obsolete in ("_prompt_box", "_verify_after_send", "_transcript_arrival",
                         "_prompt_input_reason", "no_verify", "state-flip"):
            self.assertNotIn(obsolete, prompt)
        # Every address resolves from Hearting records and goes to the native carrier.
        # Only the guarded first-input queue add may read the composer.
        # The display-name slug retry wraps the same resolver (_resolve_address_name).
        self.assertIn("_resolve_address_name(", prompt)
        self.assertIn("peer_address.resolve(", segments["_resolve_address_name"])
        self.assertIn("_cmd_prompt_native(", prompt)
        for path in ("cmd_prompt", "_cmd_prompt_native", "_prompt_unresolved"):
            for window_io in ("_herdr_prompt", "send-text", "send-keys", "_pane_send"):
                self.assertNotIn(window_io, segments[path], (path, window_io))
        self.assertNotIn("_read_screen", segments["cmd_prompt"])
        self.assertNotIn("_read_screen", segments["_prompt_unresolved"])
        native = segments["_cmd_prompt_native"]
        self.assertNotIn("_read_screen", native.split("if first_input:", 1)[0])
        self.assertLessEqual(native.count("_read_screen"), 1)
        self.assertNotIn("--no-verify", peer_steward.build_parser().format_help())


class RetainedRunNoticeCarrierTest(_TmpRootMixin, unittest.TestCase):
    def parent_row(self, sid):
        from route_identity import route_hash
        route = {"route_id": "rt-notice-parent", "nodes": [{"id": "execute"}]}
        route["route_hash"] = route_hash(route)
        path = self.tmp_root / "notice-parent.json"
        path.write_text(json.dumps(route))
        metadata = {"attempt_schema_version": "2", "attempt_id": "att-owner", "parent_sid": sid, "parent_harness": "claude",
            "parent_completion_delivery": "claude-parent-runtime", "dispatch_depth": "1",
            "worker_type": "owner", "registered_worker": "1", "harness": "claude",
            "pid": str(os.getpid()), "pid_start": peer_steward._proc_start_ticks(os.getpid()),
            "route_file": str(path), "route_id": route["route_id"],
            "route_hash": route["route_hash"], "route_node": "execute"}
        self.jobs_path.write_text("now\trunning\t/fixture\t/fixture\towner\t" +
            ",".join(key + "=" + value for key, value in metadata.items()) + "\n")

    def succession(self, origin, target):
        import session_tidy
        session_tidy._append_ledger_entry(session_tidy.Seat("pane", "retained-run-notice"),
            {"event": "succession", "source": "tidy-clear", "harness": "claude",
             "from": origin, "sid": target, "ts": 1})

    def setUp(self):
        super().setUp()
        self.sid = "fixture-owner-session"
        self.pane = "w1:p-notice"
        self.ident = {"pane": self.pane, "harness": "claude", "session_id": self.sid,
                      "pid": os.getpid(), "pid_start": peer_steward._proc_start_ticks(os.getpid()),
                      "pid_namespace": os.readlink("/proc/self/ns/pid")}

    def _notice(self, harness, key="checkpoint:run-1:slot-1"):
        import session_notice
        with mock.patch.object(peer_steward.peer_obligations, "ensure_normal_runner",
                               return_value=False), \
                mock.patch.object(peer_steward.peer_obligations,
                                  "request_dispatch_reconciliation", return_value=False):
            return session_notice.notify(harness, self.sid, key=key,
                subject="experiment checkpoint", text="run=run-1; ETA total 2h",
                route_id="route-fixture", jobs=self.jobs_path)

    def _native_address_notice(self, harness, *, changed=False):
        import session_shell
        import dispatch_pending_delivery as pending_delivery
        notice = self._notice(harness)
        store = peer_steward.peer_obligations.ObligationStore(self.tmp_root)
        duty, = store.list(kinds={"run-notice"})
        attachment = {"harness": harness, "sid": self.sid,
                      "native_pid": os.getpid(), "native_start": self.ident["pid_start"]}
        observations = []
        def attached(*args):
            observations.append(args)
            return (None, "attachment-changed") if changed and len(observations) > 1 else (attachment, "")
        sends = []
        def receive(args, *, expected_recipient, on_prepared, producer_binding):
            self.assertEqual(args.target, harness + ":" + self.sid)
            self.assertEqual(expected_recipient, (harness, self.sid))
            body = Path(args.body_file).read_text()
            text, ref = peer_steward.peer_message.prepare_peer_message(body,
                {"harness": "runtime", "session_id": None, "name": "Hearting runtime"},
                {"harness": harness, "session_id": self.sid}, defer=True,
                refs=args.ref, producer_binding=producer_binding)
            on_prepared(ref)
            sends.append(ref)
            self.assertEqual(peer_steward.peer_message.receive_peer_message(
                text, {"harness": harness, "session_id": self.sid}), 0)
            return 0
        with mock.patch.object(session_shell, "exact_binding", side_effect=attached), \
             mock.patch.object(peer_steward.subprocess, "run", side_effect=OSError("no terminal multiplexer")) as external, \
             mock.patch.object(peer_steward, "cmd_prompt", side_effect=receive) as prompt:
            peer_steward._resume_session_notice_obligations([duty], store)
            if changed or harness == "opencode":
                # Ordinary OpenCode run notices retain their native plugin owner;
                # message-question answers use the answer-binding path (PTY proof).
                prompt.assert_not_called()
                self.assertEqual(pending_delivery.read(self.tmp_root, self.sid, notice["delivery_id"])["state"], "pending")
            else:
                self.assertEqual(len(sends), 1)
                peer_steward._resume_session_notice_obligations([store.get(duty["id"])], store)
                self.assertEqual(len(sends), 1)
                self.assertEqual(pending_delivery.read(self.tmp_root, self.sid, notice["delivery_id"])["state"], "acked")
            external.assert_not_called()

    def test_claude_notice_uses_the_exact_native_address_without_herdr(self):
        self._native_address_notice("claude")

    def test_codex_notice_uses_the_exact_native_address_without_herdr(self):
        self._native_address_notice("codex")

    def test_opencode_ordinary_notice_keeps_its_native_carrier(self):
        self._native_address_notice("opencode")

    def test_changed_shell_attachment_cannot_claim_or_prepare_a_notice(self):
        self._native_address_notice("claude", changed=True)

    def _shell_host(self, harness, target_sid, *, target_state="idle", receive=None, sends=None):
        """Patches for one shell-attached recipient whose host injects into idle, empty input.

        ``receive(text)`` is the recipient's native receiver for the injected text."""
        import session_shell
        binding = {"harness": harness, "sid": target_sid, "host_pid": 1, "native_pid": os.getpid()}
        sends = [] if sends is None else sends

        def deliver(ref, kind, sid):
            self.assertEqual((kind, sid), (harness, target_sid))
            if target_state != "idle":
                return {"ok": False, "reason": "not-idle-empty", "not_started": True}
            text = peer_steward.peer_message._read_pending(ref)["text"]
            sends.append(text)
            if receive is not None:
                receive(text)
            return {"ok": True}
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.object(
            session_shell, "exact_binding",
            side_effect=lambda kind, sid: ((binding, "") if (kind, sid) == (harness, target_sid)
                                           else (None, "attachment-unavailable"))))
        stack.enter_context(mock.patch.object(session_shell, "deliver_pending", side_effect=deliver))
        stack.enter_context(mock.patch.object(
            peer_steward, "_herdr_prompt", side_effect=AssertionError("no window input")))
        stack.enter_context(mock.patch.object(
            peer_steward, "_read_screen", side_effect=AssertionError("no window screen is read")))
        return stack, sends

    def _run_notice_duty(self, harness, duty, *, fail_ack=False, forget_binding=False,
                         target_state="idle", target_sid=None,
                         queue_accept_only=False, duties=None, input_observer=None,
                         native_queue_impl=None):
        """Claude/OpenCode recipients are shell-attached (host inject); Codex is present
        and takes its exact native queue. No window is read or typed into."""
        import dispatch_pending_delivery as pending_delivery
        target_sid = target_sid or self.sid
        store = peer_steward.peer_obligations.ObligationStore(self.tmp_root)

        def receive(body):
            if input_observer:
                input_observer(harness, target_sid, body)
            if fail_ack:
                with mock.patch.object(pending_delivery, "ack_received",
                                       side_effect=OSError("fixture ack failure")):
                    rc = peer_steward.peer_message.receive_peer_message(
                        body, {"harness": harness, "session_id": target_sid})
            elif forget_binding:
                with mock.patch.object(peer_steward.peer_message, "_ack_registered_delivery",
                                       return_value=False):
                    rc = peer_steward.peer_message.receive_peer_message(
                        body, {"harness": harness, "session_id": target_sid})
            else:
                rc = peer_steward.peer_message.receive_peer_message(
                    body, {"harness": harness, "session_id": target_sid})
            self.assertEqual(rc, 0)
        sends = []
        def native_queue(ref, *, timeout=1.0, **_kw):
            row = peer_steward.peer_message._read_pending(ref)
            self.assertIsNotNone(row)
            sends.append(row["text"])
            if queue_accept_only:
                with peer_steward.peer_message.pending_lock(ref):
                    current = peer_steward.peer_message._read_pending(ref)
                    peer_steward.peer_message._save_pending(dict(
                        current, state="queued", receipt="native-queue-accepted"))
                return {"status": "queued", "reason": "fixture-native-queue-accepted"}
            receive(row["text"])
            return {"status": "received", "reason": "fixture-exact-native-history"}
        if harness == "codex":
            host = contextlib.ExitStack()
            host.enter_context(mock.patch.object(
                peer_steward, "_herdr_prompt", side_effect=AssertionError("no window input")))
        else:
            host, _sends = self._shell_host(harness, target_sid, target_state=target_state,
                                            receive=receive, sends=sends)
        with host, \
                mock.patch.object(peer_address, "presence",
                                  side_effect=lambda kind, sid, **_kw: "present" if (kind, sid) == (harness, target_sid)
                                  else "absent"), \
                mock.patch.object(peer_steward.subprocess, "run",
                                  side_effect=OSError("no terminal multiplexer")), \
                mock.patch.object(peer_steward, "_current_session_identity",
                                  return_value=("fixture-steward", "claude")), \
                mock.patch.object(peer_steward, "_from_name", return_value="fixture-steward"), \
                mock.patch.object(peer_steward, "_project_of", return_value=str(self.tmp_root)), \
                mock.patch.object(peer_steward.peer_message, "deliver_pending_codex",
                                  side_effect=native_queue_impl or native_queue):
            peer_steward._reconcile_obligations(
                store, duties=peer_steward._runner_duties(store, duties or [duty]))
        return store, sends

    def _resume_claude_message_duty(self, duty, store):
        """The message courier delivers through the idle recipient's shell host."""
        def receive(body):
            self.assertEqual(peer_steward.peer_message.receive_peer_message(
                body, {"harness": "claude", "session_id": self.sid}), 0)
        host, sends = self._shell_host("claude", self.sid, receive=receive)
        with host:
            peer_steward._resume_message_obligation(duty, store)
        return sends

    def test_claude_and_codex_native_receipts_ack_the_same_retained_notice(self):
        for harness in ("claude", "codex"):
            with self.subTest(harness=harness):
                notice = self._notice(harness, key="checkpoint:" + harness)
                self.assertEqual(notice["attempt_ids"], [])
                duplicate = self._notice(harness, key="checkpoint:" + harness)
                self.assertEqual(duplicate["delivery_id"], notice["delivery_id"])
                store = peer_steward.peer_obligations.ObligationStore(self.tmp_root)
                duty, = [item for item in store.list(kinds={"run-notice"})
                         if item["intent"]["delivery_id"] == notice["delivery_id"]]
                store, sends = self._run_notice_duty(harness, duty)
                import dispatch_pending_delivery as pending_delivery
                current = pending_delivery.read(
                    self.tmp_root, self.sid, notice["delivery_id"])
                self.assertEqual(current["state"], "acked")
                self.assertEqual(len(sends), 1)
                self.assertEqual(store.get(duty["id"])["state"], "complete")

    def test_codex_notice_waits_for_the_in_turn_carrier_while_a_turn_runs(self):
        # PG-45: one carrier per notice. While the Codex turn runs the courier
        # leaves it pending for the in-turn carrier; once idle it queues as before.
        import dispatch_pending_delivery as pending_delivery
        notice = self._notice("codex", key="checkpoint:active-turn")
        store = peer_steward.peer_obligations.ObligationStore(self.tmp_root)
        duty, = store.list(kinds={"run-notice"})
        with mock.patch.object(peer_steward, "_codex_turn_in_progress",
                               return_value=True) as running:
            store, sends = self._run_notice_duty("codex", duty)
        running.assert_called_with(self.sid)
        self.assertEqual(sends, [])
        self.assertEqual(pending_delivery.read(
            self.tmp_root, self.sid, notice["delivery_id"])["state"], "pending")
        held = store.get(duty["id"])
        self.assertEqual(held["observation"]["reason"], "codex-turn-active-in-turn-carrier")
        self.assertNotIn("transfer_ref", held["observation"])
        with mock.patch.object(peer_steward, "_codex_turn_in_progress", return_value=False):
            store, sends = self._run_notice_duty("codex", held)
        self.assertEqual(len(sends), 1)
        self.assertEqual(pending_delivery.read(
            self.tmp_root, self.sid, notice["delivery_id"])["state"], "acked")

    def test_claude_notice_does_not_ask_for_a_codex_turn(self):
        notice = self._notice("claude", key="checkpoint:claude-active")
        store = peer_steward.peer_obligations.ObligationStore(self.tmp_root)
        duty, = store.list(kinds={"run-notice"})
        with mock.patch.object(peer_steward, "_codex_turn_in_progress",
                               return_value=True) as running:
            store, sends = self._run_notice_duty("claude", duty)
        running.assert_not_called()
        self.assertEqual(len(sends), 1)
        self.assertTrue(notice["delivery_id"])

    def test_codex_turn_probe_is_unknown_without_an_app_server(self):
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.tmp_root / "no-codex")}):
            self.assertFalse(peer_steward._codex_turn_in_progress("thread-x"))

    def test_codex_queue_acceptance_stays_unacked_until_exact_native_receipt(self):
        import dispatch_pending_delivery as pending_delivery
        notice = self._notice("codex", key="checkpoint:queue-then-receipt")
        store = peer_steward.peer_obligations.ObligationStore(self.tmp_root)
        duty, = store.list(kinds={"run-notice"})
        store, sends = self._run_notice_duty("codex", duty, queue_accept_only=True,
                                             target_state="working")
        current = pending_delivery.read(self.tmp_root, self.sid, notice["delivery_id"])
        self.assertEqual(current["state"], "sent-ambiguous")
        transfer_ref = store.get(duty["id"])["observation"]["transfer_ref"]
        transfer = peer_steward.peer_message._read_pending(transfer_ref)
        self.assertEqual(transfer["state"], "queued")
        self.assertEqual(len(sends), 1)
        self.assertEqual(peer_steward.peer_message.receive_peer_message(
            transfer["text"], {"harness": "codex", "session_id": self.sid}), 0)
        refreshed = store.get(duty["id"])
        peer_steward._reconcile_obligations(
            store, duties=peer_steward._runner_duties(store, [refreshed]))
        self.assertEqual(pending_delivery.read(
            self.tmp_root, self.sid, notice["delivery_id"])["state"], "acked")
        self.assertEqual(store.get(duty["id"])["state"], "complete")

    def test_ack_retry_preserves_consumed_receipt_without_resending(self):
        notice = self._notice("claude", key="attention:run-1:nan")
        store = peer_steward.peer_obligations.ObligationStore(self.tmp_root)
        duty, = store.list(kinds={"run-notice"})
        store, sends = self._run_notice_duty("claude", duty, fail_ack=True)
        import dispatch_pending_delivery as pending_delivery
        transfer_ref = store.get(duty["id"])["observation"]["transfer_ref"]
        transfer = peer_steward.peer_message._read_pending(transfer_ref)
        self.assertEqual(transfer["state"], "received")
        pending_before = pending_delivery.read(
            self.tmp_root, self.sid, notice["delivery_id"])
        self.assertEqual(pending_before["state"], "sent-ambiguous")
        refreshed = store.get(duty["id"])
        with mock.patch.object(peer_steward.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], 0, "{}", "")):
            peer_steward._reconcile_obligations(
                store, duties=peer_steward._runner_duties(store, [refreshed]))
        pending_after = pending_delivery.read(
            self.tmp_root, self.sid, notice["delivery_id"])
        self.assertEqual(pending_after["state"], "acked")
        self.assertEqual(len(sends), 1)
        self.assertEqual(store.get(duty["id"])["state"], "complete")

    def test_busy_claude_recipient_is_delivered_by_the_existing_runner_when_idle(self):
        import dispatch_pending_delivery as pending_delivery
        notice = self._notice("claude", key="checkpoint:busy-then-idle")
        store = peer_steward.peer_obligations.ObligationStore(self.tmp_root)
        duty, = store.list(kinds={"run-notice"})
        store, sends = self._run_notice_duty("claude", duty, target_state="working")
        self.assertEqual(sends, [])
        self.assertEqual(pending_delivery.read(
            self.tmp_root, self.sid, notice["delivery_id"])["state"], "sent-ambiguous")
        transfer_ref = store.get(duty["id"])["observation"]["transfer_ref"]
        # The next notice pass hands the still-pending transfer to its message courier.
        store, sends = self._run_notice_duty("claude", store.get(duty["id"]), target_state="working")
        self.assertEqual(sends, [])
        message_duty = store.get("message-" + transfer_ref)
        self.assertIsNotNone(message_duty)
        self.assertEqual(len(self._resume_claude_message_duty(message_duty, store)), 1)
        self.assertEqual(pending_delivery.read(
            self.tmp_root, self.sid, notice["delivery_id"])["state"], "acked")
        self.assertEqual(store.get(duty["id"])["state"], "complete")

    def test_received_but_unbound_history_is_not_resent(self):
        notice = self._notice("claude", key="checkpoint:unknown-history")
        store = peer_steward.peer_obligations.ObligationStore(self.tmp_root)
        duty, = store.list(kinds={"run-notice"})
        store, sends = self._run_notice_duty("claude", duty, forget_binding=True)
        current = store.get(duty["id"])
        transfer_ref = current["observation"]["transfer_ref"]
        transfer = peer_steward.peer_message._read_pending(transfer_ref)
        self.assertEqual((transfer["state"], transfer["receipt"]),
                         ("received", "exact-peer-ref"))
        observation = dict(current["observation"])
        observation["transfer_bindings"] = {}
        current = store.update(duty["id"], observation=observation)
        peer_steward._reconcile_obligations(
            store, duties=peer_steward._runner_duties(store, [current]))
        self.assertEqual(store.get(duty["id"])["observation"]["reason"],
                         "received-notice-history-unbound")
        self.assertEqual(len(sends), 1)
        import dispatch_pending_delivery as pending_delivery
        self.assertEqual(pending_delivery.read(
            self.tmp_root, self.sid, notice["delivery_id"])["state"], "sent-ambiguous")

    def test_referenced_group_busy_retry_keeps_original_body_ref_and_receipts(self):
        import session_notice
        import dispatch_pending_delivery as pending
        peer = peer_steward.peer_message
        records = [session_notice.notify("claude", self.sid, key="long-checkpoint-" + str(index),
            subject="experiment checkpoint", text="metric=0.5; " + "observed " * 60,
            jobs=self.jobs_path) for index in range(8)]
        store = peer_steward.peer_obligations.ObligationStore(self.tmp_root)
        duties = store.list(kinds={"run-notice"})
        store, sends = self._run_notice_duty("claude", duties[0], duties=duties, target_state="working")
        self.assertEqual(sends, [])
        ref = store.get(duties[0]["id"])["observation"]["transfer_ref"]
        transfer = peer._read_pending(ref)
        # No window read proves a read scope now: the group body is sealed inline.
        self.assertIsNone(transfer.get("body_ref"))
        original_text = transfer["text"]
        self.assertEqual(original_text.count("HEARTING_RECEIPT_V1 "), 8)
        seal = peer._transfer_path(ref).read_bytes()
        # The next pass hands the pending group to its message courier, which delivers
        # the same sealed text once the recipient is idle.
        store, sends = self._run_notice_duty("claude", store.get(duties[0]["id"]), duties=[
            store.get(duty["id"]) for duty in duties], target_state="working")
        self.assertEqual(sends, [])
        self.assertEqual(self._resume_claude_message_duty(store.get("message-" + ref), store),
                         [original_text])
        self.assertEqual(peer._read_pending(ref)["state"], "received")
        self.assertEqual(peer._transfer_path(ref).read_bytes(), seal)
        self.assertEqual(len(list(peer._transfer_path(ref).parent.glob("*.json"))), 1)
        self.assertTrue(all(pending.read(self.tmp_root, self.sid, record["delivery_id"])["state"] == "acked"
                            for record in records))

    def test_parent_handover_refreshes_recipient_without_rekeying_notice(self):
        import dispatch_completion_join as join
        import dispatch_pending_delivery as pending_delivery
        import dispatch_seat_handover as handover
        import session_notice
        original_sid, successor_sid = "sid-parent-old", "sid-parent-new"
        self.parent_row(original_sid)
        lineage = {"kind": "attempt-parent", "attempt_id": "att-owner",
                   "harness": "claude", "session_id": original_sid}
        with mock.patch.object(peer_steward.peer_obligations, "ensure_normal_runner",
                               return_value=False), \
                mock.patch.object(peer_steward.peer_obligations,
                                  "request_dispatch_reconciliation", return_value=False):
            notice = session_notice.notify("claude", original_sid, key="final:handover",
                subject="experiment final", text="run=run-3; completed",
                jobs=self.jobs_path, lineage=lineage)
        identity = {"jobs": str(self.jobs_path), "storage_recipient": original_sid,
                    "recipient_harness": "claude", "recipient_session_id": original_sid,
                    "lineage": lineage}
        first = peer_steward.peer_obligations._ordinary_notice_target(
            identity, "claude-parent-runtime")
        self.succession(original_sid, successor_sid)
        second = peer_steward.peer_obligations._ordinary_notice_target(
            identity, "claude-parent-runtime")
        before = pending_delivery.read(self.tmp_root, original_sid, notice["delivery_id"])
        frozen = pending_delivery.received_ack_identity(before, original_sid, notice["delivery_id"])
        after = pending_delivery.read(self.tmp_root, original_sid, notice["delivery_id"])
        self.assertEqual(first, ("claude", original_sid, original_sid))
        self.assertEqual(second, ("claude", successor_sid, original_sid))
        self.assertEqual(after["delivery_id"], notice["delivery_id"])
        self.assertEqual(after["receipt_digest"], notice["receipt_digest"])
        self.assertEqual(pending_delivery.received_ack_identity(
            after, original_sid, notice["delivery_id"]), frozen)

    def test_handover_send_uses_successor_session_and_acks_under_original_storage_key(self):
        import dispatch_pending_delivery as pending_delivery
        import session_notice
        original_sid, successor_sid = "sid-parent-old", "sid-parent-new"
        self.parent_row(original_sid)
        self.succession(original_sid, successor_sid)
        self.sid = original_sid
        self.ident = {**self.ident, "session_id": original_sid}
        lineage = {"kind": "attempt-parent", "attempt_id": "att-owner",
                   "harness": "claude", "session_id": original_sid}
        with mock.patch.object(peer_steward.peer_obligations, "ensure_normal_runner",
                               return_value=False), \
                mock.patch.object(peer_steward.peer_obligations,
                                  "request_dispatch_reconciliation", return_value=False):
            notice = session_notice.notify("claude", original_sid, key="checkpoint:handed-over",
                subject="experiment checkpoint", text="run=run-4; ETA total 3h",
                jobs=self.jobs_path, lineage=lineage)
        before = pending_delivery.read(self.tmp_root, original_sid, notice["delivery_id"])
        frozen = pending_delivery.received_ack_identity(before, original_sid, notice["delivery_id"])
        store = peer_steward.peer_obligations.ObligationStore(self.tmp_root)
        duty, = store.list(kinds={"run-notice"})
        store, sends = self._run_notice_duty("claude", duty, target_sid=successor_sid)
        after = pending_delivery.read(self.tmp_root, original_sid, notice["delivery_id"])
        self.assertEqual(len(sends), 1)
        transfer_ref = store.get(duty["id"])["observation"]["transfer_ref"]
        transfer = peer_steward.peer_message._read_pending(transfer_ref)
        self.assertEqual(transfer["to"]["session_id"], successor_sid)
        self.assertEqual(after["state"], "acked")
        self.assertEqual(after["delivery_id"], notice["delivery_id"])
        self.assertEqual(after["receipt_digest"], notice["receipt_digest"])
        self.assertEqual(pending_delivery.received_ack_identity(
            after, original_sid, notice["delivery_id"]), frozen)
        self.assertEqual(store.get(duty["id"])["state"], "complete")

    def _resource_prompt_file(self, body):
        with tempfile.NamedTemporaryFile(dir=self.tmp_root, delete=False) as handle:
            handle.write(body.encode())
            return Path(handle.name)

    def _assert_ambiguous_resource_prompt(self, outcome, delivery_id, state):
        code, output, _ = outcome
        self.assertEqual(code, 5, output)
        self.assertIn("prompted=unverified", output)
        self.assertIn(f"ref={delivery_id}", output)
        self.assertIn(f"reason=run-notice-publication-ambiguous existing_state={state}", output)

    @contextlib.contextmanager
    def _resource_prompts(self):
        """The real launcher runs downstream of an indexed fixture payload."""
        import select
        import resource_run_registry as registry

        self.parent_row(self.sid)
        route_file = self.tmp_root / "notice-parent.json"
        route = json.loads(route_file.read_text())
        registry_path = self.tmp_root / "resource-runs.json"
        launcher = self.tmp_root / "hearting"
        launcher.symlink_to(Path(__file__).resolve().parents[1] / "tools/install/harness.sh")
        fixture = self.tmp_root / "cli-fixture"
        fixture.mkdir()
        (fixture / "sitecustomize.py").write_text(
            "import peer_obligations\n"
            "peer_obligations.ensure_normal_runner = lambda *args, **kwargs: False\n"
            "peer_obligations.request_dispatch_reconciliation = lambda *args, **kwargs: False\n"
            "import peer_address, peer_servers\n"
            "peer_address.native_sessions = lambda *args, **kwargs: []\n"
            "peer_servers.prompt = lambda *args, **kwargs: None\n"
        )
        env = {**os.environ, "AGENT_RUNTIME": "claude", "CLAUDE_CODE_SESSION_ID": self.sid,
               "HEARTING_RESOURCE_RUN_ID": "fixture-run", "HEARTING_RESOURCE_REGISTRY": str(registry_path),
               "PYTHONPATH": os.pathsep.join((str(fixture), str(Path(__file__).resolve().parent)))}
        worker = """
import concurrent.futures
import json
import os
import subprocess
import sys

def launch(caller):
    argv, overrides = caller
    result = subprocess.run(argv, env={**os.environ, **overrides}, capture_output=True, text=True, timeout=12)
    return [result.returncode, result.stdout, result.stderr]

for line in sys.stdin:
    with concurrent.futures.ThreadPoolExecutor() as pool:
        print(json.dumps(list(pool.map(launch, json.loads(line)))), flush=True)
"""
        with subprocess.Popen([sys.executable, "-c", worker], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True, env=env) as payload:
            identity = registry.launched_identity(payload)
            self.assertIsNotNone(identity)
            jobs = str(self.jobs_path)
            run = {**identity, "pid_namespace": os.readlink("/proc/self/ns/pid"), "run_id": "fixture-run",
                   "status": "running", "resource_policy": "supervised-owner", "route": str(route_file),
                   "parent_attempt_id": "att-owner", "jobs": jobs,
                   "owner_wait": {"parent_attempt_id": "att-owner", "jobs": jobs, "harness": "claude",
                                  "session_id": "headless-fixture-owner", "route_id": route["route_id"],
                                  "route_hash": route["route_hash"], "owner_pid": os.getpid(),
                                  "owner_start": peer_steward._proc_start_ticks(os.getpid())}}
            registry_path.write_text(json.dumps({"schema_version": 1, "runs": {"fixture-run": run}}))
            registry.register_registry(registry_path)

            def publish(target, body_file, *, count=1, descendant=True, overrides=None, options=()):
                argv = [str(launcher), "run", "peer-steward", "prompt", target,
                        "--body-file", str(body_file), *options]
                args = [(argv, overrides or {})] * count
                if not descendant:
                    argv, values = args[0]
                    result = subprocess.run(argv, capture_output=True, text=True, timeout=12, env={**env, **values})
                    return [[result.returncode, result.stdout, result.stderr]]
                payload.stdin.write(json.dumps(args) + "\n")
                payload.stdin.flush()
                self.assertTrue(select.select([payload.stdout], [], [], 20)[0], "fixture CLI did not return")
                return json.loads(payload.stdout.readline())

            try:
                yield publish, registry_path, run
            finally:
                payload.stdin.close()
                try:
                    payload.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    payload.kill()
                    payload.wait()

    def _resource_prompt_handover(self, harness):
        import codex_queue_delivery
        import codex_queue_dispatch
        import dispatch_pending_delivery as pending
        import dispatch_seat_handover as handover
        import human_gate_observation
        import session_tidy

        body = "\n" + ("  Phase one: café, 진행 중\r\n\n  Phase two: measuring\n" * 43) + "\n"
        body_file = self._resource_prompt_file(body)
        self.sid = "fixture-old-" + harness
        successor = "fixture-successor-" + harness
        def liveness(kind, sid):
            return "ended" if (kind, sid) == ("claude", self.sid) else "live"
        with mock.patch.object(human_gate_observation, "_session_liveness_probe",
                               return_value=liveness), self._resource_prompts() as (publish, _, _run):
            self.assertIsNotNone(handover.record_retire_handover(
                self.sid, "claude", successor, harness, jobs=self.jobs_path,
                successor_seat=session_tidy.Seat("pane", successor)))
            address = "claude:" + self.sid
            outcomes = publish(address, body_file, count=3)
            self.assertTrue(all("via=run-notice" in stdout for _, stdout, _ in outcomes), outcomes)
            store = peer_steward.peer_obligations.ObligationStore(self.tmp_root)
            duty, = (duty for duty in store.list(kinds={"run-notice"})
                     if duty["intent"]["identity"]["storage_recipient"] == self.sid)
            delivery_id = duty["intent"]["delivery_id"]
            record = pending.read(self.tmp_root, self.sid, delivery_id)
            self.assertEqual(record["receipt"]["text"], body)
            self.assertIsNone(pending.read(self.tmp_root, successor, delivery_id))
            self.assertEqual(list(peer_steward.peer_message._pending_rows()), [])

            # The native input accepts it but the caller gets no useful acknowledgement.
            # In the Claude case the exact receive happens and its ACK write is lost.
            if harness == "codex":
                sends = []

                def accept_then_drop(_path, *, thread_id, message, allow_add, before_add, **_options):
                    self.assertEqual(thread_id, successor)
                    self.assertTrue(allow_add)
                    before_add()
                    sends.append(message)
                    raise codex_queue_delivery.QueueDeliveryError("fixture-response-lost", ambiguous=True)

                native_queue = peer_steward.peer_message.deliver_pending_codex
                with mock.patch.object(codex_queue_dispatch, "resolve_queue_socket",
                                       return_value=self.tmp_root / "fixture.sock"), \
                     mock.patch.object(codex_queue_delivery, "send_at_least_once", side_effect=accept_then_drop):
                    store, _ = self._run_notice_duty(harness, duty, target_sid=successor, native_queue_impl=native_queue)
            else:
                store, sends = self._run_notice_duty(harness, duty, target_sid=successor, fail_ack=True)
            self.assertEqual(len(sends), 1)
            self.assertIn(body, sends[0])
            self.assertIn("fixture-run", sends[0])
            self.assertEqual(pending.read(self.tmp_root, self.sid, delivery_id)["state"], "sent-ambiguous")

            # A caller can reconstruct its file after losing the reply. The new
            # inode is no evidence that it sent a different progress event.
            replay, = publish(address, self._resource_prompt_file(body))
            self._assert_ambiguous_resource_prompt(replay, delivery_id, "sent-ambiguous")
            self.assertEqual([item["id"] for item in store.list(kinds={"run-notice"})], [duty["id"]])
            accepted, = [output for code, output, _ in outcomes if code == 0]
            self.assertIn("prompted=queued", accepted)
            self.assertIn(f"ref={delivery_id}", accepted)
            for outcome in outcomes:
                if outcome[0] != 0:
                    self._assert_ambiguous_resource_prompt(outcome, delivery_id, "pending")
            if harness == "codex":
                _, again = self._run_notice_duty(harness, store.get(duty["id"]), target_sid=successor)
                self.assertEqual(again, [])
            ref = store.get(duty["id"])["observation"]["transfer_ref"]
            transfer = peer_steward.peer_message._read_pending(ref)
            self.assertEqual((transfer["to"]["harness"], transfer["to"]["session_id"]), (harness, successor))
            if harness == "codex":
                self.assertEqual(peer_steward.peer_message.receive_peer_message(
                    transfer["text"], {"harness": harness, "session_id": successor}), 0)
            _, again = self._run_notice_duty(harness, store.get(duty["id"]), target_sid=successor)
            self.assertEqual(again, [])
            self.assertEqual(pending.read(self.tmp_root, self.sid, delivery_id)["state"], "acked")
            replay, = publish(address, body_file)
            self._assert_ambiguous_resource_prompt(replay, delivery_id, "acked")

    @unittest.skipUnless(sys.platform.startswith("linux"), "detached local resource uses Linux procfs")
    def test_registered_resource_prompt_survives_same_harness_handover(self):
        self._resource_prompt_handover("claude")

    @unittest.skipUnless(sys.platform.startswith("linux"), "detached local resource uses Linux procfs")
    def test_registered_resource_prompt_survives_cross_harness_handover(self):
        self._resource_prompt_handover("codex")

    @unittest.skipUnless(sys.platform.startswith("linux"), "detached local resource uses Linux procfs")
    def test_run_notice_reports_identical_submission_after_handover_and_delivers_fresh_body(self):
        import dispatch_pending_delivery as pending
        import dispatch_seat_handover as handover
        import human_gate_observation
        import session_tidy

        successor = "fixture-new-window"
        body = "fixture phase"
        body_file = self._resource_prompt_file(body)
        ended = False

        def liveness(harness, sid):
            return "ended" if ended and (harness, sid) == ("claude", self.sid) else "live"

        with mock.patch.object(human_gate_observation, "_session_liveness_probe",
                               return_value=liveness), self._resource_prompts() as (publish, _, _run):
            self.assertIsNotNone(handover.record_retire_handover(
                self.sid, "claude", successor, "codex", jobs=self.jobs_path,
                successor_seat=session_tidy.Seat("pane", successor)))
            address = "claude:" + self.sid
            code, out, _ = publish(address, body_file)[0]
            self.assertEqual(code, 0, out)
            self.assertIn("via=run-notice", out)
            store = peer_steward.peer_obligations.ObligationStore(self.tmp_root)
            duty, = store.list(kinds={"run-notice"})
            delivery_id = duty["intent"]["delivery_id"]
            store, sends = self._run_notice_duty("claude", duty, target_sid=self.sid)
            self.assertEqual(len(sends), 1)
            self.assertEqual(pending.read(self.tmp_root, self.sid, delivery_id)["state"], "acked")
            ended = True

            # The command can be newly issued with the very same input after
            # handover. An older ACK says nothing about this invocation's intent.
            submission, = publish(address, body_file)
            self._assert_ambiguous_resource_prompt(submission, delivery_id, "acked")
            _, sends = self._run_notice_duty("codex", store.get(duty["id"]), target_sid=successor)
            self.assertEqual(sends, [])

            fresh_body = "fixture phase advanced"
            body_file = self._resource_prompt_file(fresh_body)
            code, out, _ = publish(address, body_file)[0]
            self.assertEqual(code, 0, out)
            self.assertIn("prompted=queued", out)
            newer, = (other for other in store.list(kinds={"run-notice"}) if other["id"] != duty["id"])
            newer_id = newer["intent"]["delivery_id"]
            self.assertNotEqual(newer_id, delivery_id)
            self.assertIn(newer_id, out)
            store, sends = self._run_notice_duty("codex", newer, target_sid=successor)
            self.assertEqual(len(sends), 1)
            self.assertIn(fresh_body, sends[0])
            self.assertEqual(pending.read(self.tmp_root, self.sid, newer_id)["state"], "acked")
            submission, = publish(address, body_file)
            self._assert_ambiguous_resource_prompt(submission, newer_id, "acked")
            _, sends = self._run_notice_duty("codex", store.get(newer["id"]), target_sid=successor)
            self.assertEqual(sends, [])

    @unittest.skipUnless(sys.platform.startswith("linux"), "detached local resource uses Linux procfs")
    def test_run_notice_does_not_follow_unconfirmed_or_conflicting_handover(self):
        import dispatch_pending_delivery as pending
        import dispatch_seat_handover as handover
        import human_gate_observation
        import session_tidy as tidy

        successor = "fixture-possible-holder"
        state = "unknown"
        def liveness(harness, sid):
            return state if (harness, sid) == ("claude", self.sid) else "live"

        with mock.patch.object(human_gate_observation, "_session_liveness_probe",
                               return_value=liveness), self._resource_prompts() as (publish, _, _run):
            code, out, _ = publish("claude:" + self.sid, self._resource_prompt_file("fixture phase"))[0]
            self.assertEqual(code, 0, out)
            self.assertIn("via=run-notice", out)
            store = peer_steward.peer_obligations.ObligationStore(self.tmp_root)
            duty, = store.list(kinds={"run-notice"})
            delivery_id = duty["intent"]["delivery_id"]
            _, sends = self._run_notice_duty("claude", duty, target_sid=successor)
            self.assertEqual(sends, [])

            seat = tidy.Seat("pane", successor)
            self.assertIsNotNone(handover.record_retire_handover(
                self.sid, "claude", successor, "claude", jobs=self.jobs_path, successor_seat=seat))
            _, sends = self._run_notice_duty("claude", store.get(duty["id"]), target_sid=successor)
            self.assertEqual(sends, [])  # A move with no proof that the original ended.
            state = "ended"
            for n, target in enumerate(("fork-one", "fork-two"), 1):
                tidy._append_ledger_entry(seat, {"event": "succession", "source": "tidy-clear", "harness": "claude",
                    "from": {"harness": "claude", "sid": successor}, "sid": target, "ts": n})
            for target in (successor, "fork-one", "fork-two"):
                record = pending.read(self.tmp_root, self.sid, delivery_id)
                self.assertIsNone(handover.record_recipient_binding(record, self.sid, harness="claude"))
                _, sends = self._run_notice_duty("claude", store.get(duty["id"]), target_sid=target)
                self.assertEqual(sends, [])
            self.assertEqual(pending.read(self.tmp_root, self.sid, delivery_id)["state"], "pending")

    @unittest.skipUnless(sys.platform.startswith("linux"), "detached local resource uses Linux procfs")
    def test_resource_prompt_requires_registered_payload_and_the_original_supervisor_address(self):
        import dispatch_seat_handover as handover
        import session_tidy

        successor = "fixture-new-window"
        address = "claude:" + self.sid
        other = "fixture-unrelated-window"
        with self._resource_prompts() as (publish, registry_path, run):
            self.assertIsNotNone(handover.record_retire_handover(
                self.sid, "claude", successor, "claude", jobs=self.jobs_path,
                successor_seat=session_tidy.Seat("pane", successor)))
            copied = self.tmp_root / "copied-resource-runs.json"
            copied.write_bytes(registry_path.read_bytes())
            options = [
                (address, self.sid, dict(descendant=False)),
                (address, self.sid, dict(overrides={"HEARTING_RESOURCE_RUN_ID": "old-launch-id"})),
                (address, self.sid, dict(overrides={"HEARTING_RESOURCE_REGISTRY": str(copied)})),
                ("claude:" + other, other, {}),
                (address, self.sid, dict(overrides={"CLAUDE_CODE_SESSION_ID": successor})),
                (address, self.sid, dict(options=("--ref", "fixture-ref"))),
            ]
            for i, (target, expected, values) in enumerate(options):
                with self.subTest(values=values, target=target):
                    body_file = self._resource_prompt_file(f"ordinary fixture {i}")
                    code, out, _ = publish(target, body_file, **values)[0]
                    self.assertEqual(code, 0, out)
                    ref = dict(word.split("=", 1) for word in out.split() if "=" in word)["ref"]
                    transfer = peer_steward.peer_message._read_pending(ref)
                    self.assertEqual(transfer["to"]["session_id"], expected)
                    self.assertNotIn("via=run-notice", out)
            for bad in (dict(run, starttime=str(int(run["starttime"]) - 1)),
                        dict(run, owner_wait={**run["owner_wait"], "parent_attempt_id": "att-other"}),
                        dict(run, owner_wait={**run["owner_wait"], "owner_start": "1"}),
                        dict(run, owner_wait={**run["owner_wait"], "jobs": str(self.tmp_root / "other-jobs.log")})):
                registry_path.write_text(json.dumps({"schema_version": 1, "runs": {"fixture-run": bad}}))
                code, out, _ = publish(address, self._resource_prompt_file("unverified resource row"))[0]
                self.assertEqual(code, 0, out)
                self.assertIn("via=claude-native", out)
        self.assertEqual(peer_steward.peer_obligations.ObligationStore(self.tmp_root).list(kinds={"run-notice"}), [])


class ObligationStartupTest(_TmpRootMixin, unittest.TestCase):
    def test_external_duties_keep_the_runner_lease_until_they_settle(self):
        store = peer_steward.peer_obligations.ObligationStore()
        store.root.mkdir(parents=True, exist_ok=True)
        passes = []
        real_flock = fcntl.flock
        with (store.root / peer_steward.peer_obligations.RUNNER_LOCK_NAME).open("w") as lock:
            real_flock(lock, fcntl.LOCK_EX)
            def reconcile(*args, **kwargs):
                passes.append(len(passes) + 1)
            def signature(_snapshot=None):
                return ((("watch-still-owned",),), ()) if len(passes) < 3 else ((), ())
            def flock(fd, operation):
                if fd == lock.fileno() and operation == fcntl.LOCK_UN:
                    self.assertGreaterEqual(len(passes), 3,
                        "a callback could otherwise take this lease and discard the live owner's caches")
                return real_flock(fd, operation)
            with patch_split(peer_steward, "_external_obligation_snapshot", return_value={}), \
                 mock.patch.object(peer_steward, "_external_obligation_signature", side_effect=signature), \
                 mock.patch.object(peer_steward, "_external_obligation_snapshot_unchanged", return_value=True), \
                 mock.patch.object(peer_steward, "_reconcile_external_obligations", side_effect=reconcile), \
                 mock.patch.object(peer_steward.fcntl, "flock", side_effect=flock), \
                 mock.patch.object(peer_steward.time, "sleep") as sleep:
                self.assertEqual(peer_steward.cmd_obligation_runner(
                    SimpleNamespace(state_root=self.tmp_root, lock_fd=lock.fileno())), 0)
            self.assertEqual(passes, [1, 2, 3])
            self.assertEqual(sleep.call_count, 2)

    def test_actual_runner_rotates_blocked_notice_and_delivers_later_once(self):
        import dispatch_pending_delivery as pending
        import session_notice

        with mock.patch.object(peer_steward.peer_obligations,
                               "ensure_normal_runner", return_value=False):
            blocked = _legacy_notice(
                "claude", "sid-a-storage", key="runner-blocked",
                subject="blocked notice", text="keep original recipient key", jobs=self.jobs_path)
            blocked_retry = _legacy_notice(
                "claude", "sid-a-storage", key="runner-blocked",
                subject="blocked notice", text="keep original recipient key", jobs=self.jobs_path)
            later = _legacy_notice(
                "claude", "sid-z-storage", key="runner-later",
                subject="later notice", text="deliver through fixture courier", jobs=self.jobs_path)

        self.assertEqual(blocked["delivery_id"], blocked_retry["delivery_id"])
        store = peer_steward.peer_obligations.ObligationStore(self.tmp_root)
        lock_path = store.root / peer_steward.peer_obligations.RUNNER_LOCK_NAME
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        blocked_path = pending.record_path(self.tmp_root, "sid-a-storage",
                                           blocked["delivery_id"])
        blocked_before = (blocked_path.read_bytes(), blocked_path.stat().st_mtime_ns)
        deliveries = []
        waits = []
        inventory = {"result": {"agents": [{
            "agent": "claude", "agent_session": {"value": "sid-z-live"},
            "pane_id": "pane-z-live",
        }]}}

        def courier(args, *, expected_recipient, on_prepared, producer_binding=None):
            deliveries.append({
                "body": Path(args.body_file).read_text(encoding="utf-8"),
                "recipient": expected_recipient,
                "refs": list(args.ref),
                "producer": producer_binding,
            })
            on_prepared("transfer-z-live")
            return 0

        def stop_after_four_bounded_passes(_delay):
            waits.append(_delay)
            if len(waits) == 4:
                # This lock belongs only to this fake root. Its removal makes the
                # real runner take its existing replaced-root exit path next pass.
                lock_path.unlink()

        def recipient_for_storage(_record, storage_sid, *, harness, jobs=None, read_context=None):
            return (harness, {"sid-a-storage": "sid-a-blocked",
                    "sid-z-storage": "sid-z-live"}[storage_sid])

        with lock_path.open("w", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with mock.patch.object(peer_steward, "_herdr_argv",
                                   return_value=["herdr", "agent", "list"]), \
                 mock.patch.object(peer_steward.subprocess, "run", return_value=SimpleNamespace(
                     stdout=json.dumps(inventory), returncode=0)), \
                 mock.patch("dispatch_seat_handover.record_recipient_binding",
                            side_effect=recipient_for_storage), \
                 mock.patch.object(peer_steward, "_resolve_target",
                                   return_value=("claude", "sid-z-live", "fixture")), \
                 mock.patch.object(peer_steward.peer_message, "_read_pending",
                                   return_value={"state": "queued"}) as transfer_lookup, \
                 mock.patch.object(peer_steward, "cmd_prompt", side_effect=courier), \
                 patch_split(peer_steward, "_external_obligation_snapshot",
                                   return_value={}), \
                 mock.patch.object(peer_steward, "_external_obligation_signature",
                                   return_value=()), \
                 mock.patch.object(peer_steward,
                                   "_external_obligation_snapshot_unchanged",
                                   return_value=True), \
                 mock.patch.object(peer_steward, "_reconcile_external_obligations"), \
                 mock.patch.object(peer_steward, "_publish_watch_readiness"), \
                 mock.patch.object(peer_steward, "_runner_readiness_fds", return_value=[]), \
                 mock.patch.object(peer_steward.time, "sleep",
                                   side_effect=stop_after_four_bounded_passes), \
                 peer_session_fixture.notices_in_step(peer_steward, self.tmp_root):
                self.assertEqual(peer_steward.cmd_obligation_runner(SimpleNamespace(
                    state_root=self.tmp_root, lock_fd=lock.fileno())), 0)

        self.assertEqual(len(waits), 4, "the actual runner completed four bounded passes")
        # z's waiting transfer is read once on each pass after the one that sent it (12-11: a
        # group that sends nothing is tried, not skipped for a pass), and never sent again.
        self.assertEqual(transfer_lookup.call_args_list, [mock.call(
            "transfer-z-live", roots=[self.tmp_root], state_root=self.tmp_root)] * 3)
        self.assertEqual(len(deliveries), 1, "queued fixture delivery is never sent twice")
        self.assertEqual(deliveries[0]["recipient"], ("claude", "sid-z-live"))
        self.assertIn("later notice: deliver through fixture courier", deliveries[0]["body"])
        self.assertEqual(deliveries[0]["producer"]["recipient"], {
            "harness": "claude", "session_id": "sid-z-live"})
        self.assertEqual(deliveries[0]["producer"]["records"][0]["storage_sid"],
                         "sid-z-storage")

        duties = store.list(kinds={"session-notice"})
        by_storage = {duty["intent"]["identity"]["storage_sid"]: duty for duty in duties}
        self.assertEqual(by_storage["sid-a-storage"]["state"], "pending")
        self.assertEqual(by_storage["sid-a-storage"]["observation"]["reason"],
                         "recipient-unavailable")
        self.assertEqual(by_storage["sid-z-storage"]["state"], "pending")
        self.assertEqual(by_storage["sid-z-storage"]["observation"]["transfer_ref"],
                         "transfer-z-live")
        self.assertEqual((blocked_path.read_bytes(), blocked_path.stat().st_mtime_ns),
                         blocked_before)
        stored_later = pending.read(self.tmp_root, "sid-z-storage", later["delivery_id"])
        self.assertEqual(stored_later["recipient_digest"],
                         pending.recipient_digest("sid-z-storage"))
        self.assertEqual(stored_later["receipt_digest"], later["receipt_digest"])
        self.assertFalse(pending.record_path(
            self.tmp_root, "sid-z-live", later["delivery_id"]).exists())

    def pending_message(self):
        store = peer_steward.peer_obligations.ObligationStore()
        duty = store.create("message-fixture", "message",
                            {"harness": "codex", "session_id": "sid-fixture"}, {})
        return store, duty

    def assert_runner_request(self, runner, lifecycle_root):
        runner.assert_called_once()
        args, kwargs = runner.call_args
        self.assertEqual(args, ())
        self.assertEqual(kwargs["lifecycle_root"], lifecycle_root)
        self.assertTrue(kwargs["reconciliation_required"])
        self.assertIsInstance(kwargs["_store"],
                              peer_steward.peer_obligations.ObligationStore)
        self.assertIsInstance(kwargs["_recovery_lock_fd"], int)

    def test_shared_recovery_lock_is_short_noninheritable_and_per_root(self):
        shared_peer_root = self.tmp_root / "peer-shared"
        alternate_peer_root = self.tmp_root / "peer-independent"
        shared_peer_root.mkdir()
        alternate_peer_root.mkdir()
        lifecycle_root = self.tmp_root / "lifecycle"
        lifecycle_root.mkdir()
        jobs = self.tmp_root / "jobs.log"
        jobs.touch()
        with mock.patch.dict(os.environ, {"AGENT_PEER_LEDGER_ROOT": str(shared_peer_root)}):
            store = peer_steward.peer_obligations.ObligationStore()
            pending = store.create("message-pending", "message",
                                   {"harness": "codex", "session_id": "recipient-pending"},
                                   {"attempt_ids": ["att-pending"]})
            unknown = store.create("batch-unknown", "registered-batch",
                                   {"delivery_parent_id": "recipient-unknown"},
                                   {"attempt_ids": ["att-unknown"]})
            unknown = store.update(unknown["id"], state="unknown", observer_error="fixture-unknown")
            pending_before = store.get(pending["id"])
            unknown_before = store.get(unknown["id"])
            lock_path = store.root / "ensure-obligations.lock"
            original_inode = None

            for mode in ("normal", "error"):
                with self.subTest(callback_exit=mode):
                    def ensure_runner(**_kwargs):
                        nonlocal original_inode
                        inode = lock_path.stat().st_ino
                        if original_inode is None:
                            original_inode = inode
                        self.assertEqual(inode, original_inode)
                        self.assertNotEqual(lock_path.name,
                                            peer_steward.peer_obligations.RUNNER_LOCK_NAME)
                        matching_fds = []
                        for raw_fd in os.listdir("/proc/self/fd"):
                            try:
                                if os.readlink(f"/proc/self/fd/{raw_fd}") == str(lock_path):
                                    matching_fds.append(int(raw_fd))
                            except OSError:
                                continue
                        self.assertEqual(len(matching_fds), 1)
                        self.assertFalse(os.get_inheritable(matching_fds[0]))
                        self.assertIsNone(peer_steward._acquire_ensure_obligations_lock(store))

                        alternate = peer_steward.peer_obligations.ObligationStore(alternate_peer_root)
                        alternate_fd = peer_steward._acquire_ensure_obligations_lock(alternate)
                        self.assertIsNotNone(alternate_fd)
                        fcntl.flock(alternate_fd, fcntl.LOCK_UN)
                        os.close(alternate_fd)

                        child = subprocess.run(
                            [sys.executable, "-c",
                             "import os,sys; p=sys.argv[1]; print(any(os.readlink(f'/proc/self/fd/{fd}') == p "
                             "for fd in os.listdir('/proc/self/fd') if fd.isdecimal()))",
                             str(lock_path)],
                            close_fds=False, capture_output=True, text=True, check=False,
                        )
                        self.assertEqual(child.returncode, 0, child.stderr)
                        self.assertEqual(child.stdout.strip(), "False")
                        if mode == "error":
                            raise RuntimeError("fixture-runner-launch-error")
                        return True

                    with mock.patch.object(peer_steward.peer_obligations,
                                           "ensure_normal_runner", side_effect=ensure_runner) as runner, \
                         mock.patch.object(peer_steward, "_reconcile_external_obligations") as external, \
                         mock.patch.object(peer_steward, "_reconcile_obligations") as inline:
                        self.assertEqual(peer_steward.cmd_ensure_obligations(
                            SimpleNamespace(lifecycle_root=lifecycle_root)), 0)
                    self.assert_runner_request(runner, lifecycle_root)
                    external.assert_not_called()
                    inline.assert_not_called()

                    fd = peer_steward._acquire_ensure_obligations_lock(store)
                    self.assertIsNotNone(fd, "short lock stayed held after callback exit")
                    self.assertEqual(lock_path.stat().st_ino, original_inode)
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    os.close(fd)
                    self.assertEqual(store.get(pending["id"]), pending_before)
                    self.assertEqual(store.get(unknown["id"]), unknown_before)

    def test_detached_lifecycle_initializes_only_beneath_an_existing_parent(self):
        parent = self.tmp_root / "lifecycle-parent"
        parent.mkdir()
        state_root = parent / "peer-state"
        with mock.patch.object(peer_steward.peer_obligations,
                               "peer_state_root", return_value=state_root), \
             mock.patch.object(peer_steward.peer_obligations,
                               "ensure_normal_runner") as runner:
            self.assertEqual(peer_steward.cmd_ensure_obligations(None), 0)

        self.assertEqual(state_root.stat().st_mode & 0o777, 0o700)
        self.assertTrue((state_root / "peer-steward" / "obligations"
                         / "ensure-obligations.lock").is_file())
        self.assert_runner_request(runner, None)
        store = runner.call_args.kwargs["_store"]
        self.assertEqual(store.state_root, state_root)
        self.assertFalse(store._allow_state_root_creation)

    def test_detached_lifecycle_does_not_recreate_a_missing_parent(self):
        state_root = self.tmp_root / "missing-parent" / "peer-state"
        with mock.patch.object(peer_steward.peer_obligations,
                               "peer_state_root", return_value=state_root), \
             mock.patch.object(peer_steward.peer_obligations,
                               "ensure_normal_runner") as runner:
            self.assertEqual(peer_steward.cmd_ensure_obligations(None), 0)
        runner.assert_not_called()
        self.assertFalse(state_root.parent.exists())

    def test_detached_lifecycle_rejects_root_replaced_before_recovery_lock(self):
        parent = self.tmp_root / "before-lock-parent"
        parent.mkdir()
        state_root = parent / "peer-state"
        moved_root = parent / "peer-state-held"
        original_acquire = peer_steward._acquire_ensure_obligations_lock

        def replace_before_lock(store, *, retain_directory=False):
            store.state_root.rename(moved_root)
            store.state_root.mkdir(mode=0o700)
            return original_acquire(store, retain_directory=retain_directory)

        with mock.patch.object(peer_steward.peer_obligations,
                               "peer_state_root", return_value=state_root), \
             patch_split(peer_steward, "_acquire_ensure_obligations_lock",
                               side_effect=replace_before_lock), \
             mock.patch.object(peer_steward.peer_obligations,
                               "ensure_normal_runner") as runner:
            self.assertEqual(peer_steward.cmd_ensure_obligations(None), 0)

        runner.assert_not_called()
        self.assertEqual(list(state_root.iterdir()), [])
        self.assertEqual(list(moved_root.iterdir()), [])

    def test_detached_lifecycle_rechecks_root_after_lock_before_runner_request(self):
        state_root = self.tmp_root / "after-lock-state"
        state_root.mkdir()
        moved_root = state_root.with_name("after-lock-state-held")
        original_ensure = self._original_ensure_normal_runner
        snapshots = {}

        def snapshot(path):
            return tuple((str(item.relative_to(path)), item.is_dir(),
                          None if item.is_dir() else item.read_bytes())
                         for item in sorted(path.rglob("*")))

        def replace_then_request(**kwargs):
            state_root.rename(moved_root)
            state_root.mkdir(mode=0o700)
            snapshots["held"] = snapshot(moved_root)
            snapshots["replacement"] = snapshot(state_root)
            return original_ensure(**kwargs)

        with mock.patch.object(peer_steward.peer_obligations,
                               "peer_state_root", return_value=state_root), \
             mock.patch.object(peer_steward.peer_obligations,
                               "ensure_normal_runner", side_effect=replace_then_request) as runner, \
             mock.patch.object(peer_steward.peer_obligations.subprocess,
                               "Popen") as spawn:
            self.assertEqual(peer_steward.cmd_ensure_obligations(None), 0)

        runner.assert_called_once()
        spawn.assert_not_called()
        self.assertEqual(snapshot(moved_root), snapshots["held"])
        self.assertEqual(snapshot(state_root), snapshots["replacement"])
        self.assertNotIn("runner-current.lock", {entry[0] for entry in snapshots["held"]})

    def test_detached_lifecycle_rejects_replaced_recovery_lock_inode(self):
        state_root = self.tmp_root / "lock-replacement-state"
        state_root.mkdir()
        original_ensure = self._original_ensure_normal_runner
        replaced = {}

        def replace_lock_then_request(**kwargs):
            lock_path = kwargs["_store"].root / "ensure-obligations.lock"
            held_path = lock_path.with_name("ensure-obligations.held")
            lock_path.rename(held_path)
            lock_path.touch()
            replaced["paths"] = (held_path, lock_path)
            replaced["snapshot"] = tuple((str(path.name), path.read_bytes())
                for path in sorted(kwargs["_store"].root.iterdir()) if path.is_file())
            return original_ensure(**kwargs)

        with mock.patch.object(peer_steward.peer_obligations,
                               "peer_state_root", return_value=state_root), \
             mock.patch.object(peer_steward.peer_obligations,
                               "ensure_normal_runner", side_effect=replace_lock_then_request) as runner, \
             mock.patch.object(peer_steward.peer_obligations.subprocess,
                               "Popen") as spawn:
            self.assertEqual(peer_steward.cmd_ensure_obligations(None), 0)

        runner.assert_called_once()
        spawn.assert_not_called()
        held_path, lock_path = replaced["paths"]
        self.assertEqual(tuple((str(path.name), path.read_bytes())
                         for path in sorted(lock_path.parent.iterdir()) if path.is_file()),
                         replaced["snapshot"])
        self.assertNotEqual(held_path.stat().st_ino, lock_path.stat().st_ino)

    def test_ensure_lock_is_released_when_its_process_is_killed(self):
        peer_root = self.tmp_root / "peer-killed-holder"
        peer_root.mkdir()
        marker = self.tmp_root / "ensure-entered"
        script = (
            "import importlib.util,os,sys,time\n"
            "from pathlib import Path\n"
            "spec=importlib.util.spec_from_file_location('peer_steward_test',%r)\n"
            "m=importlib.util.module_from_spec(spec); sys.modules[spec.name]=m; spec.loader.exec_module(m)\n"
            "def hold(**_kwargs):\n"
            "    Path(os.environ['ENSURE_MARKER']).write_text('entered')\n"
            "    time.sleep(30)\n"
            "m.peer_obligations.ensure_normal_runner=hold\n"
            "raise SystemExit(m.cmd_ensure_obligations(type('Args',(),{'lifecycle_root':None})()))\n"
        ) % str(_HERE / "peer-steward.py")
        env = dict(os.environ)
        env.update({"AGENT_PEER_LEDGER_ROOT": str(peer_root), "ENSURE_MARKER": str(marker)})
        holder = subprocess.Popen([sys.executable, "-c", script], env=env,
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 5
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(marker.exists(), "ensure callback did not acquire its short lock")
            store = peer_steward.peer_obligations.ObligationStore(peer_root)
            lock_path = store.root / "ensure-obligations.lock"
            inode = lock_path.stat().st_ino
            self.assertIsNone(peer_steward._acquire_ensure_obligations_lock(store))
            holder.kill()
            self.assertEqual(holder.wait(timeout=3), -signal.SIGKILL)
            fd = peer_steward._acquire_ensure_obligations_lock(store)
            self.assertIsNotNone(fd, "SIGKILL left the process lock held")
            self.assertEqual(lock_path.stat().st_ino, inode)
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        finally:
            if holder.poll() is None:
                holder.kill()
                holder.wait(timeout=3)

    def test_existing_lifecycle_callback_reconnects_through_one_runner(self):
        self.pending_message()
        with mock.patch.object(peer_steward, "_watch_reconciliation_needed", return_value=False), \
             mock.patch.object(peer_steward.dispatch_batch_obligations,
                               "has_unowned_work", return_value=False), \
             mock.patch.object(peer_steward.peer_obligations, "ensure_normal_runner", return_value=True) as runner, \
             mock.patch.object(peer_steward, "_reconcile_obligations") as inline, \
             mock.patch.object(peer_steward, "_ensure_watch_observers") as watches, \
             mock.patch.object(peer_steward.dispatch_batch_obligations,
                               "ensure_observers") as batches:
            self.assertEqual(peer_steward.main(["__ensure-obligations"]), 0)
        self.assert_runner_request(runner, None)
        inline.assert_not_called()
        watches.assert_not_called()
        batches.assert_not_called()

    def test_unavailable_runner_retains_work_without_blocking_the_callback(self):
        store, duty = self.pending_message()
        with mock.patch.object(peer_steward, "_reconcile_external_obligations"), \
             mock.patch.object(peer_steward.peer_obligations, "ensure_normal_runner", return_value=False) as runner, \
             mock.patch.object(peer_steward, "_reconcile_obligations") as inline:
            self.assertEqual(peer_steward.cmd_ensure_obligations(None), 0)
        self.assert_runner_request(runner, None)
        inline.assert_not_called()
        self.assertEqual(store.get(duty["id"])["state"], "pending")

    def test_live_peer_runner_does_not_hide_new_external_work_on_next_callback(self):
        self.pending_message()
        with mock.patch.object(peer_steward, "_watch_reconciliation_needed",
                               side_effect=[False, True]), \
             mock.patch.object(peer_steward.dispatch_batch_obligations,
                               "has_unowned_work", side_effect=[False, True]), \
             mock.patch.object(peer_steward.peer_obligations, "ensure_normal_runner", return_value=True) as runner, \
             mock.patch.object(peer_steward, "_ensure_watch_observers") as watches, \
             mock.patch.object(peer_steward.dispatch_batch_obligations,
                               "ensure_observers") as batches, \
             mock.patch.object(peer_steward, "_reconcile_obligations") as peer_work:
            self.assertEqual(peer_steward.cmd_ensure_obligations(None), 0)
            watches.assert_not_called()
            batches.assert_not_called()
            self.assertEqual(peer_steward.cmd_ensure_obligations(None), 0)
        watches.assert_not_called()
        batches.assert_not_called()
        self.assertEqual(runner.call_count, 2)
        peer_work.assert_not_called()

    def test_external_only_callback_recovers_without_an_idle_peer_runner(self):
        with mock.patch.object(peer_steward, "_watch_reconciliation_needed", return_value=True), \
             mock.patch.object(peer_steward.dispatch_batch_obligations,
                               "has_unowned_work", return_value=True), \
             mock.patch.object(peer_steward, "_ensure_watch_observers") as watches, \
             mock.patch.object(peer_steward.dispatch_batch_obligations,
                               "ensure_observers") as batches, \
             mock.patch.object(peer_steward.peer_obligations, "ensure_normal_runner") as runner:
            self.assertEqual(peer_steward.cmd_ensure_obligations(None), 0)
        watches.assert_not_called()
        batches.assert_not_called()
        self.assert_runner_request(runner, None)

    def test_managed_lifecycle_keeps_the_existing_runner_for_external_duties(self):
        lifecycle_root = self.tmp_root / "managed-release"
        signature = (("watch-fixture",),), ()
        with mock.patch.object(peer_steward.peer_obligations,
                               "managed_service_binding", return_value="/fixture/current"), \
             mock.patch.object(peer_steward, "_reconcile_external_obligations"), \
             mock.patch.object(peer_steward, "_external_obligation_signature",
                               return_value=signature), \
             mock.patch.object(peer_steward, "_runner_duties", return_value=[]), \
             mock.patch.object(peer_steward.peer_obligations,
                               "ensure_normal_runner", return_value=True) as ensure:
            self.assertEqual(peer_steward.cmd_ensure_obligations(
                SimpleNamespace(lifecycle_root=lifecycle_root)), 0)
        self.assert_runner_request(ensure, lifecycle_root)

    def test_managed_runner_bounds_external_idle_scans_and_resets_for_new_batch(self):
        import dispatch_batch_obligations as batch

        def create_batch(suffix):
            args = SimpleNamespace(
                jobs=self.jobs_path, sealed_batch_id="sealed-" + suffix,
                parent_attempt_id="att-parent", parent_session_id=None,
                attempt_id=["att-child-" + suffix], control_socket=None,
                queue_socket=None, thread_id=None, interval=1.0, timeout=2.0,
            )
            duty_id, _ = batch.create(args)
            batch.update(self.jobs_path, duty_id, state="delivery-pending",
                         reason="awaiting-recipient", outcome={"state": "done"})
            return duty_id

        first = create_batch("first")
        watch_root = peer_steward._watch_root()
        watch_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        watch_id = "watch-idle-fixture"
        watch_paths = peer_steward._watch_paths(watch_id, watch_root)
        peer_steward._write_json_atomic(watch_paths.arm, {
            "schema_version": peer_steward._WATCH_SCHEMA, "watch_id": watch_id,
            "target": "fixture-target", "agent": {"harness": "codex",
                "session_id": "sid-fixture", "pane": "w1:p1"},
            "watcher": {"pid": 123, "pid_start": "456"},
        })

        store = peer_steward.peer_obligations.ObligationStore()
        lock_path = store.root / peer_steward.peer_obligations.RUNNER_LOCK_NAME
        lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        delays = []
        second = []

        def observed_delay(delay):
            delays.append(delay)
            if len(delays) == 2:
                second.append(create_batch("resumed"))
            elif len(delays) == 3:
                batch.update(self.jobs_path, first, state="complete", reason="fixture-settled")
                batch.update(self.jobs_path, second[0], state="complete", reason="fixture-settled")
                peer_steward._write_json_atomic(watch_paths.receipt, {"watch_id": watch_id})

        try:
            with mock.patch.object(peer_steward, "_reconcile_obligations"), \
                 mock.patch.object(peer_steward, "_reconcile_external_obligations") as reconcile, \
                 mock.patch.object(batch, "_jobs_paths", return_value=[self.jobs_path.resolve()]), \
                 mock.patch.object(peer_steward.peer_obligations, "exec_service_runner"), \
                 mock.patch.object(peer_steward.time, "sleep", side_effect=observed_delay):
                self.assertEqual(peer_steward.cmd_obligation_runner(SimpleNamespace(
                    state_root=self.tmp_root, lock_fd=lock_fd,
                    service_current="/fixture/current")), 0)
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(lock_fd)
        self.assertEqual(delays, [1.0, 1.7, 1.0])
        self.assertEqual(reconcile.call_count, 4)
        self.assertEqual(len(second), 1, "a batch arriving during idle resumes the bounded scan")

    def test_fixed_root_runner_reconnects_external_families_once_per_pass(self):
        store, duty = self.pending_message()
        ticks = []

        def resume(row, current, *, read_context=None):
            ticks.append(row["id"])
            if len(ticks) == 3:
                current.update(row["id"], state="complete")

        with (store.root / peer_steward.peer_obligations.RUNNER_LOCK_NAME).open("w") as lock, \
             mock.patch.object(peer_steward, "_resume_message_obligation", side_effect=resume), \
             mock.patch.object(peer_steward, "_ensure_watch_observers") as watches, \
             mock.patch.object(peer_steward, "_watch_reconciliation_needed") as watch_probe, \
             mock.patch.object(peer_steward.dispatch_batch_obligations,
                               "ensure_observers") as batches, \
             mock.patch.object(peer_steward.dispatch_batch_obligations,
                               "has_unowned_work") as batch_probe, \
             mock.patch.object(peer_steward.time, "sleep") as sleep:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(peer_steward.cmd_obligation_runner(
                SimpleNamespace(state_root=self.tmp_root, lock_fd=lock.fileno())), 0)
        self.assertEqual(ticks, [duty["id"]] * 3)
        self.assertEqual(sleep.call_count, 2)
        for operation in (watches, watch_probe, batches):
            self.assertEqual(operation.call_count, 3)
        batch_probe.assert_not_called()

    def test_runner_closes_settlement_watcher_when_its_context_retires(self):
        store = peer_steward.peer_obligations.ObligationStore(self.tmp_root)
        lock_path = store.root / peer_steward.peer_obligations.RUNNER_LOCK_NAME
        contexts = []
        context_type = peer_steward.dispatch_batch_obligations.OwnerSettlementReadContext

        def make_context():
            context = context_type()
            if not context._ensure_dependency_watcher():
                self.skipTest("inotify is unavailable")
            contexts.append((context, context._dependency_watch_fd))
            return context

        with lock_path.open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with mock.patch.object(
                    peer_steward.dispatch_batch_obligations,
                    "OwnerSettlementReadContext", side_effect=make_context), \
                 mock.patch.object(peer_steward, "_runner_readiness_loop"), \
                 patch_split(peer_steward, "_external_obligation_snapshot",
                                   return_value={"jobs_stamps": {}}), \
                 mock.patch.object(peer_steward, "_external_obligation_signature",
                                   return_value=((), ())), \
                 mock.patch.object(peer_steward, "_external_obligation_snapshot_unchanged",
                                   return_value=True), \
                 mock.patch.object(peer_steward, "_reconcile_external_obligations"), \
                 mock.patch.object(peer_steward, "_publish_watch_readiness"):
                self.assertEqual(peer_steward.cmd_obligation_runner(SimpleNamespace(
                    state_root=self.tmp_root, lock_fd=lock.fileno())), 0)

        self.assertEqual(len(contexts), 1)
        context, watcher_fd = contexts[0]
        self.assertEqual(context._dependency_watch_fd, -1)
        self.assertTrue(context._dependency_watcher_fallback)
        with self.assertRaises(OSError):
            os.fstat(watcher_fd)

    def run_three_service_passes(self, exec_service, *, on_external=None):
        """Run a service-mode runner for three passes and record its settlement contexts.

        ``on_external(settlement_context)`` runs where the runner would settle owners."""
        store, duty = self.pending_message()
        ticks = []
        record = SimpleNamespace(created=[], closed=[], external=[], exec_kwargs=[],
                                 readiness_threads=[], exit=None)
        context_type = peer_steward.dispatch_batch_obligations.OwnerSettlementReadContext
        real_close = context_type.close

        def resume(row, current, *, read_context=None):
            ticks.append(row["id"])
            if len(ticks) == 3:
                current.update(row["id"], state="complete")

        def make_context():
            context = context_type()
            record.created.append(context)
            return context

        def close(context):
            record.closed.append(context)
            return real_close(context)

        def readiness(_state_root, _lock_fd, _incarnation, stop):
            record.readiness_threads.append(threading.current_thread())
            stop.wait()

        def exec_runner(*args, **kwargs):
            record.exec_kwargs.append(kwargs)
            return exec_service(record, kwargs)

        def reconcile_external(*_args, settlement_context=None, **_kwargs):
            record.external.append(settlement_context)
            if on_external is not None:
                on_external(settlement_context)

        with (store.root / peer_steward.peer_obligations.RUNNER_LOCK_NAME).open("w") as lock, \
             mock.patch.object(peer_steward, "_resume_message_obligation", side_effect=resume), \
             mock.patch.object(peer_steward.dispatch_batch_obligations,
                               "OwnerSettlementReadContext", side_effect=make_context), \
             mock.patch.object(context_type, "close", autospec=True, side_effect=close), \
             mock.patch.object(peer_steward, "_runner_readiness_loop", side_effect=readiness), \
             mock.patch.object(peer_steward.peer_obligations, "exec_service_runner",
                               side_effect=exec_runner), \
             patch_split(peer_steward, "_external_obligation_snapshot",
                         return_value={"jobs_stamps": {}}), \
             mock.patch.object(peer_steward, "_external_obligation_signature",
                               return_value=((), ())), \
             mock.patch.object(peer_steward, "_external_obligation_snapshot_unchanged",
                               return_value=True), \
             mock.patch.object(peer_steward, "_reconcile_external_obligations",
                               side_effect=reconcile_external), \
             mock.patch.object(peer_steward, "_publish_watch_readiness"), \
             mock.patch.object(peer_steward.time, "sleep"):
            fcntl.flock(lock, fcntl.LOCK_EX)
            record.exit = peer_steward.cmd_obligation_runner(SimpleNamespace(
                state_root=self.tmp_root, lock_fd=lock.fileno(),
                service_current="/fixture/current"))
        self.assertFalse(any(thread.is_alive() for thread in record.readiness_threads),
                         "the runner must not leave a readiness thread behind")
        return record

    def test_service_runner_keeps_one_settlement_context_across_passes_without_replacement(self):
        record = self.run_three_service_passes(lambda _record, _kwargs: False)

        self.assertEqual(record.exit, 0)
        self.assertEqual(len(record.created), 1,
                         "a service pass without replacement must keep its settlement context")
        self.assertEqual(len(record.external), 3)
        self.assertTrue(all(context is record.created[0] for context in record.external))
        self.assertEqual(len(record.exec_kwargs), 3,
                         "every service pass still asks for a replacement")
        self.assertTrue(all(callable(kwargs.get("before_exec")) for kwargs in record.exec_kwargs))
        self.assertEqual(len(record.readiness_threads), 1)
        self.assertEqual(record.closed, [record.created[0]])

    def test_service_runner_retires_context_and_readiness_only_at_replacement_exec(self):
        class ReplacedByExec(Exception):
            pass

        at_exec = {}

        def exec_service(record, kwargs):
            if len(record.exec_kwargs) == 1:
                self.assertEqual(record.closed, [],
                                 "a pass that only asks for a replacement must not retire its context")
                return False
            kwargs["before_exec"]()
            at_exec["closed"] = list(record.closed)
            at_exec["readiness_alive"] = any(thread.is_alive() for thread in record.readiness_threads)
            raise ReplacedByExec()

        with self.assertRaises(ReplacedByExec):
            self.run_three_service_passes(exec_service)

        self.assertFalse(at_exec["readiness_alive"],
                         "the readiness worker must be joined before the process image is replaced")
        self.assertEqual(len(at_exec["closed"]), 1)

    def test_service_runner_restores_context_after_failed_replacement_exec(self):
        def exec_service(record, kwargs):
            if len(record.exec_kwargs) == 2:
                kwargs["before_exec"]()
                self.assertEqual(len(record.closed), 1)
            return False

        record = self.run_three_service_passes(exec_service)

        self.assertEqual(record.exit, 0)
        self.assertEqual(len(record.created), 2)
        retired, restored = record.created
        self.assertEqual(record.external, [retired, restored, restored],
                         "the retired context must never serve a later settlement")
        self.assertEqual(record.closed, [retired, restored])
        self.assertEqual(len(record.readiness_threads), 2)

    def test_service_runner_serves_every_settled_owner_from_the_kept_context_on_later_passes(self):
        """A kept settlement context answers each finished (``complete``) owner from its cache.

        The runner settles the same owner rows on every pass. A context rebuilt each pass proves
        every one of them again from scratch; the kept one serves all of them as cache hits when
        the registry is read again in full (a replacement changed a row before them, so the
        bytes its owner cursor proved are gone), and proves none again while the registry stays
        as it was."""
        import dispatch_registry_cache
        from dispatch_terminal_commit import CompletionState
        batch = peer_steward.dispatch_batch_obligations
        owners = ["att-owner-%d" % index for index in range(5)]
        jobs = self.tmp_root / "owner-jobs.log"
        unrelated = "2026-10-18T00:00:00Z\t%s\t/repo\t/wt\tchild\tattempt_id=att-unrelated\n"
        text = unrelated % "running" + "".join(
            "2026-10-18T00:00:00Z\tdone\t/repo\t/wt\towner\t" + ",".join((
                "attempt_schema_version=2", "dispatch_depth=1", "worker_type=owner",
                "launch_started=1", "supervisor_lease=flock-v1",
                "supervisor_lease_file=/fixture/owner.lease", "log_file=/fixture/owner.log",
                "attempt_id=%s" % attempt, "workflow_completion=runtime-v1",
                "note=completed-supervisor")) + "\n" for attempt in owners)
        jobs.write_text(text, encoding="utf-8")
        evidence = self.tmp_root / "complete-evidence.json"
        evidence.write_text("sealed", encoding="utf-8")
        dispatch_registry_cache.clear_cache()
        seen = []

        def settle_owners(context):
            if len(seen) == 1:
                # The owner rows are unchanged, but the row before them is not:
                # no proved prefix is left, so the next read is a full read.
                replacement = jobs.with_name("owner-jobs.replacement")
                replacement.write_text(text.replace(unrelated % "running", unrelated % "done", 1),
                                       encoding="utf-8")
                os.replace(replacement, jobs)
            batch._resume_owner_settlements(jobs, context=context)
            seen.append((context, context.metrics()))

        with mock.patch.object(batch, "_owner_settlement_dependency_paths", return_value=(evidence,)), \
             mock.patch("dispatch_terminal_commit.owner_completion_state",
                        return_value=CompletionState("complete")), \
             split_patch("dispatch_contract.supervisor_lease_is_held", return_value=False), \
             mock.patch("dispatch_completion_join.materialize_after_terminal_close") as materialize:
            record = self.run_three_service_passes(
                lambda _record, _kwargs: False, on_external=settle_owners)

        self.assertEqual(record.exit, 0)
        self.assertEqual(len(seen), 3)
        first_context, first = seen[0]
        self.assertEqual((first["historical_checks"], first["settled_cache_hits"]), (len(owners), 0),
                         "the first pass proves each finished owner once")
        self.assertEqual(
            seen[1][1]["settled_cache_hits"], len(owners),
            "every complete owner row is a cache hit when the next pass reads the registry in full")
        self.assertEqual(seen[2][1]["settled_cache_hits"], len(owners),
                         "an unchanged registry keeps the owner cursor: nothing is looked at again")
        for later_context, metrics in seen[1:]:
            self.assertIs(later_context, first_context)
            self.assertEqual(metrics["historical_checks"], len(owners),
                             "a later pass must not prove a finished owner again")
        materialize.assert_not_called()

    def test_runner_idle_backoff_ignores_repeated_observation_writes_and_resets_on_change(self):
        store, duty = self.pending_message()
        ticks = []

        def resume(row, current, *, read_context=None):
            ticks.append(row["id"])
            if len(ticks) <= 2:
                current.update(row["id"], observer_error="same-unavailable")
            elif len(ticks) == 3:
                current.update(row["id"], observation={"reason": "recipient-returned"})
            else:
                current.update(row["id"], state="complete")

        clock = {"now": 0.0}

        def advance_sleep(delay):
            clock["now"] += delay

        with (store.root / peer_steward.peer_obligations.RUNNER_LOCK_NAME).open("w") as lock, \
             mock.patch.object(peer_steward, "_resume_message_obligation", side_effect=resume), \
             mock.patch.object(peer_steward.time, "monotonic", side_effect=lambda: clock["now"]), \
             mock.patch.object(peer_steward.time, "sleep", side_effect=advance_sleep) as sleep:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(peer_steward.cmd_obligation_runner(
                SimpleNamespace(state_root=self.tmp_root, lock_fd=lock.fileno())), 0)
        self.assertEqual(ticks, [duty["id"]] * 4)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1.0, 1.7, 1.0])

    def test_runner_ends_when_its_state_root_is_removed_with_duties_still_pending(self):
        # A test's temporary home removed under a runner left it spinning on duties
        # nobody could reach; the next pass after removal now ends it.
        store, duty = self.pending_message()
        ticks = []
        lock_path = store.root / peer_steward.peer_obligations.RUNNER_LOCK_NAME

        def resume(row, current, *, read_context=None):
            ticks.append(row["id"])
            current.update(row["id"], observer_error="recipient-unavailable")

        def remove_root(_delay):
            if not store.root.exists():
                raise AssertionError("runner kept going after its state root was removed")
            shutil.rmtree(store.root)

        with lock_path.open("w") as lock, \
             mock.patch.object(peer_steward, "_resume_message_obligation", side_effect=resume), \
             mock.patch.object(peer_steward.time, "sleep", side_effect=remove_root) as sleep:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(peer_steward.cmd_obligation_runner(
                SimpleNamespace(state_root=self.tmp_root, lock_fd=lock.fileno())), 0)
        self.assertEqual(ticks, [duty["id"]])
        self.assertEqual(sleep.call_count, 1)

    def test_runner_ends_when_its_lock_file_is_replaced(self):
        store, duty = self.pending_message()
        lock_path = store.root / peer_steward.peer_obligations.RUNNER_LOCK_NAME

        def replace_lock(_delay):
            if sleep.call_count > 1:
                raise AssertionError("runner kept going after its lock file was replaced")
            lock_path.unlink()
            lock_path.write_text("")

        with lock_path.open("w") as lock, \
             mock.patch.object(peer_steward, "_resume_message_obligation"), \
             mock.patch.object(peer_steward.time, "sleep", side_effect=replace_lock) as sleep:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(peer_steward.cmd_obligation_runner(
                SimpleNamespace(state_root=self.tmp_root, lock_fd=lock.fileno())), 0)
        self.assertEqual(sleep.call_count, 1)

    def test_work_accepted_at_unlock_is_reclaimed_before_runner_exit(self):
        store = peer_steward.peer_obligations.ObligationStore()
        store.root.mkdir(parents=True, exist_ok=True)
        accepted = []
        real_flock = fcntl.flock

        def unlock_and_accept(fd, operation):
            result = real_flock(fd, operation)
            if operation == fcntl.LOCK_UN and not accepted:
                accepted.append(store.create("message-at-exit", "message",
                    {"harness": "codex", "session_id": "sid-exit"}, {}))
            return result

        def resume(row, current, *, read_context=None):
            current.update(row["id"], state="complete")

        with (store.root / peer_steward.peer_obligations.RUNNER_LOCK_NAME).open("w") as lock, \
             mock.patch.object(peer_steward, "_resume_message_obligation",
                               side_effect=resume) as resumed:
            real_flock(lock, fcntl.LOCK_EX)
            with mock.patch.object(peer_steward.fcntl, "flock", side_effect=unlock_and_accept):
                self.assertEqual(peer_steward.cmd_obligation_runner(
                    SimpleNamespace(state_root=self.tmp_root, lock_fd=lock.fileno())), 0)
        self.assertEqual(len(accepted), 1)
        self.assertEqual(resumed.call_count, 1)
        self.assertEqual(store.get(accepted[0]["id"])["state"], "complete")

    def test_external_batch_created_at_unlock_invalidates_the_runner_snapshot(self):
        import dispatch_batch_obligations as batch

        store = peer_steward.peer_obligations.ObligationStore()
        store.root.mkdir(parents=True, exist_ok=True)
        lock_path = store.root / peer_steward.peer_obligations.RUNNER_LOCK_NAME
        lock = lock_path.open("w")
        watch_root = self.tmp_root / "stable-watch-root"
        watch_root.mkdir()
        real_flock = fcntl.flock
        created = []
        inside_create = False
        delays = []

        def unlock_and_accept(fd, operation):
            nonlocal inside_create
            result = real_flock(fd, operation)
            if operation == fcntl.LOCK_UN and not inside_create and not created:
                inside_create = True
                args = SimpleNamespace(
                    jobs=self.jobs_path, sealed_batch_id="accepted-at-unlock",
                    parent_attempt_id="att-parent", parent_session_id=None,
                    attempt_id=["att-child-unlock"], control_socket=None,
                    queue_socket=None, thread_id=None, interval=1.0, timeout=2.0,
                )
                created.append(batch.create(args)[0])
                inside_create = False
            return result

        def settle_before_next_pass(delay):
            delays.append(delay)
            batch.update(self.jobs_path, created[0], state="complete",
                         reason="fixture-settled")

        original_snapshot = peer_steward._external_obligation_snapshot
        snapshots = []

        def count_snapshot():
            value = original_snapshot()
            snapshots.append(value)
            return value

        try:
            real_flock(lock.fileno(), fcntl.LOCK_EX)
            with patch_split(peer_steward, "_watch_root", return_value=watch_root), \
                 mock.patch.object(batch, "_jobs_paths", side_effect=lambda jobs=None, strict=True: [
                    Path(jobs).resolve(strict=False) if jobs else self.jobs_path.resolve()
                 ]), \
                 patch_split(peer_steward, "_external_obligation_snapshot",
                                   side_effect=count_snapshot), \
                 mock.patch.object(peer_steward, "_reconcile_external_obligations"), \
                 mock.patch.object(peer_steward.peer_obligations,
                                   "exec_service_runner", return_value=False), \
                 mock.patch.object(peer_steward.time, "sleep", side_effect=settle_before_next_pass), \
                 mock.patch.object(peer_steward.fcntl, "flock", side_effect=unlock_and_accept):
                self.assertEqual(peer_steward.cmd_obligation_runner(SimpleNamespace(
                    state_root=self.tmp_root, lock_fd=lock.fileno(),
                    service_current="/fixture/current")), 0)
        finally:
            try:
                real_flock(lock.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            lock.close()

        self.assertEqual(len(created), 1)
        self.assertEqual(delays, [1.0])
        self.assertEqual(len(snapshots), 3,
                         "the new batch is reread after unlock and the completed row on the next pass")
        self.assertEqual(batch.read(self.jobs_path, created[0])["state"], "complete")

    def test_watch_snapshot_brackets_scan_and_reuses_stable_pair(self):
        import dispatch_batch_obligations as batch

        root = self.tmp_root / "watch-snapshot-race"
        root.mkdir()
        batch_root = batch._root(self.jobs_path)
        batch_root.mkdir(parents=True)
        with patch_split(peer_steward, "_watch_root", return_value=root), \
             mock.patch.object(batch, "_jobs_paths", return_value=[self.jobs_path.resolve()]):
            stable = peer_steward._external_obligation_snapshot()
            self.assertTrue(stable["watch_cacheable"])
            self.assertTrue(stable["batches"]["cacheable"])
            self.assertTrue(peer_steward._external_obligation_snapshot_unchanged(stable))

            original = peer_steward._watch_entries
            created = []

            def scan_then_create(scan_root):
                entries = original(scan_root)
                if not created:
                    watch_id = "watch-created-inside-scan"
                    peer_steward._write_json_atomic(
                        peer_steward._watch_paths(watch_id, root).arm,
                        {"schema_version": peer_steward._WATCH_SCHEMA,
                         "watch_id": watch_id, "target": "synthetic-target",
                         "agent": {"harness": "codex", "session_id": "synthetic-session",
                                   "pane": "w1:p1"},
                         "watcher": {"pid": 1, "pid_start": "1"}},
                    )
                    created.append(watch_id)
                return entries

            with patch_split(peer_steward, "_watch_entries", side_effect=scan_then_create):
                stale = peer_steward._external_obligation_snapshot()
                self.assertFalse(stale["watch_cacheable"])
                self.assertEqual(stale["watches"], ())
                self.assertFalse(peer_steward._external_obligation_snapshot_unchanged(stale))
                refreshed = peer_steward._external_obligation_snapshot()

        self.assertIn(created[0], [watch_id for watch_id, _arm in refreshed["watches"]])

    def test_batch_created_between_scan_and_stamp_is_reclaimed_by_runner(self):
        import dispatch_batch_obligations as batch

        store = peer_steward.peer_obligations.ObligationStore()
        store.root.mkdir(parents=True, exist_ok=True)
        lock = (store.root / peer_steward.peer_obligations.RUNNER_LOCK_NAME).open("w")
        fcntl.flock(lock, fcntl.LOCK_EX)
        watch_root = self.tmp_root / "empty-watch-root"
        watch_root.mkdir()
        batch_root = batch._root(self.jobs_path)
        batch_root.mkdir(parents=True)
        args = SimpleNamespace(
            jobs=self.jobs_path, sealed_batch_id="accepted-during-read",
            parent_attempt_id="att-parent", parent_session_id=None,
            attempt_id=["att-child-scan-race"], delivery_parent_id="att-parent",
            control_socket=None, queue_socket=None, thread_id=None,
            interval=1.0, timeout=2.0,
        )
        created = []
        watch_created = []
        producer_results = []
        snapshots = []
        launches = []
        original_watch_entries = peer_steward._watch_entries
        original_records = batch._read_only_records
        original_snapshot = peer_steward._external_obligation_snapshot

        def scan_watch_then_accept(root):
            entries = original_watch_entries(root)
            if not watch_created:
                watch_id = "watch-accepted-during-read"
                peer_steward._write_json_atomic(
                    peer_steward._watch_paths(watch_id, watch_root).arm,
                    {"schema_version": peer_steward._WATCH_SCHEMA,
                     "watch_id": watch_id, "target": "synthetic-watch-target",
                     "agent": {"harness": "codex", "session_id": "synthetic-watch-session",
                               "pane": "w1:p1"},
                     "watcher": {}},
                )
                watch_created.append(watch_id)
            return entries

        def scan_then_accept(jobs):
            records = original_records(jobs)
            if not created:
                duty_id, _record = batch.create(args)
                batch.update(jobs, duty_id, state="delivery-pending",
                             outcome={"state": "settled", "attempts": args.attempt_id})
                created.append(duty_id)
                producer_results.append(peer_steward.peer_obligations._ensure_runner(
                    store.root.parent.parent, use_remembered=True,
                    reconciliation_required=True))
            return records

        def count_snapshot():
            snapshot = original_snapshot()
            snapshots.append(snapshot)
            return snapshot

        class Launched:
            pid = 901234

        def launch(command, **kwargs):
            # The inbox prefill observes the pane census through `subprocess.run`
            # (which calls Popen); that is a read, not an obligation launch.
            if command and Path(str(command[0])).name == "herdr":
                return Launched()
            if "--resume-obligation" in command:
                launches.append(("batch", command, batch.read(self.jobs_path, created[0]), kwargs))
            else:
                launches.append(("watch", command, None, kwargs))
            return Launched()

        sleeps = []

        def settle_after_reclaim(_delay):
            sleeps.append(_delay)
            if len(sleeps) == 2:
                batch.update(self.jobs_path, created[0], state="complete",
                             reason="synthetic-owner-progress")
                peer_steward._write_json_atomic(
                    peer_steward._watch_paths(watch_created[0], watch_root).receipt,
                    {"watch_id": watch_created[0], "state": "synthetic-complete"})

        try:
            with patch_split(peer_steward, "_watch_root", return_value=watch_root), \
                 patch_split(peer_steward, "_watch_entries",
                                   side_effect=scan_watch_then_accept), \
                 mock.patch.object(batch, "_jobs_paths", return_value=[self.jobs_path.resolve()]), \
                 mock.patch.object(batch, "_read_only_records", side_effect=scan_then_accept), \
                 patch_split(peer_steward, "_external_obligation_snapshot",
                                   side_effect=count_snapshot), \
                 mock.patch.object(peer_steward.peer_obligations, "exec_service_runner",
                                   return_value=False), \
                 mock.patch.object(peer_steward, "_settle_terminal_watch_if_unobserved",
                                   return_value=False), \
                 patch_split(peer_steward, "_herdr_missing", return_value=False), \
                 mock.patch.object(peer_steward.herdr_observation,
                                   "socket_path_for_endpoint", return_value=None), \
                 mock.patch.object(batch.subprocess, "Popen", side_effect=launch), \
                 mock.patch.object(peer_steward.time, "sleep", side_effect=settle_after_reclaim):
                self.assertEqual(peer_steward.cmd_obligation_runner(SimpleNamespace(
                    state_root=self.tmp_root, lock_fd=lock.fileno(),
                    service_current="/fixture/current")), 0)
        finally:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            lock.close()

        self.assertEqual(producer_results, [False],
                         "the producer saw the held runner lock and left responsibility with it")
        self.assertEqual(len(launches), 2,
                         "the real runner must reclaim both accepted external obligations")
        self.assertFalse(snapshots[0]["watch_cacheable"])
        self.assertEqual(snapshots[0]["watches"], ())
        self.assertFalse(snapshots[0]["batches"]["cacheable"])
        self.assertEqual(snapshots[0]["batches"]["signature"], ())
        self.assertTrue(any(created[0] in [item[1] for item in snapshot["batches"]["signature"]]
                            for snapshot in snapshots[1:]))
        self.assertTrue(any(watch_created[0] in [watch_id for watch_id, _arm in snapshot["watches"]]
                            for snapshot in snapshots[1:]))
        self.assertEqual([kind for kind, _command, _record, _kwargs in launches], ["watch", "batch"])
        _kind, command, accepted, _kwargs = launches[1]
        self.assertIn("--resume-obligation", command)
        self.assertIn(created[0], command)
        self.assertEqual(accepted["state"], "delivery-pending")
        recovered = batch.read(self.jobs_path, created[0])
        self.assertEqual(recovered["state"], "complete")
        self.assertEqual(recovered["reason"], "synthetic-owner-progress")
        self.assertEqual(recovered["observer"]["pid"], Launched.pid)
        self.assertTrue(peer_steward._watch_paths(watch_created[0], watch_root).receipt.is_file())

    def test_scan_then_stamp_legacy_order_is_caught_at_real_runner_boundary(self):
        import dispatch_batch_obligations as batch

        def legacy_batch_snapshot(jobs=None):
            signature, paths_by_jobs, roots_by_jobs, root_stamps = [], {}, {}, {}
            cacheable = True
            for jobs_path in batch._jobs_paths(jobs, strict=False):
                key = str(jobs_path.resolve(strict=False))
                root = jobs_path.resolve(strict=False).parent / "supervisor-state" / "obligations"
                roots_by_jobs[key] = root
                try:
                    records = batch._read_only_records(jobs_path)
                except (OSError, batch.BatchObligationError):
                    signature.append((str(jobs_path), "unavailable"))
                    paths_by_jobs[key] = None
                    root_stamps[key] = batch._directory_stamp(root)
                    cacheable = False
                    continue
                root_stamps[key] = batch._directory_stamp(root)
                pending_paths = []
                for path, record, error in records:
                    if error is not None:
                        signature.append((str(jobs_path), path.name, "unreadable"))
                        pending_paths.append(path)
                    elif record and record.get("state") in batch._PENDING:
                        pending_paths.append(path)
                        observer = record.get("observer") or {}
                        signature.append((
                            str(jobs_path), record.get("id", path.stem), record.get("state"),
                            record.get("delivery"), observer.get("pid"), observer.get("pid_start"),
                        ))
                paths_by_jobs[key] = tuple(pending_paths)
            return {"signature": tuple(sorted(signature)), "paths_by_jobs": paths_by_jobs,
                    "roots_by_jobs": roots_by_jobs, "root_stamps": root_stamps,
                    "cacheable": cacheable}

        def legacy_external_snapshot():
            try:
                root = peer_steward._watch_root()
                watches = tuple(peer_steward._watch_entries(root))
                stamp = batch._directory_stamp(root)
                cacheable = True
            except Exception:
                root, watches, stamp, cacheable = None, None, None, False
            try:
                batches = batch.pending_observer_snapshot()
            except Exception:
                batches = {"signature": (("batch-state-unavailable",),),
                           "paths_by_jobs": {}}
            return {"watch_root": root, "watches": watches, "watch_stamp": stamp,
                    "watch_cacheable": cacheable, "batches": batches}

        result = unittest.TestResult()
        regression = ObligationStartupTest(
            "test_batch_created_between_scan_and_stamp_is_reclaimed_by_runner")
        with mock.patch.object(batch, "pending_observer_snapshot",
                               side_effect=legacy_batch_snapshot), \
             patch_split(peer_steward, "_external_obligation_snapshot",
                               side_effect=legacy_external_snapshot):
            regression.run(result)

        # The focused boundary regression must fail with the old scan→stamp
        # order; the current-source test in this class passes and proves both
        # obligations were reclaimed by the coordinator.
        self.assertEqual(result.errors, [])
        self.assertEqual(len(result.failures), 1)
        self.assertRegex(result.failures[0][1], "0 != 2|True is not false")


class SidlessObligationProcessBindingTest(_TmpRootMixin, unittest.TestCase):
    def _row_and_duty(self, *, process_proof=True, submitted=False):
        sender = {"harness": "claude", "session_id": "sid-sender", "name": "sender"}
        recipient = {"harness": "codex", "session_id": None, "name": "fresh",
                     "pane_id": "w1:pX"}
        proof = {"schema": "peer-first-input-process-v1", "harness": "codex",
                 "pane_id": "w1:pX", "pid": 4242, "start": "123",
                 "pid_namespace": "pid:[77]"}
        _text, ref = peer_steward.peer_message.prepare_peer_message(
            "[steer] bounded first input", sender, recipient, defer=True,
            **({"first_input_process": proof} if process_proof else {}))
        if submitted:
            claim = peer_steward.peer_message.claim_pending_first_input(
                ref, {"harness": "codex", "pane_id": "w1:pX"}, proof)
            self.assertIsNotNone(claim)
            self.assertTrue(peer_steward.peer_message.mark_pending_prompt_queued(
                ref, claim["rpc_claim"], receipt="native-first-input-submitted"))
        store = peer_steward.peer_obligations.ObligationStore()
        duty = store.create("message-" + ref, "message",
            {"server": "default", "pane": "w1:pX", "harness": "codex", "session_id": ""},
            {"ref": ref, "target": "fresh", "to": recipient, "from": sender})
        return proof, ref, store, duty

    @contextlib.contextmanager
    def _no_window(self):
        """A sid-less window row has no Hearting record to deliver through: no window
        is read, nothing is bound, queued or typed."""
        with mock.patch.object(peer_steward, "_retire_target",
                               side_effect=AssertionError("no window is read")), \
             mock.patch.object(peer_steward, "_retire_pane_info",
                               side_effect=AssertionError("no window is read")), \
             mock.patch.object(peer_steward, "_herdr_prompt",
                               side_effect=AssertionError("no window input")), \
             mock.patch.object(peer_steward.peer_message, "bind_pending_recipient") as bind, \
             mock.patch.object(peer_steward.peer_message, "bind_unresolved_pending_recipient") as bind_name, \
             mock.patch.object(peer_steward.peer_message, "deliver_pending_codex") as queue:
            yield
        bind.assert_not_called()
        bind_name.assert_not_called()
        queue.assert_not_called()

    def test_replaced_foreground_cannot_bind_or_queue_and_records_typed_reason(self):
        _proof, ref, store, duty = self._row_and_duty()
        with self._no_window(), \
             mock.patch.object(peer_steward, "_ensure_sender_delay_notice") as notice:
            peer_steward._resume_message_obligation(duty, store)
        result = store.get(duty["id"])
        self.assertEqual((result["state"], result["observation"]["reason"]),
                         ("unknown", "target-session-unresolved"))
        self.assertEqual(peer_steward.peer_message._read_pending(ref)["state"], "pending")
        notice.assert_not_called()

    def test_existing_sender_notices_read_the_active_list_once_per_pass(self):
        import fcntl
        obligations = peer_steward.peer_obligations
        store = obligations.ObligationStore()
        _proof, _ref, _store, duty = self._row_and_duty()
        ref = duty["intent"]["ref"]
        row = peer_steward.peer_message._read_pending(ref)
        peer_steward.peer_message._save_pending(dict(
            row, created=time.time() - peer_steward._FLUSH_STUCK_HOURS * 3600 - 1))
        # The runner holds its own lock, as it does when it asks for itself.
        store.ensure_directory()
        lock = os.open(store.root / obligations.RUNNER_LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, lock)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

        def real_runner_check(root=None, *, _store=None, **_ignored):
            return obligations._ensure_runner(root, use_remembered=True, store=_store)

        discover = obligations.ObligationStore._discover
        with self._no_window(), \
             mock.patch.object(obligations, "ensure_normal_runner", side_effect=real_runner_check), \
             mock.patch.object(obligations.ObligationStore, "_discover",
                               autospec=True, side_effect=discover) as reads:
            # The first pass creates the sender notice (a write, read fresh).
            peer_steward._resume_message_obligation(store.get(duty["id"]), store)
            self.assertIsNotNone(store.get("delay-" + ref))
            reads.reset_mock()
            store.begin_read_pass()
            try:
                for _ in range(3):  # three existing notices' checks of one pass
                    peer_steward._resume_message_obligation(store.get(duty["id"]), store)
                # One read serves every existing notice's runner check of the pass.
                self.assertEqual(reads.call_count, 1)
                # A write inside the pass drops the shared read: the next check re-reads.
                store.create("pass-write", "retire", {}, {"target": "pane"})
                peer_steward._resume_message_obligation(store.get(duty["id"]), store)
                self.assertEqual(reads.call_count, 2)
            finally:
                store.end_read_pass()
            reads.reset_mock()
            for _ in range(3):  # outside a pass each check reads for itself, as before
                peer_steward._resume_message_obligation(store.get(duty["id"]), store)
            self.assertEqual(reads.call_count, 6)

    def test_replaced_foreground_uses_only_the_existing_bounded_sender_notice(self):
        _proof, _ref, store, duty = self._row_and_duty()
        pending_ref = duty["intent"]["ref"]
        row = peer_steward.peer_message._read_pending(pending_ref)
        peer_steward.peer_message._save_pending(
            dict(row, created=time.time() - peer_steward._FLUSH_STUCK_HOURS * 3600 - 1))
        with self._no_window(), \
             mock.patch.object(peer_steward, "_ensure_sender_delay_notice") as notice:
            peer_steward._resume_message_obligation(duty, store)
        notice.assert_called_once()
        self.assertEqual(store.get(duty["id"])["observation"]["reason"],
                         "target-session-unresolved")

    def test_submitted_first_input_is_never_queued_again_after_sid_appears(self):
        _proof, ref, store, duty = self._row_and_duty(submitted=True)
        with self._no_window():
            peer_steward._resume_message_obligation(duty, store)
            peer_steward._resume_message_obligation(store.get(duty["id"]), store)
        result = store.get(duty["id"])
        self.assertEqual(result["state"], "unknown")
        self.assertEqual(result["observation"]["reason"], "target-session-unresolved")
        self.assertEqual(peer_steward.peer_message._read_pending(ref)["state"], "queued")


class MessageTerminalObligationTest(_TmpRootMixin, unittest.TestCase):
    def _normal_delay_notice(self):
        pm = peer_steward.peer_message
        sender = {"harness": "claude", "session_id": "delay-sender", "name": None}
        recipient = {"harness": "codex", "session_id": "delay-recipient", "name": None}
        _text, original_ref = pm.prepare_peer_message(
            "original pending message", sender, recipient, defer=True)
        peer_steward._ensure_sender_delay_notice(pm._read_pending(original_ref))
        store = peer_steward.peer_obligations.ObligationStore()
        delay = store.get("delay-" + original_ref)
        notice_ref = delay["observation"]["transfer_ref"]
        return store, delay, pm._read_pending(notice_ref), sender, original_ref

    def _ordinary_message_duty(self, sid, harness="codex"):
        peer = peer_steward.peer_message
        sender = {"harness": "claude", "session_id": "exact-sender", "name": "sender"}
        recipient = {"harness": harness, "session_id": sid, "name": "worker"}
        _text, ref = peer.prepare_peer_message("[request] sealed work", sender, recipient, defer=True)
        row = peer._read_pending(ref)
        store = peer_steward.peer_obligations.ObligationStore()
        duty = peer_steward._schedule_message_obligation(row, sid)
        return store, duty, row, recipient

    def test_confirmed_native_end_cancels_delivery_duty_and_notifies_sender_once(self):
        import peer_steward_native
        import dispatch_seat_handover
        from fleet.collectors import steward
        store,duty,row,recipient=self._ordinary_message_duty("ended-recipient")
        with mock.patch.object(peer_steward,"_current_shell_binding",return_value=(None,"attachment-missing")), \
             mock.patch.object(peer_steward,"native_lifetime",return_value="ended"), \
             mock.patch.object(peer_steward_native,"native_lifetime",return_value="ended"), \
             mock.patch.object(steward,"session_liveness",return_value="ended"), \
             mock.patch.object(dispatch_seat_handover,"lineage_graph",return_value={}), \
             mock.patch.object(dispatch_seat_handover,"_chain_end",return_value=("ended-recipient","self")), \
             mock.patch.object(peer_steward,"_ensure_sender_delay_notice") as sender_notice:
            peer_steward._resume_message_obligation(duty,store)
        # Transfer receipt state remains independent of the cancelled delivery duty.
        self.assertEqual(peer_steward.peer_message._read_pending(row["ref"])["state"],"pending")
        settled=store.get(duty["id"])
        self.assertEqual((settled["state"],settled["delivery"],
                          settled["observation"]["reason"]),
                         ("cancelled","failed","recipient-session-ended"))
        sender_notice.assert_called_once()

    def test_resumed_claude_hook_keeps_the_senders_already_received_delay_notice(self):
        from fleet.collectors import steward

        store, duty, row, recipient = self._ordinary_message_duty("resumed-recipient", "claude")
        with mock.patch.object(peer_steward, "_current_shell_binding",
                               return_value=(None, "attachment-missing")), \
             mock.patch("peer_steward_native.native_lifetime", return_value="ended"), \
             mock.patch.object(steward, "session_liveness", return_value="ended"), \
             mock.patch("dispatch_seat_handover._chain_end", return_value=("resumed-recipient", "self")), \
             mock.patch.object(peer_steward.peer_obligations, "ensure_normal_runner"):
            peer_steward._resume_message_obligation(duty, store)
        self.assertEqual(store.get(duty["id"])["state"], "cancelled")
        delay_id = "delay-" + row["ref"]
        peer = peer_steward.peer_message
        notice = peer._read_pending(store.get(delay_id)["observation"]["transfer_ref"])
        sender = row["from"]
        self.assertEqual(peer.receive_peer_message(notice["text"], sender), 0)
        acknowledged_notice = store.get(delay_id)
        self.assertEqual(acknowledged_notice["delivery"], "acknowledged")

        peer.emit_peer_context(recipient, "UserPromptSubmit", stream=io.StringIO(), native_delivery=True)
        self.assertEqual(peer._read_pending(row["ref"])["state"], "received")
        self.assertEqual(store.get(duty["id"])["state"], "complete")
        self.assertEqual(store.get(delay_id), acknowledged_notice)
        stream = io.StringIO()
        peer.emit_peer_context(sender, "UserPromptSubmit", stream=stream, native_delivery=True)
        self.assertEqual(stream.getvalue(), "")

    def test_a_queued_message_whose_recipient_ended_still_tells_the_sender_once(self):
        # Handed to native I/O is not received: the one-hour warning stays quiet for such a row,
        # the notice that its delivery was cancelled does not.
        import peer_steward_native
        import dispatch_seat_handover
        from fleet.collectors import steward
        pm = peer_steward.peer_message
        for harness, receipt in (("claude", "claude-pty-prompt-submitted"),
                                 ("codex", "native-queue-accepted")):
            with self.subTest(harness=harness):
                sender = {"harness": "claude", "session_id": "sender-" + harness, "name": "sender"}
                recipient = {"harness": harness, "session_id": "ended-" + harness, "name": "worker"}
                _text, ref = pm.prepare_peer_message("please do X", sender, recipient, defer=True)
                with pm.pending_lock(ref):
                    pm._save_pending(dict(pm._read_pending(ref), state="queued", receipt=receipt,
                                          created=time.time() - 7200))
                row = pm._read_pending(ref)
                self.assertIn("handed_over_at", row)
                store = peer_steward.peer_obligations.ObligationStore()
                duty = peer_steward._schedule_message_obligation(row, recipient["session_id"])

                def boundary():
                    out = io.StringIO()
                    pm.emit_peer_context(sender, "PostToolUse", stream=out, native_delivery=True)
                    return out.getvalue()

                self.assertIsNone(peer_steward._ensure_sender_delay_notice_if_due(row))
                self.assertEqual(boundary(), "")
                with mock.patch.object(peer_steward, "_current_shell_binding",
                                       return_value=(None, "attachment-missing")), \
                     mock.patch.object(peer_steward, "native_lifetime", return_value="ended"), \
                     mock.patch.object(peer_steward_native, "native_lifetime", return_value="ended"), \
                     mock.patch.object(steward, "session_liveness", return_value="ended"), \
                     mock.patch.object(dispatch_seat_handover, "lineage_graph", return_value={}), \
                     mock.patch.object(dispatch_seat_handover, "_chain_end",
                                       return_value=(recipient["session_id"], "self")):
                    peer_steward._resume_message_obligation(duty, store)
                self.assertEqual(store.get(duty["id"])["observation"]["reason"], "recipient-session-ended")
                # The runner's next pass finds the original cancelled; this notice is still owed.
                with mock.patch.object(peer_steward, "_current_shell_binding",
                                       return_value=(None, "attachment-missing")), \
                     mock.patch.object(peer_steward_native, "native_lifetime", return_value="unknown"):
                    peer_steward._reconcile_obligations(store, store.list(), retry_state={})
                notice = "Your peer message ref %s is still pending delivery" % ref
                self.assertEqual(boundary().count(notice), 1)
                self.assertEqual(boundary(), "")
                self.assertIsNotNone(store.get("delay-" + ref))
                self.assertEqual(pm._read_pending(ref)["state"], "queued")

    def test_unknown_native_recipient_lifetime_keeps_pending_message(self):
        store,duty,row,_recipient=self._ordinary_message_duty("unknown-recipient")
        with mock.patch.object(peer_steward,"_current_shell_binding",return_value=(None,"attachment-missing")), \
             mock.patch.object(peer_steward,"native_lifetime",return_value="unknown"), \
             mock.patch.object(peer_steward,"_ensure_sender_delay_notice") as sender_notice:
            peer_steward._resume_message_obligation(duty,store)
        self.assertEqual(peer_steward.peer_message._read_pending(row["ref"])["state"],"pending")
        self.assertNotEqual(store.get(duty["id"])["state"],"cancelled")
        sender_notice.assert_not_called()

    def test_received_delay_notice_closes_its_logical_duty_and_courier(self):
        store, delay, notice, recipient, original_ref = self._normal_delay_notice()
        pm = peer_steward.peer_message
        self.assertNotEqual(delay["intent"]["body_digest"], notice["body_sha256"])
        self.assertEqual(pm.receive_peer_message(notice["text"], recipient), 0)
        settled = store.get(delay["id"])
        self.assertEqual((settled["state"], settled["result"], settled["delivery"]),
                         ("complete", "received", "acknowledged"))
        self.assertEqual(store.get("message-" + notice["ref"])["state"], "complete")
        self.assertEqual(pm._read_pending(original_ref)["state"], "pending")
        revision = settled["revision"]
        received_text = pm._read_transfer_record(notice["ref"])
        self.assertIsNotNone(received_text)
        self.assertEqual(pm.receive_peer_message(notice["text"], recipient), 0)
        self.assertEqual(store.get(delay["id"])["revision"], revision)
        with mock.patch.object(peer_steward, "_resume_message_obligation") as resume:
            peer_steward._reconcile_obligations(store)
        resume.assert_not_called()

    def test_another_courier_ack_does_not_settle_mismatched_delay_duty(self):
        pm = peer_steward.peer_message
        store = peer_steward.peer_obligations.ObligationStore()
        original_ref = "e" * 32
        sender = {"harness": "codex", "session_id": "notice-sender"}
        recipient = {"harness": "claude", "session_id": "notice-recipient"}
        body = "notice with incomplete old intent"
        duty = store.create("delay-" + original_ref, "message", {"server": "default"},
            {"delay_notice_for": original_ref, "body": body, "body_digest": "0" * 64,
             "from": sender, "to": recipient, "target": recipient["session_id"]})
        text, ref = pm.prepare_peer_message(body, sender, recipient, defer=True,
            refs=["delay-notice:" + original_ref, original_ref])
        store.update(duty["id"], observation={"transfer_ref": ref})
        peer_steward._schedule_message_obligation(pm._read_pending(ref), recipient["session_id"],
                                                 delay_notice_for=original_ref)
        self.assertEqual(pm.receive_peer_message(text, recipient), 0)
        self.assertEqual(store.get("message-" + ref)["state"], "complete")
        peer_steward._resume_message_obligation(store.get(duty["id"]), store)
        current = store.get(duty["id"])
        self.assertEqual((current["state"], current["observation"]["reason"]),
                         ("unknown", "received-binding-unverified"))

    def test_delay_cancellation_validates_source_body_and_keeps_late_ack(self):
        store, delay, notice, recipient, _original_ref = self._normal_delay_notice()
        pm = peer_steward.peer_message
        identity = delay["intent"]["identity"]
        evidence = {"kind": "recipient-session-absent", "server": "default",
                    "harness": recipient["harness"], "session_id": recipient["session_id"],
                    "census_complete": True, "session_absent": True,
                    "census_endpoint": "default",
                    "recipient_binding": pm.pending_delivery_binding(notice, include_acked=True)}
        rejected = store.cancel_message_delivery(delay["id"],
            expected_revision=delay["revision"], ref=notice["ref"],
            body_digest=notice["body_sha256"], identity=identity,
            message=dict(notice, source_sha256="0" * 64), evidence=evidence)
        self.assertEqual(rejected["state"], "pending")
        self.assertEqual(pm.cancel_message_obligation(notice["ref"], duty_id=delay["id"],
            expected_revision=delay["revision"], identity=identity,
            message=notice, evidence=evidence), "cancelled")
        self.assertIsNone(store.get(delay["id"])["result"])
        self.assertEqual(pm.receive_peer_message(notice["text"], recipient), 0)
        current = store.get(delay["id"])
        self.assertEqual((current["state"], current["result"], current["delivery"]),
                         ("cancelled", None, "acknowledged"))

    def test_historical_exact_pending_receipt_closes_and_is_excluded_next_pass(self):
        sender = {"harness": "claude", "session_id": "legacy-sender", "name": "sender"}
        recipient = {"harness": "codex", "session_id": "legacy-receiver", "name": "worker"}
        text, ref = peer_steward.peer_message.prepare_peer_message(
            "[steer] historical exact receipt", sender, recipient, defer=True)
        self.assertEqual(peer_steward.peer_message.receive_peer_message(text, recipient), 0)

        # Match the real version-1 layout written before transfer refs and the
        # derived exact_receiver_receipt field existed.
        transfer_path = peer_steward.peer_message._transfer_path(ref)
        transfer = json.loads(transfer_path.read_text(encoding="utf-8"))
        transfer.pop("refs", None)
        transfer_path.write_text(json.dumps(transfer), encoding="utf-8")
        row = peer_steward.peer_message._read_pending(ref)
        row.pop("exact_receiver_receipt", None)
        peer_steward.peer_message._save_pending(row)

        store = peer_steward.peer_obligations.ObligationStore()
        duty = store.create("message-" + ref, "message",
            {"server": "default", "pane": "", **recipient},
            {"ref": ref, "body_digest": row["body_sha256"], "from": sender,
             "to": row["to"], "refs": row["refs"]})
        peer_steward._resume_message_obligation(duty, store)
        settled = store.get(duty["id"])
        self.assertEqual((settled["state"], settled["result"], settled["delivery"]),
                         ("complete", "received", "acknowledged"))
        self.assertEqual(settled["observation"]["receiver_receipt"]["ref"], ref)

        with mock.patch.object(peer_steward, "_resume_message_obligation",
                               wraps=peer_steward._resume_message_obligation) as resume:
            peer_steward._reconcile_obligations(store)
        resume.assert_not_called()

    def test_codex_and_opencode_native_callbacks_ack_old_transfer_refs(self):
        import codex_queue_delivery as queue
        import codex_queue_dispatch as queue_dispatch

        for harness in ("codex", "opencode"):
            with self.subTest(harness=harness):
                sender = {"harness": "claude", "session_id": "native-old-sender",
                          "name": "sender"}
                recipient = {"harness": harness, "session_id": "native-old-" + harness,
                             "name": "worker"}
                _text, ref = peer_steward.peer_message.prepare_peer_message(
                    "[steer] late native ACK on old transfer", sender, recipient, defer=True)
                transfer_path = peer_steward.peer_message._transfer_path(ref)
                transfer = json.loads(transfer_path.read_text(encoding="utf-8"))
                transfer.pop("refs", None)
                transfer_path.write_text(json.dumps(transfer), encoding="utf-8")
                row = peer_steward.peer_message._read_pending(ref)
                store = peer_steward.peer_obligations.ObligationStore()
                duty = store.create("message-" + ref, "message",
                    {"server": "default", "pane": "", **recipient},
                    {"ref": ref, "body_digest": row["body_sha256"], "from": sender,
                     "to": row["to"], "refs": row["refs"]})

                if harness == "codex":
                    with mock.patch.object(queue_dispatch, "resolve_queue_socket",
                                           return_value="fixture-socket"), \
                         mock.patch.object(queue, "send_at_least_once",
                                           return_value={"status": "consumed"}):
                        result = peer_steward.peer_message.deliver_pending_codex(ref)
                    self.assertEqual(result["status"], "received")
                    expected_id = "delivery-peer-" + ref
                else:
                    args = peer_steward.peer_message.argparse.Namespace(
                        to_harness=harness, to_session_id=recipient["session_id"],
                        claim=None, queued=ref, resuming=None, received=None,
                        message_id="native-message-" + harness)
                    self.assertEqual(peer_steward.peer_message.cmd_pending(args), 0)
                    wrong_id = peer_steward.peer_message.argparse.Namespace(
                        to_harness=harness, to_session_id=recipient["session_id"],
                        claim=None, queued=None, resuming=None, received=ref,
                        message_id="foreign-native-message")
                    self.assertEqual(peer_steward.peer_message.cmd_pending(wrong_id), 1)
                    wrong_recipient = peer_steward.peer_message.argparse.Namespace(
                        to_harness=harness, to_session_id="foreign-native-recipient",
                        claim=None, queued=None, resuming=None, received=ref,
                        message_id=args.message_id)
                    self.assertEqual(peer_steward.peer_message.cmd_pending(wrong_recipient), 1)
                    received = peer_steward.peer_message.argparse.Namespace(
                        to_harness=harness, to_session_id=recipient["session_id"],
                        claim=None, queued=None, resuming=None, received=ref,
                        message_id=args.message_id)
                    self.assertEqual(peer_steward.peer_message.cmd_pending(received), 0)
                    expected_id = args.message_id

                pending = peer_steward.peer_message._read_pending(ref)
                self.assertEqual((pending["state"], pending["receipt"],
                                  pending["actual_message_id"]),
                                 ("received", "exact-native-history", expected_id))
                self.assertEqual(pending["exact_receiver_receipt"]["actual_message_id"],
                                 expected_id)
                settled = store.get(duty["id"])
                self.assertEqual((settled["state"], settled["result"], settled["delivery"]),
                                 ("complete", "received", "acknowledged"))

    def test_exact_received_ledger_recovers_missing_pending_row(self):
        sender = {"harness": "claude", "session_id": "sender-session", "name": "sender"}
        recipient = {"harness": "codex", "session_id": "recipient-session", "name": "worker"}
        text, ref = peer_steward.peer_message.prepare_peer_message(
            "[steer] recovered exact receipt", sender, recipient, defer=True)
        pending = peer_steward.peer_message._read_pending(ref)
        self.assertEqual(peer_steward.peer_message.receive_peer_message(text, recipient), 0)
        peer_steward.peer_message._pending_path(ref).unlink()

        store = peer_steward.peer_obligations.ObligationStore()
        duty = store.create("message-" + ref, "message",
            {"server": "default", "pane": "", "harness": "codex",
             "session_id": "recipient-session"},
            {"ref": ref, "body_digest": pending["body_sha256"],
             "from": sender, "to": pending["to"], "refs": pending["refs"]})
        store.update(duty["id"], state="unknown",
                     observation={"ref": ref, "reason": "pending-row-missing"})

        peer_steward._resume_message_obligation(store.get(duty["id"]), store)
        recovered = store.get(duty["id"])
        self.assertEqual((recovered["state"], recovered["result"], recovered["delivery"]),
                         ("complete", "received", "acknowledged"))
        self.assertEqual(recovered["observation"]["receiver_receipt"]["ref"], ref)
        notice = peer_steward.peer_message._peer_notice_record(ref, recipient)
        receipt = recovered["observation"]["receiver_receipt"]
        self.assertEqual(receipt["notice_body_sha256"], notice["body_sha256"])
        self.assertEqual(receipt["recipient_binding"], notice["receiver_binding"])

    def test_missing_pending_recovery_rejects_generic_and_incomplete_or_foreign_evidence(self):
        sender = {"harness": "claude", "session_id": "sender-session", "name": "sender"}
        recipient = {"harness": "codex", "session_id": "recipient-session", "name": "worker"}
        text, ref = peer_steward.peer_message.prepare_peer_message(
            "[steer] receipt evidence negatives", sender, recipient, defer=True)
        pending = peer_steward.peer_message._read_pending(ref)
        store = peer_steward.peer_obligations.ObligationStore()
        identity = {"server": "default", "pane": "", "harness": "codex",
                    "session_id": "recipient-session"}
        self.assertEqual(peer_steward.peer_message.receive_peer_message(text, recipient), 0)
        peer_steward.peer_message._pending_path(ref).unlink()
        valid = peer_steward.peer_message._peer_notice_record(ref, recipient)
        self.assertIsNotNone(valid)
        duty = store.create("message-" + ref, "message", identity,
            {"ref": ref, "body_digest": pending["body_sha256"], "from": sender,
             "to": pending["to"], "refs": pending["refs"]})
        variants = {
            "wrong-receipt-type": {**valid, "delivery": {**valid["delivery"],
                                                               "receipt": "exact-native-history"}},
            "wrong-provenance-type": {**valid, "receipt_provenance": "caller-supplied"},
            "wrong-transfer-body-digest": {**valid,
                "received_transfer_body_sha256": "0" * 64},
            "foreign-sender": {**valid, "from": {**valid["from"],
                                                     "session_id": "foreign-sender"}},
            "foreign-recipient": {**valid, "to": {**valid["to"],
                                                       "session_id": "foreign-recipient"}},
            "foreign-ref": {**valid, "transfer_ref": "f" * 32},
            "foreign-generation": {**valid, "receiver_binding": {
                **valid["receiver_binding"], "recipient": {
                    "harness": "codex", "session_id": "foreign-recipient"}}},
            "legacy-incomplete": {key: value for key, value in valid.items()
                                   if key not in {"receipt_provenance",
                                                  "received_transfer_body_sha256",
                                                  "receiver_binding"}},
        }
        for name, malformed in variants.items():
            with self.subTest(evidence=name), mock.patch.object(
                    peer_steward.peer_message, "_peer_notice_record", return_value=malformed):
                peer_steward._resume_message_obligation(store.get(duty["id"]), store)
                latest = store.get(duty["id"])
                self.assertEqual(latest["state"], "unknown")
                self.assertEqual(latest["observation"]["reason"], "pending-row-missing")

        other_text, other_ref = peer_steward.peer_message.prepare_peer_message(
            "[steer] generic notice is not receipt", sender, recipient, defer=True)
        other_pending = peer_steward.peer_message._read_pending(other_ref)
        other = store.create("message-" + other_ref, "message", identity,
            {"ref": other_ref, "body_digest": other_pending["body_sha256"],
             "from": sender, "to": other_pending["to"], "refs": other_pending["refs"]})
        peer_steward.peer_message._pending_path(other_ref).unlink()
        self.assertEqual(peer_steward.peer_message.cmd_record(
            peer_steward.peer_message.argparse.Namespace(
                from_harness=sender["harness"], from_session_id=sender["session_id"],
                from_name=sender["name"], from_project="", to_harness=recipient["harness"],
                to_session_id=recipient["session_id"], to_name=None, kind="notice",
                surface="herdr", status="received", receipt="exact-peer-ref",
                ref=[other_ref], transfer_ref=other_ref, body_file=None,
                body_stdin=False, body_text="caller says received")), 0)
        peer_steward._resume_message_obligation(other, store)
        latest = store.get(other["id"])
        self.assertEqual(latest["state"], "unknown")
        self.assertEqual(latest["observation"]["reason"], "pending-row-missing")

    def test_missing_pending_row_without_exact_receipt_remains_unknown(self):
        sender = {"harness": "claude", "session_id": "sender-session", "name": "sender"}
        recipient = {"harness": "codex", "session_id": "recipient-session", "name": "worker"}
        _text, ref = peer_steward.peer_message.prepare_peer_message(
            "[steer] missing row without receipt", sender, recipient, defer=True)
        pending = peer_steward.peer_message._read_pending(ref)
        peer_steward.peer_message._pending_path(ref).unlink()
        store = peer_steward.peer_obligations.ObligationStore()
        duty = store.create("message-" + ref, "message",
            {"server": "default", "pane": "", "harness": "codex",
             "session_id": "recipient-session"},
            {"ref": ref, "body_digest": pending["body_sha256"],
             "from": sender, "to": pending["to"]})

        peer_steward._resume_message_obligation(duty, store)
        latest = store.get(duty["id"])
        self.assertEqual(latest["state"], "unknown")
        self.assertEqual(latest["observation"]["reason"], "pending-row-missing")


class NormalProducerRunnerBindingTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.state = self.base / "state"
        self.jobs = self.base / "dispatch" / "jobs.log"
        self.env = {"AGENT_PEER_LEDGER_ROOT": str(self.state),
                    "AGENT_DISPATCH_JOBS": str(self.jobs),
                    "HOME": str(self.base / "home")}
        Path(self.env["HOME"]).mkdir()
        patch = mock.patch.dict(os.environ, self.env, clear=True)
        patch.start()
        self.addCleanup(patch.stop)

    def _exact_retire(self):
        return {"server": "default", "pane": "fixture-pane", "harness": "codex",
                "session_id": "sid-retire", "name": "retire-target",
                "foreground": {"pid": 123, "start": "456"}}

    def test_message_and_delay_producers_use_the_shared_binding_helper(self):
        sender = {"harness": "claude", "session_id": "sid-sender", "name": "sender"}
        recipient = {"harness": "codex", "session_id": "sid-recipient", "name": "recipient"}
        message = {"ref": "a" * 32, "body_sha256": "b" * 64,
                   "from": sender, "to": recipient, "refs": []}
        with mock.patch.object(peer_steward.peer_obligations,
                               "ensure_normal_runner") as ensure:
            duty = peer_steward._schedule_message_obligation(message, "recipient", "fixture-pane")
            self.assertIsNotNone(duty)
            ensure.assert_called_once_with()

        delay_row = {"ref": "c" * 32, "created": time.time(), "refs": [],
                     "from": sender, "to": recipient}
        prepared = {"ref": "d" * 32, "body_sha256": "e" * 64,
                    "from": recipient, "to": sender, "refs": ["delay-notice:" + delay_row["ref"]]}
        with mock.patch.object(peer_steward.peer_obligations,
                               "ensure_normal_runner") as ensure, \
             mock.patch.object(peer_steward.peer_message, "prepare_peer_message",
                               return_value=("fixture text", prepared["ref"])), \
             mock.patch.object(peer_steward.peer_message, "_read_pending",
                               return_value=prepared):
            duty = peer_steward._ensure_sender_delay_notice(delay_row)
            self.assertIsNotNone(duty)
            self.assertEqual(ensure.call_count, 2)

    def test_retire_and_handoff_retire_producers_use_the_shared_binding_helper(self):
        exact = self._exact_retire()
        requester = {"session_id": "sid-requester", "harness": "codex",
                     "pane": "requester-pane", "server": "default"}
        with mock.patch.object(peer_steward.peer_obligations,
                               "ensure_normal_runner") as ensure:
            _store, duty = peer_steward._retire_request(
                "retire-target", exact, requester=requester)
            self.assertEqual(duty["intent"]["identity"], exact)
            ensure.assert_called_once_with()

        with mock.patch.object(peer_steward.peer_obligations,
                               "ensure_normal_runner") as ensure:
            handoff_exact = {**exact, "pane": "handoff-pane"}
            duty_id = peer_steward.reserve_handoff_retire(
                "handoff-target", handoff_exact, requester)
            self.assertTrue(duty_id.startswith("retire-"))
            self.assertEqual(ensure.call_count, 2)


class PromptDraftGuardTest(_TmpRootMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        for key in ("AGENT_DISPATCH_CALLER_HARNESS", "AGENT_DISPATCH_CURRENT_HARNESS",
                    "CLAUDE_SESSION_ID", "CODEX_SESSION_ID", "OPENCODE_SESSION_ID"):
            os.environ.pop(key, None)
        os.environ["CLAUDE_CODE_SESSION_ID"] = "sid-steward"
        self.harness, self.sid = "claude", "sid-child"
        self.readiness = type("Ready", (), {"state": "ready", "reason": ""})()
        self.enterContext(mock.patch.object(peer_steward.shutil, "which", return_value="/fixture/herdr"))
        self.enterContext(mock.patch.object(peer_steward.subprocess, "run", side_effect=self.run_herdr))
        self.enterContext(mock.patch.object(peer_steward, "_read_screen",
                                            side_effect=AssertionError("peer delivery read composer")))
        self.enterContext(mock.patch.object(peer_steward, "_pane_readiness",
                                            side_effect=lambda *a, **k: self.readiness))
        info = {"pane_id": "w1:pX", "shell_pid": os.getpid(),
                "foreground_process_group_id": os.getpid(),
                "foreground_processes": [{"pid": 456, "argv": ["claude"]}]}
        self.enterContext(mock.patch.object(peer_steward, "_retire_pane_info",
                                            return_value=info))
        self.enterContext(mock.patch.object(peer_steward, "_prompt_process_session",
                                            side_effect=lambda pane, harness, _info:
                                            (self.sid, None)))
        self.enterContext(mock.patch.object(
            peer_steward.herdr_observation, "pane_census",
            side_effect=lambda session=None: SimpleNamespace(
                endpoint=peer_steward.herdr_observation.endpoint_name(session), complete=True,
                panes=({"pane_id": "w1:pX", "agent": self.harness,
                        "agent_session": {"kind": "id", "value": self.sid},
                        "agent_status": "working", "cwd": "/fixture"},))))
        self.enterContext(mock.patch.object(peer_steward.peer_obligations, "ensure_normal_runner",
                                            return_value=False))
        self.enterContext(mock.patch("builtins.print"))
        # The recipient is a live native session with registry name ``child``.
        _install_native_seats(self, lambda: [{
            "agent": self.harness, "name": "child", "pane_id": "w1:pX",
            "agent_session": {"kind": "id", "value": self.sid}}])

    def run_herdr(self, argv, **kwargs):
        if argv[:3] == ["herdr", "pane", "list"]:
            return _herdr_json({"result": {"panes": [{
                "pane_id": "w1:pX", "agent": self.harness,
                "agent_session": {"kind": "id", "value": self.sid},
                "agent_status": "working", "cwd": "/fixture"}]}})
        if argv[:3] == ["herdr", "agent", "list"]:
            return _herdr_json({"result": {"agents": [
                {"agent": self.harness, "agent_status": "working", "name": "child",
                 "pane_id": "w1:pX", "agent_session": {
                     "agent": self.harness, "kind": "id", "value": self.sid}}
            ]}})
        if argv[:3] == ["herdr", "agent", "get"]:
            return _herdr_json(_agent_json(self.harness, self.sid, "child", status="working"))
        return subprocess.CompletedProcess(argv, 0, stdout="{}", stderr="")

    def prompt(self, body="peer body"):
        return peer_steward.main(["prompt", "child", body])

    def test_non_codex_peer_prompt_retains_exact_ref_for_native_callback(self):
        self.assertEqual(self.prompt("[steer] native callback body"), 0)
        ref = self._all_records()[-1]["transfer_ref"]
        row = peer_steward.peer_message._read_pending(ref)
        self.assertEqual(row["state"], "pending")
        self.assertIn("native callback body", row["text"])
        self.assertEqual(row["to"], {"harness": "claude", "session_id": self.sid,
                                     "name": "child"})

    def test_codex_queue_does_not_read_or_type_into_composer(self):
        self.harness, self.sid = "codex", "thread-exact"
        accepted = []
        gates = []
        first_gates = []
        def queue(ref, *, start_interrupted=False, **options):
            accepted.append(peer_steward.peer_message._read_pending(ref))
            gates.append(start_interrupted)
            first_gates.append("before_first_add" in options)
            return {"status": "queued", "reason": "native-queue-accepted"}
        # The queue path never reads or types into the composer (setUp fails any
        # screen read). Without a shell host's input status there is no start evidence.
        # The name address proves the seat's pane, so the first-input gate is armed;
        # it only runs inside real delivery on a materialized refusal (never here).
        with mock.patch.object(peer_steward.peer_message, "deliver_pending_codex", side_effect=queue):
            self.assertEqual(self.prompt("[steer] exact queue"), 0)
        self.assertEqual(gates, [False])
        self.assertEqual(first_gates, [True])
        self.assertEqual(len(accepted), 1)
        self.assertEqual(accepted[0]["to"]["session_id"], "thread-exact")
        self.assertEqual(accepted[0]["state"], "pending")
        self.assertEqual(accepted[0]["text"].splitlines()[0], "[steer] exact queue")

    def test_reconnected_obligation_keeps_claude_payload_pending_without_ptysend(self):
        self.assertEqual(self.prompt("parent duty stays sealed"), 0)
        ref = self._all_records()[-1]["transfer_ref"]
        store = peer_steward.peer_obligations.ObligationStore()
        duty = store.get("message-" + ref)
        self.assertIsNotNone(duty)
        with mock.patch.object(peer_steward, "_retire_target", return_value=("idle", {
                "harness": "claude", "session_id": self.sid, "pane": "w1:pX", "name": "child"}, 0, None)), \
             mock.patch.object(peer_steward, "_herdr_prompt",
                               side_effect=AssertionError("obligation runner typed into pane")):
            peer_steward._resume_message_obligation(duty, store)
        self.assertEqual(peer_steward.peer_message._read_pending(ref)["state"], "pending")
        self.assertEqual(store.get(duty["id"])["state"], "pending")

    def test_no_trailer_and_no_verify_arguments_cannot_reinstate_screen_transport(self):
        # `--no-trailer` came from typing into the pane. No receiver takes such a row, so the
        # sender was told the runtime delivers it and the message stayed pending for good.
        parser = peer_steward.build_parser()
        for flag in ("--no-verify", "--no-trailer"):
            with self.subTest(flag=flag), contextlib.redirect_stderr(io.StringIO()) as err, \
                    self.assertRaises(SystemExit):
                parser.parse_args(["prompt", "child", "body", flag])
            self.assertIn(flag, err.getvalue())
        self.assertEqual(self.prompt("ordinary native body"), 0)
        row = peer_steward.peer_message._read_pending(self._all_records()[-1]["transfer_ref"])
        self.assertEqual((row["state"], row["no_trailer"]), ("pending", False))
        peer_steward.peer_message.emit_peer_context(
            {"harness": self.harness, "session_id": self.sid}, "UserPromptSubmit",
            stream=io.StringIO(), native_delivery=True)
        self.assertEqual(peer_steward.peer_message._read_pending(row["ref"])["state"], "received")


class F100cStewardModeTest(_TmpRootMixin, unittest.TestCase):
    def test_steward_on_off_raises_and_clears_the_flag(self):
        os.environ["CLAUDE_CODE_SESSION_ID"] = "sid-steward"
        with mock.patch("builtins.print") as print_mock:
            self.assertEqual(peer_steward.main(["steward", "on"]), 0)
        self.assertIn("steward=on", print_mock.call_args[0][0])
        markers = peer_steward.peer_message.read_steward_markers()
        self.assertIn(("claude", "sid-steward"), markers)
        entry = markers[("claude", "sid-steward")]["targets"]["-"]
        self.assertEqual((entry["kind"], entry["source"], entry["session_id"]), ("explicit", "explicit", None))
        with mock.patch("builtins.print") as print_mock:
            self.assertEqual(peer_steward.main(["steward", "off"]), 0)
        self.assertIn("steward=off", print_mock.call_args[0][0])
        self.assertEqual(peer_steward.peer_message.read_steward_markers(), {})

    def test_steward_off_failure_is_not_reported_as_off(self):
        """A release that fails (`steward-release-relation-unresolved`) keeps the role and
        must not print `steward=off`; the same off without the failure clears it."""
        os.environ["CLAUDE_CODE_SESSION_ID"] = "sid-steward"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(peer_steward.main(["steward", "on"]), 0)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(peer_steward.peer_message, "_release_role_relations",
                               side_effect=RuntimeError("steward-release-relation-unresolved")), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = peer_steward.main(["steward", "off"])
        self.assertEqual(rc, 1)
        self.assertNotIn("steward=off", out.getvalue())
        self.assertIn("steward=unchanged", out.getvalue())
        self.assertIn("steward-release-relation-unresolved", err.getvalue())
        self.assertIn(("claude", "sid-steward"), peer_steward.peer_message.read_steward_markers())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(peer_steward.main(["steward", "off"]), 0)
        self.assertIn("steward=off", out.getvalue())
        self.assertEqual(peer_steward.peer_message.read_steward_markers(), {})

    def test_steward_on_without_identity_is_a_typed_failure(self):
        with mock.patch("builtins.print") as print_mock:
            self.assertEqual(peer_steward.main(["steward", "on"]), 1)
        self.assertIn("reason=no-session-identity", print_mock.call_args[0][0])


class FromNameTest(_TmpRootMixin, unittest.TestCase):
    """C-3 — `_from_name` reads Claude via `claude_session_name` (unchanged) and
    Codex/OpenCode via `tools/fleet/session_registry.py` (B-1), the same lazy
    `tools/` sys.path trick `peer-message.py:412 steward_marker_roots` uses for
    non-Fleet consumers. Any other harness, or any failure along the way, is
    `None` — a name is never guessed."""

    def test_unknown_harness_and_missing_registry_record_are_none(self):
        self.assertIsNone(peer_steward._from_name("unknown", "sid-1"))
        with tempfile.TemporaryDirectory() as registry_dir:
            os.environ["FLEET_SESSION_REGISTRY_DIR"] = registry_dir
            self.assertIsNone(peer_steward._from_name("codex", "no-such-session"))
            self.assertIsNone(peer_steward._from_name("opencode", "no-such-session"))

    def test_codex_and_opencode_resolve_via_session_registry(self):
        with tempfile.TemporaryDirectory() as registry_dir:
            os.environ["FLEET_SESSION_REGISTRY_DIR"] = registry_dir
            for harness, pid, sid, name in (
                ("codex", 111, "codex-sess-1", "hearting-codex-1"),
                ("opencode", 222, "oc-sess-1", "hearting-oc-1"),
            ):
                d = Path(registry_dir) / harness
                d.mkdir(parents=True)
                (d / ("%d.json" % pid)).write_text(json.dumps(
                    {"pid": pid, "sessionId": sid, "name": name, "harness": harness}))
                self.assertEqual(peer_steward._from_name(harness, sid), name)


class FromNameBareSubprocessTest(unittest.TestCase):
    """C-3 — the lazy `tools/` sys.path insert must work in the actual condition
    a real herdr-launched `peer-steward.py` subprocess runs under: a cwd outside
    the repository and no inherited `PYTHONPATH`. `test_importable_with_only_
    tools_on_sys_path` (B-1) proves this for `session_registry` alone; this
    proves the full `peer-steward.py::_from_name` codex path reaches it too."""

    def test_from_name_resolves_a_codex_name_in_a_bare_subprocess(self):
        with tempfile.TemporaryDirectory() as registry_dir, \
             tempfile.TemporaryDirectory() as outside_cwd:
            pid = 424242
            record_dir = Path(registry_dir) / "codex"
            record_dir.mkdir(parents=True)
            (record_dir / ("%d.json" % pid)).write_text(json.dumps({
                "pid": pid, "sessionId": "codex-sess-c3", "name": "hearting-codex-c3",
                "harness": "codex",
            }))
            script = (
                "import importlib.util\n"
                "spec = importlib.util.spec_from_file_location('peer_steward', %r)\n"
                "mod = importlib.util.module_from_spec(spec)\n"
                "spec.loader.exec_module(mod)\n"
                "print(mod._from_name('codex', 'codex-sess-c3') or '')\n"
            ) % str(_HERE / "peer-steward.py")
            env = dict(os.environ)
            env.pop("PYTHONPATH", None)
            env["FLEET_SESSION_REGISTRY_DIR"] = registry_dir
            proc = subprocess.run([sys.executable, "-c", script], cwd=outside_cwd,
                                  capture_output=True, text=True, env=env, timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "hearting-codex-c3")


class CurrentSessionIdentityDelegationTest(unittest.TestCase):
    """F-<next> fleet-route-chain-r2 plan §3 B-3: `_current_session_identity` delegates to
    `dispatch_parent_completion.interactive_parent_identity` first, keeping the prior
    AGENT_SESSION_ID fallback for the ambiguous/unset case; a native id is never guessed."""

    _ENV_KEYS = ("CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID", "CODEX_THREAD_ID",
                 "CODEX_SESSION_ID", "OPENCODE_SESSION_ID", "AGENT_SESSION_ID",
                 "AGENT_DISPATCH_CALLER_HARNESS", "AGENT_DISPATCH_CURRENT_HARNESS",
                 "HERDR_PANE_ID")

    def _clean_env(self, **overrides):
        env = {key: None for key in self._ENV_KEYS}
        env.update(overrides)
        return mock.patch.dict(os.environ, {k: v for k, v in env.items() if v is not None},
                               clear=False)

    def setUp(self):
        for key in self._ENV_KEYS:
            os.environ.pop(key, None)
        self.addCleanup(lambda: [os.environ.pop(k, None) for k in self._ENV_KEYS])

    def test_explicit_caller_harness_wins(self):
        with self._clean_env(CLAUDE_CODE_SESSION_ID="sid-c", CODEX_THREAD_ID="sid-x",
                             AGENT_DISPATCH_CALLER_HARNESS="codex"):
            self.assertEqual(peer_steward._current_session_identity(), ("sid-x", "codex"))

    def test_ambiguous_multiple_sessions_records_unknown_sender(self):
        # No explicit caller harness + two sessions set -> interactive_parent_identity()
        # raises caller-harness-ambiguous. The sender is unknown, never the first of the
        # claude > codex > opencode guesses (that named a Codex thread `claude [bc]`).
        with self._clean_env(CLAUDE_CODE_SESSION_ID="sid-c", CODEX_THREAD_ID="sid-x"):
            self.assertEqual(peer_steward._current_session_identity(), ("", "unknown"))

    def test_ambiguous_env_keeps_the_agent_session_id_fallback(self):
        with self._clean_env(CLAUDE_CODE_SESSION_ID="sid-c", CODEX_THREAD_ID="sid-x",
                             AGENT_SESSION_ID="sid-legacy"):
            self.assertEqual(peer_steward._current_session_identity(), ("sid-legacy", "unknown"))

    def test_explicit_name_without_its_sid_never_takes_foreign_sid(self):
        with self._clean_env(CLAUDE_CODE_SESSION_ID="sid-c", AGENT_DISPATCH_CALLER_HARNESS="codex"):
            self.assertEqual(peer_steward._current_session_identity(), ("", "unknown"))

    def test_invalid_explicit_name_never_takes_a_native_sid(self):
        with self._clean_env(CODEX_THREAD_ID="sid-x", AGENT_DISPATCH_CALLER_HARNESS="gemini"):
            self.assertEqual(peer_steward._current_session_identity(), ("", "unknown"))

    def test_single_session_delegates_cleanly(self):
        with self._clean_env(CODEX_THREAD_ID="sid-solo"):
            self.assertEqual(peer_steward._current_session_identity(), ("sid-solo", "codex"))

    def test_agent_session_id_still_falls_back_to_unknown(self):
        with self._clean_env(AGENT_SESSION_ID="sid-legacy"):
            self.assertEqual(peer_steward._current_session_identity(), ("sid-legacy", "unknown"))

    def test_nothing_set_returns_empty_unknown(self):
        with self._clean_env():
            self.assertEqual(peer_steward._current_session_identity(), ("", "unknown"))


class CodexPromptGateAndPeerStatusTest(_TmpRootMixin, unittest.TestCase):
    sender = {"harness": "claude", "session_id": "sender-session", "name": "sender"}

    # --- start gate for an interrupted Codex thread: the shell host's own input status ---
    def gate(self, status, binding={"harness": "codex", "sid": "thread"}):
        import session_shell
        effect = status if isinstance(status, BaseException) else None
        with mock.patch.object(session_shell, "control", side_effect=effect,
                               return_value=status) as control:
            return peer_steward._codex_shell_start_gate(binding), control

    def test_gate_maps_the_visible_composer_to_one_of_four_values(self):
        idle = {"ok": True, "state": "idle", "empty": True, "focused": False}
        allowed, control = self.gate(idle)
        self.assertIs(allowed, True)
        control.assert_called_once_with({"harness": "codex", "sid": "thread"}, "status")
        for held in ({**idle, "empty": False}, {**idle, "empty": None}, {**idle, "focused": True},
                     {**idle, "state": "working"}, {**idle, "ok": False}, OSError("host gone")):
            with self.subTest(status=held):
                self.assertIs(self.gate(held)[0], False)
        # Without a shell attachment there is no input evidence: never started.
        allowed, control = self.gate(idle, binding=None)
        self.assertIs(allowed, False)
        control.assert_not_called()

    # --- status: the sender sees its own undelivered peer rows ---
    def setUp(self):
        super().setUp()
        self.pm = peer_steward.peer_message
        self.watch_root = self.tmp_root / "watch"
        self.watch_root.mkdir()
        self.rpc_calls = []
        self.queue = {}
        self.turn = {}
        self.rpc_errors = {}

        def rpc(_path, method, params, **_kw):
            self.rpc_calls.append((method, params["threadId"]))
            if params["threadId"] in self.rpc_errors:
                raise _queue_error(self.rpc_errors[params["threadId"]], ambiguous=False)
            if method == "thread/queue/list":
                return {"data": list(self.queue.get(params["threadId"], []))}
            if method == "thread/turns/list":
                turn = self.turn.get(params["threadId"])
                return {"data": [turn] if turn else []}
            raise AssertionError("status used a write rpc: " + method)
        for patcher in (
                patch_split(peer_steward, "_watch_root", return_value=self.watch_root),
                patch_split(peer_steward, "_watch_entries", return_value=[]),
                mock.patch.object(peer_steward, "_current_session_identity",
                                  return_value=("sender-session", "claude")),
                mock.patch("codex_queue_dispatch.resolve_queue_socket", return_value="fixture-socket"),
                mock.patch("codex_queue_delivery._rpc", side_effect=rpc)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def row(self, body, *, thread="codex-thread", sender=None, harness="codex", receipt=None, state=None,
            created=None):
        recipient = {"harness": harness, "session_id": thread, "name": "child", "pane_id": "w1:pX"}
        _text, ref = self.pm.prepare_peer_message(body, sender or self.sender, recipient, defer=True)
        changes = {}
        if receipt:
            changes["receipt"] = receipt
        if state:
            changes["state"] = state
        if created is not None:
            changes["created"] = created
        if changes:
            with self.pm.pending_lock(ref):
                self.pm._save_pending(dict(self.pm._read_pending(ref), **changes))
        return ref

    def status(self, *flags, **overrides):
        args = SimpleNamespace(watch=overrides.get("watch"), undelivered="--undelivered" in flags,
                               json="--json" in flags)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = peer_steward.cmd_status(args)
        return rc, out.getvalue()

    def test_json_shows_exact_codex_queue_and_turn_facts_without_touching_watches(self):
        ref = self.row("needs a look", receipt="native-queue-accepted", state="queued")
        self.queue["codex-thread"] = [
            {"id": "q1", "clientUserMessageId": "delivery-peer-" + ref},
            {"id": "q2", "input": []}]
        self.turn["codex-thread"] = {"id": "turn-5", "status": "interrupted"}
        rc, out = self.status("--json")
        payload = json.loads(out)
        self.assertEqual((rc, payload["watches"], payload["peer_messages_omitted"]), (0, [], 0))
        entry, = payload["peer_messages"]
        self.assertEqual(entry["ref"], ref)
        self.assertEqual((entry["state"], entry["receipt"], entry["steer"]), ("queued", "native-queue-accepted", True))
        self.assertEqual(entry["to"], {"harness": "codex", "session_id": "codex-thread", "name": "child"})
        self.assertEqual(entry["codex"], {"queue": "present", "turn": "interrupted", "turn_id": "turn-5",
                                          "hearting_items": 1, "other_items": 1, "reason": None})
        self.assertIsInstance(entry["age_s"], int)
        self.assertNotIn("peer_messages_error", payload)

    def test_text_line_and_undelivered_filter(self):
        ref = self.row("needs a look")
        self.turn["codex-thread"] = {"id": "turn-5", "status": "inProgress"}
        for flags in ((), ("--undelivered",)):
            rc, out = self.status(*flags)
            line, = out.splitlines()
            self.assertEqual(rc, 0)
            self.assertRegex(line, r"^peer-message ref=%s to=codex:child state=pending receipt=\S+ "
                                   r"age=\d+s steer=yes queue=absent turn=inProgress turn_id=turn-5 "
                                   r"hearting=0 other=0$" % ref)

    def test_only_the_callers_own_rows_and_never_with_watch(self):
        mine = self.row("mine")
        self.row("theirs", sender={"harness": "claude", "session_id": "someone-else", "name": "x"})
        payload = json.loads(self.status("--json")[1])
        self.assertEqual([entry["ref"] for entry in payload["peer_messages"]], [mine])
        rc, out = self.status("--json", watch="abc")
        self.assertNotIn("peer_messages", json.loads(out))
        self.assertEqual(self.status(watch="abc")[1], "")
        self.assertEqual(len(self.rpc_calls), 2)  # only the first, un-filtered call observed Codex

    def test_observation_failure_is_unknown_and_never_breaks_status(self):
        self.row("needs a look")
        self.rpc_errors["codex-thread"] = "queue-websocket-timeout"
        rc, out = self.status("--json")
        entry, = json.loads(out)["peer_messages"]
        self.assertEqual(rc, 0)
        self.assertEqual((entry["codex"]["queue"], entry["codex"]["reason"]),
                         ("unknown", "queue-websocket-timeout"))
        with mock.patch.object(self.pm, "_pending_rows", side_effect=OSError("disk")):
            rc, out = self.status("--json")
            payload = json.loads(out)
            self.assertEqual((rc, payload["peer_messages"], payload["peer_messages_error"]), (0, [], "OSError"))
            self.assertEqual(self.status()[0], 0)

    # --- the undelivered-receipt reader the Claude prompt sweep shares ---
    def _receipt_entry(self, watch_id):
        return {"watch_id": watch_id, "state": "receipt",
                "recipient": {"harness": "claude", "session_id": "sender-session"}}

    def test_undelivered_watch_rows_read_nothing_past_the_deadline(self):
        entries = [(f"w{index}", {"watch_id": f"w{index}"}) for index in range(3)]
        with mock.patch.object(peer_steward, "_status_entry",
                               side_effect=AssertionError("read past the deadline")):
            self.assertEqual(peer_steward.undelivered_watch_rows(
                entries, self.watch_root, deadline=time.monotonic() - 1), [])

    def test_undelivered_watch_rows_skip_queued_notices_and_hold_unproven_ones(self):
        entries = [("w1", {"watch_id": "w1"}), ("w2", {"watch_id": "w2"})]
        queued = [{"refs": ["peer-watch:w2"]}]

        def entry(watch_id, _arm, _root):
            return self._receipt_entry(watch_id)

        with mock.patch.object(peer_steward, "_status_entry", side_effect=entry), \
                mock.patch.object(self.pm, "_pending_rows", return_value=iter(queued)):
            rows = peer_steward.undelivered_watch_rows(entries, self.watch_root)
        self.assertEqual([row["watch_id"] for row in rows], ["w1"])

        def slow_queue(**_kwargs):
            time.sleep(0.3)
            return iter(())

        # The queued-notice read ran out of time: listing w1/w2 now could show a
        # receipt its own notice also carries, so the prompt shows none of them.
        with mock.patch.object(peer_steward, "_status_entry", side_effect=entry), \
                mock.patch.object(self.pm, "_pending_rows", side_effect=slow_queue):
            self.assertEqual(peer_steward.undelivered_watch_rows(
                entries, self.watch_root, deadline=time.monotonic() + 0.2), [])

    def test_status_reads_but_never_writes_the_native_queue(self):
        for index in range(3):
            self.row("note %d" % index, thread="thread-%d" % index)
        self.status("--json")
        self.assertTrue(self.rpc_calls)
        self.assertLessEqual({method for method, _thread in self.rpc_calls},
                             {"thread/queue/list", "thread/turns/list"})

    def test_observation_and_row_budgets(self):
        for index in range(peer_steward._PEER_STATUS_MAX_THREADS + 1):
            self.row("thread note %d" % index, thread="thread-%d" % index, created=1000.0 + index)
        entries = json.loads(self.status("--json")[1])["peer_messages"]
        self.assertEqual([entry["codex"]["reason"] for entry in entries].count("observation-cap"), 1)
        self.assertEqual(entries[-1]["codex"]["reason"], "observation-cap")
        self.assertEqual(len({thread for _method, thread in self.rpc_calls}), peer_steward._PEER_STATUS_MAX_THREADS)
        self.assertEqual(peer_steward._PEER_STATUS_RPC_BUDGET, 1.0)
        self.assertEqual(peer_steward._PEER_STATUS_RPC_TIMEOUT, 0.25)
        for index in range(25):
            self.row("bulk %d" % index, thread="bulk-thread", created=5000.0 + index)
        payload = json.loads(self.status("--json")[1])
        self.assertEqual(len(payload["peer_messages"]), peer_steward._PEER_STATUS_MAX_ROWS)
        self.assertEqual(payload["peer_messages_omitted"], peer_steward._PEER_STATUS_MAX_THREADS + 1 + 25 - 20)
        self.assertIn("peer-message omitted=", self.status()[1])

    def test_non_codex_rows_have_no_codex_block(self):
        self.row("to claude", thread="claude-session", harness="claude")
        entry, = json.loads(self.status("--json")[1])["peer_messages"]
        self.assertNotIn("codex", entry)
        self.assertFalse(entry["steer"])
        self.assertEqual(self.rpc_calls, [])


class UndeliveredWatchSweepReadsTest(_TmpRootMixin, unittest.TestCase):
    """HOOK-LATENCY: the prompt sweep reads what can be this session's, not every watch.

    Counted reads, not timing: a seat ledger read once per watch made the sweep
    cost O(all watches of all sessions), so under load its one-second share
    ran out and the fallback carrier showed nothing.
    """

    def setUp(self):
        super().setUp()
        import dispatch_seat_handover as handover
        import session_tidy
        self.handover, self.tidy = handover, session_tidy
        self.primary = peer_steward.peer_message.peer_state_root()
        self.root = peer_steward._watch_root()
        self.root.mkdir(parents=True, exist_ok=True)
        self.sessions = session_tidy.state_root() / "sessions"
        self.sessions.mkdir(parents=True, exist_ok=True)
        identity = mock.patch.object(peer_steward, "_current_session_identity",
                                     return_value=("me", "claude"))
        identity.start()
        self.addCleanup(identity.stop)

    def _watch(self, watch_id, harness, sid, seat):
        arm = {"watch_id": watch_id, "target": "target-" + watch_id, "server": "default",
               "until": [], "agent": {"harness": "codex", "pane": "w1:p" + watch_id},
               "armed_ts": "then", "deadline": None, "wake": "none",
               "steward": {"harness": harness, "session_id": sid},
               "steward_seat": {"kind": "pane", "key": seat},
               "watcher": {"pid": 0, "pid_start": "0"}}
        (self.root / f"{watch_id}.json").write_text(json.dumps(arm), encoding="utf-8")
        (self.root / f"{watch_id}.receipt.json").write_text(json.dumps(
            {"watch_id": watch_id, "target": arm["target"], "steward": arm["steward"]}),
            encoding="utf-8")
        return arm

    def _hand_over(self, seat, arm, successor):
        relation = self.handover._watch_reference_from_arm(arm["watch_id"], self.primary, arm)
        relation.update(holder={"harness": "claude", "sid": successor},
                        lineage=[{"from": arm["steward"]["session_id"], "to": successor,
                                  "snapshot_id": "fixture-" + arm["watch_id"]}])
        with (self.sessions / f"{seat}.jsonl").open("a", encoding="utf-8") as ledger:
            ledger.write(json.dumps({
                "ts": 1.0, "harness": "claude", "sid": successor, "event": "handover",
                "from": arm["steward"]["session_id"], "seat_key": seat, "bindings": [],
                "steward": {"schema": 1, "roles": [], "watches": [relation]}}) + "\n")

    def _unrelated(self, start, count):
        # Other harnesses, other same-harness sessions on two seats, and the
        # predecessor's own watches it kept or gave to someone else.
        for index in range(start, start + count):
            kind = index % 4
            if kind == 0:
                self._watch(f"u{index}", "codex", f"codex-{index}", "seat-codex")
            elif kind in {1, 2}:
                self._watch(f"u{index}", "claude", f"other-{index}", f"seat-{kind}")
            else:
                arm = self._watch(f"u{index}", "claude", "pred", "seat-pred")
                if index % 8 == 3:
                    self._hand_over("seat-pred", arm, "someone-else")

    def _counted_sweep(self):
        reads = []
        tidy_read, steward_read = self.tidy.read_bytes, peer_steward._read_json

        def read_bytes(path):
            reads.append(Path(path))
            return tidy_read(path)

        def read_json(path):
            reads.append(Path(path))
            return steward_read(path)

        with mock.patch.object(self.tidy, "read_bytes", side_effect=read_bytes), \
                patch_split(peer_steward, "_read_json", side_effect=read_json):
            rows = peer_steward.undelivered_watch_rows()
        ledgers = sum(1 for path in reads if path.suffix == ".jsonl")
        watch_files = sum(1 for path in reads if path.parent == self.root)
        return sorted(row["watch_id"] for row in rows), ledgers, watch_files

    def test_reads_do_not_grow_with_other_sessions_watches(self):
        self._watch("mine", "claude", "me", "seat-me")
        self._hand_over("seat-pred", self._watch("inherited", "claude", "pred", "seat-pred"), "me")
        self._unrelated(0, 40)
        learn = self._counted_sweep()  # the first call reads each arm once and keeps its steward
        forty = self._counted_sweep()
        self._unrelated(40, 40)
        new_arms = self._counted_sweep()
        eighty = self._counted_sweep()
        for result in (learn, forty, new_arms, eighty):
            self.assertEqual(result[0], ["inherited", "mine"])
        # This session's two arms plus their ten status files. Base: every arm
        # on every call, 52 and 92 watch-file reads.
        self.assertEqual(forty[1:], eighty[1:], {"40": forty, "80": eighty})
        self.assertEqual(forty[1:], (4, 12), forty)
        self.assertEqual(learn[2] - forty[2], 40, learn)
        self.assertEqual(new_arms[2] - forty[2], 40, new_arms)

    def test_an_unreadable_or_missing_index_reads_the_arms_again(self):
        self._watch("mine", "claude", "me", "seat-me")
        self._unrelated(0, 8)
        index = self.root / ".steward-index.json"
        for damage in ("missing", "torn", "wrong-schema"):
            with self.subTest(damage=damage):
                self._counted_sweep()
                if damage == "missing":
                    index.unlink()
                elif damage == "torn":
                    index.write_text('{"schema": 1, "watches": {', encoding="utf-8")
                else:
                    index.write_text('{"schema": 2, "watches": {}}', encoding="utf-8")
                rows, _ledgers, reads = self._counted_sweep()
                self.assertEqual(rows, ["mine"])
                self.assertEqual(reads - self._counted_sweep()[2], 8)
                self.assertEqual(json.loads(index.read_text(encoding="utf-8"))["schema"], 1)

    def test_index_keeps_only_the_steward_and_a_new_receipt_is_found(self):
        self._unrelated(0, 4)
        self._counted_sweep()
        # An arm armed earlier whose receipt lands after the index was written.
        arm = self._watch("late", "claude", "me", "seat-me")
        receipt = self.root / "late.receipt.json"
        receipt.unlink()
        self.assertEqual(self._counted_sweep()[0], [])
        receipt.write_text(json.dumps({"watch_id": "late", "steward": arm["steward"]}),
                           encoding="utf-8")
        self.assertEqual(self._counted_sweep()[0], ["late"])
        stored = json.loads((self.root / ".steward-index.json").read_text(encoding="utf-8"))
        self.assertEqual(stored["watches"]["late"], ["claude", "me", "seat-me"])
        # A receipt whose arm was never written still describes itself.
        (self.root / "orphan.receipt.json").write_text(json.dumps(
            {"watch_id": "orphan", "steward": {"harness": "claude", "session_id": "me"}}),
            encoding="utf-8")
        self.assertEqual(self._counted_sweep()[0], ["late", "orphan"])


class ClearTest(_TmpRootMixin, unittest.TestCase):

    def setUp(self):
        super().setUp()
        import session_tidy as st
        import session_tidy_clear as clear
        self.st, self.clear = st, clear
        self.seat = st.Seat("pane", st._digest("pane", "w1:pX"), "w1:pX", "claude", "")
        self.path = clear.reservation_path(self.seat.key)
        self.claude_transcript("sid-A")

    def claude_transcript(self, sid):
        """A Claude session that never launched a background agent (no subagents folder)."""
        path = Path(os.environ["HOME"]) / ".claude" / "projects" / "-proj" / f"{sid}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.write_text(json.dumps({"type": "user", "sessionId": sid}) + "\n", encoding="utf-8")
        return path

    def book(self, harness="claude", sid="sid-A", pane="w1:pX", seq=0, deadline_in=600, *, no_continue=False):
        st, clear = self.st, self.clear
        if harness == "claude":
            self.claude_transcript(sid)
        seat = st.Seat("pane", st._digest("pane", pane), pane, harness, "")
        now = time.time()
        with st.seat_lock(seat.key):
            card = st.write_card(seat, harness, sid, "card body", prompt_seq=seq)
            clear._write_reservation({
                "schema": 1, "nonce": "n0nce", "status": "reserved", "created": now, "deadline": now + deadline_in,
                "seat": {"kind": "pane", "key": seat.key, "pane": pane, "harness": harness, "project_key": ""},
                "harness": harness, "sid": sid, "cwd": str(self.tmp_root),
                "card_generation": card["generation"], "prompt_seq": seq, "continue_off": no_continue})
        self.path = clear.reservation_path(seat.key)
        return seat

    def clear_cmd(self, world, nonce="n0nce", extra=()):
        argv = ["clear", world.pane, "--request", str(self.path), *( ["--nonce", nonce] if nonce else [] ), *extra]
        printed = []
        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward.subprocess, "run", side_effect=world.run), \
             mock.patch("builtins.print", side_effect=lambda *a, **k: printed.append(" ".join(map(str, a)))):
            rc = peer_steward.main(argv)
        return rc, (printed[-1] if printed else "")

    def run_booked_clear(self, seat, world, sleep):
        verdicts = []

        def steward(_path, nonce, _pane):
            _, line = self.clear_cmd(world, nonce)
            verdict = dict(field.split("=", 1) for field in line.split())
            verdicts.append(verdict)
            return verdict

        outcome = self.clear.run_helper(seat.key, "n0nce", wait=lambda *_: "idle", steward=steward,
                                        continuer=mock.Mock(side_effect=AssertionError("unexpected continue")),
                                        sleep=sleep)
        return outcome, verdicts

    def rows(self):
        return [r for r in self._all_records() if r.get("kind") == "notice"]

    def compacts(self, world, harness="claude", sid="sid-A", pane="w1:pX"):
        """The booked session's PostCompact ledger row lands once /compact is typed."""
        st = self.st
        seat = st.Seat("pane", st._digest("pane", pane), pane, harness, "")

        def compacted():
            with st.seat_lock(seat.key):
                st.record_event(seat, harness, sid, "compact")
        world.on_send = compacted
        return world

    # -- success ------------------------------------------------------------------------

    def test_an_idle_claude_with_an_empty_box_gets_exactly_one_compact_and_it_is_true(self):
        self.book()
        world = self.compacts(_ClearWorld(screens=[CLAUDE_EMPTY], new_sid=None))
        rc, line = self.clear_cmd(world)
        self.assertEqual(rc, 0, line)
        self.assertIn("cleared=true", line)
        self.assertIn("old_session=sid-A", line)
        self.assertIn("new_session=sid-A", line)                       # the same session stays
        prompts = [c for c in world.calls if c[:3] == ["herdr", "agent", "prompt"]]
        self.assertEqual(prompts, [["herdr", "agent", "prompt", "w1:pX", "/compact"]])   # no trailer, no wait
        self.assertEqual([c for c in world.calls if c[:3] == ["herdr", "agent", "send-keys"]], [])

    def test_background_agents_get_one_compact_and_the_helper_waits_for_its_evidence(self):
        self.book()
        transcript = self.claude_transcript("sid-A")
        agents = transcript.with_suffix("") / "subagents"
        agents.mkdir(parents=True)
        (agents / "agent-a1.meta.json").write_text(json.dumps({"requestShape": "background"}), encoding="utf-8")
        world = _ClearWorld(screens=[CLAUDE_EMPTY])
        rc, line = self.clear_cmd(world)
        self.assertEqual(rc, 5, line)
        self.assertIn("cleared=unverified", line)
        self.assertIn("reason=compact-pending", line)
        prompts = [c for c in world.calls if c[:3] == ["herdr", "agent", "prompt"]]
        self.assertEqual(prompts, [["herdr", "agent", "prompt", "w1:pX", "/compact"]])
        claim = self.clear.read_reservation(self.seat.key)["clear_claim"]
        self.assertEqual((claim["command"], claim["transcript"], claim["offset"]),
                         ("compact", str(transcript), transcript.stat().st_size))

    def test_a_compact_booking_types_only_after_the_turn_ended_and_only_once(self):
        st, clear = self.st, self.clear
        transcript = self.tmp_root / "sid-A.jsonl"
        transcript.write_text(json.dumps({"type": "user", "uuid": "u-tool", "message": {
            "content": [{"type": "tool_result", "tool_use_id": "t", "content": "ok"}]}}) + "\n", encoding="utf-8")
        info = transcript.stat()
        context = {"trigger": "auto", "identity": "steward-compact", "transcript": str(transcript),
                   "boundary_offset": info.st_size, "transcript_identity": f"{info.st_dev}:{info.st_ino}"}
        seat = st.Seat("pane", st._digest("pane", "w1:pX"), "w1:pX", "claude", "")
        now = time.time()
        with st.seat_lock(seat.key):
            card = st.write_card(seat, "claude", "sid-A", "summary", prompt_seq=0, origin="runtime-compact",
                                 compact_context=context)
            clear._write_reservation({
                "schema": 1, "nonce": "n0nce", "status": "reserved", "created": now, "deadline": now + 600,
                "seat": {"kind": "pane", "key": seat.key, "pane": "w1:pX", "harness": "claude", "project_key": ""},
                "harness": "claude", "sid": "sid-A", "cwd": str(self.tmp_root), "origin": "compact",
                "compact": {**context}, "card_generation": card["generation"], "prompt_seq": 0})
        self.path = clear.reservation_path(seat.key)
        world = self.compacts(_ClearWorld(screens=[CLAUDE_EMPTY]))
        rc, line = self.clear_cmd(world)
        self.assertEqual(rc, 3, line)
        self.assertIn("reason=compact-pending", line)
        self.assertEqual(world.typed(), [])
        with transcript.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"type": "assistant", "uuid": "a-end", "message": {
                "stop_reason": "end_turn", "content": [{"type": "text", "text": "done"}]}}) + "\n")
        rc, line = self.clear_cmd(world)
        self.assertEqual(rc, 0, line)
        self.assertEqual(len(world.typed()), 1)
        rc, line = self.clear_cmd(world)            # the claim was consumed: nothing is typed again
        self.assertEqual(rc, 3, line)
        self.assertEqual(len(world.typed()), 1)

    def test_a_claude_suggestion_is_an_empty_box_but_typed_text_is_not(self):
        for screen, expect in ((CLAUDE_SUGGESTION, "cleared=true"), (CLAUDE_DRAFT, "reason=draft"),
                               (CLAUDE_DRAFT_SECOND_LINE, "reason=draft")):
            with self.subTest(screen=screen[:30]):
                self.book()
                world = self.compacts(_ClearWorld(screens=[screen], new_sid=None))
                rc, line = self.clear_cmd(world)
                self.assertIn(expect, line)
                self.assertEqual(rc, 0 if expect == "cleared=true" else 3)
                self.assertEqual(len(world.typed()), 1 if rc == 0 else 0)

    def test_codex_placeholder_is_empty_a_draft_or_a_popup_is_not(self):
        for screen, expect in ((CODEX_EMPTY, "cleared=true"), (CODEX_DRAFT, "reason=draft"),
                               (CODEX_POPUP, "reason=draft-unknown")):
            with self.subTest(screen=screen[:40]):
                self.book(harness="codex", sid="thr-A")
                world = self.compacts(_ClearWorld(harness="codex", sid="thr-A", screens=[screen], new_sid=None),
                                      harness="codex", sid="thr-A")
                # This screen fixture has an explicit current native selection.
                with mock.patch.object(peer_steward, "_process_session", return_value="thr-A"):
                    rc, line = self.clear_cmd(world)
                self.assertIn(expect, line)
                self.assertEqual(world.typed(), [["herdr", "agent", "prompt", "w1:pX", "/compact"]]
                                 if expect == "cleared=true" else [])
                if expect == "cleared=true":
                    self.assertIn("new_session=thr-A", line)

    def test_opencode_types_compact_once_and_reports_its_compaction(self):
        for compacted, expect, code in ((False, "reason=compact-pending", 5), (True, "cleared=true", 0)):
            with self.subTest(compacted=compacted):
                self.book(harness="opencode", sid="ses_A")
                world = _ClearWorld(harness="opencode", sid="ses_A", screens=[OPENCODE_EMPTY], new_sid=None)
                if compacted:
                    self.compacts(world, harness="opencode", sid="ses_A")
                with mock.patch.object(peer_steward, "_process_session", return_value="ses_A"):
                    rc, line = self.clear_cmd(world)
                self.assertEqual((rc, expect in line), (code, True), line)
                self.assertEqual(world.typed(), [["herdr", "agent", "prompt", "w1:pX", "/compact"]])
                if compacted:
                    self.assertIn("new_session=ses_A", line)
        for screen, reason in ((OPENCODE_DRAFT, "draft"), (NO_BOX, "draft-unknown")):
            self.book(harness="opencode", sid="ses_A")
            world = _ClearWorld(harness="opencode", sid="ses_A", screens=[screen], new_sid=None)
            with mock.patch.object(peer_steward, "_process_session", return_value="ses_A"):
                rc, line = self.clear_cmd(world)
            self.assertEqual((rc, f"reason={reason}" in line, world.typed()), (3, True, []), line)

    def test_a_cancel_after_the_compact_claim_and_before_the_last_check_types_nothing(self):
        # RV-PR1960 (4): a manual tidy's last check handed back the copy it was given, so a cancel
        # landing right after `claim_clear` still typed /compact on every harness. The last check now
        # reads the booking again (its nonce, its status, its claim). A cancel after the typing
        # started is answered `compact=sending`, as before.
        for (harness, sid, screen), after_typing in itertools.product(
                (("claude", "sid-A", CLAUDE_EMPTY), ("codex", "thr-A", CODEX_EMPTY),
                 ("opencode", "ses_A", OPENCODE_EMPTY)), (False, True)):
            with self.subTest(harness=harness, after_typing=after_typing):
                seat = self.book(harness=harness, sid=sid)
                world = _ClearWorld(harness=harness, sid=sid, screens=[screen], new_sid=None)
                real_claim, answers = self.clear.claim_clear, []

                def cancel():
                    answers.append(self.clear.cancel_booking(self.st.session_seat(seat, harness, sid)))

                def claim_then_cancel(*args, **kwargs):
                    claimed = real_claim(*args, **kwargs)
                    if not after_typing:
                        cancel()
                    return claimed
                if after_typing:
                    world.on_send = cancel
                with mock.patch.object(self.clear, "claim_clear", side_effect=claim_then_cancel), \
                        mock.patch.object(peer_steward, "_process_session", return_value=sid):
                    rc, line = self.clear_cmd(world)
                self.assertEqual(answers, ["cancel=booking compact=sending"])
                self.assertEqual(len(world.typed()), 1 if after_typing else 0, line)
                if not after_typing:
                    self.assertEqual(rc, 3, line)
                    self.assertIn("cleared=skipped", line)
                    self.assertIn("reason=superseded", line)
                held = self.clear.read_reservation(seat.key)
                self.assertEqual((held["status"], held["reason"]), ("cancelled", "explicit-cancelled"))

    # -- doubt is "not cleared": zero input ---------------------------------------------------

    def test_manual_compact_retries_an_unreadable_screen_before_typing_once(self):
        seat = self.book(no_continue=True)
        world = self.compacts(_ClearWorld(screens=[None, CLAUDE_EMPTY], new_sid=None))
        sleeps = []

        def sleep(seconds):
            self.assertEqual(world.typed(), [])
            sleeps.append(seconds)

        outcome, verdicts = self.run_booked_clear(seat, world, sleep)
        self.assertEqual(outcome, "cleared", verdicts)
        self.assertEqual([verdict.get("reason") for verdict in verdicts], ["screen-unknown", None])
        self.assertEqual(sleeps, [self.clear.SCREEN_RETRY_SEC])
        self.assertEqual(world.typed(), [["herdr", "agent", "prompt", world.pane, "/compact"]])

    def test_manual_compact_stops_after_bounded_unreadable_screens_with_one_notice(self):
        seat = self.book()
        world = _ClearWorld(screens=[None])
        sleeps = []
        outcome, verdicts = self.run_booked_clear(seat, world, sleeps.append)
        self.assertEqual(outcome, "skipped")
        self.assertEqual([verdict["reason"] for verdict in verdicts],
                         ["screen-unknown"] * self.clear.SCREEN_DOUBT_LOOKS)
        self.assertEqual(sleeps, [self.clear.SCREEN_RETRY_SEC] * (self.clear.SCREEN_DOUBT_LOOKS - 1))
        self.assertLessEqual(sum(sleeps), 60)
        self.assertEqual(world.typed(), [])
        held = self.clear.read_reservation(seat.key)
        self.assertEqual((held["status"], held["reason"]), ("skipped", "screen-unknown"))
        caller = self.st.session_seat(seat, "claude", "sid-A")
        notices = self.st.read_json(self.st._notices_path(caller))
        self.assertEqual([item["text"] for item in notices["items"]],
                         [self.clear._notice_text("skipped", "screen-unknown", "claude")])

    def test_manual_compact_stops_for_input_draft_or_form_during_screen_retry(self):
        for reason, screen in (("draft", CLAUDE_DRAFT), ("form-open", CLAUDE_FORM), ("new-input", CLAUDE_EMPTY)):
            with self.subTest(reason=reason):
                seat = self.book()
                world = _ClearWorld(screens=[None, None, screen])
                sleeps = []

                def sleep(seconds):
                    sleeps.append(seconds)
                    if reason == "new-input":
                        with self.st.seat_lock(seat.key):
                            self.st.bump_prompt_seq(seat, "claude", "sid-A", time.time())

                outcome, verdicts = self.run_booked_clear(seat, world, sleep)
                self.assertEqual(outcome, "skipped")
                self.assertEqual([verdict["reason"] for verdict in verdicts], ["screen-unknown", reason])
                self.assertEqual(sleeps, [self.clear.SCREEN_RETRY_SEC])
                self.assertEqual(world.typed(), [])
                self.assertEqual(self.clear.read_reservation(seat.key)["reason"], reason)

    def shell_screen(self, held):
        """A shell seat's pane whose own screen holds the keys while ``held["open"]``."""
        real = peer_steward._read_screen_reason

        def read(target, **kwargs):
            return (None, "shell-editor-open") if held["open"] else real(target, **kwargs)
        return mock.patch.object(peer_steward, "_read_screen_reason", side_effect=read)

    def test_manual_compact_waits_for_the_shells_own_screen_to_close_then_types_once(self):
        # 0: the screen is closed from the start; 20: far past the unreadable-screen looks.
        for looks_open in (0, 2, self.clear.SCREEN_DOUBT_LOOKS + 8):
            with self.subTest(looks_open=looks_open):
                seat = self.book(no_continue=True)
                world = self.compacts(_ClearWorld(screens=[CLAUDE_EMPTY], new_sid=None))
                held = {"open": looks_open > 0}
                sleeps = []

                def sleep(seconds):
                    self.assertEqual(world.typed(), [])
                    sleeps.append(seconds)
                    held["open"] = len(sleeps) < looks_open

                with self.shell_screen(held):
                    outcome, verdicts = self.run_booked_clear(seat, world, sleep)
                self.assertEqual(outcome, "cleared", verdicts)
                self.assertEqual([verdict.get("reason") for verdict in verdicts],
                                 ["shell-editor-open"] * looks_open + [None])
                self.assertEqual(sleeps, [self.clear.CONTINUE_INPUT_RETRY_SEC] * looks_open)
                self.assertEqual(world.typed(), [["herdr", "agent", "prompt", world.pane, "/compact"]])

    def test_manual_compact_ends_with_one_notice_when_the_shells_screen_outlasts_the_booking(self):
        seat = self.book()
        world = _ClearWorld()
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) == 3:
                with self.st.seat_lock(seat.key):
                    held = self.clear.read_reservation(seat.key)
                    self.clear._write_reservation({**held, "deadline": time.time() - 1})

        with self.shell_screen({"open": True}):
            outcome, _verdicts = self.run_booked_clear(seat, world, sleep)
        self.assertEqual(outcome, "skipped")
        self.assertEqual(sleeps, [self.clear.CONTINUE_INPUT_RETRY_SEC] * 3)
        self.assertEqual(world.typed(), [])
        held = self.clear.read_reservation(seat.key)
        self.assertEqual((held["status"], held["reason"]), ("skipped", "shell-editor-open"))
        caller = self.st.session_seat(seat, "claude", "sid-A")
        notices = self.st.read_json(self.st._notices_path(caller))
        self.assertEqual([item["text"] for item in notices["items"]],
                         [self.clear._notice_text("skipped", "shell-editor-open", "claude")])

    def test_the_wait_for_the_shells_screen_never_types_over_the_person(self):
        for reason, screen in (("draft", CLAUDE_DRAFT), ("form-open", CLAUDE_FORM), ("new-input", CLAUDE_EMPTY)):
            with self.subTest(reason=reason):
                seat = self.book()
                world = _ClearWorld(screens=[screen])
                held = {"open": True}

                def sleep(_seconds):
                    held["open"] = False
                    if reason == "new-input":
                        with self.st.seat_lock(seat.key):
                            self.st.bump_prompt_seq(seat, "claude", "sid-A", time.time())

                with self.shell_screen(held):
                    outcome, _verdicts = self.run_booked_clear(seat, world, sleep)
                self.assertEqual(outcome, "skipped")
                self.assertEqual(world.typed(), [])
                self.assertEqual(self.clear.read_reservation(seat.key)["reason"], reason)

    def test_working_blocked_unreadable_and_form_screens_get_no_input(self):
        cases = (({"status": "working"}, "not-idle-working"), ({"status": "blocked"}, "form-open"),
                 ({"status": "unknown"}, "not-idle-unknown"), ({"screens": [None]}, "screen-unknown"),
                 ({"screens": [CLAUDE_FORM]}, "form-open"), ({"screens": [NO_BOX]}, "draft-unknown"))
        for kwargs, reason in cases:
            with self.subTest(reason=reason):
                self.book()
                world = _ClearWorld(**kwargs)
                rc, line = self.clear_cmd(world)
                self.assertEqual(rc, 3, line)
                self.assertIn(f"reason={reason}", line)
                self.assertEqual(world.typed(), [])

    def test_a_draft_that_appears_between_the_two_looks_is_never_typed_over(self):
        self.book()
        world = _ClearWorld(screens=[CLAUDE_EMPTY, CLAUDE_DRAFT])      # the user starts typing after look 1
        rc, line = self.clear_cmd(world)
        self.assertEqual((rc, "reason=draft" in line, world.typed()), (3, True, []), line)

    def test_a_new_request_expiry_a_stale_nonce_or_a_finished_booking_get_no_input(self):
        seat = self.book(seq=0)
        with self.st.seat_lock(seat.key):
            self.st.bump_prompt_seq(seat, "claude", "sid-A", time.time())
        world = _ClearWorld()
        rc, line = self.clear_cmd(world)
        self.assertEqual((rc, "reason=new-input" in line), (3, True))
        self.book(deadline_in=-5)
        rc, line = self.clear_cmd(world)
        self.assertEqual((rc, "reason=expired" in line), (3, True))
        self.book()
        rc, line = self.clear_cmd(world, nonce="another")
        self.assertEqual((rc, "reason=superseded" in line), (3, True))
        self.assertEqual(world.typed(), [])
        self.assertEqual(self.rows(), [])                               # a dead request leaves no ledger row

    def test_the_target_must_be_the_booked_pane_harness_and_session(self):
        for kwargs, label in (({"harness": "codex"}, "harness"), ({"sid": "someone-else"}, "session")):
            with self.subTest(label):
                self.book()
                world = _ClearWorld(**kwargs)
                rc, line = self.clear_cmd(world)
                self.assertEqual((rc, "reason=target-changed" in line, world.typed()), (3, True, []), line)
        self.book()
        world = _ClearWorld()
        world.pane = "w9:pZ"
        rc, line = self.clear_cmd(world)
        self.assertEqual((rc, "reason=target-changed" in line), (3, True))

    def test_a_pane_record_that_lags_a_clear_is_settled_by_the_process_not_guessed(self):
        # herdr still reports an older session for the pane; the process knows better.
        for proof, expect_typed in (("sid-A", 1), ("sid-other", 0), (None, 0)):
            with self.subTest(process_says=proof):
                self.book()
                world = self.compacts(_ClearWorld(sid="sid-before-the-last-clear", new_sid=None))
                with mock.patch("fleet.collectors.claude.session_id_of_process", return_value=proof):
                    rc, line = self.clear_cmd(world)
                self.assertEqual(len(world.typed()), expect_typed, line)
                self.assertEqual("cleared=true" in line, bool(expect_typed), line)
                if expect_typed:
                    self.assertIn("new_session=sid-A", line)
                if not expect_typed:
                    self.assertIn("reason=target-changed", line)

    def test_a_pane_record_without_a_session_id_is_cleared_only_when_the_process_names_the_booked_one(self):
        # herdr names no session (`-`): only a current native pane proof can vouch for it.
        for harness, collector in (("claude", "claude"), ("codex", "codex")):
            for proof, expect_typed in (("sid-A", 1), ("sid-other", 0), (None, 0)):
                with self.subTest(harness=harness, process_says=proof):
                    self.book(harness=harness)
                    screen = CLAUDE_EMPTY if harness == "claude" else CODEX_EMPTY
                    world = _ClearWorld(harness=harness, sid=None, new_sid=None, screens=[screen])
                    with mock.patch(f"fleet.collectors.{collector}.session_id_of_process", return_value=proof), \
                            mock.patch("pane_ownership.current_codex_thread",
                                       return_value=proof or ""):
                        rc, line = self.clear_cmd(world)
                    self.assertEqual(len(world.typed()), expect_typed, line)
                    if not expect_typed:
                        reason = "session-identity-unknown" if harness == "codex" and proof is None else "target-changed"
                        self.assertEqual((rc, f"reason={reason}" in line), (3, True), line)

    def test_a_codex_seat_ledger_cannot_replace_the_current_native_selection(self):
        st = self.st
        seat = st.Seat("pane", st._digest("pane", "w1:pX"), "w1:pX", "codex", "")
        with st.seat_lock(seat.key):
            st.record_event(seat, "codex", "sid-A", "prompt", cwd="/w", now=time.time() - 100)
            st.record_event(seat, "codex", "sid-B", "prompt", cwd="/w", now=time.time() - 50)
        for metadata, native in (("sid-A", "sid-B"), ("sid-B", "sid-A"), ("sid-B", None)):
            with self.subTest(metadata=metadata, native=native):
                self.book(harness="codex", sid="sid-B")
                world = _ClearWorld(harness="codex", sid=metadata, new_sid=None, screens=[CODEX_EMPTY])
                with mock.patch.object(peer_steward, "_process_session", return_value=native):
                    rc, line = self.clear_cmd(world)
                self.assertEqual(len(world.typed()), int(native == "sid-B"), line)
                if native == "sid-B":
                    self.assertIn("cleared=unverified", line)
                    self.assertIn("reason=compact-pending", line)
                else:
                    reason = "target-changed" if native else "session-identity-unknown"
                    self.assertIn("reason=" + reason, line)


    def test_codex_native_judgment_is_taken_once_per_look_with_lagging_metadata(self):
        for final in ("sid-B", None, "sid-C"):
            with self.subTest(final_native=final):
                st = self.st
                seat = st.Seat("pane", st._digest("pane", "w1:pX"), "w1:pX", "codex", "")
                with st.seat_lock(seat.key):
                    st.record_event(seat, "codex", "sid-A", "prompt", cwd="/w", now=time.time() - 100)
                    st.record_event(seat, "codex", "sid-B", "prompt", cwd="/w", now=time.time() - 50)
                self.book(harness="codex", sid="sid-B")
                world = _ClearWorld(harness="codex", sid="sid-A", new_sid=None, screens=[CODEX_EMPTY])
                original_look = peer_steward._clear_look
                look_number, reads = 0, []

                def look(*args):
                    nonlocal look_number
                    look_number += 1
                    return original_look(*args)

                def native(*args):
                    value = "sid-B" if look_number == 1 else final
                    if not world.sent:
                        reads.append((look_number, value))
                    return value

                with mock.patch.object(peer_steward, "_clear_look", side_effect=look), \
                     mock.patch.object(peer_steward, "_process_session", side_effect=native):
                    rc, line = self.clear_cmd(world)
                self.assertEqual(len(world.typed()), int(final == "sid-B"), line)
                if final != "sid-B":
                    reason = "session-identity-unknown" if final is None else "target-changed"
                    self.assertIn("reason=" + reason, line)
                # Bind the change to the final input look, not to a fourth
                # reader call that disappears when redundant reads are removed.
                self.assertEqual(reads, [(1, "sid-B"), (2, final)])

    # -- after the send: never a second one -------------------------------------------------

    def test_a_send_that_cannot_be_confirmed_is_unverified_and_nothing_else_is_typed(self):
        self.book()
        world = _ClearWorld(new_sid=None)                               # no compaction boundary or ledger row
        rc, line = self.clear_cmd(world)
        self.assertEqual(rc, 5, line)
        self.assertIn("cleared=unverified", line)
        self.assertIn("reason=compact-pending", line)
        self.assertEqual(world.typed(), [["herdr", "agent", "prompt", "w1:pX", "/compact"]])   # no Enter retry, no resend

    def test_a_failing_herdr_prompt_is_failed_and_herdr_missing_is_failed(self):
        self.book()
        world = _ClearWorld()
        world.prompt_rc = 1
        rc, line = self.clear_cmd(world)
        self.assertEqual((rc, "cleared=failed" in line), (1, True), line)
        printed = []
        with mock.patch.object(peer_steward.shutil, "which", return_value=None), \
             mock.patch("builtins.print", side_effect=lambda *a, **k: printed.append(" ".join(map(str, a)))):
            rc = peer_steward.main(["clear", "w1:pX", "--request", str(self.path)])
        self.assertEqual((rc, printed[-1]), (1, "cleared=failed reason=herdr-not-found"))

    def test_a_user_opened_codex_location_menu_is_never_selected_by_clear(self):
        self.book(harness="codex", sid=OLD_T)
        menu = ("Where should the new conversation run?\n"
                "❯ Use current Git worktree\n"
                "Keep using the current working directory\n"
                "Create new Git worktree\n")
        world = _ClearWorld(harness="codex", sid=OLD_T, screens=[menu])
        # This screen fixture has an explicit current native selection.
        with mock.patch.object(peer_steward, "_process_session", side_effect=
                               lambda *_: None if world.sent else world.sid):
            rc, line = self.clear_cmd(world)
        self.assertEqual(rc, 3, line)
        self.assertIn("cleared=skipped", line)
        self.assertIn("reason=form-open", line)
        self.assertEqual(world.typed(), [])

    def test_a_codex_compact_without_its_boundary_is_unverified_and_never_followed_up(self):
        self.book(harness="codex", sid=OLD_T)
        menu = ("Where should the new conversation run?\n"
                "❯ Use current Git worktree\n"
                "Keep using the current working directory\n"
                "Create new Git worktree\n")
        world = _ClearWorld(harness="codex", sid=OLD_T, new_sid=None,
                            screens=[CODEX_EMPTY], home_after=menu)
        # This screen fixture has an explicit current native selection.
        with mock.patch.object(peer_steward, "_process_session", return_value=OLD_T):
            rc, line = self.clear_cmd(world)
        self.assertEqual(rc, 5, line)
        self.assertIn("cleared=unverified", line)
        self.assertIn("reason=compact-pending", line)
        self.assertEqual(world.typed(), [["herdr", "agent", "prompt", "w1:pX", "/compact"]])  # one send only
        self.assertEqual([c for c in world.calls if c[:3] == ["herdr", "agent", "send-keys"]], [])

    def test_every_judged_call_leaves_one_notice_ledger_row_with_the_action(self):
        self.book()
        self.clear_cmd(_ClearWorld(screens=[CLAUDE_DRAFT]))
        self.book()
        self.clear_cmd(self.compacts(_ClearWorld(screens=[CLAUDE_EMPTY], new_sid=None)))
        rows = self.rows()
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(r["kind"] == "notice" and "action=clear" in r["delivery"]["receipt"] for r in rows))
        self.assertIn("cleared=skipped", rows[0]["delivery"]["receipt"])
        self.assertIn("cleared=true", rows[1]["delivery"]["receipt"])
        self.assertEqual((rows[1]["to"]["pane"], rows[1]["from"]["session_id"]), ("w1:pX", "sid-A"))

    def test_the_screen_reader_decides_from_layout_not_from_wishful_text(self):
        lines = peer_steward._screen_lines
        draft = peer_steward._draft_state
        self.assertEqual(draft("claude", lines(CLAUDE_EMPTY)), "empty")
        self.assertEqual(draft("claude", lines(RULE + "\n❯ typed\n")), "nonempty")   # no closing rule: still a draft
        self.assertEqual(draft("claude", lines(RULE + "\n❯\n")), "unknown")           # box never closes: unknown
        self.assertEqual(draft("codex", lines("›\n")), "unknown")                     # no placeholder: not all of an empty box
        self.assertEqual(draft("opencode", lines("  ┃  just text\n")), "unknown")      # a single bar line is no box
        self.assertEqual(draft("unheard-of", lines(CLAUDE_EMPTY)), "unknown")
        # A named session carries its name in the box's upper border (an invented name); only the
        # lower rule closes the box for this reader, so the name changes neither answer.
        named = "─" * 50 + " demo-session ──"
        self.assertEqual(draft("claude", lines("conversation\n" + named + "\n❯ \n" + RULE + "\n  footer\n")), "empty")
        self.assertEqual(draft("claude", lines("conversation\n" + named + "\n❯ typed\n" + RULE + "\n  footer\n")), "nonempty")
        self.assertEqual(draft("claude", lines("conversation\n" + named + "\n❯ \n  second line of a draft\n" + RULE + "\n")), "nonempty")
        self.assertEqual(draft("claude", lines(named + "\n❯ \n")), "unknown")  # a name is no closing rule
        self.assertIsNone(peer_steward._screen_ready("claude", lines("conversation\n" + named + "\n❯ \n" + RULE + "\n  footer\n")))


class TidyDeferredPeerTest(_TmpRootMixin, unittest.TestCase):
    """Existing pending refs cross the tidy boundary without a user prompt."""

    def setUp(self):
        super().setUp()
        import session_tidy as st
        import session_tidy_clear as clear
        self.st, self.clear = st, clear
        self.sent = []

    def booking(self, harness):
        sid, pane = "tidy-" + harness, "w1:p-tidy"
        seat = self.st.Seat("pane", self.st._native_session_key(harness, sid), pane,
                            harness, sid=sid)
        transcript = self.tmp_root / (sid + ".jsonl")
        transcript.touch()
        self.st.record_event(seat, harness, sid, "start", transcript=str(transcript),
                             cwd=str(self.tmp_root), source="fixture")
        req = dict(schema=1, nonce="tidy-fixture", status="reserved", origin="idle",
                   harness=harness, sid=sid, seat=seat.as_dict(), prompt_seq=0,
                   created=time.time(), deadline=time.time() + 600, continue_off=True,
                   clear_command="compact", idle_request={"state": "sent", "arrival": {"sid": sid}})
        self.clear._write_reservation(req)
        return seat, req

    def pending(self, harness, sid, pane):
        peer = peer_steward.peer_message
        recipient = dict(harness=harness, session_id=sid, pane_id=pane)
        text, ref = peer.prepare_peer_message("fixture result", dict(harness="claude", session_id="sender"),
                                              recipient, defer=True)
        return peer._read_pending(ref), text, recipient

    def compact_claim(self, req, *, now=None):
        from datetime import datetime, timezone
        now = time.time() if now is None else now
        transcript = self.tmp_root / (req["sid"] + ".jsonl")
        transcript.write_text(json.dumps({"type": "system", "subtype": "compact_boundary",
            "sessionId": req["sid"], "timestamp": datetime.fromtimestamp(now, timezone.utc).isoformat()}) + "\n")
        return dict(state="sending", command="compact", at=now - 1,
                    transcript=str(transcript), offset=0)

    @contextlib.contextmanager
    def transport(self, recipient, text, *, state="idle"):
        """Claude/OpenCode recipients are shell-attached: the real ``deliver_pending``
        talks to a stand-in host (``status`` -> ``inject``); Codex uses its queue.
        The tidy booking is consulted by the real peer claim either way."""
        import session_shell
        peer = peer_steward.peer_message
        harness, sid = recipient["harness"], recipient["session_id"]
        binding = {"harness": harness, "sid": sid, "host_pid": 1}
        self.host_state = {"value": state}

        def received():
            self.sent.append(text)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(peer.receive_peer_message(text, recipient), 0)

        def control(_seat, op, **_kwargs):
            if op == "status":
                return {"ok": True, "state": self.host_state["value"], "empty": True,
                        "focused": False, "epoch": 1}
            if op == "inject":
                received()
                return {"ok": True}
            return {"ok": False, "reason": "fixture-op-" + op}

        def queue(*args, **kwargs):
            if kwargs.get("before_add"):
                kwargs["before_add"]()
            received()
            return {"status": "received"}

        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(
                session_shell, "exact_binding",
                side_effect=lambda kind, session: ((binding, "") if harness != "codex"
                                                   and (kind, session) == (harness, sid)
                                                   else (None, "attachment-unavailable"))))
            stack.enter_context(mock.patch.object(session_shell, "control", side_effect=control))
            stack.enter_context(mock.patch.object(
                peer_steward, "_herdr_prompt", side_effect=AssertionError("no window input")))
            stack.enter_context(mock.patch.object(
                peer_steward, "_read_screen", side_effect=AssertionError("no window screen is read")))
            stack.enter_context(mock.patch("codex_queue_dispatch.resolve_queue_socket", return_value="fixture.sock"))
            stack.enter_context(mock.patch("codex_queue_delivery.send_at_least_once", side_effect=queue))
            yield

    def submit(self, row, recipient, state="idle"):
        import session_shell
        self.host_state["value"] = state
        if recipient["harness"] == "codex":
            return peer_steward.peer_message.deliver_pending_codex(row["ref"], timeout=.01)
        return session_shell.deliver_pending(row["ref"], recipient["harness"], recipient["session_id"])

    def test_card_turn_peer_is_delivered_after_compact_without_user_input(self):
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                self.sent.clear()
                seat, req = self.booking(harness)
                row, text, recipient = self.pending(harness, req["sid"], seat.pane)
                duty = peer_steward._schedule_message_obligation(row, seat.pane, seat.pane)
                store = peer_steward.peer_obligations.ObligationStore(self.tmp_root)
                with self.transport(recipient, text):
                    # The card turn holds the peer claim even at an idle, empty input.
                    self.submit(row, recipient, "idle")
                    self.assertEqual(self.sent, [])
                    req.update(idle_request={"state": "accepted"},
                               clear_claim=self.compact_claim(req))
                    self.clear._write_reservation(req)
                    with mock.patch("shared_readiness.wake_runner") as wake, \
                         mock.patch.object(self.st, "resolve_seat", return_value=seat), \
                         mock.patch.object(self.clear, "compact_confirmed", return_value=True):
                        self.assertEqual(self.st.run_hook(harness, "compact", req["sid"], phase="after",
                            cwd=str(self.tmp_root), transcript=str(self.tmp_root / (req["sid"] + ".jsonl")),
                            now=time.time()), "")
                        self.assertEqual(self.clear.read_reservation(seat.key)["status"], "compacted")
                        wake.assert_called_once_with(store.root)
                    # The completed booking releases the claim; the existing courier
                    # delivers once through the session's own carrier. OpenCode has
                    # no shell carrier: its row stays pending for the plugin callback.
                    peer_steward._resume_message_obligation(store.get(duty["id"]), store)
                    if harness == "opencode":
                        self.assertEqual(self.sent, [])
                        self.assertEqual(
                            peer_steward.peer_message._read_pending(row["ref"])["state"], "pending")
                    else:
                        self.assertEqual(self.sent, [text])
                        self.assertEqual(store.get(duty["id"])["state"], "complete")
                        peer_steward._resume_message_obligation(store.get(duty["id"]), store)
                        self.assertEqual(self.sent, [text])

    def test_compact_claim_defers_all_three_existing_carriers(self):
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                self.sent.clear()
                seat, req = self.booking(harness)
                req["idle_request"] = {"state": "accepted"}
                self.clear._write_reservation(req)
                path = self.clear.reservation_path(seat.key)
                with mock.patch.object(self.clear, "validate_request",
                                       side_effect=lambda *a, **k: (self.clear.read_reservation(seat.key), "")):
                    claimed, why = self.clear.claim_clear(path, req["nonce"])
                self.assertEqual(why, "")
                self.assertEqual(claimed["clear_claim"]["command"], "compact")
                row, text, recipient = self.pending(harness, req["sid"], seat.pane)
                with self.transport(recipient, text, state="idle"):
                    self.submit(row, recipient, "idle")
                self.assertEqual(self.sent, [])
                held = peer_steward.peer_message._read_pending(row["ref"])
                self.assertEqual((held["state"], held.get("rpc_claim")), ("pending", None))

    def test_peer_admitted_first_keeps_compact_from_writing_over_it(self):
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                seat, req = self.booking(harness)
                req["idle_request"] = {"state": "accepted"}
                self.clear._write_reservation(req)
                row, _text, recipient = self.pending(harness, req["sid"], seat.pane)
                claim = peer_steward.peer_message.reserve_pending_herdr(row["ref"], recipient)
                self.assertIsNotNone(claim)
                with mock.patch.object(self.clear, "validate_request",
                                       side_effect=lambda *a, **k: (self.clear.read_reservation(seat.key), "")):
                    result, why = self.clear.claim_clear(self.clear.reservation_path(seat.key), req["nonce"])
                self.assertIsNone(result)
                self.assertEqual(why, "peer-input-pending")

    def test_peer_rechecks_booking_after_compact_wins_the_shared_lock(self):
        seat, req = self.booking("claude")
        req["idle_request"] = {"state": "accepted"}
        self.clear._write_reservation(req)
        row, _text, recipient = self.pending("claude", req["sid"], seat.pane)
        read, proceed = threading.Event(), threading.Event()
        original = self.clear.read_reservation
        owner = threading.get_ident()

        def observe(key):
            result = original(key)
            if threading.get_ident() != owner and not read.is_set():
                read.set()
                if not proceed.wait(3):
                    raise AssertionError("compact claim did not release its input slot")
            return result

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor, \
             mock.patch.object(self.clear, "read_reservation", side_effect=observe):
            future = None
            def validated(*args, **kwargs):
                nonlocal future
                future = executor.submit(peer_steward.peer_message.reserve_pending_herdr,
                                         row["ref"], recipient)
                self.assertTrue(read.wait(2), "peer did not observe the pre-claim booking")
                return original(seat.key), ""
            try:
                with mock.patch.object(self.clear, "validate_request", side_effect=validated):
                    claim, why = self.clear.claim_clear(self.clear.reservation_path(seat.key), req["nonce"])
                self.assertEqual(why, "")
                self.assertEqual(claim["clear_claim"]["command"], "compact")
            finally:
                proceed.set()
            self.assertIsNone(future.result(timeout=3))

    def test_delivery_without_tidy_and_new_input_after_compact_keep_normal_rules(self):
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                self.sent.clear()
                row, text, recipient = self.pending(harness, "ordinary-" + harness, "w1:p-normal")
                with self.transport(recipient, text, state="idle"):
                    self.submit(row, recipient, "idle")
                if harness == "opencode":
                    # No shell inject for OpenCode: the row waits for its plugin callback.
                    self.assertEqual(self.sent, [])
                    self.assertEqual(
                        peer_steward.peer_message._read_pending(row["ref"])["state"], "pending")
                else:
                    self.assertEqual(self.sent, [text])
        # After compaction a busy session (new input) takes nothing from its host.
        seat, req = self.booking("claude")
        req.update(status="compacted", finished=time.time(), clear_claim={"command": "compact"})
        self.clear._write_reservation(req)
        row, text, recipient = self.pending("claude", req["sid"], seat.pane)
        self.sent.clear()
        with self.transport(recipient, text):
            self.submit(row, recipient, "working")
        self.assertEqual(self.sent, [])

    def test_completed_booking_without_a_current_native_boundary_keeps_working(self):
        for boundary in ("missing", "before-claim", "other-session"):
            with self.subTest(boundary=boundary):
                seat, req = self.booking("claude")
                claim = self.compact_claim(req, now=time.time() - 5)
                transcript = Path(claim["transcript"])
                if boundary == "missing":
                    transcript.write_text("")
                elif boundary == "before-claim":
                    claim["at"] = time.time()
                else:
                    row = json.loads(transcript.read_text())
                    row["sessionId"] = "another-session"
                    transcript.write_text(json.dumps(row) + "\n")
                req.update(status="compacted", finished=time.time(), clear_claim=claim)
                self.clear._write_reservation(req)
                self.assertEqual(self.clear.peer_input_state("claude", req["sid"], seat.pane, "working"),
                                 "working")

    def test_old_queue_receipt_does_not_add_a_new_compaction_wait(self):
        seat, req = self.booking("claude")
        req["idle_request"] = {"state": "accepted"}
        self.clear._write_reservation(req)
        row, text, recipient = self.pending("claude", req["sid"], seat.pane)
        with self.transport(recipient, text, state="idle"):
            self.submit(row, recipient, "idle")
        with mock.patch.object(self.clear, "validate_request",
                               side_effect=lambda *a, **k: (self.clear.read_reservation(seat.key), "")):
            claimed, why = self.clear.claim_clear(self.clear.reservation_path(seat.key), req["nonce"])
        self.assertIsNotNone(claimed)
        self.assertEqual(why, "")

    def test_compact_completion_wakes_the_existing_runner_event_input(self):
        seat, req = self.booking("claude")
        req["clear_claim"] = {"state": "sending", "command": "compact"}
        self.clear._write_reservation(req)
        self.pending("claude", req["sid"], seat.pane)
        root = peer_steward.peer_obligations.ObligationStore(self.tmp_root).root
        fd = peer_steward.shared_readiness.open_runner_wake(root)
        try:
            self.assertTrue(self.clear._finish(seat.key, req["nonce"], "compacted"))
            self.assertEqual(select.select([fd], [], [], 0)[0], [fd])
            self.assertEqual(os.read(fd, 1), b"\0")
        finally:
            os.close(fd)


class IdleCardRequestTest(_TmpRootMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        import session_tidy as st
        import session_tidy_clear as clear
        self.st, self.clear = st, clear
        import session_tidy_runner
        worker = mock.patch.object(session_tidy_runner, "_start_queued", side_effect=lambda item: item)
        worker.start()
        self.addCleanup(worker.stop)
        # This transport fixture has a known observed seat and no registered
        # work. Census completeness is exercised in session_tidy_idle.test.py.
        routes = mock.patch.object(clear, "_idle_route_reason", return_value="")
        routes.start()
        self.addCleanup(routes.stop)

    def booking(self, harness="claude", sid="sid-A", pane="w1:pX"):
        st, clear = self.st, self.clear
        seat = st.Seat("pane", st._digest("pane", pane), pane, harness, "")
        now = time.time()
        with st.seat_lock(seat.key):
            card = st.write_card(seat, harness, sid, "prior card", prompt_seq=0)
            clear._write_reservation({
                "schema": 1, "nonce": "idle-nonce", "status": "reserved", "created": now - 60,
                "deadline": now + 300, "seat": seat.as_dict(), "harness": harness,
                "sid": sid, "cwd": str(self.tmp_root), "card_generation": card["generation"],
                "prompt_seq": 0, "origin": "idle", "followup_kind": "status-only",
                "snapshot_state": "ready", "idle": {"identity": "idle-event", "due_at": now - 1,
                                                          "tokens": 200000, "min_tokens": 200000,
                                                          "compaction": clear.compaction_position(seat, harness, sid)}})
        return seat, clear.reservation_path(seat.key)

    def invoke(self, req, *, looks=None, prompt_reply=None):
        pane = req["seat"]["pane"]
        args = SimpleNamespace(request=str(self.clear.reservation_path(req["seat"]["key"])),
                               nonce=req["nonce"], target=pane)
        agent = {"pane": pane, "harness": req["harness"], "session_id": req["sid"]}
        result = {"accepted": "true"}

        def prompt(_target, text, **_kwargs):
            if prompt_reply:
                return prompt_reply(text)
            with mock.patch.object(self.st, "resolve_seat", return_value=self.seat_obj):
                self.st.run_hook(req["harness"], "prompt", req["sid"], cwd=req["cwd"], prompt_text=text)
            return 0, {}

        self.seat_obj = self.st.seat_from_dict(req["seat"])
        import session_tidy_idle
        with patch_split(peer_steward, "_herdr_missing", return_value=False), \
             mock.patch.object(session_tidy_idle, "_tokens_and_provider", return_value=(200000,"","")), \
             mock.patch.object(peer_steward, "_clear_look", side_effect=looks or [(None, agent, [])] * 3), \
             mock.patch.object(peer_steward, "_herdr_prompt", side_effect=prompt) as send, \
             mock.patch.object(peer_steward, "_record"), mock.patch("builtins.print") as output:
            rc = peer_steward.cmd_idle_card_request(args)
        return rc, output.call_args[0][0], send

    def test_busy_draft_and_question_never_type_an_idle_request_in_any_harness(self):
        for harness in ("claude", "codex", "opencode"):
            for reason in ("not-idle-working", "draft", "form-open"):
                with self.subTest(harness=harness, reason=reason):
                    seat, _path = self.booking(harness=harness, pane="idle:" + harness + reason)
                    req = self.clear.read_reservation(seat.key)
                    # A blocked look must return before the native writer or any claim.
                    rc, line, send = self.invoke(req, looks=[(reason, {}, [])])
                    send.assert_not_called()
                    self.assertNotEqual(rc, 0)
                    self.assertNotIn("idle_request", self.clear.read_reservation(seat.key))

    def test_compact_origin_request_sends_once_and_needs_the_exact_prompt_arrival_receipt(self):
        seat, path = self.booking()
        self.seat_obj = seat
        req = self.clear.read_reservation(seat.key)
        # Compact-origin main requests retain their exact native-arrival contract.
        req.update(origin="compact", compact={"identity": "compact-event",
            "card_request_required": True, "turn_end_observed": True})
        self.clear._write_reservation(req)
        with patch_split(peer_steward, "_herdr_missing", return_value=False), \
             mock.patch.object(peer_steward, "_clear_look", return_value=(None,
                 {"pane": seat.pane, "harness": "claude", "session_id": "sid-A"}, [])), \
             mock.patch.object(peer_steward, "_record"), mock.patch("builtins.print") as output, \
             mock.patch.object(peer_steward, "_herdr_prompt") as send:
            def prompt(_target, text, **_kwargs):
                with mock.patch.object(self.st, "resolve_seat", return_value=seat):
                    self.st.run_hook("claude", "prompt", "sid-A", cwd=req["cwd"], prompt_text=text)
                return 0, {}
            send.side_effect = prompt
            rc = peer_steward.cmd_idle_card_request(SimpleNamespace(request=str(path), nonce=req["nonce"],
                                                                      target=seat.pane))
        self.assertEqual(rc, 0)
        self.assertIn("accepted=true", output.call_args[0][0])
        send.assert_called_once()
        booking = self.clear.read_reservation(seat.key)
        self.assertEqual(booking["idle_request"]["state"], "sent")
        self.assertEqual(booking["idle_request"]["arrival"]["sid"], "sid-A")

    def test_idle_card_queues_once_without_main_prompt_or_arrival(self):
        import session_tidy_runner
        seat, path = self.booking()
        req = self.clear.read_reservation(seat.key)
        rc, line, send = self.invoke(req)
        self.assertEqual(rc, 0, line)
        send.assert_not_called()
        held = self.clear.read_reservation(seat.key)
        self.assertEqual(held["idle_request"]["source"], "memory-helper")
        self.assertEqual(held["idle_request"]["state"], "preparing")
        self.assertNotIn("arrival", held["idle_request"])
        item = session_tidy_runner.read_item(held["queue_id"])
        self.assertEqual((item["harness"], item["sid"]), (req["harness"], req["sid"]))
        rc, _line, send = self.invoke(req)
        self.assertNotEqual(rc, 0)
        send.assert_not_called()
        self.assertEqual(self.clear.read_reservation(seat.key)["queue_id"], item["id"])

    def test_draft_or_other_opencode_session_sends_nothing(self):
        seat, path = self.booking()
        req = self.clear.read_reservation(seat.key)
        blocked = ("draft", {"pane": seat.pane, "harness": "claude", "session_id": "sid-A"}, None)
        rc, line, sent = self.invoke(req, looks=[blocked])
        self.assertEqual((rc, line.split()[0]), (3, "accepted=queued"))
        sent.assert_not_called()
        self.assertNotIn("idle_request", self.clear.read_reservation(seat.key))

        op_seat, op_path = self.booking(harness="opencode", sid="op-sid", pane="w1:pO")
        op_req = self.clear.read_reservation(op_seat.key)
        wrong = (None, {"pane": op_seat.pane, "harness": "opencode", "session_id": "foreign"}, [])
        rc, line, sent = self.invoke(op_req, looks=[wrong])
        self.assertEqual((rc, line), (3, "accepted=skipped target=w1:pO harness=opencode session=op-sid reason=target-changed"))
        sent.assert_not_called()


class ContinueTest(_TmpRootMixin, unittest.TestCase):
    rows = ClearTest.rows

    def setUp(self):
        super().setUp()
        import session_tidy as st
        import session_tidy_clear as clear
        self.st, self.clear = st, clear

    def cleared(self, harness="claude", sid="sid-A", new="sid-B", pane="w1:pX",
                seq=0, receipt=False, window=120):
        st, clear = self.st, self.clear
        shutil.rmtree(st.state_root(), ignore_errors=True)
        seat = st.Seat("pane", st._digest("pane", pane), pane, harness, "")
        now = time.time()
        with st.seat_lock(seat.key):
            card = st.write_card(seat, harness, sid, "card body", prompt_seq=seq)
            if receipt:  # some prompt already took this card generation
                st._write_consumed(st.session_seat(seat, harness, sid),
                                   generation=card["generation"], receipts=[f"{harness}:{new}:0"])
            clear._write_reservation({
                "schema": 1, "nonce": "n0nce", "status": "cleared", "created": now - 30,
                "deadline": now + 570,
                "seat": {"kind": "pane", "key": seat.key, "pane": pane,
                         "harness": harness, "project_key": "",
                         "session": {"harness": harness, "sid": sid}},
                "harness": harness, "sid": sid, "cwd": str(self.tmp_root), "new_session": new,
                "card_generation": card["generation"], "prompt_seq": seq, "continue_off": False,
                "continued": {"state": "pending", "deadline": now + window}})
        self.seat_obj, self.path = seat, clear.reservation_path(seat.key)
        return seat

    def continue_cmd(self, nonce="n0nce"):
        printed = []
        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward, "_continue_look", return_value=None), \
             mock.patch("builtins.print", side_effect=lambda *a, **k: printed.append(" ".join(map(str, a)))):
            rc = peer_steward.main(["continue", self.seat_obj.pane, "--request", str(self.path),
                                    *(["--nonce", nonce] if nonce else [])])
        return rc, printed[-1] if printed else ""

    def booking(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    def test_claude_continue_types_once_into_the_idle_tui(self):
        self.cleared()
        guard = mock.Mock(return_value=(None, {"pid": 202}))
        with mock.patch.object(peer_steward, "_native_idle_prompt_guard", guard), \
             mock.patch.object(peer_steward, "_herdr_prompt", return_value=(0, {})) as send, \
             self.empty_codex_box():
            rc, line = self.continue_cmd()
        self.assertEqual(rc, 0, line)
        self.assertIn("continued=true", line)
        self.assertIn("verify=state-flip", line)
        send.assert_called_once()
        self.assertEqual(send.call_args.args, ("w1:pX", self.clear.CONTINUE_TEXT))
        self.assertEqual(guard.call_args_list[1].kwargs, {"expected_foreground": {"pid": 202}})
        ref = line.split("transfer_ref=", 1)[1].split()[0]
        row = peer_steward.peer_message._read_pending(ref)
        # Not pending: the new session's prompt hook must not deliver it a second time.
        self.assertEqual(row["state"], "queued")
        self.assertIsNone(peer_steward.peer_message.claim_pending_herdr(
            ref, {"harness": "claude", "session_id": "sid-B", "pane_id": "w1:pX"}))

    def rebook(self, nonce, **kw):
        """A later tidy of the same session: the same seat books again under a new nonce.

        Unlike ``cleared()``, the ledger keeps what the earlier tidy wrote."""
        booking = self.booking()
        card = self.st.write_card(self.seat_obj, booking["harness"], booking["sid"],
                                  "card body " + nonce, prompt_seq=booking["prompt_seq"])
        self.clear._write_reservation({
            **booking, "nonce": nonce, "card_generation": card["generation"],
            "continued": {"state": "pending", "deadline": time.time() + 120}, **kw})

    def test_claude_continue_types_on_every_tidy_of_the_same_session(self):
        # /compact keeps the session id, so two tidies differ by their booking alone.
        self.cleared(sid="sid-A", new="sid-A")
        refs = []
        with mock.patch.object(peer_steward, "_native_idle_prompt_guard",
                               return_value=(None, {"pid": 202})), \
             mock.patch.object(peer_steward, "_herdr_prompt", return_value=(0, {})) as send, \
             self.empty_codex_box():
            for nonce in ("n0nce", "n1nce"):
                if refs:
                    self.rebook(nonce)
                rc, line = self.continue_cmd(nonce)
                self.assertEqual(rc, 0, line)
                self.assertIn("continued=true", line)
                refs.append(line.split("transfer_ref=", 1)[1].split()[0])
        self.assertEqual(len(set(refs)), 2, refs)
        # The booking number never reaches the window: the same words are typed both times.
        self.assertEqual([call.args for call in send.call_args_list],
                         [("w1:pX", self.clear.CONTINUE_TEXT)] * 2)

    def test_claude_continue_of_one_booking_is_typed_once_however_often_it_is_asked(self):
        self.cleared(sid="sid-A", new="sid-A")
        with mock.patch.object(peer_steward, "_native_idle_prompt_guard",
                               return_value=(None, {"pid": 202})), \
             mock.patch.object(peer_steward, "_herdr_prompt", return_value=(0, {})) as send, \
             self.empty_codex_box():
            rc, line = self.continue_cmd()
            self.assertEqual(rc, 0, line)
            ref = line.split("transfer_ref=", 1)[1].split()[0]
            # The booking open again, with the ref still on it and with that binding lost.
            for bound in ({"transfer_ref": ref}, {}):
                self.rebook("n0nce", continued={"state": "pending", "deadline": time.time() + 120,
                                                **bound})
                rc, again = self.continue_cmd()
                self.assertEqual(rc, 3, again)
                self.assertIn("reason=peer-delivery-already-claimed", again)
                self.assertIn("transfer_ref=" + ref, again)
        send.assert_called_once()

    def prompt_hook(self, sid, text):
        """The session's own prompt hook, as Claude runs it, for one submitted ``text``."""
        said = []
        with mock.patch.object(self.st, "resolve_seat", return_value=self.seat_obj), \
             mock.patch("human_wait_state._ensure_producer"):      # no background reader left behind
            self.st.run_hook("claude", "prompt", sid, cwd=str(self.tmp_root), prompt_text=text,
                             emit=said.append, emit_human=said.append)
        return said

    @contextlib.contextmanager
    def typing(self, *, arrives="before", answer=(0, {})):
        """The idle TUI takes the continue; its prompt hook runs ``before`` or ``after`` the pane
        write returns its ``answer``, or never (None). ``after`` runs it on leaving."""
        def send(_pane, text, **_kwargs):
            if arrives == "before":
                self.prompt_hook("sid-A", text)
            return answer
        with mock.patch.object(peer_steward, "_native_idle_prompt_guard", return_value=(None, {"pid": 202})), \
             mock.patch.object(peer_steward, "_herdr_prompt", side_effect=send) as typed, \
             self.empty_codex_box():
            yield typed
        if arrives == "after":
            self.prompt_hook("sid-A", self.clear.CONTINUE_TEXT)

    def typed_continue(self, nonce="n0nce", **kw):
        """One booked continue typed into sid-A; (rc, its line, ref)."""
        pending = {"state": "pending", "kind": "continue", "deadline": time.time() + 120}
        if self.booking()["nonce"] == nonce:
            self.clear._write_reservation({**self.booking(), "continued": pending})
        else:
            self.rebook(nonce, continued=pending, prompt_seq=self.st.read_prompt_seq(
                self.st.session_seat(self.seat_obj, "claude", "sid-A")))
        with self.typing(**kw):
            rc, line = self.continue_cmd(nonce)
        return rc, line, line.split("transfer_ref=", 1)[1].split()[0]

    def test_claude_continue_row_closes_when_its_own_session_receives_it(self):
        peer = peer_steward.peer_message
        me = {"harness": "claude", "session_id": "sid-A", "pane_id": "w1:pX"}
        for arrives in ("before", "after"):
            with self.subTest(arrives=arrives):
                self.fresh(sid="sid-A", new="sid-A")
                rc, line, ref = self.typed_continue(arrives=arrives)
                self.assertEqual(rc, 0, line)
                self.assertIn("continued=true", line)
                row = peer._read_pending(ref)
                self.assertEqual((row["state"], row["rpc_claim"]), ("received", None))
                # No hand takes it again: hook or shell window, listing, Codex queue, OpenCode plugin.
                self.assertIsNone(peer.reserve_pending_herdr(ref, me, allow_hook_context_recovery=True))
                self.assertEqual(self.listed("claude", "sid-A"), [])
                self.assertEqual(peer.deliver_pending_codex(ref)["status"], "received")
                self.assertNotEqual(self.opencode_pending("sid-A", reserve=ref)[0], 0)
                self.assertEqual(peer._read_pending(ref)["state"], "received")

    def test_closing_the_claude_continue_row_says_nothing_to_its_session(self):
        # The sender is the receiver: neither the closing prompt nor any later boundary, an hour
        # on as well, may show the session a word about it, or write a receipt or a duty for it.
        peer = peer_steward.peer_message
        self.fresh(sid="sid-A", new="sid-A")
        with mock.patch.object(peer, "cmd_record", side_effect=AssertionError("ledger notice")):
            _rc, _line, ref = self.typed_continue(arrives=None)
            left_open = self.hook_context("sid-A")
            said = self.prompt_hook("sid-A", self.clear.CONTINUE_TEXT)
            self.assertEqual(peer._read_pending(ref)["state"], "received")
            self.assertFalse([text for text in said if ref[:8] in text or "peer-message" in text], said)
            self.assertEqual((left_open, self.hook_context("sid-A")), ("", ""))
            peer._save_pending(dict(peer._read_pending(ref), created=time.time() - 7200))
            self.assertEqual(self.hook_context("sid-A"), "")
        self.assertNotIn("sender_notice_at", peer._read_pending(ref))
        self.assertEqual(peer_steward._peer_status_rows("sid-A", "claude"), ([], 0))
        store = peer_steward.peer_obligations.ObligationStore()
        self.assertEqual([store.get(kind + ref) for kind in ("message-", "delay-")], [None, None])

    def test_a_closed_claude_continue_is_not_typed_again_and_does_not_hold_the_next_tidy(self):
        self.fresh(sid="sid-A", new="sid-A")
        _rc, _line, ref = self.typed_continue()
        self.assertEqual(peer_steward.peer_message._read_pending(ref)["state"], "received")
        # The booking open again, with the ref still on it and with that binding lost.
        for bound in ({"transfer_ref": ref}, {}):
            with self.subTest(bound=bool(bound)):
                self.rebook("n0nce", prompt_seq=1, continued={
                    "state": "pending", "kind": "continue", "deadline": time.time() + 120, **bound})
                with self.typing() as typed:
                    _rc, again = self.continue_cmd()
                typed.assert_not_called()
                self.assertIn("transfer_ref=" + ref, again)
        rc, line, later = self.typed_continue("n1nce")
        self.assertEqual(rc, 0, line)
        self.assertNotEqual(later, ref)
        self.assertEqual(peer_steward.peer_message._read_pending(later)["state"], "received")

    def test_only_a_typed_continue_closes_on_arrival(self):
        peer = peer_steward.peer_message
        # Not confirmed and never seen to arrive: as before.
        self.fresh(sid="sid-A", new="sid-A")
        rc, _line, ref = self.typed_continue(arrives=None, answer=(1, {"error": {"code": "timeout"}}))
        self.assertEqual((rc, peer._read_pending(ref)["state"]), (5, "unverified"))
        # Not typed yet: the person's own words do not close it, its carrier keeps it.
        self.fresh(sid="sid-A", new="sid-A")
        self.clear._write_reservation({**self.booking(), "continued": {
            "state": "pending", "kind": "continue", "deadline": time.time() + 120}})
        with mock.patch.object(peer_steward, "_native_idle_prompt_guard", return_value=("draft", None)), \
             mock.patch.object(peer_steward, "_herdr_prompt", side_effect=AssertionError("typed")), \
             self.empty_codex_box():
            _rc, line = self.continue_cmd()
        ref = line.split("transfer_ref=", 1)[1].split()[0]
        self.prompt_hook("sid-A", self.clear.CONTINUE_TEXT)
        self.assertEqual(peer._read_pending(ref)["state"], "pending")
        # Another session's prompt closes nothing.
        self.fresh(sid="sid-A", new="sid-A")
        _rc, _line, ref = self.typed_continue(arrives=None)
        self.prompt_hook("sid-Z", self.clear.CONTINUE_TEXT)
        self.assertEqual(peer._read_pending(ref)["state"], "queued")

    def test_a_closed_claude_continue_goes_with_the_seven_day_history(self):
        peer = peer_steward.peer_message
        self.fresh(sid="sid-A", new="sid-A")
        _rc, _line, ref = self.typed_continue()
        path, day = peer._pending_path(ref), 86400
        for days, kept in ((6.9, True), (7.1, False)):
            peer_steward._prune_received_peer_history(now=time.time() + days * day)
            self.assertEqual(path.exists(), kept, days)

    def test_codex_and_opencode_continue_get_a_ref_of_their_own_on_every_tidy(self):
        for harness in ("codex", "opencode"):
            with self.subTest(harness=harness):
                self.cleared(harness=harness, sid="sid-A", new="sid-A")
                queue = mock.Mock(return_value={"status": "queued", "reason": "native-queue-accepted"})
                refs = []
                with mock.patch.object(peer_steward.peer_message, "deliver_pending_codex", queue), \
                     mock.patch.object(peer_steward, "_herdr_prompt",
                                       side_effect=AssertionError("continue PTY send")), \
                     self.empty_codex_box():
                    for nonce in ("n0nce", "n1nce"):
                        if refs:
                            self.rebook(nonce)
                        rc, line = self.continue_cmd(nonce)
                        self.assertEqual(rc, 3, line)
                        refs.append(line.split("transfer_ref=", 1)[1].split()[0])
                self.assertEqual(len(set(refs)), 2, refs)
                self.assertEqual([call.args for call in queue.call_args_list],
                                 [(ref,) for ref in refs] if harness == "codex" else [])
                for ref in refs:
                    row = peer_steward.peer_message._read_pending(ref)
                    # Both receivers build what they send from the stored row.
                    self.assertEqual(peer_steward.peer_message.pasted_text(row, strict=True),
                                     self.clear.CONTINUE_TEXT)

    def test_claude_continue_send_without_state_flip_is_never_retyped(self):
        self.cleared()
        with mock.patch.object(peer_steward, "_native_idle_prompt_guard",
                               return_value=(None, {"pid": 202})), \
             mock.patch.object(peer_steward, "_herdr_prompt",
                               return_value=(1, {"error": {"code": "timeout"}})), \
             self.empty_codex_box():
            rc, line = self.continue_cmd()
        self.assertEqual(rc, 5, line)
        self.assertIn("continued=unverified", line)
        ref = line.split("transfer_ref=", 1)[1].split()[0]
        self.assertEqual(peer_steward.peer_message._read_pending(ref)["state"], "unverified")

    def test_continue_keeps_exact_no_trailer_ref_pending_for_native_callback(self):
        self.cleared()
        refused = mock.patch.object(peer_steward, "_native_idle_prompt_guard",
                                    return_value=("draft", None))
        no_send = mock.patch.object(peer_steward, "_herdr_prompt",
                                    side_effect=AssertionError("continue PTY send"))
        with refused, no_send, self.empty_codex_box():
            rc, line = self.continue_cmd()
        self.assertEqual(rc, 3, line)
        self.assertIn("continued=queued", line)
        self.assertIn("reason=draft", line)
        ref = line.split("transfer_ref=", 1)[1].split()[0]
        row = peer_steward.peer_message._read_pending(ref)
        self.assertEqual((row["state"], row["text"], row["no_trailer"], row["receipt"]),
                         ("pending", self.clear.CONTINUE_TEXT, True, "session-tidy-continue"))
        self.assertEqual(row["to"], {"harness": "claude", "session_id": "sid-B",
                                     "name": None, "pane_id": "w1:pX"})
        claim_id = line.split("claim_id=", 1)[1].split()[0]
        self.assertTrue(self.clear._finish_continue(
            self.seat_obj.key, "n0nce", "queued", "awaiting-native-receiver",
            claim_id=claim_id, transfer_ref=ref))
        booked = self.booking()["continued"]
        self.assertEqual((booked["state"], booked["transfer_ref"]), ("pending", ref))
        with refused, no_send, self.empty_codex_box():
            second_rc, second = self.continue_cmd()
        self.assertEqual(second_rc, 3, second)
        self.assertIn("transfer_ref=" + ref, second)
        self.assertEqual(peer_steward.peer_message._read_pending(ref)["state"], "pending")

    # --- `/session-tidy 취소` and the continue's peer row (PR #1960, narrowed): the cancel ends the
    # booking only. Before a peer row exists the continue is not typed; once one exists (bound, or
    # still being bound) the row and the ledger stay as they are and the answer says it was handed. ---

    def hook_context(self, sid="sid-B"):
        """What the person's next prompt hook in the continuing Claude session would carry."""
        out = io.StringIO()
        peer_steward.peer_message.emit_peer_context({"harness": "claude", "session_id": sid},
                                                    "UserPromptSubmit", stream=out, native_delivery=True)
        return out.getvalue()

    def fresh(self, **kwargs):
        """``cleared`` with no peer row left from an earlier case (the fixture's text and endpoints
        repeat, so an earlier case's pending row would be this case's retry)."""
        shutil.rmtree(peer_steward.peer_message._pending_dir(), ignore_errors=True)
        return self.cleared(**kwargs)

    def caller(self):
        req = self.booking()
        return self.st.session_seat(self.seat_obj, req["harness"], req["sid"])

    def claim_row(self, claim_id):
        """The continue claim's last ledger row in the continuing session's ledger."""
        req = self.booking()
        seat = self.st.session_seat(self.seat_obj, req["harness"], req["new_session"])
        return self.st.tidy_claim_by_id(seat, claim_id)

    def listed(self, harness, sid):
        return [row["ref"] for row in peer_steward.peer_message.pending_messages(
            {"harness": harness, "session_id": sid})]

    def opencode_pending(self, sid, **fields):
        """One ``peer-message.py pending`` call of OpenCode's idle plugin; (rc, printed JSON)."""
        from dispatch_contract import process_start_ticks
        args = {"to_harness": "opencode", "to_session_id": sid, "received": None, "claim": None,
                "queued": None, "resuming": None, "reserve": None, "begin_write": None,
                "release_reservation": None, "claim_pid": str(os.getpid()),
                "claim_start": process_start_ticks(os.getpid()), "claim_token": None, "message_id": None}
        printed = []
        with mock.patch("builtins.print", side_effect=lambda *a, **k: printed.append(a[0])):
            rc = peer_steward.peer_message.cmd_pending(SimpleNamespace(**{**args, **fields}))
        return rc, (json.loads(printed[-1]) if rc == 0 and printed else None)

    def handed(self, harness, sid, ref):
        """Whether the carrier of ``harness`` hands ``ref`` to session ``sid`` now, by its own path:
        Claude's prompt hook, the Codex queue's add (``before_add``), OpenCode's idle
        ``--reserve`` then ``--begin-write``. Nothing is typed; the native send is faked."""
        peer = peer_steward.peer_message
        if harness == "claude":
            self.hook_context(sid)
            return peer._read_pending(ref)["state"] != "pending"
        if harness == "codex":
            import codex_queue_delivery as queue
            added = []

            def send(*_args, **kwargs):
                kwargs["before_add"]()
                added.append(kwargs["client_message_id"])
                return {"status": "queued"}
            with mock.patch.object(queue, "send_at_least_once", side_effect=send):
                peer.deliver_pending_codex(ref, _promote_prior=False)
            return added == ["delivery-peer-" + ref]
        rc, reserved = self.opencode_pending(sid, reserve=ref)
        if rc:
            return False
        rc, _begun = self.opencode_pending(sid, begin_write=ref, claim_token=reserved["rpc_claim"]["token"])
        return rc == 0

    def handed_continue(self, harness):
        """A continue handed to its session's carrier and waiting there (``pending`` + ref): the
        steward bound its row and the carrier has not taken it yet. Returns (ref, claim id)."""
        self.fresh(harness=harness, sid="old-sid", new="new-sid")
        queued = {"status": "queued", "reason": "native-queue-behind-active-turn"}
        with mock.patch.object(peer_steward.peer_message, "deliver_pending_codex", return_value=queued), \
             mock.patch.object(peer_steward, "_native_idle_prompt_guard",
                               return_value=("target-state-changed", None)), \
             mock.patch.object(peer_steward, "_herdr_prompt", side_effect=AssertionError("continue PTY send")), \
             self.empty_codex_box():
            rc, line = self.continue_cmd()
        self.assertIn("continued=queued", line)
        ref = line.split("transfer_ref=", 1)[1].split()[0]
        claim_id = line.split("claim_id=", 1)[1].split()[0]
        self.assertTrue(self.clear._finish_continue(self.seat_obj.key, "n0nce", "queued", "waiting",
                                                    claim_id=claim_id, transfer_ref=ref))
        self.assertEqual(self.booking()["continued"]["transfer_ref"], ref)
        self.assertEqual(self.listed(harness, "new-sid"), [ref])
        return ref, claim_id

    def assert_never_asked_again(self):
        self.assertEqual(self.clear._continue(self.seat_obj.key, "n0nce",
                                              lambda *_a: self.fail("asked again after the cancel"),
                                              sleep=lambda _s: None, ask_again=True), "cleared")

    def test_a_cancel_before_the_continue_has_a_peer_row_types_nothing(self):
        # The box held writing before the claim: the continue waits with no claim and no row. The
        # cancel ends it there; no row is ever prepared and nothing asks again.
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                self.fresh(harness=harness, sid="old-sid", new="new-sid")
                with mock.patch.object(peer_steward, "_herdr_prompt", side_effect=AssertionError("typed")), \
                     self.empty_codex_box("draft"):
                    rc, line = self.continue_cmd()
                self.assertEqual(rc, 3, line)
                self.assertIn("continued=queued", line)
                self.assertNotIn("transfer_ref=", line)
                self.assertEqual(self.booking()["continued"]["state"], "pending")
                self.assertEqual(self.clear.cancel_booking(self.caller()), "cancel=continue")
                held = self.booking()["continued"]
                self.assertEqual((held["state"], held["reason"]), ("skipped", "explicit-cancelled"))
                self.assertNotIn("transfer_ref", held)
                self.assert_never_asked_again()
                self.assertEqual(self.listed(harness, "new-sid"), [])

    def test_a_cancel_once_the_continue_row_is_bound_leaves_the_row_and_the_ledger_as_they_are(self):
        # Question Q2's default: a continue already handed to its session's carrier is not taken
        # back. The row, its delivery and the claim's ledger row are what they would be with no
        # cancel; the booking ends, so nothing asks again or prepares another row.
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                ref, claim_id = self.handed_continue(harness)
                before = peer_steward.peer_message._read_pending(ref)
                self.assertEqual(self.clear.cancel_booking(self.caller()), "cancel=continue handed=native")
                held = self.booking()["continued"]
                self.assertEqual((held["state"], held["reason"], held["transfer_ref"]),
                                 ("skipped", "explicit-cancelled", ref))
                self.assertEqual(peer_steward.peer_message._read_pending(ref), before)
                self.assertEqual(self.claim_row(claim_id)["state"], "sending")
                self.assert_never_asked_again()
                self.assertEqual(self.listed(harness, "new-sid"), [ref])
                self.assertTrue(self.handed(harness, "new-sid", ref))

    def test_a_cancel_while_the_steward_prepares_the_row_answers_handed(self):
        # The gap a booking-only cancel cannot see: after the steward's claim, the row may already be
        # prepared before its ref is bound. A claim a pane steward holds is answered as handed; the
        # bind then fails and the row stays with its carrier, its claim's ledger row `sending`.
        peer = peer_steward.peer_message
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                self.fresh(harness=harness, sid="old-sid", new="new-sid")
                real, answers = peer.prepare_peer_message, []

                def cancel_then_prepare(*args, **kwargs):
                    answers.append(self.clear.cancel_booking(self.caller()))
                    return real(*args, **kwargs)
                with mock.patch.object(peer, "prepare_peer_message", side_effect=cancel_then_prepare), \
                     mock.patch.object(peer, "deliver_pending_codex",
                                       side_effect=AssertionError("queued after the cancel")), \
                     mock.patch.object(peer_steward, "_native_idle_prompt_guard",
                                       side_effect=AssertionError("typed after the cancel")), \
                     self.empty_codex_box():
                    rc, line = self.continue_cmd()
                self.assertEqual(answers, ["cancel=continue handed=native"])
                self.assertIn("continued=skipped", line)
                self.assertIn("reason=continue-claim-changed", line)
                ref = line.split("transfer_ref=", 1)[1].split()[0]
                claim_id = line.split("claim_id=", 1)[1].split()[0]
                held = self.booking()["continued"]
                self.assertEqual((held["state"], held["reason"]), ("skipped", "explicit-cancelled"))
                self.assertNotIn("transfer_ref", held)
                self.assertEqual(self.claim_row(claim_id)["state"], "sending")
                self.assert_never_asked_again()
                self.assertEqual(self.listed(harness, "new-sid"), [ref])
                self.assertTrue(self.handed(harness, "new-sid", ref))

    def empty_codex_box(self, screen_reason=None, *, reads=None):
        """The pane reads as an idle Codex screen whose input box is empty (or ``screen_reason``)."""
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.object(
            peer_steward, "_read_screen_reason",
            side_effect=lambda target: (reads.append(target) or ([[]], "")) if reads is not None else ([[]], "")))
        stack.enter_context(mock.patch.object(peer_steward, "_screen_ready", return_value=screen_reason))
        return stack

    def test_codex_and_opencode_continue_do_not_start_a_turn_over_what_the_person_is_writing(self):
        for harness, reason in itertools.product(("codex", "opencode"), ("draft", "draft-unknown", "form-open")):
            with self.subTest(harness=harness, reason=reason):
                self.cleared(harness=harness, sid="old-thread", new="new-thread")
                queue = mock.Mock(side_effect=AssertionError("queue delivery over a draft"))
                reads = []
                with mock.patch.object(peer_steward.peer_message, "deliver_pending_codex", queue), \
                     self.empty_codex_box(reason, reads=reads):
                    rc, line = self.continue_cmd()
                self.assertEqual(rc, 3, line)
                self.assertIn("continued=queued", line)
                self.assertIn("reason=" + reason, line)
                self.assertNotIn("transfer_ref=", line)                  # nothing was bound to the queue
                held = self.booking()["continued"]
                self.assertEqual(held["state"], "pending")               # the helper asks again
                self.assertNotIn("transfer_ref", held)
                self.assertEqual(len(reads), 1)

    def test_codex_and_opencode_continue_see_a_draft_that_appeared_after_the_claim_and_release_it(self):
        for harness in ("codex", "opencode"):
            with self.subTest(harness=harness):
                self.cleared(harness=harness, sid="old-thread", new="new-thread")
                answers = iter([None, "draft"])
                with mock.patch.object(peer_steward.peer_message, "deliver_pending_codex",
                                       side_effect=AssertionError("queue delivery over a draft")), \
                     mock.patch.object(peer_steward, "_continue_composer_reason",
                                       side_effect=lambda _t, *_a: next(answers)):
                    rc, line = self.continue_cmd()
                self.assertEqual((rc, "continued=queued" in line, "reason=draft" in line),
                                 (3, True, True), line)
                held = self.booking()["continued"]
                self.assertEqual(held["state"], "pending")               # claim released, not sent
                self.assertNotIn("transfer_ref", held)

    def test_codex_helper_asks_again_with_the_real_command_after_a_busy_ask_and_sends_once(self):
        # One ask looks 12 times (~18 s) and finds the session working; the helper's next ask
        # (the real ``continue`` command, claim and queue included) finds it idle and sends.
        self.cleared(harness="codex", sid="old-thread", new="new-thread")
        looks = iter(["not-idle-working"] * peer_steward._CONTINUE_LOOK_ROUNDS + [None] * 20)
        asks, slept = [], []

        def ask(path, nonce, pane):
            printed = []
            with mock.patch("builtins.print", side_effect=lambda *a, **k: printed.append(" ".join(map(str, a)))):
                peer_steward.main(["continue", pane, "--request", str(path), "--nonce", nonce])
            line = printed[-1]
            asks.append(line)
            return dict(part.partition("=")[::2] for part in line.split())
        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward, "_continue_look", side_effect=lambda *_a: next(looks)), \
             mock.patch.object(peer_steward, "_run_herdr_wait"), \
             mock.patch.object(peer_steward.peer_message, "deliver_pending_codex",
                               return_value={"status": "received", "reason": "exact-native-history"}) as sent, \
             self.empty_codex_box():
            outcome = self.clear._continue(self.seat_obj.key, "n0nce", ask, sleep=slept.append,
                                           ask_again=True)
        self.assertEqual(outcome, "continued")
        self.assertEqual(len(asks), 2, asks)
        self.assertIn("continued=queued", asks[0])
        self.assertIn("reason=not-idle-working", asks[0])
        self.assertIn("continued=true", asks[1])
        self.assertEqual(slept, [self.clear.COMPACT_POLL_SEC])
        sent.assert_called_once()
        self.assertEqual(self.booking()["continued"]["state"], "sent")

    def test_claude_and_opencode_helper_ask_again_with_the_real_command_after_a_busy_ask(self):
        # The same busy first ask on the other two harnesses: the helper's next ask finds the session
        # idle and goes the harness's own way (Claude types into its empty prompt, OpenCode hands the
        # ref to its idle plugin), once.
        for harness in ("claude", "opencode"):
            with self.subTest(harness=harness):
                self.cleared(harness=harness, sid="old-sid", new="new-sid")
                looks = iter(["not-idle-working"] * peer_steward._CONTINUE_LOOK_ROUNDS + [None] * 20)
                asks, slept = [], []

                def ask(path, nonce, pane):
                    printed = []
                    with mock.patch("builtins.print",
                                    side_effect=lambda *a, **k: printed.append(" ".join(map(str, a)))):
                        peer_steward.main(["continue", pane, "--request", str(path), "--nonce", nonce])
                    asks.append(printed[-1])
                    return dict(part.partition("=")[::2] for part in printed[-1].split())
                typed = mock.Mock(return_value=(0, {}))
                with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
                     mock.patch.object(peer_steward, "_continue_look", side_effect=lambda *_a: next(looks)), \
                     mock.patch.object(peer_steward, "_run_herdr_wait"), \
                     mock.patch.object(peer_steward, "_native_idle_prompt_guard",
                                       return_value=(None, {"pid": 202})), \
                     mock.patch.object(peer_steward, "_herdr_prompt", typed), \
                     self.empty_codex_box():
                    outcome = self.clear._continue(self.seat_obj.key, "n0nce", ask, sleep=slept.append,
                                                   ask_again=True)
                self.assertEqual(len(asks), 2, asks)
                self.assertIn("reason=not-idle-working", asks[0])
                self.assertEqual(slept, [self.clear.COMPACT_POLL_SEC])
                held = self.booking()["continued"]
                if harness == "claude":
                    self.assertEqual((outcome, held["state"]), ("continued", "sent"))
                    typed.assert_called_once()
                else:
                    self.assertIn("reason=awaiting-native-receiver", asks[1])
                    self.assertEqual((outcome, held["state"]), ("cleared", "pending"))
                    self.assertTrue(held["transfer_ref"])
                    typed.assert_not_called()

    def test_the_same_busy_ask_from_the_hook_is_not_repeated(self):
        self.cleared(harness="codex", sid="old-thread", new="new-thread")
        asks = []

        def ask(path, nonce, pane):
            printed = []
            with mock.patch("builtins.print", side_effect=lambda *a, **k: printed.append(" ".join(map(str, a)))):
                peer_steward.main(["continue", pane, "--request", str(path), "--nonce", nonce])
            asks.append(printed[-1])
            return dict(part.partition("=")[::2] for part in printed[-1].split())
        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward, "_continue_look", return_value="not-idle-working"), \
             mock.patch.object(peer_steward, "_run_herdr_wait"):
            self.assertEqual(self.clear._continue(self.seat_obj.key, "n0nce", ask, sleep=lambda _s: None),
                             "cleared")
        self.assertEqual(len(asks), 1)
        self.assertEqual(self.booking()["continued"]["state"], "pending")

    def test_claude_continue_reads_the_box_before_the_claim_and_holds_a_draft_unbound(self):
        # RV-PR1780 (deferred 1): Claude read its box only after the ref was bound, so a draft left a
        # "pending with ref" continue the helper never asked again. Read before the claim, as
        # Codex and OpenCode do: nothing is bound, nothing typed, and the helper asks again.
        for reason in ("draft", "draft-unknown", "form-open"):
            with self.subTest(reason=reason):
                self.cleared()
                reads = []
                with mock.patch.object(peer_steward, "_native_idle_prompt_guard",
                                       side_effect=AssertionError("typing path over a draft")), \
                     mock.patch.object(peer_steward, "_herdr_prompt",
                                       side_effect=AssertionError("continue PTY send")), \
                     self.empty_codex_box(reason, reads=reads):
                    rc, line = self.continue_cmd()
                self.assertEqual(rc, 3, line)
                self.assertIn("continued=queued", line)
                self.assertIn("reason=" + reason, line)
                self.assertNotIn("transfer_ref=", line)
                self.assertNotIn("claim_id=", line)                     # no claim was taken
                held = self.booking()["continued"]
                self.assertEqual(held["state"], "pending")
                self.assertNotIn("transfer_ref", held)
                self.assertEqual(reads, ["w1:pX"])

    def test_claude_helper_asks_again_after_a_draft_and_types_the_continue_once(self):
        self.cleared()
        answers = iter(["draft", None, None])
        asks, slept = [], []

        def ask(path, nonce, pane):
            printed = []
            with mock.patch("builtins.print", side_effect=lambda *a, **k: printed.append(" ".join(map(str, a)))):
                peer_steward.main(["continue", pane, "--request", str(path), "--nonce", nonce])
            asks.append(printed[-1])
            return dict(part.partition("=")[::2] for part in printed[-1].split())
        typed = mock.Mock(return_value=(0, {}))
        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward, "_continue_look", return_value=None), \
             mock.patch.object(peer_steward, "_read_screen_reason", return_value=([[]], "")), \
             mock.patch.object(peer_steward, "_screen_ready", side_effect=lambda *_a: next(answers)), \
             mock.patch.object(peer_steward, "_native_idle_prompt_guard", return_value=(None, {"pid": 202})), \
             mock.patch.object(peer_steward, "_herdr_prompt", typed):
            outcome = self.clear._continue(self.seat_obj.key, "n0nce", ask, sleep=slept.append,
                                           ask_again=True)
        self.assertEqual(outcome, "continued")
        self.assertEqual(len(asks), 2, asks)
        self.assertIn("reason=draft", asks[0])
        self.assertNotIn("transfer_ref=", asks[0])
        self.assertIn("continued=true", asks[1])
        self.assertEqual(slept, [self.clear.CONTINUE_INPUT_RETRY_SEC])
        typed.assert_called_once()
        self.assertEqual(self.booking()["continued"]["state"], "sent")

    def test_codex_continue_uses_exact_queue_and_receipt_settles_same_booking(self):
        self.cleared(harness="codex", sid="old-thread", new="new-thread")
        observed = []
        with mock.patch.object(peer_steward.peer_message, "deliver_pending_codex",
                               side_effect=lambda ref: observed.append(ref)
                               or {"status": "queued", "reason": "native-queue-accepted"}), \
             mock.patch.object(peer_steward, "_herdr_prompt", side_effect=AssertionError("continue PTY send")), \
             self.empty_codex_box():
            rc, line = self.continue_cmd()
        self.assertEqual(rc, 3, line)
        ref = line.split("transfer_ref=", 1)[1].split()[0]
        self.assertEqual(observed, [ref])
        row = peer_steward.peer_message._read_pending(ref)
        self.assertEqual((row["to"]["session_id"], row["text"], row["no_trailer"]),
                         ("new-thread", self.clear.CONTINUE_TEXT, True))
        claim_id = line.split("claim_id=", 1)[1].split()[0]
        self.assertTrue(self.clear._finish_continue(
            self.seat_obj.key, "n0nce", "queued", "native-queue-accepted",
            claim_id=claim_id, transfer_ref=ref))

        def consumed(ref_arg):
            with peer_steward.peer_message.pending_lock(ref_arg):
                current = peer_steward.peer_message._read_pending(ref_arg)
                peer_steward.peer_message._save_pending(dict(
                    current, state="received", text=None, receipt="exact-native-history"))
            return {"status": "received", "reason": "exact-native-history"}

        with mock.patch.object(peer_steward.peer_message, "deliver_pending_codex", side_effect=consumed), \
             self.empty_codex_box():
            rc, line = self.continue_cmd()
        self.assertEqual(rc, 0, line)
        self.assertIn("verify=exact-native-history", line)
        self.assertEqual(self.booking()["continued"]["state"], "sending")
        claim_id = line.split("claim_id=", 1)[1].split()[0]
        self.assertTrue(self.clear._finish_continue(
            self.seat_obj.key, "n0nce", "true", "", claim_id=claim_id, transfer_ref=ref))
        self.assertEqual(self.booking()["continued"]["state"], "sent")

    def test_continue_claim_token_prevents_stale_queue_from_rewinding_newer_attempt(self):
        self.cleared()
        first, reason = self.clear.claim_continue(self.path, "n0nce")
        self.assertEqual(reason, "")
        self.assertTrue(self.clear.release_unsent_continue(first))
        second, reason = self.clear.claim_continue(self.path, "n0nce")
        self.assertEqual(reason, "")
        old_id = first["continued"]["claim_id"]
        new_id = second["continued"]["claim_id"]
        self.assertNotEqual(old_id, new_id)
        self.assertFalse(self.clear._finish_continue(
            self.seat_obj.key, "n0nce", "queued", "late", claim_id=old_id,
            transfer_ref="1" * 32))
        self.assertEqual(self.booking()["continued"]["claim_id"], new_id)
        self.assertTrue(self.clear._finish_continue(
            self.seat_obj.key, "n0nce", "queued", "native-pending", claim_id=new_id,
            transfer_ref="2" * 32))
        self.assertEqual(self.booking()["continued"]["transfer_ref"], "2" * 32)
        self.assertEqual(self.booking()["continued"]["state"], "pending")

    def test_continue_needs_no_start_receipt_and_stops_only_for_a_taken_card(self):
        # Claude's SessionStart renders no card (2026-11-10: a tidy clear waited for a start
        # receipt that never comes and the person had to type).
        for harness in ("claude", "codex", "opencode"):
            for receipt, expected in ((False, None), (True, "card-taken")):
                with self.subTest(harness=harness, receipt=receipt):
                    self.cleared(harness=harness, receipt=receipt)
                    self.assertEqual(peer_steward._continue_card_reason(self.booking()), expected)

    def test_a_taken_card_ends_the_continue_even_while_the_session_works(self):
        # RV-PR1487-R2: the look answered not-idle-working first, and the booking stayed pending.
        self.cleared(harness="codex", receipt=True)
        ident = {"harness": "codex", "session_id": "sid-B", "pane": self.seat_obj.pane, "name": "child"}
        with mock.patch.object(peer_steward, "_retire_target", return_value=("working", ident, 0, None)):
            self.assertEqual(peer_steward._continue_look(self.seat_obj.pane, self.booking()), "card-taken")
        self.cleared(harness="codex")
        with mock.patch.object(peer_steward, "_retire_target", return_value=("working", ident, 0, None)):
            self.assertEqual(peer_steward._continue_look(self.seat_obj.pane, self.booking()),
                             "not-idle-working")

    def test_turn_end_settles_a_continue_that_will_never_be_sent(self):
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness, case="card-taken"):
                self.cleared(harness=harness, receipt=True)
                self.assertEqual(self.clear.settle_unsent_continue(harness, "sid-B"), 1)
                held = self.booking()["continued"]
                self.assertEqual((held["state"], held["reason"]), ("skipped", "card-taken"))
            with self.subTest(harness=harness, case="still-due"):
                self.cleared(harness=harness)
                self.assertEqual(self.clear.settle_unsent_continue(harness, "sid-B"), 0)
                self.assertEqual(self.booking()["continued"]["state"], "pending")
            with self.subTest(harness=harness, case="expired"):
                self.cleared(harness=harness, window=-1)
                self.assertEqual(self.clear.settle_unsent_continue(harness, "sid-B"), 1)
                held = self.booking()["continued"]
                self.assertEqual((held["state"], held["reason"]), ("skipped", "expired"))
        self.cleared(harness="codex", receipt=True)
        self.assertEqual(self.clear.settle_unsent_continue("codex", "other-sid"), 0)
        req = self.booking()
        req["continued"]["transfer_ref"] = "a" * 32       # a queued native ref settles by its receipt
        self.clear._write_reservation(req)
        self.assertEqual(self.clear.settle_unsent_continue("codex", "sid-B"), 0)
        self.assertEqual(self.booking()["continued"]["state"], "pending")

    def test_a_ref_bound_after_the_unsent_read_is_left_to_its_receipt(self):
        # Review [7b] R3 §2: the settler reads a ref-less pending continue, then the
        # ordinary controller queues it (claim, peer ref, bind) and the card is taken.
        self.cleared(harness="codex", sid="sid-A", new="sid-A", receipt=False)
        original, refs = self.clear.continue_card_reason, []

        def queue_and_consume(req):
            claim, why = self.clear.claim_continue(self.path, "n0nce")
            self.assertTrue(claim, why)
            peer = peer_steward.peer_message
            _text, ref = peer.prepare_peer_message(
                "이어서해", {"harness": "codex", "session_id": "sid-A", "name": "fixture"},
                {"harness": "codex", "session_id": "sid-A", "name": None, "pane_id": self.seat_obj.pane},
                defer=True, with_trailer=False, receipt="session-tidy-continue")
            self.assertTrue(self.clear.bind_continue_transfer(claim, ref))
            self.assertTrue(self.clear._finish_continue(
                self.seat_obj.key, "n0nce", "queued", "native-queue-accepted",
                claim_id=claim["continued"]["claim_id"], transfer_ref=ref))
            seat = self.st.session_seat(self.seat_obj, "codex", "sid-A")
            card = self.st.read_latest_card(seat)
            self.st._write_consumed(seat, generation=card["generation"], receipts=["codex:sid-A:0"])
            refs.append(ref)
            return original(req)

        with mock.patch.object(self.clear, "continue_card_reason", side_effect=queue_and_consume):
            self.assertEqual(self.clear.settle_unsent_continue("codex", "sid-A"), 0)
        held = self.booking()["continued"]
        self.assertEqual((held["state"], held["transfer_ref"]), ("pending", refs[0]))
        self.assertEqual(peer_steward.peer_message._read_pending(refs[0])["state"], "pending")

    def test_continue_requires_exact_new_sid_and_idle_without_screen_reads(self):
        self.cleared()
        req = self.booking()
        info = {"pane_id": self.seat_obj.pane, "shell_pid": 101,
                "foreground_process_group_id": 202,
                "foreground_processes": [{"pid": 202, "argv": ["claude"]}]}
        for sid, native_sid, state, expected in (("sid-B", "sid-B", "idle", None),
                                                 ("sid-B", "old-sid", "idle", "target-changed"),
                                                 ("sid-B", "sid-B", "blocked", "not-idle-blocked")):
            ident = {"harness": "claude", "session_id": sid, "pane": self.seat_obj.pane, "name": "child"}
            with self.subTest(sid=sid, state=state), \
                 mock.patch.object(peer_steward, "_retire_target",
                                   return_value=(state, ident, 0, None)), \
                 mock.patch.object(peer_steward, "_retire_pane_info", return_value=info), \
                 mock.patch.object(peer_steward, "_continue_native_session", return_value=native_sid), \
                 mock.patch.object(peer_steward, "_pane_readiness",
                                   return_value=type("Ready", (), {"state": "ready", "reason": ""})()), \
                 mock.patch.object(peer_steward, "_read_screen", side_effect=AssertionError("composer read")):
                self.assertEqual(peer_steward._continue_look(self.seat_obj.pane, req), expected)

    def test_continue_is_not_held_back_by_the_sessions_own_dispatched_work(self):
        self.cleared()
        req = self.booking()
        info = {"pane_id": self.seat_obj.pane, "shell_pid": 101,
                "foreground_process_group_id": 202,
                "foreground_processes": [{"pid": 202, "argv": ["claude"]}]}
        ident = {"harness": "claude", "session_id": "sid-B", "pane": self.seat_obj.pane, "name": "sup"}

        def readiness(*_a, purpose="completion", **_k):
            # A supervisor whose owners still run: pending for completion, ready for input.
            state, reason = (("ready", "native-turn-ready") if purpose == "input"
                             else ("pending", "bound-registered-work-pending"))
            return type("Readiness", (), {"state": state, "reason": reason})()

        with mock.patch.object(peer_steward, "_retire_target",
                               return_value=("idle", ident, 0, None)), \
             mock.patch.object(peer_steward, "_retire_pane_info", return_value=info), \
             mock.patch.object(peer_steward, "_continue_native_session", return_value="sid-B"), \
             mock.patch.object(peer_steward, "_pane_readiness", side_effect=readiness):
            self.assertIsNone(peer_steward._continue_look(self.seat_obj.pane, req))

    def test_user_prompt_card_handoff_and_expiry_still_stop_continue(self):
        def bump(seat):
            with self.st.seat_lock(seat.key):
                self.st.bump_prompt_seq(seat, "claude", "sid-B", time.time())

        def rewrite(seat):
            with self.st.seat_lock(seat.key):
                self.st.write_card(seat, "claude", self.booking()["sid"], "new card")

        def expired(_seat):
            data = self.booking()
            data["continued"]["deadline"] = time.time() - 1
            self.path.write_text(json.dumps(data), encoding="utf-8")

        for change, reason in ((bump, "new-input"), (rewrite, "card-changed"),
                               (lambda seat: self.st.mark_card_handed_off(
                                   self.st.session_seat(seat, "claude", self.booking()["sid"])),
                                "handed-off"), (expired, "expired")):
            with self.subTest(reason=reason):
                change(self.cleared())
                with mock.patch.object(peer_steward, "_herdr_prompt",
                                       side_effect=AssertionError("continued an invalid booking")):
                    rc, line = self.continue_cmd()
                self.assertEqual(rc, 3, line)
                self.assertIn("reason=" + reason, line)
                self.assertFalse(self.booking().get("continued", {}).get("transfer_ref"))

    def test_unproven_new_session_is_relooked_then_ends_with_a_notice(self):
        """2026-11-10 wB:pBA: a session-shell window whose helper could not prove the new
        session left a silent pending continue (``queued`` without a sender) until it expired."""
        looks = []

        def look(_target, req):
            looks.append(req.get("new_session"))
            return "new-session-unknown"
        self.cleared()
        printed = []
        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward, "_continue_look", side_effect=look), \
             mock.patch.object(peer_steward, "_herdr_prompt",
                               side_effect=AssertionError("typed into an unproven session")), \
             mock.patch("builtins.print", side_effect=lambda *a, **k: printed.append(" ".join(map(str, a)))):
            rc = peer_steward.main(["continue", self.seat_obj.pane, "--request", str(self.path),
                                    "--nonce", "n0nce"])
        self.assertEqual(len(looks), peer_steward._CONTINUE_LOOK_ROUNDS)
        self.assertEqual(rc, 3, printed)
        self.assertIn("continued=skipped", printed[-1])
        self.assertIn("reason=new-session-unknown", printed[-1])

    def test_failed_continue_shows_its_line_on_the_booked_herdr_without_input(self):
        """2026-11-10: the skipped line reached the person only with their next input (~55 min)."""
        self.cleared()
        data = self.booking()
        data["herdr_transport"] = {"socket_path": "/run/herdr/booked.sock"}
        self.path.write_text(json.dumps(data), encoding="utf-8")
        shown = subprocess.CompletedProcess([], 0, stdout='{"result":{"shown":true,"type":"notification_show"}}')
        with mock.patch.object(self.clear.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(self.clear.subprocess, "run", return_value=shown) as run:
            self.assertTrue(self.clear._finish_continue(self.seat_obj.key, "n0nce", "skipped",
                                                        "new-session-unknown"))
        argv = run.call_args.args[0]
        self.assertEqual(argv[:4], ["/usr/bin/herdr", "notification", "show", "Hearting"])
        self.assertIn(self.clear.CONTINUE_TEXT, argv[-1])
        self.assertEqual(run.call_args.kwargs["env"]["HERDR_SOCKET_PATH"], "/run/herdr/booked.sock")
        self.assertEqual(self.booking()["continued"]["state"], "skipped")
        # A booking without its Herdr endpoint (tmux, native) keeps only the seat notice.
        self.cleared()
        with mock.patch.object(self.clear.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(self.clear.subprocess, "run") as run:
            self.clear._finish_continue(self.seat_obj.key, "n0nce", "skipped", "new-session-unknown")
        run.assert_not_called()

    def test_disabled_herdr_toast_is_not_shown_and_the_line_waits_on_screen(self):
        """#1466 review P2: Herdr's default answers ``shown:false / disabled`` with exit 0.

        That call shows nothing; the cleared window's new session still has the line on
        its own display (shell panel, Claude status line) before anyone types.
        """
        st = self.st
        self.cleared()
        disabled = subprocess.CompletedProcess(
            [], 0, stdout='{"result":{"reason":"disabled","shown":false,"type":"notification_show"}}')
        req = {**self.booking(), "herdr_transport": {"socket_path": "/run/herdr/booked.sock"}}
        with mock.patch.object(self.clear.shutil, "which", return_value="/usr/bin/herdr"):
            with mock.patch.object(self.clear.subprocess, "run", return_value=disabled):
                self.assertFalse(self.clear._show_on_herdr(req, "line"))
            with mock.patch.object(self.clear.subprocess, "run",
                                   return_value=subprocess.CompletedProcess([], 0, stdout="")):
                self.assertFalse(self.clear._show_on_herdr(req, "line"))
            with mock.patch.object(self.clear.subprocess, "run",
                                   return_value=subprocess.CompletedProcess([], 1, stdout="")):
                self.assertFalse(self.clear._show_on_herdr(req, "line"))
        # The new session started after the clear (its start hook records the edge).
        seat = self.seat_obj
        now = st.now_epoch()
        with st.session_state_lock(st.session_seat(seat, "claude", "sid-B")):
            st.record_event(seat, "claude", "sid-B", "start", source="clear", now=now)
            st._append_ledger_entry(st.session_seat(seat, "claude", "sid-B"), {
                "ts": now + 0.001, "harness": "claude", "sid": "sid-B", "event": "handover",
                "from": {"harness": "claude", "sid": "sid-A"}, "source": "clear"})
        display = st.resolve_seat("claude", env={}, sid="sid-B")
        self.assertEqual(st.waiting_notice_display(display, "claude", "sid-B")[0], "")
        with mock.patch.object(self.clear.shutil, "which", return_value=None):
            self.assertTrue(self.clear._finish_continue(seat.key, "n0nce", "skipped", "expired"))
        text, paths = st.waiting_notice_display(display, "claude", "sid-B")
        self.assertIn(f'"{self.clear.CONTINUE_TEXT}"', text)
        self.assertTrue(any(Path(p).exists() for p in paths))
        # Painting it settles nothing: the next hook still gives the session the same line.
        self.assertEqual(st.waiting_notice_display(display, "claude", "sid-B")[0], text)
        # Claude outside the shell: the real status line (refreshInterval 60) prints it.
        repo = Path(__file__).resolve().parents[1]
        config = self.tmp_root / "claude-config"
        config.mkdir()
        env = {**os.environ, "AGENT_HOME": str(repo), "CLAUDE_CONFIG_DIR": str(config),
               "HOME": str(self.tmp_root), "HARNESS_CAPACITY_REFRESH_DISABLE": "1",
               "FLEET_TITLE_DISABLE": "1", "NO_COLOR": "1"}
        env.pop("HEARTING_SHELL_SOCKET", None)
        done = subprocess.run(["bash", str(repo / "adapters/claude/statusline.sh")],
                              input=json.dumps({"session_id": "sid-B", "cwd": str(self.tmp_root),
                                                "model": {"display_name": "Fixture"}}),
                              capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("⚠ " + text, done.stdout)

    def test_clear_not_sent_line_waits_on_the_same_sessions_display(self):
        """A skipped clear keeps the window; its line is painted for the same session."""
        st = self.st
        for harness in ("claude", "codex"):
            self.cleared(harness=harness)
            data = {**self.booking(), "status": "reserved", "new_session": None}
            data.pop("continued", None)
            self.path.write_text(json.dumps(data), encoding="utf-8")
            display = st.resolve_seat(harness, env={}, sid="sid-A")
            self.assertEqual(st.waiting_notice_display(display, harness, "sid-A")[0], "")
            self.assertTrue(self.clear._finish(self.seat_obj.key, "n0nce", "skipped", "draft-unknown"))
            text, _paths = st.waiting_notice_display(display, harness, "sid-A")
            self.assertIn(self.clear.COMPACT_COMMAND, text, harness)

    def test_unproven_new_session_proven_on_a_later_look_continues(self):
        answers = iter(["new-session-unknown", "new-session-unknown", None, None, None])
        self.cleared()
        guard = mock.Mock(return_value=(None, {"pid": 202}))
        printed = []
        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward, "_continue_look", side_effect=lambda *_a: next(answers)), \
             mock.patch.object(peer_steward, "_native_idle_prompt_guard", guard), \
             mock.patch.object(peer_steward, "_herdr_prompt", return_value=(0, {})) as send, \
             self.empty_codex_box(), \
             mock.patch("builtins.print", side_effect=lambda *a, **k: printed.append(" ".join(map(str, a)))):
            rc = peer_steward.main(["continue", self.seat_obj.pane, "--request", str(self.path),
                                    "--nonce", "n0nce"])
        self.assertEqual(rc, 0, printed)
        self.assertIn("continued=true", printed[-1])
        send.assert_called_once()

    def test_booking_without_its_new_session_stays_pending_for_the_first_hook(self):
        self.cleared(harness="codex", new="-")
        printed = []
        with mock.patch.object(peer_steward.shutil, "which", return_value="/usr/bin/herdr"), \
             mock.patch.object(peer_steward, "_continue_look", return_value="new-session-unknown"), \
             mock.patch("builtins.print", side_effect=lambda *a, **k: printed.append(" ".join(map(str, a)))):
            peer_steward.main(["continue", self.seat_obj.pane, "--request", str(self.path),
                               "--nonce", "n0nce"])
        self.assertIn("continued=queued", printed[-1])
        self.assertEqual(self.booking()["continued"]["state"], "pending")

    def test_herdr_missing_remains_a_typed_failure(self):
        self.cleared()
        printed = []
        with mock.patch.object(peer_steward.shutil, "which", return_value=None), \
             mock.patch("builtins.print", side_effect=lambda *a, **k: printed.append(" ".join(map(str, a)))):
            rc = peer_steward.main(["continue", self.seat_obj.pane, "--request", str(self.path)])
        self.assertEqual((rc, printed[-1]), (1, "continued=failed reason=herdr-not-found"))

if __name__ == "__main__":
    unittest.main()
