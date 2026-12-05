import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

from proofmesh import goldbach_sync as sync
from proofmesh.import_gap import public_gap
from proofmesh.service import authenticated_as
from suite_helpers import mock_service
from test_exploration import candidate, orders, setup_task
from test_skeleton import real_service

MODULE = "Conjectures.Demo.EvenSumBound"
MODEL = "gpt-5.5"


def gap(key):
    return {"id": key, "module": MODULE, "statement": "True", "imports": ["Mathlib"]}


def desk(tmp_path, monkeypatch, keys):
    proved = dict.fromkeys(keys, False)
    targets = [{"id": key, "checkout": str(tmp_path / key)} for key in keys]
    config = dict(owner="operator", tool=__file__, focus_limit=1, targets=targets)

    def catalogue(tool, checkout, action, *args):
        assert action == "catalogue-status"
        return json.dumps({"gaps": [{"id": k, "proved": v} for k, v in proved.items()]})

    monkeypatch.setattr(sync, "official", catalogue)
    monkeypatch.setattr(sync, "official_target", lambda key, *, proved: gap(key))
    monkeypatch.setattr(sync, "gateway_gap", lambda tool, key, checkout, service, **kw: public_gap(gap(key)))
    return config, proved


def test_rotation_planner_priority_and_authoritative_stop(tmp_path, monkeypatch):
    config, proved = desk(tmp_path, monkeypatch, ["L-first", "L-next"])
    with mock_service(tmp_path / "host.db") as svc:
        for _ in range(2):
            assert sync.reconcile(svc, config) == dict(focused=["L-first"], retired=[], errors=[])
        with authenticated_as("prover", "alice"):
            assert len(svc.list_exploration("L-first")["orders"]) == 2
            research = svc.claim_next_exploration("alice")
        claim = svc.claim_next_node("bob", model_id=MODEL)
        assert claim["task_id"] == research["task_id"] == "L-first"
        svc.save_checkpoint(claim["node_id"], "bob", note="working on induction")
        setup_task(svc)
        planner_work, = orders(svc, ["planner priority"])
        with authenticated_as("prover", "charlie"):
            assert svc.claim_next_exploration("charlie")["work_id"] == planner_work
        assert svc.claim_next_node("dana", model_id=MODEL)["task_id"] == "toy"
        proved["L-first"] = True
        assert sync.reconcile(svc, config) == dict(focused=["L-next"], retired=["L-first"], errors=[])
        assert sync.reconcile(svc, config)["retired"] == []
        assert svc.list_open_nodes("L-first") == []
        assert svc.list_tasks()[0]["open_nodes"] == 0
        with pytest.raises(ValueError, match="not open"):
            svc.claim_node(claim["node_id"], "eve", model_id=MODEL)
        with pytest.raises(ValueError, match="active lease"):
            svc.renew_lease(claim["node_id"], "bob")
        with authenticated_as("prover", "alice"), pytest.raises(ValueError):
            svc.renew_exploration(research["work_id"], "alice", research["epoch"])
        with svc.db.transaction(write=False) as conn:
            node = conn.execute("SELECT draft_checkpoint FROM nodes WHERE node_id=?", (claim["node_id"],)).fetchone()
            assert "working on induction" in node[0]
        assert svc.claim_next_node("eve", model_id=MODEL)["task_id"] == "L-next"


def test_explicit_preference_falls_back_only_after_planner_work(tmp_path, monkeypatch):
    config, _ = desk(tmp_path, monkeypatch, ["L-first"])
    with mock_service(tmp_path / "host.db") as svc:
        sync.reconcile(svc, config)
        setup_task(svc)
        orders(svc, ["private"], assigned_to=None)
        assert svc.claim_next_node("one", model_id=MODEL, preferred_task_id="L-first")["task_id"] == "toy"
        with authenticated_as("prover", "two"):
            assert svc.claim_next_exploration("two")["task_id"] == "toy"
            assert svc.claim_next_exploration("two")["task_id"] == "L-first"
        assert svc.claim_next_node("three", model_id=MODEL)["task_id"] == "L-first"


@pytest.mark.parametrize("unreadable", ["policy", "pool"])
def test_unreadable_focus_file_does_not_block_verdicts(tmp_path, monkeypatch, unreadable):
    config, proved = desk(tmp_path, monkeypatch, ["L-first", "L-working", "L-next"])
    config["focus_limit"] = 2
    with mock_service(tmp_path / "host.db") as svc:
        assert sync.reconcile(svc, config)["focused"] == ["L-first", "L-working"]
        policy = sync.goldbach_policy.snapshot(svc.db)["value"]
        sync.goldbach_policy.update(svc.db, policy, policy)
        working = svc.claim_next_node("alice", model_id=MODEL, task_ids=["L-working"])
        path = sync.goldbach_policy.sidecar(svc.db, unreadable)
        open_file = os.open

        def deny_read(file, *args, **kwargs):
            if file == path:
                raise PermissionError("read denied")
            return open_file(file, *args, **kwargs)

        proved["L-first"] = True
        with monkeypatch.context() as blocked:
            blocked.setattr(os, "open", deny_read)
            blocked.setattr(sync, "gateway_gap", lambda *a, **kw: pytest.fail("unexpected focus selection"))
            report = sync.reconcile(svc, config)
        assert report["retired"] == ["L-first"] and report["errors"]
        assert svc.get_task_overview("L-first")["status"] == sync.PROVED
        assert not svc.claim_next_node("bob", model_id=MODEL, task_ids=["L-first"])["dispatched"]
        with authenticated_as("admin", "operator"):
            orders = svc.list_exploration("L-first")["orders"]
            assert [order["status"] for order in orders] == [sync.PROVED, sync.PROVED]
        svc.renew_lease(working["node_id"], "alice")
        assert sync.reconcile(svc, config) == dict(focused=["L-working", "L-next"], retired=[], errors=[])


def test_confirm_legacy_target_before_retirement_and_preserve_partial_snapshot(tmp_path, monkeypatch):
    config, proved = desk(tmp_path, monkeypatch, ["L-first", "L-plan", "L-different"])
    with mock_service(tmp_path / "host.db") as svc:
        for key in ("L-plan", "L-different"):
            payload = public_gap(gap(key))
            if key == "L-different":
                payload["frozen_statement"] = "False"
            svc.create_task(**payload)
            proved[key] = True
        result = sync.reconcile(svc, config)
        assert result["retired"] == ["L-plan"] and len(result["errors"]) == 1
        assert svc.get_task_overview("L-different")["status"] == "ACTIVE"
        del proved["L-first"]
        result = sync.reconcile(svc, config)
        assert not result["retired"]
        assert svc.get_task_overview("L-first")["status"] == sync.STANDBY
        proved["L-first"] = False
        assert sync.reconcile(svc, config)["focused"] == ["L-first"]


def test_official_commands_on_named_checkout_and_refusal_is_not_repolled(tmp_path, monkeypatch):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    key = "L-demo"
    calls = []

    def official(tool, checkout, action, *args):
        calls.append(action)
        if action == "claim":
            assert args == (key, "--problem", "goldbach")
            raise ValueError("claim refused")
        return json.dumps(dict(gap=key, kind="prove", state="working"))

    monkeypatch.setattr(sync, "official", official)
    monkeypatch.setattr(sync, "official_target", lambda key, *, proved: gap(key))
    with mock_service(tmp_path / "host.db") as svc:
        for _ in range(2):
            with pytest.raises(ValueError):
                sync.gateway_gap(Path(__file__), key, tmp_path, svc)
        assert calls == ["claim"]
        lease = tmp_path / ".git/goldbach-lease.json"
        lease.write_text(json.dumps(dict(kind="prove", problem="goldbach", gap=gap(key))))
        assert sync.gateway_gap(Path(__file__), key, tmp_path, svc) == public_gap(gap(key))
        lease.write_text(json.dumps(dict(kind="cut", problem="goldbach", gap=gap(key))))
        with pytest.raises(ValueError, match="different"):
            sync.gateway_gap(Path(__file__), key, tmp_path, svc)


