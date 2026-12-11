"""
A corpus is handed a live Corpus Callosum's habit, once a pod, and every run
says what habit it stood on (9 Dec 2026).

A pod's stores can be a copy of a house and its Callosum was still new, so a
run judged the house by a habit learned from the test's own questions, and one
config asked twice did not answer the same. Pinned here:

- `LiveHabitUrl` / `LiveHabitKey` on a corpus, the key a NAME; such a corpus is
  deployed with `learns: false` unless its Config says otherwise, in the boot
  yaml as in the resolved config; the line is not structure, so it hot-swaps
- `learns` is a corpus's own value and is refused in a sweep's set
- the copy: one GET to the live Callosum, with the named key as bearer on that
  read alone; each store's habit under the pod's member of the same kind; the
  names tally with it; then learning held still
- once a pod: a second run reads nothing live and copies nothing, unless the
  address changed or it is asked to
- a key Probe does not hold, a refused key and a Callosum too old are said, and
  nothing is written
- a corpus with no live habit still says what it stood on
- a sweep holds learning still for its length and puts it back
"""
from __future__ import annotations

import asyncio

import pytest
import yaml

from seren_probe.core.topology import TopologyError, compile_topology, structure_signature
from seren_probe.core.topology_emit import emit_compose
from seren_probe.runtime import eval_run, live_eval, live_habit, regrade_live
from seren_probe.runtime.live_habit import LiveHabitRefused, pair_stores, settle_habits

LIVE = "http://192.0.2.10:7423"
POD = "http://127.0.0.1:7526"


def _house(extra=None, regrades=None, second=None):
    corpus = {"Name": "house", "Port": 7526, "Stores": [{"Store": "copy-loci"}, {"Store": "copy-mem"}], **(extra or {})}
    if regrades is not None:
        corpus["CorpusRegrades"] = regrades
    corpora = [corpus] + ([second] if second else [])
    return {"ProbeConfig": {
        "StartingPort": 7520,
        "Loci": {"LociCount": 1, "LociConfigs": [{"Name": "copy-loci", "Port": 7521}]},
        "Memory": {"MemoryCount": 1, "MemoryConfigs": [{"Name": "copy-mem", "Port": 7520}]},
        "Corpus": {"CorpusCount": len(corpora), "CorpusConfigs": corpora}}}


def _topo(**kw):
    return compile_topology(_house(**kw))


BAKED = {"LiveHabitUrl": LIVE + "/", "LiveHabitKey": "house-callosum"}


class _Http(Exception):
    def __init__(self, status):
        super().__init__(f"HTTP {status}")
        self.response = type("R", (), {"status_code": status})()


def _learned(n_mem=40, n_loci=30):
    return {"shape": 1,
            "fit": {"memory": {"type": "seren_memory", "embedder": "hub/all-MiniLM-L6-v2",
                               "bests": [0.5 + i / 1000 for i in range(n_mem)], "asked": n_mem, "warm": True},
                    "loci": {"type": "seren_loci", "embedder": "hub/all-MiniLM-L6-v2",
                             "bests": [0.7 + i / 1000 for i in range(n_loci)], "asked": n_loci, "warm": True}},
            "names": {"rows": [["garden", "garden/soil"], ["kitchen"]]}}


class Wire:
    """A live Callosum and a pod's, as far as a habit goes."""

    def __init__(self, live=None, live_status=None, pod_learned=True, pod_urls=(POD,)):
        self.live, self.live_status, self.pod_learned = (live if live is not None else _learned()), live_status, pod_learned
        self.pods = {u: {"fit": {}, "rows": [], "learns": True} for u in pod_urls}
        self.gets, self.posts = [], []

    def get(self, url, path, params=None, timeout=30.0, headers=None):
        self.gets.append((url, path, headers))
        if url == LIVE:
            if self.live_status:
                raise _Http(self.live_status)
            return self.live
        pod = self.pods[url]
        if path == "/learned":
            if not self.pod_learned:
                raise _Http(404)
            return {"fit": {n: {"bests": b, "asked": len(b), "warm": len(b) >= 20, "usual": 0.5, "spread": 0.1}
                            for n, b in pod["fit"].items()}, "names": {"rows": pod["rows"]}}
        return {"learns": pod["learns"], "stores": []}

    def post(self, url, path, body):
        self.posts.append((url, path, body))
        assert url != LIVE, "nothing is ever written to the live Callosum"
        pod = self.pods[url]
        if path == "/learned":
            if not self.pod_learned:
                raise _Http(404)
            for name, entry in body["fit"].items():
                pod["fit"][name] = list(entry["bests"])
            pod["rows"] = list((body.get("names") or {}).get("rows") or [])
            return {"ok": True, "loaded": {n: {"asked": len(e["bests"])} for n, e in body["fit"].items()},
                    "skipped": {}, "names_rows": len(pod["rows"]), "replaced": True}
        if path == "/configure" and "learns" in body:
            pod["learns"] = body["learns"]
        return {}

    def settle(self, topo, done=None, key="s3cret", **kw):
        return settle_habits(topo, {"house": POD, **kw.pop("urls", {})}, post=self.post, get=self.get,
                             key_of=lambda name: key if name == "house-callosum" else None, done=done, **kw)


