"""끊김과 유튜브 차단 대비 (사이트 ADR-0057 확인 모드에서 며칠씩 돌 때).

- 끊김(인터넷·맥 잠자기·연결 오류)은 실패가 아니다. 30초마다 연결을 확인하고, 돌아오면 그 자리에서 잇는다.
  10분 넘게 안 돌아오면 이번 실행만 멈추고 다음 확인 때 잇는다. 작업을 실패로 바꾸지 않는다.
- 유튜브가 봇 확인·요청 과다(429)로 막으면 다시 두드리지 않는다. 24시간 쉬고(state/cooldown.json) 알린다.
  우회(프록시·쿠키·브라우저 흉내)는 하지 않는다. 받는 영상은 허락받은 협회 채널뿐이다.
- 영상이 사라졌거나 비공개면 다시 해도 소용없으니 실패로 둔다.
- 받기·올리기는 한 번에 하나씩, 사이에 쉬는 시간을 둔다(pace).
"""
import datetime as dt, http.client, json, os, random, socket, ssl, time, urllib.error, urllib.request

CHECK_URLS = ('https://www.youtube.com/generate_204',)
CHECK_EVERY = 30
WAIT_LIMIT = 600
RETRIES = 3
COOLDOWN_HOURS = 24
# 상대 서버에 몰아 보내지 않는다(초, 그 사이에서 무작위). 하루 90클립이 한도라 느려도 하루 안에 끝난다.
# 한 경기가 사이트의 올리기 임대(180분) 안에 끝나야 한다(tests/test_pace.py).
DOWNLOAD_PAUSE = (180, 420)  # 영상 하나 받아 분석한 뒤 쉬는 시간
UPLOAD_PAUSE = (60, 90)      # 클립 하나 올린 뒤 쉬는 시간
PLAYLIST_PAUSE = (30, 60)    # 재생목록 하나 만든 뒤 쉬는 시간(2026-12-03: 연달아 만들다 막힌 것으로 보인다)
API_GAP = (5, 10)            # 유튜브 API 요청 사이(앞 요청이 끝난 뒤부터)
YTDLP_GAP = (30, 60)         # yt-dlp 호출 사이(채널 확인 → 영상 받기)

NETWORK_ERRORS = (urllib.error.URLError, ConnectionError, TimeoutError, socket.timeout, socket.gaierror, ssl.SSLError,
                  http.client.HTTPException)

BOT_SIGNS = ('not a bot', 'http error 429', 'too many requests', 'rate-limited', 'rate limited')
GONE_SIGNS = ('video unavailable', 'video is unavailable', 'private video', 'has been removed', 'members-only', 'this video is not available',
              'account associated with this video has been terminated')


class Transient(Exception):
    """잠깐의 끊김. 연결이 돌아오면 다시 하면 된다"""


class LidClosed(Exception):
    """맥 덮개가 닫혔다. 이번 실행을 끝낸다(작업 실패가 아니다). 다음 확인 때 덮개가 열려 있으면 이어서 한다"""


class BotBlocked(Exception):
    """유튜브가 이 맥의 요청을 막았다(봇 확인·429). 하루 쉰다. 메시지는 막힌 요청(영상 정보 읽기·영상 받기)"""


def classify_ytdlp(text):
    """yt-dlp 오류 출력 → 'bot' · 'gone' · 'transient'"""
    t = (text or '').lower()
    if any(s in t for s in BOT_SIGNS): return 'bot'
    if any(s in t for s in GONE_SIGNS): return 'gone'
    return 'transient'


def http_reason(e):
    """googleapiclient HttpError의 (상태, 이유). 다른 예외면 (None, '')"""
    status = getattr(getattr(e, 'resp', None), 'status', None)
    if status is None: return None, ''
    try: reason = json.loads(e.content.decode())['error']['errors'][0]['reason']
    except Exception: reason = ''
    return int(status), reason


def is_network_error(e):
    """인터넷이 끊겼을 때 나는 오류(구글 라이브러리의 연결 오류 포함)"""
    if isinstance(e, (Transient,) + NETWORK_ERRORS): return True
    mod, name = type(e).__module__, type(e).__name__
    return mod.startswith('httplib2') or name in ('TransportError', 'ServerError')


