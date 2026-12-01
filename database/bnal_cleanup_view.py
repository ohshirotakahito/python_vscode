"""④ Progress の BNAL 全体マップから開く「重複B@@を整理」画面（判定と移動は shared/bnal_dedupe.py）。

1. 重複B@@の整理: DB で同じ #番号の B@@ が複数ある BNAL@ を一覧にし、「サーバーで調べる」で各フォルダの B@@ を
   1 回ずつ読んで予定を作る。「削除候補へ移す」で古い方を BNAL@…/.整理履歴 へ移す（元に戻せる）。
2. 削除候補（保管中）: .整理履歴 のまとまりを一覧にし、保管期間（30 日）を過ぎたものだけを本当に削除する。
サーバーへのアクセスは 1 本の処理で順番に行う（同時に何本も読まない）。
"""
from pathlib import Path
import queue
import threading
import tkinter as tk
from tkinter import messagebox, ttk

from shared import bnal_dedupe, bnal_live, catalog, ui_theme

DUP_COLUMNS = ('share', 'sample', 'target', 'db', 'state')
DUP_TITLES = ('共有', 'プロジェクト / サンプル', 'target', 'DB: B@@ / #番号', '状態')
DUP_WIDTHS = (170, 240, 230, 130, 520)
KEEP_COLUMNS = ('share', 'sample', 'target', 'made', 'age', 'kind', 'files', 'size', 'state')
KEEP_TITLES = ('共有', 'プロジェクト / サンプル', 'target', '移した日時', '経過', '種類', 'B@@', 'サイズ', '状態')
KEEP_WIDTHS = (170, 220, 210, 140, 70, 80, 60, 90, 260)
KINDS = dict(dup_b='重複', old_b='古い番号', empty_b='空', broken_b='途中切れ')


def bnal_folder(row):
    return (Path(row['root']) / row['experiment'] / row['sample'] / f"{row['sample']}_10k_Sample" / 'T'
            / f"BNAL@{row['target']}")


def size_text(size):
    for unit in ('B', 'KB', 'MB', 'GB'):
        if size < 1024 or unit == 'GB':
            return f'{size:.0f} {unit}' if unit == 'B' else f'{size:.1f} {unit}'
        size /= 1024


def running_keys():
    """(root identity, experiment, sample, target) that a BNAL run on some PC has planned or is analysing now."""
    keys = set()
    for report in bnal_live.read():
        if report['status'] != 'running' or report['stale']:
            continue
        for row in report['rows']:
            if row['state'] in ('planned', 'running'):
                keys.add((catalog.root_identity(row['root']), row['experiment'], row['sample'], row['target']))
    return keys


def show_cleanup(parent, window, rows, title, done):
    owner = window.winfo_toplevel()
    opened = getattr(owner, '_bnal_cleanup_dialog', None)
    if opened is not None and opened.winfo_exists():
        if opened.busy:
            opened.lift()
            return
        opened.destroy()
    owner._bnal_cleanup_dialog = CleanupDialog(owner, parent, rows, title, done)


