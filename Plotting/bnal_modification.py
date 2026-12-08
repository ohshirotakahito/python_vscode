# -*- coding: utf-8 -*-
"""修飾率の解析（Tk非依存）。

BNAL@ の target は基本配列（例: hsa-miR-3613-5p）と、修飾配列（基本配列 + _M_/_N_/_F_ + 位置、
例: hsa-miR-3613-5p_M_22）に分かれていて、それぞれ別の解析で読みが割り当てられている。
修飾位置（MS_IDX = 名前の番号）では未修飾の塩基（C など）と修飾塩基（M など）の値の範囲が分かれているので、
その位置に割り当てられた行の数を数えて比べる。

  修飾率（補正なし） r = n_修飾 / (n_未修飾 + 同じ位置にある修飾配列すべての n)

0% と 100% の決め方（METHODS）:
  raw  : 補正なし。0% = 修飾配列に1つも割り当てられない、100% = すべて修飾配列に割り当てられる
  zero : 0% 対照サンプル（未修飾の合成配列など）の r0 を引く       (r - r0) / (1 - r0)
  both : 0% 対照の r0 と 100% 対照の r1 の間で線形に換算する     (r - r0) / (r1 - r0)
補正後の信頼区間は、対象サンプルの区間を同じ式で換算したもの（対照側のばらつきは含めない）。

信頼区間（CI_METHODS）:
  wilson : 行を独立とみなした二項分布の Wilson 区間
  chunk  : TDMS ファイル（#番号＝同じ測定データの区切り）単位でリサンプリングするブートストラップ。
           ファイル間のばらつきも含むので、通常は wilson より広い
"""
from __future__ import annotations

import math
import base64
import re
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

VALUE = 'Relative Averaged Data'
POSITION = 'MS_IDX'
BASE = 'Assigned Base'
Q_VALUE = 'Q value [x]'

# 修飾配列の target 名（bnal_source.MODIFIED_SUFFIX と同じ形）。位置は MS_IDX と同じ番号
SITE = re.compile(r'^(?P<sequence>.+)_(?P<kind>[MNF])_(?P<position>\d+)$')
# 同じ測定データの区切り（target が違ってもファイル名の #番号が同じなら同じ区間）
CHUNK = re.compile(r'#(\d+)\.tdms$', re.IGNORECASE)

METHODS = {
    '補正なし（0% = 修飾の割り当てなし、100% = すべて修飾）': 'raw',
    '0% 対照で補正（対照の率を 0% とする）': 'zero',
    '0%・100% 対照で補正（2つの対照の間で換算）': 'both',
}
CI_METHODS = {
    'ファイル単位ブートストラップ（ばらつき込み）': 'chunk',
    'Wilson（行を独立とみなす）': 'wilson',
}
N_BOOT = 1000

DATASET_COLORS = ('#2f6fd0', '#e0662f', '#2a9d5c', '#b23a8f', '#8a6d1f', '#5b5b5b', '#17a2b8', '#c0392b')
UNMODIFIED_COLOR = '#7f8c8d'


SITE_COLUMNS = ('file', VALUE, POSITION, BASE, Q_VALUE)
READ_WORKERS = 4    # キャッシュを同時に読む数（ディスクの待ち時間を重ねて短くする）


@dataclass
class Dataset:
    """読み込み済みの1 target。

    data（行そのもの）か、reader（reader(列, 位置) で必要な行だけキャッシュから読む）のどちらかを持つ。
    reader の時は rows（行数）と stamp（キャッシュが書き換わったかの目印）も渡す。
    """
    experiment: str
    sample: str
    target: str
    data: pd.DataFrame | None = None
    group: str = ''
    reader: object = None
    rows: int | None = None
    stamp: object = None
    store: object = None      # 集計結果の保存先（bnal_source.SiteStore）。次の起動でも数え直さない

    @property
    def sample_key(self):
        return (self.experiment, self.sample)

    @property
    def size(self):
        return len(self.data) if self.data is not None else (self.rows or 0)

    @property
    def key(self):
        """途中結果を使い回してよいかの目印。キャッシュから読む時はキャッシュの更新時刻で見分ける"""
        return ('data', id(self.data)) if self.data is not None else ('cache', self.stamp)

    def frame(self, positions):
        """修飾率に使う列の、指定した位置の行（data を持つ時はそのまま返す）"""
        return self.data if self.data is not None else self.reader(SITE_COLUMNS, positions)


def dataset_from(result) -> Dataset:
    """読み込み結果（bnal_source.LoadResult）から、キャッシュを読む Dataset を作る"""
    return Dataset(result.entry.experiment, result.entry.sample, result.entry.target, None,
                   result.occurrence.group,
                   reader=lambda columns, positions: result.read(columns, positions, strings=False),
                   rows=result.rows, stamp=result.stamp,
                   store=_site_store(result))


