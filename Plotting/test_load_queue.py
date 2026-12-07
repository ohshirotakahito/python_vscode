"""前回の読み込み予定を保存し、起動時に「再開」か「削除して新しく始める」を選ぶ。"""
import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from unittest import mock

import app
import bnal_source as src


def entry(sample, target, *groups):
    return src.TargetEntry('Proj', sample, target, [src.Occurrence(f'\\{g}', g, 3, None) for g in groups])


class LoadQueueFileTest(unittest.TestCase):
    def test_round_trip_and_empty_removes_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'q.json'
            items = [('A', ('Proj', 'S1', 'T1')), ('B', ('Proj', 'S2', 'T2'))]
            app.save_load_queue(items, 'D:/pilot', True, path=path)
            saved = app.read_load_queue(path)
            self.assertEqual(saved['items'], items)
            self.assertEqual(saved['pilot_root'], 'D:/pilot')
            self.assertTrue(saved['offline'])
            app.save_load_queue([], path=path)
            self.assertFalse(path.exists())
            self.assertIsNone(app.read_load_queue(path))

    def test_broken_file_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'q.json'
            path.write_text('{broken', encoding='utf-8')
            self.assertIsNone(app.read_load_queue(path))


class RestoreQueueTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Tk はクラスで1回だけ作る（Windows では作り直しを繰り返すと Tcl の初期化がまれに失敗する）
        cls.tk_root = tk.Tk()
        cls.tk_root.withdraw()

    @classmethod
    def tearDownClass(cls):
        cls.tk_root.destroy()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'q.json'
        self.entries = [entry('S1', 'T1', 'A'), entry('S1', 'T2', 'A', 'B'), entry('S2', 'T3', 'A')]
        patches = [mock.patch.object(app, 'QUEUE_FILE', self.path),
                   mock.patch.object(app.src, 'load_entries', lambda: self.entries),
                   mock.patch.object(app.src, 'cache_info', lambda *a, **k: None),
                   mock.patch.object(app.LoadPanel, 'offer_saved_queue', lambda panel: None)]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.root = tk.Toplevel(self.tk_root)
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.panel = app.App(self.root).load_panel

    def saved(self):
        app.save_load_queue([('B', ('Proj', 'S1', 'T2')), ('A', ('Proj', 'S1', 'T1')),
                             ('A', ('Proj', 'Gone', 'T9'))], offline=True)
        return app.read_load_queue()

    def test_nothing_is_written_before_the_choice(self):
        saved = self.saved()
        self.panel.update_pending_count()
        self.assertEqual(app.read_load_queue(), saved)

    def test_resume_requeues_in_order_and_starts(self):
        saved = self.saved()
        with mock.patch.object(app.LoadPanel, 'start_load') as start, \
             mock.patch.object(app.messagebox, 'showwarning') as warn:
            self.panel.restore_queue(saved, 'resume')
        start.assert_called_once()
        warn.assert_called_once()        # 一覧に無い target は外したと知らせる
        self.assertEqual([occ.group + '/' + e.target for e, occ in self.panel.pending_jobs.values()],
                         ['B/T2', 'A/T1'])
        self.assertTrue(self.panel.offline.get())
        self.assertEqual(app.read_load_queue()['items'], saved['items'][:2])

    def test_keep_requeues_without_starting(self):
        with mock.patch.object(app.LoadPanel, 'start_load') as start:
            self.panel.restore_queue(self.saved(), 'keep')
        start.assert_not_called()
        self.assertEqual(len(self.panel.pending_jobs), 2)

    def test_discard_deletes_saved_queue(self):
        self.panel.restore_queue(self.saved(), 'discard')
        self.assertFalse(self.path.exists())
        self.assertEqual(self.panel.pending_jobs, {})

    def test_queue_changes_are_saved(self):
        self.panel.restore_queue(self.saved(), 'discard')
        e = self.entries[2]
        occ = e.occurrences[0]
        self.panel.enqueue(self.panel.app.ident_for(e, occ), e, occ)
        self.panel.update_pending_count()
        self.assertEqual(app.read_load_queue()['items'], [('A', ('Proj', 'S2', 'T3'))])
        self.panel.clear_pending()
        self.assertFalse(self.path.exists())

    def test_in_flight_batch_is_kept(self):
        self.panel.restore_queue(self.saved(), 'discard')
        e = self.entries[0]
        self.panel.batch_jobs = {'x': (e, e.occurrences[0])}
        self.panel.update_pending_count()
        self.assertEqual(app.read_load_queue()['items'], [('A', ('Proj', 'S1', 'T1'))])
        self.panel.batch_jobs = {}


if __name__ == '__main__':
    unittest.main()
