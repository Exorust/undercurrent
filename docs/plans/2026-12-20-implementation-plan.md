# Undercurrent (`undercurrent.sh`) — Master Product & Engineering Implementation Plan (v2)

**Date:** 2026-12-20 (v2 — revised after Codex `gpt-6.3-astra` adversarial review)  
**Repo:** `/Users/chandu/myproj/field-radar` (`Exorust/undercurrent`)  
**Production Domain:** `https://undercurrent.sh` (Vercel project `undercurrent`; human pages `charoori.com/undercurrent/*` -> `301`; `/undercurrent/api/mcp/*` proxy rewrite preserved during migration)  
**Companion Documents:**
- Full Audit & Discussion Archive: `docs/plans/2026-12-20-review-and-roadmap.md`
- Codex `gpt-6.3-astra` Adversarial Review: `docs/plans/2026-12-20-codex-astra-review.md`

**Status:** Finalized v2 Plan — Executing Phase 0 & Phase 1 via parallel disjoint agents.

---

## Glossary

| Abbreviation | Full Form | Meaning in This Plan |
|---|---|---|
| **AC** | Alternating Current | Wall-power check used by scheduled laptop jobs so heavy runs skip on battery. |
| **API** | Application Programming Interface | HTTP or MCP interface exposed by Vercel functions or local `radar/serve.py`. |
| **BLAS** | Basic Linear Algebra Subprograms | Hardware-accelerated matrix multiplication used for chunked daily 14-NN projection. |
| **CAA** | Certification Authority Authorization | DNS record restricting which certificate authorities may issue TLS certificates. |
| **CDN** | Content Delivery Network | Vercel edge cache layer serving static site assets. |
| **CS** | Computer Science | arXiv `cs.*` corpus plus `math.NA`/`eess.SY` aliases harvested since Nov 2023 (493,027 papers). |
| **DNSSEC** | Domain Name System Security Extensions | Cryptographic signing of DNS records for `undercurrent.sh`. |
| **HDBSCAN** | Hierarchical Density-Based Spatial Clustering of Applications with Noise | Three-scale clustering in `radar/map.py` (21 areas, 114 topics, 359 sub-topics). |
| **JSON** | JavaScript Object Notation | Structured payload format for static shards, MCP responses, and run traces. |
| **kNN** | k-Nearest Neighbors | 14-neighbor cosine graph (`knn` table) in 768-dimensional SPECTER2 space. |
| **LLM** | Large Language Model | Model used for cluster naming and local idea generation (`claude -p`). |
| **MCP** | Model Context Protocol | Standard tool/prompt interface for external coding agents and `autoresearch` loops. |
| **PM** | Product Manager | Spec-first verification process (`pm/FEATURES.md`, `pm/flows/`, `pm/journeys.md`). |
| **RAM** | Random Access Memory | Memory budget on the 32 GB Apple Silicon M5 host. |
| **S2** | Semantic Scholar | External API supplying SPECTER2 embeddings, citations, `tldr` summaries, venues, and refs. |
| **SPECTER2** | Scientific Paper Embeddings using Citation-informed Transformers (v2) | 768-dimensional vector representation for every mapped paper. |
| **SSRF** | Server-Side Request Forgery | Vulnerability avoided by keeping Album import client-side in v1. |
| **TTL** | Time-To-Live | Cache or retention duration. |
| **UI / UX** | User Interface / User Experience | Visual layout, interactions, accessibility, and ergonomics of the website and local app. |
| **UMAP** | Uniform Manifold Approximation and Projection | 2D display layout generated monthly and held frozen across daily incremental updates. |
| **URL** | Uniform Resource Locator | Web address, including stable medoid share links and trace links. |
| **WCAG** | Web Content Accessibility Guidelines | Accessibility standard (v2.2 Level AA: 4.5:1 text contrast, keyboard navigation). |
| **WebGL** | Web Graphics Library | GPU-accelerated deck.gl renderer for the 490,684-paper scatter map. |

---

## Locked Product & Engineering Decisions (Incorporating All Astra P0/P1 Fixes & P2 Trims)

