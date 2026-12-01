"""Select completed BNAL results in File Ops and copy them to a pilot folder."""

from collections import Counter
from pathlib import Path
import queue
import threading
import tkinter as tk
from tkinter import filedialog, ttk

from . import bnal_pilot


STATUS = {
    'ready': 'コピー予定',
    'existing': 'コピー済み',
    'incomplete': '未完了',
    'conflict': '要確認',
}


def _combination(row):
    return row['experiment'], row['sample'], row['target']


def _table(parent, columns, titles, widths, *, height, multiple=False):
    frame = ttk.Frame(parent)
    tree = ttk.Treeview(frame, columns=columns, show='headings', height=height,
                        selectmode='extended' if multiple else 'browse')
    for col, title, width in zip(columns, titles, widths):
        tree.heading(col, text=title)
        tree.column(col, width=width, minwidth=60, stretch=(col == columns[-1]))
    scroll = ttk.Scrollbar(frame, orient='vertical', command=tree.yview)
    horizontal = ttk.Scrollbar(frame, orient='horizontal', command=tree.xview)
    tree.configure(yscrollcommand=scroll.set, xscrollcommand=horizontal.set)
    tree.grid(row=0, column=0, sticky='nsew')
    scroll.grid(row=0, column=1, sticky='ns')
    horizontal.grid(row=1, column=0, sticky='ew')
    frame.columnconfigure(0, weight=1)
    frame.rowconfigure(0, weight=1)
    return frame, tree


def show_pilot(window, rows, production_roots):
    """Open one pilot dialog for the current map scope."""
    owner = window.winfo_toplevel()
    if getattr(owner, 'read_only', False):
        return
    opened = getattr(owner, '_bnal_pilot_dialog', None)
    if opened is not None and opened.winfo_exists():
        opened.lift()
        return
    owner._bnal_pilot_dialog = PilotDialog(owner, rows, production_roots)


