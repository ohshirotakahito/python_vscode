"""rmc波形 + QUANT（区間ごとの分位点 + ExtraTrees）。

rmc 抽出（ANAL）結果の波形（*_tsfresh_input）をそのまま使い、点数をそろえてから
QUANT 特徴量に変換し、ExtraTrees で分類する。変換はイベントごとに決まり学習データに
依存しないので、読み込み後に全イベントを一度だけ変換する。分割・交差検証・総当たり評価・
クラスの偏りへの対処は他のパイプラインと共通（common/training_core）。
QUANT の設定は学習設定の 'quant'（画面の「QUANT設定」）で決める。

学習器はまだ ⑤ 混合予測には対応していないため保存しない。
"""
import shutil
import time

from common import dtw, paths, quant, training_core
from common.event_limits import DURATION_LIMIT, BASELINE_LIMIT, SIGNAL_LIMIT
from common.eval_viz import conmtx
from common.feature_store import versioned_training

FEATURE_SET = 'rmc'
ALGORITHM = quant.ALGORITHM
N_JOBS = 4


def _quant_settings():
    return quant.validate_params(training_core.current_settings().get('quant'))


@versioned_training(FEATURE_SET)
def run_analysis(smns, progress_callback=None, on_run_created=None):
    started = time.monotonic()
    settings = _quant_settings()

    def report(current, message):
        if progress_callback:
            progress_callback(current, 5, message)
    report(0, f'{FEATURE_SET}波形を読み込み中…')
    dnf, wave_columns = dtw.build_waveform_dataset(
        smns, data_root=paths.feature_dir(FEATURE_SET), length=settings['length'],
        method=settings['normalize'], cache_dir=paths.cache_dir(FEATURE_SET),
        progress_callback=lambda current, total, message: report(current / max(total, 1), message))
    report(1, f'QUANT特徴量に変換中（{len(dnf):,}イベント）…')
    dnf, columns = quant.replace_waveforms(
        dnf, wave_columns, settings,
        progress_callback=lambda done, total: report(1 + done / max(total, 1),
                                                     f'QUANT特徴量に変換中（{done:,}/{total:,}イベント）…'))
    print(f'QUANT特徴量: {len(columns):,}列（波形{settings["length"]}点・{settings["depth"]}段・div={settings["div"]}）')
    dnf = training_core.prepare_dataset(dnf)
    config = {'quant': settings, 'normalize_label': dtw.NORMALIZE_METHODS[settings['normalize']],
              'n_quant_features': len(columns),
              'waveform_source': f'{FEATURE_SET} の *_tsfresh_input（ANAL抽出結果の波形）',
              'transform': 'イベントごとに決まる変換（学習データに依存しない）。分類器は ExtraTrees'}
    from common import group_holdout
    if group_holdout.requested():
        # 各群1サンプルずつ抜く総当たり評価（学習器は保存しない）
        return group_holdout.run(dnf, [], columns, ALGORITHM, FEATURE_SET, smns,
                                 progress_callback=progress_callback, n_jobs=N_JOBS, config=config)
    split = training_core.make_split(dnf)
    directory, timestamp = paths.new_run(FEATURE_SET, ALGORITHM, smns=smns, run_type='train')
    if on_run_created is not None:
        on_run_created(directory)
    report(2, f"QUANT + ExtraTrees（{settings['n_estimators']}本）を交差検証・評価中…")
    main = training_core.train_classifier(dnf, columns, ALGORITHM, split,
                                          feature_set_name=f'{FEATURE_SET}波形 + QUANT', n_jobs=N_JOBS)
    training_core.save_training_details({f'{FEATURE_SET}波形 + QUANT': main}, directory)
    training = training_core.manifest_config(split, main)
    report(3, '混同行列を保存中…')
    conmtx(main['y_test'], main['y_pred'], main['le'], save_dir=directory,
           classification_config=training_core.current_settings())
    paths.write_run_manifest(directory, timestamp, smns, config={
        **config, 'training': training, 'model_saved': False,
        'event_limits': {'duration': DURATION_LIMIT, 'baseline': BASELINE_LIMIT, 'signal': SIGNAL_LIMIT},
    }, execution_time=time.monotonic() - started)
    report(4, '結果をZIP保存中…')
    shutil.make_archive(str(directory), 'zip', root_dir=directory.parent, base_dir=directory.name)
    report(5, '完了')
    return directory
