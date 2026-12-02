"""상태 창·진행 상태 단위 테스트 — 창을 띄우지 않고 화면 줄만 확인한다.

cd tests && python test_status.py
"""
import datetime as dt, os, sys, tempfile, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src'))
sys.path.insert(0, os.path.join(ROOT, 'tools'))

import progress  # noqa: E402
import status_window as sw  # noqa: E402
import worker_pipeline as wp  # noqa: E402
from test_worker import TASK  # noqa: E402

NOW = dt.datetime(2026, 12, 2, 6, 0, tzinfo=dt.timezone.utc)   # KST 15:00


def games(*rows):
    return {f'g{i}': dict(date=f'2026-0{i + 2}-01', squad='A', opponent=f'팀{i}', **r) for i, r in enumerate(rows)}


class Estimate(unittest.TestCase):
    def test_remaining_uses_planned_or_average(self):
        g = games({'job_status': 'queued'}, {'job_status': 'uploading', 'planned': 30, 'uploaded': 10},
                  {'job_status': 'done', 'planned': 20, 'uploaded': 20}, {'job_status': 'failed'})
        self.assertEqual(progress.remaining_clips(g), 28 + 20)

    def test_eta_counts_todays_room_then_90_a_day(self):
        g = {f'g{i}': {'job_status': 'queued'} for i in range(18)}        # 504개 추정
        self.assertEqual(progress.eta(g, 19, NOW), dt.date(2026, 12, 7))  # 오늘 71 + 90×5 = 521 ≥ 504
        self.assertEqual(progress.eta(games({'job_status': 'queued'}), 0, NOW), dt.date(2026, 12, 2))
        self.assertIsNone(progress.eta(games({'job_status': 'done'}), 0, NOW))

    def test_labels(self):
        self.assertEqual(progress.label({'job_status': 'uploading', 'planned': 28, 'uploaded': 9}), '올리는 중 9/28')
        self.assertEqual(progress.label({'job_status': 'review'}), '확인 필요')
        self.assertEqual(progress.label({}), '분석 대기')
        self.assertEqual(progress.describe({'date': '2026-02-21', 'squad': 'B', 'opponent': 'MBC청룡'}), '2/21 B조 vs MBC청룡')


