"""Alternative research routes, delegation isolation, and atomic adoption."""

import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from urllib.error import HTTPError

import pytest

from proofmesh.service import authenticated_as
from suite_helpers import mock_service
from test_mcp_and_merger import http, rpc
from test_skeleton import real_service
from test_v02_ops import team_server
from test_v03_planner_and_flex import call, success
from test_v20a_multi_planner_dispatch import roster, task
from test_v23_invites_and_hot_tokens import redeem, request


def setup_task(service, name="toy", **options):
    with authenticated_as("planner", "lead"):
        service.create_task(**task(name))
    with authenticated_as("admin", "admin"):
        service.update_task_policy(name, exploration_enabled=True, **options)


def orders(service, directions, **options):
    with authenticated_as("planner", "lead"):
        return service.delegate_exploration("toy", "toyRoot", "lead:main", directions, **options)["work_ids"]


def claim(service, worker, work_id, **options):
    with authenticated_as("prover", worker):
        return service.claim_exploration(work_id, worker + ":agent", **options)


def candidate(service, worker, work_id, child):
    lease = claim(service, worker, work_id)
    with authenticated_as("prover", worker):
        result = service.submit_exploration_candidate(
            work_id,
            worker + ":agent",
            lease["epoch"],
            "try this",
            [{"node_id": child, "statement": "True"}],
            "by exact " + child,
        )
    return result["candidate_id"]


def test_new_task_exploration_default(tmp_path):
    from proofmesh.service import ProofMeshService

    keys, tokens = roster(lead="planner", operator="admin", peer="prover")
    with mock_service(tmp_path / "default.db") as initial:
        initial.create_task(**task("existing"))
        svc = ProofMeshService(initial.db, initial.verifier, exploration_by_default=True)
        with team_server(svc, tokens) as base:
            assert not svc.get_task_overview("existing")["exploration"]["enabled"]
            for member in ("lead", "operator"):
                created = success(base, keys[member], "create_task", **task(member))
                assert created["owner_planner"] == member and created["exploration"]["enabled"]
            ids = success(base, keys["lead"], "delegate_exploration", task_id="lead", node_id="leadRoot",
                          agent_id="lead", directions=["Try induction"])["work_ids"]
            assert success(base, keys["peer"], "claim_exploration", work_id=ids[0], agent_id="peer")["epoch"] == 1
            success(base, keys["operator"], "update_task_policy", task_id="lead", exploration_enabled=False)
            assert not svc.get_task_overview("lead")["exploration"]["enabled"]
            assert not svc.create_task(**task("ownerless"))["exploration"]["enabled"]


def test_researcher_pie_counts_distinct_active_operators(tmp_path):
    from proofmesh.db import touch_presence

    with mock_service(tmp_path / "live.db") as svc:
        setup_task(svc)
        first, second, third = orders(svc, ["Try parity", "Try bounds", "Try induction"])
        claim(svc, "peer", first)
        claim(svc, "peer", second)
        claim(svc, "other", third)
        with svc.db.transaction() as conn:
            touch_presence(conn, "peer", role="planner", roles=["planner", "prover"])
        online = svc.get_cluster_live(public=True)["online"]
        assert online["role_counts"]["researcher"] == 2
        assert sum(online["role_counts"].values()) == online["total_nodes"]
        with svc.db.transaction() as conn:
            conn.execute("UPDATE explorations SET expires_at=0 WHERE operator='peer'")
        counts = svc.get_cluster_live()["online"]["role_counts"]
        assert counts["researcher"] == 1 and counts["planner"] >= 1
        with authenticated_as("admin", "admin"):
            svc.update_task_policy("toy", exploration_enabled=False)
        assert svc.get_cluster_live()["online"]["role_counts"]["researcher"] == 0


def test_existing_database_and_admin_switch(tmp_path):
    path = tmp_path / "pre-existing.db"
    with mock_service(path) as svc, authenticated_as("planner", "lead"):
        svc.create_task(**task("toy"))
        assert not svc.exploration_available()
        with pytest.raises(PermissionError):
            svc.update_task_policy("toy", exploration_enabled=True)
    # Fixture models the state of an installed database before the additive migration.
    with closing(sqlite3.connect(path)) as conn:
        for name in (
            "exploration_events",
            "exploration_decisions",
            "exploration_grants",
            "explorations",
            "exploration_settings",
        ):
            conn.execute(f"DROP TABLE {name}")
        conn.commit()
    with mock_service(path) as svc:
        assert not svc.get_task_overview("toy")["exploration"]["enabled"]
        with authenticated_as("admin", "admin"):
            svc.update_task_policy("toy", exploration_enabled=True)
        with authenticated_as("planner", "lead"), pytest.raises(ValueError):
            svc.update_task_policy("toy", owner_planner=None)
        assert svc.get_task_overview("toy")["owner_planner"] == "lead"


