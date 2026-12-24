"""타석 나누기(segment) 단위 테스트 — 점수판 신호를 직접 만들어서.

cd tests && python test_segment.py
"""
import contextlib, io, os, sys, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src'))
import metros_clipper as m  # noqa: E402
import common  # noqa: E402

DT = m.STEP_SEC


def half_rows(t0, lit, pas=3, col=None):
    """반 이닝: 타석마다 40초(타자 서 있음, 10초·20초에 투구, 35초에 아웃). lit은 'top'·'bot'·None(표시등 꺼짐), col은 타자 상의 색"""
    rows, outs = [], 0
    for _ in range(pas):
        for k in range(int(40 / DT)):
            s = k * DT
            if s >= 35: outs_now, B, S = outs + 1, 0, 0
            else: outs_now, B, S = outs, int(s >= 10), int(s >= 20)
            rows.append(dict(t=round(t0 + len(rows) * DT, 2), top=int(lit == 'top'), bot=int(lit == 'bot'),
                             B=B, S=S, O=min(outs_now, 2), fd=-1, td=-1, batter=1, side='R', col=col))
        outs += 1
    return rows


def game(*halves, lead=0):
    """lead초 동안 아무 일 없는 장면(표시등 꺼짐) 뒤에 반 이닝들"""
    rows = [dict(t=round(k * DT, 2), top=0, bot=0, B=0, S=0, O=0, fd=-1, td=-1, batter=0, side='', col=None)
            for k in range(int(lead / DT))]
    for lit in halves: rows += half_rows(len(rows) * DT, lit)
    return rows


def innings(pas, half):
    return [p['inning'] for p in pas if p['half'] == half]


class FirstHalfUnlit(unittest.TestCase):
    def test_lit_game_counts_innings(self):
        pas = m.segment(game('top', 'bot', 'top', 'bot'), 'top')
        self.assertEqual(innings(pas, 'top'), [1, 1, 1, 2, 2, 2])

    def test_unlit_first_half_is_the_other_side_of_the_first_lit_half(self):
        """2/21 MBC청룡전: 1회초에 초 표시등이 안 켜져 우리 1회 타석을 놓치고 이닝이 하나씩 밀렸다"""
        pas = m.segment(game(None, 'bot', 'top', 'bot'), 'top')
        self.assertEqual(innings(pas, 'top'), [1, 1, 1, 2, 2, 2])
        self.assertNotIn(None, [p['half'] for p in pas])

    def test_short_blink_inside_the_unlit_half_is_not_the_first_half(self):
        """2/21은 꺼진 1회초 중간에 초 표시등이 10초 켜졌다가 말로 넘어갔다"""
        rows = game(None, 'bot', 'top', 'bot')
        for r in rows[100:121]: r['top'] = 1
        pas = m.segment(rows, 'top')
        self.assertEqual(innings(pas, 'top'), [1, 1, 1, 2, 2, 2])

    def test_unlit_first_half_when_we_bat_second(self):
        pas = m.segment(game(None, 'bot', 'top', 'bot'), 'bot')
        self.assertEqual(innings(pas, 'bot'), [1, 1, 1, 2, 2, 2])

    def test_quiet_unlit_lead_adds_no_at_bats(self):
        lit = m.segment(game('top', 'bot'), 'top')
        led = m.segment(game('top', 'bot', lead=120), 'top')
        self.assertEqual(len(led), len(lit))
        self.assertEqual(innings(led, 'top'), [1, 1, 1])


OURS, THEIRS = [80.0, 0.0, 0.0], [30.0, 0.0, 0.0]   # 상의 색(Lab): 우리(bot)·상대(top)


class ForeignHalf(unittest.TestCase):
    """bot 줄 2회가 다른 색 상의로 찍힌 경기. 1·3회와 top 줄은 한 가지 색"""
    def rows(self):
        rows = []
        def add(lit, pas=3, col=None, idle=0):
            # idle초 동안 표시등만 켜진 빈 장면(타자 없음): 짧은 반 이닝이 '공수 잘못 넘김 되돌리기'로 합쳐지지 않게 90초를 넘긴다
            rows.extend(dict(t=round(len(rows) * DT, 2), top=int(lit == 'top'), bot=int(lit == 'bot'), B=0, S=0, O=0,
                             fd=-1, td=-1, batter=0, side='', col=None) for _ in range(int(idle / DT)))
            rows.extend(half_rows(len(rows) * DT, lit, pas, col))
        add('top', col=THEIRS); add('bot', col=OURS)
        add('top', pas=1, col=THEIRS, idle=60)          # 2회 직전 top 공격은 1아웃에서 넘긴다
        add('bot', col=THEIRS)                           # bot 2회: 상대 색 상의
        add('top', col=THEIRS); add('bot', col=OURS)
        return rows

    def test_default_drops_foreign_half(self):
        with contextlib.redirect_stdout(io.StringIO()):   # 제외한 반 이닝 시각 안내는 테스트 출력에 섞지 않는다
            pas = m.segment(self.rows(), 'bot')
        self.assertEqual(sorted(set(innings(pas, 'bot'))), [1, 2])          # 2회가 빠져 3회가 2회로 당겨진다

    def test_drop_foreign_false_keeps_half(self):
        pas = m.segment(self.rows(), 'bot', drop_foreign=False)
        self.assertEqual(sorted(set(innings(pas, 'bot'))), [1, 2, 3])
        self.assertFalse(any(p.get('foreign') for p in pas))