def test_verdict_during_compilation_blocks_late_write(tmp_path, monkeypatch):
    config, proved = desk(tmp_path, monkeypatch, ["L-first"])
    with mock_service(tmp_path / "host.db") as svc:
        sync.reconcile(svc, config)
        claim = svc.claim_next_node("bob", model_id=MODEL)
        verify = svc.verifier.verify

        def verdict_during_check(*args, **kwargs):
            proved["L-first"] = True
            assert sync.reconcile(svc, config)["retired"] == ["L-first"]
            return verify(*args, **kwargs)

        monkeypatch.setattr(svc.verifier, "verify", verdict_during_check)
        with pytest.raises(ValueError, match="active lease"):
            svc.submit_proof(claim["node_id"], "bob", "by trivial")
        overview = svc.get_task_overview("L-first")
        assert overview["status"] == sync.PROVED
        assert not svc.get_merged_proof("L-first")["merged_source"]


def test_automatic_research_dispatch_over_http_and_scope(tmp_path):
    from test_v02_ops import team_server
    from test_v03_planner_and_flex import call, success
    from test_v20a_multi_planner_dispatch import roster

    keys, tokens = roster(operator="admin", alice="prover")
    with mock_service(tmp_path / "host.db") as svc, team_server(svc, tokens) as base:
        with authenticated_as("admin", "operator"), svc.db.transaction() as conn:
            sync.activate(conn, svc, "L-first", public_gap(gap("L-first")), "operator")
        lease = success(base, keys["alice"], "claim_next_exploration", agent_id="alice:one")
        assert lease["dispatched"] and lease["task_id"] == "L-first"
        blocked = call(base, lease["delegation_token"], "claim_next_exploration", agent_id="alice:one")
        assert blocked["error"]["code"] == -32003


def test_auto_claim_reads_direction_beyond_preview_page(tmp_path):
    from test_v02_ops import team_server
    from test_v03_planner_and_flex import success
    from test_v20a_multi_planner_dispatch import roster

    keys, tokens = roster(lead="planner", alice="prover")
    with mock_service(tmp_path / "host.db") as svc, team_server(svc, tokens) as base:
        setup_task(svc)
        for start in range(0, 30, 6):
            orders(svc, [f"Reserved direction {i}" for i in range(start, start + 6)], assigned_to="lead")
        direction = "Check the direct proof for the open order"
        available, = orders(svc, [direction])

        preview = success(base, keys["alice"], "list_exploration", task_id="toy")["orders"]
        assert len(preview) == 30 and all(row["work_id"] != available for row in preview)
        lease = success(base, keys["alice"], "claim_next_exploration", agent_id="alice:research")
        assert lease["work_id"] == available
        for token in (keys["alice"], lease["delegation_token"]):
            detail = success(base, token, "list_exploration", work_id=lease["work_id"])
            order, = detail["orders"]
            assert order["work_id"] == available
            assert direction in order["direction"]
            assert detail["untrusted_data_delimiter"] in order["direction"]


def test_conflicting_focus_does_not_starve_next_target(tmp_path, monkeypatch):
    config, _ = desk(tmp_path, monkeypatch, ["L-conflict", "L-next"])
    with mock_service(tmp_path / "host.db") as svc:
        payload = public_gap(gap("L-conflict"))
        svc.create_task(**{**payload, "frozen_statement": "False"})
        result = sync.reconcile(svc, config)
        assert result["focused"] == ["L-next"] and len(result["errors"]) == 1
        assert svc.get_task_overview("L-conflict")["frozen_statement"] == "False"


def test_admin_controls_gateway_selection_across_processes(tmp_path, monkeypatch):
    from test_v02_ops import team_server
    from test_v20a_multi_planner_dispatch import roster
    from test_v23_invites_and_hot_tokens import request

    config, proved = desk(tmp_path, monkeypatch, ["L-first", "L-second", "L-third"])
    db = tmp_path / "host.db"
    path = "/api/admin/settings"
    keys, tokens = roster(operator="admin", lead="planner", helper="prover")
    with mock_service(db) as gateway, mock_service(db) as host, team_server(host, tokens) as base:
        def state():
            return request(base, path, token=keys["operator"])[1]["goldbach_focus"]

        def save(value, expected, member="operator"):
            return request(base, path, dict(key="goldbach_focus", expected=expected, value=value), keys[member])[0]

        assert not state()["registered"]
        assert sync.reconcile(gateway, config)["focused"] == ["L-first"]
        initial = state()
        assert initial["candidates"] == ["L-first", "L-second", "L-third"]
        assert str(tmp_path) not in json.dumps(initial) and "checkout" not in json.dumps(initial)
        default = initial["value"]
        manual = dict(default, mode="manual", focus_limit=2, task_ids=["L-third", "L-second"])
        for member in ("helper", "lead"):
            assert save(manual, default, member) == 403
        for value in (dict(manual, focus_limit=True), dict(manual, focus_limit=101),
                      dict(manual, task_ids=["L-unknown"]), dict(manual, task_ids=[]),
                      dict(manual, task_ids=["L-second", "L-second"]), dict(manual, tool="other")):
            assert save(value, default) == 400
        assert save(manual, default) == 200
        assert save(None, default) == 409
        assert sync.reconcile(gateway, config)["focused"] == ["L-third", "L-second"]
        assert gateway.get_task_overview("L-first")["status"] == sync.STANDBY
        smaller = dict(manual, focus_limit=1)
        assert save(smaller, manual) == 200
    with mock_service(db) as gateway, team_server(gateway, tokens) as base:
        assert state()["value"] == smaller
        assert sync.reconcile(gateway, config)["focused"] == ["L-third"]
        assert save(dict(smaller, enabled=False), smaller) == 200
        proved["L-third"] = True
        assert sync.reconcile(gateway, config) == dict(focused=[], retired=["L-third"], errors=[])
        assert save(None, state()["value"]) == 200
        assert state()["value"] == default
        assert sync.reconcile(gateway, config)["focused"] == ["L-first"]


def test_manual_focus_saved_before_first_gateway_sync(tmp_path, monkeypatch):
    from proofmesh import goldbach_policy

    config, _ = desk(tmp_path, monkeypatch, ["L-first", "L-second"])
    with mock_service(tmp_path / "host.db") as svc:
        before = goldbach_policy.snapshot(svc.db)
        policy = dict(before["value"], mode="manual", task_ids=["L-second"])
        goldbach_policy.update(svc.db, before["value"], policy)
        assert sync.reconcile(svc, config)["focused"] == ["L-second"]
        assert goldbach_policy.snapshot(svc.db)["value"] == policy


@pytest.mark.parametrize("failure", ["official_status_timeout", "local_lease_unreadable", "truncated_json",
                                     "invalid_utf8", "gitdir_unavailable", "parent_checkout"])
