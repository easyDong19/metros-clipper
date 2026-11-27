"""배치(미검증 후보)에서 찾아 고친 실패 패턴이 다시 깨지지 않는지 — fixtures만으로.

이 경기들은 등번호로 이름을 다 확인하지 못해 baseline(정답)으로 쓰지 않는다. 대신 고친 동작의 '증상'만 검사한다:
 - 2026-03-07 노에라 (sBh3EHDuXi8): 3회 도중 5분간 상대 공격 표시 + 36초 되돌림 -> 메트로스 3회로 봐야 함
 - 2026-05-30 Diamond Ace (WlNL0UbE0k4): 정상 반이닝을 상대 유니폼으로 오판해 버리던 것(마지막 6타석 '영상에 없음')
 - 2025-07-05 Diamond Ace (QzrhjRvCNaE): 1회 햇빛에 상의가 밝아 1회를 버리고 METROS 줄까지 틀리게 고르던 것
실패가 있으면 exit 1.
"""
import collections, gzip, json, os, sys

from common import FIX, run, m

DB = m.load_db(os.path.join(os.path.dirname(FIX), '..', 'data', 'sides_db.json'))
KNOWN = m.db_sides(DB, m.switch_hitters(DB))


def load(v):
    rows = json.load(gzip.open(os.path.join(FIX, f'{v}.signals.json.gz'), 'rt'))['rows']
    rec = m.parse_record(open(os.path.join(FIX, f'{v}.record.html'), encoding='utf-8').read())
    return rows, rec


def check(name, v, row, max_cost_pa, extra=lambda res: []):
    rows, rec = load(v)
    hl, (res, cost, tr) = run(rows, rec, KNOWN)
    fails = []
    if tr != row: fails.append(f'METROS 줄 {tr} (기대 {row})')
    if cost / len(rec) > max_cost_pa: fails.append(f'비용/타석 {cost / len(rec):.2f} > {max_cost_pa}')
    miss = sum(1 for p in res if p.get('start') is None)
    if miss: fails.append(f'영상에 없음 {miss}')
    fails += extra(res)
    ops = dict(collections.Counter(p['align'] for p in res))
    print(f"{'OK ' if not fails else 'FAIL'} {name} | {tr} | 비용/타석 {cost / len(rec):.2f} | {ops} | {fails}")
    return len(fails)


def third_inning_0307(res):
    """3회 기록 5타석이 모두 0:41:53~0:51:00 (메트로스 3회 공격, 가운데 5분은 표시 오류) 안에 있어야 함"""
    bad = [p['batter'] for p in res if p['rec_inning'] == 3 and not (2513 <= (p.get('start') or 0) <= 3060)]
    return [f'3회 밖: {bad}'] if bad else []


def sides_0705(res):
    bad = [p['batter'] for p in res if p.get('side') in ('L', 'R') and KNOWN.get(p['batter']) not in (None, p['side'])]
    return [f'DB와 좌우 다름 {len(bad)}개: {bad}'] if len(bad) > 2 else []


f = 0
f += check('2026-03-07 노에라', 'sBh3EHDuXi8', 'top', 0.40, third_inning_0307)
f += check('2026-05-30 Diamond Ace', 'WlNL0UbE0k4', 'bot', 0.45)
f += check('2025-07-05 Diamond Ace', 'QzrhjRvCNaE', 'bot', 0.20, sides_0705)
print('실패', f)
sys.exit(1 if f else 0)
