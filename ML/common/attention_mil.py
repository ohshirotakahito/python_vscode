# -*- coding: utf-8 -*-
"""Attention MIL（Gated Attention による複数インスタンス学習）でのグループ識別。

Ilse, Tomczak & Welling (2018) "Attention-based Deep Multiple Instance Learning" (ICML) の
Gated Attention を PyTorch で実装したもの。

【考え方】
イベント1本ずつを分類して多数決する従来の方法では、群の差が「一部のイベントだけ」に出る
場合、大半を占める見分けのつかないイベントに判定が引っ張られる。Attention MIL は
「同じ元サンプルのイベントの集まり（bag）」に群のラベルを付けて学習し、識別に効く
イベントに大きな重み（attention）を置いてまとめる。

【bag の作り方】
元サンプルの数は少ない（各群数個）ため、学習では毎エポック、各群から同じ数の bag を
作り直す（群の中の元サンプルを等確率で選び、そのイベントから bag_size 本を無作為に抜く）。
1つの bag には1つの元サンプルのイベントだけが入る。クラスの偏りは bag の数をそろえる
ことで対処するので、学習設定の「クラスの偏りへの対処」は使わない。

【公平な比較】
同じ特徴量・同じ大きさの MLP をイベント単位で学習し（各群同じ件数を抜いて学習）、
同じテスト bag に対して
  - 確率の平均：bag 内イベントの予測確率の平均で判定
  - 多数決    ：bag 内イベントの予測ラベルの多数決で判定
を出し、Attention MIL と比べる。比べる単位は「テスト用元サンプルから抜いた bag」なので、
差が出れば「イベントのまとめ方」の違いによるもの。

【評価】
グループ別分類の「各群1サンプルずつ抜く総当たり」（common.group_holdout と同じ組み合わせ）
でのみ使う。テスト用の元サンプルの情報は、標準化・特徴量選択・学習のどれにも使わない。
"""

import os
import threading

import numpy as np
import pandas as pd

ALGORITHM = 'attention_mil'
DEFAULT_PARAMS = {
    'bag_size': 128,          # 1つの bag に入れるイベント数
    'bags_per_class': 64,     # 学習の各エポックで各群から作る bag の数
    'epochs': 40,             # 学習のエポック数
    'hidden': 64,             # イベントを表すベクトルの次元（MLP の隠れ層）
    'attention_dim': 32,      # attention の隠れ層の次元
    'dropout': 0.25,
    'learning_rate': 0.001,
    'weight_decay': 0.0001,
    'test_bags': 100,         # テスト用元サンプル1つから作る bag の数
}
PARAM_LIMITS = {
    'bag_size': (2, 100000), 'bags_per_class': (1, 100000), 'epochs': (1, 10000),
    'hidden': (2, 4096), 'attention_dim': (2, 4096), 'dropout': (0.0, 0.9),
    'learning_rate': (1e-6, 1.0), 'weight_decay': (0.0, 1.0), 'test_bags': (1, 100000),
}
FLOAT_PARAMS = ('dropout', 'learning_rate', 'weight_decay')
BATCH_BAGS = 16               # 1回の更新で使う bag の数
TOP_EVENTS = 20               # テスト用元サンプルごとに保存する attention 上位イベント数
METHODS = {'mil': 'Attention MIL', 'mean_prob': 'イベント単位MLP + 確率の平均',
           'majority': 'イベント単位MLP + 多数決'}
ID_COLUMNS = ('event_id', 'file', 'file_name', 'filename', 'source_file')

_SEED_LOCK = threading.Lock()


def validate_params(params):
    """Attention MIL の設定を検証して正規化した辞書を返す（不正なら ValueError）。"""
    merged = {**DEFAULT_PARAMS, **(params or {})}
    unknown = set(merged) - set(DEFAULT_PARAMS)
    if unknown:
        raise ValueError(f'不明なAttention MIL設定です: {sorted(unknown)}')
    result = {}
    for key, value in merged.items():
        try:
            result[key] = float(value) if key in FLOAT_PARAMS else int(value)
        except (TypeError, ValueError):
            raise ValueError(f'Attention MIL設定 {key} は数値で指定してください: {value}') from None
        low, high = PARAM_LIMITS[key]
        if not low <= result[key] <= high:
            raise ValueError(f'Attention MIL設定 {key} は {low}〜{high} にしてください: {result[key]}')
    return result


