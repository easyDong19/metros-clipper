"""영상 오류 시뮬레이션: 8/15 경기 신호를 일부러 망가뜨려(끊김/정지/늦은 시작/이른 종료) 정렬이 버티는지 본다.
정답 = 8/15 baseline. '틀림'은 영상에 없는 타석을 붙였거나 엉뚱한 구간에 붙인 경우."""
import json, os
from common import FIX, load_rows, load_record, load_baseline, known_sides, run, m

V = 'bBqU-k0UDNA'
base = load_rows(V); rec = load_record(V); truth = load_baseline(V); K = known_sides(V)
J = json.load(open(os.path.join(FIX, 'damage_junctions.json')))['junctions']


def cut(rows, t1, t2):
    j = J[f'{t1}-{t2}']; out = []; first = True
    for r in rows:
        if t1 <= r['t'] < t2: continue
        r = dict(r)
        if r['t'] >= t2:
            r['t'] = round(r['t'] - (t2 - t1), 2)
            if first: r['fd'], r['td'] = j['fd'], j['td']; first = False
        out.append(r)
    return out


def freeze(rows, a, b):
    out = []; hold = None
    for r in rows:
        r = dict(r)
        if a <= r['t'] < b:
            if hold is None: hold = dict(r)
            for k in ('top', 'bot', 'B', 'S', 'O', 'batter', 'side', 'col'): r[k] = hold[k]
            r['fd'] = 0.01; r['td'] = 0.0
        out.append(r)
    return out


def evaluate(name, rows, removed, shift=lambda x: x):
    hl, (res, cost, tr) = run(rows, rec, K)
    ok = miss_ok = 0; bad = []
    for tp, p in zip(truth, res):
        lost = any(a <= tp['start'] and tp['end'] <= b for a, b in removed)
        part = any(a < tp['end'] and tp['start'] < b for a, b in removed) and not lost
        if p.get('start') is None:
            if lost or part: miss_ok += 1
            else: bad.append(f"{p['batter']}(누락처리)")
            continue
        if lost: bad.append(f"{p['batter']}(영상에 없는데 배정)"); continue
        s0, e0 = shift(p['start']), shift(p['end'])
        ov = max(0, min(e0, tp['end']) - max(s0, tp['start']))
        if ov >= 0.4 * (tp['end'] - tp['start']) or (part and ov > 0): ok += 1
        else: bad.append(f"{p['batter']}({m.hms(s0)})")
    flag = 'OK ' if not bad else 'FAIL'
    print(f"{flag} [{name}] 정답 {ok} / 영상없음 표시 {miss_ok} / 틀림 {len(bad)} {bad} | 감지: 끊김 {[m.hms(c['t']) for c in hl['cuts']]} 정지 {[(m.hms(a), round(b - a)) for a, b in hl['freezes']]}")
    return len(bad)


def sh(a, b): return lambda x: x + (b - a) if x >= a else x


fails = 0
fails += evaluate('원본', base, [])
for a, b, lab in [(3150, 3300, '2분30초'), (4860, 5100, '4분'), (3200, 3210, '10초'), (6960, 6990, '30초'), (4920, 4980, '60초 정확히'),
                  (2700, 2880, '3분 공수교대중'), (1980, 2400, '7분(60배수)'), (7020, 7140, '2분(60배수, 알려진 실패)')]:
    fails += evaluate(f'끊김 {lab}', cut(base, a, b), [(a, b)], sh(a, b))
c1, c2 = (3150, 3300), (4860, 5100)
fails += evaluate('끊김 2곳', cut(cut(base, *c2), *c1), [c1, c2], lambda x: x + 150 + (240 if x + 150 >= c2[0] else 0) if x >= c1[0] else x)
fails += evaluate('정지 60초', freeze(base, 6840, 6900), [(6840, 6900)])
fails += evaluate('정지 5분', freeze(base, 1980, 2280), [(1980, 2280)])
fails += evaluate('1:23:00에 영상 종료', [r for r in base if r['t'] < 4980], [(4980, 99999)])
late = [dict(r, t=round(r['t'] - 2400, 2)) for r in base if r['t'] >= 2400]; late[0]['fd'] = -1
fails += evaluate('0:40:00부터 시작', late, [(0, 2400)], lambda x: x + 2400)
print('총 틀림', fails, '(알려진 실패: 60초 배수 + 스코어보드 흔적 없는 끊김 2건)')
