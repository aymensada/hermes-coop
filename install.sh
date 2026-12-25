#!/usr/bin/env bash
# Coop bootstrap — one command to turn a fresh machine into a Hermes Coop peer.
#
#   curl -fsSL https://raw.githubusercontent.com/aymensada/hermes-coop/main/install.sh | bash -s -- \
#       --name <your-peer-name> [--join <INVITE_CODE>] [--port 8130]
#
# The invite code carries the inviter's address — this installer never needs
# to know it. Downloads coopd from this repo. Requires: python3, curl, and
# Tailscale (for the join handshake). Root NOT required: installs to
# ~/.hermes-coop, runs coopd in the background, registers a cron @reboot
# entry. Windows peers: use install.ps1 instead.
set -euo pipefail

SELF_URL="https://raw.githubusercontent.com/aymensada/hermes-coop/main"
NAME=""
PORT="8130"
JOIN_CODE=""

while [ $# -gt 0 ]; do
  case "$1" in
    --name) NAME="$2"; shift 2 ;;
    --port) PORT="$2"; shift 2 ;;
    --join) JOIN_CODE="$2"; shift 2 ;;
    --from) SELF_URL="$2"; shift 2 ;;   # optional: custom daemon source URL
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done

[ -n "$NAME" ] || { echo "--name <peer-name> required" >&2; exit 2; }

command -v python3 >/dev/null || { echo "python3 required" >&2; exit 3; }
command -v curl >/dev/null || { echo "curl required" >&2; exit 3; }

DIR="$HOME/.hermes-coop"
mkdir -p "$DIR/secrets"

echo "[1/5] fetching coopd from $SELF_URL"
curl -fsSL "$SELF_URL/coopd.py" -o "$DIR/coopd.py"

echo "[2/5] writing config"
if [ -f "$DIR/config.json" ]; then
  echo "  config exists — keeping it (re-run only joins)" >&2
else
  BIND="$(tailscale ip -4 2>/dev/null || hostname -I 2>/dev/null | awk '{print $1}')"
  [ -n "$BIND" ] || { echo "cannot detect local IP (is Tailscale up?)" >&2; exit 4; }
  TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
  NAME="$NAME" BIND="$BIND" PORT="$PORT" TOKEN="$TOKEN" python3 - <<'PYEOF'
import json, os
cfg = {
    "name": os.environ["NAME"],
    "bind": os.environ["BIND"],
    "port": int(os.environ["PORT"]),
    "local_token": os.environ["TOKEN"],
    "friends": {},
    "settings": {"presence_enabled": True},
}
with open(os.path.expanduser("~/.hermes-coop/config.json"), "w", newline="\n") as fh:
    json.dump(cfg, fh, indent=2)
PYEOF
fi

echo "[3/5] starting coopd"
pkill -f "coopd.py --config $DIR/config.json" 2>/dev/null || true
nohup python3 "$DIR/coopd.py" --config "$DIR/config.json" \
    >> "$DIR/coopd-access.log" 2>&1 &
sleep 2

echo "[4/5] persistence (cron @reboot)"
CRON_LINE="@reboot $DIR/start-coopd.sh"
cat > "$DIR/start-coopd.sh" <<EOF
#!/usr/bin/env bash
nohup python3 "$DIR/coopd.py" --config "$DIR/config.json" >> "$DIR/coopd-access.log" 2>&1 &
EOF
chmod +x "$DIR/start-coopd.sh"
if [ "${COOP_SKIP_CRON:-0}" != "1" ]; then
  ( crontab -l 2>/dev/null | grep -v "start-coopd.sh" ; echo "$CRON_LINE" ) | crontab -
fi

echo "[5/5] verifying"
LOCAL_TOKEN="$(python3 -c "import json;print(json.load(open('$DIR/config.json'))['local_token'])")"
BIND="$(python3 -c "import json;print(json.load(open('$DIR/config.json'))['bind'])")"
for i in 1 2 3 4 5 6 7 8 9 10; do
  curl -fsS -H "Authorization: Bearer $LOCAL_TOKEN" "http://${BIND}:${PORT}/ping" >/dev/null 2>&1 && break
  sleep 1
done
curl -fsS -H "Authorization: Bearer $LOCAL_TOKEN" "http://${BIND}:${PORT}/ping" \
  && echo "  local ping OK"

if [ -n "$JOIN_CODE" ]; then
  echo "[join] exchanging handshake with the inviter (from the invite code)"
  curl -fsS -X POST "http://${BIND}:${PORT}/invite/join" \
    -H "Authorization: Bearer $LOCAL_TOKEN" \
    -H 'Content-Type: application/json' -d "{\"code\": \"$JOIN_CODE\"}" \
    && echo "  joined the inviter — two-way hello verified"
else
  echo "[join] skipped (no --join code). Later run:"
  echo "  curl -fsS -X POST http://${BIND}:${PORT}/invite/join -H \"Authorization: Bearer \$LOCAL_TOKEN\" -H 'Content-Type: application/json' -d '{\"code\": \"<CODE>\"}'"
fi

echo "done. peer '$NAME' is live."
