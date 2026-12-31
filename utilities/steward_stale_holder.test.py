#!/usr/bin/env python3
"""Stale supervisor regression; entirely synthetic homes and registry rows."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import importlib.util
import json
from pathlib import Path
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('cap_fixture', HERE / 'peer_steward_cap.test.py')
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)


class StaleHolderTest(fixture.GrantFixture):
    def test_live_holders_limit_new_roles_and_unknown_ones_do_not_in_all_harnesses(self):
        # 12-09: only a holder seen open takes a place.
        for harness, state in (("claude", "live"), ("codex", "unknown"), ("opencode", "live")):
            with self.subTest(harness=harness), mock.patch.object(fixture.fleet_steward, 'session_liveness', return_value=state):
                # A distinct repo for each harness case.
                repository = str(self.primary) + '/' + harness
                with mock.patch.object(fixture.fleet_steward, 'repository_for_session', side_effect=lambda h, sid, **kw: str(self.primary) + '/' + h):
                    for n in range(3):
                        sid = f'{harness}-{n}'
                        self.session(sid, self.primary, harness=harness)
                        result = fixture.peer_message.grant_steward(harness, sid, fixture.EXPLICIT_TO,
                            'explicit', fixture.TS, source='explicit', steward_seat=None)
                        limited = n == 2 and state == 'live'
                        self.assertEqual(result['status'], 'limited' if limited else 'granted')
                        self.assertEqual(result['written'], not limited)
                    if state == 'live':
                        detail = fixture.peer_message.format_steward_limited(result)
                        self.assertIn('liveness=live', detail)
                        self.assertIn('steward off', detail)

    def test_proven_seat_is_saved_and_a_predecessor_not_seen_open_takes_no_place(self):
        for sid in ('old', 'new'):
            self.session(sid, self.primary)
            self.grant(sid, steward_seat={'kind': 'pane', 'key': 'shared-seat', 'pane': '%1', 'harness': 'claude'})
        path = fixture.peer_message.steward_marker_path('claude', 'new')
        self.assertEqual(json.loads(path.read_text()).get('seat_key'), 'shared-seat')
        # Give the successor a strictly later marker generation timestamp.
        data = json.loads(path.read_text()); data['updated'] = '2026-11-13T00:00:00Z'; path.write_text(json.dumps(data))
        with mock.patch.object(fixture.fleet_steward, 'session_liveness', side_effect=lambda h,s,**kw: 'live' if s=='new' else 'unknown'):
            result = fixture.fleet_steward.repo_supervision(cwd=str(self.primary), agents=[])
        self.assertEqual(result['counted'], 1, result)
        old = next(h for h in result['holders'] if h['session_id']=='old')
        self.assertEqual(old['liveness'], 'unknown')
        self.assertEqual(old['count_reason'], 'not-seen-open')

    def test_live_predecessor_is_never_discarded_by_a_newer_marker(self):
        for sid in ('old', 'new'):
            self.session(sid, self.primary)
            self.grant(sid, steward_seat={'kind':'pane','key':'same-seat'})
        with mock.patch.object(fixture.fleet_steward, 'session_liveness', return_value='live'):
            result=fixture.fleet_steward.repo_supervision(cwd=str(self.primary), agents=[])
        self.assertEqual(result['counted'], 2)

    def test_opencode_holder_last_written_before_this_boot_is_not_counted(self):
        from fleet.collectors import opencode
        old, shown, recent = 'ses_oldboot0000000000000', 'ses_shown000000000000000', 'ses_recent00000000000000'
        activity = {old: (1_000, None), shown: (1_000, None), recent: (3_000, None)}
        # A TUI with no session yet leaves the host-wide observation incomplete.
        seen = {'complete': False, 'visible': frozenset({shown}), 'earliest_start_ms': 2_500, 'boot_ms': 2_000}
        with mock.patch.object(opencode, 'session_activity', side_effect=activity.get), \
                mock.patch.object(opencode, 'session_visibility', side_effect=lambda: dict(seen)):
            for sid in activity:
                self.session(sid, self.primary, harness='opencode')
                result = fixture.peer_message.grant_steward('opencode', sid, fixture.EXPLICIT_TO,
                    'explicit', fixture.TS, source='explicit', steward_seat=None)
                self.assertEqual(result['status'], 'granted', result)
            for boot_ms, old_state in ((2_000, ('ended', False)), (None, ('unknown', False))):
                seen['boot_ms'] = boot_ms
                result = fixture.fleet_steward.repo_supervision(cwd=str(self.primary), agents=[])
                self.assertEqual({h['session_id']: (h['liveness'], h['counted']) for h in result['holders']},
                                 {old: old_state, shown: ('live', True), recent: ('unknown', False)})
                self.assertEqual(result['counted'], 1)

if __name__ == '__main__':
    unittest.main()
