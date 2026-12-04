"""clip-worker의 upload·takedown 작업 처리와 재생목록 맞추기 (사이트 ADR-0052·0054, 계약 v1).

upload: 재생목록이 없으면 만들어 사이트에 알리고(playlist), 타석마다 자르기 → 일부공개 업로드 →
        선수·시즌 재생목록에 서버가 준 위치로 넣기 → uploaded. 할당량이 다음 타석까지 안 되면
        그 타석의 uploaded에 last_in_batch를 붙이고 멈춘다(다음 날 다시 실행하면 이어서 한다).
        영상은 올라갔는데 재생목록·uploaded 전에 멈추면 state/uploads.json에 남겨 다음 실행에서 같은 영상으로 잇는다.
        끊겨 같은 작업을 다시 부르면 이미 사이트에 알린 타석은 건너뛴다. 사이트가 더는 주지 않는 타석의 남은 기록은
        같은 영상이면 기록만 지우고, 다른 영상으로 이미 올라갔으면 중복이라 재생목록·채널에서 지운다.
takedown: 우리 재생목록에서 그 영상 항목을 지우고 영상을 지운 뒤 removed.
sync: 사라진 영상은 gone으로 알리고, 재생목록 이름이 서버 이름과 다르면 고친다. 6시간에 한 번(올리거나 지웠으면 바로).
"""
import json, os, time

import progress
from clip_worker_client import ConflictError

SYNC_EVERY_SECONDS = 6 * 3600
UNITS_PER_CLIP = 100    # 재생목록 두 곳에 넣기 50 × 2
DUPLICATE = '다른 영상으로 이미 올렸어요'   # 사이트 uploaded의 409 사유(metros supabase/functions/clip-worker/store.ts)


class UploadState:
    """올렸지만 사이트에 아직 알리지 못한 영상: {"job:pa": {"vid": ..., "player": bool, "season": bool}}"""

    def __init__(self, path): self.path = path

    def _load(self):
        try: return json.load(open(self.path, encoding='utf-8'))
        except (OSError, ValueError): return {}

    def get(self, job, pa): return self._load().get(f'{job}:{pa}')

    def put(self, job, pa, entry):
        d = self._load(); d[f'{job}:{pa}'] = entry; self._save(d)

    def entries(self):
        """남은 기록 [(작업, 타석 번호, 기록)]"""
        return [(k.rsplit(':', 1)[0], int(k.rsplit(':', 1)[1]), v) for k, v in self._load().items()]

    def drop(self, job, pa):
        d = self._load(); d.pop(f'{job}:{pa}', None); self._save(d)

    def _save(self, d):
        os.makedirs(os.path.dirname(self.path) or '.', exist_ok=True)
        json.dump(d, open(self.path, 'w', encoding='utf-8'))


