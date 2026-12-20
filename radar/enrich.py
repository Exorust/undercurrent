"""Enrich papers from Semantic Scholar: SPECTER2 embedding, tldr, citations.

Usage: python -m radar.enrich [--limit N] [--months 18] [--max-attempts 5] [--retry-hours 24]
       python -m radar.enrich --refresh [--older-days 25] [--limit N]   (re-fetch citations + venue only)
       python -m radar.enrich --selftest
Set S2_API_KEY in the environment for higher rate limits (free key).
Resumable: requests papers with no row in s2_meta AND retries papers missing an embedding
whose last check is older than --retry-hours up to --max-attempts bounded retries.
"""
import argparse, json, os, sys, time, urllib.request
import duckdb, numpy as np, pyarrow as pa
from .paths import db_path

URL = "https://api.semanticscholar.org/graph/v1/paper/batch?fields=externalIds,citationCount,influentialCitationCount,tldr,embedding.specter_v2,publicationVenue,venue"
REFRESH_FIELDS = "externalIds,citationCount,influentialCitationCount,publicationVenue,venue"
MAX_EMB_ATTEMPTS = 5
RETRY_HOURS = 24
SCHEMA = """
create table if not exists s2_meta (
  id text primary key, s2_id text, citations int, influential int, tldr text, fetched_at timestamp default now());
alter table s2_meta add column if not exists s2_venue text;
alter table s2_meta add column if not exists emb_attempts int default 0;
alter table s2_meta add column if not exists emb_last_checked timestamp;
create table if not exists embeddings (id text primary key, vec float[768]);
"""


def venue_of(p):
    v = ((p.get("publicationVenue") or {}).get("name") or "").strip() or (p.get("venue") or "").strip()
    return v or None


def post(ids, tries=8, url=URL):
    body = json.dumps({"ids": [f"ARXIV:{i}" for i in ids]}).encode()
    hdr = {"Content-Type": "application/json", "User-Agent": "undercurrent/0.1"}
    if k := os.environ.get("S2_API_KEY"): hdr["x-api-key"] = k
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, body, hdr), timeout=120) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504):
                time.sleep(min(10 * (i + 1), 60)); continue
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            time.sleep(15)
    raise RuntimeError("s2 batch failed")


def refresh(con, older_days, limit):
    """Re-fetch citation counts + venue for papers whose s2_meta row is older than older_days. Keeps tldr/embeddings."""
    todo = [r[0] for r in con.execute(
        f"select m.id from s2_meta m left join papers p on p.id = m.id where "
        f"(m.s2_id is not null and m.fetched_at < now() - interval {int(older_days)} day) or "
        "(m.s2_id is null and p.submitted >= date_trunc('month', current_date) - interval 2 month) order by m.fetched_at, m.id"
        + (f" limit {int(limit)}" if limit else "")).fetchall()]
    print(f"{len(todo)} papers to refresh", file=sys.stderr)
    url = URL.split("?")[0] + "?fields=" + REFRESH_FIELDS
    refreshed = changed = with_venue = 0
    for i in range(0, len(todo), 500):
        batch = todo[i:i + 500]
        try:
            res = post(batch, url=url)
        except RuntimeError:  # S2 free pool kept refusing: leave these rows stale, the next run retries them
            print(f"{i + len(batch)}/{len(todo)} batch failed, skipped", file=sys.stderr, flush=True); time.sleep(60); continue
        rows = [(pid, p.get("citationCount"), p.get("influentialCitationCount"), venue_of(p), p.get("paperId")) for pid, p in zip(batch, res) if p]  # unknown to S2: leave row, retry next time
        if rows:
            rt = pa.table({"id": [r[0] for r in rows], "citations": pa.array([r[1] for r in rows], pa.int32()),
                           "influential": pa.array([r[2] for r in rows], pa.int32()), "s2_venue": [r[3] for r in rows], "s2_id": pa.array([r[4] for r in rows], pa.string())})
            con.register("rt", rt)
            changed += con.execute("select count(*) from s2_meta m join rt using (id) where m.citations is distinct from rt.citations "
                                   "or m.influential is distinct from rt.influential").fetchone()[0]
            con.execute("update s2_meta set s2_id = coalesce(rt.s2_id, s2_meta.s2_id), citations = rt.citations, influential = rt.influential, s2_venue = rt.s2_venue, fetched_at = now() "
                        "from rt where s2_meta.id = rt.id")
            con.unregister("rt")
            refreshed += len(rows); with_venue += sum(1 for r in rows if r[3])
        print(f"{i + len(batch)}/{len(todo)} refreshed so far {refreshed}", file=sys.stderr, flush=True)
        time.sleep(1.1 if os.environ.get("S2_API_KEY") else 3.5)
    print(f"refreshed {refreshed}, changed counts {changed}, with venue {with_venue}")


