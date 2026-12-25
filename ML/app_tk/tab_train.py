# -*- coding: utf-8 -*-
"""③ 学習・評価タブ。

クラスの組み合わせを指定して train_xgboost_tsfresh / train_lightgbm_tsfresh /
train_xgboost_traditional の run_analysis() を実行し、レポート・混同行列・重要度を表示する。
"""

import threading
import json
import os
import tkinter as tk
from tkinter import messagebox, ttk

from lib.catalog import list_available_samples
from common.feature_store import list_versions, resolve_version
from common.derived_samples import group_base
from common.training_overlap import training_overlaps
from common import parallelism
from common.fc_parameters import FC_PARAMETER_MODES
from common.training_core import BALANCE_METHODS, DEFAULT_SETTINGS
from common.dtw import DEFAULT_PARAMS as DTW_DEFAULTS, NORMALIZE_METHODS
from common.quant import DEFAULT_PARAMS as QUANT_DEFAULTS
from common.attention_mil import DEFAULT_PARAMS as MIL_DEFAULTS, FLOAT_PARAMS as MIL_FLOAT_PARAMS
from tab_browser import RunResultView
from theme import MUTED, SUCCESS, WARNING
from widgets import CheckList, ProgressPanel, ScrollableFrame
from training_queue import TrainingQueue, execute as execute_training_queue

DEFAULT_PARALLEL_ROUNDS = 4   # 総当たり評価で同時に学習する回数の既定値
ALL_SOURCES = "すべて（旧形式を含む）"
MULTI_SOURCES = "複数のプロジェクトを選ぶ…"


def latest_revisions(names, versions, experiments):
    """Choose one completed revision per base within the visible sources."""
    latest = {}
    for name in names:
        version = next((v for v in versions.get(name, [])
                        if not experiments or v.get('ex') in experiments), None)
        base = group_base(name, version)
        if base == name:
            continue
        key = (version.get('derived_at') or version.get('run_id', ''), name)
        if base not in latest or key > latest[base]:
            latest[base] = key
    return {name for _, name in latest.values()}


def source_experiments(tab):
    """選択中の実験フォルダ（出どころ）の一覧。[] はすべて（旧形式を含む）。"""
    chosen = getattr(tab, 'experiments', None)
    if chosen is not None:
        return list(chosen)
    variable = getattr(tab, 'experiment', None)
    value = variable.get() if variable is not None else ''
    return [value] if value else []


def resolve_source(feature_set, sample, run_id, experiments):
    """選択中の実験フォルダの中からサンプルの抽出版を決める（複数なら最も新しい版）。"""
    if len(experiments) <= 1:
        return resolve_version(feature_set, sample, run_id,
                               experiment=experiments[0] if experiments else None)
    for version in list_versions(feature_set, sample):
        if version.get('ex') in experiments and run_id in (None, 'latest', version['run_id']):
            return version
    raise FileNotFoundError(f"{sample}: 選択した実験フォルダ（{'・'.join(experiments)}）に"
                            f"使える抽出結果がありません（{run_id or '最新'}）")

PIPELINES = {
    "rmc + XGBoost（tsfresh併用）": {
        "feature_set": "rmc", "module": "train_xgboost_tsfresh", "tsfresh": True,
    },
    "rmc + LightGBM（tsfresh併用）": {
        "feature_set": "rmc", "module": "train_lightgbm_tsfresh", "tsfresh": True,
    },
    "rmc + RandomForest（tsfresh併用）": {
        "feature_set": "rmc", "module": "train_randomforest_tsfresh", "tsfresh": True,
    },
    "rmb + XGBoost（波形12点特徴量のみ）": {
        "feature_set": "rmb", "module": "train_xgboost_traditional", "tsfresh": False,
    },
    "rmc波形 + k近傍DTW（1-NN DTW・抽出結果をそのまま使用）": {
        "feature_set": "rmc", "module": "train_knn_dtw", "tsfresh": False, "dtw": True,
    },
    "rmc波形 + QUANT（区間の分位点 + ExtraTrees・抽出結果をそのまま使用）": {
        "feature_set": "rmc", "module": "train_quant", "tsfresh": False, "quant": True,
    },
    "rmc + Attention MIL（tsfresh併用・グループ別の総当たり評価専用）": {
        "feature_set": "rmc", "module": "train_attention_mil", "tsfresh": True, "mil": True,
    },
    # rme: 前後0.5msの波形＋ベースライン変化の特徴量（rmc と同じ学習スクリプトを切り替えて使う）
    "rme + XGBoost（tsfresh＋前後のベースライン変化）": {
        "feature_set": "rme", "module": "train_xgboost_tsfresh", "tsfresh": True,
    },
    "rme + LightGBM（tsfresh＋前後のベースライン変化）": {
        "feature_set": "rme", "module": "train_lightgbm_tsfresh", "tsfresh": True,
    },
    "rme + RandomForest（tsfresh＋前後のベースライン変化）": {
        "feature_set": "rme", "module": "train_randomforest_tsfresh", "tsfresh": True,
    },
    "rme波形 + k近傍DTW（前後0.5msを含む波形）": {
        "feature_set": "rme", "module": "train_knn_dtw", "tsfresh": False, "dtw": True,
    },
    "rme波形 + QUANT（前後0.5msを含む波形）": {
        "feature_set": "rme", "module": "train_quant", "tsfresh": False, "quant": True,
    },
}


