# -*- coding: utf-8 -*-
"""小標本（例：10例 vs 20例）向けの、サンプル（元サンプル＝患者）単位のROC評価。

「各群1サンプルずつ抜く総当たり」（common/group_holdout.py・train_attention_mil.py）の
各回で、テスト用サンプルごとに「陽性群である確率」のスコアを出しておき、ここで集計する。

【評価の単位】
イベント単位でROCを描くと、同じ患者のイベントを独立とみなすことになり（擬似反復）、
AUCが過大に出る。ここでは必ずサンプル単位のスコア（そのサンプルのイベントの確率の平均など）を使う。

【AUCの推定（2通り）】
1. Leave-pair-out AUC（主指標）
   総当たりの各回は「陽性群1サンプル + 他群1サンプル」を抜いて学習しており、そのまま
   leave-pair-out 交差検証になっている。各回で同じ学習器が出した2つのスコアを比べ、
   陽性のほうが高ければ1（同点0.5）として全ペアで平均する。小標本でのAUC推定として
   偏りが小さいとされる方法（Airola et al., 2011, Comput Stat Data Anal 55:1828-1844）。
2. 平均スコアAUC（ROC曲線の元）
   各サンプルがテスト用になった全回のスコアを平均し、サンプル数の点でROCを描く。
   回ごとに学習器が違うためスコアの尺度が少しずつずれ、主指標より低めに出ることがある。

【信頼区間・検定】
- ブートストラップ：陽性群・陰性群それぞれの中でサンプルを復元抽出（群の大きさを保つ）。
  BCa 法（偏り補正・加速）。分布が退化した場合（完全分離など）はパーセンタイル法。
- DeLong 型の分散による正規近似（参考。10例程度では近似が粗い）。
- Mann-Whitney U 検定（片側：陽性のスコアが高い）。交差検証のスコアどうしの依存を無視した参考値。
- 並べ替え検定（任意）：群ラベルを入れ替えて総当たり全体をやり直したときの leave-pair-out AUC の
  分布と比べる。学習パイプライン全体の楽観まで含めて「偶然でこのAUCが出る確率」を出せる。

【感度・特異度】
Clopper-Pearson の正確な95%信頼区間を付ける。閾値は
- スコア 0.5（事前に決めた閾値）
- Youden 指数が最大になる点（同じデータで選ぶため楽観的。参考値）
"""

import numpy as np
import pandas as pd
from scipy import stats

SCORE_PREFIX = 'score_'
N_BOOTSTRAP = 2000
ALPHA = 0.05
FIXED_THRESHOLD = 0.5
FPR_GRID = np.linspace(0.0, 1.0, 101)
JAPANESE_FONTS = ('Meiryo', 'Yu Gothic', 'MS Gothic', 'IPAexGothic', 'Noto Sans CJK JP')


def score_column(group):
    return f'{SCORE_PREFIX}{group}'


def positive_groups(group_order):
    """ROCを作る陽性群。2群なら最初の群だけ（もう一方は裏返しで同じAUC）、3群以上は各群 vs 残り。"""
    group_order = list(group_order)
    return group_order[:1] if len(group_order) == 2 else group_order


# ============================================================
# スコアの集計
# ============================================================

def sample_scores(scores, positive):
    """テスト用になった全回のスコアを平均した、サンプルごとのスコア。"""
    column = score_column(positive)
    table = (scores.groupby(['sample', 'group'], sort=True)[column]
             .agg(score='mean', score_sd='std', rounds='size').reset_index())
    table['score_sd'] = table['score_sd'].fillna(0.0)
    table.insert(2, 'positive', table['group'] == positive)
    return table


def _concordance(pos, neg):
    """陽性スコア pos（行）と陰性スコア neg（列）の比較：高ければ1、同点0.5、低ければ0。"""
    diff = np.subtract.outer(np.asarray(pos, float), np.asarray(neg, float))
    return (diff > 0) + 0.5 * (diff == 0)


