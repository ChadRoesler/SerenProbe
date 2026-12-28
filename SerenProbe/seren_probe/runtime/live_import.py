"""
seren_probe.live_import
=======================
Copy data from a LIVE Loci/Memory into the throwaway container store, so a
ProbeConfig can validate against real data without ever writing to the real
store. READ-ONLY on the live side - the ONLY verbs sent to a live_url are GETs;
every write lands on the container target. Triggered by a node's LiveStoreUrl
(topology.ResolvedNode.live_url).

A copy keeps the story, not just the facts. A real store's past is what the
supersession and satellite metrics measure, and an import that flattened it
would hand the harness a store that never changed its mind.

Read contract:
  Loci   <- GET /facts?include_superseded=true -> every row, live and retired
  Memory <- GET /short | /near                 -> {entries: [{id, content, metadata}]}
            GET /long?include_superseded=true&include_satellites=true
                                               -> cores, superseded cores, satellites
           (near's `content` IS the intent - SerenMemory stores it as the document)
Write contract mirrors seed_dataset.seed_from_plan:
  Loci   -> the writes that made the live store, replayed in the order they
            happened: POST /fact per value (a key's history rebuilt by supersession),
            POST /fact/move where a value went to a new address, DELETE /fact where
            a key was forgotten; each change with its why_changed when the live
            store kept one. A target with no /fact/move (a Loci from before it)
            takes a move as a new fact and a forget, counted as flattened
  Memory -> POST /short | /near; long-term through approved drafts (the seeder's
            _land_long): each core with its satellites, each supersession as one
"""
from __future__ import annotations

from urllib.parse import urlencode


# ── default httpx transports (lazy import so the pure logic imports clean) ──
def _post(url, path, body, timeout=30.0):
    import httpx
    r = httpx.post(f"{url}{path}", json=body, timeout=timeout)
    r.raise_for_status()
    return r.json() if r.content else {}


def _get(url, path, params=None, timeout=30.0, headers=None):
    import httpx
    r = httpx.get(f"{url}{path}", params=params or {}, timeout=timeout, headers=headers or None)
    r.raise_for_status()
    return r.json() if r.content else {}


class LiveStoreRefused(Exception):
    """A live store could not be read for the copy, said so that whoever wrote the
    config knows which node, which store and what to do about it."""


def _reader(node, get, key_of):
    """The read function for one node's live store. With a LiveStoreKey the key
    Probe holds under that name rides as the bearer, on reads of THAT live url
    and nothing else (the pod's own stores are never sent it). A store that
    answers 401 or 403 is reported as what it is: a key missing or wrong."""
    live = str(node.live_url).rstrip("/")
    name = getattr(node, "live_key", None)
    key = None
    if name:
        key = key_of(name) if key_of else None
        if not key:
            raise LiveStoreRefused(
                f"node {node.name!r} reads {live} with the key named {name!r}, and Probe holds no key of that "
                f"name: add it on the Keys tab (or under keys: in seren-probe.yaml) and seed again.")

    def read(url, path, *args, **kw):
        # passed on exactly as it was asked, so any reader handed in is called its own way
        mine = str(url).rstrip("/") == live
        try:
            if mine and key:
                return get(url, path, *args, headers={"Authorization": f"Bearer {key}"}, **kw)
            return get(url, path, *args, **kw)
        except Exception as exc:    # noqa: BLE001 - only a refusal at the live store's door is reworded
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if mine and status in (401, 403):
                how = (f"the key named {name!r} was refused: is it this store's own bearer?" if name else
                       "it wants a bearer: put the store's key on the Keys tab and name it on the node as LiveStoreKey")
                raise LiveStoreRefused(f"node {node.name!r}: the live store at {live} answered {status}; {how}") from exc
            raise
    return read


def _delete(url, path, timeout=15.0):
    import httpx
    httpx.delete(f"{url}{path}", timeout=timeout)


def _rows(resp):
    return (resp.get("entries", []) or []) if isinstance(resp, dict) else []


def _meta(row):
    return row.get("metadata") or {}


def _topic(row):
    return _meta(row).get("topic")


