import queue
import threading
import time
from types import SimpleNamespace
from unittest import TestCase, mock

import app


class RunJobsTests(TestCase):
    def test_memory_limits(self):
        gib = 1024**3
        for available, paused, workers in [(2*gib-1, True, 1), (2*gib, False, 1),
                                           (4*gib-1, False, 1), (4*gib, False, 2)]:
            with self.subTest(available=available), mock.patch.object(
                    app, 'available_windows_memory', return_value=available):
                self.assertEqual(app.windows_memory_low(), paused)
                self.assertEqual(app.load_workers(), workers)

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

    def test_memory_pressure_interrupts_read_without_reporting_an_error(self):
        pressure = threading.Event()
        pause = threading.Event()
        panel = SimpleNamespace(queue=queue.Queue(), cancel_flag=threading.Event())
        entry = SimpleNamespace(sample='S', target='t')
        occurrence = SimpleNamespace(group='G')

        def fake_load(entry, occurrence, *, offline, progress, cancel):
            pressure.set()
            cancel()
            self.fail('The current read should stop before processing the next file')

        with mock.patch.object(app, 'windows_memory_low', pressure.is_set), \
             mock.patch.object(app.src, 'load_target', fake_load):
            app.LoadPanel.run_jobs(panel, [(entry, occurrence)], False, pause)

        self.assertTrue(pause.is_set())
        self.assertEqual([item[0] for item in panel.queue.queue], ['progress', 'done'])


class EstimateTests(TestCase):
    def test_remaining_time_and_finish_clock(self):
        from datetime import datetime
        now = datetime(2026, 12, 5, 14, 0)
        self.assertEqual(app.estimate_remaining(60, 100, 400, now), ' 残り 約3分・14:03ごろ終了')
        self.assertEqual(app.estimate_remaining(10, 50, 100, now), ' 残り 約10秒・14:00ごろ終了')
        self.assertEqual(app.estimate_remaining(3590, 1, 3, now), ' 残り 約2時間0分・15:59ごろ終了')
        self.assertEqual(app.estimate_remaining(1, 1, 10, now), '')     # 始めたばかりは出さない
        self.assertEqual(app.estimate_remaining(60, 10, 10, now), '')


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
