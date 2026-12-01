"""BNAL@<target> の重複 B@@ の整理: 同じ #番号の B@@ が 2 つ以上あるとき、新しいものを残し、ほかを削除候補へ移す。

削除候補は同じフォルダの BNAL@<target>/.整理履歴/<日時>_dup_b_<id>/ へ移す（同じ共有内の名前変更。記録は
database/file_logs/bnal_logs。シグナル解析の「整理の履歴…」から元に戻せる）。保管期間（RETENTION_DAYS）を過ぎた
.整理履歴 のまとまりは purge() で本当に削除する（自動では消さない。画面で確認してから）。

判定（plan_folder）:
  - B@@ の名前は作った日時で始まるので、同じ #番号では名前の新しいものを残す。
  - 0 バイトの B@@ は残す候補にしない（新しい方が空なら、空でない中で新しいものを残す）。
  - 残すものが同じ #番号のほかより極端に小さい（途中で切れた可能性）ときは、その #番号は動かさず要確認にする。
  - ANAL に 2 世代が混ざっている共有では、B@@ の重複は A@@ ごとの正当な結果なので、呼び出し側で除外する。
"""
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
import shutil
import uuid

from shared import file_moves
from shared.rack_store import measurement_key

HISTORY = '.整理履歴'
KIND = 'dup_b'
RETENTION_DAYS = 30
SMALL = 0.5          # 残す B@@ が同じ番号の最大の B@@ のこの割合より小さければ要確認
BATCH = re.compile(r'^(\d{8}_\d{6})_')


def _b_files(folder):
    """[(path, size, mtime_ns)] of the B@@ .tdms directly in BNAL@<target>."""
    out = []
    with os.scandir(folder) as it:
        for e in it:
            if e.is_file() and e.name.upper().startswith('B@@') and e.name.lower().endswith('.tdms'):
                st = e.stat()
                out.append((Path(e.path), st.st_size, st.st_mtime_ns))
    return out


def plan_folder(folder, now=None):
    """Survey one BNAL@ folder (changes nothing).

    Returns dict(folder, files, numbers, keep, candidates=[(path, size, mtime_ns)], review=[(number, reason)],
    plan) where plan is the file_moves plan that moves the candidates (None when there are none)."""
    folder = Path(folder)
    files = _b_files(folder)
    groups = {}
    for item in files:
        groups.setdefault(measurement_key(item[0].name), []).append(item)
    candidates, review, keep = [], [], 0
    for number, items in groups.items():
        if len(items) < 2:
            keep += 1
            continue
        items.sort(key=lambda item: item[0].name)   # names start with the time the B@@ was made
        filled = [item for item in items if item[1]]
        kept = filled[-1] if filled else items[-1]
        largest = max(item[1] for item in items)
        if kept[1] < largest * SMALL:
            review.append((number, f'残す新しい B@@ が小さい（{kept[1]:,} / 最大 {largest:,} バイト）'))
            keep += len(items)
            continue
        keep += 1
        candidates += [item for item in items if item is not kept]
    return dict(folder=str(folder), files=len(files), numbers=len(groups), keep=keep, candidates=candidates,
                review=review, plan=_move_plan(folder, candidates, now) if candidates else None)


def _move_plan(folder, candidates, now=None):
    batch = folder / HISTORY / f"{(now or datetime.now()):%Y%m%d_%H%M%S}_{KIND}_{uuid.uuid4().hex[:8]}"
    operations = []
    for path, size, mtime in candidates:
        operations.append(dict(source=str(path), target=str(batch / path.name), size=size, modified_ns=mtime,
                               status='予定'))
        index = Path(str(path) + '_index')
        if index.is_file():
            st = index.stat()
            operations.append(dict(source=str(index), target=str(batch / index.name), size=st.st_size,
                                   modified_ns=st.st_mtime_ns, status='予定'))
        results = file_moves.result_folder(path)   # B@@<stamp>@<name>: moves with its .tdms
        if results is not None:
            operations.append(dict(source=str(results), target=str(batch / results.name), size=0,
                                   modified_ns=results.stat().st_mtime_ns, dir=True, status='予定'))
    return dict(folder=str(folder), action='delete', kind=KIND, suffixes=('.tdms', '.tdms_index'),
                verify_content=False, operations=operations)


def execute(plan, log_dir=None):
    """Move the candidates (journaled; restorable). Returns the journal path."""
    return file_moves.execute_moves(plan, log_dir or file_moves.journal_dir('BNAL'))


# ---------------------------------------------------------------------------
# 削除候補（.整理履歴）の保管と、保管期間後の削除
# ---------------------------------------------------------------------------
def batch_time(path):
    """When a .整理履歴 batch was made: from its name ('20261201_101500_…'), else the folder's modified time."""
    match = BATCH.match(Path(path).name)
    if match:
        try:
            return datetime.strptime(match[1], '%Y%m%d_%H%M%S')
        except ValueError:
            pass
    return datetime.fromtimestamp(os.stat(path).st_mtime)


def _size(folder):
    files = size = 0
    for parent, _, names in os.walk(folder):
        for name in names:
            files += name.lower().endswith('.tdms')
            try:
                size += os.stat(os.path.join(parent, name)).st_size
            except OSError:
                pass
    return files, size


def history_batches(bnal_folder, now=None, retention_days=RETENTION_DAYS):
    """The .整理履歴 batches of one BNAL@ folder: [dict(path, kind, made, age_days, files, bytes, due)]."""
    history = Path(bnal_folder) / HISTORY
    try:
        entries = [Path(e.path) for e in os.scandir(history) if e.is_dir(follow_symlinks=False)]
    except FileNotFoundError:
        return []
    now = now or datetime.now()
    out = []
    for path in sorted(entries):
        made = batch_time(path)
        parts = path.name.split('_')   # 20261201_101500_dup_b_1a2b3c4d -> dup_b
        kind = '_'.join(parts[2:-1]) if BATCH.match(path.name) and len(parts) > 3 else '（不明）'
        files, size = _size(path)
        age = (now - made) / timedelta(days=1)
        out.append(dict(path=str(path), kind=kind, made=made, age_days=age, files=files, bytes=size,
                        due=age >= retention_days))
    return out


def purge(batch, log_dir=None, now=None, retention_days=RETENTION_DAYS):
    """Delete one .整理履歴 batch for good, once it is old enough. Returns (files, bytes); journaled."""
    batch = Path(batch)
    if batch.parent.name != HISTORY or not batch.parent.parent.name.startswith('BNAL@'):
        raise ValueError(f'BNAL@…/{HISTORY} の中のまとまりだけ削除できます: {batch}')
    for path in (batch, batch.parent):
        if path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction()):
            raise ValueError(f'リンク経由のフォルダは削除できません: {path}')
    now = now or datetime.now()
    age = (now - batch_time(batch)) / timedelta(days=1)
    if age < retention_days:
        raise ValueError(f'保管期間（{retention_days}日）を過ぎていません（{age:.1f}日）: {batch}')
    files, size = _size(batch)
    log_dir = Path(log_dir or file_moves.journal_dir('BNAL'))
    log_dir.mkdir(parents=True, exist_ok=True)
    record = dict(action='purge', path=str(batch), made=batch_time(batch).isoformat(), files=files, bytes=size,
                  purged_at=datetime.now().astimezone().isoformat())
    with open(log_dir / 'purged.jsonl', 'a', encoding='utf-8') as stream:
        stream.write(json.dumps(record, ensure_ascii=False) + '\n')
    shutil.rmtree(batch)
    try:
        batch.parent.rmdir()   # .整理履歴 itself when it is now empty
    except OSError:
        pass
    return files, size
