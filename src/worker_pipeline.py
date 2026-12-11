"""클립 작업기: clip-worker 작업을 분석해 report를 보낸다 (metros ADR-0052, 계약 v1, 제안 ADR-0054).

늘 켜 두는 프로그램이 아니다. owner가 사이트에서 클립 만들기를 누른 뒤 tools/worker.py를 실행하면
남은 작업을 모두 처리하고 끝난다(run_all).

유튜브 로그인이 되어 있으면(youtube 인자) claim에 youtube_ready=True를 보내 업로드·내리기 작업도 받는다.
로그인이 없거나 만료됐으면 youtube_ready=False라 서버는 analyze 작업만 준다.

- 허락받은 채널(협회 중계)의 영상만 받는다. 받기 전에 yt-dlp로 채널 ID를 확인한다.
- 그 경기에 협회 영상이 둘 이상이면(제목이 틀린 다른 경기 영상이 붙은 경우) 모두 분석해 정렬 비용이 낮은 쪽을 보낸다.
- 팀원 채널 영상(미러)은 1차 범위 밖이다(계획 D5).
- 분석 순서는 main()과 같다: 건강검사 -> 긴 정지 마스킹 -> 윗줄/아랫줄 둘 다 분할·정렬 -> 비용 낮은 쪽.
"""
import contextlib, glob, io, json, os, subprocess, sys, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import metros_clipper as m  # noqa: E402
from clip_worker_client import AuthError, ConflictError, ContractError, RejectedError, WorkerError  # noqa: E402
import progress  # noqa: E402
import reqlog  # noqa: E402
import resilience as rz  # noqa: E402
from record_from_task import record_from_task  # noqa: E402
from report_from_pas import marks_from_pas, report_from_pas  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKER_VERSION = '0.1.0'
# 허락받은 채널 (공개 정보, metros supabase/functions/_shared/youtube/feed.ts와 같다)
ASSOCIATION_CHANNEL_ID = 'UCTZll_CNUPwUfJJnrxSYfBg'
TEAM_CHANNEL_ID = 'UCNmrWmyvLdC3uHALDYQFwfA'


class WorkerStop(Exception):
    """작업을 끝낼 수 없음. code는 clip-worker fail 메시지로 보낸다(이름·경로 없이)"""
    code = 'worker_error'


class ChannelNotAllowed(WorkerStop):
    code = 'channel_not_allowed'


class NoAssociationVideo(WorkerStop):
    code = 'no_association_video'


class VideoGone(WorkerStop):
    code = 'video_unavailable'


ytdlp_gap = None   # yt-dlp 호출 사이 간격(rz.Spacer). 작업기가 켠다(tools/worker.py), 없으면 바로 부른다
can_analyze = lambda: True   # 분석을 받아도 되나. 확인 모드는 배터리면 False(tools/worker.py, 사이트 ADR-0061). 물어볼 때마다 본다


def _yt(fn, what=''):
    """yt-dlp를 부르는 일을 하고, 실패를 끊김(Transient)·막힘(BotBlocked)·영상 없음(VideoGone)으로 바꾼다.
    what은 요청 이름이다. 나간 요청은 기록하고(reqlog), 막혔으면 그 이름을 들고 올린다"""
    def why(e):
        if isinstance(e, subprocess.TimeoutExpired): return {'why': 'timeout'}
        return rz.ytdlp_detail(e) if _is_ytdlp(e) else {}
    gap = ytdlp_gap
    if gap: gap.wait()
    rz.check_lid()   # 덮개가 닫힌 동안에는 보내지 않는다
    try: return _yt_call(fn, what, why)
    finally:
        if gap: gap.done()


def _yt_call(fn, what, why):
    try: return reqlog.call('ytdlp', what, fn, why=why)
    except subprocess.TimeoutExpired: raise rz.Transient() from None
    except subprocess.CalledProcessError as e:
        if not _is_ytdlp(e): raise
        kind = rz.ytdlp_kind(e)
        if kind == 'bot': raise rz.BotBlocked(what) from None
        if kind == 'gone': raise VideoGone() from None
        raise rz.Transient() from None


