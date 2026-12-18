"""Quick server refresh: samples whose T / ANAL / stocked folder times are unchanged keep their saved counts."""
import os
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from shared import catalog, rack_store


def touch_later(folder):
    """Move a folder's modified time forward, as adding a file there would (file system time steps are coarse)."""
    st = os.stat(folder)
    os.utime(folder, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000_000))


class QuickScanTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        base = Path(self.temp.name)
        self.db = base / 'inventory.sqlite3'
        catalog.initialize(self.db)
        self.root = base / 'analysis'
        self.source = dict(server='Rackstation', root=str(self.root), kind='analysis')
        self.t = {}
        for sample in ('A', 'B'):
            t = self.root / 'Exp' / sample / f'{sample}_10k_Sample' / 'T'
            (t / 'ANAL').mkdir(parents=True)
            for n in (1, 2):
                (t / f'{sample}_10k_Sample#{n:03d}.tdms').write_bytes(b'x')
            (t / 'ANAL' / f'A@@{sample}_10k_Sample#001.tdms').write_bytes(b'x')
            self.t[sample] = t

    def tearDown(self):
        self.temp.cleanup()

    def scan(self, quick):
        return rack_store.scan_samples(self.source, self.db, threading.Event(), lambda *a: None, quick=quick)

    def rows(self):
        with catalog.connect(self.db, readonly=True) as db:
            return {r['sample']: dict(r) for r in db.execute('SELECT * FROM rack_samples')}

    def test_unchanged_samples_are_not_listed_and_keep_their_counts(self):
        self.scan(quick=False)
        first = self.rows()
        self.assertTrue(all(r['t_signature'] for r in first.values()))
        with patch.object(rack_store, 'sample_counts', side_effect=AssertionError('listed again')):
            self.assertEqual(self.scan(quick=True), 2)
        again = self.rows()
        self.assertEqual({s: r['anal_tdms'] for s, r in again.items()}, {'A': 1, 'B': 1})
        self.assertTrue(all(again[s]['last_success'] >= first[s]['last_success'] for s in again))

    def test_a_file_added_to_anal_relists_only_that_sample(self):
        self.scan(quick=False)
        (self.t['B'] / 'ANAL' / 'A@@B_10k_Sample#002.tdms').write_bytes(b'x')
        touch_later(self.t['B'] / 'ANAL')
        listed = []
        real = rack_store.sample_counts

        def spy(target, *args, **kwargs):
            listed.append(Path(target).parent.parent.name)
            return real(target, *args, **kwargs)
        with patch.object(rack_store, 'sample_counts', side_effect=spy):
            self.scan(quick=True)
        self.assertEqual(listed, ['B'])
        self.assertEqual(self.rows()['B']['anal_tdms'], 2)

    def test_new_stocked_folder_and_unsigned_rows_are_listed(self):
        self.scan(quick=False)
        (self.t['A'] / 'stocked').mkdir()
        touch_later(self.t['A'])
        with catalog.connect(self.db) as db:  # a row saved before the signature existed
            db.execute("UPDATE rack_samples SET t_signature=NULL WHERE sample='B'")
        listed = []
        real = rack_store.sample_counts
        with patch.object(rack_store, 'sample_counts',
                          side_effect=lambda t, *a, **k: (listed.append(Path(t).parent.parent.name), real(t, *a, **k))[1]):
            self.scan(quick=True)
        self.assertEqual(sorted(listed), ['A', 'B'])
        self.assertEqual(self.rows()['A']['t_stocked_tdms'], 0)

    def test_absent_subfolders_are_not_asked_about_while_t_is_unchanged(self):
        t = self.t['A']
        before = rack_store.folder_signature(t)
        self.assertIsNone(before['stocked'])
        asked = []
        real = os.stat
        with patch.object(rack_store.os, 'stat', side_effect=lambda p, *a, **k: (asked.append(Path(p).name), real(p, *a, **k))[1]):
            self.assertEqual(rack_store.folder_signature(t, before), before)
        self.assertEqual(sorted(asked), ['ANAL', 'T'])

    def test_missing_t_is_not_a_sample(self):
        with self.assertRaises(FileNotFoundError):
            rack_store.folder_signature(self.root / 'nothing' / 'T')

    def test_scan_drops_rows_saved_under_another_spelling_of_the_share(self):
        self.scan(quick=False)
        other = str(self.root) + os.sep  # same share, other spelling (as an old single-sample refresh saved it)
        self.assertNotEqual(rack_store.root_key(self.root), os.path.normcase(other))
        with catalog.connect(self.db) as db:
            db.execute('INSERT INTO rack_samples(root,experiment,sample,t_tdms,status) VALUES(?,?,?,?,?)',
                       (os.path.normcase(other), 'Exp', 'A', 9, '完了'))
        self.scan(quick=True)
        with catalog.connect(self.db, readonly=True) as db:
            roots = {r[0] for r in db.execute('SELECT DISTINCT root FROM rack_samples')}
        self.assertEqual(roots, {rack_store.root_key(self.root)})

    def test_single_sample_refresh_uses_the_scan_spelling_and_signs(self):
        row = rack_store.refresh_sample(self.db, str(self.root), 'Exp', 'A')
        self.assertEqual(row['root'], rack_store.root_key(self.root))
        self.assertIsNotNone(rack_store.parse_signature(row['t_signature']))


if __name__ == '__main__':
    unittest.main()
