import os
import sys
import unittest

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from common import attention_mil as mil, training_core  # noqa: E402


def synthetic(n_sources=3, events=400, fraction=0.1, seed=0):
    """群 B だけ、一部（fraction）のイベントの特徴量0が大きくずれる。それ以外は同じ分布。"""
    rng = np.random.default_rng(seed)
    frames = []
    for group in ('A', 'B'):
        for i in range(n_sources):
            x = rng.normal(size=(events, 4))
            if group == 'B':
                hit = rng.random(events) < fraction
                x[hit, 0] += 4.0
            frame = pd.DataFrame(x, columns=[f'f{j}' for j in range(4)])
            frame['sample'] = group
            frame['original_sample'] = f'{group}{i + 1}'
            frame['event_id'] = np.arange(events)
            frames.append(frame)
    dnf = pd.concat(frames, ignore_index=True)
    dnf.index = dnf['original_sample'] + '__' + dnf['event_id'].astype(str)
    return dnf


FAST = {'bag_size': 64, 'bags_per_class': 32, 'epochs': 15, 'hidden': 16, 'attention_dim': 8,
        'dropout': 0.0, 'learning_rate': 0.005, 'weight_decay': 0.0, 'test_bags': 40}


class ParamsTests(unittest.TestCase):
    def test_defaults_and_types(self):
        params = mil.validate_params({'bag_size': '32', 'dropout': '0.1'})
        self.assertEqual(params['bag_size'], 32)
        self.assertAlmostEqual(params['dropout'], 0.1)
        self.assertEqual(params['epochs'], mil.DEFAULT_PARAMS['epochs'])

    def test_rejects_unknown_and_out_of_range(self):
        with self.assertRaises(ValueError):
            mil.validate_params({'unknown': 1})
        with self.assertRaises(ValueError):
            mil.validate_params({'bag_size': 1})
        with self.assertRaises(ValueError):
            mil.validate_params({'dropout': 0.95})

    def test_training_core_accepts_mil_settings(self):
        try:
            training_core.configure(mil={'bag_size': 16})
            self.assertEqual(training_core.current_settings()['mil']['bag_size'], 16)
        finally:
            training_core.reset()


class BagTests(unittest.TestCase):
    def test_each_bag_comes_from_one_source_and_classes_are_balanced(self):
        rng = np.random.default_rng(0)
        rows = [{'A1': np.arange(0, 10), 'A2': np.arange(10, 200)}, {'B1': np.arange(200, 230)}]
        bags, labels = mil.training_bags(rng, rows, 8, 25)
        self.assertEqual(bags.shape, (50, 8))
        self.assertEqual(np.bincount(labels).tolist(), [25, 25])
        for bag, label in zip(bags, labels):
            owners = {name for name, members in rows[label].items() if np.isin(bag, members).all()}
            self.assertEqual(len(owners), 1)

    def test_small_source_is_drawn_with_replacement(self):
        bag = mil.draw_bag(np.random.default_rng(0), np.arange(3), 10)
        self.assertEqual(len(bag), 10)
        self.assertTrue(set(bag) <= {0, 1, 2})

    def test_standardize_uses_training_rows_only(self):
        train = np.array([[0.0], [2.0]])
        values = np.array([[0.0], [2.0], [100.0], [np.nan]])
        scaled = mil.standardize(train, values)
        self.assertEqual(scaled[:2, 0].tolist(), [-1.0, 1.0])
        self.assertEqual(scaled[2, 0], 10.0)    # 極端な値はおさえる
        self.assertEqual(scaled[3, 0], 0.0)     # 欠損は平均（0）


