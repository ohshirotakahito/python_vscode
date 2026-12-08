"""rme 抽出（イベント前後の固定幅の区間とベースライン特徴量）のテスト。"""
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest

from common import baseline_window as bw
from common import feature_sets, tdms_io

RATE = 10000


def test_window_points_rounds_and_rejects_invalid():
    assert bw.window_points(0.5, RATE) == 5
    assert bw.window_points(1, RATE) == 10
    for value in (0, -1, float('nan'), 0.01):
        with pytest.raises(ValueError):
            bw.window_points(value, RATE)


def test_neighbor_bounds_use_start_order_and_cover_long_events():
    # S Table の並びは開始点順とは限らない。2番目のイベントは長く、3番目を覆う。
    starts = [100, 10, 40, 60]
    ends = [120, 20, 80, 70]
    lo, hi = bw.neighbor_bounds(starts, ends, 200)
    assert list(lo) == [81, 0, 21, 81]  # 60 のイベントは 40〜80 の内側 → 前の区間は取れない
    assert list(hi) == [200, 40, 60, 100]


def _trace():
    # 生データ（*1000 で pA）。区間ベースライン sb=100 pA → 生データでは 0.1
    return np.full(100, 0.1)


def test_isolated_event_uses_real_points_on_both_sides():
    y = _trace()
    y[45:50] = 0.102          # 前の区間（Region BL より +2 pA）
    y[50:61] = 0.5            # イベント本体
    y[61:66] = 0.106          # 後の区間（+6 pA）
    window, feats = bw.event_window(y, 50, 60, 0, 100, 5, sb=100.0, si=400.0, sample_rate_hz=RATE)
    assert len(window) == 5 + 11 + 5
    assert np.allclose(window[:5], 0.102) and np.allclose(window[-5:], 0.106)
    values = dict(zip(bw.BASELINE_COLUMNS, feats))
    assert values['pre_bl_mean'] == pytest.approx(2.0)
    assert values['post_bl_mean'] == pytest.approx(6.0)
    assert values['pre_bl_points'] == 5 and values['post_bl_points'] == 5
    assert values['bl_step'] == pytest.approx(4.0)
    assert values['bl_step_ratio'] == pytest.approx(0.01)
    assert values['pre_bl_std'] == pytest.approx(0.0, abs=1e-9)


def test_short_side_is_filled_with_mean_of_available_points_away_from_event():
    y = _trace()
    y[48] = 0.104
    y[49] = 0.108
    # 直前のイベントが位置47で終わる → 前の区間は 48, 49 の2点だけ
    window, feats = bw.event_window(y, 50, 60, 48, 100, 5, sb=100.0, si=400.0, sample_rate_hz=RATE)
    assert np.allclose(window[:5], [0.106, 0.106, 0.106, 0.104, 0.108])
    values = dict(zip(bw.BASELINE_COLUMNS, feats))
    assert values['pre_bl_points'] == 2
    assert values['pre_bl_mean'] == pytest.approx(6.0)
    # 2点（0.1 ms 間隔）で +4 pA → 40 pA/ms
    assert values['pre_bl_slope'] == pytest.approx(40.0)
    assert values['pre_bl_std'] == pytest.approx(2.0)


def test_no_available_points_fall_back_to_region_baseline():
    y = _trace()
    # 前は隣のイベントに接し、後はファイル末尾
    window, feats = bw.event_window(y, 50, 99, 50, 100, 5, sb=120.0, si=400.0, sample_rate_hz=RATE)
    assert np.allclose(window[:5], 0.12) and np.allclose(window[-5:], 0.12)
    values = dict(zip(bw.BASELINE_COLUMNS, feats))
    assert values['pre_bl_points'] == 0 and values['post_bl_points'] == 0
    assert values['pre_bl_mean'] == 0 and values['bl_step'] == 0


def test_too_short_core_gives_empty_window():
    window, feats = bw.event_window(_trace(), 50, 50, 0, 100, 5, sb=100.0, si=1.0, sample_rate_hz=RATE)
    assert len(window) == 0 and feats == [0.0] * len(bw.BASELINE_COLUMNS)