def classify_upload_error(e):
    """올리기 중 오류 → 'transient'(다시) · 'limit'(오늘은 그만) · 'bot'(하루 쉼) · 'stop'(사람이 봐야 함)"""
    if isinstance(e, BotBlocked): return 'bot'
    if is_network_error(e): return 'transient'
    status, reason = http_reason(e)
    if status is None: return 'stop'
    if reason in ('quotaExceeded', 'dailyLimitExceeded', 'uploadLimitExceeded'): return 'limit'
    if status == 429 or reason in ('rateLimitExceeded', 'userRateLimitExceeded'): return 'bot'
    if status >= 500: return 'transient'
    return 'stop'


REQUEST_NAMES = {'videos.insert': '클립 올리기', 'videos.delete': '클립 지우기', 'videos.list': '클립 확인',
                 'playlists.insert': '재생목록 만들기', 'playlists.update': '재생목록 이름 바꾸기', 'playlists.list': '재생목록 읽기',
                 'playlistItems.insert': '재생목록에 넣기', 'playlistItems.delete': '재생목록에서 빼기',
                 'playlistItems.list': '재생목록 항목 읽기'}


def request_name(what):
    """요청 기록의 이름(유튜브 API 메서드) → 화면·기록에 쓰는 말"""
    return REQUEST_NAMES.get(what, what)


def http_detail(e):
    """유튜브 API 오류에서 요청 기록에 남길 것: 상태 · 이유 · 유튜브가 준 문구 · Retry-After (다른 예외면 빈 dict)"""
    status, reason = http_reason(e)
    if status is None: return {}
    try: message = str(json.loads(e.content.decode())['error'].get('message') or '')[:200]
    except Exception: message = ''
    resp = getattr(e, 'resp', None)
    retry = resp.get('retry-after') if hasattr(resp, 'get') else None
    return {'status': status, 'reason': reason, 'message': message, 'retry_after': retry}


def ytdlp_detail(e):
    """yt-dlp 오류에서 요청 기록에 남길 것: 종류(why), 막힘이면 걸린 표지와 유튜브가 준 문구.
    다른 오류 문구에는 파일 경로가 들어갈 수 있어 남기지 않는다"""
    out = ' '.join(x for x in (getattr(e, 'stderr', None), getattr(e, 'stdout', None)) if isinstance(x, str))
    kind = classify_ytdlp(out)
    if kind != 'bot': return {'why': kind}
    line = next((ln.strip() for ln in out.splitlines() if 'ERROR' in ln), out.strip())
    return {'why': kind, 'sign': next(s for s in BOT_SIGNS if s in out.lower()), 'message': line[:200]}


def block_note(e):
    """막힌 요청이 무엇이었나(상태 창·기록용, 토큰이나 경로는 없다). 모르면 None"""
    if isinstance(e, BotBlocked): return str(e) or None
    status, reason = http_reason(e)
    if status is None: return None
    what = getattr(e, 'what', None)
    return request_name(what) if what else f'유튜브 API {reason or status}'


lid_closed = lambda: False   # 덮개가 닫혔나. 작업기가 켠다(tools/worker.py), 없으면 늘 열린 것으로 본다(테스트·단발 호출)


def check_lid():
    """덮개가 닫혀 있으면 LidClosed. 유튜브로 요청을 보내기 직전에 부른다.
    덮개가 닫힌 맥은 2~45초씩만 깨어나서, 그 틈에 나간 요청은 끊기고 재시도만 쓴다(2026-12-06)"""
    if lid_closed(): raise LidClosed()


def online(urls=CHECK_URLS, timeout=10):
    """인터넷과 유튜브에 닿으면 True (응답 코드는 따지지 않는다)"""
    for u in urls:
        try: urllib.request.urlopen(urllib.request.Request(u, method='HEAD'), timeout=timeout).close()
        except urllib.error.HTTPError: pass
        except Exception: return False
    return True


def wait_online(check=online, sleep=time.sleep, every=CHECK_EVERY, limit=WAIT_LIMIT, say=print):
    """연결이 돌아올 때까지 30초마다 확인한다. 10분 안에 돌아오면 True"""
    waited = 0
    while True:
        if check(): return True
        if waited >= limit: return False
        if waited == 0:
            say('[작업기] 연결이 끊겼어요. 돌아오면 이어서 해요')
            import progress
            progress.update(stage='연결 기다리는 중', resume_at=None)
        sleep(every); waited += every


