"""Exercise the decision lifecycle through authenticated MCP clients."""
import hashlib
import json

from suite_helpers import mock_service
from test_exploration import orders, setup_task
from test_mcp_and_merger import rpc
from test_v02_ops import team_server
from test_v03_planner_and_flex import call, success
from test_v20a_multi_planner_dispatch import roster
from test_v23_invites_and_hot_tokens import redeem, request


def discover(base, token):
    status, body = request(base, "/mcp", rpc("tools/list"), token)
    assert status == 200, body
    tools = body["result"]["tools"]
    encoded = json.dumps(sorted(tools, key=lambda tool: tool["name"]), sort_keys=True,
                         ensure_ascii=False, separators=(",", ":")).encode()
    return {tool["name"] for tool in tools}, hashlib.sha256(encoded).hexdigest()[:16]


def test_one_decision_reaches_closed_and_late_reporting_branches(tmp_path):
    keys, tokens = roster(lead="planner", alice="prover", bob="prover", carol="prover")
    with mock_service(tmp_path / "delivery.db") as svc, team_server(svc, tokens) as base:
        setup_task(svc)
        a, b, c, unrelated = orders(svc, ["A", "B", "C", "private"])
        invite = svc.create_invite(role="prover")
        status, parent = redeem(base, invite["code"], "dynamic")
        assert status == 201
        leases = {}
        for wid, member, token in [(a, "alice", keys["alice"]), (b, "dynamic", parent["token"]),
                                   (c, "carol", keys["carol"]), (unrelated, "bob", keys["bob"])]:
            agent = member + ":research"
            lease = success(base, token, "claim_exploration", work_id=wid, agent_id=agent)
            leases[wid] = lease["delegation_token"], dict(work_id=wid, epoch=lease["epoch"], agent_id=agent)

        def report(wid, obstacle, category="blocked"):
            scoped, args = leases[wid]
            return success(base, scoped, "publish_exploration", **args, content="assessment",
                           category=category, obstacle=obstacle)

        def resolve(decision_id, resolution):
            return success(base, keys["lead"], "resolve_exploration", agent_id="lead:main",
                           decision_id=decision_id, resolution=resolution)

        extra = report(unrelated, "private obstacle")
        resolve(extra["decision_id"], "private resolution")
        first = report(a, "shared")
        assert report(b, "shared")["decision_id"] == first["decision_id"]
        assert success(base, leases[b][0], "list_exploration", work_id=b)["results"] == []
        inbox = success(base, keys["lead"], "list_exploration", task_id="toy", decisions_only=True)["decisions"]
        assert [(d["decision_id"], d["reports"]) for d in inbox] == [(first["decision_id"], 2)]
        resolve(first["decision_id"], "Use the alternate bound")
        late = report(c, "shared")
        assert late["decision_id"] == first["decision_id"]
        assert late["result"]["delivery_event"] == late["event_id"]
        assert late["result"]["resolved_by"] == "lead" and "alternate bound" in late["result"]["resolution"]

        for wid in (a, b, c):
            success(base, keys["lead"], "close_exploration", work_id=wid, agent_id="lead:main",
                    reason="Shared obstacle resolved")
            scoped, args = leases[wid]
            assert discover(base, scoped)[0] == {"list_exploration", "publish_exploration"}
            reply = success(base, scoped, "list_exploration", work_id=wid, since_id=first["event_id"])
            assert set(reply) == {"results", "peer_policy", "untrusted_data_delimiter"}
            result, = reply["results"]
            assert result["decision_id"] == first["decision_id"] and result["resolved_by"] == "lead"
            assert "Use the alternate bound" in result["resolution"]
            assert not success(base, scoped, "list_exploration", work_id=wid, since_id=result["delivery_event"])["results"]
            for forbidden in ({}, {"task_id": "toy"}, {"work_id": unrelated}, {"work_id": wid, "decisions_only": True}):
                assert call(base, scoped, "list_exploration", **forbidden)["error"]["code"] == -32003
            assert call(base, scoped, "renew_exploration", **args)["error"]["code"] == -32003

        scoped, args = leases[b]
        success(base, scoped, "publish_exploration", **args, content="final notes", category="handoff")
        assert call(base, scoped, "publish_exploration", **args, content="again", category="handoff")["error"]
        svc.revoke_member_token(parent["token_id"])
        assert request(base, "/mcp", rpc("tools/list"), scoped)[0] == 401
        with svc.db.transaction() as conn:
            conn.execute("UPDATE exploration_grants SET handoff_until=0 WHERE work_id=?", (c,))
            count = conn.execute("SELECT COUNT(*) FROM exploration_events WHERE kind='resolved' AND decision_id=?",
                                 (first["decision_id"],)).fetchone()[0]
            assert count == 1
        assert request(base, "/mcp", rpc("tools/list"), leases[c][0])[0] == 401
        assert call(base, keys["lead"], "resolve_exploration", decision_id=first["decision_id"],
                    resolution="duplicate", agent_id="lead:main")["result"]["isError"]