def _is_ytdlp(e):
    return isinstance(e, subprocess.CalledProcessError) and 'yt_dlp' in ' '.join(map(str, e.cmd or []))


READING, RECEIVING = '영상 정보 읽기', '영상 받기'   # 막혔을 때 남기는 요청 이름
_channels = {}   # 영상 ID → 채널 ID. 한 실행에서 영상마다 한 번만 묻는다(클립마다 물으면 경기당 수십 번)


def _note_block(e):
    """유튜브가 막았다: 어느 요청이었는지, 그 앞 한 시간에 무엇을 몇 번 보냈는지 남긴다"""
    note = rz.block_note(e)
    progress.update(stop_note=note)
    status, reason = rz.http_reason(e)
    said = f" ({' '.join(str(x) for x in (status, reason) if x)})" if status is not None else ''
    print(f"[작업기] 유튜브가 막았어요: {note or '어느 요청인지 모름'}{said}", flush=True)
    sent = ' · '.join(f'{rz.request_name(w)} {n}' for w, n in sorted(reqlog.counts().items(), key=lambda x: -x[1]))
    if sent: print(f'[작업기] 막히기 전 1시간 요청: {sent}', flush=True)


def channel_of(video_id):
    """영상의 채널 ID (받지 않고 정보만 읽는다). 한 번 읽은 영상은 다시 묻지 않는다"""
    if video_id in _channels: return _channels[video_id]
    cmd = [sys.executable, '-m', 'yt_dlp', '--skip-download', '--no-warnings', '--print', 'channel_id',
           f'https://www.youtube.com/watch?v={video_id}']
    out = _yt(lambda: subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=True), what=READING)
    channel = out.stdout.strip()
    if channel: _channels[video_id] = channel
    return channel


def run_alignment(rows, rec, known=None):
    """main()과 같은 순서로 분할·정렬하고 (건강검사, (정렬 결과, 비용, METROS 줄))을 돌려준다"""
    hl = m.health(rows); cuts = [c['t'] for c in hl['cuts']]
    rows, extra = m.mask_long_freezes(rows, hl); cuts = sorted(cuts + extra)
    best = None
    for tr in ('top', 'bot'):
        with contextlib.redirect_stdout(io.StringIO()):
            pas = m.segment(rows, tr, cuts, hl['starts_mid'], hl['ends_mid'])
            if not pas: continue
            res, cost, _ = m.align(pas, rec, rows, known_sides=known)
        if best is None or cost < best[1]: best = (res, cost, tr)
    return hl, best


def align_opponent(rows, opp_rec, team_row):
    """우리 줄(team_row)의 반대 줄로 상대 타석을 맞춘다. (정렬 결과, 비용) 또는 타석을 못 찾으면 None.
    상대 유니폼 제외 규칙을 쓰지 않고(drop_foreign=False) 좌우타 DB도 쓰지 않는다(known_sides=None)"""
    if not opp_rec: return None
    tr = 'bot' if team_row == 'top' else 'top'
    hl = m.health(rows); cuts = [c['t'] for c in hl['cuts']]
    rows, extra = m.mask_long_freezes(rows, hl); cuts = sorted(cuts + extra)
    with contextlib.redirect_stdout(io.StringIO()):
        pas = m.segment(rows, tr, cuts, hl['starts_mid'], hl['ends_mid'], drop_foreign=False)
        if not pas: return None
        res, cost, _ = m.align(pas, opp_rec, rows, known_sides=None)
    return res, cost


def known_sides():
    """좌/우타 DB(로컬 전용 data/sides_db.json)를 읽기만 한다. 미검증 결과로 DB를 고치지 않는다"""
    db = m.load_db(os.path.join(ROOT, 'data', 'sides_db.json'))
    return m.db_sides(db, m.switch_hitters(db))


