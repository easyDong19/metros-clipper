"""클립 작업기: 한 번 실행하면 clip-worker의 남은 작업을 모두 처리하고 끝난다 (사이트 ADR-0052·0054).

python tools/worker.py                       # 남은 작업: 분석 → 업로드·재생목록 → 내리기 → 재생목록 맞추기
python tools/worker.py --game 2026-07-04     # 그 경기 작업을 만들고(동의를 묻는다) 이어서 처리 (사이트 ADR-0055)
python tools/worker.py --login               # 유튜브 팀 채널 로그인(처음, 그리고 7일마다 만료되면)
python tools/worker.py --watch               # launchd가 0·6·12·18시에 실행: 클립 없는 끝난 경기를 맥 창으로 묻고 처리 (사이트 ADR-0057)
python tools/worker.py --status              # 상태 창: 지금 단계·진행·연결 상태·예상 끝

owner가 사이트 경기 관리에서 클립 만들기를 누른 뒤 실행하거나, --game으로 작업을 직접 만든다.
--game은 경기와 공개 범위를 보여 주고 y를 입력해야 작업을 만든다(--yes면 그 입력으로 본다).
--watch는 tools/watch_install.sh로 launchd에 등록한다. 창에서 올리기를 누른 경기만 작업을 만든다.
설정은 저장소 루트의 .env에서 읽는다(셸 기록에 남기지 않으려고 환경 변수 대신 파일, 권한 600):
  CLIP_WORKER_URL=https://<프로젝트>.supabase.co/functions/v1/clip-worker
  CLIP_WORKER_TOKEN=<작업 토큰>
  YOUTUBE_REFRESH_TOKEN=<--login이 써 넣는다>
OAuth 클라이언트 파일은 secrets/client_secret.json(YOUTUBE_CLIENT_SECRET로 바꿀 수 있다). 토큰은 출력하지 않는다.
"""
import argparse, datetime as dt, fcntl, os, random, re, stat, subprocess, sys, time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src'))
from clip_worker_client import AuthError, ContractError, WorkerClient, WorkerError  # noqa: E402
import progress  # noqa: E402
import reqlog  # noqa: E402
import resilience as rz  # noqa: E402
import watch  # noqa: E402
import worker_pipeline as wp  # noqa: E402

LOGIN_HINT = '유튜브 로그인이 필요해요: python tools/worker.py --login'


