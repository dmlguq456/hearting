"""12-30: a panel draw reads again only what changed, and a change shows at the very next draw.

Every window's backend is woken by files all windows share, mostly with nothing new of its own. Each draw keeps the readings of the
last one whose files are the same (``runtime_observation.KeptReads``). Missing a change would be worse than being slow, so this pins:

1. ``KeptReads`` itself: a same-size rewrite, a replacement, a deletion, a new file and a file written just now are read again; what a
   draw did not ask for is let go; outside a draw nothing is kept;
2. what the panel shows after each change, one draw later and equal to what a panel that starts now shows: a new request, its delivery,
   its answer, a deleted or replaced record; the steward mark on and off; a seat handed on; the person's words; a memory; a question
   asked and answered;
3. each file or folder a draw opens, failing once, is read again at the next draw: nothing made from a failed read is kept;
4. an unchanged panel reads none of the request, delivery and ledger files again, holds no record it does not show, and leaves what it
   holds as it was read.

Everything is synthetic in a private state root; no real window, state or session is touched.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import builtins
import importlib.util
import io
import json
import shutil
import sqlite3
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools")]


def beside(name):
    spec = importlib.util.spec_from_file_location("_kept_1230_" + name.split(".")[0], ROOT / "utilities" / name)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


import dispatch_seat_handover as handover  # noqa: E402
import human_wait_state as waits  # noqa: E402
import peer_request  # noqa: E402
import runtime_observation as observation  # noqa: E402
import session_shell as shell  # noqa: E402
import session_tidy  # noqa: E402
from fleet import titles  # noqa: E402
from fleet.collectors import memory, steward  # noqa: E402

requests = beside("peer_request.test.py")
idle = beside("session_shell_idle_reads_1117.test.py")
A, B = requests.A, requests.B


def aged():
    """What was written is no longer written just now: from here a draw may keep it."""
    time.sleep(0.12)


def same_size(path, old, new):
    text = Path(path).read_text(encoding="utf-8")
    assert old in text and len(old.encode()) == len(new.encode())
    with open(path, "r+", encoding="utf-8") as stream:      # in place: the inode and the size stay
        stream.write(text.replace(old, new))


class Kept(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "input"
        self.kept, self.reads = observation.KeptReads(), 0

    def look(self, also=None):
        def load():
            self.reads += 1
            return self.path.read_text() if self.path.exists() else None
        with self.kept.draw():
            return observation.kept_read("input", [str(self.path)], load, also=also)

    def test_every_kind_of_change_is_read_and_nothing_else(self):
        self.assertIsNone(self.look())
        self.assertIsNone(self.look())
        self.assertEqual(self.reads, 1)                     # an absent file stands as one, until it is there
        self.path.write_text("aaaa")
        aged()
        self.assertEqual([self.look(), self.look()], ["aaaa", "aaaa"])
        self.assertEqual(self.reads, 2)
        same_size(self.path, "aaaa", "bbbb")
        self.assertEqual(self.look(), "bbbb")
        other = self.path.with_name("other")
        other.write_text("cccc")
        info = self.path.stat()
        os.utime(other, ns=(info.st_atime_ns, info.st_mtime_ns))
        os.replace(other, self.path)
        self.assertEqual(self.look(), "cccc")
        self.path.unlink()
        self.assertIsNone(self.look())
        aged()
        reads = self.reads
        self.look()
        self.assertEqual(self.look(also="another rule"), None)
        self.assertEqual(self.reads, reads + 1)             # what else decides it counts as a change

    def test_a_file_written_just_now_is_read_again(self):
        self.path.write_text("aaaa")
        now = time.time_ns()
        with mock.patch("runtime_observation.time.time_ns", lambda: now):
            self.look()
            self.look()
        self.assertEqual(self.reads, 2)

    def test_a_change_while_it_is_read_and_a_failed_read_are_not_kept(self):
        self.path.write_text("aaaa")
        aged()

        def changed():
            text = self.path.read_text()
            self.path.write_text("bbbbbb")
            return text
        with self.kept.draw():
            self.assertEqual(observation.kept_read("input", [str(self.path)], changed), "aaaa")
        self.assertEqual(self.look(), "bbbbbb")
        aged()
        self.look()
        same_size(self.path, "bbbbbb", "cccccc")
        with self.kept.draw(), self.assertRaises(ValueError):
            observation.kept_read("input", [str(self.path)], mock.Mock(side_effect=ValueError))
        self.assertEqual(self.look(), "cccccc")

    def test_nothing_read_where_a_file_stands_is_asked_again(self):
        self.path.write_text("aaaa")
        aged()
        for answer in (None, "aaaa", "aaaa"):
            with self.kept.draw():
                observation.kept_read("input", [str(self.path)], lambda: setattr(self, "reads", self.reads + 1) or answer)
        self.assertEqual(self.reads, 2)
        with self.kept.draw():
            observation.kept_read("other", [str(self.path)], lambda: "", keep=bool)
        self.assertEqual(self.kept._held, {})

    def test_only_what_the_last_draw_asked_is_held_and_nothing_outside_a_draw(self):
        self.path.write_text("aaaa")
        aged()
        self.look()
        self.assertEqual(list(self.kept._held), ["input"])
        with self.kept.draw():
            pass
        self.assertEqual(self.kept._held, {})
        self.assertIsNone(observation.current_draw())
        for _ in range(2):
            observation.kept_read("input", [str(self.path)], lambda: setattr(self, "reads", self.reads + 1))
        self.assertEqual(self.reads, 3)

    def test_equal_line_words_reuse_layout_but_clock_and_values_stay_live(self):
        from fleet import session_line

        now = 1_800_000_000
        values = {"harness": "claude", "answer_wait": 0,
                  "quota_windows": [("5h", 12, now + 51 * 60 + 2)]}

        def line(at):
            with self.kept.draw(), mock.patch("time.time", return_value=at):
                return session_line.line_segments(values, 100)

        with mock.patch.object(session_line, "_fit_line_groups", wraps=session_line._fit_line_groups) as fit:
            first = line(now)
            self.assertIn("(↻ 51m)", [text for text, _ in first])
            values["unused_observation"] = now + 1
            self.assertEqual(line(now + 1), first)
            self.assertEqual(fit.call_count, 1)
            self.assertIn("(↻ 50m)", [text for text, _ in line(now + 3)])
            values["quota_windows"][0] = ("5h", 13, now + 51 * 60 + 2)
            changed = line(now + 3)
            self.assertIn("13%", [text for text, _ in changed])
            self.assertEqual(fit.call_count, 3)
        with mock.patch("time.time", return_value=now + 3):
            self.assertEqual(changed, session_line.line_segments(values, 100))

    def test_git_location_is_shared_only_until_the_next_draw(self):
        from fleet import gitinfo

        folder = self.path
        pointer = folder / ".git"
        target = folder / "elsewhere"
        folder.mkdir()
        pointer.write_text("gitdir: first\n")
        target.write_text("gitdir: other\n")
        with mock.patch.object(gitinfo, "_resolve_gitdir", wraps=gitinfo._resolve_gitdir) as resolve:
            with self.kept.draw():
                self.assertEqual(Path(gitinfo.resolve_gitdir(folder)[0]).name, "first")
                self.assertEqual(Path(gitinfo.resolve_gitdir(folder)[0]).name, "first")
                self.assertEqual(resolve.call_count, 1)
            target.replace(pointer)
            with self.kept.draw():
                self.assertEqual(Path(gitinfo.resolve_gitdir(folder)[0]).name, "other")
                self.assertEqual(resolve.call_count, 2)
            pointer.unlink()
            with self.kept.draw():
                self.assertEqual(gitinfo.resolve_gitdir(folder), (None, None))
                self.assertEqual(resolve.call_count, 3)

    @unittest.skipUnless(shutil.which("node"), "Node is required for the shell host")
    def test_watch_gap_depends_on_the_path_set(self):
        host = (ROOT / "utilities/session-shell/host.cjs").read_text()
        start = host.index("const FOLDER_PAUSE=")
        watcher = host[start:host.index("\n// 11-15 (popup design", start)]
        code = r"""
