"""
A `Bake:` block on a Memory node, and the bake Probe keeps for it (12 Dec 2026).

A bake is a long-term grown once by a real hippocampus over dated episodes
(test_bake.py), then kept, and every pod that asks for it is filled from what
was kept. This file is everything around the growing, with no hippocampus and
no Memory needed. Pinned:

- the block: what it must hold, what it may hold, and every way it can be
  wrong said at once, naming the node. A key is never written into it
- a bake is named by what it was asked for; two nodes that ask for the same
  thing share one, and how the model is reached is not part of the name
- a baked node is left out of the seed, and is not warned about as empty
- what Probe keeps, it finds again; what it does not keep is said, with what
  to do about it
- a node is filled from its kept bake by the copy a live store goes through,
  and an episode's ref is bound to the row it lives in now
- on a pod that already holds its copy the answer key is rebuilt by matching
  words, the same way
- the routes: what the config asks for; a bake refused while a pod is up, and
  a pod refused while a bake is being grown
"""
from __future__ import annotations

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from seren_probe.core.resolve import resolve_eval_inputs
from seren_probe.core.topology import BAKE_REVIEWERS, TopologyError, compile_topology
from seren_probe.runtime import bake as bake_lib
from seren_probe.runtime import bakes, live_import

STORY = [
    {"day": 1, "topic": "garden", "ref": "ep-seedlings", "content": "Planted the tomato seedlings along the south fence."},
    {"day": 1, "topic": "errand", "ref": "ep-books", "content": "Dropped the library books back."},
    {"day": 9, "topic": "harbour", "ref": "ep-rain", "content": "Rain over the harbour all day."},
]
EPISODES = yaml.safe_dump(STORY)


def _config(*memory, loci=None, corpus=None):
    return {"ProbeConfig": {
        "StartingPort": 7520,
        "Loci": {"LociCount": 1, "LociConfigs": [loci or {"Name": "facts", "Port": 7521}]},
        "Memory": {"MemoryCount": len(memory), "MemoryConfigs": list(memory)},
        "Corpus": {"CorpusCount": 1, "CorpusConfigs": [corpus or {
            "Name": "house", "Port": 7529, "Stores": [{"Store": "facts"}, {"Store": memory[0]["Name"]}]}]}}}


def _node(name="grown", port=7522, **bake):
    return {"Name": name, "Port": port, "Bake": {"Episodes": EPISODES, **bake}}


def _topo(*memory, **kw):
    return compile_topology(_config(*(memory or (_node(),)), **kw))


def _errors(*memory, **kw) -> str:
    with pytest.raises(TopologyError) as e:
        compile_topology(_config(*memory, **kw))
    return "\n".join(e.value.errors)


@pytest.fixture(autouse=True)
def a_store_of_its_own(tmp_path, monkeypatch):
    monkeypatch.setattr(bakes, "bakes_dir", lambda: tmp_path / "bakes")


# ── the block ────────────────────────────────────────────────────────────────

def test_a_bake_block_is_parsed_with_its_defaults():
    node = _topo().memory[0]
    assert node.bake == {"episodes": EPISODES, "reviewer": "approve", "house_lifetime_days": 8.0,
                         "model": {}, "model_keys": {}, "sleep": {}}
    assert node.seed_ref is None and node.live_url is None


def test_a_bake_block_takes_the_hippocampus_own_model_and_sleep_settings():
    model = {"url": "http://192.0.2.9:8090/v1", "name": "small",
             "lifecycle": {"manage": True, "lodestar_url": "http://192.0.2.9:6361", "lodestar_service": "llama"}}
    node = _topo(_node(Model=model, ModelKeys={"lodestar_token": "the-lodestar"}, HouseLifetimeDays=3,
                       Sleep={"promote_min_evidence": 2})).memory[0]
    assert node.bake["model"] == model and node.bake["model_keys"] == {"lodestar_token": "the-lodestar"}
    assert node.bake["house_lifetime_days"] == 3.0 and node.bake["sleep"] == {"promote_min_evidence": 2}


