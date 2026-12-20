"""Map v1: UMAP of SPECTER2 embeddings, HDBSCAN labels at three levels, datamapplot HTML,
plus the neighbour graph and row index the workbench reads (arch §2.1, §3, §4).

Usage: python -m radar.map [--sample N] [--llm-labels] [--out report/map.html]
       python -m radar.map --incremental                       # append new embedded papers via chunked 768-d 14-NN
       python -m radar.map --check-knn [--seed 0] [--gate 95]   # kNN precision gate (F3); exit 1 below the gate
       python -m radar.map --selftest                          # points.bin round trip + self-drop + incremental test

Uses every paper that has an embedding (or a random --sample of them). Rows are the papers in
arXiv id order; `point_index`, `knn`, `knn_exact_sample` and `report/points.bin` all use that row.
The 15-NN graph is built once with pynndescent (same parameters UMAP uses internally) and passed
to UMAP via `precomputed_knn`, so the stored graph is the one UMAP used. Self is dropped by row,
leaving 14 neighbours. All table writes happen in one transaction after UMAP and HDBSCAN.
`map_meta` gets one new row per run (run_id, created, ...); links.py fills its later columns.
The precision check compares the bridge decision (level 1, threshold `map_meta.bridge_T`, default 4)
with approximate vs exact 768-d cosine neighbours on 1,000 random rows. The map run stores the
seed-0 result and only warns below the gate; `--check-knn` exits 1.
Distances for any downstream calculation must use the 768-d vectors in the `embeddings` table,
never the 2-D coordinates written here (UMAP distorts).
"""
import argparse, datetime, json, os, pathlib, random, struct, sys, tempfile
import duckdb, numpy as np, pandas as pd
from .harvest import fetch_vecs
from .paths import db_path, points_path, report_dir, work_root

SCHEMA = """
create table if not exists topics (level int, cluster int, label text, n int, cx double, cy double, primary key(level, cluster));
create table if not exists topic_members (id text, level int, cluster int, x double, y double, primary key(id, level));
create table if not exists map_meta (run_id text primary key, created timestamp not null, run_unix bigint not null,
  n_points integer not null, month0 text not null, n_months integer not null, months json not null, categories json not null,
  umap_version text, pynndescent_version text, knn_short_rows integer,
  knn_recall14 double, knn_bridge_agree double, knn_seed integer,     -- agree is a percentage (97.3), recall a fraction
  bridge_T integer, onset_share double, links_run_id text,            -- written by links.py
  mode text, n_added integer, base_run_id text);                      -- incremental tracking (Astra P0.1/P1.1)
"""
GRAPH = """
create or replace table point_index (row integer primary key, id text not null unique, month smallint not null,
  cat smallint not null, l0 smallint not null, l1 smallint not null, l2 smallint not null, x real not null, y real not null);
create or replace table knn (row integer not null, nbr integer not null, rank tinyint not null, dist real not null,
  id integer generated always as (row) virtual);   -- `id` = row, for queries written against the design's knn(id, nbr, rank)
create or replace table knn_exact_sample (row integer not null, nbr integer not null, rank tinyint not null, primary key (row, rank));
"""
# min_cluster_size per level as a fraction of the point count: coarse / medium / fine (tune after first run)
LEVELS = {2: 0.012, 1: 0.0015, 0: 0.0003}
K, MAGIC = 14, 0x54505246


def drop_self(idx, dist, k=K):
    """Drop each row's own index and -1 padding by value, keep the first k left. Missing slots become -1."""
    bad = (idx == np.arange(len(idx))[:, None]) | (idx < 0)
    order = np.argsort(bad, axis=1, kind="stable")[:, :k]
    nbr, d = np.take_along_axis(idx, order, 1).astype(np.int32), np.take_along_axis(dist, order, 1).astype(np.float32)
    nbr[np.take_along_axis(bad, order, 1)] = -1
    return nbr, d


_i = np.tile(np.arange(10, 25), (3, 1)); _i[0, 0] = 0; _i[1, 3] = 1; _i[2, 5] = -1   # self at 0, self at 3 (duplicate), a -1
_n, _ = drop_self(_i, np.zeros((3, 15)))
assert (_n >= 0).all() and _n.shape == (3, 14) and not (_n == np.arange(3)[:, None]).any() and list(_n[2]) == [10, 11, 12, 13, 14] + list(range(16, 25))


def encode_points(xy, month, labels, cat, month0, n_months, n_cats, run_unix):
    """points.bin bytes per arch §3: 32-byte header, then x/y interleaved f4, month u2, l0/l1/l2 i2, category u1."""
    n = len(month)
    head = struct.pack("<IIIIHHI8x", MAGIC, 1, n, month0, n_months, n_cats, run_unix)
    cols = [np.asarray(xy, "<f4").reshape(-1), np.asarray(month, "<u2")] + [np.asarray(l, "<i2") for l in labels] + [np.asarray(cat, "u1")]
    return head + b"".join(c.tobytes() for c in cols)


def decode_points(b):
    magic, ver, n, month0, n_months, n_cats, run_unix = struct.unpack_from("<IIIIHHI", b)
    assert magic == MAGIC and ver == 1 and len(b) == 32 + 17 * n
    f = lambda dt, off, cnt: np.frombuffer(b, dt, cnt, off)
    return dict(n=n, month0=month0, n_months=n_months, n_cats=n_cats, run_unix=run_unix, xy=f("<f4", 32, 2 * n).reshape(n, 2),
                month=f("<u2", 32 + 8 * n, n), labels=[f("<i2", 32 + (10 + 2 * k) * n, n) for k in range(3)], cat=f("u1", 32 + 16 * n, n))


