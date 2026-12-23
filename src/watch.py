"""작업기 확인 모드 (사이트 ADR-0057).

launchd가 로그인 때와 하루 네 번(0·6·12·18시) `python tools/worker.py --watch`를 실행한다. 그 시각에 맥이 잠들어 있었으면 깨어날 때 한 번 한다.
덮개가 닫혀 있으면 확인하지 않고 끝난다(덮개가 닫힌 맥은 잠깐씩만 깨어나 요청이 끊긴다). 도는 중에 닫혀도 그 실행을 끝낸다.
배터리로 돌 때는 분석을 받지 않고 올리기·내리기만 한다(사이트 ADR-0061). 전원을 연결한 뒤 첫 확인 때 분석한다.
1. clip-worker에 `pending`을 묻는다: 올해 1월 1일(KST) 이후 끝났는데 클립도 작업도 없는 우리 조 리그 경기.
2. 협회 영상이 붙은 경기가 있으면 맥 확인 창으로 묻는다. `올리기`를 누른 경우에만 `request`를 보낸다.
   `나중에`를 누르거나 1시간 동안 답이 없으면 다음 확인 때 다시 묻는다.
3. 협회 영상이 아직 없는 경기는 확인 횟수를 센다. 5번 확인해도 없으면 알림을 한 번 띄우고 더 확인하지 않는다.
확인 횟수는 state/watch.json(로컬 전용)에 둔다.
"""
import datetime as dt, json, os, re, subprocess
from zoneinfo import ZoneInfo

from clip_worker_client import ConflictError

KST = ZoneInfo('Asia/Seoul')
MAX_CHECKS = 5
SHOWN = 8
TITLE = 'Metros 클립 작업기'
CONSENT = '팀 채널에 일부공개로 올라가요'
UPLOAD = '올리기'
LATER = '나중에'
ANSWER_SECONDS = 3600
LOW_BATTERY = 20
# 확인 시각(맥 현지 시각의 시, 6시간 간격). tools/watch_install.sh의 StartCalendarInterval과 같아야 한다(테스트가 맞춰 본다).
# 간격(StartInterval)으로 두면 launchd가 깨어 있던 시간만 세서, 잠든 만큼 확인이 뒤로 밀렸다(2026-12-03)
WATCH_HOURS = (0, 6, 12, 18)


def next_check(ts, hours=WATCH_HOURS):
    """ts(초) 뒤에 오는 첫 확인 시각(초)"""
    at = dt.datetime.fromtimestamp(ts)
    day = at.replace(hour=0, minute=0, second=0, microsecond=0)
    slots = [day.replace(hour=h) for h in hours] + [(day + dt.timedelta(days=1)).replace(hour=hours[0])]
    return next(s for s in slots if s > at).timestamp()


def since_kst(now):
    return f'{now.astimezone(KST).year}-01-01'


def describe(g):
    return f"{g['date']} {g['squad_code']}조 vs {g['opponent']}"


def dialog_text(games):
    lines = [describe(g) for g in games[:SHOWN]]
    if len(games) > SHOWN: lines.append(f'외 {len(games) - SHOWN}경기')
    return f'클립 만들 경기 {len(games)}개\n\n' + '\n'.join(lines) + f'\n\n{CONSENT}'


def _load(path):
    try: data = json.load(open(path, encoding='utf-8'))
    except (OSError, ValueError): return {}
    return data if isinstance(data, dict) else {}


def _save(path, data):
    os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
    tmp = path + '.tmp'
    json.dump(data, open(tmp, 'w', encoding='utf-8'), ensure_ascii=False)
    os.replace(tmp, path)


def check(client, state_path, ask, notify, now, say=print):
    """한 번 확인한다. owner가 동의해 만든 경기 목록을 돌려준다"""
    games = client.pending(since_kst(now))['games']
    old = _load(state_path)
    state, ready, gave_up = {}, [], []
    for g in games:  # 목록에서 빠진 경기(클립·작업이 생김)는 장부에서도 지운다
        s = dict(old.get(g['game_id']) or {'checks': 0, 'given_up': False})
        state[g['game_id']] = s
        if s['given_up']: continue
        if g['has_association_video']:
            ready.append(g); continue
        s['checks'] += 1
        if s['checks'] >= MAX_CHECKS:
            s['given_up'] = True; gave_up.append(g)
    _save(state_path, state)

    if gave_up:
        names = ', '.join(describe(g) for g in gave_up[:3]) + (f' 외 {len(gave_up) - 3}경기' if len(gave_up) > 3 else '')
        notify(f'협회 영상이 없어 더 확인하지 않아요: {names}')
        say(f'[확인] 협회 영상 없음, 확인 끝: {names}')
    if not ready:
        say('[확인] 물어볼 경기가 없어요'); return []
    if not ask(dialog_text(ready)):
        say(f'[확인] {len(ready)}경기: 나중에 다시 물어요'); return []
    made = []
    for g in ready:
        try: r = client.request(g['game_id'])
        except ConflictError as e:
            say(f'[확인] {describe(g)}: 만들지 않았어요 ({e})'); continue
        if r.get('job_id'):
            made.append(g); say(f'[확인] {describe(g)} 작업을 만들었어요')
    return made


