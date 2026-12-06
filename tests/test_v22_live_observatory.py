"""Host observatory contracts, including public/private projections of the same state."""

import json
import secrets
import time
from contextlib import closing
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from proofmesh import cli, server
from proofmesh.local_config import discover_local_verifier_env
from proofmesh.db import ProofMeshDB, touch_presence
from proofmesh.server import ProofMeshHTTPServer
from proofmesh.service import ProofMeshService, authenticated_as
from proofmesh.verifier import Verifier
from proofmesh.verifier_pool import RemoteVerifier
from test_mcp_and_merger import http, rpc
from test_v02_ops import team_server
from test_v03_planner_and_flex import success
from test_v20a_multi_planner_dispatch import roster, task


@pytest.fixture
def svc(tmp_path, monkeypatch):
    monkeypatch.delenv("PROOFMESH_PUBLIC_DASHBOARD", raising=False)
    monkeypatch.delenv("PROOFMESH_L2_IMAGE", raising=False)
    with closing(ProofMeshDB(tmp_path / "live.db")) as db:
        yield ProofMeshService(db, Verifier("mock"))


def snapshot(base, token=None):
    return json.loads(http(base, "/api/cluster/live", token=token)[1])


def test_live_roles_counters_activity_and_worker_ranking(svc):
    keys, tokens = roster(alice="planner", lead="admin", bob="prover", gpu="verifier")
    tokens[keys["alice"]]["roles"] = ["verifier", "planner"]
    svc.create_task(**task("done"))
    svc.claim_node("doneRoot", "bob:draft", model_id="gpt-5.4", harness="codex")
    svc.save_checkpoint("doneRoot", "bob:draft", "by trivial", release=True, input_tokens=4)
    svc.claim_next_node("kim", model_id="gpt-5.4", harness="cursor")
    assert not svc.verify_draft("doneRoot", "kim", "by fail")["ok"]
    assert svc.submit_proof("doneRoot", "kim", "by trivial", input_tokens=10, output_tokens=8)["ok"]
    svc.create_task(**task("open"))
    svc.claim_node("openRoot", "old:window", harness="codex", model_id="gpt-5.4")
    with svc.db.transaction() as conn:
        conn.execute("UPDATE member_presence SET last_seen_at=0 WHERE member_key='old'")
        conn.execute("UPDATE contribution_sessions SET active_seconds=60")
        conn.execute("UPDATE verifications SET duration_ms=125")
        touch_presence(conn, "offline", role="planner", now=0)
    with team_server(svc, tokens) as base:
        http(base, "/api/tasks", task("planned"), keys["alice"])
    svc.verifier = RemoteVerifier(svc.db, "mock")
    for name, own in [("shared", False), ("personal", True), ("stale", False)]:
        svc.verifier.record_heartbeat(name, trusted=True, member_id="gpu", backend="mock", max_concurrency=3,
                                      active_jobs=1, capabilities={"only_own": own})
    with svc.db.transaction() as conn:
        conn.execute("UPDATE verifier_workers SET jobs_completed=2,jobs_failed=1,total_compile_ms=240 WHERE worker_id='shared'")
        conn.execute("UPDATE verifier_workers SET last_heartbeat_at=0,jobs_completed=99 WHERE worker_id='stale'")
    with team_server(svc, tokens) as base:
        success(base, keys["lead"], "get_leaderboard")
        success(base, keys["bob"], "list_open_nodes", task_id="planned")
        data = snapshot(base, keys["lead"])
    online = data["online"]
    assert online["window_seconds"] == 300 and online["total_nodes"] == 6
    assert online["role_counts"] == {"planner": 1, "prover": 3, "verifier": 2, "researcher": 0}
    assert online["planners"]["count"] == 1
    assert [(p["member"], p["roles"]) for p in online["planners"]["members"]] == [
        ("alice", ["planner", "verifier"])]
    assert online["provers"]["count"] == 3 and online["provers"]["active_leased_nodes"] == 1
    members = {p["member"]: p for p in online["provers"]["members"]}
    assert members["old"]["leased_nodes"] == 1 and members["bob"]["model_id"] == "gpt-5.4"
    assert members["bob"]["harness"] == "codex" and members["bob"]["last_action"] == "list_open_nodes"
    v = online["verifiers"]
    assert (v["online_workers"], v["total_workers"], v["busy_slots"], v["total_slots"]) == (2, 3, 2, 6)
    runtime = data["runtime"]
    assert runtime["server_time"] >= runtime["host_started_at"] and runtime["uptime_seconds"] >= 0
    assert (runtime["total_active_minutes"], runtime["total_compile_seconds"]) == (3, 0.25)
    assert (runtime["verify_runs_passed"], runtime["verify_runs_total"], runtime["verify_pass_rate_pct"]) == (1, 2, 50)
    assert data["tokens"] == dict(self_reported_total=22, self_reported_input=14, self_reported_output=8)
    assert data["outcomes"] == dict(tasks_total=3, tasks_active=2, tasks_merged=1, tasks_preflight_passed=0,
                                    tasks_failed=0, verified_leaves=1, verified_lines=1, accepted_decompositions=0,
                                    assisted_handoffs=1, useful_replan_triggers=0, open_nodes=1,
                                    leased_nodes=1, needs_replan_nodes=0, pending_replan_proposals=0)
    board = data["leaderboards"]
    assert all(m["online"] for m in board["members"])
    assert [w["worker_id"] for w in board["verifiers"]] == ["shared", "personal", "stale"]
    assert board["verifiers"][0]["avg_compile_ms"] == 80 and board["verifiers"][1]["only_own"]
    assert board["models"][0]["model_id"] == "gpt-5.4"
    assert {h["harness"] for h in board["harnesses"]} == {"codex", "cursor"}
    recent = data["recent_activity"]
    assert [r["ok"] for r in recent["recent_verifications"]] == [True, False]
    assert [(c["outcome"], c["member_key"]) for c in recent["recent_completions"]] == [("VERIFIED", "kim")]
    tasks = {t["task_id"]: t for t in data["tasks_summary"]}
    assert tasks["planned"]["owner_planner"] == "alice" and tasks["done"]["verified_leaves"] == 1


