import json
import secrets
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from urllib.error import HTTPError

import pytest

from suite_helpers import case_context, mock_service

from test_v28_p0_security_2_4 import peer_value

from proofmesh.db import ProofMeshDB
from proofmesh.demo_task import MODULE
from proofmesh.service import ProofMeshService
from proofmesh.verifier import Verifier
from test_mcp_and_merger import http, rpc
from test_v02_ops import children, team_server


PROVER = {"propose_replan", "list_replan_proposals", "get_model_tiers", "claim_next_node", "list_open_nodes", "claim_node", "verify_draft", "submit_proof", "submit_refinement", "submit_skeleton",
          "save_checkpoint", "report_failure", "renew_lease", "post_note", "list_notes", "list_failure_history", "get_allowed_import_signatures", "search_task_imports"}
PLANNER = { "set_node_routing", "get_cluster_verifiers", "get_dispatch_queue", "update_task_policy", "create_task", "replan_node", "set_node_guidance", "force_release_node",
           "get_task_overview", "get_merged_proof", "get_task_credits", "get_leaderboard",
           "get_metacognition_report", "review_count_counterexample", "run_red_team_audit"}
TASK = dict(task_id="toy", root_node_id="root", module_name=MODULE, frozen_statement="True")


@pytest.fixture
def service(monkeypatch):
    monkeypatch.delenv("PROOFMESH_DEFAULT_MAX_VERIFY_ATTEMPTS", raising=False)
    monkeypatch.delenv("PROOFMESH_L2_IMAGE", raising=False)
    with closing(ProofMeshDB(":memory:", lease_ttl=25)) as db:
        yield ProofMeshService(db, Verifier("mock"))


def call(base, token, name, **args):
    msg = rpc("tools/call", {"name": name, "arguments": args})
    return json.loads(http(base, "/mcp", msg, token)[1])


def success(base, token, name, **args):
    result = call(base, token, name, **args)["result"]
    assert not result["isError"], result
    return json.loads(result["content"][0]["text"])


def roles(planner, friend):
    return {planner: dict(role="planner", member_id="alice"), friend: dict(role="prover", member_id="bob")}


def test_one_host_plans_and_proves_in_parallel(monkeypatch):
    monkeypatch.delenv("PROOFMESH_DEFAULT_MAX_VERIFY_ATTEMPTS", raising=False)
    monkeypatch.delenv("PROOFMESH_L2_IMAGE", raising=False)
    for mode in ("no-token", "single-token", "team"):
        with case_context(mode=mode), mock_service(":memory:", lease_ttl=25) as service:
            exercise_parallel_team(service, mode)