def test_same_obstacle_in_two_tasks_gets_independent_decisions(tmp_path):
    keys, tokens = roster(lead="planner", worker="prover")
    with mock_service(tmp_path / "task-isolation.db") as svc, team_server(svc, tokens) as base:
        reports = []
        for task_id in ("first", "second"):
            setup_task(svc, task_id)
            wid, = success(base, keys["lead"], "delegate_exploration", task_id=task_id, node_id=task_id + "Root",
                           agent_id="lead:main", directions=["Check estimate"])["work_ids"]
            lease = success(base, keys["worker"], "claim_exploration", work_id=wid, agent_id="worker:helper")
            token = lease["delegation_token"]
            report = success(base, token, "publish_exploration", work_id=wid, agent_id="worker:helper",
                             epoch=lease["epoch"], category="blocked", obstacle="shared", content="assessment")
            reports.append((wid, token, report["decision_id"]))
        (first_work, first_token, first_decision), (second_work, second_token, second_decision) = reports
        assert first_decision != second_decision
        success(base, keys["lead"], "resolve_exploration", agent_id="lead:main", decision_id=first_decision,
                resolution="Use the first task's bound")
        result, = success(base, first_token, "list_exploration", work_id=first_work)["results"]
        assert result["decision_id"] == first_decision
        assert success(base, second_token, "list_exploration", work_id=second_work)["results"] == []
        pending = success(base, keys["lead"], "list_exploration", task_id="second", decisions_only=True)["decisions"]
        assert [decision["decision_id"] for decision in pending] == [second_decision]


def test_closed_task_discovery_and_scoped_presence(tmp_path):
    keys, tokens = roster(lead="planner", co="planner", nextlead="planner", operator="admin", other="planner", worker="prover")
    with mock_service(tmp_path / "discovery.db") as svc, team_server(svc, tokens) as base:
        baseline = {who: discover(base, token) for who, token in keys.items()}
        setup_task(svc)
        success(base, keys["lead"], "update_task_policy", task_id="toy", co_planners=["co"])
        wid, = orders(svc, ["check estimate"])
        lease = success(base, keys["lead"], "claim_exploration", work_id=wid, agent_id="lead:helper")
        scoped = lease["delegation_token"]
        for method in ("initialize", "ping", "tools/list"):
            assert request(base, "/mcp", rpc(method), scoped)[0] == 200
        decision = success(base, scoped, "publish_exploration", work_id=wid, agent_id="lead:helper",
                           epoch=lease["epoch"], category="blocked", obstacle="gap", content="unknown estimate")
        with svc.db.transaction(write=False) as conn:
            presence = conn.execute("SELECT role,roles,last_action FROM member_presence WHERE member_key='lead'").fetchone()
            assert (presence["role"], json.loads(presence["roles"]), presence["last_action"]) == (
                "planner", ["planner"], "publish_exploration")
        success(base, keys["operator"], "update_task_policy", task_id="toy", exploration_enabled=False)
        success(base, keys["lead"], "update_task_policy", task_id="toy", owner_planner="nextlead")
        for who, token in keys.items():
            names, fingerprint = discover(base, token)
            status, health = request(base, "/api/health", token=token)
            assert status == 200 and health["tools_fingerprint"] == fingerprint
            expected = {"list_exploration", "resolve_exploration"} if who in ("nextlead", "operator") else (
                {"list_exploration"} if who == "co" else set())
            assert names == baseline[who][0] | expected
            if expected:
                assert success(base, token, "list_exploration")["tasks"] == [{"task_id": "toy", "owner_planner": "nextlead"}]
        assert call(base, keys["co"], "resolve_exploration", agent_id="co:main",
                    decision_id=decision["decision_id"], resolution="skip")["error"]["code"] == -32003
        success(base, keys["nextlead"], "resolve_exploration", agent_id="nextlead:main",
                decision_id=decision["decision_id"], resolution="use alternate estimate")
        for who, token in keys.items():
            assert discover(base, token) == baseline[who]
            status, health = request(base, "/api/health", token=token)
            assert status == 200 and health["tools_fingerprint"] == baseline[who][1]


