"""
The sweep asks what the eval asks (8 Dec 2026).

A question file that puts the same question to a store and to a corpus, to set
the two side by side, lists the store's copy first. The plan's union of
questions was de-duplicated by text, first occurrence winning, so the corpus's
copy fell out of it. The eval scores each store on its own set and never
noticed; the sweep filters the union for the corpus's questions and was handed
only the ones no store was also asked: 95 of 198 on a real house, reported as
the whole. Pinned here:

- the same text asked of a store and of a corpus is two questions in the union
- the corpus questions the sweep takes from the union are the corpus's own set,
  the one the eval scores it on
- the same text twice for ONE target is still one question
"""
from __future__ import annotations

from seren_probe.core.resolve import resolve_plan
from seren_probe.core.topology import compile_topology

QUESTIONS = (
    "- {asks: loci, query: what colour is the kettle, expect_content: [blue]}\n"
    "- {asks: memory, query: who left the gate open, expect_content: [gardener]}\n"
    "- {asks: corpus, query: what colour is the kettle, expect_content: [blue]}\n"
    "- {asks: corpus, query: who left the gate open, expect_content: [gardener]}\n"
    "- {asks: corpus, query: where does the kettle live, expect_content: [shelf]}\n"
    "- {asks: corpus, query: Where does the kettle live, expect_content: [shelf]}\n"
)


def _plan():
    topo = compile_topology({"ProbeConfig": {
        "StartingPort": 7520, "DefaultQuestions": QUESTIONS,
        "Loci": {"LociCount": 1, "LociConfigs": [{"Name": "l", "Port": 7521}]},
        "Memory": {"MemoryCount": 1, "MemoryConfigs": [{"Name": "m", "Port": 7520}]},
        "Corpus": {"CorpusCount": 1, "CorpusConfigs": [{"Name": "c", "Port": 7524, "Stores": [{"Store": "l"}, {"Store": "m"}]}]}}})
    return resolve_plan(topo)


def _swept(plan):
    """The filter the sweep, the capture and the question hash all put on the union."""
    return [q.query for q in plan.questions if getattr(q, "asks", "") == "corpus" and not getattr(q, "expect_empty", False)]


def test_the_same_text_asked_of_a_store_and_of_a_corpus_is_two_questions():
    plan = _plan()
    kettle = [q.asks for q in plan.questions if q.query == "what colour is the kettle"]
    assert sorted(kettle) == ["corpus", "loci"], "one for each target: each is scored in its own column"


def test_the_sweep_takes_the_corpus_s_own_set_from_the_union():
    plan = _plan()
    own = [q.query for q in plan.questions_by_store["c"]]
    assert own == ["what colour is the kettle", "who left the gate open", "where does the kettle live"]
    assert _swept(plan) == own, "the questions the eval scores the corpus on, all of them, in order"


def test_the_same_text_twice_for_one_target_is_still_one_question():
    plan = _plan()
    assert sum(1 for q in plan.questions if q.query.lower() == "where does the kettle live") == 1
    assert [q.query for q in plan.questions_by_store["l"]] == ["what colour is the kettle"]