# ── the line on a corpus ─────────────────────────────────────────────────────

def test_a_corpus_names_the_live_callosum_it_takes_its_habit_from():
    house = _topo(extra=BAKED).corpus[0]
    assert house.live_habit_url == LIVE, "the trailing slash is dropped, as on a LiveStoreUrl"
    assert house.live_habit_key == "house-callosum"
    assert house.config["learns"] is False, "a copied habit is held still unless the Config says otherwise"
    plain = _topo().corpus[0]
    assert plain.live_habit_url is None and "learns" not in plain.config, "and a corpus that names none is left alone"


def test_it_boots_not_learning_and_only_then():
    def federation(topo):
        return next(iter(emit_compose(topo).corpus_files.values()))["federation"]
    assert federation(_topo(extra=BAKED))["learns"] is False
    assert "learns" not in federation(_topo()), "unsaid, the Callosum's own default stands"
    assert yaml.safe_dump(federation(_topo(extra=BAKED))).count("house-callosum") == 0, "the key's name is Probe's business"


def test_the_line_is_not_structure_so_it_hot_swaps():
    assert structure_signature(_topo(extra=BAKED)) == structure_signature(_topo())


def test_a_key_is_a_name_and_needs_an_address():
    with pytest.raises(TopologyError) as e:
        _topo(extra={"LiveHabitKey": "house-callosum"})
    assert any("LiveHabitKey and no LiveHabitUrl" in x for x in e.value.errors), e.value.errors
    with pytest.raises(TopologyError) as e:
        _topo(extra={"LiveHabitUrl": LIVE, "LiveHabitKey": "Bearer abc/DEF+123=="})
    assert any("never the key itself" in x for x in e.value.errors), e.value.errors
    with pytest.raises(TopologyError) as e:
        _topo(extra={"LiveHabitUrl": "  "})
    assert any("LiveHabitUrl must be a non-empty string" in x for x in e.value.errors), e.value.errors


def test_on_a_store_the_line_is_said_to_do_nothing():
    cfg = _house()
    cfg["ProbeConfig"]["Memory"]["MemoryConfigs"][0]["LiveHabitUrl"] = LIVE
    topo = compile_topology(cfg)
    assert any("LiveHabitUrl" in w and "does nothing on a store" in w for w in topo.warnings), topo.warnings


def test_a_config_may_keep_it_learning_and_is_told_what_that_costs():
    topo = _topo(extra={**BAKED, "Config": {"learns": True}})
    assert topo.corpus[0].config["learns"] is True
    assert any("worn away" in w for w in topo.warnings), topo.warnings


def test_learns_is_a_corpuss_own_value_and_never_a_sweeps():
    assert _topo(extra={"Config": {"learns": False}}).corpus[0].config == {"learns": False}
    with pytest.raises(TopologyError) as e:
        _topo(regrades=[{"Name": "both-ways", "learns": [True, False]}])
    assert any("`learns` is not swept" in x for x in e.value.errors), e.value.errors


# ── the copy ─────────────────────────────────────────────────────────────────

