"""④ Progress の BNAL 全体マップから開く「メインサーバーへ集める」画面。

保存済みの件数だけで予定を作り（サーバーには接続しない）、選んだ行を File Ops のファイルコピーへ
1回分ずつの入力として渡す。コピーの実行・予定確認は File Ops 側で行う。
"""
import tkinter as tk
from tkinter import messagebox, ttk

from . import collect_plan

AUTO = 'サンプルごとに自動（BNAL TDMSが最多のサーバー）'
COLUMNS = ('send', 'sample', 'target', 'source', 'main', 'count', 'reason', 'note')
TITLES = ('送る', 'プロジェクト / サンプル', 'target', 'コピー元', 'メイン（同期先）', 'BNAL / ANAL', '判定', '注意')
WIDTHS = (50, 230, 220, 160, 110, 100, 230, 260)
ON, OFF = '☑', '☐'


def show_collect(window, rows, send, scope=None, title=''):
    """rows: BNAL進捗の明細行。send(jobs): File Ops へ渡す。scope: f(experiment, sample, target) で初期の対象を絞る。"""
    owner = window.winfo_toplevel()
    opened = getattr(owner, '_bnal_collect_dialog', None)
    if opened is not None and opened.winfo_exists():
        opened.destroy()
    owner._bnal_collect_dialog = CollectDialog(owner, rows, send, scope, title)


