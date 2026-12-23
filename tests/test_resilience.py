"""끊김·유튜브 차단 대비 단위 테스트 — 영상·네트워크 없이.

cd tests && python test_resilience.py
끊김은 실패가 아니다(연결을 기다렸다 잇는다). 봇 확인·429는 다시 두드리지 않고 하루 쉰다. 영상이 사라졌으면 실패.
"""
import datetime as dt, os, subprocess, sys, tempfile, unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src'))
sys.path.insert(0, os.path.join(ROOT, 'tools'))

import resilience as rz  # noqa: E402
import worker_pipeline as wp  # noqa: E402
from clip_worker_client import ConflictError, ServerError  # noqa: E402
from test_worker import TASK  # noqa: E402

BOT = 'ERROR: [youtube] abc: Sign in to confirm you’re not a bot. Use --cookies-from-browser'
GONE = 'ERROR: [youtube] abc: Video unavailable. This video has been removed by the uploader'
NET = 'ERROR: [youtube] abc: Unable to download webpage: <urlopen error [Errno 8] nodename nor servname provided>'


def ytdlp_error(stderr):
    return subprocess.CalledProcessError(1, [sys.executable, '-m', 'yt_dlp', 'x'], stderr=stderr)


class HttpErr(Exception):
    """googleapiclient HttpError 모양"""

    def __init__(self, status, reason):
        self.resp = type('R', (), {'status': status})()
        self.content = ('{"error": {"errors": [{"reason": "%s"}]}}' % reason).encode()


class Classify(unittest.TestCase):
    def test_ytdlp_messages(self):
        self.assertEqual(rz.classify_ytdlp(BOT), 'bot')
        self.assertEqual(rz.classify_ytdlp('ERROR: HTTP Error 429: Too Many Requests'), 'bot')
        self.assertEqual(rz.classify_ytdlp(GONE), 'gone')
        self.assertEqual(rz.classify_ytdlp('ERROR: [youtube] aaaaaaaaaaa: This video is unavailable'), 'gone')
        self.assertEqual(rz.classify_ytdlp('ERROR: Private video. Sign in if you have been granted access'), 'gone')
        self.assertEqual(rz.classify_ytdlp(NET), 'transient')
        self.assertEqual(rz.classify_ytdlp('ERROR: HTTP Error 403: Forbidden'), 'transient')
        self.assertEqual(rz.classify_ytdlp(None), 'transient')

    def test_ytdlp_failures_become_stop_kinds(self):
        def run(err):
            def fn(): raise err
            return wp._yt(fn)
        with self.assertRaises(rz.BotBlocked): run(ytdlp_error(BOT))
        with self.assertRaises(wp.VideoGone): run(ytdlp_error(GONE))
        with self.assertRaises(rz.Transient): run(ytdlp_error(NET))
        with self.assertRaises(rz.Transient): run(subprocess.TimeoutExpired('yt_dlp', 120))
        with self.assertRaises(rz.BotBlocked) as got: wp._yt(lambda: (_ for _ in ()).throw(ytdlp_error(BOT)), what='영상 받기')
        self.assertEqual(str(got.exception), '영상 받기')            # 어느 요청이 막혔는지 들고 간다
        ffmpeg = subprocess.CalledProcessError(1, ['ffmpeg', '-i', 'x'])
        with self.assertRaises(subprocess.CalledProcessError): run(ffmpeg)   # yt-dlp 아닌 오류는 그대로

    def test_block_note_says_which_request(self):
        self.assertEqual(rz.block_note(rz.BotBlocked('영상 정보 읽기')), '영상 정보 읽기')
        self.assertIsNone(rz.block_note(rz.BotBlocked()))
        self.assertEqual(rz.block_note(HttpErr(429, '')), '유튜브 API 429')
        self.assertEqual(rz.block_note(HttpErr(403, 'rateLimitExceeded')), '유튜브 API rateLimitExceeded')
        self.assertIsNone(rz.block_note(KeyError('x')))

    def test_upload_errors(self):
        self.assertEqual(rz.classify_upload_error(ConnectionResetError()), 'transient')
        self.assertEqual(rz.classify_upload_error(TimeoutError()), 'transient')
        self.assertEqual(rz.classify_upload_error(ServerError('clip-worker 연결 실패')), 'transient')
        self.assertEqual(rz.classify_upload_error(HttpErr(503, 'backendError')), 'transient')
        self.assertEqual(rz.classify_upload_error(HttpErr(400, 'uploadLimitExceeded')), 'limit')
        self.assertEqual(rz.classify_upload_error(HttpErr(403, 'quotaExceeded')), 'limit')
        self.assertEqual(rz.classify_upload_error(HttpErr(429, '')), 'bot')
        self.assertEqual(rz.classify_upload_error(HttpErr(403, 'rateLimitExceeded')), 'bot')
        self.assertEqual(rz.classify_upload_error(HttpErr(403, 'forbidden')), 'stop')
        self.assertEqual(rz.classify_upload_error(ValueError('x')), 'stop')


