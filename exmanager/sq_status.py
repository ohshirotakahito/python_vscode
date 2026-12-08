"""装置ごとの「整理の状況」：測定PCの空き容量・SQserver の Recent_Data のたまり具合・転送済みで移せる実験。

読むだけ。元になる記録はすべて毎時、ほかの仕組みが書いている。
    PCの容量       : 測定PCの AXN が 1 時間ごとに machinedb\\PLAN\\axn_presence\\disk\\<装置>.csv に 1 行足す
    Recent／Archived の一覧 : AXN の upload-inventory（OUNmain03 役の PC が毎時）が
                     database\\Upload\\<装置> SQ inventory.csv（Recent_Data = Tmp_backup）と
                     <装置> SQ archive inventory.csv（Archived_Data = SQ_backup）に書く
    転送済みか     : 転送履歴（LabVIEW版・Python版の Uploader CSV）に (装置, 実験ID) があるか

Recent_Data から Archived_Data へ移すのは AXN の役目（2026-11-21 の決定、2026-12-08 に A 案で確認）。
ここでは「移せる（転送済み）」実験を示すだけで、移さない。
"""
import csv
from dataclasses import dataclass, field
from datetime import datetime
import re

from shared import machinedb
from shared.ex_info_links import path_key

INVENTORY_DIR = machinedb.ROOT.parent / 'database' / 'Upload'
DISK_DIR = machinedb.ROOT / 'PLAN' / 'axn_presence' / 'disk'
INVENTORY_FILES = {'Recent_Data': '{} SQ inventory.csv', 'Archived_Data': '{} SQ archive inventory.csv'}
CONFIG_KEYS = {'Recent_Data': 'Tmp_backup', 'Archived_Data': 'SQ_backup'}

# 基準（2026-12-08、容量の記録 2〜3 週間分から）。割合ではドライブの大きさの違いを見誤るので、
# 「このままの速さで測るとあと何日で埋まるか」で見る。AXN8（455GB）は 11/26〜29 に空き 0GB になり、
# その直前は 1 日に最大 45GB 減っていた。空きは AXN の表示と同じ 20 %・10 % でも見る。
DAYS_WATCH, DAYS_LOW = 7.0, 3.0     # 残り日数がこれ未満で「注意」「要対応」
MIN_DAILY_GB = 30.0                 # 記録から速さが分からない・遅いときに見込む 1 日の使用量（1 実験 15GB 前後 × 2）
RATE_DAYS = 30                      # 速さは直近この日数の、1 日あたりの空きの減り方の最大
FREE_WATCH, FREE_LOW = 20.0, 10.0
UNTRANSFERRED_DAYS = 30      # 未転送は測定から 1 か月をめどに Recent_Data に残す（2026-11-21 の決定）
STALE_HOURS = 3              # 毎時の記録がこれより古ければ「記録が古い」
LEVELS = ('余裕', '注意', '要対応')


@dataclass
class Inventory:
    selection: str
    root: str
    scanned: datetime | None
    writer: str
    experiments: dict          # 実験ID -> バイト数


@dataclass
class MachineStatus:
    machine: str
    disk: dict | None = None             # time, hostname, drive, total_gb, free_gb, free_percent
    inventory: Inventory | None = None
    root_ok: bool = False
    recent_bytes: int = 0
    untransferred: list = field(default_factory=list)   # [(実験ID, バイト数)]
    movable: list = field(default_factory=list)         # 転送済み [(実験ID, バイト数)]
    oldest_untransferred_days: int | None = None
    level: int = 0
    reasons: list = field(default_factory=list)

    @property
    def recent_count(self):
        return len(self.inventory.experiments) if self.inventory and self.root_ok else 0

    @property
    def movable_bytes(self):
        return sum(size for _, size in self.movable)


def _time(text, formats=('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M')):
    for fmt in formats:
        try:
            return datetime.strptime(text.strip(), fmt)
        except (ValueError, AttributeError):
            pass
    return None


