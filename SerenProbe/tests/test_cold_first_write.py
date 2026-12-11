"""
The first write to a store gets a cold store's ceiling (10 Dec 2026).

A store's first write is the one that loads its embedder. On a CPU-only box,
with several stores waking at once, that write ran past the 30 seconds every
ordinary write is given: a pod's Loci timed out on its first fact, the seed
died there, and the half-seeded pod could not be scored. A timed-out write
cannot be sent again, since seeding is additive and the store may have taken
it. So the patience goes before the answer. Pinned here:

- a store that has not answered a write yet is given the cold ceiling for one
- once it has answered, writes are back to the ordinary ceiling
- each store is counted on its own
- a search is a read and is never counted as the write that warmed a store
- a first write that still times out names the cold setting
- a seeding run forgets which stores had answered
"""
from __future__ import annotations

import httpx
import pytest

from seren_probe.runtime import live_eval, write_guard

A, B = "http://127.0.0.1:7521", "http://127.0.0.1:7520"


class _Ok:
    content = b"{}"

    def raise_for_status(self):
        return None

    def json(self):
        return {}


@pytest.fixture
def sent(monkeypatch):
    calls = []
    monkeypatch.setattr(httpx, "post", lambda url, json=None, timeout=None: calls.append((url, timeout)) or _Ok())
    write_guard.allow_targets([A, B])
    live_eval.forget_warm_stores()
    yield calls
    live_eval.forget_warm_stores()


def test_the_first_write_to_a_store_gets_the_cold_ceiling_and_the_next_does_not(sent):
    live_eval.post(A, "/fact", {"key": "k", "value": "v"})
    live_eval.post(A, "/fact", {"key": "k2", "value": "v"})
    assert [t for _, t in sent] == [live_eval._COLD_WRITE_TIMEOUT, live_eval._WRITE_TIMEOUT]
    assert live_eval._COLD_WRITE_TIMEOUT > live_eval._WRITE_TIMEOUT


def test_each_store_is_counted_on_its_own(sent):
    live_eval.post(A, "/fact", {})
    live_eval.post(B, "/short", {})
    live_eval.post(B, "/short", {})
    assert [t for _, t in sent] == [live_eval._COLD_WRITE_TIMEOUT, live_eval._COLD_WRITE_TIMEOUT, live_eval._WRITE_TIMEOUT]


def test_a_search_is_a_read_and_warms_nothing(sent):
    live_eval.post(A, "/search", {"query": "q"})
    live_eval.post(A, "/fact", {})
    assert [t for _, t in sent] == [live_eval._SEARCH_TIMEOUT, live_eval._COLD_WRITE_TIMEOUT], \
        "the search kept its own ceiling, and the write after it was still the store's first"


def test_a_draft_keeps_its_own_longer_ceiling(sent):
    live_eval.post(B, "/drafts", {"operations": []})
    assert sent[0][1] == max(live_eval._DRAFT_TIMEOUT, live_eval._COLD_WRITE_TIMEOUT)
    live_eval.post(B, "/drafts/abc/review", {"decisions": []})
    assert sent[1][1] == live_eval._DRAFT_TIMEOUT, "and it counted as the write that warmed the store"


def test_a_first_write_that_still_times_out_names_the_cold_setting(monkeypatch):
    def slow(url, json=None, timeout=None):
        raise httpx.TimeoutException("timed out")
    monkeypatch.setattr(httpx, "post", slow)
    write_guard.allow_targets([A])
    live_eval.forget_warm_stores()
    with pytest.raises(httpx.TimeoutException) as e:
        live_eval.post(A, "/fact", {})
    assert "SEREN_PROBE_COLD_WRITE_TIMEOUT" in str(e.value) and "/fact" in str(e.value)
    assert A not in live_eval._answered_a_write, "a write that never answered warmed nothing"


def test_a_seeding_run_forgets_which_stores_had_answered(sent):
    live_eval.post(A, "/fact", {})
    live_eval.forget_warm_stores()
    live_eval.post(A, "/fact", {})
    assert [t for _, t in sent] == [live_eval._COLD_WRITE_TIMEOUT, live_eval._COLD_WRITE_TIMEOUT]