class Writes(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory(); self.path = os.path.join(self.dir.name, 'status.json')
        progress.configure(self.path); progress._listeners.clear()

    def tearDown(self):
        progress.configure(None); progress._listeners.clear(); self.dir.cleanup()

    def test_claim_sets_stage_and_calls_listener(self):
        heard = []
        progress.listen(lambda: heard.append(1))
        progress.claimed(TASK)
        s = progress.load(self.path)
        self.assertEqual((s['stage'], s['detail'], s['current_game']), ('분석 중', '7/4 A조 vs 롯데면세점', 'g1'))
        self.assertEqual(s['games']['g1']['opponent'], '롯데면세점')
        self.assertEqual(heard, [1])

    def test_tick_records_report_status_and_planned(self):
        class Site:
            def claim(self, youtube_ready): return {'task': TASK}
            def report(self, body): return {'status': 'review'}
        rep = {'op': 'report', 'clips': [{'start_s': 1.0}, {'start_s': None}, {'start_s': 5.0}]}
        self.assertEqual(wp.tick(Site(), analyze=lambda t: rep), 'report:review')
        g = progress.load(self.path)['games']['g1']
        self.assertEqual((g['job_status'], g['planned'], g['uploaded']), ('review', 2, 0))

    def test_finish_records_why_it_stopped(self):
        progress.update(pid=1, current_game='g1', resume_at=5, stop_note='uploadLimitExceeded')
        progress.finish('limit', 'uploadLimitExceeded')
        s = progress.load(self.path)
        self.assertEqual((s['stage'], s['stop']), ('끝', {'code': 'limit', 'detail': 'uploadLimitExceeded'}))
        self.assertTrue(s['finished_at'])
        self.assertNotIn('current_game', s); self.assertNotIn('resume_at', s)
        progress.finish('done')
        self.assertEqual(progress.load(self.path)['stop'], {'code': 'done'})

    def test_upload_limit_notes_youtube_reason(self):
        from test_resilience import HttpErr
        class YT:
            def upload(self, task): raise HttpErr(400, 'uploadLimitExceeded')
        task = dict(TASK, kind='upload')
        self.assertEqual(wp._youtube_task(YT(), task, check=lambda: True, sleep=lambda s: None), 'stop:limit')
        self.assertEqual(progress.load(self.path)['stop_note'], 'uploadLimitExceeded')

    def test_noop_without_configure(self):
        progress.configure(None)
        progress.update(stage='x'); progress.game('g', job_status='done'); progress.bump('uploads_today')
        self.assertFalse(os.path.exists(self.path))


class WorkerEnds(unittest.TestCase):
    """작업기가 어떻게 끝나든 상태 파일에 까닭을 남긴다(사이트·유튜브 없이, 확인 모드)"""

    def setUp(self):
        import warnings, worker as w
        warnings.simplefilter('ignore', ResourceWarning)   # 한 프로세스에서 main을 여러 번 불러 생기는 경고
        self.w, self.dir = w, tempfile.TemporaryDirectory()
        env = os.path.join(self.dir.name, '.env')
        with open(env, 'w') as f: f.write('CLIP_WORKER_URL=http://127.0.0.1:9/x\nCLIP_WORKER_TOKEN=t\n')
        os.chmod(env, 0o600)
        self.argv = ['worker.py', '--watch', '--env', env]

    def tearDown(self):
        progress.configure(None); progress._listeners.clear(); self.dir.cleanup()

    def run_main(self, hello=None, battery_low=False, online=True, on_start=None):
        from unittest import mock
        import gc
        w = self.w
        class Client:
            def __init__(self, *a):
                if on_start: on_start(progress.load())     # 시작 직후의 상태
            def hello(self, *a, **k):
                if isinstance(hello, BaseException): raise hello
                return {'uploads_today': 0, 'daily_upload_limit': 90}
        with mock.patch.object(w, 'ROOT', self.dir.name), mock.patch.object(sys, 'argv', self.argv), \
             mock.patch.object(w.watch, 'battery_low', lambda: battery_low), mock.patch.object(w.rz, 'online', lambda: online), \
             mock.patch.object(w.watch, 'keep_awake', lambda: None), mock.patch.object(w, 'notify', lambda *a: None), \
             mock.patch.object(w, 'WorkerClient', Client), mock.patch.object(w, 'youtube_runner', lambda *a: None), \
             mock.patch('builtins.print', lambda *a, **k: None):
            try: w.main()
            except (SystemExit, KeyError): pass
        # 끝난 실행이 쥐고 있던 잠금 파일을 놓는다(실제로는 실행마다 프로세스가 다르다). 던진 예외가 그 실행의 프레임을 붙잡고 있다
        if isinstance(hello, BaseException): hello.__traceback__ = None
        gc.collect()
        return progress.load(os.path.join(self.dir.name, 'state', 'status.json'))

    def test_skips_leave_a_reason(self):
        s = self.run_main(battery_low=True)
        self.assertEqual(s['stop'], {'code': 'battery'}); self.assertTrue(s['finished_at']); self.assertTrue(s['next_check'])
        self.assertEqual(self.run_main(online=False)['stop'], {'code': 'offline'})

    def test_errors_leave_a_reason(self):
        from clip_worker_client import AuthError, WorkerError
        self.assertEqual(self.run_main(hello=AuthError('x'))['stop'], {'code': 'auth'})
        self.assertEqual(self.run_main(hello=WorkerError('x'))['stop'], {'code': 'site'})
        self.assertEqual(self.run_main(hello=KeyError('x'))['stop'], {'code': 'error', 'detail': 'KeyError'})

    def test_new_run_clears_old_reason(self):
        self.run_main(battery_low=True)
        seen = {}
        self.run_main(hello=KeyError('x'), on_start=seen.update)
        self.assertNotIn('stop', seen); self.assertNotIn('finished_at', seen)
        self.assertEqual(seen['stage'], '시작')


class Stops(unittest.TestCase):
    def test_first_stop_wins(self):
        f = progress.stop_from_results
        self.assertEqual(f(['upload:28/28', 'stop:limit', 'sync:gone 0, rename 0'], note='uploadLimitExceeded'),
                         {'code': 'limit', 'detail': 'uploadLimitExceeded'})
        self.assertEqual(f(['stop:limit']), {'code': 'limit'})
        for code in ('quota', 'bot', 'download', 'offline', 'lease'):
            self.assertEqual(f(['report:done', f'stop:{code}']), {'code': code})
        self.assertEqual(f(['stop:upload VideoGone']), {'code': 'gone'})
        self.assertEqual(f(['stop:upload HttpError']), {'code': 'error', 'detail': 'HttpError'})
        self.assertEqual(f(['skip:upload']), {'code': 'login'})
        self.assertEqual(f(['skip:mystery']), {'code': 'error', 'detail': 'skip:mystery'})

    def test_no_stop_means_done_or_more(self):
        f = progress.stop_from_results
        self.assertEqual(f([]), {'code': 'done'})
        self.assertEqual(f(['report:done', 'upload:3/3', 'sync:skip']), {'code': 'done'})
        self.assertEqual(f(['report:done'] * 20, full=True), {'code': 'more'})
        self.assertEqual(f(['upload:3/3', 'stop:sync TimeoutError']), {'code': 'sync', 'detail': 'TimeoutError'})
        self.assertEqual(f(['stop:offline', 'stop:sync TimeoutError']), {'code': 'offline'})

    def test_labels(self):
        L = progress.stop_label
        self.assertEqual(L({'code': 'limit', 'detail': 'uploadLimitExceeded'}), '유튜브 채널 업로드 한도')
        self.assertEqual(L({'code': 'limit', 'detail': 'quotaExceeded'}), '유튜브 API 하루 할당량')
        self.assertEqual(L({'code': 'limit'}), '유튜브 하루 한도')
        self.assertEqual(L({'code': 'bot', 'detail': '12-03 21:47까지'}), '유튜브가 요청을 막음 · 12-03 21:47까지')
        self.assertEqual(L({'code': 'error', 'detail': 'KeyError'}), '오류 · KeyError')
        self.assertEqual(L({'code': 'done'}), '남은 작업 없음')
        self.assertEqual(L({'code': '처음 보는 값'}), '처음 보는 값')
        self.assertIsNone(L(None))

    def test_only_problems_need_a_look(self):
        look = progress.needs_look
        for code in ('done', 'more', 'limit', 'quota', 'bot', 'offline', 'lease', 'battery', 'interrupted'):
            self.assertFalse(look({'code': code}), code)
        for code in ('download', 'login', 'gone', 'auth', 'site', 'sync', 'error', '처음 보는 값'):
            self.assertTrue(look({'code': code}), code)
        self.assertFalse(look(None))


class Screen(unittest.TestCase):
    def test_limit_stop_rests_with_reason(self):
        last = dt.datetime(2026, 12, 2, 21, 47).timestamp()
        s = {'pid': 999999, 'finished_at': last, 'next_check': NOW.timestamp() + 3600, 'games': {},
             'stop': {'code': 'limit', 'detail': 'uploadLimitExceeded'}}
        got = sw.lines(s, NOW, scheduled=True)
        self.assertEqual([k for k, _ in got], ['지금', '이유', '다음'])
        self.assertEqual(dict(got)['지금'], '쉬는 중 · 21:47부터')
        self.assertEqual(dict(got)['이유'], '유튜브 채널 업로드 한도')
        self.assertEqual(sw.tone(s, NOW, scheduled=True), 'rest')

    def test_problem_stop_is_red(self):
        last = dt.datetime(2026, 12, 2, 21, 47).timestamp()
        s = {'pid': 999999, 'finished_at': last, 'next_check': NOW.timestamp() + 3600, 'stop': {'code': 'auth'}}
        got = dict(sw.lines(s, NOW, scheduled=True))
        self.assertEqual((got['지금'], got['이유']), ('멈춤 · 21:47부터', '토큰이나 버전이 안 맞음'))
        self.assertEqual(sw.tone(s, NOW, scheduled=True), 'stop')

    def test_died_without_finishing(self):
        seen = dt.datetime(2026, 12, 2, 20, 30).timestamp()
        s = {'pid': 999999, 'started_at': seen - 600, 'updated_at': seen, 'stage': '분석 중', 'detail': '2/21 B조 vs MBC청룡'}
        got = dict(sw.lines(s, NOW))
        self.assertEqual(got['지금'], '멈춤 · 20:30부터 기록 없음')
        self.assertEqual(got['이유'], '끝맺지 못함 · 분석 중이었어요')
        self.assertEqual(sw.tone(s, NOW), 'stop')

    def test_schedule_off_and_missed_check(self):
        last = dt.datetime(2026, 12, 2, 21, 47).timestamp()
        s = {'pid': 999999, 'finished_at': last, 'next_check': NOW.timestamp() + 3600, 'stop': {'code': 'done'}}
        off = dict(sw.lines(s, NOW, scheduled=False))
        self.assertEqual((off['지금'], off['다음']), ('멈춤 · 21:47부터', '예약 꺼짐'))   # 점이 빨가면 글자도 멈춤
        self.assertEqual(sw.tone(s, NOW, scheduled=False), 'stop')
        self.assertEqual(sw.tone(s, NOW, scheduled=None), 'rest')     # 아직 모르면 빨갛게 하지 않는다
        missed = dict(s, next_check=NOW.timestamp() - 3600)
        got = dict(sw.lines(missed, NOW, scheduled=True))
        self.assertEqual((got['지금'], got['다음']), ('멈춤 · 21:47부터', f"{sw.hm(missed['next_check'])} 확인을 놓침"))
        self.assertEqual(sw.tone(missed, NOW, scheduled=True), 'stop')
        late = dict(s, next_check=NOW.timestamp() - 120)                # 몇 분 늦는 건 놓친 게 아니다
        self.assertEqual(sw.tone(late, NOW, scheduled=True), 'rest')

    def test_never_ran(self):
        self.assertEqual(sw.lines({}, NOW), [('지금', '쉬는 중')])
        self.assertEqual(sw.tone({}, NOW), 'rest')

    def test_running_lines(self):
        s = {'pid': os.getpid(), 'stage': '분석 중', 'detail': '2/21 B조 vs MBC청룡', 'uploads_today': 19, 'daily_limit': 90,
             'games': {f'g{i}': {'job_status': 'queued'} for i in range(18)}}
        got = dict(sw.lines(s, NOW))
        self.assertEqual(got['지금'], '분석 중 · 2/21 B조 vs MBC청룡')
        self.assertEqual(got['오늘'], '올린 클립 19/90')
        self.assertEqual(got['전체'], '경기 0/18 끝 · 클립 약 504개 남음 · 12/7쯤 끝나요')
        self.assertNotIn('다음', got); self.assertNotIn('이유', got)
        self.assertEqual(sw.tone(s, NOW), 'run')

    def test_resting_shows_minutes(self):
        s = {'pid': os.getpid(), 'stage': '쉬는 중', 'resume_at': NOW.timestamp() + 150}
        self.assertEqual(dict(sw.lines(s, NOW))['지금'], '쉬는 중 · 2분 뒤 이어서')

    def test_idle_shows_next_check(self):
        last = dt.datetime(2026, 12, 2, 15, 30).timestamp()
        s = {'pid': 999999, 'finished_at': last, 'next_check': last + 6 * 3600, 'games': {}}
        got = dict(sw.lines(s, NOW))
        self.assertEqual(got['지금'], '쉬는 중 · 15:30부터')
        self.assertEqual(got['다음'], '21:30 확인')
        self.assertNotIn('이유', got)
        self.assertEqual(sw.tone(s, NOW), 'rest')

    def test_game_rows_sorted_with_current(self):
        s = {'current_game': 'b', 'games': {'a': {'date': '2026-03-07', 'squad': 'A', 'opponent': '노에라', 'job_status': 'done'},
                                            'b': {'date': '2026-02-21', 'squad': 'B', 'opponent': 'MBC청룡', 'job_status': 'analyzing'}}}
        self.assertEqual(sw.game_rows(s), [('2/21 B조 vs MBC청룡', '분석 중', True), ('3/7 A조 vs 노에라', '끝', False)])


if __name__ == '__main__':
    unittest.main(verbosity=1)
