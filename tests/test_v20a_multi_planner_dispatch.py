"""Multi-planner authorization, host ranking and concurrent lease acquisition."""

import json
import secrets
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from urllib.error import HTTPError

import pytest

from suite_helpers import case_context, mock_service

from test_v28_p0_security_2_4 import peer_value

from proofmesh import __version__, cli
from proofmesh.dashboard import PAGE
from proofmesh.db import ProofMeshDB
from proofmesh.demo_task import MODULE
from proofmesh.rpc import tools_fingerprint
from proofmesh.service import ProofMeshService
from proofmesh.verifier import Verifier
from test_mcp_and_merger import http, rpc
from test_v02_ops import children, team_server
from test_v03_planner_and_flex import call, success


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.delenv("PROOFMESH_L2_IMAGE", raising=False)
    with closing(ProofMeshDB(tmp_path / "board.db")) as db:
        yield ProofMeshService(db, Verifier("mock"))


def task(name, count=0, **policy):
    args = dict(task_id=name, root_node_id=name + "Root", module_name=MODULE, frozen_statement="True", **policy)
    if count:
        args.update(child_specs=children(*(name + str(i) for i in range(count))), glue_proof="by exact " + name + "0")
    return args


def roster(**roles):
    keys = {member: "pm_" + secrets.token_urlsafe() for member in roles}
    return keys, {keys[m]: {"member_id": m, "role": r} for m, r in roles.items()}


@pytest.mark.parametrize("transport", ["rest", "mcp"])
def test_isolation_and_delegation(service, transport):
    keys, tokens = roster(alice="planner", bob="planner", lead="admin", peer="prover")
    keys["local"] = "pm_" + secrets.token_urlsafe()
    service.create_task(**task("legacy"))
    with team_server(service, tokens, token=keys["local"]) as base:
        def invoke(member, name, **args):
            if transport == "mcp":
                result = call(base, keys[member], name, **args)
                if "error" in result:
                    assert result["error"]["code"] == -32003
                    raise PermissionError(result["error"]["message"])
                assert not result["result"]["isError"], result
                return json.loads(result["result"]["content"][0]["text"])
            path = "/api/tasks"
            if name == "update_task_policy":
                path += "/" + args.pop("task_id") + "/policy"
            elif name != "create_task":
                action = {"set_node_guidance": "guidance", "replan_node": "replan", "force_release_node": "release"}[name]
                node = args.pop("node_id")
                path += "/" + node.removesuffix("Root") + "/nodes/" + node + "/" + action
            try:
                return json.loads(http(base, path, args, keys[member])[1])
            except HTTPError as exc:
                assert exc.code == 403
                raise PermissionError(json.load(exc)["error"]) from exc

        for member in ("alice", "bob"):
            created = invoke(member, "create_task", **task(member))
            assert created["owner_planner"] == member
        with pytest.raises(PermissionError, match="task belongs to another planner"):
            invoke("bob", "create_task", **task("fake", owner_planner="alice"))
        operations = (("set_node_guidance", dict(node_id="aliceRoot", guidance="Use True.intro")),
                      ("force_release_node", dict(node_id="aliceRoot")), ("replan_node", dict(node_id="aliceRoot")),
                      ("update_task_policy", dict(task_id="alice", priority=42)))
        success(base, keys["bob"], "claim_node", agent_id="bob", node_id="aliceRoot", model_id="gpt-5.4")
        for tool, args in operations:
            with pytest.raises(PermissionError, match="task belongs to another planner"):
                invoke("bob", tool, **args)
        assert success(base, keys["bob"], "get_task_overview", task_id="alice")["nodes"][0]["claimed_by"] == "bob"
        invoke("alice", "update_task_policy", task_id="alice", co_planners=["bob"])
        for tool, args in operations:
            invoke("bob", tool, **args)
        for change in (dict(owner_planner="bob"), dict(owner_planner=None), dict(co_planners=[])):
            with pytest.raises(PermissionError):
                invoke("bob", "update_task_policy", task_id="alice", **change)
        for admin in ("lead", "local"):
            for name in ("alice", "bob"):
                assert invoke(admin, "update_task_policy", task_id=name, tags=["demo"])["tags"] == ["demo"]
        invoke("bob", "replan_node", node_id="legacyRoot")
        assert invoke("bob", "update_task_policy", task_id="legacy", dispatch_enabled=False)["owner_planner"] is None
        invoke("lead", "update_task_policy", task_id="legacy", owner_planner="alice")
        with pytest.raises(PermissionError):
            invoke("bob", "replan_node", node_id="legacyRoot")
        assert invoke("alice", "update_task_policy", task_id="legacy", owner_planner=None)["owner_planner"] is None
        with pytest.raises(PermissionError):
            invoke("peer", "update_task_policy", task_id="legacy", priority=1)
        assert json.loads(http(base, "/api/health", token=keys["local"])[1]) == {
            "ok": True, "backend": "mock", "verifier_mode": "local", "role": "planner", "roles": ["planner"],
            "l1_sandbox": "none", "unsafe_host_l1": False, "member_id": None, "version": __version__, "tools_fingerprint": tools_fingerprint("planner")}
        for member, expected in (("peer", 18), ("alice", 33), ("lead", 33)):
            assert len(json.loads(http(base, "/mcp", rpc("tools/list"), keys[member])[1])["result"]["tools"]) == expected


