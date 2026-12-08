"""Create a new sample (group) from chosen measurement files of an extracted sample.

The group is saved as an ordinary completed extraction version under its own name, so it
appears in every sample list (inspection, training, prediction, clustering). Only the rows
of the chosen files are copied; the source extraction is never modified.
"""
from datetime import datetime
import json
from pathlib import Path
import re
import uuid

import numpy as np
import pandas as pd

from common import paths
from common.feature_store import JST, MANIFEST, _artifacts, _component, _write, fingerprint, list_versions
from common.tdms_io import META_COLUMNS

_SUFFIX = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_\-]*$')


def group_name(source, suffix):
    """'CLTNA' + 'r1' -> 'CLTNA_r1'; the suffix is free but limited to safe characters."""
    suffix = str(suffix).strip()
    if not _SUFFIX.match(suffix):
        raise ValueError('名前の後半は英数字・_・- で入力してください（先頭は英数字）。')
    return _component(f'{source}_{suffix}')


def next_suffix(feature_set, source, root=None):
    """First free r1, r2, ... for this source sample."""
    root = Path(root) if root is not None else paths.feature_dir(feature_set)
    number = 1
    while (root / f'{source}_r{number}').exists():
        number += 1
    return f'r{number}'


def _text(values):
    return pd.Series(values).fillna('不明').astype(str).to_numpy()


def _read(path):
    if path.suffix == '.parquet':
        import pyarrow.parquet as pq
        return pq.read_table(path).to_pandas()
    return pd.read_csv(path, dtype={'sample_name': str, 'ex_id': str, 'sample': str})


def _save(frame, path):
    if path.suffix == '.parquet':
        frame.to_parquet(path, index=False)
    else:
        frame.to_csv(path, index=False)


def create_group(feature_set, source_version, name, files, *, rules=None, root=None, progress=None):
    """Copy the rows of ``files`` ([(sample_name, ex_id), ...]) into a new sample ``name``.

    Returns the new version record. Refuses an existing name so groups are never overwritten.
    """
    progress = progress or (lambda *args: None)
    root = Path(root) if root is not None else paths.feature_dir(feature_set)
    name = _component(name)
    if (root / name).exists() or list_versions(feature_set, name, root=root):
        raise ValueError(f'{name} は既にあります。別の名前にしてください。')
    wanted = {(str(a), str(b)) for a, b in files}
    if not wanted:
        raise ValueError('ファイルを1つ以上選んでください。')
    source = source_version['sample']
    source_dir = Path(source_version['directory'])
    artifacts = _artifacts(source_dir, source, feature_set)
    if not artifacts:
        raise FileNotFoundError(f'{source}: 元の特徴量ファイルが見つかりません。')
    if [fingerprint(p) for p in artifacts] != source_version.get('outputs'):
        raise RuntimeError(f'{source}: 元の特徴量ファイルが選択後に変更されています。読み込み直してください。')

    run_id = datetime.now(JST).strftime('%Y%m%d_%H%M%S_%f') + '_' + uuid.uuid4().hex[:8]
    directory = root / name / run_id
    directory.mkdir(parents=True)
    old_stem, new_stem = f'{source}_10k_Sample_ANAL', f'{name}_10k_Sample_ANAL'
    target = {p: directory / p.name.replace(old_stem, new_stem, 1) for p in artifacts}
    record = {key: value for key, value in source_version.items()
              if key not in ('directory', 'outputs', 'warnings', 'error', 'previous_error')}
    record.update(schema_version=1, run_id=run_id, sample=name, feature_set=feature_set,
                  status='running', derived_at=datetime.now(JST).isoformat(),
                  derived_from={'sample': source, 'run_id': source_version['run_id'],
                                'directory': str(source_dir), 'files': sorted(map(list, wanted)),
                                'rules': [list(rule) for rule in (rules or [])]})
    if not isinstance(record.get('extracted_at'), str):
        record['extracted_at'] = record['derived_at']
    _write(directory / MANIFEST, record)
    try:
        if feature_set == 'rmb':
            progress(0, 1, f'{name}: 波形特徴量を抽出')
            array = np.load(artifacts[0], allow_pickle=True)
            columns = META_COLUMNS[1:] if array.shape[1] == len(META_COLUMNS) - 1 else META_COLUMNS
            keys = zip(_text(array[:, columns.index('sample_name')]), _text(array[:, columns.index('ex_id')]))
            mask = np.fromiter((key in wanted for key in keys), dtype=bool, count=len(array))
            subset = array[mask].copy()
            subset[:, columns.index('sample')] = name
            np.save(target[artifacts[0]], subset, allow_pickle=True)
            count = len(subset)
        else:
            meta_path, *others = artifacts
            progress(0, len(artifacts), f'{name}: meta を抽出')
            meta = _read(meta_path)
            mask = [key in wanted for key in zip(_text(meta['sample_name']), _text(meta['ex_id']))]
            meta = meta.loc[mask].copy()
            if 'sample' in meta:
                meta['sample'] = name
            _save(meta, target[meta_path])
            ids = set(pd.to_numeric(meta['event_id'], errors='coerce').dropna().astype('int64'))
            for index, path in enumerate(others, start=1):
                progress(index, len(artifacts), f'{name}: {path.name} を抽出')
                frame = _read(path)
                column = 'id' if 'id' in frame else 'event_id'
                frame = frame.loc[pd.to_numeric(frame[column], errors='coerce').isin(ids)]
                _save(frame, target[path])
            count = len(meta)
        if count <= 0:
            raise ValueError('選んだファイルにイベントがありません。')
        outputs = _artifacts(directory, name, feature_set)
        record.update(status='complete', event_count=int(count), outputs=[fingerprint(p) for p in outputs])
    except BaseException as error:
        record.update(status='failed', error=f'{type(error).__name__}: {error}')
        _write(directory / MANIFEST, record)
        raise
    _write(directory / MANIFEST, record)
    progress(1, 1, f'{name}: 作成完了（{count:,} イベント）')
    return {**record, 'directory': str(directory.resolve())}


