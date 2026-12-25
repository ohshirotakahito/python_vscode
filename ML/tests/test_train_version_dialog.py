"""The extraction picker must inherit selected training classes, not the catalog's first item."""
from contextlib import ExitStack
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1] / 'app_tk'),
               str(Path(__file__).resolve().parents[1] / 'app'),
               str(Path(__file__).resolve().parents[1])]
import tab_train


class Variable:
    def __init__(self, value=''):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class VersionDialogTests(unittest.TestCase):
    def test_latest_button_respects_pinned_versions_and_cancel(self):
        tab = SimpleNamespace(samples=Mock(), experiments=[], version_summary=Mock(),
                              feature_versions={'A_r1': 'old', 'B': 'other'},
                              _source_versions={'A_r1': [dict(derived_from={'sample': 'A'}, run_id='new')]})
        box = tab.samples.listbox
        box.get.return_value = ['A_r1']
        with patch.object(tab_train.messagebox, 'askyesno', side_effect=[False, True]):
            tab_train.TrainTab._select_revisions(tab)
            box.selection_clear.assert_not_called()
            self.assertEqual(tab.feature_versions['A_r1'], 'old')
            tab_train.TrainTab._select_revisions(tab)
        self.assertEqual(tab.feature_versions, {'B': 'other'})
        box.selection_set.assert_called_once_with(0)
        box.get.return_value = []
        with patch.object(tab_train.messagebox, 'showinfo'):
            tab_train.TrainTab._select_revisions(tab)
        box.selection_clear.assert_called_once()

    def test_latest_revisions_by_source_and_save_time(self):
        def revision(day, ex='A'):
            return [dict(derived_from={'sample': 'parent'}, ex=ex,
                         derived_at=f'2026-12-{day}T18:40:00+09:00')]
        versions = {'X': [dict(ex='A')], 'X_r1_r2': revision(17),
                    'X_r20261218_1840': revision(18), 'X_r3': revision(19, 'B'),
                    'Y_r1': revision(18), 'Y_r2': revision(17), 'Z_r1': [dict(ex='A')]}
        self.assertEqual(tab_train.latest_revisions(versions, versions, ['A']),
                         {'X_r20261218_1840', 'Y_r1'})
        self.assertEqual(tab_train.latest_revisions(versions, versions, []), {'X_r3', 'Y_r1'})

    def test_group_execution_preview_and_switch_back_preserve_sample_combinations(self):
        tab = SimpleNamespace(classification_mode=Variable('group'),
            sample_groups={'KSN': ['KSN1', 'KSN2'], 'KST': ['KST1', 'KST2']},
            add_combo_button=Mock(), remove_combo_button=Mock(), combos=Mock(),
            group_preview=Mock(), execution_label=Mock(), run_hint=Mock())
        tab_train.TrainTab._classification_changed(tab)
        tab.add_combo_button.configure.assert_called_with(state='disabled')
        tab.remove_combo_button.configure.assert_called_with(state='disabled')
        self.assertEqual(tab.group_preview.insert.call_args_list,
                         [unittest.mock.call('end', 'KSN: KSN1, KSN2'),
                          unittest.mock.call('end', 'KST: KST1, KST2')])
        self.assertIn('1回（2群・4サンプル）', tab.execution_label.configure.call_args.kwargs['text'])
        tab.combos.delete.assert_not_called()
        tab.combos.insert.assert_not_called()
        tab_train.TrainTab._add_combo(tab)
        tab_train.TrainTab._remove_combo(tab)
        tab.combos.delete.assert_not_called()
        tab.classification_mode.set('sample')
        tab_train.TrainTab._classification_changed(tab)
        tab.group_preview.pack_forget.assert_called_once()
        tab.combos.pack.assert_called_once()
        tab.add_combo_button.configure.assert_called_with(state='normal')

    def test_holdout_preview_shows_round_count(self):
        tab = SimpleNamespace(classification_mode=Variable('group'), split_mode=Variable('holdout_rounds'),
            sample_groups={'KSN': [f'KSN{i}' for i in range(1, 6)], 'KST': [f'KST{i}' for i in range(1, 6)]},
            add_combo_button=Mock(), remove_combo_button=Mock(), combos=Mock(),
            group_preview=Mock(), execution_label=Mock(), run_hint=Mock())
        tab_train.TrainTab._classification_changed(tab)
        self.assertIn('総当たり 25 通り', tab.execution_label.configure.call_args.kwargs['text'])
        self.assertIn('25 回学習', tab.run_hint.configure.call_args.kwargs['text'])

    def test_group_mode_uses_registered_members_instead_of_sample_combinations(self):
        tab = self.tab([], ('unrelated, other',))
        tab.runner = SimpleNamespace(busy=False)
        tab.classification_mode = Variable('group')
        tab.sample_groups = {'Group A': ['KST1', 'KST2'], 'Group B': ['KSN1', 'KSN2']}
        tab.samples.listbox = Mock()
        tab.samples.listbox.get.return_value = ('KST1', 'KST2', 'KSN1', 'KSN2')
        tab.experiment = Variable('A')
        tab._training_settings = Mock(return_value={'classification_mode': 'group', 'split_mode': 'event'})
        tab.fc_mode = Variable('minimal')
        tab.use_selection = Variable(True)
        with patch.object(tab_train, 'resolve_version', side_effect=FileNotFoundError('missing')) as resolve, \
                patch.object(tab_train.messagebox, 'showerror'):
            tab_train.TrainTab._capture_job(tab)
            self.assertIn(resolve.call_args.args[1], {'KST1', 'KST2', 'KSN1', 'KSN2'})

    def test_group_source_evaluation_rejected_before_data_loading_when_too_small(self):
        tab = self.tab([], ())
        tab.runner = SimpleNamespace(busy=False)
        tab.classification_mode = Variable('group')
        tab.sample_groups = {'A': ['KST1', 'KST2'], 'B': ['KSN1', 'KSN2']}
        tab.samples.listbox = Mock()
        tab.samples.listbox.get.return_value = ('KST1', 'KST2', 'KSN1', 'KSN2')
        tab._training_settings = Mock(return_value={'classification_mode': 'group', 'split_mode': 'sample',
                                                    'sample_groups': tab.sample_groups})
        with patch.object(tab_train, 'resolve_version') as resolve, \
                patch.object(tab_train.messagebox, 'showerror') as error:
            tab_train.TrainTab._capture_job(tab)
            resolve.assert_not_called()
            self.assertIn('3サンプル', error.call_args.args[1])

    def test_source_filter_clears_incompatible_versions_and_file_rules(self):
        tab = SimpleNamespace(experiment=Variable(''), experiment_combo=Mock(),
            _experiments=['A'], _sample_names=['Glu', 'Lys', 'Legacy'],
            _source_versions={'Glu': [{'run_id': 'a', 'ex': 'A'}, {'run_id': 'b', 'ex': 'B'}],
                              'Lys': [{'run_id': 'lys', 'ex': 'B'}],
                              'Legacy': [{'run_id': 'legacy', 'ex': None}]},
            feature_versions={'Glu': 'b'}, _set_file_filters=Mock(),
            version_summary=Mock(), samples=Mock(), source_hint=Mock())
        tab._apply_sources = lambda *a: tab_train.TrainTab._apply_sources(tab, *a)
        tab.experiment_combo.current.return_value = 1
        tab_train.TrainTab._filter_samples(tab)
        self.assertEqual(tab.experiment.get(), 'A')
        tab.samples.set_items.assert_called_once_with(['Glu'])
        self.assertEqual(tab.feature_versions, {})
        tab._set_file_filters.assert_called_once_with([])
        tab.experiment_combo.current.return_value = 0
        tab_train.TrainTab._filter_samples(tab)
        tab.samples.set_items.assert_called_with(['Glu', 'Lys', 'Legacy'])

    def test_multiple_sources_list_samples_from_every_chosen_experiment(self):
        tab = SimpleNamespace(experiment=Variable(''), experiment_combo=Mock(),
            _experiments=['Kumamoto', 'Kumamoto_N', 'Other'], _sample_names=['CA01', 'KSN1', 'Glu'],
            _source_versions={'CA01': [{'run_id': 'c', 'ex': 'Kumamoto_N'}],
                              'KSN1': [{'run_id': 'k', 'ex': 'Kumamoto'}],
                              'Glu': [{'run_id': 'g', 'ex': 'Other'}]},
            feature_versions={'KSN1': 'k', 'Glu': 'g'}, _set_file_filters=Mock(),
            version_summary=Mock(), samples=Mock(), source_hint=Mock(),
            _ask_experiments=Mock(return_value=['Kumamoto_N', 'Kumamoto']))
        tab._apply_sources = lambda *a: tab_train.TrainTab._apply_sources(tab, *a)
        tab.experiment_combo.current.return_value = 4  # 「複数の実験フォルダを選ぶ…」
        tab_train.TrainTab._filter_samples(tab)
        self.assertEqual(tab.experiments, ['Kumamoto', 'Kumamoto_N'])
        tab.samples.set_items.assert_called_once_with(['CA01', 'KSN1'])
        self.assertEqual(tab.feature_versions, {'KSN1': 'k'})
        tab.experiment_combo.set.assert_called_once_with('2件：Kumamoto + Kumamoto_N')
        self.assertIn('Kumamoto 1・Kumamoto_N 1', tab.source_hint.configure.call_args.kwargs['text'])
        # キャンセルしたら選択はそのまま
        tab._ask_experiments.return_value = None
        tab_train.TrainTab._filter_samples(tab)
        self.assertEqual(tab.experiments, ['Kumamoto', 'Kumamoto_N'])

    def test_multiple_sources_resolve_newest_version_among_chosen_experiments(self):
        versions = [{'run_id': 'new', 'ex': 'Other'}, {'run_id': 'mid', 'ex': 'Kumamoto_N'},
                    {'run_id': 'old', 'ex': 'Kumamoto'}]
        with patch.object(tab_train, 'list_versions', return_value=versions):
            self.assertEqual(tab_train.resolve_source('rmc', 'X', None, ['Kumamoto', 'Kumamoto_N'])['run_id'], 'mid')
            self.assertEqual(tab_train.resolve_source('rmc', 'X', 'old', ['Kumamoto', 'Kumamoto_N'])['run_id'], 'old')
            with self.assertRaises(FileNotFoundError):
                tab_train.resolve_source('rmc', 'X', 'new', ['Kumamoto', 'Kumamoto_N'])

    def test_registered_combination_requires_versions_from_selected_source(self):
        tab = self.tab([], ('Glu, Lys',))
        tab.runner = SimpleNamespace(busy=False)
        tab.experiment = Variable('A')
        tab._training_settings = Mock(return_value={'balance': 'under', 'tune': False, 'n_trials': 20})
        tab.fc_mode = Variable('minimal')
        tab.use_selection = Variable(True)
        with patch.object(tab_train, 'resolve_version', side_effect=FileNotFoundError('missing')) as resolve, \
                patch.object(tab_train.messagebox, 'showerror') as error:
            tab_train.TrainTab._capture_job(tab)
            self.assertEqual(resolve.call_args.kwargs, {'experiment': 'A'})
            error.assert_called_once()

    def test_review_transfer_replaces_combinations_and_pins_versions(self):
        tab = SimpleNamespace(pipeline=Variable(next(iter(tab_train.PIPELINES))),
            samples=Mock(), combos=Mock(), version_summary=Mock(), progress=Mock(),
            _set_file_filters=Mock(), _pipeline_changed=Mock(),
            experiment=Variable('Other'), refresh_samples=Mock())
        tab.samples.listbox.get.return_value = ('Other', 'Lys', 'M1Lys')
        versions = {'Lys': 'run-a', 'M1Lys': 'run-b'}
        rules = [('events', '>=', '100'), ('events', '<=', '3000')]
        self.assertTrue(tab_train.TrainTab.apply_review_selection(
            tab, 'rmc', ['Lys', 'M1Lys'], versions, rules))
        self.assertEqual(tab.feature_versions, versions)
        self.assertEqual(tab.experiment.get(), '')
        tab.refresh_samples.assert_called_once()
        self.assertIsNot(tab.feature_versions, versions)
        tab.combos.delete.assert_called_once_with(0, 'end')
        tab.combos.insert.assert_called_once_with('end', 'Lys, M1Lys')
        self.assertEqual([c.args[0] for c in tab.samples.listbox.selection_set.call_args_list], [1, 2])
        tab._set_file_filters.assert_called_once_with(rules)
        tab._pipeline_changed.assert_not_called()

    def test_unsupported_review_feature_set_does_not_change_training(self):
        tab = SimpleNamespace(pipeline=Variable(next(iter(tab_train.PIPELINES))))
        with patch.object(tab_train.messagebox, 'showerror') as message:
            self.assertFalse(tab_train.TrainTab.apply_review_selection(tab, 'rmd', ['A', 'B'], {}, []))
        message.assert_called_once()

    def tab(self, selected, combinations=()):
        return SimpleNamespace(pipeline=Variable(next(iter(tab_train.PIPELINES))),
            samples=SimpleNamespace(get_selected=lambda: selected),
            combos=SimpleNamespace(get=lambda *_: combinations),
            feature_versions={}, winfo_toplevel=Mock())

    def check_dialog_sample(self, selected, combinations=()):
        result = {'sample': 'Lys', 'feature_set': 'rmc', 'run_id': 'legacy',
                  'directory': 'results', 'conditions': None}
        with ExitStack() as stack:
            stack.enter_context(patch.object(tab_train.tk, 'StringVar', Variable))
            for name in ('Toplevel', 'Text'):
                stack.enter_context(patch.object(tab_train.tk, name))
            for name in ('Frame', 'Label', 'Combobox', 'Entry', 'Button'):
                stack.enter_context(patch.object(tab_train.ttk, name))
            catalog = stack.enter_context(patch.object(tab_train, 'list_available_samples',
                                                       return_value=['01', 'Lys']))
            versions = stack.enter_context(patch.object(tab_train, 'list_versions', return_value=[result]))
            tab_train.TrainTab._choose_versions(self.tab(selected, combinations))
            versions.assert_called_once_with('rmc', 'Lys', experiment=None, condition_id=None)
            catalog.assert_not_called()

    def test_selected_lys_is_shown_instead_of_first_catalog_entry(self):
        self.check_dialog_sample(['Lys'])

    def test_registered_combinations_supply_classes_after_selection_cleared(self):
        self.check_dialog_sample([], ('Lys, M1Lys',))

    def test_empty_selection_does_not_pick_unrelated_class(self):
        with patch.object(tab_train.messagebox, 'showinfo') as message, \
                patch.object(tab_train.tk, 'Toplevel') as dialog:
            tab_train.TrainTab._choose_versions(self.tab([]))
        message.assert_called_once()
        dialog.assert_not_called()


if __name__ == '__main__':
    unittest.main()
