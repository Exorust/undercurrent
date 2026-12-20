"""Local MCP endpoint for radar.serve: lets your own Claude read the map data and drive the open map page.

Connect:  claude mcp add --transport http undercurrent-local http://localhost:8765/mcp
The server speaks stateless Streamable HTTP with plain JSON replies (no SSE, no session id).
Drive tools push a command onto a per-tab queue stamped with a per-process EPOCH; each open map tab
long-polls POST /ui/poll with its tab_id/epoch, runs assigned commands, and reports per-command acks
and its current state on its next poll. Commands expire after 60 s if unclaimed.
"""
import json, secrets, threading, time

sv = None   # the radar.serve module, set by it at import (it runs as __main__, so a plain import would load a second copy)

PROTO = "2025-06-18"
EPOCH = secrets.token_hex(6)
CMD_TTL = 60.0                          # expire unclaimed queued commands older than 60 s
TAB_TTL = 30.0                          # tab considered open if polled within 30 s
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


# ---------- data helpers (reuse the HTTP handlers in-process) ----------

def _call(fn, **q):
    cur = sv.S.con.cursor()
    try: return fn(None, {k: str(v) for k, v in q.items() if v is not None}, None, cur)
    finally: cur.close()

def _win(a): return {"from": a.get("from"), "to": a.get("to")}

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
    rowmap = getattr(sv.S, "id_to_row", None)
    if rowmap is None: rowmap = {str(x): i for i, x in enumerate(sv.S.ids)}
    rows = [rowmap[i] for i in ids if i in rowmap]
    return rows, [i for i in ids if i not in rowmap]


# ---------- tools ----------

def t_list_topics(a):
    lv, lim = _level(a), min(int(a.get("limit", 40)), 300)
    t = _call(sv.h_topics, level=lv, **_win(a))
    sort_by = a.get("sort")
    key = (lambda x: x["recent"]) if sort_by in ("n", "papers") else (lambda x: x["growth"] if x["growth"] is not None else (9e9 if x["is_new"] else -1))
    rows = sorted(t["topics"], key=key, reverse=True)[:lim]
    for r in rows: r["arriving"] = [{"c": x.get("c"), "label": x.get("label")} for x in r.get("arriving", [])[:3]]
    return {"window": t["window"], "level": lv, "topics": rows}

def t_get_topic(a):
    lv = _level(a); return _call(sv.h_topic, level=lv, c=_topic(a, ("c", "id"), lv), **_win(a))

def t_links(a):
    lv, lim = _level(a), min(int(a.get("limit", 30)), 200)
    j = _call(sv.h_links, level=lv, **_win(a))
    out = j["bridge_links"]
    if a.get("topic") is not None or a.get("topic_id") is not None:
        c = _topic(a, ("topic", "topic_id"), lv); out = [x for x in out if c in (x["c1"], x["c2"])]
    lab = sv.S.lab[lv]
    return {"window": j["window"], "level": lv, "rule": j["rule"],
            "bridge_links": [{**x, "label1": lab[x["c1"]], "label2": lab[x["c2"]]} for x in out[:lim]]}

