#!/usr/bin/env python3
"""``hearting session move``: whatever cuts it off, a conversation can be opened on one server at most.

Each "server" is a private HOME; rsync, sha256sum, ln and mv are the real ones. Stand-ins take the place of ssh (it
runs the command in the other HOME, or breaks off as told), Herdr, the two harnesses and ``peer-steward``: they keep
the windows of a server in its ``world.json`` and open a conversation only by the name its harness would open."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import concurrent.futures
import contextlib
import hashlib
import importlib.util
import itertools
import json
import re
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
ANN = "a1a1a1a1-0000-4000-8000-000000000001"
BEN = "b2b2b2b2-0000-4000-8000-000000000002"
COD = "0199cccc-0000-7000-8000-000000000003"
AWAY = "d4d4d4d4-0000-4000-8000-000000000004"
FILES = {ANN: ".claude/projects/-w/%s.jsonl" % ANN, BEN: ".claude/projects/-w/%s.jsonl" % BEN,
         COD: ".codex/sessions/2026/12/30/rollout-2026-12-30T01-02-03-%s.jsonl" % COD}

# ways.json, {"how", "needle", "skip"}: what becomes of the call whose command holds the needle. "before": it never ran;
# "after": it ran and its answer was lost; "late": its answer was lost and it runs when the test says so. "off": no call.
# With "stay" the server cannot be reached afterwards either.
SSH = r'''
import json, os, subprocess, sys
root, argv = os.environ["FAKE_ROOT"], sys.argv[1:]
while argv[0].startswith("-"):
    argv = argv[2 if argv[0] in ("-o", "-p", "-F", "-l") else 1:]
name, command = argv[0].split("@")[-1].split(".")[0], " ".join(argv[1:])
home, way = root + "/" + name, json.load(open(root + "/ways.json"))
env = {"HOME": home, "PATH": "/usr/local/bin:/usr/bin:/bin", "FAKE_ROOT": root, "HEARTING_TEST_ISOLATED": "1", "LANG": "C.UTF-8"}
hit = way.get("needle", "\0") in command
if hit and way.get("skip"):
    way["skip"] -= 1
    json.dump(way, open(root + "/ways.json", "w"))
    hit = False
if way.get("how") == "off" or hit and way["how"] == "before":
    code, words = 255, "ssh: connect to host %s port 22: Connection timed out\n" % name
elif hit and way["how"] == "late":
    json.dump({"command": command, "input": sys.stdin.read(), "env": env}, open(root + "/late.json", "w"))
    code, words = 255, "client_loop: send disconnect: Broken pipe\n"
else:
    done = subprocess.run(["sh", "-c", command], env=env, cwd=home, stdout=subprocess.DEVNULL if hit else None)
    code, words = (255, "client_loop: send disconnect: Broken pipe\n") if hit else (done.returncode, "")
if hit:
    json.dump({"how": "off"} if way.get("stay") else {}, open(root + "/ways.json", "w"))
sys.stderr.write(words)
sys.exit(code)
'''

WORLD = r'''
import glob, json, os, sys
home, argv = os.environ["HOME"], sys.argv[1:]
world = json.load(open(home + "/world.json"))
def save():                                      # (never half written: others read it meanwhile)
    with open(home + "/world.json.%d" % os.getpid(), "w") as file:
        json.dump(world, file)
    os.replace(file.name, home + "/world.json")
def names(sid): return glob.glob(home + "/.claude/projects/*/%s.jsonl" % sid) + glob.glob(home + "/.codex/sessions/*/*/*/rollout-*%s.jsonl" % sid)
def shelf(sid): return glob.glob(home + "/.codex/archived_sessions/rollout-*%s.jsonl" % sid)
'''

HERDR = WORLD + r'''
def out(**result): print(json.dumps({"id": "x", "result": result}))
def option(name): return argv[argv.index(name) + 1]
if not world.get("herdr", True):
    sys.exit(1)
what, verb = argv[:2]
if verb == "list":
    out(**{what + "s": world[what + "s"]})
elif verb == "create":
    world["next"] += 1
    n = world["next"]
    space = option("--workspace") if what == "tab" else "w%d" % n
    if what == "workspace":
        world["workspaces"].append({"workspace_id": space, "label": option("--label")})
    tab = {"tab_id": "%s:t%d" % (space, n), "label": option("--label") if what == "tab" else "1", "workspace_id": space}
    pane = {"pane_id": "%s:p%d" % (space, n), "tab_id": tab["tab_id"], "workspace_id": space}
    world["tabs"].append(tab); world["panes"].append(pane); save()
    out(tab=tab, root_pane=pane, workspace={"workspace_id": space})
elif verb == "rename":
    next(tab for tab in world["tabs"] if tab["tab_id"] == argv[2])["label"] = argv[3]; save()
    out()
'''

CODEX = WORLD + r'''
import signal
if argv[0] == "app-server":
    for line in sys.stdin:
        if json.loads(line).get("id") == 2:
            who = world["login"]["codex"]
            print(json.dumps({"id": 2, "result": {"account": who and {"type": "chatgpt", "email": who}}}, separators=(",", ":")), flush=True)
    sys.exit()
if "--remote" in argv and not world.get("service"):
    sys.exit("Error: failed to connect to remote app server")
sid = argv[-1]
if argv[0] == "archive" and names(sid):
    os.makedirs(home + "/.codex/archived_sessions", exist_ok=True)
    os.rename(names(sid)[0], home + "/.codex/archived_sessions/" + os.path.basename(names(sid)[0]))
    if world.get("service"):       # the shared service had the file open until now
        os.kill(world["service"], signal.SIGKILL)
elif argv[0] == "unarchive" and shelf(sid):
    os.makedirs(home + "/.codex/sessions/2026/12/30", exist_ok=True)
    os.rename(shelf(sid)[0], home + "/.codex/sessions/2026/12/30/" + os.path.basename(shelf(sid)[0]))
else:
    sys.exit("Error: no such session")
'''

CLAUDE = WORLD + r'''
who = world["login"]["claude"]
print(json.dumps({"loggedIn": bool(who), **({"email": who, "orgId": "org"} if who else {})}, indent=2))
'''

HEARTING = WORLD + r'''
import signal, time
with open(home + "/log", "a") as log:
    log.write(" ".join(argv[1:]) + "\n")
if argv[1] == "resource-observers":
    sys.exit(world.get("observers", 0))
if argv[2] == "__arrive":
    if world.get("old"):
        sys.exit("peer-steward: error: argument cmd: invalid choice: '__arrive'")
    asked = json.load(sys.stdin)
    if asked["op"] in ("supervise", "came"):       # the real command takes it over, in the state of this home
        if world.get("before_supervision"):        # (a release that does not know the word)
            print("hearting-peer-answer: " + json.dumps({"prompted": "false", "reason": "arrival-refused:ValueError"})); sys.exit()
        import subprocess
        sys.exit(subprocess.run([sys.executable, "@UTIL@/peer-steward.py", "__arrive"], input=json.dumps(asked), text=True).returncode)
    sid = asked["session"][1]
    if world.get("asks", 0) and any(pane.get("asked") == sid for pane in world["panes"]):
        world["asks"] -= 1                        # the person has not answered the folder question yet
        for pane in world["panes"]:
            if pane.get("asked") == sid and not world["asks"]:
                pane["sid"] = pane.pop("asked")
        save()
    up = any(pane.get("sid") == sid for pane in world["panes"])
    print("hearting-peer-answer: " + json.dumps({"found": {"session_id": sid}} if up else {"reason": "target-session-ended"}))
elif argv[2] == "start":
    assert not [key for key in os.environ if key.endswith("_SESSION_ID")]
    sid, kind = argv[-1], argv[argv.index("--kind") + 1]
    if not names(sid):
        sys.exit("started=false reason=no-such-conversation")
    if "--pane" in argv:
        pane = next(one for one in world["panes"] if one["pane_id"] == argv[argv.index("--pane") + 1])
    else:
        beside = next(one for one in world["panes"] if one["pane_id"] == argv[argv.index("--beside") + 1])
        world["next"] += 1
        pane = {**beside, "pane_id": "%s:p%d" % (beside["workspace_id"], world["next"])}
        world["panes"].append(pane)
    for old in ("sid", "asked"):
        pane.pop(old, None)
    pane.update({"agent": kind, "name": argv[3], "asked" if world.get("asks") else "sid": sid}); save()
    if world.get("gives_up"):                      # a slow window: its command has stopped waiting for it
        print("started=false reason=timeout"); sys.exit(1)
    print("started=true agent=%s" % kind + (" ready=false reason=native-trust-wait" if world.get("asks") else ""))
elif argv[2] == "retire":                         # (here alone: the driver sends the real command's calls to it)
    pane = next(one for one in world["panes"] if one["pane_id"] == argv[3])
    if world.get("declines"):
        print("retired=false reason=retire-declined-background-work stopped-background=" + json.dumps(world["declines"]) + " agent=claude"); sys.exit()
    if world.get("stubborn"):
        print("retired=false reason=agent-working pending=true request_id=retire-test"); sys.exit()
    for path in names(pane["sid"]):
        with open(path, "a") as file:              # what a harness still writes as it ends
            file.write('{"type":"last"}\n')
    if world.get("interrupted"):
        os.kill(os.getppid(), signal.SIGTERM); time.sleep(0.3)
    world["panes"].remove(pane); save()
    print("retired=true reason=normal-exit")
elif argv[2] == "prompt":
    with open(home + "/letters", "a") as file:
        file.write(argv[3] + "\n" + sys.stdin.read())
'''

# The command itself, with what it reads of live processes taken from the world, and a kill at a named step.
DRIVER = r'''
import json, os, signal, sys, time, types
sys.path.insert(0, "@UTIL@")
import peer_address, peer_servers, session_move
home, (cut, *argv) = os.environ["HOME"], sys.argv[1:]
def world(): return json.load(open(home + "/world.json"))
def sessions():                                    # ("born": the number its window had when the process started)
    return [{"harness": one["agent"], "sid": sid, "pid": 1, "binding": {},
             "env": {**os.environ, "HERDR_PANE_ID": one.get("born", one["pane_id"])}}
            for one in world()["panes"] if one.get("sid") for sid in (one["sid"], *([""] if one["pane_id"] in world().get("forks", []) else []))]
peer_address.native_sessions = sessions
peer_address.presence = lambda h, sid, **_: "present" if sid in world().get("alive", []) or any(
    one.get("sid") == sid for one in world()["panes"]) else "absent"
session_move._programs = lambda window: world().get("programs", {}).get(window.sid, "")
load = session_move._load_steward
def steward():
    module = load()
    def waits(identity, blockers=None, stays=None):   # (its own turn hides the rest, as in the real one)
        if identity["session_id"] in world().get("answers", []):
            return "agent-%s-herdr-corroboration" % world().get("turn", "working")
        return at_rest(identity["session_id"], blockers, stays)
    def readiness(pane, state, *, expected_sid, target_observation, stays, **_):
        assert state == target_observation[0] == "idle"
        work = []
        reason = at_rest(expected_sid, work, stays)
        return types.SimpleNamespace(state="pending" if reason else "ready", reason=reason, blockers=tuple(work))
    def at_rest(sid, blockers, stays):                # ("busy": what each look in turn says, then nothing any more)
        blockers += [tuple(one) for one in world().get("work", {}).get(sid, [])]
        runs = world().get("runs", {}).get(sid, [])
        blockers += [tuple(one[:3]) for one in runs if stays is None]
        if stays is not None:
            stays += [types.SimpleNamespace(attempt_id=one[0], route_id=one[1], process=one[2], delivery=(one + [""])[3]) for one in runs]
        said = world().get("busy", {}).get(sid, [])[looks.count(sid):]
        looks.append(sid)
        return said[0] if said else "bound-registered-work-pending" if blockers else ""
    module.window_waits_on, module._pane_readiness = waits, readiness
    module._retire_target = lambda pane: ("working", {}, 0, None)
    module._retire_foreground = lambda pane, harness: {"pane": pane}
    module._retire_seat = lambda seen: seen
    module._retire_screen_reason = lambda pane, harness, seat: world().get("screen", {}).get(seat["pane"], "")
    return module
looks = []
session_move._load_steward = steward
session_move.LOOK_AGAIN_SECONDS = 0.1
session_move._STEWARD = [home + "/.local/bin/hearting", "run", "peer-steward"]
session_move._BEHIND = [sys.executable, "-c", sys.orig_argv[2], "-", "--behind"]
if world().get("no_process"):
    session_move._BEHIND = [home + "/no-such-program"]
session_move.ANSWER_SECONDS = world().get("patience", 60)
session_move.CLOSE_SECONDS, session_move.OPEN_SECONDS, session_move.EXIT_SECONDS = 3, 60, 2
peer_servers.FIND_SECONDS = 30                    # (a busy machine is not a server that is away)
if cut != "-":                                     # "_send:2:before": killed as the second call of that step begins
    step, number, when = cut.split(":")
    real, calls = getattr(session_move, step), []
    def killed(*args):
        calls.append(1)
        if len(calls) == int(number) and when == "before":
            os.kill(os.getpid(), signal.SIGKILL)
        done = real(*args)
        if len(calls) == int(number):
            os.kill(os.getpid(), signal.SIGKILL if when == "after" else signal.SIGTERM)
        return done
    setattr(session_move, step, killed)
if world().get("at_unlink"):                       # [the end of a file's path, "fail" or "kill"]: what becomes of removing it
    import pathlib
    unlink = pathlib.Path.unlink
    def cut_off(path, *args, **kwargs):
        name, how = world()["at_unlink"]
        if str(path).endswith(name):
            if how == "kill":
                os.kill(os.getpid(), signal.SIGKILL)
            raise OSError("no removing now")
        return unlink(path, *args, **kwargs)
    pathlib.Path.unlink = cut_off
def pausing(step, real):                           # the process left behind waits before the named step
    def paused(*args):
        while world().get("pause") == step:
            open(home + "/paused", "w").close()
            time.sleep(0.05)
        return real(*args)
    return paused
for step in ("_let_go", "_hand_over", "_tell_and_open") if argv[:1] == ["--behind"] else ():
    setattr(session_move, step, pausing(step, getattr(session_move, step)))
real_send = session_move._send
def send(host, window):                            # the open window goes on writing while its first copy is made
    real_send(host, window)
    if window.live:
        with open(home + "/" + window.file, "a") as file:
            file.write('{"type":"meanwhile"}\n')
session_move._send = send
if argv[:1] == ["--behind"]:                        # the process that was left: who it is, for the test
    with open(os.environ["FAKE_ROOT"] + "/behind.new", "w") as file:
        json.dump({"pid": os.getpid(), "env": dict(os.environ)}, file)
    os.replace(file.name, os.environ["FAKE_ROOT"] + "/behind.json")
    sys.exit(session_move._behind(*argv[1:]))
dry = "--dry-run" in argv
sys.exit(session_move.move([one for one in argv if one != "--dry-run"], "node-c", dry))
'''


@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("rsync"), "Linux servers with rsync")
class SessionMoveTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.here, self.there = self.root / "node-b", self.root / "node-c"
        self.work = self.root / "work"
        self.work.mkdir()
        self.program(self.root / "bin/ssh", SSH)
        self.ways()
        for home in (self.here, self.there):
            for name, text in (("herdr", HERDR), ("codex", CODEX), ("claude", CLAUDE), ("hearting", HEARTING.replace("@UTIL@", str(HERE)))):
                self.program(home / ".local/bin" / name, text)
            # One network disk on both servers, and room enough unless a test says otherwise.
            self.program(home / ".local/bin/df", 'import os, sys\nhome = os.environ["HOME"]\n'
                         'disk, free = open(home + "/disk").read().split()\n'
                         'print("Filesystem blocks Used Available Capacity Mounted\\n%s 1 1 %s 1%% /" % (disk, free))\n')
            (home / "disk").write_text("nas:/volume 90000000")
            (home / ".config/hearting").mkdir(parents=True)
            (home / ".config/hearting/compute-hosts.yaml").write_text(
                "schema_version: 1\nrun_root: /tmp/runs\nhosts:\n" + "".join(
                    "  %s:\n    ssh_host: %s\n    ssh_user: u\n" % (one, "local" if one == home.name else one + ".test")
                    for one in ("node-b", "node-c")))
        login = {"claude": "me@example.test", "codex": "me@example.test"}
        self.world(self.there, login=login, panes=[], tabs=[], workspaces=[{"workspace_id": "w9", "label": "lab"}], next=20)
        self.world(self.here, login=login, next=40, workspaces=[{"workspace_id": "w1", "label": "lab"}],
                   tabs=[{"tab_id": "w1:t2", "label": "음성 실험", "workspace_id": "w1"}], panes=[
            {"pane_id": "w1:p%d" % at, "tab_id": "w1:t2", "workspace_id": "w1", "agent": agent, "sid": sid}
            for at, agent, sid in ((3, "claude", ANN), (4, "claude", BEN), (5, "codex", COD))])
        for sid, name in FILES.items():
            path = self.here / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('{"type":"first","payload":{"cwd":"%s"}}\n' % self.work + '{"text":"배 pear"}\n' * 2000)
        beside = self.here / FILES[ANN][:-6] / "tool-results"
        beside.mkdir(parents=True)
        (beside / "one.txt").write_text("result")
        tags = self.here / ".local/state/agent-fleet"
        tags.mkdir(parents=True)
        (tags / "tag-assignments.json").write_text(json.dumps({"version": 1, "assignments": [
            {"harness": harness, "session_id": sid, "tag": tag, "first_seen": 1, "started_at": 1}
            for tag, harness, sid in (("74", "claude", ANN), ("b2", "claude", BEN), ("a1", "codex", COD), ("5f", "claude", AWAY))]}))

    def program(self, path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!%s\n%s" % (sys.executable, text))
        path.chmod(0o755)

    def ways(self, **way):
        (self.root / "ways.json").write_text(json.dumps(way))

    def world(self, home, **changes):
        path = home / "world.json"
        world = {**(json.loads(path.read_text()) if path.exists() else {}), **changes}
        if changes:
            path.with_suffix(".new").write_text(json.dumps(world))
            path.with_suffix(".new").replace(path)
        return world

    def move(self, *argv, cut="-", lang="en", **typed_in):
        """``typed_in``: the session and the window that the environment names; else a shell with an ended session's."""
        env = {"HOME": str(self.here), "PATH": "%s:%s:/usr/local/bin:/usr/bin:/bin" % (self.root / "bin", self.here / ".local/bin"), "FAKE_ROOT": str(self.root),
               "HEARTING_TEST_ISOLATED": "1", "LANG": "C.UTF-8", "FLEET_NOW_LANG": lang, "PYTHONDONTWRITEBYTECODE": "1",
               **(typed_in or {"CLAUDE_CODE_SESSION_ID": AWAY, "HERDR_PANE_ID": "w1:p3"})}
        done = subprocess.run([sys.executable, "-c", DRIVER.replace("@UTIL@", str(HERE)), cut, *argv], env=env,
                              capture_output=True, text=True, timeout=120, cwd=self.root)
        self.assertNotIn("Traceback", done.stderr)
        self.one_home()
        return done

    def from_there(self):
        """The next command is typed on the other server: the two folders change places."""
        for path in (self.here / ".config", self.there / ".config"):
            shutil.rmtree(path)
        self.here.rename(self.root / "x"), self.there.rename(self.here), (self.root / "x").rename(self.there)
        for home in (self.here, self.there):
            (home / ".config/hearting").mkdir(parents=True)
            (home / ".config/hearting/compute-hosts.yaml").write_text(
                "schema_version: 1\nrun_root: /tmp/runs\nhosts:\n" + "".join(
                    "  %s:\n    ssh_host: %s\n    ssh_user: u\n" % (one, "local" if one == home.name else one + ".test")
                    for one in ("node-b", "node-c")))

    def openable(self, home, sid):
        """The names that make a server the home of this conversation."""
        return [path for at in (".claude/projects/*/%s.jsonl", ".codex/sessions/*/*/*/rollout-*%s.jsonl",
                                ".codex/archived_sessions/rollout-*%s.jsonl") for path in home.glob(at % sid)]

    def windows(self, home):
        return sorted(pane.get("sid") or pane.get("asked") for pane in self.world(home)["panes"] if pane.get("agent"))

    def one_home(self):
        """What must hold whenever anybody looks: one name at most, and one window at most."""
        for sid in FILES:
            self.assertLessEqual(len(self.openable(self.here, sid)) + len(self.openable(self.there, sid)), 1, sid)
        both = self.windows(self.here) + self.windows(self.there)
        self.assertEqual(len(both), len(set(both)), both)

    def assert_there(self, sids=(ANN, BEN, COD)):
        """Open there, whole, with what was written until the window closed; here only the renamed file is left."""
        self.assertEqual(self.windows(self.there), sorted(sids))
        self.assertFalse(set(self.windows(self.here)) & set(sids))
        for sid in sids:
            path, = self.openable(self.there, sid)
            kept = [one for one in self.here.rglob("*%s.jsonl.moved-node-c-*" % sid)]
            self.assertEqual(len(kept), 1, kept)
            self.assertEqual(*(hashlib.sha256(one.read_bytes()).hexdigest() for one in (path, *kept)))
            self.assertTrue(path.read_text().endswith('{"type":"last"}\n'))
            self.assertEqual(self.openable(self.here, sid), [])
        if ANN in sids:
            self.assertEqual((self.there / FILES[ANN][:-6] / "tool-results/one.txt").read_text(), "result")
            self.assertFalse((self.here / FILES[ANN][:-6]).exists())
        left = [str(one) for sid in sids for home, end in ((self.there, ".moving-"), (self.here, ".closing-"), (self.here, ".back-"))
                for one in home.rglob("*%s*%s*" % (sid, end))]
        self.assertEqual(left, [])

    def snapshot(self):
        """Every file below both homes that is not the stand-ins' own log or the state readers keep."""
        return {str(path): path.read_bytes() for home in (self.here, self.there) for path in home.rglob("*")
                if path.is_file() and path.name != "log" and ".local/state" not in str(path)}

    def state(self):
        """Every file and folder of this server's state, and when each was last written."""
        return {str(path): path.stat().st_mtime_ns for path in (self.here / ".local/state").rglob("*")}

    # --- the whole way ---

    def test_a_tab_moves_with_its_conversations(self):
        done = self.move(lang="ko")                       # without an address: the tab it is typed in
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assert_there()
        self.assertTrue(done.stdout.startswith("node-c 서버를 살핍니다.\nnode-c 서버로 옮깁니다 — 탭 「음성 실험」, 쉬는 창 3개"), done.stdout)
        self.assertIn("  [74] Claude  %s\n" % self.work, done.stdout)
        self.assertRegex(done.stdout, r"복사 \d+초 → 이쪽 창 닫음 → node-c에서 창 3개가 열렸습니다\(\d\d:\d\d:\d\d\)\.\n$")
        there = self.world(self.there)
        tab, = there["tabs"]
        self.assertEqual((tab["label"], tab["workspace_id"], {pane["tab_id"] for pane in there["panes"]}),
                         ("음성 실험", "w9", {tab["tab_id"]}))
        started = [line for line in (self.there / "log").read_text().splitlines() if " start " in line]
        self.assertEqual([line.split()[-1] for line in started], [ANN, COD, BEN])      # each harness's first window first
        self.assertEqual(["--beside" in line for line in started], [False, True, True])
        self.assertIn("resource-observers", (self.there / "log").read_text())
        again = self.move("w1:t2")                        # typed once more: nothing is left to do
        self.assertEqual(again.returncode, 0, again.stdout)
        self.assert_there()

    def test_there_and_back(self):
        self.assertEqual(self.move("74", "a1").returncode, 0)
        self.assert_there((ANN, COD))
        self.assertEqual(self.windows(self.here), [BEN])
        self.from_there()
        done = self.move("claude:" + ANN, "codex:" + COD)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.windows(self.there), sorted((ANN, BEN, COD)))
        self.assertEqual(self.windows(self.here), [])

    def test_the_shared_codex_service_lets_go_first(self):
        path = self.here / FILES[COD]
        with subprocess.Popen(["tail", "-f", str(path)], stdout=subprocess.DEVNULL) as holder:
            self.addCleanup(holder.kill)
            self.world(self.here, service=holder.pid)
            done = self.move("a1")
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertEqual(holder.wait(5), -signal.SIGKILL)
        self.assert_there((COD,))

    def test_a_file_somebody_still_holds_is_not_let_go(self):
        with open(self.here / FILES[ANN]):                # (this very process)
            done = self.move("74")
        self.assertEqual(done.returncode, 1)
        self.assertIn("Not moved to node-c ([74] Claude: ", done.stdout)
        self.assertEqual(self.windows(self.here), sorted((ANN, BEN, COD)))

    def test_one_press_opens_the_rest(self):
        self.world(self.there, asks=2)
        done = self.move("74", "b2")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(done.stdout.count("asks there whether you trust"), 1)
        log = (self.there / "log").read_text().splitlines()
        first, second = [at for at, line in enumerate(log) if " start " in line]
        self.assertGreaterEqual(sum("__arrive" in line for line in log[first:second]), 2)
        self.assert_there((ANN, BEN))

    def test_a_window_that_comes_up_after_its_command_gave_up_is_open(self):
        self.world(self.there, asks=2, gives_up=True)
        done = self.move("74")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertNotIn("asks there whether you trust", done.stdout)
        self.assert_there((ANN,))

    def test_a_server_that_cannot_watch_runs_is_only_told_of(self):
        self.world(self.there, observers=2, workspaces=[])
        done = self.move("74")
        self.assertEqual(done.returncode, 0)
        self.assertIn("node-c did not start watching the runs", done.stdout)
        self.assertEqual(self.world(self.there)["workspaces"][0]["label"], "lab")      # made there, as it was missing
        self.assertEqual(self.world(self.there)["tabs"][0]["label"], "음성 실험")

    # --- typed by the agent in one of the windows ---

    IN_ANN = {"CLAUDE_CODE_SESSION_ID": ANN, "HERDR_PANE_ID": "w1:p3"}

    def until(self, check, seconds=90):
        end = time.monotonic() + seconds
        while not check():
            self.assertLess(time.monotonic(), end)
            time.sleep(0.1)

    def behind(self):
        """The process that was left behind, as it said itself."""
        self.until((self.root / "behind.json").exists)
        return json.loads((self.root / "behind.json").read_text())

    def is_over(self, behind):
        self.until(lambda: not os.path.exists("/proc/%d/cwd" % behind["pid"]))

    def test_a_window_moves_the_tab_it_is_in_once_it_has_answered(self):
        self.world(self.here, answers=[ANN])
        before = self.snapshot()
        done = self.move("--dry-run", **self.IN_ANN)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(done.stdout.endswith("This window is still answering. A move starts once it has ended its answer.\n"), done.stdout)
        self.assertFalse((self.root / "behind.json").exists())
        done = self.move(lang="ko", **self.IN_ANN)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("쉬는 창 3개", done.stdout)
        self.assertIn("\n이 창이 답을 마치면 node-c 서버로 옮깁니다. 지금 차례를 끝내세요.", done.stdout)
        behind = self.behind()
        self.assertEqual({"CLAUDE_CODE_SESSION_ID", "HERDR_PANE_ID"} & set(behind["env"]), set())
        stat = Path("/proc/%d/stat" % behind["pid"]).read_text().rsplit(")", 1)[1].split()
        self.assertEqual(int(stat[3]), behind["pid"])     # a session of its own, and what started it has ended
        again = self.move("74", **self.IN_ANN)            # typed again in the same answer: one waits already
        self.assertEqual(again.returncode, 1, again.stdout)
        self.assertIn("An earlier move of these windows still waits or runs; this one was not added.", again.stdout)
        time.sleep(1)
        self.assertEqual(self.snapshot(), before)         # while it answers, nothing is moved
        panes = self.world(self.here)["panes"]            # a window that came to the tab since then stays
        self.world(self.here, answers=[], panes=[*panes, {**panes[0], "pane_id": "w1:p8", "sid": AWAY}])
        self.is_over(behind)
        self.assert_there()
        self.assertEqual(self.windows(self.here), [AWAY])
        self.assertFalse((self.here / "letters").exists())

    def test_two_commands_at_the_same_moment_leave_one_process_to_do_it(self):
        self.world(self.here, answers=[ANN])
        with concurrent.futures.ThreadPoolExecutor() as pool:
            done = list(pool.map(lambda _: self.move("74", **self.IN_ANN), range(4)))
        self.assertEqual(sorted(one.returncode for one in done), [0, 1, 1, 1])
        self.assertEqual(sum("An earlier move" in one.stdout for one in done), 3)
        self.assertEqual(len(self.left_behind()), 1)
        self.world(self.here, answers=[])
        self.until(lambda: not self.left_behind())
        self.assert_there((ANN,))
        self.assertFalse((self.here / "letters").exists())

    def test_a_conversation_that_is_being_moved_is_moved_by_nobody_else(self):
        def check(test, step):
            test.world(test.here, answers=[ANN, COD], pause=step)
            test.assertEqual(test.move("74", "b2", **test.IN_ANN).returncode, 0)
            behind = test.behind()
            test.world(test.here, answers=[COD])          # it closes both windows, and stops before that step
            test.until((test.here / "paused").exists)
            before = test.snapshot()
            for typed_in in ({}, {"CODEX_THREAD_ID": COD}):                             # in a shell, and by another agent
                done = test.move(*(("a1", "b2") if typed_in else ("b2",)), **typed_in)
                test.assertEqual(done.returncode, 1, done.stdout)
                test.assertIn("An earlier move of these windows still waits or runs", done.stdout)
            test.assertEqual(test.snapshot(), before)
            test.world(test.here, pause="")
            test.is_over(behind)
            test.assert_there((ANN, BEN))
            test.assertEqual(test.windows(test.here), [COD])
            test.world(test.here, answers=[])
            test.assertEqual(test.move("a1", "b2").returncode, 0)                       # by now it can be asked again
            test.assert_there()

        self.each(check, [("_let_go",), ("_hand_over",), ("_tell_and_open",)])

    def left_behind(self):
        """The processes that were left behind and still run, by the home folder they run in."""
        found = []
        for one in Path("/proc").iterdir():
            try:
                if one.name.isdigit() and b"\0--behind\0" in (one / "cmdline").read_bytes() and os.readlink(one / "cwd") == os.path.realpath(self.here):
                    found.append(int(one.name))
            except OSError:
                pass
        return found

    def test_a_process_that_cannot_be_started_is_said_for_what_it_is(self):
        self.world(self.here, answers=[ANN], no_process=True)
        done = self.move("74", **self.IN_ANN)
        self.assertEqual(done.returncode, 1)
        self.assertIn("Not moved. The windows here are as they were.\n  [Errno 2] No such file or directory", done.stdout)
        self.assertNotIn("An earlier move", done.stdout)

    def test_what_else_keeps_the_window_that_asks_is_said_right_away(self):
        self.world(self.here, answers=[ANN], work={ANN: [["att-1", "rt-77", "open"]]})       # its own turn hides it
        self.refused("[74] Claude - work it started is still open: rt-77", **self.IN_ANN)
        self.world(self.here, work={}, answers=[ANN, BEN])
        self.refused("[b2] Claude - not at rest, or something waits in the window (the session is still in a turn or waiting for an answer)", **self.IN_ANN)
        for turn in ("working", "blocked"):               # a form or a draft in it is no part of the turn
            for shows, words in (("form-open", "a choice or confirmation dialog is open"), ("draft", "the input box holds unsent text")):
                self.world(self.here, answers=[ANN], turn=turn, screen={"w1:p3": shows})
                self.refused("[74] Claude - not at rest, or something waits in the window (%s)" % words, **self.IN_ANN)
        self.world(self.here, answers=[ANN], screen={}, runs={ANN: [["att-3", "", "live"]]})
        done = self.move("--dry-run", **self.IN_ANN)
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("the window is told on node-c when it ends: att-3", done.stdout)

    def test_the_window_that_asked_is_told_why_it_was_not_moved(self):
        def check(test, happens, words):
            test.world(test.here, answers=[ANN], patience=2)
            test.assertEqual(test.move("74", "b2", **test.IN_ANN).returncode, 0)
            behind = test.behind()
            happens(test)
            test.is_over(behind)
            address, text = (test.here / "letters").read_text().split("\n", 1)
            test.assertEqual(address, "claude:" + ANN)
            test.assertTrue(text.startswith("The move to node-c that was asked for in this window did not come through."), text)
            test.assertIn(words, text)
            test.assertEqual((test.windows(test.here), test.windows(test.there)), (sorted(FILES), []))

        self.each(check, [
            (lambda test: None, "[74] Claude - not at rest, or something waits in the window (the session is still in a turn"),  # it goes on
            (lambda test: test.world(test.here, answers=[], programs={BEN: "make (1 min)"}),
             "[b2] Claude - commands nobody registered still run in this window: make (1 min)"),
            (lambda test: (test.ways(how="before", needle="rsync --server"), test.world(test.here, answers=[])),
             "Not moved to node-c (")])

    def test_this_tab_is_the_one_of_the_session_that_asks(self):
        panes = self.world(self.here)["panes"]
        panes[1]["tab_id"] = "w1:t9"                      # the window that once started Codex's shared service
        self.world(self.here, panes=panes, answers=[COD])
        for inherited in ("w1:p4", "w1:p1"):              # it is open in another tab, or closed since
            with self.subTest(inherited):
                done = self.move("--dry-run", CODEX_THREAD_ID=COD, HERDR_PANE_ID=inherited)
                self.assertEqual(done.returncode, 0, done.stdout)
                self.assertIn("  [74] Claude  %s\n  [a1] Codex  %s\n" % (self.work, self.work), done.stdout)
                self.assertNotIn("[b2]", done.stdout)
        self.world(self.here, alive=[AWAY])               # a session that lives in no window here has no tab
        self.refused("claude:%s: no conversation to move was found" % AWAY, argv=(), CLAUDE_CODE_SESSION_ID=AWAY, HERDR_PANE_ID="w1:p4")
        done = self.move("--dry-run", HERDR_PANE_ID="w1:p4")                          # a plain shell: the tab it is in
        self.assertIn("1 window(s) at rest", done.stdout)
        self.assertIn("[b2] Claude", done.stdout)

    def test_one_look_that_misses_the_window_does_not_end_the_wait(self):
        self.world(self.here, answers=[ANN])
        self.assertEqual(self.move("74", **self.IN_ANN).returncode, 0)
        behind = self.behind()
        for herdr, panes in ((False, None), (True, [])):  # Herdr did not answer; its list lacked the window
            kept = self.world(self.here)["panes"]
            self.world(self.here, herdr=herdr, alive=[ANN], **({} if panes is None else {"panes": panes}))
            time.sleep(3)
            self.assertFalse((self.here / "letters").exists())
            self.world(self.here, herdr=True, panes=kept, alive=[])
        self.world(self.here, answers=[])
        self.is_over(behind)
        self.assertFalse((self.here / "letters").exists())
        self.assert_there((ANN,))

    def test_a_window_that_is_just_starting_a_command_is_still_that_window(self):
        self.world(self.here, forks=["w1:p3"])            # a second process of its harness, not yet the command
        self.assertEqual(self.move("w1:t2").returncode, 0)
        self.assert_there()

    def test_a_window_that_was_put_into_another_tab(self):
        panes = self.world(self.here)["panes"]
        panes[2].update(born="w7:p1", agent_session={"agent": "codex", "kind": "id", "value": COD})
        other = {"pane_id": "w7:p1", "tab_id": "w7:t1", "workspace_id": "w7"}         # its old number is another's by now
        self.world(self.here, panes=[*panes, other])
        self.refused("w1:p5 Codex: no conversation to move was found", argv=("w1:p5",))
        self.world(self.here, panes=panes)
        self.assertEqual(self.move("w1:t2").returncode, 0)
        self.assert_there()

    # --- cut off ---

    def each(self, check, cases):
        """``check(test, *case)`` on two servers of its own for every case, some at a time."""
        def run(case):
            test = type(self)()
            try:
                test.setUp()
                check(test, *case)
            except AssertionError as failed:
                return failed
            finally:
                test.doCleanups()

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            for case, failed in zip(cases, pool.map(run, cases)):
                with self.subTest(case):
                    if failed:
                        raise failed

    def goes_on(self, address="w1:t2"):
        """The same command again: everything is open there, or everything is open here again."""
        self.ways()
        done = self.move(address)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assert_there()

    def test_killed_at_every_step_the_same_command_finishes(self):
        def check(test, _name, cut):
            test.assertEqual(test.move("w1:t2", cut=cut).returncode, -signal.SIGKILL)
            test.goes_on()

        self.each(check, [
            ("looking", "_look:1:before"), ("first copy", "_send:1:after"), ("second first copy", "_send:3:before"),
            ("before the first window closes", "_close:1:before"), ("between two windows", "_close:2:before"), ("all closed, names on", "_let_go:1:before"),
            ("one name off", "_let_go:2:before"), ("names off, rest unsent", "_send:4:before"),
            ("rest sent", "_send:6:after"), ("one handed over", "_hand_over:1:after"),
            ("all handed over", "_tell_and_open:1:before"), ("one open", "_start:1:after")])

    def test_asked_to_stop_it_goes_back_here(self):
        def check(test, cut):
            done = test.move("w1:t2", cut=cut)
            test.assertEqual(done.returncode, 1, done.stdout)
            test.assertEqual((test.windows(test.here), test.windows(test.there)), (sorted(FILES), []))
            test.assertEqual({tab["label"] for tab in test.world(test.here)["tabs"]}, {"음성 실험"})
            test.goes_on()                                # by the old address of a window that has a new one now

        self.each(check, [("_send:2:stop",), ("_close:1:stop",), ("_let_go:2:stop",), ("_send:5:stop",)])

    def test_a_stop_while_a_window_closes_opens_it_again(self):
        self.world(self.here, interrupted=True)
        done = self.move("w1:t2")
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("Not moved to node-c (it was told to stop).", done.stdout)
        self.assertEqual((self.windows(self.here), self.windows(self.there)), (sorted(FILES), []))
        self.assertEqual({pane["tab_id"] for pane in self.world(self.here)["panes"]}, {"w1:t2"})   # back in its tab
        self.world(self.here, interrupted=False)
        self.goes_on()

    def test_the_connection_breaks_off_while_looking(self):
        before = self.snapshot()
        self.ways(how="before", needle="__arrive")
        self.assertEqual(self.move("w1:t2").returncode, 1)
        self.assertEqual({**self.snapshot()}, before)
        self.goes_on()

    def test_the_connection_breaks_off_while_sending(self):
        def check(test, _name, skip, stay):
            test.ways(how="before", needle="rsync --server", skip=skip, stay=stay)
            done = test.move("w1:t2")
            test.assertEqual(done.returncode, 1, done.stdout)
            test.assertRegex(done.stdout, r"Not moved to node-c \(.+\)\.")
            # No hand-over was asked for, so they open here again without asking the other server.
            test.assertEqual((test.windows(test.here), test.windows(test.there)), (sorted(FILES), []))
            test.goes_on()

        self.each(check, [(name, skip, stay) for name, skip in (("first copy", 1), ("the rest", 5)) for stay in (False, True)])

    def test_no_answer_to_the_hand_over(self):
        def check(test, how, stay, code):
            test.ways(how=how, needle="sha256sum --quiet", stay=stay)
            done = test.move("74", "b2", "a1")
            test.assertEqual(done.returncode, code, done.stdout)
            if stay:                                      # nobody can say: open nowhere
                test.assertIn("Nobody can say whether node-c has taken these: [74] Claude", done.stdout)
                test.assertEqual(test.windows(test.here) + test.windows(test.there), [])
                test.assertEqual(test.move("w1:t2").returncode, 3)
                test.assertEqual(test.windows(test.here) + test.windows(test.there), [])
            elif code:                                    # it never got there: that one is open here, the others there
                test.assertIn("Not moved to node-c (the connection broke off: [74] Claude).", done.stdout)
                test.assertEqual((test.windows(test.here), test.windows(test.there)), ([ANN], sorted((BEN, COD))))
            test.goes_on()

        self.each(check, [("after", False, 0), ("before", False, 1), ("after", True, 3), ("before", True, 3)])

    def test_a_hand_over_that_comes_late_changes_nothing(self):
        def check(test, cut):
            test.ways(how="late", needle="sha256sum --quiet")
            if cut:                                       # killed while it waited; the next run can only go back
                test.assertEqual(test.move("74", cut="_settle:1:before").returncode, -signal.SIGKILL)
                test.world(test.there, login={"claude": None, "codex": None})
            test.assertEqual(test.move("74").returncode, 1)
            test.assertEqual(test.windows(test.here), sorted(FILES))
            late = json.loads((test.root / "late.json").read_text())
            subprocess.run(["sh", "-c", late["command"]], input=late["input"], env=late["env"], cwd=test.there,
                           text=True, capture_output=True, timeout=30)
            test.one_home()

        self.each(check, [(False,), (True,)])

    def close_by_hand(self, sid, **elsewhere):
        """The person ends that session; ``alive``: and goes on with it outside these windows."""
        panes = [pane for pane in self.world(self.here)["panes"] if pane.get("sid") != sid]
        self.world(self.here, panes=panes, **elsewhere)

    def test_a_conversation_the_person_closed_is_not_taken_for_one_of_this_command(self):
        def check(test, setback, alive, herdr):
            if setback == "copying":                      # it stopped before any window was closed
                test.ways(how="before", needle="rsync --server", skip=3)
                test.assertEqual(test.move("w1:t2").returncode, 1)
            elif setback == "killed":                     # and so did this one
                test.assertEqual(test.move("w1:t2", cut="_close:1:before").returncode, -signal.SIGKILL)
            elif setback == "killed going back":          # only the first of them was open here again by then
                test.ways(how="before", needle="rsync --server", skip=5)
                test.assertEqual(test.move("w1:t2", cut="_start:2:before").returncode, -signal.SIGKILL)
                test.assertEqual(test.windows(test.here), [ANN])
            elif setback == "stopped":                    # it closed them, went back and opened them here again
                test.assertEqual(test.move("w1:t2", cut="_let_go:2:stop").returncode, 1)
            else:                                         # the same, and the other server could not be told
                test.ways(how="before", needle="rsync --server", skip=5, stay=True)
                test.assertEqual(test.move("w1:t2").returncode, 1)
                test.ways()
            test.close_by_hand(ANN, alive=[ANN] if alive else [])
            test.world(test.there, herdr=herdr)
            before = test.snapshot()
            done = test.move("w1:t2")
            if herdr:
                test.assertEqual(done.returncode, 0, done.stdout)
                test.assertIn("2 window(s) at rest", done.stdout)
                test.assert_there((BEN, COD))
            else:
                test.assertEqual(done.returncode, 1, done.stdout)
                test.assertTrue(done.stdout.startswith(
                    "Looking at node-c.\nNot moved. The windows here are as they were.\n"), done.stdout)
                test.assertEqual(test.snapshot(), before)
            test.assertEqual(test.openable(test.here, ANN), [test.here / FILES[ANN]])
            test.assertNotIn(ANN, test.windows(test.here) + test.windows(test.there))

        self.each(check, [(setback, alive, herdr) for setback in ("copying", "killed", "stopped", "cut off")
                          for alive, herdr in ((False, True), (False, False), (True, True))]
                  + [("killed going back", False, True)])

    def test_a_conversation_that_came_home_and_was_ended_stays(self):
        path = self.here / FILES[ANN]                     # it was let go to that server once, and is back since
        shutil.copy(path, "%s.moved-node-c-w1.t2.p3.1700000000" % path)
        os.symlink(path.name, "%s.closing-node-c-w1.t2.p3.1700000000" % path)
        self.close_by_hand(ANN)
        for address in ("w1:p3", "74"):
            self.refused("%s: no conversation to move was found" % address, argv=(address,))
        self.assertEqual(self.move("w1:t2").returncode, 0)
        self.assert_there((BEN, COD))
        self.assertTrue(path.exists())

    def test_a_session_that_runs_elsewhere_by_now_stays(self):
        self.assertEqual(self.move("w1:t2", cut="_close:2:before").returncode, -signal.SIGKILL)
        self.assertEqual(self.windows(self.here), sorted((BEN, COD)))
        self.world(self.here, alive=[ANN])                # closed by that run, then opened outside these windows
        self.refused("[74] Claude - its session is running outside these windows")

    def test_a_conversation_that_went_on_to_a_third_server_stays_there(self):
        def check(test, reachable):
            test.assertEqual(test.move("74").returncode, 0)
            path, = test.openable(test.there, ANN)        # what the same command does there on its way to a third one
            path.rename("%s.moved-node-d-w9.t21.p21.%d" % (path, time.time() + 60))
            test.world(test.there, panes=[], herdr=reachable, login={"claude": None, "codex": None})
            before = test.snapshot()
            for extra in ((), ("--dry-run",)):
                done = test.move("74", *extra)
                test.assertEqual(done.returncode, 0 if extra else 3, done.stdout)
                test.assertEqual(done.stdout, "Looking at node-c.\n"
                                 "[74] Claude went on from node-c to node-d; nothing was changed for it here.\n")
            test.assertEqual(test.snapshot(), before)

        self.each(check, [(True,), (False,)])

    def test_an_earlier_stay_there_is_not_taken_for_this_one(self):
        old = self.there / (FILES[ANN] + ".moved-node-b-w9.t1.p1.1700000000")
        old.parent.mkdir(parents=True)
        old.write_text("what it was then")
        self.ways(how="before", needle="sha256sum --quiet", stay=True)
        self.assertEqual(self.move("74").returncode, 3)
        self.ways()
        self.assertEqual(self.move("74").returncode, 0)
        self.assert_there((ANN,))
        self.assertEqual(old.read_text(), "what it was then")

    def test_a_copy_that_differs_is_not_handed_over(self):
        self.program(self.there / ".local/bin/sha256sum", (
            "import glob, os, sys\n"
            "for path in glob.glob('.claude/projects/*/*.jsonl.moving-*') if '-c' in sys.argv else []:\n"
            "    open(path, 'a').write('x')\n"            # one byte changes there after everything was sent
            "os.execv('/usr/bin/sha256sum', ['sha256sum', *sys.argv[1:]])\n"))
        done = self.move("74")
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("Not moved to node-c (sha256: [74] Claude).", done.stdout)
        self.assertEqual((self.windows(self.here), self.windows(self.there)), (sorted(FILES), []))
        (self.there / ".local/bin/sha256sum").unlink()
        self.assertEqual(self.move("74").returncode, 0)
        self.assert_there((ANN,))

    # --- what keeps them here ---

    def refused(self, *words, argv=("w1:t2",), **typed_in):
        """Both the move and its dry run say these words, and nothing is changed."""
        before = self.snapshot()
        with concurrent.futures.ThreadPoolExecutor() as pool:
            for done in pool.map(lambda extra: self.move(*argv, *extra, **typed_in), ((), ("--dry-run",))):
                self.assertEqual(done.returncode, 1, done.stdout)
                self.assertTrue(done.stdout.startswith(
                    "Looking at node-c.\nNot moved. The windows here are as they were.\n"), done.stdout)
                for word in words:
                    self.assertIn(word, done.stdout)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse((self.root / "behind.json").exists())

    def test_every_reason_at_once_and_nothing_changed(self):
        self.world(self.there, login={"claude": "other@example.test", "codex": None}, herdr=False)
        (self.there / "disk").write_text("elsewhere:/volume 1000")
        here = self.world(self.here)
        here["panes"].append({**here["panes"][0], "pane_id": "w1:p6", "agent": "opencode", "sid": "ses_1"})
        self.world(self.here, panes=here["panes"], busy={ANN: ["agent-working-herdr"]}, work={BEN: [["att-1", "rt-77", "open"]]})
        copy = self.there / FILES[BEN]
        copy.parent.mkdir(parents=True)
        (self.here / FILES[BEN]).rename(copy)             # (moved for one_home's sake; the look finds it there alone)
        self.refused("Claude on node-c is logged in with another account. Run `claude auth login` there",
                     "Codex is not logged in on node-c. Run `codex login` there", "Herdr is not running on node-c",
                     "Not enough free space on node-c (0.0 GB left)", "%s is missing on node-c, or it is another" % self.work,
                     "[74] Claude - not at rest, or something waits in the window (the session is still in a turn or waiting for an answer)",
                     "OpenCode windows cannot be moved yet", "[b2] Claude: no conversation to move was found")

    def test_a_state_that_could_not_be_seen_is_looked_at_again(self):
        unseen = "registered-bindings-unavailable"
        self.world(self.here, busy={ANN: [unseen] * 3})   # still so at the third look
        self.refused("[74] Claude - not at rest, or something waits in the window (the work assigned to this session could not be read)",
                     argv=("74",))
        for known, words in (("draft", "the input box holds unsent text"), ("bound-registered-work-pending", "work registered on that window is still open"),
                             ("agent-working-herdr", "the session is still in a turn or waiting for an answer"),
                             ("target-identity-changed", "target-identity-changed")):      # (nobody has words for this one)
            self.world(self.here, busy={ANN: [known]})    # what is known is said at once
            self.refused("(%s)\n" % words, argv=("74",))
        self.world(self.here, busy={ANN: ["draft"]})
        self.assertIn("  [74] Claude - 쉬는 중이 아니거나 창에서 기다리는 것이 있습니다(입력창에 쓰던 글이 있습니다)\n", self.move("74", lang="ko").stdout)
        self.world(self.here, busy={ANN: [unseen] * 2})
        self.assertEqual(self.move("74").returncode, 0)
        self.assert_there((ANN,))

    def test_open_work_is_named(self):
        self.world(self.here, work={BEN: [["att-1", "rt-77", "open"], ["att-2", "", "open"]]})
        self.refused("[b2] Claude - work it started is still open: att-2, rt-77")

    def test_registered_work_stays_here_and_its_window_moves(self):
        runs = {BEN: [["att-1", "rt-77", "live"], ["att-2", "rt-77", "quiescent"], ["att-7", "rt-82", "unverifiable"],
                      ["att-3", "", "live"], ["att-6", "rt-79", "quiescent", "unread"],
                      *(["att-8%d" % at, "rt-8%d" % at, "quiescent"] for at in range(3, 10))]}
        self.world(self.here, runs=runs)
        line = ("  [b2] Claude  %s\n    맡긴 작업은 여기서 마저 돌고, 끝나면 node-c 서버로 옮겨 간 창에 알립니다: att-3, rt-77\n"
                "    아직 읽지 않은 결과는 node-c 서버로 옮겨 간 창에 전합니다: rt-79\n"
                "    도는지 알 수 없는 작업도 여기 남습니다. 끝나면 node-c 서버로 옮겨 간 창에 알립니다: rt-82\n"
                "    멈춰 있는 작업은 여기 그대로 남습니다. 이어 하려면 이 서버에서 다시 시작합니다: rt-83, rt-84, rt-85, rt-86, rt-87 … (7)\n") % self.work
        for extra in (("--dry-run",), ()):
            done = self.move("w1:t2", *extra, lang="ko")
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertIn(line, done.stdout)
            self.assertEqual(done.stdout.count("맡긴 작업"), 1)          # the others started none
        self.assert_there()

    def test_a_command_nobody_registered_keeps_its_window(self):
        self.world(self.here, programs={BEN: "python3 (34 min)"})
        self.refused("[b2] Claude - commands nobody registered still run in this window: python3 (34 min)")
        # One that only the harness's own question shows as the window closes: it is left open, and says the same.
        self.world(self.here, programs={}, declines=["The following will stop when you exit:", "shell · until [ -f done ] && true"])
        done = self.move("b2")
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("[b2] Claude - commands nobody registered still run in this window: shell · until [ -f done ] && true", done.stdout)
        self.assertEqual((self.windows(self.here), self.windows(self.there)), (sorted(FILES), []))

    def test_the_commands_of_a_conversation_are_told_from_what_waits_for_hearting(self):
        claude = self.root / "claude"                     # (its own name is all that makes a process a harness here)
        codex = self.root / "codex"
        for one in (claude, codex):
            shutil.copy(shutil.which("dash") or "/bin/sh", one)
        waits = "sh -c 'exec sleep 60 # run-hook.sh dispatch-owner-rewake.py'"
        tool = "sh -c ': /home/u/.claude/shell-snapshots/snapshot-zsh-1.sh; sleep 60; :'"
        code = ("import sys, types; sys.path.insert(0, %r); import peer_address, session_move as m\n"
                "peer_address.native_sessions = lambda: [{'harness': 'claude', 'sid': %r, 'pid': int(sys.argv[2])}]\n"
                "print(m._programs(types.SimpleNamespace(harness=sys.argv[1], sid=sys.argv[3])))") % (str(HERE), ANN)

        def programs(harness, pid, sid):
            return subprocess.run([sys.executable, "-c", code, harness, str(pid), sid], capture_output=True, text=True, check=True,
                                  timeout=60, env={"HOME": str(self.here), "PATH": os.environ["PATH"], "PYTHONDONTWRITEBYTECODE": "1"}).stdout.strip()

        for harness, exe, below, sid, said in (
                ("claude", claude, waits, ANN, ""), ("claude", claude, waits + " & " + tool, ANN, "sleep (0 min)"),
                ("codex", codex, "sleep 60", COD, "sleep (0 min)"), ("codex", codex, "sleep 60", BEN, "")):
            with self.subTest(harness=harness, said=said), subprocess.Popen(
                    [str(exe), "-c", below + " & wait"], start_new_session=True,
                    env={**os.environ, **({"CODEX_THREAD_ID": COD} if harness == "codex" else {})}) as window:
                try:
                    time.sleep(0.5)
                    self.assertEqual(programs(harness, window.pid, sid), said)
                finally:
                    os.killpg(window.pid, signal.SIGKILL)
        # The command that asks is itself run by that tool, and is not what keeps its window, nor is what reads its
        # output. Another one in the same shell does.
        for case, ((harness, exe), (typed, said)) in enumerate(itertools.product((("claude", claude), ("codex", codex)), (
                ("$move", ""), ("$move 2>&1 | cat | cat", ""),
                ("sleep 5 & $move; kill $!", "sleep (0 min)"), ("sleep 5 < /dev/null & $move 2> /dev/null | cat; kill $!", "sleep (0 min)"),
                ("exec $move", ""), ("sleep 2 < /dev/null > /dev/null 2>&1 & exec $move", "sleep (0 min)")))):
            # Each case has a session of its own, and what it started is over with it.
            sid = ANN if harness == "claude" else COD[:-2] + "%02d" % case
            with self.subTest(harness=harness, typed=typed):
                move = "\"$@\""
                asks = "exe=$0 code=$1 kind=$2 sid=$3; sh -c ': /home/u/.claude/shell-snapshots/snapshot-zsh-1.sh; %s; :' sh \"$exe\" -c \"$code\" \"$kind\" $$ \"$sid\"; :" % typed.replace("$move", move)
                env = {"HOME": str(self.here), "PATH": os.environ["PATH"], "PYTHONDONTWRITEBYTECODE": "1"}
                with subprocess.Popen([str(exe), "-c", asks, sys.executable, code, harness, sid], text=True, start_new_session=True,
                                      env={**env, **({"CODEX_THREAD_ID": sid} if harness == "codex" else {})},
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE) as window:
                    try:
                        out, err = window.communicate(timeout=60)
                    finally:
                        with contextlib.suppress(ProcessLookupError):
                            os.killpg(window.pid, signal.SIGKILL)
                self.assertEqual((window.returncode, out), (0, said + "\n"), err)

    def test_the_names_say_whether_a_conversation_left(self):
        def left(harness, sid):
            code = "import sys; sys.path.insert(0, %r); import session_move; print(session_move.left(%r, %r))" % (str(HERE), harness, sid)
            return subprocess.run([sys.executable, "-c", code], env={"HOME": str(self.here), "PATH": os.environ["PATH"], "PYTHONDONTWRITEBYTECODE": "1"},
                                  capture_output=True, text=True, check=True, timeout=60).stdout.strip() == "True"

        shelf = self.here / ".codex/archived_sessions"
        shelf.mkdir(parents=True)
        for harness, sid, path, kept in (("claude", ANN, self.here / FILES[ANN], self.here / FILES[ANN]),
                                         ("codex", COD, self.here / FILES[COD], shelf / os.path.basename(FILES[COD]))):
            with self.subTest(harness):
                self.assertFalse(left(harness, sid))                       # open here, or ended here
                closing = Path("%s.closing-node-c-w1.t2.p3.1700000000" % kept)
                os.symlink(kept.name, closing)
                self.assertTrue(left(harness, sid))                        # its window is being closed for the move
                moved = Path("%s.moved-node-c-w1.t2.p3.1700000000" % kept)
                path.rename(moved)
                self.assertTrue(left(harness, sid))
                closing.unlink()
                self.assertTrue(left(harness, sid))
                shutil.copy(moved, path)                                   # it came home again
                self.assertFalse(left(harness, sid))
        self.assertFalse(left("opencode", "ses_1"))

    def test_a_message_somebody_still_brings_keeps_it(self):
        env = {"HOME": str(self.here), "PATH": os.environ["PATH"], "HEARTING_TEST_ISOLATED": "1", "PYTHONDONTWRITEBYTECODE": "1"}

        def message(code):
            return subprocess.run([sys.executable, "-c", (
                "import importlib.util as u, sys; sys.path.insert(0, %r)\n"
                "import peer_obligations as p; store = p.ObligationStore()\n"
                "s = u.spec_from_file_location('pm', %r); m = u.module_from_spec(s); sys.modules['pm'] = m; s.loader.exec_module(m)\n%s"
            ) % (str(HERE), str(HERE / "peer-message.py"), code)], env=env, check=True, capture_output=True, text=True, timeout=60).stdout.strip()

        sent = "print(m.prepare_peer_message(%r, {'harness': 'claude', 'session_id': %r}, {'harness': 'claude', 'session_id': %r}, defer=True)[1])"
        first, second, closed = (message(sent % (body, AWAY, ANN)) for body in ("hello", "a notice", "too late"))
        self.assertEqual(self.move("74", "--dry-run").returncode, 0)                  # nobody brings them any more
        # A message has a duty of its own, and a notice the one of what it tells about: no ref of it says that name.
        duties = ("message-" + first, "delay-" + "0" * 32)
        message("store.create('%s', 'message', {}, {'ref': '%s'})" % (duties[0], first))
        message("store.create('%s', 'message', {}, {}); store.update('%s', observation={'transfer_ref': '%s'})" % (duties[1], duties[1], second))
        # One that was closed as undeliverable has an open duty until its sender was told; nobody brings it here.
        row = next(self.here.rglob("pending/%s.json" % closed))
        row.write_text(json.dumps({**json.loads(row.read_text()), "created": time.time() - 31 * 86400}))
        message("store.create('message-%s', 'message', {}, {'ref': '%s'}); store.update('message-%s', state='cleanup-pending', "
                "delivery='failed', observation={'ref': '%s', 'reason': 'recipient-ended-with-successor'})" % ((closed,) * 4))
        waits = "[74] Claude - 2 message(s) have not reached it yet"
        self.refused(waits)
        # An index that does not name them any more is not believed, and is left as it is, as everything else.
        index = self.here / ".local/state/hearting/dispatch/peer-steward/obligations/active"
        (index / ".generation").write_text("[1, 2, 3, 4]")
        for gone in (*(index / one for one in duties), index, None):
            before = self.state()
            self.refused(waits)
            self.assertEqual(self.state(), before)
            if gone:
                shutil.rmtree(gone) if gone.is_dir() else gone.unlink()
        listed = "due = %r; print(len([r for r in m._pending_rows(recipient={'harness': 'claude', 'session_id': %r}) if r['ref'] in due]))"
        self.assertEqual(message(listed % ((first, second, closed), ANN)), "2")       # as the session's own list has it
        message("[store.update(one, state='complete') for one in %r]" % (duties,))
        self.assertEqual(self.move("74").returncode, 0)
        self.assert_there((ANN,))

    def test_the_other_servers_hearting(self):
        self.world(self.there, old=True)
        self.refused("node-c - the Hearting on that server has to be updated first")
        (self.there / ".local/bin/hearting").unlink()
        self.refused("node-c - Hearting is not installed there")
        self.ways(how="off")
        self.refused("node-c - that server is off or cannot be reached")

    def test_the_same_conversation_there_already(self):
        copy = self.there / FILES[ANN]
        copy.parent.mkdir(parents=True)
        shutil.copy(self.here / FILES[ANN], copy)
        with mock.patch.object(self, "one_home"):
            self.refused("[74] Claude - node-c already has a conversation with this number")

    def test_a_folder_on_a_disk_of_its_own_is_told_by_its_commit(self):
        for home in (self.here, self.there):
            (home / "disk").write_text("/dev/sda1 90000000")
        self.refused("%s is missing on node-c, or it is another folder there" % self.work)         # not even a repository
        for sid, name in FILES.items():                   # a path that each server resolves in its own home
            path = self.here / name
            path.write_text(path.read_text().replace(str(self.work), "/proc/self/cwd/repo"))
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.test", "-c", "init.defaultBranch=main"]
        subprocess.run([*git, "init", "-q", str(self.here / "repo")], check=True)
        (self.here / "repo/file").write_text("one")
        for command in (["add", "file"], ["commit", "-qm", "one"]):
            subprocess.run([*git, "-C", str(self.here / "repo"), *command], check=True)
        self.refused("/proc/self/cwd/repo is missing on node-c")
        shutil.copytree(self.here / "repo", self.there / "repo")
        self.assertEqual(self.move("74", "--dry-run").returncode, 0)
        (self.there / "repo/file").write_text("two")
        self.refused("/proc/self/cwd/repo is missing on node-c, or it is another folder there")

    def test_a_window_that_does_not_close_is_not_closed_later(self):
        self.world(self.here, stubborn=True)
        store = ("import sys; sys.path.insert(0, %r); import peer_obligations as p\n"
                 "store = p.ObligationStore()\n" % str(HERE))
        env = {"HOME": str(self.here), "PATH": os.environ["PATH"], "HEARTING_TEST_ISOLATED": "1", "PYTHONDONTWRITEBYTECODE": "1"}
        identity = {"server": "default", "pane": "w1:p3", "harness": "claude", "session_id": ANN, "name": "-", "foreground": None}

        def duty(code):
            return subprocess.run([sys.executable, "-c", store + code], env=env, check=True, capture_output=True, text=True, timeout=60).stdout

        create = "store.create('retire-test', 'retire', %r, {'target': 'w1:p3', 'requester': {}})" % identity
        asked = "\nstore.claim_phase('retire-test', {'waiting'}, 'exit-requested', state='pending')"
        for code in (create, create + asked):             # also once its exit keys were sent, and nothing came of them
            with self.subTest(asked=code != create):
                for path in self.here.rglob("retire-test.json"):
                    path.unlink()
                duty(code)
                done = self.move("74")
                self.assertEqual(done.returncode, 1)
                self.assertIn("agent-working", done.stdout)
                self.assertEqual(self.windows(self.here), sorted(FILES))
                self.assertEqual(duty("print(store.get('retire-test')['state'])").strip(), "cancelled")

    def test_a_dry_run_says_what_would_be_done(self):
        self.supervise()
        before, state = self.snapshot(), self.state()
        done = self.move("w1:p3", "--dry-run")
        self.assertEqual(done.returncode, 0)
        self.assertEqual(self.state(), state)             # nor is a folder made to look into
        self.assertIn("Moving to node-c — tab “음성 실험”, 1 window(s) at rest", done.stdout)
        self.assertEqual(self.snapshot(), before)

    def test_a_conversation_let_go_to_another_server_is_not_offered_again(self):
        path = self.here / FILES[ANN]                     # a server whose name goes on where this one's ends
        path.rename("%s.moved-node-c-2-w1.t2.p3.1798570392" % path)
        world = self.world(self.here)
        self.world(self.here, panes=[pane for pane in world["panes"] if pane["sid"] != ANN])
        for address in ("w1:p3", "74"):
            self.refused("%s: no conversation to move was found" % address, argv=(address,))

    def test_addresses_that_name_nothing(self):
        self.refused("w7:p1: no conversation to move was found", argv=("74", "w7:p1"))


    # --- who supervises whom ---

    STATE = ".local/state/hearting/dispatch"
    WATCH = "5a" * 8

    def supervise(self, steward=ANN, targets=(BEN,), watched=BEN):
        """``steward`` (Claude) has these on its list, and watches one of them, which was last seen at rest."""
        def entry(sid, harness="claude"):
            return {"harness": harness, "session_id": sid, "name": sid[:8], "kind": "watch", "source": "watch",
                    "ts": "2026-12-30T00:00:00Z", "pane": "w1:p4", "server": "default"}

        path = self.marker(self.here, steward)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "schema_version": 2, "harness": "claude", "session_id": steward, "since": "2026-12-30T00:00:00Z",
            "generation": "0" * 32, "seat_key": "ab" * 8, "repository": "/lab/.git", "updated": "2026-12-30T00:00:00Z",
            "targets": {sid: entry(sid, "opencode" if sid.startswith("ses_") else "claude") for sid in targets}}))
        if watched:
            watches = self.here / self.STATE / "peer-watches"
            watches.mkdir(parents=True, exist_ok=True)
            (watches / (self.WATCH + ".json")).write_text(json.dumps({
                "schema_version": 1, "watch_id": self.WATCH, "target": "claude:" + watched, "server": "default",
                "armed_ts": "2026-12-30T00:00:00Z", "refs": [], "until": ["idle"], "timeout": None, "wake": "none",
                "wake_requested": "none", "steward": {"harness": "claude", "session_id": steward, "project": "lab"},
                "steward_seat": {"kind": "pane", "key": "ab" * 8, "pane": "w1:p3"},
                "agent": {"harness": "claude", "session_id": watched, "name": watched[:8], "pane": "w1:p4"}}))
            (watches / (self.WATCH + ".observation.json")).write_text(json.dumps(
                {"watch_id": self.WATCH, "state": "armed", "observed_status": "idle"}))

    def marker(self, home, sid):
        return home / self.STATE / "peer-steward/claude" / (sid + ".json")

    def supervised(self, home, sid=ANN):
        """The sessions on that steward's list on this server, or None: it is no steward there."""
        path = self.marker(home, sid)
        return sorted(json.loads(path.read_text())["targets"]) if path.exists() else None

    def watches(self, home):
        """``{watch: (its steward, its target, why it ended)}`` on this server."""
        found = {}
        for path in (home / self.STATE / "peer-watches").glob("*.json"):
            if path.name.count(".") == 1 and not path.name.startswith("."):
                arm, receipt = json.loads(path.read_text()), path.with_name(path.stem + ".receipt.json")
                found[path.stem] = (arm["steward"]["session_id"], arm["agent"]["session_id"],
                                    json.loads(receipt.read_text())["reason"] if receipt.exists() else None)
        return found

    def assert_carried(self):
        """[74]'s list and its watch of [b2] are there, once, and none of it is left here."""
        self.assertEqual((self.supervised(self.there), self.supervised(self.here)), ([BEN], None))
        self.assertEqual((self.watches(self.there), self.watches(self.here)), ({self.WATCH: (ANN, BEN, "steward-exited")}, {}))
        marker = json.loads(self.marker(self.there, ANN).read_text())
        entry = marker["targets"][BEN]
        self.assertEqual((entry["ts"], entry["source"], marker["repository"]), ("2026-12-30T00:00:00Z", "watch", "/lab/.git"))
        self.assertFalse({"pane", "server"} & set(entry))   # its window has another number there
        self.assertNotIn("seat_key", marker)

    def test_a_steward_and_the_window_it_supervises_move_with_their_relation(self):
        self.supervise()
        done = self.move("74", "b2", lang="ko")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertNotIn("감독", done.stdout)
        self.assert_carried()
        self.assert_there((ANN, BEN))
        self.assertEqual(self.move("74", "b2").returncode, 0)      # typed once more
        self.assert_carried()

    def test_a_steward_that_asks_for_the_move_itself_keeps_its_list(self):
        self.supervise()
        self.world(self.here, answers=[ANN])
        self.assertEqual(self.move("74", "b2", **self.IN_ANN).returncode, 0)
        behind = self.behind()
        self.assertEqual((self.supervised(self.here), self.supervised(self.there)), ([BEN], None))
        self.world(self.here, answers=[])
        self.is_over(behind)
        self.assertFalse((self.here / "letters").exists())
        self.assert_carried()

    def test_only_what_moved_leaves_the_list_here(self):
        other = "ses_4e4e"                                # an OpenCode window, which cannot move yet
        self.supervise(targets=(BEN, AWAY, other))
        self.world(self.here, alive=[other])              # (AWAY has ended: nobody needs to hear of it)
        tags = self.here / ".local/state/agent-fleet/tag-assignments.json"
        rows = json.loads(tags.read_text())
        rows["assignments"].append({**rows["assignments"][0], "harness": "opencode", "session_id": other, "tag": "0c"})
        tags.write_text(json.dumps(rows))
        line = "함께 가지 않는 감독 관계: [0c] — 요청과 보고는 서버를 넘어 오가고, 차례 끝 지켜보기는 두 창이 다시 같은 서버에 있게 되면 이어집니다.\n"
        for extra in (("--dry-run",), ()):
            done = self.move("74", "b2", *extra, lang="ko")
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertTrue(done.stdout.endswith(line), done.stdout)
        self.assertEqual((self.supervised(self.here), self.supervised(self.there)), (sorted((AWAY, other)), [BEN]))

    def test_a_relation_whose_other_end_stays_is_kept_and_named(self):
        def check(test, moved, shown, stays):
            test.supervise()
            test.world(test.here, alive=[stays])
            before = test.marker(test.here, ANN).read_bytes()
            for extra in (("--dry-run",), ()):
                done = test.move(moved, *extra, lang="ko")
                test.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                test.assertEqual(done.stdout.count("\n함께 가지 않는 감독 관계: [%s] — " % shown), 1, done.stdout)
                test.assertEqual(test.marker(test.here, ANN).read_bytes(), before)
                test.assertEqual(list(test.watches(test.here)), [test.WATCH])
            test.assertEqual((test.supervised(test.there), test.watches(test.there)), (None, {}))
            # The other one follows: now both are there, and so is what is between them.
            test.world(test.here, alive=[])
            done = test.move({"74": "b2", "b2": "74"}[moved], lang="ko")
            test.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            test.assertNotIn("감독", done.stdout)
            test.assert_carried()

        self.each(check, [("b2", "74", ANN), ("74", "b2", BEN)])

    def test_the_window_a_clear_made_stays_supervised_when_the_old_one_moves(self):
        # [b2] was cleared in w1:p6, which made [5f] there; [b2] runs again in its own window. [74] supervises [5f] alone.
        subprocess.run([sys.executable, "-c", "import sys, time; sys.path.insert(0, sys.argv[1])\n"
                        "import dispatch_seat_handover as handover, session_tidy as tidy, session_tidy_clear as clear\n"
                        "old, new, seat, cwd = *sys.argv[2:4], tidy._pane_seat_of('w1:p6', endpoint=''), sys.argv[4]\n"
                        "tidy.record_event(seat, 'claude', old, 'start', source='startup', cwd=cwd, now=time.time() - 9)\n"
                        "clear._write_reservation({'schema': 1, 'nonce': 'n', 'status': 'reserved', 'created': time.time() - 5, 'seat': seat.as_dict(),\n"
                        "    'harness': 'claude', 'sid': old, 'observed': {'sid': new, 'harness': 'claude', 'at': time.time()}})\n"
                        "tidy.record_event(seat, 'claude', new, 'start', source='clear', cwd=cwd, now=time.time())\n"
                        "with tidy.seat_lock(seat.key):\n"
                        "    assert tidy._record_tidy_clear_succession_locked(seat, 'claude', new, time.time())\n"
                        "assert handover.chain_end('claude', old) == (new, 'successor')", str(HERE), BEN, AWAY, str(self.work)], check=True, timeout=60,
                       env={"HOME": str(self.here), "PATH": "/usr/bin:/bin", "HEARTING_TEST_ISOLATED": "1", "LANG": "C.UTF-8"})
        self.supervise(targets=(AWAY,), watched=AWAY)
        self.world(self.here, alive=[AWAY])
        done = self.move("74", "b2", lang="ko")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(done.stdout.count("\n함께 가지 않는 감독 관계: [5f] — "), 1, done.stdout)
        self.assertEqual((self.supervised(self.here), self.watches(self.here)), ([AWAY], {self.WATCH: (ANN, AWAY, None)}))
        self.assertEqual((self.supervised(self.there), self.watches(self.there)), (None, {}))

    def test_a_relation_comes_back_with_its_windows(self):
        def check(test, away, back):
            test.supervise(targets=(BEN, AWAY))           # one more, which stays at home
            test.assertEqual(test.move(*away).returncode, 0)
            home, there = (sorted((BEN, AWAY)), None) if len(away) == 1 else ([AWAY], [BEN])
            test.assertEqual((test.supervised(test.here), test.supervised(test.there)), (home, there))
            test.from_there()
            test.assertEqual(test.move(*back).returncode, 0)
            test.assertEqual((test.supervised(test.there), test.supervised(test.here)), (sorted((BEN, AWAY)), None))
            (watch, (steward, target, why)), = test.watches(test.there).items()
            test.assertEqual((watch, steward, target), (test.WATCH, ANN, BEN))
            test.assertIn(why, ("steward-exited", None))  # (None: this stand-in's windows end no watch themselves)
            test.assertFalse((test.there / test.STATE / "peer-watches" / (test.WATCH + ".ack.json")).exists())
            test.assertEqual(test.watches(test.here), {})

        both = "claude:" + ANN, "claude:" + BEN
        self.each(check, [(both, both), (both[:1], both[:1]), (both[1:], both[1:]), (both, both[::-1])])

    def test_a_move_that_was_cut_off_brings_the_relation_once(self):
        def check(test, cut):
            test.supervise()
            test.assertEqual(test.move("74", "b2", cut=cut).returncode, -signal.SIGKILL)
            if cut not in ("_carry_roles:1:after", "_start:1:after"):  # not known to be there: it is all here still
                test.assertEqual((test.supervised(test.here), list(test.watches(test.here))), ([BEN], [test.WATCH]))
            test.assertEqual(test.move("74", "b2").returncode, 0)
            test.assert_carried()
            test.assert_there((ANN, BEN))

        self.each(check, [(cut,) for cut in (
            "_close:2:before", "_let_go:2:before", "_hand_over:1:after", "_carry_roles:1:before", "_hand_role:1:before",
            "_hand_role:1:after", "_carry_roles:1:after", "_start:1:after")])

    def test_a_relation_the_other_server_did_not_confirm_stays_here_and_is_said(self):
        def check(test, how, said, there):
            test.supervise()
            test.ways(how=how, needle="__arrive", skip=1)  # (the first such call looks whether it has Hearting)
            done = test.move("74", "b2")
            test.assertEqual(done.returncode, 3, done.stdout)
            test.assertIn("Who supervises whom between these windows has not gone over to node-c completely (%s)." % said, done.stdout)
            test.assert_there((ANN, BEN))
            test.assertEqual((test.supervised(test.here), test.supervised(test.there)), ([BEN], there))
            test.assertEqual(test.move("74", "b2").returncode, 0)
            test.assert_carried()

        self.each(check, [("before", "that server is off or cannot be reached", None), ("after", "the connection broke off", [BEN])])

    def test_what_was_cut_off_while_it_left_here_is_finished_by_the_same_command(self):
        def check(test, name, how, first):
            test.supervise()
            if first:                                     # the one it watches went before; the command names the steward alone
                test.world(test.here, alive=[ANN])
                test.assertEqual(test.move(first).returncode, 0)
            test.world(test.here, alive=[], at_unlink=[name, how])
            command = ("74",) if first else ("74", "b2")
            done = test.move(*command)
            test.assertEqual(done.returncode, 3 if how == "fail" else -signal.SIGKILL, done.stdout)
            if how == "fail":
                test.assertIn("has not gone over to node-c completely (", done.stdout)
            test.world(test.here, at_unlink=None)
            test.assertEqual(test.move(*command).returncode, 0)
            test.assert_carried()

        self.each(check, [(name, how, first) for name in ("peer-watches/%s.json" % self.WATCH, "peer-steward/claude/%s.json" % ANN)
                          for how in ("fail", "kill") for first in ("", "b2")])

    def test_a_release_there_that_takes_no_relation_is_named(self):
        self.supervise()
        self.world(self.there, before_supervision=True)
        done = self.move("74", "b2")
        self.assertEqual(done.returncode, 3, done.stdout)
        self.assertIn("(the Hearting on that server has to be updated first)", done.stdout)
        self.assertEqual((self.supervised(self.here), self.supervised(self.there)), ([BEN], None))
        self.world(self.there, before_supervision=False)
        self.assertEqual(self.move("74", "b2").returncode, 0)
        self.assert_carried()

    def test_the_next_thing_a_moved_window_is_told_says_once_that_it_came(self):
        tell = ("import sys; sys.path.insert(0, %r)\nimport session_tidy\nsaid = []\n"
                "session_tidy.run_hook(sys.argv[1], 'prompt', sys.argv[2], cwd=sys.argv[3], prompt_text='next', emit=said.append)\n"
                "print('\\n'.join(said))" % str(HERE))

        def next_words(harness, sid):
            return subprocess.run([sys.executable, "-c", tell, harness, sid, str(self.work)], capture_output=True, text=True, timeout=60,
                                  env={"HOME": str(self.there), "PATH": "/usr/bin:/bin", "HEARTING_TEST_ISOLATED": "1", "LANG": "C.UTF-8"}).stdout

        self.assertEqual(self.move("74", "a1", lang="ko").returncode, 0)
        self.assertEqual(self.move("74", "a1", lang="ko").returncode, 0)       # typed once more
        for harness, sid in (("claude", ANN), ("codex", COD)):
            with self.subTest(harness):
                self.assertRegex(next_words(harness, sid), r"^이 창은 \d\d-\d\d \d\d:\d\d에 node-b 서버에서 node-c 서버로 옮겨 왔고, "
                                 r"옮기기는 끝났습니다\. 앞 서버의 임시 파일과 뒤에서 돌던 프로세스는 여기 없습니다\.\n$")
                self.assertEqual(next_words(harness, sid), "\n")
        subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, %r)\nimport session_tidy as tidy\n"
                        "for name, text in (('other', 'x' * 500), ('came:1', 'older'), ('came:2', 'it came')):\n"
                        "    tidy.write_notice(tidy.Seat('project', '', harness='claude', sid=%r), text, author_harness='claude', author_sid=%r, notice_id=name)"
                        % (str(HERE), ANN, ANN)], check=True, timeout=60, env={"HOME": str(self.there), "PATH": "/usr/bin:/bin", "HEARTING_TEST_ISOLATED": "1"})
        said = next_words("claude", ANN).splitlines()      # a long line that waits too takes none of its room
        self.assertEqual((said[0], said[1][:20], len(said)), ("it came", "[tidy result] xxxxxx", 2))
        self.assertEqual(self.move("74", "a1").returncode, 0)                  # and later, after it was said
        self.assertEqual(next_words("claude", ANN), "\n")
        self.assertFalse((self.there / "letters").exists())                    # no turn was opened for it

    def test_a_steward_closes_before_the_windows_it_watches(self):
        self.supervise(steward=BEN, targets=(ANN, COD), watched=None)
        self.assertEqual(self.move("w1:t2").returncode, 0)
        closed = [line.split()[-1] for line in (self.here / "log").read_text().splitlines() if " retire " in line]
        self.assertEqual(closed, ["w1:p4", "w1:p3", "w1:p5"])      # [b2] first: the end of [74] would have woken it


