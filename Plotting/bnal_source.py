# -*- coding: utf-8 -*-
"""BNAL@<target> の TDMS（LAP Table）を読み込むためのコア部分（Tk非依存）。

- 一覧: 実験ファイルDB（database/inventory.sqlite3 の rack_bnals）または選んだテスト用共有の結果一覧を参照する。
- 読み込み: //server/share/<ex>/<sample>/<sample>_10k_Sample/T/BNAL@<target>/*.tdms
- キャッシュ: 読んだ内容を cache/ に target 単位で保存し、次回はフォルダ一覧を1回取るだけで
  追加・更新されたファイルだけを読み直す（サーバー負荷を軽くするため）。
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
from nptdms import TdmsFile
from nptdms import types as nptdms_types

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from shared import catalog, rack_store  # noqa: E402

PLOTTING_DIR = Path(__file__).resolve().parent
CACHE_DIR = PLOTTING_DIR / 'cache'
DEFAULT_DB = catalog.DEFAULT_DB
PILOT_MANIFEST = 'bnal_pilot_manifest.json'

TARGET_GROUP = 'LAP Table'
REQUIRED_CHANNELS = ('Relative Averaged Data', 'MS_IDX')
OPTIONAL_CHANNELS = ('Assigned Base', 'Base Time length [ms]', 'L#', 'Direction')
# 塩基ごとの品質（q値）は LCP Table（変化点ごと）から LAP の各行に割り当てる
QUALITY_GROUP = 'LCP Table'
Q_VALUE = 'Q value [x]'
Q_ASCII = 'ASCII_Q'           # Phred+33 の1文字（LCP の 'CP ASCII_Q'）
QUALITY_COLUMNS = (Q_VALUE, Q_ASCII)
CHANNELS = REQUIRED_CHANNELS + OPTIONAL_CHANNELS + QUALITY_COLUMNS
FILE_COLUMN = 'file'
# BNAL（サーバー）で選んだ target リストの分類（Nucleotide / Peptide）。B@@ のファイルのプロパティ
from shared.sequence_colors import LIST_KIND_PROPERTY  # noqa: E402  (B@@ のプロパティ名)
# キャッシュの形式。読む列を増やしたら上げる（古いキャッシュは次回サーバーから読み直す）
CACHE_VERSION = 2


# ============= DB（一覧） =============
def group_label(root):
    """'\\\\qtserver\\backup\\' -> 'QTserver/backup'（登録済みの表記に揃える）"""
    parts = [p for p in re.split(r'[\\/]+', str(root)) if p]
    server, share = (parts + ['', ''])[:2]
    for known_server, known_share in rack_store.ANALYSIS_GROUPS:
        if known_server.casefold() == server.casefold() and known_share.casefold() == share.casefold():
            return rack_store.group_label(known_server, known_share)
    return f'{server}/{share}'


def _group_order(label):
    labels = [rack_store.group_label(*g) for g in rack_store.ANALYSIS_GROUPS]
    return labels.index(label) if label in labels else len(labels)


@dataclass
class Occurrence:
    """1つの共有上の BNAL@<target> フォルダ"""
    root: str
    group: str
    tdms: int | None
    last_seen: str | None
    pilot_files: tuple[str, ...] | None = None


@dataclass
class TargetEntry:
    """実験 / サンプル / target ごとに、それが存在する共有をまとめたもの"""
    experiment: str
    sample: str
    target: str
    occurrences: list[Occurrence] = field(default_factory=list)

    @property
    def key(self):
        return (self.experiment, self.sample, self.target)

    def default_occurrence(self):
        """TDMS数の多い共有を既定にする（同数なら登録順）"""
        return max(self.occurrences, key=lambda o: (o.tdms or -1, -_group_order(o.group)))

    def occurrence(self, group):
        return next((o for o in self.occurrences if o.group == group), None)


# 修飾配列の target 名は「基本配列名 + _M_番号 / _N_番号 / _F_番号」（例: hsa-miR-3613-5p_M_22）
MODIFIED_SUFFIX = re.compile(r'_[MNF]_\d+$')


def sequence_base(target: str) -> str:
    """target 名から基本配列名を返す（基本配列そのものならそのまま）"""
    return MODIFIED_SUFFIX.sub('', target)


def target_alias(target: str) -> str:
    """サンプル間で同じ target を探すための名前（'hsa-miR-3613-5p_M_22' と 'miR3613-5p_M_22' を同一視）"""
    name = re.sub(r'^[a-z]{3}-(?=mir)', '', target.casefold())
    return re.sub(r'^mir-', 'mir', name)


def load_entries(db_path=DEFAULT_DB) -> list[TargetEntry]:
    """DBに保存された BNAL@ フォルダを (実験, サンプル, target) ごとにまとめて返す"""
    entries: dict[tuple, TargetEntry] = {}
    for row in rack_store.bnal_inventory(db_path):
        key = (row['experiment'], row['sample'], row['target'])
        entry = entries.setdefault(key, TargetEntry(*key))
        entry.occurrences.append(Occurrence(row['root'], group_label(row['root']), row['tdms'], row['last_seen']))
    for entry in entries.values():
        entry.occurrences.sort(key=lambda o: _group_order(o.group))
    return sorted(entries.values(), key=lambda e: (e.experiment.casefold(), e.sample.casefold(), e.target.casefold()))


def _pilot_component(name):
    """Validate a single Windows-compatible path component read from the manifest."""
    return (isinstance(name, str) and bool(name) and name == name.rstrip(' .')
            and re.search(r'[\x00-\x1f<>:"/\\|?*]', name) is None
            and re.fullmatch(r'(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?', name, re.I) is None)


def load_pilot_entries(directory) -> list[TargetEntry]:
    """Read the completed targets and exact TDMS filenames published by the test copy."""
    root = Path(directory).resolve(strict=True)
    data = json.loads((root / PILOT_MANIFEST).read_text(encoding='utf-8-sig'))
    if (not isinstance(data, dict) or type(data.get('version')) is not int or data['version'] != 1
            or not isinstance(data.get('targets'), list)):
        raise ValueError('テスト結果の一覧形式を確認してください。')
    entries, seen = [], set()
    for row in data['targets']:
        if not isinstance(row, dict):
            raise ValueError('テスト結果の一覧に不正な行があります。')
        key = tuple(row.get(field) for field in ('project', 'sample', 'target'))
        if not all(_pilot_component(part) for part in key):
            raise ValueError('テスト結果のプロジェクト・サンプル・target名を確認してください。')
        normalized_key = tuple(part.casefold() for part in key)
        files, tdms = row.get('files'), row.get('tdms')
        if (normalized_key in seen or not isinstance(files, list) or not files or type(tdms) is not int
                or tdms != len(files)
                or not all(_pilot_component(name) and name.startswith('B@@') and name.lower().endswith('.tdms')
                           for name in files)
                or len({name.casefold() for name in files}) != tdms
                or len({str(rack_store.measurement_key(name)).casefold() for name in files}) != tdms):
            raise ValueError(f'テスト結果のファイル一覧を確認してください。{" / ".join(key)}')
        seen.add(normalized_key)
        occurrence = Occurrence(str(root), 'テスト用共有', tdms, None, tuple(files))
        entries.append(TargetEntry(*key, [occurrence]))
    return entries


# ============= パス =============
def bnal_dir(root, experiment, sample, target) -> Path:
    return Path(root) / experiment / sample / f'{sample}_10k_Sample' / 'T' / f'BNAL@{target}'


def _safe(name):
    return re.sub(r'[\\/:*?"<>|]+', '_', name)


def cache_paths(group, experiment, sample, target, cache_dir=None):
    base = Path(cache_dir or CACHE_DIR) / _safe(group.replace('/', '_')) / _safe(experiment) / _safe(sample)
    stem = _safe(target)
    return base / f'{stem}.parquet', base / f'{stem}.json'


def _occurrence_cache_paths(entry, occurrence, cache_dir):
    if occurrence.pilot_files is not None:
        digest = hashlib.sha256(os.fsencode(catalog.root_identity(occurrence.root))).hexdigest()
        cache_dir = Path(cache_dir or CACHE_DIR) / '.pilot' / digest
    return cache_paths(occurrence.group, *entry.key, cache_dir=cache_dir)


# ============= TDMS =============
def _channels(tdms, name):
    group = next((g for g in tdms.groups() if g.name == name), None)
    return {} if group is None else {ch.name: ch for ch in group.channels()}


def attach_quality(lap: pd.DataFrame, lcp: dict) -> pd.DataFrame:
    """LAP の各行に LCP Table の q値（Q value・ASCII_Q）を付ける。

    LCP は変化点ごとなので、同じ塩基が続く部分（LAP では位置ごとに同じ値の行が並ぶ）は
    読みの向きで先頭の位置の1行しか無い。(L#, MS_IDX) で合わなかった行は、
    同じ読み・同じ塩基・同じ値（小数4桁）の変化点から取る。
    """
    lap = lap.copy()
    lap[Q_VALUE], lap[Q_ASCII] = np.nan, ''
    need = ('L#', 'MS_IDX', 'Assinged BaseS', 'Relative Averaged Data', 'Q value [x]', 'CP ASCII_Q')
    if any(name not in lcp for name in need) or lap['L#'].isna().all():
        return lap
    q = pd.DataFrame({name: lcp[name] for name in need})
    if q.empty:
        return lap
    q['L#'] = pd.to_numeric(q['L#'], errors='coerce')
    q['MS_IDX'] = pd.to_numeric(q['MS_IDX'], errors='coerce')
    q['v'] = pd.to_numeric(q['Relative Averaged Data'], errors='coerce').round(4)
    q['base'] = q['Assinged BaseS'].astype(str).str.strip()
    q[Q_VALUE] = pd.to_numeric(q['Q value [x]'], errors='coerce')
    q[Q_ASCII] = q['CP ASCII_Q'].astype(str)
    key = pd.DataFrame({'L#': lap['L#'], 'MS_IDX': lap['MS_IDX'],
                        'base': lap['Assigned Base'].astype(str).str.strip(),
                        'v': lap['Relative Averaged Data'].round(4)})
    by_pos = key.merge(q.drop_duplicates(['L#', 'MS_IDX'])[['L#', 'MS_IDX', Q_VALUE, Q_ASCII]],
                       on=['L#', 'MS_IDX'], how='left')
    by_val = key.merge(q.drop_duplicates(['L#', 'base', 'v'])[['L#', 'base', 'v', Q_VALUE, Q_ASCII]],
                       on=['L#', 'base', 'v'], how='left')
    found = by_pos[Q_VALUE].notna()
    for name in QUALITY_COLUMNS:
        lap[name] = by_pos[name].where(found, by_val[name]).to_numpy()
    # それでも無い行は、同じ読みで隣に並ぶ同じ塩基の行（同じ変化点の続き）から取る
    for step in (1, -1):
        missing = lap[Q_VALUE].isna()
        if not missing.any():
            break
        same = (key['L#'] == key['L#'].shift(step)) & (key['base'] == key['base'].shift(step)) & (key['base'] != '')
        for name in QUALITY_COLUMNS:
            lap.loc[missing & same, name] = lap[name].shift(step)[missing & same]
    lap[Q_ASCII] = lap[Q_ASCII].fillna('').astype(str)
    return lap


_LEAD_IN = 28
_TOC_INTERLEAVED, _TOC_BIG_ENDIAN = 1 << 5, 1 << 6


def _read_tables(path, groups):
    """指定したグループのチャンネルだけを読む。({グループ: {チャンネル: 値の配列}}, ファイルの属性)。

    B@@ は1セグメントで、チャンネルのデータが順に並んでいる（LAP・LCP はファイルの約1/6）。
    目次から各チャンネルの位置を計算して必要な範囲だけをサーバーから読み、文字列も
    まとめて変換する（npTDMS は1つずつ読むので遅い）。値は npTDMS で読んだものと同じ。
    想定と違う形（複数セグメント・インターリーブ・DAQmx・文字列以外の型など）なら None。
    """
    with open(path, 'rb', buffering=0) as f:
        size = os.fstat(f.fileno()).st_size
        lead = f.read(_LEAD_IN)
        if len(lead) < _LEAD_IN or lead[:4] != b'TDSm':
            return None
        toc = int.from_bytes(lead[4:8], 'little')
        next_offset = int.from_bytes(lead[12:20], 'little')
        meta_size = int.from_bytes(lead[20:28], 'little')
        if toc & (_TOC_INTERLEAVED | _TOC_BIG_ENDIAN) or _LEAD_IN + next_offset != size or meta_size > next_offset:
            return None
        meta = bytearray(_LEAD_IN + meta_size)
        meta[:_LEAD_IN] = lead
        _read_into(f, memoryview(meta), _LEAD_IN, meta_size)
        # 目次だけのファイルとして npTDMS に解釈させる（データ部は読まない）
        tdms = TdmsFile.read_metadata(_MetadataOnly(meta, size))
        segments = tdms._reader._segments
        if len(segments) != 1:
            return None
        segment = segments[0]
        if segment.num_chunks != 1 or segment._have_interleaved_data() or segment._have_daqmx_objects():
            return None
        names = {group: {ch.path: ch.name for ch in tdms[group].channels()}
                 for group in groups if group in [g.name for g in tdms.groups()]}
        paths = {path: (group, name) for group, chans in names.items() for path, name in chans.items()}
        tables = {group: {name: np.array([], dtype=object) for name in chans.values()}
                  for group, chans in names.items()}
        wanted, position = [], segment.data_position
        for obj in segment.ordered_objects:
            if not obj.has_data:
                continue
            if obj.path in paths:
                if obj.data_type is not nptdms_types.String:
                    return None
                wanted.append((obj.path, position, obj.number_values, obj.data_size))
            position += obj.data_size
        if position != segment.next_segment_pos:
            return None
        for obj_path, start, count, length in wanted:
            data = bytearray(length)
            f.seek(start)
            _read_into(f, memoryview(data), 0, length)
            values = _decode_strings(data, count)
            if values is None:
                return None
            group, name = paths[obj_path]
            tables[group][name] = values
    return tables, dict(tdms.properties)


class _MetadataOnly(io.BytesIO):
    """目次だけを持ち、大きさは元のファイルと同じに見せる（npTDMS がファイルの終わりを確かめるため）"""

    def __init__(self, meta, size):
        super().__init__(bytes(meta))
        self._size = size

    def seek(self, offset, whence=io.SEEK_SET):
        if whence == io.SEEK_END:      # BytesIO は終わりより先にも移動できる（読むと空）
            return super().seek(self._size + offset)
        return super().seek(offset, whence)


def _decode_strings(data, count):
    """TDMS の文字列データ（終端位置 uint32 × count、続けて文字列本体）を str の配列にする"""
    if len(data) < 4 * count:
        return None
    ends = np.frombuffer(data, '<u4', count).astype(np.int64)
    body = memoryview(data)[4 * count:]
    if count and (ends[-1] != len(body) or (np.diff(ends) < 0).any()):
        return None
    offsets = np.concatenate(([0], ends))
    try:
        values = pa.StringArray.from_buffers(count, pa.py_buffer(offsets.astype(np.int32)), pa.py_buffer(body))
        values.validate(full=True)        # UTF-8 として正しいか
        return values.to_numpy(zero_copy_only=False)
    except (pa.ArrowInvalid, OverflowError):
        # 正しくない UTF-8 を含む（Direction の記号など）: npTDMS と同じく置き換え文字で読む
        raw = bytes(body)
        out = np.empty(count, dtype=object)
        out[:] = [raw[a:b].decode('utf-8', errors='replace') for a, b in zip(offsets[:-1], offsets[1:])]
        return out


def _read_into(f, view, start, length):
    end = start + length
    while start < end:
        n = f.readinto(view[start:end])
        if not n:
            raise OSError('ファイルが途中で終わっています')
        start += n


def _read_tables_whole(path, groups):
    """ファイル全体を1回で読んでから npTDMS で取り出す（_read_tables で読めない形のとき）。

    サーバー上のファイルを直接ストリーミングで開くと細かい読み取りが大量に発生して非常に遅い
    （40MBで約10秒）ため、先にメモリへ読み込む。
    """
    with TdmsFile.open(io.BytesIO(Path(path).read_bytes())) as tdms:
        tables = {group: {name: ch[:] for name, ch in _channels(tdms, group).items()}
                  for group in groups if group in [g.name for g in tdms.groups()]}
        return tables, dict(tdms.properties)


def _load_tables(path, groups):
    try:
        found = _read_tables(path, groups)
    except (ValueError, KeyError, IndexError, AttributeError):
        found = None      # npTDMS の内部の形が違うときなど
    return found if found is not None else _read_tables_whole(path, groups)


def read_lap_table(path) -> pd.DataFrame | None:
    """1ファイルの LAP Table を DataFrame にする（LCP Table の q値付き）。必須チャンネルが無ければ None。"""
    tables, properties = _load_tables(path, (TARGET_GROUP, QUALITY_GROUP))
    channels = tables.get(TARGET_GROUP, {})
    if any(name not in channels for name in REQUIRED_CHANNELS):
        return None
    lap_channels = REQUIRED_CHANNELS + OPTIONAL_CHANNELS
    data = {name: channels[name] for name in lap_channels if name in channels}
    lcp = tables.get(QUALITY_GROUP, {})
    list_kind = str(properties.get(LIST_KIND_PROPERTY, '') or '')
    n = max(len(v) for v in data.values())
    columns = {}
    for name in lap_channels:
        values = data.get(name)
        if values is None:
            columns[name] = np.full(n, np.nan)
        elif len(values) < n:
            # チャンネル間で長さが違う場合は欠損で埋める
            padded = pd.Series(values, dtype=object if values.dtype.kind in 'OUS' else float)
            columns[name] = padded.reindex(range(n)).to_numpy()
        else:
            columns[name] = values
    df = pd.DataFrame(columns)
    for name in ('Relative Averaged Data', 'MS_IDX', 'Base Time length [ms]', 'L#'):
        df[name] = pd.to_numeric(df[name], errors='coerce')
    for name in ('Assigned Base', 'Direction'):
        df[name] = df[name].astype(str).replace({'nan': ''})
    df = attach_quality(df, lcp)
    df.attrs['list_kind'] = list_kind
    return df


def list_tdms(folder) -> dict[str, tuple[int, float]]:
    """フォルダ直下の .tdms を {名前: (サイズ, 更新時刻)} で返す（サーバーへの1回の一覧取得）"""
    with os.scandir(folder) as it:
        return {e.name: (e.stat().st_size, e.stat().st_mtime) for e in it
                if e.is_file() and e.name.lower().endswith('.tdms')}


def _list_pilot_tdms(folder, occurrence):
    """Check the published filenames without reading other contents of the test directory."""
    folder = folder.resolve(strict=True)
    if not folder.is_relative_to(occurrence.root):
        raise ValueError('テスト用共有の外を参照しているフォルダは読み込めません。')
    pending = set(occurrence.pilot_files)
    current = {}
    with os.scandir(folder) as it:
        for e in it:
            if e.name in pending and e.is_file(follow_symlinks=False):
                stat = e.stat(follow_symlinks=False)
                current[e.name] = (stat.st_size, stat.st_mtime)
                pending.remove(e.name)
    if pending:
        first = sorted(pending)[0]
        raise FileNotFoundError(f'一覧にあるTDMSが {len(pending)} 件見つかりません。{first}')
    return current


# ============= 読み込み（キャッシュ付き） =============
@dataclass
class LoadResult:
    """1 target の読み込み結果。行そのものは持たず、使う時に read() でキャッシュから読む。

    メモリに置くのは一覧に出す情報（行数・値なし行）とキャッシュの場所だけなので、
    読み込める target 数はメモリでは決まらない。
    """
    entry: TargetEntry
    occurrence: Occurrence
    files_total: int = 0
    files_read: int = 0           # 今回サーバーから読んだ数
    files_cached: int = 0         # キャッシュから使った数
    skipped: list[str] = field(default_factory=list)   # LAP Table / 必須チャンネルなし
    errors: list[str] = field(default_factory=list)
    offline: bool = False         # サーバーを見ずにキャッシュだけで読んだ
    old_cache: bool = False       # 古い形式のキャッシュ（q値なし）をそのまま使った
    list_kind: str = ''           # 'Nucleotide' / 'Peptide'（B@@ に記録が無ければ空）
    cache_path: Path | None = None    # 行の置き場所（キャッシュの parquet）。行が無ければ None
    file_filter: tuple[str, ...] | None = None    # テスト用共有: キャッシュのうち使うファイル
    rows: int = 0
    missing: int = 0              # 値（Relative Averaged Data）の無い行
    stamp: tuple = ()             # キャッシュが書き換わったかの目印（場所・更新時刻・大きさ）

    def read(self, columns=None, positions=None, strings=True) -> pd.DataFrame:
        """行をキャッシュから読む。columns: 読む列（None は全列）、positions: 読む位置（MS_IDX）だけに絞る。
        strings=False は文字列の列をカテゴリ型にしない（すぐ数えて捨てる時は、そのほうが速い）"""
        if self.cache_path is None:
            return _empty_frame(columns)
        return read_cache(self.cache_path, columns, self.file_filter, positions, strings=strings)

    @property
    def label(self):
        return f'{self.occurrence.group} / {self.entry.experiment} / {self.entry.sample} / {self.entry.target}'


_ARROW_STRINGS = {pa.string(): pd.StringDtype('pyarrow'), pa.large_string(): pd.StringDtype('pyarrow')}


def _cache_state(data_path, meta_path):
    """(ファイル一覧, 現行形式か, list_kind, 使えるか)。行は読まない。

    壊れたキャッシュ（書き込み途中で止まった等）は使えないものとし、全ファイルを読み直させる。
    """
    if not (data_path.exists() and meta_path.exists()):
        return {}, True, '', False
    try:
        meta = json.loads(meta_path.read_text(encoding='utf-8'))
        pq.read_metadata(data_path)     # 末尾の見出しが読めるか（途中で切れたファイルはここで分かる）
    except (OSError, ValueError, pa.ArrowException):
        return {}, True, '', False
    return meta.get('files', {}), meta.get('version', 1) == CACHE_VERSION, meta.get('list_kind', ''), True


def _blank(name):
    return '' if name in (Q_ASCII, 'Direction') else np.nan


def _empty_frame(columns=None):
    return pd.DataFrame(columns=list(columns) if columns is not None else [FILE_COLUMN, *CHANNELS])


def read_cache(path, columns=None, files=None, positions=None, compact=True, strings=True) -> pd.DataFrame:
    """キャッシュの parquet から行を読む。

    columns: 読む列（None は全列）。古い形式で無い列は空で足す。
    files: このファイルの行だけ（テスト用共有）。positions: この位置（MS_IDX）の行だけ。
    compact=False はキャッシュへ書き戻す時用（型を小さくしない）。
    """
    names = pq.read_schema(path).names
    wanted = list(columns) if columns is not None else [*names, *(c for c in CHANNELS if c not in names)]
    if files is not None and not files:
        return _empty_frame(wanted)
    read = [c for c in dict.fromkeys([*wanted, *([FILE_COLUMN] if files is not None else [])]) if c in names]
    filters = []
    if files is not None and FILE_COLUMN in names:
        filters.append((FILE_COLUMN, 'in', sorted(files)))
    if positions is not None and 'MS_IDX' in names:
        filters.append(('MS_IDX', 'in', sorted({int(p) for p in positions})))
    # 文字列の列（file・Assigned Base・Direction・ASCII_Q）は pyarrow の文字列型で持つ。
    # Python の文字列を1行ずつ作らないので約3倍速く読め、メモリも約1/3になる
    data = pq.read_table(path, columns=read, filters=filters or None).to_pandas(types_mapper=_ARROW_STRINGS.get)
    for name in wanted:
        if name not in data:
            data[name] = _blank(name)
    data = data[wanted]
    return compact_frame(data, strings=strings) if compact else data


_CATEGORY_COLUMNS = (FILE_COLUMN, 'Assigned Base', 'Direction', Q_ASCII)
_INT32_COLUMNS = ('MS_IDX', 'L#')
_INT16_COLUMNS = ('MS_IDX',)    # 位置は数百まで


def compact_frame(df: pd.DataFrame, strings=True) -> pd.DataFrame:
    """読み込み済みデータをメモリ上で小さく持つ（キャッシュの形式は変えない）。

    種類の少ない文字列の列（ファイル名・塩基・向き・ASCII_Q）は「種類の一覧＋番号」の
    カテゴリ型に、位置と読み番号は32ビット整数（位置は収まれば16ビット）に、小数の列は32ビットにする。
    小数はTDMSでは小数4桁程度なので32ビット（有効7桁）で足りる。メモリは元の約1/4になる。
    """
    for name in _CATEGORY_COLUMNS if strings else ():
        if name in df and not isinstance(df[name].dtype, pd.CategoricalDtype):
            values = pd.Categorical(df[name].to_numpy(dtype=object, na_value=None))
            if '' not in values.categories:     # fillna('') をそのまま使えるように
                values = values.add_categories([''])
            df[name] = values
    for name in _INT32_COLUMNS:
        if name in df and pd.api.types.is_integer_dtype(df[name].dtype) and df[name].dtype.itemsize > 4:
            col = df[name]
            if col.empty or (col.min() >= np.iinfo(np.int32).min and col.max() <= np.iinfo(np.int32).max):
                df[name] = col.astype(np.int32)
    for name in _INT16_COLUMNS:
        if name in df and pd.api.types.is_integer_dtype(df[name].dtype) and df[name].dtype.itemsize > 2:
            col = df[name]
            if col.empty or (col.min() >= np.iinfo(np.int16).min and col.max() <= np.iinfo(np.int16).max):
                df[name] = col.astype(np.int16)
    for name in df.columns:
        if df[name].dtype == np.float64:
            df[name] = df[name].astype(np.float32)
    return df


SITE_SUFFIX = '.sites'     # 修飾率の集計結果（キャッシュの parquet の隣に置く）
SITE_FORMAT = 1            # 集計結果の形式。数え方を変えたら上げる（古い結果は使わず数え直す）


class SiteStore:
    """修飾率の集計結果を、キャッシュの parquet の隣に保存して次の起動でも使う。

    作った時のキャッシュの更新時刻・大きさ（と使うファイル）を一緒に記録し、キャッシュが書き換わって
    いたら使わない。中身は JSON（{Q の下限: {位置: 集計}}）。読み書きに失敗しても数え直すだけで止めない。
    """

    def __init__(self, cache_path, stamp):
        self.path = Path(cache_path).with_suffix(SITE_SUFFIX)
        self.stamp = json.loads(json.dumps([SITE_FORMAT, *stamp[1:]]))   # JSON と同じ形で比べる

    def load(self) -> dict:
        try:
            saved = json.loads(self.path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return {}
        return saved.get('entries', {}) if saved.get('stamp') == self.stamp else {}

    def save(self, min_q_key, counts: dict):
        """counts: {位置: 集計}。同じキャッシュから作った保存済みの結果に足して書く"""
        try:
            entries = self.load()
            entries.setdefault(min_q_key, {}).update(counts)
            tmp = self.path.with_name(self.path.name + '.tmp')
            tmp.write_text(json.dumps(dict(stamp=self.stamp, entries=entries), ensure_ascii=False),
                           encoding='utf-8')
            os.replace(tmp, self.path)
        except OSError:
            pass


def _save_cache(data_path, meta_path, data, files, occurrence, list_kind=''):
    """一時ファイルに書き終えてから置き換える（途中で止まっても前のキャッシュか新しいキャッシュが残る）"""
    data_path.parent.mkdir(parents=True, exist_ok=True)
    meta = dict(version=CACHE_VERSION, root=occurrence.root, group=occurrence.group, files=files,
                list_kind=list_kind)
    data_tmp = data_path.with_name(data_path.name + '.tmp')
    meta_tmp = meta_path.with_name(meta_path.name + '.tmp')
    try:
        data.to_parquet(data_tmp, index=False)
        meta_tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding='utf-8')
        meta_path.unlink(missing_ok=True)   # 置き換えの間に止まっても、古い一覧と新しいデータが組にならない
        data_path.with_suffix(SITE_SUFFIX).unlink(missing_ok=True)   # 古い修飾率の集計は使えない
        os.replace(data_tmp, data_path)
        os.replace(meta_tmp, meta_path)
    finally:
        data_tmp.unlink(missing_ok=True)
        meta_tmp.unlink(missing_ok=True)


def _attach_cache(result: LoadResult, data_path, data=None):
    """読み込み結果にキャッシュの場所と、一覧に出す行数・値なし行を付ける（行そのものは持たせない）"""
    if data_path is None or not data_path.exists():
        return result
    if data is None:     # キャッシュを書き換えなかった時は、値の列だけ読んで数える
        data = read_cache(data_path, ['Relative Averaged Data'], result.file_filter, compact=False)
    values = pd.to_numeric(data['Relative Averaged Data'], errors='coerce') if len(data) else pd.Series(dtype=float)
    stat = data_path.stat()
    result.cache_path = data_path
    result.rows = len(data)
    result.missing = int(values.isna().sum())
    result.stamp = (str(data_path), stat.st_mtime_ns, stat.st_size, result.file_filter)
    return result


def load_target(entry: TargetEntry, occurrence: Occurrence, offline=False, cache_dir=None,
                progress=None, cancel=None) -> LoadResult:
    """1つの BNAL@<target> をキャッシュへ取り込み、一覧に出す情報を返す（行は result.read() で読む）。

    サーバーで変わったファイルだけ読み直してキャッシュを書き換える。変わっていなければ行は読まない。
    progress(done, total, name): ファイルごとの進捗通知（任意）
    cancel(): True を返したら途中で止める（それまでの読み込み分はキャッシュに残す）
    """
    data_path, meta_path = _occurrence_cache_paths(entry, occurrence, cache_dir)
    cached_files, current_format, cached_kind, usable = _cache_state(data_path, meta_path)
    if occurrence.pilot_files is not None:
        cached_files = {name: cached_files[name] for name in occurrence.pilot_files if name in cached_files}
    result = LoadResult(entry, occurrence, offline=offline, old_cache=not current_format,
                        list_kind=cached_kind, file_filter=occurrence.pilot_files)

    if offline:
        result.files_total = result.files_cached = len(cached_files)
        return _attach_cache(result, data_path if usable else None)
    if not current_format:     # 古い形式（q値なし）は全ファイルを読み直す
        cached_files = {}
        result.old_cache = False

    folder = bnal_dir(occurrence.root, *entry.key)
    current = (list_tdms(folder) if occurrence.pilot_files is None else _list_pilot_tdms(folder, occurrence))
    result.files_total = len(current)
    # 変化なし（同名・同サイズ・同更新時刻）はキャッシュを使い、それ以外を読み直す
    keep = {name for name, stat in current.items() if cached_files.get(name) == list(stat)}
    todo = sorted(set(current) - keep)
    frames = []
    files = {name: list(current[name]) for name in keep}
    result.files_cached = len(keep)

    for i, name in enumerate(todo):
        if cancel is not None and cancel():
            break
        if progress is not None:
            progress(i, len(todo), name)
        try:
            df = read_lap_table(folder / name)
        except Exception as exc:  # 1ファイルの失敗で target 全体を止めない
            result.errors.append(f'{name}: {exc}')
            continue
        files[name] = list(current[name])
        result.files_read += 1
        if df is None:
            result.skipped.append(name)
            continue
        if df.attrs.get('list_kind'):
            result.list_kind = df.attrs['list_kind']
        df.insert(0, FILE_COLUMN, name)
        frames.append(df)
    if progress is not None:
        progress(len(todo), len(todo), '')

    if not (todo or set(cached_files) != set(files) or result.list_kind != cached_kind):
        return _attach_cache(result, data_path if usable else None)
    # 書き換える時だけ、残すファイルの行をキャッシュから読んで新しい行とつなぐ（型は変えずに書き戻す）
    if keep:
        frames.insert(0, read_cache(data_path, None, keep, compact=False))
    frames = [f for f in frames if not f.empty]
    data = pd.concat(frames, ignore_index=True) if frames else _empty_frame()
    _save_cache(data_path, meta_path, data, files, occurrence, result.list_kind)
    return _attach_cache(result, data_path, data)


CACHE_INDEX_NAME = '.meta_index.json'


def _read_meta_info(meta_path):
    """(ファイル数, 現行形式か)。読めなければ None"""
    try:
        meta = json.loads(Path(meta_path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return len(meta.get('files', {})), meta.get('version', 1) == CACHE_VERSION


class CacheIndex:
    """cache/ の一覧ファイル（*.json）の (ファイル数, 現行形式か) をまとめて持つ。

    一覧の表示で target ごとに一覧ファイルを開くと数万件で数十秒かかるので、cache/ をフォルダ単位で
    1回なめ（Windows では更新日時・サイズも一覧と一緒に返る）、前回から日時・サイズの変わった一覧ファイル
    だけ読み直し、結果を cache/.meta_index.json に残す。テスト用共有（.pilot）の分は含めない。"""

    VERSION = 1

    def __init__(self, cache_dir=None):
        self.base = Path(cache_dir or CACHE_DIR)
        self.items: dict[tuple, tuple[int, bool] | None] = {}
        self.read_files = 0   # 今回読み直した一覧ファイルの数（確認用）
        self._build()

    @staticmethod
    def key(group, experiment, sample, target):
        return (_safe(group.replace('/', '_')).casefold(), _safe(experiment).casefold(),
                _safe(sample).casefold(), _safe(target).casefold())

    def _build(self):
        index_path = self.base / CACHE_INDEX_NAME
        try:
            saved = json.loads(index_path.read_text(encoding='utf-8'))
            saved = saved['entries'] if saved.get('version') == self.VERSION else {}
        except (OSError, ValueError, KeyError, AttributeError):
            saved = {}
        entries, changed = {}, False
        if self.base.is_dir():
            for rel, stat in self._walk():
                old = saved.get(rel)
                if old is not None and old[:2] == [stat.st_mtime_ns, stat.st_size]:
                    info = None if old[2] is None else (old[2], bool(old[3]))
                else:
                    info = _read_meta_info(self.base / rel)
                    self.read_files += 1
                    changed = True
                entries[rel] = [stat.st_mtime_ns, stat.st_size, *(info or (None, None))]
                self.items[self.key(*rel.split('/')[:3], rel.split('/')[3][:-len('.json')])] = info
        if changed or set(saved) != set(entries):
            try:
                tmp = index_path.with_name(index_path.name + '.tmp')
                tmp.write_text(json.dumps(dict(version=self.VERSION, entries=entries), ensure_ascii=False),
                               encoding='utf-8')
                os.replace(tmp, index_path)
            except OSError:
                pass   # 残せなくても今回の表示はできる

    def _walk(self):
        """('共有/プロジェクト/サンプル/target.json', stat) を cache/ の4階層目から。.pilot・一時ファイルは除く"""
        def scan(folder, parts):
            try:
                with os.scandir(folder) as it:
                    for entry in it:
                        if len(parts) < 3:
                            if entry.is_dir(follow_symlinks=False) and not (not parts and entry.name.startswith('.')):
                                yield from scan(entry.path, (*parts, entry.name))
                        elif entry.name.lower().endswith('.json') and entry.is_file(follow_symlinks=False):
                            yield '/'.join((*parts, entry.name)), entry.stat(follow_symlinks=False)
            except OSError:
                return
        yield from scan(self.base, ())

    def info(self, entry: TargetEntry, occurrence: Occurrence):
        return self.items.get(self.key(occurrence.group, *entry.key))

    def refresh(self, entry: TargetEntry, occurrence: Occurrence):
        """読み込みでキャッシュを書き換えた後に、その1件だけ読み直す（索引ファイルは次の起動で更新）"""
        if occurrence.pilot_files is None:
            _, meta_path = _occurrence_cache_paths(entry, occurrence, self.base)
            self.items[self.key(occurrence.group, *entry.key)] = _read_meta_info(meta_path)


def cache_info(entry: TargetEntry, occurrence: Occurrence, cache_dir=None,
               index: CacheIndex | None = None) -> tuple[int, bool] | None:
    """(キャッシュ済みファイル数, 現行形式か)。未キャッシュなら None。サーバーにはアクセスしない。

    index（CacheIndex）を渡すと一覧ファイルを開かずに答える（テスト用共有の分は従来どおり読む）。"""
    if index is not None and occurrence.pilot_files is None:
        return index.info(entry, occurrence)
    _, meta_path = _occurrence_cache_paths(entry, occurrence, cache_dir)
    if not meta_path.exists():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    files = meta.get('files', {})
    count = len(files) if occurrence.pilot_files is None else sum(name in files for name in occurrence.pilot_files)
    return count, meta.get('version', 1) == CACHE_VERSION


CACHE_COUNT_COLUMNS = ('共有', 'プロジェクト', 'サンプル', 'target', 'ファイル数', '行数', '備考')


def cache_row_counts(cache_dir=None, progress=None, cancel=None) -> pd.DataFrame | None:
    """cache/ にある全 target の行数（共有・プロジェクト・サンプル・target ごと1行）。

    行数は parquet のメタデータから取るので中身は読まない。サーバーにはアクセスしない。
    progress(done, total): 進捗通知（任意）。cancel() が True を返したら None を返す。
    """
    base = Path(cache_dir or CACHE_DIR)
    paths = sorted(base.rglob('*.parquet')) if base.exists() else []
    rows = []
    for i, path in enumerate(paths):
        if cancel is not None and cancel():
            return None
        if progress is not None and i % 50 == 0:
            progress(i, len(paths))
        parts = path.relative_to(base).parts
        if len(parts) < 4:
            continue
        notes = []
        if parts[0] == '.pilot':
            notes.append('テスト用共有')
        meta_path = path.with_suffix('.json')
        group, files = parts[-4], None
        try:
            meta = json.loads(meta_path.read_text(encoding='utf-8'))
            group, files = meta.get('group') or group, len(meta.get('files', {}))
            if meta.get('version', 1) != CACHE_VERSION:
                notes.append('古い形式（Qなし）')
        except (OSError, ValueError):
            notes.append('一覧ファイルなし')
        try:
            count = pq.ParquetFile(path).metadata.num_rows
        except Exception:  # 書き込み途中・壊れたファイルでも全体は止めない
            count = None
            notes.append('読めません（次の読み込みでサーバーから読み直します）')
        rows.append((group, parts[-3], parts[-2], path.stem, files, count, '・'.join(notes)))
    if progress is not None:
        progress(len(paths), len(paths))
    out = pd.DataFrame(rows, columns=list(CACHE_COUNT_COLUMNS))
    for name in ('ファイル数', '行数'):
        out[name] = out[name].astype('Int64')
    return out


def cache_state(entry: TargetEntry, occurrence: Occurrence, cache_dir=None) -> int | None:
    """キャッシュ済みファイル数（未キャッシュなら None）。サーバーにはアクセスしない。"""
    info = cache_info(entry, occurrence, cache_dir)
    return None if info is None else info[0]