def test_authenticated_join_citations_decisions_and_last_handoff(tmp_path):
    keys, tokens = roster(lead="planner", admin="admin", alice="prover", bob="prover")
    with mock_service(tmp_path / "http.db") as svc, team_server(svc, tokens) as base:
        success(base, keys["lead"], "create_task", **task("toy"))

        def names(token):
            return {
                t["name"] for t in json.loads(http(base, "/mcp", rpc("tools/list"), token)[1])["result"]["tools"]
            }

        original = names(keys["alice"])
        success(base, keys["admin"], "update_task_policy", task_id="toy", exploration_enabled=True)
        assert "claim_exploration" in names(keys["alice"]) - original
        ids = success(
            base,
            keys["lead"],
            "delegate_exploration",
            task_id="toy",
            node_id="toyRoot",
            agent_id="lead:main",
            directions=["A", "B", "C"],
        )["work_ids"]

        def take(who, wid):
            return success(base, keys[who], "claim_exploration", work_id=wid, agent_id=who + ":agent")

        a, b = take("alice", ids[0]), take("bob", ids[1])
        scoped = a["delegation_token"]
        assert "claim_node" not in names(scoped)
        with pytest.raises(HTTPError) as denied:
            http(base, "/api/tasks", token=scoped)
        assert denied.value.code == 403
        assert call(base, scoped, "list_exploration", work_id=ids[1])["error"]["code"] == -32003
        assert (
            call(
                base,
                scoped,
                "guide_exploration_node",
                work_id=ids[0],
                agent_id="alice:agent",
                epoch=a["epoch"],
                node_id="toyRoot",
                version=1,
                guidance="outside grant",
            )["error"]["code"]
            == -32003
        )

        def post(wid, agent, epoch, token, content, **args):
            return success(
                base,
                token,
                "publish_exploration",
                work_id=wid,
                agent_id=agent,
                epoch=epoch,
                content=content,
                **args,
            )

        first = post(
            ids[0],
            "alice:agent",
            a["epoch"],
            scoped,
            "only logarithmic saving",
            target_work=ids[1],
            category="observation",
            obstacle="shared estimate",
        )
        inbox = success(base, b["delegation_token"], "list_exploration", work_id=ids[1])
        assert any(e["event_id"] == first["event_id"] for e in inbox["events"])
        second = post(
            ids[1],
            "bob:agent",
            b["epoch"],
            b["delegation_token"],
            "confirmed gap",
            category="blocked",
            source_event=first["event_id"],
            obstacle="shared estimate",
        )
        assert second["decision_id"] == first["decision_id"]
        decisions = success(base, keys["lead"], "list_exploration", task_id="toy", decisions_only=True)[
            "decisions"
        ]
        assert len(decisions) == 1 and decisions[0]["reports"] == 2
        assert not success(
            base, keys["lead"], "list_exploration", task_id="toy", decisions_only=True, since_id=first["event_id"]
        )["decisions"]
        success(
            base,
            keys["lead"],
            "resolve_exploration",
            decision_id=first["decision_id"],
            agent_id="lead:main",
            resolution="continue with C",
        )
        success(base, keys["admin"], "update_task_policy", task_id="toy", exploration_enabled=False)
        assert names(keys["alice"]) == original
        assert names(scoped) == {"list_exploration", "publish_exploration"}
        assert call(base, scoped, "renew_exploration", agent_id="alice:agent", work_id=ids[0], epoch=1)["error"]
        post(ids[0], "alice:agent", 1, scoped, "retained for the next shift", category="handoff")
        assert call(
            base,
            scoped,
            "publish_exploration",
            work_id=ids[0],
            agent_id="alice:agent",
            epoch=1,
            content="duplicate",
            category="handoff",
        )["error"]
        assert len(svc.get_task_overview("toy")["nodes"]) == 1


def test_takeover_limits_and_non_promotable_mock(tmp_path):
    with mock_service(tmp_path / "lease.db") as svc:
        setup_task(svc, exploration_active_limit=2, exploration_draft_limit=1)
        a, b, c = orders(svc, ["A", "B", "C"])
        claim(svc, "alice", a, token_budget=100)
        claim(svc, "alice", b)
        with pytest.raises(ValueError, match="operator"):
            claim(svc, "alice", c)
        with pytest.raises(ValueError, match="task"):
            claim(svc, "bob", c)
        with svc.db.transaction() as conn:
            conn.execute("UPDATE explorations SET expires_at=0 WHERE work_id=?", (a,))
        assert claim(svc, "bob", a)["epoch"] == 2
        with authenticated_as("prover", "alice"):
            svc.publish_exploration(a, "alice:agent", 1, "handoff to Bob", category="handoff")
            with pytest.raises(PermissionError):
                svc.renew_exploration(a, "alice:agent", 1)
        with authenticated_as("prover", "bob"):
            result = svc.check_exploration(a, "bob:agent", 2, "by trivial", strict=True)
            assert result["ok"] and not result["lean_verified"]
            with pytest.raises(ValueError, match="budget"):
                svc.check_exploration(a, "bob:agent", 2, "by trivial")
            with pytest.raises(ValueError):
                svc.publish_exploration(a, "bob:agent", 2, "peer assertion", category="lean_verified")


def test_concurrent_lean_adoption(real_service):
    svc = real_service
    setup_task(svc)
    a, b = orders(svc, ["A", "B"])
    ca, cb = candidate(svc, "alice", a, "childA"), candidate(svc, "bob", b, "childB")
    gate = threading.Barrier(2)

    def adopt(wid, cid):
        gate.wait(timeout=5)
        with authenticated_as("planner", "lead"):
            try:
                return svc.apply_exploration_candidate(wid, "lead:main", cid)
            except ValueError as error:
                if str(error) not in {"exploration disabled or target changed", "no current candidate",
                                      "candidate target or ancestor version changed",
                                      "toyRoot has an active lease or replan reservation"}:
                    raise
                return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(adopt, (a, b), (ca, cb)))
    assert sum(bool(o) for o in outcomes) == 1, outcomes
    tree = svc.get_task_overview("toy")
    assert len(tree["nodes"]) == 2
    leaf = tree["nodes"][1]["node_id"]
    svc.claim_node(leaf, "prover", model_id="gpt-5.4")
    svc.submit_proof(leaf, "prover", "by trivial")
    assert svc.get_task_overview("toy")["status"] == "MERGED"
    with authenticated_as("planner", "lead"):
        result = svc.list_exploration("toy")
        assert {w["status"] for w in result["orders"]} == {"ADOPTED", "SUPERSEDED"}
        assert {e["operator"] for e in result["events"] if e["kind"] == "candidate"} == {"alice", "bob"}