const assert=require('node:assert/strict'),path=require('node:path'),watchers=new Map();
const fs={existsSync:()=>true,statSync:()=>({dev:1,ino:2,birthtimeMs:3}),
  watch:(_path,event)=>({event,close(){},on(){}})};
let queued=[],turnRecord='',statusDirty=false;
const statusTargets=new Set(['/tmp/a']);
const queueProjection=folder=>queued.push(folder);
""" + watcher + r"""
assert.equal(observeFiles(['/tmp/a','/tmp/b','/tmp/sub/']),true);
assert.equal(observeFiles(['/tmp/b','/tmp/a','/tmp/a','/tmp/sub/']),false);
watchers.get('/tmp').watch.event('change','a');
watchers.get('/tmp/sub').watch.event('change','row');
assert.equal(statusDirty,true);
assert.deepEqual(queued,[false,true]);
assert.equal(observeFiles(['/tmp/a','/tmp/c','/tmp/sub/']),true);
watchers.get('/tmp').watch.event('change','b');
assert.deepEqual(queued,[false,true]);
// Many files of one folder leave nothing after them out; only folders are counted.
const rows=Array.from({length:300},(_,i)=>'/tmp/pending/'+i+'.json');
observeFiles(['/tmp/a',...rows,'/tmp/waits/projection.json']);
watchers.get('/tmp/waits').watch.event('rename','projection.json');
watchers.get('/tmp/pending').watch.event('rename','299.json');
assert.deepEqual(queued,[false,true,false,false]);
observeFiles(Array.from({length:100},(_,i)=>'/tmp/'+i+'/row.json'));
assert.equal(watchers.size,WATCH_FOLDERS);
assert(watchers.has('/tmp/63')&&!watchers.has('/tmp/64'));
"""
        subprocess.run(["node", "-e", code], check=True, timeout=15)

    @unittest.skipUnless(shutil.which("node"), "Node is required for the shell host")
    def test_a_shared_record_with_nothing_new_but_its_times_waits_for_the_longer_pause(self):
        host = (ROOT / "utilities/session-shell/host.cjs").read_text()
        start = host.index("function queueProjection(")
        code = r"""
