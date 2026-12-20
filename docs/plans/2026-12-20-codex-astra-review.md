# Adversarial review — Undercurrent implementation plan

**Verdict: Reject as ready for implementation.** Phase 0 is salvageable. Phase 2 needs a fundamental redesign. Phase 3 makes product promises that its proposed inputs cannot support. Phases 4 and 5 should be substantially smaller.

The most dangerous assumption is that the existing application can become incrementally updated by appending new rows. The repository is built around internally consistent, immutable snapshots. Almost every layer relies on that property.

I reviewed the working tree, including the uncommitted changes, all the requested files, the weekly logs, the actual exported site, and ran read-only queries against the 2.7 GB production DuckDB. I also checked current Vercel documentation.

I found **7 P0 blockers, 12 P1 risks, and 6 P2 cuts.**

All references to **Plan** below refer to [the implementation plan](docs/plans/2026-12-20-implementation-plan.md).

---

## What the actual system looks like

The December 19 snapshot gives us a substantially better baseline than the estimates in the plan.

| Measurement | Actual |
|---|---:|
| Papers harvested | 493,027 |
| Papers mapped | 490,684 |
| Missing embeddings | 2,343 |
| December points already mapped | 13,393 |
| December bridge rows | **0** |
| Coarse / medium / fine clusters | 21 / 114 / 359 |
| HDBSCAN noise reassigned | 51% / 35% / 37% |
| Bridge threshold | 5 of 14 |
| Papers with code URLs, entire corpus | 1.59% |
| Static export | 5,311 files, 116.6 MB |
| Actual deployment upload | 37.7 MB |
| Title shards, measured gzip | 20.5 MB |
| Featured idea packs | 20 |
| New level-1 links in the six-month snapshot | **0** |

Sources include `data/log/weekly-2026-12-19.log:6–18,432–458,543–590`, `site/data/manifest.json`, and direct database and exported-file inspection.

The numbers underlying the review are real. The proposed performance improvements remain estimates.

# P0 — Blockers

## P0.1 The incremental algorithm violates a hard database invariant

**Plan 131–134, 152**

The plan says to append new papers to `point_index`, preserve existing rows, and rewrite `points.bin`.

The server explicitly refuses to load that arrangement when IDs arrive out of order.

