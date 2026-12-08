# -*- coding: utf-8 -*-
"""グループ別分類の「各群1サンプルずつ抜く総当たり」評価。

各群から元サンプルを1つずつテスト用に抜き、残りの元サンプルで学習して、抜いたサンプルの
イベントで Macro F1 を出す。これを全組み合わせ（各群のサンプル数の積）で繰り返し、平均する。

  例）KSN1-5 と KST1-5 → 5 × 5 = 25通り。各回は 4+4 サンプルで学習し、1+1 サンプルでテスト。

アルゴリズム・クラスの偏りへの対処・ハイパーパラメータ探索・特徴量選択は通常の学習と同じ
（common/training_core.train_classifier を各回で呼ぶ）。tsfresh特徴量選択とCVは、その回の
学習用サンプルだけで行い、テスト用サンプルの情報は混ぜない。
各回で学習器を作り直すため、学習器（⑤ 混合予測で使うモデル）は保存しない。

各回は互いに独立なので、学習設定 parallel_rounds の数だけスレッドで同時に学習する。
XGBoost・LightGBM・RandomForest・tsfresh の重い計算はPythonのロックを外して動くため、
スレッドでも複数コアを使える（プロセスと違ってデータをコピーしない）。
"""

import itertools
import os
import shutil
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

import numpy as np
import pandas as pd
from sklearn.model_selection import StratifiedKFold

from common import paths, roc_small, training_core
from common.eta import estimate_finish  # noqa: F401  （従来どおり group_holdout.estimate_finish でも使える）

SPLIT_MODE = 'holdout_rounds'
MIN_SOURCES = 2   # 各群：テスト用1 + 学習用1以上


def requested():
    """現在の学習設定が総当たり評価か。"""
    return training_core.current_settings()['split_mode'] == SPLIT_MODE


