"""Local MCP endpoint for radar.serve: lets your own Claude read the map data and drive the open map page.

Connect:  claude mcp add --transport http undercurrent-local http://localhost:8765/mcp
The server speaks stateless Streamable HTTP with plain JSON replies (no SSE, no session id).
Drive tools push a command onto a per-tab queue stamped with a per-process EPOCH; each open map tab
long-polls POST /ui/poll with its tab_id/epoch, runs assigned commands, and reports per-command acks
and its current state on its next poll. Commands expire after 60 s if unclaimed.
"""
import collections, json, re, secrets, threading, time, urllib.parse
import numpy as np

sv = None   # the radar.serve module, set by it at import (it runs as __main__, so a plain import would load a second copy)

PROTO = "2025-06-18"
EPOCH = secrets.token_hex(6)
CMD_TTL = 60.0                          # expire unclaimed queued commands older than 60 s
TAB_TTL = 30.0                          # tab considered open if polled within 30 s
LENS_PALETTE = ("#2563eb", "#ea580c", "#16a34a")
HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{3,8}$")
_cv = threading.Condition()
_q, _seq = [], 0                        # queued commands; seq rises from 1 within EPOCH
_tabs = {}                              # tab_id -> {"state": {}, "last_seen": float, "last_seq": int, "epoch": str}
_results = {}                           # (EPOCH, seq) -> {"ok": bool, "err": str | None, "tab_id": str, "state": dict}


def _prune(now):
    """Drop unclaimed commands whose TTL has elapsed and bound memory of old queue/result records."""
    _q[:] = [c for c in _q if c["claimed"] or c["expires"] > now]
    if len(_q) > 200: del _q[:-200]
    if len(_results) > 500:
        for k in sorted(_results)[:-500]: _results.pop(k, None)


def _pending_for(tab_id, after, now):
    _prune(now)
    return [c for c in _q if c["tab_id"] == tab_id and c["seq"] > after and not c["claimed"] and c["expires"] > now]


def _live_tabs(now):
    return {tid: t for tid, t in _tabs.items() if now - t["last_seen"] <= TAB_TTL}


# ---------- page side ----------

def h_ui_poll(h, q, body, cur):
    """Page sends {tab_id?, epoch?, after?, acks?: [{seq, ok, err?}], done?, err?, error?, state?};
    returns {epoch, tab_id, cmds, seq} (waits up to 20 s for commands targeting tab_id)."""
    tab_id = str(body.get("tab_id") or "default")
    req_epoch = body.get("epoch")
    after = body.get("after")
    now = time.time()
    with _cv:
        _prune(now)
        tab = _tabs.setdefault(tab_id, {"state": {}, "last_seen": now, "last_seq": 0, "epoch": EPOCH})
        tab["last_seen"] = now
        tab["epoch"] = EPOCH
        if isinstance(body.get("state"), dict): tab["state"] = body["state"]
        # Epoch mismatch means this tab belongs to an older server process; ignore stale acks and reset it.
        if req_epoch is not None and req_epoch != EPOCH:
            _cv.notify_all()
            return {"epoch": EPOCH, "tab_id": tab_id, "cmds": [], "seq": _seq}
        acks = body.get("acks")
        if isinstance(acks, list):
            for item in acks:
                if not isinstance(item, dict): continue
                seq = item.get("seq") if isinstance(item.get("seq"), int) else item.get("id")
                if not isinstance(seq, int): continue
                err = item.get("err") if "err" in item else item.get("error")
                ok_flag = item.get("ok") if isinstance(item.get("ok"), bool) else (not err)
                _results[(EPOCH, seq)] = {"ok": ok_flag, "err": str(err) if err else None,
                                          "tab_id": tab_id, "state": dict(tab["state"])}
                tab["last_seq"] = max(tab["last_seq"], seq)
                for c in _q:
                    if c["seq"] == seq: c["claimed"] = True
        elif isinstance(body.get("done"), int):
            done = body["done"]
            err = body.get("err") if "err" in body else body.get("error")
            for c in _q:
                if c["tab_id"] == tab_id and c["seq"] < done and (EPOCH, c["seq"]) not in _results:
                    _results[(EPOCH, c["seq"])] = {"ok": True, "err": None, "tab_id": tab_id, "state": dict(tab["state"])}
            if (EPOCH, done) not in _results:
                _results[(EPOCH, done)] = {"ok": not bool(err), "err": str(err) if err else None,
                                           "tab_id": tab_id, "state": dict(tab["state"])}
            tab["last_seq"] = max(tab["last_seq"], done)
        _cv.notify_all()
        if not isinstance(after, int) or after < 0:
            return {"epoch": EPOCH, "tab_id": tab_id, "cmds": [], "seq": _seq}   # fresh page: do not replay old commands
        _cv.wait_for(lambda: bool(_pending_for(tab_id, after, time.time())), timeout=20)
        now = time.time()
        tab["last_seen"] = now
        ready = _pending_for(tab_id, after, now)
        for c in ready: c["claimed"] = True
        return {"epoch": EPOCH, "tab_id": tab_id, "cmds": [c["wire"] for c in ready],
                "seq": max([c["seq"] for c in ready]) if ready else _seq}


