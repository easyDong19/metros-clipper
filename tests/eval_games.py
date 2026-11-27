"""회귀 테스트: 검증된 6경기에서 정렬 결과가 baseline과 같은지 + 좌/우타 일관성.
python tests/eval_games.py            # 비교 (바뀐 타석 있으면 exit 1)
python tests/eval_games.py --update   # 의도한 개선이면 baseline 갱신 (변경 이유를 docs/HISTORY.md에 기록할 것)
"""
import collections, json, os, sys
from common import GAMES, FIX, label, load_rows, load_record, load_baseline, known_sides, run, slim, m

update = '--update' in sys.argv
changed_total = total = 0; allres = {}
for g in GAMES:
    v = g['video_id']
    hl, (res, cost, row) = run(load_rows(v), load_record(v), known_sides(v))
    res = slim(res); allres[v] = res
    base = load_baseline(v)
    ops = collections.Counter(p['align'] for p in res)
    if base is None or update:
        json.dump(res, open(os.path.join(FIX, f'{v}.baseline.json'), 'w', encoding='utf-8'), ensure_ascii=False, indent=0)
        ch = []
    else:
        ch = [f"{b['rec_inning']}회 {b['batter']}" for b, r in zip(base, res) if (b.get('start'), b.get('end')) != (r.get('start'), r.get('end'))]
        if len(base) != len(res): ch.append(f'타석 수 {len(base)}->{len(res)}')
    changed_total += len(ch); total += len(res)
    print(f"{label(v)} | METROS={row} | 기록 {len(res)} | 비용 {cost:.1f} | {dict(ops)} | 끊김 {[m.hms(c['t']) for c in hl['cuts']]} | baseline 대비 변경 {len(ch)} {ch}")
side = collections.defaultdict(collections.Counter)
for res in allres.values():
    for p in res:
        if p.get('side') in ('L', 'R'): side[p['batter']][p['side']] += 1
sw = {k for k, c in side.items() if c.total() >= 4 and min(c['L'], c['R']) / c.total() >= 0.25}
n = ok = 0
for res in allres.values():
    for p in res:
        if p.get('side') in ('L', 'R') and side[p['batter']].total() >= 3 and p['batter'] not in sw:
            n += 1; ok += p['side'] == side[p['batter']].most_common(1)[0][0]
print(f'좌우 일관성 {ok}/{n} ({ok / max(n, 1):.0%}), 스위치 추정 {sorted(sw)} | baseline 대비 변경 {changed_total}/{total}')
sys.exit(1 if changed_total and not update else 0)
