#!/usr/bin/env bash
# Installs / updates Livreto behind Cloudflare Tunnel (or any HTTPS reverse proxy), with OAuth.
# Safe to re-run: keeps your settings, key and password.
#   RESET_PASSWORD=1 ./install.sh   → choose a new admin password
#   RESET_KEY=1 ./install.sh        → enter a new Gemini API key
set -euo pipefail
cd "$(dirname "$0")"

say() { printf '\n\033[1;34m==> %s\033[0m\n' "$*"; }
die() { printf '\033[1;31m%s\033[0m\n' "$*"; exit 1; }
SUDO=""; [ "$(id -u)" -ne 0 ] && SUDO="sudo"

# ---------------------------------------------------------------- Docker
if ! command -v docker >/dev/null 2>&1; then
  say "Installing Docker"
  curl -fsSL https://get.docker.com | $SUDO sh
  $SUDO usermod -aG docker "$USER" || true
fi
DOCKER="docker"; docker info >/dev/null 2>&1 || DOCKER="$SUDO docker"
$DOCKER compose version >/dev/null 2>&1 || die "docker compose plugin missing"

touch .env; chmod 600 .env

get() { grep -E "^$1=" .env | head -1 | cut -d= -f2- || true; }
set_var() { { grep -vE "^$1=" .env || true; echo "$1=$2"; } > .env.tmp; mv .env.tmp .env; chmod 600 .env; }

# ---------------------------------------------------------------- settings
say "Settings"
CUR_DOMAIN="$(get DOMAIN)"
read -rp "Public hostname you'll route through the tunnel${CUR_DOMAIN:+ [$CUR_DOMAIN]}: " D
D="${D:-$CUR_DOMAIN}"; D="${D#https://}"; D="${D%%/*}"
[ -n "$D" ] || die "A hostname is required (e.g. docs.example.com)"
set_var DOMAIN "$D"

CUR_BIND="$(get BIND)"; CUR_BIND="${CUR_BIND:-127.0.0.1:8090}"
echo "Where should the app listen for cloudflared?"
echo "  127.0.0.1:8090      if cloudflared runs directly on this VPS"
echo "  <internal-ip>:8090  if cloudflared runs in Docker or elsewhere on your network"
read -rp "Listen on [$CUR_BIND]: " B
B="${B:-$CUR_BIND}"
re='^[][0-9a-fA-F.:]+:[0-9]+$'; [[ "$B" =~ $re ]] || die "Use the form IP:PORT"
set_var BIND "$B"

if [ -z "$(get GEMINI_API_KEY)" ] || [ "${RESET_KEY:-}" = 1 ]; then
  echo "Your Gemini API key, from https://aistudio.google.com/apikey. It embeds your documents and each search query."
  read -rsp "Paste the Gemini API key, then Enter: " KEY; echo
  [ -n "$KEY" ] || die "No key given"
  code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 20 -H "x-goog-api-key: $KEY" -H 'content-type: application/json' \
    -d '{"content":{"parts":[{"text":"teste"}]}}' \
    "https://generativelanguage.googleapis.com/v1beta/models/gemini-embedding-001:embedContent")"
  [ "$code" = 200 ] || die "Gemini rejected that key (HTTP $code)"
  set_var GEMINI_API_KEY "$KEY"
  unset KEY
fi

CUR_TITLE="$(get SERVER_TITLE)"; CUR_TITLE="${CUR_TITLE:-My documents}"
read -rp "Name shown to the AI and on the login page [$CUR_TITLE]: " T
T="${T:-$CUR_TITLE}"; set_var SERVER_TITLE "$T"

mkdir -p sources library secrets
chmod 700 secrets
[ -f collections.yaml ] || { cp collections.example.yaml collections.yaml; echo "Created collections.yaml from the example — edit it to describe your collections."; }

say "Building the image"
$DOCKER compose build -q livreto

if [ -z "$(get ADMIN_PASSWORD_HASH)" ] || [ "${RESET_PASSWORD:-}" = 1 ]; then
  echo "Choose an admin password. You'll type it once in the browser when connecting Claude."
  read -rsp "Admin password (min 10 chars): " P1; echo
  read -rsp "Repeat: " P2; echo
  [ "$P1" = "$P2" ] || die "Passwords don't match"
  HASH="$(printf '%s' "$P1" | $DOCKER compose run --rm -T --no-deps livreto node server.mjs hash-password)" || die "Could not hash password"
  unset P1 P2
  set_var ADMIN_PASSWORD_HASH "$HASH"
fi

# ---------------------------------------------------------------- start
say "Building the ingest image (OCR and document tools — the first time takes a few minutes)"
$DOCKER compose --profile tools build -q ingest

# This project used to be called rag-mcp. Move an existing install over: free the port and keep the saved logins.
OLD_VOL=rag-mcp_rag-mcp-data
OLD="$($DOCKER ps -aq --filter "volume=$OLD_VOL")"
if [ -n "$OLD" ]; then
  say "Moving your rag-mcp install to Livreto"
  $DOCKER stop $OLD >/dev/null
  if ! $DOCKER compose run --rm -T --no-deps --user root --entrypoint sh -v "$OLD_VOL:/old:ro" livreto -c 'cp -a /old/. /data/'; then
    $DOCKER start $OLD >/dev/null
    die "Could not copy the saved logins. The old server is running again; nothing was removed."
  fi
  $DOCKER rm $OLD >/dev/null
  echo "Saved logins copied. The old volume was kept; delete it when you're happy: $DOCKER volume rm $OLD_VOL"
fi

say "Starting"
$DOCKER compose up -d --remove-orphans livreto

for i in $(seq 1 20); do curl -fsS "http://$B/healthz" >/dev/null 2>&1 && break; sleep 1; done
curl -fsS "http://$B/healthz" >/dev/null 2>&1 && echo "App is up on http://$B" || die "App didn't start. See: $DOCKER compose logs livreto"

say "Checking https://$D"
if curl -fsS "https://$D/.well-known/oauth-protected-resource" >/dev/null 2>&1; then
  echo "Reachable through Cloudflare."
else
  cat <<EOF
Not reachable yet. In Cloudflare Zero Trust → Networks → Tunnels → (your tunnel)
→ Public Hostname → Add:
     Hostname: $D
     Service:  HTTP  →  $B
Do NOT put a Cloudflare Access policy on this hostname (Claude can't log in through it).
Then re-run this script, or just test: curl https://$D/healthz
EOF
fi

cat <<EOF

────────────────────────────────────────────────────────────
 Add it as a custom connector with this URL:

   https://$D/mcp

 Claude: Settings → Connectors → Add custom connector.
 Gemini: add a custom MCP server (connected apps).
 Leave any OAuth Client ID/Secret fields empty. A page opens —
 enter your admin password and click Allow.
────────────────────────────────────────────────────────────
 Build your libraries (edit collections.yaml, put files in sources/<collection>/):
   $DOCKER compose run --rm ingest extract   # free: check text and titles in library/<collection>/
   $DOCKER compose run --rm ingest build     # embeds and builds library/<collection>.db
   $DOCKER compose run --rm ingest add       # later: adds new files, keeps everything else
 Test a search:   $DOCKER compose exec livreto node server.mjs search "your question"
 Logs:            $DOCKER compose logs -f livreto
 Disconnect all:  $DOCKER compose exec livreto rm -f /data/oauth.json && $DOCKER compose restart
 New password:    RESET_PASSWORD=1 ./install.sh
EOF