def drive(cmd, wait=20, tab_id=None):
    global _seq
    with _cv:
        now = time.time()
        _prune(now)
        live = _live_tabs(now)
        if tab_id is not None:
            target = str(tab_id)
            if target not in live:
                raise ValueError(f"tab {target!r} is not open or inactive. Active tabs: {', '.join(sorted(live)) or 'none'}.")
        else:
            if not live:
                raise ValueError(f"no map page is open. Open http://localhost:{sv.CFG['port']}/ in a browser, then try again.")
            target = max(live, key=lambda tid: live[tid]["last_seen"])
        _seq += 1; cid = _seq
        wire = {**cmd, "id": cid, "seq": cid, "epoch": EPOCH, "tab_id": target}
        entry = {"id": cid, "seq": cid, "epoch": EPOCH, "tab_id": target,
                 "created": now, "expires": now + CMD_TTL, "claimed": False, "wire": wire}
        _q.append(entry); del _q[:-200]
        _cv.notify_all()
        if not _cv.wait_for(lambda: (EPOCH, cid) in _results, timeout=wait):
            entry["expires"] = min(entry["expires"], time.time())   # expire immediately so timed-out command never executes late
            return {"ok": False, "epoch": EPOCH, "tab_id": target, "seq": cid,
                    "message": "the page did not confirm within %d s (still loading?)" % wait,
                    "state": _tabs[target]["state"]}
        res = _results[(EPOCH, cid)]
        if not res["ok"]: raise ValueError(f"the page reported: {res['err'] or 'command failed'}")
        return {"ok": True, "epoch": EPOCH, "tab_id": target, "seq": cid, "state": _tabs[target]["state"]}


def push_if_open(cmd, tab_id=None):
    """Opportunistically enqueue a command if a live tab is polling; never blocks or fails if none is open."""
    global _seq
    with _cv:
        now = time.time()
        _prune(now)
        live = _live_tabs(now)
        if not live: return False
        if tab_id is not None:
            target = str(tab_id)
            if target not in live: return False
        else:
            target = max(live, key=lambda tid: live[tid]["last_seen"])
        _seq += 1; cid = _seq
        wire = {**cmd, "id": cid, "seq": cid, "epoch": EPOCH, "tab_id": target}
        entry = {"id": cid, "seq": cid, "epoch": EPOCH, "tab_id": target,
                 "created": now, "expires": now + CMD_TTL, "claimed": False, "wire": wire}
        _q.append(entry); del _q[:-200]
        _cv.notify_all()
        return True


# ---------- data helpers (reuse the HTTP handlers in-process) ----------

def _call(fn, **q):
    cur = sv.S.con.cursor()
    try: return fn(None, {k: str(v) for k, v in q.items() if v is not None}, None, cur)
    finally: cur.close()

def _win(a):
    out = {"from": a.get("from"), "to": a.get("to")}
    if a.get("win") or a.get("window"):
        out["win"] = a.get("win") or a.get("window")
    return out

def _level(a, default=1):
    lv = a.get("level", default)
    if lv not in (0, 1, 2): raise ValueError("level must be 0 (sub-topic), 1 (topic) or 2 (area)")
    return lv

def _topic(a, keys, lv):
    if isinstance(keys, str): keys = (keys,)
    c = next((a[k] for k in keys if a.get(k) is not None), None)
    if not isinstance(c, int) or isinstance(c, bool) or not 0 <= c < sv.S.k[lv]:
        raise ValueError(f"{' / '.join(keys)} must be a topic id 0..{sv.S.k[lv] - 1} at level {lv}")
    return c

def _rows(ids):
    rows, missing = [], []
    seen = set()
    for raw in ids:
        aid, r = sv.resolve_arxiv_id(raw)
        if not aid or aid in seen: continue
        seen.add(aid)
        if r is not None: rows.append(r)
        else: missing.append(aid)
    return rows, missing


# ---------- evidence retrieval (local parity with mcp/api/mcp.js) ----------

_STOPWORDS = frozenset({
    "the", "and", "for", "with", "from", "that", "this", "into", "onto", "over", "under", "about", "after", "before",
    "between", "through", "during", "without", "within", "using", "used", "based", "towards", "toward", "across",
    "have", "has", "had", "were", "was", "are", "been", "being", "will", "would", "could", "should", "can", "may",
    "not", "but", "all", "any", "our", "their", "its", "more", "most", "less", "than", "then", "when", "where",
    "what", "which", "who", "how", "why", "very", "much", "many", "such", "only", "also", "just", "like", "make",
    "better", "improve", "improving", "improved", "reduce", "reducing", "increase", "increasing", "fast", "faster",
    "method", "methods", "approach", "approaches", "paper", "papers", "study", "work", "results", "new", "novel",
})
_TOK_RE = re.compile(r"[a-z0-9][a-z0-9_-]{1,}")


def _tokenize(text):
    toks = []
    for w in _TOK_RE.findall(str(text or "").lower()):
        cw = w.strip("_-")
        if len(cw) >= 2 and cw not in _STOPWORDS:
            toks.append(cw)
    return toks


def _bigrams(toks):
    return {f"{toks[i]} {toks[i + 1]}" for i in range(len(toks) - 1)}


def _clean_tldr(text, max_len=250):
    if not text: return None
    s = re.sub(r"\s+", " ", str(text)).strip()
    if not s: return None
    return s if len(s) <= max_len else s[:max_len - 1].rstrip() + "…"


