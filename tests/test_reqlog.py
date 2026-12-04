"""유튜브로 나간 요청 기록 단위 테스트 — 네트워크 없이.

cd tests && python test_reqlog.py
막혔을 때 그 앞에 무엇을 얼마나 자주 보냈는지 남는다(state/requests.jsonl). 토큰·경로·제목은 남지 않는다.
"""
import contextlib, io, json, os, subprocess, sys, tempfile, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src'))
sys.path.insert(0, os.path.join(ROOT, 'tools'))

import reqlog  # noqa: E402
import resilience as rz  # noqa: E402
import worker_pipeline as wp  # noqa: E402
from youtube_client import YouTube  # noqa: E402
from test_resilience import BOT, NET, ytdlp_error  # noqa: E402
from test_youtube import FakeService, ledger  # noqa: E402


class Blocked(Exception):
    """googleapiclient HttpError 모양(응답 머리글·유튜브가 준 문구까지)"""

    def __init__(self, status, reason, message='', retry_after=None):
        self.resp = type('R', (dict,), {'status': status})({'retry-after': retry_after} if retry_after else {})
        self.content = json.dumps({'error': {'message': message, 'errors': [{'reason': reason}]}}).encode()


class Clock:
    def __init__(self, t=1_800_000_000.0): self.t = t
    def __call__(self): return self.t