class CollectDialog(tk.Toplevel):
    def __init__(self, owner, rows, send, scope, title):
        super().__init__(owner)
        self.title('BNALをメインサーバーへ集める（ステップ1：同期用共有へコピー）')
        self.geometry('1350x720')
        self.minsize(900, 500)
        self.transient(owner)
        self.rows, self.send, self.scope = rows, send, scope
        self.mains = collect_plan.default_mains(rows)
        self.plan, self.items = [], {}
        self.checked = None   # 送る行のキー（初回の表示でコピー予定を全部チェック）
        top = ttk.Frame(self, padding=10)
        top.pack(fill='x')
        ttk.Label(top, text=('対象: ' + title) if title else '対象: 全体マップに表示中のサンプル').pack(anchor='w')
        ttk.Label(top, style='Muted.TLabel', wraplength=1300,
                  text='保存済みの件数（③ Analysis Servers の更新時点）から、メインサーバーの analysis に無い・未完了の BNAL@ を、'
                       '完了している別サーバーから集める予定を作ります。サーバーには接続しません。'
                       '「File Ops に送る」で、コピー元ごとの入力をファイルコピーに順番に入れます（実行は File Ops で確認してから）。'
                       ).pack(anchor='w', pady=(2, 6))
        options = ttk.Frame(top)
        options.pack(fill='x')
        ttk.Label(options, text='メインサーバー').pack(side='left')
        self.main_mode = tk.StringVar(value=AUTO)
        box = ttk.Combobox(options, textvariable=self.main_mode, state='readonly', width=40,
                           values=(AUTO,) + collect_plan.COPY_SERVERS)
        box.pack(side='left', padx=6)
        box.bind('<<ComboboxSelected>>', lambda _: self.refresh())
        self.partial = tk.BooleanVar(value=False)
        ttk.Checkbutton(options, text='コピー元が未完了の BNAL@ も送る（途中まで）', variable=self.partial,
                        command=self.refresh).pack(side='left', padx=16)
        self.copy_only = tk.BooleanVar(value=True)
        ttk.Checkbutton(options, text='コピー予定の行だけ表示', variable=self.copy_only,
                        command=self.refresh).pack(side='left')
        self.mains_text = tk.StringVar()
        ttk.Label(top, textvariable=self.mains_text, wraplength=1300).pack(anchor='w', pady=(6, 0))

        frame = ttk.Frame(self, padding=(10, 0))
        frame.pack(fill='both', expand=True)
        self.tree = ttk.Treeview(frame, columns=COLUMNS, show='headings', selectmode='extended')
        for col, text, width in zip(COLUMNS, TITLES, WIDTHS):
            self.tree.heading(col, text=text)
            self.tree.column(col, width=width, stretch=col == 'note', anchor='center' if col == 'send' else 'w')
        self.tree.tag_configure('on', background='#24485c')
        self.tree.tag_configure('off', foreground='#c3cad3')
        self.tree.tag_configure('skip', foreground='#8a93a0')
        ys = ttk.Scrollbar(frame, command=self.tree.yview)
        xs = ttk.Scrollbar(frame, orient='horizontal', command=self.tree.xview)
        self.tree.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
        self.tree.grid(row=0, column=0, sticky='nsew')
        ys.grid(row=0, column=1, sticky='ns')
        xs.grid(row=1, column=0, sticky='ew')
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        # クリック＝その行のチェックを切り替え。Shift / Ctrl＋クリックは行の選択（下のボタンでまとめてチェック）
        self.tree.bind('<Button-1>', self.clicked)
        self.tree.bind('<space>', lambda _: self.check_selection(None))
        ttk.Label(self, style='Muted.TLabel', padding=(10, 4, 10, 0),
                  text='行をクリックすると「送る」のチェックが切り替わります。'
                       'Shift / Ctrl＋クリックで複数行を選び、「選択行をチェック／外す」（またはスペースキー）でまとめて切り替えられます。'
                  ).pack(fill='x', before=frame)

        bottom = ttk.Frame(self, padding=10)
        bottom.pack(fill='x')
        self.summary = tk.StringVar()
        ttk.Label(bottom, textvariable=self.summary, wraplength=1300).pack(anchor='w')
        bar = ttk.Frame(bottom)
        bar.pack(fill='x', pady=(6, 0))
        ttk.Button(bar, text='すべてチェック', command=lambda: self.check_all(True)).pack(side='left')
        ttk.Button(bar, text='すべて外す', command=lambda: self.check_all(False)).pack(side='left', padx=6)
        ttk.Button(bar, text='選択行をチェック', command=lambda: self.check_selection(True)).pack(side='left', padx=(18, 0))
        ttk.Button(bar, text='選択行を外す', command=lambda: self.check_selection(False)).pack(side='left', padx=6)
        ttk.Button(bar, text='チェックした行を File Ops に送る', style='Primary.TButton',
                   command=self.submit).pack(side='left', padx=12)
        ttk.Button(bar, text='閉じる', command=self.destroy).pack(side='right')
        self.refresh()

    def chosen_mains(self):
        mode = self.main_mode.get()
        if mode == AUTO:
            return dict(self.mains)
        return {key: mode for key in self.mains}

    def refresh(self):
        mains = self.chosen_mains()
        self.plan = collect_plan.plan_collect(self.rows, mains, self.partial.get(), self.scope)
        if self.checked is None:
            self.checked = {self.key(row) for row in self.plan if row['action'] == 'copy'}
        else:   # 設定を変えても、前に外した行は外したまま。新しくコピー予定になった行はチェックする
            self.checked |= {self.key(row) for row in self.plan
                             if row['action'] == 'copy' and self.key(row) not in self.seen}
        self.seen = getattr(self, 'seen', set()) | {self.key(row) for row in self.plan if row['action'] == 'copy'}
        self.tree.delete(*self.tree.get_children())
        self.items.clear()
        for row in self.plan:
            if self.copy_only.get() and row['action'] != 'copy':
                continue
            count = '—' if row['bnal'] is None and row['anal'] is None else f"{row['bnal'] if row['bnal'] is not None else '?'} / {row['anal'] or '?'}"
            item = self.tree.insert('', 'end', values=(
                '', f"{row['experiment']} / {row['sample']}", row['target'], row['source'] or '—', row['main'] or '—',
                count, row['reason'], row['note']))
            self.items[item] = row
            self.paint(item)
        shown = {(r['experiment'], r['sample']) for r in self.plan}
        by_main = {}
        for key in sorted(shown):
            if key in mains:
                by_main.setdefault(mains[key], []).append(key[1])
        self.mains_text.set('メイン: ' + '　'.join(f"{server} ← {len(names)}サンプル" for server, names in sorted(by_main.items()))
                            if by_main else 'メイン: —')
        self.update_summary()

    @staticmethod
    def key(row):
        return row['experiment'], row['sample'], row['target'], row['source'], row['main']

    def paint(self, item):
        row = self.items[item]
        if row['action'] != 'copy':
            self.tree.item(item, tags=('skip',))
            self.tree.set(item, 'send', '')
            return
        on = self.key(row) in self.checked
        self.tree.item(item, tags=('on' if on else 'off',))
        self.tree.set(item, 'send', ON if on else OFF)

    def set_checked(self, items, value):
        for item in items:
            row = self.items[item]
            if row['action'] != 'copy':
                continue
            on = (self.key(row) not in self.checked) if value is None else value
            (self.checked.add if on else self.checked.discard)(self.key(row))
            self.paint(item)
        self.update_summary()

    def clicked(self, event):
        if event.state & 0x0005 or self.tree.identify_region(event.x, event.y) not in ('cell', 'tree'):
            return None   # Shift / Ctrl は通常の選択、見出しや境目はそのまま
        item = self.tree.identify_row(event.y)
        if item:
            self.set_checked([item], None)
            self.tree.selection_set(item)
            self.tree.focus(item)
        return 'break'

    def check_all(self, value):
        self.set_checked(list(self.items), value)

    def check_selection(self, value):
        self.set_checked(self.tree.selection(), value)
        return 'break'

    def selected(self):
        """チェックしたコピー予定の行（「コピー予定の行だけ表示」を外して隠れている行は無い）。"""
        return [row for row in self.plan if row['action'] == 'copy' and self.key(row) in self.checked]

    def update_summary(self):
        rows = self.selected()
        jobs = collect_plan.copy_jobs(rows)
        counts = {}
        for row in self.plan:
            counts[row['reason'] if row['action'] == 'skip' else 'コピー予定'] = \
                counts.get(row['reason'] if row['action'] == 'skip' else 'コピー予定', 0) + 1
        total = sum(row['action'] == 'copy' for row in self.plan)
        text = f"チェック {len(rows)}/{total} BNAL@ → File Ops のコピー {len(jobs)} 回分"
        text += '　（全体: ' + '、'.join(f'{k} {v}' for k, v in sorted(counts.items(), key=lambda kv: -kv[1])) + '）'
        for job in jobs[:6]:
            text += '\n  ' + collect_plan.describe_job(job)
        if len(jobs) > 6:
            text += f'\n  … ほか {len(jobs) - 6} 回分'
        self.summary.set(text)

    def submit(self):
        jobs = collect_plan.copy_jobs(self.selected())
        if not jobs:
            messagebox.showinfo('File Ops に送る', '送る行にチェックを入れてください。', parent=self)
            return
        if not messagebox.askyesno(
                'File Ops に送る',
                f'{len(jobs)} 回分のコピー入力を File Ops のファイルコピーに送ります。\n'
                'まだ何もコピーしません。File Ops で 1 回分ずつ「コピー予定を確認」→「コピー実行」してください。\n\n'
                + '\n'.join(collect_plan.describe_job(j) for j in jobs[:10])
                + (f'\n… ほか {len(jobs) - 10} 回分' if len(jobs) > 10 else ''), parent=self):
            return
        if self.send(jobs) is not False:
            self.destroy()
