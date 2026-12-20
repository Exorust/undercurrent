#!/bin/sh
# Weekly job (launchd fires it daily at 04:00; it works only when the last success is 6+ days old).
#   1. harvest the last 14 days of arXiv CS and embed new papers (every week)
#   1b. SOFT (a failure is logged and notified, the run continues on the last good data):
#       institutions (OpenAlex affiliations for every paper not yet looked up),
#       load_extra (merge data/raw/* into the DB),
#       enrich --refresh --older-days 6 --limit 100000 (bounded citation + venue refresh, exits 0 cleanly)
#       institutions and refs exit 3 when ids failed after retries: `soft` notifies, successful chunks are kept
#   2. every week: SOFT refs --max-minutes 180 (only when a new month has completed since the published snapshot),
#       then full pipeline (run_all.sh, sharing the unified data/run.lock), static export with ideas for the top 20 links,
#       size checks, deploy to Vercel
# A failed hard step deploys nothing: the public page keeps the last good snapshot. Failures raise a macOS notification.
# Env: UC_FORCE=1 ignores the 6-day stamp; UC_NO_DEPLOY=1 stops before `vercel deploy` (and never touches $STAMP);
#      UC_ALLOW_BATTERY=1; UC_DRY=1 prints the steps it would run and exits 0 (no log, no data/ access).
# OPENALEX_KEY comes from .env in the repo root (launchd has no shell profile).
ulimit -n 65536 2>/dev/null || true
cd "$(dirname "$0")/.." || exit 1

# dry run: must stay BEFORE mkdir/exec so it never writes $LOG or touches data/
if [ -n "$UC_DRY" ]; then
  since=$(date -v-14d +%F)
  echo "step: harvest: timeout 7200 radar.harvest_api --from $since"
  echo "step: embed new papers: timeout 10800 radar.enrich --months 2 (up to 3 attempts)"
  echo "step: affiliations (soft): timeout 1800 radar.institutions (papers not yet looked up)"
  echo "step: load_extra (soft): timeout 1800 radar.load_extra"
  echo "step: citation refresh (soft): timeout 10800 radar.enrich --refresh --older-days 6 --limit 100000"
  echo "step: last-complete-month check vs published snapshot (decides refs only)"
  echo "step (new month only): refs (soft): timeout 14400 radar.refs --max-minutes 180"
  echo "step: full pipeline: timeout 10800 ./run_all.sh (includes load_extra and citations)"
  echo "step: export: timeout 3600 radar.export --out site --ideas 20"
  echo "step: preview, snapshot checks"
  echo "step: deploy: timeout 1800 vercel deploy site --prod --yes --archive=tgz (skipped when UC_NO_DEPLOY is set; stamp not touched)"
  exit 0
fi

WORK_ROOT="${RADAR_ROOT:-.}"
DATA_DIR="$WORK_ROOT/data"
LOG_DIR="$DATA_DIR/log"
SITE_DIR="$WORK_ROOT/site"
LOCK="$DATA_DIR/run.lock"
SERVE_PID="$DATA_DIR/serve.pid"
STAMP="$DATA_DIR/weekly.stamp"
LOCK_TAGS="run_all\.sh|weekly\.sh|daily\.sh|monthly\.sh"

mkdir -p "$LOG_DIR"
LOG="$LOG_DIR/weekly-$(date +%F).log"
exec >>"$LOG" 2>&1
PY=.venv/bin/python
say() { echo "== $(date '+%F %T') $*"; }
notify() { osascript -e "display notification \"$1\" with title \"undercurrent weekly\"" 2>/dev/null; }
fail() { say "FAILED: $1"; notify "Failed: $1 (log: $LOG)"; exit 1; }
# soft LABEL CMD...: a failure is logged and notified but does not stop the run
soft() { label=$1; shift; "$@" || { say "$label failed; continuing with last good data"; notify "$label failed; continuing with last good data (log: $LOG)"; }; }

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

say "start"
if [ -z "$UC_FORCE" ] && [ -f "$STAMP" ] && [ -n "$(find "$STAMP" -mtime -6 2>/dev/null)" ]; then say "last success under 6 days ago; nothing to do"; exit 0; fi
if [ -z "$UC_ALLOW_BATTERY" ] && ! pmset -g batt | head -1 | grep -q "AC Power"; then say "on battery; retry tomorrow"; exit 0; fi

# unified exclusive pipeline lock covering harvest through deploy (reused by run_all.sh via UC_PIPELINE_LOCK_PID)
if ! take_lock; then
  if check_pid "$LOCK" "$LOCK_TAGS"; then say "another pipeline job holds $LOCK (pid $p); exit"; exit 0; fi
  take_lock || fail "cannot create $LOCK"
