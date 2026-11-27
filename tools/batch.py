"""여러 경기를 한 번에 돌리고 경기별 리포트를 만든다.

python tools/batch.py                       # data/games.json의 untested_candidates 전부 (미러 있으면 미러까지)
python tools/batch.py --only WlNL0UbE0k4    # 일부만
python tools/batch.py --report-only         # 이미 돌린 out_* 로 리포트만 다시
옵션: --jobs 2 (동시 실행 수, 경기마다 YOLO OMP 3스레드) --no-cut --mirror-res 1080 --set validated

경기마다 out_<vid>/run.log (전체 로그), out_<vid>/record.html (기록지 스냅샷, fixture 만들 때 사용).
좌/우타 DB는 경기마다 data/sides_db.json 사본을 써서 미검증 결과가 원본 DB나 다른 경기에 섞이지 않게 한다.
리포트: docs/batch_report.md
"""
import argparse, collections, csv, json, os, re, shutil, subprocess, sys, urllib.request
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src'))
import metros_clipper as m  # noqa: E402

G = json.load(open(os.path.join(ROOT, 'data', 'games.json'), encoding='utf-8'))


def run_one(g, a):
    vid = g['video_id']; out = os.path.join(ROOT, f'out_{vid}'); os.makedirs(out, exist_ok=True)
    rec_url = G['record_url'].format(record_id=g['record_id'])
    rh = os.path.join(out, 'record.html')
    if not os.path.exists(rh):
        try: open(rh, 'wb').write(urllib.request.urlopen(rec_url, timeout=30).read())
        except Exception as e: print(vid, '기록지 스냅샷 실패', e)
    db = os.path.join(out, 'sides_db.json')
    shutil.copy(os.path.join(ROOT, 'data', 'sides_db.json'), db)
    cmd = [sys.executable, os.path.join(ROOT, 'src', 'metros_clipper.py'), G['video_url'].format(video_id=vid),
           '--record', rec_url, '--sides-db', db]
    if a.no_cut: cmd.append('--no-cut')
    if g.get('mirror_video_id'):
        cmd += ['--mirror', G['video_url'].format(video_id=g['mirror_video_id']), '--mirror-res', str(a.mirror_res)]
    env = dict(os.environ, OMP_NUM_THREADS='3', PYTHONUNBUFFERED='1')
    print('시작', vid, g['date'], g.get('opponent'), flush=True)
    with open(os.path.join(out, 'run.log'), 'w', encoding='utf-8') as log:
        r = subprocess.run(cmd, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, env=env)
    print('끝  ', vid, 'exit', r.returncode, flush=True)
    return r.returncode


def read_csv(p):
    return list(csv.DictReader(open(p, encoding='utf-8-sig'))) if os.path.exists(p) else None


def report_one(g):
    vid = g['video_id']; out = os.path.join(ROOT, f'out_{vid}')
    log = open(os.path.join(out, 'run.log'), encoding='utf-8', errors='replace').read() if os.path.exists(os.path.join(out, 'run.log')) else ''
    rows = read_csv(os.path.join(out, 'pa_list.csv'))
    r = dict(date=g['date'], opp=g.get('opponent', ''), vid=vid, note=g.get('note', ''))
    if rows is None:
        tail = [l for l in log.strip().splitlines() if l.strip()][-3:]
        r['error'] = ' / '.join(tail)[:300] or '실행 안 됨'; return r
    mm = re.search(r'METROS=(\w+)\s+기록지 (\d+)타석에 정렬 \(비용 ([\d.]+)\)', log)
    r['row'], r['rec'], r['cost'] = (mm.group(1), int(mm.group(2)), float(mm.group(3))) if mm else ('?', len(rows), None)
    r['align'] = dict(collections.Counter(x['align'] for x in rows))
    r['missing'] = sum(1 for x in rows if not x['start'])
    r['issues'] = [f"PA{x['no']} {x['batter']}: {x['video_issue']}" for x in rows if x['video_issue']]
    r['health'] = [l.strip() for l in log.splitlines() if l.startswith('[영상 상태]') or l.startswith('  끊김') or l.startswith('  경기시계') or l.startswith('  영상이')]
    # 좌우 일관성: 같은 경기 안 1:1 타석끼리 / 기존 DB(검증 6경기 누적)와
    sides = collections.defaultdict(list)
    for x in rows:
        if x['align'] == '1:1' and x['side'] in ('L', 'R'): sides[x['batter']].append(x['side'])
    tot = sum(len(v) for v in sides.values()); maj = sum(max(v.count('L'), v.count('R')) for v in sides.values())
    r['ingame'] = (maj, tot)
    db = m.db_sides(m.load_db(os.path.join(ROOT, 'data', 'sides_db.json')), m.switch_hitters(m.load_db(os.path.join(ROOT, 'data', 'sides_db.json'))))
    vs = [(x['batter'], x['side'], db[x['batter']]) for x in rows if x['side'] in ('L', 'R') and x['batter'] in db]
    r['vsdb'] = (sum(s == d for _, s, d in vs), len(vs))
    r['vsdb_bad'] = [f"{b}({s}, DB {d})" for b, s, d in vs if s != d]
    if g.get('mirror_video_id'):
        mrows = read_csv(os.path.join(out, f"mirror_{g['mirror_video_id']}", 'pa_list.csv'))
        r['mirror'] = g['mirror_video_id']
        r['m_lines'] = [l.strip() for l in log.splitlines() if l.startswith('[미러]')]
        if mrows is None: r['m_error'] = (r['m_lines'] or ['미러 결과 없음'])[-1]
        else:
            r['m_moved'] = sum(1 for x in mrows if x['start'])
            r['m_total'] = len(mrows)
            c = collections.Counter(x.get('sync') for x in mrows if x['start']); r['m_sync'] = '+'.join(f'{k} {v}' for k, v in c.items() if k)
            r['m_flags'] = [f"PA{x['no']} {x['batter']}: {x['video_issue']}" for x in mrows if '미러' in x['video_issue'] or '끊김 구간 포함' in x['video_issue']]
    return r


