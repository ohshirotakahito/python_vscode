"""Database-owned inventory discovery, callable by other applications as a process."""
import argparse
import json
import sqlite3
import sys
import threading
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from shared import catalog, rack_store
from database.scan_lock import ScanLock


def share_name(source):
    return source['root'].replace('\\', '/').rstrip('/').split('/')[-1]


def targets(path, group=None, analysis_only=False):
    sources = {catalog.root_identity(f'//{server}/{share}'): dict(
        server=server, root=f'//{server}/{share}', kind='analysis')
        for server, share in rack_store.ANALYSIS_GROUPS}
    if Path(path).exists():
        with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='rack_roots'").fetchone():
                for root, server in db.execute('SELECT root, server FROM rack_roots'):
                    sources[catalog.root_identity(root)] = dict(root=root, server=server, kind='analysis')
    result = list(sources.values())
    if group:
        result = [source for source in result if rack_store.group_label(source['server'], share_name(source)) == group]
    if analysis_only:  # the shares where analyses run (the others are copies that rarely change)
        result = [source for source in result if share_name(source).casefold() == 'analysis']
    if not result:
        raise ValueError('更新対象のサーバー共有が見つかりません。')
    return result


def refresh(path, sources, cancel, emit, quick=False):
    lock = ScanLock('シグナル解析からのサーバー一覧更新')
    if not lock.acquire():
        raise RuntimeError(f'ほかのサーバー調査が実行中です。終了後に再実行してください。\n{lock.holder()}')
    def scan_one(source):
        """None when cancelled (the share is left out of the results, as before)."""
        if cancel.is_set():
            return None
        emit('progress', f"{source['server']} {source['root']} を調査中")
        try:
            last = []

            def report(event, value):
                if event == 'progress':
                    last[:] = [value]
                    emit(event, f"{source['server']}/{share_name(source)}: {value}")
            count = rack_store.scan_group(source, path, cancel, report, quick=quick)
            # quick: the last progress line is the summary with the unchanged / re-read numbers
            return f"{source['root']}: " + (last[0] if quick and last else f'{count}サンプル')
        except catalog.ScanCancelled:
            return None
        except Exception as exc:
            return f"{source['root']}: 取得失敗（前回記録を保持）: {exc}"
    try:
        # the servers at the same time, the shares of one server one after another
        done = rack_store.per_server(list(sources), lambda source: source['server'], scan_one)
        results = [result for _, result, _ in done if result]
        emit('done', ('中止しました。取得済みのサンプルは保存しました。\n' if cancel.is_set() else 'サーバー調査が終了しました。\n') + '\n'.join(results))
    finally:
        lock.release()


def main():
    sys.stdout.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', required=True)
    parser.add_argument('--group')
    parser.add_argument('--quick', action='store_true',
                        help='re-list only samples whose T / ANAL / stocked folder times changed')
    parser.add_argument('--analysis-only', action='store_true', help='only the */analysis shares')
    args = parser.parse_args()
    cancel = threading.Event()

    def read_cancel():
        for line in sys.stdin:
            if line.strip() == 'cancel':
                cancel.set()
    threading.Thread(target=read_cancel, daemon=True).start()

    printing = threading.Lock()  # the scan threads of several servers report at the same time: whole lines only

    def emit(event, message):
        with printing:
            print(json.dumps(dict(event=event, message=message), ensure_ascii=False), flush=True)
    try:
        refresh(args.db, targets(args.db, args.group, args.analysis_only), cancel, emit, quick=args.quick)
    except Exception as exc:
        emit('error', str(exc))
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
