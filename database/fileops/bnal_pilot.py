"""Read completed BNAL results and publish a verified copy in a separate test directory."""

from collections import defaultdict
from dataclasses import dataclass, replace
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time

from shared.rack_store import measurement_key


MANIFEST = 'bnal_pilot_manifest.json'
LOCK = '.bnal_pilot_copy.lock'
CHUNK = 1 << 20
COPY_RATE = 8 << 20


class PilotCancelled(Exception):
    pass


class Incomplete(ValueError):
    pass


@dataclass(frozen=True)
class PilotFile:
    source: Path
    destination: Path
    size: int
    mtime_ns: int
    anal_source: Path
    anal_state: tuple[int, int]
    existing: bool = False


@dataclass(frozen=True)
class PilotTarget:
    project: str
    sample: str
    target: str
    source_root: str
    status: str
    detail: str
    files: tuple[PilotFile, ...] = ()

    @property
    def size(self):
        return sum(item.size for item in self.files if not item.existing)


@dataclass(frozen=True)
class PilotPlan:
    destination: Path
    targets: tuple[PilotTarget, ...]
    protected_roots: tuple[Path, ...]

    @property
    def ready(self):
        return sum(row.status in ('ready', 'existing') for row in self.targets)

    @property
    def files(self):
        return sum(not item.existing for row in self.targets if row.status == 'ready' for item in row.files)

    @property
    def bytes(self):
        return sum(row.size for row in self.targets if row.status == 'ready')


@dataclass(frozen=True)
class PilotCopyResult:
    copied: int
    skipped: int
    errors: tuple[str, ...]
    cancelled: bool


def _check_cancel(cancelled):
    if cancelled():
        raise PilotCancelled()


def _pace(started, size, cancelled):
    delay = started + size / COPY_RATE - time.monotonic()
    while delay > 0:
        _check_cancel(cancelled)
        time.sleep(min(delay, 0.1))
        delay = started + size / COPY_RATE - time.monotonic()


def _component(value):
    if (not isinstance(value, str) or not value or value in ('.', '..') or value.endswith((' ', '.'))
            or re.search(r'[<>:"/\\|?*\x00-\x1f]', value)
            or re.match(r'(?i)^(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\.|$)', value)):
        raise ValueError(f'フォルダ名またはファイル名を確認してください（{value!r}）。')
    return value


def _local_path(path):
    path = os.path.abspath(path)
    if os.name != 'nt' or len(path) < 248 or path.startswith('\\\\?\\'):
        return path
    return '\\\\?\\UNC\\' + path[2:] if path.startswith('\\\\') else '\\\\?\\' + path


def _t_folder(root, project, sample):
    return root / project / sample / f'{sample}_10k_Sample' / 'T'


def _b_folder(root, key):
    project, sample, target = key
    return _t_folder(root, project, sample) / f'BNAL@{target}'


def _validate_destination(path, protected_roots):
    root = Path(path).resolve(strict=True)
    if not root.is_dir():
        raise ValueError('テスト用の既存フォルダを指定してください。')
    for protected in protected_roots:
        if root.is_relative_to(protected) or protected.is_relative_to(root):
            raise ValueError(f'解析中の共有と重ならないテスト用フォルダを指定してください（{protected}）。')
    return root


def _test_folder(root, folder, *, create=False):
    """Reject redirects while walking the destination, before creating children."""
    path = root
    for part in folder.relative_to(root).parts:
        path = path / part
        fs_path = _local_path(path)
        if not os.path.lexists(fs_path):
            if not create:
                break
            os.mkdir(fs_path)
        if not path.resolve(strict=True).is_relative_to(root) or not os.path.isdir(fs_path):
            raise ValueError(f'テスト用フォルダの保存先を確認してください（{path}）。')
    return folder


