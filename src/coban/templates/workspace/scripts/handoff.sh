#!/usr/bin/env bash
# Clear Çoban's chat safely in one key press (tmux keys bound when ui.panel and ui.handoff are enabled):
#   Ctrl-b H  -> handoff.sh prepare   ask Çoban to save a handoff
#               handoff.sh ready     Çoban runs this once the handoff is saved
#               handoff.sh on-stop   Stop hook: after that turn ends, clear + resume
#   Ctrl-b K  -> handoff.sh clear     manual fallback: clear now if a handoff is fresh
set -u
here="$(cd "$(dirname "$0")" && pwd)"
workspace="$(cd "$here/.." && pwd)"
cache="$workspace/.cache"
handoff_file="memory/session-handoff.md"
marker="$cache/handoff-ready"
exchange="$cache/handoff-exchange.txt"
pending="$cache/handoff-exchange.pending"
transcript_cache="$cache/handoff-transcript"
failure="$cache/handoff-failed"
failure_warned="$cache/handoff-failed.warned"
log="$cache/handoff.log"
pane=""
prune_asks=""
read_asks=""
if [ "${COBAN_UI_OWNER_ASKS:-0}" = 1 ]; then
  prune_asks="close any owner asks you acted on with coban ask-owner done, "
  read_asks=" and review coban ask-owner list"
fi

log_step() (
  umask 077
  set -o pipefail
  mkdir -p "$cache" || return 1
  exec 8>"$log.lock" || return 1
  flock 8 || return 1
  {
    printf '[%s] %s\n' "$(date -Iseconds)" "$1"
    if [ "$#" -gt 1 ]; then tail -n 15 <<< "$2"; fi
  } >> "$log" || return 1
  if [ "$(wc -c < "$log")" -gt 200000 ]; then
    tail -c 200000 "$log" | sed '1d' > "$log.tmp" && mv -f "$log.tmp" "$log"
  fi
)

fresh_marker() {
  if [ ! -f "$marker" ]; then
    log_step "no ready marker"
    return 1
  fi
  saved_at="$(cat "$marker" 2>/dev/null)"
  if [[ ! $saved_at =~ ^[0-9]{1,18}$ ]]; then
    log_step "ready marker is unreadable or has an invalid timestamp"
    return 1
  fi
  local age=$(( $(date +%s) - 10#$saved_at ))
  log_step "ready marker age: ${age}s"
  if [ "$age" -gt 3600 ]; then
    log_step "ready marker is stale"
    return 1
  fi
}

coban_pane() {
  local origin="${1:-}"
  # launch.sh can leave bash as the pane command.
  tmux list-panes -a -F '#{window_name} #{pane_id} #{pane_current_command} #{pane_pid}' \
    | while read -r window id command pid; do
        [ "$window" = coban ] || continue
        if [ -n "$origin" ]; then
          [ "$id" = "$origin" ] || continue
        elif [[ $command != *claude* ]] && ! pgrep -P "$pid" -x claude >/dev/null; then
          continue
        fi
        echo "$id"
        break
      done
}

say() {  # type a line into Çoban's prompt and send it
  tmux send-keys -t "$1" -l "$2" \; send-keys -t "$1" Enter
}

wait_for_idle() {
  local resume="${1:-}" check="idle check"
  [ -z "$resume" ] || check="resume check"
  local deadline=$((SECONDS + 60))
  while [ "$SECONDS" -lt "$deadline" ]; do
    if ! screen="$(tmux capture-pane -pt "$pane")"; then
      idle_error="could not capture the Çoban pane"
      log_step "$check: could not capture pane $pane"
      return 1
    fi
    # shortcut: screen checks are snapshots, use a Claude API for atomic input if available.
    if last_output="$(LC_ALL=C awk -v resume="$resume" '
      /^[[:blank:]]*(──(─)+|━━(━)+|---+)( .+ (─|━|-)+)?[[:blank:]]*$/ {
        has_box = rule && box ~ /^[[:blank:]]*(❯|>)/
        empty = box ~ /^[[:blank:]]*(❯|>)([[:blank:]]| )*\n$/
        prompt = box
        previous_output = before_box
        # A tip or update notice can appear between the spinner and the box.
        spinning = spinner && rule - spinner <= 5 && spinner < rule
        rule = NR
        before_box = output
        box = ""
        next
      }
      { box = box $0 "\n" }
      /^[[:blank:]]*(·|✢|✳|✶|✻|✽)[[:blank:]]+.*(…|[.][.][.])([[:blank:]]|$)/ { spinner = NR }
      /^[[:blank:]]*✔ Update installed · Restart to update[[:blank:]]*$/ { next }
      /[^[:space:]]/ { output = $0 }
      END {
        footer = tolower(box)
        working = spinning || footer ~ /esc(ape)? to (interrupt|stop)|press up to edit queued messages/
        if (resume != "" && has_box && footer ~ /[^[:space:]]/) {
          # Ignore pane wrapping and the prompt glyph when comparing the draft.
          sub(/^[[:blank:]]*(❯|>)/, "", prompt)
          gsub(/([[:space:]]| )/, "", prompt)
          gsub(/[[:space:]]/, "", resume)
          if (empty || (working && prompt != resume)) { print "submitted"; exit }
          if (!working && prompt == resume) { print "draft ready"; exit }
        }
        if (working) {
          print "Claude is working"
          exit 1
        }
        if (!has_box) { print "prompt box not found"; exit 1 }
        if (!empty) { print "prompt is not empty"; exit 1 }
        if (footer !~ /[^[:space:]]/) { print "prompt footer not found"; exit 1 }
        print previous_output
      }
    ' <<< "$screen")"; then
      if [ -n "$resume" ]; then
        log_step "$check: $last_output"
      else
        log_step "idle check: idle"
      fi
      return 0
    fi
    if [ -n "$resume" ]; then
      log_step "$check: ${last_output:-parser failed}"
    else
      log_step "$check: ${last_output:-parser failed}" "$screen"
    fi
    sleep 1
  done
  idle_error="timed out waiting for an empty Çoban prompt (${last_output:-unknown pane state})"
  log_step "$check: timed out (${last_output:-unknown pane state})"
  return 1
}

record_failure() {
  log_step "$1: $2"
  (umask 077; printf '%s\n' "$2" > "$failure.$$" && mv -f "$failure.$$" "$failure")
  local target=()
  if [ -n "$pane" ]; then target=(-t "$pane"); fi
  tmux display-message "${target[@]}" -d 10000 "$2" >&2
  exit 1
}

handoff_paused() {
  record_failure "clear paused" "$1"
}

handoff_failed() {
  rm -f "$failure_warned"
  record_failure "clear failed" "$1"
}

lock_handoff() {
  exec 9>"$marker.lock" || handoff_failed "Handoff could not open the lock"
  flock -n -E 75 9
  case "$?" in
    0) ;;
    75) log_step "handoff skipped: another handoff step is in progress"; exit 0 ;;
    *) handoff_failed "Handoff could not acquire the lock" ;;
  esac
}

