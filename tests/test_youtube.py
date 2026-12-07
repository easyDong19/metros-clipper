"""유튜브 업로드·재생목록·할당량·내리기·맞추기 단위 테스트 — 네트워크 없이 가짜 유튜브와 가짜 사이트로.

cd tests && python test_youtube.py
사이트 ADR-0052·0054, 계약 v1 (metros 저장소 docs/superpowers/plans/2026-11-30-at-bat-clips.md).
"""
import datetime as dt, json, os, stat, sys, tempfile, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src'))

from quota import QuotaExceeded, QuotaLedger  # noqa: E402
from youtube_client import YouTube, set_env_value  # noqa: E402
from upload_pipeline import UploadRunner, UploadState  # noqa: E402
import worker_pipeline as wp  # noqa: E402
from clip_worker_client import ConflictError  # noqa: E402


# --- 가짜 YouTube Data API (service.videos().insert(...).execute() 모양) ----------------------
class Req:
    def __init__(self, svc, name, kw):
        self.svc, self.name, self.kw = svc, name, kw

    def execute(self):
        self.svc.calls.append((self.name, self.kw))
        fail = self.svc.fail_on.get(self.name)
        if fail: raise fail
        return self.svc.answer(self.name, self.kw)

    def next_chunk(self):
        return None, self.execute()


class Res:
    def __init__(self, svc, kind): self.svc, self.kind = svc, kind
    def __getattr__(self, method): return lambda **kw: Req(self.svc, f'{self.kind}.{method}', kw)


class FakeService:
    def __init__(self):
        self.calls, self.fail_on, self.n = [], {}, 0
        self.items = {}      # playlist_id -> [(item_id, video_id)]
        self.vids = set()
        self.titles = {}

    def __getattr__(self, kind): return lambda: Res(self, kind)

    def answer(self, name, kw):
        self.n += 1
        if name == 'videos.insert':
            vid = f'Vid{self.n:08d}'; self.vids.add(vid); return {'id': vid}
        if name == 'playlists.insert':
            pid = f'PLnew{self.n:010d}'; self.titles[pid] = kw['body']['snippet']['title']; return {'id': pid}
        if name == 'playlistItems.insert':
            s = kw['body']['snippet']; self.items.setdefault(s['playlistId'], []).insert(s.get('position', 0), (f'item{self.n}', s['resourceId']['videoId']))
            return {'id': f'item{self.n}'}
        if name == 'playlistItems.list':
            return {'items': [{'id': i, 'snippet': {'resourceId': {'videoId': v}}} for i, v in self.items.get(kw['playlistId'], [])]}
        if name == 'playlistItems.delete':
            for pid, lst in self.items.items(): self.items[pid] = [x for x in lst if x[0] != kw['id']]
            return {}
        if name == 'videos.delete':
            self.vids.discard(kw['id']); return {}
        if name == 'videos.list':
            return {'items': [{'id': v} for v in kw['id'].split(',') if v in self.vids]}
        if name == 'playlists.list':
            return {'items': [{'id': p, 'snippet': {'title': self.titles.get(p, '')}} for p in kw['id'].split(',')]}
        if name == 'playlists.update':
            self.titles[kw['body']['id']] = kw['body']['snippet']['title']; return {}
        raise AssertionError(name)

    def count(self, name): return sum(1 for c in self.calls if c[0] == name)


def ledger(tmp, now=dt.datetime(2026, 11, 30, 3, 0, tzinfo=dt.timezone.utc)):
    return QuotaLedger(os.path.join(tmp, 'quota.json'), now=lambda: now)


