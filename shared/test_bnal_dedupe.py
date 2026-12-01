"""BNAL の重複 B@@ の整理（shared/bnal_dedupe.py）: 判定・削除候補への移動・保管期間後の削除。"""
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import tempfile
import unittest

from shared import bnal_dedupe as dd, file_moves


class DedupeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name) / 'T' / 'BNAL@seq'
        self.folder.mkdir(parents=True)
        self.logs = Path(self.tmp.name) / 'logs'

    def tearDown(self):
        self.tmp.cleanup()

    def b(self, stamp, number, size=100, results=False):
        path = self.folder / f'B@@{stamp}_S_10k_Sample#{number:03d}.tdms'
        path.write_bytes(b'x' * size)
        Path(str(path) + '_index').write_bytes(b'i')
        if results:
            (self.folder / f'B@@{stamp}@S_10k_Sample#{number:03d}').mkdir()
        return path

    def test_keeps_newest_and_moves_the_rest_with_index_and_results(self):
        old = self.b('2026_0803_2027', 1, results=True)
        new = self.b('2026_0807_1708', 1)
        single = self.b('2026_0803_2032', 2)
        found = dd.plan_folder(self.folder)
        self.assertEqual((found['files'], found['numbers'], found['keep']), (3, 2, 2))
        self.assertEqual([c[0] for c in found['candidates']], [old])
        journal = dd.execute(found['plan'], self.logs)
        self.assertTrue(new.exists() and single.exists() and not old.exists())
        moved = list((self.folder / dd.HISTORY).rglob('*'))
        names = {p.name for p in moved}
        self.assertIn(old.name, names)
        self.assertIn(old.name + '_index', names)
        self.assertIn('B@@2026_0803_2027@S_10k_Sample#001', names)
        self.assertEqual(json.loads(Path(journal).read_text(encoding='utf-8'))['status'], '完了')
        # restorable with the shared undo
        file_moves.execute_moves(file_moves.undo_plan(journal), self.logs)
        self.assertTrue(old.exists())

    def test_empty_newest_is_not_kept_and_small_newest_needs_review(self):
        kept = self.b('2026_0803_2027', 1)
        empty = self.b('2026_0807_1708', 1, size=0)
        self.b('2026_0803_2027', 2, size=1000)
        self.b('2026_0807_1708', 2, size=10)
        found = dd.plan_folder(self.folder)
        self.assertEqual([c[0] for c in found['candidates']], [empty])
        self.assertEqual([n for n, _ in found['review']], [2])
        self.assertTrue(kept.exists())

    def test_no_duplicates_no_plan(self):
        self.b('2026_0803_2027', 1)
        self.assertIsNone(dd.plan_folder(self.folder)['plan'])

    def test_purge_only_after_retention(self):
        self.b('2026_0803_2027', 1)
        self.b('2026_0807_1708', 1)
        made = datetime(2026, 11, 1, 10, 0, 0)
        dd.execute(dd.plan_folder(self.folder, now=made)['plan'], self.logs)
        batches = dd.history_batches(self.folder, now=made + timedelta(days=10))
        self.assertEqual(len(batches), 1)
        self.assertEqual((batches[0]['kind'], batches[0]['files'], batches[0]['due']), ('dup_b', 1, False))
        with self.assertRaises(ValueError):
            dd.purge(batches[0]['path'], self.logs, now=made + timedelta(days=10))
        self.assertTrue(dd.history_batches(self.folder, now=made + timedelta(days=31))[0]['due'])
        self.assertEqual(dd.purge(batches[0]['path'], self.logs, now=made + timedelta(days=31))[0], 1)
        self.assertFalse((self.folder / dd.HISTORY).exists())
        self.assertIn('purge', (self.logs / 'purged.jsonl').read_text(encoding='utf-8'))

    def test_purge_refuses_other_folders(self):
        other = Path(self.tmp.name) / 'T' / 'ANAL' / dd.HISTORY / '20200101_000000_old_anal_1'
        other.mkdir(parents=True)
        with self.assertRaises(ValueError):
            dd.purge(other, self.logs)
        self.assertTrue(other.exists())


if __name__ == '__main__':
    unittest.main()
