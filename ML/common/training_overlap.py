"""Check the resolved training selections before putting a job on the queue."""
from itertools import combinations

import pandas as pd

from common.file_review import file_statistics, filter_files, load_events, selected_events


def _event_index(feature_set, name, version, rules):
    events = load_events(feature_set, [name], lambda *_: None, {name: version})
    if not events.empty and rules:
        events = selected_events(events, filter_files(file_statistics(events), rules))
    if events.empty:
        raise ValueError(f'{name} に学習対象のイベントがありません。')
    keys = ['sample_name', 'ex_id']
    # Derived groups retain event IDs. Older waveform arrays may only have offsets.
    if 'event_id' in events and events['event_id'].notna().all():
        keys.append('event_id')
    elif {'start', 'end'} <= set(events) and events[['start', 'end']].notna().all().all():
        keys.extend(['start', 'end'])
    else:
        raise ValueError(f'{name} のイベントIDと開始・終了位置を確認できません。')
    return pd.MultiIndex.from_frame(events[keys]).unique()


def training_overlaps(feature_set, batches, versions, rules):
    """Return each conflicting pair once, never comparing separate training jobs."""
    pairs = set()
    for batch in batches:
        for a, b in combinations(sorted(batch), 2):
            left, right = versions[a], versions[b]
            if (left.get('ex') or '') != (right.get('ex') or ''):
                continue
            first, second = (v.get('derived_from') or {} for v in (left, right))
            if first.get('files') and second.get('files'):
                if set(map(tuple, first['files'])).isdisjoint(map(tuple, second['files'])):
                    continue
            pairs.add((a, b))
    indexes = {name: _event_index(feature_set, name, versions[name], rules)
               for name in sorted({n for pair in pairs for n in pair})}
    result = []
    for a, b in sorted(pairs):
        left, right = indexes[a], indexes[b]
        if left.names != right.names:
            raise ValueError(f'{a} と {b} でイベントの識別方法が異なります。抽出結果を確認してください。')
        count = len(left.intersection(right, sort=False))
        if count:
            result.append((a, b, count))
    return result
