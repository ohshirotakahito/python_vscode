"""Dialog: make a new group (sample) such as CLTNA_r1 from chosen files of a loaded sample."""
import tkinter as tk
from tkinter import messagebox, ttk

import numpy as np
import pandas as pd

from common.derived_samples import (composition_keys, composition_templates, create_group, delete_group, deletion_impact, group_base,
                                    group_name, models_using, next_suffix)
from common.group_catalog import group_catalog, parent_key
from common.feature_store import resolve_version
from common.file_review import KEYS, file_statistics, load_events
from lib.file_review import file_label


def open_group_dialog(tab, *, editing=None):
    """``tab`` is the inspection tab: uses its loaded files, current filter result and runner."""
    if editing:
        version, parent, events, files = editing
        source = parent['sample']
        feature_set, samples = parent['feature_set'], [source]
        resolved, experiment = {source: parent['run_id']}, parent.get('ex')
        sources = {}
        filtered, rules = files, list(version['derived_from'].get('rules', []))
    elif tab.loaded_selection is None or tab.files.empty:
        messagebox.showerror('入力エラー', '先に統計を読み込んでください。', parent=tab)
        return
    else:
        feature_set, samples, _, resolved, experiment = tab.loaded_selection
        sources = dict(getattr(tab, 'sample_sources', {}))
        events, files, filtered, rules = tab.events, tab.files, tab.filtered, list(tab.rules)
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
        '新規作成は末尾に _r年月日_時分（日本時間）を付けます。未学習のグループは上書きできます（旧版は残ります）。'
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
    suggested_suffix = ''

    name_bar = ttk.Frame(dialog)
    name_bar.pack(fill='x', padx=10, pady=6)
    ttk.Label(name_bar, text='保存名').pack(side='left')
    prefix = ttk.Label(name_bar, text='', font=('', 10, 'bold'))
    prefix.pack(side='left', padx=(6, 0))
    suffix_var = tk.StringVar()
    suffix = ttk.Entry(name_bar, textvariable=suffix_var, width=18)
    suffix.pack(side='left')
    ttk.Label(name_bar, text='（後半は英数字・_・-）').pack(side='left', padx=4)

    transfer = ttk.Frame(dialog)
    transfer.pack(fill='x', padx=10, pady=(0, 6))
    ttk.Label(transfer, text='別の特徴量セット・削除済みの構成からファイルと区間を選択').pack(side='left')
    ttk.Button(transfer, text='構成を取り込む…', command=lambda: load_templates()).pack(side='left', padx=6)
    imported = ttk.Label(transfer)
    imported.pack(side='left')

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
    stat_columns = [column for column in files.select_dtypes(include='number') if '.' in column]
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
        current = next((v for v in tab._source_versions.get(source, [])
                        if v['run_id'] == resolved[sample_var.get()]), None)
        if not current:
            messagebox.showerror('構成の取り込み', '元のサンプルを読み込み直してください。', parent=dialog)
            return
        templates = [v for other in ('rmb', 'rmc', 'rmd', 'rme')
                     for v in composition_templates(other, source, current.get('ex'))
                     if other != feature_set or v.get('archived_at')]
        if not templates:
            messagebox.showinfo('構成の取り込み', '同じサンプル・実験フォルダで取り込める構成がありません。', parent=dialog)
            return
        picker = tk.Toplevel(dialog)
        picker.title(f'{source} の構成を取り込む')
        picker.transient(dialog)
        picker.grab_set()
        ttk.Label(picker, text='クリックで複数選択できます。選んだ構成をまとめて現在の選択と置き換えます。').pack(padx=10, pady=8)
        listing = tk.Listbox(picker, selectmode='multiple', exportselection=False, width=84, height=14)
        scroll = ttk.Scrollbar(picker, command=listing.yview)
        listing.configure(yscrollcommand=scroll.set)
        for v in templates:
            origin = v['derived_from']
            unit = f"{origin['region_seconds']}秒 × {len(origin['regions'])}区間" if 'regions' in origin else 'ファイル単位'
            mark = '※' if v['missing_parent'] else ''
            if v.get('archived_at'):
                mark += f"【削除済み・{v['run_id'][:15]}】"
            listing.insert('end', f"{mark}{v['feature_set']}   {v['sample']}    {len(origin['files'])}ファイル    {unit}")
        if any(v['missing_parent'] for v in templates):
            ttk.Label(picker, text='※ 親の旧版がないため、残っているファイル・区間の指定を使用します。').pack()

        def close():
            picker.destroy()
            dialog.grab_set()

        def apply_selection():
            selected = [templates[i] for i in listing.curselection()]
            widths = {v['derived_from'].get('region_seconds') for v in selected}
            if len(widths) != 1:
                messagebox.showinfo('構成の取り込み', '同じ単位・区間幅の構成を1件以上選んでください。', parent=picker)
                return
            seconds = widths.pop()
            if not seconds and any(v['missing_parent'] for v in selected):
                if not messagebox.askyesno('ファイル単位の取り込み',
                        '親の旧版の区間指定を確認できません。対象ファイルの全区間を選択しますか？', parent=picker):
                    return
            try:
                if draw_rows(seconds, selected):
                    if seconds:
                        width_var.set(str(seconds))
                    imported.configure(text=f'{len(selected)}件の構成を取り込みました')
                    close()
            except (OSError, ValueError, KeyError) as error:
                messagebox.showerror('構成を取り込めません', str(error), parent=picker)

        picker.protocol('WM_DELETE_WINDOW', close)
        ttk.Button(picker, text='選択した構成を取り込む', command=apply_selection).pack(side='bottom', pady=8)
        scroll.pack(side='right', fill='y')
        listing.pack(fill='both', expand=True, padx=8)

    def draw_rows(seconds, templates=None):
        nonlocal region_seconds
        sample = sample_var.get()
        if seconds:
            try:
                frame = file_statistics(events.loc[events['sample'].eq(sample)], seconds)
            except ValueError as error:
                messagebox.showerror('分割できません', str(error), parent=dialog)
                return False
        else:
            frame = files.loc[files['sample'].eq(sample)].copy()
        if templates:
            source, _ = source_of(sample)
            current = next((v for v in tab._source_versions.get(source, [])
                            if v['run_id'] == resolved[sample]), None)
            if current is None:
                raise ValueError('元のサンプルを読み込み直してください。')
            chosen = set().union(*(composition_keys(v, source, current.get('ex'), frame) for v in templates))
        imported.configure(text='')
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
        if templates:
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
        nonlocal edit_version, suggested_suffix
        version = editable.get(target.get())
        origin = version['derived_from'] if version else {}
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
        suggested_suffix = '' if overwrite else next_suffix(feature_set, base_name())
        suffix_var.set(suggested_suffix)
        save.configure(text='▶ 上書き保存' if overwrite else '▶ グループを作成')
        if used:
            messagebox.showinfo('学習に使用済み', 'このグループは学習に使用済みのため、別名で新規作成します。', parent=dialog)
        if not version:
            select_filtered()
            return
        chosen = {tuple(pair) for pair in origin['regions' if seconds else 'files']}
        if not chosen or not chosen.issubset({row_key(row) for row in rows}):
            messagebox.showerror('編集できません', '保存した構成と読み込んだデータが一致しません。新規作成に戻ります。', parent=dialog)
            target.current(0)
            change_target()
            return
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
        chosen = set(filtered[KEYS].astype(str).itertuples(index=False, name=None))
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
        nonlocal suggested_suffix
        sample = sample_var.get()
        source, source_experiment = source_of(sample)
        try:
            version = edit_version
            if not version and suffix_var.get() == suggested_suffix:
                suggested_suffix = next_suffix(feature_set, base_name())
                suffix_var.set(suggested_suffix)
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
    if editing:
        if version['sample'] not in editable or editable[version['sample']]['run_id'] != version['run_id']:
            dialog.destroy()
            messagebox.showerror('編集できません', '版が変更されました。一覧を更新してください。', parent=tab)
            return
        target.set(version['sample'])
        change_target()


