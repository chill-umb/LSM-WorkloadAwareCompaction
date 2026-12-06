#!/usr/bin/env bash
# The `workers` mode of 00_setup_machine.sh, 01_preflight.sh and
# 02_calibrate_machine.sh. Run on the prime, it does that step on every
# machine of WORKER_IP_FILE at once and prints one line per machine as it
# ends: SUCCESS, or FAILED with the reason and the machine's log. Then a
# summary, and a last line <STEP>_EXIT=. Sourced after config.sh; the caller
# sets WORKERS_STEP (00, 01, 02).
#
# WORKER_IP_FILE (default worker_private_ip.txt in the repository): one
# machine per line, "<index> <ip>", or "<ip>" (its index is then its place in
# the list, from 1). Blank lines and # comments are skipped, so the list can
# hold two machines or ten. A listed address of this machine is done here.
# SSH: MACHINES_USER (default this user) with MACHINES_SSH_KEY (default
# ~/.ssh/chameleon-cloud-experiment-key-pair.pem); an unknown host key is
# accepted, a changed one (a reused IP) is refused and named.
#
# A long step (01, 02) runs on each machine in a tmux session (fleet-<step>)
# writing ~/node_ops/fleet-jobs/fleet-<step>.log there, so it outlives the
# prime's terminal. The prime asks every WORKERS_POLL_SECONDS (60) whether it
# has ended; run again while the sessions go, it waits for them instead of
# starting new ones. Logs on the prime: ~/node_ops/fleet/<step>-<time>/<ip>.log.

WORKER_IP_FILE="${WORKER_IP_FILE:-$PROJECT_ROOT/worker_private_ip.txt}"
MACHINES_SSH_KEY="${MACHINES_SSH_KEY:-$HOME/.ssh/chameleon-cloud-experiment-key-pair.pem}"
MACHINES_USER="${MACHINES_USER:-$(id -un)}"
WORKERS_POLL_SECONDS="${WORKERS_POLL_SECONDS:-60}"
# The repository's path on the machines: this one's, where 00 copies it.
WORKERS_REMOTE_ROOT="${WORKERS_REMOTE_ROOT:-$PROJECT_ROOT}"
WORKERS_SSH_OPTS=(-i "$MACHINES_SSH_KEY" -o BatchMode=yes -o ConnectTimeout=15
                  -o ServerAliveInterval=30 -o StrictHostKeyChecking=accept-new)
WORKER_INDEXES=()
WORKER_IPS=()
WORKERS_WHY=""

workers_die() { echo "[$WORKERS_STEP] $*" >&2; exit 2; }

workers_is_self() {  # $1 = IP
  [[ " $(hostname -I 2>/dev/null) 127.0.0.1 " == *" $1 "* ]]
}