coban_bin() {
  if [ -x "$workspace/.coban/bin/coban" ]; then
    printf '%s\n' "$workspace/.coban/bin/coban"
  else
    printf '%s\n' "coban"
  fi
}

submit_resume() {
  local resume="Resume from ${handoff_file}${read_asks}, start background coban inbox wait, handle anything pending, then give me a short status."
  if [ -s "$exchange" ]; then
    resume="Quote .cache/handoff-exchange.txt verbatim first. $resume"
  fi
  local attempt
  say "$pane" "$resume" || handoff_failed "Handoff could not send the resume prompt; resume Çoban manually"
  log_step "resume typed; checking submission"
  for attempt in 1 2 3; do
    sleep 1
    wait_for_idle "$resume" || break
    if [ "$last_output" = submitted ]; then
      log_step "resume sent"
      return 0
    fi
    [ "$attempt" -le 2 ] || break
    if ! tmux send-keys -t "$pane" Enter; then
      log_step "could not retry resume Enter"
      break
    fi
    log_step "resume Enter sent (retry $attempt)"
  done
  handoff_failed "resume prompt typed but not sent; press Enter in Çoban's pane"
}

case "${1:-}" in
  prepare)
    pane="$(coban_pane)"
    [ -n "$pane" ] || { tmux display-message "Çoban pane not found"; exit 1; }
    mkdir -p "$cache" || handoff_failed "Handoff could not create its cache directory"
    lock_handoff
    rm -f "$marker" "$marker.asked" "$pending" "$transcript_cache" "$failure" "$failure_warned" \
      && touch "$marker.asked" || handoff_failed "Handoff could not prepare its workspace files"
    say "$pane" "🧹 Handoff before /clear: run coban handoff write (or write_handoff), fill in Çoban's sections in ${handoff_file}, ${prune_asks}then run scripts/handoff.sh ready. End your turn after saving the handoff." \
      || { rm -f "$marker.asked"; handoff_failed "Handoff could not send the prepare prompt"; }
    tmux display-message "Asked Çoban for a handoff; Ctrl-b K retries the clear if it pauses"
    ;;
  ready)
    [ -f "$marker.asked" ] || { echo "Start a handoff with Ctrl-b H." >&2; exit 1; }
    lock_handoff
    [ -f "$marker.asked" ] || { echo "Start a handoff with Ctrl-b H." >&2; exit 1; }
    check_args=(handoff check)
    if [ -s "$transcript_cache" ]; then
      check_args+=(--transcript "$(cat "$transcript_cache")")
    fi
    if ! check_out="$(COBAN_WORKSPACE="$workspace" "$(coban_bin)" "${check_args[@]}" 2>&1)"; then
      log_step "ready refused: handoff check failed" "$check_out"
      printf '%s\n' "$check_out" >&2
      echo "Handoff is incomplete. Fix the items above in ${handoff_file}, then run scripts/handoff.sh ready again." >&2
      exit 1
    fi
    if [ -s "$pending" ]; then
      mv -f "$pending" "$exchange" || handoff_failed "Handoff could not save the exchange"
    elif [ ! -f "$marker" ]; then
      rm -f "$exchange" || handoff_failed "Handoff could not remove the previous exchange"
    fi
    rm -f "$failure" "$failure_warned" && date +%s > "$marker" || {
      log_step "ready failed: could not save the ready marker"
      exit 1
    }
    log_step "ready marker saved"
    echo "Handoff saved. Coban will try to clear when this turn ends."
    ;;
  on-stop)
    # Complete a handoff requested with Ctrl-b H.
    log_step "on-stop seen"
    cat >/dev/null
    [ -f "$marker.asked" ] && fresh_marker || exit 0
    log_step "starting clear worker"
    setsid -f "$here/handoff.sh" clear --after-stop "$saved_at" </dev/null >/dev/null 2>&1 \
      || handoff_failed "Handoff could not start the clear worker"
    ;;
  clear)
    origin=""
    if [ "${2:-}" = --after-stop ]; then
      sleep 1
      origin="${TMUX_PANE:-}"
    fi
    fresh_marker || {
      tmux display-message "No fresh handoff yet: ask Çoban to prepare one first"
      exit 0
    }
    lock_handoff
    [ "$(cat "$marker" 2>/dev/null)" = "$saved_at" ] || {
      log_step "clear skipped: ready marker changed before the idle check"
      exit 0
    }
    if [ "${2:-}" = --after-stop ]; then
      [ "${3:-}" = "$saved_at" ] || exit 0
      [ -f "$marker.asked" ] || exit 0
    fi
    # Once a clear is attempted, only the manual fallback can retry it.
    rm -f "$marker.asked" || handoff_failed "Handoff could not update its prepare marker"
    pane="$(coban_pane "$origin")"
    [ -n "$pane" ] || handoff_failed "Çoban pane not found"
    log_step "pane found: $pane"
    wait_for_idle || handoff_paused "Handoff paused: $idle_error. Press Ctrl-b K to retry"
    [ -n "$last_output" ] || handoff_paused "Handoff paused: could not read the previous turn above the prompt. Press Ctrl-b K to retry"
    [ "$(cat "$marker" 2>/dev/null)" = "$saved_at" ] || {
      log_step "clear skipped: ready marker changed while waiting for an idle prompt"
      exit 0
    }
    previous_turn="$last_output"
    rm -f "$marker" || handoff_failed "Handoff could not remove its ready marker"
    log_step "ready marker consumed"
    for attempt in 1 2; do
      say "$pane" "/clear" || handoff_failed "Handoff could not send /clear; finish the handoff manually"
      log_step "/clear sent (attempt $attempt)"
      sleep 3
      wait_for_idle || handoff_failed "Handoff paused after /clear: $idle_error"
      if ! grep -Fxq -- "$previous_turn" <<< "$screen"; then
        # The resume prompt runs context-check, so remove any previous failure before sending it.
        rm -f "$failure" "$failure_warned" || log_step "could not remove the previous clear failure"
        submit_resume
        exit 0
      fi
      # New output above the prompt may be an owner turn, so only retry on the old turn.
      [ "$last_output" = "$previous_turn" ] \
        || handoff_failed "Handoff paused: the conversation changed during /clear; finish the handoff manually"
      log_step "previous turn still visible after /clear"
    done
    handoff_failed "Handoff could not confirm /clear after two attempts; finish the handoff manually"
    ;;
  bind)
    printf -v command 'env %q %q' "COBAN_UI_OWNER_ASKS=${COBAN_UI_OWNER_ASKS:-0}" "$here/handoff.sh"
    for key in H h; do tmux bind-key "$key" run-shell -b "$command prepare"; done
    for key in K k; do tmux bind-key "$key" run-shell -b "$command clear"; done
    ;;
  *)
    sed -n '2,6p' "$0"
    ;;
esac