def test_unavailable_lease_status_preserves_live_focus_and_leases(tmp_path, monkeypatch, failure):
    read_lease = sync.gateway_gap
    config, _ = desk(tmp_path, monkeypatch, ["L-current", "L-spare"])
    with mock_service(tmp_path / "host.db") as svc:
        sync.reconcile(svc, config)
        claim = svc.claim_next_node("bob", model_id=MODEL)
        with authenticated_as("prover", "alice"):
            research = svc.claim_next_exploration("alice")

        checkout = tmp_path / "L-current"
        subprocess.run(["git", "init", "-q", str(checkout)], check=True)
        lease = checkout / ".git/goldbach-lease.json"
        lease.write_text(json.dumps({"problem": "goldbach", "kind": "prove", "gap": gap("L-current")}))
        catalogue = sync.official

        def timeout(tool, cwd, action, *args):
            if action == "status":
                assert cwd == checkout
                raise subprocess.TimeoutExpired(["status"], 120)
            return catalogue(tool, cwd, action, *args)

        if failure == "official_status_timeout":
            monkeypatch.setattr(sync, "official", timeout)
        elif failure in ("gitdir_unavailable", "parent_checkout"):
            if failure == "parent_checkout":
                subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
            (checkout / ".git").rename(tmp_path / "offline-gitdir")
        elif failure == "truncated_json":
            lease.write_text('{"token":"fictional-test-token","gap":')
        elif failure == "invalid_utf8":
            lease.write_bytes(b'{"gap":"\xff')
        else:
            read_text = Path.read_text

            def deny_lease_read(path, *args, **kwargs):
                if path == lease:
                    raise PermissionError("lease temporarily unreadable")
                return read_text(path, *args, **kwargs)

            monkeypatch.setattr(Path, "read_text", deny_lease_read)
        monkeypatch.setattr(sync, "gateway_gap", read_lease)
        report = sync.reconcile(svc, config)
        assert report["focused"] == ["L-current"] and len(report["errors"]) == 1
        assert "fictional-test-token" not in str(report)
        with authenticated_as("prover", "alice"):
            svc.renew_exploration(research["work_id"], "alice", research["epoch"])
        svc.submit_proof(claim["node_id"], "bob", "by trivial", lease_epoch=claim["lease_epoch"], submission_id="finish")
        assert svc.get_task_overview("L-current")["status"] == "MERGED"


def test_checkout_recovery_keeps_active_task_and_original_leases(tmp_path, monkeypatch):
    gateway_gap = sync.gateway_gap
    config, _ = desk(tmp_path, monkeypatch, ["L-current", "L-spare"])
    checkout = tmp_path / "L-current"
    offline = tmp_path / "offline"
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    (checkout / ".git/goldbach-lease.json").write_text(json.dumps({"gap": gap("L-current")}))
    catalogue = sync.official

    def official(tool, cwd, action, *args):
        if action == "status":
            assert cwd == checkout
            return json.dumps(dict(state="working", kind="prove", gap="L-current"))
        return catalogue(tool, cwd, action, *args)

    monkeypatch.setattr(sync, "official", official)
    monkeypatch.setattr(sync, "gateway_gap", gateway_gap)
    healthy = dict(focused=["L-current"], retired=[], errors=[])
    with mock_service(tmp_path / "host.db") as svc:
        assert sync.reconcile(svc, config) == healthy
        proof = svc.claim_next_node("bob", model_id=MODEL)
        with authenticated_as("prover", "alice"):
            research = svc.claim_next_exploration("alice")

        checkout.rename(offline)
        report = sync.reconcile(svc, config)
        assert report["focused"] == ["L-current"] and report["errors"]
        assert svc.get_task_overview("L-current")["status"] == "ACTIVE"
        with authenticated_as("prover", "alice"):
            svc.renew_exploration(research["work_id"], "alice", research["epoch"])

        offline.rename(checkout)
        assert sync.reconcile(svc, config) == healthy
        with authenticated_as("prover", "alice"):
            svc.publish_exploration(research["work_id"], "alice", research["epoch"], "Induction applies.")
        receipt = svc.submit_proof(proof["node_id"], "bob", "by trivial",
                                   lease_epoch=proof["lease_epoch"], submission_id="after-recovery")
        assert receipt["ok"] and svc.get_task_overview("L-current")["status"] == "MERGED"


def test_completion_while_checking_first_target_keeps_second_lease(tmp_path, monkeypatch):
    config, _ = desk(tmp_path, monkeypatch, ["L-first", "L-second"])
    config["focus_limit"] = 2
    with mock_service(tmp_path / "host.db") as svc:
        sync.reconcile(svc, config)
        first = svc.claim_next_node("one", task_ids=["L-first"], model_id=MODEL)
        second = svc.claim_next_node("two", task_ids=["L-second"], model_id=MODEL)
        config["focus_limit"] = 1

        def complete_first(tool, key, checkout, service, **kw):
            if key == "L-first":
                with authenticated_as("prover", "one"):
                    svc.submit_proof(first["node_id"], "one", "by trivial")
            return public_gap(gap(key))

        monkeypatch.setattr(sync, "gateway_gap", complete_first)
        assert sync.reconcile(svc, config) == dict(focused=["L-second"], retired=[], errors=[])
        svc.renew_lease(second["node_id"], "two")
        assert svc.get_task_overview("L-first")["status"] == "MERGED"


def test_disabled_dispatch_channels_leave_room_for_next_target(tmp_path, monkeypatch):
    config, _ = desk(tmp_path, monkeypatch, ["L-first", "L-next"])
    with mock_service(tmp_path / "host.db") as svc, authenticated_as("admin", "operator"):
        svc.create_task(**public_gap(gap("L-first")), owner_planner="operator")
        svc.update_task_policy("L-first", dispatch_enabled=False, exploration_enabled=False)
        assert sync.reconcile(svc, config)["focused"] == ["L-next"]
        svc.update_task_policy("L-first", exploration_enabled=True)
        assert sync.reconcile(svc, config)["focused"] == ["L-first"]
        svc.update_task_policy("L-first", dispatch_enabled=True, exploration_enabled=False)
        assert sync.reconcile(svc, config)["focused"] == ["L-first"]


def test_operator_at_research_limit_can_fall_back_to_proof_over_mcp(tmp_path):
    from test_v02_ops import team_server
    from test_v03_planner_and_flex import success
    from test_v20a_multi_planner_dispatch import roster

    keys, tokens = roster(lead="planner", alice="prover")
    with mock_service(tmp_path / "host.db") as svc:
        setup_task(svc)
        orders(svc, ["one", "two", "three"])
        with team_server(svc, tokens) as base:
            for suffix in ("one", "two"):
                assert success(base, keys["alice"], "claim_next_exploration", agent_id="alice:" + suffix)["dispatched"]
            assert not success(base, keys["alice"], "claim_next_exploration", agent_id="alice:three")["dispatched"]
            assert success(base, keys["alice"], "claim_next_node", agent_id="alice:three", model_id=MODEL)["dispatched"]


@pytest.mark.parametrize("verdict_at", ["before_preflight", "during_preflight"])
def test_authoritative_verdict_after_merge_preserves_mcp_receipt(tmp_path, monkeypatch, verdict_at):
    from test_v02_ops import team_server
    from test_v03_planner_and_flex import success
    from test_v20a_multi_planner_dispatch import roster

    config, proved = desk(tmp_path, monkeypatch, ["L-first"])
    keys, tokens = roster(operator="admin", bob="prover")
    with mock_service(tmp_path / "host.db") as svc, team_server(svc, tokens) as base:
        sync.reconcile(svc, config)
        lease = success(base, keys["bob"], "claim_next_node", agent_id="bob", model_id=MODEL)
        svc.verifier.l2_image = "test-preflight"

        def retire():
            assert svc.get_task_overview("L-first")["status"] == "MERGED"
            proved["L-first"] = True
            assert sync.reconcile(svc, config)["retired"] == ["L-first"]

        if verdict_at == "before_preflight":
            run = svc.run_preflight

            def run_after_verdict(*args, **kwargs):
                retire()
                return run(*args, **kwargs)

            monkeypatch.setattr(svc, "run_preflight", run_after_verdict)
            monkeypatch.setattr(svc.verifier, "preflight", lambda *a, **kw: pytest.fail("already proved"))
        else:
            def retire_during_check(source, signature, **kwargs):
                retire()
                return svc.verifier.verify(source, signature, **kwargs)

            monkeypatch.setattr(svc.verifier, "preflight", retire_during_check)

        args = dict(node_id=lease["node_id"], agent_id="bob", proof_body="by trivial",
                    lease_epoch=lease["lease_epoch"], submission_id="final")
        receipt = success(base, keys["bob"], "submit_proof", **args)
        assert receipt["ok"] and receipt["submission_id"] == "final"
        assert success(base, keys["bob"], "submit_proof", **args) == receipt
        overview = svc.get_task_overview("L-first")
        assert overview["status"] == sync.PROVED and overview["nodes"][0]["status"] == "VERIFIED"
        with svc.db.transaction(write=False) as conn:
            tiers = conn.execute("SELECT tier FROM verifications WHERE node_id=?", (lease["node_id"],))
            assert [row["tier"] for row in tiers] == ["L1"]