def test_adopting_descendant_supersedes_only_current_competing_candidates(real_service):
    svc = real_service
    with authenticated_as("planner", "lead"):
        svc.create_task(**task("toy", 2))
    with authenticated_as("admin", "admin"):
        svc.update_task_policy("toy", exploration_enabled=True)
    winner, rival, sibling, returned = orders(svc, ["First", "Alternative", "Independent", "Retry"])
    candidates = {}
    for wid, target in [(winner, "toy0"), (rival, "toy0"), (sibling, "toy1"), (returned, "toy0")]:
        lease = claim(svc, "alice", wid)
        child = f"child{wid}"
        with authenticated_as("prover", "alice"):
            candidates[wid] = svc.submit_exploration_candidate(
                wid, "alice:agent", lease["epoch"], "Split leaf", [{"node_id": child, "statement": "True"}],
                "by exact " + child, target_node_id=target)["candidate_id"]
    with authenticated_as("planner", "lead"):
        svc.review_exploration_candidate(returned, "lead:main", candidates[returned], "return", "Try another leaf")
        svc.apply_exploration_candidate(winner, "lead:main", candidates[winner])
        board = svc.list_exploration("toy")
        assert {w["work_id"]: w["status"] for w in board["orders"]} == {
            winner: "ADOPTED", rival: "SUPERSEDED", sibling: "CANDIDATE", returned: "OPEN",
        }
        with pytest.raises(ValueError, match="no current candidate"):
            svc.apply_exploration_candidate(rival, "lead:main", candidates[rival])
        svc.apply_exploration_candidate(sibling, "lead:main", candidates[sibling])


def test_shutdown_during_delegated_compile(real_service, monkeypatch):
    svc = real_service
    setup_task(svc)
    svc.redeem_invite(svc.create_invite()["code"], "alice")
    (a,) = orders(svc, ["A"], assigned_to="alice", allow_apply=True)
    with pytest.raises(PermissionError):
        claim(svc, "bob", a)
    ca = candidate(svc, "alice", a, "childA")
    original = svc.verifier.verify

    def pause(*args, **kw):
        result = original(*args, **kw)
        assert result.ok, result.errors
        with authenticated_as("admin", "admin"):
            svc.update_task_policy("toy", exploration_enabled=False)
        return result

    monkeypatch.setattr(svc.verifier, "verify", pause)
    with authenticated_as("prover", "alice"), pytest.raises(ValueError, match="disabled"):
        svc.apply_exploration_candidate(a, "alice:agent", ca, epoch=1)
    assert len(svc.get_task_overview("toy")["nodes"]) == 1


def test_owner_confirmation_and_formal_lease_survives_shutdown(tmp_path):
    with mock_service(tmp_path / "legacy.db") as svc:
        svc.create_task(**task("toy"))
        with authenticated_as("admin", "operator"):
            with pytest.raises(ValueError, match="owner"):
                svc.update_task_policy("toy", exploration_enabled=True)
        keys, tokens = roster(lead="planner", operator="admin", alice="prover")
        with team_server(svc, tokens) as base:
            denied = call(base, keys["operator"], "update_task_policy", task_id="toy",
                          owner_planner="alice", exploration_enabled=True)
            assert denied["result"]["isError"]
            assert svc.get_task_overview("toy")["owner_planner"] is None
            success(
                base,
                keys["operator"],
                "update_task_policy",
                task_id="toy",
                owner_planner="lead",
                exploration_enabled=True,
            )
            (work_id,) = orders(svc, ["A"])
            hold = claim(svc, "alice", work_id)
            node = success(base, keys["alice"], "claim_node", node_id="toyRoot", agent_id="alice:formal", model_id="gpt-5.4")
            success(base, keys["operator"], "update_task_policy", task_id="toy", exploration_enabled=False)
            with authenticated_as("prover", "alice"), pytest.raises((PermissionError, ValueError)):
                svc.renew_exploration(work_id, "alice:agent", hold["epoch"])
            response = success(
                base,
                keys["alice"],
                "submit_proof",
                node_id="toyRoot",
                agent_id="alice:formal",
                proof_body="by trivial",
                lease_epoch=node["lease_epoch"],
                submission_id="after-shutdown",
            )
            assert response["ok"]
            assert svc.get_task_overview("toy")["status"] == "MERGED"


def test_pre_authorized_scope_and_version_on_independent_subtrees(tmp_path):
    with mock_service(tmp_path / "scope.db") as svc:
        with authenticated_as("planner", "lead"):
            svc.create_task(**task("toy", 2))
        with authenticated_as("admin", "operator"):
            svc.update_task_policy("toy", exploration_enabled=True)
        svc.redeem_invite(svc.create_invite()["code"], "alice")
        with authenticated_as("planner", "lead"):
            (wid,) = svc.delegate_exploration(
                "toy", "toy0", "lead:main", ["Check left"], assigned_to="alice", allow_apply=True
            )["work_ids"]
        hold = claim(svc, "alice", wid)
        with authenticated_as("prover", "alice"):
            for node, version, error in [("toy1", 1, PermissionError), ("toy0", 2, ValueError)]:
                with pytest.raises(error):
                    svc.guide_exploration_node(
                        wid, "alice:agent", hold["epoch"], node, version, guidance="Check sign"
                    )
            with pytest.raises(PermissionError):
                svc.submit_exploration_candidate(
                    wid,
                    "alice:agent",
                    hold["epoch"],
                    "wrong branch",
                    [{"node_id": "extra", "statement": "True"}],
                    "by exact extra",
                    target_node_id="toy1",
                )
            svc.guide_exploration_node(wid, "alice:agent", hold["epoch"], "toy0", 1, guidance="Check sign")
        nodes = {n["node_id"]: n for n in svc.get_task_overview("toy")["nodes"]}
        assert nodes["toy0"]["planner_guidance"] == "Check sign" and not nodes["toy1"]["planner_guidance"]


