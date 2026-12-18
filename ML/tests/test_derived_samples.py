import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.derived_samples import composition_keys, create_group, group_base, group_name, next_suffix
from common.feature_store import MANIFEST, fingerprint, list_versions, _artifacts
from common.tdms_io import META_COLUMNS


def _source(root, feature_set, sample='CLTNA', starts=None):
    directory = root / sample / 'run1'
    directory.mkdir(parents=True)
    stem = f'{sample}_10k_Sample_ANAL'
    names = ['f#1', 'f#1', 'f#2', 'f#3']
    starts = starts or [0] * 4
    if feature_set == 'rmb':
        rows = [[i, n, 'e', 0., sample, 0, 10. + i, 5, 0, 5, 1.] + [0.] * 12 for i, n in enumerate(names)]
        for row, start in zip(rows, starts):
            row[META_COLUMNS.index('start')] = start
        np.save(directory / f'{stem}_rmb.npy', np.array(rows, dtype=object), allow_pickle=True)
    else:
        pd.DataFrame({'event_id': range(4), 'sample_name': names, 'ex_id': 'e', 'sample': sample,
                      'signal': [10., 11., 12., 13.], 'start': starts}).to_parquet(directory / f'{stem}_meta.parquet', index=False)
        pd.DataFrame({'id': [0, 0, 1, 2, 3], 'time': [0, 1, 0, 0, 0], 'value': 1.}).to_csv(
            directory / f'{stem}_tsfresh_input.csv', index=False)
    record = {'schema_version': 1, 'run_id': 'run1', 'sample': sample, 'feature_set': feature_set,
              'extracted_at': '2026-12-01T00:00:00+09:00', 'ex': 'Takahagi', 'condition_id': 'c1',
              'status': 'complete',
              'outputs': [fingerprint(p) for p in _artifacts(directory, sample, feature_set)]}
    (directory / MANIFEST).write_text(json.dumps(record), encoding='utf-8')
    return list_versions(feature_set, sample, root=root)[0]


@pytest.mark.parametrize('feature_set', ['rmc', 'rmb'])
def test_time_groups(tmp_path, feature_set):
    from common.file_review import file_statistics, load_events, region_numbers
    assert region_numbers(np.arange(0, 6000000, 100000), 10).tolist() == list(range(1, 61))
    source = _source(tmp_path, feature_set, starts=[99999, 100000, 100000, 5999999])

    def read(version):
        sample = version['sample']
        return load_events(feature_set, [sample], lambda *_: None, {sample: version})

    stats = file_statistics(read(source), 10)
    assert stats.region.tolist() == [1, 2, 2, 60]
    assert stats['signal.mean'].tolist() == [10, 11, 12, 13]
    args = feature_set, source, 'CLTNA_r1', [('f#1', 'e')]
    record = create_group(*args, root=tmp_path, region_seconds=10, regions=[('f#1', 'e', 2)])
    assert read(record).event_id.tolist() == [1]
    assert record['derived_from']['regions'] == [['f#1', 'e', 2]]
    if feature_set == 'rmc':
        assert pd.read_csv(_artifacts(Path(record['directory']), 'CLTNA_r1', feature_set)[1]).id.tolist() == [1]
    edited = create_group(*args, root=tmp_path, region_seconds=10, regions=[('f#1', 'e', 1)],
                          edit_run_id=record['run_id'])
    assert read(edited).event_id.tolist() == [0]


@pytest.mark.parametrize('feature_set', ['rmc', 'rmb'])
def test_edit_group_preserves_previous_version(tmp_path, feature_set):
    source = _source(tmp_path, feature_set)
    args = feature_set, source, 'CLTNA_r1'
    old = create_group(*args, [('f#2', 'e')], root=tmp_path)
    new = create_group(*args, [('f#1', 'e'), ('f#3', 'e')], root=tmp_path, edit_run_id=old['run_id'])
    versions = list_versions(feature_set, 'CLTNA_r1', root=tmp_path)
    assert [v['run_id'] for v in versions] == [new['run_id'], old['run_id']]
    assert [v['event_count'] for v in versions] == [3, 1]
    assert versions[0]['derived_from']['files'] == [['f#1', 'e'], ['f#3', 'e']]
    with pytest.raises(ValueError):
        create_group(*args, [('f#3', 'e')], root=tmp_path, edit_run_id=old['run_id'])
    with pytest.raises(ValueError):
        create_group(feature_set, source, 'CLTNA', [('f#3', 'e')], root=tmp_path, edit_run_id='run1')


