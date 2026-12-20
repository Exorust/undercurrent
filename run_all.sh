#!/bin/sh
# Full pipeline after harvest. Each stage logs to data/log/<stage>.log; the script stops on the first failed stage.
# Signals and backtest come first because they need no embeddings.
# Stages in order: signals, backtest-<cutoff> x4, bteval (soft), hn (soft), enrich, map,
#   load_extra (merges data/raw/* Parquet into the DB; needs the new point_index from map, and must run before links
#   because links builds citation links from the merged references), links, citations (citation percentiles and
#   per-topic signals; needs paper_topics from map and runs after links), merge, report.
# Lock (arch §5.3 / Astra P0.6): data/run.lock holds the owning pipeline pid, removed on exit; refuses while
# data/serve.pid names a live radar.serve. When invoked by weekly.sh/daily.sh/monthly.sh that already holds
# data/run.lock (UC_PIPELINE_LOCK_PID), run_all.sh reuses that lock without releasing it early.
# RADAR_DRY=1 replaces every stage with `sleep 1` (lock tests only; touches no database).
ulimit -n 65536 2>/dev/null || true
cd "$(dirname "$0")" || exit 1
WORK_ROOT="${RADAR_ROOT:-.}"
DATA_DIR="$WORK_ROOT/data"
LOG_DIR="$DATA_DIR/log"
REPORT_DIR="$WORK_ROOT/report"
LOCK="$DATA_DIR/run.lock"
SERVE_PID="$DATA_DIR/serve.pid"
mkdir -p "$LOG_DIR" "$REPORT_DIR"
PY=.venv/bin/python
CUTOFFS="2025-01-01 2025-04-01 2025-07-01 2025-10-01"   # backtest cutoffs; keep in step with the default in radar/backtest.py
LOCK_TAGS="run_all\.sh|weekly\.sh|daily\.sh|monthly\.sh"

# check_pid FILE REGEX: 0 = names a live process whose command matches REGEX; otherwise report and remove the stale file
check_pid() {
  [ -f "$1" ] || return 1
  p=$(head -1 "$1" | tr -dc 0-9)
  cmd=$( [ -n "$p" ] && ps -p "$p" -o command= 2>/dev/null )
  if [ -z "$cmd" ]; then echo "removed stale lock $1 (pid ${p:-?} not running)" >&2
  elif echo "$cmd" | grep -Eq "$2"; then return 0
  else echo "removed stale lock $1 (pid $p is $(basename "$(ps -p "$p" -o comm=)"), not $2)" >&2; fi
  rm -f "$1"; return 1
}
take_lock() { ( set -C; echo $$ > "$LOCK" ) 2>/dev/null; }   # set -C: create only if missing (atomic)

OWN_LOCK=1
if [ -n "$UC_PIPELINE_LOCK_PID" ] && [ -f "$LOCK" ] && [ "$(head -1 "$LOCK" | tr -dc 0-9)" = "$UC_PIPELINE_LOCK_PID" ] \
   && check_pid "$LOCK" "$LOCK_TAGS"; then
  OWN_LOCK=0
else
  if ! take_lock; then
    if check_pid "$LOCK" "$LOCK_TAGS"; then echo "$LOCK names a running pipeline (pid $p). Wait for it." >&2; exit 1; fi
    take_lock || { echo "cannot create $LOCK" >&2; exit 1; }
  fi
fi
child=
trap '[ "$OWN_LOCK" = 1 ] && rm -f "$LOCK"; [ -n "$child" ] && kill $child 2>/dev/null' EXIT
trap 'exit 143' TERM; trap 'exit 130' INT     # sh skips the EXIT trap on an untrapped signal; route signals through exit
# own lock first, then the server's: if both start at once both refuse, never both run (arch §5.3)
if check_pid "$SERVE_PID" "radar\.serve"; then
  echo "$SERVE_PID names a running server (pid $p, radar.serve). Stop it first." >&2; exit 1
fi

stage() {
  name=$1; shift; echo "== $name start $(date +%H:%M:%S)"
  [ -n "$RADAR_DRY" ] && set -- sleep 1
  # in the background + wait, so a SIGTERM to this shell is handled now, not after the stage ends
  "$@" > "$LOG_DIR/$name.log" 2>&1 & child=$!
  if wait $child; then child=; tail -50 "$LOG_DIR/$name.log"; echo "== $name ok $(date +%H:%M:%S)"
  else child=; tail -25 "$LOG_DIR/$name.log"; echo "== FAILED $name"; return 1; fi
}
enrich_retry() {  # enrich is resumable; retry a bounded number of times on API trouble
  for i in 1 2 3 4 5 6; do $PY -m radar.enrich --months 40 && return 0; echo "enrich attempt $i failed, retrying in 90s"; sleep 90; done; return 1
}
stage signals  $PY -m radar.signals --top 40 || exit 1
for c in $CUTOFFS; do stage "backtest-$c" $PY -m radar.signals --top 0 --cutoff "$c" || exit 1; done
stage bteval   $PY -m radar.backtest || echo "(backtest eval failed; continuing)"
stage hn       $PY -m radar.hn --top 40 || echo "(hn check failed; continuing)"
stage enrich   enrich_retry || exit 1
stage map      $PY -m radar.map --llm-labels || exit 1
stage load_extra timeout 1800 $PY -m radar.load_extra || exit 1
stage links    $PY -m radar.links || exit 1
stage citations  timeout 1800 $PY -m radar.citations || exit 1
stage merge    $PY -m radar.merge --n 8 || exit 1
stage report   $PY -m radar.report || exit 1
echo "== all done $(date +%H:%M:%S)"
