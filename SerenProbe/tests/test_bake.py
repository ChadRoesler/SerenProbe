"""
A bake grows a Memory store with a real hippocampus, one sleep a story-day
(11 Dec 2026).

A seeded store is authored; a house's is grown: episodes sit in short-term for
their week and a sleep decides what becomes of each. A bake does that once, on
a store that is then frozen. Run here against the REAL Memory app and the REAL
hippocampus, in-process, with no model (the hippocampus runs mechanically).
Pinned:

- time passes without waiting: the sleep of day c decides the episodes a week
  old on that day, and the ones before it, and nothing younger
- nothing from a later day is in the store yet, so it cannot count as evidence
  for an earlier day's decision
- a topic over the bar becomes a core, a lone episode is let go, and the last
  week stays in short-term, as it would in a house
- the record says what each cycle saw and landed
- a store that already holds memories, or one whose lifetime is too short for
  the story, is refused before anything is written
"""
from __future__ import annotations

import hashlib

import httpx
import pytest

pytest.importorskip("seren_hippocampus")
pytest.importorskip("seren_memory")

from chromadb.api.types import Documents, EmbeddingFunction, Embeddings  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from seren_memory.app import create_app  # noqa: E402
from seren_memory.config import ConsolidatorConfig, LifetimeConfig, MemoryConfig, StorageConfig  # noqa: E402

from seren_probe.runtime import write_guard  # noqa: E402
from seren_probe.runtime.bake import DAY, BakeRefused, bake_memory, plan_days, window_for  # noqa: E402

URL = "http://memory.test"


class Words(EmbeddingFunction):
    """Deterministic and offline: similar text, similar vector."""
    _DIM = 64

    def __init__(self) -> None:
        pass

    @classmethod
    def name(cls) -> str:
        return "words-bake-test"

    def get_config(self) -> dict:
        return {"dim": self._DIM}

    @classmethod
    def build_from_config(cls, config: dict) -> "Words":
        return cls()

    def __call__(self, input: Documents) -> Embeddings:
        out = []
        for text in input:
            vec = [0.0] * self._DIM
            for tok in text.lower().split():
                vec[int(hashlib.md5(tok.encode()).hexdigest(), 16) % self._DIM] += 1.0
            mag = sum(v * v for v in vec) ** 0.5 or 1.0
            out.append([v / mag for v in vec])
        return out


def _store(tmp_path, lifetime_days: float):
    cfg = MemoryConfig(storage=StorageConfig(persist_dir=str(tmp_path / "memory")),
                       lifetimes=LifetimeConfig(short_term_seconds=int(lifetime_days * DAY)),
                       consolidator=ConsolidatorConfig(enabled=False, pruned_safety_days=1))
    return create_app(cfg, embedding_function=Words(), _allow_store_reset=True)


@pytest.fixture(autouse=True)
def this_run_owns_the_store():
    write_guard.allow_targets([URL])
    yield
    write_guard.allow_targets([])


def _bridge(client: TestClient) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        url = request.url.path + (f"?{request.url.query.decode()}" if request.url.query else "")
        r = client.request(request.method, url, content=request.content,
                           headers={k: v for k, v in request.headers.items() if k.lower() in ("content-type", "authorization")})
        return httpx.Response(r.status_code, content=r.content, headers={"content-type": "application/json"})
    return httpx.MockTransport(handler)


# A ten-day story. "garden" is said on days 1, 2 and 3: three episodes, over the bar by day 3.
# "errand" is said once. "harbour" is said on day 1 and then not again until days 8, 9 and 10:
# over the bar only if the store could see the future on the day its first episode is decided.
STORY = [
    {"day": 1, "topic": "garden", "content": "Planted the tomato seedlings along the south fence of the garden and staked each one."},
    {"day": 1, "topic": "errand", "content": "Dropped the library books back."},
    {"day": 1, "topic": "harbour", "content": "Walked down to the harbour wall before breakfast."},
    {"day": 2, "topic": "garden", "content": "Watered the garden beds."},
    {"day": 3, "topic": "garden", "content": "Weeded the garden path."},
    {"day": 8, "topic": "harbour", "content": "The harbour was full of fishing boats."},
    {"day": 9, "topic": "harbour", "content": "Bought mussels at the harbour."},
    {"day": 10, "topic": "harbour", "content": "Rain over the harbour all day."},
]
DAYS = 10


@pytest.fixture
def grown(tmp_path):
    app = _store(tmp_path, 8 + DAYS - 1)
    with TestClient(app) as client:
        seen: list[dict] = []
        record = bake_memory(URL, STORY, transport=_bridge(client), on_cycle=seen.append)
        yield client, record, seen
    try:
        app.state.store.close()
    except Exception:  # noqa: BLE001
        pass


def _cores(client) -> list[str]:
    return [r["content"] for r in client.get("/long").json()["entries"]]


def _shorts(client) -> list[str]:
    return [r["content"] for r in client.get("/short", params={"limit": 1000}).json()["entries"]]


