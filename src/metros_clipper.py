#!/usr/bin/env python3
"""
Metros 타석 클립 자동 추출기 v3 (LLM 없이 CV + 기록지 정렬 + 영상 오류 대응)

대상: 강서야구소프트볼협회 유튜브 중계 (홈플레이트 뒤 고정 카메라 + GSBSA 스코어보드)
검증: 2025-06-28 ~ 2026-10-24 Metros 6경기, 기록지 159타석 전부 매칭

자동으로 맞추는 것 (경기마다 손댈 필요 없음)
  - 스코어보드 위치/크기: 경기 전체에서 점등 램프(초록 B, 노랑 S, 빨강 O)와 공격 표시등(빨간 원)을 찾아 좌표 학습
  - 배터박스/홈플레이트: 투구 직전 프레임에서 포수·주심(넓은 박스) = 홈 기준, 그 좌우 '서 있는 사람' 발끝 분포로 학습
  - Metros가 윗줄/아랫줄인지: 둘 다 해 보고 기록지와 더 잘 맞는 쪽
  - 기록원 실수: 10초 미만 공수 깜빡임 무시, 첫 투구 전(경기 전 테스트) 구간 제거,
                 카운트 미입력/연타 클리어/주자 아웃은 기록지 정렬(병합·분할)로 보정
  - 좌/우타: 이번 경기에서 확인된 방향(가중 0.6) > DB(sides_db.json, 가중 0.3). 좌우는 동점 깨기용 약한 힌트일 뿐
             스위치히터는 DB에서 자동 판정(소수쪽 25% 이상) 또는 --switch "이름" 으로 지정 -> 좌우 벌점 없음

영상 오류 대응 (pa_list.csv의 video_issue 열 + 실행 로그 [영상 상태])
  - 화면 정지: 카메라 화면 변화량이 2초 이상 0 -> 표시. 20초 이상이면 그 구간을 '영상 없음'으로 처리
  - 끊김(구간 누락): 화면이 한 프레임만 튀는 순간 + 아래 중 하나가 겹치면 끊김으로 판정
      · 스코어보드 불가능 전이(같은 반이닝에서 아웃 감소, 카운트 역행/3개 이상 급증)
      · 경기시계 위상 이동(1분마다 바뀌는 초가 달라짐) 또는 박자 밖 시계 변화
    구름/조명 변화(여러 프레임에 걸침), 기록원 정정(화면은 연속), 시계 조정(화면 연속)은 끊김으로 안 봄
  - 끊김 지점은 타석 경계로 쓰고, 끊긴 구간에 있던 기록 타석은 억지로 붙이지 않고 '영상에 없음'으로 표시
    끊김 전후 볼카운트가 이어지면 같은 타석으로 합침(타석 도중 끊김)
  - 영상이 경기 중간부터 시작/타석 도중 끝남 -> 앞/뒤 타석을 '영상에 없음'으로 표시
  - 한계: 정확히 60초 배수만큼 빠지고 스코어보드에 흔적이 없으면 못 잡을 수 있음 -> 그 이닝 정렬에 병합/분할이 몰리면 확인

설치
  pip install yt-dlp opencv-python-headless numpy ultralytics imageio-ffmpeg

사용
  python metros_clipper.py "<유튜브 URL>" --record "https://metros-baseball.vercel.app/games/<경기id>"
  옵션: --team-row top|bot (자동 판별이 이상할 때만), --no-cut (목록만), --sides-db 경로

출력: out_<videoId>/PA01_1회_1번_이름_결과.mp4 ... + pa_list.csv (유튜브 타임스탬프 링크 포함)
2시간 경기 분석 약 5~6분(M 시리즈 맥북 CPU), 토큰 0
"""
import argparse, csv, html, json, os, re, subprocess, sys, urllib.request
import cv2
import numpy as np

STEP_SEC = 0.5
COST_PER_PA_WARN = 0.45   # 정렬 비용/기록 타석. 검증 6경기 0.15~0.32, 제목만 맞고 다른 경기였던 영상(c1L3Zy7CWjg) 0.58
GAP, PRE, POST, MINPART = 30, 3, 8, 12   # 초


def sh(cmd):
    print('$', ' '.join(cmd)); subprocess.run(cmd, check=True)


# 천천히 받기: 요청 사이 3초, 속도 4MB/s 상한 (협회 채널 영상만 받는다, 우회 옵션은 쓰지 않는다)
YTDL_POLITE = ['--sleep-requests', '3', '--limit-rate', '4M']
YTDL_STOP = ('not a bot', '429', 'too many requests', 'video unavailable', 'video is unavailable', 'private video', 'has been removed')


def ytdl(args, tries=3):
    """yt-dlp 실행. YouTube가 가끔 403을 줘서(풀지 못한 n 챌린지 URL 등) 몇 번 다시 시도한다.
    봇 확인·요청 과다·영상 없음은 다시 두드리지 않고 바로 오류를 낸다(stderr를 붙여 부른 쪽이 분류).
    n 챌린지는 deno + yt-dlp-ejs 패키지가 있어야 풀린다(requirements.txt)"""
    import time
    cmd = [sys.executable, '-m', 'yt_dlp'] + YTDL_POLITE + args
    for i in range(tries):
        print('$', ' '.join(cmd))
        r = subprocess.run(cmd, stderr=subprocess.PIPE, text=True)
        if r.stderr: sys.stderr.write(r.stderr)
        if r.returncode == 0: return r
        if i == tries - 1 or any(s in (r.stderr or '').lower() for s in YTDL_STOP):
            raise subprocess.CalledProcessError(r.returncode, cmd, stderr=r.stderr)
        print(f'yt-dlp 실패 -> {30 * (i + 1)}초 후 재시도'); time.sleep(30 * (i + 1))


def ffmpeg_exe():
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:   # yt-dlp --ffmpeg-location은 경로가 필요 ('ffmpeg'만 주면 병합 실패)
        import shutil
        return shutil.which('ffmpeg') or 'ffmpeg'


def download(url, out, need_src=True, need_ana=True):
    """분석용 360p와 자르기용 720p 원본을 받는다. 쓰지 않을 쪽은 받지 않는다(need_ana·need_src)"""
    a = os.path.join(out, 'analysis_360p.mp4')
    v = os.path.join(out, 'source_720p.mp4')
    if need_ana and not os.path.exists(a):
        ytdl(['--no-progress', '-f', '134/18', '-o', a, url])
    if need_src and not os.path.exists(v):
        ytdl(['--no-progress', '--ffmpeg-location', ffmpeg_exe(),
            '-f', '136+140/22/best[height<=720]', '--merge-output-format', 'mp4', '-o', v, url])
    return a, v


# ===== 1. 신호 추출 (스코어보드 + 타자) =====
STEP = STEP_SEC
def blobs(frame, region):
    """region 안의 꽉 찬 원형 색 블롭(점등 램프/공격 표시등) 중심 목록: (x, y, color)"""
    x0, y0, x1, y1 = region
    hsv = cv2.cvtColor(frame[y0:y1, x0:x1], cv2.COLOR_BGR2HSV)
    h, s, v = hsv[..., 0], hsv[..., 1], hsv[..., 2]
    sat = (s > 140) & (v > 150)
    masks = {'G': sat & (h >= 40) & (h <= 85), 'Y': sat & (h >= 20) & (h < 40), 'R': sat & ((h <= 8) | (h >= 170))}
    out = []
    ker = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7))
    for col, m in masks.items():
        m = cv2.morphologyEx(m.astype(np.uint8), cv2.MORPH_OPEN, ker)   # 글자 획(얇음) 제거, 원(굵음)만 남김
        n, lab, st, cen = cv2.connectedComponentsWithStats(m)
        for k in range(1, n):
            x, y, w, hh, a = st[k]
            if 7 <= w <= 18 and 7 <= hh <= 18 and abs(w - hh) <= 3 and a / (w * hh) > 0.6:
                out.append((cen[k][0] + x0, cen[k][1] + y0, col))
    return out


def cluster(vals, tol=4):
    vals = sorted(vals); groups = []
    for v in vals:
        if groups and v - groups[-1][-1] <= tol: groups[-1].append(v)
        else: groups.append([v])
    return [(float(np.median(g)), len(g)) for g in groups]


def calibrate_scoreboard(path, nsamp=400, tick=None):
    cap = cv2.VideoCapture(path); n = int(cap.get(7)); W = int(cap.get(3)); H = int(cap.get(4))
    region = (0, 0, W, int(H * 0.2))
    pts = []
    for k, q in enumerate(np.linspace(0.02, 0.98, nsamp)):
        cap.set(1, int(n * q)); ok, f = cap.read()
        if ok: pts += blobs(f, region)
        if tick: tick(k / nsamp)
    G = [p for p in pts if p[2] == 'G']; Y = [p for p in pts if p[2] == 'Y']; R = [p for p in pts if p[2] == 'R']
    # B 램프 = 초록, S 램프 = 노랑. 같은 행의 y 중앙값
    by = float(np.median([p[1] for p in G])); sy = float(np.median([p[1] for p in Y]))
    Bx = [c for c, k in cluster([p[0] for p in G if abs(p[1] - by) < 4]) if k >= 3]
    Sx = [c for c, k in cluster([p[0] for p in Y if abs(p[1] - sy) < 4]) if k >= 3]
    lamp_x0 = min(Bx + Sx)
    # O 램프 = 램프 열 오른쪽 빨강, 공격표시등 = 팀명 왼쪽 빨강(램프 열보다 한참 왼쪽)
    Rlamp = [p for p in R if p[0] >= lamp_x0 - 4]
    oy = float(np.median([p[1] for p in Rlamp]))
    Ox = [c for c, k in cluster([p[0] for p in Rlamp if abs(p[1] - oy) < 4]) if k >= 3]
    Rdot = [p for p in R if p[0] < lamp_x0 - 150]
    dx = cluster([p[0] for p in Rdot], 5); dx = max(dx, key=lambda c: c[1])[0]
    dys = [c for c, k in cluster([p[1] for p in Rdot if abs(p[0] - dx) < 5], 4) if k >= 3]
    dys = sorted(dys)
    pos = dict(top=(dx, dys[0]), bot=(dx, dys[-1]))
    for i, x in enumerate(Bx[:3]): pos[f'B{i+1}'] = (x, by)
    for i, x in enumerate(Sx[:2]): pos[f'S{i+1}'] = (x, sy)
    for i, x in enumerate(Ox[:2]): pos[f'O{i+1}'] = (x, oy)
    return {k: (int(round(a)), int(round(b))) for k, (a, b) in pos.items()}


