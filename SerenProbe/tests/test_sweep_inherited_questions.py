"""
A sweep asks a corpus what an evaluation scores it on (11 Dec 2026).

An evaluation scores a corpus on its own cross-store questions plus everything
its members answer; the second half is the dilution measure. The sweep asked
every corpus one list, the questions written for a corpus, so it tuned the
knobs on half of what the evaluation then judged them by, and a question a
corpus inherits (scored by a fact's key or a memory's ref, not by text) was
never asked at all. Pinned here:

- handed each corpus's own set, the sweep asks all of it, inherited ones too
- an inherited question is graded the way the evaluation grades it: a fact by
  its key, looked up in the Loci the corpus fans; a memory by its ref
- a miss is a miss: a key that resolves to a row the corpus did not return
- handed no sets, the sweep does what it always did
- the key rule is one rule: qualified keys, and a bare key in a column that
  fans more than one Loci is noted as ambiguous
- the answer key for a seeded pod is rebuilt without writing, and says what it
  could not bind
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from seren_probe.core.topology import compile_topology
from seren_probe.runtime import live_eval, regrade_live


def _topo():
    return compile_topology({"ProbeConfig": {
        "StartingPort": 7520,
        "Loci": {"LociCount": 1, "LociConfigs": [{"Name": "facts", "Port": 7521}]},
        "Memory": {"MemoryCount": 1, "MemoryConfigs": [{"Name": "notes", "Port": 7520}]},
        "Corpus": {"CorpusCount": 1, "CorpusConfigs": [
            {"Name": "house", "Port": 7526, "Stores": [{"Store": "facts"}, {"Store": "notes"}],
             "CorpusRegrades": [{"Name": "packet", "n_results": [10, 20]}]}]}}})


URLS = {"facts": "http://127.0.0.1:7521", "notes": "http://127.0.0.1:7520", "house": "http://127.0.0.1:7526"}


def _q(query, asks, content=(), key=(), ref=()):
    return SimpleNamespace(query=query, asks=asks, expect_content=list(content), expect_key=list(key),
                           expect_ref=list(ref), expect_empty=False, stale_ref=[], tags=[])


DOOR = _q("what colour is the door", "loci", key=["home/door"])          # inherited from the Loci: scored by key
PLANT = _q("what did we plant", "memory", ref=["plant"])                 # inherited from the Memory: scored by ref
SPARE = _q("where is the spare key", "loci", key=["home/spare-key"])     # inherited, and the corpus does not find it
CROSS = _q("what is by the green door", "corpus", content=["tomatoes"])  # the corpus's own: scored by text

ANSWERS = {
    DOOR.query: [{"id": "fact-door", "content": "the door is green", "score": 1.0}],
    PLANT.query: [{"id": "mem-plant", "content": "we planted beans", "score": 1.0}],
    SPARE.query: [{"id": "fact-door", "content": "the door is green", "score": 1.0}],
    CROSS.query: [{"id": "mem-toms", "content": "tomatoes by the green door", "score": 1.0}],
}
FACT_IDS = {"door": "fact-door", "spare-key": "fact-spare"}


@pytest.fixture
def scc(monkeypatch):
    asked: list[str] = []
    monkeypatch.setattr(regrade_live, "_get", lambda url, path, timeout=15.0: {
        "k": 60, "n_results": 10, "stores": [{"name": "facts", "type": "seren_loci", "weight": 1.0, "floor": 0.0},
                                             {"name": "notes", "type": "seren_memory", "weight": 1.0, "floor": 0.0}]})

    def post(url, path, body, timeout=30.0):
        if path == "/search":
            asked.append(body["query"])
            return {"hits": [dict(h) for h in ANSWERS[body["query"]]]}
        return {}
    monkeypatch.setattr(regrade_live, "_post", post)
    return asked


def _fact(url, path, params):
    assert url == URLS["facts"] and path == "/fact", "a key is looked up in the Loci the corpus fans, never in the corpus"
    return {"id": FACT_IDS.get(params["key"], "")}


def _baseline(result):
    house = result["corpora"][0]
    assert "error" not in house, house
    return house, house["sets"][0]["metrics"]


def test_a_corpus_is_asked_everything_it_is_scored_on_and_graded_the_evaluations_way(scc):
    sets = {"house": [DOOR, PLANT, SPARE, CROSS]}
    out = regrade_live.run_live_regrade(_topo(), URLS, [DOOR, PLANT, SPARE, CROSS], questions_by_store=sets,
                                        ref_to_id={"plant": "mem-plant"}, get_params=_fact)
    house, base = _baseline(out)
    assert house["question_count"] == 4
    assert set(scc) == {q.query for q in (DOOR, PLANT, SPARE, CROSS)}, "the inherited questions were asked"
    assert base["hit_rate"] == pytest.approx(0.75), \
        "found: the fact by its key, the memory by its ref, the cross-store one by its text; missed: the spare key"


def test_handed_no_sets_the_sweep_asks_what_it_always_did(scc):
    out = regrade_live.run_live_regrade(_topo(), URLS, [DOOR, PLANT, SPARE, CROSS])
    house, base = _baseline(out)
    assert house["question_count"] == 1 and set(scc) == {CROSS.query}
    assert base["hit_rate"] == pytest.approx(1.0)


def test_a_question_with_nothing_to_grade_by_is_not_asked(scc):
    bare = _q("how are you", "corpus")
    out = regrade_live.run_live_regrade(_topo(), URLS, [CROSS, bare], questions_by_store={"house": [CROSS, bare]})
    house, _ = _baseline(out)
    assert house["question_count"] == 1 and "how are you" not in scc


# ── the key rule is one rule ─────────────────────────────────────────────────

def test_a_key_may_name_its_store_and_a_bare_key_among_several_loci_is_noted():
    seen: list[tuple] = []

    def get_params(url, path, params):
        seen.append((url, params["project"], params["key"]))
        return {"id": f"{url[-1]}-{params['key']}"}

    keys = live_eval.ColumnKeys([("north", "http://n/1"), ("south", "http://s/2")], get_params)
    assert keys.resolve("south:stats/race") == "2-race" and seen[-1] == ("http://s/2", "stats", "race")
    assert not keys.ambiguous, "a qualified key is not a guess"
    assert keys.resolve("stats/race") == "1-race" and keys.ambiguous == {"stats/race"}, "bare: the first that answers, and said"
    n = len(seen)
    keys.resolve("stats/race")
    assert len(seen) == n, "asked once"
    assert keys.split("a:b") == (None, "a:b"), "a colon that names no store here is part of the key"
    assert keys.resolve("plain") == "1-plain" and seen[-1][1] == "*", "no project: the fundamentals"


# ── the answer key for a pod that is already seeded ─────────────────────────

def test_the_answer_key_is_rebuilt_without_seeding_and_says_what_it_could_not_bind(monkeypatch):
    from seren_probe.core import seed_dataset
    topo = _topo()
    assert live_eval.answer_key_for_seeded_pod(topo, URLS, [DOOR, CROSS], seed_by_store={"notes": ["x"]}) == ({}, []), \
        "no question scores by a ref: nothing is rebuilt"

    monkeypatch.setattr(seed_dataset, "rehydrate_ref_map",
                        lambda topology, seed_by_store, url_of, post, **kw: ({"plant": "mem-plant", "notes:plant": "mem-plant"}, ["lost"]))
    refs, notes = live_eval.answer_key_for_seeded_pod(topo, URLS, [PLANT], seed_by_store={"notes": ["x"]})
    assert refs["plant"] == "mem-plant"
    assert len(notes) == 1 and "lost" in notes[0] and "unscored, not misses" in notes[0]
