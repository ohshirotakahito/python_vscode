"""Read-only view of group revisions and their training references."""
from collections import defaultdict
from pathlib import Path

from common import paths
from common.derived_samples import _group_manifests, _saved_compositions


def group_catalog(feature_set, root=None, models=None):
    root = Path(root) if root is not None else paths.DATA_ROOT / feature_set
    records = {(v['sample'], v['run_id']): v for v in _saved_compositions(root, feature_set)}
    latest = {}
    for folder in root.iterdir() if root.exists() else ():
        if not folder.is_dir() or folder.name.startswith('_'):
            continue
        for v in _group_manifests(feature_set, folder.name, root)[1]:
            if (not isinstance(v, dict) or v.get('sample') != folder.name
                    or v.get('feature_set') != feature_set or not v.get('run_id')
                    or not isinstance(v.get('derived_from'), dict)):
                continue
            name = folder.name
            key = name, v['run_id']
            records[key] = v
            if v.get('status') == 'complete' and key > latest.get(name, ('', '')):
                latest[name] = key

    if models is None:
        from common.trained_models import list_models
        models = list_models(feature_set)
    references = defaultdict(list)
    for model in models:
        inputs = (model.get('details') or {}).get('feature_inputs') or []
        pinned = {v['sample']: v.get('run_id') for v in inputs if v.get('sample')}
        names = set(model.get('smns') or model.get('class_names') or []) | set(pinned)
        for members in (model.get('sample_groups') or {}).values():
            names.update(members)
        for name in names:
            references[name, pinned.get(name)].append(model)
    return records, latest, references


def parent_key(record):
    origin = record['derived_from']
    return origin.get('sample', '不明'), origin.get('run_id', '')
