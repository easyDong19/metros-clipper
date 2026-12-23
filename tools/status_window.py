"""작업기 상태 창: 지금 단계·진행 막대·연결 상태·예상 끝을 보여 준다 (사이트 ADR-0057 확인 모드).

python tools/worker.py --status      # 직접 열기
확인 모드가 할 일을 받으면 저절로 뜬다. 닫아도 작업기는 계속 돈다.
state/status.json을 2초마다 읽고, 연결(인터넷·사이트·유튜브)과 launchd 예약은 30초마다 확인한다. 토큰은 읽지 않는다.
진행 줄의 막대: 분석은 몇 %, 올리기는 클립 n/m. 영상을 받는 동안은 전체 크기를 몰라 받은 크기만 보이고, 크기가 늘 때만 막대가 움직인다.
맨 윗줄 점: 초록 = 도는 중, 회색 = 쉬는 중(다음 확인 때 저절로 이어 감), 빨강 = 멈춤(사람이 봐야 함). 멈췄으면 이유 줄이 붙는다.
"""
import datetime as dt, json, os, re, subprocess, sys, threading, time, urllib.error, urllib.parse, urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src'))
import progress  # noqa: E402
import watch  # noqa: E402

STATE = os.path.join(ROOT, 'state')
STATUS = os.path.join(STATE, 'status.json')
PIDFILE = os.path.join(STATE, 'window.pid')
REFRESH_MS = 2000
HEALTH_EVERY = 30
GREEN, RED, GRAY = '#2e9d5b', '#d64545', '#9a9a9a'
TONES = {'run': GREEN, 'rest': GRAY, 'stop': RED}
WATCH_LABEL = 'kr.metros.clipper.watch'   # tools/watch_install.sh와 같다
MISSED_AFTER = 15 * 60                    # 확인 예정 시각을 이만큼 넘기면 놓친 것으로 본다
RECEIVED = ('analysis_360p', 'source_720p')   # 받는 영상 파일 이름의 앞부분(.part·.f136 조각 포함)
BAR_W, BAR_H = 110, 8


def site_url():
    """.env의 clip-worker 주소에서 호스트만 꺼낸다(토큰 줄은 읽지 않는다)"""
    try:
        for line in open(os.path.join(ROOT, '.env'), encoding='utf-8'):
            if line.startswith('CLIP_WORKER_URL='):
                u = urllib.parse.urlparse(line.split('=', 1)[1].strip().strip('"\''))
                return f'{u.scheme}://{u.netloc}/'
    except OSError: pass
    return None


def reachable(url, timeout=8):
    try: urllib.request.urlopen(urllib.request.Request(url, method='HEAD'), timeout=timeout).close(); return True
    except urllib.error.HTTPError: return True     # 응답이 오면 닿은 것
    except Exception: return False


def cooldown_until():
    try:
        with open(os.path.join(STATE, 'cooldown.json'), encoding='utf-8') as f:
            u = dt.datetime.fromisoformat(json.load(f)['until'])
        return u if u > dt.datetime.now(dt.timezone.utc) else None
    except (OSError, ValueError, KeyError): return None


def alive(pid):
    try: os.kill(int(pid), 0); return True
    except (OSError, ValueError, TypeError): return False


def scheduled():
    """launchd에 확인 모드가 등록돼 있나. 알 수 없으면(맥이 아님 등) None"""
    try:
        r = subprocess.run(['launchctl', 'print', f'gui/{os.getuid()}/{WATCH_LABEL}'], capture_output=True, timeout=5)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError): return None


def hm(ts):
    return dt.datetime.fromtimestamp(ts).strftime('%H:%M')


def running(s):
    return alive(s.get('pid')) and not s.get('finished_at')


def died(s):
    """끝을 적지 못하고 사라졌다(강제 종료·재시동·예상 못 한 종료)"""
    return bool(s.get('pid')) and not s.get('finished_at') and not alive(s.get('pid'))


def next_due(s):
    """다음 확인 시각. 작업기는 시작할 때 다음 확인을 적는데, 그 시각을 넘겨 끝났으면 끝난 뒤의 첫 확인이다
    (도는 중에는 launchd가 새로 띄우지 않는다)"""
    due = s.get('next_check')
    if due and (s.get('finished_at') or 0) > due: due = watch.next_check(s['finished_at'])
    return due


def missed(s, now):
    due = next_due(s)
    return bool(due) and due + MISSED_AFTER < now.timestamp()


def received(s, root=ROOT):
    """지금 받고 있는 영상의 크기(바이트). 받는 중이 아니면 None. 작업 폴더(out_<영상 ID>) 안의 영상 파일 크기만 본다"""
    folder = (s.get('step') or {}).get('folder')
    if not folder or not re.fullmatch(r'out_[\w-]+', folder): return None
    try: return sum(e.stat().st_size for e in os.scandir(os.path.join(root, folder)) if e.name.startswith(RECEIVED))
    except OSError: return None


