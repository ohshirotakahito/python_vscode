"""Dialog: make a new group (sample) such as CLTNA_r1 from chosen files of a loaded sample."""
import tkinter as tk
from tkinter import messagebox, ttk

import numpy as np

from common.derived_samples import create_group, delete_group, group_name, list_groups, models_using, next_suffix
from common.feature_store import resolve_version
from lib.file_review import file_label
from widgets import CheckList


def open_group_dialog(tab):
    """``tab`` is the inspection tab: uses its loaded files, current filter result and runner."""
    if tab.loaded_selection is None or tab.files.empty:
        messagebox.showerror('入力エラー', '先に統計を読み込んでください。', parent=tab)
        return
    feature_set, samples, _, resolved, experiment = tab.loaded_selection
    sources = dict(getattr(tab, 'sample_sources', {}))
    dialog = tk.Toplevel(tab)
    dialog.title('新しいグループを作成')
    dialog.geometry('640x640')
    dialog.transient(tab.winfo_toplevel())
    dialog.grab_set()
    ttk.Label(dialog, wraplength=600, text=(
        '読み込んだサンプルから一部のファイルを選び、新しいサンプル（グループ）として保存します。'
        '保存後はサンプル一覧に表示され、精査・学習・予測で使えます。元の特徴量は変更しません。')).pack(
        anchor='w', padx=10, pady=(10, 6))

    top = ttk.Frame(dialog)
    top.pack(fill='x', padx=10)
    ttk.Label(top, text='元のサンプル').pack(side='left')
    sample_var = tk.StringVar(value=tab.color_sample.get() if tab.color_sample.get() in samples else samples[0])
    sample_combo = ttk.Combobox(top, textvariable=sample_var, values=list(samples), state='readonly', width=24)
    sample_combo.pack(side='left', padx=6)

    name_bar = ttk.Frame(dialog)
    name_bar.pack(fill='x', padx=10, pady=6)
    ttk.Label(name_bar, text='新しい名前').pack(side='left')
    prefix = ttk.Label(name_bar, text='', font=('', 10, 'bold'))
    prefix.pack(side='left', padx=(6, 0))
    suffix_var = tk.StringVar()
    ttk.Entry(name_bar, textvariable=suffix_var, width=18).pack(side='left')
    ttk.Label(name_bar, text='（後半は英数字・_・-）').pack(side='left', padx=4)

    buttons = ttk.Frame(dialog)
    buttons.pack(fill='x', padx=10)
    files_list = CheckList(dialog, height=18)
    count = ttk.Label(dialog, text='', foreground='#60a5fa')
    rows = []

    def source_of(sample):
        return sources.get(sample, (sample, experiment))

    def update_count(_selected=None):
        chosen = files_list.listbox.curselection()
        events = sum(int(rows[i]['events']) for i in chosen)
        count.configure(text=f'選択：{len(chosen)} / {len(rows)} ファイル、{events:,} イベント')

    def fill(_event=None):
        sample = sample_var.get()
        source, _ = source_of(sample)
        prefix.configure(text=f'{source}_')
        suffix_var.set(next_suffix(feature_set, source))
        frame = tab.files.loc[tab.files['sample'].eq(sample)].copy()
        frame['_number'] = frame['sample_name'].str.extract(r'#(\d+)', expand=False).astype(float)
        frame = frame.sort_values(['_number', 'ex_id', 'sample_name'], kind='stable')
        rows[:] = [row for _, row in frame.iterrows()]
        files_list.set_items([f"{file_label(r['sample_name'])}   {r['ex_id']}   ({int(r['events']):,} イベント)"
                              for r in rows], keep_selection=False)
        select_filtered()

    def select_filtered():
        chosen = {tuple(k) for k in tab.filtered[['sample', 'sample_name', 'ex_id', 'run_id']].astype(str).to_numpy()}
        files_list.listbox.selection_clear(0, 'end')
        for index, row in enumerate(rows):
            if (str(row['sample']), str(row['sample_name']), str(row['ex_id']), str(row['run_id'])) in chosen:
                files_list.listbox.selection_set(index)
        files_list._changed()

    files_list._on_change = update_count
    ttk.Button(buttons, text='絞り込み結果を選択', command=select_filtered).pack(side='left')
    ttk.Button(buttons, text='すべて選択', command=files_list.select_all).pack(side='left', padx=4)
    ttk.Button(buttons, text='すべて解除', command=files_list.clear_selection).pack(side='left')
    ttk.Label(dialog, text='クリックでファイルの選択／解除を切り替えます（初期状態は現在の絞り込み結果）。').pack(
        anchor='w', padx=10, pady=(6, 0))
    files_list.pack(fill='both', expand=True, padx=10, pady=4)
    count.pack(anchor='w', padx=10)
    sample_combo.bind('<<ComboboxSelected>>', fill)

    def create():
        sample = sample_var.get()
        source, source_experiment = source_of(sample)
        try:
            name = group_name(source, suffix_var.get())
        except ValueError as error:
            messagebox.showerror('名前エラー', str(error), parent=dialog)
            return
        chosen = [rows[i] for i in files_list.listbox.curselection()]
        if not chosen:
            messagebox.showerror('入力エラー', 'ファイルを1つ以上選んでください。', parent=dialog)
            return
        files = [(str(r['sample_name']), str(r['ex_id'])) for r in chosen]
        events = int(np.sum([r['events'] for r in chosen]))
        if not messagebox.askyesno('確認', f'{name} を作成します。\n{len(files)} ファイル、{events:,} イベント\n'
                                   f'元：{source}（{resolved[sample]}）', parent=dialog):
            return
        rules = list(tab.rules)
        run_id = resolved[sample]

        def task(progress):
            version = resolve_version(feature_set, source, run_id, experiment=source_experiment or None)
            return create_group(feature_set, version, name, files, rules=rules, progress=progress)

        def done(record):
            messagebox.showinfo('作成しました', f"{name} を作成しました（{record['event_count']:,} イベント）。\n"
                                'サンプル一覧に追加しました。', parent=tab)
            tab.refresh_samples()

        dialog.destroy()
        tab.runner.run(task, tab.progress, on_done=done)

    footer = ttk.Frame(dialog)
    footer.pack(fill='x', padx=10, pady=8)
    ttk.Button(footer, text='作成', command=create).pack(side='right')
    ttk.Button(footer, text='キャンセル', command=dialog.destroy).pack(side='right', padx=6)
    fill()


