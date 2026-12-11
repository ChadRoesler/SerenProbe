"""
seren_probe.runtime.live_habit
==============================
A Corpus Callosum's habit, copied from a live one into the pod's own, and what
habit a run stood on.

WHY (9 Dec 2026). A Callosum learns each store's habit (how close its best hit
usually comes) from the questions it is asked. The habit decides which rows are
set aside and which facts sit near enough to follow by their name. A pod's
stores can be a copy of a house (LiveStoreUrl), and its Callosum was still new:
a run began cold, sat idle for its first twenty questions, and then judged the
house by a habit learned from the test's own questions, which are better put
than what a person asks in the middle of work. On a copy of one house, 47 of
204 dockets came out different from the ones that house's own habit gave. And
because the habit went on learning, one config asked twice did not answer the
same: a sweep's baseline, measured again as a combo, sat 0.005 under itself.

A corpus that names a LiveHabitUrl has that Callosum's habit and names tally
read (GET /learned, the only thing ever sent to it) and handed to its own
(POST /learned), each store's habit under the name of the pod's member of the
same kind. Such a corpus is deployed with `learns: false` (core.topology), so
the habit it was handed is the habit every run stands on. Copied from a house
with learning off, 204 of 204 dockets repeat and the baseline's twin is 0.

ONCE A POD. A live habit moves with every question its house is asked. Copied
again for each run, two runs of one pod would stand on two habits and the
difference would be read as a result. So the copy is made the first time a run
finds no record of one from that address; the record is kept with the pod's
state; and it is made again only when asked (rebake) or when the address
changes.

Every run's results say what each corpus stood on, copied or not: whether it
was learning, and for each member how many questions its habit is built on.
"""
from __future__ import annotations

from datetime import datetime, timezone

from .live_import import _get, _post

LEARNED = "/learned"
NEEDS = "5.12.0"        # the Corpus Callosum release a habit can first be read from and handed to


class LiveHabitRefused(Exception):
    """A habit could not be read or handed over, said so that whoever wrote the
    config knows which corpus, which Callosum and what to do about it."""


def _status(exc) -> int | None:
    return getattr(getattr(exc, "response", None), "status_code", None)


def read_live(corpus, get=_get, key_of=None) -> dict:
    """What the live Callosum has learned, as its GET /learned says it. With a
    LiveHabitKey, the key Probe holds under that name rides as the bearer, on
    this one read and nothing else."""
    live = str(corpus.live_habit_url).rstrip("/")
    name = getattr(corpus, "live_habit_key", None)
    headers = None
    if name:
        key = key_of(name) if key_of else None
        if not key:
            raise LiveHabitRefused(
                f"corpus {corpus.name!r} reads the habit at {live} with the key named {name!r}, and Probe holds no "
                f"key of that name: add it on the Keys tab (or under keys: in seren-probe.yaml) and run again.")
        headers = {"Authorization": f"Bearer {key}"}
    try:
        got = get(live, LEARNED, headers=headers) if headers else get(live, LEARNED)
    except Exception as exc:        # noqa: BLE001 - every way of not answering is said in the corpus's own terms
        status = _status(exc)
        if status in (401, 403):
            how = (f"the key named {name!r} was refused: is it this Callosum's own bearer?" if name else
                   "it wants a bearer: put the Callosum's key on the Keys tab and name it on the corpus as LiveHabitKey")
            raise LiveHabitRefused(f"corpus {corpus.name!r}: the Corpus Callosum at {live} answered {status}; {how}") from exc
        if status == 404:
            raise LiveHabitRefused(
                f"corpus {corpus.name!r}: the Corpus Callosum at {live} has no /learned to read. It is from before "
                f"{NEEDS}, the first that hands its habit on.") from exc
        raise LiveHabitRefused(
            f"corpus {corpus.name!r}: the Corpus Callosum at {live} could not be read for its habit "
            f"({type(exc).__name__}).") from exc
    if not isinstance(got, dict) or not isinstance(got.get("fit"), dict):
        raise LiveHabitRefused(f"corpus {corpus.name!r}: what {live}/learned answered is not a habit (no `fit`). "
                               f"Is that address a Corpus Callosum?")
    return got


