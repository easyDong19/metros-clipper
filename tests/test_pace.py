"""유튜브로 나가는 요청 간격 단위 테스트 — 네트워크·기다림 없이.

cd tests && python test_pace.py
상대 서버에 몰아 보내지 않는다: API 요청 사이, 재생목록 만든 뒤, yt-dlp 사이를 띄우고, 쓰지 않을 영상은 받지 않는다.
"""
import os, sys, tempfile, unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src'))

import metros_clipper as m  # noqa: E402
import resilience as rz  # noqa: E402
import worker_pipeline as wp  # noqa: E402
from upload_pipeline import UploadRunner, UploadState  # noqa: E402
from youtube_client import YouTube  # noqa: E402
from test_youtube import FakeService, Site, ledger, upload_task  # noqa: E402


class Clock:
    def __init__(self): self.t, self.slept = 1000.0, []
    def __call__(self): return self.t
    def sleep(self, s): self.slept.append(round(s, 3)); self.t += s


def spacer(clock, span=(5, 10)):
    return rz.Spacer(span, clock=clock, sleep=clock.sleep, rand=lambda a, b: b)


class Marks:
    """기다리기·끝남이 불린 차례"""
    def __init__(self, log): self.log = log
    def wait(self): self.log.append('wait')
    def done(self): self.log.append('done')


class Gap(unittest.TestCase):

    def test_first_request_goes_out_at_once(self):
        c = Clock(); s = spacer(c)
        s.wait()
        self.assertEqual(c.slept, [])

    def test_waits_out_the_rest_after_the_last_request_ended(self):
        c = Clock(); s = spacer(c)
        s.wait(); c.t += 20; s.done()        # 요청이 20초 걸렸다: 간격은 끝난 때부터 잰다
        c.t += 3
        s.wait()
        self.assertEqual(c.slept, [7])

    def test_no_wait_when_enough_time_passed(self):
        c = Clock(); s = spacer(c)
        s.wait(); s.done(); c.t += 60
        s.wait()
        self.assertEqual(c.slept, [])

    def test_spans_are_conservative(self):
        self.assertGreaterEqual(rz.API_GAP[0], 5)
        self.assertGreaterEqual(rz.PLAYLIST_PAUSE[0], 30)
        self.assertGreaterEqual(rz.UPLOAD_PAUSE[0], 60)
        self.assertGreaterEqual(rz.DOWNLOAD_PAUSE[0], 180)
        self.assertGreaterEqual(rz.YTDLP_GAP[0], 30)
        for span in (rz.API_GAP, rz.PLAYLIST_PAUSE, rz.UPLOAD_PAUSE, rz.DOWNLOAD_PAUSE, rz.YTDLP_GAP):
            self.assertLess(span[0], span[1])

    def test_one_game_fits_the_upload_lease(self):
        """간격을 다 더해도 한 경기(클립 40개·새 재생목록 20개)가 사이트의 올리기 임대 180분 안에 끝난다"""
        clip = 60 + 3 * rz.API_GAP[1] + rz.UPLOAD_PAUSE[1]          # 자르고 올리기 60초 + 요청 셋 + 쉬기
        worst = 40 * clip + 20 * (rz.API_GAP[1] + rz.PLAYLIST_PAUSE[1]) + rz.YTDLP_GAP[1] + 20 * 60   # + 원본 받기 20분
        self.assertLess(worst / 60, 180)


