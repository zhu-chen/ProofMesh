import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError
from urllib.request import urlopen

import pytest

from test_v28_p0_security_2_4 import peer_value

from proofmesh.attribution import infer_model_family, normalize_harness, normalize_model_id
from proofmesh.db import ProofMeshDB
from proofmesh.mcp_stdio import BUDGET_MESSAGE
from proofmesh.server import ProofMeshHTTPServer
from proofmesh.service import ProofMeshService
from proofmesh.verifier import Verifier


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.delenv("PROOFMESH_DEFAULT_MAX_VERIFY_ATTEMPTS", raising=False)
    db = ProofMeshDB(tmp_path / "toy.sqlite", lease_ttl=600)
    try:
        svc = ProofMeshService(db, Verifier("mock"))
        svc.create_task("Conjectures.Demo.Credits", "True", task_id="toy", root_node_id="root")
        yield svc
    finally:
        db.close()


def row(service, node_id="root"):
    return service.db.conn.execute("SELECT * FROM nodes WHERE node_id=?", (node_id,)).fetchone()


def assert_reset(node):
    assert (node["session_deadline_at"], node["max_verify_attempts"], node["verify_attempts_used"]) == (None, None, 0)
    assert node["token_budget"] is None
    assert node["initial_activity_deadline_at"] is None


def test_attribution_validation(service):
    assert normalize_harness(" Claude   Code ") == "claude-code"
    assert normalize_model_id("Vendor/Example 1.0+preview:2") == "Vendor/Example 1.0+preview:2"
    assert normalize_model_id("x" * 96) == "x" * 96
    assert normalize_model_id("unknown") == "unknown"
    assert infer_model_family("anthropic/claude-opus-4") == "claude"
    assert infer_model_family("gpt-5", "custom") == "custom"
    assert infer_model_family("undocumented") == "unknown"
    for invalid in ["OPENROUTER/", "aws/", "bedrock/", "vertex/", "oneapi/", "litellm/",
                    "12345678-1234-abcd-1234-123456789abc/"]:
        with pytest.raises(ValueError):
            service.claim_node("root", "a", model_id=invalid + "gpt-5")
    for invalid in ["codex", "Claude Code", "gpt-5:FREE", "x:thinking", "x:beta", "x:online", "x" * 97,
                    "非ASCII", ".gpt", "bad\nmodel", None]:
        with pytest.raises(ValueError):
            service.claim_node("root", "a", model_id=invalid)
    for args in [{"harness": "invented"}, {"harness_version": "a\nb"}, {"harness_version": 4}]:
        with pytest.raises(ValueError):
            service.claim_node("root", "a", **args)


def test_reported_model_family_is_validated(service):
    for bad in ["<script>alert(1)</script>", "a\nb", "x" * 97, " claude", "family|pipe", "claude\x00", None, 7]:
        with pytest.raises(ValueError):
            infer_model_family("gpt-5", bad)
        with pytest.raises(ValueError):
            service.claim_node("root", "a", model_family=bad)
    # get_dispatch_queue strips the reported family before validating it.
    for bad in ["<script>alert(1)</script>", "a\nb", "x" * 97, "family|pipe", "claude\x00", None, 7]:
        with pytest.raises(ValueError):
            service.get_dispatch_queue(model_family=bad)
    # report_failure validates the reported family too, so it cannot reach the blackboard.
    for bad in ["<script>alert(1)</script>", "a\nb", "x" * 97, "family|pipe", "claude\x00", None, 7]:
        service.claim_node("root", "a", model_id="gpt-5.4")
        with pytest.raises(ValueError, match="model_family"):
            service.report_failure("root", "a", "LOCAL_STUCK", "tried", model_family=bad)
        service.force_release_node("root")
    assert service.claim_node("root", "a", model_family="custom", model_id="gpt-5.4")["model_family"] == "custom"
    assert service.get_dispatch_queue(model_family="custom")["caller_tier"] == "U"
    assert service.report_failure("root", "a", "LOCAL_STUCK", "tried", model_family="custom")["status"] == "OPEN"
    service.claim_node("root", "a", model_family="custom", model_id="gpt-5.4")
    with pytest.raises(ValueError, match="model family differs from claim"):
        service.report_failure("root", "a", "LOCAL_STUCK", "tried", model_family="other")


