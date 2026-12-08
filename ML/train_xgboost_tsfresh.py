"""
TOP_XGboost_rmc.py

【今回の変更点】
以前ここに直接定義していた追加解析関数群（SHAP分析、PCA/UMAP次元削減、
特徴量ごとの統計検定、クラス間距離解析など）を common/ml_analysis.py に
切り出した。TOP_XGboost_rmb.py（波形12点特徴量版）からも同じ関数を使うため。
処理内容・呼び出し方は変更していない（関数の置き場所が変わっただけ）。
"""

import os
import functools
import gc
import time
import traceback
import math
import hashlib
import pickle
import shutil
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.parquet as pq  # parquetはこれで直接読む（pd.read_parquetの二重登録バグ回避のため）
import seaborn as sns
import matplotlib.pyplot as plt
import matplotlib.font_manager as fm


def _setup_japanese_font():
    """グラフ中の日本語タイトル・ラベルが文字化け（豆腐□）しないよう、
    システムにインストール済みの日本語フォントを探して matplotlib に設定する。
    見つからない場合は警告のみ表示し、インストールコマンドの例を案内する。"""
    candidates = [
        'IPAexGothic', 'IPAPGothic', 'IPAGothic',
        'Noto Sans CJK JP', 'Noto Sans JP', 'Noto Sans Mono CJK JP',
        'TakaoGothic', 'TakaoPGothic',
        'Yu Gothic', 'Meiryo', 'MS Gothic', 'Hiragino Sans', 'Hiragino Kaku Gothic Pro',
    ]
    available = {f.name for f in fm.fontManager.ttflist}
    for name in candidates:
        if name in available:
            plt.rcParams['font.family'] = name
            plt.rcParams['axes.unicode_minus'] = False
            print(f"✅ 日本語フォントを設定しました: {name}")
            return
    print("⚠ 日本語フォントが見つからないため、グラフ中の日本語が文字化けする可能性があります。")
    print("   例: `sudo apt-get install -y fonts-noto-cjk` または")
    print("       `pip install japanize-matplotlib --break-system-packages` を実行して"
          "再実行してください。")


_setup_japanese_font()

from sklearn.model_selection import train_test_split, StratifiedKFold
from sklearn.metrics import confusion_matrix, f1_score, classification_report
from sklearn import preprocessing
from sklearn.preprocessing import LabelEncoder, StandardScaler

from imblearn.under_sampling import RandomUnderSampler

import xgboost as xgb

from tsfresh import extract_features, select_features
from tsfresh.feature_extraction import EfficientFCParameters, MinimalFCParameters
from tsfresh.utilities.dataframe_functions import impute

import common.paths as paths

# ============================================================
# 設定
# ============================================================

WAVE_COLUMNS = [f'wave_{i}' for i in range(12)]
# 'relative_signal' = 'signal'（ベースラインからの相対値）
# 'absolute_signal' = 'signal' + 'baseline'（ベースラインを足し戻した絶対値）
# 実際の計算はload_meta_data()内で行う
META_FEATURE_COLUMNS = ['absolute_signal', 'relative_signal', 'duration'] + WAVE_COLUMNS

# --- データの絞り込み条件（ここでまとめて指定） ---
# イベントの範囲条件は全パイプライン共通（common/event_limits.py で変更する）
from common.event_limits import DURATION_LIMIT, BASELINE_LIMIT, SIGNAL_LIMIT  # noqa: E402

# distanceの絞り込みは、画面の「③ 学習ファイルの絞り込み」で distance.mean などを
# 条件にして行う（全パイプライン共通のデータ条件。旧 DISTANCE_VALUES 等は廃止）。

