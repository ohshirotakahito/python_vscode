"""Read-only, on-demand listing of one BNAL result folder."""

import os
from pathlib import Path
import queue
import threading
import tkinter as tk
from tkinter import messagebox, ttk


def bnal_folder_path(row):
    """Use the exact share stored on the detail row."""
    root = row.get('root')
    if not root:
        raise ValueError('BNAL フォルダが記録されている行を選んでください。')
    project, sample, target = (row.get(key) for key in ('experiment', 'sample', 'target'))
    for name in (project, sample, target):
        if not name or name in ('.', '..') or any(char in name for char in '/\\:\x00'):
            raise ValueError('フォルダのパスを確認できませんでした。')
    return Path(root) / project / sample / f'{sample}_10k_Sample' / 'T' / f'BNAL@{target}'


def local_path(path):
    """Use the Windows extended path prefix when needed."""
    if os.name == 'nt':
        path = os.path.abspath(path)
        if len(path) >= 248 and not path.startswith('\\\\?\\'):
            path = '\\\\?\\UNC\\' + path[2:] if path.startswith('\\\\') else '\\\\?\\' + path
    return path


def read_folder(path, cancelled):
    """List immediate entries using directory metadata only."""
    entries = []
    with os.scandir(local_path(path)) as stream:
        for item in stream:
            if cancelled():
                return []
            entries.append((item.name, item.is_dir(follow_symlinks=False)))
    return sorted(entries, key=lambda entry: (not entry[1], entry[0].casefold()))


def show_folder_contents(window, row):
    owner = window.winfo_toplevel()
    if getattr(owner, 'read_only', False):
        return
    try:
        path = bnal_folder_path(row)
    except ValueError as exc:
        messagebox.showinfo('BNAL フォルダの内容', str(exc), parent=owner)
        return

    dialog = tk.Toplevel(owner)
    dialog.title(f"BNAL フォルダの内容  |  {row['sample']} / {row['target']}")
    dialog.geometry('860x480')
    dialog.transient(owner)
    path_text = tk.StringVar(dialog, value=str(path))
    ttk.Entry(dialog, textvariable=path_text, state='readonly').pack(fill='x', padx=8, pady=8)
    actions = ttk.Frame(dialog, padding=(8, 0, 8, 8))
    actions.pack(fill='x')
    status = tk.StringVar(dialog)
    ttk.Label(actions, textvariable=status).pack(side='left')
    ttk.Button(actions, text='閉じる', command=dialog.destroy).pack(side='right')
    tree = owner.table(('name', 'kind'), ('名前', '種類'), 16, expand=True, parent=dialog)
    tree.column('name', width=660, stretch=True)
    tree.column('kind', width=100)

    results = queue.Queue()
    cancelled = threading.Event()
    timer = None

    def show_entries(entries, start=0):
        nonlocal timer
        timer = None
        for name, is_folder in entries[start:start + 200]:
            tree.insert('', 'end', values=(name, 'フォルダ' if is_folder else 'ファイル'))
        if start + 200 < len(entries):
            timer = dialog.after_idle(show_entries, entries, start + 200)
            return
        count = sum(not is_folder and name.startswith('B@@') and name.lower().endswith('.tdms')
                    for name, is_folder in entries)
        status.set(f'{len(entries):,}件（直下のB@@ TDMS {count:,}件）')
        reload_button.state(['!disabled'])

    def poll():
        nonlocal timer
        timer = None
        try:
            entries, error = results.get_nowait()
        except queue.Empty:
            timer = dialog.after(80, poll)
            return
        if error:
            status.set(error)
            reload_button.state(['!disabled'])
        else:
            show_entries(entries)

    def reload():
        nonlocal timer
        reload_button.state(['disabled'])
        tree.delete(*tree.get_children())
        status.set('フォルダの内容を読み込み中…')

        def worker():
            try:
                results.put((read_folder(path, cancelled.is_set), ''))
            except FileNotFoundError:
                results.put(([], 'フォルダが見つかりませんでした。'))
            except OSError as exc:
                results.put(([], f'フォルダを読み込めませんでした（{exc.strerror or exc}）。'))

        threading.Thread(target=worker, daemon=True).start()
        timer = dialog.after(80, poll)

    def on_destroy(event):
        if event.widget == dialog:
            cancelled.set()
            if timer is not None:
                dialog.after_cancel(timer)

    reload_button = ttk.Button(actions, text='再読込', command=reload)
    reload_button.pack(side='right', padx=8)
    dialog.bind('<Destroy>', on_destroy)
    dialog.bind('<Escape>', lambda _: dialog.destroy())
    reload()