class CleanupDialog(tk.Toplevel):
    def __init__(self, owner, app, rows, title, done):
        super().__init__(owner)
        self.app, self.done = app, done
        self.title('重複B@@を整理（削除候補へ移す・保管期間後に削除）')
        self.geometry('1400x760')
        self.minsize(900, 500)
        self.transient(owner)
        self.busy, self.cancel, self.events = False, threading.Event(), queue.Queue()
        # one entry per BNAL@ folder on a share (the detail rows of the map)
        folders = {}
        for row in rows:
            if row.get('root') and row.get('tag') != 'extra':
                folders.setdefault((catalog.root_identity(row['root']), row['experiment'], row['sample'],
                                    row['target']), row)
        self.folders = list(folders.values())
        self.dups = [r for r in self.folders if r.get('rerun')]
        self.plans = {}      # item -> plan_folder result
        ttk.Label(self, padding=(10, 8, 10, 0), text='対象: ' + title).pack(anchor='w')
        ttk.Label(self, style='Muted.TLabel', padding=(10, 2), wraplength=1360,
                  text='同じ #番号の B@@ が 2 つ以上あるとき、名前（作った日時）の新しい B@@ を残し、ほかを同じ BNAL@ の '
                       '.整理履歴 へ移して「削除候補」にします（同じ共有内の移動。シグナル解析の「整理の履歴…」から元に戻せます）。'
                       f'削除候補は {bnal_dedupe.RETENTION_DAYS} 日保管し、問題がなければ「削除候補（保管中）」から本当に削除します。'
                       'ANAL に 2 世代が混ざっている共有の B@@ は A@@ ごとの結果なので動かしません（先に ANAL 旧世代を整理）。'
                  ).pack(fill='x')
        self.tabs = ttk.Notebook(self)
        self.tabs.pack(fill='both', expand=True, padx=10, pady=6)
        self.dup_tab()
        self.keep_tab()
        bottom = ttk.Frame(self, padding=(10, 0, 10, 10))
        bottom.pack(fill='x')
        self.status = tk.StringVar(value='')
        ttk.Label(bottom, textvariable=self.status, wraplength=1200).pack(side='left', fill='x', expand=True)
        self.stop = ttk.Button(bottom, text='中止', command=self.cancel.set, state='disabled')
        self.stop.pack(side='right')
        ttk.Button(bottom, text='閉じる', command=self.close).pack(side='right', padx=6)
        self.protocol('WM_DELETE_WINDOW', self.close)
        self.after(100, self.poll)

    # ---- table helpers --------------------------------------------------------------------
    def table(self, tab, columns, titles, widths):
        frame = ttk.Frame(tab)
        frame.pack(fill='both', expand=True, pady=(6, 0))
        tree = ttk.Treeview(frame, columns=columns, show='headings', selectmode='extended')
        for col, text, width in zip(columns, titles, widths):
            tree.heading(col, text=text)
            tree.column(col, width=width, stretch=col == 'state')
        for tag, color in (('todo', ui_theme.row('warning')), ('done', ui_theme.row('success')),
                           ('review', ui_theme.row('danger')), ('skip', ui_theme.row('neutral', 0.16)),
                           ('due', ui_theme.row('danger')), ('kept', ui_theme.row('info'))):
            tree.tag_configure(tag, background=color)
        ys = ttk.Scrollbar(frame, command=tree.yview)
        tree.configure(yscrollcommand=ys.set)
        tree.pack(side='left', fill='both', expand=True)
        ys.pack(side='right', fill='y')
        return tree

    @staticmethod
    def share(row):
        return row.get('group') or row['root']

    # ---- 1. duplicates ----------------------------------------------------------------------
    def dup_tab(self):
        tab = ttk.Frame(self.tabs, padding=6)
        self.tabs.add(tab, text=f'重複B@@の整理（DB で {len(self.dups)} フォルダ）')
        bar = ttk.Frame(tab)
        bar.pack(fill='x')
        self.scan_button = ttk.Button(bar, text='サーバーで調べる（全部）', command=lambda: self.scan(False))
        self.scan_button.pack(side='left')
        self.scan_some = ttk.Button(bar, text='選んだ行だけ調べる', command=lambda: self.scan(True))
        self.scan_some.pack(side='left', padx=6)
        self.move_button = ttk.Button(bar, text='調べた結果の削除候補を移す…', style='Primary.TButton',
                                      command=self.move, state='disabled')
        self.move_button.pack(side='left', padx=12)
        self.dup_summary = tk.StringVar(value='「サーバーで調べる」で、各 BNAL@ の B@@ を読んで予定を作ります（まだ何も動かしません）。')
        ttk.Label(bar, textvariable=self.dup_summary).pack(side='left', padx=12)
        self.dup_tree = self.table(tab, DUP_COLUMNS, DUP_TITLES, DUP_WIDTHS)
        self.dup_rows = {}
        for row in sorted(self.dups, key=lambda r: (self.share(r), r['experiment'], r['sample'], r['target'])):
            mixed = row.get('anal_mixed')
            item = self.dup_tree.insert('', 'end', tags=('skip' if mixed else '',), values=(
                self.share(row), f"{row['experiment']} / {row['sample']}", row['target'],
                f"{row['bnal_tdms']} / {row['bnal_tdms'] - row['rerun']}",
                'ANAL に 2 世代が混在：対象外（先に「ANAL旧世代をANAL/oldへ」）' if mixed else '未調査'))
            self.dup_rows[item] = row

    def scan(self, selected_only):
        if self.busy:
            return
        items = list(self.dup_tree.selection()) if selected_only else list(self.dup_rows)
        items = [i for i in items if not self.dup_rows[i].get('anal_mixed')]
        if not items:
            messagebox.showinfo('重複B@@を整理', '調べる行がありません。', parent=self)
            return
        try:
            busy = running_keys()
        except Exception:
            busy = set()

        def work():
            for n, item in enumerate(items, 1):
                if self.cancel.is_set():
                    break
                row = self.dup_rows[item]
                self.events.put(('status', f'調べています {n}/{len(items)}: {row["sample"]} / {row["target"]}'))
                key = (catalog.root_identity(row['root']), row['experiment'], row['sample'], row['target'])
                if key in busy:
                    self.events.put(('dup', (item, None, 'BNAL 解析の予定・解析中（共有状況）：対象外')))
                    continue
                try:
                    self.events.put(('dup', (item, bnal_dedupe.plan_folder(bnal_folder(row)), None)))
                except OSError as exc:
                    self.events.put(('dup', (item, None, f'読めません: {exc}')))
            self.events.put(('finished', 'scan'))
        self.start(work)

    def show_plan(self, item, found, error):
        if error:
            self.plans.pop(item, None)
            self.dup_tree.item(item, tags=('skip',))
            self.dup_tree.set(item, 'state', error)
            return
        self.plans[item] = found
        self.dup_tree.set(item, 'db', f"{found['files']} / {found['numbers']}")
        parts = [f"削除候補 {len(found['candidates'])}"] if found['candidates'] else ['重複なし（DB が古い）']
        if found['review']:
            parts.append(f"要確認 {len(found['review'])}（" + '、'.join(
                f'#{n}: {why}' for n, why in found['review'][:2]) + '）')
        self.dup_tree.set(item, 'state', '　'.join(parts))
        self.dup_tree.item(item, tags=('review' if found['review'] else 'todo' if found['candidates'] else ''))

    def refresh_summary(self):
        ready = [p for p in self.plans.values() if p['plan']]
        files = sum(len(p['candidates']) for p in ready)
        self.dup_summary.set(f'調査済み {len(self.plans)} フォルダ・削除候補 {files} 件（{len(ready)} フォルダ）'
                             + (f'・要確認 {sum(bool(p["review"]) for p in self.plans.values())} フォルダ'
                                if any(p['review'] for p in self.plans.values()) else ''))
        self.move_button.configure(state='normal' if ready and not self.busy else 'disabled')

    def move(self):
        if self.busy:
            return
        app = self.app
        if (Path(app.db_path) != Path(catalog.DEFAULT_DB) or getattr(app, 'rack_busy', False) or app.busy
                or getattr(getattr(app, 'fileops', None), 'busy', False)):
            messagebox.showinfo('重複B@@を整理', 'ローカルDBを表示中で、更新処理・ファイル操作が動いていないときに実行してください。',
                                parent=self)
            return
        ready = [(item, p) for item, p in self.plans.items() if p['plan']]
        files = sum(len(p['candidates']) for _, p in ready)
        if not ready or not messagebox.askyesno(
                '削除候補へ移す',
                f'{len(ready)} フォルダの B@@ {files} 件（と .tdms_index・結果フォルダ）を、それぞれの BNAL@ の '
                f'{bnal_dedupe.HISTORY} へ移します。\n同じ #番号の新しい B@@ は残します。要確認の番号は動かしません。\n'
                f'移したものは {bnal_dedupe.RETENTION_DAYS} 日保管し、元に戻せます（シグナル解析の「整理の履歴…」）。\n\n実行しますか？',
                parent=self):
            return

        def work():
            samples, moved = {}, 0
            for n, (item, found) in enumerate(ready, 1):
                if self.cancel.is_set():
                    break
                row = self.dup_rows[item]
                self.events.put(('status', f'移しています {n}/{len(ready)}: {row["sample"]} / {row["target"]}'))
                try:
                    journal = bnal_dedupe.execute(found['plan'])
                    moved += len(found['candidates'])
                    self.events.put(('moved', (item, f"削除候補へ {len(found['candidates'])} 件（記録 {Path(journal).name}）")))
                except Exception as exc:
                    self.events.put(('moved', (item, f'移せませんでした: {exc}'.splitlines()[0])))
                samples[(row['root'], row['experiment'], row['sample'])] = True
            self.events.put(('status', f'移した数を DB に反映しています（{len(samples)} サンプル）…'))
            errors = self.refresh_db(samples)
            self.events.put(('finished', ('move', moved, errors)))
        self.start(work)

    def refresh_db(self, samples):
        try:
            from . import rackstation_view
        except ImportError:
            import rackstation_view
        errors = []
        for root, experiment, sample in samples:
            try:
                rackstation_view.refresh_sample(self.app.db_path, root, experiment, sample)
            except Exception as exc:
                errors.append(f'{sample}: {exc}')
        return errors

    # ---- 2. kept deletion candidates ----------------------------------------------------------
    def keep_tab(self):
        tab = ttk.Frame(self.tabs, padding=6)
        self.tabs.add(tab, text=f'削除候補（保管中・{bnal_dedupe.RETENTION_DAYS} 日後に削除）')
        bar = ttk.Frame(tab)
        bar.pack(fill='x')
        self.keep_scan = ttk.Button(bar, text=f'保管中を調べる（{len(self.folders)} フォルダ）', command=self.scan_kept)
        self.keep_scan.pack(side='left')
        self.purge_button = ttk.Button(bar, text=f'{bnal_dedupe.RETENTION_DAYS} 日を過ぎたものを削除…',
                                       command=self.purge, state='disabled')
        self.purge_button.pack(side='left', padx=12)
        self.keep_summary = tk.StringVar(value='表示中のサンプルの BNAL@ ごとに .整理履歴 を読みます（BNAL@ の数だけサーバーを読みます）。')
        ttk.Label(bar, textvariable=self.keep_summary).pack(side='left', padx=12)
        self.keep_tree = self.table(tab, KEEP_COLUMNS, KEEP_TITLES, KEEP_WIDTHS)
        self.batches = {}

    def scan_kept(self):
        if self.busy:
            return
        self.keep_tree.delete(*self.keep_tree.get_children())
        self.batches.clear()
        folders = sorted(self.folders, key=lambda r: (self.share(r), r['experiment'], r['sample'], r['target']))

        def work():
            for n, row in enumerate(folders, 1):
                if self.cancel.is_set():
                    break
                if n % 20 == 1:
                    self.events.put(('status', f'保管中を調べています {n}/{len(folders)}: {row["sample"]}'))
                try:
                    for batch in bnal_dedupe.history_batches(bnal_folder(row)):
                        self.events.put(('batch', (row, batch)))
                except OSError as exc:
                    self.events.put(('status', f'読めません: {bnal_folder(row)}: {exc}'))
            self.events.put(('finished', 'kept'))
        self.start(work)

    def show_batch(self, row, batch):
        left = bnal_dedupe.RETENTION_DAYS - batch['age_days']
        item = self.keep_tree.insert('', 'end', tags=('due' if batch['due'] else 'kept',), values=(
            self.share(row), f"{row['experiment']} / {row['sample']}", row['target'], f"{batch['made']:%Y-%m-%d %H:%M}",
            f"{batch['age_days']:.0f} 日", KINDS.get(batch['kind'], batch['kind']), batch['files'],
            size_text(batch['bytes']), '削除できます' if batch['due'] else f'保管中（あと {left:.0f} 日）'))
        self.batches[item] = batch

    def purge(self):
        due = [(item, b) for item, b in self.batches.items() if b['due']]
        if self.busy or not due:
            return
        files, size = sum(b['files'] for _, b in due), sum(b['bytes'] for _, b in due)
        if not messagebox.askyesno(
                '削除候補を削除', f'{bnal_dedupe.RETENTION_DAYS} 日を過ぎた削除候補 {len(due)} まとまり'
                f'（B@@ {files} 件・{size_text(size)}）を本当に削除します。\nこの削除は元に戻せません。\n\n実行しますか？',
                icon='warning', parent=self):
            return

        def work():
            for n, (item, batch) in enumerate(due, 1):
                if self.cancel.is_set():
                    break
                self.events.put(('status', f'削除しています {n}/{len(due)}'))
                try:
                    bnal_dedupe.purge(batch['path'])
                    self.events.put(('purged', (item, '削除しました')))
                except Exception as exc:
                    self.events.put(('purged', (item, f'削除できませんでした: {exc}')))
            self.events.put(('finished', 'purge'))
        self.start(work)

    # ---- background work --------------------------------------------------------------------
    def start(self, work):
        self.busy = True
        self.cancel.clear()
        self.stop.configure(state='normal')
        for button in (self.scan_button, self.scan_some, self.move_button, self.keep_scan, self.purge_button):
            button.configure(state='disabled')
        threading.Thread(target=work, daemon=True).start()

    def poll(self):
        if not self.winfo_exists():
            return
        for _ in range(200):
            try:
                kind, value = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == 'status':
                self.status.set(value)
            elif kind == 'dup':
                self.show_plan(*value)
            elif kind == 'moved':
                item, text = value
                self.plans.pop(item, None)
                self.dup_tree.set(item, 'state', text)
                self.dup_tree.item(item, tags=('done' if text.startswith('削除候補へ') else 'review',))
            elif kind == 'batch':
                self.show_batch(*value)
            elif kind == 'purged':
                item, text = value
                self.batches.pop(item, None)
                self.keep_tree.set(item, 'state', text)
                self.keep_tree.item(item, tags=('skip',))
            elif kind == 'finished':
                self.finished(value)
        self.after(100, self.poll)

    def finished(self, what):
        self.busy = False
        self.stop.configure(state='disabled')
        for button in (self.scan_button, self.scan_some, self.keep_scan):
            button.configure(state='normal')
        self.refresh_summary()
        due = [b for b in self.batches.values() if b['due']]
        self.purge_button.configure(state='normal' if due else 'disabled')
        if what in ('kept', 'purge'):
            self.keep_summary.set(f'保管中 {len(self.batches)} まとまり・うち削除できるもの {len(due)}')
        stopped = '（中止しました）' if self.cancel.is_set() else ''
        if what == 'scan':
            self.status.set('調べ終わりました' + stopped + '。削除候補の件数を確認して「調べた結果の削除候補を移す…」を押してください。')
        elif what == 'kept':
            self.status.set('保管中の削除候補を調べ終わりました' + stopped + '。')
        elif what == 'purge':
            self.status.set('削除が終わりました' + stopped + '。記録は database/file_logs/bnal_logs/purged.jsonl です。')
        elif isinstance(what, tuple) and what[0] == 'move':
            _, moved, errors = what
            self.status.set(f'B@@ {moved} 件を削除候補へ移しました{stopped}。DB の件数を更新しました'
                            + (f'（更新できなかったサンプル {len(errors)}: {errors[0]}）' if errors else '') + '。')
            self.done()

    def close(self):
        if self.busy:
            messagebox.showinfo('処理中', '処理中です。「中止」を押して、止まってから閉じてください。', parent=self)
            return
        self.destroy()
