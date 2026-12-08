# -*- coding: utf-8 -*-
"""
common/baseline_window.py

【このモジュールについて】
rme 抽出（extract_features_rme.py）用。イベント本体（開始点〜終了点）の前後に
決まった時間（既定 0.5 ms = 10 kHz で 5 点）の区間を足して波形を切り出し、
イベント前後のベースラインの変化を表す特徴量を作る。

rmc との違い:
  - rmc は前後に「イベント長の半分」ずつ足す（イベントごとに見る時間が変わる）。
  - rme は前後に「固定の時間」を足す（ベースラインを見る時間をそろえる）。

【隣のイベントとの重なり】
前の区間は直前のイベントの終了点より後、後の区間は直後のイベントの開始点より前に
限る（隣のイベントの電流をベースラインとして拾わないため）。ファイルの端も同様。
隣のイベントには、短すぎて特徴量を作らないイベントも含める（電流は流れているため）。

【足りない点の埋め方】
取れた点が区間の点数より少ないときは、取れた点の平均値で足りない分を埋めて
常に同じ点数にする（例: 5点の区間で2点しか取れなければ、2点の平均値を3点並べる）。
埋める点はイベントから遠い側（前の区間は先頭側、後の区間は末尾側）に置き、
実測の点がイベントに接するようにする。1点も取れなければ区間ベースライン
（Region BL）で埋める。ベースライン特徴量は実測の点だけから計算し、
実測の点数（pre_bl_points / post_bl_points）も特徴量として残す。
"""

import numpy as np

# 前後に足す区間の長さの既定値（ms）
DEFAULT_WINDOW_MS = 0.5

# ベースライン特徴量の列名（値は区間ベースライン Region BL からの差 [pA]。
# slope は pA/ms、step_ratio はイベントの信号量 [pA] に対する比）
BASELINE_COLUMNS = [
    'pre_bl_mean', 'pre_bl_std', 'pre_bl_slope', 'pre_bl_points',
    'post_bl_mean', 'post_bl_std', 'post_bl_slope', 'post_bl_points',
    'bl_step', 'bl_step_ratio',
]


def window_points(window_ms, sample_rate_hz):
    """前後の区間の点数（四捨五入。0.5 ms・10 kHz なら 5 点）。"""
    window_ms = float(window_ms)
    if not np.isfinite(window_ms) or window_ms <= 0:
        raise ValueError(f'前後の幅は 0 より大きい値にしてください: {window_ms}')
    points = int(round(window_ms * sample_rate_hz / 1000))
    if points < 1:
        raise ValueError(f'前後の幅 {window_ms} ms は 1 点未満です（{sample_rate_hz} Hz）。')
    return points


def neighbor_bounds(starts, ends, data_length):
    """各イベントについて、前後の区間に使える範囲 (lo, hi) を返す。

    lo: 前の区間に使える最初の位置（直前のイベントの終了点の次、またはファイル先頭）
    hi: 後の区間に使える最後の位置の次（直後のイベントの開始点、またはファイル末尾）
    イベントは開始点の順に並べてから隣を決める（S Table の並び順には依存しない）。
    重なっているイベント同士は、前後どちらの区間も取れない（lo > 開始点 などになる）。
    """
    starts = np.asarray(starts, dtype=np.int64)
    ends = np.asarray(ends, dtype=np.int64)
    order = np.argsort(starts, kind='stable')
    lo = np.zeros(len(starts), dtype=np.int64)
    hi = np.full(len(starts), int(data_length), dtype=np.int64)
    # 直前までのイベントの終了点の最大（長いイベントが後のイベントを覆う場合も考える）
    latest_end = -1
    for index in order:
        lo[index] = latest_end + 1
        latest_end = max(latest_end, int(ends[index]))
    # 直後のイベントの開始点（開始点が同じイベントは互いに重なっている）
    for index, following in zip(order[:-1], order[1:]):
        hi[index] = int(starts[following])
    return lo, hi


def _side_stats(values_pa, sample_rate_hz):
    """実測の点（Region BL からの差 pA）の平均・標準偏差・傾き（pA/ms）・点数。"""
    count = len(values_pa)
    if count == 0:
        return 0.0, 0.0, 0.0, 0
    mean = float(np.mean(values_pa))
    std = float(np.std(values_pa))
    if count >= 2:
        times_ms = np.arange(count) * 1000.0 / sample_rate_hz
        slope = float(np.polyfit(times_ms, values_pa, 1)[0])
    else:
        slope = 0.0
    return mean, std, slope, count


def event_window(Y_data, ss, se, lo, hi, points, sb, si, sample_rate_hz):
    """1イベント分の「前の区間 + イベント本体 + 後の区間」と、ベースライン特徴量を返す。

    Y_data: 1D ndarray（生データ。*1000 で pA）
    ss, se: イベントの開始点・終了点（サンプル位置）
    lo, hi: neighbor_bounds() が返す、前後の区間に使える範囲
    points: 前後の区間の点数
    sb: 区間ベースライン Region BL [pA]、si: イベントの信号量 [pA]

    戻り値: (window, features)
      window  : 生データと同じ単位の1D配列（前 points 点 + 本体 + 後 points 点）。
                本体が2点未満なら空配列。
      features: BASELINE_COLUMNS の順の値のリスト
    """
    length = len(Y_data)
    core_start = max(0, int(ss))
    core_stop = min(length, int(se) + 1)
    if core_stop - core_start <= 1:
        return np.array([]), [0.0] * len(BASELINE_COLUMNS)

    pre_from = max(core_start - points, int(lo), 0)
    pre = np.asarray(Y_data[pre_from:core_start], dtype=float) if pre_from < core_start else np.array([])
    post_to = min(core_stop + points, int(hi), length)
    post = np.asarray(Y_data[core_stop:post_to], dtype=float) if core_stop < post_to else np.array([])

    region_bl_raw = sb / 1000.0
    pre_fill = float(np.mean(pre)) if len(pre) else region_bl_raw
    post_fill = float(np.mean(post)) if len(post) else region_bl_raw
    pre_window = np.concatenate([np.full(points - len(pre), pre_fill), pre])
    post_window = np.concatenate([post, np.full(points - len(post), post_fill)])
    core = np.asarray(Y_data[core_start:core_stop], dtype=float)
    window = np.concatenate([pre_window, core, post_window])

    pre_stats = _side_stats(pre * 1000.0 - sb, sample_rate_hz)
    post_stats = _side_stats(post * 1000.0 - sb, sample_rate_hz)
    step = post_stats[0] - pre_stats[0]
    denom = si if si != 0 else 1e-12
    features = [round(v, 6) for v in (*pre_stats, *post_stats, step, step / denom)]
    return window, features