class Quota(unittest.TestCase):
    def test_upload_cap_and_units(self):
        with tempfile.TemporaryDirectory() as tmp:
            q = ledger(tmp)
            for _ in range(90): q.spend(uploads=1)
            self.assertFalse(q.can(uploads=1))
            with self.assertRaises(QuotaExceeded): q.check(uploads=1)
            self.assertTrue(q.can(units=9500))
            self.assertFalse(q.can(units=9501))

    def test_resets_at_pacific_midnight_and_persists(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 2026-11-30 07:59 UTC = 11-29 23:59 PST, 08:00 UTC = 11-30 00:00 PST
            ledger(tmp, dt.datetime(2026, 11, 30, 7, 59, tzinfo=dt.timezone.utc)).spend(units=9000)
            self.assertFalse(ledger(tmp, dt.datetime(2026, 11, 30, 7, 59, 30, tzinfo=dt.timezone.utc)).can(units=600))
            self.assertTrue(ledger(tmp, dt.datetime(2026, 11, 30, 8, 0, tzinfo=dt.timezone.utc)).can(units=9500))


class Client(unittest.TestCase):
    def test_upload_is_unlisted_and_embeddable(self):
        with tempfile.TemporaryDirectory() as tmp:
            svc = FakeService(); yt = YouTube(svc, ledger(tmp), media=lambda p: ('media', p))
            vid = yt.upload_clip('/clips/a.mp4', '261024 롯데면세점 4회 최유록 좌중2', '설명')
            name, kw = svc.calls[0]
            self.assertEqual(name, 'videos.insert')
            self.assertEqual(kw['body']['status']['privacyStatus'], 'unlisted')    # 빠뜨리면 기본이 public
            self.assertIs(kw['body']['status']['embeddable'], True)
            self.assertIs(kw['body']['status']['selfDeclaredMadeForKids'], False)
            self.assertEqual(kw['body']['snippet']['categoryId'], '17')
            self.assertEqual(kw['media_body'], ('media', '/clips/a.mp4'))
            self.assertTrue(vid.startswith('Vid'))

    def test_playlist_is_public(self):
        with tempfile.TemporaryDirectory() as tmp:
            svc = FakeService(); yt = YouTube(svc, ledger(tmp))
            yt.create_playlist('2026 Metros')
            self.assertEqual(svc.calls[0][1]['body']['status']['privacyStatus'], 'public')

    def test_units_are_counted(self):
        with tempfile.TemporaryDirectory() as tmp:
            q = ledger(tmp); svc = FakeService(); yt = YouTube(svc, q, media=lambda p: p)
            yt.upload_clip('a', 't', 'd'); yt.insert_item('PLx', 'Vid1', 0); yt.create_playlist('t')
            self.assertEqual(q.used(), {'units': 100, 'uploads': 1})

    def test_env_value_written_600(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, '.env')
            open(p, 'w').write('CLIP_WORKER_URL=u\nYOUTUBE_REFRESH_TOKEN=old\n')
            set_env_value(p, 'YOUTUBE_REFRESH_TOKEN', 'new')
            self.assertEqual(open(p).read(), 'CLIP_WORKER_URL=u\nYOUTUBE_REFRESH_TOKEN=new\n')
            self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)
            set_env_value(os.path.join(tmp, '.env2'), 'K', 'v')
            self.assertEqual(open(os.path.join(tmp, '.env2')).read(), 'K=v\n')


# --- 가짜 사이트 ---------------------------------------------------------------------------------
P1, P2 = 'player-1', 'player-2'


def upload_task(n=3, season_pid=None, p1_pid='PLp1existing00'):
    items = [dict(pa_no=i + 1, player_id=P1 if i % 2 == 0 else P2, source_video_id='AssocVid001', source_channel='association',
                  start_s=100.0 * (i + 1), end_s=100.0 * (i + 1) + 61.4, title=f't{i + 1}', description='d',
                  player_position=0, season_position=i) for i in range(n)]
    return {'kind': 'upload', 'job_id': 'job-1', 'game': {'id': 'g1'}, 'uploads_today': 0, 'daily_upload_limit': 90,
            'playlists': {'season': {'season_year': 2026, 'squad_code': 'A', 'title': '2026 Metros', 'playlist_id': season_pid},
                          'players': [{'player_id': P1, 'title': '하나 타석', 'playlist_id': p1_pid},
                                      {'player_id': P2, 'title': '둘 타석', 'playlist_id': None}]},
            'items': items}


class Site:
    def __init__(self):
        self.calls = []
        self.sync_state = {'clips': [], 'playlists': {'players': [], 'seasons': []}}

    def playlist(self, **kw): self.calls.append(('playlist', kw)); return {}

    def uploaded(self, job_id, pa_no, youtube_video_id, duration_s, last_in_batch=False):
        self.calls.append(('uploaded', pa_no, youtube_video_id, duration_s, last_in_batch))
        return {'job_status': 'uploading', 'uploaded': pa_no, 'planned': 3}

    def removed(self, clip_ids): self.calls.append(('removed', list(clip_ids))); return {'removed': len(clip_ids)}
    def gone(self, ids): self.calls.append(('gone', sorted(ids))); return {'removed': len(ids)}
    def sync(self): return self.sync_state


def runner(tmp, svc=None, site=None, q=None):
    svc = svc or FakeService(); site = site or Site(); q = q or ledger(tmp)
    yt = YouTube(svc, q, media=lambda p: p)
    cut = lambda task, item: (os.path.join(tmp, f"pa{item['pa_no']}.mp4"), round(item['end_s'] - item['start_s']))
    return UploadRunner(site, yt, cut, UploadState(os.path.join(tmp, 'uploads.json')), sync_state_path=os.path.join(tmp, 'sync.json')), svc, site


