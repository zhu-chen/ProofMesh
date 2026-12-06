"""Tests for the client-side usage adapters and stdio token injection."""

import json
import os
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

from proofmesh.db import ProofMeshDB
from proofmesh.demo_task import MODULE
from proofmesh.service import ProofMeshService
from proofmesh.usage_adapters import (ClaimWindow, UsageDelta, WorkBuddyAdapter, cached_arguments,
                                      canonical_usage_target, claim_from_response, claim_identity,
                                      confirm_submission, discard_submission, is_confirmed, load_state,
                                      prepare_arguments, remember_submission, save_state,
                                      select_latest_snapshot, state_key, submission_identity,
                                      submission_keys)
from proofmesh.verifier import Verifier


def workbuddy_record(timestamp, message_id="msg-1", prompt=100, completion=20, total=120,
                     session_id="session-a"):
    return {
        "type": "function_call",
        "sessionId": session_id,
        "timestamp": int(timestamp * 1000),
        "providerData": {
            "messageId": message_id,
            "rawUsage": {
                "prompt_tokens": prompt,
                "completion_tokens": completion,
                "total_tokens": total,
                "prompt_cache_hit_tokens": 60,
                "prompt_cache_miss_tokens": 40,
            },
        },
    }


def write_workbuddy(root, records):
    project = Path(root) / "projects" / "workspace-a"
    project.mkdir(parents=True, exist_ok=True)
    path = project / "session-a.jsonl"
    path.write_text("\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8")
    return path