def _roundtrip(n, seed=0):
    r = np.random.default_rng(seed)
    p = dict(xy=r.normal(size=(n, 2)).astype("f4"), month=r.integers(0, 37, n), labels=[r.integers(-1, 368, n) for _ in range(3)], cat=r.integers(0, 256, n))
    d = decode_points(encode_points(**p, month0=202311, n_months=37, n_cats=149, run_unix=1762450000))
    assert d["n"] == n and d["month0"] == 202311 and d["n_months"] == 37 and d["n_cats"] == 149 and d["run_unix"] == 1762450000
    assert (d["xy"] == p["xy"]).all() and (d["month"] == p["month"]).all() and (d["cat"] == p["cat"]).all()
    assert all((a == b).all() for a, b in zip(d["labels"], p["labels"]))


_roundtrip(5)


def bridge(own, nl, T):
    """Bridge pair (c1 < c2) when the top two neighbour clusters both have >= T of the neighbours, else None.
    Ties go to the paper's own cluster, then the lower id (arch §4.3). ponytail: links.py owns the production rule."""
    c, k = np.unique(nl[nl >= 0], return_counts=True)
    if len(c) < 2: return None
    top = sorted(zip(c.tolist(), k.tolist()), key=lambda t: (-t[1], t[0] != own, t[0]))[:2]
    return tuple(sorted((top[0][0], top[1][0]))) if top[1][1] >= T else None


assert bridge(1, np.array([1] * 7 + [2] * 7), 4) == (1, 2) and bridge(1, np.array([1] * 12 + [2] * 2), 4) is None
assert bridge(9, np.array([1] * 12 + [2] * 2), 4) is None and bridge(2, np.array([3] * 4 + [1] * 4 + [2] * 4 + [-1] * 2), 4) == (1, 2)


def exact_top(V, rows, k=K, chunk=50000):
    """Exact cosine top-k of V[rows] over all of V, self excluded, streamed in chunks (arch §4.2)."""
    Q = V[rows] / np.linalg.norm(V[rows], axis=1, keepdims=True)
    best_s, best_i = np.full((len(rows), k), -np.inf, np.float32), np.zeros((len(rows), k), np.int64)
    for s in range(0, len(V), chunk):
        C = V[s:s + chunk]; S = (Q @ (C / np.linalg.norm(C, axis=1, keepdims=True)).T).astype(np.float32)
        own = (rows >= s) & (rows < s + len(C)); S[own, rows[own] - s] = -np.inf
        cs, ci = np.concatenate([best_s, S], 1), np.concatenate([best_i, np.arange(s, s + len(C))[None].repeat(len(rows), 0)], 1)
        top = np.argpartition(-cs, k - 1, axis=1)[:, :k]
        best_s, best_i = np.take_along_axis(cs, top, 1), np.take_along_axis(ci, top, 1)
    o = np.argsort(-best_s, axis=1)
    return np.take_along_axis(best_i, o, 1).astype(np.int32)


def gate_numbers(approx, exact, rows, l1, T):
    """recall@14 (fraction) and bridge-decision agreement (percent) on the sampled rows."""
    recall = np.mean([len(set(a[a >= 0]) & set(e)) / K for a, e in zip(approx, exact)])
    agree = 100 * np.mean([bridge(l1[r], l1[a[a >= 0]], T) == bridge(l1[r], l1[e], T) for r, a, e in zip(rows, approx, exact)])
    return round(float(recall), 3), round(float(agree), 1)


def report_gate(n_rows, recall, agree, gate):
    print(f"knn check: {n_rows} papers, bridge decision agrees {agree}% (gate {gate:g}%), recall@14 {recall}", flush=True)
    if agree < gate: print(f"FAIL: bridge decision agrees {agree}% < gate {gate:g}%", flush=True)
    return agree >= gate


def bridge_T(con):
    r = con.execute("select bridge_T from map_meta where bridge_T is not null order by created desc limit 1").fetchall()
    return r[0][0] if r else 4


def build_knn(V, seed=42):
    from pynndescent import NNDescent
    n = len(V)
    nnd = NNDescent(V, n_neighbors=K + 1, metric="cosine", random_state=seed, n_jobs=1, low_memory=True, compressed=False,
                    n_trees=min(64, 5 + int(round(n ** 0.5 / 20))), n_iters=max(5, int(round(np.log2(n)))), max_candidates=60)
    return nnd.neighbor_graph  # (n, 15), self at column 0 by the pynndescent 0.7.0 contract