def pair_matrix(scores, positive):
    """leave-pair-out の比較表。(陽性サンプル名, 陰性サンプル名, 行列) を返す。

    行列の (i, j) は、陽性 i と陰性 j が同じ回にテスト用になったときの比較結果の平均。
    同じ回に入らなかったペアは NaN（総当たりでは全ペアが入る）。
    """
    column = score_column(positive)
    is_pos = scores['group'] == positive
    pos_names = sorted(scores.loc[is_pos, 'sample'].astype(str).unique())
    neg_names = sorted(scores.loc[~is_pos, 'sample'].astype(str).unique())
    pi = {n: i for i, n in enumerate(pos_names)}
    ni = {n: j for j, n in enumerate(neg_names)}
    total = np.zeros((len(pos_names), len(neg_names)))
    count = np.zeros_like(total)
    for _, part in scores.groupby('round', sort=False):
        pos = part[part['group'] == positive]
        neg = part[part['group'] != positive]
        if pos.empty or neg.empty:
            continue
        rows = [pi[str(s)] for s in pos['sample']]
        cols = [ni[str(s)] for s in neg['sample']]
        total[np.ix_(rows, cols)] += _concordance(pos[column], neg[column])
        count[np.ix_(rows, cols)] += 1
    with np.errstate(invalid='ignore', divide='ignore'):
        matrix = np.where(count > 0, total / np.where(count > 0, count, 1), np.nan)
    return pos_names, neg_names, matrix


def lpo_auc(scores, positive):
    """leave-pair-out AUC。"""
    _, _, matrix = pair_matrix(scores, positive)
    return float(np.nanmean(matrix)) if np.isfinite(matrix).any() else float('nan')


# ============================================================
# 信頼区間・検定
# ============================================================

def _matrix_auc(matrix, rows=None, cols=None):
    sub = matrix if rows is None else matrix[np.ix_(rows, cols)]
    return float(np.nanmean(sub)) if np.isfinite(sub).any() else float('nan')


def bootstrap_indices(n_pos, n_neg, n_boot=N_BOOTSTRAP, seed=0):
    """群ごとに復元抽出した添字（陽性・陰性それぞれ n_boot 組）。比べる方法で同じ添字を使う。"""
    rng = np.random.default_rng(seed)
    return rng.integers(0, n_pos, (n_boot, n_pos)), rng.integers(0, n_neg, (n_boot, n_neg))


def bootstrap_aucs(matrix, indices):
    return np.array([_matrix_auc(matrix, i, j) for i, j in zip(*indices)])


def _jackknife(matrix, statistic=_matrix_auc):
    """群ごとの jackknife 値（陽性を1つ除く・陰性を1つ除く）。"""
    n_pos, n_neg = matrix.shape
    all_pos, all_neg = np.arange(n_pos), np.arange(n_neg)
    pos = np.array([statistic(matrix, np.delete(all_pos, i), all_neg) for i in range(n_pos)]) if n_pos > 1 else None
    neg = np.array([statistic(matrix, all_pos, np.delete(all_neg, j)) for j in range(n_neg)]) if n_neg > 1 else None
    return [g for g in (pos, neg) if g is not None]


def bca_interval(theta, boots, jackknife_groups, alpha=ALPHA):
    """BCa 区間（多標本版。SciPy の bootstrap と同じ加速定数の式）。退化時はパーセンタイル。"""
    boots = np.asarray(boots, float)
    boots = boots[np.isfinite(boots)]
    if not len(boots) or not np.isfinite(theta):
        return (float('nan'), float('nan')), '計算できません'
    percentile = tuple(float(v) for v in np.percentile(boots, [100 * alpha / 2, 100 * (1 - alpha / 2)]))
    if boots.min() == boots.max():
        return percentile, 'パーセンタイル（分布が1点に退化）'
    prop = (np.sum(boots < theta) + 0.5 * np.sum(boots == theta)) / len(boots)
    if not 0 < prop < 1:
        return percentile, 'パーセンタイル'
    z0 = stats.norm.ppf(prop)
    num = den = 0.0
    for jack in jackknife_groups:
        n = len(jack)
        u = (n - 1) * (jack.mean() - jack)
        num += np.sum(u ** 3) / n ** 3
        den += np.sum(u ** 2) / n ** 2
    accel = num / (6 * den ** 1.5) if den > 0 else 0.0
    z = stats.norm.ppf([alpha / 2, 1 - alpha / 2])
    adjusted = stats.norm.cdf(z0 + (z0 + z) / (1 - accel * (z0 + z)))
    if not np.all(np.isfinite(adjusted)):
        return percentile, 'パーセンタイル'
    return tuple(float(v) for v in np.percentile(boots, 100 * adjusted)), 'BCa'


