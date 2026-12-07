"""ファイル操作（コピー・サンプル名変更・名前変更・フォルダ作成）の処理と入力の検証。

実験ファイルDBの「ファイル操作」タブ（panel.py）が、このファイルを処理用プロセスとして起動する:
    python database/fileops/jobs.py --worker   （標準入力に JSON の指示を渡す）
もとはファイル管理アプリ（filemanager/app.py）。
"""
import json
import errno
import stat
import time
import shutil
import tempfile
import os
from pathlib import Path
import re
import sys
import traceback

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE.parents[1]))  # リポジトリ直下（shared/ を読むため）
# 既存スクリプト（create_folders.py など）は同じフォルダの名前で互いを読み込む
sys.path.insert(0, str(BASE))
from shared.file_moves import log_dir  # noqa: E402
from job_control import JobCancelled, check_cancel  # noqa: E402

ERROR_PREFIX = '__FILEOPS_ERROR__'
PROGRESS_PREFIX = '__FILEOPS_PROGRESS__'
PLAN_PREFIX = '__FILEOPS_SAMPLE_PLAN__'
# ステップ1でサンプル 1 つ分を送り終えた（GUI がそのサンプルを同期・移動のタスクに登録する）
SAMPLE_PREFIX = '__FILEOPS_SAMPLE_DONE__'
# 名前変更・サンプル名変更の履歴（このPCの database/file_logs/rename_logs。Git 管理外）
RENAME_LOGS = log_dir('rename_logs')
# 旧 filemanager/ のほかの記録（ファイル移動）も、シグナル解析を起動しないPCで移るようにここで移す
for _name in ('anal_logs', 'bnal_logs', 't_stock_logs'):
    log_dir(_name)


def sample_plan_group(source, kind):
    parts = source.replace('\\', '/').casefold().split('/')
    if any(p == 'bnal' or p.startswith('bnal@') for p in parts):
        return 'bnal', 'BNAL'
    if 'stocked' in parts:
        return 'stocked', 'stocked（退避）'
    if 'anal' in parts:
        return 'anal', 'ANAL'
    if kind == 'フォルダ':
        return 'folder', 'フォルダ'
    if parts[-1].endswith('.txt'):
        return 'txt', 'TXT'
    if parts[-1].endswith('.tdms'):
        if any(re.search(r'_100k_(sample|blank)$', p) for p in parts[:-1]):
            return '100k', '100kHz TDMS'
        if any(re.search(r'_10k_(sample|blank)$', p) for p in parts[:-1]):
            return '10k', '10kHz TDMS'
    return 'file', 'その他'


def format_file_size(size):
    """コピー予定で読みやすいファイルサイズを返す。"""
    value = float(size)
    for unit in ('B', 'KiB', 'MiB', 'GiB', 'TiB'):
        if value < 1024 or unit == 'TiB':
            return f'{int(value)} {unit}' if unit == 'B' else f'{value:.2f} {unit}'
        value /= 1024


STALE_PART_SECONDS = 3600   # この時間より古い自分の一時ファイルは、前回止まったコピーの残りとして消す
LIST_FILES_MAX = 2000   # コピー予定のログにファイルを 1 行ずつ出す上限（超えるとフォルダごとの件数）
COPY_WORKERS = 3  # 同時にコピーするファイル数（サーバー 1 台あたりの同時アクセスの目安 3 まで）
SEND_MODES = {'zip でまとめて': 'zip', 'ファイルのまま': 'files'}
DEFAULT_RATE_MB = 30   # zip を作る読み書きはこの PC を通るので、ほかの PC の通信を奪わない上限（MB/s）


def _copy_file(source, target):
    """Copy one file without overwriting.

    Windows: CopyFileW. Between two shares of the same NAS the SMB server can copy by itself (the data does
    not go through this PC); measured 3-4 times faster than reading and writing here, ~10 times with 3 at once."""
    if os.name == 'nt':
        import ctypes
        if not ctypes.windll.kernel32.CopyFileW(str(source), str(target), True):
            raise ctypes.WinError()
    else:
        if os.path.exists(target):
            raise FileExistsError(errno.EEXIST, 'コピー先に同名があります', target)
        shutil.copyfile(source, target)


def report_scan(stage, done, count, files, started):
    """予定づくり（フォルダ一覧の読み取り）の進み具合を GUI へ通知する。"""
    print(PROGRESS_PREFIX + json.dumps(dict(phase='scan', stage=stage, folders=done, folder_count=count,
                                            files=files, elapsed=time.monotonic() - started)), flush=True)


def scan_folders(plans, stale=None):
    """[(コピー元, コピー先, 拡張子)] → [(コピー元, コピー先, [(名前, サイズ, コピー先に同名あり)])]。

    フォルダごとに一覧を 1 回ずつ読む（ファイルごとにサーバーへ問い合わせない）。COPY_WORKERS 本を同時に読み、
    順番は plans のまま返す。進み具合を GUI へ通知する。"""
    from concurrent.futures import ThreadPoolExecutor
    started = last = time.monotonic()
    out, files = [], 0

    def one(plan):
        source, destination, extension = plan
        with os.scandir(source) as entries:
            found = sorted((entry.name, entry.stat().st_size) for entry in entries
                           if entry.is_file() and entry.name.lower().endswith(extension.lower()))
        try:
            with os.scandir(destination) as entries:
                listed = list(entries)
        except (FileNotFoundError, NotADirectoryError):
            listed = []
        present = {entry.name.casefold() for entry in listed}
        # このツールの一時ファイルで、1時間以上前のもの（アプリやPCが止まって残ったもの）
        old = [entry.path for entry in listed if entry.name.startswith('.fileops-')
               and entry.name.endswith('.part') and time.time() - entry.stat().st_mtime > STALE_PART_SECONDS]
        return source, destination, [(name, size, name.casefold() in present) for name, size in found], old

    pool = ThreadPoolExecutor(max_workers=COPY_WORKERS)
    try:
        for index, (source, destination, rows, old) in enumerate(pool.map(one, plans), 1):
            check_cancel()
            if stale is not None:
                stale += old
            files += len(rows)
            out.append((source, destination, rows))
            if time.monotonic() - last >= 0.25 or index == len(plans):
                report_scan('files', index, len(plans), files, started)
                last = time.monotonic()
    except BaseException:
        pool.shutdown(wait=False, cancel_futures=True)
        raise
    pool.shutdown()
    return out