def exact_top_against(V_base, V_query, k=K, q_chunk=256, b_chunk=32768):
    """Exact cosine top-k of V_query against V_base via chunked BLAS matmul.
    Bounds intermediate similarity matrix to (<=q_chunk, <=b_chunk) float32 (<35 MB at defaults)
    and never duplicates full V_base in RAM. Returns (nbr_idx int32, nbr_dist float32) of shape (n_q, k).
    """
    n_base = len(V_base)
    n_q = len(V_query)
    out_idx = np.full((n_q, k), -1, np.int32)
    out_dist = np.full((n_q, k), 2.0, np.float32)
    if n_base == 0 or n_q == 0:
        return out_idx, out_dist
    k_eff = min(k, n_base)
    q_norm = np.linalg.norm(V_query, axis=1, keepdims=True)
    Q_all = (V_query / np.maximum(q_norm, 1e-12)).astype(np.float32, copy=False)

    for qs in range(0, n_q, q_chunk):
        qe = min(qs + q_chunk, n_q)
        Qc = Q_all[qs:qe]
        nq = qe - qs
        best_s = np.full((nq, k_eff), -np.inf, np.float32)
        best_i = np.full((nq, k_eff), -1, np.int32)
        for bs in range(0, n_base, b_chunk):
            be = min(bs + b_chunk, n_base)
            C = V_base[bs:be]
            cn = np.linalg.norm(C, axis=1, keepdims=True)
            Cn = (C / np.maximum(cn, 1e-12)).astype(np.float32, copy=False)
            S = (Qc @ Cn.T).astype(np.float32, copy=False)
            cb = be - bs
            if cb > k_eff:
                loc = np.argpartition(-S, k_eff - 1, axis=1)[:, :k_eff]
                cs_b = np.take_along_axis(S, loc, 1)
                ci_b = (loc + bs).astype(np.int32)
            else:
                cs_b = S
                ci_b = np.broadcast_to(np.arange(bs, be, dtype=np.int32)[None, :], (nq, cb))
            ms = np.concatenate([best_s, cs_b], axis=1)
            mi = np.concatenate([best_i, ci_b], axis=1)
            top = np.argpartition(-ms, k_eff - 1, axis=1)[:, :k_eff]
            best_s = np.take_along_axis(ms, top, 1)
            best_i = np.take_along_axis(mi, top, 1)
            del Cn, S
        order = np.argsort(-best_s, axis=1)
        s_ord = np.take_along_axis(best_s, order, 1)
        i_ord = np.take_along_axis(best_i, order, 1)
        out_idx[qs:qe, :k_eff] = i_ord
        out_dist[qs:qe, :k_eff] = np.clip(1.0 - s_ord, 0.0, 2.0)
    return out_idx, out_dist


def place_incremental(base_xy, base_labels, nbr_idx, nbr_dist, eps=1e-4):
    """Place new papers at inverse-distance-weighted (x, y) centroid of their 14 nearest existing neighbors,
    guarding zero-distance duplicates (eps=1e-4) and clipping spatial outliers so opposite-island bridges
    do not drift into empty space or outside map bounds. Assigns l0/l1/l2 by weighted majority vote.
    """
    base_xy = np.asarray(base_xy, np.float32)
    xy_min = base_xy.min(axis=0)
    xy_max = base_xy.max(axis=0)
    n_q = len(nbr_idx)
    xy_new = np.zeros((n_q, 2), np.float32)
    labels_new = {lv: np.full(n_q, -1, np.int16) for lv in (0, 1, 2)}

    for i in range(n_q):
        row_nbr = nbr_idx[i]
        valid = row_nbr >= 0
        if not valid.any():
            xy_new[i] = 0.5 * (xy_min + xy_max)
            continue
        idx = row_nbr[valid]
        d = np.clip(nbr_dist[i, valid].astype(np.float64), 0.0, 2.0)
        w = 1.0 / np.maximum(d, eps)

        # Clip extreme 2D outlier neighbors (e.g. opposite-island bridge neighbors) around weighted spatial medoid
        pts = base_xy[idx].astype(np.float64)
        w_xy = w.copy()
        if len(pts) >= 4:
            diff = pts[:, None, :] - pts[None, :, :]
            d2 = np.sqrt((diff * diff).sum(axis=2))
            medoid = int(np.argmin(d2 @ w_xy))
            r = d2[medoid]
            r_med = float(np.median(r))
            cap = max(3.0 * r_med, 1.5)
            inliers = r <= cap
            if inliers.sum() >= 3:
                w_xy = np.where(inliers, w_xy, 0.0)
        xy_pt = (w_xy[:, None] * pts).sum(axis=0) / max(float(w_xy.sum()), 1e-12)
        xy_new[i] = np.clip(xy_pt, xy_min, xy_max).astype(np.float32)

        # Weighted majority vote per hierarchy level (tie-break: earliest rank, then lowest cluster id)
        for lv in (0, 1, 2):
            cls = base_labels[lv][idx]
            scores, first_rank = {}, {}
            for rank_j, (c_val, w_val) in enumerate(zip(cls.tolist(), w.tolist())):
                if c_val < 0:
                    continue
                scores[c_val] = scores.get(c_val, 0.0) + w_val
                if c_val not in first_rank:
                    first_rank[c_val] = rank_j
            if scores:
                best_c = max(scores, key=lambda c: (scores[c], -first_rank[c], -c))
                labels_new[lv][i] = int(best_c)
            else:
                labels_new[lv][i] = -1
    return xy_new, labels_new


def _ensure_map_meta_cols(con):
    for col, typ in (("mode", "text"), ("n_added", "integer"), ("base_run_id", "text")):
        con.execute(f"alter table map_meta add column if not exists {col} {typ}")