# 원본 정리 ----------------------------------------------------------------------------------------
# 작업기가 만든 out_<id>/에만 표식 파일을 둔다. 원본 영상은 표식이 있는 폴더에서만 지운다.
# 표식이 없는 폴더(작업기 전에 손으로 만든 분석·검증용)는 건드리지 않는다. signals.json은 남긴다(다시 분석할 때 캐시).
MARK = '.worker'
MEDIA = ('analysis_360p.mp4', 'source_720p.mp4')
GETTING = '영상 받는 중'   # 상태 창 진행 줄
SWEEP_DAYS = 14


def video_dir(video_id):
    out = os.path.join(ROOT, f'out_{video_id}')
    if not os.path.isdir(out):
        os.makedirs(out); open(os.path.join(out, MARK), 'w').close()
    return out


def _owned(out):
    return os.path.exists(os.path.join(out, MARK))


def _remove(paths):
    freed = 0
    for p in paths:
        try: freed += os.path.getsize(p); os.remove(p)
        except OSError: pass
    return freed


def drop_analysis_video(video_id):
    """신호를 저장한 뒤 360p 분석 영상을 지운다(표식 있는 폴더만)"""
    out = os.path.join(ROOT, f'out_{video_id}')
    if _owned(out) and os.path.exists(os.path.join(out, 'signals.json')):
        _remove([os.path.join(out, 'analysis_360p.mp4')])


def release_media(task):
    """작업의 클립을 모두 올렸으면 그 영상의 원본과 이 작업의 클립 파일을 지운다. 지운 바이트 수를 돌려준다"""
    freed = 0
    for vid in sorted({it['source_video_id'] for it in task.get('items', [])}):
        out = os.path.join(ROOT, f'out_{vid}')
        if not _owned(out): continue
        freed += _remove([os.path.join(out, f) for f in MEDIA])
        freed += _remove(glob.glob(os.path.join(out, 'clips', f"{task['job_id'][:8]}_pa*.mp4")))
    return freed


def sweep_media(days=SWEEP_DAYS, now=time.time):
    """표식 있는 폴더에서 오래(기본 14일) 손대지 않은 영상 파일을 지운다. 실패·안 올리기로 남은 원본 정리용"""
    cutoff, paths = now() - days * 86400, []
    for out in glob.glob(os.path.join(ROOT, 'out_*')):
        if not _owned(out): continue
        for p in [os.path.join(out, f) for f in MEDIA] + glob.glob(os.path.join(out, 'clips', '*.mp4')):
            try:
                if os.path.getmtime(p) < cutoff: paths.append(p)
            except OSError: pass
    return _remove(paths)


def analyze_video(video_id, rec, opp_rec=None):
    """영상 하나를 받아 분석한다. 신호는 out_<id>/signals.json에 캐시하고, 캐시가 있으면 영상을 받지 않는다.
    상대 기록(opp_rec)이 있으면 같은 신호로 상대 타석도 맞춘다. 상대 쪽이 실패해도 우리 쪽 결과는 그대로 돌려준다"""
    out = video_dir(video_id)
    cache = os.path.join(out, 'signals.json')
    if os.path.exists(cache):
        with open(cache) as f: sig = json.load(f)
    else:
        progress.step(GETTING, folder=os.path.basename(out))
        ana, _ = _yt(lambda: m.download(f'https://www.youtube.com/watch?v={video_id}', out, need_src=False), what=RECEIVING)
        sig = m.analyze(ana, on_progress=progress.step); json.dump(sig, open(cache, 'w'))
        drop_analysis_video(video_id)
    hl, best = run_alignment(sig['rows'], rec, known_sides())
    if best is None: raise WorkerStop('우리 팀 타석을 찾지 못함')
    res, cost, tr = best
    opponent = None
    if opp_rec:
        try:
            o = align_opponent(sig['rows'], opp_rec, tr)
            if o is not None: opponent = dict(res=o[0], cost=o[1])
        except Exception as e:  # 이름이 들어갈 수 있어 종류만 남긴다
            print(f'[작업] 상대 타석 건너뜀: {type(e).__name__}', flush=True)
    return dict(res=res, cost=cost, freezes=hl['freezes'], team_row=tr, opponent=opponent)


