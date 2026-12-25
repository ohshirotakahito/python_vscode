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
from common.file_review import region_numbers

_SUFFIX = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_\-]*$')
_REVISION = r'_r(?:[0-9]{8}_[0-9]{4}(?:_[0-9]+)?|[0-9]+)'


def group_name(source, suffix):
    """'CLTNA' + 'r1' -> 'CLTNA_r1'; the suffix is free but limited to safe characters."""
    suffix = str(suffix).strip()
    if not _SUFFIX.match(suffix):
        raise ValueError('名前の後半は英数字・_・- で入力してください（先頭は英数字）。')
    return _component(f'{source}_{suffix}')


def group_base(source, version):
    """Strip repeated automatic suffixes only from a known derived sample."""
    if version and version.get('derived_from'):
        if version.get('revision_base') and version.get('sample') == source:
            return version['revision_base']
        return re.sub(f'(?:{_REVISION})+$', '', source) or source
    return source


def next_suffix(feature_set, source, root=None, now=None):
    """Use Japan time and disambiguate multiple saves in the same minute."""
    root = Path(root) if root is not None else paths.feature_dir(feature_set)
    stamp = (now or datetime.now(JST)).astimezone(JST).strftime('r%Y%m%d_%H%M')
    suffix = stamp
    number = 1
    while (root / group_name(source, suffix)).exists():
        number += 1
        suffix = f'{stamp}_{number:02d}'
    return suffix


def _saved_compositions(root, feature_set):
    for path in (root / '_group_history').glob('*.json'):
        try:
            history = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if not isinstance(history, dict) or history.get('feature_set') != feature_set:
            continue
        for v in history.get('versions', []):
            if v.get('status') == 'complete' and isinstance(v.get('derived_from'), dict):
                yield dict(v, archived_at=history['saved_at'])


def composition_templates(feature_set, source, experiment, root=None):
    """Follow pinned parents, including earlier versions of the same group."""
    root = Path(root) if root is not None else paths.DATA_ROOT / feature_set
    records = {}
    latest = {}
    source_inputs = []
    for path in root.glob(f'*/*/{MANIFEST}'):
        try:
            v = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if not isinstance(v, dict) or v.get('status') != 'complete' or v.get('feature_set') != feature_set:
            continue
        name = path.parent.parent.name
        if v.get('sample') != name or v.get('run_id') != path.parent.name:
            continue
        if (v.get('ex') or '') != (experiment or ''):
            continue
        if name == source and v.get('inputs'):
            source_inputs.append(v['inputs'])
        if not isinstance(v.get('derived_from'), dict):
            continue
        records[name, v['run_id']] = v
        if name != source and (name not in latest or v['run_id'] > latest[name]['run_id']):
            latest[name] = v
    candidates = sorted(latest.items())
    for v in _saved_compositions(root, feature_set):
        key = v['sample'], v['run_id']
        if key in records or (v.get('ex') or '') != (experiment or ''):
            continue
        records[key] = v
        if v['sample'] != source:
            candidates.append((v['sample'], v))
    for name, version in candidates:
        current = version
        seen = set()
        files = regions = seconds = None
        while current:
            origin = current['derived_from']
            selected = {tuple(k) for k in origin.get('files', [])}
            files = selected if files is None else files & selected
            width = origin.get('region_seconds')
            if width:
                if seconds and seconds != width:
                    break
                seconds = width
                bins = {tuple(k) for k in origin.get('regions', [])}
                regions = bins if regions is None else regions & bins
            key = origin.get('sample'), origin.get('run_id')
            # A deleted parent revision must never be replaced by its newer selection.
            fallback = (key[0] != source and key not in records and isinstance(key[0], str)
                        and group_base(key[0], current) == source and version.get('inputs') in source_inputs)
            if key[0] == source or fallback:
                combined = dict(sample=source, files=sorted(files))
                if seconds:
                    combined.update(region_seconds=seconds, regions=sorted(k for k in regions if k[:2] in files))
                if combined.get('regions', files):
                    yield dict(version, derived_from=combined, missing_parent=fallback)
                break
            if key in seen:
                break
            seen.add(key)
            current = records.get(key)