def exercise_parallel_team(service, mode):
    planner = None if mode == "no-token" else secrets.token_hex()
    friend = secrets.token_hex() if mode == "team" else planner
    tokens = roles(planner, friend) if mode == "team" else None
    with team_server(service, tokens, token=planner if mode == "single-token" else None) as base:
        def manage(name, **args):
            return success(base, planner, name, **args)

        names = ("first", "second", "third", "fourth", "branch")
        manage("create_task", **TASK, child_specs=children(*names), glue_proof="by exact first")
        manage("set_node_guidance", node_id="first", guidance="Apply\u202e True.intro")
        owners = ("alice", "alice:codex-1", "alice:codex-2", "bob")
        work = [(name, agent, friend if agent == "bob" else planner) for name, agent in zip(names, owners)]

        def claim(job):
            name, agent, token = job
            return success(base, token, "claim_node", node_id=name, agent_id=agent, model_id="gpt-5.4")

        with ThreadPoolExecutor(max_workers=4) as pool:
            claims = list(pool.map(claim, work))
        assert claims[0]["planner_guidance"] == "Apply True.intro"
        assert "authoritative" in claims[0]["planner_guidance_policy"].lower()
        overview = manage("get_task_overview", task_id="toy")
        assert {n["claimed_by"] for n in overview["nodes"] if n["status"] == "LEASED"} == set(owners)
        assert next(n for n in overview["nodes"] if n["node_id"] == "first")["planner_guidance"] == "Apply True.intro"
        assert manage("verify_draft", node_id="first", agent_id="alice", proof_body="by trivial")["ok"]
        manage("save_checkpoint", node_id="second", agent_id=owners[1], partial_code="by trivial")
        manage("force_release_node", node_id="second", reason="window closed")
        work[1] = ("second", "alice:replacement", planner)
        assert peer_value(claim(work[1])["draft_checkpoint"]["partial_code"]) == "by trivial"

        manage("replan_node", node_id="branch", child_specs=children("oldLeaf"), glue_proof="by exact oldLeaf")
        manage("claim_node", node_id="oldLeaf", agent_id="alice", model_id="gpt-6-sol")
        manage("submit_refinement", node_id="oldLeaf", agent_id="alice",
               child_specs=children("childA", "childB"), glue_proof="by exact childA")
        manage("claim_node", node_id="childA", agent_id="alice", model_id="gpt-5.4", token_budget=100)
        for name, agent, token in work:
            assert success(base, token, "submit_proof", node_id=name, agent_id=agent, proof_body="by trivial")["ok"]
        manage("save_checkpoint", node_id="childA", agent_id="alice", release=True)
        final = manage("replan_node", node_id="branch", proof_body="by trivial", contributor="alice",
                       model_id="gpt-5", harness="codex", harness_version="1.0")
        assert final["status"] == "MERGED"
        assert {n["node_id"] for n in final["nodes"] if n["status"] == "PRUNED"} == {"oldLeaf", "childA", "childB"}
        merged = manage("get_merged_proof", task_id="toy")["merged_source"]
        assert MODULE in merged and "oldLeaf" not in merged
        credits = manage("get_task_credits", task_id="toy")["contributors"]
        assert sum(c["verified_leaves"] for c in credits) == 5
        assert any(c["contributor"] == "alice" and c["model_family"] == "gpt" and c["harness"] == "codex"
                   and c["harness_version"] == "1.0" for c in credits)


def test_role_catalog_and_rest_boundaries(service):
    planner, friend = secrets.token_hex(), secrets.token_hex()
    with team_server(service, roles(planner, friend)) as base:
        for token, expected in ((planner, PLANNER | PROVER), (friend, PROVER)):
            catalog = json.loads(http(base, "/mcp", rpc("tools/list"), token)[1])
            assert {t["name"] for t in catalog["result"]["tools"]} == expected
        for name in PLANNER:
            assert call(base, friend, name)["error"] == dict(code=-32003, message="planner role required")
        success(base, planner, "create_task", **TASK)
        success(base, friend, "claim_node", node_id="root", agent_id="bob", model_id="gpt-5.4")
        for route, args in (("guidance", {"guidance": "Use induction"}), ("release", {"reason": "handoff"})):
            path = "/api/tasks/toy/nodes/root/" + route
            for url, token, expected in ((path, friend, 403), (path.replace("/toy/", "/other/"), planner, 404)):
                with pytest.raises(HTTPError) as exc:
                    http(base, url, args, token)
                assert exc.value.code == expected
            assert http(base, path, args, planner)[0] == 200
        handoff = success(base, friend, "claim_node", node_id="root", agent_id="bob", model_id="gpt-5.4")
        assert handoff["planner_guidance"] == "Use induction"
        assert success(base, friend, "renew_lease", node_id="root", agent_id="bob")["budget"]["verify_attempts_used"] == 0

        data = dict(TASK, task_id="rest", root_node_id="restRoot")
        path = "/api/tasks/rest/nodes/restRoot/replan"
        for key, endpoint, code in ((None, "/api/tasks", 401), ("invalid", path, 401),
                                    (friend, "/api/tasks", 403), (friend, path, 403)):
            with pytest.raises(HTTPError) as err:
                http(base, endpoint, data, key)
            assert err.value.code == code
        assert http(base, "/api/tasks", data, planner)[0] == 201
        with pytest.raises(HTTPError) as err:
            http(base, path.replace("rest", "other", 1), {}, planner)
        assert err.value.code == 404
        for agent in ("bob", "bob:cursor"):
            assert http(base, path, {}, planner)[0] == 200
            assert "error" in call(base, friend, "claim_node", node_id="restRoot", agent_id="bob2", model_id="gpt-5.4")
            assert not call(base, friend, "claim_node", node_id="restRoot", agent_id=agent, model_id="gpt-5.4")["result"]["isError"]
            assert "error" in call(base, friend, "submit_proof", node_id="restRoot", agent_id="alice", proof_body="by trivial")
            success(base, friend, "save_checkpoint", node_id="restRoot", agent_id=agent, release=True)