class Upload(unittest.TestCase):
    def test_creates_missing_playlists_then_uploads_in_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, svc, site = runner(tmp)
            self.assertEqual(r.upload(upload_task()), 'upload:3/3')
            kinds = [c[0] if c[0] != 'playlist' else ('playlist', c[1]['kind']) for c in site.calls]
            self.assertEqual(kinds, [('playlist', 'season'), ('playlist', 'player'), 'uploaded', 'uploaded', 'uploaded'])
            self.assertEqual(site.calls[1][1]['player_id'], P2)                       # 재생목록이 없던 선수만 만든다
            self.assertEqual(svc.count('playlists.insert'), 2)
            self.assertEqual(svc.count('playlistItems.insert'), 6)                    # 클립마다 두 곳
            self.assertEqual([c[3] for c in site.calls if c[0] == 'uploaded'], [61, 61, 61])
            self.assertEqual([c[4] for c in site.calls if c[0] == 'uploaded'], [False, False, True])   # 마지막만 last_in_batch
            season = next(c[1]['playlist_id'] for c in site.calls if c[0] == 'playlist' and c[1]['kind'] == 'season')
            self.assertEqual([p[1] for p in svc.items[season]], [c[2] for c in site.calls if c[0] == 'uploaded'])  # 시즌은 타석 순서

    def test_stops_at_daily_cap_with_last_in_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            q = ledger(tmp)
            for _ in range(88): q.spend(uploads=1)
            r, svc, site = runner(tmp, q=q)
            self.assertEqual(r.upload(upload_task(season_pid='PLseasonexist0', p1_pid='PLp1existing00')), 'upload:2/3')
            ups = [c for c in site.calls if c[0] == 'uploaded']
            self.assertEqual([(c[1], c[4]) for c in ups], [(1, False), (2, True)])

    def test_retry_reuses_uploaded_video_without_duplicate(self):
        """영상은 올라갔는데 재생목록 넣기에서 실패하면, 다음 실행은 같은 영상으로 이어서 한다"""
        with tempfile.TemporaryDirectory() as tmp:
            svc = FakeService(); svc.fail_on['playlistItems.insert'] = RuntimeError('quota')
            r, _, site = runner(tmp, svc=svc)
            task = upload_task(n=1, season_pid='PLseasonexist0')
            with self.assertRaises(RuntimeError): r.upload(task)
            self.assertEqual(svc.count('videos.insert'), 1)
            svc.fail_on.clear()
            r2, _, site2 = runner(tmp, svc=svc)
            self.assertEqual(r2.upload(task), 'upload:1/3')
            self.assertEqual(svc.count('videos.insert'), 1)                           # 다시 올리지 않는다
            self.assertEqual([c[0] for c in site2.calls], ['uploaded'])

    def test_retry_after_drop_does_not_reupload_sent_clips(self):
        """올리다 끊겨 같은 작업을 다시 부르면, 이미 사이트에 알린 타석은 건너뛴다(12/2 3/7 경기 1번 타석이 두 번 올라감)"""
        with tempfile.TemporaryDirectory() as tmp:
            svc = FakeService()

            class DropSite(Site):
                def uploaded(self, job_id, pa_no, *a, **kw):
                    r = super().uploaded(job_id, pa_no, *a, **kw)
                    if pa_no == 2: svc.fail_on['videos.insert'] = ConnectionResetError()
                    return r
            r, _, site = runner(tmp, svc=svc, site=DropSite())
            task = upload_task(season_pid='PLseasonexist0')
            with self.assertRaises(ConnectionResetError): r.upload(task)
            svc.fail_on.clear()
            self.assertEqual(r.upload(task), 'upload:3/3')
            self.assertEqual(svc.count('videos.insert'), 4)                           # 3번째 타석 실패 1 + 성공 1, 1·2는 한 번씩
            self.assertEqual([c[1] for c in site.calls if c[0] == 'uploaded'], [1, 2, 3])

    def test_retry_with_everything_sent_returns_last_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, svc, site = runner(tmp)
            task = upload_task(season_pid='PLseasonexist0')
            self.assertEqual(r.upload(task), 'upload:3/3')
            self.assertEqual(r.upload(task), 'upload:3/3')
            self.assertEqual(svc.count('videos.insert'), 3)

    def leftover(self, tmp, svc, vid='VidDup00001'):
        """지난 실행이 남긴 1번 타석 기록: 영상은 올렸고 두 재생목록에 넣었지만 사이트에 알리지 못했다"""
        svc.vids.add(vid)
        svc.items['PLp1existing00'] = [('itemDupP', vid), ('itemKeepP', 'VidKeep0001')]
        svc.items['PLseasonexist0'] = [('itemDupS', vid)]
        UploadState(os.path.join(tmp, 'uploads.json')).put('job-1', 1, {'vid': vid, 'duration': 61, 'player': True, 'season': True})

    def settle_site(self, answer):
        class S(Site):
            def uploaded(self, job_id, pa_no, youtube_video_id, *a, **kw):
                if pa_no == 1:
                    self.calls.append(('probe', pa_no, youtube_video_id))
                    if answer: raise ConflictError(f'clip-worker uploaded HTTP 409 {answer}')
                    return {'job_status': 'uploading', 'uploaded': 1, 'planned': 3}
                return super().uploaded(job_id, pa_no, youtube_video_id, *a, **kw)
        site = S()
        site.sync_state = {'clips': [], 'playlists': {'players': [{'playlist_id': 'PLp1existing00'}],
                                                      'seasons': [{'playlist_id': 'PLseasonexist0'}]}}
        return site

    def test_leftover_duplicate_is_removed_from_playlists_and_channel(self):
        with tempfile.TemporaryDirectory() as tmp:
            svc = FakeService(); self.leftover(tmp, svc)
            r, _, site = runner(tmp, svc=svc, site=self.settle_site('이 타석은 다른 영상으로 이미 올렸어요'))
            task = upload_task(season_pid='PLseasonexist0'); task['items'] = task['items'][1:]
            self.assertEqual(r.upload(task), 'upload:3/3')
            self.assertNotIn('VidDup00001', svc.vids)
            self.assertEqual([v for _, v in svc.items['PLp1existing00']][-1:], ['VidKeep0001'])
            self.assertNotIn('VidDup00001', [v for lst in svc.items.values() for _, v in lst])
            self.assertIsNone(UploadState(os.path.join(tmp, 'uploads.json')).get('job-1', 1))
            self.assertEqual([c[1] for c in site.calls if c[0] == 'uploaded'], [2, 3])

    def test_leftover_the_site_already_has_is_only_forgotten(self):
        with tempfile.TemporaryDirectory() as tmp:
            svc = FakeService(); self.leftover(tmp, svc)
            r, _, site = runner(tmp, svc=svc, site=self.settle_site(None))
            task = upload_task(season_pid='PLseasonexist0'); task['items'] = task['items'][1:]
            r.upload(task)
            self.assertIn('VidDup00001', svc.vids)
            self.assertEqual(svc.count('videos.delete'), 0)
            self.assertIsNone(UploadState(os.path.join(tmp, 'uploads.json')).get('job-1', 1))

    def test_leftover_refused_for_another_reason_is_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            svc = FakeService(); self.leftover(tmp, svc)
            r, _, site = runner(tmp, svc=svc, site=self.settle_site('올릴 수 있는 타석이 아니에요'))
            task = upload_task(season_pid='PLseasonexist0'); task['items'] = task['items'][1:]
            r.upload(task)
            self.assertIn('VidDup00001', svc.vids)
            self.assertEqual(svc.count('videos.delete'), 0)
            self.assertIsNotNone(UploadState(os.path.join(tmp, 'uploads.json')).get('job-1', 1))

    def test_settle_all_at_run_start_handles_finished_jobs(self):
        """작업이 이미 끝나 다시 받지 않는 경기의 중복도 실행 시작 때 지운다. 재생목록에 다 넣지 못한 기록은 이어 올리기 몫"""
        with tempfile.TemporaryDirectory() as tmp:
            svc = FakeService(); self.leftover(tmp, svc)
            st = UploadState(os.path.join(tmp, 'uploads.json'))
            st.put('job-1', 7, {'vid': 'VidHalf0001', 'duration': 50, 'player': True, 'season': False})
            r, _, site = runner(tmp, svc=svc, site=self.settle_site('이 타석은 다른 영상으로 이미 올렸어요'))
            r.settle_all()
            self.assertNotIn('VidDup00001', svc.vids)
            self.assertIsNone(st.get('job-1', 1))
            self.assertIsNotNone(st.get('job-1', 7))
            self.assertEqual([c[1] for c in site.calls if c[0] in ('probe', 'uploaded')], [1])

    def test_takedown_deletes_playlist_items_then_video(self):
        with tempfile.TemporaryDirectory() as tmp:
            svc = FakeService(); svc.vids |= {'VidDown0001', 'VidKeep0001'}
            svc.items = {'PLp1': [('i1', 'VidDown0001'), ('i2', 'VidKeep0001')], 'PLs': [('i3', 'VidDown0001')]}
            site = Site(); site.sync_state['playlists'] = {'players': [{'player_id': P1, 'playlist_id': 'PLp1', 'title': 'x'}],
                                                           'seasons': [{'season_year': 2026, 'squad_code': 'A', 'playlist_id': 'PLs', 'title': 'y'}]}
            r, _, _ = runner(tmp, svc=svc, site=site)
            out = r.takedown({'kind': 'takedown', 'clips': [{'clip_id': 'c1', 'youtube_video_id': 'VidDown0001', 'requested_at': 'x'}]})
            self.assertEqual(out, 'takedown:1')
            self.assertEqual(svc.items, {'PLp1': [('i2', 'VidKeep0001')], 'PLs': []})
            self.assertNotIn('VidDown0001', svc.vids)
            self.assertEqual(site.calls[-1], ('removed', ['c1']))

    def test_takedown_of_already_deleted_video_still_removes(self):
        with tempfile.TemporaryDirectory() as tmp:
            svc = FakeService(); svc.fail_on['videos.delete'] = wp_not_found()
            r, _, site = runner(tmp, svc=svc)
            self.assertEqual(r.takedown({'kind': 'takedown', 'clips': [{'clip_id': 'c9', 'youtube_video_id': 'VidGone0001', 'requested_at': 'x'}]}), 'takedown:1')
            self.assertEqual(site.calls[-1], ('removed', ['c9']))


