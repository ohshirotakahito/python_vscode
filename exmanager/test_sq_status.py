import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1])]
import sq_status  # noqa: E402

NOW = datetime(2026, 12, 8, 11, 0)
GB = 1024 ** 3


def write(directory, machine, recent, disk_line, root='\\\\SQserver\\backup_03\\'):
    upload, disk = Path(directory) / 'Upload', Path(directory) / 'disk'
    upload.mkdir(exist_ok=True)
    disk.mkdir(exist_ok=True)
    rows = [f'Scanned,2026-12-08 10:35:50,PC1,{root}', 'Experiment,Files,Bytes']
    rows += [f'{name},10,{size}' for name, size in recent]
    (upload / f'{machine} SQ inventory.csv').write_text('\n'.join(rows), encoding='utf-8-sig')
    if disk_line:
        (disk / f'{machine}.csv').write_text(
            'time,machine,hostname,drive,total_GB,free_GB,free_percent,mcbj_GB,mcbj_files,experiments\n'
            '2026-12-07 10:00,X,old,C:,100,90,90,1,1,1\n' + disk_line + '\n', encoding='utf-8')
    return upload, disk


class SqStatusTest(unittest.TestCase):
    def test_movable_untransferred_and_level(self):
        with tempfile.TemporaryDirectory() as d:
            upload, disk = write(d, 'AXN8', [('20261124_1436 UNAN#8Pex1n2_o163', 20 * GB),
                                             ('20261001_0900 UNAN#8Pex1n1_old', 5 * GB),
                                             ('20261207_1052 TOAN#8Pex1n1_test', 3 * GB)],
                                 '2026-12-08 10:48,AXN8,dnaseq-NI,C:,454.7,135.8,29.9,68.70,8051,9')
            status = sq_status.machine_status(
                'AXN8', {'Tmp_backup': '\\\\SQserver\\backup_03'},
                {('AXN8', '20261124_1436 UNAN#8Pex1n2_o163')}, NOW, upload, disk)
        self.assertTrue(status.root_ok)
        self.assertEqual(status.recent_count, 3)
        self.assertEqual([n for n, _ in status.movable], ['20261124_1436 UNAN#8Pex1n2_o163'])
        self.assertEqual(status.movable_bytes, 20 * GB)
        self.assertEqual(len(status.untransferred), 2)
        self.assertEqual(status.oldest_untransferred_days, 68)
        # 30 % free but only 136 GB left (under 150 GB) and an untransferred experiment over 30 days: caution
        self.assertEqual(sq_status.LEVELS[status.level], '注意')
        self.assertTrue(any('150GB未満' in r for r in status.reasons))
        self.assertTrue(any('1か月を過ぎた未転送 1件' in r for r in status.reasons))
        self.assertTrue(any('移せる 1件' in r for r in status.reasons))
        self.assertEqual(status.disk['hostname'], 'dnaseq-NI')   # the last line of the disk log

    def test_low_disk_is_urgent_and_wrong_root_is_not_counted(self):
        with tempfile.TemporaryDirectory() as d:
            upload, disk = write(d, 'AXN2', [('20261201_0900 UNAN#2Pex1n1_a', GB)],
                                 '2026-12-08 10:00,AXN2,pc,D:,1000,80,8.0,1,1,1', root='\\\\SQserver\\backup_04\\')
            status = sq_status.machine_status('AXN2', {'Tmp_backup': '\\\\SQserver\\backup_06'}, set(), NOW, upload, disk)
        self.assertEqual(sq_status.LEVELS[status.level], '要対応')
        self.assertFalse(status.root_ok)
        self.assertEqual(status.recent_count, 0)
        self.assertTrue(any('装置表と違う' in r for r in status.reasons))

    def test_missing_records_and_ordering(self):
        with tempfile.TemporaryDirectory() as d:
            upload, disk = write(d, 'AXN8', [], '2026-12-08 10:00,AXN8,pc,C:,1000,50,5.0,1,1,1')
            machines = {'AXN8': {'Tmp_backup': '\\\\SQserver\\backup_03'},
                        'AXN7': {'Tmp_backup': '\\\\SQserver\\backup_02'},
                        'C_Local': {'Tmp_backup': 'C:\\MCBJ'}}
            statuses = sq_status.all_status(machines, set(), NOW, upload, disk)
        self.assertEqual([s.machine for s in statuses], ['AXN8', 'AXN7'])   # local folders are left out
        self.assertIsNone(statuses[1].disk)
        self.assertIsNone(statuses[1].inventory)
        self.assertIn('容量の記録なし', statuses[1].reasons)

    def test_experiment_time_and_chip(self):
        self.assertEqual(sq_status.experiment_time('20261125_1111 UNAN#8Pex6n1_o163'), datetime(2026, 11, 25, 11, 11))
        self.assertIsNone(sq_status.experiment_time('選別09'))
        status = sq_status.MachineStatus('AXN6', root_ok=True)
        self.assertTrue(sq_status.is_idle(status))
        self.assertEqual(sq_status.chip_text(status).splitlines()[0], 'AXN6 余裕　空き —')


if __name__ == '__main__':
    unittest.main()