def precount(result, positions, min_q=0.0):
    """読み込み直後に、その target の修飾位置を数えて保存しておく（修飾率タブを開いた時に数えずに済む）。

    positions: 修飾配列ならその位置、未修飾の配列なら同じサンプルにある修飾配列の位置。保存済みなら読まない。
    """
    if positions and getattr(result, 'rows', 0):
        _Prepared(dataset_from(result), min_q).ensure(positions)


def site_positions(targets) -> dict[tuple, list[int]]:
    """{(プロジェクト, サンプル, target): 数える位置}。targets は (プロジェクト, サンプル, target) の並び"""
    by_sequence: dict[tuple, set] = {}
    for experiment, sample, target in targets:
        site = parse_site(target)
        if site:
            by_sequence.setdefault((experiment, sample, site[0]), set()).add(site[2])
    out = {}
    for experiment, sample, target in targets:
        site = parse_site(target)
        positions = {site[2]} if site else by_sequence.get((experiment, sample, target), set())
        if positions:
            out[(experiment, sample, target)] = sorted(positions)
    return out


def _site_store(result):
    """読み込み結果のキャッシュの隣に、修飾率の集計結果を保存する（キャッシュが無ければ保存しない）"""
    if getattr(result, 'cache_path', None) is None:
        return None
    from bnal_source import SiteStore
    return SiteStore(result.cache_path, result.stamp)


def parse_site(target):
    """'hsa-miR-3613-5p_M_22' -> ('hsa-miR-3613-5p', 'M', 22)。修飾配列でなければ None"""
    m = SITE.match(target)
    return (m['sequence'], m['kind'], int(m['position'])) if m else None


def chunk_of(filename):
    m = CHUNK.search(str(filename))
    return f'#{int(m.group(1)):03d}' if m else str(filename)


def sample_label(key):
    return f'{key[0]} / {key[1]}'


# ============= 数える =============
def site_rows(df: pd.DataFrame, position, min_q=0.0):
    """(その位置の行, q値で絞ったか)。値の無い行は除く。

    q値の列が無い・すべて空（古いキャッシュ）のときは絞らない。
    """
    if df.empty:
        return df, False
    pos = pd.to_numeric(df[POSITION], errors='coerce')
    val = pd.to_numeric(df[VALUE], errors='coerce')
    rows = df[(pos == position) & val.notna()]
    if min_q <= 0 or Q_VALUE not in rows or rows[Q_VALUE].isna().all():
        return rows, False
    return rows[pd.to_numeric(rows[Q_VALUE], errors='coerce') >= min_q], True


def _major(series):
    # 行ごとに文字列化すると数百万行で遅いので、値ごとに数えてから整える
    counts = series.dropna().value_counts(sort=False)
    counts = counts[counts > 0]     # カテゴリ型は出てこない値も 0 件で返すので除く
    if counts.empty:
        return ''
    counts.index = counts.index.astype(str).str.strip()
    counts = counts[counts.index != ''].groupby(level=0, sort=False).sum()
    return counts.sort_values(ascending=False, kind='stable').index[0] if len(counts) else ''


def per_chunk(rows):
    """ファイル（#番号）ごとの行数。ファイル名ごとに数えてから #番号へまとめる"""
    if rows.empty or 'file' not in rows:
        return pd.Series(dtype=float)
    counts = rows['file'].value_counts(sort=False)
    counts = counts[counts > 0]     # カテゴリ型は出てこないファイルも 0 件で返すので除く
    counts.index = pd.Index(counts.index.astype(object)).map(chunk_of)
    return counts.groupby(level=0).sum()


@dataclass
class _Counted:
    """1データの1位置について必要なものだけ（行そのものは持たない）"""
    n: int
    values: np.ndarray
    q_filtered: bool
    chunks: pd.Series
    base: str


def _q_key(min_q):
    return repr(float(min_q))


def _encode(c: '_Counted') -> dict:
    """集計1件を JSON にできる形へ。値は32ビットの並びを圧縮して文字にする"""
    values = np.asarray(c.values, dtype='<f4')
    return dict(n=int(c.n), q=bool(c.q_filtered), base=c.base,
                chunks={str(k): int(v) for k, v in c.chunks.items()},
                values=base64.b64encode(zlib.compress(values.tobytes())).decode('ascii'))


def _decode(d) -> '_Counted':
    values = np.frombuffer(zlib.decompress(base64.b64decode(d['values'])), dtype='<f4').astype(np.float32)
    chunks = (pd.Series({k: int(v) for k, v in d['chunks'].items()}, dtype='int64') if d['chunks']
              else pd.Series(dtype=float))
    if d['chunks']:
        chunks.index.name = 'file'      # per_chunk と同じ形（ファイル名から数えた）
    if len(values) != d['n']:
        raise ValueError('件数と値の数が合いません')
    return _Counted(int(d['n']), values, bool(d['q']), chunks, str(d['base']))


