import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1])]
import ex_info_pick  # noqa: E402


def ledger(directory):
    data = {
        'projects': [dict(key='p1', name='Suzuki_20260708', owner_names=['Suzuki'], active=True),
                     dict(key='p2', name='Old', owner_names=[], active=False)],
        'samples': [dict(key='s1', project_key='p1', name='GA1', medium='H2O', active=True),
                    dict(key='s2', project_key='p1', name='Kme3_pH12', active=True),
                    dict(key='s3', project_key='p2', name='GA1', active=True)],
        'locations': [dict(sample_key='s1', root_path='\\\\Rackstation\\analysis\\', experiment_folder='Suzuki_20260708', sample_folder='GA1'),
                      dict(sample_key='s1', root_path='\\\\Rackstation\\archive', experiment_folder='Suzuki_20260708', sample_folder='GA1'),
                      dict(sample_key='s2', root_path='\\\\Rackstation\\analysis', experiment_folder='Suzuki_20260708', sample_folder='Kme3_pH12', is_main=True),
                      dict(sample_key='s3', root_path='\\\\Rackstation\\analysis', experiment_folder='Old', sample_folder='GA1'),
                      dict(sample_key='s2', root_path='', experiment_folder='x', sample_folder='y')],
    }
    path = Path(directory) / 'ex_info.json'
    path.write_text(json.dumps(data), encoding='utf-8')
    return path


class ExInfoPickTest(unittest.TestCase):
    def test_choices_skip_inactive_projects_and_incomplete_locations(self):
        with tempfile.TemporaryDirectory() as directory:
            choices = ex_info_pick.load_choices(ledger(directory))
        self.assertEqual([(c.sample, c.root) for c in choices],
                         [('GA1', '\\\\Rackstation\\analysis'), ('GA1', '\\\\Rackstation\\archive'),
                          ('Kme3_pH12', '\\\\Rackstation\\analysis')])
        self.assertEqual(choices[0].destination, '\\\\Rackstation\\analysis\\Suzuki_20260708\\GA1')
        self.assertEqual((choices[0].owners, choices[0].medium), ('Suzuki', 'H2O'))
        self.assertTrue(choices[2].main)

    def test_name_hint_is_the_tail_of_the_sample_part(self):
        self.assertEqual(ex_info_pick.name_hint('20260807_1136 UNAN#8Pex0n1_GA1'), 'ga1')
        self.assertEqual(ex_info_pick.name_hint('20260807_1136 UNAN#8Pex0n1'), '')
        self.assertEqual(ex_info_pick.name_hint('選別09'), '')

    def test_rank_puts_suggestions_and_known_shares_first_and_filters_by_all_terms(self):
        with tempfile.TemporaryDirectory() as directory:
            choices = ex_info_pick.load_choices(ledger(directory))
        roots = ['\\\\Rackstation\\analysis']
        ranked = ex_info_pick.rank(choices, ['20260721_1016 UNAN#8Pex0n1_Kme3_pH12'], '', roots)
        # tail 'ph12' matches no sample: nothing is suggested, and the share not in the CSV goes last
        self.assertEqual([(c.sample, c.root.rsplit('\\', 1)[-1]) for c in ranked],
                         [('GA1', 'analysis'), ('Kme3_pH12', 'analysis'), ('GA1', 'archive')])
        ranked = ex_info_pick.rank(choices, ['20260807_1136 UNAN#8Pex0n1_GA1'], '', roots)
        self.assertEqual([(c.sample, c.root) for c in ranked][:2],
                         [('GA1', '\\\\Rackstation\\analysis'), ('GA1', '\\\\Rackstation\\archive')])
        self.assertEqual([c.sample for c in ex_info_pick.rank(choices, [], 'suzuki kme3')], ['Kme3_pH12'])
        self.assertEqual(ex_info_pick.rank(choices, [], 'nothing-like-this'), [])


if __name__ == '__main__':
    unittest.main()