def _created(row):
    return row.get("created_at") or _meta(row).get("created_at") or 0


# ── Loci ──────────────────────────────────────────────────────────────────

def _addr(row) -> tuple[str, str]:
    return row.get("project", "*"), row["key"]


def _route_missing(err) -> bool:
    """A write refused because the target has no such route at all (a Loci from
    before /fact/move), not because the route refused this one write: a move
    with nothing live to move answers 404 with its own detail, a taken target 409."""
    resp = getattr(err, "response", None)
    status = getattr(resp, "status_code", None)
    if status == 405:
        return True
    if status != 404:
        return False
    try:
        return resp.json().get("detail") == "Not Found"
    except Exception:  # a plain-text 404: nothing at that path answered
        return True


def _forget(target_url, project, key, why_changed, delete) -> None:
    if delete is not None:
        q = {"project": project, "key": key}
        if why_changed is not None:
            q["why_changed"] = why_changed
        delete(target_url, "/fact?" + urlencode(q))


def _replay(facts) -> list[tuple[str, dict, dict | None]]:
    """A Loci's rows as the writes that made them, in the order they happened:
    ("set", row, prev) for a value set at its address (prev: the row it superseded
    there, or None), ("move", row, prev) where prev's live value went to row's
    address, ("forget", row, None) where row was retired and nothing replaced it.

    One clock orders all of it, not one key at a time: a key forgotten before
    another key's value moved into it has to be free when the move lands, or the
    move is refused (and a later set at that key would supersede the moved value).

    The clock ties, and the chain does not (9 Dec 2026). Two values of one key set
    inside one tick of the clock (about 15 ms on Windows) share a created_at, and the
    tie was broken by where each row sat in the list the store handed over, which is
    not the order they were written. One time in three the later value was replayed
    first, and the copy held the OLDER value as the live one. Each row names the row
    that replaced it, so on a tie a row follows everything it superseded.

    The same tick hid a second one. "A forget goes first on a tie" is right between
    a forget and ANOTHER row arriving at the key it frees. It was also applied to a
    row set and forgotten inside one tick, whose forget then ran before its own set:
    it retired nothing, and the key was live in the copy. A row forgotten in the tick
    it was set in is forgotten straight after its own set.

    What a clock cannot say stays unsaid: a key set, forgotten and set afresh all
    inside one tick leaves two rows with nothing to order them but the listing."""
    rows = [f for f in facts if f.get("key")]
    by_id = {r["id"]: r for r in rows if r.get("id")}
    before = {r["superseded_by"]: r for r in rows if r.get("superseded_by") in by_id}

    def behind(r) -> int:
        """How many values stood before this one, back along what it superseded."""
        n, seen, cur = 0, set(), before.get(r.get("id"))
        while cur is not None and cur.get("id") not in seen:
            seen.add(cur.get("id"))
            n, cur = n + 1, before.get(cur.get("id"))
        return n

    events = []
    for i, r in enumerate(rows):
        prev = before.get(r.get("id"))
        kind = "set" if prev is None or _addr(prev) == _addr(r) else "move"
        events.append((_created(r), 1, behind(r), i, 0, kind, r, prev))
        if r.get("superseded_at") is not None and r.get("superseded_by") not in by_id:
            if r["superseded_at"] > _created(r):
                # A forget frees its key, so on a tie with another row's arrival it goes first.
                events.append((r["superseded_at"], 0, 0, i, 0, "forget", r, None))
            else:
                # set and forgotten inside one tick: straight after its own set
                events.append((_created(r), 1, behind(r), i, 1, "forget", r, None))
    events.sort(key=lambda e: e[:5])
    return [e[5:] for e in events]


