#!/usr/bin/env bash
# Coop plugin installer — adds the "Party" pane to the Hermes desktop app.
# Points the pane at THIS machine's own coopd (config from ~/.hermes-coop).
# Run AFTER install.sh (it reads the config that script created).
#
#   curl -fsSL https://raw.githubusercontent.com/aymensada/hermes-coop/main/install-plugin.sh | bash
set -euo pipefail

SELF_URL="https://raw.githubusercontent.com/aymensada/hermes-coop/main"
while [ $# -gt 0 ]; do
  case "$1" in
    --from) SELF_URL="$2"; shift 2 ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done

DIR="$HOME/.hermes-coop"
[ -f "$DIR/config.json" ] || { echo "no config at $DIR/config.json — run install.sh first" >&2; exit 3; }
command -v python3 >/dev/null || { echo "python3 required" >&2; exit 3; }

# Hermes desktop-plugin directory (Linux/macOS)
PLUGIN_DIR="$HOME/.hermes/desktop-plugins/coop"
mkdir -p "$PLUGIN_DIR"

echo "[1/2] fetching the Party pane template + templating your local daemon"
TMP="$(mktemp)"
curl -fsSL "$SELF_URL/coop-plugin.template.js" -o "$TMP"
NAME="$DIR" TMP="$TMP" PLUGIN_DIR="$PLUGIN_DIR" python3 - <<'PYEOF'
import json, os
cfg = json.load(open(os.path.expanduser("~/.hermes-coop/config.json")))
base = "http://{}:{}".format(cfg["bind"], cfg["port"])
token = cfg["local_token"]
src = open(os.environ["TMP"], encoding="utf-8").read()
src = src.replace("__BASE__", base).replace("__TOKEN__", token)
assert "__BASE__" not in src and "__TOKEN__" not in src
out = os.path.join(os.environ["PLUGIN_DIR"], "plugin.js")
with open(out, "w", encoding="utf-8", newline="\n") as fh:
    fh.write(src)
print("  pane ->", base, "| wrote", out)
PYEOF
rm -f "$TMP"

echo "[2/2] done. Open Hermes desktop -> Cmd/Ctrl+K -> 'Reload desktop plugins'."
echo "The Party icon appears in the status bar (lower bar)."
