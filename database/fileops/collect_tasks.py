"""「メインサーバーへ集める」のタスク: ステップ1（同期用共有へコピー）の後の、ステップ2・3。

  ステップ1  File Ops のファイルコピー: コピー元 analysis → コピー元サーバーの同期用共有（例 //QDserver/DT_server）
             終わったらタスクとして登録し、コピーした B@@ の名前とサイズを控える（manifest）
  ステップ2  check(): 同期先サーバーの同じ同期用共有（//QTserver/DT_server/...）に、控えた B@@ が同じサイズで
             揃ったかを数える（サーバーへは BNAL@ ごとに 1 回の一覧だけ）
  ステップ3  plan_finish() → finish(): 同期先で、メインの analysis に無い #番号の B@@ だけを analysis の BNAL@ へ入れ、
             両側の同期用共有に残った一時コピーを消す。メインに同じ #番号があるもの・ANAL に無い番号は入れない。
             同名でサイズが違うもの・ANAL に無い番号は「問題」とし、自動では実行しない

タスクと履歴は database/file_logs/collect_logs/tasks.json（PC ごと・Git 管理外）。実行の記録は同じフォルダの JSON。
"""
from datetime import datetime
import ctypes
import json
import os
from pathlib import Path
import shutil
import threading
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from shared import file_moves
from shared.rack_store import measurement_key

MAIN_SHARE = 'analysis'
WORKERS = 3          # 同時に扱うファイル数（サーバー 1 台あたりの同時アクセスの目安 3 まで）
SUFFIX = '_10k_Sample'
LOG_DIR_NAME = 'collect_logs'


def unc(server, share, *parts):
    return Path('\\\\' + server + '\\' + share, *parts)


def bnal_rel(experiment, sample, folder):
    return Path(experiment, sample, sample + SUFFIX, 'T', folder)


def _b_files(folder):
    """({B@@ name: size}, temp names) directly in a folder; ({}, []) when it does not exist."""
    files, temp = {}, []
    try:
        with os.scandir(folder) as it:
            for e in it:
                if not e.is_file():
                    continue
                name = e.name
                if name.upper().startswith('B@@') and name.lower().endswith('.tdms'):
                    files[name] = e.stat().st_size
                elif name.startswith(('.', '~')) or name.lower().endswith(('.part', '.tmp')):
                    temp.append(name)
    except FileNotFoundError:
        pass
    return files, temp


def pair_key(pair):
    return f'{pair[0]}/{pair[1]}'


# ---------------------------------------------------------------------------
# tasks
# ---------------------------------------------------------------------------
class TaskStore:
    def __init__(self, folder=None):
        self.folder = Path(folder) if folder else file_moves.log_dir(LOG_DIR_NAME)
        self.path = self.folder / 'tasks.json'

    def load(self):
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            data = {}
        return dict(tasks=data.get('tasks', []), history=data.get('history', []))

    def save(self, data):
        self.folder.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix('.tmp')
        temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
        file_moves.replace_retrying(temp, self.path)

    def add(self, task):
        data = self.load()
        data['tasks'].append(task)
        self.save(data)
        return task

    def update(self, task):
        data = self.load()
        data['tasks'] = [task if t['id'] == task['id'] else t for t in data['tasks']]
        self.save(data)

    def archive(self, task, outcome):
        """Take a task off the list; it stays in the history."""
        data = self.load()
        data['tasks'] = [t for t in data['tasks'] if t['id'] != task['id']]
        data['history'].insert(0, dict(task, outcome=outcome, closed=datetime.now().isoformat(timespec='seconds')))
        self.save(data)


def new_task(job, path_of=unc):
    """A task for one finished step-1 copy. job: server, share, experiment, dest_server, sync_share, pairs.

    The manifest is read from the source side of the sync share (what step 1 actually wrote)."""
    manifest = {}
    for pair in job['pairs']:
        files, _ = _b_files(path_of(job['server'], job['sync_share'], bnal_rel(job['experiment'], *pair)))
        manifest[pair_key(pair)] = files
    return dict(id=uuid.uuid4().hex[:12], created=datetime.now().isoformat(timespec='seconds'),
                server=job['server'], share=job['share'], experiment=job['experiment'],
                dest_server=job['dest_server'], sync_share=job['sync_share'],
                pairs=[list(p) for p in job['pairs']], manifest=manifest, state='同期待ち', check=None)


