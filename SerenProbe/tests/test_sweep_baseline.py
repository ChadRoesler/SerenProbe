"""
A sweep's baseline names every knob a combo can move (7 Dec 2026).

/configure is cumulative, so each combo is sent as the baseline with the combo
laid over it, and the baseline is sent once more at the end. The baseline held
k, n_results, the hop knobs, each store's weight and floor and the three merge
knobs. Every knob the Corpus Callosum gained after October 2026 was missing
from it, so a set that swept one left the Callosum on the last value it tried,
for the next set and for whoever asked it afterwards. Pinned here:

- the baseline carries every newer knob the Callosum reports, at the value it
  reports
- no page is sent as 0, because the Callosum reads null as "not sent" and only
  clears a page on 0
- a knob an older Callosum does not report is left out
- the two that can be set and not read come from the corpus's deployed Config
- with that baseline, a combo that does not name a knob resets it
- a pod's files are kept in Probe's own state dir, not the system temp dir
"""
from __future__ import annotations

import tempfile
from pathlib import Path

from seren_probe.runtime.docker_env import state_dir, topology_work_dir
from seren_probe.runtime.regrade_live import _NEWER_SCC_KNOBS, full_config_body, newer_baseline

REPORTED = {"k": 60, "n_results": 10, "budget_tokens": None, "satellite_share": 0.25, "satellite_share_from": 250,
            "satellite_share_full": 750, "satellite_top": 5, "satellites_per_core": 5, "satellite_order": "match",
            "citation_edges_enabled": True, "citation_budget": 3, "citation_top": 5, "name_budget": 2, "edge_rows": "all",
            "name_share": 0.15, "edge_order": "count", "edge_witness": False, "witness_share": 0.5, "name_near": 0.0,
            "name_strong": 1.0, "edge_said": True, "edge_words": 0.25, "edge_words_other": False, "learns": True,
            "satellite_edges_enabled": True, "satellite_budget": 3}


def test_the_baseline_carries_every_newer_knob_the_callosum_reports():
    base = newer_baseline(REPORTED, {})
    assert set(_NEWER_SCC_KNOBS) <= set(base), sorted(set(_NEWER_SCC_KNOBS) - set(base))
    assert {k: base[k] for k in ("satellite_share", "satellite_order", "name_budget", "edge_said", "edge_words")} == \
        {"satellite_share": 0.25, "satellite_order": "match", "name_budget": 2, "edge_said": True, "edge_words": 0.25}
    assert base["satellite_edges_enabled"] is True and base["satellite_budget"] == 3
    assert "k" not in base and "n_results" not in base, "those two are the caller's, read as they always were"


def test_no_page_is_sent_as_zero_and_a_page_as_itself():
    assert newer_baseline(REPORTED, {})["budget_tokens"] == 0, "null is 'not sent' to the Callosum; 0 is what clears a page"
    assert newer_baseline({**REPORTED, "budget_tokens": 3000}, {})["budget_tokens"] == 3000


def test_a_knob_an_older_callosum_does_not_report_is_left_out():
    older = {k: v for k, v in REPORTED.items() if k not in ("edge_said", "edge_words", "name_strong")}
    base = newer_baseline(older, {})
    assert not {"edge_said", "edge_words", "name_strong"} & set(base)
    assert base["name_budget"] == 2, "and the ones it does report are still there"


def test_what_can_be_set_and_not_read_comes_from_the_deployed_config():
    assert "edges_enabled" not in newer_baseline(REPORTED, {}), "nobody said: it is not guessed"
    base = newer_baseline(REPORTED, {"edges_enabled": False, "edge_budget": 5})
    assert base["edges_enabled"] is False and base["edge_budget"] == 5
    assert newer_baseline({**REPORTED, "edges_enabled": True}, {"edges_enabled": False})["edges_enabled"] is True, \
        "a Callosum that does report it is believed over the config"


def test_with_that_baseline_a_combo_that_does_not_name_a_knob_resets_it():
    baseline = {"k": 60, "n_results": 10, **newer_baseline(REPORTED, {})}
    swept = full_config_body({"satellite_share": 0.6, "budget_tokens": 3000}, {}, baseline)
    assert swept["satellite_share"] == 0.6 and swept["budget_tokens"] == 3000
    after = full_config_body({"n_results": 20}, {}, baseline)       # the next set names neither
    assert after["satellite_share"] == 0.25 and after["budget_tokens"] == 0, "back where the sweep started, page cleared"
    assert after["n_results"] == 20 and after["edge_said"] is True


def test_a_pods_files_are_kept_in_probes_own_state_dir():
    where = topology_work_dir("seren-probe-target")
    assert where == state_dir() / "pods" / "seren-probe-target"
    assert Path(tempfile.gettempdir()) not in where.parents, "a reboot empties the temp dir and strands the pod"