def read_inventory(machine, selection, directory=None):
    """毎時の一覧。なければ None。読めない行は飛ばす。"""
    path = (directory or INVENTORY_DIR) / INVENTORY_FILES[selection].format(machine)
    try:
        rows = list(csv.reader(path.read_text(encoding='utf-8-sig').splitlines()))
    except (OSError, UnicodeError):
        return None
    if len(rows) < 2 or not rows[0] or rows[0][0] != 'Scanned':
        return None
    head = rows[0] + [''] * 4
    experiments = {}
    for row in rows[2:]:
        if row and row[0].strip():
            try:
                experiments[row[0]] = int(row[2])
            except (IndexError, ValueError):
                experiments[row[0]] = 0
    return Inventory(selection, head[3].strip(), _time(head[1]), head[2].strip(), experiments)


def daily_use(rows, until=None):
    """1 日あたりの空きの減り方の最大（GB/日）。直近 RATE_DAYS 日の、日ごとの最後の記録どうしで比べる。

    増えた日（移した・消した）は数えない。記録が飛んだ日は、減った量を経過日数で割る。"""
    last_of_day = {}
    for time, free in rows:
        if time:
            last_of_day[time.date()] = (time, free)
    days = sorted(last_of_day.values())
    if until is not None:
        days = [d for d in days if (until - d[0]).days <= RATE_DAYS]
    peak = 0.0
    for (t0, f0), (t1, f1) in zip(days, days[1:]):
        elapsed = max((t1 - t0).total_seconds() / 86400, 1.0)
        peak = max(peak, (f0 - f1) / elapsed)
    return peak


def read_disk(machine, directory=None):
    """その装置の測定PCの最後の容量の記録と、1 日の使用量の見込み・残り日数。なければ None。"""
    path = (directory or DISK_DIR) / f'{machine}.csv'
    try:
        rows = list(csv.DictReader(path.read_text(encoding='utf-8-sig').splitlines()))
    except (OSError, UnicodeError):
        return None
    parsed = []
    for row in rows:
        try:
            parsed.append((row, _time(row['time']), float(row['free_GB'])))
        except (KeyError, TypeError, ValueError):
            continue
    if not parsed:
        return None
    row, time, free = parsed[-1]
    try:
        disk = dict(time=time, hostname=row.get('hostname', ''), drive=row.get('drive', ''),
                    total_gb=float(row['total_GB']), free_gb=free, free_percent=float(row['free_percent']))
    except (KeyError, TypeError, ValueError):
        return None
    measured = daily_use([(t, f) for _, t, f in parsed], until=time)
    disk['daily_gb'] = max(measured, MIN_DAILY_GB)
    disk['measured_daily_gb'] = measured
    disk['days_left'] = disk['free_gb'] / disk['daily_gb']
    return disk


def experiment_time(name):
    """'20261125_1111 UNAN#8…' -> 2026-11-25 11:11。読めなければ None。"""
    match = re.match(r'(\d{8})_(\d{4})', str(name))
    if not match:
        return None
    try:
        return datetime.strptime(match[1] + match[2], '%Y%m%d%H%M')
    except ValueError:
        return None


def machine_status(machine, config, transferred, now=None, inventory_dir=None, disk_dir=None):
    """transferred: 転送履歴にある {(装置, 実験ID)}。"""
    now = now or datetime.now()
    status = MachineStatus(machine, disk=read_disk(machine, disk_dir),
                           inventory=read_inventory(machine, 'Recent_Data', inventory_dir))
    inventory = status.inventory
    status.root_ok = bool(inventory) and path_key(inventory.root) == path_key(config.get('Tmp_backup', ''))
    if status.root_ok:
        for name, size in sorted(inventory.experiments.items()):
            status.recent_bytes += size
            (status.movable if (machine, name) in transferred else status.untransferred).append((name, size))
        ages = [(now - t).days for t in map(experiment_time, (n for n, _ in status.untransferred)) if t]
        status.oldest_untransferred_days = max(ages) if ages else None
    judge(status, now)
    return status


