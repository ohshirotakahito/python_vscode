# -*- coding: utf-8 -*-
"""QUANT（区間ごとの分位点 + ExtraTrees）による波形分類。

Dempster, Schmidt & Webb (2024) "QUANT: a minimalist interval method for time series
classification" の方法を numpy で実装したもの（外部ライブラリは使わない）。

【入力】
k近傍DTW と同じく、rmc 抽出（ANAL）の *_tsfresh_input の波形を決まった点数に
線形補間でそろえて使う（common.dtw.build_waveform_dataset。キャッシュも共通）。

【変換】
波形を次の4通りに表す。
  1) 元の波形
  2) 1階差分（両端を複製して5点の移動平均）
  3) 2階差分
  4) フーリエ変換の振幅
それぞれを 全体・2等分・4等分…（depth 段。2段目以降は半区間ずらした区間も）に区切り、
各区間から「1 + (区間の長さ-1)//div」個の分位点をとる。分位点は1つおきに区間の平均を引く。
変換はイベント1本ごとに決まり学習データに依存しないため、読み込み後に全イベントを
一度だけ変換して特徴量の列（qt_00000…）にする。テスト側の情報は混ざらない。

【分類】
ExtraTrees（既定 200本・各分岐で特徴量の1割を候補・entropy）。
分割・交差検証・総当たり評価・クラスの偏りへの対処は他のパイプラインと共通（common/training_core）。
"""

import numpy as np
import pandas as pd

ALGORITHM = 'quant'
COLUMN_PREFIX = 'qt_'
REPRESENTATIONS = ('wave', 'diff1', 'diff2', 'fft')
REPRESENTATION_LABELS = {'wave': '元の波形', 'diff1': '1階差分（平滑化）', 'diff2': '2階差分',
                         'fft': 'フーリエ振幅'}
DEFAULT_PARAMS = {
    'length': 64,           # そろえる波形の点数
    'normalize': 'none',    # common.dtw.NORMALIZE_METHODS のキー
    'depth': 6,             # 区切りの段数（全体, 2等分, 4等分, … 2^(depth-1) 等分）
    'div': 4,               # 区間の長さ div 点ごとに分位点を1つ
    'n_estimators': 200,    # ExtraTrees の木の本数
    'max_features': 0.1,    # 各分岐で候補にする特徴量の割合
}
CHUNK_ROWS = 20000          # 変換を何イベントずつ行うか（メモリを抑える）


def validate_params(params):
    """QUANT設定を検証して正規化した辞書を返す（不正なら ValueError）。"""
    from common.dtw import NORMALIZE_METHODS
    merged = {**DEFAULT_PARAMS, **(params or {})}
    unknown = set(merged) - set(DEFAULT_PARAMS)
    if unknown:
        raise ValueError(f'不明なQUANT設定です: {sorted(unknown)}')
    result = {'length': int(merged['length']), 'normalize': str(merged['normalize']),
              'depth': int(merged['depth']), 'div': int(merged['div']),
              'n_estimators': int(merged['n_estimators']), 'max_features': float(merged['max_features'])}
    if not 8 <= result['length'] <= 1000:
        raise ValueError('QUANTの波形の点数は8〜1000にしてください。')
    if result['normalize'] not in NORMALIZE_METHODS:
        raise ValueError(f"不明な波形の正規化です: {result['normalize']}")
    if not 1 <= result['depth'] <= 10:
        raise ValueError('QUANTの区切りの段数は1〜10にしてください。')
    if not 1 <= result['div'] <= 64:
        raise ValueError('QUANTの分位点の間隔（div）は1〜64にしてください。')
    if not 1 <= result['n_estimators'] <= 5000:
        raise ValueError('ExtraTrees の木の本数は1〜5000にしてください。')
    if not 0 < result['max_features'] <= 1:
        raise ValueError('ExtraTrees の特徴量の割合は0より大きく1以下にしてください。')
    return result


def classifier_params(params):
    """学習器（ExtraTrees）に渡す部分。"""
    params = validate_params(params)
    return {'n_estimators': params['n_estimators'], 'max_features': params['max_features'],
            'criterion': 'entropy'}


# ============================================================
# 変換
# ============================================================

