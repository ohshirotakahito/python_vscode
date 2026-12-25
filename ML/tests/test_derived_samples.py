import json
from datetime import datetime, timezone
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
    assert next_suffix(feature_set, 'CLTNA', root=tmp_path).startswith('r')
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


def test_nested_templates_follow_original_revision(tmp_path):
    from common.derived_samples import composition_templates
    def save(name, run, origin, inputs=('x',)):
        path = tmp_path / name / run / MANIFEST
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(dict(sample=name, run_id=run, feature_set='rmc', status='complete',
                                        inputs=inputs, derived_from=origin)), encoding='utf-8')
    save('A', '0', None)
    files = [['f', 'e']]
    save('A_r1', '1', dict(sample='A', files=files, region_seconds=10, regions=[['f', 'e', 2]]))
    save('A_r2', '2', dict(sample='A_r1', run_id='1', files=files))
    save('A_r3', '3', dict(sample='A_r1', run_id='missing', files=files))
    save('A_r4', '4', dict(sample='A_r1', run_id='missing', files=files), ('other',))
    options = {v['sample']: v for v in composition_templates('rmc', 'A', None, tmp_path)}
    assert set(options) == {'A_r1', 'A_r2', 'A_r3'}
    assert options['A_r2']['derived_from']['regions'] == [('f', 'e', 2)]
    assert options['A_r3']['missing_parent']


def test_numbering_uses_short_base(tmp_path):
    for name in ('GLTNA_r1', 'GLTNA_r3', 'GLTNA_r1_r9'):
        (tmp_path / name).mkdir()
    base = group_base('GLTNA_r1_r9', {'derived_from': {'sample': 'GLTNA_r1'}})
    assert base == 'GLTNA'
    assert group_base('GLTNA_r1', {}) == 'GLTNA_r1'
    now = datetime(2026, 12, 18, 9, 40, tzinfo=timezone.utc)
    assert next_suffix('rmc', base, tmp_path, now) == 'r20261218_1840'
    (tmp_path / 'GLTNA_r20261218_1840').mkdir()
    assert next_suffix('rmc', base, tmp_path, now) == 'r20261218_1840_02'
    assert group_base('GLTNA_r20261218_1840_02', {'derived_from': {'sample': base}}) == base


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


def test_revision_preserves_real_sample_suffix_and_bins(tmp_path, monkeypatch):
    monkeypatch.setattr('common.derived_samples.models_using', lambda *_: [])
    source = _source(tmp_path, 'rmc', sample='A_r1', starts=[0, 100000, 0, 0])
    name = 'A_r1_r20261218_1840'
    files = [('f#1', 'e')]
    old = create_group('rmc', source, name, files, root=tmp_path,
                       region_seconds=10, regions=[('f#1', 'e', 2)])
    edited = create_group('rmc', old, name, files, root=tmp_path, edit_run_id=old['run_id'])
    assert group_base(name, edited) == 'A_r1'
    assert edited['event_count'] == 1
    assert edited['derived_from']['sample'] == 'A_r1'
    assert edited['derived_from']['run_id'] == source['run_id']
    assert edited['derived_from']['regions'] == [['f#1', 'e', 2]]
    assert edited['derived_from']['region_seconds'] == 10


def test_group_name_rules():
    assert group_name('CLTNA', 'r1') == 'CLTNA_r1'
    for bad in ['', ' ', 'r 1', 'r/1', '_r1', 'あ']:
        with pytest.raises(ValueError):
            group_name('CLTNA', bad)


