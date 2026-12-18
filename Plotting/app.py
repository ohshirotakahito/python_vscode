# -*- coding: utf-8 -*-
"""配列アセンブリ（BNALプロット）: 実験ファイルDBの BNAL@ 一覧から target を選び、TDMS（LAP Table）を読み込んで可視化する。

一覧は DB または選んだテスト用共有の結果一覧を参照する。読んだ内容は cache/ に保存し、
次回は差分だけ読む。
"""
from __future__ import annotations

import ctypes
import json
import math
import os
import queue
import shutil
import threading
import tkinter as tk
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import time
from datetime import datetime, timedelta
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import pandas as pd
import pyarrow as pa

import matplotlib
matplotlib.use('Agg')  # 画面のグラフは FigureCanvasTkAgg で描く
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg, NavigationToolbar2Tk  # noqa: E402
from matplotlib.figure import Figure  # noqa: E402

import bnal_assembly as asm  # noqa: E402
import bnal_modification as mod  # noqa: E402
import bnal_plots as plots  # noqa: E402
import bnal_source as src  # noqa: E402
from shared import ui_theme  # noqa: E402  (bnal_source がリポジトリ直下を sys.path に追加している)

OUTPUT_DIR = src.PLOTTING_DIR / 'heat_data'
COUNT_BUTTON_TEXT = 'キャッシュの行数をCSV保存…'
# 読み込み予定（読み込み途中を含む）。次に起動した時に「再開」か「削除して新しく始める」を選ぶ
QUEUE_FILE = src.CACHE_DIR / '.load_queue.json'


def save_load_queue(items, pilot_root='', offline=False, path=None):
    """items: [(共有, (プロジェクト, サンプル, target)), ...]。空ならファイルを消す"""
    path = Path(path or QUEUE_FILE)
    if not items:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    data = dict(pilot_root=pilot_root, offline=bool(offline),
                saved=f'{datetime.now():%Y-%m-%d %H:%M}',
                items=[dict(group=group, key=list(key)) for group, key in items])
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding='utf-8')
    os.replace(tmp, path)


def read_load_queue(path=None):
    """保存された読み込み予定（無い・読めない時は None）"""
    try:
        data = json.loads(Path(path or QUEUE_FILE).read_text(encoding='utf-8'))
        items = [(str(item['group']), tuple(map(str, item['key']))) for item in data['items']]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not items:
        return None
    return dict(pilot_root=str(data.get('pilot_root') or ''), offline=bool(data.get('offline')),
                saved=str(data.get('saved') or ''), items=items)
def estimate_remaining(elapsed, done, total, now):
    """これまでの1 target あたりの時間から、残り時間と終了時刻の目安を文字にする"""
    if done <= 0 or done >= total or elapsed < 2:
        return ''
    remaining = elapsed / done * (total - done)
    if remaining < 60:
        left = f'約{max(int(round(remaining, -1)), 10)}秒'
    else:
        hours, minutes = divmod(round(remaining / 60), 60)
        left = f'約{hours}時間{minutes}分' if hours else f'約{minutes}分'
    return f' 残り {left}・{now + timedelta(seconds=remaining):%H:%M}ごろ終了'


LOAD_WORKERS = 2   # TDMS 読込中の一時データが同時に積み上がる件数を抑える
# 1回にまとめて渡す件数。キャッシュから読む時は1件が数ミリ秒なので、区切りごとの待ち（画面の確認間隔）を減らす
LOAD_BATCH = 32
CACHE_FREE_RESERVE = 5 * 1024**3
WINDOWS_MEMORY_RESERVE = 2 * 1024**3


def load_workers():
    available = available_windows_memory()
    return 1 if available is not None and available < 4 * 1024**3 else LOAD_WORKERS


def windows_memory():
    """(搭載メモリ, 利用可能メモリ) のバイト数。Windows 以外や取得失敗は (None, None)"""
    if os.name != 'nt':
        return None, None

    class MemoryStatus(ctypes.Structure):
        _fields_ = [('length', ctypes.c_uint32), ('load', ctypes.c_uint32),
                    ('total_physical', ctypes.c_uint64), ('available_physical', ctypes.c_uint64),
                    ('remaining_fields', ctypes.c_uint64 * 5)]

    status = MemoryStatus()
    status.length = ctypes.sizeof(status)
    if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return status.total_physical, status.available_physical
    return None, None


def available_windows_memory():
    return windows_memory()[1]


class FrameMemo:
    """画面ごとに、選んでいる target の行だけをキャッシュから読んで覚えておく。

    読み込み済みの行はメモリに持たない（bnal_source.LoadResult.read）。描画のたびに読み直さないよう、
    いま選んでいるものだけ覚え、選ばれなくなったら手放す。キャッシュが書き換わったら読み直す。
    """

    def __init__(self, columns=None, make=None):
        self.columns = columns
        self.make = make          # 読んだ行から作るもの（アセンブリは切り分けた読み）。None は行そのもの
        self.frames: dict[str, tuple] = {}

    def get(self, ident, result: src.LoadResult):
        hit = self.frames.get(ident)
        if hit is None or hit[0] != result.stamp:
            frame = result.read(self.columns)
            hit = self.frames[ident] = (result.stamp, frame if self.make is None else self.make(frame))
        return hit[1]

    def keep(self, idents):
        for ident in [i for i in self.frames if i not in set(idents)]:
            del self.frames[ident]


# キャッシュから読めない時（消された・壊れた）に描画・計算で出る例外
CACHE_ERRORS = (OSError, ValueError, pa.ArrowException)
CACHE_HINT = 'キャッシュを読めません。読み込み一覧から外して、読み込み直してください。'
PLOT_COLUMNS = (plots.VALUE, plots.POSITION, 'Assigned Base')   # グラフの描画に使う列


def describe_error(exc):
    """描画できなかった理由。キャッシュを読めなかった時は直し方も添える"""
    text = f'描画できません: {exc}'
    return f'{text}\n{CACHE_HINT}' if isinstance(exc, (OSError, pa.ArrowException)) else text


def windows_memory_low():
    available = available_windows_memory()
    return available is not None and available < WINDOWS_MEMORY_RESERVE


class WindowsMemoryPressure(Exception):
    pass


ACCENT = ui_theme.PLOTTING
CANDIDATE_COLUMNS = ('group', 'name', 'tdms', 'cache', 'others')
CANDIDATE_TITLES = ('共有（読込元）', 'プロジェクト / サンプル / target', 'TDMS数', 'キャッシュ', 'ほかの共有')
ALL_SHARES = 'すべて'
LOADED_COLUMNS = ('group', 'experiment', 'sample', 'target', 'files', 'rows', 'missing', 'source', 'note')
LOADED_TITLES = ('共有', 'プロジェクト', 'サンプル', 'target', 'ファイル数', '行数', '値なし行', '読込元', '備考')


def fmt_count(value):
    return '—' if value is None else f'{value:,}'