def t_find_experiment_evidence(a):
    goal = str(a.get("goal") or "").strip()
    if not goal or len(goal) > 2000:
        raise ValueError("goal must be a non-empty string (<= 2000 chars)")
    bottleneck = str(a.get("bottleneck") or "").strip()
    if len(bottleneck) > 1000:
        raise ValueError("bottleneck must be <= 1000 chars")
    tried_raw = a.get("tried") or []
    if not isinstance(tried_raw, list) or len(tried_raw) > 50:
        raise ValueError("tried must be a list of up to 50 strings")
    tried_phrases = [str(s).strip().lower() for s in tried_raw if str(s).strip()]
    seed_raw = a.get("seed_ids") or []
    if not isinstance(seed_raw, list) or len(seed_raw) > 20:
        raise ValueError("seed_ids must be a list of up to 20 arXiv IDs")
    require_code = bool(a.get("require_code", False))
    limit = a.get("limit", 8)
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 30:
        raise ValueError("limit must be an integer in 1..30")

    S = sv.S
    goal_toks = _tokenize(goal); goal_set = set(goal_toks); goal_bi = _bigrams(goal_toks)
    bot_toks = _tokenize(bottleneck); bot_set = set(bot_toks); bot_bi = _bigrams(bot_toks)
    tried_only_toks = {t for ph in tried_phrases for t in _tokenize(ph) if t not in goal_set and t not in bot_set}

    seed_clean, seed_rows, seed_topics = [], [], set()
    for raw in seed_raw:
        aid, r = sv.resolve_arxiv_id(raw)
        if not aid: continue
        seed_clean.append(aid)
        if r is not None:
            seed_rows.append(r)
            c1 = int(S.L[1][r])
            if c1 >= 0: seed_topics.add(c1)
    seed_set = set(seed_clean)

    seed_vec = None
    if seed_rows:
        v = S.V[seed_rows].mean(axis=0).astype(np.float64)
        nrm = float(np.linalg.norm(v))
        if nrm > 1e-12: seed_vec = v / nrm

    # Build lightweight per-L1 text metadata from in-memory labels, L0 child labels, and phrase_topics
    child_labels = collections.defaultdict(list)
    for c0, (p1, _) in S.parent.get((0, 1), {}).items():
        if 0 <= c0 < len(S.lab[0]):
            child_labels[int(p1)].append(S.lab[0][c0])

    cur = S.con.cursor()
    try:
        topic_phrases = collections.defaultdict(list)
        if "phrase_topics" in S.tables:
            for c, ph in cur.execute("select cluster, phrase from phrase_topics where level = 1 and cluster >= 0").fetchall():
                topic_phrases[int(c)].append(str(ph))

        # Score all level-1 topics using labels, child sub-topic labels, phrases, seeds, and live centroid vectors
        seed_sims = (S.C[1] @ seed_vec) if seed_vec is not None and len(S.C[1]) else None
        topic_scores = {}
        for c in range(S.k[1]):
            a_id = sv.area_of(1, c)
            area_lab = S.lab[2][a_id] if a_id is not None and 0 <= a_id < len(S.lab[2]) else ""
            header_text = " ".join([S.lab[1][c], area_lab] + child_labels.get(c, []) + topic_phrases.get(c, [])).lower()
            t_toks = _tokenize(header_text); t_set = set(t_toks); t_bi = _bigrams(t_toks)
            hit_goal = [w for w in goal_set if w in t_set]
            hit_bot = [w for w in bot_set if w in t_set]
            score = len(hit_goal) * 2.0 + len(hit_bot) * 1.5
            for b in goal_bi:
                if b in t_bi: score += 3.0
            for b in bot_bi:
                if b in t_bi: score += 2.5
            has_seed = c in seed_topics
            if has_seed: score += 8.0
            if seed_sims is not None:
                sim_val = float(seed_sims[c])
                if sim_val > 0.25: score += sim_val * 4.0
            for tr in tried_phrases:
                if len(tr) >= 3 and tr in header_text: score -= 1.5
            topic_scores[c] = {"c": c, "score": score, "hit_goal": hit_goal, "hit_bot": hit_bot,
                               "has_seed": has_seed, "via_bridge": False, "bridge_from": None}

        # Lexical fallback on paper titles if no topic matched lexically and no seeds mapped
        direct_title_rows = collections.defaultdict(list)
        if not any(x["score"] > 0 for x in topic_scores.values()) and goal_toks:
            probes = sorted(goal_set, key=len, reverse=True)[:3]
            for kw in probes:
                if len(kw) < 3: continue
                for r_, in cur.execute(
                    "select pi.row from papers p join point_index pi using(id) where contains(lower(p.title), ?) limit 150",
                    [kw],
                ).fetchall():
                    ri = int(r_); c1 = int(S.L[1][ri])
                    if c1 >= 0:
                        direct_title_rows[c1].append(ri)
                        topic_scores[c1]["score"] += 1.5
                        if kw not in topic_scores[c1]["hit_goal"]:
                            topic_scores[c1]["hit_goal"].append(kw)

        direct_top = sorted([x for x in topic_scores.values() if x["score"] > 0],
                            key=lambda x: (-x["score"], -S.tinfo.get((1, x["c"]), ("", 0))[1]))[:6]

        # Expand top topics via bridge links (topic_links) or live centroid cosine neighbors (S.C[1])
        cand_map = {x["c"]: dict(x) for x in direct_top}
        if direct_top:
            direct_ids = [x["c"] for x in direct_top]
            bridge_nbrs = collections.defaultdict(list)
            if "topic_links" in S.tables:
                for c1, c2, nb in cur.execute(
                    """select c1, c2, sum(n_bridge) as nb from topic_links
                       where level = 1 and (c1 in (select unnest(?::int[])) or c2 in (select unnest(?::int[])))
                       group by 1, 2 order by nb desc""",
                    [direct_ids, direct_ids],
                ).fetchall():
                    c1, c2, nb = int(c1), int(c2), int(nb or 0)
                    if c1 in cand_map: bridge_nbrs[c1].append((nb, c2))
                    if c2 in cand_map: bridge_nbrs[c2].append((nb, c1))
            for x in direct_top:
                c = x["c"]
                nbrs = [cid for _, cid in sorted(bridge_nbrs.get(c, []), reverse=True)[:4]]
                if not nbrs and len(S.C[1]) > 1:
                    sims = S.C[1] @ S.C[1][c]
                    sims[c] = -2.0
                    nbrs = [int(i) for i in np.argsort(-sims)[:3] if sims[i] > 0.3]
                for nbr_id in nbrs:
                    if nbr_id in cand_map or not (0 <= nbr_id < S.k[1]): continue
                    base = topic_scores[nbr_id]
                    cand_map[nbr_id] = {
                        "c": nbr_id,
                        "score": x["score"] * 0.45 + max(0.0, base["score"]),
                        "hit_goal": base["hit_goal"],
                        "hit_bot": base["hit_bot"],
                        "has_seed": base["has_seed"],
                        "via_bridge": True,
                        "bridge_from": S.lab[1][c],
                    }

        if cand_map:
            cand_topics = sorted(cand_map.values(), key=lambda x: -x["score"])[:12]
        else:
            cand_topics = sorted(topic_scores.values(), key=lambda x: -S.tinfo.get((1, x["c"]), ("", 0))[1])[:5]

        cand_cids = [x["c"] for x in cand_topics]
        code_rows_by_topic = collections.defaultdict(list)
        if "paper_comments" in S.tables and cand_cids:
            for ri, c1 in cur.execute(
                """select pi.row, pi.l1 from point_index pi join paper_comments c using(id)
                   where pi.l1 in (select unnest(?::int[])) and c.code_url is not null""",
                [cand_cids],
            ).fetchall():
                code_rows_by_topic[int(c1)].append(int(ri))

        # Gather bounded candidate paper rows per candidate topic
        paper_topic_entry = {}
        for entry in cand_topics:
            c = entry["c"]
            rows_c = np.nonzero(S.L[1] == c)[0]
            if not len(rows_c): continue
            picked = []
            seen_local = set()
            def take(arr, cap):
                cnt = 0
                for r in arr:
                    ri = int(r)
                    if ri in seen_local: continue
                    seen_local.add(ri); picked.append(ri); cnt += 1
                    if cnt >= cap: break
            if direct_title_rows.get(c):
                take(direct_title_rows[c], 12)
            if code_rows_by_topic.get(c):
                cr = np.asarray(code_rows_by_topic[c], np.int64)
                cr = cr[np.lexsort((-S.cit[cr], -S.month[cr]))]
                take(cr, 12)
            if seed_vec is not None:
                v_c = S.V[rows_c]
                nrms = np.maximum(np.linalg.norm(v_c, axis=1), 1e-12)
                s_c = (v_c @ seed_vec) / nrms
                take(rows_c[np.argsort(-s_c)[:10]], 10)
            take(sv.newest(rows_c, 10), 10)
            take(sv.by_cites(rows_c, 8), 8)
            for ri in picked:
                if ri not in paper_topic_entry:
                    paper_topic_entry[ri] = entry

        cand_rows = list(paper_topic_entry.keys())
        meta_by_id = {}
        extra_by_id = {}
        if cand_rows:
            cand_ids = [str(S.ids[r]) for r in cand_rows]
            for pid, title, ab, tldr in cur.execute(
                """select p.id, p.title, left(p.abstract, 400), s.tldr
                   from papers p left join s2_meta s using(id)
                   where p.id in (select unnest(?::varchar[]))""",
                [cand_ids],
            ).fetchall():
                meta_by_id[str(pid)] = (title, ab, tldr)
            extra_by_id = sv.pextra(cur, cand_ids)
    finally:
        cur.close()

    port = sv.CFG["port"]
    seen_papers = set()
    ranked = []
    for r in cand_rows:
        aid = str(S.ids[r])
        if not aid or aid in seed_set or aid in seen_papers: continue
        entry = paper_topic_entry[r]
        c = entry["c"]
        title, ab, tldr_raw = meta_by_id.get(aid, (None, None, None))
        venue, code_url = extra_by_id.get(aid, (None, None))
        tldr = _clean_tldr(tldr_raw, 250)
        p_text = f"{title or ''} {tldr_raw or ab or ''}".lower()
        p_toks = _tokenize(p_text); p_set = set(p_toks); p_bi = _bigrams(p_toks)
        p_goal_hits = [w for w in goal_set if w in p_set]
        p_bot_hits = [w for w in bot_set if w in p_set]
        tried_phrase_hits = [tr for tr in tried_phrases if len(tr) >= 3 and tr in p_text]
        tried_tok_hits = [w for w in tried_only_toks if w in p_set]
        if tried_phrase_hits and not p_goal_hits and not p_bot_hits:
            continue
        p_score = entry["score"] * 0.6 + len(p_goal_hits) * 2.5 + len(p_bot_hits) * 2.0
        for b in goal_bi:
            if b in p_bi: p_score += 3.5
        for b in bot_bi:
            if b in p_bi: p_score += 2.5
        seed_cos = None
        if seed_vec is not None:
            vr = S.V[r].astype(np.float64)
            vn = float(np.linalg.norm(vr))
            if vn > 1e-12:
                seed_cos = float((vr @ seed_vec) / vn)
                if seed_cos > 0: p_score += seed_cos * 3.0
        if code_url: p_score += 1.5
        cp = sv.citpct(r)
        if cp is not None: p_score += (cp / 100.0) * 0.5
        if tried_phrase_hits: p_score -= len(tried_phrase_hits) * 4.0
        if tried_tok_hits and not p_goal_hits and not p_bot_hits:
            p_score -= len(tried_tok_hits) * 2.0

        seen_papers.add(aid)
        reasons = []
        if p_goal_hits: reasons.append(f"matches goal ({', '.join(p_goal_hits[:4])})")
        if p_bot_hits: reasons.append(f"addresses bottleneck ({', '.join(p_bot_hits[:3])})")
        if entry["has_seed"]: reasons.append("shares topic with seed paper")
        elif seed_cos is not None and seed_cos >= 0.5: reasons.append(f"vector neighbor to seed (cos={seed_cos:.2f})")
        if entry["via_bridge"] and entry["bridge_from"]:
            reasons.append(f'adjacent bridge topic to "{entry["bridge_from"]}"')
        if not reasons and entry["hit_goal"]:
            reasons.append(f"top evidence in matching topic ({', '.join(entry['hit_goal'][:3])})")
        if not reasons: reasons.append(f'high-signal paper in "{S.lab[1][c]}"')
        if code_url: reasons.append("has public code")
        if cp is not None and cp >= 85: reasons.append(f"citation p{cp}")
        if tried_phrase_hits: reasons.append(f'note: overlaps tried term "{tried_phrase_hits[0]}"')

        ranked.append((p_score, cp if cp is not None else -1, int(S.cit[r]), {
            "id": aid,
            "title": title,
            "tldr": tldr,
            "code_url": code_url,
            "venue": venue,
            "cit_pct": cp,
            "topic_id": c,
            "topic_label": S.lab[1][c],
            "map_url": f"http://localhost:{port}/?paper={urllib.parse.quote(aid)}",
            "reason": "; ".join(reasons),
        }))

    ranked.sort(key=lambda x: (-x[0], -x[1], -x[2]))

    insufficient_code_evidence = False
    note = None
    fallback_papers = []
    if require_code:
        with_code = [x[3] for x in ranked if x[3]["code_url"]]
        without_code = [x[3] for x in ranked if not x[3]["code_url"]]
        selected = with_code[:limit]
        if len(selected) < limit:
            insufficient_code_evidence = True
            fallback_papers = without_code[:limit - len(selected)]
            note = (f"Insufficient code evidence: only {len(selected)} matching paper(s) with code_url found "
                    f"(requested {limit}); included {len(fallback_papers)} non-code fallback paper(s).")
    else:
        selected = [x[3] for x in ranked[:limit]]

    out = {
        "snapshot_id": S.run_id,
        "as_of_date": S.as_of_date,
        "query": {
            "goal": goal,
            "bottleneck": bottleneck or None,
            "tried": tried_phrases,
            "seed_ids": seed_clean,
            "require_code": require_code,
            "limit": limit,
        },
        "papers": selected,
        "insufficient_code_evidence": insufficient_code_evidence,
    }
    if note: out["note"] = note
    if require_code and insufficient_code_evidence: out["fallback_papers"] = fallback_papers
    return out