def composition_keys(version, source, experiment, frame):
    """Match the complete membership without transferring features or filter rules."""
    origin = version.get('derived_from') or {}
    if origin.get('sample') != source or (version.get('ex') or '') != (experiment or ''):
        raise ValueError('元のサンプルまたは実験フォルダが一致しません。')
    seconds = origin.get('region_seconds')
    columns = ['sample_name', 'ex_id'] + (['region'] if seconds else [])
    wanted = {tuple(key) for key in origin.get('regions' if seconds else 'files', [])}
    if not wanted or frame.empty:
        raise ValueError('取り込めるファイル・区間がありません。')
    available = frame[columns].copy()
    available['sample_name'] = available['sample_name'].astype(str)
    available['ex_id'] = available['ex_id'].astype(str)
    missing = wanted.difference(available.itertuples(index=False, name=None))
    if missing:
        raise ValueError(f'一致しないファイル・区間が {len(missing)} 件あります。選択は変更していません。')
    return wanted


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


def create_group(feature_set, source_version, name, files, *, rules=None, root=None, progress=None,
                 edit_run_id=None, region_seconds=None, regions=None):
    """Copy the rows of ``files`` ([(sample_name, ex_id), ...]) into a new sample ``name``.

    An edit appends a version only for the same source and expected current group.
    """
    progress = progress or (lambda *args: None)
    root = Path(root) if root is not None else paths.feature_dir(feature_set)
    name = _component(name)
    versions = list_versions(feature_set, name, root=root)
    editing_loaded = False
    if edit_run_id is not None:
        _, records = _group_manifests(feature_set, name, root)
        if (not versions or versions[0]['run_id'] != edit_run_id
                or not all(isinstance(r.get('derived_from'), dict) for r in records + versions)):
            raise ValueError(f'{name} を編集できません。グループ一覧を更新してください。')
        origin = versions[0]['derived_from']
        editing_loaded = (name, edit_run_id) == (source_version['sample'], source_version['run_id'])
        if not editing_loaded and (origin.get('sample'), origin.get('run_id')) != (
                source_version['sample'], source_version['run_id']):
            raise ValueError('作成時と同じ版の元のサンプルを読み込んでください。')
        if models_using(feature_set, name):
            raise ValueError(f'{name} は学習に使用済みです。新規作成を選んでください。')
    elif (root / name).exists() or versions:
        raise ValueError(f'{name} は既にあります。別の名前にしてください。')
    wanted = {(str(a), str(b)) for a, b in files}
    if not wanted:
        raise ValueError('ファイルを1つ以上選んでください。')
    selected = set(regions or [])
    if region_seconds is not None:
        if {(a, b) for a, b, _ in selected} != wanted:
            raise ValueError('選択した区間とファイルが一致しません。')
    elif selected:
        raise ValueError('区間幅を指定してください。')

    def selection_mask(names, experiments, starts):
        keys = zip(_text(names), _text(experiments))
        if region_seconds is None:
            return np.fromiter((key in wanted for key in keys), dtype=bool, count=len(names))
        bins = region_numbers(starts, region_seconds)
        return np.fromiter(((a, b, n) in selected for (a, b), n in zip(keys, bins)),
                           dtype=bool, count=len(names))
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
    # Keep the naming family separate from the exact parent revision used for data.
    record.pop('revision_base', None)
    base = group_base(source, source_version)
    if edit_run_id is not None:
        base = group_base(name, versions[0])
    if name != base and re.fullmatch(re.escape(base) + _REVISION, name):
        record['revision_base'] = base
    if editing_loaded and (not origin.get('region_seconds') or region_seconds in (None, origin['region_seconds'])):
        # Preserve the original editable source and never expand selected time bins to whole files.
        record['derived_from'].update({key: origin[key] for key in ('sample', 'run_id', 'directory') if key in origin})
        if origin.get('region_seconds'):
            retained = {tuple(k) for k in origin['regions'] if tuple(k[:2]) in wanted}
            record['derived_from'].update(region_seconds=origin['region_seconds'],
                                          regions=sorted(map(list, retained)))
    if region_seconds is not None:
        record['derived_from'].update(region_seconds=region_seconds, regions=sorted(map(list, selected)))
    if not isinstance(record.get('extracted_at'), str):
        record['extracted_at'] = record['derived_at']
    _write(directory / MANIFEST, record)
    try:
        if feature_set == 'rmb':
            progress(0, 1, f'{name}: 波形特徴量を抽出')
            array = np.load(artifacts[0], allow_pickle=True)
            columns = META_COLUMNS[1:] if array.shape[1] == len(META_COLUMNS) - 1 else META_COLUMNS
            mask = selection_mask(array[:, columns.index('sample_name')], array[:, columns.index('ex_id')],
                                  array[:, columns.index('start')])
            subset = array[mask].copy()
            subset[:, columns.index('sample')] = name
            np.save(target[artifacts[0]], subset, allow_pickle=True)
            count = len(subset)
        else:
            meta_path, *others = artifacts
            progress(0, len(artifacts), f'{name}: meta を抽出')
            meta = _read(meta_path)
            mask = selection_mask(meta['sample_name'], meta['ex_id'], meta.get('start'))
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
        latest = max(records, key=lambda r: (r.get('status') == 'complete', str(r.get('derived_at', ''))))
        groups.append({'name': folder.name, 'source': latest['derived_from'].get('sample', ''),
                       'files': len(latest['derived_from'].get('files', [])),
                       'event_count': latest.get('event_count'), 'derived_at': latest.get('derived_at', ''),
                       'status': latest.get('status', '')})
    return groups


