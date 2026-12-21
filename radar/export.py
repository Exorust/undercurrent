"""Static snapshot of the topic workbench for hosting with no server (https://undercurrent.sh).

Usage: python -m radar.export [--out site] [--ideas N] [--db data/radar.duckdb]
       python -m radar.export --selftest | --check DIR (F50 size budgets on a finished export)

Loads the same state as radar.serve (radar.duckdb read-only) and calls serve.py's own handlers, so every
JSON file equals what the live endpoint returns. serve.py's workbench, pid, lock and log paths are pointed
at a temp dir: the export never touches data/workbench.duckdb, data/serve.pid or data/run.lock and never
binds a port. Writes <out>.tmp, then swaps it into <out>. All paths in the site are relative.
Layout: index.html = radar/landing.html (front page), map/index.html = radar/app.html reading ../data/,
data/ = the JSON and binary files, preview.png carried over from the previous <out> when present.
"""
import argparse, gzip, json, math, pathlib, re, shutil, sys, tempfile, time
from collections import Counter
from datetime import datetime
import numpy as np
from . import paths, serve
from .serve import S, P, E

WINDOWS = {"3m": 3, "6m": 6, "12m": 12}
SHARD = 10000
DROP = ("summary", "abstract")
MIN_INST = 30            # institutions (and countries) with fewer map papers get no row file
MIN_CITE_LINK = 10       # a citation link needs at least this many cites to be listed
MAX_CITE_LINKS = 200
TOPIC_INDEX_MAX_GZ = 200 * 1024
RECENT56_MAX_GZ = 150 * 1024
JS_MODULE_MAX_GZ = 25 * 1024
MAX_EXPORT_FILES = 8000
REPO_ROOT = paths.REPO_ROOT
ROOT = paths.work_root()
FILTER_JS = pathlib.Path(__file__).with_name("filter.js")
LOOP_GRAPH_JS = pathlib.Path(__file__).with_name("loop_graph.js")
ALBUMS_JS = pathlib.Path(__file__).with_name("albums.js")
KIND_BIT = {"accepted": 1, "workshop": 2, "submitted": 4}


def dumps(obj):
    if isinstance(obj, dict) and "run_id" not in obj: obj = {**obj, "run_id": S.run_id}   # what send_json adds
    return json.dumps(obj, separators=(",", ":"), default=lambda o: o.item() if hasattr(o, "item") else str(o))


def slim(p, url=False):
    p = {k: v for k, v in p.items() if k not in DROP}
    if url: p["url"] = f"https://arxiv.org/abs/{p['id']}"
    return p


# ---------- pure helpers (checked by --selftest) ----------

def shard_of(row): return row // SHARD, row % SHARD


LANDING = pathlib.Path(__file__).with_name("landing.html")
DOCS_HTML = pathlib.Path(__file__).with_name("docs.html")
AUTORESEARCH_HTML = pathlib.Path(__file__).with_name("autoresearch.html")   # served at /autoresearch/; its images are radar/autoresearch-*.webp


def static_app(html):
    """app.html as served from site/map/: data lives one level up."""
    return html.replace("<head>", '<head>\n<script>window.UC_STATIC={base:"../data/"}</script>', 1)


def analytics(html, up=""):
    """Vercel Web Analytics tag. Relative src and endpoint; skipped on localhost previews so shot.cjs sees zero 404s."""
    tag = (f'<script>if(!/^(localhost|127\\.0\\.0\\.1)$/.test(location.hostname))'
           f'{{var s=document.createElement("script");s.defer=true;s.src="{up}_vercel/insights/script.js";'
           f's.dataset.endpoint="{up}_vercel/insights";document.head.appendChild(s);}}</script>\n')
    return html.replace("</head>", tag + "</head>", 1)


def cit_bytes(cit):
    """citations per row -> Uint16 LE bytes; null (-1 or None) -> 0, clamp at 65535."""
    a = np.asarray([-1 if c is None else c for c in cit], np.int64)
    return np.clip(a, 0, 65535).astype("<u2").tobytes()


def flag_bytes(n, kinds, codes, withdrawn):
    """Uint8 per row: bit0 accepted, bit1 workshop, bit2 submitted, bit3 has code_url, bit4 withdrawn.
    kinds/codes/withdrawn are dicts row -> value (rows not present get 0)."""
    a = np.zeros(n, np.uint8)
    for r, k in kinds.items(): a[r] |= KIND_BIT.get(k, 0)
    for r, c in codes.items():
        if c: a[r] |= 8
    for r, wd in withdrawn.items():
        if wd: a[r] |= 16
    return a.tobytes()


def citpct_bytes(n, pct):
    """Uint8 per row: cit_pct 0..100, 255 unknown. pct is a dict row -> value or None."""
    a = np.full(n, 255, np.uint8)
    for r, v in pct.items():
        if v is not None: a[r] = int(min(max(v, 0), 100))
    return a.tobytes()


def landing_points_bytes(buf, k=16000):
    """A small sample of points.bin for the front page's hover map: the bounding box (4 float32: x0 y0 x1 y1), then for k evenly
    spaced rows x as uint16, y as uint16 (0..65535 inside the box) and the fine topic as int16, each as one array."""
    n = int(np.frombuffer(buf, "<u4", 1, 8)[0])
    if not n: return bytes(16)
    xy = np.frombuffer(buf, "<f4", 2 * n, 32).reshape(n, 2); c = np.frombuffer(buf, "<i2", n, 32 + 10 * n)
    lo, hi = xy.min(0), xy.max(0); idx = np.linspace(0, n - 1, min(k, n)).astype(np.int64)
    q = np.round((xy[idx] - lo) / np.maximum(hi - lo, 1e-9) * 65535).astype("<u2")
    return np.array([lo[0], lo[1], hi[0], hi[1]], "<f4").tobytes() + q[:, 0].tobytes() + q[:, 1].tobytes() + c[idx].astype("<i2").tobytes()


def recent56_bytes(n, days_ago):
    """Uint8 per row: 0..55 days ago from as_of_date, 255 older/unknown."""
    if isinstance(days_ago, np.ndarray):
        a = np.asarray(days_ago, np.uint8)
        assert len(a) == n
        return a.tobytes()
    a = np.full(n, 255, np.uint8)
    for r, v in days_ago.items():
        if v is not None and 0 <= int(v) <= 55:
            a[int(r)] = int(v)
    return a.tobytes()


def id_map_prefix(arxiv_id):
    """Prefix shard key for an arXiv ID: first 4 digits (YYMM), or 'other' for non-numeric IDs."""
    s = str(arxiv_id or "")
    return s[:4] if len(s) >= 4 and s[:4].isdigit() else "other"


def build_id_map(ids, L0, L1, L2):
    """Prefix-sharded id -> [row, l0, l1, l2] mapping for O(1) static ID resolution."""
    shards = {}
    for r, aid in enumerate(ids):
        s = str(aid)
        shards.setdefault(id_map_prefix(s), {})[s] = [int(r), int(L0[r]), int(L1[r]), int(L2[r])]
    return shards


def _clean_tldr(text, max_len=220):
    if not text or max_len <= 0: return None
    s = re.sub(r"\s+", " ", str(text)).strip()
    if not s: return None
    return s if len(s) <= max_len else s[:max_len - 1].rstrip() + "…"


def build_topic_index(snapshot_id, as_of_date, windows, topics, max_gz_bytes=TOPIC_INDEX_MAX_GZ):
    """Build pre-joined evidence index (data/topic-index.json) guaranteed strictly <= max_gz_bytes gzipped."""
    steps = ((220, 6), (180, 6), (140, 6), (140, 5), (100, 5), (100, 4), (80, 3), (0, 3), (0, 2))
    raw = b""
    obj = None
    for tldr_len, max_ev in steps:
        trimmed = []
        for t in topics:
            ev = []
            for p in (t.get("evidence") or [])[:max_ev]:
                ev.append({
                    "id": p["id"],
                    "title": p.get("title"),
                    "tldr": _clean_tldr(p.get("tldr"), tldr_len),
                    "code_url": p.get("code_url"),
                    "venue": p.get("venue"),
                    "cit_pct": p.get("cit_pct"),
                    "date": p.get("date"),
                })
            trimmed.append({
                "id": int(t["id"]),
                "level": 1,
                "label": t["label"],
                "area": t.get("area"),
                "area_id": t.get("area_id"),
                "anchor_id": t.get("anchor_id"),
                "recent": int(t.get("recent", 0)),
                "prior": int(t.get("prior", 0)),
                "growth": t.get("growth"),
                "code_share": t.get("code_share"),
                "venue_share": t.get("venue_share"),
                "terms": list(t.get("terms") or [])[:10],
                "bridges": list(t.get("bridges") or [])[:5],
                "evidence": ev,
            })
        obj = {"snapshot_id": snapshot_id, "as_of_date": as_of_date, "windows": windows, "topics": trimmed}
        raw = json.dumps(obj, separators=(",", ":"), default=lambda o: o.item() if hasattr(o, "item") else str(o)).encode()
        if gz(raw) <= max_gz_bytes:
            return obj, raw
    return obj, raw


