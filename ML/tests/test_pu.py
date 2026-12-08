import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common import pu

FAST = {'n_estimators': 80, 'max_depth': 3, 'n_iter': 3, 'n_jobs': 2}


def _noise(n, rng):
    """ノイズ：原点付近。"""
    return rng.normal(0.0, 1.0, (n, 2))


def _target(n, rng):
    """対象物：離れた位置（ノイズの片側には現れない＝識別できる条件を満たす）。"""
    return rng.normal(3.0, 1.0, (n, 2))


def _sample(n, kappa, rng):
    n_noise = int(round(n * kappa))
    x = np.vstack([_noise(n_noise, rng), _target(n - n_noise, rng)])
    is_noise = np.r_[np.ones(n_noise, bool), np.zeros(n - n_noise, bool)]
    order = rng.permutation(n)
    return x[order], is_noise[order]


def test_bbe_recovers_proportion_from_scores_with_pure_top_bin():
    rng = np.random.default_rng(0)
    kappa = 0.4
    p = rng.uniform(0, 1, 20000)
    n_noise = int(20000 * kappa)
    u = np.r_[rng.uniform(0, 1, n_noise), rng.uniform(0, 0.5, 20000 - n_noise)]
    result = pu.bbe_estimate(p, u)
    assert result['kappa'] == pytest.approx(kappa, abs=0.03)
    assert result['threshold'] >= 0.5


def test_bbe_rejects_too_few_events():
    with pytest.raises(ValueError):
        pu.bbe_estimate([0.5], [0.1, 0.2])


@pytest.mark.parametrize('kappa', [0.3, 0.7])
def test_estimate_noise_fraction_recovers_kappa(kappa):
    rng = np.random.default_rng(1)
    x_sample, _ = _sample(6000, kappa, rng)
    result = pu.estimate_noise_fraction(_noise(4000, rng), x_sample, params=FAST)
    assert result['kappa'] == pytest.approx(kappa, abs=0.05)
    assert result['pi'] == pytest.approx(1 - result['kappa'])
    assert [h['step'] for h in result['history']][0] == 'ブランク対試料'
    assert len(result['history']) == 1 + FAST['n_iter']


def test_blank_against_blank_gives_almost_all_noise():
    rng = np.random.default_rng(2)
    result = pu.estimate_noise_fraction(_noise(3000, rng), _noise(3000, rng), params=FAST)
    assert result['kappa'] >= 0.9


def test_score_events_separates_noise_from_target():
    rng = np.random.default_rng(3)
    kappa = 0.5
    x_sample, is_noise = _sample(6000, kappa, rng)
    result = pu.estimate_noise_fraction(_noise(4000, rng), x_sample, params=FAST)
    x_new, truth = _sample(4000, kappa, rng)
    scores = pu.score_events(result, x_new)
    assert scores['is_noise'].mean() == pytest.approx(kappa, abs=0.06)
    assert (scores['is_noise'] == truth).mean() >= 0.9
    prob = scores['noise_probability']
    assert prob[truth].mean() > 0.8 and prob[~truth].mean() < 0.2
    assert prob.mean() == pytest.approx(kappa, abs=0.06)


def test_split_by_groups_keeps_files_disjoint():
    rng = np.random.default_rng(4)
    groups = np.repeat([f'f{i}' for i in range(5)], 10)
    train, hold = pu._split(50, groups, 0.3, rng)
    assert not set(groups[train]) & set(groups[hold])
    assert len(train) + len(hold) == 50
    with pytest.raises(ValueError):
        pu._split(10, ['only'] * 10, 0.3, rng)


def test_estimate_with_file_groups():
    rng = np.random.default_rng(5)
    x_sample, _ = _sample(6000, 0.6, rng)
    result = pu.estimate_noise_fraction(
        _noise(4000, rng), x_sample, params=FAST,
        blank_groups=np.repeat([f'b{i}' for i in range(8)], 500),
        sample_groups=np.repeat([f's{i}' for i in range(6)], 1000))
    assert result['kappa'] == pytest.approx(0.6, abs=0.06)
    assert result['n_sample_holdout'] % 1000 == 0


def test_spike_in_follows_expected_kappa():
    rng = np.random.default_rng(6)
    x_sample, _ = _sample(4000, 0.4, rng)
    rows = pu.spike_in_check(_noise(3000, rng), x_sample, _noise(3000, rng),
                             fractions=(0.25, 0.5), params=FAST)
    assert [r['added_events'] for r in rows] == [0, 1000, 2000]
    estimates = [r['estimated_kappa'] for r in rows]
    assert estimates == sorted(estimates)
    for row in rows[1:]:
        assert row['estimated_kappa'] == pytest.approx(row['expected_kappa'], abs=0.06)


def test_rejects_mismatched_columns():
    with pytest.raises(ValueError):
        pu.estimate_noise_fraction(np.zeros((10, 2)), np.zeros((10, 3)))