def load_env(path):
    """KEY=VALUE 줄만 읽는다. 다른 사람이 읽을 수 있는 권한이면 경고한다"""
    if not os.path.exists(path): return {}
    if os.stat(path).st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        print('[경고] .env를 다른 사용자가 읽을 수 있어요: chmod 600 .env', flush=True)
    env = {}
    for line in open(path, encoding='utf-8'):
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line: continue
        k, v = line.split('=', 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


notify = watch.notify
STATUS_WINDOW = os.path.join(ROOT, 'tools', 'status_window.py')


def open_status_window():
    """상태 창을 따로 띄운다(이미 열려 있으면 창 쪽에서 그냥 끝난다). 닫아도 작업기는 계속 돈다"""
    try: subprocess.Popen([sys.executable, STATUS_WINDOW], start_new_session=True,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError: pass


def once(fn):
    done = []
    def run():
        if not done: done.append(1); fn()
    return run


START_RETRIES = 10   # 확인(--watch)을 시작할 때 끊기면 다시 해 보는 횟수


def nap(secs): time.sleep(secs)


def patiently(fn):
    """확인을 시작할 때의 연결: 끊기면 연결을 기다렸다 다시 한다. 계속 끊기면 rz.Transient.
    맥이 막 깨어났을 때는 요청이 도중에 끊기기도 한다(2026-12-03 18:09). 여기서 포기하면 그 확인이 통째로 사라진다.
    덮개가 닫혀서 끊긴 것이면 기다리지 않고 끝낸다(rz.LidClosed)"""
    return rz.retrying(fn, check=lambda: rz.online(), sleep=nap, retries=START_RETRIES, say=lambda s: print(s, flush=True))


def rest(span, stage=None):
    """쉬는 동안 상태 창에 다시 시작할 시각을 보인다"""
    secs = random.uniform(*span)
    progress.update(resume_at=time.time() + secs, **({'stage': stage, 'detail': None} if stage else {}))
    time.sleep(secs)
    progress.update(resume_at=None)


def refresh_games(client):
    """상태 창의 경기 목록을 서버 상태로 맞춘다(끝나지 않은 경기만, 날짜마다 한 번)"""
    games = progress.load()['games']
    dates = sorted({g['date'] for g in games.values() if g.get('date') and g.get('job_status') not in progress.DONE})
    for d in dates:
        for g in client.games(d)['games']:
            if g['game_id'] in games:
                status = g['job_status'] or ('done' if g['clip_count'] else None)
                progress.game(g['game_id'], job_status=status, uploaded=g['clip_count'])


def blocked_detail(cooldown):
    """유튜브가 막아 쉬는 동안의 이유 줄: 막힌 요청(알면) · 언제까지"""
    until = cooldown.until().astimezone().strftime('%m-%d %H:%M')
    return ' · '.join(x for x in (cooldown.what(), f'{until}까지') if x)


def waiting_analysis():
    """분석을 기다리는 경기가 있나(상태 창의 경기 목록 기준)"""
    return any(g.get('job_status') == 'queued' for g in progress.load()['games'].values())


def local_time(when):
    return when.astimezone().strftime('%m-%d %H:%M')


def take_lock(path):
    """작업기는 한 번에 하나만 돈다. 다른 작업기가 돌고 있으면 None"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    f = open(path, 'w')
    try: fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close(); return None
    return f


def watch_summary(results, rest_until=None):
    """확인 모드가 끝날 때 띄울 알림 문구(없으면 None). rest_until은 채널 업로드 한도로 올리기를 쉬는 시각"""
    ups = [r.split(':', 1)[1] for r in results if r.startswith('upload:')]
    fails = sum(r in ('fail', 'rejected') for r in results)
    parts = []
    if ups: parts.append(f"클립을 올렸어요 {', '.join(ups)}")
    if rest_until: parts.append(f'유튜브 채널 한도라 {rest_until}부터 이어서 올려요')
    elif 'stop:quota' in results or 'stop:limit' in results: parts.append('오늘 한도라 다음 확인 때 이어서 올려요')
    if 'stop:bot' in results: parts.append('유튜브가 요청을 잠시 막아서 24시간 쉬고 이어서 해요')
    if 'stop:download' in results:
        parts.append('영상을 받지 못해 다음 확인 때 다시 해요. 계속되면 yt-dlp를 업데이트해 주세요')
    if 'stop:site' in results: parts.append('사이트가 계속 응답하지 않아 다음 확인 때 다시 해요')
    reviews = results.count('report:review')
    if reviews: parts.append(f'확인이 필요한 경기 {reviews}개: 사이트 경기 관리에서 올릴지 골라 주세요')
    if fails: parts.append(f'작업 {fails}개가 실패했어요. 사이트 경기 관리에서 확인해 주세요')
    return ' · '.join(parts) or None


def youtube_runner(env, client, client_secret):
    """유튜브 로그인이 살아 있으면 업로드 실행기, 없거나 만료됐으면 None"""
    from youtube_client import YouTube, build_service, credentials
    from quota import QuotaLedger
    from upload_pipeline import UploadRunner, UploadState
    creds = credentials(env.get('YOUTUBE_REFRESH_TOKEN'), client_secret)
    if creds is None: return None
    state = os.path.join(ROOT, 'state')
    yt = YouTube(build_service(creds), QuotaLedger(os.path.join(state, 'quota.json')), spacer=rz.Spacer(rz.API_GAP))
    return UploadRunner(client, yt, wp.cut_clip, UploadState(os.path.join(state, 'uploads.json')),
                        sync_state_path=os.path.join(state, 'sync.json'), pause=lambda: rest(rz.UPLOAD_PAUSE),
                        playlist_pause=lambda: rest(rz.PLAYLIST_PAUSE))


def main():
    ap = argparse.ArgumentParser(description='클립 작업기: 남은 작업을 모두 처리하고 끝난다')
    ap.add_argument('--env', default=os.path.join(ROOT, '.env'))
    ap.add_argument('--login', action='store_true', help='유튜브 팀 채널 계정으로 로그인(브라우저 동의)')
    ap.add_argument('--game', metavar='YYYY-MM-DD', help='그날 우리 조 리그 경기의 클립 작업을 만들고 이어서 처리')
    ap.add_argument('--squad', choices=['A', 'B'], help='그날 우리 경기가 둘일 때 조 고르기')
    ap.add_argument('--yes', action='store_true', help='--game의 업로드 동의 질문에 y로 답한 것으로 본다')
    ap.add_argument('--watch', action='store_true',
                    help='launchd용: 클립 없는 끝난 경기를 맥 확인 창으로 묻고, 동의한 경기와 남은 작업을 처리')
    ap.add_argument('--status', action='store_true', help='상태 창 열기(지금 단계·진행·연결 상태·예상 끝)')
    a = ap.parse_args()
    if a.status:
        return subprocess.run([sys.executable, STATUS_WINDOW]).returncode
    env = load_env(a.env)
    client_secret = env.get('YOUTUBE_CLIENT_SECRET') or os.path.join(ROOT, 'secrets', 'client_secret.json')

    if a.watch and (a.game or a.login): sys.exit('--watch는 --game·--login과 같이 쓰지 않아요.')
    if a.game and not re.fullmatch(r'\d{4}-\d{2}-\d{2}', a.game): sys.exit('--game은 2026-07-04처럼 써 주세요.')
    if a.login:
        from youtube_client import login
        if not os.path.exists(client_secret): sys.exit('secrets/client_secret.json이 없어요.')
        login(client_secret, a.env)
        return print('[작업기] 유튜브 로그인을 저장했어요. 7일 뒤 만료되면 다시 로그인해 주세요.')

    if not env.get('CLIP_WORKER_URL') or not env.get('CLIP_WORKER_TOKEN'):
        sys.exit('.env에 CLIP_WORKER_URL과 CLIP_WORKER_TOKEN을 넣어 주세요. (.env.example 참고)')
    if a.watch: print(f'[작업기] 확인 {dt.datetime.now():%Y-%m-%d %H:%M}', flush=True)
    lock = take_lock(os.path.join(ROOT, 'state', 'worker.lock'))  # 끝날 때까지 쥐고 있는다
    if lock is None: return print('[작업기] 다른 작업기가 실행 중이에요. 끝나면 다시 실행해 주세요', flush=True)
    progress.configure(os.path.join(ROOT, 'state', 'status.json'))
    reqlog.configure(os.path.join(ROOT, 'state', 'requests.jsonl')); reqlog.trim()   # 유튜브로 나간 요청 기록
    started = time.time()
    progress.update(pid=os.getpid(), started_at=started, finished_at=None, stop=None, stop_note=None, step=None, stage='시작',
                    detail=None, resume_at=None, current_game=None, next_check=watch.next_check(started) if a.watch else None)
    wp.can_analyze = (lambda: not watch.on_battery()) if a.watch else (lambda: True)   # 확인 모드는 전원이 연결됐을 때만 분석한다
    if a.watch:   # 건너뛴 까닭도 상태 창에 남긴다
        print(f'[작업기] 맥 상태: {watch.wake_note()}', flush=True)   # 덮개 검사를 지나가도 그때 읽은 값을 남긴다
        if watch.lid_closed():   # 덮개가 닫힌 맥은 예약 시각에 화면 없이 잠깐만 깨어난다. 그 틈에는 아무것도 묻지 않는다
            progress.finish('lid'); return print('[작업기] 덮개가 닫혀 있어 다음 확인 때 해요', flush=True)
        if watch.battery_low():
            progress.finish('battery'); return print('[작업기] 배터리가 20% 미만이라 다음 확인 때 해요', flush=True)
        watch.keep_awake()
        if not rz.wait_online(check=lambda: rz.online(), sleep=nap, say=lambda s: print(s, flush=True)):   # 깨어난 직후면 붙을 때까지
            progress.finish('offline'); return print('[작업기] 인터넷에 닿지 않아 다음 확인 때 해요', flush=True)
        progress.listen(once(open_status_window))
    client = WorkerClient(env['CLIP_WORKER_URL'], env['CLIP_WORKER_TOKEN'])
    start = patiently if a.watch else (lambda fn: fn())   # 손으로 돌릴 때는 기다리지 않고 바로 알린다
    try:
        runner = start(lambda: youtube_runner(env, client, client_secret))
        if runner is None:
            print(f'[작업기] {LOGIN_HINT} · 지금은 분석만 해요', flush=True); notify(LOGIN_HINT)
        hello = start(lambda: client.hello(wp.WORKER_VERSION, youtube_ready=runner is not None))
        print(f"[작업기] 연결됨 · 오늘 올린 클립 {hello['uploads_today']}/{hello['daily_upload_limit']}", flush=True)
        progress.set_uploads(hello['uploads_today'], hello['daily_upload_limit'])
        if a.watch:
            made = watch.check(client, os.path.join(ROOT, 'state', 'watch.json'), watch.ask_dialog, notify,
                               watch.now_utc(), say=lambda s: print(s, flush=True))
            for g in made:
                progress.game(g['game_id'], date=g['date'], squad=g['squad_code'], opponent=g['opponent'],
                              job_status='queued')
        try: refresh_games(client)
        except WorkerError: pass  # 목록 맞추기는 다음 실행 때
        if a.game:
            made = wp.request_game(client, a.game, squad=a.squad, assume_yes=a.yes)
            if made not in ('requested', 'in_progress'): return progress.finish('done')
        cooldown = rz.Cooldown(os.path.join(ROOT, 'state', 'cooldown.json'))
        if cooldown.active():
            until = cooldown.until().astimezone().strftime('%m-%d %H:%M')
            print(f'[작업기] 유튜브가 막아서 {until}까지 쉬어요 (state/cooldown.json을 지우면 바로 해요)', flush=True)
            return progress.finish('bot', blocked_detail(cooldown))
        upload_rest = rz.Cooldown(os.path.join(ROOT, 'state', 'upload_rest.json'))   # 채널 업로드 한도에 닿은 뒤
        if upload_rest.active():   # 자리가 나기 전에는 올려도 거절된다. 확인 때마다 거절당할 요청을 보내지 않는다
            until = local_time(upload_rest.until())
            print(f'[작업기] 유튜브 채널 업로드 한도라 {until}까지 쉬어요 (state/upload_rest.json을 지우면 바로 해요)', flush=True)
            return progress.finish('limit', upload_rest.what(), until=until)
        if runner is not None:
            try: runner.settle_all()   # 지난 실행이 남긴 올린 영상 기록(중복이면 지운다)
            except Exception as e: print(f'[작업기] 남은 기록 정리는 다음 실행 때: {type(e).__name__}', flush=True)
        results = wp.run_all(client, youtube=runner, pause=lambda: rest(rz.DOWNLOAD_PAUSE, '쉬는 중'))
        full = len(results) >= wp.MAX_TASKS_PER_RUN
        # 이미 올린 경기의 상대 타석 북마크: 확인 모드에서, 우리 작업이 멈추지 않고 다 끝났고 분석할 수 있을 때만
        if a.watch and not full and not (results and results[-1].startswith(('stop:', 'skip:'))) and wp.can_analyze():
            try: results += wp.fill_marks(client, pause=lambda: rest(rz.DOWNLOAD_PAUSE, '쉬는 중'))
            except (AuthError, ContractError, rz.LidClosed): raise
            except Exception as e:   # 채우기 오류로 이번 실행의 맞추기·알림·정리를 놓치지 않는다(종류만 남긴다)
                print(f'[작업] 북마크 채우기 건너뜀: {type(e).__name__}', flush=True)
        if 'stop:bot' in results: cooldown.start(what=progress.load().get('stop_note'))
        if 'stop:limit' in results and progress.load().get('stop_note') == rz.CHANNEL_LIMIT:
            upload_rest.start(until=rz.upload_slot_at(reqlog.rows()), what=rz.CHANNEL_LIMIT)
        if runner is not None and 'stop:bot' not in results and 'stop:lid' not in results:
            changed = any(r.startswith(('upload:', 'takedown:')) for r in results)
            try: results.append(runner.sync(force=changed))
            except Exception as e: results.append(f'stop:sync {type(e).__name__}')  # 맞추기는 다음 실행 때 다시 한다
    except (AuthError, ContractError) as e:
        progress.finish('auth')
        if a.watch: notify('작업기를 확인해 주세요: 토큰이나 버전이 맞지 않아요')
        sys.exit(f'[작업기] {e}')
    except rz.LidClosed:
        progress.finish('lid'); return print('[작업기] 덮개가 닫혀 다음 확인 때 이어서 해요', flush=True)
    except rz.Transient:
        progress.finish('offline'); return print('[작업기] 사이트에 닿지 않아 다음 확인 때 해요', flush=True)
    except WorkerError as e:
        progress.finish('site')
        sys.exit(f'[작업기] {e} · 잠시 뒤 다시 실행해 주세요')
    except KeyboardInterrupt:
        progress.finish('interrupted'); raise
    except Exception as e:  # 예상 못 한 오류도 상태 창에 남긴다(메시지에는 경로가 들어갈 수 있어 종류만)
        progress.finish('error', type(e).__name__); raise
    stop = progress.stop_from_results(results, note=progress.load().get('stop_note'), full=full)
    if stop['code'] == 'done' and not wp.can_analyze() and waiting_analysis(): stop = {'code': 'power'}   # 할 일이 남았는데 배터리라 쉰다
    if stop['code'] == 'bot' and cooldown.active(): stop['detail'] = blocked_detail(cooldown)   # 언제까지 쉬는지도
    if stop['code'] == 'limit' and upload_rest.active(): stop['until'] = local_time(upload_rest.until())
    progress.finish(**stop)
    freed = wp.sweep_media()
    if freed: results.append(f'clean:{freed / 1e9:.1f}GB')
    shown = [r for r in results if r != 'sync:skip']
    summary = watch_summary(results, rest_until=stop.get('until'))
    if a.watch and summary: notify(summary)
    if not shown: print('[작업기] 할 일이 없어요', flush=True)
    for r in shown: print(f'[작업기] {r}', flush=True)


if __name__ == '__main__':
    wp.ytdlp_gap = rz.Spacer(rz.YTDLP_GAP)   # yt-dlp 호출 사이를 띄운다(실제 실행에서만. 테스트는 main()을 바로 불러 기다리지 않는다)
    rz.lid_closed = watch.lid_closed          # 도는 중에 덮개가 닫히면 그 실행을 끝낸다
    try: main()
    except KeyboardInterrupt: sys.exit('[작업기] 멈췄어요. 다시 실행하면 이어서 해요')
