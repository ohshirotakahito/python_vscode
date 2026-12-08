# -*- coding: utf-8 -*-
"""k近傍DTW（1-NN DTW を含む）による波形分類。

【入力】
rmc 抽出（ANAL）の *_tsfresh_input（id, time, value の縦長形式）に入っている
イベント波形をそのまま使う。抽出をやり直す必要はない。
各イベントを決まった長さ（既定64点）に線形補間でそろえ、wf_000… の列として
学習データに並べる。これで common/training_core の分割・交差検証・総当たり評価を
そのまま使える（特徴量の標準化と特徴量選択だけは DTW では行わない）。

【分類】
学習用の各クラスから代表波形を同じ本数ずつ無作為に選び、テスト用の各イベントについて
DTW距離が近い順に k 本を探して多数決する（k=1 なら 1-NN DTW）。
代表波形は学習用（交差検証では各分割の学習側）の行だけから選ぶので、テスト側の情報は混ざらない。

計算量を抑えるため、
  - Sakoe-Chiba 窓（ずらせる幅を長さの window 倍までに制限）
  - LB_Keogh 下限値で、k 番目より遠いと分かる代表の計算を省く
  - 行ごとの最小値が k 番目を超えた時点で打ち切る
を使い、numba でイベントごとに並列計算する。
"""

import hashlib
import json
import pickle
import re

import numpy as np
import pandas as pd

try:
    import numba
    from numba import njit, prange
except ImportError:  # numba が無い環境でも（遅いが）動くようにする
    numba = None

    def njit(*args, **kwargs):
        if args and callable(args[0]):
            return args[0]
        return lambda function: function

    prange = range

ALGORITHM = 'knn_dtw'
COLUMN_PREFIX = 'wf_'
NORMALIZE_METHODS = {
    'none': 'そのまま（抽出時の値）',
    'znorm': 'イベントごとに平均0・標準偏差1（形だけを比べる）',
    'peak': 'イベントごとに最大絶対値で割る（振幅の比をそろえる）',
}
DEFAULT_PARAMS = {
    'length': 64,          # そろえる波形の点数
    'normalize': 'none',   # NORMALIZE_METHODS のキー
    'window': 0.1,         # Sakoe-Chiba 窓（長さに対する割合）
    'k': 1,                # 近傍数（1 = 1-NN DTW）
    'n_prototypes': 300,   # 各クラスの代表波形の本数
}


def validate_params(params):
    """DTW設定を検証して正規化した辞書を返す（不正なら ValueError）。"""
    merged = {**DEFAULT_PARAMS, **(params or {})}
    unknown = set(merged) - set(DEFAULT_PARAMS)
    if unknown:
        raise ValueError(f'不明なDTW設定です: {sorted(unknown)}')
    result = {'length': int(merged['length']), 'normalize': str(merged['normalize']),
              'window': float(merged['window']), 'k': int(merged['k']),
              'n_prototypes': int(merged['n_prototypes'])}
    if not 8 <= result['length'] <= 1000:
        raise ValueError('DTWの波形の点数は8〜1000にしてください。')
    if result['normalize'] not in NORMALIZE_METHODS:
        raise ValueError(f"不明な波形の正規化です: {result['normalize']}")
    if not 0 <= result['window'] <= 1:
        raise ValueError('DTWの窓は0〜1（長さに対する割合）にしてください。')
    if result['k'] < 1:
        raise ValueError('近傍数 k は1以上にしてください。')
    if result['n_prototypes'] < 1:
        raise ValueError('代表波形の本数は1以上にしてください。')
    return result


def classifier_params(params):
    """学習器に渡す部分（波形の長さ・正規化はデータ作成側で使う）。"""
    params = validate_params(params)
    return {key: params[key] for key in ('window', 'k', 'n_prototypes')}


# ============================================================
# 波形の準備
# ============================================================

def resample(values, length):
    """1本の波形を length 点に線形補間する。"""
    values = np.asarray(values, dtype=np.float64)
    if len(values) == 0:
        return np.zeros(length)
    if len(values) == 1:
        return np.full(length, values[0])
    return np.interp(np.linspace(0, len(values) - 1, length), np.arange(len(values)), values)