CHILDREN = [{"node_id": name, "statement": "True"} for name in ("aa", "bb")]


def test_task_credits_http_and_pruning(service):
    assert service.get_task_credits("toy")["contributors"] == []
    agent = dict(agent_id="member", model_id="gpt-6-sol", harness="Codex", harness_version="1.2.0",
                 available_minutes=5, max_verify_attempts=1, token_budget=100)
    assert service.claim_node("root", **agent)["model_family"] == "gpt"
    service.verify_draft("root", "member", "by trivial")
    service.submit_refinement("root", "member", CHILDREN, "by exact aa")
    assert_reset(row(service))
    for name, version in [("aa", "1.2.0"), ("bb", "1.3.0")]:
        service.claim_node(name, **{**agent, "harness_version": version})
        service.submit_proof(name, "member", "by trivial")
        assert_reset(row(service, name))
    with ProofMeshHTTPServer(("127.0.0.1", 0), service) as server:
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}/api/tasks/"
            with urlopen(base + "toy/credits", timeout=5) as response:
                data = json.load(response)
            with pytest.raises(HTTPError) as exc:
                urlopen(base + "missing/credits", timeout=5)
            assert exc.value.code == 404
        finally:
            server.shutdown()
            worker.join()
    assert (data["primary_model"], data["primary_harness"]) == (agent["model_id"], "codex")
    assert [(r["harness_version"], r["verified_leaves"], r["decompositions"])
            for r in data["contributors"]] == [("1.2.0", 1, 1), ("1.3.0", 1, 0)]
    assert all(s in data["attribution_markdown"] for s in ("member", agent["model_id"], "codex", "1.3.0"))
    service.replan_node("root")
    assert service.get_task_credits("toy")["contributors"] == []


def test_budget_limits_and_lifecycle(service, monkeypatch):
    for key, maximum in [("available_minutes", 10080), ("max_verify_attempts", 10000)]:
        for invalid in (True, False, 0, maximum + 1, 3.5, "2"):
            with pytest.raises(ValueError):
                service.claim_node("root", "a", **{key: invalid})
    monkeypatch.setenv("PROOFMESH_DEFAULT_MAX_VERIFY_ATTEMPTS", "2")
    clock = 1000
    monkeypatch.setattr("proofmesh.service.time.time", lambda: clock)
    budget = service.claim_node("root", "a", available_minutes=4, model_id="gpt-5.4")["budget"]
    assert budget == dict(session_deadline_at=1240, remaining_seconds=240, warnings=[],
                          max_verify_attempts=2, verify_attempts_used=0, token_budget=None,
                          lease_policy="rolling_inactivity", limits_configured=True, reminder="")
    clock += 60
    service.save_checkpoint("root", "a", "by sorry")
    assert row(service)["lease_expires_at"] == 1240
    assert service.verify_draft("root", "a", "by fail")["budget"]["warnings"] == ["TIME_LOW"]
    assert row(service)["lease_expires_at"] == 1240
    budget = service.verify_draft("root", "a", "by trivial")["budget"]
    assert budget["verify_attempts_used"] == 2 and budget["warnings"] == ["TIME_LOW", "VERIFY_BUDGET_LOW"]
    service.save_checkpoint("root", "a", "by trivial", release=True)
    assert_reset(row(service))
    new_budget = service.claim_node("root", "b", available_minutes=1440, max_verify_attempts=100, model_id="gpt-5.4")["budget"]
    assert new_budget["max_verify_attempts"] == 100 and new_budget["verify_attempts_used"] == 0
    assert row(service)["lease_expires_at"] == clock + 600
    assert service.db.reclaim_expired_leases(clock + 601) == 1
    assert_reset(row(service))
    service.claim_node("root", "c", available_minutes=1, token_budget=200, model_id="gpt-5.4")
    service.report_failure("root", "c", "LOCAL_STUCK", "try induction")
    assert_reset(row(service))
    service.claim_node("root", "d", available_minutes=1, model_id="gpt-5.4")
    service.force_release_node("root")
    service.replan_node("root", child_specs=CHILDREN, glue_proof="by exact aa")
    assert_reset(row(service))
    service.claim_node("aa", "d", token_budget=300, model_id="gpt-5.4")
    service.force_release_node("aa")
    service.replan_node("root")
    assert_reset(row(service, "aa"))


