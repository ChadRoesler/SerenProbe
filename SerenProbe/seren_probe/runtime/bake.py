"""
seren_probe.runtime.bake
========================
Grow a Memory store the way a house grows one, once, and keep the result.

WHY (11 Dec 2026). A seeded test store is AUTHORED: its cores, satellites and
supersessions are whatever the seed file says. A real long-term is GROWN: dated
episodes arrive, sit in short-term for their week, and a hippocampus decides
at each sleep what becomes a core, what hangs under one and what is let go.
What a store looks like after months of that (how many cores, how fat, what
was kept beside them) is the thing a memory system is judged on in use, and no
hand-written seed has it. Growing it for every run would cost a model and
hours each time. So it is grown once, frozen, and every run starts from the
frozen store: a bake, in the sense a renderer bakes its lighting.

HOW TIME PASSES WITHOUT WAITING. A sleep decides the short-terms Memory says
reach the end of their lifetime before the next sleep (GET /short/aging,
within the hippocampus's sleep interval). Memory will not look backwards (the
window is clamped at zero), so the clock cannot be wound back; three things
together move it forwards instead:

- the baking Memory runs with a LONG lifetime: the house's own (8 days) plus
  one day for each story-day after the first
- an episode of story-day d is written with a timestamp (D - d) days before
  now, D being the last day, and only when its day comes: on day c the store
  holds what had been written by day c and nothing from later
- before the sleep of day c the hippocampus is told its next sleep is far
  enough off that exactly the episodes a week old on day c are due

So cycle c decides the episodes of day c - 7 and earlier, with the younger
ones on the same topic as evidence and none from the future, which is what a
sleep on that day would have seen.

THE REVIEWER. A draft is reviewed before anything lands, as in a house. The
bake's reviewer is a policy, named in the record: "approve" lands every
operation the hippocampus proposes. That measures the drafter as it is. With
no model the hippocampus runs mechanically (a topic over the bar becomes a
core from its longest episode, everything else is let go, nothing is ever
attached), which is free, repeatable and crude.

This module is the bake as a library: it drives a store that is already up.
Standing a baking store up, freezing it and restoring it into a pod are the
caller's.

THE WRITE GUARD. A bake writes: the episodes, the verdicts, and everything the
hippocampus lands. Like every write Probe makes, they go only to a store this
run owns (runtime.write_guard). The hippocampus speaks to Memory through its
own client, which Probe's guard cannot stand in front of, so the store is
checked once before the hippocampus is built, and each of the bake's own
writes is checked as it is made.
"""
from __future__ import annotations

import shutil
import tempfile
import time
from typing import Any, Callable, Optional

import httpx

DAY = 86400.0
REVIEWERS = ("approve",)


def _decision(i: int, op: dict, reviewer: str) -> dict:
    """What the bake's reviewer says to one operation. It approves everything;
    a check is not approved but answered, and since Memory 5.23 an answer has
    to say what it rests on. This reviewer reads nothing, so it says exactly
    that: the small model's guess where there is one, "neither" where there is
    none, and a basis that names it as unread - so nobody takes a baked
    store's answers for a person's, and no lesson is made of them unawares."""
    if str(op.get("kind")) != "check":
        return {"op": i, "verdict": "approve"}
    guess = (op.get("check") or {}).get("guess")
    return {"op": i, "label": guess or "neither",
            "basis": (f"bake reviewer ({reviewer}): the small model's guess, taken unread" if guess else
                      f"bake reviewer ({reviewer}): no guess and nothing read; neither by default")}


class BakeRefused(Exception):
    """The bake could not start or carry on, said so whoever wrote the config
    knows what to change."""


def _hippocampus():
    try:
        from seren_hippocampus.config import HippocampusConfig, ModelConfig, SleepConfig
        from seren_hippocampus.memory_client import MemoryClient
        from seren_hippocampus.sleep import Hippocampus
    except ImportError as e:
        raise BakeRefused("a bake runs a real hippocampus, and seren-hippocampus is not installed beside Probe: "
                          "pip install seren-hippocampus into Probe's environment.") from e
    return HippocampusConfig, ModelConfig, SleepConfig, MemoryClient, Hippocampus


def plan_days(episodes: list[dict]) -> dict[int, list[dict]]:
    """The episodes by story-day, each day in the order given. An episode is
    {day, content, topic?, pinned?, verbatim?}; days count from 1."""
    by_day: dict[int, list[dict]] = {}
    for i, e in enumerate(episodes):
        if not isinstance(e, dict) or not str(e.get("content") or "").strip():
            raise BakeRefused(f"bake episode {i} has no content.")
        day = e.get("day")
        if isinstance(day, bool) or not isinstance(day, int) or day < 1:
            raise BakeRefused(f"bake episode {i} needs a `day` (a whole number from 1): got {day!r}.")
        by_day.setdefault(day, []).append(e)
    if not by_day:
        raise BakeRefused("a bake needs episodes: there are none.")
    return by_day


