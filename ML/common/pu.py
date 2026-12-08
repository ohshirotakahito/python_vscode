# -*- coding: utf-8 -*-
"""PU学習による「試料中のノイズパルスの割合」の推定（BBE + CVIR）。

Garg, Wu, Smola, Balakrishnan & Lipton (2021) "Mixture Proportion Estimation and PU
Learning: A Modern Approach" (NeurIPS) の BBE（Best Bin Estimation）と
CVIR（Conditional Value Ignoring Risk）を、XGBoost の上に実装したもの。

【この計測での読み替え】
  P（ラベル付き）: 溶媒だけのブランク測定のイベント = ノイズ N
  U（ラベルなし）: 試料（NA・NB など）のイベント = ノイズ N と対象物 A の混合
      u(x) = κ·n(x) + (1−κ)·a(x)
  κ = 試料中のノイズの割合（論文の α）、π = 1−κ = 対象物の割合。

【識別できる条件】
A が決して出さない種類のノイズがあること（論文の「上位の帯が純粋」）。
A のうちノイズと見分けられないものはノイズに数えるため、π は小さめ（下限側）に出る。
ブランクは試料と同じチップ・同じ日・同じ条件で測ること（ノイズの分布が同じという前提）。

【手順 (TED)^n】
  1) ブランク・試料をそれぞれ学習用/検証用に分ける（groups を渡すと測定ファイル単位）。
  2) ブランク(1) 対 試料(0) を、件数の比をそろえる重みで学習し、
     検証用のスコアから BBE で κ を推定する。
  3) CVIR: 学習用の試料のうちブランクらしい上位 κ の割合を除き、残りを対象物(0)として
     ブランク(1) と学習し直す。検証用で BBE により κ を推定し直す。これを n_iter 回。
論文はニューラルネットの各エポックで 2)〜3) を交互に行う。勾配ブースティングでは
各回で学習し直す形にしている。

【確かめ方】
  - ブランク同士（別ファイル）を試料として渡す → κ ≈ 1（π ≈ 0）になるはず。
  - spike_in_check: 未使用のブランクを試料に足す → κ が理論値どおり上がるはず。
  - 濃度を変えた試料（希釈系列）で π が濃度とともに増えるはず。
"""

import math

import numpy as np

DEFAULT_PARAMS = {
    'holdout': 0.3,         # 検証用（BBE に使う）割合。groups があればファイル数の割合
    'n_iter': 5,            # CVIR の繰り返し回数（論文の (TED)^n の n）
    'delta': 0.1,           # BBE の信頼幅の δ
    'gamma': 0.01,          # BBE の信頼幅の γ
    'n_estimators': 300,
    'max_depth': 4,
    'learning_rate': 0.1,
    'random_state': 0,
    'n_jobs': -1,
}


# ============================================================
# BBE
# ============================================================

def bbe_estimate(p_scores, u_scores, delta=0.1, gamma=0.01):
    """BBE: ブランクらしさのスコアの上位の帯で、試料とブランクの割合の比から κ を推定する。

    各しきい値 c（試料のスコアの値）で q_P(c), q_U(c) を「スコアが c 以上の割合」とし、
        q_U(c)/q_P(c) + (1+γ)·(√(log(1/δ)/2n_P) + √(log(1/δ)/2n_U)) / q_P(c)
    が最小となる c での q_U/q_P を κ とする（件数が少なすぎる帯を選ばないための補正つき）。
    """
    p = np.sort(np.asarray(p_scores, float))
    u = np.sort(np.asarray(u_scores, float))
    n_p, n_u = len(p), len(u)
    if n_p < 2 or n_u < 2:
        raise ValueError('BBE にはブランク・試料それぞれ2イベント以上が必要です。')
    thresholds = np.unique(u)[::-1]
    count_u = n_u - np.searchsorted(u, thresholds, side='left')
    count_p = n_p - np.searchsorted(p, thresholds, side='left')
    ok = (count_u > 1) & (count_p > 1)
    if not ok.any():
        raise ValueError('BBE: ブランクと試料が重なるスコアの帯がありません。')
    q_u, q_p = count_u[ok] / n_u, count_p[ok] / n_p
    ratio = q_u / q_p
    slack = math.sqrt(math.log(1 / delta) / (2 * n_p)) + math.sqrt(math.log(1 / delta) / (2 * n_u))
    upper = ratio + (1 + gamma) * slack / q_p
    best = int(np.argmin(upper))
    return {'kappa': float(min(1.0, ratio[best])), 'threshold': float(thresholds[ok][best]),
            'top_bin_blank': float(q_p[best]), 'top_bin_sample': float(q_u[best])}


