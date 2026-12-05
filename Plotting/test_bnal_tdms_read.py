"""read_lap_table reads only the LAP/LCP parts of a B@@ file and matches a whole-file read."""
import tempfile
from pathlib import Path
from unittest import TestCase, mock

import numpy as np
from nptdms import ChannelObject, GroupObject, RootObject, TdmsWriter

import bnal_source as src


def strings(values):
    return np.array([str(v) for v in values], dtype=object)


def write_bnal(path, segments=1):
    n = 6
    lap = {'Relative Averaged Data': [0.1, 0.5, 0.52, 1.2, 0.3, 0.31], 'MS_IDX': [1, 2, 2, 3, 1, 2],
           'Assigned Base': ['A', 'C', 'C', 'M', 'G', 'U'], 'Base Time length [ms]': [0.1] * n,
           'L#': [0, 0, 0, 0, 1, 1], 'Direction': ["5'→3'"] * n}
    lcp = {'L#': [0, 0, 0, 1, 1], 'MS_IDX': [1, 2, 3, 1, 2], 'Assinged BaseS': ['A', 'C', 'M', 'G', 'U'],
           'Relative Averaged Data': [0.1, 0.5, 1.2, 0.3, 0.31], 'Q value [x]': [30, 12.5, 8, 22, 5],
           'CP ASCII_Q': ['?', '-', ')', '7', '&']}
    other = {f'col{i}': [f'x{j}' * 50 for j in range(200)] for i in range(5)}
    root = RootObject(properties={src.LIST_KIND_PROPERTY: 'Nucleotide'})

    def objects(groups):
        out = [root]
        for group, columns in groups:
            out.append(GroupObject(group))
            out += [ChannelObject(group, name, strings(values)) for name, values in columns.items()]
        return out

    with TdmsWriter(str(path)) as writer:
        # 実ファイルと同じく、LAP・LCP の前後に大きな表がある
        writer.write_segment(objects([('S Table', other), (src.TARGET_GROUP, lap), ('BS Table', other),
                                      (src.QUALITY_GROUP, lcp), ('LTP Table', other)]))
        for _ in range(segments - 1):
            writer.write_segment(objects([('S Table', other)]))


class PartialReadTests(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    groups = (src.TARGET_GROUP, src.QUALITY_GROUP)

    def whole(self, path):
        with mock.patch.object(src, '_read_tables', lambda p, g: None):
            return src.read_lap_table(path)

    def test_partial_read_matches_whole_file_and_reads_only_needed_bytes(self):
        path = self.dir / 'B@@x#001.tdms'
        write_bnal(path)
        reads = []
        real_read_into = src._read_into

        def counting(f, view, start, length):
            reads.append(length)
            return real_read_into(f, view, start, length)
        with mock.patch.object(src, '_read_into', counting):
            tables, properties = src._read_tables(path, self.groups)
        self.assertLess((sum(reads) + 28) * 3, path.stat().st_size)    # 大きな表は読んでいない
        self.assertEqual(properties[src.LIST_KIND_PROPERTY], 'Nucleotide')
        whole, _ = src._read_tables_whole(path, self.groups)
        self.assertEqual(tables.keys(), whole.keys())
        for group in whole:
            self.assertEqual(tables[group].keys(), whole[group].keys())
            for name in whole[group]:
                np.testing.assert_array_equal(tables[group][name], whole[group][name])
        df = src.read_lap_table(path)
        self.assertEqual(df['Q value [x]'].tolist(), [30, 12.5, 12.5, 8, 22, 5])
        self.assertEqual(df.attrs['list_kind'], 'Nucleotide')
        self.assertTrue(df.equals(self.whole(path)))

    def test_invalid_utf8_is_replaced_like_nptdms(self):
        raw = [b'A', b'5\x81\xa8f3', b'', 'α'.encode()]
        data = bytearray(np.cumsum([len(r) for r in raw]).astype('<u4').tobytes() + b''.join(raw))
        self.assertEqual(src._decode_strings(data, 4).tolist(),
                         [r.decode('utf-8', errors='replace') for r in raw])
        self.assertIsNone(src._decode_strings(bytearray(b'\x05\x00\x00\x00ab'), 1))   # 長さが合わない

    def test_unexpected_layout_falls_back_to_whole_file(self):
        path = self.dir / 'B@@x#002.tdms'
        write_bnal(path, segments=2)
        self.assertIsNone(src._read_tables(path, self.groups))
        self.assertTrue(src.read_lap_table(path).equals(self.whole(path)))
        broken = self.dir / 'broken.tdms'
        broken.write_bytes(b'not a tdms file')
        self.assertIsNone(src._read_tables(broken, self.groups))