# 맥 연동 ------------------------------------------------------------------------------------------
def ask_dialog(text):
    """맥 확인 창. `올리기`를 눌렀을 때만 True. 1시간 동안 답이 없거나 창을 띄울 수 없으면 False"""
    script = ['on run argv',
              f'display dialog (item 1 of argv) with title "{TITLE}" buttons {{"{LATER}", "{UPLOAD}"}} '
              f'default button "{UPLOAD}" cancel button "{LATER}" giving up after {ANSWER_SECONDS}',
              'end run']
    args = ['osascript'] + [x for line in script for x in ('-e', line)] + [text]
    out = subprocess.run(args, capture_output=True, text=True, check=False)
    return dialog_agreed(out.returncode, out.stdout)


def dialog_agreed(returncode, stdout):
    if returncode != 0: return False  # 나중에(취소 버튼) 또는 창 실패
    return f'button returned:{UPLOAD}' in stdout and 'gave up:true' not in stdout


def notify(message):
    """맥 알림(실패해도 무시)"""
    subprocess.run(['osascript', '-e', 'on run argv', '-e', f'display notification (item 1 of argv) with title "{TITLE}"',
                    '-e', 'end run', message], capture_output=True, check=False)


def battery_low():
    """배터리로 돌고 있고 20% 미만이면 True. 확인할 수 없으면 False"""
    out = subprocess.run(['pmset', '-g', 'batt'], capture_output=True, text=True, check=False).stdout
    return parse_battery_low(out)


def parse_battery_low(out):
    if "'Battery Power'" not in out: return False
    m = re.search(r'(\d+)%', out)
    return bool(m) and int(m.group(1)) < LOW_BATTERY


def on_battery():
    """배터리로 돌고 있으면 True. 확인할 수 없으면 False"""
    try: out = subprocess.run(['pmset', '-g', 'batt'], capture_output=True, text=True, check=False, timeout=10).stdout
    except (OSError, subprocess.SubprocessError): return False
    return parse_on_battery(out)


def parse_on_battery(out):
    return "'Battery Power'" in out


def _read(cmd):
    """명령 출력. 실행하지 못하면 ''"""
    try: return subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=10).stdout
    except (OSError, subprocess.SubprocessError): return ''


IOREG_LID = ['ioreg', '-r', '-k', 'AppleClamshellState', '-d', '1']
SYSTEM_STATE = ['pmset', '-g', 'systemstate']


def lid_closed():
    """덮개가 닫혔거나, 잠든 맥이 화면 없이 잠깐 깨어난 틈(DarkWake)이면 True. 덮개가 없는 맥이거나 확인할 수 없으면 False.
    12/7 밤 덮개를 닫은 뒤 DarkWake 틈에 돈 확인이 ioreg 검사만으로는 걸러지지 않았다"""
    return parse_lid_closed(_read(IOREG_LID)) or parse_dark_wake(_read(SYSTEM_STATE))


def parse_lid_closed(out):
    """ioreg 출력 → 덮개가 닫혔나. 바깥 화면을 물려 덮개를 닫아도 잠들지 않는 맥(AppleClamshellCausesSleep = No)은 열린 것으로 본다"""
    return '"AppleClamshellState" = Yes' in out and '"AppleClamshellCausesSleep" = No' not in out


def parse_dark_wake(out):
    """pmset -g systemstate 출력 → 화면 없이 깨어났나(기능 목록에 Graphics가 없다). 읽지 못하면 False"""
    caps = _capabilities(out)
    return caps is not None and 'Graphics' not in caps.split()


def _capabilities(out):
    m = re.search(r'Capabilities are:(.*)', out)
    return m.group(1).strip() if m else None


def wake_note():
    """로그에 남길 지금 맥 상태: '덮개 No · CPU Graphics Audio Network'. 읽지 못한 값은 ?"""
    m = re.search(r'"AppleClamshellState" = (\w+)', _read(IOREG_LID))
    return f"덮개 {m.group(1) if m else '?'} · {_capabilities(_read(SYSTEM_STATE)) or '?'}"


def keep_awake():
    """이 프로세스가 끝날 때까지 맥이 잠들지 않게 한다(화면은 꺼져도 된다)"""
    try: subprocess.Popen(['caffeinate', '-i', '-w', str(os.getpid())])
    except OSError: pass


def now_utc():
    return dt.datetime.now(dt.timezone.utc)