def test_the_sleep_of_a_day_decides_what_is_a_week_old_that_day(grown):
    _, record, seen = grown
    due = {c["day"]: c["aging"] for c in record["cycles"]}
    assert [due[d] for d in range(1, 8)] == [0] * 7, "nothing is a week old in the first week: seven quiet sleeps"
    assert due[8] == 3 and due[9] == 1 and due[10] == 1, due
    assert [c["day"] for c in seen] == list(range(1, 11)), "and each cycle was reported as it finished"


def test_a_topic_over_the_bar_becomes_a_core_and_a_lone_episode_is_let_go(grown):
    client, record, _ = grown
    cores = _cores(client)
    assert cores == ["Planted the tomato seedlings along the south fence of the garden and staked each one."], cores
    day8 = next(c for c in record["cycles"] if c["day"] == 8)
    assert day8["operations"] == {"new_core": 1, "age_out": 2} and day8["landed"] == 3, day8
    assert "Dropped the library books back." not in _shorts(client) + cores, "said once: let go, by a verdict"


def test_nothing_from_a_later_day_counts_as_evidence_for_an_earlier_one(grown):
    client, _, _ = grown
    assert not [c for c in _cores(client) if "harbour" in c.lower()], \
        "on day 8 the harbour had been said twice; the store could not see days 9 and 10"
    assert "Walked down to the harbour wall before breakfast." not in _shorts(client)


def test_the_last_week_stays_in_short_term_as_it_would_in_a_house(grown):
    client, record, _ = grown
    left = _shorts(client)
    assert sorted(left) == sorted(["The harbour was full of fishing boats.", "Bought mussels at the harbour.",
                                   "Rain over the harbour all day."]), left
    assert record["store"] == {"long": {"core": 1}, "short": 3}, record["store"]


def test_the_record_says_what_was_done(grown):
    _, record, _ = grown
    assert record["days"] == 10 and record["episodes"] == 8
    assert record["model"] == "mechanical" and record["reviewer"] == "approve"
    assert record["operations"] == {"new_core": 1, "age_out": 4} and record["landed"] == 5 and record["refused"] == 0


def test_the_window_makes_exactly_the_week_old_due():
    lifetime, house = (8 + DAYS - 1) * DAY, 8 * DAY
    for cycle in range(1, DAYS + 1):
        window = window_for(cycle, DAYS, lifetime, house)
        left = {d: lifetime - (DAYS - d) * DAY for d in range(1, DAYS + 1)}        # seconds of life left, by story-day
        assert {d for d, s in left.items() if s <= window} == {d for d in range(1, DAYS + 1) if d <= cycle - 7}, cycle


def test_a_store_that_is_not_empty_is_refused_before_anything_is_written(tmp_path):
    app = _store(tmp_path, 8 + DAYS - 1)
    with TestClient(app) as client:
        client.post("/short", json={"content": "already here", "topic": "t"})
        with pytest.raises(BakeRefused) as e:
            bake_memory(URL, STORY, transport=_bridge(client))
        assert "already holds memories" in str(e.value)
        assert _shorts(client) == ["already here"], "and nothing of the story was written"
    app.state.store.close()


def test_a_lifetime_too_short_for_the_story_is_refused_with_the_number_to_set(tmp_path):
    app = _store(tmp_path, 8)
    with TestClient(app) as client:
        with pytest.raises(BakeRefused) as e:
            bake_memory(URL, STORY, transport=_bridge(client))
        assert f"lifetimes.short_term_seconds: {int((8 + DAYS - 1) * DAY)}" in str(e.value)
        assert _shorts(client) == []
    app.state.store.close()


def test_a_store_this_run_does_not_own_is_never_written(tmp_path):
    app = _store(tmp_path, 8 + DAYS - 1)
    with TestClient(app) as client:
        write_guard.allow_targets([])                       # no topology is running: Probe owns nothing
        with pytest.raises(write_guard.WriteTargetError):
            bake_memory(URL, STORY, transport=_bridge(client))
        assert _shorts(client) == [] and _cores(client) == [], "refused before the first episode and before any sleep"
    app.state.store.close()


def test_an_episode_needs_a_day_and_words():
    with pytest.raises(BakeRefused):
        plan_days([{"content": "no day"}])
    with pytest.raises(BakeRefused):
        plan_days([{"day": 1, "content": "  "}])
    with pytest.raises(BakeRefused):
        plan_days([])
    assert sorted(plan_days(STORY)) == [1, 2, 3, 8, 9, 10]


# ── the bake's reviewer and a check (28 Dec 2026) ────────────────────────────

def test_the_reviewer_answers_a_check_and_says_it_read_nothing():
    """Memory refuses a check answer with no basis (5.23). The bake's reviewer
    approves everything unread, so on a check it says exactly that."""
    from seren_probe.runtime.bake import _decision
    assert _decision(0, {"kind": "attach"}, "approve-all") == {"op": 0, "verdict": "approve"}
    guessed = _decision(3, {"kind": "check", "check": {"guess": "different"}}, "approve-all")
    assert guessed == {"op": 3, "label": "different",
                       "basis": "bake reviewer (approve-all): the small model's guess, taken unread"}
    blind = _decision(4, {"kind": "check", "check": {"guess": None}}, "approve-all")
    assert blind["label"] == "neither" and "nothing read" in blind["basis"] and "verdict" not in blind