def cut_clip(task, item, channel_of=channel_of):
    """업로드할 타석을 720p 원본에서 다시 인코딩하지 않고 자른다. (파일 경로, 길이 초)를 돌려준다"""
    vid = item['source_video_id']
    if item['source_channel'] != 'association' or channel_of(vid) != ASSOCIATION_CHANNEL_ID: raise ChannelNotAllowed(vid)
    out = video_dir(vid); os.makedirs(os.path.join(out, 'clips'), exist_ok=True)
    src = os.path.join(out, MEDIA[1])
    if not os.path.exists(src):   # 원본이 있으면 유튜브로 나가는 게 없다(요청으로 세지도, 간격을 기다리지도 않는다)
        progress.step(GETTING, folder=os.path.basename(out))
        try: _, src = _yt(lambda: m.download(f'https://www.youtube.com/watch?v={vid}', out, need_src=True, need_ana=False), what=RECEIVING)
        finally: progress.step(None)   # 받고 나면 막대는 올린 클립 수로 돌아간다
    path = os.path.join(out, 'clips', f"{task['job_id'][:8]}_pa{item['pa_no']:03d}.mp4")
    if not os.path.exists(path):
        subprocess.run([m.ffmpeg_exe(), '-y', '-loglevel', 'error', '-ss', str(item['start_s']), '-to', str(item['end_s']),
                        '-i', src, '-c', 'copy', '-avoid_negative_ts', 'make_zero', path], check=True)
    return path, max(1, min(3600, round(item['end_s'] - item['start_s'])))


def analyze_task(task, analyze_video=analyze_video, channel_of=channel_of):
    rec = record_from_task(task)
    try: opp_rec = record_from_task(task, 'opponent')
    except Exception as e:   # 타순에 없는 선수(ValueError) 등. 상대 쪽은 우리 report를 막지 않는다
        print(f'[작업] 상대 타석 건너뜀: {type(e).__name__}', flush=True); opp_rec = []
    videos = [v['youtube_video_id'] for v in task['videos'] if v['channel'] == 'association']
    if not videos: raise NoAssociationVideo()
    best = None
    for vid in videos:
        if channel_of(vid) != ASSOCIATION_CHANNEL_ID: raise ChannelNotAllowed(vid)
        r = analyze_video(vid, rec, opp_rec)
        print(f'[작업] {vid} 비용/타석 {r["cost"] / max(len(rec), 1):.2f}', flush=True)
        if r.get('opponent'):
            try: print(f'[작업] {vid} 상대 비용/타석 {r["opponent"]["cost"] / max(len(opp_rec), 1):.2f}', flush=True)
            except Exception as e:   # 상대 결과 모양이 틀리면 상대 쪽만 버린다
                print(f'[작업] 상대 타석 건너뜀: {type(e).__name__}', flush=True); r['opponent'] = None
        if best is None or r['cost'] < best[1]['cost']: best = (vid, r)
    vid, r = best
    report = report_from_pas(task['job_id'], vid, rec, r['res'], r['cost'], r['freezes'], r['team_row'])
    if r.get('opponent'):
        try: report['opponent'] = dict(align_cost_total=round(float(r['opponent']['cost']), 3),
                                       marks=marks_from_pas(opp_rec, r['opponent']['res'], r['freezes']))
        except Exception as e:   # 순서 다름(ValueError) 등이면 상대 쪽만 빼고 보낸다
            print(f'[작업] 상대 타석 건너뜀: {type(e).__name__}', flush=True)
    return report


