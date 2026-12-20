import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { Readable } from 'node:stream';
import { EventEmitter } from 'node:events';
import handler from './api/mcp.js';

process.env.UC_ARXIV_SPACING_MS = '50'; // read per call, so setting it after the hoisted import works

const root = new URL('../site/data/', import.meta.url);
const base = (process.env.UC_DATA_BASE || 'https://undercurrent.sh/data').replace(/\/$/, '');
const calls = [], arxivCalls = []; let failArxiv = false, emptyAnd = false, stripInlineFor = null;
const virtualFiles = new Map();
const atom = `<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><entry>
<id>http://arxiv.org/abs/2403.00813v1</id><title>UrbanGPT: Spatio-Temporal\n Models &amp; Evidence</title>
<author><name>Ada Example</name></author><author><name>Bo Test</name></author>
<summary>Urban forecasting with models.&#10; Tested offline.</summary><published>2024-03-01T00:00:00Z</published>
</entry></feed>`;
const originalFetch = globalThis.fetch;
globalThis.fetch = async (input, options) => {
  const url = String(input); calls.push(url);
  if (url.startsWith('https://export.arxiv.org/api/query?')) {
    assert.equal(options.headers['User-Agent'], 'undercurrent-mcp/0.1 (+https://undercurrent.sh/)');
    assert.ok(options.signal);
    arxivCalls.push({ url, t: Date.now() });
    if (failArxiv) throw new Error('offline failure');
    if (emptyAnd && / AND /.test(new URL(url).searchParams.get('search_query') || ''))
      return new Response('<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"></feed>');
    return new Response(atom, { headers: { 'Content-Type': 'application/atom+xml' } });
  }
  assert.ok(url.startsWith(base + '/'), `Unexpected network request: ${url}`);
  const rel = url.slice(base.length + 1);
  if (virtualFiles.has(rel)) {
    const val = virtualFiles.get(rel);
    if (val === null) return new Response('', { status: 404 });
    return new Response(typeof val === 'string' ? val : JSON.stringify(val));
  }
  try {
    const raw = await readFile(new URL(rel, root));
    if (stripInlineFor && rel === stripInlineFor.path) {
      const obj = JSON.parse(raw.toString());
      obj.top_cited = [{ row: stripInlineFor.row }];
      obj.newest = [];
      return new Response(JSON.stringify(obj));
    }
    return new Response(raw);
  }
  catch (e) { if (e.code === 'ENOENT') return new Response('', { status: 404 }); throw e; }
};
let sequence = 0;
async function request(method, params, verb = 'POST', ip) {
  const body = { jsonrpc: '2.0', id: ++sequence, method, params };
  const req = Readable.from([JSON.stringify(body)]);
  Object.assign(req, { method: verb, url: '/api/mcp', body, headers: {
    host: 'localhost', 'content-type': 'application/json', accept: 'application/json, text/event-stream',
    'x-forwarded-for': ip ?? `10.0.${sequence >> 8}.${sequence & 255}`
  } });
  req.rawHeaders = Object.entries(req.headers).flat();
  req.socket = {};
  const res = new EventEmitter(); let output = ''; const headers = {};
  res.setHeader = (key, value) => { headers[key.toLowerCase()] = value; };
  res.getHeader = key => headers[key.toLowerCase()];
  res.writeHead = (status, extra = {}) => { res.statusCode = status; Object.entries(extra).forEach(([k, v]) => res.setHeader(k, v)); res.headersSent = true; return res; };
  res.write = chunk => { output += typeof chunk === 'string' ? chunk : Buffer.from(chunk).toString(); return true; };
  res.end = chunk => { if (chunk) output += typeof chunk === 'string' ? chunk : Buffer.from(chunk).toString(); res.writableEnded = true; res.emit('finish'); res.emit('close'); return res; };
  await handler(req, res);
  assert.equal(headers['access-control-allow-origin'], '*');
  return { status: res.statusCode, headers, body: output ? JSON.parse(output) : null };
}
async function rpc(method, params) {
  const r = await request(method, params);
  assert.equal(r.status, 200, JSON.stringify(r.body)); assert.ok(!r.body.error, JSON.stringify(r.body));
  assert.ok(!r.headers['mcp-session-id']); return r.body.result;
}
async function call(name, args) {
  const result = await rpc('tools/call', { name, arguments: args });
  assert.ok(!result.isError, JSON.stringify(result)); return JSON.parse(result.content[0].text);
}
const ok = step => console.log(`ok ${step}`);
try {
  const init = await rpc('initialize', { protocolVersion: '2025-03-26', capabilities: {}, clientInfo: { name: 'offline-test', version: '1' } });
  assert.equal(init.serverInfo.name, 'undercurrent');
  assert.match(init.instructions, /https:\/\/undercurrent\.sh\/api\/mcp\//); ok('initialize');
  const toolList = (await rpc('tools/list', {})).tools;
  assert.equal(toolList.length, 8);
  assert.ok(toolList.every(t => t.annotations?.readOnlyHint === true && t.annotations?.destructiveHint === false));
  ok('tools/list + annotations (8 tools)');
  assert.equal((await rpc('prompts/list', {})).prompts.length, 1); ok('prompts/list');
  const metaJson = JSON.parse(await readFile(new URL('meta.json', root), 'utf8'));
  const topics = await call('list_topics', { level: 1, limit: 200 });
  const labels1 = JSON.parse(await readFile(new URL('labels-1.json', root), 'utf8'));
  assert.equal(topics.length, labels1.clusters.length);
  assert.ok(topics.every(t => Number.isInteger(t.papers) && t.snapshot_id === metaJson.run_id && t.map_url.startsWith('https://undercurrent.sh/map/?')));
  ok(`list_topics: ${topics.length} topics + snapshot_id/map_url`);
  const sampleId = topics[0].id;
  const expectedLabel = labels1.clusters.find(c => c.c === sampleId).label;
  const topic = await call('get_topic', { level: 1, id: sampleId });
  assert.equal(topic.label, expectedLabel);
  assert.equal(topic.snapshot_id, metaJson.run_id);
  assert.ok(topic.map_url.startsWith('https://undercurrent.sh/map/?'));
  assert.ok(topic.top_cited.every(p => p.title && p.url));
  assert.ok(topic.top_cited.some(p => p.cit_pct != null));
  ok(`get_topic: ${topic.label}`);
  // P1.8: verify shard hydration preserves code_url, venue, and cit_pct
  const shard0 = JSON.parse(await readFile(new URL('papers/0.json', root), 'utf8'));
  const venues = JSON.parse(await readFile(new URL('venues.json', root), 'utf8'));
  const codeRowIdx = shard0.findIndex(r => r[5] != null && r[6] != null && r[7] != null);
  assert.ok(codeRowIdx >= 0, 'fixture papers/0.json has a row with venue, code_url, and cit_pct');
  const altId = topics[1].id;
  stripInlineFor = { path: `topic/1-3m-${altId}.json`, row: codeRowIdx };
  const hydrated = await call('get_topic', { level: 1, id: altId, window: '3m' });
  stripInlineFor = null;
  const hp = hydrated.top_cited[0];
  assert.equal(hp.id, shard0[codeRowIdx][0]);
  assert.equal(hp.venue, venues[shard0[codeRowIdx][5]]);
  assert.equal(hp.code_url, shard0[codeRowIdx][6]);
  assert.equal(hp.cit_pct, shard0[codeRowIdx][7]);
  ok('papers(): preserves code_url, venue, cit_pct from shards');
  const arrList = await call('arriving', {});
  assert.ok(arrList.length >= 10 && arrList.every(a => a.snapshot_id === metaJson.run_id && a.map_url.startsWith('https://undercurrent.sh/map/?')));
  ok('arriving + snapshot_id/map_url');
  const linkIdx = JSON.parse(await readFile(new URL('link-index-1-6m.json', root), 'utf8'));
  const [c1, c2] = linkIdx[0].split('-').map(Number);
  const links = await call('links', { topic_id: c1 });
  assert.ok(links.length && links.every(p => (p.c1 === c1 || p.c2 === c1) && p.snapshot_id === metaJson.run_id && p.map_url.startsWith('https://undercurrent.sh/map/?')));
  ok('links: topic filter + snapshot_id/map_url');
  // cross_area_only filter
  const allLinks = await call('links', { level: 1, limit: 500 });
  const crossLinks = await call('links', { level: 1, cross_area_only: true, limit: 500 });
  assert.ok(allLinks.some(p => p.area1 != null && p.area1 === p.area2), 'unfiltered links include same-area pairs');
  assert.ok(crossLinks.length > 0 && crossLinks.every(p => p.area1 != null && p.area2 != null && p.area1 !== p.area2));
  ok(`links: cross_area_only (${crossLinks.length}/${allLinks.length})`);
  // 28d fallback when 28d files are absent in snapshot (simulate 404 even when site/ has 28d files)
  virtualFiles.set('topics-1-28d.json', null);
  virtualFiles.set(`topic/1-28d-${sampleId}.json`, null);
  const fb28Topics = await call('list_topics', { level: 1, window: '28d', limit: 5 });
  assert.equal(fb28Topics.length, 5);
  assert.ok(fb28Topics.every(t => t.window_used === '3m' && /28d.*3m/i.test(t.fallback_note)));
  const fb28Topic = await call('get_topic', { level: 1, id: sampleId, window: '28d' });
  assert.equal(fb28Topic.window_used, '3m');
  assert.match(fb28Topic.fallback_note, /28d.*3m/i);
  ok('28d fallback when 28d snapshot files are absent');
  // 28d native path + stable medoid topic_anchor map_url when 28d files exist
  virtualFiles.set('topics-1-28d.json', {
    run_id: 'snap-28d-test', level: 1, window: { win: '28d', as_of_date: '2026-12-20' },
    topics: [{ c: 0, label: 'KV Cache Compression', anchor_id: '2612.00123', recent: 42, prior: 15, growth: 2.5, is_new: false, arriving: [] }]
  });
  const native28 = await call('list_topics', { level: 1, window: '28d', limit: 5 });
  assert.equal(native28.length, 1);
  assert.equal(native28[0].snapshot_id, 'snap-28d-test');
  assert.equal(native28[0].map_url, 'https://undercurrent.sh/map/?topic_anchor=2612.00123&level=1&win=28d');
  assert.equal(native28[0].fallback_note, undefined);
  ok('28d native + stable topic_anchor map_url');
  // find_experiment_evidence: single cached fetch of topic-index.json, zero shard fanout, zero live arXiv, sparse-code fallback
  virtualFiles.set('topic-index.json', {
    snapshot_id: 'snap-ev-1', as_of_date: '2026-12-20', windows: {},
    topics: [
      {
        id: 10, level: 1, label: 'KV Cache Quantization and Memory Compression', area: 'Efficient LLM Inference', area_id: 2,
        anchor_id: '2611.10001', recent: 120, prior: 60, growth: 1.8, code_share: 0.12, venue_share: 0.4,
        terms: ['kv cache', 'quantization', 'memory bandwidth', 'decoding'], bridges: [11],
        evidence: [
          { id: '2611.10001', title: 'Sub-2bit KV Cache Quantization for Long-Context Decoding', tldr: 'Compresses KV cache to 1.5 bits with low perplexity loss on long sequences.', code_url: 'https://github.com/org/kv-quant', venue: 'ICLR', cit_pct: 95, date: '2026-11-12' },
          { id: '2611.10002', title: 'Streaming Eviction Policies for KV Cache Bandwidth Bottlenecks', tldr: 'Reduces HBM memory bandwidth during autoregressive decoding via heavy-hitter eviction.', code_url: null, venue: 'NeurIPS', cit_pct: 88, date: '2026-11-15' },
          { id: '2611.10003', title: 'Sliding Window Attention Baseline', tldr: 'Applies fixed sliding window attention during decoding.', code_url: null, venue: null, cit_pct: 60, date: '2026-11-01' }
        ]
      },
      {
        id: 11, level: 1, label: 'Speculative Decoding and Draft Verification', area: 'Efficient LLM Inference', area_id: 2,
        anchor_id: '2611.11001', recent: 90, prior: 55, growth: 1.5, code_share: 0.08, venue_share: 0.35,
        terms: ['speculative decoding', 'memory bandwidth', 'draft tree'], bridges: [10],
        evidence: [
          { id: '2611.11001', title: 'Tree-Structured Speculative Decoding under Memory Bandwidth Limits', tldr: 'Amortizes memory bandwidth cost per verified token using parallel draft trees.', code_url: null, venue: 'ICML', cit_pct: 91, date: '2026-11-18' }
        ]
      },
      {
        id: 12, level: 1, label: 'Protein Folding Diffusion', area: 'Computational Biology', area_id: 7,
        anchor_id: '2611.12001', recent: 80, prior: 70, growth: 1.1, code_share: 0.2, venue_share: 0.5,
        terms: ['protein', 'folding', 'diffusion'], bridges: [],
        evidence: [
          { id: '2611.12001', title: 'Equivariant Protein Backbone Generation', tldr: 'Generates protein structures with SE(3) diffusion.', code_url: 'https://github.com/org/prot-diff', venue: 'Nature', cit_pct: 98, date: '2026-11-10' }
        ]
      }
    ]
  });
  const callsBeforeEv = calls.length, arxivBeforeEv = arxivCalls.length;
  const evSparse = await call('find_experiment_evidence', {
    goal: 'reduce KV cache memory during long-context decoding',
    bottleneck: 'memory bandwidth',
    tried: ['sliding window attention'],
    require_code: true,
    limit: 3
  });
  const evCalls = calls.slice(callsBeforeEv);
  assert.equal(evCalls.length, 1, `expected 1 fetch of topic-index.json, got ${evCalls}`);
  assert.ok(evCalls[0].endsWith('/topic-index.json'));
  assert.equal(arxivCalls.length, arxivBeforeEv, 'find_experiment_evidence must make zero live arXiv calls');
  assert.equal(evSparse.snapshot_id, 'snap-ev-1');
  assert.equal(evSparse.insufficient_code_evidence, true);
  assert.match(evSparse.note, /Insufficient code evidence/);
  assert.equal(evSparse.papers.length, 1);
  assert.equal(evSparse.papers[0].id, '2611.10001');
  assert.equal(evSparse.papers[0].code_url, 'https://github.com/org/kv-quant');
  assert.equal(evSparse.papers[0].map_url, 'https://undercurrent.sh/map/?paper=2611.10001');
  assert.ok(evSparse.papers[0].reason.includes('has public code'));
  assert.equal(evSparse.fallback_papers.length, 2);
  assert.ok(evSparse.fallback_papers.some(p => p.id === '2611.11001'), 'adjacent bridge topic paper surfaces in fallback');
  assert.ok(!evSparse.fallback_papers.some(p => p.id === '2611.10003') || evSparse.fallback_papers[0].id !== '2611.10003', 'tried method penalized/demoted');
  const evOkCode = await call('find_experiment_evidence', {
    goal: 'KV cache quantization', require_code: true, limit: 1
  });
  assert.equal(evOkCode.insufficient_code_evidence, false);
  assert.equal(evOkCode.papers.length, 1);
  assert.equal(evOkCode.fallback_papers, undefined);
  assert.equal(calls.length, callsBeforeEv + 1, 'second find_experiment_evidence hits warm topic-index.json cache');
  ok('find_experiment_evidence: 1-fetch fast path, bridge surfacing, tried demotion, sparse-code fallback');
  const pair = await call('compare', { a: { level: 1, id: c1 }, b: { level: 1, id: c2 } });
  assert.equal(pair.snapshot_id, metaJson.run_id);
  assert.ok(pair.map_url.startsWith('https://undercurrent.sh/map/?'));
  assert.ok(Number.isFinite(pair.cosine_distance) && pair.cosine_distance >= 0 && pair.cosine_distance <= 1);
  assert.ok(pair.link && pair.link.n_bridge > 0); assert.ok(pair.bridge_papers.length);
  assert.ok(pair.arxiv_ids.includes(pair.bridge_papers[0].id));
  ok('compare: distance, bridge papers, snapshot_id/map_url');
  const live = await call('get_papers', { ids: ['2403.00813'] });
  assert.equal(live[0].title, 'UrbanGPT: Spatio-Temporal Models & Evidence');
  assert.deepEqual(live[0].authors, ['Ada Example', 'Bo Test']); assert.equal(live[0].abstract, 'Urban forecasting with models. Tested offline.'); ok('get_papers: Atom');
  const novelty = await call('novelty_check', { idea: 'Traffic simulation', key_terms: ['traffic prediction', 'simulation'] });
  assert.equal(novelty.query_used, 'all:"traffic prediction" AND all:"simulation"'); assert.equal(novelty.relaxed, false);
  assert.equal(novelty.papers.length, 1);
  const extracted = await call('novelty_check', { idea: 'Forecasting transportation with simulation' });
  assert.ok(extracted.query_used.startsWith('all:"transportation"')); ok('novelty_check');
  emptyAnd = true; let before = arxivCalls.length;
  const relaxed = await call('novelty_check', { idea: 'x', key_terms: ['latent screening', 'robot skills', 'vision-language-action'] });
  emptyAnd = false;
  assert.equal(relaxed.relaxed, true); assert.equal(relaxed.papers.length, 1);
  assert.equal(relaxed.query_used, 'all:"latent screening" OR all:"robot skills" OR all:"vision-language-action"');
  assert.deepEqual(relaxed.queries_tried, ['all:"latent screening" AND all:"robot skills" AND all:"vision-language-action"',
    'all:"vision-language-action" AND all:"latent screening"', relaxed.query_used]);
  assert.equal(arxivCalls.length - before, 3); ok('novelty_check: relaxes AND -> 2 longest -> OR');
  before = arxivCalls.length;
  assert.equal((await call('get_papers', { ids: ['2403.00813'] }))[0].id, '2403.00813v1');
  assert.equal(arxivCalls.length, before); ok('arXiv cache: repeat get_papers makes no fetch');
  before = arxivCalls.length;
  await Promise.all([call('get_papers', { ids: ['2401.00001'] }), call('get_papers', { ids: ['2401.00002'] })]);
  const [s1, s2] = arxivCalls.slice(before);
  assert.match(s1.url, /2401\.00001/); assert.match(s2.url, /2401\.00002/);
  assert.ok(s2.t - s1.t >= 50, `gap ${s2.t - s1.t} ms`); ok(`arXiv spacing: ${s2.t - s1.t} ms apart, in order`);
  const prompt = await rpc('prompts/get', { name: 'ideas_between', arguments: { a_label: 'Mobility', b_label: 'Driving' } });
  assert.equal(prompt.messages.length, 1); assert.match(prompt.messages[0].content.text, /Never cite an ID/); ok('ideas_between');
  await call('compare', { a: { level: 0, id: 0 }, b: { level: 2, id: 0 } });
  const noBridge = await call('compare', { a: { level: 1, id: c1 }, b: { level: 1, id: c1 } });
  assert.equal(noBridge.bridge_note, 'no bridge-paper file for this pair in the snapshot');
  assert.ok(Math.abs(noBridge.cosine_distance) < 1e-12);
  assert.equal(calls.filter(u => u.endsWith('centroids-0.bin')).length, 1);
  assert.equal(calls.filter(u => u.endsWith('topics-1-6m.json')).length, 1); ok('centroids: all levels, missing pair, warm cache');
  failArxiv = true;
  const failed = await rpc('tools/call', { name: 'get_papers', arguments: { ids: ['2403.00899'] } });
  assert.equal(failed.isError, true); assert.match(failed.content[0].text, /arXiv API unavailable/);
  const invalid = await rpc('tools/call', { name: 'list_topics', arguments: { level: 9 } });
  assert.equal(invalid.isError, true); ok('API failure and schema validation');
  for (const verb of ['GET', 'DELETE']) assert.equal((await request('', {}, verb)).status, 405);
  assert.equal((await request('', {}, 'OPTIONS')).status, 204); ok('HTTP methods and CORS');
  const ip = '203.0.113.7, 10.0.0.1';
  for (let i = 0; i < 5; i++) assert.equal((await request('', {}, 'OPTIONS', ip)).status, 204);
  for (let i = 0; i < 60; i++) assert.equal((await request('tools/list', {}, 'POST', ip)).status, 200, `request ${i + 1}`);
  const limited = await request('tools/list', {}, 'POST', '203.0.113.7');
  assert.equal(limited.status, 429); assert.ok(Number(limited.headers['retry-after']) > 0);
  assert.deepEqual(limited.body, { jsonrpc: '2.0', error: { code: -32029, message: 'Rate limit: 60 requests per 10 minutes. Try again later.' }, id: null });
  assert.equal((await request('tools/list', {}, 'POST', '198.51.100.1')).status, 200);
  ok('rate limit: 61st request from one IP -> 429 (OPTIONS not counted)');
  failArxiv = false; process.env.UC_ARXIV_SPACING_MS = '30000';
  await call('get_papers', { ids: ['2401.00003'] });
  const busy = await rpc('tools/call', { name: 'get_papers', arguments: { ids: ['2401.00004'] } });
  assert.equal(busy.isError, true); assert.match(busy.content[0].text, /arXiv is busy, try again shortly/); ok('arXiv busy after 20 s wait');
} catch (e) { console.error(e); process.exitCode = 1; }
finally { globalThis.fetch = originalFetch; }