def sample_done(sample, **extra):
    print(SAMPLE_PREFIX + json.dumps(dict(sample=sample, **extra), ensure_ascii=False), flush=True)


def copy_with_progress(plans, samples=None, empty_error=None, prepare=None, only=None):
    """一時ファイルへコピーしてから正式名にし（上書きしない）、件数と転送バイト数をGUIへ通知する。

    COPY_WORKERS 本を同時に進める。中止はファイルの切れ目で効く（コピー中のファイルは終わるまで待つ）。
    samples（plans と同じ長さのサンプル名）を渡すと、サンプルの全ファイルが済むたびに SAMPLE_PREFIX で知らせる。
    1 ファイルの往復は「一時名へサーバー内コピー → 正式名へ変更」だけ（有無は予定づくりの一覧で済ませてある）。
    empty_error: 対象ファイルが 1 件も無いときに出す ValueError の文。prepare: 一覧のあと、コピーの前に呼ぶ（フォルダ作成）。
    only: {コピー元フォルダ: 名前の集合} を渡すと、そこに無いファイルはコピーしない（数にも入れない）。"""
    from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
    files = []
    skipped = 0
    stale = []
    left = {}            # sample → files still to copy
    folders = set()
    scanned = scan_folders(plans, stale)
    if empty_error and not any(rows for _, _, rows in scanned):
        raise ValueError(empty_error)
    if prepare:
        prepare()
    for index, (source, destination, rows) in enumerate(scanned):
        sample = samples[index] if samples else None
        left.setdefault(sample, 0)
        for name, size, exists in rows:
            if only is not None and not exists and name not in only.get(source, ()):
                continue
            if exists:
                skipped += 1
            else:
                files.append((os.path.join(source, name), os.path.join(destination, name), size, sample))
                left[sample] += 1
                folders.add(destination)
    removed = 0
    for path in stale:
        try:
            os.unlink(path)
            removed += 1
        except OSError:
            pass
    if removed:
        print(f'前回止まったコピーの一時ファイル（.fileops-…part）を {removed}件 消しました。', flush=True)
    for folder in sorted(folders):
        os.makedirs(folder, exist_ok=True)
    if samples:
        for sample in dict.fromkeys(samples):
            if not left.get(sample):
                sample_done(sample, mode='files')
    total = sum(size for _, _, size, _ in files)
    done = completed = copied = 0
    started = time.monotonic()
    last = started

    def report(force=False):
        nonlocal last
        now = time.monotonic()
        if force or now - last >= 0.25:
            print(PROGRESS_PREFIX + json.dumps(dict(done=done, total=total, completed=completed,
                  count=len(files), skipped=skipped, elapsed=now-started)), flush=True)
            last = now

    def arrived(target, size):
        try:
            return os.path.getsize(target) == size
        except OSError:
            return False

    def attempt(source, target, size):
        temporary = os.path.join(os.path.dirname(target), f'.fileops-{os.urandom(4).hex()}-{os.path.basename(target)}.part')
        try:
            # CopyFileW は書き終えたときだけ成功を返す（サイズの再確認の往復は省く）
            _copy_file(source, temporary)
            try:
                os.rename(temporary, target)     # Windowsのrenameは既存の宛先を上書きしない
            except FileExistsError:
                os.unlink(temporary)
                return False, None
            return True, f'コピー完了: {target}'
        except BaseException:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise

    def one(source, target, size):
        """Returns (copied?, message).

        On a sync share (Synology ShareSync) the sync service can pick up the temporary file and it may vanish
        between the copy and the rename (FileNotFoundError on the .part). Then: if the file is already there under
        its own name with the right size, it counts as copied; otherwise try again (3 times in all)."""
        for tries in range(3):
            try:
                return attempt(source, target, size)
            except FileNotFoundError:
                if not os.path.exists(source):
                    raise
                if arrived(target, size):
                    return True, f'コピー完了: {target}'
                if tries == 2:
                    raise
                time.sleep(1 + tries * 2)

    report(True)
    pending = iter(files)
    running = {}
    with ThreadPoolExecutor(max_workers=COPY_WORKERS) as pool:
        def submit():
            item = next(pending, None)
            if item is not None:
                running[pool.submit(one, *item[:3])] = item
        try:
            for _ in range(COPY_WORKERS):
                submit()
            while running:
                finished, _ = wait(running, timeout=0.25, return_when=FIRST_COMPLETED)
                for future in finished:
                    _, _, size, sample = running.pop(future)
                    ok, message = future.result()      # an error stops the copy (the rest is not started)
                    completed += 1
                    if ok:
                        copied += 1
                        done += size
                        print(message)
                    else:
                        skipped += 1
                        total -= size
                    if samples:
                        left[sample] -= 1
                        if not left[sample]:
                            sample_done(sample, mode='files')
                    report(True)
                    check_cancel()
                    submit()
                report()
        except BaseException:
            for future in running:
                future.cancel()
            raise
    report(True)
    print(f'コピーしたファイル: {copied}件 / スキップ: {skipped}件')


