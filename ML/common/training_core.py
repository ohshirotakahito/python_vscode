# -*- coding: utf-8 -*-
"""
common/training_core.py

【このモジュールについて】
3つの学習スクリプト（train_xgboost_tsfresh / train_lightgbm_tsfresh /
train_xgboost_traditional）で共通の「分割 → 交差検証 → （任意）ハイパーパラメータ
探索 → 最終学習 → held-out test評価」を1か所にまとめたもの。
アルゴリズム以外の条件（分割方法・クラスの偏りへの対処・探索の有無）を揃え、
パイプライン同士を公平に比較できるようにする。

【評価の考え方】
  1) イベント（シグナル）単位で、クラス比率を保って 学習用 / テスト用 に分ける。
     ファイルは同じ条件での連続測定なので、ファイル単位で分ける必要はない。
  2) 学習用の中で、イベント単位の層化交差検証（StratifiedKFold）を行い、
     木の本数（early stopping）と、探索する場合はハイパーパラメータを決める。
  3) 学習用すべてで最終モデルを作り、一度も使っていないテスト用で評価する。
  tsfresh特徴量選択は、呼び出し側で学習用の行だけを使って行うこと（テスト用の情報を混ぜない）。

【設定】
画面（app_tk/tab_train.py）から configure() で上書きする。スクリプト単体で
実行した場合は DEFAULT_SETTINGS が使われる。
"""

import numpy as np
import pandas as pd
from sklearn.metrics import confusion_matrix, f1_score
from sklearn.model_selection import StratifiedKFold, train_test_split
from sklearn.preprocessing import LabelEncoder, StandardScaler

BALANCE_METHODS = {
    'under': 'アンダーサンプリング（少ないクラスの件数まで間引く）',
    'over': 'オーバーサンプリング（多いクラスの件数まで複製）',
    'weight': 'クラス重み（件数の逆数で重み付け）',
    'sqrt_weight': '弱いクラス重み（件数の逆数の平方根）',
    'none': '対処しない（そのまま学習）',
}

DEFAULT_SETTINGS = {
    'selected_features': None,
    'classification_mode': 'sample',
    'sample_groups': {},
    'split_mode': 'event',
    'balance': 'under',          # BALANCE_METHODS のキー
    'tune': False,               # ハイパーパラメータをランダム探索するか
    'n_trials': 20,              # 探索する候補数（既定値の1候補に追加）
    'test_size': 0.2,            # テスト用に分けるイベントの割合
    'n_cv_folds': 10,            # 学習用内の交差検証の分割数（従来と同じ10）
    'random_state': 0,
    'dtw': None,                 # k近傍DTW の設定（None なら common.dtw.DEFAULT_PARAMS）
    'quant': None,               # QUANT の設定（None なら common.quant.DEFAULT_PARAMS）
    'mil': None,                 # Attention MIL の設定（None なら common.attention_mil.DEFAULT_PARAMS）
    'dtw_features': False,       # tsfresh系で「既存+tsfresh+DTW距離」も学習して比べるか
    'max_rounds': 500,           # 木の本数の上限（early stoppingで決める）
    'early_stopping_rounds': 20,
    'parallel_rounds': 1,        # 総当たり評価で同時に学習する回数（common/group_holdout.py）
    'roc_permutations': 0,       # 総当たり評価のROC並べ替え検定の回数（0＝しない。1回ごとに総当たり全体をやり直す）
}

SETTINGS = dict(DEFAULT_SETTINGS)


