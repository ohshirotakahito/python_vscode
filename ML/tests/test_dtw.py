import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common import dtw, training_core


def _naive_dtw(a, b, radius):
    n = len(a)
    cost = np.full((n + 1, n + 1), np.inf)
    cost[0, 0] = 0
    for i in range(1, n + 1):
        for j in range(max(1, i - radius), min(n, i + radius) + 1):
            cost[i, j] = (a[i - 1] - b[j - 1]) ** 2 + min(cost[i - 1, j - 1], cost[i - 1, j], cost[i, j - 1])
    return np.sqrt(cost[n, n])


def _shapes(n_per_class, length=32, seed=0):
    """2クラス：山が1つの波形と、山が2つの波形（位置と速さをずらす）。"""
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


def test_distance_matches_naive_dynamic_programming():
    rng = np.random.default_rng(1)
    for window in (0.0, 0.1, 0.3, 1.0):
        a, b = rng.normal(size=20), rng.normal(size=20)
        radius = dtw.window_radius(20, window)
        assert dtw.dtw_distance(a, b, window) == pytest.approx(_naive_dtw(a, b, radius))
    assert dtw.dtw_distance(a, a, 0.1) == 0


def test_kneighbors_match_brute_force_despite_pruning():
    X, y = _shapes(20, seed=2)
    model = dtw.KnnDtwClassifier(k=5, window=0.2, n_prototypes=1000).fit(X, y)
    queries, _ = _shapes(5, seed=3)
    index, distance = model.kneighbors(queries)
    for q, query in enumerate(queries):
        brute = np.array([_naive_dtw(query, p, model.radius_) for p in model.prototypes_])
        assert np.allclose(np.sort(brute)[:5], distance[q])
        assert np.allclose(brute[index[q]], distance[q])


def test_classifier_separates_shapes_and_balances_prototypes():
    X, y = _shapes(60, seed=4)
    model = dtw.KnnDtwClassifier(k=3, window=0.2, n_prototypes=25, random_state=0, n_jobs=2).fit(X, y)
    assert np.bincount(model.prototype_labels_).tolist() == [25, 25]
    test_X, test_y = _shapes(20, seed=5)
    proba = model.predict_proba(test_X)
    assert proba.shape == (40, 2) and np.allclose(proba.sum(axis=1), 1)
    assert (proba.argmax(axis=1) == test_y).mean() > 0.95


def test_long_format_is_resampled_per_event_in_time_order():
    long_df = pd.DataFrame({'id': ['s__1'] * 3 + ['s__0'] * 2,
                            'time': [2, 0, 1, 1, 0], 'value': [4., 0., 2., 3., 1.]})
    matrix = dtw.long_to_matrix(long_df, 5)
    assert list(matrix.index) == ['s__0', 's__1']
    assert list(matrix.columns) == dtw.waveform_columns(5)
    assert np.allclose(matrix.loc['s__0'], [1, 1.5, 2, 2.5, 3])
    assert np.allclose(matrix.loc['s__1'], [0, 1, 2, 3, 4])
    z = dtw.normalize(np.array([[1., 2., 3.]]), 'znorm')
    assert np.allclose(z.mean(), 0) and np.allclose(z.std(), 1)
    assert np.allclose(dtw.normalize(np.array([[1., -4.]]), 'peak'), [[0.25, -1]])


def test_params_are_validated():
    assert dtw.validate_params(None) == dtw.DEFAULT_PARAMS
    for bad in ({'k': 0}, {'window': 1.5}, {'length': 4}, {'normalize': 'x'}, {'unknown': 1}):
        with pytest.raises(ValueError):
            dtw.validate_params(bad)


def test_training_core_runs_knn_dtw_without_scaling_or_feature_selection():
    X, y = _shapes(40, seed=6)
    columns = dtw.waveform_columns(X.shape[1])
    dnf = pd.DataFrame(X, columns=columns, index=[f'e{i}' for i in range(len(X))])
    dnf['sample'] = np.where(y == 0, 'A', 'B')
    training_core.reset()
    try:
        training_core.configure(dtw={'k': 1, 'window': 0.2, 'n_prototypes': 20},
                                selected_features=['duration'], n_cv_folds=3, tune=True, n_trials=2)
        split = training_core.make_split(dnf)
        result = training_core.train_classifier(dnf, columns, 'knn_dtw', split, n_jobs=2)
    finally:
        training_core.reset()
    assert result['feature_columns'] == columns          # 特徴量の選択は無視する
    assert np.allclose(result['X_test'], dnf[columns].iloc[split['test']].to_numpy())  # 標準化しない
    assert len(result['tuning']) == 3 and 'k' in result['tuning'].columns
    assert result['macro_f1'] > 0.9


