#!/bin/sh
# Unified Undercurrent pipeline coordinator (daily incremental + monthly full rebuild).
# Replaces tools/weekly.sh once tools/replay_30d.py passes (Astra P0.6 & P1.3).
#
# Usage:
#   sh tools/scheduler.sh [--mode auto|daily|monthly] [--dry-run] [--force] [--no-deploy] [--allow-battery]
#
# Env:
#   RADAR_ROOT       isolated workspace root (default: repo root)
#   UC_FORCE=1       ignore daily cycle / monthly freshness guards and force deploy even if 0 new papers
#   UC_NO_DEPLOY=1   build + check only; skip vercel deploy and NEVER touch publish.stamp / daily.date / monthly.stamp
#   UC_ALLOW_BATTERY=1  run even when not on AC power
#   UC_DRY=1         same as --dry-run (writes nothing to data/ or logs)
ulimit -n 65536 2>/dev/null || true
cd "$(dirname "$0")/.." || exit 1

MODE="auto"
DRY_RUN="${UC_DRY:-}"
FORCE="${UC_FORCE:-}"
NO_DEPLOY="${UC_NO_DEPLOY:-}"
ALLOW_BATTERY="${UC_ALLOW_BATTERY:-}"
HAS_LOCK_TAG=0

# Parse flags first (preserving original args for lock-tag re-exec when needed)
ORIG_ARGS=""
for arg in "$@"; do
  case "$arg" in
    --_lock=daily.sh|--_lock=monthly.sh) HAS_LOCK_TAG=1 ;;
  esac
done

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1 ;;
    --force) FORCE=1 ;;
    --no-deploy) NO_DEPLOY=1 ;;
    --allow-battery) ALLOW_BATTERY=1 ;;
    --mode)
      shift
      [ $# -gt 0 ] || { echo "missing value for --mode" >&2; exit 2; }
      MODE="$1"
      ;;
    --mode=*) MODE="${1#--mode=}" ;;
    --_lock=daily.sh|--_lock=monthly.sh) ;;
    -h|--help)
      echo "Usage: sh tools/scheduler.sh [--mode auto|daily|monthly] [--dry-run] [--force] [--no-deploy] [--allow-battery]"
      exit 0
      ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
  shift
done

case "$MODE" in
  auto|daily|monthly) ;;
  *) echo "invalid --mode: $MODE (expected auto|daily|monthly)" >&2; exit 2 ;;
esac

WORK_ROOT="${RADAR_ROOT:-.}"
DATA_DIR="$WORK_ROOT/data"
LOG_DIR="$DATA_DIR/log"
SITE_DIR="$WORK_ROOT/site"
LOCK="$DATA_DIR/run.lock"
SERVE_PID="$DATA_DIR/serve.pid"
BUILD_STAMP="$DATA_DIR/build.stamp"
PUBLISH_STAMP="$DATA_DIR/publish.stamp"
MONTHLY_STAMP="$DATA_DIR/monthly.stamp"
WEEKLY_STAMP="$DATA_DIR/weekly.stamp"
DAILY_DATE="$DATA_DIR/daily.date"
LOCK_TAGS="run_all\.sh|weekly\.sh|daily\.sh|monthly\.sh|scheduler\.sh"
PY=.venv/bin/python

# Compute arXiv announcement cycle date in US/Eastern:
# arXiv announces at 20:00 ET; >= 20:30 ET counts as the next announcement cycle date.
# That way an early 04:00 catch-up run never suppresses the 22:00 post-announcement run,
# while duplicate triggers within the same announcement cycle exit 0 silently.
CYCLE_DATE=$($PY - <<'EOF'
import datetime as dt
from zoneinfo import ZoneInfo
now_et = dt.datetime.now(ZoneInfo("America/New_York"))
d = now_et.date()
if (now_et.hour, now_et.minute) >= (20, 30):
    d = d + dt.timedelta(days=1)
print(d.isoformat())
EOF
) || { echo "failed to compute arXiv cycle date" >&2; exit 1; }