def describe(task):
    samples = sorted({p[0] for p in task['pairs']})
    names = '、'.join(samples[:3]) + (f' ほか{len(samples) - 3}' if len(samples) > 3 else '')
    files = sum(len(v) for v in task['manifest'].values())
    return (f"{task['server']} → {task['dest_server']}（{task['sync_share']}）　{task['experiment']}　{names}"
            f"　BNAL@ {len(task['pairs'])}・B@@ {files}")


# ---------------------------------------------------------------------------
# step 2: has the sync delivered everything?
# ---------------------------------------------------------------------------
def estimate(previous, result):
    """Add left_seconds to a check result from how fast the sync delivered since the previous check (bytes/s)."""
    if not previous or result['done'] or not previous.get('at'):
        return result
    seconds = (datetime.fromisoformat(result['at']) - datetime.fromisoformat(previous['at'])).total_seconds()
    delivered = result['bytes_done'] - previous.get('bytes_done', 0)
    if seconds > 0 and delivered > 0:
        speed = delivered / seconds
        result['speed'] = speed
        result['left_seconds'] = (result['bytes_all'] - result['bytes_done']) / speed
    return result


def _in_main(task, pair, path_of):
    """(files {name: size}, #番号) of the BNAL@ in the main analysis."""
    files, _ = _b_files(path_of(task['dest_server'], MAIN_SHARE, bnal_rel(task['experiment'], *pair)))
    return files, {measurement_key(n) for n in files}


def settled(task, path_of=unc):
    """Has the task been dealt with (by step 3 or by hand)? Every recorded B@@ is either in the main analysis
    (same name and size, or the same #番号) or gone from both sync shares. Changes nothing."""
    in_main = gone = pending = 0
    for pair in task['pairs']:
        rel = bnal_rel(task['experiment'], *pair)
        main, keys = _in_main(task, pair, path_of)
        dest, _ = _b_files(path_of(task['dest_server'], task['sync_share'], rel))
        source, _ = _b_files(path_of(task['server'], task['sync_share'], rel))
        for name, size in task['manifest'].get(pair_key(pair), {}).items():
            if main.get(name) == size or measurement_key(name) in keys:
                in_main += 1
            elif name not in dest and name not in source:
                gone += 1
            else:
                pending += 1
    return dict(done=pending == 0 and (in_main + gone) > 0, in_main=in_main, gone=gone, pending=pending)


def check(task, path_of=unc):
    """Step 2: how much of the recorded copy has reached the sync share of the main server.
    A B@@ already in the main analysis (moved by step 3 or by hand) counts as arrived."""
    rows, arrived, expected, size_done, size_all = [], 0, 0, 0, 0
    for pair in task['pairs']:
        want = task['manifest'].get(pair_key(pair), {})
        folder = path_of(task['dest_server'], task['sync_share'], bnal_rel(task['experiment'], *pair))
        have, temp = _b_files(folder)
        main, _ = _in_main(task, pair, path_of)
        same = [n for n, size in want.items() if have.get(n) == size or main.get(n) == size]
        expected += len(want)
        arrived += len(same)
        size_all += sum(want.values())
        size_done += sum(want[n] for n in same)
        if not want:
            status = 'コピー時の控えが空'
        elif not same and not os.path.isdir(folder):
            status = '未着'
        elif len(same) == len(want):
            status = '一致'
        else:
            status = f'途中 {len(same)}/{len(want)}'
        rows.append(dict(pair=pair, status=status, arrived=len(same), expected=len(want), temp=len(temp)))
    done = bool(rows) and all(r['status'] == '一致' for r in rows)
    return dict(at=datetime.now().isoformat(timespec='seconds'), rows=rows, arrived=arrived, expected=expected,
                bytes_done=size_done, bytes_all=size_all, done=done)


