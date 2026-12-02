"""타석 나누기(segment) 단위 테스트 — 점수판 신호를 직접 만들어서.

cd tests && python test_segment.py
"""
import os, sys, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src'))
import metros_clipper as m  # noqa: E402

DT = m.STEP_SEC


def half_rows(t0, lit, pas=3):
    """반 이닝: 타석마다 40초(타자 서 있음, 10초·20초에 투구, 35초에 아웃). lit은 'top'·'bot'·None(표시등 꺼짐)"""
    rows, outs = [], 0
    for _ in range(pas):
        for k in range(int(40 / DT)):
            s = k * DT
            if s >= 35: outs_now, B, S = outs + 1, 0, 0
            else: outs_now, B, S = outs, int(s >= 10), int(s >= 20)
            rows.append(dict(t=round(t0 + len(rows) * DT, 2), top=int(lit == 'top'), bot=int(lit == 'bot'),
                             B=B, S=S, O=min(outs_now, 2), fd=-1, td=-1, batter=1, side='R', col=None))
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


if __name__ == '__main__':
    unittest.main()
