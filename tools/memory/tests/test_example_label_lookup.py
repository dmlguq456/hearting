#!/usr/bin/env python3
"""Isolated synthetic examples: routing labels and Korean inflections."""
import json
import os
import shutil
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

if __name__ == '__main__' and not os.environ.get('HEARTING_TEST_ISOLATED'):
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), '../../run-tests.py'), '--direct-run', sys.executable, *sys.orig_argv[1:]])

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from test_mem_personal_examples import LegacyExamplesFixture
import worker_bootstrap as worker
import mem
import memory_work_labels

class ExampleLookupTest(LegacyExamplesFixture):
    def test_unknown_legacy_and_new(self):
        body = 'A synthetic violet notebook example with enough independent details.'
        legacy = self.seed(body, '--headline', 'Violet notebook archive', '--topic', 'field:invented', rtype='personal-example')
        found = self.ok('examples', 'violet notebook', '--topic', 'field:code').stdout
        self.assertIn(legacy, found)
        self.assertIn(body, self.ok('examples', 'violet notebook', '--topic', 'field:code', '--open', legacy).stdout)
        created = self.ok('add', 'durable', 'personal-example', body + ' Another distinct case.', '--headline', 'Violet notebook repair', '--topic', 'unit:dev/implement')
        self.assertIn('saved', created.stdout)
        self.assertIn('field', created.stdout)
        fields = json.loads(created.stdout.split('[example] ', 1)[1])['fields']
        self.assertEqual(list(memory_work_labels.FIELDS), fields)
        self.assertTrue(all(field in self.ok('add', '--help').stdout for field in fields))
        self.assertFalse((HERE.parents[2] / 'roles/units/dev/implement.md').exists())
        result = json.loads(created.stdout.split('[example] ', 1)[1])
        self.assertIn(result['id'], self.ok('examples', 'violet notebook', '--topic', 'field:code').stdout)
        self.assertIn(result['id'], self.ok('examples', result['query'], '--topic', result['topics'][0], '--open', result['id']).stdout)
        again = self.ok('add', 'durable', 'personal-example', body + ' Another distinct case.', '--headline', 'Violet notebook repair', '--topic', 'unit:dev/implement')
        self.assertEqual('existing', json.loads(again.stdout.split('[example] ', 1)[1])['status'])

    def test_mixed_labels_and_selection_rechecks(self):
        body = 'A synthetic amber telescope note with enough details for a record.'
        common = ('--headline', 'Amber telescope adjustment')
        mixed = self.seed(body, *common, '--topic', 'field:docs', '--topic', 'field:unknown',
                          '--topic', 'unit:qa/code-review', '--topic', 'unit:dev/implement', rtype='personal-example')
        good = ('examples', 'amber telescope', '--topic', 'field:docs', '--topic', 'unit:qa/code-review')
        self.assertIn(mixed, self.ok(*good).stdout)
        self.assertIn(body, self.ok(*good, '--open', mixed).stdout)
        for args in (('field:code', 'unit:qa/code-review'), ('field:docs', 'unit:dev/backend')):
            self.assertNotIn(mixed, self.ok('examples', 'amber telescope', '--topic', args[0], '--topic', args[1]).stdout)
        self.sql('UPDATE records SET topics=? WHERE id=?', (json.dumps(['field:code']), mixed))
        self.assertEqual('', self.ok(*good, '--open', mixed).stdout)

    def test_worker_gets_only_title_and_other_fences_hold(self):
        body = 'A synthetic indigo compass case with a private body for testing.'
        rid = self.seed(body, '--headline', 'Indigo compass alignment', '--topic', 'field:invented', rtype='personal-example')
        route = self.iso.root / 'route-example.json'
        route.write_text(json.dumps({'field': 'code', 'nodes': []}))
        args = SimpleNamespace(worker_type='stage', unit='qa/code-review', completion_gate=None,
                               worktree=str(self.proj), attempt_id='example', artifact_root=None,
                               route_file=str(route), owner_route_binding=None)
        prompt = worker.unit_bootstrap_prompt(args, 'indigo compass', self.iso.env(), root=HERE.parents[2])
        self.assertIn(rid, prompt)
        self.assertNotIn(body, prompt)
        self.assertEqual('', self.ok('examples', 'indigo calendar', '--topic', 'field:code').stdout)
        self.sql("UPDATE records SET injection_flag=1 WHERE id=?", (rid,))
        self.assertEqual('', self.ok('examples', 'indigo compass', '--topic', 'field:code', '--open', rid).stdout)

    def test_unreadable_catalog_keeps_unknown_restriction(self):
        with mock.patch.object(mem, '_labels_module', return_value=None):
            stated = {'field': {'field:invented'}, 'unit': {'unit:dev/implement'}}
            self.assertEqual(stated, mem._example_routing(stated, mem._example_catalogs()))

    def test_partially_broken_catalog_keeps_unit_restrictions(self):
        rid = self.seed('Synthetic cinnamon compass calibration notes for an isolated project.',
                        '--headline', 'Cinnamon compass calibration', '--topic', 'unit:qa/code-review', rtype='personal-example')
        root = self.iso.root / 'catalog'
        root.mkdir()
        shutil.copyfile(HERE.parents[2] / 'harness-manifest.json', root / 'harness-manifest.json')
        for name in ('qa/code-review', 'dev/backend'):
            path = root / 'roles/units' / (name + '.md')
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('synthetic unit')
        code = (f'import sys; sys.path[:0]={str(HERE.parents[2] / "utilities")!r}, {str(HERE.parent)!r}; '
                'from pathlib import Path; import memory_work_labels as labels; '
                'import mem; labels.ROOT=Path(sys.argv.pop(1)); sys.argv[0]="mem"; mem._cli_main()')
        unknown = self.seed('A distinct synthetic umbrella engraving with sufficient detail.', '--headline',
                            'Purple umbrella engraving', '--topic', 'unit:imagined/review', rtype='personal-example')
        metadata = self.seed('A synthetic orchid pattern for metadata label coverage.', '--headline',
                             'Orchid pattern catalog', '--topic', 'unit:readme/review', rtype='personal-example')
        def read(query, unit, *extra):
            result = self.iso.run([sys.executable, '-c', code, str(root), 'examples', query,
                                   '--topic', 'field:code', '--topic', 'unit:' + unit, *extra], cwd=self.proj)
            self.assertEqual(0, result.returncode, result.stderr)
            return result.stdout
        for mode in ('complete', 'ordinary-file', 'family-file', 'broken'):
            if mode == 'ordinary-file':
                (root / 'roles/units/.DS_Store').write_text('irrelevant')
                (root / 'roles/units/README').write_text('metadata')
            if mode == 'family-file':
                family = root / 'roles/units/qa'
                shutil.rmtree(family)
                family.write_text('unreadable family')
            if mode == 'broken':
                family = root / 'roles/units/qa'
                family.unlink()
                family.mkdir()
                path = root / 'roles/units/qa/code-review.md'
                path.symlink_to('missing.md')
            self.assertIn(rid, read('cinnamon compass', 'qa/code-review'))
            self.assertIn('Synthetic cinnamon', read('cinnamon compass', 'qa/code-review', '--open', rid))
            self.assertEqual('', read('cinnamon compass', 'dev/backend'))
            self.assertEqual('', read('cinnamon compass', 'dev/backend', '--open', rid))
            if mode != 'broken':
                self.assertIn(unknown, read('purple umbrella', 'dev/backend'))
                self.assertIn('distinct synthetic', read('purple umbrella', 'dev/backend', '--open', unknown))
                self.assertIn(metadata, read('orchid pattern', 'dev/backend'))

    def test_manifest_authority_and_unreadable_manifest(self):
        source = HERE.parents[2]
        manifest = json.loads((source / 'harness-manifest.json').read_text())
        self.assertIn('qa/code-review', manifest['units'])
        self.assertIn('dev/backend', manifest['units'])
        self.assertNotIn('dev/implement', manifest['units'])
        root = self.iso.root / 'manifest-catalog'
        root.mkdir()
        shutil.copytree(source / 'roles/units', root / 'roles/units')
        mf = root / 'harness-manifest.json'
        mf.write_text(json.dumps(manifest))
        qa = self.seed('A synthetic feather compass calibration case with sufficient details.', '--headline',
                       'Feather compass calibration', '--topic', 'unit:qa/code-review', rtype='personal-example')
        mixed = self.seed('A distinct synthetic prism mirror alignment case with sufficient details.', '--headline',
                          'Prism mirror alignment', '--topic', 'unit:dev/backend', '--topic', 'unit:readme/review', rtype='personal-example')
        unknown = self.seed('A distinct synthetic orchid pattern catalog with sufficient details.', '--headline',
                            'Orchid pattern catalog', '--topic', 'unit:readme/review', rtype='personal-example')
        field = self.seed('A distinct synthetic violet archive case with sufficient details.', '--headline',
                          'Violet archive arrangement', '--topic', 'field:code', rtype='personal-example')
        code = (f'import sys; sys.path[:0]={str(source / "utilities")!r}, {str(HERE.parent)!r}; '
                'from pathlib import Path; import memory_work_labels as labels; '
                'import mem; labels.ROOT=Path(sys.argv.pop(1)); sys.argv[0]="mem"; mem._cli_main()')
        def read(query, unit, *extra):
            p = self.iso.run([sys.executable, '-c', code, str(root), 'examples', query,
                              '--topic', 'unit:' + unit, *extra], cwd=self.proj)
            self.assertEqual(0, p.returncode, p.stderr)
            return p.stdout
        def valid_checks():
            self.assertIn(qa, read('feather compass', 'qa/code-review'))
            self.assertIn('synthetic feather', read('feather compass', 'qa/code-review', '--open', qa))
            self.assertEqual('', read('feather compass', 'dev/backend'))
            self.assertEqual('', read('feather compass', 'dev/backend', '--open', qa))
            self.assertIn(mixed, read('prism mirror', 'dev/backend'))
            self.assertNotIn(mixed, read('prism mirror', 'readme/review'))
            self.assertEqual('', read('prism mirror', 'readme/review', '--open', mixed))
            self.assertIn(unknown, read('orchid pattern', 'dev/backend'))
            self.assertIn('synthetic orchid', read('orchid pattern', 'dev/backend', '--open', unknown))
        for mode in ('complete', 'metadata', 'missing-family', 'family-file', 'broken-link'):
            with self.subTest(mode=mode):
                qa_dir = root / 'roles/units/qa'
                if mode == 'metadata':
                    (root / 'roles/units/readme').write_text('ordinary metadata')
                if mode == 'missing-family':
                    shutil.rmtree(qa_dir)
                if mode == 'family-file':
                    qa_dir.write_text('not a directory')
                if mode == 'broken-link':
                    qa_dir.unlink()
                    qa_dir.mkdir()
                    (qa_dir / 'code-review.md').symlink_to('missing.md')
                valid_checks()
        # The remaining rows can all be valid even if a referenced unit is gone.
        missing = {k: v for k, v in manifest['units'].items() if k != 'qa/code-review'}
        dangling_mode = {**manifest['modes'], 'qa/code-review': {'unit': 'qa/missing', 'status': 'portable-persona'}}
        dangling_capability = json.loads(json.dumps(manifest))
        dangling_capability['capabilities']['analyze-project']['requires']['units'].append('qa/missing')
        for contents in (None, '{broken', '{}', '{"units":{}}',
                         json.dumps({**manifest, 'units': missing}),
                         json.dumps({**manifest, 'modes': dangling_mode}),
                         json.dumps(dangling_capability),
                         json.dumps({**manifest, 'units': {'qa/code-review': {}}}),
                         json.dumps({**manifest, 'units': []}),
                         json.dumps({**manifest, 'capabilities': None}),
                         json.dumps({**manifest, 'schema_version': 999}),
                         '{"units":{},"units":{}}'):
            with self.subTest(manifest=contents):
                if contents is None:
                    mf.unlink()
                else:
                    mf.write_text(contents)
                self.assertNotIn(qa, read('feather compass', 'dev/backend'))
                self.assertEqual('', read('feather compass', 'dev/backend', '--open', qa))
                self.assertEqual('', read('prism mirror', 'readme/review'))
                self.assertEqual('', read('prism mirror', 'readme/review', '--open', mixed))
                self.assertEqual('', read('orchid pattern', 'dev/backend', '--open', unknown))
                self.assertIn(field, read('violet archive', 'dev/backend', '--topic', 'field:code'))

    def test_other_routing_identifiers_are_not_content(self):
        body = 'A synthetic private case with enough descriptive details for storage.'
        for title in ('unit:dev/backend', 'field:docs migration', '_unit:dev/backend_',
                      '_field:docs_ migration', '**field:docs** migration', 'Review --unit:dev/backend',
                      'Migration -field:docs'):
            self.assertNotEqual(0, self.mem('add', 'durable', 'personal-example', body,
                                           '--headline', title, '--topic', 'field:invented').returncode)
            rid = self.seed(body + title, '--headline', title, '--topic', 'field:invented', rtype='personal-example')
            args = ('examples', title, '--topic', 'field:code', '--topic', 'unit:qa/code-review')
            self.assertNotIn(rid, self.ok(*args).stdout)
            self.assertEqual('', self.ok(*args, '--open', rid).stdout)
            route = self.iso.root / 'unrelated-route.json'
            route.write_text(json.dumps({'field': 'code', 'nodes': []}))
            ctx = SimpleNamespace(worker_type='stage', unit='qa/code-review', completion_gate=None,
                                  worktree=str(self.proj), attempt_id='example', artifact_root=None,
                                  route_file=str(route), owner_route_binding=None)
            self.assertNotIn(rid, worker.unit_bootstrap_prompt(ctx, title, self.iso.env(), root=HERE.parents[2]))

    def test_no_route_label_and_visibility_do_not_expand(self):
        body = 'A synthetic copper lantern case with a private descriptive body.'
        title = 'Copper lantern cleaning'
        plain = self.seed(body, '--headline', title, rtype='personal-example')
        main = self.seed(body + ' Main.', '--headline', title, '--topic', 'field:unknown', '--topic', 'audience:main', rtype='personal-example')
        foreign = self.iso.root / 'different-project'
        foreign.mkdir()
        other = self.seed(body + ' Foreign.', '--headline', title, '--topic', 'unit:dev/implement', rtype='personal-example', cwd=foreign)
        expired = self.seed(body + ' Expired.', '--headline', title, '--topic', 'field:unknown', rtype='personal-example')
        self.sql("UPDATE records SET expires='2000-01-01' WHERE id=?", (expired,))
        output = self.ok('examples', 'copper lantern', '--topic', 'field:code', '--reader', 'worker').stdout
        for rid in (plain, main, other, expired):
            self.assertNotIn(rid, output)
        self.assertIn(main, self.ok('examples', 'copper lantern', '--topic', 'field:code').stdout)

    def test_korean_inflections(self):
        body = '합성 문서 사례에서 임계값을 확인하고 기록한다.'
        rid = self.seed(body, '--headline', '재고 주문 기준 조정 기록', '--topic', 'field:code', rtype='personal-example')
        queries = ['재고 주문 기준', '재고 몇 개 남으면 다시 주문', '재고가 몇 개 남았을 때 주문할지 정하는 함수를 만든다', '언제 주문할지 재고를 보고 정하기', '재주문 기준을 정한다']
        for query in queries:
            with self.subTest(query=query, mode='candidate'):
                self.assertIn(rid, self.ok('examples', query, '--topic', 'field:code').stdout)
            with self.subTest(query=query, mode='open'):
                self.assertIn(body, self.ok('examples', query, '--topic', 'field:code', '--open', rid).stdout)
        self.assertNotIn(rid, self.ok('examples', '주문 주문할지', '--topic', 'field:code').stdout)
        self.assertNotIn(rid, self.ok('examples', '재고 무관한 달력', '--topic', 'field:code').stdout)
        self.assertNotIn(rid, self.ok('examples', '재주문 주문할지', '--topic', 'field:code').stdout)
        reversed_case = self.seed('또 다른 합성 사례의 안전한 설명을 기록합니다.', '--headline', '재고를 주문할지 기준을 정하기', '--topic', 'field:code', rtype='personal-example')
        self.assertIn(reversed_case, self.ok('examples', '재고 주문 기준', '--topic', 'field:code').stdout)
        self.assertIn(rid, self.ok('examples', '재고를 주문합니다', '--topic', 'field:code').stdout)
        self.assertNotIn(rid, self.ok('examples', '주문합니다 주문할지', '--topic', 'field:code').stdout)
        unrelated = self.seed('합성 달력에서 분홍 색상과 기호를 확인한다.', '--headline', '장미 정원 달력', '--topic', 'field:code', rtype='personal-example')
        self.assertNotIn(unrelated, self.ok('examples', '장면 정원', '--topic', 'field:code').stdout)
        self.assertNotIn(unrelated, self.ok('examples', '정원 code', '--topic', 'field:code').stdout)

    def test_repeat_forms_share_one_clue_in_both_directions(self):
        for base in ('검사', '평가', '시도', '배포', '주문', '검토', '측정', '편집', '검색', '번역',
                     '분석', '발행', '신청', '배치', '시험', '정리', '업로드', '다운로드', '압축', '복사'):
            with self.subTest(base=base):
                repeat = '재' + base
                groups = mem._example_word_groups(f'{base} {repeat} {repeat}했지만 {repeat}를')
                self.assertEqual(1, len(groups))
                self.assertEqual(1, mem._example_overlap(groups, mem._example_word_groups(base)))
        for noun in ('재산세', '재난민', '재봉틀'):
            with self.subTest(noun=noun):
                self.assertEqual(0, mem._example_overlap(mem._example_word_groups(noun),
                                                        mem._example_word_groups(noun[1:])))

    def test_short_hada_forms_and_media_processing(self):
        for action in ('스캔', '교정', '인코딩'):
            for ending in ('한', '할', '해'):
                with self.subTest(action=action, ending=ending):
                    groups = mem._example_word_groups(f'{action}{ending} {action}하는')
                    self.assertEqual(1, len(groups))
                    self.assertEqual(1, mem._example_overlap(groups, mem._example_word_groups(action)))
        for noun in ('권한', '역할', '피해'):
            self.assertEqual(noun, mem._example_korean_root(noun))
        args = ('--topic', 'field:docs')
        body = 'Synthetic media processing and document scanning example.'
        for title in ('교정한 교정하는', '교정할 교정하는', '교정해 교정하는', '재인코딩하고 인코딩하는'):
            with self.subTest(title=title):
                self.assertNotEqual(0, self.mem('add', 'durable', 'personal-example', body + title,
                                               '--headline', title, *args).returncode)
                rid = self.seed(body + ' old ' + title, '--headline', title, *args, rtype='personal-example')
                self.assertNotIn(rid, self.ok('examples', title, *args).stdout)
                self.assertEqual('', self.ok('examples', title, *args, '--open', rid).stdout)
        for title, queries in (('스캔 기준', ('스캔한 기준', '스캔할 기준', '기준을 스캔해')),
                               ('영상 인코딩 일정', ('영상을 재인코딩합니다', '재인코딩 영상')),
                               ('영상 재인코딩 일정', ('영상을 인코딩해',))):
            rid = self.seed(body + title, '--headline', title, *args, rtype='personal-example')
            for query in queries:
                with self.subTest(query=query):
                    self.assertIn(rid, self.ok('examples', query, *args).stdout)
                    self.assertIn(body, self.ok('examples', query, *args, '--open', rid).stdout)

    def test_short_hada_forms_are_independent_of_the_repeat_prefix(self):
        route = self.iso.root / 'collect-route.json'
        route.write_text(json.dumps({'field': 'code', 'nodes': []}))
        args = SimpleNamespace(worker_type='stage', unit='dev/backend', completion_gate=None,
                               worktree=str(self.proj), attempt_id='synthetic', artifact_root=None,
                               route_file=str(route), route_id='example', owner_route_binding=None)
        topics = ('--topic', 'field:code', '--topic', 'unit:dev/backend')

        def check(rid, text, expected):
            lookup = ('examples', text, *topics)
            self.assertEqual(expected, rid in self.ok(*lookup).stdout)
            self.assertEqual(expected, body in self.ok(*lookup, '--open', rid).stdout)
            first = worker.unit_bootstrap_prompt(args, text, self.iso.env(), root=HERE.parents[2])
            self.assertEqual(expected, rid in first)
            self.assertNotIn(body, first)

        body = 'Synthetic collection process for the local test.'
        rid = self.seed(body, '--headline', '로그 수집', '--topic', 'field:invented-synthetic',
                        rtype='personal-example')
        for text in ('로그 수집', '로그를 수집한 절차를 검토해 주세요', '로그를 수집할 방법을 정해 주세요',
                     '로그를 수집해 주세요', '로그를 수집하는 방법을 정리해 주세요'):
            with self.subTest(query=text):
                check(rid, text, True)
        check(rid, '로그 보존 정책', False)
        for stem in ('수집', '분할정렬'):
            with self.subTest(stem=stem):
                title = f'{stem}한 {stem}하는'
                body = 'Synthetic duplicate action fixture for ' + stem
                self.assertNotEqual(0, self.mem('add', 'durable', 'personal-example', body, '--headline',
                                               title, '--topic', 'field:code').returncode)
                old = self.seed(body + ' legacy', '--headline', title, '--topic', 'field:code',
                                rtype='personal-example')
                check(old, title, False)
        for stem in ('수집', '추출', '입력', '조합', '관찰', '측정', '건축', '공연', '빌드', '접속', '접수'):
            for ending in ('한', '할', '해'):
                with self.subTest(stem=stem, ending=ending):
                    self.assertEqual(mem._example_word_groups(stem), mem._example_word_groups(stem + ending))

    def test_short_form_keeps_exact_match_when_long_form_supplies_evidence(self):
        body = 'Synthetic matrix processing example with sufficient details for storage.'
        route = self.iso.root / 'alias-route.json'
        route.write_text(json.dumps({'field': 'code', 'nodes': []}))
        args = SimpleNamespace(worker_type='stage', unit='dev/backend', completion_gate=None,
                               worktree=str(self.proj), attempt_id='synthetic', artifact_root=None,
                               route_file=str(route), route_id='example', owner_route_binding=None)
        topics = ('--topic', 'field:code', '--topic', 'unit:dev/backend')
        rid = self.seed(body, '--headline', '정규화한 행렬', '--alias', '행렬을 정규화하는 절차',
                        '--topic', 'field:invented-synthetic', rtype='personal-example')
        for query in ('정규화한 행렬', '행렬을 정규화하는 절차'):
            with self.subTest(query=query):
                self.assertIn(rid, self.ok('examples', query, *topics).stdout)
                self.assertIn(body, self.ok('examples', query, *topics, '--open', rid).stdout)
                prompt = worker.unit_bootstrap_prompt(args, query, self.iso.env(), root=HERE.parents[2])
                self.assertIn(rid, prompt)
                self.assertNotIn(body, prompt)
        other = self.seed(body + ' Another.', '--headline', '정제한 로그', '--topic',
                          'field:invented-synthetic', rtype='personal-example')
        for query in ('정제한 로그', '정제한 로그를 보고 로그를 정제하는 절차를 개선해 주세요'):
            with self.subTest(query=query):
                self.assertIn(other, self.ok('examples', query, *topics).stdout)
                self.assertIn(body, self.ok('examples', query, *topics, '--open', other).stdout)
                self.assertIn(other, worker.unit_bootstrap_prompt(args, query, self.iso.env(), root=HERE.parents[2]))
        for flag, value in (('--alias', '센서를 보정하는 절차'), ('--entity', '보정하는')):
            with self.subTest(flag=flag):
                saved = self.ok('add', 'durable', 'personal-example', body + flag,
                                '--headline', '보정한 센서', '--topic', 'field:code', flag, value).stdout
                result = json.loads(saved.split('[example] ', 1)[1])
                self.assertEqual('saved', result['status'])
                self.assertIn(body + flag, self.ok('examples', result['query'], '--topic', 'field:code',
                                                 '--open', result['id']).stdout)
        repeated = '정규화한 정규화하는'
        self.assertNotEqual(0, self.mem('add', 'durable', 'personal-example', body,
                                       '--headline', repeated, '--topic', 'field:code').returncode)
        self.assertLess(mem._example_overlap(mem._example_word_groups(repeated),
                                             mem._example_word_groups(repeated)), 2)

    def test_short_forms_inside_compounds_share_one_evidence_slot(self):
        body = 'Synthetic linear algebra notes with enough detail for isolated storage.'
        topics = ('--topic', 'field:code', '--topic', 'unit:dev/backend')
        route = self.iso.root / 'compound-stem-route.json'
        route.write_text(json.dumps({'field': 'code', 'nodes': []}))
        args = SimpleNamespace(worker_type='stage', unit='dev/backend', completion_gate=None,
                               worktree=str(self.proj), attempt_id='synthetic', artifact_root=None,
                               route_file=str(route), route_id='example', owner_route_binding=None)
        negative = '정규화한 값과 정규화할 값을 비교해 주세요'
        positive = '행렬을 정규화하는 방법을 살펴봅니다'
        for entity in ('정규화할-벡터', '정규화할 벡터'):
            with self.subTest(entity=entity):
                rid = self.seed(body + entity, '--headline', '행렬 정규화', '--alias', '정규화한 행렬',
                                '--alias', '정규화하는 절차', '--entity', entity,
                                '--topic', 'field:code', '--topic', 'unit:dev/backend', rtype='personal-example')
                self.assertNotIn(rid, self.ok('examples', negative, *topics).stdout)
                self.assertEqual('', self.ok('examples', negative, *topics, '--open', rid).stdout)
                self.assertNotIn(rid, worker.unit_bootstrap_prompt(args, negative, self.iso.env(), root=HERE.parents[2]))
                self.assertIn(rid, self.ok('examples', positive, *topics).stdout)
                self.assertIn(body, self.ok('examples', positive, *topics, '--open', rid).stdout)
                self.assertIn(rid, worker.unit_bootstrap_prompt(args, positive, self.iso.env(), root=HERE.parents[2]))
                self.assertIn(rid, self.ok('examples', '정규화한 벡터', *topics).stdout)
                self.assertIn(body, self.ok('examples', '정규화한 벡터', *topics, '--open', rid).stdout)
                new_body = body + ' new ' + entity
                result = self.mem('add', 'durable', 'personal-example', new_body,
                                  '--headline', '정규화한 정규화할', *topics,
                                  '--alias', '정규화하는', '--entity', entity)
                self.assertNotEqual(0, result.returncode, result.stdout + result.stderr)
                self.assertEqual([], self.sql('SELECT id FROM records WHERE body=?', (new_body,)))
        query_groups = mem._example_word_groups('정규화한 정규화할')
        compound_groups = mem._example_word_groups('정규화하는-과정 정규화한 정규화할-벡터')
        self.assertLess(mem._example_overlap(query_groups, compound_groups), 2)

    def test_repeated_compound_and_independent_alias_evidence(self):
        route = self.iso.root / 'compound-route.json'
        route.write_text(json.dumps({'field': 'code', 'nodes': []}))
        args = SimpleNamespace(worker_type='stage', unit='dev/backend', completion_gate=None,
                               worktree=str(self.proj), attempt_id='example-alias', artifact_root=None,
                               route_file=str(route), owner_route_binding=None)
        topics = ('--topic', 'field:code', '--topic', 'unit:dev/backend')
        body = 'Synthetic processing example with independent labels.'

        def check(rid, query, expected):
            call = ('examples', query, *topics)
            self.assertEqual(expected, rid in self.ok(*call).stdout)
            self.assertEqual(expected, body in self.ok(*call, '--open', rid).stdout)
            first = worker.unit_bootstrap_prompt(args, query, self.iso.env(), root=HERE.parents[2])
            self.assertEqual(expected, rid in first)
            self.assertNotIn(body, first)

        for sep in ('/', '-', '_', ' '):
            with self.subTest(separator=sep):
                pair = '정규화할' + sep + '정규화해'
                title = '정규화한 ' + pair
                flags = ('--headline', title, '--alias', '정규화하는', *topics)
                self.assertNotEqual(0, self.mem('add', 'durable', 'personal-example', body + title,
                                               *flags).returncode)
                old = self.seed(body + ' prior ' + pair, *flags, rtype='personal-example')
                check(old, title, False)
        record = self.seed(body + ' matrix', '--headline', '행렬 정규화', '--alias', '정규화한 행렬',
                           '--alias', '정규화하는 절차', '--entity', '정규화할/정규화해',
                           *topics, rtype='personal-example')
        with self.subTest(case='one action shared across a compound and separate word'):
            check(record, '정규화한 뒤에 같은 값을 정규화할/정규화해 비교해 주세요', False)
        flags = ('--headline', '정규화한 행렬', '--alias', '정규화-벡터', '--entity', '정규화하는-절차', *topics)
        old = self.seed(body + ' legacy vector', *flags, rtype='personal-example')
        saved = self.ok('add', 'durable', 'personal-example', body + ' new vector', *flags)
        new = json.loads(saved.stdout.removeprefix('[example] '))['id']
        for rid in (old, new):
            for query in ('행렬과 벡터의 관계를 확인해 주세요', '정규화한 벡터', '정규화한 행렬'):
                with self.subTest(query=query, legacy=rid == old):
                    check(rid, query, True)
            check(rid, '정규화한 정규화할', False)

    def test_korean_compounds_keep_one_slot_and_normalize_particles(self):
        topics = ('--topic', 'field:code', '--topic', 'unit:dev/backend')
        body = 'Synthetic equipment maintenance record with independent scheduling details.'
        route = self.iso.root / 'korean-compound-route.json'
        route.write_text(json.dumps({'field': 'code', 'nodes': []}))
        args = SimpleNamespace(worker_type='stage', unit='dev/backend', completion_gate=None,
                               worktree=str(self.proj), attempt_id='example-compound', artifact_root=None,
                               route_file=str(route), owner_route_binding=None)
        def check(rid, query, expected):
            call = ('examples', query, *topics)
            self.assertEqual(expected, rid in self.ok(*call).stdout)
            self.assertEqual(expected, body in self.ok(*call, '--open', rid).stdout)
            prompt = worker.unit_bootstrap_prompt(args, query, self.iso.env(), root=HERE.parents[2])
            self.assertEqual(expected, rid in prompt)
            self.assertNotIn(body, prompt)
        saved = self.ok('add', 'durable', 'personal-example', body + ' schedule',
                        '--headline', '장비점검 일정', *topics)
        schedule = json.loads(saved.stdout.removeprefix('[example] '))['id']
        for query in ('장비-점검의 일정을 확인합니다', '장비-점검 일정을 확인합니다'):
            with self.subTest(query=query):
                check(schedule, query, True)
        for suffix in (' new', ' legacy'):
            flags = ('--headline', '장비-점검 기록', '--alias', '장비-점검의 경과', *topics)
            if suffix == ' new':
                out = self.ok('add', 'durable', 'personal-example', body + suffix, *flags)
                rid = json.loads(out.stdout.removeprefix('[example] '))['id']
            else:
                rid = self.seed(body + suffix, *flags, rtype='personal-example')
            for query, expected in (('장비-점검을 마친 뒤 장비-점검 결과를 봅니다', False),
                                    ('장비-점검을 마친 뒤 결과를 봅니다', False),
                                    ('장비-점검 기록', True)):
                with self.subTest(suffix=suffix, query=query):
                    check(rid, query, expected)
        plain = self.seed(body + ' plain', '--headline', '장비 점검 기록', *topics, rtype='personal-example')
        for query, expected in (('장비-점검', False), ('장비-점검 장비', False),
                                ('장비-점검 점검', False), ('장비 점검', True), ('장비-점검 기록', True)):
            with self.subTest(query=query):
                check(plain, query, expected)
        old_repeat = self.seed(body + ' old repeat', '--headline', '장비-점검 장비',
                               *topics, rtype='personal-example')
        for query in ('장비-점검 장비', '장비 점검'):
            with self.subTest(legacy_repeated_title=query):
                check(old_repeat, query, False)
        for title in ('장비-점검의 장비-점검', '장비-점검 장비'):
            with self.subTest(title=title):
                new_body = body + title
                result = self.mem('add', 'durable', 'personal-example', new_body, '--headline', title, *topics)
                self.assertNotEqual(0, result.returncode, result.stdout + result.stderr)
                self.assertEqual([], self.sql('SELECT id FROM records WHERE body=?', (new_body,)))
        original = self.seed(body + ' spelling', '--headline', '도면 발행',
                             '--alias', '정규화하는-벡터', *topics, rtype='personal-example')
        for query in ('정규화하는벡터 발행', '정규화벡터 발행'):
            with self.subTest(spelling=query):
                check(original, query, True)

    def test_compound_fused_variants_share_one_slot(self):
        topics = ('--topic', 'field:code', '--topic', 'unit:dev/backend')
        body = 'Synthetic schedule note with sufficient details for isolated storage.'
        route = self.iso.root / 'fused-route.json'
        route.write_text(json.dumps({'field': 'code', 'nodes': []}))
        args = SimpleNamespace(worker_type='stage', unit='dev/backend', completion_gate=None,
                               worktree=str(self.proj), attempt_id='fused-test', artifact_root=None,
                               route_file=str(route), owner_route_binding=None)
        rid = self.seed(body, '--headline', '재검토일정 검토 기준', *topics, rtype='personal-example')
        for query, expected in (('재검토-일정(재검토일정) 확인', False),
                                ('재검토-일정 확인', False), ('재검토일정 기준', True)):
            with self.subTest(query=query):
                self.assertEqual(expected, rid in self.ok('examples', query, *topics).stdout)
                self.assertEqual(expected, body in self.ok('examples', query, *topics, '--open', rid).stdout)
                prompt = worker.unit_bootstrap_prompt(args, query, self.iso.env(), root=HERE.parents[2])
                self.assertEqual(expected, rid in prompt)
                self.assertNotIn(body, prompt)
        for title, query in (('재검토-일정 재검토일정', '재검토-일정(재검토일정)'),
                             ('정규화하는-벡터 정규화하는벡터', '정규화하는-벡터(정규화하는벡터)')):
            with self.subTest(title=title):
                new_body = body + title
                result = self.mem('add', 'durable', 'personal-example', new_body, '--headline', title, *topics)
                self.assertNotEqual(0, result.returncode, result.stdout + result.stderr)
                self.assertEqual([], self.sql('SELECT id FROM records WHERE body=?', (new_body,)))
                legacy = self.seed(body + ' legacy ' + title, '--headline', title, *topics, rtype='personal-example')
                self.assertNotIn(legacy, self.ok('examples', query, *topics).stdout)
                self.assertEqual('', self.ok('examples', query, *topics, '--open', legacy).stdout)
                self.assertNotIn(legacy, worker.unit_bootstrap_prompt(args, query, self.iso.env(), root=HERE.parents[2]))

    def test_compound_overlap_retains_other_independent_clues(self):
        topics = ('--topic', 'field:code', '--topic', 'unit:dev/backend')
        body = 'Synthetic planning note with enough isolated details.'
        route = self.iso.root / 'overlap-route.json'
        route.write_text(json.dumps({'field': 'code', 'nodes': []}))
        args = SimpleNamespace(worker_type='stage', unit='dev/backend', completion_gate=None,
                               worktree=str(self.proj), attempt_id='overlap-test', artifact_root=None,
                               route_file=str(route), owner_route_binding=None)
        for title, extra, queries in (
            ('장비-점검: 장비 교체 일정', (), ('점검 일정을 확인합니다', '장비 일정을 확인합니다')),
            ('장비 일정', (), ('장비-점검을 마친 뒤 점검 일정을 확인합니다', '장비-점검 일정을 확인합니다')),
            ('도면-검토 예산-검토', ('--alias', '검토'), ('도면-검토 예산-검토', '도면 예산')),
        ):
            for mode in ('new', 'legacy'):
                with self.subTest(title=title, mode=mode):
                    record_body = body + title + mode
                    flags = ('--headline', title, *extra, *topics)
                    if mode == 'new':
                        saved = self.ok('add', 'durable', 'personal-example', record_body, *flags).stdout
                        rid = json.loads(saved.removeprefix('[example] '))['id']
                    else:
                        rid = self.seed(record_body, *flags, rtype='personal-example')
                    for query in queries:
                        self.assertIn(rid, self.ok('examples', query, *topics).stdout)
                        self.assertIn(record_body, self.ok('examples', query, *topics, '--open', rid).stdout)
                        prompt = worker.unit_bootstrap_prompt(args, query, self.iso.env(), root=HERE.parents[2])
                        self.assertIn(rid, prompt)
                        self.assertNotIn(record_body, prompt)
                    self.sql("UPDATE records SET status='superseded' WHERE id=?", (rid,))

    def test_short_hada_forms_do_not_split_unrelated_nouns(self):
        body = 'A synthetic product note with sufficient detail for the isolated example.'
        route = self.iso.root / 'noun-route.json'
        route.write_text(json.dumps({'field': 'docs', 'nodes': []}))
        ctx = SimpleNamespace(worker_type='stage', unit='qa/code-review', completion_gate=None,
                              worktree=str(self.proj), attempt_id='noun-example', artifact_root=None,
                              route_file=str(route), owner_route_binding=None)
        for title, unrelated in (('사용기한 안내', '사용기 초안 작성을 안내'),
                                 ('시간제한 설정', '시간제 설정')):
            with self.subTest(title=title):
                saved = self.ok('add', 'durable', 'personal-example', body + title,
                                '--headline', title, '--topic', 'field:docs').stdout
                rid = json.loads(saved.split('[example] ', 1)[1])['id']
                self.assertIn(rid, self.ok('examples', title, '--topic', 'field:docs').stdout)
                self.assertIn(body, self.ok('examples', title, '--topic', 'field:docs', '--open', rid).stdout)
                self.assertNotIn(rid, self.ok('examples', unrelated, '--topic', 'field:docs').stdout)
                self.assertEqual('', self.ok('examples', unrelated, '--topic', 'field:docs', '--open', rid).stdout)
                self.assertNotIn(rid, worker.unit_bootstrap_prompt(ctx, unrelated, self.iso.env(), root=HERE.parents[2]))

    def test_korean_distinct_nouns_and_common_endings(self):
        body = '합성 사례에서 서로 다른 항목을 검토하고 기록한다.'
        tax = self.seed(body, '--headline', '재산세 산정 기준', '--topic', 'field:lab', rtype='personal-example')
        self.assertIn(tax, self.ok('examples', '재산세 기준', '--topic', 'field:lab').stdout)
        self.assertEqual('', self.ok('examples', '산세 기준', '--topic', 'field:lab', '--open', tax).stdout)
        for query in ('산세하세요 기준', '공구를 산세할지 정하는 기준'):
            self.assertNotIn(tax, self.ok('examples', query, '--topic', 'field:lab').stdout)
            self.assertEqual('', self.ok('examples', query, '--topic', 'field:lab', '--open', tax).stdout)
        acid = self.seed(body + ' 두 번째.', '--headline', '산세 처리 기준', '--topic', 'field:lab', rtype='personal-example')
        self.assertEqual('', self.ok('examples', '재산세 기준', '--topic', 'field:lab', '--open', acid).stdout)
        self.assertNotEqual(0, self.mem('add', 'durable', 'personal-example', body, '--headline',
                                        '교정했고 교정하는', '--topic', 'field:docs').returncode)
        for title in ('교정했지만 교정하는', '교정했는데 교정하는', '교정했다고? 다시 교정하는 중',
                      '검토 재검토', '재편집하고 편집하는', '재업로드하고 업로드하는'):
            self.assertNotEqual(0, self.mem('add', 'durable', 'personal-example', body, '--headline', title,
                                           '--topic', 'field:docs').returncode)
            repeat = self.seed(body + title, '--headline', title, '--topic', 'field:docs', rtype='personal-example')
            self.assertNotIn(repeat, self.ok('examples', title, '--topic', 'field:docs').stdout)
            self.assertEqual('', self.ok('examples', title, '--topic', 'field:docs', '--open', repeat).stdout)
        schedule = self.seed(body + ' 일정.', '--headline', '검토 일정', '--topic', 'field:docs', rtype='personal-example')
        with self.subTest('repeat prefix across two independent clues: candidate'):
            self.assertIn(schedule, self.ok('examples', '재검토 일정', '--topic', 'field:docs').stdout)
        with self.subTest('repeat prefix across two independent clues: open'):
            self.assertIn(body, self.ok('examples', '재검토 일정', '--topic', 'field:docs', '--open', schedule).stdout)
        scan = self.seed(body + ' 스캔.', '--headline', '스캔 기준', '--topic', 'field:docs', rtype='personal-example')
        self.assertIn(scan, self.ok('examples', '기준에 맞춰 스캔하세요', '--topic', 'field:docs').stdout)
        self.assertIn(scan, self.ok('examples', '기준에 맞춰 스캔했습니다', '--topic', 'field:docs').stdout)
        self.assertIn(scan, self.ok('examples', '기준에 맞춰 스캔했어요', '--topic', 'field:docs').stdout)
        self.assertIn(body, self.ok('examples', '기준에 맞춰 스캔했어요', '--topic', 'field:docs', '--open', scan).stdout)
        for query in ('기준에 맞춰 스캔했나요', '기준에 맞춰 스캔했다고 적었습니다'):
            self.assertIn(scan, self.ok('examples', query, '--topic', 'field:docs').stdout)
            self.assertIn(body, self.ok('examples', query, '--topic', 'field:docs', '--open', scan).stdout)
        verbal = self.seed(body + ' 반대.', '--headline', '자료를 스캔하세요 기준', '--topic', 'field:docs', rtype='personal-example')
        self.assertIn(verbal, self.ok('examples', '스캔 기준', '--topic', 'field:docs').stdout)
        edit = self.seed(body + ' 편집.', '--headline', '표지 편집 일정', '--topic', 'field:docs', rtype='personal-example')
        self.assertIn(edit, self.ok('examples', '표지를 재편집합니다', '--topic', 'field:docs').stdout)
        self.assertIn(body, self.ok('examples', '표지를 재편집합니다', '--topic', 'field:docs', '--open', edit).stdout)

    def test_repeat_actions_with_distinct_clues_in_both_directions(self):
        body = 'Synthetic workflow case with enough descriptive details for storing.'
        for base in ('업로드', '다운로드', '압축', '복사', '전송', '편집'):
            with self.subTest(action=base):
                repeated = '재' + base
                title = f'{repeated}하고 {base}하는'
                self.assertNotEqual(0, self.mem('add', 'durable', 'personal-example', body + base,
                                               '--headline', title, '--topic', 'field:docs').returncode)
                old = self.seed(body + ' old ' + base, '--headline', title,
                                '--topic', 'field:docs', rtype='personal-example')
                self.assertEqual('', self.ok('examples', title, '--topic', 'field:docs', '--open', old).stdout)
                for stored, query in ((f'문서 {base} 일정', f'문서를 {repeated}합니다'),
                                      (f'문서 {repeated} 일정', f'문서를 {base}합니다')):
                    rid = self.seed(body + stored, '--headline', stored, '--topic', 'field:docs', rtype='personal-example')
                    self.assertIn(rid, self.ok('examples', query, '--topic', 'field:docs').stdout)
                    self.assertIn(body, self.ok('examples', query, '--topic', 'field:docs', '--open', rid).stdout)
                new_body = body + ' New ' + base
                new_title = f'무대 {base} 기록'
                saved = self.ok('add', 'durable', 'personal-example', new_body, '--headline', new_title,
                                '--topic', 'field:docs').stdout
                rid = json.loads(saved.split('[example] ', 1)[1])['id']
                query = f'무대를 {repeated}합니다'
                self.assertIn(rid, self.ok('examples', query, '--topic', 'field:docs').stdout)
                self.assertIn(new_body, self.ok('examples', query, '--topic', 'field:docs', '--open', rid).stdout)

if __name__ == '__main__':
    unittest.main()
