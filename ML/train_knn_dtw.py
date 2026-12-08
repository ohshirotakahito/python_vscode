"""rmc波形 + k近傍DTW（1-NN DTW）。

rmc 抽出（ANAL）結果の波形（*_tsfresh_input）をそのまま使い、長さをそろえて
k近傍DTW で分類する。分割・交差検証・総当たり評価は他のパイプラインと共通
（common/training_core）。DTW の設定は学習設定の 'dtw'（画面の「DTW設定」）で決める。

学習器（代表波形）はまだ ⑤ 混合予測には対応していないため保存しない。
"""
import shutil
import time

from common import dtw, paths, training_core
from common.event_limits import DURATION_LIMIT, BASELINE_LIMIT, SIGNAL_LIMIT
from common.eval_viz import conmtx
from common.feature_store import versioned_training

FEATURE_SET = 'rmc'
ALGORITHM = dtw.ALGORITHM
N_JOBS = 4


def _dtw_settings():
    return dtw.validate_params(training_core.current_settings().get('dtw'))


@versioned_training(FEATURE_SET)
def run_analysis(smns, progress_callback=None, on_run_created=None):
    started = time.monotonic()
    settings = _dtw_settings()

    def report(current, message):
        if progress_callback:
            progress_callback(current, 4, message)
    report(0, f'{FEATURE_SET}波形を読み込み中…')
    dnf, columns = dtw.build_waveform_dataset(
        smns, data_root=paths.feature_dir(FEATURE_SET), length=settings['length'],
        method=settings['normalize'], cache_dir=paths.cache_dir(FEATURE_SET),
        progress_callback=lambda current, total, message: report(current / max(total, 1), message))
    dnf = training_core.prepare_dataset(dnf)
    config = {'dtw': settings, 'normalize_label': dtw.NORMALIZE_METHODS[settings['normalize']],
              'waveform_source': f'{FEATURE_SET} の *_tsfresh_input（ANAL抽出結果の波形）',
              'prototype_fit': '学習用イベントのみ（交差検証では各分割の学習側のみ）'}
    from common import group_holdout
    if group_holdout.requested():
        # 各群1サンプルずつ抜く総当たり評価（学習器は保存しない）
        return group_holdout.run(dnf, [], columns, ALGORITHM, FEATURE_SET, smns,
                                 progress_callback=progress_callback, n_jobs=N_JOBS, config=config)
    split = training_core.make_split(dnf)
    directory, timestamp = paths.new_run(FEATURE_SET, ALGORITHM, smns=smns, run_type='train')
    if on_run_created is not None:
        on_run_created(directory)
    report(1, f"k近傍DTW（k={settings['k']}・各クラス代表{settings['n_prototypes']}本）を交差検証・評価中…")
    main = training_core.train_classifier(dnf, columns, ALGORITHM, split,
                                          feature_set_name=f'{FEATURE_SET}波形 + k近傍DTW', n_jobs=N_JOBS)
    training_core.save_training_details({f'{FEATURE_SET}波形 + k近傍DTW': main}, directory)
    training = training_core.manifest_config(split, main)
    report(2, '混同行列を保存中…')
    conmtx(main['y_test'], main['y_pred'], main['le'], save_dir=directory,
           classification_config=training_core.current_settings())
    paths.write_run_manifest(directory, timestamp, smns, config={
        **config, 'training': training, 'model_saved': False,
        'event_limits': {'duration': DURATION_LIMIT, 'baseline': BASELINE_LIMIT, 'signal': SIGNAL_LIMIT},
    }, execution_time=time.monotonic() - started)
    report(3, '結果をZIP保存中…')
    shutil.make_archive(str(directory), 'zip', root_dir=directory.parent, base_dir=directory.name)
    report(4, '完了')
    return directory