def test_real_receipt_and_bad_glue_preserve_target(real_service):
    svc = real_service
    setup_task(svc)
    wid, other = orders(svc, ["test", "review"])
    hold = claim(svc, "alice", wid)
    reviewer = claim(svc, "bob", other)
    with authenticated_as("prover", "alice"):
        receipt = svc.check_exploration(wid, "alice:agent", hold["epoch"], "by trivial", strict=True)
        assert receipt["lean_verified"] and receipt["ok"]
        forward = svc.publish_exploration(
            wid,
            "alice:agent",
            hold["epoch"],
            "Available for review",
            source_event=receipt["event_id"],
            target_work=other,
        )
        proposal = svc.submit_exploration_candidate(
            wid,
            "alice:agent",
            hold["epoch"],
            "bad glue",
            [{"node_id": "falseChild", "statement": "False"}],
            "by exact Nat.zero",
        )
    with authenticated_as("prover", "bob"):
        messages = svc.list_exploration(work_id=other)["events"]
        delivered = next(e for e in messages if e["event_id"] == forward["event_id"])
        assert delivered["kind"] == "conjecture" and delivered["source_event"] == receipt["event_id"]
        assert reviewer["version"] == 1
    with authenticated_as("planner", "lead"), pytest.raises(ValueError, match="Type mismatch"):
        svc.apply_exploration_candidate(wid, "lead:main", proposal["candidate_id"])
    (root,) = svc.get_task_overview("toy")["nodes"]
    assert (root["version"], root["status"]) == (1, "OPEN")


def test_join_as_prover_researcher_and_planner(tmp_path):
    keys, tokens = roster(lead="planner", owner="admin")
    with mock_service(tmp_path / "join.db") as svc, team_server(svc, tokens) as base:
        success(base, keys["lead"], "create_task", **task("toy"))
        invite = svc.create_invite(role="prover")
        status, member = redeem(base, invite["code"], "member")
        assert status == 201
        token = member["token"]
        assert "prover" in request(base, "/api/health", token=token)[1]["roles"]
        assert "claim_exploration" not in {
            t["name"] for t in request(base, "/mcp", rpc("tools/list"), token)[1]["result"]["tools"]
        }
        success(base, keys["owner"], "update_task_policy", task_id="toy", exploration_enabled=True)
        (work_id,) = success(
            base,
            keys["lead"],
            "delegate_exploration",
            task_id="toy",
            node_id="toyRoot",
            agent_id="lead:primary",
            directions=["check a small example"],
        )["work_ids"]
        board = success(base, token, "list_exploration", work_id=work_id)
        assert board["orders"][0]["delegated_by"] == "lead"
        assert board["orders"][0]["planner_agent"] == "lead:primary"
        assert (
            call(
                base,
                token,
                "delegate_exploration",
                task_id="toy",
                node_id="toyRoot",
                agent_id="member:session",
                directions=["x"],
            )["error"]["code"]
            == -32003
        )
        lease = success(base, token, "claim_exploration", work_id=work_id, agent_id="member:session")
        response = success(base, token, "claim_node", agent_id="member:formal", node_id="toyRoot", model_id="gpt-5.4")
        assert response["lease_epoch"] == 1
        scoped = lease["delegation_token"]
        for agent in ("member:other", "lead:primary"):
            denied = call(
                base,
                scoped,
                "publish_exploration",
                work_id=work_id,
                agent_id=agent,
                epoch=lease["epoch"],
                content="report",
            )
            assert denied["error"]["code"] == -32003
        scoped_args = dict(work_id=work_id, agent_id="member:session", epoch=lease["epoch"])
        success(base, scoped, "publish_exploration", **scoped_args, content="tested n=3", category="observation")
        svc.revoke_member_token(member["token_id"])
        for credential in (scoped, token):
            assert request(base, "/mcp", rpc("tools/list"), credential)[0] == 401


def test_offline_lead_deduplicated_dispatch_and_budget_receipts(tmp_path):
    with mock_service(tmp_path / "budget.db") as svc:
        setup_task(svc)
        wid, other = orders(svc, ["A", "B"], token_budget=200)
        assert orders(svc, ["A"], token_budget=200) == [wid]
        with authenticated_as("prover", "alice"):
            with pytest.raises(ValueError):
                svc.claim_exploration(wid, "alice:agent", token_budget=201)
            lease = svc.claim_exploration(wid, "alice:agent", token_budget=60)
            assert lease["token_budget"] == 60
            suc = svc.publish_exploration(
                wid, "alice:agent", lease["epoch"], "checked cases", target_work=other, tokens_used=40
            )
            with pytest.raises(ValueError):
                svc.publish_exploration(wid, "alice:agent", lease["epoch"], "excess", tokens_used=21)
            svc.publish_exploration(
                wid, "alice:agent", lease["epoch"], "next: prove bound", category="handoff", tokens_used=20
            )
        next_lease = claim(svc, "bob", wid)
        assert next_lease["epoch"] == lease["epoch"] + 1
        with authenticated_as("prover", "bob"):
            history = svc.list_exploration(work_id=wid)
            usage = {event["event_id"]: event.get("tokens_used") for event in history["events"]}
            assert usage[suc["event_id"]] == 40
            assert history["orders"][0]["tokens_used"] == 60
            assert history["orders"][0]["lease_tokens_used"] == 0
            assert any(
                event["kind"] == "handoff" and "prove bound" in event["content"] for event in history["events"]
            )


