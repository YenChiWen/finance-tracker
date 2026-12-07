#!/usr/bin/env bash
# 啟動記帳網站（本機開發用）
#
#   ./start.sh            啟動並自動打開瀏覽器（只有這台 Mac 能連）
#   ./start.sh --lan      同一個 Wi-Fi 的手機也能連
#   ./start.sh --port 9000
#   ./start.sh --dev      開發模式：改程式碼會自動重新載入，並顯示詳細紀錄
#   ./start.sh --no-open  不要自動打開瀏覽器
#   ./start.sh --demo     示範模式：用另一個資料庫 data/demo.db，裡面是六個月的假資料
#   ./start.sh --demo --reset   刪掉示範資料庫，重新產生一份
#
# 第一次執行會自動：建立虛擬環境、安裝套件、產生 .env（含隨機 secret key）、
# 建立資料庫，並在還沒有任何使用者時請你建立帳號。
set -euo pipefail

cd "$(dirname "$0")"

HOST="127.0.0.1"
PORT=""
DEV=0
OPEN=1
DEMO=0
RESET=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --lan) HOST="0.0.0.0"; shift ;;
    --port) PORT="${2:?--port 需要指定數字}"; shift 2 ;;
    --dev) DEV=1; shift ;;
    --no-open) OPEN=0; shift ;;
    --demo) DEMO=1; shift ;;
    --reset) RESET=1; shift ;;
    -h|--help) sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "不認得的參數：$1（用 --help 看用法）" >&2; exit 1 ;;
  esac
done

say() { printf '\033[1;34m==>\033[0m %s\n' "$*"; }

if [[ "$RESET" == 1 && "$DEMO" != 1 ]]; then
  echo "--reset 只能和 --demo 一起用（不會刪你真正的資料庫）" >&2
  exit 1
fi

# 示範模式：改用獨立的資料庫與連接埠，絕不碰 data/finance.db
if [[ "$DEMO" == 1 ]]; then
  export FINANCE_DATABASE_PATH="./data/demo.db"
  export FINANCE_DEMO_MODE=true
  PORT="${PORT:-8001}"
  if [[ "$RESET" == 1 ]]; then
    say "刪除舊的示範資料庫"
    rm -f data/demo.db data/demo.db-wal data/demo.db-shm
  fi
fi
PORT="${PORT:-8000}"

# 1. 虛擬環境：需要 Python 3.12 以上
if [[ ! -x .venv/bin/python ]]; then
  PY=""
  for candidate in python3.14 python3.13 python3.12 python3; do
    if command -v "$candidate" >/dev/null 2>&1 &&
       "$candidate" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)' 2>/dev/null; then
      PY="$candidate"; break
    fi
  done
  if [[ -z "$PY" ]]; then
    echo "找不到 Python 3.12 以上的版本，可以用 Homebrew 安裝：brew install python" >&2
    exit 1
  fi
  say "建立虛擬環境（$("$PY" --version)）"
  "$PY" -m venv .venv
fi

# 2. 套件：requirements 有變動時才重新安裝
STAMP=".venv/.requirements-installed"
if [[ ! -f "$STAMP" || requirements.txt -nt "$STAMP" || requirements-dev.txt -nt "$STAMP" ]]; then
  say "安裝套件"
  .venv/bin/pip install -q --upgrade pip
  .venv/bin/pip install -q -r requirements-dev.txt
  touch "$STAMP"
fi

# 3. 設定檔：沒有就從範本建立，並換上隨機的 secret key
if [[ ! -f .env ]]; then
  say "建立 .env（已產生隨機的 FINANCE_SECRET_KEY）"
  KEY="$(.venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(32))')"
  sed "s|^FINANCE_SECRET_KEY=.*|FINANCE_SECRET_KEY=${KEY}|" .env.example > .env
elif grep -qE '^FINANCE_SECRET_KEY=(change-me)?$' .env; then
  say "把 .env 裡預設的 FINANCE_SECRET_KEY 換成隨機值（已登入的裝置需要重新登入）"
  KEY="$(.venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(32))')"
  sed -i '' "s|^FINANCE_SECRET_KEY=.*|FINANCE_SECRET_KEY=${KEY}|" .env
fi

# 4. 資料庫：建立或升級到最新結構
.venv/bin/python -m app.cli migrate >/dev/null 2>&1 || .venv/bin/python -m app.cli migrate

# 5. 帳號：示範模式自動建立示範帳號與假資料；一般模式在沒有帳號時請你建立
if [[ "$DEMO" == 1 ]]; then
  .venv/bin/python -m app.cli init-demo
fi
USERS="$(.venv/bin/python -c '
from sqlalchemy import func, select
from app.db import session_factory
from app.models import User
with session_factory()() as db:
    print(db.scalar(select(func.count()).select_from(User)))
')"
if [[ "$DEMO" != 1 && "$USERS" == "0" ]]; then
  say "還沒有任何帳號，先建立一個"
  read -r -p "帳號名稱：" NEW_USER
  .venv/bin/python -m app.cli create-user "$NEW_USER"
fi

# 6. 啟動
URL="http://localhost:${PORT}"
echo
if [[ "$DEMO" == 1 ]]; then
  say "示範模式已啟動：${URL}（資料庫：data/demo.db）"
  say "示範帳號：demo，密碼：demo1234"
  say "不要了就刪掉 data/demo.db，或用 ./start.sh --demo --reset 重新產生"
else
  say "記帳本已啟動：${URL}"
fi
if [[ "$HOST" == "0.0.0.0" ]]; then
  IP="$(ipconfig getifaddr en0 2>/dev/null || ipconfig getifaddr en1 2>/dev/null || true)"
  [[ -n "$IP" ]] && say "手機請連：http://${IP}:${PORT}（需在同一個 Wi-Fi）"
fi
say "要關閉的話，在這個視窗按 Ctrl + C"
echo

# 網站準備好之後自動打開瀏覽器
if [[ "$OPEN" == 1 ]] && command -v open >/dev/null 2>&1; then
  (
    for _ in $(seq 1 40); do
      curl -sf "${URL}/healthz" >/dev/null 2>&1 && { open "$URL"; break; }
      sleep 0.25
    done
  ) &
fi

if [[ "$DEV" == 1 ]]; then
  exec .venv/bin/uvicorn app.main:app --reload --host "$HOST" --port "$PORT"
else
  exec .venv/bin/uvicorn app.main:app --host "$HOST" --port "$PORT" --log-level warning
fi
