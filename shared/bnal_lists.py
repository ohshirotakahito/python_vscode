"""BNAL の target リスト（SEQlist）とコンダクタンス値の表（BC）の読み込み（Analyzer・実験ファイルDB で共通）。

どちらも machinedb にフォルダ分けせずに置かれている（LabVIEW と同じ）。SEQlist は明示した分類を優先し、未指定なら中身で判定する:
    SEQlist: アミノ酸にしかない文字（D E I K L P Q V）を使う配列が過半数なら Peptide、それ以外は Nucleotide
    BC     : アミノ酸の3文字名（Ala など）が10個以上あれば Amino acid、それ以外は Base
"""
import csv
import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile

from shared import machinedb

SEQ_KINDS = {'Nucleotide': 'Base', 'Peptide': 'Amino acid'}  # SEQlist の種類 -> 一緒に使う BC の種類
ANALYSIS_KINDS = (*SEQ_KINDS, 'Glycans', 'Polymer')
KIND_LABELS = {'Nucleotide': '核酸', 'Peptide': 'アミノ酸'}
AMINO_ONLY = set('DEIKLPQV')  # letters no nucleobase BC table uses
AMINO_NAMES = {'Ala', 'Val', 'Leu', 'Ile', 'Met', 'Phe', 'Trp', 'Tyr', 'Lys', 'Arg', 'His', 'Asp', 'Glu',
               'Ser', 'Thr', 'Asn', 'Gln', 'Cys', 'Gly', 'Pro'}


def decode(path):
    data = Path(path).read_bytes()
    for enc in ('utf-8-sig', 'cp932'):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode('cp932', errors='replace')


def read_targets(path):
    """SEQlist csv (no header): name, sequence[, length, ...] -> [(name, sequence)] in file order."""
    out, seen = [], set()
    for row in csv.reader(decode(path).splitlines()):
        if len(row) < 2:
            continue
        name, seq = row[0].strip(), re.sub(r'\s', '', row[1]).upper()
        if name and seq and re.fullmatch(r'[A-Z]+', seq) and name not in seen:
            seen.add(name)
            out.append((name, seq))
    return out


def read_bc(path):
    """BC csv: index, letter, name, colour, relative level, STD, ... -> [(letter, name, level, std)]."""
    out = []
    for row in csv.reader(decode(path).splitlines()):
        if len(row) < 5 or not row[1].strip():
            continue
        try:
            level = float(row[4])
        except ValueError:
            continue  # letters without a level are not usable
        try:
            std = float(row[5])
        except (IndexError, ValueError):
            std = 2.0
        out.append((row[1].strip(), row[2].strip(), level, std))
    return out


def is_amino(bc):
    return sum(name in AMINO_NAMES for _, name, *_ in bc) >= 10


def seq_kind(targets):
    """'Peptide' when most sequences use a letter that only amino acids have, else 'Nucleotide'."""
    peptide = sum(bool(set(s) & AMINO_ONLY) for _, s in targets)
    return 'Peptide' if targets and peptide * 2 > len(targets) else 'Nucleotide'


def bc_kind(bc):
    return 'Amino acid' if is_amino(bc) else 'Base'


def kind_path(path):
    return Path(path).with_suffix('.csv.kind')


def valid_seq_kind(kind):
    return bool(kind and kind == kind.strip() and re.fullmatch(r'[^/\\\x00-\x1f\x7f]+', kind))


def set_list_kind(path, kind):
    """Save the explicit group beside the CSV so all clients see the same group."""
    if not valid_seq_kind(kind):
        raise ValueError(kind)
    destination = kind_path(path)
    f = NamedTemporaryFile(mode='w', encoding='utf-8', dir=destination.parent, delete=False)
    temporary = Path(f.name)
    try:
        with f:
            f.write(kind + '\n')
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


set_seq_kind = set_list_kind


def explicit_kind(path):
    try:
        kind = kind_path(path).read_text(encoding='utf-8').strip()
    except (FileNotFoundError, UnicodeDecodeError):
        return None
    return kind if valid_seq_kind(kind) else None


def seq_file_kind(path, *, include_custom=False):
    kind = explicit_kind(path)
    if kind in SEQ_KINDS or (include_custom and kind):
        return kind
    return seq_kind(read_targets(path))


def _files(folder, kind_of):
    out = {}
    for path in sorted(Path(folder).glob('*.csv'), key=lambda p: p.name.casefold()):
        try:
            out[path.name] = kind_of(path)
        except (OSError, ValueError):
            out[path.name] = None  # unreadable: listed as unknown, never silently dropped
    return out


def seq_files(folder=None, kind=None, *, include_custom=False):
    """Map CSV names to types, or to list categories when include_custom is set."""
    files = _files(folder or machinedb.SEQLIST, lambda p: seq_file_kind(p, include_custom=include_custom))
    return {n: k for n, k in files.items() if kind is None or k == kind}


def bc_files(folder=None, seq_kind_name=None):
    """List BC files, filtered by the corresponding analysis category when supplied."""
    def category(path):
        explicit = explicit_kind(path)
        if explicit:
            return SEQ_KINDS.get(explicit, explicit)
        return bc_kind(read_bc(path))

    files = _files(folder or machinedb.BC, category)
    want = SEQ_KINDS.get(seq_kind_name, seq_kind_name)
    return {n: k for n, k in files.items() if want is None or k == want}
