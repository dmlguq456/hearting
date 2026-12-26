#!/usr/bin/env python3
"""`peer-steward team`: a steward says once which session it supervises works on a goal with it.

The record is the ``goals`` lines of that target's entry in the steward's marker. Synthetic homes,
registry rows, ledgers and watch arms only (the `peer_steward_unwatch` fixtures); no Herdr call, no
observer process, no message to a session.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import importlib.util
import io
import json
import unittest
from pathlib import Path
from unittest import mock

spec = importlib.util.spec_from_file_location('unwatch_team_fixture', Path(__file__).with_name('peer_steward_unwatch.test.py'))
u = importlib.util.module_from_spec(spec)
spec.loader.exec_module(u)
f, pm = u.f, u.f.peer_message
T1, T2, T3 = ('2026-12-26T0%d:00:00Z' % n for n in (1, 2, 3))


class _Team:
    """The real command line, as one steward, at a fixed time when one is given."""

    def goal(self, name='GOAL-one.md'):
        path = self.base / 'goals' / name
        path.parent.mkdir(exist_ok=True)
        path.write_text('# goal\n')
        return str(path)

    def run_as(self, sid, *argv, at=None):
        args, out = self.ps.build_parser().parse_args([str(arg) for arg in argv]), io.StringIO()
        clock = mock.patch.object(self.ps, '_utc_now', return_value=at) if at else contextlib.nullcontext()
        with mock.patch.object(self.ps, '_current_session_identity', return_value=(sid, 'claude')), clock, \
                contextlib.redirect_stdout(out):
            rc = args.func(args)
        return rc, out.getvalue().strip().splitlines()

    def record(self, sid):
        return json.loads(pm.steward_marker_path('claude', sid).read_text())['targets']

    def lines(self, steward, target):
        return [(Path(line['goal']).name, line['joined_at'], line['ended_at'])
                for line in self.record(steward)[target].get('goals', ())]


class TeamTest(_Team, u.UnwatchTest):
    def team(self, *argv, at=None):
        return self.run_as('owner', 'team', *argv, at=at)

    def test_adding_writes_one_line_and_changes_nothing_else(self):
        goal, before = self.goal(), self.record('owner')
        self.assertEqual(self.team('add', 'codex:child-a', '--goal', goal, at=T1), (
            0, [f'team=added harness=codex session_id=child-a goal={goal}']))
        after = self.record('owner')
        self.assertEqual(after['child-a'].pop('goals'), [{'goal': goal, 'joined_at': T1, 'ended_at': None}])
        self.assertEqual(after, before)
        self.assertFalse(self.paths('child-a').receipt.exists())  # its watch goes on
        self.assertEqual(self.settle_calls(), [])
        self.assertRegex(self.ps._utc_now(), r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')  # the form of the record's `ts`

    def test_saying_it_twice_is_one_line_and_another_goal_is_another(self):
        one, two = self.goal(), self.goal('GOAL-two.md')
        self.team('add', 'codex:child-a', '--goal', one, at=T1)
        self.assertEqual(self.team('add', 'codex:child-a', '--goal', one, at=T2), (
            0, [f'team=already harness=codex session_id=child-a goal={one}']))
        self.assertEqual(self.lines('owner', 'child-a'), [('GOAL-one.md', T1, None)])
        self.team('add', 'codex:child-a', '--goal', two, at=T2)
        self.assertEqual(self.lines('owner', 'child-a'), [('GOAL-one.md', T1, None), ('GOAL-two.md', T2, None)])

    def test_a_session_not_supervised_and_a_missing_goal_are_refused_with_the_next_step(self):
        before = self.marker_path.read_bytes()
        rc, out = self.team('add', 'codex:stranger', '--goal', self.goal())
        self.assertEqual((rc, out[0]), (1, 'team=refused harness=codex session_id=stranger reason=not-supervised'))
        self.assertIn('hearting run peer-steward watch codex:stranger', out[1])
        note = self.base / 'goals' / 'NOTE-one.md'
        note.write_text('not a goal document\n')
        for path in (self.base / 'goals' / 'GOAL-none.md', note):
            rc, out = self.team('add', 'codex:child-a', '--goal', path)
            self.assertEqual((rc, out[0]), (1, f'team=refused reason=goal-not-found goal={path}'))
        self.assertEqual(self.marker_path.read_bytes(), before)

    def test_ending_one_goal_or_all_keeps_supervising(self):
        one, two = self.goal(), self.goal('GOAL-two.md')
        for goal in (one, two):
            self.team('add', 'codex:child-a', '--goal', goal, at=T1)
        self.assertEqual(self.team('end', 'codex:child-a', '--goal', one, at=T2), (
            0, [f'team=ended harness=codex session_id=child-a goal={one}']))
        self.assertEqual(self.lines('owner', 'child-a'), [('GOAL-one.md', T1, T2), ('GOAL-two.md', T1, None)])
        self.assertEqual(self.team('end', 'codex:child-a', at=T3), (
            0, [f'team=ended harness=codex session_id=child-a goal={two}']))
        self.assertEqual(self.lines('owner', 'child-a'), [('GOAL-one.md', T1, T2), ('GOAL-two.md', T1, T3)])
        self.assertEqual(self.team('end', 'codex:child-a'), (
            0, ['team=none harness=codex session_id=child-a reason=not-in-team']))
        self.assertEqual(self.team('end', 'codex:child-b')[0], 0)
        self.assertNotIn('goals', self.record('owner')['child-b'])
        self.assertFalse(self.paths('child-a').receipt.exists())
        self.assertEqual(len(pm.steward_evidence_targets(self.marker())), 2)

    def test_joining_again_after_an_end_is_a_new_line(self):
        goal = self.goal()
        self.team('add', 'codex:child-a', '--goal', goal, at=T1)
        self.team('end', 'codex:child-a', at=T2)
        self.team('add', 'codex:child-a', '--goal', goal, at=T3)
        self.assertEqual(self.lines('owner', 'child-a'), [('GOAL-one.md', T1, T2), ('GOAL-one.md', T3, None)])
        self.team('end', 'codex:child-a', at=T3)
        self.team('add', 'codex:child-a', '--goal', goal, at=T3)  # within the same second: that joining goes on
        self.assertEqual(self.lines('owner', 'child-a'), [('GOAL-one.md', T1, T2), ('GOAL-one.md', T3, None)])

    def test_leaving_supervision_ends_its_open_lines_and_supervises_no_more(self):
        goal = self.goal()
        self.team('add', 'codex:child-a', '--goal', goal, at=T1)
        self.assertEqual(self.run_as('owner', 'unwatch', 'codex:child-a', at=T2), (0, [
            'steward-target=released harness=codex session_id=child-a watches=1 marker=removed']))
        self.assertEqual(self.lines('owner', 'child-a'), [('GOAL-one.md', T1, T2)])
        self.assertEqual([entry['session_id'] for entry in pm.steward_evidence_targets(self.marker())], ['child-b'])
        import dispatch_seat_handover as handover
        self.assertEqual([[target['session_id'] for target in role['targets']]
                          for role in handover.resolved_steward_relations('claude', 'owner')], [['child-b']])
        self.assertEqual(self.run_as('owner', 'unwatch', 'codex:child-a')[1], [
            'steward-target=none harness=codex session_id=child-a watches=0 marker=absent reason=not-supervised'])
        self.assertEqual(self.team('end', 'codex:child-a'), (
            0, ['team=none harness=codex session_id=child-a reason=not-supervised']))
        self.assertEqual(self.team('add', 'codex:child-a', '--goal', goal)[0], 1)
        self.assertEqual(self.lines('owner', 'child-a'), [('GOAL-one.md', T1, T2)])
        # The last target too leaves the role on, by the steward's own entry as before; none in no team leaves an entry.
        self.run_as('owner', 'unwatch', 'codex:child-b')
        self.assertEqual(self.targets(), {'-', 'child-a'})
        self.assertTrue(pm._has_explicit_self_entry(self.marker()))
        # Supervised again it is a new choice: the past line stays past until the steward says it again.
        self.check.calls.clear()
        self.mark('child-a')
        self.assertEqual(self.lines('owner', 'child-a'), [('GOAL-one.md', T1, T2)])
        self.assertEqual((self.record('owner')['child-a']['source'], self.record('owner')['child-a']['ts']), ('watch', f.TS))
        self.assertEqual([call[0] for call in self.check.calls if call[0] == 'chose_again'], ['chose_again'])

    def test_watching_again_keeps_the_open_line(self):
        self.team('add', 'codex:child-a', '--goal', self.goal(), at=T1)
        self.mark('child-a', pane='%a')
        self.recover(u.WATCH_IDS['child-a'])
        self.assertEqual(self.lines('owner', 'child-a'), [('GOAL-one.md', T1, None)])

    def test_a_launch_entry_whose_window_holds_the_session_joins_under_its_id(self):
        self.mark(None, source='start', name='job-y', pane='w1:p4')
        with self.windows({('w1:p4', 'default'): 'child-y'}):
            self.assertEqual(self.team('add', 'codex:child-y', '--goal', self.goal(), at=T1)[0], 0)
        self.assertEqual(self.targets(), {'child-a', 'child-b', 'child-y'})
        entry = self.record('owner')['child-y']
        self.assertEqual((entry['session_id'], entry['name'], entry['pane'], entry['source']),
                         ('child-y', 'job-y', 'w1:p4', 'start'))
        self.assertEqual(self.lines('owner', 'child-y'), [('GOAL-one.md', T1, None)])

    def test_a_launch_entry_learning_the_id_of_a_past_member_is_supervised_with_its_past_line(self):
        self.team('add', 'codex:child-a', '--goal', self.goal(), at=T1)
        self.run_as('owner', 'unwatch', 'codex:child-a', at=T2)
        to = {'harness': 'codex', 'session_id': None, 'name': 'job-a', 'pane': 'w1:p4', 'start_process': [u.TARGET_PID, '7']}
        self.assertTrue(pm.grant_steward('claude', 'owner', to, 'start', f.TS, source='start', steward_seat=None)['written'])
        self.assertTrue(pm.complete_started_target('claude', 'owner', target_harness='codex', anchor=[u.TARGET_PID, '7'],
                                                   target_session_id='child-a'))
        self.assertEqual((self.targets(), self.record('owner')['child-a']['source']), ({'child-a', 'child-b'}, 'start'))
        self.assertEqual(self.lines('owner', 'child-a'), [('GOAL-one.md', T1, T2)])

    def test_a_seat_successor_takes_the_line_with_the_target(self):
        self.team('add', 'codex:child-a', '--goal', self.goal(), at=T1)
        self.session('next', self.primary)
        self.assertTrue(pm.hand_over_steward('claude', 'owner', 'claude', 'next'))
        self.assertEqual(self.lines('next', 'child-a'), [('GOAL-one.md', T1, None)])
        self.assertEqual(self.lines('next', 'child-b'), [])

    def past(self, sid='child-a', goal='GOAL-one.md'):
        """``sid`` was in the goal's team from T1 to T2, when its steward let it go."""
        self.assertEqual(self.team('add', 'codex:' + sid, '--goal', self.goal(goal), at=T1)[0], 0)
        self.assertEqual(self.run_as('owner', 'unwatch', 'codex:' + sid, at=T2)[0], 0)

    def test_a_steward_without_a_seat_hands_its_past_members_on_before_its_record_goes(self):
        self.past()
        shown = self.team('show')
        self.session('next', self.primary)
        self.assertTrue(pm.hand_over_steward('claude', 'owner', 'claude', 'next'))
        self.assertFalse(self.marker_path.exists())
        self.assertEqual(self.lines('next', 'child-a'), [('GOAL-one.md', T1, T2)])
        self.assertEqual(self.run_as('next', 'team', 'show'), shown)
        self.session('last', self.primary)
        self.assertTrue(pm.hand_over_steward('claude', 'next', 'claude', 'last'))  # and on again
        self.assertEqual(self.run_as('last', 'team', 'show'), shown)

    def test_a_successor_with_a_record_of_its_own_keeps_both(self):
        self.past()
        self.past('child-b')
        self.session('next', self.primary)
        to = {'harness': 'codex', 'session_id': 'child-a', 'name': 'mine', 'pane': '%n'}
        self.assertTrue(pm.grant_steward('claude', 'next', to, 'watch', f.TS, source='watch', steward_seat=None)['written'])
        self.assertEqual(self.run_as('next', 'team', 'add', 'codex:child-a', '--goal', self.goal(), at=T3)[0], 0)
        self.assertTrue(pm.hand_over_steward('claude', 'owner', 'claude', 'next'))
        entry = self.record('next')['child-a']  # it supervises child-a itself: that entry stands, with the past line too
        self.assertEqual((entry['source'], entry['name'], entry['pane']), ('watch', 'mine', '%n'))
        self.assertEqual(sorted(self.lines('next', 'child-a')), [('GOAL-one.md', T1, T2), ('GOAL-one.md', T3, None)])
        self.assertEqual(self.lines('next', 'child-b'), [('GOAL-one.md', T1, T2)])

    def test_a_member_that_takes_the_role_over_is_a_past_member_of_it(self):
        self.team('add', 'codex:child-a', '--goal', self.goal(), at=T1)
        self.assertTrue(pm.hand_over_steward('claude', 'owner', 'codex', 'child-a'))
        targets = json.loads(pm.steward_marker_path('codex', 'child-a').read_text())['targets']
        self.assertEqual(targets['child-a']['source'], 'ended')
        self.assertEqual([(line['joined_at'], bool(line['ended_at'])) for line in targets['child-a']['goals']], [(T1, True)])
        self.assertEqual([entry['session_id'] for entry in pm.steward_evidence_targets({'targets': targets})], ['child-b'])

    def test_a_past_member_is_no_target_of_the_check_the_count_or_the_limit(self):
        for sid in ('child-a', 'child-b', 'next'):
            self.session(sid, self.primary, harness='claude' if sid == 'next' else 'codex')
        self.past()
        self.assertTrue(pm.hand_over_steward('claude', 'owner', 'claude', 'next'))
        self.assertEqual(self.lines('next', 'child-a'), [('GOAL-one.md', T1, T2)])
        spec = importlib.util.spec_from_file_location('steward_check', Path(__file__).with_name('steward_check.py'))
        check = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(check)
        fleet = f.fleet_steward
        for of, targets in (
                ('the role', [entry for role in pm.open_roles_of('claude', 'next') for entry in role['targets']]),
                ('Fleet', fleet.role_targets('claude', 'next', sessions=list(self.rows), include_native=True)),
                ('the periodic check', check._observe_role('claude', 'next')['targets'])):
            self.assertEqual([target['session_id'] for target in targets], ['child-b'], of)
        steward = ('next', 'claude')
        self.assertEqual([self.ps._names_target(steward, 'codex', sid) for sid in ('child-a', 'child-b')], [False, True])

    def test_the_limit_ends_a_pushed_out_line_and_no_past_one_takes_a_place(self):
        self.past()
        self.team('add', 'codex:child-b', '--goal', self.goal(), at=T1)
        path = self.marker_path
        marker = json.loads(path.read_text())
        marker['targets']['child-b']['ts'] = '2020-01-01T00:00:00Z'
        path.write_text(json.dumps(marker))
        with mock.patch.object(pm, '_STEWARD_TARGETS_MAX', 3):
            marker = self.marker()  # more past members than the limit: all of them stay
            for n in range(5):
                marker['targets'][f'past-{n}'] = dict(marker['targets']['child-a'], session_id=f'past-{n}')
            path.write_text(json.dumps(marker))
            for sid in ('n1', 'n2'):
                self.mark(sid)
            supervised = {entry['session_id'] for entry in pm.steward_evidence_targets(self.marker())}
            self.assertEqual(supervised, {'child-b', 'n1', 'n2'})  # child-a's past line is beside the three
            self.mark('n3')
        self.assertEqual({entry['session_id'] for entry in pm.steward_evidence_targets(self.marker())}, {'n1', 'n2', 'n3'})
        self.assertEqual([self.lines('owner', sid)[0][2] for sid in ('child-a', 'child-b')], [T2, f.TS])
        self.assertEqual([self.lines('owner', f'past-{n}') for n in range(5)], [[('GOAL-one.md', T1, T2)]] * 5)

    def test_a_record_without_goals_or_with_unreadable_ones_is_no_team(self):
        self.assertEqual(self.team('show'), (0, ['team=none']))
        marker = self.marker()
        for value in (None, 'x', {}, [None, 3, {'goal': None}]):
            marker['targets']['child-a']['goals'] = value
            self.marker_path.write_text(json.dumps(marker))
            self.assertEqual(self.team('show'), (0, ['team=none']))
        self.assertEqual(self.run_as('owner', 'unwatch', 'codex:child-a')[0], 0)
        self.assertEqual(self.targets(), {'child-b'})
        self.assertEqual(self.run_as('nobody', 'team', 'show'), (0, ['team=none']))

    def test_show_lists_each_goal_with_its_open_and_ended_members(self):
        goal = self.goal()
        self.team('add', 'codex:child-a', '--goal', goal, at=T1)
        self.team('add', 'codex:child-b', '--goal', goal, at=T2)
        self.run_as('owner', 'unwatch', 'codex:child-a', at=T3)
        self.assertEqual(self.team('show'), (0, [
            f'goal={goal}',
            f'  codex:child-a name=child-a joined_at={T1} ended_at={T3}',
            f'  codex:child-b name=child-b joined_at={T2} ended_at=-']))


