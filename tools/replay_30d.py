#!/usr/bin/env python3
"""30-day historical replay harness for incremental daily map projection (Astra P1.2).

Strictly READ-ONLY against --db (defaults to production data/radar.duckdb).
Writes only to --work-dir (default /tmp/uc-replay-30d): replay_summary.json and replay_report.md.

Splits embedded papers into:
  - base:     papers with authoritative created <= as_of - days (minus --inject-delayed held-out papers)
  - arrivals: papers from the last --days days, replayed day-by-day so each day appends into the
              growing index and later days can match earlier arrivals (measuring cumulative drift),
              plus --inject-delayed out-of-order delayed papers (id < max(base.id)) injected mid-replay.

Usage:
  .venv/bin/python tools/replay_30d.py --max-base 20000 --work-dir /tmp/uc-replay-smoke
  .venv/bin/python tools/replay_30d.py --max-base 50000
  .venv/bin/python tools/replay_30d.py --full --work-dir /tmp/uc-replay-full
"""
import argparse, datetime as dt, gc, json, pathlib, resource, sys, time
import duckdb, numpy as np

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from radar.links import bridge_pairs
from radar.map import K, exact_top_against, place_incremental
from radar.paths import db_path


def peak_rss_mb():
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # macOS reports ru_maxrss in bytes; Linux reports kilobytes
    return rss / (1024 * 1024) if sys.platform == "darwin" else rss / 1024.0