def test_the_habit_is_read_once_from_the_live_callosum_and_handed_to_the_pods_own():
    wire, done = Wire(), {}
    report = wire.settle(_topo(extra=BAKED), done)

    live_reads = [g for g in wire.gets if g[0] == LIVE]
    assert live_reads == [(LIVE, "/learned", {"Authorization": "Bearer s3cret"})], "one GET, with the named key"
    assert all(h is None for u, _, h in wire.gets if u != LIVE), "the pod is never sent the live Callosum's key"

    (url, path, body), (url2, path2, body2) = wire.posts
    assert (url, path) == (POD, "/learned") and body["replace"] is True
    assert set(body["fit"]) == {"copy-mem", "copy-loci"}, "each habit under the pod's own name for the store of that kind"
    assert body["fit"]["copy-mem"]["bests"] == _learned()["fit"]["memory"]["bests"]
    assert body["fit"]["copy-loci"]["embedder"] == "hub/all-MiniLM-L6-v2", "so the Callosum can refuse another yardstick"
    assert body["names"] == {"rows": [["garden", "garden/soil"], ["kitchen"]]}, "the names tally goes with it"
    assert (url2, path2, body2) == (POD, "/configure", {"learns": False}), "copied and held still in one act"

    house = report["house"]
    assert house["copied"] is True and house["source"] == LIVE and house["key"] == "house-callosum"
    assert house["from"] == {"copy-mem": "memory", "copy-loci": "loci"}
    assert house["learns"] is False
    assert house["stores"]["copy-mem"]["asked"] == 40 and house["stores"]["copy-loci"]["asked"] == 30
    assert house["names_rows"] == 2
    assert "s3cret" not in repr(report) and "s3cret" not in repr(done), "a name is kept and never the key"
    assert done["house"]["source"] == LIVE and done["house"]["copied_at"] == house["copied_at"]


def test_once_a_pod_the_next_run_stands_on_the_same_habit():
    wire, done = Wire(), {}
    topo = _topo(extra=BAKED)
    first = wire.settle(topo, done)
    wire.gets.clear(), wire.posts.clear()
    wire.live = _learned(n_mem=200)                    # the house has been asked a great deal since

    second = wire.settle(topo, done)
    assert not [g for g in wire.gets if g[0] == LIVE] and not wire.posts, "nothing read from the house, nothing written"
    assert "copied" not in second["house"], "this run did not make the copy"
    assert second["house"]["copied_at"] == first["house"]["copied_at"] and second["house"]["source"] == LIVE
    assert second["house"]["stores"]["copy-mem"]["asked"] == 40, "the habit it was handed, not the house's newer one"


def test_it_is_copied_again_when_asked_or_when_the_address_changes():
    wire, done = Wire(), {}
    wire.settle(_topo(extra=BAKED), done)
    wire.live = _learned(n_mem=200)
    again = wire.settle(_topo(extra=BAKED), done, rebake=True)
    assert again["house"]["copied"] is True and again["house"]["stores"]["copy-mem"]["asked"] == 200

    done["house"]["source"] = "http://192.0.2.99:7423"          # the config named another house when it was copied
    wire.posts.clear()
    moved = wire.settle(_topo(extra=BAKED), done)
    assert moved["house"]["copied"] is True and wire.posts and done["house"]["source"] == LIVE


def test_a_dropped_line_does_not_unsay_what_the_pod_was_handed():
    wire, done = Wire(), {}
    wire.settle(_topo(extra=BAKED), done)
    after = wire.settle(_topo(), done)                 # the config no longer names a live habit
    assert after["house"]["source"] == LIVE and after["house"]["learns"] is False, \
        "the pod's Callosum still holds it and is still held: the record describes the pod"


# ── refusals: said, and nothing written ──────────────────────────────────────

def test_a_key_probe_does_not_hold_stops_it_before_anything_is_read():
    wire = Wire()
    with pytest.raises(LiveHabitRefused) as e:
        wire.settle(_topo(extra=BAKED), {}, key=None)
    assert "house-callosum" in str(e.value) and "Keys tab" in str(e.value)
    assert not wire.gets and not wire.posts


@pytest.mark.parametrize("status, says", [(401, "was refused"), (403, "was refused"), (404, "from before 5.12.0")])
def test_a_live_callosum_that_will_not_hand_it_over_is_said(status, says):
    wire, done = Wire(live_status=status), {}
    with pytest.raises(LiveHabitRefused) as e:
        wire.settle(_topo(extra=BAKED), done)
    assert says in str(e.value) and LIVE in str(e.value) and "s3cret" not in str(e.value)
    assert not wire.posts and not done, "nothing written, nothing recorded: the next run asks again"


def test_a_live_callosum_with_no_key_named_is_told_where_to_put_one():
    wire = Wire(live_status=401)
    with pytest.raises(LiveHabitRefused) as e:
        wire.settle(_topo(extra={"LiveHabitUrl": LIVE}), {})
    assert "LiveHabitKey" in str(e.value)


def test_a_pod_callosum_too_old_to_take_a_habit_is_said():
    wire, done = Wire(pod_learned=False), {}
    with pytest.raises(LiveHabitRefused) as e:
        wire.settle(_topo(extra=BAKED), done)
    assert "its own Corpus Callosum has no /learned" in str(e.value) and "Version" in str(e.value)
    assert not done