def test_revoked_planner_rechecked_after_compilation(service, monkeypatch):
    keys, tokens = roster(alice="planner", bob="planner")
    service.create_task(**task("a", owner_planner="alice", co_planners=["bob"]))
    with team_server(service, tokens) as base:
        verify = service.verifier.verify

        def revoke(*args, **kwargs):
            success(base, keys["alice"], "update_task_policy", task_id="a", co_planners=[])
            return verify(*args, **kwargs)

        monkeypatch.setattr(service.verifier, "verify", revoke)
        denied = call(base, keys["bob"], "replan_node", node_id="aRoot", proof_body="by trivial")
        assert denied["error"]["code"] == -32003
        node = service.get_task_overview("a")["nodes"][0]
        assert (node["version"], node["status"]) == (1, "OPEN")


def test_policy_validation(service):
    service.create_task(**task("a"))
    for policy in [
        {"priority": True}, {"priority": 0}, {"priority": 101}, {"priority": 1.0}, {"tags": "x"},
        {"tags": [""]}, {"tags": ["é"]}, {"tags": ["_bad"]}, {"tags": ["x" * 33]},
        {"tags": [str(i) for i in range(17)]}, {"owner_planner": "a:b"}, {"owner_planner": "朱" * 27},
        {"co_planners": [" "]}, {"co_planners": ["a:b"]}, {"co_planners": [str(i) for i in range(33)]},
        {"dispatch_enabled": "false"}, {"dispatch_enabled": 1},
    ]:
        with case_context(policy=policy):
            with pytest.raises(ValueError):
                service.create_task(**task("bad", **policy))
            with pytest.raises(ValueError):
                service.update_task_policy("a", **policy)


@pytest.mark.parametrize("configured_cap, cap", [(None, 80), ("60", 60)])
def test_invited_planner_priority_cap_applies_to_create_and_update(service, monkeypatch, configured_cap, cap):
    if configured_cap is None:
        monkeypatch.delenv("PROOFMESH_PLANNER_PRIORITY_CAP", raising=False)
    else:
        monkeypatch.setenv("PROOFMESH_PLANNER_PRIORITY_CAP", configured_cap)
    limited = ProofMeshService(service.db, Verifier("mock"))
    keys, tokens = roster(alice="planner", lead="admin")
    with team_server(limited, tokens) as base:
        denied = call(base, keys["alice"], "create_task", **task("too_high", priority=cap + 1))
        assert denied["error"]["code"] == -32003
        created = success(base, keys["alice"], "create_task", **task("allowed", priority=cap))
        assert created["priority"] == cap
        denied = call(base, keys["alice"], "update_task_policy", task_id="allowed", priority=cap + 1)
        assert denied["error"]["code"] == -32003
        assert limited.update_task_policy("allowed")["priority"] == cap
        assert success(base, keys["lead"], "update_task_policy", task_id="allowed", priority=100)["priority"] == 100
        assert success(base, keys["lead"], "create_task", **task("admin", priority=100))["priority"] == 100


def test_planner_priority_cap_rejects_invalid_configuration(service, monkeypatch):
    monkeypatch.setenv("PROOFMESH_PLANNER_PRIORITY_CAP", "101")
    with pytest.raises(ValueError, match="PROOFMESH_PLANNER_PRIORITY_CAP"):
        ProofMeshService(service.db, Verifier("mock"))