def tick(client, analyze=analyze_task, youtube=None, check=rz.online, sleep=time.sleep):
    """한 번 묻고 처리한다. 돌려주는 값: idle · report:<상태> · rejected · fail · upload:<n/m> · takedown:<n>
    · stop:<이유>(이번 실행을 멈춤: offline·site·download·bot·lease·limit·quota·lid 등) · skip:<종류>
    끊김은 실패로 치지 않는다. 연결을 기다렸다 잇고, 안 되면 stop으로 멈춰 다음 실행에서 잇는다"""
    try: task = rz.retrying(lambda: client.claim(youtube_ready=youtube is not None, analyze=can_analyze()), check=check, sleep=sleep)['task']
    except rz.Transient: return 'stop:site' if check() else 'stop:offline'   # 인터넷은 되는데 사이트만 계속 안 되면 site
    except rz.LidClosed: return 'stop:lid'
    if task is None: return 'idle'
    progress.claimed(task)
    if task['kind'] in ('upload', 'takedown'):
        if youtube is None: return f"skip:{task['kind']}"
        return _youtube_task(youtube, task, check=check, sleep=sleep)
    if task['kind'] != 'analyze': return f"skip:{task['kind']}"
    job = task['job_id']
    try:
        try: report = rz.retrying(lambda: analyze(task), check=check, sleep=sleep)
        finally: progress.step(None)   # 분석이 어떻게 끝나든 진행 막대를 지운다
    except rz.Transient:
        return rz.stop_reason(check)
    except rz.LidClosed:
        return 'stop:lid'   # 작업은 그대로 둔다. 다음 실행에서 다시 받는다
    except rz.BotBlocked as e:
        _note_block(e); return 'stop:bot'
    except WorkerStop as e:
        client.fail(job, 'analyze', e.code); progress.game(task['game']['id'], job_status='failed'); return 'fail'
    except ValueError:
        client.fail(job, 'analyze', 'record_mismatch'); return 'fail'
    except Exception as e:  # 예외 메시지에는 경로가 들어갈 수 있어 종류만 보낸다
        client.fail(job, 'analyze', type(e).__name__); return 'fail'
    try:
        status = rz.retrying(lambda: client.report(report), check=check, sleep=sleep)['status']
        planned = sum(c.get('start_s') is not None for c in report.get('clips', []))
        progress.game(task['game']['id'], job_status=status, planned=planned or None, uploaded=0)
        return f"report:{status}"
    except rz.Transient:
        return 'stop:offline'
    except rz.LidClosed:
        return 'stop:lid'
    except ConflictError:
        return 'stop:lease'  # 오래 끊겨 임대가 끝났다. 다음 실행에서 다시 받으면 신호 캐시로 금방 끝난다
    except RejectedError as e:
        print(f'[작업] 서버 검사에 걸림: {e.reasons}', flush=True); return 'rejected'


MAX_TASKS_PER_RUN = 20


def _youtube_task(youtube, task, check=rz.online, sleep=time.sleep):
    """업로드·내리기 중 오류는 작업을 실패로 바꾸지 않는다. 끊김이면 연결을 기다렸다 잇고(이미 올린 클립은 다시 올리지 않는다),
    한도·막힘·그 밖의 오류면 이번 실행을 멈춘다. 다음 실행에서 잇는다"""
    from quota import QuotaExceeded
    for i in range(rz.RETRIES):
        try:
            if task['kind'] != 'upload': return youtube.takedown(task)
            r = youtube.upload(task)
            done = r.startswith('upload:') and len(set(r[7:].split('/'))) == 1
            if done: release_media(task)  # 이 작업의 클립을 모두 올렸으면 원본은 더 쓰지 않는다
            return r
        except QuotaExceeded:
            return 'stop:quota'
        except VideoGone:
            return f'stop:{task["kind"]} VideoGone'
        except rz.LidClosed:
            return 'stop:lid'
        except Exception as e:
            kind = rz.classify_upload_error(e)
            if kind == 'limit': progress.update(stop_note=rz.http_reason(e)[1] or None)  # 어느 한도인지(상태 창)
            if kind == 'bot': _note_block(e)                                             # 어느 요청이 막혔는지
            if kind in ('limit', 'bot'): return f'stop:{kind}'
            if kind != 'transient':
                if isinstance(e, WorkerError): print(f'[작업기] {e}', flush=True)  # 사이트가 준 까닭(토큰은 없다)
                return f'stop:{task["kind"]} {type(e).__name__}'
            if rz.lid_closed(): return 'stop:lid'   # 덮개가 닫혀 끊겼다. 기다리지도 다시 하지도 않는다
            if i == rz.RETRIES - 1: return rz.stop_reason(check)
            sleep(rz.CHECK_EVERY)
            if not rz.wait_online(check, sleep): return 'stop:offline'


