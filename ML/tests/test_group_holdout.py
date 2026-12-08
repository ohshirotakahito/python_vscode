"""各群1サンプルずつ抜く総当たり評価（common/group_holdout.py）。"""
import json
from pathlib import Path
import sys
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import group_holdout, training_core as core


@pytest.fixture(autouse=True)
def reset_settings():
    core.reset()
    yield
    core.reset()


def grouped(sizes=(5, 5)):
    groups = {name: [f'{name}{i}' for i in range(1, n + 1)] for name, n in zip(['KSN', 'KST', 'KSX'], sizes)}
    rng = np.random.default_rng(0)
    frame = pd.concat([pd.DataFrame({'sample': s, 'a': rng.normal(g, .3, 15), 'b': rng.normal(0, 1, 15)})
                       for g, members in enumerate(groups.values()) for s in members], ignore_index=True)
    core.configure(classification_mode='group', sample_groups=groups, split_mode='holdout_rounds',
                   max_rounds=3, n_cv_folds=2, early_stopping_rounds=2)
    return core.prepare_dataset(frame), groups


def test_rounds_are_every_one_per_group_combination():
    _, groups = grouped((5, 5))
    rounds = group_holdout.holdout_rounds(groups)
    assert len(rounds) == group_holdout.round_count(groups) == 25
    assert len({tuple(r.values()) for r in rounds}) == 25
    assert group_holdout.round_count({'A': ['1', '2', '3'], 'B': ['4', '5']}) == 6
    with pytest.raises(ValueError, match='2サンプル'):
        group_holdout.holdout_rounds({'A': ['1'], 'B': ['2', '3']})


@pytest.mark.parametrize('sizes', [(5, 5), (2, 3)])
def test_round_split_keeps_test_sources_out_of_training_and_cv(sizes):
    prepared, groups = grouped(sizes)
    test_sources = group_holdout.holdout_rounds(groups)[0]
    split = group_holdout.round_split(prepared, test_sources, core.current_settings())
    train, test = prepared.iloc[split['train']], prepared.iloc[split['test']]
    assert set(test.original_sample) == set(test_sources.values())
    assert not set(train.original_sample) & set(test.original_sample)
    for a, b in split['cv']:
        assert set(train.iloc[a]['sample']) == set(train.iloc[b]['sample']) == set(groups)
        if min(sizes) >= 3:
            assert not set(train.iloc[a].original_sample) & set(train.iloc[b].original_sample)


def test_make_split_refuses_holdout_and_sample_mode_rejects_it():
    prepared, _ = grouped()
    with pytest.raises(ValueError, match='group_holdout'):
        core.make_split(prepared)
    core.reset()
    with pytest.raises(ValueError):
        core.configure(split_mode='holdout_rounds')


def test_run_averages_round_f1_and_writes_report(tmp_path):
    prepared, groups = grouped((3, 2))
    selected_by_round = []

    def select(train_rows):
        selected_by_round.append(set(train_rows.original_sample))
        return ['b']

    from common import eval_viz
    with patch.object(eval_viz, 'plot_confusion_matrices'):
        directory = group_holdout.run(prepared, ['a'], ['b'], 'xgboost', 'rmb', sum(groups.values(), []),
                                      select_tsfresh=select, directory=tmp_path, timestamp='t')
    rounds = pd.read_csv(directory / 'holdout_rounds.csv')
    assert len(rounds) == 6 and len(selected_by_round) == 6
    for chosen, train_sources in zip(group_holdout.holdout_rounds(groups), selected_by_round):
        assert not train_sources & set(chosen.values())
    assert set(rounds.n_features) == {2}
    manifest = json.loads((directory / 'run_manifest.json').read_text(encoding='utf-8'))
    assert manifest['group_holdout']['n_rounds'] == 6
    assert manifest['group_holdout']['mean_macro_f1'] == pytest.approx(rounds.macro_f1.mean())
    samples = pd.read_csv(directory / 'holdout_round_samples.csv')
    assert len(samples) == 12
    summary = pd.read_csv(directory / 'holdout_sample_summary.csv')
    assert dict(zip(summary['sample'], summary['rounds'])) == {'KSN1': 2, 'KSN2': 2, 'KSN3': 2, 'KST1': 3, 'KST2': 3}
    report = (directory / 'classification_report.txt').read_text(encoding='utf-8')
    assert '評価方法: 各群1サンプルずつ抜く総当たり' in report
    assert '6通りの平均' in report and 'KSN1 / KST1' in report
    assert (tmp_path.parent / f'{tmp_path.name}.zip').exists()


