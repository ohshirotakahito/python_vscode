import json
import os
from pathlib import Path
import tempfile
import unittest

from database.fileops import collect_tasks as ct


class CollectTaskTest(unittest.TestCase):
    """Servers are folders: <tmp>/<server>/<share>/..."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.path_of = lambda server, share, *parts: self.root.joinpath(server, share, *parts)
        self.logs = self.root / 'logs'
        self.job = dict(server='QD', share='analysis', experiment='E', dest_server='QT', sync_share='DT',
                        pairs=[['S', 'BNAL@a'], ['S', 'BNAL@b']])
        # step 1 result on QD's sync share
        for target, numbers in (('a', (1, 2, 3)), ('b', (1, 2))):
            for n in numbers:
                self.write('QD', 'DT', 'S', target, n)
        # main QT: ANAL #1-3, and BNAL@b already has #2
        anal = self.path_of('QT', 'analysis', 'E', 'S', 'S_10k_Sample', 'T', 'ANAL')
        anal.mkdir(parents=True)
        for n in (1, 2, 3):
            (anal / f'A@@2026_0101_0000_00_S_10k_Sample#{n:03d}.tdms').write_bytes(b'a')
        self.write('QT', 'analysis', 'S', 'b', 2, stamp='2026_0901_0000')

    def tearDown(self):
        self.tmp.cleanup()

    def folder(self, server, share, sample, target):
        return self.path_of(server, share, 'E', sample, f'{sample}_10k_Sample', 'T', f'BNAL@{target}')

    def write(self, server, share, sample, target, n, stamp='2026_0803_2027', size=10):
        folder = self.folder(server, share, sample, target)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f'B@@{stamp}_{sample}_10k_Sample#{n:03d}.tdms'
        path.write_bytes(b'x' * size)
        return path

    def sync(self, only=None):
        """What Synology would do: mirror QD/DT onto QT/DT."""
        for path in (self.root / 'QD' / 'DT').rglob('*'):
            if path.is_file() and (only is None or only(path)):
                dst = self.root / 'QT' / 'DT' / path.relative_to(self.root / 'QD' / 'DT')
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(path.read_bytes())

    def test_full_flow(self):
        store = ct.TaskStore(self.logs)
        task = store.add(ct.new_task(self.job, self.path_of))
        self.assertEqual({k: len(v) for k, v in task['manifest'].items()}, {'S/BNAL@a': 3, 'S/BNAL@b': 2})
        self.assertEqual([r['status'] for r in ct.check(task, self.path_of)['rows']], ['未着', '未着'])
        self.sync(only=lambda p: '#001' in p.name)
        result = ct.check(task, self.path_of)
        self.assertEqual(([r['status'] for r in result['rows']], result['done']), (['途中 1/3', '途中 1/2'], False))
        self.sync()
        result = ct.check(task, self.path_of)
        self.assertTrue(result['done'])
        # a temporary file left by a stopped step-1 copy (and carried over by ShareSync) goes with the rest
        for server in ('QD', 'QT'):
            (self.folder(server, 'DT', 'S', 'a') / '.fileops-0b845dde-B@@x#172.tdms.part').write_bytes(b'p')
        plan = ct.plan_finish(task, self.path_of)
        a, b = plan['rows']
        self.assertEqual((len(a['move']), len(b['move']), len(b['duplicate'])), (3, 1, 1))
        self.assertEqual(plan['problems'], [])
        record = ct.finish(task, plan, self.path_of, self.logs)
        self.assertEqual((record['status'], len(record['moved'])), ('完了', 4))
        main_b = sorted(p.name for p in self.folder('QT', 'analysis', 'S', 'b').iterdir())
        self.assertEqual(len(main_b), 2)      # the old #002 stays, the copied #002 was not added
        self.assertFalse((self.root / 'QT' / 'DT' / 'E').exists())   # sync shares cleared, empty folders gone
        self.assertFalse((self.root / 'QD' / 'DT' / 'E').exists())
        self.assertTrue(json.loads(Path(record['journal']).read_text(encoding='utf-8'))['moved'])
        store.archive(task, '完了')
        data = store.load()
        self.assertEqual((data['tasks'], data['history'][0]['outcome']), ([], '完了'))

    def test_problems_block_and_keep_the_sync_copy(self):
        self.write('QD', 'DT', 'S', 'a', 9)          # #009: main's ANAL has no such number
        self.write('QT', 'analysis', 'S', 'a', 1, size=99)   # same name as the copied #001, other size
        task = ct.new_task(self.job, self.path_of)
        self.sync()
        plan = ct.plan_finish(task, self.path_of)
        self.assertEqual(len(plan['problems']), 2)
        a = plan['rows'][0]
        self.assertEqual((a['conflict'], len(a['orphan'])), (['B@@2026_0803_2027_S_10k_Sample#001.tdms'], 1))
        record = ct.finish(task, plan, self.path_of, self.logs)
        self.assertEqual(record['status'], '一部残し')
        self.assertEqual(len(record['kept']), 2)                     # #001 (conflict) and #009 (orphan)
        left = sorted(p.name for p in self.folder('QT', 'DT', 'S', 'a').iterdir() if p.suffix == '.tdms')
        self.assertEqual(left, ['B@@2026_0803_2027_S_10k_Sample#001.tdms', 'B@@2026_0803_2027_S_10k_Sample#009.tdms'])
        main_a = sorted(p.name for p in self.folder('QT', 'analysis', 'S', 'a').iterdir())
        self.assertIn('B@@2026_0803_2027_S_10k_Sample#002.tdms', main_a)   # the clean ones went in
        self.assertNotIn('B@@2026_0803_2027_S_10k_Sample#009.tdms', main_a)

    def test_settled_by_hand_or_partly_finished(self):
        task = ct.new_task(self.job, self.path_of)
        self.assertFalse(ct.settled(task, self.path_of)['done'])          # still on QD's sync share
        # by hand: a's files copied into the main analysis, b's sync copies deleted on both sides
        main_a = self.folder('QT', 'analysis', 'S', 'a')
        main_a.mkdir(parents=True)
        for path in self.folder('QD', 'DT', 'S', 'a').iterdir():
            (main_a / path.name).write_bytes(path.read_bytes())
        for path in list(self.folder('QD', 'DT', 'S', 'a').iterdir()) + list(self.folder('QD', 'DT', 'S', 'b').iterdir()):
            path.unlink()
        # b: #002 is already in main (another time stamp); #001 was deleted by hand
        state = ct.settled(task, self.path_of)
        self.assertEqual((state['done'], state['in_main'], state['gone'], state['pending']), (True, 4, 1, 0))
        # files already in the main analysis count as arrived in the step-2 check
        result = ct.check(task, self.path_of)
        self.assertEqual(result['rows'][0]['status'], '一致')

    def test_estimate_from_the_previous_check(self):
        before = dict(at='2026-12-01T17:00:00', bytes_done=100, bytes_all=1000, done=False)
        result = lambda **kw: dict(dict(at='2026-12-01T17:01:40', bytes_done=600, bytes_all=1000, done=False), **kw)
        self.assertAlmostEqual(ct.estimate(before, result())['left_seconds'], 80)   # 500 bytes in 100 s
        self.assertNotIn('left_seconds', ct.estimate(None, result()))
        self.assertNotIn('left_seconds', ct.estimate(result(), result(at='2026-12-01T17:05:00')))  # nothing new

    def test_missing_main_sample_is_a_problem(self):
        job = dict(self.job, pairs=[['X', 'BNAL@a']])
        self.write('QD', 'DT', 'X', 'a', 1)
        task = ct.new_task(job, self.path_of)
        self.assertTrue(ct.plan_finish(task, self.path_of)['problems'])


if __name__ == '__main__':
    unittest.main()
