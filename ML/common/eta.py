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

    def text(self, fraction, label=''):
        remaining = self.update(fraction)
        if remaining is None:
            return ''
        return f'　{label}{finish_text(remaining)}'
