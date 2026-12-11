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
BEFORE_RESET = dt.datetime(2026, 12, 4, 7, 59, tzinfo=dt.timezone.utc)   # KST 16:59 = 태평양 12/3 23:59
AFTER_RESET = dt.datetime(2026, 12, 4, 8, 3, tzinfo=dt.timezone.utc)     # KST 17:03 = 태평양 12/4 00:03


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
            def claim(self, youtube_ready, analyze=True): return {'task': TASK}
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

    def test_step_records_progress_and_clears(self):
        progress.step('타자 찾는 중', 0.4267)
        self.assertEqual(progress.load(self.path)['step'], {'label': '타자 찾는 중', 'frac': 0.43})
        progress.step('영상 받는 중', folder='out_abc')
        self.assertEqual(progress.load(self.path)['step'], {'label': '영상 받는 중', 'folder': 'out_abc'})
        progress.step(None)
        self.assertNotIn('step', progress.load(self.path))

    def test_step_writes_only_when_percent_changes(self):
        progress.step('타자 찾는 중', 0.101)
        at = progress.load(self.path)['updated_at']
        progress.step('타자 찾는 중', 0.104)           # 같은 10% → 파일을 다시 쓰지 않는다
        self.assertEqual(progress.load(self.path)['updated_at'], at)
        progress.step('타자 찾는 중', 0.11)
        self.assertEqual(progress.load(self.path)['step']['frac'], 0.11)

    def test_claim_and_finish_clear_step(self):
        progress.step('타자 찾는 중', 0.9)
        progress.claimed(TASK)
        self.assertNotIn('step', progress.load(self.path))
        progress.step('타자 찾는 중', 0.9)
        progress.finish('done')
        self.assertNotIn('step', progress.load(self.path))

    def test_tick_clears_step_after_analysis(self):
        class Site:
            def claim(self, youtube_ready, analyze=True): return {'task': TASK}
            def report(self, body): return {'status': 'uploading'}
            def fail(self, *a): pass
        def analyze(task):
            progress.step('타자 찾는 중', 0.5); return {'op': 'report', 'clips': []}
        wp.tick(Site(), analyze=analyze)
        self.assertNotIn('step', progress.load(self.path))
        def broken(task):
            progress.step('타자 찾는 중', 0.5); raise KeyError('x')
        self.assertEqual(wp.tick(Site(), analyze=broken), 'fail')
        self.assertNotIn('step', progress.load(self.path))

    def test_download_marks_receiving_folder(self):
        import metros_clipper as m
        from unittest import mock
        seen = []
        def fake_download(url, out, need_src=True, need_ana=True):
            seen.append(progress.load(self.path).get('step')); return os.path.join(out, 'a.mp4'), os.path.join(out, 's.mp4')
        item = {'source_video_id': 'VidNew00001', 'source_channel': 'association', 'pa_no': 1, 'start_s': 1, 'end_s': 9}
        with mock.patch.object(wp, 'ROOT', self.dir.name), mock.patch.object(m, 'download', fake_download), \
             mock.patch.object(wp.subprocess, 'run', lambda *a, **k: None):
            wp.cut_clip({'job_id': 'job12345'}, item, channel_of=lambda v: wp.ASSOCIATION_CHANNEL_ID)
            self.assertEqual(seen, [{'label': '영상 받는 중', 'folder': 'out_VidNew00001'}])
            self.assertNotIn('step', progress.load(self.path))       # 받고 나면 올린 클립 수로 돌아간다
            open(os.path.join(self.dir.name, 'out_VidNew00001', 'source_720p.mp4'), 'w').close()
            wp.cut_clip({'job_id': 'job12345'}, item, channel_of=lambda v: wp.ASSOCIATION_CHANNEL_ID)
            self.assertEqual(len(seen), 1)                            # 이미 받은 원본이면 받지도, 받는 중으로 바꾸지도 않는다
            self.assertNotIn('step', progress.load(self.path))

    def test_block_notes_which_request(self):
        import resilience as rz
        from test_resilience import HttpErr
        from unittest import mock
        class Site:
            def claim(self, youtube_ready, analyze=True): return {'task': TASK}
        def blocked(task): raise rz.BotBlocked('영상 받기')
        with mock.patch('builtins.print', lambda *a, **k: None):
            self.assertEqual(wp.tick(Site(), analyze=blocked), 'stop:bot')
            self.assertEqual(progress.load(self.path)['stop_note'], '영상 받기')
            class YT:
                def upload(self, task): raise HttpErr(429, '')
            self.assertEqual(wp._youtube_task(YT(), dict(TASK, kind='upload'), check=lambda: True, sleep=lambda s: None), 'stop:bot')
            self.assertEqual(progress.load(self.path)['stop_note'], '유튜브 API 429')

    def test_noop_without_configure(self):
        progress.configure(None)
        progress.update(stage='x'); progress.game('g', job_status='done'); progress.count_upload()
        self.assertFalse(os.path.exists(self.path))

    def test_upload_count_restarts_on_a_new_quota_day(self):
        """한 실행이 한국 17시(태평양 자정)를 넘겨 이어서 올리면 91/90이 아니라 1/90부터 센다(12/4)"""
        progress.set_uploads(89, 90, now=BEFORE_RESET)
        self.assertEqual(progress.load(self.path)['uploads_day'], '2026-12-03')
        progress.count_upload(now=BEFORE_RESET)
        self.assertEqual(progress.load(self.path)['uploads_today'], 90)
        progress.count_upload(now=AFTER_RESET)
        s = progress.load(self.path)
        self.assertEqual((s['uploads_today'], s['uploads_day'], s['daily_limit']), (1, '2026-12-04', 90))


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

    def run_main(self, hello=None, battery_low=False, online=True, on_start=None, run_all=None, cuts=0, runner_cuts=0, argv=None,
                 lid_closed=False, runner=None, on_battery=False, fill_marks=None):
        """cuts·runner_cuts: 사이트 인사·유튜브 로그인 확인이 처음 몇 번 끊기는지. online은 값 하나나 차례로 돌려줄 목록"""
        from unittest import mock
        from clip_worker_client import ServerError
        import gc
        w = self.w
        seen = self.seen = {'hello': 0, 'runner': 0, 'naps': [], 'printed': []}
        answers = list(online) if isinstance(online, list) else None
        class TransportError(Exception): pass      # google.auth의 연결 오류와 같은 이름
        class Client:
            def __init__(self, *a):
                if on_start: on_start(progress.load())     # 시작 직후의 상태
            def hello(self, *a, **k):
                seen['hello'] += 1
                if seen['hello'] <= cuts: raise ServerError('clip-worker hello 연결 실패: RemoteDisconnected')
                if isinstance(hello, BaseException): raise hello
                return {'uploads_today': 0, 'daily_upload_limit': 90}
            def pending(self, since): return {'games': []}
            def games(self, date): return {'games': []}                 # 상태 창 경기 목록 맞추기(바뀐 것 없음)
        def fake_runner(*a):
            seen['runner'] += 1
            if seen['runner'] <= runner_cuts: raise TransportError('cut')
            return runner
        def is_online(): return (answers.pop(0) if len(answers) > 1 else answers[0]) if answers else online
        with mock.patch.object(w, 'ROOT', self.dir.name), mock.patch.object(sys, 'argv', argv or self.argv), \
             mock.patch.object(w.watch, 'battery_low', lambda: battery_low), mock.patch.object(w.rz, 'online', is_online), \
             mock.patch.object(w.watch, 'lid_closed', lambda: lid_closed, create=True), \
             mock.patch.object(w.watch, 'wake_note', lambda: '덮개 No · CPU Graphics', create=True), \
             mock.patch.object(w.watch, 'on_battery', lambda: on_battery, create=True), \
             mock.patch.object(w, 'nap', seen['naps'].append, create=True), \
             mock.patch.object(w.watch, 'keep_awake', lambda: None), mock.patch.object(w, 'notify', lambda *a: None), \
             mock.patch.object(w, 'WorkerClient', Client), mock.patch.object(w, 'youtube_runner', fake_runner), \
             mock.patch.object(w.wp, 'run_all', run_all or (lambda *a, **k: [])), mock.patch.object(w.wp, 'sweep_media', lambda: 0), \
             mock.patch.object(w.wp, 'fill_marks', fill_marks or (lambda *a, **k: [])), \
             mock.patch('builtins.print', lambda *a, **k: seen['printed'].append(' '.join(map(str, a)))):
            try: w.main()
            except (SystemExit, KeyError): pass
        # 끝난 실행이 쥐고 있던 잠금 파일을 놓는다(실제로는 실행마다 프로세스가 다르다). 던진 예외가 그 실행의 프레임을 붙잡고 있다
        if isinstance(hello, BaseException): hello.__traceback__ = None
        gc.collect()
        return progress.load(os.path.join(self.dir.name, 'state', 'status.json'))

    def test_hello_records_the_quota_day_of_the_count(self):
        s = self.run_main()
        self.assertEqual((s['uploads_today'], s['daily_limit'], s['uploads_day']), (0, 90, progress.quota_day()))

    def test_skips_leave_a_reason(self):
        s = self.run_main(battery_low=True)
        self.assertEqual(s['stop'], {'code': 'battery'}); self.assertTrue(s['finished_at'])
        self.assertEqual(s['next_check'], self.w.watch.next_check(s['started_at']))   # 정해진 시각(잠들어도 밀리지 않는다)
        self.assertEqual(self.run_main(online=False)['stop'], {'code': 'offline'})

    def test_watch_analyzes_only_on_power(self):
        """확인 모드는 배터리면 분석을 받지 않는다(사이트 ADR-0061). 손으로 돌릴 때는 전원과 상관없이 받는다"""
        seen = []
        def run_all(*a, **k): seen.append(self.w.wp.can_analyze()); return []
        self.run_main(on_battery=True, run_all=run_all)
        self.run_main(on_battery=False, run_all=run_all)
        self.run_main(on_battery=True, run_all=run_all, argv=[x for x in self.argv if x != '--watch'])
        self.assertEqual(seen, [False, True, True])

    def test_fills_marks_only_after_a_clean_run_on_power(self):
        """이미 올린 경기 채우기는 분석과 같은 조건에서만: 앞 작업이 멈추지 않았고 전원이 연결됐을 때"""
        calls = []
        def fill(*a, **k): calls.append(k.get('pause') is not None); return ['marks:ok']
        s = self.run_main(run_all=lambda *a, **k: ['report:uploading'], fill_marks=fill)
        self.assertEqual(calls, [True])                                    # 영상 받기 간격으로 쉰다
        self.assertEqual(s['stop'], {'code': 'done'})                      # marks:* 결과는 끝난 까닭을 바꾸지 않는다
        self.run_main(run_all=lambda *a, **k: ['skip:upload'], fill_marks=fill)
        self.run_main(on_battery=True, fill_marks=fill)
        self.run_main(run_all=lambda *a, **k: ['report:uploading', 'stop:bot'], fill_marks=fill)   # 마지막: 24시간 쉬기가 남는다
        self.assertEqual(calls, [True])

    def test_no_fill_marks_while_own_work_is_left(self):
        """한 번에 처리하는 작업 수를 채웠으면(우리 클립 작업이 남음) 채우지 않는다. 손으로 돌릴 때(--game 포함)도 채우지 않는다"""
        calls = []
        def fill(*a, **k): calls.append(1); return []
        full = ['report:uploading'] * self.w.wp.MAX_TASKS_PER_RUN
        self.assertEqual(self.run_main(run_all=lambda *a, **k: list(full), fill_marks=fill)['stop'], {'code': 'more'})
        self.run_main(run_all=lambda *a, **k: ['report:uploading'], fill_marks=fill, argv=[x for x in self.argv if x != '--watch'])
        self.assertEqual(calls, [])

    def test_fill_marks_error_does_not_end_the_run(self):
        """채우기에서 예상 못 한 오류가 나도 재생목록 맞추기·알림·정리는 그대로 한다"""
        synced = []
        class Runner:
            def settle_all(self): pass
            def sync(self, force=False): synced.append(force); return 'sync:ok'
        def boom(*a, **k): raise KeyError('x')
        s = self.run_main(run_all=lambda *a, **k: ['upload:3/3'], runner=Runner(), fill_marks=boom)
        self.assertEqual(synced, [True])
        self.assertEqual(s['stop'], {'code': 'done'})
        self.assertIn('[작업] 북마크 채우기 건너뜀: KeyError', self.seen['printed'])

    def test_lid_closing_in_fill_marks_ends_the_run(self):
        def lid(*a, **k): raise self.w.rz.LidClosed()
        self.assertEqual(self.run_main(fill_marks=lid)['stop'], {'code': 'lid'})

    def test_marks_bot_block_rests_like_analysis(self):
        def blocked(*a, **k):
            progress.update(stop_note='영상 받기'); return ['stop:bot']
        s = self.run_main(fill_marks=blocked)
        self.assertEqual(s['stop']['code'], 'bot')
        self.assertTrue(os.path.exists(os.path.join(self.dir.name, 'state', 'cooldown.json')))

    def test_summary_ignores_marks_results(self):
        self.assertIsNone(self.w.watch_summary(['marks:ok', 'marks:none', 'marks:rejected']))
        self.assertEqual(self.w.watch_summary(['upload:3/3', 'marks:ok']), '클립을 올렸어요 3/3')

    def test_waiting_for_power_leaves_a_reason(self):
        def run_all(*a, **k):
            progress.game('g1', date='2026-08-29', squad='B', opponent='x', job_status='queued'); return []
        self.assertEqual(self.run_main(on_battery=True, run_all=run_all)['stop'], {'code': 'power'})
        self.assertEqual(self.run_main(on_battery=False, run_all=run_all)['stop'], {'code': 'done'})

    def test_closed_lid_skips_the_check(self):
        """덮개가 닫힌 맥은 예약 시각에 잠깐만 깨어난다. 그때 뜬 작업기는 사이트에도 유튜브에도 묻지 않고 끝난다"""
        s = self.run_main(lid_closed=True)
        self.assertEqual(s['stop'], {'code': 'lid'}); self.assertTrue(s['finished_at'])
        self.assertEqual((self.seen['hello'], self.seen['runner']), (0, 0))

    def test_watch_logs_the_wake_state(self):
        """덮개 검사를 지나간 실행도 그때 읽은 값을 로그에 남긴다(다음에 같은 일이 생기면 원인을 보려고)"""
        self.run_main()
        self.assertIn('[작업기] 맥 상태: 덮개 No · CPU Graphics', self.seen['printed'])

    def test_lid_closing_at_the_start_ends_the_run(self):
        from unittest import mock
        with mock.patch.object(self.w.rz, 'lid_closed', lambda: True, create=True):
            s = self.run_main(cuts=1)                                      # 인사 도중 덮개가 닫혀 끊겼다
        self.assertEqual(s['stop'], {'code': 'lid'})
        self.assertEqual((self.seen['hello'], self.seen['naps']), (1, []))

    def test_lid_closing_mid_run_skips_the_playlist_sync(self):
        class Runner:
            def settle_all(self): pass
            def sync(runner, force=False): self.fail('덮개가 닫힌 뒤에는 유튜브에 묻지 않는다')
        s = self.run_main(run_all=lambda *a, **k: ['upload:5/38', 'stop:lid'], runner=Runner())
        self.assertEqual(s['stop'], {'code': 'lid'})

    def test_start_survives_a_cut_connection(self):
        """맥이 막 깨어났을 때는 인사 도중 연결이 끊기기도 한다(12/3 18:09 · 12/4 0:14).
        덮개가 열려 있으면 그 확인을 버리지 않고 연결을 기다렸다 다시 인사한다"""
        s = self.run_main(cuts=2)
        self.assertEqual(s['stop']['code'], 'done')
        self.assertEqual(self.seen['hello'], 3)
        self.assertEqual(len(self.seen['naps']), 2)                        # 끊길 때마다 잠깐 쉬고 다시
        self.assertEqual(self.run_main(runner_cuts=1)['stop']['code'], 'done')   # 유튜브 로그인 확인이 끊겨도 같다
        self.assertEqual(self.seen['runner'], 2)

    def test_start_waits_for_the_connection(self):
        s = self.run_main(online=[False, False, True])                     # 깨어난 직후 아직 인터넷이 안 붙음
        self.assertEqual(s['stop']['code'], 'done')
        self.assertEqual(len(self.seen['naps']), 2)

    def test_start_gives_up_as_offline_when_it_keeps_cutting(self):
        s = self.run_main(cuts=999)
        self.assertEqual(s['stop'], {'code': 'offline'})                   # 사이트 오류(빨강)가 아니라 끊김(회색)
        self.assertEqual(self.seen['hello'], self.w.START_RETRIES)

    def test_manual_run_fails_at_once(self):
        argv = [a for a in self.argv if a != '--watch']                    # 손으로 돌릴 때는 기다리지 않고 바로 알린다
        self.assertEqual(self.run_main(cuts=1, argv=argv)['stop'], {'code': 'site'})
        self.assertEqual(self.seen['hello'], 1)

    def test_errors_leave_a_reason(self):
        from clip_worker_client import AuthError, WorkerError
        self.assertEqual(self.run_main(hello=AuthError('x'))['stop'], {'code': 'auth'})
        self.assertEqual(self.run_main(hello=WorkerError('x'))['stop'], {'code': 'site'})
        self.assertEqual(self.run_main(hello=KeyError('x'))['stop'], {'code': 'error', 'detail': 'KeyError'})

    def test_bot_block_keeps_what_and_until(self):
        import json
        def blocked(*a, **k):
            progress.update(stop_note='영상 정보 읽기'); return ['stop:bot']
        s = self.run_main(run_all=blocked)
        cool = json.load(open(os.path.join(self.dir.name, 'state', 'cooldown.json'), encoding='utf-8'))
        until = dt.datetime.fromisoformat(cool['until']).astimezone().strftime('%m-%d %H:%M')
        self.assertEqual(cool['what'], '영상 정보 읽기')
        self.assertEqual(s['stop'], {'code': 'bot', 'detail': f'영상 정보 읽기 · {until}까지'})
        again = self.run_main(run_all=lambda *a, **k: self.fail('쉬는 동안은 작업을 받지 않는다'))
        self.assertEqual(again['stop'], s['stop'])                  # 다음 확인 때도 같은 이유와 시각

    def test_channel_limit_rests_until_a_slot_opens(self):
        """채널 업로드 한도(24시간에 100개쯤, 12/4 17:32)에 닿으면 가장 오래된 업로드가 24시간을 넘길 때까지 쉰다.
        쉬는 동안에는 확인 때마다 거절당할 요청을 보내지 않는다"""
        import json, time
        state = os.path.join(self.dir.name, 'state')
        first = time.time() - 6 * 3600
        def refused(*a, **k):
            with open(os.path.join(state, 'requests.jsonl'), 'a', encoding='utf-8') as f:
                f.write(json.dumps({'t': first, 'kind': 'api', 'what': 'videos.insert', 'ok': True}) + '\n')
            progress.update(stop_note='uploadLimitExceeded'); return ['upload:11/28', 'stop:limit']
        s = self.run_main(run_all=refused)
        rest = json.load(open(os.path.join(state, 'upload_rest.json'), encoding='utf-8'))
        opens = dt.datetime.fromisoformat(rest['until'])
        self.assertAlmostEqual(opens.timestamp(), first + 24 * 3600, delta=1)
        until = opens.astimezone().strftime('%m-%d %H:%M')
        self.assertEqual(s['stop'], {'code': 'limit', 'detail': 'uploadLimitExceeded', 'until': until})
        self.assertEqual(dict(sw.lines(s, NOW))['이유'], f'유튜브 채널 업로드 한도 · {until}까지')
        again = self.run_main(run_all=lambda *a, **k: self.fail('쉬는 동안은 작업을 받지 않는다'))
        self.assertEqual(again['stop'], s['stop'])                  # 다음 확인 때도 같은 이유와 시각

    def test_api_quota_limit_does_not_start_the_channel_rest(self):
        def out(*a, **k):
            progress.update(stop_note='quotaExceeded'); return ['stop:limit']
        s = self.run_main(run_all=out)
        self.assertEqual(s['stop'], {'code': 'limit', 'detail': 'quotaExceeded'})   # 태평양 자정에 풀린다. 다음 확인 때 잇는다
        self.assertFalse(os.path.exists(os.path.join(self.dir.name, 'state', 'upload_rest.json')))

    def test_new_run_clears_old_reason(self):
        self.run_main(battery_low=True)
        seen = {}
        self.run_main(hello=KeyError('x'), on_start=seen.update)
        self.assertNotIn('stop', seen); self.assertNotIn('finished_at', seen)
        self.assertEqual(seen['stage'], '시작')