# ============================================================
# モデル
# ============================================================

def _torch():
    try:
        import torch
    except ImportError as exc:  # pragma: no cover - 環境依存
        raise RuntimeError('Attention MIL には PyTorch が必要です（pip install torch）。') from exc
    return torch


def build_models(n_features, n_classes, params, seed):
    """(MIL モデル, イベント単位 MLP) を同じ乱数の種で作る。"""
    torch = _torch()
    nn = torch.nn

    def encoder():
        return nn.Sequential(
            nn.Linear(n_features, params['hidden']), nn.ReLU(), nn.Dropout(params['dropout']),
            nn.Linear(params['hidden'], params['hidden']), nn.ReLU(), nn.Dropout(params['dropout']))

    class GatedAttentionMIL(nn.Module):
        def __init__(self):
            super().__init__()
            self.encoder = encoder()
            self.attention_v = nn.Linear(params['hidden'], params['attention_dim'])
            self.attention_u = nn.Linear(params['hidden'], params['attention_dim'])
            self.attention_w = nn.Linear(params['attention_dim'], 1)
            self.classifier = nn.Linear(params['hidden'], n_classes)

        def forward(self, bags):
            """bags: (bag数, イベント数, 特徴量数) → (logits, attention (bag数, イベント数))。"""
            h = self.encoder(bags)
            scores = self.attention_w(torch.tanh(self.attention_v(h)) * torch.sigmoid(self.attention_u(h)))
            attention = torch.softmax(scores.squeeze(-1), dim=1)
            pooled = torch.bmm(attention.unsqueeze(1), h).squeeze(1)
            return self.classifier(pooled), attention

    class EventMLP(nn.Module):
        def __init__(self):
            super().__init__()
            self.encoder = encoder()
            self.classifier = nn.Linear(params['hidden'], n_classes)

        def forward(self, x):
            return self.classifier(self.encoder(x))

    # 重みの初期値は torch 全体の乱数を使うため、同時に学習する回どうしで混ざらないようにする
    with _SEED_LOCK:
        torch.manual_seed(int(seed))
        return GatedAttentionMIL(), EventMLP()


# ============================================================
# bag の作成
# ============================================================

def draw_bag(rng, rows, size):
    """rows（行番号）から size 本を無作為に抜く（足りなければ重複を許す）。"""
    return rng.choice(rows, size=size, replace=len(rows) < size)


def training_bags(rng, rows_by_class, size, per_class):
    """各群 per_class 個の bag を作る。群の中の元サンプルを等確率で選んでから抜く。

    rows_by_class: [{元サンプル名: 行番号の配列}, ...]（クラス番号順）
    戻り値: (bag の行番号 (bag数, size), ラベル (bag数,))
    """
    bags, labels = [], []
    for label, sources in enumerate(rows_by_class):
        names = sorted(sources)
        for _ in range(per_class):
            bags.append(draw_bag(rng, sources[names[rng.integers(len(names))]], size))
            labels.append(label)
    order = rng.permutation(len(bags))
    return np.asarray(bags, dtype=np.int64)[order], np.asarray(labels, dtype=np.int64)[order]


def balanced_events(rng, rows_by_class, n_per_class):
    """イベント単位 MLP 用：各群 n_per_class 件（元サンプルを等確率で選んでから1件ずつ）。"""
    rows, labels = [], []
    for label, sources in enumerate(rows_by_class):
        names = sorted(sources)
        chosen = rng.integers(len(names), size=n_per_class)
        for index, count in zip(*np.unique(chosen, return_counts=True)):
            rows.append(draw_bag(rng, sources[names[index]], int(count)))
            labels.append(np.full(int(count), label))
    rows, labels = np.concatenate(rows).astype(np.int64), np.concatenate(labels).astype(np.int64)
    order = rng.permutation(len(rows))
    return rows[order], labels[order]


# ============================================================
# 1回分の学習と評価
# ============================================================

def standardize(train_values, values):
    """学習用イベントの平均・標準偏差で標準化し、欠損・極端な値をおさえる。"""
    train_values = np.where(np.isfinite(train_values), train_values, np.nan)
    mean = np.nanmean(train_values, axis=0)
    std = np.nanstd(train_values, axis=0)
    mean = np.where(np.isfinite(mean), mean, 0.0)
    std = np.where(np.isfinite(std) & (std > 0), std, 1.0)
    scaled = (np.where(np.isfinite(values), values, np.nan) - mean) / std
    return np.clip(np.nan_to_num(scaled, nan=0.0), -10, 10).astype(np.float32)