def delong_interval(matrix, alpha=ALPHA):
    """DeLong 型の分散による正規近似の区間（参考）。"""
    auc = _matrix_auc(matrix)
    n_pos, n_neg = matrix.shape
    if n_pos < 2 or n_neg < 2 or not np.isfinite(auc):
        return (float('nan'), float('nan')), float('nan')
    v10 = np.nanmean(matrix, axis=1)
    v01 = np.nanmean(matrix, axis=0)
    se = float(np.sqrt(np.var(v10, ddof=1) / n_pos + np.var(v01, ddof=1) / n_neg))
    z = stats.norm.ppf(1 - alpha / 2)
    return (max(0.0, auc - z * se), min(1.0, auc + z * se)), se


def mann_whitney_p(pos, neg):
    """片側 Mann-Whitney U 検定（陽性のスコアが高い）。同点がなければ正確な p 値。"""
    pos, neg = np.asarray(pos, float), np.asarray(neg, float)
    if not len(pos) or not len(neg):
        return float('nan'), ''
    ties = len(np.unique(np.concatenate([pos, neg]))) < len(pos) + len(neg)
    method = 'asymptotic' if ties else 'exact'
    result = stats.mannwhitneyu(pos, neg, alternative='greater', method=method)
    return float(result.pvalue), '正確' if method == 'exact' else '正規近似（同点あり）'


def proportion_ci(k, n, alpha=ALPHA):
    """Clopper-Pearson の正確な信頼区間。"""
    if n == 0:
        return float('nan'), float('nan')
    ci = stats.binomtest(int(k), int(n)).proportion_ci(confidence_level=1 - alpha, method='exact')
    return float(ci.low), float(ci.high)


def permutation_p(observed, null):
    """並べ替え検定の p 値（観測値以上になった回数 + 1）/（回数 + 1）。"""
    null = np.asarray([v for v in null if np.isfinite(v)], float)
    if not len(null) or not np.isfinite(observed):
        return float('nan')
    return float((np.sum(null >= observed - 1e-12) + 1) / (len(null) + 1))


# ============================================================
# ROC曲線・閾値
# ============================================================

def roc_points(labels, scores):
    """階段状ROCの点（偽陽性率, 真陽性率, 閾値）。平滑化しない。"""
    from sklearn.metrics import roc_curve
    fpr, tpr, thresholds = roc_curve(np.asarray(labels, bool), np.asarray(scores, float),
                                     drop_intermediate=False)
    return fpr, tpr, thresholds


def _tpr_on_grid(fpr, tpr, grid=FPR_GRID):
    """階段状ROCを偽陽性率の格子上で読む（その偽陽性率以下で届く最大の真陽性率）。"""
    index = np.searchsorted(fpr, grid, side='right') - 1
    return np.maximum.accumulate(tpr)[np.clip(index, 0, len(tpr) - 1)]


def roc_band(pos, neg, indices, alpha=ALPHA):
    """ブートストラップによる真陽性率の点ごとの95%帯。"""
    pos, neg = np.asarray(pos, float), np.asarray(neg, float)
    curves = []
    for i, j in zip(*indices):
        p, n = pos[i], neg[j]
        fpr, tpr, _ = roc_points(np.r_[np.ones(len(p)), np.zeros(len(n))], np.r_[p, n])
        curves.append(_tpr_on_grid(fpr, tpr))
    curves = np.array(curves)
    return np.percentile(curves, 100 * alpha / 2, axis=0), np.percentile(curves, 100 * (1 - alpha / 2), axis=0)