def configure(**changes):
    """学習設定を上書きする（不正な値は ValueError）。"""
    unknown = set(changes) - set(DEFAULT_SETTINGS)
    if unknown:
        raise ValueError(f'不明な学習設定です: {sorted(unknown)}')
    merged = {**SETTINGS, **changes}
    from common.training_features import validate_selection
    validate_selection(merged['selected_features'])
    if merged['balance'] not in BALANCE_METHODS:
        raise ValueError(f"不明なクラスの偏りへの対処です: {merged['balance']}")
    if int(merged['n_trials']) < 1:
        raise ValueError('探索する候補数は1以上にしてください。')
    if not 0 < float(merged['test_size']) < 1:
        raise ValueError('テスト用の割合は0より大きく1未満にしてください。')
    if not 1 <= int(merged['parallel_rounds']) <= 64:
        raise ValueError('同時に学習する回数は1〜64にしてください。')
    if not 0 <= int(merged['roc_permutations']) <= 10000:
        raise ValueError('並べ替え検定の回数は0〜10000にしてください。')
    if int(merged['n_cv_folds']) < 2:
        raise ValueError('交差検証の分割数は2以上にしてください。')
    if merged['classification_mode'] not in ('sample', 'group') or merged['split_mode'] not in ('event', 'sample', 'holdout_rounds'):
        raise ValueError('分類単位または評価方法が不正です。')
    if merged.get('dtw') is not None:
        from common.dtw import validate_params
        merged['dtw'] = validate_params(merged['dtw'])
    if merged.get('quant') is not None:
        from common.quant import validate_params as validate_quant
        merged['quant'] = validate_quant(merged['quant'])
    if merged.get('mil') is not None:
        from common.attention_mil import validate_params as validate_mil
        merged['mil'] = validate_mil(merged['mil'])
    if merged['classification_mode'] == 'group':
        merged['sample_groups'] = normalize_groups(merged['sample_groups'].items())
    if merged['split_mode'] == 'holdout_rounds' and merged['classification_mode'] != 'group':
        raise ValueError('総当たり評価はグループ別分類で使ってください。')
    SETTINGS.update(merged)


def current_settings():
    return dict(SETTINGS)


def reset():
    SETTINGS.clear()
    SETTINGS.update(DEFAULT_SETTINGS)


# ============================================================
# イベント単位の分割
# ============================================================
# ファイルは同じ条件での連続測定なので、ファイルごとの違いは実験条件の違いではない。
# そのため、イベント（シグナル）単位で学習用/テスト用に分ければ十分とする。

def normalize_groups(groups, samples=None):
    """Validate explicit membership and name unnamed groups."""
    result, assigned = {}, set()
    for i, (name, members) in enumerate(groups):
        name = str(name).strip() or f'Group {chr(65 + i) if i < 26 else i + 1}'
        members = list(map(str, members))
        if name in result:
            raise ValueError(f'グループ名が重複しています: {name}')
        if not members:
            raise ValueError(f'所属サンプルがありません: {name}')
        if len(set(members)) != len(members) or assigned.intersection(members):
            raise ValueError('同じサンプルを複数回登録できません。')
        result[name] = members
        assigned.update(members)
    if len(result) < 2:
        raise ValueError('グループを2つ以上登録してください。')
    if samples is not None and assigned != set(samples):
        raise ValueError('選択サンプルとグループ所属が一致しません。未割り当て・選択外の所属を確認してください。')
    return result


def prepare_dataset(dnf, settings=None):
    cfg = settings or current_settings()
    if cfg['classification_mode'] != 'group':
        return dnf
    groups = normalize_groups(cfg['sample_groups'].items())
    mapping = {sample: name for name, members in groups.items() for sample in members}
    result = dnf.copy()
    result['original_sample'] = result['sample'].astype(str)
    missing = set(result['original_sample']) - set(mapping)
    absent = set(mapping) - set(result['original_sample'])
    if missing or absent:
        raise ValueError(f'グループと読み込みデータが一致しません。未登録: {sorted(missing)} / データなし: {sorted(absent)}')
    result['sample'] = result['original_sample'].map(mapping)
    return result