def run_replay(args):
    t_start = time.perf_counter()
    db_file = pathlib.Path(args.db).expanduser().resolve() if args.db else db_path()
    work_dir = pathlib.Path(args.work_dir).expanduser().resolve()
    work_dir.mkdir(parents=True, exist_ok=True)

    duck_cfg = (
        {"memory_limit": "768MB", "threads": 4, "preserve_insertion_order": "false"}
        if args.full
        else {"memory_limit": "128MB", "threads": 1, "preserve_insertion_order": "false"}
    )
    con = duckdb.connect(str(db_file), read_only=True, config=duck_cfg)
    try:
        meta_row = con.execute(
            "select run_id, bridge_T, n_points from map_meta order by created desc limit 1"
        ).fetchall()[0]
        run_id, T = str(meta_row[0]), int(meta_row[1] or 5)

        today_d = dt.date.today()
        as_of_row = con.execute(
            "select max(p.created) from point_index pi join papers p using(id) "
            "where p.created is not null and p.created <= ? "
            "and (p.submitted is null or datediff('day', p.submitted, p.created) <= 60)",
            [today_d],
        ).fetchall()[0]
        as_of = as_of_row[0]
        if isinstance(as_of, dt.datetime):
            as_of = as_of.date()
        cutoff = as_of - dt.timedelta(days=args.days)

        # Fetch compact numpy columns (avoids pandas object overhead)
        cols = con.execute(
            "select pi.row, pi.id, pi.l0, pi.l1, pi.l2, pi.x, pi.y, "
            "case when p.created is not null and p.created <= ? "
            "     and (p.submitted is null or datediff('day', p.submitted, p.created) <= 60) "
            "     and p.created > ? and p.created <= ? "
            "     then datediff('day', ?, p.created) else 0 end as arr_day "
            "from point_index pi join papers p using(id) order by pi.row",
            [today_d, cutoff, as_of, cutoff],
        ).fetchnumpy()
        n_total_db = len(cols["row"])
        all_rows = np.asarray(cols["row"], np.int32)
        all_l0 = np.asarray(cols["l0"], np.int16)
        all_l1 = np.asarray(cols["l1"], np.int16)
        all_l2 = np.asarray(cols["l2"], np.int16)
        all_x = np.asarray(cols["x"], np.float32)
        all_y = np.asarray(cols["y"], np.float32)
        arr_day = np.asarray(cols["arr_day"], np.int16)
        all_ids = cols["id"]

        arr_rows = all_rows[arr_day > 0]
        base_pool = all_rows[arr_day == 0]

        rng = np.random.default_rng(args.seed)
        if not args.full and args.max_base and len(base_pool) > args.max_base:
            base_pool = np.sort(rng.choice(base_pool, size=args.max_base, replace=False).astype(np.int32))
        if not args.full and args.max_arrivals and len(arr_rows) > args.max_arrivals:
            arr_rows = np.sort(rng.choice(arr_rows, size=args.max_arrivals, replace=False).astype(np.int32))

        # Hold out --inject-delayed older papers (id < max(base.id)) to test P0.1 out-of-order safety
        base_ids_list = [str(all_ids[r]) for r in base_pool.tolist()]
        max_base_id = max(base_ids_list)
        eligible_delay = np.array(
            [r for r, pid in zip(base_pool.tolist(), base_ids_list) if pid < max_base_id],
            dtype=np.int32,
        )
        n_delay = min(args.inject_delayed, max(0, len(eligible_delay) // 10))
        delayed_rows = np.sort(rng.choice(eligible_delay, size=n_delay, replace=False).astype(np.int32)) if n_delay > 0 else np.array([], np.int32)
        delayed_set = set(delayed_rows.tolist())
        base_rows = np.array([r for r in base_pool.tolist() if r not in delayed_set], dtype=np.int32)
        del base_ids_list, cols

        # Group arrivals + injected delayed papers by simulated day 1..args.days
        day_buckets = {d: [] for d in range(1, args.days + 1)}
        for r in arr_rows.tolist():
            d_idx = max(1, min(args.days, int(arr_day[r])))
            day_buckets[d_idx].append(r)

        inject_days = [max(1, min(args.days, d)) for d in (5, 12, 20, 27)]
        for i, r in enumerate(delayed_rows.tolist()):
            day_buckets[inject_days[i % len(inject_days)]].append(r)

        # Order eval_rows chronologically by simulated day so work_V needs ZERO copies!
        eval_rows_list = []
        day_counts = []
        for d_idx in range(1, args.days + 1):
            b = day_buckets[d_idx]
            eval_rows_list.extend(b)
            day_counts.append((d_idx, len(b)))
        eval_rows = np.array(eval_rows_list, dtype=np.int32)

        # Ground-truth full-graph 14-NN ONLY for eval_rows to compute exact ground-truth bridge decisions
        con.execute("create temp table _eval_rows (row integer)")
        con.executemany("insert into _eval_rows values (?)", [(int(r),) for r in eval_rows.tolist()])
        gt_knn_df = con.execute(
            "select k.row, k.rank, k.nbr from knn k join _eval_rows e on e.row = k.row"
        ).fetchnumpy()
        eval_pos = {int(r): i for i, r in enumerate(eval_rows.tolist())}
        K_gt = np.full((len(eval_rows), K), -1, np.int32)
        if len(gt_knn_df["row"]):
            r_min = int(gt_knn_df["rank"].min())
            for rr, rk, nb in zip(gt_knn_df["row"].tolist(), gt_knn_df["rank"].tolist(), gt_knn_df["nbr"].tolist()):
                col = int(rk) - r_min
                if 0 <= col < K:
                    K_gt[eval_pos[int(rr)], col] = int(nb)
        gt_l1_full = all_l1.astype(np.int32)
        gt_br, gt_c1, gt_c2, _, _ = bridge_pairs(gt_l1_full, K_gt, T, own=gt_l1_full[eval_rows])
        gt_bridge_map = {
            int(r): (int(gt_c1[i]), int(gt_c2[i])) if bool(gt_br[i]) else None
            for i, r in enumerate(eval_rows.tolist())
        }
        del gt_knn_df, K_gt, gt_l1_full

        # Fetch vectors via streaming Arrow batches (zero SQL sort buffer, zero 490k Python dict!)
        needed_rows = np.concatenate([base_rows, eval_rows]).astype(np.int32)
        con.execute("create temp table _need_ids (ord integer, id varchar)")
        con.executemany(
            "insert into _need_ids values (?,?)",
            [(i, str(all_ids[r])) for i, r in enumerate(needed_rows.tolist())],
        )
        del all_ids

        n_base = len(base_rows)
        n_eval = len(eval_rows)
        cap = n_base + n_eval
        work_V = np.empty((cap, 768), dtype=np.float32)
        filled = 0
        reader = con.sql(
            "select n.ord, e.vec from _need_ids n join embeddings e using(id)"
        ).to_arrow_reader(batch_size=2048)
        for batch in reader:
            ords = batch.column(0).to_numpy(zero_copy_only=False)
            vecs = np.asarray(batch.column(1).flatten(), dtype=np.float32).reshape(len(ords), -1)
            if vecs.shape[1] != work_V.shape[1]:
                work_V = np.empty((cap, vecs.shape[1]), dtype=np.float32)
            work_V[ords] = vecs
            filled += len(ords)
        assert filled == cap, (filled, cap)
    finally:
        con.close()
    gc.collect()

    work_xy = np.empty((cap, 2), dtype=np.float32)
    work_l = {lv: np.empty(cap, dtype=np.int16) for lv in (0, 1, 2)}

    work_xy[:n_base, 0] = all_x[base_rows]
    work_xy[:n_base, 1] = all_y[base_rows]
    work_l[0][:n_base] = all_l0[base_rows]
    work_l[1][:n_base] = all_l1[base_rows]
    work_l[2][:n_base] = all_l2[base_rows]

    base_xy_orig = work_xy[:n_base].copy()
    base_l1_orig = work_l[1][:n_base].copy()
    xy_min = base_xy_orig.min(axis=0)
    xy_max = base_xy_orig.max(axis=0)
    map_span = float(np.linalg.norm(xy_max - xy_min))

    cur_n = n_base
    t_proj_total = 0.0
    day_stats = []
    pred_bridges = []

    for day_i, m in day_counts:
        if m == 0:
            day_stats.append({"day": day_i, "n_added": 0, "elapsed_s": 0.0})
            continue
        t0 = time.perf_counter()
        V_q = work_V[cur_n:cur_n + m]
        nbr_idx, nbr_dist = exact_top_against(
            work_V[:cur_n], V_q, k=K, q_chunk=args.q_chunk, b_chunk=args.b_chunk
        )
        base_labels_view = {lv: work_l[lv][:cur_n] for lv in (0, 1, 2)}
        xy_new, labels_new = place_incremental(work_xy[:cur_n], base_labels_view, nbr_idx, nbr_dist)

        inc_br, inc_c1, inc_c2, _, _ = bridge_pairs(
            work_l[1][:cur_n].astype(np.int32), nbr_idx, T, own=labels_new[1].astype(np.int32)
        )
        for j in range(m):
            pred_bridges.append((int(inc_c1[j]), int(inc_c2[j])) if bool(inc_br[j]) else None)

        work_xy[cur_n:cur_n + m] = xy_new
        for lv in (0, 1, 2):
            work_l[lv][cur_n:cur_n + m] = labels_new[lv]
        cur_n += m

        dt_s = time.perf_counter() - t0
        t_proj_total += dt_s
        day_stats.append({"day": day_i, "n_added": m, "elapsed_s": round(dt_s, 4)})

    # Verify frozen base invariant & out-of-order delayed arrival invariant
    base_frozen = bool(np.array_equal(work_xy[:n_base], base_xy_orig) and np.array_equal(work_l[1][:n_base], base_l1_orig))
    delayed_placed = sum(1 for r in eval_rows.tolist() if r in delayed_set)

    pred_xy = work_xy[n_base:n_base + n_eval]
    gt_xy = np.column_stack([all_x[eval_rows], all_y[eval_rows]]) if n_eval else np.zeros((0, 2), np.float32)

    disp = np.linalg.norm(pred_xy - gt_xy, axis=1) if n_eval else np.array([0.0])
    out_of_bounds = int(((pred_xy[:, 0] < xy_min[0] - 1e-5) | (pred_xy[:, 0] > xy_max[0] + 1e-5) |
                         (pred_xy[:, 1] < xy_min[1] - 1e-5) | (pred_xy[:, 1] > xy_max[1] + 1e-5)).sum()) if n_eval else 0

    acc = {
        "l0_accuracy": round(float((work_l[0][n_base:] == all_l0[eval_rows]).mean()), 4) if n_eval else None,
        "l1_accuracy": round(float((work_l[1][n_base:] == all_l1[eval_rows]).mean()), 4) if n_eval else None,
        "l2_accuracy": round(float((work_l[2][n_base:] == all_l2[eval_rows]).mean()), 4) if n_eval else None,
    }

    tp = fp = fn = exact_match = 0
    for orig_r, pred_br in zip(eval_rows.tolist(), pred_bridges):
        gt_b = gt_bridge_map.get(orig_r)
        if pred_br == gt_b:
            exact_match += 1
        if pred_br is not None and gt_b is not None and pred_br == gt_b:
            tp += 1
        elif pred_br is not None:
            fp += 1
            if gt_b is not None:
                fn += 1
        elif gt_b is not None:
            fn += 1

    br_prec = tp / (tp + fp) if (tp + fp) else 1.0
    br_rec = tp / (tp + fn) if (tp + fn) else 1.0
    br_f1 = 2 * br_prec * br_rec / (br_prec + br_rec) if (br_prec + br_rec) else 0.0
    br_agree = exact_match / max(n_eval, 1)

    elapsed_total = time.perf_counter() - t_start
    rss_mb = peak_rss_mb()

    summary = {
        "db": str(db_file),
        "run_id": run_id,
        "mode": "full" if args.full else f"subsampled(max_base={args.max_base})",
        "as_of_date": as_of.isoformat(),
        "cutoff_date": cutoff.isoformat(),
        "days": args.days,
        "bridge_T": T,
        "n_total_db": n_total_db,
        "n_base": int(n_base),
        "n_arrivals": int(len(arr_rows)),
        "delayed_injected": int(len(delayed_rows)),
        "delayed_placed_ok": int(delayed_placed),
        "base_rows_frozen": base_frozen,
        "out_of_bounds_count": out_of_bounds,
        "label_agreement": acc,
        "xy_displacement": {
            "median": round(float(np.median(disp)), 4),
            "p90": round(float(np.percentile(disp, 90)), 4),
            "p95": round(float(np.percentile(disp, 95)), 4),
            "max": round(float(np.max(disp)), 4),
            "map_span": round(map_span, 4),
            "median_pct_of_span": round(100.0 * float(np.median(disp)) / max(map_span, 1e-6), 3),
        },
        "bridge_l1_vs_full_graph": {
            "tp": tp,
            "fp": fp,
            "fn": fn,
            "precision": round(br_prec, 4),
            "recall": round(br_rec, 4),
            "f1": round(br_f1, 4),
            "decision_agreement": round(br_agree, 4),
        },
        "performance": {
            "elapsed_total_s": round(elapsed_total, 2),
            "elapsed_projection_s": round(t_proj_total, 2),
            "avg_day_projection_s": round(t_proj_total / max(args.days, 1), 4),
            "peak_rss_mb": round(rss_mb, 1),
        },
        "day_stats": day_stats,
    }

    md = "\n".join([
        "# Undercurrent 30-Day Incremental Replay Report",
        "",
        f"- **DB (read-only):** `{db_file}` (`run_id={run_id}`, `n_total={n_total_db:,}`)",
        f"- **Mode:** `{summary['mode']}` | **Window:** `{cutoff}` -> `{as_of}` ({args.days} days)",
        f"- **Counts:** base `{n_base:,}` | arrivals `{len(arr_rows):,}` | delayed out-of-order `{delayed_placed}/{len(delayed_rows)}`",
        f"- **Invariants:** `base_rows_frozen={base_frozen}` | `out_of_bounds_count={out_of_bounds}`",
        "",
        "## Accuracy & Drift vs Full-Graph Ground Truth",
        "",
        f"- **Cluster agreement:** `L2={acc['l2_accuracy']:.4f}` | `L1={acc['l1_accuracy']:.4f}` | `L0={acc['l0_accuracy']:.4f}`",
        f"- **2D displacement:** median `{summary['xy_displacement']['median']:.4f}` "
        f"({summary['xy_displacement']['median_pct_of_span']:.2f}% of map span `{map_span:.2f}`), "
        f"p90 `{summary['xy_displacement']['p90']:.4f}`, p95 `{summary['xy_displacement']['p95']:.4f}`, max `{summary['xy_displacement']['max']:.4f}`",
        f"- **L1 bridges (T={T}):** precision `{br_prec:.4f}` | recall `{br_rec:.4f}` | F1 `{br_f1:.4f}` | "
        f"decision agreement `{100 * br_agree:.2f}%` (TP={tp}, FP={fp}, FN={fn})",
        "",
        "## Performance",
        "",
        f"- **Peak RSS:** `{rss_mb:.1f} MB`",
        f"- **Total elapsed:** `{elapsed_total:.2f}s` (projection `{t_proj_total:.2f}s`, avg `{t_proj_total / max(args.days, 1):.4f}s/day`)",
        "",
    ])

    json_path = work_dir / "replay_summary.json"
    md_path = work_dir / "replay_report.md"
    json_path.write_text(json.dumps(summary, indent=2) + "\n")
    md_path.write_text(md)

    print(md)
    print(json.dumps({k: v for k, v in summary.items() if k != "day_stats"}, indent=2))
    print(f"\nSaved: {json_path} and {md_path}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=None, help="DuckDB path (opened strictly read-only; default data/radar.duckdb)")
    ap.add_argument("--work-dir", default="/tmp/uc-replay-30d", help="isolated output dir (default /tmp/uc-replay-30d)")
    ap.add_argument("--days", type=int, default=30, help="trailing days to replay (default 30)")
    ap.add_argument("--max-base", type=int, default=50000, help="max base papers for fast validation (ignored with --full)")
    ap.add_argument("--max-arrivals", type=int, default=None, help="optional cap on arrival papers for quick smoke tests")
    ap.add_argument("--full", action="store_true", help="replay all base and arrival papers without subsampling")
    ap.add_argument("--inject-delayed", type=int, default=25, help="out-of-order delayed older papers to inject (default 25)")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--q-chunk", type=int, default=256)
    ap.add_argument("--b-chunk", type=int, default=8192)
    run_replay(ap.parse_args())


if __name__ == "__main__":
    main()