def models_using(feature_set, name):
    """Saved models trained with this sample (they can no longer be re-run once it is deleted)."""
    from common.trained_models import list_models
    return [m for m in list_models(feature_set)
            if name in (m.get('smns') or m.get('class_names') or [])
            or any(v.get('sample') == name for v in (m.get('details') or {}).get('feature_inputs') or [])
            or any(name in members for members in (m.get('sample_groups') or {}).values())]


def deletion_impact(feature_set, name, root=None):
    """Trace references by exact revision, including chains through deleted parents."""
    root = Path(root) if root is not None else paths.feature_dir(feature_set)
    _, records = _group_manifests(feature_set, name, root)
    affected = {(name, v.get('run_id')) for v in records}
    edges = {}
    active = set()
    for v in _saved_compositions(root, feature_set):
        origin = v['derived_from']
        edges[v['sample'], v['run_id']] = (origin.get('sample'), origin.get('run_id'))
    for folder in root.iterdir():
        if not folder.is_dir() or folder.name.startswith('_') or folder.name == name:
            continue
        for v in _group_manifests(feature_set, folder.name, root)[1]:
            origin = v.get('derived_from')
            if v.get('status') == 'complete' and isinstance(origin, dict):
                key = folder.name, v['run_id']
                active.add(key)
                edges[key] = origin.get('sample'), origin.get('run_id')
    while True:
        children = {key for key, parent in edges.items() if parent in affected} - affected
        if not children:
            break
        affected.update(children)
    return dict(groups=sorted({key[0] for key in active & affected}),
                models=[str(m['run_dir']) for m in models_using(feature_set, name)],
                revisions=sorted(v.get('run_id', '') for v in records))


def delete_group(feature_set, name, root=None, *, expected=None):
    """Delete a group made by create_group. Ordinary extracted samples are refused."""
    import shutil
    root = Path(root) if root is not None else paths.feature_dir(feature_set)
    folder, records = _group_manifests(feature_set, name, root)
    if not folder.is_dir():
        raise FileNotFoundError(f'{name} が見つかりません。')
    stray = [p.name for p in folder.iterdir() if not (p.is_dir() and (p / MANIFEST).is_file())]
    if not records or stray or not all(isinstance(r.get('derived_from'), dict)
            and r.get('sample') == name and r.get('feature_set') == feature_set for r in records):
        raise ValueError(f'{name} はこの画面で作ったグループではないため削除できません。')
    impact = deletion_impact(feature_set, name, root)
    if expected is not None and impact != expected:
        raise ValueError('確認中にグループまたは参照先が変わりました。再度確認してください。')
    directory = root / '_group_history'
    directory.mkdir(exist_ok=True)
    now = datetime.now(JST)
    archive = directory / f'{now:%Y%m%d_%H%M%S}_{uuid.uuid4().hex}.json'
    data = dict(feature_set=feature_set, sample=name, saved_at=now.isoformat(),
                impact=impact, versions=records)
    _write(archive, data)
    if json.loads(archive.read_text(encoding='utf-8')) != data:
        raise ValueError('構成の保存を確認できませんでした。')
    if sorted(r['run_id'] for r in records) != impact['revisions'] or set(folder.iterdir()) != {
            folder / _component(r['run_id']) for r in records}:
        raise ValueError('保存中にグループが変更されました。')
    shutil.rmtree(folder)
    return archive