def normalize(matrix, method):
    """(イベント数, 点数) の行列をイベントごとに正規化する。"""
    matrix = np.asarray(matrix, dtype=np.float64)
    if method == 'none':
        return matrix
    if method == 'znorm':
        std = matrix.std(axis=1, keepdims=True)
        return (matrix - matrix.mean(axis=1, keepdims=True)) / np.where(std > 0, std, 1)
    if method == 'peak':
        peak = np.abs(matrix).max(axis=1, keepdims=True)
        return matrix / np.where(peak > 0, peak, 1)
    raise ValueError(f'不明な波形の正規化です: {method}')


def waveform_columns(length):
    return [f'{COLUMN_PREFIX}{i:03d}' for i in range(int(length))]


def long_to_matrix(long_df, length, method='none'):
    """縦長形式（id, time, value）を、id ごとに length 点へそろえた DataFrame にする。"""
    ordered = long_df.sort_values(['id', 'time'], kind='stable')
    ids = ordered['id'].to_numpy()
    values = ordered['value'].to_numpy(dtype=np.float64)
    starts = np.flatnonzero(np.r_[True, ids[1:] != ids[:-1]])
    ends = np.r_[starts[1:], len(ids)]
    matrix = np.vstack([resample(values[s:e], length) for s, e in zip(starts, ends)]) if len(starts) \
        else np.zeros((0, length))
    return pd.DataFrame(normalize(matrix, method).astype(np.float32), index=pd.Index(ids[starts], name='global_id'),
                        columns=waveform_columns(length))


def build_waveform_dataset(smns, data_root, length=64, method='none', cache_dir=None,
                           use_cache=True, progress_callback=None):
    """メタデータ（学習条件で絞り込み済み）と、長さをそろえた波形列を結合して返す。

    戻り値: (DataFrame（index=global_id）, 波形列名のリスト)
    """
    from common import data_pipeline as dp
    columns = waveform_columns(length)
    frames = []
    for index, smn in enumerate(smns):
        def report(message):
            if progress_callback:
                progress_callback(index / len(smns), 1, message)
        report(f'{smn}: メタデータを読み込み中（{index + 1}/{len(smns)}サンプル）')
        meta_df, tsfresh_path = dp.load_meta_data(smn, data_root=data_root)
        if meta_df is None or meta_df.empty:
            print(f'⚠ [{smn}] 有効なメタデータがないためスキップします')
            continue
        cache_path = None
        if cache_dir is not None:
            key, _ = dp.get_sample_cache_path(smn, len(meta_df), tsfresh_path,
                                              {'dtw_length': int(length), 'normalize': method},
                                              cache_dir=cache_dir)
            events = hashlib.sha256(json.dumps(meta_df['event_id'].astype(str).tolist()).encode()).hexdigest()[:16]
            cache_path = cache_dir / f'dtw_{smn}_{key}_{events}.pkl'
        if use_cache and cache_path is not None and cache_path.exists():
            report(f'{smn}: 波形キャッシュを読み込み中（{len(meta_df):,}イベント）')
            with open(cache_path, 'rb') as stream:
                waves = pickle.load(stream)
        else:
            report(f'{smn}: 波形データを読み込み中（{len(meta_df):,}イベント）')
            long_df = dp.load_long_data(smn, tsfresh_path, set(meta_df['event_id']))
            if long_df.empty:
                print(f'⚠ [{smn}] 波形データが空のためスキップします')
                continue
            waves = long_to_matrix(long_df, length, method)
            if cache_path is not None:
                cache_dir.mkdir(parents=True, exist_ok=True)
                with open(cache_path, 'wb') as stream:
                    pickle.dump(waves, stream)
        frames.append(meta_df.set_index('global_id').join(waves, how='inner'))
        print(f'[{smn}] 波形 {len(frames[-1]):,}イベント × {length}点')
    if not frames:
        raise RuntimeError('有効な波形データが1件も読み込めませんでした。抽出結果とサンプルを確認してください。')
    if progress_callback:
        progress_callback(1, 1, '波形データの準備完了')
    return pd.concat(frames, axis=0), columns