def _files(path, prefix, cancelled, *, optional=False):
    files = {}
    try:
        stream = os.scandir(_local_path(path))
    except FileNotFoundError:
        if optional:
            return files
        raise
    with stream:
        for item in stream:
            _check_cancel(cancelled)
            if not item.name.startswith(prefix) or not item.name.lower().endswith('.tdms'):
                continue
            if not item.is_file(follow_symlinks=False):
                raise ValueError(f'TDMSの項目を確認してください（{item.name}）。')
            key = measurement_key(item.name)
            if key in files:
                raise ValueError(f'同じ測定番号のファイルが複数あります（{item.name}）。')
            files[key] = path / _component(item.name)
    return files


def _anal_files(t, cancelled):
    direct = _files(t / 'ANAL', 'A@@', cancelled)
    stocked = _files(t / 'ANAL' / 'stocked', 'A@@', cancelled, optional=True)
    if direct.keys() & stocked.keys():
        raise ValueError('ANAL直下とstockedに同じ測定番号があります。')
    return {**direct, **stocked}


def _table(tdms, name):
    return tuple(sorted((ch.name, tuple(str(v) for v in ch[:])) for ch in tdms[name].channels()))


def _state(path):
    status = os.stat(_local_path(path), follow_symlinks=False)
    return status.st_size, status.st_mtime_ns


def _open_tdms(path):
    try:
        from nptdms import TdmsFile
    except ImportError as exc:
        raise RuntimeError('TDMSの検証に必要なnpTDMSを読み込めません。') from exc
    return TdmsFile.open(_local_path(path))


def _anal_signature(path):
    with _open_tdms(path) as source:
        if source.file_status.incomplete_final_segment or not len(source['Data']['Ch1']):
            raise ValueError(f'ANALのTDMSを最後まで確認できません（{path.name}）。')
        return _table(source, 'AC Table'), _table(source, 'AR Table')


def _result_signature(path, target, anal_signature):
    with _open_tdms(path) as output:
        if output.file_status.incomplete_final_segment:
            raise ValueError(f'BNALのTDMSを最後まで確認できません（{path.name}）。')
        for group in ('BR Table', 'LAP Table'):
            if group not in output:
                raise ValueError(f'必要なBNALテーブルがありません（{path.name}、{group}）。')
        if (_table(output, 'AC Table'), _table(output, 'AR Table')) != anal_signature:
            raise ValueError(f'BNALとANALの記録が一致しません（{path.name}）。')
        condition = _table(output, 'BC Table')
        values = dict(condition)
        if values.get('Sample name') != (target,) or not any(values.get('Sample Sequence', ())):
            raise ValueError(f'BNALのtarget・配列を確認できません（{path.name}）。')
        return condition


def _hash(path, cancelled, *, limit_rate=False):
    digest = hashlib.sha256()
    with open(_local_path(path), 'rb') as stream:
        started = time.monotonic()
        while block := stream.read(CHUNK):
            _check_cancel(cancelled)
            digest.update(block)
            if limit_rate:
                _pace(started, len(block), cancelled)
            started = time.monotonic()
    return digest.digest()


def _cohort(root, key, anal, anal_signatures, cancelled):
    outputs = _files(_b_folder(root, key), 'B@@', cancelled, optional=True)
    if not anal or not anal.keys() <= outputs.keys():
        raise Incomplete(f'BNALがそろっていません（不足 {len(anal.keys() - outputs.keys())}件）。')
    if outputs.keys() != anal.keys():
        raise ValueError('ANALにない測定番号のB@@があります。')
    conditions, signatures, files = set(), {}, {}
    for number, output in sorted(outputs.items(), key=lambda item: item[1].name):
        _check_cancel(cancelled)
        source = anal[number]
        a_stamp = re.match(r'A@@(\d{4}_\d{4}_\d{4})', source.name)
        b_stamp = re.match(r'B@@(\d{4}_\d{4}_\d{4})', output.name)
        if a_stamp and b_stamp and b_stamp[1] < a_stamp[1]:
            raise ValueError(f'BNALの作成時刻がANALより前です（{output.name}）。')
        before = _state(output)
        if source not in anal_signatures:
            anal_before = _state(source)
            signature = _anal_signature(source)
            if anal_before != _state(source):
                raise ValueError(f'確認中にANALが更新されました（{source.name}）。')
            anal_signatures[source] = anal_before, signature
        anal_state, signature = anal_signatures[source]
        conditions.add(_result_signature(output, key[2], signature))
        if before != _state(output):
            raise ValueError(f'確認中にBNALが更新されました（{output.name}）。')
        signatures[number] = (source.name, signature)
        files[number] = (output, *before, source, anal_state)
    if len(conditions) != 1:
        raise ValueError('同じtargetに複数の解析条件があります。')
    return signatures, conditions.pop(), files


