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


class ZipSendTest(unittest.TestCase):
    """「zip でまとめて」: step 1 (jobs.send_collect) → sync → step 2/3 (collect_tasks) on local folders."""

    def setUp(self):
        from unittest.mock import patch
        from database.fileops import jobs  # noqa: F401  (puts the fileops folder on the import path)
        import data_transfer_common as common
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.path_of = lambda server, share, *parts: self.root.joinpath(server, share, *parts)
        patcher = patch.object(common, 'server_path', lambda server, share, *parts: str(self.root.joinpath(
            server, share, *[str(p) for p in parts])))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)
        for sample, targets in (('S1', {'a': (1, 2, 3), 'b': (1, 2)}), ('S2', {'a': (1, 2)})):
            for target, numbers in targets.items():
                for n in numbers:
                    self.write('QDserver', 'analysis', sample, target, n, size=100 + n)
            anal = self.path_of('QTserver', 'analysis', 'E', sample, f'{sample}_10k_Sample', 'T', 'ANAL')
            anal.mkdir(parents=True)
            for n in (1, 2):       # main has no ANAL #003
                (anal / f'A@@2026_0101_0000_00_{sample}_10k_Sample#{n:03d}.tdms').write_bytes(b'a')
        self.write('QTserver', 'analysis', 'S1', 'b', 2, stamp='2026_0901_0000')     # main already has S1 b #002
        self.write('QDserver', 'DT_server', 'S2', 'a', 1, size=101)          # sent loose by an earlier run
        (self.root / 'QDserver' / 'DT_server').mkdir(parents=True, exist_ok=True)
        self.pairs = [['S1', 'BNAL@a'], ['S1', 'BNAL@b'], ['S2', 'BNAL@a']]
        self.data = dict(kind='copy', server='QDserver', dest_server='QTserver', share='analysis',
                         destination='DT_server', experiment='E', samples='S1, S2', suffix='_10k_Sample',
                         target_text=False, target_raw=False, target_anal=False, target_bnal=True,
                         bnal_mode='一覧から選択', bnal_selection=json.dumps(self.pairs), send_mode='zip でまとめて',
                         rate_limit='0')

    def folder(self, server, share, sample, target):
        return self.path_of(server, share, 'E', sample, f'{sample}_10k_Sample', 'T', f'BNAL@{target}')

    def write(self, server, share, sample, target, n, stamp='2026_0803_2027', size=10):
        folder = self.folder(server, share, sample, target)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f'B@@{stamp}_{sample}_10k_Sample#{n:03d}.tdms'
        path.write_bytes(b'x' * size)
        os.utime(path, (1_700_000_000, 1_700_000_000))
        return path

    def run_job(self, **extra):
        import contextlib
        import io
        from database.fileops import jobs
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            jobs.run_job({**self.data, **extra})
        text = output.getvalue()
        events = [json.loads(line[len(jobs.SAMPLE_PREFIX):]) for line in text.splitlines()
                  if line.startswith(jobs.SAMPLE_PREFIX)]
        return text, events

    def sync(self):
        for path in (self.root / 'QDserver' / 'DT_server').rglob('*'):
            if path.is_file():
                dst = self.root / 'QTserver' / 'DT_server' / path.relative_to(self.root / 'QDserver' / 'DT_server')
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(path.read_bytes())

    def task(self, event):
        job = dict(server='QDserver', share='analysis', experiment='E', dest_server='QTserver',
                   sync_share='DT_server', pairs=event['pairs'])
        if event['mode'] == 'zip':
            job.update(zip=event['zip'], manifest=event['manifest'])
        return ct.new_task(job, self.path_of)

    def test_zip_send_sync_and_unpack(self):
        before = sorted(str(p) for p in self.root.rglob('*'))
        text, events = self.run_job(preview=True)
        self.assertEqual((sorted(str(p) for p in self.root.rglob('*')), events), (before, []))   # preview changes nothing
        # S1: a #001 #002 (#003 has no ANAL), b #001 (#002 already in main); S2: a #002 (#001 already sent loose)
        self.assertIn('コピー予定: 4件', text)
        self.assertIn('メインの ANAL に無い #番号（送らない）: 1件', text)
        self.assertIn('同じ #番号あり: 1件', text)
        self.assertIn('引き継ぎ 1件', text)

        text, events = self.run_job()
        self.assertEqual([(e['sample'], e['mode']) for e in events], [('S1', 'zip'), ('S2', 'files'), ('S2', 'zip')])
        self.assertEqual(events[1]['pairs'], [['S2', 'BNAL@a']])
        zipped = events[0]
        self.assertEqual({k: sorted(v) for k, v in zipped['manifest'].items()},
                         {'S1/BNAL@a': ['B@@2026_0803_2027_S1_10k_Sample#001.tdms', 'B@@2026_0803_2027_S1_10k_Sample#002.tdms'],
                          'S1/BNAL@b': ['B@@2026_0803_2027_S1_10k_Sample#001.tdms']})
        self.assertFalse(list((self.root / 'QDserver' / 'DT_server').rglob('*.part')))
        # a rerun after a stop reuses the zip instead of making it again
        text, again = self.run_job()
        self.assertIn('同じ中身の zip がもう同期用共有にある', text)
        self.assertEqual([e['zip']['name'] for e in again if e['mode'] == 'zip'],
                         [e['zip']['name'] for e in events if e['mode'] == 'zip'])

        tasks = [self.task(e) for e in events]
        self.assertEqual([r['status'] for r in ct.check(tasks[0], self.path_of)['rows']], ['未着', '未着'])
        self.assertFalse(ct.settled(tasks[0], self.path_of)['done'])
        self.sync()
        for task in tasks:
            self.assertTrue(ct.check(task, self.path_of)['done'])
            plan = ct.plan_finish(task, self.path_of)
            self.assertEqual(plan['problems'], [])
            record = ct.finish(task, plan, self.path_of, self.root / 'logs', rate=1000)
            self.assertEqual(record['status'], '完了')
        main_a = self.folder('QTserver', 'analysis', 'S1', 'a')
        self.assertEqual(sorted(p.name for p in main_a.iterdir()),
                         ['B@@2026_0803_2027_S1_10k_Sample#001.tdms', 'B@@2026_0803_2027_S1_10k_Sample#002.tdms'])
        unpacked = main_a / 'B@@2026_0803_2027_S1_10k_Sample#002.tdms'
        self.assertEqual(unpacked.read_bytes(), b'x' * 102)
        self.assertLess(abs(unpacked.stat().st_mtime - 1_700_000_000), 3)      # original time kept
        self.assertEqual(len(list(self.folder('QTserver', 'analysis', 'S1', 'b').iterdir())), 2)
        self.assertEqual(len(list(self.folder('QTserver', 'analysis', 'S2', 'a').iterdir())), 2)
        for server in ('QDserver', 'QTserver'):       # zips and loose copies gone, empty folders pruned
            self.assertFalse((self.root / server / 'DT_server' / 'E').exists())
        for task in tasks:
            self.assertTrue(ct.settled(task, self.path_of)['done'])
        # sending again: everything is in main now → each sample says it is complete, nothing is made
        text, events = self.run_job(samples='S2')
        self.assertEqual(events, [{'sample': 'S2', 'mode': 'complete'}])
        self.assertIn('S2: ✔ メイン（QTserver）の analysis にすべてそろっています', text)

    def test_files_mode_sends_only_what_main_lacks(self):
        text, events = self.run_job(send_mode='ファイルのまま')
        self.assertIn('この PC は通りません', text)
        # S1: the 3 B@@ main lacks (not #003 without ANAL, not b #002 main has); S2: only the earlier loose #001
        sync = lambda sample, target: sorted(p.name[-8:] for p in self.folder('QDserver', 'DT_server', sample, target).glob('B@@*'))
        self.assertEqual((sync('S1', 'a'), sync('S1', 'b'), sync('S2', 'a')),
                         (['001.tdms', '002.tdms'], ['001.tdms'], ['001.tdms', '002.tdms']))
        self.assertEqual(sorted(e['sample'] for e in events), ['S1', 'S2'])
        self.assertTrue(all(e['mode'] == 'files' for e in events))
        tasks = [self.task(dict(e, pairs=[p for p in self.pairs if p[0] == e['sample']])) for e in events]
        self.sync()
        for task in tasks:
            self.assertTrue(ct.check(task, self.path_of)['done'])
            self.assertEqual(ct.finish(task, ct.plan_finish(task, self.path_of), self.path_of, self.root / 'logs')['status'], '完了')
        self.assertEqual(len(list(self.folder('QTserver', 'analysis', 'S2', 'a').iterdir())), 2)

    def test_problem_keeps_the_zip(self):
        _, events = self.run_job()
        task = self.task(events[0])
        self.sync()
        # meanwhile someone put another #001 with a different size into main
        self.write('QTserver', 'analysis', 'S1', 'a', 1, size=5)
        plan = ct.plan_finish(task, self.path_of)
        record = ct.finish(task, plan, self.path_of, self.root / 'logs')
        self.assertEqual((record['status'], len(record['kept'])), ('一部残し', 1))
        self.assertTrue(ct.zip_path(task, 'QTserver', self.path_of).exists())
        self.assertFalse(ct.settled(task, self.path_of)['done'])

    def test_zip_only_for_bnal_selection(self):
        from database.fileops import jobs
        with self.assertRaises(ValueError):
            jobs.validate({**self.data, 'target_anal': True})
        with self.assertRaises(ValueError):
            jobs.validate({**self.data, 'rate_limit': 'abc'})
        self.assertEqual(jobs.validate(self.data)['send_mode'], 'zip')

    def test_rate_limit(self):
        import time
        limit = ct.RateLimit(1)       # 1 MiB/s
        started = time.monotonic()
        limit.take(1024 * 1024)       # within the 0.5 s burst allowance → about 0.5 s
        limit.take(512 * 1024)
        self.assertGreater(time.monotonic() - started, 0.8)
        ct.RateLimit(0).take(10 ** 12)    # no limit: returns at once


if __name__ == '__main__':
    unittest.main()
