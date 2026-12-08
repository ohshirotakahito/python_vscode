"""小標本向けのサンプル単位ROC（common/roc_small.py）と、総当たり評価への組み込み。"""
import itertools
import json
from pathlib import Path
import sys
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest
from scipy import stats
from sklearn.metrics import roc_auc_score

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import group_holdout, roc_small, training_core as core  # noqa: E402


def round_scores(pos, neg, noise=0.0, seed=0, positive='G1a', negative='G2b'):
    """総当たり（陽性1 + 陰性1 を抜く全組み合わせ）の各回のスコア表を作る。"""
    rng = np.random.default_rng(seed)
    rows = []
    for number, (p, n) in enumerate(itertools.product(sorted(pos), sorted(neg)), start=1):
        for name, group, base in ((p, positive, pos[p]), (n, negative, neg[n])):
            value = float(np.clip(base + rng.normal(0, noise), 0, 1)) if noise else base
            rows.append({'round': number, 'sample': name, 'group': group,
                         roc_small.score_column(positive): value, roc_small.score_column(negative): 1 - value})
    return pd.DataFrame(rows)


def test_positive_groups_binary_uses_first_group_and_multi_uses_each():
    assert roc_small.positive_groups(['G1a', 'G2b']) == ['G1a']
    assert roc_small.positive_groups(['A', 'B', 'C']) == ['A', 'B', 'C']


def test_lpo_auc_counts_each_round_pair_with_ties_as_half():
    scores = round_scores({'CA1': 0.9, 'CA2': 0.4}, {'CT1': 0.4, 'CT2': 0.2})
    names_pos, names_neg, matrix = roc_small.pair_matrix(scores, 'G1a')
    assert names_pos == ['CA1', 'CA2'] and names_neg == ['CT1', 'CT2']
    np.testing.assert_array_equal(matrix, [[1, 1], [0.5, 1]])
    assert roc_small.lpo_auc(scores, 'G1a') == pytest.approx(3.5 / 4)


def test_lpo_uses_the_same_rounds_model_even_when_mean_scores_disagree():
    # 回ごとに尺度がずれる：CA1 は CT1 と同じ回では勝つが、平均スコアでは負ける
    scores = pd.DataFrame([
        {'round': 1, 'sample': 'CA1', 'group': 'P', 'score_P': 0.30},
        {'round': 1, 'sample': 'CT1', 'group': 'N', 'score_P': 0.20},
        {'round': 2, 'sample': 'CA1', 'group': 'P', 'score_P': 0.50},
        {'round': 2, 'sample': 'CT2', 'group': 'N', 'score_P': 0.40},
    ])
    assert roc_small.lpo_auc(scores, 'P') == 1.0
    per_sample = roc_small.sample_scores(scores, 'P').set_index('sample')
    assert per_sample.loc['CA1', 'score'] == pytest.approx(0.40)
    assert per_sample.loc['CA1', 'rounds'] == 2 and bool(per_sample.loc['CA1', 'positive'])


def test_pooled_auc_matches_sklearn_on_mean_scores():
    rng = np.random.default_rng(1)
    pos = {f'CA{i}': float(v) for i, v in enumerate(rng.uniform(0.3, 0.9, 10), start=1)}
    neg = {f'CT{i}': float(v) for i, v in enumerate(rng.uniform(0.1, 0.7, 20), start=1)}
    scores = round_scores(pos, neg, noise=0.05)
    result = roc_small.analyze(scores, 'G1a', n_boot=300)
    table = result['per_sample']
    assert result['pooled_auc'] == pytest.approx(roc_auc_score(table['positive'], table['score']))
    assert result['n_pos'] == 10 and result['n_neg'] == 20 and result['n_pairs'] == 200
    assert result['lpo_ci_low'] <= result['lpo_auc'] <= result['lpo_ci_high']
    assert result['pooled_ci_low'] <= result['pooled_auc'] <= result['pooled_ci_high']
    low, high = result['band']
    assert np.all(low <= high) and low.shape == roc_small.FPR_GRID.shape