def retrying(fn, check=online, sleep=time.sleep, retries=RETRIES, say=print):
    """끊김이면 잠깐 쉬고 연결을 기다렸다 다시 한다. 연결이 안 돌아오거나 계속 끊기면 Transient"""
    for i in range(retries):
        try: return fn()
        except Exception as e:
            if not is_network_error(e): raise
            if lid_closed(): raise LidClosed() from None   # 덮개가 닫혀 끊겼다. 기다리지 않는다
            if i == retries - 1: raise Transient() from None
            sleep(CHECK_EVERY)
            if not wait_online(check, sleep, say=say): raise Transient() from None


def stop_reason(check=online):
    """끊김으로 멈출 때의 결과: 덮개가 닫혔으면 lid, 인터넷이 없으면 offline, 있는데도 계속 실패하면 download"""
    if lid_closed(): return 'stop:lid'
    return 'stop:offline' if not check() else 'stop:download'


def pause(span, sleep=time.sleep, rand=random.uniform):
    sleep(rand(*span))


class Spacer:
    """같은 곳으로 나가는 요청 사이를 띄운다. 앞 요청이 끝난(done) 뒤 span초가 지나야 다음 요청이 나간다(wait)"""

    def __init__(self, span, clock=time.monotonic, sleep=time.sleep, rand=random.uniform):
        self.span, self.clock, self.sleep, self.rand, self.last = span, clock, sleep, rand, None

    def wait(self):
        if self.last is None: return
        left = self.last + self.rand(*self.span) - self.clock()
        if left > 0: self.sleep(left)

    def done(self): self.last = self.clock()


class Cooldown:
    """유튜브가 막았을 때 쉬는 시각과 막힌 요청을 state/cooldown.json에 둔다"""

    def __init__(self, path, now=lambda: dt.datetime.now(dt.timezone.utc)):
        self.path, self.now = path, now

    def _load(self):
        try:
            with open(self.path, encoding='utf-8') as f: data = json.load(f)
        except (OSError, ValueError): return {}
        return data if isinstance(data, dict) else {}

    def until(self):
        try: return dt.datetime.fromisoformat(self._load()['until'])
        except (ValueError, KeyError, TypeError): return None

    def what(self):
        """막힌 요청(없거나 모르면 None)"""
        return self._load().get('what') or None

    def active(self):
        u = self.until(); return u is not None and self.now() < u

    def start(self, hours=COOLDOWN_HOURS, what=None, until=None):
        """until을 주면 그 시각까지, 없으면 hours 뒤까지 쉰다"""
        os.makedirs(os.path.dirname(self.path) or '.', exist_ok=True)
        until = until or self.now() + dt.timedelta(hours=hours)
        with open(self.path, 'w', encoding='utf-8') as f:
            json.dump({'until': until.isoformat(), **({'what': what} if what else {})}, f, ensure_ascii=False)
        return until


# 채널 업로드 한도: API 할당량(quota.py)과 별개고 유튜브가 숫자를 밝히지 않는다. 2026-12-04에 24시간 101개를 올린 뒤 거절됐다
CHANNEL_LIMIT = 'uploadLimitExceeded'
UPLOAD_WINDOW_HOURS = 24


def upload_slot_at(rows, now=None):
    """채널 업로드 한도에 닿았을 때 다시 올려 볼 시각: 지난 24시간에 올린 클립 중 가장 오래된 것이 24시간을 넘기는 때.
    한도가 24시간 단위로 풀린다고 보고 잡는다(추정). 그 전에는 올려도 거절되니 요청을 보내지 않는다. 기록이 없으면 24시간 뒤.
    rows는 요청 기록(reqlog.rows())"""
    now = now or dt.datetime.now(dt.timezone.utc)
    since = now.timestamp() - UPLOAD_WINDOW_HOURS * 3600
    ups = [r['t'] for r in rows if r.get('what') == 'videos.insert' and r.get('ok') and r['t'] >= since]
    first = dt.datetime.fromtimestamp(min(ups), dt.timezone.utc) if ups else now
    return first + dt.timedelta(hours=UPLOAD_WINDOW_HOURS)


def ytdlp_kind(e):
    """yt-dlp를 부른 subprocess 오류 → 'bot' · 'gone' · 'transient'"""
    out = ' '.join(x for x in (getattr(e, 'stderr', None), getattr(e, 'stdout', None)) if isinstance(x, str))
    return classify_ytdlp(out)