@pytest.mark.parametrize("tool_missing", [False, True])
def test_pausing_focus_preserves_planner_order_over_mcp(tmp_path, monkeypatch, tool_missing):
    from proofmesh import goldbach_policy
    from test_v02_ops import team_server
    from test_v03_planner_and_flex import success
    from test_v20a_multi_planner_dispatch import roster

    config, proved = desk(tmp_path, monkeypatch, ["L-first"])
    keys, tokens = roster(operator="planner", alice="prover", bob="prover")
    with mock_service(tmp_path / "host.db") as svc, team_server(svc, tokens) as base:
        sync.reconcile(svc, config)
        auto = success(base, keys["bob"], "claim_next_exploration", agent_id="bob")
        issued = success(base, keys["operator"], "delegate_exploration", task_id="L-first",
                         node_id=auto["node_id"], agent_id="operator", directions=["Investigate induction", "Check the base case"])
        manual = success(base, keys["alice"], "claim_next_exploration", agent_id="alice")
        assert issued["work_ids"][0] == manual["work_id"]
        policy = goldbach_policy.snapshot(svc.db)["value"]
        goldbach_policy.update(svc.db, policy, dict(policy, enabled=False))
        if tool_missing:
            with pytest.raises(FileNotFoundError):
                sync.reconcile(svc, dict(config, tool=str(tmp_path / "missing-goldbach.py")))
        else:
            assert sync.reconcile(svc, config)["focused"] == []
        assert svc.get_task_overview("L-first")["status"] == sync.STANDBY

        holder = dict(agent_id="alice", work_id=manual["work_id"], epoch=manual["epoch"])
        success(base, keys["alice"], "renew_exploration", **holder)
        success(base, manual["delegation_token"], "read_exploration_context", **holder)
        success(base, manual["delegation_token"], "publish_exploration", content="Induction applies", **holder)
        visible = success(base, keys["alice"], "list_exploration", task_id="L-first")
        states = {order["work_id"]: order["status"] for order in visible["orders"]}
        assert states[manual["work_id"]] == "LEASED" and states[auto["work_id"]] == "FOCUS_PAUSED"
        assert svc.get_cluster_live(public=True)["online"]["role_counts"]["researcher"] == 1
        next_manual = success(base, keys["bob"], "claim_next_exploration", agent_id="bob")
        assert next_manual["work_id"] == issued["work_ids"][1]
        assert not success(base, keys["bob"], "claim_next_exploration", agent_id="bob")["dispatched"]
        assert not success(base, keys["bob"], "claim_next_node", agent_id="bob", model_id=MODEL)["dispatched"]

        proved["L-first"] = True
        assert sync.reconcile(svc, config)["retired"] == ["L-first"]
        with authenticated_as("prover", "alice"), pytest.raises((ValueError, PermissionError)):
            svc.renew_exploration(**holder)


def test_close_exploration_leaves_gateway_orders_dispatchable(tmp_path, monkeypatch):
    config, _ = desk(tmp_path, monkeypatch, ["L-first"])
    with mock_service(tmp_path / "host.db") as svc:
        sync.reconcile(svc, config)
        with authenticated_as("planner", "operator"):
            issued = svc.list_exploration("L-first")["orders"]
            automatic = issued[0]
            manual, = svc.delegate_exploration("L-first", automatic["node_id"], "operator",
                                               ["Try induction"])["work_ids"]

            with pytest.raises(PermissionError, match="gateway lifecycle"):
                svc.close_exploration(automatic["work_id"], "operator", "Pause this direction")
            assert svc.close_exploration(manual, "operator", "Work finished")["status"] == "CLOSED"
            timeline = svc.list_exploration(work_id=automatic["work_id"])
            assert timeline["orders"][0]["status"] == "OPEN"
            assert not any(e["kind"] == "closed" for e in timeline["events"])

        with svc.db.transaction() as conn:
            sync.pause_unselected(conn, {})
        assert sync.reconcile(svc, config)["focused"] == ["L-first"]
        with authenticated_as("prover", "alice"):
            assert svc.claim_next_exploration("alice")["work_id"] == automatic["work_id"]


@pytest.mark.parametrize("pause_during_compile", [False, True])
def test_adopt_manual_candidate_without_reactivating_focus(real_service, monkeypatch, pause_during_compile):
    svc = real_service
    with authenticated_as("admin", "lead"), svc.db.transaction() as conn:
        sync.activate(conn, svc, "toy", public_gap(dict(gap("toy"), imports=[])), "lead")
    root, = svc.get_task_overview("toy")["nodes"]
    with authenticated_as("planner", "lead"):
        work_id, = svc.delegate_exploration("toy", root["node_id"], "lead", ["Try a split"])["work_ids"]
    candidate_id = candidate(svc, "alice", work_id, "step")

    def pause():
        with svc.db.transaction() as conn:
            sync.pause_unselected(conn, {})

    if pause_during_compile:
        verify = svc.verifier.verify

        def verify_and_pause(*args, **kwargs):
            result = verify(*args, **kwargs)
            pause()
            return result

        monkeypatch.setattr(svc.verifier, "verify", verify_and_pause)
    else:
        pause()
    with authenticated_as("planner", "lead"):
        assert svc.apply_exploration_candidate(work_id, "lead", candidate_id)["adopted_candidate"] == candidate_id
    assert svc.get_task_overview("toy")["status"] == sync.STANDBY
    assert svc.list_open_nodes("toy") == []


@pytest.mark.parametrize("change", ["pause", "shrink"])
def test_focus_change_during_proof_preserves_lease_and_receipt(tmp_path, monkeypatch, change):
    from proofmesh import goldbach_policy

    config, _ = desk(tmp_path, monkeypatch, ["L-first", "L-second"])
    config["focus_limit"] = 2
    with mock_service(tmp_path / "host.db") as svc:
        sync.reconcile(svc, config)
        policy = goldbach_policy.snapshot(svc.db)["value"]
        lease = svc.claim_next_node("bob", task_ids=["L-second"], model_id=MODEL)
        verify = svc.verifier.verify

        def change_during_compile(*args, **kwargs):
            result = verify(*args, **kwargs)
            value = dict(policy, enabled=False) if change == "pause" else dict(policy, focus_limit=1)
            goldbach_policy.update(svc.db, policy, value)
            sync.reconcile(svc, config)
            assert svc.get_task_overview("L-second")["status"] == sync.STANDBY
            assert not svc.claim_next_node("alice", task_ids=["L-second"], model_id=MODEL)["dispatched"]
            svc.renew_lease(lease["node_id"], "bob")
            return result

        monkeypatch.setattr(svc.verifier, "verify", change_during_compile)
        args = dict(node_id=lease["node_id"], agent_id="bob", proof_body="by trivial",
                    lease_epoch=lease["lease_epoch"], submission_id="finish")
        receipt = svc.submit_proof(**args)
        assert receipt["ok"] and svc.submit_proof(**args) == receipt
        assert svc.get_task_overview("L-second")["status"] == "MERGED"
        with svc.db.transaction(write=False) as conn:
            assert conn.execute("SELECT outcome FROM contribution_sessions WHERE node_id=?",
                                (lease["node_id"],)).fetchone()[0] == "VERIFIED"