def incremental_map(con=None, q_chunk=256, b_chunk=32768):
    """Append newly embedded papers (including delayed out-of-order arXiv IDs) to the frozen monthly map.
    Preserves all existing point_index rows, coordinates, and cluster assignments verbatim.
    Returns the number of appended papers (0 if nothing new; writes nothing in that case).
    """
    own_con = con is None
    if own_con:
        con = duckdb.connect(str(db_path()), config={"memory_limit": "1GB", "preserve_insertion_order": "false", "threads": "4"})
    try:
        con.execute(SCHEMA)
        _ensure_map_meta_cols(con)
        cur = con.execute("select * from map_meta order by created desc limit 1")
        cols = [d[0] for d in cur.description]
        rows = cur.fetchall()
        if not rows:
            raise RuntimeError("map_meta is empty; run a full radar.map before --incremental")
        meta = dict(zip(cols, rows[0]))

        n_pending = con.execute(
            "select count(*) from papers p join embeddings e using(id) "
            "left join point_index pi using(id) where pi.id is null"
        ).fetchall()[0][0]
        if n_pending == 0:
            print("incremental: 0 new embedded papers; nothing to do", file=sys.stderr, flush=True)
            return 0

        new_df, V_new = fetch_vecs(
            con,
            "select p.id, p.submitted, p.primary_cat, e.vec "
            "from papers p join embeddings e using(id) "
            "left join point_index pi using(id) "
            "where pi.id is null order by p.id",
        )
        n_new = len(new_df)

        existing = con.execute(
            "select row, id, month, cat, l0, l1, l2, x, y from point_index order by row"
        ).fetchnumpy()
        n_base = len(existing["row"])
        assert n_base > 0 and (np.asarray(existing["row"]) == np.arange(n_base)).all(), \
            "point_index.row must be contiguous 0..n-1 before --incremental"

        base_xy = np.column_stack([
            np.asarray(existing["x"], np.float32),
            np.asarray(existing["y"], np.float32),
        ])
        base_month = np.asarray(existing["month"], np.int16)
        base_cat = np.asarray(existing["cat"], np.int16)
        base_labels = {
            0: np.asarray(existing["l0"], np.int16),
            1: np.asarray(existing["l1"], np.int16),
            2: np.asarray(existing["l2"], np.int16),
        }

        out_bin = points_path()
        if out_bin.exists():
            prev_pts = decode_points(out_bin.read_bytes())
            if prev_pts["n"] == n_base:
                base_xy = np.asarray(prev_pts["xy"], np.float32).copy()

        V_base = np.empty((n_base, V_new.shape[1]), dtype=np.float32)
        seen = 0
        reader = con.sql(
            "select p.row, e.vec from point_index p join embeddings e using(id)"
        ).to_arrow_reader(batch_size=2048)
        for batch in reader:
            r_arr = batch.column(0).to_numpy(zero_copy_only=False).astype(np.int64, copy=False)
            v_flat = batch.column(1).values.to_numpy(zero_copy_only=False)
            V_base[r_arr] = v_flat.reshape(len(r_arr), -1)
            seen += len(r_arr)
        assert seen == n_base, f"point_index has {n_base} rows, embeddings join has {seen}"

        print(f"incremental: placing {n_new} new papers against {n_base} frozen points (chunk {q_chunk}x{b_chunk})...",
              file=sys.stderr, flush=True)
        nbr_idx, nbr_dist = exact_top_against(V_base, V_new, k=K, q_chunk=q_chunk, b_chunk=b_chunk)
        del V_base, V_new

        xy_new, labels_new = place_incremental(base_xy, base_labels, nbr_idx, nbr_dist)

        month0_str = str(meta["month0"])
        m0_y, m0_m = map(int, month0_str.split("-"))
        months = list(json.loads(meta["months"]))
        sub = pd.to_datetime(new_df["submitted"])
        new_month = np.maximum(((sub.dt.year - m0_y) * 12 + (sub.dt.month - m0_m)).to_numpy(np.int16), 0)
        max_m = int(max(len(months) - 1, int(new_month.max())))
        while len(months) <= max_m:
            i = len(months)
            yy = m0_y + (m0_m - 1 + i) // 12
            mm = (m0_m - 1 + i) % 12 + 1
            months.append(f"{yy}-{mm:02d}")

        cats = list(json.loads(meta["categories"]))
        cat_map = {c: i for i, c in enumerate(cats)}
        new_cat = np.full(n_new, 255, np.int16)
        for i, c in enumerate(new_df["primary_cat"].tolist()):
            if c is None or (isinstance(c, float) and np.isnan(c)):
                continue
            cs = str(c)
            if cs not in cat_map and len(cats) < 254:
                cat_map[cs] = len(cats)
                cats.append(cs)
            if cs in cat_map:
                new_cat[i] = cat_map[cs]

        now = datetime.datetime.now(datetime.timezone.utc)
        run_id = now.strftime("%Y%m%dT%H%M%SZ")
        if run_id == str(meta["run_id"]):
            now = now + datetime.timedelta(seconds=1)
            run_id = now.strftime("%Y%m%dT%H%M%SZ")
        run_unix = int(now.timestamp())
        new_rows = np.arange(n_base, n_base + n_new, dtype=np.int32)
        n_total = n_base + n_new
        base_run_id = meta.get("base_run_id") or meta["run_id"]
        short_new = int((nbr_idx < 0).any(axis=1).sum())
        short_total = int(meta.get("knn_short_rows") or 0) + short_new

        pi_new = pd.DataFrame({
            "row": new_rows,
            "id": new_df["id"].values,
            "month": new_month,
            "cat": new_cat,
            "l0": labels_new[0],
            "l1": labels_new[1],
            "l2": labels_new[2],
            "x": xy_new[:, 0].astype(np.float32),
            "y": xy_new[:, 1].astype(np.float32),
        })
        ok = nbr_idx >= 0
        kn_new = pd.DataFrame({
            "row": np.repeat(new_rows, K)[ok.ravel()],
            "nbr": nbr_idx[ok].astype(np.int32),
            "rank": np.tile(np.arange(1, K + 1, dtype=np.int8), n_new)[ok.ravel()],
            "dist": nbr_dist[ok].astype(np.float32),
        })

        con.execute("begin")
        try:
            con.register("pi_inc_df", pi_new)
            con.execute(
                "insert into point_index (row, id, month, cat, l0, l1, l2, x, y) "
                "select row, id, month, cat, l0, l1, l2, x, y from pi_inc_df"
            )
            con.unregister("pi_inc_df")

            con.register("kn_inc_df", kn_new)
            con.execute(
                "insert into knn (row, nbr, rank, dist) "
                "select row, nbr, rank, dist from kn_inc_df"
            )
            con.unregister("kn_inc_df")

            for lv in (0, 1, 2):
                tm_new = pd.DataFrame({
                    "id": new_df["id"].values,
                    "level": np.full(n_new, lv, dtype=np.int32),
                    "cluster": labels_new[lv].astype(np.int32),
                    "x": xy_new[:, 0].astype(np.float64),
                    "y": xy_new[:, 1].astype(np.float64),
                })
                con.register("tm_inc_df", tm_new)
                con.execute("insert into topic_members select * from tm_inc_df")
                con.unregister("tm_inc_df")

            con.execute(
                "update topics set n = coalesce((select count(*) from topic_members m "
                "where m.level = topics.level and m.cluster = topics.cluster), 0)"
            )
            con.execute(
                "insert into map_meta (run_id, created, run_unix, n_points, month0, n_months, months, categories, "
                "umap_version, pynndescent_version, knn_short_rows, knn_recall14, knn_bridge_agree, knn_seed, "
                "bridge_T, onset_share, links_run_id, mode, n_added, base_run_id) "
                "values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,null,'incremental',?,?)",
                [
                    run_id, now.replace(tzinfo=None), run_unix, n_total, month0_str, len(months),
                    json.dumps(months), json.dumps(cats), meta.get("umap_version"),
                    meta.get("pynndescent_version"), short_total, meta.get("knn_recall14"),
                    meta.get("knn_bridge_agree"), meta.get("knn_seed"), meta.get("bridge_T"),
                    meta.get("onset_share"), n_new, base_run_id,
                ],
            )
            con.execute("commit")
        except BaseException:
            con.execute("rollback")
            raise

        all_xy = np.vstack([base_xy, xy_new])
        all_month = np.concatenate([base_month, new_month])
        all_labels = [np.concatenate([base_labels[lv], labels_new[lv]]) for lv in (0, 1, 2)]
        all_cat = np.concatenate([base_cat, new_cat])
        out_bin.parent.mkdir(parents=True, exist_ok=True)
        tmp = out_bin.with_suffix(".bin.tmp")
        tmp.write_bytes(encode_points(
            all_xy, all_month, all_labels, all_cat,
            m0_y * 100 + m0_m, len(months), len(cats), run_unix,
        ))
        os.replace(tmp, out_bin)
        print(
            f"incremental ok: run_id={run_id} base={base_run_id} +{n_new} -> {n_total} points "
            f"(wrote {out_bin}, {out_bin.stat().st_size / 1e6:.2f} MB)",
            file=sys.stderr, flush=True,
        )
        return n_new
    finally:
        if own_con:
            con.close()