class WordsTest(unittest.TestCase):
    def test_every_line_has_both_languages(self):
        used = set(re.findall(r'"(session_move\.[a-z_.]+)"', (HERE / "session_move.py").read_text()))
        entries = json.loads((HERE.parent / "tools/i18n/messages.json").read_text())["messages"]
        self.assertEqual(used, {key for key in entries if key.startswith("session_move.")})
        for key in used:
            fields = [set(re.findall(r"{(\w+)}", entries[key][lang])) for lang in ("en", "ko")]
            self.assertEqual(*fields, key)

    def test_the_command_reaches_it(self):
        spec = importlib.util.spec_from_file_location("installer_for_move", HERE.parent / "tools/install/installer.py")
        installer = importlib.util.module_from_spec(spec)
        with mock.patch.object(sys, "path", [str(HERE.parent / "tools/install"), str(HERE), *sys.path]):
            spec.loader.exec_module(installer)
            import session_move
            with mock.patch.object(session_move, "move", return_value=3) as move:
                code = installer.main(["session", "move", "74", "w1:t2", "--to", "node-c", "--dry-run"])
        self.assertEqual(code, 3)
        move.assert_called_once_with(["74", "w1:t2"], "node-c", True)

    def test_a_window_is_judged_by_the_checks_of_its_retire(self):
        spec = importlib.util.spec_from_file_location("steward_for_move", HERE / "peer-steward.py")
        steward = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = steward
        spec.loader.exec_module(steward)
        identity = {"harness": "claude", "session_id": ANN, "pane": "w1:p3", "server": None}
        ready = SimpleNamespace(state="pending", reason="registered-route-open", blockers=(("att-1", "rt-1", "registered-route-open"),))
        with mock.patch.object(steward, "_retire_target", return_value=("idle", identity, 0, None)), \
                mock.patch.object(steward, "_retire_turn", return_value=("idle", "herdr")), \
                mock.patch.object(steward, "_pane_readiness", return_value=ready) as readiness:
            work, stays = [], []
            self.assertEqual(steward.window_waits_on(identity, blockers=work, stays=stays), "registered-route-open")
        self.assertIs(readiness.call_args.kwargs["stays"], stays)
        self.assertEqual(work, [("att-1", "rt-1", "registered-route-open")])
        self.assertEqual(readiness.call_args.kwargs["purpose"], "retire")

        # The window that asks is in a turn: what else there is to wait on is judged as if that turn were over,
        # its screen by the reader every retire uses.
        import session_move
        window = session_move._Window("claude", ANN, "w1:p3", "w1:t2", True)
        box = "\u2500" * 60
        plain = "\u273b Working\u2026 (12s)\n%s\n\u276f\u00a0\n%s\n  bypass permissions on\n" % (box, box)
        form = "Do you want to proceed?\n \u276f 1. Yes\n   2. No\n Esc to cancel \u00b7 Tab to amend\n"
        held = (steward.peer_obligations.RetireWorkBlocker("att-1", "rt-1", "pending", "registered-route-open", delivery="unknown"),)
        for turn, screen, bound, said in (("working", plain, (), ""), ("blocked", plain, (), ""), ("working", plain, held, "bound-registered-work-"),
                                          ("blocked", form, (), "form-open"), ("working", None, (), "screen-unavailable")):
            with self.subTest(turn=turn, said=said), mock.patch.object(steward, "_retire_target", return_value=(turn, identity, 0, None)), \
                    mock.patch.object(session_move, "LOOK_AGAIN_SECONDS", 0), \
                    mock.patch.object(steward, "_retire_foreground", return_value={"pid": 1}), \
                    mock.patch.object(steward, "_shell_screen_reason", return_value=""), \
                    mock.patch.object(steward, "_read_screen", return_value=screen and steward._screen_lines(screen)), \
                    mock.patch.object(steward, "_retire_pane_info", return_value={"shell_pid": os.getpid(), "foreground_processes": []}), \
                    mock.patch.object(steward.peer_obligations, "bound_work_for_pane", return_value=(bound, "observed")):
                window.asks = False
                self.assertEqual(session_move._waits_on(steward, window), ("agent-%s-herdr-corroboration" % turn, []))
                window.asks = True
                reason, work = session_move._waits_on(steward, window)
                self.assertTrue(reason.startswith(said) if said else reason == "", reason)
                self.assertEqual([one[0] for one in work], ["att-1"] if bound else [])

    def test_the_wait_has_an_end_after_which_nothing_is_moved(self):
        import session_move
        # The answer ends just before the last look or after it, or that look itself lasts too long.
        for quiet_after, lasts, moves in ((9, 0, 1), (11, 0, 0), (9, 2, 0)):
            now, told = [0.0], []

            def look(*_):
                began = now[0]
                now[0] += lasts if began >= quiet_after else 0
                return "" if began >= quiet_after else "[74] Claude - still answers"

            def pause(seconds):
                now[0] += seconds

            with self.subTest(quiet_after=quiet_after, lasts=lasts), mock.patch.object(session_move, "ANSWER_SECONDS", 10), \
                    mock.patch.object(session_move, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=pause)), \
                    mock.patch.object(session_move, "_load_steward"), \
                    mock.patch.object(session_move, "_kept", side_effect=look), \
                    mock.patch.object(session_move, "_move", side_effect=lambda *_: 0) as move, \
                    mock.patch.object(session_move.subprocess, "run", side_effect=lambda argv, **options: told.append((argv[-3:], options["input"]))):
                self.assertEqual(session_move._behind("node-c", "", "claude:" + ANN), 1 - moves)
                self.assertEqual((move.call_count, len(told)), (moves, 1 - moves))
                for argv, text in told:
                    self.assertEqual(argv, ["prompt", "claude:" + ANN, "--body-stdin"])
                    self.assertTrue(text.endswith("\n  [74] Claude - still answers"), text)


if __name__ == "__main__":
    unittest.main()