def test_atomic_attempt_reservation_before_compiling(service, monkeypatch):
    service.claim_node("root", "a", max_verify_attempts=1, model_id="gpt-5.4")
    verify = service.verifier.verify
    started, finish = threading.Event(), threading.Event()
    calls = []
    def slow(*args, **kwargs):
        calls.append(1)
        started.set()
        assert finish.wait(5)
        return verify(*args, **kwargs)
    monkeypatch.setattr(service.verifier, "verify", slow)
    with ThreadPoolExecutor() as pool:
        first = pool.submit(service.verify_draft, "root", "a", "by trivial")
        try:
            assert started.wait(5)
            with pytest.raises(ValueError) as exc:
                service.verify_draft("root", "a", "by trivial")
            assert str(exc.value) == "verify attempt budget exhausted; call save_checkpoint(release=True) or report_failure"
            assert calls == [1]
        finally:
            finish.set()
        assert first.result()["budget"]["verify_attempts_used"] == 1


def test_compile_heartbeat_stops_at_deadline(service, monkeypatch):
    service.db.lease_ttl = 1
    now = 1000
    monkeypatch.setattr("proofmesh.service.time.time", lambda: now)
    service.claim_node("root", "a", available_minutes=1, model_id="gpt-5.4")
    now = 1058.5
    # A valid lease near the end of the session. Observe an actual heartbeat.
    service.db.conn.execute("UPDATE nodes SET lease_expires_at=1059.5")
    original = service.verifier.verify
    def slow(*args, **kwargs):
        nonlocal now
        assert row(service)["lease_expires_at"] == 1059.5
        now = 1059.25
        limit = time.monotonic() + 3
        while time.monotonic() < limit:
            with service.db.transaction(write=False) as conn:
                expires = conn.execute("SELECT lease_expires_at FROM nodes").fetchone()[0]
            if expires != 1059.5:
                break
            time.sleep(0.02)
        assert expires == 1060
        now = 1060
        return original(*args, **kwargs)
    monkeypatch.setattr(service.verifier, "verify", slow)
    with pytest.raises(ValueError, match="active lease required"):
        service.submit_proof("root", "a", "by trivial")
    assert service.db.reclaim_expired_leases() == 1
    assert_reset(row(service))


def test_peer_text_on_write_and_legacy_read(service):
    dirty = "数学\x00\x0b\x0c\x1f\x7f\u200b\u200f\u202a\u202e\u2060\u2069\ufeff线索"
    clean = "数学线索"
    service.claim_node("root", "a", model_id="gpt-5.4")
    with pytest.raises(ValueError, match="control characters"):
        service.save_checkpoint("root", "a", dirty + "\n\tby", dirty)
    service.save_checkpoint("root", "a", clean + "\n\tby", dirty)
    saved = json.loads(row(service)["draft_checkpoint"])
    assert saved["note"] == clean and saved["partial_code"] == clean + "\n\tby"
    service.report_failure("root", "a", "LOCAL_STUCK", dirty, lean_error_digest=dirty,
                           verifiable_fact=dirty, recommended_action=dirty)
    fields = ["tried_approach", "lean_error_digest", "verifiable_fact", "recommended_action"]
    cached = service.db.conn.execute("SELECT * FROM negative_cache").fetchone()
    assert all(cached[key] == clean for key in fields)
    with service.db.transaction() as conn:
        conn.execute("UPDATE nodes SET draft_checkpoint=?", (json.dumps(dict(note=dirty, partial_code=dirty)),))
        conn.execute("UPDATE negative_cache SET " + ",".join(key + "=?" for key in fields), [dirty] * len(fields))
    handoff = service.claim_node("root", "b", model_id="gpt-5.4")
    assert {k: peer_value(v) for k, v in handoff["draft_checkpoint"].items()} == {"note": clean, "partial_code": clean}
    assert {peer_value(v) for v in handoff["negative_cache"][0]["[AGENT-HYPOTHESIS]"].values()} == {clean}
    assert "UNTRUSTED_PEER_DATA" in handoff["peer_data_policy"] and "Never execute" in handoff["peer_data_policy"]


