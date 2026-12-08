import types
from datetime import datetime

from common import eta, parallelism


def test_recommended_jobs_limited_by_cores_and_memory():
    assert parallelism.recommended_jobs(24, 16, 29.7) == 14     # メモリで制限
    assert parallelism.recommended_jobs(24, 16, 64) == 16       # 物理コアで制限
    assert parallelism.recommended_jobs(4, 2, 8) == 2           # 2つは画面操作用に残す
    assert parallelism.recommended_jobs(2, None, None) == 1
    assert parallelism.recommended_jobs(1, 1, 1) == 1


def test_setting_saved_per_pc_and_auto_removes_it(tmp_path):
    path = tmp_path / '.workbench' / 'ml_parallel.json'
    assert parallelism.load_setting(path) is None
    parallelism.save_setting(6, path)
    assert parallelism.load_setting(path) == 6
    assert parallelism.effective_jobs(path) == 6
    parallelism.save_setting(None, path)
    assert not path.exists()
    path.parent.mkdir(exist_ok=True)
    path.write_text('{"n_jobs": "x"}', encoding='utf-8')
    assert parallelism.load_setting(path) is None


def test_apply_to_module_sets_script_and_pipeline():
    dp = types.SimpleNamespace(N_JOBS=4)
    module = types.SimpleNamespace(N_JOBS=4, dp=dp)
    parallelism.apply_to_module(module, 12)
    assert module.N_JOBS == 12 and dp.N_JOBS == 12


def test_finish_text_formats_time():
    now = datetime(2026, 12, 8, 23, 30)
    assert eta.finish_text(30, now) == '残り1分未満（終了見込み 23:30）'
    assert eta.finish_text(600, now) == '残り約10分（終了見込み 23:40）'
    assert eta.finish_text(3 * 3600, now) == '残り約3時間0分（終了見込み 12/09 02:30）'


def test_fraction_clock_ignores_instant_cache_progress():
    import itertools
    times = itertools.chain([0, 1, 101], itertools.repeat(101))
    clock = eta.FractionClock(clock=lambda: next(times))
    assert clock.update(0.5) is None          # キャッシュで1秒に半分進んだ：除外
    remaining = clock.update(0.6)             # 100秒で0.1進んだ
    assert abs(remaining - 400) < 1e-6        # 残り0.4 → 400秒
    assert clock.label(0.6, '特徴量計算').startswith('終了見込み ')
    assert '残り約7分・特徴量計算' in clock.label(0.6, '特徴量計算')


def test_tag_and_split_round_trip():
    now = datetime(2026, 12, 8, 10, 0)
    label = eta.finish_label(1500, '特徴量計算', now)
    assert label == '終了見込み 10:25（残り約25分・特徴量計算）'
    body, finish = eta.split(eta.tag('ALTNA: バッチ 2/3', label))
    assert (body, finish) == ('ALTNA: バッチ 2/3', label)
    assert eta.split('メッセージだけ') == ('メッセージだけ', '')
    assert eta.tag('x', '') == 'x'


def test_queue_progress_puts_eta_after_short_sample_label():
    import sys
    sys.path.insert(0, 'app_tk')
    from training_queue import sample_label
    assert sample_label(['A', 'B']) == 'A-B'
    assert sample_label([f'S{i}' for i in range(10)]) == 'S0-S1-S2-S3 ほか6件（計10件）'
