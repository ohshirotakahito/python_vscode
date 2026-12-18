import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
import core
from shared import ex_info_links

_TRANSFERS = tempfile.TemporaryDirectory()


def setUpModule():
    # unittest discover でも、転送の記録が本番の共有フォルダ（D:\Qstatus）に書かれないようにする
    patcher = patch.object(ex_info_links, 'TRANSFERS', Path(_TRANSFERS.name) / 'Transfers.jsonl')
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)
    unittest.addModuleCleanup(_TRANSFERS.cleanup)


class CopyTest(unittest.TestCase):
    def test_existing_raw_is_preserved_without_verification_on_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            src, dst = root / 'source', root / 'target'
            src.mkdir()
            dst.mkdir()
            source, destination = src / 'data.tdms', dst / 'data.tdms'
            source.write_bytes(b'abc')
            destination.write_bytes(b'abc')
            item = core.Item(source, destination, '', '新規', True, None)
            plan = core.Plan([item], [], src, dst, {})
            with patch.object(core, 'signature', side_effect=AssertionError('raw must not be hashed')):
                core.execute(plan, lambda s: None)
                self.assertEqual(item.execution_status, '既存未検証スキップ')
                destination.write_bytes(b'xyz')
                core.execute(plan, lambda s: None)
                self.assertEqual(item.execution_status, '既存未検証スキップ')
                self.assertEqual(destination.read_bytes(), b'xyz')
                self.assertEqual(item.sha256, '')

    def test_review_prioritizes_preserved_original_name(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            src, dst = root / 'source', root / 'target'
            src.mkdir()
            dst.mkdir()
            source = src / 'original.tdms'
            source.write_bytes(b'abc')
            unrelated = dst / 'unrelated.tdms'
            unrelated.write_bytes(b'xyz')
            existing = dst / 'sample#001 original.tdms'
            existing.write_bytes(b'abc')
            item = core.Item(source, dst / 'new.tdms', '', '新規', False, None)
            with patch.object(core, 'sampled_signature', wraps=core.sampled_signature) as sampled:
                core.review_batch_duplicates([(1, core.Plan([item], [], src, dst, {}), {})])
            self.assertEqual(item.destination, existing)
            self.assertNotIn(unrelated, [call.args[0] for call in sampled.call_args_list])

    def test_review_progress_separates_tdms_and_txt(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            src, dst = root / 'source', root / 'target'
            src.mkdir()
            dst.mkdir()
            items = []
            for name in ('ten.txt', 'ten.tdms', 'hundred.tdms'):
                source = src / name
                source.write_bytes(name.encode())
                items.append(core.Item(source, dst / name, '', '新規', False, None))
            events = []
            core.review_batch_duplicates([(1, core.Plan(items, [], src, dst, {}), {})], lambda *args: events.append(args))
            tdms = [e for e in events if e[0] == 'コピー予定・TDMS照合']
            companions = [e for e in events if e[0] == 'コピー予定・付随ファイル照合（TXT等）']
            self.assertEqual(tdms[-1][1:3], (2, 2))
            self.assertEqual(companions[-1][1:3], (1, 1))

    def test_review_lists_new_skip_and_conflict_without_copying(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            src, dst = root / 'source', root / 'target'
            src.mkdir()
            dst.mkdir()
            (dst / 'renamed.tdms').write_bytes(b'abc')
            (dst / 'conflict.tdms').write_bytes(b'xxx')
            items = []
            for name, content in [('skip.tdms', b'abc'), ('new.tdms', b'new!'), ('conflict.tdms', b'def')]:
                source = src / name
                source.write_bytes(content)
                stat = source.stat()
                items.append(core.Item(source, dst / name, '', '新規', False, (stat.st_size, stat.st_mtime_ns)))
            plan = core.Plan(items, [], src, dst, {})
            jobs = [(1, plan, {})]
            self.assertIs(core.review_batch_duplicates(jobs), jobs)
            self.assertEqual([i.status for i in items], ['内容重複スキップ', '新規', '競合'])
            self.assertEqual(items[0].destination, dst / 'renamed.tdms')
            self.assertFalse((dst / 'skip.tdms').exists())
            self.assertFalse((dst / 'new.tdms').exists())

    def test_renamed_content_duplicate_is_reused(self):
        for same in (True, False):
            with self.subTest(same=same), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                src, dst = root / 'source', root / 'target'
                src.mkdir()
                dst.mkdir()
                source, existing, planned = src / 'new.tdms', dst / 'old.tdms', dst / 'new.tdms'
                source.write_bytes(b'abc')
                existing.write_bytes(b'abc' if same else b'xyz')
                stat = source.stat()
                item = core.Item(source, planned, '', '新規', False, (stat.st_size, stat.st_mtime_ns))
                plan = core.Plan([item], [], src, dst, {})
                core.execute(plan, lambda s: None)
                self.assertEqual(planned.exists(), not same)
                self.assertEqual(item.destination, existing if same else planned)
                self.assertEqual(existing.read_bytes(), b'abc' if same else b'xyz')

    def test_new_copy_hashes_during_copy_existing_reads_once(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            src = root/'source'
            src.mkdir()
            source = src/'D_test.txt'
            source.write_bytes(b'test content')
            dst = root/'target'/'D_test.txt'
            stat = source.stat()
            item = core.Item(source, dst, '', '新規', False, (stat.st_size, stat.st_mtime_ns))
            p = core.Plan([item], [], src, root/'target', {})
            with patch.object(core, 'signature', wraps=core.signature) as hashed:
                core.execute(p, lambda s: None)
                paths = [call.args[0] for call in hashed.call_args_list]
                self.assertEqual(len(paths), 1)
                self.assertEqual(paths[0].suffix, '.partial')
            self.assertEqual(dst.read_bytes(), source.read_bytes())
            self.assertEqual(item.sha256, core.digest(source))
            with patch.object(core, 'signature', wraps=core.signature) as hashed:
                core.execute(p, lambda s: None)
                self.assertEqual([call.args[0] for call in hashed.call_args_list], [source, dst])

    def test_failed_postcopy_verification_does_not_publish(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            src = root/'source'
            src.mkdir()
            source = src/'D_test.txt'
            source.write_bytes(b'test')
            dst = root/'target'/'D_test.txt'
            p = core.Plan([core.Item(source, dst, '', '新規')], [], src, root/'target', {})
            with patch.object(core, 'signature', return_value='incorrect'):
                with self.assertRaises(ValueError):
                    core.execute(p, lambda s: None)
            self.assertFalse(dst.exists())
            self.assertEqual(list(dst.parent.glob('*.partial')), [])

    def test_pair_raw_duplicate_restore_conflict(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            src, dst = root/'20260731_1739_test', root/'analysis'/'Sakano_00'/'OXT'
            for folder in [src/'EXSV'/'T', src/'EXZSV', src/'empty', dst/'OXT_10k_Sample'/'T', dst/'OXT_100k_Sample']:
                folder.mkdir(parents=True)
            for n in (10,2):
                (src/'EXSV'/f'D_EXSV#{n}.txt').write_text(f'txt{n}')
                (src/'EXSV'/'T'/f'D_EXSV#{n}.tdms').write_text(f'tdms{n}')
            (src/'EXZSV'/'Z_EXZSV#1.tdms').write_text('100k')
            for prefix in ('PM_', 'PML_', 'R_'):
                (src/'EXSV'/f'{prefix}EXSV#1.txt').write_text('auxiliary')
            (src/'EXSV'/'T'/'PM_only.tdms').write_text('auxiliary tdms')
            updates = []
            p = core.plan(src,dst,'OXT','Sample', progress=lambda *args: updates.append(args), verify=True)
            self.assertEqual(updates[-1][1:3], (len(p.items), len(p.items)))
            self.assertTrue(any('MiB' in event[3] for event in updates))
            self.assertFalse((dst/'raw data').exists())
            self.assertEqual(p.warnings, [])
            analysis_items = [i for i in p.items if 'raw data' not in i.destination.parts]
            self.assertEqual(len(analysis_items), 5)
            self.assertTrue(any(i.source.name == 'Z_EXZSV#1.tdms' for i in analysis_items))
            auxiliary = [i for i in p.items if i.source.name.startswith(('PM_', 'PML_', 'R_'))]
            self.assertEqual(len(auxiliary), 4)
            self.assertTrue(all('raw data' in i.destination.parts for i in auxiliary))
            self.assertTrue(any(i.destination.name=='OXT_10k_Sample#001 D_EXSV#2.txt' for i in p.items))
            updates.clear()
            core.execute(p, lambda s: None, progress=lambda *args: updates.append(args))
            self.assertEqual(updates[-1][1:3], (len(p.items), len(p.items)))
            self.assertTrue(any(event[0] == 'ファイルコピー' for event in updates))
            self.assertTrue((dst/'raw data'/src.name/'empty').is_dir())
            self.assertTrue(all(i.status==('既存（内容未検証）' if i.raw else 'コピー済み') for i in core.plan(src,dst,'OXT','Sample', verify=True).items))
            missing = dst/'OXT_10k_Sample'/'T'/'OXT_10k_Sample#001 D_EXSV#2.tdms'
            missing.unlink()
            retry = core.plan(src,dst,'OXT','Sample')
            self.assertEqual([i.destination for i in retry.items if i.status=='新規'], [missing])
            core.execute(retry, lambda s: None)
            missing.write_text('conflict')
            with self.assertRaises(ValueError):
                core.execute(core.plan(src,dst,'OXT','Sample'), lambda s: None)

    def test_history_merge(self):
        with tempfile.TemporaryDirectory() as directory:
            old, new = Path(directory)/'old.csv', Path(directory)/'new.csv'
            row = ['2026/09/28_10:42'] + ['x']*16
            core.write_csv(old, ['']*17, [row,row])
            core.write_csv(new, core.HEADERS, [row])
            self.assertEqual(len(core.history(old,new)), 1)

    def test_batch_fast_preview_numbering_and_execution(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root/'analysis'/'OXT'
            for rate in ('10k', '100k'):
                (target/f'OXT_{rate}_Sample').mkdir(parents=True)
            (target/'OXT_10k_Sample'/'T').mkdir()
            sources = []
            for name in ('20260731_1739_A', '20260801_1739_B'):
                src = root/name
                (src/'EXSV'/'T').mkdir(parents=True)
                (src/'EXZSV').mkdir()
                (src/'EXSV'/f'D_{name}.txt').write_text('txt')
                (src/'EXSV'/'T'/f'D_{name}.tdms').write_text('tdms')
                sources.append(src)
            legacy, local = root/'legacy.csv', root/'logs'/'history.csv'
            core.write_csv(legacy, ['']*17, [])
            context = dict(uploader='SS', machine='AXN3', selection='Recent_Data', kind='Sample')
            specs = [dict(sources=[src], target=target, context=context, legacy=legacy, local=local) for src in sources]
            with patch.object(core, 'signature', side_effect=AssertionError('preview must not hash')):
                jobs = core.plan_batch(specs)
            self.assertEqual([p.numbers['10k'] for _,p,_ in jobs], [[1],[2]])
            self.assertFalse(local.exists())
            states = []
            results = core.execute_batch(jobs, lambda s: None, on_state=lambda *s: states.append(s))
            self.assertEqual([r[3] for r in results], ['完了','完了'])
            self.assertEqual(states, [(1, 1, 'コピー中'), (1, 1, '完了'), (2, 2, 'コピー中'), (2, 2, '完了')])
            self.assertEqual(len(core.history(legacy, local)), 2)
            for row in core.history(legacy, local):
                self.assertEqual((row[1], row[5]), ('SS', 'SS'))
            # the new record keeps the destination's share (root) as well, which the 17 columns lack
            transfers = [t for t in ex_info_links.load_transfers() if t.source in {s.name for s in sources}]
            self.assertEqual([(t.machine, t.root, t.experiment, t.sample, t.kind, t.planned) for t in transfers],
                             [('AXN3', str(root), 'analysis', 'OXT', 'Sample', None)] * 2)
            with self.assertRaises(ValueError):
                core.plan_batch([specs[0], specs[0]])
            # Existing equal-sized but different content is detected only on execution.
            saved = next((target/'OXT_10k_Sample').glob('*001*.txt'))
            saved.write_text('BAD')
            jobs = core.plan_batch(specs)
            self.assertFalse(any(i.status=='競合' for _,p,_ in jobs for i in p.items))
            states = []
            results = core.execute_batch(jobs, lambda s: None, on_state=lambda *s: states.append(s))
            self.assertEqual([r[3] for r in results], ['失敗（以降停止）','未実行'])
            self.assertEqual(states, [(1, 1, 'コピー中'), (1, 1, '失敗（以降停止）'), (2, 2, '未実行')])
            self.assertEqual(saved.read_text(), 'BAD')
            other = root/'other'/'OXT'
            for sub in ('OXT_10k_Sample/T', 'OXT_100k_Sample'):
                (other/sub).mkdir(parents=True)
            second_destination = dict(specs[0], target=other)
            jobs = core.plan_batch([specs[0], second_destination])
            self.assertEqual(jobs[1][1].numbers['10k'], [1])
            self.assertEqual(core.execute_batch([jobs[1]], lambda s: None)[0][3], '完了')
            # a source moved away after listing names the set and the missing folder
            moved = dict(specs[1], sources=[root/'moved_away'])
            with self.assertRaisesRegex(ValueError, r'セット 2: コピー元の測定フォルダが見つかりません: .*moved_away'):
                core.plan_batch([specs[0], moved])

    def test_raw_files_are_not_hashed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            src, dst = root/'source', root/'analysis'/'OXT'
            for folder in [src/'EXSV'/'T', src/'EXZSV', dst/'OXT_10k_Sample'/'T', dst/'OXT_100k_Sample']:
                folder.mkdir(parents=True)
            (src/'notes.txt').write_text('raw only')
            with patch.object(core, 'signature', side_effect=AssertionError('raw must not be hashed')):
                p = core.plan(src, dst, 'OXT', 'Sample')
                self.assertEqual(p.items[0].sha256, '')
                core.execute(p, lambda s: None)
                saved = dst/'raw data'/'source'/'notes.txt'
                self.assertEqual(saved.read_text(), 'raw only')
                self.assertEqual(p.items[0].execution_status, 'コピー完了')
                saved.write_text('different existing content')
                p = core.plan(src, dst, 'OXT', 'Sample')
                self.assertEqual(p.items[0].status, '既存（内容未検証）')
                core.execute(p, lambda s: None)
                self.assertEqual(saved.read_text(), 'different existing content')
                self.assertEqual(p.items[0].execution_status, '既存未検証スキップ')
                self.assertEqual(p.items[0].sha256, '')
                self.assertFalse(list(saved.parent.glob('*.partial')))

    def test_source_change_and_missing_pair(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            src, dst = root/'source', root/'analysis'/'OXT'
            for folder in [src/'EXSV'/'T', src/'EXZSV', dst/'OXT_10k_Sample'/'T', dst/'OXT_100k_Sample']:
                folder.mkdir(parents=True)
            f = src/'EXSV'/'D_EXSV#1.txt'
            f.write_text('one')
            p = core.plan(src,dst,'OXT','Sample')
            self.assertTrue(p.warnings)
            self.assertEqual(len(p.items), 1)  # raw only
            (src/'EXSV'/'T'/'D_EXSV#1.tdms').write_text('pair')
            p = core.plan(src,dst,'OXT','Sample')
            f.write_text('changed')
            with self.assertRaises(ValueError):
                core.execute(p, lambda s: None)
            self.assertFalse((dst/'raw data').exists())


if __name__ == '__main__':
    unittest.main()
