#!/usr/bin/env bash
# LaunchAgent de Nike (solo local). Uso:
#   scripts/install_launchagent.sh install     instala y arranca
#   scripts/install_launchagent.sh uninstall   lo saca
#   scripts/install_launchagent.sh status      estado y últimas líneas del log
set -euo pipefail
LABEL=com.running-deals.nike
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TEMPLATE="$ROOT/ops/launchd/$LABEL.plist.template"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOGDIR="$HOME/Library/Logs/running-deals"
DOMAIN="gui/$(id -u)"

case "${1:-}" in
  install)
    UV="$(command -v uv || true)"
    [ -n "$UV" ] || { echo "no encuentro uv en el PATH" >&2; exit 1; }
    if ! grep -qs '^SUPABASE_DB_URL=.\+' "$ROOT/.env"; then
      echo "aviso: .env no tiene SUPABASE_DB_URL; Nike va a escribir en el SQLite local" >&2
    fi
    mkdir -p "$LOGDIR" "$(dirname "$PLIST")"
    sed -e "s#__UV__#$UV#g" -e "s#__REPO__#$ROOT#g" -e "s#__LOGDIR__#$LOGDIR#g" \
      "$TEMPLATE" > "$PLIST"
    plutil -lint "$PLIST" >/dev/null
    launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
    launchctl bootstrap "$DOMAIN" "$PLIST"
    echo "instalado: $PLIST"
    echo "logs: $LOGDIR/nike.log y nike.err.log"
    ;;
  uninstall)
    launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
    rm -f "$PLIST"
    echo "desinstalado"
    ;;
  status)
    launchctl print "$DOMAIN/$LABEL" 2>/dev/null | grep -E "state|last exit code|run interval" \
      || echo "no está cargado"
    tail -n 20 "$LOGDIR/nike.log" 2>/dev/null || true
    ;;
  *)
    echo "uso: $0 install|uninstall|status" >&2; exit 2 ;;
esac
