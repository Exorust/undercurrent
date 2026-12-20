# Undercurrent (`field-radar`) — Deep Audit, UI/UX Review, Product Roadmap & PM Gap Analysis

**Date:** 2026-12-20  
**Repo:** `/Users/chandu/myproj/field-radar` (`Exorust/undercurrent`, official domain locked: **`https://undercurrent.sh`**, `charoori.com/undercurrent/*` -> `301` redirect)  
**Database snapshot audited:** `data/radar.duckdb` (`2.86 GB`, run `20261219T193920Z`, **493,027** harvested papers, **490,684** embedded map points, 21 areas / 114 topics / 359 sub-topics; `site/` = 5,311 files, 116.6 MB uncompressed, 37.7 MB `.tgz`).  
**Status:** Living planning & discussion document. Brand (`undercurrent`) and official domain (`undercurrent.sh`) are now **LOCKED**.

---

## Glossary

| Abbreviation | Full Form | Meaning in This Project |
|---|---|---|
| **CAA** | Certification Authority Authorization | DNS record restricting which certificate authorities may issue TLS certificates. |
| **CS** | Computer Science | arXiv `cs.*` corpus plus `math.NA` (`cs.NA`) and `eess.SY` (`cs.SY`) aliases harvested since November 2023. |
| **DNSSEC** | Domain Name System Security Extensions | Cryptographic signing of DNS records. |
| **HDBSCAN** | Hierarchical Density-Based Spatial Clustering of Applications with Noise | Three-scale clustering in `radar/map.py` (level 2 = 21 areas, level 1 = 114 topics, level 0 = 359 sub-topics). |
| **kNN** | k-Nearest Neighbors | Precomputed 14-neighbor cosine graph (`knn` table, 6.87M rows) in 768-d SPECTER2 space. |
| **MCP** | Model Context Protocol | Protocol exposing tool endpoints to external coding agents (`mcp/api/mcp.js` remotely, `radar/mcp_local.py` locally). |
| **OAI-PMH** | Open Archives Initiative Protocol for Metadata Harvesting | Bulk XML harvester in `radar/harvest.py` (superseded for recent papers by `radar/harvest_api.py`). |
| **RDAP** | Registration Data Access Protocol | Official ICANN registry lookup protocol used to verify live domain availability (`HTTP 404` = available). |
| **S2** | Semantic Scholar | Allen Institute for AI API supplying SPECTER2 vectors, citations, `tldr` summaries, venues, and references. |
| **SPECTER2** | Scientific Paper Embeddings using Citation-informed Transformers (v2) | 768-dimensional paper embedding vectors (`embeddings` table, 1.51 GB `float32`). |
| **UMAP** | Uniform Manifold Approximation and Projection | 2D display projection stored in `report/points.bin` (`8.34 MB`, columnar `FRPT` v1). |
| **WCAG** | Web Content Accessibility Guidelines | Accessibility standard (v2.2 Level AA: 4.5:1 text contrast, 3:1 UI contrast, keyboard operability). |

---

## 1. Repository, Codebase & Feature Inventory

### Surfaces & Uncommitted Working Tree
- **Local Workbench (`radar/serve.py`, 1,278 lines)**: Stdlib `ThreadingHTTPServer` at `localhost:8765`, read-only over `radar.duckdb` (~1.8 GB RSS with vectors + 14-NN in memory), writes saved selections and LLM ideas (`claude -p --model sonnet`) to `data/workbench.duckdb`.
- **Static Public Export (`radar/export.py`, 570 lines -> `site/`)**: Calls `serve.py` handlers in-process to precompute JSON + binary shards (`points.bin`, `flags.bin`, `citpct.bin`, `citations.bin`, `centroids-0.bin`, `inst/*.bin`, `country/*.bin`, `papers/0..49.json`) plus two Vercel functions (`mcp/api/mcp.js` for read-only MCP, `mcp/api/ideas.js` for HMAC-signed email/invite gating backed by Vercel Blob). Deployed weekly via `launchd` (`tools/weekly.sh`).
- **Uncommitted Local Work (as of 2026-12-20)**:
  - `radar/mcp_local.py` (190 lines): Local Streamable HTTP MCP server (`POST /mcp`) driving the open browser tab via long-polling (`POST /ui/poll`).
  - Modified: `radar/app.html` (+51 lines for `ucPoll`/`ucRun`), `radar/serve.py` (+19 lines for `/mcp` origin exception + selftest), `radar/export.py`, `radar/landing.html`, `tools/weekly.sh` (`exec` PID fix on line 92).
  - Untracked: `mcp/server.json`, `report/2026-12.md`.

### Feature Matrix

| Capability | Static Web (`site/`) | Local Server (`serve.py`) | Agent MCP (`mcp.js` / `mcp_local.py`) | Current Gaps |
|---|---|---|---|---|
| **490.7k WebGL Map** | Yes (`8.34 MB` `points.bin`) | Yes | Local MCP drives live browser | Fast (~1.19 s first draw on M5 Metal). |
| **3-Level Growth** | `3m`, `6m`, `12m` complete months | Any complete-month window | `list_topics`, `get_topic`, `arriving` | 30-day calendar lag (`2026-11` on Dec 20); no `28d` rolling window. |
| **Bridge & Citation Links** | Top 40 + `>=10`-bridge L1 pairs | All pairs at levels 0, 1, 2 | `links`, `compare`, `show_link` | Citation refs only **51.3%** backfilled (`252.9k / 493k`). |
| **Search & Lasso** | Rising phrases + 50-shard title scan (`65.7 MB` / ~21 MB gz) | Full title + abstract `ILIKE`/`contains` | `search_map`, `highlight_papers` (local) | Static title search fetches all 50 shards on first query. |
| **Institution, Venue & Code Filters** | Lazy binary masks (`flags.bin`, `citpct.bin`, `inst/*.bin`) | `/filterdata`, `/rows` | Not in MCP yet | OpenAlex institutions **99.55%** looked up (`84.6%` known); arXiv comments only **13.6%**. |
| **Cross-Topic Ideas** | 20 precomputed pairs + prompt builder behind `F56` email gate | Live `claude -p` (`<=28` papers, `check_cites`) | `ideas_between` + `novelty_check` | `F56` creates boot-time `401` console error and blocks frictionless agent flows. |

---

