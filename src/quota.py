"""유튜브 API 하루 할당량 장부 (사이트 ADR-0052).

- 업로드(videos.insert)는 별도 할당량 하루 100건이다. 작업기는 90건을 넘기지 않는다(여유 10건).
- 나머지 요청은 기본 할당량 하루 10,000단위다. 9,500단위를 넘기지 않는다(재생목록 넣기 50, 만들기 50, 지우기 50, 읽기 1).
- 날짜는 유튜브 할당량 기준인 미국 태평양 시간 자정에 바뀐다.
- 장부는 state/quota.json에 둔다(로컬 전용, git 밖). 서버도 하루 90건을 따로 센다.
"""
import datetime as dt, json, os
from zoneinfo import ZoneInfo

UPLOAD_LIMIT = 90
UNIT_LIMIT = 9500
PACIFIC = ZoneInfo('America/Los_Angeles')


class QuotaExceeded(Exception):
    """오늘 할당량을 다 썼다. 다음 날(태평양 시간) 다시 실행하면 이어서 한다"""


class QuotaLedger:
    def __init__(self, path, now=lambda: dt.datetime.now(dt.timezone.utc)):
        self.path, self.now = path, now

    def _day(self):
        return self.now().astimezone(PACIFIC).date().isoformat()

    def _load(self):
        try: data = json.load(open(self.path, encoding='utf-8'))
        except (OSError, ValueError): data = {}
        if data.get('day') != self._day(): data = {'day': self._day(), 'units': 0, 'uploads': 0}
        return data

    def used(self):
        d = self._load(); return {'units': d['units'], 'uploads': d['uploads']}

    def can(self, units=0, uploads=0):
        d = self._load()
        return d['units'] + units <= UNIT_LIMIT and d['uploads'] + uploads <= UPLOAD_LIMIT

    def check(self, units=0, uploads=0):
        if not self.can(units, uploads):
            d = self._load()
            raise QuotaExceeded(f"오늘 유튜브 할당량 부족 (단위 {d['units']}/{UNIT_LIMIT}, 업로드 {d['uploads']}/{UPLOAD_LIMIT})")

    def spend(self, units=0, uploads=0):
        d = self._load(); d['units'] += units; d['uploads'] += uploads
        os.makedirs(os.path.dirname(self.path) or '.', exist_ok=True)
        json.dump(d, open(self.path, 'w', encoding='utf-8'))