def test_alerts_and_expiry_reconciliation(svc, checked_failure):
    svc.create_task(**task("parent", count=3))
    svc.claim_node("parent0", "expiring", model_id="gpt-5.4")
    svc.claim_node("parent1", "expired", model_id="gpt-5.4")
    for member, family in [("p", "gpt"), ("q", "claude")]:
        svc.claim_node("parent2", member, model_family=family, model_id="gpt-5.4")
        checked_failure(svc, "parent2")
        svc.report_failure("parent2", member, "STATEMENT_FALSE", "counterexample")
    svc.verifier = RemoteVerifier(svc.db, "mock")
    with svc.db.transaction() as conn:
        conn.execute("UPDATE nodes SET lease_expires_at=? WHERE node_id='parent0'", (time.time()+150,))
        conn.execute("UPDATE nodes SET lease_expires_at=0 WHERE node_id='parent1'")
        conn.execute("""INSERT INTO verification_jobs(job_id,kind,backend,source,created_at)
                        VALUES('waiting','L1','mock','private job source',0)""")
    data = svc.get_cluster_live(public=True)
    alerts = {a["code"]: a for a in data["alerts"]}
    assert {k: v["severity"] for k, v in alerts.items()} == dict(NEEDS_REPLAN="warn", VERIFIER_BACKLOG="bad",
                                                               EXPIRING_LEASES="info")
    assert "parent0" in alerts["EXPIRING_LEASES"]["message"] and "parent1" not in str(alerts)
    assert data["outcomes"]["open_nodes"] == data["outcomes"]["needs_replan_nodes"] == 1
    assert data["online"]["provers"]["active_leased_nodes"] == 1
    svc.verifier.record_heartbeat("online", trusted=True, backend="mock")
    assert "VERIFIER_BACKLOG" not in str(svc.get_cluster_live()["alerts"])


