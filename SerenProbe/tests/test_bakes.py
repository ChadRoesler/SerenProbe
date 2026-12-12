"""
A bake grown, kept, and a store filled from it (12 Dec 2026).

test_bake.py pins the growing; test_bake_config.py everything around it with
nothing real underneath. This is the whole road with the REAL Memory app and
the REAL hippocampus (mechanical, so no model), in-process: a config asks for a
bake, it is grown in a store of its own, what grew is kept as rows, and a second
store, an ordinary one with a house's lifetime, is filled from the kept rows by
the copy a live store goes through. Pinned:

- what is kept is what grew: the core, the week still in short-term, and
  nothing of what was let go
- the store filled from it holds the same long-term and the same short-term
- an episode's ref means the row it lives in now: the core made of it, or
  itself if it is still in short-term; one that was let go points at nothing
- a bake is grown once: asked for again it is found, and `again` grows it
  afresh
- on a second run the answer key is rebuilt by matching words, to the same rows
"""
from __future__ import annotations

import contextlib

import httpx
import pytest
import yaml

pytest.importorskip("seren_hippocampus")
pytest.importorskip("seren_memory")

from fastapi.testclient import TestClient  # noqa: E402

from seren_probe.core.topology import compile_topology  # noqa: E402
from seren_probe.runtime import bakes, live_import, write_guard  # noqa: E402
from seren_probe.runtime.bake import DAY  # noqa: E402
from test_bake import STORY, _store  # noqa: E402

BAKER_URL = "http://baker.test"
POD_URL = "http://pod.test"
REFS = {"Planted the tomato seedlings along the south fence of the garden and staked each one.": "ep-seedlings",
        "Dropped the library books back.": "ep-books",
        "Rain over the harbour all day.": "ep-rain"}
EPISODES = [dict(e, ref=REFS[e["content"]]) if e["content"] in REFS else dict(e) for e in STORY]


def _topo():
    return compile_topology({"ProbeConfig": {
        "StartingPort": 7520,
        "Loci": {"LociCount": 1, "LociConfigs": [{"Name": "facts", "Port": 7521}]},
        "Memory": {"MemoryCount": 2, "MemoryConfigs": [
            {"Name": "early", "Port": 7522, "Bake": {"Episodes": yaml.safe_dump(EPISODES)}},
            {"Name": "late", "Port": 7523, "Bake": {"Episodes": yaml.safe_dump(EPISODES)}}]},
        "Corpus": {"CorpusCount": 1, "CorpusConfigs": [
            {"Name": "house", "Port": 7529, "Stores": [{"Store": "facts"}, {"Store": "early"}]}]}}})


class Oven:
    """The baking store, in-process: an empty Memory with the bake's lifetime,
    stood up when a bake asks and closed when it is kept."""

    def __init__(self, tmp_path):
        self.tmp_path, self.client, self.lit = tmp_path, None, 0

    @contextlib.contextmanager
    def stand_up(self, topology, bake):
        self.lit += 1
        app = _store(self.tmp_path / f"baker-{self.lit}", bake.lifetime_seconds / DAY)
        with TestClient(app) as client:
            self.client = client
            write_guard.allow_targets([BAKER_URL])
            try:
                yield BAKER_URL
            finally:
                write_guard.allow_targets([])
                self.client = None
        with contextlib.suppress(Exception):
            app.state.store.close()

    def transport(self) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            url = request.url.path + (f"?{request.url.query.decode()}" if request.url.query else "")
            r = self.client.request(request.method, url, content=request.content,
                                    headers={k: v for k, v in request.headers.items() if k.lower() == "content-type"})
            return httpx.Response(r.status_code, content=r.content, headers={"content-type": "application/json"})
        return httpx.MockTransport(handler)

    def get(self, url, path, params=None, **kw):
        return self.client.get(path, params=params or {}).json()

    def grow(self, topo, **kw):
        return bakes.grow_declared(topo, stand_up=self.stand_up, transport=self.transport(), get=self.get, **kw)


@pytest.fixture
def kitchen(tmp_path, monkeypatch):
    monkeypatch.setattr(bakes, "bakes_dir", lambda: tmp_path / "bakes")
    oven = Oven(tmp_path)
    topo = _topo()
    grown = oven.grow(topo)
    return oven, topo, grown


@pytest.fixture
def pod(tmp_path):
    """An ordinary store with a house's lifetime: what a pod's node is."""
    app = _store(tmp_path / "pod", 8)
    with TestClient(app) as client:
        yield client
    with contextlib.suppress(Exception):
        app.state.store.close()