def test_a_house_that_has_learned_nothing_has_nothing_to_hand_over():
    wire = Wire(live={"fit": {"memory": {"type": "seren_memory", "bests": []}}, "names": {"rows": []}})
    with pytest.raises(LiveHabitRefused) as e:
        wire.settle(_topo(extra=BAKED), {})
    assert "no habit for it yet" in str(e.value) and not wire.posts


# ── which store takes which habit ────────────────────────────────────────────

class _S:
    def __init__(self, name, kind):
        self.name, self.kind = name, kind


def test_stores_are_paired_by_kind_and_by_name_when_kind_cannot_tell_them_apart():
    fit = {"memory": {"type": "seren_memory", "bests": [0.5]}, "loci": {"type": "seren_loci", "bests": [0.7]}}
    assert pair_stores(fit, [_S("a-mem", "seren_memory"), _S("a-loci", "seren_loci")]) == \
        ({"a-mem": "memory", "a-loci": "loci"}, {})

    two = {"north": {"type": "seren_loci", "bests": [0.7]}, "south": {"type": "seren_loci", "bests": [0.6]}}
    pairs, left = pair_stores(two, [_S("north", "seren_loci"), _S("other", "seren_loci")])
    assert pairs == {"north": "north"} and "no member here has its name" in left["south"]

    pairs, left = pair_stores(fit, [_S("a-mem", "seren_memory")])
    assert pairs == {"a-mem": "memory"} and "no member of its kind" in left["loci"]


# ── a corpus that names no live habit ────────────────────────────────────────

def test_a_corpus_with_no_live_habit_still_says_what_it_stood_on():
    wire = Wire()
    wire.pods[POD]["fit"] = {"copy-mem": [0.5] * 12}           # learned from the questions of an earlier run
    report = wire.settle(_topo(), {})
    assert not wire.posts and not [g for g in wire.gets if g[0] == LIVE]
    assert report["house"] == {"learns": True, "names_rows": 0, "stores": {
        "copy-loci": {"asked": 0, "warm": False, "usual": None, "spread": None},
        "copy-mem": {"asked": 12, "warm": False, "usual": 0.5, "spread": 0.1}}}


def test_a_callosum_that_does_not_say_is_left_out_and_never_fails_the_run():
    assert Wire(pod_learned=False).settle(_topo(), {}) == {}


# ── the one door into an evaluation ──────────────────────────────────────────

def _door(monkeypatch, settle):
    from seren_probe.core import resolve as _resolve
    from seren_probe.runtime import docker_env, ledger, live_eval
    topo = _topo(extra=BAKED)
    saved, ran = [], []

    class _State:
        compiled_topology = topo
        topology_state = {"project_name": "probe-test", "seeded": False,
                          "url_of": {"copy-loci": "http://127.0.0.1:7521", "copy-mem": "http://127.0.0.1:7520", "house": POD}}
        config = None
        eval_results = None

    class _Q:
        query, asks, expect_content = "what colour", "corpus", ["x"]

    monkeypatch.setattr(_resolve, "resolve_eval_inputs", lambda topology, body=None, **kw: _resolve.EvalInputs(
        questions=[_Q()], seed_by_store={"copy-mem": []}, warnings=[], seed=True, questions_by_store=None))
    monkeypatch.setattr(docker_env, "save_topology_state", lambda state: saved.append(dict(state)))
    monkeypatch.setattr(docker_env, "load_topology_state", lambda: {})
    monkeypatch.setattr(docker_env, "save_eval_results", lambda *a, **k: None)
    monkeypatch.setattr(ledger, "record_run", lambda *a, **k: None)
    monkeypatch.setattr(live_eval, "run_topology_evaluation",
                        lambda topology, url_of, questions, **kw: ran.append(kw) or {"stores": {}, "question_count": 1})
    monkeypatch.setattr(live_habit, "settle_habits", settle)
    return _State, saved, ran


def test_a_run_settles_the_habit_before_it_seeds_and_its_results_say_so(monkeypatch):
    asked = {}

    def settle(topology, url_of, *, post, key_of, done, rebake):
        asked.update(rebake=rebake, url=url_of["house"], guarded=post is live_eval.post)
        done["house"] = {"source": LIVE, "copied_at": "2026-12-09T09:00:00+00:00"}
        return {"house": {**done["house"], "copied": True, "learns": False, "stores": {"copy-mem": {"asked": 40}}}}

    state, saved, ran = _door(monkeypatch, settle)
    results = asyncio.run(eval_run.run_topology_eval(state, {"rebake": True}))
    assert asked == {"rebake": True, "url": POD, "guarded": True}, "written through the eval's own guarded transport"
    assert results["habit"]["house"]["source"] == LIVE and results["habit"]["house"]["stores"]["copy-mem"]["asked"] == 40
    assert state.topology_state["habit"]["house"]["source"] == LIVE
    assert saved and saved[0]["habit"]["house"]["source"] == LIVE and "seeded_at" not in saved[0], \
        "the record of the copy is kept with the pod at once, before the seed is flagged"
    assert ran and ran[0]["seed"] is True