def run_all(client, analyze=analyze_task, max_tasks=MAX_TASKS_PER_RUN, youtube=None, pause=None):
    """단발 실행: 작업이 없을 때(idle)까지 차례로 처리하고 결과 목록을 돌려준다.
    stop·skip이 나오면 같은 작업을 계속 받지 않게 멈춘다. pause가 있으면 분석 하나 뒤에 쉰다(영상 받기 간격)"""
    results = []
    while len(results) < max_tasks:
        r = tick(client, analyze, youtube)
        if r == 'idle': break
        results.append(r)
        if r.startswith(('skip:', 'stop:')): break
        if pause and r.startswith(('report:', 'fail', 'rejected')): pause()
    return results


# 이미 올린 경기 채우기 ---------------------------------------------------------------------------
MAX_MARK_TASKS = 30


def fill_marks(client, analyze_video=analyze_video, channel_of=channel_of, max_tasks=MAX_MARK_TASKS, pause=None,
               check=rz.online, sleep=time.sleep):
    """북마크가 덜 찬 끝난 작업을 받아 상대 타석만 맞춰 보낸다. 결과 목록: marks:ok · marks:rejected · marks:none · stop:<이유>
    멈추는 조건은 분석과 같다(막힘·덮개·끊김·배터리). 작업을 실패로 바꾸지 않는다: 서버가 내준 횟수로 끝낸다.
    pause가 있으면 영상을 새로 받은 작업 뒤에 쉰다(영상 받기 간격).
    한 실행에서 받은 job_id는 skip으로 보내 서버가 또 내주지 않게 한다(none·rejected 작업이 기회를 다 쓰지 않게).
    옛 서버가 skip을 몰라 같은 job_id를 또 주면 멈춘다"""
    results, seen = [], []
    while len(results) < max_tasks and can_analyze():
        try: task = rz.retrying(lambda: client.marks(skip=seen[-50:]) if seen else client.marks(), check=check, sleep=sleep)['task']
        except rz.Transient: results.append('stop:site' if check() else 'stop:offline'); break
        except rz.LidClosed: results.append('stop:lid'); break
        except (AuthError, ContractError): raise
        except WorkerError as e:   # 옛 사이트(400)는 이 일을 모른다. 할 일이 없는 것으로 본다
            print(f'[작업] 북마크 채우기 건너뜀: {e}', flush=True); break
        if task is None or task['job_id'] in seen: break
        seen.append(task['job_id'])
        r, fresh = _fill_one(client, task, analyze_video, channel_of, check, sleep)
        results.append(r)
        if r.startswith('stop:'): break
        if pause and fresh: pause()
    return results