class _Prepared:
    """1データについて、修飾位置ごとの件数・値・ファイル別行数・多数派の塩基を覚えておく。

    行そのものは覚えない。必要な位置の行だけ読んで数え、数え終わったら手放す。
    """

    def __init__(self, dataset: Dataset, min_q):
        self.dataset = dataset      # data を持つ Dataset は id が使い回されないよう参照を残す
        self.min_q = min_q
        self.positions = {}
        self.saved = None     # 保存済みの集計（初めて要る時に1回だけ読む）

    def ensure(self, positions):
        """まだ数えていない位置をまとめて数える（データ1件につき1回だけ読む）。
        保存済みの集計があればそれを使い、新しく数えた分は保存する"""
        need = sorted({p for p in positions if p not in self.positions})
        store = self.dataset.store
        if need and store is not None:
            if self.saved is None:
                self.saved = store.load().get(_q_key(self.min_q), {})
            for position in list(need):
                try:
                    self.positions[position] = _decode(self.saved[str(position)])
                    need.remove(position)
                except (KeyError, ValueError, TypeError, zlib.error):
                    pass
        if not need:
            return
        df = self.dataset.frame(need)
        if df.empty:
            pos = valid = None
        else:
            pos = pd.to_numeric(df[POSITION], errors='coerce').to_numpy()
            valid = pd.to_numeric(df[VALUE], errors='coerce').notna().to_numpy()
        for position in need:
            if pos is None:
                rows, used = df, False
            else:
                rows = df[(pos == position) & valid]
                used = not (self.min_q <= 0 or Q_VALUE not in rows or rows[Q_VALUE].isna().all())
                if used:
                    rows = rows[pd.to_numeric(rows[Q_VALUE], errors='coerce') >= self.min_q]
            values = pd.to_numeric(rows[VALUE]).to_numpy() if VALUE in rows else np.array([], dtype=float)
            self.positions[position] = _Counted(len(rows), values, used, per_chunk(rows),
                                                _major(rows[BASE]) if BASE in rows else '')
        if store is not None:
            store.save(_q_key(self.min_q), {str(p): _encode(self.positions[p]) for p in need})

    def at(self, position) -> _Counted:
        self.ensure([position])
        return self.positions[position]


class SiteCache:
    """collect_sites の途中結果。同じデータ（キャッシュの更新時刻が同じ）と q値の下限の間だけ使い回す"""

    def __init__(self):
        self.items: dict[tuple, _Prepared] = {}
        self.sites: dict[tuple, list] = {}     # 基本配列・位置ごとの SiteCounts（キーはデータの目印）

    def get(self, dataset: Dataset, min_q) -> _Prepared:
        item = self.items.get(dataset.key)
        if item is None or item.dataset.data is not dataset.data or item.min_q != min_q:
            item = self.items[dataset.key] = _Prepared(dataset, min_q)
        return item

    def keep_only(self, datasets, site_keys):
        """今回使わなかったものを捨てる"""
        alive = {d.key for d in datasets}
        for key in [k for k in self.items if k not in alive]:
            del self.items[key]
        for key in [k for k in self.sites if k not in site_keys]:
            del self.sites[key]


@dataclass
class SiteCounts:
    """1サンプルの1修飾配列について、修飾位置での行数"""
    experiment: str
    sample: str
    sequence: str
    kind: str
    position: int
    target: str
    ref_base: str = ''            # 未修飾配列でその位置に割り当てられた塩基
    mod_base: str = ''            # 修飾配列でその位置に割り当てられた塩基
    n_mod: int = 0
    n_unmod: int = 0
    n_other: int = 0              # 同じ位置の、ほかの修飾配列の行数
    chunks: pd.DataFrame = field(default_factory=lambda: pd.DataFrame(columns=['mod', 'total']))
    values: dict = field(default_factory=dict)    # 図用: 名前 -> その位置の値（未修飾・修飾ごと）
    has_unmod: bool = True
    q_filtered: bool = False
    notes: list = field(default_factory=list)

    @property
    def sample_key(self):
        return (self.experiment, self.sample)

    @property
    def site_key(self):
        """サンプルをまたいで同じ修飾を対応づけるキー"""
        return (self.sequence, self.kind, self.position)

    @property
    def total(self):
        return self.n_mod + self.n_unmod + self.n_other

    @property
    def site_label(self):
        return f'{self.ref_base or "?"}{self.position}→{self.mod_base or self.kind}'


def _pick(datasets):
    """同じ target が複数の共有から読まれていたら行数の多いほうを使う"""
    return max(datasets, key=lambda d: d.size)