def _post(client):
    return lambda url, path, body, timeout=None: client.post(path, json=body).json()


def _get(client):
    return lambda url, path, params=None, **kw: client.get(path, params=params or {}).json()


def _words(client, path, **params):
    return sorted(r["content"] for r in client.get(path, params=params).json()["entries"])


def test_what_is_kept_is_what_grew(kitchen):
    oven, topo, grown = kitchen
    assert oven.lit == 1 and len(grown) == 1, "two nodes ask for the same thing: one bake"
    said = grown[0]
    assert said["grown"] is True and said["nodes"] == ["early", "late"]
    assert said["days"] == 10 and said["episodes"] == 8 and said["model"] == "mechanical"
    assert said["operations"] == {"new_core": 1, "age_out": 4} and said["rows"] == {"short": 3, "near": 0, "long": 1}
    assert said["let_go"] == 1 and "hippocampus" in said["versions"]
    kept, not_grown = bakes.kept_for(topo)
    assert not not_grown and kept["early"] is not None and kept["early"]["fingerprint"] == kept["late"]["fingerprint"]
    rows = kept["early"]["rows"]
    assert [r["content"] for r in rows["long"]] == ["Planted the tomato seedlings along the south fence of the garden and staked each one."]
    assert "Dropped the library books back." not in [r["content"] for r in rows["short"] + rows["long"]]
    assert kept["early"]["let_go"] == ["ep-books"] and set(kept["early"]["refs"]) == {"ep-seedlings", "ep-rain"}
    assert "refs" not in kept["early"]["record"], "where each episode went is the kept bake's to say, in one place"


def test_a_store_filled_from_the_kept_bake_holds_what_grew(kitchen, pod):
    _, topo, _ = kitchen
    kept, _ = bakes.kept_for(topo)
    refs: dict = {}
    report = live_import.import_live_stores(topo, {"early": POD_URL}, post=_post(pod), refs_out=refs,
                                            bakes={"early": kept["early"]})
    assert report["early"]["short"] == 3 and report["early"]["long"] == 1 and report["early"]["bake"] == kept["early"]["fingerprint"]
    assert _words(pod, "/long") == ["Planted the tomato seedlings along the south fence of the garden and staked each one."]
    assert _words(pod, "/short", limit=1000) == sorted(["The harbour was full of fishing boats.", "Bought mussels at the harbour.",
                                                        "Rain over the harbour all day."])
    core = pod.get("/long").json()["entries"][0]
    rain = next(r for r in pod.get("/short", params={"limit": 1000}).json()["entries"] if r["content"].startswith("Rain"))
    assert refs["early:ep-seedlings"] == core["id"], "the episode that became the core is answered by the core"
    assert refs["early:ep-rain"] == rain["id"], "the one still in short-term is itself"
    assert not [k for k in refs if "ep-books" in k], "let go: nothing to point at"

    again, unbound = live_import.live_ref_map(topo, {"early": POD_URL}, get=_get(pod), bakes={"early": kept["early"]})
    assert not unbound
    assert again["early:ep-seedlings"] == core["id"] and again["early:ep-rain"] == rain["id"], \
        "a second run finds the same rows by their words"


def test_a_bake_is_grown_once_and_again_grows_it_afresh(kitchen):
    oven, topo, grown = kitchen
    second = oven.grow(topo)
    assert oven.lit == 1 and second[0]["grown"] is False and second[0]["fingerprint"] == grown[0]["fingerprint"]
    assert second[0]["baked_at"] == grown[0]["baked_at"], "the same bake, found"
    third = oven.grow(topo, again=True, only="late")
    assert oven.lit == 2 and third[0]["grown"] is True and third[0]["fingerprint"] == grown[0]["fingerprint"]
    with pytest.raises(bakes.BakeRefused, match="nobody"):
        oven.grow(topo, only="nobody")


def test_a_model_key_is_looked_up_by_name_and_a_missing_one_stops_the_bake(kitchen):
    oven, topo, _ = kitchen
    spec = bakes.declared(topo)[0]
    spec.spec["model"] = {"url": "http://192.0.2.9:8090/v1"}
    spec.spec["model_keys"] = {"lodestar_token": "the-lodestar"}
    before = oven.lit
    with pytest.raises(bakes.BakeRefused, match="the-lodestar"):
        bakes.grow(topo, spec, stand_up=oven.stand_up, transport=oven.transport(), get=oven.get, key_of=lambda name: None)
    assert oven.lit == before, "refused before a store was stood up"