def test_archive_preserves_pinned_parent_and_all_versions(tmp_path, monkeypatch):
    from common import derived_samples as ds
    source = _source(tmp_path, 'rmc', starts=[0, 100000, 0, 0])
    files = [('f#1', 'e')]
    args = 'rmc', source, 'parent', files
    old = create_group(*args, region_seconds=10, regions=[('f#1', 'e', 2)], root=tmp_path)
    create_group('rmc', old, 'child', files, root=tmp_path)
    create_group(*args, edit_run_id=old['run_id'], root=tmp_path)
    monkeypatch.setattr(ds, 'models_using', lambda *_: [{'run_dir': 'model1'}])
    impact = ds.deletion_impact('rmc', 'parent', tmp_path)
    assert impact['groups'] == ['child']
    assert impact['models'] == ['model1']
    archive = ds.delete_group('rmc', 'parent', tmp_path, expected=impact)
    saved = json.loads(archive.read_text(encoding='utf-8'))
    assert saved['impact'] == impact and len(saved['versions']) == 2
    templates = list(ds.composition_templates('rmc', 'CLTNA', 'Takahagi', tmp_path))
    assert len([v for v in templates if v.get('archived_at')]) == 2
    child = next(v for v in templates if v['sample'] == 'child')
    assert child['derived_from']['regions'] == [('f#1', 'e', 2)]
    assert not child['missing_parent']


def test_failed_archive_preserves_group(tmp_path, monkeypatch):
    from common import derived_samples as ds
    source = _source(tmp_path, 'rmc')
    create_group('rmc', source, 'parent', [('f#1', 'e')], root=tmp_path)
    def fail(*args):
        raise OSError('disk full')
    monkeypatch.setattr(ds, '_write', fail)
    with pytest.raises(OSError, match='disk full'):
        ds.delete_group('rmc', 'parent', tmp_path)
    assert list_versions('rmc', 'parent', root=tmp_path)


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


def test_group_tree_keeps_exact_model_and_archived_parent(tmp_path, monkeypatch):
    from common.group_catalog import group_catalog, parent_key
    from common.derived_samples import delete_group
    source = _source(tmp_path, 'rmc')
    files = [('f#1', 'e')]
    args = 'rmc', source, 'parent', files
    monkeypatch.setattr('common.derived_samples.models_using', lambda *_: [])
    old = create_group(*args, root=tmp_path)
    new = create_group(*args, edit_run_id=old['run_id'], root=tmp_path)
    child = create_group('rmc', old, 'child', files, root=tmp_path)
    key = 'parent', old['run_id']
    model = dict(smns=['parent'], details=dict(feature_inputs=[dict(sample='parent', run_id=key[1])]))
    records, latest, refs = group_catalog('rmc', tmp_path, [model])
    assert parent_key(records['child', child['run_id']]) == key
    assert latest['parent'] == ('parent', new['run_id'])
    assert refs[key] == [model] and not refs[latest['parent']]
    delete_group('rmc', 'parent', tmp_path)
    records, latest, refs = group_catalog('rmc', tmp_path, [model])
    assert records[key]['archived_at'] and 'parent' not in latest
    assert refs[key] == [model]


@pytest.mark.parametrize('feature_set', ['rmc', 'rmb'])
def test_overlap_checks_each_batch_after_filtering(tmp_path, feature_set):
    from common.training_overlap import training_overlaps
    source = _source(tmp_path, feature_set, starts=[0, 100000, 0, 0])
    versions = {'CLTNA': source}
    for name, region in [('early', 1), ('late', 2)]:
        versions[name] = create_group(feature_set, source, name, [('f#1', 'e')], root=tmp_path,
                                      region_seconds=10, regions=[('f#1', 'e', region)])
    assert training_overlaps(feature_set, [['early', 'late']], versions, []) == []
    batches = [['CLTNA', 'early'], ['CLTNA', 'early']]
    assert training_overlaps(feature_set, batches, versions, []) == [('CLTNA', 'early', 1)]
    versions['mixed'] = create_group(feature_set, source, 'mixed', [('f#1', 'e'), ('f#2', 'e')],
                                     root=tmp_path, region_seconds=10, regions=[('f#1', 'e', 1), ('f#2', 'e', 1)])
    assert training_overlaps(feature_set, [['early', 'late'], ['mixed', 'late']], versions, []) == []
    assert training_overlaps(feature_set, [['CLTNA', 'mixed']], versions, [('events', '=', 1)]) == [
        ('CLTNA', 'mixed', 1)]