def test_matching_planner_name_and_tag_do_not_confer_gateway_origin(tmp_path, monkeypatch):
    from test_v02_ops import team_server
    from test_v03_planner_and_flex import success
    from test_v20a_multi_planner_dispatch import roster

    config, _ = desk(tmp_path, monkeypatch, ["L-focus"])
    config["owner"] = "goldbach-gateway"
    keys, tokens = roster(**{"goldbach-gateway": "planner", "alice": "prover", "bob": "prover"})
    planner = keys["goldbach-gateway"]
    with mock_service(tmp_path / "host.db") as svc, team_server(svc, tokens) as base:
        sync.reconcile(svc, config)
        with authenticated_as("planner", "goldbach-gateway"):
            svc.create_task(**public_gap(gap("ordinary")), root_node_id="ordinaryRoot")
            svc.update_task_policy("ordinary", tags=[sync.exploration.FALLBACK_TAG])
            svc.update_task_policy("L-focus", tags=[])
        with authenticated_as("admin", "operator"):
            svc.update_task_policy("ordinary", exploration_enabled=True)
        issued = success(base, planner, "delegate_exploration", agent_id="goldbach-gateway:auto",
                         task_id="ordinary", node_id="ordinaryRoot", directions=["First", "Second"])["work_ids"]
        manual = success(base, keys["alice"], "claim_next_exploration", agent_id="alice")
        assert manual["work_id"] == issued[0]
        proof = success(base, keys["bob"], "claim_next_node", agent_id="bob", preferred_task_id="L-focus", model_id=MODEL)
        assert proof["task_id"] == "ordinary"
        config["targets"] = []
        sync.reconcile(svc, config)
        assert svc.get_task_overview("ordinary")["status"] == "ACTIVE"
        assert svc.get_task_overview("L-focus")["status"] == sync.STANDBY
        success(base, keys["alice"], "renew_exploration", work_id=issued[0], agent_id="alice", epoch=manual["epoch"])
        assert success(base, keys["bob"], "claim_next_exploration", agent_id="bob")["work_id"] == issued[1]
        success(base, keys["bob"], "renew_lease", node_id=proof["node_id"], agent_id="bob")


def test_paused_manual_selection_survives_pool_changes(tmp_path, monkeypatch):
    from proofmesh import goldbach_policy

    config, _ = desk(tmp_path, monkeypatch, ["L-first", "L-second"])
    targets = config["targets"]
    with mock_service(tmp_path / "host.db") as svc:
        sync.reconcile(svc, config)
        initial = goldbach_policy.snapshot(svc.db)["value"]
        manual = dict(initial, mode="manual", task_ids=["L-second", "L-first"])
        goldbach_policy.update(svc.db, initial, manual)
        config["targets"] = targets[:1]
        assert sync.reconcile(svc, config)["focused"] == ["L-first"]
        paused = dict(manual, enabled=False)
        goldbach_policy.update(svc.db, manual, paused)
        with pytest.raises(ValueError, match="候选池"):
            goldbach_policy.update(svc.db, paused, dict(paused, task_ids=["L-second", "L-unknown"]))
        assert goldbach_policy.snapshot(svc.db)["value"] == paused
        config["targets"] = targets
        assert not sync.reconcile(svc, config)["focused"]
        goldbach_policy.update(svc.db, paused, manual)
        assert sync.reconcile(svc, config)["focused"] == ["L-second"]


def test_skeleton_keep_fallback_when_focus_pauses_during_verification(tmp_path, monkeypatch):
    from proofmesh import goldbach_policy
    from test_v02_ops import team_server
    from test_v03_planner_and_flex import call, success
    from test_v20a_multi_planner_dispatch import roster

    config, _ = desk(tmp_path, monkeypatch, ["L-first"])
    keys, tokens = roster(operator="admin", bob="prover")
    with mock_service(tmp_path / "host.db") as svc, team_server(svc, tokens) as base:
        sync.reconcile(svc, config)
        lease = success(base, keys["bob"], "claim_next_node", agent_id="bob", model_id=MODEL)
        verify = svc.verifier.verify

        def pause_after_check(*args, **kwargs):
            result = verify(*args, **kwargs)
            assert result.ok
            policy = goldbach_policy.snapshot(svc.db)["value"]
            goldbach_policy.update(svc.db, policy, dict(policy, enabled=False))
            assert sync.reconcile(svc, config)["focused"] == []
            return result

        monkeypatch.setattr(svc.verifier, "verify", pause_after_check)
        args = dict(node_id=lease["node_id"], agent_id="bob", lease_epoch=lease["lease_epoch"],
                    submission_id="split", keep_hole="h", skeleton_proof="by\n  have h : 0 = 0 := sorry\n  trivial")
        strict = call(base, keys["bob"], "submit_skeleton", **args)
        assert strict["result"]["isError"]
        root, = svc.get_task_overview("L-first")["nodes"]
        assert root["status"] == "LEASED" and root["claimed_by"] == "bob"
        with svc.db.transaction(write=False) as conn:
            assert not conn.execute("SELECT 1 FROM submission_receipts").fetchone()

        # Repeat the same timing with the caller explicitly accepting an open child.
        paused = goldbach_policy.snapshot(svc.db)["value"]
        goldbach_policy.update(svc.db, paused, dict(paused, enabled=True))
        assert sync.reconcile(svc, config)["focused"] == ["L-first"]
        args["keep_fallback"] = "open"
        receipt = success(base, keys["bob"], "submit_skeleton", **args)
        assert receipt["ok"] and receipt["submission_id"] == "split"
        assert receipt["kept_claim"] is None and receipt["keep_status"] == "OPEN"
        assert receipt["keep_reason"] == sync.STANDBY
        monkeypatch.setattr(svc.verifier, "verify", lambda *a, **kw: pytest.fail("replay compiled"))
        assert success(base, keys["bob"], "submit_skeleton", **args) == receipt
        overview = svc.get_task_overview("L-first")
        hole, = receipt["holes"]
        assert overview["status"] == sync.STANDBY
        assert {n["node_id"]: n["status"] for n in overview["nodes"]} == {
            lease["node_id"]: "DECOMPOSED", hole["node_id"]: "OPEN"}
        assert not success(base, keys["bob"], "claim_next_node", agent_id="bob", model_id=MODEL)["dispatched"]


@pytest.mark.parametrize("invalid_state", [None, [], {"gap": []}])
def test_malformed_checkout_allows_other_target_and_next_round(tmp_path, monkeypatch, invalid_state):
    gateway_gap = sync.gateway_gap
    config, proved = desk(tmp_path, monkeypatch, ["L-first", "L-next"])
    checkout = tmp_path / "L-first"
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    lease = checkout / ".git/goldbach-lease.json"
    lease.write_text(json.dumps(invalid_state))
    catalogue = sync.official

    def official(tool, cwd, action, *args):
        if action == "status":
            assert cwd == checkout
            return json.dumps(dict(state="working", kind="prove", gap="L-first"))
        return catalogue(tool, cwd, action, *args)

    def read_checkout(tool, key, path, service, **kw):
        return gateway_gap(tool, key, path, service) if key == "L-first" else public_gap(gap(key))

    monkeypatch.setattr(sync, "gateway_gap", read_checkout)
    monkeypatch.setattr(sync, "official", official)
    with mock_service(tmp_path / "host.db") as svc:
        report = sync.reconcile(svc, config)
        assert report["focused"] == ["L-next"] and len(report["errors"]) == 1
        proved["L-next"] = True
        lease.write_text(json.dumps({"gap": gap("L-first")}))
        assert sync.reconcile(svc, config) == dict(focused=["L-first"], retired=["L-next"], errors=[])
        lease.write_text(json.dumps(invalid_state))
        report = sync.reconcile(svc, config)
        assert report["focused"] == ["L-first"] and len(report["errors"]) == 1


