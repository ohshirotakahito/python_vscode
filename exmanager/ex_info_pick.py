"""計画のない実験IDの送り先を、Ex Info（研究プロジェクト・サンプル・保存場所）から選ぶための候補。

読むだけで、Ex Info にも計画（MeasurementLinks）にも書かない。選んだ保存場所は画面の
「2. 保存先の選択」に入るだけで、セットへの追加は従来どおり ② で行う。
"""
from dataclasses import dataclass
import json
from pathlib import Path, PureWindowsPath

from shared import ex_info_links


@dataclass(frozen=True)
class Choice:
    """Ex Info に登録された保存場所 1 つ（サンプルが複数の共有にあれば共有ごとに 1 つ）。"""
    project: str
    sample: str
    root: str                 # \\server\share
    experiment_folder: str
    sample_folder: str
    main: bool = False
    owners: str = ''
    medium: str = ''
    description: str = ''

    @property
    def destination(self):
        return str(PureWindowsPath(self.root) / self.experiment_folder / self.sample_folder)

    def text(self):
        return ' '.join((self.project, self.sample, self.destination, self.owners,
                         self.medium, self.description)).casefold()


def load_choices(ledger=None):
    """有効なプロジェクト・サンプルの保存場所すべて。読めなければ OSError / ValueError。"""
    ledger = Path(ex_info_links.LEDGER if ledger is None else ledger)
    data = json.loads(ledger.read_text(encoding='utf-8-sig'))
    projects = {p.get('key'): p for p in data.get('projects', []) if p.get('active', True)}
    samples = {s.get('key'): s for s in data.get('samples', [])
               if s.get('active', True) and s.get('project_key') in projects}
    out = []
    for loc in data.get('locations', []):
        sample = samples.get(loc.get('sample_key'))
        root = str(loc.get('root_path', '')).rstrip('\\/')
        if not sample or not (root and loc.get('experiment_folder') and loc.get('sample_folder')):
            continue
        project = projects[sample['project_key']]
        out.append(Choice(project=project.get('name', ''), sample=sample.get('name', ''), root=root,
                          experiment_folder=loc['experiment_folder'], sample_folder=loc['sample_folder'],
                          main=bool(loc.get('is_main')),
                          owners='・'.join(project.get('owner_names') or []),
                          medium=sample.get('medium', ''), description=sample.get('description', '')))
    out.sort(key=lambda c: (c.project.casefold(), c.sample.casefold(), not c.main, c.root.casefold()))
    return out


def name_hint(experimental_id):
    """'20260807_1136 UNAN#8Pex0n1_GA1' -> 'ga1'（G PSET の試料名にあたる末尾）。なければ ''。"""
    tail = str(experimental_id).split(' ', 1)[-1]
    return tail.rsplit('_', 1)[-1].casefold() if '_' in tail else ''


def is_suggested(choice, hints):
    return bool(hints) and (choice.sample.casefold() in hints or choice.sample_folder.casefold() in hints)


def rank(choices, experimental_ids=(), query='', roots=()):
    """検索語（空白区切りですべてを含む）で絞り、フォルダ名の末尾とサンプル名が同じものを先頭へ。

    roots（保存先の共有CSV にある共有）にある保存場所を、ない共有（backup・archive など）より前に置く。"""
    hints = {h for h in map(name_hint, experimental_ids) if h}
    terms = [t for t in query.casefold().split() if t]
    known = {ex_info_links.path_key(r) for r in roots}
    picked = [c for c in choices if all(t in c.text() for t in terms)]
    return sorted(picked, key=lambda c: (not is_suggested(c, hints),
                                         bool(known) and ex_info_links.path_key(c.root) not in known))