class LoadPanel(ttk.Frame):
    def __init__(self, parent, app):
        super().__init__(parent, padding=10)
        self.app = app
        self.entries: dict[tuple, src.TargetEntry] = {}
        self.site_positions: dict[tuple, list[int]] = {}   # 読み込み時に数えておく修飾位置
        self.choice: dict[tuple, str] = {}      # (実験, サンプル, target) -> 読む共有
        self.pilot_root = ''
        self.queue: queue.Queue = queue.Queue()
        self.worker: threading.Thread | None = None
        self.cancel_flag = threading.Event()
        self.memory_pause = threading.Event()
        self.pending_jobs = {}
        self.batch_jobs = {}
        self.load_pause = ''
        self._queue_ready = False     # 前回の予定をどうするか決めるまでは予定ファイルを書き換えない

        self.filter_text = tk.StringVar()
        self.share_filter = tk.StringVar(value=ALL_SHARES)
        self.offline = tk.BooleanVar(value=False)
        self.status = tk.StringVar(value='')
        self.build()
        self.reload_db()
        self.after(300, self.offer_saved_queue)

    # ---------- 画面 ----------
    def build(self):
        source_bar = ttk.Frame(self)
        source_bar.pack(fill='x', pady=(0, 6))
        self.db_button = ttk.Button(source_bar, text='DBを再読込', command=self.reload_db)
        self.db_button.pack(side='left')
        ttk.Button(source_bar, text='テスト用共有を開く…', command=self.choose_pilot).pack(side='left', padx=6)
        self.pilot_refresh = ttk.Button(source_bar, text='テスト結果を再読込',
                                        command=lambda: self.load_pilot(self.pilot_root))
        self.source_label = ttk.Label(source_bar, text='読込元　実験ファイルDB', style='Muted.TLabel')
        self.source_label.pack(side='left', padx=6)
        self.count_button = ttk.Button(source_bar, text=COUNT_BUTTON_TEXT, command=self.save_cache_counts)
        self.count_button.pack(side='right')

        top = ttk.Frame(self)
        top.pack(fill='x')
        ttk.Label(top, text='絞り込み').pack(side='left')
        entry = ttk.Entry(top, textvariable=self.filter_text, width=40)
        entry.pack(side='left', padx=(6, 4))
        entry.bind('<Return>', lambda e: self.refresh_candidates())
        self.filter_text.trace_add('write', lambda *a: self.schedule_refresh())
        ttk.Label(top, text='（プロジェクト・サンプル・target名。空白区切りで AND）', style='Muted.TLabel').pack(side='left')
        ttk.Label(top, text='共有').pack(side='left', padx=(16, 0))
        self.share_box = ttk.Combobox(top, textvariable=self.share_filter, state='readonly', width=22,
                                      values=(ALL_SHARES,))
        self.share_box.pack(side='left', padx=(6, 0))
        self.share_box.bind('<<ComboboxSelected>>', lambda e: self.apply_share_filter())
        self.count_label = ttk.Label(top, style='Muted.TLabel')
        self.count_label.pack(side='right', padx=10)

        panes = ttk.Panedwindow(self, orient='vertical')
        panes.pack(fill='both', expand=True, pady=(8, 0))

        # 上段: ① DBの BNAL@ 一覧 と ② 読み込み予定 を横に並べる
        top_panes = ttk.Panedwindow(panes, orient='horizontal')
        panes.add(top_panes, weight=3)
        upper = ttk.Labelframe(top_panes, text='① 読み込む target を選択（サンプル行で配下の target 全部。Ctrl / Shift で複数可）',
                               padding=6)
        top_panes.add(upper, weight=3)
        # 共有を左端に置くため階層列（#0, 常に左端固定）は使わず、開閉は ▶/▼ で示す
        self.candidates = self.make_tree(upper, CANDIDATE_COLUMNS, CANDIDATE_TITLES, show='headings',
                                         widths=dict(group=130, name=300, tdms=75, cache=75, others=160))
        self.candidates.configure(height=15)
        self.candidates.column('name', stretch=True)
        self.candidates.bind('<<TreeviewOpen>>', self.on_open_close)
        self.candidates.bind('<<TreeviewClose>>', self.on_open_close)
        self.candidates.tag_configure('sample', foreground=ACCENT)
        self.candidates.tag_configure('cached', background=ui_theme.row('success', 0.16))
        self.candidates.tag_configure('old_cache', background=ui_theme.row('warning', 0.12))
        self.candidates.bind('<Button-3>', self.share_menu)
        self.candidates.bind('<Double-1>', self.share_menu)
        hint = ttk.Label(upper, style='Muted.TLabel', wraplength=760, justify='left',
                  text='同じ target が複数の共有にある場合は TDMS 数の多い共有を既定にしています。'
                       '右クリック／ダブルクリックで読込元の共有を変更できます（共有を絞り込むとその共有から読みます）。'
                       'サンプル行はダブルクリックで開閉。')
        hint.pack(anchor='w', pady=(4, 0))

        actions = ttk.Frame(upper)
        actions.pack(fill='x', pady=(6, 0))
        ttk.Button(actions, text='② 選択を予定に追加 →', command=self.add_pending).pack(side='left')
        ttk.Button(actions, text='同じ配列グループを選択', command=self.select_sequence_group).pack(side='left', padx=(10, 0))
        ttk.Button(actions, text='同じ実験の全サンプルから選択',
                   command=self.select_across_samples).pack(side='left', padx=(6, 0))
        ttk.Button(actions, text='別のサンプルから選択…',
                   command=self.select_other_samples).pack(side='left', padx=(6, 0))
        self.keep_below(self.candidates, actions, hint)
        planned = ttk.Labelframe(top_panes, text='③ 読み込み予定を確認して「予定を読み込む」を押す', padding=6)
        top_panes.add(planned, weight=2)
        self.planned = self.make_tree(planned, ('group', 'name', 'tdms'), CANDIDATE_TITLES[:3],
                                      show='headings', widths=dict(group=130, name=300, tdms=65))
        self.planned.configure(height=15)
        self.planned.column('name', stretch=True)
        controls = ttk.Frame(planned)
        controls.pack(fill='x', pady=(6, 0))
        self.load_button = ttk.Button(controls, text='③ 予定を読み込む', style='Execute.TButton',
                                      command=self.start_load, state='disabled')
        self.load_button.pack(side='left')
        self.cancel_button = ttk.Button(controls, text='中止', command=self.cancel_flag.set, state='disabled')
        self.cancel_button.pack(side='left', padx=6)
        self.offline_button = ttk.Checkbutton(controls, text='キャッシュだけで読む', variable=self.offline)
        self.offline_button.pack(side='left', padx=6)
        self.pending_count = ttk.Label(controls, text='待機 0 target', style='Muted.TLabel')
        self.pending_count.pack(side='left', padx=6)
        edit_row = ttk.Frame(planned)
        edit_row.pack(fill='x', pady=(4, 0))
        ttk.Button(edit_row, text='選択を予定から外す', command=self.remove_pending).pack(side='left')
        ttk.Button(edit_row, text='予定をすべて外す', command=self.clear_pending).pack(side='left', padx=6)
        self.planned.bind('<Delete>', lambda event: self.remove_pending())
        progress_row = ttk.Frame(planned)
        progress_row.pack(fill='x', pady=(4, 0))
        self.progress = ttk.Progressbar(progress_row, mode='determinate', length=200)
        self.progress.pack(side='right')
        ttk.Label(progress_row, textvariable=self.status, style='Muted.TLabel').pack(side='left')
        self.keep_below(self.planned, progress_row, edit_row, controls)

        # 下段: 読み込み済み
        lower = ttk.Labelframe(panes, text='④ 読み込み済みデータを確認 → 上の「アセンブリ」タブでサンプルを選択', padding=6)
        panes.add(lower, weight=1)
        self.loaded = self.make_tree(lower, LOADED_COLUMNS, LOADED_TITLES, show='headings',
                                     widths=dict(group=150, experiment=170, sample=110, target=200, files=90,
                                                 rows=90, missing=80, source=150, note=300))
        self.loaded.configure(height=9)
        self.loaded.tag_configure('warn', background=ui_theme.row('warning', 0.2))
        buttons = ttk.Frame(lower)
        buttons.pack(fill='x', pady=(6, 0))
        ttk.Button(buttons, text='選択を外す', command=self.remove_selected).pack(side='left')
        ttk.Button(buttons, text='すべて外す', command=self.remove_all).pack(side='left', padx=6)
        ttk.Button(buttons, text='別のサンプルから選択…',
                   command=lambda: self.select_other_samples(loaded=True)).pack(side='left')
        ttk.Label(buttons, style='Muted.TLabel', text=f'キャッシュ: {src.CACHE_DIR}').pack(side='right')
        self.keep_below(self.loaded, buttons)

    @staticmethod
    def keep_below(tree, *rows):
        """Pack rows (bottom-most first) before the tree so a short window shrinks the list, not the buttons."""
        for row in rows:
            row.pack_configure(side='bottom', before=tree.master)

    def make_tree(self, parent, columns, titles, show, widths):
        frame = ttk.Frame(parent)
        frame.pack(fill='both', expand=True)
        tree = ttk.Treeview(frame, columns=columns, show=show, selectmode='extended')
        for column, title in zip(columns, titles):
            numeric = column in ('tdms', 'cache', 'files', 'rows', 'missing')
            tree.heading(column, text=title, anchor='e' if numeric else 'w')
            tree.column(column, width=widths.get(column, 120), anchor='e' if numeric else 'w', stretch=False)
        ys = ttk.Scrollbar(frame, orient='vertical', command=tree.yview)
        xs = ttk.Scrollbar(frame, orient='horizontal', command=tree.xview)
        tree.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
        tree.grid(row=0, column=0, sticky='nsew')
        ys.grid(row=0, column=1, sticky='ns')
        xs.grid(row=1, column=0, sticky='ew')
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        return tree

    # ---------- キャッシュの行数 ----------
    def save_cache_counts(self):
        """cache/ にある全サンプル・全 target の行数を CSV に保存する（裏で数える）。"""
        path = filedialog.asksaveasfilename(
            parent=self, title='キャッシュの行数をCSV保存', defaultextension='.csv',
            filetypes=[('CSV', '*.csv')], initialfile=f'{datetime.now():%Y%m%d%H%M%S}_cache_rows.csv')
        if not path:
            return
        self.count_button.configure(state='disabled', text='行数を数えています…')
        updates = queue.Queue()

        def work():
            try:
                out = src.cache_row_counts(progress=lambda done, total: updates.put(('progress', done, total)))
                out.to_csv(path, index=False, encoding='utf-8-sig')
                updates.put(('done', out))
            except Exception as exc:  # 保存失敗も画面に出す
                updates.put(('error', exc))

        def poll():
            item = None
            while not updates.empty():
                item = updates.get_nowait()
                if item[0] != 'progress':
                    break
            if item is None or item[0] == 'progress':
                if item is not None:
                    self.count_button.configure(text=f'行数を数えています {item[1]:,} / {item[2]:,}')
                self.after(200, poll)
                return
            self.count_button.configure(state='normal', text=COUNT_BUTTON_TEXT)
            if item[0] == 'error':
                messagebox.showerror('保存できませんでした', str(item[1]), parent=self)
                return
            out = item[1]
            unread = int(out['行数'].isna().sum())
            messagebox.showinfo(
                'キャッシュの行数をCSV保存',
                f'{len(out):,} target（{out[["共有", "プロジェクト", "サンプル"]].drop_duplicates().shape[0]:,} サンプル）'
                f'・合計 {int(out["行数"].sum()):,} 行を保存しました。'
                + (f'\n読めないキャッシュが {unread:,} 件あります（備考を見てください）。' if unread else '')
                + f'\n{path}', parent=self)

        threading.Thread(target=work, daemon=True).start()
        self.after(200, poll)

    # ---------- 一覧 ----------
    def reload_db(self):
        if self.worker is not None:
            return
        try:
            entries = src.load_entries()
        except Exception as exc:
            messagebox.showerror('DBを読めません', f'{src.DEFAULT_DB}\n{exc}', parent=self)
            return
        self.cache_index = src.CacheIndex()   # キャッシュ列: 一覧ファイルを1件ずつ開かずに表示する
        self.set_source(entries)

    def choose_pilot(self):
        if self.worker is not None:
            return
        folder = filedialog.askdirectory(title='テスト用共有を選択', parent=self, mustexist=True,
                                         initialdir=self.pilot_root or None)
        if folder:
            self.load_pilot(folder)

    def load_pilot(self, folder):
        if self.worker is not None or not folder:
            return
        try:
            entries = src.load_pilot_entries(folder)
        except (OSError, ValueError) as exc:
            messagebox.showerror('テスト結果の一覧を読めません',
                                 f'{folder}\n{src.PILOT_MANIFEST}\n{exc}', parent=self)
            return
        if not entries:
            messagebox.showinfo('テスト用共有', 'コピーが完了したテスト結果がありません。', parent=self)
            return
        self.set_source(entries, entries[0].default_occurrence().root)

    def set_source(self, entries, pilot_root=''):
        changed_source = self.pilot_root != pilot_root
        if changed_source and self.worker is not None:
            messagebox.showinfo('読込元の切り替え', '読み込みを中止してから読込元を切り替えてください。', parent=self)
            return
        if changed_source and (self.app.datasets or self.pending_jobs):
            if not messagebox.askyesno('読込元の切り替え',
                                       '読み込み予定と読み込み済みデータを一覧から外して、読込元を切り替えますか？', parent=self):
                return
            self.clear_pending()
            self.remove_all()
        self.pilot_root = pilot_root
        if pilot_root:
            self.pilot_refresh.pack(side='left', before=self.source_label)
        else:
            self.pilot_refresh.pack_forget()
        self.db_button.config(text='実験ファイルDBに戻る' if pilot_root else 'DBを再読込')
        self.source_label.config(text=f'読込元　テスト用共有 {pilot_root}' if pilot_root else '読込元　実験ファイルDB')
        if changed_source:
            self.status.set('')
            self.share_filter.set(ALL_SHARES)
        self.entries = {e.key: e for e in entries}
        self.site_positions = mod.site_positions(self.entries)    # 読み込み時に数えておく修飾位置
        # 変更済みの読込元は、その共有がまだDBにあれば引き継ぐ
        old = {} if changed_source else self.choice
        self.choice = {key: old[key] if e.occurrence(old.get(key)) else e.default_occurrence().group
                       for key, e in self.entries.items()}
        shares = sorted({o.group for e in entries for o in e.occurrences}, key=lambda g: (src._group_order(g), g))
        self.share_box.configure(values=(ALL_SHARES, *shares))
        if self.share_filter.get() not in shares:
            self.share_filter.set(ALL_SHARES)
        self.apply_share_filter()

    def apply_share_filter(self):
        """共有で絞り込んだら、その共有にある target は読込元もその共有に切り替える"""
        share = self.share_filter.get()
        if share != ALL_SHARES:
            for key, entry in self.entries.items():
                if entry.occurrence(share):
                    self.choice[key] = share
        self.refresh_candidates()

    def schedule_refresh(self):
        if getattr(self, '_refresh_job', None):
            self.after_cancel(self._refresh_job)
        self._refresh_job = self.after(300, self.refresh_candidates)

    def refresh_candidates(self):
        self._refresh_job = None
        terms = self.filter_text.get().casefold().split()
        share = self.share_filter.get()
        tree = self.candidates
        open_parents = {iid for iid in tree.get_children() if tree.item(iid, 'open')}
        tree.delete(*tree.get_children())
        samples, targets = set(), 0
        for key, entry in self.entries.items():
            text = ' '.join(key).casefold()
            if not all(t in text for t in terms):
                continue
            if share != ALL_SHARES and not entry.occurrence(share):
                continue
            parent = f'{entry.experiment}\x1f{entry.sample}'
            if parent not in samples:
                samples.add(parent)
                tree.insert('', 'end', iid=parent, open=parent in open_parents or bool(terms) and len(samples) <= 3,
                            tags=('sample',))
            targets += 1
            values, tags = self.candidate_row(entry)
            tree.insert(parent, 'end', iid=self.iid(key), values=values, tags=tags)
        for parent in samples:
            self.update_sample_row(parent)
        self.count_label.configure(text=f'{len(samples)} サンプル / {targets:,} target（全体 {len(self.entries):,}）')

    @staticmethod
    def iid(key):
        return '\x1e'.join(key)

    @staticmethod
    def key_of(iid):
        return tuple(iid.split('\x1e'))

    def candidate_row(self, entry):
        """(values, tags)。キャッシュ済みの target は色を付ける"""
        occ = entry.occurrence(self.choice[entry.key])
        info = src.cache_info(entry, occ, index=getattr(self, 'cache_index', None))
        others = ', '.join(f'{o.group}({fmt_count(o.tdms)})' for o in entry.occurrences if o is not occ)
        if info is None:
            cache_text, tags = '未', ()
        elif info[1]:
            cache_text, tags = f'{info[0]:,} 件', ('cached',)
        else:   # q値の無い古い形式。次にサーバーから読むと全ファイル読み直す
            cache_text, tags = f'{info[0]:,} 件（Qなし）', ('old_cache',)
        return (occ.group, f'      {entry.target}', fmt_count(occ.tdms), cache_text, others), tags

    def update_sample_row(self, parent):
        """サンプル行: 開閉の印と、配下 target の共有をまとめて表示"""
        tree = self.candidates
        children = tree.get_children(parent)
        groups = list(dict.fromkeys(tree.set(c, 'group') for c in children))
        experiment, sample = parent.split('\x1f')
        mark = '▼' if tree.item(parent, 'open') else '▶'
        tree.item(parent, values=(', '.join(groups), f'{mark} {experiment} / {sample}',
                                  f'{len(children)} target', '', ''))

    def on_open_close(self, _event):
        # <<TreeviewOpen/Close>> は開閉状態が変わる前に来るので、反映後に印を更新する
        iid = self.candidates.focus()
        if iid and '\x1f' in iid and '\x1e' not in iid:
            self.after_idle(lambda: self.candidates.exists(iid) and self.update_sample_row(iid))

    def update_candidate(self, key):
        iid = self.iid(key)
        if self.candidates.exists(iid):
            values, tags = self.candidate_row(self.entries[key])
            self.candidates.item(iid, values=values, tags=tags)
            self.update_sample_row(self.candidates.parent(iid))

    def share_menu(self, event):
        iid = self.candidates.identify_row(event.y)
        if not iid:
            return
        if '\x1e' not in iid:   # サンプル行: ダブルクリックで開閉
            if event.num != 3:
                self.candidates.item(iid, open=not self.candidates.item(iid, 'open'))
                self.update_sample_row(iid)
                return 'break'
            return
        key = self.key_of(iid)
        entry = self.entries[key]
        if len(entry.occurrences) < 2 and event.num != 3:
            return
        menu = tk.Menu(self, tearoff=False)
        for occ in entry.occurrences:
            mark = '● ' if occ.group == self.choice[key] else '    '
            menu.add_command(label=f'{mark}{occ.group}  （TDMS {fmt_count(occ.tdms)}）',
                             command=lambda g=occ.group: self.set_share(key, g))
        menu.tk_popup(event.x_root, event.y_root)
        return 'break'

    def set_share(self, key, group):
        self.choice[key] = group
        self.update_candidate(key)

    def selected_keys(self):
        keys = []
        for iid in self.candidates.selection():
            children = self.candidates.get_children(iid)
            keys.extend(self.key_of(c) for c in children) if children else keys.append(self.key_of(iid))
        return list(dict.fromkeys(keys))

    def select_sequence_group(self):
        """選択中の target と同じサンプル・同じ基本配列の target（基本配列＋_M_/_N_/_F_ の修飾配列）をまとめて選択"""
        tree = self.candidates
        rows = [iid for iid in tree.selection() if '' in iid]
        if not rows:
            messagebox.showinfo('配列グループ', 'グループのどれか1つの target を選んでから押してください。', parent=self)
            return
        picked = []
        for iid in rows:
            parent = tree.parent(iid)
            base = src.sequence_base(self.key_of(iid)[2])
            picked += [c for c in tree.get_children(parent) if src.sequence_base(self.key_of(c)[2]) == base]
        tree.selection_set(list(dict.fromkeys(picked)))
        tree.see(picked[-1])
        tree.see(picked[0])
        self.status.set(f'{len(set(picked))} target を選択しました')

    def select_other_samples(self, *, loaded=False):
        tree = self.candidates
        if loaded:
            keys = [tuple(self.loaded.set(iid, column) for column in ('experiment', 'sample', 'target'))
                    for iid in self.loaded.selection()]
        else:
            keys = [self.key_of(iid) for iid in tree.selection() if '\x1e' in iid]
        title = '別のサンプルから選択'
        if not keys:
            messagebox.showinfo(title, '基準にする target を選んでください。', parent=self)
            return

        origins = {key[:2] for key in keys}
        names = {src.target_alias(target) for _, _, target in keys}
        bases = {src.target_alias(src.sequence_base(target)) for _, _, target in keys}
        matches = {}
        for parent in tree.get_children():
            if tuple(parent.split('\x1f')) in origins:
                continue
            exact, group = [], []
            for iid in tree.get_children(parent):
                target = self.key_of(iid)[2]
                if src.target_alias(target) in names:
                    exact.append(iid)
                if src.target_alias(src.sequence_base(target)) in bases:
                    group.append(iid)
            if exact or group:
                matches[parent] = (exact, group)
        if not matches:
            messagebox.showinfo(title, '現在の絞り込みでは、別のサンプルに一致する target がありません。', parent=self)
            return

        dialog = tk.Toplevel(self)
        dialog.title(title)
        dialog.transient(self.winfo_toplevel())
        frame = ttk.Frame(dialog, padding=12)
        frame.pack(fill='both', expand=True)
        ttk.Label(frame, text='対象のサンプルを選択（Ctrl / Shift で複数可）').pack(anchor='w')
        list_frame = ttk.Frame(frame)
        list_frame.pack(fill='both', expand=True, pady=6)
        samples = tk.Listbox(list_frame, selectmode='extended', exportselection=False, width=64, height=12)
        scroll = ttk.Scrollbar(list_frame, command=samples.yview)
        samples.configure(yscrollcommand=scroll.set)
        samples.pack(side='left', fill='both', expand=True)
        scroll.pack(side='right', fill='y')
        parents = list(matches)
        for parent, (exact, group) in matches.items():
            project, sample = parent.split('\x1f')
            samples.insert('end', f'{project} / {sample} （同じ配列 {len(exact)} / グループ {len(group)}）')

        def select(mode):
            selected = samples.curselection()
            if not selected:
                messagebox.showinfo(title, '対象のサンプルを選んでください。', parent=dialog)
                return
            hits = [iid for index in selected for iid in matches[parents[index]][mode] if tree.exists(iid)]
            if not hits:
                messagebox.showinfo(title, '選んだサンプルに一致する target がありません。', parent=dialog)
                return
            picked = hits if loaded else [iid for iid in map(self.iid, keys) if tree.exists(iid)] + hits
            tree.selection_set(picked)
            for parent in dict.fromkeys(tree.parent(iid) for iid in picked):
                tree.item(parent, open=True)
                self.update_sample_row(parent)
            tree.see(hits[0])
            tree.focus(hits[0])
            dialog.destroy()
            tree.focus_set()
            self.status.set(f'{len(picked)} target を選択しました')

        actions = ttk.Frame(frame)
        actions.pack(fill='x')
        ttk.Button(actions, text='同じ配列を選択', command=lambda: select(0)).pack(side='left')
        ttk.Button(actions, text='同じ配列グループを選択', command=lambda: select(1)).pack(side='left', padx=6)
        ttk.Button(actions, text='キャンセル', command=dialog.destroy).pack(side='right')
        dialog.bind('<Escape>', lambda event: dialog.destroy())
        dialog.wait_visibility()
        dialog.grab_set()
        samples.focus_set()

    def select_across_samples(self):
        """選択中の target と同じ名前の target を、同じ実験のほかのサンプル（一覧に出ているもの）からも選択。
        閉じているサンプルは開く。共有ごとの表記ゆれ（hsa-miR-… / miR…）は同一視する"""
        tree = self.candidates
        rows = [iid for iid in tree.selection() if '\x1e' in iid]
        if not rows:
            messagebox.showinfo('全サンプルから選択', 'まず1つのサンプルで target を選んでください'
                                '（「同じ配列グループを選択」と組み合わせると修飾配列もまとめて選べます）。', parent=self)
            return
        wanted = {}   # 実験 -> target 名の集合
        for iid in rows:
            experiment, _, target = self.key_of(iid)
            wanted.setdefault(experiment, set()).add(src.target_alias(target))
        picked, samples = [], 0
        for parent in tree.get_children():
            experiment = parent.split('\x1f')[0]
            if experiment not in wanted:
                continue
            hits = [c for c in tree.get_children(parent) if src.target_alias(self.key_of(c)[2]) in wanted[experiment]]
            if hits:
                samples += 1
                picked += hits
                if not tree.item(parent, 'open'):
                    tree.item(parent, open=True)
                    self.update_sample_row(parent)
        tree.selection_set(picked)
        tree.see(picked[-1])
        tree.see(picked[0])
        self.status.set(f'{samples} サンプルから {len(picked)} target を選択しました')

    # ---------- 読み込み ----------
    def add_pending(self):
        keys = self.selected_keys()
        if not keys:
            messagebox.showinfo('読み込み予定', '上の一覧からサンプルまたは target を選んでください。', parent=self)
            return
        before = len(self.pending_jobs)
        for key in keys:
            entry = self.entries[key]
            occurrence = entry.occurrence(self.choice[key])
            ident = self.app.ident_for(entry, occurrence)
            if ident not in self.batch_jobs:
                self.enqueue(ident, entry, occurrence)
        self.update_pending_count()
        if self.worker is None:
            added = len(self.pending_jobs) - before
            note = f'{added}件追加しました' if added else 'すでに予定に入っています'
            self.status.set(f'{note}。次は「③ 予定を読み込む」を押してください。')

    def enqueue(self, ident, entry, occurrence, index='end'):
        if ident not in self.pending_jobs:
            self.pending_jobs[ident] = (entry, occurrence)
            self.planned.insert('', index, iid=ident,
                                values=(occurrence.group, ' / '.join(entry.key), fmt_count(occurrence.tdms)))

    def remove_pending(self, ids=None):
        for ident in self.planned.selection() if ids is None else ids:
            self.pending_jobs.pop(ident)
            self.planned.delete(ident)
        self.update_pending_count()

    def clear_pending(self):
        self.remove_pending(self.planned.get_children())

    def update_pending_count(self):
        self.pending_count.configure(text=f'待機 {len(self.pending_jobs):,} target')
        self.load_button.configure(state='normal' if self.pending_jobs and self.worker is None else 'disabled')
        self.save_queue()

    # ---------- 前回の読み込み予定 ----------
    def queue_items(self):
        """読み込み途中（いま読んでいる組）と待機中の予定を、読む順に"""
        jobs = list(self.batch_jobs.values()) + [self.pending_jobs[i] for i in self.planned.get_children()]
        return list(dict.fromkeys((occ.group, entry.key) for entry, occ in jobs))

    def save_queue(self):
        if not self._queue_ready:
            return
        offline = getattr(self, '_load_offline', None) if self.worker is not None else None
        try:
            save_load_queue(self.queue_items(), self.pilot_root,
                            self.offline.get() if offline is None else offline)
        except OSError:
            pass    # 予定の保存に失敗しても読み込みは続ける

    def offer_saved_queue(self):
        """前回の読み込み予定が残っていれば、再開するか削除して新しく始めるかを選んでもらう"""
        saved = read_load_queue()
        if saved is None:
            self._queue_ready = True
            return
        items = saved['items']
        source = f'テスト用共有 {saved["pilot_root"]}' if saved['pilot_root'] else '実験ファイルDB'
        samples = len({key[:2] for _, key in items})
        title = '前回の読み込み予定'
        dialog = tk.Toplevel(self)
        dialog.title(title)
        dialog.transient(self.winfo_toplevel())
        dialog.resizable(False, False)
        frame = ttk.Frame(dialog, padding=14)
        frame.pack(fill='both', expand=True)
        ttk.Label(frame, text=f'前回（{saved["saved"]}）の読み込み予定が残っています。', style='Heading.TLabel'
                  ).pack(anchor='w')
        detail = (f'{samples:,} サンプル・{len(items):,} target（読み込み途中だったものを含む）\n'
                  f'読込元　{source}' + ('　／　キャッシュだけで読む' if saved['offline'] else ''))
        ttk.Label(frame, text=detail, justify='left').pack(anchor='w', pady=(6, 4))
        preview = tk.Listbox(frame, width=72, height=min(8, len(items)), activestyle='none')
        for group, key in items[:200]:
            preview.insert('end', f'{group} / {" / ".join(key)}')
        if len(items) > 200:
            preview.insert('end', f'… ほか {len(items) - 200:,} target')
        preview.pack(fill='x', pady=(0, 10))
        choice = {'value': 'keep'}

        def choose(value):
            choice['value'] = value
            dialog.destroy()

        buttons = ttk.Frame(frame)
        buttons.pack(fill='x')
        ttk.Button(buttons, text='再開する', style='Execute.TButton',
                   command=lambda: choose('resume')).pack(side='left')
        ttk.Button(buttons, text='削除して新しく始める',
                   command=lambda: choose('discard')).pack(side='left', padx=6)
        ttk.Label(frame, text='× で閉じると、予定に戻すだけで読み込みは始めません。', style='Muted.TLabel'
                  ).pack(anchor='w', pady=(8, 0))
        dialog.wait_visibility()
        dialog.grab_set()
        dialog.focus_set()
        self.wait_window(dialog)
        if self.winfo_exists():     # 選ぶ前にアプリを閉じた時は、予定ファイルをそのまま残す
            self.restore_queue(saved, choice['value'])

    def restore_queue(self, saved, choice):
        """choice: resume（予定に戻して読み込み開始）／ keep（予定に戻すだけ）／ discard（削除）"""
        self._queue_ready = True
        if choice == 'discard':
            self.save_queue()          # いまの予定（空）で上書き＝削除
            self.status.set('前回の読み込み予定を削除しました')
            return
        if saved['pilot_root'] != self.pilot_root:
            if saved['pilot_root']:
                self.load_pilot(saved['pilot_root'])
            else:
                self.reload_db()
        missing = []
        for group, key in saved['items']:
            entry = self.entries.get(key)
            occurrence = entry.occurrence(group) if entry is not None else None
            if occurrence is None:
                missing.append(f'{group} / {" / ".join(key)}')
                continue
            self.enqueue(self.app.ident_for(entry, occurrence), entry, occurrence)
        self.offline.set(saved['offline'])
        self.update_pending_count()
        note = f'（一覧に見つからない {len(missing):,} target は外しました）' if missing else ''
        if choice == 'resume' and self.pending_jobs:
            self.start_load()
            if missing:
                messagebox.showwarning('前回の読み込み予定', f'一覧に見つからない target を外して再開しました。\n'
                                       + '\n'.join(missing[:20]), parent=self)
        else:
            self.status.set(f'前回の読み込み予定を {len(self.pending_jobs):,} target 戻しました{note}')

    def start_load(self):
        if self.worker is not None or not self.pending_jobs:
            return
        self.cancel_flag.clear()
        self.memory_pause.clear()
        self.load_pause = ''
        self._load_offline = self.offline.get()
        self.offline_button.state(['disabled'])
        self.cancel_button.configure(state='normal')
        self.progress.configure(maximum=len(self.pending_jobs), value=0)
        self._load_started = time.monotonic()
        self._load_done = 0
        self._errors = []
        self.start_batch()

    def start_batch(self):
        if self.memory_pause.is_set() or (self.pending_jobs and not self.cancel_flag.is_set() and windows_memory_low()):
            self.memory_pause.set()
            self.load_pause = '空きメモリが2 GiBを下回ったため停止しました。'
        if self.pending_jobs and not self.cancel_flag.is_set() and not self.load_pause:
            if not self._load_offline:
                cache_volume = src.CACHE_DIR if src.CACHE_DIR.exists() else src.CACHE_DIR.parent
                try:
                    if shutil.disk_usage(cache_volume).free < CACHE_FREE_RESERVE:
                        self.load_pause = 'キャッシュ先の空き容量が5 GiB未満です。空き容量を確保して再開してください。'
                except OSError as exc:
                    self.load_pause = f'キャッシュ先の空き容量を確認できません。{exc}'
        if self.cancel_flag.is_set() or self.load_pause or not self.pending_jobs:
            self.finish(self._errors)
            return
        workers = load_workers()
        ids = self.planned.get_children()[:1 if workers == 1 else LOAD_BATCH]
        self.batch_jobs = {ident: self.pending_jobs[ident] for ident in ids}
        self._batch_start = self._load_done
        self.worker = threading.Thread(target=self.run_jobs,
                                       args=(list(self.batch_jobs.values()), self._load_offline, self.memory_pause,
                                             self.precount_plan(), workers),
                                       daemon=True)
        self.remove_pending(ids)
        self.status.set(self.progress_text())
        self.worker.start()
        self.after(100, self.poll)

    def precount_plan(self):
        """(Q の下限, {target のキー: 数える修飾位置})。読み込みと一緒に修飾率を数えて保存しておくため"""
        try:
            min_q = max(float(self.app.modification_panel.min_q.get() or 0), 0.0)
        except (AttributeError, ValueError, tk.TclError):
            min_q = 0.0
        return min_q, self.site_positions

    def run_jobs(self, jobs, offline, memory_pause=None, precount=None, workers=LOAD_WORKERS):
        """ワーカースレッド: target を LOAD_WORKERS 件ずつ同時に読む（Tk には queue 経由でだけ触れる）。

        1件ごとにサーバーへファイル一覧を問い合わせる待ち時間を重ねて短くする。
        結果は選んだ順に渡す（先に終わったものは前の target が終わるまで待たせる）。
        precount=(Q の下限, {キー: 位置}) なら、読み終えた target の修飾率も数えて保存しておく。
        """
        def should_stop():
            if memory_pause is not None:
                if windows_memory_low():
                    memory_pause.set()
                if memory_pause.is_set():
                    raise WindowsMemoryPressure
            return self.cancel_flag.is_set()

        def load(entry, occ):
            def progress(done, total, name):
                should_stop()
                self.queue.put(('progress', None,
                                f'{entry.sample} / {entry.target}  {done}/{total} ファイル'))
            if should_stop():
                return None
            if offline and src.cache_state(entry, occ) is None:
                raise FileNotFoundError('キャッシュがありません。')
            result = src.load_target(entry, occ, offline=offline, progress=progress, cancel=should_stop)
            should_stop()
            if precount is not None and precount[1].get(entry.key):
                try:
                    mod.precount(result, precount[1][entry.key], precount[0])
                except Exception:  # 数えられなくても読み込みは続ける（修飾率タブを開いた時に数える）
                    pass
            return result

        with ThreadPoolExecutor(max_workers=workers) as pool:
            pending = deque()
            todo = iter(enumerate(jobs))
            while True:
                while len(pending) < workers * 2 and not self.cancel_flag.is_set():
                    item = next(todo, None)
                    if item is None:
                        break
                    index, (entry, occ) = item
                    pending.append((index, entry, occ, pool.submit(load, entry, occ)))
                if not pending:
                    break
                index, entry, occ, future = pending.popleft()
                try:
                    result = future.result()
                    if result is not None:
                        self.queue.put(('result', result, None))
                except WindowsMemoryPressure:
                    pass
                except Exception as exc:
                    self.queue.put(('error', f'{occ.group} / {entry.sample} / {entry.target}', str(exc)))
                self.queue.put(('progress', index + 1, ''))
        self.queue.put(('done', None, None))

    def poll(self):
        results = []    # 届いた結果はまとめて渡す（1件ごとに全タブの一覧を作り直さない）
        done = False
        try:
            while True:
                kind, a, b = self.queue.get_nowait()
                if kind == 'progress':
                    if a is not None:
                        self._load_done = self._batch_start + a
                    if b:
                        self._load_detail = b
                elif kind == 'result':
                    results.append(a)
                elif kind == 'error':
                    self._errors.append(f'{a}: {b}')
                elif kind == 'done':
                    done = True
                    break
        except queue.Empty:
            pass
        if results and not self.memory_pause.is_set():
            # 行はキャッシュにあり、ここで持つのは一覧の情報だけなので件数の上限は無い
            self.app.add_datasets(results)
            self.update_pending_count()
            for result in results:
                if getattr(self, 'cache_index', None) is not None:
                    self.cache_index.refresh(result.entry, result.occurrence)   # 書き換わった一覧ファイル
                self.update_candidate(result.entry.key)
        if done:
            dispatched = 0 if self.memory_pause.is_set() else self._load_done - self._batch_start
            # 読み残した分は予定の先頭へ、元の順番のまま戻す
            for index, (ident, (entry, occurrence)) in enumerate(list(self.batch_jobs.items())[dispatched:]):
                self.enqueue(ident, entry, occurrence, index)
            self.batch_jobs.clear()
            self._load_detail = ''
            self.start_batch()
            return
        self.status.set(self.progress_text())
        self.after(100, self.poll)

    def progress_text(self):
        """「45%（900 / 2,000 target）残り 約3分・14:32ごろ終了 ｜ 読み込み中の target」"""
        done = self._load_done
        total = self._batch_start + len(self.batch_jobs) + len(self.pending_jobs)
        self.progress.configure(maximum=max(total, 1), value=done)
        text = f'{done / total:.0%}（{done:,} / {total:,} target）' if total else ''
        text += estimate_remaining(time.monotonic() - self._load_started, done, total, datetime.now())
        detail = getattr(self, '_load_detail', '')
        return f'{text} ｜ {detail}' if detail else text

    def finish(self, errors):
        self._errors = []
        self.worker = None
        self.update_pending_count()
        self.offline_button.state(['!disabled'])
        self.cancel_button.configure(state='disabled')
        minutes, seconds = divmod(round(time.monotonic() - self._load_started), 60)
        took = f'{minutes}分{seconds}秒' if minutes else f'{seconds}秒'
        self._load_detail = ''
        self.status.set(self.load_pause or (f'中止しました（{took}）' if self.cancel_flag.is_set()
                        else f'読み込み完了（{len(self.app.datasets):,} target 読込済み・所要 {took}）'))
        if self.load_pause:
            available = available_windows_memory()
            hint = ''
            if self.memory_pause.is_set():
                if available is not None:
                    hint = f'現在の空きメモリは {available / 1024**3:.2f} GiB です。\n'
                hint += '不要なアプリを閉じて空きメモリを2 GiB以上にしてください。\n'
            messagebox.showwarning('読み込みを一時停止しました', self.load_pause + '\n' + hint +
                                   '予定は残っています。「③ 予定を読み込む」で再開できます。', parent=self)
        if errors:
            messagebox.showerror('読み込みエラー', '\n'.join(errors[:20]), parent=self)

    # ---------- 読み込み済み ----------
    def show_dataset(self, ident, result: src.LoadResult):
        source = ('キャッシュのみ' if result.offline
                  else f'サーバー {result.files_read} / キャッシュ {result.files_cached}')
        notes = []
        if result.skipped:
            notes.append(f'LAP Tableなし {len(result.skipped)}')
        if result.errors:
            notes.append(f'読込エラー {len(result.errors)}')
        if result.old_cache:
            notes.append('古いキャッシュ（q値なし）')
        if result.offline and result.occurrence.tdms is not None and result.files_total < result.occurrence.tdms:
            notes.append(f'一覧では {result.occurrence.tdms} 件（キャッシュ未更新）')
        if not result.offline and result.files_read + result.files_cached < result.files_total:
            notes.append('途中で中止')
        values = (result.occurrence.group, result.entry.experiment, result.entry.sample, result.entry.target,
                  f'{result.files_total:,}', f'{result.rows:,}', f'{result.missing:,}', source, '、'.join(notes))
        tags = ('warn',) if notes else ()
        if self.loaded.exists(ident):
            self.loaded.item(ident, values=values, tags=tags)
        else:
            self.loaded.insert('', 'end', iid=ident, values=values, tags=tags)

    def remove_selected(self):
        self.app.remove_datasets(self.loaded.selection())

    def remove_all(self):
        self.app.remove_datasets(self.loaded.get_children())