def describe_error(exc):
    """OSが返した原因を、パスと確認事項を添えて伝える。"""
    winerror = getattr(exc, 'winerror', None)
    code = getattr(exc, 'errno', None)
    if winerror in (112, 39) or code == errno.ENOSPC:
        reason, advice = 'コピー先の空き容量が不足しています。', '同期用共有の空き容量や容量制限を確認してください。'
    elif winerror in (32, 33):
        reason, advice = 'ファイルが別のプログラムで使用されています。', '対象ファイルを開いているアプリを閉じて再実行してください。'
    elif winerror in (53, 64, 67, 1231):
        reason, advice = 'ネットワーク先に接続できません。', 'サーバー名・共有名、ネットワーク接続、サーバーの稼働状態を確認してください。'
    elif winerror in (1326, 86, 1219):
        reason, advice = 'サーバーへの認証に失敗しました。', 'エクスプローラーで対象共有を開き、ログイン情報や既存接続を確認してください。'
    elif isinstance(exc, PermissionError):
        reason, advice = 'アクセスが拒否されました。', 'コピー元の読み取り権限、同期用共有の書き込み権限、サーバーのログイン状態を確認してください。'
    elif isinstance(exc, FileNotFoundError):
        reason, advice = '指定したファイルまたはフォルダが見つかりません。', '表示されたパスのサーバー・共有・プロジェクト・サンプル名、周波数、Sample / Blankを確認してください。'
    elif isinstance(exc, NotADirectoryError):
        reason, advice = '指定先がフォルダではありません。', '同じ名前のファイルがないか、指定パスを確認してください。'
    elif isinstance(exc, ValueError):
        reason, advice = str(exc), '入力欄と選択したコピー対象を確認し、「コピー予定を確認」で再確認してください。'
    else:
        reason, advice = '処理を続行できませんでした。', '以下の詳細と実行ログを確認してください。'
    paths = [str(path) for path in (getattr(exc, 'filename', None), getattr(exc, 'filename2', None)) if path]
    result = f'原因: {reason}'
    if paths:
        result += '\n対象パス:\n' + '\n'.join(paths)
    result += f'\n確認事項: {advice}\n詳細: {type(exc).__name__}: {exc}'
    return result


def require_directory(path):
    # isdirは権限・接続エラーもFalseにするため、statで元のエラーを保持する。
    if not stat.S_ISDIR(os.stat(path).st_mode):
        raise NotADirectoryError(errno.ENOTDIR, 'フォルダを指定してください', path)
COPY_SERVERS = ('Rackstation', 'QTserver', 'QDserver', 'QKserver')
COPY_SHARES = {
    frozenset(('Rackstation', 'QTserver')): 'RT_server',
    frozenset(('Rackstation', 'QDserver')): 'RD_server',
    frozenset(('Rackstation', 'QKserver')): 'RK_server',
    frozenset(('QDserver', 'QTserver')): 'DT_server',
    frozenset(('QDserver', 'QKserver')): 'DK_server',
    frozenset(('QTserver', 'QKserver')): 'TK_server',
}
COPY_TARGETS = (
    ('text', 'サンプル接尾辞フォルダ直下の .txt', '', '.txt'),
    ('raw', 'T 直下の .tdms', 'T', '.tdms'),
    ('anal', 'T / ANAL 直下の .tdms', 'T/ANAL', '.tdms'),
    ('bnal', 'T / BNAL@＊ 直下の .tdms', 'T', '.tdms'),
)


def list_server_shares(server):
    """Windowsの共有列挙APIでサーバー直下のディスク共有を取得する。"""
    import ctypes
    from ctypes import wintypes

    class ShareInfo(ctypes.Structure):
        _fields_ = [('name', wintypes.LPWSTR), ('type', wintypes.DWORD),
                    ('remark', wintypes.LPWSTR)]

    api = ctypes.WinDLL('Netapi32.dll')
    enum = api.NetShareEnum
    enum.argtypes = [wintypes.LPWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p),
                     wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                     ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD)]
    enum.restype = wintypes.DWORD
    api.NetApiBufferFree.argtypes = [ctypes.c_void_p]
    api.NetApiBufferFree.restype = wintypes.DWORD
    resume = wintypes.DWORD()
    names = []
    while True:
        buffer = ctypes.c_void_p()
        count, total = wintypes.DWORD(), wintypes.DWORD()
        result = enum('\\\\' + server, 1, ctypes.byref(buffer), 0xFFFFFFFF,
                      ctypes.byref(count), ctypes.byref(total), ctypes.byref(resume))
        try:
            if result not in (0, 234):
                raise ctypes.WinError(result)
            entries = ctypes.cast(buffer, ctypes.POINTER(ShareInfo))
            names.extend(entries[i].name for i in range(count.value)
                         if entries[i].type & 0xFFFF == 0)
        finally:
            if buffer:
                api.NetApiBufferFree(buffer)
        if result == 0:
            return sorted(set(names), key=str.casefold)


def component(value, label):
    if not value or value in ('.', '..') or any(c in value for c in '<>:"/\\|?*'):
        raise ValueError(f'{label}にはフォルダ名を入力してください。')
    if value.endswith((' ', '.')):
        raise ValueError(f'{label}の末尾に空白やピリオドは使えません。')
    return value


def relative(value):
    value = value.replace('\\', '/')
    if value:
        for part in value.split('/'):
            component(part, '相対パス')
    return value


