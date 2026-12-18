"""Run with: python exmanager/app.py"""
from pathlib import Path
from datetime import datetime
import queue
import sys
import threading
import tkinter as tk
from tkinter import ttk, messagebox

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # リポジトリ直下（shared/ を読むため）
import core  # noqa: E402
import pc_config  # noqa: E402
import source_cache  # noqa: E402
import ex_info_pick  # noqa: E402
import sq_status  # noqa: E402
from csv_editor import CsvEditor  # noqa: E402
from destination_preview import DestinationPreview  # noqa: E402
from shared import ex_info_links, sample_plan, ui_theme  # noqa: E402

# サンプル台帳（machinedb）の項目。転送するときにサンプルの種類と BNAL に回すかを決めておく
PLAN_KINDS = ('未設定', *sample_plan.KINDS)
PLAN_BNAL = ('未分類', *sample_plan.BNAL.values())


def plan_choices(entry):
    """(種類, BNAL) の表示値 for one ledger entry (an empty dict when the sample is not in the ledger)."""
    return entry.get('kind') or PLAN_KINDS[0], sample_plan.BNAL.get(entry.get('bnal'), PLAN_BNAL[0])


def plan_fields(kind, bnal):
    """Ledger fields from the two choices; 未設定 / 未分類 clear the field."""
    codes = {label: code for code, label in sample_plan.BNAL.items()}
    return dict(kind=kind if kind in sample_plan.KINDS else None, bnal=codes.get(bnal))


def plan_summary(entry):
    """Short text for the set list, e.g. '核酸・BNAL対象' or '台帳なし'."""
    if not entry:
        return '台帳なし'
    kind, bnal = plan_choices(entry)
    return (f"{kind if kind != PLAN_KINDS[0] else '種類未設定'}・"
            f"{'BNAL' + bnal if bnal != PLAN_BNAL[0] else 'BNAL未分類'}")


# 一括コピー中のセットの行の色: (タグ, ui_theme.row の色, 濃さ)。後ろほど優先（名前の不一致の橙より上）
SET_STATE_COLORS = [('set_waiting', 'neutral', 0.18), ('set_unstarted', 'neutral', 0.10),
                    ('set_running', 'info', 0.40), ('set_done', 'success', 0.32),
                    ('set_warning', 'warning', 0.36), ('set_failed', 'danger', 0.40)]


def set_progress(states):
    """One set's experiment states (core.execute_batch) -> (進捗 text, row tag)."""
    total = len(states)
    done = sum(s in ('完了', '警告あり') for s in states)
    if any(s == '失敗（以降停止）' for s in states):
        return '失敗', 'set_failed'
    if 'コピー中' in states or 0 < done < total and '待機' in states:
        return f'コピー中 {done}/{total}', 'set_running'
    if total and done == total:
        return ('完了（警告あり）', 'set_warning') if '警告あり' in states else ('完了', 'set_done')
    if '未実行' in states:
        return '未実行（停止）', 'set_unstarted'
    return '待機', 'set_waiting'


def experiment_data_counts(folder):
    """Count only TDMS files directly inside each acquisition folder."""
    counts = []
    for relative in ('EXSV/T', 'EXZSV'):
        try:
            count = sum(p.is_file() and p.suffix.lower() == '.tdms'
                        for p in (folder / relative).iterdir())
        except FileNotFoundError:
            count = 0
        except OSError:
            count = '取得不可'
        counts.append(count)
    return tuple(counts)


def cache_age_text(entry):
    days = source_cache.age_days(entry)
    return '取得日時不明' if days is None else '本日' if days == 0 else f'{days}日前'


def refresh_all_sources(machines, include_archived=False, notify=lambda *args: None):
    """Refresh each configured source sequentially; a failed source keeps its previous cache."""
    selections = [('Recent_Data', 'Tmp_backup')]
    if include_archived:
        selections.append(('Archived_Data', 'SQ_backup'))
    total = len(machines) * len(selections)
    results = []
    for machine, config in machines.items():
        for selection, key in selections:
            label = f'{machine} / {selection}'
            notify('progress', 'コピー元一覧の一括更新', len(results), total, label)
            try:
                root_text = config.get(key, '').strip()
                if not root_text:
                    raise ValueError('コピー元パスが未設定です')
                root = Path(root_text)
                found = sorted((p for p in root.iterdir() if p.is_dir()), reverse=True)
                folders = [(p.name, experiment_data_counts(p)) for p in found]
                updated = source_cache.save(machine, selection, root, folders)['updated']
                result = f'{label}: {len(folders)}フォルダ（一覧更新：{updated}）'
                success = True
            except Exception as exc:
                result = f'{label}: 更新失敗（前回の一覧を保持）: {exc}'
                success = False
            results.append((success, result))
            notify('log', result)
            notify('progress', 'コピー元一覧の一括更新', len(results), total, label)
    return results


def machine_label(code, row):
    """装置の表示名：Machine_N.csv の PC selection（例 'NI OUN#5'）から「AXN1（OUN#5）」。PC がなければコードのまま。"""
    pc = (row.get('PC selection') or '').strip()
    pc = pc[3:].strip() if pc.upper().startswith('NI ') else pc
    return f'{code}（{pc}）' if pc else code


def history_summary(records):
    # Legacy history has no server path: count recorded experiment/sample/type.
    destinations = {(r[7], r[8], r[9], r[13]) for r in records}
    latest = max((r[0] for r in records), default='—')
    return (f'{len(records)}件' if records else 'なし', f'{len(destinations)}か所', latest)