# Script-side first-Sunday monthly detection (avoids launchd Day+Weekday OR bug)
resolve_mode() {
  if [ "$MODE" != "auto" ]; then
    echo "$MODE"
    return
  fi
  dow=$(date +%u)          # 1=Mon .. 7=Sun
  dom=$(date +%d | sed 's/^0//')
  is_first_sun=0
  if [ "$dow" = "7" ] && [ "$dom" -le 7 ]; then
    is_first_sun=1
  fi
  # If first Sunday and monthly.stamp was not already updated in the last 2 days -> monthly
  if [ "$is_first_sun" = "1" ]; then
    if [ ! -f "$MONTHLY_STAMP" ] || [ -z "$(find "$MONTHLY_STAMP" -mtime -2 2>/dev/null)" ]; then
      echo "monthly"
      return
    fi
  fi
  # If monthly.stamp is older than 30 days -> monthly
  if [ -f "$MONTHLY_STAMP" ]; then
    if [ -z "$(find "$MONTHLY_STAMP" -mtime -30 2>/dev/null)" ]; then
      echo "monthly"
      return
    fi
  elif [ -f "$WEEKLY_STAMP" ]; then
    if [ -z "$(find "$WEEKLY_STAMP" -mtime -30 2>/dev/null)" ]; then
      echo "monthly"
      return
    fi
  else
    # No monthly or weekly stamp yet; default to daily unless monthly is explicitly requested or map_meta is >30d old
    echo "daily"
    return
  fi
  echo "daily"
}

RESOLVED_MODE=$(resolve_mode)

# Dry-run: strictly BEFORE mkdir/exec/lock so it never writes logs or touches data/
if [ -n "$DRY_RUN" ]; then
  echo "scheduler dry-run: mode=$RESOLVED_MODE (requested=$MODE) cycle_date=$CYCLE_DATE work_root=$WORK_ROOT"
  echo "  stamps: build=$BUILD_STAMP publish=$PUBLISH_STAMP monthly=$MONTHLY_STAMP daily_date=$DAILY_DATE"
  if [ "$RESOLVED_MODE" = "monthly" ]; then
    echo "step: harvest: timeout 7200 $PY -m radar.harvest_api --overlap-days 14"
    echo "step: embed new papers: timeout 10800 $PY -m radar.enrich --months 2 (up to 3 attempts)"
    echo "step: affiliations (soft): timeout 1800 $PY -m radar.institutions"
    echo "step: hf_daily (soft): timeout 600 $PY -m radar.hf_daily --days 14"
    echo "step: load_extra (soft): timeout 1800 $PY -m radar.load_extra"
    echo "step: citation refresh (soft): timeout 10800 $PY -m radar.enrich --refresh --older-days 6 --limit 100000"
    echo "step: refs (soft): timeout 14400 $PY -m radar.refs --max-minutes 180"
    echo "step: full pipeline: timeout 10800 ./run_all.sh (reusing UC_PIPELINE_LOCK_PID)"
    echo "step: export: timeout 3600 $PY -m radar.export --out $SITE_DIR --ideas 20"
    echo "step: preview (soft): timeout 180 node tools/shot.cjs"
    echo "step: snapshot checks + touch $BUILD_STAMP"
    echo "step: deploy: timeout 1800 vercel deploy $SITE_DIR --prod --yes --archive=tgz (skipped if UC_NO_DEPLOY=1; touches publish.stamp, monthly.stamp, daily.date only on deploy)"
  else
    echo "step: harvest: timeout 3600 $PY -m radar.harvest_api --overlap-days 7"
    echo "step: embed new papers: timeout 7200 $PY -m radar.enrich --months 2 (up to 3 attempts)"
    echo "step: incremental map: timeout 1800 $PY -m radar.map --incremental"
    echo "step: affiliations (soft): timeout 1800 $PY -m radar.institutions"
    echo "step: hf_daily (soft): timeout 600 $PY -m radar.hf_daily --days 7"
    echo "step: load_extra (soft): timeout 1800 $PY -m radar.load_extra"
    echo "step: links (daily + complete-month tables): timeout 3600 $PY -m radar.links"
    echo "step: citations (soft): timeout 1800 $PY -m radar.citations"
    echo "step: signals: timeout 1800 $PY -m radar.signals --top 40"
    echo "step: export: timeout 3600 $PY -m radar.export --out $SITE_DIR --ideas 0"
    echo "step: preview (soft): timeout 180 node tools/shot.cjs"
    echo "step: snapshot checks + touch $BUILD_STAMP"
    echo "step: deploy (only if new mapped papers > 0 or UC_FORCE=1; skipped if UC_NO_DEPLOY=1): timeout 1800 vercel deploy $SITE_DIR --prod --yes --archive=tgz"
  fi
  exit 0