@pytest.mark.parametrize("adopter", ["authorized_researcher", "authorized_auto", "admin_console", "host_console", "planner_rest", "auto_policy"])
def test_formal_adoption_through_authenticated_entrypoint(real_service, adopter):
    svc = real_service
    keys, tokens = roster(lead="planner", owner="admin", worker="prover")
    import secrets
    host = secrets.token_urlsafe()
    with team_server(svc, tokens, token=host) as base:
        setup_task(svc)
        if adopter == "auto_policy":
            assert request(base, "/api/admin/settings", {"key": "exploration_approval",
                           "expected": "host", "value": "none"}, host)[0] == 200
        options = {"assigned_to": "worker", "allow_apply": True} if adopter.startswith("authorized_") else {}
        (wid,) = orders(svc, ["Split"], **options)
        lease = success(base, keys["worker"], "claim_exploration", work_id=wid, agent_id="worker:session")
        scoped = lease["delegation_token"]
        if adopter == "authorized_auto":
            assert request(base, "/api/admin/settings", {"key": "exploration_approval",
                           "expected": "host", "value": "none"}, host)[0] == 200
        args = dict(work_id=wid, agent_id="worker:session", epoch=lease["epoch"])
        proposal = success(
            base,
            scoped,
            "submit_exploration_candidate",
            **args,
            rationale="Use child",
            child_specs=[dict(node_id="child", statement="True")],
            glue_proof="by exact child",
        )
        cid = proposal["candidate_id"]
        if adopter == "auto_policy":
            assert proposal["adopted_candidate"] == cid
            assert ("toyRoot", 2) in {(n["node_id"], n["version"]) for n in svc.get_task_overview("toy")["nodes"]}
            return
        assert "adopted_candidate" not in proposal
        if adopter != "authorized_auto":
            denied = call(base, keys["lead"], "apply_exploration_candidate", work_id=wid,
                          agent_id="lead:main", candidate_id=cid)
            assert denied["error"]["code"] == -32003
        route = f"/api/admin/explorations/{wid}/candidates/{cid}/adopt"
        assert request(base, route, {}, token=keys["worker"])[0] == 403
        if adopter == "planner_rest":
            member_route = route.replace("/admin/", "/")
            assert request(base, member_route, {}, keys["lead"])[0] == 403
            assert request(base, "/api/admin/settings", {"key": "exploration_approval",
                           "expected": "host", "value": "planner"}, host)[0] == 200
            assert request(base, member_route, {}, keys["lead"])[0] == 200
        elif adopter.startswith("authorized_"):
            success(base, scoped, "apply_exploration_candidate", **args, candidate_id=cid)
        else:
            reviewer = host if adopter == "host_console" else keys["owner"]
            assert request(base, "/api/tasks/toy/explorations", token=reviewer)[0] == 200
            status, response = request(base, route, {}, token=reviewer)
            assert status == 200, response
        nodes = svc.get_task_overview("toy")["nodes"]
        assert {(n["node_id"], n["version"]) for n in nodes} == {("child", 1), ("toyRoot", 2)}


def test_parent_credential_revoked_while_glue_compiles(real_service, monkeypatch):
    svc = real_service
    keys, tokens = roster(owner="admin", lead="planner")
    with team_server(svc, tokens) as base:
        setup_task(svc)
        invite = svc.create_invite(role="prover")
        status, parent = redeem(base, invite["code"], "worker")
        assert status == 201
        (wid,) = orders(svc, ["Split"], assigned_to="worker", allow_apply=True)
        lease = success(base, parent["token"], "claim_exploration", work_id=wid, agent_id="worker:session")
        scoped = lease["delegation_token"]
        args = dict(work_id=wid, agent_id="worker:session", epoch=lease["epoch"])
        cid = success(
            base,
            scoped,
            "submit_exploration_candidate",
            **args,
            rationale="Split",
            glue_proof="by exact child",
            child_specs=[dict(node_id="child", statement="True")],
        )["candidate_id"]
        verify = svc.verifier.verify

        def revoke_after_lean(*args, **kwargs):
            result = verify(*args, **kwargs)
            assert result.ok and result.compiler_checked
            svc.revoke_member_token(parent["token_id"])
            return result

        monkeypatch.setattr(svc.verifier, "verify", revoke_after_lean)
        denied = call(base, scoped, "apply_exploration_candidate", **args, candidate_id=cid)
        assert denied["error"]["code"] == -32003
        assert request(base, "/mcp", rpc("tools/list"), scoped)[0] == 401
        (root,) = svc.get_task_overview("toy")["nodes"]
        assert (root["version"], root["status"]) == (1, "OPEN")


def test_guidance_grant_does_not_enable_routing_or_adoption(tmp_path):
    with mock_service(tmp_path / "actions.db") as svc:
        setup_task(svc)
        svc.redeem_invite(svc.create_invite()["code"], "alice")
        wid, second = orders(svc, ["Document this node", "Suggest a child"], assigned_to="alice", operations=["guide"])
        lease = claim(svc, "alice", wid)
        args = dict(work_id=wid, agent_id="alice:agent", epoch=lease["epoch"])
        with authenticated_as("prover", "alice"):
            svc.guide_exploration_node(**args, node_id="toyRoot", version=1, guidance="Check base case")
            with pytest.raises(PermissionError):
                svc.guide_exploration_node(**args, node_id="toyRoot", version=1, difficulty="hard")
            with svc.db.transaction() as conn:
                conn.execute("UPDATE explorations SET created_at=0 WHERE work_id=?", (wid,))
            with pytest.raises(PermissionError, match="expired"):
                svc.guide_exploration_node(**args, node_id="toyRoot", version=1, guidance="expired")
            second_lease = svc.claim_exploration(second, "alice:agent")
            args = dict(work_id=second, agent_id="alice:agent", epoch=second_lease["epoch"])
            proposal = svc.submit_exploration_candidate(
                **args,
                rationale="Propose a child",
                glue_proof="by exact child",
                child_specs=[dict(node_id="child", statement="True")],
            )
            with pytest.raises((PermissionError, ValueError)):
                svc.apply_exploration_candidate(**args, candidate_id=proposal["candidate_id"])
        (root,) = svc.get_task_overview("toy")["nodes"]
        assert (root["version"], root["planner_guidance"], root["difficulty"]) == (1, "Check base case", "normal")