class Waiting(unittest.TestCase):
    def test_wait_online_until_back(self):
        answers, slept = [False, False, True], []
        self.assertTrue(rz.wait_online(lambda: answers.pop(0), slept.append, say=lambda s: None))
        self.assertEqual(slept, [30, 30])

    def test_wait_online_gives_up_after_ten_minutes(self):
        slept = []
        self.assertFalse(rz.wait_online(lambda: False, slept.append, say=lambda s: None))
        self.assertEqual(sum(slept), 600)

    def test_retrying(self):
        calls = []
        def flaky():
            calls.append(1)
            if len(calls) < 2: raise rz.Transient()
            return 'ok'
        self.assertEqual(rz.retrying(flaky, check=lambda: True, sleep=lambda s: None), 'ok')
        with self.assertRaises(rz.Transient):
            rz.retrying(lambda: (_ for _ in ()).throw(ConnectionError()), check=lambda: True, sleep=lambda s: None)
        with self.assertRaises(ValueError):                                     # 끊김이 아니면 그대로
            rz.retrying(lambda: (_ for _ in ()).throw(ValueError()), check=lambda: True, sleep=lambda s: None)


class FakeSite:
    def __init__(self, task=TASK, report=None):
        self.task, self.sent, self._report = task, [], report

    def claim(self, youtube_ready, analyze=True): return {'task': self.task}
    def fail(self, *a): self.sent.append(('fail',) + a); return {}

    def report(self, body):
        if self._report: return self._report(body)
        self.sent.append(('report',)); return {'status': 'uploading'}


