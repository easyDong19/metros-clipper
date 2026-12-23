"""클립 작업기(clip-worker 계약 v1) 단위 테스트 — 영상·네트워크 없이.

cd tests && python test_worker.py
계약: metros 저장소 docs/superpowers/plans/2026-11-30-at-bat-clips.md, ADR-0052.
"""
import contextlib, http.server, io, json, os, sys, threading, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src'))

import metros_clipper as m  # noqa: E402
from clip_worker_client import AuthError, ConflictError, ContractError, RejectedError, ServerError, WorkerClient  # noqa: E402
from record_from_task import record_from_task  # noqa: E402
from report_from_pas import marks_from_pas, report_from_pas, video_issue  # noqa: E402
import watch  # noqa: E402
import worker_pipeline as wp  # noqa: E402

P1, P2, P3 = ('00000000-0000-0000-0000-00000000000%d' % i for i in (1, 2, 3))
TASK = {
    'kind': 'analyze', 'job_id': 'job-1', 'lease_until': '2026-11-30T02:00:00Z',
    'game': {'id': 'g1', 'date': '2026-07-04', 'season_year': 2026, 'squad_code': 'A', 'team_name': 'Metros',
             'opponent': '롯데면세점', 'our_side': 'away', 'page_url': 'https://site.test/games/g1'},
    'videos': [{'media_id': 'm1', 'youtube_video_id': 'AssocVid001', 'channel': 'association'},
               {'media_id': 'm2', 'youtube_video_id': 'TeamVideo01', 'channel': 'team'}],
    'record': {
        'batters': [{'player_id': P1, 'name': '하나', 'number': '7', 'batting_order': 1, 'batting_seq': 0},
                    {'player_id': P2, 'name': '둘', 'number': None, 'batting_order': 2, 'batting_seq': 0},
                    {'player_id': P3, 'name': '셋', 'number': '33', 'batting_order': 3, 'batting_seq': 0}],
        'plate_appearances': [
            {'pa_no': 1, 'player_id': P1, 'inning': 1, 'inning_seq': 0, 'result': '좌중2', 'is_hit': True},
            {'pa_no': 2, 'player_id': P2, 'inning': 1, 'inning_seq': 0, 'result': '삼진', 'is_hit': False},
            {'pa_no': 3, 'player_id': P3, 'inning': 2, 'inning_seq': 0, 'result': '三실', 'is_hit': False}]},
}


class RecordFromTask(unittest.TestCase):
    def test_same_keys_as_parse_record_and_server_order(self):
        rec = record_from_task(TASK)
        self.assertEqual([r['pa_no'] for r in rec], [1, 2, 3])
        self.assertEqual(rec[0], dict(slot=1, name='하나', num='7', inning=1, result='좌중2', kind='reach',
                                      player_id=P1, inning_seq=0, pa_no=1))
        self.assertEqual(rec[1]['num'], '')            # parse_record와 같이 등번호 없으면 빈 문자열
        self.assertEqual(rec[1]['kind'], m.classify('삼진'))
        self.assertEqual(rec[2]['kind'], 'reach')     # 실책은 reach (classify 규칙)

    def test_unknown_batter_is_an_error(self):
        bad = json.loads(json.dumps(TASK)); bad['record']['batters'].pop()
        with self.assertRaises(ValueError):
            record_from_task(bad)


def aligned(rec, over=None):
    """align() 출력 모양: 기록 타석마다 한 줄, 같은 순서"""
    out = []
    for r in rec:
        p = dict(batter=r['name'], num=r['num'], slot=r['slot'], rec_inning=r['inning'], rec_result=r['result'],
                 kind=r['kind'], start=100.0 * r['pa_no'], end=100.0 * r['pa_no'] + 60, align='1:1')
        p.update((over or {}).get(r['pa_no'], {}))
        out.append(p)
    return out


class Report(unittest.TestCase):
    def test_report_shape(self):
        rec = record_from_task(TASK)
        rep = report_from_pas('job-1', 'AssocVid001', rec, aligned(rec, {2: dict(start=None, end=None, align='영상에서 못 찾음')}),
                              cost=0.84, freezes=[], team_row='top')
        self.assertEqual(rep['op'], 'report')
        self.assertEqual(rep['contract'], 1)
        self.assertEqual(rep['align_cost_total'], 0.84)
        self.assertEqual(rep['clips'][0], dict(pa_no=1, player_id=P1, inning=1, inning_seq=0, start_s=100.0, end_s=160.0,
                                               align='1:1', video_issue=None))
        self.assertEqual(rep['clips'][1]['video_issue'], 'missing')
        self.assertIsNone(rep['clips'][1]['start_s'])

    def test_video_issue_codes(self):
        self.assertEqual(video_issue(dict(start=None, end=None), []), 'missing')
        self.assertEqual(video_issue(dict(start=10, end=70, after_cut=True), []), 'cut_before')
        self.assertEqual(video_issue(dict(start=10, end=70, before_cut=True), []), 'cut_after')
        self.assertEqual(video_issue(dict(start=10, end=70), [(20, 22)]), 'freeze')        # 정지 2초
        self.assertIsNone(video_issue(dict(start=10, end=70), [(69.5, 80)]))              # 겹침 0.5초는 문제 아님
        self.assertIsNone(video_issue(dict(start=10, end=70), []))

    def test_align_output_must_follow_record(self):
        rec = record_from_task(TASK)
        out = aligned(rec); out[0], out[1] = out[1], out[0]
        with self.assertRaises(ValueError):
            report_from_pas('job-1', 'AssocVid001', rec, out, cost=1.0, freezes=[], team_row='top')


