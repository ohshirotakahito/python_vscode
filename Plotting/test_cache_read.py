"""読み込んだ行をメモリに持たず、画面ごとに必要な分だけキャッシュから読む仕組みの確認。"""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np
import pandas as pd

import app
import bnal_modification as mod
import bnal_source as src

NAMES = ('B@@2026_1022_0446_S_10k_Sample#001.tdms', 'B@@2026_1022_0446_S_10k_Sample#002.tdms')


def lap_rows(n, position, base, value, q=20.0):
    """read_lap_table の返り値の形（file 列は load_target が付ける）"""
    frame = pd.DataFrame({name: [np.nan] * n for name in src.CHANNELS})
    frame['MS_IDX'] = position
    frame['Assigned Base'] = base
    frame['Relative Averaged Data'] = value
    frame['Q value [x]'] = q
    frame['Direction'] = "5'→3'"
    frame['ASCII_Q'] = '5'
    return frame


class LoadTargetTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.temp = Path(tmp.name)
        self.root = self.temp / 'server'
        self.occ = src.Occurrence(str(self.root), 'G', 2, None)
        self.entry = src.TargetEntry('P', 'S', 'seq_M_22', [self.occ])
        folder = src.bnal_dir(self.root, *self.entry.key)
        folder.mkdir(parents=True)
        for name in NAMES:
            (folder / name).write_bytes(b'x')
        frames = {NAMES[0]: pd.concat([lap_rows(3, 22, 'M', 1.2), lap_rows(2, 5, 'A', np.nan)]),
                  NAMES[1]: lap_rows(4, 22, 'M', 1.1)}
        self.read = mock.patch.object(src, 'read_lap_table',
                                      side_effect=lambda path: frames[path.name].reset_index(drop=True))

    def load(self, **kwargs):
        return src.load_target(self.entry, self.occ, cache_dir=self.temp / 'cache', **kwargs)

    def test_result_keeps_only_counts_and_reads_rows_from_cache(self):
        with self.read:
            result = self.load()
        self.assertFalse(hasattr(result, 'data'))
        self.assertEqual((result.rows, result.missing, result.files_read), (9, 2, 2))
        frame = result.read(['MS_IDX', 'Relative Averaged Data'])
        self.assertEqual(list(frame.columns), ['MS_IDX', 'Relative Averaged Data'])
        self.assertEqual(len(frame), 9)
        self.assertEqual(frame['Relative Averaged Data'].dtype, 'float32')
        at_site = result.read(mod.SITE_COLUMNS, positions=[22])
        self.assertEqual(at_site['MS_IDX'].unique().tolist(), [22])
        self.assertEqual(len(at_site), 7)
        self.assertEqual(len(result.read()), 9)      # 全列

    def test_unchanged_server_files_do_not_rewrite_or_reread(self):
        with self.read:
            first = self.load()
        before = first.cache_path.stat().st_mtime_ns
        with self.read as read:
            again = self.load()
        read.assert_not_called()
        self.assertEqual(first.cache_path.stat().st_mtime_ns, before)
        self.assertEqual(again.stamp, first.stamp)
        self.assertEqual((again.rows, again.missing, again.files_cached), (9, 2, 2))

    def test_offline_and_missing_cache(self):
        result = self.load(offline=True)
        self.assertIsNone(result.cache_path)
        self.assertEqual(result.rows, 0)
        self.assertTrue(result.read(['MS_IDX']).empty)
        with self.read:
            self.load()
        offline = self.load(offline=True)
        self.assertEqual((offline.rows, offline.files_total), (9, 2))

    def test_changed_file_keeps_cached_rows_without_widening_types(self):
        with self.read:
            self.load()
        folder = src.bnal_dir(self.root, *self.entry.key)
        (folder / NAMES[1]).write_bytes(b'changed')
        with self.read as read:
            result = self.load()
        self.assertEqual(read.call_count, 1)
        self.assertEqual(result.rows, 9)
        # キャッシュに書き戻した値が32ビット由来の余計な桁を持たない
        stored = pd.read_parquet(result.cache_path)['Relative Averaged Data'].dropna().unique().tolist()
        self.assertEqual(sorted(stored), [1.1, 1.2])


