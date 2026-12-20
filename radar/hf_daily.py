"""Fetch recent Hugging Face Daily Papers (upvotes + GitHub links) into data/raw/hf_daily.parquet.

Usage:
  python -m radar.hf_daily [--days 7] [--date YYYY-MM-DD] [--out PATH]
  python -m radar.hf_daily --selftest

Output Parquet schema: (arxiv_id VARCHAR, upvotes INTEGER, github_repo VARCHAR, hf_date DATE).
Merges and deduplicates against any existing hf_daily.parquet atomically (tmp -> os.replace).
"""
import argparse, datetime as dt, json, os, pathlib, re, shutil, sys, tempfile, time
import urllib.parse, urllib.request
import duckdb, pandas as pd
from .paths import raw_dir

API = "https://huggingface.co/api/daily_papers"
ARXIV_RE = re.compile(r"(\d{4}\.\d{4,5})(?:v\d+)?")
COLS = ["arxiv_id", "upvotes", "github_repo", "hf_date"]


def _norm_repo(val):
    if not val or not isinstance(val, str):
        return None
    s = val.strip()
    if not s:
        return None
    if s.startswith("github.com/"):
        s = "https://" + s
    if s.startswith(("https://", "http://")):
        return s
    return None


def _norm_date(val, fallback):
    if isinstance(val, dt.date) and not isinstance(val, dt.datetime):
        return val.isoformat()
    if isinstance(val, str) and len(val) >= 10:
        try:
            return dt.date.fromisoformat(val[:10]).isoformat()
        except ValueError:
            pass
    return fallback.isoformat() if isinstance(fallback, dt.date) else str(fallback)[:10]


def parse_payload(payload, query_date):
    """Parse Hugging Face daily_papers JSON list -> list of (arxiv_id, upvotes, github_repo, hf_date)."""
    if not isinstance(payload, list):
        return []
    out = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        paper = item.get("paper") if isinstance(item.get("paper"), dict) else item
        raw_id = str(paper.get("id") or item.get("id") or "").strip()
        m = ARXIV_RE.search(raw_id)
        if not m:
            continue
        arxiv_id = m.group(1)
        raw_up = paper.get("upvotes")
        if raw_up is None:
            raw_up = item.get("upvotes", 0)
        try:
            upvotes = max(0, int(raw_up))
        except (TypeError, ValueError):
            upvotes = 0
        repo = _norm_repo(paper.get("githubRepo") or item.get("githubRepo"))
        hf_date = _norm_date(
            item.get("publishedAt") or paper.get("submittedOnDailyAt") or paper.get("publishedAt"),
            query_date,
        )
        out.append((arxiv_id, upvotes, repo, hf_date))
    return out


def fetch_day(day, tries=4):
    """GET https://huggingface.co/api/daily_papers?date=YYYY-MM-DD with bounded retries."""
    url = f"{API}?{urllib.parse.urlencode({'date': day.isoformat()})}"
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "undercurrent/0.1", "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:
            print(f"hf_daily fetch {day} error {e!r}, try {i + 1}/{tries}", file=sys.stderr, flush=True)
            if i + 1 < tries:
                time.sleep(min(5 * (i + 1), 30))
    raise RuntimeError(f"hf_daily fetch failed for {day}: {url}")


def merge_and_save(rows, out_path):
    """Merge new (arxiv_id, upvotes, github_repo, hf_date) rows with existing Parquet and write atomically."""
    out_path = pathlib.Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    new_df = pd.DataFrame(rows, columns=COLS) if rows else pd.DataFrame(columns=COLS)
    con = duckdb.connect()
    try:
        con.execute("create temp table _all (arxiv_id varchar, upvotes integer, github_repo varchar, hf_date date)")
        if out_path.exists() and out_path.stat().st_size > 0:
            qpath = str(out_path).replace("'", "''")
            con.execute(
                f"insert into _all select cast(arxiv_id as varchar), cast(upvotes as integer), "
                f"cast(github_repo as varchar), cast(hf_date as date) from read_parquet('{qpath}')"
            )
        if len(new_df):
            con.register("_new_df", new_df)
            con.execute(
                "insert into _all select cast(arxiv_id as varchar), cast(upvotes as integer), "
                "cast(github_repo as varchar), cast(hf_date as date) from _new_df"
            )
            con.unregister("_new_df")
        con.execute("""
            create temp table _merged as
            select
              arxiv_id,
              max(upvotes)::integer as upvotes,
              arg_max(github_repo, hf_date) filter (where github_repo is not null) as github_repo,
              max(hf_date)::date as hf_date
            from _all
            where arxiv_id is not null and trim(arxiv_id) <> ''
            group by arxiv_id
            order by hf_date desc, upvotes desc, arxiv_id
        """)
        n_total = int(con.execute("select count(*) from _merged").fetchone()[0])
        tmp_path = out_path.with_suffix(".parquet.tmp")
        qtmp = str(tmp_path).replace("'", "''")
        con.execute(f"copy _merged to '{qtmp}' (format parquet)")
        os.replace(tmp_path, out_path)
        return n_total
    finally:
        con.close()