def build_changelog(prev_topics_obj, cur_topics_obj, cur_links_obj, lab1, lab2, anchor1, window_key, as_of_date, run_id):
    """Compare current level-1 topics against a previous export and surface accelerating topics and cross-area links."""
    prev_run = prev_topics_obj.get("run_id") if isinstance(prev_topics_obj, dict) else None
    prev_by_anchor, prev_by_label, prev_by_c = {}, {}, {}
    for pt in (prev_topics_obj.get("topics") or [] if isinstance(prev_topics_obj, dict) else []):
        if pt.get("anchor_id"): prev_by_anchor[pt["anchor_id"]] = pt
        if pt.get("label"): prev_by_label[pt["label"]] = pt
        if prev_run and prev_run == run_id and pt.get("c") is not None: prev_by_c[pt["c"]] = pt

    matched = 0
    accel = []
    arrivals = []
    for t in cur_topics_obj.get("topics") or []:
        prev = None
        if t.get("anchor_id") and t["anchor_id"] in prev_by_anchor: prev = prev_by_anchor[t["anchor_id"]]
        elif t.get("label") and t["label"] in prev_by_label: prev = prev_by_label[t["label"]]
        elif t.get("c") in prev_by_c: prev = prev_by_c[t["c"]]
        if prev is not None: matched += 1
        g_now = t.get("growth")
        g_prev = prev.get("growth") if prev is not None else None
        delta_g = (g_now - g_prev) if (g_now is not None and g_prev is not None) else None
        accel.append({
            "c": int(t["c"]),
            "label": t["label"],
            "anchor_id": t.get("anchor_id"),
            "recent": int(t.get("recent", 0)),
            "prior": int(t.get("prior", 0)),
            "growth": g_now,
            "prev_growth": g_prev,
            "delta_growth": delta_g,
            "is_new": bool(t.get("is_new")),
        })
        for a in t.get("arriving") or []:
            arrivals.append({
                "c": int(a["c"]),
                "label": a["label"],
                "anchor_id": a.get("anchor_id"),
                "parent_c": int(t["c"]),
                "parent_label": t["label"],
                "recent": int(a.get("recent", 0)),
                "growth": a.get("growth"),
                "is_new": bool(a.get("is_new")),
            })

    if matched > 0:
        accel.sort(key=lambda x: (
            not (x["is_new"] and x["prev_growth"] is None),
            -(x["delta_growth"] if x["delta_growth"] is not None else -1e9),
            -(x["growth"] if x["growth"] is not None else -1e9),
            -x["recent"],
        ))
    else:
        accel.sort(key=lambda x: (
            not x["is_new"],
            -(x["growth"] if x["growth"] is not None else -1e9),
            -x["recent"],
        ))
    arrivals.sort(key=lambda a: (not (a["is_new"] or a["growth"] is None), -(a["growth"] or 0), -a["recent"]))

    cross = []
    for b in (cur_links_obj.get("bridge_links") or [] if isinstance(cur_links_obj, dict) else []):
        a1, a2 = b.get("area1"), b.get("area2")
        if a1 is None or a2 is None or a1 == a2: continue
        c1, c2 = int(b["c1"]), int(b["c2"])
        cross.append({
            "c1": c1, "c2": c2,
            "label1": lab1[c1] if 0 <= c1 < len(lab1) else f"cluster {c1}",
            "label2": lab1[c2] if 0 <= c2 < len(lab1) else f"cluster {c2}",
            "anchor1": anchor1[c1] if 0 <= c1 < len(anchor1) else None,
            "anchor2": anchor1[c2] if 0 <= c2 < len(anchor1) else None,
            "area1": int(a1), "area2": int(a2),
            "area1_label": lab2[a1] if 0 <= a1 < len(lab2) else None,
            "area2_label": lab2[a2] if 0 <= a2 < len(lab2) else None,
            "n_bridge": int(b.get("n_bridge", 0)),
            "n_bridge_prior": int(b.get("n_bridge_prior", 0)),
            "growth": b.get("growth"),
            "status": b.get("status"),
        })
    order = {"new": 0, "ratio": 1, "low": 2}
    cross.sort(key=lambda x: (order.get(x["status"], 3), -(x["growth"] if x["status"] == "ratio" and x["growth"] is not None else x["n_bridge"])))

    return {
        "snapshot_id": run_id,
        "prev_snapshot_id": prev_run,
        "prev_as_of": prev_topics_obj.get("window", {}).get("as_of_date") or prev_topics_obj.get("window", {}).get("to") if isinstance(prev_topics_obj, dict) else None,
        "as_of_date": as_of_date,
        "window": window_key,
        "rising": accel[:10],
        "accelerating": accel[:10],
        "new_arrivals": arrivals[:10],
        "cross_area_shifts": cross[:10],
        "cross_area_links": cross[:10],
        "summary": {
            "n_topics": len(accel),
            "n_matched_prev": matched,
            "n_accelerating": sum(1 for x in accel if (x["delta_growth"] or 0) > 0 or x["is_new"]),
            "n_cross_area_links": len(cross),
        },
    }


def venue_index(venues):
    """Venue names most frequent first (ties alphabetical) -> (list, name -> idx)."""
    names = [v for v, _ in sorted(Counter(v for v in venues if v).items(), key=lambda x: (-x[1], x[0]))]
    return names, {v: i for i, v in enumerate(names)}


def rows_bin(rows):
    """Sorted unique rows -> Uint32 LE bytes."""
    return np.unique(np.asarray(list(rows), np.int64)).astype("<u4").tobytes()


def short_label(label):
    """landing.html short(): drop terms contained in another term, keep the first three."""
    t = label.split(", ")
    return ", ".join([a for a in t if not any(b != a and a in b for b in t)][:3])


def landing_rows(T, L, n=5):
    """The rows of the three front-page lists, same fields and order landing.html reads (level 1, 6m)."""
    name, arr = {}, []
    for t in T["topics"]:
        name[t["c"]] = t["label"]
        for a in t.get("arriving") or []: arr.append((a, t))
    grow = sorted([t for t in T["topics"] if t["recent"] >= 200 and t["growth"] is not None], key=lambda t: -t["growth"])[:n]
    per, seen, arrive = Counter(t["c"] for _, t in arr), set(), []
    for a, t in sorted(arr, key=lambda o: (not (o[0].get("is_new") or o[0]["growth"] is None), -(o[0]["growth"] or 0))):
        if t["c"] in seen: continue
        seen.add(t["c"]); arrive.append((a, t))
    rank = lambda b: 0 if b["status"] == "new" else 1
    bl = sorted([b for b in L["bridge_links"] if b["status"] == "new" or b["growth"] is not None],
                key=lambda b: (rank(b), -(b["growth"] or 0), -b["n_bridge"]))[:n]
    return {"window": T["window"], "arriving_total": len(arr),   # all arriving sub-topics, before dedupe and the top-n cut
            "growing": [{k: t.get(k) for k in ("c", "label", "growth", "recent", "prior")} for t in grow],
            "arriving": [{"t": {"c": t["c"], "label": t["label"]},
                          "a": {k: a.get(k) for k in ("c", "label", "growth", "recent", "is_new")},
                          "short": short_label(a["label"]), "n_arriving": per[t["c"]]} for a, t in arrive[:n]],
            "links": [{**{k: b.get(k) for k in ("c1", "c2", "status", "growth", "n_bridge", "n_bridge_prior")},
                       "name1": name.get(b["c1"]), "name2": name.get(b["c2"])} for b in bl]}


def gz(b): return len(gzip.compress(b, 6))


