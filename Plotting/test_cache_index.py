"""The candidate list's cache column comes from one index instead of opening every cache list file."""
import json
import os
import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import bnal_source as src


class CacheIndexTests(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache = Path(tmp.name) / 'cache'
        self.entry = src.TargetEntry('Yamazaki', 'o161', 'oPG_0161')
        self.occ = src.Occurrence(r'\\rackstation\analysis', 'Rackstation/analysis', 16, None)

    def write_meta(self, entry, occ, files, version=src.CACHE_VERSION):
        _, meta = src.cache_paths(occ.group, *entry.key, cache_dir=self.cache)
        meta.parent.mkdir(parents=True, exist_ok=True)
        meta.write_text(json.dumps(dict(version=version, files=files)), encoding='utf-8')
        return meta

    def test_same_answers_as_reading_each_file(self):
        self.write_meta(self.entry, self.occ, {'a': [], 'b': []})
        old = src.TargetEntry('Yamazaki', 'o162', 'oPG_0162')
        self.write_meta(old, self.occ, {'a': []}, version=1)
        missing = src.TargetEntry('Yamazaki', 'o163', 'oPG_0163')
        index = src.CacheIndex(self.cache)
        for entry in (self.entry, old, missing):
            self.assertEqual(src.cache_info(entry, self.occ, index=index), src.cache_info(entry, self.occ, self.cache))

    def test_second_start_reads_only_changed_files(self):
        meta = self.write_meta(self.entry, self.occ, {'a': []})
        self.write_meta(src.TargetEntry('Yamazaki', 'o162', 'oPG_0162'), self.occ, {'a': []})
        self.assertEqual(src.CacheIndex(self.cache).read_files, 2)
        with patch.object(src, '_read_meta_info', side_effect=AssertionError('opened again')):
            self.assertEqual(src.CacheIndex(self.cache).info(self.entry, self.occ), (1, True))
        meta.write_text(json.dumps(dict(version=src.CACHE_VERSION, files={'a': [], 'b': [], 'c': []})), encoding='utf-8')
        st = meta.stat()
        os.utime(meta, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
        index = src.CacheIndex(self.cache)
        self.assertEqual((index.read_files, index.info(self.entry, self.occ)), (1, (3, True)))

    def test_refresh_after_a_load_and_removed_files(self):
        index = src.CacheIndex(self.cache)
        self.assertIsNone(index.info(self.entry, self.occ))
        meta = self.write_meta(self.entry, self.occ, {'a': []})
        index.refresh(self.entry, self.occ)
        self.assertEqual(index.info(self.entry, self.occ), (1, True))
        meta.unlink()
        self.assertIsNone(src.CacheIndex(self.cache).info(self.entry, self.occ))

    def test_names_differing_only_in_case_match_as_on_windows(self):
        self.write_meta(self.entry, self.occ, {'a': []})
        upper = src.TargetEntry('YAMAZAKI', 'O161', 'OPG_0161')
        self.assertEqual(src.CacheIndex(self.cache).info(upper, self.occ), (1, True))
