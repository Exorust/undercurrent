# Undercurrent 30-Day Incremental Replay Report

- **DB (read-only):** `/Users/chandu/myproj/field-radar/data/radar.duckdb` (`run_id=20261219T193920Z`, `n_total=490,684`)
- **Mode:** `full` | **Window:** `2026-11-17` -> `2026-12-17` (30 days)
- **Counts:** base `467,797` | arrivals `22,862` | delayed out-of-order `25/25`
- **Invariants:** `base_rows_frozen=True` | `out_of_bounds_count=0`

## Accuracy & Drift vs Full-Graph Ground Truth

- **Cluster agreement:** `L2=0.9525` | `L1=0.9016` | `L0=0.8417`
- **2D displacement:** median `0.0675` (0.32% of map span `21.40`), p90 `0.3012`, p95 `0.7180`, max `13.6156`
- **L1 bridges (T=5):** precision `0.8596` | recall `0.8372` | F1 `0.8483` | decision agreement `97.10%` (TP=1862, FP=304, FN=362)

## Performance

- **Peak RSS:** `2421.3 MB`
- **Total elapsed:** `138.51s` (projection `96.50s`, avg `3.2168s/day`)