def _preview_target(key, roots, known_anal_counts, destination, caches, cancelled):
    anal_cache, signatures = caches
    good, issues, expected = [], [], set()
    for root in sorted(roots, key=str.casefold):
        _check_cancel(cancelled)
        t = _t_folder(Path(root), *key[:2])
        try:
            if t not in anal_cache:
                anal_cache[t] = _anal_files(t, cancelled)
            anal = anal_cache[t]
            expected.update(anal)
            cohort = _cohort(Path(root), key, anal, signatures, cancelled)
            good.append((root, cohort))
        except Incomplete as exc:
            issues.append(('incomplete', f'{root}: {exc}'))
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
            issues.append(('conflict', f'{root}: {exc}'))
    if not good:
        status = 'conflict' if any(s == 'conflict' for s, _ in issues) else 'incomplete'
        return PilotTarget(*key, '', status, ' / '.join(msg for _, msg in issues) or 'BNALの記録がありません。')

    root, (inputs, conditions, files) = good[0]
    try:
        if any(status == 'conflict' for status, _ in issues):
            raise ValueError(' / '.join(msg for status, msg in issues if status == 'conflict'))
        if inputs.keys() != expected or len(inputs) < max(known_anal_counts, default=0):
            raise ValueError('共有間で解析対象の測定番号・件数が一致しません。')
        if any((other_inputs, other_conditions) != (inputs, conditions)
               for _, (other_inputs, other_conditions, _) in good[1:]):
            raise ValueError('複数の共有で完了しています。ANALの世代またはBNALの解析条件が異なります。')
        folder = _test_folder(destination, _b_folder(destination, key))
        existing = _files(folder, 'B@@', cancelled, optional=True)
        if existing.keys() - files.keys():
            raise ValueError('テスト用フォルダに計画外のB@@があります。')
        items = []
        for number, (source, size, mtime, anal, anal_state) in files.items():
            match = existing.get(number)
            if match and (match.name != source.name or _hash(match, cancelled) != _hash(source, cancelled)):
                raise ValueError(f'テスト用フォルダに同じ測定番号の異なるB@@があります（{match.name}）。')
            items.append(PilotFile(source, folder / source.name, size, mtime, anal, anal_state,
                                   existing=match is not None))
    except (OSError, ValueError) as exc:
        return PilotTarget(*key, root, 'conflict', str(exc))
    count = sum(not item.existing for item in items)
    return PilotTarget(*key, root, 'ready' if count else 'existing',
                       f'コピー {count}件・検証済みの既存 {len(items) - count}件', tuple(items))


