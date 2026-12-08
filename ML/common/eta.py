# -*- coding: utf-8 -*-
"""進捗表示用の「残り時間・終了見込み時刻」。"""

import time
from datetime import datetime, timedelta

INSTANT_SECONDS = 3.0  # これより速く進んだ分はキャッシュ読込とみなし、速度の計算から除く


def finish_text(remaining, now=None):
    """残り秒数から『残り約X分（終了見込み HH:MM）』の文字列を作る。"""
    now = now or datetime.now()
    finish = now + timedelta(seconds=remaining)
    minutes = int(round(remaining / 60))
    if remaining < 60:
        left = '1分未満'
    elif minutes < 60:
        left = f'約{minutes}分'
    else:
        left = f'約{minutes // 60}時間{minutes % 60}分'
    day = '' if finish.date() == now.date() else finish.strftime('%m/%d ')
    return f'残り{left}（終了見込み {day}{finish:%H:%M}）'


TAG = '\x1f'  # 進捗メッセージの後ろに終了見込みを付ける区切り（画面側で分けて目立つ位置に出す）


def finish_label(remaining, label='', now=None):
    """『終了見込み HH:MM（残り約X分・label）』。時刻を先に出す（進捗の割合の横に表示する用）。"""
    now = now or datetime.now()
    text = finish_text(remaining, now)          # 残り…（終了見込み …）
    left, finish = text[:-1].split('（終了見込み ')
    return f"終了見込み {finish}（{left}{'・' + label if label else ''}）"


def tag(message, eta_text):
    """メッセージに終了見込みを付ける（eta_text が空なら付けない）。"""
    return f'{message}{TAG}{eta_text}' if eta_text else message


def split(message):
    """tag() したメッセージを (本文, 終了見込み) に分ける。"""
    body, _, eta_text = str(message).partition(TAG)
    return body, eta_text


def estimate_finish(elapsed, done, total, now=None):
    """終わった回の平均所要時間から、残り時間と終了見込み時刻の文字列を作る。"""
    if done <= 0:
        return '　残り時間は1回目が終わると表示します'
    if done >= total:
        return ''
    return '　' + finish_text(elapsed / done * (total - done), now)


class FractionClock:
    """0〜1 の進み具合から終了見込みを出す。

    キャッシュ読込のように一瞬で進んだ分は除き、実際に計算した分の速さで残りを見積もる。
    """

    def __init__(self, clock=time.monotonic, min_seconds=10.0, min_fraction=0.005):
        self.clock = clock
        self.min_seconds = min_seconds
        self.min_fraction = min_fraction
        self.last_time = clock()
        self.last_fraction = 0.0
        self.work_seconds = 0.0
        self.work_fraction = 0.0

    def update(self, fraction):
        now = self.clock()
        fraction = min(max(float(fraction), 0.0), 1.0)
        gained = fraction - self.last_fraction
        spent = now - self.last_time
        if gained > 0:
            if spent >= INSTANT_SECONDS:
                self.work_seconds += spent
                self.work_fraction += gained
            self.last_time, self.last_fraction = now, fraction
        return self.remaining(fraction)

    def remaining(self, fraction=None):
        """残り秒数。まだ見積もれないときは None。"""
        fraction = self.last_fraction if fraction is None else fraction
        if self.work_seconds < self.min_seconds or self.work_fraction < self.min_fraction or fraction >= 1:
            return None
        # 計算中の今の区間（まだ進みが報告されていない時間）も含めて速さを出す
        return self.work_seconds / self.work_fraction * (1 - fraction)

    def label(self, fraction, label=''):
        """終了見込みの表示（finish_label 形式）。まだ見積もれないときは空文字。"""
        remaining = self.update(fraction)
        return '' if remaining is None else finish_label(remaining, label)