def test_workbuddy_adapter_collects_window_and_dedupes(tmp_path):
    root = tmp_path / "workbuddy"
    claim = ClaimWindow(agent_id="alice", node_id="root", lease_epoch=1, claimed_at=1000.0)
    write_workbuddy(root, [
        workbuddy_record(999.0, message_id="before"),
        workbuddy_record(1000.5, message_id="inside"),
        workbuddy_record(1000.5, message_id="inside"),  # the same provider request in another file/line
        {"type": "function_call", "timestamp": int(1000.6 * 1000),
         "providerData": {"messageId": "no-raw", "usage": {"inputTokens": 1}}},
        {"type": "user", "sessionId": "session-a", "timestamp": int(1000.7 * 1000),
         "providerData": {"rawUsage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}},
        workbuddy_record(1011.0, message_id="after"),
    ])
    adapter = WorkBuddyAdapter(root)
    delta = adapter.collect(claim, 1010.0, {})
    assert (delta.input_tokens, delta.output_tokens, delta.tokens_used) == (100, 20, 120)
    assert len(delta.keys) == 1
    assert delta.keys[0] == state_key("workbuddy", "session-a", "inside")
    assert adapter.collect(claim, 1010.0, {delta.keys[0]: True}).empty


def test_workbuddy_adapter_rejects_inconsistent_or_unlabeled_records(tmp_path):
    root = tmp_path / "workbuddy"
    claim = ClaimWindow(agent_id="alice", node_id="root", lease_epoch=1, claimed_at=1000.0)
    write_workbuddy(root, [
        workbuddy_record(1000.5, message_id="small-total", prompt=100, completion=20, total=50),
        workbuddy_record(1000.6, message_id=""),
        {"type": "function_call", "sessionId": "session-a", "timestamp": int(1000.7 * 1000),
         "providerData": {"messageId": "missing-total",
                          "rawUsage": {"prompt_tokens": 10, "completion_tokens": 2}}},
    ])
    assert WorkBuddyAdapter(root).collect(claim, 1010.0, {}).empty


def test_workbuddy_adapter_skips_ambiguous_sessions_unless_bound(tmp_path):
    root = tmp_path / "workbuddy"
    claim = ClaimWindow(agent_id="alice", node_id="root", lease_epoch=1, claimed_at=1000.0)
    write_workbuddy(root, [
        workbuddy_record(1000.5, message_id="a", session_id="session-a"),
        workbuddy_record(1000.6, message_id="b", session_id="session-b"),
    ])
    assert WorkBuddyAdapter(root).collect(claim, 1010.0, {}).empty
    bound = WorkBuddyAdapter(root, session_id="session-b").collect(claim, 1010.0, {})
    assert bound.tokens_used == 120
    assert bound.keys == (state_key("workbuddy", "session-b", "b"),)


def test_usage_state_roundtrip(tmp_path):
    path = tmp_path / "usage-state.json"
    state = {"version": 1, "seen": {"a": True, "b": True}}
    assert save_state(path, state)
    assert load_state(path)["seen"] == state["seen"]
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    assert load_state(broken) == {"version": 1, "seen": {}, "submissions": {}, "submission_keys": {},
                                  "confirmed": {}, "submission_versions": {}}


def test_prepare_arguments_is_opt_in_and_respects_existing_fields(tmp_path):
    root = tmp_path / "workbuddy"
    write_workbuddy(root, [workbuddy_record(1000.5)])
    adapter = WorkBuddyAdapter(root)
    claim = ClaimWindow(agent_id="alice", node_id="root", lease_epoch=1, claimed_at=1000.0)
    arguments = {"node_id": "root", "agent_id": "alice"}
    injected, delta = prepare_arguments(adapter, claim, arguments, {}, now=1010.0)
    assert injected["input_tokens"] == 100 and injected["output_tokens"] == 20 and injected["tokens_used"] == 120
    assert delta is not None and len(delta.keys) == 1
    assert arguments == {"node_id": "root", "agent_id": "alice"}

    # A caller-provided token field is authoritative; the adapter must not overwrite it.
    assert prepare_arguments(adapter, claim, {**arguments, "tokens_used": 5}, {}, now=1010.0) == (None, None)
    # A claim belonging to a different agent must never be attributed to this call.
    other = ClaimWindow(agent_id="bob", node_id="root", lease_epoch=1, claimed_at=1000.0)
    assert prepare_arguments(adapter, other, arguments, {}, now=1010.0) == (None, None)


def _packet(identifier, method, params=None):
    return json.dumps({"jsonrpc": "2.0", "id": identifier, "method": method,
                       "params": params or {}}, ensure_ascii=False) + "\n"


def _read_reply(process):
    line = process.stdout.readline()
    assert line, process.stderr.read() if process.stderr else ""
    reply = json.loads(line)
    assert "id" in reply
    return reply


def test_stdio_proxy_injects_workbuddy_usage(tmp_path):
    db_path = tmp_path / "toy.sqlite3"
    with closing(ProofMeshDB(db_path)) as database:
        service = ProofMeshService(database, Verifier("mock"))
        service.create_task(MODULE, "True", task_id="toy", root_node_id="root")

    workbuddy_root = tmp_path / "workbuddy"
    state_path = tmp_path / "usage-state.json"
    env = os.environ.copy()
    env["WORKBUDDY_HOME"] = str(workbuddy_root)
    process = subprocess.Popen(
        [sys.executable, "-m", "proofmesh.mcp_stdio", "--db", str(db_path), "--verifier-backend", "mock",
         "--usage-adapter", "workbuddy", "--usage-state", str(state_path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", env=env)
    try:
        process.stdin.write(_packet(1, "initialize"))
        process.stdin.write(_packet(2, "tools/call", {
            "name": "claim_node",
            "arguments": {"node_id": "root", "agent_id": "alice", "model_id": "gpt-5.4"},
        }))
        process.stdin.flush()
        assert _read_reply(process)["id"] == 1
        claim = _read_reply(process)
        assert claim["id"] == 2 and "error" not in claim
        epoch = json.loads(claim["result"]["content"][0]["text"])["lease_epoch"]
        write_workbuddy(workbuddy_root, [workbuddy_record(time.time() + 0.1)])
        time.sleep(0.15)

        process.stdin.write(_packet(3, "tools/call", {
            "name": "save_checkpoint",
            "arguments": {"node_id": "root", "agent_id": "alice", "partial_code": "draft",
                          "release": True, "lease_epoch": epoch, "submission_id": "inject-1"},
        }))
        process.stdin.flush()
        reply = _read_reply(process)
        assert reply["id"] == 3 and "error" not in reply
    finally:
        process.stdin.close()
        process.wait(timeout=20)
        process.stdout.close()
        process.stderr.close()

    with closing(ProofMeshDB(db_path)) as database, database.transaction(write=False) as conn:
        row = conn.execute("""SELECT reported_input_tokens, reported_output_tokens, reported_total_tokens
                              FROM contribution_sessions WHERE node_id='root'""").fetchone()
    assert tuple(row) == (100, 20, 120), row


def _seed_task(db_path):
    with closing(ProofMeshDB(db_path)) as database:
        service = ProofMeshService(database, Verifier("mock"))
        service.create_task(MODULE, "True", task_id="toy", root_node_id="root")


def _open_claimed_proxy(tmp_path, with_usage=True):
    db_path = tmp_path / "toy.sqlite3"
    _seed_task(db_path)
    workbuddy_root = tmp_path / "workbuddy"
    state_path = tmp_path / "usage-state.json"
    env = os.environ.copy()
    env["WORKBUDDY_HOME"] = str(workbuddy_root)
    process = subprocess.Popen(
        [sys.executable, "-m", "proofmesh.mcp_stdio", "--db", str(db_path), "--verifier-backend", "mock",
         "--usage-adapter", "workbuddy", "--usage-state", str(state_path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", env=env)
    process.stdin.write(_packet(1, "initialize"))
    process.stdin.write(_packet(2, "tools/call", {
        "name": "claim_node",
        "arguments": {"node_id": "root", "agent_id": "alice", "model_id": "gpt-5.4"},
    }))
    process.stdin.flush()
    assert _read_reply(process)["id"] == 1
    claim = _read_reply(process)
    assert claim["id"] == 2 and "error" not in claim
    data = json.loads(claim["result"]["content"][0]["text"])
    if with_usage:
        write_workbuddy(workbuddy_root, [workbuddy_record(time.time() + 0.1)])
        time.sleep(0.15)
    return process, data, db_path


def _call(process, identifier, name, arguments):
    process.stdin.write(_packet(identifier, "tools/call", {"name": name, "arguments": arguments}))
    process.stdin.flush()
    reply = _read_reply(process)
    assert reply["id"] == identifier
    return reply


def _session_tokens(db_path):
    with closing(ProofMeshDB(db_path)) as database, database.transaction(write=False) as conn:
        row = conn.execute("""SELECT reported_input_tokens, reported_output_tokens, reported_total_tokens
                              FROM contribution_sessions WHERE node_id='root'""").fetchone()
    return tuple(row)


def _finish(process):
    process.stdin.close()
    process.wait(timeout=20)
    process.stdout.close()
    process.stderr.close()


def test_stdio_proxy_replays_cached_tokens_for_submission_retry(tmp_path):
    process, claim, db_path = _open_claimed_proxy(tmp_path)
    try:
        arguments = {"node_id": "root", "agent_id": "alice", "partial_code": "draft", "release": True,
                     "lease_epoch": claim["lease_epoch"], "submission_id": "retry-1"}
        first = _call(process, 3, "save_checkpoint", arguments)
        assert "error" not in first
        retry = _call(process, 4, "save_checkpoint", dict(arguments))
        assert "error" not in retry
    finally:
        _finish(process)
    assert _session_tokens(db_path) == (100, 20, 120)


def test_stdio_proxy_stops_auto_injection_after_manual_report(tmp_path):
    process, claim, db_path = _open_claimed_proxy(tmp_path)
    try:
        manual = {"node_id": "root", "agent_id": "alice", "partial_code": "draft",
                  "tokens_used": 120, "input_tokens": 100, "output_tokens": 20}
        assert "error" not in _call(process, 3, "save_checkpoint", manual)
        auto = {"node_id": "root", "agent_id": "alice", "partial_code": "draft", "release": True,
                "lease_epoch": claim["lease_epoch"], "submission_id": "manual-close-1"}
        release = _call(process, 4, "save_checkpoint", auto)
        assert "error" not in release and release["result"]["isError"] is False
    finally:
        _finish(process)
    assert _session_tokens(db_path) == (100, 20, 120)


def test_stdio_proxy_retry_does_not_inject_late_usage(tmp_path):
    process, claim, db_path = _open_claimed_proxy(tmp_path, with_usage=False)
    try:
        arguments = {"node_id": "root", "agent_id": "alice", "partial_code": "draft", "release": True,
                     "lease_epoch": claim["lease_epoch"], "submission_id": "late-1"}
        assert "error" not in _call(process, 3, "save_checkpoint", arguments)
        # The first attempt was forwarded without tokens; a usage record appearing
        # later must not be injected into the retry, or the Host receipt changes.
        workbuddy_root = tmp_path / "workbuddy"
        write_workbuddy(workbuddy_root, [workbuddy_record(time.time() + 0.1)])
        time.sleep(0.15)
        retry = _call(process, 4, "save_checkpoint", dict(arguments))
        assert "error" not in retry
    finally:
        _finish(process)
    assert _session_tokens(db_path) == (0, 0, 0)


def test_claim_from_response_supports_kept_claim_and_instance_agents():
    def reply(data):
        return {"result": {"isError": False, "content": [{"type": "text", "text": json.dumps(data)}]}}

    kept = reply({"saved": True, "kept_claim": {
        "node_id": "child", "lease_epoch": 2, "statement": "True"}})
    claim = claim_from_response("submit_skeleton", {"agent_id": "alice"}, kept)
    assert claim is not None
    assert (claim.agent_id, claim.node_id, claim.lease_epoch) == ("alice", "child", 2)
    # Instance clients may omit agent_id; the Host injects it server-side.
    plain = reply({"node_id": "root", "lease_epoch": 1})
    instance_claim = claim_from_response("claim_node", {}, plain)
    assert instance_claim is not None and instance_claim.agent_id == ""
    assert claim_from_response("save_checkpoint", {"agent_id": "alice"}, kept) is None


def test_invalid_tool_name_does_not_kill_usage_proxy(tmp_path):
    process, claim, db_path = _open_claimed_proxy(tmp_path)
    try:
        reply = _call(process, 3, [], {"node_id": "root"})
        assert "error" in reply  # the base dispatcher's -32602, not a proxy crash
        # The same connection must still serve a valid reporting call.
        assert "error" not in _call(process, 4, "save_checkpoint",
                                    {"node_id": "root", "agent_id": "alice", "partial_code": "draft",
                                     "tokens_used": 120, "input_tokens": 100, "output_tokens": 20})
    finally:
        _finish(process)
    assert _session_tokens(db_path) == (100, 20, 120)

def test_discard_submission_only_drops_unconfirmed_pending_state():
    key = "submission-key"
    state = {"version": 1, "seen": {}, "submissions": {}, "submission_keys": {}, "confirmed": {}}
    remember_submission(state, key, {"tokens_used": 7}, keys=["k"])
    assert discard_submission(state, key) is True
    assert cached_arguments(state, key) is None and submission_keys(state, key) == ()
    confirm_submission(state, key)
    assert discard_submission(state, key) is False


def test_stdio_proxy_discards_snapshot_after_rpc_rejection(tmp_path):
    process, claim, db_path = _open_claimed_proxy(tmp_path)
    try:
        malformed = {"node_id": "root", "agent_id": "alice", "lease_epoch": claim["lease_epoch"],
                     "submission_id": "fix-1"}
        reply = _call(process, 3, "submit_proof", malformed)
        assert "error" in reply  # RPC rejects the missing proof_body before the service call
        valid = {**malformed, "proof_body": "by trivial"}
        retry = _call(process, 4, "submit_proof", valid)
        assert "error" not in retry and retry["result"]["isError"] is False
    finally:
        _finish(process)
    assert _session_tokens(db_path) == (100, 20, 120)

def test_save_state_merges_concurrent_writers(tmp_path):
    path = tmp_path / "usage-state.json"
    first = {"version": 1, "seen": {"a": True}, "submissions": {}, "submission_keys": {}, "confirmed": {}}
    second = {"version": 1, "seen": {"b": True}, "submissions": {},
              "submission_keys": {}, "confirmed": {}}
    assert save_state(path, first)
    assert save_state(path, second)
    merged = load_state(path)
    assert {"a", "b"} <= set(merged["seen"])


def test_rejected_manual_report_keeps_existing_pause_marker(tmp_path):
    process, claim, db_path = _open_claimed_proxy(tmp_path)
    try:
        manual = {"node_id": "root", "agent_id": "alice", "partial_code": "draft",
                  "tokens_used": 120, "input_tokens": 100, "output_tokens": 20}
        assert "error" not in _call(process, 3, "save_checkpoint", manual)
        rejected = _call(process, 4, "save_checkpoint", {**manual, "note": "```"})
        assert "error" not in rejected and rejected["result"]["isError"] is True
        release = {"node_id": "root", "agent_id": "alice", "partial_code": "draft",
                   "release": True, "lease_epoch": claim["lease_epoch"],
                   "submission_id": "manual-close-2"}
        result = _call(process, 5, "save_checkpoint", release)
        assert "error" not in result and result["result"]["isError"] is False
    finally:
        _finish(process)
    assert _session_tokens(db_path) == (100, 20, 120)


def test_rejected_empty_snapshot_is_removed_from_disk(tmp_path):
    process, claim, db_path = _open_claimed_proxy(tmp_path, with_usage=False)
    try:
        malformed = {"node_id": "root", "agent_id": "alice", "lease_epoch": claim["lease_epoch"],
                     "submission_id": "late-fix-1"}
        rejected = _call(process, 3, "submit_proof", malformed)
        assert "error" in rejected
        write_workbuddy(tmp_path / "workbuddy", [workbuddy_record(time.time() + 0.1)])
        time.sleep(0.15)
        valid = {**malformed, "proof_body": "by trivial"}
        result = _call(process, 4, "submit_proof", valid)
        assert "error" not in result and result["result"]["isError"] is False
    finally:
        _finish(process)
    assert _session_tokens(db_path) == (100, 20, 120)


def test_save_state_removes_rejected_snapshot_from_disk(tmp_path):
    path = tmp_path / "usage-state.json"
    key = "submission-key"
    state = {"version": 1, "seen": {}, "submissions": {}, "submission_keys": {}, "confirmed": {}}
    remember_submission(state, key, {"tokens_used": 7}, keys=["k"])
    assert save_state(path, state)
    assert save_state(path, state, removed=(key,))
    loaded = load_state(path)
    assert key not in loaded["submissions"] and key not in loaded["submission_keys"]


def test_save_state_ignores_stale_lock_file(tmp_path):
    path = tmp_path / "usage-state.json"
    path.with_name(path.name + ".lock").write_bytes(b"stale")
    state = {"version": 1, "seen": {"a": True}, "submissions": {}, "submission_keys": {}, "confirmed": {}}
    assert save_state(path, state)
    assert "a" in load_state(path)["seen"]


def test_save_state_preserves_first_unconfirmed_snapshot(tmp_path):
    path = tmp_path / "usage-state.json"
    key = "submission-key"
    first = {"version": 1, "seen": {}, "submissions": {}, "submission_keys": {}, "confirmed": {}}
    second = {"version": 1, "seen": {}, "submissions": {}, "submission_keys": {}, "confirmed": {}}
    version = remember_submission(first, key, {"tokens_used": 100})
    assert save_state(path, first)
    remember_submission(second, key, {})
    assert save_state(path, second)
    loaded = load_state(path)
    assert cached_arguments(loaded, key) == {"tokens_used": 100}
    assert loaded["submission_versions"][key] == version


def test_save_state_removal_does_not_delete_another_version(tmp_path):
    path = tmp_path / "usage-state.json"
    key = "submission-key"
    first = {"version": 1, "seen": {}, "submissions": {}, "submission_keys": {}, "confirmed": {}}
    own_version = remember_submission(first, key, {})
    assert save_state(path, first)
    disk = load_state(path)
    disk["submissions"][key] = {"tokens_used": 50}
    disk["submission_versions"][key] = "other-version"
    path.write_text(json.dumps(disk), encoding="utf-8")
    assert save_state(path, first, removed=[(key, own_version)])
    assert cached_arguments(load_state(path), key) == {"tokens_used": 50}


def test_select_latest_snapshot_uses_first_writer_for_forwarding(tmp_path):
    path = tmp_path / "usage-state.json"
    key = "submission-key"
    first = {"version": 1, "seen": {}, "submissions": {}, "submission_keys": {}, "confirmed": {}}
    remember_submission(first, key, {"tokens_used": 100})
    assert save_state(path, first)
    other = {"version": 1, "seen": {}, "submissions": {}, "submission_keys": {}, "confirmed": {}}
    selected = select_latest_snapshot(other, path, key)
    assert selected is not None and selected[0] == {"tokens_used": 100}
    assert cached_arguments(other, key) == {"tokens_used": 100}


def test_null_token_field_does_not_pause_later_auto_report(tmp_path):
    process, claim, db_path = _open_claimed_proxy(tmp_path)
    try:
        null_args = {"node_id": "root", "agent_id": "alice", "partial_code": "draft",
                     "tokens_used": None}
        first = _call(process, 3, "save_checkpoint", null_args)
        assert "error" not in first and first["result"]["isError"] is False
        release = {"node_id": "root", "agent_id": "alice", "partial_code": "draft",
                   "release": True, "lease_epoch": claim["lease_epoch"],
                   "submission_id": "null-release-1"}
        result = _call(process, 4, "save_checkpoint", release)
        assert "error" not in result and result["result"]["isError"] is False
    finally:
        _finish(process)
    assert _session_tokens(db_path) == (100, 20, 120)


def test_injection_allows_omitted_instance_agent_but_not_a_different_one():
    class FakeAdapter:
        def collect(self, claim, now, seen):
            return UsageDelta(input_tokens=3, output_tokens=1, tokens_used=4, keys=("k",))

    claim = ClaimWindow(agent_id="instance-1", node_id="root", lease_epoch=2,
                        claimed_at=time.time() - 10)
    omitted = {"node_id": "root", "lease_epoch": 2}
    injected, delta = prepare_arguments(FakeAdapter(), claim, omitted, {})
    assert injected is not None and delta.tokens_used == 4
    explicit = {"node_id": "root", "lease_epoch": 2, "agent_id": "instance-2"}
    assert prepare_arguments(FakeAdapter(), claim, explicit, {}) == (None, None)


def test_canonical_usage_target_normalizes_paths_and_urls(tmp_path):
    target = Path("proofmesh-test.sqlite3").resolve()
    assert canonical_usage_target(db="proofmesh-test.sqlite3") == canonical_usage_target(db=target)
    a = canonical_usage_target(url="HTTP://Example.COM:80/mcp/?x=1")
    b = canonical_usage_target(url="http://example.com/mcp?x=1")
    assert a == b
    assert canonical_usage_target(url="http://example.com/mcp?x=1") != canonical_usage_target(url="http://example.com/mcp?x=2")