class TickInterrupted(unittest.TestCase):
    """끊김이면 작업을 실패로 바꾸지 않는다"""

    def tick(self, site, analyze, online=True, youtube=None):
        return wp.tick(site, analyze=analyze, youtube=youtube, check=lambda: online, sleep=lambda s: None)

    def test_transient_then_ok_reports(self):
        tries = []
        def analyze(t):
            tries.append(1)
            if len(tries) == 1: raise rz.Transient()
            return {'op': 'report'}
        site = FakeSite()
        self.assertEqual(self.tick(site, analyze), 'report:uploading')
        self.assertEqual(site.sent, [('report',)])

    def test_still_offline_stops_without_fail(self):
        def analyze(t): raise rz.Transient()
        site = FakeSite()
        self.assertEqual(self.tick(site, analyze, online=False), 'stop:offline')
        self.assertEqual(self.tick(site, analyze, online=True), 'stop:download')   # 인터넷은 되는데 계속 못 받음
        self.assertEqual(site.sent, [])

    def test_claim_cut_then_ok(self):
        """claim이 한 번 끊겨도 기다렸다 다시 묻는다(12/8 06:14에는 바로 '사이트 오류'로 끝났다)"""
        from clip_worker_client import ServerError
        tries = []
        class Site(FakeSite):
            def claim(self, youtube_ready, analyze=True):
                tries.append(1)
                if len(tries) == 1: raise ServerError('clip-worker claim 연결 실패: TimeoutError')
                return {'task': None}
        self.assertEqual(self.tick(Site(), lambda t: {'op': 'report'}), 'idle')
        self.assertEqual(len(tries), 2)

    def test_claim_keeps_failing(self):
        """계속 안 되면 인터넷이 끊겼으면 offline, 인터넷은 되는데 사이트만 안 되면 site로 멈춘다(예외로 끝내지 않는다)"""
        from clip_worker_client import ServerError
        class Site(FakeSite):
            def claim(self, youtube_ready, analyze=True): raise ServerError('clip-worker claim HTTP 503')
        self.assertEqual(self.tick(Site(), lambda t: {'op': 'report'}, online=False), 'stop:offline')
        self.assertEqual(self.tick(Site(), lambda t: {'op': 'report'}, online=True), 'stop:site')

    def test_bot_block_stops_without_fail(self):
        def analyze(t): raise rz.BotBlocked()
        site = FakeSite()
        self.assertEqual(self.tick(site, analyze), 'stop:bot')
        self.assertEqual(site.sent, [])

    def test_gone_video_is_a_real_failure(self):
        def analyze(t): raise wp.VideoGone()
        site = FakeSite()
        self.assertEqual(self.tick(site, analyze), 'fail')
        self.assertEqual(site.sent, [('fail', 'job-1', 'analyze', 'video_unavailable')])

    def test_report_after_lease_lost(self):
        def lost(body): raise ConflictError('clip-worker report HTTP 409')
        self.assertEqual(self.tick(FakeSite(report=lost), lambda t: {'op': 'report'}), 'stop:lease')

    def test_report_retried_when_connection_drops(self):
        tries = []
        def report(body):
            tries.append(1)
            if len(tries) == 1: raise ServerError('clip-worker report 연결 실패: URLError')
            return {'status': 'review'}
        self.assertEqual(self.tick(FakeSite(report=report), lambda t: {'op': 'report'}), 'report:review')


class UploadInterrupted(unittest.TestCase):
    TASK = {'kind': 'upload', 'job_id': 'job-x', 'items': []}

    def run_upload(self, errors, online=True):
        calls = []
        class YT:
            def upload(self, task):
                calls.append(1)
                if errors: raise errors.pop(0)
                return 'upload:28/28'
        r = wp._youtube_task(YT(), self.TASK, check=lambda: online, sleep=lambda s: None)
        return r, len(calls)

    def test_connection_drop_resumes(self):
        self.assertEqual(self.run_upload([ConnectionResetError()]), ('upload:28/28', 2))

    def test_offline_stops(self):
        self.assertEqual(self.run_upload([TimeoutError(), TimeoutError()], online=False)[0], 'stop:offline')

    def test_limits_and_blocks_stop_without_retry(self):
        self.assertEqual(self.run_upload([HttpErr(400, 'uploadLimitExceeded')]), ('stop:limit', 1))
        self.assertEqual(self.run_upload([HttpErr(429, '')]), ('stop:bot', 1))
        self.assertEqual(self.run_upload([rz.BotBlocked()]), ('stop:bot', 1))
        self.assertEqual(self.run_upload([HttpErr(403, 'forbidden')]), ('stop:upload HttpErr', 1))


