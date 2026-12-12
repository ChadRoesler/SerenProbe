"""
seren_probe.runtime.bakes
=========================
A bake, kept. runtime/bake.py grows a Memory store with a real hippocampus;
this is everything around it: which nodes ask for one (a `Bake:` block on a
Memory node), the store it is grown in, keeping what grew, and handing it to
every pod that asks.

GROWN ONCE. A bake is named by what it was asked for: its episodes, its model,
its reviewer, the house's lifetime and its sleep settings, hashed. A node whose
Bake hashes to one Probe keeps gets that one; `again` grows it afresh and
replaces it. A model does not write the same thing twice, so two bakes of one
recipe differ, and that is the reason to keep the one.

KEPT AS ROWS, NOT AS THE STORE'S FILES (12 Dec 2026). What is kept is what the
grown store answers when it is read: every short-term, intent and long-term
row, read the way a copy of a live store reads them (runtime/live_import.py).
A pod's node is then filled by that same copy, from the kept rows. Putting the
store's own files back (Memory's backup.restore_from) was the first plan, and
it would have been exact. It was set aside for three reasons:

- a store's files belong to one release and one embedder, and what a pod is
  for is columns that differ in exactly those: Memory 5.13 beside 5.16 over
  the same grown store, or one embedder beside another
- a short-term put back keeps its date. The last week of a story is still in
  short-term when a bake ends, so files put back a fortnight later hold
  short-terms past their lifetime, and the first tidy removes them. Rows
  written into a pod are as old as the pod
- one road in. A baked node and a copied one are filled, bound to their
  questions and found again on a second run by the same code

THE BAKING STORE is a pod of one: the first node that asks for the bake, with
the long lifetime a bake needs laid over its Config (bake.py says why), brought
up by what brings every pod up, under the pod's own name, and taken down when
the bake is kept. So a bake wants the pod's place, and is refused while a pod
is up. The baking store is never a column: every node that asks for the bake
gets the same copy of it.

WHERE AN EPISODE WENT. An episode may carry a `ref`, so a question can point at
it (expect_ref). After the bake that ref means the row the episode now lives
in: itself if it is still in short-term, or the long-term row made from it. An
episode the hippocampus let go is in `let_go`, and a question expecting it has
no row to be answered by.
"""
from __future__ import annotations

import contextlib
import dataclasses
import gzip
import hashlib
import json
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from .bake import DAY, BakeRefused, bake_memory, plan_days

logger = logging.getLogger(__name__)

BAKER = "probe-baker"          # the baking store's name in its pod of one


@dataclass
class BakeSpec:
    """One bake a config asks for, and every node that asks for it."""
    fingerprint: str
    episodes: list[dict]
    spec: dict                              # the node's Bake block, as the compiler parsed it
    nodes: list[str] = field(default_factory=list)

    @property
    def last_day(self) -> int:
        return max(plan_days(self.episodes))

    @property
    def lifetime_seconds(self) -> int:
        """What the baking store must keep a short-term for (bake.py)."""
        return int(float(self.spec.get("house_lifetime_days") or 8.0) * DAY + (self.last_day - 1) * DAY)

    @property
    def model(self) -> str:
        m = self.spec.get("model") or {}
        return str(m.get("name") or m.get("url") or "") if m.get("url") else "mechanical"


# ── what a config asks for ───────────────────────────────────────────────────

def load_episodes(ref, base=None) -> list[dict]:
    """A Bake's Episodes: one ref (a path or inline YAML) or a list of them,
    merged in order. Each file is a list of episodes, or {episodes: [...]}."""
    from ..core.seed_dataset import SeedError, _load_any
    out: list[dict] = []
    for one in (ref if isinstance(ref, list) else [ref]):
        try:
            data = _load_any(one, base)
        except SeedError as e:
            raise BakeRefused("a bake's Episodes could not be read: " + "; ".join(e.errors)) from e
        if isinstance(data, dict):
            data = data.get("episodes", data)
        if not isinstance(data, list):
            raise BakeRefused(f"a bake's Episodes must be a list of episodes (or {{episodes: [...]}}), "
                              f"got {type(data).__name__}.")
        out.extend(data)
    plan_days(out)                      # every episode has a day and words, or this says which does not
    refs = [str(e["ref"]) for e in out if e.get("ref")]
    twice = sorted({r for r in refs if refs.count(r) > 1})
    if twice:
        raise BakeRefused(f"bake episodes share a ref ({', '.join(twice[:6])}): a ref names one episode.")
    return out


