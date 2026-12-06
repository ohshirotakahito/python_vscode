"""Export the displayed BNAL detail rows and optionally count TDMS table rows."""

import os
from queue import Empty, SimpleQueue
import threading
import time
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
    elapsed = tk.StringVar(dialog)
    activity = ttk.Progressbar(frame, mode='indeterminate')
    option = ttk.Checkbutton(frame, variable=scan, text='B@@のシグナル表の行数も集計する（共有を読み取ります）')
    option.pack(anchor='w', pady=6)
    ttk.Label(frame, text='共有ごとに集計します。同じ測定の再解析や別の共有にあるコピーも含まれます。').pack(anchor='w')
    elapsed_label = ttk.Label(frame, textvariable=elapsed)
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
        path = filedialog.asksaveasfilename(parent=dialog, title=TITLE, defaultextension='.csv',
                                            initialfile='bnal_signals.csv', filetypes=[('CSV', '*.csv')])
        if not path:
            return

        save.state(['disabled'])
        option.state(['disabled'])
        count_signals = scan.get()
        results = SimpleQueue()
        started = time.monotonic()
        elapsed.set('経過時間 00:00')
        activity.pack(fill='x', pady=(8, 0), before=buttons)
        elapsed_label.pack(anchor='w', before=buttons)
        activity.start()
        status.set(f'出力準備中… 0 / {len(rows):,} 行')

        def worker():
            try:
                read_metadata = None
                if count_signals:
                    try:
                        from nptdms import TdmsFile
                    except ImportError as exc:
                        raise RuntimeError('行数の集計にはnpTDMSが必要です。ファイル数のみ出力できます。') from exc
                    read_metadata = TdmsFile.read_metadata
                results.put(('progress', 0))
                output = []
                for index, row in enumerate(rows, 1):
                    if cancelled.is_set():
                        return
                    output.append(export_row(row, read_metadata, cancelled))
                    results.put(('progress', index))
                results.put(('ready', output))
            except Exception as exc:
                results.put(('error', exc))

        def save_csv(output):
            try:
                try:
                    from .publish import write_csv
                except ImportError:
                    from publish import write_csv
                write_csv(path, FIELDS, output)
            except Exception as exc:
                results.put(('error', exc))
            else:
                results.put(('saved', len(output)))

        def poll():
            nonlocal timer
            timer = None
            minutes, seconds = divmod(int(time.monotonic() - started), 60)
            elapsed.set(f'経過時間 {minutes:02d}:{seconds:02d}')
            completed = None
            try:
                while (event := results.get_nowait())[0] == 'progress':
                    completed = event[1]
            except Empty:
                if completed is not None:
                    stage = '共有から集計中' if count_signals else '明細を準備中'
                    status.set(f'{stage}… {completed:,} / {len(rows):,} 行')
                timer = dialog.after(100, poll)
                return
            stage, result = event
            if stage == 'ready':
                status.set(f'CSVを保存中… {len(result):,} 行')
                cancel.state(['disabled'])
                dialog.protocol('WM_DELETE_WINDOW', lambda: None)
                threading.Thread(target=save_csv, args=(result,), daemon=True).start()
                timer = dialog.after(100, poll)
                return
            activity.stop()
            if stage == 'error':
                status.set('CSVの出力に失敗しました。')
                messagebox.showerror(TITLE, str(result), parent=dialog)
                save.state(['!disabled'])
                option.state(['!disabled'])
                cancel.state(['!disabled'])
                dialog.protocol('WM_DELETE_WINDOW', close)
                return
            close()
            messagebox.showinfo(TITLE, f'{result:,} 行を保存しました。\n{path}', parent=window)

        threading.Thread(target=worker, daemon=True).start()
        timer = dialog.after(100, poll)

    save = ttk.Button(buttons, text='CSVに保存…', command=start)
    save.pack(side='left', padx=6)
    cancel = ttk.Button(buttons, text='キャンセル', command=close)
    cancel.pack(side='left')
    dialog.protocol('WM_DELETE_WINDOW', close)
    dialog.bind('<Destroy>', stop)
    dialog.lift()
    save.focus_set()