def lit(f, x, y):
    p = f[y-2:y+3, x-2:x+3].reshape(-1, 3).mean(0)
    return int(p.max() - p.min() > 100)


def extract_scoreboard(path, pos, tick=None):
    """0.5초마다: 램프 상태 + 영상 건강 신호(fd: 화면 변화량, td: 경기시계 영역 변화량)"""
    cap = cv2.VideoCapture(path); fps = cap.get(5) or 30; step = max(1, int(round(fps * STEP)))
    total = cap.get(7) or 0
    H = int(cap.get(4)); dx = pos['top'][0]
    rows, i, pg, pt = [], 0, None, None
    while cap.grab():
        if i % step == 0:
            _, f = cap.retrieve()
            L = {k: lit(f, *v) for k, v in pos.items()}
            g = cv2.resize(cv2.cvtColor(f[int(H * 0.17):], cv2.COLOR_BGR2GRAY), (80, 38)).astype(np.int16)
            tm = cv2.cvtColor(f[0:17, dx + 2:dx + 60], cv2.COLOR_BGR2GRAY).astype(np.int16)
            rows.append(dict(t=round(i / fps, 2), top=L['top'], bot=L['bot'],
                             B=sum(L.get(f'B{j}', 0) for j in (1, 2, 3)), S=sum(L.get(f'S{j}', 0) for j in (1, 2)),
                             O=sum(L.get(f'O{j}', 0) for j in (1, 2)),
                             fd=round(float(np.abs(g - pg).mean()), 2) if pg is not None else -1,
                             td=round(float(np.abs(tm - pt).mean()), 2) if pt is not None and tm.shape == pt.shape else -1))
            pg, pt = g, tm
            if tick and total: tick(min(1.0, i / total))
        i += 1
    return rows


def pitch_times(rows):
    out = []
    for i in range(2, len(rows)):
        a, b, c = rows[i-2], rows[i-1], rows[i]
        if (b['B'], b['S']) == (c['B'], c['S']) and c['B'] + c['S'] > a['B'] + a['S']:
            out.append(c['t'])
    return out


def calibrate_batter(path, rows, model, nmax=160, tick=None):
    """포수/주심(가장 아래쪽의 넓은 박스) = 홈플레이트 기준. 그 좌우의 '서 있는 사람' 발끝 분포로 배터박스를 잡는다."""
    cap = cv2.VideoCapture(path); W = int(cap.get(3)); H = int(cap.get(4))
    ps = pitch_times(rows)
    ts = []
    for t in [ps[k] for k in np.linspace(0, len(ps) - 1, min(nmax, len(ps))).astype(int)]:
        ts += [t - 1.5, t - 3.5]
    y0 = int(H * 0.3); ump, tall = [], []
    for k, t in enumerate(ts):
        if tick: tick(k / len(ts))
        cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000); ok, f = cap.read()
        if not ok: continue
        r = model.predict(f[y0:], classes=[0], conf=0.25, verbose=False, imgsz=640)[0]
        bs = []
        for (a, b, c, d) in r.boxes.xyxy.tolist():
            b += y0; d += y0; bs.append(((a + c) / 2, d, d - b, (d - b) / max(1, c - a)))
        wide = [x for x in bs if x[3] < 1.3 and x[2] > 0.15 * H]
        if wide: ump.append(max(wide, key=lambda x: x[1]))
        tall += [x for x in bs if x[3] >= 1.4 and x[2] > 0.15 * H]
    ump = np.array(ump); plate = float(np.median(ump[:, 0])); uy = float(np.median(ump[:, 1])); uh = float(np.median(ump[:, 2]))
    T = np.array(tall)
    near = T[np.abs(T[:, 0] - plate) < 1.5 * uh]
    hmed = float(np.median(near[:, 2]))
    # 발끝 y: 2px 히스토그램 최빈 구간
    ys = near[:, 1]; hist, edges = np.histogram(ys, bins=np.arange(ys.min(), ys.max() + 6, 6))
    ymode = float(edges[np.argmax(hist)] + 3)
    band = near[np.abs(near[:, 1] - ymode) < 0.3 * hmed]
    L = band[band[:, 0] < plate][:, 0]; R = band[band[:, 0] >= plate][:, 0]
    split = float((np.median(L) + np.median(R)) / 2) if len(L) >= 5 and len(R) >= 5 else plate
    zone = dict(plate=split, ump_x=plate, cx=((float(np.median(L)) if len(L) else plate - 0.7 * hmed) - 0.6 * hmed, (float(np.median(R)) if len(R) else plate + 0.7 * hmed) + 0.6 * hmed),
                foot=(ymode - 0.3 * hmed, ymode + 0.3 * hmed), hmin=0.6 * hmed, hmed=hmed,
                rh_x=float(np.median(L)) if len(L) else None, lh_x=float(np.median(R)) if len(R) else None,
                n_rh=int(len(L)), n_lh=int(len(R)))
    return zone

def detect_batter(path, zone, model, tick=None):
    cap = cv2.VideoCapture(path); fps = cap.get(5) or 30; step = max(1, int(round(fps * STEP)))
    total = cap.get(7) or 0
    W = int(cap.get(3)); H = int(cap.get(4))
    x0 = max(0, int(zone['cx'][0] - 0.5 * zone['hmed'])); x1 = min(W, int(zone['cx'][1] + 0.5 * zone['hmed']))
    y0 = max(0, int(zone['foot'][0] - 1.6 * zone['hmed'])); y1 = H
    out, i = [], 0
    while cap.grab():
        if i % step == 0:
            _, f = cap.retrieve()
            r = model.predict(f[y0:y1, x0:x1], classes=[0], conf=0.2, verbose=False, imgsz=320)[0]
            best = None
            for (a, b, c, d), cf in zip(r.boxes.xyxy.tolist(), r.boxes.conf.tolist()):
                a += x0; c += x0; b += y0; d += y0; h, w, cx = d - b, c - a, (a + c) / 2
                if zone['foot'][0] <= d <= zone['foot'][1] and h >= zone['hmin'] and h / w >= 1.4 \
                        and zone['cx'][0] <= cx <= zone['cx'][1]:
                    if best is None or cf > best[1]:
                        side = '' if zone['plate'] is None else ('R' if cx < zone['plate'] else 'L')
                        # 상의 색(유니폼): 박스 위쪽 20~45%, 가운데 50%
                        ty0, ty1 = int(b + 0.2 * h), int(b + 0.45 * h); tx0, tx1 = int(a + 0.25 * w), int(c - 0.25 * w)
                        patch = f[max(0, ty0):ty1, max(0, tx0):tx1]
                        col = cv2.cvtColor(patch.reshape(1, -1, 3), cv2.COLOR_BGR2LAB).reshape(-1, 3).mean(0).tolist() if patch.size else None
                        best = (side, cf, col)
            out.append((int(best is not None), best[0] if best else '', [round(x, 1) for x in best[2]] if best and best[2] else None))
            if tick and total: tick(min(1.0, i / total))
        i += 1
    return out



# 분석 단계가 전체에서 차지하는 구간(걸리는 시간 어림: 스코어보드 40초, 배터박스 40초, 타자 4~5분) — 상태 창의 진행 막대
READ, FIND = '스코어보드 읽는 중', '타자 찾는 중'


def sub_progress(on_progress, label, a, b):
    """단계 안의 진행(0~1)을 전체의 a~b 구간으로 옮겨 알린다. 들을 곳이 없으면 None"""
    if on_progress is None: return None
    return lambda f: on_progress(label, a + (b - a) * min(1.0, max(0.0, f)))


def analyze(path, on_progress=None):
    """on_progress(단계 이름, 0~1)는 진행을 알릴 때만 쓴다. 신호는 달라지지 않는다"""
    from ultralytics import YOLO
    model = YOLO('yolov8n.pt')
    part = lambda label, a, b: sub_progress(on_progress, label, a, b)
    pos = calibrate_scoreboard(path, tick=part(READ, 0, 0.05)); print('스코어보드 좌표', pos, flush=True)
    rows = extract_scoreboard(path, pos, tick=part(READ, 0.05, 0.11)); print('투구 감지', len(pitch_times(rows)), flush=True)
    zone = calibrate_batter(path, rows, model, tick=part(FIND, 0.11, 0.22))
    print('배터박스', {k: round(v, 1) if isinstance(v, float) else v for k, v in zone.items()}, flush=True)
    bat = detect_batter(path, zone, model, tick=part(FIND, 0.22, 1.0))
    for r, (b, s, c) in zip(rows, bat): r['batter'] = b; r['side'] = s; r['col'] = c
    return dict(pos=pos, zone=zone, rows=rows)