def _fake_tdms(y, starts_s, ends_s):
    column = lambda values: SimpleNamespace(raw_data=np.asarray(values))
    n = len(starts_s)
    durations_ms = [(e - s) * 1000 for s, e in zip(starts_s, ends_s)]
    return {
        'Data': {'Ch1': column(y)},
        'AR Table': {'Filename': column(['S1 D_001']), 'Distance (nm)': column([0.5]),
                     'Ex ID': column(['AN#3-0001'])},
        'S Table': {'S Peak Position [s]': column(starts_s), 'Signal [pA]': column([400.0] * n),
                    'Region BL [pA]': column([100.0] * n), 'Region STD [pA]': column([1.0] * n),
                    'Signal S [s]': column(starts_s), 'Signal E (s)': column(ends_s),
                    'S TL [ms]': column(durations_ms), 'S DL [s]': column([0.0] * n)},
    }


def test_apick_with_window_adds_baseline_columns_and_skips_short_neighbors():
    y = np.full(400, 0.1)
    # イベントA（20点）・短いイベントB（5点・特徴量は作らないが隣として扱う）・イベントC（20点）
    fake = _fake_tdms(y, [0.0100, 0.0132, 0.0140], [0.0120, 0.0137, 0.0160])
    with patch.object(tdms_io.nptdms, 'TdmsFile', return_value=fake):
        rows, long_rows, next_id = tdms_io.apick('x.tdms', 'S1', window_points=5)
        plain_rows, plain_long, _ = tdms_io.apick('x.tdms', 'S1')
    assert next_id == 2
    assert len(rows[0]) == len(tdms_io.META_COLUMNS) + 12 + len(bw.BASELINE_COLUMNS)
    assert len(plain_rows[0]) == len(tdms_io.META_COLUMNS) + 12  # rmc は従来どおり
    values = [dict(zip(bw.BASELINE_COLUMNS, row[-len(bw.BASELINE_COLUMNS):])) for row in rows]
    # A の後ろ（121〜131）は B（132〜）に接するまでの 5 点が取れる。C の前は B の終わり（137）の次から 2 点。
    assert values[0]['post_bl_points'] == 5
    assert values[1]['pre_bl_points'] == 2
    counts = {}
    for row in long_rows:
        counts[row['id']] = counts.get(row['id'], 0) + 1
    assert counts == {0: 5 + 21 + 5, 1: 5 + 21 + 5}


def test_use_feature_set_switches_waveform_modules_only():
    dp = ModuleType('fake_dp')
    module = ModuleType('fake_train')
    module.FEATURE_SET, module.ALGORITHM, module.dp = 'rmc', 'xgboost', dp
    module.DATA_ROOT = module.CACHE_DIR = module.OUTPUT_DIR = None
    module.META_FEATURE_COLUMNS = feature_sets.meta_feature_columns('rmc')
    with patch('common.paths.feature_dir', side_effect=lambda s: f'features/{s}'), \
            patch('common.paths.cache_dir', side_effect=lambda s: f'cache/{s}'), \
            patch('common.paths.algorithm_base_dir', side_effect=lambda s, a: f'results/{s}/{a}'):
        feature_sets.use_feature_set(module, 'rme')
        assert (module.FEATURE_SET, module.DATA_ROOT, dp.DATA_ROOT, dp.CACHE_DIR, module.OUTPUT_DIR) == (
            'rme', 'features/rme', 'features/rme', 'cache/rme', 'results/rme/xgboost')
        assert module.META_FEATURE_COLUMNS[-len(bw.BASELINE_COLUMNS):] == bw.BASELINE_COLUMNS
        feature_sets.use_feature_set(module, 'rmc')
        assert module.FEATURE_SET == 'rmc' and module.META_FEATURE_COLUMNS == feature_sets.meta_feature_columns('rmc')
    rmb = SimpleNamespace(FEATURE_SET='rmb', __name__='rmb_module')
    assert feature_sets.use_feature_set(rmb, 'rmb') is rmb
    with pytest.raises(ValueError):
        feature_sets.use_feature_set(rmb, 'rme')
    plain = SimpleNamespace()
    assert feature_sets.use_feature_set(plain, 'rme') is plain


def test_versioned_training_follows_switched_feature_set():
    from common.feature_store import versioned_training
    namespace = {'FEATURE_SET': 'rme', 'DATA_ROOT': None}
    exec('def run(smns):\n    return "done"', namespace)
    wrapped = versioned_training('rmc')(namespace['run'])
    seen = []
    with patch('common.feature_store.resolve_version',
               side_effect=lambda fs, sample, *a, **k: seen.append(fs) or {'directory': '.'}), \
            patch('common.paths.feature_dir', side_effect=lambda s: __import__('pathlib').Path(s)):
        assert wrapped(['A']) == 'done'
    assert seen == ['rme']
