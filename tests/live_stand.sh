#!/bin/bash
# Одноразовый стенд для живой проверки: Mattermost + PostgreSQL в Docker, бот — процессом
# из копии этой папки (его запускает tests/live_run.py).
#   tests/live_stand.sh up    — поднять сервер, создать команду, пользователей и бота
#   tests/live_stand.sh down  — удалить всё, что создал up
# Рабочие .env и база не используются.
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
DIR=${LIVE_DIR:-${TMPDIR:-/tmp}/birthdays_live}
MM=birthdays-live-mm PG=birthdays-live-pg NET=birthdays-live
IMAGE=${MM_IMAGE:-mattermost/mattermost-team-edition:11.10.1}
MM_PORT=8076 BOT_PORT=8096

down() {
  docker rm -f -v $MM $PG >/dev/null 2>&1 || true
  docker network rm $NET >/dev/null 2>&1 || true
  rm -rf "$DIR"
}

up() {
  down
  mkdir -p "$DIR/bot"
  PASSWORD="Aa1!$(openssl rand -hex 12)"
  docker network create $NET >/dev/null
  docker run -d --name $PG --network $NET -e POSTGRES_USER=mm -e POSTGRES_PASSWORD=mm -e POSTGRES_DB=mm \
    postgres:16-alpine >/dev/null
  docker run -d --platform linux/amd64 --name $MM --network $NET -p 127.0.0.1:$MM_PORT:8065 \
    -e MM_SQLSETTINGS_DRIVERNAME=postgres \
    -e "MM_SQLSETTINGS_DATASOURCE=postgres://mm:mm@$PG:5432/mm?sslmode=disable" \
    -e MM_SERVICESETTINGS_SITEURL=http://localhost:$MM_PORT -e MM_SERVICESETTINGS_ENABLELOCALMODE=true \
    -e MM_SERVICESETTINGS_ENABLEBOTACCOUNTCREATION=true -e MM_SERVICESETTINGS_ENABLEUSERACCESSTOKENS=true \
    -e MM_SERVICESETTINGS_ALLOWEDUNTRUSTEDINTERNALCONNECTIONS=host.docker.internal \
    -e MM_RATELIMITSETTINGS_ENABLE=false $IMAGE >/dev/null
  for _ in $(seq 90); do curl -sf http://localhost:$MM_PORT/api/v4/system/ping >/dev/null && break; sleep 2; done
  ctl() { docker exec $MM mmctl --local "$@"; }
  ctl team create --name test --display-name Test >/dev/null
  for u in alice bob carol dave eve frank; do
    ctl user create --email $u@test.io --username $u --password "$PASSWORD" >/dev/null
  done
  ctl team users add test alice bob carol dave eve frank >/dev/null
  ctl user create --email root@test.io --username root --password "$PASSWORD" --system-admin >/dev/null
  TOKEN=$(PASSWORD="$PASSWORD" API="http://localhost:$MM_PORT/api/v4" python3 - <<'PY'
import json, os, urllib.request as r
api, head = os.environ["API"], {"Content-Type": "application/json"}
def call(path, body):
    resp = r.urlopen(r.Request(api + path, json.dumps(body).encode(), head))
    return resp.headers, json.loads(resp.read())
h, _ = call("/users/login", {"login_id": "root", "password": os.environ["PASSWORD"]})
head["Authorization"] = "Bearer " + h["Token"]
bot = call("/bots", {"username": "richard", "display_name": "Ричард"})[1]["user_id"]
print(call(f"/users/{bot}/tokens", {"description": "live"})[1]["token"])
PY
)
  tar -C "$ROOT" --exclude .git --exclude .venv --exclude .env --exclude data --exclude archive \
    --exclude '*.db' --exclude '*.db.lock' --exclude __pycache__ -cf - . | tar -C "$DIR/bot" -xf -
  # Часовой пояс, в котором сейчас день (10–21 ч): тогда проверка «запущен после 10:00»
  # срабатывает при любом времени прогона.
  TZNAME=$(python3 -c "
from datetime import datetime; from zoneinfo import ZoneInfo
for z in ('Europe/Moscow', 'Asia/Vladivostok', 'Pacific/Kiritimati', 'America/New_York', 'Pacific/Honolulu', 'Asia/Kolkata'):
    if 10 <= datetime.now(ZoneInfo(z)).hour <= 21: print(z); break")
  cat > "$DIR/bot/.env" <<ENV
URL=localhost
MM_SCHEME=http
MM_PORT=$MM_PORT
BOT_TOKEN=$TOKEN
BOT_USERNAME=richard
DB_PATH=$DIR/bot/live.db
BOT_PUBLIC_URL=http://host.docker.internal:$BOT_PORT
BUTTON_PORT=$BOT_PORT
BUTTON_SECRET=$(openssl rand -hex 24)
SCHEDULER_MODE=prod
BOT_TZ=$TZNAME
ENV
  umask 077
  printf '{"url": "http://localhost:%s", "password": "%s", "bot_port": %s}' \
    $MM_PORT "$PASSWORD" $BOT_PORT > "$DIR/live.json"
  echo "Стенд готов: $DIR. Дальше: LIVE_DIR=$DIR python tests/live_run.py"
}
"${1:?up или down}"