def t_map_state(a):
    now = time.time()
    with _cv:
        live = _live_tabs(now)
        req_tab = a.get("tab_id")
        if req_tab is not None:
            t = live.get(str(req_tab))
            return {"page_open": t is not None, "epoch": EPOCH, "tab_id": str(req_tab),
                    "tabs": sorted(live), "state": t["state"] if t else {}}
        if not live:
            return {"page_open": False, "epoch": EPOCH, "tab_id": None, "tabs": [], "state": {}}
        active = max(live, key=lambda tid: live[tid]["last_seen"])
        return {"page_open": True, "epoch": EPOCH, "tab_id": active,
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


LV = {"type": "integer", "enum": [0, 1, 2], "description": "0 sub-topic, 1 topic (default), 2 area"}
WIN = {"from": {"type": "string", "description": "YYYY-MM; give with `to`. Default: last 6 complete months"}, "to": {"type": "string"}}
CAP = {"caption": {"type": "string", "description": "short line shown on the map, e.g. why you highlighted this"}}
SLOT = {"slot": {"type": "string", "enum": ["A", "B"], "description": "put it in compare slot A or B"}}
TAB = {"tab_id": {"type": "string", "description": "target browser tab id (defaults to most-recently-active tab)"}}
INT = {"type": "integer"}
TOOLS = {
    "list_topics": (t_list_topics, "Rank map topics by corrected growth (default) or recent paper count (sort='n' or 'papers'). Gives topic ids for the other tools.",
                    {"level": LV, "sort": {"type": "string", "enum": ["growth", "n", "papers"]}, "limit": INT, **WIN}, []),
    "get_topic": (t_get_topic, "One topic: label, growth, history, terms and neighbours. Pass topic id as `c` or `id`.",
                  {"level": LV, "c": INT, "id": INT, **WIN}, []),
    "links": (t_links, "Bridge links between topics (overlaps: papers whose nearest neighbours sit in both). Optionally filter by `topic` or `topic_id`.",
              {"level": LV, "topic": INT, "topic_id": INT, "limit": INT, **WIN}, []),
    "map_state": (t_map_state, "What the user has selected on the open map page right now (A, B, current selection, evidence view, level, active tabs).",
                  {**TAB}, []),
    "show_topic": (t_show_topic, "Select and highlight a topic on the open map, zoomed to it. Pass topic id as `c` or `id`.",
                   {"level": LV, "c": INT, "id": INT, "zoom": {"type": "boolean"}, **SLOT, **CAP, **TAB}, []),
    "compare_topics": (t_compare_topics, "Highlight two topics as A and B; the map shows both and the A-vs-B comparison panel.",
                       {"level": LV, "a": INT, "b": INT, **CAP, **TAB}, ["a", "b"]),
    "show_link": (t_show_link, "Open the bridge (overlap) between two topics: switches to the connections view and lists the bridge papers. Only for pairs returned by `links`.",
                  {"level": LV, "c1": INT, "c2": INT, **CAP, **TAB}, ["c1", "c2"]),
    "search_map": (t_search_map, "Highlight papers matching a phrase (abstract phrase index) or a title substring.",
                   {"text": {"type": "string"}, "mode": {"type": "string", "enum": ["phrase", "title"]}, **SLOT, **CAP, **TAB}, ["text"]),
    "highlight_papers": (t_highlight_papers, "Highlight an arbitrary set of arXiv papers as one selection (e.g. papers you picked as an overlap).",
                         {"ids": {"type": "array", "items": {"type": "string"}}, "label": {"type": "string"}, **SLOT, **CAP, **TAB}, ["ids"]),
    "clear_map": (t_clear_map, "Clear all selections on the open map.", {**TAB}, []),
}
INSTRUCTIONS = ("Drives the user's local undercurrent map (arXiv CS papers) in their browser. Find topic ids with list_topics or links, "
                "then highlight with show_topic, compare_topics, show_link, search_map or highlight_papers; add a caption saying why. "
                "map_state tells you what the user selected by hand. Topic ids are per level; keep the level consistent.")


def h_mcp(h, q, body, cur):
    mid, method, params = body.get("id"), body.get("method"), body.get("params") or {}
    if mid is None:                                      # notification or response from the client
        h.send_bytes(202, b"", "text/plain"); return None
    def ok(result): return {"jsonrpc": "2.0", "id": mid, "result": result}
    if method == "initialize":
        return ok({"protocolVersion": params.get("protocolVersion") or PROTO, "capabilities": {"tools": {}},
                   "serverInfo": {"name": "undercurrent-local", "version": "0.1.0"}, "instructions": INSTRUCTIONS})
    if method == "ping": return ok({})
    if method == "tools/list":
        return ok({"tools": [{"name": n, "description": d, "inputSchema": {"type": "object", "properties": p, "required": r}}
                             for n, (_, d, p, r) in TOOLS.items()]})
    if method == "tools/call":
        t = TOOLS.get(params.get("name"))
        if t is None: return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"unknown tool {params.get('name')}"}}
        try: res, err = t[0](params.get("arguments") or {}), False
        except (ValueError, TypeError, sv.E) as e: res, err = {"error": getattr(e, "msg", None) or str(e)}, True
        return ok({"content": [{"type": "text", "text": json.dumps(res, default=lambda o: o.item() if hasattr(o, "item") else str(o))}], "isError": err})
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method {method} not found"}}


ROUTES = {("POST", "/mcp"): h_mcp, ("POST", "/ui/poll"): h_ui_poll}
