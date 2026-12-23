"""유튜브 팀 채널 업로드·재생목록 (사이트 ADR-0052).

- 로그인: secrets/client_secret.json(데스크톱 OAuth 클라이언트)으로 브라우저 동의를 받고, 갱신 토큰을 .env의
  YOUTUBE_REFRESH_TOKEN에 쓴다(권한 600, 계획 D1). 토큰을 출력하지 않는다.
- OAuth 앱은 '프로덕션'(확인되지 않은 앱)이라 갱신 토큰에 7일 만료가 없다. 6개월 안 쓰거나 구글 계정에서 권한을 지우면 끊긴다.
  끊기면 credentials()가 None을 돌려주고 작업기는 `python tools/worker.py --login`을 다시 하라고 알린다.
- 클립은 반드시 일부공개(unlisted)로 올린다. privacyStatus를 빠뜨리면 기본이 공개(public)다.
- 요청마다 할당량 장부(quota.QuotaLedger)에 적는다. 넘을 것 같으면 요청 전에 멈춘다.
- 나간 요청은 하나씩 기록한다(reqlog, state/requests.jsonl). 막혔을 때 어느 요청이 얼마나 나갔는지 본다.
"""
import os, stat

import reqlog
import resilience as rz

SCOPES = ['https://www.googleapis.com/auth/youtube.upload', 'https://www.googleapis.com/auth/youtube']
CATEGORY_SPORTS = '17'
TOKEN_URI = 'https://oauth2.googleapis.com/token'
COST = {'insert_item': 50, 'create_playlist': 50, 'rename_playlist': 50, 'delete_item': 50, 'delete_video': 50,
        'list': 1}


class NotFound(Exception):
    """유튜브에 그 영상·항목이 없다(이미 지워짐)"""


def set_env_value(path, key, value):
    """.env의 KEY 줄을 바꾸거나 더하고 권한을 600으로 둔다. 다른 줄은 그대로 둔다"""
    lines = open(path, encoding='utf-8').read().splitlines() if os.path.exists(path) else []
    out, done = [], False
    for line in lines:
        if line.split('=', 1)[0].strip() == key: out.append(f'{key}={value}'); done = True
        else: out.append(line)
    if not done: out.append(f'{key}={value}')
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as f: f.write('\n'.join(out) + '\n')
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)


def login(client_secret_path, env_path):
    """브라우저에서 팀 채널 계정으로 동의를 받고 갱신 토큰을 .env에 저장한다"""
    from google_auth_oauthlib.flow import InstalledAppFlow
    flow = InstalledAppFlow.from_client_secrets_file(client_secret_path, SCOPES)
    creds = flow.run_local_server(port=0, open_browser=True, prompt='consent', access_type='offline',
                                  authorization_prompt_message='브라우저에서 팀 채널 계정으로 허용을 눌러 주세요.',
                                  success_message='로그인했어요. 이 창을 닫아도 돼요.')
    if not creds.refresh_token: raise RuntimeError('갱신 토큰을 받지 못했어요. 다시 로그인해 주세요.')
    set_env_value(env_path, 'YOUTUBE_REFRESH_TOKEN', creds.refresh_token)


def credentials(refresh_token, client_secret_path):
    """갱신 토큰으로 접근 토큰을 받는다. 토큰이 없거나 끊겼으면 None"""
    if not refresh_token or not os.path.exists(client_secret_path): return None
    import json
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    info = json.load(open(client_secret_path, encoding='utf-8'))
    info = info.get('installed') or info.get('web') or {}
    creds = Credentials(None, refresh_token=refresh_token, token_uri=TOKEN_URI, client_id=info.get('client_id'),
                        client_secret=info.get('client_secret'), scopes=SCOPES)
    try: creds.refresh(Request())
    except RefreshError: return None
    return creds


def build_service(creds):
    from googleapiclient.discovery import build
    return build('youtube', 'v3', credentials=creds, cache_discovery=False)


def _media(path):
    from googleapiclient.http import MediaFileUpload
    return MediaFileUpload(path, mimetype='video/mp4', resumable=True, chunksize=8 * 1024 * 1024)


def _not_found(e):
    status = getattr(getattr(e, 'resp', None), 'status', None)
    return isinstance(e, NotFound) or status == 404