def test_first_claim_checks_existing_contract_before_contacting_claim_endpoint(tmp_path, monkeypatch):
    from io import BytesIO
    from types import SimpleNamespace
    from urllib.parse import parse_qs, urlsplit

    official_target = sync.official_target
    gateway_gap = sync.gateway_gap
    config, _ = desk(tmp_path, monkeypatch, ["L-first", "L-next"])
    for target in config["targets"]:
        subprocess.run(["git", "init", "-q", target["checkout"]], check=True)

    calls = []
    catalogue = sync.official

    def detail(url, timeout):
        key, = parse_qs(urlsplit(url).query)["lemma"]
        calls.append(("detail", key))
        return BytesIO(json.dumps(dict(gap(key), proved=False)).encode())

    monkeypatch.setattr(sync, "official_target", official_target)

    def official(tool, cwd, action, *args):
        if action == "catalogue-status":
            return catalogue(tool, cwd, action, *args)
        calls.append((action, cwd.name))
        if action == "claim":
            (cwd / ".git/goldbach-lease.json").write_text(json.dumps({"gap": gap(cwd.name)}))
            return ""
        assert action == "status"
        return json.dumps(dict(gap=cwd.name, kind="prove", state="working"))

    monkeypatch.setattr(sync, "official", official)
    monkeypatch.setattr(sync, "gateway_gap", gateway_gap)
    with mock_service(tmp_path / "host.db") as svc:
        def create_conflict_during_lookup(url, timeout):
            if url.endswith("L-first"):
                svc.create_task(**dict(public_gap(gap("L-first")), frozen_statement="False"), owner_planner="operator")
            return detail(url, timeout)

        monkeypatch.setattr(sync, "build_opener", lambda handler: SimpleNamespace(open=create_conflict_during_lookup))
        svc.create_task(**public_gap(gap("L-next")), owner_planner="operator")
        report = sync.reconcile(svc, config)
        assert report["focused"] == ["L-next"] and len(report["errors"]) == 1
        assert calls == [("detail", "L-first"), ("detail", "L-next"), ("claim", "L-next"), ("status", "L-next")]
        assert not (tmp_path / "L-first/.git/proofmesh-claim-L-first").exists()


def test_replan_after_paused_proof_merges_waits_for_reselection(tmp_path, monkeypatch):
    from proofmesh import goldbach_policy

    config, _ = desk(tmp_path, monkeypatch, ["L-first"])
    path = tmp_path / "host.db"
    with mock_service(path) as svc:
        sync.reconcile(svc, config)
        lease = svc.claim_next_node("bob", model_id=MODEL)
        policy = goldbach_policy.snapshot(svc.db)["value"]
        paused = dict(policy, enabled=False)
        goldbach_policy.update(svc.db, policy, paused)
        sync.reconcile(svc, config)
        assert svc.submit_proof(lease["node_id"], "bob", "by trivial")["ok"]
        assert svc.get_task_overview("L-first")["status"] == "MERGED"

    with mock_service(path) as svc:
        with authenticated_as("planner", "operator"):
            svc.replan_node(lease["node_id"], child_specs=[dict(node_id="step", statement="True"),
                            dict(node_id="second", statement="True")], glue_proof="by exact step")
        assert svc.get_task_overview("L-first")["status"] == sync.STANDBY
        assert not svc.claim_next_node("alice", model_id=MODEL)["dispatched"]
        with pytest.raises(ValueError, match="not open"):
            svc.claim_node("step", "alice", model_id=MODEL)
        goldbach_policy.update(svc.db, paused, policy)
        assert sync.reconcile(svc, config)["focused"] == ["L-first"]
        assert svc.claim_node("step", "alice", model_id=MODEL)["node_id"] == "step"


def test_proof_fallback_when_research_claim_is_absent_from_tools(tmp_path):
    from test_mcp_and_merger import http, rpc
    from test_v02_ops import team_server
    from test_v03_planner_and_flex import success
    from test_v20a_multi_planner_dispatch import roster, task

    keys, tokens = roster(lead="planner", alice="prover")
    with mock_service(tmp_path / "host.db") as svc, team_server(svc, tokens) as base:
        success(base, keys["lead"], "create_task", **task("toy"))
        listing = json.loads(http(base, "/mcp", rpc("tools/list"), keys["alice"])[1])
        names = {tool["name"] for tool in listing["result"]["tools"]}
        assert "claim_next_exploration" not in names and "claim_next_node" in names
        claim = success(base, keys["alice"], "claim_next_node", agent_id="alice:research", task_ids=["toy"], model_id=MODEL)
        assert claim["dispatched"] and claim["task_id"] == "toy"


@pytest.mark.parametrize("pause_during_check", [False, True])
def test_planner_can_approve_pending_replan_while_focus_paused(real_service, monkeypatch, pause_during_check):
    from test_v02_ops import team_server
    from test_v20a_multi_planner_dispatch import roster
    from test_v23_invites_and_hot_tokens import request

    svc = real_service
    goal = public_gap(dict(gap("L-first"), imports=[]))
    with authenticated_as("admin", "operator"), svc.db.transaction() as conn:
        sync.activate(conn, svc, "L-first", goal, "operator")
    root, = svc.get_task_overview("L-first")["nodes"]
    with authenticated_as("prover", "alice"):
        proposal = svc.propose_replan(root["node_id"], "by exact step", "Prove the intermediate step",
                                      [dict(node_id="step", statement="True")])["proposal"]

    def pause():
        with svc.db.transaction() as conn:
            sync.pause_unselected(conn, {})

    if pause_during_check:
        verify = svc.verifier.verify

        def verify_then_pause(*args, **kwargs):
            result = verify(*args, **kwargs)
            pause()
            return result

        monkeypatch.setattr(svc.verifier, "verify", verify_then_pause)
    else:
        pause()

    keys, tokens = roster(operator="planner", other="planner")
    path = f"/api/tasks/L-first/proposals/{proposal['proposal_id']}/review"
    approval = {"decision": "approve", "small_case": "True.intro proves step : True.",
                "review_note": "The checked child supplies the root proof."}
    with team_server(svc, tokens, allow_agent_approve_replan=True) as base:
        assert request(base, path, approval, keys["other"])[0] == 403
        status, result = request(base, path, approval, keys["operator"])
    assert status == 200, result
    assert result["proposal"]["status"] == "APPROVED"
    assert result["task"]["status"] == sync.STANDBY
    assert not svc.claim_next_node("bob", model_id=MODEL)["dispatched"]
    with authenticated_as("admin", "operator"), svc.db.transaction() as conn:
        sync.activate(conn, svc, "L-first", goal, "operator")
    assert svc.claim_node("step", "bob", model_id=MODEL)["node_id"] == "step"


@pytest.mark.skipif(os.name != "posix", reason="Unix permission modes")
def test_focus_exchange_follows_shared_database_permissions(tmp_path):
    from proofmesh import goldbach_policy
    from proofmesh.local_config import write_private_json

    with mock_service(tmp_path / "host.db") as svc:
        db = svc.db
        db.path.chmod(0o660)
        pool = goldbach_policy.sidecar(db, "pool")
        policy = goldbach_policy.sidecar(db, "policy")
        write_private_json(pool, {"focus_limit": 2, "ids": ["L-first"]})
        # An unchanged pool previously published with 0600 must become readable too.
        goldbach_policy.publish_pool(db, 2, ["L-first"])
        assert stat.S_IMODE(pool.stat().st_mode) == 0o640
        goldbach_policy.publish_pool(db, 1, ["L-second"])
        current = goldbach_policy.snapshot(db)["value"]
        goldbach_policy.update(db, current, dict(current, mode="manual", task_ids=["L-second"]))
        for path in (pool, policy):
            assert stat.S_IMODE(path.stat().st_mode) == 0o640
            assert path.stat().st_gid == db.path.stat().st_gid
        db.path.chmod(0o600)
        assert goldbach_policy.snapshot(db)["value"]["task_ids"] == ["L-second"]
        assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in (pool, policy))


