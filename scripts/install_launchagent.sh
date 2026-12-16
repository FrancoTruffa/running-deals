#!/usr/bin/env bash
# LaunchAgent de Nike (solo local). Uso:
#   scripts/install_launchagent.sh install     instala (o actualiza) y arranca
#   scripts/install_launchagent.sh uninstall   lo saca (deja ~/.running-deals)
#   scripts/install_launchagent.sh status      estado, commit de producción y últimas líneas del log
#
# Nunca corre el checkout de trabajo. Arma ~/.running-deals/:
#   prod/            clon aparte (HTTPS, repo público, sin credenciales). Antes de cada corrida:
#                    git fetch + git reset --hard origin/main, y corre solo si el CI de ese commit
#                    en main está en verde (gh run list).
#   .env             solo SUPABASE_DB_URL (copiada del .env del repo la primera vez), modo 600.
#                    Fuera de cualquier checkout: ni un `git clean` ni un cambio a medio hacer lo
#                    tocan, y no queda al alcance de un commit.
#   bin/run-nike.sh  el script que corre launchd (generado desde ops/launchd/run-nike.sh.template).
set -euo pipefail
LABEL=com.running-deals.nike
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
RD_HOME="${RD_HOME:-$HOME/.running-deals}"
PROD="$RD_HOME/prod"
RUNNER="$RD_HOME/bin/run-nike.sh"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOGDIR="$HOME/Library/Logs/running-deals"
DOMAIN="gui/$(id -u)"

need() { command -v "$1" || { echo "no encuentro $1 en el PATH" >&2; exit 1; }; }

case "${1:-}" in
  install)
    UV="$(need uv)"; GH="$(need gh)"; need git >/dev/null
    "$GH" auth status >/dev/null 2>&1 || { echo "gh no está logueado (gh auth login)" >&2; exit 1; }
    SLUG="$(cd "$ROOT" && "$GH" repo view --json nameWithOwner --jq .nameWithOwner)"
    umask 077
    mkdir -p "$RD_HOME/bin" "$LOGDIR" "$(dirname "$PLIST")"
    chmod 700 "$RD_HOME"
    if [ ! -d "$PROD/.git" ]; then
      git clone --quiet "https://github.com/$SLUG.git" "$PROD"
      echo "clon de producción: $PROD"
    fi
    if [ ! -s "$RD_HOME/.env" ]; then
      if grep -qs '^SUPABASE_DB_URL=.\+' "$ROOT/.env"; then
        grep '^SUPABASE_DB_URL=' "$ROOT/.env" > "$RD_HOME/.env"   # nunca se imprime
        echo "creado $RD_HOME/.env (solo SUPABASE_DB_URL, modo 600)"
      else
        echo "aviso: falta SUPABASE_DB_URL; Nike va a escribir en el SQLite del clon" >&2
      fi
    fi
    chmod 600 "$RD_HOME/.env" 2>/dev/null || true
    sed -e "s#__RD_HOME__#$RD_HOME#g" -e "s#__SLUG__#$SLUG#g" -e "s#__GH__#$GH#g" \
      -e "s#__UV__#$UV#g" "$ROOT/ops/launchd/run-nike.sh.template" > "$RUNNER"
    chmod 700 "$RUNNER"
    sed -e "s#__RUNNER__#$RUNNER#g" -e "s#__PROD__#$PROD#g" -e "s#__LOGDIR__#$LOGDIR#g" \
      "$ROOT/ops/launchd/$LABEL.plist.template" > "$PLIST"
    plutil -lint "$PLIST" >/dev/null
    launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
    launchctl bootstrap "$DOMAIN" "$PLIST"
    echo "instalado: $PLIST → $RUNNER"
    echo "logs: $LOGDIR/nike.log y nike.err.log"
    ;;
  uninstall)
    launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
    rm -f "$PLIST"
    echo "desinstalado (queda $RD_HOME: borralo a mano si no lo vas a usar)"
    ;;
  status)
    launchctl print "$DOMAIN/$LABEL" 2>/dev/null | grep -E "state|last exit code|run interval" \
      || echo "no está cargado"
    [ -d "$PROD/.git" ] && echo "producción: $(git -C "$PROD" log -1 --format='%h %s')"
    tail -n 20 "$LOGDIR/nike.log" 2>/dev/null || true
    ;;
  *)
    echo "uso: $0 install|uninstall|status" >&2; exit 2 ;;
esac