def pending_ids(con, months, limit=None, max_attempts=MAX_EMB_ATTEMPTS, retry_hours=RETRY_HOURS):
    """Return papers in the --months window that need initial enrichment or a bounded missing-embedding retry."""
    lim = f" limit {int(limit)}" if limit else ""
    return [r[0] for r in con.execute(
        f"select p.id from ("
        f"  select id from papers where submitted >= (select max(submitted) from papers) - interval {int(months)} month "
        f"  order by md5(id){lim}"
        f") p "
        f"left join s2_meta m on m.id = p.id "
        f"left join embeddings e on e.id = p.id "
        f"where m.id is null or ("
        f"  e.id is null and coalesce(m.emb_attempts, 0) < {int(max_attempts)} "
        f"  and (coalesce(m.emb_last_checked, m.fetched_at) is null "
        f"       or coalesce(m.emb_last_checked, m.fetched_at) < now() - interval {int(retry_hours)} hour)"
        f") "
        f"order by (m.id is not null), coalesce(m.emb_last_checked, m.fetched_at), p.id"
    ).fetchall()]


def write_batch(con, batch, res):
    """Persist one S2 batch into s2_meta and embeddings atomically inside a single transaction.

    Preserves existing non-null s2_meta fields on retry, increments emb_attempts only when an
    embedding is still absent, and rolls back both tables if either write fails.
    """
    meta, embs = [], []
    for pid, p in zip(batch, res):
        if not p:
            meta.append((pid, None, None, None, None, None, False))
            continue
        v = (p.get("embedding") or {}).get("vector")
        has_emb = bool(v and len(v) == 768)
        meta.append((
            pid,
            p.get("paperId"),
            p.get("citationCount"),
            p.get("influentialCitationCount"),
            (p.get("tldr") or {}).get("text"),
            venue_of(p),
            has_emb,
        ))
        if has_emb:
            embs.append((pid, v))
    mt = pa.table({
        "id": pa.array([m[0] for m in meta], pa.string()),
        "s2_id": pa.array([m[1] for m in meta], pa.string()),
        "citations": pa.array([m[2] for m in meta], pa.int32()),
        "influential": pa.array([m[3] for m in meta], pa.int32()),
        "tldr": pa.array([m[4] for m in meta], pa.string()),
        "s2_venue": pa.array([m[5] for m in meta], pa.string()),
        "has_emb": pa.array([m[6] for m in meta], pa.bool_()),
    })
    con.register("mt", mt)
    et_registered = False
    try:
        if embs:
            V = np.asarray([v for _, v in embs], dtype=np.float32)
            et = pa.table({
                "id": pa.array([i for i, _ in embs], pa.string()),
                "vec": pa.FixedSizeListArray.from_arrays(pa.array(V.ravel()), 768),
            })
            con.register("et", et)
            et_registered = True
        con.execute("begin")
        try:
            con.execute("""
                create or replace temp table _mt_merged as
                select
                    mt.id,
                    coalesce(mt.s2_id, old.s2_id) as s2_id,
                    coalesce(mt.citations, old.citations) as citations,
                    coalesce(mt.influential, old.influential) as influential,
                    coalesce(mt.tldr, old.tldr) as tldr,
                    now() as fetched_at,
                    coalesce(mt.s2_venue, old.s2_venue) as s2_venue,
                    case when mt.has_emb then coalesce(old.emb_attempts, 0)
                         else coalesce(old.emb_attempts, 0) + 1 end as emb_attempts,
                    now() as emb_last_checked
                from mt left join s2_meta old on old.id = mt.id
            """)
            con.execute("delete from s2_meta where id in (select id from _mt_merged)")
            con.execute("""
                insert into s2_meta (id, s2_id, citations, influential, tldr, fetched_at, s2_venue, emb_attempts, emb_last_checked)
                select id, s2_id, citations, influential, tldr, fetched_at, s2_venue, emb_attempts, emb_last_checked from _mt_merged
            """)
            if et_registered:
                con.execute("delete from embeddings where id in (select id from et)")
                con.execute("insert into embeddings select id, vec from et")
            con.execute("commit")
        except Exception:
            con.execute("rollback")
            raise
    finally:
        con.unregister("mt")
        if et_registered:
            con.unregister("et")
    return len(embs)


