"""rmc + Attention MIL（tsfresh併用）を「各群1サンプルずつ抜く総当たり」で評価する。

特徴量の読み込み・手動の特徴量選択・tsfresh特徴量の自動選択は RandomForest などと同じ。
各回で、テスト用の元サンプルを除いた学習用イベントだけで tsfresh 特徴量を選び・標準化し、
Attention MIL と、比較用のイベント単位 MLP を学習する。テスト用の元サンプルから作った
同じ bag に対して、Attention MIL・確率の平均・多数決の3方法の成績を比べる
（詳しくは common/attention_mil.py）。

各回で学習器を作り直すため、学習器は保存しない（⑤ 混合予測には使えない）。
"""
import shutil
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

import numpy as np
import pandas as pd
from sklearn.metrics import f1_score

from common import attention_mil as mil, group_holdout, paths, roc_small, training_core
from common import data_pipeline as dp  # noqa: F401  画面（training_queue）が dp.FC_PARAMETERS を差し替える
from common.data_pipeline import build_combined_dataset
from common.eta import estimate_finish
from common.event_limits import DURATION_LIMIT, BASELINE_LIMIT, SIGNAL_LIMIT
from common.fc_parameters import fc_parameters_for
from common.feature_store import versioned_training
from common.training_features import RMC_FEATURES, select_feature_groups

FEATURE_SET = 'rmc'
ALGORITHM = mil.ALGORITHM
FC_PARAMETERS_MODE = 'minimal'
FC_PARAMETERS = fc_parameters_for(FC_PARAMETERS_MODE)
USE_TSFRESH_FEATURE_SELECTION = True
N_JOBS = 4
CHUNKSIZE = 10


def check_settings(cfg):
    if cfg['classification_mode'] != 'group' or cfg['split_mode'] != group_holdout.SPLIT_MODE:
        raise ValueError('Attention MIL は、グループ別分類の「各群1サンプルずつ抜く総当たり」評価で使ってください'
                         '（bag は元サンプルのイベントの集まりなので、元サンプル単位で分けて評価します）。')
    return mil.validate_params(cfg.get('mil'))


def run_rounds(dnf, meta_columns, tsfresh_columns, params, cfg, select_tsfresh=None,
               progress_callback=None, n_jobs=N_JOBS):
    """総当たりの各回を学習・評価し、(回の行, サンプルの行, bag の DataFrame, attention の行, 損失の行) を返す。"""
    plan = group_holdout.holdout_rounds(cfg['sample_groups'])
    class_names = sorted(cfg['sample_groups'])
    labels = dnf['sample'].astype(str).to_numpy()
    sources = dnf['original_sample'].astype(str).to_numpy()
    parallel = max(1, min(int(cfg.get('parallel_rounds', 1)), len(plan)))
    threads = mil.default_threads(parallel) if parallel > 1 else n_jobs
    select_tsfresh = group_holdout.limit_selector(select_tsfresh, parallel)
    stop = threading.Event()
    running, lock, epochs = {}, threading.Lock(), {}

    def one_round(number, test_sources):
        if stop.is_set():
            return None
        label = ' / '.join(test_sources.values())
        with lock:
            running[number] = label
        try:
            split = group_holdout.round_split(dnf, test_sources, cfg)
            selected = list(tsfresh_columns)
            if select_tsfresh is not None and selected:
                selected = list(select_tsfresh(dnf.iloc[split['train']]))
            columns = list(dict.fromkeys(list(meta_columns) + selected))
            if not columns:
                raise ValueError(f'{label} をテスト用にした回で、学習に使える特徴量がありません。')
            X = dnf[columns].to_numpy(dtype=np.float64)

            def epoch_done(done, total):
                with lock:
                    epochs[number] = (done, total)
            result = mil.fit_round(X, labels, sources, split['train'], split['test'], class_names, params,
                                   seed=int(cfg['random_state']) + number, threads=threads, stop=stop,
                                   epoch_callback=epoch_done)
            bags = result['bags'].assign(round=number)
            scores = mil.bag_scores(bags, len(class_names))
            event_f1 = float(f1_score(result['event_truth'], result['event_pred'], average='macro',
                                      labels=range(len(class_names))))
            row = {'round': number, 'test_samples': label, 'n_features': len(columns),
                   'train_events': len(split['train']), 'test_events': len(split['test']),
                   **{f'bag_macro_f1_{m}': s for m, s in scores.items()},
                   'event_macro_f1_event_mlp': event_f1,
                   'final_mil_loss': result['history'][-1]['mil_loss'],
                   'final_event_mlp_loss': result['history'][-1]['event_mlp_loss']}
            samples = [{'round': number, **r} for r in mil.sample_decisions(bags)]
            attention = mil.attention_table(result['attention'], dnf, number)
            history = [{'round': number, **h} for h in result['history']]
            print(f"[Attention MIL {number}/{len(plan)}] テスト用 {label}: bag Macro F1 "
                  + ' / '.join(f'{mil.METHODS[m]} {s:.4f}' for m, s in scores.items()))
            return row, samples, bags, attention, history
        finally:
            with lock:
                running.pop(number, None)
                epochs.pop(number, None)

    def status(done):
        with lock:
            now = ', '.join(f'{running[n]}（{epochs[n][0]}/{epochs[n][1]}エポック）' if n in epochs else running[n]
                            for n in sorted(running))
        mode = f'{parallel}並列' if parallel > 1 else '1回ずつ'
        eta = estimate_finish(time.monotonic() - started, done, len(plan))
        return (f'Attention MIL 総当たり {done}/{len(plan)} 完了（{done / len(plan):.0%}・{mode}）{eta}'
                + (f'　学習中: {now}' if now else ''))

    def report(current, message):
        if progress_callback is not None:
            progress_callback(current, len(plan) + 1, message)

    outputs = {}
    started = time.monotonic()
    executor = ThreadPoolExecutor(max_workers=parallel, thread_name_prefix='mil')
    try:
        pending = {executor.submit(one_round, n, t) for n, t in enumerate(plan, start=1)}
        report(0, status(0))
        while pending:
            finished, pending = wait(pending, timeout=1, return_when=FIRST_COMPLETED)
            for future in finished:
                output = future.result()
                outputs[output[0]['round']] = output
            report(len(outputs), status(len(outputs)))
    except BaseException:
        stop.set()
        executor.shutdown(wait=True, cancel_futures=True)
        raise
    executor.shutdown()
    ordered = [outputs[n] for n in sorted(outputs)]
    return ([o[0] for o in ordered], [r for o in ordered for r in o[1]],
            pd.concat([o[2] for o in ordered], ignore_index=True),
            [r for o in ordered for r in o[3]], [r for o in ordered for r in o[4]]), parallel