| Decision Area | Locked v2 Choice |
|---|---|
| **Brand & Domain** | Keep **Undercurrent**. Deploy to Vercel at **`https://undercurrent.sh`** (`www` `301` -> apex). Redirect human pages at `charoori.com/undercurrent/*` with `301`, **keeping `/undercurrent/api/mcp/*` proxy rewrite alive** so existing MCP installs never break (`P1.6`). |
| **Working-Dir Isolation (`P0.5`)** | Central `radar/paths.py` honoring `RADAR_ROOT` so experiments, dry runs, and noise benchmarks physically isolate DB, `data/raw/`, markers, `report/points.bin`, `site/`, locks, and stamps. |
| **Unified Lock & Atomic Publication (`P0.6`)** | One exclusive pipeline lock recognized by `serve.py` and all scheduler scripts (`run_all.sh\|weekly.sh\|daily.sh\|monthly.sh`); separate build vs. publish stamps (`UC_NO_DEPLOY=1` never touches prod stamp); staged atomic export. |
| **Disable `F56` Email Gate** | Disable `F56` **before** domain cutover (`P1.6`). Export `site/data/ideas.json` publicly, put `ideas_count` in `meta.json`, remove boot-time `fetch('../api/ideas/')` (`401` gone, `shot.cjs` fixed), and un-gate all 20 idea packs + `Ideas with your agent…`. |
| **Intra-Month Identity (`P0.1`)** | Append-only row IDs within a monthly snapshot; replace order-dependent `np.searchsorted` in `serve.py` with an explicit `id -> row` dict so delayed embeddings never violate assertions or corrupt selections. Monthly rebuilds may renumber cleanly (all persisted user state keyed by arXiv ID). |
| **Delayed Embeddings (`P0.2`)** | Add bounded missing-embedding retry queue in `radar/enrich.py` (never let NULL `s2_meta` permanently exclude unindexed new papers) + single transaction covering `s2_meta` and `embeddings` + per-cohort coverage reporting. |
| **Daily Pipeline & `28d` Model (`P0.3`, `P0.4`, `P1.1–P1.3`)** | Chunked exact 14-NN projection (reusing `map.py:100-111`, respecting `<2.5 GB` RAM), explicit ownership/update of every `links.py` table + matching `snapshot_id`, explicit `as_of_date` + trailing 56-day daily counts + `recent56.bin` sidecar separate from complete-month windows, overlapping arXiv watermark (covering Thu->Sun announcement lag), single unified scheduler (removing old weekly plist), gated by a **30-day historical replay** before enabling `launchd`. |
| **Remote vs. Local Traces (`P0.7`, `P1.10`)** | **Live 5-second trace polling is LOCAL only** (`localhost:8765` + `workbench.duckdb`, zero cloud cost) plus 100% browser-only `results.tsv` replay. Remote `undercurrent.sh` traces are **opt-in immutable snapshot links** (manual refresh, zero 5s Blob polling so Vercel Hobby Blob 10k-ops/mo limit is never exhausted). |
| **`autoresearch` MCP v1 (`P1.8`, `P1.9`, `P2.1–P2.3`)** | Separate `snapshot_id` from `experiment_id`, fix `readOnlyHint` annotations, ship a compact pre-joined evidence index (preserving `code_url` with honest fallback when scarce), start with **`find_experiment_evidence` + `start_run` / `log_step` / `open_trace`** logging observed facts and explicit `arxiv_ids` provenance, and validate in a **controlled paired multi-run experiment** before expanding to extra inference tools. |
| **Album Import v1 (`P1.11`, `P2.4`)** | Client-side paste/drop of normalized arXiv IDs (from raw text, Markdown, `.bib`, `.ris`, `.csv`, `.tsv`) reusing existing Selections machinery, reporting mapped / duplicate / pending / unresolved counts honestly. Server-side `api/import-album.js` URL fetcher and Blind-Spot Radar deferred until demand is proven. |
| **Local Agent Lens v1 (`P1.12`, `P2.5`)** | Fix `/ui/poll` with server session `epoch`, `tab_id`, per-command acknowledgments, and tab readiness. Ship a **minimal ephemeral Tier 1 `render_lens`** (title, plain-text briefing, up to 3 colored paper groups reusing existing selection/evidence UI). Custom arcs, Markdown, chrome modes, saved Agent Views, and Tier 2 HTML iframes deferred to backlog. |
| **HDBSCAN Noise Handling** | Benchmark unassigned (`-1`) noise vs. 768-d `knn` reassignment inside an isolated `RADAR_ROOT` copy before locking monthly rebuild behavior. |