class Schedule(unittest.TestCase):
    """확인 시각은 맥 현지 시각 0·6·12·18시. 깨어 있던 시간을 세는 간격이 아니라 시각이라 잠들어도 밀리지 않는다"""

    def at(self, *a): return dt.datetime(*a).timestamp()

    def test_next_check_is_the_next_fixed_hour(self):
        import watch
        self.assertEqual(watch.WATCH_HOURS, (0, 6, 12, 18))
        self.assertEqual(watch.next_check(self.at(2026, 12, 3, 4, 22)), self.at(2026, 12, 3, 6, 0))
        self.assertEqual(watch.next_check(self.at(2026, 12, 3, 6, 0)), self.at(2026, 12, 3, 12, 0))    # 정각에 돌면 다음 칸
        self.assertEqual(watch.next_check(self.at(2026, 12, 3, 17, 59, 59)), self.at(2026, 12, 3, 18, 0))
        self.assertEqual(watch.next_check(self.at(2026, 12, 31, 23, 30)), self.at(2027, 1, 1, 0, 0))

    def test_install_script_registers_the_same_hours(self):
        import re, watch
        sh = open(os.path.join(ROOT, 'tools', 'watch_install.sh'), encoding='utf-8').read()
        self.assertNotIn('<key>StartInterval</key>', sh)      # 깨어 있는 시간만 세서 잠든 만큼 밀렸다(2026-12-03)
        self.assertIn('<key>StartCalendarInterval</key>', sh)
        slots = re.findall(r'<key>Hour</key><integer>(\d+)</integer><key>Minute</key><integer>(\d+)</integer>', sh)
        self.assertEqual(tuple(int(h) for h, _ in slots), watch.WATCH_HOURS)
        self.assertTrue(all(m == '0' for _, m in slots))