def fingerprint(spec: dict, episodes: list[dict]) -> str:
    """The name of a bake: what it was asked for, hashed. The model's name and
    url are in it and nothing about how it is reached (a key, a timeout)."""
    model = spec.get("model") or {}
    doc = {"episodes": [{k: e.get(k) for k in ("day", "content", "topic", "ref", "pinned", "verbatim")
                         if e.get(k) not in (None, False)} for e in episodes],
           "model": {"url": model.get("url") or "", "name": model.get("name") or ""},
           "reviewer": spec.get("reviewer") or "approve",
           "house_lifetime_days": float(spec.get("house_lifetime_days") or 8.0),
           "sleep": spec.get("sleep") or {}}
    return hashlib.sha256(json.dumps(doc, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


def declared(topology) -> list[BakeSpec]:
    """Every bake the config asks for, once each, in the order its first node
    appears. Two nodes whose Bake blocks ask for the same thing share one."""
    base = getattr(topology, "base_dir", None)
    found: dict[str, BakeSpec] = {}
    for n in topology.memory:
        spec = getattr(n, "bake", None)
        if not spec:
            continue
        episodes = load_episodes(spec.get("episodes"), base)
        fp = fingerprint(spec, episodes)
        found.setdefault(fp, BakeSpec(fp, episodes, spec)).nodes.append(n.name)
    return list(found.values())


# ── what Probe keeps ─────────────────────────────────────────────────────────

def bakes_dir() -> Path:
    from .docker_env import state_dir
    return state_dir() / "bakes"


def kept_path(fp: str) -> Path:
    return bakes_dir() / f"{fp}.json.gz"


def load_kept(fp: str) -> Optional[dict]:
    path = kept_path(fp)
    if not path.is_file():
        return None
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            doc = json.load(f)
    except Exception as exc:            # noqa: BLE001 - a file that cannot be read is a bake that is not kept
        logger.warning("the kept bake %s could not be read (%s): it will be grown again when asked", fp, exc)
        return None
    return doc if isinstance(doc, dict) and isinstance(doc.get("rows"), dict) else None


def keep(doc: dict) -> Path:
    """Write a bake to Probe's store, whole or not at all."""
    path = kept_path(doc["fingerprint"])
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False)
    os.replace(tmp, path)
    return path


def summary(doc: dict) -> dict:
    """A kept bake without its rows: what a run's record says it stood on."""
    rec = doc.get("record") or {}
    rows = doc.get("rows") or {}
    return {"fingerprint": doc.get("fingerprint"), "baked_at": doc.get("baked_at"),
            "model": rec.get("model"), "reviewer": rec.get("reviewer"),
            "days": rec.get("days"), "episodes": rec.get("episodes"),
            "operations": rec.get("operations") or {}, "landed": rec.get("landed"), "refused": rec.get("refused"),
            "store": rec.get("store") or {}, "rows": {k: len(v or []) for k, v in rows.items()},
            "let_go": len(doc.get("let_go") or []), "versions": doc.get("versions") or {},
            "seconds": rec.get("seconds")}


def kept_for(topology) -> tuple[dict[str, dict], list[BakeSpec]]:
    """({node: its kept bake}, the bakes asked for that Probe does not keep yet)."""
    kept: dict[str, dict] = {}
    not_grown: list[BakeSpec] = []
    for b in declared(topology):
        doc = load_kept(b.fingerprint)
        if doc is None:
            not_grown.append(b)
            continue
        for name in b.nodes:
            kept[name] = doc
    return kept, not_grown


def not_grown_message(not_grown: list[BakeSpec]) -> str:
    what = "; ".join(f"{', '.join(b.nodes)} ({len(b.episodes)} episodes over {b.last_day} days, {b.model})"
                     for b in not_grown)
    return (f"a Memory node is filled from a bake that has not been grown yet: {what}. Growing one wants the "
            f"pod's place: stop the pod, POST /bake/run, and start the pod again.")


# ── keeping what grew ────────────────────────────────────────────────────────

def read_rows(get, url: str) -> dict[str, list]:
    """Everything the grown store holds, as a copy of a live store reads it."""
    def entries(path, params=None):
        got = get(url, path, params) if params is not None else get(url, path)
        return list((got.get("entries") or []) if isinstance(got, dict) else [])
    return {"short": entries("/short", {"limit": 1_000_000}),
            "near": entries("/near"),
            "long": entries("/long", {"include_superseded": True, "include_satellites": True})}


def where_refs_went(refs: dict, rows: dict) -> tuple[dict, list]:
    """({episode ref: the row it lives in now}, the refs of episodes let go).
    An episode still in short-term is itself; one that went to long-term is the
    row that names it among its sources (or kept its id)."""
    short = {r.get("id") for r in rows.get("short") or []}
    made_from: dict[str, str] = {}
    for r in rows.get("long") or []:
        meta = r.get("metadata") or {}
        made_from.setdefault(str(r.get("id")), r.get("id"))
        sources = meta.get("source_short_ids") or []
        if isinstance(sources, str):
            try:
                sources = json.loads(sources)
            except ValueError:
                sources = [s.strip() for s in sources.split(",") if s.strip()]
        for sid in sources if isinstance(sources, list) else []:
            # a satellite is the episode itself; a core is what was made of it: the episode's own row wins
            if meta.get("kind") == "satellite" or str(sid) not in made_from:
                made_from[str(sid)] = r.get("id")
    went: dict = {}
    let_go: list = []
    for ref, sid in (refs or {}).items():
        if sid in short:
            went[ref] = sid
        elif str(sid) in made_from:
            went[ref] = made_from[str(sid)]
        else:
            let_go.append(ref)
    return went, sorted(let_go)


def _versions(get, url: str) -> dict:
    out: dict = {}
    try:
        info = get(url, "/")
        if isinstance(info, dict) and info.get("version"):
            out["memory"] = str(info["version"])
    except Exception:                   # noqa: BLE001 - a store that does not say is a blank, not a failed bake
        pass
    for dist in ("seren-hippocampus", "seren-probe"):
        try:
            from importlib.metadata import version
            out[dist.split("-", 1)[1]] = version(dist)
        except Exception:               # noqa: BLE001
            pass
    return out


# ── the baking store ─────────────────────────────────────────────────────────

@contextlib.contextmanager
def baking_pod(topology, bake: BakeSpec, *, config=None, build: bool = True, project_name: Optional[str] = None):
    """Bring up the store a bake is grown in, and take it down afterwards: a pod
    of one Memory, the first node that asks for the bake with the long lifetime
    laid over its Config. Yields its url. While it is up it is the only store
    this run may write to."""
    from ..core.topology import ResolvedNode, _deep_merge
    from .docker_env import DEFAULT_CONTAINER_NAME, compose_down, spin_up_topology
    from .write_guard import allow_targets, clear_targets
    node = next(n for n in topology.memory if n.name == bake.nodes[0])
    baker = ResolvedNode(
        name=BAKER, kind=node.kind, port=node.port, flags=list(node.flags),
        config=_deep_merge(dict(node.config or {}), {"lifetimes": {"short_term_seconds": bake.lifetime_seconds}}),
        version=getattr(node, "version", "") or "", keys=dict(getattr(node, "keys", None) or {}))
    pod = dataclasses.replace(topology, loci=[], memory=[baker], corpus=[], corpus_regrades=[], warnings=[])
    env = spin_up_topology(pod, project_name=project_name or DEFAULT_CONTAINER_NAME, build=build, config=config)
    url = env.url_of[BAKER]
    allow_targets([url])
    try:
        yield url
    finally:
        clear_targets()
        compose_down(env.work_dir, env.project_name)


def grow(topology, bake: BakeSpec, *, stand_up=None, key_of: Optional[Callable[[str], Optional[str]]] = None,
         get=None, transport=None, log: Optional[Callable[[str], None]] = None, config=None) -> dict:
    """Grow one bake and keep it. Returns the kept bake (rows and all).

    `stand_up(topology, bake)` is a context manager that yields the url of an
    empty Memory with the bake's lifetime; the default is a pod of one
    (baking_pod). `key_of(name)` hands back a key Probe holds: the model's
    lifecycle may name some (ModelKeys), and they are put into the model's
    settings here and nowhere else."""
    from . import live_import
    say = log or (lambda m: logger.info("bake %s: %s", bake.fingerprint, m))
    spec = bake.spec
    model = json.loads(json.dumps(spec.get("model") or {}))
    for field_name, key_name in (spec.get("model_keys") or {}).items():
        value = key_of(key_name) if key_of else None
        if not value:
            raise BakeRefused(f"the bake's model needs the key named {key_name!r} (ModelKeys.{field_name}), and Probe "
                              f"holds no key of that name: add it on the Keys tab (or under keys: in seren-probe.yaml).")
        model.setdefault("lifecycle", {})[field_name] = value
    stand_up = stand_up or (lambda topo, b: baking_pod(topo, b, config=config))
    read = get or live_import._get
    say(f"growing {len(bake.episodes)} episodes over {bake.last_day} days with {bake.model}, for "
        f"{', '.join(bake.nodes)}")
    with stand_up(topology, bake) as url:
        record = bake_memory(url, bake.episodes, model=model or None, reviewer=spec.get("reviewer") or "approve",
                             house_lifetime_days=float(spec.get("house_lifetime_days") or 8.0),
                             sleep=dict(spec.get("sleep") or {}), transport=transport, log=say)
        rows = read_rows(read, url)
        versions = _versions(read, url)
    refs, let_go = where_refs_went(record.pop("refs", {}), rows)
    doc = {"fingerprint": bake.fingerprint, "baked_at": datetime.now(timezone.utc).isoformat(),
           "nodes": list(bake.nodes), "record": record, "versions": versions,
           "refs": refs, "let_go": let_go, "rows": rows}
    keep(doc)
    say(f"kept: {', '.join(f'{len(v)} {k}' for k, v in rows.items())}; "
        f"{len(refs)} episode refs placed, {len(let_go)} let go")
    return doc


def grow_declared(topology, *, again: bool = False, only: Optional[str] = None, **kw) -> list[dict]:
    """Grow every bake the config asks for that Probe does not keep (all of
    them with `again`; the one a node named `only` asks for, when given).
    Returns one summary per bake asked for, `grown` saying which were grown
    now and which were already kept."""
    out: list[dict] = []
    asked = declared(topology)
    if only is not None and not any(only in b.nodes for b in asked):
        raise BakeRefused(f"no Memory node named {only!r} asks for a bake in this config.")
    for b in asked:
        if only is not None and only not in b.nodes:
            continue
        doc = None if again else load_kept(b.fingerprint)
        grown = doc is None
        if grown:
            t0 = time.time()
            doc = grow(topology, b, **kw)
            logger.info("bake %s grown in %.0f s", b.fingerprint, time.time() - t0)
        out.append({**summary(doc), "nodes": list(b.nodes), "grown": grown})
    return out


def status(topology) -> list[dict]:
    """Every bake the config asks for and whether Probe keeps it."""
    out: list[dict] = []
    for b in declared(topology):
        doc = load_kept(b.fingerprint)
        row: dict[str, Any] = {"fingerprint": b.fingerprint, "nodes": list(b.nodes), "kept": doc is not None,
                               "days": b.last_day, "episodes": len(b.episodes), "model": b.model,
                               "reviewer": b.spec.get("reviewer") or "approve"}
        if doc is not None:
            row["bake"] = summary(doc)
        out.append(row)
    return out
