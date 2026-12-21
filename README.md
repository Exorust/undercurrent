<div align="center">

<a href="https://undercurrent.sh/"><img src="docs/readme-hero.webp" alt="Undercurrent: a map of 490,000 arXiv computer-science papers, coloured from blue (shrinking topics) to orange (growing topics)" width="100%"></a>

**A map of every computer-science paper on arXiv since November 2023. See which areas grow fastest.**

**V2: [Now add it to autoresearch!](https://undercurrent.sh/autoresearch/)**

[![GitHub stars](https://img.shields.io/github/stars/Exorust/undercurrent?style=social)](https://github.com/Exorust/undercurrent)
[![Website](https://img.shields.io/badge/website-undercurrent.sh-c4501b)](https://undercurrent.sh/)

[Open the map](https://undercurrent.sh/map/) | [Autoresearch loops](https://undercurrent.sh/autoresearch/) | [Setup and docs](https://undercurrent.sh/docs/) | [MCP endpoint](https://undercurrent.sh/api/mcp/) | [llms.txt](https://undercurrent.sh/llms.txt) | [Follow me on X](https://x.com/charoori_ai)

</div>

---

Undercurrent maps 490k+ computer-science papers from arXiv (updated regularly) to answer two questions:

1. **What is arriving?** Which topics and sub-topics are growing faster than computer science as a whole over the last 3, 6 or 12 complete months (and rolling 28-day updates).
2. **How do topics connect?** Which pairs of topics share papers whose nearest neighbours sit in both, and what those bridge papers are.

## Connect your agent

No install, login or API key. The MCP endpoint is free and read-only.

```sh
claude mcp add --transport http undercurrent https://undercurrent.sh/api/mcp/
```

Your agent can then ask for growing topics, links between topics, and papers that support an experiment idea. An autoresearch loop can call it when it stalls, and you can replay the run on the map:

[![The Undercurrent map with a demo autoresearch run drawn on it as an orange line](radar/autoresearch-trace.webp)](https://undercurrent.sh/autoresearch/)

The map also has guided tours (the Tour row in the sidebar; `map/?tour=arriving|connect|compare`).

## How it works

```
harvest (arXiv) -> enrich (SPECTER2 embeddings via Semantic Scholar) -> signals (rising phrases)
  -> map (15-neighbour graph, UMAP, HDBSCAN at three levels) -> links (bridges, monthly counts, phrases)
  -> serve (local workbench, http://localhost:8765)   or   export (static snapshot in site/)
```

- **Growth** is the change in a topic's paper count between the window and the window before it, divided by the growth of all computer science in the same period.
- **Arriving sub-topic**: at least 30 papers in the window, and a share of its own papers inside the window at least 1.6 times the corpus share.
- **Bridge paper**: at least 5 of its 14 nearest neighbours fall in each of two topics. Link strength = bridges / sqrt(n1 × n2).

## Run it locally

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run_all.sh                       # full pipeline into data/radar.duckdb (about 20 min after harvest; 8.6 GB peak memory)
.venv/bin/python -m radar.serve    # workbench at http://localhost:8765
```

The local workbench adds what the static snapshot cannot: ideas between two selections (via `claude -p`), saved selections, and search over full abstracts.

## Static snapshot and the weekly job

```sh
.venv/bin/python -m radar.export   # writes site/: index.html (front page, radar/landing.html), map/ (radar/app.html in static mode), data/ (pre-computed JSON)
tools/weekly.sh                    # harvest + embed; on a new complete month: map, links, export, deploy
```

`tools/weekly.sh` runs from a macOS launchd agent (see `tools/com.charoori.undercurrent.weekly.plist`). The agent fires daily at 04:00; the script does work only when its last success is 6 or more days old, and skips on battery or while the local server runs.

## Repository map

| path | what |
|---|---|
| `radar/` | pipeline stages, the server (`serve.py`), the map page (`app.html`), the front page (`landing.html`), the static export (`export.py`) |
| `tools/` | dev database builder, headless-Chrome check (`shot.cjs`), weekly job |
| `docs/designs/` | design, architecture and UI plans |
| `pm/` | features, acceptance flows and journeys used to build and check the tool |
| `DESIGN.md`, `BACKTEST.md` | the original radar design and the backtest of the rising-phrase signal |