def selftest():
    import tempfile, pathlib
    p = pathlib.Path(tempfile.mkdtemp(prefix="enrich_")) / "test.duckdb"
    con = duckdb.connect(str(p))
    # Legacy schema without emb_attempts / emb_last_checked must migrate cleanly
    con.execute("create table papers (id text primary key, submitted date)")
    con.execute("create table s2_meta (id text primary key, s2_id text, citations int, influential int, tldr text, fetched_at timestamp default now())")
    con.executemany("insert into papers values (?, ?)", [
        ("2612.00001", "2026-12-01"),
        ("2612.00002", "2026-12-01"),
        ("2612.00003", "2026-12-01"),
    ])
    # Legacy missing-embedding row fetched 3 days ago
    con.execute("insert into s2_meta values ('2612.00001', null, null, null, null, now() - interval 3 day)")
    con.execute(SCHEMA)
    # 2612.00001 (legacy missing, >24h old) + 2612.00002 + 2612.00003 (brand new) all queued
    todo = pending_ids(con, months=2)
    assert set(todo) == {"2612.00001", "2612.00002", "2612.00003"} and todo[-1] == "2612.00001", todo

    # Batch 1: 2612.00001 recovers embedding, 2612.00002 returns None, 2612.00003 has s2_id but no vector yet
    vec = [0.1] * 768
    n_emb = write_batch(con, ["2612.00001", "2612.00002", "2612.00003"], [
        {"paperId": "S1", "citationCount": 2, "influentialCitationCount": 0, "tldr": {"text": "t1"}, "venue": "NeurIPS", "embedding": {"vector": vec}},
        None,
        {"paperId": "S3", "citationCount": 0, "influentialCitationCount": 0, "tldr": None, "venue": None, "embedding": None},
    ])
    assert n_emb == 1
    # Immediately after check (<24h), nothing is pending
    assert pending_ids(con, months=2) == []
    # Backdate emb_last_checked by 25h -> 00002 and 00003 become eligible again, 00001 (embedded) does not
    con.execute("update s2_meta set emb_last_checked = now() - interval 25 hour")
    assert set(pending_ids(con, months=2)) == {"2612.00002", "2612.00003"}
    # Exhaust 00002 retries at 5 attempts -> stops retrying; 00003 recovers vector and keeps its s2_id
    con.execute("update s2_meta set emb_attempts = 4 where id = '2612.00002'")
    write_batch(con, ["2612.00002", "2612.00003"], [
        None,
        {"paperId": "S3", "citationCount": 1, "influentialCitationCount": 0, "tldr": {"text": "t3"}, "venue": None, "embedding": {"vector": vec}},
    ])
    con.execute("update s2_meta set emb_last_checked = now() - interval 25 hour")
    assert pending_ids(con, months=2) == [], "exhausted 00002 and embedded 00003 must leave queue empty"
    assert con.execute("select emb_attempts from s2_meta where id='2612.00002'").fetchone()[0] == 5
    assert con.execute("select count(*) from embeddings").fetchone()[0] == 2

    # Refresh respects --limit cleanly
    con.execute("update s2_meta set fetched_at = now() - interval 10 day")
    real_post = globals()["post"]
    calls = []
    def fake_post(ids, tries=8, url=URL):
        calls.append(list(ids))
        return [{"paperId": f"S_{i}", "citationCount": 7, "influentialCitationCount": 1, "venue": "ICML"} for i in ids]
    globals()["post"] = fake_post
    try:
        refresh(con, older_days=6, limit=1)
    finally:
        globals()["post"] = real_post
    assert len(calls) == 1 and len(calls[0]) == 1, calls
    con.close()
    p.unlink()
    p.parent.rmdir()
    print("ok")


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--limit", type=int, default=None); ap.add_argument("--months", type=int, default=18)
    ap.add_argument("--refresh", action="store_true", help="refetch citations + venue for stale s2_meta rows")
    ap.add_argument("--older-days", type=int, default=25)
    ap.add_argument("--max-attempts", type=int, default=MAX_EMB_ATTEMPTS, help="max missing-embedding retry attempts")
    ap.add_argument("--retry-hours", type=int, default=RETRY_HOURS, help="min hours between missing-embedding retries")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    db = db_path()
    db.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(db)); con.execute(SCHEMA)
    if a.refresh:
        return refresh(con, a.older_days, a.limit)
    # --limit N = a fixed pseudo-random N-paper sample of the last --months months (ordered by md5 of the id, so a
    # larger N later extends the same set). Spread over time matters more than recency for the map's time slider and
    # for topic growth; without an API key S2 allows only ~1,500 papers/minute.
    todo = pending_ids(con, a.months, a.limit, a.max_attempts, a.retry_hours)
    print(f"{len(todo)} papers to enrich (new + eligible missing-embedding retries)", file=sys.stderr)
    got_emb = 0
    for i in range(0, len(todo), 500):
        batch = todo[i:i + 500]
        res = post(batch)
        got_emb += write_batch(con, batch, res)
        print(f"{i + len(batch)}/{len(todo)} embeddings so far {got_emb}", file=sys.stderr, flush=True)
        time.sleep(1.1 if os.environ.get("S2_API_KEY") else 3.5)
    n, e, miss_retry, miss_done = con.execute(
        f"select (select count(*) from papers), (select count(*) from embeddings), "
        f"(select count(*) from s2_meta m left join embeddings e on e.id = m.id where e.id is null and coalesce(m.emb_attempts, 0) < {int(a.max_attempts)}), "
        f"(select count(*) from s2_meta m left join embeddings e on e.id = m.id where e.id is null and coalesce(m.emb_attempts, 0) >= {int(a.max_attempts)})"
    ).fetchone()
    print(f"done: {e}/{n} papers have embeddings ({100 * e / max(n, 1):.1f}%; {miss_retry} pending retry, {miss_done} exhausted)")


if __name__ == "__main__":
    main()