def judge(status, now):
    level, reasons = 0, []
    disk = status.disk
    if disk:
        left = disk['days_left']
        pace = f"1日{disk['daily_gb']:.0f}GBで約{left:.0f}日"
        if left < DAYS_LOW or disk['free_percent'] < FREE_LOW:
            level = 2
            reasons.append(f'PCの空きが少ない（{pace}で満杯）' if left < DAYS_LOW else f'PCの空き{FREE_LOW:.0f}%未満')
        elif left < DAYS_WATCH or disk['free_percent'] < FREE_WATCH:
            level = 1
            reasons.append(f'PCの空きが減っている（{pace}で満杯）' if left < DAYS_WATCH else f'PCの空き{FREE_WATCH:.0f}%未満')
        if disk['time'] and (now - disk['time']).total_seconds() > STALE_HOURS * 3600:
            reasons.append(f'容量の記録が古い（{disk["time"]:%m/%d %H:%M}）')
    else:
        reasons.append('容量の記録なし')
    if status.oldest_untransferred_days is not None and status.oldest_untransferred_days >= UNTRANSFERRED_DAYS:
        level = max(level, 1)
        old = sum(1 for n, _ in status.untransferred
                  if (t := experiment_time(n)) and (now - t).days >= UNTRANSFERRED_DAYS)
        reasons.append(f'1か月を過ぎた未転送 {old}件')
    if status.movable:
        reasons.append(f'移せる {len(status.movable)}件（AXN で移す）')
    if not status.inventory:
        reasons.append('Recent_Data の毎時の一覧なし')
    elif not status.root_ok:
        reasons.append(f'毎時の一覧の場所が装置表と違う（{status.inventory.root}）')
    elif status.inventory.scanned and (now - status.inventory.scanned).total_seconds() > STALE_HOURS * 3600:
        reasons.append(f'Recent_Data の一覧が古い（{status.inventory.scanned:%m/%d %H:%M}）')
    status.level, status.reasons = level, reasons


def all_status(machines, transferred, now=None, inventory_dir=None, disk_dir=None):
    """SQserver に Tmp_backup がある装置だけ。急ぐ順（判定、PCの空きの少ない順）。"""
    out = [machine_status(m, c, transferred, now, inventory_dir, disk_dir) for m, c in machines.items()
           if c.get('Tmp_backup', '').startswith('\\\\')]
    return sorted(out, key=lambda s: (-s.level, s.disk['free_percent'] if s.disk else 101, s.machine))


def gb(size):
    return f'{size / 1024 ** 3:.0f}GB' if size >= 1024 ** 3 else f'{size / 1024 ** 2:.0f}MB'


def is_idle(status):
    """Recent_Data が空で、容量の記録もない装置（状況の札をまとめて小さく出す）。"""
    return status.root_ok and not status.recent_count and not status.disk and not status.level


def chip_text(status):
    """状況の札（2 行）。"""
    disk = status.disk
    free = (f"空き{disk['free_percent']:.0f}%（{disk['free_gb']:.0f}GB・約{disk['days_left']:.0f}日分）"
            if disk else '空き —')
    recent = f'Recent {status.recent_count}件・{gb(status.recent_bytes)}' if status.root_ok else 'Recent —'
    oldest = f'（最古{status.oldest_untransferred_days}日）' if status.oldest_untransferred_days is not None else ''
    movable = f'移せる {len(status.movable)}件' + (f'・{gb(status.movable_bytes)}' if status.movable else '')
    return (f'{status.machine} {LEVELS[status.level]}　{free}\n'
            f'{recent}　未転送 {len(status.untransferred)}{oldest}　{movable}')