def test_public_projection_and_private_routes(svc):
    keys, tokens = roster(peer="prover", v="verifier", admin="admin")
    svc.create_task(**{**task("done"), "frozen_statement": "True /\\ True"})
    svc.claim_node("doneRoot", "peer", model_id="gpt-5.4")
    svc.submit_proof("doneRoot", "peer", "by exact And.intro trivial trivial")
    svc.create_task(**task("pending"))
    with svc.db.transaction() as conn:
        conn.execute("UPDATE tasks SET owner_planner=? WHERE task_id='pending'", (keys["admin"],))
    svc.claim_node("pendingRoot", "peer", model_id="gpt-5.4")
    svc.set_node_guidance("pendingRoot", "private planner advice")
    svc.save_checkpoint("pendingRoot", "peer", "by sorry -- private proof draft", note="private checkpoint")
    svc.report_failure("pendingRoot", "peer", "LOCAL_STUCK", "private strategy", lean_error_digest="private failure")
    with svc.db.transaction() as conn:
        conn.execute("UPDATE verifications SET lean_error_digest='private diagnostic',verifiable_fact='private fact'")
    with team_server(svc, tokens, public_dashboard=False) as base, pytest.raises(HTTPError) as denied:
        snapshot(base)
    assert denied.value.code == 401
    with team_server(svc, tokens) as base:
        for credential in (None, "pm_" + secrets.token_urlsafe()):
            public = snapshot(base, credential)
            assert public["leaderboards"]["members"] and public["outcomes"]["verified_leaves"] == 1
            encoded = json.dumps(public)
            for forbidden in ("statement", "merged_source", "planner_guidance", "draft_checkpoint", "negative_cache",
                              "lean_error_digest", "verifiable_fact", "lease_epoch", "lease_expires_at", "Bearer ",
                              "private ", "True /", "And.intro", *keys.values()):
                assert forbidden not in encoded
        assert "lean_error_digest" not in snapshot(base, keys["v"])["recent_activity"]["recent_verifications"][0]
        for key in (keys["peer"], keys["admin"]):
            assert snapshot(base, key)["recent_activity"]["recent_verifications"][0]["lean_error_digest"] == "private diagnostic"
        for path, payload in [("/api/tasks", None), ("/api/tasks/done/merged", None), ("/mcp", rpc("tools/list"))]:
            with pytest.raises(HTTPError) as denied:
                http(base, path, payload)
            assert denied.value.code == 401


def test_routes_and_cli(svc, tmp_path, capsys):
    keys, tokens = roster(ops="admin")
    svc.verifier = RemoteVerifier(svc.db, "mock")
    with team_server(svc, tokens) as base:
        for path in ("/", "/live", "/status"):
            code, body = http(base, path)
            page = body.decode()
            assert code == 200 and "innerHTML" not in page
            for label in ("验证记录", "在线节点", "任务工作台", "成员接入", "管理员发令牌参考命令",
                          "验证节点池", "本任务成员贡献", "全黑板成员贡献榜", "集群调度队列", "element('td', value)"):
                assert label in page
        for source in (["--db", str(tmp_path / "live.db")], ["--url", base, "--token", keys["ops"]]):
            assert cli.main(["live", *source, "--json"]) == 0
            data = json.loads(capsys.readouterr().out)
            assert data["online"]["verifiers"]["verifier_mode"] == "remote"
            assert data["runtime"]["verify_pass_rate_pct"] == 0
            assert cli.main(["live", *source]) == 0 and "ProofMesh Live" in capsys.readouterr().out


def test_tokenless_loopback_cli_keeps_private_live_projection(svc, capsys, monkeypatch):
    monkeypatch.delenv("PROOFMESH_TOKEN", raising=False)
    svc.create_task(**task("private", tags=["cli-diagnostic"]))
    with team_server(svc) as base:
        assert cli.main(["live", "--url", base, "--json"]) == 0
    snapshot_data = json.loads(capsys.readouterr().out)
    assert snapshot_data["tasks_summary"][0]["tags"] == ["cli-diagnostic"]