def validate(data):
    """GUIとワーカーの双方で入力を検証する。ネットワークアクセスはしない。"""
    d = dict(data)
    kind = d['kind']
    if kind == 'sample_rename':
        for key in ('server', 'share', 'experiment', 'folder', 'old', 'new'):
            component(d[key], key)
        if d['old'] == d['new']:
            raise ValueError('現サンプル名と新サンプル名を別の名前にしてください。')
    if kind == 'sample_restore' and not d.get('history'):
        raise ValueError('復元する履歴JSONを選択してください。')
    if kind in ('copy', 'folders'):
        for key in ('server', 'share', 'experiment'):
            component(d[key], key)
        d['samples'] = list(dict.fromkeys(re.split(r'[,、\s]+', d['samples'].strip())))
        if d['samples'] == ['']:
            d['samples'] = []
        for sample in d['samples']:
            component(sample, 'サンプル名')
        if kind == 'folders' and not d['samples']:
            raise ValueError('作成するサンプル名を入力してください。')
    if kind == 'copy':
        if d['server'] not in COPY_SERVERS or d['dest_server'] not in COPY_SERVERS:
            raise ValueError('コピー元・先サーバーを一覧から選択してください。')
        if d['server'] == d['dest_server']:
            raise ValueError('コピー元とは異なるコピー先サーバーを選択してください。')
        if d.get('destination_mode', '直接入力') == '自動入力':
            d['destination'] = COPY_SHARES[frozenset((d['server'], d['dest_server']))]
        component(d['destination'], 'コピー先共有名')
        if d['share'].casefold() == d['destination'].casefold():
            raise ValueError('コピー元共有と同期用共有には異なる名前を指定してください。')
        if 'frequency' in d:
            if d['frequency'] not in ('10kHz', '100kHz') or d['sample_kind'] not in ('Sample', 'Blank'):
                raise ValueError('周波数とSample / Blankを選択してください。')
            d['suffix'] = '_' + d['frequency'].replace('Hz', '') + '_' + d['sample_kind']
        component('sample' + d['suffix'], '接尾辞')
        mode = d.get('send_mode') or 'files'
        d['send_mode'] = SEND_MODES.get(mode, mode)
        if d['send_mode'] not in ('zip', 'files'):
            raise ValueError('送り方を選択してください。')
        try:
            d['rate_limit'] = float(d.get('rate_limit') or 0)
        except (TypeError, ValueError):
            raise ValueError('速度上限は MB/s の数字で入力してください（0 で上限なし）。') from None
        if d['rate_limit'] < 0:
            raise ValueError('速度上限は 0 以上にしてください（0 で上限なし）。')
        if d['send_mode'] == 'zip' and not (
                'target_text' in d and d.get('target_bnal') and d.get('bnal_mode') == '一覧から選択'
                and not any(d.get('target_' + key) for key, *_ in COPY_TARGETS if key != 'bnal')
                and d['suffix'] == '_10k_Sample'):
            raise ValueError('「zip でまとめて」で送れるのは、10kHz・Sample の「T / BNAL@＊」だけを「一部を選択」で選んだ'
                             'コピー（メインサーバーへ集める）です。ほかは送り方を「ファイルのまま」にしてください。')
        if 'target_text' in d:
            if not any(d.get('target_' + key) for key, *_ in COPY_TARGETS):
                raise ValueError('コピー対象を1つ以上選択してください。')
            if d.get('target_bnal') and d.get('bnal_mode', 'すべて') == '一覧から選択':
                selected = json.loads(d.get('bnal_selection', '[]'))
                if not selected:
                    raise ValueError('BNALの対象を一覧から選択してください。')
                for sample, folder in selected:
                    component(sample, 'サンプル名')
                    component(folder, 'BNALフォルダ名')
                    if not folder.startswith('BNAL@'):
                        raise ValueError('BNAL@で始まるフォルダを選択してください。')
        else:
            d['subpath'] = relative(d['subpath'])
            d['tree'] = [relative(p.strip()) for p in d['tree'].split(',') if p.strip()]
            if d['keyword']:
                re.compile(d['keyword'])
    if (kind == 'copy' and 'target_text' not in d) or (kind == 'rename' and d['mode'] == '整形'):
        if not d['extension'].startswith('.') or len(d['extension']) < 2:
            raise ValueError('拡張子は .tdms のように入力してください。')
        component('file' + d['extension'], '拡張子')
    if kind == 'rename':
        if not d['root']:
            raise ValueError('対象フォルダを指定してください。')
        d['limit'] = int(d['limit']) if d['limit'] else None
        if d['limit'] is not None and d['limit'] < 1:
            raise ValueError('件数制限には1以上を指定してください。')
        if d['mode'] == '置換':
            if not d['old'] or d['old'] == d['new']:
                raise ValueError('置換前と置換後に異なる文字列を入力してください。')
            if any(c in d['old'] + d['new'] for c in '<>:"/\\|?*'):
                raise ValueError('置換文字列にパス区切りや使用できない記号が含まれています。')
        else:
            if re.compile(d['pattern']).groups != 3:
                raise ValueError('整形ルールには3つのキャプチャグループが必要です。')
    return d


def stocked_files(d, common, report=False):
    """選択サンプル・接尾辞配下のstocked直下を列挙する（移動はしない）。

    report=True なら進み具合を GUI へ通知する。サンプル直下と T 直下などの 2 段目までのフォルダを
    1 単位として数え、終わった単位の割合を % にする（BNAL@ が多いサンプルでも進みが見える）。"""
    root = common.server_path(d['server'], d['share'], d['experiment'])
    require_directory(root)
    samples = d['samples'] or common.list_subfolder_names(root)
    found = []
    def fail(error):
        raise error

    def collect(folder, files):
        if os.path.basename(folder).casefold() != 'stocked':
            return
        for name in sorted(files):
            old = os.path.join(folder, name)
            if os.path.isfile(old) and not os.path.islink(old):
                found.append((old, os.path.join(os.path.dirname(folder), name)))

    def listing(folder):
        with os.scandir(folder) as entries:
            entries = list(entries)
        return ([e.path for e in entries if e.is_dir(follow_symlinks=False)],
                [e.name for e in entries if e.is_file()])

    started = last = time.monotonic()
    units = []  # (フォルダ, 下までたどるか)
    for sample in samples:
        check_cancel()
        source = common.server_path(d['server'], d['share'], d['experiment'], sample, sample + d['suffix'])
        require_directory(source)
        dirs, files = listing(source)
        collect(source, files)
        for child in dirs:
            check_cancel()
            grand, child_files = listing(child)
            collect(child, child_files)
            units += [(path, True) for path in grand]
        if report:
            report_scan('stocked', 0, max(1, len(units)), len(found), started)
    for index, (folder, _) in enumerate(units, 1):
        for current, dirs, files in os.walk(folder, onerror=fail):
            check_cancel()
            collect(current, files)
        if report and (time.monotonic() - last >= 0.25 or index == len(units)):
            report_scan('stocked', index, len(units), len(found), started)
            last = time.monotonic()
    return sorted(found)