[radar/serve.py:205–210](radar/serve.py#L205)

```python
assert (np.asarray(pi["row"]) == np.arange(n)).all()
assert n < 2 or (S.ids[1:] > S.ids[:-1]).all(), \
    "rows must be in arXiv id order"
```

This is already a real problem.

I queried the database and found **all 2,343 currently missing embeddings belong to IDs below the maximum mapped ID**.

As soon as delayed embeddings are recovered, appending those papers breaks the assertion.

Removing the assertion makes matters worse. Saved selections use binary search over those IDs.

[radar/serve.py:331–337](radar/serve.py#L331)

```python
pos = np.searchsorted(S.ids, a)
```

An unsorted array can silently restore the wrong selection or report existing papers as missing.

Re-sorting the entire index introduces a different failure. It changes the meaning of every downstream row reference.

- `knn.row` and `knn.nbr`
- `knn_exact_sample`
- `paper_terms`, `phrase_papers`
- `bridges`, `paper_cites`, citation evidence
- Institution and country binaries
- Paper shards and selection rows
- Every typed array in `points.bin`

**Required change:** Decide the identity model before implementing incremental placement. I would keep append-only row IDs within a monthly snapshot and replace order-dependent ID lookup with an explicit ID-to-row index. Monthly rebuilds may renumber everything, with all persisted user state keyed by arXiv ID.

The plan's acceptance test must include inserting yesterday's missing embedding after today's paper.

---

## P0.2 The enrichment pipeline permanently loses exactly the papers daily updates are supposed to surface

**Plan 138–145**

This is the most consequential existing ingestion bug.

[radar/enrich.py:87–109](radar/enrich.py#L87) considers a paper enriched if it has a row in `s2_meta`.

When Semantic Scholar returns nothing, the code deliberately inserts a metadata row containing nulls.

```python
if not p:
    meta.append((pid, None, None, None, None, None))
    continue
```

Subsequent enrichment excludes it.

The refresh path at [radar/enrich.py:44–73](radar/enrich.py#L44) updates citations, venue, and S2 identity. It never inserts a missing embedding.

My database queries found the following.

| Condition | Papers |
|---|---:|
| Metadata exists, embedding missing | 2,343 |
| Missing embedding despite having an S2 ID | 778 |
| Papers created Nov 20–Dec 17 | 22,154 |
| Missing embeddings in that 28-day cohort | 994 |
| Missing share of that cohort | **4.49%** |

The overall 99.5% coverage disguises materially worse coverage among recent papers.

Running enrichment closer to announcement time increases exposure to indexing delays.

There is also a crash-consistency problem. Metadata is inserted at line 105, embeddings at line 109, without a transaction covering both.

**Required change:** Build a retry queue around missing embeddings, with bounded retries and explicit terminal states. Measure coverage by submission cohort and age. Treat a paper becoming mappable as a publication event even when zero new papers were harvested.

---

## P0.3 The proposed daily pipeline omits the stage that makes the application work

**Plan 134–143**

The proposed daily sequence is approximately:

```text
harvest → enrich → incremental map → extras
        → signals → citations → export
```

The existing pipeline explicitly orders the stages differently.

[run_all.sh:49–59](run_all.sh#L49)

```text
signals → backtests → enrich → map → load_extra
        → links → citations → merge → report
```

The missing `links` stage owns much more than its name suggests.

| Derived state | Producer |
|---|---|
| Bridges and aggregate topic links | `radar/links.py:220–235` |
| Topic-month counts | `links.py:237–240` |
| Topic onset and parent assignments | `links.py:241–258` |
| Paper-topic neighborhood shares | `links.py:259–264` |
| Vocabulary and paper-term assignments | `links.py:273–287` |
| Phrase evidence and topic assignments | `links.py:288–299` |
| Citation links and evidence | `links.py:320–336` |
| Snapshot consistency marker | `links.py:438–443` |

The server refuses to load a new map generation without the matching links generation.

[radar/serve.py:205](radar/serve.py#L205)

```python
if meta.get("links_run_id") != S.run_id:
    die(...)
```

There are two obvious outcomes.

1. Generate a new map run ID and export fails.
2. Reuse the previous run ID or manually advance `links_run_id` and publish inconsistent data.

The second outcome is considerably more dangerous.

`topic_links` also has a primary key of `(level, c1, c2, month)`. It cannot simply be appended to when another paper contributes to an existing monthly pair.

**Required change:** Document every derived table, its owner, its freshness requirements, and whether it is recomputed, incrementally maintained, or deliberately frozen. A successful daily pipeline must establish the same consistency guarantees as a successful full pipeline.

---

## P0.4 The rolling 28-day window is incompatible with the current data model

**Plan 147–152**

The plan understates this as a new window computed from `papers.created`.

The entire application uses complete-month semantics.

| Component | Existing behavior |
|---|---|
| `radar/serve.py:132–149` | Accepts `YYYY-MM` and rejects incomplete months |
| `serve.py:191–194` | Calculates the last complete month |
| `serve.py:455–479` | Computes topic growth from monthly arrays |
| `serve.py:521–536` | Aggregates bridge counts by month |
| `radar/links.py:228` | Explicitly excludes the partial month |
| `radar/signals.py:43–49` | Drops the latest month |
| `radar/citations.py:7–8,69–76` | Uses integer month windows |
| `radar/export.py:20,348–349` | Exports only 3m, 6m and 12m |
| `radar/app.html:1169–1184` | Calculates arbitrary selection statistics from month indices |
| `mcp/api/mcp.js:117` | Rejects `28d` |

The current database proves the practical consequence. **13,393 December papers are already mapped, yet December contributes zero bridge rows.**

A new date selector will not fix that.

There is also a provenance problem. [radar/harvest.py:7–9](radar/harvest.py#L7) explicitly documents that historical OAI `created` dates are unreliable. I found 65,965 records with `created` more than 45 days after the ID-derived submission month start. Recent API-harvested dates look substantially cleaner, so a recent-only daily window is feasible.

The companion roadmap at lines 131–132 recognized the need for a `recent56.bin` sidecar. The implementation plan dropped it.

**Required change:** Define an authoritative `as_of_date`, two exact 28-day intervals, daily topic and bridge counts, daily coverage, and a compact row-aligned day sidecar for static selections. Keep month windows separate.

Otherwise the Overview, Links, Album, lasso, and MCP will answer different questions while displaying the same `28d` label.

---

## P0.5 A copied database does not isolate the proposed experiments

**Plan 114, 152**

Do not run the noise benchmark or daily dry run as described without fixing output isolation.

[radar/harvest.py:18–21](radar/harvest.py#L18) supports `RADAR_DB`, but that environment variable changes only the database path.

[radar/map.py:285–289](radar/map.py#L285) always writes:

```python
out_bin = ROOT / "report" / "points.bin"
```

The `--out` option controls the HTML report, not that binary.

Other problems include:

- `radar/harvest_api.py:102–112` writes shared raw completion markers.
- `radar/institutions.py:382–383` independently defaults to the production DB and raw directory.
- `radar/refs.py:30` has its own production default.
- `radar/export.py:559–566` defaults to the real `site/`.
- `radar/serve.py:23–25` allows `RADAR_POINTS`, but the map writer does not honor it.

The existing development database helper samples only 20,000 papers.

A benchmark against that database can replace the production `report/points.bin` with a 20,000-point binary while leaving the 490,684-point production database untouched.

The current client checks binary magic and reads the point count at [radar/app.html:1301–1305](radar/app.html#L1301). It does not validate the binary generation against the fetched metadata there.

**Required change:** Isolate the entire working directory for experiments, including database, raw inputs, markers, reports, export directory, locks, and stamps. Make the production paths verifiably unchanged after a dry run.

This needs to happen **before Phase 1's noise experiment**.

---

## P0.6 The scheduler has multiple independent locks and no atomic publication boundary

**Plan 137–145**

The existing locking architecture is already fragmented.

- `tools/weekly.sh:49–55` acquires `data/weekly.lock` and checks the server PID.
- `run_all.sh:25–36` separately acquires `data/run.lock`.
- `radar/serve.py:162–179` recognizes `run_all.sh` as the pipeline lock owner.
- `tools/weekly.sh:58–84` performs database mutations before `run_all.sh` acquires its lock.
- `tools/weekly.sh:87–109` exports and deploys after that lock has been released.

A particularly nasty failure occurs if `daily.sh` writes its PID into `data/run.lock`. The server checks whether the owning process command contains `run_all.sh`. It can classify the live daily job as stale and remove its lock.

The existing weekly lock directory also survives an unclean termination or power loss.

DuckDB will normally reject incompatible concurrent connections. The larger danger is a partially advanced pipeline, inconsistent derived state, shared output races, or an older deployment finishing after a newer one.

The map commits DuckDB at [radar/map.py:282](radar/map.py#L282), then replaces the binary at lines 285–289. Those operations are individually atomic but have no shared commit boundary.

The exporter has a similar issue.

[radar/export.py:167–173](radar/export.py#L167) renames the current site away, installs the temporary directory, then deletes the old directory.

And `UC_NO_DEPLOY=1` **touches the success stamp** at `tools/weekly.sh:106`. The December 8 log confirms this path was used at line 629.

**Required change:** One scheduler entry point with one exclusive owner covering ingestion through verified publication, including manual runs. Separate acquisition, build, and published-generation records. Stage immutable outputs and preserve the previous known-good release until validation succeeds.

Never let a successful development run advance production freshness.

---

## P0.7 Remote live tracing will exhaust Vercel Hobby Blob allowances under ordinary use

**Plan 53, 170–179**

The five-second polling proposal is economically untenable if implemented using the existing private Blob access pattern.

Current [Vercel Blob Hobby allowances](https://vercel.com/docs/vercel-blob/usage-and-pricing) include:

| Resource | Monthly allowance |
|---|---:|
| Storage | 1 GB |
| Simple operations | 10,000 |
| Advanced operations | 2,000 |
| Blob transfer | 10 GB |

The existing Blob reader explicitly disables caching at [mcp/api/ideas.js:29–36](mcp/api/ideas.js#L29).

At five-second intervals, assuming one uncached Blob read per poll:

| Usage | Reads | Transfer at 200 KB |
|---|---:|---:|
| One viewer, one hour | 720 | 144 MB |
| One viewer, eight hours | 5,760 | 1.15 GB |
| Two viewers, eight hours | **11,520** | 2.30 GB |
| One forgotten active tab, 24 hours | **17,280** | 3.46 GB |
| One viewer, seven days | 120,960 | 24.19 GB |

**One overnight run shared by two people can exhaust the entire monthly simple-operation allowance.**

Vercel documents that exceeding a Hobby Blob allowance can suspend access for 30 days.

Caching introduces the opposite problem. [Blob overwrites can take up to 60 seconds to propagate through the CDN](https://vercel.com/docs/vercel-blob), which undermines a five-second live update promise.

The plan also lacks:

- `finish_run` or an equivalent terminal transition.
- An inactivity expiry mechanism.
- An actual deletion job implementing the 30-day TTL.
- Idempotency for retried `log_step` calls.
- Concurrent-write protection.
- A defined response when the 200 KB ceiling is reached.
- A global storage and operation budget.

**Required change:** Ship local trace persistence and offline replay first. If remote traces are essential, start with explicit immutable snapshot uploads and manual refresh. Introduce live synchronization only after measuring a sustainable read/write model.

---

# P1 — Major risks

## P1.1 The 14-NN memory estimate is mathematically wrong

**Plan 132–134**

For 490,684 existing embeddings using float32:

| Allocation | 500 new papers | 800 new papers |
|---|---:|---:|
| Existing embedding matrix | 1.51 GB | 1.51 GB |
| Full cosine similarity matrix | 0.98 GB | 1.57 GB |
| Subtotal | 2.49 GB | **3.08 GB** |

That excludes normalization, Arrow conversion, DuckDB buffers, Python objects, temporary arrays, and nearest-neighbor selection.

At 800 new papers, the proposed single matrix multiply exceeds the entire memory budget before selecting neighbors.

The repository already contains a chunked exact search implementation at [radar/map.py:100–111](radar/map.py#L100). Reuse its approach, while bounding its intermediate allocations.

The exporter also loads the complete embedding matrix through `serve.load()` at `radar/serve.py:255–261`. Optimizing projection alone cannot guarantee the end-to-end memory ceiling.

**The `<0.5 s` claim is unbenchmarked. The `<2.5 GB` claim contradicts the proposed allocation strategy.**

## P1.2 Exact new neighbors do not produce an exact updated graph

**Plan 134**

The proposed algorithm only updates outgoing neighbors of new papers.

I measured the existing full-rebuild graph, treating December as a hypothetical incremental batch.

| Counterfactual result | Count |
|---|---:|
| Pre-December mapped papers | 477,291 |
| Older papers with at least one December neighbor | **120,908** |
| Older-to-December neighbor edges | 156,270 |
| Older papers with at least five December neighbors | 415 |
| December papers with another December neighbor | 6,727 |

In other words, **25.3% of older papers have a neighbor relationship that an append-only monthly graph could not have captured.**

This does not mean 25.3% of bridge decisions would change. It establishes that the missing reverse-neighbor updates are substantial.

The existing bridge-agreement check is insufficient. `radar/links.py:203–217` evaluates a stored exact sample. Reusing that old sample can produce excellent agreement against an obsolete baseline.

The projection itself introduces additional drift:

- A weighted mean of neighbors on opposite islands lands in empty visual space.
- Duplicate vectors produce zero-distance weighting problems.
- Independently voting for three cluster levels can produce inconsistent assignments.
- Newly projected points becoming neighbors for subsequent projections can amplify errors.
- A genuinely new research area is forced into existing labels until the next rebuild.

I also measured 29,894 papers whose level-1 assignment differs from their fine cluster's majority parent, and 41,260 whose area differs from their medium cluster's majority parent. The existing hierarchy is already imperfect.

**Fix:** Explicitly call the daily graph approximate. Replay historical arrivals and compare daily results with a full rebuild, measuring bridge precision/recall, top-link stability, assignment agreement, projection confidence, and outlier rates.

## P1.3 The calendar schedule will miss batches and generate pointless wakeups

**Plan 137–145**

Four triggers with a 20-hour success guard do not produce four opportunities to fetch fresh announcements.

If the laptop succeeds at 04:00:

| Trigger | Time since success | Result |
|---|---:|---|
| 10:00 | 6h | Skip |
| 16:00 | 12h | Skip |
| 22:00 | 18h | **Skip** |
| Next 04:00 | 24h | Run |

The advertised post-announcement refresh is systematically suppressed.

There is a more serious ingestion hole. [arXiv's announcement schedule](https://info.arxiv.org/help/availability.html) places some Thursday submissions in Sunday's announcement.

If Sunday night is skipped, Monday's `--from <3 days ago>` begins Friday. Thursday submissions can fall outside the query entirely.

`radar/harvest_api.py:107–113` also marks completed date ranges even when they contain zero papers. Today's empty result can suppress another fetch of that exact range.

The weekly logs demonstrate the laptop problem.

- November 20–26 contains seven consecutive battery skips.
- December 15–18 contains four consecutive battery skips.
- December 7's job started at 08:47 and ended December 8 at 09:00.

Apple documents that [calendar jobs missed during sleep run on wake](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/ScheduledJobs.html). Missed intervals are coalesced.

The installed macOS `launchd.plist` manual, lines 475–479, also explicitly says `Day` and `Weekday` match **either** condition. Combining them naïvely will not implement first Sunday.

Finally, the original weekly LaunchAgent is still installed at `~/Library/LaunchAgents/com.charoori.undercurrent.weekly.plist:8–12`.

**Fix:** Schedule one coordinator, retain an overlapping ingestion watermark, make monthly work persistently due until successful, remove the old agent during migration, and deduplicate notifications by failure category and day.

## P1.4 Three to six minutes is a target without an evidence base

Compare the plan to the December 19 log.

| Stage | Plan | Observed Dec 19 |
|---|---:|---:|
| Harvest | 15s | 179s for 14 days |
| Enrich | 15s | 417s for 1,046 papers |
| Institutions | 5s | 458s for 13,637 IDs |
| Signals | 90s | 90s |
| Links | Omitted | 891s |
| Citations | 1s | 1s |
| Export excluding ideas | 45s | Topic generation reached 511s |
| Deploy | 35s | 35s |

Sources `weekly-2026-12-19.log:1–19,249–300,454–479,514–523,582–627`.

The December 8 export completed its topic work in 22 seconds, showing large variability. The long elapsed times may include sleep or external delays, so these are operational observations, not controlled CPU benchmarks.

The companion roadmap also claims that `--ideas 0` skips unchanged older shards. That is false. `radar/export.py:380–493` rebuilds the export directory and rewrites the shards. Only the idea packs are reused.

The proposed `--limit 100000` monthly citation refresh introduces another regression. At current size it takes approximately five monthly passes to cover the corpus, even before failures.

December 19 had 484,325 candidates and stopped after processing 105,000 (`log:35,245–246`). December 7's reference refresh also failed (`log:3017`).

**Fix:** Define independent freshness objectives for papers, embeddings, citations, references, and affiliations. Benchmark normal runs, backlog runs, and delayed upstream APIs separately.

## P1.5 Stable medoid URLs are missing their resolver

**Plan 149, 162, 189**

A medoid is a useful anchor. It is not a stable cluster identity.

After a rebuild:

- The original medoid may belong to a different cluster.
- A cluster may have split or merged.
- Both endpoints of an old link may now belong to one cluster.
- The original bridge evidence may no longer be exported.

Exporting the current medoid in `topics-*.json` does not tell the browser where a *previous* medoid now belongs.

The required ID lookup is scheduled for **Phase 4**, two phases after stable URLs are promised.

There is also a format ambiguity in `#l=1.<id1>.<id2>` because arXiv IDs themselves contain periods.

And only 246 of the current 1,254 six-month level-1 bridge pairs have exported evidence files. `radar/export.py:424–434` deliberately limits them. `radar/app.html:1272` returns a local-only error for missing evidence.

**Fix:** Move ID resolution to Phase 2. Persist original snapshot, level, anchor IDs, and display labels. Define moved, merged, missing, and unavailable-evidence states. Use structured URL parameters.

## P1.6 The domain migration can break every installed remote MCP client

**Plan 91–98**

The companion domain currently proxies API traffic through `../charoori.com/vercel.json:3–8`.

Replacing every rewrite with a permanent `301` risks breaking MCP POST requests.

Vercel's `permanent: true` normally produces `308`. Its [redirect documentation](https://vercel.com/docs/redirects) recommends method-preserving redirects for APIs.

Some MCP clients may refuse cross-origin redirects or lose authorization headers regardless.

The proposed gate checks only the old map's HEAD response and the new MCP endpoint.

It misses:

- Existing MCP installations using the old URL.
- POST initialization and subsequent tool calls through the old endpoint.
- Trailing-slash normalization.
- Query and tour preservation.
- Existing invitation tokens and origin-scoped local storage.
- `mcp/README.md:3–34`, which also contains stale installation URLs.
- `mcp/api/mcp.js:5`, whose default data origin is a separate Vercel hostname.

The apex migration precedes removal of F56. Users who already unlocked ideas can encounter a locked experience again because browser storage is origin-specific.

**Fix:** Keep the old MCP proxy during migration. Redirect human-facing pages separately. Remove F56 before switching website origins. Require an actual initialized tool call through both endpoint URLs.

## P1.7 The Vercel file limit is misidentified; bandwidth is the more immediate threat

The requested 5,000-file concern is based on an outdated limit.

Current [Vercel limits](https://vercel.com/docs/limits) specify 15,000 CLI source files, with `--archive=tgz` available for larger deployments. The documented Hobby CLI upload allowance is 100 MB.

The existing site has **already deployed 5,311 files successfully**.

The actual inconsistencies are:

- `pm/FEATURES.md:91` establishes 10,000 files.
- `radar/export.py:146` checks 10,000.
- The companion roadmap at line 139 proposes 8,000.
- `tools/weekly.sh:103` merely checks uncompressed bytes below 300 MB.
- `tools/weekly.sh:109` uses an archive deployment.
- The actual archive uploaded on December 19 was 37.7 MB.

Those are four different budgets.

Adding a fourth window adds another 494 topic files and additional link files before album indexes, daily evidence, or changelogs.

Bandwidth deserves more attention. [Hobby includes 100 GB of Fast Data Transfer](https://vercel.com/docs/plans/hobby).

I measured `points.bin` at approximately 5.36 MB gzip. The complete paper title shards total another 20.5 MB gzip.

At that size:

- Approximately 18,600 uncached point-file downloads consume 100 GB.
- Approximately 4,880 complete title-index downloads consume 100 GB.
- A user downloading both consumes the allowance in roughly 3,870 such sessions.

These are illustrative upper bounds before other assets and API responses.

**Fix:** Gate actual archive size, file count, cold-page transfer, title-search transfer, and MCP amplification separately. Keep optional indexes lazy.

## P1.8 The `<200 ms` MCP promise ignores the existing remote architecture

**Plan 164–168**

The remote MCP server fetches its own static export over HTTP.

[mcp/api/mcp.js:5–48](mcp/api/mcp.js#L5)

- JSON caching is per warm process, with a ten-minute TTL.
- Centroid caching lasts for the life of the process.
- Paper retrieval downloads entire 10,000-row shards.
- Requests have independent eight-second timeouts.

Across all 114 current level-1 topic files, I measured a median of **nine distinct paper shards** needed to hydrate the existing top-cited and newest evidence for one topic.

The exported topic evidence already contains titles and IDs. Much of the fetching is redundant.

Worse, `papers()` at lines 32–36 discards the exported `code_url`, and `serve.py:303–309` returns the field as `summary`, potentially falling back to the abstract. Simply retaining `tldr` in the exporter does not repair this code path.

The evidence shortage is measurable.

- 39 of 114 topics have **zero** code URLs among their ten newest exported papers.
- The median topic has one.
- 3,103 of the 21,160 mapped papers in the recent 28-day cohort lack an S2 TLDR.

`require_code=true` cannot guarantee three to five credible suggestions from the proposed retrieval path.

The current [Vercel Function limits](https://vercel.com/docs/functions/limitations) allow up to 300 seconds on Hobby with Fluid compute, 2 GB memory, and a default 4.5 MB request body. The practical issue is interactive latency and cold-start amplification, well before the timeout ceiling.

**Fix:** Export a bounded, directly usable evidence index. Measure cold and warm p50/p95 separately. Return fewer suggestions with explicit insufficient-evidence status. Pin all data reads to a consistent snapshot generation.

## P1.9 The proposed MCP contract combines incompatible semantics

**Plan 47, 69, 80, 160–179**

The local and remote interfaces differ materially.

| Behavior | Local | Remote |
|---|---|---|
| Registered tools | 10 | 7 |
| Topic identifier | `c` | `id` |
| Paper-count sorting | `n` | `papers` |
| Window | `from`, `to` | Fixed enum |
| Topic response | Growth and signals | History, terms, papers |
| Comparison | Browser control | Data and evidence |
| Validation | Handwritten | Zod |
| Prompt support | None | `ideas_between` |

Sources `radar/mcp_local.py:78–96,145–186`, `radar/serve.py:448–452`, `mcp/api/mcp.js:116–202`.

Renaming arguments will not produce parity.

More importantly, the remote helper at `mcp/api/mcp.js:125–129` registers **every tool as read-only**. Reusing it for `start_run` and `log_step` misrepresents remote writes to the calling agent.

The API contract also uses `run_id` for two different resources.

- Existing map snapshot ID, automatically injected by `radar/serve.py:902–904`.
- Proposed user experiment ID.

The existing client already sends `X-Run-Id` for snapshot freshness.

Finally, J8's `<2 KB` response requirement conflicts with 15 formatted ideas, full experiment histories, and rich paper evidence.

**Fix:** Define `snapshot_id` and `experiment_id` separately. Specify errors, pagination, provenance, tool annotations, and normalized responses before adding tools. Test parity against identical fixtures. Keep full exports separate from bounded agent responses.

## P1.10 Remote traces create an inadequately specified security boundary

**Plan 53, 171**

A 128-bit read capability is reasonable entropy. It does not resolve disclosure, retention, or abuse.

The current exporter injects Vercel Analytics into the map at `radar/export.py:55–58,388–391`. The map also loads external JavaScript at `radar/app.html:976–977`.

Putting the read capability in `?run=` exposes it to the initial HTTP request, browser history, and potentially telemetry and application logs.

The existing API rate limit uses a process-local `Map` at `mcp/api/mcp.js:204–226`. The ideas endpoint explicitly describes its corresponding limiter as best-effort per warm instance at `mcp/api/ideas.js:38–40`.

Those limits cannot enforce a global Blob spending ceiling.

The write design is also incomplete:

- How does an MCP client dynamically attach a per-run write header?
- The companion roadmap instead passes `run_secret` in tool arguments.
- Where is the secret retained without putting it into agent transcripts or persisted traces?
- What prevents duplicate or out-of-order steps?
- What happens when two agents update the same object?

The installed Blob SDK supports conditional writes using [`ifMatch`](https://vercel.com/docs/vercel-blob/using-blob-sdk). The current ideas storage pattern simply overwrites.

Most importantly, a free-text `description` or `goal` can contain proprietary source, keys, paths, or customer data. Schema filtering cannot substantiate the absolute promise of zero raw code uploads.

**Fix:** Keep remote persistence opt-in. Use fragment-based read capabilities, explicit telemetry redaction, bounded structured fields, hashed write credentials, atomic conditional updates, idempotency keys, enforced expiry, deletion, and global usage limits.

## P1.11 Album importing is an unnecessary general-purpose fetch service

**Plan 187–197**

The URL importer creates an externally accessible server-side fetching capability for a feature that can initially work entirely in the browser.

A hostname allowlist, 2 MB cap, and eight-second timeout leave several requirements unspecified.

Following [OWASP's SSRF prevention guidance](https://cheatsheetseries.owasp.org/cheatsheets/Server_Side_Request_Forgery_Prevention_Cheat_Sheet.html), the design should include:

- Exact HTTPS origin and provider-specific path validation.
- No user credentials or arbitrary ports.
- Redirects disabled by default.
- Validated public destination addresses, including IPv6.
- Limits on streamed, decompressed response size.
- One deadline covering the entire operation.
- No forwarding of caller authorization or cookies.
- Strict content-type handling and safe rendering of imported text.
- Shared request and upstream spending limits.

The larger product flaw is that the plan promises DOI and title matching using an arXiv-ID index.

The `papers` schema at `radar/harvest.py:24–26` has no DOI column. The exported paper shards have no DOI either.

An unresolved reference could be an older paper, a non-CS paper, a delayed embedding, an ambiguous title, or simply an unsupported identifier. Reporting every miss as outside the corpus is false.

The optional embedding endpoint introduces another external dependency, rate limit, and privacy decision while still failing to establish exact identity.

**Fix:** Ship paste/drop with exact normalized arXiv IDs first. Show mapped, duplicate, ambiguous, pending, and unresolved counts. Add individual provider adapters once users demonstrate demand.

## P1.12 A `tab_id` alone will not repair local control

**Plan 105–106, 172, 204–210**

The present implementation has:

- A global command queue.
- One global `_page`.
- One monotonically increasing acknowledgment.
- One error slot.
- A 50-command retention cap.

See [radar/mcp_local.py:13–46](radar/mcp_local.py#L13).

The browser processes a batch and reports only its last `done` value at [radar/app.html:3021–3031](radar/app.html#L3021).

Consequences:

1. Two tabs can execute the same command.
2. A later acknowledgment can make an earlier failed command appear successful.
3. A timed-out command can execute after the agent has retried.
4. A newly opened trace tab intentionally skips queued commands during its initial poll.
5. Background-tab throttling can confuse the 30-second liveness check.
6. Restarting the server resets `_seq`, while existing browser tabs retain their previous sequence.

The 150 ms wait at `app.html:3030` is also a timing guess. It does not establish that the selection finished loading.

**Fix:** Add a server session epoch, explicit target tab, per-command acknowledgments, expiration, and browser readiness. Create the target tab first and wait for registration before sending `open_trace` or `render_lens`.

---

# P2 — Product cuts and simplifications

## P2.1 The autoresearch visualization risks manufacturing insight

**Plan 164–176**

The canonical [autoresearch `program.md`](https://github.com/karpathy/autoresearch/blob/master/program.md) records five fields.

```text
commit  val_bpb  memory_gb  status  description
```

There is no structured mechanism, subsystem, intervention, dependency, paper citation, or experiment lineage.

Consider this perfectly valid trace:

| Experiment | Status | Description |
|---|---|---|
| 1 | keep | Increase learning rate |
| 2 | discard | Change warmup |
| 3 | keep | Reduce batch size |
| 4 | crash | Try larger model |

How exactly does this establish an exhausted research area, unlocked retry, or win-to-win connection through a specific arXiv paper?

It doesn't.

The proposed UI would convert weak text similarity into visually authoritative scientific claims.

Ship observed information first.

- Metric history.
- Keeps, discards, and crashes.
- Experiment descriptions.
- Explicit paper provenance.
- Suggested related papers with confidence and an unknown state.

Only draw research relationships when evidence exists. Treat inferred classifications as suggestions that users can correct.

## P2.2 Five new research tools are premature

`unstick_loop`, `seed_ideas_md`, `audit_wins`, `analyze_loop_connections`, and `bridge_my_wins` substantially overlap.

The proposed architecture also fails to specify **who generates the hypotheses**.

The remote server currently retrieves evidence and supplies prompts. The local application invokes `claude -p`. The plan provides no remote model execution architecture, budget, credentials, or latency allowance for producing mechanistic hypotheses.

A lexical topic index can retrieve candidates. It cannot independently establish that a hypothesis is novel, structurally distinct, or implementable within five minutes.

I would start with one tool:

```text
find_experiment_evidence(
    goal,
    bottleneck,
    tried,
    seed_ids,
    require_code
)
```

Return ranked papers, supporting passages, code links, and explicit retrieval reasons. Let the calling agent synthesize the experiment.

The product advantage is grounded evidence.

## P2.3 The proposed overnight proof cannot establish the claimed benefit

**Plan 214**

One control run and one treatment run are a demonstration, not a convincing evaluation.

Confounders include model variability, initial state, hardware conditions, candidate selection, extra inference budget, and experiment runtime.

Calling `log_step` every ten trials also undermines the advertised chronological trace unless all intervening trials are recorded.

The minimum useful evaluation should fix the starting commit, hardware, model, wall-clock budget, and evaluation metric. Repeat paired runs and measure:

- Best achieved metric.
- Time to first worthwhile improvement.
- Improvement per GPU-hour.
- Incremental agent latency.
- Fraction of cited papers actually relevant.
- Number of suggestions implemented.

Move this experiment **before** building the elaborate trace UI.

## P2.4 Albums should reuse existing selections

The repo already has much of the requested machinery.

- `radar/mcp_local.py:129–135` resolves arbitrary paper IDs.
- `radar/app.html:1191–1204` handles arbitrary static row sets.
- `radar/app.html:1843` supports comparison slots.
- `radar/app.html:3014–3016` highlights rows and builds a hull.
- `radar/serve.py:366–380` persists selections by paper ID.

An Album can initially be a named selection of imported paper IDs.

The proposed `album_id` has no remote meaning when it exists only in browser `localStorage`. The remote MCP server cannot access that storage.

Compact share URLs also need a maximum encoded length and a file export fallback.

And a topic growing 1.5× is not automatically a user's blind spot. It may be intentionally excluded or supported by a tiny denominator.

**Cut:** Separate album persistence, automatic embedding, remote album identity, and Blind-Spot Radar from the first release.

## P2.5 `render_lens` is a second UI framework

**Plan 204–210**

The proposed tool introduces new layers, styling precedence, legends, geometry, annotations, custom navigation, arbitrary Markdown, actions, persistence, and saved-view management.

The current application already has 3,533 lines of HTML and JavaScript, numerous interaction modes, keyboard navigation, filters, two selection slots, and fallback sampling.

Missing design decisions include:

- Which layer wins when filters and lens groups overlap?
- What happens when a selected paper is absent from the 150,000-point fallback sample?
- How are annotations restored after a monthly layout change?
- How are Markdown, links, colors, and actions validated?
- How do users distinguish an agent-generated claim from computed evidence?
- Does clearing a lens restore the previous selection, camera, filters, and layout?
- What stops an excessive number of arcs or labels from freezing the browser?

The existing `highlight_papers` tool handles much of the immediate value.

**Cut to one ephemeral tool** with a title, plain-text explanation, up to three colored groups, and paper IDs. Reuse existing selection and evidence interactions. Defer custom geometry, Markdown, chrome manipulation, and persistent agent views.

## P2.6 Phase 1 mixes launch blockers with speculative redesign

There are real defects worth fixing.

- `radar/app.html:695` conflicts with the desktop menu hiding rule.
- `radar/landing.html:279` says "New links" despite the current snapshot containing zero.
- `radar/export.py:121` omits the arriving subtopic ID.
- `radar/landing.html:389` independently omits the same ID in its fallback.
- `radar/serve.py:467` uses the latest complete month instead of the requested historical endpoint.
- `radar/load_extra.py:39–42` assigns acceptance to unverified S2 venues.

But these do not justify blocking the entire project on Tailwind removal, four-way LLM execution, every mobile refinement, 21/21 label visibility, HDBSCAN recalibration, and a rewritten homepage.

Also, removing `#winLabel` without updating `radar/app.html:1901–1903` causes a null dereference during startup. The compact breakpoint exists across CSS and JavaScript at lines 434, 518, 575, 991, and 2543.

Fix confirmed defects individually. Stop treating unrelated improvements as one release gate.

---

# Verification gates that would give false confidence

Several of the plan's acceptance tests are currently invalid or insufficient.

| Plan assumption | Repository reality |
|---|---|
| `python -m radar.export --check` works | Requires a directory argument, `radar/export.py:561–564` |
| Export check enforces all F50 budgets | Checks several compressed assets and file count only, `export.py:130–147` |
| Public ideas can be enabled without changing tests | `export.py:546–547` explicitly asserts `ideas.json` is absent |
| Existing ideas tests remain valid | `mcp/test-ideas.mjs:43–48,64,97` expects authentication failures |
| `--ideas 0` guarantees 20 packs | `export.py:352–367,469–482` can return zero or preserve stale packs |
| `tools/shot.cjs` proves zero HTTP errors | Lines 33–36 record page and console errors, without a comprehensive HTTP response assertion |
| The screenshot harness validates landing pages | `shot.cjs:36` waits for map-specific `window.__radar.ready` |
| Existing local selftest establishes MCP compatibility | `serve.py:1259` expects exactly ten tools |
| Existing remote tests establish parity | `mcp/test.mjs:66` expects exactly seven tools |
| Adding backtest cutoff dates evaluates them | `run_all.sh:51` invokes `radar.backtest` without passing the cutoff list, while `backtest.py:64` has independent defaults |
| April 2026 is a mature backtest cutoff | The evaluation window is October 2026–March 2027, which is incomplete |
| January 2026 is a mature backtest cutoff | December 2026 is still partial and `backtest.py:32` checks distinct months rather than complete months |
| Level-0 LLM labels are already regenerated weekly | `radar/map.py:240–241` only invokes LLM naming for levels 1 and 2 |

Another important omission is the new JavaScript asset delivery path. `radar/export.py:400` explicitly copies `filter.js`. `radar/serve.py:823–825` explicitly serves it. Neither automatically discovers `loop_graph.js` or `albums.js`.

Likewise, `export.py:176–181` packages the MCP API folder and `package.json`. A future Blob cleanup schedule or Vercel configuration needs explicit packaging.

---

# The phase ordering is wrong

| Current phase | Dependency or sequencing bug |
|---|---|
| **0 — Cutover** | Migrates origins before removing the origin-dependent ideas gate and validating old MCP clients. |
| **1 — Reliability** | Runs an insufficiently isolated database experiment, introduces multiple unrelated behavioral changes, and depends on incomplete verification gates. |
| **2 — Daily pipeline** | Assumes stable row identity, daily aggregation, and snapshot consistency without establishing them. |
| **2 — Stable links** | Requires an ID resolver scheduled for Phase 4. |
| **3 — MCP** | Depends on daily data, missing evidence indexes, unresolved write authentication, and a storage budget that cannot sustain the proposed polling. |
| **3 — Trace UI** | Assumes useful inference from experiment descriptions before proving it. |
| **4 — Albums** | Creates an `album_id` that Phase 3 has no defined way to resolve remotely. |
| **5 — Lens and launch** | Builds the most elaborate UI before running the first controlled product experiment. |

I would replace it with this sequence.

| Revised phase | Deliverable | Exit criterion |
|---|---|---|
| **0** | Snapshot safety, isolated builds, baseline tests, remove F56 | Failed runs cannot alter the published snapshot |
| **1** | Domain migration, old MCP compatibility, confirmed UI fixes | Existing links and installations continue working |
| **2** | Stable identity, delayed-embedding retries, ID lookup, daily date model | Historical replay produces correct and recoverable data |
| **3** | Incremental projection and a single scheduler | Thirty-day replay meets measured drift, runtime and coverage budgets |
| **4** | One grounded evidence tool, local TSV replay, basic album import | Real experiments demonstrate attributable value |
| **5** | Optional remote persistence and minimal agent lens | Proven usage justifies their operational cost |

---

# Top five changes I would make before writing code

1. **Replace the append-only proposal with a versioned snapshot specification.** Define row identity, every derived table, generation consistency, atomic publication, rollback, and recovery from interrupted execution. Make all experiments physically isolated.

2. **Fix ingestion completeness before increasing frequency.** Add delayed-embedding retries, overlapping harvest watermarks, exact daily dates, and per-cohort coverage metrics. Daily publication of incomplete data is a regression.

3. **Require a 30-day historical replay before enabling launchd.** Compare incremental results against full rebuilds. Include late IDs, duplicate inputs, missed days, month boundaries, interrupted exports, overlapping jobs, and failed deploys. Establish measured memory and latency budgets.

4. **Remove remote live polling from the initial launch.** Ship local traces, browser-only TSV replay, and optional immutable shareable snapshots. Require a viable Blob budget, write concurrency model, privacy contract, and expiry mechanism before introducing remote mutation.

5. **Prove the autoresearch incentive before building its visualization platform.** One evidence retrieval tool, one real experiment integration, and one controlled evaluation. Defer the other research tools, general URL importer, and elaborate `render_lens` architecture until that evaluation earns them.

**Review limits:** I verified code, stored data, exported assets, logs, and current platform documentation. I did not modify files, run a production deployment, execute a full rebuild, or benchmark the proposed algorithm on hardware.

**The question to sit with before committing to this roadmap:** If Undercurrent returned three genuinely useful, grounded experiment suggestions tomorrow, would an autoresearch operator care enough about the map, live trace, albums, and custom agent views to justify building all four?