class UploadRunner:
    def __init__(self, client, yt, cut_clip, state, sync_state_path, clock=time.time, pause=None, playlist_pause=None):
        self.client, self.yt, self.cut_clip, self.state = client, yt, cut_clip, state
        self.sync_state_path, self.clock = sync_state_path, clock
        self.pause = pause  # 클립 하나 올린 뒤 쉬기(한꺼번에 몰아 올리지 않는다)
        self.playlist_pause = playlist_pause  # 재생목록 하나 만든 뒤 쉬기(연달아 만들지 않는다)

    # upload ------------------------------------------------------------------------------------
    def _ensure_playlists(self, task):
        pls = task['playlists']
        season = pls['season']
        if not season['playlist_id']:
            season['playlist_id'] = self.yt.create_playlist(season['title'])
            self.client.playlist(kind='season', season_year=season['season_year'], squad_code=season['squad_code'],
                                 playlist_id=season['playlist_id'])
            if self.playlist_pause: self.playlist_pause()
        players = {}
        for p in pls['players']:
            if not p['playlist_id']:
                p['playlist_id'] = self.yt.create_playlist(p['title'])
                self.client.playlist(kind='player', player_id=p['player_id'], playlist_id=p['playlist_id'])
                if self.playlist_pause: self.playlist_pause()
            players[p['player_id']] = p['playlist_id']
        return season['playlist_id'], players

    def _room(self):
        return self.yt.ledger.can(units=UNITS_PER_CLIP, uploads=1)

    def upload(self, task):
        if not self._room(): return 'stop:quota'
        season_pid, player_pids = self._ensure_playlists(task)
        job, items = task['job_id'], task['items']
        self._settle(task)
        sent = task.setdefault('_sent', set())   # 이 작업에서 사이트에 알린 타석(끊겨 다시 불려도 다시 올리지 않는다)
        r = task.get('_last')
        for i, it in enumerate(items):
            pa = it['pa_no']
            if pa in sent: continue
            entry = self.state.get(job, pa)
            if entry is None:
                if not self._room(): break
                path, duration = self.cut_clip(task, it)
                entry = {'vid': self.yt.upload_clip(path, it['title'], it['description']), 'duration': duration,
                         'player': False, 'season': False}
                self.state.put(job, pa, entry)
                progress.bump('uploads_today')
                if self.pause: self.pause()
            if not entry['player']:
                self.yt.insert_item(player_pids[it['player_id']], entry['vid'], it['player_position'])
                entry['player'] = True; self.state.put(job, pa, entry)
            if not entry['season']:
                self.yt.insert_item(season_pid, entry['vid'], it['season_position'])
                entry['season'] = True; self.state.put(job, pa, entry)
            last = i == len(items) - 1 or not self._room()
            r = self.client.uploaded(job, pa, entry['vid'], entry['duration'], last_in_batch=last)
            sent.add(pa); task['_last'] = r
            self.state.drop(job, pa)
            progress.game((task.get('game') or {}).get('id'), uploaded=r['uploaded'], planned=r['planned'],
                          job_status=r.get('job_status'))
            if last: break
        return f"upload:{r['uploaded']}/{r['planned']}" if r else 'stop:quota'

    def _settle(self, task):
        """사이트가 이번에 주지 않은 타석(이미 올라갔거나 빠진 타석)의 남은 기록을 정리한다"""
        planned = {it['pa_no'] for it in task['items']}
        for job, pa, entry in self.state.entries():
            if job == task['job_id'] and pa not in planned: self._settle_entry(job, pa, entry)

    def settle_all(self):
        """실행 시작 때(작업을 받기 전): 재생목록까지 다 넣은 남은 기록을 사이트에 맞춘다.
        끝난 작업은 다시 받지 않으니 여기서 정리해야 중복이 남지 않는다. 덜 넣은 기록은 이어 올리기가 맡는다"""
        for job, pa, entry in self.state.entries():
            if entry.get('player') and entry.get('season'): self._settle_entry(job, pa, entry)

    def _settle_entry(self, job, pa, entry):
        try:
            self.client.uploaded(job, pa, entry['vid'], entry['duration'])   # 같은 영상이면 받아 주고, 처음이면 기록한다
        except ConflictError as e:
            if DUPLICATE not in str(e):
                print(f'[작업기] {pa}번 타석 기록을 남겨 둬요: {e}', flush=True); return
            self._remove_videos([entry['vid']])
            print(f'[작업기] {pa}번 타석 중복 영상을 지웠어요', flush=True)
        self.state.drop(job, pa)

    def _remove_videos(self, vids):
        """우리 재생목록에서 그 영상 항목을 지우고 영상을 지운다"""
        targets = set(vids)
        pls = self.client.sync()['playlists']
        for pid in [p['playlist_id'] for p in pls['players'] + pls['seasons']]:
            for item_id, vid in self.yt.list_items(pid):
                if vid in targets: self.yt.delete_item(item_id)
        for v in vids: self.yt.delete_video(v)

    # takedown ----------------------------------------------------------------------------------
    def takedown(self, task):
        clips = task['clips']
        self._remove_videos([c['youtube_video_id'] for c in clips])
        self.client.removed([c['clip_id'] for c in clips])
        return f'takedown:{len(clips)}'

    # sync --------------------------------------------------------------------------------------
    def _last_sync(self):
        try: return json.load(open(self.sync_state_path, encoding='utf-8'))['at']
        except (OSError, ValueError, KeyError): return 0

    def sync(self, force=False):
        if not force and self.clock() - self._last_sync() < SYNC_EVERY_SECONDS: return 'sync:skip'
        s = self.client.sync()
        ids = [c['youtube_video_id'] for c in s['clips']]
        gone = sorted(set(ids) - self.yt.existing_videos(ids)) if ids else []
        if gone: self.client.gone(gone)
        want = {p['playlist_id']: p['title'] for p in s['playlists']['players'] + s['playlists']['seasons']}
        have = self.yt.playlist_titles(list(want)) if want else {}
        renamed = 0
        for pid, title in want.items():
            if pid in have and have[pid] != title:
                self.yt.rename_playlist(pid, title); renamed += 1
        os.makedirs(os.path.dirname(self.sync_state_path) or '.', exist_ok=True)
        json.dump({'at': self.clock()}, open(self.sync_state_path, 'w', encoding='utf-8'))
        return f'sync:gone {len(gone)}, rename {renamed}'