def pair_stores(live_fit: dict, members) -> tuple[dict, dict]:
    """Which member takes which live store's habit: ({member: live store}, {live store: why not}).

    A copy of a house does not keep its stores' names (the house says `memory`,
    the pod `mine-mem`), so they are paired by KIND: one live store of a kind
    and one member of that kind are each other's. With more than one of a kind
    on either side there is no telling them apart by kind, and only a member
    with the live store's own name is paired. Whatever is left is said."""
    live_by_kind: dict = {}
    left: dict[str, str] = {}
    for name, entry in live_fit.items():
        if not isinstance(entry, dict) or not entry.get("bests"):
            left[name] = "the live Callosum has no habit for it yet"
            continue
        live_by_kind.setdefault(entry.get("type"), []).append(name)
    pod_by_kind: dict = {}
    for s in members:
        pod_by_kind.setdefault(s.kind, []).append(s.name)
    pairs: dict[str, str] = {}
    for kind, lives in live_by_kind.items():
        pods = pod_by_kind.get(kind) or []
        if len(lives) == 1 and len(pods) == 1:
            pairs[pods[0]] = lives[0]
            continue
        for name in lives:
            if name in pods:
                pairs[name] = name
            elif not pods:
                left[name] = f"this corpus has no member of its kind ({kind})"
            else:
                left[name] = (f"{len(lives)} live and {len(pods)} pod stores of kind {kind}, and no member here "
                              f"has its name")
    return pairs, left


def hand_over(corpus, live: dict, pod_url: str, post=_post, at: str | None = None) -> dict:
    """Give one corpus's Callosum the habit read from its live one, and hold it
    still if the corpus is deployed not to learn. Returns what was done."""
    fit_in = live.get("fit") or {}
    pairs, left = pair_stores(fit_in, corpus.stores)
    said = "; ".join(f"{k}: {v}" for k, v in left.items())
    if not pairs:
        raise LiveHabitRefused(f"corpus {corpus.name!r}: nothing at {corpus.live_habit_url} could be handed over "
                               f"({said or 'it has learned no habit yet'}).")
    body: dict = {"replace": True,
                  "fit": {member: {"bests": fit_in[src].get("bests") or [], "embedder": fit_in[src].get("embedder")}
                          for member, src in pairs.items()}}
    rows = (live.get("names") or {}).get("rows") if isinstance(live.get("names"), dict) else None
    if isinstance(rows, list):
        body["names"] = {"rows": rows}
    try:
        got = post(pod_url, LEARNED, body) or {}
    except Exception as exc:        # noqa: BLE001 - only "there is no such door" is reworded
        if _status(exc) in (404, 405):
            raise LiveHabitRefused(
                f"corpus {corpus.name!r}: its own Corpus Callosum has no /learned to take a habit. It is from before "
                f"{NEEDS}: pin a later one (Versions: corpus, or the corpus's own Version) and start the pod again.") from exc
        raise
    loaded = got.get("loaded") or {}
    skipped = {**left, **{pairs.get(k, k): v for k, v in (got.get("skipped") or {}).items()}}
    if not loaded:
        why = "; ".join(f"{k}: {v}" for k, v in skipped.items())
        raise LiveHabitRefused(f"corpus {corpus.name!r}: its Callosum took none of the habit from "
                               f"{corpus.live_habit_url} ({why or 'it did not say why'}).")
    # copy and hold still in one act: a corpus deployed not to learn is told so here too, so the
    # habit it was just handed is not moved by the first question it is asked
    cfg = getattr(corpus, "config", None) or {}
    if "learns" in cfg:
        post(pod_url, "/configure", {"learns": bool(cfg["learns"])})
    report: dict = {"source": corpus.live_habit_url,
                    "copied_at": at or datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "from": {member: pairs[member] for member in loaded if member in pairs}}
    if getattr(corpus, "live_habit_key", None):
        report["key"] = corpus.live_habit_key           # the name, never the key
    if skipped:
        report["skipped"] = skipped
    return report