class TrainTab(ttk.Frame):
    def __init__(self, master, runner, on_runs_changed=None):
        super().__init__(master, padding=10)
        self.runner = runner
        self.on_runs_changed = on_runs_changed
        self.results = []  # [(smns, run_dir)]
        self._cancel_event = threading.Event()
        self.feature_versions = {}
        self.version_feature_set = None
        self.file_filter_rules = []
        self.sample_groups = {}
        self.training_queue = TrainingQueue()
        self.manual_features = {}

        paned = ttk.PanedWindow(self, orient="horizontal")
        paned.pack(fill="both", expand=True)

        # --- 左: 設定 ---
        # 必須の手順（1 実験フォルダ → 2 サンプル → 学習を開始）だけを常に表示し、
        # 任意の設定は折りたたみ欄にまとめる。既定のままでも学習できる。
        left_panel = ttk.Frame(paned, padding=(0, 0, 8, 0))
        paned.add(left_panel, weight=1)
        actions = ttk.LabelFrame(left_panel, text="学習を開始", padding=6)
        actions.pack(side="bottom", fill="x", pady=(6, 0))
        settings = ScrollableFrame(left_panel)
        settings.pack(fill="both", expand=True)
        left = settings.inner

        basic = ttk.LabelFrame(left, text="必須の手順", padding=6)
        basic.pack(fill="x", pady=(0, 6))
        ttk.Label(basic, text="手順1　抽出手法に合う学習パイプラインとプロジェクトを選ぶ").pack(anchor="w")
        self.pipeline = tk.StringVar(value=list(PIPELINES)[0])
        combo = ttk.Combobox(basic, textvariable=self.pipeline, values=list(PIPELINES),
                             state="readonly")
        combo.pack(fill="x", pady=(0, 4))
        combo.bind("<<ComboboxSelected>>", lambda _e: self._pipeline_changed())
        self.experiment = tk.StringVar()
        self.experiments = []
        source_row = ttk.Frame(basic)
        source_row.pack(fill="x")
        self.experiment_combo = ttk.Combobox(source_row, state="readonly", height=30)
        self.experiment_combo.pack(side="left", fill="x", expand=True)
        self.experiment_combo.bind("<<ComboboxSelected>>", self._filter_samples)
        ttk.Button(source_row, text="一覧を更新", command=self.refresh_samples).pack(side="left", padx=(4, 0))
        ttk.Button(basic, text="複数のプロジェクトを選ぶ",
                   command=self._choose_multiple_sources).pack(fill="x", pady=(2, 0))
        self.source_hint = ttk.Label(basic, wraplength=400, foreground=MUTED)
        self.source_hint.pack(fill="x", pady=(2, 6))

        ttk.Label(basic, text="手順2　学習するサンプルを2つ以上選択（初期選択は最新の改訂版）").pack(anchor="w")
        self._auto_revisions = True
        self.sample_selection_summary = tk.StringVar(value="選択中（0件）: なし")
        self.samples = CheckList(basic, height=12, on_change=self._samples_changed)
        self.samples.pack(fill="both", expand=True, pady=2)
        ttk.Label(basic, textvariable=self.sample_selection_summary,
                  wraplength=340).pack(anchor="w", fill="x")
        sample_actions = ttk.Frame(basic)
        sample_actions.pack(fill="x", pady=2)
        sample_actions.columnconfigure((0, 1, 2), weight=1, uniform="sample_actions")
        ttk.Button(sample_actions, text="最新の改訂版を選択",
                   command=self._select_revisions).grid(row=0, column=2, sticky="ew", padx=(2, 0))
        ttk.Button(sample_actions, text="すべて選択",
                   command=self.samples.select_all).grid(row=0, column=0, sticky="ew", padx=(0, 2))
        ttk.Button(sample_actions, text="すべて解除",
                   command=self.samples.clear_selection).grid(row=0, column=1, sticky="ew", padx=(2, 0))
        ttk.Label(basic, text="手順3　いちばん下の「学習を開始」を押す",
                  foreground=MUTED).pack(anchor="w", pady=(4, 0))

        # 詳細設定はスクロールせずに全項目を見渡せるよう、ボタン一つで開く別ウィンドウに
        # 3列で並べる（変更はその場で反映される。閉じても設定は残る）。
        advanced = self._settings_window(left, "詳細設定（任意・既定のままで学習できます）")
        self.advanced_section = advanced
        column0, column1, column2 = advanced.columns
        version_frame = ttk.LabelFrame(column0, text="使用する抽出結果の版", padding=6)
        version_frame.pack(fill="x", pady=(0, 6))
        ttk.Button(version_frame, text="抽出結果の日時・条件を確認 / 使用する版を選択",
                   command=self._choose_versions).pack(fill="x")
        self.version_summary = ttk.Label(version_frame, text="未指定のサンプルは最新の完了版を使用",
                                         wraplength=340)
        self.version_summary.pack(anchor="w")

        group_frame = ttk.LabelFrame(column1, text="分類単位・グループ設定", padding=6)
        group_frame.pack(fill="x", pady=(0, 6))
        self.classification_mode = tk.StringVar(value="sample")
        ttk.Radiobutton(group_frame, text="サンプル別（従来）", variable=self.classification_mode,
                        value="sample").pack(anchor="w")
        ttk.Radiobutton(group_frame, text="グループ別", variable=self.classification_mode,
                        value="group").pack(anchor="w")
        ttk.Button(group_frame, text="グループ名・所属サンプルを設定 / 保存・読込",
                   command=self._choose_groups).pack(fill="x")
        self.group_summary = ttk.Label(group_frame, text="グループ未設定", wraplength=380)
        self.group_summary.pack(fill="x")
        self.split_mode = tk.StringVar(value="event")
        ttk.Radiobutton(group_frame, text="評価：イベント単位", variable=self.split_mode,
                        value="event").pack(anchor="w")
        ttk.Radiobutton(group_frame, text="評価：元サンプル単位（各群3サンプル以上）",
                        variable=self.split_mode, value="sample").pack(anchor="w")
        ttk.Radiobutton(group_frame, text="評価：各群1サンプルずつ抜く総当たり（各群2サンプル以上）",
                        variable=self.split_mode, value="holdout_rounds").pack(anchor="w")
        ttk.Label(group_frame, text="総当たり：各群から1サンプルずつテスト用に抜き、残りで学習して"
                  "Macro F1を出す。全組み合わせ（例：5×5＝25通り）の平均でグループの識別能を見ます。"
                  "学習回数が組み合わせ数倍になります。学習器は保存しません。",
                  wraplength=380, foreground=MUTED).pack(fill="x")
        parallel_row = ttk.Frame(group_frame)
        parallel_row.pack(fill="x", pady=(2, 0))
        ttk.Label(parallel_row, text="総当たりで同時に学習する回数").pack(side="left")
        self.parallel_rounds = tk.StringVar(value=str(DEFAULT_PARALLEL_ROUNDS))
        ttk.Spinbox(parallel_row, from_=1, to=12, textvariable=self.parallel_rounds,
                    width=4).pack(side="left", padx=4)
        ttk.Label(group_frame, text=f"このPCのCPUは {os.cpu_count() or '?'} コア。同時に学習するほど速くなりますが、"
                  "メモリを多く使います。メモリ不足で止まる場合は減らしてください（1＝1回ずつ）。",
                  wraplength=380, foreground=MUTED).pack(fill="x")
        permutation_row = ttk.Frame(group_frame)
        permutation_row.pack(fill="x", pady=(2, 0))
        ttk.Label(permutation_row, text="ROCの並べ替え検定の回数（0＝しない）").pack(side="left")
        self.roc_permutations = tk.StringVar(value="0")
        ttk.Spinbox(permutation_row, from_=0, to=1000, increment=10, textvariable=self.roc_permutations,
                    width=6).pack(side="left", padx=4)
        ttk.Label(group_frame, text="総当たりでは、サンプル単位のROC（leave-pair-out AUC・95%信頼区間・"
                  "感度/特異度）も自動で出します。並べ替え検定は群ラベルを入れ替えて総当たり全体をやり直すため、"
                  "学習時間が（回数＋1）倍になります（Attention MILでは行いません）。",
                  wraplength=380, foreground=MUTED).pack(fill="x")
        ttk.Label(group_frame, text="グループ別では登録した全所属サンプルで1回学習します。\n"
                  "実行する内容は「複数の組み合わせ」欄に表示します。", wraplength=380).pack(fill="x")

        self.tsfresh_frame = ttk.LabelFrame(column0, text="tsfresh設定", padding=6)
        self.tsfresh_frame.pack(fill="x", pady=(0, 6))
        self.fc_mode = tk.StringVar(value="minimal")
        for mode, label in FC_PARAMETER_MODES.items():
            ttk.Radiobutton(self.tsfresh_frame, text=label, value=mode,
                            variable=self.fc_mode).pack(anchor="w")
        self.use_selection = tk.BooleanVar(value=True)
        ttk.Checkbutton(self.tsfresh_frame, text="tsfresh特徴量選択を使う（学習用データのみで選択）",
                        variable=self.use_selection).pack(anchor="w")
        self.dtw_features = tk.BooleanVar(value=False)
        ttk.Checkbutton(self.tsfresh_frame, text="DTW距離を特徴量に追加（「既存+tsfresh+DTW距離」も学習して比較）",
                        variable=self.dtw_features, command=self._update_dtw_frame).pack(anchor="w")
        ttk.Label(self.tsfresh_frame, text="各クラスの代表波形までのDTW距離を足します。設定は「DTW設定」欄。"
                  "代表は分割ごとに学習用データだけから選びます。計算時間が延び、学習器は保存しません。",
                  wraplength=380, foreground=MUTED).pack(fill="x")

        # k近傍DTW 専用の設定（DTWのパイプラインを選んだときだけ表示）
        self.dtw_frame = ttk.LabelFrame(column0, text="DTW設定", padding=6)
        self.dtw_vars = {key: tk.StringVar(value=str(DTW_DEFAULTS[key]))
                         for key in ('length', 'window', 'k', 'n_prototypes')}
        for key, label, low, high, step in (
                ('length', '波形の点数（線形補間でそろえる）', 8, 1000, 8),
                ('window', 'ずらせる幅（長さに対する割合 0〜1）', 0, 1, 0.05),
                ('k', '近傍数 k（1 = 1-NN DTW）', 1, 99, 1),
                ('n_prototypes', '各クラスの代表波形の本数', 1, 100000, 50)):
            row = ttk.Frame(self.dtw_frame)
            row.pack(fill="x", pady=1)
            ttk.Label(row, text=label).pack(side="left")
            ttk.Spinbox(row, from_=low, to=high, increment=step, textvariable=self.dtw_vars[key],
                        width=7).pack(side="right")
        ttk.Label(self.dtw_frame, text="波形の正規化").pack(anchor="w")
        self.dtw_normalize = tk.StringVar(value=NORMALIZE_METHODS[DTW_DEFAULTS['normalize']])
        ttk.Combobox(self.dtw_frame, textvariable=self.dtw_normalize, values=list(NORMALIZE_METHODS.values()),
                     state="readonly").pack(fill="x")
        ttk.Label(self.dtw_frame, text="rmc の抽出結果（ANAL）の波形をそのまま使います。代表波形は学習用データだけから"
                  "各クラス同じ本数を選ぶため、偏りへの対処・特徴量の選択は使いません。計算時間は"
                  "おおよそ「テストイベント数 × 代表の総数 × 点数²× 窓」に比例します。"
                  "学習器は保存しません（混合予測には未対応）。",
                  wraplength=380, foreground=MUTED).pack(fill="x", pady=(2, 0))

        # QUANT 専用の設定（QUANTのパイプラインを選んだときだけ表示）
        self.quant_frame = ttk.LabelFrame(column0, text="QUANT設定", padding=6)
        self.quant_vars = {key: tk.StringVar(value=str(QUANT_DEFAULTS[key]))
                           for key in ('length', 'depth', 'div', 'n_estimators', 'max_features')}
        for key, label, low, high, step in (
                ('length', '波形の点数（線形補間でそろえる）', 8, 1000, 8),
                ('depth', '区切りの段数（全体・2等分・4等分…）', 1, 10, 1),
                ('div', '分位点の間隔（区間の何点ごとに1つ）', 1, 64, 1),
                ('n_estimators', 'ExtraTrees の木の本数', 1, 5000, 50),
                ('max_features', '各分岐で使う特徴量の割合（0〜1）', 0.01, 1, 0.05)):
            row = ttk.Frame(self.quant_frame)
            row.pack(fill="x", pady=1)
            ttk.Label(row, text=label).pack(side="left")
            ttk.Spinbox(row, from_=low, to=high, increment=step, textvariable=self.quant_vars[key],
                        width=7).pack(side="right")
        ttk.Label(self.quant_frame, text="波形の正規化").pack(anchor="w")
        self.quant_normalize = tk.StringVar(value=NORMALIZE_METHODS[QUANT_DEFAULTS['normalize']])
        ttk.Combobox(self.quant_frame, textvariable=self.quant_normalize, values=list(NORMALIZE_METHODS.values()),
                     state="readonly").pack(fill="x")
        ttk.Label(self.quant_frame, text="rmc の抽出結果（ANAL）の波形をそのまま使います（抽出し直し不要）。"
                  "元の波形・差分・2階差分・フーリエ振幅を区間に分け、各区間の分位点を特徴量にして ExtraTrees で"
                  "分類します。変換はイベントごとに決まるため、学習データの情報は混ざりません。偏りへの対処は"
                  "他と共通、特徴量の選択は使いません。点数を増やすと特徴量の数とメモリがほぼ比例して増えます。"
                  "学習器は保存しません（混合予測には未対応）。",
                  wraplength=380, foreground=MUTED).pack(fill="x", pady=(2, 0))

        # Attention MIL 専用の設定（MILのパイプラインを選んだときだけ表示）
        self.mil_frame = ttk.LabelFrame(column0, text="Attention MIL設定", padding=6)
        self.mil_vars = {key: tk.StringVar(value=str(MIL_DEFAULTS[key])) for key in MIL_DEFAULTS}
        for key, label, low, high, step in (
                ('bag_size', '1つの bag のイベント数', 2, 100000, 16),
                ('bags_per_class', '学習：各エポックで各群から作る bag の数', 1, 100000, 16),
                ('epochs', '学習のエポック数', 1, 10000, 5),
                ('hidden', '隠れ層の次元', 2, 4096, 16),
                ('attention_dim', 'attention の次元', 2, 4096, 8),
                ('dropout', 'dropout（0〜0.9）', 0, 0.9, 0.05),
                ('learning_rate', '学習率', 0.00001, 1, 0.0005),
                ('weight_decay', 'weight decay', 0, 1, 0.0001),
                ('test_bags', 'テスト：元サンプルごとの bag の数', 1, 100000, 50)):
            row = ttk.Frame(self.mil_frame)
            row.pack(fill="x", pady=1)
            ttk.Label(row, text=label).pack(side="left")
            ttk.Spinbox(row, from_=low, to=high, increment=step, textvariable=self.mil_vars[key],
                        width=8).pack(side="right")
        ttk.Label(self.mil_frame, text="同じ元サンプルのイベントの集まり（bag）に群のラベルを付けて学習し、識別に効く"
                  "イベントに重み（attention）を置いてまとめます。グループ別分類の「各群1サンプルずつ抜く総当たり」"
                  "でのみ使えます。同じ大きさのイベント単位MLPも学習し、同じテスト bag で「確率の平均」「多数決」と"
                  "比べます。クラスの偏りは各群同じ数の bag で対処するため「クラスの偏りへの対処」・探索は使いません。"
                  "tsfresh特徴量の選択は各回の学習用だけで行います。学習器は保存しません（混合予測には未対応）。",
                  wraplength=380, foreground=MUTED).pack(fill="x", pady=(2, 0))

        feature_frame = ttk.LabelFrame(column2, text="学習に使う特徴量", padding=6)
        feature_frame.pack(fill="x", pady=(0, 6))
        ttk.Button(feature_frame, text="特徴量を選択 / 除外（検索・一括選択）",
                   command=self._choose_training_features).pack(fill="x")
        self.feature_selection_summary = ttk.Label(feature_frame, text="全特徴量を候補に使用", wraplength=400)
        self.feature_selection_summary.pack(fill="x", pady=3)
        ttk.Button(feature_frame, text="全特徴量を候補に戻す", command=self._reset_training_features).pack(fill="x")
        self.fc_mode.trace_add('write', lambda *_: self._update_feature_summary())

        # 全パイプライン共通の学習設定（common/training_core.py）
        training_frame = self.training_frame = ttk.LabelFrame(column2, text="学習設定（全パイプライン共通）", padding=6)
        training_frame.pack(fill="x", pady=(0, 6))
        ttk.Label(training_frame, text="クラスの偏りへの対処").pack(anchor="w")
        self.balance = tk.StringVar(value=BALANCE_METHODS[DEFAULT_SETTINGS["balance"]])
        ttk.Combobox(training_frame, textvariable=self.balance, values=list(BALANCE_METHODS.values()),
                     state="readonly").pack(fill="x", pady=(0, 4))
        tune_row = ttk.Frame(training_frame)
        tune_row.pack(fill="x")
        self.tune = tk.BooleanVar(value=DEFAULT_SETTINGS["tune"])
        ttk.Checkbutton(tune_row, text="ハイパーパラメータを探索する　候補数",
                        variable=self.tune).pack(side="left")
        self.n_trials = tk.StringVar(value=str(DEFAULT_SETTINGS["n_trials"]))
        ttk.Spinbox(tune_row, from_=1, to=200, textvariable=self.n_trials, width=5).pack(side="left", padx=4)
        ttk.Label(training_frame, text="イベント単位の評価では学習用/テスト用を8:2に分けます。"
                  "元サンプル単位の評価も上で選択できます。探索すると学習時間は約（候補数+1）倍になります。", wraplength=380).pack(anchor="w", pady=(4, 0))

        self._build_cpu_settings(column2)

        filter_frame = ttk.LabelFrame(column2, text="学習ファイルの絞り込み", padding=6)
        filter_frame.pack(fill="x", pady=(0, 6))
        self.settings_end = ttk.Frame(filter_frame)
        self.settings_end.pack(fill="x")
        ttk.Button(filter_frame, text="学習ファイルの絞り込みを設定",
                   command=self._choose_file_filters).pack(fill="x", pady=2)
        ttk.Label(filter_frame, text="distanceもここで指定します（例：distance.mean = 0.54）。", wraplength=400).pack(anchor="w")
        self.file_filter_summary = ttk.Label(filter_frame, text="ファイル絞り込み：なし", wraplength=400)
        self.file_filter_summary.pack(fill="x")

        batch = self._collapsible(left, "複数の組み合わせをまとめて学習（任意）")
        self.batch_section = batch
        ttk.Label(batch.body, text="1回だけ学習するなら不要です。手順2で選んだサンプルを追加すると、"
                  "1行につき1回ずつ学習します。", wraplength=380, foreground=MUTED).pack(anchor="w")
        self.add_combo_button = ttk.Button(batch.body, text="選択中のサンプルを組み合わせに追加 ↓",
                                          command=self._add_combo)
        self.add_combo_button.pack(fill="x", pady=2)
        self.execution_label = ttk.Label(batch.body, text="実行する組み合わせ（1行につき1回の学習）", wraplength=380)
        self.execution_label.pack(anchor="w", pady=(6, 0))
        execution_frame = ttk.Frame(batch.body)
        execution_frame.pack(fill="x", pady=2)
        self.combos = tk.Listbox(execution_frame, height=5, exportselection=False)
        self.combos.pack(fill="x", pady=2)
        self.group_preview = tk.Listbox(execution_frame, height=5, exportselection=False)
        self.remove_combo_button = ttk.Button(batch.body, text="選択した組み合わせを削除", command=self._remove_combo)
        self.remove_combo_button.pack(fill="x")

        queue_frame = ttk.LabelFrame(batch.body, text='学習セットの待機一覧（条件を変えて続けて学習）', padding=6)
        queue_frame.pack(fill='x', pady=6)
        ttk.Button(queue_frame, text='現在のサンプル・学習条件をセットに登録', command=self._enqueue).pack(fill='x')
        queue_body = ttk.Frame(queue_frame)
        queue_body.pack(fill='x', pady=4)
        self.queue_tree = ttk.Treeview(queue_body, columns=('id', 'settings', 'state'), show='headings', height=5, selectmode='extended')
        for key, text, width in [('id', 'セット', 50), ('settings', '実験・サンプル・条件', 310), ('state', '状態', 90)]:
            self.queue_tree.heading(key, text=text)
            self.queue_tree.column(key, width=width)
        vertical = ttk.Scrollbar(queue_body, orient='vertical', command=self.queue_tree.yview)
        vertical.pack(side='right', fill='y')
        self.queue_tree.pack(side='left', fill='both', expand=True)
        self.queue_tree.configure(yscrollcommand=vertical.set)
        scroll = ttk.Scrollbar(queue_frame, orient='horizontal', command=self.queue_tree.xview)
        scroll.pack(fill='x')
        self.queue_tree.configure(xscrollcommand=scroll.set)
        buttons = ttk.Frame(queue_frame)
        buttons.pack(fill='x')
        ttk.Button(buttons, text='選択セットを削除', command=self._remove_queued).pack(side='left')
        ttk.Button(buttons, text='選択セットを再実行待ちにする', command=self._retry_queued).pack(side='left', padx=4)
        ttk.Button(queue_frame, text='選択セットの登録条件を確認', command=self._show_queued).pack(fill='x', pady=(4, 0))
        self.queue_summary = ttk.Label(queue_frame, text='0セット', wraplength=400)
        self.queue_summary.pack(fill='x')
        ttk.Label(queue_frame, text='登録後に設定を変えても登録済みの条件は変わりません。\n実行中も追加できます。中止した場合、未着手のセットは待機状態で残します。', wraplength=400).pack(fill='x')

        # --- 実行欄（常に表示） ---
        self.ready_label = ttk.Label(actions, wraplength=400)
        self.ready_label.pack(anchor="w")
        self.run_hint = ttk.Label(actions, wraplength=400, foreground=MUTED)
        run_row = ttk.Frame(actions)
        run_row.pack(fill="x", pady=4)
        run_row.columnconfigure(0, weight=3)
        run_row.columnconfigure(1, weight=1)
        self.run_button = ttk.Button(run_row, text="▶ 学習を開始", style="Execute.TButton",
                                     command=self._run)
        self.run_button.grid(row=0, column=0, sticky="ew", ipady=4, padx=(0, 4))
        self.cancel_button = ttk.Button(run_row, text="学習を中止", command=self._cancel,
                                        state="disabled")
        self.cancel_button.grid(row=0, column=1, sticky="ew", ipady=4)
        self.progress = ProgressPanel(actions, log_height=2, percent=True)
        self.progress.message.configure(wraplength=480, justify="left")
        self.progress.pack(fill="both", expand=True)
        self._queue_poll_id = self.after(200, self._refresh_queue)
        self.bind('<Destroy>', self._queue_destroyed)

        # --- 右: 結果 ---
        right = ttk.Frame(paned)
        paned.add(right, weight=3)
        top = ttk.Frame(right)
        top.pack(fill="x")
        ttk.Label(top, text="今回の結果").pack(side="left")
        self.result_choice = tk.StringVar()
        self.result_combo = ttk.Combobox(top, textvariable=self.result_choice, state="readonly")
        self.result_combo.pack(side="left", fill="x", expand=True, padx=6)
        self.result_combo.bind("<<ComboboxSelected>>", lambda _e: self._show_selected())
        self.view = RunResultView(right)
        self.view.pack(fill="both", expand=True, pady=4)

        runner.add_busy_listener(lambda busy: self.run_button.configure(
            state="disabled" if busy else "normal"))
        runner.add_busy_listener(self._busy_changed)
        self.classification_mode.trace_add('write', lambda *_: self._classification_changed())
        self.split_mode.trace_add('write', lambda *_: self._classification_changed())
        self._classification_changed()
        self._pipeline_changed()

    # --- 画面構成 ---
    def _collapsible(self, parent, title):
        """見出しボタンで開閉する欄。中身は戻り値の .body に配置する（初期状態は閉じる）。"""
        section = ttk.Frame(parent)
        section.pack(fill="x", pady=(0, 6))
        section.title = title
        section.body = ttk.Frame(section, padding=(8, 4, 0, 0))
        section.opened = False

        def toggle():
            section.opened = not section.opened
            if section.opened:
                section.body.pack(fill="x")
            else:
                section.body.pack_forget()
            section.header.configure(text=("▼ " if section.opened else "▶ ") + section.title)

        section.header = ttk.Button(section, text="▶ " + title, command=toggle)
        section.header.pack(fill="x")
        return section

    def _settings_window(self, parent, title):
        """ボタン一つで全項目を一度に表示する設定ウィンドウ。

        中身は戻り値の .columns（3列）に配置する。ウィンドウは作成時は隠しておき、
        閉じても破棄せず隠すだけなので、変数・ウィジェットと設定値はそのまま残る。
        """
        section = ttk.Frame(parent)
        section.pack(fill="x", pady=(0, 6))
        section.title = title
        window = section.window = tk.Toplevel(self)
        window.withdraw()
        window.title("学習・評価：詳細設定")
        window.transient(self.winfo_toplevel())
        frame = ttk.Frame(window, padding=10)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="変更はすぐに反映されます。閉じても設定は残ります。",
                  foreground=MUTED).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 6))
        section.columns = []
        for index in range(3):
            column = ttk.Frame(frame)
            column.grid(row=1, column=index, sticky="nsew", padx=(0 if index == 0 else 8, 0))
            frame.columnconfigure(index, weight=1, uniform="advanced_columns")
            section.columns.append(column)
        ttk.Button(frame, text="閉じる", command=lambda: hide()).grid(
            row=2, column=2, sticky="e", pady=(8, 0))
        section.opened = False

        def label(opened):
            return ("▲ 閉じる：" if opened else "⚙ 開く：") + section.title + "（別ウィンドウで全項目を表示）"

        def hide():
            section.opened = False
            window.withdraw()
            section.header.configure(text=label(False))

        def toggle():
            if section.opened:
                hide()
                return
            section.opened = True
            window.update_idletasks()
            width = max(window.winfo_reqwidth(), 1100)
            height = min(window.winfo_reqheight(), window.winfo_screenheight() - 80)
            top = self.winfo_toplevel()
            x = max(0, min(top.winfo_rootx() + 40, window.winfo_screenwidth() - width))
            y = max(0, top.winfo_rooty() + 40)
            window.geometry(f"{width}x{height}+{x}+{y}")
            window.deiconify()
            window.lift()
            window.focus_set()
            section.header.configure(text=label(True))

        window.protocol("WM_DELETE_WINDOW", hide)
        section.label = label
        section.header = ttk.Button(section, text=label(False), command=toggle)
        section.header.pack(fill="x")
        return section

    def _build_cpu_settings(self, parent):
        """CPU並列数（tsfresh・学習）。既定はこのPCの推奨値、手動の値はPCごとに保存する。"""
        logical, physical, memory_gb = parallelism.machine_info()
        self.recommended_jobs = parallelism.recommended_jobs(logical, physical, memory_gb)
        saved = parallelism.load_setting()
        frame = ttk.LabelFrame(parent, text="CPU並列数（このPCだけの設定）", padding=6)
        frame.pack(fill="x", pady=(0, 6))
        self.auto_jobs = tk.BooleanVar(value=saved is None)
        self.n_jobs = tk.StringVar(value=str(saved or self.recommended_jobs))
        row = ttk.Frame(frame)
        row.pack(fill="x")
        ttk.Checkbutton(row, text=f"自動（このPCの推奨 {self.recommended_jobs}）",
                        variable=self.auto_jobs, command=self._jobs_changed).pack(side="left")
        ttk.Label(row, text="　手動").pack(side="left")
        self.n_jobs_spin = ttk.Spinbox(row, from_=1, to=max(logical, 1), textvariable=self.n_jobs, width=4,
                                       command=self._jobs_changed)
        self.n_jobs_spin.pack(side="left", padx=4)
        self.n_jobs_spin.bind("<FocusOut>", lambda _e: self._jobs_changed())
        self.n_jobs_spin.bind("<Return>", lambda _e: self._jobs_changed())
        machine = f"論理{logical}・物理{physical or '?'}コア"
        if memory_gb:
            machine += f"・メモリ{memory_gb:.0f}GB"
        ttk.Label(frame, text=f"このPC：{machine}。tsfresh特徴量の計算を同時にいくつ走らせるかです。"
                  "増やすほど速くなりますが、メモリを多く使います。メモリ不足で止まる・"
                  "PCが重いときは減らしてください。推奨値は物理コア数・メモリ"
                  f"（1並列{parallelism.GB_PER_JOB}GB）から自動で決めています。",
                  wraplength=380, foreground=MUTED).pack(fill="x")
        self._jobs_changed(save=False)

    def _jobs_changed(self, save=True):
        """並列数の欄を反映し、手動の値ならこのPCに保存する（自動なら保存を消す）。"""
        auto = bool(self.auto_jobs.get())
        self.n_jobs_spin.configure(state="disabled" if auto else "normal")
        if auto:
            self.n_jobs.set(str(self.recommended_jobs))
        if not save:
            return
        try:
            parallelism.save_setting(None if auto else self._n_jobs())
        except (OSError, ValueError) as error:
            messagebox.showerror("CPU並列数", str(error))

    def _n_jobs(self):
        """学習に使う並列数。手動欄が不正なら ValueError。"""
        if self.auto_jobs.get():
            return self.recommended_jobs
        try:
            value = int(self.n_jobs.get())
        except ValueError:
            raise ValueError(f"CPU並列数は整数で入力してください: {self.n_jobs.get()}") from None
        if value < 1:
            raise ValueError("CPU並列数は1以上にしてください。")
        return value

    def _custom_settings(self):
        """既定から変えている詳細設定の一覧（閉じた欄の見出しに表示する）。"""
        changed = []
        if self.pipeline.get() != list(PIPELINES)[0]:
            changed.append("パイプライン")
        if self.feature_versions:
            changed.append("抽出版")
        if self.classification_mode.get() == 'group':
            changed.append("グループ別")
        if self.split_mode.get() != 'event':
            changed.append("評価単位")
        if PIPELINES[self.pipeline.get()]["tsfresh"] and (
                self.fc_mode.get() != 'minimal' or not self.use_selection.get() or self.dtw_features.get()):
            changed.append("tsfresh")
        if self._selected_training_features() is not None:
            changed.append("特徴量")
        if (self.balance.get() != BALANCE_METHODS[DEFAULT_SETTINGS["balance"]]
                or bool(self.tune.get()) != bool(DEFAULT_SETTINGS["tune"])):
            changed.append("学習設定")
        if self.file_filter_rules:
            changed.append("ファイル絞り込み")
        if not self.auto_jobs.get():
            changed.append("CPU並列数")
        return changed

    def _update_ready(self, jobs):
        """実行欄の「次に何をすればよいか」とボタン名を、現在の状態に合わせて更新する。"""
        waiting = sum(job['state'] == '待機' for job in jobs)
        grouped = self.classification_mode.get() == 'group'
        combos = self.combos.size()
        selected = len(self.samples.get_selected())
        if waiting:
            text, ok = f"✔ 待機中の学習セット {waiting} 件を順番に学習できます", True
            button = f"▶ 学習を開始（待機セット {waiting} 件）"
        elif grouped:
            ok = bool(self.sample_groups)
            text = ("✔ 登録したグループで学習できます" if ok else
                    "グループが未設定です：詳細設定の「グループ名・所属サンプルを設定」で登録してください")
            button = ("▶ 学習を開始（総当たり）" if self.split_mode.get() == 'holdout_rounds'
                      else "▶ 学習を開始（グループ別）")
        elif combos:
            text, ok = f"✔ 登録した組み合わせ {combos} 件を順番に学習できます", True
            button = f"▶ 学習を開始（組み合わせ {combos} 件）"
        else:
            ok = selected >= 2
            text = (f"✔ 選択中の {selected} サンプルで学習できます" if ok else
                    f"手順2でサンプルをあと {2 - selected} つ以上選んでください")
            button = "▶ 学習を開始"
        if self.ready_label.cget("text") != text:
            self.ready_label.configure(text=text, foreground=SUCCESS if ok else WARNING)
        if self.run_button.cget("text") != button:
            self.run_button.configure(text=button)
        changed = self._custom_settings()
        title = ("詳細設定（任意）— 変更あり: " + "、".join(changed) if changed else
                 "詳細設定（任意・既定のままで学習できます）")
        if self.advanced_section.title != title:
            self.advanced_section.title = title
            self.advanced_section.header.configure(
                text=self.advanced_section.label(self.advanced_section.opened))
        batch_title = ("複数の組み合わせをまとめて学習（任意）"
                       + (f"— 組み合わせ {combos} 件" if combos else "")
                       + (f"— 待機セット {waiting} 件" if waiting else ""))
        if self.batch_section.title != batch_title:
            self.batch_section.title = batch_title
            self.batch_section.header.configure(
                text=("▼ " if self.batch_section.opened else "▶ ") + batch_title)

    # --- 入力 ---
    def _classification_changed(self):
        grouped = self.classification_mode.get() == 'group'
        self.add_combo_button.configure(state='disabled' if grouped else 'normal')
        self.remove_combo_button.configure(state='disabled' if grouped else 'normal')
        if grouped:
            self.combos.pack_forget()
            self.group_preview.delete(0, 'end')
            for name, members in self.sample_groups.items():
                self.group_preview.insert('end', f'{name}: {", ".join(members)}')
            if not self.sample_groups:
                self.group_preview.insert('end', 'グループ未設定：上の設定ボタンから登録してください。')
            self.group_preview.pack(fill='x', pady=2)
            count = sum(len(members) for members in self.sample_groups.values())
            self.execution_label.configure(text=f'実行予定：グループ分類を1回（{len(self.sample_groups)}群・{count}サンプル）')
            split_mode = getattr(self, 'split_mode', None)
            if split_mode is not None and split_mode.get() == 'holdout_rounds':
                from common.group_holdout import round_count
                rounds = round_count(self.sample_groups)
                self.execution_label.configure(
                    text=f'実行予定：各群1サンプルずつ抜く総当たり {rounds} 通り（{len(self.sample_groups)}群・{count}サンプル）')
                self.run_hint.configure(text=f'総当たり：{rounds} 回学習し、Macro F1 の平均を出します。')
            else:
                self.run_hint.configure(text='グループ別：現在の全グループで1回学習します。')
            self.run_hint.pack(anchor="w", pady=(0, 2), after=getattr(self, 'ready_label', None))
        else:
            self.group_preview.pack_forget()
            self.combos.pack(fill='x', pady=2)
            self.execution_label.configure(text='実行する組み合わせ（1行につき1回の学習）')
            self.run_hint.configure(text='')
            self.run_hint.pack_forget()

    def apply_review_selection(self, feature_set, samples, versions, rules):
        if hasattr(self, 'classification_mode'):
            self.classification_mode.set('sample')
        matching = [name for name, settings in PIPELINES.items()
                    if settings['feature_set'] == feature_set]
        if not matching:
            messagebox.showerror('未対応の特徴量セット', f'{feature_set} の学習パイプラインはまだありません。')
            return False
        if self.pipeline.get() not in matching:
            self.pipeline.set(matching[0])
            self._pipeline_changed()
        # Review may supply versions from a different source, or multiple sources.
        self.experiment.set('')
        self.experiments = []
        self.refresh_samples()
        self.feature_versions = dict(versions)
        self.version_feature_set = feature_set
        self.version_summary.configure(text=f'精査で使用した版を固定: {len(versions)} サンプル')
        self.samples.clear_selection()
        for index, name in enumerate(self.samples.listbox.get(0, 'end')):
            if name in samples:
                self.samples.listbox.selection_set(index)
        self.samples._changed()
        self.combos.delete(0, 'end')
        self.combos.insert('end', ', '.join(samples))
        self._set_file_filters(rules)
        self.progress.log('\n精査画面のサンプル・抽出版・ファイル条件を反映しました。\n'
                          '組み合わせ一覧は今回のサンプルに置き換えました。\n'
                          '学習設定を確認して「学習を開始」を押してください。\n')
        return True

    def _select_revisions(self, *, automatic=False):
        box = self.samples.listbox
        names = box.get(0, 'end')
        latest = latest_revisions(names, self._source_versions, self.experiments)
        if not automatic and not latest:
            messagebox.showinfo('最新の改訂版', '現在の一覧には改訂版がありません。選択は変更していません。', parent=self)
            return
        pinned = latest.intersection(self.feature_versions)
        if pinned:
            if automatic or not messagebox.askyesno(
                    '版指定の解除', f'選択対象の {len(pinned)} サンプルの版指定を解除して最新版を使いますか？', parent=self):
                return
            for name in pinned:
                self.feature_versions.pop(name)
            self.version_summary.configure(text=f'版を指定: {len(self.feature_versions)} サンプル / その他は最新')
        box.selection_clear(0, 'end')
        for index, name in enumerate(names):
            if name in latest:
                box.selection_set(index)
        self.samples._changed()
        self._auto_revisions = True

    def _samples_changed(self, selected):
        self._auto_revisions = False
        names = ", ".join(selected[:3]) if selected else "なし"
        if len(selected) > 3:
            names += f" ほか{len(selected) - 3}件"
        self.sample_selection_summary.set(f"選択中（{len(selected)}件）: {names}")

    def _choose_file_filters(self):
        from common.file_review import load_events, file_statistics
        from training_filters import FileFilterDialog

        if self.runner.busy:
            return
        names = list(dict.fromkeys(self.samples.get_selected() +
                     [s.strip() for line in self.combos.get(0, "end")
                      for s in line.split(",") if s.strip()]))
        if getattr(self, 'classification_mode', None) is not None and self.classification_mode.get() == 'group':
            names = [s for members in self.sample_groups.values() for s in members]
        if not names:
            messagebox.showinfo("サンプルを選んでください", "サンプルを選ぶか、組み合わせを追加してください。")
            return
        feature_set = PIPELINES[self.pipeline.get()]["feature_set"]
        try:
            experiments = source_experiments(self)
            versions = {s: resolve_source(feature_set, s, self.feature_versions.get(s), experiments)['run_id']
                        for s in names}
        except (OSError, ValueError) as exc:
            messagebox.showerror("抽出結果を確認してください", str(exc))
            return

        def task(progress):
            return file_statistics(load_events(feature_set, names, progress, versions))

        def done(files):
            if files.empty:
                messagebox.showerror("入力エラー", "絞り込み対象のファイルがありません。")
                return
            FileFilterDialog(self, files, self.file_filter_rules, self._set_file_filters)

        self.runner.run(task, self.progress, on_done=done)

    def _set_file_filters(self, rules):
        self.file_filter_rules = list(rules)
        description = " AND ".join(f"{c} {op} {v}" for c, op, v in rules) or "なし"
        self.file_filter_summary.configure(text=f"ファイル絞り込み：{description}")

    def refresh_samples(self):
        feature_set = PIPELINES[self.pipeline.get()]["feature_set"]
        if self.version_feature_set != feature_set:
            self.feature_versions = {}
            self.version_feature_set = feature_set
            self._set_file_filters([])
        self._sample_names = list_available_samples(feature_set)
        self._source_versions = {name: list_versions(feature_set, name) for name in self._sample_names}
        self._experiments = sorted({v['ex'] for versions in self._source_versions.values()
                                    for v in versions if v.get('ex')})
        self.experiment_combo.configure(values=[ALL_SOURCES, *self._experiments, MULTI_SOURCES])
        previous = source_experiments(self)
        self._apply_sources([e for e in previous if e in self._experiments], previous)

    def _filter_samples(self, _event=None):
        index = self.experiment_combo.current()
        previous = source_experiments(self)
        if index == len(self._experiments) + 1:
            chosen = self._ask_experiments(previous)
            if chosen is None:  # キャンセル：選択を元に戻す
                chosen = previous
        elif index > 0:
            chosen = [self._experiments[index - 1]]
        elif index == 0:
            chosen = []
        else:  # 複数選択の表示中（一覧にない文字列）
            chosen = previous
        self._apply_sources(chosen, previous)

    def _choose_multiple_sources(self):
        previous = source_experiments(self)
        chosen = self._ask_experiments(previous)
        if chosen is not None:
            self._apply_sources(chosen, previous)

    def _apply_sources(self, chosen, previous):
        """選んだ実験フォルダ（複数可）のサンプルを一覧に出し、合わない版指定・絞り込みを外す。"""
        chosen = [e for e in self._experiments if e in set(chosen)]
        self.experiments = chosen
        self.experiment.set(' + '.join(chosen))
        if len(chosen) > 1:
            self.experiment_combo.set(f'{len(chosen)}件：' + ' + '.join(chosen))
        else:
            self.experiment_combo.current(self._experiments.index(chosen[0]) + 1 if chosen else 0)
        names = [name for name in self._sample_names if not chosen or any(
            v.get('ex') in chosen for v in self._source_versions[name])]
        if chosen:
            self.feature_versions = {name: run_id for name, run_id in self.feature_versions.items()
                                     if any(v['run_id'] == run_id and v.get('ex') in chosen
                                            for v in self._source_versions.get(name, []))}
        if chosen != list(previous):
            self._set_file_filters([])
        self.version_summary.configure(text=f'版を指定: {len(self.feature_versions)} サンプル / '
                                       'その他は選択した出どころの最新完了版')
        auto = getattr(self, '_auto_revisions', False) and not self.feature_versions
        self.samples.set_items(names)
        if auto:
            self._select_revisions(automatic=True)
        if not self._sample_names:
            hint = 'このパイプラインで使える抽出結果がありません。特徴量抽出の履歴を確認してください。'
        elif not chosen:
            hint = f'{len(names)} サンプル（プロジェクト情報のない旧形式を含む）'
        elif len(chosen) == 1:
            hint = (f'{len(names)} サンプル。旧形式の結果を探すには'
                    f'「{ALL_SOURCES}」を選んでください。')
        else:
            counts = '・'.join(f'{e} {sum(any(v.get("ex") == e for v in self._source_versions[n]) for n in names)}'
                              for e in chosen)
            hint = (f'{len(names)} サンプル（{counts}）：選んだ実験フォルダをまとめて表示します。'
                    'グループ・組み合わせに別の実験のサンプルを混ぜて学習できます。')
            shared = [n for n in names
                      if len({v.get('ex') for v in self._source_versions[n] if v.get('ex') in chosen}) > 1]
            if shared:
                hint += ('\n同じ名前のサンプルが複数の実験にあります（新しい方の抽出結果を使用。'
                         '詳細設定の「使用する版」で変更可）: ' + '、'.join(shared))
        self.source_hint.configure(text=hint)

    def _ask_experiments(self, previous):
        """複数の実験フォルダを選ぶ小窓。OKなら選んだ一覧、キャンセルなら None。"""
        dialog = tk.Toplevel(self)
        dialog.title("実験フォルダを複数選ぶ")
        dialog.geometry("420x460")
        dialog.transient(self.winfo_toplevel())
        dialog.grab_set()
        ttk.Label(dialog, text="学習に使う実験フォルダをクリックして選んでください（2つ以上）。\n"
                  "選んだフォルダのサンプルをまとめて手順2に表示します。",
                  wraplength=390).pack(anchor="w", padx=10, pady=8)
        checks = CheckList(dialog, height=14)
        checks.pack(fill="both", expand=True, padx=10)
        checks.set_items(self._experiments)
        for index, name in enumerate(self._experiments):
            if name in previous:
                checks.listbox.selection_set(index)
        checks._changed()
        result = {}

        def ok():
            selected = checks.get_selected()
            if not selected:
                messagebox.showerror("入力エラー", "実験フォルダを1つ以上選んでください。", parent=dialog)
                return
            result['chosen'] = selected
            dialog.destroy()

        buttons = ttk.Frame(dialog)
        buttons.pack(fill="x", padx=10, pady=8)
        ttk.Button(buttons, text="OK", command=ok).pack(side="right")
        ttk.Button(buttons, text="キャンセル", command=dialog.destroy).pack(side="right", padx=6)
        self.wait_window(dialog)
        return result.get('chosen')

    def _choose_versions(self):
        feature_set = PIPELINES[self.pipeline.get()]["feature_set"]
        # Limit the dialog to the classes selected for this training task.
        names = self.samples.get_selected()
        if not names:
            names = list(dict.fromkeys(s.strip() for line in self.combos.get(0, "end")
                                      for s in line.split(',') if s.strip()))
        if getattr(self, 'classification_mode', None) is not None and self.classification_mode.get() == 'group':
            names = [s for members in self.sample_groups.values() for s in members]
        if not names:
            messagebox.showinfo("クラスを選択してください",
                                "確認するクラスを選ぶか、学習の組み合わせを追加してください。")
            return
        dialog = tk.Toplevel(self)
        dialog.title("学習に使用する抽出結果")
        dialog.geometry("920x620")
        dialog.transient(self.winfo_toplevel())
        dialog.grab_set()
        ttk.Label(dialog, text="サンプルごとに版を選択します。最新は実行開始時に確定します。"
                  "旧形式の抽出日時・条件は不明です。", wraplength=880).pack(anchor="w", padx=10, pady=8)
        toolbar = ttk.Frame(dialog)
        toolbar.pack(fill="x", padx=10)
        ttk.Label(toolbar, text="サンプル").pack(side="left")
        sample_var = tk.StringVar(value=names[0] if names else "")
        sample_combo = ttk.Combobox(toolbar, textvariable=sample_var, values=names, state="readonly", width=24)
        sample_combo.pack(side="left", padx=6)
        ttk.Label(toolbar, text="実験群で絞り込み").pack(side="left")
        locked_experiments = source_experiments(self)
        locked_experiment = ' + '.join(locked_experiments)
        experiment_var = tk.StringVar(value=locked_experiment)
        experiment_entry = ttk.Entry(toolbar, textvariable=experiment_var, width=24)
        experiment_entry.pack(side="left", padx=6)
        if locked_experiment:
            experiment_entry.configure(state="readonly")
        condition_bar = ttk.Frame(dialog)
        condition_bar.pack(fill="x", padx=10, pady=4)
        ttk.Label(condition_bar, text="条件IDで絞り込み（空欄はすべて）").pack(side="left")
        condition_var = tk.StringVar()
        condition_entry = ttk.Entry(condition_bar, textvariable=condition_var, width=24)
        condition_entry.pack(side="left", padx=6)
        version_var = tk.StringVar()
        version_combo = ttk.Combobox(dialog, textvariable=version_var, state="readonly")
        version_combo.pack(fill="x", padx=10, pady=8)
        details = tk.Text(dialog, wrap="word", height=18)
        details.pack(fill="both", expand=True, padx=10)
        draft = dict(self.feature_versions)
        choices = {}

        def show(_event=None):
            selected = choices.get(version_var.get())
            details.configure(state="normal")
            details.delete("1.0", "end")
            if selected is not None:
                conditions = selected.get('conditions') or {}
                lines = [f"サンプル: {selected['sample']}",
                         f"抽出日時: {selected.get('extracted_at') or '不明（旧形式）'}",
                         f"手法: {selected['feature_set']}",
                         f"実験群: {selected.get('ex') or '不明（旧形式）'}",
                         f"イベント数: {selected.get('event_count', '不明')}",
                         f"条件ID: {selected.get('condition_id', '不明')}",
                         f"条件メモ: {conditions.get('settings', {}).get('note', '')}"]
                waveform = conditions.get('waveform')
                if waveform:
                    lines.extend([f"サンプリング周波数: {waveform['sample_rate_hz']:,} Hz",
                                  f"抽出する長さ: {waveform['duration_min_samples_exclusive']} 点より長いイベント",
                                  f"波形の分割数: {waveform['segments']}",
                                  f"正規化: {waveform['normalization']}"])
                window = conditions.get('baseline_window')
                if window:
                    lines.append(f"前後の幅: {window['window_ms']} ms（{window['points']} 点）"
                                 "・隣のイベントと重ねない・不足分は取れた点の平均で埋める")
                for key in ('chronos_model', 'chronos_device'):
                    if key in conditions:
                        lines.append(f"{key}: {conditions[key]}")
                lines.extend([f"保存先: {selected['directory']}", "", "入力ファイル:"])
                for source in selected.get('inputs', []):
                    lines.append(f"  {source['path']} ({source['size']:,} bytes)")
                if selected['run_id'] == 'legacy':
                    lines.append("  旧形式では、元ファイルや抽出条件を確定できません。")
                if selected.get('warnings'):
                    lines.extend(['', '読めなかった入力（結果は読めたファイルのみ）:'])
                    lines.extend(f"  {w['reason']}: {w['path']}" for w in selected['warnings'])
                details.insert("end", '\n'.join(lines))
            details.configure(state="disabled")

        def refresh(_event=None):
            choices.clear()
            sample = sample_var.get()
            experiment = experiment_var.get().strip() or None
            condition = condition_var.get().strip() or None
            if len(locked_experiments) > 1:  # 複数の実験フォルダ：そのどれかの版だけを出す
                versions = [v for v in list_versions(feature_set, sample, experiment=None,
                                                     condition_id=condition)
                            if v.get('ex') in locked_experiments] if sample else []
                experiment = None
            else:
                versions = list_versions(feature_set, sample, experiment=experiment,
                                         condition_id=condition) if sample else []
            if versions:
                # With a filter, selecting latest pins the latest matching result rather than
                # silently reverting to an unfiltered result at training time.
                choices["最新の完了版" if experiment is None and condition is None else
                        "この条件の最新（版を固定）"] = versions[0]
            for version in versions:
                label = ("旧形式の保存結果（日時・条件不明）" if version['run_id'] == 'legacy' else
                         f"{version['extracted_at']} | {version.get('ex', '')} | "
                         f"条件 {version.get('condition_id', '')} | {version.get('event_count', '?')} 件 | {version['run_id']}")
                choices[label] = version
            version_combo.configure(values=list(choices))
            chosen = next((label for label, v in choices.items()
                           if label != '最新の完了版' and v['run_id'] == draft.get(sample)),
                          next(iter(choices), ""))
            version_var.set(chosen)
            show()

        def use():
            sample = sample_var.get()
            version = choices.get(version_var.get())
            if version is None:
                return
            if version_var.get() == "最新の完了版":
                draft.pop(sample, None)
            else:
                draft[sample] = version['run_id']
            status.configure(text=f"{sample}: {version_var.get()} を設定（保存で反映）")

        def save():
            use()
            self.feature_versions = draft
            self.version_summary.configure(text=f"版を指定: {len(draft)} サンプル / その他は最新")
            dialog.destroy()

        sample_combo.bind("<<ComboboxSelected>>", refresh)
        experiment_entry.bind("<KeyRelease>", refresh)
        condition_entry.bind("<KeyRelease>", refresh)
        version_combo.bind("<<ComboboxSelected>>", lambda event: (show(event), use()))
        status = ttk.Label(dialog, text="実験群・条件・入力ファイルを確認して選択してください。", wraplength=880)
        status.pack(anchor="w", padx=10, pady=6)
        buttons = ttk.Frame(dialog)
        buttons.pack(fill="x", padx=10, pady=8)
        ttk.Button(buttons, text="このサンプルに設定", command=use).pack(side="left")
        ttk.Button(buttons, text="保存して閉じる", command=save).pack(side="right")
        ttk.Button(buttons, text="キャンセル", command=dialog.destroy).pack(side="right", padx=6)
        refresh()

    def _pipeline_changed(self):
        self._update_feature_summary()
        self.refresh_samples()
        pipeline = PIPELINES[self.pipeline.get()]
        if pipeline["tsfresh"]:
            self.tsfresh_frame.pack(fill="x", pady=(0, 6))  # 左列の最後
        else:
            self.tsfresh_frame.pack_forget()
        self._update_dtw_frame()
        if pipeline.get("quant"):
            self.quant_frame.pack(fill="x", pady=(0, 6))
        else:
            self.quant_frame.pack_forget()
        if pipeline.get("mil"):
            self.mil_frame.pack(fill="x", pady=(0, 6))
        else:
            self.mil_frame.pack_forget()

    def _dtw_in_use(self):
        pipeline = PIPELINES[self.pipeline.get()]
        return bool(pipeline.get("dtw") or (pipeline["tsfresh"] and self.dtw_features.get()))

    def _update_dtw_frame(self):
        if self._dtw_in_use():
            self.dtw_frame.pack(fill="x", pady=(0, 6))
        else:
            self.dtw_frame.pack_forget()

    def _training_settings(self):
        """学習設定欄を common.training_core.configure() の引数に変換する。不正なら ValueError。"""
        balance = next(key for key, label in BALANCE_METHODS.items() if label == self.balance.get())
        try:
            n_trials = int(self.n_trials.get())
        except ValueError:
            raise ValueError(f"探索の候補数は整数で入力してください: {self.n_trials.get()}") from None
        if n_trials < 1:
            raise ValueError("探索の候補数は1以上にしてください。")
        parallel_var = getattr(self, 'parallel_rounds', None)
        try:
            parallel = int(parallel_var.get()) if parallel_var is not None else 1
        except ValueError:
            raise ValueError(f"同時に学習する回数は整数で入力してください: {parallel_var.get()}") from None
        if not 1 <= parallel <= 64:
            raise ValueError("同時に学習する回数は1〜64にしてください。")
        permutation_var = getattr(self, 'roc_permutations', None)
        try:
            permutations = int(permutation_var.get()) if permutation_var is not None else 0
        except ValueError:
            raise ValueError(f"並べ替え検定の回数は整数で入力してください: {permutation_var.get()}") from None
        if not 0 <= permutations <= 10000:
            raise ValueError("並べ替え検定の回数は0〜10000にしてください。")
        dtw = None
        if self._dtw_in_use():
            from common.dtw import validate_params
            try:
                dtw = {key: float(var.get()) if key == 'window' else int(float(var.get()))
                       for key, var in self.dtw_vars.items()}
            except ValueError:
                raise ValueError("DTW設定は数値で入力してください。") from None
            dtw['normalize'] = next(key for key, label in NORMALIZE_METHODS.items()
                                    if label == self.dtw_normalize.get())
            dtw = validate_params(dtw)
        quant = None
        if PIPELINES[self.pipeline.get()].get("quant"):
            from common.quant import validate_params as validate_quant
            try:
                quant = {key: float(var.get()) if key == 'max_features' else int(float(var.get()))
                         for key, var in self.quant_vars.items()}
            except ValueError:
                raise ValueError("QUANT設定は数値で入力してください。") from None
            quant['normalize'] = next(key for key, label in NORMALIZE_METHODS.items()
                                      if label == self.quant_normalize.get())
            quant = validate_quant(quant)
        mil = None
        if PIPELINES[self.pipeline.get()].get("mil"):
            from common.attention_mil import validate_params as validate_mil
            try:
                mil = {key: float(var.get()) if key in MIL_FLOAT_PARAMS else int(float(var.get()))
                       for key, var in self.mil_vars.items()}
            except ValueError:
                raise ValueError("Attention MIL設定は数値で入力してください。") from None
            mil = validate_mil(mil)
            if self.classification_mode.get() != "group" or self.split_mode.get() != "holdout_rounds":
                raise ValueError("Attention MIL は、グループ別分類で評価方法「各群1サンプルずつ抜く総当たり」を"
                                 "選んで使ってください。")
        return {"balance": balance, "tune": bool(self.tune.get()), "n_trials": n_trials,
                "dtw": dtw, "quant": quant, "mil": mil,
                "dtw_features": bool(PIPELINES[self.pipeline.get()]["tsfresh"] and self.dtw_features.get()),
                "classification_mode": self.classification_mode.get(),
                "sample_groups": {k: list(v) for k, v in self.sample_groups.items()},
                "split_mode": self.split_mode.get(),
                "parallel_rounds": parallel,
                "roc_permutations": permutations,
                "selected_features": self._selected_training_features()}

    def _feature_selection_key(self):
        pipeline = PIPELINES[self.pipeline.get()]
        return pipeline['feature_set'], self.fc_mode.get() if pipeline['tsfresh'] else ''

    def _selected_training_features(self):
        selected = self.manual_features.get(self._feature_selection_key())
        return list(selected) if selected is not None else None

    def _update_feature_summary(self):
        selected = self._selected_training_features()
        self.feature_selection_summary.configure(text=('全特徴量を候補に使用' if selected is None else
            f'使用候補: {len(selected)} 特徴量\n' + '、'.join(selected[:6]) + ('…' if len(selected) > 6 else '')))

    def _choose_training_features(self):
        from training_features import choose_training_features
        key = self._feature_selection_key()
        def save(selected):
            self.manual_features[key] = selected
            self._update_feature_summary()
        choose_training_features(self, key[0], key[1] or 'minimal', self._selected_training_features(), save)

    def _reset_training_features(self):
        self.manual_features.pop(self._feature_selection_key(), None)
        self._update_feature_summary()

    def _choose_groups(self):
        import json
        from tkinter import filedialog
        from common.training_core import normalize_groups
        if self.runner.busy:
            return
        dialog = tk.Toplevel(self)
        dialog.title("分類グループの設定")
        dialog.geometry("650x700")
        draft = [(name, list(members)) for name, members in self.sample_groups.items()]
        ttk.Label(dialog, text="グループ名（空欄なら Group A、Group B…）").pack(anchor="w", padx=10)
        name = tk.StringVar()
        ttk.Entry(dialog, textvariable=name).pack(fill="x", padx=10)
        ttk.Label(dialog, text="所属サンプルを選択").pack(anchor="w", padx=10)
        members = CheckList(dialog, height=12)
        members.pack(fill="both", expand=True, padx=10)
        members.set_items(list(self.samples.listbox.get(0, "end")))
        groups = tk.Listbox(dialog, height=7, exportselection=False)
        groups.pack(fill="x", padx=10, pady=6)

        def refresh():
            groups.delete(0, "end")
            for i, (label, items) in enumerate(draft):
                groups.insert("end", f"{label or ('Group ' + (chr(65+i) if i < 26 else str(i+1)))}: {', '.join(items)}")

        def put(edit=False):
            selected = members.get_selected()
            if not selected:
                messagebox.showerror("入力エラー", "所属サンプルを選択してください。", parent=dialog)
                return
            index = groups.curselection()
            if edit and not index:
                return
            entry = (name.get().strip(), selected)
            if edit:
                draft[index[0]] = entry
            else:
                draft.append(entry)
            refresh()
            name.set("")
            members.clear_selection()

        def select(_event):
            index = groups.curselection()
            if not index:
                return
            label, items = draft[index[0]]
            name.set(label)
            members.clear_selection()
            for i, sample in enumerate(members.listbox.get(0, 'end')):
                if sample in items:
                    members.listbox.selection_set(i)
            members._changed()

        def remove():
            for index in reversed(groups.curselection()):
                draft.pop(index)
            refresh()

        def checked():
            available = set(self.samples.listbox.get(0, 'end'))
            result = normalize_groups(draft)
            unknown = {s for items in result.values() for s in items} - available
            if unknown:
                raise ValueError(f'選択中の実験フォルダにないサンプル: {sorted(unknown)}')
            return result

        def save_file():
            try:
                result = checked()
                path = filedialog.asksaveasfilename(parent=dialog, defaultextension='.json', filetypes=[('JSON', '*.json')])
                if path:
                    from pathlib import Path
                    Path(path).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
            except (ValueError, OSError) as error:
                messagebox.showerror('設定エラー', str(error), parent=dialog)

        def load_file():
            path = filedialog.askopenfilename(parent=dialog, filetypes=[('JSON', '*.json')])
            if not path:
                return
            try:
                from pathlib import Path
                data = json.loads(Path(path).read_text(encoding='utf-8'))
                if not isinstance(data, dict) or any(not isinstance(v, list) or any(not isinstance(s, str) for s in v) for v in data.values()):
                    raise ValueError('グループ名と所属サンプル一覧のJSONを指定してください。')
                result = normalize_groups(data.items())
                draft[:] = list(result.items())
                refresh()
            except (ValueError, OSError) as error:
                messagebox.showerror('読込エラー', str(error), parent=dialog)

        def apply():
            try:
                self.sample_groups = checked()
            except ValueError as error:
                messagebox.showerror('設定エラー', str(error), parent=dialog)
                return
            self.group_summary.configure(text='\n'.join(f'{k}: {", ".join(v)}' for k, v in self.sample_groups.items()))
            self.classification_mode.set('group')
            dialog.destroy()

        groups.bind('<<ListboxSelect>>', select)
        row = ttk.Frame(dialog)
        row.pack(fill='x', padx=10, pady=4)
        for label, command in [('追加', lambda: put()), ('選択行を更新', lambda: put(True)), ('選択行を削除', remove),
                               ('JSON保存', save_file), ('JSON読込', load_file)]:
            ttk.Button(row, text=label, command=command).pack(side='left')
        ttk.Button(dialog, text='設定を適用', command=apply).pack(fill='x', padx=10, pady=8)
        refresh()

    def _add_combo(self):
        if getattr(self, 'classification_mode', None) is not None and self.classification_mode.get() == 'group':
            return
        selected = self.samples.get_selected()
        if len(selected) < 2:
            messagebox.showerror("入力エラー", "クラスを2つ以上選んでください。")
            return
        self.combos.insert("end", ", ".join(selected))
        self.samples.clear_selection()

    def _remove_combo(self):
        if getattr(self, 'classification_mode', None) is not None and self.classification_mode.get() == 'group':
            return
        for i in reversed(self.combos.curselection()):
            self.combos.delete(i)

    # --- 実行 ---
    def _busy_changed(self, busy):
        if not busy:
            self.cancel_button.configure(state="disabled", text="学習を中止")

    def _cancel(self):
        self._cancel_event.set()
        self.cancel_button.configure(state="disabled", text="中止待ち…")
        self.progress.log("\n中止を要求しました。現在の計算の区切りまでお待ちください。\n")

    def _confirm_overlap(self, feature_set, batches, versions, rules):
        from concurrent.futures import ThreadPoolExecutor
        from tkinter.scrolledtext import ScrolledText

        dialog = tk.Toplevel(self)
        dialog.title('学習データの重複確認')
        dialog.transient(self.winfo_toplevel())
        dialog.grab_set()
        status = ttk.Label(dialog, text='選択した版と絞り込み条件でイベントを照合しています…', padding=12)
        status.pack()
        controls = ttk.Frame(dialog)
        controls.pack(fill='x', padx=10, pady=10, side='bottom')
        cancel = ttk.Button(controls, text='選択に戻る', command=dialog.destroy)
        cancel.pack(side='right')
        cancel.focus_set()
        dialog.bind('<Escape>', lambda _: dialog.destroy())
        approved = False

        def accept():
            nonlocal approved
            approved = True
            dialog.destroy()

        pool = ThreadPoolExecutor(max_workers=1)
        job = pool.submit(training_overlaps, feature_set, batches, versions, rules)

        def check():
            if not job.done():
                dialog.after(100, check)
                return
            try:
                overlaps = job.result()
            except Exception as error:
                status.configure(text=f'重複を確認できませんでした。\n{error}', wraplength=560)
                return
            if not overlaps:
                accept()
                return
            status.configure(text='同じイベントを含むサンプルがあります。学習と評価に同じデータが入ると、'
                                  '評価結果が実際より高くなる場合があります。', wraplength=560)
            text = ScrolledText(dialog, width=76, height=min(14, len(overlaps) + 2), wrap='char')
            text.pack(fill='both', expand=True, padx=10)
            for a, b, count in overlaps:
                text.insert('end', f'{a} ／ {b}　共通 {count:,} イベント\n')
            text.configure(state='disabled')
            ttk.Button(controls, text='重複を承知して続行', command=accept).pack(side='left')

        dialog.after(10, check)
        self.wait_window(dialog)
        pool.shutdown(wait=False)
        return approved

    def _capture_job(self):
        combinations = [[s.strip() for s in line.split(",")] for line in self.combos.get(0, "end")]
        if getattr(self, 'classification_mode', None) is not None and self.classification_mode.get() == 'group':
            from common.training_core import normalize_groups
            try:
                groups = normalize_groups(self.sample_groups.items())
                samples = [s for items in groups.values() for s in items]
                if set(samples) - set(self.samples.listbox.get(0, 'end')):
                    raise ValueError('選択中の実験フォルダにない所属サンプルがあります。グループ設定を確認してください。')
                combinations = [samples]
            except ValueError as error:
                messagebox.showerror('グループ設定エラー', str(error))
                return
        if not combinations:
            # 組み合わせ未登録なら、今選んでいるサンプルを1件として実行する
            selected = self.samples.get_selected()
            if len(selected) < 2:
                messagebox.showerror("入力エラー",
                                     "クラスを2つ以上選ぶか、組み合わせを追加してください。")
                return
            combinations = [selected]

        pipeline = PIPELINES[self.pipeline.get()]
        try:
            training_settings = self._training_settings()
            if training_settings.get('split_mode') == 'sample':
                if training_settings.get('classification_mode') != 'group' or any(
                        len(items) < 3 for items in training_settings.get('sample_groups', {}).values()):
                    raise ValueError('元サンプル単位の評価にはグループ別分類で各群3サンプル以上を登録してください。')
            if training_settings.get('split_mode') == 'holdout_rounds':
                if training_settings.get('classification_mode') != 'group' or any(
                        len(items) < 2 for items in training_settings.get('sample_groups', {}).values()):
                    raise ValueError('総当たり評価にはグループ別分類で各群2サンプル以上を登録してください。')
        except ValueError as e:
            messagebox.showerror("入力エラー", str(e))
            return
        try:
            n_jobs = self._n_jobs() if hasattr(self, 'auto_jobs') else None  # None＝実行時にPCの設定を使う
        except ValueError as e:
            messagebox.showerror("入力エラー", str(e))
            return
        fc_mode = self.fc_mode.get()
        use_selection = self.use_selection.get()
        # Resolve on the UI thread once for the whole batch, before imports/calculation.
        experiments = source_experiments(self)
        try:
            selected_versions = {sample: resolve_source(pipeline['feature_set'], sample,
                                 self.feature_versions.get(sample), experiments)
                                 for sample in {s for group in combinations for s in group}}
        except (OSError, ValueError) as error:
            messagebox.showerror("抽出結果を確認してください", str(error))
            return
        feature_versions = {s: v['run_id'] for s, v in selected_versions.items()}
        file_filter_rules = list(self.file_filter_rules)
        if not self._confirm_overlap(pipeline['feature_set'], combinations, selected_versions, file_filter_rules):
            return
        return dict(combinations=combinations, pipeline=dict(pipeline), pipeline_name=self.pipeline.get(),
                    experiment=self.experiment.get(), training_settings=training_settings,
                    fc_mode=fc_mode, use_selection=use_selection, n_jobs=n_jobs,
                    feature_versions=feature_versions, file_filter_rules=file_filter_rules)

    def _enqueue(self):
        settings = self._capture_job()
        if settings is not None:
            self.training_queue.add(settings)
            self._render_queue()

    def _remove_queued(self):
        self.training_queue.remove({int(key) for key in self.queue_tree.selection()})
        self._render_queue()

    def _show_queued(self):
        selected = {int(key) for key in self.queue_tree.selection()}
        jobs = [job for job in self.training_queue.rows() if job['id'] in selected]
        if not jobs:
            messagebox.showinfo('学習セット', '条件を確認するセットを選択してください。')
            return
        dialog = tk.Toplevel(self)
        dialog.title('登録済み学習セットの条件')
        dialog.geometry('760x540')
        from tkinter.scrolledtext import ScrolledText
        text = ScrolledText(dialog, wrap='word')
        text.pack(fill='both', expand=True, padx=8, pady=8)
        text.insert('1.0', json.dumps(jobs, ensure_ascii=False, indent=2))
        text.configure(state='disabled')
        ttk.Button(dialog, text='閉じる', command=dialog.destroy).pack(pady=(0, 8))

    def _retry_queued(self):
        self.training_queue.retry({int(key) for key in self.queue_tree.selection()})
        self._render_queue()

    def _render_queue(self):
        jobs = self.training_queue.rows()
        live = {str(job['id']) for job in jobs}
        for key in self.queue_tree.get_children():
            if key not in live:
                self.queue_tree.delete(key)
        for job in jobs:
            key, settings = str(job['id']), job['settings']
            samples = ' / '.join(', '.join(group) for group in settings['combinations'])
            text = f"{settings['experiment'] or '-'} | {samples} | {settings['pipeline_name']} | {settings['fc_mode']} | {settings['training_settings']}"
            values = (job['id'], text, job['state'] + (' / ' + job['detail'] if job['detail'] else ''))
            if self.queue_tree.exists(key):
                self.queue_tree.item(key, values=values)
            else:
                self.queue_tree.insert('', 'end', iid=key, values=values)
        counts = {state: sum(job['state'] == state for job in jobs) for state in ('待機', '実行中', '完了')}
        self.queue_summary.configure(text=f"全{len(jobs)}セット / 待機{counts['待機']} / 実行中{counts['実行中']} / 完了{counts['完了']}")
        self._update_ready(jobs)

    def _refresh_queue(self):
        self._render_queue()
        self._queue_poll_id = self.after(200, self._refresh_queue)

    def _queue_destroyed(self, event):
        if event.widget is self:
            self.after_cancel(self._queue_poll_id)

    def _run(self):
        if self.runner.busy:
            return
        if not any(job['state'] == '待機' for job in self.training_queue.rows()):
            settings = self._capture_job()
            if settings is None:
                return
            self.training_queue.add(settings)
        self._cancel_event.clear()
        if self.runner.run(lambda progress: execute_training_queue(self.training_queue, progress, self._cancel_event),
                           self.progress, on_done=self._done):
            self.cancel_button.configure(state='normal', text='学習を中止')
        self._render_queue()

    def _done(self, payload):
        results, errors, cancelled = payload
        if cancelled:
            self.progress.finish(f"学習を中止しました（{len(results)} 件完了）", ok=False)
        self.results = results
        labels = [f"{i + 1}. {'-'.join(smns)}" for i, (smns, _d) in enumerate(results)]
        self.result_combo.configure(values=labels)
        if labels:
            self.result_combo.current(0)
            self._show_selected()
        if errors:
            summaries = []
            for samples, error in errors:
                label = '、'.join(samples[:3])
                if len(samples) > 3:
                    label += f' ほか{len(samples) - 3}件'
                detail = str(error).strip()
                summaries.append(f'{label}\n{type(error).__name__}' + (f' — {detail}' if detail else ''))
            messagebox.showwarning(
                "解析中にエラーが発生しました",
                f"表示できる解析結果は {len(results)} 件です。\n\n" + "\n\n".join(summaries))
        if self.on_runs_changed:
            self.on_runs_changed()

    def _show_selected(self):
        idx = self.result_combo.current()
        if 0 <= idx < len(self.results):
            self.view.show(self.results[idx][1])
