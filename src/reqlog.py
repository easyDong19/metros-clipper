"""유튜브로 나간 요청 기록 (state/requests.jsonl, 로컬 전용·git 밖).

막혔을 때 그 앞에 무엇을 얼마나 자주 보냈는지 보려고 남긴다. 2026-12-03 막힘은 기록이 없어 어느 요청인지 추정만 했다.
한 줄에 요청 하나: 시각(t·at) · 종류(api·ytdlp) · 요청(what) · 됐는지(ok) · 걸린 초(took),
실패면 오류 종류와 유튜브가 준 상태·이유·문구·Retry-After.
토큰·파일 경로·영상 제목·선수 이름은 적지 않는다. configure()를 부르지 않으면 아무것도 적지 않는다(테스트·단발 호출).
"""
import json, os, time

KEEP_DAYS = 30
WINDOW = 3600   # 막혔을 때 돌아보는 시간(초)

_path, _clock = None, time.time


def configure(path, clock=time.time):
    global _path, _clock
    _path, _clock = path, clock
    if path:
        try: os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
        except OSError: pass


def note(kind, what, ok, took=None, **why):
    """요청 하나를 적는다. 기록 때문에 작업이 멈추지는 않는다"""
    if _path is None: return
    t = _clock()
    row = {'t': round(t, 3), 'at': time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(t)), 'kind': kind, 'what': what, 'ok': ok}
    if took is not None: row['took'] = round(took, 2)
    row.update({k: v for k, v in why.items() if v not in (None, '')})
    try:
        with open(_path, 'a', encoding='utf-8') as f: f.write(json.dumps(row, ensure_ascii=False) + '\n')
    except OSError: pass


def call(kind, what, fn, why=lambda e: {}):
    """fn을 부르고 됐는지·걸린 시간을 적는다. 오류는 그대로 올린다"""
    t = _clock()
    try: res = fn()
    except Exception as e:
        note(kind, what, False, _clock() - t, error=type(e).__name__, **why(e)); raise
    note(kind, what, True, _clock() - t)
    return res


def rows():
    if _path is None: return []
    out = []
    try:
        with open(_path, encoding='utf-8') as f:
            for line in f:
                try: row = json.loads(line)
                except ValueError: continue
                if isinstance(row, dict) and 't' in row: out.append(row)
    except OSError: pass
    return out


def counts(window=WINDOW):
    """지금부터 window초 전까지 나간 요청 수 {요청: 횟수}"""
    since, out = _clock() - window, {}
    for r in rows():
        if r['t'] >= since: out[r['what']] = out.get(r['what'], 0) + 1
    return out


def trim(days=KEEP_DAYS):
    """오래된 줄을 버린다(실행 시작 때 한 번)"""
    if _path is None: return
    since, kept = _clock() - days * 86400, rows()
    fresh = [r for r in kept if r['t'] >= since]
    if len(fresh) == len(kept): return
    try:
        with open(_path, 'w', encoding='utf-8') as f:
            f.writelines(json.dumps(r, ensure_ascii=False) + '\n' for r in fresh)
    except OSError: pass
