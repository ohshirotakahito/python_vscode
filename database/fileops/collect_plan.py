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
    """サンプルごとのメインサーバーの初期値: analysis 共有の ANAL が最も多いサーバー（解析ファイルが揃っている所）。

    同じなら BNAL（#番号）が多いサーバー、それも同じなら名前順。"""
    anal = defaultdict(lambda: defaultdict(int))
    bnal = defaultdict(lambda: defaultdict(int))
    for occurrences in _occurrences(rows).values():
        for row in occurrences:
            if row['server']:
                key = row['experiment'], row['sample']
                if row['share'].casefold() == MAIN_SHARE:
                    anal[key][row['server']] = max(anal[key][row['server']], row.get('anal_tdms') or 0)
                bnal[key][row['server']] += distinct(row) or 0
    return {key: sorted(by_server, key=lambda s: (-anal[key].get(s, 0), -by_server[s], s))[0]
            for key, by_server in bnal.items()}


def anal_by_share(samples):
    """(experiment, sample, server) -> ANAL (+ANAL/stocked) of that server's analysis share, from rack_samples rows."""
    out = {}
    for r in samples:
        server, share = split_root(r.get('root'))
        if server and share.casefold() == MAIN_SHARE and r.get('anal_tdms') is not None:
            out[(r['experiment'], r['sample'], server)] = r['anal_tdms'] + (r.get('anal_stocked_tdms') or 0)
    return out


def overall_main(rows, keys=None, anal=None):
    """One main server for every shown sample: the one whose analysis share holds the most ANAL in all
    (解析ファイルが最も集まっている所; anal = anal_by_share()), then the most finished targets, then the name.
    keys limits the samples ((experiment, sample)). None when nothing is found."""
    keys = keys if keys is not None else {(r['experiment'], r['sample']) for r in rows}
    total = defaultdict(int)
    for (experiment, sample, server), count in (anal or {}).items():
        if (experiment, sample) in keys:
            total[server] += count
    finished = defaultdict(set)
    for occurrences in _occurrences(rows).values():
        for row in occurrences:
            key = row['experiment'], row['sample']
            if row['server'] and key in keys:
                total.setdefault(row['server'], 0)
                if is_complete(row):
                    finished[row['server']].add((key, row['target']))
    if not total:
        return None
    return sorted(total, key=lambda s: (-total[s], -len(finished[s]), s))[0]


def plan_collect(rows, mains, include_partial=False, scope=None, anal=None, in_progress=()):
    """BNAL@ ごとの予定行。

    mains: (experiment, sample) -> メインサーバー名。
    scope: 対象を絞る述語 f(experiment, sample, target)（None は全部）。
    anal: anal_by_share() の結果（保存済みのサンプル情報）。あれば、メインの analysis にそのサンプルが無いときは送らない。
    in_progress: File Ops の同期・移動タスクに入っている (experiment, sample, target)。二重に送らない。
    戻り値の各行: action='copy'（コピー予定）または 'skip'（理由つき）。"""
    order = {}
    for row in rows:
        order.setdefault((row['experiment'], row['sample'], row['target']), len(order))
    found = _occurrences(rows)
    share_anal = dict(anal or {})   # (experiment, sample, server) -> ANAL of its analysis share
    for occurrences in found.values():
        for o in occurrences:
            if o['server'] and o['share'].casefold() == MAIN_SHARE and o.get('anal_tdms'):
                share_anal.setdefault((o['experiment'], o['sample'], o['server']), o['anal_tdms'])
    plan = []
    for key in sorted(order, key=order.get):
        experiment, sample, target = key
        if scope is not None and not scope(experiment, sample, target):
            continue
        main = mains.get((experiment, sample))
        occurrences = found.get(key, [])
        if key in in_progress:
            plan.append(dict(experiment=experiment, sample=sample, target=target, main=main or '', source='',
                             source_server='', source_share='', bnal=None, anal=None, note='', action='skip',
                             reason='タスク進行中（File Ops の同期・移動）'))
            continue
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
        if anal is not None and not share_anal.get((experiment, sample, main)):
            plan.append(dict(base, action='skip', reason=f'メインの analysis にこのサンプルの ANAL が無い（{main}）'))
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
        main_anal_count = share_anal.get((experiment, sample, main))
        if main_anal_count and best.get('anal_tdms') and main_anal_count != best['anal_tdms']:
            notes.append(f"ANAL数が違う（元 {best['anal_tdms']} / メイン {main_anal_count}）")
        if best.get('rerun'):
            notes.append(f"コピー元に重複B@@ {best['rerun']}件（同じ#番号が2つ以上。両方コピーされます）")
        base['note'] = '　'.join(notes)
        bnal, anal = distinct(best), best.get('anal_tdms')
        main_count = distinct(main_row) if main_row is not None else None
        main_anal = share_anal.get((experiment, sample, main))
        if main_count and bnal is not None and main_count >= bnal:
            # メインにコピー元と同じ数以上の B@@ がある（集めた後）: 足りない番号はメインで BNAL を解析する
            plan.append(dict(base, action='skip',
                             reason=f"メインに集約済み（{main_count}/{main_row.get('anal_tdms') or main_anal or '?'}・足りない番号はメインで BNAL）"))
        elif main_anal and anal and anal > main_anal:
            # コピー元の ANAL の方が多い: メインの ANAL に無い #番号の B@@ ができる（メインの選び方を確認）
            plan.append(dict(base, action='skip',
                             reason=f'コピー元の ANAL の方が多い（元 {anal} / メイン {main_anal}）：メインを確認'))
        elif main_count:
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
