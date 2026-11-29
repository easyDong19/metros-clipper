"""클립 작업기: clip-worker 작업을 분석해 report를 보낸다 (metros ADR-0052, 계약 v1, 제안 ADR-0054).

늘 켜 두는 프로그램이 아니다. owner가 사이트에서 클립 만들기를 누른 뒤 tools/worker.py를 실행하면
남은 작업을 모두 처리하고 끝난다(run_all).

C1 범위: analyze만 한다. 업로드·재생목록·내리기(C2)가 없으므로 claim에 youtube_ready=False를 보내
서버가 analyze 작업만 주게 한다.

- 허락받은 채널(협회 중계)의 영상만 받는다. 받기 전에 yt-dlp로 채널 ID를 확인한다.
- 그 경기에 협회 영상이 둘 이상이면(제목이 틀린 다른 경기 영상이 붙은 경우) 모두 분석해 정렬 비용이 낮은 쪽을 보낸다.
- 팀원 채널 영상(미러)은 1차 범위 밖이다(계획 D5).
- 분석 순서는 main()과 같다: 건강검사 -> 긴 정지 마스킹 -> 윗줄/아랫줄 둘 다 분할·정렬 -> 비용 낮은 쪽.
"""
import contextlib, io, json, os, subprocess, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import metros_clipper as m  # noqa: E402
from clip_worker_client import RejectedError  # noqa: E402
from record_from_task import record_from_task  # noqa: E402
from report_from_pas import report_from_pas  # noqa: E402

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


def channel_of(video_id):
    """영상의 채널 ID (받지 않고 정보만 읽는다)"""
    out = subprocess.run([sys.executable, '-m', 'yt_dlp', '--skip-download', '--no-warnings', '--print', 'channel_id',
                          f'https://www.youtube.com/watch?v={video_id}'], capture_output=True, text=True, timeout=120)
    if out.returncode != 0: raise WorkerStop('yt-dlp 채널 확인 실패')
    return out.stdout.strip()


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


def known_sides():
    """좌/우타 DB(로컬 전용 data/sides_db.json)를 읽기만 한다. 미검증 결과로 DB를 고치지 않는다"""
    db = m.load_db(os.path.join(ROOT, 'data', 'sides_db.json'))
    return m.db_sides(db, m.switch_hitters(db))


def analyze_video(video_id, rec):
    """영상 하나를 받아 분석한다. 신호는 out_<id>/signals.json에 캐시한다"""
    out = os.path.join(ROOT, f'out_{video_id}'); os.makedirs(out, exist_ok=True)
    ana, _ = m.download(f'https://www.youtube.com/watch?v={video_id}', out, need_src=False)
    cache = os.path.join(out, 'signals.json')
    if os.path.exists(cache): sig = json.load(open(cache))
    else:
        sig = m.analyze(ana); json.dump(sig, open(cache, 'w'))
    hl, best = run_alignment(sig['rows'], rec, known_sides())
    if best is None: raise WorkerStop('우리 팀 타석을 찾지 못함')
    res, cost, tr = best
    return dict(res=res, cost=cost, freezes=hl['freezes'], team_row=tr)


def analyze_task(task, analyze_video=analyze_video, channel_of=channel_of):
    rec = record_from_task(task)
    videos = [v['youtube_video_id'] for v in task['videos'] if v['channel'] == 'association']
    if not videos: raise NoAssociationVideo()
    best = None
    for vid in videos:
        if channel_of(vid) != ASSOCIATION_CHANNEL_ID: raise ChannelNotAllowed(vid)
        r = analyze_video(vid, rec)
        print(f'[작업] {vid} 비용/타석 {r["cost"] / max(len(rec), 1):.2f}', flush=True)
        if best is None or r['cost'] < best[1]['cost']: best = (vid, r)
    vid, r = best
    return report_from_pas(task['job_id'], vid, rec, r['res'], r['cost'], r['freezes'], r['team_row'])


def tick(client, analyze=analyze_task):
    """한 번 묻고 처리한다. 돌려주는 값: idle · report:<상태> · rejected · fail · skip:<종류>"""
    task = client.claim(youtube_ready=False)['task']
    if task is None: return 'idle'
    if task['kind'] != 'analyze': return f"skip:{task['kind']}"
    job = task['job_id']
    try:
        report = analyze(task)
    except WorkerStop as e:
        client.fail(job, 'analyze', e.code); return 'fail'
    except ValueError:
        client.fail(job, 'analyze', 'record_mismatch'); return 'fail'
    except Exception as e:  # 예외 메시지에는 경로가 들어갈 수 있어 종류만 보낸다
        client.fail(job, 'analyze', type(e).__name__); return 'fail'
    try:
        return f"report:{client.report(report)['status']}"
    except RejectedError as e:
        print(f'[작업] 서버 검사에 걸림: {e.reasons}', flush=True); return 'rejected'


MAX_TASKS_PER_RUN = 20


def run_all(client, analyze=analyze_task, max_tasks=MAX_TASKS_PER_RUN):
    """단발 실행: 작업이 없을 때(idle)까지 차례로 처리하고 결과 목록을 돌려준다.
    analyze 말고 다른 작업(C2 전)이 오면 같은 작업을 계속 받지 않게 멈춘다"""
    results = []
    while len(results) < max_tasks:
        r = tick(client, analyze)
        if r == 'idle': break
        results.append(r)
        if r.startswith('skip:'): break
    return results