def sample_split(dnf, y, cfg):
    """Hold out source samples and keep remaining sources disjoint in CV."""
    source = dnf.get('original_sample', dnf['sample']).astype(str).to_numpy()
    rng = np.random.default_rng(cfg['random_state'])
    test_sources, class_sources = [], []
    for cls in np.unique(y):
        members = np.unique(source[y == cls])
        if len(members) < 3:
            raise ValueError('元サンプル単位の評価には各クラス3サンプル以上が必要です（テスト用1以上、交差検証用2以上）。')
        members = rng.permutation(members)
        n_test = min(len(members) - 2, max(1, int(np.ceil(len(members) * cfg['test_size']))))
        test_sources.extend(members[:n_test])
        class_sources.append(members[n_test:])
    test_mask = np.isin(source, test_sources)
    train, test = np.flatnonzero(~test_mask), np.flatnonzero(test_mask)
    n_folds = min(int(cfg['n_cv_folds']), min(map(len, class_sources)))
    cv = []
    for fold in range(n_folds):
        valid_sources = np.concatenate([np.array_split(members, n_folds)[fold] for members in class_sources])
        valid = np.isin(source[train], valid_sources)
        cv.append((np.flatnonzero(~valid), np.flatnonzero(valid)))
    return train, test, cv


def make_split(dnf, settings=None):
    """学習用/テスト用（クラス比率を保ったイベント単位）と、学習用内のCV分割を1回だけ決める。

    全特徴量セットで同じ分割を使い、tsfresh特徴量選択も学習用の行だけで行えるようにする。
    """
    cfg = settings or current_settings()
    encoder = LabelEncoder().fit(dnf['sample'].astype(str))
    y = encoder.transform(dnf['sample'].astype(str))
    class_names = list(encoder.classes_)
    counts = np.bincount(y)
    if len(counts) < 2:
        raise ValueError(f'学習には2クラス以上が必要です（読み込めたクラス: {class_names}）。')
    if counts.min() < 3:
        raise ValueError('各クラスに3イベント以上必要です（'
                         + ', '.join(f'{c}={n}' for c, n in zip(class_names, counts)) + '）。')
    seed = cfg['random_state']
    if cfg['split_mode'] == 'holdout_rounds':
        raise ValueError('総当たり評価は common.group_holdout.run() で実行してください。')
    if cfg['split_mode'] == 'sample':
        train, test, cv = sample_split(dnf, y, cfg)
    else:
        train, test = train_test_split(np.arange(len(y)), test_size=cfg['test_size'],
                                       random_state=seed, stratify=y)
        n_folds = max(2, min(int(cfg['n_cv_folds']), int(np.bincount(y[train]).min())))
        cv = list(StratifiedKFold(n_folds, shuffle=True, random_state=seed).split(np.zeros(len(train)), y[train]))
    info = {
        'split_unit': '元サンプル単位' if cfg['split_mode'] == 'sample' else 'イベント（クラス比率を保って無作為）',
        'train_samples': sorted(dnf.iloc[train].get('original_sample', dnf.iloc[train]['sample']).astype(str).unique()),
        'test_samples': sorted(dnf.iloc[test].get('original_sample', dnf.iloc[test]['sample']).astype(str).unique()),
        'train_events': int(len(train)), 'test_events': int(len(test)),
        'test_event_fraction': round(len(test) / len(y), 4),
        'events_per_class': {c: int(n) for c, n in zip(class_names, counts)},
        'n_cv_folds': len(cv),
    }
    print(f"{info['split_unit']}の分割: 学習用 {info['train_events']:,} / テスト用 {info['test_events']:,}イベント / "
          f"CV {len(cv)}分割")
    return {'train': train, 'test': test, 'cv': cv, 'info': info}


# ============================================================
# クラスの偏りへの対処
# ============================================================