class Analysis(unittest.TestCase):
    """분석 단계가 얼마나 왔는지 알린다(영상 없이: 작은 가짜 영상)"""

    def test_sub_maps_a_step_into_the_whole(self):
        import metros_clipper as m
        got = []
        tick = m.sub_progress(lambda label, frac: got.append((label, round(frac, 3))), '타자 찾는 중', 0.2, 1.0)
        tick(0); tick(0.5); tick(1.7)
        self.assertEqual(got, [('타자 찾는 중', 0.2), ('타자 찾는 중', 0.6), ('타자 찾는 중', 1.0)])
        self.assertIsNone(m.sub_progress(None, 'x', 0, 1))

    def test_frame_loops_report_progress(self):
        import cv2, numpy as np, metros_clipper as m
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'v.mp4')
            w = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*'mp4v'), 10, (160, 90))
            for i in range(60): w.write(np.full((90, 160, 3), i * 4, np.uint8))
            w.release()
            pos = {k: (20, 20) for k in ('top', 'bot', 'B1', 'S1', 'O1')}
            seen = []
            rows = m.extract_scoreboard(path, pos, tick=seen.append)
            self.assertEqual(len(seen), len(rows)); self.assertGreater(len(rows), 5)
            self.assertEqual(seen, sorted(seen)); self.assertEqual(seen[0], 0); self.assertTrue(0.8 < seen[-1] <= 1)
            self.assertEqual(rows, m.extract_scoreboard(path, pos))      # 알림을 붙여도 신호는 그대로