def test_tokenless_cli_obeys_team_dashboard_setting(svc, capsys, monkeypatch):
    monkeypatch.delenv("PROOFMESH_TOKEN", raising=False)
    _, tokens = roster(ops="admin")
    svc.create_task(**task("private", tags=["cli-diagnostic"]))
    with team_server(svc, tokens, public_dashboard=True) as base:
        assert cli.main(["live", "--url", base, "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["tasks_summary"][0]["tags"] == []
    with team_server(svc, tokens, public_dashboard=False) as base:
        assert cli.main(["live", "--url", base, "--json"]) != 0
        assert "401" in capsys.readouterr().err


def test_prover_activity_and_recent_limits(svc):
    svc.create_task(**task("tree"))
    svc.claim_next_node("ada:window", model_id="gpt-5.4", harness="codex")

    def last_action(model_id="gpt-5.4"):
        [member] = svc.get_cluster_live()["online"]["provers"]["members"]
        assert member["member"] == "ada" and member["model_id"] == model_id and member["harness"] == "codex"
        return member["last_action"]

    assert last_action() == "claim_next_node"
    svc.renew_lease("treeRoot", "ada:window")
    assert last_action() == "renew_lease"
    for _ in range(13):
        svc.verify_draft("treeRoot", "ada:window", "by trivial")
    assert last_action() == "verify_draft"
    svc.save_checkpoint("treeRoot", "ada:window", "by trivial")
    assert last_action() == "save_checkpoint"
    svc.report_failure("treeRoot", "ada:window", "LOCAL_STUCK", "try splitting")
    assert last_action() == "report_failure"
    # An unnamed single bearer token attributes activity to the canonical prover identity.
    shared = "pm_" + secrets.token_urlsafe()
    with team_server(svc, token=shared) as base:
        success(base, shared, "claim_node", node_id="treeRoot", agent_id="ada:next", model_id="gpt-6-sol")
        assert last_action("gpt-6-sol") == "claim_node"
        success(base, shared, "submit_refinement", node_id="treeRoot", agent_id="ada:next",
                child_specs=[{"node_id": n, "statement": "True"} for n in ("left", "right")],
                glue_proof="by exact left")
    assert last_action("gpt-6-sol") == "submit_refinement"
    for node in ("left", "right"):
        svc.claim_node(node, "ada", model_id="gpt-5.4")
        svc.submit_proof(node, "ada", "by trivial")
    assert last_action() == "submit_proof"
    assert not svc.claim_next_node("ada", model_id="gpt-5.4")["dispatched"]
    data = svc.get_cluster_live(public=True)
    assert data["outcomes"]["accepted_decompositions"] == 1
    recent = data["recent_activity"]
    assert len(recent["recent_verifications"]) == 12
    assert [row["run_id"] for row in recent["recent_verifications"]] == list(range(16, 4, -1))
    assert [row["outcome"] for row in recent["recent_completions"]] == ["VERIFIED", "VERIFIED", "DECOMPOSED"]


def test_old_lease_activity_preserves_current_presence_identity(svc):
    svc.create_task(**task("tree"))
    svc.claim_node("treeRoot", "ada:old", model_id="gpt-5.4", harness="codex")
    assert not svc.claim_next_node("ada:new", model_id="gpt-6.2-astra", harness="cursor")["dispatched"]

    for action in (
        lambda: svc.renew_lease("treeRoot", "ada:old"),
        lambda: svc.verify_draft("treeRoot", "ada:old", "by trivial"),
        lambda: svc.save_checkpoint("treeRoot", "ada:old", "by trivial"),
        lambda: svc.report_failure("treeRoot", "ada:old", "LOCAL_STUCK", "try a different route"),
    ):
        action()
        [member] = svc.get_cluster_live()["online"]["provers"]["members"]
        assert (member["model_id"], member["harness"]) == ("gpt-6.2-astra", "cursor")

    assert member["last_action"] == "report_failure"
    with svc.db.transaction(write=False) as conn:
        [session] = conn.execute(
            "SELECT model_id FROM contribution_sessions WHERE node_id='treeRoot'").fetchall()
    assert session["model_id"] == "gpt-5.4"


def test_public_snapshot_cache_default_and_scope(svc, monkeypatch):
    monkeypatch.setenv("PROOFMESH_PUBLIC_DASHBOARD", "1")
    monkeypatch.delenv("PROOFMESH_PUBLIC_LIVE_CACHE_SECONDS", raising=False)
    keys, tokens = roster(peer="prover", worker="verifier")
    calls = []
    live = svc.get_cluster_live
    def counted(*, host_started_at, public):
        calls.append(public)
        return live(host_started_at=host_started_at, public=public)
    monkeypatch.setattr(svc, "get_cluster_live", counted)
    now = time.monotonic()
    monkeypatch.setattr(server, "time", SimpleNamespace(monotonic=lambda: now, time=time.time))
    with team_server(svc, tokens) as base:
        anonymous = snapshot(base)
        # Anonymous readers share one redacted snapshot instead of one write transaction each.
        assert snapshot(base) == anonymous and calls == [True]
        snapshot(base, keys["peer"])
        snapshot(base, keys["worker"])
        # Authenticated members, verifier roles included, always read current state.
        assert calls == [True, False, True]
    with ProofMeshHTTPServer(("127.0.0.1", 0), svc, tokens=tokens) as defaulted:
        assert defaulted.public_live_cache_seconds == 2
    with ProofMeshHTTPServer(("127.0.0.1", 0), svc, tokens=tokens, public_live_cache_seconds=0) as disabled:
        assert disabled.public_live_cache_seconds == 0


def test_chromium_tabs_and_safe_invites(svc):
    import os
    from pathlib import Path
    import shutil
    import subprocess

    node = shutil.which("node")
    cache = Path.home() / ".cache/ms-playwright"
    binary = os.getenv("PROOFMESH_TEST_CHROMIUM") or next(cache.glob(
        "chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell"), None)
    if not (node and binary) or subprocess.run(
            [node, "-e", "require.resolve('playwright')"], capture_output=True).returncode:
        pytest.skip("optional browser check requires local Chromium, Node and Playwright")
    from proofmesh import goldbach_policy
    initial = goldbach_policy.snapshot(svc.db)["value"]
    goldbach_policy.update(svc.db, initial, dict(initial, mode="manual", task_ids=["L-temporarily-absent"]))
    goldbach_policy.publish_pool(svc.db, 3, ["L-demo-one", "L-demo-two"])
    lean_bin = discover_local_verifier_env()["lean_bin"]
    if lean_bin:
        svc.verifier = Verifier("lean", lean_bin=lean_bin)
    svc.metacognition_enabled = True
    remote = RemoteVerifier(svc.db, svc.verifier.backend)
    remote.record_heartbeat("browser-worker", trusted=True, backend=remote.backend, worker_version="2.6.0")
    keys, tokens = roster(ops="admin", lead="planner")
    member = '<b id="browser-injection">peer</b>'
    with authenticated_as("planner", "lead"):
        svc.create_task(**task("first"))
    claim = svc.claim_node("firstRoot", "author", model_id="gpt-6-sol")
    receipt = svc.submit_skeleton("firstRoot", "author", "by\n  have h : 0 = 0 := by sorry\n  trivial",
                                  lease_epoch=claim["lease_epoch"], submission_id="split")
    hole_id = receipt["holes"][0]["node_id"]
    svc.claim_node(hole_id, member, model_id="unknown-browser-model")
    with authenticated_as("admin", "ops"):
        svc.update_task_policy("first", exploration_enabled=True)
    with authenticated_as("planner", "lead"):
        wid, = svc.delegate_exploration("first", hole_id, "lead", ["Try a split"])["work_ids"]
        lease = svc.claim_exploration(wid, "lead", model_id="gpt-5.4")
        svc.submit_exploration_candidate(wid, "lead", lease["epoch"], "Review this candidate",
            [{"node_id": "step", "statement": "True"}], "by exact step")
    svc.create_task(**task("second", shared_prelude="abbrev BrowserImplication := True → True"))
    remote_service = ProofMeshService(svc.db, remote)
    with (team_server(svc, tokens, allow_agent_approve_replan=True) as base,
          team_server(remote_service, tokens, public_dashboard=False) as private_base):
        subprocess.run([node, str(Path(__file__).with_name("browser_observatory.cjs"))],
                       input=json.dumps(dict(base=base, privateBase=private_base, credential=keys["ops"], planner=keys["lead"],
                                             member=member, binary=str(binary), lean=bool(lean_bin))),
                       text=True, check=True, timeout=120)

def test_dashboard_responsive_contract():
    from proofmesh.dashboard import PAGE

    hero = PAGE.split('\n.overview-hero {', 1)[1].split('}', 1)[0]
    assert '100svh' in hero
    assert '100dvh' not in hero
    assert 'viewport-fit=cover' in PAGE
    assert 'position:sticky' in PAGE
    assert '@media(max-width:900px)' in PAGE
    assert 'min-width:680px' in PAGE
    assert 'prefers-reduced-motion' in PAGE
    assert 'max(12px,env(safe-area-inset-right)) 40px max(12px,env(safe-area-inset-left))' in PAGE
    assert '-webkit-overflow-scrolling:touch' in PAGE


def test_join_and_invite_prompts_mention_token_reporting():
    from proofmesh.dashboard import JOIN_PROMPT, PAGE, join_prompt

    prompt = join_prompt(False)
    assert 'Token 用量' in prompt
    for field in ('input_tokens', 'output_tokens', 'tokens_used'):
        assert field in prompt
    assert '不要估算' in prompt
    assert '不要重复填写' in prompt
    assert '上次成功上报' in prompt
    assert '不要每次从 claim 重新计算' in prompt
    assert 'publish_exploration' in prompt and '只填 tokens_used' in prompt
    assert 'Token 预算已暂停' in prompt
    assert '不要为通过校验而少报' in prompt and 'category="blocked"' not in prompt
    assert 'Token 用量' in JOIN_PROMPT
    assert '普通提交/检查点首次按 claim' in PAGE and '不要为通过校验而少报' in PAGE
    assert 'Token 预算已暂停' in PAGE
    assert '若代理已自动附带，不要重复填写' in PAGE
    assert '读不到留空，不要估算' in PAGE