# ===== 1.5 영상 건강 검사 (정지 / 끊김 / 중간 시작·종료) =====
def health(rows):
    """반환: dict(freezes=[(s,e)], cuts=[dict(t, why, strong)], clock=[...], starts_mid, ends_mid)
    - 정지: 카메라 화면 변화량 fd가 거의 0으로 2초 이상
    - 끊김: (1) 화면 급변 + (2) 스코어보드 논리 위반 또는 경기시계 위상 이동. 둘 다면 strong
      경기시계는 1분마다 바뀌어서 정상이면 바뀌는 초(위상)가 일정. 영상이 빠지면 위상이 틀어진다.
    - 시계 위상만 바뀌고 화면이 이어지면 '시계 조정'으로 보고 무시"""
    t = [r['t'] for r in rows]; n = len(rows)
    fd = np.array([r.get('fd', -1) for r in rows]); td = np.array([r.get('td', -1) for r in rows])
    out = dict(freezes=[], cuts=[], clock=[], starts_mid=False, ends_mid=False)
    if (fd < 0).all(): return out
    med = float(np.median(fd[fd >= 0]))
    k = 0
    while k < n:
        if 0 <= fd[k] < 0.12:
            e = k
            while e < n and 0 <= fd[e] < 0.12: e += 1
            if (e - k) * STEP >= 2: out['freezes'].append((t[k], t[min(e, n - 1)]))
            k = e
        else: k += 1
    # (1) 화면 스파이크: 앞뒤 10초 대비 3배 이상 튄 단일 프레임 (고정 카메라라 끊겨도 크게 안 튐 -> 단독 판정 금지)
    spikes = {}
    for k in range(10, n - 10):
        nb = np.r_[fd[k-10:k-1], fd[k+2:k+11]]; nb = nb[nb >= 0]
        iso = fd[k+1] < fd[k] / 2 and fd[k-1] < fd[k] / 2   # 한 프레임만 튐(구름/조명 변화는 여러 프레임에 걸침)
        if len(nb) and iso and fd[k] >= 3 and fd[k] / max(float(np.median(nb)), 0.3) >= 3: spikes[k] = fd[k] / max(float(np.median(nb)), 0.3)
    # (2) 스코어보드 불가능 전이: 같은 반이닝에서 아웃 감소, 카운트 역행(0-0 리셋 제외), 카운트 3개 이상 급증
    key = lambda r: (r['top'], r['bot'], r['B'], r['S'], r['O'])
    ss = []; k = 0
    while k < n:
        e = k
        while e < n and key(rows[e]) == key(rows[k]): e += 1
        if e - k >= 3: ss.append((k, key(rows[k])))
        k = e
    viol = []
    for (ka, x), (kb, y) in zip(ss, ss[1:]):
        if x[:2] != y[:2] or x == y: continue
        dB, dS = y[2] - x[2], y[3] - x[3]
        if y[4] < x[4] or ((y[2], y[3]) != (0, 0) and (dB < 0 or dS < 0 or dB + dS >= 3)):
            viol.append((ka, kb))
    # (3) 경기시계 위상 이동 (1분마다 바뀌는 초가 달라짐)
    ticks = []
    for k in range(n):
        if td[k] > 8 and (not ticks or t[k] - ticks[-1] > 2): ticks.append(t[k])
    segs = []
    for x in ticks:
        ph = int(round(x)) % 60
        if segs and min(abs(ph - segs[-1]['ph']), 60 - abs(ph - segs[-1]['ph'])) <= 3: segs[-1]['n'] += 1; segs[-1]['e'] = x
        else: segs.append(dict(ph=ph, s=x, e=x, n=1))
    segs = [g for g in segs if g['n'] >= 3]
    shifts = [(a_['e'], b_['s']) for a_, b_ in zip(segs, segs[1:]) if min(abs(b_['ph'] - a_['ph']), 60 - abs(b_['ph'] - a_['ph'])) > 3]
    cand = []
    for ka, kb in viol:   # 불가능 전이 사이(또는 ±2초)에 스파이크가 있으면 끊김
        ks = [k for k in spikes if t[ka] - 2 <= t[k] <= t[kb] + 2]
        if ks: cand.append((t[max(ks, key=lambda q: spikes[q])], '스코어보드 불연속 + 화면 튐'))
    for a_, b_ in shifts:   # 시계가 어긋난 구간 안에서 가장 크게 튄 프레임
        ks = [k for k in spikes if a_ - 2 <= t[k] <= b_ + 2]
        if ks: cand.append((t[max(ks, key=lambda q: spikes[q])], '경기시계 어긋남 + 화면 튐'))
        else: out['clock'].append(dict(t=a_))
    # 경기시계가 1분 박자가 아닌 순간에 바뀌고 + 같은 순간 화면이 튀면 끊김 (60초 배수만큼 빠져서 위상은 그대로인 경우)
    if segs:
        for k in range(n):
            if td[k] <= 8: continue
            ref = min(segs, key=lambda g: 0 if g['s'] <= t[k] <= g['e'] else min(abs(t[k] - g['s']), abs(t[k] - g['e'])))
            d = min(abs(int(round(t[k])) % 60 - ref['ph']), 60 - abs(int(round(t[k])) % 60 - ref['ph']))
            if d > 3 and any(abs(q - k) <= 1 for q in spikes): cand.append((t[k], '경기시계 박자 밖 변화 + 화면 튐'))
    for a_, b_ in out['freezes']:   # 정지 직후 상태가 불가능하게 바뀌면 그동안 영상이 빠진 것
        if any(a_ - 2 <= t[kb] <= b_ + 5 for ka, kb in viol): cand.append((b_, '화면 정지 후 스코어보드 불연속'))
    for x, why in sorted(cand):
        if out['cuts'] and x - out['cuts'][-1]['t'] <= 10:
            if why not in out['cuts'][-1]['why']: out['cuts'][-1]['why'] += ' / ' + why
            continue
        out['cuts'].append(dict(t=x, why=why, strong=True))
    head = rows[:10]   # 첫 5초에 이미 아웃/카운트가 켜져 있으면 경기 중간부터 시작한 영상
    pt = pitch_times(rows)
    out['starts_mid'] = any(r['O'] > 0 or r['B'] + r['S'] > 0 for r in head) and bool(pt) and pt[0] < 60
    out['ends_mid'] = bool(rows[-1]['B'] + rows[-1]['S'] > 0 or rows[-1].get('batter') == 1)
    return out


# ===== 2. 타석 분할 =====
def _smooth_half(hs, minh):
    """공격 표시 (top, bot) 열에서 minh 샘플 미만으로 바뀌었다 돌아오는 구간과 (0,0)을 앞 상태로 메움"""
    hs = list(hs); n = len(hs); k = 0; last = hs[0]
    while k < n:
        e = k
        while e < n and hs[e] == hs[k]: e += 1
        if hs[k] != last and (e - k < minh and e < n or hs[k] == (0, 0)):
            for q in range(k, e): hs[q] = last
        else: last = hs[k]
        k = e
    return hs


def _fill_unlit_start(hs):
    """영상 처음에 공격 표시등이 둘 다 꺼진 구간은 처음 켜진 쪽의 반대 공격으로 본다.
    2/21 MBC청룡전: 기록원이 1회초에 초 버튼을 안 눌러 우리 1회 타석을 놓치고 이닝이 하나씩 밀렸다(비용 0.79).
    처음 켜진 쪽은 90초 넘게 이어진 첫 표시등이다(2/21은 꺼진 1회초 중간에 초 표시등이 10초 깜빡였다).
    진짜 반 이닝은 90초 안에 끝나지 않는다. 경기 전 장면이면 투구·타자가 없어 타석이 생기지 않는다"""
    if not hs or hs[0] != (0, 0): return hs
    k, n, need = 0, len(hs), int(90 / STEP_SEC)
    while k < n:
        e = k
        while e < n and hs[e] == hs[k]: e += 1
        if hs[k] != (0, 0) and e - k >= need:
            other = (0, 1) if hs[k][0] else (1, 0)
            return [other] * k + list(hs[k:])
        k = e
    return hs


def _fix_wrong_switch(hs, rows):
    """공격 표시를 도중에 넘기고 되돌리지 않은 반 이닝을 원래 공격에 붙인다. (공격 표시 열, 아웃 열)을 돌려준다.
    6/06 한강자이언츠전 1회말: 두 번째 아웃에서 표시를 상대로 넘겨 아웃 램프가 0으로 지워졌고, 10초 뒤 아웃 2개만 다시 켰다.
    남은 세 타석이 상대 2회로 넘어가 우리 1회 타석 11개가 모두 밀렸다(비용 0.34라 확인 필요에도 안 걸림).
    조건: 직전이 2아웃이 아닌데 넘어갔고, 20초 안에 투구 없이 아웃이 2개가 됨(진짜 반 이닝에서는 있을 수 없다).
    아웃 1개만 켜진 것은 첫 타자가 바로 아웃된 것일 수 있어 건드리지 않는다.
    끝은 그 2아웃이 0으로 지워지는 곳(진짜 세 번째 아웃). 거기서 90초 넘게 이어지지 않으면 판단하지 않는다"""
    hs = list(hs); outs = [r['O'] for r in rows]; n = len(hs)
    for k in range(2, n):
        if hs[k] == hs[k - 1] or (0, 0) in (hs[k], hs[k - 1]) or min(outs[k - 1], outs[k - 2]) == 2: continue
        end = next((q for q in range(k, n) if hs[q] != hs[k]), n)
        relit = None
        for q in range(k, min(end, k + int(20 / STEP_SEC))):
            if rows[q]['B'] or rows[q]['S']: break
            if outs[q] == 2: relit = q; break
        if relit is None: continue
        third = next((q for q in range(relit + 1, end - 1) if outs[q] == outs[q + 1] == 0), None)
        if third is None or (end - third) * STEP_SEC < 90: continue
        for q in range(k, third): hs[q] = hs[k - 1]
        for q in range(k, relit): outs[q] = 2      # 지워졌던 아웃을 채워, 넘긴 순간이 두 번째 아웃으로 읽히게 한다
    return hs, outs


