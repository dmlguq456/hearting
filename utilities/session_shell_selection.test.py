"""A resumed root needs native viewport selection, not retained membership alone."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import importlib.util
import json
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import threading
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'utilities'), str(ROOT / 'tools')]
import session_shell as shell
import pane_ownership
from fleet.collectors import codex

# Resolved once: a fixture may narrow PATH while a test runs.
NODE = shutil.which('node') or 'node'


HELP = '  ← for agents · ? for shortcuts'


def wrapped(text, width, rows):
    """``text`` as Codex 0.177.4 wraps a status line: at a blank or after a hyphen, the last row cut with `…`."""
    lines, row = [], ''
    for piece in re.findall(r'[^\s-]*-|[^\s-]+\s*|\s+', text):
        if row and len((row + piece).rstrip()) > width:
            lines.append(row.rstrip())
            row = piece.lstrip()
        else:
            row += piece
    lines.append(row.rstrip())
    return lines if len(lines) <= rows else [*lines[:rows - 1], lines[rows - 1] + '…']


def codex_screen(status, width, *, draft='', more=(), notice=False, busy=False, ruled=False):
    """One whole Codex 0.177.4 screen: a draft takes the help away, and what notices leave free the status line fills.

    ``busy``: under a running turn a draft shows the key that queues it. ``ruled``: a terminal that names no
    background color gets a line around the composer, not an empty row."""
    edge = '─' * width if ruled else ''
    narrow = width < 64
    last = '  tab to queue message' * busy if draft else '  ← for agents' if narrow else HELP
    if notice:
        last += ('⚠ 2 · f2' if narrow and last else '⚠ 2 warnings · f2 to view').rjust(width - 1 - len(last))
    rows = wrapped(status, width - 2, 3 if last else 4) if status else []
    return ['• transcript', edge, '› ' + (draft or 'Ask Codex to do anything'), *('  ' + row for row in more), edge,
            *('  ' + row for row in rows), *([last] if last or len(rows) < 4 else [])]


class ResumedSelectionTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location(
            'selection_answer_fixture', ROOT / 'utilities/session_shell_answer_current.test.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.fx = module.CurrentAnswerTests()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.old = self.fx.sid
        self.resumed = '00000000-0000-4000-8000-000000000099'
        self.fx.selected = None  # Both loaded roots have this TUI's native origin.
        self.frame_sid = self.resumed
        self.revision = 9
        self.member = (self.fx.native.pid, self.fx.binding['native_start'])
        self.process_row = (self.member[0], 1, self.member[0], 100, self.member[0], self.member[1])
        self.patches = [
            mock.patch.object(shell, 'control', side_effect=self.observe),
            mock.patch.object(codex, 'process_for_thread', side_effect=self.membership),
            mock.patch.object(pane_ownership, '_runtime', return_value=('codex', False)),
            mock.patch.object(pane_ownership, '_registered_worker', return_value=False),
            mock.patch.object(pane_ownership, '_process', return_value=self.process_row),
        ]
        for patch in self.patches:
            patch.start()
            self.addCleanup(patch.stop)

    def observe(self, binding, operation, **_fields):
        self.assertEqual(operation, 'native-selection')
        return dict(ok=True, native_frame=dict(revision=self.revision, epoch=12,
            lines=['› Ask Codex', self.frame_sid + ' · Context 10% used',
                   '← for agents · ? for shortcuts']))

    def membership(self, sid, **kwargs):
        self.assertTrue(kwargs.get('fresh'))
        return self.member if sid in {self.old, self.resumed} else None

    def select_resumed(self):
        self.fx.sid = self.resumed
        self.fx.binding = {**self.fx.binding, 'sid': self.resumed}
        self.assertTrue(shell.publish_binding(self.fx.binding))

    def test_backend_selects_the_current_native_root_without_a_start_hook(self):
        with mock.patch.object(shell.os, 'getppid', return_value=self.fx.binding['host_pid']):
            result = shell._backend_operation(dict(op='selection', binding=self.fx.binding))
        self.assertEqual(result.get('selected_sid'), self.resumed)
        # Observation never rewrites the old attachment or answers a question.
        self.assertEqual(shell.read_binding(shell.binding_path('codex', self.fx.binding['host_pid'])),
                         self.fx.binding)

    def test_resumed_answer_uses_the_existing_queue_and_rechecks_selection_at_effect(self):
        self.select_resumed()
        self.fx.ask('Question in resumed root')
        self.assertTrue(self.fx.answer()['ok'])
        _text, ref, _recipient = self.fx.fx.prepare(self.fx.signal)
        self.frame_sid = self.old
        result = self.fx.deliver(ref)
        self.assertNotIn('thread/queue/add', self.fx.rpcs)
        self.assertIn('current-session-unverified', result.get('reason', ''))
        self.frame_sid = self.resumed
        self.fx.rpcs.clear()
        self.fx.deliver(ref)
        self.assertEqual(self.fx.rpcs.count('thread/queue/add'), 1)

    def test_old_answer_cannot_borrow_the_resumed_root_or_its_display(self):
        self.fx.ask()
        self.assertFalse(self.fx.answer()['ok'])
        self.assertIsNone(self.fx.fx.record(self.fx.signal))

    def test_a_conflicting_status_row_through_the_host_never_answers_the_old_root(self):
        # Both roots in this TUI, no process-native current, the screen shows the
        # resumed root after a UUID-shaped field: the old root's question stays shut.
        screen = ['› Ask Codex', self.old + ' · Context 10% used · ' + self.resumed]
        frame = FooterReaderParityTests.host_frames(self, [screen])[0]
        with mock.patch.object(shell, 'control', return_value=dict(ok=True, native_frame=frame)):
            self.assertIsNone(shell._codex_selected_root(self.fx.binding))
            self.fx.ask('Question in previously retained root')
            self.assertFalse(self.fx.answer()['ok'])
        self.assertEqual(self.fx.rpcs.count('thread/queue/add'), 0)
        self.assertIn(self.resumed, frame['lines'][1])

    def test_selection_needs_stable_frames_and_the_same_native_lifetime(self):
        self.select_resumed()
        self.assertTrue(shell.answer_attachment_current(self.fx.binding))
        for member in (None, (self.fx.native.pid + 1, self.member[1]),
                       (self.fx.native.pid, '0')):
            with self.subTest(member=member), mock.patch.object(codex, 'process_for_thread', return_value=member):
                self.assertFalse(shell.answer_attachment_current(self.fx.binding))
        first = self.observe(self.fx.binding, 'native-selection')
        second = dict(ok=True, native_frame={**first['native_frame'], 'revision': 10})
        with mock.patch.object(shell, 'control', side_effect=[first, second]):
            self.assertFalse(shell.answer_attachment_current(self.fx.binding))
        second = dict(ok=True, native_frame={**first['native_frame'], 'epoch': 13})
        with mock.patch.object(shell, 'control', side_effect=[first, second]):
            self.assertFalse(shell.answer_attachment_current(self.fx.binding))
        moved = dict(ok=True, native_frame={**first['native_frame'], 'revision': 10,
                                            'lines': ['›', self.old + ' · Context 10% used']})
        with mock.patch.object(shell, 'control', side_effect=[first, moved]):
            self.assertFalse(shell.answer_attachment_current(self.fx.binding))

    def test_a_tui_without_a_daemon_is_corroborated_by_its_own_native_proof(self):
        # --no-daemon has no daemon membership; the exact native proof of the same
        # thread stands in for it. Membership of another process still refuses.
        self.select_resumed()
        for native, member, expected in ((self.resumed, None, True), (None, None, False),
                                         (self.old, None, False),
                                         (self.resumed, (self.fx.native.pid + 1, self.member[1]), False)):
            self.fx.selected = native
            with self.subTest(native=native, member=member), \
                    mock.patch.object(codex, 'process_for_thread', return_value=member):
                self.assertEqual(shell.answer_attachment_current(self.fx.binding), expected)

    def test_a_repaint_between_the_reads_leaves_the_decision_to_native_proof(self):
        # A working turn repaints the screen between the two reads. The frame is
        # then no observation: only an independent native proof of this same root
        # can pass, exactly as when no frame is available at all.
        self.select_resumed()
        first = self.observe(self.fx.binding, 'native-selection')
        repaint = dict(ok=True, native_frame={**first['native_frame'], 'revision': 10})
        # No native proof observed after a repaint is unknown (None), not a proved change.
        for native, expected in ((None, None), (self.old, False), (self.resumed, True)):
            self.fx.selected = native
            with self.subTest(native=native), \
                    mock.patch.object(shell, 'control', side_effect=[first, repaint]):
                self.assertEqual(shell.answer_attachment_current(self.fx.binding), expected)
        with mock.patch.object(pane_ownership, '_runtime', side_effect=[('codex', False), ('codex', True)]):
            self.assertFalse(shell.answer_attachment_current(self.fx.binding))
        with mock.patch.object(codex, 'session_id_of_process', side_effect=[None, None, self.old]):
            self.assertFalse(shell.answer_attachment_current(self.fx.binding))
        background = (*self.process_row[:4], self.member[0] + 1, self.member[1])
        with mock.patch.object(pane_ownership, '_process', return_value=background):
            self.assertFalse(shell.answer_attachment_current(self.fx.binding))
        with mock.patch.object(pane_ownership, '_process', side_effect=[self.process_row, background]):
            self.assertFalse(shell.answer_attachment_current(self.fx.binding))

    def test_unknown_conflicting_or_non_native_footer_never_authorizes_an_answer(self):
        self.select_resumed()
        for lines in (['›', 'custom status', '? for shortcuts'],
                      ['›', self.resumed, 'Hearting projected status'],
                      ['›', self.old + ' · ' + self.resumed, '? for shortcuts'],
                      ['›', self.resumed[:-3] + '…', '? for shortcuts']):
            with self.subTest(lines=lines), mock.patch.object(shell, 'control',
                    return_value=dict(ok=True, native_frame=dict(revision=9, epoch=12, lines=lines))):
                self.assertFalse(shell.answer_attachment_current(self.fx.binding))
        self.fx.selected = self.resumed
        with mock.patch.object(shell, 'control', return_value=dict(ok=True,
                native_frame=dict(revision=9, epoch=12, lines=[], invalid=True))):
            self.assertFalse(shell.answer_attachment_current(self.fx.binding))
        self.fx.selected = self.old  # Independent, current native proof conflicts.
        self.assertFalse(shell.answer_attachment_current(self.fx.binding))

    def test_an_unselected_seat_answers_for_the_thread_its_native_shows(self):
        # A new Codex before its first message: the host published its seat as '-' (12-13),
        # and the first input asks this seat's native for the thread it is on.
        seat = {**self.fx.binding, 'sid': '-'}
        self.assertTrue(shell.publish_binding(seat))
        pid, birth = seat['native_pid'], seat['native_start']
        self.assertIs(shell._codex_current_root(pid, birth, self.resumed), True)
        self.assertIs(shell._codex_current_root(pid, birth, self.old), False)
        self.frame_sid = self.old  # the footer shows another thread: proved, not guessed
        self.assertIs(shell._codex_current_root(pid, birth, self.resumed), False)
        # A footer with no thread-id: the native's own proof decides, as with no seat at all.
        plain = dict(ok=True, native_frame=dict(revision=9, epoch=12, lines=['›', 'custom status', '? for shortcuts']))
        for native, expected in ((self.resumed, True), (None, None), (self.old, False)):
            self.fx.selected = native
            with self.subTest(native=native), mock.patch.object(shell, 'control', return_value=plain):
                self.assertIs(shell._codex_current_root(pid, birth, self.resumed), expected)
        # A frame the host could not judge (12-14 review): it names no root, so it refuses
        # nothing for a seat that claims none; the native's own proof decides.
        invalid = dict(ok=True, native_frame=dict(revision=9, epoch=12, lines=[], invalid=True))
        for native, expected in ((self.resumed, True), (None, None), (self.old, False)):
            self.fx.selected = native
            with self.subTest(frame='invalid', native=native), mock.patch.object(shell, 'control', return_value=invalid):
                self.assertIs(shell._codex_current_root(pid, birth, self.resumed), expected)

    def test_an_unjudged_frame_at_the_first_start_hook_does_not_keep_the_seat_unselected(self):
        # A shared daemon's first start hook of a new Codex is checked against the seat it has
        # then ('-'). Before 12-14 an invalid frame refused that start, so the seat stayed '-'
        # until a later start or selection; now the native's own proof of the thread admits it.
        import session_tidy
        daemon = (os.getpid(), 0, 0, 0, 0, shell.process(os.getpid())['start'])
        invalid = dict(ok=True, native_frame=dict(revision=9, epoch=12, lines=[], invalid=True))

        def owner():
            with mock.patch.object(pane_ownership, '_caller_runtime', return_value=(daemon, True)), \
                 mock.patch.object(codex, 'process_for_thread',
                                   side_effect=lambda sid, **_kw: self.member if sid == self.resumed else None), \
                 mock.patch.object(session_tidy, 'is_worker', return_value=False), \
                 mock.patch.object(shell, 'control', return_value=invalid):
                return shell._lifecycle_owner('codex', self.resumed, {})

        self.assertTrue(shell.publish_binding({**self.fx.binding, 'sid': '-'}))
        for native, admitted in ((self.resumed, True), (None, False), (self.old, False)):
            self.fx.selected = native
            with self.subTest(seat='-', native=native):
                found = owner()
                self.assertEqual(found is not None, admitted)
                if found:
                    self.assertEqual(found[0]['pid'], self.fx.binding['native_pid'])
        # A selected seat keeps the footer's protection: the same frame still refuses.
        self.assertTrue(shell.publish_binding(self.fx.binding))
        self.fx.selected = self.resumed
        self.assertIsNone(owner())

    def reopened(self, command, *, left=True):
        """This window as one reopened by ``command`` that Codex names no thread for."""
        argv = shell.process_row.argv
        self.member = None
        stack = contextlib.ExitStack()
        for target, name, value in (
                (shell.process_row, 'argv', lambda pid: ([os.fsencode(word) for word in command]
                                                         if pid == self.fx.native.pid else argv(pid))),
                (codex, 'thread_unclaimed', lambda sid, pid, *_a, **_k: (
                    left and (sid, pid) == (self.resumed, self.fx.native.pid)))):
            stack.enter_context(mock.patch.object(target, name, value))
        return stack

    def test_a_window_reopened_during_a_turn_is_known_by_its_command_and_footer(self):
        # Codex keeps naming the window before it: no membership, and no thread for this one.
        seat = {**self.fx.binding, 'sid': '-'}
        self.assertTrue(shell.publish_binding(seat))
        pid, birth = seat['native_pid'], seat['native_start']
        resume = ['codex', '--yolo', 'resume', self.resumed]
        for name, command, left, footer, expected in (
                ('reopened', resume, True, self.resumed, True),
                ('moved on', resume, True, self.old, False),
                ('no number', ['codex', 'resume', '--last'], True, self.resumed, False),
                ('another number', ['codex', 'resume', self.old], True, self.resumed, False),
                ('Codex says otherwise, or nothing', resume, False, self.resumed, False)):
            self.frame_sid = footer
            with self.subTest(name), self.reopened(command, left=left):
                self.assertIs(shell._codex_current_root(pid, birth, self.resumed) is True, expected)
        self.frame_sid = self.resumed
        with self.reopened(resume):
            first = self.observe(seat, 'native-selection')
            for name, change, expected in (
                    # Its first event comes in a working turn, whose spinner repaints between the reads.
                    ('repaint', {'revision': 10}, True),
                    ('input', {'revision': 10, 'epoch': 13}, False),
                    ('another thread', {'revision': 10, 'lines': ['›', self.old, '? for shortcuts']}, False)):
                second = dict(ok=True, native_frame={**first['native_frame'], **change})
                with self.subTest(name), mock.patch.object(shell, 'control', side_effect=[first, second]):
                    self.assertIs(shell._codex_current_root(pid, birth, self.resumed) is True, expected)
            unread = dict(ok=True, native_frame=dict(revision=9, epoch=12, lines=[]))
            with mock.patch.object(shell, 'control', return_value=unread):  # its command alone is no proof
                self.assertIsNone(shell._codex_current_root(pid, birth, self.resumed))
            # The selected seat keeps the same proof for its deliveries and answers.
            self.select_resumed()
            self.assertTrue(shell.answer_attachment_current(self.fx.binding))

    def test_two_windows_reopened_with_one_thread_name_neither(self):
        seat = {**self.fx.binding, 'sid': '-'}
        self.assertTrue(shell.publish_binding(seat))
        real, twin = shell.bindings, {**seat, 'native_pid': os.getpid(), 'host_pid': 1}
        with self.reopened(['codex', 'resume', self.resumed]):
            self.assertEqual(shell.codex_reopened_owner(self.resumed, {}), (seat['native_pid'], seat['native_start']))
            for other, thread, expected in (('-', self.resumed, False), (self.resumed, '', False),
                                            ('-', self.old, True), (self.old, self.resumed, True)):
                rows = [*real(harness='codex'), {**twin, 'sid': other}]
                launched = {seat['native_pid']: self.resumed, twin['native_pid']: thread}
                with self.subTest(other=other, thread=thread), \
                        mock.patch.object(shell, 'bindings', return_value=rows), \
                        mock.patch.object(shell, 'codex_launch_thread', side_effect=lambda row: launched[row['native_pid']]):
                    self.assertEqual(shell.codex_reopened_owner(self.resumed, {}) is not None, expected)

    def test_a_reopened_windows_first_event_selects_its_thread(self):
        # Its thread's start hook ran in the window before it, so only a prompt or a stop comes.
        import session_tidy
        daemon = (os.getpid(), 0, 0, 0, 0, shell.process(os.getpid())['start'])
        endpoint, token = str(self.fx.fx.root / 'host.sock'), 'token'
        heard, selected = [], ['-']

        def host(connection):
            request = json.loads(connection.makefile().readline())
            heard.append((request['event'], request['sid'], request['seq']))
            known = request['event'] in ('start', 'select') or request['sid'] == selected[0]
            if known:
                selected[0] = request['sid']
            connection.sendall(json.dumps({'ok': known, **({} if known else {'reason': 'selection-changed'})}).encode() + b'\n')

        def report(event, seat):
            selected[0] = seat
            heard.clear()
            self.assertTrue(shell.publish_binding({**self.fx.binding, 'sid': seat}))
            with mock.patch.object(pane_ownership, '_caller_runtime', return_value=(daemon, True)), \
                    mock.patch.object(session_tidy, 'is_worker', return_value=False), \
                    mock.patch.object(codex, 'process_for_thread', return_value=None), \
                    mock.patch('fleet.collectors.procscan.read_environ', return_value={
                        'HEARTING_SHELL_SOCKET': endpoint, 'HEARTING_SHELL_TOKEN': token}):
                shell.lifecycle('codex', event, self.resumed, env={}, seq=40)
            return list(heard)

        with socket.socket(socket.AF_UNIX) as server, self.reopened(['codex', 'resume', self.resumed]):
            server.bind(endpoint)
            server.listen()

            def serve():
                while True:
                    try:
                        connection, _ = server.accept()
                    except OSError:
                        return
                    with connection:
                        host(connection)
            worker = threading.Thread(target=serve, daemon=True)
            worker.start()
            for event in ('prompt', 'stop'):
                with self.subTest(event):
                    self.assertEqual(report(event, '-'), [(event, self.resumed, 40), ('select', self.resumed, 40),
                                                          (event, self.resumed, 41)])
                    self.assertEqual(selected[0], self.resumed)
            self.assertEqual(report('prompt', self.resumed), [('prompt', self.resumed, 40)])
            self.assertEqual(report('start', '-'), [('start', self.resumed, 40)])
            # A window that shows another thread hears nothing of this one.
            self.frame_sid = self.old
            self.assertEqual(report('prompt', '-'), [])
            server.shutdown(socket.SHUT_RDWR)
        worker.join(5)

    def test_a_narrow_window_answers_as_a_wide_one(self):
        # The frames are the host's own, from screens as a narrow Codex window draws them.
        pid, birth = self.fx.binding['native_pid'], self.fx.binding['native_start']
        line = f'{self.resumed} · {self.resumed} · sample-branch-with-a-long-name-0101 · Context 3% used · sample-model high'
        menu = ['  Where should the new conversation run?', '  1. Use current Git worktree', '› 2. Create new Git worktree',
                '                               a separate checkout', '                               elsewhere', '  enter select · esc back']
        screens = {'wrapped': codex_screen(line, 56), 'wrapped under a draft': codex_screen(line, 56, draft='not sent'),
                   'unread': codex_screen(line, 56, draft='not sent', more=['second row']),
                   'no status line': codex_screen('', 56), 'menu': ['', *menu]}
        frames = dict(zip(screens, FooterReaderParityTests.host_frames(self, list(screens.values()))))
        resumed, old = self.resumed, self.old
        for name, native, sid, expected in (
                ('wrapped', None, resumed, True), ('wrapped', None, old, False), ('wrapped', old, old, False),
                ('wrapped under a draft', None, resumed, True), ('wrapped under a draft', None, old, False),
                # Not read: the native's own proof stands, and with none nothing is confirmed.
                ('unread', resumed, resumed, True), ('unread', old, resumed, False), ('unread', None, resumed, None),
                ('no status line', resumed, resumed, True), ('no status line', None, resumed, None),
                # A standing menu refuses whatever the native proves.
                ('menu', resumed, resumed, False), ('menu', None, resumed, False)):
            self.fx.selected = native
            with self.subTest(screen=name, native=native, sid=sid), \
                    mock.patch.object(shell, 'control', return_value=dict(ok=True, native_frame=frames[name])):
                self.assertIs(shell._codex_current_root(pid, birth, sid), expected)

    def test_existing_unique_native_proof_does_not_require_the_new_optional_surface(self):
        self.fx.selected = self.old
        with mock.patch.object(shell, 'control', return_value=dict(ok=False, reason='unsupported-operation')):
            self.assertTrue(shell.answer_attachment_current(self.fx.binding))


class NativeSelectionHostTests(unittest.TestCase):
    def test_actual_control_and_native_output_callbacks_keep_selection_generation(self):
        script = r"""