# ============================================================
# 分類器
# ============================================================

def _make_model(cfg):
    from xgboost import XGBClassifier
    return XGBClassifier(n_estimators=cfg['n_estimators'], max_depth=cfg['max_depth'],
                         learning_rate=cfg['learning_rate'], subsample=0.8, colsample_bytree=0.8,
                         tree_method='hist', eval_metric='logloss',
                         random_state=cfg['random_state'], n_jobs=cfg['n_jobs'])


def _fit(x_blank, x_other, cfg, make_model):
    """ブランク(1) 対 それ以外(0)。両方の重みの合計をそろえる。"""
    x = np.vstack([x_blank, x_other])
    y = np.r_[np.ones(len(x_blank)), np.zeros(len(x_other))]
    weight = np.where(y == 1, len(x) / (2 * len(x_blank)), len(x) / (2 * len(x_other)))
    model = make_model(cfg)
    model.fit(x, y, sample_weight=weight)
    return model


def _score(model, x):
    """ブランクらしさ（0〜1）。"""
    return model.predict_proba(x)[:, 1]


def _split(n, groups, holdout, rng):
    """(学習用, 検証用) の位置。groups があれば同じ測定ファイルを両方に入れない。"""
    if groups is None:
        order = rng.permutation(n)
        k = min(n - 2, max(2, int(round(n * holdout))))
        return np.sort(order[k:]), np.sort(order[:k])
    groups = np.asarray(groups).astype(str)
    if len(groups) != n:
        raise ValueError('groups の長さがイベント数と一致しません。')
    names = rng.permutation(np.unique(groups))
    if len(names) < 2:
        raise ValueError('測定ファイル単位で分けるには2ファイル以上が必要です。')
    k = min(len(names) - 1, max(1, int(round(len(names) * holdout))))
    test = np.isin(groups, names[:k])
    return np.flatnonzero(~test), np.flatnonzero(test)


def _cvir_keep(scores, kappa):
    """CVIR: ブランクらしい上位 κ の割合を除いた残り（対象物とみなす）の位置。"""
    n_drop = int(round(kappa * len(scores)))
    return np.sort(np.argsort(-scores, kind='stable')[n_drop:])


# ============================================================
# 推定
# ============================================================

