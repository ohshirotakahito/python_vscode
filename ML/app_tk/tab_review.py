"""抽出済みファイルの統計による精査。"""
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import pandas as pd
import numpy as np
from matplotlib.figure import Figure
from matplotlib.widgets import SpanSelector
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg, NavigationToolbar2Tk

from group_dialog import open_group_delete_dialog, open_group_dialog
from inspection_versions import InspectionVersions
from common.feature_store import list_versions, resolve_version
from lib.catalog import list_available_samples
from lib.file_review import (comparison, event_histogram, file_histograms, histogram_markers, file_statistics, filter_files,
                             load_events, numeric_features, selected_events)
from theme import INFO, MUTED, SELECTED, SURFACE, TEXT
from widgets import CheckList, DataTable, ProgressPanel

SAMPLE_PALETTE = [('青', '#1f77b4'), ('橙', '#e66b00'), ('緑', '#228b22'),
                  ('赤', '#d62728'), ('紫', '#8045ad'), ('茶', '#8c564b'),
                  ('桃', '#c52f89'), ('黒', '#222222')]


def stack_info_boxes(info_ax, boxes, renderer, sizes=(9, 8, 7, 6)):
    """Place statistics boxes below the legend of ``info_ax`` so nothing overlaps.

    Boxes are chained top-down under the legend; when the next one would run past the bottom
    of the panel a new column starts to the right of the widest box so far. If the columns do
    not fit the figure width the font is made smaller and the boxes are laid out again.
    """
    legend = info_ax.get_legend()
    # Top edge every column starts from: just below the legend, or the top of the panel.
    top_anchor, top_y, top_gap = (legend, 0, -10) if legend is not None else (info_ax.transAxes, 1, -6)
    panel_bottom = info_ax.get_window_extent(renderer).y0
    figure_right = info_ax.figure.bbox.x1
    placed = []
    for size in sizes:
        for artist in placed:
            artist.remove()
        placed, column = [], []
        style = dict(textcoords='offset points', va='top', ha='left', fontsize=size, color='#111111',
                     annotation_clip=False)
        for text, color in boxes:
            frame = dict(facecolor='white', edgecolor=color, linewidth=1.5, alpha=1, pad=4)
            if column:   # directly below the previous box (the gap covers both boxes' padding)
                box = info_ax.annotate(text, xy=(0, 0), xycoords=column[-1], xytext=(0, -12), bbox=frame, **style)
            else:
                box = info_ax.annotate(text, xy=(0, top_y), xycoords=top_anchor, xytext=(4, top_gap),
                                       bbox=frame, **style)
            if column and box.get_window_extent(renderer).y0 - 6 < panel_bottom:
                box.remove()   # start a new column right of the widest box so far
                widest = max(column, key=lambda t: t.get_window_extent(renderer).x1)
                box = info_ax.annotate(text, xy=(1, top_y), xycoords=(widest, top_anchor),
                                       xytext=(14, top_gap), bbox=frame, **style)
                column = []
            box.set_in_layout(False)
            column.append(box)
            placed.append(box)
        if not placed or max(b.get_window_extent(renderer).x1 for b in placed) + 6 <= figure_right:
            break
    return placed


# Initial histogram x-range (lower, upper); 「自動範囲に戻す」 still switches to auto.
DEFAULT_HIST_RANGE = (0.0, 100.0)