# ---------- tools ----------

def t_list_topics(a):
    lv, lim = _level(a), min(int(a.get("limit", 40)), 300)
    t = _call(sv.h_topics, level=lv, **_win(a))
    sort_by = a.get("sort")
    key = (lambda x: x["recent"]) if sort_by in ("n", "papers") else (lambda x: x["growth"] if x["growth"] is not None else (9e9 if x["is_new"] else -1))
    rows = sorted(t["topics"], key=key, reverse=True)[:lim]
    for r in rows: r["arriving"] = [{"c": x.get("c"), "label": x.get("label")} for x in r.get("arriving", [])[:3]]
    return {"snapshot_id": sv.S.run_id, "window": t["window"], "level": lv, "topics": rows}

def t_get_topic(a):
    lv = _level(a)
    out = _call(sv.h_topic, level=lv, c=_topic(a, ("c", "id"), lv), **_win(a))
    return {"snapshot_id": sv.S.run_id, **out}

def t_links(a):
    lv, lim = _level(a), min(int(a.get("limit", 30)), 200)
    extra_q = {"cross_area": "1"} if a.get("cross_area_only") else {}
    j = _call(sv.h_links, level=lv, **_win(a), **extra_q)
    out = j["bridge_links"]
    if a.get("topic") is not None or a.get("topic_id") is not None:
        c = _topic(a, ("topic", "topic_id"), lv); out = [x for x in out if c in (x["c1"], x["c2"])]
    lab = sv.S.lab[lv]
    return {"snapshot_id": sv.S.run_id, "window": j["window"], "level": lv, "rule": j["rule"],
            "bridge_links": [{**x, "label1": lab[x["c1"]], "label2": lab[x["c2"]]} for x in out[:lim]]}

