"""작업기 진행 상태 (state/status.json) — 상태 창(tools/status_window.py)이 읽는다.

작업기가 단계마다 적는다: 지금 하는 일(stage·detail), 오늘 올린 수, 경기별 작업 상태.
configure()를 부르지 않으면 아무것도 적지 않는다(테스트·단발 함수 호출).
"""
import datetime as dt, json, math, os, time

_path = None
AVG_CLIPS = 28        # 분석 전 경기의 클립 수 추정(7/4 경기 28개)
DAILY = 90
KST = dt.timezone(dt.timedelta(hours=9))

DONE = ('done', 'skipped', 'failed')
LABEL = {None: '분석 대기', 'queued': '분석 대기', 'analyzing': '분석 중', 'review': '확인 필요', 'uploading': '올리는 중',
         'done': '끝', 'skipped': '안 올림', 'failed': '실패'}


_listeners = []
STAGE = {'analyze': '분석 중', 'upload': '올리는 중', 'takedown': '내리는 중'}


def configure(path):
    global _path
    _path = path


def listen(fn):
    """작업을 받을 때 부를 함수(상태 창 띄우기)"""
    _listeners.append(fn)


def claimed(task):
    """작업을 받았다: 경기 정보와 단계를 적고 듣는 쪽에 알린다"""
    desc = from_task(task)
    update(stage=STAGE.get(task.get('kind'), task.get('kind')), detail=desc,
           current_game=(task.get('game') or {}).get('id'), resume_at=None)
    for fn in _listeners: fn()


def load(path=None):
    try:
        with open(path or _path, encoding='utf-8') as f: data = json.load(f)
    except (OSError, ValueError, TypeError): data = {}
    data.setdefault('games', {})
    return data


def _save(data):
    os.makedirs(os.path.dirname(_path) or '.', exist_ok=True)
    tmp = _path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f: json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, _path)


def update(**fields):
    """지금 상태를 고친다. 값이 None이면 그 칸을 지운다"""
    if not _path: return
    data = load()
    for k, v in fields.items():
        if v is None: data.pop(k, None)
        else: data[k] = v
    data['updated_at'] = time.time()
    _save(data)


def game(game_id, **fields):
    """경기 하나의 상태를 고친다(date·squad·opponent·job_status·uploaded·planned)"""
    if not _path or not game_id: return
    data = load()
    g = data['games'].setdefault(game_id, {})
    g.update({k: v for k, v in fields.items() if v is not None})
    data['updated_at'] = time.time()
    _save(data)


def stage(name, detail=None, **extra):
    update(stage=name, detail=detail, **extra)


def bump(key, by=1):
    if not _path: return
    data = load(); data[key] = (data.get(key) or 0) + by; data['updated_at'] = time.time(); _save(data)


def describe(g):
    if not g.get('date'): return '경기'
    m, d = int(g['date'][5:7]), int(g['date'][8:10])
    return f"{m}/{d} {g.get('squad', '')}조 vs {g.get('opponent', '')}".strip()


def from_task(task):
    """작업의 경기 정보를 상태에 적고 설명을 돌려준다"""
    g = task.get('game') or {}
    info = dict(date=g.get('date'), squad=g.get('squad_code'), opponent=g.get('opponent'))
    game(g.get('id'), **info)
    return describe(info)


def label(g):
    s = g.get('job_status')
    if s == 'uploading' and g.get('planned'): return f"올리는 중 {g.get('uploaded', 0)}/{g['planned']}"
    return LABEL.get(s, s or '분석 대기')


def remaining_clips(games):
    """아직 올릴 클립 수(분석 전 경기는 평균으로 추정)"""
    n = 0
    for g in games.values():
        if g.get('job_status') in DONE: continue
        planned = g.get('planned') or AVG_CLIPS
        n += max(0, planned - (g.get('uploaded') or 0))
    return n


def eta(games, uploads_today, now):
    """다 올리는 날(KST 날짜). 하루 90개(오늘은 남은 몫만). 남은 게 없으면 None"""
    left = remaining_clips(games)
    if left == 0: return None
    today = now.astimezone(KST)
    room = max(0, DAILY - uploads_today)
    if left <= room: return today.date()
    days = math.ceil((left - room) / DAILY)
    return (today + dt.timedelta(days=days)).date()