def collect_sites(datasets, min_q=0.0, cache: SiteCache | None = None, progress=None,
                  cancel=None) -> list[SiteCounts] | None:
    """読み込み済みデータから、サンプル × 修飾配列ごとの行数をまとめる

    cache を渡すと、前回と同じデータの途中結果を使い回す（読み込みが1件増えただけなら速い）。
    progress(done, total): 数える必要のあるデータの進み具合。cancel() が True なら None を返す
    （そこまで数えた分は cache に残る）。
    """
    cache = cache if cache is not None else SiteCache()
    by_target: dict[tuple, list[Dataset]] = {}
    for d in datasets:
        by_target.setdefault((d.experiment, d.sample, d.target), []).append(d)
    chosen = {key: _pick(items) for key, items in by_target.items()}

    # (実験, サンプル, 基本配列, 位置) -> その位置の修飾配列
    variants: dict[tuple, list[tuple[str, Dataset]]] = {}
    for (experiment, sample, target), d in chosen.items():
        site = parse_site(target)
        if site:
            sequence, kind, position = site
            variants.setdefault((experiment, sample, sequence, position), []).append((kind, d))

    groups = []
    for (experiment, sample, sequence, position), items in variants.items():
        unmod = chosen.get((experiment, sample, sequence))
        items = sorted(items, key=lambda kd: kd[1].target)
        key = (experiment, sample, sequence, position, min_q, unmod.key if unmod is not None else None,
               tuple((d.target, d.key) for _, d in items))
        groups.append((key, experiment, sample, sequence, position, items, unmod))

    # まだ数えていないデータは、使う位置をまとめて1回だけ読む
    needed: dict[tuple, tuple[Dataset, set]] = {}
    for key, *_, position, items, unmod in groups:
        if key in cache.sites:
            continue
        for d in [d for _, d in items] + ([unmod] if unmod is not None else []):
            needed.setdefault(d.key, (d, set()))[1].add(position)
    if progress is not None:
        progress(0, len(needed))
    jobs = [(cache.get(d, min_q), positions) for d, positions in needed.values()]
    with ThreadPoolExecutor(max_workers=READ_WORKERS) as pool:
        futures = [pool.submit(item.ensure, positions) for item, positions in jobs]
        for done, future in enumerate(as_completed(futures), 1):
            future.result()     # 読めなかったデータがあれば、ここで呼び出し元へ伝える
            if cancel is not None and cancel():
                for f in futures:
                    f.cancel()
                return None
            if progress is not None:
                progress(done, len(needed))

    sites, used = [], set()
    for key, experiment, sample, sequence, position, items, unmod in groups:
        used.add(key)
        if key not in cache.sites:
            cache.sites[key] = _count_sites(experiment, sample, sequence, position, items, unmod, min_q, cache)
        sites.extend(cache.sites[key])
    cache.keep_only(list(chosen.values()), used)
    return sorted(sites, key=lambda s: (s.experiment.casefold(), s.sample.casefold(), s.sequence, s.position, s.kind))


def _count_sites(experiment, sample, sequence, position, items, unmod, min_q, cache):
    """1サンプルの1基本配列・1位置について、その位置の修飾配列ごとの SiteCounts"""
    counted = [(kind, d, cache.get(d, min_q).at(position)) for kind, d in items]
    u = cache.get(unmod, min_q).at(position) if unmod is not None else \
        _Counted(0, np.array([], dtype=float), False, pd.Series(dtype=float), '')
    q_filtered = u.q_filtered or any(c.q_filtered for _, _, c in counted)

    parts = [c for c in (u.chunks, *(c.chunks for _, _, c in counted)) if len(c)]
    total_chunks = pd.concat(parts).groupby(level=0).sum() if parts else pd.Series(dtype=int)
    values = {sequence: u.values}
    for _, other, c in counted:
        values[other.target] = c.values
    sites = []
    for i, (kind, d, c) in enumerate(counted):
        others = sum(o.n for j, (_, _, o) in enumerate(counted) if j != i)
        chunks = pd.DataFrame({'mod': c.chunks, 'total': total_chunks}).fillna(0).astype(int)
        site = SiteCounts(experiment, sample, sequence, kind, position, d.target,
                          ref_base=u.base, mod_base=c.base,
                          n_mod=c.n, n_unmod=u.n, n_other=others, chunks=chunks,
                          has_unmod=unmod is not None, q_filtered=q_filtered)
        site.values = dict(values)
        if unmod is None:
            site.notes.append('未修飾配列が未読込')
        if others:
            site.notes.append(f'同じ位置の修飾配列 {len(counted) - 1} 件を分母に含む')
        if min_q > 0 and not q_filtered:
            site.notes.append('q値なし（Q で絞っていない）')
        sites.append(site)
    return sites


# ============= 率と区間 =============
def wilson(k, n, z=1.96):
    if n <= 0:
        return math.nan, math.nan
    p = k / n
    d = 1 + z * z / n
    center = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return max(center - half, 0.0), min(center + half, 1.0)


def chunk_bootstrap(chunks: pd.DataFrame, n_boot=N_BOOT, seed=0):
    """ファイル（#番号）単位で復元抽出したときの率の 2.5% / 97.5% 点"""
    chunks = chunks[chunks['total'] > 0]
    if len(chunks) < 2:
        return math.nan, math.nan
    mod, total = chunks['mod'].to_numpy(float), chunks['total'].to_numpy(float)
    idx = np.random.default_rng(seed).integers(0, len(chunks), size=(n_boot, len(chunks)))
    rates = mod[idx].sum(axis=1) / total[idx].sum(axis=1)
    lo, hi = np.percentile(rates, [2.5, 97.5])
    return float(lo), float(hi)


