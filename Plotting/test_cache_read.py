"""読み込んだ行をメモリに持たず、画面ごとに必要な分だけキャッシュから読む仕組みの確認。"""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np
import pandas as pd

import app
import bnal_assembly as asm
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


class SavedSiteCountsTests(unittest.TestCase):
    """修飾率の集計をキャッシュの隣（.sites）に保存し、起動し直しても数え直さない"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.calls = []

    def made(self, target, rows, stamp_time=1):
        path = self.dir / f'{target}.parquet'
        frame = pd.DataFrame(rows, columns=['file', 'MS_IDX', 'Assigned Base', 'Relative Averaged Data',
                                            'Q value [x]'])
        frame['Relative Averaged Data'] = frame['Relative Averaged Data'].astype('float32')
        stamp = (str(path), stamp_time, 100, None)

        def reader(columns, positions):
            self.calls.append(target)
            return frame[frame['MS_IDX'].isin(positions)][list(columns)]
        return mod.Dataset('EX', 'A', target, None, reader=reader, rows=len(frame), stamp=stamp,
                           store=src.SiteStore(path, stamp))

    def data(self, stamp_time=1):
        return [self.made('seq', [(NAMES[0], 22, 'C', 0.5, 20.0)] * 6 + [(NAMES[1], 22, 'C', 0.4, 5.0)] * 2,
                          stamp_time),
                self.made('seq_M_22', [(NAMES[1], 22, 'M', 1.2, 20.0)] * 4, stamp_time)]

    @staticmethod
    def summary(sites):
        return [(s.target, s.n_mod, s.n_unmod, s.ref_base, s.mod_base, s.chunks.to_csv(),
                 {k: v.tolist() for k, v in s.values.items()}) for s in sites]

    def test_saved_counts_are_used_after_restart(self):
        first = mod.collect_sites(self.data())
        self.assertEqual(len(self.calls), 2)
        self.assertTrue((self.dir / 'seq.sites').exists())
        again = mod.collect_sites(self.data())          # 新しい SiteCache ＝ 起動し直した状態
        self.assertEqual(len(self.calls), 2)            # キャッシュを読まない
        self.assertEqual(self.summary(again), self.summary(first))
        filtered = mod.collect_sites(self.data(), min_q=10)
        self.assertEqual(len(self.calls), 4)            # Q の下限が違えば数える
        self.assertEqual(filtered[0].n_unmod, 6)
        mod.collect_sites(self.data(), min_q=10)
        self.assertEqual(len(self.calls), 4)            # その結果も保存してある

    def test_rewritten_cache_or_broken_file_is_recounted(self):
        mod.collect_sites(self.data())
        mod.collect_sites(self.data(stamp_time=2))      # キャッシュが書き換わった
        self.assertEqual(len(self.calls), 4)
        (self.dir / 'seq.sites').write_text('{broken', encoding='utf-8')
        sites = mod.collect_sites(self.data(stamp_time=2))
        self.assertEqual(self.calls[4:], ['seq'])
        self.assertEqual(sites[0].n_unmod, 8)

    def test_rewriting_the_cache_removes_saved_counts(self):
        data, meta = src.cache_paths('G', 'P', 'S', 'T', cache_dir=self.dir)
        data.parent.mkdir(parents=True)
        sites = data.with_suffix(src.SITE_SUFFIX)
        sites.write_text('{}', encoding='utf-8')
        occ = src.Occurrence('root', 'G', 1, None)
        src._save_cache(data, meta, pd.DataFrame({src.FILE_COLUMN: ['a']}), {'a': [1, 2]}, occ)
        self.assertFalse(sites.exists())


class PrecountTests(unittest.TestCase):
    """読み込みの時に修飾率も数えて保存しておく"""

    def test_positions_for_variants_and_their_unmodified_sequence(self):
        targets = [('P', 'S', 'seq'), ('P', 'S', 'seq_M_22'), ('P', 'S', 'seq_N_8'), ('P', 'T', 'seq'),
                   ('P', 'S', 'other')]
        self.assertEqual(mod.site_positions(targets),
                         {('P', 'S', 'seq'): [8, 22], ('P', 'S', 'seq_M_22'): [22], ('P', 'S', 'seq_N_8'): [8]})

    def test_loading_saves_counts_so_the_panel_does_not_read_the_cache(self):
        case = LoadTargetTests('test_result_keeps_only_counts_and_reads_rows_from_cache')
        case.setUp()
        self.addCleanup(case.doCleanups)
        jobs = [(case.entry, case.occ)]
        panel = SimpleNamespace(queue=__import__('queue').Queue(), cancel_flag=__import__('threading').Event())
        original = src.load_target
        with case.read, mock.patch.object(app.src, 'load_target',
                                          lambda e, o, **kw: original(e, o, cache_dir=case.temp / 'cache', **kw)):
            app.LoadPanel.run_jobs(panel, jobs, False, None, (0.0, {case.entry.key: [22]}))
        result = next(item[1] for item in panel.queue.queue if item[0] == 'result')
        self.assertTrue(result.cache_path.with_suffix(src.SITE_SUFFIX).exists())
        dataset = mod.dataset_from(result)
        with mock.patch.object(src.LoadResult, 'read', side_effect=AssertionError('read')):
            sites = mod.collect_sites([dataset])
        self.assertEqual((sites[0].n_mod, sites[0].n_unmod), (7, 0))


class AssemblySpeedTests(unittest.TestCase):
    """アセンブリ: カバレッジの一括計算と、切り分けた読みの使い回し"""

    @staticmethod
    def slow_coverage(reads, positions):
        out = pd.DataFrame(0, index=list(positions), columns=[asm.FORWARD, asm.REVERSE])
        for row in reads.itertuples():
            out.loc[row.start:row.end, row.direction] += 1
        return out

    def test_coverage_matches_counting_each_read(self):
        rng = np.random.default_rng(1)
        for _ in range(200):
            n = int(rng.integers(0, 30))
            start = rng.integers(-5, 30, n)
            reads = pd.DataFrame({'start': start, 'end': start + rng.integers(0, 10, n),
                                  'direction': rng.choice([asm.FORWARD, asm.REVERSE], n)})
            positions = sorted(set(rng.integers(0, 30, int(rng.integers(1, 25))).tolist()))
            pd.testing.assert_frame_equal(asm.coverage(reads, positions), self.slow_coverage(reads, positions))

    def test_extracted_reads_are_reused_with_any_filter(self):
        raw = pd.DataFrame({'file': ['f'] * 6, 'L#': [1] * 6, 'MS_IDX': [0, 1, 2, 3, 4, 5],
                            'Assigned Base': ['B', 'A', 'C', 'G', 'T', 'B'], 'Relative Averaged Data': [0.1] * 6,
                            'Q value [x]': [30.0] * 6, 'Direction': ["5'→3'"] * 6})
        direct = asm.build(raw, 'x', 'seq', min_length=2)
        reused = asm.build(None, 'x', 'seq', min_length=2, extracted=asm.extract(raw))
        self.assertEqual(reused.sequence, direct.sequence)
        self.assertEqual(reused.reads['sequence'].tolist(), direct.reads['sequence'].tolist())
        made = []
        memo = app.FrameMemo(make=lambda frame: made.append(1) or asm.extract(frame))
        result = SimpleNamespace(stamp=1, read=lambda columns: raw)
        memo.get('x', result)
        memo.get('x', result)
        self.assertEqual(len(made), 1)


class AssignedBaseTableTests(unittest.TestCase):
    def test_same_as_cleaning_every_row(self):
        import bnal_plots as plots
        raw = pd.DataFrame({'MS_IDX': [1, 1, 2, 2, 3, 3.5, np.nan, 4, 4, 5],
                            'Assigned Base': ['A', ' A', 'C', None, 'nan', 'G', 'T', 'G', 'T', ''],
                            'Relative Averaged Data': [0.1] * 10})
        raw['Assigned Base'] = raw['Assigned Base'].astype('category')
        prep = SimpleNamespace(raw=raw)
        frame = raw[['MS_IDX', 'Assigned Base']].copy()
        frame['MS_IDX'] = pd.to_numeric(frame['MS_IDX'], errors='coerce')
        frame['Assigned Base'] = frame['Assigned Base'].astype(object).fillna('').astype(str).str.strip()
        frame = frame[np.isfinite(frame['MS_IDX']) & (frame['MS_IDX'] % 1 == 0)
                      & ~frame['Assigned Base'].str.lower().isin(['', 'nan', 'none', '<na>'])]
        frame['MS_IDX'] = frame['MS_IDX'].astype(int)
        expected = frame.drop_duplicates().sort_values(['MS_IDX', 'Assigned Base']).reset_index(drop=True)
        result = plots.assigned_base_table([prep])
        self.assertEqual(result.values.tolist(), expected.values.tolist())
        self.assertEqual(result.values.tolist(), [[1, 'A'], [2, 'C'], [4, 'G'], [4, 'T']])


class ViolinCurveTests(unittest.TestCase):
    def test_same_curve_as_matplotlib(self):
        from matplotlib import mlab
        import bnal_plots as plots
        rng = np.random.default_rng(2)
        for n in (2, 5, 300, 5000):
            X = np.round(rng.normal(0.5, 0.2, n), 4).astype(np.float32)
            coords = np.linspace(X.min(), X.max(), 100)
            expected = mlab.GaussianKDE(X, None).evaluate(coords)
            np.testing.assert_allclose(plots._kde_by_value(X, coords), expected, rtol=1e-9, atol=1e-12)
        same = np.full(10, 0.3, dtype=np.float32)
        np.testing.assert_array_equal(plots._kde_by_value(same, np.array([0.3, 0.4], dtype=np.float32)), [1.0, 0.0])


def rowwise_extract_reads(df):
    """答え合わせ用: 以前の、1行ずつ読みに切り分けるやり方（bnal_assembly 0.15.2 まで）"""
    pos = pd.to_numeric(df['MS_IDX'], errors='coerce').to_numpy()
    if df.empty or not np.isfinite(pos).any():
        return pd.DataFrame(columns=asm.READ_COLUMNS)
    n, last = len(df), int(np.nanmax(pos))
    bases = df['Assigned Base'].fillna('').astype(str).str.strip().to_numpy()
    values = pd.to_numeric(df['Relative Averaged Data'], errors='coerce').to_numpy()
    quals = pd.to_numeric(df['Q value [x]'], errors='coerce').to_numpy()
    files, numbers = df['file'].to_numpy(), pd.to_numeric(df['L#'], errors='coerce').to_numpy()
    directions = df['Direction'].to_numpy()
    rows, current, key_now = [], [], None

    def flush():
        if not current:
            return
        idx = np.array(current)
        p = pos[idx].astype(int)
        order = np.argsort(p, kind='stable')
        q = quals[idx][order]
        rows.append(dict(file=key_now[0], read=key_now[1], start=int(p.min()), end=int(p.max()),
                         direction=asm._direction_of(directions[idx[0]], p), length=len(p),
                         sequence=''.join(b or '?' for b in bases[idx][order]), values=values[idx][order],
                         quals=q, mean_q=float(np.nanmean(q)) if np.isfinite(q).any() else np.nan))

    for i in range(n):
        if not np.isfinite(pos[i]):
            continue
        key = (files[i], numbers[i])
        if key != key_now and not (key_now and key[0] == key_now[0] and np.isnan(key[1]) and np.isnan(key_now[1])):
            flush()
            current, key_now = [], key
        if pos[i] == 0 or pos[i] == last:
            flush()
            current = []
            continue
        current.append(i)
    flush()
    return pd.DataFrame(rows, columns=asm.READ_COLUMNS)


class ExtractReadsTests(unittest.TestCase):
    def assert_same_reads(self, expected, result):
        self.assertEqual(list(result.columns), list(expected.columns))
        self.assertEqual(len(result), len(expected))
        for column in expected.columns:
            self.assertEqual(result[column].dtype, expected[column].dtype, column)
            if column in ('values', 'quals'):
                for a, b in zip(expected[column], result[column]):
                    np.testing.assert_array_equal(a, b)
                    self.assertEqual(a.dtype, b.dtype)
            else:
                pd.testing.assert_series_equal(result[column], expected[column], check_names=False)

    def test_same_reads_as_rowwise_cutting(self):
        import warnings
        warnings.simplefilter('ignore', RuntimeWarning)
        rng = np.random.default_rng(3)
        for _ in range(300):
            n = int(rng.integers(0, 40))
            df = pd.DataFrame({'file': rng.choice(['a', 'b'], n), 'L#': rng.choice([1.0, 2.0, np.nan], n),
                               'MS_IDX': rng.choice([0, 1, 2, 3, 4, 5, np.nan], n),
                               'Assigned Base': rng.choice(['A', 'C', '', None], n),
                               'Relative Averaged Data': rng.random(n).astype(np.float32),
                               'Q value [x]': rng.choice([10.0, 21.5, np.nan], n).astype(np.float32),
                               'Direction': rng.choice(["5'→3'", "3'→5'", '', None], n)})
            self.assert_same_reads(rowwise_extract_reads(df), asm.extract_reads(df))

    def test_mean_q_matches_numpy(self):
        import warnings
        warnings.simplefilter('ignore', RuntimeWarning)
        rng = np.random.default_rng(4)
        for dtype in (np.float32, np.float64):
            for _ in range(2000):
                q = rng.uniform(0, 45, int(rng.integers(1, 40))).astype(dtype)
                q[rng.random(len(q)) < 0.2] = np.nan
                expected = float(np.nanmean(q)) if np.isfinite(q).any() else np.nan
                result = asm._nanmean(q)
                self.assertTrue(result == expected or (np.isnan(result) and np.isnan(expected)))


if __name__ == '__main__':
    unittest.main()