def test_weighted_fair_share(tmp_path, monkeypatch):
    monkeypatch.delenv("PROOFMESH_L2_IMAGE", raising=False)
    for weighted in [False, True]:
        with mock_service(tmp_path / f"fair-{weighted}.db") as service:
            service.create_task(**task("a", 3, owner_planner="alice"))
            service.create_task(**task("b", 8 if weighted else 2, priority=30 if weighted else 10, owner_planner="bob"))
            assigned = []
            for i in range(8 if weighted else 3):
                first = service.get_dispatch_queue(model_id="gpt-5.4")["queue"][0]
                claim = service.claim_next_node("worker" + str(i), model_id="gpt-5.4")
                assert claim["node_id"] == first["node_id"]
                assigned.append(claim["task_id"])
                reason = claim["dispatch_reason"]
                assert all(reason[k] == first[k] for k in reason)
            if weighted:
                assert Counter(assigned) == {"a": 2, "b": 6}
            else:
                assert assigned == ["a", "b", "a"]
                assert [(t["open_nodes"], t["leased_nodes"], t["total_leaves"], t["verified_leaves"])
                        for t in service.list_tasks()] == [(1, 2, 3, 0), (1, 1, 2, 0)]


def test_dependencies_and_warm_handoff(service):
    specs = children("cold", "dep", "blocked")
    specs[-1]["depends_on"] = ["dep"]
    service.create_task(**task("a"), child_specs=specs, glue_proof="by exact cold")
    assert [n["node_id"] for n in service.get_dispatch_queue(model_id="gpt-5.4")["queue"]] == ["dep", "cold", "blocked"]
    claim = service.claim_next_node("one", model_id="gpt-5.4")
    assert claim["node_id"] == "dep" and claim["dispatch_reason"]["unblock_count"] == 1
    assert not service.get_dispatch_queue(model_id="gpt-5.4")["queue"][-1]["deps_ready"]
    assert service.submit_proof("dep", "one", "by trivial")["ok"]
    service.claim_node("blocked", "two", model_id="gpt-5.4")
    service.save_checkpoint("blocked", "two", "by trivial", release=True)
    service.set_node_guidance("blocked", "finish")
    claim = service.claim_next_node("three", token_budget=120, model_id="gpt-5.4")
    assert claim["node_id"] == "blocked" and claim["dispatch_reason"]["deps_ready"]
    assert claim["dispatch_reason"]["has_checkpoint"] and peer_value(claim["draft_checkpoint"]["partial_code"]) == "by trivial"
    assert claim["budget"]["token_budget"] == 120 and claim["planner_guidance"] == "finish"


def test_family_diversity_and_version(service, monkeypatch):
    now = 1000
    monkeypatch.setattr("proofmesh.service.time.time", lambda: now)
    service.create_task(**task("a", 2))
    service.claim_node("a1", "one", model_id="gpt-5.4")
    service.report_failure("a1", "one", "STATEMENT_FALSE", "case split")
    assert service.claim_next_node("two", model_id="gpt-5.4")["node_id"] == "a0"
    service.force_release_node("a0")
    fresh = service.claim_next_node("three", model_id="claude-opus-4-8")
    assert (fresh["node_id"], fresh["dispatch_reason"]["diversity_rank"]) == ("a1", 2)
    assert fresh["negative_cache"] and fresh["model_family"] == "claude"
    service.force_release_node("a1")
    # Reproduce a migrated cache after eviction of the original false vote.
    with service.db.transaction() as conn:
        conn.execute("DELETE FROM negative_cache WHERE node_id='a1'")
    assert service.get_dispatch_queue("GPT", model_id="gpt-5.4")["queue"][-1]["diversity_rank"] == 0
    claim = service.claim_next_node("fresh", model_family="fresh", model_id="gpt-5.4")
    assert claim["node_id"] == "a1"
    now = claim["lease_expires_at"] + 1
    assert service.claim_next_node("next", model_family="fresh", model_id="gpt-5.4")["node_id"] == "a1"
    with service.db.transaction(write=False) as conn:
        assert conn.execute("SELECT outcome FROM contribution_sessions WHERE agent_id='fresh'").fetchone()[0] == "EXPIRED_INITIAL_INACTIVITY"
    service.report_failure("a1", "next", "LOCAL_STUCK", "another approach")
    assert service.claim_node("a1", "three", model_id="claude-opus-4-8")["negative_cache"]
    service.force_release_node("a1")
    service.replan_node("a1")
    assert [n["diversity_rank"] for n in service.get_dispatch_queue("claude", model_id="gpt-5.4")["queue"]] == [1, 1]