def raw_rate(site: SiteCounts, ci='chunk', n_boot=N_BOOT):
    """(率, 下限, 上限)。未修飾配列が無い・行が無いときは NaN"""
    if not site.has_unmod or site.total == 0:
        return math.nan, math.nan, math.nan
    rate = site.n_mod / site.total
    lo, hi = chunk_bootstrap(site.chunks, n_boot) if ci == 'chunk' else wilson(site.n_mod, site.total)
    return rate, lo, hi


def rescale(x, r0=0.0, r1=1.0):
    """0% = r0、100% = r1 として x を換算（r1 <= r0 なら NaN）"""
    span = r1 - r0
    return (x - r0) / span if span > 0 and not math.isnan(x) else math.nan


TABLE_COLUMNS = ['experiment', 'sample', 'sequence', 'site', 'position', 'kind', 'target',
                 'n_mod', 'n_unmod', 'n_other', 'total', 'chunks',
                 'raw_rate', 'raw_low', 'raw_high', 'r0', 'r1', 'rate', 'low', 'high', 'note']


def rate_table(sites: list[SiteCounts], method='raw', zero=None, full=None, ci='chunk',
               n_boot=N_BOOT) -> pd.DataFrame:
    """サンプル × 修飾ごとの率の表（率は 0〜1。補正後は範囲外もそのまま残す）

    zero / full: 0% / 100% 対照のサンプル (実験, サンプル)。method に応じて使う
    """
    raws = {id(s): raw_rate(s, ci, n_boot) for s in sites}
    controls = {}
    for role, key in (('zero', zero if method in ('zero', 'both') else None),
                      ('full', full if method == 'both' else None)):
        controls[role] = {s.site_key: raws[id(s)][0] for s in sites if key is not None and s.sample_key == key}

    rows = []
    for s in sites:
        rate, lo, hi = raws[id(s)]
        notes = list(s.notes)
        r0, r1 = 0.0, 1.0
        if method in ('zero', 'both'):
            r0 = controls['zero'].get(s.site_key, math.nan)
            if math.isnan(r0):
                notes.append('0%対照にこの修飾なし')
        if method == 'both':
            r1 = controls['full'].get(s.site_key, math.nan)
            if math.isnan(r1):
                notes.append('100%対照にこの修飾なし')
            elif not math.isnan(r0) and r1 <= r0:
                notes.append('100%対照の率が0%対照以下')
        if math.isnan(r0) or math.isnan(r1):
            out = (math.nan, math.nan, math.nan)
        else:
            out = tuple(rescale(x, r0, r1) for x in (rate, lo, hi))
        rows.append(dict(experiment=s.experiment, sample=s.sample, sequence=s.sequence, site=s.site_label,
                         position=s.position, kind=s.kind, target=s.target, n_mod=s.n_mod, n_unmod=s.n_unmod,
                         n_other=s.n_other, total=s.total, chunks=_chunk_count(s),
                         raw_rate=rate, raw_low=lo, raw_high=hi, r0=r0, r1=r1,
                         rate=out[0], low=out[1], high=out[2], note='、'.join(notes)))
    return pd.DataFrame(rows, columns=TABLE_COLUMNS)


def file_rate_table(sites, rates, sample_set, membership):
    """List file counts using the same site and control rates as rate_table."""
    rows = []
    for site, summary in zip(sites, rates.itertuples(index=False), strict=True):
        if site.sample_key not in sample_set:
            continue
        for file, n_mod, total in site.chunks.itertuples(name=None):
            if total <= 0:
                continue
            raw_rate = n_mod / total
            rows.append(dict(
                group_name=membership.get(site.sample_key, ''), experiment=site.experiment,
                sample=site.sample, file=file, sequence=site.sequence, site=site.site_label,
                position=site.position, kind=site.kind, target=site.target,
                n_mod=n_mod, total=total, raw_rate=raw_rate, r0=summary.r0, r1=summary.r1,
                rate=rescale(raw_rate, summary.r0, summary.r1), note=summary.note,
            ))
    table = pd.DataFrame(rows)
    if table.empty:
        return table
    return table.sort_values(['group_name', 'experiment', 'sample', 'file', 'target'])


# ============= 図 =============
GROUP_METHODS = {'サンプル修飾率の平均（各サンプルを同じ重み）': 'mean',
                 '行数を合算（修飾行の合計 / 全行の合計）': 'pooled'}


def validate_groups(groups, allow_overlap=False):
    """Membership uses (experiment, sample), so identical sample names stay distinct.

    allow_overlap: 登録だけなら同じサンプルを複数グループに入れてよい（評価で一緒に選ぶときは不可）。
    """
    result, seen = {}, set()
    for i, (name, members) in enumerate(groups):
        name = str(name).strip() or f'Group {chr(65 + i) if i < 26 else i + 1}'
        if not isinstance(members, (list, tuple)) or any(
                not isinstance(key, (list, tuple)) or len(key) != 2 or
                any(not isinstance(value, str) for value in key) for key in members):
            raise ValueError('所属には実験名・サンプル名の組を指定してください。')
        members = [tuple(key) for key in members]
        if name in result or not members or any(len(key) != 2 for key in members):
            raise ValueError('グループ名の重複・空の所属・不正なサンプル指定を確認してください。')
        if len(set(members)) != len(members) or (not allow_overlap and seen.intersection(members)):
            raise ValueError('同じサンプルを複数のグループに登録できません。')
        result[name] = members
        seen.update(members)
    if not result:
        raise ValueError('グループを1つ以上登録してください。')
    return result