def history_detail(row):
    kind = 'Sample' if row[9].endswith('_Sample') else 'Blank' if row[9].endswith('_Blank') else row[9]
    return (row[0], row[4], row[7], row[8], kind, row[1], row[5])


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.configure_colors()
        self.title('実験データ整理 — Python版')
        from shared.app_release import configure_tk
        configure_tk(self, 'exmanager')
        self.geometry(f'{min(1180, self.winfo_screenwidth() - 80)}x{min(960, self.winfo_screenheight() - 100)}')
        self.events = queue.Queue()
        self.busy = False
        self.job_states = {}   # 一括コピー中: 実験IDの番号 -> (セット番号, 状態)
        self.current = None
        self.sets = []
        self.plans = {}     # 測定フォルダ名 → ex_info_links.Planned（コピー元一覧を出すたびに読み直す）
        self.vars = {}
        self.boxes = {}
        self.pc = pc_config.load()
        self.restore_initial = True
        ui_theme.header(self, '実験データ整理', '測定フォルダ（実験ID）の転送セット作成・照合・コピーと履歴管理',
                        '\uE8AB', ui_theme.EXMANAGER, on_close=self.close).pack(fill='x')
        # 上：PC・1. コピー元・2. 保存先の選択欄（横長の帯）。管理用のボタンはメニューにまとめる
        top = ttk.Frame(self, padding=(10, 2, 10, 0))
        top.pack(fill='x')
        pc_panel = ttk.Frame(top, padding=(0, 3))
        pc_panel.pack(fill='x')
        self.pc_label = ttk.Label(pc_panel)
        self.pc_label.pack(side='left')
        ttk.Button(pc_panel, text='このPCの設定', command=self.configure_pc).pack(side='right')
        self.menu_button(pc_panel, '表・CSVの閲覧・編集 ▾', [
            ('保存履歴を開く', self.open_history_window),
            None,
            ('装置表・メンバー表を再読み込み', lambda: self.load()),
            ('装置CSVを閲覧・編集', lambda: self.edit_csv('machine')),
            ('メンバー表を閲覧・編集', lambda: self.edit_csv('operator')),
            None,
            ('保存先の共有CSVを閲覧・編集', lambda: self.edit_roots()),
            ('保存履歴（LabVIEW版CSV）を閲覧・編集', lambda: self.edit_csv('legacy')),
            ('保存履歴（Python版CSV）を閲覧・編集', lambda: self.edit_csv('local')),
        ]).pack(side='right', padx=6)
        # 0. 整理の状況：測定PCの空き・Recent_Data のたまり具合・移せる実験（毎時の記録を読むだけ。移すのは AXN）
        status_tab = ttk.LabelFrame(top, text='0. 整理の状況（毎時の記録・装置を押すとその Recent_Data を表示。移すのは AXN）',
                                    padding=(0, 2, 0, 2))
        status_tab.pack(fill='x', pady=(0, 4))
        status_buttons = ttk.Frame(status_tab)
        status_buttons.pack(side='right', fill='y', padx=4)
        ttk.Button(status_buttons, text='詳細・移せる実験…', command=self.open_status_window).pack(fill='x', pady=1)
        ttk.Button(status_buttons, text='状況を更新', command=self.refresh_status).pack(fill='x', pady=1)
        self.status_chips = ttk.Frame(status_tab)
        self.status_chips.pack(side='left', fill='x', expand=True, padx=4)
        self.status_chips.bind('<Configure>', lambda event: self.layout_status_chips())
        self.statuses = []
        self.status_window = None
        source_tab = ttk.LabelFrame(top, text='1. コピー元の設定・確認', padding=(0, 2, 0, 2))
        source_tab.pack(fill='x')
        select = ttk.Frame(source_tab)
        select.pack(fill='x')
        for n, (key, label) in enumerate([('machine','装置'), ('selection','コピー元'), ('uploader','転送者')]):
            ttk.Label(select, text=label).grid(row=0, column=n*2, sticky='w', padx=(8 if n else 4, 4))
            self.vars[key] = tk.StringVar()
            box = ttk.Combobox(select, textvariable=self.vars[key], state='readonly', width=22 if key != 'selection' else 15)
            box.grid(row=0, column=n*2+1, padx=(0, 4), pady=3)
            self.boxes[key] = box
        self.boxes['selection']['values'] = ('Recent_Data', 'Archived_Data')
        self.vars['selection'].set('Recent_Data')
        for key in ('machine', 'selection'):
            self.boxes[key].bind('<<ComboboxSelected>>', lambda event: self.show_cached_sources())
        ttk.Button(select, text='① コピー元一覧を更新', style='Primary.TButton', command=self.ask_sources).grid(row=0, column=6, sticky='w', padx=(12, 4))
        self.menu_button(select, '全装置を一括更新 ▾', [
            ('全装置のRecent_Dataを更新', self.sources_all),
            ('全装置のRecent_Data＋Archived_Dataを更新', lambda: self.sources_all(include_archived=True)),
        ]).grid(row=0, column=7, sticky='w', padx=4)
        self.history_window = tk.Toplevel(self)
        self.history_window.withdraw()
        self.history_window.title('保存履歴')
        self.history_window.geometry('1100x400')
        self.history_window.protocol('WM_DELETE_WINDOW', self.history_window.withdraw)
        self.history_label = ttk.Label(self.history_window, text='実験IDを選択すると保存履歴を表示します。')
        self.history_label.pack(anchor='w', padx=10, pady=8)
        history_frame = ttk.Frame(self.history_window)
        history_frame.pack(fill='both', expand=True, padx=10, pady=(0, 10))
        history_frame.rowconfigure(0, weight=1)
        history_frame.columnconfigure(0, weight=1)
        self.history_tree = ttk.Treeview(history_frame, columns=('date','experiment_at','experiment','sample','kind','operator','uploader'), show='headings', height=12)
        for key, title, width in [('date','アップロード日時',160), ('experiment_at','実験日時',160), ('experiment','保存先プロジェクト',180), ('sample','サンプル',140), ('kind','計測区分',80), ('operator','測定者',130), ('uploader','転送者',150)]:
            self.history_tree.heading(key, text=title)
            self.history_tree.column(key, width=width)
        self.history_tree.grid(row=0, column=0, sticky='nsew')
        self.add_scrollbars(history_frame, self.history_tree)
        self.vars['db'] = tk.StringVar(value=str(core.DB))
        self.vars['legacy'] = tk.StringVar(value=str(core.DB / 'Uploader.csv'))
        self.vars['local'] = tk.StringVar(value=str(core.BASE / 'logs' / 'Uploader_python.csv'))
        self.vars['root'] = tk.StringVar(value=r'\\Rackstation\analysis')
        destination_tab = ttk.LabelFrame(top, text='2. 保存先の選択', padding=(0, 2, 0, 2))
        destination_tab.pack(fill='x', pady=(4, 0))
        row1 = ttk.Frame(destination_tab)
        row1.pack(fill='x')
        ttk.Label(row1, text='保存先の共有').pack(side='left', padx=(4, 4))
        self.boxes['root'] = ttk.Combobox(row1, textvariable=self.vars['root'], state='readonly', width=24)
        self.boxes['root'].pack(side='left', pady=3)
        self.boxes['root'].bind('<<ComboboxSelected>>', lambda event: self.load_destinations())
        ttk.Button(row1, text='保存先一覧を読み込み', style='Conditional.TButton', command=self.load_destinations).pack(side='left', padx=(6, 4))
        for key, label in [('experiment','保存先プロジェクト'), ('sample','保存先サンプル')]:
            ttk.Label(row1, text=label).pack(side='left', padx=(10, 4))
            self.vars[key] = tk.StringVar()
            self.boxes[key] = ttk.Combobox(row1, textvariable=self.vars[key], state='readonly', width=26)
            self.boxes[key].pack(side='left')
        ttk.Button(row1, text='研究プロジェクトから選ぶ…', style='Conditional.TButton',
                   command=self.pick_from_ex_info).pack(side='left', padx=(8, 4))
        row2 = ttk.Frame(destination_tab)
        row2.pack(fill='x')
        ttk.Label(row2, text='計測区分').pack(side='left', padx=(4, 4))
        self.vars['kind'] = tk.StringVar()
        self.boxes['kind'] = ttk.Combobox(row2, textvariable=self.vars['kind'], state='readonly', width=8)
        self.boxes['kind'].pack(side='left', pady=3)
        self.boxes['kind']['values'] = ('Sample', 'Blank')
        self.vars['kind'].set('Sample')
        self.boxes['experiment'].bind('<<ComboboxSelected>>', self.samples)
        self.boxes['sample'].bind('<<ComboboxSelected>>', lambda event: self.show_plan())
        # サンプル台帳: 保存先サンプルのサンプルの種類・BNAL に回すか（変えるとすぐ台帳に保存する）
        ttk.Label(row2, text='台帳').pack(side='left', padx=(14, 0))
        self.plan_vars = {}
        for key, label, choices in (('kind', 'サンプルの種類', PLAN_KINDS), ('bnal', 'BNAL', PLAN_BNAL)):
            ttk.Label(row2, text=label).pack(side='left', padx=(8, 4))
            self.plan_vars[key] = tk.StringVar()
            box = ttk.Combobox(row2, textvariable=self.plan_vars[key], values=choices, state='disabled', width=10)
            box.pack(side='left')
            box.bind('<<ComboboxSelected>>', lambda event: self.save_plan())
            self.boxes['plan_' + key] = box
        ttk.Button(row2, text='② 選択内容を転送セットに追加', style='Primary.TButton', command=self.add_set).pack(side='left', padx=(16, 4))
        ttk.Button(row2, text='計画どおりにセットへ追加', style='Primary.TButton', command=self.add_planned_sets).pack(side='left', padx=4)
        ttk.Button(row2, text='保存先を新規追加', style='Conditional.TButton', command=self.add_destination).pack(side='left', padx=4)
        self.plan_status = ttk.Label(destination_tab, style='Muted.TLabel', text='保存先サンプルを選ぶと台帳を表示します')
        self.plan_status.pack(anchor='w', padx=4)
        destination_tab.bind('<Configure>', lambda event: self.plan_status.configure(wraplength=max(200, event.width - 16)))

        # 中：1. のコピー元一覧（左）と 3. の転送セット（右）を横に並べ、縦はできるだけ表に使う。
        # 下：進捗とファイル予定／ログ。境目はどちらもドラッグで動かせる
        self.main_split = tk.PanedWindow(self, orient='vertical', sashwidth=6, sashrelief='flat',
                                         background=ui_theme.BORDER, borderwidth=0, opaqueresize=True)
        self.main_split.pack(fill='both', expand=True, pady=(6, 0))
        self.work_split = tk.PanedWindow(self.main_split, orient='horizontal', sashwidth=6, sashrelief='flat',
                                         background=ui_theme.BORDER, borderwidth=0, opaqueresize=True)
        lower = ttk.Frame(self.main_split)
        self.main_split.add(self.work_split, minsize=260, stretch='always')
        self.main_split.add(lower, minsize=180, stretch='always')
        source_side = ttk.Frame(self.work_split, padding=(10, 0, 4, 0))
        registered = ttk.Frame(self.work_split, padding=(4, 0, 10, 0))
        self.work_split.add(source_side, minsize=360, stretch='always')
        self.work_split.add(registered, minsize=360, stretch='always')
        self.source_label = ttk.Label(source_side, text='黄色の行：履歴あり ／ 無地の行：履歴なし ／ 紫の行：セット登録済み（履歴だけではスキップしません）')
        self.source_label.pack(anchor='w', fill='x')
        source_side.bind('<Configure>', lambda event: self.source_label.configure(wraplength=max(200, event.width - 8)))
        tree_frame = ttk.Frame(source_side)
        tree_frame.pack(fill='both', expand=True)
        tree_frame.rowconfigure(0, weight=1)
        tree_frame.columnconfigure(0, weight=1)
        self.tree = ttk.Treeview(tree_frame, columns=('name','10khz','100khz','history','destinations','latest','plan'), show='headings', height=12, selectmode='extended')
        # 計画: 計測PC（AXN）の Ex Info・G PSET で決めた送り先（machinedb\PLAN\MeasurementLinks.jsonl）
        self.tree.heading('plan', text='計画（Ex Info の送り先）')
        self.tree.column('plan', width=300)
        self.tree.heading('10khz', text='10kHz件数')
        self.tree.heading('100khz', text='100kHz件数')
        self.tree.column('10khz', width=80, stretch=False, anchor='e')
        self.tree.column('100khz', width=85, stretch=False, anchor='e')
        self.tree.heading('name', text='実験ID（Ctrl / Shiftで複数選択）')
        self.tree.heading('history', text='履歴件数')
        self.tree.heading('destinations', text='保存先数')
        self.tree.heading('latest', text='最終保存日時')
        self.tree.column('name', width=320)
        self.tree.column('history', width=70, stretch=False)
        self.tree.column('destinations', width=70, stretch=False)
        self.tree.column('latest', width=150, stretch=False)
        self.tree.tag_configure('yes', background=ui_theme.row('warning', 0.2), foreground=ui_theme.TEXT)
        self.tree.tag_configure('no', background=ui_theme.FIELD, foreground=ui_theme.TEXT)
        # 3. の転送セットに登録済みのコピー元（同じものを重ねて登録しないための目印）
        self.tree.tag_configure('in_set', background=ui_theme.row('violet', 0.32), foreground=ui_theme.TEXT)
        self.tree.grid(row=0, column=0, sticky='nsew')
        self.add_scrollbars(tree_frame, self.tree)
        self.source_histories = {}
        self.tree.bind('<<TreeviewSelect>>', self.show_history)
        self.tree.bind('<ButtonRelease-1>', self.show_history)
        self.tree.bind('<KeyRelease>', self.show_history)
        self.registration_summary = ttk.Label(registered, text='3. 登録した組み合わせ：0セット — コピー元を複数選択 → 保存先サンプルを選択 → ②で追加。サンプルごとに繰り返せます。')
        self.registration_summary.pack(anchor='w', fill='x')
        # 操作欄は下から詰めて置き、狭いときは表のほうが縮むようにする
        self.copy_hint = ttk.Label(registered, text='', wraplength=600)
        self.copy_hint.pack(side='bottom', anchor='w', fill='x', pady=(2, 2))
        run_row = ttk.Frame(registered)
        run_row.pack(side='bottom', fill='x', pady=(4, 0))
        ttk.Button(run_row, text='③ コピー予定作成', style='Primary.TButton', command=self.preview).pack(side='left')
        ttk.Button(run_row, text='④ 予定表を別窓で確認', style='Primary.TButton', command=self.open_plan_window).pack(side='left', padx=4)
        self.copy_button = ttk.Button(run_row, text='⑤ 全セットを一括コピー', style='Execute.TButton', command=self.copy)
        self.copy_button.pack(side='left', padx=4)
        actions = ttk.Frame(registered)
        actions.pack(side='bottom', fill='x', pady=(4, 0))
        ttk.Button(actions, text='選択セット削除', style='Conditional.TButton', command=self.remove_set).pack(side='left')
        ttk.Button(actions, text='登録内容を編集…', style='Conditional.TButton', command=self.open_sets_window).pack(side='left', padx=4)
        ttk.Button(actions, text='簡易チェック', style='Conditional.TButton', command=lambda: self.check_set_duplicates(quick=True)).pack(side='left', padx=4)
        self.allow_name_mismatch = tk.BooleanVar(value=False)
        ttk.Checkbutton(actions, text='名前の不一致を確認したうえでコピーする',
                        variable=self.allow_name_mismatch,
                        command=self.update_copy_button).pack(side='left', padx=(12, 0))
        registered.bind('<Configure>', lambda event: (
            self.copy_hint.configure(wraplength=max(200, event.width - 16)),
            self.registration_summary.configure(wraplength=max(200, event.width - 16))))
        batch_frame = ttk.Frame(registered)
        batch_frame.pack(fill='both', expand=True)
        batch_frame.rowconfigure(0, weight=1)
        batch_frame.columnconfigure(0, weight=1)
        self.batch_tree = ttk.Treeview(batch_frame, columns=('set','state','folders','source','target','ex_plan','plan','name_check','source10','target10','source100','target100','duplicates','nonduplicates','person'), show='headings', height=12, selectmode='extended')
        # 名前の照合が「不一致」「判定不可」のセットは行を橙にする（一致しなくても正しい場合があるので目安）
        self.batch_tree.tag_configure('name_mismatch', background=ui_theme.row('warning', 0.22), foreground=ui_theme.TEXT)
        # 一括コピー中はセットの進み具合で行の色を変える（後で作ったタグほど優先される）
        for tag, kind, strength in SET_STATE_COLORS:
            self.batch_tree.tag_configure(tag, background=ui_theme.row(kind, strength),
                                          foreground=ui_theme.MUTED if tag == 'set_unstarted' else ui_theme.TEXT)
        for key, title, width in [('set','セット',45),('state','進捗',110),('folders','計測フォルダ数',95),('source','コピー元計測フォルダ（複数可）',280),('target','保存先サンプル（1か所）・計測区分',300),('ex_plan','計画との照合',120),('plan','台帳（種類・BNAL）',140),('name_check','名前の照合',150),('source10','元10kHz',75),('target10','先10kHz',75),('source100','元100kHz',80),('target100','先100kHz',80),('duplicates','内容重複確認',140),('nonduplicates','重複なし（TDMS）',150),('person','転送者',140)]:
            self.batch_tree.heading(key, text=title)
            self.batch_tree.column(key, width=width)
        self.batch_tree.grid(row=0, column=0, sticky='nsew')
        self.add_scrollbars(batch_frame, self.batch_tree)
        # 起動直後は 1. と 3. を半分ずつにする
        # 下の予定表・ログは高さ約300px（予定表がおよそ6行）を既定にし、残りを上の 2 つの表に回す
        def initial_sashes():
            self.work_split.sash_place(0, self.work_split.winfo_width() // 2, 0)
            self.main_split.sash_place(0, 0, max(260, self.main_split.winfo_height() - 300))
        self.after(300, initial_sashes)

        self.update_pc_display()
        progress_frame = ttk.Frame(lower, padding=(10, 4, 10, 0))
        progress_frame.pack(fill='x')
        self.progress_text = tk.StringVar(value='待機中')
        ttk.Label(progress_frame, textvariable=self.progress_text).pack(anchor='w')
        self.progress_bar = ttk.Progressbar(progress_frame, maximum=100)
        self.progress_bar.pack(fill='x')
        self.file_text = tk.StringVar()
        ttk.Entry(progress_frame, textvariable=self.file_text, state='readonly').pack(fill='x')
        self.plan_label = ttk.Label(lower, text='全セットのファイル予定：③ コピー予定作成で、raw dataを含む全ファイルを下の表に表示します。')
        self.plan_label.pack(anchor='w', padx=10)
        self.details_tabs = ttk.Notebook(lower)
        self.details_tabs.pack(fill='both', expand=True, padx=10, pady=(4, 5))
        plan_frame = self.plan_frame = ttk.Frame(self.details_tabs)
        self.details_tabs.add(plan_frame, text='全セット・全ファイルの予定／結果')
        plan_frame.rowconfigure(0, weight=1)
        plan_frame.columnconfigure(0, weight=1)
        self.plan_tree = ttk.Treeview(plan_frame, columns=('set','action','rate','source','destination'), show='headings', height=6)
        for key, title, width in [('set','セット',55), ('action','コピー予定',180), ('rate','区分',90), ('source','保存元ファイル',450), ('destination','保存先ファイル',450)]:
            self.plan_tree.heading(key, text=title)
            self.plan_tree.column(key, width=width)
        for tag, kind in [('new', 'success'), ('skip', 'info'), ('conflict', 'danger'), ('pending', 'warning')]:
            self.plan_tree.tag_configure(tag, background=ui_theme.row(kind), foreground=ui_theme.TEXT)
        self.plan_tree.grid(row=0, column=0, sticky='nsew')
        self.add_scrollbars(plan_frame, self.plan_tree)
        output_frame = ttk.Frame(self.details_tabs)
        self.details_tabs.add(output_frame, text='処理ログ')
        output_frame.rowconfigure(0, weight=1)
        output_frame.columnconfigure(0, weight=1)
        self.output = tk.Text(output_frame, height=4, wrap='none')
        ui_theme.style_text(self.output)
        self.output.grid(row=0, column=0, sticky='nsew')
        self.add_scrollbars(output_frame, self.output)
        for key, value in self.pc.get('last_selection', {}).items():
            if key in self.vars and isinstance(value, str):
                self.vars[key].set(value)
        for key, default in [('selection', 'Recent_Data'), ('kind', 'Sample')]:
            if self.vars[key].get() not in self.boxes[key]['values']:
                self.vars[key].set(default)
        self.root_csv = pc_config.DEFAULT_DIR / 'AnalysisRoots.csv'
        self.load_roots()
        self.after(100, self.poll)
        self.protocol('WM_DELETE_WINDOW', self.close)
        self.after(200, self.load)

    def menu_button(self, parent, text, items):
        """押すと下にメニューが開くボタン。items は (表示, 関数) か区切りの None。"""
        menu = tk.Menu(self, tearoff=False)
        for item in items:
            if item is None:
                menu.add_separator()
            else:
                menu.add_command(label=item[0], command=item[1])
        button = ttk.Button(parent, text=text)
        button.configure(command=lambda: menu.tk_popup(button.winfo_rootx(),
                                                       button.winfo_rooty() + button.winfo_height()))
        return button

    def configure_colors(self):
        """Apply the shared dark theme used by the project launcher."""
        ui_theme.apply(self, ui_theme.EXMANAGER)

    def load_roots(self):
        try:
            if not self.root_csv.exists():
                core.write_csv(self.root_csv, ['解析ルート'],
                               [[path] for path in dict.fromkeys([r'\\Rackstation\analysis', self.vars['root'].get()]) if path])
            rows = core.rows(self.root_csv)
            choices = list(dict.fromkeys(row[0].strip() for row in rows[1:] if row and row[0].strip()))
            self.set_choices('root', choices)
            if not self.vars['root'].get() and choices:
                self.vars['root'].set(choices[0])
        except Exception as exc:
            self.boxes['root']['values'] = ()
            self.vars['root'].set('')
            self.log(f'保存先の共有CSV読込エラー: {exc}')

    def edit_roots(self):
        if self.busy:
            messagebox.showinfo('処理中', '処理終了後に保存先の共有CSVを開いてください。', parent=self)
            return
        def saved():
            self.current = None
            self.load_roots()
            self.load_destinations()
        try:
            CsvEditor(self, self.root_csv, saved, column_titles=('解析ルート',), first_row_header=True)
        except Exception as exc:
            messagebox.showerror('CSVを開けません', str(exc), parent=self)

    def edit_csv(self, key):
        if self.busy:
            messagebox.showinfo('処理中', '処理終了後にCSVを開いてください。', parent=self)
            return
        path = (Path(self.vars['db'].get()) / ('Machine_N.csv' if key == 'machine' else 'Operator.csv')
                if key in ('machine', 'operator') else Path(self.vars[key].get()))
        def saved():
            self.current = None
            label = {'legacy': 'LabVIEW版CSV', 'local': 'Python版CSV', 'machine': '装置表', 'operator': 'メンバー表'}[key]
            self.log(f'{label}を保存しました（バックアップを作成しました）')
            if key in ('machine', 'operator'):
                self.load()
            else:
                self.source_histories = {}
                self.history_tree.delete(*self.history_tree.get_children())
                self.sources()
        try:
            CsvEditor(self, path, saved,
                      column_titles=(core.HEADERS if key in ('legacy', 'local') else
                                     ('Name', 'initial_name', 'affiliation') if key == 'operator' else ()),
                      first_row_header=key == 'machine',
                      history_source=(self.vars['local' if key == 'legacy' else 'legacy'].get()
                                      if key in ('legacy', 'local') else None),
                      history_source_label='LabVIEW版' if key == 'local' else 'Python版')
        except Exception as exc:
            messagebox.showerror('CSVを開けません', str(exc), parent=self)

    def close(self):
        if self.busy:
            messagebox.showinfo('処理中', '処理が終わってから閉じてください。')
        else:
            config = dict(self.pc, last_selection=self.values())
            try:
                pc_config.save(config)
            except Exception as exc:
                messagebox.showerror('終了設定の保存失敗', f'前回の選択を保存できませんでした。\n{exc}')
                return
            self.pc = config
            self.destroy()

    def update_pc_display(self):
        self.pc_label.configure(text=f"このPC：{self.pc['display_name']} ［{pc_config.ROLES[self.pc['role']]}］ ID: {self.pc['pc_id'][:8]} ／ 遠隔受付・常駐は未実装")
        self.update_copy_button()

    def copy_block_reason(self):
        if self.busy:
            return '処理中です。完了するまでお待ちください。'
        if self.pc['role'] != 'transfer':
            return 'コピーするには「このPCの設定」で役割を「転送担当」に変更してください。'
        if not self.current:
            return '「③ コピー予定作成」でコピー予定を作成してください。'
        mismatched = any(core.name_check(spec['sources'], Path(spec['target']).name)[1]
                         for _, _, spec in self.current)
        if mismatched and not self.allow_name_mismatch.get():
            return '名前が不一致のセットがあります。保存先を確認し、上のチェックを入れるとコピーできます。'
        return ''

    def update_copy_button(self):
        reason = self.copy_block_reason()
        self.copy_button.configure(state='disabled' if reason else 'normal')
        self.copy_hint.configure(text=reason or 'コピーできます。「④ コピー予定表を確認」で内容を確認してください。')

    def configure_pc(self):
        if self.busy:
            messagebox.showinfo('処理中', 'PC設定は処理終了後に変更してください。')
            return
        dialog = tk.Toplevel(self)
        dialog.title('このPCの設定（ローカル保存）')
        dialog.transient(self)
        dialog.grab_set()
        name = tk.StringVar(value=self.pc['display_name'])
        role = tk.StringVar(value=pc_config.ROLES[self.pc['role']])
        ttk.Label(dialog, text=f"固有ID：{self.pc['pc_id']}").pack(padx=12, pady=8)
        ttk.Label(dialog, text='表示するPC名').pack(anchor='w', padx=12)
        ttk.Entry(dialog, textvariable=name, width=55).pack(padx=12)
        ttk.Label(dialog, text='役割').pack(anchor='w', padx=12, pady=5)
        ttk.Combobox(dialog, values=list(pc_config.ROLES.values()), textvariable=role, state='readonly').pack(padx=12)
        ttk.Label(dialog, text='転送担当：このPCからコピー可能\n操作・閲覧：コピー実行不可（遠隔依頼は未実装）').pack(padx=12, pady=8)
        def commit():
            config = dict(self.pc, display_name=name.get().strip(), role=next(k for k,v in pc_config.ROLES.items() if v==role.get()))
            try:
                pc_config.save(config)
            except Exception as exc:
                messagebox.showerror('設定保存失敗', str(exc), parent=dialog)
                return
            self.pc = config
            self.current = None
            self.update_pc_display()
            dialog.destroy()
        ttk.Button(dialog, text='保存', command=commit).pack(pady=10)

    @staticmethod
    def add_scrollbars(frame, widget):
        vertical = ttk.Scrollbar(frame, orient='vertical', command=widget.yview)
        horizontal = ttk.Scrollbar(frame, orient='horizontal', command=widget.xview)
        vertical.grid(row=0, column=1, sticky='ns')
        horizontal.grid(row=1, column=0, sticky='ew')
        widget.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)

    def progress(self, phase, count, total, detail):
        self.events.put(('progress', phase, count, total, detail))

    def values(self):
        values = {key: value.get() for key, value in self.vars.items()}
        if 'machine' in values:
            codes = {label: code for code, label in getattr(self, 'machine_labels', {}).items()}
            values['machine'] = codes.get(values['machine'], values['machine'])
        return values

    def log(self, text):
        follow = self.output.yview()[1] >= 0.999
        self.output.insert('end', str(text) + '\n')
        if follow:
            self.output.yview_moveto(1.0)

    def run(self, work, done):
        if self.busy:
            return
        self.busy = True
        self.update_copy_button()
        self.progress_text.set('処理中（対象を読み込み中）')
        self.file_text.set('')
        self.progress_bar.configure(mode='indeterminate', value=0)
        self.progress_bar.start(50)
        def worker():
            try:
                self.events.put(('done', done, work()))
            except Exception as exc:
                self.events.put(('error', str(exc)))
        threading.Thread(target=worker, daemon=True).start()

    def poll(self):
        try:
            for _ in range(100):
                event = self.events.get_nowait()
                if event[0] == 'log':
                    self.log(event[1])
                elif event[0] == 'progress':
                    _, phase, count, total, detail = event
                    self.progress_bar.stop()
                    self.progress_bar.configure(mode='determinate', value=100 * count / max(total, 1))
                    self.progress_text.set(f'{phase}: {count}/{total} 件完了 ({100 * count / max(total, 1):.1f}%)')
                    self.file_text.set(detail)
                elif event[0] == 'status':
                    self.show_status(event[1])
                elif event[0] == 'set_state':
                    _, set_no, number, state = event
                    self.job_states[number] = (set_no, state)
                    self.paint_set_state(set_no)
                elif event[0] == 'error':
                    self.busy = False
                    self.progress_bar.stop()
                    self.progress_text.set('エラーで停止')
                    self.current = None
                    self.log('エラー: ' + event[1])
                    messagebox.showerror('処理失敗', event[1])
                else:
                    self.busy = False
                    self.progress_bar.stop()
                    self.progress_bar.configure(mode='determinate', value=100)
                    self.progress_text.set('処理完了')
                    event[1](event[2])
        except queue.Empty:
            pass
        self.update_copy_button()
        self.after(100, self.poll)

    def load(self):
        if self.busy:
            self.log('処理中です。終了後にCSVを再読み込みしてください。')
            return
        v = self.values()
        def work():
            results = {}
            try:
                results['history_sync'] = core.sync_history(v['legacy'], v['local'])
            except Exception as exc:
                results['history_sync_error'] = str(exc)
            for name, reader in [('machines', lambda: core.machines(Path(v['db'])/'Machine_N.csv')), ('operators', lambda: core.rows(Path(v['db'])/'Operator.csv'))]:
                try:
                    results[name] = reader()
                except Exception as exc:
                    results[name + '_error'] = str(exc)
            return results
        def done(data):
            self.machine_data = data.get('machines', {})
            # 表示は「AXN1（OUN#5）」、内部（履歴CSV・前回の選択）は装置コード「AXN1」のまま
            self.machine_labels = {code: machine_label(code, row) for code, row in self.machine_data.items()}
            current = self.vars['machine'].get()
            if current in self.machine_labels:
                self.vars['machine'].set(self.machine_labels[current])
            self.set_choices('machine', list(self.machine_labels.values()))
            operators = data.get('operators', [])
            self.people = {f'{r[0]} ({r[1]})':r[1] for r in operators if len(r)>=2 and r[0] and r[1]}
            self.set_choices('uploader', list(self.people))
            self.log(f'CSV読込: 装置 {len(self.machine_data)} 件 / メンバー {len(self.people)} 件。保存先は「保存先一覧を読み込み」で取得してください。')
            if 'history_sync' in data:
                added, removed = data['history_sync']
                self.log(f'履歴CSV同期: LabVIEW版CSVから {added} 件追加 / Python版CSVの重複 {removed} 件整理。')
            for key in ('machines_error', 'operators_error', 'history_sync_error'):
                if key in data:
                    self.log(f'CSV読込エラー ({key}): {data[key]}')
            self.show_cached_sources()
            self.refresh_status()
            if self.restore_initial:
                self.restore_initial = False
                if self.vars['experiment'].get():
                    self.load_destinations(restore=True)
        self.run(work, done)

    def set_choices(self, key, choices):
        self.boxes[key]['values'] = choices
        if self.vars[key].get() not in choices:
            self.vars[key].set('')

    def load_destinations(self, restore=False):
        if self.busy:
            self.log('処理中です。終了後に保存先一覧を読み込んでください。')
            return
        self.current = None
        v = self.values()
        previous_experiment = v['experiment']
        previous_sample = v['sample']
        self.vars['experiment'].set('')
        self.vars['sample'].set('')
        self.boxes['experiment']['values'] = ()
        self.boxes['sample']['values'] = ()
        if not v['root']:
            self.log('保存先の共有CSVに共有を追加し、保存先の共有を選択してください。')
            return
        def done(names):
            self.set_choices('experiment', names)
            if restore and previous_experiment in names:
                self.vars['experiment'].set(previous_experiment)
                self.samples(restore_sample=previous_sample)
        self.run(lambda: sorted(p.name for p in Path(v['root']).iterdir() if p.is_dir()), done)

    def pick_from_ex_info(self):
        """計画のない実験IDの送り先を、Ex Info の研究プロジェクト・サンプルの保存場所から選ぶ（読むだけ）。"""
        if self.busy:
            return
        ids = [self.tree.item(i, 'values')[0] for i in self.tree.selection()]
        try:
            choices = ex_info_pick.load_choices()
        except (OSError, ValueError) as exc:
            messagebox.showerror('研究プロジェクト', f'Ex Info（{ex_info_links.LEDGER}）を読めません。\n{exc}', parent=self)
            return
        dialog = tk.Toplevel(self)
        dialog.title('研究プロジェクトから送り先を選ぶ')
        dialog.transient(self)
        dialog.geometry('1150x560')
        shown = '、'.join(ids[:3]) + (f' ほか{len(ids) - 3}件' if len(ids) > 3 else '') if ids else '（コピー元一覧で実験IDを選ぶと候補を出します）'
        ttk.Label(dialog, text=f'選択中の実験ID：{shown}', wraplength=1100).pack(anchor='w', padx=12, pady=(10, 2))
        ttk.Label(dialog, style='Muted.TLabel',
                  text='Ex Info に登録された研究プロジェクト・サンプルの保存場所です。実験IDの末尾（例 _GA1）と同じ名前のサンプルを「候補」として先頭に出します。'
                       '名前だけの当て推量なので、必ず中身を確認して選んでください。灰色の行は保存先の共有CSVにない共有（backup・archive など）です。').pack(anchor='w', padx=12)
        bar = ttk.Frame(dialog)
        bar.pack(fill='x', padx=12, pady=6)
        ttk.Label(bar, text='検索（空白区切りで絞り込み）').pack(side='left')
        query = tk.StringVar()
        entry = ttk.Entry(bar, textvariable=query, width=40)
        entry.pack(side='left', padx=6)
        count = ttk.Label(bar, style='Muted.TLabel')
        count.pack(side='left', padx=8)
        frame = ttk.Frame(dialog)
        frame.pack(fill='both', expand=True, padx=12)
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        columns = [('mark', '', 60), ('project', '研究プロジェクト', 180), ('sample', 'サンプル', 170),
                   ('destination', '保存先（共有＼プロジェクト＼サンプル）', 420), ('owners', '責任者', 130), ('medium', '溶媒', 100)]
        tree = ttk.Treeview(frame, columns=[c[0] for c in columns], show='headings', selectmode='browse')
        for key, title, width in columns:
            tree.heading(key, text=title)
            tree.column(key, width=width, stretch=key == 'destination')
        tree.tag_configure('suggest', background=ui_theme.row('success', 0.28), foreground=ui_theme.TEXT)
        tree.tag_configure('other_root', foreground=ui_theme.MUTED)
        tree.grid(row=0, column=0, sticky='nsew')
        self.add_scrollbars(frame, tree)
        roots = tuple(self.boxes['root']['values'])
        hints = {h for h in map(ex_info_pick.name_hint, ids) if h}
        known = {ex_info_links.path_key(r) for r in roots}
        rows = {}

        def refresh(*_):
            tree.delete(*tree.get_children())
            rows.clear()
            ranked = ex_info_pick.rank(choices, ids, query.get(), roots)
            for n, choice in enumerate(ranked[:1000]):
                suggested = ex_info_pick.is_suggested(choice, hints)
                other = bool(known) and ex_info_links.path_key(choice.root) not in known
                mark = '候補' if suggested else ''
                mark += ('・' if mark else '') + 'メイン' if choice.main else ''
                tree.insert('', 'end', iid=str(n), values=(mark, choice.project, choice.sample, choice.destination,
                                                           choice.owners, choice.medium),
                            tags=('suggest',) if suggested else ('other_root',) if other else ())
                rows[str(n)] = choice
            suggested = sum(ex_info_pick.is_suggested(c, hints) for c in ranked)
            count.configure(text=f'{len(ranked)}件' + (f'（うち候補 {suggested}件）' if hints else '')
                            + ('　先頭1000件を表示' if len(ranked) > 1000 else ''))
            if rows:
                tree.selection_set('0')
                tree.see('0')

        def use(*_):
            chosen = tree.selection()
            if not chosen:
                return
            choice = rows[chosen[0]]
            if known and ex_info_links.path_key(choice.root) not in known and not messagebox.askyesno(
                    '保存先の共有', f'{choice.root} は保存先の共有CSVにありません（backup・archive など）。\nこの保存先を使いますか？',
                    parent=dialog):
                return
            dialog.destroy()
            self.use_destination(choice)

        query.trace_add('write', refresh)
        tree.bind('<Double-1>', use)
        tree.bind('<Return>', use)
        buttons = ttk.Frame(dialog)
        buttons.pack(fill='x', padx=12, pady=10)
        ttk.Button(buttons, text='この送り先を「2. 保存先」に入れる', style='Primary.TButton', command=use).pack(side='left')
        ttk.Label(buttons, style='Muted.TLabel', text='入れたあと ② でセットに追加します（計画や Ex Info には書き込みません）').pack(side='left', padx=10)
        ttk.Button(buttons, text='キャンセル', command=dialog.destroy).pack(side='right')
        refresh()
        entry.focus_set()

    def use_destination(self, choice):
        """Ex Info の保存場所を「2. 保存先の選択」の共有・プロジェクト・サンプルに入れる。"""
        if self.busy:
            return
        self.current = None
        root, experiment, sample = choice.root, choice.experiment_folder, choice.sample_folder
        self.vars['root'].set(root)

        def work():
            experiments = sorted(p.name for p in Path(root).iterdir() if p.is_dir())
            folder = Path(root) / experiment
            return experiments, sorted(p.name for p in folder.iterdir() if p.is_dir()) if folder.is_dir() else []

        def done(result):
            experiments, samples = result
            self.set_choices('experiment', experiments)
            self.set_choices('sample', samples)
            self.vars['experiment'].set(experiment)
            if sample in samples:
                self.vars['sample'].set(sample)
                self.log(f'研究プロジェクトから保存先を選択: {choice.project} / {choice.sample} → {choice.destination}')
            else:
                self.vars['sample'].set('')
                messagebox.showinfo('保存先サンプル',
                                    f'{choice.destination} はサーバーにまだありません。\n'
                                    '「保存先を新規追加」でサンプルフォルダを作ってから ② で追加してください。', parent=self)
            self.show_plan()
        self.run(work, done)

    def add_destination(self):
        if self.busy:
            return
        dialog = tk.Toplevel(self)
        dialog.title('保存先プロジェクト・サンプルの追加')
        dialog.transient(self)
        dialog.grab_set()
        root = self.vars['root'].get()
        experiment = tk.StringVar(value=self.vars['experiment'].get())
        samples = tk.StringVar()
        ttk.Label(dialog, text=f'保存先: {root}').grid(row=0, column=0, columnspan=2, padx=12, pady=8, sticky='w')
        ttk.Label(dialog, text='保存先プロジェクト（新規入力／既存から選択）').grid(row=1, column=0, padx=12, sticky='w')
        ttk.Combobox(dialog, textvariable=experiment, values=self.boxes['experiment']['values'], width=40).grid(row=1, column=1, padx=12, pady=6)
        ttk.Label(dialog, text='サンプル名（カンマ区切り）').grid(row=2, column=0, padx=12, sticky='w')
        ttk.Entry(dialog, textvariable=samples, width=43).grid(row=2, column=1, padx=12, pady=6)
        preview = DestinationPreview(dialog, root, experiment, samples)
        preview.grid(row=3, column=0, columnspan=2, padx=12, pady=8, sticky='nsew')
        dialog.columnconfigure(1, weight=1)
        dialog.rowconfigure(3, weight=1)
        ttk.Label(dialog, text='10k/100kのSample・Blank、raw data、T、stocked等を作成します。\n既存フォルダはそのまま利用します。サンプル名は必須です。').grid(row=4, column=0, columnspan=2, padx=12, pady=8, sticky='w')
        plan_frame = ttk.LabelFrame(dialog, text='サンプル台帳（作成したサンプルすべてに登録）', padding=8)
        plan_frame.grid(row=5, column=0, columnspan=2, padx=12, sticky='ew')
        new_plan = {}
        for n, (key, label, choices) in enumerate((('kind', 'サンプルの種類', PLAN_KINDS), ('bnal', 'BNAL', PLAN_BNAL))):
            ttk.Label(plan_frame, text=label).grid(row=0, column=n * 2, padx=(0, 4), sticky='w')
            new_plan[key] = tk.StringVar(value=choices[0])
            ttk.Combobox(plan_frame, textvariable=new_plan[key], values=choices, state='readonly', width=10).grid(
                row=0, column=n * 2 + 1, padx=(0, 16))

        def create():
            if self.busy:
                return
            ex = experiment.get().strip()
            names = list(dict.fromkeys(n.strip() for n in samples.get().split(',') if n.strip()))
            overlap = [name for name in preview.names if name.casefold() in {n.casefold() for n in names}]
            if preview.loaded_for == ex and overlap and not messagebox.askyesno(
                    '既存サンプルの確認', '次のサンプルは既に存在します。\n' + '、'.join(overlap) +
                    '\n\n既存フォルダを利用して続けますか？', parent=dialog):
                return
            def done(result):
                experiments, sample_names = result
                self.vars['root'].set(root)
                self.set_choices('experiment', experiments)
                self.vars['experiment'].set(ex)
                self.set_choices('sample', sample_names)
                self.vars['sample'].set(names[0])
                self.current = None
                self.log(f'保存先フォルダ作成完了: {Path(root) / ex} / {", ".join(names)}')
                if (new_plan['kind'].get(), new_plan['bnal'].get()) != (PLAN_KINDS[0], PLAN_BNAL[0]):
                    for key, var in new_plan.items():
                        self.plan_vars[key].set(var.get())
                    self.save_plan(ex, names)
                else:
                    self.show_plan()
                if dialog.winfo_exists():
                    dialog.destroy()
            self.run(lambda: core.create_destinations(root, ex, names), done)

        ttk.Button(dialog, text='フォルダ作成', command=create).grid(row=6, column=0, padx=12, pady=12, sticky='w')

    def read_plan(self):
        """The sample ledger, or {} with a log line when it cannot be read (never stops the transfer work)."""
        try:
            for copy in sample_plan.conflicted_copies():
                self.log(f'サンプル台帳に同期の競合コピーがあります。内容を確認してまとめてください: {copy}')
            return sample_plan.load()
        except (OSError, ValueError) as exc:
            self.log(f'サンプル台帳を読めません: {exc}')
            return {}

    def show_plan(self):
        """Show the ledger entry of the chosen destination sample."""
        v = self.values()
        ready = bool(v['experiment'] and v['sample'])
        for key in ('kind', 'bnal'):
            self.boxes['plan_' + key].configure(state='readonly' if ready else 'disabled')
        if not ready:
            for var in self.plan_vars.values():
                var.set('')
            self.plan_status.configure(text='保存先サンプルを選ぶと表示します')
            return
        entry = self.read_plan().get(sample_plan.key(v['experiment'], v['sample']), {})
        kind, bnal = plan_choices(entry)
        self.plan_vars['kind'].set(kind)
        self.plan_vars['bnal'].set(bnal)
        self.plan_status.configure(
            text=f"最終更新 {entry['updated_at'][:16].replace('T', ' ')}（{entry.get('updated_by', '')}）"
            if entry.get('updated_at') else '台帳に未登録（選ぶと登録します）')

    def save_plan(self, experiment=None, samples=None):
        """Write the two choices for the destination sample (or the given new samples) to the ledger."""
        v = self.values()
        experiment = experiment or v['experiment']
        samples = samples or [v['sample']]
        fields = plan_fields(self.plan_vars['kind'].get(), self.plan_vars['bnal'].get())
        try:
            sample_plan.update({sample_plan.key(experiment, s): fields for s in samples})
        except (OSError, ValueError) as exc:
            messagebox.showerror('サンプル台帳', f'台帳に保存できませんでした。\n{exc}')
            return
        self.log(f"サンプル台帳を更新: {experiment} / {', '.join(samples)} → "
                 f"{self.plan_vars['kind'].get()}・BNAL {self.plan_vars['bnal'].get()}")
        self.show_plan()
        if self.sets:
            self.render_sets()

    def samples(self, event=None, restore_sample=''):
        if self.busy:
            return
        v = self.values()
        self.vars['sample'].set('')
        self.boxes['sample']['values'] = ()
        def done(names):
            self.set_choices('sample', names)
            if restore_sample in names:
                self.vars['sample'].set(restore_sample)
            self.show_plan()
        self.run(lambda: sorted(p.name for p in (Path(v['root'])/v['experiment']).iterdir() if p.is_dir()), done)

    def source_root(self, v):
        return Path(self.machine_data[v['machine']]['Tmp_backup' if v['selection']=='Recent_Data' else 'SQ_backup'])

    def clear_sources(self, text):
        self.source_histories = {}
        self.source_paths = {}
        self.source_context = None
        self.tree.delete(*self.tree.get_children())
        self.history_tree.delete(*self.history_tree.get_children())
        self.history_label.configure(text='実験IDを選択すると保存履歴を表示します。')
        self.source_label.configure(text=text, foreground=ui_theme.TEXT)

    def hourly_listing(self, v, root):
        """毎時の一覧（AXN upload-inventory）を、前回の一覧と同じ形にする。件数は①で数えた分だけ前回の一覧から補う。

        毎時の一覧がない・場所が装置表と違う・半日より古いときは None（従来の前回の一覧を使う）。"""
        inventory = sq_status.read_inventory(v['machine'], v['selection'])
        if (not inventory or ex_info_links.path_key(inventory.root) != ex_info_links.path_key(root)
                or not inventory.scanned or (datetime.now() - inventory.scanned).total_seconds() > 12 * 3600):
            return None
        cached = source_cache.load(v['machine'], v['selection']) or {}
        counts = {row[0]: row[1:3] for row in cached.get('folders', [])} if cached.get('root') == str(root) else {}
        names = sorted(inventory.experiments, reverse=True)
        return dict(updated=inventory.scanned.strftime(source_cache.FORMAT), root=str(root),
                    hourly=inventory.writer, counted=sum(n in counts for n in names),
                    folders=[[n, *counts.get(n, ('—', '—'))] for n in names])

    def refresh_status(self):
        """0. 整理の状況を読み直す（作業スレッドで。busy にはしないので、ほかの処理と並べてよい）。"""
        machines = {code: dict(row) for code, row in getattr(self, 'machine_data', {}).items()}
        if not machines:
            return
        v = self.values()

        def work():
            try:
                history = core.history(v['legacy'], v['local'])
                transferred = {(r[2], r[6]) for r in history}
                destinations = {}
                for r in history:
                    destinations.setdefault((r[2], r[6]), set()).add(f'{r[7]} / {r[8]}')
                result = (sq_status.all_status(machines, transferred), destinations, datetime.now())
            except Exception as exc:
                result = exc
            self.events.put(('status', result))
        threading.Thread(target=work, daemon=True).start()
        if not getattr(self, 'status_timer', None):
            self.status_timer = self.after(15 * 60 * 1000, self.timed_status)

    def timed_status(self):
        self.status_timer = None
        self.refresh_status()

    def show_status(self, result):
        if isinstance(result, Exception):
            self.log(f'整理の状況を読めません: {result}')
            return
        self.statuses, self.status_destinations, self.status_time = result
        for child in self.status_chips.winfo_children():
            child.destroy()
        colors = {0: ui_theme.row('success', 0.18), 1: ui_theme.row('warning', 0.32), 2: ui_theme.row('danger', 0.4)}
        idle = [s for s in self.statuses if sq_status.is_idle(s)]
        shown = [s for s in self.statuses if s not in idle]
        if idle:
            tk.Label(self.status_chips, text='・'.join(s.machine for s in idle) + '\nRecent なし・容量の記録なし',
                     justify='left', anchor='w', background=colors[0], foreground=ui_theme.MUTED,
                     padx=8, pady=3, font=(ui_theme.UI, 9))
        for status in shown:
            chip = tk.Label(self.status_chips, text=sq_status.chip_text(status), justify='left', anchor='w',
                            background=colors[status.level], foreground=ui_theme.TEXT, padx=8, pady=3,
                            font=(ui_theme.UI, 9), cursor='hand2')
            chip.bind('<Button-1>', lambda event, m=status.machine: self.choose_recent(m))
            chip.tooltip_text = ' / '.join(status.reasons)
            chip.bind('<Enter>', lambda event, c=chip: self.progress_text.set(f'整理の状況：{c.tooltip_text}'))
        self.layout_status_chips()
        if self.status_window is not None and self.status_window.winfo_exists():
            self.fill_status_window()

    def layout_status_chips(self):
        chips = self.status_chips.winfo_children()
        chips = chips[1:] + chips[:1] if chips and getattr(chips[0], 'cget', None) and chips[0].cget('cursor') != 'hand2' else chips
        if not chips:
            return
        width = max(1, self.status_chips.winfo_width())
        chip_width = max(c.winfo_reqwidth() for c in chips) + 4
        per_row = max(1, width // chip_width)
        for n, chip in enumerate(chips):
            chip.grid(row=n // per_row, column=n % per_row, sticky='nsew', padx=2, pady=2)

    def choose_recent(self, machine):
        """装置の状況を押したら、その装置の Recent_Data を 1. に出す。"""
        if self.busy or machine not in getattr(self, 'machine_labels', {}):
            return
        self.vars['machine'].set(self.machine_labels[machine])
        self.vars['selection'].set('Recent_Data')
        self.show_cached_sources()

    def open_status_window(self):
        if self.status_window is not None and self.status_window.winfo_exists():
            self.status_window.deiconify()
            self.status_window.lift()
            return
        window = self.status_window = tk.Toplevel(self)
        window.title('整理の状況（測定PCの空き・Recent_Data・移せる実験）')
        window.geometry('1250x640')
        self.status_note = ttk.Label(window, style='Muted.TLabel', wraplength=1200, justify='left')
        self.status_note.pack(anchor='w', padx=10, pady=(8, 4))
        split = tk.PanedWindow(window, orient='vertical', sashwidth=6, sashrelief='flat',
                               background=ui_theme.BORDER, borderwidth=0, opaqueresize=True)
        split.pack(fill='both', expand=True, padx=10, pady=(0, 10))
        upper, lower = ttk.Frame(split), ttk.Frame(split)
        split.add(upper, minsize=150, stretch='always')
        split.add(lower, minsize=150, stretch='always')
        machine_columns = [('level', '判定', 60), ('machine', '装置', 60), ('free', 'PCの空き（残り日数）', 230),
                           ('disk_at', '容量の記録', 95), ('recent', 'Recent_Data', 120), ('untransferred', '未転送', 120),
                           ('movable', '移せる（転送済み）', 130), ('listed', '一覧の時刻', 95), ('reasons', '理由', 420)]
        self.status_tree = self.status_table(upper, machine_columns, 8)
        self.status_tree.bind('<<TreeviewSelect>>', lambda event: self.fill_status_experiments())
        self.status_label = ttk.Label(lower)
        self.status_label.pack(anchor='w', pady=(4, 2))
        experiment_columns = [('state', '状態', 80), ('name', '実験ID', 330), ('size', '容量', 80), ('days', '測定から', 80),
                              ('destination', '転送先（履歴：プロジェクト / サンプル）', 520)]
        self.status_experiments = self.status_table(lower, experiment_columns, 12)
        self.status_experiments.tag_configure('movable', background=ui_theme.row('success', 0.22), foreground=ui_theme.TEXT)
        self.status_experiments.tag_configure('old', background=ui_theme.row('warning', 0.22), foreground=ui_theme.TEXT)
        self.fill_status_window()

    def status_table(self, parent, columns, height):
        frame = ttk.Frame(parent)
        frame.pack(fill='both', expand=True)
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        tree = ttk.Treeview(frame, columns=[c[0] for c in columns], show='headings', height=height, selectmode='browse')
        for key, title, width in columns:
            tree.heading(key, text=title)
            tree.column(key, width=width, stretch=key in ('reasons', 'destination', 'name'))
        tree.grid(row=0, column=0, sticky='nsew')
        self.add_scrollbars(frame, tree)
        return tree

    def fill_status_window(self):
        when = getattr(self, 'status_time', None)
        self.status_note.configure(text=(
            f"読み込み {when:%m/%d %H:%M}。" if when else '') +
            'PCの空きは測定PCの AXN が毎時記録した最後の値、Recent_Data は毎時の一覧（AXN upload-inventory）です。'
            '「移せる」は転送履歴にある実験で、Archived_Data（data\\AN*）へ移すと測定PCの容量が戻ります。移す作業は AXN で行います'
            '（PC・backup・data\\AN* を照合してから移す）。'
            f'判定：このままの速さ（直近{sq_status.RATE_DAYS}日でいちばん空きが減った日の量。'
            f'少なくとも1日{sq_status.MIN_DAILY_GB:.0f}GBと見込む）で、あと{sq_status.DAYS_WATCH:.0f}日未満で満杯か'
            f'空き{sq_status.FREE_WATCH:.0f}%未満、または{sq_status.UNTRANSFERRED_DAYS}日を過ぎた未転送があれば「注意」。'
            f'あと{sq_status.DAYS_LOW:.0f}日未満か空き{sq_status.FREE_LOW:.0f}%未満で「要対応」。')
        selected = self.status_tree.selection()
        keep = self.status_tree.item(selected[0], 'values')[1] if selected else ''
        self.status_tree.delete(*self.status_tree.get_children())
        for n, s in enumerate(self.statuses):
            d = s.disk
            self.status_tree.insert('', 'end', iid=s.machine, values=(
                sq_status.LEVELS[s.level], s.machine,
                f"{d['free_percent']:.0f}%（{d['free_gb']:.0f} / {d['total_gb']:.0f}GB・約{d['days_left']:.0f}日分）"
                if d else '記録なし',
                f"{d['time']:%m/%d %H:%M}" if d and d['time'] else '—',
                f'{s.recent_count}件・{sq_status.gb(s.recent_bytes)}' if s.root_ok else '—',
                f'{len(s.untransferred)}件' + (f'（最古{s.oldest_untransferred_days}日）'
                                              if s.oldest_untransferred_days is not None else ''),
                f'{len(s.movable)}件・{sq_status.gb(s.movable_bytes)}',
                f'{s.inventory.scanned:%m/%d %H:%M}' if s.inventory and s.inventory.scanned else '—',
                ' / '.join(s.reasons)))
        if self.statuses:
            target = keep if keep and self.status_tree.exists(keep) else self.statuses[0].machine
            self.status_tree.selection_set(target)
        self.fill_status_experiments()

    def fill_status_experiments(self):
        tree = self.status_experiments
        tree.delete(*tree.get_children())
        selected = self.status_tree.selection()
        status = next((s for s in self.statuses if selected and s.machine == selected[0]), None)
        if not status:
            self.status_label.configure(text='装置を選ぶと Recent_Data の実験を表示します')
            return
        now = getattr(self, 'status_time', None) or datetime.now()
        rows = [('移せる', n, size) for n, size in status.movable] + [('未転送', n, size) for n, size in status.untransferred]
        rows.sort(key=lambda r: (r[0] != '移せる', r[1]))
        for n, (state, name, size) in enumerate(rows):
            taken = sq_status.experiment_time(name)
            days = (now - taken).days if taken else None
            tag = 'movable' if state == '移せる' else 'old' if days is not None and days >= sq_status.UNTRANSFERRED_DAYS else ''
            tree.insert('', 'end', iid=str(n), values=(
                state, name, sq_status.gb(size), f'{days}日' if days is not None else '—',
                '、'.join(sorted(self.status_destinations.get((status.machine, name), ())))), tags=(tag,) if tag else ())
        self.status_label.configure(
            text=f'{status.machine} の Recent_Data：移せる {len(status.movable)}件・{sq_status.gb(status.movable_bytes)}'
                 f'（緑。AXN で Archived_Data へ移す）／未転送 {len(status.untransferred)}件'
                 f'（黄：{sq_status.UNTRANSFERRED_DAYS}日を過ぎたもの）')

    def show_cached_sources(self):
        """On machine/selection change, show the previous listing without rescanning."""
        v = self.values()
        if not v['machine'] or v['machine'] not in getattr(self, 'machine_data', {}):
            return self.clear_sources('装置を選択してください。')
        root = self.source_root(v)
        cached = self.hourly_listing(v, root) or source_cache.load(v['machine'], v['selection'])
        if not cached or cached.get('root') != str(root):
            return self.clear_sources(f'{root} — 前回の一覧はありません。「① コピー元一覧を更新」で取得してください。')
        if self.busy:
            return self.clear_sources(f'{root} — 処理中のため前回の一覧を表示できません。処理後に「① コピー元一覧を更新」を押してください。')
        self.sources(cached=cached)

    def ask_sources(self):
        """Show the previous listing first so an unchanged folder need not be rescanned."""
        v = self.values()
        if self.busy or not v['machine'] or not hasattr(self, 'machine_data'):
            return self.sources()
        cached = source_cache.load(v['machine'], v['selection'])
        if not cached or cached.get('root') != str(self.source_root(v)):
            return self.sources()
        dialog = tk.Toplevel(self)
        dialog.title('コピー元一覧の更新確認')
        dialog.transient(self)
        dialog.grab_set()
        folders = cached['folders']
        ttk.Label(dialog, text=f"{v['machine']} / {v['selection']}　前回更新：{cached['updated']}",
                  font=('', 11, 'bold')).pack(anchor='w', padx=12, pady=(12, 2))
        ttk.Label(dialog, text=f"{cached['root']} — {len(folders)}フォルダ（前回の内容）").pack(anchor='w', padx=12)
        stale = source_cache.is_stale(cached)
        if stale:
            ttk.Label(dialog, text=f"⚠ 前回の一覧は{cache_age_text(cached)}のものです。新しいフォルダや件数の変化は反映されていません。",
                      foreground=ui_theme.HUES['warning']).pack(anchor='w', padx=12, pady=(4, 0))
        frame = ttk.Frame(dialog)
        frame.pack(fill='both', expand=True, padx=12, pady=8)
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        tree = ttk.Treeview(frame, columns=('name', '10khz', '100khz'), show='headings', height=12)
        for column, title, width in [('name', '実験ID（測定フォルダ）', 420), ('10khz', '10kHz件数', 90), ('100khz', '100kHz件数', 90)]:
            tree.heading(column, text=title)
            tree.column(column, width=width, stretch=column == 'name', anchor='w' if column == 'name' else 'e')
        for row in folders:
            tree.insert('', 'end', values=row)
        tree.grid(row=0, column=0, sticky='nsew')
        self.add_scrollbars(frame, tree)
        ttk.Label(dialog, text='変更がなければ「前回の一覧を使う」を選んでください（履歴列は最新のCSVで表示します）。\n'
                              '新しい測定フォルダや測定途中のフォルダがある場合は「再取得して更新」を選んでください。').pack(anchor='w', padx=12)
        buttons = ttk.Frame(dialog)
        buttons.pack(fill='x', padx=12, pady=12)
        def choose(rescan):
            dialog.destroy()
            self.sources(cached=None if rescan else cached)
        # Lead with whichever choice fits the listing's age.
        reuse = ('前回の一覧を使う', lambda: choose(False))
        rescan = ('再取得して更新', lambda: choose(True))
        for n, (text, command) in enumerate([rescan, reuse] if stale else [reuse, rescan]):
            ttk.Button(buttons, text=text, style='Primary.TButton' if n == 0 else 'Conditional.TButton',
                       command=command).pack(side='left', padx=(0 if n == 0 else 8, 0))
        ttk.Button(buttons, text='キャンセル', command=dialog.destroy).pack(side='right')

    def sources_all(self, include_archived=False):
        if self.busy:
            return
        machines = {name: dict(config) for name, config in getattr(self, 'machine_data', {}).items()}
        if not machines:
            messagebox.showinfo('装置未登録', '装置CSVを読み込んでください。')
            return

        def done(results):
            failed = sum(not success for success, _ in results)
            self.log(f'コピー元一覧の一括更新完了: 成功 {len(results) - failed}件 / 失敗 {failed}件')
            self.show_cached_sources()
            if failed:
                messagebox.showwarning('コピー元一覧の一括更新',
                                       f'{failed}件を更新できませんでした。詳細は画面下のログで確認できます。')

        self.run(lambda: refresh_all_sources(machines, include_archived,
                                             lambda *event: self.events.put(event)), done)

    def sources(self, cached=None):
        v = self.values()
        if not v['machine'] or not hasattr(self, 'machine_data'):
            return
        root = self.source_root(v)
        def work():
            if cached:
                folders = [(root / row[0], tuple(row[1:3])) for row in cached['folders']]
                updated = cached['updated']
            else:
                found = sorted([p for p in root.iterdir() if p.is_dir()], reverse=True)
                folders = [(p, experiment_data_counts(p)) for p in found]
                try:
                    updated = source_cache.save(v['machine'], v['selection'], root,
                                                [(p.name, c) for p, c in folders])['updated']
                except OSError as exc:
                    updated = f'保存失敗: {exc}'
            return folders, core.history(v['legacy'], v['local']), updated, self.load_plans()
        def done(data):
            folders, history, updated, self.plans = data
            if (v['machine'], v['selection']) != (self.values()['machine'], self.vars['selection'].get()):
                return self.show_cached_sources()  # selection changed while loading
            self.clear_sources('')
            self.source_context = (v['machine'], v['selection'])
            for n,(p, counts) in enumerate(folders):
                records = [r for r in history if r[2]==v['machine'] and r[6]==p.name]
                self.source_histories[str(n)] = records
                self.tree.insert('', 'end', iid=str(n), values=(p.name, *counts, *history_summary(records),
                                                                core.plan_text(self.plans.get(p.name))),
                                 tags=('yes' if records else 'no',))
                self.source_paths[str(n)] = p
            stale = bool(cached) and source_cache.is_stale(cached)
            state = f'前回の一覧（{updated} 取得・{cache_age_text(cached)}）' if cached else f'一覧更新：{updated}'
            if cached and cached.get('hourly'):
                stale = False
                state = (f"毎時の一覧（{updated}・{cached['hourly']}）"
                         + ('' if cached.get('counted') == len(folders) else
                            f"　10kHz/100kHz件数は①で数えた{cached.get('counted', 0)}件だけ（— は未計数）"))
            if stale:
                state = f'⚠ {state} 最新ではありません。「① コピー元一覧を更新」→「再取得して更新」'
            self.source_label.configure(text=f'{root} — {state} — 黄色の行：履歴あり ／ 無地の行：履歴なし ／ 紫の行：セット登録済み',
                                        foreground=ui_theme.HUES['warning'] if stale else ui_theme.TEXT)
            self.mark_set_rows()
            self.log(f'コピー元一覧: {v["machine"]} / {v["selection"]} {len(folders)}フォルダ（{state}）')
        self.run(work, done)

    def load_plans(self):
        """Ex Info の計画（作業スレッドから呼ぶ）。読めなくても転送は手で続けられるので、ログに残して {} を返す。"""
        try:
            return ex_info_links.load_plans()
        except (OSError, ValueError) as exc:
            self.events.put(('log', f'計測の計画（{ex_info_links.LINKS}）を読めません: {exc}'))
            return {}

    def open_history_window(self):
        self.show_history()
        self.history_window.deiconify()
        self.history_window.lift()

    def show_history(self, event=None):
        selected = self.tree.selection()
        active = self.tree.focus()
        # Mouse release identifies the actual clicked row even during range selection.
        if event is not None and getattr(event, 'num', None) == 1:
            clicked = self.tree.identify_row(event.y)
            if clicked in selected:
                active = clicked
        if active not in selected:
            active = selected[-1] if selected else ''
        self.history_tree.delete(*self.history_tree.get_children())
        if not active:
            self.history_label.configure(text='実験IDを選択すると保存履歴を表示します。')
            return
        name = self.tree.item(active, 'values')[0]
        records = self.source_histories.get(active, [])
        self.history_label.configure(text=f'{len(selected)}件選択中 ／ 履歴表示：{name}（{len(records)}件）')
        for row in sorted(records, key=lambda r: r[0], reverse=True):
            self.history_tree.insert('', 'end', values=history_detail(row))

    def add_set(self):
        if self.busy:
            return
        self.current = None
        v = self.values()
        selected = self.tree.selection()
        if not selected or not all(v[k] for k in ('experiment','sample','uploader')):
            if selected and v['uploader']:
                self.boxes['experiment'].focus_set()
            messagebox.showinfo('選択不足', 'コピー元の実験ID・保存先・転送者を選択してください。')
            return
        if self.source_context != (v['machine'], v['selection']):
            messagebox.showinfo('一覧更新', 'コピー元一覧を更新してください。')
            return
        if Path(v['legacy']).resolve() == Path(v['local']).resolve():
            messagebox.showerror('設定', 'LabVIEW版CSVとPython版CSVは別のパスにしてください。')
            return
        dst = Path(v['root']) / v['experiment'] / v['sample']
        context = dict(uploader=self.people[v['uploader']], machine=v['machine'], selection=v['selection'], kind=v['kind'])
        if self.sets and (v['legacy'], v['local']) != (self.sets[0]['legacy'], self.sets[0]['local']):
            messagebox.showerror('履歴設定', '同じ一括処理では履歴CSVの設定を統一してください。')
            return
        sources = [self.source_paths[s] for s in selected]
        registered = self.registered_sources()
        same = [p.name for p in sources if any(n for n in registered.get(p, [])
                                              if self.sets[n - 1]['target'] == dst
                                              and self.sets[n - 1]['context']['kind'] == v['kind'])]
        if same:
            messagebox.showerror('登録済み', '同じ保存先・区分に、すでに登録済みのコピー元があります。\n'
                                 + '\n'.join(same[:10]) + ('\n…' if len(same) > 10 else ''))
            return
        check, mismatched = core.name_check(sources, v['sample'])
        if mismatched and not messagebox.askyesno(
                '名前の照合', f'コピー元フォルダ名のサンプル名と保存先サンプル名（{v["sample"]}）が一致しません。\n'
                + f'{check}\n\n' + '\n'.join(mismatched[:10]) + ('\n…' if len(mismatched) > 10 else '')
                + '\n\nこのまま追加しますか？（意図して別名にする場合は「はい」）'):
            return
        different = core.plan_mismatches(sources, self.plans, v['root'], v['experiment'], v['sample'], v['kind'])
        if different and not messagebox.askyesno(
                '計画との照合', f'選択した保存先（{dst} [{v["kind"]}]）は、計測時に Ex Info で決めた送り先と違います。\n\n'
                + '\n'.join(f'{name}\n　計画: {text}' for name, text in different[:8]) + ('\n…' if len(different) > 8 else '')
                + '\n\nこのまま追加しますか？（計画どおりに送るなら「いいえ」→「計画どおりにセットへ追加」）'):
            return
        again = [f"{p.name}（セット{', '.join(map(str, registered[p]))}）" for p in sources if p in registered]
        if again and not messagebox.askyesno(
                '登録済みのコピー元', f'選択したコピー元のうち {len(again)} 件は、すでにセットに登録済みです。\n'
                + '\n'.join(again[:10]) + ('\n…' if len(again) > 10 else '')
                + '\n\n別の保存先として追加しますか？'):
            return
        context['plans'] = {p.name: self.plans[p.name] for p in sources if p.name in self.plans}
        self.sets.append(dict(sources=sources, target=dst, context=context, legacy=v['legacy'], local=v['local']))
        self.refresh_sets()

    def add_planned_sets(self):
        """選んだ実験を、Ex Info の計画の送り先ごとにセットへ追加する（送り先フォルダがなければ確認して作る）。"""
        if self.busy:
            return
        self.current = None
        v = self.values()
        selected = self.tree.selection()
        if not selected or not v['uploader']:
            messagebox.showinfo('選択不足', 'コピー元の実験IDと転送者を選択してください。')
            return
        if self.source_context != (v['machine'], v['selection']):
            messagebox.showinfo('一覧更新', 'コピー元一覧を更新してください。')
            return
        if Path(v['legacy']).resolve() == Path(v['local']).resolve():
            messagebox.showerror('設定', 'LabVIEW版CSVとPython版CSVは別のパスにしてください。')
            return
        if self.sets and (v['legacy'], v['local']) != (self.sets[0]['legacy'], self.sets[0]['local']):
            messagebox.showerror('履歴設定', '同じ一括処理では履歴CSVの設定を統一してください。')
            return
        sources = [self.source_paths[s] for s in selected]
        groups, skipped = core.plan_groups(sources, self.plans, self.boxes['root']['values'])
        registered = self.registered_sources()
        for (root, experiment, sample, kind), paths in list(groups.items()):
            target = Path(root) / experiment / sample
            same = [p for p in paths if any(self.sets[n - 1]['target'] == target and self.sets[n - 1]['context']['kind'] == kind
                                            for n in registered.get(p, []))]
            skipped += [(p.name, f'同じ保存先・区分のセットに登録済み（{target} [{kind}]）') for p in same]
            groups[(root, experiment, sample, kind)] = [p for p in paths if p not in same]
        groups = {key: paths for key, paths in groups.items() if paths}
        skipped_text = ('\n\n計画どおりに追加できないもの（手で保存先を選んで「②」で追加してください）:\n'
                        + '\n'.join(f'・{name}: {reason}' for name, reason in skipped[:12])
                        + ('\n…' if len(skipped) > 12 else '')) if skipped else ''
        if not groups:
            messagebox.showinfo('計画どおりにセットへ追加', '計画どおりに追加できる実験IDはありません。' + skipped_text)
            return
        uploader, machine, selection = self.people[v['uploader']], v['machine'], v['selection']
        targets = [Path(root) / experiment / sample for root, experiment, sample, _ in groups]

        def checked(missing):
            lines = [f'・{Path(root) / experiment / sample} [{kind}] ← {len(paths)}件の実験ID'
                     for (root, experiment, sample, kind), paths in groups.items()]
            text = f'次の {len(groups)} セットを追加します。\n' + '\n'.join(lines)
            if missing:
                text += ('\n\nまだサーバーにない送り先サンプルフォルダ（10k/100k の Sample・Blank、T などのいつものツリーを作ります）:\n'
                         + '\n'.join(f'・{m}' for m in missing))
            if not messagebox.askyesno('計画どおりにセットへ追加', text + skipped_text + '\n\n' +
                                       ('フォルダを作ってから追加しますか？' if missing else '追加しますか？')):
                return

            def created(_):
                for (root, experiment, sample, kind), paths in groups.items():
                    context = dict(uploader=uploader, machine=machine, selection=selection, kind=kind,
                                   plans={p.name: self.plans[p.name] for p in paths})
                    self.sets.append(dict(sources=paths, target=Path(root) / experiment / sample, context=context,
                                          legacy=v['legacy'], local=v['local']))
                if missing:
                    self.log('保存先フォルダ作成完了: ' + ' / '.join(map(str, missing)))
                self.log(f'計画どおりにセットへ追加: {len(groups)}セット・{sum(map(len, groups.values()))}件の実験ID'
                         + (f'（追加できなかった実験ID {len(skipped)}件）' if skipped else ''))
                self.refresh_sets()

            def create():
                for target in missing:
                    core.create_destinations(target.parent.parent, target.parent.name, [target.name])
            self.run(create, created)

        self.run(lambda: core.missing_destinations(targets), checked)

    def registered_sources(self):
        """{コピー元のパス: [登録されているセット番号, ...]}"""
        registered = {}
        for number, spec in enumerate(self.sets, start=1):
            for path in spec['sources']:
                registered.setdefault(path, []).append(number)
        return registered

    def mark_set_rows(self):
        """セットに登録済みのコピー元の行を紫にする（それ以外は履歴の有無で色分け）。"""
        registered = self.registered_sources()
        for iid, path in getattr(self, 'source_paths', {}).items():
            if self.tree.exists(iid):
                tag = 'in_set' if path in registered else 'yes' if self.source_histories.get(iid) else 'no'
                self.tree.item(iid, tags=(tag,))

    def close_plan_window(self):
        window = getattr(self, 'plan_window', None)
        if window is not None and window.winfo_exists():
            window.destroy()
        self.plan_window = None

    def open_sets_window(self):
        if self.busy:
            messagebox.showinfo('処理中', '処理が終わってから登録内容を編集してください。', parent=self)
            return
        self.close_plan_window()
        window = tk.Toplevel(self)
        window.title('登録した組み合わせの編集')
        window.transient(self)
        window.geometry(f'{min(1200, self.winfo_screenwidth() - 80)}x{min(560, self.winfo_screenheight() - 100)}')
        window.grab_set()
        window.columnconfigure(0, weight=1)
        window.rowconfigure(2, weight=1)
        ttk.Label(window, text='削除する組み合わせを選択してください（Ctrl / Shiftで複数選択）。ファイルは削除されません。').grid(
            row=0, column=0, sticky='w', padx=12, pady=8)
        status = ttk.Label(window)
        status.grid(row=1, column=0, sticky='w', padx=12)
        frame = ttk.Frame(window)
        frame.grid(row=2, column=0, sticky='nsew', padx=12, pady=8)
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        tree = ttk.Treeview(frame, columns=('set', 'source', 'target', 'kind'), show='headings', selectmode='extended')
        for key, title, width in [('set', 'セット', 60), ('source', 'コピー元の実験ID', 380),
                                  ('target', '保存先サンプル', 500), ('kind', '計測区分', 90)]:
            tree.heading(key, text=title)
            tree.column(key, width=width)
        tree.grid(row=0, column=0, sticky='nsew')
        self.add_scrollbars(frame, tree)

        def render():
            tree.delete(*tree.get_children())
            for n, spec in enumerate(self.sets):
                for i, source in enumerate(spec['sources']):
                    tree.insert('', 'end', iid=f'{n}:{i}', values=(n + 1, source, spec['target'], spec['context']['kind']))
            status.configure(text=f'{len(self.sets)}セット / {len(tree.get_children())}組み合わせ')

        def remove():
            if self.busy:
                messagebox.showinfo('処理中', '集計が終わってから編集してください。', parent=window)
                return
            selected = tree.selection()
            if not selected:
                messagebox.showinfo('削除する組み合わせ', '一覧から削除する組み合わせを選択してください。', parent=window)
                return
            self.sets = core.remove_registered_sources(self.sets, [tuple(map(int, key.split(':'))) for key in selected])
            self.refresh_sets()
            render()
            status.configure(text=status.cget('text') + '　変更しました。「③ コピー予定作成」で再作成してください。')

        buttons = ttk.Frame(window)
        buttons.grid(row=3, column=0, sticky='ew', padx=12, pady=(0, 12))
        ttk.Button(buttons, text='選択した組み合わせを登録から削除', style='Conditional.TButton', command=remove).pack(side='left')
        ttk.Button(buttons, text='すべて選択', command=lambda: tree.selection_set(tree.get_children())).pack(side='left', padx=8)
        ttk.Button(buttons, text='閉じる', command=window.destroy).pack(side='right')
        tree.bind('<Delete>', lambda event: remove())
        render()

    def open_plan_window(self):
        rows = [self.plan_tree.item(iid) for iid in self.plan_tree.get_children()]
        if not rows:
            messagebox.showinfo('コピー予定', '「コピー予定作成」で予定を作成してください。', parent=self)
            return
        window = getattr(self, 'plan_window', None)
        if window is not None and window.winfo_exists():
            window.deiconify()
            window.lift()
            window.focus_set()
            return
        window = self.plan_window = tk.Toplevel(self)
        window.title('コピー予定・重複スキップの確認')
        window.geometry(f'{min(1500, self.winfo_screenwidth() - 80)}x{min(850, self.winfo_screenheight() - 100)}')
        window.rowconfigure(2, weight=1)
        window.columnconfigure(0, weight=1)
        ttk.Label(window, text=self.plan_label.cget('text')).grid(row=0, column=0, sticky='w', padx=10, pady=8)
        toolbar = ttk.Frame(window)
        toolbar.grid(row=1, column=0, sticky='ew', padx=10, pady=(0, 8))
        ttk.Label(toolbar, text='表示：').pack(side='left')
        selected = tk.StringVar(value='すべて')
        choices = ttk.Combobox(toolbar, textvariable=selected, state='readonly',
                               values=('すべて', 'コピー予定', '重複スキップ予定', '競合（コピー不可）', 'コピー完了', '既存一致スキップ', '既存未検証スキップ', '停止箇所', '未処理'), width=24)
        choices.pack(side='left')
        count_label = ttk.Label(toolbar)
        count_label.pack(side='left', padx=12)
        ttk.Button(toolbar, text='閉じる', command=self.close_plan_window).pack(side='right')
        ttk.Button(toolbar, text='登録内容を編集…', command=self.open_sets_window).pack(side='right', padx=8)
        frame = ttk.Frame(window)
        frame.grid(row=2, column=0, sticky='nsew', padx=10, pady=(0, 10))
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        columns = tuple(self.plan_tree['columns'])
        tree = ttk.Treeview(frame, columns=columns, show='headings', height=24)
        widths = {'set': 60, 'action': 84, 'rate': 64, 'source': 644, 'destination': 612}
        for column in columns:
            tree.heading(column, text=self.plan_tree.heading(column, 'text'))
            tree.column(column, width=widths[column], minwidth=widths[column], stretch=False)
        # Keep the reference layout when dragging column separators as well.
        tree.bind('<Button-1>', lambda event: 'break' if tree.identify_region(event.x, event.y) == 'separator' else None)
        for tag in ('new', 'skip', 'conflict', 'pending'):
            tree.tag_configure(tag, background=self.plan_tree.tag_configure(tag, 'background'), foreground=ui_theme.TEXT)
        tree.grid(row=0, column=0, sticky='nsew')
        self.add_scrollbars(frame, tree)
        def render(event=None):
            tree.delete(*tree.get_children())
            visible = [row for row in rows if selected.get() == 'すべて' or row['values'][1] == selected.get()]
            for row in visible:
                tree.insert('', 'end', values=row['values'], tags=row['tags'])
            count_label.configure(text=f'{len(visible)}ファイル表示（TXTを含む）')
        choices.bind('<<ComboboxSelected>>', render)
        window.protocol('WM_DELETE_WINDOW', self.close_plan_window)
        render()

    def refresh_sets(self):
        self.allow_name_mismatch.set(False)
        self.close_plan_window()
        self.current = None
        self.plan_tree.delete(*self.plan_tree.get_children())
        self.plan_label.configure(text='コピー予定：登録内容が変更されました。再作成してください。')
        self.render_sets()

    def render_sets(self):
        """登録表を描き直し、件数を集計し直す（コピー予定・結果の表示には触れない）。"""
        self.batch_tree.delete(*self.batch_tree.get_children())
        self.mark_set_rows()
        plan = self.read_plan()
        self.registration_summary.configure(text=f'3. 登録した組み合わせ：{len(self.sets)}セット / '
            f'{sum(len(spec["sources"]) for spec in self.sets)}計測フォルダ — 別のサンプルも②で追加できます。全セットを③で予定作成→⑤で一括コピー。')
        for n, spec in enumerate(self.sets):
            c = spec['context']
            check, mismatched = core.name_check(spec['sources'], Path(spec['target']).name)
            self.batch_tree.insert('', 'end', iid=str(n), values=(n+1, '', len(spec['sources']), ' / '.join(p.name for p in spec['sources']), f"{spec['target']} [{c['kind']}]",
                                                                     core.plan_state(spec['sources'], c.get('plans', {}), spec['target'], c['kind']),
                                                                     plan_summary(plan.get(sample_plan.key(Path(spec['target']).parent.name, Path(spec['target']).name), {})),
                                                                     check, *('集計中',)*4, '未確認', '未確認', c['uploader']),
                                   tags=('name_mismatch',) if mismatched else ())
        if self.sets:
            specs = list(self.sets)
            def done(results):
                for n, (counts, _) in enumerate(results):
                    for key, count in zip(('source10','target10','source100','target100'), counts):
                        self.batch_tree.set(str(n), key, count)
            self.run(lambda: [core.inspect_set_data(spec) for spec in specs], done)

    def check_set_duplicates(self, quick=False):
        if self.busy or not self.sets:
            return
        specs = list(self.sets)
        for iid in self.batch_tree.get_children():
            self.batch_tree.set(iid, 'duplicates', '確認中')
            self.batch_tree.set(iid, 'nonduplicates', '確認中')
        self.log('簡易チェック：同じサイズのTDMSの先頭・中央・末尾を各64KiB比較します。部分一致のため、結果は重複候補です。' if quick else '保存元と保存先のTDMSをサイズ・SHA-256で照合します。大容量データでは時間がかかります。')
        def done(results):
            for n, (counts, duplicates, warnings) in enumerate(results):
                for warning in warnings:
                    self.log(f'セット {n+1} 保存先注意: {warning}')
                for key, count in zip(('source10','target10','source100','target100'), counts):
                    self.batch_tree.set(str(n), key, count)
                unique = {(rate, source) for rate, source, _ in duplicates}
                label = '重複候補' if quick else '重複'
                self.batch_tree.set(str(n), 'duplicates', f'{label} {len(unique)}件')
                remaining = counts[0] + counts[2] - len(unique)
                self.batch_tree.set(str(n), 'nonduplicates', f'{remaining}件（簡易）' if quick else f'{remaining}件')
                self.log(f'セット {n+1}: {label}の保存元TDMS {len(unique)}件')
                self.log(f"  名前の照合: {core.name_check(specs[n]['sources'], Path(specs[n]['target']).name)[0]}")
                self.log(f'  重複なしTDMS: {remaining}件' + ('（簡易チェック結果）' if quick else ''))
                for rate, source, dest in duplicates:
                    self.log(f'  {rate}: {source} → {dest}')
            notices = list(dict.fromkeys(w for _, _, warnings in results for w in warnings))
            if notices:
                messagebox.showwarning('保存先の注意事項', '\n\n'.join(notices), parent=self)
        def work():
            results = []
            for spec in specs:
                counts, duplicates = core.inspect_set_data(spec, True, self.progress, quick=quick)
                warnings = core.destination_warnings(spec['target'], spec['context']['kind'])
                results.append((counts, duplicates, warnings))
            return results
        self.run(work, done)

    def remove_set(self):
        if self.busy:
            return
        if not self.batch_tree.selection():
            self.open_sets_window()
            return
        for n in sorted((int(s) for s in self.batch_tree.selection()), reverse=True):
            del self.sets[n]
        self.refresh_sets()

    def preview(self):
        if self.busy or not self.sets:
            return
        self.allow_name_mismatch.set(False)
        self.close_plan_window()
        self.current = None
        specs = list(self.sets)
        self.output.delete('1.0','end')
        self.plan_tree.delete(*self.plan_tree.get_children())
        self.plan_label.configure(text='コピー予定を作成中…')
        self.log('重複候補を全内容照合してコピー予定を作成します。')
        def done(jobs):
            self.current = jobs
            new_count = skip_count = conflict_count = 0
            set_counts = {n: [0, 0, 0] for n in range(1, len(specs) + 1)}
            for number, plan, _ in jobs:
                for item in plan.items:
                    if item.status in ('内容重複スキップ', 'コピー済み'):
                        action, tag = '重複スキップ予定', 'skip'
                    elif item.status == '競合':
                        action, tag = '競合（コピー不可）', 'conflict'
                    else:
                        action, tag = 'コピー予定', 'new'
                    kind = 'raw data' if item.raw else '10kHz' if item.source.parent.name in ('EXSV', 'T') else '100kHz'
                    self.plan_tree.insert('', 'end', values=(number, action, kind, str(item.source), str(item.destination)), tags=(tag,))
                    if not item.raw and item.source.suffix.lower() == '.tdms':
                        new_count += tag == 'new'
                        skip_count += tag == 'skip'
                        conflict_count += tag == 'conflict'
                        set_counts[number][0] += tag == 'new'
                        set_counts[number][1] += tag == 'skip'
                        set_counts[number][2] += tag == 'conflict'
            for number, (new, skipped, conflicts) in set_counts.items():
                self.batch_tree.set(str(number - 1), 'duplicates', f'解析対象：重複 {skipped}件')
                self.batch_tree.set(str(number - 1), 'nonduplicates', f'解析対象：{new}件' + (f'／競合 {conflicts}件' if conflicts else ''))
            self.plan_label.configure(text=f'{len(specs)}セット / 全{sum(len(p.items) for _, p, _ in jobs)}ファイル（raw data含む）　'
                f'解析用TDMS：コピー予定 {new_count}件 ／ 重複 {skip_count}件 ／ 競合 {conflict_count}件')
            lines = []
            for number, p, spec in jobs:
                lines.append(f'セット {number}: {p.source} → {p.target} [{spec["context"]["kind"]}]')
                lines.extend('警告: ' + w for w in p.warnings)
                for rate, nums in p.numbers.items():
                    lines.append(f'{rate}: {min(nums) if nums else "-"} ～ {max(nums) if nums else "-"}')
                lines.extend(f'{i.status}: {i.source} → {i.destination}' for i in p.items)
                lines.append(f'合計 {len(p.items)} / 新規 {sum(i.status=="新規" for i in p.items)} / 既存・未検証 {sum(i.status=="既存（内容未検証）" for i in p.items)} / 競合 {sum(i.status=="競合" for i in p.items)}')
            self.log('\n'.join(lines))
            self.details_tabs.select(self.plan_frame)
            notices = list(dict.fromkeys(
                warning for _, p, _ in jobs for warning in p.warnings
                if warning.startswith(('退避ファイルあり', '解析進行中'))))
            if notices:
                messagebox.showwarning('保存先の注意事項', '\n\n'.join(notices), parent=self)
        def work():
            jobs = core.plan_batch(specs, progress=self.progress)
            return core.review_batch_duplicates(jobs, self.progress)
        self.run(work, done)

    def copy(self):
        if self.pc['role'] != 'transfer':
            messagebox.showinfo('操作・閲覧モード', 'このPCではコピーを実行できません。')
            return
        reason = self.copy_block_reason()
        if reason:
            messagebox.showinfo('コピー開始の確認', reason, parent=self)
            return
        jobs = self.current
        for _, _, spec in jobs:
            spec['context'].update(pc_id=self.pc['pc_id'], pc_name=self.pc['display_name'])
        if not messagebox.askyesno('一括コピー開始', f'{len(self.sets)} セット / {len(jobs)} 件の実験IDを登録済みの保存先へコピーします。\n解析用ファイルは全内容が一致する保存先ファイルがあればスキップします。\nraw dataは測定フォルダ（実験ID）単位で保存します。開始しますか？'):
            return
        self.job_states = {number: (set_no, '待機') for number, (set_no, _, _) in enumerate(jobs, 1)}
        for set_no in {set_no for set_no, _ in self.job_states.values()}:
            self.paint_set_state(set_no)
        def work():
            return core.execute_batch(jobs, lambda s: self.events.put(('log',s)), progress=self.progress,
                                      on_state=lambda *state: self.events.put(('set_state', *state)))
        def done(results):
            self.current = None
            self.refresh_status()   # 転送済みが増えると「移せる」も増える
            failed = any(r[3] == '失敗（以降停止）' for r in results)
            self.progress_text.set('一括処理停止（結果ログを確認）' if failed else '一括処理終了')
            self.close_plan_window()
            self.plan_tree.delete(*self.plan_tree.get_children())
            counts = {}
            for number, plan, _ in jobs:
                for item in plan.items:
                    status = getattr(item, 'execution_status', '未処理')
                    counts[status] = counts.get(status, 0) + 1
                    tag = 'new' if status == 'コピー完了' else 'skip' if status in ('既存一致スキップ', '既存未検証スキップ') else 'conflict' if status == '停止箇所' else 'pending'
                    kind = 'raw data' if item.raw else '10kHz' if item.source.parent.name in ('EXSV', 'T') else '100kHz'
                    self.plan_tree.insert('', 'end', values=(number, status, kind, str(item.source), str(item.destination)), tags=(tag,))
            summary = '実行結果（全ファイル）：' + ' ／ '.join(f'{label} {counts.get(label, 0)}件' for label in ('コピー完了', '既存一致スキップ', '既存未検証スキップ', '停止箇所', '未処理'))
            self.plan_label.configure(text=summary)
            self.log(summary)
            self.log('実験IDごとの結果を確認してください。再実行する場合はコピー予定を再作成してください。')
            self.details_tabs.select(self.plan_frame)
            self.clear_finished_sets(results)
        self.run(work, done)

    def paint_set_state(self, set_no):
        """一括コピー中のセットの行に、実験IDの進み具合（進捗の文字と行の色）を表示する。"""
        iid = str(int(set_no) - 1)
        if not self.batch_tree.exists(iid):
            return
        states = [state for n, state in self.job_states.values() if n == set_no]
        text, tag = set_progress(states)
        self.batch_tree.set(iid, 'state', text)
        others = [t for t in self.batch_tree.item(iid, 'tags') if not str(t).startswith('set_')]
        self.batch_tree.item(iid, tags=(*others, tag))

    def clear_finished_sets(self, results):
        """コピーが終わったセットを登録から外す。失敗・未実行の実験を含むセットは再実行用に残す。"""
        states = {}
        for set_no, _source, _target, state, _detail in results:
            states.setdefault(int(set_no), []).append(state)
        finished = {n for n, values in states.items() if all(v in ('完了', '警告あり') for v in values)}
        if not finished:
            return
        kept = [spec for n, spec in enumerate(self.sets, start=1) if n not in finished]
        self.log(f'コピーが完了したセット {len(finished)}件を登録から外しました。'
                 + (f'失敗・未実行を含むセット {len(kept)}件は再実行用に残しています。' if kept else ''))
        self.sets = kept
        if kept:
            self.render_sets()
        else:
            self.batch_tree.delete(*self.batch_tree.get_children())
            self.show_cached_sources()  # 保存履歴が増えたので一覧の色（履歴あり）を更新する


if __name__ == '__main__':
    App().mainloop()