def import_loci_report(live_url, target_url, *, post=_post, get=_get, delete=_delete) -> dict:
    """Copy every fact a live Loci holds, with its past, into the container Loci.
    Read-only on live (one GET); writes only hit target_url.
    Returns {facts: live values, history: values superseded where they stood,
    moved: values moved to a new address, flattened: moves a target without
    /fact/move took as a new fact and a forget, forgotten: keys retired with no
    successor, cited: the citations between live facts (what each rests on)
    copied across, cites_refused: the ones the target would not take; and,
    where the live store keeps a claim's own dates, dated: the live facts whose
    dates were carried across, dates_refused: the ones the target would not
    take, dates_not_carried: why none were}."""
    data = get(live_url, "/facts", {"include_superseded": True})
    facts = (data or {}).get("facts", []) if isinstance(data, dict) else []
    rep = {"facts": 0, "history": 0, "moved": 0, "flattened": 0, "forgotten": 0, "cited": 0, "cites_refused": 0}
    moves = True        # until the target turns out to have no /fact/move
    for kind, r, prev in _replay(facts):
        # A retired row's why_changed is why IT stopped being the answer: it rides on
        # the write that retired it.
        why_changed = (prev or {}).get("why_changed") if kind != "forget" else r.get("why_changed")
        project, key = _addr(r)
        if kind == "forget":
            _forget(target_url, project, key, why_changed, delete)
            rep["forgotten"] += 1
            continue
        if kind == "move" and moves:
            body = {"project": prev.get("project", "*"), "key": prev["key"], "to_project": project, "to_key": key}
            if why_changed is not None:
                body["why_changed"] = why_changed
            try:
                post(target_url, "/fact/move", body)
            except Exception as e:
                if not _route_missing(e):
                    raise
                moves = False
            else:
                rep["moved"] += 1
                rep["facts"] += r.get("superseded_at") is None
                continue
        body = {"project": project, "key": key, "value": r.get("value", ""), "why": r.get("why"),
                "source": "import"}
        if kind == "move":
            # A Loci from before /fact/move (a harness image whose pip layer is cached
            # from an older release, say): the value lands at its new address as a new
            # fact and the old address is forgotten with the reason, as imports did
            # before moves. Its history no longer follows it across; the report says so.
            post(target_url, "/fact", body)
            _forget(target_url, *_addr(prev), why_changed, delete)
            rep["flattened"] += 1
        else:
            if why_changed is not None:
                body["why_changed"] = why_changed
            post(target_url, "/fact", body)
            rep["history"] += prev is not None
        rep["facts"] += r.get("superseded_at") is None
    # WHEN EACH CLAIM WAS MADE (28 Dec 2026). A copy writes every fact today, so
    # in the copy every claim is a day old and newer than every memory. Anything
    # that weighs a fact against a memory by date then reads the fact as the
    # later word every time: a Hippocampus set against this copy would find its
    # facts never behind, hold nothing, and the run would measure nothing. Loci
    # keeps a claim's own dates (claimed_at, confirmed_at, from 5.15) and takes
    # them outright on POST /fact/dates, so each live fact's are carried across.
    # A live Loci from before the dates has none to carry; a target from before
    # the route is said once and the copy goes on as it always did.
    dated = refused = 0
    for r in facts:
        if r.get("superseded_at") is not None or not str(r.get("key") or "").strip():
            continue
        when = {k: r[k] for k in ("claimed_at", "confirmed_at") if r.get(k) is not None}
        if not when:
            continue
        project, key = _addr(r)
        try:
            post(target_url, "/fact/dates", {"project": project, "key": key, **when})
            dated += 1
        except Exception as e:      # noqa: BLE001
            if _route_missing(e):
                rep["dates_not_carried"] = "the target Loci has no /fact/dates (from before 5.15): every claim reads as made today"
                break
            refused += 1            # one date the target will not take is a count, not a failed copy
    if dated or refused:
        rep["dated"], rep["dates_refused"] = dated, refused
    # WHAT EACH FACT RESTS ON, last: a citation needs both its ends live. They are
    # what a fact brings along as its reasons, and a copy without them is a store
    # whose facts stand alone (left out until 2 Dec 2026). A Loci from before
    # citations has no /city and simply has none to copy.
    try:
        links = (get(live_url, "/city") or {}).get("links") or []
    except Exception as e:      # noqa: BLE001
        if not _route_missing(e):
            raise
        links = []
    for ln in links:
        body = {k: ln.get(k) for k in ("project", "key", "on_project", "on_key")}
        if ln.get("why"):
            body["why"] = ln["why"]
        try:
            got = post(target_url, "/fact/cite", body)
            ok = not isinstance(got, dict) or got.get("ok", True)
        except Exception:       # noqa: BLE001 - one citation the target refuses is a count, not a failed copy
            ok = False
        rep["cited" if ok else "cites_refused"] += 1
    return rep