# ---------------------------------------------------------------------------
# step 3: put what is missing into the main analysis, then clear the sync shares
# ---------------------------------------------------------------------------
def _anal_numbers(t):
    numbers = set()
    for folder in (Path(t) / 'ANAL', Path(t) / 'ANAL' / 'stocked'):
        try:
            with os.scandir(folder) as it:
                numbers.update(measurement_key(e.name) for e in it
                               if e.is_file() and e.name.upper().startswith('A@@') and e.name.lower().endswith('.tdms'))
        except FileNotFoundError:
            pass
    return numbers


def plan_finish(task, path_of=unc):
    """What step 3 would do (changes nothing). problems block an automatic run."""
    rows, problems = [], []
    for pair in task['pairs']:
        rel = bnal_rel(task['experiment'], *pair)
        sync = path_of(task['dest_server'], task['sync_share'], rel)
        main = path_of(task['dest_server'], MAIN_SHARE, rel)
        t = main.parent
        if not os.path.isdir(t):
            problems.append(f'{pair_key(pair)}: メインにサンプルの T フォルダがありません（{t}）')
            rows.append(dict(pair=pair, sync=str(sync), main=str(main), move=[], same=[], duplicate=[],
                             conflict=[], orphan=[]))
            continue
        have, _ = _b_files(main)
        keys = {measurement_key(n) for n in have}
        anal = _anal_numbers(t)
        row = dict(pair=pair, sync=str(sync), main=str(main), move=[], same=[], duplicate=[], conflict=[], orphan=[])
        for name, size in sorted(task['manifest'].get(pair_key(pair), {}).items()):
            key = measurement_key(name)
            if name in have:
                row['same' if have[name] == size else 'conflict'].append(name)
            elif key in keys:
                row['duplicate'].append(name)      # main already has this #番号 (made at another time)
            elif key not in anal:
                row['orphan'].append(name)         # main's ANAL has no such number
            else:
                row['move'].append(name)
        if row['conflict']:
            problems.append(f"{pair_key(pair)}: 同名でサイズが違う B@@ {len(row['conflict'])}件（{row['conflict'][0]} など）")
        if row['orphan']:
            problems.append(f"{pair_key(pair)}: メインの ANAL に無い #番号の B@@ {len(row['orphan'])}件")
        rows.append(row)
    moves = sum(len(r['move']) for r in rows)
    return dict(rows=rows, problems=problems, moves=moves,
                skipped=sum(len(r['same']) + len(r['duplicate']) for r in rows))


def _copy(src, dst):
    """Copy one file without overwriting. CopyFileW lets the SMB server copy between two of its shares itself."""
    if os.name == 'nt':
        if not ctypes.windll.kernel32.CopyFileW(str(src), str(dst), True):
            raise ctypes.WinError()
    else:
        if os.path.exists(dst):
            raise FileExistsError(dst)
        shutil.copyfile(src, dst)


def _clear(folder, names, deleted):
    """Delete the named B@@ (and their .tdms_index) from one sync-share folder; ignore what is already gone."""
    for name in names:
        for item in (Path(folder) / name, Path(folder) / (name + '_index')):
            try:
                os.remove(item)
                deleted.append(str(item))
            except FileNotFoundError:
                pass


def _clear_temp(folder, deleted):
    """Delete File Ops' leftover temporary copies (.fileops-*.part) from a sync-share folder.

    A step-1 copy that stopped part way, or ShareSync carrying a temporary file to the other server, leaves them."""
    _, temp = _b_files(folder)
    _clear(folder, [n for n in temp if n.startswith('.fileops-') and n.lower().endswith('.part')], deleted)


def _prune(path, stop):
    """Remove empty folders from path up to (not including) stop: the empty standard folders step 1 created."""
    path, stop = Path(path), Path(stop)
    for parent, dirs, files in os.walk(path, topdown=False):
        try:
            if not os.listdir(parent):
                os.rmdir(parent)
        except OSError:
            pass
    while path != stop and stop in path.parents:
        if os.path.isdir(path):
            try:
                os.rmdir(path)
            except OSError:
                break       # something else is still there
        path = path.parent