def threshold_metrics(labels, scores, threshold):
    labels = np.asarray(labels, bool)
    called = np.asarray(scores, float) >= threshold
    tp, fn = int(np.sum(called & labels)), int(np.sum(~called & labels))
    tn, fp = int(np.sum(~called & ~labels)), int(np.sum(called & ~labels))
    sens_ci, spec_ci = proportion_ci(tp, tp + fn), proportion_ci(tn, tn + fp)
    return {'threshold': float(threshold), 'tp': tp, 'fn': fn, 'tn': tn, 'fp': fp,
            'sensitivity': tp / (tp + fn) if tp + fn else float('nan'),
            'sensitivity_ci_low': sens_ci[0], 'sensitivity_ci_high': sens_ci[1],
            'specificity': tn / (tn + fp) if tn + fp else float('nan'),
            'specificity_ci_low': spec_ci[0], 'specificity_ci_high': spec_ci[1]}


def youden_threshold(labels, scores):
    fpr, tpr, thresholds = roc_points(labels, scores)
    finite = np.isfinite(thresholds)
    best = np.argmax(np.where(finite, tpr - fpr, -np.inf))
    return float(thresholds[best])


# ============================================================
# まとめ
# ============================================================

def analyze(scores, positive, n_boot=N_BOOTSTRAP, seed=0, permutation_null=None):
    """1つの陽性群について、AUC・信頼区間・検定・閾値の成績・ROC曲線をまとめる。"""
    per_sample = sample_scores(scores, positive)
    pos_names, neg_names, lpo = pair_matrix(scores, positive)
    by_name = per_sample.set_index('sample')['score']
    pos = by_name.reindex(pos_names).to_numpy(float)
    neg = by_name.reindex(neg_names).to_numpy(float)
    pooled = _concordance(pos, neg).astype(float)
    indices = bootstrap_indices(len(pos), len(neg), n_boot, seed)

    result = {'positive': positive, 'n_pos': len(pos), 'n_neg': len(neg),
              'pos_names': pos_names, 'neg_names': neg_names,
              'lpo_matrix': lpo, 'indices': indices, 'per_sample': per_sample,
              'n_pairs': int(np.isfinite(lpo).sum())}
    for name, matrix in (('lpo', lpo), ('pooled', pooled)):
        auc = _matrix_auc(matrix)
        boots = bootstrap_aucs(matrix, indices)
        (low, high), method = bca_interval(auc, boots, _jackknife(matrix))
        (d_low, d_high), se = delong_interval(matrix)
        result.update({f'{name}_auc': auc, f'{name}_ci_low': low, f'{name}_ci_high': high,
                       f'{name}_ci_method': method, f'{name}_boot': boots,
                       f'{name}_delong_low': d_low, f'{name}_delong_high': d_high, f'{name}_se': se})
    result['mw_p'], result['mw_method'] = mann_whitney_p(pos, neg)
    labels = np.r_[np.ones(len(pos), bool), np.zeros(len(neg), bool)]
    values = np.r_[pos, neg]
    result['roc'] = roc_points(labels, values)
    result['band'] = roc_band(pos, neg, indices)
    result['fixed'] = threshold_metrics(labels, values, FIXED_THRESHOLD)
    result['youden'] = threshold_metrics(labels, values, youden_threshold(labels, values))
    null = np.asarray(permutation_null if permutation_null is not None else [], float)
    result['permutation_null'] = null
    result['permutation_p'] = permutation_p(result['lpo_auc'], null) if len(null) else float('nan')
    return result


def compare(results, reference):
    """同じ添字のブートストラップで、各方法の leave-pair-out AUC と基準の方法との差を比べる（対応あり）。"""
    base = results[reference]
    rows = []
    for name, result in results.items():
        if name == reference:
            continue
        if result['pos_names'] != base['pos_names'] or result['neg_names'] != base['neg_names']:
            continue
        diff = result['lpo_auc'] - base['lpo_auc']
        boots = bootstrap_aucs(result['lpo_matrix'], base['indices']) - base['lpo_boot']
        jack = [a - b for a, b in zip(_jackknife(result['lpo_matrix']), _jackknife(base['lpo_matrix']))]
        (low, high), method = bca_interval(diff, boots, jack)
        boots = boots[np.isfinite(boots)]
        p = float(min(1.0, 2 * min(np.mean(boots <= 0), np.mean(boots >= 0)))) if len(boots) else float('nan')
        rows.append({'method': name, 'reference': reference, 'auc_difference': diff,
                     'ci_low': low, 'ci_high': high, 'ci_method': method, 'bootstrap_p_two_sided': p})
    return pd.DataFrame(rows)