def balance_training(X, y, method, seed):
    """(X, y, sample_weight) を返す。重み付けでは件数を変えない。"""
    counts = np.bincount(y)
    rng = np.random.default_rng(seed)
    if method == 'under':
        index = np.concatenate([rng.choice(np.flatnonzero(y == c), counts.min(), replace=False)
                                for c in range(len(counts))])
    elif method == 'over':
        index = np.concatenate([np.concatenate([np.flatnonzero(y == c),
                                                rng.choice(np.flatnonzero(y == c), counts.max() - counts[c])])
                                for c in range(len(counts))])
    elif method in ('weight', 'sqrt_weight'):
        weights = len(y) / (len(counts) * counts[y])
        if method == 'sqrt_weight':
            weights = np.sqrt(weights)
        return X, y, weights / weights.mean()
    elif method == 'none':
        return X, y, None
    else:
        raise ValueError(f'不明なクラスの偏りへの対処です: {method}')
    index = np.sort(index)
    return X[index], y[index], None


# ============================================================
# モデル（XGBoost / LightGBM）
# ============================================================

# 学習器を保存できるアルゴリズム（k近傍DTW 'knn_dtw'・QUANT 'quant' は評価のみで、ここには含めない）
ALGORITHMS = ('xgboost', 'lightgbm', 'randomforest')
# 波形から作る特徴量をそのまま使うアルゴリズム（標準化・特徴量の選択・DTW距離の追加をしない）
WAVEFORM_ALGORITHMS = ('knn_dtw', 'quant')


class _Identity:
    """k近傍DTW 用：波形は時刻ごとに標準化すると形が崩れるため、そのまま使う（QUANT は木なので不要）。"""

    def fit(self, X, y=None):
        return self

    def transform(self, X):
        return np.asarray(X, dtype=float)


def _scaler(algorithm, x):
    return (_Identity() if algorithm in WAVEFORM_ALGORITHMS else StandardScaler()).fit(x)


def base_params(algorithm, num_class, n_jobs, seed, settings=None):
    """探索しない場合の既定値（従来の各スクリプトの値）。"""
    if algorithm == 'knn_dtw':
        from common.dtw import classifier_params
        cfg = settings or current_settings()
        return {**classifier_params(cfg.get('dtw')), 'random_state': seed, 'n_jobs': n_jobs}
    if algorithm == 'quant':
        from common.quant import classifier_params as quant_params
        cfg = settings or current_settings()
        return {**quant_params(cfg.get('quant')), 'random_state': seed, 'n_jobs': n_jobs}
    if algorithm == 'randomforest':
        return {'max_depth': None, 'min_samples_leaf': 1, 'max_features': 'sqrt',
                'bootstrap': True, 'random_state': seed, 'n_jobs': n_jobs}
    if algorithm == 'xgboost':
        return {'max_depth': 6, 'eta': 0.1, 'eval_metric': 'mlogloss',
                'num_class': num_class, 'objective': 'multi:softprob'}
    if algorithm == 'lightgbm':
        return {'objective': 'multiclass', 'num_class': num_class, 'num_leaves': 63,
                'max_depth': -1, 'learning_rate': 0.05, 'subsample': 0.8,
                'colsample_bytree': 0.8, 'random_state': seed, 'n_jobs': n_jobs, 'verbosity': -1}
    raise ValueError(f'不明なアルゴリズムです: {algorithm}')


def _log_uniform(rng, low, high):
    return float(np.exp(rng.uniform(np.log(low), np.log(high))))


