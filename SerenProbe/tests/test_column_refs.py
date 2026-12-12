"""
A corpus's memory refs are resolved in the Memory it fans (11 Dec 2026).

A ref is recorded once under "node:ref" and once bare, and the bare one belongs
to the first Memory in the pod that claimed it. With the same memories in two
Memory nodes (one seed file seeded twice, or two copies of one live store, the
way two releases are compared on the same data), a corpus over the second node
was graded by the first node's ids: it was asked for rows it cannot return, so
its recall and nDCG fell while every fact question scored the same. It read as
a release that had got worse. Pinned here:

- a column over the second Memory is graded by the second Memory's ids, in an
  evaluation and in a sweep
- a column's own name wins, then the Memory nodes it fans in its own order,
  then the bare handle; a ref that names its node still resolves
- a Memory column resolves as it always did
- several members holding a ref under different ids: the first, and said
"""
from __future__ import annotations

import pytest

from seren_probe.core.seed_dataset import Question, SeedResult
from seren_probe.core.topology import compile_topology
from seren_probe.runtime import live_eval, regrade_live
from seren_probe.runtime.live_eval import ColumnRefs, memories_fanned, run_topology_evaluation

# what the seeder (and a copy of a live store) writes for one ref held by two nodes
REFS = {"early:plant": "id-early", "late:plant": "id-late", "plant": "id-early"}


def _topo(regrades=False):
    sweep = {"CorpusRegrades": [{"Name": "packet", "n_results": [10, 20]}]} if regrades else {}
    return compile_topology({"ProbeConfig": {
        "StartingPort": 7520,
        "Loci": {"LociCount": 1, "LociConfigs": [{"Name": "facts", "Port": 7521}]},
        "Memory": {"MemoryCount": 2, "MemoryConfigs": [{"Name": "early", "Port": 7522}, {"Name": "late", "Port": 7523}]},
        "Corpus": {"CorpusCount": 2, "CorpusConfigs": [
            {"Name": "over-early", "Port": 7526, "Stores": [{"Store": "facts"}, {"Store": "early"}], **sweep},
            {"Name": "over-late", "Port": 7527, "Stores": [{"Store": "facts"}, {"Store": "late"}], **sweep}]}}})


def _urls(topo):
    urls = {n.name: f"http://127.0.0.1:{n.port}" for n in topo.loci + topo.memory}
    urls.update({c.name: f"http://127.0.0.1:{c.port}" for c in topo.corpus})
    return urls


def _rows(urls):
    """Each Memory, and the corpus over it, hands back its OWN copy of the row."""
    early = [{"id": "id-early", "content": "we planted beans", "score": 0.9}]
    late = [{"id": "id-late", "content": "we planted beans", "score": 0.9}]
    return {urls["early"]: early, urls["over-early"]: early, urls["late"]: late, urls["over-late"]: late}


# ── the rule ─────────────────────────────────────────────────────────────────

def test_a_column_resolves_a_ref_in_the_memory_it_fans_not_the_first_in_the_pod():
    assert ColumnRefs(REFS, "over-late", ["late"]).resolve("plant") == "id-late"
    assert ColumnRefs(REFS, "over-early", ["early"]).resolve("plant") == "id-early"


def test_own_name_first_then_members_then_the_bare_handle():
    refs = {**REFS, "house:plant": "id-house", "seed": "id-seed"}
    assert ColumnRefs(refs, "house", ["late"]).resolve("plant") == "id-house", "its own name wins"
    assert ColumnRefs(refs, "house", ["late"]).resolve("seed") == "id-seed", "held by no member: the bare handle"
    assert ColumnRefs(refs, "house", ["late"]).resolve("early:plant") == "id-early", "a ref may name its node"
    assert ColumnRefs(refs, "house", ["late"]).resolve("nothing") == ""
    assert ColumnRefs(None, "house", ["late"]).resolve("plant") == ""


def test_a_memory_column_resolves_as_it_always_did():
    assert ColumnRefs(REFS, "late").resolve("plant") == "id-late", "its own"
    assert ColumnRefs(REFS, "other").resolve("plant") == "id-early", "not its own: the bare handle"


def test_several_members_holding_it_under_different_ids_is_the_first_and_said():
    both = ColumnRefs(REFS, "house", ["late", "early"])
    assert both.resolve("plant") == "id-late" and both.ambiguous == {"plant"}, "the column's own order"
    same = ColumnRefs({"a:plant": "one", "b:plant": "one"}, "house", ["a", "b"])
    assert same.resolve("plant") == "one" and not same.ambiguous, "the same row twice is not a guess"