def write_report(rs, path):
    L = ['# 배치 리포트', '', f'`python tools/batch.py` 결과. 경기별 상세 로그는 `out_<vid>/run.log`.', '',
         '| 경기 | METROS | 기록 | 비용/타석 | 1:1/병합/분할 | 영상없음 | 좌우(경기 내) | 좌우(DB 대비) | 미러 |', '|---|---|---|---|---|---|---|---|---|']
    for r in rs:
        if 'error' in r:
            L.append(f"| {r['date']} {r['opp']} | 실패 | | | | | | | {r['error']} |"); continue
        al = r['align']; a3 = f"{al.get('1:1', 0)}/{al.get('병합(2→1)', 0)}/{al.get('분할(1→2)', 0)}"
        ig = f"{r['ingame'][0]}/{r['ingame'][1]}"; vd = f"{r['vsdb'][0]}/{r['vsdb'][1]}"
        mi = '없음'
        if r.get('mirror'):
            mi = r.get('m_error') or f"{r['m_moved']}/{r['m_total']} ({r['m_sync']})" + (f", 표시 {len(r['m_flags'])}" if r['m_flags'] else '')
        cp = r['cost'] / r['rec'] if r['cost'] is not None and r['rec'] else None
        cps = '?' if cp is None else (f'**{cp:.2f} 경고**' if cp > m.COST_PER_PA_WARN else f'{cp:.2f}')
        L.append(f"| {r['date']} {r['opp']} | {r['row']} | {r['rec']} | {cps} | {a3} | {r['missing']} | {ig} | {vd} | {mi} |")
    for r in rs:
        L += ['', f"## {r['date']} {r['opp']} (`{r['vid']}`)" + (f" — {r['note']}" if r['note'] else '')]
        if 'error' in r: L.append(f"- 실패: {r['error']}"); continue
        L.append(f"- 정렬 비용 {r['cost']}, 정렬 {r['align']}")
        L += [f'- {h}' for h in r['health']]
        if r['vsdb_bad']: L.append(f"- DB와 좌우 다름: {', '.join(r['vsdb_bad'])}")
        if r['issues']: L += ['- video_issue:'] + [f'  - {x}' for x in r['issues']]
        if r.get('mirror'):
            L += [f"- 미러 `{r['mirror']}`:"] + [f'  - {x}' for x in r.get('m_lines', [])]
            L += [f'  - {x}' for x in r.get('m_flags', [])]
    open(path, 'w', encoding='utf-8').write('\n'.join(L) + '\n'); print('리포트 ->', path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--set', default='untested_candidates', choices=['untested_candidates', 'validated'])
    ap.add_argument('--only', default='', help='video_id 쉼표 구분')
    ap.add_argument('--jobs', type=int, default=2)
    ap.add_argument('--no-cut', action='store_true')
    ap.add_argument('--mirror-res', type=int, default=1080)
    ap.add_argument('--report-only', action='store_true')
    ap.add_argument('--report', default=os.path.join(ROOT, 'docs', 'batch_report.md'))
    a = ap.parse_args()
    games = G[a.set]
    if a.only: games = [g for g in games if g['video_id'] in a.only.split(',')]
    if not a.report_only:
        with ThreadPoolExecutor(a.jobs) as ex: list(ex.map(lambda g: run_one(g, a), games))
    write_report([report_one(g) for g in games], a.report)


if __name__ == '__main__':
    main()