def import_loci(live_url, target_url, *, post=_post, get=_get, delete=_delete) -> int:
    """import_loci_report, answering only the number of live facts copied."""
    return import_loci_report(live_url, target_url, post=post, get=get, delete=delete)["facts"]


# ── Memory ────────────────────────────────────────────────────────────────

def _replaced(row) -> bool:
    """A core that another core replaced, as Memory keeps it: a satellite of the
    core that replaced it, marked was_core and superseded_by."""
    m = _meta(row)
    return bool(m.get("kind") == "satellite" and m.get("was_core") and m.get("superseded_by"))


def _long_items(rows) -> tuple[list, int]:
    """Live long-term rows -> the seeder's long items: each core with its satellites
    (oldest first), each superseding core naming the core it replaced, ordered so a
    supersede always follows what it supersedes. Refs are the live ids. Returns
    (items, orphans): a satellite whose core is not in the rows cannot be placed."""
    from ..core.seed_dataset import MemoryItem, SatelliteItem
    # A REPLACED core is kept by Memory as a satellite of the core that replaced it,
    # marked was_core and superseded_by. It is a core that was superseded, and it is
    # copied as one: landed as a core, then superseded, so the copy's Memory demotes
    # it itself. Read as one more satellite (as this did until 2 Dec 2026) it landed
    # as a plain episode, and the copied store had never changed its mind.
    cores = sorted((r for r in rows if r.get("id") and (_meta(r).get("kind") != "satellite" or _replaced(r))),
                   key=_created)
    sats = sorted((r for r in rows if _meta(r).get("kind") == "satellite" and not _replaced(r)), key=_created)
    core_ids = {c["id"] for c in cores}
    under: dict[str, list] = {}
    orphans = 0
    for s in sats:
        cid = _meta(s).get("core_id")
        if cid in core_ids:
            under.setdefault(cid, []).append(s)
        else:
            orphans += 1
    replaced = {_meta(c).get("superseded_by"): c["id"] for c in cores
                if _meta(c).get("superseded_by") in core_ids}
    items, placed, waiting = [], set(), list(cores)
    while waiting:
        ready = [c for c in waiting if replaced.get(c["id"]) in (None, *placed)]
        if not ready:                 # a cycle: should not exist; land the rest as plain cores
            ready, replaced = waiting, {}
        for c in ready:
            topic = _topic(c)
            items.append(MemoryItem(
                "long", str(c.get("content", "")), topic=topic, ref=c["id"],
                satellites=[SatelliteItem(str(s.get("content", "")),
                                          topic=(_topic(s) if _topic(s) != topic else None), ref=s.get("id"),
                                          # an episode behind more than one core keeps every home it has here
                                          also=[a for a in (_meta(s).get("also_core_ids") or [])
                                                if a in core_ids and a != c["id"]])
                            for s in under.get(c["id"], [])],
                supersedes=replaced.get(c["id"])))
            placed.add(c["id"])
        waiting = [c for c in waiting if c["id"] not in placed]
    return items, orphans


