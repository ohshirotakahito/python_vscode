"""BNAL をメインサーバーへ集める予定（④ Progress → ⑤ File Ops のファイルコピーへ渡す）。

サーバー間のやり取りは3ステップ:
  1. コピー元サーバー上の同期用共有（例 //Rackstation/RT_server）へコピー  ← ここで作る予定を File Ops で実行
  2. 同期先（メインサーバー）に全部届いたかを確認
  3. 同期先で analysis の所定の場所へ移す

ここではステップ1の予定だけを作る（サーバーには接続しない。DB に保存済みの件数から判断する）。
rows は bnal_progress.build_progress の明細行（experiment, sample, target, group, root, anal_tdms, bnal_tdms …）。
"""
from collections import defaultdict

try:
    from .jobs import COPY_SERVERS
except ImportError:
    from jobs import COPY_SERVERS

MAIN_SHARE = 'analysis'
SUFFIX = '_10k_Sample'   # BNAL進捗が扱うのは <sample>_10k_Sample/T だけ


def split_root(root):
    """'\\\\QTserver\\analysis' -> ('QTserver', 'analysis')。サーバー直下の共有でなければ (None, None)。"""
    parts = [p for p in str(root or '').replace('\\', '/').split('/') if p]
    if not str(root or '').replace('\\', '/').startswith('//') or len(parts) != 2:
        return None, None
    server = next((name for name in COPY_SERVERS if name.casefold() == parts[0].casefold()), None)
    return (server, parts[1]) if server else (None, None)


def _occurrences(rows):
    """(experiment, sample, target) -> [row with server/share]（保存済み BNAL@ がある共有だけ）。"""
    found = defaultdict(list)
    for row in rows:
        if row.get('tag') == 'extra' or not row.get('root'):
            continue
        server, share = split_root(row['root'])
        found[(row['experiment'], row['sample'], row['target'])].append(dict(row, server=server, share=share))
    return found


def distinct(row):
    """BNAL@ の #番号の数（同じ #番号の B@@ が複数ある再解析分を除く）。未計数は None。"""
    if 'bnal_count' in row:   # BNAL進捗の数え方（ANAL 混在の共有はファイル数）に合わせる
        return row['bnal_count']
    bnal = row.get('bnal_tdms')
    return None if bnal is None else bnal - (row.get('rerun') or 0)


def is_complete(row):
    """ANAL の #番号がすべて B@@ になっている（再解析の重複があっても完了）。"""
    anal = row.get('anal_tdms')
    return bool(anal) and distinct(row) == anal and row.get('base_ok', True)


def _done_text(row):
    rerun = row.get('rerun') or 0
    return f'（重複B@@ {rerun}件）' if rerun else ''


def default_mains(rows):
    """サンプルごとのメインサーバーの初期値: BNAL TDMS が最も多いサーバー（同数なら名前順）。"""
    totals = defaultdict(lambda: defaultdict(int))
    for occurrences in _occurrences(rows).values():
        for row in occurrences:
            if row['server']:
                totals[(row['experiment'], row['sample'])][row['server']] += distinct(row) or 0
    return {key: sorted(by_server.items(), key=lambda item: (-item[1], item[0]))[0][0]
            for key, by_server in totals.items()}