def _load_manifest(destination):
    path = destination / MANIFEST
    if not os.path.lexists(_local_path(path)):
        return {}
    if path.is_symlink() or not path.resolve(strict=True).is_relative_to(destination):
        raise ValueError('テスト用一覧の保存先を確認してください。')
    try:
        with open(_local_path(path), encoding='utf-8') as stream:
            data = json.load(stream)
        if type(data['version']) is not int or data['version'] != 1 or not isinstance(data['targets'], list):
            raise ValueError()
        rows = {}
        for entry in data['targets']:
            key = tuple(_component(entry[field]).casefold() for field in ('project', 'sample', 'target'))
            names = entry['files']
            if (key in rows or not isinstance(names, list) or not names
                    or type(entry['tdms']) is not int or entry['tdms'] != len(names)
                    or any(not _component(name).startswith('B@@') or not name.lower().endswith('.tdms')
                           for name in names)
                    or len({measurement_key(name) for name in names}) != len(names)):
                raise ValueError()
            rows[key] = entry
        return rows
    except (ValueError, TypeError, KeyError) as exc:
        raise ValueError('既存のテスト用一覧の形式を確認してください。') from exc


def preview_pilot(rows, destination, protected_roots=(), *, whole_sample=False, saved_complete_only=False,
                  cancelled=lambda: False, progress=lambda message: None):
    """Build a read-only plan for completed target folders in the supplied progress rows."""
    rows = tuple(rows)
    roots = {str(row['root']) for row in rows if row.get('root')}
    protected = {Path(os.path.abspath(root)) for root in {*protected_roots, *roots} if root}
    # Path.resolve catches local junctions and aliases of the actual sources. Do
    # not probe other configured UNC shares just to decide where to write.
    for root in [*map(Path, roots), *(p for p in protected if not str(p).startswith('\\\\'))]:
        _check_cancel(cancelled)
        try:
            protected.add(root.resolve(strict=True))
        except OSError:
            pass
    protected = tuple(protected)
    destination = _validate_destination(destination, protected)
    _load_manifest(destination)
    groups = defaultdict(set)
    counts = defaultdict(list)
    saved_complete = set()
    for row in rows:
        key = tuple(_component(row[key]) for key in ('experiment', 'sample', 'target'))
        groups[key]
        if row.get('root'):
            groups[key].add(str(row['root']))
        if row.get('anal_tdms') is not None:
            counts[key[:2]].append(row['anal_tdms'])
        if row.get('anal_tdms') and row.get('bnal_tdms') == row['anal_tdms']:
            saved_complete.add(key)
    if len({tuple(part.casefold() for part in key) for key in groups}) != len(groups):
        raise ValueError('大文字・小文字だけが異なる保存先があります。')
    incomplete_samples = {key[:2] for key in groups if key not in saved_complete} if whole_sample else set()

    targets = []
    caches = ({}, {})
    for index, (key, options) in enumerate(groups.items(), 1):
        _check_cancel(cancelled)
        if saved_complete_only and (key not in saved_complete or key[:2] in incomplete_samples):
            targets.append(PilotTarget(*key, '', 'incomplete', '保存済みDBで完了が確認されていません。'))
            continue
        progress(f'{index}/{len(groups)}  {"/".join(key)}')
        targets.append(_preview_target(key, options, counts[key[:2]], destination, caches, cancelled))
    if whole_sample:
        held = {(row.project, row.sample) for row in targets if row.status in ('incomplete', 'conflict')}
        targets = [replace(row, status='incomplete', detail='同じサンプルに未完了・要確認のtargetがあります。', files=())
                   if (row.project, row.sample) in held and row.status in ('ready', 'existing') else row
                   for row in targets]
    return PilotPlan(destination, tuple(targets), protected)