class PlotPanel(ttk.Frame):
    """読み込み済みデータを選んで描画する。複数選択すると同じ軸・同じビンで比較する。"""

    def __init__(self, parent, app):
        super().__init__(parent, padding=10)
        self.app = app
        self.idents: list[str] = []          # Listbox の並び順に対応
        self.frames = FrameMemo(PLOT_COLUMNS)    # 選んでいる target の、描画に使う3列だけ
        self.kind = tk.StringVar(value='violin')
        self.exclude = tk.BooleanVar(value=True)
        self.iqr_k = tk.DoubleVar(value=plots.OUTLIER_IQR_K)
        self.per_position = tk.BooleanVar(value=False)
        self.bin_width = tk.DoubleVar(value=plots.BIN_WIDTH)
        self.scheme = tk.StringVar(value=next(iter(plots.POSITION_COLOR_SCHEMES)))
        self.y_mode = tk.StringVar(value='auto')     # auto / fit / manual
        self.y_min = tk.DoubleVar(value=-0.25)
        self.y_max = tk.DoubleVar(value=1.25)
        self.pinned: str | None = None       # 基準として固定したデータ（常に比較の1番目＝島の一番左）
        self._job = None
        self.build()

    def build(self):
        left = ttk.Frame(self, width=340)
        left.pack(side='left', fill='y')
        left.pack_propagate(False)

        box = ttk.Labelframe(left, text='データ（Ctrl / Shift で複数選択、★基準と比較）', padding=6)
        box.pack(fill='both', expand=True)
        self.listbox = tk.Listbox(box, selectmode='extended', exportselection=False, height=4,
                                  activestyle='none', relief='flat', borderwidth=0, highlightthickness=1,
                                  highlightbackground=ui_theme.BORDER)
        self.listbox.pack(fill='both', expand=True)
        self.listbox.bind('<<ListboxSelect>>', lambda e: (self.color_selection(), self.schedule_draw()))
        self.listbox.bind('<Double-Button-1>', self.toggle_pin_at)
        row = ttk.Frame(box)
        row.pack(fill='x', pady=(6, 0))
        ttk.Button(row, text='すべて選択', command=self.select_all).pack(side='left')
        self.pin_button = ttk.Button(row, text='★ 選択行を基準に固定', command=self.toggle_pin)
        self.pin_button.pack(side='left', padx=6)
        ttk.Label(box, text='基準は常に比較に入り、1番目（島の一番左）になります。ダブルクリックでも固定／解除',
                  style='Muted.TLabel', wraplength=320).pack(anchor='w', pady=(4, 0))

        kinds = ttk.Labelframe(left, text='グラフの種類', padding=6)
        kinds.pack(fill='x', pady=(8, 0))
        for index, (title, kind) in enumerate(plots.PLOTS.items()):
            ttk.Radiobutton(kinds, text=title, value=kind, variable=self.kind,
                            command=self.schedule_draw).grid(row=index % 4, column=index // 4, sticky='w', padx=(0, 6))

        colors = ttk.Labelframe(left, text='位置の色（箱ひげ・バイオリン・ヒストグラム）', padding=6)
        colors.pack(fill='x', pady=(8, 0))
        combo = ttk.Combobox(colors, textvariable=self.scheme, state='readonly',
                             values=list(plots.POSITION_COLOR_SCHEMES))
        combo.pack(fill='x')
        combo.bind('<<ComboboxSelected>>', lambda e: self.schedule_draw())
        ttk.Label(colors, text='複数データの比較ではデータごとの色になります', style='Muted.TLabel').pack(anchor='w')

        options = ttk.Labelframe(left, text='外れ値・ビン', padding=6)
        options.pack(fill='x', pady=(8, 0))
        ttk.Checkbutton(options, text='外れ値を除外する（IQR基準）', variable=self.exclude,
                        command=self.schedule_draw).grid(row=0, column=0, columnspan=2, sticky='w')
        ttk.Label(options, text='IQR の倍率 k').grid(row=1, column=0, sticky='w', pady=(4, 0))
        ttk.Spinbox(options, from_=1, to=20, increment=0.5, width=7, textvariable=self.iqr_k,
                    command=self.schedule_draw).grid(row=1, column=1, sticky='w', pady=(4, 0))
        ttk.Checkbutton(options, text='位置（MS_IDX）ごとに判定する', variable=self.per_position,
                        command=self.schedule_draw).grid(row=2, column=0, columnspan=2, sticky='w', pady=(4, 0))
        ttk.Label(options, text='ビン幅').grid(row=3, column=0, sticky='w', pady=(4, 0))
        ttk.Spinbox(options, from_=0.005, to=0.2, increment=0.005, width=7, textvariable=self.bin_width,
                    command=self.schedule_draw).grid(row=3, column=1, sticky='w', pady=(4, 0))

        yaxis = ttk.Labelframe(left, text='縦軸の範囲（Relative Averaged Data）', padding=6)
        yaxis.pack(fill='x', pady=(8, 0))
        for column, (text, mode) in enumerate((('自動（全データ）', 'auto'), ('色の範囲に合わせる', 'fit'), ('手動', 'manual'))):
            ttk.Radiobutton(yaxis, text=text, value=mode, variable=self.y_mode,
                            command=self.schedule_draw).grid(row=0, column=column, sticky='w', padx=(0, 6))
        limits = ttk.Frame(yaxis)
        limits.grid(row=1, column=0, columnspan=3, sticky='w', pady=(4, 0))
        for text, var in (('下限', self.y_min), ('上限', self.y_max)):
            ttk.Label(limits, text=text).pack(side='left')
            spin = ttk.Spinbox(limits, from_=-10, to=10, increment=0.05, width=6, textvariable=var,
                               command=self.manual_y_changed)
            spin.pack(side='left', padx=(4, 8))
            spin.bind('<Return>', lambda e: self.manual_y_changed())
        ttk.Button(limits, text='表示中の範囲', command=self.capture_y).pack(side='left')

        # 画面が低くても描画・保存ボタンが隠れないよう、下端に固定してデータ一覧の側を縮める
        ttk.Label(left, text=f'保存先: {OUTPUT_DIR}', style='Muted.TLabel', wraplength=330)             .pack(side='bottom', anchor='w', pady=(4, 0), before=box)
        buttons = ttk.Frame(left)
        buttons.pack(side='bottom', fill='x', pady=(8, 0), before=box)
        ttk.Button(buttons, text='描画', style='Execute.TButton', command=self.draw).pack(side='left')
        ttk.Button(buttons, text='選択データの図・CSVを一式保存', command=self.save_outputs).pack(side='left', padx=6)

        right = ttk.Frame(self)
        right.pack(side='left', fill='both', expand=True, padx=(10, 0))
        self.figure = Figure(figsize=(10, 6), facecolor='white')
        self.canvas = FigureCanvasTkAgg(self.figure, master=right)
        toolbar = NavigationToolbar2Tk(self.canvas, right, pack_toolbar=False)
        toolbar.update()
        toolbar.pack(side='top', fill='x')
        self.canvas.get_tk_widget().pack(fill='both', expand=True)
        self.info = tk.Text(right, height=4, wrap='word')
        ui_theme.style_text(self.info)
        self.info.pack(fill='x', pady=(6, 0))
        self.message('「読み込み」タブでデータを読み込み、左の一覧から選んでください。')

    def message(self, text):
        self.info.configure(state='normal')
        self.info.delete('1.0', 'end')
        self.info.insert('1.0', text)
        self.info.configure(state='disabled')

    # ---------- データ一覧 ----------
    def labels(self):
        """凡例用の名前。同じサンプル / target が複数の共有から読まれていれば共有名も付ける"""
        results = [self.app.datasets[i] for i in self.idents]
        names = [f'{r.entry.sample} / {r.entry.target}' for r in results]
        return [f'{n} [{r.occurrence.group}]' if names.count(n) > 1 else n for n, r in zip(names, results)]

    def refresh_list(self):
        selected = {self.idents[i] for i in self.listbox.curselection()}
        self.idents = [i for i in self.app.datasets if self.app.datasets[i].rows]
        if self.pinned not in self.idents:
            self.pinned = None
        self.listbox.delete(0, 'end')
        for index, (ident, label) in enumerate(zip(self.idents, self.labels())):
            self.listbox.insert('end', f'★ {label}' if ident == self.pinned else label)
            if ident in selected:
                self.listbox.selection_set(index)
        if not self.listbox.curselection() and self.idents:
            self.listbox.selection_set(0)
        self.color_selection()

    def select_all(self):
        self.listbox.selection_set(0, 'end')
        self.color_selection()
        self.schedule_draw()

    def toggle_pin(self):
        """選択中の行（複数なら一番上）を基準に固定。すでに基準の行なら解除"""
        selected = self.listbox.curselection()
        if not selected:
            if self.pinned:
                self.pinned = None
                self.refresh_list()
                self.schedule_draw()
            return
        self._set_pin(self.idents[selected[0]])

    def toggle_pin_at(self, event):
        index = self.listbox.nearest(event.y)
        if 0 <= index < len(self.idents):
            self._set_pin(self.idents[index])

    def _set_pin(self, ident):
        self.pinned = None if ident == self.pinned else ident
        self.refresh_list()
        self.schedule_draw()

    def chosen_indices(self):
        """作図に使う行の並び。基準があれば先頭に置き、残りは一覧の上から順"""
        selected = list(self.listbox.curselection())
        if self.pinned is None:
            return selected
        pin = self.idents.index(self.pinned)
        return [pin] + [i for i in selected if i != pin]

    def color_selection(self):
        """複数比較時は、使う行を図のデータ色（凡例・島の短冊と同じ順・同じ色）で塗る。
        基準の行は選択していなくても比較に入るので、選択外でも色を付ける"""
        chosen = self.chosen_indices()
        multi = len(chosen) > 1
        rank = {index: k for k, index in enumerate(chosen)}
        pin = self.idents.index(self.pinned) if self.pinned else None
        for index in range(self.listbox.size()):
            color = plots.DATASET_COLORS[rank[index] % len(plots.DATASET_COLORS)] if multi and index in rank else ''
            self.listbox.itemconfigure(index, selectbackground=color, selectforeground='white' if color else '')
            if index == pin:
                self.listbox.itemconfigure(index, background=color or plots.DATASET_COLORS[0], foreground='white')
            else:
                self.listbox.itemconfigure(index, background='', foreground='')
        self.pin_button.configure(text='★ 基準の固定を解除' if self.pinned and (
            not self.listbox.curselection() or self.listbox.curselection()[0] == pin) else '★ 選択行を基準に固定')

    # ---------- 描画 ----------
    def schedule_draw(self):
        if self._job:
            self.after_cancel(self._job)
        self._job = self.after(250, self.draw)

    def value_range(self):
        mode = self.y_mode.get()
        return (float(self.y_min.get()), float(self.y_max.get())) if mode == 'manual' else mode

    def manual_y_changed(self):
        self.y_mode.set('manual')
        self.schedule_draw()

    def capture_y(self):
        """いま表示中（ズーム後を含む）の縦軸範囲を手動の下限・上限に入れる"""
        axes = [ax for ax in self.figure.axes if ax.get_label() != '<colorbar>']
        if not axes:
            return
        lo, hi = axes[0].get_xlim() if self.kind.get() == 'histogram' else axes[0].get_ylim()
        self.y_min.set(round(lo, 3))
        self.y_max.set(round(hi, 3))
        self.manual_y_changed()

    def scheme_key(self):
        return plots.POSITION_COLOR_SCHEMES[self.scheme.get()]

    def selected_preps(self, full=False):
        """選んだデータの前処理。描画は使う3列だけ（覚えておく）、保存（full）は全列を読む"""
        labels = self.labels()
        k = float(self.iqr_k.get())
        preps = []
        chosen = [self.idents[index] for index in self.chosen_indices()]
        self.frames.keep(chosen)
        for index in self.chosen_indices():
            ident = self.idents[index]
            result = self.app.datasets[ident]
            data = result.read() if full else self.frames.get(ident, result)
            preps.append(plots.prepare(data, labels[index], exclude_outliers=self.exclude.get(), iqr_k=k,
                                       per_position=self.per_position.get(), experiment=result.entry.experiment,
                                       sample=result.entry.sample, target=result.entry.target,
                                       group=result.occurrence.group))
        return preps

    def draw(self):
        self._job = None
        if not self.chosen_indices():
            return
        try:
            preps = self.selected_preps()
            edges = plots.shared_bin_edges(preps, bin_width=float(self.bin_width.get()))
            plots.draw(self.kind.get(), preps, edges, figure=self.figure, scheme=self.scheme_key(),
                       value_range=self.value_range())
        except CACHE_ERRORS + (tk.TclError,) as exc:
            self.figure.clear()
            self.message(describe_error(exc))
        else:
            self.message('\n'.join(p.summary() for p in preps))
        self.canvas.draw_idle()

    def save_outputs(self):
        """選択データごとに heat_data/{日時}_{実験}_{サンプル}_{target}/ へ CSV と図を保存"""
        if not self.chosen_indices():
            messagebox.showinfo('保存', '保存するデータを選んでください。', parent=self)
            return
        stamp = datetime.now().strftime('%Y%m%d%H%M')
        bin_width = float(self.bin_width.get())
        self.configure(cursor='watch')
        self.update_idletasks()
        folders = []
        try:
            for prep in self.selected_preps(full=True):
                if prep.clean.empty:
                    continue
                edges = plots.shared_bin_edges([prep], bin_width=bin_width)
                folders.append(plots.save_outputs(prep, edges, OUTPUT_DIR, timestamp=stamp,
                                                  scheme=self.scheme_key(), value_range=self.value_range()))
        except CACHE_ERRORS as exc:
            messagebox.showerror('保存できませんでした', describe_error(exc).replace('描画', '保存'), parent=self)
        finally:
            self.configure(cursor='')
        if folders and messagebox.askyesno('保存しました', f'{len(folders)} 件を保存しました。\n\n'
                                           + '\n'.join(os.path.basename(f) for f in folders)
                                           + '\n\n保存先フォルダを開きますか？', parent=self):
            os.startfile(OUTPUT_DIR)


class AssemblyPanel(ttk.Frame):
    """アセンブリ結果（Assigned Base の文字列）を塩基ごとに色分けして表示する。
    1データ: 参照配列・カバレッジ・読みのパイルアップ。複数データ: 参照配列の比較"""

    DIRECTIONS = {'両方': 'both', '順方向 → のみ': asm.FORWARD, '逆方向 ← のみ': asm.REVERSE}
    Q_TEXT_COLORS = {'high': '#7fd88f', 'mid': '#f2c94c', 'low': '#ff7b72', 'none': ui_theme.DIM}

    def __init__(self, parent, app):
        super().__init__(parent, padding=10)
        self.app = app
        self.idents: list[str] = []
        self.frames = FrameMemo(make=asm.extract)    # 選んでいる target の切り分けた読みと参照配列
        self.sort = tk.StringVar(value=next(iter(asm.SORTS)))
        self.merge = tk.BooleanVar(value=True)
        self.direction = tk.StringVar(value='両方')
        self.min_length = tk.IntVar(value=1)
        self.max_rows = tk.IntVar(value=200)
        self.color = tk.StringVar(value=next(k for k, v in asm.COLOR_MODES.items() if v == 'base_q'))
        self.min_read_q = tk.DoubleVar(value=0.0)
        self.show_quality = tk.BooleanVar(value=True)
        self._job = None
        self._lines = []
        self.build()

    def build(self):
        left = ttk.Frame(self, width=320)
        left.pack(side='left', fill='y')
        left.pack_propagate(False)

        box = ttk.Labelframe(left, text='データ（1つ: パイルアップ／複数: 配列の比較）', padding=6)
        box.pack(fill='both', expand=True)
        self.listbox = tk.Listbox(box, selectmode='extended', exportselection=False, height=10,
                                  activestyle='none', relief='flat', borderwidth=0, highlightthickness=1,
                                  highlightbackground=ui_theme.BORDER)
        self.listbox.pack(fill='both', expand=True)
        self.listbox.bind('<<ListboxSelect>>', lambda e: self.schedule_draw())

        options = ttk.Labelframe(left, text='表示', padding=6)
        options.pack(fill='x', pady=(8, 0))
        ttk.Checkbutton(options, text='同じ区間・向きの読みを1行にまとめる', variable=self.merge,
                        command=self.schedule_draw).grid(row=0, column=0, columnspan=2, sticky='w')
        ttk.Label(options, text='並び順').grid(row=1, column=0, sticky='w', pady=(4, 0))
        combo = ttk.Combobox(options, textvariable=self.sort, state='readonly', values=list(asm.SORTS), width=22)
        combo.grid(row=1, column=1, sticky='w', pady=(4, 0))
        combo.bind('<<ComboboxSelected>>', lambda e: self.schedule_draw())
        ttk.Label(options, text='向き').grid(row=2, column=0, sticky='w', pady=(4, 0))
        combo = ttk.Combobox(options, textvariable=self.direction, state='readonly', values=list(self.DIRECTIONS),
                             width=22)
        combo.grid(row=2, column=1, sticky='w', pady=(4, 0))
        combo.bind('<<ComboboxSelected>>', lambda e: self.schedule_draw())
        ttk.Label(options, text='最小の長さ').grid(row=3, column=0, sticky='w', pady=(4, 0))
        ttk.Spinbox(options, from_=1, to=50, width=7, textvariable=self.min_length,
                    command=self.schedule_draw).grid(row=3, column=1, sticky='w', pady=(4, 0))
        ttk.Label(options, text='図の最大行数').grid(row=4, column=0, sticky='w', pady=(4, 0))
        ttk.Spinbox(options, from_=10, to=5000, increment=50, width=7, textvariable=self.max_rows,
                    command=self.schedule_draw).grid(row=4, column=1, sticky='w', pady=(4, 0))
        ttk.Label(options, text='マスの色').grid(row=5, column=0, sticky='w', pady=(4, 0))
        combo = ttk.Combobox(options, textvariable=self.color, state='readonly', values=list(asm.COLOR_MODES),
                             width=22)
        combo.grid(row=5, column=1, sticky='w', pady=(4, 0))
        combo.bind('<<ComboboxSelected>>', lambda e: self.schedule_draw())

        quality = ttk.Labelframe(left, text='q値（LCP Table の塩基ごとの Q）', padding=6)
        quality.pack(fill='x', pady=(8, 0))
        ttk.Label(quality, text='読みの平均Q の下限').grid(row=0, column=0, sticky='w')
        ttk.Spinbox(quality, from_=0, to=40, increment=1, width=7, textvariable=self.min_read_q,
                    command=self.schedule_draw).grid(row=0, column=1, sticky='w', padx=(6, 0))
        ttk.Checkbutton(quality, text='文字列に q値（Phred+33）の行を付ける', variable=self.show_quality,
                        command=self.schedule_draw).grid(row=1, column=0, columnspan=2, sticky='w', pady=(4, 0))

        legend = ttk.Labelframe(left, text='色の見方', padding=6)
        legend.pack(fill='x', pady=(8, 0))
        self.chips = chips = tk.Text(legend, height=4, wrap='word', font=(ui_theme.MONO, 11))
        ui_theme.style_text(chips)
        for kind, colors in ((asm.NUCLEOTIDE, asm.TEXT_COLORS), (asm.PEPTIDE, asm.AMINO_TEXT_COLORS)):
            for base in colors:
                chips.tag_configure(self.letter_tag(base, kind), foreground=asm.base_color(base, True, kind),
                                    font=(ui_theme.MONO, 11, 'bold'))
        for band in ('high', 'mid', 'low'):
            chips.tag_configure(f'q_{band}', foreground=self.Q_TEXT_COLORS[band], font=(ui_theme.MONO, 10, 'bold'))
        chips.tag_configure('muted', foreground=ui_theme.MUTED, font=(ui_theme.UI, 9))
        chips.pack(fill='x')
        self._legend_kind = None
        self.fill_legend(asm.NUCLEOTIDE)

        buttons = ttk.Frame(left)
        buttons.pack(fill='x', pady=(8, 0))
        ttk.Button(buttons, text='描画', style='Execute.TButton', command=self.draw).pack(side='left')
        ttk.Button(buttons, text='文字列をコピー', command=self.copy_text).pack(side='left', padx=6)
        ttk.Button(buttons, text='読みをCSV保存', command=self.save_csv).pack(side='left')

        right = ttk.Panedwindow(self, orient='vertical')
        right.pack(side='left', fill='both', expand=True, padx=(10, 0))
        upper = ttk.Frame(right)
        right.add(upper, weight=3)
        self.figure = Figure(figsize=(10, 6), facecolor='white')
        self.canvas = FigureCanvasTkAgg(self.figure, master=upper)
        toolbar = NavigationToolbar2Tk(self.canvas, upper, pack_toolbar=False)
        toolbar.update()
        toolbar.pack(side='top', fill='x')
        self.canvas.get_tk_widget().pack(fill='both', expand=True)

        lower = ttk.Labelframe(right, text='アセンブリ（文字列）', padding=4)
        right.add(lower, weight=2)
        frame = ttk.Frame(lower)
        frame.pack(fill='both', expand=True)
        self.text = tk.Text(frame, wrap='none', font=(ui_theme.MONO, 11), height=12)
        ui_theme.style_text(self.text)
        ys = ttk.Scrollbar(frame, orient='vertical', command=self.text.yview)
        xs = ttk.Scrollbar(frame, orient='horizontal', command=self.text.xview)
        self.text.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
        self.text.grid(row=0, column=0, sticky='nsew')
        ys.grid(row=0, column=1, sticky='ns')
        xs.grid(row=1, column=0, sticky='ew')
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        for kind, colors in ((asm.NUCLEOTIDE, asm.TEXT_COLORS), (asm.PEPTIDE, asm.AMINO_TEXT_COLORS)):
            for base, color in colors.items():
                self.text.tag_configure(self.letter_tag(base, kind), foreground=color,
                                        font=(ui_theme.MONO, 11, 'bold'))
        self.text.tag_configure('other', foreground='#cfcfcf', font=(ui_theme.MONO, 11, 'bold'))
        self.text.tag_configure('gap', foreground=ui_theme.DIM)
        self.text.tag_configure('head', foreground=ui_theme.MUTED)
        self.text.tag_configure('ref', background=ui_theme.mix(ui_theme.FIELD, '#ffffff', 0.08))
        self.text.tag_configure('ruler', foreground=ui_theme.DIM)
        self.text.tag_configure('fwd', foreground=ui_theme.TEXT)
        self.text.tag_configure('rev', foreground=ui_theme.MUTED)
        self.text.tag_configure('title', foreground=ACCENT, font=(ui_theme.UI_BOLD, 10))
        for band, color in self.Q_TEXT_COLORS.items():
            self.text.tag_configure(f'q_{band}', foreground=color)
        self.write_message('「読み込み」タブでデータを読み込み、左の一覧から選んでください。')

    @staticmethod
    def letter_tag(base, kind):
        """文字の色のタグ名（核酸の C とアミノ酸の C など、同じ文字でも色が違うので種類で分ける）"""
        return f'{kind}_{base}'

    def fill_legend(self, kind):
        """「色の見方」を核酸／ペプチドに合わせて書き直す"""
        if kind == self._legend_kind:
            return
        self._legend_kind = kind
        chips = self.chips
        chips.configure(state='normal', height=7 if kind == asm.PEPTIDE else 4)
        chips.delete('1.0', 'end')
        if kind == asm.PEPTIDE:
            for name, colors in asm.AMINO_GROUPS:
                for base in colors:
                    chips.insert('end', f'{base} ', self.letter_tag(base, kind))
                chips.insert('end', f'{name}\n', 'muted')
        else:
            for base in ('A', 'U', 'G', 'C', 'M', 'N', 'S', 'X', 'Z'):
                chips.insert('end', f' {base} ', self.letter_tag(base, kind))
            chips.insert('end', '\n A/U/G/C 以外は修飾塩基\n', 'muted')
        lo, hi = asm.Q_BANDS
        for band, text in (('high', f' Q≥{hi:.0f} '), ('mid', f' {lo:.0f}≤Q<{hi:.0f} '), ('low', f' Q<{lo:.0f} ')):
            chips.insert('end', text, f'q_{band}')
        chips.insert('end', '  ← q値の文字の色', 'muted')
        chips.configure(state='disabled')

    # ---------- データ一覧 ----------
    def refresh_list(self):
        selected = {self.idents[i] for i in self.listbox.curselection()}
        self.idents = [i for i in self.app.datasets if self.app.datasets[i].rows]
        self.listbox.delete(0, 'end')
        for index, ident in enumerate(self.idents):
            r = self.app.datasets[ident]
            self.listbox.insert('end', f'{r.entry.sample} / {r.entry.target}')
            if ident in selected:
                self.listbox.selection_set(index)
        if not self.listbox.curselection() and self.idents:
            self.listbox.selection_set(0)

    def selected_assemblies(self):
        direction = self.DIRECTIONS[self.direction.get()]
        min_length = max(int(self.min_length.get() or 1), 1)
        min_read_q = max(float(self.min_read_q.get() or 0), 0.0)
        out = []
        chosen = [self.idents[index] for index in self.listbox.curselection()]
        self.frames.keep(chosen)
        for ident in chosen:
            result = self.app.datasets[ident]
            label = f'{result.entry.sample} / {result.entry.target}'
            out.append(asm.build(None, label, result.entry.target, direction, min_length, min_read_q,
                                 getattr(result, 'list_kind', ''), extracted=self.frames.get(ident, result)))
        return out

    # ---------- 描画 ----------
    def schedule_draw(self):
        if self._job:
            self.after_cancel(self._job)
        self._job = self.after(250, self.draw)

    def draw(self):
        self._job = None
        if not self.listbox.curselection():
            return
        self.configure(cursor='watch')
        self.update_idletasks()
        try:
            assemblies = self.selected_assemblies()
            sort = asm.SORTS[self.sort.get()]
            kinds = {a.kind for a in assemblies}
            self.fill_legend(kinds.pop() if len(kinds) == 1 else asm.NUCLEOTIDE)
            if len(assemblies) == 1:
                asm.plot_pileup(assemblies[0], self.figure, sort=sort, merge=self.merge.get(),
                                max_rows=max(int(self.max_rows.get() or 200), 10),
                                color=asm.COLOR_MODES[self.color.get()])
            else:
                asm.plot_compare(assemblies, self.figure)
            self.write_alignment(assemblies, sort)
        except CACHE_ERRORS + (tk.TclError,) as exc:
            self.figure.clear()
            self.write_message(describe_error(exc))
        finally:
            self.configure(cursor='')
        self.canvas.draw_idle()

    def write_message(self, text):
        self.text.configure(state='normal')
        self.text.delete('1.0', 'end')
        self.text.insert('1.0', text)
        self.text.configure(state='disabled')

    def write_alignment(self, assemblies, sort):
        """文字列のアセンブリを、塩基ごとの色付きで書き出す（複数データは参照配列を並べたあとに順に）"""
        merge = self.merge.get()
        t = self.text
        t.configure(state='normal')
        t.delete('1.0', 'end')
        self._lines = []
        if len(assemblies) > 1:
            t.insert('end', '参照配列の比較\n', 'title')
            width = max(len(a.label) for a in assemblies)
            for a in assemblies:
                t.insert('end', f'{a.label:<{width}}  ', 'head')
                self.insert_bases(a.sequence, a.kind)
                t.insert('end', f'  {len(a.reads):,} 本\n', 'head')
                self._lines.append(f'{a.label:<{width}}  {a.sequence}')
            t.insert('end', '\n')
        for a in assemblies:
            t.insert('end', f'{a.summary()}\n', 'title')
            self._lines.append(a.summary())
            for line in asm.alignment_lines(a, sort=sort, merge=merge, show_quality=self.show_quality.get()):
                t.insert('end', f'{line.head:>8}  ', 'head')
                if line.kind == 'ruler':
                    t.insert('end', line.seq, 'ruler')
                elif line.kind == 'ref':
                    start = t.index('end-1c')
                    self.insert_bases(line.seq, a.kind)
                    t.tag_add('ref', start, 'end-1c')
                elif line.kind == 'qual':
                    self.insert_quality(line.seq, line.quals)
                else:
                    self.insert_bases(line.seq, a.kind)
                tail = line.tail
                tag = 'fwd' if tail.startswith(asm.FORWARD) else 'rev' if tail.startswith(asm.REVERSE) else 'head'
                t.insert('end', f'  {tail}\n' if tail else '\n', tag)
                self._lines.append(f'{line.head:>8}  {line.seq}  {tail}'.rstrip())
            t.insert('end', '\n')
            self._lines.append('')
        t.configure(state='disabled')

    def insert_bases(self, seq, kind=asm.NUCLEOTIDE):
        """同じ色の連続はまとめて1回で挿入する（数千行でも速く書けるように）"""
        t = self.text
        colors = asm.AMINO_TEXT_COLORS if kind == asm.PEPTIDE else asm.TEXT_COLORS
        run, run_tag = '', None
        for ch in seq:
            tag = 'gap' if ch == asm.GAP_CHAR else self.letter_tag(ch, kind) if ch in colors else 'other'
            if tag != run_tag and run:
                t.insert('end', run, run_tag)
                run = ''
            run, run_tag = run + ch, tag
        if run:
            t.insert('end', run, run_tag)

    def insert_quality(self, chars, quals):
        """q値の文字列を、Q の高・中・低で色分けして挿入する（同じ色の連続はまとめる）"""
        t = self.text
        run, run_tag = '', None
        for ch, q in zip(chars, quals):
            tag = f'q_{asm.q_band(q)}'
            if tag != run_tag and run:
                t.insert('end', run, run_tag)
                run = ''
            run, run_tag = run + ch, tag
        if run:
            t.insert('end', run, run_tag)

    # ---------- 出力 ----------
    def copy_text(self):
        if not self._lines:
            return
        self.clipboard_clear()
        self.clipboard_append('\n'.join(self._lines))

    def save_csv(self):
        try:
            assemblies = self.selected_assemblies() if self.listbox.curselection() else []
        except CACHE_ERRORS as exc:
            messagebox.showerror('保存できませんでした', describe_error(exc).replace('描画', '保存'), parent=self)
            return
        if not assemblies:
            messagebox.showinfo('保存', '保存するデータを選んでください。', parent=self)
            return
        stamp = datetime.now().strftime('%Y%m%d%H%M')
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        saved = []
        for a in assemblies:
            # 配列ごとの値・Q は位置の昇順（sequence と同じ並び）で空白区切り、q値文字列は Phred+33
            reads = a.reads.assign(
                values=[' '.join(f'{v:.4f}' for v in vals) for vals in a.reads['values']],
                quals=[' '.join(f'{q:.2f}' for q in qs) for qs in a.reads['quals']],
                ascii_q=[''.join(asm.q_char(q) for q in qs) for qs in a.reads['quals']])
            name = f'{stamp}_assembly_{plots._sanitize(a.label.replace(" / ", "_"))}.csv'
            reads.to_csv(OUTPUT_DIR / name, index=False, encoding='utf-8-sig')
            saved.append(name)
        if messagebox.askyesno('保存しました', '\n'.join(saved) + '\n\n保存先フォルダを開きますか？', parent=self):
            os.startfile(OUTPUT_DIR)


def active_groups(groups, names):
    """登録グループのうち評価に選んだもの（登録順）。選んだ同士で同じサンプルがあれば ValueError"""
    chosen = [(name, groups[name]) for name in groups if name in names]
    if not chosen:
        raise ValueError('評価するグループを一覧から選んでください。')
    try:
        return mod.validate_groups(chosen)
    except ValueError:
        raise ValueError('選んだグループに同じサンプルが入っています。組み合わせを選び直してください。') from None


def default_active_groups(groups, previous):
    """設定を適用したとき：前に選んでいたグループは残し、新しいグループは所属が重ならない限り選ぶ"""
    kept = [name for name in groups if name in previous]
    seen = {key for name in kept for key in groups[name]}
    for name, members in groups.items():
        if name not in previous and not seen.intersection(members):
            kept.append(name)
            seen.update(members)
    return [name for name in groups if name in kept]


class ModificationPanel(ttk.Frame):
    """修飾配列（基本配列_M_22 など）と未修飾配列の、修飾位置での行数から修飾率を出す。
    0% / 100% の決め方（補正）と信頼区間の出し方を切り替えて比べられる"""

    TABLE_COLUMNS = ('sample', 'sequence', 'site', 'n_mod', 'n_unmod', 'chunks', 'raw', 'rate', 'ci', 'note')
    TABLE_TITLES = ('サンプル', '配列', '修飾', '修飾 行', '未修飾 行', 'ファイル', '補正なし', '修飾率', '95%区間', '備考')

    def __init__(self, parent, app):
        super().__init__(parent, padding=10)
        self.app = app
        self.sample_keys: list[tuple] = []
        self.visible_sample_keys: list[tuple] = []
        self.selected_sample_keys: set[tuple] = set()
        self.sample_search = tk.StringVar()
        self.target_sequences: list[str] = []
        self.sites: list[mod.SiteCounts] = []
        self.table = None
        self.method = tk.StringVar(value=next(iter(mod.METHODS)))
        self.ci = tk.StringVar(value=next(iter(mod.CI_METHODS)))
        self.zero = tk.StringVar()
        self.full = tk.StringVar()
        self.min_q = tk.DoubleVar(value=0.0)
        self.group_mode = tk.BooleanVar(value=False)
        self.sample_groups = {}         # 登録した全グループ（所属の重なりも可）
        self.active_group_names = []    # そのうち評価に使うグループ（主画面の一覧で選ぶ）
        self.group_aggregation = tk.StringVar(value=next(iter(mod.GROUP_METHODS)))
        self.display_sites = []
        self._job = None
        self._dirty = True      # 読み込み済みデータか Q の下限が変わったら数え直す
        self._counting = False  # 裏で数えている間（行はキャッシュから読むので、初回は時間がかかる）
        self._tabulating = False   # 裏で率の表を作っている間（グループ別は数千位置で数秒かかる）
        self._retabulate = False   # 作っている間に条件が変わった。終わったら作り直す
        self._tabulation = 0       # 古い条件で作り終えた表を捨てるための番号
        self._site_cache = mod.SiteCache()    # 読み込みが増えても、数え済みのデータは数え直さない
        self._pending = False   # タブが隠れている間に頼まれた描画（表示したときに行う）
        self.bind('<Map>', lambda e: self._pending and e.widget is self and self.schedule_draw())
        self.build()

    def build(self):
        sidebar = ttk.Frame(self, width=350)
        sidebar.pack(side='left', fill='y')
        sidebar.pack_propagate(False)
        scroll_canvas = tk.Canvas(sidebar, width=330, highlightthickness=0, background=ui_theme.BG)
        scrollbar = ttk.Scrollbar(sidebar, orient='vertical', command=scroll_canvas.yview)
        scroll_canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side='right', fill='y')
        scroll_canvas.pack(side='left', fill='both', expand=True)
        left = ttk.Frame(scroll_canvas)
        window = scroll_canvas.create_window((0, 0), window=left, anchor='nw')
        left.bind('<Configure>', lambda e: scroll_canvas.configure(scrollregion=scroll_canvas.bbox('all')))
        scroll_canvas.bind('<Configure>', lambda e: scroll_canvas.itemconfigure(window, width=e.width))

        box = ttk.Labelframe(left, text='サンプル（Ctrl / Shift で複数選択）', padding=6)
        box.pack(fill='both', expand=True)
        ttk.Label(box, text='実験名・サンプル名で検索（空白区切りで AND）').pack(anchor='w')
        search = ttk.Frame(box)
        search.pack(fill='x', pady=(2, 4))
        ttk.Entry(search, textvariable=self.sample_search).pack(side='left', fill='x', expand=True)
        ttk.Button(search, text='クリア', command=lambda: self.sample_search.set('')).pack(side='left', padx=(4, 0))
        self.sample_search.trace_add('write', lambda *args: self.filter_samples())
        buttons = ttk.Frame(box)
        buttons.pack(fill='x', pady=(0, 4))
        ttk.Button(buttons, text='検索結果を選択', command=self.select_search_results).pack(side='left')
        ttk.Button(buttons, text='選択を解除', command=self.clear_sample_selection).pack(side='left', padx=(4, 0))
        self.listbox = tk.Listbox(box, selectmode='extended', exportselection=False, height=8,
                                  activestyle='none', relief='flat', borderwidth=0, highlightthickness=1,
                                  highlightbackground=ui_theme.BORDER)
        self.listbox.pack(fill='both', expand=True)
        self.listbox.bind('<<ListboxSelect>>', self.sample_selection_changed)
        ttk.Label(box, style='Muted.TLabel', wraplength=310,
                  text='基本配列と、修飾配列（基本配列_M_22 など）を同じサンプルで読み込むと表示されます。'
                       '読み込みタブの「同じ配列グループを選択」が便利です。').pack(anchor='w', pady=(4, 0))

        grouping = ttk.Labelframe(left, text='サンプルのグループ化', padding=6)
        grouping.pack(fill='x', pady=(8, 0))
        ttk.Checkbutton(grouping, text='グループ別に修飾率を評価', variable=self.group_mode,
                        command=self.schedule_draw).pack(anchor='w')
        ttk.Button(grouping, text='グループ名・所属を設定 / 保存・読込', command=self.choose_groups).pack(fill='x')
        ttk.Label(grouping, text='評価するグループ（Ctrl / Shift で組み合わせを選択）').pack(anchor='w', pady=(4, 0))
        self.group_listbox = tk.Listbox(grouping, selectmode='extended', exportselection=False, height=4,
                                        activestyle='none', relief='flat', borderwidth=0, highlightthickness=1,
                                        highlightbackground=ui_theme.BORDER)
        self.group_listbox.pack(fill='x')
        self.group_listbox.bind('<<ListboxSelect>>', lambda e: self.group_selection_changed())
        self.group_summary = ttk.Label(grouping, text='グループ未設定', wraplength=300)
        self.group_summary.pack(fill='x', pady=3)
        aggregate = ttk.Combobox(grouping, textvariable=self.group_aggregation, values=list(mod.GROUP_METHODS), state='readonly', width=30)
        aggregate.pack(fill='x')
        aggregate.bind('<<ComboboxSelected>>', lambda e: self.schedule_draw())
        ttk.Label(grouping, text='登録した全所属サンプルで評価します（上の選択はグループ作成用）。\n'
                  'グループの95%区間はサンプル単位。対照のばらつきは含みません。', wraplength=300,
                  style='Muted.TLabel').pack(fill='x', pady=3)

        targets = ttk.Labelframe(left, text='ターゲット（Ctrl / Shift で複数選択）', padding=6)
        targets.pack(fill='x', pady=(8, 0))
        target_buttons = ttk.Frame(targets)
        target_buttons.pack(fill='x', pady=(0, 4))
        ttk.Button(target_buttons, text='すべて選択',
                   command=lambda: self.select_targets(True)).pack(side='left')
        ttk.Button(target_buttons, text='選択を解除',
                   command=lambda: self.select_targets(False)).pack(side='left', padx=(4, 0))
        target_frame = ttk.Frame(targets)
        target_frame.pack(fill='x')
        self.target_listbox = tk.Listbox(target_frame, selectmode='extended', exportselection=False,
                                        height=4, activestyle='none', relief='flat', borderwidth=0,
                                        highlightthickness=1, highlightbackground=ui_theme.BORDER)
        target_scroll = ttk.Scrollbar(target_frame, orient='vertical', command=self.target_listbox.yview)
        self.target_listbox.configure(yscrollcommand=target_scroll.set)
        self.target_listbox.pack(side='left', fill='x', expand=True)
        target_scroll.pack(side='right', fill='y')
        self.target_listbox.bind('<<ListboxSelect>>', lambda e: self.schedule_draw())

        scale = ttk.Labelframe(left, text='0% と 100% の決め方', padding=6)
        scale.pack(fill='x', pady=(8, 0))
        for title in mod.METHODS:
            ttk.Radiobutton(scale, text=title, value=title, variable=self.method,
                            command=self.update_controls).pack(anchor='w')
        grid = ttk.Frame(scale)
        grid.pack(fill='x', pady=(4, 0))
        ttk.Label(grid, text='0% 対照').grid(row=0, column=0, sticky='w')
        self.zero_combo = ttk.Combobox(grid, textvariable=self.zero, state='readonly', width=28)
        self.zero_combo.grid(row=0, column=1, sticky='w', padx=(6, 0))
        ttk.Label(grid, text='100% 対照').grid(row=1, column=0, sticky='w', pady=(4, 0))
        self.full_combo = ttk.Combobox(grid, textvariable=self.full, state='readonly', width=28)
        self.full_combo.grid(row=1, column=1, sticky='w', padx=(6, 0), pady=(4, 0))
        for combo in (self.zero_combo, self.full_combo):
            combo.bind('<<ComboboxSelected>>', lambda e: self.schedule_draw())
        ttk.Label(scale, style='Muted.TLabel', wraplength=310,
                  text='対照は同じ配列・同じ修飾のある読み込み済みサンプルから選びます'
                       '（未修飾の合成配列＝0%、全修飾の合成配列＝100% など）。').pack(anchor='w', pady=(4, 0))

        options = ttk.Labelframe(left, text='集計', padding=6)
        options.pack(fill='x', pady=(8, 0))
        ttk.Label(options, text='信頼区間').grid(row=0, column=0, sticky='w')
        combo = ttk.Combobox(options, textvariable=self.ci, state='readonly', values=list(mod.CI_METHODS), width=30)
        self.ci_combo = combo
        combo.grid(row=0, column=1, sticky='w', padx=(6, 0))
        combo.bind('<<ComboboxSelected>>', lambda e: self.schedule_draw())
        ttk.Label(options, text='修飾位置の Q 下限').grid(row=1, column=0, sticky='w', pady=(4, 0))
        ttk.Spinbox(options, from_=0, to=40, increment=1, width=7, textvariable=self.min_q,
                    command=self.recount).grid(row=1, column=1, sticky='w', padx=(6, 0), pady=(4, 0))
        ttk.Label(options, style='Muted.TLabel', wraplength=310,
                  text='0 で絞らない。q値の無い古いキャッシュには効きません。').grid(
            row=2, column=0, columnspan=2, sticky='w', pady=(4, 0))

        buttons = ttk.Frame(left)
        buttons.pack(fill='x', pady=(8, 0))
        ttk.Button(buttons, text='計算', style='Execute.TButton', command=self.draw).pack(side='left')
        ttk.Button(buttons, text='表をCSV保存', command=self.save_csv).pack(side='left', padx=6)
        ttk.Button(left, text='サンプル別の修飾率をCSV保存…',
                   command=self.save_sample_matrix_csv).pack(anchor='w', pady=(6, 0))
        ttk.Button(left, text='ファイル別の修飾率をCSV保存…',
                   command=lambda: self.save_sample_matrix_csv(by_file=True)).pack(anchor='w', pady=(6, 0))
        ttk.Button(left, text='群間比較表をCSV保存…',
                   command=self.save_group_comparison_csv).pack(anchor='w', pady=(6, 0))
        ttk.Label(left, style='Muted.TLabel', wraplength=310,
                  text='登録した2グループを修飾部位ごとに比べます（各サンプルの修飾率を1点とし、'
                       'Welch t・Mann-Whitney の p値と BH 補正の q値）。各サンプルのシグナル総数も並べます。'
                  ).pack(anchor='w', pady=(4, 0))

        right = ttk.Panedwindow(self, orient='vertical')
        right.pack(side='left', fill='both', expand=True, padx=(10, 0))
        upper = ttk.Frame(right)
        right.add(upper, weight=3)
        self.figure = Figure(figsize=(10, 6), facecolor='white')
        self.canvas = FigureCanvasTkAgg(self.figure, master=upper)
        toolbar = NavigationToolbar2Tk(self.canvas, upper, pack_toolbar=False)
        toolbar.update()
        toolbar.pack(side='top', fill='x')
        self.canvas.get_tk_widget().pack(fill='both', expand=True)

        lower = ttk.Labelframe(right, text='修飾率（行を選ぶと、その修飾位置の値の分布を下段に表示）', padding=4)
        right.add(lower, weight=1)
        frame = ttk.Frame(lower)
        frame.pack(fill='both', expand=True)
        self.tree = ttk.Treeview(frame, columns=self.TABLE_COLUMNS, show='headings', selectmode='browse', height=8)
        widths = dict(sample=180, sequence=160, site=80, n_mod=80, n_unmod=80, chunks=70, raw=80, rate=80,
                      ci=130, note=320)
        for column, title in zip(self.TABLE_COLUMNS, self.TABLE_TITLES):
            numeric = column in ('n_mod', 'n_unmod', 'chunks', 'raw', 'rate')
            self.tree.heading(column, text=title, anchor='e' if numeric else 'w')
            self.tree.column(column, width=widths[column], anchor='e' if numeric else 'w', stretch=column == 'note')
        self.tree.tag_configure('warn', background=ui_theme.row('warning', 0.2))
        self.tree.bind('<<TreeviewSelect>>', lambda e: self.render())
        ys = ttk.Scrollbar(frame, orient='vertical', command=self.tree.yview)
        self.tree.configure(yscrollcommand=ys.set)
        self.tree.pack(side='left', fill='both', expand=True)
        ys.pack(side='left', fill='y')
        self.update_controls()

    # ---------- データ ----------
    def choose_groups(self):
        from modification_groups import edit_groups
        self.remember_sample_selection()
        def apply(groups):
            self.sample_groups = groups
            self.active_group_names = default_active_groups(groups, self.active_group_names)
            self.group_mode.set(True)
            self.fill_group_list()
            self.schedule_draw()
        edit_groups(self, self.sample_keys, self.sample_groups, self.selected_sample_keys, apply)

    def fill_group_list(self):
        """登録グループは名前とサンプル数だけ並べる（所属の一覧は設定画面で見る）"""
        self.group_listbox.delete(0, 'end')
        for i, (name, members) in enumerate(self.sample_groups.items()):
            self.group_listbox.insert('end', f'{name}（{len(members)}サンプル）')
            if name in self.active_group_names:
                self.group_listbox.selection_set(i)
        self.group_listbox.configure(height=min(max(len(self.sample_groups), 2), 6))
        self.update_group_summary()

    def group_selection_changed(self):
        names = list(self.sample_groups)
        self.active_group_names = [names[i] for i in self.group_listbox.curselection()]
        self.update_group_summary()
        self.schedule_draw()

    def update_group_summary(self):
        if not self.sample_groups:
            text = 'グループ未設定'
        else:
            try:
                chosen = active_groups(self.sample_groups, self.active_group_names)
                text = f'評価：{len(chosen)}グループ・{sum(map(len, chosen.values()))}サンプル'
            except ValueError as exc:
                text = str(exc)
        self.group_summary.configure(text=text)

    def group_message(self):
        """グループ別に評価できないときの案内（評価できるなら空）"""
        if not self.sample_groups:
            return 'グループ未設定です。\n「グループ名・所属を設定」でサンプルを登録してください。'
        try:
            active_groups(self.sample_groups, self.active_group_names)
        except ValueError as exc:
            return str(exc)
        return ''

    def datasets(self):
        return [mod.dataset_from(r) for r in self.app.datasets.values() if r.rows]

    def refresh_list(self):
        """読み込み済みデータが変わったら呼ばれる（数え直しは描画時にまとめて行う）"""
        self._dirty = True
        old = set(self.sample_keys)
        old_targets = set(self.target_sequences)
        selected_targets = {self.target_sequences[i] for i in self.target_listbox.curselection()}
        self.target_sequences = sorted({site[0] for d in self.datasets()
                                        if (site := mod.parse_site(d.target))}, key=str.casefold)
        self.target_listbox.delete(0, 'end')
        for index, sequence in enumerate(self.target_sequences):
            self.target_listbox.insert('end', sequence)
            if sequence in selected_targets or sequence not in old_targets:
                self.target_listbox.selection_set(index)
        self.remember_sample_selection()
        keys = {(d.experiment, d.sample) for d in self.datasets() if mod.parse_site(d.target)}
        self.sample_keys = sorted(keys, key=lambda k: (k[0].casefold(), k[1].casefold()))
        self.selected_sample_keys.intersection_update(keys)
        self.selected_sample_keys.update(keys - old)
        self.visible_sample_keys = []
        self.listbox.delete(0, 'end')
        self.filter_samples()
        labels = [mod.sample_label(k) for k in self.sample_keys]
        for combo, var in ((self.zero_combo, self.zero), (self.full_combo, self.full)):
            combo.configure(values=labels)
            if var.get() not in labels:
                var.set('')
        self.schedule_draw()

    def remember_sample_selection(self):
        self.selected_sample_keys.difference_update(self.visible_sample_keys)
        self.selected_sample_keys.update(self.visible_sample_keys[i] for i in self.listbox.curselection())

    def sample_selection_changed(self, event=None):
        self.remember_sample_selection()
        self.schedule_draw()

    def filter_samples(self):
        self.remember_sample_selection()
        terms = self.sample_search.get().casefold().split()
        self.visible_sample_keys = [key for key in self.sample_keys
                                    if all(term in mod.sample_label(key).casefold() for term in terms)]
        self.listbox.delete(0, 'end')
        for index, key in enumerate(self.visible_sample_keys):
            self.listbox.insert('end', mod.sample_label(key))
            if key in self.selected_sample_keys:
                self.listbox.selection_set(index)

    def select_search_results(self):
        self.selected_sample_keys = set(self.visible_sample_keys)
        self.listbox.selection_set(0, 'end')
        self.schedule_draw()

    def clear_sample_selection(self):
        self.selected_sample_keys.clear()
        self.listbox.selection_clear(0, 'end')
        self.schedule_draw()

    def update_controls(self):
        method = mod.METHODS[self.method.get()]
        self.zero_combo.configure(state='readonly' if method in ('zero', 'both') else 'disabled')
        self.full_combo.configure(state='readonly' if method == 'both' else 'disabled')
        self.schedule_draw()

    def select_targets(self, select):
        if select:
            self.target_listbox.selection_set(0, 'end')
        else:
            self.target_listbox.selection_clear(0, 'end')
        self.schedule_draw()

    def recount(self):
        self._dirty = True
        self.schedule_draw()

    def control_key(self, var):
        label = var.get()
        return next((k for k in self.sample_keys if mod.sample_label(k) == label), None)

    # ---------- 計算・描画 ----------
    def schedule_draw(self):
        if self._job:
            self.after_cancel(self._job)
        self._job = self.after(250, self.draw_if_visible)

    def draw_if_visible(self):
        """ほかのタブを見ている間（読み込み中など）は数え直さず、表示したときにまとめて行う"""
        self._job = None
        if not self.winfo_ismapped():
            self._pending = True
            return
        self.draw()

    def show_figure_message(self, text):
        self.figure.clear()
        self.figure.text(0.5, 0.5, text, ha='center', va='center', fontsize=11, color='#555555')
        self.canvas.draw_idle()

    def start_count(self):
        """修飾位置の行数を裏で数える。数え終わったら描画する（その間に読み込みが増えたら、続けて数え直す）"""
        if self._counting:
            return
        try:
            min_q = max(float(self.min_q.get() or 0), 0.0)
        except (ValueError, tk.TclError):
            min_q = 0.0
        datasets, cache, updates = self.datasets(), self._site_cache, queue.Queue()
        self._dirty = False
        self._counting = True
        self.show_figure_message('修飾率を数えています…')

        def work():
            try:
                sites = mod.collect_sites(datasets, min_q=min_q, cache=cache,
                                          progress=lambda done, total: updates.put(('progress', done, total)))
                updates.put(('done', sites))
            except Exception as exc:  # キャッシュが読めない等。画面に出す
                updates.put(('error', exc))

        def poll():
            if not self.winfo_exists():
                return
            item = None
            while not updates.empty():
                item = updates.get_nowait()
                if item[0] != 'progress':
                    break
            if item is None or item[0] == 'progress':
                if item is not None and item[2]:
                    self.show_figure_message(f'修飾率を数えています　{item[1]:,} / {item[2]:,} target\n'
                                             '（キャッシュから読むので、初めて数える target は時間がかかります）')
                self.after(200, poll)
                return
            self._counting = False
            if item[0] == 'error':
                self._dirty = True       # 次に描画する時に数え直す
                self.show_figure_message(describe_error(item[1]).replace('描画', '計算'))
                return
            self.sites = item[1]
            self.draw()

        threading.Thread(target=work, daemon=True).start()
        self.after(200, poll)

    def ready_to_save(self, title):
        """保存の前に最新の結果にする。数えている途中なら、終わってから保存してもらう"""
        if self._job:
            self.after_cancel(self._job)
        self.draw(wait=True)
        if self._counting:
            messagebox.showinfo(title, '修飾率を数えています。数え終わってから、もう一度保存してください。', parent=self)
            return False
        return True

    def draw(self, wait=False):
        """率の表を作って描く。表は裏で作る（画面を止めない）。wait=True なら作り終えるまで待つ（保存の前）"""
        self._job = None
        self._pending = False
        if self._dirty or self._counting:
            self.start_count()
            return
        if self._tabulating and not wait:
            self._retabulate = True     # いま作っている表が終わってから、今の条件で作り直す
            return
        method = mod.METHODS[self.method.get()]
        self.remember_sample_selection()
        chosen = set(self.selected_sample_keys)
        group = self.group_mode.get()
        self.ci_combo.configure(state='disabled' if group else 'readonly')
        self.tree.heading('sample', text='グループ' if group else 'サンプル')
        if group:
            try:
                chosen_groups = active_groups(self.sample_groups, self.active_group_names)
            except ValueError:
                chosen_groups = {}
        if group and not chosen_groups:
            self.display_sites = self.sites
            self.table = None
            self.tree.delete(*self.tree.get_children())
            self.render()
            return
        sites = self.sites
        zero, full = self.control_key(self.zero), self.control_key(self.full)
        targets = {self.target_sequences[i] for i in self.target_listbox.curselection()}
        if group:
            groups, aggregation = chosen_groups, mod.GROUP_METHODS[self.group_aggregation.get()]

            def compute():
                return mod.group_rate_table(sites, groups, method, zero=zero, full=full, aggregation=aggregation)
        else:
            # 選択中のサンプルと対照だけ計算する（全サンプル分のブートストラップは重い）
            ci, needed = mod.CI_METHODS[self.ci.get()], chosen | {zero, full}

            def compute():
                return mod.rate_table([s for s in sites if s.sample_key in needed], method,
                                      zero=zero, full=full, ci=ci), sites

        def finish(table, display_sites):
            keep = [(group or (e, s) in chosen) and sequence in targets
                    for e, s, sequence in zip(table['experiment'], table['sample'], table['sequence'])]
            self.display_sites = display_sites
            self.table = table[keep].reset_index(drop=True)
            self.fill_tree()
            self.render()

        self._tabulation = getattr(self, '_tabulation', 0) + 1
        if wait:
            finish(*compute())
            return
        token, out = self._tabulation, queue.Queue()
        self._tabulating = True
        if group:
            self.show_figure_message('グループ別に集計しています…')

        def work():
            try:
                out.put(('done', compute()))
            except Exception as exc:  # 画面に出す
                out.put(('error', exc))

        def poll():
            if not self.winfo_exists():
                return
            if out.empty():
                self.after(100, poll)
                return
            kind, value = out.get_nowait()
            self._tabulating = False
            if self._retabulate:
                self._retabulate = False
                self.draw()
            elif token != self._tabulation:
                return                  # 保存の前に、待って作り直した表がある
            elif kind == 'error':
                self.show_figure_message(describe_error(value).replace('描画', '計算'))
            else:
                finish(*value)

        threading.Thread(target=work, daemon=True).start()
        self.after(100, poll)

    def fill_tree(self):
        previous = self.tree.selection()
        self.tree.delete(*self.tree.get_children())

        def pct(x):
            return '—' if math.isnan(x) else f'{x * 100:.1f}%'
        for index, row in self.table.iterrows():
            ci = '—' if math.isnan(row['low']) else f'{row["low"] * 100:.1f} 〜 {row["high"] * 100:.1f}%'
            note = row['note']
            if self.group_mode.get():
                note = f'有効 {row["n_samples"]}/{row["n_members"]}サンプル / {row["members"]} / {note}'
            values = (f'{row["experiment"]} / {row["sample"]}', row['sequence'], row['site'], f'{row["n_mod"]:,}',
                      f'{row["n_unmod"]:,}', row['chunks'], pct(row['raw_rate']), pct(row['rate']), ci, note)
            self.tree.insert('', 'end', iid=str(index), values=values, tags=('warn',) if row['note'] else ())
        if previous and self.tree.exists(previous[0]):
            self.tree.selection_set(previous[0])

    def selected_site(self):
        selection = self.tree.selection()
        if not selection or self.table is None:
            return None
        row = self.table.iloc[int(selection[0])]
        return next((s for s in self.display_sites if (s.experiment, s.sample, s.target) ==
                     (row['experiment'], row['sample'], row['target'])), None)

    def render(self):
        if self.table is None or self.table.empty:
            self.figure.clear()
            message = (self.group_message()
                       if self.group_mode.get() and self.group_message() else
                       '選択条件に一致する結果がありません。\nサンプル・ターゲットの選択と読み込み済み配列を確認してください。')
            self.figure.text(0.5, 0.5, message,
                             ha='center', va='center', fontsize=11, color='#555555')
        else:
            mod.plot_rates(self.table, self.figure, mod.METHODS[self.method.get()], detail=self.selected_site())
        self.canvas.draw_idle()

    def save_sample_matrix_csv(self, *, by_file=False):
        unit = 'ファイル' if by_file else 'サンプル'
        title = f'{unit}別の修飾率をCSV保存'
        if not self.ready_to_save(title):
            return
        self.remember_sample_selection()
        try:
            chosen_groups = active_groups(self.sample_groups, self.active_group_names) if self.group_mode.get() else {}
        except ValueError as exc:
            messagebox.showinfo('保存', str(exc), parent=self)
            return
        membership = {key: name for name, members in chosen_groups.items() for key in members}
        samples = sorted(membership if self.group_mode.get() else self.selected_sample_keys)
        targets = {self.target_sequences[i] for i in self.target_listbox.curselection()}
        sample_set = set(samples)
        method = mod.METHODS[self.method.get()]
        zero, full = self.control_key(self.zero), self.control_key(self.full)
        included = sample_set | {zero, full}
        sites = [s for s in self.sites if s.sequence in targets and s.sample_key in included]
        rates = mod.rate_table(sites, method, zero=zero, full=full, ci='wilson')
        if by_file:
            out = mod.file_rate_table(sites, rates, sample_set, membership)
            suffix = 'files'
        else:
            rates = rates.loc[[key in sample_set for key in zip(rates['experiment'], rates['sample'])]]
            index = pd.MultiIndex.from_tuples(samples, names=['experiment', 'sample'])
            out = rates.pivot(index=['experiment', 'sample'], columns='target', values='rate').reindex(index)
            out = out.mul(100).rename(columns=lambda target: f'{target} (%)')
            out = out.reset_index().rename(columns={'experiment': 'プロジェクト', 'sample': 'サンプル'})
            out.insert(2, 'グループ', [membership.get(key, '') for key in samples])
            suffix = 'samples'
        if out.empty or (not by_file and rates.empty):
            messagebox.showinfo('保存', '保存する結果がありません。サンプルとターゲットを選んでください。', parent=self)
            return

        path = filedialog.asksaveasfilename(
            parent=self, title=title, defaultextension='.csv',
            filetypes=[('CSV', '*.csv')],
            initialfile=f'{datetime.now():%Y%m%d%H%M%S}_modification_{suffix}_{method}.csv')
        if path:
            try:
                out.to_csv(path, index=False, encoding='utf-8-sig')
            except OSError as exc:
                messagebox.showerror('保存できませんでした', str(exc), parent=self)

    def save_group_comparison_csv(self):
        title = '群間比較表をCSV保存'
        try:
            chosen_groups = active_groups(self.sample_groups, self.active_group_names)
        except ValueError as exc:
            messagebox.showinfo(title, str(exc), parent=self)
            return
        if len(chosen_groups) != 2:
            messagebox.showinfo(title, '「評価するグループ」の一覧で、比べる2つのグループを選んでください。'
                                f'（現在 {len(chosen_groups)} グループ選択）', parent=self)
            return
        if not self.ready_to_save(title):
            return
        targets = {self.target_sequences[i] for i in self.target_listbox.curselection()}
        method = mod.METHODS[self.method.get()]
        self.configure(cursor='watch')
        self.update_idletasks()
        try:
            out = mod.group_comparison_table([s for s in self.sites if s.sequence in targets], chosen_groups,
                                             method, zero=self.control_key(self.zero), full=self.control_key(self.full))
        except ValueError as exc:
            messagebox.showerror(title, str(exc), parent=self)
            return
        finally:
            self.configure(cursor='')
        if out.empty:
            messagebox.showinfo(title, '保存する結果がありません。グループのサンプルとターゲットを確認してください。',
                                parent=self)
            return
        path = filedialog.asksaveasfilename(
            parent=self, title=title, defaultextension='.csv', filetypes=[('CSV', '*.csv')],
            initialfile=f'{datetime.now():%Y%m%d%H%M%S}_modification_group_comparison_{method}.csv')
        if path:
            try:
                out.to_csv(path, index=False, encoding='utf-8-sig')
            except OSError as exc:
                messagebox.showerror('保存できませんでした', str(exc), parent=self)

    def save_csv(self):
        if not self.ready_to_save('表をCSV保存'):
            return
        if self.table is None or self.table.empty:
            messagebox.showinfo('保存', '保存する結果がありません。', parent=self)
            return
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        method = mod.METHODS[self.method.get()]
        mode = 'group' if self.group_mode.get() else 'sample'
        name = f'{datetime.now():%Y%m%d%H%M%S}_modification_{mode}_{method}.csv'
        out = self.table.assign(method=method, ci='sample_bootstrap' if self.group_mode.get() else mod.CI_METHODS[self.ci.get()],
                                zero_control=self.zero.get() if method != 'raw' else '',
                                full_control=self.full.get() if method == 'both' else '',
                                min_q=self.min_q.get())
        out.to_csv(OUTPUT_DIR / name, index=False, encoding='utf-8-sig')
        if messagebox.askyesno('保存しました', f'{name}\n\n保存先フォルダを開きますか？', parent=self):
            os.startfile(OUTPUT_DIR)