def test_rolling_inactivity_and_budget_cleanup(service, monkeypatch):
    service.create_task(**TASK)
    now = 1000
    monkeypatch.setattr("proofmesh.service.time.time", lambda: now)
    for caps in ({}, {"available_minutes": 120, "max_verify_attempts": 10000, "token_budget": 20000}):
        claim = service.claim_node("root", "alice", model_id="gpt-5.4", **caps)
        budget = claim["budget"]
        assert claim["lease_expires_at"] == now + 25 and budget["lease_policy"] == "rolling_inactivity"
        assert budget["limits_configured"] == bool(caps) and bool(budget["reminder"]) == (not caps)
        assert budget["token_budget"] == caps.get("token_budget")
        assert budget["max_verify_attempts"] == caps.get("max_verify_attempts")
        assert budget["session_deadline_at"] == (now + 7200 if caps else None)
        now += 25
        with pytest.raises(ValueError, match="active lease"):
            service.renew_lease("root", "alice")
        assert service.db.reclaim_expired_leases() == 1
        assert service.db.conn.execute("SELECT token_budget FROM nodes").fetchone()[0] is None
    service.claim_node("root", "alice", available_minutes=1, token_budget=123, model_id="gpt-5.4")
    deadline = now + 60
    for _ in range(2):
        now += 20
        with pytest.raises(ValueError, match="active lease"):
            service.renew_lease("root", "bob")
        renewed = service.renew_lease("root", "alice")
        assert renewed["lease_expires_at"] == min(now + 25, deadline)
        assert renewed["budget"]["verify_attempts_used"] == 0 and renewed["budget"]["token_budget"] == 123
    now = deadline
    with pytest.raises(ValueError, match="active lease"):
        service.renew_lease("root", "alice")


def test_planner_limits_and_atomic_rejection(service):
    service.create_task(**TASK, child_specs=children(*(f"n{i}" for i in range(8))), glue_proof="by exact n0")
    service.claim_node("n0", "alice", token_budget=100, model_id="gpt-6-sol")
    for size in (1, 5):
        with pytest.raises(ValueError, match="2 to 4"):
            service.submit_refinement("n0", "alice", children(*(f"k{i}" for i in range(size))), "by trivial")
    for specs in ([], children(*(f"k{i}" for i in range(9)))):
        with pytest.raises(ValueError, match="1 to 8"):
            service.replan_node("root", child_specs=specs, glue_proof="by trivial")
    for args in (dict(proof_body="by sorry"), dict(proof_body="by trivial", child_specs=children("k"))):
        with pytest.raises(ValueError):
            service.replan_node("root", **args)
    assert service.renew_lease("n0", "alice")["budget"]["token_budget"] == 100
    with pytest.raises(ValueError, match="4096"):
        service.set_node_guidance("n0", "数" * 1366)
    service.force_release_node("n0")
    assert service.db.conn.execute("SELECT token_budget FROM nodes WHERE node_id='n0'").fetchone()[0] is None


def test_replan_respects_inflight_submission(service, monkeypatch):
    service.create_task(**TASK)
    service.claim_node("root", "worker", token_budget=10, model_id="gpt-5.4")
    started, finish = threading.Event(), threading.Event()
    original = service.verifier.verify

    def delayed(source, *args, **kwargs):
        if "True.intro" in source:
            started.set()
            assert finish.wait(5)
        return original(source, *args, **kwargs)

    monkeypatch.setattr(service.verifier, "verify", delayed)
    with ThreadPoolExecutor() as pool:
        late = pool.submit(service.submit_proof, "root", "worker", "by exact True.intro")
        try:
            assert started.wait(5)
            with pytest.raises(ValueError, match="active lease"):
                service.replan_node("root", proof_body="by trivial")
        finally:
            finish.set()
        assert late.result()["ok"]
    credit = service.get_task_credits("toy")["contributors"]
    assert len(credit) == 1 and credit[0]["contributor"] == "worker"
    assert service.db.conn.execute("SELECT token_budget FROM nodes").fetchone()[0] is None
