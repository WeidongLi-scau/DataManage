#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: scripts/verify_topology.sh [OPTIONS]

Run an isolated end-to-end production topology verification against Docker Compose
(PostgreSQL 18 + Redis 7 + RQ Worker + Meilisearch + Gunicorn + Nginx).

Options:
  --port PORT     Host loopback port to bind ephemeral Nginx (default: 18080)
  --keep          Keep ephemeral Compose stack and temp directory after completion
  -h, --help      Show this help message
EOF
}

PORT="18080"
KEEP="0"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --port)
      PORT="${2:?--port requires a port number}"
      shift 2
      ;;
    --keep)
      KEEP="1"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if ! command -v docker >/dev/null 2>&1; then
  echo "docker command is required to run production topology verification." >&2
  exit 1
fi
if ! docker compose version >/dev/null 2>&1; then
  echo "docker compose v2 plugin is required." >&2
  exit 1
fi
if ! docker info >/dev/null 2>&1; then
  echo "Cannot connect to the Docker daemon (e.g., /var/run/docker.sock permission denied or daemon stopped)." >&2
  echo "Ensure Docker is running and your user has permission (or run in CI)." >&2
  exit 1
fi

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

if [[ -x "$REPO_ROOT/.venv/bin/python" ]]; then
  PYTHON_BIN="$REPO_ROOT/.venv/bin/python"
else
  PYTHON_BIN="python3"
fi

WORK_DIR="$(mktemp -d -- "${TMPDIR:-/tmp}/teaminfo-topology.XXXXXX")"
chmod 700 "$WORK_DIR"

export COMPOSE_PROJECT_NAME="teaminfo-verify-$$"
ENV_FILE="$WORK_DIR/.env"
OVERRIDE_FILE="$WORK_DIR/compose.override.yaml"
DATA_DIR="$WORK_DIR/data"
mkdir -p "$DATA_DIR/files" "$DATA_DIR/postgres" "$DATA_DIR/meilisearch" "$DATA_DIR/backup-status" "$WORK_DIR/backups"

cleanup() {
  local exit_code=$?
  if [[ "$KEEP" == "0" ]]; then
    docker compose -f compose.yaml -f "$OVERRIDE_FILE" --env-file "$ENV_FILE" down -v --remove-orphans >/dev/null 2>&1 || true
    if ! rm -rf -- "$WORK_DIR" 2>/dev/null; then
      docker run --rm -v "${DATA_DIR}:/cleanup_data" --entrypoint sh postgres:18-alpine \
        -c 'rm -rf /cleanup_data/files /cleanup_data/postgres /cleanup_data/meilisearch' >/dev/null 2>&1 || true
      rm -rf -- "$WORK_DIR" 2>/dev/null || true
    fi
  else
    echo "Keeping ephemeral topology stack: project=$COMPOSE_PROJECT_NAME dir=$WORK_DIR port=$PORT"
  fi
  exit "$exit_code"
}
trap cleanup EXIT

SECRET_VAL="$("$PYTHON_BIN" -c 'import secrets; print(secrets.token_urlsafe(64))' 2>/dev/null || openssl rand -base64 48 | tr -d '\n')"
DB_PASS="$("$PYTHON_BIN" -c 'import secrets; print(secrets.token_urlsafe(24))' 2>/dev/null || openssl rand -hex 24)"
MEILI_KEY="$("$PYTHON_BIN" -c 'import secrets; print(secrets.token_urlsafe(24))' 2>/dev/null || openssl rand -hex 24)"

