"""Formal read-only Planner Reflector: feasibility, risk triage, handoff, MCP/REST/CLI."""

import json
import time
from contextlib import closing

import pytest

from proofmesh import cli
from proofmesh import service as service_module
from proofmesh.db import ProofMeshDB
from proofmesh.reflector import POLICY
from proofmesh.rpc import dispatch, tool_definition, tools_for_role
from proofmesh.service import ProofMeshService
from proofmesh.verifier import Verifier
from test_v02_ops import team_server
from test_v20a_multi_planner_dispatch import roster, task
from test_v23_invites_and_hot_tokens import request


@pytest.fixture
def service():
    with closing(ProofMeshDB(":memory:")) as db:
        yield ProofMeshService(db, Verifier("mock"))


def test_clean_route_has_high_feasibility_and_low_untested_confidence(service):
    service.create_task(**task("tree"))
    report = service.reflect_route("tree")
    assert report["task_id"] == "tree"
    assert report["scope"] == "task"
    assert report["available"] is True and report["degraded"] is False
    assert report["policy"] == POLICY
    assert report["feasibility"]["level"] == "high"
    assert report["feasibility"]["score"] == 100
    assert report["feasibility"]["confidence"] == "low"
    assert report["recommended_action"] == "continue"
    assert report["risks"] == []
    assert report["hotspots"][0]["node_id"] == "treeRoot"

    node_report = service.reflect_route("tree", node_id="treeRoot")
    assert node_report["scope"] == "node"
    assert node_report["stale_target"] is False
    assert node_report["feasibility"]["level"] == "high"
    assert node_report["handoff_packet"]["node"]["node_id"] == "treeRoot"
    assert node_report["handoff_packet"]["node"]["status"] == "OPEN"
    assert node_report["handoff_packet"]["node"]["version"] == 1


def test_confirmed_counterexample_blocks_route_and_lists_preservable_verified_children(service):
    service.create_task(
        task_id="ce_task",
        module_name="Conjectures.Demo.CounterexampleRoute",
        frozen_statement="2 + 2 ≤ 8",
        root_node_id="root_ce",
        child_specs=[
            {"node_id": "leaf_ok", "statement": "2 + 2 ≤ 4"},
            {"node_id": "leaf_bad", "statement": "4 ≤ 8"},
        ],
        glue_proof="by exact Nat.le_trans leaf_ok leaf_bad",
    )
    service.claim_node("leaf_ok", "alice", model_id="claude-fable-5-2")
    service.submit_proof("leaf_ok", "alice", "by decide")

    claim = service.claim_node("leaf_bad", "bob", model_id="qwen4-max")
    rep = service.report_failure(
        "leaf_bad", "bob", "STATEMENT_FALSE", "tested small case",
        lease_epoch=claim["lease_epoch"],
        count_counterexample={
            "instance": "n = 10",
            "reproduction": "lhs = 5, rhs = 4",
            "lhs_lower_bound": 5,
            "rhs_upper_bound": 4,
        },
    )
    service.review_count_counterexample("leaf_bad", rep["failure_id"], "confirm", "reproduced locally")

    node_rep = service.reflect_route("ce_task", node_id="leaf_bad")
    assert node_rep["feasibility"]["level"] == "blocked"
    assert node_rep["feasibility"]["score"] <= 14
    assert node_rep["feasibility"]["confidence"] == "high"
    assert node_rep["recommended_action"] == "route_pivot"
    assert node_rep["risks"][0]["code"] == "CONFIRMED_COUNTEREXAMPLE"
    assert node_rep["risks"][0]["category"] == "mathematical"

    task_rep = service.reflect_route("ce_task")
    assert task_rep["feasibility"]["level"] == "blocked"
    assert task_rep["summary"]["blocked_nodes"] == 1
    assert task_rep["hotspots"][0]["node_id"] == "leaf_bad"

    # Root sees verified direct child as preservable when replanning.
    root_rep = service.reflect_route("ce_task", node_id="root_ce")
    assert root_rep["handoff_packet"]["verified_subtree"]["preservable_direct_children"] == ["leaf_ok"]


def test_cross_family_impasse_and_privacy_boundary(service):
    service.create_task(**task("impasse"))
    service.claim_node("impasseRoot", "alice_secret_handle", model_id="qwen4-max")
    service.report_failure("impasseRoot", "alice_secret_handle", "LOCAL_STUCK", "SECRET_PEER_PROSE_ONE")
    service.claim_node("impasseRoot", "bob_secret_handle", model_id="claude-fable-5-2")
    service.report_failure("impasseRoot", "bob_secret_handle", "LOCAL_STUCK", "SECRET_PEER_PROSE_TWO")

    rep = service.reflect_route("impasse", node_id="impasseRoot")
    serialized = json.dumps(rep, ensure_ascii=False)
    assert rep["feasibility"]["level"] == "low"
    assert rep["feasibility"]["confidence"] == "high"
    assert rep["recommended_action"] == "local_replan"
    codes = {r["code"] for r in rep["risks"]}
    assert "CROSS_FAMILY_IMPASSE" in codes
    # Privacy & untrusted-peer boundary: no peer prose, no member IDs, no raw model family strings.
    assert "SECRET_PEER_PROSE" not in serialized
    assert "alice_secret_handle" not in serialized
    assert "bob_secret_handle" not in serialized
    assert "qwen" not in serialized.lower()
    assert "claude" not in serialized.lower()


