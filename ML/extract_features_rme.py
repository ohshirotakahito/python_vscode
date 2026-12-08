# -*- coding: utf-8 -*-
"""
extract_features_rme.py

【このファイルについて】
rme 抽出: イベント本体（開始点〜終了点）の前後に固定の時間（既定 0.5 ms）を足して
波形を切り出し、イベント前後のベースラインの変化を表す特徴量を加える。
切り出し方・足りない点の埋め方は common/baseline_window.py を参照。

【出力】（rmc と同じ形式。列が増えるだけなので、学習・予測は rmc と同じ処理を使う）
  data/features/rme/<サンプル>/<版>/
    <サンプル>_10k_Sample_ANAL_rme.npy           … メタ情報 + 12点波形 + ベースライン特徴量
    <サンプル>_10k_Sample_ANAL_meta.csv          … 上と同じ内容の CSV（列名付き）
    <サンプル>_10k_Sample_ANAL_tsfresh_input.csv … 前 + 本体 + 後 の波形（id, time, value）

rmc の版と混ざらないよう、特徴量セット名を rme として別のフォルダに保存する
（rmd は Chronos 抽出が使用中）。前後の幅は抽出条件（condition_id）にも記録される。
"""

import pandas as pd
import numpy as np

import common.paths as paths
from common.baseline_window import BASELINE_COLUMNS, DEFAULT_WINDOW_MS, window_points
from common.tdms_io import collect_events_for_sample, META_COLUMNS, SAMPLE_RATE_HZ, WAVE_SEGMENTS
from common.incremental_save import load_existing_npy, merge_new_events
from common.extract_catalog import record_extraction
from common.feature_store import versioned_extraction

# この抽出手法の系統名（common/paths.py 側のフォルダ名と揃える）
FEATURE_SET = 'rme'
WAVE_COLUMNS = [f'wave_{i}' for i in range(WAVE_SEGMENTS - 1)]


@versioned_extraction('rme')
def run_extraction(samples, server='Rackstation', keyfolder='analysis', ex='Suzuki_Lys',
                   output_dir=None, progress_callback=None, files_by_sample=None,
                   window_ms=DEFAULT_WINDOW_MS):
    """指定サンプルの tdms ファイルから rme 特徴量を抽出し、data/features/rme/ 以下に保存する。

    window_ms: イベントの前後それぞれに足す時間（ms）。10 kHz では 0.5 ms = 5 点。
    その他の引数は extract_features_tsfresh.run_extraction と同じ。
    """
    points = window_points(window_ms, SAMPLE_RATE_HZ)
    if output_dir is None:
        output_dir = paths.feature_dir(FEATURE_SET)
    OUTPUT_DIR = output_dir

    total_samples = len(samples)
    for sample_index, sample in enumerate(samples, start=1):
        if progress_callback is not None:
            progress_callback(int((sample_index - 1) / total_samples * 1000), 1000,
                              f"[{sample}] ファイル一覧を取得中...")

        def file_progress(done, total, name, sample_index=sample_index, sample=sample):
            if progress_callback is not None:
                frac = (sample_index - 1 + done / max(total, 1)) / total_samples
                progress_callback(int(frac * 1000), 1000, f"[{sample}] {done + 1}/{total} {name}")

        tdms_paths = None if files_by_sample is None else files_by_sample.get(sample, [])
        file_log = []
        CX, ALL_LONG_ROWS = collect_events_for_sample(
            server, keyfolder, ex, sample, tdms_paths=tdms_paths,
            progress_callback=file_progress, file_log=file_log, window_points=points)

        stem = sample + '_10k_Sample_ANAL'
        npy_path = OUTPUT_DIR / f'{stem}_rme.npy'
        tsfresh_path = OUTPUT_DIR / f'{stem}_tsfresh_input.csv'
        meta_path = OUTPUT_DIR / f'{stem}_meta.csv'

        existing_array = load_existing_npy(npy_path)
        merged_array, merged_long_rows, n_added, n_skipped = merge_new_events(
            existing_array, CX, new_long_rows=ALL_LONG_ROWS)

        np.save(npy_path, merged_array)
        print(f"[{sample}] 新規追加: {n_added}件 / 重複スキップ: {n_skipped}件 "
              f"/ 合計: {len(merged_array)}件 -> {npy_path}（前後 {window_ms} ms = {points} 点）")

        if merged_long_rows:
            new_long_df = pd.DataFrame(merged_long_rows)
            if tsfresh_path.exists():
                existing_long_df = pd.read_csv(tsfresh_path)
                new_long_df = new_long_df[~new_long_df['id'].isin(existing_long_df['id'])]
                new_long_df = pd.concat([existing_long_df, new_long_df], axis=0, ignore_index=True)
            new_long_df.to_csv(tsfresh_path, index=False)
            print(f"波形（前 + 本体 + 後）を保存: {tsfresh_path} "
                  f"(events={new_long_df['id'].nunique()}, rows={len(new_long_df)})")

        if len(merged_array) > 0:
            columns = META_COLUMNS + WAVE_COLUMNS + BASELINE_COLUMNS
            if len(merged_array[0]) != len(columns):
                raise ValueError(f'{sample}: 特徴量の列数が想定と違います（{len(merged_array[0])} 列、'
                                 f'想定 {len(columns)} 列）')
            pd.DataFrame(merged_array, columns=columns).to_csv(meta_path, index=False)
            print(f"メタ情報 + 波形 + ベースライン特徴量を保存: {meta_path}")

        record_extraction(FEATURE_SET, server, keyfolder, ex, sample, file_log,
                          n_added=n_added, n_skipped=n_skipped, n_total=len(merged_array),
                          output_path=npy_path)

        if progress_callback is not None:
            progress_callback(int(sample_index / total_samples * 1000), 1000, f"[{sample}] 完了")

    print('end')
    return OUTPUT_DIR


if __name__ == '__main__':
    run_extraction(['AspPhe'], server='Rackstation', keyfolder='analysis', ex='Sato_pep',
                   window_ms=DEFAULT_WINDOW_MS)
