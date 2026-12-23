"""정렬 결과 -> clip-worker report 본문 (metros ADR-0052, 계약 v1).

align()은 기록 타석마다 한 줄을 기록 순서대로 돌려준다(1:1·병합·분할·누락). 그 순서로 pa_no를 붙인다.
순서가 어긋나면(이름·이닝·결과가 기록과 다르면) 틀린 선수에 클립을 붙이지 않도록 멈춘다.
"""

CONTRACT_VERSION = 1
FREEZE_MIN_SEC = 1      # main()의 pa_list.csv와 같다: 정지 1초 이상이면 '화면 정지 포함'


def video_issue(p, freezes):
    """missing 영상에 없음 · cut_before 직전 끊김 · cut_after 직후 끊김·종료 · freeze 정지 포함 · None 문제 없음"""
    if p.get('start') is None: return 'missing'
    if p.get('after_cut'): return 'cut_before'
    if p.get('before_cut'): return 'cut_after'
    fz = sum(max(0, min(b, p['end']) - max(a, p['start'])) for a, b in freezes)
    return 'freeze' if fz >= FREEZE_MIN_SEC else None


def _checked(rec, res, freezes):
    """기록 타석마다 (기록, 정렬 줄, 공통 칸)을 기록 순서대로. 길이·순서가 어긋나면 ValueError"""
    if len(res) != len(rec):
        raise ValueError(f'정렬 결과 {len(res)}줄이 기록 {len(rec)}타석과 다름')
    out = []
    for r, p in zip(rec, res):
        if (p.get('batter'), p.get('rec_inning'), p.get('rec_result')) != (r['name'], r['inning'], r['result']):
            raise ValueError(f"정렬 결과 순서가 기록과 다름: pa_no {r['pa_no']}")
        issue = video_issue(p, freezes)
        out.append((r, p, dict(pa_no=r['pa_no'], player_id=r['player_id'], inning=r['inning'], inning_seq=r['inning_seq'],
                               start_s=None if issue == 'missing' else round(float(p['start']), 1),
                               end_s=None if issue == 'missing' else round(float(p['end']), 1),
                               video_issue=issue)))
    return out


def report_from_pas(job_id, video_id, rec, res, cost, freezes, team_row):
    clips = [dict(c, align=str(p.get('align') or '')[:30]) for _, p, c in _checked(rec, res, freezes)]
    return dict(contract=CONTRACT_VERSION, op='report', job_id=job_id, source_video_id=video_id,
                align_cost_total=round(float(cost), 3), team_row=team_row, clips=clips)


def marks_from_pas(rec, res, freezes):
    """상대 타석 시각(report의 opponent.marks). report_from_pas와 같은 검사·video_issue, align 칸은 없다"""
    return [c for _, _, c in _checked(rec, res, freezes)]
