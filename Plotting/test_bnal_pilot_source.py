"""Assembly reads only the completed B@@ files listed for the selected test share."""
import json
import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import pandas as pd

import bnal_source as src


class PilotSourceTests(TestCase):
    key = ('プロジェクトA', 'S1', 'target')
    included = 'B@@2026_1201_0800_S1_10k_Sample#001.tdms'
    extra = 'B@@2026_1201_0800_S1_10k_Sample#002.tdms'

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.temp = Path(tmp.name)
        self.cache = self.temp / 'cache'

    def manifest(self, root, **overrides):
        root.mkdir(exist_ok=True)
        project, sample, target = self.key
        row = dict(project=project, sample=sample, target=target, tdms=1, files=[self.included])
        data = {'version': 1, 'targets': [{**row, **overrides}]}
        (root / src.PILOT_MANIFEST).write_text(json.dumps(data), encoding='utf-8')

    def test_reads_only_manifest_files_and_separates_shared_caches(self):
        first, second = self.temp / 'a', self.temp / 'b'
        for root in (first, second):
            self.manifest(root)
            folder = src.bnal_dir(root, *self.key)
            folder.mkdir(parents=True)
            for name in (self.included, self.extra):
                (folder / name).write_bytes(b'test fixture')
        entry = src.load_pilot_entries(first)[0]
        occurrence = entry.default_occurrence()
        frame = pd.DataFrame({k: [1] for k in src.CHANNELS})
        with patch.object(src, 'read_lap_table', return_value=frame) as read:
            loaded = src.load_target(entry, occurrence, cache_dir=self.cache)
        read.assert_called_once_with(src.bnal_dir(first, *self.key) / self.included)
        self.assertEqual(loaded.files_total, 1)
        self.assertEqual(loaded.read()[src.FILE_COLUMN].tolist(), [self.included])
        self.assertEqual(loaded.rows, 1)
        self.assertEqual(src.cache_info(entry, occurrence, self.cache), (1, True))
        other = src.load_pilot_entries(second)[0]
        self.assertIsNone(src.cache_info(other, other.default_occurrence(), self.cache))
        production = src.Occurrence(str(first), occurrence.group, 1, None)
        self.assertIsNone(src.cache_info(entry, production, self.cache))

    def test_manifest_rejects_path_traversal_and_duplicate_measurements(self):
        root = self.temp / 'test'
        for values in ({'project': '..'}, {'files': ['..\\B@@elsewhere.tdms']},
                       {'tdms': 2, 'files': [self.included, self.included.replace('0800', '0900')]}):
            with self.subTest(values=values):
                self.manifest(root, **values)
                with self.assertRaises(ValueError):
                    src.load_pilot_entries(root)

    def test_manifest_entry_with_missing_file_fails_as_a_target(self):
        root = self.temp / 'test'
        self.manifest(root)
        src.bnal_dir(root, *self.key).mkdir(parents=True)
        entry = src.load_pilot_entries(root)[0]
        with self.assertRaises(FileNotFoundError):
            src.load_target(entry, entry.default_occurrence(), cache_dir=self.cache)
