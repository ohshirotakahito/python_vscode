import json
from pathlib import Path
import tempfile
import unittest

import numpy as np
from nptdms import ChannelObject, GroupObject, TdmsWriter

from database.fileops import bnal_pilot as pilot


def channel(group, name, data):
    return ChannelObject(group, name, np.array(data))


def write_anal(path):
    with TdmsWriter(path) as writer:
        writer.write_segment([channel('Data', 'Ch1', [0.03]),
                              channel('AC Table', 'Filter Point [n]', ['2000']),
                              channel('AR Table', 'Filename', ['raw.tdms'])])


def write_result(path, sequence='ACGT'):
    target = path.parent.name.removeprefix('BNAL@')
    with TdmsWriter(path) as writer:
        writer.write_segment([channel('AC Table', 'Filter Point [n]', ['2000']),
                              channel('AR Table', 'Filename', ['raw.tdms']),
                              channel('BC Table', 'Sample name', [target]),
                              channel('BC Table', 'Sample Sequence', [sequence]),
                              channel('BR Table', 'MAX Right Read # [n]', ['0']),
                              GroupObject('LAP Table')])


class BnalPilotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / 'source'
        self.destination = self.root / 'test'
        self.destination.mkdir()
        self.anal = self.source / 'Project' / 'Sample' / 'Sample_10k_Sample' / 'T' / 'ANAL'
        self.results = self.anal.parent / 'BNAL@target'
        self.anal.mkdir(parents=True)
        self.results.mkdir()
        self.output = self.results / 'B@@2026_1201_1330_Sample_10k_Sample#001.tdms'
        write_anal(self.anal / 'A@@2026_1201_1000_00_Sample_10k_Sample#001.tdms')
        write_result(self.output)
        self.rows = [dict(experiment='Project', sample='Sample', target='target', root=str(self.source),
                          anal_tdms=1, bnal_tdms=1)]

    def preview(self, **options):
        return pilot.preview_pilot(self.rows, self.destination, **options)

    def test_preview_and_repeatable_copy_with_manifest(self):
        before = self.output.read_bytes()
        plan = self.preview()
        self.assertEqual((plan.ready, plan.files, plan.bytes), (1, 1, len(before)))
        self.assertFalse(list(self.destination.iterdir()))
        result = pilot.copy_pilot(plan)
        self.assertEqual((result.copied, result.skipped, result.errors), (1, 0, ()))
        self.assertEqual(plan.targets[0].files[0].destination.read_bytes(), before)
        self.assertEqual(self.output.read_bytes(), before)
        manifest = json.loads((self.destination / pilot.MANIFEST).read_text(encoding='utf-8'))
        self.assertEqual(manifest['targets'], [dict(project='Project', sample='Sample', target='target', tdms=1,
                                                    files=[self.output.name])])
        self.assertFalse(list(self.destination.rglob('A@@*')))
        repeated = self.preview()
        self.assertEqual((repeated.ready, repeated.files, repeated.targets[0].status), (1, 0, 'existing'))
        self.assertEqual(pilot.copy_pilot(repeated).skipped, 1)

    def test_unfinished_sample_holds_entire_cohort(self):
        self.rows.append({**self.rows[0], 'target': 'missing', 'bnal_tdms': 0})
        self.assertEqual([x.status for x in self.preview().targets], ['ready', 'incomplete'])
        for options in (dict(whole_sample=True), dict(whole_sample=True, saved_complete_only=True)):
            plan = self.preview(**options)
            self.assertEqual(plan.ready, 0)
            self.assertEqual(pilot.copy_pilot(plan).copied, 0)
            self.assertFalse(list(self.destination.iterdir()))

    def test_rejects_protected_destination_and_duplicate_result_numbers(self):
        for path in (self.source, self.source / 'Project', self.root):
            with self.subTest(path=path), self.assertRaises(ValueError):
                pilot.preview_pilot(self.rows, path)
        duplicate = self.results / self.output.name.replace('_1330_', '_1340_')
        write_result(duplicate)
        self.assertEqual(self.preview().targets[0].status, 'conflict')

    def test_rejects_source_update_after_preview_and_does_not_publish(self):
        plan = self.preview()
        self.output.write_bytes(self.output.read_bytes() + b'changed')
        result = pilot.copy_pilot(plan)
        self.assertEqual(result.copied, 0)
        self.assertTrue(result.errors)
        self.assertFalse((self.destination / pilot.MANIFEST).exists())
        self.assertFalse((self.destination / pilot.LOCK).exists())

    def test_rejects_conflicting_existing_result_and_invalid_manifest(self):
        target = self.preview().targets[0].files[0].destination
        target.parent.mkdir(parents=True)
        target.write_bytes(b'different')
        self.assertEqual(self.preview().targets[0].status, 'conflict')
        (self.destination / pilot.MANIFEST).write_text('{}', encoding='utf-8')
        with self.assertRaises(ValueError):
            self.preview()
        self.assertEqual(target.read_bytes(), b'different')

    def test_copy_cancellation_leaves_existing_manifest_and_no_temp_files(self):
        plan = self.preview()
        stop = False

        def cancel_after_first_progress(_):
            nonlocal stop
            stop = True

        result = pilot.copy_pilot(plan, cancelled=lambda: stop, progress=cancel_after_first_progress)
        self.assertTrue(result.cancelled)
        self.assertEqual(result.copied, 0)
        self.assertFalse(list(self.destination.rglob('*.part')))
        self.assertFalse((self.destination / pilot.MANIFEST).exists())


if __name__ == '__main__':
    unittest.main()