def test_everything_wrong_with_a_bake_is_said_naming_the_node():
    said = _errors({"Name": "grown", "Port": 7522, "Seed": "x.yaml", "Bake": {
        "Reviewer": "nobody", "HouseLifetimeDays": 0, "Sleep": "deep", "Oven": 200,
        "Model": {"name": "no url"}, "ModelKeys": {"lodestar_token": "not a name!", "password": "x"}}})
    for part in ("BOTH Bake and Seed", "needs Episodes", "'nobody' is not a reviewer", "HouseLifetimeDays must be",
                 "Sleep must be a mapping", "'Oven', which is not a key a Bake has", "Model must be the hippocampus's own",
                 "ModelKeys.lodestar_token must be the NAME", "ModelKeys has 'password'"):
        assert part in said, part
    assert said.count("'grown'") >= 8


def test_a_bake_beside_a_live_copy_is_refused_too():
    assert "BOTH Bake and LiveStoreUrl" in _errors(
        {"Name": "grown", "Port": 7522, "LiveStoreUrl": "http://192.0.2.5:7001", "Bake": {"Episodes": EPISODES}})


def test_a_key_is_never_written_into_a_bake():
    said = _errors(_node(Model={"url": "http://192.0.2.9:8090/v1", "lifecycle": {"lodestar_token": "s3cret"}}))
    assert "name it under ModelKeys" in said and "s3cret" not in said
    assert "no Model" in _errors(_node(ModelKeys={"lodestar_token": "the-lodestar"}))


def test_a_bake_grows_a_memory_and_nothing_else():
    said = _errors(_node(), loci={"Name": "facts", "Port": 7521, "Bake": {"Episodes": EPISODES}})
    assert "grows a MEMORY's long-term" in said
    topo = _topo(_node(), corpus={"Name": "house", "Port": 7529, "Bake": {"Episodes": EPISODES},
                                  "Stores": [{"Store": "facts"}, {"Store": "grown"}]})
    assert any("'Bake', which does nothing on a corpus" in w for w in topo.warnings)


def test_the_compiler_and_the_bake_know_the_same_reviewers():
    assert BAKE_REVIEWERS == bake_lib.REVIEWERS


# ── what a config asks for ───────────────────────────────────────────────────

def test_two_nodes_that_ask_for_the_same_thing_share_one_bake():
    asked = bakes.declared(_topo(_node("early"), _node("late", 7523), _node("short-week", 7524, HouseLifetimeDays=3)))
    assert [b.nodes for b in asked] == [["early", "late"], ["short-week"]]
    first = asked[0]
    assert first.last_day == 9 and len(first.episodes) == 3 and first.model == "mechanical"
    assert first.lifetime_seconds == int((8 + 9 - 1) * bake_lib.DAY), "the house's week and a day for each day after the first"


def test_a_bake_is_named_by_what_was_asked_for_and_not_by_how_the_model_is_reached():
    model = {"url": "http://192.0.2.9:8090/v1", "name": "small"}
    base = {"episodes": EPISODES, "reviewer": "approve", "house_lifetime_days": 8.0, "model": model, "sleep": {}}
    name = bakes.fingerprint(base, STORY)
    assert name == bakes.fingerprint(dict(base), [dict(e) for e in STORY]) and len(name) == 16
    assert name == bakes.fingerprint({**base, "model_keys": {"lodestar_token": "another"},
                                      "model": {**model, "timeout_seconds": 300, "lifecycle": {"manage": True}}}, STORY)
    reworded = [dict(STORY[0], content="Planted beans instead."), *STORY[1:]]
    for other in (bakes.fingerprint(base, reworded), bakes.fingerprint({**base, "model": {**model, "name": "big"}}, STORY),
                  bakes.fingerprint({**base, "sleep": {"promote_min_evidence": 2}}, STORY),
                  bakes.fingerprint({**base, "house_lifetime_days": 3.0}, STORY)):
        assert other != name