def test_bca_interval_agrees_with_scipy_bootstrap():
    rng = np.random.default_rng(3)
    pos, neg = rng.normal(1.0, 1, 10), rng.normal(0, 1, 20)
    matrix = roc_small._concordance(pos, neg).astype(float)
    auc = matrix.mean()
    boots = roc_small.bootstrap_aucs(matrix, roc_small.bootstrap_indices(10, 20, 9999, seed=5))
    (low, high), method = roc_small.bca_interval(auc, boots, roc_small._jackknife(matrix))

    def statistic(x, y, axis=-1):
        return (np.subtract.outer(x, y) > 0).mean() if x.ndim == 1 else np.array(
            [(np.subtract.outer(a, b) > 0).mean() for a, b in zip(x, y)])
    reference = stats.bootstrap((pos, neg), statistic, vectorized=False, n_resamples=9999,
                                method='BCa', random_state=7).confidence_interval
    assert method == 'BCa'
    assert low == pytest.approx(reference.low, abs=0.03) and high == pytest.approx(reference.high, abs=0.03)


def test_perfect_separation_falls_back_and_mann_whitney_is_exact():
    pos = {f'CA{i}': 0.6 + i / 100 for i in range(1, 11)}
    neg = {f'CT{i}': 0.1 + i / 100 for i in range(1, 21)}
    result = roc_small.analyze(round_scores(pos, neg), 'G1a', n_boot=200)
    assert result['lpo_auc'] == result['pooled_auc'] == 1.0
    assert 'パーセンタイル' in result['lpo_ci_method']
    # 完全分離の正確な片側 p 値は 1 / C(30, 10)
    assert result['mw_method'] == '正確'
    assert result['mw_p'] == pytest.approx(1 / 30045015)
    fixed = result['fixed']
    assert (fixed['tp'], fixed['fn'], fixed['tn'], fixed['fp']) == (10, 0, 20, 0)
    # 10/10 の Clopper-Pearson 下限は 0.025^(1/10)
    assert fixed['sensitivity_ci_low'] == pytest.approx(0.025 ** 0.1, abs=1e-4)


def test_permutation_p_counts_null_at_least_observed():
    assert roc_small.permutation_p(0.9, [0.5, 0.6, 0.95, 0.9]) == pytest.approx(3 / 5)
    assert roc_small.permutation_p(0.9, []) != roc_small.permutation_p(0.9, [])  # NaN


def test_compare_uses_paired_bootstrap():
    pos = {f'CA{i}': 0.5 + i / 50 for i in range(1, 6)}
    neg = {f'CT{i}': 0.3 + i / 30 for i in range(1, 8)}
    a = roc_small.analyze(round_scores(pos, neg), 'G1a', n_boot=300)
    b = roc_small.analyze(round_scores(pos, neg), 'G1a', n_boot=300)
    table = roc_small.compare({'a': a, 'b': b}, 'a')
    assert table.loc[0, 'auc_difference'] == 0
    assert table.loc[0, 'ci_low'] == table.loc[0, 'ci_high'] == 0


def test_write_outputs_and_multi_group(tmp_path):
    rows = []
    groups = {'A': ['A1', 'A2'], 'B': ['B1', 'B2'], 'C': ['C1', 'C2']}
    for number, chosen in enumerate(itertools.product(*groups.values()), start=1):
        for sample in chosen:
            g = sample[0]
            rows.append({'round': number, 'sample': sample, 'group': g,
                         **{f'score_{h}': 0.8 if h == g else 0.1 for h in groups}})
    lines, results = roc_small.write_outputs(tmp_path, pd.DataFrame(rows), list(groups))
    assert set(results) == {'A', 'B', 'C'}
    assert all(r['lpo_auc'] == 1.0 for r in results.values())
    for name in ('roc_curve.png', 'roc_summary.csv', 'roc_sample_scores.csv'):
        assert (tmp_path / name).exists()
    assert len(pd.read_csv(tmp_path / 'roc_summary.csv')) == 3
    assert any('Leave-pair-out AUC' in line for line in lines)


# ============================================================
# 総当たり評価への組み込み
# ============================================================

@pytest.fixture(autouse=True)
def reset_settings():
    core.reset()
    yield
    core.reset()