fi

# Re-exec with a lock tag recognized by radar/serve.py and run_all.sh (daily.sh / monthly.sh)
if [ "$HAS_LOCK_TAG" = "0" ]; then
  tag="daily.sh"
  [ "$RESOLVED_MODE" = "monthly" ] && tag="monthly.sh"
  re_args="--_lock=$tag --mode=$RESOLVED_MODE"
  [ -n "$FORCE" ] && re_args="$re_args --force"
  [ -n "$NO_DEPLOY" ] && re_args="$re_args --no-deploy"
  [ -n "$ALLOW_BATTERY" ] && re_args="$re_args --allow-battery"
  # shellcheck disable=SC2086
  exec /bin/sh "$0" $re_args
fi

mkdir -p "$LOG_DIR"
LOG="$LOG_DIR/scheduler-$(date +%F).log"
exec >>"$LOG" 2>&1

say() { echo "== $(date '+%F %T') [$RESOLVED_MODE] $*"; }
notify_once() {
  cat_slug=$(echo "$1" | tr -cs 'A-Za-z0-9_-' '-' | sed 's/^-//;s/-$//')
  msg="$2"
  flag="$LOG_DIR/notify-$(date +%F)-${cat_slug:-general}.flag"
  if [ -f "$flag" ]; then
    say "notify suppressed (already alerted today for $cat_slug): $msg"
    return 0
  fi
  touch "$flag"
  osascript -e "display notification \"$msg\" with title \"undercurrent $RESOLVED_MODE\"" 2>/dev/null || true
}
fail() {
  cat_slug="$1"; shift
  say "FAILED ($cat_slug): $*"
  notify_once "$cat_slug" "Failed: $* (log: $LOG)"
  exit 1
}
soft() {
  cat_slug="$1"; label="$2"; shift 2
  "$@" || {
    say "$label failed; continuing with last good data"
    notify_once "$cat_slug" "$label failed; continuing with last good data (log: $LOG)"
  }
}

check_pid() {
  [ -f "$1" ] || return 1
  p=$(head -1 "$1" | tr -dc 0-9)
  cmd=$( [ -n "$p" ] && ps -p "$p" -o command= 2>/dev/null )
  if [ -z "$cmd" ]; then say "removed stale lock $1 (pid ${p:-?} not running)"
  elif echo "$cmd" | grep -Eq "$2"; then return 0
  else say "removed stale lock $1 (pid $p is $(basename "$(ps -p "$p" -o comm=)"), not $2)"; fi
  rm -f "$1"; return 1
}
take_lock() { ( set -C; echo $$ > "$LOCK" ) 2>/dev/null; }

say "start (cycle_date=$CYCLE_DATE force=${FORCE:-0} no_deploy=${NO_DEPLOY:-0})"

# Freshness guard (skipped under UC_FORCE=1 or --force)
if [ -z "$FORCE" ]; then
  if [ "$RESOLVED_MODE" = "daily" ] && [ -f "$DAILY_DATE" ]; then
    last_cycle=$(head -1 "$DAILY_DATE" | tr -d '[:space:]')
    if [ "$last_cycle" = "$CYCLE_DATE" ]; then
      say "cycle $CYCLE_DATE already published; exiting cleanly"
      exit 0
    fi
  fi
fi