def test_episodes_that_cannot_be_baked_are_refused_before_anything_starts():
    for episodes, why in (([{"content": "no day"}], "needs a `day`"), ([{"day": 1}], "has no content"),
                          ("not a list: at all", "must be a list of episodes"),
                          ([{"day": 1, "content": "a", "ref": "x"}, {"day": 2, "content": "b", "ref": "x"}], "share a ref")):
        ref = episodes if isinstance(episodes, str) else yaml.safe_dump(episodes)
        with pytest.raises(bake_lib.BakeRefused, match=why):
            bakes.declared(_topo({"Name": "grown", "Port": 7522, "Bake": {"Episodes": ref}}))


def test_a_baked_node_is_left_out_of_the_seed_and_is_not_called_empty():
    cfg = _config(_node())
    cfg["ProbeConfig"]["DefaultMemorySeed"] = yaml.safe_dump([{"tier": "short", "content": "a seeded memory"}])
    cfg["ProbeConfig"]["DefaultQuestions"] = yaml.safe_dump([{"asks": "memory", "query": "q", "expect_content": ["a"]}])
    ei = resolve_eval_inputs(compile_topology(cfg))
    assert ei.seed_by_store["grown"] == [], "grown, not seeded: the default seed is not laid over a bake"
    assert not [w for w in ei.warnings if "grown" in w and "seed empty" in w]


# ── what Probe keeps ─────────────────────────────────────────────────────────

def _kept(topo, rows=None, refs=None, let_go=()):
    spec = bakes.declared(topo)[0]
    doc = {"fingerprint": spec.fingerprint, "baked_at": "2026-12-12T00:00:00+00:00", "nodes": list(spec.nodes),
           "record": {"days": 9, "episodes": 3, "model": "mechanical", "reviewer": "approve", "operations": {"age_out": 1},
                      "landed": 1, "refused": 0, "store": {"long": {}, "short": 2}, "seconds": 1.0},
           "versions": {"memory": "5.17.0"}, "refs": refs or {}, "let_go": list(let_go),
           "rows": rows or {"short": [], "near": [], "long": []}}
    bakes.keep(doc)
    return doc


ROWS = {"short": [{"id": "k-seed", "content": STORY[0]["content"], "metadata": {"topic": "garden"}},
                  {"id": "k-rain", "content": STORY[2]["content"], "metadata": {"topic": "harbour"}}],
        "near": [], "long": []}


def test_a_bake_not_grown_yet_is_said_with_what_to_do():
    kept, not_grown = bakes.kept_for(_topo(_node("early"), _node("late", 7523)))
    assert kept == {} and [b.nodes for b in not_grown] == [["early", "late"]]
    said = bakes.not_grown_message(not_grown)
    assert "early, late" in said and "3 episodes over 9 days, mechanical" in said and "POST /bake/run" in said


def test_a_kept_bake_is_found_again_for_every_node_that_asks_for_it():
    topo = _topo(_node("early"), _node("late", 7523))
    doc = _kept(topo, ROWS)
    kept, not_grown = bakes.kept_for(topo)
    assert not not_grown and kept["early"] == doc and kept["late"] == doc
    brief = bakes.summary(doc)
    assert brief["rows"] == {"short": 2, "near": 0, "long": 0} and "rows" not in {k for k, v in brief.items() if isinstance(v, list)}
    assert brief["fingerprint"] == doc["fingerprint"] and brief["versions"] == {"memory": "5.17.0"}
    assert bakes.status(topo) == [{"fingerprint": doc["fingerprint"], "nodes": ["early", "late"], "kept": True, "days": 9,
                                   "episodes": 3, "model": "mechanical", "reviewer": "approve", "bake": brief}]