def t_map_state(a):
    now = time.time()
    with _cv:
        live = _live_tabs(now)
        req_tab = a.get("tab_id")
        if req_tab is not None:
            t = live.get(str(req_tab))
            return {"snapshot_id": sv.S.run_id, "page_open": t is not None, "epoch": EPOCH, "tab_id": str(req_tab),
                    "tabs": sorted(live), "state": t["state"] if t else {}}
        if not live:
            return {"snapshot_id": sv.S.run_id, "page_open": False, "epoch": EPOCH, "tab_id": None, "tabs": [], "state": {}}
        active = max(live, key=lambda tid: live[tid]["last_seen"])
        return {"snapshot_id": sv.S.run_id, "page_open": True, "epoch": EPOCH, "tab_id": active,
                "tabs": sorted(live), "state": live[active]["state"]}

def _cap(a): return {"caption": str(a["caption"])[:300]} if a.get("caption") else {}

def _slot(a):
    s = a.get("slot")
    if s not in (None, "A", "B"): raise ValueError("slot must be A or B")
    return {"slot": s} if s else {}

def t_show_topic(a):
    lv = _level(a)
    return drive({"op": "topic", "level": lv, "c": _topic(a, ("c", "id"), lv), "zoom": a.get("zoom", True),
                  **_slot(a), **_cap(a)}, tab_id=a.get("tab_id"))