# ============================================================
# DTW（numba）
# ============================================================

@njit(cache=True)
def _dtw(a, b, radius, cutoff, prev, cur):
    """窓付きDTW（二乗誤差の累積）。cutoff を超えると分かった時点で inf を返す。"""
    n = a.shape[0]
    inf = np.inf
    for j in range(n + 1):
        prev[j] = inf
    prev[0] = 0.0
    for i in range(1, n + 1):
        for j in range(n + 1):
            cur[j] = inf
        lo = max(1, i - radius)
        hi = min(n, i + radius)
        row_min = inf
        for j in range(lo, hi + 1):
            diff = a[i - 1] - b[j - 1]
            best = prev[j - 1]
            if prev[j] < best:
                best = prev[j]
            if cur[j - 1] < best:
                best = cur[j - 1]
            value = diff * diff + best
            cur[j] = value
            if value < row_min:
                row_min = value
        if row_min > cutoff:
            return inf
        for j in range(n + 1):
            prev[j] = cur[j]
    return prev[n]


@njit(cache=True)
def _envelopes(prototypes, radius):
    count, n = prototypes.shape
    upper = np.empty((count, n))
    lower = np.empty((count, n))
    for p in range(count):
        for i in range(n):
            lo = max(0, i - radius)
            hi = min(n, i + radius + 1)
            top = prototypes[p, lo]
            bottom = prototypes[p, lo]
            for j in range(lo + 1, hi):
                if prototypes[p, j] > top:
                    top = prototypes[p, j]
                if prototypes[p, j] < bottom:
                    bottom = prototypes[p, j]
            upper[p, i] = top
            lower[p, i] = bottom
    return upper, lower


@njit(parallel=True, cache=True)
def _knn(queries, prototypes, upper, lower, radius, k, exclude):
    """exclude[q] の代表（自分自身）は比べない（-1 なら除外なし）。"""
    n_query, n = queries.shape
    n_proto = prototypes.shape[0]
    out_index = np.full((n_query, k), -1, dtype=np.int64)
    out_dist = np.full((n_query, k), np.inf)
    for q in prange(n_query):
        query = queries[q]
        bound = np.empty(n_proto)
        for p in range(n_proto):
            total = 0.0
            for i in range(n):
                if query[i] > upper[p, i]:
                    d = query[i] - upper[p, i]
                    total += d * d
                elif query[i] < lower[p, i]:
                    d = lower[p, i] - query[i]
                    total += d * d
            bound[p] = total
        order = np.argsort(bound)
        best_dist = np.full(k, np.inf)
        best_index = np.full(k, -1, dtype=np.int64)
        prev = np.empty(n + 1)
        cur = np.empty(n + 1)
        for p in order:
            if bound[p] >= best_dist[k - 1]:
                break
            if p == exclude[q]:
                continue
            d = _dtw(query, prototypes[p], radius, best_dist[k - 1], prev, cur)
            if d < best_dist[k - 1]:
                position = k - 1
                while position > 0 and best_dist[position - 1] > d:
                    best_dist[position] = best_dist[position - 1]
                    best_index[position] = best_index[position - 1]
                    position -= 1
                best_dist[position] = d
                best_index[position] = p
        for m in range(k):
            out_index[q, m] = best_index[m]
            out_dist[q, m] = np.sqrt(best_dist[m])
    return out_index, out_dist


def dtw_distance(a, b, window=1.0):
    """2本の同じ長さの波形のDTW距離（確認・テスト用）。"""
    a = np.ascontiguousarray(a, dtype=np.float64)
    b = np.ascontiguousarray(b, dtype=np.float64)
    radius = window_radius(len(a), window)
    prev, cur = np.empty(len(a) + 1), np.empty(len(a) + 1)
    return float(np.sqrt(_dtw(a, b, radius, np.inf, prev, cur)))


def window_radius(length, window):
    return max(0, int(round(float(window) * int(length))))