cat > "$ENV_FILE" <<EOF
DJANGO_SECRET_KEY=${SECRET_VAL}
DJANGO_DEBUG=0
DJANGO_ALLOWED_HOSTS=localhost,127.0.0.1,web
ENABLE_HTTPS=0
TRUSTED_PROXY_CIDRS=${TRUSTED_PROXY_CIDRS:-127.0.0.1/32,${DOCKER_BACKEND_SUBNET:-10.250.10.0/24}}
DOCKER_BACKEND_SUBNET=${DOCKER_BACKEND_SUBNET:-10.250.10.0/24}
LAN_BIND_IP=127.0.0.1
DATABASE_NAME=teaminfo
DATABASE_USER=teaminfo
DATABASE_PASSWORD=${DB_PASS}
MEILI_MASTER_KEY=${MEILI_KEY}
HOST_DATA_ROOT=${DATA_DIR}
NGINX_X_ACCEL_REDIRECT_PREFIX=/internal-files
MAX_UPLOAD_SIZE=104857600
MAX_BATCH_UPLOAD_SIZE=1073741824
EOF

cat > "$OVERRIDE_FILE" <<EOF
services:
  web:
    env_file: !override
      - ${ENV_FILE}
    volumes:
      - ./tests/integration:/app/tests/integration:ro
  worker:
    env_file: !override
      - ${ENV_FILE}
  nginx:
    ports: !override
      - "127.0.0.1:${PORT}:80"
EOF

dc() {
  docker compose -f compose.yaml -f "$OVERRIDE_FILE" --env-file "$ENV_FILE" "$@"
}

echo "[1/6] Starting PostgreSQL 18 + Redis 7 + Meilisearch + Gunicorn + RQ Worker + Nginx..."
dc build
dc run --rm --no-deps -T --user 0:0 --entrypoint sh web -c 'chown 10001:10001 /app/data/files && chmod 755 /app/data/files'
dc up -d --wait

echo "[2/6] Running PostgreSQL/Redis/RQ/Meilisearch integration tests inside web container..."
dc stop worker
dc exec -T -e RUN_TOPOLOGY_TESTS=1 web \
  python manage.py test tests.integration.test_topology.PostgresAndServicesTopologyTests -v 2
dc start worker

echo "[3/6] Seeding ephemeral user for live Nginx edge tests..."
EDGE_USER="topo_edge_user"
EDGE_PASS="TopologyEdgePass123!"
GROUP_ID="$(dc exec -T web python manage.py shell -c "
from django.contrib.auth import get_user_model
from library.models import ArchiveGroup, UserAccountState
User = get_user_model()
u, created = User.objects.get_or_create(username='${EDGE_USER}', defaults={'is_staff': True})
u.set_password('${EDGE_PASS}')
u.is_staff = True
u.save()
UserAccountState.objects.update_or_create(user=u, defaults={'must_change_password': False})
g, _ = ArchiveGroup.objects.get_or_create(name='Topology Edge Group', defaults={'is_active': True})
g.members.add(u)
print(g.pk)
" | tail -n 1 | tr -d '\r')"

echo "[4/6] Running live Nginx X-Accel-Redirect, Range & Header alignment tests..."
TOPOLOGY_BASE_URL="http://127.0.0.1:${PORT}" \
TOPOLOGY_USERNAME="${EDGE_USER}" \
TOPOLOGY_PASSWORD="${EDGE_PASS}" \
TOPOLOGY_GROUP_ID="${GROUP_ID}" \
  "$PYTHON_BIN" -m unittest tests.integration.test_nginx_edge.LiveNginxEdgeTopologyTests -v

echo "[5/6] Verifying Meilisearch disconnect fallback and recovery..."
dc restart nginx >/dev/null
nginx_ready="0"
for _ in $(seq 1 50); do
  if curl -fsS "http://127.0.0.1:${PORT}/nginx-health" >/dev/null 2>&1; then
    nginx_ready="1"
    break
  fi
  sleep 0.2
done
if [[ "$nginx_ready" != "1" ]]; then
  echo "Timed out waiting for Nginx /nginx-health after restart" >&2
  exit 1
fi
dc stop meilisearch
FALLBACK_STATUS="$(curl -sS -o /dev/null -w '%{http_code}' "http://127.0.0.1:${PORT}/health/")"
if [[ "$FALLBACK_STATUS" != "200" ]]; then
  echo "Expected /health/ 200 during Meilisearch outage, got $FALLBACK_STATUS" >&2
  exit 1