def run(days=7, single_date=None, out_path=None, fetcher=fetch_day, today=None, sleep_s=0.5):
    target = pathlib.Path(out_path) if out_path else (raw_dir() / "hf_daily.parquet")
    if single_date:
        dates = [dt.date.fromisoformat(single_date)]
    else:
        end_d = today or dt.datetime.now(dt.timezone.utc).date()
        dates = [end_d - dt.timedelta(days=offset) for offset in range(max(days, 1) - 1, -1, -1)]
    collected = []
    for idx, d in enumerate(dates):
        payload = fetcher(d)
        parsed = parse_payload(payload, d)
        collected.extend(parsed)
        if idx + 1 < len(dates) and sleep_s > 0:
            time.sleep(sleep_s)
    n_total = merge_and_save(collected, target)
    print(f"hf_daily: fetched {len(collected)} rows across {len(dates)} day(s) -> {n_total} unique in {target}",
          file=sys.stderr, flush=True)
    return n_total


def selftest():
    """Verify payload parsing, dedupe/merge, and atomic parquet write inside a temp RADAR_ROOT (zero network)."""
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="hf_daily_test_"))
    prev_root = os.environ.get("RADAR_ROOT")
    os.environ["RADAR_ROOT"] = str(tmp)
    try:
        # Seed pre-existing parquet to test merge + dedupe
        target = raw_dir() / "hf_daily.parquet"
        seed = [("2612.00001", 10, "https://github.com/org/old", "2026-12-16"),
                ("2612.00099", 5, None, "2026-12-15")]
        assert merge_and_save(seed, target) == 2

        mock_data = {
            dt.date(2026, 12, 18): [
                {"paper": {"id": "2612.00001v2", "upvotes": 42, "githubRepo": "github.com/org/new"},
                 "publishedAt": "2026-12-18T08:00:00.000Z"},
                {"paper": {"id": "2612.00002", "upvotes": 17, "githubRepo": None},
                 "publishedAt": "2026-12-18T09:00:00.000Z"},
                {"paper": {"id": "not-an-arxiv-id", "upvotes": 99}},  # ignored
            ],
            dt.date(2026, 12, 19): [
                {"paper": {"id": "2612.00002", "upvotes": 35, "githubRepo": "https://github.com/org/repo2"},
                 "publishedAt": "2026-12-19T10:00:00.000Z"},
                {"paper": {"id": "2612.00003", "upvotes": 8}, "publishedAt": "2026-12-19T11:00:00.000Z"},
            ],
        }
        n_total = run(days=2, fetcher=lambda d: mock_data.get(d, []), today=dt.date(2026, 12, 19), sleep_s=0)
        assert n_total == 4, n_total
        assert target.exists() and not target.with_suffix(".parquet.tmp").exists()
        con = duckdb.connect()
        got = {r[0]: r[1:] for r in con.execute(
            f"select arxiv_id, upvotes, github_repo, hf_date from read_parquet('{target}')"
        ).fetchall()}
        con.close()
        assert got["2612.00001"] == (42, "https://github.com/org/new", dt.date(2026, 12, 18)), got["2612.00001"]
        assert got["2612.00002"] == (35, "https://github.com/org/repo2", dt.date(2026, 12, 19)), got["2612.00002"]
        assert got["2612.00003"] == (8, None, dt.date(2026, 12, 19)), got["2612.00003"]
        assert got["2612.00099"] == (5, None, dt.date(2026, 12, 15)), got["2612.00099"]
        print("selftest ok: hf_daily parsed mocked payloads, deduped/merged 4 papers atomically in temp RADAR_ROOT")
    finally:
        if prev_root is None:
            os.environ.pop("RADAR_ROOT", None)
        else:
            os.environ["RADAR_ROOT"] = prev_root
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=int, default=7, help="number of trailing UTC days to fetch (default 7)")
    ap.add_argument("--date", default=None, help="fetch a single YYYY-MM-DD date instead of --days")
    ap.add_argument("--out", default=None, help="output parquet path (default data/raw/hf_daily.parquet)")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    run(days=a.days, single_date=a.date, out_path=a.out)


if __name__ == "__main__":
    main()