def test_a_kept_bake_that_cannot_be_read_is_one_that_is_not_kept():
    topo = _topo()
    path = bakes.kept_path(bakes.declared(topo)[0].fingerprint)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"not a gzip at all")
    assert bakes.kept_for(topo)[0] == {}


def test_an_episodes_ref_means_the_row_it_lives_in_now():
    rows = {"short": [{"id": "s-rain", "content": "still short"}],
            "long": [{"id": "core-1", "content": "made of two", "metadata": {"kind": "core", "source_short_ids": ["s-seed", "s-water"]}},
                     {"id": "sat-1", "content": "kept beside it", "metadata": {"kind": "satellite", "core_id": "core-1",
                                                                              "source_short_ids": ["s-water"]}}]}
    went, let_go = bakes.where_refs_went(
        {"ep-rain": "s-rain", "ep-seed": "s-seed", "ep-water": "s-water", "ep-books": "s-books"}, rows)
    assert went == {"ep-rain": "s-rain", "ep-seed": "core-1", "ep-water": "sat-1"}, \
        "still short: itself; made into a core: the core; kept as an episode beside one: that episode"
    assert let_go == ["ep-books"]


# ── a node is filled from its kept bake ──────────────────────────────────────

def test_a_baked_node_is_filled_by_the_copy_a_live_store_goes_through():
    topo = _topo()
    doc = _kept(topo, ROWS, refs={"ep-seedlings": "k-seed", "ep-rain": "k-rain"}, let_go=["ep-books"])
    wrote: list[tuple] = []

    def post(url, path, body, timeout=30.0):
        wrote.append((url, path, body))
        return {"id": f"pod-{len(wrote)}"}

    refs: dict = {}
    report = live_import.import_live_stores(topo, {"grown": "http://127.0.0.1:7522"}, post=post, refs_out=refs,
                                            get=lambda *a, **k: pytest.fail("a kept bake is read from Probe's store, not asked for"),
                                            bakes={"grown": doc})
    assert [(u, p, b["content"], b.get("topic")) for u, p, b in wrote] == [
        ("http://127.0.0.1:7522", "/short", STORY[0]["content"], "garden"),
        ("http://127.0.0.1:7522", "/short", STORY[2]["content"], "harbour")]
    assert report == {"grown": {"kind": "memory", "source": f"bake {doc['fingerprint']}", "bake": doc["fingerprint"],
                                "short": 2, "near": 0, "long": 0, "satellites": 0, "superseded": 0, "orphans": 0,
                                "shared": 0, "earlier_wordings": 0}}
    assert refs["grown:ep-seedlings"] == "pod-1" and refs["grown:ep-rain"] == "pod-2" and refs["ep-rain"] == "pod-2"
    assert refs["grown:k-seed"] == "pod-1", "a kept row's own id is a ref too, as a live row's is"
    assert not [k for k in refs if "ep-books" in k], "let go by the bake: there is no row to point at"


def test_on_a_pod_that_holds_its_copy_the_answer_key_is_rebuilt_by_matching_words():
    topo = _topo()
    doc = _kept(topo, ROWS, refs={"ep-seedlings": "k-seed", "ep-rain": "k-rain"})
    in_pod = {"/short": [{"id": "pod-a", "content": STORY[2]["content"], "metadata": {}},
                         {"id": "pod-b", "content": STORY[0]["content"], "metadata": {}}]}

    def get(url, path, params=None, **kw):
        assert url == "http://127.0.0.1:7522", "only the pod's own store is asked"
        return {"entries": in_pod.get(path, [])}

    refs, unbound = live_import.live_ref_map(topo, {"grown": "http://127.0.0.1:7522"}, get=get, bakes={"grown": doc})
    assert not unbound
    assert refs["grown:ep-seedlings"] == "pod-b" and refs["grown:ep-rain"] == "pod-a" and refs["grown:k-rain"] == "pod-a"