def test_co_planner_delegation_and_owner_decisions(tmp_path):
    keys, tokens = roster(lead="planner", co="planner", worker="prover", operator="admin")
    with mock_service(tmp_path / "owner.db") as svc, team_server(svc, tokens) as base:
        success(base, keys["lead"], "create_task", **task("toy", co_planners=["co"]))
        success(base, keys["operator"], "update_task_policy", task_id="toy", exploration_enabled=True)
        delegate = dict(task_id="toy", node_id="toyRoot", agent_id="co:planner")
        (wid,) = success(base, keys["co"], "delegate_exploration", **delegate, directions=["Check estimate"])[
            "work_ids"
        ]
        denied = call(
            base,
            keys["co"],
            "delegate_exploration",
            **delegate,
            directions=["Direct adoption"],
            assigned_to="worker",
            operations=["adopt"],
        )
        assert denied["error"]["code"] == -32003
        held = success(base, keys["worker"], "claim_exploration", work_id=wid, agent_id="worker:session")
        decision = success(
            base,
            held["delegation_token"],
            "publish_exploration",
            work_id=wid,
            agent_id="worker:session",
            epoch=held["epoch"],
            content="Missing estimate",
            category="blocked",
            obstacle="missing estimate",
        )["decision_id"]
        inbox = success(base, keys["co"], "list_exploration", task_id="toy", decisions_only=True)
        assert inbox["decisions"][0]["decision_id"] == decision
        denied = call(
            base,
            keys["co"],
            "resolve_exploration",
            agent_id="co:planner",
            decision_id=decision,
            resolution="ignore estimate",
        )
        assert denied["error"]["code"] == -32003
        success(base, keys["operator"], "update_task_policy", task_id="toy", exploration_enabled=False)
        closed_inbox = success(base, keys["lead"], "list_exploration", task_id="toy", decisions_only=True)
        assert closed_inbox["decisions"][0]["decision_id"] == decision
        reply = success(
            base,
            keys["lead"],
            "resolve_exploration",
            decision_id=decision,
            agent_id="lead:main",
            resolution="Use alternate bound",
        )
        assert reply["resolved_by"] == "lead"


@pytest.mark.parametrize("category", ["blocked", "complete"])
@pytest.mark.parametrize("tokens_used, released_status", [(4, "OPEN"), (20, "BUDGET_EXHAUSTED")])
def test_report_preserves_lease_until_handoff(tmp_path, category, tokens_used, released_status):
    with mock_service(tmp_path / "report.db") as svc:
        setup_task(svc)
        wid, = orders(svc, ["Estimate"], token_budget=20)
        lease = claim(svc, "alice", wid)
        with authenticated_as("prover", "alice"):
            published = svc.publish_exploration(wid, "alice:agent", lease["epoch"], "Investigation result",
                                                category=category, tokens_used=tokens_used)
            timeline = svc.list_exploration(work_id=wid)
            order, = timeline["orders"]
            assert order["status"] == "LEASED"
            assert order["tokens_used"] == tokens_used
            assert any(e["event_id"] == published["event_id"] and e["kind"] == category
                       for e in timeline["events"])
            svc.publish_exploration(wid, "alice:agent", lease["epoch"], "Next steps", category="handoff")
            order, = svc.list_exploration(work_id=wid)["orders"]
            assert order["status"] == released_status
        if released_status == "OPEN":
            assert claim(svc, "bob", wid)["epoch"] == lease["epoch"] + 1


@pytest.mark.parametrize("elapsed", [299, 300])
def test_closed_order_final_handoff_deadline(tmp_path, monkeypatch, elapsed):
    now = 1000000
    monkeypatch.setattr("time.time", lambda: now)
    with mock_service(tmp_path / "closed.db", lease_ttl=1500) as svc:
        setup_task(svc)
        wid, = orders(svc, ["Estimate"])
        lease = claim(svc, "alice", wid)
        with authenticated_as("planner", "lead"):
            closed = svc.close_exploration(wid, "lead:main", "Direction resolved elsewhere")
            assert closed["status"] == "CLOSED"
        with authenticated_as("prover", "alice"):
            now += elapsed
            if elapsed < 300:
                svc.publish_exploration(wid, "alice:agent", lease["epoch"], "Final", category="handoff", tokens_used=12)
            else:
                with pytest.raises(PermissionError, match="handoff window expired"):
                    svc.publish_exploration(wid, "alice:agent", lease["epoch"], "Final", category="handoff", tokens_used=12)
            timeline = svc.list_exploration(work_id=wid)
            order, = timeline["orders"]
            assert order["status"] == "CLOSED"
            assert order["tokens_used"] == (12 if elapsed < 300 else 0)
            assert any(e["event_id"] == closed["event_id"] and e["kind"] == "closed" and e["operator"] == "lead"
                       for e in timeline["events"])