class ReviewTab(InspectionVersions, ttk.Frame):
    def __init__(self, master, runner, on_train=None, *, workspace_tabs=False):
        super().__init__(master, padding=10)
        self.runner = runner
        self.on_train = on_train
        self.loaded_selection = None
        self.events = pd.DataFrame()
        self.files = pd.DataFrame()
        self.filtered = pd.DataFrame()
        self.result = pd.DataFrame()
        self.rules = []
        self.table_window = None
        self.subset = pd.DataFrame()
        self.hist_range = DEFAULT_HIST_RANGE
        self.range_selectors = []
        self.file_highlight = None
        self.sample_color_overrides = {}
        content = self
        if workspace_tabs:
            self.workspace_tabs = ttk.Notebook(self)
            self.workspace_tabs.pack(fill='both', expand=True)
            self.inspection_page = ttk.Frame(self.workspace_tabs)
            self.learning_page = ttk.Frame(self.workspace_tabs)
            self.workspace_tabs.add(self.inspection_page, text='① データ精査・絞り込み')
            self.workspace_tabs.add(self.learning_page, text='② クラスタリング・評価')
            content = self.inspection_page
        pane = ttk.PanedWindow(content, orient='horizontal')
        pane.pack(fill='both', expand=True)
        left = ttk.Frame(pane, width=310)
        right = ttk.Frame(pane)
        pane.add(left, weight=1)
        pane.add(right, weight=4)
        ttk.Label(left, text='特徴量セット / サンプル').pack(anchor='w')
        self.feature_set = tk.StringVar(value='rmc')
        combo = ttk.Combobox(left, textvariable=self.feature_set, values=['rmb', 'rmc', 'rmd', 'rme'], state='readonly')
        combo.pack(fill='x')
        combo.bind('<<ComboboxSelected>>', lambda _: self.refresh_samples())
        ttk.Label(left, text='実験フォルダ（出どころ）').pack(anchor='w', pady=(4, 0))
        self.experiment = tk.StringVar()
        self.experiment_combo = ttk.Combobox(left, state='readonly')
        self.experiment_combo.pack(fill='x')
        self.experiment_combo.bind('<<ComboboxSelected>>', self._filter_samples)
        self.source_hint = ttk.Label(left, wraplength=400)
        self.source_hint.pack(fill='x', pady=(2, 0))
        self.samples = CheckList(left, height=7, on_change=self._samples_selected)
        self.samples.pack(fill='x', pady=4)
        self.sample_selection = ttk.Label(left, text='選択中：0 サンプル', wraplength=400,
                                          foreground=INFO)
        self.sample_selection.pack(fill='x', pady=(0, 4))
        ttk.Button(left, text='サンプルの選択をすべて解除',
                   command=self.samples.clear_selection).pack(fill='x', pady=(0, 4))
        self._build_version_picker(left)
        self.load_button = ttk.Button(left, text='統計を読み込む', command=self._load)
        self.load_button.pack(fill='x')
        filters = ttk.LabelFrame(left, text='ファイルの絞り込み（すべてAND）', padding=6)
        filters.pack(fill='x', pady=6)
        self.column = tk.StringVar()
        self.columns = ttk.Combobox(filters, textvariable=self.column, state='readonly')
        self.columns.pack(fill='x')
        self.columns.bind('<<ComboboxSelected>>', lambda _: self._column_changed())
        self.operator = tk.StringVar(value='含む')
        self.operators = ttk.Combobox(filters, textvariable=self.operator, state='readonly')
        self.operators.pack(fill='x', pady=3)
        ttk.Label(filters, text='条件値（>= 下限 / <= 上限 / = 一致）').pack(anchor='w')
        self.value = tk.StringVar()
        ttk.Entry(filters, textvariable=self.value).pack(fill='x')
        self.range_hint = ttk.Label(filters, text='指標を選んで条件値を入力してください')
        self.range_hint.pack(anchor='w')
        ttk.Button(filters, text='条件を追加', command=self._add_rule).pack(fill='x', pady=3)
        self.rule_list = tk.Listbox(filters, height=5)
        self.rule_list.pack(fill='x')
        ttk.Button(filters, text='選択した条件を削除', command=self._remove_rule).pack(fill='x')
        ttk.Button(filters, text='絞り込みを解除', command=self._reset).pack(fill='x', pady=3)
        self.train_button = ttk.Button(left, text='この条件で学習・評価へ', command=self._open_training)
        self.train_button.pack(fill='x', pady=(0, 6))
        self.progress = ProgressPanel(left, log_height=3)
        self.progress.pack(fill='both', expand=True)
        self.summary = ttk.Label(right, text='サンプルを選んで読み込んでください')
        self.summary.pack(anchor='w')
        ttk.Label(right, text='全ファイル = 読み込んだサンプルの全イベント。欠損値は特徴量ごとに除外。標準偏差は標本標準偏差。').pack(anchor='w')
        plot_bar = ttk.Frame(right)
        plot_bar.pack(fill='x', pady=6)
        ttk.Label(plot_bar, text='表示する指標').pack(side='left')
        self.metric = tk.StringVar()
        self.metrics = ttk.Combobox(plot_bar, textvariable=self.metric, state='readonly', width=30)
        self.metrics.pack(side='left', padx=6)
        self.metrics.bind('<<ComboboxSelected>>', lambda _: self._draw_plot())
        ttk.Button(plot_bar, text='この指標で絞り込む', command=self._use_metric).pack(side='left')
        ttk.Button(plot_bar, text='統計表を表示', command=self._show_tables).pack(side='right')
        # Kept in this always-visible bar: the left column is cut off on short screens.
        self.group_button = ttk.Button(plot_bar, text='選んだファイルで新しいグループを作成',
                                       command=lambda: open_group_dialog(self))
        self.group_button.pack(side='right', padx=6)
        self.group_delete_button = ttk.Button(plot_bar, text='グループを削除',
                                              command=lambda: open_group_delete_dialog(self))
        self.group_delete_button.pack(side='right')
        hist_bar = ttk.Frame(right)
        hist_bar.pack(fill='x', pady=4)
        self.plot_mode = tk.StringVar(value='全イベントのヒストグラム')
        mode = ttk.Combobox(hist_bar, textvariable=self.plot_mode,
                           values=['ファイル別指標', '全イベントのヒストグラム'], state='readonly', width=25)
        mode.pack(side='left')
        mode.bind('<<ComboboxSelected>>', lambda _: self._mode_changed())
        ttk.Label(hist_bar, text='イベント指標').pack(side='left', padx=5)
        self.hist_feature = tk.StringVar()
        self.hist_features = ttk.Combobox(hist_bar, textvariable=self.hist_feature, state='readonly', width=18)
        self.hist_features.pack(side='left')
        self.hist_features.bind('<<ComboboxSelected>>', lambda _: self._reset_hist_range())
        ttk.Label(hist_bar, text='ビン数').pack(side='left', padx=5)
        self.hist_bins = tk.StringVar(value='200')
        bins = ttk.Combobox(hist_bar, textvariable=self.hist_bins, values=['20', '50', '100', '200'], state='readonly', width=5)
        bins.pack(side='left')
        bins.bind('<<ComboboxSelected>>', lambda _: self._draw_plot())
        self.hist_percent = tk.BooleanVar(value=False)
        ttk.Checkbutton(hist_bar, text='各集団内の割合（%）', variable=self.hist_percent,
                        command=lambda: self._normalization_changed('percent')).pack(side='left', padx=6)
        self.hist_normalized = tk.BooleanVar(value=False)
        layout_bar = ttk.Frame(right)
        layout_bar.pack(fill='x', pady=2)
        ttk.Checkbutton(layout_bar, text='総カウントを10,000に正規化', variable=self.hist_normalized,
                        command=lambda: self._normalization_changed('normalized')).pack(side='left', padx=5)
        ttk.Label(layout_bar, text='ヒストグラム配置').pack(side='left')
        self.hist_layout = tk.StringVar(value='同じ図に重ねる')
        layout = ttk.Combobox(layout_bar, textvariable=self.hist_layout,
                              values=['サンプル別', '同じ図に重ねる', 'ファイル別に重ねる', 'ファイル別に並べる'],
                              state='readonly', width=20)
        layout.pack(side='left', padx=5)
        layout.bind('<<ComboboxSelected>>', lambda _: self._draw_plot())
        self.show_markers = tk.BooleanVar(value=True)
        ttk.Checkbutton(layout_bar, text='統計の縦線・数値を表示', variable=self.show_markers,
                        command=self._draw_plot).pack(side='left')
        marker_bar = ttk.Frame(right)
        marker_bar.pack(fill='x', pady=2)
        ttk.Label(marker_bar, text='表示する統計').pack(side='left', padx=5)
        self.marker_selection = {}
        for name, label in [('Mean', 'Mean（平均）'), ('Mode*', 'Mode（最頻ビン）'),
                            ('Q1', 'Q1（25%）'), ('Median', 'Median / Q2（50%）'), ('Q3', 'Q3（75%）')]:
            variable = self.marker_selection[name] = tk.BooleanVar(value=True)
            ttk.Checkbutton(marker_bar, text=label, variable=variable,
                            command=self._draw_plot).pack(side='left', padx=3)
        visibility_bar = ttk.Frame(right)
        visibility_bar.pack(fill='x', pady=2)
        ttk.Label(visibility_bar, text='ヒストグラムの表示対象').pack(side='left', padx=5)
        self.hist_population = tk.StringVar(value='All と Selected')
        population = ttk.Combobox(visibility_bar, textvariable=self.hist_population,
                                  values=['All と Selected', 'All のみ', 'Selected のみ'],
                                  state='readonly', width=20)
        population.pack(side='left', padx=5)
        population.bind('<<ComboboxSelected>>', lambda _: self._draw_plot())
        color_bar = ttk.Frame(right)
        color_bar.pack(fill='x', pady=3)
        ttk.Label(color_bar, text='色を変更するサンプル').pack(side='left')
        self.color_sample = tk.StringVar()
        self.color_samples = ttk.Combobox(color_bar, textvariable=self.color_sample,
                                          state='readonly', width=22)
        self.color_samples.pack(side='left', padx=5)
        self.color_samples.bind('<<ComboboxSelected>>', lambda _: self._update_color_buttons())
        self.color_buttons = {}
        for name, color in SAMPLE_PALETTE:
            button = tk.Button(color_bar, text=name, background=color, foreground='white',
                               activebackground=color, activeforeground='white', width=3,
                               command=lambda c=color: self._set_sample_color(c))
            button.pack(side='left', padx=2)
            self.color_buttons[color] = button
        ttk.Button(color_bar, text='標準色に戻す', command=self._reset_sample_color).pack(side='left', padx=5)
        range_bar = ttk.Frame(right)
        range_bar.pack(fill='x', pady=4)
        ttk.Label(range_bar, text='横軸範囲　下限').pack(side='left')
        self.range_min = tk.StringVar(value='0')
        self.range_max = tk.StringVar(value=f'{DEFAULT_HIST_RANGE[1]:g}')
        ttk.Entry(range_bar, textvariable=self.range_min, width=12).pack(side='left', padx=4)
        ttk.Label(range_bar, text='上限').pack(side='left')
        ttk.Entry(range_bar, textvariable=self.range_max, width=12).pack(side='left', padx=4)
        ttk.Button(range_bar, text='範囲を適用', command=self._apply_hist_range).pack(side='left')
        ttk.Button(range_bar, text='自動範囲に戻す', command=self._reset_hist_range).pack(side='left', padx=4)
        self.drag_range = tk.BooleanVar(value=False)
        ttk.Checkbutton(range_bar, text='ドラッグで範囲指定', variable=self.drag_range,
                        command=self._draw_plot).pack(side='left')
        ttk.Label(right, text='色：サンプル　散布図の塗りつぶし：選択／白抜き：対象外　ヒストグラムの実線：選択／破線：全体').pack(anchor='w')
        self.figure = Figure(figsize=(8, 5), dpi=100)
        self.axes = self.figure.add_subplot(111)
        self.canvas = FigureCanvasTkAgg(self.figure, master=right)
        self.canvas.get_tk_widget().pack(fill='both', expand=True)
        self.toolbar = NavigationToolbar2Tk(self.canvas, right)
        self.toolbar.update()
        self.canvas.mpl_connect('pick_event', self._pick_file)
        self.point_info = ttk.Label(right, text='', wraplength=850)
        self.point_info.pack(anchor='w')
        bar = ttk.Frame(right)
        bar.pack(fill='x')
        ttk.Button(bar, text='ファイル一覧をCSV保存', command=lambda: self._export(self.filtered)).pack(side='left')
        ttk.Button(bar, text='比較統計をCSV保存', command=lambda: self._export(self.result)).pack(side='left', padx=4)
        runner.add_busy_listener(lambda busy: self.load_button.configure(state='disabled' if busy else 'normal'))
        runner.add_busy_listener(lambda busy: self.train_button.configure(state='disabled' if busy else 'normal'))
        runner.add_busy_listener(lambda busy: self.group_button.configure(state='disabled' if busy else 'normal'))
        runner.add_busy_listener(lambda busy: self.group_delete_button.configure(state='disabled' if busy else 'normal'))
        self.refresh_samples()

    def refresh_samples(self):
        self._refresh_version_set()
        self._sample_names = list_available_samples(self.feature_set.get())
        self._source_versions = {name: list_versions(self.feature_set.get(), name)
                                 for name in self._sample_names}
        self._experiments = sorted({v['ex'] for versions in self._source_versions.values()
                                    for v in versions if v.get('ex')})
        self.experiment_combo.configure(values=['すべて（旧形式を含む）', *self._experiments,
                                                '実験フォルダをまたいで比較'])
        experiment = self.experiment.get()
        self.experiment_combo.current(len(self._experiments) + 1 if getattr(self, 'cross_experiment', False)
                                      else self._experiments.index(experiment) + 1
                                      if experiment in self._experiments else 0)
        self._filter_samples()

    def _filter_samples(self, _event=None):
        index = self.experiment_combo.current()
        cross = index == len(self._experiments) + 1
        self.cross_experiment = cross
        experiment = self._experiments[index - 1] if 0 < index <= len(self._experiments) else ''
        self.experiment.set(experiment)
        names = [name for name in self._sample_names if not experiment or any(
            v.get('ex') == experiment for v in self._source_versions[name])]
        self.sample_sources = {}
        if cross:
            for name in self._sample_names:
                for source in sorted({v['ex'] for v in self._source_versions[name] if v.get('ex')}):
                    label = f'{source} / {name}'
                    self.sample_sources[label] = (name, source)
            names = sorted(self.sample_sources)
        if experiment:
            self.feature_versions = {name: run_id for name, run_id in self.feature_versions.items()
                                     if any(v['run_id'] == run_id and v.get('ex') == experiment
                                            for v in self._source_versions.get(name, []))}
        self.feature_versions = {name: run for name, run in self.feature_versions.items() if name in names}
        self.version_summary.configure(text=f'版を指定: {len(self.feature_versions)} サンプル / '
                                       'その他は選択した出どころの最新完了版')
        self.samples.set_items(names)
        self.source_hint.configure(text=(
            f'{len(names)} サンプル：選択した実験の最新完了版を使用（版の個別指定も可）'
            if experiment else 'すべての出どころを表示。旧形式は出どころ不明です。'))

        if cross:
            self.source_hint.configure(text='実験フォルダ / サンプルを複数選択。各実験の最新完了版を比較します（版の個別指定も可）。')

    def _samples_selected(self, samples):
        self.sample_selection.configure(text=f'選択中：{len(samples)} サンプル\n' + '、'.join(samples))

    def _load(self):
        samples = self.samples.get_selected()
        if not samples:
            messagebox.showerror('入力エラー', 'サンプルを1つ以上選んでください。')
            return
        feature_set = self.feature_set.get()
        versions = dict(self.feature_versions)
        experiment = self.experiment.get()
        sources = dict(self.sample_sources)

        def task(progress):
            selected = {}
            for sample in samples:
                source_sample, source_experiment = sources.get(sample, (sample, experiment))
                selected[sample] = resolve_version(feature_set, source_sample, versions.get(sample),
                                                   experiment=source_experiment or None)
            events = load_events(feature_set, samples, progress, feature_versions=selected,
                                 sample_sources=sources)
            return events, file_statistics(events), (feature_set, list(samples), versions,
                    {sample: version['run_id'] for sample, version in selected.items()}, experiment)

        self.runner.run(task, self.progress, on_done=self._loaded)

    def _loaded(self, data):
        self.events, self.files, self.loaded_selection = data
        self.file_highlight = None
        samples = sorted(self.files['sample'].unique()) if not self.files.empty else []
        self.color_samples.configure(values=samples)
        if self.color_sample.get() not in samples:
            self.color_sample.set(samples[0] if samples else '')
        self._update_color_buttons()
        self.columns.configure(values=list(self.files.columns))
        self.column.set('events' if not self.files.empty else '')
        numeric = list(self.files.select_dtypes(include='number').columns)
        self.metrics.configure(values=numeric)
        self.metric.set('events' if 'events' in numeric else '')
        features = numeric_features(self.events)
        self.hist_features.configure(values=features)
        self.hist_feature.set('signal' if 'signal' in features else features[0] if features else '')
        self.value.set('')
        self._column_changed()
        self._reset()

    def _open_training(self):
        if self.runner.busy or self.on_train is None:
            return
        if self.loaded_selection is None or self.files.empty:
            messagebox.showerror('入力エラー', '先に統計を読み込んで精査してください。')
            return
        feature_set, samples, requested, resolved, experiment = self.loaded_selection
        if any(s in self.sample_sources for s in samples):
            messagebox.showinfo('実験フォルダをまたぐ比較', 'この選択はヒストグラム・統計比較用です。学習には実験フォルダを選び直してください。')
            return
        current_versions = {s: self.feature_versions.get(s) for s in samples}
        loaded_versions = {s: requested.get(s) for s in samples}
        if (self.feature_set.get() != feature_set or
                self.experiment.get() != experiment or
                set(self.samples.get_selected()) != set(samples) or
                current_versions != loaded_versions):
            messagebox.showerror('再読み込みが必要です', 'サンプル・特徴量セット・実験フォルダ・抽出版が変更されています。統計を読み込み直してください。')
            return
        if len(samples) < 2:
            messagebox.showerror('入力エラー', '学習・評価にはサンプルを2つ以上選んでください。')
            return
        missing = set(samples) - set(self.filtered['sample'])
        if missing:
            messagebox.showerror('入力エラー', '条件に一致するファイルがないサンプル：' + '、'.join(sorted(missing)))
            return
        self.on_train(feature_set, list(samples), dict(resolved), list(self.rules))

    def _mode_changed(self):
        if self.plot_mode.get() == '全イベントのヒストグラム':
            feature = self.metric.get().rsplit('.', 1)[0]
            if feature in numeric_features(self.events):
                self.hist_feature.set(feature)
        self._draw_plot()

    def _column_changed(self):
        if self.column.get() not in self.files:
            return
        values = self.files[self.column.get()]
        numeric = pd.api.types.is_numeric_dtype(values)
        options = ['>=', '<=', '='] if numeric else ['含む', '=']
        self.operators.configure(values=options)
        self.operator.set(options[0])
        self.range_hint.configure(text=(f'値の範囲：{values.min():g} ～ {values.max():g}'
                                       if numeric and values.notna().any() else '条件値を入力してください'))

    def _use_metric(self):
        if self.metric.get():
            self.column.set(self.metric.get())
            self._column_changed()

    def _add_rule(self):
        if self.column.get() not in self.files.columns:
            return
        rule = (self.column.get(), self.operator.get(), self.value.get())
        try:
            filter_files(self.files, [rule])
        except (ValueError, TypeError):
            messagebox.showerror('入力エラー', '条件値を入力してください。数値指標には有限の数値が必要です。')
            return
        self.rules.append(rule)
        self._apply()

    def _remove_rule(self):
        for index in reversed(self.rule_list.curselection()):
            del self.rules[index]
        self._apply()

    def _reset(self):
        self.rules.clear()
        self._apply()

    def _apply(self):
        self.rule_list.delete(0, 'end')
        for column, operator, value in self.rules:
            self.rule_list.insert('end', f'{column} {operator} {value}')
        if self.events.empty:
            self.filtered = self.files.copy()
            self.result = pd.DataFrame()
            self.subset = self.events.copy()
            count = 0
        else:
            self.filtered = filter_files(self.files, self.rules)
            subset = selected_events(self.events, self.filtered)
            self.subset = subset
            count = len(subset)
            self.result = comparison(self.events, subset)
        self._draw_plot()
        self._update_tables()
        self.summary.configure(text=f'ファイル: {len(self.filtered):,} / {len(self.files):,}　イベント: {count:,} / {len(self.events):,}')

    def _display_files(self):
        files = self.files.copy()
        if files.empty:
            return files
        files.insert(0, '対象', np.where(files.index.isin(self.filtered.index), '選択', '対象外'))
        files.insert(1, 'ファイル番号', files['sample_name'].str.extract(r'#(\d+)', expand=False).fillna('不明'))
        return files

    def _show_tables(self):
        if self.table_window is not None and self.table_window.winfo_exists():
            self.table_window.lift()
            return
        self.table_window = tk.Toplevel(self)
        self.table_window.title('抽出ファイル精査：統計表（青：選択 / 灰：対象外）')
        self.table_window.geometry('1200x650')
        bar = ttk.Frame(self.table_window)
        bar.pack(fill='x', padx=6, pady=(6, 0))
        views = ttk.Notebook(self.table_window)
        views.pack(fill='both', expand=True)
        self.file_table = DataTable(views)
        self.stat_table = DataTable(views)
        views.add(self.file_table, text='全ファイルの統計・選択状態')
        views.add(self.stat_table, text='全体との統計比較')

        def export_current():
            if views.index('current') == 0:
                self._export(self._display_files(), parent=self.table_window, name='file_statistics.csv')
            else:
                self._export(self.result, parent=self.table_window, name='statistics_comparison.csv')
        ttk.Button(bar, text='表示中の表をCSVで保存', command=export_current).pack(side='right')
        self.file_table.tree.tag_configure('included', background=SELECTED, foreground=TEXT)
        self.file_table.tree.tag_configure('excluded', background=SURFACE, foreground=MUTED)
        self._update_tables()

    def _update_tables(self):
        if self.table_window is None or not self.table_window.winfo_exists():
            return
        files = self._display_files()
        self.file_table.show(files.round(6))
        for item, included in zip(self.file_table.tree.get_children(), files.get('対象', [])):
            self.file_table.tree.item(item, tags=('included' if included == '選択' else 'excluded',))
        self.stat_table.show(self.result.round(6))

    def _draw_plot(self):
        for selector in self.range_selectors:
            selector.disconnect_events()
        self.range_selectors.clear()
        self.figure.clear()
        self.axes = self.figure.add_subplot(111)
        self.point_info.configure(text='')
        self.plot_files = self.files.copy()
        if self.plot_mode.get() == '全イベントのヒストグラム':
            self._draw_histogram()
            return
        metric = self.metric.get()
        if not self.files.empty and metric in self.files:
            numbers = pd.to_numeric(self.files['sample_name'].str.extract(r'#(\d+)', expand=False), errors='coerce')
            self.plot_files = self.files.assign(_number=numbers).sort_values(
                ['sample', '_number', 'ex_id', 'sample_name'], kind='stable').drop(columns='_number')
            positions = np.arange(len(self.plot_files))
            selected = self.plot_files.index.isin(self.filtered.index)
            values = self.plot_files[metric].to_numpy(dtype=float)
            for sample, color in self._sample_colors().items():
                sample_mask = self.plot_files['sample'].eq(sample).to_numpy()
                for mask, included in [(~selected, False), (selected, True)]:
                    valid = sample_mask & mask & np.isfinite(values)
                    if not valid.any():
                        continue
                    artist = self.axes.scatter(positions[valid], values[valid],
                        facecolors=color if included else 'none', edgecolors=color,
                        alpha=1 if included else .55,
                        label=f'{sample}: {"Selected" if included else "Excluded"}', picker=5)
                    artist.file_positions = positions[valid]
            labels = self.plot_files['sample_name'].str.extract(r'#(\d+)', expand=False).fillna(self.plot_files['sample_name'])
            if self.plot_files['sample'].nunique() > 1:
                labels = self.plot_files['sample'] + ':' + labels
            step = max(1, int(np.ceil(len(positions) / 35)))
            self.axes.set_xticks(positions[::step], labels.iloc[::step], rotation=60, ha='right')
            self.axes.set_ylabel(metric)
            self.axes.set_xlabel('File number (sample:number for multiple samples)')
            self.axes.grid(alpha=.25)
            self.axes.legend()
            missing = int((~np.isfinite(values)).sum())
            if missing:
                self.point_info.configure(text=f'この指標が欠損している {missing} ファイルは点を表示していません。')
        self.figure.tight_layout()
        self.canvas.draw_idle()

    def _sample_colors(self):
        samples = sorted(self.files['sample'].unique()) if not self.files.empty else []
        return {sample: self.sample_color_overrides.get(sample, SAMPLE_PALETTE[index % len(SAMPLE_PALETTE)][1])
                for index, sample in enumerate(samples)}

    def _update_color_buttons(self):
        current = self._sample_colors().get(self.color_sample.get())
        for color, button in self.color_buttons.items():
            button.configure(relief='sunken' if color == current else 'raised',
                             text=('✓' if color == current else '') + next(name for name, c in SAMPLE_PALETTE if c == color))

    def _set_sample_color(self, color):
        sample = self.color_sample.get()
        if sample not in self._sample_colors():
            return
        self.sample_color_overrides[sample] = color
        self._update_color_buttons()
        self._draw_plot()

    def _reset_sample_color(self):
        self.sample_color_overrides.pop(self.color_sample.get(), None)
        self._update_color_buttons()
        self._draw_plot()

    def _normalization_changed(self, source):
        if source == 'normalized' and self.hist_normalized.get():
            self.hist_percent.set(False)
        elif source == 'percent' and self.hist_percent.get():
            self.hist_normalized.set(False)
        self._draw_plot()

    def _draw_histogram(self):
        feature = self.hist_feature.get()
        if not self.events.empty and feature in self.events:
            value_range = self.hist_range
            if value_range is None:
                values = pd.to_numeric(self.events[feature], errors='coerce').to_numpy(dtype=float)
                finite = values[np.isfinite(values)]
                value_range = (0., max(float(finite.max()), 1.) if len(finite) else 1.)
            edges, _, _, total, chosen = event_histogram(
                self.events, self.subset, feature, bins=int(self.hist_bins.get()), value_range=value_range)
            self.figure.clear()
            if self.hist_layout.get().startswith('ファイル別'):
                self._draw_file_histograms(feature, edges)
                self.figure.tight_layout()
                self.canvas.draw_idle()
                return
            samples = list(self.events['sample'].unique())
            colors = self._sample_colors()
            overlay = self.hist_layout.get() == '同じ図に重ねる'
            show_all = self.hist_population.get() != 'Selected のみ'
            show_selected = self.hist_population.get() != 'All のみ'
            columns = min(2, len(samples))
            rows = int(np.ceil(len(samples) / columns))
            grid = self.figure.add_gridspec(1 if overlay else rows, 2 if overlay else columns * 2,
                                           width_ratios=[3, 2] if overlay else [3, 2] * columns)
            shared_ax = self.figure.add_subplot(grid[0, 0]) if overlay else None
            shared_info = self.figure.add_subplot(grid[0, 1]) if overlay else None
            if shared_info is not None:
                shared_info.axis('off')
            info_boxes = {}
            for index, sample in enumerate(samples):
                all_events = self.events.loc[self.events['sample'].eq(sample)]
                subset = self.subset.loc[self.subset['sample'].eq(sample)]
                _, all_counts, chosen_counts, n_all, n_chosen = event_histogram(
                    all_events, subset, feature, bins=edges, percent=self.hist_percent.get(),
                    normalize_to=10000 if self.hist_normalized.get() else None)
                color = colors[sample]
                ax = shared_ax if overlay else self.figure.add_subplot(grid[index // columns, (index % columns) * 2])
                info_ax = shared_info if overlay else self.figure.add_subplot(grid[index // columns, (index % columns) * 2 + 1])
                info_ax.axis('off')
                ax.set_title('Samples' if overlay else f'Sample {sample}')
                if show_all:
                    ax.stairs(all_counts, edges, color=color, linestyle='--', linewidth=2,
                              label=f'{sample}: All (n={n_all:,})')
                if show_selected:
                    ax.stairs(chosen_counts, edges, color=color, linewidth=2.5,
                              label=f'{sample}: Selected (n={n_chosen:,})')
                ax.set_xlim(edges[0], edges[-1])
                ax.set_xlabel(feature)
                ax.set_ylabel('Events (normalized to 10,000)' if self.hist_normalized.get()
                              else 'Events (%)' if self.hist_percent.get() else 'Event count')
                ax.grid(alpha=.25)
                info_ax.legend(*ax.get_legend_handles_labels(), fontsize=10, loc='upper left', framealpha=1)
                boxes = info_boxes.setdefault(info_ax, [])
                groups = []
                if self.show_markers.get():
                    if show_all:
                        groups.append(('All', all_events))
                    if show_selected:
                        groups.append(('Selected', subset))
                for group, frame in groups:
                    markers = histogram_markers(frame, feature, edges)
                    lines = []
                    styles = {'Mean': '-', 'Mode*': ':', 'Q1': '--', 'Median': '-.', 'Q3': '--'}
                    for name, value in markers.items():
                        if not self.marker_selection[name].get():
                            continue
                        visible = np.isfinite(value) and edges[0] <= value <= edges[-1]
                        if visible:
                            ax.axvline(value, color=color, linestyle=styles[name], linewidth=1.5,
                                       alpha=1)
                        lines.append(f'{name}={value:.5g}' + (' (outside)' if np.isfinite(value) and not visible else ''))
                    if lines:
                        boxes.append((f'{sample} {group}\n' + '\n'.join(lines), color))
                if self.drag_range.get() and (not overlay or index == 0):
                    selector = SpanSelector(ax, self._drag_hist_range, 'horizontal',
                                            useblit=True, props=dict(alpha=.25, facecolor='#2563eb'))
                    self.range_selectors.append(selector)
            self.figure.tight_layout()
            for info_ax, boxes in info_boxes.items():
                stack_info_boxes(info_ax, boxes, self.figure.canvas.get_renderer())
            self.point_info.configure(text=(
                f'全ファイル：{total:,} 件 / 選択ファイル：{chosen:,} 件（有限のイベント値のみ）。'
                'サンプル別に共通のビン境界で比較。範囲外の値は表示しません。'
                ' 平均・四分位は全有効イベントから算出。Mode*は表示範囲の最多ビン中心（同数なら左側）。'
                + (' 割合の分母は各サンプル・各集団の全有効イベント数です。' if self.hist_percent.get() else '')))
            if self.hist_normalized.get():
                self.point_info.configure(text='各サンプル・全体／選択それぞれの全有効イベント数を10,000に正規化。範囲外も分母に含むため、表示範囲内の合計は10,000未満になる場合があります。')
        self.figure.tight_layout()
        self.canvas.draw_idle()

    def _draw_file_histograms(self, feature, edges):
        """One histogram per measurement file (#n), overlaid per sample or as small multiples."""
        files = file_histograms(self.events, self.filtered, feature, edges, percent=self.hist_percent.get(),
                                normalize_to=10000 if self.hist_normalized.get() else None)
        population = self.hist_population.get()
        if population == 'Selected のみ':
            files = [f for f in files if f['selected']]
        distinguish = population == 'All と Selected'
        ylabel = ('Events (normalized to 10,000)' if self.hist_normalized.get()
                  else 'Events (%)' if self.hist_percent.get() else 'Event count')
        note = ('各ファイルを分母に正規化。' if self.hist_normalized.get() or self.hist_percent.get() else '')
        style_note = '実線：選択ファイル／破線：対象外。' if distinguish else ''
        if not files:
            self.point_info.configure(text='表示するファイルがありません。')
            return
        many = len({f['sample'] for f in files}) > 1
        axes = []
        styles = {'Mean': '-', 'Mode*': ':', 'Q1': '--', 'Median': '-.', 'Q3': '--'}
        chosen_markers = [name for name in styles if self.marker_selection[name].get()] if self.show_markers.get() else []

        overall_color = '#111111'

        def draw_markers(ax, values, color, width, alpha, artists=None):
            """Draw the chosen statistics of ``values``; return 'Mean=… Median=…' text for them."""
            if not chosen_markers or not len(values):
                return ''
            markers = histogram_markers(pd.DataFrame({feature: values}), feature, edges)
            for name in chosen_markers:
                value = markers[name]
                if np.isfinite(value) and edges[0] <= value <= edges[-1]:
                    line = ax.axvline(value, color=color, linestyle=styles[name], linewidth=width, alpha=alpha,
                                      zorder=1.5 if color == overall_color else 2.5)
                    if artists is not None:
                        artists.append(line)
            return '  '.join(f'{name}={markers[name]:.4g}' for name in chosen_markers)

        # Clickable file list (overlay): key -> drawn artists / list text, for _highlight_file.
        self._file_artists, self._file_texts, self._file_items = {}, {}, {}

        def pooled(group):
            return np.concatenate([item['values'] for item in group]) if group else np.array([])
        if self.hist_layout.get() == 'ファイル別に重ねる':
            from matplotlib import colormaps
            from matplotlib.cm import ScalarMappable
            from matplotlib.colors import Normalize
            samples = list(dict.fromkeys(f['sample'] for f in files))
            columns = min(2, len(samples))
            rows = int(np.ceil(len(samples) / columns))
            # Per-file lines wrap into extra text columns when one column would overflow the panel height.
            size = 7
            header_lines = 1 + len(chosen_markers)
            panel_height = self.figure.get_figheight() * 72 * .82 / rows
            per_column = max(1, int((panel_height - header_lines * (size + 1) * 1.25) / (size * 1.2 + 2)))
            text_columns = max(int(np.ceil(sum(f['sample'] == s for f in files) / per_column)) for s in samples)
            grid = self.figure.add_gridspec(rows, columns * 2, width_ratios=[3, 1.3 * text_columns] * columns)
            renderer = self.figure.canvas.get_renderer()
            cmap = colormaps['viridis']
            for index, sample in enumerate(samples):
                ax = self.figure.add_subplot(grid[index // columns, (index % columns) * 2])
                info = self.figure.add_subplot(grid[index // columns, (index % columns) * 2 + 1])
                info.axis('off')
                group = [f for f in files if f['sample'] == sample]
                norm = Normalize(0, max(len(group) - 1, 1))
                lines = []
                for position, item in enumerate(group):
                    dashed = distinguish and not item['selected']
                    color = cmap(norm(position))
                    key = (sample, item['label'], item['sample_name'], item['ex_id'])
                    artists = [ax.stairs(item['counts'], edges, color=color, linewidth=1,
                                         linestyle='--' if dashed else '-', alpha=.55 if dashed else .9)]
                    values = draw_markers(ax, item['values'], color, .8, .55 if dashed else .85, artists)
                    self._file_artists[key] = artists
                    self._file_items[key] = item
                    lines.append((f"{item['label']}  {values} (n={item['n']:,})" if values
                                  else f"{item['label']} (n={item['n']:,})", color, key))
                everything = pooled(group)
                overall = draw_markers(ax, everything, overall_color, 2.8, 1)
                # Bold overall block first, then each file's thin line chained just below the previous
                # one; after ``per_column`` lines a new column starts right of the widest line so far.
                # Each file line is clickable (_pick_file -> _highlight_file).
                header = info.text(0, 1, (f'Overall (n={len(everything):,})\n' + overall.replace('  ', '\n'))
                                   if chosen_markers else f'Files (n={len(everything):,})',
                                   transform=info.transAxes, va='top', fontsize=size + 1,
                                   fontweight='bold', color=overall_color)
                previous, column = header, []
                for number, (line, color, key) in enumerate(lines):
                    if number and number % per_column == 0:
                        widest = max(column, key=lambda t: t.get_window_extent(renderer).width)
                        previous = info.annotate(line, xy=(1, 1), xycoords=(widest, column[0]),
                                                 xytext=(8, 0), textcoords='offset points', va='top',
                                                 fontsize=size, color=color, picker=True)
                        column = [previous]
                    else:
                        previous = info.annotate(line, xy=(0, 0), xycoords=previous, xytext=(0, -2),
                                                 textcoords='offset points', va='top', fontsize=size,
                                                 fontweight='normal', color=color, picker=True)
                        column.append(previous)
                    previous.file_key = key
                    self._file_texts[key] = previous
                ax.set_title(f'Sample {sample}: {len(group)} files')
                ax.set_xlim(edges[0], edges[-1])
                ax.set_xlabel(feature)
                ax.set_ylabel(ylabel)
                ax.grid(alpha=.25)
                bar = self.figure.colorbar(ScalarMappable(norm=norm, cmap=cmap), ax=ax, pad=.01)
                step = max(1, int(np.ceil(len(group) / 12)))
                ticks = list(range(0, len(group), step))
                bar.set_ticks(ticks, labels=[group[t]['label'] for t in ticks])
                bar.set_label('File (order of #)')
                axes.append(ax)
            for key, artists in self._file_artists.items():
                for artist in artists:
                    artist.base_style = (artist.get_alpha(), artist.get_linewidth(), artist.get_zorder())
            for key, label in self._file_texts.items():
                label.base_color = label.get_color()
            if self.file_highlight not in self._file_artists:
                self.file_highlight = None
            self._highlight_file(self.file_highlight, redraw=False)
            text = ('ファイルごとのヒストグラムをサンプル内で重ねて表示（色＝ファイル番号順）。'
                    '右の一覧の番号をクリックするとそのファイルを強調（もう一度クリックで解除）。'
                    + (f'縦線：細線＝各ファイルの {"・".join(chosen_markers)}（色＝ファイル）、'
                       '黒の太線＝表示中の全ファイルをまとめた値（右の太字）。' if chosen_markers else ''))
        else:
            limit = 60
            shown = files[:limit]
            columns = int(np.ceil(np.sqrt(len(shown) * 1.6)))
            rows = int(np.ceil(len(shown) / columns))
            colors = self._sample_colors()
            first = None
            for index, item in enumerate(shown):
                ax = self.figure.add_subplot(rows, columns, index + 1, sharex=first, sharey=first)
                first = first or ax
                dashed = distinguish and not item['selected']
                color = colors.get(item['sample'], '#2563eb')
                ax.stairs(item['counts'], edges, color=color, linewidth=1.2,
                          linestyle='--' if dashed else '-', alpha=.55 if dashed else 1)
                draw_markers(ax, item['values'], color, .8, 1)
                draw_markers(ax, pooled([f for f in files if f['sample'] == item['sample']]), overall_color, 2, 1)
                title = f"{item['sample']}:{item['label']}" if many else item['label']
                ax.set_title(f"{title} (n={item['n']:,})", fontsize=7, pad=2)
                ax.tick_params(labelsize=6)
                ax.grid(alpha=.25)
                axes.append(ax)
            first.set_xlim(edges[0], edges[-1])
            overall = {sample: draw_markers(Figure().add_subplot(), pooled([f for f in files if f['sample'] == sample]),
                                            overall_color, 1, 1)
                       for sample in dict.fromkeys(f['sample'] for f in files)} if chosen_markers else {}
            text = (f'ファイルごとに1枚ずつ表示（{len(shown)} / {len(files)} ファイル、縦軸・横軸は共通）。'
                    + ('細線＝各ファイル、黒の太線＝サンプル全体。全体：'
                       + '／'.join(f'{sample} {values}' for sample, values in overall.items()) + '。'
                       if overall else '')
                    + (f'先頭 {limit} ファイルのみ表示しています。ファイルの絞り込みで減らしてください。'
                       if len(files) > limit else '')
                    + f' 横軸：{feature}　縦軸：{ylabel}。')
        if self.drag_range.get():
            for ax in axes:
                self.range_selectors.append(SpanSelector(ax, self._drag_hist_range, 'horizontal', useblit=True,
                                                         props=dict(alpha=.25, facecolor='#2563eb')))
        self.point_info.configure(text=text + style_note + note + '範囲外の値は表示しません。')

    def _apply_hist_range(self):
        try:
            low, high = float(self.range_min.get()), float(self.range_max.get())
            if not np.isfinite([low, high]).all() or low >= high:
                raise ValueError()
        except ValueError:
            messagebox.showerror('範囲エラー', '有限の数値で、下限 < 上限となる範囲を入力してください。')
            return
        self.hist_range = (low, high)
        self._draw_plot()

    def _reset_hist_range(self):
        self.hist_range = None
        self.range_min.set('0')
        self.range_max.set('')
        self._draw_plot()

    def _drag_hist_range(self, low, high):
        if low >= high or self.toolbar.mode:
            return
        self.range_min.set(f'{low:.10g}')
        self.range_max.set(f'{high:.10g}')
        self.hist_range = (low, high)
        # Rebuild selectors after Matplotlib finishes dispatching the mouse event.
        self.after_idle(self._draw_plot)

    def _highlight_file(self, key, redraw=True):
        """Emphasise one file of the overlaid per-file histograms; None restores every file."""
        self.file_highlight = key
        for other, artists in getattr(self, '_file_artists', {}).items():
            for artist in artists:
                alpha, width, zorder = artist.base_style
                if key is None:
                    artist.set(alpha=alpha, linewidth=width, zorder=zorder)
                elif other == key:
                    artist.set(alpha=1, linewidth=width * 2.8, zorder=6)
                else:
                    artist.set(alpha=.08, linewidth=width, zorder=zorder)
        for other, label in getattr(self, '_file_texts', {}).items():
            label.set(fontweight='bold' if other == key else 'normal',
                      color=label.base_color if key in (None, other) else '#c8c8c8',
                      bbox=dict(facecolor='#fff3b0', edgecolor='none', pad=1) if other == key else None)
        if key is not None:
            item = self._file_items[key]
            self.point_info.configure(text=(
                f"強調中：{key[0]} {item['label']} | ファイル名 {item['sample_name']} | ex_id {item['ex_id']} | "
                f"{item['n']:,} イベント | {'選択' if item['selected'] else '対象外'}（もう一度クリックで解除）"))
        if redraw:
            self.canvas.draw_idle()

    def _pick_file(self, event):
        key = getattr(event.artist, 'file_key', None)
        if key is not None:
            self._highlight_file(None if key == self.file_highlight else key)
            return
        if not hasattr(event.artist, 'file_positions') or not len(event.ind):
            return
        row = self.plot_files.iloc[event.artist.file_positions[event.ind[0]]]
        state = '選択' if row.name in self.filtered.index else '対象外'
        self.point_info.configure(text=f'{state} | {row["sample_name"]} | sample={row["sample"]} | ex_id={row["ex_id"]} | {self.metric.get()}={row[self.metric.get()]:g}')

    def _export(self, frame, parent=None, name=''):
        if frame.empty:
            messagebox.showinfo('CSV保存', '保存する行がありません。', parent=parent)
            return
        path = filedialog.asksaveasfilename(defaultextension='.csv', filetypes=[('CSV', '*.csv')],
                                            parent=parent, initialfile=name)
        if path:
            try:
                frame.to_csv(path, index=False, encoding='utf-8-sig')
            except OSError as exc:
                messagebox.showerror('保存エラー', str(exc))