def t_compare_topics(a):
    lv = _level(a); x, y = _topic(a, "a", lv), _topic(a, "b", lv)
    if x == y: raise ValueError("a and b must differ")
    return drive({"op": "compare", "level": lv, "a": x, "b": y, **_cap(a)}, tab_id=a.get("tab_id"))

def t_show_link(a):
    lv = _level(a); x, y = _topic(a, "c1", lv), _topic(a, "c2", lv)
    if x == y: raise ValueError("c1 and c2 must differ")
    return drive({"op": "link", "level": lv, "c1": min(x, y), "c2": max(x, y), **_cap(a)}, tab_id=a.get("tab_id"))

def t_search_map(a):
    text = str(a.get("text") or "").strip()
    if not text: raise ValueError("text is required")
    mode = a.get("mode", "phrase")
    if mode not in ("phrase", "title"): raise ValueError("mode must be phrase or title")
    return drive({"op": "search", "text": text[:200], "mode": mode, **_slot(a), **_cap(a)}, tab_id=a.get("tab_id"))

def t_highlight_papers(a):
    ids = a.get("ids")
    if not isinstance(ids, list) or not ids or len(ids) > 5000: raise ValueError("ids must be a list of 1..5000 arXiv ids")
    rows, missing = _rows([str(i) for i in ids])
    if not rows: raise ValueError(f"none of the {len(ids)} ids are on the map")
    out = drive({"op": "papers", "rows": rows, "label": str(a.get("label") or f"{len(rows)} papers from Claude")[:120],
                 **_slot(a), **_cap(a)}, tab_id=a.get("tab_id"))
    return {**out, "n_on_map": len(rows), "missing": missing[:50]}

def t_clear_map(a): return drive({"op": "clear"}, tab_id=a.get("tab_id"))


# ---------- local experiment run tracking (Phase 4) ----------

def t_start_run(a):
    return sv.exp_start(
        name=a.get("name"),
        goal=a.get("goal"),
        metric=a.get("metric"),
        direction=a.get("direction"),
        seed_arxiv_ids=a.get("seed_arxiv_ids"),
    )

def t_log_step(a):
    res = sv.exp_log_step(
        experiment_id=a.get("experiment_id"),
        step=a.get("step"),
        status=a.get("status"),
        metric=a.get("metric"),
        description=a.get("description"),
        arxiv_ids=a.get("arxiv_ids"),
        files_touched=a.get("files_touched"),
        finish=bool(a.get("finish", False)),
    )
    push_if_open({"op": "run_step", "experiment_id": res["experiment_id"], "step": res["step"]}, tab_id=a.get("tab_id"))
    return res

def t_get_run(a):
    eid = a.get("experiment_id")
    if not isinstance(eid, str) or not eid.strip():
        raise ValueError("experiment_id is required")
    cur = sv.S.con.cursor()
    try: return sv.exp_get(cur, eid)
    finally: cur.close()

def t_open_trace(a):
    eid = a.get("experiment_id")
    if not isinstance(eid, str) or not eid.strip():
        raise ValueError("experiment_id is required")
    eid = eid.strip()
    if not sv.exp_exists(eid):
        raise ValueError(f"experiment {eid} not found")
    trace_url = f"http://localhost:{sv.CFG['port']}/?run={eid}"
    tab_id = a.get("tab_id")
    with _cv:
        live = _live_tabs(time.time())
        has_target = (str(tab_id) in live) if tab_id is not None else bool(live)
    if not has_target:
        return {"experiment_id": eid, "trace_url": trace_url, "pushed": False}
    res = drive({"op": "run", "experiment_id": eid}, tab_id=tab_id)
    out = {"experiment_id": eid, "trace_url": trace_url, "pushed": bool(res.get("ok"))}
    if "state" in res: out["page_state"] = res["state"]
    if not res.get("ok") and res.get("message"): out["message"] = res["message"]
    return out


# ---------- minimal ephemeral Tier 1 agent lens (Phase 5 / F63) ----------

def _validate_hex_color(color, idx):
    if color is None or color == "":
        return LENS_PALETTE[idx % len(LENS_PALETTE)]
    if not isinstance(color, str):
        raise ValueError(f"group {idx} color must be a hex string like #2563eb")
    c = color.strip()
    if not HEX_COLOR_RE.fullmatch(c) or len(c) not in (4, 5, 7, 9):
        raise ValueError(f"group {idx} color {c!r} is invalid; expected #RGB, #RGBA, #RRGGBB, or #RRGGBBAA")
    return c