def progress_bar(s, received=None):
    """진행 줄: (글자, 0~1) · 얼마나 남았는지 모르면 (글자, None) · 보일 게 없으면 None"""
    if not running(s): return None
    step = s.get('step')
    if step:
        if step.get('frac') is not None: return f"{step['label']} · {round(step['frac'] * 100)}%", step['frac']
        return step['label'] + (f' · {round(received / 1e6)}MB' if received else ''), None
    g = s.get('games', {}).get(s.get('current_game')) or {}
    if s.get('stage') == progress.STAGE['upload'] and g.get('planned'):
        return f"클립 {g.get('uploaded', 0)}/{g['planned']}", min(1.0, g.get('uploaded', 0) / g['planned'])
    return None


def health_dots(h):
    """연결 줄의 점 [(이름, 글자, 색)]. 유튜브가 막아 쉬는 중이면 막힘으로 보인다(언제까지인지는 이유 줄에 있다)"""
    out = []
    for name in ('인터넷', '사이트', '유튜브'):
        ok = h.get(name)
        text, color = f'● {name}', GRAY if ok is None else GREEN if ok else RED
        if name == '유튜브' and h.get('cooldown'): text, color = '● 유튜브 막힘', RED
        out.append((name, text, color))
    return out


def tone(s, now, scheduled=None):
    """맨 윗줄 점의 뜻: run(도는 중) · rest(쉬는 중, 저절로 이어 감) · stop(멈춤, 사람이 봐야 함)"""
    if running(s): return 'run'
    if died(s) or progress.needs_look(s.get('stop')) or scheduled is False or missed(s, now): return 'stop'
    return 'rest'


def lines(s, now, scheduled=None, received=None):
    """상태 → 화면 줄 [(이름, 값)]. 창 없이 테스트할 수 있게 분리"""
    games = s.get('games', {})
    detail = f" · {s['detail']}" if s.get('detail') else ''
    why = None
    if running(s):
        stage = s.get('stage', '시작')
        if s.get('resume_at') and s['resume_at'] > now.timestamp():
            stage += f" · {max(1, round((s['resume_at'] - now.timestamp()) / 60))}분 뒤 이어서"
        doing = stage + detail
    elif died(s):
        doing = '멈춤' + (f" · {hm(s['updated_at'])}부터 기록 없음" if s.get('updated_at') else '')
        why = '끝맺지 못함' + (f" · {s['stage']}이었어요" if s.get('stage') else '')
    else:
        doing = '멈춤' if tone(s, now, scheduled) == 'stop' else '쉬는 중'   # 점 색과 글자가 같이 간다
        if s.get('finished_at'): doing += f" · {hm(s['finished_at'])}부터"
        why = progress.stop_label(s.get('stop'))
    out = [('지금', doing)]
    bar = progress_bar(s, received)
    if bar: out.append(('진행', bar[0]))
    if why: out.append(('이유', why))
    today = progress.uploads_today(s, now)   # 할당량 날짜가 바뀌었으면 0부터
    if s.get('daily_limit'): out.append(('오늘', f"올린 클립 {today}/{s['daily_limit']}"))
    if games:
        done = sum(g.get('job_status') in progress.DONE for g in games.values())
        left = progress.remaining_clips(games)
        end = progress.eta(games, today, now)
        total = f'경기 {done}/{len(games)} 끝'
        if left: total += f' · 클립 약 {left}개 남음' + (f' · {end.month}/{end.day}쯤 끝나요' if end else '')
        out.append(('전체', total))
    if not running(s):
        if scheduled is False: out.append(('다음', '예약 꺼짐'))
        elif missed(s, now): out.append(('다음', f"{hm(next_due(s))} 확인을 놓침"))
        elif next_due(s): out.append(('다음', f"{hm(next_due(s))} 확인"))
    return out


def game_rows(s):
    games = s.get('games', {})
    order = sorted(games.items(), key=lambda kv: (kv[1].get('date') or '', kv[1].get('squad') or ''))
    return [(progress.describe(g), progress.label(g), gid == s.get('current_game')) for gid, g in order]