def wp_not_found():
    from youtube_client import NotFound
    return NotFound('404')


class Sync(unittest.TestCase):
    def test_gone_videos_and_renamed_playlists(self):
        with tempfile.TemporaryDirectory() as tmp:
            svc = FakeService(); svc.vids |= {'VidLive0001'}; svc.titles = {'PLp1': '옛이름 타석', 'PLs': '2026 Metros'}
            site = Site(); site.sync_state = {
                'clips': [{'clip_id': 'a', 'youtube_video_id': 'VidLive0001', 'player_id': P1, 'season_year': 2026, 'squad_code': 'A'},
                          {'clip_id': 'b', 'youtube_video_id': 'VidGone0001', 'player_id': P1, 'season_year': 2026, 'squad_code': 'A'}],
                'playlists': {'players': [{'player_id': P1, 'playlist_id': 'PLp1', 'title': '새이름 타석'}],
                              'seasons': [{'season_year': 2026, 'squad_code': 'A', 'playlist_id': 'PLs', 'title': '2026 Metros'}]}}
            r, _, _ = runner(tmp, svc=svc, site=site)
            self.assertEqual(r.sync(force=True), 'sync:gone 1, rename 1')
            self.assertIn(('gone', ['VidGone0001']), site.calls)
            self.assertEqual(svc.titles['PLp1'], '새이름 타석')

    def test_sync_runs_at_most_every_6_hours_unless_forced(self):
        with tempfile.TemporaryDirectory() as tmp:
            r, svc, _ = runner(tmp)
            self.assertNotEqual(r.sync(force=False), 'sync:skip')
            n = len(svc.calls)
            self.assertEqual(r.sync(force=False), 'sync:skip')
            self.assertEqual(len(svc.calls), n)
            self.assertNotEqual(r.sync(force=True), 'sync:skip')


class Tick(unittest.TestCase):
    def test_youtube_ready_claims_upload_and_takedown(self):
        seen = []

        class FakeSite:
            def claim(self, youtube_ready, analyze=True):
                seen.append(youtube_ready); return {'task': {'kind': 'takedown', 'clips': []}}

        class FakeRunner:
            def takedown(self, task): return 'takedown:0'
        self.assertEqual(wp.tick(FakeSite(), analyze=lambda t: None, youtube=FakeRunner()), 'takedown:0')
        self.assertEqual(seen, [True])

    def test_upload_error_stops_run_without_failing_job(self):
        class FakeSite:
            def claim(self, youtube_ready, analyze=True): return {'task': {'kind': 'upload', 'job_id': 'j'}}
            def fail(self, *a): raise AssertionError('업로드 중 오류로 작업을 실패로 바꾸지 않는다')

        class FakeRunner:
            def upload(self, task): raise QuotaExceeded('units')
        self.assertEqual(wp.run_all(FakeSite(), analyze=lambda t: None, youtube=FakeRunner()), ['stop:quota'])


if __name__ == '__main__':
    unittest.main(verbosity=1)
