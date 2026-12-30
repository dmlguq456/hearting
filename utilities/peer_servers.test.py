#!/usr/bin/env python3
"""A peer message crosses to a session on another registered server and its answer comes back.

Each "server" is a private HOME with its own inventory, tags and records. ``ssh`` is a stand-in
on PATH that runs the given command in the named server's HOME, or fails the way ssh does."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import concurrent.futures
import json
import re
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ALICE, BOB = "a1a1a1a1-0000-4000-8000-000000000001", "b2b2b2b2-0000-4000-8000-000000000002"
CAROL = "c3c3c3c3-0000-4000-8000-000000000003"

SSH = r'''#!/usr/bin/env python3
import json, os, subprocess, sys, time
root, argv = os.environ["FAKE_ROOT"], sys.argv[1:]
with open(root + "/ssh.log", "a") as log:
    log.write(json.dumps(argv) + "\n")
name = argv[-2].split("@")[-1].split(".")[0]
way = json.load(open(root + "/ways.json")).get(os.environ["FAKE_SERVER"] + ">" + name, "open")
if way == "off":
    sys.stderr.write("ssh: connect to host %s port 22: Connection timed out\n" % name); sys.exit(255)
if way == "refused":
    sys.stderr.write("ssh: connect to host %s port 22: Connection refused\r\n" % name); sys.exit(255)
if way == "proxied":     # a system ssh_config that connects through a proxy command
    sys.stderr.write("sss_ssh_knownhostsproxy: connect to host %s port 22: Connection refused\n"
                     "Connection closed by UNKNOWN port 65535\r\n" % name); sys.exit(255)
if way == "silent":
    sys.stderr.write("Connection timed out during banner exchange\nConnection to UNKNOWN port 65535 timed out\n"); sys.exit(255)
if way == "nowhere":
    sys.stderr.write("ssh: Could not resolve hostname %s: Name or service not known\r\n" % name); sys.exit(255)
if way == "closed":
    sys.stderr.write("u@%s: Permission denied (publickey).\n" % name); sys.exit(255)
if way == "key":
    sys.stderr.write("Host key verification failed.\n"); sys.exit(255)
if way == "hang":
    time.sleep(60)
home = root + "/" + name
env = {"HOME": home, "PATH": os.environ["PATH"], "FAKE_ROOT": root, "FAKE_SERVER": name,
       "PYTHONPYCACHEPREFIX": os.environ["PYTHONPYCACHEPREFIX"], "HEARTING_TEST_ISOLATED": "1", "LANG": "C.UTF-8"}
if way == "half":        # the connection breaks off right after the first line of the answer
    call = subprocess.Popen(["sh", "-c", argv[-1]], env=env, stdout=subprocess.PIPE, text=True)
    sys.stdout.write(call.stdout.readline()); sys.stdout.flush()
    sys.stderr.write("client_loop: send disconnect: Broken pipe\r\n"); sys.exit(255)
done = subprocess.run(["sh", "-c", argv[-1]], env=env, stdout=subprocess.DEVNULL if way == "cut" else None)
if way == "cut":         # the command ran there; its answer never came back
    sys.stderr.write("client_loop: send disconnect: Broken pipe\r\n"); sys.exit(255)
sys.exit(done.returncode)
'''

# One server's `hearting run peer-steward …`: the real command over that server's session table.
HEARTING = r'''#!/usr/bin/env python3
import importlib.util, json, os, sys, time
sys.path.insert(0, "@UTIL@")
import peer_address, peer_obligations
home = os.environ["HOME"]
if os.path.exists(home + "/old"):
    sys.stderr.write("peer-steward: error: argument cmd: invalid choice: '__arrive'\n"); sys.exit(2)
live = json.load(open(home + "/live.json"))
peer_address.native_sessions = lambda: peer_address.NativeSessions(
    {"harness": h, "sid": s, "pid": 0, "binding": None,
     "env": {"TMUX_PANE": p, "TMUX": peer_address._tmux_default_socket() + ",1,0"} if p[0] == "%" else {"HERDR_PANE_ID": p}}
    for h, s, p, _n in live)
peer_address.presence = lambda h, s, **kw: "present" if any(r[:2] == [h, s] for r in live) else "absent"
peer_address._service_hosted = lambda pid: False
peer_address._registry_name = lambda h, s: next((r[3] for r in live if r[:2] == [h, s]), None)
peer_obligations.ensure_normal_runner = lambda *a, **k: False
spec = importlib.util.spec_from_file_location("steward", "@UTIL@/peer-steward.py")
steward = importlib.util.module_from_spec(spec); sys.modules["steward"] = steward; spec.loader.exec_module(steward)
steward._from_name = peer_address._registry_name
if os.path.exists(home + "/slow"):     # every window here takes half a minute to accept a message
    import session_shell
    def slow(*a, **k):
        time.sleep(30)
        return {"ok": False, "reason": "awaiting-exact-receiver-ref"}
    if open(home + "/slow").read() != "codex":
        steward._current_shell_binding = lambda h, s: ({"native_pid": 1, "native_start": "1", "sid": s, "harness": h}, None)
    session_shell.deliver_pending = steward.peer_message.deliver_pending_codex = slow
me = os.environ.get("FAKE_SESSION", ":").split(":")
steward._current_session_identity = lambda: (me[1], me[0] or "unknown")
argv = sys.argv[3:]
if argv[0] == "take":        # the receiving session's own hook boundary: shown, then exactly received
    who = {"harness": me[0], "session_id": me[1]}
    pm = steward.peer_message
    for row in list(pm._pending_rows(recipient=who)):
        print(json.dumps({"text": row["text"], "from": row["from"], "refs": row["refs"], "shown": pm.pasted_text(row),
                          "guide": pm.receiver_guidance(row["text"], who),
                          "origin": pm.prompt_origin(row["text"], *me)["name"]}))
        assert pm.receive_peer_message(row["text"], who) == 0
        assert pm._read_pending(row["ref"])["state"] == "received"
elif argv[0] == "hook":      # the same boundary as the harness's hook drives it
    steward.peer_message.emit_peer_context({"harness": me[0], "session_id": me[1]}, argv[1], native_delivery=True)
elif argv[0] == "overdue":   # one runner look at a message nobody took for an hour
    row = steward.peer_message._read_pending(argv[1])
    steward.peer_message._save_pending(dict(row, created=time.time() - 3700))
    for _ in range(2):
        steward._ensure_sender_delay_notice_if_due(steward.peer_message._read_pending(argv[1]))
elif argv[0] == "passes":    # the runner's own look at one message, four times over
    import peer_servers
    told, store = [], steward.peer_obligations.ObligationStore()
    peer_servers.tell_sender = lambda *a: told.append(a)
    steward._FLUSH_STUCK_HOURS, steward._pass_lifetime = 0, lambda *a: "live"
    for _ in range(4):
        steward._resume_message_obligation(store.get(steward._message_obligation_id(argv[1])), store)
    print(json.dumps({"told": len(told), "reason": store.get(steward._message_obligation_id(argv[1]))["observation"]["reason"]}))
elif argv[0] == "give-up":   # the state the runner leaves when it cancels a delivery
    store = steward.peer_obligations.ObligationStore()
    steward._end_closed_duty(store.get(steward._message_obligation_id(argv[1])), store)
elif argv[0] == "duty":
    print(json.dumps(steward.peer_obligations.ObligationStore().get(steward._message_obligation_id(argv[1]))))
elif argv[0] == "row":
    print(json.dumps(steward.peer_message._read_pending(argv[1])))
elif argv[0] == "work":     # registered work of this session: started ("open"), or ended and its notice kept for it
    import dispatch_contract as contract, dispatch_completion_join as join
    from harness_capabilities import parent_completion
    root = contract.resolve_dispatch_state_root(contract.resolve_agent_home())
    jobs, attempt, state = root / "jobs.log", argv[1], argv[2]
    os.umask(0o077)
    root.mkdir(parents=True, exist_ok=True)
    if not jobs.exists() or attempt not in jobs.read_text():
        meta = {"attempt_schema_version": "2", "dispatch_depth": "1", "transport": "headless", "registered_worker": "1",
                "execution_surface": "registered-headless", "fallback_hop": "same-harness-headless", "attempt_id": attempt,
                "parent_attempt_id": "att-parent", "worker_type": "stage", "harness": argv[3], "parent_sid": me[1],
                "parent_harness": me[0], "parent_completion_delivery": parent_completion(me[0])["carrier"],
                "parent_runtime_pid": "999999991", "parent_runtime_pid_start": "123456789", "artifact_root": home,
                "route_id": "rt-" + "a" * 16, "route_hash": "sha256:" + "a" * 64, "route_node": attempt}
        with open(jobs, "a") as rows:
            rows.write("2026-12-30T00:00:00Z\topen\t%s\t%s\texecute\t%s\n" % (
                home, home, ",".join("%s=%s" % item for item in meta.items())))
        assert peer_obligations.retain_registered_completion(jobs, attempt, me[1])
    if state == "done":
        assert contract.close_attempt_row(jobs, attempt, "fixture-complete")
        assert join.materialize_after_terminal_close(jobs, attempt)
elif argv[0] == "look":     # one look of the runner at that work; then what its notice and its duty say
    import contextlib, io, dispatch_contract as contract, dispatch_completion_join as join, peer_servers, session_shell
    jobs = contract.resolve_dispatch_state_root(contract.resolve_agent_home()) / "jobs.log"
    store, here = peer_obligations.ObligationStore(), []
    steward._current_shell_binding = lambda h, s: ({"sid": s, "harness": h}, None)
    session_shell.control = lambda *a, **k: {"ok": True, "state": "idle", "empty": True}
    steward.cmd_prompt = lambda args, **k: here.append(open(args.body_file).read()) or 3
    peer_servers.FOLLOW_SECONDS = 2
    if "--settling" not in argv:     # (the main thread, unless a settlement holds it)
        for duty in store.list(kinds={"registered-batch"}):
            with contextlib.redirect_stdout(io.StringIO()):
                steward._resume_registered_obligation(duty, store)
    main, began = len(peer_servers._NOTICES), time.monotonic()
    steward._notice_round(store, {"runner_incarnation": "1:1:1",         # ("--ending": the runner ends at the first call)
                                  "runner_gone": lambda: "--ending" in argv and len(peer_servers._NOTICES) > main})
    said = {"here": here, "main": main, "seconds": time.monotonic() - began}
    for child in peer_servers._NOTICES:
        child.wait(60)
    for attempt in [one for one in argv[1:] if not one.startswith("--")]:
        row = join.current_attempt_row(jobs, attempt)
        record = join.pending_delivery.read(jobs.parent, row.metadata["parent_sid"], row.metadata.get("delivery_id") or "delivery-none") or {}
        said[attempt] = [record.get("state"), record.get("acked_by"), store.get(peer_obligations.stable_duty_id("registered-batch", {
            "jobs": str(jobs.resolve()), "attempt_id": attempt, "session_id": row.metadata["parent_sid"],
            "harness": row.metadata["parent_harness"], "server": "default"}))["state"]]
    print(json.dumps(said))
elif argv[0] == "ready":
    steward.peer_message.note_display_ready({"harness": me[0], "session_id": me[1]})
else:
    sys.exit(steward.main(argv))
'''


class _Servers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):     # every command is its own process: they share the compiled modules
        cls.bytecode = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.bytecode.cleanup)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "bin").mkdir()
        self.program(self.root / "bin/ssh", SSH)
        self.ways({})
        self.server("node-b", [["claude", ALICE, "wA:pA1", "lead"]], {"74": ("claude", ALICE)})
        self.server("node-c", [["claude", BOB, "wB:pB3", "peer-b"]], {"2b": ("claude", BOB)})
        self.server("node-a", [], {})

    def program(self, path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text.replace("@UTIL@", str(HERE)))
        path.chmod(0o755)

    def ways(self, ways):
        (self.root / "ways.json").write_text(json.dumps(ways))

    def server(self, name, live, tags):
        home = self.root / name
        self.program(home / ".local/bin/hearting", HEARTING)
        (home / "live.json").write_text(json.dumps(live))
        (home / ".local/state/agent-fleet").mkdir(parents=True, exist_ok=True)
        (home / ".local/state/agent-fleet/tag-assignments.json").write_text(json.dumps({"version": 1, "assignments": [
            {"harness": h, "session_id": s, "tag": tag, "first_seen": 1, "started_at": 1}
            for tag, (h, s) in tags.items()]}))
        (home / ".config/hearting").mkdir(parents=True, exist_ok=True)
        (home / ".config/hearting/compute-hosts.yaml").write_text("schema_version: 1\nrun_root: /tmp/runs\nhosts:\n" + "".join(
            "  %s:\n    ssh_host: %s\n    ssh_user: u\n" % (one, "local" if one == name else one + ".test")
            for one in ("node-b", "node-a", "node-c")))

    def run_on(self, name, who, *argv, text=None):
        env = {"HOME": str(self.root / name), "PATH": "%s:%s" % (self.root / "bin", os.environ["PATH"]),
               "FAKE_ROOT": str(self.root), "FAKE_SERVER": name, "FAKE_SESSION": who or ":",
               "PYTHONPYCACHEPREFIX": self.bytecode.name, "HEARTING_TEST_ISOLATED": "1", "LANG": "C.UTF-8",
               "FLEET_NOW_LANG": os.environ.get("FLEET_NOW_LANG", "en")}
        started = time.monotonic()
        done = subprocess.run([str(self.root / name / ".local/bin/hearting"), "run", "peer-steward", *argv],
                              input=text, env=env, capture_output=True, text=True, timeout=50, cwd=self.root)
        self.seconds = time.monotonic() - started
        self.assertNotIn("Traceback", done.stderr)
        return done

    def prompt(self, target, text="hello", server="node-b", who="claude:" + ALICE):
        return self.run_on(server, who, "prompt", target, "--body-stdin", text=text)

    def take(self, server, who):
        return [json.loads(line) for line in self.run_on(server, who, "take").stdout.splitlines()]

    def kept(self, server):
        return list((self.root / server).glob(".local/state/**/peer-messages/pending/*.json"))

    def lost_after_find(self, way="cut"):
        """The look-up is answered; the call that seals goes ``way`` (``cut``: it runs there and its answer is lost)."""
        self.program(self.root / "bin/ssh", SSH.replace(
            'way = json.load', 'asked = sys.stdin.read() if "__arrive" in argv[-1] else ""\nway = json.load', 1).replace(
            'if way == "off":', 'if \'"op": "find"\' in asked: way = "open"\nif way == "off":', 1).replace(
            'stdout=subprocess.DEVNULL if way == "cut" else None)', 'input=asked.encode(), '
            'stdout=subprocess.DEVNULL if way == "cut" else None)', 1))
        self.ways({"node-b>node-c": way})

    def calls(self):
        log = self.root / "ssh.log"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


class PeerServersTest(_Servers):
    def test_a_notice_goes_over_and_its_answer_comes_back(self):
        body = "[notice] it's \"quoted\"\n$(touch %s/ran) `id` \\ 'end'\n한글 줄" % self.root
        sent = self.prompt("2b", body)
        self.assertEqual(sent.returncode, 0, sent.stderr)
        self.assertRegex(sent.stdout, r"^prompted=queued target=2b@node-c to_harness=claude to_alias=\[2b\] kind=notice "
                                      r"ref=[0-9a-f]{32} .*reason=held-for-delivery server=node-c\n$")
        self.assertIn("sent: node-c holds the message and delivers it once that session can take input", sent.stderr)
        self.assertNotIn("no way back", sent.stderr)
        self.assertEqual(self.kept("node-b"), [])      # the receiving server alone carries it
        got, = self.take("node-c", "claude:" + BOB)
        self.assertTrue(got["text"].startswith(body + "\n\n(peer-from: claude [74] @node-b lead ; ref="))
        self.assertEqual(got["origin"], "74@node-b lead")
        address = "claude:%s@node-b" % ALICE
        self.assertIn("hearting run peer-steward prompt %s --body-file <file>" % address, got["guide"])
        self.assertFalse((self.root / "ran").exists())
        for call in self.calls():                        # neither text nor names on a command line
            self.assertFalse([part for part in call if "quoted" in part or "2b" in part or "lead" in part])

        back = self.prompt(address, "[notice] done", server="node-c", who="claude:" + BOB)
        self.assertEqual(back.returncode, 0, back.stderr)
        answer, = self.take("node-b", "claude:" + ALICE)
        self.assertTrue(answer["text"].startswith("[notice] done\n\n(peer-from: claude [2b] @node-c peer-b ; ref="))

    def test_the_window_shows_the_short_form_with_the_server(self):
        self.run_on("node-c", "claude:" + BOB, "ready")
        self.assertEqual(self.prompt("peer-b", "hi").returncode, 0)
        got, = self.take("node-c", "claude:" + BOB)
        self.assertEqual(got["shown"], "hi\n\n— [74] @node-b lead")

    def test_a_hook_that_carries_the_text_also_says_how_to_answer(self):
        self.server("node-c", [["claude", BOB, "wB:pB3", "peer-b"], ["opencode", "ses_carol", "wB:pB4", "open"]],
                    {"2b": ("claude", BOB), "3c": ("opencode", "ses_carol")})
        command = "hearting run peer-steward prompt claude:%s@node-b --body-file <file>" % ALICE
        for target, who, event in (("2b", "claude:" + BOB, "UserPromptSubmit"), ("3c", "opencode:ses_carol", "PostToolUse")):
            for body in ("short", "long " * 2600) if target == "2b" else ("short",):
                with self.subTest(target=target, size=len(body)):
                    ref = re.search(r"ref=([0-9a-f]{32})", self.prompt(target, body).stdout)[1]
                    shown = json.loads(self.run_on("node-c", who, "hook", event).stdout)
                    context = shown["hookSpecificOutput"]["additionalContext"]
                    self.assertIn(command, context if target == "2b" else shown["system"])
                    self.assertLessEqual(len(context), 10_000)
                    self.assertIn("(peer-from: claude [74] @node-b lead ; ref=%s)" % ref, context)
                    row = json.loads(self.run_on("node-c", None, "row", ref).stdout)
                    self.assertEqual(row["state"], "received")

    def test_every_address_form_with_and_without_its_server(self):
        for target in ("2b", "[2b]", "peer-b", "claude:" + BOB, "2b@node-c", "[2b] @node-c",
                       "peer-b@NODE-C", "claude:%s@node-c" % BOB, "wB:pB3@node-c"):
            with self.subTest(target=target):
                sent = self.prompt(target, "to " + target)
                self.assertEqual(sent.returncode, 0, sent.stdout + sent.stderr)
                self.assertIn("server=node-c", sent.stdout)
        self.assertEqual(len(self.take("node-c", "claude:" + BOB)), 9)

    def test_a_window_address_means_this_server_until_a_server_is_named(self):
        for pane in ("%0", "wZ:p9"):
            with self.subTest(pane=pane):
                self.server("node-b", [["claude", ALICE, "wA:pA1", "lead"]], {"74": ("claude", ALICE)})
                self.server("node-c", [["claude", BOB, pane, "peer-b"]], {"2b": ("claude", BOB)})
                before = len(self.calls())
                sent = self.prompt(pane, "for the window here " + pane)
                ref = re.search(r"^prompted=unverified reason=target-pane-unresolved ref=([0-9a-f]{32})\n$", sent.stdout)[1]
                self.assertEqual(len(self.calls()), before)       # nobody else was even asked
                self.assertEqual(self.take("node-c", "claude:" + BOB), [])
                # A session opens in that window here: the runner binds the kept message to it, as before.
                self.server("node-b", [["claude", ALICE, "wA:pA1", "lead"], ["claude", CAROL, pane, "new"]],
                            {"74": ("claude", ALICE)})
                self.run_on("node-b", None, "passes", ref)
                got, = self.take("node-b", "claude:" + CAROL)
                self.assertTrue(got["text"].startswith("for the window here " + pane + "\n\n"))
                self.assertIn("server=node-c", self.prompt(pane + "@node-c", "for the window there").stdout)
                self.assertEqual(len(self.take("node-c", "claude:" + BOB)), 1)
                self.server("node-b", [], {})

    def test_a_session_here_is_never_looked_up_elsewhere(self):
        self.server("node-c", [["claude", BOB, "wB:pB3", "lead"]], {"74": ("claude", BOB)})
        for target in ("74", "lead", "wA:pA1", "claude:" + ALICE, "74@node-b"):
            with self.subTest(target=target):
                sent = self.prompt(target, "to " + target, who="claude:" + CAROL)
                self.assertEqual(sent.returncode, 0, sent.stderr)
                self.assertNotIn("server=", sent.stdout)
        self.assertEqual(self.calls(), [])

    def test_the_same_name_on_two_servers_is_a_choice(self):
        self.server("node-a", [["codex", CAROL, "wC:p1", "rsum"]], {"2b": ("codex", CAROL)})
        sent = self.prompt("2b")
        self.assertEqual(sent.returncode, 5)
        self.assertEqual(sent.stdout, "prompted=false reason=target-on-several-servers target=2b choices=2b@node-a,2b@node-c\n")
        self.assertIn("  2b@node-a  codex rsum\n  2b@node-c  claude peer-b\n", sent.stderr)
        self.assertEqual(self.kept("node-a") + self.kept("node-c") + self.kept("node-b"), [])

    def test_a_number_of_an_ended_session_here(self):
        self.server("node-b", [["claude", ALICE, "wA:pA1", "lead"]], {"74": ("claude", ALICE), "2b": ("claude", BOB)})
        self.assertIn("server=node-c", self.prompt("2b").stdout)     # the same session, open there now
        self.server("node-b", [["claude", ALICE, "wA:pA1", "lead"]], {"74": ("claude", ALICE), "2b": ("claude", CAROL)})
        self.assertIn("choices=2b@node-b,2b@node-c", self.prompt("2b", "other").stdout)
        self.assertEqual(self.kept("node-b"), [])
        self.assertIn("prompted=queued target=2b to_harness", self.prompt("2b@node-b", "other").stdout)

    def test_a_name_on_no_server(self):
        sent = self.prompt("nobody@node-c")
        self.assertEqual((sent.returncode, sent.stdout), (
            5, "prompted=false reason=target-name-not-found target=nobody@node-c server=node-c\n"))
        self.assertIn("no session has that address there", sent.stderr)
        self.assertEqual(self.kept("node-c") + self.kept("node-b"), [])
        sent = self.prompt("nobody")                    # without a server: kept here, as before
        self.assertIn("prompted=unverified reason=target-name-not-found ref=", sent.stdout)
        self.assertIn("other servers: node-a (no session has that address there), node-c (", sent.stderr)
        self.assertEqual(len(self.kept("node-b")), 1)
        sent = self.prompt("[2b]@elsewhere")
        self.assertIn("reason=server-not-registered", sent.stdout)

    def test_a_request_to_another_server_goes_as_a_request_and_never_as_a_message(self):
        asked = self.run_on("node-b", "claude:" + ALICE, "request", "2b@node-c", "--body-stdin", text="Do it")
        self.assertEqual(asked.returncode, 0, asked.stderr)
        self.assertRegex(asked.stdout, r"^request=rq-[0-9a-f]{6} delivery=queued-not-delivered to=\[2b\] .*server=node-c\n$")
        got, = self.take("node-c", "claude:" + BOB)          # (its whole way: peer_servers_request.test.py)
        self.assertTrue(got["text"].startswith("[요청 " + asked.stdout[8:17] + "] [74@node-b] → [2b] │ Do it │ "))

    def test_a_server_that_does_not_answer_says_why_and_nothing_counts_as_sent(self):
        for way, reason in (("off", "server-unreachable"), ("refused", "server-unreachable"),
                            ("proxied", "server-unreachable"), ("silent", "server-unreachable"),
                            ("nowhere", "server-unreachable"), ("closed", "ssh-not-open"), ("key", "ssh-host-key-unknown")):
            with self.subTest(way=way):
                self.ways({"node-b>node-c": way, "node-a>node-c": "closed"})
                sent = self.prompt("2b@node-c")
                self.assertEqual((sent.returncode, sent.stdout), (
                    5, "prompted=false reason=%s target=2b@node-c server=node-c\n" % reason))
                self.assertIn("not sent: node-c - ", sent.stderr)
        self.ways({})
        (self.root / "node-c/old").touch()
        self.assertIn("reason=hearting-too-old", self.prompt("2b@node-c").stdout)
        self.assertEqual(self.kept("node-c") + self.kept("node-b"), [])
        ledger = [json.loads(line) for path in (self.root / "node-b").glob(".local/state/**/peer-messages/20*/*.jsonl")
                  for line in path.read_text().splitlines()]
        self.assertEqual({row["delivery"]["status"] for row in ledger}, {"unknown"})

    def test_a_connection_that_breaks_off_is_not_called_unsent(self):
        self.ways({"node-b>node-c": "cut"})
        sent = self.prompt("2b@node-c")
        self.assertEqual(sent.returncode, 5)
        self.assertRegex(sent.stdout, r"^prompted=unverified reason=connection-lost target=2b@node-c server=node-c ref=[0-9a-f]{32}\n$")
        self.assertEqual(len(self.kept("node-c")), 1)     # it did arrive
        self.assertIn("not confirmed: node-c - the connection broke off. Run the same command again: "
                      "if the message did arrive, it does not go in twice", sent.stderr)
        self.assertNotIn("not sent", sent.stderr)

    def ref(self, sent):
        return re.search(r" ref=([0-9a-f]{32})", sent.stdout)[1]

    def test_a_slow_window_does_not_delay_the_answer(self):
        """Delivery that takes 30 s, twice the send limit, on each harness."""
        for harness, sid in (("claude", BOB), ("codex", "01000000-0000-7000-8000-000000000001"), ("opencode", "ses_slow")):
            with self.subTest(harness=harness):
                self.server("node-c", [[harness, sid, "wB:pB3", "busy"]], {"2b": (harness, sid)})
                (self.root / "node-c/slow").write_text(harness)
                sent = self.prompt("2b@node-c", "to a slow " + harness)
                self.assertEqual(sent.returncode, 0, sent.stdout + sent.stderr)
                self.assertRegex(sent.stdout, "^prompted=queued target=2b@node-c to_harness=%s .* reason=held-for-delivery " % harness)
                self.assertLess(self.seconds, 12)
                duty = json.loads(self.run_on("node-c", None, "duty", self.ref(sent)).stdout)
                self.assertEqual((duty["state"], duty["intent"]["target"]), ("pending", "%s:%s" % (harness, sid)))
                (self.root / "node-c/slow").unlink()
                self.assertEqual(len(self.take("node-c", "%s:%s" % (harness, sid))), 1)

    def test_the_same_command_again_goes_in_once(self):
        text = "line one\r\nline \"two\""
        self.ways({"node-b>node-c": "cut"})              # it arrives, and nobody hears so
        lost = self.prompt("2b@node-c", text)
        self.assertIn("prompted=unverified reason=connection-lost", lost.stdout)
        self.ways({})
        again = self.prompt("2b", text)                  # found by searching: the same address and text
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertRegex(again.stdout, "^prompted=queued .* reason=already-held ")
        self.assertEqual(self.ref(again), self.ref(lost))
        self.assertEqual(len(self.take("node-c", "claude:" + BOB)), 1)

        # Cut off again, and taken by the session before the command is run again.
        self.ways({"node-b>node-c": "cut"})
        lost = self.prompt("2b@node-c", text)
        self.assertEqual(len(self.take("node-c", "claude:" + BOB)), 1)
        self.ways({"node-b>node-c": "off"})              # a run that surely sent nothing changes nothing
        self.assertIn("prompted=false reason=server-unreachable", self.prompt("2b@node-c", text).stdout)
        self.ways({})
        again = self.prompt("2b@node-c", text)
        self.assertRegex(again.stdout, "^prompted=true .* reason=already-received ")
        self.assertEqual(self.ref(again), self.ref(lost))
        self.assertIn("arrived: that session on node-c has taken", again.stderr)
        self.assertEqual(self.take("node-c", "claude:" + BOB), [])

        # That answer settled it: the same words sent once more are meant, so they are a new message.
        meant = self.prompt("2b@node-c", text)
        self.assertRegex(meant.stdout, "^prompted=queued .* reason=held-for-delivery ")
        self.assertNotEqual(self.ref(meant), self.ref(lost))
        self.assertEqual(len(self.take("node-c", "claude:" + BOB)), 1)

    def test_an_unconfirmed_text_to_one_session_is_not_taken_for_another(self):
        self.server("node-c", [["claude", BOB, "wB:pB3", "peer-b"], ["claude", CAROL, "wB:pB4", "other"]],
                    {"2b": ("claude", BOB), "3c": ("claude", CAROL)})
        self.ways({"node-b>node-c": "cut"})
        self.prompt("2b@node-c", "to both")
        self.ways({})
        self.assertRegex(self.prompt("3c@node-c", "to both").stdout, "^prompted=queued .* reason=held-for-delivery ")
        for sid in (BOB, CAROL):
            self.assertEqual(len(self.take("node-c", "claude:" + sid)), 1)

    def test_a_command_that_never_got_to_hold_the_message_is_sent_by_the_next_run(self):
        self.ways({"node-b>node-c": "hang"})
        self.assertIn("prompted=unverified reason=server-no-answer", self.prompt("2b@node-c").stdout)
        self.assertLess(self.seconds, 25)
        self.assertEqual(self.kept("node-c"), [])
        self.ways({})
        with concurrent.futures.ThreadPoolExecutor() as pool:   # run again twice at once: still one message
            sent = [one.stdout for one in pool.map(self.prompt, ["2b@node-c"] * 3)]
        self.assertTrue(any(one.startswith("prompted=queued ") for one in sent), sent)
        self.assertFalse(any(one.startswith("prompted=false ") for one in sent), sent)
        self.assertEqual(len(self.kept("node-c")), 1)
        self.assertEqual(len(self.take("node-c", "claude:" + BOB)), 1)

    def test_an_answer_that_came_before_the_connection_broke_off_counts(self):
        self.ways({"node-b>node-c": "half", "node-c>node-b": "hang"})
        sent = self.prompt("2b@node-c")
        self.assertRegex(sent.stdout, "^prompted=queued .* reason=held-for-delivery ")
        self.assertNotIn("no way back", sent.stderr)     # not known yet, so not said

    def test_a_message_that_waits_for_nobody_is_not_reported_as_held(self):
        self.ways({"node-b>node-c": "cut"})
        self.prompt("2b@node-c")
        self.ways({})
        self.server("node-c", [], {"2b": ("claude", BOB)})                 # its session ended before taking it
        self.assertEqual(self.prompt("2b@node-c").stdout,
                         "prompted=false reason=target-session-ended target=2b@node-c server=node-c\n")
        self.server("node-c", [["claude", CAROL, "wB:pB3", "next"]], {"2b": ("claude", CAROL)})
        self.assertRegex(self.prompt("2b@node-c").stdout, "^prompted=queued .* reason=held-for-delivery ")
        self.assertEqual(len(self.take("node-c", "claude:" + CAROL)), 1)   # the session that has the number now

        self.ways({"node-b>node-c": "cut"})
        lost = self.prompt("2b@node-c", "given up")
        self.run_on("node-c", None, "give-up", self.ref(lost))
        self.ways({})
        for _ in range(2):
            again = self.prompt("2b@node-c", "given up")
            self.assertEqual(again.stdout, "prompted=false reason=delivery-given-up target=2b@node-c server=node-c\n")
            self.assertIn("change the text to send a new one", again.stderr)
        self.assertRegex(self.prompt("2b@node-c", "given up, reworded").stdout, "^prompted=queued .* reason=held-for-delivery ")

    def test_a_server_that_hangs_ends_within_its_limit(self):
        self.ways({"node-b>node-a": "hang"})
        sent = self.prompt("2b")                        # node-c answers; the search still ends
        self.assertIn("server=node-c", sent.stdout)
        self.assertIn("not asked: node-a (no answer in time)", sent.stderr)
        self.assertLess(self.seconds, 25)

    def test_a_closed_way_back_is_said_at_once(self):
        self.ways({"node-c>node-b": "closed", "node-a>node-b": "off"})
        sent = self.prompt("2b")
        self.assertIn("prompted=queued", sent.stdout)
        self.assertIn("no way back - node-c cannot reach this server (ssh to it is not open)", sent.stderr)
        self.ways({"node-c>node-b": "closed", "node-c>node-a": "hang"})      # a third server that hangs holds nobody up
        sent = self.prompt("2b@node-c", "again")
        self.assertIn("no way back - node-c cannot reach this server (ssh to it is not open)", sent.stderr)
        self.assertLess(self.seconds, 13)

    def test_a_server_that_lets_only_a_third_one_in_is_reached_through_it(self):
        """12-30: a server without a key, or without the host key, for two others could send them nothing."""
        for way in ("closed", "key"):
            with self.subTest(way=way):
                (self.root / "ssh.log").unlink(missing_ok=True)
                self.ways({"node-b>node-c": way, "node-c>node-b": way})
                for target in ("2b@node-c", "2b"):       # named, and found by asking the others
                    sent = self.prompt(target, "to %s by %s" % (target, way))
                    self.assertRegex(sent.stdout, "^prompted=queued target=2b@node-c .* server=node-c\n$")
                    self.assertEqual(sent.stderr.count("note: this server cannot enter node-c itself, so it went through node-a"), 1)
                    self.assertNotIn("no way back", sent.stderr)
                    got, = self.take("node-c", "claude:" + BOB)
                    self.assertIn("(peer-from: claude [74] @node-b lead ; ref=", got["text"])
                back = self.prompt("claude:%s@node-b" % ALICE, "back by " + way, server="node-c", who="claude:" + BOB)
                self.assertIn("so it went through node-a", back.stderr)
                answer, = self.take("node-b", "claude:" + ALICE)
                self.assertIn("(peer-from: claude [2b] @node-c peer-b ; ref=", answer["text"])
                self.assertEqual(self.kept("node-a"), [])
                self.assertFalse([part for call in self.calls() for part in call if "back by" in part or "lead" in part])

    def test_the_way_through_a_third_server_is_tried_once_and_sends_nothing_twice(self):
        self.ways({"node-b>node-c": "closed", "node-a>node-c": "cut"})
        lost = self.prompt("2b@node-c")
        self.assertIn("prompted=unverified reason=connection-lost", lost.stdout)
        self.assertIn("so it went through node-a", lost.stderr)
        self.assertEqual(len(self.calls()), 4)           # b>c, b>a, a>c, and node-c's look at the way back
        self.ways({"node-b>node-c": "closed"})
        again = self.prompt("2b@node-c")
        self.assertRegex(again.stdout, "^prompted=queued .* reason=already-held ")
        self.assertEqual(self.ref(again), self.ref(lost))
        self.assertEqual(len(self.take("node-c", "claude:" + BOB)), 1)
        for ways, old in (({"node-a>node-c": "closed"}, False), ({"node-b>node-a": "off"}, False), ({}, True)):
            with self.subTest(ways=ways, old=old):
                self.ways({"node-b>node-c": "key", **ways})
                if old:
                    (self.root / "node-a/old").touch()
                sent = self.prompt("2b@node-c", "not there")
                self.assertIn("prompted=false reason=ssh-host-key-unknown target=2b@node-c server=node-c", sent.stdout)
                self.assertNotIn("went through", sent.stderr)
        self.assertEqual(self.take("node-c", "claude:" + BOB), [])

    def test_an_untaken_message_is_told_once_to_its_sender_on_the_other_server(self):
        ref = re.search(r"ref=([0-9a-f]{32})", self.prompt("2b").stdout)[1]
        self.run_on("node-c", None, "overdue", ref)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            row = json.loads(self.run_on("node-c", None, "row", ref).stdout)
            if row["sender_notice_receipt"] != "server-notice-started":
                break
        self.assertEqual(row["sender_notice_receipt"], "server-notice:queued:held-for-delivery")
        notice, = self.take("node-b", "claude:" + ALICE)
        self.assertIn("Your peer message ref %s is still pending" % ref, notice["text"])
        self.assertEqual(notice["refs"], ["delay-notice:" + ref, ref])
        self.assertEqual(notice["from"]["server"], "node-c")

    def test_repeated_runner_passes_tell_the_other_server_once_at_most(self):
        passes = lambda ref: json.loads(self.run_on("node-c", None, "passes", ref).stdout)  # noqa: E731
        ref = re.search(r"ref=([0-9a-f]{32})", self.prompt("2b", "damaged").stdout)[1]
        path, = self.kept("node-c")
        sealed = path.read_text()
        path.write_text(sealed[:40])                     # its record cannot be read: nowhere to note the notice
        self.assertEqual(passes(ref), {"told": 0, "reason": "pending-row-unreadable"})
        path.write_text(sealed)
        self.assertEqual(passes(ref)["told"], 1)
        self.assertEqual(passes(ref)["told"], 0)


class FollowWindowTest(_Servers):
    """The end of registered work finds the window that started it, on whichever server that is now."""

    MARK = ".moved-node-c-wA.tA1.pA1.1798570392"
    KEPT = {"claude": ".claude/projects/-w/%s.jsonl", "codex": ".codex/archived_sessions/rollout-2026-12-30T01-02-03-%s.jsonl"}

    def move(self, harness="claude", there="node-c"):
        """What ``session move`` leaves: the window is open there, and here its conversation has the other name."""
        path = self.root / "node-b" / (self.KEPT[harness] % ALICE + self.MARK)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}\n")
        self.server("node-b", [], {"74": (harness, ALICE)})
        self.server("node-a", [], {})
        self.server("node-c", [["claude", BOB, "wB:pB3", "peer-b"]], {"2b": ("claude", BOB)})
        live = json.loads((self.root / there / "live.json").read_text())
        self.server(there, live + [[harness, ALICE, "wC:pC7", "lead"]], {"74": (harness, ALICE)})
        return path

    def work(self, attempt, state, worker="opencode", who="claude:" + ALICE):
        done = self.run_on("node-b", who, "work", attempt, state, worker)
        self.assertEqual(done.returncode, 0, done.stderr)

    def look(self, *attempts):
        done = self.run_on("node-b", None, "look", *attempts)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_it_reaches_the_window_there_once_and_is_received_here_only_then(self):
        for harness in ("claude", "codex"):
            with self.subTest(harness=harness):
                self.setUp()
                who = "%s:%s" % (harness, ALICE)
                self.work("att-one", "open", who=who)
                self.work("att-two", "open", "codex", who=who)
                self.move(harness)
                said = self.look("att-one", "att-two")          # both still run: nothing to say
                self.assertEqual((said["att-one"], said["att-two"], self.calls()), ([None, None, "pending"],) * 2 + ([],))
                self.work("att-one", "done")
                said = self.look("att-one", "att-two", "--settling")   # its own thread sends it, whatever the main one does
                self.assertEqual(said["att-one"][:2], ["acked", "held-on-node-c:" + who])
                self.assertEqual((said["att-two"], said["here"]), ([None, None, "pending"], []))
                got, = self.take("node-c", who)
                self.assertIn("attempt_id=att-one status=done", got["text"])
                self.assertIn("This work is on node-b, which this window has left", got["text"])
                self.assertIn("@node-b Hearting runtime ; ref=", got["text"])
                self.assertEqual(got["origin"], "Hearting runtime")              # not the person's own words
                self.assertNotRegex(got["text"], r"utilities/[\w-]+\.py")      # no command that only node-b can answer
                self.assertEqual(self.look("att-one", "att-two")["att-one"][2], "complete")
                self.work("att-two", "done")
                self.look("att-one", "att-two")
                self.assertIn("attempt_id=att-two status=done", self.take("node-c", who)[0]["text"])
                self.look("att-one", "att-two")
                self.assertEqual(self.take("node-c", who), [])

    def test_a_runner_that_ends_starts_no_other_call(self):
        for attempt in ("att-one", "att-two"):
            self.work(attempt, "done")
        self.move()
        said = self.look("att-one", "att-two", "--ending")
        self.assertEqual(sorted(said[one][0] for one in ("att-one", "att-two")), ["acked", "pending"])
        self.assertEqual(len(self.take("node-c", "claude:" + ALICE)), 1)
        self.look("att-one", "att-two")                         # the next runner's
        self.assertEqual(len(self.take("node-c", "claude:" + ALICE)), 1)

    def test_it_waits_while_that_server_is_away(self):
        self.work("att-one", "done")
        self.move()
        self.ways({"node-b>node-c": "off"})
        for _ in range(2):
            self.assertEqual(self.again("att-one")[1:], [None, "pending"])
        self.assertEqual(self.kept("node-c"), [])
        self.lost_after_find()                                  # it arrives, and the answer is lost
        self.assertEqual(self.again("att-one")[0], "claimed")
        self.assertEqual(len(self.kept("node-c")), 1)
        self.ways({})
        self.assertEqual(self.again("att-one")[0], "acked")
        self.assertEqual(len(self.take("node-c", "claude:" + ALICE)), 1)

    def again(self, attempt):
        """The next look after the wait that a call without an answer leaves."""
        time.sleep(2)
        return self.look(attempt)[attempt]

    def test_a_lost_answer_is_followed_by_the_same_words(self):
        self.work("att-one", "done")
        self.move()
        self.lost_after_find()
        self.assertEqual(self.look("att-one")["att-one"][0], "claimed")
        self.ways({})
        with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "ko"}):     # the person changes the language meanwhile
            self.assertEqual(self.again("att-one")[0], "acked")
        got, = self.take("node-c", "claude:" + ALICE)
        self.assertIn("This work is on node-b", got["text"])

    def test_a_slow_server_holds_nobody_up(self):
        self.work("att-one", "done")
        self.move()
        self.ways({"node-b>node-c": "hang", "node-b>node-a": "hang"})
        said = self.look("att-one")
        self.assertEqual(said["att-one"][0], "claimed")
        self.assertLess(said["seconds"], 5)

    def test_it_goes_on_to_the_third_server_with_the_window(self):
        self.work("att-one", "done")
        self.move(there="node-a")
        self.assertEqual(self.look("att-one")["att-one"][:2], ["acked", "held-on-node-a:claude:" + ALICE])
        self.assertEqual(len(self.take("node-a", "claude:" + ALICE)), 1)

    def test_a_window_that_came_back_is_told_here(self):
        self.work("att-one", "done")
        path = self.move()
        path.rename(str(path)[:-len(self.MARK)])
        self.server("node-b", [["claude", ALICE, "wA:pA9", "lead"]], {"74": ("claude", ALICE)})
        self.server("node-c", [], {})
        said = self.look("att-one")
        self.assertEqual(said["main"], 0)
        self.assertIn("attempt_id=att-one status=done", said["here"][0])
        self.assertNotIn("which this window has left", said["here"][0])
        self.assertEqual(self.calls(), [])

    def test_a_window_the_person_ended_is_not_looked_for(self):
        self.work("att-one", "done")
        self.server("node-b", [], {})
        self.assertEqual(self.look("att-one")["att-one"][0], "expired")
        self.assertEqual(self.calls(), [])


if __name__ == "__main__":
    unittest.main()