fi
COOKIE_JAR="$WORK_DIR/meili_check_cookies.json"
TOPOLOGY_PORT="$PORT" TOPOLOGY_USER="$EDGE_USER" TOPOLOGY_PASS="$EDGE_PASS" COOKIE_JAR="$COOKIE_JAR" "$PYTHON_BIN" - <<'PY'
import json
import os
import re
import requests

base = f"http://127.0.0.1:{os.environ['TOPOLOGY_PORT']}"
session = requests.Session()
login_url = f"{base}/login/"
page = session.get(login_url, timeout=10)
page.raise_for_status()
csrf = session.cookies.get("csrftoken") or re.search(
    r'name="csrfmiddlewaretoken"\s+value="([^"]+)"', page.text
).group(1)
login_resp = session.post(
    login_url,
    data={
        "username": os.environ["TOPOLOGY_USER"],
        "password": os.environ["TOPOLOGY_PASS"],
        "csrfmiddlewaretoken": csrf,
    },
    headers={"Referer": login_url},
    allow_redirects=True,
    timeout=10,
)
assert (
    login_resp.status_code == 200
    and "/login/" not in login_resp.url
    and "/password/change/" not in login_resp.url
), f"Login failed: {login_resp.status_code} {login_resp.url}"

search_resp = session.get(f"{base}/?q=Edge", timeout=10)
assert search_resp.status_code == 200, f"Fallback search failed: {search_resp.status_code}"
cleaned = re.sub(r"</?mark[^>]*>", "", search_resp.text)
assert "Edge 32B Payload" in cleaned, "Missing 'Edge 32B Payload' in DB fallback search results"
assert "Edge PDF Preview" in cleaned, "Missing 'Edge PDF Preview' in DB fallback search results"

sys_resp = session.get(f"{base}/system/", timeout=10)
assert sys_resp.status_code == 200, f"/system/ failed: {sys_resp.status_code}"
assert "连接异常（已切换至数据库检索）" in sys_resp.text, "Expected Meilisearch outage status on /system/"

with open(os.environ["COOKIE_JAR"], "w", encoding="utf-8") as fh:
    json.dump(requests.utils.dict_from_cookiejar(session.cookies), fh)
PY
dc start meilisearch
TOPOLOGY_PORT="$PORT" COOKIE_JAR="$COOKIE_JAR" "$PYTHON_BIN" - <<'PY'
import json
import os
import re
import time
import requests

base = f"http://127.0.0.1:{os.environ['TOPOLOGY_PORT']}"
session = requests.Session()
with open(os.environ["COOKIE_JAR"], encoding="utf-8") as fh:
    session.cookies.update(requests.utils.cookiejar_from_dict(json.load(fh)))

deadline = time.monotonic() + 30.0
recovered = False
while time.monotonic() < deadline:
    sys_resp = session.get(f"{base}/system/", timeout=10)
    if sys_resp.status_code == 200 and "运行正常" in sys_resp.text:
        recovered = True
        break
    time.sleep(0.5)
assert recovered, "Timed out waiting for Meilisearch status '运行正常' on /system/"

search_resp = session.get(f"{base}/?q=Edge", timeout=10)
assert search_resp.status_code == 200, f"Post-recovery search failed: {search_resp.status_code}"
cleaned = re.sub(r"</?mark[^>]*>", "", search_resp.text)
assert "Edge 32B Payload" in cleaned, "Missing 'Edge 32B Payload' after Meilisearch recovery"
PY

echo "[6/6] Running PostgreSQL backup + restore-check smoke test..."
bash scripts/backup.sh \
  --mode postgres \
  --env-file "$ENV_FILE" \
  --data-root "$DATA_DIR" \
  --output-dir "$WORK_DIR/backups"
BACKUP_ARCHIVE="$(find "$WORK_DIR/backups" -maxdepth 1 -name 'teaminfo-backup-*.tar.gz' | head -n 1)"
bash scripts/restore-check.sh \
  --mode postgres \
  --env-file "$ENV_FILE" \
  --archive "$BACKUP_ARCHIVE"

echo "Production topology verification PASSED."