def sample_params(algorithm, rng):
    """ランダム探索の候補を1つ作る（過学習を抑える方向の正則化も含める）。"""
    if algorithm == 'knn_dtw':
        # 代表波形の本数は計算時間に直結するので探索しない
        return {'k': int(rng.choice([1, 3, 5, 9, 15])), 'window': float(rng.choice([0.05, 0.1, 0.2, 0.3]))}
    if algorithm == 'quant':
        # 木の本数は計算時間に直結するので探索しない
        return {'max_features': float(rng.choice([0.05, 0.1, 0.2, 0.3])),
                'min_samples_leaf': int(rng.choice([1, 2, 5])),
                'criterion': str(rng.choice(['entropy', 'gini']))}
    if algorithm == 'randomforest':
        return {'max_depth': [None, 8, 16, 32][int(rng.integers(4))],
                'min_samples_leaf': int(rng.choice([1, 2, 5, 10])),
                'min_samples_split': int(rng.choice([2, 5, 10])),
                'max_features': ['sqrt', 'log2', .5, 1.0][int(rng.integers(4))],
                'bootstrap': bool(rng.integers(2))}
    if algorithm == 'xgboost':
        return {'max_depth': int(rng.integers(3, 11)), 'eta': _log_uniform(rng, 0.01, 0.3),
                'min_child_weight': _log_uniform(rng, 1, 100),
                'subsample': float(rng.uniform(0.6, 1)), 'colsample_bytree': float(rng.uniform(0.5, 1)),
                'lambda': _log_uniform(rng, 0.1, 100),
                'alpha': float(rng.choice([0., 0.001, 0.01, 0.1, 1., 10.])),
                'gamma': float(rng.choice([0., 0.1, 0.5, 1., 5.]))}
    return {'num_leaves': int(round(_log_uniform(rng, 15, 255))),
            'learning_rate': _log_uniform(rng, 0.01, 0.2),
            'min_child_samples': int(round(_log_uniform(rng, 5, 200))),
            'subsample': float(rng.uniform(0.6, 1)), 'subsample_freq': 1,
            'colsample_bytree': float(rng.uniform(0.5, 1)),
            'reg_lambda': _log_uniform(rng, 0.001, 100),
            'reg_alpha': float(rng.choice([0., 0.001, 0.01, 0.1, 1., 10.]))}


def _fit(algorithm, params, X, y, weight, feature_names, rounds,
         X_valid=None, y_valid=None, early_stopping_rounds=None):
    """(model, 使う木の本数, evals_result) を返す。検証データがあれば early stopping する。"""
    if algorithm == 'knn_dtw':
        from common.dtw import KnnDtwClassifier
        return KnnDtwClassifier(**params).fit(X, y), 1, None
    if algorithm == 'quant':
        from sklearn.ensemble import ExtraTreesClassifier
        model = ExtraTreesClassifier(**params)
        model.fit(X, y, sample_weight=weight)
        return model, int(params['n_estimators']), None
    if algorithm == 'randomforest':
        from sklearn.ensemble import RandomForestClassifier
        model = RandomForestClassifier(**params, n_estimators=rounds)
        model.fit(X, y, sample_weight=weight)
        return model, rounds, None
    if algorithm == 'xgboost':
        import xgboost as xgb
        dtrain = xgb.DMatrix(X, label=y, weight=weight, feature_names=feature_names)
        evals = [(dtrain, 'train')]
        if X_valid is not None:
            evals.append((xgb.DMatrix(X_valid, label=y_valid, feature_names=feature_names), 'val'))
        evals_result = {}
        booster = xgb.train(params, dtrain, num_boost_round=rounds, evals=evals,
                            early_stopping_rounds=early_stopping_rounds if X_valid is not None else None,
                            evals_result=evals_result, verbose_eval=False)
        best = booster.best_iteration + 1 if X_valid is not None else rounds
        return booster, best, evals_result
    import lightgbm as lgb
    model = lgb.LGBMClassifier(**params, n_estimators=rounds)
    kwargs = {}
    if X_valid is not None:
        kwargs = {'eval_set': [(X_valid, y_valid)],
                  'callbacks': [lgb.early_stopping(early_stopping_rounds, verbose=False),
                                lgb.log_evaluation(period=0)]}
    model.fit(X, y, sample_weight=weight, **kwargs)
    best = (model.best_iteration_ or rounds) if X_valid is not None else rounds
    return model, int(best), None