class FitRoundTests(unittest.TestCase):
    def test_mil_beats_majority_when_only_some_events_differ(self):
        dnf = synthetic()
        X = dnf[[f'f{j}' for j in range(4)]].to_numpy()
        sources = dnf['original_sample'].to_numpy()
        test = np.flatnonzero(np.isin(sources, ['A3', 'B3']))
        train = np.flatnonzero(~np.isin(sources, ['A3', 'B3']))
        result = mil.fit_round(X, dnf['sample'].to_numpy(), sources, train, test, ['A', 'B'], FAST,
                               seed=0, threads=1)
        scores = mil.bag_scores(result['bags'], 2)
        self.assertGreaterEqual(scores['mil'], 0.9)
        self.assertGreater(scores['mil'], scores['majority'])
        self.assertEqual(set(result['bags']['sample']), {'A3', 'B3'})
        self.assertEqual(len(result['bags']), 2 * FAST['test_bags'])
        # attention は全イベントにかかり、合計1。群Bでは、ずれたイベントに重みが集まる
        rows, weights = result['attention']['B3']
        self.assertEqual(len(rows), (sources == 'B3').sum())
        self.assertAlmostEqual(float(weights.sum()), 1.0, places=4)
        top = rows[np.argsort(-weights)[:10]]
        self.assertGreater(X[top, 0].mean(), 2.0)
        table = mil.attention_table(result['attention'], dnf, 1, top=5)
        self.assertEqual(len(table), 10)
        self.assertIn('event_id', table[0])
        decisions = mil.sample_decisions(result['bags'])
        self.assertTrue(all(d['sample_correct_mil'] for d in decisions))

    def test_stop_interrupts(self):
        import threading
        dnf = synthetic(n_sources=2, events=50)
        stop = threading.Event()
        stop.set()
        X = dnf[['f0', 'f1']].to_numpy()
        sources = dnf['original_sample'].to_numpy()
        with self.assertRaises(InterruptedError):
            mil.fit_round(X, dnf['sample'].to_numpy(), sources, np.arange(len(X)), np.arange(0), ['A', 'B'],
                          FAST, stop=stop)


class PipelineTests(unittest.TestCase):
    def tearDown(self):
        training_core.reset()

    def test_requires_group_holdout(self):
        import train_attention_mil
        with self.assertRaises(ValueError):
            train_attention_mil.check_settings(training_core.current_settings())

    def test_run_rounds_covers_every_combination(self):
        import train_attention_mil
        training_core.configure(classification_mode='group', split_mode='holdout_rounds',
                                sample_groups={'A': ['A1', 'A2'], 'B': ['B1', 'B2']}, parallel_rounds=2,
                                mil={**FAST, 'epochs': 3, 'test_bags': 5})
        cfg = training_core.current_settings()
        params = train_attention_mil.check_settings(cfg)
        dnf = synthetic(n_sources=2, events=120)
        (rounds, samples, bags, attention, history), parallel = train_attention_mil.run_rounds(
            dnf, ['f0', 'f1', 'f2', 'f3'], [], params, cfg, n_jobs=1)
        self.assertEqual(parallel, 2)
        self.assertEqual([r['round'] for r in rounds], [1, 2, 3, 4])
        self.assertEqual(len(samples), 8)
        self.assertEqual(len(bags), 4 * 2 * 5)
        self.assertEqual(len(history), 4 * 3)
        summary = train_attention_mil.sample_summary(pd.DataFrame(samples))
        self.assertEqual(sorted(summary['sample']), ['A1', 'A2', 'B1', 'B2'])
        report = train_attention_mil.build_report(cfg, params, pd.DataFrame(rounds), pd.DataFrame(samples), parallel)
        self.assertIn('Attention MIL', report)
        self.assertIn('確率の平均', report)

        # サンプル単位ROC：各回・各テスト用サンプルのスコアが各群で確率（合計1）になる
        class_names = sorted(cfg['sample_groups'])
        scores = mil.roc_scores(bags, class_names, 'mil')
        self.assertEqual(len(scores), 8)
        np.testing.assert_allclose(scores['score_A'] + scores['score_B'], 1, atol=1e-5)
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as folder:
            lines, results = train_attention_mil.write_roc(Path(folder), bags, class_names, ['A', 'B'])
            self.assertEqual(set(results), set(mil.METHODS))
            self.assertEqual(results['mil']['A']['n_pairs'], 4)
            for name in ('roc_curve_methods.png', 'roc_curve_mil.png', 'roc_summary_majority.csv',
                         'roc_method_comparison.csv'):
                self.assertTrue((Path(folder) / name).exists(), name)
            self.assertTrue(any('− Attention MIL' in line for line in lines))
            report = train_attention_mil.build_report(cfg, params, pd.DataFrame(rounds), pd.DataFrame(samples),
                                                      parallel, lines)
            self.assertIn('サンプル単位のROC', report)


if __name__ == '__main__':
    unittest.main()
