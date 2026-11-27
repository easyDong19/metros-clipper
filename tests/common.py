"""테스트 공용: 영상/네트워크 없이 fixtures만으로 파이프라인 4~5단계(타석 분할 + 기록지 정렬)를 돌린다."""
import collections, contextlib, gzip, io, json, os, sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIX = os.path.join(ROOT, 'tests', 'fixtures')
sys.path.insert(0, os.path.join(ROOT, 'src'))
import metros_clipper as m  # noqa: E402

GAMES = json.load(open(os.path.join(ROOT, 'data', 'games.json'), encoding='utf-8'))['validated']


def label(vid):
    g = next(g for g in GAMES if g['video_id'] == vid); return f"{g['date']} {g['opponent']}"


def load_rows(vid):
    return json.load(gzip.open(os.path.join(FIX, f'{vid}.signals.json.gz'), 'rt'))['rows']


def load_record(vid):
    return m.parse_record(open(os.path.join(FIX, f'{vid}.record.html'), encoding='utf-8').read())


def load_baseline(vid):
    p = os.path.join(FIX, f'{vid}.baseline.json')
    return json.load(open(p, encoding='utf-8')) if os.path.exists(p) else None


def known_sides(exclude):
    """다른 경기 baseline의 1:1 타석으로 만든 좌/우타 DB (leave-one-out)"""
    db = collections.defaultdict(lambda: {'L': 0, 'R': 0})
    for g in GAMES:
        if g['video_id'] == exclude: continue
        for p in load_baseline(g['video_id']) or []:
            if p.get('side') in ('L', 'R') and p.get('align') == '1:1': db[p['batter']][p['side']] += 1
    db = dict(db)
    return m.db_sides(db, m.switch_hitters(db))


def run(rows, rec, known=None):
    """main()과 같은 순서: 건강검사 -> 긴 정지 마스킹 -> 윗줄/아랫줄 둘 다 분할·정렬 -> 비용 낮은 쪽"""
    hl = m.health(rows); cuts = [c['t'] for c in hl['cuts']]
    rows, extra = m.mask_long_freezes(rows, hl); cuts = sorted(cuts + extra)
    best = None
    for tr in ('top', 'bot'):
        with contextlib.redirect_stdout(io.StringIO()):
            pas = m.segment(rows, tr, cuts, hl['starts_mid'], hl['ends_mid'])
            if not pas: continue
            res, cost, _ = m.align(pas, rec, rows, known_sides=known)
        if best is None or cost < best[1]: best = (res, cost, tr)
    return hl, best


def slim(res):
    keep = ('rec_inning', 'slot', 'batter', 'num', 'rec_result', 'kind', 'start', 'end', 'side', 'result', 'align', 'inning')
    return [{k: p.get(k) for k in keep} for p in res]