def segment(rows, team_row, cuts=(), starts_mid=False, ends_mid=False, drop_foreign=True):
    n = len(rows); dt = STEP_SEC
    t = [r['t'] for r in rows]
    # 공격 표시등: 10초 미만으로 바뀌었다 돌아오는 건 기록원 실수로 보고 무시
    hs = _smooth_half([(r['top'], r['bot']) for r in rows], int(10 / dt))
    # 공수를 잘못 넘겼다가 되돌린 흔적(3/07 3회): A 공격이 아웃 1~2개에서 끝남 -> B 공격 -> 90초 미만 A -> B.
    # 진짜 반이닝은 3아웃으로 끝나고 90초 안에 끝나지도 않는다. 이때 가운데 B 구간은 A 공격의 연장으로 본다
    # (기록원이 버튼을 누르면 B/S/O가 같이 리셋되므로 아웃 리셋 여부만으로는 판단 불가)
    runs, k = [], 0
    while k < n:
        e = k
        while e < n and hs[e] == hs[k]: e += 1
        runs.append([k, e, hs[k]]); k = e
    for i in range(1, len(runs) - 2):
        (_, _, A), (k0, k1, B), (j0, j1, A2), (_, _, B2) = runs[i - 1], runs[i], runs[i + 1], runs[i + 2]
        if A == A2 and B == B2 and A != B and (j1 - j0) * dt < 90 and (k1 - k0) * dt < 600 \
                and min(rows[k0 - 1]['O'], rows[max(k0 - 2, 0)]['O']) >= 1:
            for q in range(k0, k1): hs[q] = A
    hs = _smooth_half(hs, int(10 / dt))
    hs, outs = _fix_wrong_switch(hs, rows)
    hs = _fill_unlit_start(hs)
    st = [(hs[i][0], hs[i][1], r['B'], r['S'], outs[i]) for i, r in enumerate(rows)]
    half = ['top' if s[0] else 'bot' if s[1] else None for s in st]
    bounds, pitch = [(0, '시작')], []
    for i in range(2, n):
        a, b = st[i-2], st[i]
        if st[i-1] != b or a == b:
            continue                                   # 1프레임 깜빡임 무시
        if (a[0], a[1]) != (b[0], b[1]): bounds.append((i, '이닝교대'))
        elif b[4] > a[4]: bounds.append((i, '아웃'))
        elif (b[2], b[3]) == (0, 0) and (a[2], a[3]) != (0, 0): bounds.append((i, '카운트리셋'))
        elif b[2] + b[3] > a[2] + a[3]: pitch.append(t[i])
    bounds.append((n - 1, '영상끝'))
    for c in cuts:   # 영상 끊김 지점은 무조건 타석 경계
        k = min(range(n), key=lambda q: abs(t[q] - c)); bounds.append((k, '영상끊김'))
    bounds = sorted(set(bounds), key=lambda b: (b[0], b[1] != '영상끊김'))
    dedup = []
    for b in bounds:
        if dedup and dedup[-1][0] == b[0]: continue
        dedup.append(b)
    bounds = dedup
    pres = [r['batter'] == 1 for r in rows]; side = [r['side'] for r in rows]
    PAs, inning, prev_half = [], 0, None
    for (i0, why0), (i1, why) in zip(bounds, bounds[1:]):
        h = half[min(i0 + 2, n - 1)]
        ps = [p for p in pitch if t[i0] < p <= t[i1]]
        idx = [i for i in range(i0, i1 + 1) if pres[i]]
        if not ps and len(idx) * dt < 6:
            continue
        if h == team_row and h != prev_half:
            inning += 1
        prev_half = h
        parts = [[]]
        for i in idx:
            if parts[-1] and t[i] - t[parts[-1][-1]] > GAP: parts.append([])
            parts[-1].append(i)
        parts = [p for p in parts if len(p) * dt >= MINPART] or [idx]
        merged = [parts[0]]
        for p in parts[1:]:   # 카운트가 리셋 없이 이어지면 같은 타자
            nxt = [j for j in range(p[0], i1 + 1) if j > 0 and st[j][2] + st[j][3] > st[j-1][2] + st[j-1][3]]
            if nxt and (st[nxt[0]-1][2], st[nxt[0]-1][3]) != (0, 0): merged[-1] = merged[-1] + p
            else: merged.append(p)
        parts = merged
        for k, p in enumerate(parts):
            last = k == len(parts) - 1
            a = t[p[0]] if p else t[i0]; z = t[p[-1]] if p else t[i1]
            pp = [x for x in ps if a - 10 <= x <= (t[i1] if last else z + 5)]
            # 시작점: 첫 투구(없으면 마지막 타자 감지) 직전까지 15초 이내로 이어진 타자 감지 구간의 처음
            anchor = pp[0] if pp else z
            run = [i for i in p if t[i] <= anchor] or p[:1]
            k = len(run) - 1
            while k > 0 and t[run[k]] - t[run[k-1]] <= 15: k -= 1
            start = t[run[k]] - PRE if run else a - PRE
            start = max(t[i0], start, anchor - 90)                    # 이닝 첫 타석 연습투구 최대 컷
            if pp and pp[0] < start + 3: start = max(t[i0], pp[0] - 15)
            end = max(t[i1] + 3, z + POST) if last else z + POST
            end = min(end, t[i1] + 20)
            if last and why == '이닝교대': end = min(end, z + POST + 5)
            sides = [side[i] for i in p if side[i]]
            PAs.append(dict(half=h, inning=inning if h == team_row else None,
                            start=round(start, 1), end=round(end, 1), pitches=len(pp),
                            side=max(set(sides), key=sides.count) if sides else '?',
                            result=why if last else '비전분할',
                            after_cut=(k == 0 and (why0 == '영상끊김' or (i0 == 0 and starts_mid))),
                            before_cut=(last and (why == '영상끊김' or (why == '영상끝' and ends_mid))),
                            check='' if (last and len(parts) == 1) else '확인필요'))
    # 끊김/정지 직후 카운트가 0-0이 아니고 직전 카운트에서 이어지면 같은 타석의 뒷부분(continues)
    def count_at(tt, before):
        ks = [k for k in range(n) if (t[k] < tt if before else t[k] >= tt)]
        k = ks[-1] if before else (ks[0] if ks else None)
        if k is None: return None
        return (st[k][2], st[k][3])
    for p in PAs:
        if p.get('after_cut'):
            c0 = count_at(p['start'] + PRE + 0.5, False); cb = count_at(p['start'] + PRE - 0.5, True)
            # 경계 직후 몇 초 안에서 카운트가 처음 바뀌기 전 상태
            kk = [k for k in range(n) if p['start'] <= t[k] <= p['start'] + 20]
            first = next(((st[k][2], st[k][3]) for k in kk if (st[k][2], st[k][3]) != (0, 0)), None)
            prevc = next(((st[k][2], st[k][3]) for k in reversed(range(n)) if t[k] < p['start'] - 1 and (st[k][2], st[k][3]) != (0, 0)), None)
            p['continues'] = bool(first and prevc and first[0] >= prevc[0] and first[1] >= prevc[1] and sum(first) - sum(prevc) <= 4
                                  and kk and (st[kk[0]][2], st[kk[0]][3]) != (0, 0))
    # 첫 투구 전(경기 시작 전 스코어보드 테스트, 연습) 구간은 버린다
    if pitch:
        PAs = [p for p in PAs if p['end'] > pitch[0] - 30]
        for p in PAs: p['start'] = max(p['start'], pitch[0] - 60)
    # 유니폼 색: 우리 공격 타석들의 상의 색 중앙값 vs 상대 공격 타석들의 중앙값.
    # 우리 공격으로 표시됐는데 상대 유니폼에 더 가까우면 기록원이 공격 표시를 잘못 켠 구간(foreign)
    for p in PAs:
        cs = [r['col'] for r in rows if p['start'] <= r['t'] <= p['end'] and r.get('batter') == 1 and r.get('col')]
        p['col'] = np.median(np.array(cs), axis=0).tolist() if len(cs) >= 6 else None
    cm = [p['col'] for p in PAs if p['half'] == team_row and p['col']]
    co = [p['col'] for p in PAs if p['half'] not in (team_row, None) and p['col']]
    if len(cm) >= 5 and len(co) >= 5:
        cm, co = np.median(np.array(cm), axis=0), np.median(np.array(co), axis=0)
        sep = float(np.linalg.norm(cm - co))
        for p in PAs:
            if p['col'] and sep > 12:
                dm = float(np.linalg.norm(np.array(p['col']) - cm)); do = float(np.linalg.norm(np.array(p['col']) - co))
                p['foreign'] = do < dm
    mine = [p for p in PAs if p['half'] == team_row]
    # 햇빛/그늘 때문에 타석 하나 단위 색 판정은 흔들림 -> 반 이닝 단위로 판단:
    # 우리 공격 반 이닝인데 타석 60% 이상이 상대 유니폼이면 기록원이 공격 표시를 잘못 켠 것 -> 통째로 버림
    # 단, 직전 반이닝이 정상(2아웃 램프 상태에서 교대)으로 끝났으면 버리지 않는다: 잘못 켠 구간은 3아웃 전에 넘어간다
    # (8/1 1:40: 상대 공격 1아웃에서 넘어감). 2025-07-05는 1회 햇빛에 우리 상의가 밝게 찍혀 정상 반이닝이 버려졌었음
    def normal_switch(p0):
        k = next((q for q in range(n) if t[q] >= p0['start']), n - 1)
        while k > 0 and hs[k - 1] == hs[k]: k -= 1
        return k >= 2 and min(rows[k - 1]['O'], rows[k - 2]['O']) == 2
    # drop_foreign=False: 상대 쪽 타석(우리 유니폼 기준으로 맞춘 규칙이라 상대 줄에선 진짜 반 이닝을 버림)
    drop = set()
    for inn in ({p['inning'] for p in mine} if drop_foreign else ()):
        g = [p for p in mine if p['inning'] == inn]
        if len(g) >= 2 and sum(1 for p in g if p.get('foreign')) / len(g) >= 0.6 and not normal_switch(g[0]): drop.add(inn)
    if drop: print('상대 유니폼으로 보여 제외한 반 이닝 시각:', [hms(p['start']) for p in mine if p['inning'] in drop])
    mine = [p for p in mine if p['inning'] not in drop]
    for p in mine: p['foreign'] = False
    # 이닝 번호 다시 매기기(버린 구간 반영)
    k, prev = 0, None
    for p in mine:
        if p['inning'] != prev: k += 1; prev = p['inning']
        p['inning'] = k
    return mine



# ===== 3. 기록지 정렬 (Metros 사이트 경기 페이지) =====

OUT_KW = ['삼진', '플', '땅', '직', '병', '희', '아웃']

def classify(res):
    if '실' in res: return 'reach'
    return 'out' if any(k in res for k in OUT_KW) else 'reach'

