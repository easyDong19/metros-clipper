"""미러(같은 경기 다른 카메라) 오디오 동기화 시뮬레이션 — 영상/네트워크 없이 합성 onset 포락선으로.

'경기장 소리'(타구음·함성 등 공통 이벤트)를 세계 시각으로 만들고, 원본(GSBSA)과 미러(메트로스 채널)가
각자의 시간축·잡음·자기만 듣는 소리로 그것을 녹음했다고 보고 sync_map/mirror_pas가 시각을 맞게 옮기는지 본다.
틀린 시각(0.15초 넘게 어긋남)이나, 미러에 없는 타석에 시각을 붙이면 실패. 실패가 있으면 exit 1.
"""
import sys

import numpy as np

from common import m

HZ = m.ENV_HZ
TOL = 0.15   # 초


def render(events, to_local, length, rng, own_rate=0.3, noise=0.05):
    """세계 시각 이벤트 -> 로컬 포락선. to_local(w)가 None이면 그 녹음에 없는 순간"""
    x = rng.normal(0, noise, int(length * HZ)).astype(np.float32)
    for w, amp in events:
        t = to_local(w)
        if t is not None and 0 <= t < length: x[int(round(t * HZ))] += amp * rng.uniform(0.6, 1.0)
    for t in rng.uniform(0, length, int(length * own_rate)):         # 이 마이크만 듣는 소리
        x[int(t * HZ)] += rng.exponential(1.0)
    return x


def world_events(rng, length, rate=0.8):
    t = np.sort(rng.uniform(0, length, int(length * rate)))
    return list(zip(t, rng.exponential(1.5, len(t))))


def pas_every(g_len, step=150, dur=90):
    return [dict(rec_inning='1', slot='1', batter=f'b{i}', rec_result='', start=float(s), end=float(s + dur), align='1:1', file=f'p{i}.mp4')
            for i, s in enumerate(np.arange(300, g_len - dur - 10, step))]


def case(name, g_to_w, w_to_g, m_to_w, w_to_m, g_len, m_len, seed, unrelated=False, weak=False):
    rng = np.random.default_rng(seed)
    ev = world_events(rng, 8000)
    kw = dict(own_rate=1.5, noise=0.3) if weak else {}      # 화면 움직임처럼 약한 공통 신호
    src = render(ev, w_to_g, g_len, rng, **kw)
    dst = render(world_events(rng, 8000) if unrelated else ev, w_to_m, m_len, rng, **kw)
    segs = m.sync_map(src, dst, **(dict(min_z=m.SYNC_MOTION_MIN_Z, jump=m.SYNC_MOTION_JUMP) if weak else {}))
    pas = pas_every(g_len)
    res = m.mirror_pas(pas, segs)
    wrong = placed = missing_ok = 0
    for p, q in zip(pas, res):
        ws, we = g_to_w(p['start']), g_to_w(p['end'])
        ts, te = (w_to_m(ws) if ws is not None else None), (w_to_m(we) if we is not None else None)
        inside = ts is not None and te is not None and 0 <= ts and te <= m_len and abs((te - ts) - (p['end'] - p['start'])) < 1
        if unrelated: inside = False
        if inside and q['m_issue']:     # 확인필요 표시가 붙었으면 클립이 실제 타석을 다 담기만 하면 됨
            if q['m_start'] is not None and not (q['m_start'] <= ts + TOL and te - TOL <= q['m_end']): wrong += 1
            else: missing_ok += 1
        elif inside:
            if q['m_start'] is None or abs(q['m_start'] - ts) > TOL or abs(q['m_end'] - te) > TOL: wrong += 1
            else: placed += 1
        else:
            if q['m_start'] is not None and not q['m_issue']: wrong += 1     # 없는 타석에 아무 표시 없이 시각을 붙임
            else: missing_ok += 1
    print(f'{name:<26} 구간 {len(segs)}  타석 {len(pas):>2}  옮김 {placed:>2}  없음/경계표시 {missing_ok:>2}  틀림 {wrong}')
    return wrong


def main():
    OFF, DR = 155.7, -0.31 / 5900          # 10/24 실측값: g = m + 155.7 - 0.31*(m/5900)
    lin = lambda w: (w - OFF) / (1 + DR)
    fails = 0
    # 1) 일정 오프셋 + 드리프트
    fails += case('오프셋+드리프트(10/24형)', lambda g: g, lambda w: w, lambda t: t * (1 + DR) + OFF, lin, 6200, 5970, 1)
    # 2) 원본(GSBSA) 3000초에서 90초 끊김
    g2w = lambda g: g if g < 3000 else g + 90
    w2g = lambda w: w if w < 3000 else (w - 90 if w >= 3090 else None)
    fails += case('원본 90초 끊김', g2w, w2g, lambda t: t + OFF, lambda w: w - OFF, 6100, 5970, 2)
    # 3) 미러가 늦게 시작/일찍 끝남 (세계 1000~4000초만)
    fails += case('미러 일부 구간만', lambda g: g, lambda w: w, lambda t: t + 1000, lambda w: w - 1000, 6200, 3000, 3)
    # 4) 미러 중간 5분 편집으로 잘림 (미러 2000초 지점)
    m2w = lambda t: t + OFF if t < 2000 else t + OFF + 300
    w2m = lambda w: w - OFF if w < 2000 + OFF else (w - OFF - 300 if w >= 2300 + OFF else None)
    fails += case('미러 5분 편집', lambda g: g, lambda w: w, m2w, w2m, 6200, 5700, 4)
    # 5) 다른 경기 (공통 소리 없음) -> 아무것도 붙이면 안 됨
    fails += case('다른 경기 영상', lambda g: g, lambda w: w, lambda t: t, lambda w: w, 6200, 5970, 5, unrelated=True)
    # 6~7) 화면 움직임 설정(약한 신호, 낮은 기준): 7/11형 원본 9.4초 끊김 / 다른 경기
    g2w = lambda g: g if g < 2190 else g + 9.4
    w2g = lambda w: w if w < 2190 else (w - 9.4 if w >= 2199.4 else None)
    fails += case('화면설정: 원본 9.4초 끊김', g2w, w2g, lambda t: t + 454, lambda w: w - 454, 6200, 5670, 6, weak=True)
    fails += case('화면설정: 다른 경기', lambda g: g, lambda w: w, lambda t: t, lambda w: w, 6200, 5970, 7, unrelated=True, weak=True)
    print('틀림 합계', fails)
    sys.exit(1 if fails else 0)


if __name__ == '__main__':
    main()