def fit_round(X, labels, sources, train, test, class_names, params, seed=0, threads=None,
              stop=None, epoch_callback=None):
    """1回分（学習用の行 train・テスト用の行 test）を学習して評価する。

    X: (イベント数, 特徴量数) の生の特徴量。labels: 群名。sources: 元サンプル名。
    戻り値の辞書:
      bags:      テスト bag ごとの行（元サンプル・正解・各方法の予測と正解の確率）
      events:    テストイベントのイベント単位 MLP の予測（クラス番号）
      attention: テスト用元サンプルの全イベントを1つの bag にしたときの attention（行番号→重み）
      history:   エポックごとの学習損失
    """
    torch = _torch()
    if threads:
        torch.set_num_threads(int(threads))
    rng = np.random.default_rng(seed)
    class_index = {name: i for i, name in enumerate(class_names)}
    y = np.array([class_index[label] for label in labels], dtype=np.int64)
    Xs = standardize(X[train], X)
    rows_by_class = []
    for i in range(len(class_names)):
        members = train[y[train] == i]
        if not len(members):
            raise ValueError(f'学習用に {class_names[i]} のイベントがありません。')
        rows_by_class.append({s: members[sources[members] == s] for s in np.unique(sources[members])})

    mil, mlp = build_models(X.shape[1], len(class_names), params, seed)
    optimizers = [torch.optim.Adam(model.parameters(), lr=params['learning_rate'],
                                   weight_decay=params['weight_decay']) for model in (mil, mlp)]
    loss_fn = torch.nn.CrossEntropyLoss()
    data = torch.from_numpy(Xs)
    size = params['bag_size']
    events_per_epoch = params['bags_per_class'] * size
    batch_events = BATCH_BAGS * size
    history = []
    for epoch in range(params['epochs']):
        if stop is not None and stop.is_set():
            raise InterruptedError('中止しました。')
        mil.train()
        mlp.train()
        bag_rows, bag_labels = training_bags(rng, rows_by_class, size, params['bags_per_class'])
        mil_loss = []
        for start in range(0, len(bag_rows), BATCH_BAGS):
            rows = torch.from_numpy(bag_rows[start:start + BATCH_BAGS])
            logits, _ = mil(data[rows])
            loss = loss_fn(logits, torch.from_numpy(bag_labels[start:start + BATCH_BAGS]))
            optimizers[0].zero_grad()
            loss.backward()
            optimizers[0].step()
            mil_loss.append(float(loss))
        # イベント単位 MLP も、MIL と同じ件数のイベントを各群同数で見る
        event_rows, event_labels = balanced_events(rng, rows_by_class, events_per_epoch)
        mlp_loss = []
        for start in range(0, len(event_rows), batch_events):
            logits = mlp(data[torch.from_numpy(event_rows[start:start + batch_events])])
            loss = loss_fn(logits, torch.from_numpy(event_labels[start:start + batch_events]))
            optimizers[1].zero_grad()
            loss.backward()
            optimizers[1].step()
            mlp_loss.append(float(loss))
        history.append({'epoch': epoch + 1, 'mil_loss': float(np.mean(mil_loss)),
                        'event_mlp_loss': float(np.mean(mlp_loss))})
        if epoch_callback is not None:
            epoch_callback(epoch + 1, params['epochs'])

    mil.eval()
    mlp.eval()
    with torch.no_grad():
        event_prob = np.concatenate([
            torch.softmax(mlp(data[torch.from_numpy(test[start:start + 65536].astype(np.int64))]), dim=1).numpy()
            for start in range(0, len(test), 65536)]) if len(test) else np.zeros((0, len(class_names)))
        prob_by_row = dict(zip(test.tolist(), range(len(test))))
        bag_records, attention = [], {}
        for source in sorted(np.unique(sources[test])):
            rows = test[sources[test] == source]
            truth = int(y[rows[0]])
            drawn = np.asarray([draw_bag(rng, rows, size) for _ in range(params['test_bags'])], dtype=np.int64)
            mil_prob = np.concatenate([
                torch.softmax(mil(data[torch.from_numpy(drawn[s:s + BATCH_BAGS * 4])])[0], dim=1).numpy()
                for s in range(0, len(drawn), BATCH_BAGS * 4)])
            for bag, p_mil in zip(drawn, mil_prob):
                p_events = event_prob[[prob_by_row[r] for r in bag]]
                p_mean = p_events.mean(axis=0)
                votes = np.bincount(p_events.argmax(axis=1), minlength=len(class_names))
                bag_records.append({
                    'sample': source, 'group': class_names[truth], 'truth': truth,
                    'pred_mil': int(p_mil.argmax()), 'pred_mean_prob': int(p_mean.argmax()),
                    'pred_majority': int(votes.argmax()),
                    'prob_true_mil': float(p_mil[truth]), 'prob_true_mean_prob': float(p_mean[truth]),
                    'vote_true_majority': float(votes[truth] / len(bag)),
                    # ROC用：各群の確率（多数決は票の割合）
                    **{f'prob_mil_{k}': float(p_mil[k]) for k in range(len(class_names))},
                    **{f'prob_mean_prob_{k}': float(p_mean[k]) for k in range(len(class_names))},
                    **{f'prob_majority_{k}': float(votes[k] / len(bag)) for k in range(len(class_names))}})
            # 元サンプルの全イベントを1つの bag として attention を出す（どのイベントが効いたか）
            _, weights = mil(data[torch.from_numpy(rows.astype(np.int64))].unsqueeze(0))
            attention[source] = (rows, weights.squeeze(0).numpy())
    return {'bags': pd.DataFrame(bag_records), 'event_pred': event_prob.argmax(axis=1),
            'event_truth': y[test], 'attention': attention, 'history': history}


