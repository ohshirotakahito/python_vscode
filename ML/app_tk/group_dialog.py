"""Dialog: make a new group (sample) such as CLTNA_r1 from chosen files of a loaded sample."""
import tkinter as tk
from tkinter import messagebox, ttk

import numpy as np
import pandas as pd

from common.derived_samples import (composition_keys, create_group, delete_group, group_base,
                                    group_name, list_groups, models_using, next_suffix)
from common.feature_store import resolve_version
from common.file_review import KEYS, file_statistics
from lib.file_review import file_label


def open_group_dialog(tab):
    """``tab`` is the inspection tab: uses its loaded files, current filter result and runner."""
    if tab.loaded_selection is None or tab.files.empty:
        messagebox.showerror('入力エラー', '先に統計を読み込んでください。', parent=tab)
        return
    feature_set, samples, _, resolved, experiment = tab.loaded_selection
    sources = dict(getattr(tab, 'sample_sources', {}))
    dialog = tk.Toplevel(tab)
    dialog.title('グループを作成・編集')
    dialog.geometry('890x700')
    dialog.transient(tab.winfo_toplevel())
    dialog.grab_set()
    header = ttk.Frame(dialog)
    header.pack(fill='x', padx=10, pady=(10, 6))
    actions = ttk.Frame(header)
    actions.pack(side='right', anchor='n')
    ttk.Label(header, wraplength=560, text=(
        '新規作成は自動で連番を付けます。学習に未使用のグループは同じ名前で上書きできます（旧版は残ります）。'
        '除外したファイルを戻すには作成時の元のサンプルを読み込んでください。')).pack(
        side='left', padx=(0, 8))

    top = ttk.Frame(dialog)
    top.pack(fill='x', padx=10)
    ttk.Label(top, text='元のサンプル').pack(side='left')
    sample_var = tk.StringVar(value=tab.color_sample.get() if tab.color_sample.get() in samples else samples[0])
    sample_combo = ttk.Combobox(top, textvariable=sample_var, values=list(samples), state='readonly', width=24)
    sample_combo.pack(side='left', padx=6)
    ttk.Label(top, text='グループ').pack(side='left')
    target = ttk.Combobox(top, state='readonly', width=32)
    target.pack(side='left', padx=6)
    editable = {}
    edit_version = None

    name_bar = ttk.Frame(dialog)
    name_bar.pack(fill='x', padx=10, pady=6)
    ttk.Label(name_bar, text='保存名').pack(side='left')
    prefix = ttk.Label(name_bar, text='', font=('', 10, 'bold'))
    prefix.pack(side='left', padx=(6, 0))
    suffix_var = tk.StringVar()
    suffix = ttk.Entry(name_bar, textvariable=suffix_var, width=18)
    suffix.pack(side='left')
    ttk.Label(name_bar, text='（後半は英数字・_・-）').pack(side='left', padx=4)

    templates = {}
    transfer = ttk.Frame(dialog)
    transfer.pack(fill='x', padx=10, pady=(0, 6))
    ttk.Label(transfer, text='別の特徴量セットからファイル・区間だけを選択').pack(side='left')
    template = ttk.Combobox(transfer, state='readonly', width=44,
                            postcommand=lambda: load_templates())
    template.pack(side='left', padx=4)
    ttk.Button(transfer, text='構成を取り込む', command=lambda: import_template()).pack(side='left')

    units = ttk.Frame(dialog)
    units.pack(fill='x', padx=10, pady=(0, 6))
    width_var = tk.StringVar(value='10')
    region_seconds = None
    ttk.Button(units, text='ファイル単位', command=lambda: switch_unit(None)).pack(side='left')
    ttk.Label(units, text='区間幅（秒）').pack(side='left', padx=(12, 3))
    ttk.Entry(units, textvariable=width_var, width=6).pack(side='left')
    ttk.Button(units, text='タイムリージョンに分割',
               command=lambda: switch_unit(width_var.get())).pack(side='left', padx=5)
    unit_label = ttk.Label(units, foreground='#60a5fa')
    unit_label.pack(side='left')
    buttons = ttk.Frame(dialog)
    buttons.pack(fill='x', padx=10)
    stat_columns = [column for column in tab.files.select_dtypes(include='number') if '.' in column]
    stat_bar = ttk.Frame(dialog)
    stat_vars = []
    for index, default in enumerate(('relative_signal.mean', 'duration.mean'), start=1):
        ttk.Label(stat_bar, text=f'統計列 {index}').pack(side='left', padx=(0, 4))
        variable = tk.StringVar(value=default if default in stat_columns else '')
        stat_vars.append(variable)
        combo = ttk.Combobox(stat_bar, textvariable=variable, values=['', *stat_columns],
                             state='readonly', width=24)
        combo.pack(side='left', padx=(0, 12))
        combo.bind('<<ComboboxSelected>>', lambda _event: update_statistics())

    list_frame = ttk.Frame(dialog)
    files_list = ttk.Treeview(list_frame, columns=('file', 'ex_id', 'events', 'stat1', 'stat2'),
                              show='headings', selectmode='extended', height=18)
    headings = {}
    sort_slot = None
    descending = False
    for column, label, width in (('file', 'ファイル', 80), ('ex_id', '実験ID', 330),
                                 ('events', 'イベント数', 90), ('stat1', '', 175),
                                 ('stat2', '', 175)):
        numeric = column in ('events', 'stat1', 'stat2')
        headings[column] = label
        files_list.heading(column, text=label, command=lambda slot=column: sort_by(slot))
        files_list.column(column, width=width, anchor='e' if numeric else 'w',
                          stretch=column == 'ex_id')
    scroll = ttk.Scrollbar(list_frame, orient='vertical', command=files_list.yview)
    horizontal = ttk.Scrollbar(list_frame, orient='horizontal', command=files_list.xview)
    files_list.configure(yscrollcommand=scroll.set, xscrollcommand=horizontal.set)
    files_list.grid(row=0, column=0, sticky='nsew')
    scroll.grid(row=0, column=1, sticky='ns')
    horizontal.grid(row=1, column=0, sticky='ew')
    list_frame.columnconfigure(0, weight=1)
    list_frame.rowconfigure(0, weight=1)
    count = ttk.Label(dialog, text='', foreground='#60a5fa')
    rows = []

    def source_of(sample):
        return sources.get(sample, (sample, experiment))

    def update_count(_event=None):
        chosen = files_list.selection()
        events = sum(int(rows[int(item)]['events']) for item in chosen)
        unit = '区間' if region_seconds else 'ファイル'
        count.configure(text=f'選択：{len(chosen)} / {len(rows)} {unit}、{events:,} イベント')

    def fill(_event=None):
        templates.clear()
        sample = sample_var.get()
        source, _ = source_of(sample)
        editable.clear()
        for name, versions in tab._source_versions.items():
            if not versions or versions[0].get('feature_set') != feature_set:
                continue
            origin = versions[0].get('derived_from') or {}
            if origin and name == source and versions[0]['run_id'] == resolved[sample]:
                editable[name] = versions[0]
            elif origin.get('sample') == source and origin.get('run_id') == resolved[sample]:
                editable[name] = versions[0]
        target.configure(values=['新規作成', *sorted(editable)])
        target.current(0)
        change_target()

    def row_key(row):
        key = (str(row['sample_name']), str(row['ex_id']))
        return key + (int(row['region']),) if region_seconds else key

    def switch_unit(value):
        try:
            seconds = None if value is None else int(value)
            if seconds is not None and seconds < 1:
                raise ValueError
        except ValueError:
            messagebox.showerror('区間幅', '1以上の整数（秒）を入力してください。', parent=dialog)
            return
        if seconds == region_seconds:
            return
        if region_seconds and not messagebox.askyesno(
                '選択の変更', '選択中の区間を含むファイル全体が選択されます。切り替えますか？', parent=dialog):
            return
        chosen = {row_key(rows[int(i)])[:2] for i in files_list.selection()}
        if draw_rows(seconds):
            files_list.selection_set([str(i) for i, r in enumerate(rows) if row_key(r)[:2] in chosen])
            update_count()

    def load_templates():
        source, _ = source_of(sample_var.get())
        templates.clear()
        for other in ('rmb', 'rmc', 'rmd', 'rme'):
            if other == feature_set:
                continue
            for group in list_groups(other):
                if group['source'] == source and group['status'] == 'complete':
                    templates[f"{other} / {group['name']}"] = (other, group['name'])
        template.configure(values=list(templates) or ['同じ元サンプルのグループなし'])

    def import_template():
        if template.get() not in templates:
            messagebox.showinfo('構成の取り込み', '別の特徴量セットのグループを選んでください。', parent=dialog)
            return
        try:
            version = resolve_version(*templates[template.get()])
            seconds = version['derived_from'].get('region_seconds')
            if draw_rows(seconds, version) and seconds:
                width_var.set(str(seconds))
        except (OSError, ValueError, KeyError) as error:
            messagebox.showerror('構成を取り込めません', str(error), parent=dialog)

    def draw_rows(seconds, template_version=None):
        nonlocal region_seconds
        sample = sample_var.get()
        if seconds:
            try:
                frame = file_statistics(tab.events.loc[tab.events['sample'].eq(sample)], seconds)
            except ValueError as error:
                messagebox.showerror('分割できません', str(error), parent=dialog)
                return False
        else:
            frame = tab.files.loc[tab.files['sample'].eq(sample)].copy()
        if template_version:
            source, _ = source_of(sample)
            current = next((v for v in tab._source_versions.get(source, [])
                            if v['run_id'] == resolved[sample]), None)
            if current is None:
                raise ValueError('元のサンプルを読み込み直してください。')
            chosen = composition_keys(template_version, source, current.get('ex'), frame)
        region_seconds = seconds
        unit_label.configure(text=f'{seconds}秒ごと（開始時刻基準・イベントのある区間のみ）'
                             if seconds else 'ファイル単位で選択中')
        files_list.column('file', width=205 if seconds else 80)
        headings['file'] = 'ファイル・区間（秒）' if seconds else 'ファイル'
        files_list.column('ex_id', width=205 if seconds else 330)
        frame['_number'] = frame['sample_name'].str.extract(r'#(\d+)', expand=False).astype(float)
        order = ['_number', 'ex_id', 'sample_name'] + (['region'] if seconds else [])
        frame = frame.sort_values(order, kind='stable')
        rows[:] = [row for _, row in frame.iterrows()]
        files_list.delete(*files_list.get_children())
        labels = {name: file_label(name) for name in frame['sample_name'].unique()}
        for index, row in enumerate(rows):
            label = labels[row['sample_name']]
            if seconds:
                n = int(row['region'])
                label += f'_T{n:03d}  [{(n-1)*seconds}, {n*seconds})'
            files_list.insert('', 'end', iid=str(index), values=(
                label, row['ex_id'], f"{int(row['events']):,}"))
        update_statistics()
        if template_version:
            files_list.selection_set([str(i) for i, row in enumerate(rows) if row_key(row) in chosen])
            update_count()
        return True

    def base_name():
        sample = sample_var.get()
        source, _ = source_of(sample)
        version = next((v for v in tab._source_versions.get(source, [])
                        if v['run_id'] == resolved[sample]), None)
        return group_base(source, version)

    def change_target(_event=None):
        nonlocal edit_version
        template.set('別の特徴量セットのグループ')
        version = editable.get(target.get())
        source, _ = source_of(sample_var.get())
        loaded = target.get() == source and version is not None
        origin = version['derived_from'] if version and not loaded else {}
        seconds = origin.get('region_seconds')
        if seconds:
            width_var.set(str(seconds))
        if not draw_rows(seconds):
            target.current(0)
            change_target()
            return
        used = version is not None and bool(models_using(feature_set, target.get()))
        overwrite = version is not None and not used
        edit_version = version if overwrite else None
        prefix.configure(text=target.get() if overwrite else f'{base_name()}_')
        suffix.configure(state='disabled' if overwrite else 'normal')
        suffix_var.set('' if overwrite else next_suffix(feature_set, base_name()))
        save.configure(text='▶ 上書き保存' if overwrite else '▶ グループを作成')
        if used:
            messagebox.showinfo('学習に使用済み', 'このグループは学習に使用済みのため、別名で新規作成します。', parent=dialog)
        if not version or loaded:
            select_filtered()
            return
        chosen = {tuple(pair) for pair in origin['regions' if seconds else 'files']}
        files_list.selection_set([str(i) for i, row in enumerate(rows)
                                  if row_key(row) in chosen])
        update_count()

    def sort_by(slot):
        nonlocal sort_slot, descending
        if headings[slot] == '—':
            return
        descending = slot == sort_slot and not descending
        sort_slot = slot
        apply_order()

    def apply_order():
        for slot, label in headings.items():
            arrow = (' ▼' if descending else ' ▲') if slot == sort_slot else ''
            files_list.heading(slot, text=label + arrow)
        if sort_slot is None:
            return
        # Keep item IDs tied to rows. The initial order already uses numeric file and region IDs.
        order = range(len(rows))
        if sort_slot == 'file':
            if descending:
                order = reversed(order)
        else:
            key = headings[sort_slot] if sort_slot in ('stat1', 'stat2') else sort_slot
            values = pd.Series([row.get(key) for row in rows])
            order = values.sort_values(ascending=not descending, kind='stable', na_position='last').index
        files_list.set_children('', *map(str, order))

    def update_statistics():
        nonlocal sort_slot, descending
        for slot, variable in zip(('stat1', 'stat2'), stat_vars):
            column = variable.get()
            headings[slot] = column or '—'
            if slot == sort_slot and not column:
                sort_slot, descending = 'file', False
            for index, row in enumerate(rows):
                value = row.get(column)
                files_list.set(str(index), slot, f'{value:.6g}' if pd.notna(value) else '—')
        apply_order()

    def select_filtered():
        chosen = set(tab.filtered[KEYS].astype(str).itertuples(index=False, name=None))
        files_list.selection_set([str(i) for i, row in enumerate(rows)
                                  if tuple(str(row[key]) for key in KEYS) in chosen])
        update_count()

    def toggle_file(event, extend=False):
        item = files_list.identify_row(event.y)
        if files_list.identify_region(event.x, event.y) not in ('tree', 'cell') or not item:
            return
        anchor = files_list.focus()
        if extend and anchor:
            low, high = sorted((files_list.index(anchor), files_list.index(item)))
            items = files_list.get_children()[low:high + 1]
            change = files_list.selection_add if anchor in files_list.selection() else files_list.selection_remove
            change(items)
        else:
            files_list.focus(item)
            files_list.selection_toggle(item)
        files_list.focus_set()
        return 'break'

    files_list.bind('<<TreeviewSelect>>', update_count)
    files_list.bind('<Button-1>', toggle_file)
    files_list.bind('<Shift-Button-1>', lambda event: toggle_file(event, extend=True))
    ttk.Button(buttons, text='絞り込み結果を選択', command=select_filtered).pack(side='left')
    ttk.Button(buttons, text='すべて選択',
               command=lambda: files_list.selection_set(files_list.get_children())).pack(side='left', padx=4)
    ttk.Button(buttons, text='すべて解除',
               command=lambda: files_list.selection_remove(files_list.selection())).pack(side='left')
    stat_bar.pack(fill='x', padx=10, pady=(6, 0))
    ttk.Label(dialog, text='クリックで選択／解除、Shift＋クリックで範囲選択。絞り込み結果は該当ファイルの全区間を選択します。').pack(
        anchor='w', padx=10, pady=(6, 0))
    list_frame.pack(fill='both', expand=True, padx=10, pady=4)
    count.pack(anchor='w', padx=10)
    sample_combo.bind('<<ComboboxSelected>>', fill)
    target.bind('<<ComboboxSelected>>', change_target)

    def create():
        sample = sample_var.get()
        source, source_experiment = source_of(sample)
        try:
            version = edit_version
            name = target.get() if version else group_name(base_name(), suffix_var.get())
        except ValueError as error:
            messagebox.showerror('名前エラー', str(error), parent=dialog)
            return
        chosen = [rows[int(item)] for item in files_list.selection()]
        if not chosen:
            messagebox.showerror('入力エラー', '一覧から1件以上選んでください。', parent=dialog)
            return
        files = {row_key(r)[:2] for r in chosen}
        regions = [row_key(r) for r in chosen] if region_seconds else None
        detail = f'、{len(regions)} 区間（{region_seconds}秒幅）' if regions else ''
        events = int(np.sum([r['events'] for r in chosen]))
        edit_id = version['run_id'] if version else None
        action = '上書き保存（旧版は保持）' if version else '作成'
        if not messagebox.askyesno('確認', f'{name} を{action}します。\n{len(files)} ファイル{detail}、{events:,} イベント\n'
                                   f'元：{source}（{resolved[sample]}）', parent=dialog):
            return
        rules = list(tab.rules)
        run_id = resolved[sample]

        def task(progress):
            version = resolve_version(feature_set, source, run_id, experiment=source_experiment or None)
            return create_group(feature_set, version, name, files, rules=rules, progress=progress,
                                edit_run_id=edit_id, region_seconds=region_seconds, regions=regions)

        def done(record):
            messagebox.showinfo('保存しました', f"{name} を{action}しました（{record['event_count']:,} イベント）。"
                                + ('\n新版を使うには最新版を選んで読み込み直してください。' if version else ''), parent=tab)
            tab.on_features_changed()

        dialog.destroy()
        tab.runner.run(task, tab.progress, on_done=done)

    save = ttk.Button(actions, style='Execute.TButton', command=create)
    save.pack(side='right')
    ttk.Button(actions, text='キャンセル', command=dialog.destroy).pack(side='right', padx=6)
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
        tab.on_features_changed()

    footer = ttk.Frame(dialog)
    footer.pack(fill='x', padx=10, pady=8)
    ttk.Button(footer, text='削除', command=remove).pack(side='right')
    ttk.Button(footer, text='閉じる', command=dialog.destroy).pack(side='right', padx=6)