class PilotDialog(tk.Toplevel):
    def __init__(self, owner, rows, production_roots):
        super().__init__(owner)
        self.title('File Ops – BNALテストコピー')
        self.geometry('1150x700')
        self.minsize(820, 560)
        self.transient(owner)
        self.protocol('WM_DELETE_WINDOW', self.close)
        self.bind('<Destroy>', self.destroyed)
        self.rows = tuple(dict(row) for row in rows)
        self.combinations = tuple(sorted({_combination(row) for row in self.rows}))
        self.production_roots = tuple(production_roots)
        self.plan = None
        self.job = None
        self.poll_timer = None
        self.events = queue.Queue()
        self.progress_message = ''

        self.path = tk.StringVar(self)
        self.mode = tk.StringVar(self, value='manual')
        self.whole_sample = tk.BooleanVar(self, value=False)
        self.check_live = tk.BooleanVar(self, value=False)
        self.search = tk.StringVar(self)
        self.status = tk.StringVar(self, value='対象を選び、コピー予定を確認してください。')

        body = ttk.Frame(self, padding=12)
        body.pack(fill='both', expand=True)
        destination = ttk.Frame(body)
        destination.pack(fill='x')
        ttk.Label(destination, text='テスト用共有').pack(side='left')
        path_entry = ttk.Entry(destination, textvariable=self.path)
        path_entry.pack(side='left', fill='x', expand=True, padx=8)
        browse = ttk.Button(destination, text='参照…', command=self.browse)
        browse.pack(side='right')

        modes = ttk.Frame(body, padding=(0, 8))
        modes.pack(fill='x')
        manual = ttk.Radiobutton(modes, variable=self.mode, value='manual', text='サンプル・targetを選ぶ',
                                 command=self.change_mode)
        automatic = ttk.Radiobutton(modes, variable=self.mode, value='auto', text='表示中の範囲から完了候補を選ぶ',
                                    command=self.change_mode)
        for widget in (manual, automatic):
            widget.pack(side='left', padx=(0, 16))

        self.preview_panel = ttk.Frame(body)
        self.auto_panel = ttk.Frame(body)
        whole = ttk.Checkbutton(self.auto_panel, variable=self.whole_sample, text='全target完了のサンプルだけ',
                                command=self.invalidate)
        live = ttk.Checkbutton(self.auto_panel, variable=self.check_live, text='DBに未反映の結果も確認',
                               command=self.invalidate)
        for widget in (whole, live):
            widget.pack(side='left', padx=(0, 12))
        ttk.Label(self.auto_panel, text='未反映の確認は、マップの表示範囲を絞ると速くなります。').pack(side='left')

        self.manual_panel = ttk.Frame(body)
        self.manual_panel.pack(fill='x', pady=(0, 8))
        filters = ttk.Frame(self.manual_panel)
        filters.pack(fill='x', pady=(0, 4))
        ttk.Label(filters, text='絞り込み').pack(side='left')
        search_entry = ttk.Entry(filters, textvariable=self.search, width=34)
        search_entry.pack(side='left', padx=8)
        select = ttk.Button(filters, text='表示中を全選択', command=self.select_visible)
        select.pack(side='left')
        clear = ttk.Button(filters, text='選択を解除', command=self.clear_selection)
        clear.pack(side='left', padx=8)
        self.selected_text = tk.StringVar(self)
        ttk.Label(filters, textvariable=self.selected_text).pack(side='left')
        frame, self.scope = _table(self.manual_panel, ('project', 'sample', 'target'),
                                  ('プロジェクト', 'サンプル', 'target'), (260, 245, 230),
                                  height=7, multiple=True)
        frame.pack(fill='x')
        self.scope.bind('<<TreeviewSelect>>', self.selection_changed)

        self.preview_panel.pack(fill='both', expand=True)
        frame, self.preview = _table(
            self.preview_panel, ('project', 'sample', 'target', 'source', 'state', 'files', 'detail'),
            ('プロジェクト', 'サンプル', 'target', 'コピー元共有', '状態', '追加件数', '内容'),
            (165, 125, 160, 155, 88, 75, 270), height=8)
        frame.pack(fill='both', expand=True)
        self.preview.bind('<Double-1>', self.preview_detail)

        ttk.Label(body, textvariable=self.status, wraplength=1080, justify='left').pack(
            fill='x', pady=(8, 4))
        actions = ttk.Frame(body)
        actions.pack(fill='x')
        self.preview_button = ttk.Button(actions, text='コピー予定を確認', command=self.begin_preview)
        self.copy_button = ttk.Button(actions, text='テスト用共有にコピー', command=self.begin_copy)
        self.cancel_button = ttk.Button(actions, text='中止', command=self.cancel)
        for widget in (self.preview_button, self.copy_button, self.cancel_button):
            widget.pack(side='left', padx=(0, 8))
        ttk.Button(actions, text='閉じる', command=self.close).pack(side='right')
        self.settings_controls = (path_entry, browse, manual, automatic, whole, live, search_entry, select, clear)
        self.scope_rows = {}
        self.preview_rows = {}
        self.path.trace_add('write', self.invalidate)
        self.search.trace_add('write', self.fill_scope)
        self.fill_scope()
        self.change_mode()

    def browse(self):
        directory = filedialog.askdirectory(parent=self, mustexist=True)
        if directory:
            self.path.set(directory)

    def fill_scope(self, *_):
        query = self.search.get().casefold().strip()
        self.scope.delete(*self.scope.get_children())
        self.scope_rows.clear()
        for combo in self.combinations:
            if query in ' / '.join(combo).casefold():
                item = self.scope.insert('', 'end', values=combo)
                self.scope_rows[item] = combo
        self.selection_changed()

    def selection_changed(self, *_):
        self.selected_text.set(f'{len(self.scope.selection()):,}組を選択')
        self.invalidate()

    def select_visible(self):
        self.scope.selection_set(self.scope.get_children())

    def clear_selection(self):
        self.scope.selection_remove(self.scope.selection())

    def change_mode(self):
        if self.mode.get() == 'manual':
            self.auto_panel.pack_forget()
            self.manual_panel.pack(fill='x', pady=(0, 8), before=self.preview_panel)
        else:
            self.manual_panel.pack_forget()
            self.auto_panel.pack(fill='x', pady=(0, 8), before=self.preview_panel)
        self.invalidate()

    def invalidate(self, *_):
        if self.job is None and self.plan is not None:
            self.plan = None
            self.clear_preview()
            self.status.set('選択内容が変わりました。コピー予定を確認してください。')
        self.update_controls()

    def clear_preview(self):
        self.preview.delete(*self.preview.get_children())
        self.preview_rows.clear()

    def update_controls(self):
        busy = self.job is not None
        for widget in self.settings_controls:
            widget.state(['disabled' if busy else '!disabled'])
        self.scope.configure(selectmode='none' if busy else 'extended')
        has_scope = bool(self.scope.selection()) if self.mode.get() == 'manual' else bool(self.rows)
        self.preview_button.state(['!disabled' if not busy and has_scope and self.path.get().strip() else 'disabled'])
        can_apply = bool(self.plan and self.plan.ready)
        self.copy_button.state(['!disabled' if not busy and can_apply else 'disabled'])
        self.copy_button.configure(text='テスト用共有にコピー' if not can_apply or self.plan.files else '既存結果を登録')
        self.cancel_button.state(['!disabled' if busy else 'disabled'])

    def begin_preview(self):
        manual = self.mode.get() == 'manual'
        check_live = manual or self.check_live.get()
        selected = {self.scope_rows[item] for item in self.scope.selection()}
        rows = [row for row in self.rows if (not manual or _combination(row) in selected)
                and (check_live or not row.get('pilot_live_only'))]
        destination = self.path.get().strip()
        if self.job is not None or not rows or not destination:
            return
        whole_sample = not manual and self.whole_sample.get()
        self.plan = None
        self.clear_preview()
        self.start_job('preview', lambda **kwargs: bnal_pilot.preview_pilot(
            rows, Path(destination), self.production_roots, whole_sample=whole_sample,
            saved_complete_only=not check_live, **kwargs),
            '共有の結果を確認しています…')

    def begin_copy(self):
        plan = self.plan
        if self.job is not None or not plan or not plan.ready:
            return
        self.plan = None
        self.start_job('copy', lambda **kwargs: bnal_pilot.copy_pilot(plan, **kwargs),
                       'テスト用共有へ順番にコピーしています…')

    def start_job(self, kind, operation, status):
        cancelled = threading.Event()
        self.job = (kind, cancelled)
        self.status.set(status)
        self.progress_message = status
        self.update_controls()

        def progress(message):
            self.progress_message = message

        def worker():
            try:
                result = operation(cancelled=cancelled.is_set, progress=progress)
            except bnal_pilot.PilotCancelled:
                self.events.put(('cancelled', None))
            except Exception as exc:
                self.events.put(('error', str(exc) or type(exc).__name__))
            else:
                self.events.put((kind, result))

        threading.Thread(target=worker, daemon=(kind == 'preview')).start()
        self.poll_timer = self.after(100, self.poll)

    def poll(self):
        self.poll_timer = None
        try:
            kind, result = self.events.get_nowait()
        except queue.Empty:
            if not self.job[1].is_set():
                self.status.set(self.progress_message)
            self.poll_timer = self.after(100, self.poll)
            return
        self.job = None
        if kind == 'preview':
            self.show_plan(result)
        elif kind == 'copy':
            self.show_copy_result(result)
        elif kind == 'cancelled':
            self.status.set('コピー予定の確認を中止しました。')
        else:
            self.status.set(f'処理できませんでした（{result}）')
        self.update_controls()

    def show_plan(self, plan):
        self.plan = plan
        counts = Counter(target.status for target in plan.targets)
        for target in plan.targets:
            additions = sum(not item.existing for item in target.files) if target.status == 'ready' else 0
            item = self.preview.insert('', 'end', values=(
                target.project, target.sample, target.target, target.source_root or '',
                STATUS.get(target.status, target.status), additions, target.detail))
            self.preview_rows[item] = target.detail
        summary = '　'.join(f'{label} {counts.get(key, 0):,}組' for key, label in STATUS.items())
        rate = bnal_pilot.COPY_RATE / 1024**2
        self.status.set(f'{summary}　追加 {plan.files:,}ファイル・{plan.bytes / 1024**2:,.1f} MiB'
                        f'　転送は1ファイルずつ（最大 {rate:g} MiB/秒）')

    def show_copy_result(self, result):
        self.clear_preview()
        for error in result.errors:
            item = self.preview.insert('', 'end', values=('', '', '', '', '要確認', '', error))
            self.preview_rows[item] = error
        state = 'コピーを中止しました' if result.cancelled else 'コピー処理が終了しました'
        next_step = (' 配列アセンブリの「テスト用共有を開く…」でこの共有を選びます。'
                     if not result.errors and not result.cancelled else '')
        self.status.set(f'{state}。コピー {result.copied:,}件、既存 {result.skipped:,}件、'
                        f'要確認 {len(result.errors):,}件。{next_step}')

    def preview_detail(self, _event):
        selected = self.preview.selection()
        if selected and self.job is None:
            self.status.set(self.preview_rows[selected[0]])

    def cancel(self):
        if self.job is not None:
            self.job[1].set()
            self.cancel_button.state(['disabled'])
            self.status.set('中止しています…')

    def close(self):
        if self.job is not None:
            self.cancel()
        else:
            self.destroy()

    def destroyed(self, event):
        if event.widget is self:
            if self.job is not None:
                self.job[1].set()
            if self.poll_timer is not None:
                self.after_cancel(self.poll_timer)