def test_only_a_corpus_fans_and_only_its_memories_in_its_own_order():
    topo = _topo()
    assert memories_fanned(topo, "over-late", "corpus") == ["late"]
    assert memories_fanned(topo, "late", "seren_memory") == []
    assert memories_fanned(topo, "nobody", "corpus") == []


# ── in an evaluation ─────────────────────────────────────────────────────────

def test_an_evaluation_grades_each_corpus_by_the_memory_under_it():
    topo = _topo()
    urls = _urls(topo)
    rows = _rows(urls)
    q = Question(asks="memory", query="what did we plant", expect_ref=["plant"])
    names = ["early", "late", "over-early", "over-late"]
    rep = run_topology_evaluation(
        topo, urls, [q], seed=False, k=10,
        seed_result=SeedResult(loci_counts={}, memory_counts={}, ref_to_id=dict(REFS), key_index={}),
        questions_by_store={n: [q] for n in names},
        post=lambda u, path, body: {"hits": [dict(h) for h in rows.get(u, [])]} if path == "/search" else {},
        delete=lambda u, path: None, get_params=lambda u, path, params: {})
    for n in names:
        agg = rep["stores"][n]["aggregate"]
        assert agg["hit_rate"] == 1.0 and agg["recall"] == 1.0, f"{n} holds the row and returned it"
        assert "ambiguous_refs" not in rep["stores"][n]


def test_an_evaluation_says_when_a_corpus_fans_two_memories_holding_one_ref():
    topo = compile_topology({"ProbeConfig": {
        "StartingPort": 7520,
        "Loci": {"LociCount": 1, "LociConfigs": [{"Name": "facts", "Port": 7521}]},
        "Memory": {"MemoryCount": 2, "MemoryConfigs": [{"Name": "early", "Port": 7522}, {"Name": "late", "Port": 7523}]},
        "Corpus": {"CorpusCount": 1, "CorpusConfigs": [
            {"Name": "both", "Port": 7526, "Stores": [{"Store": "late"}, {"Store": "early"}]}]}}})
    urls = _urls(topo)
    q = Question(asks="corpus", query="what did we plant", expect_ref=["plant"])
    rep = run_topology_evaluation(
        topo, urls, [q], seed=False, k=10,
        seed_result=SeedResult(loci_counts={}, memory_counts={}, ref_to_id=dict(REFS), key_index={}),
        post=lambda u, path, body: ({"hits": [{"id": "id-late", "content": "we planted beans", "score": 0.9}]}
                                    if path == "/search" else {}),
        delete=lambda u, path: None, get_params=lambda u, path, params: {})
    both = rep["stores"]["both"]
    assert both["aggregate"]["hit_rate"] == 1.0, "the first member in the corpus's own order"
    assert both["ambiguous_refs"] == ["plant"] and both["ambiguous_ref_count"] == 1


# ── in a sweep ───────────────────────────────────────────────────────────────

def test_a_sweep_grades_each_corpus_by_the_memory_under_it(monkeypatch):
    topo = _topo(regrades=True)
    urls = _urls(topo)
    rows = _rows(urls)
    monkeypatch.setattr(regrade_live, "_get", lambda url, path, timeout=15.0: {
        "k": 60, "n_results": 10, "stores": [{"name": "facts", "type": "seren_loci", "weight": 1.0, "floor": 0.0},
                                             {"name": "notes", "type": "seren_memory", "weight": 1.0, "floor": 0.0}]})
    monkeypatch.setattr(regrade_live, "_post", lambda url, path, body, timeout=30.0: (
        {"hits": [dict(h) for h in rows.get(url, [])]} if path == "/search" else {}))
    q = Question(asks="memory", query="what did we plant", expect_ref=["plant"])
    out = regrade_live.run_live_regrade(topo, urls, [q], questions_by_store={"over-early": [q], "over-late": [q]},
                                        ref_to_id=dict(REFS), get_params=lambda u, path, params: {})
    scored = {c["corpus"]: c for c in out["corpora"]}
    assert set(scored) == {"over-early", "over-late"}
    for name, c in scored.items():
        assert "error" not in c, c
        assert c["sets"][0]["metrics"]["hit_rate"] == pytest.approx(1.0), f"{name} returned the row it holds"