fi
export UC_PIPELINE_LOCK_PID=$$
trap 'rm -f "$LOCK"; rm -f "$DATA_DIR/preview-http.pid"' EXIT
trap 'exit 143' TERM; trap 'exit 130' INT

# the database is locked while the local server runs; retry tomorrow rather than kill it
if check_pid "$SERVE_PID" "radar\.serve"; then
  say "local server is running ($SERVE_PID, pid $p); retry tomorrow"; notify "Skipped: stop the local server so the weekly update can run"; exit 0
fi

say "harvest (last 14 days)"
timeout 7200 $PY -m radar.harvest_api --from "$(date -v-14d +%F)" || fail "harvest"
say "embed new papers"
ok=; for i in 1 2 3; do timeout 10800 $PY -m radar.enrich --months 2 && { ok=1; break; }; say "enrich attempt $i failed; retry in 120 s"; sleep 120; done
[ -n "$ok" ] || fail "enrich"
say "affiliations (institutions, papers not yet looked up)"
soft "institutions" timeout 1800 $PY -m radar.institutions
say "load_extra"
soft "load_extra" timeout 1800 $PY -m radar.load_extra
say "refresh citation counts (bounded --limit 100000)"
soft "enrich --refresh" timeout 10800 $PY -m radar.enrich --refresh --older-days 6 --limit 100000

# last complete month now (same rule as serve.py / links.py) vs the one the published snapshot ends at
now=$($PY - <<'EOF'
import duckdb
from radar.paths import db_path
c = duckdb.connect(str(db_path()), read_only=True)
s, h = c.execute("select max(submitted), max(harvested_at) from papers").fetchall()[0]
a = lambda d: d.year * 12 + d.month - 1
e = min(a(s), a(h) - 1)
print(f"{e // 12}-{e % 12 + 1:02d}")
EOF
) || fail "last-month check"
pub=$($PY -c "import json; from radar.paths import site_dir; print(json.load(open(site_dir() / 'data/meta.json'))['windows']['6m']['to'])" 2>/dev/null || echo none)
say "last complete month $now; published snapshot ends $pub"
# the site is rebuilt and deployed every week (new papers, citation counts); the slow references download runs only in a new month

if [ "$now" != "$pub" ]; then say "new month: references (bounded --max-minutes 180)"; soft "refs" timeout 14400 $PY -m radar.refs --max-minutes 180; fi
say "full pipeline"
timeout 10800 ./run_all.sh || fail "run_all.sh"
say "export"
timeout 3600 $PY -m radar.export --out "$SITE_DIR" --ideas 20 || fail "export"

# front-page preview: photograph the exported map (best effort; the page has a placeholder if this fails)
say "preview"
( cd "$SITE_DIR" && exec python3 -m http.server 8797 >/dev/null 2>&1 ) & echo $! > "$DATA_DIR/preview-http.pid"   # exec: $! is the server itself
sleep 2
PUPPETEER_CORE="${PUPPETEER_CORE:-$HOME/.claude/skills/gstack/node_modules/puppeteer-core}" \
  timeout 180 node tools/shot.cjs http://localhost:8797/map/ "$SITE_DIR/preview.png" --no-measure --wait 4000 >/dev/null 2>&1 || say "preview failed (placeholder will show)"
kill "$(cat "$DATA_DIR/preview-http.pid")" 2>/dev/null; rm -f "$DATA_DIR/preview-http.pid"

# sanity: point count and size before anything goes public
$PY - <<'EOF' || fail "snapshot checks"
import json, sys
from radar.paths import site_dir
sd = site_dir()
m = json.load(open(sd / "data/meta.json")); f = json.load(open(sd / "data/manifest.json"))
print("points", m["n_points"], "files", f["files"], "bytes", f["bytes"])
sys.exit(0 if m["n_points"] > 400_000 and f["bytes"] < 300_000_000 else 1)
EOF

if [ -n "$UC_NO_DEPLOY" ]; then say "UC_NO_DEPLOY set; not deploying (leaving $STAMP untouched)"; exit 0; fi
say "deploy"
mkdir -p "$SITE_DIR/.vercel" && cp tools/vercel-project.json "$SITE_DIR/.vercel/project.json" || fail "vercel project link (tools/vercel-project.json)"
timeout 1800 vercel deploy "$SITE_DIR" --prod --yes --archive=tgz || fail "vercel deploy"
touch "$STAMP"
say "done"; notify "Published the $now snapshot"
