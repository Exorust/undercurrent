(function (root, factory) {
  var api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  if (typeof window !== 'undefined') window.UCLoop = api;
  else if (root && typeof root === 'object') root.UCLoop = api;
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';

  var MIN_RX = /(?:bpb|loss|ms|latency|err|error|ppl|perplexity|wer|cer|rmse|mae|mse|nll|time|sec|cost)/i;
  var MAX_RX = /(?:acc|accuracy|tflop|tok_?s|tok\/s|throughput|score|f1|bleu|rouge|pass|auc|reward|speedup|gb_?s|bw|band)/i;

  function escSvg(s) {
    return String(s == null ? '' : s).replace(/[&<>"]/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c];
    });
  }

  function normArxivId(raw) {
    if (!raw) return '';
    var s = String(raw).trim();
    s = s.replace(/^https?:\/\/(?:www\.|export\.)?arxiv\.org\/(?:abs|pdf|html|src)\//i, '');
    s = s.replace(/^https?:\/\/(?:dx\.)?doi\.org\/10\.48550\/arxiv\./i, '');
    s = s.replace(/^10\.48550\/arxiv\./i, '');
    s = s.replace(/^arXiv:/i, '');
    s = s.replace(/\.pdf(?:[?#].*)?$/i, '');
    s = s.replace(/[?#].*$/, '');
    s = s.replace(/v\d+$/i, '');
    s = s.replace(/[.,;:)\]}>'"`]+$/, '');
    return s.trim();
  }

  function isValidModernArxiv(id) {
    var m = /^(\d{2})(\d{2})\.(\d{4,5})$/.exec(id);
    if (!m) return false;
    var yy = +m[1], mm = +m[2];
    return yy >= 7 && yy <= 39 && mm >= 1 && mm <= 12;
  }

  function extractArxivIds(text) {
    if (!text) return [];
    var s = String(text), seen = Object.create(null), out = [];
    function push(raw) {
      var id = normArxivId(raw);
      if (!id || seen[id]) return;
      if (isValidModernArxiv(id) || /^[a-z\-]+(?:\.[A-Z]{2})?\/\d{7}$/.test(id)) {
        seen[id] = 1;
        out.push(id);
      }
    }
    var m;
    var urlRx = /https?:\/\/(?:www\.|export\.)?arxiv\.org\/(?:abs|pdf|html|src)\/([^\s\]\)>"'`,;]+)/gi;
    while ((m = urlRx.exec(s)) !== null) push(m[1]);
    var doiRx = /10\.48550\/arXiv\.(\d{4}\.\d{4,5}(?:v\d+)?)/gi;
    while ((m = doiRx.exec(s)) !== null) push(m[1]);
    var tagRx = /arXiv:\s*(\d{4}\.\d{4,5}(?:v\d+)?|[a-z\-]+(?:\.[A-Z]{2})?\/\d{7}(?:v\d+)?)/gi;
    while ((m = tagRx.exec(s)) !== null) push(m[1]);
    var bareRx = /(?:^|[^0-9A-Za-z._\/])(\d{4}\.\d{4,5}(?:v\d+)?)(?=$|[^0-9A-Za-z_])/g;
    while ((m = bareRx.exec(s)) !== null) push(m[1]);
    return out;
  }

  function inferDirection(metricName, explicit) {
    if (explicit) {
      var e = String(explicit).trim().toLowerCase();
      if (e === 'min' || e === 'lower' || e === 'minimize' || e === 'down') return 'min';
      if (e === 'max' || e === 'higher' || e === 'maximize' || e === 'up') return 'max';
    }
    var name = String(metricName || '');
    if (MIN_RX.test(name)) return 'min';
    if (MAX_RX.test(name)) return 'max';
    return 'min';
  }

  function normStatus(raw, isBaseline) {
    var s = String(raw == null ? '' : raw).trim().toLowerCase();
    if (!s) return isBaseline ? 'keep' : 'other';
    if (/^(keep|kept|baseline|pass|passed|accept|accepted|win|improved|best|ok)$/.test(s)) return 'keep';
    if (/^(discard|discarded|revert|reverted|reject|rejected|regressed|drop|dropped|worse)$/.test(s)) return 'discard';
    if (/^(crash|crashed|oom|error|err|fail|failed|timeout|nan|diverge|diverged)$/.test(s)) return 'crash';
    if (s.indexOf('keep') >= 0 || s.indexOf('base') >= 0) return 'keep';
    if (s.indexOf('discard') >= 0 || s.indexOf('revert') >= 0) return 'discard';
    if (s.indexOf('crash') >= 0 || s.indexOf('oom') >= 0 || s.indexOf('fail') >= 0 || s.indexOf('err') >= 0) return 'crash';
    return 'other';
  }

  function parseNum(v) {
    if (v === null || v === undefined || v === '') return null;
    if (typeof v === 'number') return Number.isFinite(v) ? v : null;
    var s = String(v).trim();
    if (!s || /^(nan|null|none|na|n\/a|-|inf|-inf)$/i.test(s)) return null;
    var n = Number(s);
    return Number.isFinite(n) ? n : null;
  }

  function parseDelimited(text, sep) {
    var rows = [], row = [], cur = '', inQ = false, i = 0, len = text.length;
    while (i < len) {
      var ch = text[i];
      if (inQ) {
        if (ch === '"') {
          if (i + 1 < len && text[i + 1] === '"') { cur += '"'; i += 2; continue; }
          inQ = false; i++; continue;
        }
        cur += ch; i++; continue;
      }
      if (ch === '"' && cur === '') { inQ = true; i++; continue; }
      if (ch === sep) { row.push(cur); cur = ''; i++; continue; }
      if (ch === '\r') {
        row.push(cur); cur = '';
        if (row.some(function (x) { return x.trim() !== ''; })) rows.push(row);
        row = [];
        if (i + 1 < len && text[i + 1] === '\n') i += 2; else i++;
        continue;
      }
      if (ch === '\n') {
        row.push(cur); cur = '';
        if (row.some(function (x) { return x.trim() !== ''; })) rows.push(row);
        row = []; i++; continue;
      }
      cur += ch; i++;
    }
    row.push(cur);
    if (row.some(function (x) { return x.trim() !== ''; })) rows.push(row);
    return rows;
  }

  function normKey(k) {
    return String(k || '').trim().toLowerCase().replace(/[\s\-]+/g, '_');
  }

  function pickKey(keys, candidates) {
    for (var i = 0; i < candidates.length; i++) {
      if (keys.indexOf(candidates[i]) >= 0) return candidates[i];
    }
    return null;
  }

  function splitList(v) {
    if (!v) return [];
    if (Array.isArray(v)) return v.map(function (x) { return String(x).trim(); }).filter(Boolean);
    return String(v).split(/[,;\s]+/).map(function (x) { return x.trim(); }).filter(Boolean);
  }

  function isBetter(a, b, dir) {
    if (a == null || !Number.isFinite(a)) return false;
    if (b == null || !Number.isFinite(b)) return true;
    return dir === 'max' ? a > b : a < b;
  }

  function summarizeRecords(records, meta) {
    meta = meta || {};
    var format = meta.format || 'tsv';
    if (!records || !records.length) {
      return {
        format: format,
        title: meta.title || '',
        metric_name: meta.metric_name || 'metric',
        direction: inferDirection(meta.metric_name, meta.direction),
        n_steps: 0,
        keeps: 0,
        discards: 0,
        crashes: 0,
        baseline_metric: null,
        best_metric: null,
        best_step: null,
        ratchet_series: [],
        explicit_arxiv_ids: [],
        steps: []
      };
    }

    var keyMap = Object.create(null), allNorm = [];
    for (var r = 0; r < records.length; r++) {
      var rec = records[r];
      if (!rec || typeof rec !== 'object') continue;
      var ks = Object.keys(rec);
      for (var j = 0; j < ks.length; j++) {
        var nk = normKey(ks[j]);
        if (!keyMap[nk]) { keyMap[nk] = ks[j]; allNorm.push(nk); }
      }
    }

    var kStep = pickKey(allNorm, ['step', 'step_num', 'iter', 'iteration', 'idx', 'index', 'run']);
    var kCommit = pickKey(allNorm, ['commit', 'sha', 'git_sha', 'hash', 'rev', 'revision', 'id']);
    var kMem = pickKey(allNorm, ['memory_gb', 'mem_gb', 'vram_gb', 'peak_memory_gb', 'memory', 'vram']);
    var kStatus = pickKey(allNorm, ['status', 'outcome', 'result', 'decision', 'state']);
    var kDesc = pickKey(allNorm, ['description', 'desc', 'notes', 'note', 'summary', 'change', 'hypothesis', 'message', 'msg']);
    var kArxiv = pickKey(allNorm, ['arxiv_ids', 'arxiv', 'papers', 'refs', 'citations', 'provenance', 'paper_ids']);
    var kFiles = pickKey(allNorm, ['files_touched', 'files', 'changed_files', 'paths']);

    var metricCandidates = [
      'val_bpb', 'bpb', 'metric', 'metric_value', 'val_loss', 'loss', 'score',
      'tflops', 'tflop_s', 'tok_s', 'tokens_per_sec', 'throughput', 'acc', 'accuracy',
      'ms', 'latency_ms', 'err', 'error', 'ppl', 'perplexity', 'pass_at_1', 'speedup'
    ];
    var kMetric = meta.metric_name && keyMap[normKey(meta.metric_name)] ? normKey(meta.metric_name) : pickKey(allNorm, metricCandidates);
    if (!kMetric) {
      var skip = {};
      [kStep, kCommit, kMem, kStatus, kDesc, kArxiv, kFiles, 'timestamp', 'ts', 'created_at', 'duration_s'].forEach(function (x) { if (x) skip[x] = 1; });
      for (var c = 0; c < allNorm.length; c++) {
        var cand = allNorm[c];
        if (skip[cand]) continue;
        var orig = keyMap[cand];
        var hasNum = records.some(function (x) { return parseNum(x[orig]) != null; });
        if (hasNum) { kMetric = cand; break; }
      }
    }

    var metricName = meta.metric_name || (kMetric ? keyMap[kMetric] : 'metric');
    var direction = inferDirection(metricName, meta.direction);

    function getField(rec, nk) {
      if (!nk) return undefined;
      if (Object.prototype.hasOwnProperty.call(rec, keyMap[nk])) return rec[keyMap[nk]];
      var ks = Object.keys(rec);
      for (var i = 0; i < ks.length; i++) if (normKey(ks[i]) === nk) return rec[ks[i]];
      return undefined;
    }

    var steps = [], ratchet = [], globalIds = [], globalSeen = Object.create(null);
    var keeps = 0, discards = 0, crashes = 0;
    var baselineMetric = null, bestMetric = null, bestStep = null, bestSoFar = null;

    for (var i = 0; i < records.length; i++) {
      var row = records[i];
      if (!row || typeof row !== 'object') continue;
      var rawStep = parseNum(getField(row, kStep));
      var stepNum = rawStep != null ? rawStep : (i + 1);
      var commit = String(getField(row, kCommit) == null ? '' : getField(row, kCommit)).trim();
      var metric = parseNum(getField(row, kMetric));
      var mem = parseNum(getField(row, kMem));
      var desc = String(getField(row, kDesc) == null ? '' : getField(row, kDesc)).trim();
      var status = normStatus(getField(row, kStatus), i === 0);
      if (status === 'crash' && metric === 0) metric = null;

      var ids = [], idSeen = Object.create(null);
      function addId(x) {
        var n = normArxivId(x);
        if (!n || idSeen[n]) return;
        if (isValidModernArxiv(n) || /^[a-z\-]+(?:\.[A-Z]{2})?\/\d{7}$/.test(n)) {
          idSeen[n] = 1; ids.push(n);
          if (!globalSeen[n]) { globalSeen[n] = 1; globalIds.push(n); }
        }
      }
      var rawArxiv = getField(row, kArxiv);
      if (Array.isArray(rawArxiv)) rawArxiv.forEach(addId);
      else if (rawArxiv) extractArxivIds(String(rawArxiv)).forEach(addId);
      extractArxivIds(desc).forEach(addId);

      var files = splitList(getField(row, kFiles));

      if (status === 'keep') keeps++;
      else if (status === 'discard') discards++;
      else if (status === 'crash') crashes++;

      if (baselineMetric == null && metric != null && status !== 'crash') {
        baselineMetric = metric;
      }

      var improved = false;
      if (metric != null && status !== 'crash') {
        if (status === 'keep' && isBetter(metric, bestSoFar, direction)) {
          bestSoFar = metric;
          improved = true;
        } else if (bestSoFar == null && status !== 'discard') {
          bestSoFar = metric;
        }
        if (status === 'keep' && isBetter(metric, bestMetric, direction)) {
          bestMetric = metric;
          bestStep = stepNum;
        }
      }

      var stepObj = {
        step: stepNum,
        index: i,
        commit: commit,
        metric: metric,
        memory_gb: mem,
        status: status,
        description: desc,
        arxiv_ids: ids,
        files_touched: files
      };
      steps.push(stepObj);
      ratchet.push({
        step: stepNum,
        index: i,
        metric: metric,
        best_so_far: bestSoFar,
        status: status,
        is_improvement: improved,
        commit: commit,
        description: desc,
        arxiv_ids: ids
      });
    }

    if (bestMetric == null) {
      for (var s = 0; s < steps.length; s++) {
        if (steps[s].metric != null && steps[s].status !== 'crash' && isBetter(steps[s].metric, bestMetric, direction)) {
          bestMetric = steps[s].metric;
          bestStep = steps[s].step;
        }
      }
    }

    return {
      format: format,
      title: meta.title || '',
      metric_name: metricName,
      direction: direction,
      n_steps: steps.length,
      keeps: keeps,
      discards: discards,
      crashes: crashes,
      baseline_metric: baselineMetric,
      best_metric: bestMetric,
      best_step: bestStep,
      ratchet_series: ratchet,
      explicit_arxiv_ids: globalIds,
      steps: steps
    };
  }

  function parse(text, opts) {
    opts = opts || {};
    var clean = String(text == null ? '' : text).replace(/^\uFEFF/, '').trim();
    if (!clean) return summarizeRecords([], { format: 'empty', title: opts.title, metric_name: opts.metric_name, direction: opts.direction });

    var first = clean[0];
    if (first === '{' || first === '[') {
      try {
        var parsed = JSON.parse(clean);
        if (Array.isArray(parsed)) {
          return summarizeRecords(parsed, { format: 'json', title: opts.title, metric_name: opts.metric_name, direction: opts.direction });
        }
        if (parsed && typeof parsed === 'object' && Array.isArray(parsed.steps)) {
          return fromRunPayload(parsed);
        }
        if (parsed && typeof parsed === 'object') {
          return summarizeRecords([parsed], { format: 'json', title: opts.title, metric_name: opts.metric_name, direction: opts.direction });
        }
      } catch (e) {
        // fall through to JSONL
      }
      var lines = clean.split(/\r?\n/), recs = [];
      for (var i = 0; i < lines.length; i++) {
        var ln = lines[i].trim();
        if (!ln) continue;
        try {
          var obj = JSON.parse(ln);
          if (obj && typeof obj === 'object') recs.push(obj);
        } catch (err) {
          // ignore unparseable trailing/comment line
        }
      }
      return summarizeRecords(recs, { format: 'jsonl', title: opts.title, metric_name: opts.metric_name, direction: opts.direction });
    }

    var firstLine = clean.split(/\r?\n/)[0] || '';
    var sep = firstLine.indexOf('\t') >= 0 ? '\t' : ',';
    var grid = parseDelimited(clean, sep);
    if (!grid.length) return summarizeRecords([], { format: sep === '\t' ? 'tsv' : 'csv', title: opts.title });

    var header = grid[0].map(function (h) { return h.trim(); });
    var hasHeader = header.some(function (h) { return /[A-Za-z]/.test(h) && parseNum(h) == null; });
    var cols = hasHeader ? header : ['commit', 'val_bpb', 'memory_gb', 'status', 'description'];
    var startRow = hasHeader ? 1 : 0;
    var records = [];
    for (var r = startRow; r < grid.length; r++) {
      var cells = grid[r];
      if (!cells.length || cells.every(function (c) { return !c.trim(); })) continue;
      var rec = {};
      for (var c = 0; c < cols.length; c++) {
        var colName = cols[c] || ('col_' + c);
        if (c === cols.length - 1 && cells.length > cols.length && sep === '\t') {
          rec[colName] = cells.slice(c).join('\t').trim();
        } else {
          rec[colName] = (cells[c] == null ? '' : cells[c]).trim();
        }
      }
      records.push(rec);
    }
    return summarizeRecords(records, {
      format: sep === '\t' ? 'tsv' : 'csv',
      title: opts.title,
      metric_name: opts.metric_name,
      direction: opts.direction
    });
  }

  function fromRunPayload(payload) {
    if (!payload || typeof payload !== 'object') return summarizeRecords([], { format: 'json' });
    var exp = payload.experiment && typeof payload.experiment === 'object' ? payload.experiment : payload;
    var rawSteps = Array.isArray(payload.steps) ? payload.steps : (Array.isArray(exp.steps) ? exp.steps : []);
    var metricName = exp.metric_name || exp.metric || 'metric';
    var direction = exp.direction || exp.metric_direction || null;
    var out = summarizeRecords(rawSteps, {
      format: 'json',
      title: exp.title || exp.name || exp.goal || exp.experiment_id || exp.id || '',
      metric_name: metricName,
      direction: direction
    });
    out.experiment_id = exp.experiment_id || exp.id || payload.experiment_id || '';
    out.status = exp.status || payload.status || 'active';
    out.goal = exp.goal || '';
    return out;
  }

  function fmtMetric(v) {
    if (v == null || !Number.isFinite(v)) return '–';
    var a = Math.abs(v);
    if (a >= 100) return v.toFixed(1);
    if (a >= 10) return v.toFixed(2);
    if (a >= 1) return v.toFixed(4);
    return v.toFixed(4);
  }

  function sparklineSVG(steps, direction, opts) {
    opts = opts || {};
    var W = opts.width || 332, H = opts.height || 92;
    var padL = 8, padR = 8, padT = 18, padB = 18;
    var plotW = W - padL - padR, plotH = H - padT - padB;
    var dir = inferDirection(opts.metric_name || '', direction);
    var list = Array.isArray(steps) ? steps : [];

    var finite = [];
    for (var i = 0; i < list.length; i++) {
      var st = list[i];
      if (st && st.metric != null && Number.isFinite(st.metric) && st.status !== 'crash') {
        finite.push(st.metric);
      }
    }
    if (!list.length || !finite.length) {
      return '<svg class="loop-spark" viewBox="0 0 ' + W + ' ' + H + '" width="' + W + '" height="' + H + '" role="img" aria-label="No numeric metric values to plot">' +
        '<rect x="0.5" y="0.5" width="' + (W - 1) + '" height="' + (H - 1) + '" rx="8" fill="#f7f7f5" stroke="#e6e5e1"/>' +
        '<text x="' + (W / 2) + '" y="' + (H / 2 + 4) + '" text-anchor="middle" font-family="Inter,system-ui,sans-serif" font-size="11" fill="#636363">No numeric steps to plot</text></svg>';
    }

    var lo = Math.min.apply(null, finite), hi = Math.max.apply(null, finite);
    if (lo === hi) { lo -= 0.5; hi += 0.5; }
    var span = hi - lo;
    var baseline = finite[0];
    var best = dir === 'max' ? hi : lo;

    function xOf(idx) {
      if (list.length <= 1) return padL + plotW / 2;
      return padL + (idx / (list.length - 1)) * plotW;
    }
    function yOf(val) {
      var t = (val - lo) / span;
      return padT + (1 - t) * plotH;
    }

    var parts = [];
    parts.push('<svg class="loop-spark" viewBox="0 0 ' + W + ' ' + H + '" width="' + W + '" height="' + H + '" role="img" aria-label="Metric ratchet chart (' + escSvg(dir === 'max' ? 'higher is better' : 'lower is better') + ')">');
    parts.push('<rect x="0.5" y="0.5" width="' + (W - 1) + '" height="' + (H - 1) + '" rx="8" fill="#f7f7f5" stroke="#e6e5e1"/>');

    // Baseline dashed line
    var by = yOf(baseline).toFixed(1);
    parts.push('<line x1="' + padL + '" x2="' + (W - padR) + '" y1="' + by + '" y2="' + by + '" stroke="#a6a6a6" stroke-width="1" stroke-dasharray="3 3"/>');

    // Monotonic ratchet path (best so far)
    var ratchetPts = [], bestSoFar = null, lastY = null;
    for (var j = 0; j < list.length; j++) {
      var s = list[j], x = xOf(j);
      if (s.metric != null && Number.isFinite(s.metric) && s.status !== 'crash') {
        if ((s.status === 'keep' || bestSoFar == null) && isBetter(s.metric, bestSoFar, dir)) {
          if (lastY != null) ratchetPts.push(x.toFixed(1) + ',' + lastY.toFixed(1));
          bestSoFar = s.metric;
          lastY = yOf(bestSoFar);
          ratchetPts.push(x.toFixed(1) + ',' + lastY.toFixed(1));
        } else if (lastY != null) {
          ratchetPts.push(x.toFixed(1) + ',' + lastY.toFixed(1));
        }
      } else if (lastY != null) {
        ratchetPts.push(x.toFixed(1) + ',' + lastY.toFixed(1));
      }
    }
    if (ratchetPts.length >= 2) {
      parts.push('<polyline fill="none" stroke="#c4501b" stroke-width="2" stroke-linejoin="round" points="' + ratchetPts.join(' ') + '"/>');
    }

    // Individual step points: discards (grey), crashes (x on edge), keeps (orange)
    var crashY = (dir === 'max' ? (H - padB + 2) : (padT - 2)).toFixed(1);
    for (var k = 0; k < list.length; k++) {
      var item = list[k], px = xOf(k).toFixed(1);
      var tip = 'Step ' + item.step + ' (' + item.status + '): ' + (item.metric != null ? fmtMetric(item.metric) : 'crash');
      if (item.status === 'crash' || item.metric == null) {
        parts.push('<g><title>' + escSvg(tip) + '</title><line x1="' + (xOf(k) - 2.5).toFixed(1) + '" y1="' + (+crashY - 2.5).toFixed(1) + '" x2="' + (xOf(k) + 2.5).toFixed(1) + '" y2="' + (+crashY + 2.5).toFixed(1) + '" stroke="#a44017" stroke-width="1.3"/><line x1="' + (xOf(k) + 2.5).toFixed(1) + '" y1="' + (+crashY - 2.5).toFixed(1) + '" x2="' + (xOf(k) - 2.5).toFixed(1) + '" y2="' + (+crashY + 2.5).toFixed(1) + '" stroke="#a44017" stroke-width="1.3"/></g>');
      } else {
        var py = yOf(item.metric).toFixed(1);
        if (item.status === 'keep') {
          parts.push('<circle cx="' + px + '" cy="' + py + '" r="3.4" fill="#c4501b" stroke="#ffffff" stroke-width="1.2"><title>' + escSvg(tip) + '</title></circle>');
        } else {
          parts.push('<circle cx="' + px + '" cy="' + py + '" r="2.4" fill="#a6a6a6" opacity="0.85"><title>' + escSvg(tip) + '</title></circle>');
        }
      }
    }

    // Compact labels
    var arrow = dir === 'max' ? '↑ higher better' : '↓ lower better';
    parts.push('<text x="' + padL + '" y="12" font-family="JetBrains Mono,ui-monospace,monospace" font-size="10" fill="#636363">base ' + escSvg(fmtMetric(baseline)) + '</text>');
    parts.push('<text x="' + (W - padR) + '" y="12" text-anchor="end" font-family="JetBrains Mono,ui-monospace,monospace" font-size="10" font-weight="600" fill="#c4501b">best ' + escSvg(fmtMetric(best)) + '</text>');
    parts.push('<text x="' + padL + '" y="' + (H - 5) + '" font-family="JetBrains Mono,ui-monospace,monospace" font-size="10" fill="#636363">' + escSvg(list.length + ' steps') + '</text>');
    parts.push('<text x="' + (W - padR) + '" y="' + (H - 5) + '" text-anchor="end" font-family="Inter,system-ui,sans-serif" font-size="10" fill="#636363">' + escSvg(arrow) + '</text>');
    parts.push('</svg>');
    return parts.join('');
  }

  var SAMPLES = [
    {
      id: 'nanogpt-val-bpb',
      label: 'nanoGPT val_bpb (demo, 18 steps)',
      metric_name: 'val_bpb',
      direction: 'min',
      tsv: [
        'commit\tval_bpb\tmemory_gb\tstatus\tdescription',
        'a100b1\t1.0042\t44.2\tkeep\tbaseline 124M GPT-2 5-min run with AdamW + cosine decay',
        'a100b2\t0.9988\t44.2\tkeep\tswitch to RMSNorm pre-norm + untied lm_head init',
        'a100b3\t1.0014\t44.5\tdiscard\tincrease learning rate 2x without warmup adjustment',
        'a100b4\t0.9931\t43.8\tkeep\tadd QK-Norm stability on attention logits [arXiv:2602.05006]',
        'a100b5\t0.9949\t43.8\tdiscard\ttry squared ReLU MLP without width retuning',
        'a100b6\t0.9876\t44.1\tkeep\tSwiGLU gated MLP + fused residual scaling [arXiv:2402.19427]',
        'a100b7\t0.0000\t80.0\tcrash\tOOM at microbatch 64 with full sequence packing',
        'a100b8\t0.9852\t46.4\tkeep\tRoPE base frequency tuning + context schedule [arXiv:2402.13753]',
        'a100b9\t0.9869\t46.4\tdiscard\tremove weight decay on embedding table',
        'a100c0\t0.9794\t41.6\tkeep\tmulti-head latent KV compression bottleneck [arXiv:2405.04434]',
        'a100c1\t0.9803\t41.6\tdiscard\taggressive rank-32 KV projection hurts perplexity',
        'a100c2\t0.9748\t40.9\tkeep\tFlashAttention-3 async warp pipeline + fp8 gemm [arXiv:2407.08608]',
        'a100c3\t0.0000\t41.0\tcrash\tNaN loss spike with unscaled fp8 backward pass',
        'a100c4\t0.9712\t40.2\tkeep\tdelayed scaling blockwise fp8 linear layers [arXiv:2405.18710]',
        'a100c5\t0.9721\t40.2\tdiscard\tcosine-restarts schedule on 5-min budget',
        'a100c6\t0.9675\t42.1\tkeep\taux-loss-free sparse MoE routing 2-of-8 [arXiv:2408.15664]',
        'a100c7\t0.9688\t42.1\tdiscard\tadd z-loss penalty on router logits',
        'a100c8\t0.9618\t41.8\tkeep\tmulti-token prediction head + TransMLA merge [arXiv:2412.19437] [arXiv:2502.07864]'
      ].join('\n')
    },
    {
      id: 'metal-kernel-tflops',
      label: 'Apple Silicon Metal kernel (demo, 14 steps)',
      metric_name: 'tflops',
      direction: 'max',
      tsv: [
        'commit\ttflops\tmemory_gb\tstatus\tdescription',
        'm20001\t8.42\t1.8\tkeep\tbaseline Metal simdgroup_matrix fp16 GEMM 32x32 tile',
        'm20002\t9.85\t1.8\tkeep\tpad threadgroup shared memory stride to avoid bank conflicts',
        'm20003\t9.41\t1.9\tdiscard\tunroll K-loop by 4 increases register spills',
        'm20004\t11.64\t2.0\tkeep\tApple Silicon occupancy-guided 64x64 tile tuning [arXiv:2501.14925]',
        'm20005\t11.12\t2.0\tdiscard\ttranspose B on host before dispatch adds copy overhead',
        'm20006\t13.28\t2.1\tkeep\tdouble-buffered async load into threadgroup memory [arXiv:2502.05317]',
        'm20007\t0.00\t0.0\tcrash\tthreadgroup memory exceeded 32KB limit on M-series GPU',
        'm20008\t14.95\t2.2\tkeep\tfused attention softmax + online rescaling pass [arXiv:2312.11918]',
        'm20009\t14.30\t2.2\tdiscard\tsplit-K reduction kernel adds atomic contention',
        'm20010\t16.40\t1.6\tkeep\tW4A16 fused dequantization inside GEMM inner loop [arXiv:2402.00025]',
        'm20011\t16.12\t1.6\tdiscard\t2-bit quantization unpack ALU bound on short sequences',
        'm20012\t17.88\t1.4\tkeep\tper-channel KV cache quantization fused with attention [arXiv:2401.18079]',
        'm20013\t17.44\t1.5\tdiscard\tpersistent threadgroup grid hurts L2 locality',
        'm20014\t19.72\t1.5\tkeep\tasync producer-consumer warp scheduling + fp8 epilogue [arXiv:2407.08608]'
      ].join('\n')
    }
  ];

  function programTemplates() {
    return [
      {
        id: 'karpathy',
        label: 'karpathy/autoresearch',
        code: [
          '## Scheduled Paradigm Shift (Undercurrent MCP)',
          'MCP server: https://undercurrent.sh/api/mcp/',
          '',
          'Every 10 iterations (or after 3 consecutive discards), call:',
          '  find_experiment_evidence(goal="<experiment goal>", bottleneck="<current bottleneck>", limit=6)',
          'Review 2-3 returned papers (preferring those with code links or high citation percentile).',
          'Pick ONE concrete mechanism to test in train.py, and include its [arXiv:YYMM.NNNNN]',
          'tag in the results.tsv description column so Undercurrent can plot provenance.'
        ].join('\n')
      },
      {
        id: 'pi',
        label: 'pi-autoresearch',
        code: [
          '## Research Evidence Hook (Undercurrent MCP)',
          'mcp_url: https://undercurrent.sh/api/mcp/',
          '',
          '- On plateau (>= 3 non-improving steps): invoke `find_experiment_evidence` with',
          '  the active bottleneck and target metric.',
          '- Cite borrowed mechanisms as `[arXiv:YYMM.NNNNN]` in each run step note.',
          '- Local live map: when running `radar.serve` on localhost:8765, call',
          '  `start_run` -> `log_step` (with `arxiv_ids`) -> `open_trace`.'
        ].join('\n')
      },
      {
        id: 'autokernel',
        label: 'autokernel',
        code: [
          '## Kernel Optimization Paradigm Shift (Undercurrent MCP)',
          'Server: https://undercurrent.sh/api/mcp/',
          '',
          'When roofline utilization plateaus across 4 kernel candidates:',
          '1. Call `find_experiment_evidence` for the limiting factor (e.g. "fused W4A16 GEMM" or "async warp attention").',
          '2. Implement one candidate change per step and record `[arXiv:YYMM.NNNNN]` in the TSV/JSONL description.',
          '3. Drop your results.tsv into https://undercurrent.sh/map/ -> Loop trace (100% browser-local, never uploaded).'
        ].join('\n')
      }
    ];
  }

  return {
    parse: parse,
    fromRunPayload: fromRunPayload,
    inferDirection: inferDirection,
    extractArxivIds: extractArxivIds,
    normArxivId: normArxivId,
    sparklineSVG: sparklineSVG,
    programTemplates: programTemplates,
    SAMPLES: SAMPLES
  };
});
