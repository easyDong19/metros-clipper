"""클립 작업기: 켜져 있는 동안 5분마다 clip-worker에 작업을 묻고 처리한다 (metros ADR-0052).

python tools/worker.py            # 5분마다 (Ctrl+C로 끔)
python tools/worker.py --once     # 한 번만 묻고 끝냄

설정은 저장소 루트의 .env에서 읽는다(셸 기록에 남기지 않으려고 환경 변수 대신 파일):
  CLIP_WORKER_URL=https://<프로젝트>.supabase.co/functions/v1/clip-worker
  CLIP_WORKER_TOKEN=<작업 토큰>
.env는 git에 올리지 않고(.gitignore) 권한을 600으로 둔다. 토큰은 출력하지 않는다.
C1 범위: 분석·report만. 업로드·재생목록·내리기는 C2에서 더한다.
"""
import argparse, os, stat, sys, time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src'))
from clip_worker_client import AuthError, ContractError, ServerError, WorkerClient, WorkerError  # noqa: E402
import worker_pipeline as wp  # noqa: E402

POLL_SECONDS = 300


def load_env(path):
    """KEY=VALUE 줄만 읽는다. 다른 사람이 읽을 수 있는 권한이면 경고한다"""
    if not os.path.exists(path): sys.exit(f'{os.path.basename(path)}이 없어요. .env.example을 보고 만들어 주세요.')
    if os.stat(path).st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        print('[경고] .env를 다른 사용자가 읽을 수 있어요: chmod 600 .env', flush=True)
    env = {}
    for line in open(path, encoding='utf-8'):
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line: continue
        k, v = line.split('=', 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--once', action='store_true', help='한 번만 묻고 끝냄')
    ap.add_argument('--interval', type=int, default=POLL_SECONDS, help='묻는 간격(초, 기본 300)')
    ap.add_argument('--env', default=os.path.join(ROOT, '.env'))
    a = ap.parse_args()
    env = load_env(a.env)
    if not env.get('CLIP_WORKER_URL') or not env.get('CLIP_WORKER_TOKEN'):
        sys.exit('.env에 CLIP_WORKER_URL과 CLIP_WORKER_TOKEN을 넣어 주세요.')
    client = WorkerClient(env['CLIP_WORKER_URL'], env['CLIP_WORKER_TOKEN'])
    try:
        hello = client.hello(wp.WORKER_VERSION, youtube_ready=False)
        print(f"[작업기] 연결됨 · 오늘 올린 클립 {hello['uploads_today']}/{hello['daily_upload_limit']}", flush=True)
    except (AuthError, ContractError) as e:
        sys.exit(f'[작업기] {e}')
    except ServerError as e:
        print(f'[작업기] {e} · 다음 폴링 때 다시 해요', flush=True)

    while True:
        try:
            result = wp.tick(client)
            if result != 'idle': print(f'[작업기] {time.strftime("%H:%M")} {result}', flush=True)
        except (AuthError, ContractError) as e:
            sys.exit(f'[작업기] {e}')
        except WorkerError as e:
            print(f'[작업기] {e} · 다음 폴링 때 다시 해요', flush=True)
        if a.once: return
        try: time.sleep(a.interval)
        except KeyboardInterrupt: return


if __name__ == '__main__':
    try: main()
    except KeyboardInterrupt: pass