def standing(corpus, pod_url: str, get=_get) -> dict | None:
    """What one corpus's Callosum stands on right now: whether it is learning,
    and for each member how many questions its habit is built on, what its
    best hit usually is and how far that wanders. None when the Callosum does
    not say (one from before /learned, or one that did not answer): then the
    run's record says nothing about its habit, which is what is known."""
    try:
        learned = get(pod_url, LEARNED)
    except Exception:               # noqa: BLE001 - not knowing is an answer here, never a failed run
        return None
    if not isinstance(learned, dict) or not isinstance(learned.get("fit"), dict):
        return None
    stores: dict = {}
    for s in getattr(corpus, "stores", None) or []:
        entry = learned["fit"].get(s.name)
        entry = entry if isinstance(entry, dict) else {}
        stores[s.name] = {"asked": entry.get("asked") or 0, "warm": bool(entry.get("warm")),
                          "usual": entry.get("usual"), "spread": entry.get("spread")}
    out: dict = {"stores": stores}
    names = learned.get("names")
    if isinstance(names, dict) and isinstance(names.get("rows"), list):
        out["names_rows"] = len(names["rows"])
    try:
        info = get(pod_url, "/stores")
        if isinstance(info, dict) and "learns" in info:
            out["learns"] = bool(info["learns"])
    except Exception:               # noqa: BLE001
        pass
    return out


def settle_and_keep(ts: dict, topology, *, key_of=None, rebake: bool = False) -> dict:
    """What a run does before it asks anything, for a pod's state `ts` (its
    url_of, and `habit`, the record of the copies already made): arm the write
    guard for this pod, settle the habits, and keep the record with the pod's
    saved state when a copy was made. Blocking: call it from a worker thread.

    The one door for an evaluation and a sweep alike, so the two cannot come to
    stand on different habits by settling them differently. Raises
    LiveHabitRefused as settle_habits does."""
    from .live_eval import post as guarded_post
    from .write_guard import allow_targets
    allow_targets(ts["url_of"].values())
    if not isinstance(ts.get("habit"), dict):
        ts["habit"] = {}
    report = settle_habits(topology, ts["url_of"], post=guarded_post, key_of=key_of, done=ts["habit"], rebake=rebake)
    if any(isinstance(v, dict) and v.get("copied") for v in report.values()):
        try:
            from .docker_env import load_topology_state, save_topology_state
            save_topology_state({**(load_topology_state() or {}), **ts})
        except Exception as exc:     # noqa: BLE001 - said: an unkept record means the next run copies again
            import logging
            logging.getLogger(__name__).warning("could not keep the record of the copied habit: %s", exc)
    return report


def settle_habits(topology, url_of, *, post=_post, get=_get, key_of=None, done: dict | None = None,
                  rebake: bool = False) -> dict:
    """Before a run asks anything: copy every habit that is owed, and say what
    each corpus stands on. Returns {corpus: {learns, stores: {member: {asked,
    warm, usual, spread}}, names_rows, and for a copied habit source, copied_at,
    from, key, skipped, copied}}.

    `done` is the pod's record of the copies already made ({corpus: {source,
    copied_at, from, key}}), read from its state and UPDATED IN PLACE, so the
    caller keeps it with the pod. A copy is owed when a corpus names a
    LiveHabitUrl that `done` does not hold under its name, or when `rebake` asks.

    Every live habit is read before any is handed over, so a key that is
    missing or refused stops the run with nothing half-done. The only thing
    sent to a live Callosum is that GET; writes go to url_of[corpus] alone."""
    done = done if done is not None else {}
    lives: dict = {}
    for c in topology.corpus:
        src = getattr(c, "live_habit_url", None)
        if src and url_of.get(c.name) and (rebake or (done.get(c.name) or {}).get("source") != src):
            lives[c.name] = read_live(c, get, key_of)
    at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    out: dict = {}
    for c in topology.corpus:
        url = url_of.get(c.name)
        if not url:
            continue
        entry: dict = {}
        if c.name in lives:
            entry = hand_over(c, lives[c.name], url, post, at=at)
            done[c.name] = {k: entry[k] for k in ("source", "copied_at", "from", "key") if k in entry}
            entry["copied"] = True          # made by THIS run; a later run carries the record without it
        elif c.name in done:
            # said from the record even when the config no longer names it: the pod's
            # Callosum still holds what it was handed, and the record describes the pod
            entry = dict(done[c.name])
        now = standing(c, url, get)
        if now is None and not entry:
            continue
        out[c.name] = {**entry, **(now or {})}
    return out