def _chunk_count(site):
    """行のあるチャンク（ファイル）の数"""
    return int((site.chunks['total'].to_numpy() > 0).sum())


def _pooled_chunks(valid):
    """グループの各サンプルのチャンクを、出どころのサンプル名を添えて1つの表にする"""
    parts = [s.chunks for s in valid if len(s.chunks)]
    if not parts:
        return pd.DataFrame(columns=['mod', 'total'])
    name = parts[0].index.name or 'index'
    return pd.DataFrame({
        name: np.concatenate([c.index.to_numpy() for c in parts]),
        'mod': np.concatenate([c['mod'].to_numpy() for c in parts]),
        'total': np.concatenate([c['total'].to_numpy() for c in parts]),
        'source': np.repeat([sample_label(s.sample_key) for s in valid if len(s.chunks)], [len(c) for c in parts]),
    })


def group_rate_table(sites, groups, method='raw', zero=None, full=None, aggregation='mean',
                     n_boot=N_BOOT, seed=0):
    """Group estimates with source-sample bootstrap; fixed controls, incomplete pairs excluded.

    Returns (table, pooled SiteCounts for the value-distribution detail).
    """
    groups = validate_groups(groups.items())
    if aggregation not in ('mean', 'pooled'):
        raise ValueError('不明なグループ集計方法です。')
    if n_boot < 1:
        raise ValueError('ブートストラップの回数は1以上にしてください。')
    individual = rate_table(sites, method, zero=zero, full=full, ci='wilson')
    index = {(s.sample_key, s.site_key): s for s in sites}
    # 修飾位置ごとに引けるようにしておく（位置ごとに全サイト・全行を探すと数千位置で数十秒かかる）
    templates, controls, chunk_counts = {}, {}, {}
    for s, r0, r1, n_chunks in zip(sites, individual.r0, individual.r1, individual.chunks):
        templates.setdefault(s.site_key, s)
        controls.setdefault(s.site_key, []).append((s.sample_key, r0, r1))
        chunk_counts[id(s)] = int(n_chunks)
    keys = sorted(templates)
    rows, details = [], []
    for name, members in groups.items():
        for key in keys:
            found = [index[(member, key)] for member in members if (member, key) in index]
            valid = [s for s in found if s.has_unmod and s.total > 0]
            template = templates[key]
            valid_keys = {v.sample_key for v in valid}
            selected = [(r0, r1) for sample_key, r0, r1 in controls[key] if sample_key in valid_keys]
            notes = list(dict.fromkeys(note for s in valid for note in s.notes))
            if len(valid) != len(members):
                notes.append(f'有効サンプル {len(valid)}/{len(members)}（未読込・未修飾なし・行なしを除外）')
            if len(valid) < 2:
                notes.append('有効サンプル2未満：サンプル単位の95%区間を算出不可')
            r0, r1 = map(float, selected[0]) if selected else (math.nan, math.nan)
            mod_counts = np.array([s.n_mod for s in valid], dtype=float)
            totals = np.array([s.total for s in valid], dtype=float)
            raw = (float(np.mean(mod_counts / totals)) if aggregation == 'mean' else
                   float(mod_counts.sum() / totals.sum())) if valid else math.nan
            lo = hi = math.nan
            if len(valid) >= 2:
                # Batch resampling bounds memory even for large groups.
                rng = np.random.default_rng(seed)
                estimates = []
                for start in range(0, n_boot, 100):
                    draw = rng.integers(len(valid), size=(min(100, n_boot-start), len(valid)))
                    estimates.extend((mod_counts[draw] / totals[draw]).mean(axis=1) if aggregation == 'mean'
                                     else mod_counts[draw].sum(axis=1) / totals[draw].sum(axis=1))
                lo, hi = map(float, np.percentile(estimates, [2.5, 97.5]))
            if not np.isfinite(r0) or not np.isfinite(r1) or r1 <= r0:
                notes.append('対照なし・対照の範囲不正：補正率を算出不可')
            pooled = SiteCounts('グループ', name, *key, template.target,
                                ref_base=template.ref_base, mod_base=template.mod_base,
                                n_mod=sum(s.n_mod for s in valid), n_unmod=sum(s.n_unmod for s in valid),
                                n_other=sum(s.n_other for s in valid), has_unmod=bool(valid),
                                chunks=_pooled_chunks(valid))
            for target in {target for s in valid for target in s.values}:
                pooled.values[target] = np.concatenate([s.values[target] for s in valid if target in s.values])
            details.append(pooled)
            row = dict(experiment='グループ', sample=name, sequence=key[0], kind=key[1], position=key[2],
                       target=template.target, site=template.site_label, n_mod=pooled.n_mod,
                       n_unmod=pooled.n_unmod, n_other=pooled.n_other, total=pooled.total,
                       chunks=sum(chunk_counts[id(s)] for s in valid),
                       raw_rate=raw, raw_low=lo, raw_high=hi, r0=r0, r1=r1,
                       rate=rescale(raw, r0, r1), low=rescale(lo, r0, r1), high=rescale(hi, r0, r1),
                       note='、'.join(notes), group_name=name,
                       members='; '.join(sample_label(member) for member in members),
                       valid_members='; '.join(sample_label(s.sample_key) for s in valid),
                       n_samples=len(valid), n_members=len(members), aggregation=aggregation,
                       interval_method='sample_bootstrap', n_boot=n_boot,
                       control_uncertainty='not_included')
            rows.append(row)
    extra = ['group_name', 'members', 'valid_members', 'n_samples', 'n_members', 'aggregation',
             'interval_method', 'n_boot', 'control_uncertainty']
    return pd.DataFrame(rows, columns=TABLE_COLUMNS + extra), details