class Pipeline(unittest.TestCase):
    def test_lowest_cost_association_video(self):
        two = json.loads(json.dumps(TASK))
        two['videos'].insert(0, {'media_id': 'm0', 'youtube_video_id': 'WrongGame01', 'channel': 'association'})
        costs = {'WrongGame01': 9.0, 'AssocVid001': 0.6}
        seen = []

        def fake_analyze(video_id, rec, opp_rec=None):
            seen.append(video_id)
            return dict(res=aligned(rec), cost=costs[video_id], freezes=[], team_row='top')

        rep = wp.analyze_task(two, analyze_video=fake_analyze, channel_of=lambda v: wp.ASSOCIATION_CHANNEL_ID)
        self.assertEqual(seen, ['WrongGame01', 'AssocVid001'])     # 팀원 채널 영상은 분석하지 않는다(미러는 1차 범위 밖)
        self.assertEqual(rep['source_video_id'], 'AssocVid001')
        self.assertEqual(rep['align_cost_total'], 0.6)

    def test_channel_not_allowed(self):
        with self.assertRaises(wp.ChannelNotAllowed):
            wp.analyze_task(TASK, analyze_video=lambda v, r, o=None: None, channel_of=lambda v: 'UCsomebodyelse0000000000')

    def test_no_association_video(self):
        none = json.loads(json.dumps(TASK)); none['videos'] = none['videos'][1:]
        with self.assertRaises(wp.NoAssociationVideo):
            wp.analyze_task(none, analyze_video=lambda v, r, o=None: None, channel_of=lambda v: wp.ASSOCIATION_CHANNEL_ID)


class AlignOpponent(unittest.TestCase):
    def test_uses_other_row_without_drop_or_sides(self):
        from unittest import mock
        calls = {}
        def seg(rows, tr, cuts, sm, em, drop_foreign=True): calls['seg'] = (tr, drop_foreign); return ['pa']
        def align(pas, rec, rows, known_sides='unset'): calls['known'] = known_sides; return (['r'], 1.5, 'x')
        with mock.patch.object(wp.m, 'segment', seg), mock.patch.object(wp.m, 'align', align), \
             mock.patch.object(wp.m, 'health', lambda rows: dict(cuts=[], starts_mid=False, ends_mid=False, freezes=[])), \
             mock.patch.object(wp.m, 'mask_long_freezes', lambda rows, hl: (rows, [])):
            self.assertEqual(wp.align_opponent([], [{'x': 1}], 'top'), (['r'], 1.5))
        self.assertEqual(calls, {'seg': ('bot', False), 'known': None})

    def test_none_when_no_pas_or_empty_record(self):   # Review Focus 2
        self.assertIsNone(wp.align_opponent([], [], 'top'))

    def test_none_when_segment_finds_no_pas(self):
        from unittest import mock
        called = []
        with mock.patch.object(wp.m, 'segment', lambda *a, **k: []), \
             mock.patch.object(wp.m, 'align', lambda *a, **k: called.append(1)), \
             mock.patch.object(wp.m, 'health', lambda rows: dict(cuts=[], starts_mid=False, ends_mid=False, freezes=[])), \
             mock.patch.object(wp.m, 'mask_long_freezes', lambda rows, hl: (rows, [])):
            self.assertIsNone(wp.align_opponent([], [{'x': 1}], 'top'))
        self.assertEqual(called, [])


Q1, Q2 = ('00000000-0000-0000-0000-0000000000a%d' % i for i in (1, 2))
OPP_RECORD = {
    'batters': [{'player_id': Q1, 'name': '상대하나', 'number': '10', 'batting_order': 1, 'batting_seq': 0},
                {'player_id': Q2, 'name': '상대둘', 'number': None, 'batting_order': 2, 'batting_seq': 0}],
    'plate_appearances': [
        {'pa_no': 1, 'player_id': Q1, 'inning': 1, 'inning_seq': 0, 'result': '4구', 'is_hit': False},
        {'pa_no': 2, 'player_id': Q2, 'inning': 1, 'inning_seq': 0, 'result': '유플', 'is_hit': False}]}
TASK_WITH_OPP = dict(TASK, record=dict(TASK['record'], opponent=OPP_RECORD))
OPP_REC = record_from_task(TASK_WITH_OPP, 'opponent')
ok_channel = lambda v: wp.ASSOCIATION_CHANNEL_ID  # noqa: E731


def quiet():
    """작업 로그(print)를 테스트 출력에 섞지 않는다. 받은 글은 .getvalue()로 본다"""
    return contextlib.redirect_stdout(io.StringIO())


def fake_analyze(video_id, rec, opp_rec=None):
    return dict(res=aligned(rec), cost=0.6, freezes=[], team_row='top')


def fake_analyze_with_opp(video_id, rec, opp_rec=None):
    return dict(fake_analyze(video_id, rec), opponent=dict(res=aligned(opp_rec), cost=2.4) if opp_rec else None)