def predict_proba(algorithm, model, X, feature_names, rounds):
    if algorithm in ('randomforest', 'knn_dtw', 'quant'):
        return model.predict_proba(X)
    if algorithm == 'xgboost':
        import xgboost as xgb
        return model.predict(xgb.DMatrix(X, feature_names=feature_names), iteration_range=(0, rounds))
    return model.predict_proba(X, num_iteration=rounds)


def cross_validate(algorithm, params, x_train_raw, y_train, cv_splits, feature_names, cfg, num_class,
                   folds=None):
    """学習用内の層化CV（イベント単位）。(平均Macro F1, 各foldのF1, 各foldの最良本数)。

    folds: 分割ごとの (学習側DataFrame, 検証側DataFrame)。DTW距離のように分割ごとに
           作り直す特徴量を、候補ごとに再計算しないよう先に作って渡す。
    """
    scores, rounds = [], []
    if folds is None:
        folds = [(x_train_raw.iloc[t], x_train_raw.iloc[v]) for t, v in cv_splits]
    for (fold_train, fold_valid), (x_fold, x_valid) in zip(cv_splits, folds):
        feature_names = list(x_fold.columns)
        scaler = _scaler(algorithm, x_fold)
        X_fold = scaler.transform(x_fold)
        X_valid = scaler.transform(x_valid)
        X_bal, y_bal, weight = balance_training(X_fold, y_train[fold_train], cfg['balance'], cfg['random_state'])
        model, best, _ = _fit(algorithm, params, X_bal, y_bal, weight, feature_names, cfg['max_rounds'],
                              X_valid, y_train[fold_valid], cfg['early_stopping_rounds'])
        pred = predict_proba(algorithm, model, X_valid, feature_names, best).argmax(axis=1)
        scores.append(f1_score(y_train[fold_valid], pred, average='macro', labels=range(num_class)))
        rounds.append(best)
    return float(np.mean(scores)), scores, rounds