def estimate_noise_fraction(x_blank, x_sample, blank_groups=None, sample_groups=None,
                            params=None, make_model=None):
    """試料中のノイズの割合 κ と対象物の割合 π = 1−κ を推定する。

    x_blank : ブランクのイベントの特徴量 (n_blank, n_features)
    x_sample: 試料のイベントの特徴量 (n_sample, n_features)
    *_groups: 各イベントの測定ファイル名など（同じファイルを学習用と検証用に分けない）
    make_model: cfg を受け取り fit/predict_proba を持つ分類器を返す関数（既定 XGBoost）

    返り値の 'model' は最後の CVIR 分類器（ブランク 対 対象物）、'history' は各段階の推定値。
    """
    cfg = {**DEFAULT_PARAMS, **(params or {})}
    make_model = make_model or _make_model
    x_blank, x_sample = np.asarray(x_blank, float), np.asarray(x_sample, float)
    if x_blank.ndim != 2 or x_sample.ndim != 2 or x_blank.shape[1] != x_sample.shape[1]:
        raise ValueError('ブランクと試料は同じ列数の2次元の特徴量にしてください。')
    rng = np.random.default_rng(cfg['random_state'])
    p_train, p_hold = _split(len(x_blank), blank_groups, cfg['holdout'], rng)
    u_train, u_hold = _split(len(x_sample), sample_groups, cfg['holdout'], rng)
    xp_train, xp_hold = x_blank[p_train], x_blank[p_hold]
    xu_train, xu_hold = x_sample[u_train], x_sample[u_hold]

    model = _fit(xp_train, xu_train, cfg, make_model)
    estimate = bbe_estimate(_score(model, xp_hold), _score(model, xu_hold), cfg['delta'], cfg['gamma'])
    history = [{'step': 'ブランク対試料', **estimate}]
    for i in range(int(cfg['n_iter'])):
        keep = _cvir_keep(_score(model, xu_train), estimate['kappa'])
        if len(keep) < 2:
            break  # 試料がほぼすべてノイズ。これ以上は学習できない
        model = _fit(xp_train, xu_train[keep], cfg, make_model)
        estimate = bbe_estimate(_score(model, xp_hold), _score(model, xu_hold), cfg['delta'], cfg['gamma'])
        history.append({'step': f'CVIR {i + 1}', **estimate})

    kappa = estimate['kappa']
    hold_scores = _score(model, xu_hold)
    return {
        'kappa': kappa, 'pi': 1.0 - kappa, 'model': model, 'history': history,
        # 試料のうちスコアがこれ以上のものをノイズとみなすと、割合が κ になる
        'noise_threshold': float(np.quantile(hold_scores, 1.0 - kappa)) if kappa > 0 else math.inf,
        'n_blank': int(len(x_blank)), 'n_sample': int(len(x_sample)),
        'n_blank_holdout': int(len(p_hold)), 'n_sample_holdout': int(len(u_hold)),
        'params': cfg,
    }


def score_events(result, x):
    """試料のイベントごとに、ノイズらしさ・ノイズである確率・ノイズかどうかを返す。

    CVIR 分類器は ブランク 対 対象物 を同じ重みで学習しているので f ≈ n/(n+a)。
    試料の中では P(ノイズ|x) = κf / (κf + (1−κ)(1−f))。
    対象物の重み（A である確率）は 1 − noise_probability。
    """
    f = np.clip(_score(result['model'], np.asarray(x, float)), 1e-6, 1 - 1e-6)
    kappa = result['kappa']
    noise = kappa * f / (kappa * f + (1 - kappa) * (1 - f))
    return {'noise_score': f, 'noise_probability': noise,
            'is_noise': f >= result['noise_threshold']}


def spike_in_check(x_blank, x_sample, x_spike, fractions=(0.1, 0.25, 0.5), blank_groups=None,
                   sample_groups=None, params=None, make_model=None):
    """未使用のブランク x_spike を試料に足し、推定 κ が理論値どおり上がるか確かめる。

    足す件数 m = 割合 × 試料のイベント数。理論値は (κ₀·n_U + m) / (n_U + m)。
    x_spike は x_blank と重ならないブランクのイベントにすること。
    """
    x_sample, x_spike = np.asarray(x_sample, float), np.asarray(x_spike, float)
    rng = np.random.default_rng((params or {}).get('random_state', DEFAULT_PARAMS['random_state']))
    base = estimate_noise_fraction(x_blank, x_sample, blank_groups, sample_groups, params, make_model)
    rows = [{'added_fraction': 0.0, 'added_events': 0, 'expected_kappa': base['kappa'],
             'estimated_kappa': base['kappa']}]
    n_u = len(x_sample)
    for fraction in fractions:
        m = int(round(fraction * n_u))
        if m > len(x_spike):
            raise ValueError(f'足すブランクが足りません（必要 {m} / あり {len(x_spike)}）。')
        added = x_spike[rng.choice(len(x_spike), m, replace=False)]
        groups = None
        if sample_groups is not None:
            sample_groups = np.asarray(sample_groups)
            groups = np.r_[sample_groups, rng.choice(np.unique(sample_groups), m)]
        result = estimate_noise_fraction(x_blank, np.vstack([x_sample, added]), blank_groups, groups,
                                         params, make_model)
        rows.append({'added_fraction': float(fraction), 'added_events': m,
                     'expected_kappa': (base['kappa'] * n_u + m) / (n_u + m),
                     'estimated_kappa': result['kappa']})
    return rows