def test_an_evaluation_hands_the_kept_bake_to_the_copy_and_binds_a_question_to_it():
    from seren_probe.core.seed_dataset import Question
    from seren_probe.runtime.live_eval import run_topology_evaluation
    topo = _topo()
    doc = _kept(topo, ROWS, refs={"ep-seedlings": "k-seed", "ep-rain": "k-rain"})
    urls = {"facts": "http://127.0.0.1:7521", "grown": "http://127.0.0.1:7522", "house": "http://127.0.0.1:7529"}
    held: list[dict] = []

    def post(url, path, body, timeout=None):
        if path == "/short":
            held.append({"id": f"pod-{len(held) + 1}", "content": body["content"], "score": 0.9})
            return {"id": held[-1]["id"]}
        if path == "/search" and url != urls["facts"]:
            return {"hits": [dict(h) for h in held if "harbour" in h["content"]]}
        return {"hits": []} if path == "/search" else {}

    q = Question(asks="memory", query="what was the weather at the harbour", expect_ref=["ep-rain"])
    rep = run_topology_evaluation(topo, urls, [q], seed=True, seed_by_store={"facts": [], "grown": []}, k=10,
                                  questions_by_store={"grown": [q], "house": [q]}, post=post,
                                  delete=lambda u, p: None, get_params=lambda u, p, params: {}, bakes={"grown": doc})
    assert rep["live_import"]["grown"]["bake"] == doc["fingerprint"]
    for column in ("grown", "house"):
        assert rep["stores"][column]["aggregate"]["hit_rate"] == 1.0, f"{column}: the episode's row came back and was known"


# ── the store a bake is grown in ─────────────────────────────────────────────

def test_the_baking_store_is_a_pod_of_one_with_the_long_lifetime_and_is_always_taken_down(monkeypatch):
    from types import SimpleNamespace
    from seren_probe.core.topology_emit import emit_compose
    from seren_probe.runtime import docker_env, write_guard
    topo = _topo({"Name": "grown", "Port": 7522, "Version": "5.16.0", "Bake": {"Episodes": EPISODES},
                  "Config": {"lifetimes": {"short_term_seconds": 60, "near_term_review_seconds": 99}, "eidetic": {"enabled": False}}},
                 _node("late", 7523))
    asked = bakes.declared(topo)[0]
    seen: dict = {}

    def spin_up(pod, project_name, build=True, config=None, **kw):
        seen.update(pod=pod, project=project_name, compose=emit_compose(pod).compose)
        return SimpleNamespace(project_name=project_name, work_dir="/pods/x", url_of={n.name: f"http://127.0.0.1:{n.port}" for n in pod.memory})

    monkeypatch.setattr(docker_env, "spin_up_topology", spin_up)
    monkeypatch.setattr(docker_env, "compose_down", lambda work_dir, project: seen.setdefault("down", (work_dir, project)))
    with pytest.raises(RuntimeError, match="the model fell over"):
        with bakes.baking_pod(topo, asked) as url:
            assert url == "http://127.0.0.1:7522", "the first asking node's own port: the pod is not up, so it is free"
            assert write_guard.allowed_targets() >= {"127.0.0.1:7522"}, "the one store this run may write to"
            raise RuntimeError("the model fell over")
    pod = seen["pod"]
    assert (pod.loci, pod.corpus, [n.name for n in pod.memory]) == ([], [], [bakes.BAKER])
    baker = pod.memory[0]
    assert baker.config == {"lifetimes": {"short_term_seconds": asked.lifetime_seconds, "near_term_review_seconds": 99},
                            "eidetic": {"enabled": False}}, "the node's own Config, with the bake's lifetime laid over it"
    assert baker.version == "==5.16.0" and baker.bake is None and baker.live_url is None
    assert list(seen["compose"]["services"]) == [bakes.BAKER], "the emitter takes a pod with no Loci and no corpus"
    assert seen["project"] == docker_env.DEFAULT_CONTAINER_NAME and seen["down"] == ("/pods/x", seen["project"])
    assert "127.0.0.1:7522" not in write_guard.allowed_targets(), "and nothing is writable once it is down"
    assert topo.memory[0].config["lifetimes"]["short_term_seconds"] == 60, "the node itself is left as it was written"