class LidClosed(unittest.TestCase):
    """덮개가 닫히면 그 실행을 끝낸다(작업 실패가 아니다). 닫힌 동안에는 유튜브로 요청을 보내지 않고 재시도·기다림도 없다"""

    def closed(self): return mock.patch.object(rz, 'lid_closed', lambda: True)

    def upload(self, error):
        calls = []
        class YT:
            def upload(self, task):
                calls.append(1); raise error
        r = wp._youtube_task(YT(), UploadInterrupted.TASK, check=lambda: True, sleep=lambda s: self.fail('기다리지 않는다'))
        return r, len(calls)

    def tick(self, site, analyze):
        return wp.tick(site, analyze=analyze, check=lambda: True, sleep=lambda s: self.fail('기다리지 않는다'))

    def test_claim_cut_with_lid_closed_ends_the_run(self):
        from clip_worker_client import ServerError
        class Site(FakeSite):
            def claim(self, youtube_ready, analyze=True): raise ServerError('clip-worker claim 연결 실패: TimeoutError')
        with self.closed(): self.assertEqual(self.tick(Site(), lambda t: {'op': 'report'}), 'stop:lid')

    def test_upload_ends_the_run(self):
        self.assertEqual(self.upload(rz.LidClosed()), ('stop:lid', 1))

    def test_cut_upload_is_not_retried(self):
        with self.closed(): self.assertEqual(self.upload(ConnectionResetError()), ('stop:lid', 1))

    def test_limit_still_wins(self):
        with self.closed(): self.assertEqual(self.upload(HttpErr(400, 'uploadLimitExceeded')), ('stop:limit', 1))

    def test_analysis_is_not_failed(self):
        def analyze(t): raise rz.LidClosed()
        site = FakeSite()
        self.assertEqual(self.tick(site, analyze), 'stop:lid')
        self.assertEqual(site.sent, [])

    def test_cut_analysis_is_not_retried(self):
        tries = []
        def analyze(t): tries.append(1); raise rz.Transient()
        site = FakeSite()
        with self.closed(): self.assertEqual(self.tick(site, analyze), 'stop:lid')
        self.assertEqual((len(tries), site.sent), (1, []))

    def test_cut_report_is_not_retried(self):
        def report(body): raise ServerError('clip-worker report 연결 실패: URLError')
        with self.closed(): self.assertEqual(self.tick(FakeSite(report=report), lambda t: {'op': 'report'}), 'stop:lid')

    def test_retrying_gives_up_at_once(self):
        def cut(): raise TimeoutError()
        with self.closed(), self.assertRaises(rz.LidClosed):
            rz.retrying(cut, check=lambda: self.fail('연결을 확인하지 않는다'), sleep=lambda s: self.fail('기다리지 않는다'))

    def test_no_request_leaves_while_closed(self):
        from youtube_client import YouTube
        sent = []
        with self.closed():
            with self.assertRaises(rz.LidClosed): YouTube(None, None)._send('videos.list', lambda: sent.append('api'))
            with self.assertRaises(rz.LidClosed): wp._yt(lambda: sent.append('ytdlp'), what=wp.READING)
        self.assertEqual(sent, [])

    def test_open_lid_sends_as_before(self):
        from youtube_client import YouTube
        self.assertEqual(YouTube(None, None)._send('videos.list', lambda: 'ok'), 'ok')
        self.assertEqual(wp._yt(lambda: 'ok', what=wp.READING), 'ok')


class Pacing(unittest.TestCase):
    def test_pause_after_analysis_not_after_stop(self):
        queue, paused = [TASK, TASK, None], []
        class Site(FakeSite):
            def claim(self, youtube_ready, analyze=True): return {'task': queue.pop(0)}
        out = wp.run_all(Site(), analyze=lambda t: {'op': 'report'}, pause=lambda: paused.append(1))
        self.assertEqual((out, len(paused)), (['report:uploading', 'report:uploading'], 2))
        paused.clear()
        out = wp.run_all(FakeSite(task={'kind': 'upload', 'job_id': 'j'}), analyze=lambda t: None,
                         pause=lambda: paused.append(1))
        self.assertEqual((out, paused), (['skip:upload'], []))

    def test_pause_span(self):
        got = []
        rz.pause(rz.DOWNLOAD_PAUSE, sleep=got.append, rand=lambda a, b: (a, b))
        self.assertEqual(got, [rz.DOWNLOAD_PAUSE])