const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),watchers=new Map();
let ended=false,relay=null,succeeding=false,projectionTimer,nativeSelectionRevision=0,turnRecord='',statusDirty=false,clock=1e6;
const statusTargets=new Set(),waits=[],draws=[];
Date.now=()=>clock;
const setTimeout=(run,delay)=>{waits.push(delay);return run;},clearTimeout=()=>{};
const projection=()=>draws.push(clock);
""" + host[start:host.index("\n// 11-15 (popup design", start)] + r"""
const [root]=process.argv.slice(1),usage=path.join(root,'usage','codex.json'),git=path.join(root,'git-display','a.json');
const other=path.join(root,'sessions','1.json'),store=path.join(root,'memory','memory.db'),events={};
fs.watch=(directory,event)=>{events[directory]=event;return {close(){},on(){}};};
const put=(file,value)=>{fs.mkdirSync(path.dirname(file),{recursive:true});fs.writeFileSync(file,JSON.stringify(value));};
const write=(file,value,after)=>{put(file,value);clock+=after;waits.length=0;
  events[path.dirname(file)]('rename',path.basename(file));return waits[0];};
const drawn=()=>{const run=projectionTimer;clock=projectionDue;run();};
const look=(used,at)=>({fetched_at:at,attempted_at:at,payload:{used,resets_at:900},providers:{a:{state:'usable',observed_at:at}}});
put(usage,look(1,1));put(git,{observed_at:1,completed_at:1,git:{dirty:0}});put(other,{observed_at:1});put(store,1);
observeFiles([usage,git,other,store,store+'-wal']);
assert.equal(write(usage,look(1,2),100),25);drawn();                 // nothing to compare with yet
assert.equal(write(usage,look(1,3.5),1000),14000);                   // the times alone: the rest of the pause
assert.equal(write(usage,look(1,4),1000),undefined);                 // the same redraw stands for it
assert.equal(write(usage,look(2,5),1000),25);drawn();                // a new value: at once, in its place
assert.equal(write(usage,{...look(2,6),payload:{used:2,resets_at:901}},1000),25);drawn();
assert.equal(write(git,{observed_at:2,completed_at:2,git:{dirty:0}},1000),25);drawn();
assert.equal(write(git,{observed_at:3,completed_at:3.25,git:{dirty:0}},5000),10000);drawn();
assert.equal(write(git,{observed_at:4,completed_at:4,git:{dirty:0}},60000),25);drawn();      // a pause already over
assert.equal(write(git,{observed_at:5,completed_at:5,git:{dirty:1}},100),25);drawn();
for(const at of [2,3])assert.equal(write(other,{observed_at:at},100),25),drawn();            // any other file as before
// The memory store written on end, as an exchange between hosts does: one redraw in each pause, the last write drawn.
let drew=draws.length;clock+=60000;assert.equal(write(store,2,0),25);drawn();
for(let n=0;n<290;n++){write(n%2?store:store+'-wal',n,100);if(clock>=projectionDue)drawn();}
assert.equal(draws.length-drew,2);drawn();assert.equal(draws.length-drew,3);
assert.equal(write(usage,look(3,9),100),25);drawn();assert.equal(write(store,3,100),TIMES_PAUSE-100);draws.length=9;projectionTimer=undefined;
fs.unlinkSync(usage);clock+=100;waits.length=0;events[path.dirname(usage)]('rename','codex.json');assert.equal(waits[0],25);
assert.equal(draws.length,9);
"""
        with tempfile.TemporaryDirectory() as folder:
            subprocess.run(["node", "-e", code, folder], check=True, timeout=15)


class Panel:
    """The one window's draws (``draw``) beside a panel that starts now (``anew``), at one held clock."""
    who = A

    def quiet(self):
        for patcher in (mock.patch.object(waits, "_request_producer"),
                        mock.patch.object(session_tidy, "prompt_display", return_value={"received": []})):
            patcher.start()
            self.addCleanup(patcher.stop)
        token = handover._TRUST_LEDGER_GENERATIONS.set(True)
        self.addCleanup(handover._TRUST_LEDGER_GENERATIONS.reset, token)
        self.addCleanup(self.forget)
        self.forget()
        self.values = {}
        patcher = mock.patch.object(shell, "_observe_session", lambda *_a: (dict(self.values), []))
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def forget():
        shell._PANEL_READS = None
        for held in (handover._LINEAGE_GRAPH_CACHE, handover._TRANSITION_ROWS, handover._DRAWN_RELATIONS,
                     handover._SEATS_MOVED, waits._VALID_OVERLAY, shell._REQUEST_BODIES, shell._SEALED_TRANSFERS):
            held.clear()

    def once(self):
        return shell.panel_projection(*self.who, native_pid=1, native_start="1", columns=70, rows=40)

    def draw(self):
        now = time.time()
        with mock.patch("time.time", lambda: now):
            shown = self.once()
            held = shell._PANEL_READS, [dict(one) for one in (
                handover._LINEAGE_GRAPH_CACHE, handover._TRANSITION_ROWS, handover._DRAWN_RELATIONS, handover._SEATS_MOVED)]
            self.forget()
            anew = self.once()
            self.forget()
            shell._PANEL_READS = held[0]
            for one, was in zip((handover._LINEAGE_GRAPH_CACHE, handover._TRANSITION_ROWS, handover._DRAWN_RELATIONS,
                                 handover._SEATS_MOVED), held[1]):
                one.update(was)
        self.assertEqual(json.dumps(shown, sort_keys=True, default=str), json.dumps(anew, sort_keys=True, default=str))
        return shown

    def each_open_fails_once(self, once=None, forget=None):
        """Every file and folder one draw opens fails once, each in its own panel: the next draw shows what a new panel does."""
        once, forget, now, marks = once or self.once, forget or self.forget, time.time(), []
        flag, opened, fail_at = steward.role_flag, [], [None]

        def mark(*args, **kwargs):
            marks.append(flag(*args, **kwargs))
            return marks[-1]

        def counted(real):
            def opening(path=".", *args, **kwargs):
                if not isinstance(path, int) and not str(path).endswith((".py", ".pyc")) and "/proc/" not in str(path):
                    opened.append(str(path))
                    if len(opened) - 1 == fail_at[0]:
                        raise OSError(24, "too many open files", str(path))
                return real(path, *args, **kwargs)
            return opening

        def look(failing=None):
            marks.clear(), opened.clear()
            fail_at[0] = failing
            return json.dumps([once(), sorted(set(map(str, marks)))], sort_keys=True, default=str)
        with mock.patch("time.time", lambda: now), mock.patch.object(steward, "role_flag", mark), \
                mock.patch.object(os, "open", counted(os.open)), mock.patch.object(os, "scandir", counted(os.scandir)), \
                mock.patch.object(os, "listdir", counted(os.listdir)), mock.patch.object(io, "open", counted(io.open)), \
                mock.patch.object(builtins, "open", counted(builtins.open)):
            look()                                          # (what is written at a first look is there from here)
            forget()
            anew = look()
            paths = list(opened)
            self.assertTrue(paths)
            for index, path in enumerate(paths):
                forget()
                try:
                    look(index)
                except OSError:
                    pass
                self.assertEqual(look(), anew, "still wrong after one failed open of " + path)