def restore_stocked(d, common):
    allowed = dict(stocked_files(d, common))
    selected = d.get('stocked_selected', [])
    if not selected:
        raise ValueError('取り出すファイルを選択してください。')
    if any(source not in allowed for source in selected):
        raise ValueError('stockedの内容が変わりました。再度一覧を確認してください。')
    for source in dict.fromkeys(selected):
        check_cancel()
        destination = allowed[source]
        if os.path.lexists(destination):
            print(f'移動スキップ（同名あり・stockedに残します）: {source} → {destination}')
            continue
        try:
            os.rename(source, destination)  # Windowsでは既存ファイルを上書きしない。
        except FileExistsError:
            print(f'移動スキップ（同名あり）: {source}')
        else:
            print(f'stockedから移動: {source} → {destination}')


def run_job(raw):
    # 既存スクリプトはimport時に実処理を開始しない。
    import create_folders
    import data_transfer_common as common
    import file_rename
    import rename_replace
    import transfer_copy

    d = validate(raw)
    kind = d['kind']
    if kind in ('sample_rename', 'sample_restore'):
        import hashlib
        import sample_rename
        settings = {k: v for k, v in d.items() if k != 'preview'}
        key = hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()
        preview_file = RENAME_LOGS / 'previews' / (key + '.json')
        if d.get('preview'):
            if kind == 'sample_restore':
                planned = sample_rename.restore_plan(d['history'])
            else:
                root = common.server_path(d['server'], d['share'], d['experiment'])
                planned = sample_rename.plan(root, d['folder'], d['old'], d['new'])
            if not planned['operations']:
                raise ValueError('変更対象がありません。フォルダ名と現サンプル名を確認してください。')
            for source, target in planned['operations'][:20]:
                check_cancel()
                print(f'{source}\n  → {target}')
            if len(planned['operations']) > 20:
                print('ログは先頭20件です。全件は中央の変更予定表で確認できます。')
            print(f'予定: {len(planned["operations"])}件（子から順に変更／復元は逆順）')
            sample_rename.save(preview_file, planned)
            print(PLAN_PREFIX + json.dumps(str(preview_file)), flush=True)
        else:
            planned = json.loads(preview_file.read_text(encoding='utf-8'))
            preview_file.unlink()
            if kind == 'sample_restore':
                sample_rename.restore(planned)
            else:
                sample_rename.execute(planned, RENAME_LOGS / 'samples')
        return
    if kind in ('copy', 'folders'):
        root = common.server_path(d['server'], d['share'], d['experiment'])
        required = root if kind == 'copy' else common.server_path(d['server'], d['share'])
        require_directory(required)
        samples = d['samples'] or common.list_subfolder_names(root)
        if not samples:
            raise ValueError('対象サンプルがありません。')
        if kind == 'folders':
            os.makedirs(root, exist_ok=True)
            for sample in samples:
                create_folders.fo_xx(d['server'], d['share'], d['experiment'], sample)
        else:
            if d.get('stocked_action') == 'restore':
                restore_stocked(d, common)
                d['preview'] = True
                print('\n=== 移動後のコピー予定を再確認 ===')
            destination_root = common.server_path(d['server'], d['destination'])
            require_directory(destination_root)
            if 'target_text' in d:
                copy_selected_targets(d, samples, common, create_folders)
                if d.get('preview'):
                    print('\nstockedの移動とコピー予定の再確認が完了しました。コピーは実行していません。'
                          if d.get('stocked_action') == 'restore' else
                          '\nコピー予定の確認が完了しました。ファイル・フォルダは変更していません。')
                elif d.get('target_bnal') and d.get('bnal_mode') == '一覧から選択':
                    print('\n同期用共有への送り出し終了。サンプルごとに「同期・移動」タブのタスクへ登録しました。'
                          '同期先に届いたものから自動で analysis へ入ります（このアプリを開いている間）。')
                else:
                    print('\n同期用共有へのコピー終了。同期完了の確認とanalysisへの移動は手動で行ってください。')
                return
            if d.get('preview'):
                raise ValueError('コピー予定の確認は、コピー対象のチェック項目から指定してください。')
            for sample in samples:
                source = common.server_path(d['server'], d['share'], d['experiment'], sample,
                                            sample + d['suffix'], d['subpath'])
                if not os.path.isdir(source):
                    raise ValueError(f'コピー元が見つかりません: {source}')
            transfer_copy.transfer(d['server'], d['share'], d['destination'],
                                   d['experiment'], samples, d['extension'],
                                   sample_suffix=d['suffix'], search_subpath=d['subpath'],
                                   keyword=d['keyword'] or None, extra_tree=d['tree'],
                                   dest_server=d['server'])
    elif kind == 'rename':
        if not os.path.isdir(d['root']):
            raise ValueError(f'対象フォルダにアクセスできません: {d["root"]}')
        if d['mode'] == '置換':
            rename_replace.replace_in_tree(d['root'], d['old'], d['new'],
                                           include_folders=d['include_folders'],
                                           dry_run=d['preview'], max_items=d['limit'])
        else:
            file_rename.rename_files(sorted(common.list_files_in_folder(d['root'])),
                                     pattern=d['pattern'], ext=d['extension'],
                                     dry_run=d['preview'], max_files=d['limit'])
    elif kind == 'undo':
        import csv
        with open(d['log'], encoding='utf-8', newline='') as stream:
            headers = csv.DictReader(stream).fieldnames or []
        if not {'old_path', 'new_path', 'renamed_at'}.issubset(headers):
            raise ValueError('名前変更の履歴CSVを指定してください。')
        rename_replace.undo_from_log(d['log'])
    print('\n処理終了。スキップや対象件数はログを確認してください。')