class ModificationFromCacheTests(unittest.TestCase):
    def dataset(self, rows, stamp, calls):
        frame = pd.DataFrame(rows, columns=['file', 'MS_IDX', 'Assigned Base', 'Relative Averaged Data',
                                            'Q value [x]'])

        def reader(columns, positions):
            calls.append(sorted(positions))
            return frame[frame['MS_IDX'].isin(positions)][list(columns)]
        return frame, reader

    def test_same_counts_as_rows_in_memory_and_recount_when_cache_changes(self):
        calls = []
        unmod_rows = [(NAMES[0], 22, 'C', 0.5, 20.0)] * 6 + [(NAMES[0], 8, 'C', 0.4, 20.0)] * 3
        mod_rows = [(NAMES[1], 22, 'M', 1.2, 20.0)] * 4
        site8_rows = [(NAMES[1], 8, 'M', 1.0, 20.0)] * 2
        made = [(target, *self.dataset(rows, ('s', target), calls)) for target, rows in
                (('seq', unmod_rows), ('seq_M_22', mod_rows), ('seq_M_8', site8_rows))]
        in_memory = mod.collect_sites([mod.Dataset('EX', 'A', t, frame) for t, frame, _ in made])
        cache = mod.SiteCache()
        from_cache = [mod.Dataset('EX', 'A', t, None, reader=reader, rows=len(frame), stamp=('s', t))
                      for t, frame, reader in made]
        sites = mod.collect_sites(from_cache, cache=cache)
        key = lambda s: (s.target, s.n_mod, s.n_unmod, s.n_other, s.ref_base, s.mod_base)
        self.assertEqual([key(s) for s in sites], [key(s) for s in in_memory])
        self.assertIn([8, 22], calls)          # 未修飾配列は2つの位置をまとめて1回だけ読む
        self.assertEqual(len(calls), 3)
        mod.collect_sites(from_cache, cache=cache)
        self.assertEqual(len(calls), 3)        # 2回目は読まない
        from_cache[1].stamp = ('s', 'rewritten')
        mod.collect_sites(from_cache, cache=cache)
        self.assertEqual(calls[3:], [[22]])    # 書き換わったデータだけ読み直す

    def test_progress_reports_each_dataset(self):
        calls, seen = [], []
        frame, reader = self.dataset([(NAMES[0], 22, 'C', 0.5, 20.0)], 'a', calls)
        frame2, reader2 = self.dataset([(NAMES[0], 22, 'M', 1.2, 20.0)], 'b', calls)
        data = [mod.Dataset('EX', 'A', 'seq', None, reader=reader, rows=1, stamp='a'),
                mod.Dataset('EX', 'A', 'seq_M_22', None, reader=reader2, rows=1, stamp='b')]
        mod.collect_sites(data, progress=lambda done, total: seen.append((done, total)))
        self.assertEqual(seen[0], (0, 2))
        self.assertEqual(seen[-1], (2, 2))


class FrameMemoTests(unittest.TestCase):
    def test_reads_once_rereads_after_rewrite_and_drops_unselected(self):
        reads = []
        result = SimpleNamespace(stamp=1, read=lambda columns: reads.append(columns) or pd.DataFrame({'a': [1]}))
        memo = app.FrameMemo(('a',))
        memo.get('x', result)
        memo.get('x', result)
        self.assertEqual(reads, [('a',)])
        result.stamp = 2
        memo.get('x', result)
        self.assertEqual(len(reads), 2)
        memo.keep(['y'])
        self.assertEqual(memo.frames, {})

    def test_cache_errors_get_a_hint(self):
        self.assertIn(app.CACHE_HINT, app.describe_error(FileNotFoundError('gone')))
        self.assertNotIn(app.CACHE_HINT, app.describe_error(ValueError('bin')))


if __name__ == '__main__':
    unittest.main()