class KnnDtwClassifier:
    """各クラスの代表波形に対する k近傍DTW 分類器（sklearn 風の fit / predict_proba）。"""

    def __init__(self, k=1, window=0.1, n_prototypes=300, random_state=0, n_jobs=None):
        self.k = int(k)
        self.window = float(window)
        self.n_prototypes = int(n_prototypes)
        self.random_state = random_state
        self.n_jobs = n_jobs

    def fit(self, X, y, sample_weight=None):
        """sample_weight は使わない（各クラスの代表を同じ本数にそろえることで偏りに対処する）。"""
        X = np.asarray(X, dtype=np.float64)
        y = np.asarray(y)
        rng = np.random.default_rng(self.random_state)
        self.n_classes_ = int(y.max()) + 1
        chosen = []
        for cls in np.unique(y):
            members = np.unique(np.flatnonzero(y == cls))
            if len(members) > self.n_prototypes:
                members = np.sort(rng.choice(members, self.n_prototypes, replace=False))
            chosen.append(members)
        chosen = np.concatenate(chosen)
        self.prototype_rows_ = chosen   # 学習データ内の行番号（自分自身を除くときに使う）
        self.prototypes_ = np.ascontiguousarray(X[chosen])
        self.prototype_labels_ = y[chosen].astype(np.int64)
        self.radius_ = window_radius(X.shape[1], self.window)
        self.upper_, self.lower_ = _envelopes(self.prototypes_, self.radius_)
        return self

    def kneighbors(self, X):
        """(近い順の代表の番号, DTW距離) を返す。"""
        X = np.ascontiguousarray(X, dtype=np.float64)
        k = min(self.k, len(self.prototypes_))
        return _run_knn(X, self.prototypes_, self.upper_, self.lower_, self.radius_, k,
                        np.full(len(X), -1, dtype=np.int64), self.n_jobs)

    def predict_proba(self, X):
        """近傍 k 本の得票割合。同票なら近い代表を持つクラスをわずかに優先する。"""
        index, _ = self.kneighbors(X)
        k = index.shape[1]
        weights = 1 + 1e-3 * (k - np.arange(k)) / k   # 近い順にほんの少し重く
        proba = np.zeros((len(index), self.n_classes_))
        labels = self.prototype_labels_[index]
        for m in range(k):
            np.add.at(proba, (np.arange(len(index)), labels[:, m]), weights[m])
        return proba / proba.sum(axis=1, keepdims=True)

    def predict(self, X):
        return self.predict_proba(X).argmax(axis=1)


def _run_knn(queries, prototypes, upper, lower, radius, k, exclude, n_jobs):
    if numba is not None and n_jobs:
        previous = numba.get_num_threads()
        numba.set_num_threads(max(1, min(int(n_jobs), numba.config.NUMBA_NUM_THREADS)))
        try:
            return _knn(queries, prototypes, upper, lower, radius, k, exclude)
        finally:
            numba.set_num_threads(previous)
    return _knn(queries, prototypes, upper, lower, radius, k, exclude)


# ============================================================
# DTW距離を特徴量にする（これまでの特徴量 + tsfresh + DTW距離）
# ============================================================

def distance_feature_names(class_names, k):
    """クラスごとの「最小DTW距離」と（k>1 なら）「近い順k本の平均DTW距離」の列名。"""
    names = []
    for name in class_names:
        safe = re.sub(r'[^0-9A-Za-z_\-\u3040-\u30ff\u4e00-\u9fff]+', '_', str(name))
        names.append(f'dtw_min_{safe}')
        if k > 1:
            names.append(f'dtw_mean{k}_{safe}')
    return names