def test_filters_and_empty_pools(service):
    service.create_task(**task("a", priority=100, tags=["MATHLIB", "mathlib", "z-1"]))
    service.create_task(**task("b", tags=["mathlib"]))
    service.create_task(**task("c", dispatch_enabled=False, tags=["z-1"]))
    service.create_task(**task("other"))
    with service.db.transaction() as conn:
        conn.execute("UPDATE tasks SET backend='lean' WHERE task_id='other'")
    queue = service.get_dispatch_queue(required_tags=["MathLib"], limit=1, model_id="gpt-5.4")
    assert [t["task_id"] for t in queue["active_tasks"]] == ["a", "b"]
    assert [n["tags"] for n in queue["queue"]] == [["mathlib", "z-1"]]
    empty = dict(dispatched=False, node_id=None, reason="no claimable open nodes")
    for args in (dict(task_ids=[]), dict(task_ids=["c", "other"]), dict(exclude_task_ids=["a", "b"]),
                 dict(required_tags=["z-1", "absent"])):
        assert service.claim_next_node("p", **args) == empty
    claimed = service.claim_next_node("p", preferred_task_id="b", required_tags=["MaThLiB"], model_id="gpt-5.4")
    assert claimed["task_id"] == "b" and claimed["dispatch_reason"]["preferred_match"]
    assert service.claim_next_node("q", task_ids=["a"], exclude_task_ids=["b"], model_id="gpt-5.4")["task_id"] == "a"
    assert service.claim_next_node("r", model_id="gpt-5.4") == empty
    assert service.claim_node("cRoot", "r", model_id="gpt-5.4")["node_id"] == "cRoot"
    for invalid in ({"task_ids": "a"}, {"preferred_task_id": "/"}, {"exclude_task_ids": [True]},
                    {"required_tags": ["bad tag"]}, {"model_family": ""}, {"token_budget": False}):
        with pytest.raises(ValueError):
            service.claim_next_node("p", **invalid)


def test_concurrent_dispatch_and_merge(service, tmp_path):
    keys, tokens = roster(alice="planner", bob="planner", peer="prover", teammate="prover")
    # Two independent hosts share the database, so correctness also needs SQLite's writer lock.
    with closing(ProofMeshDB(tmp_path / "board.db")) as db, team_server(service, tokens) as left, \
            team_server(ProofMeshService(db, Verifier("mock")), tokens) as right:
        for member, base in (("alice", left), ("bob", right)):
            success(base, keys[member], "create_task", **task(member, 4))
        gate = threading.Barrier(8)

        def worker(index):
            base = (left, right)[index % 2]
            member = "peer" if index < 4 else "teammate"
            agent = member + ":" + str(index)
            gate.wait(timeout=10)
            n = success(base, keys[member], "claim_next_node", agent_id=agent, model_id="gpt-5.4")
            assert success(base, keys[member], "submit_proof", node_id=n["node_id"], agent_id=agent,
                           proof_body="by trivial")["ok"]
            return n["node_id"]

        with ThreadPoolExecutor(8) as pool:
            assert len(set(pool.map(worker, range(8)))) == 8
        assert call(left, keys["peer"], "claim_next_node", agent_id="alice", model_id="gpt-5.4")["error"]["code"] == -32003
    assert [(t["status"], t["verified_leaves"]) for t in service.list_tasks()] == [("MERGED", 4)] * 2
    with service.db.transaction(write=False) as conn:
        assert conn.execute("SELECT COUNT(*) FROM contribution_sessions WHERE outcome='VERIFIED'").fetchone()[0] == 8


def test_cli_api_and_console(service, tmp_path, capsys):
    path = tmp_path / "members.json"
    assert cli.main(["init-tokens", "--planner", "alice,bob", "--provers", "p1,p2", "--admins", "lead",
                     "--out", str(path)]) == 0
    tokens = json.loads(path.read_text())
    assert {v["member_id"]: v["role"] for v in tokens.values()} == {
        "alice": "planner", "bob": "planner", "p1": "prover", "p2": "prover", "lead": "admin"}
    capsys.readouterr()
    key = next(k for k, v in tokens.items() if v["role"] == "prover")
    service.create_task(**task("queue", owner_planner="alice", tags=["Mathlib"]))
    with team_server(service, tokens) as base:
        with pytest.raises(HTTPError) as exc:
            http(base, "/api/dispatch/queue")
        assert exc.value.code == 401
        view = json.loads(http(base, "/api/dispatch/queue?model_id=gpt-5.4&required_tags=Mathlib&limit=1", token=key)[1])
        assert view["queue"][0]["owner_planner"] == "alice"
        for source in (["--db", str(tmp_path / "board.db")], ["--url", base, "--token", key]):
            assert cli.main(["dispatch-queue", *source, "--model-id", "gpt-5.4", "--json"]) == 0
            assert json.loads(capsys.readouterr().out) == view
            assert cli.main(["status", *source]) == 0
            listing = capsys.readouterr().out
            assert all(field in listing for field in ("owner=alice", "priority=10", "open=1", "leased=0"))
    for expected in ("'/api/dispatch/queue'", "task.co_planners.includes(health.member_id)", "if (canManage)",
                     "task.dispatch_enabled", "task.owner_planner", "调整优先级", "暂停派发"):
        assert expected in PAGE
