"""Thread-safe, sequential training jobs with independent settings snapshots."""
import copy
import importlib
import threading
import time
import traceback


class TrainingCancelled(Exception):
    pass


def load_pipeline(name):
    return importlib.import_module(name)


class TrainingQueue:
    def __init__(self):
        self.jobs = []
        self.lock = threading.Lock()
        self.next_id = 1

    def add(self, settings):
        with self.lock:
            job = dict(id=self.next_id, settings=copy.deepcopy(settings), state='待機', detail='')
            self.next_id += 1
            self.jobs.append(job)
            return job['id']

    def rows(self):
        with self.lock:
            return copy.deepcopy(self.jobs)

    def take(self):
        with self.lock:
            for job in self.jobs:
                if job['state'] == '待機':
                    job['state'] = '実行中'
                    return copy.deepcopy(job)

    def finish(self, job_id, state, detail=''):
        with self.lock:
            job = next(job for job in self.jobs if job['id'] == job_id)
            job.update(state=state, detail=detail)

    def remove(self, ids):
        with self.lock:
            self.jobs[:] = [job for job in self.jobs if job['id'] not in ids or job['state'] == '実行中']

    def retry(self, ids):
        with self.lock:
            for job in self.jobs:
                if job['id'] in ids and job['state'] != '実行中':
                    job.update(state='待機', detail='')


def sample_label(samples, limit=4):
    """進捗用のサンプル表示。多いときは先頭だけ出して件数を添える（長すぎて読めなくなるため）。"""
    samples = list(samples)
    if len(samples) <= limit:
        return '-'.join(samples)
    return f"{'-'.join(samples[:limit])} ほか{len(samples) - limit}件（計{len(samples)}件）"


def execute(queue, progress, cancelled):
    results, errors = [], []
    while not cancelled.is_set():
        job = queue.take()
        if job is None:
            break
        settings = job['settings']
        combinations = settings['combinations']
        job_errors = 0
        try:
            module = load_pipeline(settings['pipeline']['module'])
            # rmc 用のスクリプトを rme でも使うため、セットごとに読み込み先を切り替える
            from common.feature_sets import use_feature_set
            use_feature_set(module, settings['pipeline'].get('feature_set'))
            if settings['pipeline']['tsfresh']:
                from common.fc_parameters import fc_parameters_for
                parameters = fc_parameters_for(settings['fc_mode'])
                module.FC_PARAMETERS = parameters
                module.dp.FC_PARAMETERS = parameters
                if hasattr(module, 'FC_PARAMETERS_MODE'):
                    module.FC_PARAMETERS_MODE = settings['fc_mode']
                module.USE_TSFRESH_FEATURE_SELECTION = settings['use_selection']
            from common import parallelism, training_core
            from common import eta
            n_jobs = settings.get('n_jobs') or parallelism.effective_jobs()
            parallelism.apply_to_module(module, n_jobs)
            print(f'[セット{job["id"]}] CPU並列数 {n_jobs}')
            training_core.reset()
            training_core.configure(**settings['training_settings'])
            started = time.monotonic()
            for index, samples in enumerate(combinations):
                run_dir = None

                def remember_run(directory):
                    nonlocal run_dir
                    run_dir = directory

                # 2件目以降は、終わった組み合わせの平均時間から全体の終了見込みを出す
                overall = ''
                if index > 0:
                    elapsed = time.monotonic() - started
                    overall = eta.finish_label(elapsed / index * (len(combinations) - index), '全体')
                phase = dict(clock=None)  # 特徴量計算の後（学習・評価）の見積もり

                def inner(current, total, message='', index=index, samples=samples,
                          overall=overall, phase=phase):
                    if cancelled.is_set():
                        raise TrainingCancelled()
                    within = min(current, total) / max(total, 1)
                    fraction = (index + within) / len(combinations)
                    body, finish = eta.split(message)
                    if finish:
                        phase['clock'] = None   # 特徴量計算中は、その見込みを使う
                    elif within > 0:
                        if phase['clock'] is None:
                            phase['clock'] = eta.FractionClock()
                            phase['clock'].last_fraction = within
                        finish = phase['clock'].label(within, '学習・評価の目安')
                    progress(int(fraction * 1000), 1000, eta.tag(
                        f"セット{job['id']} [{index + 1}/{len(combinations)}] {sample_label(samples)}: {body}",
                        '　'.join(x for x in (finish, overall) if x)))
                try:
                    inner(0, 1, '開始')
                    directory = module.run_analysis(samples, progress_callback=inner,
                        on_run_created=remember_run,
                        feature_versions=settings['feature_versions'], file_filter_rules=settings['file_filter_rules'])
                    results.append((samples, directory))
                except TrainingCancelled:
                    raise
                except Exception as exc:
                    if run_dir is not None and (run_dir / 'classification_report.txt').is_file():
                        results.append((samples, run_dir))
                    errors.append((samples, exc))
                    job_errors += 1
                    traceback.print_exc()
            queue.finish(job['id'], '一部失敗' if job_errors else '完了', f'{len(combinations)-job_errors}/{len(combinations)}件完了')
        except TrainingCancelled:
            queue.finish(job['id'], '中止', '未着手のセットは待機のまま保持')
            break
        except Exception as exc:
            queue.finish(job['id'], '失敗', str(exc))
            errors.append(([f'セット{job["id"]}'], exc))
            print(f'[ERROR] セット{job["id"]}: {exc}')
    return results, errors, cancelled.is_set()
