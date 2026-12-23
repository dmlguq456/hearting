#!/usr/bin/env python3
"""A peer message crosses to a session on another registered server and its answer comes back.

Each "server" is a private HOME with its own inventory, tags and records. ``ssh`` is a stand-in
on PATH that runs the given command in the named server's HOME, or fails the way ssh does."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import json
import re
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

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
elif argv[0] == "row":
    print(json.dumps(steward.peer_message._read_pending(argv[1])))
elif argv[0] == "ready":
    steward.peer_message.note_display_ready({"harness": me[0], "session_id": me[1]})
else:
    sys.exit(steward.main(argv))
'''


class PeerServersTest(unittest.TestCase):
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
        self.server("moving4", [["claude", ALICE, "wA:pA1", "lead"]], {"74": ("claude", ALICE)})
        self.server("mpwav", [["claude", BOB, "wB:pB3", "clearnote"]], {"2b": ("claude", BOB)})
        self.server("cnn", [], {})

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
            for one in ("moving4", "cnn", "mpwav")))

    def run_on(self, name, who, *argv, text=None):
        env = {"HOME": str(self.root / name), "PATH": "%s:%s" % (self.root / "bin", os.environ["PATH"]),
               "FAKE_ROOT": str(self.root), "FAKE_SERVER": name, "FAKE_SESSION": who or ":",
               "PYTHONPYCACHEPREFIX": self.bytecode.name, "HEARTING_TEST_ISOLATED": "1", "LANG": "C.UTF-8"}
        started = time.monotonic()
        done = subprocess.run([str(self.root / name / ".local/bin/hearting"), "run", "peer-steward", *argv],
                              input=text, env=env, capture_output=True, text=True, timeout=50, cwd=self.root)
        self.seconds = time.monotonic() - started
        self.assertNotIn("Traceback", done.stderr)
        return done

    def prompt(self, target, text="hello", server="moving4", who="claude:" + ALICE):
        return self.run_on(server, who, "prompt", target, "--body-stdin", text=text)

    def take(self, server, who):
        return [json.loads(line) for line in self.run_on(server, who, "take").stdout.splitlines()]

    def kept(self, server):
        return list((self.root / server).glob(".local/state/**/peer-messages/pending/*.json"))

    def calls(self):
        log = self.root / "ssh.log"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def test_a_notice_goes_over_and_its_answer_comes_back(self):
        body = "[notice] it's \"quoted\"\n$(touch %s/ran) `id` \\ 'end'\n한글 줄" % self.root
        sent = self.prompt("2b", body)
        self.assertEqual(sent.returncode, 0, sent.stderr)
        self.assertRegex(sent.stdout, r"^prompted=queued target=2b@mpwav to_harness=claude to_alias=\[2b\] kind=notice "
                                      r"ref=[0-9a-f]{32} .*server=mpwav\n$")
        self.assertNotIn("no way back", sent.stderr)
        self.assertEqual(self.kept("moving4"), [])      # the receiving server alone carries it
        got, = self.take("mpwav", "claude:" + BOB)
        self.assertTrue(got["text"].startswith(body + "\n\n(peer-from: claude [74] @moving4 lead ; ref="))
        self.assertEqual(got["origin"], "74@moving4 lead")
        address = "claude:%s@moving4" % ALICE
        self.assertIn("hearting run peer-steward prompt %s --body-file <file>" % address, got["guide"])
        self.assertFalse((self.root / "ran").exists())
        for call in self.calls():                        # neither text nor names on a command line
            self.assertFalse([part for part in call if "quoted" in part or "2b" in part or "lead" in part])

        back = self.prompt(address, "[notice] done", server="mpwav", who="claude:" + BOB)
        self.assertEqual(back.returncode, 0, back.stderr)
        answer, = self.take("moving4", "claude:" + ALICE)
        self.assertTrue(answer["text"].startswith("[notice] done\n\n(peer-from: claude [2b] @mpwav clearnote ; ref="))

    def test_the_window_shows_the_short_form_with_the_server(self):
        self.run_on("mpwav", "claude:" + BOB, "ready")
        self.assertEqual(self.prompt("clearnote", "hi").returncode, 0)
        got, = self.take("mpwav", "claude:" + BOB)
        self.assertEqual(got["shown"], "hi\n\n— [74] @moving4 lead")

    def test_a_hook_that_carries_the_text_also_says_how_to_answer(self):
        self.server("mpwav", [["claude", BOB, "wB:pB3", "clearnote"], ["opencode", "ses_carol", "wB:pB4", "open"]],
                    {"2b": ("claude", BOB), "3c": ("opencode", "ses_carol")})
        command = "hearting run peer-steward prompt claude:%s@moving4 --body-file <file>" % ALICE
        for target, who, event in (("2b", "claude:" + BOB, "UserPromptSubmit"), ("3c", "opencode:ses_carol", "PostToolUse")):
            for body in ("short", "long " * 2600) if target == "2b" else ("short",):
                with self.subTest(target=target, size=len(body)):
                    ref = re.search(r"ref=([0-9a-f]{32})", self.prompt(target, body).stdout)[1]
                    shown = json.loads(self.run_on("mpwav", who, "hook", event).stdout)
                    context = shown["hookSpecificOutput"]["additionalContext"]
                    self.assertIn(command, context if target == "2b" else shown["system"])
                    self.assertLessEqual(len(context), 10_000)
                    self.assertIn("(peer-from: claude [74] @moving4 lead ; ref=%s)" % ref, context)
                    row = json.loads(self.run_on("mpwav", None, "row", ref).stdout)
                    self.assertEqual(row["state"], "received")

    def test_every_address_form_with_and_without_its_server(self):
        for target in ("2b", "[2b]", "clearnote", "claude:" + BOB, "2b@mpwav", "[2b] @mpwav",
                       "clearnote@MPWAV", "claude:%s@mpwav" % BOB, "wB:pB3@mpwav"):
            with self.subTest(target=target):
                sent = self.prompt(target, "to " + target)
                self.assertEqual(sent.returncode, 0, sent.stdout + sent.stderr)
                self.assertIn("server=mpwav", sent.stdout)
        self.assertEqual(len(self.take("mpwav", "claude:" + BOB)), 9)

    def test_a_window_address_means_this_server_until_a_server_is_named(self):
        for pane in ("%0", "wZ:p9"):
            with self.subTest(pane=pane):
                self.server("moving4", [["claude", ALICE, "wA:pA1", "lead"]], {"74": ("claude", ALICE)})
                self.server("mpwav", [["claude", BOB, pane, "clearnote"]], {"2b": ("claude", BOB)})
                before = len(self.calls())
                sent = self.prompt(pane, "for the window here " + pane)
                ref = re.search(r"^prompted=unverified reason=target-pane-unresolved ref=([0-9a-f]{32})\n$", sent.stdout)[1]
                self.assertEqual(len(self.calls()), before)       # nobody else was even asked
                self.assertEqual(self.take("mpwav", "claude:" + BOB), [])
                # A session opens in that window here: the runner binds the kept message to it, as before.
                self.server("moving4", [["claude", ALICE, "wA:pA1", "lead"], ["claude", CAROL, pane, "new"]],
                            {"74": ("claude", ALICE)})
                self.run_on("moving4", None, "passes", ref)
                got, = self.take("moving4", "claude:" + CAROL)
                self.assertTrue(got["text"].startswith("for the window here " + pane + "\n\n"))
                self.assertIn("server=mpwav", self.prompt(pane + "@mpwav", "for the window there").stdout)
                self.assertEqual(len(self.take("mpwav", "claude:" + BOB)), 1)
                self.server("moving4", [], {})

    def test_a_session_here_is_never_looked_up_elsewhere(self):
        self.server("mpwav", [["claude", BOB, "wB:pB3", "lead"]], {"74": ("claude", BOB)})
        for target in ("74", "lead", "wA:pA1", "claude:" + ALICE, "74@moving4"):
            with self.subTest(target=target):
                sent = self.prompt(target, "to " + target, who="claude:" + CAROL)
                self.assertEqual(sent.returncode, 0, sent.stderr)
                self.assertNotIn("server=", sent.stdout)
        self.assertEqual(self.calls(), [])

    def test_the_same_name_on_two_servers_is_a_choice(self):
        self.server("cnn", [["codex", CAROL, "wC:p1", "rsum"]], {"2b": ("codex", CAROL)})
        sent = self.prompt("2b")
        self.assertEqual(sent.returncode, 5)
        self.assertEqual(sent.stdout, "prompted=false reason=target-on-several-servers target=2b choices=2b@cnn,2b@mpwav\n")
        self.assertIn("  2b@cnn  codex rsum\n  2b@mpwav  claude clearnote\n", sent.stderr)
        self.assertEqual(self.kept("cnn") + self.kept("mpwav") + self.kept("moving4"), [])

    def test_a_number_of_an_ended_session_here(self):
        self.server("moving4", [["claude", ALICE, "wA:pA1", "lead"]], {"74": ("claude", ALICE), "2b": ("claude", BOB)})
        self.assertIn("server=mpwav", self.prompt("2b").stdout)     # the same session, open there now
        self.server("moving4", [["claude", ALICE, "wA:pA1", "lead"]], {"74": ("claude", ALICE), "2b": ("claude", CAROL)})
        self.assertIn("choices=2b@moving4,2b@mpwav", self.prompt("2b", "other").stdout)
        self.assertEqual(self.kept("moving4"), [])
        self.assertIn("prompted=queued target=2b to_harness", self.prompt("2b@moving4", "other").stdout)

    def test_a_name_on_no_server(self):
        sent = self.prompt("nobody@mpwav")
        self.assertEqual((sent.returncode, sent.stdout), (
            5, "prompted=false reason=target-name-not-found target=nobody@mpwav server=mpwav\n"))
        self.assertIn("no session has that address there", sent.stderr)
        self.assertEqual(self.kept("mpwav") + self.kept("moving4"), [])
        sent = self.prompt("nobody")                    # without a server: kept here, as before
        self.assertIn("prompted=unverified reason=target-name-not-found ref=", sent.stdout)
        self.assertIn("other servers: cnn (no session has that address there), mpwav (", sent.stderr)
        self.assertEqual(len(self.kept("moving4")), 1)
        sent = self.prompt("[2b]@elsewhere")
        self.assertIn("reason=server-not-registered", sent.stdout)

    def test_a_request_to_another_server_is_refused_by_name(self):
        asked = self.run_on("moving4", "claude:" + ALICE, "request", "2b@mpwav", "--body-stdin", text="Do it")
        self.assertEqual((asked.returncode, asked.stdout), (
            5, "request=- delivery=refused reason=request-to-another-server-unsupported server=mpwav "
               "hint=send-a-message-with-prompt\n"))
        self.assertEqual(self.kept("moving4") + self.calls(), [])

    def test_a_server_that_does_not_answer_says_why_and_nothing_counts_as_sent(self):
        for way, reason in (("off", "server-unreachable"), ("refused", "server-unreachable"),
                            ("proxied", "server-unreachable"), ("silent", "server-unreachable"),
                            ("nowhere", "server-unreachable"), ("closed", "ssh-not-open"), ("key", "ssh-host-key-unknown")):
            with self.subTest(way=way):
                self.ways({"moving4>mpwav": way})
                sent = self.prompt("2b@mpwav")
                self.assertEqual((sent.returncode, sent.stdout), (
                    5, "prompted=false reason=%s target=2b@mpwav server=mpwav\n" % reason))
                self.assertIn("not sent: mpwav - ", sent.stderr)
        self.ways({})
        (self.root / "mpwav/old").touch()
        self.assertIn("reason=hearting-too-old", self.prompt("2b@mpwav").stdout)
        self.assertEqual(self.kept("mpwav") + self.kept("moving4"), [])
        ledger = [json.loads(line) for path in (self.root / "moving4").glob(".local/state/**/peer-messages/20*/*.jsonl")
                  for line in path.read_text().splitlines()]
        self.assertEqual({row["delivery"]["status"] for row in ledger}, {"unknown"})

    def test_a_connection_that_breaks_off_is_not_called_unsent(self):
        self.ways({"moving4>mpwav": "cut"})
        sent = self.prompt("2b@mpwav")
        self.assertEqual((sent.returncode, sent.stdout), (
            5, "prompted=unverified reason=connection-lost target=2b@mpwav server=mpwav\n"))
        self.assertEqual(len(self.kept("mpwav")), 1)     # it did arrive
        self.assertIn("not confirmed: mpwav - the connection broke off; it may or may not have arrived. "
                      "Sent again, the same text can go in twice if that session has already taken it", sent.stderr)
        self.assertNotIn("not sent", sent.stderr)

    def test_a_server_that_hangs_ends_within_its_limit(self):
        self.ways({"moving4>cnn": "hang"})
        sent = self.prompt("2b")                        # mpwav answers; the search still ends
        self.assertIn("server=mpwav", sent.stdout)
        self.assertIn("not asked: cnn (no answer in time)", sent.stderr)
        self.assertLess(self.seconds, 25)

    def test_a_closed_way_back_is_said_at_once(self):
        self.ways({"mpwav>moving4": "closed"})
        sent = self.prompt("2b")
        self.assertIn("prompted=queued", sent.stdout)
        self.assertIn("no way back - mpwav cannot reach this server (ssh to it is not open)", sent.stderr)

    def test_an_untaken_message_is_told_once_to_its_sender_on_the_other_server(self):
        ref = re.search(r"ref=([0-9a-f]{32})", self.prompt("2b").stdout)[1]
        self.run_on("mpwav", None, "overdue", ref)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            row = json.loads(self.run_on("mpwav", None, "row", ref).stdout)
            if row["sender_notice_receipt"] != "server-notice-started":
                break
        self.assertEqual(row["sender_notice_receipt"], "server-notice:queued:awaiting-native-callback")
        notice, = self.take("moving4", "claude:" + ALICE)
        self.assertIn("Your peer message ref %s is still pending" % ref, notice["text"])
        self.assertEqual(notice["refs"], ["delay-notice:" + ref, ref])
        self.assertEqual(notice["from"]["server"], "mpwav")

    def test_repeated_runner_passes_tell_the_other_server_once_at_most(self):
        passes = lambda ref: json.loads(self.run_on("mpwav", None, "passes", ref).stdout)  # noqa: E731
        ref = re.search(r"ref=([0-9a-f]{32})", self.prompt("2b", "damaged").stdout)[1]
        path, = self.kept("mpwav")
        sealed = path.read_text()
        path.write_text(sealed[:40])                     # its record cannot be read: nowhere to note the notice
        self.assertEqual(passes(ref), {"told": 0, "reason": "pending-row-unreadable"})
        path.write_text(sealed)
        self.assertEqual(passes(ref)["told"], 1)
        self.assertEqual(passes(ref)["told"], 0)


if __name__ == "__main__":
    unittest.main()