---

## Feature & Journey Spec Delta (`pm/`)

- **Updated existing features**:
  - `F19`: 12px fit-zoom fallback (`21/21` areas) + badge/slot collision filtering.
  - `F43`: Lower `COMPACT` breakpoint from `1499px` to `1279px` across CSS & JS so `1440px` MacBooks retain the full sidebar.
  - `F50`: Enforce archive `.tgz` size, file count (`<= 8,000`), cold-page transfer, and lazy index budgets (`export.py --check <dir>`).
  - `F56`: Email gate disabled; `ideas.json` exported publicly; `ideas_count` in `meta.json`; zero boot `401`.
- **New features**:
  - **`F57` — Reliable Local MCP & Multi-Tab Control**: Server session `epoch`, `tab_id` routing, per-command acks, and aligned core MCP contract across local and remote (`snapshot_id` vs `experiment_id`).
  - **`F58` — Isolated Two-Cadence Daily Pipeline**: `RADAR_ROOT` isolation, unified coordinator lock, bounded missing-embedding retries, chunked daily 14-NN projection + consistent `links` update, overlapping arXiv watermark, and 30-day replay gate.
  - **`F59` — Stay Current Engine & ID Resolver**: Explicit `as_of_date` + rolling `28d` daily window + `recent56.bin`, `"Cross-area only"` links toggle, daily/weekly diff summary, and prefix-sharded `id -> row` resolver backing stable medoid share links (`?topic_anchor=`, `?link_anchors=`, `?paper=`).
  - **`F60` — Grounded `autoresearch` Evidence MCP**: Compact pre-joined evidence index (preserving `code_url` and `tldr`), `find_experiment_evidence` tool with honest fallback on sparse code links, and controlled paired evaluation.
  - **`F61` — Local Live Run Trace & Browser `results.tsv` Replay**: `start_run`, `log_step`, `get_run`, `open_trace` backed by `workbench.duckdb` locally + client-side `radar/loop_graph.js` for observed metrics, keeps/discards/crashes, explicit `[arXiv:ID]` provenance, and optional immutable remote snapshot export.
  - **`F62` — Client-Side Paper List / Album Import**: Paste/drop `.bib`/`.ris`/`.csv`/`.tsv`/Markdown/URLs -> exact normalized arXiv IDs mapped via existing Selections UI with explicit mapped/duplicate/pending/unresolved status.
  - **`F63` — Minimal Ephemeral Local Agent Lens (`render_lens`)**: Title, plain-text explanation, and up to 3 colored paper groups over `/ui/poll` reusing existing selection and evidence interactions.
- **New User Types & Journeys (`pm/journeys.md`)**: Loop Operator & Autonomous Agent; `J6` (Stay Current + `28d` + stable medoid links), `J7` (Local Trace & client-side `results.tsv` replay with zero code upload), `J8` (Local & Remote MCP parity + grounded evidence contract).

---

## Revised Phased Execution Plan (Astra-Corrected Ordering)

### Phase 0 — Isolation, Snapshot Safety, Remove `F56` & PM Spec Sync
**Exit criterion:** Failed runs or experiments cannot corrupt production `radar.duckdb`, `report/points.bin`, `site/`, or `weekly.stamp`; `F56` email gate is removed cleanly; baseline tests pass.

1. Add `radar/paths.py` (`RADAR_ROOT` isolation) and wire it into `harvest.py`, `harvest_api.py`, `enrich.py`, `institutions.py`, `refs.py`, `map.py`, `load_extra.py`, `links.py`, `citations.py`, `signals.py`, `merge.py`, `serve.py`, `export.py`.
2. Fix lock & notification bugs (`B4`, `P0.6`): `ulimit -n 65536` in `run_all.sh` and `tools/weekly.sh`; unified lock check in `serve.py` accepting `run_all.sh|weekly.sh|daily.sh|monthly.sh`; `UC_NO_DEPLOY=1` must NOT touch `weekly.stamp`; bounded `--limit 100000` on `enrich --refresh` and clean bounded exit in `refs.py`.
3. Disable `F56` email gate cleanly (`export.py`, `mcp/api/ideas.js`, `radar/app.html`, `mcp/test-ideas.mjs`) so `ideas.json` is public, `ideas_count` is in `meta.json`, boot fires zero `401`/`404`, and `tools/shot.cjs` exits `0`.
4. Sync `pm/FEATURES.md`, `pm/flows/F43.md`, `pm/flows/F56.md`, and `pm/journeys.md`.

