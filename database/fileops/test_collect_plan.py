import unittest

from database.fileops import collect_plan as cp


def row(server, target, bnal, anal=30, share='analysis', sample='KSN1', experiment='Kumamoto', **extra):
    return dict(experiment=experiment, sample=sample, target=target, group=f'{server}/{share}',
                root=f'\\\\{server}\\{share}', anal_tdms=anal, bnal_tdms=bnal, tag='complete', **extra)


def unstarted(target, sample='KSN1', experiment='Kumamoto'):
    return dict(experiment=experiment, sample=sample, target=target, group='—', anal_tdms=30, bnal_tdms=None,
                tag='unstarted')


class SplitRootTest(unittest.TestCase):
    def test_server_share(self):
        self.assertEqual(cp.split_root('\\\\qtserver\\analysis'), ('QTserver', 'analysis'))
        self.assertEqual(cp.split_root('//Rackstation/backup/'), ('Rackstation', 'backup'))

    def test_unknown(self):
        self.assertEqual(cp.split_root('D:\\data\\analysis'), (None, None))
        self.assertEqual(cp.split_root('\\\\Other\\analysis'), (None, None))
        self.assertEqual(cp.split_root('\\\\QTserver\\analysis\\deep'), (None, None))


class PlanTest(unittest.TestCase):
    def test_default_main_is_server_with_most_bnal(self):
        rows = [row('QTserver', 'a', 30), row('QTserver', 'b', 30), row('QDserver', 'c', 30)]
        self.assertEqual(cp.default_mains(rows), {('Kumamoto', 'KSN1'): 'QTserver'})

    def test_complete_elsewhere_is_copied_and_main_complete_skipped(self):
        rows = [row('QTserver', 'a', 30), row('QDserver', 'a', 30),
                row('QDserver', 'b', 30), row('QTserver', 'b', 0),
                row('Rackstation', 'c', 12), unstarted('d')]
        plan = {r['target']: r for r in cp.plan_collect(rows, {('Kumamoto', 'KSN1'): 'QTserver'})}
        self.assertEqual((plan['a']['action'], plan['a']['reason']), ('skip', 'メインで完了済み'))
        self.assertEqual((plan['b']['action'], plan['b']['source']), ('copy', 'QDserver/analysis'))
        self.assertEqual(plan['c']['action'], 'skip')
        self.assertEqual(plan['d']['reason'], '未着手')

    def test_partial_only_when_asked(self):
        rows = [row('QTserver', 'x', 30), row('Rackstation', 'c', 12)]
        mains = {('Kumamoto', 'KSN1'): 'QTserver'}
        plan = {r['target']: r for r in cp.plan_collect(rows, mains, include_partial=True)}
        self.assertEqual(plan['c']['action'], 'copy')

    def test_prefers_complete_source_and_flags_anal_difference(self):
        rows = [row('QTserver', 't', 0, anal=31), row('Rackstation', 't', 20), row('QDserver', 't', 30)]
        plan = cp.plan_collect(rows, {('Kumamoto', 'KSN1'): 'QTserver'})[0]
        self.assertEqual((plan['action'], plan['source_server']), ('copy', 'QDserver'))
        self.assertIn('ANAL数が違う', plan['note'])

    def test_main_with_some_b_is_not_overwritten_by_copies(self):
        # KUHCC26: main 26/108, Rackstation 26/26 (the same numbers); KUHCC27: main 114/113 (excess)
        rows = [row('QTserver', 'a', 26, anal=108), row('Rackstation', 'a', 26, anal=26, share='archive'),
                row('QTserver', 'b', 114, anal=113), row('Rackstation', 'b', 41, anal=41, share='archive')]
        plan = {r['target']: r for r in cp.plan_collect(rows, {('Kumamoto', 'KSN1'): 'QTserver'})}
        self.assertEqual(plan['a']['action'], 'skip')
        self.assertIn('メインにも B@@ 26/108', plan['a']['reason'])
        self.assertIn('メインにも B@@ 114/113', plan['b']['reason'])

    def test_same_server_other_share_and_excess(self):
        rows = [row('QTserver', 'a', 30, share='backup'), row('QDserver', 'e', 40)]
        plan = {r['target']: r for r in cp.plan_collect(rows, {('Kumamoto', 'KSN1'): 'QTserver'})}
        self.assertIn('同じサーバー内', plan['a']['reason'])
        self.assertEqual(plan['e']['reason'], '超過・要確認')

    def test_reruns_count_as_complete(self):
        # KUHCC21: 58 ANAL, 116 B@@ = every #番号 twice on the main and on Rackstation; QD is part way
        rows = [row('QTserver', 't', 116, anal=58, rerun=58), row('Rackstation', 't', 116, anal=58, rerun=58,
                                                                   share='archive'),
                row('QDserver', 't', 43, anal=58), row('QDserver', 'u', 60, anal=58, rerun=2)]
        plan = {r['target']: r for r in cp.plan_collect(rows, {('Kumamoto', 'KSN1'): 'QTserver'})}
        self.assertEqual(plan['t']['action'], 'skip')
        self.assertEqual(plan['t']['reason'], 'メインで完了済み（重複B@@ 58件）')
        self.assertEqual((plan['u']['action'], plan['u']['bnal']), ('copy', 58))
        self.assertIn('重複B@@ 2件', plan['u']['note'])

    def test_scope_and_jobs(self):
        rows = [row('QDserver', 'a', 30), row('QDserver', 'b', 30), row('Rackstation', 'a', 30, sample='KSN2'),
                row('QDserver', 'a', 30, sample='KSN3'), row('QTserver', 'z', 30), row('QTserver', 'z', 30, sample='KSN2'),
                row('QTserver', 'z', 30, sample='KSN3')]
        mains = cp.default_mains(rows)
        self.assertEqual(mains[('Kumamoto', 'KSN1')], 'QDserver')
        mains = {key: 'QTserver' for key in mains}
        plan = cp.plan_collect(rows, mains, scope=lambda e, s, t: t == 'a')
        self.assertEqual({r['target'] for r in plan}, {'a'})
        jobs = cp.copy_jobs(plan)
        self.assertEqual(len(jobs), 2)
        qd = next(j for j in jobs if j['server'] == 'QDserver')
        self.assertEqual(qd['samples'], ['KSN1', 'KSN3'])
        self.assertEqual(qd['pairs'], [['KSN1', 'BNAL@a'], ['KSN3', 'BNAL@a']])
        self.assertEqual(qd['dest_server'], 'QTserver')
        self.assertIn('QDserver/analysis → QTserver', cp.describe_job(qd))


if __name__ == '__main__':
    unittest.main()