def _selftest_incremental():
    """Verify --incremental appends out-of-order delayed arXiv IDs & duplicates with 100% frozen base rows."""
    import shutil
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="map_inc_test_"))
    prev_root = os.environ.get("RADAR_ROOT")
    os.environ["RADAR_ROOT"] = str(tmp)
    try:
        (tmp / "data").mkdir(parents=True, exist_ok=True)
        (tmp / "report").mkdir(parents=True, exist_ok=True)
        rng = np.random.default_rng(7)
        d_dim = 16
        n_base = 60
        centers = rng.normal(size=(3, d_dim)).astype(np.float32)
        base_c = np.repeat(np.arange(3, dtype=np.int16), n_base // 3)
        V_base = (centers[base_c] + 0.08 * rng.normal(size=(n_base, d_dim))).astype(np.float32)
        base_xy = np.column_stack([
            base_c.astype(np.float32) * 10.0 + rng.normal(scale=0.3, size=n_base).astype(np.float32),
            rng.normal(scale=0.3, size=n_base).astype(np.float32),
        ])
        base_ids = [f"2501.{10 + i:05d}" for i in range(n_base)]
        con = duckdb.connect(str(db_path()))
        con.execute(SCHEMA)
        con.execute("create table papers (id text primary key, submitted date, primary_cat text)")
        con.execute(f"create table embeddings (id text primary key, vec float[{d_dim}])")
        con.executemany("insert into papers values (?,?,?)", [(pid, "2025-01-01", "cs.LG") for pid in base_ids])
        con.executemany("insert into embeddings values (?,?)", [(pid, V_base[i].tolist()) for i, pid in enumerate(base_ids)])
        con.execute(GRAPH)
        for lv in (0, 1, 2):
            for c in range(3):
                m = base_c == c
                con.execute("insert into topics values (?,?,?,?,?,?)",
                            [lv, c, f"c{c}", int(m.sum()), float(base_xy[m, 0].mean()), float(base_xy[m, 1].mean())])
            for i, pid in enumerate(base_ids):
                con.execute("insert into topic_members values (?,?,?,?,?)",
                            [pid, lv, int(base_c[i]), float(base_xy[i, 0]), float(base_xy[i, 1])])
        for i, pid in enumerate(base_ids):
            con.execute("insert into point_index values (?,?,?,?,?,?,?,?,?)",
                        [i, pid, 0, 0, int(base_c[i]), int(base_c[i]), int(base_c[i]), float(base_xy[i, 0]), float(base_xy[i, 1])])
        nbr_b, dist_b = exact_top_against(V_base, V_base, k=K + 1)
        nbr_b, dist_b = drop_self(nbr_b, dist_b)
        for i in range(n_base):
            for rk in range(K):
                con.execute("insert into knn (row, nbr, rank, dist) values (?,?,?,?)",
                            [i, int(nbr_b[i, rk]), rk + 1, float(dist_b[i, rk])])
        base_run = "20250115T000000Z"
        con.execute(
            "insert into map_meta (run_id, created, run_unix, n_points, month0, n_months, months, categories, "
            "umap_version, pynndescent_version, knn_short_rows, knn_recall14, knn_bridge_agree, knn_seed, "
            "bridge_T, onset_share, links_run_id, mode, n_added, base_run_id) "
            "values (?,'2025-01-15 00:00:00',1736899200,?,'2025-01',1,'[\"2025-01\"]','[\"cs.LG\"]',"
            "'0.5','0.7',0,0.99,99.5,0,5,0.1,?,'full',0,?)",
            [base_run, n_base, base_run, base_run],
        )
        points_path().write_bytes(encode_points(
            base_xy, np.zeros(n_base, np.uint16), [base_c, base_c, base_c],
            np.zeros(n_base, np.uint8), 202501, 1, 1, 1736899200,
        ))

        # Add 3 new papers: an out-of-order delayed ID (< all existing IDs), a duplicate vector, and a cluster-2 paper
        delayed_id = "2412.00001"  # strictly smaller than min(base_ids)="2501.00010"
        dup_id = "2502.00001"
        c2_id = "2502.00002"
        new_rows = [
            (delayed_id, "2025-01-01", "cs.LG", (centers[1] + 0.02 * rng.normal(size=d_dim)).astype(np.float32)),
            (dup_id, "2025-02-01", "cs.AI", V_base[0].copy()),  # exact duplicate -> distance 0
            (c2_id, "2025-02-01", "cs.LG", (centers[2] + 0.02 * rng.normal(size=d_dim)).astype(np.float32)),
        ]
        for pid, sub, cat, vec in new_rows:
            con.execute("insert into papers values (?,?,?)", [pid, sub, cat])
            con.execute("insert into embeddings values (?,?)", [pid, vec.tolist()])

        n_added = incremental_map(con, q_chunk=2, b_chunk=16)
        assert n_added == 3, n_added
        pi = con.execute("select row, id, x, y, l0, l1, l2 from point_index order by row").fetchnumpy()
        assert len(pi["row"]) == n_base + 3
        assert (pi["row"] == np.arange(n_base + 3)).all()
        assert list(pi["id"][:n_base]) == base_ids
        assert np.allclose(pi["x"][:n_base], base_xy[:, 0]) and np.allclose(pi["y"][:n_base], base_xy[:, 1])
        assert (pi["l1"][:n_base] == base_c).all()
        # Delayed out-of-order ID is appended at row n_base, placed in cluster 1
        assert str(pi["id"][n_base]) == delayed_id and int(pi["l1"][n_base]) == 1
        # Duplicate vector lands finite and in cluster 0
        assert str(pi["id"][n_base + 1]) == dup_id and int(pi["l1"][n_base + 1]) == 0
        assert np.isfinite(pi["x"][n_base + 1]) and np.isfinite(pi["y"][n_base + 1])
        # Cluster 2 paper lands in cluster 2
        assert str(pi["id"][n_base + 2]) == c2_id and int(pi["l1"][n_base + 2]) == 2
        # points.bin preserves base coords verbatim and appends 3 rows
        pts = decode_points(points_path().read_bytes())
        assert pts["n"] == n_base + 3 and np.allclose(pts["xy"][:n_base], base_xy)
        meta_row = con.execute(
            "select run_id, mode, n_added, base_run_id, n_points, knn_recall14 from map_meta order by created desc limit 1"
        ).fetchone()
        assert meta_row[0] != base_run and meta_row[1] == "incremental" and meta_row[2] == 3
        assert meta_row[3] == base_run and meta_row[4] == n_base + 3 and meta_row[5] == 0.99
        # Re-running with 0 new papers is a clean no-op
        prev_bytes = points_path().read_bytes()
        assert incremental_map(con) == 0
        assert points_path().read_bytes() == prev_bytes
        con.close()
    finally:
        if prev_root is None:
            os.environ.pop("RADAR_ROOT", None)
        else:
            os.environ["RADAR_ROOT"] = prev_root
        shutil.rmtree(tmp, ignore_errors=True)


def selftest():
    _roundtrip(2000, seed=1)
    r = np.random.default_rng(0)
    V = (r.normal(size=(20, 32))[r.integers(0, 20, 2000)] + 0.3 * r.normal(size=(2000, 32))).astype(np.float32)
    nbr, _ = drop_self(*build_knn(V))
    assert not (nbr == np.arange(len(V))[:, None]).any() and (nbr >= 0).all(axis=1).mean() >= 0.999
    rows = r.choice(len(V), 200, replace=False); ex = exact_top(V, rows)
    assert not (ex == rows[:, None]).any()
    recall = np.mean([len(set(a) & set(e)) / K for a, e in zip(nbr[rows], ex)])
    assert recall > 0.8, recall
    _selftest_incremental()
    print(f"selftest ok: points.bin round trip on 2000 rows; knn self-drop on 2000 points, recall@14 {recall:.3f}; incremental out-of-order + duplicate ok")


def check_knn(seed, gate):
    con = duckdb.connect(str(db_path()))
    run_id, n = con.execute("select run_id, n_points from map_meta order by created desc limit 1").fetchall()[0]
    _, V = fetch_vecs(con, "select p.row, e.vec from point_index p join embeddings e using(id) order by p.row")
    assert len(V) == n, f"point_index has {len(V)} embedded rows, map_meta says {n}; rerun radar.map"
    l1 = con.execute("select l1 from point_index order by row").fetchnumpy()["l1"].astype(np.int32)
    k = con.execute("select row, rank, nbr from knn").fetchnumpy()
    A = np.full((n, K), -1, np.int32); A[k["row"], k["rank"].astype(int) - 1] = k["nbr"]
    rows = np.random.default_rng(seed).choice(n, min(1000, n), replace=False)
    recall, agree = gate_numbers(A[rows], exact_top(V, rows), rows, l1, bridge_T(con))
    con.execute("update map_meta set knn_recall14 = ?, knn_bridge_agree = ?, knn_seed = ? where run_id = ?", [recall, agree, seed, run_id])
    con.close()
    sys.exit(0 if report_gate(len(rows), recall, agree, gate) else 1)


def tfidf_labels(texts, labels, k=4):
    from sklearn.feature_extraction.text import TfidfVectorizer
    vec = TfidfVectorizer(ngram_range=(1, 2), min_df=5, max_df=0.3, stop_words="english", sublinear_tf=True)
    X = vec.fit_transform(texts); vocab = vec.get_feature_names_out()
    out = {}
    for c in np.unique(labels):
        if c < 0: continue
        m = np.asarray(X[labels == c].mean(0)).ravel()
        out[int(c)] = ", ".join(vocab[i] for i in m.argsort()[::-1][:k])
    return out


def llm_names(texts, labels, tfidf, model="sonnet", per_call=25):
    """Ask the LLM for a 2–5 word name per cluster from its top terms and 5 sample titles. Batched."""
    from .llm import ask
    rng = random.Random(0); out = dict(tfidf); ids = sorted(tfidf)
    for i in range(0, len(ids), per_call):
        blocks = []
        for c in ids[i:i + per_call]:
            idx = np.where(labels == c)[0]; samp = rng.sample(list(idx), min(5, len(idx)))
            blocks.append(f"cluster {c}\nterms: {tfidf[c]}\ntitles:\n" + "\n".join(f"- {texts[j][:120]}" for j in samp))
        prompt = ("Name each cluster of CS papers in 2-5 words, specific not generic (no 'machine learning' alone). "
                  "Reply ONLY with a JSON object mapping cluster id (string) to name.\n\n" + "\n\n".join(blocks))
        try:
            txt = ask(prompt, model=model); txt = txt[txt.find("{"):txt.rfind("}") + 1]
            out.update({int(k): str(v) for k, v in json.loads(txt).items() if int(k) in tfidf})
        except Exception as e:  # ponytail: keep tf-idf names on any failure
            print(f"llm naming failed for a batch: {e}", file=sys.stderr)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", type=int, default=None, help="random subset of embedded papers")
    ap.add_argument("--out", default=None)
    ap.add_argument("--llm-labels", action="store_true", help="LLM-written names for the coarse and medium levels")
    ap.add_argument("--incremental", action="store_true", help="append newly embedded papers onto the frozen monthly map")
    ap.add_argument("--q-chunk", type=int, default=256, help="query chunk size for --incremental 14-NN")
    ap.add_argument("--b-chunk", type=int, default=32768, help="base chunk size for --incremental 14-NN")
    ap.add_argument("--check-knn", action="store_true", help="kNN precision gate on the stored graph; exit 1 below --gate")
    ap.add_argument("--seed", type=int, default=0, help="sample seed for --check-knn")
    ap.add_argument("--gate", type=float, default=95.0, help="bridge agreement gate, percent")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest: return selftest()
    if a.check_knn: return check_knn(a.seed, a.gate)
    if a.incremental:
        incremental_map(q_chunk=a.q_chunk, b_chunk=a.b_chunk)
        return
    import umap, hdbscan, datamapplot, pynndescent
    db = db_path()
    db.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(db)); con.execute(SCHEMA); _ensure_map_meta_cols(con)
    q = "select p.id, p.title, p.submitted, p.primary_cat, e.vec from papers p join embeddings e using(id)"
    if a.sample: q = f"select * from ({q}) using sample reservoir({a.sample} rows) repeatable (42)"
    df, V = fetch_vecs(con, f"select * from ({q}) order by id")  # row = position in arXiv id order (arch §3)
    n = len(df)
    print(f"{n} papers, knn...", file=sys.stderr, flush=True)
    idx, dist = build_knn(V)
    nbr, nd = drop_self(idx, dist)
    short = int((nbr < 0).any(axis=1).sum())
    print(f"knn: 15-NN graph, {K} neighbours per paper after dropping self, {short} short rows; umap...", file=sys.stderr, flush=True)
    xy = umap.UMAP(n_neighbors=K + 1, min_dist=0.05, metric="cosine", random_state=42, low_memory=True,
                   precomputed_knn=(idx.copy(), dist.copy())).fit_transform(V)  # copies: UMAP writes -1 into its arrays
    ex_rows = np.random.default_rng(0).choice(n, min(1000, n), replace=False)
    exact = exact_top(V, ex_rows)
    del V, idx, dist
    texts = df.title.values
    labels, names_by, layers = {}, {}, {}
    for lvl, frac in LEVELS.items():
        mcs = max(15, int(frac * n))
        # Coarse level uses leaf selection: the default (eom) merged 88% of 60k papers into one cluster.
        cl = hdbscan.HDBSCAN(min_cluster_size=mcs, min_samples=10, cluster_selection_method="leaf" if lvl == 2 else "eom").fit_predict(xy)
        noise = cl < 0
        if noise.any() and (~noise).any():
            # HDBSCAN leaves 25–40% of points unassigned; give each the majority label of its 15 nearest assigned points.
            from sklearn.neighbors import KNeighborsClassifier
            cl[noise] = KNeighborsClassifier(n_neighbors=15).fit(xy[~noise], cl[~noise]).predict(xy[noise])
        names = tfidf_labels(texts, cl)
        print(f"level {lvl} (min size {mcs}): {len(names)} clusters, {100 * noise.mean():.0f}% assigned by nearest neighbours", file=sys.stderr, flush=True)
        if a.llm_labels and lvl >= 1:
            names = llm_names(texts, cl, names)
        labels[lvl], names_by[lvl] = cl, names
        layers[lvl] = np.array([names.get(int(c), "Unlabelled") for c in cl])
    print(f"clusters per level 2/1/0: {len(names_by[2])}/{len(names_by[1])}/{len(names_by[0])}", file=sys.stderr, flush=True)
    recall, agree = gate_numbers(nbr[ex_rows], exact, ex_rows, labels[1], bridge_T(con))
    if not report_gate(len(ex_rows), recall, agree, 95.0):
        print("warning: kNN gate failed; see arch §4.2 for the rerun recipe", file=sys.stderr)

    # months and categories for point_index / points.bin
    m0, m1 = con.execute("select min(submitted), max(submitted) from papers").fetchall()[0]
    months = [f"{y}-{m:02d}" for y, m in ((m0.year + (m0.month - 1 + i) // 12, (m0.month - 1 + i) % 12 + 1)
                                          for i in range((m1.year - m0.year) * 12 + m1.month - m0.month + 1))]
    sub = pd.to_datetime(df.submitted)
    month = ((sub.dt.year - m0.year) * 12 + sub.dt.month - m0.month).to_numpy(np.int16)
    cats = sorted(df.primary_cat.dropna().unique()); assert len(cats) < 255
    cat = df.primary_cat.map({c: i for i, c in enumerate(cats)}).fillna(255).to_numpy(np.int16)
    now = datetime.datetime.now(datetime.timezone.utc); run_id, run_unix = now.strftime("%Y%m%dT%H%M%SZ"), int(now.timestamp())

    pi = pd.DataFrame({"row": np.arange(n, dtype=np.int32), "id": df.id, "month": month, "cat": cat,
                       "l0": labels[0].astype(np.int16), "l1": labels[1].astype(np.int16), "l2": labels[2].astype(np.int16),
                       "x": xy[:, 0].astype(np.float32), "y": xy[:, 1].astype(np.float32)})
    ok = nbr >= 0
    kn = pd.DataFrame({"row": np.repeat(np.arange(n, dtype=np.int32), K)[ok.ravel()], "nbr": nbr[ok],
                       "rank": np.tile(np.arange(1, K + 1, dtype=np.int8), n)[ok.ravel()], "dist": nd[ok]})
    ke = pd.DataFrame({"row": np.repeat(ex_rows.astype(np.int32), K), "nbr": exact.ravel(), "rank": np.tile(np.arange(1, K + 1, dtype=np.int8), len(ex_rows))})
    con.execute("begin")
    con.execute("delete from topics"); con.execute("delete from topic_members")
    for lvl, cl in labels.items():
        names = names_by[lvl]
        con.executemany("insert into topics values (?,?,?,?,?,?)",
                        [(lvl, c, names[c], int((cl == c).sum()), float(xy[cl == c, 0].mean()), float(xy[cl == c, 1].mean())) for c in names])
        m = pd.DataFrame({"id": df.id, "level": lvl, "cluster": cl.astype(int), "x": xy[:, 0].astype(float), "y": xy[:, 1].astype(float)})
        con.register("m_df", m); con.execute("insert into topic_members select * from m_df"); con.unregister("m_df")
    con.execute(GRAPH)
    for t, d in (("point_index", pi), ("knn", kn), ("knn_exact_sample", ke)):
        cols = ", ".join(d.columns)
        con.register("t_df", d); con.execute(f"insert into {t} ({cols}) select {cols} from t_df"); con.unregister("t_df")
    con.execute("insert into map_meta (run_id, created, run_unix, n_points, month0, n_months, months, categories, umap_version, "
                "pynndescent_version, knn_short_rows, knn_recall14, knn_bridge_agree, knn_seed, mode, n_added, base_run_id) "
                "values (?,?,?,?,?,?,?,?,?,?,?,?,?,0,'full',0,?)",
                [run_id, now.replace(tzinfo=None), run_unix, n, months[0], len(months), json.dumps(months), json.dumps(cats),
                 umap.__version__, pynndescent.__version__, short, recall, agree, run_id])
    con.execute("commit")
    print(f"run id {run_id}: wrote point_index ({n}), knn ({len(kn)}), knn_exact_sample ({len(ke)}), map_meta", file=sys.stderr, flush=True)

    out_bin = points_path(); out_bin.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_bin.with_suffix(".bin.tmp")
    tmp.write_bytes(encode_points(xy, month, [labels[0], labels[1], labels[2]], cat, m0.year * 100 + m0.month, len(months), len(cats), run_unix))
    os.replace(tmp, out_bin)
    (out_bin.parent / "points.ids").unlink(missing_ok=True)  # dropped by the design (amendment 5); never serve a stale one
    print(f"wrote {out_bin} ({out_bin.stat().st_size / 1e6:.2f} MB)", file=sys.stderr, flush=True)

    hover = (df.title + " [" + df.primary_cat + ", " + sub.dt.strftime("%Y-%m") + "] arXiv:" + df.id).values
    plot = datamapplot.create_interactive_plot(
        xy, layers[0], layers[1], layers[2], hover_text=hover,  # datamapplot wants finest first
        title="undercurrent: arXiv CS",
        sub_title=f"{n:,} papers, {sub.min():%Y-%m} to {sub.max():%Y-%m}",
        histogram_data=sub, histogram_n_bins=sub.nunique(), histogram_settings={"histogram_title": "submitted"},
        enable_search=True, darkmode=True, inline_data=True)
    out_html = pathlib.Path(a.out) if a.out else (report_dir() / "map.html")
    out_html.parent.mkdir(parents=True, exist_ok=True)
    plot.save(str(out_html))
    print(f"done: {out_html} ({out_html.stat().st_size / 1e6:.0f} MB)")


if __name__ == "__main__":
    main()