class Stops(unittest.TestCase):
    def test_first_stop_wins(self):
        f = progress.stop_from_results
        self.assertEqual(f(['upload:28/28', 'stop:limit', 'sync:gone 0, rename 0'], note='uploadLimitExceeded'),
                         {'code': 'limit', 'detail': 'uploadLimitExceeded'})
        self.assertEqual(f(['stop:limit']), {'code': 'limit'})
        for code in ('quota', 'bot', 'download', 'offline', 'lease', 'lid', 'site'):
            self.assertEqual(f(['report:done', f'stop:{code}']), {'code': code})
        self.assertEqual(f(['stop:upload VideoGone']), {'code': 'gone'})
        self.assertEqual(f(['stop:upload HttpError']), {'code': 'error', 'detail': 'HttpError'})
        self.assertEqual(f(['skip:upload']), {'code': 'login'})
        self.assertEqual(f(['skip:mystery']), {'code': 'error', 'detail': 'skip:mystery'})

    def test_bot_stop_carries_the_note(self):
        self.assertEqual(progress.stop_from_results(['stop:bot'], note='영상 받기'), {'code': 'bot', 'detail': '영상 받기'})
        self.assertEqual(progress.stop_label({'code': 'bot', 'detail': '영상 받기 · 12-04 11:24까지'}),
                         '유튜브가 요청을 막음 · 영상 받기 · 12-04 11:24까지')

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
        self.assertEqual(L({'code': 'lid'}), '덮개가 닫힘')
        self.assertEqual(L({'code': 'power'}), '전원을 연결하면 분석해요')
        self.assertEqual(L({'code': '처음 보는 값'}), '처음 보는 값')
        self.assertIsNone(L(None))

    def test_only_problems_need_a_look(self):
        look = progress.needs_look
        for code in ('done', 'more', 'limit', 'quota', 'bot', 'offline', 'lease', 'battery', 'lid', 'power', 'interrupted'):
            self.assertFalse(look({'code': code}), code)
        for code in ('download', 'login', 'gone', 'auth', 'site', 'sync', 'error', '처음 보는 값'):
            self.assertTrue(look({'code': code}), code)
        self.assertFalse(look(None))