def _group_manifests(feature_set, name, root):
    """Manifests under root/name; a folder counts as a group only if every one has derived_from."""
    folder = root / _component(name)
    records = []
    for path in folder.glob(f'*/{MANIFEST}'):
        try:
            records.append(json.loads(path.read_text(encoding='utf-8')))
        except (OSError, ValueError):
            records.append({})
    return folder, records


def list_groups(feature_set, root=None):
    """Groups made by create_group: [{'name', 'source', 'files', 'event_count', 'derived_at'}]."""
    root = Path(root) if root is not None else paths.feature_dir(feature_set)
    groups = []
    for folder in sorted(p for p in root.iterdir() if p.is_dir()) if root.exists() else []:
        try:
            _, records = _group_manifests(feature_set, folder.name, root)
        except ValueError:
            continue
        if not records or not all(isinstance(r.get('derived_from'), dict) for r in records):
            continue
        latest = max(records, key=lambda r: str(r.get('derived_at', '')))
        groups.append({'name': folder.name, 'source': latest['derived_from'].get('sample', ''),
                       'files': len(latest['derived_from'].get('files', [])),
                       'event_count': latest.get('event_count'), 'derived_at': latest.get('derived_at', ''),
                       'status': latest.get('status', '')})
    return groups


def models_using(feature_set, name):
    """Saved models trained with this sample (they can no longer be re-run once it is deleted)."""
    from common.trained_models import list_models
    return [m for m in list_models(feature_set) if name in (m.get('smns') or m.get('class_names') or [])]


def delete_group(feature_set, name, root=None):
    """Delete a group made by create_group. Ordinary extracted samples are refused."""
    import shutil
    root = Path(root) if root is not None else paths.feature_dir(feature_set)
    folder, records = _group_manifests(feature_set, name, root)
    if not folder.is_dir():
        raise FileNotFoundError(f'{name} が見つかりません。')
    stray = [p.name for p in folder.iterdir() if not (p.is_dir() and (p / MANIFEST).is_file())]
    if not records or stray or not all(isinstance(r.get('derived_from'), dict) for r in records):
        raise ValueError(f'{name} はこの画面で作ったグループではないため削除できません。')
    shutil.rmtree(folder)