def build_report(cfg, params, rounds, samples, parallel, roc_lines=()):
    lines = ['分類単位: グループ別']
    lines += [f'{name}: {", ".join(members)}' for name, members in cfg['sample_groups'].items()]
    lines += ['評価方法: 各群1サンプルずつ抜く総当たり',
              '学習アルゴリズム: rmc（tsfresh併用） + Attention MIL（Gated Attention）',
              f"bag: {params['bag_size']}イベント / 学習は各エポック各群 {params['bags_per_class']} bag × "
              f"{params['epochs']}エポック / テストは元サンプルごとに {params['test_bags']} bag",
              f"ネットワーク: 隠れ層 {params['hidden']}・attention {params['attention_dim']}・dropout {params['dropout']}"
              f"・学習率 {params['learning_rate']}・weight decay {params['weight_decay']} / 同時に学習した回数: {parallel}",
              'クラスの偏り: 各群同じ数の bag（比較用MLPは各群同じ件数のイベント）で学習',
              '',
              f'■ bag単位のMacro F1（{len(rounds)}通りの平均 ± 標準偏差）。同じテスト bag で3方法を比較']
    for method, name in mil.METHODS.items():
        column = rounds[f'bag_macro_f1_{method}']
        lines.append(f'  {name}: {column.mean():.4f} ± {column.std(ddof=0):.4f}'
                     f'（最小 {column.min():.4f}、最大 {column.max():.4f}）')
    lines.append(f"  （参考）イベント単位MLPのイベント1本ずつのMacro F1: {rounds['event_macro_f1_event_mlp'].mean():.4f}")
    diff = rounds['bag_macro_f1_mil'] - rounds['bag_macro_f1_mean_prob']
    lines += [f'  Attention MIL − 確率の平均: 平均 {diff.mean():+.4f}'
              f'（MILが上回った回 {int((diff > 0).sum())} / 下回った回 {int((diff < 0).sum())} / 同じ {int((diff == 0).sum())}）',
              '',
              '■ 元サンプル単位の判定（テスト bag の判定の多数決）で正解した割合']
    for method, name in mil.METHODS.items():
        correct = samples[f'sample_correct_{method}']
        lines.append(f'  {name}: {correct.mean():.1%}（{int(correct.sum())}/{len(correct)}）')
    lines += ['', '■ 組み合わせごとの bag単位Macro F1（Attention MIL / 確率の平均 / 多数決）']
    lines += [f"  {int(r['round']):>3}. {r['test_samples']}: {r['bag_macro_f1_mil']:.4f} / "
              f"{r['bag_macro_f1_mean_prob']:.4f} / {r['bag_macro_f1_majority']:.4f}" for _, r in rounds.iterrows()]
    lines += ['', '■ 元サンプルごとの bag 正解率（テスト用になった回の平均。Attention MIL / 確率の平均 / 多数決）']
    summary = sample_summary(samples)
    for _, r in summary.iterrows():
        lines.append(f"  {r['sample']}（{r['group']}）: {r['bag_accuracy_mil']:.1%} / "
                     f"{r['bag_accuracy_mean_prob']:.1%} / {r['bag_accuracy_majority']:.1%}（{int(r['rounds'])}回）")
    if roc_lines:
        lines += ['', '■ サンプル単位のROC（スコア＝テスト bag の陽性確率の平均。多数決は陽性票の割合）',
                  '  （roc_curve_methods.png / roc_curve_<方法>.png / roc_summary_<方法>.csv / roc_method_comparison.csv）']
        lines += list(roc_lines)
    lines += ['', '■ 注意',
              '  bag は元サンプルのイベントから無作為に抜いたもので、同じ元サンプルの bag どうしは独立ではありません。',
              '  元サンプル数が少ないと結果のばらつきが大きいので、追加の独立サンプルで確認してください。',
              '  attention の上位イベントは mil_attention_top.csv（重みは平均=1 の倍率）。', '',
              '■ 全回のテスト bag を合わせた Attention MIL の分類レポート（混同行列も全回の合計）', '']
    return '\n'.join(lines) + '\n'


