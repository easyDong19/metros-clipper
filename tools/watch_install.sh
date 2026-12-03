#!/bin/bash
# 작업기 확인 모드를 launchd에 등록한다 (사이트 ADR-0057).
#   bash tools/watch_install.sh            # 등록: 로그인 때와 0·6·12·18시에 worker.py --watch
#   bash tools/watch_install.sh uninstall  # 해제
# 기록: ~/Library/Logs/metros-clipper/watch.log
# 시각: StartCalendarInterval(0·6·12·18시, src/watch.py의 WATCH_HOURS와 같다). 그 시각에 맥이 잠들어 있었으면 깨어날 때 한 번 돈다.
# StartInterval(6시간 간격)은 깨어 있던 시간만 세서, 잠든 만큼 확인이 뒤로 밀렸다(2026-12-03).
# 우선순위: Nice 10(맥을 쓰는 동안 양보)만 둔다. ProcessType Background는 저전력 코어에만 돌려
# 분석이 10배 느려지고(40분), 사이트 분석 임대(30분)를 넘겨 결과가 거절됐다(2026-12-02).
set -euo pipefail

LABEL=kr.metros.clipper.watch
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG_DIR="$HOME/Library/Logs/metros-clipper"
PYTHON="${PYTHON:-$ROOT/.venv/bin/python}"
DOMAIN="gui/$(id -u)"

if [[ "${1:-}" == "uninstall" ]]; then
  launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
  rm -f "$PLIST"
  echo "확인 모드를 해제했어요."
  exit 0
fi

[[ -x "$PYTHON" ]] || { echo "파이썬이 없어요: $PYTHON (PYTHON=경로 로 바꿀 수 있어요)"; exit 1; }
[[ -f "$ROOT/.env" ]] || { echo ".env가 없어요. README의 처음 한 번 단계를 먼저 해 주세요."; exit 1; }
mkdir -p "$LOG_DIR" "$(dirname "$PLIST")"

cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$PYTHON</string>
    <string>$ROOT/tools/worker.py</string>
    <string>--watch</string>
  </array>
  <key>WorkingDirectory</key><string>$ROOT</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>PYTHONUNBUFFERED</key><string>1</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>StartCalendarInterval</key>
  <array>
    <dict><key>Hour</key><integer>0</integer><key>Minute</key><integer>0</integer></dict>
    <dict><key>Hour</key><integer>6</integer><key>Minute</key><integer>0</integer></dict>
    <dict><key>Hour</key><integer>12</integer><key>Minute</key><integer>0</integer></dict>
    <dict><key>Hour</key><integer>18</integer><key>Minute</key><integer>0</integer></dict>
  </array>
  <key>ProcessType</key><string>Standard</string>
  <key>Nice</key><integer>10</integer>
  <key>StandardOutPath</key><string>$LOG_DIR/watch.log</string>
  <key>StandardErrorPath</key><string>$LOG_DIR/watch.log</string>
</dict>
</plist>
EOF
plutil -lint "$PLIST" >/dev/null

launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
launchctl bootstrap "$DOMAIN" "$PLIST"
echo "확인 모드를 등록했어요. 지금 한 번 확인하고, 이후 0·6·12·18시에 확인해요."
echo "기록: $LOG_DIR/watch.log"