class DistanceFeatures:
    """各クラスの代表波形までのDTW距離を特徴量にする。

    fit() に渡した行（学習用）からだけ代表を選ぶ。学習用の行の特徴量は transform_fit() で作り、
    代表に選ばれた行は自分自身を除いて距離を出す（自分との距離0を学習器が覚えないように）。
    """

    def __init__(self, k=1, window=0.1, n_prototypes=300, random_state=0, n_jobs=None):
        self.k = int(k)
        self.window = float(window)
        self.n_prototypes = int(n_prototypes)
        self.random_state = random_state
        self.n_jobs = n_jobs

    def fit(self, W, y):
        self.W_ = np.ascontiguousarray(W, dtype=np.float64)
        selector = KnnDtwClassifier(k=1, window=self.window, n_prototypes=self.n_prototypes,
                                    random_state=self.random_state).fit(self.W_, y)
        self.n_classes_ = selector.n_classes_
        self.radius_ = selector.radius_
        self.groups_ = []
        for cls in range(self.n_classes_):
            mask = selector.prototype_labels_ == cls
            prototypes = np.ascontiguousarray(selector.prototypes_[mask])
            upper = np.ascontiguousarray(selector.upper_[mask])
            lower = np.ascontiguousarray(selector.lower_[mask])
            self.groups_.append((prototypes, upper, lower, selector.prototype_rows_[mask]))
        return self

    def _features(self, W, rows=None):
        W = np.ascontiguousarray(W, dtype=np.float64)
        columns = []
        for prototypes, upper, lower, prototype_rows in self.groups_:
            exclude = np.full(len(W), -1, dtype=np.int64)
            if rows is not None and len(prototypes):
                position = {int(r): i for i, r in enumerate(prototype_rows)}
                exclude = np.array([position.get(int(r), -1) for r in rows], dtype=np.int64)
            k = max(1, min(self.k, len(prototypes)))
            if len(prototypes):
                _, distance = _run_knn(W, prototypes, upper, lower, self.radius_, k, exclude, self.n_jobs)
            else:
                distance = np.full((len(W), k), np.inf)
            distance = np.where(np.isfinite(distance), distance, np.nan)
            nearest = distance[:, 0]
            columns.append(nearest)
            if self.k > 1:
                with np.errstate(all='ignore'):
                    columns.append(np.nanmean(distance, axis=1) if distance.size else nearest)
        result = np.column_stack(columns) if columns else np.zeros((len(W), 0))
        # 自分を除いて代表が残らなかった場合などの欠けは、その列の最大値で埋める
        for j in range(result.shape[1]):
            missing = ~np.isfinite(result[:, j])
            if missing.any():
                finite = result[~missing, j]
                result[missing, j] = finite.max() if len(finite) else 0.0
        return result

    def transform_fit(self):
        """fit() に渡した行の特徴量（代表に選ばれた行は自分自身を除く）。"""
        return self._features(self.W_, rows=np.arange(len(self.W_)))

    def transform(self, W):
        return self._features(W)


def add_distance_features(x_fit, x_other, w_fit, w_other, y_fit, class_names, params, seed, n_jobs):
    """x_fit / x_other（DataFrame）に DTW距離の列を足して返す。代表は w_fit / y_fit だけから選ぶ。"""
    params = validate_params(params)
    model = DistanceFeatures(k=params['k'], window=params['window'], n_prototypes=params['n_prototypes'],
                             random_state=seed, n_jobs=n_jobs).fit(w_fit, y_fit)
    names = distance_feature_names(class_names, params['k'])
    fit = pd.DataFrame(model.transform_fit(), index=x_fit.index, columns=names)
    other = pd.DataFrame(model.transform(w_other), index=x_other.index, columns=names)
    return pd.concat([x_fit, fit], axis=1), pd.concat([x_other, other], axis=1)


def distance_features_requested():
    from common import training_core
    return bool(training_core.current_settings().get('dtw_features'))


def attach_waveforms(dnf, smns, data_root, feature_set='rmc', progress_callback=None):
    """DTW距離を特徴量に使う設定のときだけ、学習データに波形の列（wf_000…）を結合する。"""
    if not distance_features_requested():
        return dnf
    from common import paths, training_core
    params = validate_params(training_core.current_settings().get('dtw'))
    waves, columns = build_waveform_dataset(smns, data_root, length=params['length'], method=params['normalize'],
                                            cache_dir=paths.cache_dir(feature_set),
                                            progress_callback=progress_callback)
    joined = dnf.join(waves[columns], how='inner')
    missing = len(dnf) - len(joined)
    if missing:
        print(f'⚠ 波形が見つからない {missing:,} イベントを除外しました（DTW距離の計算に必要なため）')
    if joined.empty:
        raise ValueError(f'DTW距離の計算に使える波形がありません。{feature_set} の抽出結果を確認してください。')
    return joined