@pytest.mark.parametrize('feature_set', ['rmc', 'rmb'])
def test_group_keeps_only_chosen_files_and_is_listed(tmp_path, feature_set):
    source = _source(tmp_path, feature_set)
    record = create_group(feature_set, source, 'CLTNA_r1', [('f#1', 'e'), ('f#3', 'e')],
                          rules=[('events', '>=', '2')], root=tmp_path)
    assert record['event_count'] == 3
    listed = list_versions(feature_set, 'CLTNA_r1', root=tmp_path, experiment='Takahagi')
    assert [v['run_id'] for v in listed] == [record['run_id']]
    assert listed[0]['derived_from']['files'] == [['f#1', 'e'], ['f#3', 'e']]
    directory = Path(record['directory'])
    if feature_set == 'rmc':
        meta = pd.read_parquet(directory / 'CLTNA_r1_10k_Sample_ANAL_meta.parquet')
        assert meta['event_id'].tolist() == [0, 1, 3]
        assert set(meta['sample']) == {'CLTNA_r1'}
        long = pd.read_csv(directory / 'CLTNA_r1_10k_Sample_ANAL_tsfresh_input.csv')
        assert long['id'].tolist() == [0, 0, 1, 3]
    else:
        array = np.load(directory / 'CLTNA_r1_10k_Sample_ANAL_rmb.npy', allow_pickle=True)
        assert array[:, META_COLUMNS.index('event_id')].tolist() == [0, 1, 3]
    assert next_suffix(feature_set, 'CLTNA', root=tmp_path) == 'r2'
    with pytest.raises(ValueError):
        create_group(feature_set, source, 'CLTNA_r1', [('f#2', 'e')], root=tmp_path)


@pytest.mark.parametrize('seconds', [None, 10])
def test_transfer_composition(seconds):
    origin = dict(sample='A', files=[['f#1', 'e']], region_seconds=seconds, regions=[['f#1', 'e', 2]])
    version = dict(ex='folder', derived_from=origin)
    frame = pd.DataFrame(dict(sample_name=['f#1', 'f#2'], ex_id=['e', 'e'], region=[2, 2]))
    expected = ('f#1', 'e', 2) if seconds else ('f#1', 'e')
    assert composition_keys(version, 'A', 'folder', frame) == {expected}
    with pytest.raises(ValueError):
        composition_keys(version, 'A', 'other', frame)
    with pytest.raises(ValueError):
        composition_keys(version, 'A', 'folder', frame.iloc[1:])


def test_numbering_uses_short_base(tmp_path):
    for name in ('GLTNA_r1', 'GLTNA_r3', 'GLTNA_r1_r9'):
        (tmp_path / name).mkdir()
    base = group_base('GLTNA_r1_r9', {'derived_from': {'sample': 'GLTNA_r1'}})
    assert base == 'GLTNA'
    assert group_base('GLTNA_r1', {}) == 'GLTNA_r1'
    assert next_suffix('rmc', base, tmp_path) == 'r4'


@pytest.mark.parametrize('feature_set', ['rmc', 'rmb'])
def test_overwrite_loaded_group(tmp_path, feature_set, monkeypatch):
    models = []
    monkeypatch.setattr('common.trained_models.list_models', lambda _: models)
    source = _source(tmp_path, feature_set)
    name = 'CLTNA_r1'
    old = create_group(feature_set, source, name, [('f#1', 'e'), ('f#2', 'e')], root=tmp_path)
    new = create_group(feature_set, old, name, [('f#2', 'e')], root=tmp_path, edit_run_id=old['run_id'])
    assert new['derived_from']['sample'] == 'CLTNA'
    models.append({'sample_groups': {'A': [name]}})
    with pytest.raises(ValueError, match='学習に使用済み'):
        create_group(feature_set, new, name, [('f#2', 'e')], root=tmp_path, edit_run_id=new['run_id'])
    assert [v['event_count'] for v in list_versions(feature_set, name, root=tmp_path)] == [1, 3]


def test_group_name_rules():
    assert group_name('CLTNA', 'r1') == 'CLTNA_r1'
    for bad in ['', ' ', 'r 1', 'r/1', '_r1', 'あ']:
        with pytest.raises(ValueError):
            group_name('CLTNA', bad)


def test_delete_only_groups(tmp_path):
    from common.derived_samples import delete_group, list_groups
    source = _source(tmp_path, 'rmc')
    create_group('rmc', source, 'CLTNA_r1', [('f#2', 'e')], root=tmp_path)
    assert [g['name'] for g in list_groups('rmc', root=tmp_path)] == ['CLTNA_r1']
    with pytest.raises(ValueError):
        delete_group('rmc', 'CLTNA', root=tmp_path)
    delete_group('rmc', 'CLTNA_r1', root=tmp_path)
    assert not (tmp_path / 'CLTNA_r1').exists()
    assert (tmp_path / 'CLTNA').exists()
    assert list_groups('rmc', root=tmp_path) == []
