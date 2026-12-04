"""Offline ranking replay: selection evidence without changing Host state."""

import json
import math

import pytest

from suite_helpers import mock_service

from proofmesh import cli
from proofmesh.demo_task import MODULE
from proofmesh.dispatch_replay import replay_dispatch


def candidate(node_id, *, unblock_count, tier_distance):
    return dict(task_id="one", node_id=node_id, deps_ready=True,
                unblock_count=unblock_count, tier_distance=tier_distance,
                diversity_rank=1, fair_share_load=0, has_checkpoint=False,
                priority=10)


def test_replay_compares_same_eligible_snapshot_without_mutation():
    queue = [candidate("fit", unblock_count=0, tier_distance=0),
             candidate("unblock", unblock_count=3, tier_distance=1),
             dict(candidate("other", unblock_count=20, tier_distance=0), task_id="two")]
    snapshot = {"queue": queue}
    original = json.dumps(snapshot)
    result = replay_dispatch(snapshot, "one", budget=1)
    assert result["baseline"] == ["fit"]
    assert result["critical_path"] == ["unblock"]
    assert result["changed"] and result["captured_candidates"] == 2
    assert result["reasons"]["unblock"]["unblock_count"] == 3
    assert json.dumps(snapshot) == original


def test_replay_baseline_matches_real_dispatch_and_cli(tmp_path, capsys):
    with mock_service(tmp_path / "board.db") as service:
        service.create_task(task_id="one", root_node_id="root", module_name=MODULE,
                            frozen_statement="True")
        snapshot = service.get_dispatch_queue(model_id="gpt-5.4", limit=100)
        selected = replay_dispatch(snapshot, "one")
        assert selected["baseline"] == [service.claim_next_node("agent", model_id="gpt-5.4")["node_id"]]
        path = tmp_path / "snapshot.json"
        path.write_text(json.dumps(snapshot), encoding="utf-8")
        assert cli.main(["dispatch-replay", "--snapshot", str(path), "--task-id", "one"]) == 0
        assert json.loads(capsys.readouterr().out) == selected


def test_dispatch_queue_capture_limit_is_configurable(tmp_path, capsys):
    board = tmp_path / "board.db"
    with mock_service(board) as service:
        for task_id in ("one", "two"):
            service.create_task(task_id=task_id, root_node_id=task_id + "Root",
                                module_name=MODULE, frozen_statement="True")
        for limit in (1, 2):
            assert cli.main(["dispatch-queue", "--db", str(board), "--model-id", "gpt-5.4",
                             "--limit", str(limit), "--json"]) == 0
            assert len(json.loads(capsys.readouterr().out)["queue"]) == limit


@pytest.mark.parametrize("snapshot,task_id,budget", [
    ({"queue": "bad"}, "one", 1),
    ({"queue": [candidate("same", unblock_count=0, tier_distance=0)] * 2}, "one", 1),
    ({"queue": []}, "one", True),
])
def test_replay_rejects_invalid_inputs(snapshot, task_id, budget):
    with pytest.raises(ValueError):
        replay_dispatch(snapshot, task_id, budget)


@pytest.mark.parametrize("field", ["unblock_count", "tier_distance", "diversity_rank", "fair_share_load", "priority"])
@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
def test_replay_rejects_non_finite_ranking_signals(field, value):
    row = candidate("bad", unblock_count=0, tier_distance=0)
    row[field] = value
    with pytest.raises(ValueError, match=field):
        replay_dispatch({"queue": [row]}, "one")


@pytest.mark.parametrize("unblock_count", [0, 3])
def test_replay_preserves_family_deferral_before_unblock_and_fit(unblock_count):
    fresh = candidate("fresh", unblock_count=0, tier_distance=1)
    deferred = dict(candidate("deferred", unblock_count=unblock_count, tier_distance=0),
                    family_retry_deferred=True)
    snapshot = {"queue": [fresh, deferred]}
    result = replay_dispatch(snapshot, "one", budget=1)
    assert result["critical_path"] == result["baseline"] == ["fresh"]
    assert not result["changed"] and not result["reasons"]["fresh"]["family_retry_deferred"]
    assert replay_dispatch(snapshot, "one", budget=2)["reasons"]["deferred"]["family_retry_deferred"]

    deferred["family_retry_deferred"] = "false"
    with pytest.raises(ValueError, match="family_retry_deferred"):
        replay_dispatch(snapshot, "one")