def check_dir(d):
    """F50 budget checks on a real export dir. Prints each number, returns True when all pass."""
    d, ok = pathlib.Path(d) / "data", True
    def line(name, val, limit, unit):
        nonlocal ok
        good = val <= limit; ok &= good
        print(f"{'ok  ' if good else 'FAIL'} {name:34s} {val:12,.0f} {unit:6s} (limit {limit:,})")
    pair = [d / "flags.bin", d / "citpct.bin"]
    if all(f.exists() for f in pair): line("flags.bin+citpct.bin gzip", sum(gz(f.read_bytes()) for f in pair) / 1024, 600, "KB")
    else: print("skip flags.bin+citpct.bin (absent)")
    f = d / "institutions.json"
    if f.exists(): line("institutions.json gzip", gz(f.read_bytes()) / 1024, 150, "KB")
    else: print("skip institutions.json (absent)")
    sizes = [(gz(f.read_bytes()), f.name) for f in sorted((d / "inst").glob("*.bin"))] if (d / "inst").is_dir() else []
    if sizes: s, nm = max(sizes); line(f"largest inst/*.bin gzip ({nm}, of {len(sizes)})", s / 1024, 64, "KB")
    else: print("skip inst/*.bin (absent)")
    r56 = d / "recent56.bin"
    if r56.exists(): line("recent56.bin gzip", gz(r56.read_bytes()) / 1024, RECENT56_MAX_GZ // 1024, "KB")
    else: print("skip recent56.bin (absent)")
    ti = d / "topic-index.json"
    if ti.exists(): line("topic-index.json gzip", gz(ti.read_bytes()) / 1024, TOPIC_INDEX_MAX_GZ // 1024, "KB")
    else: print("skip topic-index.json (absent)")
    map_dir = d.parent / "map"
    for js_name in ("loop_graph.js", "albums.js"):
        jf = map_dir / js_name
        if jf.exists(): line(f"map/{js_name} gzip", gz(jf.read_bytes()) / 1024, JS_MODULE_MAX_GZ // 1024, "KB")
        else: print(f"skip map/{js_name} (absent)")
    line("total files", sum(1 for f in pathlib.Path(d).parent.rglob("*") if f.is_file()), MAX_EXPORT_FILES, "files")
    return ok


def centroids(labels, V, k):
    """Mean (not normalised) vector of each cluster's rows, float32 (k, d); empty clusters are zeros."""
    out, n = np.zeros((k, V.shape[1]), np.float64), np.bincount(labels[labels >= 0], minlength=k)
    for i in range(0, len(V), 65536):   # ponytail: chunked add.at keeps the float64 temp small
        l = labels[i:i + 65536]; ok = l >= 0
        np.add.at(out, l[ok], V[i:i + 65536][ok])
    return (out / np.maximum(n, 1)[:, None]).astype("<f4"), n


def majority(child, parent, k):
    """Most common parent label (>= 0) per child cluster, -1 when none."""
    ok = (child >= 0) & (parent >= 0)
    kp = int(parent.max()) + 1 if ok.any() else 1
    m = np.bincount(child[ok] * kp + parent[ok], minlength=k * kp).reshape(k, kp)
    return np.where(m.sum(1) > 0, m.argmax(1), -1)


def swap(tmp, out):
    """tmp -> out atomically-ish: out -> out.old, tmp -> out, delete old."""
    tmp, out = pathlib.Path(tmp), pathlib.Path(out); old = out.with_name(out.name + ".old")
    shutil.rmtree(old, ignore_errors=True)
    if out.exists(): out.rename(old)
    tmp.rename(out)
    shutil.rmtree(old, ignore_errors=True)


def agent_assets(w):
    """Ship the read-only MCP function and discovery text inside the atomic export."""
    mcp = REPO_ROOT / "mcp"
    for f in sorted((mcp / "api").rglob("*")):
        if f.is_file(): w.put("api/" + f.relative_to(mcp / "api").as_posix(), f.read_bytes())
    w.put("package.json", (mcp / "package.json").read_bytes())
    n_papers = f"{S.n:,} " if getattr(S, "n", None) else ""
    w.put("llms.txt", f"""# undercurrent

A static map of {n_papers}arXiv CS papers with topic growth, arriving sub-topics,
and links supported by bridge papers. Growth adjusts for overall CS growth.
Windows W = 3m, 6m, 12m cover complete months; W = 28d covers the trailing 28 days vs prior 28 days (when available). Levels L = 0 sub-topic, 1 topic, 2 area.

Map: https://undercurrent.sh/map/
Project: https://undercurrent.sh/
Source: https://github.com/Exorust/undercurrent
MCP: https://undercurrent.sh/api/mcp/
Free, read-only Streamable HTTP; no authentication. Rate limits may apply.
Claude Code setup:
claude mcp add --transport http undercurrent https://undercurrent.sh/api/mcp/
Tools: list_topics, get_topic, arriving, links, compare, find_experiment_evidence, get_papers, novelty_check.
Prompt: ideas_between. Abstracts and novelty searches use the live arXiv API; find_experiment_evidence reads topic-index.json directly.

Data paths below are relative to https://undercurrent.sh/data/.
meta.json: object with n_points, months, levels, last_complete, as_of_date, ideas_count, and windows;
each window records date bounds, prior bounds and CS volume correction.
ideas.json: array of precomputed cross-topic merge idea packs (public, no authentication).
topic-index.json: pre-joined level-1 evidence index (<=200 KB gz) with terms, anchor_id, bridges, and up to 6 top papers (tldr, code_url, venue, cit_pct, date) per topic.
changelog.json: diff vs previous snapshot (top newly accelerating topics, new arrivals, top cross-area links).
recent56.bin: one byte per map row; 0..55 = days ago from as_of_date, 255 = older/unknown.
id-map/<YYMM>.json: prefix-sharded arXiv ID -> [row, l0, l1, l2] resolver ('other' for non-numeric IDs).
labels-L.json: {{level, clusters: [{{c, label, n, cx, cy, parent, parent_share, anchor_id}}]}}.
topics-L-W.json: {{window, level, topics: [{{c, label, anchor_id, n_total, recent, prior,
growth, is_new, arriving}}]}}; arriving entries include sub-topic shares, anchor_id, and growth.
links-L-W.json: {{window, level, rule, bridge_links, phrase_links}}; bridge entries
include c1, c2, area1, area2, n_bridge, strength, growth, status and prior counts.
link-index-L-W.json: array of "c1-c2" strings identifying exported pair files.
link/L-W-c1-c2.json: {{window, level, c1, c2, n_bridge, bridges, phrases}};
bridges contain row, id, title, month, cat, citations and arXiv URL.
topic/L-W-c.json: {{n, months, growth, top_cited, newest, terms, topics}};
months are counts aligned to meta.months, terms are distinctive terms, topics
include own_share and nbr_share. Paper lists cover the whole snapshot.
phrases-W.json: {{level, window, phrases}}, with rising phrase statistics.
phrase-rows.json: object mapping phrase strings to paper-row arrays.
papers/k.json: arrays [id, title, month, cat, citations]; k = floor(row/10000),
with position row % 10000 in each shard.
centroids-0.bin: little-endian Float32 matrix of level-0 means, n x 768.
counts-0.json: {{n, parent1, parent2}}, parallel arrays of counts and majority parents;
parent centroid means use counts as weights.
Newer files (present only when the source tables exist; every paper shard row has three
trailing fields [..., venue_idx|null, code_url|null, cit_pct|null]):
flags.bin: one byte per map row; bit0 accepted, bit1 workshop, bit2 submitted,
bit3 has code link, bit4 withdrawn (from the arXiv comment field).
citpct.bin: one byte per map row, rounded percent of same-month papers with strictly fewer citations, 255 unknown.
flags.bin and citpct.bin are always written (all 0 / all 255 when their source table is absent).
venues.json: array of venue names; venue_idx in the paper shards indexes it, most frequent first.
institutions.json: [[inst_id, name, country, n]] for institutions with 30 or more map papers, n descending.
inst/<inst_id>.bin: sorted little-endian Uint32 map rows of the papers with that institution.
country/<CC>.bin: same per country (30 or more papers); countries.json: [[CC, n]].
topic/L-W-c.json: also signals and signals_all ({{venue_share, code_share, cit_median_pct,
top10_share, top_insts, top_venues}}) for the window and for the whole snapshot.
topics-L-W.json rows: also venue_share, code_share, cit_median_pct.
links-L-W.json: bridge entries also n_cites; cite_links lists pairs linked by citations
({{c1, c2, n_cites, n_1to2, n_2to1}}) that are not bridge links.
link/L-W-c1-c2.json: also cites {{n_cites, n_1to2, n_2to1, top}}, top = up to 30 papers most cited across both orientations of the pair, with summed n.
meta.json: also extra {{comment_share, venue_share, code_share, inst_known_share, n_institutions, n_cite_refs}}.
landing.json: window bounds, arriving_total, and five rows per front-page list: growing, arriving, links.
Arriving growth null means new and sorts first; deep links pin the window to 3, 6, or 12 months.
""")
    w.put("robots.txt", "User-agent: *\nAllow: /\nSitemap: https://undercurrent.sh/sitemap.xml\n")
    lastmod = datetime.now().strftime("%Y-%m-%d")
    w.put("sitemap.xml", f"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>https://undercurrent.sh/</loc><lastmod>{lastmod}</lastmod><changefreq>daily</changefreq><priority>1.0</priority></url>
  <url><loc>https://undercurrent.sh/map/</loc><lastmod>{lastmod}</lastmod><changefreq>daily</changefreq><priority>0.9</priority></url>
  <url><loc>https://undercurrent.sh/docs/</loc><lastmod>{lastmod}</lastmod><changefreq>weekly</changefreq><priority>0.8</priority></url>
  <url><loc>https://undercurrent.sh/autoresearch/</loc><lastmod>{lastmod}</lastmod><changefreq>weekly</changefreq><priority>0.8</priority></url>
  <url><loc>https://undercurrent.sh/llms.txt</loc><lastmod>{lastmod}</lastmod><changefreq>weekly</changefreq><priority>0.6</priority></url>
</urlset>
""")


# ---------- export ----------

class Writer:
    def __init__(self, root): self.root, self.groups = pathlib.Path(root), {}

    def put(self, rel, data, group=None):
        f = self.root / rel; f.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, str): data = data.encode()
        f.write_bytes(data)
        g = self.groups.setdefault(group or rel, [0, 0]); g[0] += 1; g[1] += len(data)


def tcols(cur, t):
    try: return {r[0] for r in cur.execute(f"describe {t}").fetchall()}
    except Exception: return set()


def jl(s):
    try: return json.loads(s) if s else []
    except Exception: return []


class Extra:
    """Optional tables: whatever is missing leaves its attribute empty and its output skipped."""
    def __init__(self, cur):
        self.cur, self.n = cur, S.n
        have = {t: tcols(cur, t) for t in ("paper_comments", "paper_institutions", "institutions", "extra_meta",
                                           "paper_cites", "topic_signals", "topic_citelinks", "citelink_evidence")}
        self.have = {t: bool(c) for t, c in have.items()}
        self.venue_names, self.venue_of, self.code_of, self.pct = [], {}, {}, {}
        self.flags = self.citpct = None
        cc = have["paper_comments"]
        if cc:
            f = lambda c: f"c.{c}" if c in cc else "null"
            q = cur.execute(f"select pi.row, {f('kind')}, {f('venue')}, {f('code_url')}, {f('withdrawn')} "
                            "from point_index pi join paper_comments c using(id)").fetchall()
            self.venue_names, vidx = venue_index(v for _, _, v, _, _ in q)
            kinds, codes, wd = {}, {}, {}
            for r, k, v, c, w_ in q:
                if k: kinds[r] = k
                if c: codes[r], self.code_of[r] = True, c
                if w_: wd[r] = True
                if v: self.venue_of[r] = vidx[v]
            self.flags = flag_bytes(S.n, kinds, codes, wd)
        if have["paper_cites"]:
            self.pct = dict(cur.execute("select row, cit_pct from paper_cites").fetchall())
            self.citpct = citpct_bytes(S.n, self.pct)
        self.row_fields = bool(cc or have["paper_cites"])
        self.signals = {}
        if have["topic_signals"]:
            for lv, c, win, n, vs, cs, cm, t10, ti, tv in cur.execute(
                    "select level, cluster, win, n, venue_share, code_share, cit_median_pct, top10_share, top_insts, top_venues from topic_signals").fetchall():
                self.signals[(lv, c, win)] = {"venue_share": vs, "code_share": cs, "cit_median_pct": cm, "top10_share": t10,
                                              "top_insts": jl(ti), "top_venues": jl(tv)}
        self.meta = dict(cur.execute("select key, value from extra_meta").fetchall()) if have["extra_meta"] else {}

    def paper_tail(self, r):
        p = self.pct.get(r)
        return [self.venue_of.get(r), self.code_of.get(r), None if p is None else int(p)]

    def sig(self, lv, c, win): return self.signals.get((lv, c, win))

    def put_institutions(self, w):
        if not (self.have["paper_institutions"] and self.have["institutions"]): return
        cur = self.cur
        insts = cur.execute("select inst_id, coalesce(name, ''), coalesce(country, ''), n from institutions where n >= ? order by n desc, inst_id", [MIN_INST]).fetchall()
        w.put("data/institutions.json", dumps([[i, nm, cc, int(n)] for i, nm, cc, n in insts]))
        keep = {i for i, _, _, _ in insts}
        by, byc = {}, {}
        for i, row, cc in cur.execute("""select distinct a.inst_id, pi.row, i.country from paper_institutions a
                                         join point_index pi using(id) left join institutions i on i.inst_id = a.inst_id""").fetchall():
            if i in keep: by.setdefault(i, set()).add(row)
            if cc and re.fullmatch(r"[A-Za-z]{2}", cc): byc.setdefault(cc.upper(), set()).add(row)
        for i, rows in sorted(by.items()):
            if re.fullmatch(r"[A-Za-z0-9_-]+", i): w.put(f"data/inst/{i}.bin", rows_bin(rows), "inst/")
        cn = sorted(((cc, len(r)) for cc, r in byc.items() if len(r) >= MIN_INST), key=lambda x: (-x[1], x[0]))
        for cc, _ in cn: w.put(f"data/country/{cc}.bin", rows_bin(byc[cc]), "country/")
        w.put("data/countries.json", dumps([[cc, n] for cc, n in cn]))

    def extra_meta(self):
        if not self.meta: return None
        def num(k):
            try: return float(self.meta[k])
            except Exception: return None
        out = {k: num(k) for k in ("comment_share", "venue_share", "code_share", "inst_known_share")}
        out["n_institutions"] = num("n_institutions_30"); out["n_cite_refs"] = num("n_cite_refs")
        return out

    def cite_pairs(self, lv, rf, rt):
        """(c1, c2) with c1 < c2 -> (n_cites, n_1to2, n_2to1) summed over the window months; {} when absent."""
        if not self.have["topic_citelinks"]: return {}
        out = {}
        for c1, c2, n, a, b in self.cur.execute("select c1, c2, sum(n_cites), sum(n_1to2), sum(n_2to1) from topic_citelinks "
                                                "where level = ? and month between ? and ? group by 1, 2", [lv, rf, rt]).fetchall():
            if c1 == c2: continue
            if c1 > c2: c1, c2, a, b = c2, c1, b, a
            o = out.get((c1, c2), (0, 0, 0)); out[(c1, c2)] = (o[0] + int(n), o[1] + int(a or 0), o[2] + int(b or 0))
        return out

    def cite_top(self, lv, c1, c2, k=30):
        if not self.have["citelink_evidence"]: return []
        got = self.cur.execute("select cited_row, sum(n) from citelink_evidence where level = ? and ((c1 = ? and c2 = ?) or (c1 = ? and c2 = ?)) "
                               "group by 1 order by 2 desc, 1 limit ?", [lv, c1, c2, c2, c1, k]).fetchall()
        n = {int(r): int(x) for r, x in got}
        return [{**slim(p, url=True), "n": n[p["row"]]} for p in serve.papers(self.cur, list(n))]


def win_q(n): return {"from": serve.ym(S.E - n + 1), "to": serve.ym(S.E)}
def win_q_idx(n): return S.E - n + 1, S.E   # the same window as month indexes (rf, rt)


def previous_ideas(out):
    """Carry packs forward without evaluating JavaScript; migrate the old public JSON."""
    out = pathlib.Path(out)
    module = out / "api/_ideas-data.mjs"
    legacy = out / "data/ideas.json"
    if module.exists():
        text = module.read_text().strip()
        if not text.startswith("export default ") or not text.endswith(";"):
            raise ValueError("Invalid saved ideas module")
        packs = json.loads(text[len("export default "):-1])
    elif legacy.exists():
        packs = json.loads(legacy.read_text())
    else:
        packs = []
    if not isinstance(packs, list): raise ValueError("Saved ideas must be a list")
    return packs


def idea_assets(w, ideas):
    w.put("data/ideas.json", dumps(ideas))
    w.put("api/_ideas-data.mjs", "export default " + dumps(ideas) + ";\n")


def _load_prev_topics(out, window_key):
    out = pathlib.Path(out)
    for wk in ([window_key, "6m"] if window_key != "6m" else ["6m"]):
        p = out / "data" / f"topics-1-{wk}.json"
        if p.exists():
            try: return json.loads(p.read_text())
            except Exception: return None
    return None


def _select_topic_evidence(cur, X, c, k=6):
    """Select up to k top papers for level-1 topic c: prioritize code_url and recent high-signal papers."""
    rows = np.nonzero(S.L[1] == c)[0]
    if not len(rows): return []
    code_rows = np.array([r for r in rows if int(r) in X.code_of], np.int64)
    cand = []
    seen = set()
    def take(arr, limit_n):
        cnt = 0
        for r in arr:
            ri = int(r)
            if ri in seen: continue
            seen.add(ri); cand.append(ri); cnt += 1
            if cnt >= limit_n: break
    if len(code_rows):
        # Prioritize recent + well-cited papers with code_url
        code_order = code_rows[np.lexsort((-S.cit[code_rows], -S.month[code_rows]))]
        take(code_order, 8)
    # Also consider newest and top-cited overall
    take(serve.newest(rows, 10), 10)
    take(serve.by_cites(rows, 8), 8)
    if not cand: return []
    ids = [str(S.ids[r]) for r in cand]
    meta_rows = {
        i: (t, cr, tl) for i, t, cr, tl in cur.execute(
            """select p.id, p.title, p.created, s.tldr from papers p left join s2_meta s using(id)
               where p.id in (select unnest(?::varchar[]))""", [ids]
        ).fetchall()
    }
    scored = []
    for r in cand:
        aid = str(S.ids[r])
        title, created, tldr = meta_rows.get(aid, (None, None, None))
        has_code = 1 if r in X.code_of else 0
        has_tldr = 1 if (tldr and str(tldr).strip()) else 0
        cp = serve.citpct(r)
        v_idx = X.venue_of.get(r)
        venue = X.venue_names[v_idx] if v_idx is not None and v_idx < len(X.venue_names) else None
        dt = str(created)[:10] if created is not None else serve.ym(S.month[r])
        scored.append((has_code, has_tldr, int(S.month[r]), cp if cp is not None else -1, int(S.cit[r]), -r, {
            "id": aid,
            "title": title,
            "tldr": tldr,
            "code_url": X.code_of.get(r),
            "venue": venue,
            "cit_pct": cp,
            "date": dt,
        }))
    # Take up to 3 best code papers first, then fill remaining slots by recency/tldr/citations
    with_code = sorted([x for x in scored if x[0] == 1], key=lambda x: (x[1], x[2], x[3], x[4], x[5]), reverse=True)
    without_code = sorted([x for x in scored if x[0] == 0], key=lambda x: (x[1], x[2], x[3], x[4], x[5]), reverse=True)
    picked = with_code[:min(4, k)]
    rem = k - len(picked)
    if rem > 0:
        picked += without_code[:rem]
    if len(picked) < k and len(with_code) > 4:
        picked += with_code[4:4 + (k - len(picked))]
    return [x[6] for x in picked[:k]]


def export(out, n_ideas):
    t0 = time.time()
    scratch = pathlib.Path(tempfile.mkdtemp(prefix="radar-export-"))
    P.update(wb=scratch / "wb.duckdb", pid=scratch / "serve.pid", lock=scratch / "run.lock", log=scratch / "serve.log")
    serve.load(); S.stale, S.started = None, datetime.now().isoformat(timespec="seconds")
    print(f"loaded run {S.run_id}, {S.n:,} points in {S.load_s:.0f} s", flush=True)
    tmp = pathlib.Path(str(out) + ".tmp"); shutil.rmtree(tmp, ignore_errors=True)
    w, cur, gen = Writer(tmp), S.con.cursor(), datetime.now().isoformat(timespec="seconds")
    call = lambda fn, q=None, body=None: fn(None, q or {}, body, cur)

    X = Extra(cur)
    print("extra tables: " + (", ".join(t for t, h in X.have.items() if h) or "none"), flush=True)
    html = P["app"].read_text()
    assert "<head>" in html, "radar/app.html has no <head>"
    w.put("index.html", analytics(LANDING.read_text()).encode())
    if DOCS_HTML.exists():
        w.put("docs/index.html", analytics(DOCS_HTML.read_text(), "../").encode())
    if AUTORESEARCH_HTML.exists():
        w.put("autoresearch/index.html", analytics(AUTORESEARCH_HTML.read_text(), "../").encode())
        for f in sorted(AUTORESEARCH_HTML.parent.glob("autoresearch-*.*")):
            w.put(f"autoresearch/{f.name}", f.read_bytes())
    for f in ("favicon.svg", "favicon-32.png", "apple-touch-icon.png"):   # real files: data-URI icons do not reach bookmarks or history
        w.put(f, LANDING.with_name(f).read_bytes())
    w.put("map/index.html", analytics(static_app(html), "../"))
    if (pathlib.Path(out) / "preview.png").exists():   # written by the weekly job; keep it until the next one
        w.put("preview.png", (pathlib.Path(out) / "preview.png").read_bytes())
    win_specs = [(k, win_q(n), n) for k, n in WINDOWS.items()]
    if S.daily is not None:
        win_specs.append(("28d", {"win": "28d"}, None))
    wins = {wk: serve.window(q)["obj"] for wk, q, _ in win_specs}
    meta = {**call(serve.h_meta), "static": True, "generated": gen, "windows": wins}
    if X.meta: meta["extra"] = X.extra_meta()
    w.put("data/points.bin", P["points"].read_bytes())
    w.put("data/landing-points.bin", landing_points_bytes(P["points"].read_bytes()))
    D = "data/"
    if FILTER_JS.exists(): w.put("map/filter.js", FILTER_JS.read_bytes())
    if LOOP_GRAPH_JS.exists(): w.put("map/loop_graph.js", LOOP_GRAPH_JS.read_bytes())
    if ALBUMS_JS.exists(): w.put("map/albums.js", ALBUMS_JS.read_bytes())
    if S.n:   # always write flags/citpct/recent56 (defaults when a source table is absent): the page's filters need them
        w.put(f"{D}flags.bin", X.flags if X.flags is not None else flag_bytes(S.n, {}, {}, {}))
        w.put(f"{D}citpct.bin", X.citpct if X.citpct is not None else citpct_bytes(S.n, {}))
        w.put(f"{D}recent56.bin", recent56_bytes(S.n, S.recent56))
    if X.have["paper_comments"]: w.put(f"{D}venues.json", dumps(X.venue_names))
    X.put_institutions(w)
    for prefix, mapping in sorted(build_id_map(S.ids, S.L[0], S.L[1], S.L[2]).items()):
        w.put(f"{D}id-map/{prefix}.json", json.dumps(mapping, separators=(",", ":")), "id-map/")
    landing_in = {}
    topics_1_by_win, links_1_by_win = {}, {}
    for lv in range(3): w.put(f"{D}labels-{lv}.json", dumps(call(serve.h_labels, {"level": lv})), "labels-*.json")

    link_keys = {}
    for wk, q, n_mon in win_specs:
        w.put(f"{D}phrases-{wk}.json", dumps(call(serve.h_phrases, {"level": 1, **q})), "phrases-*.json")
        for lv in range(3):
            T = call(serve.h_topics, {"level": lv, **q})
            if n_mon is not None:
                for t in T["topics"]:
                    sg = X.sig(lv, t["c"], n_mon)
                    if sg: t.update({k: sg[k] for k in ("venue_share", "code_share", "cit_median_pct")})
            w.put(f"{D}topics-{lv}-{wk}.json", dumps(T), "topics-*.json")
            try: L = call(serve.h_links, {"level": lv, **q})
            except E as e: print(f"warning: links level {lv}: {e.msg}; skipped"); continue
            bl = L["bridge_links"]
            w.put(f"{D}links-{lv}-{wk}.json", dumps(L), "links-*.json")
            if lv == 1:
                topics_1_by_win[wk] = T
                links_1_by_win[wk] = L
            if (lv, wk) == (1, "6m"): landing_in = {"T": T, "L": L}
            top = sorted(bl, key=lambda x: -(x["strength"] if x["strength"] is not None else -1))[:40]
            pairs = {(x["c1"], x["c2"]) for x in top} | ({(x["c1"], x["c2"]) for x in bl if x["n_bridge"] >= 10} if lv == 1 else set())
            strength = {(x["c1"], x["c2"]): x["strength"] or 0 for x in bl}
            for c1, c2 in sorted(pairs):
                r = call(serve.h_link, {"level": lv, "c1": c1, "c2": c2, **q})
                r["bridges"] = [slim(p, url=True) for p in r["bridges"]]
                r["cites"]["top"] = [slim(p, url=True) for p in r["cites"]["top"]]
                w.put(f"{D}link/{lv}-{wk}-{c1}-{c2}.json", dumps(r), "link/")
            keys = sorted(f"{a}-{b}" for a, b in pairs)
            w.put(f"{D}link-index-{lv}-{wk}.json", dumps(keys), "link-index-*.json")
            link_keys[(lv, wk)] = sorted(pairs, key=lambda p: -strength[p])
        print(f"  window {wk} topics/links done ({time.time() - t0:.0f} s)", flush=True)

    win_objs = {wk: serve.window(q) for wk, q, _ in win_specs}
    l1_terms = {}
    for lv in range(3):
        for c in range(S.k[lv]):
            try: base = call(serve.h_select, body={"topic": {"level": lv, "c": c}, **win_q(6)})
            except E as e: print(f"warning: topic {lv}/{c}: {e.msg}; skipped"); continue
            with serve.CACHE_LOCK: serve.CACHE.pop(base["sel_id"], None)
            base["sel_id"] = f"topic-{lv}-{c}"
            for k in ("top_cited", "newest"): base[k] = [slim(p) for p in base[k]]
            if lv == 1:
                l1_terms[c] = [t["term"] for t in (base.get("terms") or [])[:10]]
            rows_c = np.nonzero(S.L[lv] == c)[0]
            mon_c = np.bincount(S.month[rows_c], minlength=S.nm)
            for wk, _, n_mon in win_specs:
                wo = win_objs[wk]
                if wo.get("mode") == "28d":
                    d = S.recent56[rows_c]; wd = wo["window_days"]
                    g = serve.gstats((d < wd).sum(), ((d >= wd) & (d < 2 * wd)).sum(), wo)
                else:
                    g = serve.gstats(mon_c[wo["rf"]:wo["rt"] + 1].sum(), mon_c[wo["pf"]:wo["pt"] + 1].sum(), wo)
                if len(rows_c) < 20: g["growth"] = None
                r = {**base, "growth": {**g, "window": wo["obj"]}}
                if X.signals:
                    r["signals"] = X.sig(lv, c, n_mon) if n_mon is not None else None
                    r["signals_all"] = X.sig(lv, c, 0)
                else:
                    r["signals"] = serve.topic_sigs(lv, c, wo)["signals"]
                    r["signals_all"] = serve.topic_sigs(lv, c, wo)["signals_all"]
                w.put(f"{D}topic/{lv}-{wk}-{c}.json", dumps(r), "topic/")
        print(f"  topic level {lv} done ({time.time() - t0:.0f} s)", flush=True)

    # Pre-joined evidence index (data/topic-index.json, strictly <= 200 KB gz)
    if "6m" in topics_1_by_win:
        t1_6m = {t["c"]: t for t in topics_1_by_win["6m"]["topics"]}
        l1_br = {}
        for b in (links_1_by_win.get("6m") or {}).get("bridge_links") or []:
            c1, c2 = int(b["c1"]), int(b["c2"])
            score = b.get("strength") or 0.0
            l1_br.setdefault(c1, []).append((score, c2))
            l1_br.setdefault(c2, []).append((score, c1))
        idx_topics = []
        for c in range(S.k[1]):
            t = t1_6m.get(c)
            if not t: continue
            a_id = serve.area_of(1, c)
            area_label = S.lab[2][a_id] if a_id is not None and 0 <= a_id < len(S.lab[2]) else None
            nbrs = [cid for _, cid in sorted(l1_br.get(c, []), reverse=True)[:5]]
            idx_topics.append({
                "id": c,
                "label": t["label"],
                "area": area_label,
                "area_id": a_id,
                "anchor_id": t.get("anchor_id"),
                "recent": t.get("recent", 0),
                "prior": t.get("prior", 0),
                "growth": t.get("growth"),
                "code_share": t.get("code_share"),
                "venue_share": t.get("venue_share"),
                "terms": l1_terms.get(c, []),
                "bridges": nbrs,
                "evidence": _select_topic_evidence(cur, X, c, k=6),
            })
        _, ti_bytes = build_topic_index(S.run_id, S.as_of_date, wins, idx_topics, max_gz_bytes=TOPIC_INDEX_MAX_GZ)
        w.put(f"{D}topic-index.json", ti_bytes)

    # Changelog vs previous snapshot (prefers 28d when available, else 6m)
    cl_wk = "28d" if "28d" in topics_1_by_win else ("6m" if "6m" in topics_1_by_win else None)
    if cl_wk:
        prev_t = _load_prev_topics(out, cl_wk)
        changelog = build_changelog(prev_t, topics_1_by_win[cl_wk], links_1_by_win.get(cl_wk),
                                    S.lab[1], S.lab[2], S.anchor[1], cl_wk, S.as_of_date, S.run_id)
        w.put(f"{D}changelog.json", dumps(changelog))

    pr = {}
    for ph, row in cur.execute("""select pp.phrase, pp.row from phrase_papers pp join point_index pi using(row)
                                  where pp.phrase in (select unnest(?::varchar[])) order by 1, 2""", [S.rising]).fetchall():
        pr.setdefault(ph, []).append(int(row))
    w.put(f"{D}phrase-rows.json", dumps({ph: pr.get(ph, []) for ph in S.rising}))

    titles = dict(cur.execute("select p.id, p.title from point_index pi join papers p using(id)").fetchall())
    for k in range((S.n + SHARD - 1) // SHARD):
        rows = range(k * SHARD, min((k + 1) * SHARD, S.n))
        w.put(f"{D}papers/{k}.json", dumps([[str(S.ids[r]), titles.get(str(S.ids[r])), serve.ym(S.month[r]), serve.catname(S.cat[r]),
                                              int(S.cit[r]) if S.cit[r] >= 0 else None] + (X.paper_tail(r) if X.row_fields else [])
                                             for r in rows]), "papers/")
        if k == 0: gz0 = len(gzip.compress((tmp / D / "papers/0.json").read_bytes(), 6)) / (tmp / D / "papers/0.json").stat().st_size
    del titles
    w.put(f"{D}citations.bin", cit_bytes(S.cit))
    C, n0 = centroids(S.L[0], S.V, S.k[0])
    w.put(f"{D}centroids-0.bin", C.tobytes())
    w.put(f"{D}counts-0.json", dumps({"n": n0.tolist(), "parent1": majority(S.L[0], S.L[1], S.k[0]).tolist(),
                                      "parent2": majority(S.L[0], S.L[2], S.k[0]).tolist()}))

    ideas = previous_ideas(out) if n_ideas == 0 else []
    if n_ideas > 0:
        serve.open_wb(); q = win_q(6)
        for c1, c2 in link_keys.get((1, "6m"), [])[:n_ideas]:
            try:
                a = call(serve.h_select, body={"topic": {"level": 1, "c": c1}, **q})["sel_id"]
                b = call(serve.h_select, body={"topic": {"level": 1, "c": c2}, **q})["sel_id"]
                r = call(serve.h_ideas_post, body={"a": a, "b": b, **q})
            except Exception as e:
                print(f"warning: ideas {c1}-{c2} skipped: {getattr(e, 'msg', None) or type(e).__name__}", flush=True); continue
            ideas.append({"level": 1, "window": "6m", "c1": c1, "c2": c2, "a_name": serve.lookup(a)["name"], "b_name": serve.lookup(b)["name"],
                          "created": r["created"], "model": r["model"], "shown": [slim(p) for p in r["shown"]],
                          "ideas": [{k: x[k] for k in ("title", "text", "cited", "status")} for x in r["ideas"]]})
            print(f"  ideas {c1}-{c2}: {len(r['ideas'])} kept, {r['dropped']} dropped", flush=True)
        S.wb.close()
    if landing_in: w.put(f"{D}landing.json", dumps(landing_rows(landing_in["T"], landing_in["L"])))
    agent_assets(w)
    idea_assets(w, ideas)
    meta["ideas_count"] = len(ideas)
    w.put(f"{D}meta.json", dumps(meta))
    nf, nb = sum(g[0] for g in w.groups.values()), sum(g[1] for g in w.groups.values())
    w.put(f"{D}manifest.json", dumps({"files": nf + 1, "bytes": nb, "generated": gen, "run_id": S.run_id}))
    cur.close(); S.con.close()
    # keep site/ linked to the Vercel project "undercurrent"; without this `vercel deploy site` creates a new project
    (tmp / ".vercel").mkdir(exist_ok=True)
    shutil.copy(REPO_ROOT / "tools" / "vercel-project.json", tmp / ".vercel" / "project.json")
    swap(tmp, out); shutil.rmtree(scratch, ignore_errors=True)

    for g, (cnt, b) in sorted(w.groups.items()):
        extra = f"  (gzip est. {b * gz0 / 1e6:.1f} MB at {gz0:.2f})" if g == "papers/" else ""
        print(f"{g:24s} {cnt:6d} files {b / 1e6:9.2f} MB{extra}")
    print(f"total {nf + 1} files, {(nb + w.groups[D + 'manifest.json'][1]) / 1e6:.1f} MB uncompressed -> {out}  ({time.time() - t0:.0f} s)")


def selftest():
    assert shard_of(0) == (0, 0) and shard_of(9999) == (0, 9999) and shard_of(10000) == (1, 0) and shard_of(459248) == (45, 9248)
    b = cit_bytes([None, -1, 5, 70000, 65535])
    assert np.frombuffer(b, "<u2").tolist() == [0, 0, 5, 65535, 65535] and len(b) == 10
    V = np.arange(5 * 768, dtype=np.float32).reshape(5, 768); lab = np.array([0, 0, 2, -1, 2])
    C, n = centroids(lab, V, 3)
    assert C.shape == (3, 768) and C.dtype == np.dtype("<f4") and n.tolist() == [2, 0, 2]
    assert np.allclose(C[0], V[:2].mean(0)) and not C[1].any() and np.allclose(C[2], V[[2, 4]].mean(0))
    assert len(C.tobytes()) == 3 * 768 * 4
    assert majority(np.array([0, 0, 0, 1, -1]), np.array([2, 2, 1, -1, 0]), 3).tolist() == [2, -1, -1]
    assert static_app("<html><head><title>x</title><head>") == '<html><head>\n<script>window.UC_STATIC={base:"../data/"}</script><title>x</title><head>'
    a_out = analytics("<head></head>", "../")
    assert "../_vercel/insights/script.js" in a_out and "localhost|127" in a_out and a_out.endswith("</head>")
    lp = LANDING.read_text()
    assert "</head>" in lp and "</head>" in pathlib.Path(__file__).with_name("app.html").read_text()
    assert LANDING.exists() and 'href="map/"' in lp and "fetch('data/'" in lp and re.search(r'<meta property="og:image" content="[^"]*preview\.png"', lp)
    assert not any(s in lp for s in ('href="/', 'src="/', "'/data", '"/data')), "landing.html must use relative URLs only"
    ar = AUTORESEARCH_HTML.read_text()
    assert "</head>" in ar and 'href="../map/?loop=' in ar and 'href="autoresearch/"' in lp, "autoresearch.html must link the demo runs and be linked from the front page"
    assert not any(s in ar for s in ('href="/', 'src="/', "'/data", '"/data')), "autoresearch.html must use relative URLs only"
    ar_imgs = re.findall(r'<img src="([^"]+)"', ar)
    assert ar_imgs and all(AUTORESEARCH_HTML.with_name(i).exists() and i.startswith("autoresearch-") for i in ar_imgs), "autoresearch.html images must be radar/autoresearch-*.webp files"
    assert all(f"?loop={sid}" in ar for sid in re.findall(r"id: '([a-z0-9-]+)',\n\s+label: '[^']*demo", LOOP_GRAPH_JS.read_text())), "autoresearch.html must link every built-in demo run"
    assert flag_bytes(6, {0: "accepted", 1: "workshop", 2: "submitted", 3: "other"}, {0: True, 4: True}, {5: True}) == bytes([9, 2, 4, 0, 8, 16])
    assert citpct_bytes(4, {0: 0, 1: 100, 2: None}) == bytes([0, 100, 255, 255])
    assert venue_index(["b", "a", "b", None, "c", "a", "b"]) == (["b", "a", "c"], {"b": 0, "a": 1, "c": 2})
    assert np.frombuffer(rows_bin({5, 1, 3}), "<u4").tolist() == [1, 3, 5]
    assert short_label("agents, llm agents, tools, code, math") == "llm agents, tools, code"
    T = {"window": {}, "topics": [{"c": c, "label": f"t{c}", "growth": 1.0 + c, "recent": 300, "prior": 5,
                                   "arriving": [{"c": 100 + c, "label": f"s{c}", "growth": c, "recent": 50, "is_new": False}] * 2} for c in range(8)]}
    L = {"bridge_links": [{"c1": i, "c2": i + 1, "status": "ratio", "growth": i, "n_bridge": 10, "n_bridge_prior": 2} for i in range(1, 9)]
         + [{"c1": 0, "c2": 9, "status": "new", "growth": None, "n_bridge": 12, "n_bridge_prior": 0}]}
    lr = landing_rows(T, L)
    assert [x["c"] for x in lr["growing"]] == [7, 6, 5, 4, 3] and [x["t"]["c"] for x in lr["arriving"]] == [7, 6, 5, 4, 3]
    assert lr["arriving"][0]["a"]["c"] == 107 and lr["arriving"][0]["a"]["is_new"] is False
    T["topics"][0]["arriving"] = [{"c": 99, "label": "new", "growth": None, "is_new": True, "recent": 50}] * 2
    lr2 = landing_rows(T, L)
    assert lr2["arriving"][0]["t"]["c"] == 0 and lr2["arriving"][0]["a"]["c"] == 99 and lr2["arriving"][0]["a"]["is_new"] is True
    assert lr["arriving_total"] == 16, "arriving_total counts before dedupe and truncation"
    assert lr["arriving"][0]["n_arriving"] == 2 and lr["links"][0]["status"] == "new" and len(lr["links"]) == 5 and len(json.dumps(lr)) < 10240
    d = pathlib.Path(tempfile.mkdtemp(prefix="radar-export-selftest-")); out = d / "site"
    out.mkdir(); (out / "old.txt").write_text("old")
    tmp = d / "site.tmp"; tmp.mkdir(); (tmp / "new.txt").write_text("new")
    assert previous_ideas(out) == []
    (out / "data").mkdir()
    packs = [{"ideas": [{"text": "public fixture"}]}]
    (out / "data/ideas.json").write_text(json.dumps(packs))
    assert previous_ideas(out) == packs
    idea_assets(Writer(out), [])
    assert previous_ideas(out) == []
    idea_assets(Writer(out), packs)
    agent_assets(Writer(tmp))
    idea_assets(Writer(tmp), previous_ideas(out))
    swap(tmp, out)
    assert previous_ideas(out) == packs and (out / "api/ideas.js").is_file() and (out / "api/_ideas-data.mjs").is_file()
    assert (out / "data/ideas.json").is_file() and json.loads((out / "data/ideas.json").read_text()) == packs
    llms = (out / "llms.txt").read_text()
    assert "https://undercurrent.sh/api/mcp/" in llms and "charoori.com" not in llms and "ideas.json" in llms
    assert (out / "api/mcp.js").is_file() and (out / "llms.txt").is_file()
    assert "/autoresearch/</loc>" in (out / "sitemap.xml").read_text()
    assert (out / "package.json").is_file() and not (out / "node_modules").exists()
    assert (out / "new.txt").read_text() == "new" and not (out / "old.txt").exists() and not tmp.exists() and not (d / "site.old").exists()
    tmp.mkdir(); (tmp / "x").write_text("x"); shutil.rmtree(out); swap(tmp, out)   # first export: no old site
    assert (out / "x").exists()
    # Phase 2 pure helper assertions
    assert recent56_bytes(5, {0: 0, 1: 27, 2: 55, 3: 56, 4: None}) == bytes([0, 27, 55, 255, 255])
    fake = bytes(8) + np.array([3], "<u4").tobytes() + bytes(20) + np.array([0, 0, 1, 2, 2, 4], "<f4").tobytes() + bytes(6) + np.array([5, 6, 7], "<i2").tobytes()
    lp_s = landing_points_bytes(fake)
    assert len(lp_s) == 16 + 6 * 3 and np.frombuffer(lp_s, "<u2", 3, 16).tolist() == [0, 32768, 65535] and np.frombuffer(lp_s, "<i2", 3, 28).tolist() == [5, 6, 7]
    assert id_map_prefix("2511.12345") == "2511" and id_map_prefix("cs/0101001") == "other"
    im = build_id_map(["2511.00001", "2512.00002", "hep-th/9901001"], [0, 1, 2], [0, 0, 1], [0, 0, 0])
    assert set(im) == {"2511", "2512", "other"} and im["2511"]["2511.00001"] == [0, 0, 0, 0] and im["other"]["hep-th/9901001"] == [2, 2, 1, 0]
    # Verify build_topic_index enforces <= 200 KB gz budget even on inflated input
    big_topics = [{
        "id": i, "label": f"Topic {i} with long label", "area": "Area A", "area_id": 0, "anchor_id": f"2511.{i:05d}",
        "recent": 100, "prior": 50, "growth": 1.5, "code_share": 0.1, "venue_share": 0.4, "terms": [f"term_{i}_{j}" for j in range(10)],
        "bridges": [(i + 1) % 20],
        "evidence": [{"id": f"2511.{i * 10 + j:05d}", "title": f"Paper {i}-{j} " + ("x" * 60),
                      "tldr": f"Summary {i}-{j} " + ("abcde " * 60), "code_url": f"https://github.com/org/repo-{i}-{j}",
                      "venue": "NeurIPS", "cit_pct": 85, "date": "2026-11-05"} for j in range(6)],
    } for i in range(15)]
    ti_obj, ti_raw = build_topic_index("snap1", "2026-11-05", {}, big_topics, max_gz_bytes=4096)
    assert gz(ti_raw) <= 4096 and ti_obj["snapshot_id"] == "snap1"
    # End-to-end export on tiny fixture DB: first without daily tables (graceful degradation), then with daily_meta + tldr + code_url
    import duckdb
    old_P = dict(P)
    fx_dir = d / "fx"; fx_dir.mkdir()
    fx_db = fx_dir / "fx.duckdb"; fx_pts = fx_dir / "points.bin"; fx_out = fx_dir / "site"
    serve.make_fixture(fx_db); fx_pts.write_bytes(b"FRPT" + bytes(28))
    try:
        P["db"] = fx_db; P["points"] = fx_pts
        export(fx_out, 0)
        m_nodaily = json.loads((fx_out / "data/meta.json").read_text())
        assert "28d" not in m_nodaily["windows"] and m_nodaily["as_of_date"] is None
        assert (fx_out / "data/recent56.bin").read_bytes() == bytes([255]) * 90
        assert (fx_out / "data/topic-index.json").is_file() and (fx_out / "data/changelog.json").is_file()
        assert check_dir(fx_out)
        # Now populate daily_meta, topic_days, bridge_days, created, tldr, code_url, cross-area parent
        con = duckdb.connect(str(fx_db))
        con.execute("update topic_parent set parent = 1 where level = 1 and cluster = 1")
        con.execute("insert into topics values (2, 1, 'Theory', 30, 1, 1)")
        con.execute("update papers set created = date '2026-11-05' - cast(row % 40 as int) from point_index where papers.id = point_index.id and point_index.month >= 34")
        con.execute("update papers set created = date '2026-11-05' where id = (select id from point_index where month = 35 order by row desc limit 1)")
        con.execute("update s2_meta set tldr = 'Concise tldr ' || repeat('word ', 60)")
        con.execute("""create table paper_comments as select id, null::varchar comment, 'NeurIPS' venue, null::varchar venue_source,
                       'accepted' kind, 2026 as year, case when row % 5 = 0 then 'https://github.com/ex/r' || row end code_url,
                       null::int pages, false withdrawn from point_index""")
        con.execute("create table daily_meta (as_of_date date, window_days int, n_recent int, n_prior int, cs_vol double)")
        con.execute("insert into daily_meta values ('2026-11-05', 28, 30, 20, 1.5)")
        con.execute("create table topic_days (level tinyint, cluster int, day date, n int)")
        con.execute("insert into topic_days values (1, 0, '2026-11-01', 18), (1, 0, '2026-10-01', 8), (1, 1, '2026-11-02', 12), (1, 1, '2026-10-02', 12)")
        con.execute("create table bridge_days (level tinyint, c1 int, c2 int, day date, n_bridge int)")
        con.execute("insert into bridge_days values (1, 0, 1, '2026-11-01', 11), (1, 0, 1, '2026-10-01', 3)")
        con.close()
        export(fx_out, 0)
        m_daily = json.loads((fx_out / "data/meta.json").read_text())
        assert "28d" in m_daily["windows"] and m_daily["as_of_date"] == "2026-11-05"
        assert (fx_out / "data/topics-1-28d.json").is_file() and (fx_out / "data/links-1-28d.json").is_file()
        assert (fx_out / "data/link-index-1-28d.json").is_file() and (fx_out / "data/topic/1-28d-0.json").is_file()
        t28 = json.loads((fx_out / "data/topics-1-28d.json").read_text())
        assert all(tp.get("anchor_id") for tp in t28["topics"])
        r56 = (fx_out / "data/recent56.bin").read_bytes()
        assert len(r56) == 90 and min(r56) == 0 and gz(r56) < RECENT56_MAX_GZ
        id_shards = sorted((fx_out / "data/id-map").glob("*.json"))
        assert id_shards and sum(len(json.loads(f.read_text())) for f in id_shards) == 90
        ti = json.loads((fx_out / "data/topic-index.json").read_text())
        assert ti["snapshot_id"] == "T1" and ti["as_of_date"] == "2026-11-05" and len(ti["topics"]) == 2
        ev0 = ti["topics"][0]["evidence"]
        assert 1 <= len(ev0) <= 6 and any(p["code_url"] for p in ev0) and all(p["tldr"] is None or len(p["tldr"]) <= 220 for p in ev0)
        assert gz((fx_out / "data/topic-index.json").read_bytes()) <= TOPIC_INDEX_MAX_GZ
        cl = json.loads((fx_out / "data/changelog.json").read_text())
        assert cl["window"] == "28d" and cl["prev_snapshot_id"] == "T1" and cl["summary"]["n_matched_prev"] == 2
        assert len(cl["cross_area_links"]) == 1 and cl["cross_area_links"][0]["area1"] != cl["cross_area_links"][0]["area2"]
        assert check_dir(fx_out)
        # Enforce <= 25 KB gz budget on map/loop_graph.js and map/albums.js when present
        (fx_out / "map/loop_graph.js").write_bytes(b"window.UCLoopGraph={};\n")
        (fx_out / "map/albums.js").write_bytes(b"window.UCAlbums={};\n")
        assert check_dir(fx_out)
        rng_bytes = np.random.default_rng(7).bytes(30 * 1024)
        (fx_out / "map/loop_graph.js").write_bytes(rng_bytes)
        assert not check_dir(fx_out)
        (fx_out / "map/loop_graph.js").unlink()
        (fx_out / "map/albums.js").write_bytes(rng_bytes)
        assert not check_dir(fx_out)
        (fx_out / "map/albums.js").unlink()
    finally:
        P.update(old_P)
    shutil.rmtree(d)
    print("ok")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", default=None); ap.add_argument("--ideas", type=int, default=0)
    ap.add_argument("--db"); ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--check", metavar="DIR", help="run the F50 size budgets on an existing export dir and exit")
    a = ap.parse_args()
    if a.selftest: return selftest()
    if a.check: sys.exit(0 if check_dir(a.check) else 1)
    P["db"] = pathlib.Path(a.db) if a.db else paths.db_path()
    P["points"] = paths.points_path()
    export(pathlib.Path(a.out) if a.out else paths.site_dir(), a.ideas)


if __name__ == "__main__":
    main()