def window_for(cycle: int, last_day: int, store_lifetime: float, house_lifetime: float) -> float:
    """How far ahead the sleep of day `cycle` must look for exactly the episodes
    a house's week old on that day to be due, in a store whose lifetime is
    `store_lifetime`. An episode of day d has (store_lifetime - (D - d) days)
    left; the ones due are d <= cycle - house_days + 1."""
    return store_lifetime - (last_day - cycle) * DAY - (house_lifetime - DAY)


def bake_memory(memory_url: str, episodes: list[dict], *, model_url: str = "", model_name: str = "",
                model: Optional[dict] = None,
                reviewer: str = "approve", house_lifetime_days: float = 8.0, sleep: Optional[dict] = None,
                bearer: str = "", transport: Optional[httpx.BaseTransport] = None,
                log: Optional[Callable[[str], None]] = None, on_cycle: Optional[Callable[[dict], None]] = None,
                now: Optional[float] = None) -> dict:
    """Grow the store at `memory_url` from `episodes`, one sleep a story-day.
    Returns the record of the bake: what each cycle saw and landed, and what
    the store holds at the end.

    The store must be empty and must run with a lifetime long enough for the
    story (see the module's note); both are checked before anything is
    written. `sleep` overrides fields of the hippocampus's sleep config
    (promote_min_evidence and the like). `model_url` empty is mechanical.
    `model` is the hippocampus's own `model:` block, whole (its url and name,
    its timeouts, and the lifecycle that starts it), and wins over `model_url`
    and `model_name`. An episode may carry a `ref`: the record's `refs` says
    which short-term each became, so the caller can say where it went."""
    if reviewer not in REVIEWERS:
        raise BakeRefused(f"bake reviewer {reviewer!r} is not one Probe has: {', '.join(REVIEWERS)}.")
    HippocampusConfig, ModelConfig, SleepConfig, MemoryClient, Hippocampus = _hippocampus()
    by_day = plan_days(episodes)
    last_day = max(by_day)
    house = float(house_lifetime_days) * DAY
    say = log or (lambda m: None)
    headers = {"Authorization": f"Bearer {bearer}"} if bearer else {}
    started = time.time()
    t0 = float(now) if now is not None else started

    from .write_guard import assert_write_allowed
    # the hippocampus's writes cannot pass through Probe's guard one by one: the store they
    # will all go to is checked here, before it exists, and a store this run does not own stops the bake
    assert_write_allowed(memory_url, "/drafts", "POST")

    with httpx.Client(base_url=memory_url.rstrip("/"), headers=headers, timeout=300.0, transport=transport) as http:
        def ask(method: str, path: str, **kw) -> Any:
            assert_write_allowed(memory_url, path, method)
            r = http.request(method, path, **kw)
            r.raise_for_status()
            return r.json() if r.content else {}

        # ── before anything is written ──────────────────────────────────────────
        aging = ask("GET", "/short/aging", params={"within_seconds": 0})
        store_lifetime = float(aging.get("lifetime_seconds") or 0)
        need = house + (last_day - 1) * DAY
        if store_lifetime + 1 < need:
            raise BakeRefused(
                f"the baking Memory keeps a short-term for {store_lifetime:g} s, and a story of {last_day} days needs "
                f"{need:g} s (the house's {house_lifetime_days:g} days plus a day for each story-day after the "
                f"first): start it with lifetimes.short_term_seconds: {int(need)}.")
        held = {"short": len((ask("GET", "/short", params={"limit": 5}).get("entries") or [])),
                "long": len((ask("GET", "/long", params={"include_superseded": True, "include_satellites": True}).get("entries") or []))}
        if held["short"] or held["long"]:
            raise BakeRefused(f"a bake grows a store from nothing, and this one already holds memories "
                              f"({held['short']}+ short-term, {held['long']} long-term): bake into an empty store.")

        state_dir = tempfile.mkdtemp(prefix="seren-probe-bake-")
        mem = MemoryClient(memory_url, bearer=bearer, timeout=300.0, transport=transport)
        hip = None
        try:
            # the hippocampus, with every road out of it closed: nobody is woken, no brief is asked for
            sleep_cfg = SleepConfig(mode="external", flow="aging", brief_request=False,
                                    state_path=f"{state_dir}/state.json", **(sleep or {}))
            if model:
                cfg = HippocampusConfig(model=ModelConfig(**model), sleep=sleep_cfg)
                model_url, model_name = cfg.model.url, str(model.get("name") or "")
            else:
                cfg = HippocampusConfig(model=ModelConfig(url=model_url or ""), sleep=sleep_cfg)
                if model_name and hasattr(cfg.model, "name"):
                    cfg.model.name = model_name
            if hasattr(cfg, "ripple"):
                cfg.ripple.type = ""
            hip = Hippocampus(cfg, mem, log=lambda m: say(f"hippocampus: {m}"))

            cycles: list[dict] = []
            refs: dict[str, str] = {}
            for c in range(1, last_day + 1):
                todays = by_day.get(c, [])
                for i, e in enumerate(todays):
                    body = {"content": str(e["content"]), "topic": e.get("topic"),
                            "ts": t0 - (last_day - c) * DAY - (len(todays) - i)}
                    for flag in ("pinned", "verbatim"):
                        if e.get(flag):
                            body[flag] = True
                    wrote = ask("POST", "/short", json=body)
                    if e.get("ref") and isinstance(wrote, dict) and wrote.get("id"):
                        refs[str(e["ref"])] = wrote["id"]
                cfg.sleep.at = ""
                cfg.sleep.interval_seconds = int(max(0.0, window_for(c, last_day, store_lifetime, house)))
                rep = hip.sleep()
                cyc: dict = {"day": c, "written": len(todays), "aging": int(rep.get("aging") or 0),
                             "operations": {}, "landed": 0, "refused": 0, "error": rep.get("error")}
                if rep.get("refused"):
                    raise BakeRefused(f"the sleep of day {c} did not run: {rep.get('message') or rep.get('status')}")
                # ── the review, by the bake's policy, until the chain has landed ──
                for _ in range(20):
                    pending = [d for d in (ask("GET", "/drafts", params={"status": "pending", "limit": 50}).get("entries") or [])]
                    if not pending:
                        break
                    for d in pending:
                        ops = d.get("operations") or []
                        todo = [i for i, op in enumerate(ops) if op.get("status", "pending") == "pending"]
                        for i in todo:
                            kind = str(ops[i].get("kind"))
                            cyc["operations"][kind] = cyc["operations"].get(kind, 0) + 1
                        got = ask("POST", f"/drafts/{d['id']}/review",
                                  json={"decisions": [_decision(i, ops[i], reviewer) for i in todo],
                                        "note": f"bake reviewer: {reviewer}"})
                        results = got.get("results") or []
                        stuck = [r.get("op", i) for i, r in zip(todo, results) if r.get("error") or r.get("refused")]
                        cyc["landed"] += len(todo) - len(stuck)
                        if stuck:
                            # the store's own guards refused an approval (a rewording it will not take):
                            # the operation is denied, said so, and the memory waits for a later sleep
                            cyc["refused"] += len(stuck)
                            ask("POST", f"/drafts/{d['id']}/review",
                                json={"decisions": [{"op": i, "verdict": "deny",
                                                     "critique": "refused by the store on approval during a bake"}
                                                    for i in stuck]})
                    hip.tend(redraft=False)
                hip.tend(redraft=False)            # the chain that landed is closed, and the tidy runs
                cycles.append(cyc)
                say(f"day {c}/{last_day}: wrote {cyc['written']}, due {cyc['aging']}, landed {cyc['landed']} "
                    f"({', '.join(f'{k} {v}' for k, v in sorted(cyc['operations'].items())) or 'nothing to decide'})")
                if on_cycle:
                    on_cycle(cyc)

            long_rows = ask("GET", "/long", params={"include_superseded": True, "include_satellites": True}).get("entries") or []
            kinds: dict[str, int] = {}
            for row in long_rows:
                k = str((row.get("metadata") or {}).get("kind") or "core")
                kinds[k] = kinds.get(k, 0) + 1
            short_left = len(ask("GET", "/short", params={"limit": 100000}).get("entries") or [])
        finally:
            # a model this bake started (lifecycle.manage) is stopped and its lease handed back
            let_go = getattr(getattr(hip, "model", None), "shutdown", None)
            if callable(let_go):
                try:
                    let_go()
                except Exception as exc:        # noqa: BLE001 - the bake's result does not hang on it
                    say(f"the model was not let go cleanly: {exc}")
            mem.close()
            shutil.rmtree(state_dir, ignore_errors=True)

    totals: dict[str, int] = {}
    for cyc in cycles:
        for k, v in cyc["operations"].items():
            totals[k] = totals.get(k, 0) + v
    return {"days": last_day, "episodes": sum(len(v) for v in by_day.values()),
            "model": (model_name or model_url) if model_url else "mechanical", "reviewer": reviewer,
            "house_lifetime_days": house_lifetime_days, "store_lifetime_seconds": store_lifetime,
            "cycles": cycles, "operations": totals,
            "landed": sum(c["landed"] for c in cycles), "refused": sum(c["refused"] for c in cycles),
            "store": {"long": kinds, "short": short_left}, "refs": refs,
            "seconds": round(time.time() - started, 2)}