class CooldownState(unittest.TestCase):
    def test_start_and_expire(self):
        now = [dt.datetime(2026, 12, 2, 3, 0, tzinfo=dt.timezone.utc)]
        with tempfile.TemporaryDirectory() as d:
            c = rz.Cooldown(os.path.join(d, 'cooldown.json'), now=lambda: now[0])
            self.assertFalse(c.active())
            c.start()
            self.assertTrue(c.active())
            self.assertIsNone(c.what())
            now[0] += dt.timedelta(hours=24, seconds=1)
            self.assertFalse(c.active())
            c.start(what='영상 정보 읽기')                     # 어느 요청이 막혔는지도 같이 둔다(다음 실행의 상태 창)
            self.assertEqual(c.what(), '영상 정보 읽기'); self.assertTrue(c.active())
            self.assertIsNone(rz.Cooldown(os.path.join(d, 'none.json')).what())


class UploadSlot(unittest.TestCase):
    """채널 업로드 한도에 닿은 뒤 다시 올려 볼 시각(한도가 24시간 단위로 풀린다고 보고 잡는다)"""

    def test_when_the_oldest_upload_of_the_last_day_turns_24h(self):
        now = dt.datetime(2026, 12, 4, 8, 32, tzinfo=dt.timezone.utc)        # KST 17:32
        ago = lambda h: now.timestamp() - h * 3600
        rows = [{'t': ago(30), 'what': 'videos.insert', 'ok': True},           # 24시간이 지난 것은 이미 빠졌다
                {'t': ago(8), 'what': 'playlists.insert', 'ok': True},         # 다른 요청은 세지 않는다
                {'t': ago(7), 'what': 'videos.insert', 'ok': False},           # 실패한 올리기도
                {'t': ago(6.5), 'what': 'videos.insert', 'ok': True},
                {'t': ago(1), 'what': 'videos.insert', 'ok': True},
                {'t': ago(0), 'what': 'videos.insert', 'ok': False, 'reason': 'uploadLimitExceeded'}]
        self.assertEqual(rz.upload_slot_at(rows, now), now + dt.timedelta(hours=17.5))

    def test_a_day_later_without_records(self):
        now = dt.datetime(2026, 12, 4, 8, 32, tzinfo=dt.timezone.utc)
        self.assertEqual(rz.upload_slot_at([], now), now + dt.timedelta(hours=24))

    def test_cooldown_can_end_at_a_given_time(self):
        now = dt.datetime(2026, 12, 4, 8, 32, tzinfo=dt.timezone.utc)
        with tempfile.TemporaryDirectory() as d:
            c = rz.Cooldown(os.path.join(d, 'upload_rest.json'), now=lambda: now)
            c.start(until=now + dt.timedelta(hours=17.5), what='uploadLimitExceeded')
            self.assertEqual(c.until(), now + dt.timedelta(hours=17.5)); self.assertTrue(c.active())


class Summary(unittest.TestCase):
    def test_messages(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location('worker_cli', os.path.join(ROOT, 'tools', 'worker.py'))
        w = importlib.util.module_from_spec(spec); spec.loader.exec_module(w)
        self.assertIn('24시간', w.watch_summary(['stop:bot']))
        self.assertIn('yt-dlp', w.watch_summary(['stop:download']))
        self.assertIn('한도', w.watch_summary(['upload:40/40', 'stop:limit']))
        self.assertIn('12-05 10:54부터', w.watch_summary(['stop:limit'], rest_until='12-05 10:54'))   # 채널 한도는 언제부터인지
        self.assertIsNone(w.watch_summary(['stop:offline']))              # 끊김은 조용히 다음 확인 때 잇는다
        self.assertIn('사이트', w.watch_summary(['stop:site']))            # 인터넷은 되는데 사이트만 계속 안 됨


if __name__ == '__main__':
    unittest.main(verbosity=1)