def import_memory(live_url, target_url, *, post=_post, get=_get, delete=_delete, refs=None) -> dict:
    """Copy every short, near and long entry from a live Memory into the container
    Memory. Read-only on live (GETs only); writes only hit target_url. Returns
    per-tier counts, plus satellites, superseded cores and orphaned satellites;
    `shared` is the satellites that hang on more than one core, and
    `earlier_wordings` the ones that are a core's own earlier wording (was_core
    with no superseded_by: a core reworded in place), which are copied as plain
    satellites: their words and their home are kept, the mark is not.

    `delete` is accepted and unused since long-term stopped going through /short
    (19 Oct 2026); kept so callers that pass it keep working.

    `refs`, a dict handed in, is filled with {the id a row has in the live store:
    the id its copy got in the target}, for every tier. That is the answer key
    for a question that points at a real memory (expect_ref)."""
    counts = {"short": 0, "near": 0, "long": 0, "satellites": 0, "superseded": 0, "orphans": 0,
              "shared": 0, "earlier_wordings": 0}

    for row in _rows(get(live_url, "/short", {"limit": 1_000_000})):
        body = {"content": row.get("content", "")}
        t = _topic(row)
        if t:
            body["topic"] = t
        _note(refs, row, post(target_url, "/short", body))
        counts["short"] += 1

    for row in _rows(get(live_url, "/near")):
        body = {"intent": row.get("content", "")}   # near's document IS the intent
        m = _meta(row)
        if m.get("topic"):
            body["topic"] = m["topic"]
        for k in ("trigger_type", "trigger_value", "expires_at"):
            if m.get(k) is not None:
                body[k] = m[k]
        _note(refs, row, post(target_url, "/near", body))
        counts["near"] += 1

    rows = _rows(get(live_url, "/long", {"include_superseded": True, "include_satellites": True}))
    items, counts["orphans"] = _long_items(rows)
    if items:
        from ..core.seed_dataset import _seed_one_store
        part = _seed_one_store("import", items, target_url, "memory", post)
        if refs is not None:
            refs.update({ref: minted for ref, minted in part.refs if ref and minted})
    counts["long"] = len(items)
    counts["satellites"] = sum(len(it.satellites) for it in items)
    counts["superseded"] = sum(1 for it in items if it.supersedes)
    counts["shared"] = sum(1 for it in items for s in it.satellites if s.also)
    counts["earlier_wordings"] = sum(1 for r in rows if _meta(r).get("kind") == "satellite"
                                     and _meta(r).get("was_core") and not _meta(r).get("superseded_by"))
    return counts


def _note(refs, live_row, answer) -> None:
    """Record which target row a live row became, when the target said."""
    if refs is not None and live_row.get("id") and isinstance(answer, dict) and answer.get("id"):
        refs[live_row["id"]] = answer["id"]


def kept_reader(doc: dict):
    """A bake Probe keeps (runtime/bakes.py), read the way a live store is: the
    same three reads, answered from the kept rows. Nothing is asked of anyone."""
    rows = doc.get("rows") or {}

    def read(url, path, *args, **kw):
        return {"entries": list(rows.get(str(path).strip("/").split("?", 1)[0], []) or [])}
    return read


def _kept_refs(doc: dict, mine: dict) -> dict:
    """{an episode's ref: the id its row got in the target}: an episode's ref
    means the kept row it lives in (bakes.where_refs_went), and `mine` says
    which target row each kept row became."""
    return {ref: mine[row] for ref, row in (doc.get("refs") or {}).items() if row in mine}


def _bind(node_name: str, mine: dict, into) -> None:
    """A node's {live id: target id} into the map the eval reads: once under
    "node:id" and once bare, first node to claim a bare id keeping it, exactly as
    the seeder records a seed file's refs."""
    if into is None:
        return
    for ref, minted in mine.items():
        into[f"{node_name}:{ref}"] = minted
        into.setdefault(ref, minted)