def test_a_refused_habit_stops_the_run_with_nothing_seeded(monkeypatch):
    def settle(*a, **k):
        raise LiveHabitRefused("corpus 'house': the key named 'house-callosum' was refused")

    state, saved, ran = _door(monkeypatch, settle)
    with pytest.raises(eval_run.EvalInputError) as e:
        asyncio.run(eval_run.run_topology_eval(state, {}))
    assert "was refused" in str(e.value)
    assert not ran and not saved and state.topology_state["seeded"] is False


# ── the sweep holds it still ─────────────────────────────────────────────────

def _sweep(monkeypatch, learns):
    info = {"k": 60, "n_results": 10, "stores": [{"name": "copy-mem", "type": "seren_memory", "weight": 1.0, "floor": 0.0}]}
    if learns is not None:
        info["learns"] = learns
    sent = []
    monkeypatch.setattr(regrade_live, "_get", lambda url, path, timeout=15.0: dict(info))
    monkeypatch.setattr(regrade_live, "_post", lambda url, path, body, timeout=30.0: sent.append(body) or {})
    monkeypatch.setattr(regrade_live, "_measure", lambda *a, **k: {m: 0.5 for m in regrade_live._METRICS})
    topo = _topo(regrades=[{"Name": "packet", "n_results": [10, 20]}])
    house = topo.corpus[0]
    out = regrade_live._regrade_one_corpus(house, POD, [object()], house.regrades, ["n_results"], {}, 10, "ndcg")
    return out, sent


def test_a_sweep_holds_learning_still_for_its_length_and_puts_it_back(monkeypatch):
    out, sent = _sweep(monkeypatch, learns=True)
    assert out["habit_held"] is True
    assert [b["learns"] for b in sent[:-1]] == [False, False, False], "the baseline and both combos are asked with it off"
    assert sent[-1]["learns"] is True, "and the Callosum is left as it was deployed"
    assert {k: v for k, v in sent[-1].items() if k != "learns"} == {k: v for k, v in sent[0].items() if k != "learns"}


def test_a_callosum_already_held_still_or_too_old_to_say_is_left_as_it_is(monkeypatch):
    out, sent = _sweep(monkeypatch, learns=False)
    assert out["habit_held"] is False and all(b["learns"] is False for b in sent)
    out, sent = _sweep(monkeypatch, learns=None)
    assert out["habit_held"] is False and not any("learns" in b for b in sent), "an older Callosum is not sent the word"


# ── the one door an eval and a sweep both settle through ─────────────────────

def test_settling_arms_the_guard_and_keeps_a_copys_record_with_the_pod(monkeypatch):
    from seren_probe.runtime import docker_env, write_guard
    saved, armed = [], []
    monkeypatch.setattr(docker_env, "save_topology_state", lambda state: saved.append(dict(state)))
    monkeypatch.setattr(docker_env, "load_topology_state", lambda: {"project_name": "probe-test"})
    monkeypatch.setattr(write_guard, "allow_targets", lambda urls: armed.append(sorted(urls)))

    def copies(topology, url_of, *, post, key_of, done, rebake):
        done["house"] = {"source": LIVE, "copied_at": "2026-12-10T09:00:00+00:00"}
        return {"house": {**done["house"], "copied": True}}

    monkeypatch.setattr(live_habit, "settle_habits", copies)
    ts = {"url_of": {"house": POD}}
    report = live_habit.settle_and_keep(ts, _topo(extra=BAKED), key_of=None)
    assert armed == [[POD]], "writes are allowed to this pod's own containers and nothing else"
    assert report["house"]["copied"] is True and ts["habit"]["house"]["source"] == LIVE
    assert saved and saved[0]["habit"]["house"]["source"] == LIVE and saved[0]["project_name"] == "probe-test"

    saved.clear()                                       # a run that copies nothing rewrites nothing
    monkeypatch.setattr(live_habit, "settle_habits", lambda *a, **k: {"house": {"learns": False}})
    live_habit.settle_and_keep(ts, _topo(extra=BAKED), key_of=None)
    assert not saved and ts["habit"]["house"]["source"] == LIVE
