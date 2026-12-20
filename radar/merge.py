"""Merge ideas for the monthly report: rising map topics in the middle distance band from the home field.

Ideas between any two selections now live in the server: POST /ideas in radar.serve
(stored and citation-checked there). This module only writes the
report's `merge_ideas` rows and exports the home-field seed.

Usage: python -m radar.merge [--home "metal kernel,gpu kernel,small language model"] [--n 8]
       python -m radar.merge --seed     # print the home-field seed paper ids as JSON (to save as a selection)

Home field = mean SPECTER2 vector of embedded papers whose title contains any
home phrase. Rising topics = medium level (1) map clusters ranked by growth.
For each topic inside the cosine-distance band [LO, HI] an LLM writes one merge
idea citing 3 papers. Distances are computed in 768-d, never from the 2-D map.
"""
import argparse, json, re, sys
import duckdb, numpy as np
from .harvest import fetch_vecs
from .llm import ask
from .paths import db_path

DEFAULT_HOME = "metal kernel,gpu kernel,cuda kernel,apple silicon,small language model,on-device language model,agent harness,coding agent"
SCHEMA = "create table if not exists merge_ideas (run_date date, cluster int, label text, dist double, growth double, idea text, model text);"
# The idea instructions, shared with radar.serve's POST /ideas (arch §5.6). {src} supplies the method, {dst} the problem.
IDEA_RULES = ("name the method from {src}, the problem in {dst} it could address, why the fit is plausible, "
              "and the first experiment to try. Plain language, no hype.")
CITE = re.compile(r"arXiv:(\d{4}\.\d{4,5})(?:v\d+)?")


def check_cites(text, shown):
    """(ok, cited_ids, reason): every cited arXiv ID must be in `shown`, and at least one must be cited."""
    cited = list(dict.fromkeys(CITE.findall(text or "")))
    if not cited:
        return False, cited, "cites no paper"
    out = [c for c in cited if c not in shown]
    if out:
        return False, cited, "cites " + ", ".join("arXiv:" + c for c in out) + " not in the shown set"
    return True, cited, None


def home_sql(home):
    return " or ".join("lower(p.title) like '%" + p.strip().lower().replace("'", "") + "%'" for p in home.split(","))


def topic_table(con, home, months):
    """Every medium-level topic with its 768-d distance to the home field and its growth. Returns (rows, lo, hi)."""
    hdf, H = fetch_vecs(con, f"select p.id, e.vec from papers p join embeddings e using(id) where {home_sql(home)}")
    if len(H) == 0: raise SystemExit("no home papers matched; change --home")
    h = H.mean(0); h /= np.linalg.norm(h)
    print(f"home field: {len(H)} seed papers", file=sys.stderr)
    df, V = fetch_vecs(con, """select tm.cluster, strftime(p.submitted,'%Y-%m') ym, e.vec
                               from topic_members tm join papers p using(id) join embeddings e using(id)
                               where tm.level=1 and tm.cluster >= 0""")
    yms = sorted(df.ym.unique())[:-1]  # drop the partial latest month
    recent, prior = list(yms[-months:]), list(yms[-2 * months:-months])
    vr = int(np.isin(df.ym.values, recent).sum())
    vp = int(np.isin(df.ym.values, prior).sum())
    vol = max(vr / max(vp, 1), 1e-9)
    rows = []
    for c, idx in df.groupby("cluster").indices.items():
        r = int(np.isin(df.ym.values[idx], recent).sum()); p = int(np.isin(df.ym.values[idx], prior).sum())
        cen = V[idx].mean(0)
        rows.append(dict(cluster=int(c), dist=1 - float(cen @ h / np.linalg.norm(cen)), growth=((r + 1) / (p + 1)) / vol, recent=r, prior=p))
    # Band = middle of the observed distances (25th–75th percentile), not a fixed number: SPECTER2 cosine
    # distances between CS topics sit in a narrow range, so a hand-set band could select all or none.
    lo, hi = np.percentile([x["dist"] for x in rows], [25, 75])
    return rows, float(lo), float(hi)