def finish(task, plan, path_of=unc, log_dir=None, cancelled=lambda: False, progress=lambda text: None, left=None):
    """Carry out step 3 from a fresh plan. Returns the journal record (also saved as JSON)."""
    log_dir = Path(log_dir) if log_dir else file_moves.log_dir(LOG_DIR_NAME)
    log_dir.mkdir(parents=True, exist_ok=True)
    record = dict(action='collect_finish', task=task['id'], created=datetime.now().astimezone().isoformat(),
                  moved=[], skipped=[], deleted=[], errors=[], status='実行中')
    journal = log_dir / f"{datetime.now():%Y%m%d_%H%M%S}_finish_{task['id']}.json"

    def save():
        journal.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding='utf-8')

    save()
    total = plan['moves']
    done = 0
    started = datetime.now()
    record['kept'] = []
    lock = threading.Lock()

    def put_in(sync, main, name):
        """Copy one B@@ into the main analysis (temp name, size check, rename without overwriting)."""
        src, dst = sync / name, main / name
        part = main / f'.collect-{uuid.uuid4().hex[:8]}-{name}.part'
        try:
            _copy(src, part)
            if os.path.getsize(part) != os.path.getsize(src):
                raise OSError(f'サイズが一致しません: {part}')
            os.rename(part, dst)        # never overwrites on Windows
            return name, str(dst), None
        except Exception as exc:
            if os.path.exists(part):
                os.remove(part)
            return name, None, f'{src}: {exc}'

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        for row in plan['rows']:
            sync, main = Path(row['sync']), Path(row['main'])
            moved = []
            if row['move']:
                main.mkdir(exist_ok=True)
            pending = iter(row['move'])
            running = set()
            stopped = False
            while True:
                while not stopped and len(running) < WORKERS:
                    name = next(pending, None)
                    if name is None:
                        break
                    if cancelled():
                        stopped = True
                        break
                    running.add(pool.submit(put_in, sync, main, name))
                if not running:
                    break
                finished, running = wait(running, return_when=FIRST_COMPLETED)
                for future in finished:
                    name, dst, error = future.result()
                    if error:
                        record['errors'].append(error)
                    else:
                        record['moved'].append(dst)
                        moved.append(name)
                    done += 1
                    if done % 20 == 0 or done == total:
                        text = f'analysis へ入れています {done}/{total}'
                        elapsed = (datetime.now() - started).total_seconds()
                        if left is not None and 0 < done < total and elapsed > 2:
                            text += '　' + left(elapsed / done * (total - done))
                        progress(text)
            if stopped:
                record.update(status='中止')
                save()
                return record
            record['skipped'] += [str(main / n) for n in row['same'] + row['duplicate']]
            # the sync copies of what is now in the main analysis (or was there already) are no longer needed;
            # problem files (orphan / conflict) and failed copies stay on the sync shares for a look by hand.
            # The original always stays in the source analysis.
            names = moved + row['same'] + row['duplicate']
            kept = [n for n in task['manifest'].get(pair_key(row['pair']), {}) if n not in names]
            record['kept'] += [f"{pair_key(row['pair'])}/{n}" for n in kept]
            rel = bnal_rel(task['experiment'], *row['pair'])
            progress(f"同期用共有の一時コピーを消しています（{pair_key(row['pair'])}）")
            deleted = []
            jobs = [pool.submit(_clear, path_of(server, task['sync_share'], rel), part, deleted)
                    for server in (task['dest_server'], task['server'])
                    for part in (names[i::WORKERS] for i in range(WORKERS)) if part]
            jobs += [pool.submit(_clear_temp, path_of(server, task['sync_share'], rel), deleted)
                     for server in (task['dest_server'], task['server'])]
            for job in jobs:
                job.result()
            with lock:
                record['deleted'] += deleted
            save()
    for server in (task['dest_server'], task['server']):
        top = path_of(server, task['sync_share'])
        for sample in sorted({p[0] for p in task['pairs']}):
            _prune(path_of(server, task['sync_share'], task['experiment'], sample), top)
    record['status'] = '一部失敗' if record['errors'] else '一部残し' if record['kept'] else '完了'
    record['journal'] = str(journal)
    save()
    return record