def selection_jobs(n_jobs, parallel, n_columns, chunksize):
    """総当たりの1回で tsfresh 特徴量選択に使うプロセス数（0＝プロセスを起動せず逐次）。

    同時に学習する回それぞれがプロセスを起動するため、CPU並列数を同時実行数で割る。
    さらに、列の塊（chunksize 列ずつ）の数より多く起動しても遊ぶだけなので、塊の数で抑える。
    以前は各回が CPU並列数ぶん起動し（例：4並列 × 14 = 56プロセス）、メモリ不足で落ちていた。
    """
    budget = max(1, int(n_jobs) // max(1, int(parallel)))
    chunks = max(1, -(-int(n_columns) // max(1, int(chunksize))))
    jobs = min(budget, chunks)
    return 0 if jobs <= 1 else jobs


class TsfreshSelector:
    """各回の学習用の行だけで tsfresh 特徴量を選ぶ（呼び出し：selector(train_rows) -> 選んだ列）。"""

    def __init__(self, tsfresh_columns, n_jobs, chunksize):
        self.columns, self.n_jobs, self.chunksize = list(tsfresh_columns), n_jobs, chunksize

    def __call__(self, train_rows):
        from common.data_pipeline import apply_tsfresh_feature_selection
        return apply_tsfresh_feature_selection(train_rows, self.columns, n_jobs=self.n_jobs,
                                               chunksize=self.chunksize)

    def for_parallel(self, parallel):
        """同時に parallel 回学習するときの、1回あたりのプロセス数に抑えた選択関数。"""
        return TsfreshSelector(self.columns, selection_jobs(self.n_jobs, parallel, len(self.columns),
                                                            self.chunksize), self.chunksize)


def tsfresh_selector(tsfresh_columns, enabled, n_jobs, chunksize):
    """各回の学習用の行だけでtsfresh特徴量を選ぶ関数（選択しない設定なら None）。"""
    if not enabled or not tsfresh_columns:
        return None
    return TsfreshSelector(tsfresh_columns, n_jobs, chunksize)


def limit_selector(select_tsfresh, parallel):
    """選択関数が TsfreshSelector なら、同時実行数に合わせてプロセス数を抑える（それ以外はそのまま）。"""
    limit = getattr(select_tsfresh, 'for_parallel', None)
    return limit(parallel) if limit is not None else select_tsfresh


def round_count(groups):
    """総当たりの回数（各群のサンプル数の積）。"""
    return int(np.prod([len(members) for members in groups.values()])) if groups else 0


def holdout_rounds(groups):
    """[(群名→テスト用サンプル の辞書), ...] を決まった順番で返す。"""
    names = list(groups)
    for members in groups.values():
        if len(members) < MIN_SOURCES:
            raise ValueError('総当たり評価には各群2サンプル以上が必要です（テスト用1、学習用1以上）。')
    return [dict(zip(names, chosen)) for chosen in itertools.product(*[sorted(groups[n]) for n in names])]


def round_split(dnf, test_sources, cfg):
    """1回分の分割。学習用内のCVも元サンプル単位で分ける（学習用が各群1サンプルならイベント単位）。"""
    source = dnf['original_sample'].astype(str).to_numpy()
    labels = dnf['sample'].astype(str).to_numpy()
    test_mask = np.isin(source, list(test_sources.values()))
    train, test = np.flatnonzero(~test_mask), np.flatnonzero(test_mask)
    train_sources = {g: sorted(np.unique(source[train][labels[train] == g])) for g in sorted(set(labels))}
    fewest = min(len(members) for members in train_sources.values())
    if fewest >= 2:
        n_folds = min(int(cfg['n_cv_folds']), fewest)
        cv = []
        for fold in range(n_folds):
            valid_sources = np.concatenate([np.array_split(np.array(m), n_folds)[fold]
                                            for m in train_sources.values()])
            valid = np.isin(source[train], valid_sources)
            cv.append((np.flatnonzero(~valid), np.flatnonzero(valid)))
        cv_unit = '元サンプル単位'
    else:
        y = labels[train]
        n_folds = max(2, min(int(cfg['n_cv_folds']), int(pd.Series(y).value_counts().min())))
        cv = list(StratifiedKFold(n_folds, shuffle=True, random_state=cfg['random_state'])
                  .split(np.zeros(len(train)), y))
        cv_unit = 'イベント単位（学習用が各群1サンプルのため）'
    info = {'split_unit': '各群1サンプルずつ抜く総当たり', 'test_samples': sorted(test_sources.values()),
            'train_samples': sorted(s for m in train_sources.values() for s in m),
            'train_events': int(len(train)), 'test_events': int(len(test)),
            'n_cv_folds': len(cv), 'cv_unit': cv_unit}
    return {'train': train, 'test': test, 'cv': cv, 'info': info}


def summarize_round(number, test_sources, result, dnf, split):
    """1回分の結果を、回の行と（テスト用）サンプルごとの行にまとめる。"""
    le = result['le']
    source = dnf.iloc[split['test']]['original_sample'].astype(str).to_numpy()
    truth = le.inverse_transform(result['y_test'])
    predicted = le.inverse_transform(result['y_pred'])
    row = {'round': number, 'test_samples': ' / '.join(test_sources[g] for g in test_sources),
           'macro_f1': float(result['macro_f1']),
           **{f'f1_{g}': float(f) for g, f in result['per_class_f1'].items()},
           'test_events': int(len(truth)), 'cv_macro_f1': float(result['cv_macro_f1']),
           'selected_candidate': result['selected_candidate'], 'n_features': len(result['feature_columns'])}
    proba = result.get('y_proba')
    samples = []
    for group, sample in test_sources.items():
        mask = source == sample
        votes = pd.Series(predicted[mask]).value_counts()
        majority = str(votes.index[0]) if len(votes) else ''
        samples.append({'round': number, 'sample': sample, 'group': group, 'events': int(mask.sum()),
                        'accuracy': float((predicted[mask] == truth[mask]).mean()) if mask.any() else np.nan,
                        'majority_prediction': majority, 'majority_correct': majority == group})
        # ROC用：そのサンプルのテストイベントの各群の確率の平均（サンプル単位のスコア）
        for k, name in enumerate(le.classes_):
            samples[-1][roc_small.score_column(name)] = (float(proba[mask, k].mean())
                                                         if proba is not None and mask.any() else np.nan)
        row[f'accuracy_{sample}'] = samples[-1]['accuracy']
    return row, samples


def score_table(samples, groups):
    """ROC用の表（回・サンプル・群・各群のスコア）。"""
    columns = ['round', 'sample', 'group'] + [roc_small.score_column(g) for g in groups]
    return samples[[c for c in columns if c in samples.columns]]


def permuted_groups(groups, rng):
    """群の大きさを保ったまま、元サンプルを群に無作為に割り当て直す（並べ替え検定用）。"""
    members = rng.permutation(sorted(s for m in groups.values() for s in m))
    result, start = {}, 0
    for name, original in groups.items():
        result[name] = sorted(str(s) for s in members[start:start + len(original)])
        start += len(original)
    return result


def build_report(cfg, rounds, samples, algorithm, feature_set, settings_note='', roc_lines=()):
    """classification_report.txt の先頭に書く総当たりの要約。"""
    f1 = rounds['macro_f1']
    lines = ['分類単位: グループ別']
    lines += [f'{name}: {", ".join(members)}' for name, members in cfg['sample_groups'].items()]
    lines += ['評価方法: 各群1サンプルずつ抜く総当たり', f'学習アルゴリズム: {feature_set} + {algorithm}']
    if settings_note:
        lines.append(settings_note)
    lines += ['',
              f'■ グループの識別能（{len(rounds)}通りの平均）',
              f'  Macro F1（イベント単位）: 平均 {f1.mean():.4f} ± 標準偏差 {f1.std(ddof=0):.4f}'
              f'（中央値 {f1.median():.4f}、最小 {f1.min():.4f}、最大 {f1.max():.4f}）']
    for column in [c for c in rounds.columns if c.startswith('f1_')]:
        lines.append(f'  {column[3:]} のF1: 平均 {rounds[column].mean():.4f}')
    majority = samples['majority_correct'].mean()
    lines += [f'  サンプル単位の多数決で正解した割合: {majority:.1%}'
              f'（{int(samples["majority_correct"].sum())}/{len(samples)}）', '',
              '■ 組み合わせごとのMacro F1（テスト用サンプル）']
    lines += [f'  {int(r["round"]):>3}. {r["test_samples"]}: {r["macro_f1"]:.4f}' for _, r in rounds.iterrows()]
    lines += ['', '■ サンプルごとの成績（テスト用になった回の平均）']
    per_sample = sample_summary(samples)
    for _, r in per_sample.iterrows():
        lines.append(f'  {r["sample"]}（{r["group"]}）: イベント正解率 {r["mean_accuracy"]:.1%} / '
                     f'多数決で正解 {int(r["majority_correct"])}/{int(r["rounds"])}回')
    if roc_lines:
        lines += ['', '■ サンプル単位のROC（roc_curve.png / roc_summary.csv / roc_sample_scores.csv）']
        lines += list(roc_lines)
    lines += ['', '■ 全回のテストイベントを合わせた分類レポート（混同行列も全回の合計）', '']
    return '\n'.join(lines) + '\n'


def sample_summary(samples):
    return (samples.groupby(['sample', 'group'], sort=True)
            .agg(rounds=('round', 'size'), mean_accuracy=('accuracy', 'mean'),
                 majority_correct=('majority_correct', 'sum'))
            .reset_index())


def _execute_rounds(dnf, plan, meta_columns, tsfresh_columns, algorithm, cfg, select_tsfresh, n_jobs,
                    parallel, threads, on_progress, name='総当たり'):
    """plan の各回を学習し、{回番号: (回の行, サンプルの行, le, y_test, y_pred)} を返す。

    on_progress(完了した回数, 学習中の回の説明) を1秒ごとに呼ぶ（中止の要求もここで受け取る）。
    """
    stop = threading.Event()
    running, lock = {}, threading.Lock()

    def one_round(number, test_sources):
        if stop.is_set():
            return None
        label = ' / '.join(test_sources.values())
        with lock:
            running[number] = label
        try:
            split = round_split(dnf, test_sources, cfg)
            selected = list(tsfresh_columns)
            if select_tsfresh is not None and selected:
                selected = list(select_tsfresh(dnf.iloc[split['train']]))
            columns = list(dict.fromkeys(list(meta_columns) + selected))
            if not columns:
                raise ValueError(f'{label} をテスト用にした回で、学習に使える特徴量がありません。')
            result = training_core.train_classifier(dnf, columns, algorithm, split, settings=cfg,
                                                    feature_set_name=f'{name}{number}', n_jobs=n_jobs,
                                                    threads=threads)
            row, rows = summarize_round(number, test_sources, result, dnf, split)
            print(f'[{name} {number}/{len(plan)}] テスト用 {label}: Macro F1={row["macro_f1"]:.4f}')
            return row, rows, result['le'], result['y_test'], result['y_pred']
        finally:
            with lock:
                running.pop(number, None)

    def now():
        with lock:
            return ', '.join(running[n] for n in sorted(running))

    outputs = {}
    executor = ThreadPoolExecutor(max_workers=parallel, thread_name_prefix='holdout')
    try:
        pending = {executor.submit(one_round, number, test_sources)
                   for number, test_sources in enumerate(plan, start=1)}
        on_progress(0, now())
        while pending:
            # 1秒ごとに進捗を更新する（中止の要求もここで受け取る）
            finished, pending = wait(pending, timeout=1, return_when=FIRST_COMPLETED)
            for future in finished:
                output = future.result()  # 学習中のエラーはここで伝わる
                outputs[output[0]['round']] = output
            on_progress(len(outputs), now())
    except BaseException:
        # 中止・エラー時は未着手の回を取り消し、学習中の回が終わるのを待つ
        stop.set()
        executor.shutdown(wait=True, cancel_futures=True)
        raise
    executor.shutdown()
    return outputs


def run(dnf, meta_columns, tsfresh_columns, algorithm, feature_set, smns, select_tsfresh=None,
        progress_callback=None, directory=None, timestamp=None, n_jobs=4, config=None):
    """総当たり評価を実行して結果フォルダを返す。

    select_tsfresh(train_rows) -> 選んだtsfresh列。None ならtsfresh列をそのまま使う。
    directory/timestamp を渡すと、呼び出し側が先に作った結果フォルダを使う。
    学習設定 roc_permutations が1以上なら、群ラベルを入れ替えて総当たり全体をその回数やり直し、
    ROC（leave-pair-out AUC）の並べ替え検定を行う。
    """
    from common.eval_viz import conmtx
    from common.event_limits import BASELINE_LIMIT, DURATION_LIMIT, SIGNAL_LIMIT

    started = time.monotonic()
    cfg = training_core.current_settings()
    groups = cfg['sample_groups']
    rounds_plan = holdout_rounds(groups)
    n_permutations = int(cfg.get('roc_permutations', 0) or 0)
    grand = len(rounds_plan) * (1 + n_permutations)
    total = grand + 1

    def report(current, message):
        if progress_callback is not None:
            progress_callback(current, total, message)

    parallel = max(1, min(int(cfg.get('parallel_rounds', 1)), len(rounds_plan)))
    # 同時に走らせるときは、1モデルのスレッド数をCPU数÷同時実行数に抑える（取り合い防止）。
    # 1回ずつのときは従来どおり（threads=None）。
    threads = None if parallel == 1 else max(1, (os.cpu_count() or 4) // parallel)
    mode = f'{parallel}並列' if parallel > 1 else '1回ずつ'
    select_tsfresh = limit_selector(select_tsfresh, parallel)
    rounds_started = time.monotonic()

    def progress(offset, phase):
        def on_progress(done, now):
            eta = estimate_finish(time.monotonic() - rounds_started, offset + done, grand)
            report(offset + done, f'{phase} {done}/{len(rounds_plan)} 完了（{done / len(rounds_plan):.0%}・{mode}）{eta}'
                   + (f'　学習中: {now}' if now else ''))
        return on_progress

    outputs = _execute_rounds(dnf, rounds_plan, meta_columns, tsfresh_columns, algorithm, cfg, select_tsfresh,
                              n_jobs, parallel, threads, progress(0, '総当たり'))

    # 並べ替え検定：群の大きさを保って元サンプルの群を入れ替え、同じ手順で総当たり全体をやり直す
    null = {p: [] for p in roc_small.positive_groups(groups)}
    rng = np.random.default_rng(int(cfg['random_state']))
    for k in range(1, n_permutations + 1):
        shuffled = permuted_groups(groups, rng)
        mapping = {s: g for g, members in shuffled.items() for s in members}
        permuted = dnf.assign(sample=dnf['original_sample'].astype(str).map(mapping))
        perm_outputs = _execute_rounds(
            permuted, holdout_rounds(shuffled), meta_columns, tsfresh_columns, algorithm, cfg, select_tsfresh,
            n_jobs, parallel, threads, progress(len(rounds_plan) * k, f'並べ替え検定 {k}/{n_permutations}：総当たり'),
            name=f'並べ替え{k}-総当たり')
        perm_scores = score_table(pd.DataFrame([r for n in sorted(perm_outputs) for r in perm_outputs[n][1]]),
                                  list(groups))
        for positive in null:
            null[positive].append(roc_small.lpo_auc(perm_scores, positive))
        del permuted, perm_outputs

    round_rows, sample_rows, truth, predicted = [], [], [], []
    le = None
    for number in sorted(outputs):
        row, rows, le, y_test, y_pred = outputs[number]
        round_rows.append(row)
        sample_rows.extend(rows)
        truth.append(y_test)
        predicted.append(y_pred)

    report(grand, '総当たりの結果を保存中…')
    if directory is None:
        directory, timestamp = paths.new_run(feature_set, algorithm, smns=smns, run_type='train')
    rounds = pd.DataFrame(round_rows)
    samples = pd.DataFrame(sample_rows)
    rounds.to_csv(directory / 'holdout_rounds.csv', index=False, encoding='utf-8-sig')
    samples.to_csv(directory / 'holdout_round_samples.csv', index=False, encoding='utf-8-sig')
    sample_summary(samples).to_csv(directory / 'holdout_sample_summary.csv', index=False, encoding='utf-8-sig')
    roc_lines, roc_results = roc_small.write_outputs(
        directory, score_table(samples, list(groups)), list(groups),
        permutation_null=null if n_permutations else None, seed=int(cfg['random_state']))
    if n_permutations:
        pd.DataFrame({'permutation': range(1, n_permutations + 1),
                      **{f'lpo_auc_{p}': v for p, v in null.items()}}) \
            .to_csv(directory / 'roc_permutation_null.csv', index=False, encoding='utf-8-sig')
    note = ('クラスの偏りへの対処: ' + training_core.BALANCE_METHODS[cfg['balance']]
            + (f' / ハイパーパラメータ探索: 候補{cfg["n_trials"]}件' if cfg['tune'] else '')
            + f' / 同時に学習した回数: {parallel}')
    header = build_report(cfg, rounds, samples, algorithm, feature_set, note,
                          roc_lines=roc_lines + roc_small.explanation_lines())
    _, _, pooled = conmtx(np.concatenate(truth), np.concatenate(predicted), le, save_dir=directory)
    (directory / 'classification_report.txt').write_text(header + pooled, encoding='utf-8')

    summary = {
        'split_mode': SPLIT_MODE, 'n_rounds': len(rounds), 'parallel_rounds': parallel,
        'threads_per_round': threads,
        'mean_macro_f1': float(rounds['macro_f1'].mean()),
        'std_macro_f1': float(rounds['macro_f1'].std(ddof=0)),
        'majority_vote_accuracy': float(samples['majority_correct'].mean()),
        'roc': {p: {'lpo_auc': r['lpo_auc'], 'lpo_ci': [r['lpo_ci_low'], r['lpo_ci_high']],
                    'pooled_auc': r['pooled_auc'], 'pooled_ci': [r['pooled_ci_low'], r['pooled_ci_high']],
                    'mann_whitney_p': r['mw_p'], 'permutations': n_permutations,
                    'permutation_p': r['permutation_p'] if n_permutations else None}
                for p, r in roc_results.items()},
    }
    paths.write_run_manifest(directory, timestamp, smns, config={
        **(config or {}),
        'event_limits': {'duration': DURATION_LIMIT, 'baseline': BASELINE_LIMIT, 'signal': SIGNAL_LIMIT},
        'training': {'classification_mode': 'group', 'sample_groups': cfg['sample_groups'],
                     'split_mode': SPLIT_MODE, 'balance': cfg['balance'],
                     'balance_label': training_core.BALANCE_METHODS[cfg['balance']],
                     'hyperparameter_tuning': bool(cfg['tune']),
                     'n_trials': int(cfg['n_trials']) if cfg['tune'] else 0,
                     'requested_features': cfg.get('selected_features')},
        'group_holdout': summary,
    }, execution_time=time.monotonic() - started)
    shutil.make_archive(str(directory), 'zip', root_dir=directory.parent, base_dir=directory.name)
    report(total, '完了')
    print(f"総当たり {len(rounds)}通り: Macro F1 平均 {summary['mean_macro_f1']:.4f}")
    return directory
