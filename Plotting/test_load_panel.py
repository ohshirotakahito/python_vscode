import queue
import threading
import time
from types import SimpleNamespace
from unittest import TestCase, mock

import app


class RunJobsTests(TestCase):
    def run_jobs(self, delays, fail=()):
        """delays[i] 秒かかる target を読む。結果の順番と同時に動いた数を返す"""
        lock = threading.Lock()
        running = peak = 0

        def fake_load(entry, occ, offline=False, progress=None, cancel=None):
            nonlocal running, peak
            with lock:
                running += 1
                peak = max(peak, running)
            progress(1, 1, 'f.tdms')
            time.sleep(delays[entry.index])
            with lock:
                running -= 1
            if entry.index in fail:
                raise OSError('unreachable')
            return SimpleNamespace(index=entry.index)

        jobs = [(SimpleNamespace(index=i, sample='S', target=f't{i}'), SimpleNamespace(group='G'))
                for i in range(len(delays))]
        panel = SimpleNamespace(queue=queue.Queue(), cancel_flag=threading.Event())
        with mock.patch.object(app.src, 'load_target', fake_load):
            app.LoadPanel.run_jobs(panel, jobs, False)
        items = []
        while not panel.queue.empty():
            items.append(panel.queue.get())
        return items, peak

    def test_loads_in_parallel_but_reports_in_selected_order(self):
        delays = [0.15, 0.01, 0.05, 0.01, 0.1, 0.01, 0.01, 0.01]
        started = time.perf_counter()
        items, peak = self.run_jobs(delays, fail={3})
        self.assertLess(time.perf_counter() - started, sum(delays))
        self.assertGreater(peak, 1)
        self.assertLessEqual(peak, app.LOAD_WORKERS)
        order = [a.index if kind == 'result' else int(a.split('t')[-1].split(':')[0])
                 for kind, a, _ in items if kind in ('result', 'error')]
        self.assertEqual(order, list(range(len(delays))))
        self.assertEqual([kind for kind, _, _ in items if kind == 'error'], ['error'])
        bar = [a for kind, a, _ in items if kind == 'progress' and a is not None]
        self.assertEqual(bar, list(range(1, len(delays) + 1)))
        self.assertEqual(items[-1][0], 'done')


class BatchRefreshTests(TestCase):
    def test_add_datasets_refreshes_tabs_once(self):
        calls = []
        panel = SimpleNamespace(refresh_list=lambda: calls.append('refresh'))
        fake = SimpleNamespace(datasets={}, load_panel=SimpleNamespace(show_dataset=lambda ident, r: calls.append(ident)),
                               plot_panel=panel, assembly_panel=panel, modification_panel=panel,
                               ident=lambda r: r.name)
        fake.refresh_lists = lambda: app.App.refresh_lists(fake)
        app.App.add_datasets(fake, [SimpleNamespace(name=f'd{i}') for i in range(5)])
        self.assertEqual(calls.count('refresh'), 3)
        self.assertEqual(list(fake.datasets), [f'd{i}' for i in range(5)])