### Phase 1 — Domain Cutover (`undercurrent.sh`), Confirmed Backend Fixes & Confirmed UI/UX Fixes
**Exit criterion:** `undercurrent.sh` is live, existing `charoori.com/undercurrent/api/mcp/` clients keep working, confirmed bugs `B1`–`B7` and P0/P1 UI defects are fixed and verified in Chrome across `1600×1000`, `1440×900`, and `390×844`.

1. **Domain Cutover (`P1.6`)**: Attach `undercurrent.sh` + `www.undercurrent.sh` (`301` -> apex) on Vercel; update `~/myproj/charoori.com/vercel.json` to `301`-redirect human pages while **keeping `/undercurrent/api/mcp/*` proxy rewrite alive**; update repo docs, `mcp/README.md`, `mcp/server.json`, `mcp/api/mcp.js`, `skills/undercurrent/SKILL.md`, and dynamic paper counts.
2. **Confirmed Backend Bugs (`B1`–`B6`)**:
   - `radar/mcp_local.py` + `radar/app.html` `/ui/poll`: server `epoch`, `tab_id`, per-command acks (`P1.12`).
   - `radar/hn.py`: `AND run_tag = 'live'` (`B2`).
   - `radar/load_extra.py` + `radar/venues.py`: canonicalize `s2_venue` fallback, drop preprints & `IEEE Access`, stop marking unknown strings `accepted` (`B3`).
   - `radar/serve.py`: replace `np.searchsorted` with explicit `id -> row` dict (`P0.1`), fix historical lookahead `:rt + 1` (`B6b`), unify growth formula `((r+1)/(p+1))/vol`.
   - `radar/signals.py`, `radar/links.py`, `radar/citations.py`, `radar/merge.py`, `radar/backtest.py`: unified growth + Poisson SE, singular/plural `match_phrases`, `-ies`/`-y` stemmer + digit whitelist + stutter n-gram filter, `<2`-month `cit_pct` masking, `merge.py` `check_cites`, `backtest.py` matched counting (mature cutoffs only).
   - `radar/enrich.py`: bounded missing-embedding retry queue + transactional `s2_meta` + `embeddings` write (`P0.2`).
3. **Confirmed UI/UX Fixes (P0, P1 & Mobile Essentials)** *(decoupling speculative Tailwind removal)*:
   - P0: Hide `#viewBtn`/`#viewPopover` when `#mapwrap.sheet-open`; remove phantom desktop `#menuBtn`; collision-filter `fixed: true` badges + `slottags` + `12px` fit-zoom fallback + hide bare `1..5` `<600px`; export `a["c"]` in `landing.json` and fix `landing.html` sub-topic headline/link (`0-<c>`), `"New links"` heading, and 1s `.js .fade` fallback.
   - P1: Safely drop `#winLabel` (updating `app.html:1901-1903`) + duplicate composer window chip + unify `×1.75`; restore Preset 2 node/edge growth colors + Links Inspector view; lower `COMPACT` breakpoint `1499px -> 1279px` across all CSS & JS sites (`434, 518, 575, 991, 2543`); clean Inspector rows & `J5` tab order; ship two-door hero on `landing.html`.
   - Mobile essentials: Collapse `#legendBox` `<700px`, `16px` mobile inputs, `>=44×44px` primary tap targets, hide secondary table columns `<700px`, allow `<h1>` wrap `<420px`.

### Phase 2 — Stable Identity, ID Resolver, Daily `28d` Date Model & Evidence Index (`F59`)
**Exit criterion:** 30-day historical replay produces exact `28d` daily topic & bridge counts, missing embeddings recover cleanly, and medoid links resolve moved/merged/missing states.

