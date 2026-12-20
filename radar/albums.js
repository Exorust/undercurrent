(function (root, factory) {
  var api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  if (typeof window !== 'undefined') window.UCAlbums = api;
  else if (root && typeof root === 'object') root.UCAlbums = api;
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';

  function normId(raw) {
    if (!raw) return '';
    var s = String(raw).trim();
    // Strip surrounding quotes/braces/brackets common in BibTeX, CSV, Markdown
    s = s.replace(/^[\s"'`{\[(<]+/, '').replace(/[\s"'`}\])>.,;:]+$/, '');
    s = s.replace(/^https?:\/\/(?:www\.|export\.)?arxiv\.org\/(?:abs|pdf|html|src)\//i, '');
    s = s.replace(/^https?:\/\/(?:dx\.)?doi\.org\/10\.48550\/arxiv\./i, '');
    s = s.replace(/^doi:\s*10\.48550\/arxiv\./i, '');
    s = s.replace(/^10\.48550\/arxiv\./i, '');
    s = s.replace(/^arXiv:\s*/i, '');
    s = s.replace(/\.pdf(?:[?#].*)?$/i, '');
    s = s.replace(/[?#].*$/, '');
    s = s.replace(/v\d+$/i, '');
    s = s.replace(/[.,;:)\]}>'"`]+$/, '');
    return s.trim();
  }

  function isValidModern(id) {
    var m = /^(\d{2})(\d{2})\.(\d{4,5})$/.exec(id);
    if (!m) return false;
    var yy = +m[1], mm = +m[2];
    return yy >= 7 && yy <= 39 && mm >= 1 && mm <= 12;
  }

  function isValidLegacy(id) {
    return /^[a-z\-]+(?:\.[A-Z]{2})?\/\d{7}$/.test(id);
  }

  function idPrefix(id) {
    return /^\d{4}\./.test(id) ? id.slice(0, 4) : 'other';
  }

  function extractFromChunk(chunk) {
    var hits = [];
    // Single combined scanner so each occurrence is counted once in document order
    var rx = /(?:https?:\/\/(?:www\.|export\.)?arxiv\.org\/(?:abs|pdf|html|src)\/([^\s\]\)>"'`,;}]+))|(?:10\.48550\/arXiv\.(\d{4}\.\d{4,5}(?:v\d+)?))|(?:arXiv:\s*(\d{4}\.\d{4,5}(?:v\d+)?|[a-z\-]+(?:\.[A-Z]{2})?\/\d{7}(?:v\d+)?))|(?:eprint\s*=\s*[\{"']?\s*(\d{4}\.\d{4,5}(?:v\d+)?|[a-z\-]+(?:\.[A-Z]{2})?\/\d{7}(?:v\d+)?))|(?:(?:^|[^0-9A-Za-z._\/])(\d{4}\.\d{4,5}(?:v\d+)?)(?=$|[^0-9A-Za-z_]))/gi;
    var m;
    while ((m = rx.exec(chunk)) !== null) {
      var raw = m[1] || m[2] || m[3] || m[4] || m[5];
      var id = normId(raw);
      if (isValidModern(id) || isValidLegacy(id)) {
        hits.push(id);
      }
    }
    return hits;
  }

  function countNonArxivEntries(text) {
    var s = String(text || '');
    // BibTeX entries: @article{..., @inproceedings{..., etc.
    if (/@[A-Za-z]+\s*\{/.test(s)) {
      var bibBlocks = s.split(/(?=@[A-Za-z]+\s*\{)/);
      var missBib = 0;
      for (var b = 0; b < bibBlocks.length; b++) {
        if (!/^@[A-Za-z]+\s*\{/.test(bibBlocks[b])) continue;
        if (!extractFromChunk(bibBlocks[b]).length) missBib++;
      }
      return missBib;
    }
    // RIS records: TY  - ... ER  -
    if (/^TY\s{2}-/m.test(s)) {
      var risBlocks = s.split(/(?=^TY\s{2}-)/m);
      var missRis = 0;
      for (var r = 0; r < risBlocks.length; r++) {
        if (!/^TY\s{2}-/.test(risBlocks[r])) continue;
        if (!extractFromChunk(risBlocks[r]).length) missRis++;
      }
      return missRis;
    }
    // Plain lines / Markdown / CSV / TSV
    var lines = s.split(/\r?\n/), missLine = 0;
    for (var i = 0; i < lines.length; i++) {
      var ln = lines[i].trim();
      if (!ln || /^#/.test(ln)) continue;
      // Skip obvious CSV/TSV header lines
      if (i === 0 && /^(?:id|arxiv|arxiv_id|title|url|link|doi|paper)[\t,]/i.test(ln)) continue;
      if (!extractFromChunk(ln).length) missLine++;
    }
    return missLine;
  }

  function extract(text) {
    var s = String(text == null ? '' : text).replace(/^\uFEFF/, '');
    var rawHits = extractFromChunk(s);
    var seen = Object.create(null);
    var unique = [];
    for (var i = 0; i < rawHits.length; i++) {
      var id = rawHits[i];
      if (!seen[id]) {
        seen[id] = 1;
        unique.push(id);
      }
    }
    return {
      raw_count: rawHits.length,
      unique_ids: unique,
      duplicate_count: rawHits.length - unique.length,
      non_arxiv_entries: countNonArxivEntries(s)
    };
  }

  async function resolveAll(idsInput, resolverFn, opts) {
    opts = opts || {};
    var extraDupes = 0;
    var rawList;
    if (idsInput && !Array.isArray(idsInput) && Array.isArray(idsInput.unique_ids)) {
      rawList = idsInput.unique_ids;
      extraDupes = Number(idsInput.duplicate_count) || 0;
    } else if (Array.isArray(idsInput)) {
      rawList = idsInput;
    } else if (typeof idsInput === 'string') {
      var ex = extract(idsInput);
      rawList = ex.unique_ids;
      extraDupes = ex.duplicate_count;
    } else {
      rawList = [];
    }

    var seen = Object.create(null), unique = [], inputDupes = 0;
    for (var i = 0; i < rawList.length; i++) {
      var id = normId(rawList[i]);
      if (!id) continue;
      if (seen[id]) { inputDupes++; continue; }
      seen[id] = 1;
      unique.push(id);
    }
    var duplicateCount = extraDupes + inputDupes;

    if (!unique.length || typeof resolverFn !== 'function') {
      return {
        mapped: [],
        pending_or_unmapped: unique.slice(),
        duplicate_count: duplicateCount
      };
    }

    // Batch by YYMM prefix so each prefix shard JSON is fetched at most once.
    // Within each prefix group, resolve the first ID before fanning out the rest so
    // even a resolver that caches only after completion fetches each prefix once.
    var groups = Object.create(null), prefixOrder = [];
    for (var k = 0; k < unique.length; k++) {
      var uid = unique[k], pfx = idPrefix(uid);
      if (!groups[pfx]) { groups[pfx] = []; prefixOrder.push(pfx); }
      groups[pfx].push(uid);
    }

    var results = Object.create(null);
    var concurrency = Math.max(1, Math.min(opts.concurrency || 4, prefixOrder.length));
    var cursor = 0;

    async function resolveOne(id) {
      try {
        var r = await resolverFn(id);
        if (r && r.row != null && Number.isFinite(+r.row) && +r.row >= 0) {
          results[id] = {
            id: r.id || id,
            row: +r.row,
            l0: r.l0 != null ? +r.l0 : -1,
            l1: r.l1 != null ? +r.l1 : -1,
            l2: r.l2 != null ? +r.l2 : -1
          };
        } else {
          results[id] = null;
        }
      } catch (e) {
        results[id] = null;
      }
    }

    async function worker() {
      while (cursor < prefixOrder.length) {
        var pfx = prefixOrder[cursor++];
        var list = groups[pfx];
        await resolveOne(list[0]);
        if (list.length > 1) {
          await Promise.all(list.slice(1).map(resolveOne));
        }
      }
    }

    var workers = [];
    for (var w = 0; w < concurrency; w++) workers.push(worker());
    await Promise.all(workers);

    var mapped = [], pending = [], seenRow = Object.create(null);
    for (var m = 0; m < unique.length; m++) {
      var idm = unique[m], res = results[idm];
      if (res) {
        if (!seenRow[res.row]) {
          seenRow[res.row] = 1;
          mapped.push(res);
        } else {
          duplicateCount++;
        }
      } else {
        pending.push(idm);
      }
    }

    return {
      mapped: mapped,
      pending_or_unmapped: pending,
      duplicate_count: duplicateCount
    };
  }

  return {
    extract: extract,
    resolveAll: resolveAll,
    normId: normId,
    idPrefix: idPrefix
  };
});
