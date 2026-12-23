"""작업기 진행 상태 (state/status.json) — 상태 창(tools/status_window.py)이 읽는다.

작업기가 단계마다 적는다: 지금 하는 일(stage·detail), 그 안에서 얼마나 왔는지(step), 오늘 올린 수(uploads_today와 그 할당량 날짜 uploads_day), 경기별 작업 상태.
실행이 끝나면 왜 끝났는지(stop: code·detail)를 적는다. 상태 창이 "쉬는 중"과 "멈춤"을 가르고 이유를 보여 준다.
configure()를 부르지 않으면 아무것도 적지 않는다(테스트·단발 함수 호출).
"""
import datetime as dt, json, math, os, time

from quota import PACIFIC

_path = None
_step = None        # 마지막으로 적은 step(같은 값이면 파일을 다시 쓰지 않는다)
AVG_CLIPS = 28        # 분석 전 경기의 클립 수 추정(7/4 경기 28개)
DAILY = 90
KST = dt.timezone(dt.timedelta(hours=9))

DONE = ('done', 'skipped', 'failed')
LABEL = {None: '분석 대기', 'queued': '분석 대기', 'analyzing': '분석 중', 'review': '확인 필요', 'uploading': '올리는 중',
         'done': '끝', 'skipped': '안 올림', 'failed': '실패'}


_listeners = []
STAGE = {'analyze': '분석 중', 'upload': '올리는 중', 'takedown': '내리는 중'}


def configure(path):
    global _path, _step
    _path, _step = path, None


def listen(fn):
    """작업을 받을 때 부를 함수(상태 창 띄우기)"""
    _listeners.append(fn)


def claimed(task):
    """작업을 받았다: 경기 정보와 단계를 적고 듣는 쪽에 알린다"""
    desc = from_task(task)
    update(stage=STAGE.get(task.get('kind'), task.get('kind')), detail=desc,
           current_game=(task.get('game') or {}).get('id'), resume_at=None, step=None)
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
    global _step
    if not _path: return
    if 'step' in fields: _step = fields['step']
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


def step(label, frac=None, folder=None):
    """단계 안에서 얼마나 왔나(상태 창의 진행 막대). frac은 0~1, folder는 영상을 받고 있는 작업 폴더 이름(전체 크기를 몰라 받은 크기만 보인다).
    label이 None이면 지운다. 퍼센트가 바뀔 때만 파일을 쓴다(분석은 0.5초 장면마다 부른다)"""
    if not _path: return
    new = None
    if label:
        new = {'label': label}
        if frac is not None: new['frac'] = round(min(1.0, max(0.0, frac)), 2)
        if folder: new['folder'] = folder
    if new != _step: update(step=new)


# 실행이 끝난 까닭 → (상태 창 문구, 사람이 봐야 하나). 봐야 하는 것은 다음 확인 때 저절로 풀리지 않을 수 있는 것
STOPS = {
    'done': ('남은 작업 없음', False),
    'more': ('이번 몫을 다 함', False),
    'limit': ('유튜브 하루 한도', False),
    'quota': ('작업기 하루 상한', False),
    'bot': ('유튜브가 요청을 막음', False),
    'offline': ('인터넷 끊김', False),
    'lease': ('오래 끊겨 분석을 놓침', False),
    'battery': ('배터리 20% 미만', False),
    'lid': ('덮개가 닫힘', False),
    'power': ('전원을 연결하면 분석해요', False),
    'interrupted': ('직접 멈춤', False),
    'download': ('영상 받기 실패', True),
    'login': ('유튜브 로그인 필요', True),
    'gone': ('협회 영상이 사라짐', True),
    'auth': ('토큰이나 버전이 안 맞음', True),
    'site': ('사이트 오류', True),
    'sync': ('재생목록 맞추기 실패', True),
    'error': ('오류', True),
}
# 유튜브가 한도 오류에 붙여 주는 이유 → 어느 한도인지
LIMITS = {'uploadLimitExceeded': '유튜브 채널 업로드 한도', 'quotaExceeded': '유튜브 API 하루 할당량',
          'dailyLimitExceeded': '유튜브 API 하루 할당량'}
PLAIN_STOPS = ('limit', 'quota', 'bot', 'download', 'offline', 'lease', 'lid', 'site')


def stop_from_results(results, note=None, full=False):
    """실행 결과 목록 → 끝난 까닭 {'code', 'detail'?}. 먼저 나온 stop이 이긴다. full은 한 번에 처리하는 작업 수를 채웠다는 뜻"""
    def why(code, detail=None): return {'code': code, 'detail': detail} if detail else {'code': code}
    for r in results:
        if r.startswith('skip:'):
            return why('login') if r[5:] in ('upload', 'takedown') else why('error', r)
        if not r.startswith('stop:') or r.startswith('stop:sync'): continue
        what = r[5:]
        if what in ('limit', 'bot'): return why(what, note)   # 어느 한도·어느 요청인지
        if what in PLAIN_STOPS: return why(what)
        name = what.split(' ', 1)[-1]
        return why('gone') if name == 'VideoGone' else why('error', name)
    for r in results:
        if r.startswith('stop:sync'): return why('sync', r[9:].strip() or None)
    return why('more' if full else 'done')


def stop_label(stop):
    """끝난 까닭 → 상태 창 문구. 없으면 None"""
    if not stop: return None
    code, detail = stop.get('code'), stop.get('detail')
    if code == 'limit':   # 채널 한도는 언제까지 쉬는지도(API 할당량은 다음 확인 때 잇는다)
        return LIMITS.get(detail, STOPS['limit'][0]) + (f" · {stop['until']}까지" if stop.get('until') else '')
    text = STOPS.get(code, (code, True))[0]
    return f'{text} · {detail}' if detail else text


def needs_look(stop):
    """사람이 봐야 하는 멈춤인가(모르는 값도 봐야 한다)"""
    return bool(stop) and STOPS.get(stop.get('code'), (None, True))[1]


def finish(code, detail=None, until=None):
    """실행이 끝났다: 끝난 시각과 까닭을 적는다. until은 그 까닭으로 언제까지 쉬는지(보여 줄 글자)"""
    stop = {'code': code, **({'detail': detail} if detail else {}), **({'until': until} if until else {})}
    update(finished_at=time.time(), stage='끝', detail=None, current_game=None, resume_at=None, step=None, stop=stop)


def quota_day(now=None):
    """유튜브 할당량 날짜(태평양 시간, quota.py와 같은 기준). 한국 시간으로는 겨울 17시·여름 16시에 바뀐다"""
    return (now or dt.datetime.now(dt.timezone.utc)).astimezone(PACIFIC).date().isoformat()


def uploads_today(s, now=None):
    """오늘(할당량 날짜) 올린 클립 수. 적어 둔 날짜가 지났으면 0(날짜를 안 적던 옛 상태 파일은 적힌 대로)"""
    day = s.get('uploads_day')
    if day and day != quota_day(now): return 0
    return s.get('uploads_today') or 0


def set_uploads(count, limit, now=None):
    """사이트가 알려 준 오늘 올린 수와 하루 한도를 적는다(어느 할당량 날짜의 수인지도)"""
    update(uploads_today=count, daily_limit=limit, uploads_day=quota_day(now))


def count_upload(now=None):
    """클립 하나를 올렸다. 할당량 날짜가 바뀌었으면 1부터 다시 센다"""
    if not _path: return
    data = load()
    data['uploads_today'] = uploads_today(data, now) + 1; data['uploads_day'] = quota_day(now)
    data['updated_at'] = time.time(); _save(data)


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
