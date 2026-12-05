"""Export the displayed BNAL detail rows and optionally count TDMS table rows."""

import os
from queue import Empty, SimpleQueue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

try:
    from .bnal_folder_view import bnal_folder_path, local_path
except ImportError:
    from bnal_folder_view import bnal_folder_path, local_path


TABLES = ('S Table', 'BS Table', 'LSP Table')
FIELDS = ('プロジェクト', 'サンプル', 'target', '共有', '共有のパス', '状態',
          'ANAL TDMS数（進捗の分母）', 'BNAL TDMS数（DB記録）', 'BNAL TDMS数（進捗用）', 'TDMS計数日時',
          'B@@実ファイル数', '行数集計済みB@@数', '読取失敗B@@数',
          '検出シグナル数（S Table）', 'BNALシグナル数（BS Table）',
          'ロングシグナル数（LSP Table）', '行数集計状況')
TITLE = 'BNALシグナル集計CSV'


def table_counts(path, read_metadata):
    tdms = read_metadata(path)
    if tdms.file_status.incomplete_final_segment:
        raise ValueError('Incomplete TDMS segment')
    counts = []
    for name in TABLES:
        lengths = {len(channel) for channel in tdms[name].channels()}
        if len(lengths) > 1:
            raise ValueError(f'Inconsistent column lengths: {name}')
        counts.append(next(iter(lengths), 0))
    return counts


def scan_folder(row, read_metadata, cancelled):
    files = counted = failed = 0
    totals = [0] * len(TABLES)
    try:
        with os.scandir(local_path(bnal_folder_path(row))) as entries:
            for item in entries:
                if cancelled.is_set():
                    return ()
                if not item.name.startswith('B@@') or not item.name.lower().endswith('.tdms'):
                    continue
                if not item.is_file(follow_symlinks=False):
                    continue
                files += 1
                try:
                    counts = table_counts(item.path, read_metadata)
                except Exception:  # A corrupt or inaccessible TDMS must not stop the export.
                    failed += 1
                else:
                    counted += 1
                    totals = [total + count for total, count in zip(totals, counts)]
    except (OSError, ValueError):
        return (None, None, None, None, None, None, 'フォルダ読取不可')
    if failed:
        return (files, counted, failed, None, None, None, '読取失敗あり')
    return (files, counted, failed, *totals, '集計済み')


def export_row(row, read_metadata, cancelled):
    values = [row.get(key) for key in
              ('experiment', 'sample', 'target', 'group', 'root', 'state', 'anal_tdms',
               'bnal_tdms', 'bnal_count', 'tdms_checked')]
    if not row.get('root'):
        return (*values, None, None, None, None, None, None, 'フォルダ記録なし')
    if read_metadata is None:
        return (*values, None, None, None, None, None, None, '未集計')
    return (*values, *scan_folder(row, read_metadata, cancelled))


def show_export(window, rows):
    if not rows:
        messagebox.showinfo(TITLE, 'サンプルを選択し、「進捗を表示」を押してください。', parent=window)
        return

    dialog = tk.Toplevel(window)
    dialog.title(TITLE)
    dialog.transient(window)
    dialog.grab_set()
    frame = ttk.Frame(dialog, padding=12)
    frame.pack(fill='both', expand=True)
    scan = tk.BooleanVar(dialog, value=True)
    status = tk.StringVar(dialog, value=f'表示中の明細 {len(rows):,} 行を出力します。')
    ttk.Label(frame, textvariable=status).pack(anchor='w')
    option = ttk.Checkbutton(frame, variable=scan, text='B@@のシグナル表の行数も集計する（共有を読み取ります）')
    option.pack(anchor='w', pady=6)
    ttk.Label(frame, text='共有ごとに集計します。同じ測定の再解析や別の共有にあるコピーも含まれます。').pack(anchor='w')
    buttons = ttk.Frame(frame)
    buttons.pack(anchor='e', pady=(12, 0))
    cancelled = threading.Event()
    timer = None

    def close():
        dialog.destroy()

    def stop(event):
        if event.widget is dialog:
            cancelled.set()
            if timer is not None:
                dialog.after_cancel(timer)

    def start():
        nonlocal timer
        try:
            from .publish import write_csv
        except ImportError:
            from publish import write_csv
        read_metadata = None
        if scan.get():
            try:
                from nptdms import TdmsFile
            except ImportError:
                messagebox.showerror(TITLE, '行数の集計にはnpTDMSが必要です。ファイル数のみ出力できます。', parent=dialog)
                return
            read_metadata = TdmsFile.read_metadata
        path = filedialog.asksaveasfilename(parent=dialog, title=TITLE, defaultextension='.csv',
                                            initialfile='bnal_signals.csv', filetypes=[('CSV', '*.csv')])
        if not path:
            return

        save.state(['disabled'])
        option.state(['disabled'])
        results = SimpleQueue()
        status.set('集計を開始しています…')

        def worker():
            output = []
            for index, row in enumerate(rows, 1):
                if cancelled.is_set():
                    return
                output.append(export_row(row, read_metadata, cancelled))
                if index % 50 == 0:
                    results.put(index)
            results.put(output)

        def poll():
            nonlocal timer
            timer = None
            try:
                while isinstance(result := results.get_nowait(), int):
                    status.set(f'集計中 {result:,} / {len(rows):,} 行')
            except Empty:
                timer = dialog.after(100, poll)
                return
            try:
                write_csv(path, FIELDS, result)
            except OSError as exc:
                status.set('CSVの保存に失敗しました。')
                messagebox.showerror(TITLE, str(exc), parent=dialog)
                save.state(['!disabled'])
                option.state(['!disabled'])
                return
            close()
            messagebox.showinfo(TITLE, f'{len(result):,} 行を保存しました。\n{path}', parent=window)

        threading.Thread(target=worker, daemon=True).start()
        timer = dialog.after(100, poll)

    save = ttk.Button(buttons, text='CSVに保存…', command=start)
    save.pack(side='left', padx=6)
    ttk.Button(buttons, text='キャンセル', command=close).pack(side='left')
    dialog.bind('<Destroy>', stop)
