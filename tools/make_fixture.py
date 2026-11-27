"""배치로 돌린 경기를 영상 없는 테스트 fixture로 만든다.
python tools/make_fixture.py <video_id> [...]
  out_<vid>/signals.json -> tests/fixtures/<vid>.signals.json.gz
  out_<vid>/record.html  -> tests/fixtures/<vid>.record.html  (tools/batch.py가 저장한 기록지 스냅샷)
baseline은 만들지 않는다: 결과를 등번호/프레임으로 확인한 뒤 data/games.json의 validated로 옮기고
`python tests/eval_games.py --update`로 만들 것 (근거는 docs/HISTORY.md).
"""
import gzip, os, shutil, sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIX = os.path.join(ROOT, 'tests', 'fixtures')
for vid in sys.argv[1:]:
    out = os.path.join(ROOT, f'out_{vid}')
    with open(os.path.join(out, 'signals.json'), 'rb') as f, gzip.open(os.path.join(FIX, f'{vid}.signals.json.gz'), 'wb') as g:
        shutil.copyfileobj(f, g)
    shutil.copy(os.path.join(out, 'record.html'), os.path.join(FIX, f'{vid}.record.html'))
    print(vid, '->', FIX)