def representations(matrix):
    """(イベント数, 点数) の波形から4通りの表し方を作る（名前 → 行列）。"""
    X = np.asarray(matrix, dtype=np.float64)
    result = {'wave': X}
    if X.shape[1] >= 2:
        diff = np.diff(X, axis=1)
        padded = np.concatenate([np.repeat(diff[:, :1], 2, axis=1), diff, np.repeat(diff[:, -1:], 2, axis=1)], axis=1)
        cumsum = np.concatenate([np.zeros((len(X), 1)), np.cumsum(padded, axis=1)], axis=1)
        result['diff1'] = (cumsum[:, 5:] - cumsum[:, :-5]) / 5      # 5点の移動平均（長さは差分と同じ）
    if X.shape[1] >= 3:
        result['diff2'] = np.diff(X, n=2, axis=1)
    result['fft'] = np.abs(np.fft.rfft(X, axis=1))
    return result


def make_intervals(length, depth):
    """全体・2等分・4等分…の区間 [(start, end), …]。2段目以降は半区間ずらした区間も加える。"""
    exponent = min(int(depth), int(np.log2(length)) + 1)
    intervals = []
    for n in 2 ** np.arange(exponent):
        edges = np.linspace(0, length, n + 1).astype(int)
        level = np.stack([edges[:-1], edges[1:]], axis=1)
        intervals.append(level)
        if n > 1 and np.median(np.diff(level, axis=1)) > 1:
            shift = int(np.ceil(length / n / 2))
            intervals.append(level[:-1] + shift)
    return [(int(a), int(b)) for a, b in np.concatenate(intervals)]


def _interval_quantiles(values, div):
    """(イベント数, 区間の長さ) → 分位点 (イベント数, 個数)。1つおきに区間の平均を引く。"""
    n = values.shape[1]
    if n == 1:
        return values
    count = 1 + (n - 1) // div
    if count == 1:
        return np.quantile(values, [0.5], axis=1).T
    quantiles = np.quantile(values, np.linspace(0, 1, count), axis=1).T
    quantiles[:, 1::2] -= values.mean(axis=1, keepdims=True)
    return quantiles


def feature_names(length, depth=DEFAULT_PARAMS['depth'], div=DEFAULT_PARAMS['div']):
    """変換後の列名（qt_00000…）と、各列の由来（表し方・区間・分位点番号）。"""
    sample = representations(np.zeros((1, int(length))))
    origins = []
    for name in REPRESENTATIONS:
        if name not in sample:
            continue
        for start, end in make_intervals(sample[name].shape[1], depth):
            width = end - start
            count = 1 if width == 1 else 1 + (width - 1) // div
            origins += [(name, start, end, q) for q in range(count)]
    columns = [f'{COLUMN_PREFIX}{i:05d}' for i in range(len(origins))]
    return columns, origins


def transform(matrix, depth=DEFAULT_PARAMS['depth'], div=DEFAULT_PARAMS['div'], progress_callback=None):
    """(イベント数, 点数) の波形 → QUANT 特徴量 (イベント数, 特徴量数) の float32 行列。"""
    matrix = np.asarray(matrix, dtype=np.float64)
    columns, _ = feature_names(matrix.shape[1], depth, div)
    out = np.empty((len(matrix), len(columns)), dtype=np.float32)
    for start in range(0, len(matrix), CHUNK_ROWS):
        chunk = matrix[start:start + CHUNK_ROWS]
        parts = []
        for name, values in representations(chunk).items():
            for a, b in make_intervals(values.shape[1], depth):
                parts.append(_interval_quantiles(values[:, a:b], div))
        out[start:start + len(chunk)] = np.concatenate(parts, axis=1)
        if progress_callback:
            progress_callback(min(start + CHUNK_ROWS, len(matrix)), len(matrix))
    return out


def replace_waveforms(dnf, wave_columns, params, progress_callback=None):
    """波形の列（wf_…）を QUANT 特徴量の列（qt_…）に置き換えた DataFrame と列名を返す。"""
    params = validate_params(params)
    features = transform(dnf[wave_columns].to_numpy(dtype=np.float64), params['depth'], params['div'],
                         progress_callback=progress_callback)
    columns, _ = feature_names(len(wave_columns), params['depth'], params['div'])
    table = pd.DataFrame(features, index=dnf.index, columns=columns)
    return pd.concat([dnf.drop(columns=list(wave_columns)), table], axis=1), columns