def parse_record(url_or_html, team='Metros'):
    s = url_or_html
    if s.startswith('http'):
        s = urllib.request.urlopen(urllib.request.Request(s, headers={'User-Agent': 'Mozilla/5.0'})).read().decode('utf-8')
    s = s[:s.find('self.__next_f')] if 'self.__next_f' in s else s
    sec = re.search(r'<section aria-labelledby="team-[^"]+"[^>]*><h2[^>]*>' + re.escape(team) + r'.*?</section>', s, re.S).group(0)
    ol = re.search(r'<h3[^>]*>타자</h3>\s*<ol.*?</ol>', sec, re.S).group(0)
    pas, slot = [], 0
    for li in re.findall(r'<li data-player-id.*?</li>', ol, re.S):
        m = re.search(r'tabular-nums">(\d+)<!-- -->\. </span>', li)
        if m: slot = int(m.group(1))
        name = html.unescape(re.search(r'href="/players/[^"]+">([^<]+)</a>', li).group(1))
        num = re.search(r'#<!-- -->(\d+)', li)
        for inn, body in re.findall(r'<span class="whitespace-nowrap">(\d+)<!-- -->회<!-- --> (.*?)</span>(?=<span class="text-ink-subtle">|</p>)', li, re.S):
            res = re.sub(r'<[^>]+>', '', body).replace('<!-- -->', '').strip()
            main = res.split('·')[0]
            pas.append(dict(slot=slot, name=name, num=num.group(1) if num else '', inning=int(inn), result=res, kind=classify(main)))
    # 이닝 안에서 타순 순서로 정렬 (이전 이닝 마지막 타순 다음부터)
    nslots = max(p['slot'] for p in pas)
    seq, last = [], 0
    for inn in sorted({p['inning'] for p in pas}):
        ps = [p for p in pas if p['inning'] == inn]
        occ = {}
        for p in ps:   # 한 이닝에 같은 타순이 두 번(타자일순) 나오면 두 번째는 한 바퀴 뒤
            p['_round'] = occ.get(p['slot'], 0); occ[p['slot']] = p['_round'] + 1
        ps.sort(key=lambda p: (p['slot'] - last - 1) % nslots + nslots * p['_round'])
        seq += ps; last = ps[-1]['slot']
    return seq

def seg_kind(d):
    if d.get('before_cut'): return 'unk'   # 끊김/종료로 결과 장면이 잘린 타석은 결과를 모름
    r = d['result']
    if r == '아웃': return 'out'
    if r == '카운트리셋': return 'reach'
    if r in ('이닝교대', '영상끝'): return 'end'
    return 'unk'

def cost11(dk, ek):
    if dk == ek: return 0
    if dk == 'end': return 0 if ek == 'out' else 0.7
    if dk == 'unk': return 0.4
    return 1.5

def align_inning(D, E, split_at, side_of, part_side, split_pen=lambda d, x: 0, SIDE=0.6, INN=0.0):
    """D: 영상에서 찾은 타석, E: 기록지 타석. 1:1 / 2:1 병합 / 1:2 분할 / 건너뛰기 DP.
    side_of(이름): 앞 이닝에서 배운 좌/우타, part_side(s,e): 그 구간 타자 좌/우"""
    def sc(side, e, d=None):
        k = side_of(e['name']); w = SIDE
        if isinstance(k, tuple): k, w = k            # (좌우, 가중치): 이번 경기 증거 0.6, DB 0.3
        c = w if (k and side and side != k) else 0
        if INN and d is not None and d.get('inning') != e['inning']: c += INN
        return c
    INF = 1e9; n, m = len(D), len(E)
    C = [[INF] * (m + 1) for _ in range(n + 1)]; P = [[None] * (m + 1) for _ in range(n + 1)]
    C[0][0] = 0
    for i in range(n + 1):
        for j in range(m + 1):
            c = C[i][j]
            if c >= INF: continue
            opts = []
            fx = lambda d: 2.0 if d.get('foreign') else 0.0   # 상대 유니폼 타석을 우리 타자에 붙이면 벌점
            if i < n and j < m:
                opts.append((i+1, j+1, cost11(seg_kind(D[i]), E[j]['kind']) + sc(D[i]['side'], E[j], D[i]) + fx(D[i])
                             + (2.0 if D[i].get('continues') else 0), '1:1', None))   # 앞 타석의 뒷부분을 새 타자로 보지 않음
            if i + 1 < n and j < m:   # 끊김/정지를 사이에 둔 병합: 카운트가 이어지면 거의 공짜, 아니면 벌점 0.8
                sd = part_side(D[i]['start'], D[i+1]['end'])
                mc = (0.2 if D[i+1].get('continues') else 1.8) if D[i].get('before_cut') else 1.0
                opts.append((i+2, j+1, mc + cost11(seg_kind(D[i+1]), E[j]['kind']) + sc(sd, E[j], D[i+1]) + fx(D[i]) + fx(D[i+1]), '병합', None))
            if i < n and j + 1 < m:
                cut = split_at(D[i])
                s1, s2 = part_side(D[i]['start'], cut), part_side(cut, D[i]['end'])
                opts.append((i+1, j+2, 1.2 + (0.6 if D[i].get('before_cut') else 0) + split_pen(D[i], cut) + cost11(seg_kind(D[i]), E[j+1]['kind']) + sc(s1, E[j], D[i]) + sc(s2, E[j+1], D[i]) + fx(D[i]), '분할', cut))
            if i < n: opts.append((i+1, j, 0.3 if D[i].get('foreign') else 2.0, '노이즈', None))
            # 영상 끊김/중간 시작·종료 옆에서는 '영상에 없는 타석'이 자연스러움 -> 싸게
            gap = (i > 0 and D[i-1].get('before_cut')) or (i < n and D[i].get('after_cut')) or (n == 0)
            if j < m: opts.append((i, j+1, 1.3 if gap else 3.0, '누락', None))
            for a, b, k, op, x in opts:
                if c + k < C[a][b] - 1e-9: C[a][b] = c + k; P[a][b] = (i, j, op, x)
    out, i, j = [], n, m
    while (i, j) != (0, 0):
        pi, pj, op, x = P[i][j]
        if op == '1:1': out.append(dict(D[pi], **_tag(E[pj]), align='1:1'))
        elif op == '병합':
            a, b = D[pi], D[pi+1]
            out.append(dict(b, start=a['start'], pitches=a['pitches'] + b['pitches'],
                            side=part_side(a['start'], b['end']), **_tag(E[pj]), align='병합(2→1)'))
        elif op == '분할':
            d = D[pi]
            out.append(dict(d, start=x - 3, side=part_side(x, d['end']), **_tag(E[pj+1]), align='분할(1→2)'))
            out.append(dict(d, end=x + 5, side=part_side(d['start'], x), result='비전분할', **_tag(E[pj]), align='분할(1→2)'))
        elif op == '누락': out.append(dict(_tag(E[pj]), start=None, end=None, side='', result='', align='영상에서 못 찾음'))
        i, j = pi, pj
    out.reverse()
    return out, C[n][m]

def _tag(e):
    return dict(batter=e['name'], num=e['num'], slot=e['slot'], rec_inning=e['inning'], rec_result=e['result'], kind=e['kind'])

def make_splitter(rows):
    """타석 하나에 타자 2명이 섞였을 때 자를 지점.
    1.5초 이상 연속 감지만 '타자 있음'으로 보고, 앞뒤 모두 5초 이상 타자가 있었던 빈 구간 중 가장 긴 곳의 가운데"""
    t = [r['t'] for r in rows]; raw = [r['batter'] == 1 for r in rows]; n = len(rows)
    pres = [False] * n; k = 0
    while k < n:
        if raw[k]:
            e = k
            while e < n and raw[e]: e += 1
            if e - k >= 3:
                for q in range(k, e): pres[q] = True
            k = e
        else: k += 1
    def split_at(d):
        idx = [k for k in range(n) if d['start'] <= t[k] <= d['end']]
        runs, cur = [], None
        for k in idx:
            if pres[k]:
                if cur and t[k] - cur[1] <= 1.0: cur[1] = t[k]; cur[2] += 1
                else: cur = [t[k], t[k], 1]; runs.append(cur)
        best, cut = 0, (d['start'] + d['end']) / 2
        for q in range(1, len(runs)):
            before = sum(r[2] for r in runs[:q]) * 0.5; after = sum(r[2] for r in runs[q:]) * 0.5
            g = runs[q][0] - runs[q-1][1]
            if before >= 5 and after >= 5 and g > best: best, cut = g, (runs[q-1][1] + runs[q][0]) / 2
        return cut
    return split_at

def align(pas, record, rows, mode='auto', known_sides=None):
    """mode: inning(이닝별 정렬) / global(경기 전체 정렬, 이닝 불일치는 벌점) / auto(둘 중 비용 낮은 쪽)"""
    if mode == 'auto':
        a = align(pas, record, rows, 'inning', known_sides); b = align(pas, record, rows, 'global', known_sides)
        return a if a[1] <= b[1] + 0.5 else b
    sp = make_splitter(rows)
    def part_side(a, b):
        v = [r['side'] for r in rows if a <= r['t'] <= b and r['batter'] == 1 and r['side']]
        return max(set(v), key=v.count) if v else ''
    def split_pen(d, cut):
        # 자른 뒤 첫 투구가 0-0에서 시작하지 않으면(카운트가 이어지면) 같은 타자일 가능성이 큼
        for k, r in enumerate(rows):
            if cut < r['t'] <= d['end'] and k:
                a = rows[k-1]
                if r['B'] + r['S'] > a['B'] + a['S']:
                    return 1.0 if (a['B'], a['S']) != (0, 0) else 0
        return 0
    groups = ([(sorted({p['inning'] for p in pas} | {e['inning'] for e in record}))] if mode == 'global' else
              [[i] for i in sorted({p['inning'] for p in pas} | {e['inning'] for e in record})])
    known = dict(known_sides or {})   # 다른 경기에서 쌓은 선수별 좌/우타 (약한 힌트)
    ingame = {}                       # 이번 경기에서 확인된 좌/우타 (강한 힌트, 스위치히터 대응)
    def side_of(nm):
        if nm in ingame: return (ingame[nm], 0.6) if ingame[nm] else None
        return (known[nm], 0.3) if nm in known else None
    for rnd in range(2):   # 1회차: DB만 약하게 -> 이번 경기 1:1 타석에서 선수별 좌우 학습 -> 2회차 재정렬
        res, total = [], 0
        for g in groups:
            D = [p for p in pas if p['inning'] in g]; E = [e for e in record if e['inning'] in g]
            o, c = align_inning(D, E, sp, side_of, part_side, split_pen, INN=0.5 if mode == 'global' else 0.0)
            res += o; total += c
        votes = {}
        for p in res:
            if p['align'] == '1:1' and p.get('side') in ('L', 'R') and cost11(seg_kind(p), p['kind']) <= 0.4:
                votes.setdefault(p['batter'], []).append(p['side'])
        ingame = {}
        for k, v in votes.items():
            top = max(set(v), key=v.count)
            if v.count(top) / len(v) >= 0.67: ingame[k] = top        # 이번 경기에서 대부분 한쪽
            elif len(v) >= 2: ingame[k] = None                         # 이번 경기 안에서도 섞임(투수 교체 등) -> 벌점 없음
    learned = {k: v for k, v in ingame.items() if v}
    return res, total, learned