class OpponentReport(unittest.TestCase):
    def test_record_from_task_opponent(self):
        task = dict(TASK, record=dict(TASK['record'], opponent=OPP_RECORD))
        rec = record_from_task(task, 'opponent')
        self.assertEqual([r['pa_no'] for r in rec], [1, 2])
        self.assertEqual(rec[0]['player_id'], OPP_RECORD['plate_appearances'][0]['player_id'])

    def test_no_opponent_in_old_server_task(self):
        self.assertEqual(record_from_task(TASK, 'opponent'), [])

    def test_opponent_batter_not_in_order_is_skipped(self):          # Review Focus 2
        bad = dict(OPP_RECORD, batters=[])
        with quiet():
            r = wp.analyze_task(dict(TASK, record=dict(TASK['record'], opponent=bad)), analyze_video=fake_analyze, channel_of=ok_channel)
        self.assertNotIn('opponent', r)

    def test_marks_from_pas_shape(self):
        marks = marks_from_pas(OPP_REC, aligned(OPP_REC), freezes=[])
        self.assertEqual(set(marks[0]), {'pa_no', 'player_id', 'inning', 'inning_seq', 'start_s', 'end_s', 'video_issue'})

    def test_report_carries_opponent_of_best_video(self):
        with quiet() as out: r = wp.analyze_task(TASK_WITH_OPP, analyze_video=fake_analyze_with_opp, channel_of=ok_channel)
        self.assertIn('[작업] AssocVid001 상대 비용/타석 1.20', out.getvalue())
        self.assertEqual(r['opponent']['align_cost_total'], 2.4)
        self.assertEqual(len(r['opponent']['marks']), 2)

    def test_opponent_failure_does_not_stop_report(self):
        # align_opponent가 RuntimeError를 던져도 analyze_video는 opponent=None으로 돌려주고 report에는 clips가 그대로 있다
        import tempfile
        from unittest import mock
        def boom(rows, opp_rec, team_row): raise RuntimeError('x')
        rec = record_from_task(TASK)
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, 'signals.json'), 'w') as f: json.dump({'rows': []}, f)
            with mock.patch.object(wp, 'video_dir', lambda vid: d), mock.patch.object(wp, 'known_sides', lambda: {}), \
                 mock.patch.object(wp, 'run_alignment', lambda rows, rec, known: ({'freezes': []}, (aligned(rec), 0.6, 'top'))), \
                 mock.patch.object(wp, 'align_opponent', boom), quiet() as out:
                self.assertIsNone(wp.analyze_video('AssocVid001', rec, OPP_REC)['opponent'])
                r = wp.analyze_task(TASK_WITH_OPP, channel_of=ok_channel)
        self.assertIn('[작업] 상대 타석 건너뜀: RuntimeError', out.getvalue())
        self.assertNotIn('opponent', r)
        self.assertEqual(r['clips'], report_from_pas('job-1', 'AssocVid001', rec, aligned(rec), 0.6, [], 'top')['clips'])

    def test_opponent_bad_shape_is_logged(self):
        def bad(video_id, rec, opp_rec=None): return dict(fake_analyze(video_id, rec), opponent=dict(res=[], cost='x'))
        with quiet() as out: r = wp.analyze_task(TASK_WITH_OPP, analyze_video=bad, channel_of=ok_channel)
        self.assertIn('[작업] 상대 타석 건너뜀: TypeError', out.getvalue())
        self.assertNotIn('opponent', r)

    def test_opponent_order_mismatch_is_dropped(self):
        # marks_from_pas가 ValueError(순서 다름)면 report에 opponent가 없다
        def swapped(video_id, rec, opp_rec=None):
            res = aligned(opp_rec); res[0], res[1] = res[1], res[0]
            return dict(fake_analyze(video_id, rec), opponent=dict(res=res, cost=2.4))
        with self.assertRaises(ValueError):
            marks_from_pas(OPP_REC, swapped('v', [], OPP_REC)['opponent']['res'], freezes=[])
        with quiet(): r = wp.analyze_task(TASK_WITH_OPP, analyze_video=swapped, channel_of=ok_channel)
        self.assertNotIn('opponent', r)
        self.assertEqual(len(r['clips']), 3)


MARK_TASK = {'job_id': 'job-9', 'game_id': 'g9', 'source_video_id': 'AssocVid001',
             'video_url': 'https://www.youtube.com/watch?v=AssocVid001', 'record': dict(TASK['record'], opponent=OPP_RECORD)}


class FakeMarkSite:
    """marks가 tasks를 차례로 주고 다 주면 None. marked는 answers를 차례로 돌려주거나 던진다(없으면 성공)"""
    def __init__(self, tasks, answers=(), distinct=True):
        self.tasks, self.answers, self.sent, self.skips = list(tasks), list(answers), [], []
        if distinct:   # 서버는 skip을 지키니 같은 작업을 두 번 주지 않는다. 같은 모양을 되풀이한 테스트 작업에 번호를 붙인다
            seen = {}
            for i, t in enumerate(self.tasks):
                n = seen[t['job_id']] = seen.get(t['job_id'], 0) + 1
                if n > 1: self.tasks[i] = dict(t, job_id=f"{t['job_id']}-{n}")

    def marks(self, skip=None):
        self.skips.append(skip)
        return {'task': self.tasks.pop(0) if self.tasks else None}

    def marked(self, job_id, source_video_id, opponent):
        self.sent.append(('marked', job_id, source_video_id, opponent))
        a = self.answers.pop(0) if self.answers else {'align_cost_per_pa': 1.2, 'marks': len(opponent['marks'])}
        if isinstance(a, BaseException): raise a
        return a


def av_none(video_id, rec, opp_rec=None):
    return dict(fake_analyze(video_id, rec), opponent=None)