def test_parallel_rounds_match_sequential_and_keep_round_order(tmp_path):
    prepared, groups = grouped((3, 3))
    from common import eval_viz
    tables = {}
    for parallel in (1, 3):
        core.configure(parallel_rounds=parallel)
        out = tmp_path / f'p{parallel}'
        out.mkdir()
        with patch.object(eval_viz, 'plot_confusion_matrices'):
            group_holdout.run(prepared, ['a', 'b'], [], 'lightgbm', 'rmb', sum(groups.values(), []),
                              directory=out, timestamp='t')
        tables[parallel] = pd.read_csv(out / 'holdout_rounds.csv')
        manifest = json.loads((out / 'run_manifest.json').read_text(encoding='utf-8'))
        assert manifest['group_holdout']['parallel_rounds'] == parallel
    assert tables[3]['round'].tolist() == list(range(1, 10))
    assert tables[3]['test_samples'].tolist() == tables[1]['test_samples'].tolist()
    np.testing.assert_allclose(tables[3]['macro_f1'], tables[1]['macro_f1'], atol=0.05)


def test_cancel_stops_remaining_rounds(tmp_path):
    prepared, groups = grouped((5, 5))
    core.configure(parallel_rounds=2)
    started = []

    class Cancelled(Exception):
        pass

    def select(train_rows):
        started.append(1)
        return []

    def progress(current, total, message):
        if started:
            raise Cancelled()

    with pytest.raises(Cancelled):
        group_holdout.run(prepared, ['a'], ['b'], 'xgboost', 'rmb', sum(groups.values(), []),
                          select_tsfresh=select, progress_callback=progress, directory=tmp_path, timestamp='t')
    assert len(started) < 25
    assert not (tmp_path / 'holdout_rounds.csv').exists()


def test_parallel_rounds_setting_is_validated():
    with pytest.raises(ValueError):
        core.configure(parallel_rounds=0)


def test_estimate_finish_uses_average_round_time():
    from datetime import datetime
    now = datetime(2026, 12, 5, 14, 0)
    assert '1回目' in group_holdout.estimate_finish(30, 0, 25, now)
    assert group_holdout.estimate_finish(300, 25, 25, now) == ''
    text = group_holdout.estimate_finish(600, 5, 25, now)   # 1回2分 → 残り20回で40分
    assert '約40分' in text and '14:40' in text
    text = group_holdout.estimate_finish(3600, 1, 25, now)  # 残り24時間 → 翌日
    assert '約24時間0分' in text and '12/06 14:00' in text
    assert '1分未満' in group_holdout.estimate_finish(10, 24, 25, now)


def test_progress_messages_show_percent_and_eta(tmp_path):
    prepared, groups = grouped((2, 2))
    messages = []
    from common import eval_viz
    with patch.object(eval_viz, 'plot_confusion_matrices'):
        group_holdout.run(prepared, ['a'], [], 'xgboost', 'rmb', sum(groups.values(), []),
                          progress_callback=lambda c, t, m: messages.append(m), directory=tmp_path, timestamp='t')
    assert '0/4 完了（0%' in messages[0] and '1回目' in messages[0]
    assert any('完了（25%' in m and '終了見込み' in m for m in messages)


def test_selection_jobs_split_cpu_between_parallel_rounds_and_chunks():
    # 4並列・CPU並列数14・63列（50列ずつ）→ 1回2プロセス（以前は1回14プロセス × 4 = 56）
    assert group_holdout.selection_jobs(14, 4, 63, 50) == 2
    assert group_holdout.selection_jobs(14, 4, 780, 50) == 3      # 14 // 4
    assert group_holdout.selection_jobs(14, 1, 780, 50) == 14
    assert group_holdout.selection_jobs(14, 4, 40, 50) == 0       # 塊1つ → プロセスを起動しない
    assert group_holdout.selection_jobs(4, 12, 780, 50) == 0      # 1回あたり1未満 → 逐次


def test_run_limits_tsfresh_selector_processes_when_parallel(tmp_path):
    prepared, groups = grouped((2, 2))
    core.configure(parallel_rounds=4)
    selector = group_holdout.tsfresh_selector(['b'] * 63, True, 14, 50)
    assert group_holdout.limit_selector(selector, 4).n_jobs == 2
    assert group_holdout.limit_selector(print, 4) is print         # 独自の関数はそのまま
    used = []

    def fake_select(train_rows, columns, n_jobs, chunksize):
        used.append(n_jobs)
        return ['b']

    from common import data_pipeline, eval_viz
    with patch.object(eval_viz, 'plot_confusion_matrices'), \
            patch.object(data_pipeline, 'apply_tsfresh_feature_selection', fake_select):
        group_holdout.run(prepared, ['a'], ['b'], 'xgboost', 'rmb', sum(groups.values(), []),
                          select_tsfresh=group_holdout.tsfresh_selector(['b'], True, 14, 50),
                          directory=tmp_path, timestamp='t')
    assert used == [0, 0, 0, 0]                                    # 1列 → 逐次