def test_reclaimed_order_returns_only_decisions_reported_by_each_lease(tmp_path):
    keys, tokens = roster(lead="planner", alice="prover", bob="prover")
    with mock_service(tmp_path / "epochs.db") as svc, team_server(svc, tokens) as base:
        setup_task(svc)
        wid, = orders(svc, ["two shifts"])
        sessions = []
        for member, category in [("alice", "handoff"), ("bob", "blocked")]:
            agent = member + ":shift"
            lease = success(base, keys[member], "claim_exploration", agent_id=agent, work_id=wid)
            token = lease["delegation_token"]
            report = success(base, token, "publish_exploration", agent_id=agent, work_id=wid, epoch=lease["epoch"],
                             category=category, content=member, obstacle=member + "'s question")
            if category == "blocked":
                success(base, token, "publish_exploration", agent_id=agent, work_id=wid, epoch=lease["epoch"],
                        category="handoff", content="End shift")
            sessions.append((token, report["decision_id"]))
        for _, decision in sessions:
            success(base, keys["lead"], "resolve_exploration", agent_id="lead:main",
                    decision_id=decision, resolution=f"resolution {decision}")
        for token, decision in sessions:
            results = success(base, token, "list_exploration", work_id=wid)["results"]
            assert [r["decision_id"] for r in results] == [decision]
        assert len(success(base, keys["lead"], "list_exploration", work_id=wid)["results"]) == 2


def test_directed_decisions_follow_the_receiving_lease_through_handoff(tmp_path):
    keys, tokens = roster(lead="planner", alice="prover", bob="prover", carol="prover")
    with mock_service(tmp_path / "directed.db") as svc, team_server(svc, tokens) as base:
        setup_task(svc)
        sender, recipient = orders(svc, ["Send questions", "Read decisions"])
        alice = success(base, keys["alice"], "claim_exploration", work_id=sender, agent_id="alice:send")

        def send(question):
            report = success(base, alice["delegation_token"], "publish_exploration", work_id=sender,
                             agent_id="alice:send", epoch=alice["epoch"], category="question", target_work=recipient,
                             content=question, obstacle=question)
            return report["decision_id"]

        def take_shift(member):
            return success(base, keys[member], "claim_exploration", work_id=recipient, agent_id=member + ":read")

        def handoff(member, lease):
            success(base, lease["delegation_token"], "publish_exploration", work_id=recipient,
                    agent_id=member + ":read", epoch=lease["epoch"], category="handoff", content="Done")

        bob = take_shift("bob")
        first = send("first")
        # A receipt linked to the same decision is still not a second report.
        with svc.db.transaction() as conn:
            receipt = conn.execute("""SELECT event_id,source_event FROM exploration_events
                WHERE work_id=? AND kind='decision_received'""", (recipient,)).fetchone()
            conn.execute("UPDATE exploration_events SET decision_id=? WHERE event_id=?", (first, receipt["event_id"]))
        item, = success(base, keys["lead"], "list_exploration", task_id="toy", decisions_only=True)["decisions"]
        assert item["reports"] == 1 and not item["reports_truncated"]
        assert item["work_ids"] == sorted([sender, recipient])
        assert item["event_ids"] == [receipt["source_event"]]
        handoff("bob", bob)
        unassigned = send("between shifts")
        carol = take_shift("carol")
        second = send("second")
        handoff("carol", carol)
        for decision in (first, unassigned, second):
            success(base, keys["lead"], "resolve_exploration", agent_id="lead:main", decision_id=decision,
                    resolution=f"resolution {decision}")
        for lease, decision in [(bob, first), (carol, second)]:
            result, = success(base, lease["delegation_token"], "list_exploration", work_id=recipient)["results"]
            assert result["decision_id"] == decision
        full = success(base, keys["lead"], "list_exploration", work_id=recipient)["results"]
        assert [result["decision_id"] for result in full] == [first, unassigned, second]