def test_close_exploration_rpc_requires_task_owner_or_admin(tmp_path):
    keys, tokens = roster(lead="planner", other="planner", operator="admin", alice="prover")
    with mock_service(tmp_path / "close-rpc.db") as svc, team_server(svc, tokens) as base:
        setup_task(svc)
        first, second = orders(svc, ["Try parity", "Try bounds"])
        lease = success(base, keys["alice"], "claim_exploration", work_id=first, agent_id="alice:agent")
        for member, key in (("other", keys["other"]), ("alice", keys["alice"]),
                            ("alice", lease["delegation_token"])):
            denied = call(base, key, "close_exploration", work_id=first, agent_id=member, reason="Stop")
            assert denied["error"]["code"] == -32003

        for work_id, member in ((first, "lead"), (second, "operator")):
            closed = success(base, keys[member], "close_exploration", work_id=work_id,
                             agent_id=member, reason="Direction resolved")
            assert closed["status"] == "CLOSED"
            rejected = call(base, keys["alice"], "claim_exploration", work_id=work_id, agent_id="alice:agent")
            assert rejected["result"]["isError"]


def test_checked_candidate_auto_adoption(real_service):
    svc = real_service
    setup_task(svc)
    wid, = orders(svc, ["split"])
    svc.exploration_approval = "none"
    cid = candidate(svc, "alice", wid, "childA")
    with svc.db.transaction(write=False) as conn:
        assert conn.execute("SELECT status FROM explorations WHERE work_id=?", (wid,)).fetchone()[0] == "ADOPTED"
        assert conn.execute("SELECT source_event FROM exploration_events WHERE work_id=? AND kind='adopted'",
                            (wid,)).fetchone()[0] == cid


def test_auto_adoption_returns_failed_candidate_for_revision(real_service):
    svc = real_service
    setup_task(svc)
    wid, = orders(svc, ["split"])
    epoch = claim(svc, "alice", wid)["epoch"]
    svc.exploration_approval = "none"
    with authenticated_as("prover", "alice"):
        args = dict(work_id=wid, epoch=epoch, agent_id="alice:agent", rationale="split",
                    child_specs=[{"node_id": "X", "statement": "True"}])
        failed = svc.submit_exploration_candidate(**args, glue_proof="by exact notInScope")
        assert failed["ok"] is False and "notInScope" in failed["adoption_error"]
        fixed = svc.submit_exploration_candidate(**args, glue_proof="by exact X")
        assert failed["candidate_id"] < fixed["adopted_candidate"] == fixed["candidate_id"]


def test_auto_adoption_routing_and_grant_expiry(real_service, monkeypatch):
    svc = real_service
    setup_task(svc)
    svc.redeem_invite(svc.create_invite()["code"], "alice")
    svc.exploration_approval = "none"
    ordinary, = orders(svc, ["split"])
    routed, = orders(svc, ["route"], assigned_to="alice", operations=["route"])

    def submit(wid):
        epoch = claim(svc, "alice", wid)["epoch"]
        with authenticated_as("prover", "alice"):
            return svc.submit_exploration_candidate(wid, "alice:agent", epoch, "split",
                [dict(node_id="X", statement="True", preferred_tier="B", difficulty="hard")], "by exact X")

    assert "grant required" in submit(ordinary)["adoption_error"]
    verify = svc.verifier.verify

    def expire_after_check(*args, **kwargs):
        result = verify(*args, **kwargs)
        assert result.ok and result.compiler_checked
        with svc.db.transaction() as conn:
            conn.execute("UPDATE explorations SET created_at=created_at-3600 WHERE work_id=?", (routed,))
        return result

    monkeypatch.setattr(svc.verifier, "verify", expire_after_check)
    assert "grant expired" in submit(routed)["adoption_error"]
    root, = svc.get_task_overview("toy")["nodes"]
    assert root["status"] == "OPEN" and root["version"] == 1


@pytest.mark.parametrize("reviewed", [False, True])
def test_failed_auto_adoption_after_lease_expires(real_service, monkeypatch, reviewed):
    svc = real_service
    setup_task(svc)
    wid, = orders(svc, ["split"])
    epoch = claim(svc, "alice", wid)["epoch"]
    svc.exploration_approval = "none"
    verify = svc.verifier.verify

    def expire_before_result(*args, **kwargs):
        result = verify(*args, **kwargs)
        assert not result.ok
        with svc.db.transaction() as conn:
            conn.execute("UPDATE explorations SET expires_at=0 WHERE work_id=?", (wid,))
        if reviewed:
            with authenticated_as("planner", "lead"):
                entry, = svc.list_exploration("toy", decisions_only=True)["decisions"]
                svc.review_exploration_candidate(wid, "lead", entry["candidate_id"], "reject", "Use another approach")
        return result

    monkeypatch.setattr(svc.verifier, "verify", expire_before_result)
    with authenticated_as("prover", "alice"):
        reply = svc.submit_exploration_candidate(wid, "alice:agent", epoch, "split",
            [dict(node_id="X", statement="True")], "by exact missingLemma")
    assert reply["ok"] is False and "missingLemma" in reply["adoption_error"]
    with authenticated_as("planner", "lead"):
        assert not svc.list_exploration("toy", decisions_only=True)["decisions"]
        order, = svc.list_exploration(work_id=wid)["orders"]
        assert order["status"] == ("REJECTED" if reviewed else "OPEN")
    with svc.db.transaction(write=False) as conn:
        rows = conn.execute("""SELECT kind,operator,content FROM exploration_events WHERE source_event=?
            AND kind IN ('adoption_failed','candidate_returned') ORDER BY event_id""", (reply["candidate_id"],)).fetchall()
        assert [r["kind"] for r in rows] == ([] if reviewed else ["adoption_failed", "candidate_returned"])
        assert all(r["operator"] == "host" and "missingLemma" in r["content"] for r in rows)
    root, = svc.get_task_overview("toy")["nodes"]
    assert root["version"] == 1 and root["status"] == "OPEN"


