#!/usr/bin/env python3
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
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / 'tools' / 'i18n'))
import delivery_index as X  # noqa: E402
import ui_text  # noqa: E402

DAY = 86400


class DeliveryIndexTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='dix-')
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.now = time.time()
        self.t = ui_text.translator('ko')
        scratch = mock.patch.object(X, 'SCRATCH_ROOTS', (str(self.base / 'scratch') + '/',))
        scratch.start()
        self.addCleanup(scratch.stop)
        reports = self.base / 'PROJECT_A' / '.claude_reports' / 'campaigns'
        # A campaign folder made by hand and the registered campaign with the same key.
        self.hand = reports / '2024-03-04_example-video'
        registered = reports / '2024-03-06_2024-03-04-example-video'
        cycle = registered / '2024-03-07_research-demo'
        (cycle / 'artifacts' / 'research' / 'R7-21' / 'research').mkdir(parents=True)
        (cycle / '.cycle.json').write_text(json.dumps({'cycle_id': 'cyc_1'}))
        (registered / 'meta.json').write_text(json.dumps({'campaign': {'short_id': 'DEMO-47', 'title': '예시 자료 검토'},
                                                          'cycles': {'cyc_1': {'short_id': 'DEMO-47.2', 'title': '시안 조사'}}},
                                                         ensure_ascii=False), encoding='utf-8')
        self.research = cycle / 'artifacts' / 'research' / 'R7-21' / 'research'
        self.page(self.research, '미리보기 구성 조사')
        self.first_page = self.page(self.hand / 'R7-22' / 'show', '합성 시작 화면 &amp; 시안')
        self.missing_page = self.page(self.hand / 'R7-23' / 'show', '누락된 예시 페이지')
        self.model = self.page(self.base / 'PROJECT_B' / '.agent_reports' / 'campaigns' / '2026-11-21_project-b'
                               / 'phase03-split' / 'preview', 'Phase 0·3 | 직접 출력')
        self.tmp_page = self.page(self.base / 'scratch' / 'delivery-check', '전달 확인')
        self.gone = str(self.base / 'PROJECT_A' / '.claude_reports' / 'campaigns' / '2024-03-04_example-video' / 'R7-24' / 'show')

    def page(self, folder, title):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / 'index.html').write_text(f'<!doctype html><html lang="ko"><title>\n {title} </title>', encoding='utf-8')
        return str(folder)

    def record(self, rid, name, source, age, **extra):
        return {'id': rid, 'name': name, 'source': source, 'entry': 'index.html', 'page': None,
                'updated': self.now - age, 'created': self.now - age, 'files': 3, 'bytes': 2048,
                'laptop': {'state': 'arrived'}, **extra}

    def registry(self):
        return {
            't1': self.record('aaaaaaa1', 'example-video-research-r7-21', str(self.research), 3600),
            't2': self.record('aaaaaaa2', 'example-video-start-r7-22', self.first_page, 2 * 3600),
            't3': self.record('aaaaaaa3', 'example-video-frame-r7-23', self.missing_page, 3 * 3600,
                              laptop={'state': 'missing', 'reason': 'unreachable'}),
            't4': self.record('aaaaaaa4', 'sr-phase03-split', self.model, 600),
            't5': self.record('aaaaaaa5', 'delivery-check', self.tmp_page, 60,
                              laptop={'state': 'missing', 'reason': 'unreachable'},
                              caller={'folder': str(self.base / 'PROJECT_A'), 'project': str(self.base / 'PROJECT_A')}),
            't6': self.record('aaaaaaa6', 'example-video-old-r7-24', self.gone, 9 * DAY),
        }

    def laptop(self):
        return [{'dir': 'example-video-research-r7-21', 'mtime': int(self.now - 3600), 'marker': 'aaaaaaa1', 'files': 0, 'bytes': 0},
                {'dir': 'example-video-start-r7-22', 'mtime': int(self.now - 7200), 'marker': 'aaaaaaa2', 'files': 0, 'bytes': 0},
                {'dir': 'sr-phase03-split', 'mtime': int(self.now - 600), 'marker': 'aaaaaaa4', 'files': 0, 'bytes': 0},
                {'dir': 'example-video-old-r7-24', 'mtime': int(self.now - 9 * DAY), 'marker': 'aaaaaaa6', 'files': 0, 'bytes': 0},
                {'dir': 'sample_docs', 'mtime': int(self.now - 5000), 'marker': None, 'files': 24, 'bytes': 43 << 20},
                {'dir': 'shared notes', 'mtime': int(self.now - 4 * DAY), 'marker': None, 'files': 3, 'bytes': 51 << 20}]

    def build(self, bundles=None, folders=None):
        return X.build(self.registry() if bundles is None else bundles, self.laptop() if folders is None else folders,
                       base='/Users/me/agent_delivery', now=self.now, t=self.t, lang='ko')

    @staticmethod
    def rows(page, section):
        return re.findall(r'data-id="([0-9a-f]{8})"', section)

    @staticmethod
    def row(page, rid):
        start = page.rfind('<div class="row', 0, page.index(f'data-id="{rid}"'))
        ends = [i for i in (page.find('<div class="row', start + 1), page.find('</section>', start),
                            page.find('</details>', start)) if i > 0]
        return page[start:min(ends)]

    def section(self, page, marker):
        start = page.index(marker)
        end = min(i for i in (page.find('</section>', start), page.find('</details>', start)) if i > 0)
        return page[start:end]

    def test_projects_are_grouped_newest_first_and_rows_carry_title_work_and_link(self):
        page = self.build()
        groups = re.findall(r'<section class="sec" data-group data-proj="([^"]*)">', page)
        self.assertEqual(groups, ['PROJECT_A', 'PROJECT_B', X.OTHER])          # the group with the newest delivery first
        sd = self.section(page, 'data-proj="PROJECT_A"><h3>')
        self.assertEqual(self.rows(page, sd), ['aaaaaaa5', 'aaaaaaa1', 'aaaaaaa2', 'aaaaaaa3'])
        self.assertIn('>합성 시작 화면 &amp; 시안</div>', sd)        # the page's <title>, escaped once
        self.assertIn('href="example-video-research-r7-21/index.html">열기</a>', sd)
        self.assertIn('>DEMO-47 · R7-21</button>', sd)
        head = page[:page.index('<section')]
        self.assertIn('하팅 전달 6 · 다른 폴더 2', head)
        self.assertIn('data-f="PROJECT_A">PROJECT_A<span class="c">5</span>', head)    # four recent + one folded
        self.assertNotIn('http://', page)
        self.assertNotIn('https://', page)
        self.assertNotRegex(page, r'<(?:link|img|script)[^>]*\s(?:src|href)=')  # nothing loaded from outside
        self.assertIn(f'<meta name="generator" content="{X.MARK}">', page)

    def test_campaign_key_joins_a_hand_folder_to_the_registered_campaign(self):
        hand = X.about(self.first_page, 'index.html')
        self.assertEqual((hand['project'], hand['campaign_short'], hand['campaign_title'], hand['item']),
                         ('PROJECT_A', 'DEMO-47', '예시 자료 검토', 'R7-22'))
        self.assertEqual(hand['title'], '합성 시작 화면 & 시안')
        cycle = X.about(str(self.research), 'index.html')
        self.assertEqual((cycle['cycle_short'], cycle['cycle_title'], cycle['item']), ('DEMO-47.2', '시안 조사', 'R7-21'))
        model = X.about(self.model, 'index.html')
        self.assertEqual((model['project'], model['campaign_short'], model['item']), ('PROJECT_B', None, 'phase03-split'))
        outside = X.about(str(self.base / 'nowhere'), 'index.html')
        self.assertEqual((outside['title'], outside['campaign_key']), (None, None))   # unknown fields stay empty
        page = self.build()
        self.assertIn('>project-b · phase03-split</button>', page)           # no meta.json: the key names the work
        self.assertEqual(page.count('data-work="2024-03-04-example-video|R7-22"'), 2)   # row and its chip

    def test_a_recorded_about_is_used_as_it_is(self):
        bundles = {'t': self.record('bbbbbbb1', 'x', self.first_page, 60,
                                    about={'title': '기록된 제목', 'project': 'P', 'campaign_key': 'k', 'item': 'I'})}
        page = self.build(bundles, [{'dir': 'x', 'mtime': 0, 'marker': 'bbbbbbb1', 'files': 0, 'bytes': 0}])
        self.assertIn('기록된 제목', page)
        self.assertIn('>k · I</button>', page)

    def test_the_chip_pieces_are_the_two_pieces_the_chip_is_made_of(self):
        cases = [
            ({'campaign_key': '2024-03-04-example-video', 'campaign_short': 'DEMO-47', 'item': 'R7-22'},
             ('DEMO-47', 'R7-22'), ('2024-03-04-example-video|R7-22', 'DEMO-47 · R7-22')),
            ({'campaign_key': '2026-11-21-project-b', 'campaign_short': None, 'item': 'phase03-split'},
             ('project-b', 'phase03-split'), ('2026-11-21-project-b|phase03-split', 'project-b · phase03-split')),
            ({'campaign_key': '2024-03-04-example-video', 'campaign_short': 'DEMO-47', 'item': None},
             ('DEMO-47', ''), ('2024-03-04-example-video|', 'DEMO-47')),
            ({'campaign_key': None, 'campaign_short': None, 'item': None}, ('', ''), ('', '')),
        ]
        for row, pieces, work in cases:
            with self.subTest(row):
                self.assertEqual(X.chip_pieces(row), pieces)
                self.assertEqual(X._work(row), work)

    def test_older_than_seven_days_folds(self):
        page = self.build()
        past = self.section(page, '<details class="past"')
        self.assertEqual(self.rows(page, past), ['aaaaaaa6'])
        self.assertIn('지난 전달(7일 넘음) 1', past)
        self.assertNotIn('aaaaaaa6', page[:page.index('<details')])

    def test_a_page_from_a_temporary_folder_is_listed_under_the_project_it_was_called_from(self):
        page = self.build()
        row = self.row(page, 'aaaaaaa5')
        self.assertIn('data-proj="PROJECT_A"', row)
        self.assertIn('전달 확인', row)
        self.assertNotIn('숨김', page)
        # Not known where it was called from: listed all the same, with no project, never `tmp` or a folder's name.
        bundles = self.registry()
        del bundles['t5']['caller']
        self.assertIn('data-proj=""', self.row(self.build(bundles), 'aaaaaaa5'))

    def test_the_project_of_the_folder_a_command_is_called_from(self):
        repo = self.base / 'repo'
        (repo / '.git' / 'worktrees' / 'task').mkdir(parents=True)
        (repo / 'src' / 'deep').mkdir(parents=True)
        (repo / '.git' / 'worktrees' / 'task' / 'commondir').write_text('../..\n')
        tree = self.base / 'repo-wt' / 'task'
        (tree / 'src').mkdir(parents=True)
        (tree / '.agent_reports').mkdir()               # a worktree's own copy of the reports names nothing
        (tree / '.git').write_text(f"gitdir: {repo / '.git' / 'worktrees' / 'task'}\n")
        plain = self.base / 'PROJECT_A'                     # no repository: the folder holding the artifact root
        scratch = self.base / 'scratch'
        (scratch / '.git').mkdir()                      # a stray repository in a temporary root is no project
        for folder, project in ((repo, repo), (repo / 'src' / 'deep', repo), (tree, repo), (tree / 'src', repo),
                                (plain, plain), (self.research, plain), (scratch / 'delivery-check', None)):
            with self.subTest(folder):
                place = X.working_place(str(folder))
                self.assertEqual(place, {'folder': os.path.realpath(folder), 'project': project and os.path.realpath(project)})
        with mock.patch('os.getcwd', side_effect=FileNotFoundError):
            self.assertEqual(X.working_place(), {'folder': None, 'project': None})

    def test_only_a_call_made_in_a_project_outside_temporary_folders_confirms_it(self):
        plain, clone = str(self.base / 'PROJECT_A'), self.base / 'scratch' / 'clone'
        (clone / '.git').mkdir(parents=True)
        for folder, project in ((plain, plain), (str(clone), None), (str(self.base / 'scratch'), None), (None, None)):
            with self.subTest(folder):      # `project` carried over from an earlier call never counts
                self.assertEqual(X.confirmed_project({'folder': folder, 'project': plain}), project and os.path.realpath(project))
        self.assertIsNone(X.confirmed_project(None))

    def test_a_temporary_page_takes_its_project_from_the_caller_and_notes_the_folders(self):
        caller = {'folder': str(self.base / 'PROJECT_B'), 'project': str(self.base / 'PROJECT_A')}
        read = []
        self.assertEqual(X.about(self.tmp_page, 'index.html', read, caller=caller)['project'], 'PROJECT_A')
        self.assertEqual(read, [os.path.realpath(self.base / name) for name in ('PROJECT_B', 'PROJECT_A')])
        # Every other page, one under an artifact root in a temporary folder too, is named by its path.
        self.assertEqual(X.about(self.model, 'index.html', caller=caller)['project'], 'PROJECT_B')
        below, noted = self.page(self.base / 'scratch' / 'P' / '.agent_reports' / 'x', 'Below a root'), []
        self.assertEqual(X.about(below, 'index.html', noted, caller=caller)['project'], 'P')
        self.assertEqual(noted, read)           # where it was called from is noted all the same

    def test_what_was_done_is_given_or_the_pages_description_or_the_cycles_title(self):
        def summary(source, **kw):
            return X.about(source, 'index.html', **kw)['summary']
        self.assertEqual(summary(str(self.research)), '시안 조사')
        self.assertIsNone(summary(self.model))
        (self.research / 'index.html').write_text(
            '<!doctype html><!-- <meta name="description" content="주석"> --><title>t</title>'
            "<META content='세 안을 &amp; 견줌\n  &lt;A&gt; 고름' NAME='Description'><p>본문")
        self.assertEqual(summary(str(self.research)), '세 안을 & 견줌 <A> 고름')
        self.assertEqual(summary(str(self.research), summary='건넨 말'), '건넨 말')
        (self.research / 'index.html').write_text('<title>t</title><meta name="description" content=" ">')
        self.assertEqual(summary(str(self.research)), '시안 조사')
        (self.research / 'index.html').write_text('<title>t</title><meta name="description" content="%s">' % ('가' * 5000))
        self.assertEqual(summary(str(self.research)), '가' * 4000)

    def test_a_removed_source_is_dimmed_and_a_missing_copy_is_marked(self):
        page = self.build()
        old = self.row(page, 'aaaaaaa6')
        self.assertTrue(old.startswith('<div class="row gone"'), old)
        self.assertIn('원본 없음', old)
        self.assertIn('href="example-video-old-r7-24/index.html"', old)     # the laptop copy still opens
        missing_row = self.row(page, 'aaaaaaa3')
        self.assertTrue(missing_row.startswith('<div class="row"'), missing_row)          # the source is there: not dimmed
        self.assertIn('노트북에 없음', missing_row)
        self.assertIn('노트북 연결 없음', missing_row)
        self.assertIn('<span class="open off">—</span>', missing_row)
        self.assertNotIn('href=', missing_row)

    def test_folders_from_outside_hearting_are_listed_only(self):
        page = self.build()
        others = self.section(page, f'data-proj="{X.OTHER}"><h3>')
        self.assertIn('하팅 밖에서 넣은 폴더', others)
        self.assertLess(others.index('sample_docs'), others.index('shared notes'))   # newest first
        self.assertIn('href="shared%20notes/">폴더 열기</a>', others)
        self.assertIn('24 파일 · 43.0 MB', others)
        self.assertNotIn('data-id', others)

    def test_the_listing_script_reads_names_markers_times_and_sizes(self):
        base = self.base / 'laptop'
        (base / 'ours').mkdir(parents=True)
        (base / 'ours' / '.hearting-show').write_text('cccccccc\n')
        (base / 'ours' / 'big.bin').write_bytes(b'x' * 5000)
        (base / '그 폴더').mkdir()
        (base / '그 폴더' / 'a.txt').write_text('a')
        (base / '.hidden').mkdir()
        (base / 'index.html').write_text('<!doctype html>')
        (base / 'link').symlink_to(base / '그 폴더')
        done = subprocess.run(['sh', '-c', f'base={base}' + X.LISTING], capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        folders, complete = X.parse_listing(done.stdout)
        self.assertTrue(complete)
        by_name = {f['dir']: f for f in folders}
        self.assertEqual(sorted(by_name), ['ours', '그 폴더'])
        self.assertEqual((by_name['ours']['marker'], by_name['ours']['files']), ('cccccccc', None))   # not walked
        self.assertEqual((by_name['그 폴더']['marker'], by_name['그 폴더']['files']), (None, 1))
        self.assertGreater(by_name['그 폴더']['mtime'], 0)
        self.assertIn('@@sized', done.stdout)
        # Names arrive first; counts may be cut short and then stay unknown.
        cut, complete = X.parse_listing('@@ent\t1\t-\tA\n@@ent\t2\t-\tB\n@@end\n@@size\t1\t 4\tA\n@@ent\tbad\n')
        self.assertEqual([(f['dir'], f['files'], f['bytes']) for f in cut], [('A', 1, 4096), ('B', None, None)])
        self.assertTrue(complete)
        self.assertFalse(X.parse_listing('@@ent\t1\t-\tA\n')[1])

    def test_a_markdown_files_title_is_its_block_title_or_first_heading(self):
        for number, (text, title) in enumerate((
                ('intro\n\n# The **first** `title` of [it](a.md) #\n\n# second\n', 'The first title of it'),
                ('---\ntitle: \'Block title\'\nother: 1\n---\n# heading\n', 'Block title'),
                ('---\nname: x\n---\n\n# After the block\n', 'After the block'),
                ('```sh\n# a comment\n```\n~~~~\n~~~\n# still code\n~~~~\n    # indented\n# Real\n', 'Real'),
                ('```\n# only code\n```\n', None),
                ('## only a second level\ntext\n<title>not this</title>\n', None))):
            with self.subTest(title=title, number=number):
                path = self.base / f'{number}.md'
                path.write_text(text, encoding='utf-8')
                self.assertEqual(X.page_title(path), title)
        for number, raw in enumerate(('# 한글 제목\n'.encode('cp949'), b'---\ntitle: "over two\n  lines"\n---\n')):
            with self.subTest(raw=raw):
                path = self.base / f'none-{number}.md'
                path.write_bytes(raw)
                self.assertIsNone(X.page_title(path))
        page = self.base / 'page.html'
        page.write_text('<title>Page</title><p># not read</p>', encoding='utf-8')
        self.assertEqual(X.page_title(page), 'Page')

    def test_a_broken_meta_json_empties_only_its_own_row(self):
        broken = self.base / 'P' / '.agent_reports' / 'campaigns' / '2026-12-10_broken'
        (broken / '2026-12-11_cyc').mkdir(parents=True)
        (broken / 'meta.json').write_text(json.dumps({'campaign': 'oops', 'cycles': ['x']}))
        (broken / '2026-12-11_cyc' / '.cycle.json').write_text(json.dumps({'cycle_id': ['not', 'a', 'name']}))
        page_dir = self.page(broken / '2026-12-11_cyc' / 'artifacts' / 'R1', '망가진 메타 옆 페이지')
        bundles = {**self.registry(),
                   'b1': self.record('bbbbbbb1', 'broken-meta', page_dir, 30),
                   'b2': self.record('bbbbbbb2', 'bad-about', self.first_page, 40, about='not a mapping'),
                   'b3': self.record('bbbbbbb3', 'title-raises', self.model, 50)}
        folders = self.laptop() + [{'dir': n, 'mtime': int(self.now), 'marker': m, 'files': 0, 'bytes': 0}
                                   for n, m in (('broken-meta', 'bbbbbbb1'), ('bad-about', 'bbbbbbb2'),
                                                ('title-raises', 'bbbbbbb3'))]
        real_title = X.page_title

        def title(path):
            if 'phase03-split' in str(path):
                raise RuntimeError('unreadable')
            return real_title(path)

        with mock.patch.object(X, 'page_title', side_effect=title):
            page = self.build(bundles, folders)
        broken_row = self.row(page, 'bbbbbbb1')
        self.assertIn('망가진 메타 옆 페이지', broken_row)                 # the page's own title still shows
        # meta.json fields empty, path fields kept: a cycle id that is not a name is no cycle, so the item is its folder
        self.assertIn('>broken · 2026-12-11_cyc</button>', broken_row)
        self.assertNotIn('oops', page)
        self.assertIn('합성 시작 화면', self.row(page, 'bbbbbbb2'))     # a bad recorded about is inferred again
        self.assertIn('>title-raises</div>', self.row(page, 'bbbbbbb3'))    # that row's fields empty, its name shown
        self.assertEqual(len(re.findall(r'data-id="', page)), 9)            # every other row is still listed

    def test_a_marked_folder_missing_from_the_record_is_not_called_foreign(self):
        base = self.base / 'laptop'
        (base / 'old-hand-over').mkdir(parents=True)
        (base / 'old-hand-over' / '.hearting-show').write_text('dddddddd\n')
        (base / 'old-hand-over' / 'index.html').write_text('x' * 4000)
        (base / 'sample_docs').mkdir()
        (base / 'sample_docs' / 'deck.pdf').write_text('pdf')
        done = subprocess.run(['sh', '-c', f'base={base}' + X.LISTING], capture_output=True, text=True, timeout=30)
        folders, complete = X.parse_listing(done.stdout)
        self.assertTrue(complete)
        page = self.build({}, folders)
        foreign = self.section(page, f'data-proj="{X.OTHER}"><h3>')
        self.assertIn('sample_docs', foreign)
        self.assertNotIn('old-hand-over', foreign)
        orphan = self.section(page, f'data-proj="{X.ORPHAN}"><h3>')
        self.assertIn('기록 없는 하팅 폴더', orphan)
        self.assertIn('old-hand-over', orphan)
        self.assertNotIn('0 파일 · 0 B', orphan)                           # not counted, so not shown as empty
        self.assertIn('<span class="c">2</span>', page[:page.index('<section')])  # both counted as other folders

    def test_a_hand_over_link_to_its_checked_version_is_its_folder(self):
        base = self.base / 'laptop'
        version = base / '.hearting-delivery' / 'aaaaaaa1' / 'v' / '0123456789abcdef'
        version.mkdir(parents=True)
        (version / '.hearting-show').write_text('aaaaaaa1\n')
        (version / 'index.html').write_text('<!doctype html>')
        (base / 'example-video-research-r7-21').symlink_to('.hearting-delivery/aaaaaaa1/v/0123456789abcdef')
        (base / 'dangling').symlink_to('.hearting-delivery/aaaaaaa1/v/ffffffffffffffff')    # nothing checked to open
        (base / 'elsewhere').mkdir()
        (base / 'outside-link').symlink_to(base / 'elsewhere')
        done = subprocess.run(['sh', '-c', f'base={base}' + X.LISTING], capture_output=True, text=True, timeout=30)
        folders, complete = X.parse_listing(done.stdout)
        self.assertTrue(complete)
        by_name = {f['dir']: f for f in folders}
        self.assertEqual(sorted(by_name), ['elsewhere', 'example-video-research-r7-21'])
        self.assertEqual(by_name['example-video-research-r7-21']['marker'], 'aaaaaaa1')

    def test_a_newer_copy_not_yet_checked_shows_the_last_verified_one(self):
        bundles = self.registry()
        fixed = '.hearting-delivery/aaaaaaa1/v/0123456789abcdef/index.html'
        bundles['t1'] = {**bundles['t1'], 'laptop': {'state': 'mismatch'},
                         'laptop_current': {'version_id': '0123456789abcdef', 'open': fixed}}
        bundles['t2'] = {**bundles['t2'], 'laptop_current': {'version_id': 'fedcba9876543210'}}    # arrived: ✓ as before
        page = self.build(bundles)
        kept = self.row(page, 'aaaaaaa1')
        self.assertIn('마지막 확인본', kept)
        self.assertNotIn('노트북 ✓', kept)
        self.assertIn(f'href="{fixed}"', kept)                         # the checked version, by its own path
        self.assertIn('노트북 ✓', self.row(page, 'aaaaaaa2'))
        self.assertIn('href="example-video-start-r7-22/index.html"', self.row(page, 'aaaaaaa2'))    # no fixed path recorded

    def test_english_page_and_empty_laptop(self):
        page = X.build({}, [], base='/home/me/', now=self.now, t=ui_text.translator('en'), lang='en')
        self.assertIn('<title>me — handed pages</title>', page)
        self.assertIn('0 Hearting deliveries · 0 other folders', page)
        self.assertTrue(page.endswith('</html>\n'))


if __name__ == '__main__':
    unittest.main()
