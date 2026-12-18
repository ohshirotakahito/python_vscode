import hashlib
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import data_pipeline as dp


def test_legacy_imputed_cache_is_bypassed():
    old = hashlib.md5(b'v2|A|2|input|{}').hexdigest()[:12]
    assert dp._sample_cache_key('A', 2, 'input', {}) != old


def test_short_fft_is_missing_in_cache_and_constant_across_samples(tmp_path, monkeypatch):
    source = tmp_path / 'waves.csv'
    source.write_text('test')
    params = {'fft_coefficient': [{'coeff': 98, 'attr': 'abs'}]}

    def meta(sample, **kwargs):
        return pd.DataFrame({'global_id': [sample + '__0', sample + '__1'],
                             'event_id': [0, 1]}), source

    def waves(sample, *args):
        return pd.DataFrame([(sample + '__' + str(i), t, float(t * scale))
                             for i, length in enumerate([39, 210])
                             for scale in [1 if sample == 'A' else 3]
                             for t in range(length)], columns=['id', 'time', 'value'])

    monkeypatch.setattr(dp, 'load_meta_data', meta)
    monkeypatch.setattr(dp, 'load_long_data', waves)
    for threshold in [1, 10]:
        monkeypatch.setattr(dp, 'BATCH_EVENT_THRESHOLD', threshold)
        monkeypatch.setattr(dp, 'BATCH_SIZE_EVENTS', 1)
        cache = tmp_path / str(threshold)
        options = dict(cache_dir=cache, fc_parameters=params, n_jobs=0)
        frame, [col] = dp.build_combined_dataset(['A', 'B'], **options)
        assert frame[col].iloc[[0, 2]].tolist() == [0, 0]
        assert frame[col].iloc[3] > frame[col].iloc[1] > 0
        raw = pd.read_pickle(next(cache.glob('tsfresh_A_*.pkl')))
        assert pd.isna(raw.loc['A__0', col])
        single, _ = dp.build_combined_dataset(['B'], **options)
        pd.testing.assert_frame_equal(single, frame.loc[single.index])