class ForeignHalfRealSignals(unittest.TestCase):
    """2026-05-30 경기 신호(tests/fixtures/WlNL0UbE0k4.signals.json.gz): 규칙이 진짜 반 이닝 하나를 버렸던 경기"""
    def test_one_row_keeps_one_more_half(self):
        rows = common.load_rows('WlNL0UbE0k4')
        hl = m.health(rows); cuts = [c['t'] for c in hl['cuts']]
        rows, extra = m.mask_long_freezes(rows, hl); cuts = sorted(cuts + extra)
        n = lambda tr, d: len({p['inning'] for p in m.segment(rows, tr, cuts, hl['starts_mid'], hl['ends_mid'], drop_foreign=d)})
        with contextlib.redirect_stdout(io.StringIO()):
            diff = [n(tr, False) - n(tr, True) for tr in ('top', 'bot')]
        self.assertEqual(sorted(diff), [0, 1])


class WrongSwitch(unittest.TestCase):
    """2026-06-06 한강자이언츠전 1회말: 기록원이 두 번째 아웃에서 공격 표시를 넘기고(아웃 램프가 0으로 지워짐)
    10초 뒤 아웃 2개를 다시 켰지만 표시는 되돌리지 않았다. 남은 타석이 상대 2회로 넘어가 1회 타석이 모두 밀렸다"""
    def rows(self, relit=2):
        """top 1회 → bot 1회(1아웃 뒤 두 번째 아웃에 top으로 잘못 넘김, relit개를 9초 뒤 다시 켬, 타석 둘 더) → top 2회 → bot 2회"""
        rows = half_rows(0, 'top') + half_rows(120, 'bot', pas=2)
        rows = rows[:next(i for i, r in enumerate(rows) if r['t'] > 160 and r['O'] == 2)]   # 두 번째 아웃 직전까지
        for q in range(int(15 / DT)):   # 표시를 넘기며 아웃이 지워지고, 9초 뒤 아웃만 다시 켠다
            rows.append(dict(t=round(len(rows) * DT, 2), top=1, bot=0, B=0, S=0, O=0 if q * DT < 9 else relit,
                             fd=-1, td=-1, batter=0, side='', col=None))
        for reset in (False, True):     # 볼넷 하나(카운트만 지워짐), 세 번째 아웃 하나(아웃 램프가 0으로)
            for q in range(int(40 / DT)):
                s = q * DT
                rows.append(dict(t=round(len(rows) * DT, 2), top=1, bot=0, B=int(10 <= s < 35), S=int(20 <= s < 35),
                                 O=0 if reset and s >= 35 else relit, fd=-1, td=-1, batter=1, side='R', col=None))
        for lit in ('top', 'bot'): rows += half_rows(len(rows) * DT, lit)
        return rows

    def test_switch_with_outs_relit_stays_with_the_same_side(self):
        rows = self.rows()
        self.assertEqual(innings(m.segment(rows, 'bot'), 'bot'), [1, 1, 1, 1, 2, 2, 2])
        self.assertEqual(innings(m.segment(rows, 'top'), 'top'), [1, 1, 1, 2, 2, 2])

    def test_out_at_the_wrong_switch_still_ends_the_at_bat_with_an_out(self):
        first = [p['result'] for p in m.segment(self.rows(), 'bot') if p['inning'] == 1]
        self.assertEqual(first, ['아웃', '아웃', '카운트리셋', '이닝교대'])

    def test_one_quick_out_after_a_switch_is_a_real_half(self):
        """아웃 하나는 상대 첫 타자가 바로 아웃된 것일 수 있어 건드리지 않는다"""
        pas = m.segment(self.rows(relit=1), 'bot')
        self.assertEqual(innings(pas, 'bot')[:3], [1, 1, 2])


class WrongSwitchRealSignals(unittest.TestCase):
    """2026-06-06 신호(PuWKBvUbH34): 1회말은 3371초가 아니라 3718초에 끝난다. 등번호 50·좌타 두 명으로 확인했다"""
    def test_first_half_runs_to_the_real_third_out(self):
        rows = common.load_rows('PuWKBvUbH34')
        with contextlib.redirect_stdout(io.StringIO()):
            ours, theirs = m.segment(rows, 'bot'), m.segment(rows, 'top')
        first = [p for p in ours if p['inning'] == 1 and p['pitches']]
        self.assertEqual(len(first), 11)                      # 기록 1회 11타석
        self.assertAlmostEqual(first[-1]['end'], 3723, delta=15)
        second = [p for p in theirs if p['inning'] == 2]
        self.assertGreater(second[0]['start'], 3718)


if __name__ == '__main__':
    unittest.main()