def t_render_lens(a):
    title = a.get("title")
    if not isinstance(title, str) or not title.strip() or len(title.strip()) > 120:
        raise ValueError("title must be a non-empty string (<= 120 chars)")
    title = title.strip()
    note = a.get("note")
    if note is None:
        note_clean = ""
    else:
        if not isinstance(note, str) or len(note) > 600:
            raise ValueError("note must be plain text (<= 600 chars)")
        note_clean = note.strip()
    groups = a.get("groups")
    if not isinstance(groups, list) or not (1 <= len(groups) <= 3):
        raise ValueError("groups must be a list of 1 to 3 paper groups")

    total_ids = 0
    resolved_groups = []
    mapped_total = 0
    missing_total = 0
    for idx, g in enumerate(groups):
        if not isinstance(g, dict):
            raise ValueError(f"group {idx} must be an object with label, color, and ids")
        label = g.get("label")
        if not isinstance(label, str) or not label.strip() or len(label.strip()) > 80:
            raise ValueError(f"group {idx} label must be a non-empty string (<= 80 chars)")
        color = _validate_hex_color(g.get("color"), idx)
        raw_ids = g.get("ids")
        if not isinstance(raw_ids, list) or not raw_ids or not all(isinstance(x, str) for x in raw_ids):
            raise ValueError(f"group {idx} ids must be a non-empty list of arXiv ID strings")
        total_ids += len(raw_ids)
        if total_ids > 500:
            raise ValueError("total ids across all lens groups must be <= 500")
        mapped_ids, mapped_rows, missing_ids = [], [], []
        seen = set()
        for raw in raw_ids:
            aid, r = sv.resolve_arxiv_id(raw)
            if not aid or aid in seen: continue
            seen.add(aid)
            if r is not None:
                mapped_ids.append(aid); mapped_rows.append(r)
            else:
                missing_ids.append(aid)
        mapped_total += len(mapped_rows)
        missing_total += len(missing_ids)
        resolved_groups.append({
            "label": label.strip(),
            "color": color,
            "ids": mapped_ids,
            "rows": mapped_rows,
            "missing": missing_ids,
        })
    if mapped_total == 0:
        raise ValueError("none of the provided lens ids are on the map")

    res = drive({"op": "lens", "title": title, "note": note_clean, "groups": resolved_groups}, tab_id=a.get("tab_id"))
    return {
        "pushed": bool(res.get("ok")),
        "epoch": res.get("epoch"),
        "tab_id": res.get("tab_id"),
        "seq": res.get("seq"),
        "mapped_total": mapped_total,
        "missing_total": missing_total,
        "groups_summary": [
            {"label": g["label"], "color": g["color"], "mapped": len(g["rows"]), "missing": len(g["missing"])}
            for g in resolved_groups
        ],
        "state": res.get("state"),
    }


def t_clear_lens(a):
    res = drive({"op": "clear_lens"}, tab_id=a.get("tab_id"))
    return {"pushed": bool(res.get("ok")), **res}


LV = {"type": "integer", "enum": [0, 1, 2], "description": "0 sub-topic, 1 topic (default), 2 area"}
WIN = {
    "from": {"type": "string", "description": "YYYY-MM; give with `to`. Default: last 6 complete months"},
    "to": {"type": "string"},
    "win": {"type": "string", "enum": ["28d"], "description": "optional '28d' trailing daily window"},
}
CAP = {"caption": {"type": "string", "description": "short line shown on the map, e.g. why you highlighted this"}}
SLOT = {"slot": {"type": "string", "enum": ["A", "B"], "description": "put it in compare slot A or B"}}
TAB = {"tab_id": {"type": "string", "description": "target browser tab id (defaults to most-recently-active tab)"}}
INT = {"type": "integer"}
STR = {"type": "string"}
STR_LIST = {"type": "array", "items": STR}
RO = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}
RW = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False}