class App:
    def __init__(self, root):
        self.root = root
        # 読み込み済みデータ: ident -> LoadResult（グラフ用タブはここから読む）
        self.datasets: dict[str, src.LoadResult] = {}
        ui_theme.header(root, '配列アセンブリ', 'BNAL の位置ごとの分布・アセンブリ・q値・修飾率の可視化',
                        '', ACCENT, on_close=self.close).pack(fill='x')
        self.notebook = ttk.Notebook(root)
        self.notebook.pack(fill='both', expand=True)
        self.load_panel = LoadPanel(self.notebook, self)
        self.plot_panel = PlotPanel(self.notebook, self)
        self.assembly_panel = AssemblyPanel(self.notebook, self)
        self.modification_panel = ModificationPanel(self.notebook, self)
        self.notebook.add(self.load_panel, text='読み込み')
        self.notebook.add(self.plot_panel, text='グラフ')
        self.notebook.add(self.assembly_panel, text='アセンブリ')
        self.notebook.add(self.modification_panel, text='修飾率')
        root.protocol('WM_DELETE_WINDOW', self.close)

    @staticmethod
    def ident_for(entry, occurrence):
        return '\x1e'.join((occurrence.group, *entry.key))

    @staticmethod
    def ident(result: src.LoadResult):
        return App.ident_for(result.entry, result.occurrence)

    def add_dataset(self, result: src.LoadResult):
        self.add_datasets([result])

    def add_datasets(self, results):
        """読み込み結果をまとめて登録し、各タブの一覧は最後に1回だけ作り直す"""
        for result in results:
            ident = self.ident(result)
            self.datasets[ident] = result
            self.load_panel.show_dataset(ident, result)
        self.refresh_lists()

    def remove_dataset(self, ident):
        self.remove_datasets([ident])

    def remove_datasets(self, idents):
        for ident in list(idents):
            self.datasets.pop(ident, None)
            if self.load_panel.loaded.exists(ident):
                self.load_panel.loaded.delete(ident)
        self.refresh_lists()

    def refresh_lists(self):
        self.plot_panel.refresh_list()
        self.assembly_panel.refresh_list()
        self.modification_panel.refresh_list()

    def close(self):
        if self.load_panel.worker is not None:
            if not messagebox.askyesno('終了', '読み込み中です。中止して終了しますか？', parent=self.root):
                return
            self.load_panel.cancel_flag.set()
        self.root.destroy()


def main():
    root = tk.Tk()
    root.title('配列アセンブリ')
    from shared.app_release import configure_tk
    configure_tk(root, 'plotting')
    root.geometry('1400x900')
    root.minsize(900, 600)
    ui_theme.apply(root, ACCENT)
    App(root)
    root.mainloop()


if __name__ == '__main__':
    main()