def _fmt_ci(low, high):
    return f'[{low:.3f}〜{high:.3f}]' if np.isfinite(low) and np.isfinite(high) else '[計算不可]'


def _fmt_rate(metrics, key):
    k = metrics['tp'] if key == 'sensitivity' else metrics['tn']
    n = metrics['tp'] + metrics['fn'] if key == 'sensitivity' else metrics['tn'] + metrics['fp']
    return (f"{metrics[key]:.3f}（{k}/{n}） 95%CI {_fmt_ci(metrics[key + '_ci_low'], metrics[key + '_ci_high'])}"
            if n else '—')


def report_lines(result, label=''):
    """classification_report.txt に書く1陽性群ぶんの行。"""
    head = f"  陽性: {result['positive']}（{result['n_pos']}例） vs 陰性: その他（{result['n_neg']}例）"
    lines = [head + (f'　［{label}］' if label else '')]
    lines.append(f"  Leave-pair-out AUC（主指標・{result['n_pairs']}ペア）: {result['lpo_auc']:.3f}"
                 f" 95%CI {_fmt_ci(result['lpo_ci_low'], result['lpo_ci_high'])}（{result['lpo_ci_method']}）"
                 f" / DeLong型 {_fmt_ci(result['lpo_delong_low'], result['lpo_delong_high'])}")
    lines.append(f"  平均スコアAUC（ROC曲線）: {result['pooled_auc']:.3f}"
                 f" 95%CI {_fmt_ci(result['pooled_ci_low'], result['pooled_ci_high'])}（{result['pooled_ci_method']}）"
                 f" / DeLong型 {_fmt_ci(result['pooled_delong_low'], result['pooled_delong_high'])}")
    lines.append(f"  Mann-Whitney U（片側・{result['mw_method']}・参考）: p = {result['mw_p']:.4g}")
    if len(result['permutation_null']):
        null = result['permutation_null']
        lines.append(f"  並べ替え検定（{len(null)}回・総当たり全体をやり直し）: p = {result['permutation_p']:.4g}"
                     f"（入れ替え時のAUC 平均 {np.nanmean(null):.3f}、95%点 {np.nanpercentile(null, 95):.3f}）")
    else:
        lines.append('  並べ替え検定: 実施せず（学習設定「並べ替え検定の回数」で指定）')
    for key, title in (('fixed', f'スコア ≥ {FIXED_THRESHOLD:g}（事前の閾値）'),
                       ('youden', 'Youden最大点（参考：同じデータで選ぶため楽観的）')):
        m = result[key]
        lines.append(f"  {title} 閾値 {m['threshold']:.3f}: 感度 {_fmt_rate(m, 'sensitivity')} / "
                     f"特異度 {_fmt_rate(m, 'specificity')}")
    return lines


def summary_row(result, label=''):
    row = {'method': label, 'positive': result['positive'], 'n_pos': result['n_pos'], 'n_neg': result['n_neg'],
           'n_pairs': result['n_pairs']}
    for name in ('lpo', 'pooled'):
        for key in ('auc', 'ci_low', 'ci_high', 'ci_method', 'delong_low', 'delong_high', 'se'):
            row[f'{name}_{key}'] = result[f'{name}_{key}']
    row.update({'mann_whitney_p': result['mw_p'], 'permutation_n': len(result['permutation_null']),
                'permutation_p': result['permutation_p']})
    for key in ('fixed', 'youden'):
        for k, v in result[key].items():
            row[f'{key}_{k}'] = v
    return row