class StewardClearTeamTest(_Team, u.OldIdAfterClearTest):
    """The steward's own /clear: its successor holds the team with the role, and moves both into its own marker."""

    def test_the_successor_shows_ends_and_keeps_the_teams_it_inherited(self):
        goal = self.goal()
        for sid in ('x', 'y'):
            self.assertEqual(self.run_as('a1', 'team', 'add', 'codex:' + sid, '--goal', goal, at=T1)[0], 0)
        self.hand_over()
        show = [f'goal={goal}', f'  codex:x name=x joined_at={T1} ended_at=-', f'  codex:y name=y joined_at={T1} ended_at=-']
        self.assertEqual(self.run_as('a2', 'team', 'show'), (0, show))
        self.assertEqual(self.run_as('a1', 'team', 'show'), (0, ['team=none reason=handed-over holder=claude:a2']))
        self.assertEqual(self.run_as('a1', 'team', 'end', 'codex:x'), (
            1, ['team=refused harness=codex session_id=x reason=handed-over holder=claude:a2']))
        self.assertEqual(self.run_as('a2', 'team', 'end', 'codex:x', at=T2)[0], 0)
        self.assertEqual((self.lines('a2', 'x'), self.lines('a2', 'y')),
                         ([('GOAL-one.md', T1, T2)], [('GOAL-one.md', T1, None)]))
        self.assertEqual(self.open_roles(), [('a2', ('x', 'y'))])  # one role: the inherited copy is let go
        self.assertEqual(self.receipts(), [])  # both watches go on
        self.run_as('a2', 'unwatch', 'codex:y', at=T3)
        self.assertEqual(self.lines('a2', 'y'), [('GOAL-one.md', T1, T3)])

    def test_past_members_go_on_through_the_stewards_clear_and_into_its_own_record(self):
        goal = self.goal()
        self.run_as('a1', 'team', 'add', 'codex:x', '--goal', goal, at=T1)
        self.run_as('a1', 'unwatch', 'codex:x', at=T2)
        self.hand_over(watches=1)
        past = f'  codex:x name=x joined_at={T1} ended_at={T2}'
        self.assertEqual(self.run_as('a2', 'team', 'show'), (0, [f'goal={goal}', past]))
        self.assertEqual(self.open_roles(), [('a2', ('y',))])
        self.assertEqual(self.run_as('a2', 'team', 'add', 'codex:y', '--goal', goal, at=T3)[0], 0)
        self.assertEqual((self.lines('a2', 'x'), self.lines('a2', 'y')),
                         ([('GOAL-one.md', T1, T2)], [('GOAL-one.md', T3, None)]))
        self.assertEqual(pm.release_closed_session('claude', 'a1', reason='cleared')['marker'], 'removed')
        self.assertEqual(self.run_as('a2', 'team', 'show'), (
            0, [f'goal={goal}', past, f'  codex:y name=y joined_at={T3} ended_at=-']))
        self.snapshot('a2', 'a3')  # and a second /clear
        self.commit(new='a3')
        self.assertIn(past, self.run_as('a3', 'team', 'show')[1])

    def test_a_steward_with_a_seat_hands_its_past_members_on_as_it_closes(self):
        for sid, at in (('x', T1), ('y', T1)):
            self.run_as('a1', 'team', 'add', 'codex:' + sid, '--goal', self.goal(), at=at)
        self.run_as('a1', 'unwatch', 'codex:x', at=T2)
        shown = self.run_as('a1', 'team', 'show')
        with mock.patch.object(self.ps, '_spawn_watch_observer'), mock.patch.object(self.ps, '_record'):
            self.ps.hand_over_role({'harness': 'claude', 'session_id': 'a1'}, {'harness': 'claude', 'session_id': 'a2'}, self.seat)
        self.assertFalse(self.marker_path.exists())
        self.assertEqual((self.lines('a2', 'x'), self.lines('a2', 'y')),
                         ([('GOAL-one.md', T1, T2)], [('GOAL-one.md', T1, None)]))
        self.assertEqual(self.run_as('a2', 'team', 'show'), shown)
        self.assertEqual((self.open_roles(), self.winners()), ([('a2', ('y',))], {'y': 'a2'}))

    def test_an_entry_the_successor_wrote_itself_takes_the_inherited_line(self):
        self.run_as('a1', 'team', 'add', 'codex:x', '--goal', self.goal(), at=T1)
        self.hand_over()
        self.watch('x', self.seat, steward='a2')  # its own entry of x, in no team by itself
        self.assertEqual(self.lines('a2', 'x'), [])
        self.assertIn(f'  codex:x name=x joined_at={T1} ended_at=-', self.run_as('a2', 'team', 'show')[1])
        self.run_as('a2', 'unwatch', 'codex:y')
        self.assertEqual(self.lines('a2', 'x'), [('GOAL-one.md', T1, None)])