class Window:
    def __init__(self):
        import tkinter as tk
        self.tk = tk
        self.root = tk.Tk()
        self.root.title('Metros 클립 작업기')
        self.root.geometry('420x590+80+80')
        self.root.minsize(380, 360)
        f = ('Apple SD Gothic Neo', 13)
        self.font, self.bold = f, (f[0], 13, 'bold')
        top = tk.Frame(self.root, padx=16, pady=14); top.pack(fill='x')
        self.rows = tk.Frame(top); self.rows.pack(fill='x')
        self.health = tk.Frame(top, pady=6); self.health.pack(fill='x')
        tk.Label(self.health, text='연결', width=4, anchor='w', font=self.bold).pack(side='left')
        self.dots = {}
        for name in ('인터넷', '사이트', '유튜브'):
            d = tk.Label(self.health, text=f'● {name}', fg=GRAY, font=f); d.pack(side='left', padx=(0, 10))
            self.dots[name] = d
        tk.Frame(self.root, height=1, bg='#d0d0d0').pack(fill='x', padx=16)
        # 닫기를 먼저 아래에 붙인다: 윗줄이 늘어도(이유 줄) 단추가 잘리지 않고 목록이 줄어든다
        tk.Button(self.root, text='닫기', command=self.root.destroy, font=f).pack(side='bottom', pady=(0, 12))
        self.list = tk.Text(self.root, font=f, width=1, height=12, relief='flat', padx=16, pady=8, highlightthickness=0,
                            cursor='arrow', tabs=('200',))
        self.list.pack(fill='both', expand=True)
        self.list.tag_configure('now', font=self.bold)
        self.list.tag_configure('status', foreground='#6b6b6b')
        self.health_state = {}
        self.busy = (None, 0)   # 받는 중 막대: (지난번 크기, 토막 위치)
        threading.Thread(target=self.check_health, daemon=True).start()
        self.root.lift(); self.root.attributes('-topmost', True)
        self.root.after(800, lambda: self.root.attributes('-topmost', False))
        self.refresh()

    def check_health(self):
        site = site_url()
        while True:
            net = reachable('http://captive.apple.com/hotspot-detect.html')
            yt = net and reachable('https://www.youtube.com/generate_204')
            st = net and site is not None and reachable(site)
            self.health_state = {'인터넷': net, '사이트': st, '유튜브': yt, 'cooldown': cooldown_until(),
                                 'scheduled': scheduled()}
            time.sleep(HEALTH_EVERY)

    def draw_bar(self, cell, frac, got):
        """진행 막대. frac이 없으면(받는 중) 받은 크기가 늘 때만 토막이 한 칸 움직인다"""
        c = self.tk.Canvas(cell, width=BAR_W, height=BAR_H, highlightthickness=0, bg='#d9d9d9')
        c.pack(side='left', padx=(0, 8))
        if frac is not None:
            c.create_rectangle(0, 0, round(BAR_W * frac), BAR_H, fill=GREEN, width=0); return
        last, pos = self.busy
        if got and got != last: pos = (pos + 1) % 5
        self.busy = (got, pos)
        c.create_rectangle(pos * BAR_W / 5, 0, (pos + 1) * BAR_W / 5, BAR_H, fill=GREEN, width=0)

    def refresh(self):
        tk, s, now = self.tk, progress.load(STATUS), dt.datetime.now(dt.timezone.utc)
        h = self.health_state
        for w in self.rows.winfo_children(): w.destroy()
        got = received(s)
        for i, (k, v) in enumerate(lines(s, now, h.get('scheduled'), got)):
            tk.Label(self.rows, text=k, width=4, anchor='w', font=self.bold).grid(row=i, column=0, sticky='nw', pady=2)
            cell = tk.Frame(self.rows); cell.grid(row=i, column=1, sticky='w', pady=2)
            if i == 0:   # 맨 윗줄 점: 도는 중 · 쉬는 중 · 멈춤
                tk.Label(cell, text='●', fg=TONES[tone(s, now, h.get('scheduled'))], font=self.font).pack(side='left', padx=(0, 4))
            if k == '진행': self.draw_bar(cell, progress_bar(s, got)[1], got)
            tk.Label(cell, text=v, anchor='w', justify='left', wraplength=310 if i == 0 else 200 if k == '진행' else 330, font=self.font).pack(side='left')
        for name, text, color in health_dots(h): self.dots[name].configure(text=text, fg=color)
        self.list.configure(state='normal'); self.list.delete('1.0', 'end')
        for name, status, now_row in game_rows(s):
            self.list.insert('end', name, ('now',) if now_row else ())
            self.list.insert('end', f'\t{status}\n', ('status',))
        self.list.configure(state='disabled')
        self.root.after(REFRESH_MS, self.refresh)


def main():
    os.makedirs(STATE, exist_ok=True)
    try:
        with open(PIDFILE) as f:
            if alive(f.read().strip()): return     # 이미 열려 있다
    except OSError: pass
    with open(PIDFILE, 'w') as f: f.write(str(os.getpid()))
    try: Window().root.mainloop()
    finally:
        try: os.remove(PIDFILE)
        except OSError: pass


if __name__ == '__main__':
    main()