1. Implement prefix-sharded `id -> row` static resolver + structured medoid share links (`?topic_anchor=`, `?link_anchors=`, `?paper=`) with moved/merged/missing handling (`P1.5`).
2. Add authoritative `as_of_date`, trailing 56-day daily topic and bridge counts (removing the partial-month exclusion for the dedicated `28d` window), `recent56.bin` sidecar for static browser selections (`P0.4`), `"Cross-area only"` links toggle, and daily/weekly changelog diff.
3. Export compact pre-joined evidence index (`data/topic-index.json`, `<=200 KB` gz) preserving `code_url` and 250-char `tldr` summaries (`P1.8`) and update `export.py:400` / `serve.py:823` asset lists.
4. Run isolated `RADAR_ROOT` HDBSCAN noise benchmark (`-1` vs. 768-d `knn`) with `links --calibrate` + confetti check.

### Phase 3 — Chunked Daily Incremental Projection & Unified Scheduler (`F58`)
**Exit criterion:** 30-day historical replay (including late embeddings, duplicate inputs, missed days, month rollover, and interrupted exports) passes drift, runtime, coverage, and `<2.5 GB` RAM budgets before enabling `launchd`.

1. Implement chunked `radar/map.py --incremental` (reusing `map.py:100-111`, appending within monthly snapshot, updating all `links.py` tables consistently under matching `snapshot_id`).
2. Add `radar/hf_daily.py` (Hugging Face Daily Papers upvotes + GitHub URLs) and overlapping arXiv watermark in `harvest_api.py` (covering Thu->Sun announcement lag and never marking empty ranges permanently done).
3. Replace `com.charoori.undercurrent.weekly.plist` with one unified coordinator (`tools/scheduler.sh` + `com.charoori.undercurrent.daily.plist` with multi-trigger schedule `04:00, 10:00, 16:00, 22:00`, smart post-announcement freshness check, script-side first-Sunday monthly rebuild, and deduplicated notifications by failure category/day).

### Phase 4 — Grounded `autoresearch` Evidence MCP, Local Trace / `results.tsv` Replay & Client-Side Albums (`F60`, `F61`, `F62`)
**Exit criterion:** Paired multi-run controlled evaluation demonstrates measurable value from grounded evidence retrieval; local trace and browser-only `results.tsv` replay work with zero private code uploaded.

1. Unify core MCP schema (`mcp/api/mcp.js` & `radar/mcp_local.py`), separate `snapshot_id` vs `experiment_id`, fix `readOnlyHint` annotations, and ship `find_experiment_evidence` backed by the pre-joined evidence index (with honest sparse-code fallback).
2. Add local run tracking (`start_run`, `log_step`, `get_run`, `open_trace` in `workbench.duckdb`) + client-side `radar/loop_graph.js` for observed metrics, keeps/discards/crashes, explicit `[arXiv:ID]` provenance, and 2 built-in demo runs.
3. Add client-side Album import (`radar/albums.js`: paste/drop `.bib`/`.ris`/`.csv`/`.tsv`/Markdown/URLs -> exact normalized arXiv IDs reusing Selections UI + mapped/duplicate/pending/unresolved breakdown).
4. Run controlled paired multi-run `autoresearch` evaluation (fixed commit, hardware, model, wall-clock budget) before expanding tool surface.

### Phase 5 — Minimal Ephemeral Local Agent Lens (`F63`), Optional Remote Immutable Snapshots & Launch
**Exit criterion:** All `pm/` journeys `J1`–`J8` pass; launch discoverability complete.

1. Ship minimal ephemeral Tier 1 `render_lens` / `clear_lens` over `/ui/poll` (title, plain-text briefing, up to 3 colored paper groups reusing existing selection/evidence interactions, restoring prior map state on clear).
2. Optionally add opt-in immutable remote trace snapshot export (fragment-based capability URL, zero 5s Blob polling, bounded fields, explicit deletion/expiry).
3. Launch discoverability checklist: submit `https://undercurrent.sh` to Google Search Console, Bing Webmaster Tools, and Brave Search; draft X launch post pairing one dense visual with a short hook.