def test_import_gap_and_high_replan_churn_recommendations(service):
    service.create_task(**task("gap_task"))
    service.claim_node("gap_taskRoot", "alice", model_id="qwen4-max")
    service.report_failure("gap_taskRoot", "alice", "MISSING_MATHLIB_LEMMA", "needs theorem X")

    rep = service.reflect_route("gap_task", node_id="gap_taskRoot")
    assert rep["feasibility"]["level"] == "medium"
    assert rep["recommended_action"] == "bounded_experiment"
    assert rep["risks"][0]["code"] == "IMPORT_OR_LIBRARY_GAP"
    assert rep["risks"][0]["category"] == "formalization"
    assert "search_task_imports" in rep["recommendations"][0]["tool_hints"]

    # High churn + repeated failure -> escalate_to_lead
    service.claim_node("gap_taskRoot", "bob", model_id="claude-fable-5-2")
    service.report_failure("gap_taskRoot", "bob", "MISSING_MATHLIB_LEMMA", "still missing")
    with service.db.transaction() as conn:
        conn.execute("UPDATE nodes SET replan_count=3 WHERE node_id='gap_taskRoot'")
    churn_rep = service.reflect_route("gap_task", node_id="gap_taskRoot")
    assert churn_rep["feasibility"]["level"] in ("low", "blocked")
    assert churn_rep["recommended_action"] == "escalate_to_lead"
    assert "HIGH_REPLAN_CHURN" in {r["code"] for r in churn_rep["risks"]}


def test_transitive_explicit_dependents_and_upstream_blocking(service):
    service.create_task(
        task_id="dep_task",
        module_name="Conjectures.Demo.DepRoute",
        frozen_statement="2 + 2 ≤ 8",
        root_node_id="dep_root",
        child_specs=[
            {"node_id": "lemma_base", "statement": "2 + 2 ≤ 4"},
            {"node_id": "lemma_mid", "statement": "4 ≤ 6", "depends_on": ["lemma_base"]},
            {"node_id": "lemma_top", "statement": "6 ≤ 8", "depends_on": ["lemma_mid", "lemma_base"]},
        ],
        glue_proof="by exact Nat.le_trans (Nat.le_trans lemma_base lemma_mid) lemma_top",
    )
    base_rep = service.reflect_route("dep_task", node_id="lemma_base")
    assert [d["node_id"] for d in base_rep["handoff_packet"]["explicit_dependents"]] == ["lemma_mid", "lemma_top"]
    assert "UNVERIFIED_BLAST_RADIUS" in {r["code"] for r in base_rep["risks"]}
    assert base_rep["recommended_action"] == "bounded_experiment"

    # Once base fails repeatedly, downstream lemma_mid detects BLOCKED_UPSTREAM_DEPENDENCY.
    service.claim_node("lemma_base", "alice", model_id="qwen4-max")
    service.report_failure("lemma_base", "alice", "TACTIC_TIMEOUT", "timeout 1")
    service.claim_node("lemma_base", "bob", model_id="claude-fable-5-2")
    service.report_failure("lemma_base", "bob", "TACTIC_TIMEOUT", "timeout 2")
    mid_rep = service.reflect_route("dep_task", node_id="lemma_mid")
    assert "BLOCKED_UPSTREAM_DEPENDENCY" in {r["code"] for r in mid_rep["risks"]}
    assert mid_rep["recommended_action"] == "pause_downstream_expansion"


def test_closed_targets_close_status_version_race_cleanly(service):
    service.create_task(
        task_id="race_task",
        module_name="Conjectures.Demo.RaceCheck",
        frozen_statement="2 + 2 ≤ 8",
        root_node_id="race_root",
        child_specs=[
            {"node_id": "leaf_a", "statement": "2 + 2 ≤ 4"},
            {"node_id": "leaf_b", "statement": "4 ≤ 8"},
        ],
        glue_proof="by exact Nat.le_trans leaf_a leaf_b",
    )
    # Verify leaf_a and prune leaf_b (via replanning parent without keeping leaf_b).
    service.claim_node("leaf_a", "alice", model_id="claude-fable-5-2")
    service.submit_proof("leaf_a", "alice", "by decide")
    verified_rep = service.reflect_route("race_task", node_id="leaf_a")
    assert verified_rep["stale_target"] is True
    assert verified_rep["feasibility"]["level"] == "resolved"
    assert verified_rep["recommended_action"] == "no_action_needed"

    # Replan root back to OPEN -> leaf_b becomes PRUNED while its version stays 1 (the #103 race).
    service.replan_node("race_root")
    pruned_rep = service.reflect_route("race_task", node_id="leaf_b")
    assert pruned_rep["stale_target"] is True
    assert pruned_rep["handoff_packet"]["node"]["version"] == 1
    assert pruned_rep["handoff_packet"]["node"]["status"] == "PRUNED"
    assert pruned_rep["feasibility"]["level"] == "pruned"
    assert pruned_rep["recommended_action"] == "discard_pruned_route"