const fs=require('node:fs'),vm=require('node:vm'),a=require('node:assert/strict');
const source=fs.readFileSync(process.argv[1],'utf8');
const begin=source.indexOf('function nativeSelectionFrame()');
const helpers=begin<0?'':source.slice(begin,source.indexOf('function readAction(',begin));
const request=source.slice(source.indexOf('async function request('),source.indexOf('terminal.parser.registerCsiHandler',source.indexOf('async function request(')));
const A='00000000-0000-4000-8000-000000000099',B='00000000-0000-4000-8000-000000000052';
function context(extra=[]){
 const lines=['transcript '+B,'› PRIVATE HUMAN DRAFT',...extra,'',A+' · Context 10% used','← for agents · ? for shortcuts',''];
 const actions=[];let resolve;
 const c={harness:'codex',sid:B,native:{pid:123,start:'456'},screenRevision:9,epoch:12,selection:1,
   sequence:4,token:'owned',ended:false,relay:false,actions,
   terminal:{rows:lines.length,buffer:{active:{viewportY:0,getLine:i=>({translateToString:()=>lines[i]})}}},
   exact:r=>r.sid===c.sid,source:()=>new Promise(r=>{resolve=r;}),lifecycle:r=>{actions.push(r);},
   release:r=>resolve(r)};
 vm.createContext(c);vm.runInContext(helpers+request,c);return c;
}
(async()=>{
 const c=context(),seen=await c.request({op:'native-selection',sid:B});
 a.equal(seen.ok,true);a.equal(seen.native_frame.revision,9);
 a.deepEqual(Array.from(seen.native_frame.lines),['›',A+' · Context 10% used','? for shortcuts']);
 a.equal(JSON.stringify(seen).includes('PRIVATE HUMAN DRAFT'),false);
 // Only a standing menu refuses; a draft's own row is a screen not read. Neither row is returned.
 for(const [body,refused] of [['PRIVATE_CONTINUATION_SENTINEL',undefined],['Where should the new conversation run?',true]]){
  const hidden=await context([body]).request({op:'native-selection',sid:B});
  a.equal(hidden.native_frame.invalid,refused);a.equal(hidden.native_frame.lines.length,0);
  a.equal(JSON.stringify(hidden).includes(body),false);
 }
 a.equal((await c.request({op:'native-selection',sid:A})).ok,false);
 for(const changed of ['none','screen','input','selection','unproved']){
  const x=context();x.observeNativeSelection();
  if(changed==='screen')x.screenRevision++;
  if(changed==='input')x.epoch++;
  if(changed==='selection')x.selection++;
  x.release({ok:changed!=='unproved',selected_sid:A,native_revision:9,native_epoch:12});
  await new Promise(setImmediate);
  a.equal(x.actions.length,changed==='none'?1:0,changed);
  if(x.actions.length)a.deepEqual(JSON.parse(JSON.stringify(x.actions[0])),
    {token:'owned',harness:'codex',pid:123,start:'456',sid:A,seq:5,event:'select'});
 }
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
        result = subprocess.run(['node', '-e', script, str(ROOT / 'utilities/session-shell/host.cjs')],
                                text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)


    def test_a_screen_painted_during_a_check_is_looked_at_once_it_ends(self):
        script = r"""
const fs=require('node:fs'),vm=require('node:vm'),a=require('node:assert/strict');
const source=fs.readFileSync(process.argv[1],'utf8');
const begin=source.indexOf('function nativeSelectionFrame()');
const helpers=source.slice(begin,source.indexOf('function readAction(',begin));
const A='00000000-0000-4000-8000-000000000099',B='00000000-0000-4000-8000-000000000052';
const lines=['› Ask Codex to do anything','',A+' · '+A];
const calls=[],actions=[];
const c={harness:'codex',sid:B,native:{pid:123,start:'456'},screenRevision:9,epoch:12,selection:1,
  sequence:4,token:'owned',ended:false,relay:false,
  terminal:{rows:lines.length,buffer:{active:{viewportY:0,getLine:i=>({translateToString:()=>lines[i]})}}},
  source:()=>new Promise(r=>calls.push(r)),lifecycle:r=>{actions.push(r);}};
vm.createContext(c);vm.runInContext(helpers,c);
(async()=>{
 c.observeNativeSelection();a.equal(calls.length,1);
 c.screenRevision=10;c.observeNativeSelection();a.equal(calls.length,1);  // skipped while checking
 calls[0]({ok:true,selected_sid:A,native_revision:9,native_epoch:12});
 await new Promise(setImmediate);
 a.equal(actions.length,0);a.equal(calls.length,2);                     // the skipped screen, once
 calls[1]({ok:true,selected_sid:A,native_revision:10,native_epoch:12});
 await new Promise(setImmediate);
 a.equal(actions.length,1);a.equal(actions[0].sid,A);a.equal(calls.length,2);
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
        result = subprocess.run(['node', '-e', script, str(ROOT / 'utilities/session-shell/host.cjs')],
                                text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_clear_keeps_the_model_row_and_a_start_or_switch_reads_it_anew(self):
        # Spec E9 rule 34 (f): `/clear` keeps the process and its model, so the head keeps
        # the model and effort it last observed (context starts empty); a start, a
        # `/resume` or a switch keeps the contract that configured values never stand in
        # for an observed selection.
        script = r"""
const fs=require('node:fs'),vm=require('node:vm'),a=require('node:assert/strict');
const source=fs.readFileSync(process.argv[1],'utf8');
const begin=source.indexOf('async function lifecycle(req)');
const body=source.slice(begin,source.indexOf('async function request(req)',begin));
const input=source.match(/^const QUIET_KEY=.*;$/m)[0]+'\n'+(source.match(/^const CURSOR_KEY=.*;$/m)||[''])[0]+'\n'+(source.match(/^const MOUSE_KEY=.*/m)||[''])[0]+'\n'+source.slice(source.indexOf('async function refreshReadiness()'),source.indexOf('function observeReport(data)'));
const row={pid:10,start:'s'},noop=()=>{};
const c={performance,processRow:()=>row,rootNative:{pid:10,start:'s'},descends:()=>true,sameTerminal:()=>true,token:'t',harness:'claude',sequence:0,
 nativeFooter:null,paintedCommon:[],nativeContext:undefined,sid:'',nativeSelected:{},displayValues:{},panelModel:{},panelSections:undefined,panelLines:[],
 projectionKey:'',footer:'',footerSegments:[],routeDetail:false,routeScroll:0,selection:0,native:null,state:'unknown',nativeTurn:'',turnMark:0,
 seenTurn:null,turnRecord:'',formSeen:false,eventMark:0,clock:0,empty:false,submitted:-1,lastEnter:-1,stoppedAt:0,typed:0,edited:0,retireKeys:new Set(),moused:0,composer:require(require('node:path').join(process.argv[1],'../composer-keys.cjs'))(),composerCaret:()=>({}),typedRevision:-1,LONE_ESC_MS:100,KEY_QUIET_MS:2000,lastHold:'',HOLD_OF:{},block:{leave:noop,update:noop},publishNativeDisplay:noop,
 queueDisplay:noop,scheduled:0,schedule:()=>{c.scheduled++;},currentDelivery:null,releaseHeld:noop,setImmediate:noop,projection:noop,heldStop:noop,resetLatency:noop,
 epoch:0,nativeEpoch:0,unselected:null,routePopup:null,routePage:0,upgradeNote:'',keyTail:'',paste:false,relay:false,screenRevision:0,screenSnapshot:()=>'',queueProjection:noop,
 source:op=>Promise.resolve(op==='readiness'?{ok:true,ready:true}:{})};
vm.createContext(c);vm.runInContext(body+input,c);
const plain=v=>JSON.parse(JSON.stringify(v??null));
let seq=0;
const observed=()=>{
 c.nativeSelected={model:'Opus 5.5',effort:'xhigh'};c.displayValues={model:'Opus 5.5',effort:'xhigh',context:'41%'};
 c.panelModel={...c.panelModel,selected:[{text:'Opus 5.5'},{text:' xhigh'}],model_value:'claude-opus-5-5',effort_value:'xhigh',
  context:[{text:'context 41%'}],session_title:'BEFORE',repo:[{text:'hearting/'}],git:[{text:'(main)'}],quota:[{text:'5h 12%'}]};
};
const start=(sid,how,harness='claude',event='start')=>{c.harness=harness;return c.lifecycle({token:'t',harness,pid:10,start:'s',sid,seq:++seq,event,...(how?{source:how}:{})});};
(async()=>{
 a.equal((await start('A','startup')).ok,true);observed();
 // A start or selection schedules the frame that reads the screen (the context row) at once.
 a.equal(c.scheduled,1,'a start schedules a frame');
 c.routePopup={sid:'A'};
 a.equal((await start('B','clear')).ok,true);a.equal(c.scheduled,2,'a select schedules a frame');
 a.equal(c.routePopup,null,"another session's popup rows are not kept");
 a.deepEqual(plain(c.nativeSelected),{model:'Opus 5.5',effort:'xhigh'});
 a.deepEqual(plain(c.displayValues),{model:'Opus 5.5',effort:'xhigh'},'its context starts empty');
 a.deepEqual(plain(c.panelModel.selected),[{text:'Opus 5.5'},{text:' xhigh'}]);a.equal(c.panelModel.effort_value,'xhigh');
 a.equal(c.panelModel.context,undefined);a.equal(c.panelModel.session_title,undefined);a.equal(c.panelModel.repo[0].text,'hearting/');
 for(const [how,harness,event] of [['resume','claude','start'],['startup','claude','start'],[undefined,'claude','start'],[undefined,'codex','select']]){
  observed();a.equal((await start('S'+seq,how,harness,event)).ok,true);
  a.deepEqual(plain(c.nativeSelected),{},how+' '+event);a.equal(c.panelModel.selected,undefined,how+' '+event);
  a.equal(c.panelModel.repo[0].text,'hearting/',how+' '+event);
 }
 // RV-PR1565 F1: a start or select follows the Enter that chose it (a resume picker), so that
 // frontier is submitted and the screen reading may settle it; a key typed after it is a draft.
 for(const [how,harness,event] of [['resume','claude','start'],[undefined,'codex','select']]){
  c.observeInput(Buffer.from('\x1b[B\r'));a.equal((await start('E'+seq,how,harness,event)).ok,true);
  a.equal(c.submitted,c.lastEnter,how+' '+event);await c.refreshReadiness();a.equal(c.empty,true,how+' '+event);
  c.observeInput(Buffer.from('x'));await c.refreshReadiness();a.equal(c.empty,false,'a key after the '+event+' is a draft');
 }
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
        result = subprocess.run(['node', '-e', script, str(ROOT / 'utilities/session-shell/host.cjs')],
                                text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_preselect_pane_reads_its_composer_like_a_selected_seat(self):
        # A pane with no SID yet (selection pending) is read through the same
        # readiness path: an empty composer reads empty, a draft does not, and
        # no reading at all stays on the safe not-empty side.
        script = r"""
const fs=require('node:fs'),vm=require('node:vm'),a=require('node:assert/strict');
const source=fs.readFileSync(process.argv[1],'utf8');
const input=source.match(/^const QUIET_KEY=.*;$/m)[0]+'\n'+(source.match(/^const CURSOR_KEY=.*;$/m)||[''])[0]+'\n'+(source.match(/^const MOUSE_KEY=.*/m)||[''])[0]+'\n'+source.slice(source.indexOf('async function refreshReadiness()'),source.indexOf('function observeReport(data)'));
let reply={ok:true,ready:true},calls=0;
const c={performance,harness:'opencode',sid:'',state:'idle',sequence:0,selection:0,epoch:0,screenRevision:0,
 nativeEpoch:0,submitted:-1,lastEnter:-1,stoppedAt:0,typed:0,edited:0,retireKeys:new Set(),moused:0,keyRevision:0,keyAt:0,keyTail:'',paste:false,relay:false,
 composer:require(require('node:path').join(process.argv[1],'../composer-keys.cjs'))(),composerCaret:()=>({}),typedRevision:-1,LONE_ESC_MS:100,
 currentDelivery:null,empty:false,lastHold:'',KEY_QUIET_MS:2000,HOLD_OF:{},screenSnapshot:()=>'',
 queueDisplay:()=>{},queueProjection:()=>{},source:op=>{calls++;return Promise.resolve(op==='readiness'?reply:{});}};
vm.createContext(c);vm.runInContext(input,c);
(async()=>{
 a.equal(c.sid,'');
 await c.refreshReadiness();
 a.equal(calls,1,'a preselect pane asks for a readiness reading');
 a.equal(c.empty,true,'an empty preselect composer reads empty');
 reply={ok:true,ready:false,reason:'draft'};
 await c.refreshReadiness();
 a.equal(c.empty,false,'a drafted preselect composer does not read empty');
 reply={ok:false,reason:'unavailable'};
 a.equal(await c.refreshReadiness(),'unavailable');
 a.equal(c.empty,false,'no reading keeps the safe not-empty side');
 c.observeInput(Buffer.from('x'));
 await c.refreshReadiness();
 a.equal(c.empty,false,'keys typed before any select are not settled empty');
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
        result = subprocess.run(['node', '-e', script, str(ROOT / 'utilities/session-shell/host.cjs')],
                                text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)


class ShownStateOrderTests(unittest.TestCase):
    def test_event_orders_draw_the_natives_own_state(self):
        # Review RV-PR1560 R1-R3, R5: host.cjs's own shownState/noteTurn/readTurnRecord/
        # observeForm text, fed scripted event orders (the review's probe); lifecycle's
        # `state`/`eventMark` changes replayed as lifecycle() applies them.
        script = r"""
const fs=require('node:fs'),a=require('node:assert/strict');
const src=fs.readFileSync(process.argv[1],'utf8');
const block=src.slice(src.indexOf("let nativeTurn = ''"),src.indexOf('let nativeEpoch = 0'));
function world(h){
  return new Function('uid','processRows',`
  let harness=${JSON.stringify(h)},state='unknown',sid='s1',relay=false,ended=false,selection=0,screenRevision=0;
  function queueDisplay(){}function schedule(){}function screenSnapshot(){return 'snap'+screenRevision;}
  let reply=null;async function source(op,x){return reply(op,x);}
  const native={pid:1,start:'7'};let current={};
  const fs={lstatSync:()=>({isFile:()=>true,uid,size:64}),readFileSync:()=>JSON.stringify(current)};
  ${block}
  turnRecord='/record';
  function hook(ev){const was=state;
    if(ev==='select'){state='unknown';nativeTurn='';turnMark=0;seenTurn=null;formSeen=false;eventMark=++clock;return;}
    if(ev==='prompt')state='working';else if(ev==='stop'||ev==='idle')state='idle';else if(ev==='working')state='working';else state='blocked';
    eventMark=++clock;if(state==='blocked'&&was!=='blocked')formSeen=false;}
  const record=fields=>{current={pid:1,procStart:'7',sessionId:'s1',...fields};readTurnRecord();};
  return {hook,record,reading:turn=>noteTurn(turn,++clock),shown:()=>shownState(),observeForm,setReply:f=>{reply=f;},
    bump:()=>{screenRevision++;},get state(){return state;}};`)(process.getuid(),
    require(require('node:path').join(require('node:path').dirname(process.argv[1]),'process-row.cjs')));
}
const tick=()=>new Promise(r=>setTimeout(r,5));
(async()=>{
 // Claude: the record wins over late hooks (C1, C2); an unmapped status leaves the hooks (C4).
 {const w=world('claude');w.hook('select');w.record({status:'idle'});w.hook('prompt');w.record({status:'busy'});w.record({status:'idle'});
  w.record({status:'busy'});w.hook('stop');a.equal(w.shown(),'working','C1');}
 {const w=world('claude');w.hook('select');w.record({status:'idle'});w.record({status:'busy'});w.record({status:'idle'});w.hook('prompt');
  a.equal(w.shown(),'idle','C2');a.equal(w.state,'working');}
 {const w=world('claude');w.hook('select');w.record({status:'busy'});w.hook('stop');w.record({status:'shell'});a.equal(w.shown(),'idle','C4');}
 // R1: a menu or settings dialog is not an answer wait; the person's own reasons are; an unlisted one is the hooks'.
 for(const [why,want] of [['dialog open','idle'],['permission prompt','blocked'],['input needed','blocked'],['worker request','blocked'],
   ['sandbox request','blocked'],['goal proposal','blocked'],['a reason not listed','idle'],[undefined,'idle']]){
  const w=world('claude');w.hook('select');w.record({status:'idle'});w.hook('stop');w.record({status:'waiting',waitingFor:why});
  a.equal(w.shown(),want,'C3 '+why);a.equal(w.state,'idle');
 }
 // A dialog says nothing about the turn: the previous reading stands (a running turn beside
 // `/btw`; an idle one under a late `prompt` hook); after an answer wait the hooks say.
 {const w=world('claude');w.hook('select');w.record({status:'busy'});w.hook('prompt');w.record({status:'waiting',waitingFor:'dialog open'});
  a.equal(w.shown(),'working','dialog beside a running turn');}
 {const w=world('claude');w.hook('select');w.record({status:'busy'});w.record({status:'idle'});w.hook('prompt');
  w.record({status:'waiting',waitingFor:'dialog open'});a.equal(w.shown(),'idle','dialog after the turn, its prompt hook late');}
 {const w=world('claude');w.hook('select');w.record({status:'waiting',waitingFor:'permission prompt'});a.equal(w.shown(),'blocked');
  w.hook('working');w.record({status:'waiting',waitingFor:'dialog open'});a.equal(w.shown(),'working','after an answer wait the hooks say');}
 // R5: a record written for another session or another process changes nothing.
 for(const other of [{sessionId:'another'},{procStart:'8'},{pid:2}]){
  const w=world('claude');w.hook('select');w.record({status:'idle'});w.hook('stop');w.record({status:'busy',...other});
  a.equal(w.shown(),'idle',JSON.stringify(other));
 }
 // R3: right after a resume a rollout ending in `task_started` is not a running turn (X1);
 // its idle is taken; a turn seen starting after that reads as running.
 {const w=world('codex');w.hook('select');w.reading('working');a.equal(w.shown(),'unknown','X1');a.equal(w.state,'unknown');}
 {const w=world('codex');w.hook('select');w.reading('idle');a.equal(w.shown(),'idle');w.reading('working');a.equal(w.shown(),'working');}
 {const w=world('claude');w.hook('select');w.record({status:'busy'});a.equal(w.shown(),'working','a live Claude record is not held back');}
 // R2: one screen the judgment misses does not hold the panel at running (X3);
 // a question seen again turns it back to waiting while the hooks wait.
 {const w=world('codex');w.hook('select');w.reading('idle');w.hook('prompt');w.reading('working');w.hook('blocked');
  const seq=['form-open',null,'form-open','form-open'];let i=0;w.setReply(async()=>({ok:true,reason:seq[Math.min(i++,seq.length-1)]}));
  const states=[];for(let k=0;k<4;k++){w.bump();w.observeForm();await tick();states.push(w.shown());}
  a.deepEqual(states,['blocked','working','blocked','blocked'],'X3');a.equal(w.state,'blocked');}
 // Review 1127 🔴3: a screen too large to carry is no reading of the question (the host refuses it,
 // `ok:false`): the panel stays at waiting between two readings that see the question.
 {const w=world('codex');w.hook('select');w.reading('idle');w.hook('prompt');w.reading('working');w.hook('blocked');
  const seq=[{ok:true,reason:'form-open'},{ok:false,reason:'screen-large'},{ok:true,reason:'form-open'}];let i=0;
  w.setReply(async()=>seq[Math.min(i++,seq.length-1)]);
  const states=[];for(let k=0;k<3;k++){w.bump();w.observeForm();await tick();states.push(w.shown());}
  a.deepEqual(states,['blocked','blocked','blocked'],'too large');a.equal(w.state,'blocked');}
 // An approval: the question gone, the turn runs on, and the next hook takes over.
 {const w=world('codex');w.hook('select');w.reading('idle');w.hook('prompt');w.reading('working');w.hook('blocked');
  const seq=['form-open',null,null];let i=0;w.setReply(async()=>({ok:true,reason:seq[Math.min(i++,seq.length-1)]}));
  const states=[];for(let k=0;k<3;k++){w.bump();w.observeForm();await tick();states.push(w.shown());}
  a.deepEqual(states,['blocked','working','working'],'approved');w.hook('working');a.equal(w.shown(),'working');w.hook('stop');a.equal(w.shown(),'idle');}
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
        result = subprocess.run(['node', '-e', script, str(ROOT / 'utilities/session-shell/host.cjs')],
                                text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)


class FooterReaderParityTests(unittest.TestCase):
    """The host frame and the Python footer reader name the same current thread."""
    FIXTURES = ROOT / 'utilities/fixtures/codex-0.163-shared-footer'
    REAL = {'side-133x30-native91.txt': '01a1c650-6f32-7880-bb70-815b30d8bd06',
            'bottom-80x24.txt': '01a1c655-bacb-75a2-b8d1-2997f18b9fcd',
            # A UUID-shaped git branch drawn before the real thread-id: a conflict.
            'branch-first-133x30.txt': None, 'branch-first-80x24.txt': None}
    T = '01a1c520-2193-71f0-a79c-b1fb86bd1a21'
    OTHER = '99a1c520-2193-71f0-a79c-b1fb86bd1a21'

    def host_frames(self, screens):
        script = r"""
const fs=require('node:fs'),vm=require('node:vm');
const source=fs.readFileSync(process.argv[1],'utf8'),screens=JSON.parse(fs.readFileSync(0,'utf8'));
const begin=source.indexOf('function nativeSelectionFrame()');
const fn=source.slice(begin,source.indexOf('let checkingNativeSelection=',begin));
const c={screenRevision:3,epoch:1};vm.createContext(c);vm.runInContext(fn+'\nthis.frame=nativeSelectionFrame;',c);
console.log(JSON.stringify(screens.map(lines=>{
 c.terminal={rows:lines.length,
   buffer:{active:{viewportY:0,getLine:i=>({translateToString:()=>lines[i]})}}};
 return c.frame();
})));
"""
        result = subprocess.run([NODE, '-e', script, str(ROOT / 'utilities/session-shell/host.cjs')],
                                input=__import__('json').dumps(screens), text=True,
                                capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return __import__('json').loads(result.stdout)

    @staticmethod
    def current(state_sid):
        state, sid = state_sid
        return sid if state == 'current' else None

    def test_both_readers_agree_on_real_and_edge_screens(self):
        real = {name: self.FIXTURES.joinpath(name).read_text().splitlines() for name in self.REAL}
        prompt = ['', '› Ask Codex to do anything', '']
        rows = [
            # Status line alone (Codex 0.163, no help row).
            f'  {self.T} · {self.T} · master · Context 0% used · gpt default',
            f'  {self.T} · proj · Context 12% used',
            f'  {self.T} · {self.T[:-3]}…',
            f'  {self.T} · {self.T[:8]}…  ⚠ 1 warning · f2 to view',
            # Not a status line: no identity.
            f'  text mentioning {self.T}', f'  {self.T} · master',
            f'  {self.T} · {self.OTHER[:20]}…', f'  title · {self.T} · Context 1% used',
            # Conflicting ids on an accepted row: every id reaches the Python reader.
            f'  {self.T} · Context 0% used · {self.OTHER}', f'  {self.T} · {self.T} · {self.OTHER}',
            f'  {self.T} · Context 10% used · {self.OTHER[:20]}…',
        ]
        layouts = {name: lines for name, lines in real.items()}
        layouts.update({f'row-{i}': prompt + [row] for i, row in enumerate(rows)})
        layouts.update({
            'help-first': prompt + [f'  {self.T} · Context 10% used', '  ← for agents · ? for shortcuts'],
            'help-last': prompt + [f'  proj · {self.T}', '  ? for shortcuts'],
            'help-compact': prompt + [f'  {self.T} · {self.T}', '  ← for agents'],
            'help-conflict': prompt + [f'  {self.T} · x · {self.OTHER}', '  ? for shortcuts'],
            'menu': prompt + ['  Where should the new conversation run?'],
            'no-prompt': ['  ' + self.T + ' · ' + self.T],
        })
        frames = dict(zip(layouts, self.host_frames(list(layouts.values()))))
        for name, lines in layouts.items():
            with self.subTest(screen=name):
                frame = frames[name]
                direct = self.current(pane_ownership._codex_current_footer(lines))
                via_host = (None if frame.get('invalid')
                            else self.current(pane_ownership._codex_current_footer(frame['lines'])))
                self.assertEqual(via_host, direct)
                if name in self.REAL:
                    self.assertEqual(direct, self.REAL[name])
                if name in {'row-8', 'row-9', 'row-10'}:
                    self.assertIsNone(direct)
                # Only identity evidence leaves the native viewport.
                for line in frame['lines']:
                    self.assertNotIn('master', line)
                    self.assertNotIn('warning', line)

    def test_every_composed_status_row_reads_the_same_through_the_host(self):
        # Rows are composed, not listed: every ordered choice of 2-4 fields from
        # the materials, with or without a trailing warning, key hint or help row.
        # A new material is covered in every position by adding it here.
        import itertools
        materials = (self.T, self.OTHER, self.T[:20] + '…', self.OTHER[:20] + '…',
                     'Context 10% used', 'master', 'Fix login flow')
        endings = ('', '  ⚠ 1 warning', ' · f2 to view', '  ⚠ 1 warning · f2 to view')
        prompt = ['', '› Ask Codex to do anything', '']
        screens = []
        for size in (2, 3, 4):
            for fields in itertools.product(materials, repeat=size):
                for ending in endings:
                    row = '  ' + ' · '.join(fields) + ending
                    screens.append(prompt + [row])
                    screens.append(prompt + [row, '  ← for agents · ? for shortcuts'])
        frames = self.host_frames(screens)
        mismatched, accepted = [], 0
        for lines, frame in zip(screens, frames):
            direct = pane_ownership._codex_current_footer(lines)
            via_host = (('invalid', '') if frame.get('invalid')
                        else pane_ownership._codex_current_footer(frame['lines']))
            if self.current(via_host) != self.current(direct):
                mismatched.append((lines[-1], direct, via_host))
            accepted += bool(frame['lines'])
            for line in frame['lines']:
                self.assertFalse({'master', 'Fix', 'login', 'warning', 'f2'} & set(line.split()), line)
        self.assertEqual(len(screens), 2 * 4 * (7 ** 2 + 7 ** 3 + 7 ** 4))
        self.assertGreater(accepted, len(screens) // 4)
        self.assertEqual(mismatched, [])


class WrappedFooterTests(unittest.TestCase):
    """A status line wider than its window: both readers judge the one line its rows were wrapped from."""
    T = '0a1b2c3d-1111-7222-8333-444455556666'
    OTHER = '0a1b2c3d-1111-7222-8333-777788889999'
    TAIL = 'sample-branch-with-a-long-name-0101 · Context 3% used · sample-model high · weekly 40% left'
    WIDTHS = range(36, 221)

    def judge(self, screens):
        """Each screen's one answer, the same from the direct reader and through the host's frame."""
        screens = [list(lines) for lines in screens]
        answers = []
        for lines, frame in zip(screens, FooterReaderParityTests.host_frames(self, screens)):
            direct = pane_ownership._codex_current_footer(lines)
            through = ('invalid', '') if frame.get('invalid') else pane_ownership._codex_current_footer(frame['lines'])
            self.assertEqual(through, direct, lines)
            self.assertIsNone(re.search('sample|제목|not sent|warning|transcript|weekly', ' '.join(frame['lines'])), lines)
            answers.append(direct)
        self.assertEqual(len(answers), len(screens))
        return answers

    def test_every_width_reads_the_thread_the_footer_shows(self):
        lines = {'unnamed': f'{self.T} · {self.T} · {self.TAIL}', 'named': f'{self.T} · 꾸며 낸 제목 하나 - 둘 · {self.TAIL}',
                 'alone': self.T}
        cases = [(name, width, state, ruled) for name in lines for width in self.WIDTHS for ruled in (False, True)
                 for state in ({}, {'notice': True}, {'draft': 'not sent'}, {'draft': 'not sent', 'notice': True},
                               {'draft': 'not sent', 'busy': True}, {'draft': 'not sent', 'busy': True, 'notice': True})]
        screens = [codex_screen(lines[name], width, ruled=ruled, **state) for name, width, state, ruled in cases]
        folded = 0
        for case, screen, answer in zip(cases, screens, self.judge(screens)):
            name, _width, state, _ruled = case
            # Under a draft the one-row rule stays: Context, or the thread's id again, has to show.
            shown = 'draft' not in state or name == 'unnamed' or 'Context 3% used' in ' '.join(map(str.strip, screen))
            self.assertEqual(answer, ('current', self.T) if shown else ('none', ''), (case, screen))
            folded += len(screen) > 6
        self.assertGreater(folded, len(cases) // 3)

    def test_the_former_order_reads_its_trailing_id_over_several_rows(self):
        line = f'sample title · {self.TAIL} · {self.T}'
        cut = 0
        for width, answer in zip(self.WIDTHS, self.judge(codex_screen(line, width) for width in self.WIDTHS)):
            whole = '…' not in ''.join(wrapped(line, width - 2, 3))
            cut += not whole
            with self.subTest(width=width):
                self.assertEqual(answer, ('current', self.T) if whole else ('none', ''))
        self.assertGreater(cut, 0)

    def test_another_id_or_a_cut_one_names_no_thread(self):
        both = f'{self.T} · {self.TAIL} · {self.OTHER}'
        middle = f'sample title · {self.T} · {self.TAIL}'
        cut = f'{self.T[:20]}… · {self.TAIL}'
        headless = f'{self.T[9:]} · {self.TAIL}'
        for line in (both, middle, cut, headless):
            for state in ({}, {'draft': 'not sent'}, {'draft': 'not sent', 'notice': True},
                          {'draft': 'not sent', 'busy': True}):
                widths = [w for w in self.WIDTHS if '…' not in wrapped(line, w - 2, 3)[-1][-1:]]
                with self.subTest(line=line, state=state):
                    self.assertGreater(len(widths), 80)
                    self.assertEqual(set(self.judge(codex_screen(line, w, **state) for w in widths)), {('none', '')})

    def test_a_row_that_is_no_part_of_the_line_is_not_joined(self):
        status = [f'  {self.T} · {self.T} ·', '  sample-branch · Context 3% used']
        conflict = [f'  {self.T} · sample-branch ·', '  Context 3% used ·', f'  {self.OTHER}']
        prompt = ['› Ask Codex to do anything', '']
        for name, lines in {
                'a hint this reader does not know': [*prompt, *status, '  another hint'],
                'that hint under a line that ends in another id': [*prompt, *conflict, '  another hint'],
                'that hint under a cut line': [*prompt, *status, '  sample-model…', '  another hint'],
                'four rows above the help': [*prompt, *status, '  sample-model ·', '  weekly 40% left', HELP],
                'right under the composer row': [prompt[0], *status, HELP],
                'rows apart': [*prompt, status[0], '', status[1], HELP]}.items():
            with self.subTest(name):
                self.assertEqual(self.judge([lines]), [('none', '')])

    def test_an_id_written_in_a_draft_or_the_transcript_is_no_identity(self):
        line = f'{self.T} · {self.T} · {self.TAIL}'
        written = [f'  {self.OTHER} · {self.OTHER} · sample', '  Context 3% used']
        for ruled in (False, True):
            for width in (44, 80, 200):
                for more in (written, ['', *written], ['', *written, '', 'last']):
                    for status in (line, ''):
                        for notice in (False, True):
                            screen = codex_screen(status, width, draft='look at', more=more, notice=notice, ruled=ruled)
                            with self.subTest(screen=screen):
                                if status or ruled or notice:
                                    self.assertEqual(self.judge([screen]), [('none', '')])
        # On the composer's own row, or in the transcript, it changes nothing about what the footer shows.
        for screen in (codex_screen(line, 56, draft=self.OTHER), [*written, *codex_screen(line, 56)]):
            self.assertEqual(self.judge([screen]), [('current', self.T)])
        self.assertEqual(self.judge([[*written, HELP]]), [('none', '')])

    def test_a_location_menu_refuses_wherever_its_cursor_stands(self):
        first, second = 'Use current Git worktree', 'Create new Git worktree'
        for asked in ('new', 'forked'):
            for detail in ([], ['this repository in another', 'directory']):
                for at in (1, 2):
                    option = lambda n, text: f"{'›' if n == at else ' '} {n}. {text}"  # noqa: E731
                    under = [' ' * 31 + row for row in detail]
                    screen = [f'  Where should the {asked} conversation run?', '', option(1, first), *under,
                              option(2, second), *under, '', '  enter select · esc back']
                    with self.subTest(screen=screen):
                        self.assertEqual(self.judge([screen]), [('invalid', '')])

    def test_a_window_without_a_status_line_names_no_thread_and_refuses_nothing(self):
        screens = [codex_screen('', 80, ruled=ruled, **state) for ruled in (False, True)
                   for state in ({}, {'notice': True}, {'draft': 'not sent'}, {'draft': 'not sent', 'notice': True})]
        self.assertEqual(set(self.judge(screens)), {('none', '')})


if __name__ == '__main__':
    unittest.main()