class FillMarks(unittest.TestCase):
    """이미 올린 경기 채우기: 북마크가 덜 찬 끝난 작업을 받아 상대 타석만 맞춰 보낸다"""

    def setUp(self):
        import tempfile
        self.dir = tempfile.TemporaryDirectory()
        self.old_root, wp.ROOT = wp.ROOT, self.dir.name   # 신호 캐시 확인이 저장소에 out_ 폴더를 만들지 않게

    def tearDown(self):
        wp.ROOT = self.old_root; self.dir.cleanup()

    def test_reports_opponent_until_empty(self):
        fake, av = FakeMarkSite([MARK_TASK, MARK_TASK]), fake_analyze_with_opp
        with quiet() as out:
            self.assertEqual(wp.fill_marks(fake, analyze_video=av, channel_of=ok_channel), ['marks:ok', 'marks:ok'])
        self.assertEqual([c[0] for c in fake.sent], ['marked', 'marked'])
        self.assertEqual(fake.sent[0][1:3], (MARK_TASK['job_id'], MARK_TASK['source_video_id']))
        self.assertEqual(fake.sent[0][3]['align_cost_total'], 2.4)
        self.assertEqual(fake.sent[0][3]['marks'], marks_from_pas(OPP_REC, aligned(OPP_REC), freezes=[]))
        self.assertNotIn('상대하나', out.getvalue())                         # 로그에 선수 이름을 남기지 않는다

    def test_stops_at_max_tasks(self):                 # 서버가 같은 작업을 계속 줘도 한 실행에서 max_tasks까지만
        fake = FakeMarkSite([MARK_TASK] * 5)
        with quiet(): self.assertEqual(wp.fill_marks(fake, analyze_video=fake_analyze_with_opp, channel_of=ok_channel, max_tasks=3),
                                       ['marks:ok'] * 3)

    def test_none_when_opponent_not_aligned(self):     # analyze_video가 opponent=None → marked를 부르지 않는다
        fake = FakeMarkSite([MARK_TASK])
        with quiet(): self.assertEqual(wp.fill_marks(fake, analyze_video=av_none, channel_of=ok_channel), ['marks:none'])
        self.assertEqual(fake.sent, [])

    def test_none_when_marks_out_of_order(self):       # marks_from_pas가 ValueError(순서 다름) → 보내지 않는다
        def swapped(video_id, rec, opp_rec=None):
            res = aligned(opp_rec); res[0], res[1] = res[1], res[0]
            return dict(fake_analyze(video_id, rec), opponent=dict(res=res, cost=2.4))
        fake = FakeMarkSite([MARK_TASK])
        with quiet(): self.assertEqual(wp.fill_marks(fake, analyze_video=swapped, channel_of=ok_channel), ['marks:none'])
        self.assertEqual(fake.sent, [])

    def test_rejected_and_conflict_continue(self):     # RejectedError → 'marks:rejected', ConflictError → 'marks:none'
        fake = FakeMarkSite([MARK_TASK, MARK_TASK], answers=[RejectedError('x', ['bad_marks']), ConflictError('x')])
        with quiet(): self.assertEqual(wp.fill_marks(fake, analyze_video=fake_analyze_with_opp, channel_of=ok_channel),
                                       ['marks:rejected', 'marks:none'])
        self.assertEqual(len(fake.sent), 2)

    def test_skip_sends_seen_job_ids(self):            # 이번 실행에 받은 job_id를 skip으로 보낸다
        fake = FakeMarkSite([MARK_TASK, MARK_TASK, MARK_TASK])
        with quiet(): wp.fill_marks(fake, analyze_video=av_none, channel_of=ok_channel)
        self.assertEqual(fake.skips, [None, ['job-9'], ['job-9', 'job-9-2'], ['job-9', 'job-9-2', 'job-9-3']])

    def test_repeated_job_id_stops_loop(self):         # 옛 서버가 skip을 몰라 같은 작업을 또 주면 멈춘다
        fake = FakeMarkSite([MARK_TASK, MARK_TASK, MARK_TASK], distinct=False)
        with quiet(): self.assertEqual(wp.fill_marks(fake, analyze_video=fake_analyze_with_opp, channel_of=ok_channel), ['marks:ok'])
        self.assertEqual(len(fake.sent), 1)

    def test_analysis_error_moves_on(self):            # 작업을 실패로 바꾸지 않는다(서버가 횟수로 끝낸다)
        def boom(video_id, rec, opp_rec=None): raise wp.WorkerStop('x')
        fake = FakeMarkSite([MARK_TASK, MARK_TASK])
        with quiet(): self.assertEqual(wp.fill_marks(fake, analyze_video=boom, channel_of=ok_channel), ['marks:none', 'marks:none'])
        self.assertFalse(hasattr(fake, 'fail'))

    def test_old_server_is_ignored(self):              # Review Focus 3: client.marks()가 WorkerError(400) → []
        from clip_worker_client import WorkerError
        class OldServer:
            def marks(self): raise WorkerError('clip-worker marks HTTP 400 unknown op')
        old_server = OldServer()
        with quiet() as out: self.assertEqual(wp.fill_marks(old_server), [])
        self.assertLessEqual(len(out.getvalue().splitlines()), 1)

    def test_stops_on_bot_block_and_lid(self):         # rz.BotBlocked → ['stop:bot'](_note_block 호출), rz.LidClosed → ['stop:lid']
        from unittest import mock
        noted = []
        def blocked(video_id, rec, opp_rec=None): raise wp.rz.BotBlocked('영상 받기')
        def lid(video_id, rec, opp_rec=None): raise wp.rz.LidClosed()
        fake = FakeMarkSite([MARK_TASK, MARK_TASK])
        with mock.patch.object(wp, '_note_block', noted.append):
            self.assertEqual(wp.fill_marks(fake, analyze_video=blocked, channel_of=ok_channel), ['stop:bot'])
        self.assertEqual(len(noted), 1); self.assertEqual(len(fake.tasks), 1)     # 다음 작업을 받지 않는다
        self.assertEqual(wp.fill_marks(FakeMarkSite([MARK_TASK, MARK_TASK]), analyze_video=lid, channel_of=ok_channel), ['stop:lid'])
        def channel_blocked(v): raise wp.rz.BotBlocked('영상 정보 읽기')            # 채널 확인에서 막혀도 같다
        with mock.patch.object(wp, '_note_block', noted.append):
            self.assertEqual(wp.fill_marks(FakeMarkSite([MARK_TASK]), analyze_video=fake_analyze_with_opp, channel_of=channel_blocked),
                             ['stop:bot'])

    def test_stops_when_offline(self):                 # 끊김은 연결을 기다렸다가 안 되면 멈춘다(작업 실패 아님)
        def cut(video_id, rec, opp_rec=None): raise wp.rz.Transient()
        with quiet(): r = wp.fill_marks(FakeMarkSite([MARK_TASK, MARK_TASK]), analyze_video=cut, channel_of=ok_channel,
                                        check=lambda: False, sleep=lambda s: None)
        self.assertEqual(r, ['stop:offline'])

    def test_stops_on_battery(self):                   # 배터리로 돌면 분석과 같이 받지 않는다(사이트 ADR-0061)
        from unittest import mock
        fake = FakeMarkSite([MARK_TASK])
        with mock.patch.object(wp, 'can_analyze', lambda: False):
            self.assertEqual(wp.fill_marks(fake, analyze_video=fake_analyze_with_opp, channel_of=ok_channel), [])
        self.assertEqual(len(fake.tasks), 1)

    def test_channel_must_be_association(self):        # channel_of가 다른 채널 → 'marks:none', analyze_video를 부르지 않는다
        called = []
        def av(video_id, rec, opp_rec=None): called.append(video_id)
        fake = FakeMarkSite([MARK_TASK])
        with quiet(): self.assertEqual(wp.fill_marks(fake, analyze_video=av, channel_of=lambda v: 'UCsomebodyelse0000000000'), ['marks:none'])
        self.assertEqual((called, fake.sent), ([], []))
        self.assertFalse(os.path.exists(os.path.join(wp.ROOT, 'out_AssocVid001')))   # 받지 않을 영상의 폴더를 만들지 않는다

    def test_cached_video_skips_channel_request(self):  # 신호 캐시가 있으면 받을 것이 없어 채널을 묻지 않는다(유튜브 요청 0)
        cached = os.path.join(wp.ROOT, 'out_AssocVid001'); os.makedirs(cached)
        open(os.path.join(cached, 'signals.json'), 'w').close()
        def no_channel(v): self.fail('캐시가 있는 영상은 채널을 묻지 않는다')
        fake = FakeMarkSite([MARK_TASK])
        with quiet(): self.assertEqual(wp.fill_marks(fake, analyze_video=fake_analyze_with_opp, channel_of=no_channel), ['marks:ok'])
        self.assertEqual(len(fake.sent), 1)

    def test_pause_only_after_download(self):          # signals.json 캐시가 있으면 pause를 부르지 않는다
        log = []
        cached = os.path.join(wp.ROOT, 'out_CachedVid01'); os.makedirs(cached)
        open(os.path.join(cached, 'signals.json'), 'w').close()
        tasks = [dict(MARK_TASK, source_video_id='FreshVid001'), dict(MARK_TASK, source_video_id='CachedVid01')]
        def av(video_id, rec, opp_rec=None): log.append(video_id); return fake_analyze_with_opp(video_id, rec, opp_rec)
        with quiet(): wp.fill_marks(FakeMarkSite(tasks), analyze_video=av, channel_of=ok_channel, pause=lambda: log.append('pause'))
        self.assertEqual(log, ['FreshVid001', 'pause', 'CachedVid01'])


