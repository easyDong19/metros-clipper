"""clip-worker analyze 작업의 기록 -> 정렬(align)이 쓰는 기록지 목록 (metros ADR-0052, 계획 D4).

parse_record(사이트 HTML)와 같은 키를 만든다: slot, name, num, inning, result, kind.
여기에 서버가 정한 player_id(앱 UUID), inning_seq, pa_no를 더한다. 순서는 서버의 pa_no 순서를 그대로 쓴다
(서버의 orderPlateAppearances는 parse_record의 타순 규칙과 같다).
"""
import os, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import metros_clipper as m  # noqa: E402


def record_from_task(task, side='ours'):
    """side='opponent'면 task['record']['opponent'](상대 기록, 같은 모양)를 읽는다. 없으면(옛 서버) []"""
    record = task['record'] if side == 'ours' else task['record'].get('opponent')
    if not record: return []
    batters = {b['player_id']: b for b in record['batters']}
    rec = []
    for p in sorted(record['plate_appearances'], key=lambda p: p['pa_no']):
        b = batters.get(p['player_id'])
        if b is None:
            raise ValueError(f"타순에 없는 선수의 타석: pa_no {p['pa_no']}")
        main = p['result'].split('·')[0]
        rec.append(dict(slot=b['batting_order'], name=b['name'], num=b['number'] or '', inning=p['inning'],
                        result=p['result'], kind=m.classify(main),
                        player_id=p['player_id'], inning_seq=p['inning_seq'], pa_no=p['pa_no']))
    return rec
