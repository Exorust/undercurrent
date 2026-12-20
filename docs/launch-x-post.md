# Undercurrent (`undercurrent.sh`) — X Launch Post Draft

**Attached image:** `docs/launch-loop-trace.png` (dense 490k-paper WebGL map showing an 18-step `autoresearch` run trajectory + metric ratchet sparkline + clickable `[arXiv:ID]` provenance ledger)

---

## Primary Post (Short Hook + Dense Visual)

I mapped 490,000 arXiv CS papers and wired them into a free MCP server for `autoresearch` loops.

When your overnight loop stalls in hyperparameter sweeps, your agent queries rising cross-field bridge papers instead of guessing - then traces every win directly on the map.

Try it: https://undercurrent.sh

## Reply 1 (1-Line Install + Client-Side Replay)

Connect it in one line:

Claude Code:
`claude mcp add --transport http undercurrent https://undercurrent.sh/api/mcp/`

Codex:
`codex mcp add undercurrent --url https://undercurrent.sh/api/mcp/`

No login or signup. You can also drop a `results.tsv` or `.bib` file onto https://undercurrent.sh/map/ and everything stays in your browser.

---

## Search Engine Submission Checklist

1. **Google Search Console** (`https://search.google.com/search-console`):
   - Add Domain property `undercurrent.sh` (TXT record in Cloudflare DNS) or URL-prefix property `https://undercurrent.sh/`.
   - Submit sitemap: `https://undercurrent.sh/sitemap.xml`
   - Request indexing on `https://undercurrent.sh/` and `https://undercurrent.sh/map/`.
2. **Bing Webmaster Tools** (`https://www.bing.com/webmasters`):
   - Import directly from Google Search Console (1 click) and submit `https://undercurrent.sh/sitemap.xml`.
3. **Brave Search** (`https://search.brave.com/submit` or Web Discovery):
   - Submit `https://undercurrent.sh` and `https://undercurrent.sh/map/`.