def copy_selected_targets(d, samples, common, create_folders):
    """選択したファイル群を元サーバーの同期共有へコピーする。"""
    import fnmatch
    if is_collect(d):
        return send_collect(d, samples, common)
    stocked = stocked_files({**d, 'samples': samples}, common, report=True)
    if stocked:
        print(f'\n【stockedに{len(stocked)}件あります・通常のコピー対象には含まれません】')
        for source, destination in stocked:
            conflict = '（同名あり・移動不可）' if os.path.lexists(destination) else ''
            print(f'  {source} → {destination} {conflict}')
        print('必要なファイルは「stockedを確認・取り出し」から移動し、コピー予定を再確認してください。')
    plans, plan_samples = [], []
    started = time.monotonic()
    for sample_index, sample in enumerate(samples):
        check_cancel()
        report_scan('samples', sample_index, len(samples), len(plans), started)
        source = common.server_path(d['server'], d['share'], d['experiment'], sample, sample + d['suffix'])
        require_directory(source)
        destination = common.server_path(d['server'], d['destination'], d['experiment'], sample, sample + d['suffix'])
        for key, _, subpath, extension in COPY_TARGETS:
            if not d.get('target_' + key):
                continue
            folder = os.path.join(source, subpath) if subpath else source
            try:
                require_directory(folder)
            except FileNotFoundError:
                print(f'対象なし（フォルダがありません）: {folder}')
                continue
            folders = [folder]
            if key == 'bnal':
                with os.scandir(folder) as entries:
                    folders = sorted(entry.path for entry in entries
                                     if entry.is_dir() and fnmatch.fnmatchcase(entry.name, 'BNAL@*'))
                if d.get('bnal_mode', 'すべて') == '一覧から選択':
                    selected_pairs = {tuple(pair) for pair in json.loads(d['bnal_selection'])}
                    folders = [path for path in folders if (sample, os.path.basename(path)) in selected_pairs]
                if not folders:
                    print(f'対象なし（BNAL@*）: {folder}')
            for selected in folders:
                target = os.path.join(destination, os.path.relpath(selected, source))
                plans.append((selected, target, extension))
                plan_samples.append(sample)
    if d.get('preview'):
        copy_count = skip_count = total_bytes = 0
        groups = []
        for source, destination, found in scan_folders(plans):
            rows = []
            for name, size, exists in found:
                if exists:
                    action = '既存・スキップ'
                    skip_count += 1
                else:
                    action = 'コピー'
                    copy_count += 1
                    total_bytes += size
                rows.append((action, name, size))
            if rows:
                groups.append((source, destination, rows))

        print('\n=== コピー予定の概要 ===')
        print(f'対象: {copy_count + skip_count}件')
        print(f'  コピー予定: {copy_count}件 / {format_file_size(total_bytes)}')
        print(f'  スキップ予定: {skip_count}件（コピー先に同名あり）')
        print(f'コピー元: //{d["server"]}/{d["share"]}/{d["experiment"]}')
        print(f'コピー先: //{d["server"]}/{d["destination"]}/{d["experiment"]}')
        print(f'サンプル: {", ".join(samples)} / 接尾辞: {d["suffix"]}')

        if copy_count + skip_count <= LIST_FILES_MAX:
            print('\n=== ファイル一覧 ===')
            for source, destination, rows in groups:
                print(f'\nコピー元フォルダ: {source}')
                print(f'コピー先フォルダ: {destination}')
                for index, (action, name, size) in enumerate(rows, start=1):
                    print(f'  {index:>3}. [{action}] {name}  ({format_file_size(size)})')
        else:
            # 何十万行もログに出すと画面が追いつかないため、フォルダごとの 1 行にまとめる。
            print(f'\n=== フォルダ一覧（{len(groups)}フォルダ・ファイルが{LIST_FILES_MAX}件を超えるためフォルダごとの件数） ===')
            print(f'コピー先: {os.path.commonpath([destination for _, destination, _ in groups])}')
            for index, (source, _, rows) in enumerate(groups, start=1):
                copies = [size for action, _, size in rows if action == 'コピー']
                print(f'  {index:>4}. {source}  コピー {len(copies)}件 / {format_file_size(sum(copies))}'
                      f'　スキップ {len(rows) - len(copies)}件')
        print('\n※「既存・スキップ」はコピー先に同名ファイルがあり、上書きしない項目です。')
        print('※確認だけではコピーしません。実行時には標準フォルダ構造も作成します。')
        print('※確認後にファイルが変わると、実行結果も変わる場合があります。')
        return
    def prepare():
        for sample in samples:
            create_folders.fo_xx(d['server'], d['destination'], d['experiment'], sample)
            destination = common.server_path(d['server'], d['destination'], d['experiment'], sample, sample + d['suffix'])
            for subpath in ('T', 'stocked', 'T/ANAL', 'T/stocked'):
                os.makedirs(os.path.join(destination, subpath), exist_ok=True)
    # 0 件の確認は予定づくりの一覧で行う（フォルダを読み直さない）
    copy_with_progress(plans, plan_samples, prepare=prepare, empty_error=(
        'コピー対象のファイルが0件です。周波数・Sample / Blank・コピー対象・BNAL選択を確認してください。'
        f'\nコピー元: //{d["server"]}/{d["share"]}/{d["experiment"]}'
        f'\nサンプル: {", ".join(samples)} / 接尾辞: {d["suffix"]}'))


def is_collect(d):
    """「メインサーバーへ集める」の入力: 10kHz Sample の T / BNAL@＊ だけを一覧から選んだコピー。"""
    return bool(d.get('target_bnal') and d.get('bnal_mode') == '一覧から選択' and d.get('suffix') == '_10k_Sample'
                and not any(d.get('target_' + key) for key, *_ in COPY_TARGETS if key != 'bnal'))