# AC power guard
if [ -z "$ALLOW_BATTERY" ] && ! pmset -g batt | head -1 | grep -q "AC Power"; then
  say "on battery; will retry at next trigger"
  exit 0
fi

# Unified exclusive pipeline lock (reused by run_all.sh via UC_PIPELINE_LOCK_PID)
if ! take_lock; then
  if check_pid "$LOCK" "$LOCK_TAGS"; then
    say "another pipeline job holds $LOCK (pid $p); exiting cleanly"
    exit 0
  fi
  take_lock || fail "lock" "cannot create $LOCK"
fi
export UC_PIPELINE_LOCK_PID=$$
trap 'rm -f "$LOCK" "$DATA_DIR/preview-http.pid"' EXIT
trap 'exit 143' TERM
trap 'exit 130' INT

if check_pid "$SERVE_PID" "radar\.serve"; then
  say "local server is running ($SERVE_PID, pid $p); skipping"
  notify_once "serve-running" "Skipped: stop the local server so the $RESOLVED_MODE update can run"
  exit 0
fi

point_count() {
  $PY - <<'EOF'
import duckdb
from radar.paths import db_path
p = db_path()
if not p.exists():
    print(0)
else:
    con = duckdb.connect(str(p), read_only=True)
    try:
        print(con.execute("select count(*) from point_index").fetchone()[0])
    except Exception:
        print(0)
    finally:
        con.close()
EOF
}

run_preview_and_checks() {
  say "preview"
  ( cd "$SITE_DIR" && exec python3 -m http.server 8797 >/dev/null 2>&1 ) & echo $! > "$DATA_DIR/preview-http.pid"
  sleep 2
  PUPPETEER_CORE="${PUPPETEER_CORE:-$HOME/.claude/skills/gstack/node_modules/puppeteer-core}" \
    timeout 180 node tools/shot.cjs http://localhost:8797/map/ "$SITE_DIR/preview.png" --no-measure --wait 4000 >/dev/null 2>&1 \
    || say "preview failed (placeholder will show)"
  kill "$(cat "$DATA_DIR/preview-http.pid")" 2>/dev/null || true
  rm -f "$DATA_DIR/preview-http.pid"

  say "snapshot checks"
  $PY -m radar.export --check "$SITE_DIR" || fail "export-check" "export --check failed"
  $PY - <<'EOF' || fail "snapshot-checks" "snapshot point/size sanity failed"
import json, sys
from radar.paths import site_dir
sd = site_dir()
m = json.load(open(sd / "data/meta.json"))
f = json.load(open(sd / "data/manifest.json"))
print("points", m["n_points"], "files", f["files"], "bytes", f["bytes"])
sys.exit(0 if m["n_points"] > 400_000 and f["bytes"] < 300_000_000 else 1)
EOF
  touch "$BUILD_STAMP"
}

BEFORE_POINTS=$(point_count)
say "points before run: $BEFORE_POINTS"