# ── the routes ───────────────────────────────────────────────────────────────

def _app(pod_up=False):
    from seren_probe.routes import oven as bake_routes
    from seren_probe.routes import docker as docker_routes
    app = FastAPI()
    app.include_router(bake_routes.router)
    app.include_router(docker_routes.router)
    app.state.probe_config_text = yaml.safe_dump(_config(_node("early"), _node("late", 7523)))
    app.state.probe_config_source = {}
    app.state.topology_state = {"project_name": "seren-probe-target"} if pod_up else None
    app.state.compiled_topology = None
    app.state.config = None
    return app


def test_the_route_says_what_the_config_asks_for_and_what_is_kept():
    with TestClient(_app()) as client:
        got = client.get("/bake").json()
    assert got["running"] is None
    assert [(b["nodes"], b["kept"], b["days"], b["episodes"], b["model"]) for b in got["bakes"]] == \
        [(["early", "late"], False, 9, 3, "mechanical")]


def test_a_bake_is_refused_while_a_pod_is_up(monkeypatch):
    monkeypatch.setattr(bakes, "grow_declared", lambda *a, **k: pytest.fail("a bake must not start over a pod"))
    with TestClient(_app(pod_up=True)) as client:
        r = client.post("/bake/run", json={})
    assert r.status_code == 409 and "stop the pod" in r.json()["detail"]
    from seren_probe.runtime import docker_env
    monkeypatch.setattr(docker_env, "find_pod_containers", lambda project: [{"name": "left-behind", "state": "running"}])
    with TestClient(_app()) as client:
        r = client.post("/bake/run", json={})
    assert r.status_code == 409, "a pod Probe has no record of is still a pod in the bake's place"


def test_a_bake_is_grown_through_the_route_and_a_pod_is_refused_meanwhile(monkeypatch):
    from seren_probe.runtime import docker_env
    monkeypatch.setattr(docker_env, "find_pod_containers", lambda project: [])
    app = _app()
    seen: dict = {}

    def grow_declared(topo, *, again=False, only=None, key_of=None, config=None, log=None):
        seen.update(again=again, only=only, nodes=[n.name for n in topo.memory])
        log("day 1/9: wrote 2")
        seen["running"] = dict(app.state.bake_running)
        with TestClient(app) as inner:      # someone presses Start while the bake is being grown
            seen["start"] = inner.post("/docker/start", json={}).status_code
        return [{"fingerprint": "abc", "nodes": ["early", "late"], "grown": True}]

    monkeypatch.setattr(bakes, "grow_declared", grow_declared)
    with TestClient(app) as client:
        r = client.post("/bake/run", json={"again": True, "node": "late"})
    assert r.status_code == 200 and r.json() == {"ok": True, "bakes": [{"fingerprint": "abc", "nodes": ["early", "late"], "grown": True}]}
    assert seen["again"] is True and seen["only"] == "late" and seen["nodes"] == ["early", "late"]
    assert seen["running"]["lines"] == ["day 1/9: wrote 2"] and seen["start"] == 409
    assert app.state.bake_running is None, "and the place is free again afterwards"


def test_a_refused_bake_frees_the_place_too(monkeypatch):
    from seren_probe.runtime import docker_env
    monkeypatch.setattr(docker_env, "find_pod_containers", lambda project: [])
    app = _app()

    def refuse(*a, **k):
        raise bake_lib.BakeRefused("no Memory node named 'nobody' asks for a bake in this config.")
    monkeypatch.setattr(bakes, "grow_declared", refuse)
    with TestClient(app) as client:
        r = client.post("/bake/run", json={"node": "nobody"})
    assert r.status_code == 400 and "nobody" in r.json()["detail"] and app.state.bake_running is None