## 2. Backend Pipeline, Statistical & Operational Bugs (B1–B7)

| ID | Target File(s) | Root Cause Verified on Dec 19 Run & Live DB | Planned Fix |
|---|---|---|---|
| **B1** | Dirty working tree (`radar/mcp_local.py`, `serve.py`, `app.html`, `export.py`, `landing.html`, `weekly.sh`, `mcp/server.json`) | Uncommitted local-MCP remote control; `_page` is a single global dict so two open localhost tabs steal commands and overwrite state. | Add `tab_id` (most-recently-active tab wins), promote into `pm/FEATURES.md` (`F57`), run `--selftest`, and commit cleanly. |
| **B2** | `radar/hn.py:30` | Missing `AND run_tag = 'live'` pulls 2025 backtest rows written on the same `run_date`, duplicating phrases (`"large reasoning models"` 3×) and crowding out ~22 of the top 40 live phrases (false `0` HN counts in `report/2026-12.md`). | Add `AND run_tag = 'live'` to both the outer `SELECT` and the `max(run_date)` subquery. |
| **B3** | `radar/load_extra.py:42-45`, `radar/venues.py` | S2 `s2_venue` fallback bypasses `venues.py`, splitting `"NeurIPS"` vs `"Neural Information Processing Systems"` (6,945 rows) and EMNLP variants (7,019 rows), marking preprints (`bioRxiv` 129, `medRxiv` 74, `Research Square` 35, `HAL` 9, `Zenodo` 7) and `IEEE Access` (1,055) as `accepted`, and leaking typos (`IEEE/RJS International Conference on Intelligent RObots and Systems 122`) directly into the UI. | Route every `s2_venue` fallback string through `venues.py` canonicalization; reject preprint servers and `IEEE Access`; never force `kind = 'accepted'` on unverified strings. |
| **B4** | `tools/weekly.sh:50-96`, `run_all.sh`, `tools/shot.cjs:32` | (a) `load_extra` crashed at `07:17:35` on Dec 19 with `_duckdb.IOException: Too many open files` (`EMFILE`) under `launchd`'s 256-fd soft limit across 247 Parquet files in `data/raw/`. (b) `enrich --refresh --older-days 6` queues 484k papers and hits `timeout 10800` (3h) at 105k every week, raising failure alerts. (c) `preview.png` capture exits `1` every week because `python3 -m http.server` returns `404` on `../api/ideas/` -> Chrome `console.error` -> `shot.cjs` fails; live Vercel fires `401 Unauthorized` on every unauthenticated page load. | (a) Add `ulimit -n 65536` at the top of `weekly.sh` and `run_all.sh`. (b) Pass `--limit 100000` to `enrich --refresh` so it rotates cleanly over ~5 weeks with exit 0. (c) Remove boot-time unauthenticated `fetch('../api/ideas/')` (store `ideas_count` in `meta.json` or retire `F56`). |
| **B5** | `radar/links.py:114`, `radar/signals.py:32-217`, `radar/map.py:185-241` | (a) `match_phrases` checks `(w, w+'s')`, missing singular mentions of plural S3 winners (`"world-action model"`). (b) Level-0 sub-topics show raw TF-IDF token dumps (`agents, agent, llm, agentic`) and `paper_terms` keeps stuttered n-grams (`vision-language-action models vision-language-action`). (c) Weak stemmer splits `"robot policies"` / `"robot policy"`; blanket digit ban drops `3d`, `4d`, `fp8`, `int4`, `sim2real`; rhetorical phrases (`"does better"`, `"accuracy hides"`, `"models read"`) leak into top-40 S3. (d) `map.py:238-241` reassigns 35%–51% HDBSCAN noise points using **2D UMAP coordinates** instead of 768-d `knn`. | (a) Match singular and plural stems in `match_phrases`. (b) Batched LLM labeling on level-0 clusters (~15 calls, cached by `>=0.70` Jaccard overlap week-to-week) + filter repeated-stem n-grams from `terms`. (c) Handle `-ies`/`-y` in `stem()`, whitelist technical digit tokens, tighten rhetorical-verb filter. (d) Keep true HDBSCAN outliers as `-1` for bridge computation (or test 768-d `knn` reassignment on dev DB with `links --calibrate` + confetti check before shipping). |
| **B6** | `radar/signals.py:174-176`, `radar/serve.py:63-65, 467`, `radar/merge.py:61-87`, `radar/citations.py:33-82`, `radar/backtest.py:34-39`, `run_all.sh:13` | (a) Three conflicting growth formulas (`serve.py` vs `signals.py` zero-prior discontinuity & missing `vol^2` in SE vs `merge.py` omitting `vol` over 5m). (b) `serve.py:467` sums `TM[0][:, :S.E + 1]`, leaking future paper counts on historical windows (`rt < S.E`). (c) `citations.py` zero-citation ties push 1-citation papers in young months to `cit_pct >= 90`; `code_share` divides by all papers including 86.4% null comments. (d) `merge.py` skips `check_cites` and runs 8 serial `claude -p` calls (19m). (e) `run_all.sh` hardcodes stale 2025 backtest cutoffs; `backtest.py` compares scaled `before` against unscaled `later`. | (a) Unify on `((r+1)/(p+1))/vol` and fix Poisson SE to `sqrt(r + vol^2 * p + 1)`. (b) Slice `:rt + 1` in `h_topics`. (c) Mask `cit_pct` for months `<2` months old (or mid-rank ties) and report `code_share` clearly. (d) Add `check_cites` and 4-way parallelism to `merge.py`. (e) Roll backtest cutoffs to include `2026-01-01` and `2026-04-01` with matched counting. |
| **B7** | `radar/backfill_comments.py`, `radar/refs.py`, `radar/export.py`, `README.md`, `mcp/api/mcp.js`, `skills/undercurrent/SKILL.md` | Comments only 13.6% non-null (`84.6k / 490k`, never invoked by `weekly.sh`), depressing `code_share` to `1.59%`; refs at 51.3% (`252.9k / 493k`), advancing only on month roll; `459,249` / `459,000` hardcoded across 5 files (real count `490,684`). | Add bounded weekly backfill passes (1h comments + 2h refs until 100%) + weekly **Hugging Face Daily Papers** fetcher (`hf.co/api/daily_papers`) for upvotes & GitHub links; make paper counts dynamic everywhere. |

---