def train_classifier(dnf, feature_columns, algorithm, split, feature_set_name='model',
                     n_jobs=4, settings=None, threads=None, dtw_features=None):
    """分割済みのデータで学習・評価する。戻り値の辞書は従来の各スクリプトと同じキーを持つ。

    threads を指定すると、1モデルが使うスレッド数をその値に制限する（XGBoostも含む）。
    複数の学習を同時に走らせるときに、CPUの取り合いを防ぐため。
    dtw_features=True なら、各クラスの代表波形までのDTW距離を特徴量に足す（None なら設定に従う）。
    代表は交差検証の各分割・最終学習それぞれで学習側の行だけから選ぶ。
    """
    cfg = settings or current_settings()
    use_dtw = (bool(cfg.get('dtw_features') if dtw_features is None else dtw_features)
               and algorithm not in WAVEFORM_ALGORITHMS)
    feature_columns = list(feature_columns)
    if cfg.get('selected_features') is not None and algorithm not in WAVEFORM_ALGORITHMS:
        # k近傍DTW・QUANT は波形から作った全列を使う（特徴量の選択は対象外）
        feature_columns = [c for c in feature_columns if c in cfg['selected_features']]
    if not feature_columns:
        raise ValueError('学習に使える特徴量がありません。特徴量の選択・自動選択設定を確認してください。')
    labels = dnf['sample'].astype(str)
    le = LabelEncoder().fit(labels)
    y = le.transform(labels)
    num_class = len(le.classes_)
    class_names = list(le.classes_)
    x = dnf[feature_columns].astype(float)
    idx_train, idx_test = split['train'], split['test']
    x_train_raw, x_test_raw = x.iloc[idx_train], x.iloc[idx_test]
    y_train, y_test = y[idx_train], y[idx_test]

    seed = cfg['random_state']
    folds = [(x_train_raw.iloc[t], x_train_raw.iloc[v]) for t, v in split['cv']]
    if use_dtw:
        from common import dtw
        wave_columns = [c for c in dnf.columns if str(c).startswith(dtw.COLUMN_PREFIX)]
        if not wave_columns:
            raise ValueError('DTW距離の計算に必要な波形がありません（common.dtw.attach_waveforms で結合してください）。')
        waves = dnf[wave_columns].to_numpy(dtype=np.float64)
        w_train, w_test = waves[idx_train], waves[idx_test]
        dtw_jobs = threads or n_jobs
        print(f'[{feature_set_name}] DTW距離を計算中（{len(folds)}分割 + 最終学習）…')
        folds = [dtw.add_distance_features(x_fold, x_valid, w_train[t], w_train[v], y_train[t], class_names,
                                           cfg.get('dtw'), seed, dtw_jobs)
                 for (t, v), (x_fold, x_valid) in zip(split['cv'], folds)]
        x_train_raw, x_test_raw = dtw.add_distance_features(x_train_raw, x_test_raw, w_train, w_test, y_train,
                                                            class_names, cfg.get('dtw'), seed, dtw_jobs)
        feature_columns = list(x_train_raw.columns)
    base = base_params(algorithm, num_class, threads or n_jobs, seed, settings=cfg)
    if threads and algorithm == 'xgboost':
        base['nthread'] = int(threads)
    candidates = [('既定値', base)]
    if cfg['tune']:
        rng = np.random.default_rng(seed)
        candidates += [(f'探索{i}', {**base, **sample_params(algorithm, rng)})
                       for i in range(1, int(cfg['n_trials']) + 1)]

    rows, best = [], None
    for number, (name, params) in enumerate(candidates, start=1):
        mean_f1, scores, rounds = cross_validate(algorithm, params, x_train_raw, y_train, split['cv'],
                                                 feature_columns, cfg, num_class, folds=folds)
        rows.append({'candidate': name, 'cv_macro_f1': mean_f1, 'cv_macro_f1_std': float(np.std(scores)),
                     'median_rounds': int(round(np.median(rounds))),
                     **{k: v for k, v in params.items() if k not in ('num_class', 'objective', 'eval_metric',
                                                                      'n_jobs', 'nthread', 'verbosity',
                                                                      'random_state')}})
        if best is None or mean_f1 > best[0]:
            best = (mean_f1, name, params, rounds)
        if len(candidates) > 1:
            print(f'[{feature_set_name}] 探索 {number}/{len(candidates)} {name}: CV Macro F1={mean_f1:.4f}')
    cv_macro_f1, best_name, params, fold_best_rounds = best
    selected_rounds = max(1, int(round(np.median(fold_best_rounds))))
    print(f"[{feature_set_name}] 学習用内 {len(split['cv'])}分割CV: "
          f"Macro F1={cv_macro_f1:.4f}, 採用={best_name}, 木の本数={selected_rounds}")

    scaler = _scaler(algorithm, x_train_raw)
    X_train = scaler.transform(x_train_raw)
    X_test = scaler.transform(x_test_raw)
    X_bal, y_bal, weight = balance_training(X_train, y_train, cfg['balance'], seed)
    model, _, evals_result = _fit(algorithm, params, X_bal, y_bal, weight, feature_columns, selected_rounds)
    y_proba = np.asarray(predict_proba(algorithm, model, X_test, feature_columns, selected_rounds), dtype=float)
    y_pred = y_proba.argmax(axis=1)

    macro_f1 = f1_score(y_test, y_pred, average='macro', labels=range(num_class))
    per_class = f1_score(y_test, y_pred, average=None, labels=range(num_class))
    cm = confusion_matrix(y_test, y_pred, labels=range(num_class))
    print(f'[{feature_set_name}] テスト用 Macro F1: {macro_f1:.4f}')

    result = {
        'name': feature_set_name,
        'le': le,
        'scaler': scaler,
        'feature_columns': feature_columns,
        'class_names': class_names,
        'num_class': num_class,
        'X_train': X_bal,
        'y_train': y_bal,
        'X_test': X_test,
        'X_test_raw': x_test_raw,
        'y_test': y_test,
        'y_pred': y_pred,
        'y_proba': y_proba,
        'test_global_ids': list(dnf.index[idx_test]),
        'macro_f1': macro_f1,
        'per_class_f1': dict(zip(class_names, per_class)),
        'confusion_matrix': pd.DataFrame(cm, index=[f'Actual_{c}' for c in class_names],
                                         columns=[f'Pred_{c}' for c in class_names]),
        'evals_result': evals_result,
        'cv_macro_f1': cv_macro_f1,
        'n_cv_folds': len(split['cv']),
        'cv_best_rounds': fold_best_rounds,
        'selected_rounds': selected_rounds,
        'params': params,
        'selected_candidate': best_name,
        'tuning': pd.DataFrame(rows),
        'balance': cfg['balance'],
        'classification_mode': cfg['classification_mode'],
        'sample_groups': cfg['sample_groups'] if cfg['classification_mode'] == 'group' else {},
        'split_info': split['info'],
        'dtw_features': use_dtw,
    }
    source = dnf.iloc[idx_test].get('original_sample', dnf.iloc[idx_test]['sample']).astype(str).to_numpy()
    result['source_sample_scores'] = pd.DataFrame({
        'sample': source, 'target_label': le.inverse_transform(y_test),
        'correct': y_test == y_pred,
    }).groupby(['sample', 'target_label']).agg(events=('correct', 'size'), accuracy=('correct', 'mean')).reset_index()
    if algorithm == 'xgboost':
        from common.ml_analysis import BoosterClassifierWrapper
        result['booster'] = model
        result['clf'] = BoosterClassifierWrapper(model, num_class=num_class,
                                                 feature_names=feature_columns).fit(X_bal, y_bal)
    else:
        result['clf'] = model
    return result


