"""육안 검증용 시트: 타석마다 배터박스 주변 4프레임 + 기록지 등번호/이름을 한 줄로.
등번호가 보이면 기록과 대조해서 정렬이 맞는지 확인한다(720p 원본 권장).
python tools/jersey_sheet.py out_<vid>/source_720p.mp4 out_<vid>/pa_list.csv out_<vid>/signals.json sheet
"""
import csv, json, sys
import cv2

video, pa_csv, sig_json, out = sys.argv[1:5]
z = json.load(open(sig_json))['zone']
cap = cv2.VideoCapture(video); W = cap.get(3); sc = W / 640.0   # zone 좌표는 360p 기준
x0 = int((z['cx'][0] - 20) * sc); x1 = int((z['cx'][1] + 20) * sc)
y0 = int((z['foot'][0] - 1.4 * z['hmed']) * sc); y1 = int((z['foot'][1] + 10) * sc)
to_s = lambda h: sum(int(a) * b for a, b in zip(h.split(':'), (3600, 60, 1)))
rows = []
for p in csv.DictReader(open(pa_csv, encoding='utf-8-sig')):
    if not p['start']: continue
    s, e = to_s(p['start']), to_s(p['end']); ims = []
    for t in (s + 4, s + 10, (s + e) / 2, e - 6):
        cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000); ok, f = cap.read()
        c = cv2.resize(f[y0:y1, x0:x1], (300, int(300 * (y1 - y0) / (x1 - x0))))
        cv2.putText(c, f'{int(t)//3600}:{int(t)%3600//60:02d}:{int(t)%60:02d}', (3, c.shape[0] - 5), 0, 0.45, (0, 255, 255), 1); ims.append(c)
    lab = cv2.resize(ims[0] * 0, (150, ims[0].shape[0]))
    cv2.putText(lab, f"PA{p['no']} {p['inning']}inn", (4, 22), 0, 0.55, (255, 255, 255), 2)
    cv2.putText(lab, f"slot {p['slot']}", (4, 50), 0, 0.6, (0, 255, 255), 2)
    cv2.putText(lab, p['side'] or '', (4, 80), 0, 0.7, (0, 200, 255), 2)
    rows.append(cv2.hconcat([lab] + ims))
for i in range(0, len(rows), 8):
    cv2.imwrite(f'{out}_{i // 8}.jpg', cv2.vconcat(rows[i:i + 8]), [cv2.IMWRITE_JPEG_QUALITY, 75])
print(len(rows), 'rows ->', out + '_*.jpg  (이름/등번호는 pa_list.csv의 같은 PA 번호와 대조)')