def sample_summary(samples):
    columns = [c for c in samples.columns if c.startswith('bag_accuracy_') or c.startswith('sample_correct_')]
    return (samples.groupby(['sample', 'group'], sort=True)[columns].mean()
            .join(samples.groupby(['sample', 'group'], sort=True).size().rename('rounds')).reset_index())


def write_roc(directory, bags, class_names, group_order, seed=0):
    """3方法それぞれのサンプル単位ROCと、Attention MIL との AUC の差（対応のあるブートストラップ）を書く。"""
    lines, results = [], {}
    for method, name in mil.METHODS.items():
        method_lines, results[method] = roc_small.write_outputs(
            directory, mil.roc_scores(bags, class_names, method), group_order, label=name,
            suffix=f'_{method}', seed=seed)
        lines += method_lines
    comparisons = []
    for positive in roc_small.positive_groups(group_order):
        table = roc_small.compare({m: results[m][positive] for m in mil.METHODS}, 'mil')
        comparisons.append(table.assign(positive=positive))
        for _, r in table.iterrows():
            lines.append(f"  {mil.METHODS[r['method']]} − Attention MIL（陽性 {positive}）: "
                         f"LPO-AUC差 {r['auc_difference']:+.3f} 95%CI [{r['ci_low']:+.3f}〜{r['ci_high']:+.3f}]"
                         f"（対応ありブートストラップ p = {r['bootstrap_p_two_sided']:.3g}）")
    pd.concat(comparisons, ignore_index=True).to_csv(directory / 'roc_method_comparison.csv', index=False,
                                                     encoding='utf-8-sig')
    for positive in roc_small.positive_groups(group_order)[:1] if len(group_order) == 2 else []:
        roc_small.plot_roc([(name, results[m][positive]) for m, name in mil.METHODS.items()],
                           directory / 'roc_curve_methods.png', title='ROC（サンプル単位）：3方法の比較')
    lines += roc_small.explanation_lines()
    lines.append('  ※ 並べ替え検定は Attention MIL では行いません（学習が重いため）。')
    return lines, results