# ファイル番号・装置・計測日時などの追加条件（未指定ならNone）。
# 詳細な条件の書き方は common/filters.py の docstring を参照。
#
# 例:
#   FILTERS = {
#       'file_number': {'min': 1, 'max': 5, 'exclude': [7]},  # 001〜005を使う、007は除外
#       'machine_no':  {'include': [3]},                        # AN#3のみ使う
#       'measured_at': {'min': '2026-07-01', 'max': '2026-07-31'},  # 計測日時の範囲
#   }
FILTERS = None

# --- 特徴量・学習の設定 ---
# 重要: 全サンプルで必ず同じfc_parametersを使うこと（結合時の列不一致でMemoryErrorになるため）。
# 今回のデータ規模（十万イベント/数百万〜数千万行）では EfficientFCParameters は重すぎるため
# まずは MinimalFCParameters で通すことを推奨。物足りなければ後で変更可。
# 'minimal' / 'curated' / 'efficient'（common/fc_parameters.py 参照）
FC_PARAMETERS_MODE = 'minimal'
from common.fc_parameters import fc_parameters_for  # noqa: E402
FC_PARAMETERS = fc_parameters_for(FC_PARAMETERS_MODE)

USE_TSFRESH_FEATURE_SELECTION = True

# 特徴量セット名・アルゴリズム名（common/paths.py のフォルダ命名規則と揃える）
FEATURE_SET = 'rmc'
ALGORITHM = 'xgboost'

# 特徴量データ・tsfreshキャッシュはすべて common/paths.py 経由で決まった
# 場所に保存する（'clips_rmc' のような個別指定はしない。以前ここが
# 'ax_data' とずれていたことがあったが、常にFEATURE_SETから導出するため
# 今後はズレが起きない）。
DATA_ROOT = paths.feature_dir(FEATURE_SET)
CACHE_DIR = paths.cache_dir(FEATURE_SET)

N_JOBS = 4
CHUNKSIZE = 50

# Step2（Permutation Importance）に使うテストデータの上限件数（LightGBM版と同じ）。
# 計算量・メモリがテスト件数×特徴量数×繰り返し回数に比例するため。Noneで全件。
PERM_IMPORTANCE_MAX_SAMPLES = 3000

# --- サンプル内バッチ分割設定 ---
# tsfreshはextract_featuresに渡された全データに対し、ワーカーへ分配する前に
# メインプロセス側でcolumn_idによるgroupby(内部的にはソート)を1回行う。
# これはn_jobs/chunksizeでは並列化されないため、1サンプルが数万イベント・
# 数百万行に達すると、この「最初のソート」だけでMemoryErrorや長時間停止の
# 原因になる。そのためイベント数がしきい値を超えるサンプルはバッチに分割する。
BATCH_SIZE_EVENTS = 20_000
BATCH_EVENT_THRESHOLD = 30_000

# ============================================================
# 解析結果の保存先フォルダ作成
# ============================================================
# 'clips_tsfresh/YYYYMMDD_HHMMSS_smn1-smn2-.../' のような個別フォルダ名は
# 廃止し、common.paths.new_run() で
# results/<feature_set>/<algorithm>/<timestamp>_<smn1-smn2-...>/ に統一する
# （フォルダ命名規則は common/paths.py に一元化されているため、
#   ここには個別のロジックを持たない）。

# ============================================================
# データ読み込み・tsfresh特徴量抽出・評価（共通モジュールに統合）
# ============================================================
# load_meta_data / load_long_data / extract_features_for_sample /
# build_combined_dataset / apply_tsfresh_feature_selection / conmtx などは
# common/data_pipeline.py, common/eval_viz.py に統合済み。
# このスクリプト固有の設定値をモジュール変数として反映してから使用する。

import common.data_pipeline as dp
from common.data_pipeline import (
    load_meta_data, load_long_data, extract_features_for_sample,
    build_combined_dataset, apply_tsfresh_feature_selection, clear_cache,
)
from common.eval_viz import conmtx