def top_papers(con, c, k=5):
    return con.execute("""select p.id, p.title, coalesce(s.tldr, left(p.abstract, 400)) from topic_members tm join papers p using(id)
                          left join s2_meta s using(id) where tm.level=1 and tm.cluster=? order by coalesce(s.citations,0) desc limit ?""", [int(c), k]).fetchall()


def selftest():
    shown = {"2501.00001", "2501.00002", "2501.00003"}
    assert check_cites("Combine arXiv:2501.00001v2 with arXiv:2501.00002.", shown) == (True, ["2501.00001", "2501.00002"], None)
    ok, cited, reason = check_cites("See arXiv:2501.00001 and arXiv:2405.99999.", shown)
    assert not ok and cited == ["2501.00001", "2405.99999"] and "2405.99999" in reason
    assert check_cites("no citations here", shown) == (False, [], "cites no paper")
    print("ok")


def main():
    ap = argparse.ArgumentParser(description="Report-only merge ideas. Ideas between selections now live in the server (POST /ideas in radar.serve); "
                                             "this module keeps the report's merge_ideas rows and the home-field seed export (--seed).")
    ap.add_argument("--home", default=DEFAULT_HOME); ap.add_argument("--n", type=int, default=8)
    ap.add_argument("--model", default="sonnet"); ap.add_argument("--months", type=int, default=5)
    ap.add_argument("--seed", action="store_true", help="print the home-field seed paper ids as JSON and exit (no LLM calls)")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    db = db_path()
    if a.seed:
        con = duckdb.connect(str(db), read_only=True)
        ids = [r[0] for r in con.execute(f"select p.id from papers p where {home_sql(a.home)} order by p.id").fetchall()]
        return print(json.dumps({"home": a.home, "ids": ids}))
    db.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(db)); con.execute(SCHEMA)
    rows, lo, hi = topic_table(con, a.home, a.months)
    labels = dict(con.execute("select cluster, label from topics where level=1").fetchall())
    print(f"distance band {lo:.3f}–{hi:.3f} (25th–75th percentile of {len(rows)} topics)", file=sys.stderr)
    band = sorted([x for x in rows if lo <= x["dist"] <= hi and x["recent"] >= 20], key=lambda x: -x["growth"] * np.log1p(x["recent"]))
    print(f"{len(band)} topics in band; writing {a.n} ideas", file=sys.stderr, flush=True)
    con.execute("delete from merge_ideas where run_date = current_date")
    written = 0
    for x in band[:a.n]:
        c, d, g, r, p = x["cluster"], x["dist"], x["growth"], x["recent"], x["prior"]
        shown_rows = top_papers(con, c)
        shown_ids = {i for i, _, _ in shown_rows}
        papers = "\n".join(f"- arXiv:{i} {t}. {s}" for i, t, s in shown_rows)
        prompt = f"""You help a researcher find ideas that merge two fields.
Home field (the researcher's own work): {a.home}.
Rising topic: "{labels.get(c, c)}" ({r} papers in the last {a.months} months, {p} in the {a.months} before).
Representative papers:
{papers}

Write ONE concrete merge idea in 4-6 sentences: {IDEA_RULES.format(src="the rising topic", dst="the home field")} Cite exactly 3 of the arXiv ids above inline as arXiv:ID. Output only the idea text."""
        idea = ask(prompt, model=a.model)
        ok, _, reason = check_cites(idea, shown_ids)
        if not ok:
            retry_prompt = (
                f"{prompt}\n\nYour previous draft failed citation verification ({reason}). "
                "Rewrite using ONLY arXiv IDs from the list above."
            )
            alt = ask(retry_prompt, model=a.model)
            ok2, _, reason2 = check_cites(alt, shown_ids)
            if ok2:
                idea, ok = alt, True
            else:
                print(f"skipping cluster {c} ({labels.get(c, c)}): citation check failed ({reason2})", file=sys.stderr)
                continue
        con.execute("insert into merge_ideas values (current_date,?,?,?,?,?,?)", [int(c), labels.get(c, str(c)), d, g, idea, a.model])
        written += 1
        print(f"\n## {labels.get(c, c)}  (dist {d:.2f}, growth x{g:.1f}, {r}/{p})\n{idea}", flush=True)
    print(f"done: {written} ideas in merge_ideas")


if __name__ == "__main__":
    main()