def plot_roc(results, output_path, title='ROC（サンプル単位）'):
    """階段状ROC（平均スコア）とブートストラップの95%帯を描く。results は [(ラベル, analyze の結果), ...]。"""
    import matplotlib
    matplotlib.use('Agg', force=False)
    import matplotlib.pyplot as plt
    from matplotlib import font_manager
    installed = {f.name for f in font_manager.fontManager.ttflist}
    fonts = [f for f in JAPANESE_FONTS if f in installed] + ['sans-serif']
    with plt.rc_context({'font.family': fonts, 'axes.unicode_minus': False}):
        fig, ax = plt.subplots(figsize=(6.4, 6.0))
        colors = plt.rcParams['axes.prop_cycle'].by_key().get('color', ['C0'])
        ax.plot([0, 1], [0, 1], color='0.6', linestyle='--', linewidth=1)
        for k, (label, result) in enumerate(results):
            color = colors[k % len(colors)]
            low, high = result['band']
            ax.fill_between(FPR_GRID, low, high, step='post', color=color, alpha=0.12 if len(results) > 1 else 0.2,
                            linewidth=0)
            fpr, tpr, _ = result['roc']
            name = f"{label} " if label else ''
            ax.step(fpr, tpr, where='post', color=color, linewidth=2,
                    label=(f"{name}{result['positive']}（{result['n_pos']}例 vs {result['n_neg']}例）\n"
                           f"LPO-AUC {result['lpo_auc']:.3f} {_fmt_ci(result['lpo_ci_low'], result['lpo_ci_high'])}"
                           f" / 平均スコアAUC {result['pooled_auc']:.3f}"))
            fixed = result['fixed']
            ax.plot(1 - fixed['specificity'], fixed['sensitivity'], 'o', color=color, markersize=7,
                    markeredgecolor='black')
        ax.set_xlim(-0.02, 1.02)
        ax.set_ylim(-0.02, 1.02)
        ax.set_aspect('equal')
        ax.set_xlabel('1 − 特異度（偽陽性率）')
        ax.set_ylabel('感度（真陽性率）')
        ax.set_title(title)
        ax.grid(alpha=0.3)
        ax.legend(loc='lower right', fontsize=8)
        ax.text(0.02, 0.98, f'● スコア≥{FIXED_THRESHOLD:g} の点 / 帯：ブートストラップ95%',
                transform=ax.transAxes, va='top', fontsize=8, color='0.3')
        fig.tight_layout()
        fig.savefig(output_path, dpi=150)
        plt.close(fig)


def write_outputs(directory, scores, group_order, label='', suffix='', permutation_null=None, seed=0):
    """ROCの図・表を directory に書き、(レポートの行, 結果の辞書 {陽性群: analyze の結果}) を返す。

    scores: 回 × テスト用サンプルの表（round, sample, group, score_<群名> ...）。
    permutation_null: {陽性群: 並べ替え時の leave-pair-out AUC の配列}（なければ None）。
    """
    from pathlib import Path
    directory = Path(directory)
    results = {p: analyze(scores, p, seed=seed, permutation_null=(permutation_null or {}).get(p))
               for p in positive_groups(group_order)}
    pd.concat([r['per_sample'].assign(positive_group=p) for p, r in results.items()], ignore_index=True) \
        .to_csv(directory / f'roc_sample_scores{suffix}.csv', index=False, encoding='utf-8-sig')
    pd.DataFrame([summary_row(r, label) for r in results.values()]) \
        .to_csv(directory / f'roc_summary{suffix}.csv', index=False, encoding='utf-8-sig')
    plot_roc([('', r) for r in results.values()], directory / f'roc_curve{suffix}.png',
             title='ROC（サンプル単位）' + (f'：{label}' if label else ''))
    lines = []
    for result in results.values():
        lines += report_lines(result, label)
    return lines, results


def explanation_lines():
    return ['  ※ ROC・AUCはサンプル（元サンプル）単位。各回のスコア＝そのサンプルのテストイベントの陽性確率の平均。',
            '  ※ Leave-pair-out AUC：各回で同じ学習器が出した陽性・陰性サンプルのスコアを比べた一致率（主指標）。',
            '  ※ 平均スコアAUC：各サンプルがテスト用になった全回のスコアの平均でROCを描いたもの。',
            '  ※ 95%CI は群ごとに復元抽出したブートストラップ。完全分離（AUC=1）では幅0になり参考になりません。']