def bh_adjust(p):
    """Benjamini-Hochberg の q値（NaN はそのまま）"""
    p = np.asarray(p, dtype=float)
    q = np.full(p.shape, np.nan)
    ok = np.flatnonzero(~np.isnan(p))
    if len(ok):
        order = ok[np.argsort(p[ok])]
        ranked = p[order] * len(ok) / np.arange(1, len(ok) + 1)
        q[order] = np.minimum(np.minimum.accumulate(ranked[::-1])[::-1], 1.0)
    return q


def group_comparison_table(sites, groups, method='raw', zero=None, full=None) -> pd.DataFrame:
    """2グループの比較表。1行が1修飾部位。

    サンプルごとの修飾率（method に応じて補正したもの）を1データ点とし、Welch の t 検定と
    Mann-Whitney 検定の p値、t 検定の p値を BH 法で補正した q値を付ける。
    各サンプルの総数（修飾・未修飾・同じ位置のほかの修飾の行数）と修飾率も横に並べる。
    """
    from scipy import stats

    groups = validate_groups(groups.items())
    if len(groups) != 2:
        raise ValueError('比較するグループを2つ登録してください。')
    (first, a_members), (second, b_members) = groups.items()
    members = a_members + b_members
    member_set = set(members)
    needed = member_set | {zero, full}
    rates = rate_table([s for s in sites if s.sample_key in needed], method, zero=zero, full=full, ci='wilson')
    rates = rates[[key in member_set for key in zip(rates['experiment'], rates['sample'])]]
    if rates.empty:
        return pd.DataFrame()
    rates = rates.assign(label=[sample_label(k) for k in zip(rates['experiment'], rates['sample'])])
    index = ['sequence', 'target', 'site', 'kind', 'position']
    labels = [sample_label(k) for k in members]
    total = rates.pivot_table(index=index, columns='label', values='total', aggfunc='first').reindex(columns=labels)
    rate = rates.pivot_table(index=index, columns='label', values='rate', aggfunc='first',
                             dropna=False).reindex(index=total.index, columns=labels)

    out = pd.DataFrame(index=total.index)
    for name, keys in ((first, a_members), (second, b_members)):
        cols = [sample_label(k) for k in keys]
        out[f'{name}_最小総数'] = total[cols].min(axis=1)
    for name, keys in ((first, a_members), (second, b_members)):
        cols = [sample_label(k) for k in keys]
        out[f'{name}_有効サンプル数'] = rate[cols].notna().sum(axis=1)
        out[f'{name}_修飾率平均(%)'] = rate[cols].mean(axis=1) * 100
        out[f'{name}_修飾率SD(%)'] = rate[cols].std(axis=1) * 100
    out[f'差 {second}−{first}(%)'] = out[f'{second}_修飾率平均(%)'] - out[f'{first}_修飾率平均(%)']
    a_cols, b_cols = [sample_label(k) for k in a_members], [sample_label(k) for k in b_members]
    p_t, p_u = [], []
    for _, row in rate.iterrows():
        a, b = row[a_cols].dropna().to_numpy(float), row[b_cols].dropna().to_numpy(float)
        if len(a) >= 2 and len(b) >= 2:
            p_t.append(float(stats.ttest_ind(a, b, equal_var=False).pvalue))
            p_u.append(float(stats.mannwhitneyu(a, b, alternative='two-sided').pvalue))
        else:
            p_t.append(math.nan)
            p_u.append(math.nan)
    out['p (Welch t)'] = p_t
    out['p (Mann-Whitney)'] = p_u
    out['q (BH, Welch t)'] = bh_adjust(p_t)
    out = out.join(total.add_prefix('総数_')).join(rate.mul(100).add_prefix('修飾率(%)_'))
    out = out.reset_index().rename(columns={'sequence': '配列', 'site': '修飾部位', 'kind': '種類',
                                            'position': '位置'})
    return out.sort_values(['p (Welch t)', '配列', '位置'], na_position='last', kind='stable').reset_index(drop=True)