def test_unreadable_focus_pool_keeps_admin_overview_available(tmp_path, monkeypatch):
    from proofmesh import goldbach_policy
    from test_v02_ops import team_server
    from test_v20a_multi_planner_dispatch import roster
    from test_v23_invites_and_hot_tokens import request

    keys, tokens = roster(operator="admin")
    with mock_service(tmp_path / "host.db") as svc, team_server(svc, tokens) as base:
        goldbach_policy.publish_pool(svc.db, 1, ["L-first"])
        read_json = goldbach_policy.read_json

        def deny_pool(db, name, default):
            if name == "pool":
                raise PermissionError("pool unreadable")
            return read_json(db, name, default)

        with monkeypatch.context() as m:
            m.setattr(goldbach_policy, "read_json", deny_pool)
            status, overview = request(base, "/api/admin/overview", token=keys["operator"])
        focus = overview["config"]["goldbach_focus"]
        assert status == 200 and focus["error"] and not focus["editable"]
        assert overview["config"]["controls"] and "online" in overview["live"]
        status, overview = request(base, "/api/admin/overview", token=keys["operator"])
        assert status == 200 and overview["config"]["goldbach_focus"]["candidates"] == ["L-first"]


def official_claim_desk(tmp_path, monkeypatch, gaps, *, public_imports=True):
    gateway_gap = sync.gateway_gap
    config, _ = desk(tmp_path, monkeypatch, list(gaps))
    for target in config["targets"]:
        subprocess.run(["git", "init", "-q", target["checkout"]], check=True)
    catalogue = sync.official
    claims = []

    def official(tool, checkout, action, *args):
        if action == "catalogue-status":
            return catalogue(tool, checkout, action, *args)
        if action == "claim":
            assert args == (checkout.name, "--problem", "goldbach")
            claims.append(checkout.name)
            (checkout / ".git/goldbach-lease.json").write_text(json.dumps({"gap": gaps[checkout.name]}))
            return ""
        assert action == "status" and args == ("--json",)
        return json.dumps(dict(gap=checkout.name, kind="prove", state="working"))

    monkeypatch.setattr(sync, "official", official)
    monkeypatch.setattr(sync, "gateway_gap", gateway_gap)

    def detail(key, *, proved):
        public = gaps[key].copy()
        if not public_imports:
            public.pop("imports")
        return public

    monkeypatch.setattr(sync, "official_target", detail)
    return config, claims


@pytest.mark.parametrize(("legacy", "public_imports"), [(False, True), (False, False), (True, False)])
def test_uncompilable_root_yields_slot_to_next_candidate(real_service, tmp_path, monkeypatch, legacy, public_imports):
    import sqlite3

    svc = real_service
    gaps = {key: dict(gap(key), imports=[], statement=statement) for key, statement in
            (("L-bad", "ProofMeshMissingDecl = 0"), ("L-good", "True"))}
    config, claims = official_claim_desk(tmp_path, monkeypatch, gaps, public_imports=public_imports)

    if legacy:
        with authenticated_as("admin", "operator"), svc.db.transaction() as conn:
            sync.activate(conn, svc, "L-bad", public_gap(gaps["L-bad"]), "operator")
        root, = svc.get_task_overview("L-bad")["nodes"]
        with pytest.raises(ValueError, match="frozen template"):
            svc.claim_node(root["node_id"], "alice", model_id=MODEL)
        assert svc.get_task_overview("L-bad")["nodes"][0]["status"] == "NEEDS_REPLAN"

    verify = svc.verifier.verify_template

    def check_without_write_lock(source, *args, **kwargs):
        if legacy:
            assert "ProofMeshMissingDecl" not in source  # The Host has already rejected this root.
        probe = sqlite3.connect(svc.db.path, timeout=0)
        try:
            probe.execute("BEGIN IMMEDIATE")
        finally:
            probe.close()
        return verify(source, *args, **kwargs)

    monkeypatch.setattr(svc.verifier, "verify_template", check_without_write_lock)
    report = sync.reconcile(svc, config)
    assert report["focused"] == ["L-good"]
    assert len(report["errors"]) == 1 and "ProofMeshMissingDecl" in report["errors"][0]
    if legacy:
        assert svc.get_task_overview("L-bad")["status"] == sync.STANDBY
    else:
        assert [task["task_id"] for task in svc.list_tasks()] == ["L-good"]
    assert svc.claim_next_node("bob", model_id=MODEL)["task_id"] == "L-good"
    assert sync.reconcile(svc, config)["focused"] == ["L-good"]
    assert claims == (["L-good"] if public_imports or legacy else ["L-bad", "L-good"])


def test_planner_repairs_rejected_root_before_gateway_reselection(real_service, tmp_path, monkeypatch):
    from proofmesh.service import ProofMeshService

    gateway = real_service
    host = ProofMeshService(gateway.db, gateway.verifier)
    key = "L-repair"
    target = dict(gap(key), imports=["FocusFixture"], statement="FocusFixture.value = 1")
    config, claims = official_claim_desk(tmp_path, monkeypatch, {key: target})
    lib = tmp_path / ".lake/build/lib/lean"
    lib.mkdir(parents=True, exist_ok=True)

    def build_dependency(source):
        (tmp_path / "FocusFixture.lean").write_text(source, encoding="utf-8")
        subprocess.run([Path(host.verifier.lean_bin) / "lean", "-o", lib / "FocusFixture.olean",
                        "FocusFixture.lean"], cwd=tmp_path, check=True, timeout=30)

    definition = "def FocusFixture.value : Nat := 1"
    build_dependency(definition)
    assert sync.reconcile(gateway, config) == dict(focused=[key], retired=[], errors=[])
    root, = host.get_task_overview(key)["nodes"]
    node_id = root["node_id"]
    build_dependency("def FocusFixture.other : Nat := 1")
    with pytest.raises(sync.InvalidFrozenTemplate):
        host.claim_node(node_id, "alice", model_id=MODEL)
    assert sync.reconcile(gateway, config)["focused"] == []
    assert host.get_task_overview(key)["status"] == sync.STANDBY
    with authenticated_as("planner", "other"), pytest.raises(PermissionError):
        host.replan_node(node_id)
    with authenticated_as("planner", "operator"):
        with pytest.raises(sync.InvalidFrozenTemplate):
            host.replan_node(node_id)
        build_dependency(definition)
        repaired = host.replan_node(node_id)
    assert repaired["status"] == sync.STANDBY and repaired["nodes"][0]["status"] == "OPEN"
    with authenticated_as("planner", "operator"), pytest.raises(ValueError, match="requires an active node"):
        host.replan_node(node_id)
    assert not host.claim_next_node("alice", model_id=MODEL)["dispatched"]
    assert sync.reconcile(gateway, config) == dict(focused=[key], retired=[], errors=[])
    assert host.claim_next_node("alice", model_id=MODEL)["node_id"] == node_id
    assert claims == [key]


def test_proof_only_focus_survives_checkout_outage_across_restart(tmp_path, monkeypatch):
    config, claims = official_claim_desk(tmp_path, monkeypatch, {k: gap(k) for k in ("L-current", "L-spare")})
    path = tmp_path / "team.db"
    with mock_service(path) as svc, authenticated_as("admin", "operator"):
        svc.create_task(**public_gap(gap("L-current")), owner_planner="operator")
        svc.update_task_policy("L-current", exploration_enabled=False)
        assert sync.reconcile(svc, config)["focused"] == ["L-current"]
        assert not svc.db.conn.execute("SELECT 1 FROM explorations").fetchone()
        assert claims == ["L-current"]

    (tmp_path / "L-current").rename(tmp_path / "offline")
    with mock_service(path) as svc, authenticated_as("admin", "operator"):
        report = sync.reconcile(svc, config)
        assert report["focused"] == ["L-current"] and report["errors"]
        assert claims == ["L-current"]
        assert not (tmp_path / "L-spare/.git/proofmesh-claim-L-spare").exists()
        assert svc.claim_next_node("operator:proof", model_id=MODEL)["task_id"] == "L-current"
        svc.update_task_policy("L-current", dispatch_enabled=False)
        assert sync.reconcile(svc, config)["focused"] == ["L-spare"]
        assert claims == ["L-current", "L-spare"]
        svc.update_task_policy("L-current", dispatch_enabled=True)
        assert sync.reconcile(svc, config)["focused"] == ["L-spare"]
        assert claims == ["L-current", "L-spare"]