if [ "$RESOLVED_MODE" = "monthly" ]; then
  say "harvest (14-day overlap)"
  timeout 7200 $PY -m radar.harvest_api --overlap-days 14 || fail "harvest" "harvest_api failed"
  say "embed new papers"
  ok=
  for i in 1 2 3; do
    timeout 10800 $PY -m radar.enrich --months 2 && { ok=1; break; }
    say "enrich attempt $i failed; retry in 120s"
    sleep 120
  done
  [ -n "$ok" ] || fail "enrich" "enrich failed after 3 attempts"
  soft "institutions" "institutions" timeout 1800 $PY -m radar.institutions
  soft "hf-daily" "hf_daily" timeout 600 $PY -m radar.hf_daily --days 14
  soft "load-extra" "load_extra" timeout 1800 $PY -m radar.load_extra
  soft "enrich-refresh" "enrich --refresh" timeout 10800 $PY -m radar.enrich --refresh --older-days 6 --limit 100000
  soft "refs" "refs" timeout 14400 $PY -m radar.refs --max-minutes 180
  say "full pipeline (run_all.sh)"
  timeout 10800 ./run_all.sh || fail "run-all" "run_all.sh failed"
  say "export (ideas=20)"
  timeout 3600 $PY -m radar.export --out "$SITE_DIR" --ideas 20 || fail "export" "export failed"
  run_preview_and_checks

  if [ -n "$NO_DEPLOY" ]; then
    say "UC_NO_DEPLOY set; skipping deploy (leaving publish.stamp, monthly.stamp, daily.date untouched)"
    exit 0
  fi
  say "deploy"
  mkdir -p "$SITE_DIR/.vercel" && cp tools/vercel-project.json "$SITE_DIR/.vercel/project.json" \
    || fail "vercel-link" "missing tools/vercel-project.json"
  timeout 1800 env VERCEL_CLI_NO_UPDATE_NOTIFIER=1 vercel deploy "$SITE_DIR" --prod --yes --archive=tgz || fail "deploy" "vercel deploy failed"
  touch "$PUBLISH_STAMP" "$MONTHLY_STAMP"
  printf '%s\n' "$CYCLE_DATE" > "$DAILY_DATE"
  say "done (monthly published for cycle $CYCLE_DATE)"
  notify_once "published-monthly" "Published monthly rebuild ($CYCLE_DATE)"
  exit 0
fi

# Daily incremental path
say "harvest (7-day overlap)"
timeout 3600 $PY -m radar.harvest_api --overlap-days 7 || fail "harvest" "harvest_api failed"
say "embed new papers"
ok=
for i in 1 2 3; do
  timeout 7200 $PY -m radar.enrich --months 2 && { ok=1; break; }
  say "enrich attempt $i failed; retry in 120s"
  sleep 120
done
[ -n "$ok" ] || fail "enrich" "enrich failed after 3 attempts"

say "incremental map"
timeout 1800 $PY -m radar.map --incremental || fail "map-incremental" "map --incremental failed"

AFTER_POINTS=$(point_count)
NEW_POINTS=$((AFTER_POINTS - BEFORE_POINTS))
say "points after incremental map: $AFTER_POINTS (added=$NEW_POINTS)"

soft "institutions" "institutions" timeout 1800 $PY -m radar.institutions
soft "hf-daily" "hf_daily" timeout 600 $PY -m radar.hf_daily --days 7
soft "load-extra" "load_extra" timeout 1800 $PY -m radar.load_extra

say "signals"
timeout 1800 $PY -m radar.signals --top 40 || fail "signals" "signals failed"
say "links"
timeout 3600 $PY -m radar.links || fail "links" "links failed"
soft "citations" "citations" timeout 1800 $PY -m radar.citations
say "export (ideas=0)"
timeout 3600 $PY -m radar.export --out "$SITE_DIR" --ideas 0 || fail "export" "export failed"
run_preview_and_checks

if [ -n "$NO_DEPLOY" ]; then
  say "UC_NO_DEPLOY set; skipping deploy (leaving publish.stamp and daily.date untouched)"
  exit 0
fi

if [ "$NEW_POINTS" -le 0 ] && [ -z "$FORCE" ]; then
  say "0 new mapped papers and UC_FORCE not set; skipping deploy (leaving publish.stamp untouched)"
  exit 0
fi

say "deploy (+$NEW_POINTS mapped papers)"
mkdir -p "$SITE_DIR/.vercel" && cp tools/vercel-project.json "$SITE_DIR/.vercel/project.json" \
  || fail "vercel-link" "missing tools/vercel-project.json"
timeout 1800 env VERCEL_CLI_NO_UPDATE_NOTIFIER=1 vercel deploy "$SITE_DIR" --prod --yes --archive=tgz || fail "deploy" "vercel deploy failed"
touch "$PUBLISH_STAMP"
printf '%s\n' "$CYCLE_DATE" > "$DAILY_DATE"
say "done (daily published +$NEW_POINTS papers for cycle $CYCLE_DATE)"
notify_once "published-daily" "Published daily update (+$NEW_POINTS papers, cycle $CYCLE_DATE)"