def plot_rates(table: pd.DataFrame, figure, method='raw', detail: SiteCounts | None = None):
    """上: 修飾ごとに、サンプルを色分けした棒（エラーバー＝信頼区間）。
    下: detail（表で選んだ行）の修飾位置での値の分布（未修飾配列と修飾配列を重ねる）"""
    figure.clear()
    if detail is not None:
        grid = figure.add_gridspec(2, 1, height_ratios=(3, 2), hspace=0.45)
        ax, ax2 = figure.add_subplot(grid[0]), figure.add_subplot(grid[1])
    else:
        ax, ax2 = figure.add_subplot(111), None

    sites = list(dict.fromkeys(zip(table['sequence'], table['site'], table['target'])))
    samples = list(dict.fromkeys(zip(table['experiment'], table['sample'])))
    width = 0.8 / max(len(samples), 1)
    for j, key in enumerate(samples):
        part = table[(table['experiment'] == key[0]) & (table['sample'] == key[1])]
        xs, ys, err_lo, err_hi, labels = [], [], [], [], []
        for _, row in part.iterrows():
            i = sites.index((row['sequence'], row['site'], row['target']))
            y = row['rate'] * 100
            xs.append(i - 0.4 + width * (j + 0.5))
            ys.append(y)
            err_lo.append(max(y - row['low'] * 100, 0) if np.isfinite(row['low']) else 0)
            err_hi.append(max(row['high'] * 100 - y, 0) if np.isfinite(row['high']) else 0)
            labels.append(f'{row["n_mod"]}/{row["total"]}')
        color = DATASET_COLORS[j % len(DATASET_COLORS)]
        bars = ax.bar(xs, np.nan_to_num(ys), width * 0.92, color=color, label=sample_label(key),
                      yerr=[err_lo, err_hi], capsize=3, error_kw=dict(ecolor='#333333', lw=0.9))
        if len(samples) * len(sites) <= 24:
            for bar, text, y in zip(bars, labels, ys):
                ax.annotate('n/a' if not np.isfinite(y) else text, (bar.get_x() + bar.get_width() / 2, 0),
                            xytext=(0, 3), textcoords='offset points', ha='center', va='bottom',
                            fontsize=7, color='white' if np.isfinite(y) and y > 8 else '#555555', rotation=90)
    ax.set_xticks(range(len(sites)))
    ax.set_xticklabels([f'{seq}\n{site}' for seq, site, _ in sites], fontsize=8)
    ax.axhline(0, color='#555555', lw=0.8)
    if method == 'both':
        ax.axhline(100, color='#555555', lw=0.8, ls='--')
    ax.set_ylabel('修飾率 (%)')
    title = {'raw': '修飾率（補正なし）', 'zero': '修飾率（0% 対照で補正）', 'both': '修飾率（0%・100% 対照で換算）'}
    grouped = 'aggregation' in table.columns
    description = ('サンプル率の平均' if table['aggregation'].iloc[0] == 'mean' else '行数を合算') if grouped else ''
    suffix = f'グループ別・{description} / 95%区間: サンプル単位（対照の不確実性は含まず）' if grouped else ''
    ax.set_title(f'{title[method]}　棒の中: 修飾 / 全行数（合計・補正前）\n{suffix}', fontsize=10)
    if samples:
        ax.legend(fontsize=8, loc='upper left', bbox_to_anchor=(1.0, 1.0), frameon=False)
    ax.grid(axis='y', alpha=0.3)

    if ax2 is not None:
        _plot_site_values(ax2, detail)
    figure.subplots_adjust(left=0.07, right=0.82, top=0.93, bottom=0.08)
    return figure


def _plot_site_values(ax, site: SiteCounts):
    series = [(name, v) for name, v in site.values.items() if len(v)]
    if not series:
        ax.text(0.5, 0.5, 'この位置に値がありません', ha='center', va='center', transform=ax.transAxes)
        return
    allv = np.concatenate([v for _, v in series])
    edges = np.linspace(np.floor(allv.min() * 20) / 20, np.ceil(allv.max() * 20) / 20 + 0.05, 60)
    for k, (name, v) in enumerate(series):
        color = UNMODIFIED_COLOR if name == site.sequence else DATASET_COLORS[(k + 1) % len(DATASET_COLORS)]
        base = '未修飾' if name == site.sequence else '修飾'
        ax.hist(v, bins=edges, color=color, alpha=0.65, label=f'{base}: {name}（{len(v):,} 行）')
    ax.set_xlabel(f'{VALUE}（MS_IDX {site.position} の値）')
    ax.set_ylabel('行数')
    ax.set_title(f'{site.experiment} / {site.sample}　{site.sequence} {site.site_label} の値の分布', fontsize=10)
    ax.legend(fontsize=8, loc='upper center', frameon=False)
    ax.grid(alpha=0.3)