def save_training_details(results, run_dir):
    """特徴量セットごとのハイパーパラメータ候補とCVスコアをCSVに保存する。"""
    import re
    import json
    for name, result in results.items():
        safe = re.sub(r'[\/:*?"<>|\s+]+', '_', name).strip('_') or 'model'
        if 'source_sample_scores' in result:
            result['source_sample_scores'].to_csv(run_dir / f'source_sample_scores_{safe}.csv', index=False, encoding='utf-8-sig')
        definition = {key: result.get(key) for key in ('classification_mode', 'sample_groups', 'split_info')}
        (run_dir / 'classification_definition.json').write_text(json.dumps(definition, ensure_ascii=False, indent=2), encoding='utf-8')
        table = result.get('tuning')
        if table is not None:
            safe = re.sub(r'[\/:*?"<>|\s+]+', '_', name).strip('_') or 'model'
            table.sort_values('cv_macro_f1', ascending=False).to_csv(
                run_dir / f'hyperparameter_cv_{safe}.csv', index=False, encoding='utf-8-sig')


def manifest_config(split, main_result, settings=None):
    """manifestに残す学習条件（分割・偏りへの対処・探索・採用パラメータ）。"""
    cfg = settings or current_settings()
    return {
        'split': split['info'],
        'requested_features': cfg.get('selected_features'),
        'used_features': list(main_result.get('feature_columns', [])),
        'classification_mode': cfg['classification_mode'],
        'sample_groups': cfg['sample_groups'] if cfg['classification_mode'] == 'group' else {},
        'balance': cfg['balance'],
        'balance_label': BALANCE_METHODS[cfg['balance']],
        'hyperparameter_tuning': bool(cfg['tune']),
        'n_trials': int(cfg['n_trials']) if cfg['tune'] else 0,
        'selected_candidate': main_result.get('selected_candidate'),
        'params': {k: v for k, v in main_result.get('params', {}).items()
                   if isinstance(v, (int, float, str, bool))},
        'selected_rounds': main_result.get('selected_rounds'),
        'cv_macro_f1': main_result.get('cv_macro_f1'),
        'held_out_test_macro_f1': main_result.get('macro_f1'),
    }