class _TargetClearTeam(_Team, u._TargetClear):
    def test_a_target_going_on_in_a_new_session_keeps_its_line_under_the_new_id(self):
        self.run_as('a1', 'team', 'add', f'{self.h}:x', '--goal', self.goal(), at=T1)
        self.clear('x', 'x2')
        self.replaced(self.first)  # the watch follows the target into x2
        self.assertEqual((self.targets_of('a1'), self.lines('a1', 'x2')), ({'x2'}, [('GOAL-one.md', T1, None)]))
        self.run_as('a1', 'unwatch', f'{self.h}:x2', at=T2)
        self.assertEqual(self.lines('a1', 'x2'), [('GOAL-one.md', T1, T2)])

    def test_a_target_added_by_its_new_id_before_any_follow_is_recorded_under_it(self):
        self.clear('x', 'x2')
        self.assertEqual(self.run_as('a1', 'team', 'add', f'{self.h}:x2', '--goal', self.goal(), at=T1)[0], 0)
        self.assertEqual((self.targets_of('a1'), self.lines('a1', 'x2')), ({'x2'}, [('GOAL-one.md', T1, None)]))
        self.assertEqual(self.run_as('a1', 'team', 'add', f'{self.h}:x', '--goal', self.goal())[0], 1)  # its old ID
        self.assertEqual(self.targets_of('a1'), {'x2'})


class ClaudeTargetClearTeamTest(_TargetClearTeam, f.GrantFixture):
    harness = 'claude'


class CodexTargetClearTeamTest(_TargetClearTeam, f.GrantFixture):
    harness = 'codex'


class OpencodeTargetClearTeamTest(_TargetClearTeam, f.GrantFixture):
    harness = 'opencode'


def load_tests(loader, tests, pattern):
    """This file's own tests: the inherited ones run in `peer_steward_unwatch.test.py`."""
    suite = unittest.TestSuite()
    for case in (TeamTest, StewardClearTeamTest, ClaudeTargetClearTeamTest, CodexTargetClearTeamTest,
                 OpencodeTargetClearTeamTest):
        own = {name for base in case.__mro__ if base.__module__ == __name__ for name in vars(base) if name.startswith('test_')}
        suite.addTests(case(name) for name in sorted(own))
    return suite


if __name__ == '__main__':
    unittest.main()
