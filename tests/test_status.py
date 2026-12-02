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

    def test_noop_without_configure(self):
        progress.configure(None)
        progress.update(stage='x'); progress.game('g', job_status='done'); progress.bump('uploads_today')
        self.assertFalse(os.path.exists(self.path))


class Screen(unittest.TestCase):
    def test_running_lines(self):
        s = {'pid': os.getpid(), 'stage': '분석 중', 'detail': '2/21 B조 vs MBC청룡', 'uploads_today': 19, 'daily_limit': 90,
             'games': {f'g{i}': {'job_status': 'queued'} for i in range(18)}}
        got = dict(sw.lines(s, NOW))
        self.assertEqual(got['지금'], '분석 중 · 2/21 B조 vs MBC청룡')
        self.assertEqual(got['오늘'], '올린 클립 19/90')
        self.assertEqual(got['전체'], '경기 0/18 끝 · 클립 약 504개 남음 · 12/7쯤 끝나요')
        self.assertNotIn('다음', got)

    def test_resting_shows_minutes(self):
        s = {'pid': os.getpid(), 'stage': '쉬는 중', 'resume_at': NOW.timestamp() + 150}
        self.assertEqual(dict(sw.lines(s, NOW))['지금'], '쉬는 중 · 2분 뒤 이어서')

    def test_idle_shows_next_check(self):
        last = dt.datetime(2026, 12, 2, 15, 30).timestamp()
        s = {'pid': 999999, 'finished_at': last, 'next_check': last + 6 * 3600, 'games': {}}
        got = dict(sw.lines(s, NOW))
        self.assertEqual(got['지금'], '쉬는 중 · 마지막 15:30')
        self.assertEqual(got['다음'], '21:30 확인')

    def test_game_rows_sorted_with_current(self):
        s = {'current_game': 'b', 'games': {'a': {'date': '2026-03-07', 'squad': 'A', 'opponent': '노에라', 'job_status': 'done'},
                                            'b': {'date': '2026-02-21', 'squad': 'B', 'opponent': 'MBC청룡', 'job_status': 'analyzing'}}}
        self.assertEqual(sw.game_rows(s), [('2/21 B조 vs MBC청룡', '분석 중', True), ('3/7 A조 vs 노에라', '끝', False)])


if __name__ == '__main__':
    unittest.main(verbosity=1)