def grouped(sizes=(3, 2)):
    groups = {name: [f'{name}{i}' for i in range(1, n + 1)] for name, n in zip(['G1a', 'G2b'], sizes)}
    rng = np.random.default_rng(0)
    frame = pd.concat([pd.DataFrame({'sample': s, 'a': rng.normal(g, .3, 15), 'b': rng.normal(0, 1, 15)})
                       for g, members in enumerate(groups.values()) for s in members], ignore_index=True)
    core.configure(classification_mode='group', sample_groups=groups, split_mode='holdout_rounds',
                   max_rounds=3, n_cv_folds=2, early_stopping_rounds=2)
    return core.prepare_dataset(frame), groups


def test_permuted_groups_keep_sizes_and_members():
    groups = {'G1a': ['CA1', 'CA2'], 'G2b': ['CT1', 'CT2', 'CT3']}
    shuffled = group_holdout.permuted_groups(groups, np.random.default_rng(0))
    assert list(shuffled) == ['G1a', 'G2b']
    assert [len(v) for v in shuffled.values()] == [2, 3]
    assert sorted(sum(shuffled.values(), [])) == sorted(sum(groups.values(), []))


def test_permutations_setting_is_validated():
    with pytest.raises(ValueError):
        core.configure(roc_permutations=-1)
    core.configure(roc_permutations=5)
    assert core.current_settings()['roc_permutations'] == 5


def test_holdout_run_writes_sample_level_roc(tmp_path):
    prepared, groups = grouped((3, 2))
    from common import eval_viz
    with patch.object(eval_viz, 'plot_confusion_matrices'):
        directory = group_holdout.run(prepared, ['a', 'b'], [], 'lightgbm', 'rmb', sum(groups.values(), []),
                                      directory=tmp_path, timestamp='t')
    samples = pd.read_csv(directory / 'holdout_round_samples.csv')
    assert {'score_G1a', 'score_G2b'} <= set(samples.columns)
    np.testing.assert_allclose(samples['score_G1a'] + samples['score_G2b'], 1, atol=1e-6)
    summary = pd.read_csv(directory / 'roc_summary.csv')
    assert summary['positive'].tolist() == ['G1a'] and summary.loc[0, 'n_pairs'] == 6
    assert (directory / 'roc_curve.png').exists()
    assert not (directory / 'roc_permutation_null.csv').exists()
    report = (directory / 'classification_report.txt').read_text(encoding='utf-8')
    assert 'サンプル単位のROC' in report and 'Leave-pair-out AUC' in report and '並べ替え検定: 実施せず' in report
    manifest = json.loads((directory / 'run_manifest.json').read_text(encoding='utf-8'))
    assert manifest['group_holdout']['roc']['G1a']['lpo_auc'] == pytest.approx(summary.loc[0, 'lpo_auc'])


def test_holdout_run_permutation_test_repeats_all_rounds(tmp_path):
    prepared, groups = grouped((2, 2))
    core.configure(roc_permutations=2)
    progress = []
    selected = []
    from common import eval_viz
    with patch.object(eval_viz, 'plot_confusion_matrices'):
        directory = group_holdout.run(prepared, ['a'], ['b'], 'xgboost', 'rmb', sum(groups.values(), []),
                                      select_tsfresh=lambda rows: selected.append(1) or ['b'],
                                      progress_callback=lambda c, t, m: progress.append((c, t, m)),
                                      directory=tmp_path, timestamp='t')
    assert len(selected) == 4 * 3          # 本番1回 + 並べ替え2回、各4通り
    assert progress[-1][1] == 4 * 3 + 1
    assert any('並べ替え検定 2/2' in m for _, _, m in progress)
    null = pd.read_csv(directory / 'roc_permutation_null.csv')
    assert len(null) == 2 and 'lpo_auc_G1a' in null
    summary = pd.read_csv(directory / 'roc_summary.csv')
    assert summary.loc[0, 'permutation_n'] == 2 and 0 < summary.loc[0, 'permutation_p'] <= 1
    assert len(pd.read_csv(directory / 'holdout_rounds.csv')) == 4   # 結果は本番の回だけ
