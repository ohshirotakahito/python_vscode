# -*- coding: utf-8 -*-
"""ML/app_tk/main.py — MLパネル（Tkinter版）。

起動方法:
    ML/app_tk/launch_tk.bat をダブルクリック
    または: python ML/app_tk/main.py

Streamlit版（ML/app/）と同じ処理（各スクリプトの run_*() と ML/app/lib/）を
デスクトップアプリの画面から呼び出す。ブラウザ・サーバーは使わない。
"""

from importlib import import_module
import multiprocessing
import os
import sys
from pathlib import Path

_TK_DIR = Path(__file__).resolve().parent
_ML_DIR = _TK_DIR.parent
# ML/app/lib（Streamlit版と共有する集計・一覧ロジック）を "lib" として import するため ML/app も通す。
# リポジトリ直下は shared/（画面テーマ・サーバー選択）を読むため。
for _p in (_ML_DIR.parent, _TK_DIR, _ML_DIR / "app", _ML_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

# 学習スクリプトは作業スレッド内で matplotlib.pyplot を使って画像を保存する。
# GUI用バックエンドのままだと別スレッドからの描画で落ちることがあるため、
# pyplot 側は画像出力専用の Agg にしておく（画面のグラフは FigureCanvasTkAgg で別に描く）。
import matplotlib  # noqa: E402

matplotlib.use("Agg")

import tkinter as tk  # noqa: E402
from tkinter import messagebox, ttk  # noqa: E402

from widgets import JP_FONT, TaskRunner  # noqa: E402
from theme import ACCENT, MUTED, apply_theme  # noqa: E402


def main():
    root = tk.Tk()
    root.title("ML解析パネル")
    from shared.app_release import configure_tk
    configure_tk(root, 'ml')
    root.geometry("1400x880")
    root.minsize(1000, 640)
    try:
        root.tk.call("tk", "scaling", root.winfo_fpixels("1i") / 72)
    except tk.TclError:
        pass

    # on_close はこの関数の後半で定義する(クリック時に解決される)
    apply_theme(root, JP_FONT, on_close=lambda: on_close())

    runner = TaskRunner(root)
    activity = ttk.LabelFrame(root, text="実行状況", padding=6)
    activity.pack(fill="x", padx=6, pady=(6, 0))
    activity_label = ttk.Label(activity, text="待機中", font=("Meiryo UI", 11, "bold"))
    activity_label.pack(anchor="w")
    activity_bar = ttk.Progressbar(activity, mode="indeterminate")
    activity_bar.pack(fill="x", pady=(4, 0))
    runner.add_busy_listener(lambda busy: activity_bar.start(20) if busy else activity_bar.stop())

    def show_activity(busy, elapsed, stage, fraction):
        duration = f"{elapsed // 3600:02d}:{elapsed // 60 % 60:02d}:{elapsed % 60:02d}"
        activity_label.configure(
            text=(f"● 処理実行中　工程進捗 {fraction:.0%}　{runner.eta + '　' if runner.eta else ''}経過 {duration}\n{stage}" if busy
                  else f"待機中　直前の処理時間 {duration}"),
            foreground=ACCENT if busy else MUTED)
    runner.add_status_listener(show_activity)

    notebook = ttk.Notebook(root)
    notebook.pack(fill="both", expand=True, padx=6, pady=6)
    pages = {}
    tabs = {}

    def open_review_training(feature_set, samples, versions, rules):
        train = load_tab('train')
        if train.apply_review_selection(feature_set, samples, versions, rules):
            notebook.select(pages['train'])

    def features_changed():
        for key in ('stat', 'review', 'cluster', 'train', 'predict'):
            if key in tabs:
                tabs[key].refresh_samples()

    def runs_changed():
        if 'browser' in tabs:
            tabs['browser'].refresh()
        if 'predict' in tabs:
            tabs['predict'].refresh_models()

    definitions = {
        'extract': ('① 特徴量抽出', 'ExtractTab', (runner,), dict(on_features_changed=features_changed)),
        'stat': ('② 統計ヒストグラム', 'StatTab', (runner,), {}),
        'review': ('抽出ファイル精査', 'ReviewTab', (runner,),
                   dict(on_train=open_review_training, on_features_changed=features_changed)),
        'cluster': ('教師なし学習', 'ClusterTab', (runner,), dict(on_features_changed=features_changed)),
        'train': ('③ 学習・評価', 'TrainTab', (runner,), dict(on_runs_changed=runs_changed)),
        'browser': ('④ 結果ブラウザ', 'BrowserTab', (), {}),
        'predict': ('⑤ 混合予測', 'PredictTab', (runner,),
                    dict(on_runs_changed=runs_changed, on_open_train=lambda: notebook.select(pages['train']))),
    }
    loading = {}
    page_keys = {}
    for key, (title, _, _, _) in definitions.items():
        page = pages[key] = ttk.Frame(notebook)
        loading[key] = ttk.Label(page, text='読み込み中…', padding=12)
        loading[key].pack(anchor='w')
        page_keys[str(page)] = key
        notebook.add(page, text=title)

    def load_tab(key):
        if key not in tabs:
            _, class_name, args, kwargs = definitions[key]
            tab_class = getattr(import_module(f'tab_{key}'), class_name)
            tab = tab_class(pages[key], *args, **kwargs)
            loading[key].destroy()
            tab.pack(fill='both', expand=True)
            tabs[key] = tab
        return tabs[key]

    def load_selected():
        key = page_keys[notebook.select()]
        root.update_idletasks()
        try:
            load_tab(key)
        except Exception:
            loading[key].configure(text='読み込みに失敗しました。')
            raise

    notebook.bind('<<NotebookTabChanged>>', lambda _event: load_selected())

    def on_close():
        busy = runner.busy
        if busy and not messagebox.askyesno(
                "終了確認", "処理を実行中です。途中で終了しますか？\n（途中までの結果は保存されない場合があります）"):
            return
        root.destroy()
        if busy:
            # 作業スレッドやtsfreshの子プロセスが残らないよう、プロセスごと終了する
            os._exit(0)

    bottom = ttk.Frame(root, padding=(8, 2, 8, 6))
    bottom.pack(fill="x", side="bottom", before=notebook)
    status = ttk.Label(bottom, text="待機中", anchor="w")
    status.pack(side="left", fill="x", expand=True)
    runner.add_busy_listener(lambda busy: status.configure(
        text="処理を実行中です…（完了まで他の実行ボタンは押せません）" if busy else "待機中"))

    root.protocol("WM_DELETE_WINDOW", on_close)
    root.mainloop()


if __name__ == "__main__":
    # tsfresh は内部で multiprocessing を使うため、Windows では必須
    multiprocessing.freeze_support()
    main()