# ===== 3.5 다른 영상으로 옮기기 (같은 경기를 다른 카메라로 찍은 영상, 예: 메트로스 채널) =====
# 메트로스 채널 영상은 스코어보드 오버레이가 없어 직접 분석이 안 된다.
# 대신 GSBSA 중계에서 구한 타석 시각을 오디오(타구음·함성·심판 콜)로 맞춰 옮긴다.
# 10/24 실측: 오프셋 +155.7초 일정, 100분에 0.3초 선형 드리프트(기기 시계 차이), 구간 z 27~103.
ENV_HZ = 100                     # 오디오 onset 포락선 샘플링 (10ms 정밀도)
SYNC_WIN, SYNC_STEP = 120, 30    # 초: 미러 영상을 이 창으로 잘라 원본 전체와 상호상관
SYNC_MIN_Z = 12                  # 강한 창: 구간으로 인정하려면 이런 창이 2개 이상 있어야 함 (엇갈린 쌍 최대 11.3)
SYNC_WEAK_Z = 6                  # 약한 창: 같은 오프셋으로 이어지면 구간에 포함(3/07·9/06 녹화는 맞는 창 대부분이 z 6~12)
SYNC_JUMP = 0.5                  # 초: 오프셋이 이만큼 넘게 다르면 다른 구간(끊김/편집)
SYNC_MIN_SPAN = 240              # 초: 구간으로 인정할 최소 길이. 창이 겹쳐서(120초 창, 30초 간격) 큰 소리 하나가
                                 #     연속 4창에 같은 가짜 오프셋을 만들 수 있으므로 서로 안 겹치는 창 2개 이상의 증거를 요구

SYNC_MOTION_MIN_Z, SYNC_MOTION_JUMP = 8, 1.0   # 화면 움직임 동기화(원본 오디오 무음일 때). 신호가 약해 기준을 낮추고
                                                # 1초 흔들림 허용. 실측: 진짜 쌍 z 중앙 10, 엇갈린 쌍 최대 9.3이지만 구간 0개
                                                # (오프셋이 이어지는 창이 없음). 오디오 대비 0.7초 치우침(10/24)


