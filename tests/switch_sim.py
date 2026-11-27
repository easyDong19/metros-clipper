"""스위치히터 시뮬레이션: 선수의 좌/우를 일부러 뒤집어서 정렬이 바뀌는지 본다.
top2 = 경기마다 타석 많은 2명 반대로(현실적), all = 팀 전원 반대로(극단)"""
import collections
from common import GAMES, label, load_rows, load_record, known_sides, run


def flip(rows, res, names):
    iv = [(p['start'], p['end']) for p in res if p['batter'] in names and p.get('start') is not None]
    out = []
    for r in rows:
        r = dict(r)
        if r.get('side') in ('L', 'R') and any(a <= r['t'] <= b for a, b in iv): r['side'] = {'L': 'R', 'R': 'L'}[r['side']]
        out.append(r)
    return out


for mode in ('top2', 'all'):
    tot = ch_t = 0
    for g in GAMES:
        v = g['video_id']; rows = load_rows(v); rec = load_record(v); K = known_sides(v)
        _, (base, _, _) = run(rows, rec, K)
        c = collections.Counter(p['batter'] for p in base if p['batter'] in K)
        names = {n for n, _ in c.most_common(2)} if mode == 'top2' else set(c)
        _, (res, _, _) = run(flip(rows, base, names), rec, K)
        ch = [b['batter'] for b, r in zip(base, res) if (b.get('start'), b.get('end')) != (r.get('start'), r.get('end'))]
        tot += len(base); ch_t += len(ch)
        if ch: print(' ', label(v), mode, '바뀐', len(ch), ch)
    print(mode, '바뀐 배정', ch_t, '/', tot)