def send_collect(d, samples, common):
    """「メインサーバーへ集める」のステップ1。メインの実物を見て、メインへ入れる B@@ だけを送る。

    ファイルのまま: コピー元サーバーの中で同期用共有へコピーする（データはこの PC を通らない。1 件が大きいときに速い）。
    zip でまとめて: サンプルごとに、送る B@@ を無圧縮の zip 1 個にして同期用共有へ置く。
    同期ソフトが運ぶのはサンプルごとの zip 1 個になる（小さいファイル何万件のときに速い）。
    ・メインに同じ名前・同じ #番号がある B@@、メインの ANAL に無い番号、同名でサイズ違いは入れない（ステップ3と同じ決まり）
    ・前に「ファイルのまま」送って同期用共有に残っている B@@ は入れず、そのサンプルのタスクとして引き継ぐ
    ・同じ中身の zip がもうあればそれを使う（止めたあとの再実行は続きのサンプルから）
    zip を作る読み書きはこの PC を通るので、合計を rate_limit MB/s までにする。"""
    import hashlib
    import zipfile
    from collections import deque
    from concurrent.futures import ThreadPoolExecutor
    from database.fileops import collect_tasks as ct

    def path_of(server, share, *parts):
        return Path(common.server_path(server, share, *[str(part).replace('\\', '/') for part in parts]))

    server, share, sync, main_server = d['server'], d['share'], d['destination'], d['dest_server']
    wanted = set(samples)
    pairs = [tuple(p) for p in json.loads(d['bnal_selection']) if p[0] in wanted]
    if not pairs:
        raise ValueError('選んだサンプルに BNAL@ の選択がありません。')

    def survey(pair):
        """One BNAL@: its B@@ on the source, which are already loose on the sync share, and step 3's verdict."""
        rel = ct.bnal_rel(d['experiment'], *pair)
        files = {}
        with os.scandir(path_of(server, share, rel)) as entries:
            for entry in entries:
                name = entry.name
                if entry.is_file() and name.upper().startswith('B@@') and name.lower().endswith('.tdms'):
                    info = entry.stat()
                    files[name] = (info.st_size, info.st_mtime)
        loose, _ = ct._b_files(path_of(server, sync, rel))
        rest = {name: size for name, (size, _) in files.items() if name not in loose}
        probe = dict(server=server, experiment=d['experiment'], dest_server=main_server, sync_share=sync,
                     pairs=[list(pair)], manifest={ct.pair_key(pair): rest})
        plan = ct.plan_finish(probe, path_of)
        return pair, files, [n for n in files if n in loose], plan['rows'][0], plan['problems']

    started = last = time.monotonic()
    surveyed = []
    pool = ThreadPoolExecutor(max_workers=COPY_WORKERS)
    try:
        for index, result in enumerate(pool.map(survey, pairs), 1):
            check_cancel()
            surveyed.append(result)
            if time.monotonic() - last >= 0.25 or index == len(pairs):
                report_scan('files', index, len(pairs), sum(len(r[1]) for r in surveyed), started)
                last = time.monotonic()
    except BaseException:
        pool.shutdown(wait=False, cancel_futures=True)
        raise
    pool.shutdown()

    by_sample = {}
    for pair, files, loose, row, problems in surveyed:
        entry = by_sample.setdefault(pair[0], dict(members=[], loose=[], loose_files=0, problems=[],
                                                   counts=dict(same=0, duplicate=0, conflict=0, orphan=0)))
        entry['members'] += [(pair, name, files[name][0], files[name][1]) for name in sorted(row['move'])]
        if loose:
            entry['loose'].append(pair)
        for key in entry['counts']:
            entry['counts'][key] += len(row[key])
        entry['problems'] += problems
        entry['loose_files'] += len(loose)
    order = list(dict.fromkeys(p[0] for p in pairs))
    send = sum(len(by_sample[s]['members']) for s in order)
    send_bytes = sum(m[2] for s in order for m in by_sample[s]['members'])
    loose_files = sum(by_sample[s]['loose_files'] for s in order)
    counts = {key: sum(by_sample[s]['counts'][key] for s in order) for key in ('same', 'duplicate', 'conflict', 'orphan')}
    no_main = [s for s in order if any('T フォルダがありません' in p for p in by_sample[s]['problems'])]
    zipping = d.get('send_mode') == 'zip'
    print('\n=== zip で送る予定（サンプルごとに zip 1 個） ===' if zipping else
          '\n=== ファイルのまま送る予定（コピー元サーバーの中でコピー・この PC は通りません） ===')
    print(f'コピー予定: {send}件 / {format_file_size(send_bytes)}')
    print(f'スキップ予定: {sum(counts.values()) + loose_files}件')
    print(f'  すでに同期用共有にある（前に送った分・そのままタスクに引き継ぎ）: {loose_files}件')
    print(f'  メインに同じ名前あり: {counts["same"]}件 / 同じ #番号あり: {counts["duplicate"]}件')
    print(f'  メインに同じ名前でサイズ違い（送らない・要確認）: {counts["conflict"]}件')
    print(f'  メインの ANAL に無い #番号（送らない）: {counts["orphan"]}件')
    if no_main:
        print(f'  メインにサンプルの T フォルダが無い（送らない）: {"、".join(no_main)}')
    if zipping:
        print(f'コピー元: //{server}/{share}/{d["experiment"]}　→ zip の置き場: //{server}/{sync}/{d["experiment"]}/<サンプル>/')
        print(f'同期先（メイン）: {main_server}　この PC を通る読み書きの上限: '
              + (f'{d["rate_limit"]:g} MB/s' if d['rate_limit'] else 'なし'))
    else:
        print(f'コピー元: //{server}/{share}/{d["experiment"]}　→ //{server}/{sync}/{d["experiment"]}（{main_server} へ同期）')
    average = send_bytes / send if send else 0
    if zipping and average >= 2 * 1024 * 1024:
        print(f'※ 1 件が平均 {format_file_size(average)} と大きいので、送り方「ファイルのまま」のほうが速く済みます'
              '（zip はこの PC を通り、速度上限がかかります）。')
    elif not zipping and send >= 2000 and average < 1024 * 1024:
        print(f'※ 1 件が平均 {format_file_size(average)} と小さいファイルが多いので、「zip でまとめて」のほうが同期が速いかもしれません。')
    for sample in order:
        e = by_sample[sample]
        print(f'  {sample}: {"zip" if zipping else "送る"} {len(e["members"])}件 / {format_file_size(sum(m[2] for m in e["members"]))}'
              + (f'　引き継ぎ {e["loose_files"]}件' if e['loose_files'] else '')
              + (f'　送らない {sum(e["counts"].values())}件' if sum(e['counts'].values()) else ''))
    if d.get('preview'):
        return

    def nothing_to_send(sample, e):
        if e['counts']['conflict'] or e['counts']['orphan'] or sample in no_main:
            print(f'{sample}: 送れるものはありません。メインに入れられないもの（上の「送らない」）があるので確認してください。')
        else:
            print(f'{sample}: ✔ メイン（{main_server}）の analysis にすべてそろっています。この作業は完了です。')
            sample_done(sample, mode='complete')

    if not zipping:
        plans, plan_samples, only = [], [], {}
        for sample in order:
            e = by_sample[sample]
            targets = list(dict.fromkeys([m[0] for m in e['members']] + e['loose']))
            if not targets:
                nothing_to_send(sample, e)
                continue
            for pair in targets:
                rel = ct.bnal_rel(d['experiment'], *pair)
                source = str(path_of(server, share, rel))
                plans.append((source, str(path_of(server, sync, rel)), '.tdms'))
                plan_samples.append(sample)
                only[source] = {m[1] for m in e['members'] if m[0] == pair}
        if plans:   # サンプルの分が済むたびに（前に送った分だけのサンプルはすぐに）タスクへ登録される
            copy_with_progress(plans, plan_samples, only=only)
        return

    limit = ct.RateLimit(d['rate_limit'])
    done = completed = made = 0
    started = time.monotonic()
    last = 0.0

    def report(force=False):
        nonlocal last
        now = time.monotonic()
        if force or now - last >= 0.25:
            print(PROGRESS_PREFIX + json.dumps(dict(done=done, total=send_bytes, completed=completed, count=send,
                  skipped=sum(counts.values()) + loose_files, elapsed=now - started)), flush=True)
            last = now

    def read(member):
        pair, name, size, _ = member
        with open(path_of(server, share, ct.bnal_rel(d['experiment'], *pair), name), 'rb') as stream:
            data = stream.read()
        limit.take(len(data))
        return data

    report(True)
    for sample in order:
        check_cancel()
        e = by_sample[sample]
        if e['loose']:
            sample_done(sample, mode='files', pairs=[list(p) for p in e['loose']])
        members = e['members']
        if not members:
            if e['loose']:
                print(f'{sample}: zip で送るものはありません。前に送った {e["loose_files"]}件をタスクに引き継ぎました。')
            else:
                nothing_to_send(sample, e)
            continue
        digest = hashlib.sha1(json.dumps([[list(m[0]), m[1], m[2]] for m in members]).encode()).hexdigest()[:10]
        name = f'{sample}__BNAL-{digest}.zip'
        folder = path_of(server, sync, d['experiment'], sample)
        target = folder / name
        os.makedirs(folder, exist_ok=True)
        if target.exists():
            with zipfile.ZipFile(target) as existing:
                names = set(existing.namelist())
            if not all(f'{m[0][1]}/{m[1]}' in names for m in members):
                raise ValueError(f'同じ名前で中身の違う zip があります。確認してください: {target}')
            print(f'{sample}: 同じ中身の zip がもう同期用共有にあるので、それを使います（{name}）。')
            done += sum(m[2] for m in members)
            completed += len(members)
        else:
            with os.scandir(folder) as entries:
                for entry in entries:
                    if (entry.name.startswith('.fileops-') and entry.name.endswith(name + '.part')
                            and time.time() - entry.stat().st_mtime > STALE_PART_SECONDS):
                        os.unlink(entry.path)
            temporary = folder / f'.fileops-{os.urandom(4).hex()}-{name}.part'
            try:
                with open(temporary, 'xb', buffering=4 * 1024 * 1024) as stream, \
                        zipfile.ZipFile(stream, 'w', zipfile.ZIP_STORED, allowZip64=True) as archive, \
                        ThreadPoolExecutor(max_workers=COPY_WORKERS) as readers:
                    window = deque()
                    queue_items = iter(members)
                    for item in queue_items:      # keep a few reads ahead, write in order
                        window.append((item, readers.submit(read, item)))
                        if len(window) >= COPY_WORKERS * 4:
                            break
                    while window:
                        check_cancel()
                        (pair, member, size, mtime), future = window.popleft()
                        nxt = next(queue_items, None)
                        if nxt is not None:
                            window.append((nxt, readers.submit(read, nxt)))
                        data = future.result()
                        if len(data) != size:
                            raise OSError(errno.EIO, '読み取り中にファイルの大きさが変わりました', member)
                        stamp = time.localtime(max(mtime, 315532800))[:6]   # zip は 1980 年以降
                        archive.writestr(zipfile.ZipInfo(f'{pair[1]}/{member}', stamp), data)
                        limit.take(len(data))
                        done += size
                        completed += 1
                        report()
                os.rename(temporary, target)
            except BaseException:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
                raise
            made += 1
            print(f'{sample}: zip を作りました（{len(members)}件 / {format_file_size(target.stat().st_size)}）: {target}')
        manifest = {}
        for pair, member, size, _ in members:
            manifest.setdefault(ct.pair_key(pair), {})[member] = size
        zipped = list(dict.fromkeys(m[0] for m in members))
        sample_done(sample, mode='zip', pairs=[list(p) for p in zipped], manifest=manifest,
                    zip=dict(sample=sample, name=name, size=target.stat().st_size))
        report(True)
    report(True)
    print(f'コピーしたファイル: {completed}件 / スキップ: {sum(counts.values()) + loose_files}件（zip {made}個を作成）')


if __name__ == '__main__':
    if '--worker' in sys.argv:
        try:
            run_job(json.load(sys.stdin))
        except JobCancelled as exc:
            print(str(exc), flush=True)
            sys.exit(2)
        except Exception as exc:
            print(ERROR_PREFIX + json.dumps(describe_error(exc), ensure_ascii=False), flush=True)
            traceback.print_exc()
            sys.exit(1)
    else:
        sys.exit('実験ファイルDB（python database/app.py）の「ファイル操作」タブから使います。')