def test_auto_adoption_returns_invalid_child_template(real_service):
    svc = real_service
    module = "Std.Data.HashMap"
    with authenticated_as("planner", "lead"):
        svc.create_task(**task("toy", allowed_imports=[module]))
    with authenticated_as("admin", "admin"):
        svc.update_task_policy("toy", exploration_enabled=True)
    wid, = orders(svc, ["split"])
    epoch = claim(svc, "alice", wid)["epoch"]
    svc.exploration_approval = "none"
    with authenticated_as("prover", "alice"):
        args = dict(work_id=wid, agent_id="alice:agent", epoch=epoch, rationale="split", glue_proof="by exact X")
        specs = [dict(node_id="X", statement="True", imports=[module]),
                 dict(node_id="Y", statement="∀ x : Std.HashMap Nat Nat, x = x")]
        failed = svc.submit_exploration_candidate(**args, child_specs=specs)
        assert failed["ok"] is False and "frozen template Y" in failed["adoption_error"]
    with svc.db.transaction() as conn:
        events = conn.execute("""SELECT kind, content FROM exploration_events WHERE source_event=?
            AND kind IN ('adoption_failed','candidate_returned') ORDER BY event_id""", (failed["candidate_id"],)).fetchall()
        assert [row["kind"] for row in events] == ["adoption_failed", "candidate_returned"]
        assert all("frozen template Y" in row["content"] for row in events)
        conn.execute("UPDATE explorations SET expires_at=0 WHERE work_id=?", (wid,))
    with authenticated_as("planner", "lead"):
        assert not svc.list_exploration("toy", decisions_only=True)["decisions"]
    root, = svc.get_task_overview("toy")["nodes"]
    assert root["version"] == 1 and root["status"] == "OPEN"


def test_resume_exploration_keeps_assignment_history_and_lease_budget(tmp_path):
    keys, tokens = roster(lead="planner", other="planner", worker="prover")
    with mock_service(tmp_path / "resume.db") as svc, team_server(svc, tokens) as base:
        setup_task(svc)
        wid, = orders(svc, ["Try induction"], assigned_to="worker", token_budget=100)
        held = success(base, keys["worker"], "claim_exploration", work_id=wid, agent_id="worker")
        success(base, held["delegation_token"], "publish_exploration", work_id=wid, agent_id="worker",
                epoch=held["epoch"], content="Partial result", category="observation", tokens_used=70)
        success(base, keys["lead"], "close_exploration", work_id=wid, agent_id="lead", reason="First review")
        for member, credential in (("other", keys["other"]), ("worker", keys["worker"]),
                                   ("worker", held["delegation_token"])):
            assert call(base, credential, "resume_exploration", work_id=wid, agent_id=member,
                        reason="Continue", token_budget=150)["error"]["code"] == -32003

        def resume(budget):
            return success(base, keys["lead"], "resume_exploration", work_id=wid, agent_id="lead",
                           reason="Continue this route", token_budget=budget)

        assert resume(150)["status"] == "OPEN"
        new = success(base, keys["worker"], "claim_exploration", work_id=wid, agent_id="worker")
        # The former lease retains its unreported 30 tokens through final handoff.
        assert new["epoch"] > held["epoch"] and new["token_budget"] == 50
        assert resume(200)["status"] == "LEASED"
        assert "event_id" not in resume(200)
        success(base, new["delegation_token"], "publish_exploration", work_id=wid, agent_id="worker",
                epoch=new["epoch"], content="Needs a sharper bound", category="handoff", tokens_used=50)
        timeline = success(base, keys["lead"], "list_exploration", work_id=wid)
        order, = timeline["orders"]
        assert (order["status"], order["assigned_to"], order["tokens_used"], order["token_budget"]) == (
            "OPEN", "worker", 120, 200)
        assert {"observation", "closed", "reopened", "budget_extended"} <= {e["kind"] for e in timeline["events"]}


def test_resume_exhausted_exploration_and_fence_stale_target(tmp_path):
    with mock_service(tmp_path / "resume-spent.db") as svc:
        setup_task(svc)
        wid, = orders(svc, ["Try a smaller bound"], token_budget=100)
        held = claim(svc, "worker", wid)
        with authenticated_as("prover", "worker"):
            svc.publish_exploration(wid, "worker:agent", held["epoch"], "Continue here",
                                    category="handoff", tokens_used=100)
        with authenticated_as("planner", "lead"):
            assert svc.resume_exploration(wid, "lead:main", "Continue", token_budget=140)["status"] == "OPEN"
        assert claim(svc, "worker", wid)["token_budget"] == 40
        with authenticated_as("planner", "lead"):
            svc.close_exploration(wid, "lead:main", "Switch targets")
            svc.replan_node("toyRoot")
            with pytest.raises(ValueError, match="target changed"):
                svc.resume_exploration(wid, "lead:main", "Retry old order")


def test_reopen_preserves_current_candidate(tmp_path):
    with mock_service(tmp_path / "resume-candidate.db") as svc:
        setup_task(svc)
        wid, = orders(svc, ["Prove a smaller lemma"])
        cid = candidate(svc, "worker", wid, "child")
        with authenticated_as("planner", "lead"):
            first, = svc.list_exploration("toy", decisions_only=True)["decisions"]
            assert first["candidate_id"] == cid
            cursor = first["first_event"]
            for _ in range(2):
                svc.close_exploration(wid, "lead:main", "Review another route")
                assert not svc.list_exploration("toy", decisions_only=True)["decisions"]
                assert svc.resume_exploration(wid, "lead:main", "Resume review")["status"] == "CANDIDATE"
                restored, = svc.list_exploration("toy", decisions_only=True, since_id=cursor)["decisions"]
                assert restored["candidate_id"] == cid
                assert restored["first_event"] > cursor
                visible, = svc.list_exploration("toy", decisions_only=True)["decisions"]
                assert (visible["candidate_id"], visible["first_event"]) == (cid, restored["first_event"])
                cursor = restored["first_event"]
                assert not svc.list_exploration("toy", decisions_only=True, since_id=cursor)["decisions"]