# 追加解析（SHAP・PCA/UMAP・統計検定・クラス間距離解析・特徴量セット比較・
# Permutation Importance・物理カテゴリ分類・UMAP統合可視化）は
# common/ml_analysis.py に切り出した（TOP_XGboost_rmb.py / TOP_LightGBM_rmc.py
# からも同じ関数を使うため）。
from common.ml_analysis import (
    plot_learning_curve,
    plot_feature_importance,
    run_shap_analysis,
    data_stat,
    plot_dim_reduction,
    feature_group_tests,
    compare_importance_and_stats,
    plot_shap_class_importance,
    compare_shap_and_stats,
    class_distance_heatmap,
    class_centroid_network,
    distance_confusion_correlation,
    BoosterClassifierWrapper,
    compare_feature_sets,
    run_permutation_importance,
    run_shap_class_comparison,
    build_physical_category_table,
    run_umap_integration,
)
from common.data_pipeline import estimate_fc_parameters_cost

dp.DATA_ROOT = DATA_ROOT
dp.CACHE_DIR = CACHE_DIR
dp.DURATION_LIMIT = DURATION_LIMIT
dp.BASELINE_LIMIT = BASELINE_LIMIT
dp.SIGNAL_LIMIT = SIGNAL_LIMIT
dp.N_JOBS = N_JOBS
dp.CHUNKSIZE = CHUNKSIZE
dp.BATCH_SIZE_EVENTS = BATCH_SIZE_EVENTS
dp.BATCH_EVENT_THRESHOLD = BATCH_EVENT_THRESHOLD
dp.FC_PARAMETERS = FC_PARAMETERS
dp.FILTERS = FILTERS











# ============================================================
# tsfresh特徴量抽出（サンプル単位キャッシュ + バッチ分割）
# ============================================================












# ============================================================
# 学習・評価
# ============================================================

def train_xgb_classifier(dnf, feature_columns, feature_set_name="model", n_jobs=N_JOBS, split=None,
                         dtw_features=None):
    """イベント単位の分割・CV・（任意）ハイパーパラメータ探索で学習する（common/training_core.py）。

    split は run_analysis() で1回だけ作った分割（全特徴量セットで共通）。未指定ならここで作る。
    """
    from common import training_core
    split = split or training_core.make_split(dnf)
    return training_core.train_classifier(dnf, feature_columns, 'xgboost', split,
                                          feature_set_name=feature_set_name, n_jobs=n_jobs,
                                          dtw_features=dtw_features)


# ============================================================
# メイン処理
# ============================================================
# TOP_LightGBM_rmc.py と同じ Step1〜5構成にした:
#   Step1: 特徴量セット比較（メタ特徴量のみ／tsfresh選択特徴量のみ／両方）
#   Step2: Permutation Importance（独立テストデータ）
#   Step3: SHAPによるクラス別比較・誤分類分析
#   Step4: 物理カテゴリ別の重要度集計
#   Step5: UMAP統合可視化（正誤分類・真クラス・SHAP強度・特定特徴量で色分け）
# 加えて、rmc独自の追加解析（ヒストグラム統計・PCA/UMAP・統計検定・
# クラス間距離解析）もそのまま実行する。

# XGBoost用のメタ特徴量物理カテゴリ対応表（Step4で使用）。
# LightGBM版はbaselineを除外して['signal','duration']だが、
# rmc(XGBoost)側は absolute_signal/relative_signal/duration を使っているため、
# それに合わせたマッピングを用意する。
META_PHYSICAL_CATEGORY = {
    'absolute_signal': '電流強度',
    'relative_signal': '電流強度',
    'duration': 'イベント時間',
}
for _i in range(12):
    META_PHYSICAL_CATEGORY[f'wave_{_i}'] = '局所変動'  # 要ドメイン確認
# rme のベースライン特徴量（rmc には無い列なので、rmc の学習では使われない）
from common.baseline_window import BASELINE_COLUMNS  # noqa: E402
for _name in BASELINE_COLUMNS:
    META_PHYSICAL_CATEGORY[_name] = 'ベースライン変化'


