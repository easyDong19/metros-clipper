"""clip-worker 계약 v1 클라이언트 (metros ADR-0052).

작업기는 service_role 키를 갖지 않는다. 작업 토큰(x-clip-token)으로 clip-worker만 부른다.
토큰은 .env에만 두고, 로그·예외 메시지·repr에 남기지 않는다.
"""
import json, urllib.error, urllib.request

CONTRACT_VERSION = 1


class WorkerError(Exception):
    """clip-worker 오류. 메시지에는 HTTP 상태와 서버의 짧은 사유만 담는다"""


class AuthError(WorkerError):
    """401: 토큰이 틀림. 다시 시도해도 같다"""


class ContractError(WorkerError):
    """426: 계약 버전이 다름. 작업기를 업데이트해야 한다"""


class ConflictError(WorkerError):
    """409: 작업 상태가 맞지 않음(임대 끝, 이미 끝남 등)"""


class RejectedError(WorkerError):
    """422: 서버 검사에 걸림. 작업은 실패로 바뀌었다"""

    def __init__(self, message, reasons):
        super().__init__(message)
        self.reasons = reasons


class ServerError(WorkerError):
    """5xx·네트워크 오류: 잠시 뒤 다시 실행하면 된다"""


class WorkerClient:
    def __init__(self, url, token, timeout=30):
        self._url = url
        self._token = token
        self._timeout = timeout

    def __repr__(self):
        return f'WorkerClient({self._url!r})'

    def _call(self, op, **fields):
        body = json.dumps({'contract': CONTRACT_VERSION, 'op': op, **fields}).encode()
        req = urllib.request.Request(self._url, data=body, method='POST', headers={
            'content-type': 'application/json', 'x-clip-token': self._token})
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as res:
                return json.loads(res.read() or b'{}')
        except urllib.error.HTTPError as e:
            try: data = json.loads(e.read() or b'{}')
            except ValueError: data = {}
            detail = data.get('detail') or data.get('error') or ''
            msg = f'clip-worker {op} HTTP {e.code} {detail}'.strip()
            if e.code == 401: raise AuthError(msg) from None
            if e.code == 426: raise ContractError(f'{msg} (서버 계약 {data.get("expected")}, 작업기 {CONTRACT_VERSION})') from None
            if e.code == 409: raise ConflictError(msg) from None
            if e.code == 422: raise RejectedError(msg, data.get('reasons') or []) from None
            if e.code == 400: raise WorkerError(msg) from None
            raise ServerError(msg) from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise ServerError(f'clip-worker {op} 연결 실패: {type(e).__name__}') from None

    def hello(self, worker_version, youtube_ready):
        return self._call('hello', worker_version=worker_version, youtube_ready=youtube_ready)

    def claim(self, youtube_ready, analyze=True):
        """analyze=False면 사이트가 분석 작업을 주지 않는다(배터리로 돌 때, 사이트 ADR-0061). 옛 사이트는 이 항목을 버린다"""
        return self._call('claim', youtube_ready=youtube_ready, analyze=analyze)

    def report(self, body):
        fields = {k: v for k, v in body.items() if k not in ('op', 'contract')}
        return self._call('report', **fields)

    def playlist(self, **fields):
        return self._call('playlist', **fields)

    def uploaded(self, job_id, pa_no, youtube_video_id, duration_s, last_in_batch=False):
        return self._call('uploaded', job_id=job_id, pa_no=pa_no, youtube_video_id=youtube_video_id,
                          duration_s=duration_s, last_in_batch=last_in_batch)

    def removed(self, clip_ids):
        return self._call('removed', clip_ids=list(clip_ids))

    def sync(self):
        return self._call('sync')

    def gone(self, youtube_video_ids):
        return self._call('gone', youtube_video_ids=list(youtube_video_ids))

    def games(self, game_date):
        """그날 우리 조 리그 경기 (사이트 ADR-0055)"""
        return self._call('games', game_date=game_date)

    def request(self, game_id):
        """owner가 동의한 경기의 작업 만들기. 사이트 버튼과 같은 검사를 거친다 (ADR-0055)"""
        return self._call('request', game_id=game_id)

    def pending(self, since):
        """그날 이후 끝났는데 클립도 작업도 없는 우리 조 리그 경기 (사이트 ADR-0057)"""
        return self._call('pending', since=since)

    def marks(self, skip=None):
        """북마크가 덜 찬 끝난 작업 하나 {'task': {...} | None}. skip은 이번 실행에 받은 job_id(서버가 내주지 않는다, 최대 50개).
        옛 사이트는 400(WorkerError)"""
        return self._call('marks', **({'skip': list(skip)} if skip else {}))

    def marked(self, job_id, source_video_id, opponent):
        """marks 작업의 상대 타석 북마크 {align_cost_total, marks}를 보낸다"""
        return self._call('marked', job_id=job_id, source_video_id=source_video_id, opponent=opponent)

    def fail(self, job_id, stage, message):
        return self._call('fail', job_id=job_id, stage=stage, message=message[:500])