class ApiRequests(unittest.TestCase):

    def test_every_api_request_is_spaced(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = []; svc = FakeService()
            yt = YouTube(svc, ledger(tmp), media=lambda p: p, spacer=Marks(log))
            yt.create_playlist('t'); yt.upload_clip('/x/c.mp4', 't', 'd'); yt.insert_item('PLx', 'v', 0)
            self.assertEqual(log, ['wait', 'done'] * 3)

    def test_failed_request_still_counts_as_sent(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = []; svc = FakeService(); svc.fail_on['playlists.insert'] = RuntimeError('x')
            yt = YouTube(svc, ledger(tmp), spacer=Marks(log))
            with self.assertRaises(RuntimeError): yt.create_playlist('t')
            self.assertEqual(log, ['wait', 'done'])

    def test_no_spacer_no_wait(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertTrue(YouTube(FakeService(), ledger(tmp)).create_playlist('t'))   # 테스트·단발 호출은 그대로


class Playlists(unittest.TestCase):

    def runner(self, tmp, rests):
        yt = YouTube(FakeService(), ledger(tmp), media=lambda p: p)
        cut = lambda task, item: (os.path.join(tmp, f"pa{item['pa_no']}.mp4"), 61)
        return UploadRunner(Site(), yt, cut, UploadState(os.path.join(tmp, 'uploads.json')),
                            sync_state_path=os.path.join(tmp, 'sync.json'), playlist_pause=lambda: rests.append(1))

    def test_rests_after_each_new_playlist(self):
        with tempfile.TemporaryDirectory() as tmp:
            rests = []
            self.assertEqual(self.runner(tmp, rests).upload(upload_task()), 'upload:3/3')   # 시즌 + 선수 하나를 새로 만든다
            self.assertEqual(len(rests), 2)

    def test_no_rest_when_playlists_exist(self):
        with tempfile.TemporaryDirectory() as tmp:
            rests = []
            task = upload_task(season_pid='PLseasonexist0'); task['playlists']['players'][1]['playlist_id'] = 'PLp2existing00'
            self.runner(tmp, rests).upload(task)
            self.assertEqual(rests, [])


class Ytdlp(unittest.TestCase):

    def test_ytdlp_calls_are_spaced(self):
        log = []
        with mock.patch.object(wp, 'ytdlp_gap', Marks(log)):
            wp._yt(lambda: 'ok', what=wp.READING)
            def boom(): raise RuntimeError('x')
            with self.assertRaises(RuntimeError): wp._yt(boom, what=wp.RECEIVING)
        self.assertEqual(log, ['wait', 'done'] * 2)

    def test_polite_options(self):
        opt = dict(zip(m.YTDL_POLITE[::2], m.YTDL_POLITE[1::2]))
        self.assertGreaterEqual(int(opt['--sleep-requests']), 3)
        self.assertEqual(opt['--limit-rate'], '4M')

    def test_cutting_does_not_fetch_the_analysis_video_again(self):
        """자를 때는 720p 원본만 받는다. 분석용 360p는 신호를 뽑은 뒤 지웠으니 다시 받으면 영상 하나를 헛받는다"""
        with tempfile.TemporaryDirectory() as tmp:
            got = []
            with mock.patch.object(m, 'ytdl', lambda args, tries=3: got.append(args[args.index('-o') + 1])):
                m.download('u', tmp, need_src=True, need_ana=False)
                self.assertEqual([os.path.basename(p) for p in got], ['source_720p.mp4'])
                got.clear(); m.download('u', tmp, need_src=False)
                self.assertEqual([os.path.basename(p) for p in got], ['analysis_360p.mp4'])
                got.clear(); m.download('u', tmp)                                  # 손으로 돌리는 main()은 전처럼 둘 다
                self.assertEqual(len(got), 2)

    def test_cut_clip_asks_for_the_source_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            asked = {}
            def fake_download(url, out, need_src=True, need_ana=True):
                asked.update(need_src=need_src, need_ana=need_ana)
                src = os.path.join(out, 'source_720p.mp4'); open(src, 'w').close()
                return os.path.join(out, 'analysis_360p.mp4'), src
            item = dict(pa_no=1, source_video_id='AssocVid001', source_channel='association', start_s=1.0, end_s=62.0)
            with mock.patch.object(wp, 'ROOT', tmp), mock.patch.object(m, 'download', fake_download), \
                    mock.patch.object(wp.subprocess, 'run', lambda *a, **k: None):
                wp.cut_clip({'job_id': 'job-12345678'}, item, channel_of=lambda v: wp.ASSOCIATION_CHANNEL_ID)
            self.assertEqual(asked, {'need_src': True, 'need_ana': False})


if __name__ == '__main__':
    unittest.main()