## 3. UI/UX Audit (Verified via Headless Chrome at `1600×1000`, `1440×900`, `390×844`)

Screenshots from the audit are stored in `/Users/chandu/.gemini/antigravity-cli/brain/8cf42d31-abdd-409c-bf7e-767409e0c92a/scratch/shots/`.

### Scorecard (6 Design Standards)
1. **Design Tokens — 6/10**: Clean Light QM monochrome surfaces (`#ffffff` / `#f7f7f5` / `#1c1c1c`), but `app.html` carries dead/misnamed tokens from 4 prior themes (`--color-green: #1c1c1c`, `--color-orange: #1c1c1c`) and loads `@tailwindcss/browser@4.3.5` at runtime despite ~95% plain CSS.
2. **WCAG AA Contrast — 8.5/10**: Text contrast and `Lightness only` mode pass AA; Connections preset drops growth color encoding into flat monochrome grey/white on grey dots.
3. **Visual Hierarchy — 5.5/10**: Window date string repeats 4× simultaneously; badge labels collide; Inspector overview is a dense wall of multi-line underlined links and raw TF-IDF stems.
4. **Spacing, Rhythm & Layering — 5/10**: `#viewBtn` (`z-index: 10`) overlaps open `#tabs` (`z-index: 9`); convex-hull `A` tags overlap area labels; `2px` vertical padding in Inspector lists.
5. **Laptop & Mobile Rules — 5/10**: `1440×900` MacBooks collapse into a 56px icon rail hiding brand + table labels; `390×844` mobile spends 44% (`371px`) on persistent chrome, inputs `<16px` trigger iOS zoom, 45 controls fall under `44×44px`.
6. **Component Consistency — 6/10**: Phantom `#menuBtn` on desktop; static-mode disabled `Ideas between A and B` button vanishes and renames to email-gated `Ideas with your agent…`; landing page misroutes sub-topics and mislabels `"New links"`.

### Prioritized UI/UX Fix List

#### P0 — Broken Controls, Collisions & Misleading Navigation
- **P0.1 (`radar/app.html:341, 593`)**: Hide `#viewBtn` and `#viewPopover` when `#mapwrap.sheet-open` is active (stops `View` floating over Row 4/5 of open tables).
- **P0.2 (`radar/app.html:295, 695`)**: Remove `#menuBtn` from `#titleControls button:is(.tb,#q1,#q2,#infoBtn,#menuBtn)` so the mobile hamburger button never renders on desktop (`>=701px`).
- **P0.3 (`radar/app.html:1553, 1583-1627`)**: Collision-filter `fixed: true` badge labels against each other with left/right anchor flipping (fixes `④` colliding into `②`); route `slottags` (`A`/`B`) through `computeLabels()` (fixes `A` colliding into `"Reinforcement Learning"`); allow `12px` fallback at fit zoom to unblock `F19.1` (17/21 -> 21/21 areas); hide bare `1..5` circles on `<600px`.
- **P0.4 (`radar/landing.html:276-280, 403-418`, `radar/export.py:117`)**: Export `a["c"]` in `landing.json`; make the arriving sub-topic the bold headline (parent in muted subtext) and link to `map/?topic=0-<c>&win=6`; rename `"New links"` to `"Fastest-growing links"` when 0 rows have `status === 'new'`; add a 1-second fallback timer on `.js .fade` so below-the-fold sections never render blank on un-scrolled captures or anchor jumps.

#### P1 — Hierarchy, MacBook 1440px Ergonomics & Mode Coherence
- **P1.1**: Drop the `#winLabel` strip (reclaims 24px) and duplicate `6 mo ▾` chip inside `#composer`; keep one window picker + CS factor in `#titleControls`; shorten `#legendHead` to `"Topic growth vs all CS"`; unify rounding (`×1.75` everywhere instead of `×1.8` on map vs `×1.75` in Inspector).
- **P1.2 (`radar/app.html:1521-1538, 2445`)**: Restore growth coloring on nodes/edges in Preset 2 (`How topics connect`, passing computed `e.colour` and `node.colour` to deck.gl) and switch right-panel `summaryView()` to list top growing/cross-area links when Preset 2 is active.
- **P1.3 (`radar/app.html:425, 991`)**: Lower `COMPACT` breakpoint from `1499px` to `1279px` so standard MacBook widths (`1440×900`) retain the full sidebar, brand mark, Selections list, and `Topics / Links / Phrases / Ideas` labels (`220px + 340px` leaves `880px` for the map).
- **P1.4**: Clean up Inspector list typography (hover-tinted rows with `6–8px` padding, underline on hover only); unify static-mode idea button (`Ideas with your agent…` disabled until A & B set, instead of teasing `Ideas between A and B`); fix `J5` keyboard tab order at `1440px`.

#### P2 — Mobile (`390×844`) & Load Performance
- **P2.1**: Collapse `#legendBox` (`132px`) to a 1-line tap-to-expand pill on `<700px`; set mobile `<input>`/`<select>` font-size to `16px` (prevents iOS auto-zoom); raise primary mobile tap targets to `>=44×44px`; hide secondary table columns (`area`, `prior`, `At a venue %`, `With code %`, `Cited`) on `<700px`; allow `landing.html` `<h1>` wrapping below `420px`.
- **P2.2 (`radar/app.html:20`)**: Replace remaining Tailwind utility classes with static CSS and remove `@tailwindcss/browser@4.3.5` runtime compiler CDN script.

---

## 4. Product Roadmap — "Stay Current" + `autoresearch` Outer Loop + Loop Interconnections

### Workstream 3: "Stay Current" Engine (Monthly Map -> Weekly Habit)
1. **Rolling 28-Day Window (`28d`)**: Compute trailing 28 days vs prior 28 days from `papers.created` (`harvest_api.py` has exact `YYYY-MM-DD` dates from July 2025 onward), normalized by trailing-28-day CS volume. Eliminates the 30-day calendar-month wait.
2. **Cross-Area Links Filter & "What Shifted This Week"**: Add a `"Cross-area only"` toggle in Links (filtering out same-area siblings like *3D Content Generation ↔ 3D Pose Estimation*, fixing `FRICTION.md #8`), and diff weekly runs to show topics newly crossing `×1.5`, top 5 phrase bursts, and top cross-area bridges.
3. **Stable Medoid Share Links (`pm/SHARE-LINKS.md`)**: Export `anchor_id` per cluster in `topics-*.json` and add a `Copy link` button in every panel (`#t=1.<arxiv_id>`, `#l=1.<id1>.<id2>`, `#p=<arxiv_id>`) so URLs survive weekly UMAP rebuilds.
4. **"My Neighborhood" Personal Radar**: Let visitors paste 1–5 arXiv IDs (their own papers or benchmarks) to pin a home vector on the map and inspect: (a) newest 28-day drops closest to their seeds, (b) adjacent topics growing `>=1.5×` at `0.04–0.08` cosine distance, and (c) new bridge papers crossing into their neighborhood — backed by bookmarkable URL + localStorage + weekly JSON/Atom feed (deferring automated Monday emails until an outbound email sender is chosen).