def _publish_file(item, cancelled):
    before = (item.size, item.mtime_ns)
    if before != _state(item.source):
        raise ValueError(f'コピー元が更新されました（{item.source.name}）。')
    if _state(item.anal_source) != item.anal_state:
        raise ValueError(f'ANALが更新されました（{item.anal_source.name}）。')
    destination = _local_path(item.destination)
    if os.path.lexists(destination):
        if (not os.path.islink(destination) and _hash(item.source, cancelled, limit_rate=True)
                == _hash(item.destination, cancelled, limit_rate=True)
                and _state(item.source) == before):
            return False
        raise ValueError(f'コピー先に異なる同名ファイルがあります（{item.destination.name}）。')

    digest = hashlib.sha256()
    fd, temp = tempfile.mkstemp(prefix='.bnal-', suffix='.part', dir=_local_path(item.destination.parent))
    try:
        with os.fdopen(fd, 'wb') as target, open(_local_path(item.source), 'rb') as source:
            while block := source.read(CHUNK):
                started = time.monotonic()
                _check_cancel(cancelled)
                digest.update(block)
                target.write(block)
                _pace(started, len(block), cancelled)
            target.flush()
            os.fsync(target.fileno())
        if _state(item.source) != before or os.stat(temp).st_size != item.size:
            raise ValueError(f'コピー中に元のB@@が更新されました（{item.source.name}）。')
        if _hash(temp, cancelled, limit_rate=True) != digest.digest():
            raise ValueError(f'コピーしたB@@の内容が一致しません（{item.source.name}）。')
        _check_cancel(cancelled)
        # Windows rename is atomic and fails if the destination exists.
        if os.name == 'nt':
            os.rename(temp, destination)
        else:
            os.link(temp, destination)
        return True
    finally:
        if os.path.lexists(temp):
            os.unlink(temp)


def _save_manifest(destination, entries):
    fd, temp = tempfile.mkstemp(prefix='.bnal-manifest-', suffix='.part', dir=_local_path(destination))
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(dict(version=1, targets=list(entries.values())), stream, ensure_ascii=False, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, _local_path(destination / MANIFEST))
    finally:
        if os.path.lexists(temp):
            os.unlink(temp)


def copy_pilot(plan, *, cancelled=lambda: False, progress=lambda message: None):
    """Copy targets serially and list only completely verified targets in the manifest."""
    destination = _validate_destination(plan.destination, plan.protected_roots)
    if destination != plan.destination:
        raise ValueError('テスト用フォルダが変更されました。コピー予定を確認し直してください。')
    if not plan.ready or cancelled():
        return PilotCopyResult(0, 0, (), cancelled())

    lock_path = _local_path(destination / LOCK)
    try:
        lock = open(lock_path, 'x')
    except FileExistsError as exc:
        raise ValueError('同じテスト用フォルダのコピーが実行中です。') from exc
    copied = skipped = 0
    errors = []
    stopped = False
    try:
        with lock:
            lock.write(f'{os.getpid()}\n')
        prior = _load_manifest(destination)
        entries = dict(prior)
        for row in plan.targets:
            if row.status not in ('ready', 'existing'):
                continue
            key = row.project, row.sample, row.target
            try:
                _check_cancel(cancelled)
                folder = _test_folder(destination, _b_folder(destination, key), create=True)
                names = {item.destination.name for item in row.files}
                if any(path.name not in names for path in _files(folder, 'B@@', cancelled).values()):
                    raise ValueError('テスト用フォルダに計画外のB@@があります。')
                for index, item in enumerate(row.files, 1):
                    _check_cancel(cancelled)
                    progress(f'{"/".join(key)}  {index}/{len(row.files)}  {item.source.name}')
                    if _publish_file(item, cancelled):
                        copied += 1
                    else:
                        skipped += 1
                actual = {path.name for path in _files(folder, 'B@@', cancelled).values()}
                if actual != names:
                    raise ValueError('コピー先のファイルを確認できませんでした。')
                if any(_state(item.anal_source) != item.anal_state for item in row.files):
                    raise ValueError('コピー中にANALが更新されました。')
                entries[tuple(part.casefold() for part in key)] = dict(
                    project=row.project, sample=row.sample, target=row.target, tdms=len(names), files=sorted(names))
            except PilotCancelled:
                stopped = True
                break
            except (OSError, ValueError) as exc:
                errors.append(f'{"/".join(key)}: {exc}')
        if entries != prior:
            _save_manifest(destination, entries)
    finally:
        os.unlink(lock_path)
    return PilotCopyResult(copied, skipped, tuple(errors), stopped)