# ============================================================
# 結果のまとめ
# ============================================================

def bag_scores(bags, n_classes):
    """方法ごとの bag 単位の Macro F1 と、元サンプル単位の判定（bag の確率の平均）の正解。"""
    from sklearn.metrics import f1_score
    scores = {}
    for method in METHODS:
        column = 'pred_' + method
        scores[method] = float(f1_score(bags['truth'], bags[column], average='macro',
                                        labels=range(n_classes)))
    return scores


def sample_decisions(bags):
    """テスト用元サンプルごとに、各方法の bag 判定の正解率と、サンプル単位の判定を出す。"""
    rows = []
    for (sample, group), part in bags.groupby(['sample', 'group'], sort=True):
        row = {'sample': sample, 'group': group, 'bags': int(len(part))}
        for method in METHODS:
            correct = part['pred_' + method] == part['truth']
            row[f'bag_accuracy_{method}'] = float(correct.mean())
            # サンプル単位：bag の多数決（同票なら正解とは数えない）
            votes = part['pred_' + method].value_counts()
            row[f'sample_correct_{method}'] = bool(votes.index[0] == part['truth'].iloc[0]
                                                   and (len(votes) == 1 or votes.iloc[0] > votes.iloc[1]))
        rows.append(row)
    return rows


def roc_scores(bags, class_names, method):
    """ROC用の表：テスト用元サンプルごとに、bag の各群の確率を平均したもの（回・サンプル・群・score_<群名>）。"""
    from common.roc_small import score_column
    columns = {f'prob_{method}_{k}': score_column(name) for k, name in enumerate(class_names)}
    return (bags.groupby(['round', 'sample', 'group'], sort=True)[list(columns)].mean()
            .rename(columns=columns).reset_index())


def attention_table(attention, frame, number, top=TOP_EVENTS):
    """テスト用元サンプルごとの attention 上位イベント。重みは平均=1 になるよう倍率で表す。"""
    rows = []
    id_columns = [c for c in ID_COLUMNS if c in frame.columns]
    for source, (positions, weights) in attention.items():
        relative = weights * len(weights)
        order = np.argsort(-weights)[:top]
        for rank, k in enumerate(order, start=1):
            record = {'round': number, 'sample': source, 'rank': rank,
                      'global_id': str(frame.index[positions[k]]),
                      'attention_x_mean': float(relative[k]), 'events_in_sample': int(len(weights))}
            for column in id_columns:
                record[column] = frame.iloc[positions[k]][column]
            rows.append(record)
    return rows


def default_threads(parallel):
    return max(1, (os.cpu_count() or 4) // max(1, parallel))