def live_ref_map(topology, url_of, *, get=_get, key_of=None, bakes=None) -> tuple[dict, list]:
    """{live id: target id} for every Memory node that holds a copy of a live
    store, rebuilt WITHOUT copying again: both sides are read and each live row is
    matched to the target row with the same words. Two rows with the same words
    are told apart by what they are and whose they are (the same kind, hanging on
    a core with the same words); past that they are the same row twice and are
    matched in order. Returns (map, the live ids no target row answered to).

    For the second eval on a pod and every one after, and for a pod seeded by the
    Seed button: the map made while copying lives only in that request.

    `bakes` is {node: the bake Probe keeps for it}: such a node is matched to its
    kept rows the same way, and an episode's ref is bound through the row it
    lives in."""
    out: dict = {}
    unbound: list = []

    def rows_of(read, url):
        got = _rows(read(url, "/short", {"limit": 1_000_000})) + _rows(read(url, "/near"))
        return got + _rows(read(url, "/long", {"include_superseded": True, "include_satellites": True}))
    def keyed(rows):
        words = {r.get("id"): str(r.get("content", "")) for r in rows}
        for r in rows:
            m = _meta(r)
            yield r, (words.get(r.get("id"), ""), m.get("kind") or "", words.get(m.get("core_id"), ""))

    for n in topology.memory:
        kept = (bakes or {}).get(n.name)
        if not getattr(n, "live_url", None) and kept is None:
            continue
        exact: dict[tuple, list] = {}       # (words, kind, its core's words) -> target ids
        loose: dict[str, list] = {}         # words alone, for a row whose kind or home differs in the copy
        for r, key in keyed(rows_of(get, url_of[n.name])):
            exact.setdefault(key, []).append(r.get("id"))
            loose.setdefault(key[0], []).append(r.get("id"))
        mine: dict = {}
        taken: set = set()
        later: list = []
        source = rows_of(kept_reader(kept), "") if kept is not None else rows_of(_reader(n, get, key_of), n.live_url)
        for r, key in keyed(source):
            if not r.get("id"):
                continue
            waiting = [x for x in exact.get(key, []) if x not in taken]
            if waiting:
                mine[r["id"]] = waiting[0]
                taken.add(waiting[0])
            else:
                later.append((r, key))
        for r, key in later:                # the same words, as something else or somewhere else
            waiting = [x for x in loose.get(key[0], []) if x not in taken]
            if waiting:
                mine[r["id"]] = waiting[0]
                taken.add(waiting[0])
            else:
                unbound.append(r["id"])
        if kept is not None:
            mine.update(_kept_refs(kept, mine))
        _bind(n.name, mine, out)
    return out, unbound


def import_live_stores(topology, url_of, *, post=_post, get=_get, delete=_delete, key_of=None, refs_out=None,
                       bakes=None) -> dict:
    """For every Loci/Memory node carrying a LiveStoreUrl, copy its live data into
    the container target. Returns {node_name: {kind, source, ...counts}}. Read-only
    on every live source; writes only ever hit url_of[node].

    key_of(name) hands back the key Probe holds under a name (runtime.keys.resolve);
    a node that names one (LiveStoreKey) has it sent as the bearer on its reads.
    Every node's key is looked up BEFORE anything is copied, so a missing key
    stops the copy with nothing half-written. The report names the key a node
    used and never its value.

    refs_out, a dict handed in, is filled with the answer key for the copied
    memories: {"node:live id" and bare live id -> the id its copy got}.

    `bakes` is {node: the bake Probe keeps for it} (runtime/bakes.py). Such a
    Memory node is filled from its kept rows by the same copy, and its report
    names the bake; the answer key gets its rows and its episodes' refs."""
    live = [(n, "loci") for n in topology.loci if getattr(n, "live_url", None)] + \
           [(n, "memory") for n in topology.memory if getattr(n, "live_url", None)]
    readers = {n.name: _reader(n, get, key_of) for n, _ in live}
    out: dict = {}
    for n, kind in live:
        read = readers[n.name]
        if kind == "loci":
            counts = import_loci_report(n.live_url, url_of[n.name], post=post, get=read, delete=delete)
        else:
            mine: dict = {}
            counts = import_memory(n.live_url, url_of[n.name], post=post, get=read, delete=delete, refs=mine)
            _bind(n.name, mine, refs_out)
        out[n.name] = {"kind": kind, "source": n.live_url, **counts}
        if getattr(n, "live_key", None):
            out[n.name]["key"] = n.live_key
    for n in topology.memory:
        kept = (bakes or {}).get(n.name)
        if kept is None:
            continue
        mine = {}
        name = str(kept.get("fingerprint") or "")
        counts = import_memory(f"bake:{name}", url_of[n.name], post=post, get=kept_reader(kept), delete=delete, refs=mine)
        mine.update(_kept_refs(kept, mine))
        _bind(n.name, mine, refs_out)
        out[n.name] = {"kind": "memory", "source": f"bake {name}", "bake": name, **counts}
    return out
