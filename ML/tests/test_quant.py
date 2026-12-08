import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common import dtw, quant, training_core


def _shapes(n_per_class, length=32, seed=0):
    """2クラス：山が1つの波形と、山が2つの波形（位置をずらし雑音を足す）。"""
    rng = np.random.default_rng(seed)
    t = np.linspace(0, 1, length)
    X, y = [], []
    for cls in (0, 1):
        for _ in range(n_per_class):
            shift = rng.uniform(-0.1, 0.1)
            if cls == 0:
                wave = np.exp(-((t - 0.5 - shift) / 0.12) ** 2)
            else:
                wave = np.exp(-((t - 0.3 - shift) / 0.07) ** 2) + np.exp(-((t - 0.7 - shift) / 0.07) ** 2)
            X.append(wave + rng.normal(0, 0.05, length))
            y.append(cls)
    return np.array(X), np.array(y)


def test_intervals_cover_halves_quarters_and_shifted_windows():
    assert quant.make_intervals(8, 3) == [(0, 8), (0, 4), (4, 8), (2, 6),
                                          (0, 2), (2, 4), (4, 6), (6, 8), (1, 3), (3, 5), (5, 7)]
    # 段数は波形の長さで頭打ちになる（長さ4なら 1, 2, 4 等分まで）
    assert max(b - a for a, b in quant.make_intervals(4, 10)) == 4
    assert min(b - a for a, b in quant.make_intervals(4, 10)) == 1


def test_representations_match_definitions():
    X = np.array([[0., 1., 4., 9., 16., 25.]])
    reps = quant.representations(X)
    assert np.allclose(reps['wave'], X)
    assert np.allclose(reps['diff2'], [[2, 2, 2, 2]])
    assert np.allclose(reps['fft'], np.abs(np.fft.rfft(X)))
    diff = np.diff(X[0])                                  # 1, 3, 5, 7, 9
    padded = np.r_[diff[0], diff[0], diff, diff[-1], diff[-1]]
    expected = [padded[i:i + 5].mean() for i in range(len(diff))]
    assert np.allclose(reps['diff1'], [expected])


def test_quantiles_alternate_mean_subtraction():
    values = np.array([[1., 2., 3., 4., 5., 6., 7., 8., 9.]])
    got = quant._interval_quantiles(values, 4)            # 1 + 8//4 = 3 個
    assert np.allclose(got, [[1, 5 - 5, 9]])
    assert np.allclose(quant._interval_quantiles(values[:, :3], 4), [[2]])   # 1個なら中央値
    assert np.allclose(quant._interval_quantiles(values[:, :1], 4), [[1]])   # 1点ならそのまま


def test_transform_matches_feature_names_and_is_row_independent(monkeypatch):
    X, _ = _shapes(5, length=40)
    columns, origins = quant.feature_names(40)
    features = quant.transform(X)
    assert features.shape == (len(X), len(columns)) == (len(X), len(origins))
    assert features.dtype == np.float32
    assert {origin[0] for origin in origins} == set(quant.REPRESENTATIONS)
    # 1行ずつ変換しても、まとめて（分割して）変換しても同じ＝他のイベントに依存しない
    monkeypatch.setattr(quant, 'CHUNK_ROWS', 3)
    assert np.allclose(quant.transform(X), features)
    assert np.allclose(quant.transform(X[4:5]), features[4:5])


def test_replace_waveforms_swaps_columns_and_keeps_metadata():
    X, y = _shapes(4, length=16)
    waves = dtw.waveform_columns(16)
    dnf = pd.DataFrame(X, columns=waves, index=[f'e{i}' for i in range(len(X))])
    dnf['sample'] = np.where(y == 0, 'A', 'B')
    out, columns = quant.replace_waveforms(dnf, waves, {'length': 16})
    assert not set(waves) & set(out.columns)
    assert list(out.index) == list(dnf.index) and list(out['sample']) == list(dnf['sample'])
    assert columns == quant.feature_names(16)[0] and all(c.startswith(quant.COLUMN_PREFIX) for c in columns)


def test_params_are_validated():
    assert quant.validate_params(None) == quant.DEFAULT_PARAMS
    for bad in ({'length': 4}, {'depth': 0}, {'div': 0}, {'n_estimators': 0}, {'max_features': 0},
                {'normalize': 'x'}, {'unknown': 1}):
        with pytest.raises(ValueError):
            quant.validate_params(bad)
    training_core.reset()
    try:
        with pytest.raises(ValueError):
            training_core.configure(quant={'depth': 99})
        training_core.configure(quant={'n_estimators': 50})
        assert training_core.current_settings()['quant']['n_estimators'] == 50
    finally:
        training_core.reset()


def test_training_core_runs_quant_with_extratrees_and_ignores_feature_selection():
    X, y = _shapes(40, length=32, seed=6)
    waves = dtw.waveform_columns(32)
    dnf = pd.DataFrame(X, columns=waves, index=[f'e{i}' for i in range(len(X))])
    dnf['sample'] = np.where(y == 0, 'A', 'B')
    dnf, columns = quant.replace_waveforms(dnf, waves, {'length': 32})
    training_core.reset()
    try:
        training_core.configure(quant={'n_estimators': 30}, selected_features=['duration'],
                                n_cv_folds=3, tune=True, n_trials=2, balance='weight')
        split = training_core.make_split(dnf)
        result = training_core.train_classifier(dnf, columns, 'quant', split, n_jobs=2)
    finally:
        training_core.reset()
    from sklearn.ensemble import ExtraTreesClassifier
    assert isinstance(result['clf'], ExtraTreesClassifier)
    assert result['clf'].n_estimators == 30 and result['selected_rounds'] == 30
    assert result['feature_columns'] == columns          # 特徴量の選択は無視する
    assert len(result['tuning']) == 3 and 'max_features' in result['tuning'].columns
    assert result['macro_f1'] > 0.9
