import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import shlex
from unittest.mock import patch
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'utilities'))
import start_receipt as receipt
from session_identity import SessionIdentity
sys.path.insert(0, str(ROOT / 'tools'))
import fixture_processes


class StartReceiptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(fixture_processes.reap, self.tmp.name)
        self.jobs = Path(self.tmp.name) / 'jobs.log'
        self.result = {'route_id': 'rt-test', 'state': 'running', 'parent_next': 'bounded-wait',
                       'parent_next_command': 'hearting run capability-route start --route rt-test --wait',
                       'launches': [{'receipt': 'started=1\n'}]}

    def save(self, harness='codex', sid='own'):
        with patch.object(receipt, 'identity', return_value=SessionIdentity(harness, sid, 'test', 'sole')):
            return receipt.save(self.result, self.jobs)

    def test_saved_full_receipt_survives_filtered_stdout_and_new_receipt_republishes_once(self):
        saved = self.save()
        path = Path(saved['receipt_file'])
        self.assertEqual(json.loads(path.read_text())['receipt'], saved)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        text = receipt.context('codex', 'own', self.jobs)
        self.assertIn('parent_next=bounded-wait', text)
        self.assertIn(self.result['parent_next_command'], text)
        self.assertEqual(text.splitlines()[-1], receipt.next_line(saved))
        self.assertEqual(receipt.context('codex', 'own', self.jobs), '')
        self.result['parent_next'] = 'end-turn'
        self.result['parent_next_command'] = ''
        self.save()
        self.assertIn('parent_next=end-turn', receipt.context('codex', 'own', self.jobs))

    def test_stdout_result_carries_no_receipt_text_but_keeps_the_directive_fields(self):
        result = {**self.result, 'receipt_file': '/tmp/start-receipts/x.json',
                  'resume_command': 'hearting run capability-route start --route rt-test',
                  'correction_command': 'hearting run capability-route correct --attempt-id att-1',
                  'launches': [{'attempt_id': 'att-1', 'exit_code': 0, 'diagnostic': '',
                                'receipt': 'status=start\nwrapper_start_slowest={"call": "bind", "elapsed_ms": 12}\n'
                                           'owner_start_slowest=not-json\nx=' + 'y' * 6000 + '\nregistered=1\n'}]}
        printed = receipt.stdout_result(result)
        payload = json.dumps(printed, ensure_ascii=False)
        self.assertNotIn('receipt', printed['launches'][0])
        self.assertNotIn('y' * 100, payload)
        for key in ('parent_next', 'parent_next_command', 'resume_command',
                    'correction_command', 'receipt_file', 'state'):
            self.assertEqual(printed[key], result[key], key)
        self.assertEqual(printed['launches'][0]['attempt_id'], 'att-1')
        self.assertEqual(printed['launches'][0]['exit_code'], 0)
        self.assertEqual(printed['launches'][0]['wrapper_start_slowest'], {'call': 'bind', 'elapsed_ms': 12})
        self.assertEqual(printed['launches'][0]['owner_start_slowest'], 'not-json')
        # The in-process result keeps its full receipt for its own readers.
        self.assertIn('registered=1', result['launches'][0]['receipt'])
        self.assertEqual(receipt.stdout_result({'state': 'running'}), {'state': 'running'})

    def test_foreign_stale_and_malformed_receipts_never_republish(self):
        path = Path(self.save()['receipt_file'])
        self.assertEqual(receipt.context('claude', 'own', self.jobs), '')
        self.assertEqual(receipt.context('codex', 'foreign', self.jobs), '')
        row = json.loads(path.read_text()); row['saved_at'] = 0; path.write_text(json.dumps(row))
        self.assertEqual(receipt.context('codex', 'own', self.jobs), '')
        path.write_text('broken')
        self.assertEqual(receipt.context('codex', 'own', self.jobs), '')

    def test_storage_failure_and_missing_identity_preserve_execution_result(self):
        with patch.object(receipt, '_write', side_effect=OSError('read only')):
            self.assertIs(self.save(), self.result)
        with patch.object(receipt, 'identity', return_value=SessionIdentity()):
            saved = receipt.save(self.result, self.jobs)
        self.assertEqual(saved['parent_next'], self.result['parent_next'])
        self.assertTrue(Path(saved['receipt_file']).is_file())
        self.assertEqual(receipt.context('codex', 'own', self.jobs), '')

    def test_known_runtime_commands_run_with_spaces_and_no_path_discovery(self):
        # The shared launcher exists for all adapters; Claude has no preflight.sh.
        import shutil
        runtime = Path(self.tmp.name) / 'runtime with spaces'
        runtime.mkdir()
        (runtime / 'tools/install').mkdir(parents=True)
        shutil.copy2(ROOT / 'tools/install/harness.sh', runtime / 'tools/install/harness.sh')
        (runtime / 'utilities').mkdir()
        (runtime / 'utilities/fixture.py').write_text('print("known-runtime")\n')
        for harness in ('claude', 'codex', 'opencode'):
            preflight = runtime / f'adapters/{harness}/bin/preflight.sh'
            if (ROOT / f'adapters/{harness}/bin/preflight.sh').is_file():
                preflight.parent.mkdir(parents=True)
                preflight.write_text('echo known-preflight\n')
            with self.subTest(harness=harness), patch.object(receipt, 'identity',
                    return_value=SessionIdentity(harness, 'own', 'test', 'sole')):
                commands = receipt.runtime_commands(runtime)
                env = {**os.environ, 'AGENT_HOME': str(runtime)}
                ran = subprocess.run([*shlex.split(commands['run_command']), 'fixture'],
                                     env=env, capture_output=True, text=True, check=True)
                self.assertEqual(ran.stdout, 'known-runtime\n')
                self.assertEqual(commands['agent_home'], str(runtime))
                if preflight.is_file():
                    ran = subprocess.run(shlex.split(commands['preflight_command']),
                                         capture_output=True, text=True, check=True)
                    self.assertEqual(ran.stdout, 'known-preflight\n')
                else:
                    self.assertNotIn('preflight_command', commands)
        with patch.object(receipt, 'identity', return_value=SessionIdentity()):
            self.assertNotIn('preflight_command', receipt.runtime_commands(runtime))

    def test_native_hook_json_and_opencode_text_read_same_saved_value(self):
        for harness in ('claude', 'codex', 'opencode'):
            with self.subTest(harness=harness):
                self.save(harness)
                env = {**os.environ, 'AGENT_HOME': str(ROOT), 'AGENT_DISPATCH_JOBS': str(self.jobs)}
                if harness == 'opencode':
                    cmd = [sys.executable, str(ROOT/'utilities/start_receipt.py'), '--harness', harness, '--session-id', 'own']
                    payload = ''
                else:
                    cmd = (['sh', str(ROOT/'adapters/codex/hooks/run-hook.sh'), 'start-receipt-context.py']
                           if harness == 'codex' else [sys.executable, str(ROOT/f'adapters/{harness}/hooks/start-receipt-context.py')])
                    if harness == 'codex': cmd.append('--codex')
                    payload = json.dumps({'hook_event_name': 'PostToolUse', 'session_id': 'own', 'tool_response': 'FILTERED'})
                proc = subprocess.run(cmd, env=env, input=payload, text=True, capture_output=True)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                text = proc.stdout if harness == 'opencode' else json.loads(proc.stdout)['hookSpecificOutput']['additionalContext']
                self.assertIn('parent_next=bounded-wait', text)
                self.assertEqual(subprocess.run(cmd, env=env, input=payload, text=True, capture_output=True).stdout, '')

    def test_a_subagent_call_neither_reads_nor_spends_the_receipt_of_its_window(self):
        # A subagent's tool call carries its window's session id and its own agent_id. "End this
        # turn" is said to the window: a subagent that read it stopped with its work unfinished.
        env = {**os.environ, 'AGENT_HOME': str(ROOT), 'AGENT_DISPATCH_JOBS': str(self.jobs),
               'XDG_STATE_HOME': self.tmp.name}
        for harness in ('claude', 'codex'):
            with self.subTest(harness=harness):
                self.save(harness)
                cmd = [sys.executable, str(ROOT/'hooks/start-receipt-context.py')]
                if harness == 'codex': cmd.append('--codex')
                def call(**extra):
                    payload = json.dumps({'hook_event_name': 'PostToolUse', 'session_id': 'own', **extra})
                    proc = subprocess.run(cmd, env=env, input=payload, text=True, capture_output=True)
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    return proc.stdout
                self.assertEqual(call(agent_id='agent-1', agent_type='Explore'), '')
                self.assertIn('parent_next=bounded-wait', call())

    def test_installed_hook_copy_and_opencode_callback_keep_receipt_visible(self):
        self.save('claude')
        env = {**os.environ, 'AGENT_HOME': str(ROOT), 'AGENT_DISPATCH_JOBS': str(self.jobs),
               'XDG_STATE_HOME': self.tmp.name}
        installed = Path(self.tmp.name) / 'runtime-hooks/start-receipt-context.py'
        installed.parent.mkdir(); installed.write_bytes((ROOT/'hooks/start-receipt-context.py').read_bytes())
        payload = json.dumps({'hook_event_name': 'PostToolUse', 'session_id': 'own'})
        proc = subprocess.run([sys.executable, str(installed)], input=payload, env=env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('parent_next=bounded-wait', json.loads(proc.stdout)['hookSpecificOutput']['additionalContext'])
        self.save('opencode')
        plugin = (ROOT/'adapters/opencode/plugins/hearting-guards.js').as_uri()
        script = f'''import {{ AgentHarnessGuards }} from {json.dumps(plugin)};
const hooks = await AgentHarnessGuards({{directory: {json.dumps(self.tmp.name)}, client: {{}}}});
const output = {{output: "FILTERED", args: {{}}}};
await hooks["tool.execute.after"]({{tool: "bash", sessionID: "own", args: {{}}}}, output);
console.log(JSON.stringify(output));
hooks.dispose();'''
        proc = subprocess.run(['node', '--input-type=module', '-e', script], env=env, text=True,
                              capture_output=True, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        output = json.loads(proc.stdout)
        self.assertTrue(output['output'].startswith('FILTERED\n[start-receipt]'))
        self.assertIn('parent_next=bounded-wait', output['output'])

    def route_files(self, route_id='rt-test', closed=False, outcome_text=None):
        """A route file and, once closed, its outcome beside it; the receipt names the route file."""
        routes = Path(self.tmp.name) / '.runtime' / 'routes'
        routes.mkdir(parents=True, exist_ok=True)
        route = {'route_id': route_id, 'route_hash': 'sha256:' + 'b' * 64}
        path = routes / (route_id + '.json')
        path.write_text(json.dumps(route))
        if closed or outcome_text is not None:
            (routes / (route_id + '.outcome.json')).write_text(
                outcome_text if outcome_text is not None else json.dumps(dict(route, closed_at='2026-11-26T00:00:00Z')))
        return path

    def after_compaction(self):
        import context_repeat
        context_repeat.reset('codex', 'own', compaction=True)

    def test_a_closed_routes_receipt_is_not_published_again_after_a_compaction(self):
        self.result['route_file'] = str(self.route_files(closed=True))
        self.save()
        self.after_compaction()
        self.assertEqual(receipt.context('codex', 'own', self.jobs), '')

    def test_an_open_routes_receipt_is_published_again_after_a_compaction(self):
        self.result['route_file'] = str(self.route_files())
        self.save()
        self.assertIn('state=running', receipt.context('codex', 'own', self.jobs))
        self.after_compaction()
        self.assertIn('state=running', receipt.context('codex', 'own', self.jobs))

    def test_an_unreadable_closure_leaves_the_receipt_published(self):
        saved = self.save()                                  # no route_file at all
        self.assertIn('parent_next=bounded-wait', receipt.context('codex', 'own', self.jobs))
        for route_file, outcome in (('relative/rt-test.json', None),                  # not absolute
                                    (str(Path(self.tmp.name) / 'gone.json'), None),   # route file missing
                                    (None, 'not json'),                               # outcome unreadable
                                    (None, json.dumps({'route_id': 'rt-test', 'route_hash': 'sha256:other'}))):  # other generation
            self.result['route_file'] = route_file or str(self.route_files(outcome_text=outcome))
            self.save()
            self.after_compaction()
            self.assertIn('state=running', receipt.context('codex', 'own', self.jobs), (route_file, outcome))

    def test_a_closed_routes_receipt_gives_way_to_the_sessions_newer_route(self):
        # One receipt file per session: a later start overwrites it, so the next Bash shows that route.
        self.result['route_file'] = str(self.route_files(closed=True))
        self.save()
        self.result.update(route_id='rt-next', route_file=str(self.route_files('rt-next')))
        self.save()
        self.assertIn('route_id=rt-next', receipt.context('codex', 'own', self.jobs))


class NextLineTest(unittest.TestCase):
    """One plain line restating the receipt's directive, so nobody parses the JSON to act."""

    def test_each_common_receipt_names_its_next_action_in_plain_words(self):
        wait = 'dispatch-wait.sh --attempt-id att-1 --max 600'
        cases = [
            ({'state': 'running', 'parent_next': 'end-turn', 'next_step': 'You are the parent session.'},
             'next: end this turn; the runtime brings the result back to this session'),
            ({'state': 'running', 'parent_next': 'bounded-wait', 'parent_next_command': wait},
             'next: run this bounded wait, then read its result: ' + wait),
            # A registered question ends the turn too, but only after the person has it in the reply.
            ({'state': 'needs-question', 'required_action': 'ask-registered-question', 'parent_next': 'end-turn',
              'next_step': 'Present the registered question once.'},
             'next: first show the person the registered question (human_wait.question_block) in your reply, then '
             'end this turn; the runtime brings the answer back to this session'),
            ({'state': 'needs-question', 'required_action': 'wait-for-user-answer', 'parent_next': 'end-turn',
              'next_step': 'Keep waiting for the actual answer.'},
             'next: first show the person the registered question (human_wait.question_block) in your reply unless '
             'they have already seen it, then end this turn; the runtime brings the answer back to this session'),
            ({'state': 'needs-attention', 'reason': 'owner-launch-not-admitted', 'parent_next': 'end-turn',
              'required_action': 'wait-for-auto-resume', 'auto_resume': {'resume_at': '2026-11-02T00:53:37Z'}},
             'next: end this turn; nothing to run - the runtime starts this route again at '
             '2026-11-02T00:53:37Z and leaves one notice'),
            # A failed owner: keep fixing in this same work first (the correction), then accept-or-stop (close).
            ({'state': 'needs-attention', 'required_action': 'answer-failed-owner', 'owner_report': '/r/report.md',
              'correction_command': 'py capability-route.py correct --attempt-id att-o',
              'close_command': 'env AGENT_DISPATCH_JOBS=/j py capability-route.py close --route /r/rt-x.json'},
             'next: the owner ended FAIL; the person decides (owner_report says what it needs): to keep fixing in '
             'this same work, put the fix in a file and run: py capability-route.py correct --attempt-id att-o '
             '--message-file <answer file> — the next review then only checks the open findings. To accept the '
             'result as it is or stop the work, run: env AGENT_DISPATCH_JOBS=/j py capability-route.py close '
             '--route /r/rt-x.json'),
            # No readable report: the line names what the receipt names instead (its log), or nothing.
            ({'state': 'needs-attention', 'required_action': 'answer-failed-owner', 'owner_log_file': '/l/o.jsonl',
              'correction_command': 'py correct --attempt-id att-o', 'close_command': 'py close --route rt-x'},
             'next: the owner ended FAIL; the person decides (its result is in owner_log_file /l/o.jsonl): to keep '
             'fixing in this same work, put the fix in a file and run: py correct --attempt-id att-o '
             '--message-file <answer file> — the next review then only checks the open findings. To accept the '
             'result as it is or stop the work, run: py close --route rt-x'),
            ({'state': 'needs-attention', 'required_action': 'answer-failed-owner',
              'correction_command': 'py correct --attempt-id att-o', 'close_command': 'py close --route rt-x'},
             'next: the owner ended FAIL; the person decides: to keep fixing in this same work, put the fix in a '
             'file and run: py correct --attempt-id att-o --message-file <answer file> — the next review then '
             'only checks the open findings. To accept the result as it is or stop the work, run: '
             'py close --route rt-x'),
            # A work already on its third turn names the cumulative turns and tokens; a partly
            # reported sum reads "at least", and unknown tokens name only the turn.
            ({'state': 'needs-attention', 'required_action': 'answer-failed-owner', 'owner_report': '/r/report.md',
              'correction_command': 'py correct --attempt-id att-o', 'close_command': 'py close --route rt-x',
              'work_turns': 3, 'work_tokens': 132000000},
             'next: the owner ended FAIL; the person decides (owner_report says what it needs) (turn 3 of this '
             'work, about 132,000,000 tokens so far): to keep fixing in this same work, put the fix in a file '
             'and run: py correct --attempt-id att-o --message-file <answer file> — the next review then only '
             'checks the open findings. To accept the result as it is or stop the work, run: '
             'py close --route rt-x'),
            ({'state': 'needs-attention', 'required_action': 'answer-failed-owner',
              'correction_command': 'py correct --attempt-id att-o', 'close_command': 'py close --route rt-x',
              'work_turns': 2, 'work_tokens': 5000, 'work_tokens_at_least': True},
             'next: the owner ended FAIL; the person decides (turn 2 of this work, at least 5,000 tokens so '
             'far): to keep fixing in this same work, put the fix in a file and run: py correct --attempt-id '
             'att-o --message-file <answer file> — the next review then only checks the open findings. To '
             'accept the result as it is or stop the work, run: py close --route rt-x'),
            ({'state': 'needs-attention', 'required_action': 'answer-failed-owner',
              'correction_command': 'py correct --attempt-id att-o', 'close_command': 'py close --route rt-x',
              'work_turns': 4},
             'next: the owner ended FAIL; the person decides (turn 4 of this work): to keep fixing in this same '
             'work, put the fix in a file and run: py correct --attempt-id att-o --message-file <answer file> '
             '— the next review then only checks the open findings. To accept the result as it is or stop the '
             'work, run: py close --route rt-x'),
            # One turn only: no cumulative parenthetical (the cases above carry no work_turns at all).
            ({'state': 'needs-attention', 'required_action': 'answer-failed-owner',
              'correction_command': 'py correct --attempt-id att-o', 'close_command': 'py close --route rt-x',
              'work_turns': 1, 'work_tokens': 5000},
             'next: the owner ended FAIL; the person decides: to keep fixing in this same work, put the fix in a '
             'file and run: py correct --attempt-id att-o --message-file <answer file> — the next review then '
             'only checks the open findings. To accept the result as it is or stop the work, run: '
             'py close --route rt-x'),
            # A BLOCKED owner waits for an answer: the answer first, the stop after.
            ({'state': 'needs-attention', 'required_action': 'answer-blocked-owner',
              'correction_command': 'py capability-route.py correct --attempt-id att-o',
              'close_command': 'env AGENT_DISPATCH_JOBS=/j py capability-route.py close --route /r/rt-x.json'},
             "next: answer or unblock owner_report (ask the person only what they must decide), then run: "
             'py capability-route.py correct --attempt-id att-o --message-file <answer file>; to stop the work '
             'instead, run: env AGENT_DISPATCH_JOBS=/j py capability-route.py close --route /r/rt-x.json'),
            # A receipt that carries no close_command keeps the answer alone.
            ({'state': 'needs-attention', 'required_action': 'answer-blocked-owner',
              'correction_command': 'py capability-route.py correct --attempt-id att-o'},
             "next: answer or unblock owner_report (ask the person only what they must decide), then run: "
             'py capability-route.py correct --attempt-id att-o --message-file <answer file>'),
            # (다) A refusal the same start repeats: its own next step and the close it names, no resume_command.
            ({'state': 'needs-attention', 'reason': 'replacement-workflow-not-open',
              'required_action': 'inspect-preparation', 'resume_command': 'py start --route rt-x',
              'close_command': 'py close --route rt-x',
              'next_step': "This route's workflow already ended (COMPLETE), so no replacement owner can continue "
                           "it, and running the same start again is refused the same way. Read the owner's result; "
                           "to end the route as it is, run close_command; for more work, compose a new route."},
             'next: inspect-preparation (replacement-workflow-not-open): This route\'s workflow already ended '
             '(COMPLETE), so no replacement owner can continue it, and running the same start again is refused the '
             "same way. Read the owner's result; to end the route as it is, run close_command; for more work, "
             'compose a new route. close_command=py close --route rt-x'),
            # A kept answer behind a live owner process: what is alive, then the command (or the armed resume).
            ({'state': 'needs-attention', 'reason': 'replacement-process-live', 'required_action': 'resume-later',
              'live_kind': 'pid', 'live_pids': ['4242'], 'resume_command': 'py start --route rt-x',
              'next_step': "No replacement started: the owner's pid 4242 is still alive. The answer is kept; run "
                           "resume_command once it has ended."},
             "next: resume-later (replacement-process-live): No replacement started: the owner's pid 4242 is still "
             'alive. The answer is kept; run resume_command once it has ended. resume_command=py start --route rt-x'),
            ({'state': 'waiting-capacity', 'parent_next': 'end-turn', 'live_kind': 'pid', 'live_pids': ['4242'],
              'auto_resume': {'resume_at': '2026-11-30T00:01:00Z'}},
             'next: end this turn; nothing to run - the runtime starts this route again at 2026-11-30T00:01:00Z and '
             "leaves one notice (the owner's pid 4242 is still alive)"),
            ({'state': 'completed', 'required_action': 'advance-completed'},
             'next: the route is complete; report its result'),
            ({'state': 'needs-attention', 'reason': 'frame-launch-not-admitted', 'required_action': 'inspect-preparation',
              'next_step': 'Fix it,\n  then use resume_command.', 'resume_command': 'py start --route rt-x'},
             'next: inspect-preparation (frame-launch-not-admitted): Fix it, then use resume_command. '
             'resume_command=py start --route rt-x'),
            ({'state': 'not-admitted', 'reason': 'owner-input-unsupported', 'next_step': 'Retain the correction.'},
             'next: not-admitted (owner-input-unsupported): Retain the correction.'),
            ({'applied': 'not-verified', 'next_step': 'Inspect delivery receipts.'},
             'next: Inspect delivery receipts.'),
            ({'state': 'preparing', 'resume_command': 'py start --route rt-x'},
             'next: state preparing; to continue, run: py start --route rt-x'),
            # A refused frame/unit replacement is rechecked, never started again by the runtime.
            ({'state': 'waiting-capacity', 'reason': 'replacement-launch-not-started', 'parent_next': 'end-turn',
              'auto_resume': {'cause': 'launch-not-started', 'resume_at': '2026-12-14T03:01:00Z'}},
             'next: end this turn; nothing to run - the runtime rechecks this route at 2026-12-14T03:01:00Z '
             'and leaves one notice; the refused replacement does not start again by itself - read that '
             'notice, then inspect the result or compose again'),
            ({'state': 'waiting-capacity', 'reason': 'capacity-exhausted', 'parent_next': 'end-turn',
              'auto_resume': {'cause': 'capacity', 'resume_at': '2026-12-14T03:01:00Z'}},
             'next: end this turn; nothing to run - the runtime starts this route again at '
             '2026-12-14T03:01:00Z and leaves one notice'),
        ]
        for value, expected in cases:
            with self.subTest(value=value):
                line = receipt.next_line(value)
                self.assertEqual(line, expected)
                self.assertNotIn('\n', line)
        self.assertEqual(receipt.next_line({}), '')
        self.assertEqual(receipt.next_line(None), '')

    def test_an_inline_route_is_told_to_do_the_work_and_finish_it(self):
        line = receipt.next_line({'state': 'inline', 'required_action': 'execute-inline', 'route_id': 'rt-' + 'a' * 16,
                                  'route_file': '/r/.runtime/routes/rt-' + 'a' * 16 + '.json'})
        self.assertTrue(line.startswith('next: do the work in this session, then run: '), line)
        self.assertIn('capability-route.py finish --route rt-' + 'a' * 16
                      + ' --evidence <FILE|URL> --summary-file <FILE>', line)

    def test_the_line_goes_last_to_stderr_and_stdout_keeps_only_the_json(self):
        script = ('import json, sys; sys.path.insert(0, %r); import start_receipt as r; '
                  'value = {"state": "running", "parent_next": "end-turn"}; '
                  'print(json.dumps(value)); r.print_next_line(value)') % str(ROOT / 'utilities')
        proc = subprocess.run([sys.executable, '-c', script], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout), {'state': 'running', 'parent_next': 'end-turn'})
        self.assertEqual(proc.stderr.splitlines()[-1],
                         'next: end this turn; the runtime brings the result back to this session')


def owner_row(attempt, route, parent='sid-a', status='open', depth='1'):
    meta = dict(attempt_id=attempt, dispatch_depth=depth, worker_type='owner', parent_sid=parent,
                parent_completion_delivery='claude-parent-runtime', owner_route_id=route)
    return f"2026-11-28T00:00:00Z\t{status}\t/r\t/w\ttest\t" + ",".join(f"{k}={v}" for k, v in meta.items()) + "\n"


class LaunchLineRoutesTest(unittest.TestCase):
    """A launch's last line names the open routes its session parents, only from the registry
    generation the launch itself already read and still current; otherwise the old line."""

    OLD = 'next: end this turn; the runtime brings the result back to this session'

    def setUp(self):
        import dispatch_registry_cache as cache
        self.cache = cache
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.jobs = Path(self.tmp.name) / 'jobs.log'
        self.reads = []  # (kind, bytes) of every registry read made while the line is written

    def launch(self, text, read_as=None):
        """Write the registry, then read it as `start_work` does after its launch registers."""
        self.jobs.write_text(text)
        self.cache.registry_snapshot(read_as or self.jobs)

    def line(self, result=None, jobs=None):
        result = result or {'state': 'running', 'parent_next': 'end-turn', 'launches': [{'attempt_id': 'att-own'}]}
        real_read, real_suffix = self.cache._stable_read, self.cache._read_retained_suffix

        def read(*a, **k):
            value = real_read(*a, **k)
            self.reads.append(('full', len(value[2])))
            return value

        def suffix(*a, **k):
            value = real_suffix(*a, **k)
            self.reads.append(('suffix', len(value[2])))
            return value

        stream = io.StringIO()
        with patch.object(self.cache, '_stable_read', side_effect=read), \
                patch.object(self.cache, '_read_retained_suffix', side_effect=suffix), \
                patch.object(receipt, 'identity', side_effect=AssertionError('no identity lookup')):
            receipt.print_next_line(result, stream=stream, jobs=jobs or self.jobs)
        return stream.getvalue().splitlines()[-1]

    def test_zero_one_and_eighteen_open_routes_from_the_generation_the_launch_read(self):
        self.launch(owner_row('att-own', 'rt-own', status='done') + owner_row('att-x', 'rt-x', parent='sid-b'))
        self.assertEqual(self.line(), self.OLD)
        self.launch(owner_row('att-own', 'rt-own') + owner_row('att-s', 'rt-s', depth='2'))
        self.assertEqual(self.line(), self.OLD + ' · this session now parents 1 open route')
        self.launch(owner_row('att-own', 'rt-own') + ''.join(owner_row(f'att-{i}', f'rt-{i}') for i in range(17)))
        self.assertEqual(self.line(), self.OLD + ' · this session now parents 18 open routes')
        self.assertEqual(self.reads, [])  # nothing was read again and no identity was looked up
        # The hook's republished receipt and any caller without a registry keep the old line.
        self.assertEqual(receipt.next_line({'state': 'running', 'parent_next': 'end-turn'}), self.OLD)

    def test_a_generation_the_launch_does_not_hold_leaves_the_old_line_without_a_read(self):
        self.launch(owner_row('att-own', 'rt-own'))
        with self.jobs.open('a') as file:  # another route registers after the launch read
            file.write(owner_row('att-x', 'rt-x', parent='sid-b'))
        self.assertEqual(self.line(), self.OLD)
        alias = Path(self.tmp.name) / 'alias.log'
        alias.symlink_to(self.jobs)
        self.cache.clear_cache()
        self.launch(owner_row('att-own', 'rt-own'), read_as=alias)  # read under another name
        self.assertEqual(self.line(), self.OLD)
        self.cache.clear_cache()  # a registry this process never read
        self.assertEqual(self.line(), self.OLD)
        self.assertEqual(self.reads, [])

    def test_an_incomplete_generation_or_a_failed_count_leaves_the_old_line(self):
        self.launch(owner_row('att-own', 'rt-own') + 'missing columns\n')
        self.assertEqual(self.line(), self.OLD)
        self.launch(owner_row('att-own', 'rt-own'))
        with patch('dispatch_supervision.open_route_count', side_effect=RuntimeError('broken')):
            self.assertEqual(self.line(), self.OLD)
        self.assertEqual(self.line({'state': 'running', 'parent_next': 'end-turn', 'launches': []}), self.OLD)

    def test_a_receipt_that_adds_no_count_starts_no_lookup_and_the_json_goes_first(self):
        self.launch(owner_row('att-own', 'rt-own'))
        events = []
        resumed = {'state': 'needs-attention', 'parent_next': 'end-turn', 'launches': [{'attempt_id': 'att-own'}],
                   'auto_resume': {'resume_at': '2026-11-28T01:00:00Z'}}
        with patch.object(self.cache, 'held_registry_view', side_effect=AssertionError('no lookup')):
            self.assertIn('starts this route again', self.line(resumed))
            self.assertIn('bounded wait', self.line({'state': 'running', 'parent_next': 'bounded-wait',
                                                     'parent_next_command': 'wait'}))
        stdout = SimpleNamespace(flush=lambda: events.append('flush'))
        held = self.cache.held_registry_view
        with patch.object(sys, 'stdout', stdout), \
                patch.object(self.cache, 'held_registry_view',
                             side_effect=lambda jobs: events.append('count') or held(jobs)):
            self.assertTrue(self.line().endswith('1 open route'))
        self.assertEqual(events[:2], ['flush', 'count'])

if __name__ == '__main__':
    unittest.main()