def plan_collect(rows, mains, include_partial=False, scope=None):
    """BNAL@ ごとの予定行。

    mains: (experiment, sample) -> メインサーバー名。
    scope: 対象を絞る述語 f(experiment, sample, target)（None は全部）。
    戻り値の各行: action='copy'（コピー予定）または 'skip'（理由つき）。"""
    order = {}
    for row in rows:
        order.setdefault((row['experiment'], row['sample'], row['target']), len(order))
    found = _occurrences(rows)
    plan = []
    for key in sorted(order, key=order.get):
        experiment, sample, target = key
        if scope is not None and not scope(experiment, sample, target):
            continue
        main = mains.get((experiment, sample))
        occurrences = found.get(key, [])
        base = dict(experiment=experiment, sample=sample, target=target, main=main or '',
                    source='', source_server='', source_share='', bnal=None, anal=None, note='')
        if main is None:
            plan.append(dict(base, action='skip', reason='メインサーバー未定（BNAL@なし）'))
            continue
        at_main = [o for o in occurrences if o['server'] == main and o['share'].casefold() == MAIN_SHARE]
        same_server = [o for o in occurrences if o['server'] == main and o['share'].casefold() != MAIN_SHARE]
        others = [o for o in occurrences if o['server'] != main]
        main_row = max(at_main, key=lambda o: o.get('bnal_tdms') or 0, default=None)
        if main_row is not None:
            base.update(main_bnal=main_row.get('bnal_tdms'), main_anal=main_row.get('anal_tdms'))
        done_at_main = next((o for o in at_main if is_complete(o)), None)
        if done_at_main is not None:
            plan.append(dict(base, action='skip', reason='メインで完了済み' + _done_text(done_at_main),
                             bnal=distinct(done_at_main), anal=done_at_main.get('anal_tdms')))
            continue
        if not occurrences:
            plan.append(dict(base, action='skip', reason='未着手'))
            continue
        movable = [o for o in others if o['server']]
        if not movable:
            reason = ('メインの別共有にあり（同じサーバー内で移動）' if same_server
                      else '登録外の共有（File Opsでは扱えません）' if others else 'メインだけにあり（未完了）')
            plan.append(dict(base, action='skip', reason=reason))
            continue
        best = sorted(movable, key=lambda o: (is_complete(o), distinct(o) or 0), reverse=True)[0]
        base.update(source=f"{best['server']}/{best['share']}", source_server=best['server'],
                    source_share=best['share'], bnal=distinct(best), anal=best.get('anal_tdms'))
        notes = []
        if main_row is not None and main_row.get('anal_tdms') and best.get('anal_tdms') \
                and main_row['anal_tdms'] != best['anal_tdms']:
            notes.append(f"ANAL数が違う（元 {best['anal_tdms']} / メイン {main_row['anal_tdms']}）")
        if best.get('rerun'):
            notes.append(f"コピー元に重複B@@ {best['rerun']}件（同じ#番号が2つ以上。両方コピーされます）")
        base['note'] = '　'.join(notes)
        bnal, anal = distinct(best), best.get('anal_tdms')
        main_count = distinct(main_row) if main_row is not None else None
        if main_count:
            # メインにも途中までの（または超過の）B@@ がある: 同じ #番号を別の時刻で作ったものが重なり、
            # analysis へ移すときに重複になる。どちらを使うか決めてから扱う
            plan.append(dict(base, action='skip',
                             reason=f"メインにも B@@ {main_count}/{main_row.get('anal_tdms') or '?'} あり（#番号が重なるため要確認）"))
        elif bnal is not None and anal and bnal > anal:
            plan.append(dict(base, action='skip', reason='超過・要確認'))
        elif is_complete(best):
            plan.append(dict(base, action='copy', reason='完了 → メインへ'))
        elif include_partial and bnal:
            plan.append(dict(base, action='copy', reason=f'未完了（{bnal}/{anal or "?"}）も送る'))
        else:
            plan.append(dict(base, action='skip',
                             reason='未計数' if bnal is None else f'コピー元も未完了（{bnal}/{anal or "?"}）'))
    return plan


def copy_jobs(plan_rows):
    """File Ops のファイルコピー1回分ずつにまとめる（コピー元サーバー・共有・プロジェクト・同期先ごと）。"""
    jobs = {}
    for row in plan_rows:
        if row['action'] != 'copy':
            continue
        key = row['source_server'], row['source_share'], row['experiment'], row['main']
        job = jobs.setdefault(key, dict(server=key[0], share=key[1], experiment=key[2], dest_server=key[3],
                                        samples=[], pairs=[]))
        if row['sample'] not in job['samples']:
            job['samples'].append(row['sample'])
        pair = [row['sample'], 'BNAL@' + row['target']]
        if pair not in job['pairs']:
            job['pairs'].append(pair)
    return sorted(jobs.values(), key=lambda j: (j['dest_server'], j['server'], j['share'], j['experiment']))


def describe_job(job):
    samples = job['samples']
    names = '、'.join(samples[:3]) + (f' ほか{len(samples) - 3}' if len(samples) > 3 else '')
    return (f"{job['server']}/{job['share']} → {job['dest_server']}　{job['experiment']}　"
            f"サンプル {len(samples)}（{names}）　BNAL@ {len(job['pairs'])}")