class FakeServer(http.server.BaseHTTPRequestHandler):
    status, body, seen = 200, {}, []

    def do_POST(self):
        n = int(self.headers['content-length'])
        FakeServer.seen.append(({k.lower(): v for k, v in self.headers.items()}, json.loads(self.rfile.read(n))))
        data = json.dumps(FakeServer.body).encode()
        self.send_response(FakeServer.status); self.send_header('content-type', 'application/json'); self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a): pass


class Client(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = http.server.HTTPServer(('127.0.0.1', 0), FakeServer)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.client = WorkerClient(f'http://127.0.0.1:{cls.httpd.server_port}/clip-worker', 'secret-token')

    @classmethod
    def tearDownClass(cls): cls.httpd.shutdown()

    def answer(self, status, body):
        FakeServer.status, FakeServer.body, FakeServer.seen = status, body, []

    def test_headers_and_contract(self):
        self.answer(200, {'task': None, 'server_time': 'x'})
        self.assertIsNone(self.client.claim(youtube_ready=False)['task'])
        headers, body = FakeServer.seen[0]
        self.assertEqual(headers.get('x-clip-token'), 'secret-token')
        self.assertEqual(body, {'contract': 1, 'op': 'claim', 'youtube_ready': False, 'analyze': True})
        self.client.claim(youtube_ready=True, analyze=False)              # 배터리로 돌 때(사이트 ADR-0061)
        self.assertEqual(FakeServer.seen[1][1], {'contract': 1, 'op': 'claim', 'youtube_ready': True, 'analyze': False})

    def test_marks_and_marked_bodies(self):
        self.answer(200, {'task': None})
        self.assertIsNone(self.client.marks()['task'])
        self.assertEqual(FakeServer.seen[0][1], {'contract': 1, 'op': 'marks'})
        self.answer(200, {'align_cost_per_pa': 1.2, 'marks': 1})
        opp = {'align_cost_total': 2.4, 'marks': [{'pa_no': 1}]}
        self.assertEqual(self.client.marked('job-9', 'AssocVid001', opp)['marks'], 1)
        self.assertEqual(FakeServer.seen[0][1], {'contract': 1, 'op': 'marked', 'job_id': 'job-9',
                                                 'source_video_id': 'AssocVid001', 'opponent': opp})

    def test_errors(self):
        for status, body, exc in [(401, {'error': 'unauthorized'}, AuthError), (426, {'error': 'contract', 'expected': 2}, ContractError),
                                  (409, {'error': 'conflict', 'detail': 'x'}, ConflictError), (500, {}, ServerError)]:
            self.answer(status, body)
            with self.assertRaises(exc):
                self.client.hello('0.1.0', youtube_ready=False)
        self.answer(422, {'error': 'rejected', 'reasons': ['video_not_in_game']})
        with self.assertRaises(RejectedError) as e:
            self.client.report({'op': 'report', 'contract': 1, 'job_id': 'j'})
        self.assertEqual(e.exception.reasons, ['video_not_in_game'])

    def test_token_not_in_error_text(self):
        self.answer(401, {'error': 'unauthorized'})
        with self.assertRaises(AuthError) as e:
            self.client.hello('0.1.0', youtube_ready=False)
        self.assertNotIn('secret-token', str(e.exception))
        self.assertNotIn('secret-token', repr(self.client))


class Worker(unittest.TestCase):
    def test_one_tick_reports_analysis(self):
        sent = []

        class Fake:
            def claim(self, youtube_ready, analyze=True): return {'task': TASK}
            def report(self, body): sent.append(('report', body)); return {'status': 'uploading'}
            def fail(self, job_id, stage, message): sent.append(('fail', job_id, stage, message)); return {}

        rep = {'op': 'report', 'contract': 1, 'job_id': 'job-1'}
        out = wp.tick(Fake(), analyze=lambda task: rep)
        self.assertEqual(out, 'report:uploading')
        self.assertEqual(sent, [('report', rep)])

    def test_analysis_error_is_reported_as_fail(self):
        sent = []

        class Fake:
            def claim(self, youtube_ready, analyze=True): return {'task': TASK}
            def fail(self, job_id, stage, message): sent.append((job_id, stage, message)); return {}

        def boom(task): raise wp.ChannelNotAllowed('UCx')
        self.assertEqual(wp.tick(Fake(), analyze=boom), 'fail')
        self.assertEqual(sent, [('job-1', 'analyze', 'channel_not_allowed')])

    def test_run_all_until_idle(self):
        """단발 실행: 남은 작업을 모두 처리하고 idle이면 끝낸다"""
        queue = [TASK, TASK, None]

        class Fake:
            def claim(self, youtube_ready, analyze=True): return {'task': queue.pop(0)}
            def report(self, body): return {'status': 'uploading'}

        out = wp.run_all(Fake(), analyze=lambda t: {'op': 'report'})
        self.assertEqual(out, ['report:uploading', 'report:uploading'])
        self.assertEqual(queue, [])

    def test_run_all_stops_at_limit(self):
        class Fake:
            def claim(self, youtube_ready, analyze=True): return {'task': TASK}
            def report(self, body): return {'status': 'review'}

        self.assertEqual(len(wp.run_all(Fake(), analyze=lambda t: {}, max_tasks=3)), 3)

    def test_run_all_stops_on_skip(self):
        """C1에서는 analyze 말고 다른 작업이 오면(그럴 일은 없지만) 같은 작업을 계속 받지 않게 멈춘다"""
        class Fake:
            def claim(self, youtube_ready, analyze=True): return {'task': {'kind': 'upload', 'job_id': 'j'}}

        self.assertEqual(wp.run_all(Fake(), analyze=lambda t: {}), ['skip:upload'])

    def test_upload_and_takedown_wait_for_c2(self):
        class Fake:
            def claim(self, youtube_ready, analyze=True):
                assert youtube_ready is False          # C1에는 업로드가 없어 analyze만 받는다
                return {'task': None}
        self.assertEqual(wp.tick(Fake(), analyze=lambda t: None), 'idle')


G_A = {'game_id': 'game-a', 'date': '2026-07-04', 'squad_code': 'A', 'opponent': '롯데면세점', 'status': 'final',
       'has_association_video': True, 'clip_count': 0, 'job_status': None}
G_B = dict(G_A, game_id='game-b', squad_code='B', opponent='양화진')


class FakeRequestSite:
    def __init__(self, games):
        self._games, self.requested = games, []

    def games(self, date): return {'games': self._games}

    def request(self, game_id):
        self.requested.append(game_id)
        return {'job_id': 'job-9', 'game': next(g for g in self._games if g['game_id'] == game_id)}


class RequestGame(unittest.TestCase):
    """작업기 한 명령 (사이트 ADR-0055): 경기를 찾고 owner 동의를 받은 뒤에만 작업을 만든다"""

    def run_req(self, games, answer='y', **kw):
        site, asked = FakeRequestSite(games), []
        out = wp.request_game(site, '2026-07-04', ask=lambda q: asked.append(q) or answer, **kw)
        return out, site, asked

    def test_consent_yes_requests_job(self):
        out, site, asked = self.run_req([G_A])
        self.assertEqual(out, 'requested')
        self.assertEqual(site.requested, ['game-a'])
        self.assertIn('일부공개', asked[0])
        self.assertIn('롯데면세점', asked[0])

    def test_no_consent_no_request(self):
        for answer in ('', 'n', 'yes', 'Y '):
            out, site, _ = self.run_req([G_A], answer=answer)
            self.assertEqual((out, site.requested), ('declined', []), answer)

    def test_yes_flag_skips_prompt(self):
        out, site, asked = self.run_req([G_A], assume_yes=True)
        self.assertEqual((out, site.requested, asked), ('requested', ['game-a'], []))

    def test_two_games_need_squad(self):
        out, site, asked = self.run_req([G_A, G_B])
        self.assertEqual((out, site.requested, asked), ('choose', [], []))
        out, site, _ = self.run_req([G_A, G_B], squad='B')
        self.assertEqual((out, site.requested), ('requested', ['game-b']))

    def test_no_game_or_wrong_squad(self):
        self.assertEqual(self.run_req([])[0], 'no_game')
        self.assertEqual(self.run_req([G_A], squad='B')[0], 'no_game')

    def test_existing_clips_or_no_video_do_not_request(self):
        out, site, _ = self.run_req([dict(G_A, clip_count=28)])
        self.assertEqual((out, site.requested), ('has_clips', []))
        out, site, _ = self.run_req([dict(G_A, has_association_video=False)])
        self.assertEqual((out, site.requested), ('no_video', []))

    def test_active_job_continues_without_new_request(self):
        for st in ('queued', 'analyzing', 'uploading', 'review'):
            out, site, asked = self.run_req([dict(G_A, job_status=st)])
            self.assertEqual((out, site.requested, asked), ('in_progress', [], []), st)


class FakePendingSite:
    def __init__(self, games):
        self.games, self.requested, self.since = games, [], None

    def pending(self, since):
        self.since = since; return {'games': self.games}

    def request(self, game_id):
        if game_id == 'game-clash': raise ConflictError('clip-worker request HTTP 409 has_clips')
        self.requested.append(game_id); return {'job_id': 'job-' + game_id}


class Watch(unittest.TestCase):
    """확인 모드 (사이트 ADR-0057): 창에서 올리기를 누른 경기만 작업을 만들고, 영상 없는 경기는 5번까지만 확인한다"""
    NOW = __import__('datetime').datetime(2026, 12, 31, 16, 0, tzinfo=__import__('datetime').timezone.utc)  # KST 2027-01-01 01:00

    def setUp(self):
        import tempfile
        self.dir = tempfile.TemporaryDirectory(); self.state = os.path.join(self.dir.name, 'watch.json')

    def tearDown(self): self.dir.cleanup()

    def run_check(self, games, agree=True):
        site, asked, notes = FakePendingSite(games), [], []
        made = watch.check(site, self.state, ask=lambda t: asked.append(t) or agree, notify=notes.append,
                           now=self.NOW, say=lambda s: None)
        return made, site, asked, notes

    def test_since_is_jan_first_kst(self):
        _, site, _, _ = self.run_check([])
        self.assertEqual(site.since, '2027-01-01')

    def test_agree_requests_every_ready_game(self):
        made, site, asked, _ = self.run_check([G_A, G_B])
        self.assertEqual(site.requested, ['game-a', 'game-b'])
        self.assertEqual([g['game_id'] for g in made], ['game-a', 'game-b'])
        self.assertIn('일부공개', asked[0]); self.assertIn('롯데면세점', asked[0]); self.assertIn('2개', asked[0])

    def test_no_consent_no_request_and_asks_again(self):
        made, site, asked, _ = self.run_check([G_A], agree=False)
        self.assertEqual((made, site.requested, len(asked)), ([], [], 1))
        made, site, asked, _ = self.run_check([G_A], agree=False)
        self.assertEqual((site.requested, len(asked)), ([], 1))   # 다음 확인 때 다시 묻는다

    def test_nothing_ready_no_dialog(self):
        _, site, asked, _ = self.run_check([dict(G_A, has_association_video=False)])
        self.assertEqual((site.requested, asked), ([], []))

    def test_no_video_checked_five_times_then_notified_once(self):
        g = dict(G_A, has_association_video=False)
        notes = []
        for _ in range(4): notes += self.run_check([g])[3]
        self.assertEqual(notes, [])
        notes += self.run_check([g])[3]
        self.assertEqual(len(notes), 1); self.assertIn('롯데면세점', notes[0])
        for _ in range(3): notes += self.run_check([g])[3]
        self.assertEqual(len(notes), 1)                           # 5번째 뒤로는 더 확인하지 않는다
        _, site, asked, _ = self.run_check([dict(g, has_association_video=True)])
        self.assertEqual((site.requested, asked), ([], []))       # 확인을 끝낸 경기는 묻지 않는다(--game으로 만든다)

    def test_games_leaving_pending_are_forgotten(self):
        g = dict(G_A, has_association_video=False)
        for _ in range(4): self.run_check([g])
        self.run_check([])                                       # 작업이 생겨 목록에서 빠짐
        notes = []
        for _ in range(4): notes += self.run_check([g])[3]
        self.assertEqual(notes, [])                               # 횟수를 처음부터 센다

    def test_conflict_skips_that_game_only(self):
        made, site, _, _ = self.run_check([dict(G_A, game_id='game-clash'), G_B])
        self.assertEqual((site.requested, [g['game_id'] for g in made]), (['game-b'], ['game-b']))

    def test_dialog_text_lists_at_most_eight(self):
        games = [dict(G_A, game_id=f'g{i}', date=f'2026-07-{i + 1:02d}') for i in range(11)]
        text = watch.dialog_text(games)
        self.assertIn('11개', text); self.assertIn('외 3경기', text); self.assertNotIn('2026-07-09', text)

    def test_dialog_answer(self):
        self.assertTrue(watch.dialog_agreed(0, 'button returned:올리기, gave up:false\n'))
        self.assertFalse(watch.dialog_agreed(0, 'button returned:, gave up:true\n'))   # 1시간 무응답
        self.assertFalse(watch.dialog_agreed(1, ''))                                      # 나중에(취소)·창 실패

    def test_battery(self):
        on_batt = "Now drawing from 'Battery Power'\n -InternalBattery-0 (id=1)\t%d%%; discharging; 2:00 remaining"
        self.assertTrue(watch.parse_battery_low(on_batt % 19))
        self.assertFalse(watch.parse_battery_low(on_batt % 20))
        self.assertFalse(watch.parse_battery_low("Now drawing from 'AC Power'\n -InternalBattery-0\t5%; charging"))
        self.assertFalse(watch.parse_battery_low(''))

    def test_on_battery(self):
        self.assertTrue(watch.parse_on_battery("Now drawing from 'Battery Power'\n -InternalBattery-0\t85%; discharging"))
        self.assertFalse(watch.parse_on_battery("Now drawing from 'AC Power'\n -InternalBattery-0\t85%; charged"))
        self.assertFalse(watch.parse_on_battery(''))                       # 배터리가 없는 맥·읽기 실패

    def test_lid(self):
        closed = '      "AppleClamshellCausesSleep" = Yes\n      "AppleClamshellState" = Yes\n'
        self.assertTrue(watch.parse_lid_closed(closed))
        self.assertFalse(watch.parse_lid_closed(closed.replace('State" = Yes', 'State" = No')))
        self.assertFalse(watch.parse_lid_closed(closed.replace('Sleep" = Yes', 'Sleep" = No')))   # 바깥 화면을 물려 덮개를 닫아도 안 자는 맥
        self.assertFalse(watch.parse_lid_closed(''))                                              # 덮개가 없는 맥·읽기 실패

    def test_dark_wake(self):
        """덮개가 닫혀 잠든 맥은 화면 없이 잠깐씩 깨어난다(pmset 기록의 DarkWake). 그 틈의 기능 목록에는 Graphics가 없다"""
        self.assertTrue(watch.parse_dark_wake('Current System Capabilities are: CPU Network \nCurrent Power State: 4\n'))
        self.assertFalse(watch.parse_dark_wake('Current System Capabilities are: CPU Graphics Audio Network \nCurrent Power State: 4\n'))
        self.assertFalse(watch.parse_dark_wake(''))                       # 읽기 실패

    def test_dark_wake_counts_as_closed_lid(self):
        """12/7 밤: 덮개를 닫은 뒤 DarkWake 틈에 돈 확인이 덮개 검사를 그냥 지나갔다. 화면 없이 깨어났으면 닫힌 것으로 본다"""
        from unittest import mock
        outs = {'ioreg': '"AppleClamshellCausesSleep" = Yes\n"AppleClamshellState" = No\n',
                'pmset': 'Current System Capabilities are: CPU Network \n'}
        with mock.patch.object(watch, '_read', lambda cmd: outs[cmd[0]]):
            self.assertTrue(watch.lid_closed())
            self.assertEqual(watch.wake_note(), '덮개 No · CPU Network')
            outs['pmset'] = 'Current System Capabilities are: CPU Graphics Audio Network \n'
            self.assertFalse(watch.lid_closed())
            self.assertEqual(watch.wake_note(), '덮개 No · CPU Graphics Audio Network')
            outs['ioreg'] = outs['pmset'] = ''
            self.assertFalse(watch.lid_closed())
            self.assertEqual(watch.wake_note(), '덮개 ? · ?')


class AnalyzeOnPower(unittest.TestCase):
    """배터리로 돌 때는 분석을 받지 않는다(사이트 ADR-0061). 물어볼 때마다 전원을 본다"""

    def asked(self, can):
        seen = []
        class Site:
            def claim(self, youtube_ready, analyze=True): seen.append(analyze); return {'task': None}
        from unittest import mock
        with mock.patch.object(wp, 'can_analyze', can):
            self.assertEqual(wp.tick(Site()), 'idle')
        return seen

    def test_claim_asks_with_power(self):
        self.assertEqual(self.asked(lambda: False), [False])
        self.assertEqual(self.asked(lambda: True), [True])

    def test_default_analyzes(self):                                     # 손으로 돌릴 때·테스트
        self.assertTrue(wp.can_analyze())


class MediaCleanup(unittest.TestCase):
    """원본 정리: 작업기가 만든 폴더(표식)에서만, 작업이 끝났거나 오래된 영상만 지운다. signals.json은 남긴다"""

    def setUp(self):
        import tempfile
        self.dir = tempfile.TemporaryDirectory()
        self.old_root, wp.ROOT = wp.ROOT, self.dir.name

    def tearDown(self):
        wp.ROOT = self.old_root; self.dir.cleanup()

    def make(self, vid, owned=True, files=('analysis_360p.mp4', 'source_720p.mp4', 'signals.json',
                                           'clips/job-abcd_pa001.mp4', 'clips/other-jo_pa001.mp4')):
        out = wp.video_dir(vid) if owned else os.path.join(self.dir.name, f'out_{vid}')
        os.makedirs(os.path.join(out, 'clips'), exist_ok=True)
        for f in files:
            with open(os.path.join(out, f), 'w') as fh: fh.write('x' * 10)
        return out

    def left(self, out):
        return sorted(os.path.relpath(os.path.join(d, f), out) for d, _, fs in os.walk(out) for f in fs)

    def test_release_after_all_uploaded(self):
        out = self.make('VidOwned001')
        freed = wp.release_media({'job_id': 'job-abcd-1234', 'items': [{'source_video_id': 'VidOwned001'}]})
        self.assertEqual(freed, 30)
        self.assertEqual(self.left(out), ['.worker', 'clips/other-jo_pa001.mp4', 'signals.json'])

    def test_unowned_dir_untouched(self):
        out = self.make('VidHandMade', owned=False)
        before = self.left(out)
        self.assertEqual(wp.release_media({'job_id': 'job-abcd', 'items': [{'source_video_id': 'VidHandMade'}]}), 0)
        self.assertEqual(wp.sweep_media(days=0, now=lambda: 4e9), 0)
        self.assertEqual(self.left(out), before)

    def test_sweep_only_old_media(self):
        out = self.make('VidOwned002')
        old = __import__('time').time() - 15 * 86400
        os.utime(os.path.join(out, 'source_720p.mp4'), (old, old))
        os.utime(os.path.join(out, 'signals.json'), (old, old))
        self.assertEqual(wp.sweep_media(), 10)
        self.assertNotIn('source_720p.mp4', self.left(out))
        self.assertIn('analysis_360p.mp4', self.left(out)); self.assertIn('signals.json', self.left(out))

    def test_analysis_video_dropped_after_signals_and_not_redownloaded(self):
        calls = []
        def fake_download(url, out, need_src=True):
            calls.append(url); a = os.path.join(out, 'analysis_360p.mp4'); open(a, 'w').close(); return a, None
        old = (m.download, m.analyze, wp.run_alignment, wp.known_sides)
        heard = []
        m.download, m.analyze = fake_download, lambda a, on_progress=None: heard.append(on_progress) or {'rows': []}
        wp.run_alignment, wp.known_sides = (lambda rows, rec, known: ({'freezes': []}, ('res', 1.0, 'top'))), (lambda: {})
        try:
            wp.analyze_video('VidNew00001', [])
            out = os.path.join(self.dir.name, 'out_VidNew00001')
            self.assertEqual(self.left(out), ['.worker', 'signals.json'])
            self.assertEqual(heard, [wp.progress.step])              # 분석 진행을 상태 창에 알린다
            wp.analyze_video('VidNew00001', [])                     # 신호 캐시가 있으면 다시 받지 않는다
            self.assertEqual(len(calls), 1)
        finally:
            m.download, m.analyze, wp.run_alignment, wp.known_sides = old

    def test_channel_asked_once_per_video(self):
        from unittest import mock
        calls = []
        class Done:
            stdout = wp.ASSOCIATION_CHANNEL_ID + '\n'
        def run(cmd, **k): calls.append(cmd[-1]); return Done()
        wp._channels.clear()
        try:
            with mock.patch.object(wp.subprocess, 'run', run):
                for _ in range(27): self.assertEqual(wp.channel_of('VidNew00001'), wp.ASSOCIATION_CHANNEL_ID)   # 클립마다 불러도
                wp.channel_of('VidNew00002')
            self.assertEqual([c[-11:] for c in calls], ['VidNew00001', 'VidNew00002'])                          # 영상마다 한 번만 묻는다
            Done.stdout = ''
            with mock.patch.object(wp.subprocess, 'run', run):
                wp.channel_of('VidNew00003'); wp.channel_of('VidNew00003')
            self.assertEqual(len(calls), 4)                                                                     # 답을 못 받았으면 기억하지 않는다
        finally: wp._channels.clear()

    def test_upload_task_releases_only_when_job_done(self):
        out = self.make('VidOwned003')
        task = {'kind': 'upload', 'job_id': 'job-abcd', 'items': [{'source_video_id': 'VidOwned003'}]}
        class YT:
            def __init__(self, r): self.r = r
            def upload(self, t): return self.r
        self.assertEqual(wp._youtube_task(YT('upload:9/28'), task), 'upload:9/28')
        self.assertIn('source_720p.mp4', self.left(out))
        self.assertEqual(wp._youtube_task(YT('stop:quota'), task), 'stop:quota')
        self.assertIn('source_720p.mp4', self.left(out))
        self.assertEqual(wp._youtube_task(YT('upload:28/28'), task), 'upload:28/28')
        self.assertNotIn('source_720p.mp4', self.left(out))


if __name__ == '__main__':
    unittest.main(verbosity=1)
