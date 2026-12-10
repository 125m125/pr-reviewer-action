#!/usr/bin/env bash
set -euo pipefail

mode=$1
attempt=$2
shift 2

case "$mode" in
  run)
    export RB_BATCH_ATTEMPT="$attempt"
    export GIT_TERMINAL_PROMPT=0 GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_SYSTEM=/dev/null
    # Keep the WSL process group identifiable when the Windows caller receives Ctrl+C.
    exec setsid --wait bash -c 'printf "%s\n" "$$" > runner.pid; [[ ! -e cancelled ]] || exit 130; exec bash "$@"' reviewbench "$@"
    ;;
  stop)
    touch cancelled
    if [[ -f runner.pid ]]; then
      read -r pid < runner.pid || true
      if [[ ${pid:-} =~ ^[0-9]+$ ]] && grep -zFqx "RB_BATCH_ATTEMPT=$attempt" "/proc/$pid/environ" 2>/dev/null; then
        kill -TERM -- "-$pid" 2>/dev/null || true
      fi
    fi
    containers=$(docker ps -q --filter "ancestor=$1")
    for id in $containers; do
      if docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$id" 2>/dev/null |
          grep -Fx "RB_BATCH_ATTEMPT=$attempt" >/dev/null; then
        docker stop --timeout 5 "$id" || ! docker inspect "$id" >/dev/null 2>&1
      fi
    done
    ;;
  *) exit 2 ;;
esac
