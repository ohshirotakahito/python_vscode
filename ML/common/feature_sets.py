"""波形を持つ特徴量セット（rmc / rme）で学習・予測スクリプトを共用するための切り替え。

rmc と rme は保存形式が同じ（*_meta.csv と *_tsfresh_input.csv）で、rme はメタ特徴量に
ベースライン特徴量（common/baseline_window.BASELINE_COLUMNS）が加わるだけ。
そのため train_*_tsfresh.py / train_knn_dtw.py / train_quant.py /
predict_mix_xgboost_tsfresh.py をそのまま使い、実行前に use_feature_set() で
読み込み先・キャッシュ・メタ特徴量の一覧を切り替える。

これらのスクリプトはモジュール変数で設定を持つため、学習・予測を始めるたびに
（rmc に戻す場合も含めて）必ず呼ぶこと。
"""

from common import paths
from common.baseline_window import BASELINE_COLUMNS
from common.training_features import RMC_FEATURES

WAVEFORM_SETS = ('rmc', 'rme')

LABELS = {
    'rmc': 'rmc（tsfresh・前後はイベント長の半分）',
    'rme': 'rme（tsfresh・前後0.5ms＋ベースライン変化）',
}


def meta_feature_columns(feature_set):
    """学習に使うメタ特徴量の列（tsfresh 特徴量以外）。"""
    if feature_set == 'rmc':
        return list(RMC_FEATURES)
    if feature_set == 'rme':
        return list(RMC_FEATURES) + list(BASELINE_COLUMNS)
    raise ValueError(f'波形を持つ特徴量セットではありません: {feature_set}')


def use_feature_set(module, feature_set):
    """rmc 用に書かれた学習・予測モジュールの読み込み先を feature_set に切り替える。

    rmb など波形を持たないセットのモジュールには何もしない（feature_set が一致する場合）。
    FEATURE_SET を持たないモジュール・feature_set=None のときも何もしない。
    """
    current = getattr(module, 'FEATURE_SET', None)
    if current is None or feature_set is None:
        return module
    if current not in WAVEFORM_SETS or feature_set not in WAVEFORM_SETS:
        if current != feature_set:
            raise ValueError(f'{module.__name__} は {feature_set} に対応していません（{current} 用）。')
        return module
    module.FEATURE_SET = feature_set
    data_root = paths.feature_dir(feature_set)
    cache_dir = paths.cache_dir(feature_set)
    if hasattr(module, 'DATA_ROOT'):
        module.DATA_ROOT = data_root
    if hasattr(module, 'CACHE_DIR'):
        module.CACHE_DIR = cache_dir
    if hasattr(module, 'OUTPUT_DIR') and hasattr(module, 'ALGORITHM'):
        module.OUTPUT_DIR = paths.algorithm_base_dir(feature_set, module.ALGORITHM)
    if hasattr(module, 'META_FEATURE_COLUMNS'):
        module.META_FEATURE_COLUMNS = meta_feature_columns(feature_set)
    dp = getattr(module, 'dp', None)
    if dp is not None:
        dp.DATA_ROOT = data_root
        dp.CACHE_DIR = cache_dir
    return module
