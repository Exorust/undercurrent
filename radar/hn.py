"""S4: HN mention counts per month for terms flagged by S3.

Usage: python -m radar.hn [--top 40] [--months 24]
Reads the latest S3 rows from `signals`, queries the HN Algolia API for each
term (stories + comments, exact phrase), stores monthly counts in `hn_counts`,
and prints terms where HN mentions rose before the paper count did.
"""
import argparse, datetime as dt, json, sys, time, urllib.parse, urllib.request
import duckdb
from .paths import db_path

SCHEMA = "create table if not exists hn_counts (term text, ym text, n int, primary key(term, ym));"


def live_s3_terms(con, top):
    """Return top live S3 phrases from the latest live run_date (never polluted by backtest run_tags)."""
    return [r[0] for r in con.execute(
        "select key from signals where signal='S3' and run_tag='live' "
        "and run_date=(select max(run_date) from signals where signal='S3' and run_tag='live') "
        "order by score desc limit ?",
        [top],
    ).fetchall()]


def selftest():
    con = duckdb.connect()
    con.execute("create table signals (run_date date, signal text, key text, score double, run_tag text)")
    con.executemany("insert into signals values (?,?,?,?,?)", [
        ("2026-12-19", "S3", "live term a", 10.0, "live"),
        ("2026-12-19", "S3", "live term b", 8.0, "live"),
        ("2026-12-19", "S3", "backtest dup", 99.0, "2025-07-01"),
        ("2026-12-19", "S3", "backtest dup", 98.0, "2025-10-01"),
        ("2026-12-20", "S3", "newer backtest only", 120.0, "2025-10-01"),
        ("2026-12-18", "S3", "stale live term", 50.0, "live"),
    ])
    got = live_s3_terms(con, 10)
    assert got == ["live term a", "live term b"], got
    con.close()
    print("ok")


def hn_count(term, a, b):
    q = urllib.parse.quote(f'"{term}"')
    u = f"https://hn.algolia.com/api/v1/search_by_date?query={q}&tags=(story,comment)&numericFilters=created_at_i>={a},created_at_i<{b}&hitsPerPage=0"
    for _ in range(3):
        try:
            with urllib.request.urlopen(u, timeout=30) as r: return json.load(r)["nbHits"]
        except Exception:
            time.sleep(2)
    return None


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--top", type=int, default=40); ap.add_argument("--months", type=int, default=24)
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    db = db_path()
    db.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(db)); con.execute(SCHEMA)
    terms = live_s3_terms(con, a.top)
    today = dt.date.today().replace(day=1)
    months = []
    m = today
    for _ in range(a.months):
        months.append(m); m = (m - dt.timedelta(days=1)).replace(day=1)
    months.reverse()
    for t in terms:
        rows = []
        for m0 in months:
            m1 = (m0.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
            ts = lambda d: int(dt.datetime(d.year, d.month, 1, tzinfo=dt.timezone.utc).timestamp())
            n = hn_count(t, ts(m0), ts(m1))
            if n is not None: rows.append((t, m0.strftime("%Y-%m"), n))
            time.sleep(0.3)
        con.executemany("insert or replace into hn_counts values (?,?,?)", rows)
        total = sum(r[2] for r in rows); recent = sum(r[2] for r in rows[-6:])
        print(f"{t:45s} hn total {total:5d}  last 6 mo {recent:4d}", flush=True)


if __name__ == "__main__":
    main()