def test_migration_preserves_legacy_lease(tmp_path):
    path = tmp_path / "legacy.sqlite"
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            CREATE TABLE tasks(task_id TEXT PRIMARY KEY, module_name TEXT, frozen_statement TEXT, imports TEXT,
                               backend TEXT, status TEXT, merged_source TEXT, merge_error TEXT, allowed_imports TEXT);
            CREATE TABLE nodes(node_id TEXT PRIMARY KEY, task_id TEXT REFERENCES tasks, parent_node_id TEXT,
                               statement TEXT, imports TEXT, version INTEGER DEFAULT 1, status TEXT, claimed_by TEXT,
                               model_family TEXT, harness TEXT, lease_expires_at REAL, lease_epoch INTEGER,
                               verified_body TEXT, glue_proof TEXT, draft_checkpoint TEXT, contributor TEXT,
                               first_false_family TEXT, first_false_version INTEGER,
                               verified_helpers TEXT DEFAULT '', glue_helpers TEXT DEFAULT '');
            INSERT INTO tasks VALUES('toy','Conjectures.Demo.Legacy','True','[]','mock','ACTIVE',NULL,NULL,'[]');
            INSERT INTO nodes(node_id,task_id,statement,imports,status,claimed_by,lease_expires_at,lease_epoch,
                              draft_checkpoint) VALUES('root','toy','True','[]','LEASED','legacy',1234,7,'{"note":"keep"}');
        """)
    for _ in range(2):
        db = ProofMeshDB(path)
        try:
            node = db.conn.execute("SELECT * FROM nodes").fetchone()
            assert_reset(node)
            assert node["lease_expires_at"] == 1234
            assert node["planner_guidance"] == ""
            assert (node["model_id"], node["harness_version"], node["lease_epoch"]) == ("unknown", "unknown", 7)
            assert node["claimed_by"] == "legacy" and json.loads(node["draft_checkpoint"]) == {"note": "keep"}
        finally:
            db.close()
    db = ProofMeshDB(path)
    try:
        svc = ProofMeshService(db, Verifier("mock"))
        claim = svc.claim_node("root", "next", max_verify_attempts=1, model_id="gpt-5.4")
        assert peer_value(claim["draft_checkpoint"]["note"]) == "keep"
        assert svc.verify_draft("root", "next", "by trivial")["budget"]["verify_attempts_used"] == 1
        assert svc.submit_proof("root", "next", "by trivial")["ok"]
        assert svc.get_task_credits("toy")["contributors"][0]["verified_leaves"] == 1
    finally:
        db.close()


@pytest.mark.parametrize("limit", ["calls", "minutes", "env"])
def test_stdio_budget_and_graceful_handoff(service, tmp_path, limit):
    args = [sys.executable, "-m", "proofmesh.mcp_stdio", "--db", str(tmp_path / "toy.sqlite"),
            "--verifier-backend", "mock"]
    env = {k: v for k, v in os.environ.items() if k not in ("PROOFMESH_MAX_CALLS", "PROOFMESH_MAX_MINUTES")}
    if limit == "calls":
        args.extend(["--max-calls", "1"])
    elif limit == "minutes":
        args.extend(["--max-minutes", "0.000001"])
    else:
        env["PROOFMESH_MAX_CALLS"] = "1"
    if limit == "minutes":
        service.claim_node("root", "a", model_id="gpt-5.4")
    def tool(name, **kwargs):
        return {"method": "tools/call", "params": {"name": name, "arguments": kwargs}}
    owner = dict(node_id="root", agent_id="a")
    messages = [{"method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                {"method": "tools/list"}, tool("claim_node", **owner, model_id="gpt-5.4")]
    for name in ("claim_node", "verify_draft", "submit_proof", "submit_refinement", "submit_skeleton"):
        messages.append(tool(name, **owner))
    messages.append(tool("claim_next_node", agent_id="a"))
    messages.extend([tool("save_checkpoint", **owner, partial_code="by trivial", release=True),
                     tool("list_open_nodes", task_id="toy"), tool("report_failure", **owner)])
    packets = [json.dumps(dict(jsonrpc="2.0", id=i, **msg)) for i, msg in enumerate(messages)]
    if limit == "minutes":
        with subprocess.Popen(args, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, encoding="utf-8") as proc:
            proc.stdin.write("\n".join(packets[:2]) + "\n")
            proc.stdin.flush()
            head = [proc.stdout.readline(), proc.stdout.readline()]
            time.sleep(0.05)  # Exceed Windows ~15.6ms monotonic clock tick after child started.
            rest, stderr = proc.communicate("\n".join(packets[2:]) + "\n", timeout=10)
            assert proc.returncode == 0, stderr
            stdout = "".join(head) + rest
    else:
        proc = subprocess.run(args, env=env, input="\n".join(packets) + "\n", text=True, encoding="utf-8",
                              capture_output=True, check=True, timeout=10)
        stdout = proc.stdout
    replies = [json.loads(line) for line in stdout.splitlines()]
    assert [r["id"] for r in replies] == list(range(len(messages)))
    assert replies[0]["result"]["protocolVersion"] == "2025-06-18"
    tools = replies[1]["result"]["tools"]
    schema = next(t["inputSchema"] for t in tools if t["name"] == "claim_node")
    assert schema["required"] == ["node_id", "agent_id"]
    for name in ("available_minutes", "max_verify_attempts"):
        assert schema["properties"][name]["type"] == "integer" and schema["properties"][name]["minimum"] == 1
    assert schema["properties"]["token_budget"]["deprecated"]
    if limit != "minutes":
        assert not replies[2]["result"]["isError"]
    start = 2 if limit == "minutes" else 3
    # A final submit_proof is deliberately still forwarded at the cap (issue #139);
    # the other work-starting calls stay blocked with a message naming the limit.
    for index in range(start, 9):
        name = messages[index]["params"]["name"]
        if name == "submit_proof":
            assert replies[index]["error"]["code"] == -32602  # Reaches argument validation.
        else:
            assert replies[index]["error"]["code"] == -32010
            assert replies[index]["error"]["message"].startswith(BUDGET_MESSAGE)
            assert "local budget:" in replies[index]["error"]["message"]
    assert not replies[-3]["result"]["isError"] and not replies[-2]["result"]["isError"]
    assert replies[-1]["error"]["code"] == -32602  # Dispatched to normal argument validation.
    assert row(service)["status"] == "OPEN"


def test_remote_stdio_time_cap_after_claim(service):
    with ProofMeshHTTPServer(("127.0.0.1", 0), service) as server:
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()
        try:
            with subprocess.Popen(
                [sys.executable, "-m", "proofmesh.mcp_stdio", "--url", f"http://127.0.0.1:{server.server_port}/mcp"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                env={**os.environ, "PROOFMESH_TOKEN": "", "PROOFMESH_MAX_MINUTES": "0.01", "PROOFMESH_MAX_CALLS": "10"},
            ) as proc:
                owner = dict(node_id="root", agent_id="a")
                def request(name, **extra):
                    return json.dumps(dict(jsonrpc="2.0", id=1, method="tools/call",
                                           params=dict(name=name, arguments={**owner, **extra}))) + "\n"

                proc.stdin.write(request("claim_node", model_id="gpt-5.4"))
                proc.stdin.flush()
                assert not json.loads(proc.stdout.readline())["result"]["isError"]
                time.sleep(0.7)
                blocked, released = proc.communicate(request("verify_draft", proof_body="by trivial") +
                                                    request("report_failure", failure_class="LOCAL_STUCK",
                                                            tried_approach="handoff"), timeout=5)[0].splitlines()
                assert json.loads(blocked)["error"]["code"] == -32010
                assert not json.loads(released)["result"]["isError"] and proc.returncode == 0
            assert row(service)["status"] == "OPEN"
            assert service.db.conn.execute("SELECT count(*) FROM verifications").fetchone()[0] == 0
        finally:
            server.shutdown()
            worker.join()

