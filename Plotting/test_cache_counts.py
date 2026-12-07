"""cache_row_counts: cache/ の全 target の行数を数える。"""
import json
import tempfile
import unittest
from pathlib import Path

import pandas as pd

import bnal_source as src


class CacheRowCountsTest(unittest.TestCase):
    def test_counts_each_target_and_marks_problems(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            data, meta = src.cache_paths('QDserver/analysis', 'Proj', 'S1', 'T1', cache_dir=base)
            data.parent.mkdir(parents=True)
            pd.DataFrame({'file': ['a', 'a', 'b']}).to_parquet(data, index=False)
            meta.write_text(json.dumps(dict(version=src.CACHE_VERSION, group='QDserver/analysis',
                                            files={'a': [1, 2], 'b': [3, 4]})), encoding='utf-8')
            old, old_meta = src.cache_paths('QDserver/analysis', 'Proj', 'S2', 'T1', cache_dir=base)
            old.parent.mkdir(parents=True)
            pd.DataFrame({'file': ['a']}).to_parquet(old, index=False)
            old_meta.write_text(json.dumps(dict(version=1, files={'a': [1, 2]})), encoding='utf-8')
            broken, _ = src.cache_paths('QDserver/analysis', 'Proj', 'S2', 'T2', cache_dir=base)
            broken.write_bytes(b'not parquet')

            seen = []
            out = src.cache_row_counts(base, progress=lambda done, total: seen.append((done, total)))
        self.assertEqual(list(out.columns), list(src.CACHE_COUNT_COLUMNS))
        rows = {(r['サンプル'], r['target']): r for _, r in out.iterrows()}
        self.assertEqual(rows['S1', 'T1']['共有'], 'QDserver/analysis')
        self.assertEqual(rows['S1', 'T1']['行数'], 3)
        self.assertEqual(rows['S1', 'T1']['ファイル数'], 2)
        self.assertEqual(rows['S2', 'T1']['備考'], '古い形式（Qなし）')
        self.assertTrue(pd.isna(rows['S2', 'T2']['行数']))
        self.assertIn('読めません', rows['S2', 'T2']['備考'])
        self.assertEqual(seen[-1], (3, 3))

    def test_cancel_returns_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            data, _ = src.cache_paths('G', 'P', 'S', 'T', cache_dir=tmp)
            data.parent.mkdir(parents=True)
            pd.DataFrame({'file': ['a']}).to_parquet(data, index=False)
            self.assertIsNone(src.cache_row_counts(tmp, cancel=lambda: True))


class BrokenCacheTest(unittest.TestCase):
    def test_broken_parquet_is_treated_as_no_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            data, meta = src.cache_paths('G', 'P', 'S', 'T', cache_dir=tmp)
            data.parent.mkdir(parents=True)
            data.write_bytes(b'not parquet')
            meta.write_text(json.dumps(dict(version=src.CACHE_VERSION, files={'a': [1, 2]})), encoding='utf-8')
            frame, files, current, _ = src._load_cache(data, meta)
        self.assertTrue(frame.empty)
        self.assertEqual(files, {})      # 一覧を捨てるので全ファイルを読み直す
        self.assertTrue(current)

    def test_save_replaces_broken_cache_and_leaves_no_temp_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            data, meta = src.cache_paths('G', 'P', 'S', 'T', cache_dir=tmp)
            data.parent.mkdir(parents=True)
            data.write_bytes(b'not parquet')
            occ = src.Occurrence('root', 'G', 1, None)
            src._save_cache(data, meta, pd.DataFrame({src.FILE_COLUMN: ['a', 'a']}), {'a': [1, 2]}, occ)
            frame, files, _, _ = src._load_cache(data, meta)
            self.assertEqual(len(frame), 2)
            self.assertEqual(files, {'a': [1, 2]})
            self.assertEqual(sorted(p.name for p in data.parent.iterdir()), ['T.json', 'T.parquet'])


if __name__ == '__main__':
    unittest.main()