class Requests(Panel, requests.Fixture):
    def setUp(self):
        super().setUp()
        self.quiet()
        self.peer = shell._peer_message()

    def rows(self):
        return {row["id"]: row for row in self.draw()["panel"]["requests"]}

    def test_a_request_its_delivery_and_its_answer_each_show_at_the_next_draw(self):
        self.assertEqual(self.rows(), {})
        first, _ = self.new_request("first", title="첫 요청")
        self.assertEqual(list(self.rows()), [first])
        second, _ = self.new_request("second", title="둘째 요청")
        waiting = self.rows()
        self.assertEqual(set(waiting), {first, second})
        ref = peer_request.load(first)["revisions"][0]["transfer_ref"]
        aged()
        self.assertEqual(self.rows(), waiting)
        self.assertTrue(self.ack(ref))
        delivered = self.rows()
        self.assertNotEqual(delivered[first]["status"], waiting[first]["status"])
        self.assertEqual(delivered[second], waiting[second])
        aged()
        self.rows()
        self.assertEqual(self.report(B, first, result="다 했음", remaining="없음")[0], 0)
        self.assertEqual(self.rows()[first]["glyph"], "✓")

    def test_a_same_size_rewrite_a_replacement_and_a_deletion_of_a_record_or_its_delivery(self):
        rid, _ = self.new_request("body", title="제목-AAAA")
        ref = peer_request.load(rid)["revisions"][0]["transfer_ref"]
        record, pending = peer_request._record_path(rid), self.peer._pending_path(ref)
        aged()
        self.rows()
        same_size(record, "AAAA", "BBBB")
        self.assertIn("BBBB", self.rows()[rid]["title"])
        value = json.loads(record.read_text(encoding="utf-8"))
        aged()
        self.rows()
        peer_request._atomic_write(record, {**value, "title": "제목-CCCC"})
        self.assertIn("CCCC", self.rows()[rid]["title"])
        row, before = pending.read_text(encoding="utf-8"), self.rows()[rid]
        aged()
        self.rows()
        pending.unlink()
        self.assertNotEqual(self.rows()[rid]["details"], before["details"])
        pending.write_text(row, encoding="utf-8")
        pending.chmod(0o600)
        self.assertEqual(self.rows()[rid]["details"], before["details"])
        # (its sealed transfer is an input of it as well)
        transfer = self.peer._transfer_path(ref)
        sealed = transfer.read_text(encoding="utf-8")
        aged()
        self.rows()
        transfer.unlink()
        self.assertNotEqual(self.rows()[rid]["details"], before["details"])
        transfer.write_text(sealed, encoding="utf-8")
        self.assertEqual(self.rows()[rid]["details"], before["details"])
        aged()
        self.rows()
        record.unlink()
        self.assertEqual(self.rows(), {})

    def test_each_open_that_fails_once_is_made_good_at_the_next_draw(self):
        self.new_request("first", title="첫 요청")
        second, _ = self.new_request("second", title="둘째 요청")
        self.ack(peer_request.load(second)["revisions"][0]["transfer_ref"])
        aged()
        self.each_open_fails_once()

    def test_a_window_request_takes_its_session_at_the_draw_after_it_was_received(self):
        rid, _ = self.new_request("body", title="창 요청")
        record = peer_request.load(rid)
        ref = record["revisions"][0]["transfer_ref"]
        peer_request._atomic_write(peer_request._record_path(rid), {**record, "recipient": {**record["recipient"], "session_id": peer_request.UNBOUND}})
        aged()
        self.rows()
        with mock.patch.object(peer_request, "request_lock", side_effect=AssertionError("settled again")):
            self.assertEqual(list(row["id"] for row in self.once()["panel"]["requests"]), [rid])
        self.assertTrue(self.ack(ref))
        with mock.patch.object(peer_request._peer_message_module(), "pending_delivery_recipient",
                               lambda _row, **_kw: {"harness": B[0], "session_id": B[1]}):
            self.assertEqual(list(row["id"] for row in self.once()["panel"]["requests"]), [rid])
        self.assertEqual(peer_request.load(rid)["recipient"]["session_id"], B[1])

    def test_an_unchanged_panel_reads_no_request_or_delivery_again_and_holds_no_long_closed_one(self):
        rid, _ = self.new_request("body", title="열린 요청")
        old, _ = self.new_request("old body", title="오래전 요청")
        self.ack(peer_request.load(old)["revisions"][0]["transfer_ref"])
        self.assertEqual(self.report(B, old, result="다 했음", remaining="없음")[0], 0)
        value = peer_request.load(old)
        peer_request._atomic_write(peer_request._record_path(old), {**value, "updated": time.time() - 8 * 86400})
        self.rows()                                         # (the first one writes the index file's part on other servers)
        aged()
        self.assertEqual(list(self.rows()), [rid])
        held = {key[1]: entry[2] for key, entry in shell._PANEL_READS._held.items() if key[0] == "request"}
        self.assertEqual((type(held[old]), held[rid]["id"]), (peer_request._LongClosed, rid))
        before = json.dumps(sorted((str(key), entry[2]) for key, entry in shell._PANEL_READS._held.items()), sort_keys=True, default=str)
        with mock.patch.object(self.peer, "_read_transfer_record", side_effect=AssertionError("a delivery was read again")):
            self.once()
        after = json.dumps(sorted((str(key), entry[2]) for key, entry in shell._PANEL_READS._held.items()), sort_keys=True, default=str)
        self.assertEqual(before, after)                     # (drawing changes nothing it holds)
        with mock.patch.object(peer_request, "_read_json", wraps=peer_request._read_json) as read:
            self.once()
        self.assertEqual({Path(call.args[0]).name for call in read.call_args_list} - {"index.json"}, set())
        # A long-closed one that opens again is listed at once.
        peer_request._atomic_write(peer_request._record_path(old), {**value, "state": "open", "updated": time.time()})
        self.assertEqual(set(self.rows()), {rid, old})


