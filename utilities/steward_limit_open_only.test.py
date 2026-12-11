#!/usr/bin/env python3
"""The per-repository steward limit counts only sessions seen open (12-09).

Each harness answers from its own end proof, stubbed: Claude's census, Codex's open
rollouts (the rollout file itself already gone), OpenCode's client selection. No real
process table, registry, marker or relation is read; homes and repositories are synthetic.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import importlib.util
import io
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('cap_fixture_open_only', HERE / 'peer_steward_cap.test.py')
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)

import claude_process_identity                          # noqa: E402
from fleet.collectors import codex, opencode            # noqa: E402

HARNESSES = ('claude', 'codex', 'opencode')


def _sid(harness, n):
    if harness == 'opencode':
        return f'ses_fixture{n:014d}'
    if harness == 'codex':
        return f'0199aaaa-bbbb-7ccc-8ddd-{n:012x}'
    return f'fixture-claude-{n}'


class OpenOnlyLimitTest(fixture.GrantFixture):
    def setUp(self):
        super().setUp()
        self.live, self.ended, self.complete = set(), set(), True
        history = Path(os.environ['CLAUDE_CONFIG_DIR'])
        history.mkdir(parents=True, exist_ok=True)

        def claude_census(*args, **kwargs):
            (history / 'history.jsonl').write_text(
                ''.join(json.dumps({'sessionId': sid}) + '\n' for sid in sorted(self.ended)),
                encoding='utf-8')
            return self.complete, set(self.live), set()

        for patcher in (
                mock.patch.object(claude_process_identity, 'claude_session_census', side_effect=claude_census),
                mock.patch.object(codex, 'open_rollout_sessions',
                                  side_effect=lambda *a, **k: {'open': frozenset(self.live), 'complete': self.complete}),
                # The rollout file of a closed Codex session may be gone: nothing proves its end.
                mock.patch.object(codex, 'exact_rollout_for_session_id',
                                  side_effect=lambda sid, *a, **k: Path('/fixture/rollout') if sid in self.ended else None),
                mock.patch.object(opencode, 'session_visibility', side_effect=lambda *a, **k: {
                    'complete': self.complete, 'visible': frozenset(self.live), 'earliest_start_ms': 1_000, 'boot_ms': None}),
                mock.patch.object(opencode, 'session_activity',
                                  side_effect=lambda sid: (500, None) if sid in self.ended else (2_000, None))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def repository(self, harness):
        """One repository per harness case, so the cases never share holders."""
        repo = self.base / f'repo-{harness}'
        if not repo.exists():
            fixture._git('init', '-q', str(repo))
            fixture._git('-C', str(repo), '-c', 'user.name=Fixture', '-c', 'user.email=f@example.invalid',
                         'commit', '-q', '--allow-empty', '-m', 'fixture')
        return repo

    def holders(self, harness, count, *, live=0, start=0):
        """``count`` holders in the harness's repository, the first ``live`` of them seen open."""
        self.settings(limit=8)
        sids = [_sid(harness, start + n) for n in range(count)]
        for sid in sids:
            self.session(sid, self.repository(harness), harness=harness)
            result = fixture.peer_message.grant_steward(harness, sid, fixture.EXPLICIT_TO, 'explicit',
                                                        fixture.TS, source='explicit', steward_seat=None)
            self.assertEqual(result['status'], 'granted', result)
        self.live.update(sids[:live])
        self.settings(limit=3)
        return sids

    def grant(self, harness, sid):
        self.session(sid, self.repository(harness), harness=harness)
        return fixture.peer_message.grant_steward(harness, sid, fixture.EXPLICIT_TO, 'explicit',
                                                  fixture.TS, source='explicit', steward_seat=None)

    def test_five_holders_not_seen_open_leave_the_limit_free(self):
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                sids = self.holders(harness, 5, start=HARNESSES.index(harness) * 100)
                result = self.grant(harness, _sid(harness, 99 + HARNESSES.index(harness) * 100))
                self.assertEqual((result['status'], result['written'], result['counted']), ('granted', True, 0), result)
                listed = {h['session_id']: (h['liveness'], h['counted'], h['count_reason']) for h in result['holders']}
                self.assertEqual({sid: listed[sid] for sid in sids},
                                 {sid: ('unknown', False, 'not-seen-open') for sid in sids})

    def test_three_open_holders_limit_and_only_they_are_named(self):
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                base = HARNESSES.index(harness) * 100
                sids = self.holders(harness, 5, live=3, start=base)
                result = self.grant(harness, _sid(harness, base + 99))
                self.assertEqual((result['status'], result['written'], result['counted']), ('limited', False, 3), result)
                line = fixture.peer_message.format_steward_limited(result).splitlines()
                named = line[0].split(' holders=')[1].split(' limit=')[0].split(',')
                self.assertEqual(len(named), 3, line[0])
                self.assertTrue(all(any(sid[:8] in name for sid in sids[:3]) for name in named), line[0])
                self.assertTrue(line[-1].startswith('Only sessions seen open count'), line[-1])
                self.assertIn('steward off', line[-1])

    def test_two_open_and_five_unseen_holders_still_grant(self):
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                base = HARNESSES.index(harness) * 100
                self.holders(harness, 7, live=2, start=base)
                result = self.grant(harness, _sid(harness, base + 99))
                self.assertEqual((result['status'], result['counted']), ('granted', 2), result)

    def test_an_incomplete_observation_counts_nobody(self):
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                base = HARNESSES.index(harness) * 100
                # Open a moment ago; now the process table cannot be read whole, so nobody is seen open.
                sids = self.holders(harness, 5, live=5, start=base)
                self.complete = False
                self.live.difference_update(sids)
                result = self.grant(harness, _sid(harness, base + 99))
                self.assertEqual((result['status'], result['counted']), ('granted', 0), result)
                self.assertEqual({h['liveness'] for h in result['holders']}, {'unknown'})
                self.complete = True

    def test_ended_never_counts_and_an_existing_holder_extends(self):
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                base = HARNESSES.index(harness) * 100
                sids = self.holders(harness, 6, live=3, start=base)
                self.ended.update(sids[3:])
                result = self.grant(harness, sids[0])
                self.assertEqual((result['status'], result['written']), ('extended', True), result)
                census = fixture.fleet_steward.repo_supervision(cwd=str(self.repository(harness)), agents=[])
                listed = {h['session_id']: (h['liveness'], h['counted'], h['count_reason']) for h in census['holders']}
                self.assertEqual(listed, {**{sid: ('live', True, 'live') for sid in sids[:3]},
                                          **{sid: ('ended', False, 'ended') for sid in sids[3:]}})
                self.assertEqual(self.grant(harness, _sid(harness, base + 99))['status'], 'limited')

    def test_panel_limit_line_and_repository_count_agree(self):
        harness = 'codex'
        sids = self.holders(harness, 5, live=3)
        me = _sid(harness, 99)
        self.session(me, self.repository(harness), harness=harness)
        args = SimpleNamespace(state='on')
        ps = fixture.peer_steward
        with mock.patch.object(ps, '_current_session_identity', lambda: (me, harness)), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(ps.cmd_steward(args), 1)
        self.assertIn('steward=limited', out.getvalue())
        board = fixture.fleet_steward.supervision_by_repository(limit=3, agents=[])
        census = board[fixture.fleet_steward._repository_key(str(self.repository(harness)))]
        # The panel's "already {n} stewards · {holders}" takes n and the names from args.holders.
        self.assertEqual(len(args.holders), census['counted'])
        self.assertEqual(sorted(h['session_id'] for h in args.holders), sorted(sids[:3]))
        self.assertEqual(sorted(h['session_id'] for h in census['holders'] if h['counted']), sorted(sids[:3]))


if __name__ == '__main__':
    unittest.main()
