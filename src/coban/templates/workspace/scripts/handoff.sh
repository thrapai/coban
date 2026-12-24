#!/usr/bin/env bash
# Ctrl-b H requests a handoff; Ctrl-b K restarts with a fresh saved handoff.
set -eu
here="$(cd "$(dirname "$0")" && pwd)"
export COBAN_WORKSPACE="$(cd "$here/.." && pwd)"
cd "$COBAN_WORKSPACE"
coban="$COBAN_WORKSPACE/.coban/bin/coban"
[ -x "$coban" ] || coban=coban

case "${1:-}" in
  bind)
    tmux=(tmux)
    if [ -n "${COBAN_TMUX_SOCKET:-}" ]; then tmux+=(-L "$COBAN_TMUX_SOCKET"); fi
    printf -v command 'env %q %q' "COBAN_TMUX_SOCKET=${COBAN_TMUX_SOCKET:-}" "$here/handoff.sh"
    for key in H h; do "${tmux[@]}" bind-key "$key" run-shell -b "$command prepare"; done
    for key in K k; do "${tmux[@]}" bind-key "$key" run-shell -b "$command restart"; done
    ;;
  on-stop)
    if [ -f "$COBAN_WORKSPACE/.cache/handoff-ready" ]; then
      exec "$coban" handoff _run on-stop
    fi
    ;;
  clear)
    # Existing tmux bindings can still point at this action after a Coban upgrade.
    shift
    if [ "${1:-}" = --after-stop ]; then
      exec "$coban" handoff _run restart --expected "$2"
    fi
    exec "$coban" handoff _run restart
    ;;
  *)
    exec "$coban" handoff _run "$@"
    ;;
esac