class YouTube:
    def __init__(self, service, ledger, media=_media, spacer=None):
        self.s, self.ledger, self.media = service, ledger, media
        self.spacer = spacer   # 요청 사이 간격(rz.Spacer). 없으면 바로 보낸다(테스트·단발 호출)

    def _send(self, what, fn):
        """요청 하나를 앞 요청과 띄워 보내고 기록한다(reqlog). 실패하면 어느 요청이었는지 오류에 붙여 올린다"""
        if self.spacer: self.spacer.wait()
        rz.check_lid()   # 덮개가 닫힌 동안에는 보내지 않는다(간격을 기다리는 사이에 닫혔을 수 있다)
        try: return reqlog.call('api', what, fn, why=rz.http_detail)
        except Exception as e:
            e.what = what; raise
        finally:
            if self.spacer: self.spacer.done()

    def _run(self, what, request, cost=0, uploads=0):
        self.ledger.check(units=cost, uploads=uploads)
        res = self._send(what, request.execute)
        self.ledger.spend(units=cost, uploads=uploads)
        return res

    def upload_clip(self, path, title, description):
        body = {'snippet': {'title': title, 'description': description, 'categoryId': CATEGORY_SPORTS},
                'status': {'privacyStatus': 'unlisted', 'embeddable': True, 'selfDeclaredMadeForKids': False}}
        self.ledger.check(uploads=1)
        req = self.s.videos().insert(part='snippet,status', body=body, media_body=self.media(path))
        def send():
            res = None
            while res is None: _, res = req.next_chunk()
            return res
        res = self._send('videos.insert', send)
        self.ledger.spend(uploads=1)
        return res['id']

    def create_playlist(self, title):
        body = {'snippet': {'title': title}, 'status': {'privacyStatus': 'public'}}
        return self._run('playlists.insert', self.s.playlists().insert(part='snippet,status', body=body), COST['create_playlist'])['id']

    def playlist_titles(self, ids):
        out = {}
        for i in range(0, len(ids), 50):
            res = self._run('playlists.list', self.s.playlists().list(part='snippet', id=','.join(ids[i:i + 50]), maxResults=50), COST['list'])
            out.update({p['id']: p['snippet']['title'] for p in res.get('items', [])})
        return out

    def rename_playlist(self, playlist_id, title):
        body = {'id': playlist_id, 'snippet': {'title': title}}
        self._run('playlists.update', self.s.playlists().update(part='snippet', body=body), COST['rename_playlist'])

    def insert_item(self, playlist_id, video_id, position):
        body = {'snippet': {'playlistId': playlist_id, 'position': position,
                            'resourceId': {'kind': 'youtube#video', 'videoId': video_id}}}
        return self._run('playlistItems.insert', self.s.playlistItems().insert(part='snippet', body=body), COST['insert_item'])['id']

    def list_items(self, playlist_id):
        """[(재생목록 항목 ID, 영상 ID)]"""
        items, token = [], None
        while True:
            kw = dict(part='snippet', playlistId=playlist_id, maxResults=50)
            if token: kw['pageToken'] = token
            try: res = self._run('playlistItems.list', self.s.playlistItems().list(**kw), COST['list'])
            except Exception as e:
                if _not_found(e): return []
                raise
            items += [(it['id'], it['snippet']['resourceId']['videoId']) for it in res.get('items', [])]
            token = res.get('nextPageToken')
            if not token: return items

    def delete_item(self, item_id):
        try: self._run('playlistItems.delete', self.s.playlistItems().delete(id=item_id), COST['delete_item'])
        except Exception as e:
            if not _not_found(e): raise

    def delete_video(self, video_id):
        """지웠으면 True, 이미 없으면 False"""
        try: self._run('videos.delete', self.s.videos().delete(id=video_id), COST['delete_video']); return True
        except Exception as e:
            if _not_found(e): return False
            raise

    def existing_videos(self, ids):
        found = set()
        for i in range(0, len(ids), 50):
            res = self._run('videos.list', self.s.videos().list(part='id', id=','.join(ids[i:i + 50]), maxResults=50), COST['list'])
            found |= {v['id'] for v in res.get('items', [])}
        return found