def open_group_manager(tab):
    feature_set = tab.feature_set.get()
    records, latest, refs = group_catalog(feature_set)
    dialog = tk.Toplevel(tab)
    dialog.title(f'グループ管理　{feature_set}')
    dialog.geometry('980x640')
    dialog.transient(tab.winfo_toplevel())
    dialog.grab_set()
    header = ttk.Frame(dialog)
    header.pack(fill='x', padx=10, pady=8)
    footer = ttk.Frame(dialog)
    footer.pack(side='bottom', fill='x', padx=10, pady=8)
    panes = ttk.Panedwindow(dialog, orient='vertical')
    panes.pack(fill='both', expand=True, padx=10)
    top, bottom = ttk.Frame(panes), ttk.Frame(panes)
    panes.add(top, weight=3)
    panes.add(bottom, weight=2)
    tree = ttk.Treeview(top, columns=('state', 'date', 'files', 'events'), selectmode='browse')
    for col, title, width in (('#0', '元の版 → 派生グループ → 学習器', 380), ('state', '状態', 100),
                              ('date', '保存日時', 160), ('files', 'ファイル', 80), ('events', 'イベント', 100)):
        tree.heading(col, text=title)
        tree.column(col, width=width, stretch=col == '#0', anchor='w' if col == '#0' else 'center')
    details = tk.Text(bottom, height=10, wrap='char')
    for frame, widget in ((top, tree), (bottom, details)):
        scroll = ttk.Scrollbar(frame, command=widget.yview)
        scroll.pack(side='right', fill='y')
        widget.configure(yscrollcommand=scroll.set)
        widget.pack(fill='both', expand=True)
    nodes, keys, descriptions = {}, {}, {}

    def insert(key, visiting):
        if key in nodes:
            return nodes[key]
        if key in visiting:
            return ''
        name, run = key
        v = records.get(key)
        if v:
            parent = insert(parent_key(v), visiting | {key})
            state = ('削除済み' if v.get('archived_at') else '最新版' if latest.get(name) == key
                     else '旧版' if v.get('status') == 'complete' else v.get('status', '不明'))
            date = str(v.get('derived_at', ''))[:19].replace('T', ' ')
            item = tree.insert(parent, 'end', text=name, open=True, values=(
                state, date, len(v['derived_from'].get('files', [])), v.get('event_count', '—')))
            keys[item] = key
            descriptions[item] = f"{name}　{state}　版 {run}\nプロジェクト　{v.get('ex') or '不明'}　元の版　{' / '.join(parent_key(v))}"
        else:
            item = tree.insert('', 'end', text=f'{name}　{run}', open=True)
            descriptions[item] = f'参照元　{name}　{run}'
        for ref in (key, (name, None)):
            for model in refs[ref]:
                label = f"学習器　{model.get('algorithm', '')}　{model.get('created_at', '')}"
                if ref[1] is None:
                    label += '（版不明）'
                child = tree.insert(item, 'end', text=label)
                descriptions[child] = f"{label}\n{model['run_dir']}\n使用サンプル　{', '.join(model.get('smns') or [])}"
        nodes[key] = item
        return item

    for key in sorted(records):
        insert(key, set())

    def selected():
        return keys.get(tree.selection()[0]) if tree.selection() else None

    def show(_event=None):
        key = selected()
        item = tree.selection()[0] if tree.selection() else ''
        lines = [descriptions.get(item, '版を選択すると保存した構成が表示されます。')]
        if key:
            v = records[key]
            origin = v['derived_from']
            if v.get('archived_at'):
                lines.append('構成の保管日時　' + v['archived_at'] + '　元のサンプルから「構成を取り込む」で再利用できます。')
            lines.extend(str(m['run_dir']) for m in refs[key] + refs[key[0], None])
            lines.append('絞り込み条件　' + str(origin.get('rules') or 'なし'))
            width = origin.get('region_seconds')
            lines.append(f'ファイル・実験ID・区間番号（{width}秒幅）' if width else 'ファイル・実験ID')
            lines.extend('　'.join(map(str, row)) for row in origin.get('regions' if width else 'files', []))
        details.configure(state='normal')
        details.delete('1.0', 'end')
        details.insert('end', '\n'.join(lines))
        details.configure(state='disabled')
        edit.configure(state='normal' if key and latest.get(key[0]) == key else 'disabled')
        delete.configure(state='normal' if key and not records[key].get('archived_at') else 'disabled')

    def create():
        if not tab.loaded_selection or tab.loaded_selection[0] != feature_set or tab.files.empty:
            messagebox.showinfo('新規作成', 'この特徴量セットの統計を読み込んでください。', parent=dialog)
            return
        dialog.destroy()
        open_group_dialog(tab)

    def edit_selected():
        version = records[selected()]
        source, run = parent_key(version)

        def task(progress):
            try:
                parent = resolve_version(feature_set, source, run)
            except FileNotFoundError:
                parent = resolve_version(feature_set, version['sample'], version['run_id'])
            sample = parent['sample']
            events = load_events(feature_set, [sample], progress, {sample: parent})
            return version, parent, events, file_statistics(events)

        def ready(data):
            if (data[1]['sample'], data[1]['run_id']) != (source, run):
                if not messagebox.askyesno('元の版が見つかりません',
                        '保存済みグループ内のイベントだけで編集しますか？除外済みのイベントは戻せません。', parent=tab):
                    return
            if tab.feature_set.get() != feature_set:
                messagebox.showinfo('編集を中止しました', '読み込み中に特徴量セットが変わりました。', parent=tab)
                return
            tab.refresh_samples()
            open_group_dialog(tab, editing=data)

        dialog.destroy()
        tab.runner.run(task, tab.progress, on_done=ready)

    def remove():
        name = selected()[0]
        try:
            impact = deletion_impact(feature_set, name)
        except (OSError, ValueError) as error:
            messagebox.showerror('影響を確認できません', str(error), parent=dialog)
            return
        groups_used = impact['groups']
        models = impact['models']
        warning = f"\n構成を保存する版数：{len(impact['revisions'])} 件"
        if groups_used:
            warning += f'\n\n派生グループ（{len(groups_used)}件）は残ります。\n' + '、'.join(groups_used)
        if models:
            warning += f'\n\n学習器（{len(models)}件）の予測・再学習に影響があります。\n' + '\n'.join(models)
        confirm = tk.Toplevel(dialog)
        confirm.title('削除の確認')
        confirm.transient(dialog)
        confirm.grab_set()
        ttk.Label(confirm, text=f'{name} の全版のイベントを削除します。元に戻せません。',
                  wraplength=610).pack(anchor='w', padx=10, pady=8)
        details = tk.Text(confirm, width=76, height=14, wrap='char')
        bar = ttk.Scrollbar(confirm, command=details.yview)
        details.configure(yscrollcommand=bar.set)
        details.insert('end', warning.strip() + '\n\n保存する構成：元のサンプルと版、ファイル、区間、絞り込み条件')
        details.configure(state='disabled')
        actions = ttk.Frame(confirm)
        actions.pack(side='bottom', fill='x', padx=10, pady=8)
        bar.pack(side='right', fill='y')
        details.pack(fill='both', expand=True, padx=10)
        approved = tk.BooleanVar(master=confirm, value=False)

        def accept():
            approved.set(True)
            confirm.destroy()

        ttk.Button(actions, text='構成を保存して削除', command=accept).pack(side='right')
        ttk.Button(actions, text='キャンセル', command=confirm.destroy).pack(side='right', padx=6)
        confirm.bind('<Escape>', lambda _: confirm.destroy())
        dialog.wait_window(confirm)
        if not dialog.winfo_exists():
            return
        dialog.grab_set()
        if not approved.get():
            return
        try:
            archive = delete_group(feature_set, name, expected=impact)
        except (OSError, ValueError) as error:
            messagebox.showerror('削除できません', str(error), parent=dialog)
            return
        dialog.destroy()
        loaded = tab.loaded_selection is not None and name in tab.loaded_selection[1]
        messagebox.showinfo('削除しました', f'{name} を削除しました。\n構成の保存先：{archive}' + (
            '\n表示中のデータは、読み込み直すまで残ります。' if loaded else ''), parent=tab)
        tab.on_features_changed()

    ttk.Button(header, text='新規作成', command=create).pack(side='left')
    edit = ttk.Button(header, text='選択した最新版を編集', command=edit_selected)
    edit.pack(side='left', padx=8)
    ttk.Label(header, text='版を選ぶと下に構成を表示します。学習器は使用した版の下に表示します。').pack(side='left')
    delete = ttk.Button(footer, text='同名の全版を削除…', command=remove)
    delete.pack(side='right')
    ttk.Button(footer, text='閉じる', command=dialog.destroy).pack(side='right', padx=6)
    tree.bind('<<TreeviewSelect>>', show)
    show()