# name -> (handler, description, properties, required, annotations)
TOOLS = {
    "list_topics": (t_list_topics, "Rank map topics by corrected growth (default) or recent paper count (sort='n' or 'papers'). Gives topic ids for the other tools.",
                    {"level": LV, "sort": {"type": "string", "enum": ["growth", "n", "papers"]}, "limit": INT, **WIN}, [], RO),
    "get_topic": (t_get_topic, "One topic: label, growth, history, terms and neighbours. Pass topic id as `c` or `id`.",
                  {"level": LV, "c": INT, "id": INT, **WIN}, [], RO),
    "links": (t_links, "Bridge links between topics (overlaps: papers whose nearest neighbours sit in both). Optionally filter by `topic` or `topic_id`, or `cross_area_only`.",
              {"level": LV, "topic": INT, "topic_id": INT, "cross_area_only": {"type": "boolean"}, "limit": INT, **WIN}, [], RO),
    "map_state": (t_map_state, "What the user has selected on the open map page right now (A, B, current selection, evidence view, level, active tabs).",
                  {**TAB}, [], RO),
    "find_experiment_evidence": (
        t_find_experiment_evidence,
        "Retrieve grounded, ranked paper evidence for an experiment goal and bottleneck from live local cluster labels, vectors, tldrs, and code links.",
        {"goal": STR, "bottleneck": STR, "tried": STR_LIST, "seed_ids": STR_LIST,
         "require_code": {"type": "boolean"}, "limit": INT},
        ["goal"], RO,
    ),
    "show_topic": (t_show_topic, "Select and highlight a topic on the open map, zoomed to it. Pass topic id as `c` or `id`.",
                   {"level": LV, "c": INT, "id": INT, "zoom": {"type": "boolean"}, **SLOT, **CAP, **TAB}, [], RW),
    "compare_topics": (t_compare_topics, "Highlight two topics as A and B; the map shows both and the A-vs-B comparison panel.",
                       {"level": LV, "a": INT, "b": INT, **CAP, **TAB}, ["a", "b"], RW),
    "show_link": (t_show_link, "Open the bridge (overlap) between two topics: switches to the connections view and lists the bridge papers. Only for pairs returned by `links`.",
                  {"level": LV, "c1": INT, "c2": INT, **CAP, **TAB}, ["c1", "c2"], RW),
    "search_map": (t_search_map, "Highlight papers matching a phrase (abstract phrase index) or a title substring.",
                   {"text": STR, "mode": {"type": "string", "enum": ["phrase", "title"]}, **SLOT, **CAP, **TAB}, ["text"], RW),
    "highlight_papers": (t_highlight_papers, "Highlight an arbitrary set of arXiv papers as one selection (e.g. papers you picked as an overlap).",
                         {"ids": STR_LIST, "label": STR, **SLOT, **CAP, **TAB}, ["ids"], RW),
    "clear_map": (t_clear_map, "Clear all selections on the open map.", {**TAB}, [], RW),
    "start_run": (
        t_start_run,
        "Start a tracked local experiment run in workbench.duckdb and return its experiment_id and local trace_url.",
        {"name": STR, "goal": STR, "metric": STR,
         "direction": {"type": "string", "enum": ["min", "max", "lower", "higher"]},
         "seed_arxiv_ids": STR_LIST},
        ["name", "goal", "metric"], RW,
    ),
    "log_step": (
        t_log_step,
        "Idempotently record or update an observed experiment step (upserted on experiment_id + step) with optional arXiv provenance and finish flag.",
        {"experiment_id": STR, "step": INT, "status": STR, "metric": {"type": "number"},
         "description": STR, "arxiv_ids": STR_LIST, "files_touched": STR_LIST,
         "finish": {"type": "boolean"}, **TAB},
        ["experiment_id", "step", "status", "description"], RW,
    ),
    "get_run": (
        t_get_run,
        "Read an experiment run's metadata, observed steps, and resolved map coordinates for cited arXiv papers.",
        {"experiment_id": STR},
        ["experiment_id"], RO,
    ),
    "open_trace": (
        t_open_trace,
        "Open an experiment run trace on the active local browser tab (pushes op='run' over /ui/poll) and return trace_url.",
        {"experiment_id": STR, **TAB},
        ["experiment_id"], RW,
    ),
    "render_lens": (
        t_render_lens,
        "Render an ephemeral Tier 1 agent lens on the open map: title, plain-text note, and 1..3 colored paper groups (<=500 total IDs).",
        {
            "title": STR,
            "note": STR,
            "groups": {
                "type": "array",
                "minItems": 1,
                "maxItems": 3,
                "items": {
                    "type": "object",
                    "properties": {"label": STR, "color": STR, "ids": STR_LIST},
                    "required": ["label", "ids"],
                },
            },
            **TAB,
        },
        ["title", "groups"], RW,
    ),
    "clear_lens": (
        t_clear_lens,
        "Clear the active ephemeral agent lens on the open map and restore prior map state.",
        {**TAB}, [], RW,
    ),
}
INSTRUCTIONS = ("Drives the user's local undercurrent map (arXiv CS papers) in their browser and tracks local experiment runs in workbench.duckdb. "
                "Use find_experiment_evidence, list_topics, get_topic, or links for grounded literature evidence (snapshot_id identifies the map snapshot). "
                "Use start_run, log_step, get_run, and open_trace to track autoresearch runs (experiment_id identifies the run). "
                "Use render_lens/clear_lens or show_topic/compare_topics/show_link/search_map/highlight_papers to drive the open browser map.")


def h_mcp(h, q, body, cur):
    mid, method, params = body.get("id"), body.get("method"), body.get("params") or {}
    if mid is None:                                      # notification or response from the client
        h.send_bytes(202, b"", "text/plain"); return None
    def ok(result): return {"jsonrpc": "2.0", "id": mid, "result": result}
    if method == "initialize":
        return ok({"protocolVersion": params.get("protocolVersion") or PROTO, "capabilities": {"tools": {}},
                   "serverInfo": {"name": "undercurrent-local", "version": "0.2.0"}, "instructions": INSTRUCTIONS})
    if method == "ping": return ok({})
    if method == "tools/list":
        return ok({"tools": [
            {"name": n, "description": d, "inputSchema": {"type": "object", "properties": p, "required": r}, "annotations": ann}
            for n, (_, d, p, r, ann) in TOOLS.items()
        ]})
    if method == "tools/call":
        t = TOOLS.get(params.get("name"))
        if t is None: return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"unknown tool {params.get('name')}"}}
        try: res, err = t[0](params.get("arguments") or {}), False
        except (ValueError, TypeError, sv.E) as e: res, err = {"error": getattr(e, "msg", None) or str(e)}, True
        return ok({"content": [{"type": "text", "text": json.dumps(res, default=lambda o: o.item() if hasattr(o, "item") else str(o))}], "isError": err})
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method {method} not found"}}


ROUTES = {("POST", "/mcp"): h_mcp, ("POST", "/ui/poll"): h_ui_poll}