class Screen(unittest.TestCase):
    def test_limit_stop_rests_with_reason(self):
        last = dt.datetime(2026, 12, 1, 21, 47).timestamp()
        s = {'pid': 999999, 'finished_at': last, 'next_check': NOW.timestamp() + 3600, 'games': {},
             'stop': {'code': 'limit', 'detail': 'uploadLimitExceeded'}}
        got = sw.lines(s, NOW, scheduled=True)
        self.assertEqual([k for k, _ in got], ['지금', '이유', '다음'])
        self.assertEqual(dict(got)['지금'], '쉬는 중 · 21:47부터')
        self.assertEqual(dict(got)['이유'], '유튜브 채널 업로드 한도')
        self.assertEqual(sw.tone(s, NOW, scheduled=True), 'rest')

    def test_problem_stop_is_red(self):
        last = dt.datetime(2026, 12, 1, 21, 47).timestamp()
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
        last = dt.datetime(2026, 12, 1, 21, 47).timestamp()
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

    def test_a_run_that_ends_after_a_check_time_did_not_miss_it(self):
        """10:42에 시작해 17:32에 끝난 실행(12/4): 12:00 확인은 도는 중이라 건너뛴 것이고 다음 확인은 18:00이다"""
        at = lambda h, m: dt.datetime(2026, 12, 4, h, m)
        s = {'pid': 999999, 'started_at': at(10, 42).timestamp(), 'finished_at': at(17, 32).timestamp(),
             'next_check': at(12, 0).timestamp(), 'stop': {'code': 'limit', 'detail': 'uploadLimitExceeded'}}
        got = dict(sw.lines(s, at(17, 33).astimezone(), scheduled=True))
        self.assertEqual((got['지금'], got['다음']), ('쉬는 중 · 17:32부터', '18:00 확인'))
        self.assertEqual(sw.tone(s, at(17, 33).astimezone(), scheduled=True), 'rest')
        late = dict(sw.lines(s, at(18, 20).astimezone(), scheduled=True))      # 18:00 확인이 안 돌았으면 그때 놓친 것
        self.assertEqual((late['지금'], late['다음']), ('멈춤 · 17:32부터', '18:00 확인을 놓침'))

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

    def test_upload_count_resets_at_quota_midnight(self):
        """하루 한도는 태평양 자정(한국 17시)에 초기화된다. 그 뒤에도 90/90으로 남으면 다 찼는데 또 받는 걸로 보인다(12/4)"""
        s = {'pid': os.getpid(), 'stage': '분석 중', 'uploads_today': 90, 'daily_limit': 90, 'uploads_day': '2026-12-03',
             'games': {'g': {'job_status': 'uploading', 'planned': 29, 'uploaded': 0}}}
        before, after = dict(sw.lines(s, BEFORE_RESET)), dict(sw.lines(s, AFTER_RESET))
        self.assertEqual((before['오늘'], after['오늘']), ('올린 클립 90/90', '올린 클립 0/90'))
        self.assertEqual(before['전체'], '경기 0/1 끝 · 클립 약 29개 남음 · 12/5쯤 끝나요')   # 오늘 몫을 다 씀
        self.assertEqual(after['전체'], '경기 0/1 끝 · 클립 약 29개 남음 · 12/4쯤 끝나요')    # 새 몫 90개

    def test_analysis_shows_progress_bar(self):
        s = {'pid': os.getpid(), 'stage': '분석 중', 'detail': '2/21 B조 vs MBC청룡', 'step': {'label': '타자 찾는 중', 'frac': 0.42}}
        self.assertEqual(sw.progress_bar(s), ('타자 찾는 중 · 42%', 0.42))
        got = sw.lines(s, NOW)
        self.assertEqual([k for k, _ in got], ['지금', '진행'])
        self.assertEqual(dict(got)['진행'], '타자 찾는 중 · 42%')

    def test_download_shows_received_size(self):
        s = {'pid': os.getpid(), 'stage': '분석 중', 'step': {'label': '영상 받는 중', 'folder': 'out_abc'}}
        self.assertEqual(sw.progress_bar(s, received=132_400_000), ('영상 받는 중 · 132MB', None))   # 전체 크기는 모른다
        self.assertEqual(sw.progress_bar(s), ('영상 받는 중', None))
        self.assertEqual(dict(sw.lines(s, NOW, received=5_000_000))['진행'], '영상 받는 중 · 5MB')

    def test_upload_shows_clip_progress(self):
        s = {'pid': os.getpid(), 'stage': '올리는 중', 'current_game': 'g', 'games': {'g': {'job_status': 'uploading', 'uploaded': 8, 'planned': 27}}}
        text, frac = sw.progress_bar(s)
        self.assertEqual(text, '클립 8/27'); self.assertAlmostEqual(frac, 8 / 27)
        self.assertIsNone(sw.progress_bar(dict(s, games={'g': {'job_status': 'uploading'}})))   # 몇 개인지 아직 모른다

    def test_no_progress_bar_when_not_running(self):
        s = {'pid': 999999, 'finished_at': 1, 'stage': '끝', 'step': {'label': '타자 찾는 중', 'frac': 0.42}}
        self.assertIsNone(sw.progress_bar(s))
        self.assertNotIn('진행', dict(sw.lines(s, NOW)))
        self.assertIsNone(sw.progress_bar({'pid': os.getpid(), 'stage': '시작'}))

    def test_received_reads_only_worker_folders(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, 'out_abc'))
            for name, n in (('analysis_360p.mp4.part', 300), ('source_720p.f136.mp4.part', 200), ('signals.json', 50)):
                with open(os.path.join(root, 'out_abc', name), 'wb') as f: f.write(b'x' * n)
            self.assertEqual(sw.received({'step': {'folder': 'out_abc'}}, root), 500)      # 받는 영상만 센다
            self.assertIsNone(sw.received({'step': {'folder': '../secrets'}}, root))        # 작업 폴더 이름만 받는다
            self.assertIsNone(sw.received({'step': {'label': 'x', 'frac': 0.1}}, root))
            self.assertIsNone(sw.received({}, root))

    def test_health_dots(self):
        until = dt.datetime(2026, 12, 4, 2, 24, tzinfo=dt.timezone.utc)
        dots = {n: (t, c) for n, t, c in sw.health_dots({'인터넷': True, '사이트': False, '유튜브': True, 'cooldown': until})}
        self.assertEqual(dots['인터넷'], ('● 인터넷', sw.GREEN)); self.assertEqual(dots['사이트'], ('● 사이트', sw.RED))
        self.assertEqual(dots['유튜브'], ('● 유튜브 막힘', sw.RED))    # 언제까지인지는 이유 줄에 있다(여기 두면 글자가 잘렸다)
        self.assertEqual(sw.health_dots({})[2], ('유튜브', '● 유튜브', sw.GRAY))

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