class Seats(Panel, idle.Isolated):
    who = ("claude", "claude-c")

    def setUp(self):
        super().setUp()
        self.lineage_fixture()
        handover.publish_lineage_rows(self.dispatch_root)
        self.quiet()
        self.values["cwd"] = str(self.root)

    def request_of(self, sid):
        rid = peer_request.reserve({"harness": "claude", "session_id": sid}, {"harness": "codex", "session_id": "fixture-peer"}, title="of " + sid)
        peer_request.commit_open(rid, os.urandom(16).hex())
        return rid

    def test_a_seat_handed_on_and_a_ledger_rewritten_replaced_or_gone(self):
        rid = self.request_of("claude-a")
        listed = lambda: [row["id"] for row in self.draw()["panel"]["requests"]]  # noqa: E731
        self.assertEqual(listed(), [rid])
        chain = self.sessions / "seat-chain.jsonl"
        aged()
        self.append("seat-003", {"ts": 13, "harness": "claude", "sid": "s-3", "event": "prompt"})
        self.assertEqual(listed(), [rid])                   # (a prompt elsewhere moves no seat)
        self.append("seat-chain", {"ts": 14, "harness": "claude", "sid": "claude-d", "event": "succession",
                                   "source": "tidy-clear", "from": "claude-c"})
        self.assertEqual(listed(), [])
        same_size(chain, '"sid": "claude-d"', '"sid": "claude-x"')
        self.assertEqual(listed(), [])
        self.who = ("claude", "claude-x")
        self.assertEqual(listed(), [rid])
        kept = "".join(line + "\n" for line in chain.read_text().splitlines()[:-1])
        chain.with_name("new").write_text(kept)
        os.replace(chain.with_name("new"), chain)
        self.assertEqual(listed(), [])
        self.who = ("claude", "claude-c")
        self.assertEqual(listed(), [rid])
        chain.unlink()
        self.assertEqual(listed(), [])
        self.write_ledger("seat-new", [{"ts": 15, "harness": "claude", "sid": "claude-c", "event": "succession",
                                        "source": "tidy-clear", "from": "claude-a"}])
        self.assertEqual(listed(), [rid])

    def test_an_append_reads_that_ledger_alone(self):
        self.draw()
        self.append("seat-003", {"ts": 13, "harness": "claude", "sid": "s-3", "event": "prompt"})
        with mock.patch.object(handover, "_observed_ledger_bytes", wraps=handover._observed_ledger_bytes) as read, \
                mock.patch.object(handover, "_build_lineage_graph_uncached", side_effect=AssertionError("built again")):
            self.once()
            self.once()
        self.assertEqual([call.args[0].name for call in read.call_args_list], ["seat-003.jsonl"])

    def test_a_ledger_that_cannot_be_read_is_not_covered_by_the_last_one(self):
        rid = self.request_of("claude-c")
        self.assertEqual([row["id"] for row in self.draw()["panel"]["requests"]], [rid])
        broken = self.sessions / "broken.jsonl"
        broken.mkdir()
        self.assertEqual(handover.seats_moved(), {})
        self.draw()
        broken.rmdir()
        self.assertEqual(self.draw()["panel"]["requests"][0]["id"], rid)

    def test_a_read_that_failed_once_is_not_kept_though_its_file_stands(self):
        rid = self.request_of("claude-c")
        titles.append_timeline("claude-c", {"kind": "prompt", "at": time.time() - 9, "text": "한 말", "said": True})
        aged()
        real = os.open

        def fails(path, *args, **kwargs):
            if str(path).endswith((rid + ".json", "index.json")):
                raise OSError(24, "too many open files")
            return real(path, *args, **kwargs)
        with mock.patch.object(os, "open", fails), mock.patch.object(titles, "_timeline_record", side_effect=OSError):
            failed = self.once()["panel"]
        self.assertEqual((failed["requests"], failed.get("said")), ([], None))
        panel = self.draw()["panel"]
        self.assertEqual(([row["id"] for row in panel["requests"]], panel["said"]["text"]), ([rid], "한 말"))

    def test_each_open_that_fails_once_is_made_good_at_the_next_draw(self):
        self.request_of("claude-c")
        titles.append_timeline("claude-c", {"kind": "prompt", "at": time.time() - 9, "text": "한 말", "said": True})
        marker = Path(steward._peer_message_module().steward_marker_path("claude", "claude-c"))
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"harness": "claude", "session_id": "claude-c", "generation": "g1", "targets": {"self": {
            "source": "explicit", "kind": "explicit", "harness": "unknown", "name": "-", "ts": "2026-12-30T00:00:00Z"}}}))
        folder = self.root / "repo"
        (folder / ".git").mkdir(parents=True)
        (folder / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
        self.write_ledger(session_tidy._pane_seat_of("w1:p1").key, [
            {"ts": 1, "harness": "claude", "sid": "old", "event": "start", "source": "startup", "cwd": str(folder), "pane": "w1:p1"},
            {"ts": 2, "harness": "claude", "sid": "new", "event": "start", "source": "clear", "cwd": str(folder), "pane": "w1:p1"}])
        aged()
        self.each_open_fails_once()
        kept = [None]

        def ids():
            with kept[0].draw():
                return steward._drawn_pane_ids("claude", "new", "w1:p1", str(folder))
        renew = lambda: kept.__setitem__(0, observation.KeptReads())  # noqa: E731
        renew()
        self.assertEqual(ids(), (["old"], []))
        self.each_open_fails_once(ids, renew)

    def test_the_notice_of_a_native_seat_is_read_in_a_draw(self):
        seat = session_tidy.Seat("native", "native-seat", harness="claude", native={"pid": 1}, sid="claude-n")
        with observation.KeptReads().draw():
            self.assertEqual(session_tidy._notice_groups(seat, "claude", "claude-n", now=time.time())[1], [])

    def test_the_steward_mark_on_and_off(self):
        seen = []
        real = steward.role_flag

        def note(*args, **kwargs):
            seen.append(real(*args, **kwargs))
            return seen[-1]
        with mock.patch.object(steward, "role_flag", note):
            def shown():
                seen.clear()
                self.draw()
                self.assertEqual(len(set(seen)), 1, seen)
                return seen[0]
            self.assertFalse(shown())
            peer = steward._peer_message_module()
            path = Path(peer.steward_marker_path("claude", "claude-c"))
            path.parent.mkdir(parents=True, exist_ok=True)
            marker = {"harness": "claude", "session_id": "claude-c", "updated": "2026-12-30T00:00:00Z", "generation": "g1", "targets": {
                "self": {"source": "explicit", "kind": "explicit", "harness": "unknown", "name": "-", "ts": "2026-12-30T00:00:00Z"}}}
            path.write_text(json.dumps(marker))
            self.assertTrue(shown())
            aged()
            self.assertTrue(shown())
            same_size(path, '"name": "-"', '"name": "z"')
            self.assertFalse(shown())
            other = path.with_suffix(".new")
            other.write_text(json.dumps(marker))
            os.replace(other, path)
            self.assertTrue(shown())
            aged()
            self.assertTrue(shown())
            path.unlink()
            self.assertFalse(shown())

    def test_steward_relations_and_a_pane_s_earlier_sessions_are_the_ones_read_afresh(self):
        kept = observation.KeptReads()

        def relations():
            with kept.draw():
                shell._display_reads()
                shown = json.loads(json.dumps(steward.read_relations()))
            self.assertEqual(shown, json.loads(json.dumps(handover.resolved_steward_relations(include_released=True))))
            return [(row["generation"], row["released"]) for row in shown]
        self.assertEqual(relations(), [])
        path = Path(steward._peer_message_module().steward_marker_path("claude", "claude-c"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"harness": "claude", "session_id": "claude-c", "seat_key": "seat-chain", "generation": "g1", "targets": {
            "t": {"source": "start", "kind": "start", "harness": "claude", "session_id": "s-3", "ts": "2026-12-30T00:00:00Z"}}}))
        first = relations()
        self.assertEqual([released for _generation, released in first], [False])
        aged()
        self.assertEqual(relations(), first)
        same_size(path, '"generation": "g1"', '"generation": "g2"')
        second = relations()
        self.assertNotEqual(second, first)
        self.append("seat-chain", {"ts": 20, "harness": "claude", "sid": "claude-c", "event": "steward-release",
                                   "generation": second[0][0], "seat_key": "seat-chain"})
        self.assertEqual(relations(), [(second[0][0], True)])
        path.unlink()
        self.assertEqual(relations(), [])

        from fleet.collectors import herdr
        folder = self.root / "repo"
        (folder / ".git").mkdir(parents=True)
        (folder / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
        cwd, seat = str(folder), session_tidy._pane_seat_of("w1:p1")

        def ids():
            with kept.draw():
                shown = steward._drawn_pane_ids("claude", "new", "w1:p1", cwd)
            self.assertEqual(shown, (herdr.pane_session_aliases("claude", "new", "w1:p1", cwd),
                                     herdr._clear_gpu_session_aliases("claude", "new", "w1:p1", cwd)))
            return shown
        self.assertEqual(ids(), ([], []))
        rows = [{"ts": 1, "harness": "claude", "sid": "old", "event": "start", "source": "startup", "cwd": cwd, "pane": "w1:p1"},
                {"ts": 2, "harness": "claude", "sid": "new", "event": "start", "source": "clear", "cwd": cwd, "pane": "w1:p1"}]
        self.write_ledger(seat.key, rows)
        self.assertEqual(ids(), (["old"], []))
        aged()
        ids()
        self.append(seat.key, {"ts": 3, "harness": "claude", "sid": "new", "event": "handover", "source": "clear", "from": "old",
                               "bindings": [], "pane": "w1:p1"})
        self.assertEqual(ids(), (["old"], ["old"]))
        aged()
        ids()
        (folder / ".git" / "HEAD").unlink()                 # the folder is no repository any more: nothing joins there
        self.assertEqual(ids(), ([], []))

    def test_the_last_words_and_a_new_memory(self):
        said = lambda: (self.draw()["panel"].get("said") or {}).get("text")  # noqa: E731
        self.assertIsNone(said())
        titles.append_timeline("claude-c", {"kind": "prompt", "at": time.time() - 9, "text": "첫 말", "said": True})
        self.assertEqual(said(), "첫 말")
        aged()
        self.assertEqual(said(), "첫 말")
        with mock.patch.object(titles, "_timeline_record", side_effect=AssertionError("read again")):
            self.assertEqual(self.once()["panel"]["said"]["text"], "첫 말")
        titles.append_timeline("claude-c", {"kind": "prompt", "at": time.time() - 5, "text": "둘째 말", "said": True})
        self.assertEqual(said(), "둘째 말")
        path = titles.timeline_path("claude-c")
        aged()
        said()
        same_size(path, "둘째 말", "셋째 말")
        self.assertEqual(said(), "셋째 말")
        os.unlink(path)
        self.assertIsNone(said())

        store = self.root / "memory"
        store.mkdir()
        columns = ("id", "tier", "type", "scope", "cwd_origin", "status", "injection_flag", "topics", "headline", "body", "created")
        con = sqlite3.connect(str(store / "memory.db"))
        self.addCleanup(con.close)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("CREATE TABLE records (%s)" % ", ".join(columns))
        con.commit()

        def keep(rid, body):
            con.execute("INSERT INTO records VALUES (%s)" % ", ".join("?" * len(columns)),
                        (rid, "durable", "fact", "global", "", "active", 0, "[]", "", body, "2026-12-30"))
            con.commit()
        with mock.patch.dict(os.environ, {"MEM_STORE": str(store), "MEM_WRITE_EVENTS": str(store / "write-events.jsonl")}):
            memory._newest_cache.clear()
            ids = lambda: [row["id"] for row in self.draw()["panel"]["memory_items"]]  # noqa: E731
            self.assertEqual(ids(), [])
            keep("m-one", "첫 기억")
            self.assertEqual(ids(), ["m-one"])
            keep("m-two", "둘째 기억")
            self.assertEqual(set(ids()), {"m-one", "m-two"})


class Questions(Panel, unittest.TestCase):
    who = ("claude", "native-question-session")

    def setUp(self):
        from fixtures.message_questions import MessageQuestionFixture
        fixture = MessageQuestionFixture()
        self.f = fixture.__enter__()
        self.addCleanup(fixture.__exit__, None, None, None)
        self.quiet()

    def test_each_open_that_fails_once_is_made_good_at_the_next_draw(self):
        self.f.ask(sid=self.who[1], text="어느 쪽?", choices=["가", "나"])
        self.assertTrue(waits._refresh_cache())
        aged()
        self.each_open_fails_once()

    def test_a_question_asked_answered_and_an_answer_store_that_broke(self):
        open_ones = lambda: [row["id"] for row in self.draw()["questions"] if row["answerable"]]  # noqa: E731
        self.assertTrue(waits._refresh_cache())
        self.assertEqual(open_ones(), [])
        signal, _ = self.f.ask(sid=self.who[1], text="어느 쪽?", choices=["가", "나"])
        self.assertTrue(waits._refresh_cache())
        self.assertEqual(open_ones(), [signal["id"]])
        self.assertEqual(open_ones(), [signal["id"]])
        ref = {"id": signal["id"], "harness": "claude", "session_id": self.who[1]}
        self.assertEqual(self.f.submit(waits.read_selected_request(ref), text="가")["state"], "submitted")
        shown = self.draw()["questions"]
        self.assertEqual([(row["id"], row["answerable"], row["request_state"]) for row in shown], [(signal["id"], False, "submitted")])
        # An answer record that is not one is seen, not covered by the last valid ones.
        path = waits._cache_path()
        value = json.loads(path.read_text())
        self.draw()
        broken = json.loads(json.dumps(value))
        next(iter(broken["selected_responses"].values()))["state"] = "no-such-state"
        other = path.with_name("other")
        other.write_text(json.dumps(broken))
        other.chmod(0o600)
        os.replace(other, path)
        self.assertNotEqual([row.get("request_state") for row in self.draw()["questions"]], ["submitted"])
        path.write_text(json.dumps(value))
        self.assertEqual([row["request_state"] for row in self.draw()["questions"]], ["submitted"])


# (only this file's cases run here; the two it borrows from have their own)
def load_tests(loader, _tests, _pattern):
    suite = unittest.TestSuite()
    for case in (Kept, Requests, Seats, Questions):
        suite.addTests(loader.loadTestsFromName(name, case) for name in loader.getTestCaseNames(case))
    return suite


if __name__ == "__main__":
    unittest.main()
