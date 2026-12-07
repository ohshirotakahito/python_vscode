"""実験ファイルDBの「ファイル操作」タブ: ファイルコピー・サンプル名一括変更・名前変更・フォルダ作成。

もとはファイル管理アプリ（filemanager/app.py）の画面。処理は jobs.py を別プロセスで実行し、
ログ・進捗・変更予定はこのタブに表示する。
"""
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText

from shared import ui_theme

# jobs は同じフォルダの既存スクリプト（data_transfer_common など）を名前で読めるよう import パスも整える
from .jobs import (  # noqa: F401
    BASE, COPY_SERVERS, COPY_SHARES, COPY_TARGETS, DEFAULT_RATE_MB, ERROR_PREFIX, PLAN_PREFIX, PROGRESS_PREFIX,
    RENAME_LOGS, SAMPLE_PREFIX, SEND_MODES, component, describe_error, list_server_shares, sample_plan_group, stocked_files, validate,
)


class FileOpsPanel(ttk.Frame):
    """コピー・サンプル名変更・名前変更・フォルダ作成のタブ。owner は実験ファイルDBの画面（その更新中は実行しない）。"""

    def __init__(self, master, owner=None):
        super().__init__(master)
        self.owner = owner
        self.events = queue.Queue()
        self.busy = False
        self.task_running = False     # ② / ③ run in their own thread, also while a copy runs (other server)
        self.preview_signature = None
        self.fields = {}
        self.buttons = []
        self.task_buttons = []
        # 上＝入力（子タブ）、下＝状態とログ。DB の画面ではヘッダーとメインタブの分だけ縦が狭いので、
        # 境目をドラッグして配分を変えられるようにする（初期はログが見える位置）
        paned = ttk.Panedwindow(self, orient='vertical')
        paned.pack(fill='both', expand=True, pady=(8, 0))
        self.paned = paned
        self.queue_jobs, self.queue_index, self.queue_done = [], 0, {}
        self.queue_bar = None
        self.copy_ready = None        # (入力の signature, 予定の要約): 今の入力で「コピー予定を確認」が済んでいる
        self.preview_counts = {}
        style = ttk.Style(self)
        for name, hue in (('FileOpsNext.TButton', ui_theme._ROW_HUES['info']),
                          ('FileOpsGo.TButton', ui_theme._ROW_HUES['success'])):
            fill = ui_theme.mix(ui_theme.PANEL, hue, 0.55)
            style.configure(name, background=fill, lightcolor=fill, darkcolor=fill, foreground='#ffffff',
                            bordercolor=hue, font=(ui_theme.UI_BOLD, 11), padding=(14, 6))
            style.map(name, background=[('disabled', ui_theme.PANEL), ('active', ui_theme.mix(ui_theme.PANEL, hue, 0.7))],
                      lightcolor=[('disabled', ui_theme.PANEL)], darkcolor=[('disabled', ui_theme.PANEL)],
                      foreground=[('disabled', ui_theme.DIM)])
        self.tabs = ttk.Notebook(paned)
        bottom = ttk.Frame(paned)
        paned.add(self.tabs, weight=3)
        paned.add(bottom, weight=1)

        def place_sash(_event=None):
            # 初回の表示時に、いちばん高い入力欄（ファイルコピー）と実行ボタンが切れない高さに境目を置き、残りをログへ。
            # サンプル名変更タブの予定表は縮むので基準にしない
            paned.unbind('<Map>')
            frames = [self.nametowidget(name) for name in self.tabs.tabs()]
            tab_bar = self.tabs.winfo_reqheight() - max(frame.winfo_reqheight() for frame in frames)
            self.after_idle(lambda: paned.sashpos(0, tab_bar + frames[0].winfo_reqheight() + 4))
        paned.bind('<Map>', place_sash)
        # 後から上に「④ Progress から受け取った入力」の帯が出たり、ウィンドウが縮んだり、案内の行が増えたりすると
        # 上の欄だけが縮んで実行ボタンが下のログに隠れる。高さが変わるたびに、ボタンが切れない位置まで境目を下げる
        paned.bind('<Configure>', lambda _e: self.after_idle(self.fit_sash))
        self.tabs.bind('<<NotebookTabChanged>>', lambda _e: self.after_idle(self.fit_sash), add='+')
        self.copy_tab()
        self.task_tab()
        self.sample_rename_tab()
        # ANAL・BNAL・Data（T ⇄ T/stocked）の整理は、シグナル解析の ANAL（サーバー）・BNAL（サーバー）の
        # 「現状」と「整理の履歴…」にある（記録は database/file_logs の anal_logs・bnal_logs・t_stock_logs）
        self.rename_tab()
        self.folder_tab()
        status = ttk.Frame(bottom, padding=(12, 6))
        status.pack(fill='x')
        self.status = tk.StringVar(value='待機中')
        ttk.Label(status, textvariable=self.status).pack(side='left')
        self.progress = ttk.Progressbar(status, mode='indeterminate', length=200)
        self.progress.pack(side='right')
        self.stop_button = ttk.Button(status, text='中断', command=self.cancel_job, state='disabled')
        self.stop_button.pack(side='right', padx=10)
        self.timing = tk.StringVar(value='経過時間・残り時間・終了予定時刻はコピー開始後に表示します。')
        ttk.Label(bottom, textvariable=self.timing).pack(anchor='w', padx=12)
        ttk.Label(bottom, text='実行ログ / 変更予定（名前変更の前に確認してください）').pack(anchor='w', padx=12)
        self.log = ScrolledText(bottom, height=6, wrap='none', state='disabled')
        ui_theme.style_text(self.log)
        self.log.pack(fill='both', expand=True, padx=12, pady=(5, 12))
        self.after(80, self.poll)

    def tab(self, key, title):
        frame = ttk.Frame(self.tabs, padding=(12, 8))
        frame.columnconfigure(1, weight=1)
        self.tabs.add(frame, text=title)
        self.fields[key] = {}
        return frame

    def field(self, frame, group, key, label, default='', browse=False, values=None):
        row = len(self.fields[group])
        var = tk.StringVar(value=default)
        self.fields[group][key] = var
        ttk.Label(frame, text=label).grid(row=row, column=0, sticky='w', padx=(0, 12), pady=2)
        widget = (ttk.Combobox(frame, textvariable=var, values=values, state='readonly')
                  if values else ttk.Entry(frame, textvariable=var))
        widget.grid(row=row, column=1, sticky='ew', pady=2)
        if browse:
            def select():
                path = filedialog.askdirectory(parent=self)
                if path:
                    var.set(path)
            ttk.Button(frame, text='一覧から選択 / 更新' if callable(browse) else '選択…',
                       command=browse if callable(browse) else select).grid(
                row=row, column=2, padx=5)
        return widget

    def actions(self, frame, group, pairs, note):
        row = len(self.fields[group]) + 1
        ttk.Label(frame, text=note, wraplength=1100).grid(row=row, column=0, columnspan=3, sticky='w', pady=6)
        bar = ttk.Frame(frame)
        bar.grid(row=row + 1, column=0, columnspan=3, sticky='w')
        made = []
        for label, command in pairs:
            button = ttk.Button(bar, text=label, command=command)
            button.pack(side='left', padx=(0, 8))
            self.buttons.append(button)
            made.append(button)
        return made

    def shared(self, frame, group):
        server = self.field(frame, group, 'server', 'サーバー名', 'Rackstation', values=COPY_SERVERS)
        self.field(frame, group, 'share', '共有フォルダ名', 'analysis',
                   browse=lambda: self.select_copy_folder('share', group))
        self.field(frame, group, 'experiment', 'プロジェクトフォルダ名',
                   browse=lambda: self.select_copy_folder('experiment', group))
        self.field(frame, group, 'samples', 'サンプル名（カンマ区切り）')
        fields = self.fields[group]
        server.bind('<<ComboboxSelected>>', lambda _event: fields['share'].set('analysis'))
        fields['share'].trace_add('write', lambda *_: fields['experiment'].set(''))

    def copy_tab(self):
        f = self.tab('copy', 'ファイルコピー')
        fields = self.fields['copy']
        # 横に 3 つのまとまり（コピー元・コピー先・データ区分）を並べて縦を詰める。下の状態・ログに高さを残すため
        top = ttk.Frame(f)
        top.grid(row=0, column=0, columnspan=3, sticky='ew')
        for col, weight in ((0, 5), (1, 3), (2, 2)):
            top.columnconfigure(col, weight=weight, uniform='copy')
        src = ttk.LabelFrame(top, text='コピー元', padding=(8, 4))
        dst = ttk.LabelFrame(top, text='コピー先（コピー元サーバー上の同期用共有）', padding=(8, 4))
        kind = ttk.LabelFrame(top, text='データ', padding=(8, 4))
        for col, box in enumerate((src, dst, kind)):
            box.grid(row=0, column=col, sticky='nsew', padx=(0 if col == 0 else 6, 0))
            box.columnconfigure(1, weight=1)

        def put(box, row, key, label, default='', values=None, browse=None):
            var = tk.StringVar(value=default)
            fields[key] = var
            ttk.Label(box, text=label).grid(row=row, column=0, sticky='w', padx=(0, 8), pady=2)
            widget = (ttk.Combobox(box, textvariable=var, values=values, state='readonly', width=14)
                      if values else ttk.Entry(box, textvariable=var, width=14))
            widget.grid(row=row, column=1, sticky='ew', pady=2)
            if browse:
                ttk.Button(box, text='一覧…', command=browse).grid(row=row, column=2, padx=(4, 0))
            return widget

        server = put(src, 0, 'server', 'サーバー', 'Rackstation', values=COPY_SERVERS)
        put(src, 1, 'share', '共有フォルダ', 'analysis', browse=lambda: self.select_copy_folder('share'))
        put(src, 2, 'experiment', 'プロジェクト', browse=lambda: self.select_copy_folder('experiment'))
        put(src, 3, 'samples', 'サンプル（カンマ区切り）', browse=lambda: self.select_copy_folder('samples'))
        server.bind('<<ComboboxSelected>>', self.copy_server_changed)
        fields['share'].trace_add('write', lambda *_: fields['experiment'].set(''))
        self.dest_server_box = put(dst, 0, 'dest_server', '同期先サーバー', 'QTserver', values=COPY_SERVERS[1:])
        mode = put(dst, 1, 'destination_mode', '共有名の指定', '自動入力', values=('自動入力', '直接入力'))
        self.destination_entry = put(dst, 2, 'destination', '同期用共有名', 'RT_server')
        put(dst, 3, 'send_mode', '送り方', 'ファイルのまま', values=tuple(SEND_MODES))
        self.dest_server_box.bind('<<ComboboxSelected>>', self.update_copy_destination)
        mode.bind('<<ComboboxSelected>>', self.update_copy_destination)
        self.update_copy_destination()
        frequency = put(kind, 0, 'frequency', '周波数', '10kHz', values=('10kHz', '100kHz'))
        sample_kind = put(kind, 1, 'sample_kind', '区分', 'Sample', values=('Sample', 'Blank'))
        suffix = put(kind, 2, 'suffix', '接尾辞（自動）', '_10k_Sample')
        suffix.configure(state='readonly')
        put(kind, 3, 'rate_limit', '速度上限 MB/s', str(DEFAULT_RATE_MB))

        def update_suffix(_event=None):
            fields['suffix'].set('_' + fields['frequency'].get().replace('Hz', '') + '_' + fields['sample_kind'].get())
        frequency.bind('<<ComboboxSelected>>', update_suffix)
        sample_kind.bind('<<ComboboxSelected>>', update_suffix)

        # コピー対象（左）と BNAL@ の選択（右）を 1 段に
        middle = ttk.Frame(f)
        middle.grid(row=1, column=0, columnspan=3, sticky='ew', pady=(6, 0))
        middle.columnconfigure(1, weight=1)
        targets = ttk.LabelFrame(middle, text='コピー対象（複数可）', padding=(8, 4))
        targets.grid(row=0, column=0, sticky='nsew')
        for index, (key, label, _, _) in enumerate(COPY_TARGETS):
            var = tk.BooleanVar(value=key == 'anal')
            fields['target_' + key] = var
            ttk.Checkbutton(targets, text=label, variable=var).grid(row=index // 2, column=index % 2, sticky='w',
                                                                   padx=(0, 12), pady=1)
        fields['bnal_mode'] = tk.StringVar(value='すべて')
        fields['bnal_selection'] = tk.StringVar(value='[]')
        panel = ttk.LabelFrame(middle, text='BNAL@ フォルダの対象確認・選択', padding=(8, 4))
        panel.grid(row=0, column=1, sticky='nsew', padx=(6, 0))
        panel.columnconfigure(3, weight=1)
        self.bnal_summary = tk.StringVar()
        mode = fields['bnal_mode']
        ttk.Radiobutton(panel, text='すべてのBNAL@', variable=mode, value='すべて').grid(row=0, column=0, sticky='w')
        ttk.Radiobutton(panel, text='一部を選択', variable=mode, value='一覧から選択').grid(row=0, column=1, padx=10)
        ttk.Button(panel, text='対象フォルダを確認・選択…', command=self.select_bnal).grid(row=0, column=2)
        summary = ttk.Label(panel, textvariable=self.bnal_summary, wraplength=900)
        summary.grid(row=1, column=0, columnspan=4, sticky='w', pady=(4, 0))
        panel.bind('<Configure>', lambda e: summary.configure(wraplength=max(300, e.width - 24)))

        def show_bnal(*_):
            if not fields['target_bnal'].get():
                text = 'BNALはコピー対象外です。左の「T / BNAL@＊」にチェックを入れてください。'
            elif mode.get() == 'すべて':
                text = 'コピー対象：各サンプルのT内にある、すべてのBNAL@フォルダ'
            else:
                pairs = json.loads(fields['bnal_selection'].get())
                if pairs:
                    # 長い一覧はボタンを画面の外へ押し出すので、件数と先頭だけを出す（全部は「対象フォルダを確認・選択…」）
                    samples = list(dict.fromkeys(s for s, _ in pairs))
                    head = '、'.join(f'{s}/{n}' for s, n in pairs[:3])
                    text = (f'コピー対象：{len(samples)}サンプル・BNAL@ {len(pairs)}フォルダ（{head}'
                            + (f' ほか{len(pairs) - 3}' if len(pairs) > 3 else '') + '）')
                else:
                    text = '対象未選択：「対象フォルダを確認・選択…」から選んでください。'
            self.bnal_summary.set(text)
        for name in ('target_bnal', 'bnal_mode', 'bnal_selection'):
            fields[name].trace_add('write', show_bnal)
        show_bnal()

        def reset_bnal(*_):
            fields['bnal_selection'].set('[]')
        for name in ('server', 'share', 'experiment', 'samples', 'frequency', 'sample_kind'):
            fields[name].trace_add('write', reset_bnal)

        # ボタンと注意を 1 段、その下に「次に押すボタン／準備できました」
        bar = ttk.Frame(f)
        bar.grid(row=2, column=0, columnspan=3, sticky='ew', pady=(8, 0))
        made = []
        for label, command in (('① コピー予定を確認', lambda: self.submit('copy', True)),
                               ('stockedを確認・取り出し', self.select_stocked),
                               ('② コピー実行', lambda: self.submit('copy'))):
            button = ttk.Button(bar, text=label, command=command)
            button.pack(side='left', padx=(0, 8))
            self.buttons.append(button)
            made.append(button)
        self.copy_preview_button, _, self.copy_run_button = made
        ttk.Label(bar, style='Muted.TLabel',
                  text='同期用共有に標準フォルダを作ってコピーします（既存ファイルはスキップ）。サンプル名が空欄なら全サンプル。'
                  ).pack(side='left', padx=(12, 0))
        self.copy_step = tk.StringVar()
        self.copy_step_label = tk.Label(f, textvariable=self.copy_step, anchor='w', justify='left',
                                        font=(ui_theme.UI_BOLD, 12), bg=ui_theme.PANEL, fg=ui_theme.TEXT,
                                        padx=10, pady=5, wraplength=1500)
        self.copy_step_label.grid(row=3, column=0, columnspan=3, sticky='ew', pady=(6, 0))
        for var in fields.values():
            var.trace_add('write', lambda *_: self.after_idle(self.update_copy_step))
        self.after_idle(self.update_copy_step)

    LOG_MIN_HEIGHT = 140   # 境目を下げても、状態の行とログはこの高さだけ残す

    def fit_sash(self):
        """Lower the divider so that the open tab's inputs and buttons are not cut off (never raises it, so a
        divider the user dragged down stays). The log keeps at least LOG_MIN_HEIGHT."""
        try:
            paned, current = self.paned, self.nametowidget(self.tabs.select())
        except (tk.TclError, KeyError):
            return
        if not paned.winfo_ismapped() or current.winfo_reqheight() <= 1:
            return
        tab_bar = self.tabs.winfo_height() - current.winfo_height()
        needed = max(tab_bar, 0) + current.winfo_reqheight() + 4
        room = paned.winfo_height() - self.LOG_MIN_HEIGHT
        want = min(needed, room)
        if want > paned.sashpos(0):
            paned.sashpos(0, want)

    # ---- ④ Progress から受け取った「メインサーバーへ集める」入力の順番待ち ----
    QUEUE_KEYS = ('server', 'share', 'experiment', 'samples', 'dest_server', 'destination', 'suffix',
                  'target_text', 'target_raw', 'target_anal', 'target_bnal', 'bnal_mode', 'bnal_selection', 'send_mode')

    def copy_signature(self):
        fields = self.fields['copy']
        return json.dumps({key: fields[key].get() for key in self.QUEUE_KEYS}, ensure_ascii=False, sort_keys=True)

    def load_queue(self, jobs):
        """jobs: collect_plan.copy_jobs の結果。1件目をファイルコピーの入力欄に入れる。処理中は受け取らない。"""
        if self.busy:
            messagebox.showinfo('File Ops', 'ファイル操作の処理中です。終わってから送ってください。', parent=self)
            return False
        self.queue_jobs, self.queue_index, self.queue_done = list(jobs), 0, {}
        if self.queue_bar is None:
            self.build_queue_bar()
        self.queue_bar.pack(fill='x', padx=12, pady=(8, 0), before=self.paned)
        self.after_idle(self.fit_sash)
        self.tabs.select(0)
        self.show_queue_job()
        return True

    def build_queue_bar(self):
        bar = ttk.LabelFrame(self, text='④ Progress から受け取った「メインサーバーへ集める」入力（ステップ1：同期用共有へコピー）',
                             padding=8)
        self.queue_bar = bar
        row = ttk.Frame(bar)
        row.pack(fill='x')
        self.queue_choice = tk.StringVar()
        self.queue_box = ttk.Combobox(row, textvariable=self.queue_choice, state='readonly', width=120)
        self.queue_box.pack(side='left', fill='x', expand=True)
        self.queue_box.bind('<<ComboboxSelected>>', lambda _: self.queue_pick(self.queue_box.current()))
        for text, command in (('◀ 前へ', lambda: self.queue_pick(self.queue_index - 1)),
                              ('次へ ▶', lambda: self.queue_pick(self.queue_index + 1)),
                              ('入力し直す', self.show_queue_job),
                              ('一覧を閉じる', self.clear_queue)):
            button = ttk.Button(row, text=text, command=command)
            button.pack(side='left', padx=(6, 0))
            self.buttons.append(button)
        self.queue_text = tk.StringVar()
        ttk.Label(bar, textvariable=self.queue_text, wraplength=1500).pack(anchor='w', pady=(4, 0))

    def queue_labels(self):
        from .collect_plan import describe_job
        return [f"{i + 1}/{len(self.queue_jobs)}［{self.queue_done.get(i, '未実行')}］ " + describe_job(job)
                for i, job in enumerate(self.queue_jobs)]

    def queue_pick(self, index):
        if self.busy or not self.queue_jobs:
            return
        self.queue_index = max(0, min(len(self.queue_jobs) - 1, index))
        self.show_queue_job()

    def show_queue_job(self):
        if self.busy or not self.queue_jobs:
            return
        job = self.queue_jobs[self.queue_index]
        fields = self.fields['copy']
        # 順番に注意: 共有を変えるとプロジェクトが、サーバー等を変えると BNAL の選択が空になる（trace）
        fields['server'].set(job['server'])
        fields['share'].set(job['share'])
        fields['experiment'].set(job['experiment'])
        fields['samples'].set(', '.join(job['samples']))
        fields['dest_server'].set(job['dest_server'])
        fields['destination_mode'].set('自動入力')
        self.update_copy_destination()
        fields['frequency'].set('10kHz')
        fields['sample_kind'].set('Sample')
        fields['suffix'].set('_10k_Sample')
        for key, *_ in COPY_TARGETS:
            fields['target_' + key].set(key == 'bnal')
        fields['bnal_mode'].set('一覧から選択')
        fields['bnal_selection'].set(json.dumps(job['pairs'], ensure_ascii=False))
        fields['send_mode'].set('ファイルのまま')   # 1 件が数 MB の B@@ はサーバーの中でコピーするほうが速い
        self.queue_signature = self.copy_signature()
        labels = self.queue_labels()
        self.queue_box.configure(values=labels)
        self.queue_box.current(self.queue_index)
        done = sum(state == 'コピー済み' for state in self.queue_done.values())
        self.queue_text.set(
            f"{self.queue_index + 1} 件目を下の入力欄に入れました（コピー済み {done}/{len(self.queue_jobs)}）。"
            '「コピー予定を確認」で件数を見てから「コピー実行」→ 終わったら「次へ ▶」。'
            f"　書き込み先: //{job['server']}/{fields['destination'].get()}/{job['experiment']}"
            f"（{job['dest_server']} へ同期）。メインに無い B@@ だけを送り、届いたサンプルから「同期・移動」タブが"
            '自動で analysis へ展開します（このアプリを開いている間）。')
        # 受け取った入力は、そのまま予定の確認まで進める（何も変更しない）。済んだら「② コピー実行」を押すだけ
        self.after(150, lambda: None if self.busy else self.submit('copy', True))

    def clear_queue(self):
        if self.busy:
            return
        self.queue_jobs, self.queue_index, self.queue_done = [], 0, {}
        if self.queue_bar is not None:
            self.queue_bar.pack_forget()

    def collect_input(self):
        """The copy input is a「メインサーバーへ集める」one (BNAL@ picked from the list): ② registers tasks."""
        fields = self.fields['copy']
        return bool(fields['target_bnal'].get() and fields['bnal_mode'].get() == '一覧から選択')

    def update_copy_step(self):
        """Colour the button to press next and say whether the current input is ready to copy."""
        if not hasattr(self, 'copy_run_button'):
            return
        self.after_idle(self.fit_sash)   # 案内の行数が変わると上の欄の高さも変わる
        ready = self.copy_ready is not None and self.copy_ready[0] == self.copy_signature()
        if self.busy and getattr(self, 'active_kind', '') == 'copy':
            text, color = ('予定を確認しています…（サーバーのファイル一覧を読んでいます。何も変更しません）'
                           if self.active_preview else
                           'コピーしています… ' + (getattr(self, 'copy_eta', '') or '残り時間を計算中…')), 'info'
            preview_style = run_style = 'TButton'
        elif getattr(self, 'last_copy_done', None) and self.last_copy_done[0] == self.copy_signature():
            text, color, preview_style, run_style = self.last_copy_done[1], 'success', 'TButton', 'TButton'
        elif ready:
            summary = self.copy_ready[1]
            if summary.get('copy'):
                text = (f"✔ 準備できました：コピー {summary['copy']}件 / {summary.get('size', '?')}"
                        f"　スキップ {summary.get('skip', 0)}件（同名あり）　→ 緑の「② コピー実行」を押してください")
                color, preview_style, run_style = 'success', 'TButton', 'FileOpsGo.TButton'
            elif summary.get('takeover') or (summary.get('skip') and self.collect_input()):
                # 前に送った分が同期用共有にある: ② でコピーはせず、同期・移動のタスクに登録して analysis まで運ぶ
                count = summary.get('takeover') or summary.get('skip')
                text = (f"送るファイルはありません。前に送った {count}件が同期用共有にあります"
                        '　→ 緑の「② コピー実行」でタスクに登録し、届いたものから自動で analysis へ入れます（コピーはしません）')
                color, preview_style, run_style = 'success', 'TButton', 'FileOpsGo.TButton'
            else:
                text = (f"コピーするファイルはありません（スキップ {summary.get('skip', 0)}件・すべてコピー先にあります）。"
                        'キューなら「次へ ▶」へ進んでください')
                color, preview_style, run_style = 'neutral', 'TButton', 'TButton'
        else:
            text = '次に押すボタン：青の「① コピー予定を確認」（何も変更しません）→ 準備ができたら緑の「② コピー実行」'
            color, preview_style, run_style = 'info', 'FileOpsNext.TButton', 'TButton'
        self.copy_step.set(text)
        self.copy_step_label.configure(bg=ui_theme.row(color))
        self.copy_preview_button.configure(style=preview_style)
        self.copy_run_button.configure(style=run_style)

    def select_stocked(self):
        if self.busy:
            return
        raw = {key: var.get() for key, var in self.fields['copy'].items()}
        raw.update(kind='copy', preview=True)
        try:
            data = validate(raw)
        except ValueError as exc:
            messagebox.showerror('入力を確認してください', str(exc), parent=self)
            return
        dialog = tk.Toplevel(self)
        dialog.title('stockedの確認・親フォルダへの移動')
        dialog.geometry('1050x500')
        dialog.transient(self.winfo_toplevel())
        dialog.grab_set()
        ttk.Label(dialog, text='選択したファイルを親フォルダへ移動します。同名は上書きしません。Ctrl / Shiftで複数選択できます。').pack(padx=12, pady=8)
        status = tk.StringVar(value='読み込み中…')
        ttk.Label(dialog, textvariable=status).pack(anchor='w', padx=12)
        frame = ttk.Frame(dialog)
        frame.pack(fill='both', expand=True, padx=12, pady=8)
        tree = ttk.Treeview(frame, columns=('source', 'destination', 'state'), show='headings', selectmode='extended')
        for key, title, width in [('source', 'stocked内のファイル', 440), ('destination', '移動先', 440), ('state', '状態', 130)]:
            tree.heading(key, text=title)
            tree.column(key, width=width)
        tree.grid(row=0, column=0, sticky='nsew')
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        vertical = ttk.Scrollbar(frame, command=tree.yview)
        vertical.grid(row=0, column=1, sticky='ns')
        horizontal = ttk.Scrollbar(frame, orient='horizontal', command=tree.xview)
        horizontal.grid(row=1, column=0, sticky='ew')
        tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        results = queue.Queue()
        pairs = []
        def load():
            refresh.state(['disabled'])
            move.state(['disabled'])
            status.set('読み込み中…')
            def worker():
                try:
                    import data_transfer_common as common
                    found = stocked_files(data, common)
                    results.put(([(s, t, os.path.lexists(t)) for s, t in found], None))
                except Exception as exc:
                    results.put(([], describe_error(exc)))
            threading.Thread(target=worker, daemon=True).start()
            self.after(80, poll)
        def poll():
            if not dialog.winfo_exists():
                return
            try:
                found, error = results.get_nowait()
            except queue.Empty:
                self.after(80, poll)
                return
            pairs[:] = found
            tree.delete(*tree.get_children())
            for i, (source, destination, conflict) in enumerate(found):
                tree.insert('', 'end', iid=str(i), values=(source, destination, '同名あり・残す' if conflict else '移動可能'))
            refresh.state(['!disabled'])
            if found:
                move.state(['!disabled'])
            status.set(error or f'{len(found)}件（移動後も、現在のコピー対象・拡張子の設定に一致するものだけコピーされます）')
        def choose():
            selected = [pairs[int(i)][0] for i in tree.selection()]
            if not selected:
                messagebox.showinfo('ファイル選択', '取り出すファイルを選択してください。', parent=dialog)
                return
            if not messagebox.askyesno('移動の確認', f'{len(selected)}件をstockedから親フォルダへ移動します。\n同名はstockedに残します。\n移動後にコピー予定を再確認します。', parent=dialog):
                return
            dialog.destroy()
            self.start({**raw, 'stocked_action': 'restore', 'stocked_selected': selected})
        bar = ttk.Frame(dialog, padding=12)
        bar.pack(fill='x')
        refresh = ttk.Button(bar, text='更新', command=load)
        refresh.pack(side='left')
        ttk.Button(bar, text='全件選択', command=lambda: tree.selection_set(tree.get_children())).pack(side='left', padx=8)
        move = ttk.Button(bar, text='選択を移動してコピー予定を再確認', command=choose)
        move.pack(side='left')
        ttk.Button(bar, text='閉じる', command=dialog.destroy).pack(side='right')
        load()

    def select_bnal(self):
        fields = self.fields['copy']
        raw = {key: var.get() for key, var in fields.items()}
        try:
            data = validate({**raw, 'kind': 'copy', 'target_bnal': True, 'bnal_mode': 'すべて'})
        except ValueError as exc:
            messagebox.showerror('入力を確認してください', str(exc), parent=self)
            return
        dialog = tk.Toplevel(self)
        dialog.title('BNALフォルダを選択')
        dialog.geometry('720x460')
        dialog.transient(self.winfo_toplevel())
        dialog.grab_set()
        status = tk.StringVar(value='読み込み中…')
        ttk.Label(dialog, text='サンプルごとに選択できます（Ctrl / Shiftで複数選択）。').pack(anchor='w', padx=12, pady=8)
        ttk.Label(dialog, textvariable=status, wraplength=680).pack(anchor='w', padx=12)
        frame = ttk.Frame(dialog)
        frame.pack(fill='both', expand=True, padx=12, pady=8)
        tree = ttk.Treeview(frame, columns=('sample', 'folder'), show='headings', selectmode='extended')
        tree.heading('sample', text='サンプル')
        tree.heading('folder', text='BNALフォルダ')
        tree.pack(side='left', fill='both', expand=True)
        scrollbar = ttk.Scrollbar(frame, command=tree.yview)
        scrollbar.pack(side='right', fill='y')
        tree.configure(yscrollcommand=scrollbar.set)
        results = queue.Queue()
        pairs = []

        def load():
            refresh.state(['disabled'])
            accept.state(['disabled'])
            status.set('読み込み中…')
            def worker():
                try:
                    import data_transfer_common as common
                    root = common.server_path(data['server'], data['share'], data['experiment'])
                    samples = data['samples']
                    if not samples:
                        with os.scandir(root) as entries:
                            samples = sorted(entry.name for entry in entries if entry.is_dir())
                    found, missing = [], []
                    for sample in samples:
                        path = common.server_path(data['server'], data['share'], data['experiment'],
                                                  sample, sample + data['suffix'], 'T')
                        try:
                            with os.scandir(path) as entries:
                                found.extend((sample, entry.name) for entry in entries
                                             if entry.is_dir() and entry.name.startswith('BNAL@'))
                        except FileNotFoundError:
                            missing.append(sample)
                    results.put((sorted(found), missing, None))
                except OSError as exc:
                    results.put(([], [], str(exc)))
            threading.Thread(target=worker, daemon=True).start()
            self.after(80, poll)

        def poll():
            if not dialog.winfo_exists():
                return
            try:
                found, missing, error = results.get_nowait()
            except queue.Empty:
                self.after(80, poll)
                return
            pairs[:] = found
            tree.delete(*tree.get_children())
            previous = {tuple(pair) for pair in json.loads(raw['bnal_selection'])}
            for i, pair in enumerate(pairs):
                tree.insert('', 'end', iid=str(i), values=pair)
                if raw['bnal_mode'] == 'すべて' or pair in previous:
                    tree.selection_add(str(i))
            refresh.state(['!disabled'])
            if not error:
                accept.state(['!disabled'])
            status.set(f'読み込めませんでした: {error}' if error else
                       f'{len(pairs)}件' + (f' / Tフォルダなし: {", ".join(missing)}' if missing else ''))

        def choose():
            selected = [pairs[int(item)] for item in tree.selection()]
            if not selected:
                messagebox.showinfo('対象の選択', 'BNALフォルダを1つ以上選択してください。', parent=dialog)
                return
            fields['bnal_selection'].set(json.dumps(selected, ensure_ascii=False))
            fields['bnal_mode'].set('一覧から選択')
            fields['target_bnal'].set(True)
            dialog.destroy()

        bar = ttk.Frame(dialog, padding=12)
        bar.pack(fill='x')
        refresh = ttk.Button(bar, text='更新', command=load)
        refresh.pack(side='left')
        ttk.Button(bar, text='全件選択', command=lambda: tree.selection_set(tree.get_children())).pack(side='left', padx=8)
        accept = ttk.Button(bar, text='選択を確定', command=choose)
        accept.pack(side='left')
        ttk.Button(bar, text='キャンセル', command=dialog.destroy).pack(side='right')
        load()

    def copy_server_changed(self, _event=None):
        self.fields['copy']['share'].set('analysis')
        self.update_copy_destination()

    def update_copy_destination(self, _event=None):
        fields = self.fields['copy']
        source = fields['server'].get()
        choices = tuple(server for server in COPY_SERVERS if server != source)
        self.dest_server_box.configure(values=choices)
        if fields['dest_server'].get() not in choices:
            fields['dest_server'].set(choices[0])
        automatic = fields['destination_mode'].get() == '自動入力'
        self.destination_entry.configure(state='readonly' if automatic else 'normal')
        if automatic:
            fields['destination'].set(COPY_SHARES[frozenset((source, fields['dest_server'].get()))])

    def select_copy_folder(self, key, group='copy'):
        if self.busy:
            return
        fields = self.fields[group]
        try:
            server = component(fields['server'].get(), 'サーバー名')
            share = (fields['share'].get().strip() if key == 'share' else
                     component(fields['share'].get().strip(), '共有フォルダ名'))
            experiment = (component(fields['experiment'].get().strip(), 'プロジェクトフォルダ名')
                          if key == 'samples' else None)
        except ValueError as exc:
            messagebox.showerror('入力を確認してください', str(exc), parent=self)
            return
        parent = f'//{server}' if key == 'share' else f'//{server}/{share}'
        if key == 'samples':
            parent += '/' + experiment
        target_label = {'share': '共有フォルダ', 'experiment': 'プロジェクトフォルダ', 'samples': 'サンプル'}[key]
        dialog = tk.Toplevel(self)
        dialog.title(f'{target_label}の一覧から選択')
        dialog.geometry('660x470')
        dialog.transient(self.winfo_toplevel())
        dialog.grab_set()
        panel = ttk.Frame(dialog, padding=12)
        panel.pack(fill='both', expand=True)
        ttk.Label(panel, text=parent, wraplength=620).pack(anchor='w')
        ttk.Label(panel, text='直下のフォルダ名から選択してください。更新ボタンで再読み込みできます。').pack(anchor='w', pady=8)
        bar = ttk.Frame(panel)
        bar.pack(fill='x')
        status = tk.StringVar(value='「一覧から選択」を押すとフォルダ名を読み込みます。')
        results = queue.Queue()

        def apply(selected):
            if key == 'share' and len(selected.replace('\\', '/').rstrip('/')[2:].split('/')) != 2:
                messagebox.showerror('選択先を確認してください', 'サーバー直下の共有フォルダを選択してください。', parent=dialog)
                return
            accepted = (self.apply_copy_samples(selected if isinstance(selected, list) else [selected], parent)
                        if key == 'samples' else self.apply_copy_folder(key, selected, server, share, group))
            if accepted:
                dialog.destroy()

        def browse():
            title = f'{target_label}を選択'
            selected = filedialog.askdirectory(parent=dialog, title=title,
                                                initialdir=parent, mustexist=True)
            if selected:
                apply(selected)

        def load():
            load_button.state(['disabled'])
            status.set('フォルダ一覧を読み込み中…')

            def worker():
                try:
                    if key == 'share':
                        names = list_server_shares(server)
                    else:
                        with os.scandir(parent) as entries:
                            names = sorted((entry.name for entry in entries if entry.is_dir()), key=str.casefold)
                    results.put((names, None))
                except OSError as exc:
                    results.put(([], str(exc)))

            threading.Thread(target=worker, daemon=True).start()
            self.after(80, poll)

        def poll():
            if not dialog.winfo_exists():
                return
            try:
                names, error = results.get_nowait()
            except queue.Empty:
                self.after(80, poll)
                return
            load_button.state(['!disabled'])
            listing.delete(0, 'end')
            for name in names:
                listing.insert('end', name)
            status.set(f'読み込めませんでした: {error}' if error else
                       f'{len(names)}件 — 選択すると{target_label}欄に反映します。')

        def choose(_event=None):
            selection = listing.curselection()
            if selection:
                paths = [parent + '/' + listing.get(i) for i in selection]
                apply(paths if key == 'samples' else paths[0])

        ttk.Button(bar, text='フォルダ参照…', command=browse).pack(side='left', padx=(0, 8))
        load_button = ttk.Button(bar, text='一覧から選択 / 更新', command=load)
        load_button.pack(side='left')
        ttk.Label(panel, textvariable=status, wraplength=620).pack(anchor='w', pady=8)
        if key == 'samples':
            ttk.Label(panel, text='Ctrl / Shiftで複数選択できます。選択結果でサンプル名欄を置き換えます。').pack(anchor='w')
        list_frame = ttk.Frame(panel)
        list_frame.pack(fill='both', expand=True)
        listing = tk.Listbox(list_frame, exportselection=False,
                             selectmode='extended' if key == 'samples' else 'browse')
        listing.pack(side='left', fill='both', expand=True)
        scrollbar = ttk.Scrollbar(list_frame, orient='vertical', command=listing.yview)
        scrollbar.pack(side='right', fill='y')
        listing.configure(yscrollcommand=scrollbar.set)
        listing.bind('<Double-Button-1>', choose)
        listing.bind('<Return>', choose)
        bottom = ttk.Frame(panel)
        bottom.pack(fill='x', pady=(10, 0))
        ttk.Button(bottom, text=f'選択した{target_label}を使用', command=choose).pack(side='left')
        ttk.Button(bottom, text='キャンセル', command=dialog.destroy).pack(side='right')
        load()

    def apply_copy_samples(self, selected, parent):
        """指定実験の直下にあるサンプルだけを入力欄へ反映する。"""
        names = []
        for path in selected:
            normalized = path.replace('\\', '/').rstrip('/')
            folder, _, name = normalized.rpartition('/')
            if folder.casefold() != parent.rstrip('/').casefold() or not name:
                messagebox.showerror('選択先を確認してください',
                                     f'{parent} の直下のサンプルフォルダを選択してください。', parent=self)
                return False
            names.append(name)
        if not names:
            return False
        self.fields['copy']['samples'].set(', '.join(dict.fromkeys(names)))
        return True

    def apply_copy_folder(self, key, selected, server, share, group='copy'):
        """共有フォルダと実験フォルダをUNCパスの階層に応じて反映する。"""
        normalized = selected.replace('\\', '/').rstrip('/')
        parts = normalized[2:].split('/') if normalized.startswith('//') else []
        valid = (len(parts) in (2, 3) and parts[0].casefold() == server.casefold())
        if key == 'experiment':
            valid = valid and len(parts) == 3 and parts[1].casefold() == share.casefold()
        if not valid:
            messagebox.showerror('選択先を確認してください',
                                 '指定サーバーの共有フォルダ、または共有フォルダ直下のプロジェクトフォルダを選択してください。'
                                 '\nプロジェクトフォルダの選択では、現在の共有フォルダ内から選んでください。',
                                 parent=self)
            return False
        fields = self.fields[group]
        if fields['share'].get() != parts[1]:
            fields['share'].set(parts[1])
        fields['experiment'].set(parts[2] if len(parts) == 3 else '')
        return True

    def sample_rename_tab(self):
        f = self.tab('sample_rename', 'サンプル名一括変更・復元')
        self.field(f, 'sample_rename', 'server', 'サーバー', 'Rackstation', values=COPY_SERVERS)
        self.field(f, 'sample_rename', 'share', '共有フォルダ', 'analysis',
                   browse=lambda: self.select_copy_folder('share', 'sample_rename'))
        self.field(f, 'sample_rename', 'experiment', 'プロジェクトフォルダ名',
                   browse=lambda: self.select_copy_folder('experiment', 'sample_rename'))
        self.field(f, 'sample_rename', 'folder', '対象サンプルフォルダ名（プロジェクト直下）',
                   browse=self.select_rename_sample)
        self.field(f, 'sample_rename', 'old', '現サンプル名（名前内の置換対象）')
        self.field(f, 'sample_rename', 'new', '新サンプル名')
        self.actions(f, 'sample_rename', [
            ('変更予定を表示', lambda: self.submit('sample_rename', True)),
            ('確認して変更を実行', lambda: self.submit('sample_rename')),
            ('履歴を選択・復元予定を表示', lambda: self.sample_undo(True)),
            ('確認して復元を実行', lambda: self.sample_undo(False))],
            '対象：サンプルフォルダ名、10k/100kのSample・Blankフォルダ名、直下txt、stocked直下のファイル名、\n'
            '100k Sample・Blank直下tdms、T直下tdms、T/stocked直下、T/ANAL配下（再帰）、BNAL・BNAL@の名前と直下のフォルダ名。\n'
            'PS・BSフォルダ内は対象外です。BNAL内のファイルや直下フォルダの内部は走査しません。ファイル内容は変更しません。\n'
            '例：対象フォルダ L-aTNA-T-re ／現サンプル名 L-aTNA-T ／新サンプル名 L-aTNA-T-re。\n'
            '英数字・ハイフンが続く別名は置換しません。変更予定の全件を確認してください。\n'
            '履歴はこのPCの database/file_logs/rename_logs/samples に永続保存します。後日も履歴を選んで復元できます。')
        self.sample_plan_rows = []
        self.sample_plan_filtered = []
        self.sample_plan_page = 0
        self.sample_plan_query = tk.StringVar()
        self.sample_plan_label = tk.StringVar(value='変更予定は未取得です。「変更予定を表示」を押してください。')
        container = ttk.LabelFrame(f, text='変更予定 / 復元予定', padding=6)
        container.grid(row=len(self.fields['sample_rename']) + 3, column=0, columnspan=3, sticky='nsew', pady=(8, 0))
        f.rowconfigure(len(self.fields['sample_rename']) + 3, weight=1)
        tools = ttk.Frame(container)
        tools.pack(fill='x')
        ttk.Label(tools, text='検索').pack(side='left')
        ttk.Entry(tools, textvariable=self.sample_plan_query).pack(side='left', fill='x', expand=True, padx=6)
        ttk.Button(tools, text='前の300件', command=lambda: self.sample_plan_turn(-1)).pack(side='left', padx=4)
        ttk.Button(tools, text='次の300件', command=lambda: self.sample_plan_turn(1)).pack(side='left')
        ttk.Label(container, textvariable=self.sample_plan_label).pack(anchor='w', pady=4)
        table_frame = ttk.Frame(container)
        table_frame.pack(fill='both', expand=True)
        self.sample_plan_tree = ttk.Treeview(table_frame, columns=('step', 'kind', 'source', 'target', 'group'),
                                           displaycolumns=('step', 'kind', 'group', 'source', 'target'), show='headings', height=7)
        for key, title, width in [('step', '順番', 60), ('kind', '種類', 85), ('group', 'グループ', 140), ('source', '変更前のパス', 700), ('target', '変更後のパス（その操作時点）', 700)]:
            self.sample_plan_tree.heading(key, text=title)
            self.sample_plan_tree.column(key, width=width, stretch=key in ('source', 'target'))
        for tag, color in [('folder', '#25464b'), ('file', '#1b2832'), ('txt', '#53462a'),
                           ('10k', '#24485c'), ('100k', '#3d365d'), ('anal', '#28503d'),
                           ('bnal', '#543750'), ('stocked', '#593d2d')]:
            self.sample_plan_tree.tag_configure(tag, background=color, foreground='white')
        ys = ttk.Scrollbar(table_frame, command=self.sample_plan_tree.yview)
        xs = ttk.Scrollbar(table_frame, orient='horizontal', command=self.sample_plan_tree.xview)
        self.sample_plan_tree.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
        self.sample_plan_tree.grid(row=0, column=0, sticky='nsew')
        ys.grid(row=0, column=1, sticky='ns')
        xs.grid(row=1, column=0, sticky='ew')
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)
        self.sample_plan_query.trace_add('write', lambda *_: self.filter_sample_plan())
        ttk.Label(container, text='行の色：TXT＝黄褐色／10kHz＝青／100kHz＝紫／ANAL＝緑／BNAL＝赤紫／stocked＝茶／フォルダ＝青緑').pack(anchor='w')

    def filter_sample_plan(self):
        query = self.sample_plan_query.get().strip().casefold()
        self.sample_plan_filtered = [r for r in self.sample_plan_rows if query in
                                     (r[2] + ' ' + r[3] + ' ' + sample_plan_group(r[2], r[1])[1]).casefold()]
        self.sample_plan_page = 0
        self.show_sample_plan()

    def sample_plan_turn(self, delta):
        last = max(0, (len(self.sample_plan_filtered) - 1) // 300)
        self.sample_plan_page = min(last, max(0, self.sample_plan_page + delta))
        self.show_sample_plan()

    def show_sample_plan(self):
        self.sample_plan_tree.delete(*self.sample_plan_tree.get_children())
        start = self.sample_plan_page * 300
        page = self.sample_plan_filtered[start:start + 300]
        for row in page:
            tag, label = sample_plan_group(row[2], row[1])
            self.sample_plan_tree.insert('', 'end', values=(*row[:4], label), tags=(tag,))
        self.sample_plan_label.set(f'予定 {len(self.sample_plan_rows):,}件 / 検索結果 {len(self.sample_plan_filtered):,}件'
                                   + (f' / {start+1:,}～{start+len(page):,}件を表示' if page else ' / 表示対象なし'))

    def select_rename_sample(self):
        if self.busy:
            return
        fields = self.fields['sample_rename']
        try:
            parts = [component(fields[k].get().strip(), k) for k in ('server', 'share', 'experiment')]
        except ValueError as exc:
            messagebox.showerror('入力を確認してください', str(exc), parent=self)
            return
        parent = '//' + '/'.join(parts)
        selected = filedialog.askdirectory(parent=self, initialdir=parent, mustexist=True)
        if selected:
            if os.path.normcase(os.path.normpath(os.path.dirname(selected))) != os.path.normcase(os.path.normpath(parent)):
                messagebox.showerror('選択先を確認してください', '指定したプロジェクトフォルダの直下から選択してください。', parent=self)
                return
            name = os.path.basename(selected)
            fields['folder'].set(name)
            fields['old'].set(name)

    def sample_undo(self, preview):
        if self.busy:
            return
        if preview:
            path = filedialog.askopenfilename(parent=self,
                initialdir=str(RENAME_LOGS / 'samples'), filetypes=[('サンプル名変更履歴', '*.json')])
            if not path:
                return
            self.sample_history = path
        path = getattr(self, 'sample_history', None)
        if not path:
            messagebox.showinfo('復元予定の確認', '履歴を選んで復元予定を表示してください。', parent=self)
            return
        data = dict(kind='sample_restore', history=path, preview=preview)
        signature = json.dumps({**data, 'preview': True}, ensure_ascii=False, sort_keys=True)
        if not preview:
            if signature != self.preview_signature:
                messagebox.showinfo('復元予定の確認', '履歴を選んで復元予定を再表示してください。', parent=self)
                return
            if not messagebox.askyesno('復元の確認', f'{path}\n表示された予定で復元しますか？', parent=self):
                return
        self.start(data, signature if preview else None)

    def rename_tab(self):
        f = self.tab('rename', '名前変更・復元')
        self.field(f, 'rename', 'root', '対象フォルダ', browse=True)
        self.field(f, 'rename', 'mode', '変更方法', '置換', values=('置換', '整形'))
        self.field(f, 'rename', 'old', '置換前の文字列')
        self.field(f, 'rename', 'new', '置換後の文字列（空欄で削除）')
        from_pattern = r'([A-Z@0-9]+)(\d{4}_\d{4}_\d{4})_([A-Za-z0-9#]+).*'
        self.field(f, 'rename', 'pattern', '整形用の正規表現', from_pattern)
        self.field(f, 'rename', 'extension', '整形後の拡張子', '.tdms')
        self.field(f, 'rename', 'limit', '件数制限（空欄で全件）', '2')
        include = tk.BooleanVar(value=True)
        ttk.Checkbutton(f, text='置換時はフォルダ名も変更する', variable=include).grid(
            row=len(self.fields['rename']), column=1, sticky='w', pady=4)
        self.fields['rename']['include_folders'] = include
        self.actions(f, 'rename', [('変更予定を表示', lambda: self.submit('rename', True)),
                                   ('名前変更を実行', lambda: self.submit('rename')),
                                   ('履歴CSVから復元…', self.undo)],
                     '置換：配下を再帰的に検索。整形：直下のファイルを「グループ1＋2_3＋拡張子」に変更。\n'
                     'プレビューは変更候補です。実行時に変更先が存在する場合はスキップします。')

    def folder_tab(self):
        f = self.tab('folders', 'フォルダ作成')
        self.shared(f, 'folders')
        self.actions(f, 'folders', [('フォルダ作成', lambda: self.submit('folders'))],
                     '各サンプルに10k/100kのSample・Blank、raw data、T、stocked等の既存構成を作成します。\n'
                     'プロジェクトフォルダは一覧から選択、または新しい名前を直接入力できます。\n'
                     '未作成のプロジェクトフォルダは新規作成し、既存フォルダはそのまま利用します。サンプル名は必須です。')

    def submit(self, kind, preview=False):
        if self.busy:
            return
        data = {k: v.get() for k, v in self.fields[kind].items()}
        # 置換文字列の空白には意味があるので保持する。
        data = {k: v.strip() if isinstance(v, str) and k not in ('old', 'new') else v
                for k, v in data.items()}
        data.update(kind=kind, preview=preview)
        try:
            validate(data)
        except (ValueError, re.error) as exc:
            messagebox.showerror('入力を確認してください', str(exc), parent=self)
            return
        signature = json.dumps({**data, 'preview': True}, ensure_ascii=False, sort_keys=True)
        if kind in ('rename', 'sample_rename') and not preview and signature != self.preview_signature:
            messagebox.showinfo('変更予定の確認', '現在の設定で「変更予定を表示」を先に実行してください。', parent=self)
            return
        if not preview:
            detail = (data['root'] if kind == 'rename' else
                      f'//{data["server"]}/{data["share"]}/{data["experiment"]}/{data["folder"]}\n'
                      f'{data["old"]} → {data["new"]}' if kind == 'sample_rename' else
                      f'//{data["server"]}/{data["share"]}/{data["experiment"]}\n'
                      f'サンプル: {data["samples"] or "すべて"}')
            if kind == 'copy':
                detail += (f'\n同期用コピー先: //{data["server"]}/{data["destination"]}/{data["experiment"]}'
                           f'\n同期先サーバー: {data["dest_server"]}')
                if data.get('target_bnal'):
                    detail += '\n\n' + self.bnal_summary.get()
                if self.copy_ready is not None and self.copy_ready[0] == self.copy_signature():
                    summary = self.copy_ready[1]
                    detail += (f"\n\n確認済みの予定: コピー {summary.get('copy', '?')}件 / {summary.get('size', '?')}"
                               f"　スキップ {summary.get('skip', 0)}件")
                else:
                    detail += '\n\n※この入力ではまだ「① コピー予定を確認」をしていません。'
            if not messagebox.askyesno('実行の確認', f'{detail}\n\nこの設定で実行しますか？', parent=self):
                return
        self.start(data, signature if kind in ('rename', 'sample_rename') and preview else None)

    def undo(self):
        if self.busy:
            return
        path = filedialog.askopenfilename(parent=self, initialdir=str(RENAME_LOGS),
                                          filetypes=[('名前変更履歴', '*.csv')])
        if path and messagebox.askyesno('復元の確認', f'{path}\n\nこの履歴の名前変更を元に戻しますか？', parent=self):
            self.start({'kind': 'undo', 'log': path})

    def start(self, data, signature=None):
        owner = self.owner
        if owner is not None and (getattr(owner, 'busy', False) or getattr(owner, 'rack_busy', False)):
            messagebox.showinfo('処理中', '② Source · SQserver・③ Analysis Servers の更新が終わってから実行してください。', parent=self)
            return
        self.busy = True
        self.active_queue = (self.queue_index if data['kind'] == 'copy' and self.queue_jobs
                             and self.copy_signature() == getattr(self, 'queue_signature', None) else None)
        self.active_copy_run = data['kind'] == 'copy' and not data.get('preview') and not data.get('stocked_action')
        self.preview_counts = {}
        self.copy_eta = ''
        if data['kind'] == 'copy':
            self.copy_ready = None
        self.active_kind = data['kind']
        self.active_data = data
        self.complete_samples, self.sent_tasks = [], 0
        self.active_sample_preview = bool(data.get('preview'))
        self.cancel_event = threading.Event()
        self.cancel_directory = tempfile.TemporaryDirectory(prefix='fileops-cancel-')
        self.cancel_file = Path(self.cancel_directory.name) / 'stop'
        self.active_process = None
        self.active_preview = bool(data.get('preview')) and data.get('stocked_action') != 'restore'
        cancellable = (self.active_preview or data['kind'] in ('sample_rename', 'sample_restore')
                       or data['kind'] == 'copy' and 'target_text' in data)
        self.stop_button.configure(state='normal' if cancellable else 'disabled')
        self.preview_signature = None
        if data['kind'] in ('sample_rename', 'sample_restore'):
            if data.get('preview'):
                self.sample_plan_rows = self.sample_plan_filtered = []
                self.sample_plan_tree.delete(*self.sample_plan_tree.get_children())
            self.sample_plan_label.set('変更予定を取得中…' if data.get('preview') else '変更を実行中… 表は実行前の予定です。')
        for button in self.buttons:
            button.state(['disabled'])
        self.status.set('予定を確認中…' if data.get('preview') else '処理中…')
        self.progress.configure(mode='indeterminate', value=0)
        self.progress.start(12)
        self.started_at = time.monotonic()
        self.timing.set('対象の名前と更新情報を確認中… 確認先・件数はログに表示します。'
                        if data['kind'] in ('sample_rename', 'sample_restore') else
                        '対象を確認中… 終了予定は転送開始後に計算します。')
        self.append('\n--- コピー予定の確認 ---\n' if data['kind'] == 'copy' and data.get('preview')
                    else '\n--- 新しい処理 ---\n')

        def worker():
            code = 1
            error_detail = None
            last_lines = []
            try:
                env = dict(os.environ, PYTHONIOENCODING='utf-8',
                           FILEOPS_CANCEL_FILE=str(self.cancel_file))
                with subprocess.Popen([sys.executable, '-u', str(BASE / 'jobs.py'), '--worker'],
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, text=True, encoding='utf-8',
                                      env=env, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)) as process:
                    self.active_process = process
                    process.stdin.write(json.dumps(data, ensure_ascii=False))
                    process.stdin.close()
                    if self.cancel_event.is_set() and self.active_preview:
                        process.terminate()
                    for line in process.stdout:
                        if line.startswith(PROGRESS_PREFIX):
                            self.events.put(('progress', json.loads(line[len(PROGRESS_PREFIX):])))
                        elif line.startswith(SAMPLE_PREFIX):
                            self.events.put(('sample_done', json.loads(line[len(SAMPLE_PREFIX):])))
                        elif line.startswith(PLAN_PREFIX):
                            planned = json.loads(Path(json.loads(line[len(PLAN_PREFIX):])).read_text(encoding='utf-8'))
                            rows = [(n, 'フォルダ' if planned['snapshot'].get(source, [0, 0, 0])[2] is None else 'ファイル', source, target)
                                    for n, (source, target) in enumerate(planned['operations'], 1)]
                            self.events.put(('sample_plan', rows))
                        elif line.startswith(ERROR_PREFIX):
                            error_detail = json.loads(line[len(ERROR_PREFIX):])
                            self.events.put(('log', '\n' + error_detail + '\n'))
                        else:
                            self.events.put(('log', line))
                            last_lines = (last_lines + [line])[-12:]
                    code = process.wait()
            except Exception as exc:
                error_detail = describe_error(exc)
                self.events.put(('log', traceback.format_exc()))
            finally:
                self.active_process = None
            if self.cancel_event.is_set() and self.active_preview:
                code, error_detail = 2, None
            if code not in (0, 2) and not error_detail:
                error_detail = f'処理用プロセスが終了しました（終了コード: {code}）。\n' + ''.join(last_lines)
            self.events.put(('done', (code, signature, error_detail)))

        threading.Thread(target=worker, daemon=False).start()

    def cancel_job(self):
        if not self.busy or self.cancel_event.is_set():
            return
        self.cancel_file.touch()
        self.cancel_event.set()
        self.stop_button.configure(state='disabled')
        self.status.set('停止要求済み — 現在の処理が戻り次第停止します…')
        self.append('\n停止を要求しました。処理済みの変更は残り、履歴から復元できます。\n')
        process = self.active_process
        # A preview never changes server data and can be stopped even during a NAS wait.
        if self.active_preview and process is not None:
            try:
                process.terminate()
            except OSError:
                pass

    def append(self, text):
        self.log.configure(state='normal')
        self.log.insert('end', text)
        self.log.see('end')
        self.log.configure(state='disabled')

    def poll(self):
        for _ in range(150):
            try:
                event, value = self.events.get_nowait()
            except queue.Empty:
                break
            if event == 'log':
                self.append(value)
                if getattr(self, 'active_kind', '') == 'copy':
                    found = re.match(r'\s*コピー予定: (\d+)件 / (.+)', value)
                    if found:
                        self.preview_counts.update(copy=int(found[1]), size=found[2].strip())
                    found = re.match(r'\s*スキップ予定: (\d+)件', value)
                    if found:
                        self.preview_counts['skip'] = int(found[1])
                    found = re.match(r'\s*すでに同期用共有にある.*: (\d+)件', value)
                    if found:
                        self.preview_counts['takeover'] = int(found[1])
                    found = re.match(r'コピーしたファイル: (\d+)件 / スキップ: (\d+)件', value)
                    if found:
                        self.preview_counts.update(copied=int(found[1]), skipped=int(found[2]))
            elif event == 'progress':
                self.show_copy_progress(value)
            elif event == 'sample_plan':
                self.sample_plan_rows = value
                self.filter_sample_plan()
            elif event == 'sample_done':
                self.sample_sent(value)
            else:
                code, signature, error_detail = value
                self.busy = False
                self.stop_button.configure(state='disabled')
                self.cancel_directory.cleanup()
                self.progress.stop()
                elapsed = time.monotonic() - self.started_at
                self.timing.set(f'{"終了" if code == 0 else "停止"}時刻: {datetime.now():%Y-%m-%d %H:%M:%S}'
                                f' / 所要時間: {self.duration(elapsed)}')
                self.preview_signature = signature if code == 0 else None
                if self.active_kind in ('sample_rename', 'sample_restore'):
                    if self.active_sample_preview and code != 0:
                        self.sample_plan_rows = self.sample_plan_filtered = []
                        self.sample_plan_tree.delete(*self.sample_plan_tree.get_children())
                        self.sample_plan_label.set('予定を取得できませんでした。ログを確認し、再表示してください。')
                    elif not self.active_sample_preview:
                        self.sample_plan_label.set(('実行完了' if code == 0 else '途中停止・ログを確認してください')
                                                   + ' — 表は実行前の予定です。再実行には予定の再取得が必要です。')
                for button in self.buttons:
                    button.state(['!disabled'])
                if self.active_kind == 'copy':
                    if code == 0 and not self.active_copy_run:
                        self.copy_ready = (self.copy_signature(), dict(self.preview_counts))
                    elif code == 0:
                        counts = self.preview_counts
                        self.copy_ready = None
                        complete, tasks = self.complete_samples, self.sent_tasks
                        if complete and not tasks:
                            names = '、'.join(complete[:5]) + (f' ほか{len(complete) - 5}' if len(complete) > 5 else '')
                            text = (f"✔ 完了：{names} はメイン（{self.active_data.get('dest_server', '')}）の analysis に"
                                    f"すべてそろっていました。送るものはありません（{datetime.now():%H:%M}）")
                        else:
                            text = (f"✔ 送り出し完了：{counts.get('copied', '?')}件・スキップ {counts.get('skipped', '?')}件"
                                    f"（{datetime.now():%H:%M}）。"
                                    + (f"タスク {tasks}件を登録 → 「同期・移動」タブで届いたものから analysis へ入ります"
                                       if tasks else '同期先に届くまで待ってから analysis へ移します')
                                    + (f"。メインにそろっていたサンプル {len(complete)}件" if complete else ''))
                        self.last_copy_done = (self.copy_signature(), text
                                               + ('。キューの次があれば「次へ ▶」' if len(self.queue_jobs) > 1 else ''))
                    self.after_idle(self.update_copy_step)
                if code == 0 and self.active_queue is not None and self.active_queue < len(self.queue_jobs):
                    finished = self.active_copy_run
                    if finished or self.queue_done.get(self.active_queue) != 'コピー済み':
                        self.queue_done[self.active_queue] = 'コピー済み' if finished else '予定確認済み'
                    self.queue_box.configure(values=self.queue_labels())
                    self.queue_box.current(self.queue_index)
                stopped_copy = code != 0 and self.active_kind == 'copy' and self.active_copy_run
                if stopped_copy and self.active_queue is not None and self.active_queue < len(self.queue_jobs):
                    self.queue_done[self.active_queue] = '途中停止・再実行で続きから'
                    self.queue_box.configure(values=self.queue_labels())
                    self.queue_box.current(self.queue_index)
                if stopped_copy:
                    self.append('\nコピーを途中で止めました。コピー済みのファイルは残っています。同じ入力でもう一度'
                                '「② コピー実行」を押すと、コピー先にあるファイルを飛ばして続きからコピーします'
                                '（「中断」ではコピー中のファイルは最後まで書いてから止まるので、半端なファイルは残りません）。\n')
                self.status.set('処理終了 — ログを確認してください' if code == 0 else
                                '中止しました — もう一度「② コピー実行」で続きからコピーします' if stopped_copy else
                                '中止しました — 変更済みの分は履歴から復元できます' if code == 2 else
                                'エラー — ログを確認してください')
                if code not in (0, 2):
                    messagebox.showerror('処理できませんでした', error_detail +
                                         '\n\n途中まで処理されている可能性があります。実行済みの内容はログを確認してください。', parent=self)
        self.after(80, self.poll)

    @staticmethod
    def duration(seconds):
        seconds = max(0, int(seconds))
        return f'{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}'

    @staticmethod
    def left_text(seconds):
        """'残り 約1時間5分（終了予定 18:40）'."""
        seconds = max(0, int(seconds))
        hours, rest = divmod(seconds, 3600)
        minutes, secs = divmod(rest, 60)
        span = f'{hours}時間{minutes}分' if hours else f'{minutes}分{secs:02d}秒' if minutes else f'{secs}秒'
        return f"残り 約{span}（終了予定 {datetime.now() + timedelta(seconds=seconds):%H:%M}）"

    def show_scan_progress(self, progress):
        """予定づくり（サンプル → BNAL@ フォルダの一覧を読む）の進み具合。"""
        done, count, elapsed = progress['folders'], progress['folder_count'], progress['elapsed']
        percent = done / count * 100 if count else 0
        self.progress.stop()
        self.progress.configure(mode='determinate', maximum=100, value=percent)
        stage = {'stocked': 'stockedの確認', 'samples': '対象フォルダの一覧'}.get(
            progress['stage'], '各フォルダのファイル確認')
        if progress['stage'] == 'stocked':
            detail = f'フォルダ {done:,}/{count:,} / stocked内 {progress["files"]:,}件'
        elif progress['stage'] == 'samples':
            detail = f'サンプル {done}/{count} / 見つかったフォルダ {progress["files"]:,}'
        else:
            detail = f'フォルダ {done:,}/{count:,} / ファイル {progress["files"]:,}件'
        self.status.set(f'{stage}: {percent:.1f}%（{detail}）')
        text = f'経過: {self.duration(elapsed)}'
        if done and elapsed >= 2 and done < count:
            remaining = elapsed / done * (count - done)
            text += f' / この段階の残り 約{self.duration(remaining)}（{done / elapsed:.1f} フォルダ/秒）'
        self.timing.set(f'予定づくり「{stage}」 {percent:.0f}% — {text}')

    def show_copy_progress(self, progress):
        if progress.get('phase') == 'scan':
            self.show_scan_progress(progress)
            return
        done, total = progress['done'], progress['total']
        finished = progress['completed'] == progress['count']
        percent = 100 if finished else min(99.9, done / total * 100) if total else 0
        self.progress.stop()
        self.progress.configure(mode='determinate', maximum=100, value=percent)
        self.status.set(f'コピー進捗: {percent:.1f}% / {progress["completed"]}/{progress["count"]}件'
                        f' / スキップ: {progress["skipped"]}件')
        elapsed = progress['elapsed']
        speed = done / elapsed if elapsed > 0 else 0
        prefix = f'経過: {self.duration(elapsed)} / {done / 1024**2:.1f}/{total / 1024**2:.1f} MiB'
        if speed and elapsed >= 1 and not finished:
            remaining = max(0, total - done) / speed
            eta = datetime.now() + timedelta(seconds=remaining)
            self.timing.set(prefix + f' / 残り約 {self.duration(remaining)} / 終了見込み: {eta:%m/%d %H:%M:%S}'
                            f' ({speed / 1024**2:.1f} MiB/s)')
            self.copy_eta = (f"{percent:.0f}%（{progress['completed']}/{progress['count']}件・"
                             f"{speed / 1024**2:.0f} MB/s）　{self.left_text(remaining)}")
        else:
            self.timing.set(prefix + (' / 転送完了' if finished else ' / 残り時間・終了見込み: 計算中…'))
            self.copy_eta = f"{percent:.0f}%（{progress['completed']}/{progress['count']}件）"
        if getattr(self, 'active_kind', '') == 'copy' and not self.active_preview:
            self.update_copy_step()

    # ---- ステップ2・3: 同期の確認と analysis への移動（collect_tasks.py） ----
    TASK_COLUMNS = ('created', 'route', 'experiment', 'samples', 'bnal', 'state', 'check', 'checked')
    TASK_TITLES = ('登録', 'コピー元 → メイン（同期用共有）', 'プロジェクト', 'サンプル', 'BNAL@ / B@@', '状態', '同期の照合', '最終確認')
    TASK_WIDTHS = (130, 280, 120, 200, 110, 110, 260, 130)
    AUTO_CHECK_MIN = 10

    def task_tab(self):
        from .collect_tasks import TaskStore
        f = ttk.Frame(self.tabs, padding=(12, 8))
        self.tabs.add(f, text='同期・移動（ステップ2・3）')
        self.task_store = TaskStore()
        self.task_events = queue.Queue()
        self.task_rows = {}
        ttk.Label(f, wraplength=1500, justify='left', text=(
            'ステップ1（ファイルコピー）でサンプルを送り終えるたびに、ここにタスクとして載ります（zip で送ったものは「（zip）」）。'
            '② 同期の確認：同期先サーバーの同じ同期用共有に、コピーした B@@ が同じサイズで全部届いたかを数えます。'
            '③ analysis へ移す：届いたら、メインの analysis に無い #番号の B@@ だけを入れ、両側の同期用共有に残った一時コピーを消します'
            '（メインに同じ #番号があるものは入れません。zip は展開して入れます。コピー元の analysis の元ファイルはそのまま）。'
            'コピーの実行中も裏で確認・移動します。'
            '終わったタスクは一覧から外れ、履歴に残ります。')).pack(anchor='w')
        opts = ttk.Frame(f)
        opts.pack(fill='x', pady=(6, 0))
        self.task_auto_check = tk.BooleanVar(value=True)
        self.task_auto_finish = tk.BooleanVar(value=True)
        ttk.Checkbutton(opts, variable=self.task_auto_check,
                        text=f'開いている間 {self.AUTO_CHECK_MIN} 分ごとに同期を確認').pack(side='left')
        ttk.Checkbutton(opts, variable=self.task_auto_finish,
                        text='同期が終わり、問題がなければ自動で analysis へ移す').pack(side='left', padx=16)
        bar = ttk.Frame(f)
        bar.pack(fill='x', pady=6)
        for text, command in (('② 同期を確認（全タスク）', lambda: self.check_tasks(None)),
                              ('③ 選んだタスクを analysis へ移す…', self.finish_selected),
                              ('今の入力をタスクに登録', self.register_current),
                              ('選んだタスクを外す…', self.drop_task),
                              ('履歴…', self.show_task_history)):
            button = ttk.Button(bar, text=text, command=command)
            button.pack(side='left', padx=(0, 8))
            self.task_buttons.append(button)
        self.task_status = tk.StringVar(value='')
        ttk.Label(bar, textvariable=self.task_status).pack(side='left', padx=12)
        frame = ttk.Frame(f)
        frame.pack(fill='both', expand=True)
        self.task_tree = ttk.Treeview(frame, columns=self.TASK_COLUMNS, show='headings', height=6, selectmode='browse')
        for col, title, width in zip(self.TASK_COLUMNS, self.TASK_TITLES, self.TASK_WIDTHS):
            self.task_tree.heading(col, text=title)
            self.task_tree.column(col, width=width, stretch=col in ('route', 'check'))
        for tag, hue in (('wait', 'warning'), ('ready', 'success'), ('problem', 'danger')):
            self.task_tree.tag_configure(tag, background=ui_theme.row(hue))
        self.task_tree.pack(side='left', fill='both', expand=True)
        scroll = ttk.Scrollbar(frame, command=self.task_tree.yview)
        scroll.pack(side='right', fill='y')
        self.task_tree.configure(yscrollcommand=scroll.set)
        self.task_detail = ScrolledText(f, height=7, wrap='word', state='disabled')
        ui_theme.style_text(self.task_detail)
        self.task_detail.pack(fill='both', expand=True, pady=(6, 0))
        self.task_tree.bind('<<TreeviewSelect>>', lambda _: self.show_task_detail())
        self.refresh_tasks()
        self.after(200, self.task_poll)
        self.after(60_000, self.task_timer)

    def task_by_id(self, task_id):
        return next((t for t in self.task_store.load()['tasks'] if t['id'] == task_id), None)

    def refresh_tasks(self):
        from .collect_tasks import describe
        selected = self.task_tree.selection()
        self.task_tree.delete(*self.task_tree.get_children())
        self.task_rows.clear()
        for task in self.task_store.load()['tasks']:
            check = task.get('check') or {}
            samples = sorted({p[0] for p in task['pairs']})
            files = sum(len(v) for v in task['manifest'].values())
            if check:
                rate = check['arrived'] / check['expected'] * 100 if check['expected'] else 0
                text = (f"{check['arrived']}/{check['expected']} 件（{rate:.0f}%）"
                        f"{'・揃いました' if check['done'] else ''}")
                if not check['done'] and check.get('left_seconds') is not None:
                    text += '　' + self.left_text(check['left_seconds'] - (
                        datetime.now() - datetime.fromisoformat(check['at'])).total_seconds())
                elif not check['done'] and check.get('arrived') and not check.get('left_seconds'):
                    text += '　（次の確認で残り時間を見積もります）'
            else:
                text = '未確認'
            tag = ('problem' if task['state'] == '要確認' else 'ready' if task['state'] == '同期済み' else 'wait')
            item = self.task_tree.insert('', 'end', iid=task['id'], tags=(tag,), values=(
                task['created'].replace('T', ' ')[:16], f"{task['server']} → {task['dest_server']}（{task['sync_share']}）"
                + ('（zip）' if task.get('zip') else ''),
                task['experiment'], '、'.join(samples[:3]) + (f' ほか{len(samples) - 3}' if len(samples) > 3 else ''),
                f"{len(task['pairs'])} / {files}", task['state'], text,
                (check.get('at') or '').replace('T', ' ')[5:16]))
            self.task_rows[item] = task
        if selected and selected[0] in self.task_rows:
            self.task_tree.selection_set(selected[0])
        count = len(self.task_rows)
        self.tabs.tab(1, text=f'同期・移動（ステップ2・3）{f"・{count}件" if count else ""}')
        self.show_task_detail()

    def show_task_detail(self):
        item = next(iter(self.task_tree.selection()), None)
        task = self.task_rows.get(item)
        lines = []
        if task:
            check = task.get('check') or {}
            lines.append(f"同期先: //{task['dest_server']}/{task['sync_share']}/{task['experiment']}/…　"
                         f"メイン: //{task['dest_server']}/analysis/{task['experiment']}/…")
            for row in check.get('rows', []):
                lines.append(f"  {row['pair'][0]} / {row['pair'][1]}: {row['status']}"
                             + (f"（同期中の一時ファイル {row['temp']}）" if row['temp'] else ''))
            if not check:
                lines.append('  まだ確認していません。「② 同期を確認」を押してください。')
            for problem in task.get('problems', []):
                lines.append('  ⚠ ' + problem)
        self.task_detail.configure(state='normal')
        self.task_detail.delete('1.0', 'end')
        self.task_detail.insert('1.0', '\n'.join(lines) or 'タスクを選ぶと、BNAL@ ごとの照合結果を表示します。')
        self.task_detail.configure(state='disabled')

    def register_task(self, job):
        """Record a finished step-1 copy as a task (reads the sync share once per BNAL@)."""
        from .collect_tasks import describe, new_task

        def work():
            try:
                task = self.task_store.put(new_task(job))
                self.task_events.put(('status', 'タスクに登録しました：' + describe(task)))
            except Exception as exc:
                self.task_events.put(('status', f'タスクに登録できませんでした: {exc}'))
            self.task_events.put(('refresh', None))
        threading.Thread(target=work, daemon=True).start()

    def sample_sent(self, event):
        """Step 1 finished one sample (worker's SAMPLE_PREFIX): register it as a task for ② / ③."""
        data = getattr(self, 'active_data', None) or {}
        if not (self.active_copy_run and data.get('target_bnal') and data.get('bnal_mode') == '一覧から選択'):
            return
        pairs = event.get('pairs') or [p for p in json.loads(data.get('bnal_selection') or '[]') if p[0] == event['sample']]
        if not pairs:
            return
        job = dict(server=data['server'], share=data['share'], experiment=data['experiment'],
                   dest_server=data['dest_server'], sync_share=data['destination'], pairs=pairs)
        if event.get('mode') == 'complete':
            # main already has everything: nothing to track; refresh the DB so ④ Progress stops offering it
            self.complete_samples.append(event['sample'])
            threading.Thread(target=self.refresh_main_counts, args=(job,), daemon=True).start()
            return
        self.sent_tasks += 1
        if event.get('mode') == 'zip':
            job.update(zip=event['zip'], manifest=event['manifest'])
        self.register_task(job)

    def register_current(self):
        fields = self.fields['copy']
        pairs = json.loads(fields['bnal_selection'].get() or '[]')
        if not (fields['target_bnal'].get() and fields['bnal_mode'].get() == '一覧から選択' and pairs):
            messagebox.showinfo('タスクに登録', 'BNAL@ を「一部のフォルダを選択」で選んだコピーの入力だけ登録できます。', parent=self)
            return
        job = dict(server=fields['server'].get(), share=fields['share'].get(), experiment=fields['experiment'].get(),
                   dest_server=fields['dest_server'].get(), sync_share=fields['destination'].get(), pairs=pairs)
        if messagebox.askyesno('タスクに登録', 'すでにコピーした次の入力を、同期・移動のタスクに登録します。\n\n'
                               f"//{job['server']}/{job['sync_share']}/{job['experiment']}　→ {job['dest_server']}\n"
                               + '、'.join(f'{s}/{n}' for s, n in pairs[:8]) + ('…' if len(pairs) > 8 else ''), parent=self):
            self.register_task(job)

    def drop_task(self):
        from .collect_tasks import describe
        item = next(iter(self.task_tree.selection()), None)
        task = self.task_rows.get(item)
        if task and not self.task_running and messagebox.askyesno(
                'タスクを外す', 'このタスクを一覧から外して履歴に残します（サーバーのファイルは何も変更しません）。\n\n'
                + describe(task), parent=self):
            self.task_store.archive(task, '外した（手動）')
            self.refresh_tasks()

    def show_task_history(self):
        history = self.task_store.load()['history']
        dialog = tk.Toplevel(self)
        dialog.title('同期・移動タスクの履歴')
        dialog.geometry('1100x420')
        text = ScrolledText(dialog, wrap='word')
        ui_theme.style_text(text)
        text.pack(fill='both', expand=True)
        from .collect_tasks import describe
        lines = [f"{h.get('closed', '')[:16].replace('T', ' ')}　{h.get('outcome', '')}　{describe(h)}"
                 + (f"　記録 {h['journal']}" if h.get('journal') else '') for h in history]
        text.insert('1.0', '\n'.join(lines) or '履歴はまだありません。')
        text.configure(state='disabled')

    def task_busy(self):
        owner = self.owner
        return self.task_running or (owner is not None and (getattr(owner, 'busy', False) or getattr(owner, 'rack_busy', False)))

    def run_task_work(self, work, label):
        """Run ② / ③ in a thread. A step-1 copy may run at the same time (it works on the source server)."""
        self.task_running = True
        for button in self.task_buttons:
            button.state(['disabled'])
        self.task_status.set(label)
        if not self.busy:
            self.status.set(label)

        def runner():
            try:
                work()
            except Exception as exc:
                self.task_events.put(('status', f'エラー: {exc}'))
            self.task_events.put(('idle', None))
        threading.Thread(target=runner, daemon=True).start()

    def check_tasks(self, ids, automatic=False):
        """② for the given task ids (None: all). With auto finish, ③ runs for tasks that are complete and clean."""
        from . import collect_tasks as ct
        if self.task_busy():
            if not automatic:
                messagebox.showinfo('処理中', 'ほかの処理が終わってから実行してください。', parent=self)
            return
        auto_finish = self.task_auto_finish.get()
        tasks = [t for t in self.task_store.load()['tasks'] if ids is None or t['id'] in ids]
        if not tasks:
            if not automatic:
                messagebox.showinfo('同期を確認', 'タスクはありません。', parent=self)
            return

        def work():
            finished = closed = 0
            for n, task in enumerate(tasks, 1):
                self.task_events.put(('status', f'② 同期を確認しています {n}/{len(tasks)}: {ct.describe(task)}'))
                state = ct.settled(task)
                if state['done']:
                    # ③ や手動で片付いている: タスクを閉じて履歴へ
                    errors = self.refresh_main_counts(task)
                    self.task_store.archive(task, f"完了（処理済みを確認）：analysis に {state['in_main']}件"
                                                  + (f"・同期用共有から手動で消されたもの {state['gone']}件" if state['gone'] else '')
                                                  + (f"・DB 未反映（{errors[0]}）" if errors else ''))
                    task['state'] = '完了'
                    closed += 1
                    self.task_events.put(('refresh', None))
                    continue
                result = ct.check(task)
                ct.estimate(task.get('check'), result)   # 前回の確認からの届く速さで残り時間を見積もる
                task['check'] = result
                task['state'] = '同期済み' if result['done'] else '同期待ち'
                task.pop('problems', None)
                if result['done']:
                    plan = ct.plan_finish(task)
                    if plan['problems']:
                        task['state'], task['problems'] = '要確認', plan['problems']
                    elif auto_finish:
                        self.task_store.update(task)
                        self.finish_task(task, plan)
                        finished += 1
                        continue
                self.task_store.update(task)
                self.task_events.put(('refresh', None))
            waiting = sum(t['state'] == '同期待ち' for t in tasks)
            problems = sum(t['state'] == '要確認' for t in tasks)
            ready = sum(t['state'] == '同期済み' for t in tasks) - finished
            parts = [f'③ まで完了 {finished}件'] if finished else []
            parts += [f'処理済みを確認して閉じた {closed}件'] if closed else []
            parts += [f'同期済み（③ 待ち）{ready}件'] if ready > 0 else []
            parts += [f'同期待ち {waiting}件'] if waiting else []
            parts += [f'要確認 {problems}件'] if problems else []
            self.task_events.put(('status', f'② 確認しました（{datetime.now():%H:%M}）：{len(tasks)}件中 '
                                            + '・'.join(parts)))
        self.run_task_work(work, '② 同期を確認しています…')

    def finish_task(self, task, plan):
        """③ in the worker thread: move into analysis, clear the sync shares, update the DB, close the task."""
        from . import collect_tasks as ct
        self.task_events.put(('status', f"③ analysis へ入れています（{plan['moves']}件）: {ct.describe(task)}"))
        record = ct.finish(task, plan, progress=lambda text: self.task_events.put(('status', '③ ' + text)),
                           left=self.left_text, rate=self.rate_limit())
        errors = self.refresh_main_counts(task)
        task['journal'] = record.get('journal')
        task['db_errors'] = errors
        db_note = (f"・DB 未反映（{errors[0]}。③ Analysis Servers で {task['dest_server']}/analysis を"
                   '「BNAL内訳のTDMS数も取得」付きで更新してください）') if errors else '・DB 更新済み'
        if record['status'] == '完了':
            self.task_store.archive(task, f"完了：{len(record['moved'])}件を analysis へ・"
                                          f"同期用共有から {len(record['deleted'])}件を削除" + db_note)
            self.task_events.put(('status', f"③ 完了：{len(record['moved'])}件を analysis へ入れ、"
                                            f"同期用共有の一時コピー {len(record['deleted'])}件を消しました"
                                            + (f"（DB 更新できず: {errors[0]}）" if errors else '')))
        elif record['status'] == '一部残し':
            task['state'] = '要確認'
            task['problems'] = [f"同期用共有に残したもの {len(record['kept'])}件（問題のため analysis へ入れていません）："
                                + '、'.join(record['kept'][:4]) + ('…' if len(record['kept']) > 4 else '')]
            self.task_store.update(task)
            self.task_events.put(('status', f"③ {len(record['moved'])}件を analysis へ入れました。問題の {len(record['kept'])}件は"
                                            '同期用共有に残しています（タスクに残します。直したら③をもう一度、不要なら「外す」）'))
        else:
            task['state'], task['problems'] = '要確認', record['errors'][:5]
            self.task_store.update(task)
            self.task_events.put(('status', f"③ 一部できませんでした（{len(record['errors'])}件）。詳細はタスクの下の欄と記録 {record.get('journal')}"))
        self.task_events.put(('refresh', None))

    def rate_limit(self):
        """MB/s for data that passes through this PC (zip tasks' step 3); a bad entry falls back to the default."""
        try:
            return max(0.0, float(self.fields['copy']['rate_limit'].get() or 0))
        except ValueError:
            return float(DEFAULT_RATE_MB)

    def refresh_main_counts(self, task):
        """Re-read the main samples into the local DB so ④ Progress shows the new counts."""
        from shared import catalog, rack_store
        owner = self.owner
        if owner is None or Path(getattr(owner, 'db_path', '')) != Path(catalog.DEFAULT_DB):
            return []
        errors = []
        for sample in sorted({p[0] for p in task['pairs']}):
            for attempt in range(4):   # the DB may be busy for a moment (hourly publish, another update)
                try:
                    rack_store.refresh_sample(owner.db_path, f"\\\\{task['dest_server']}\\analysis\\",
                                              task['experiment'], sample)
                    break
                except Exception as exc:
                    if attempt == 3:
                        errors.append(f'{sample}: {exc}')
                    else:
                        time.sleep(5 * (attempt + 1))
        return errors

    def finish_selected(self):
        from . import collect_tasks as ct
        item = next(iter(self.task_tree.selection()), None)
        task = self.task_rows.get(item)
        if task is None:
            messagebox.showinfo('analysis へ移す', 'タスクを選んでください。', parent=self)
            return
        if self.task_busy():
            messagebox.showinfo('処理中', 'ほかの処理が終わってから実行してください。', parent=self)
            return
        result = {}

        def survey():
            result['check'] = ct.check(task)
            result['plan'] = ct.plan_finish(task) if result['check']['done'] else None
            self.task_events.put(('ask_finish', (task, result)))
        self.run_task_work(survey, '③ の前に同期と移動予定を確認しています…')

    def ask_finish(self, task, result):
        from . import collect_tasks as ct
        check, plan = result['check'], result['plan']
        task['check'] = check
        self.task_store.update(task)
        if plan is None:
            messagebox.showinfo('analysis へ移す', f"まだ同期が終わっていません（{check['arrived']}/{check['expected']} 件）。"
                                '揃ってから実行してください。', parent=self)
            return
        skipped = sum(len(r['same']) + len(r['duplicate']) for r in plan['rows'])
        text = (f"{ct.describe(task)}\n\n"
                f"analysis へ入れる B@@: {plan['moves']}件\n"
                f"入れないもの: {skipped}件（メインに同じ名前・同じ #番号あり）\n")
        if plan['problems']:
            text += ('\n⚠ 問題（そのファイルだけ入れず、同期用共有に残します。ほかは入れます）:\n'
                     + '\n'.join(plan['problems'][:8]) + '\n')
        text += ('\n終わったら、両側の同期用共有に残った一時コピーを消し、DB の件数を更新して、タスクを履歴へ移します。'
                 '\nコピー元の analysis の元ファイルはそのままです。\n\n実行しますか？')
        if messagebox.askyesno('③ analysis へ移す', text, parent=self):
            self.run_task_work(lambda: self.finish_task(task, plan), '③ analysis へ移しています…')

    def task_poll(self):
        if not self.winfo_exists():
            return
        try:
            while True:
                kind, value = self.task_events.get_nowait()
                if kind == 'status':
                    self.task_status.set(value)
                    if not self.busy:        # during a copy the status line shows the copy
                        self.status.set(value)
                elif kind == 'refresh':
                    self.refresh_tasks()
                elif kind == 'ask_finish':
                    self.ask_finish(*value)
                elif kind == 'idle':
                    self.task_running = False
                    for button in self.task_buttons:
                        button.state(['!disabled'])
                    self.refresh_tasks()
                    self.after_idle(self.update_copy_step)
        except queue.Empty:
            pass
        self.after(200, self.task_poll)

    def task_timer(self):
        """Every minute: run the automatic check when it is due."""
        if not self.winfo_exists():
            return
        due = getattr(self, 'next_auto_check', 0)
        if self.task_auto_check.get() and time.monotonic() >= due and self.task_rows and not self.task_busy():
            self.next_auto_check = time.monotonic() + self.AUTO_CHECK_MIN * 60
            self.check_tasks(None, automatic=True)
        self.after(60_000, self.task_timer)

    def can_close(self):
        """処理中なら知らせて False。実験ファイルDBの画面を閉じる前に呼ぶ。"""
        if not self.busy and self.task_running:
            messagebox.showinfo('処理中', '「同期・移動」の確認または analysis への移動の途中です。終わってから閉じてください。',
                                parent=self)
            return False
        if not self.busy:
            return True
        if str(self.stop_button['state']) != 'disabled':
            message = ('ファイル操作の処理中です。途中で止める場合は、⑤ File Ops 下部の「中断」を押してください。\n'
                       '中断が完了してから画面を閉じてください。')
        else:
            message = 'ファイル操作の処理または中断が完了してから画面を閉じてください。'
        messagebox.showinfo('処理中', message, parent=self)
        return False
