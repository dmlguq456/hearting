#!/usr/bin/env python3
"""The same synthetic records in opposite arrival orders produce the same text."""
import os
import sys
if __name__ == '__main__' and not os.environ.get('HEARTING_TEST_ISOLATED'):
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), '../../run-tests.py'), '--direct-run', sys.executable, *sys.orig_argv[1:]])

import sqlite3
import time
from pathlib import Path
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_mem_reach import ReachCase


class DeviceOrderTest(ReachCase):
    def setUp(self):
        super().setUp()
        for n in range(8):
            self.put(f'common preference number {n}', scope='global',
                     tags=['preference-said:2026-12-20T12:34:56.000Z'])
            self.put(f'field preference number {n}', scope='global', topics=['field:code', 'field:lab'])
            self.put(f'querymarker preference number {n}')
            self.put(f'open task number {n}', tier='working', rtype='decision')
            self.put(f'widget capsule number {n}', rtype='lesson')
        self.ok('index', '--rebuild')
        self.second = self.iso.root / 'second-store'
        self.second.mkdir()
        with self.db() as src, sqlite3.connect(self.second / 'memory.db') as dst:
            src.backup(dst)
            dst.execute('UPDATE records SET rowid = -rowid')
            cols = [r[1] for r in dst.execute('PRAGMA table_info(records_capsule_fts)')]
            rows = dst.execute('SELECT * FROM records_capsule_fts ORDER BY rowid DESC').fetchall()
            dst.execute('DELETE FROM records_capsule_fts')
            dst.executemany(f"INSERT INTO records_capsule_fts VALUES ({','.join('?' * len(cols))})", rows)
            dst.commit()
        print(f'synthetic stores: {self.iso.mem_store} {self.second}', flush=True)

    def same(self, *command):
        a = time.monotonic()
        first = self.ok(*command).stdout
        t1 = time.monotonic() - a
        a = time.monotonic()
        second = self.ok(*command, extra={'MEM_STORE': str(self.second)}).stdout
        t2 = time.monotonic() - a
        print(f'{command[0]} seconds: {t1:.4f} {t2:.4f}', flush=True)
        self.assertTrue(first, command)
        self.assertEqual(first.encode(), second.encode())
        return first

    def test_inject(self):
        self.same('inject')

    def test_worker_code(self):
        self.same('bootstrap-context', '--topic', 'field:code')

    def test_worker_lab(self):
        self.same('bootstrap-context', '--topic', 'field:lab')

    def test_worker_query(self):
        self.assertIn('querymarker', self.same('bootstrap-context', '--topic', 'field:code', '--query', 'querymarker'))

    def test_candidates(self):
        self.assertIn('widget capsule', self.same('candidates', 'widget capsule'))

if __name__ == '__main__':
    unittest.main()