### Workstream 4: `autoresearch` Outer-Loop & Loop Interconnection Map
Empirical takeaway from `~/myproj/autoresearch-anneal/SYNTHESIS.md` & `~/myproj/autoresearch-for-rahul/SYNTHESIS.md`: inner loops (`karpathy/autoresearch`, `pi-autoresearch`, `autokernel`, `anneal`) are commodity and stall in scalar hyperparameter sweeps after ~20–40 trials; **scheduled outer-loop paradigm shifts** (every 10 trials or 5 consecutive discards) plus **visibility into how trials interconnect** break plateaus.

#### A. Five Zero-Auth Loop-Native MCP Tools (`mcp/api/mcp.js` & `radar/mcp_local.py`)
1. **`unstick_loop({target, bottleneck, tried[], window="28d", require_code=true})`**: Maps the target via `data/topic-index.json`, excludes mechanisms overlapping `tried`, walks rising adjacent + bridge clusters (`0.03–0.08` cosine distance), prioritizes papers with `code_url`, and returns **3–5 single-diff structural hypotheses** (`arXiv:ID`, `code_url`, mechanism, bottleneck fit, risk) in `<200 ms` using cached `tldr` summaries (zero live arXiv calls on the fast path).
2. **`seed_ideas_md({seed_arxiv_ids_or_summary, metric, budget_min=5})`**: Generates a 15-item `ideas.md` backlog (5 recent home-cluster methods, 5 bridge transfers, 5 rising wildcards) formatted for `karpathy/autoresearch` and `pi-autoresearch`.
3. **`audit_wins({kept_rows[]})`**: Morning-after prior-art check over `keep` rows from `results.tsv`, tagging each as `known`, `cross-field transfer`, or `unmatched / potentially novel`.
4. **`analyze_loop_connections({results_tsv, diff_stats?})`**: Parses `results.tsv` / `log.jsonl` / CSV, separates `hyperparam_sweep` from `structural_mechanism`, and returns:
   - `sweep_share` (e.g., *"54% of trials were scalar sweeps"*),
   - `exhausted_clusters` (clusters with `>=3` discards and `0` keeps -> *"stop mutating here"*),
   - `win_bridges` (pairs of `keep` wins `(W_i, W_j)` in different topics connected by untested bridge papers in Undercurrent's 14-NN graph),
   - `unlocked_retries` (earlier discards whose failure tag — `OOM`, `register spill`, `NaN`, `diverged` — was addressed by a later `keep`),
   - `overlap_ablations` (when `git log --numstat` / hunks are provided: `keep` pairs editing overlapping functions/blocks that warrant a leave-one-out check).
5. **`bridge_my_wins({win_a, win_b, bottleneck?})`**: Maps two kept wins into slots `A` and `B`, runs `compare` + `ab_bridges` + `ideas_between`, and proposes 3 concrete compositional diffs merging mechanisms that already worked on the user's codebase.

#### B. Browser "Loop Map" Overlay & Harness Drop-Ins
- **`radar/loop_graph.js` (100% client-side in browser; zero upload of private logs/diffs)**: Tolerant TSV/CSV/JSONL parser with column preview + 2 built-in 1-click sample runs (80-trial nanoGPT run + 60-trial Metal kernel run) for cold-start visitors.
- **Map layers in `radar/app.html`**: Chronological trajectory `PathLayer`, exhausted-zone dashed rings, `W1/W2/W3` win pins, and highlighted **Win-to-Win Bridge Arcs** (`LineLayer` clickable straight into `openEvidence`) + right-panel **"Loop Interconnections"** view (summary strip, untested win bridges with 1-click `Add to ideas.md`, unlocked retries, compact SVG Subsystem × Keep matrix).
- **UI & Templates**: `Download ideas.md` button in Inspector; copy-paste `program.md` scheduled-paradigm-shift block (every 10 runs or 5 discards); presets for `karpathy/autoresearch`, `pi-autoresearch`, `autokernel`, and `anneal`; `log_trial` event in `radar/mcp_local.py` for live split-screen WebGL visualization; controlled overnight Control vs. Treatment A/B benchmark before any public launch.

---

## 5. PM Loop Audit — 11 Gaps Caught & 4 Open Decisions

### Gaps That Must Be Reflected in `pm/FEATURES.md` Before Coding
1. **`28d` vs `points.bin` month-only layout**: `papers.created` has exact daily dates from Jul 2025 onward, but `points.bin` only stores `month`. *Default*: compute `28d` from `papers.created` for Topics/Links/Phrases/Changelog and keep `points.bin` v1 unchanged (optional lazy `recent56.bin` ~80 KB gz for `28d` lassos).
2. **`My Neighborhood` static lookup gap**: No static `id -> row` index (loading 50 shards = 21 MB gz) and pre-Nov-2023 papers are absent. *Default*: lazy prefix-sharded `id -> c0` lookup + tiny Vercel `api/embed-seeds.js` calling S2 `/paper/batch` against cached `centroids-0.bin`.
3. **Free-text-to-topic index gap**: `mcp.js` and browser `loop_graph.js` need a single inverted term/title/alias index (`data/topic-index.json`, `<=200 KB` gz) exported by `export.py`.
4. **arXiv 429 rate-limit trap under overnight loops**: `export.py:21` drops `summary` (`tldr`), forcing `unstick_loop` to hit live arXiv (3s global spacing). *Default*: keep 250-char `tldr`s inside `topic/*.json` and `link/*.json` (`~1.2 MB` gz total, zero first-load impact) so `unstick_loop` runs in `<200 ms` with zero live arXiv calls.
5. **768-d noise reassignment & weekly level-0 LLM label churn**: Reassigning 35%–51% noise in 768-d can shift bridge calibration and create 2D visual confetti; weekly level-0 re-labeling drifts names. *Default*: keep true outliers `-1` for bridges (test on dev DB with `links --calibrate` first) and cache LLM labels across runs by `>=0.70` Jaccard overlap.
6. **`radar/mcp_local.py` multi-tab race**: Add `tab_id` and promote into `FEATURES.md` as `F57`.
7. **Monday email digest has no outbound email provider**: Defer email sending; ship `"My Neighborhood"` with bookmarkable URL + localStorage + weekly JSON/Atom feed first.
8. **`results.tsv` schema variance + cold-start bounce**: Support TSV/CSV/JSONL with metric direction auto-detection + ship 2 built-in 1-click demo runs.
9. **`F50` size budgets for new assets**: Extend `export.py --check` (`topic-index.json <= 200 KB gz`, `loop_graph.js <= 25 KB gz`, first-load delta `<= 20 KB`, `site/ <= 8,000 files`).
10. **Missing user types & journeys in `pm/journeys.md`**: Add **Loop Operator** and **Autonomous Agent** user types and acceptance journeys `J6` (`28d` + My Neighborhood), `J7` (`results.tsv` Loop Map + 0 data upload), and `J8` (MCP `unstick_loop` / `analyze_loop_connections` / `audit_wins` `<2 KB` JSON, `0` hallucinated IDs).
11. **Conflicting existing flows in `pm/`**: Update `pm/FEATURES.md`, `pm/flows/F43.md` (`1440px` rail -> `1279px`), `pm/flows/F56.md`, `F19.1`, and `J5` before dispatching builders.

### 4 Open Decisions (Waiting on User Confirmation)
1. **`F56` Email Gate**: Retire `F56` completely (default) vs. keep `F56` only on the 20 precomputed LLM idea packs while un-gating prompt builder, `Download ideas.md`, and all MCP tools?
2. **`My Neighborhood` retention**: Start with bookmarkable URL + localStorage + RSS/Atom feed (default) vs. wire up an email provider (e.g., Resend) for Monday emails?
3. **HDBSCAN noise points**: Leave true outliers unassigned (`-1`) for bridge math (default, zero 2D confetti) vs. full 768-d `knn` reassignment?
4. **Build cadence**: Update `pm/FEATURES.md` + flows (`F57`–`F62`, `J6`–`J8`) first, then execute Steps 1 -> 2 -> 3 -> 4 sequentially with Chrome + selftest gates (default)?

---

## 6. [PARKED] Naming, Trademark Notes & RDAP-Verified Domain Inventory

*Parked until a final brand name is chosen. All availability statuses below were verified via live official ICANN RDAP servers on 2026-12-20 (`AVAILABLE` = authoritative `HTTP 404`).*

### Key Trademark & Positioning Takeaways
- **Avoid literal `arxiv*` domains** (`arxivcurrent.com`/`.org` are available, but **arXiv®** is a registered trademark prohibiting third-party product/domain names that imply affiliation, and it caps scope to arXiv preprints).
- **Why "Undercurrent" struggles cold**: Opaque metaphor without context in `results.tsv`, HN titles, or MCP registries vs. self-explanatory names like `MLRadar` or `FieldRadar`.
- **Namespace collisions checked**: `FieldRadar` collides in search with existing construction/field-operations software; `MLRadar` has no competing AI research or `autoresearch` platform (`mlradar.com` is registered but has no active ML-research product).

### Verified-Available Candidates (`RDAP HTTP 404`, Dec 20, 2026)

| Category | Available Domains | Notes / Trade-offs |
|---|---|---|
| **ML / Paper Radar (Self-Explanatory)** | **`mlradar.ai`**, `mlradar.dev`, `mlradar.org`, `mlradar.io`, `mlradar.sh`, `mlradar.app` *(only `.com` taken)*<br>**`fieldradar.ai`**, `fieldradar.dev`, `fieldradar.org`, `fieldradar.sh` *(`.com`/`.io` taken)*<br>**`paperradar.ai`**, `paperradar.dev` *(`.com`/`.org` taken)*<br>**`researchradar.ai`**, `researchradar.sh` | `mlradar.ai` (+ `.dev`/`.sh`) is the cleanest transparent pick for both humans and `autoresearch` agents; `fieldradar.ai` collides with construction field-ops software. |
| **Stay Current (`.com` Trio Open)** | **`mlcurrent.com`**, `mlcurrent.org`, `mlcurrent.ai`<br>**`preprintcurrent.com`**, `preprintradar.com`, `topicfront.com` (+ `.org`)<br>**`researchcurrent.ai`**, `researchcurrent.dev`, `researchcurrent.org` | Full `.com` + `.org` + `.ai` lock on `mlcurrent.*`. |
| **`autoresearch` / MCP Explicit** | **`papermcp.com`**, `papermcp.ai`, `papermcp.org`<br>**`xivloop.com`**, `xivloop.org`<br>**`bridgexiv.com`**, `bridgexiv.org`, `methodradar.com`<br>**`autoresearchradar.com`**, `autoresearchmap.com` *(`autoresearch.ai`/`.sh`/`.org`/`.science` taken)* | `autoresearchradar.com` is great as a $10 301 redirect to `/autoresearch`; `papermcp.com` is strong in MCP registries but narrows the visual map. |
| **Keep "Undercurrent"** | **`undercurrent.sh`**, **`undercurrent.science`**, `undercurrent.page`, `undercurrentml.com` *(`.com`/`.ai`/`.dev`/`.org`/`.app` taken)* | Zero repo rename, `.sh` fits CLI/agent culture, but opaque on cold skim. |

### Cutover Checklist (When Ready)
- Canonical apex + `www` `301` -> apex + HTTPS + DNSSEC + `CAA` (`0 issue "letsencrypt.org"`).
- Flip `~/myproj/charoori.com/vercel.json` from `rewrites` to permanent `301` redirects (`/undercurrent/:path*` -> `https://<new-domain>/:path*`).
- Submit new domain to Google Search Console, Bing Webmaster Tools, and Brave Search.

---

## 7. Running Discussion Log

- **2026-12-20 (Audit & Strategy)**: Completed full backend pipeline + `radar.duckdb` audit, Chrome visual review (`1600×1000`, `1440×900`, `390×844`), "Stay Current" + `autoresearch` outer-loop + Loop Interconnection Map design, `pm-method` 11-gap check, and live RDAP check across 140+ domain candidates. Rebrand parked; awaiting decisions on the 4 open PM items before updating `pm/FEATURES.md`.

---

## 8. Two-Part Product Architecture (PM Discussion — 2026-12-20)

### Core Framing: Two Surfaces, One Shared Graph, Zero Duplicated Jobs

The product cleanly splits into **two surfaces** over the same weekly 490k-paper graph:

1. **Surface 1 — The Website** (Visual Discovery, Trust, Loop Debugging & Onboarding)
   - **Primary jobs**:
     - Let a human see what is breaking out (`28d` / `6m`) and what unexpected cross-area bridges are forming in under 30 seconds.
     - Provide spatial intelligence text cannot replicate: 490k-paper density/growth heatmap, lassoing boundaries, institution/venue/code filters, and **client-side `results.tsv` Loop Interconnection Map** (zero upload of private logs).
     - Act as the frictionless onboarding ramp into Surface 2 (1-click `Download ideas.md`, copy-paste `program.md` block, 1-line MCP install).
   - **What the Website should STOP doing**:
     - Stop acting like a gated LLM idea-generation SaaS (`F56` email wall + `401` console errors). Users already pay for Claude Code, Codex, Cursor, or ChatGPT; let *their* agent do synthesis via Surface 2.

2. **Surface 2 — The MCP** (Unified Agent Interface: Remote Default + Local Power Mode)
   - **Critical schema fix**: Currently `mcp/api/mcp.js` (remote) and `radar/mcp_local.py` (local) have **incompatible tool sets and parameter names** (`sort: "papers"` vs `"n"`, `id` vs `c`, `topic_id` vs `topic`; `arriving`/`compare`/`get_papers`/`novelty_check` missing locally). Both MUST share **one identical core tool contract** so a single `program.md` works identically against Remote or Local MCP.
   - **Mode 2A — Remote MCP (`https://<site>/api/mcp/`, zero-install default)**:
     - Works in 5 seconds on Claude Code, Codex, Cursor, and remote cloud GPU boxes (Modal, RunPod) running overnight `autoresearch` loops.
     - Fast path (`<200 ms`, zero live arXiv calls) backed by static `topic-index.json` + cached 250-char `tldr` summaries.
     - Tools: `list_topics`, `get_topic`, `arriving`, `links`, `compare`, `get_papers`, `novelty_check`, `unstick_loop`, `seed_ideas_md`, `analyze_loop_connections`, `bridge_my_wins`, `audit_wins`.
   - **Mode 2B — Local MCP (`localhost:8765/mcp` or lightweight `uvx`/`npx` snapshot runner)**:
     - Exact superset of Remote MCP, adding: (a) full-abstract SQL search + exact 768-d SPECTER2 neighbor queries, and (b) live browser canvas remote control (`show_topic`, `compare_topics`, `show_link`, `highlight_papers`, `log_trial`, `map_state`) for interactive pair-researching and split-screen `autoresearch` visualization.
     - *Distribution note*: Nobody external will run a 3-hour arXiv/S2 harvest to build a 2.86 GB DuckDB just to run Local MCP. If external users want local/offline speed without rate limits, a lightweight `uvx`/`npx` runner pulling only the ~15 MB compact index from the static site is far more realistic than asking them to run `./run_all.sh`.

### Closed Flywheel Between Surface 1 and Surface 2
- **Website -> MCP**: Visitor explores map or drops `results.tsv` -> copies 1-line MCP install + 6-line `program.md` hook.
- **MCP -> Website**: Every MCP tool response (`unstick_loop`, `analyze_loop_connections`, `bridge_my_wins`, `compare`, `get_topic`) includes a stable **medoid `map_url`** (`https://<site>/map/#...`) so when the user reads their agent's morning summary or `results.tsv`, clicking the link opens the Website zoomed straight to those exact bridge papers.

### Open PM Discussion Points (Surface Split)
1. **Unified MCP contract**: Align `radar/mcp_local.py` parameters/tools to match `mcp/api/mcp.js` (keeping browser-drive tools as a local superset).
2. **Precomputed static ideas (`F56`)**: Drop precomputed LLM ideas from the public site completely, OR keep 20 **ungated** showcase packs as live examples of what the MCP produces?
3. **Local MCP distribution**: Treat Remote MCP as the 95% public default (and keep `radar.serve` for your own full-DB local use + contributors), OR also package a lightweight `uvx`/`npx` local MCP over the compact exported snapshot (~15 MB)?
4. **Homepage above-the-fold framing**: Map-first hero with an `Autoresearch / MCP` section below, OR a split two-door hero (*Explore the 490k map* | *Connect your agent / autoresearch loop*)?

---

## 9. Locked Decisions & Deep-Dive Architecture (PM Discussion — 2026-12-20 Round 2)

### Locked Product & Brand Decisions
1. **Brand & Official Domain**: Keep **Undercurrent**; official domain is **`https://undercurrent.sh`** deployed on Vercel (`www.undercurrent.sh` `301` -> apex; `charoori.com/undercurrent/*` `301` -> `https://undercurrent.sh/*`).
2. **Unified MCP Contract**: **Yes** — `radar/mcp_local.py` and `mcp/api/mcp.js` share one identical core schema; local browser-control and custom-lens tools are an additive local superset.
3. **Ideas on Website**: **Keep for now** (fix boot-time `401` console error by putting `ideas_count` in `meta.json`; keep MCP tools and `Download ideas.md` 100% open/ungated).
4. **Lightweight `uvx`/`npx` Local MCP**: **No** — Remote MCP (`https://undercurrent.sh/api/mcp/`) serves external users; full `radar.serve` serves local mode.
5. **Homepage Hero**: **Two-door hero** (*Explore the 490k map* | *Plug into `autoresearch` / MCP*).
6. **Update Cadence**: **Daily updates** instead of monthly/weekly updates.

---

### Deep-Dive A — `autoresearch` Run Tracking & Pop-Open Trace Website UI

**Goal:** Agents call Undercurrent both for **inspiration** (before & during a loop) and **live tracking**, and at any point the user can pop open a rich visual trace in the browser (`https://undercurrent.sh/map/?run=<run_id>` remotely, or `http://localhost:8765/?run=<run_id>` locally).

#### Architecture (Works Identically on Vercel Remote & Local `radar.serve`)
- **Storage**:
  - Remote (`undercurrent.sh`): Vercel Blob (`runs/<run_id>.json`, already provisioned for `api/ideas.js`), keyed by an unguessable 128-bit `run_id` (read capability URL) + separate `run_secret` (write auth returned only to the creating agent; zero user accounts needed; 30-day TTL unless pinned).
  - Local (`radar.serve`): `runs` + `run_steps` tables in `data/workbench.duckdb` (100% private on disk, never uploaded).
- **MCP Lifecycle Tools**:
  1. `start_run({name, goal, metric, direction: "min"|"max", seed_arxiv_ids?, album_id?})` -> creates run, returns `{run_id, run_secret, trace_url: "https://undercurrent.sh/map/?run=<run_id>", initial_ideas}` (and in local mode optionally opens or attaches to the live browser tab!).
  2. `log_step({run_id, run_secret, step, status: "keep"|"discard"|"crash", metric, description, arxiv_ids?, files_touched?})` -> appends step, maps step to cluster/paper via `topic-index.json` (or 768-d locally), classifies `sweep` vs `mechanism`, updates exhausted zones / win-to-win bridges / unlocked retries, and returns `{trace_url, summary, exhausted_alert?, win_bridges?, unlocked_retries?}`.
  3. `get_run({run_id})` -> returns full run state + interconnections for morning-after review or handoff to another agent.
  4. `open_trace({run_id})` -> returns clickable `trace_url` remotely; in local mode pushes `{op: "run", run_id}` over `/ui/poll` (and opens `http://localhost:8765/?run=<run_id>` if no tab is open).
- **Trace Website UI (`?run=<run_id>`)**:
  - Polls run state every 5 s while `active` (stops on `completed` / static replay).
  - **Map canvas**: Chronological path (`PathLayer`), dashed exhausted-zone rings, numbered `W1/W2/W3` win pins, glowing **Win-to-Win Bridge Arcs** (`LineLayer` clickable into bridge papers), and a **"Jump to step N"** timeline scrubber.
  - **Inspector ("Run Trace" view)**: Live metric ratchet sparkline (`val_bpb` / `TFLOP/s`), step ledger with `[arXiv:ID]` provenance links, sweep % vs structural %, untested Win-to-Win Bridges, Unlocked Retries, Subsystem × Keep overlap matrix, and a **"Copy shareable trace link"** button.
- **Privacy guardrail**: Only metrics, status, 1-line descriptions, arXiv IDs, and optional file/function names are stored in remote runs — never raw source code or proprietary diffs.

---

### Deep-Dive B — Importing Paper Lists / Albums From Other Places

**Goal:** Users bring their own paper collections into Undercurrent as first-class **Albums** to visualize coverage, find blind spots/bridges, compare against rising fields, or seed an `autoresearch` run.

#### Supported Import Sources
1. **Paste or Drop File (100% Client-Side, Instant, Private)**:
   - Plain text / Markdown / Slack / notes (regex extracts every `arXiv:YYMM.NNNNN` and `arxiv.org/abs|pdf/...` URL).
   - BibTeX (`.bib`) and RIS (`.ris`) exports from Zotero, Paperpile, Google Scholar, or Overleaf (extracts `eprint`, `arxiv`, `url`, `doi`, or titles).
   - CSV / TSV (including `results.tsv` or `dair.ai` tables).
2. **Public URL Import (Lightweight Vercel Function `api/import-album.js` with Strict Domain Allowlist)**:
   - **GitHub repos / Awesome-* READMEs** (`github.com` / `raw.githubusercontent.com`).
   - **Hugging Face Collections & Daily Papers** (`huggingface.co/collections/...`).
   - **Semantic Scholar reading lists / author pages** (`api.semanticscholar.org`).
   - **alphaXiv / OpenReview public lists** (where public JSON/HTML is reachable without auth).
   - *Security guardrail*: Hard domain allowlist (prevents SSRF), 2 MB response size cap, 8 s timeout, per-IP rate limit.

#### What an Imported Album Unlocks on the Map & in MCP
- Persisted as a named **Album** in the sidebar (`localStorage` on web, `workbench.duckdb` locally) and shareable via compact URL (`#album=<title>&ids=<compressed>`).
- **Graceful coverage handling**: Reports `"38 of 44 papers mapped; 6 are pre-Nov-2023 or non-CS (still kept in your Album list and used for Semantic Scholar centroid embedding)"`.
- **Album Inspector**:
  - Spatial scatter rings + convex hull on the 490k map,
  - **Coverage breakdown** across topics & years,
  - **Blind-Spot Radar**: *"2 fast-growing adjacent topics (`×1.6+`) have 19 bridge papers to your Album that aren't in your list yet"*,
  - **1-click actions**: `Set Album as A` (compare against any rising topic or another Album), `Seed autoresearch ideas.md`, or `Pass album_id into start_run`.

---

### Deep-Dive C — Daily Updates (Two-Cadence Pipeline Architecture)

**Problem with running full `run_all.sh` daily:** Full UMAP + HDBSCAN + `links` + `merge` + `--ideas 20` takes hours, peaks at 8.6 GB RAM, and scrambles 2D coordinates and cluster IDs every run.

#### Solution: Split Into Daily Fast Path (~5 min) + Monthly Full Re-Cluster
1. **Daily Job (`tools/daily.sh` via `launchd` at 04:00, ~3–6 min, <2.5 GB RAM)**:
   - `harvest_api.py --from <3 days ago>`: ~500–800 new arXiv CS papers/day (**~15 s**).
   - `enrich.py --months 1`: SPECTER2 vectors + S2 metadata for ONLY the ~600 new papers (**~15 s**).
   - **Incremental Map Placement (`radar/map.py --incremental`)**:
     - Computes exact 768-d cosine `14-NN` of the ~600 new vectors against the 490k existing vectors in one BLAS matrix multiply (`600 × 768 @ 768 × 490k` = **`<0.5 s`** on Apple Silicon!).
     - Places each new paper at the inverse-distance-weighted `(x, y)` centroid of its 14 nearest neighbors, assigns `l0/l1/l2` by 14-NN majority vote, appends to `point_index`/`knn`/`bridges`/`topic_links`, and rewrites `points.bin` (**~5 s**).
     - **Huge win**: Existing cluster IDs and `(x, y)` coordinates stay **100% frozen and stable all month** — zero layout jitter, zero broken links!
   - `institutions.py` (only new ~600 papers, **~5 s**) + `hf_daily.py` (Hugging Face Daily Papers upvotes + GitHub URLs, **~2 s**) + `load_extra.py` (**~5 s**).
   - Daily `signals.py` (`~90 s`, catches brand-new rising phrases immediately even before a new cluster splits off) + rolling `7d`/`28d` counts + `citations.py` (`~1 s`).
   - Fast `export.py --ideas 0` (reuses cached 20 idea packs, skips regenerating unchanged older shards -> **~45 s**) -> `vercel deploy site --prod --archive=tgz` (**~35 s**).
2. **Monthly Full Rebuild (`tools/monthly.sh`, 1st Sunday of each month)**:
   - Runs full UMAP + HDBSCAN (splitting off genuinely new sub-fields into fresh clusters), caches stable LLM labels via `>=0.70` medoid/Jaccard overlap, runs bounded citation/reference refresh, and regenerates featured idea packs.

---

### Deep-Dive D — Local Version: AI Coding Agent Shaping / Customizing the UI View

**Question:** Can the AI coding agent show a custom view or distinct UI when it opens the local browser?  
**Answer:** **Yes — cleanly, safely, and in two tiers** building directly on `radar/mcp_local.py` + `/ui/poll`:

#### Tier 1 — Declarative Agent Lens (`render_lens` over `/ui/poll`, 85% of use cases, zero broken UI)
Instead of only `show_topic` / `compare_topics`, expose one rich declarative MCP tool **`render_lens(spec)`** that lets the agent reshape the live browser immediately:
- **Custom point styling**: Color/size/opacity per group of arXiv IDs or clusters (e.g., *"dim 99.5% of the map to 3% opacity, color these 146 Weight-Space Programming papers into 4 custom buckets: Benchmarks=blue, Repair=orange, Theory=green, Pruning=purple"*).
- **Custom overlays**: Draw arbitrary labeled arcs between paper/topic groups + place floating callout annotations (`[{x, y, text}]`) on the WebGL canvas.
- **Layout & chrome control**: `chrome: "full" | "focus" | "presentation"` (hides sidebar/composer/legend for clean reading or screen-recording), custom legend title + swatches.
- **Custom Inspector Briefing (`panel`)**: Push a structured right-hand panel (`title`, `subtitle`, `kpis[]`, `markdown_sections[]`, `paper_groups[{label, color, ids[]}]`, `buttons[]`) replacing the default topic template while keeping click-to-zoom interactivity on every paper.

#### Tier 2 — Sandboxed Bespoke Views (`register_view` -> `/views/<slug>`, 15% of use cases, truly distinct UIs)
When you ask the coding agent for a **completely different visualization or layout** (e.g., an interactive `autoresearch` commit DAG, a 2D scatter of Citations vs Code Share, a paper triage Kanban board, or a custom dark editorial brief):
- MCP tool **`register_view({slug, title, html, data, layout: "split" | "fullscreen"})`** writes a self-contained HTML/CSS/JS artifact to `data/views/<slug>.html` (never modifying `radar/app.html` or dirtying git!) and opens it inside a sandboxed `<iframe sandbox="allow-scripts">` pane (`split` = side-by-side with the live 490k map, or `fullscreen` = full tab).
- Expose a tiny `postMessage` bridge (`window.UCBridge`: `flyTo(arxiv_id)`, `highlight(ids[])`, `selectTopic(lv, c)`, `setLens(spec)`) so clicking a node in the agent's custom chart/DAG flies and highlights the real 490k-paper WebGL map live!
- Saved views appear in a local **"Agent Views"** section in the sidebar so you can revisit or delete them anytime.

---

## 10. Finalized Decisions (2026-12-20 Round 3 -> Master Plan)

All remaining PM defaults were resolved and consolidated into the executable plan at `docs/plans/2026-12-20-implementation-plan.md`:
1. **`F56` Email Gate**: Disabled for now — all 20 precomputed website idea packs and `Ideas with your agent…` are open with zero boot-time `401` console errors.
2. **HDBSCAN Noise**: Test 768-d `knn` reassignment vs. unassigned `-1` noise for bridge math on a copied dev DuckDB before locking monthly rebuild behavior.
3. **Remote Trace Guardrails**: Vercel Blob `runs/<run_id>.json` capped `<200 KB`, 30-day TTL, `run_secret` write auth + rate limiting, zero raw code uploaded.
4. **Daily Updates**: Multiple daily `launchd` triggers (`04:00`, `10:00`, `16:00`, `22:00` local time) with AC check and `<20h` success-stamp guard.
5. **Local Agent-Driven UI**: Ship **Tier 1 (`render_lens`)** as the primary architecture; defer Tier 2 (`register_view` arbitrary HTML iframes) to Backlog.

---

## 11. Codex `gpt-6.3-astra` Adversarial Review & v2 Plan Revision (2026-12-20)

Full review saved at `docs/plans/2026-12-20-codex-astra-review.md` (7 P0 blockers, 12 P1 engineering risks, 6 P2 scope cuts). All P0/P1 engineering fixes and 4 recommended P2 trims were accepted by the user and merged into **`docs/plans/2026-12-20-implementation-plan.md` (v2)**:
- **P0 fixes absorbed**: `RADAR_ROOT` full working-dir isolation (`radar/paths.py`), explicit `id -> row` dict replacing `np.searchsorted`, bounded missing-embedding retry queue in `enrich.py`, explicit `links.py` table ownership in daily runs, `as_of_date` + `recent56.bin` daily `28d` model, unified lock + separate publish stamp, and removing 5-second remote Vercel Blob polling (live polling stays local; remote traces are opt-in immutable snapshots).
- **P1/P2 fixes absorbed**: Chunked 14-NN projection + 30-day replay gate, keep `/undercurrent/api/mcp/*` proxy alive during domain cutover, disable `F56` before switching origins, server session `epoch` + per-command acks in `/ui/poll`, start with grounded `find_experiment_evidence` + observed trace facts + client-side paste/drop Albums + minimal ephemeral `render_lens`.