def audio_env(path, sr=8000):
    """오디오 -> 100Hz onset 강도 (로그 에너지 상승분 - 0.5초 이동평균). 마이크/음량이 달라도 '소리가 터진 순간'은 같다"""
    pcm = subprocess.run([ffmpeg_exe(), '-loglevel', 'error', '-i', path, '-ac', '1', '-ar', str(sr), '-f', 's16le', '-'],
                         check=True, capture_output=True).stdout
    x = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
    hop = sr // ENV_HZ; n = len(x) // hop
    e = np.log1p((x[:n * hop].reshape(n, hop) ** 2).mean(1))
    on = np.maximum(np.diff(e, prepend=e[:1]), 0)
    return on - np.convolve(on, np.ones(ENV_HZ // 2) / (ENV_HZ // 2), 'same')



def video_env(path, fps=10, w=160, h=90):
    """영상 -> 100Hz 화면 움직임 포락선 (10fps 프레임 차이, 위 20%는 스코어보드 오버레이라 제외, 5초 추세 제거).
    카메라 위치가 달라도 투구·스윙·주루 때 화면 전체 움직임이 같이 커진다"""
    p = subprocess.Popen([ffmpeg_exe(), '-loglevel', 'error', '-i', path, '-vf', f'fps={fps},scale={w}:{h},format=gray',
                          '-f', 'rawvideo', '-'], stdout=subprocess.PIPE)
    prev, d = None, []
    while True:
        b = p.stdout.read(w * h * 256)
        if not b: break
        fr = np.frombuffer(b, np.uint8)[:len(b) // (w * h) * w * h].reshape(-1, h, w)[:, h // 5:].astype(np.int16)
        if prev is not None: fr = np.concatenate([prev[None], fr])
        if len(fr) > 1: d.extend(np.abs(np.diff(fr, axis=0)).mean((1, 2)).tolist())
        prev = fr[-1]
    p.wait()
    x = np.log1p(np.array(d, np.float32)); x = x - np.convolve(x, np.ones(5 * fps) / (5 * fps), 'same')
    return np.repeat(x, ENV_HZ // fps)


def sync_windows(src, dst):
    """미러(dst)를 SYNC_WIN 창으로 잘라 원본(src) 전체와 상호상관 -> [(미러 창 시작 s, 오프셋 L(g = m + L), 피크 z)]"""
    W, S = SYNC_WIN * ENV_HZ, SYNC_STEP * ENV_HZ
    if len(dst) < W or len(src) < W: return []
    nfft = 1 << int(np.ceil(np.log2(len(src) + W)))
    F = np.fft.rfft(src, nfft); out = []
    for s in range(0, len(dst) - W + 1, S):
        w = dst[s:s + W]
        if w.std() == 0: continue
        c = np.fft.irfft(np.conj(np.fft.rfft(w, nfft)) * F, nfft)[:len(src) - W + 1]   # c[k] = sum w[t] src[k+t]
        k = int(c.argmax())
        out.append((s / ENV_HZ, (k - s) / ENV_HZ, float((c[k] - c.mean()) / (c.std() + 1e-9))))
    return out


def sync_map(src, dst, wins=None, min_z=SYNC_MIN_Z, jump=SYNC_JUMP, weak_z=SYNC_WEAK_Z):
    """src(원본, GSBSA) / dst(미러) onset 포락선 -> 구간 목록 [{m0, m1, a, b, n}]
    각 구간에서 원본 시각 g = m + a + b*m (m = 미러 시각, 초). 오프셋이 같은 창끼리 묶어(사이에 낀 외톨이 오매칭은 건너뜀)
    1차식으로 맞춘다. 원본 끊김·미러 편집이 있으면 구간이 여러 개가 된다. 확신 없는 구간은 버린다(= 미러에 없음 처리)."""
    wins = [w for w in (sync_windows(src, dst) if wins is None else wins) if w[2] >= min(weak_z, min_z)]
    groups = []
    for w in wins:
        g = next((g for g in reversed(groups[-3:])        # 멀리 떨어진 창끼리 우연히 같은 오프셋이면 묶지 않음
                  if abs(w[1] - g[-1][1]) <= jump and w[0] - g[-1][0] <= 4 * SYNC_STEP), None)
        if g is not None: g.append(w)
        else: groups.append([w])
    groups = sorted((g for g in groups if g[-1][0] - g[0][0] + SYNC_WIN >= SYNC_MIN_SPAN
                     and sum(w[2] >= min_z for w in g) >= 2), key=lambda g: g[0][0])
    merged = []
    for g in groups:    # 사이에 약한 창이 끼어 끊겼을 뿐 오프셋이 같은 이웃 구간은 하나로
        if merged and abs(np.median([x[1] for x in g[:3]]) - np.median([x[1] for x in merged[-1][-3:]])) <= jump \
                and g[0][0] >= merged[-1][-1][0]:
            merged[-1] = merged[-1] + g
        else: merged.append(g)
    groups = merged
    segs = []
    for g in groups:
        m = np.array([x[0] + SYNC_WIN / 2 for x in g]); L = np.array([x[1] for x in g])
        b, a = np.polyfit(m, L, 1) if np.ptp(m) > 600 else (0.0, float(np.median(L)))
        segs.append(dict(m0=g[0][0], m1=g[-1][0] + SYNC_WIN, a=float(a), b=float(b), n=len(g)))
    segs.sort(key=lambda s: s['m0'])
    keep = []
    for s in segs:      # 미러 시각이 크게 겹치는 두 구간 = 하나는 가짜 -> 창이 많은 쪽
        if keep and s['m0'] < keep[-1]['m1'] - SYNC_WIN:
            if s['n'] > keep[-1]['n']: keep[-1] = s
            continue
        keep.append(s)
    for s in keep:      # 원본 시각 범위
        s['g0'], s['g1'] = _to_g(s, s['m0']), _to_g(s, s['m1'])
    for p, q in zip(keep, keep[1:]):
        # 붙어 있거나, 10분 이하 틈인데 오프셋 차이가 2초 이하(메트로스 카메라 파일 이음매 ~1초)면 경계를 조각 단위로 찾아 틈을 메움
        if q['m0'] - p['m1'] <= SYNC_WIN or (q['m0'] - p['m1'] <= 600 and abs(_to_g(q, q['m0']) - _to_g(p, q['m0'])) <= 2):
            _boundary(src, dst, p, q)
    return keep


def _to_g(s, m): return m + s['a'] + s['b'] * m
def _to_m(s, g): return (g - s['a']) / (1 + s['b'])


def _change_point(ts, d):
    """조각별 (p가 맞는 정도 - q가 맞는 정도) -> '앞은 p, 뒤는 q'가 가장 잘 맞는 경계"""
    k = int(np.argmax(np.concatenate([[0], np.cumsum(d)])))
    return float(ts[k]) if k < len(ts) else float(ts[-1])


def _boundary(src, dst, p, q, step=5):
    """이웃한 두 구간의 정확한 경계. 120초 창 단위로는 경계가 최대 2분 흐리므로 경계 근처를 5초 조각으로 나눠
    p 오프셋과 q 오프셋 중 어느 쪽이 더 맞는지 본다. 미러 쪽 경계(미러 편집 지점)와 원본 쪽 경계(원본 끊김 지점)를
    따로 구한다: 원본 끊김이면 그 사이 미러 장면은 원본에 없고, 미러 편집이면 그 사이 원본 장면이 미러에 없다.
    원본 시각은 '원본 범위'와 '미러 범위'를 둘 다 만족하는 구간으로만 옮기므로 어느 쪽 공백에도 잘못 붙지 않는다."""
    n = step * ENV_HZ

    def dot(i, j):
        if i < 0 or j < 0 or i + n > len(dst) or j + n > len(src): return 0.0
        return float(np.dot(dst[i:i + n], src[j:j + n]))
    lo, hi = max(p['m0'], min(p['m1'], q['m0']) - SYNC_WIN), min(q['m1'], max(p['m1'], q['m0']) + SYNC_WIN)
    ts = np.arange(lo, hi - step, step)
    if len(ts) >= 2:
        d = [dot(int(t * ENV_HZ), int(round(_to_g(p, t) * ENV_HZ))) - dot(int(t * ENV_HZ), int(round(_to_g(q, t) * ENV_HZ))) for t in ts]
        p['m1'] = q['m0'] = _change_point(ts, d)
    glo, ghi = min(_to_g(p, lo), _to_g(q, lo)), max(_to_g(p, hi), _to_g(q, hi))
    gs = np.arange(glo, ghi - step, step)
    if len(gs) >= 2:
        d = [dot(int(round(_to_m(p, g) * ENV_HZ)), int(g * ENV_HZ)) - dot(int(round(_to_m(q, g) * ENV_HZ)), int(g * ENV_HZ)) for g in gs]
        p['g1'] = q['g0'] = _change_point(gs, d)
    if abs(_to_g(q, p['m1']) - _to_g(p, p['m1'])) <= 2:   # 이음매(2초 이하): 두 오프셋이 거의 같아 원본 쪽 경계는 못 가림 -> 미러 경계에 맞춤
        p['g1'] = q['g0'] = _to_g(p, p['m1'])


def map_time(segs, g):
    """원본 시각 g -> (미러 시각, 구간 번호). 원본 범위·미러 범위를 모두 만족하는 구간이 없으면 (None, None)"""
    for i, s in enumerate(segs):
        m = _to_m(s, g)
        if s['g0'] <= g <= s['g1'] and s['m0'] <= m <= s['m1']: return m, i
    # 오프셋 2초 이하 이음매(카메라 파일 이음 등)에서는 원본·미러 경계가 따로 정해져 수 초 틈이 생길 수 있음 -> 5초까지 허용
    for i, s in enumerate(segs):
        m = _to_m(s, g)
        if s['g0'] - 5 <= g <= s['g1'] + 5 and s['m0'] - 5 <= m <= s['m1'] + 5:
            nb = segs[i - 1] if (g < s['g0'] or m < s['m0']) and i > 0 else segs[i + 1] if i + 1 < len(segs) and (g > s['g1'] or m > s['m1']) else None
            if nb is not None and abs((_to_g(nb, m) - m) - (_to_g(s, m) - m)) <= 2: return m, i
    return None, None


def fill_segments(segs, extra, min_len=60):
    """segs(오디오)가 덮지 못한 미러 구간을 extra(화면 움직임) 구간으로 메운다. 겹치는 부분은 오디오 우선"""
    out = [dict(s) for s in segs]
    for e in extra:
        pieces = [(e['m0'], e['m1'])]
        for s in segs:
            nxt = []
            for a, b in pieces:
                if s['m1'] <= a or s['m0'] >= b: nxt.append((a, b)); continue
                if a < s['m0']: nxt.append((a, s['m0']))
                if s['m1'] < b: nxt.append((s['m1'], b))
            pieces = nxt
        for a, b in pieces:
            if b - a >= min_len:
                out.append(dict(e, m0=a, m1=b, g0=_to_g(e, a), g1=_to_g(e, b)))
    return sorted(out, key=lambda s: s['m0'])


def mirror_pas(pas, segs):
    """타석 목록의 start/end를 미러 시각으로. 한쪽만 옮겨지거나 서로 다른 구간에 떨어지면 표시"""
    out = []
    for p in pas:
        q = dict(p); q['m_start'] = q['m_end'] = None; q['m_issue'] = ''
        if p.get('start') is not None:
            dur = p['end'] - p['start']
            (ms, i), (me, j) = map_time(segs, p['start']), map_time(segs, p['end'])
            if ms is None and me is None: q['m_issue'] = '미러 영상에 없음'
            elif ms is None or me is None:
                q['m_issue'] = '미러 영상 시작/끝/편집에 걸침: 일부만 있을 수 있음'
                q['m_start'], q['m_end'] = (max(0.0, me - dur), me) if ms is None else (ms, ms + dur)
            elif i != j and abs((_to_g(segs[j], me) - me) - (_to_g(segs[i], ms) - ms)) > 2:
                q['m_issue'] = ('원본 끊김 구간 포함(미러에는 있음): 길이가 다름' if me > ms else
                                '미러 편집에 걸침: 확인필요')
                q['m_start'], q['m_end'] = (ms, me) if me > ms else (ms, ms + dur)
            else: q['m_start'], q['m_end'] = ms, me     # 같은 구간이거나 2초 이하 이음매(카메라 파일 이음 등)
            k = i if i is not None else j
            if k is not None: q['m_sync'] = segs[k].get('sync', '')
        out.append(q)
    return out


def download_mirror(url, out, res):
    a = os.path.join(out, 'audio.m4a'); v = os.path.join(out, f'source_{res}p.mp4')
    if not os.path.exists(a):
        ytdl(['--no-progress', '-f', '140/bestaudio', '-o', a, url])
    if res and not os.path.exists(v):
        ytdl(['--no-progress', '--ffmpeg-location', ffmpeg_exe(),
            '-f', f'bv*[height<={res}][vcodec^=avc1]+140/bv*[height<={res}][ext=mp4]+140/b[height<={res}]', '--merge-output-format', 'mp4', '-o', v, url])
    return a, v


def read_pa_csv(p):
    """이미 만든 pa_list.csv -> 타석 목록 (재분석 없이 미러만 할 때)"""
    def sec(x):
        if not x: return None
        h, m_, s = map(int, x.split(':')); return h * 3600 + m_ * 60 + s
    pas = []
    for r in csv.DictReader(open(p, encoding='utf-8-sig')):
        pas.append(dict(rec_inning=r['inning'], slot=r['slot'], batter=r['batter'], rec_result=r['result'], side=r['side'],
                        start=sec(r['start']), end=sec(r['end']), align=r['align'], issue=r['video_issue'], file=r['file']))
    return pas


# ===== 4. 실행 =====
def hms(x):
    x = int(x); return f'{x // 3600}:{x % 3600 // 60:02d}:{x % 60:02d}'


def load_db(p):
    try: return json.load(open(p, encoding='utf-8'))
    except Exception: return {}


def update_db(p, db, res):
    for q in res:
        if q.get('side') in ('L', 'R') and q.get('align') == '1:1':
            c = db.setdefault(q['batter'], {'L': 0, 'R': 0}); c[q['side']] += 1
    json.dump(db, open(p, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)


def db_sides(db, switch=()):
    """DB -> 좌/우 확정 선수만. 스위치히터(수동 지정, DB의 switch 표시, 소수쪽 25% 이상)는 빼서 좌우 벌점 없음"""
    out = {}
    for k, c in db.items():
        if k in switch or c.get('switch'): continue
        tot = c.get('L', 0) + c.get('R', 0)
        if tot >= 3:
            s = 'L' if c.get('L', 0) > c.get('R', 0) else 'R'
            if c[s] / tot >= 0.75: out[k] = s
    return out


def switch_hitters(db):
    return sorted(k for k, c in db.items() if c.get('switch') or
                  (c.get('L', 0) + c.get('R', 0) >= 4 and min(c.get('L', 0), c.get('R', 0)) / (c.get('L', 0) + c.get('R', 0)) >= 0.25))


def mask_long_freezes(rows, hl, MIN=20):
    """20초 이상 정지는 그 사이 장면이 없는 것 = 끊김과 같음. 정지 구간의 타자/스코어보드 신호를 지우고 양 끝을 경계로"""
    extra = []; rows = [dict(r) for r in rows]
    for a, b in hl['freezes']:
        if b - a < MIN: continue
        extra += [a, b]
        for r in rows:
            if a <= r['t'] < b: r['batter'] = 0; r['side'] = ''; r['col'] = None
    return rows, extra


def print_health(h):
    print('[영상 상태]', '정지', len(h['freezes']), '곳', [f'{hms(a)}({b - a:.0f}s)' for a, b in h['freezes']][:10])
    for c in h['cuts']: print('  끊김 의심', hms(c['t']), c['why'], '(확실)' if c['strong'] else '(약함)')
    if h['clock']: print('  경기시계만 어긋남(화면은 연속 -> 시계 조정으로 보고 무시):', [hms(c['t']) for c in h['clock']])
    if h['starts_mid']: print('  영상이 경기 중간부터 시작한 것으로 보임')
    if h['ends_mid']: print('  영상이 타석 도중에 끝남')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('url')
    ap.add_argument('--record', default='', help='Metros 사이트 경기 페이지 URL (권장)')
    ap.add_argument('--team-row', choices=['auto', 'top', 'bot'], default='auto')
    ap.add_argument('--sides-db', default=os.path.join(os.path.dirname(os.path.abspath(__file__)), 'sides_db.json'))
    ap.add_argument('--no-cut', action='store_true')
    ap.add_argument('--switch', default='', help='스위치히터 이름(쉼표). DB에도 저장돼 다음부터 자동 적용')
    ap.add_argument('--mirror', default='', help='같은 경기를 다른 카메라로 찍은 영상 URL(예: 메트로스 채널). 오디오로 시각을 맞춰 거기서도 클립을 자름')
    ap.add_argument('--mirror-res', type=int, default=1080, help='미러 영상 컷 해상도(세로 px, 기본 1080)')
    ap.add_argument('--from-csv', default='', help='이미 만든 pa_list.csv로 미러만 실행(재분석 생략, --mirror 필요)')
    a = ap.parse_args()
    vid = vid_of(a.url)
    out = f'out_{vid}'; os.makedirs(out, exist_ok=True)
    if a.from_csv:
        if not a.mirror: sys.exit('--from-csv 는 --mirror 와 함께 쓰세요')
        return run_mirror(a, out, read_pa_csv(a.from_csv))
    ana, src = download(a.url, out, need_src=not a.no_cut)
    cache = os.path.join(out, 'signals.json')
    if os.path.exists(cache): sig = json.load(open(cache))
    else:
        sig = analyze(ana); json.dump(sig, open(cache, 'w'))
    rows = sig['rows']
    hl = health(rows); cuts = [c['t'] for c in hl['cuts']]
    rows, extra = mask_long_freezes(rows, hl); cuts = sorted(cuts + extra)
    print_health(hl)
    seg = lambda tr: segment(rows, tr, cuts, hl['starts_mid'], hl['ends_mid'])
    if not a.record and a.team_row == 'auto':
        sys.exit('--record 없이 쓰려면 --team-row top/bot 를 지정하세요')
    rowsel = ['top', 'bot'] if a.team_row == 'auto' else [a.team_row]
    if a.record:
        rec = parse_record(a.record); db = load_db(a.sides_db)
        for nm in [x.strip() for x in a.switch.split(',') if x.strip()]:
            db.setdefault(nm, {'L': 0, 'R': 0})['switch'] = True
        sw = switch_hitters(db)
        if sw: print('스위치히터(좌우 벌점 제외):', sw)
        best = None
        for tr in rowsel:
            pas = seg(tr)
            if not pas: continue
            res, cost, _ = align(pas, rec, rows, known_sides=db_sides(db, sw))
            if best is None or cost < best[1]: best = (res, cost, tr)
        pas, cost, tr = best
        print(f'METROS={tr}  기록지 {len(rec)}타석에 정렬 (비용 {cost:.1f})')
        if rec and cost / len(rec) > COST_PER_PA_WARN:
            print(f'[경고] 정렬 비용이 타석당 {cost / len(rec):.2f}로 높음(검증 경기 0.15~0.32): 다른 경기 영상이거나 영상이 심하게 손상됐을 수 있음. 스코어보드 팀명 확인')
        update_db(a.sides_db, db, pas)
    else:
        pas = seg(rowsel[0])
        for p in pas: p.update(batter='', slot='', rec_result='', align='', rec_inning=p['inning'])
    clean = lambda x: re.sub(r'[\\/:*?"<>| ]', '', x)
    with open(os.path.join(out, 'pa_list.csv'), 'w', newline='', encoding='utf-8-sig') as fp:
        w = csv.writer(fp)
        w.writerow(['no', 'inning', 'slot', 'batter', 'result', 'side', 'start', 'end', 'youtube', 'align', 'video_issue', 'file'])
        for j, p in enumerate(pas, 1):
            if p.get('start') is None:
                w.writerow([j, p['rec_inning'], p['slot'], p['batter'], p['rec_result'], '', '', '', '', p['align'], '영상에 없음(끊김/중간 시작·종료 추정)', '']); continue
            iss = []
            fz = sum(max(0, min(b, p['end']) - max(a_, p['start'])) for a_, b in hl['freezes'])
            if fz >= 1: iss.append(f'화면 정지 {fz:.0f}초 포함')
            if p.get('after_cut'): iss.append('직전에 영상 끊김: 앞부분 잘렸을 수 있음')
            if p.get('before_cut'): iss.append('직후 영상 끊김/종료: 결과 장면 없을 수 있음')
            p['issue'] = ' / '.join(iss)
            parts = [f'PA{j:02d}', f"{p['rec_inning']}회"]
            if p['slot']: parts.append(f"{p['slot']}번")
            if p['batter']: parts.append(clean(p['batter']))
            if p['rec_result']: parts.append(clean(p['rec_result'].split('·')[0]))
            if not p['batter']: parts.append(p.get('side') or '')
            p['file'] = '_'.join(x for x in parts if x) + '.mp4'
            w.writerow([j, p['rec_inning'], p['slot'], p['batter'], p['rec_result'], p.get('side'), hms(p['start']), hms(p['end']),
                        f'https://youtu.be/{vid}?t={int(p["start"])}', p['align'], p['issue'], p['file']])
            print(p['file'], hms(p['start']), '~', hms(p['end']), p['align'], p['issue'])
    miss = [p for p in pas if p.get('start') is None]
    if miss: print('영상에 없는 타석:', [f"{p['rec_inning']}회 {p['batter']} {p['rec_result']}" for p in miss])
    if a.no_cut: return run_mirror(a, out, pas) if a.mirror else None
    ff = ffmpeg_exe()
    for p in pas:
        if p.get('start') is None: continue
        subprocess.run([ff, '-y', '-loglevel', 'error', '-ss', str(p['start']), '-to', str(p['end']),
                        '-i', src, '-c', 'copy', '-avoid_negative_ts', 'make_zero',
                        os.path.join(out, p['file'])], check=True)
    print('done ->', out)
    if a.mirror: run_mirror(a, out, pas)


def vid_of(url):
    v = re.search(r'(?:v=|youtu\.be/|live/)([\w-]{11})', url)
    return v.group(1) if v else 'video'


def run_mirror(a, out, pas):
    """원본(GSBSA) 타석 시각 -> 미러 영상 시각으로 옮겨 CSV와 클립을 out/mirror_<id>/ 에 만든다"""
    mid = vid_of(a.mirror); mout = os.path.join(out, f'mirror_{mid}'); os.makedirs(mout, exist_ok=True)
    src_audio, _ = download_mirror(a.url, out, 0)
    m_audio, m_src = download_mirror(a.mirror, mout, 0 if a.no_cut else a.mirror_res)
    src_env, m_env = audio_env(src_audio), audio_env(m_audio)
    segs = sync_map(src_env, m_env) if src_env.std() > 1e-3 else []
    for s in segs: s['sync'] = '오디오'
    cover = sum(s['m1'] - s['m0'] for s in segs) / max(len(m_env) / ENV_HZ, 1)
    if cover < 0.9:     # 원본 오디오 무음(7/11) 또는 녹음 상태가 나빠 일부만 맞음(3/07) -> 화면 움직임으로 (메우기)
        print(f'[미러] 오디오로 미러의 {cover:.0%}만 맞춤' + (' (원본 무음)' if src_env.std() <= 1e-3 else '') +
              ' -> 나머지는 화면 움직임으로 (정밀도 약 ±1초)')
        src_low = download(a.url, out, need_src=False)[0]
        m_low = os.path.join(mout, 'motion_144p.mp4')
        if not os.path.exists(m_low):
            ytdl(['--no-progress', '-f', '160/133/134', '-o', m_low, a.mirror])
        vsegs = sync_map(video_env(src_low), video_env(m_low), min_z=SYNC_MOTION_MIN_Z, jump=SYNC_MOTION_JUMP)
        for s in vsegs: s['sync'] = '화면'
        segs = fill_segments(segs, vsegs)
    if not segs: sys.exit('[미러] 맞는 구간이 없음: 같은 경기 영상인지 확인하세요')
    for s in segs:
        print(f"[미러] ({s['sync']}) 미러 {hms(s['m0'])}~{hms(s['m1'])} = 원본 +{s['a']:.2f}s (드리프트 {s['b'] * 3600:+.2f}s/시간, 창 {s['n']}개)")
    for p, q in zip(segs, segs[1:]):
        d = _to_g(q, q['m0']) - _to_g(p, q['m0'])
        if abs(d) > 2 and p['sync'] == q['sync']:
            print(f"[미러] 원본 {hms(p['g1'])} 부근에서 오프셋 {d:+.1f}s 변화 -> 원본 끊김(음수) 또는 미러 편집(양수)")
    mp = mirror_pas(pas, segs)
    with open(os.path.join(mout, 'pa_list.csv'), 'w', newline='', encoding='utf-8-sig') as fp:
        w = csv.writer(fp)
        w.writerow(['no', 'inning', 'slot', 'batter', 'result', 'side', 'start', 'end', 'youtube', 'align', 'video_issue', 'file', 'src_start', 'sync'])
        for j, p in enumerate(mp, 1):
            iss = ' / '.join(x for x in [p.get('issue') if p.get('start') is not None else '영상에 없음(원본)', p['m_issue']] if x)
            ok = p['m_start'] is not None
            w.writerow([j, p['rec_inning'], p['slot'], p['batter'], p['rec_result'], p.get('side') or '',
                        hms(p['m_start']) if ok else '', hms(p['m_end']) if ok else '',
                        f'https://youtu.be/{mid}?t={int(p["m_start"])}' if ok else '', p['align'], iss,
                        p.get('file', '') if ok else '', hms(p['start']) if p.get('start') is not None else '', p.get('m_sync', '')])
    miss = [p for p in mp if p['m_start'] is None and p.get('start') is not None]
    print(f"[미러] {sum(p['m_start'] is not None for p in mp)}/{len(mp)}타석 옮김" + (f", 미러에 없음 {len(miss)}" if miss else ''))
    if a.no_cut: return
    ff = ffmpeg_exe()
    for p in mp:
        if p['m_start'] is None or not p.get('file'): continue
        subprocess.run([ff, '-y', '-loglevel', 'error', '-ss', f"{p['m_start']:.2f}", '-to', f"{p['m_end']:.2f}",
                        '-i', m_src, '-c', 'copy', '-avoid_negative_ts', 'make_zero',
                        os.path.join(mout, p['file'])], check=True)
    print('done ->', mout)


if __name__ == '__main__':
    main()