_TOTAL_ANALYSIS_STAGES = 10


from common.feature_store import versioned_training


@versioned_training('rmc')
def run_analysis(smns, progress_callback=None, on_run_created=None):
    """指定したクラスの組み合わせについて、学習から結果保存まで実行する。

    progress_callback は progress_callback(stage_index, total_stages, message) の形で
    処理の大まかな段階（データ構築→学習→SHAP→...→保存）が切り替わるたびに呼ばれる
    （UIの進捗バー更新用。Noneなら呼ばれない）。
    """
    def _report(stage_index, message):
        if progress_callback is not None:
            progress_callback(stage_index, _TOTAL_ANALYSIS_STAGES, message)

    #smns = ['oxytocin','LCys','LIle','LGln','LAsn','LPro','LLeu','Gly']  # 必要に応じて書き換える
    #smns = ['vasopressin','LCys','LTyr','LPhe','LGln','LAsn','LCys','LPro','LArg','Gly']  # 必要に応じて書き換える
    data_root = DATA_ROOT

    # fc_parametersや前処理ロジックを変更した場合、古いキャッシュを使い回さないよう
    # 必要に応じて呼ぶ（サンプル単位・バッチ単位のキャッシュを全削除）
    # clear_cache()

    # 今回の解析結果一式を保存するフォルダ
    # （results/rmc/xgboost/YYYYMMDD_HHMMSS_train_smn1-smn2-.../ ）を作成
    RUN_DIR, RUN_TIMESTAMP = paths.new_run(FEATURE_SET, ALGORITHM, smns=smns, run_type='train')
    if on_run_created is not None:
        on_run_created(RUN_DIR)

    # 本番の全データ抽出前に所要時間を見積もりたい場合は True にする
    RUN_DRY_RUN_ESTIMATE = False
    if RUN_DRY_RUN_ESTIMATE:
        estimate_fc_parameters_cost(smns, data_root=data_root, fc_parameters=FC_PARAMETERS,
                                     n_event_sample=2000, n_jobs=N_JOBS, chunksize=CHUNKSIZE)

    start_time = time.time()

    _report(0, "データセットを構築中...")
    dnf, tsfresh_feature_cols_all = build_combined_dataset(
        smns, data_root=data_root, use_cache=True,
        n_jobs=N_JOBS, chunksize=CHUNKSIZE,
        progress_callback=lambda current, total, message: _report(current / max(total, 1), message),
    )
    from common.dtw import attach_waveforms
    dnf = attach_waveforms(dnf, smns, data_root, FEATURE_SET)  # DTW距離を足す設定のときだけ

    # 学習用/テスト用はイベント単位で1回だけ決め、全特徴量セットで共通に使う
    from common import training_core
    from common.training_features import select_feature_groups
    meta_feature_cols, tsfresh_feature_cols_all = select_feature_groups(
        META_FEATURE_COLUMNS, tsfresh_feature_cols_all,
        training_core.current_settings()['selected_features'])
    dnf = training_core.prepare_dataset(dnf)
    from common import group_holdout
    if group_holdout.requested():
        # 各群1サンプルずつ抜く総当たり評価（学習器は保存しない）
        return group_holdout.run(
            dnf, meta_feature_cols, tsfresh_feature_cols_all, ALGORITHM, FEATURE_SET, smns,
            select_tsfresh=group_holdout.tsfresh_selector(
                tsfresh_feature_cols_all, USE_TSFRESH_FEATURE_SELECTION, N_JOBS, CHUNKSIZE),
            progress_callback=progress_callback, directory=RUN_DIR, timestamp=RUN_TIMESTAMP, n_jobs=N_JOBS,
            config={'fc_parameters_mode': FC_PARAMETERS_MODE,
                    'use_tsfresh_feature_selection': USE_TSFRESH_FEATURE_SELECTION,
                    'tsfresh_feature_selection_fit': '各回の学習用イベントのみ'})
    split = training_core.make_split(dnf)

    _report(1, "tsfresh特徴量を選択中（学習用イベントのみ使用）...")
    if USE_TSFRESH_FEATURE_SELECTION and tsfresh_feature_cols_all:
        # テスト用の情報が特徴量選択に混ざらないよう、学習用の行だけで選ぶ
        tsfresh_feature_cols = apply_tsfresh_feature_selection(
            dnf.iloc[split['train']], tsfresh_feature_cols_all, n_jobs=N_JOBS, chunksize=CHUNKSIZE
        )
    else:
        tsfresh_feature_cols = tsfresh_feature_cols_all

    # ---------------------------------------------------------
    # Step1: メタ特徴量のみ / tsfresh選択特徴量のみ / メタ+tsfresh の性能比較
    # ---------------------------------------------------------
    _report(2, "Step1: 特徴量セットを比較・学習中...")
    step1_results, step1_comparison_df, step1_feature_set_names = compare_feature_sets(
        dnf, meta_feature_cols, tsfresh_feature_cols,
        train_fn=functools.partial(train_xgb_classifier, split=split),
        n_jobs=N_JOBS, output_dir=RUN_DIR,
    )
    training_core.save_training_details(step1_results, RUN_DIR)

    # '既存15+tsfresh' のような決め打ちではなく、実際に使われた列数から
    # 生成された名前を使う
    main_result = step1_results[step1_feature_set_names['combined']]
    analysis_feature_cols = meta_feature_cols or list(main_result['feature_columns'])
    feature_columns = main_result['feature_columns']
    le = main_result['le']
    class_names = main_result['class_names']
    X_test = main_result['X_test']
    y_test = main_result['y_test']
    y_pred = main_result['y_pred']
    bst = main_result['booster']

    plot_learning_curve(main_result['evals_result'], save_dir=RUN_DIR)
    plot_feature_importance(main_result['clf'], feature_columns, top_n=30, save_dir=RUN_DIR)

    MX, N_MX, report = conmtx(y_test, y_pred, le, save_dir=RUN_DIR,
                                   classification_config=training_core.current_settings())

    # --- モデル・ラベルエンコーダ・使用特徴量一覧も同じフォルダにまとめて保存 ---
    # ⑤ 混合予測タブで選べるよう、学習器として保存する（common/trained_models.py）
    from common.trained_models import save_model
    save_model(RUN_DIR, main_result, ALGORITHM, FEATURE_SET, smns, fc_parameters_mode=FC_PARAMETERS_MODE,
             details={'use_tsfresh_feature_selection': USE_TSFRESH_FEATURE_SELECTION,
                      'event_limits': {'duration': DURATION_LIMIT, 'baseline': BASELINE_LIMIT,
                                       'signal': SIGNAL_LIMIT},
                      'training': training_core.manifest_config(split, main_result)})

    def save_manifest():
        paths.write_run_manifest(
            RUN_DIR, RUN_TIMESTAMP, smns,
            config={
                'fc_parameters_mode': FC_PARAMETERS_MODE,
                'use_tsfresh_feature_selection': USE_TSFRESH_FEATURE_SELECTION,
                'tsfresh_feature_selection_fit': '学習用イベントのみ',
                'n_meta_features': len(meta_feature_cols),
                'event_limits': {'duration': DURATION_LIMIT, 'baseline': BASELINE_LIMIT, 'signal': SIGNAL_LIMIT},
                'training': training_core.manifest_config(split, main_result),
            },
            execution_time=time.time() - start_time,
            comparison_df=step1_comparison_df,
            extra_info={'feature_set_names': step1_feature_set_names},
        )

    save_manifest()
    _report(3, "クラス中心のネットワーク図を作成中...")
    dist_df = class_distance_heatmap(
        dnf, analysis_feature_cols, save_path=RUN_DIR / "class_distance_heatmap.png"
    )

    # --- クラス中心ネットワーク ---
    # pathway_edges には既知の反応・変換経路を (始点クラス名, 終点クラス名) のタプルで指定できる。
    pathway_edges = []  # 必要に応じて書き換える
    class_centroid_network(dist_df, pathway_edges=pathway_edges,
                            save_path=RUN_DIR / "class_centroid_network.png")

    # --- クラス間距離と混同行列(誤分類率)の相関解析 ---
    distance_confusion_correlation(
        dist_df, N_MX, smns, save_path=RUN_DIR / "distance_confusion_correlation.png"
    )

    # ---------------------------------------------------------
    # Step2: Permutation Importance（独立テストデータ）
    # ---------------------------------------------------------
    _report(4, "Step2: Permutation Importanceを計算中...")
    perm_importance_df = run_permutation_importance(
        main_result, n_repeats=10, n_jobs=N_JOBS, top_n=30, output_dir=RUN_DIR,
        max_samples=PERM_IMPORTANCE_MAX_SAMPLES,
    )

    # ---------------------------------------------------------
    # Step3: SHAPによるクラス別比較・誤分類分析
    # ---------------------------------------------------------
    _report(5, "Step3: SHAP分析中...")
    try:
        shap_result = run_shap_class_comparison(main_result, top_n=20, output_dir=RUN_DIR)
    except Exception:
        shap_result = None
        message = "学習・評価は完了、SHAP分析は失敗しました。"
        (RUN_DIR / "shap_error.txt").write_text(
            message + "\n\n" + traceback.format_exc(), encoding="utf-8"
        )
        print(message)

    # ---------------------------------------------------------
    # Step4: 物理量への再分類（Permutation Importance / SHAP の両方に適用）
    # ---------------------------------------------------------
    _report(6, "Step4: 物理カテゴリ別に集計中...")
    perm_with_category, perm_category_summary = build_physical_category_table(
        perm_importance_df, feature_col='feature', importance_col='importance_mean',
        extra_category_map=META_PHYSICAL_CATEGORY,
        title='Permutation Importance の物理カテゴリ別集計',
        output_path=RUN_DIR / 'step4_permutation_importance_by_category.png',
    )

    if shap_result is not None:
        shap_with_category, shap_category_summary = build_physical_category_table(
            shap_result['mean_abs_shap_overall'], feature_col='feature',
            importance_col='mean_abs_shap',
            extra_category_map=META_PHYSICAL_CATEGORY,
            title='SHAP重要度（mean|SHAP|）の物理カテゴリ別集計',
            output_path=RUN_DIR / 'step4_shap_importance_by_category.png',
        )

    # ---------------------------------------------------------
    # Step5: UMAPとの統合可視化
    # ---------------------------------------------------------
    _report(7, "Step5: UMAP統合可視化を作成中...")
    top_feature_for_color = perm_importance_df.iloc[0]['feature'] \
        if len(perm_importance_df) else None

    umap_result = run_umap_integration(
        main_result, shap_result=shap_result, top_feature=top_feature_for_color,
        top_n_shap_for_color=20, output_dir=RUN_DIR,
    )

    # ============================================================
    # rmc独自の追加解析（ヒストグラム統計・PCA/UMAP・統計検定・
    # SHAPクラス別重要度ヒートマップ・クラス間距離解析）
    # ============================================================
    _report(8, "追加解析（ヒストグラム・PCA/UMAP・統計検定・距離解析）中...")

    # --- ヒストグラム・統計データの作成と保存 ---
    hist_stats_df, summary_stats_df = data_stat(
        dnf,
        analysis_feature_cols,
        save_dir=RUN_DIR,
        feature_upper_limits={'relative_signal': 150, 'duration': 150},
    )

    # --- PCA / UMAP による次元削減の可視化 ---
    plot_dim_reduction(dnf, analysis_feature_cols, method='pca', save_path=RUN_DIR / "pca_2d.png")
    plot_dim_reduction(dnf, analysis_feature_cols, method='umap', save_path=RUN_DIR / "umap_2d.png")

    # --- 特徴量ごとの統計検定 (ANOVA / Kruskal-Wallis) ---
    stats_df = feature_group_tests(dnf, analysis_feature_cols, save_path=RUN_DIR / "feature_group_tests.csv")

    # --- 重要度と統計的有意性の比較 ---
    compare_df = compare_importance_and_stats(
        bst, feature_columns, stats_df, save_path=RUN_DIR / "importance_vs_stats.csv"
    )

    # --- SHAPのクラス別重要度ヒートマップ（Step3で計算済みのshap_values_listを再利用） ---
    if shap_result is not None:
        shap_importance_df = plot_shap_class_importance(
            shap_result['shap_values_list'], X_test, feature_columns, class_names,
            save_path=RUN_DIR / "shap_class_importance.png"
        )

        # --- SHAP順位とgainベース重要度・KW検定順位の比較 ---
        shap_compare_df = compare_shap_and_stats(
            shap_importance_df, compare_df, save_path=RUN_DIR / "shap_vs_importance_vs_stats.csv"
        )

    _report(9, "結果を保存・ZIP圧縮中...")
    execution_time = time.time() - start_time
    print(f"\n実行時間: {execution_time:.2f}秒")

    # --- 実行条件をmanifestとして保存（後から「どの設定の結果か」を追跡するため） ---
    save_manifest()

    # --- 保存フォルダをZIP圧縮してダウンロードしやすくする ---
    zip_path = shutil.make_archive(
        base_name=str(RUN_DIR), format="zip",
        root_dir=RUN_DIR.parent, base_dir=RUN_DIR.name
    )
    print(f"🗜️ 結果フォルダをZIP化しました: {zip_path}")

    print(f"\n今回の結果は {RUN_DIR} にまとめて保存しました。")

    _report(_TOTAL_ANALYSIS_STAGES, "完了")
    return RUN_DIR