def _fill_one(client, task, analyze_video, channel_of, check, sleep):
    """marks 작업 하나 → (결과, 영상을 새로 받았나)"""
    vid, fresh = task['source_video_id'], False
    try:
        try:
            rec, opp = record_from_task(task), record_from_task(task, 'opponent')
            if not opp: return 'marks:none', False
            fresh = not os.path.exists(os.path.join(ROOT, f'out_{vid}', 'signals.json'))
            # 채널 확인은 영상 받기를 지키는 규칙이다. 캐시가 있으면 받을 것이 없어 유튜브에 묻지 않는다
            if fresh and channel_of(vid) != ASSOCIATION_CHANNEL_ID: return 'marks:none', False
            r = rz.retrying(lambda: analyze_video(vid, rec, opp), check=check, sleep=sleep)
        finally: progress.step(None)
        if not r.get('opponent'): return 'marks:none', fresh
        opponent = dict(align_cost_total=round(float(r['opponent']['cost']), 3),
                        marks=marks_from_pas(opp, r['opponent']['res'], r['freezes']))
    except rz.Transient: return rz.stop_reason(check), fresh
    except rz.LidClosed: return 'stop:lid', fresh
    except rz.BotBlocked as e: _note_block(e); return 'stop:bot', fresh
    except Exception as e:   # WorkerStop·ValueError 등. 이름이 들어갈 수 있어 종류만 남긴다
        print(f'[작업] {vid} 북마크 건너뜀: {type(e).__name__}', flush=True); return 'marks:none', fresh
    try: done = rz.retrying(lambda: client.marked(task['job_id'], vid, opponent), check=check, sleep=sleep)
    except rz.Transient: return 'stop:offline', fresh
    except rz.LidClosed: return 'stop:lid', fresh
    except RejectedError as e:
        print(f'[작업] {vid} 북마크 서버 검사에 걸림: {e.reasons}', flush=True); return 'marks:rejected', fresh
    except (AuthError, ContractError): raise
    except WorkerError: return 'marks:none', fresh   # 409: 그 사이 작업이 바뀌었다
    n = done.get('marks'); n = len(n) if isinstance(n, list) else n   # 목록이면 개수만(선수 ID를 로그에 남기지 않는다)
    print(f"[작업] {vid} 상대 북마크 {n}개 · 비용/타석 {done.get('align_cost_per_pa')}", flush=True)
    return 'marks:ok', fresh


# 한 명령으로 작업 만들기 (사이트 ADR-0055) -----------------------------------------------------
ACTIVE_JOB = ('queued', 'analyzing', 'uploading', 'review')
CONSENT = '팀 채널에 일부공개로 올라가요'


def describe(g):
    return f"{g['date']} {g['squad_code']}조 vs {g['opponent']}"


def request_game(client, game_date, squad=None, assume_yes=False, ask=input, say=print):
    """그날 우리 경기를 찾아 owner 동의를 받은 뒤에만 작업을 만든다.
    돌려주는 값: requested · declined · choose · no_game · no_video · has_clips · in_progress"""
    games = client.games(game_date)['games']
    if squad: games = [g for g in games if g['squad_code'] == squad]
    if not games:
        say(f'[작업기] {game_date}에 우리 조 리그 경기가 없어요' + (f' ({squad}조)' if squad else '')); return 'no_game'
    if len(games) > 1:
        say(f'[작업기] {game_date}에 우리 경기가 둘이에요. --squad A 또는 --squad B로 골라 주세요:')
        for g in games: say(f'  {g["squad_code"]}조 vs {g["opponent"]}')
        return 'choose'
    g = games[0]
    if g['job_status'] in ACTIVE_JOB:
        say(f'[작업기] {describe(g)}: 이미 진행 중인 작업이 있어요. 이어서 처리해요'); return 'in_progress'
    if g['clip_count'] > 0:
        say(f'[작업기] {describe(g)}: 이미 클립이 {g["clip_count"]}개 있어요. 다시 만들려면 사이트에서 다시 만들기를 써 주세요')
        return 'has_clips'
    if not g['has_association_video']:
        say(f'[작업기] {describe(g)}: 협회 중계 영상이 붙지 않아 클립을 만들 수 없어요'); return 'no_video'
    if not assume_yes:
        answer = ask(f'{describe(g)} 클립을 만들어요. {CONSENT}. 계속할까요? [y/N] ')
        if answer != 'y':
            say('[작업기] 취소했어요. 아무것도 올리지 않았어요'); return 'declined'
    r = client.request(g['game_id'])
    say(f'[작업기] {describe(g)} 작업을 만들었어요'); return 'requested' if r.get('job_id') else 'declined'