def upstream_verdict(monkeypatch, key, *, proved=False, claims_closed=False):
    entry = dict(id=key, proved=proved, claims_closed=claims_closed)
    official = sync.official

    def with_catalogue(tool, checkout, action, *args):
        if action == "catalogue-status":
            return json.dumps({"gaps": [entry]})
        return official(tool, checkout, action, *args)

    monkeypatch.setattr(sync, "official", with_catalogue)
    return entry


@pytest.mark.parametrize("closed_in", ["catalogue", "detail"])
def test_closed_claims_defer_first_attempt_and_keep_working_receipt(tmp_path, monkeypatch, closed_in):
    from io import BytesIO
    from types import SimpleNamespace

    key = "L-current"
    target = sync.official_target
    config, claims = official_claim_desk(tmp_path, monkeypatch, {key: gap(key)})
    entry = upstream_verdict(monkeypatch, key, claims_closed=closed_in == "catalogue")
    detail = dict(gap(key), proved=False, claims_closed=closed_in == "detail")
    monkeypatch.setattr(sync, "official_target", target)
    monkeypatch.setattr(sync, "build_opener", lambda _: SimpleNamespace(
        open=lambda url, timeout: BytesIO(json.dumps(detail).encode())))
    with mock_service(tmp_path / "host.db") as svc:
        for _ in range(2):
            assert sync.reconcile(svc, config) == dict(focused=[], retired=[], errors=[])
        assert claims == [] and not (tmp_path / key / ".git" / ("proofmesh-claim-" + key)).exists()
        entry["claims_closed"] = detail["claims_closed"] = False
        assert sync.reconcile(svc, config)["focused"] == [key]
        proof = svc.claim_next_node("bob", model_id=MODEL)
        entry["claims_closed"] = detail["claims_closed"] = True
        assert sync.reconcile(svc, config)["focused"] == [key]
        svc.renew_lease(proof["node_id"], "bob")
        assert claims == [key]


def test_withdrawn_verdict_reselects_only_after_confirmation_and_new_lease(tmp_path, monkeypatch):
    from proofmesh import goldbach_policy

    key = "L-current"
    gaps = {key: gap(key)}
    config, claims = official_claim_desk(tmp_path, monkeypatch, gaps)
    entry = upstream_verdict(monkeypatch, key)
    path = tmp_path / "host.db"
    with mock_service(path) as svc:
        assert sync.reconcile(svc, config)["focused"] == [key]
        proof = svc.claim_next_node("bob", model_id=MODEL)
        with authenticated_as("prover", "alice"):
            research = svc.claim_next_exploration("alice")
        entry["proved"] = True
        assert sync.reconcile(svc, config) == dict(focused=[], retired=[key], errors=[])
        assert svc.get_task_overview(key)["status"] == sync.PROVED

    # The upstream closed the old assignment. Its one-shot claim marker is still on disk.
    (tmp_path / key / ".git/goldbach-lease.json").rename(tmp_path / "old-receipt.json")
    with mock_service(path) as svc:
        entry["proved"] = False
        gaps[key]["statement"] = "False"
        report = sync.reconcile(svc, config)
        assert report["errors"] and not report["focused"] and claims == [key]
        assert svc.get_task_overview(key)["status"] == sync.PROVED
        gaps[key]["statement"] = "True"
        policy = goldbach_policy.snapshot(svc.db)["value"]
        paused = dict(policy, enabled=False)
        goldbach_policy.update(svc.db, policy, paused)
        assert sync.reconcile(svc, config) == dict(focused=[], retired=[], errors=[])
        assert svc.get_task_overview(key)["status"] == sync.STANDBY and claims == [key]
        goldbach_policy.update(svc.db, paused, policy)
        for _ in range(2):
            assert sync.reconcile(svc, config) == dict(focused=[key], retired=[], errors=[])
        assert claims == [key, key] and svc.get_task_overview(key)["status"] == "ACTIVE"
        with pytest.raises(ValueError, match="active lease"):
            svc.renew_lease(proof["node_id"], "bob")
        fresh = svc.claim_next_node("bob", model_id=MODEL)
        assert fresh["lease_epoch"] > proof["lease_epoch"]
        with authenticated_as("prover", "alice"):
            with pytest.raises(PermissionError, match="active research lease"):
                svc.renew_exploration(research["work_id"], "alice", research["epoch"])
            assert svc.claim_next_exploration("alice")["work_id"] != research["work_id"]


@pytest.mark.parametrize(("dispatch", "research", "change_while_retired"), [
    (True, False, False), (False, True, False), (False, False, False), (True, True, True)])
def test_withdrawal_preserves_planner_policy(tmp_path, monkeypatch, dispatch, research, change_while_retired):
    key = "L-plan"
    config, proved = desk(tmp_path, monkeypatch, [key])
    with mock_service(tmp_path / "host.db") as svc, authenticated_as("admin", "operator"):
        svc.create_task(**public_gap(gap(key)), owner_planner="operator")
        svc.update_task_policy(key, dispatch_enabled=dispatch, exploration_enabled=research)
        sync.reconcile(svc, config)
        proved[key] = True
        assert sync.reconcile(svc, config)["retired"] == [key]
        if change_while_retired:
            dispatch = research = False
            svc.update_task_policy(key, dispatch_enabled=dispatch, exploration_enabled=research)
        proved[key] = False
        report = sync.reconcile(svc, config)
        assert report["focused"] == ([key] if dispatch or research else [])
        task = svc.get_task_overview(key)
        assert task["status"] == "ACTIVE" and task["dispatch_enabled"] == dispatch
        assert bool(svc.db.conn.execute("SELECT enabled FROM exploration_settings WHERE task_id=?", (key,)).fetchone()[0]) == research


def test_withdrawal_keeps_completed_local_proof(tmp_path, monkeypatch):
    key = "L-first"
    config, proved = desk(tmp_path, monkeypatch, [key])
    with mock_service(tmp_path / "host.db") as svc:
        sync.reconcile(svc, config)
        proof = svc.claim_next_node("bob", model_id=MODEL)
        svc.submit_proof(proof["node_id"], "bob", "by trivial")
        merged = svc.get_merged_proof(key)
        proved[key] = True
        assert sync.reconcile(svc, config)["retired"] == [key]
        proved[key] = False
        assert sync.reconcile(svc, config) == dict(focused=[], retired=[], errors=[])
        assert svc.get_task_overview(key)["status"] == "MERGED"
        assert svc.get_merged_proof(key)["merged_source"] == merged["merged_source"]


def test_legacy_retirement_keeps_policy_disabled_until_admin_enables_research(tmp_path, monkeypatch):
    key = "L-first"
    config, _ = desk(tmp_path, monkeypatch, [key])
    with mock_service(tmp_path / "host.db") as svc, authenticated_as("admin", "operator"):
        sync.reconcile(svc, config)
        old = svc.claim_next_exploration("operator")
        # Reproduce the stored state from before retirement recorded the local phase.
        svc.update_task_policy(key, dispatch_enabled=False, exploration_enabled=False)
        with svc.db.transaction() as conn:
            conn.execute("UPDATE tasks SET status=? WHERE task_id=?", (sync.PROVED, key))
        assert sync.reconcile(svc, config) == dict(focused=[], retired=[], errors=[])
        assert not svc.get_task_overview(key)["dispatch_enabled"]
        assert not svc.claim_next_exploration("operator")["dispatched"]
        svc.update_task_policy(key, exploration_enabled=True)
        assert sync.reconcile(svc, config)["focused"] == [key]
        assert not svc.claim_next_node("operator", model_id=MODEL)["dispatched"]
        assert svc.claim_next_exploration("operator")["work_id"] != old["work_id"]