if __name__ == '__main__':
    # 解析したいクラスの組み合わせを追加する。
    # 各要素について、独立した学習・held-out test評価・結果保存を順番に実行する。
    SMN_COMBINATIONS = [
        #['oxytocin',],
        #['AA31LTyr', 'AA20LGln','AA22Gly','AA29LPro','AA19LCys'],
        #['vasopressin', 'LILe','LTyr']
        #['vasopressin', 'LCys','LTyr','LPhe','LGlne','LAsn','LPro','LArg','Gly']
        #['Lys_pH12','Kme1_pH12','TriMeLys_pH12']
        #['Lys_pH12','Lys']#,['M1Lys','Kme1_pH12'],['M3Lys','TriMeLys_pH12']
        #['AspPhe','PheAsp']
        ['GlnVal','ValGln']
        #['ALTNA','GLTNA','CLTNA','TLTNA']
                
        #['BBBDO','BBNDO','BNBDO','NBBDO','BNNDO','NBNDO','NNNDO']

        #['oxytocin',  'LCys','LTyr','LIle','LGlne','LAsn','LPro','LLeu','Gly']

        #['oxytocin', 'LPhe','LTyr']
        # ['oxytocin', '別のクラス'],
        # ['vasopressin', '別のクラス'],
    ]

    all_results = []
    total_start_time = time.time()
    for combination_index, smns in enumerate(SMN_COMBINATIONS, start=1):
        print(
            f"\n{'=' * 70}\n"
            f"組み合わせ {combination_index}/{len(SMN_COMBINATIONS)}: {smns}\n"
            f"{'=' * 70}"
        )
        run_analysis(smns)
        all_results.append(smns)

    print(f"\n全{len(all_results)}組の解析が完了しました: {all_results}")
    print(f"総実行時間: {time.time() - total_start_time:.2f}秒")
