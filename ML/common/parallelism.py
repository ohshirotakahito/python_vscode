# -*- coding: utf-8 -*-
"""tsfresh・学習で同時に使うCPUの数（並列数）を PC ごとに決める。

既定は「自動」：このPCのコア数とメモリから推奨値を計算する。画面で手動の値を
選ぶと、PCごとの設定ファイル（.workbench/ml_parallel.json、git管理外）に保存し、
次回起動時もその値を使う。
"""

import json
import os
from pathlib import Path

SETTINGS_PATH = Path(__file__).resolve().parents[2] / '.workbench' / 'ml_parallel.json'
GB_PER_JOB = 2  # tsfresh の1プロセスが使うメモリの目安（1バッチ2万イベント程度）


def machine_info():
    """(論理プロセッサ数, 物理コア数, メモリGB)。分からない値は None。"""
    logical = os.cpu_count() or 1
    physical, memory_gb = None, None
    try:
        import psutil
        physical = psutil.cpu_count(logical=False)
        memory_gb = psutil.virtual_memory().total / 1024 ** 3
    except Exception:
        pass
    return logical, physical, memory_gb


def recommended_jobs(logical=None, physical=None, memory_gb=None):
    """このPCの推奨並列数。

    物理コア数まで（ハイパースレッドの分は速くなりにくい）、画面操作用に2つ残し、
    メモリ不足にならないよう 1並列あたり GB_PER_JOB GB として上限をかける。
    """
    if logical is None:
        logical, physical, memory_gb = machine_info()
    limits = [physical or max(1, logical // 2), logical - 2]
    if memory_gb:
        limits.append(int(memory_gb // GB_PER_JOB))
    return max(1, min(limits))


def load_setting(path=None):
    """保存された手動の並列数。自動（未保存・読めない・不正）なら None。"""
    try:
        value = json.loads(Path(path or SETTINGS_PATH).read_text(encoding='utf-8')).get('n_jobs')
    except (OSError, ValueError, AttributeError):
        return None
    if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
        return value
    return None


def save_setting(n_jobs, path=None):
    """手動の並列数を保存する。None なら自動に戻す（設定ファイルを消す）。"""
    path = Path(path or SETTINGS_PATH)
    if n_jobs is None:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return
    n_jobs = int(n_jobs)
    if n_jobs < 1:
        raise ValueError('並列数は1以上にしてください。')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({'n_jobs': n_jobs}, indent=2), encoding='utf-8')


def effective_jobs(path=None):
    """実際に使う並列数（手動の保存値、なければ推奨値）。"""
    return load_setting(path) or recommended_jobs()


def apply_to_module(module, n_jobs):
    """学習・予測スクリプトのモジュール定数に並列数を反映する。"""
    n_jobs = int(n_jobs)
    if hasattr(module, 'N_JOBS'):
        module.N_JOBS = n_jobs
    data_pipeline = getattr(module, 'dp', None)
    if data_pipeline is not None and hasattr(data_pipeline, 'N_JOBS'):
        data_pipeline.N_JOBS = n_jobs
