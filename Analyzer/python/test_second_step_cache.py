"""The target independent 2nd step part reused between targets (burst_cache) gives the same tables."""
import unittest

import numpy as np
import pandas as pd

from second_step import second_step


def synthetic():
    """Bursts of base steps (G A C U levels) on a 0 pA baseline, raw in nA as in A@@ files."""
    rng = np.random.default_rng(0)
    levels = {"G": 100.0, "A": 70.0, "C": 60.0, "U": 38.0}
    raw, starts, ends = [], [], []
    for k in range(6):
        start = len(raw)
        raw += list(rng.normal(0, 2, 300))
        for _ in range(4):  # signals of a few bases each
            for b in rng.choice(list(levels), rng.integers(3, 8)):
                raw += list(rng.normal(levels[b], 2, rng.integers(20, 60)))
            raw += list(rng.normal(0, 2, 80))
        raw += list(rng.normal(0, 2, 300))
        starts.append(start / 10000)
        ends.append((len(raw) - 1) / 10000)
    n = len(starts)
    b_table = pd.DataFrame({"B Start [s]": [f"{v:.4f}" for v in starts], "B End [s]": [f"{v:.4f}" for v in ends],
                            "B BL [pA]": ["0.5"] * n, "Region BL [pA]": ["0.3"] * n,
                            "B STD [pA]": ["8"] * n, "Region STD [pA]": ["6"] * n})
    return np.array(raw) / 1000, {"B Table": b_table}


class BurstCacheTest(unittest.TestCase):
    def test_same_tables_with_and_without_cache(self):
        raw, tables = synthetic()
        cache, levels_plain, levels_cached = {}, {}, {}
        for seq in ["GACUGACUAGCUGA", "UCAGUCAGGACU", "GACUGACUAGCUGA"]:
            cond = dict(sample_name="t", sample_sequence=seq, right_read_min=3)
            plain = second_step(raw, tables, cond, "A@@x.tdms", level_cache=levels_plain)
            cached = second_step(raw, tables, cond, "A@@x.tdms", level_cache=levels_cached, burst_cache=cache)
            self.assertGreater(len(plain["BS Table"]), 0)
            for name, df in plain.items():
                pd.testing.assert_frame_equal(df, cached[name], obj=f"{seq} {name}")
        self.assertEqual(len(cache), 1)

    def test_cache_keeps_few_base_sets(self):
        raw, tables = synthetic()
        cache = {}
        for bases in ({"G": 1.0, "A": 0.7, "C": 0.6, "U": 0.38, "B": 0.0},
                      {"G": 1.0, "A": 0.7, "C": 0.6, "U": 0.4, "B": 0.0},
                      {"G": 1.0, "A": 0.7, "C": 0.5, "U": 0.38, "B": 0.0}):
            second_step(raw, tables, dict(sample_sequence="GACU", bases=bases), "A@@x.tdms", burst_cache=cache)
        self.assertEqual(len(cache), 2)


if __name__ == "__main__":
    unittest.main()