@versioned_training(FEATURE_SET)
def run_analysis(smns, progress_callback=None, on_run_created=None):
    from common.eval_viz import conmtx
    started = time.monotonic()
    cfg = training_core.current_settings()
    params = check_settings(cfg)

    def report(current, message):
        if progress_callback:
            progress_callback(current, 3, message)
    report(0, 'rmc特徴量とtsfreshデータを構築中…')
    dnf, tsfresh_columns = build_combined_dataset(
        smns, data_root=paths.feature_dir(FEATURE_SET), fc_parameters=FC_PARAMETERS,
        cache_dir=paths.cache_dir(FEATURE_SET), n_jobs=N_JOBS, chunksize=CHUNKSIZE,
        progress_callback=lambda current, total, message: report(current / max(total, 1), message))
    meta_columns, tsfresh_columns = select_feature_groups(
        RMC_FEATURES, tsfresh_columns, cfg['selected_features'])
    dnf = training_core.prepare_dataset(dnf, cfg)
    selector = group_holdout.tsfresh_selector(tsfresh_columns, USE_TSFRESH_FEATURE_SELECTION, N_JOBS, CHUNKSIZE)
    (round_rows, sample_rows, bags, attention_rows, history_rows), parallel = run_rounds(
        dnf, meta_columns, tsfresh_columns, params, cfg, select_tsfresh=selector,
        progress_callback=lambda current, total, message: report(1 + current / max(total, 1), message),
        n_jobs=N_JOBS)

    report(2, 'Attention MIL の結果を保存中…')
    directory, timestamp = paths.new_run(FEATURE_SET, ALGORITHM, smns=smns, run_type='train')
    if on_run_created is not None:
        on_run_created(directory)
    rounds, samples = pd.DataFrame(round_rows), pd.DataFrame(sample_rows)
    class_names = sorted(cfg['sample_groups'])
    bags = bags.assign(truth_group=lambda f: [class_names[i] for i in f['truth']],
                       **{f'pred_group_{m}': (lambda f, m=m: [class_names[i] for i in f[f'pred_{m}']])
                          for m in mil.METHODS})
    rounds.to_csv(directory / 'mil_rounds.csv', index=False, encoding='utf-8-sig')
    samples.to_csv(directory / 'mil_round_samples.csv', index=False, encoding='utf-8-sig')
    sample_summary(samples).to_csv(directory / 'mil_sample_summary.csv', index=False, encoding='utf-8-sig')
    bags.to_csv(directory / 'mil_test_bags.csv', index=False, encoding='utf-8-sig')
    pd.DataFrame(attention_rows).to_csv(directory / 'mil_attention_top.csv', index=False, encoding='utf-8-sig')
    pd.DataFrame(history_rows).to_csv(directory / 'mil_training_loss.csv', index=False, encoding='utf-8-sig')
    roc_lines, roc_results = write_roc(directory, bags, class_names, list(cfg['sample_groups']),
                                       seed=int(cfg['random_state']))
    from sklearn.preprocessing import LabelEncoder
    le = LabelEncoder().fit(class_names)
    _, _, pooled = conmtx(bags['truth'].to_numpy(), bags['pred_mil'].to_numpy(), le, save_dir=directory)
    (directory / 'classification_report.txt').write_text(
        build_report(cfg, params, rounds, samples, parallel, roc_lines) + pooled, encoding='utf-8')
    summary = {'split_mode': group_holdout.SPLIT_MODE, 'n_rounds': len(rounds), 'parallel_rounds': parallel,
               **{f'mean_bag_macro_f1_{m}': float(rounds[f'bag_macro_f1_{m}'].mean()) for m in mil.METHODS},
               **{f'sample_accuracy_{m}': float(samples[f'sample_correct_{m}'].mean()) for m in mil.METHODS},
               'roc_lpo_auc': {m: {p: r['lpo_auc'] for p, r in results.items()} for m, results in roc_results.items()}}
    paths.write_run_manifest(directory, timestamp, smns, config={
        'fc_parameters_mode': FC_PARAMETERS_MODE,
        'use_tsfresh_feature_selection': USE_TSFRESH_FEATURE_SELECTION,
        'tsfresh_feature_selection_fit': '各回の学習用イベントのみ',
        'attention_mil': params, 'n_meta_features': len(meta_columns),
        'method': 'Gated Attention MIL (Ilse et al. 2018) と、同じ大きさのイベント単位MLP（確率の平均・多数決）の比較',
        'event_limits': {'duration': DURATION_LIMIT, 'baseline': BASELINE_LIMIT, 'signal': SIGNAL_LIMIT},
        'training': {'classification_mode': 'group', 'sample_groups': cfg['sample_groups'],
                     'split_mode': group_holdout.SPLIT_MODE, 'balance': '各群同数の bag',
                     'requested_features': cfg.get('selected_features')},
        'model_saved': False, 'attention_mil_summary': summary,
    }, execution_time=time.monotonic() - started)
    shutil.make_archive(str(directory), 'zip', root_dir=directory.parent, base_dir=directory.name)
    report(3, '完了')
    print('Attention MIL 総当たり: ' + ' / '.join(
        f"{mil.METHODS[m]} {summary[f'mean_bag_macro_f1_{m}']:.4f}" for m in mil.METHODS))
    return directory