class ReqLog(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, 'state', 'requests.jsonl')
        self.clock = Clock()
        reqlog.configure(self.path, clock=self.clock); self.addCleanup(reqlog.configure, None)

    def text(self):
        with open(self.path, encoding='utf-8') as f: return f.read()

    def test_off_until_configured(self):
        reqlog.configure(None)
        reqlog.note('api', 'playlists.insert', True)          # 테스트·도구에서 켜지 않으면 아무것도 쓰지 않는다
        self.assertFalse(os.path.exists(self.path))
        self.assertEqual(reqlog.rows(), [])

    def test_one_line_per_request(self):
        reqlog.note('api', 'playlists.insert', True, took=0.4123)
        self.clock.t += 2
        reqlog.note('ytdlp', '영상 정보 읽기', False, took=1.5, why='bot')
        a, b = reqlog.rows()
        self.assertEqual((a['kind'], a['what'], a['ok'], a['took']), ('api', 'playlists.insert', True, 0.41))
        self.assertEqual((b['kind'], b['what'], b['ok'], b['why']), ('ytdlp', '영상 정보 읽기', False, 'bot'))
        self.assertEqual(b['t'] - a['t'], 2)
        self.assertRegex(a['at'], r'^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$')   # 사람이 읽는 현지 시각도 같이
        self.assertEqual(len(self.text().splitlines()), 2)

    def test_broken_lines_are_skipped(self):
        reqlog.note('api', 'videos.list', True)
        with open(self.path, 'a', encoding='utf-8') as f: f.write('{"t": 1\n\n')
        reqlog.note('api', 'videos.list', True)
        self.assertEqual(len(reqlog.rows()), 2)

    def test_api_calls_are_recorded_without_titles(self):
        yt = YouTube(FakeService(), ledger(self.tmp.name), media=lambda p: p)
        yt.create_playlist('2026 Metros · 홍길동')
        yt.upload_clip('/tmp/x/clip.mp4', '홍길동 1회 안타', '설명')
        self.assertEqual([(r['kind'], r['what'], r['ok']) for r in reqlog.rows()],
                         [('api', 'playlists.insert', True), ('api', 'videos.insert', True)])
        for secret in ('홍길동', 'clip.mp4', '설명'): self.assertNotIn(secret, self.text())

    def test_api_block_keeps_what_youtube_said(self):
        svc = FakeService()
        svc.fail_on['playlists.insert'] = Blocked(429, 'rateLimitExceeded', 'Resource has been exhausted', retry_after='120')
        yt = YouTube(svc, ledger(self.tmp.name))
        with self.assertRaises(Blocked) as got: yt.create_playlist('2026 Metros · 홍길동')
        row = reqlog.rows()[-1]
        self.assertEqual((row['what'], row['ok'], row['status'], row['reason']), ('playlists.insert', False, 429, 'rateLimitExceeded'))
        self.assertEqual((row['message'], row['retry_after'], row['error']), ('Resource has been exhausted', '120', 'Blocked'))
        self.assertEqual(rz.block_note(got.exception), '재생목록 만들기')     # 상태 창에는 어느 요청인지
        self.assertEqual(yt.ledger.used()['units'], 0)                        # 막힌 요청은 장부에 적지 않는다(전과 같다)

    def test_upload_block_names_the_upload(self):
        svc = FakeService(); svc.fail_on['videos.insert'] = Blocked(403, 'userRateLimitExceeded')
        yt = YouTube(svc, ledger(self.tmp.name), media=lambda p: p)
        with self.assertRaises(Blocked) as got: yt.upload_clip('/tmp/x/clip.mp4', 't', 'd')
        self.assertEqual(rz.block_note(got.exception), '클립 올리기')
        self.assertEqual(reqlog.rows()[-1]['reason'], 'userRateLimitExceeded')

    def test_long_messages_are_cut(self):
        self.assertEqual(len(rz.http_detail(Blocked(429, 'x', 'm' * 900))['message']), 200)
        self.assertEqual(rz.http_detail(KeyError('x')), {})

    def test_ytdlp_calls_are_recorded(self):
        wp._yt(lambda: 'ok', what=wp.READING)
        def raises(err):
            def fn(): raise err
            return fn
        with self.assertRaises(rz.BotBlocked): wp._yt(raises(ytdlp_error(BOT)), what=wp.READING)
        with self.assertRaises(rz.Transient): wp._yt(raises(ytdlp_error(NET)), what=wp.RECEIVING)
        with self.assertRaises(rz.Transient): wp._yt(raises(subprocess.TimeoutExpired('yt_dlp', 120)), what=wp.RECEIVING)
        ok, bot, net, slow = reqlog.rows()
        self.assertEqual((ok['kind'], ok['what'], ok['ok']), ('ytdlp', '영상 정보 읽기', True))
        self.assertEqual((bot['ok'], bot['why'], bot['sign']), (False, 'bot', 'not a bot'))
        self.assertIn('Sign in to confirm', bot['message'])                  # 유튜브가 뭐라고 했는지(막힘일 때만)
        self.assertEqual((net['what'], net['why']), ('영상 받기', 'transient'))
        self.assertNotIn('message', net)                                     # 다른 오류 문구에는 경로가 들어갈 수 있다
        self.assertEqual(slow['why'], 'timeout')

    def test_cutting_from_a_source_already_here_is_not_a_request(self):
        """원본을 이미 받았으면 유튜브로 나가는 게 없다. 클립마다 '영상 받기'가 한 줄씩 찍히면 요청 수가 부푼다"""
        from unittest import mock
        import metros_clipper as m
        calls = []
        def fake_download(url, out, need_src=True, need_ana=True):
            calls.append(url); src = os.path.join(out, 'source_720p.mp4'); open(src, 'w').close()
            return os.path.join(out, 'analysis_360p.mp4'), src
        item = dict(source_video_id='AssocVid001', source_channel='association', start_s=1.0, end_s=62.0)
        with mock.patch.object(wp, 'ROOT', self.tmp.name), mock.patch.object(m, 'download', fake_download), \
                mock.patch.object(wp.subprocess, 'run', lambda *a, **k: None):
            for pa in (1, 2, 3):
                path, _ = wp.cut_clip({'job_id': 'job-12345678'}, dict(item, pa_no=pa), channel_of=lambda v: wp.ASSOCIATION_CHANNEL_ID)
        self.assertEqual(len(calls), 1)                                       # 첫 타석에서만 받는다
        self.assertEqual([r['what'] for r in reqlog.rows()], ['영상 받기'])
        self.assertTrue(path.endswith('pa003.mp4'))

    def test_counts_only_the_window_before_now(self):
        reqlog.note('api', 'playlists.insert', True)                          # 2시간 전
        self.clock.t += 7200 - 600
        for _ in range(3): reqlog.note('api', 'playlistItems.insert', True)   # 10분 전
        reqlog.note('ytdlp', '영상 정보 읽기', True)
        self.clock.t += 600
        reqlog.note('api', 'playlists.insert', False, status=429)
        self.assertEqual(reqlog.counts(), {'playlistItems.insert': 3, '영상 정보 읽기': 1, 'playlists.insert': 1})
        self.assertEqual(reqlog.counts(window=10), {'playlists.insert': 1})

    def test_trim_drops_old_rows(self):
        reqlog.note('api', 'videos.list', True)
        self.clock.t += 31 * 86400
        reqlog.note('api', 'videos.insert', True)
        reqlog.trim()
        self.assertEqual([r['what'] for r in reqlog.rows()], ['videos.insert'])
        reqlog.trim()                                                         # 지울 게 없으면 그대로
        self.assertEqual(len(self.text().splitlines()), 1)

    def test_block_prints_what_went_out_before(self):
        import progress
        progress.configure(os.path.join(self.tmp.name, 'status.json'))
        for _ in range(4): reqlog.note('api', 'playlists.insert', True)
        reqlog.note('api', 'playlists.insert', False, status=429)
        e = Blocked(429, 'rateLimitExceeded'); e.what = 'playlists.insert'
        out = io.StringIO()
        with contextlib.redirect_stdout(out): wp._note_block(e)
        self.assertIn('[작업기] 유튜브가 막았어요: 재생목록 만들기 (429 rateLimitExceeded)', out.getvalue())
        self.assertIn('[작업기] 막히기 전 1시간 요청: 재생목록 만들기 5', out.getvalue())
        self.assertEqual(progress.load()['stop_note'], '재생목록 만들기')

    def test_request_names(self):
        self.assertEqual(rz.request_name('playlistItems.insert'), '재생목록에 넣기')
        self.assertEqual(rz.request_name('영상 받기'), '영상 받기')
        self.assertEqual(rz.request_name('something.new'), 'something.new')


if __name__ == '__main__':
    unittest.main()