def test_mcp_tool_contract_role_gate_and_validation(service):
    assert "reflect_route" in tools_for_role("planner")
    assert "reflect_route" in tools_for_role("admin")
    assert "reflect_route" not in tools_for_role("prover")
    schema = tool_definition("reflect_route")["inputSchema"]
    assert schema["required"] == ["task_id"]
    assert schema["additionalProperties"] is False
    assert schema["properties"]["max_findings"]["minimum"] == 1
    assert schema["properties"]["max_findings"]["maximum"] == 10

    service.create_task(**task("mcp_tree"))
    call = dict(jsonrpc="2.0", id=1, method="tools/call",
                params={"name": "reflect_route", "arguments": {"task_id": "mcp_tree"}})
    denied = dispatch(service, call, role="prover")
    assert denied["error"]["code"] == -32003

    answer = dispatch(service, call, role="planner")
    assert answer["result"]["isError"] is False
    payload = json.loads(answer["result"]["content"][0]["text"])
    assert payload["task_id"] == "mcp_tree" and payload["scope"] == "task"

    node_call = dict(jsonrpc="2.0", id=2, method="tools/call",
                     params={"name": "reflect_route",
                             "arguments": {"task_id": "mcp_tree", "node_id": "mcp_treeRoot", "max_findings": 2}})
    node_ans = dispatch(service, node_call, role="planner")
    node_payload = json.loads(node_ans["result"]["content"][0]["text"])
    assert node_payload["scope"] == "node" and node_payload["node_id"] == "mcp_treeRoot"

    with pytest.raises(ValueError, match="max_findings"):
        service.reflect_route("mcp_tree", max_findings=0)
    with pytest.raises(ValueError, match="max_findings"):
        service.reflect_route("mcp_tree", max_findings=True)
    with pytest.raises(KeyError):
        service.reflect_route("no_such_task")
    with pytest.raises(KeyError):
        service.reflect_route("mcp_tree", node_id="no_such_node")


def test_rest_and_cli_reflect(service, tmp_path, capsys):
    service.create_task(**task("ops_tree"))
    db_path = tmp_path / "reflect.sqlite"
    with closing(ProofMeshDB(db_path)) as db:
        ProofMeshService(db, Verifier("mock")).create_task(**task("ops_tree"))

    assert cli.main(["reflect", "--db", str(db_path), "ops_tree", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["task_id"] == "ops_tree" and out["feasibility"]["level"] == "high"

    assert cli.main(["reflect", "--db", str(db_path), "ops_tree", "--node-id", "ops_treeRoot"]) == 0
    text = capsys.readouterr().out
    assert "Reflect ops_tree/ops_treeRoot:" in text
    assert "feasibility=high" in text

    keys, tokens = roster(owner="planner", bob="prover", ops="admin")
    with team_server(service, tokens) as base:
        assert request(base, "/api/tasks/ops_tree/reflect", token=keys["bob"])[0] == 403
        status, body = request(base, "/api/tasks/ops_tree/reflect", token=keys["owner"])
        assert status == 200 and body["task_id"] == "ops_tree" and body["scope"] == "task"
        status, node_body = request(base, "/api/tasks/ops_tree/reflect?node_id=ops_treeRoot&max_findings=2",
                                    token=keys["ops"])
        assert status == 200 and node_body["scope"] == "node" and node_body["node_id"] == "ops_treeRoot"
        assert request(base, "/api/tasks/ops_tree/reflect?max_findings=bad", token=keys["owner"])[0] == 400
        assert request(base, "/api/tasks/ops_tree/reflect?unknown=1", token=keys["owner"])[0] == 400
        assert request(base, "/api/tasks/ops_tree/reflect?node_id=missing", token=keys["owner"])[0] == 404


def test_reflector_fault_is_isolated_fail_open(service, monkeypatch):
    service.create_task(**task("fault_tree"))
    monkeypatch.setattr(service_module, "reflector", None)
    degraded = service.reflect_route("fault_tree")
    assert degraded["available"] is False and degraded["degraded"] is True
    assert degraded["recommended_action"] == "continue"
    # Core workflow remains unaffected.
    claim = service.claim_node("fault_treeRoot", "alice", model_id="claude-fable-5-2")
    assert claim["node_id"] == "fault_treeRoot"