def test_distance_features_exclude_self_for_prototype_rows():
    X, y = _shapes(10, seed=7)
    model = dtw.DistanceFeatures(k=3, window=0.2, n_prototypes=4, random_state=0).fit(X, y)
    fit = model.transform_fit()
    assert fit.shape == (20, 4)  # 2クラス × (最小・近い順3本の平均)
    assert np.all(fit > 0)       # 代表に選ばれた行も自分との距離0を使わない
    for cls, (prototypes, _, _, rows) in enumerate(model.groups_):
        for local, row in enumerate(rows):
            others = [p for i, p in enumerate(prototypes) if i != local]
            expected = min(_naive_dtw(X[row], p, model.radius_) for p in others)
            assert fit[row, 2 * cls] == pytest.approx(expected)
    # 新しいデータとして渡した波形は自分を除かない（代表と同じ波形なら距離0）
    row = int(model.groups_[0][3][0])
    assert model.transform(X[[row]])[0, 0] == 0


def test_training_core_adds_dtw_distance_columns_only_when_requested():
    X, y = _shapes(40, seed=8)
    columns = dtw.waveform_columns(X.shape[1])
    dnf = pd.DataFrame(X, columns=columns, index=[f'e{i}' for i in range(len(X))])
    dnf['sample'] = np.where(y == 0, 'A', 'B')
    dnf['noise'] = np.random.default_rng(0).normal(size=len(dnf))   # 区別に役立たない既存特徴量
    training_core.reset()
    try:
        training_core.configure(dtw={'k': 3, 'window': 0.2, 'n_prototypes': 15}, dtw_features=True, n_cv_folds=3)
        split = training_core.make_split(dnf)
        plain = training_core.train_classifier(dnf, ['noise'], 'randomforest', split, n_jobs=2,
                                               dtw_features=False)
        with_dtw = training_core.train_classifier(dnf, ['noise'], 'randomforest', split, n_jobs=2)
    finally:
        training_core.reset()
    assert plain['feature_columns'] == ['noise'] and not plain['dtw_features']
    assert with_dtw['dtw_features']
    assert with_dtw['feature_columns'] == ['noise', 'dtw_min_A', 'dtw_mean3_A', 'dtw_min_B', 'dtw_mean3_B']
    assert with_dtw['X_test'].shape[1] == 5
    assert with_dtw['macro_f1'] > plain['macro_f1'] and with_dtw['macro_f1'] > 0.9


def test_compare_feature_sets_adds_dtw_set_as_main_result(tmp_path, monkeypatch):
    from common import ml_analysis
    monkeypatch.setattr(ml_analysis.plt, 'show', lambda: None)
    calls = []

    def train_fn(dnf, cols, feature_set_name, dtw_features=None):
        calls.append((feature_set_name, dtw_features))
        return {'macro_f1': 0.5, 'per_class_f1': {'A': .5}, 'y_test': np.array([0, 1]),
                'y_pred': np.array([0, 1]), 'le': _Encoder(), 'feature_columns': cols}
    training_core.reset()
    try:
        training_core.configure(dtw_features=True)
        _, table, names = ml_analysis.compare_feature_sets(pd.DataFrame(), ['m'], ['t'], train_fn,
                                                           output_dir=tmp_path)
    finally:
        training_core.reset()
    assert [flag for _, flag in calls] == [False, False, False, True]
    assert names['combined'] == calls[-1][0] and names['combined'].endswith('+DTW距離')
    assert names['combined_without_dtw'] == calls[2][0]


class _Encoder:
    classes_ = np.array(['A', 'B'])

    def inverse_transform(self, y):
        return self.classes_[np.asarray(y)]