# WORKER_INDEXES and WORKER_IPS from WORKER_IP_FILE; a bad list exits 2
# before any machine is touched.
workers_load() {
  local idx ip dup
  [[ -f "$WORKER_IP_FILE" ]] || workers_die "no worker list at $WORKER_IP_FILE"
  while read -r idx ip; do
    [[ "$idx" != BAD ]] || workers_die "$WORKER_IP_FILE: '$ip' is not \"<index> <ip>\" or \"<ip>\""
    [[ "$idx" =~ ^[0-9]+$ ]] || workers_die "$WORKER_IP_FILE: index '$idx' is not a number"
    [[ "$ip" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] ||
      workers_die "$WORKER_IP_FILE: '$ip' is not an IPv4 address"
    WORKER_INDEXES+=("$idx")
    WORKER_IPS+=("$ip")
  done < <(awk '{ sub(/#.*/, "") } NF == 0 { next } { n++ }
                NF == 1 { print n, $1; next } NF == 2 { print $1, $2; next }
                { $1 = $1; print "BAD", $0 }' "$WORKER_IP_FILE")
  (( ${#WORKER_IPS[@]} )) || workers_die "$WORKER_IP_FILE lists no machine"
  dup="$(printf '%s\n' "${WORKER_IPS[@]}" | sort | uniq -d | paste -sd' ')"
  [[ -z "$dup" ]] || workers_die "$WORKER_IP_FILE lists $dup more than once"
  dup="$(printf '%s\n' "${WORKER_INDEXES[@]}" | sort | uniq -d | paste -sd' ')"
  [[ -z "$dup" ]] || workers_die "$WORKER_IP_FILE gives index $dup to more than one machine"
  for ip in "${WORKER_IPS[@]}"; do
    workers_is_self "$ip" || [[ -f "$MACHINES_SSH_KEY" ]] ||
      workers_die "no SSH key at $MACHINES_SSH_KEY (set MACHINES_SSH_KEY)"
  done
}

workers_on() {  # $1 = IP, $2 = a shell command, run there (here for this machine)
  if workers_is_self "$1"; then
    bash -c "$2" < /dev/null
  else
    ssh -n "${WORKERS_SSH_OPTS[@]}" "$MACHINES_USER@$1" "$2"
  fi
}

workers_put() {  # $1 = IP, $2 = a path there: stdin goes to that file
  if workers_is_self "$1"; then
    bash -c "cat > $2"
  else
    ssh "${WORKERS_SSH_OPTS[@]}" "$MACHINES_USER@$1" "cat > $2"
  fi
}

# $1 = IP, $2 = log. Prints the machine's host name; when it cannot be
# reached, prints why and returns 1.
workers_reach() {
  local host
  if workers_is_self "$1"; then
    hostname
    return 0
  fi
  if host="$(ssh -n "${WORKERS_SSH_OPTS[@]}" "$MACHINES_USER@$1" hostname 2>> "$2")"; then
    echo "$host"
    return 0
  fi
  if grep -q 'IDENTIFICATION HAS CHANGED' "$2"; then
    echo "its host key changed (a reused IP?): check the machine, then ssh-keygen -R $1"
  else
    echo "unreachable: $(tail -n 1 "$2")"
  fi
  return 1
}

# The machine's result line. $1 = IP, $2 = host name ("" when unknown),
# $3 = "" on success, else why it failed, $4 = what succeeded, $5 = log,
# $6 = SECONDS when it started.
workers_report() {
  local s=$(( SECONDS - $6 )) took
  if (( s >= 3600 )); then took="$(( s / 3600 ))h$(( s % 3600 / 60 ))m"
  else took="$(( s / 60 ))m$(( s % 60 ))s"; fi
  if [[ -z "$3" ]]; then
    echo "[$WORKERS_STEP] $1 ($2): SUCCESS, $4 ($took)"
    echo 0 > "$5.exit"
  else
    echo "[$WORKERS_STEP] $1${2:+ ($2)}: FAILED, $3 ($took; log $5)"
    echo 1 > "$5.exit"
  fi
}

# Runs $1 (a function of index, IP, log that ends with workers_report) for
# every loaded machine at once, then the summary; exits. $2 = the step's
# name (the log folder, the header), $3 = the word for a machine that
# succeeded, $4 = the last line's name, $5 = its value when one failed.
workers_run_all() {
  local fn="$1" what="$2" word="$3" exit_name="$4" bad="$5" dir i ip pids=() failed=()
  dir="${NODE_OPS_DIR:-$HOME/node_ops}/fleet/$what-$(date -u +%Y%m%dT%H%M%SZ)"
  mkdir -p "$dir"
  echo "[$WORKERS_STEP] $what, $(date -u '+%F %T') UTC: ${#WORKER_IPS[@]} machine(s) from" \
       "$WORKER_IP_FILE, all at once; logs in $dir"
  for i in "${!WORKER_IPS[@]}"; do
    "$fn" "${WORKER_INDEXES[$i]}" "${WORKER_IPS[$i]}" "$dir/${WORKER_IPS[$i]}.log" &
    pids+=("$!")
  done
  wait "${pids[@]}" || true
  for ip in "${WORKER_IPS[@]}"; do
    [[ "$(cat "$dir/$ip.log.exit" 2>/dev/null)" == 0 ]] || failed+=("$ip")
  done
  echo
  if (( ${#failed[@]} )); then
    echo "[$WORKERS_STEP] $word: $(( ${#WORKER_IPS[@]} - ${#failed[@]} )) of ${#WORKER_IPS[@]};" \
         "not $word: ${failed[*]}"
    echo "$exit_name=$bad"
    exit "$bad"
  fi
  echo "[$WORKERS_STEP] all ${#WORKER_IPS[@]} machine(s) $word"
  echo "$exit_name=0"
  exit 0
}

# A long job on one machine: $1 = IP, $2 = tmux session, $3 = local log,
# $4 = the job (a bash script's text). Starts it there in tmux, unless that
# session is running already (then waits for that one); waits for it;
# appends its log to the local one; returns its exit status. When it cannot
# start or follow the job, sets WORKERS_WHY and returns 255.
workers_job() {
  local ip="$1" session="$2" log="$3" body="$4" jobs='~/node_ops/fleet-jobs' state out lost=0 rc
  if ! state="$(workers_on "$ip" "mkdir -p $jobs; if tmux has-session -t =$session 2>/dev/null; then
      echo RUNNING; elif pgrep -x db_bench > /dev/null; then echo BUSY; else echo FREE; fi" 2>> "$log")"; then
    WORKERS_WHY="could not reach it to start the job"
    return 255
  fi
  case "$state" in
    RUNNING) echo "[workers] tmux session $session is running there already: waiting for it" >> "$log" ;;
    BUSY) WORKERS_WHY="a db_bench is running there"; return 255 ;;
    FREE)
      if ! printf '%s\n' "$body" | workers_put "$ip" "$jobs/$session.sh" 2>> "$log" ||
         ! workers_on "$ip" "tmux new-session -d -s $session 'bash $jobs/$session.sh > $jobs/$session.log 2>&1;
             echo JOB_EXIT=\$? >> $jobs/$session.log'" >> "$log" 2>&1; then
        WORKERS_WHY="could not start tmux session $session"
        return 255
      fi
      echo "[workers] started tmux session $session there" >> "$log" ;;
    *) WORKERS_WHY="unexpected answer: $state"; return 255 ;;
  esac
  while :; do
    if out="$(workers_on "$ip" "if tmux has-session -t =$session 2>/dev/null; then echo RUNNING;
               else tail -n 1 $jobs/$session.log 2>/dev/null; fi" 2>> "$log")"; then
      lost=0
      case "$out" in
        RUNNING) sleep "$WORKERS_POLL_SECONDS" ;;
        JOB_EXIT=*) rc="${out#JOB_EXIT=}"; break ;;
        *) WORKERS_WHY="tmux session $session ended without an exit line"; return 255 ;;
      esac
    else
      (( ++lost < 10 )) || { WORKERS_WHY="lost contact (10 tries in a row)"; return 255; }
      sleep "$WORKERS_POLL_SECONDS"
    fi
  done
  workers_on "$ip" "cat $jobs/$session.log" >> "$log" 2>&1 || true
  return "$rc"
}