def open_group_delete_dialog(tab):
    """List groups made with the dialog above (never ordinary samples) and delete the chosen one."""
    feature_set = tab.feature_set.get()
    groups = list_groups(feature_set)
    if not groups:
        messagebox.showinfo('グループを削除', f'特徴量セット {feature_set} に、この画面で作ったグループはありません。',
                            parent=tab)
        return
    dialog = tk.Toplevel(tab)
    dialog.title('グループを削除')
    dialog.geometry('720x420')
    dialog.transient(tab.winfo_toplevel())
    dialog.grab_set()
    ttk.Label(dialog, wraplength=680, text=(
        f'特徴量セット {feature_set} で作ったグループです（元のサンプルは表示しません）。'
        '削除すると保存したイベントが消え、元に戻せません。元のサンプルは変わりません。')).pack(
        anchor='w', padx=10, pady=(10, 6))
    listbox = tk.Listbox(dialog, height=12, exportselection=False, activestyle='none')
    listbox.pack(fill='both', expand=True, padx=10)
    for group in groups:
        events = f"{group['event_count']:,}" if isinstance(group['event_count'], int) else '?'
        status = '' if group['status'] == 'complete' else f"（{group['status'] or '不明'}）"
        listbox.insert('end', f"{group['name']}{status}   元：{group['source']}   {group['files']} ファイル   "
                              f"{events} イベント   作成：{str(group['derived_at'])[:16].replace('T', ' ')}")

    def remove():
        chosen = listbox.curselection()
        if not chosen:
            messagebox.showerror('入力エラー', '削除するグループを選んでください。', parent=dialog)
            return
        name = groups[chosen[0]]['name']
        used = models_using(feature_set, name)
        warning = (f'\n\nこのグループで学習した学習器が {len(used)} 件あります。'
                   '削除後はそれらの学習器で予測・再学習ができなくなります。') if used else ''
        if not messagebox.askyesno('確認', f'{name} を削除します。元に戻せません。{warning}\n\n削除しますか？',
                                   icon='warning', parent=dialog):
            return
        try:
            delete_group(feature_set, name)
        except (OSError, ValueError) as error:
            messagebox.showerror('削除できません', str(error), parent=dialog)
            return
        dialog.destroy()
        loaded = tab.loaded_selection is not None and name in tab.loaded_selection[1]
        messagebox.showinfo('削除しました', f'{name} を削除しました。' + (
            '\n表示中のデータは、読み込み直すまで残ります。' if loaded else ''), parent=tab)
        tab.refresh_samples()

    footer = ttk.Frame(dialog)
    footer.pack(fill='x', padx=10, pady=8)
    ttk.Button(footer, text='削除', command=remove).pack(side='right')
    ttk.Button(footer, text='閉じる', command=dialog.destroy).pack(side='right', padx=6)
